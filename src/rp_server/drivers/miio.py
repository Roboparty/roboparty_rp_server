# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Serial backend for the R528 / Mi Home module.

The R528 side owns the Mi Home protocol and device identity.  This module only
talks to it over a framed UART link and exposes a small read-only status
surface (battery, module state, firmware version) to rp_server.

Frame layout (little-endian)::

    magic  2B  0xAA 0x55
    version 1B 0x01
    type   1B
    seq    2B
    length 2B
    payload NB  UTF-8 JSON for status/scene messages
    crc32  4B  CRC-32 of version/type/seq/length/payload

The protocol is intentionally small so the R528 NuttX application can
implement it without pulling in a protobuf runtime.  A future revision may
switch the payload to CBOR; the framing stays unchanged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import struct
import time
import zlib
from typing import Optional

try:
    import serial_asyncio
    HAS_SERIAL = True
except ImportError:  # pragma: no cover - exercised on systems without pyserial
    serial_asyncio = None
    HAS_SERIAL = False

logger = logging.getLogger("rp_server.miio")

MAGIC = b"\xaa\x55"
VERSION = 1
HEADER = struct.Struct("<2sBBHH")
CRC = struct.Struct("<I")
MAX_PAYLOAD = 4096

MSG_STATUS_REQ = 0x01
MSG_STATUS_RESP = 0x81
MSG_HEARTBEAT = 0x02
MSG_HEARTBEAT_ACK = 0x82
MSG_SCENE_REQ = 0x03
MSG_SCENE_ACK = 0x83


class MiioFrameError(ValueError):
    """Malformed or incomplete serial frame."""


class FrameDecoder:
    """Incrementally decode frames from a byte stream."""

    def __init__(self):
        self._buffer = bytearray()

    def feed(self, data: bytes) -> list[tuple[int, int, bytes]]:
        self._buffer.extend(data)
        frames: list[tuple[int, int, bytes]] = []
        while True:
            if len(self._buffer) < HEADER.size + CRC.size:
                break
            magic = bytes(self._buffer[:2])
            if magic != MAGIC:
                index = self._buffer.find(MAGIC, 1)
                if index < 0:
                    self._buffer.clear()
                    raise MiioFrameError("bad magic")
                del self._buffer[:index]
                continue
            _magic, version, msg_type, seq, length = HEADER.unpack(
                bytes(self._buffer[:HEADER.size]))
            if version != VERSION:
                del self._buffer[:1]
                raise MiioFrameError(f"unsupported version {version}")
            if length > MAX_PAYLOAD:
                del self._buffer[:1]
                raise MiioFrameError(f"payload too large: {length}")
            total = HEADER.size + length + CRC.size
            if len(self._buffer) < total:
                break
            payload = bytes(self._buffer[HEADER.size:HEADER.size + length])
            expected = CRC.unpack(
                bytes(self._buffer[HEADER.size + length:total]))[0]
            actual = zlib.crc32(
                bytes(self._buffer[2:HEADER.size + length])) & 0xFFFFFFFF
            if actual != expected:
                del self._buffer[:1]
                raise MiioFrameError("crc mismatch")
            del self._buffer[:total]
            frames.append((msg_type, seq, payload))
        return frames


def encode_frame(msg_type: int, payload: bytes = b"", seq: int = 0) -> bytes:
    if len(payload) > MAX_PAYLOAD:
        raise ValueError("payload too large")
    header = HEADER.pack(MAGIC, VERSION, msg_type, seq & 0xFFFF,
                         len(payload))
    crc = zlib.crc32(header[2:] + payload) & 0xFFFFFFFF
    return header + payload + CRC.pack(crc)


def parse_status(payload: bytes) -> dict:
    """Parse the R528 status JSON into the rp_server status shape."""
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MiioFrameError(f"invalid status payload: {exc}") from exc
    if not isinstance(data, dict):
        raise MiioFrameError("status payload must be an object")

    battery = data.get("battery")
    if battery is not None and not isinstance(battery, dict):
        raise MiioFrameError("battery must be an object")
    module = data.get("module")
    if module is not None and not isinstance(module, dict):
        raise MiioFrameError("module must be an object")
    return {
        "battery": battery or {},
        "module": module or {},
    }


class MiioBackend:
    """Async UART client for the R528 Mi Home application."""

    def __init__(self, config: Optional[dict] = None):
        cfg = (config or {}).get("miio", {})
        self._enabled = bool(cfg.get("enabled", False))
        self._port = str(cfg.get("port", "/dev/ttyS1"))
        self._baudrate = int(cfg.get("baudrate", 921600))
        self._heartbeat_s = max(0.2, float(cfg.get("heartbeat_s", 1.0)))
        self._poll_s = max(0.2, float(cfg.get("poll_interval_s", 2.0)))
        self._timeout_s = max(0.2, float(cfg.get("timeout_s", 2.0)))
        self._reconnect_s = max(0.2, float(cfg.get("reconnect_s", 1.0)))
        self._stop = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        self._writer = None
        self._online = False
        self._last_seen = 0.0
        self._seq = 0
        self._write_lock = asyncio.Lock()
        self._data_lock = asyncio.Lock()
        self._status: dict = {"battery": {}, "module": {}, "online": False}
        self._last_error = ""

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def ready(self) -> bool:
        return self._online

    async def start(self) -> bool:
        if not self._enabled:
            logger.info("Miio backend disabled")
            return False
        if not HAS_SERIAL:
            self._last_error = "pyserial-asyncio not installed"
            logger.warning("Miio backend unavailable: %s", self._last_error)
            return False
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="miio_serial")
        return True

    async def stop(self) -> None:
        self._stop.set()
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await self._close_writer()
        self._online = False

    async def read(self) -> dict:
        async with self._data_lock:
            data = {
                "enabled": self._enabled,
                "online": self.ready,
                "battery": dict(self._status.get("battery") or {}),
                "module": dict(self._status.get("module") or {}),
                "last_error": self._last_error,
            }
        if self._last_seen:
            data["age_s"] = max(0.0, time.monotonic() - self._last_seen)
        return data

    async def request_scene(self, scene: str) -> bool:
        if not self.ready:
            return False
        payload = json.dumps({"scene": str(scene)}, separators=(",", ":"))
        return await self._send(MSG_SCENE_REQ, payload.encode("utf-8"))

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                reader, writer = await serial_asyncio.open_serial_connection(
                    url=self._port, baudrate=self._baudrate)
                self._writer = writer
                self._online = True
                self._last_seen = time.monotonic()
                self._last_error = ""
                logger.info("Miio serial ready: %s @ %d", self._port, self._baudrate)
                read_task = asyncio.create_task(
                    self._read_loop(reader), name="miio_read")
                io_task = asyncio.create_task(self._io_loop(), name="miio_io")
                try:
                    done, _pending = await asyncio.wait(
                        {read_task, io_task},
                        return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        exc = task.exception()
                        if exc is not None:
                            raise exc
                finally:
                    for task in (read_task, io_task):
                        task.cancel()
                    await asyncio.gather(
                        read_task, io_task, return_exceptions=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = str(exc)
                logger.warning("Miio serial unavailable: %s", exc)
            finally:
                self._online = False
                await self._close_writer()
            if not self._stop.is_set():
                await asyncio.sleep(self._reconnect_s)

    async def _io_loop(self) -> None:
        last_heartbeat = 0.0
        last_poll = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            if now - last_heartbeat >= self._heartbeat_s:
                if await self._send(MSG_HEARTBEAT):
                    last_heartbeat = now
            if now - last_poll >= self._poll_s:
                if await self._send(MSG_STATUS_REQ):
                    last_poll = now
            if self._online and now - self._last_seen > self._timeout_s:
                self._online = False
                self._last_error = "status timeout"
                logger.warning("Miio status timeout on %s", self._port)
            await asyncio.sleep(0.1)

    async def _read_loop(self, reader) -> None:
        decoder = FrameDecoder()
        while not self._stop.is_set():
            data = await reader.read(4096)
            if not data:
                raise ConnectionError("serial closed")
            try:
                frames = decoder.feed(data)
            except MiioFrameError as exc:
                logger.warning("Miio frame decode failed: %s", exc)
                continue
            for msg_type, _seq, payload in frames:
                self._last_seen = time.monotonic()
                self._online = True
                if msg_type == MSG_STATUS_RESP:
                    try:
                        status = parse_status(payload)
                    except MiioFrameError as exc:
                        logger.warning("Miio status decode failed: %s", exc)
                        continue
                    async with self._data_lock:
                        self._status = status
                elif msg_type == MSG_HEARTBEAT_ACK:
                    continue
                elif msg_type == MSG_SCENE_ACK:
                    logger.info("Miio scene acknowledged")
                else:
                    logger.debug("Miio frame type=0x%02x len=%d",
                                 msg_type, len(payload))

    async def _send(self, msg_type: int, payload: bytes = b"") -> bool:
        writer = self._writer
        if writer is None or not self._online:
            return False
        self._seq = (self._seq + 1) & 0xFFFF
        frame = encode_frame(msg_type, payload, self._seq)
        try:
            async with self._write_lock:
                writer.write(frame)
                await writer.drain()
            return True
        except Exception as exc:
            self._last_error = str(exc)
            self._online = False
            logger.warning("Miio send failed: %s", exc)
            return False

    async def _close_writer(self) -> None:
        writer = self._writer
        self._writer = None
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


class MockMiioBackend:
    """Deterministic backend used by rp_server mock mode and unit tests."""

    def __init__(self, status: Optional[dict] = None):
        self._status = status or {
            "battery": {"soc": 87, "voltage": 48.2, "current": 1.2},
            "module": {"state": "online", "firmware": "mock-1.0"},
            "online": True,
        }

    @property
    def ready(self) -> bool:
        return True

    async def start(self) -> bool:
        return True

    async def stop(self) -> None:
        return None

    async def read(self) -> dict:
        return {
            "enabled": True,
            "online": True,
            "battery": dict(self._status.get("battery") or {}),
            "module": dict(self._status.get("module") or {}),
            "last_error": "",
        }

    async def request_scene(self, scene: str) -> bool:
        return True
