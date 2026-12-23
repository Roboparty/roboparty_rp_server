# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""rp_server client for the rp-ros-bridge Unix socket JSON line channel.

rp_server stays ROS-free: it connects to the sidecar's local Unix socket and
consumes newline-delimited JSON notifications (catalog and robot status) while
sending request-id-correlated RPC lines (skill service calls). A missing or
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
                 on_event=None, on_connected=None, on_disconnected=None,
                 on_message=None, reconnect_delay: float = 1.0):
        self.path = path or bridge_socket_path()
        self._on_catalog = on_catalog
        self._on_status = on_status
        self._on_event = on_event
        self._on_connected = on_connected
        self._on_disconnected = on_disconnected
        self._on_message = on_message
        self._reconnect_delay = max(0.05, float(reconnect_delay))
        self._task: asyncio.Task | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._stopping = False
        self._pending: dict[str, asyncio.Future] = {}
        self._rpc_seq = 0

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
        self._fail_pending()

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

    @staticmethod
    def _unavailable_result(method: str = "", request_id: str = "",
                            message: str = "ROS bridge unavailable") -> dict:
        return {
            "type": "rpc_result",
            "request_id": request_id,
            "method": method,
            "ok": False,
            "success": False,
            "unavailable": True,
            "code": 22,
            "message": message,
        }

    def _fail_pending(self) -> None:
        pending, self._pending = self._pending, {}
        for future in pending.values():
            if not future.done():
                future.set_result(self._unavailable_result())

    async def rpc(self, method: str, params: dict | None = None, *,
                  timeout_s: float = 3.0) -> dict:
        """Send one request-id-correlated RPC and await the bridge reply."""
        writer = self._writer
        if writer is None:
            return self._unavailable_result(method)
        self._rpc_seq += 1
        request_id = f"{self._rpc_seq:08x}"
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self._pending[request_id] = future
        message = {
            "type": "rpc",
            "request_id": request_id,
            "method": method,
            "params": dict(params or {}),
        }
        sent = await self.send_json(message)
        if not sent:
            self._pending.pop(request_id, None)
            if not future.done():
                future.cancel()
            return self._unavailable_result(method, request_id=request_id)
        try:
            return await asyncio.wait_for(future, timeout=max(0.05, float(timeout_s)))
        except asyncio.TimeoutError:
            self._pending.pop(request_id, None)
            return {
                "type": "rpc_result",
                "request_id": request_id,
                "method": method,
                "ok": False,
                "success": False,
                "timeout": True,
                "code": 6,
                "message": f"{method} RPC timed out",
            }
        except asyncio.CancelledError:
            self._pending.pop(request_id, None)
            raise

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
            await self._notify(self._on_connected)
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
                self._fail_pending()
                if not self._stopping:
                    await self._notify(self._on_disconnected)
            await self._sleep()

    @staticmethod
    async def _notify(callback, *args) -> None:
        if callback is None:
            return
        try:
            result = callback(*args)
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.warning("ROS bridge connection callback failed", exc_info=True)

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
        if message.get("type") == "event":
            if self._on_event is not None:
                result = self._on_event(message)
                if inspect.isawaitable(result):
                    await result
            return
        if message.get("type") == "rpc_result":
            request_id = str(message.get("request_id") or "")
            future = self._pending.pop(request_id, None)
            if future is not None and not future.done():
                future.set_result(message)
            return
        if self._on_message is not None:
            result = self._on_message(message)
            if inspect.isawaitable(result):
                await result
