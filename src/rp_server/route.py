# SPDX-License-Identifier: GPL-3.0
"""Input-route arbitration: exactly one source may publish /joy.

The bridge is the only publisher, so it needs to know which source to read.
rp_server owns that decision (it also owns the status and notice stream) and
publishes it through a small flag file on tmpfs.

A plugged-in receiver owns the route: as soon as the device appears, the pad
loses control and is told to unplug it; when the device disappears the pad
gets control back. Whether the handheld unit is switched on makes no
difference, because a receiver that is present but silent would otherwise
lock the pad out with no way to tell why.
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional

from .drivers.gamepad_probe import EVENT, EV_ABS, EV_KEY, Gamepad, scan
from .protocol import notices as codes

logger = logging.getLogger("rp_server.route")


class RouteArbiter:
    def __init__(self, *, status, notice_log, lease=None, config: dict | None = None,
                 probe: Callable[[], Optional[Gamepad]] = None, faults=None):
        cfg = config or {}
        self._status = status
        self._notices = notice_log
        self._lease = lease
        self._faults = faults
        self._poll_s = float(cfg.get("poll_s", 0.25))
        self._debounce_s = float(cfg.get("debounce_s", 0.8))
        self._flag_path = Path(cfg.get("flag_path", "/dev/shm/roboparty-joy-route"))
        device = str(cfg.get("device", "") or "")
        self._probe = probe or (lambda: scan(prefer=device))
        self._route = "app"
        self._gamepad: Optional[Gamepad] = None
        self._fd: Optional[int] = None
        self._active = False
        self._last_input_ms = 0
        self._gone_since: Optional[float] = None
        self._task: Optional[asyncio.Task] = None

    @property
    def route(self) -> str:
        return self._route

    async def start(self) -> None:
        # Publish the initial decision before any client connects.
        self._write_flag("app")
        await self._status.set_route("app")
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._close_device()
        # 服务停着时没人再仲裁：把标志交回 app，桥才不会一直忽略掌机。
        self._write_flag("app")

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._poll_s)
            try:
                await self._poll()
            except Exception as exc:  # never let the arbiter die silently
                logger.warning("route poll failed: %s", exc)

    async def _poll(self) -> None:
        if self._fd is None:
            found = self._probe()
            if found is None:
                await self._device_gone()
                return
            if not self._open_device(found):
                # 看一眼设备却打不开（权限/竞态）：按"没有手柄"处理，
                # 否则会出现"路由是 gamepad 但 present=False"的自相矛盾状态。
                await self._device_gone()
                return
            await self._claim_gamepad()
            return

        if not self._flag_matches(self._route):
            # /dev/shm 被清理或有人动了标志：桥会回落到 app，必须补写回来。
            self._write_flag(self._route)
        if self._drain() > 0:
            self._active = True
            self._last_input_ms = int(time.time() * 1000)

        if not self._device_exists():
            await self._device_gone()
        elif self._route == "gamepad":
            await self._publish_state()
        else:
            await self._claim_gamepad()

    def _open_device(self, found: Gamepad) -> bool:
        try:
            self._fd = os.open(found.device, os.O_RDONLY | os.O_NONBLOCK)
        except OSError as exc:
            logger.warning("cannot open gamepad %s: %s", found.device, exc)
            self._fd = None
            return False
        self._gamepad = found
        self._active = False
        self._gone_since = None
        logger.info("gamepad detected: %s (%s)", found.name, found.device,
                    extra={"event_type": "route"})
        return True

    def _drain(self) -> int:
        """Return how many real key/axis events arrived.

        EV_SYN/EV_MSC arrive by themselves, so only key/axis traffic proves
        the receiver actually works.
        """
        if self._fd is None:
            return 0
        total = 0
        while True:
            try:
                chunk = os.read(self._fd, EVENT.size * 64)
            except BlockingIOError:
                return total
            except OSError as exc:
                logger.info("gamepad read failed (%s); treating it as removed", exc)
                self._close_device()
                return total
            if not chunk:
                return total
            for offset in range(0, len(chunk) - EVENT.size + 1, EVENT.size):
                _sec, _usec, kind, _code, _value = EVENT.unpack_from(chunk, offset)
                if kind in (EV_KEY, EV_ABS):
                    total += 1

    def _device_exists(self) -> bool:
        return self._gamepad is not None and os.path.exists(self._gamepad.device)

    def _close_device(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    async def _device_gone(self) -> None:
        now = time.monotonic()
        if self._gone_since is None:
            self._gone_since = now
        if now - self._gone_since < self._debounce_s:
            return
        was_present = self._gamepad is not None
        was_route = self._route == "gamepad"
        self._close_device()
        self._active = False
        self._gamepad = None
        if (was_present or was_route) and self._faults is not None:
            try:
                await self._faults.on_gamepad_present(False)
            except Exception as exc:
                logger.warning("gamepad fault clear failed: %s", exc)
        if self._route == "gamepad":
            self._route = "app"
            self._write_flag("app")
            await self._status.set_gamepad(False)
            await self._status.set_route("app")
            await self._notices.emit(codes.ROUTE_APP_ACTIVE, severity="info")
            logger.info("input route: gamepad -> app", extra={"event_type": "route"})
        elif was_present:
            await self._status.set_gamepad(False)

    async def _claim_gamepad(self) -> None:
        self._route = "gamepad"
        # 先收回租约再切发布者，否则交接瞬间掌机的帧还会被发到 /joy。
        if self._lease is not None:
            await self._lease.revoke("gamepad")
        self._write_flag("gamepad")
        await self._publish_state()
        name = self._gamepad.name if self._gamepad else ""
        device = self._gamepad.device if self._gamepad else ""
        await self._notices.emit(
            codes.PAD_BLOCKED_BY_GAMEPAD, severity="error", sticky=True,
            fields={"name": name, "device": device},
        )
        if self._faults is not None:
            try:
                await self._faults.on_gamepad_present(True, name=name, device=device)
            except Exception as exc:
                logger.warning("gamepad fault report failed: %s", exc)
        logger.info("input route: app -> gamepad", extra={"event_type": "route"})

    async def _publish_state(self) -> None:
        if self._gamepad is None:
            await self._status.set_gamepad(False)
        else:
            await self._status.set_gamepad(
                True, name=self._gamepad.name, device=self._gamepad.device,
                active=self._active, last_input_ms=self._last_input_ms)
        await self._status.set_route(self._route)

    def _flag_matches(self, route: str) -> bool:
        try:
            return self._flag_path.read_text(encoding="ascii").strip() == route
        except OSError:
            return False

    def _write_flag(self, route: str) -> None:
        try:
            self._flag_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(self._flag_path.parent),
                                       prefix=".joy-route-")
            try:
                with os.fdopen(fd, "w", encoding="ascii") as stream:
                    stream.write(route + "\n")
                os.replace(tmp, self._flag_path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        except OSError as exc:
            # The bridge falls back to "app" when the flag is missing, which is
            # the safe direction: the pad keeps working, the gamepad does not.
            logger.warning("route flag not written (%s): %s", self._flag_path, exc)
