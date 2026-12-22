# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""rp_server client for the rp-ros-bridge Unix socket JSON line channel.

rp_server stays ROS-free: it connects to the sidecar's local Unix socket and
consumes newline-delimited JSON notifications (catalog and robot status now;
events and RPC replies are layered on the same channel later). A missing or
restarted bridge is retried in the background; on reconnect the bridge replays
its latest cached snapshots immediately.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os

logger = logging.getLogger("rp_server.ros_bridge_client")

DEFAULT_BRIDGE_SOCKET = "/dev/shm/roboparty-ros-bridge.sock"


def bridge_socket_path(config: dict | None = None) -> str:
    cfg = (config or {}).get("skill", {}) or {}
    return str(cfg.get("bridge_socket")
               or os.environ.get("RP_ROS_BRIDGE_SOCKET")
               or DEFAULT_BRIDGE_SOCKET)


class RosBridgeClient:
    def __init__(self, path: str | None = None, *, on_catalog=None, on_status=None,
                 on_message=None, reconnect_delay: float = 1.0):
        self.path = path or bridge_socket_path()
        self._on_catalog = on_catalog
        self._on_status = on_status
        self._on_message = on_message
        self._reconnect_delay = max(0.05, float(reconnect_delay))
        self._task: asyncio.Task | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._stopping = False

    @property
    def connected(self) -> bool:
        return self._writer is not None

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopping = False
        self._task = asyncio.create_task(self._run(), name="ros-bridge-client")

    async def stop(self) -> None:
        self._stopping = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
        writer, self._writer = self._writer, None
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
        if task is not None:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def send_json(self, message: dict) -> bool:
        writer = self._writer
        if writer is None:
            return False
        try:
            line = json.dumps(message, separators=(",", ":"), ensure_ascii=False) + "\n"
            writer.write(line.encode("utf-8"))
            await writer.drain()
            return True
        except (ConnectionError, OSError):
            return False

    async def _run(self) -> None:
        while not self._stopping:
            try:
                reader, writer = await asyncio.open_unix_connection(self.path)
            except (OSError, ConnectionError) as exc:
                logger.debug("ROS bridge unavailable at %s: %s", self.path, exc)
                await self._sleep()
                continue
            self._writer = writer
            logger.info("connected to ROS bridge at %s", self.path,
                        extra={"event_type": "skill"})
            try:
                while True:
                    line = await reader.readline()
                    if not line:
                        break
                    try:
                        await self._handle_line(line)
                    except Exception:
                        logger.warning("ROS bridge notification handler failed",
                                       exc_info=True)
            except (ConnectionError, OSError, asyncio.IncompleteReadError) as exc:
                if not self._stopping:
                    logger.warning("ROS bridge connection lost: %s", exc)
            finally:
                if self._writer is writer:
                    self._writer = None
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
            await self._sleep()

    async def _sleep(self) -> None:
        if not self._stopping:
            await asyncio.sleep(self._reconnect_delay)

    async def _handle_line(self, line: bytes) -> None:
        try:
            message = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            logger.warning("ignoring invalid JSON line from ROS bridge")
            return
        if not isinstance(message, dict):
            return
        if message.get("type") == "catalog":
            entries = message.get("entries")
            if isinstance(entries, list) and self._on_catalog is not None:
                result = self._on_catalog(entries)
                if inspect.isawaitable(result):
                    await result
            return
        if message.get("type") == "status":
            if self._on_status is not None:
                result = self._on_status(message)
                if inspect.isawaitable(result):
                    await result
            return
        if self._on_message is not None:
            result = self._on_message(message)
            if inspect.isawaitable(result):
                await result
