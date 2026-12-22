# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""RP1 WS2812 light-board compatibility layer for color-sequence pairing.

The hardware backend wraps ``roboparty_leds.LEDController`` (12 WS2812 LEDs on
``/dev/robopi-ws2812``).  Boards without the device/library report
``available == False`` so pairing falls back to the 6-digit code method.

``LampController`` arbitrates access to the board: taking over turns all LEDs
off, playback runs as a cancellable asyncio task (blocking device/service calls
run in threads), replay restarts playback, and release turns the LEDs off and
restarts the boot-default service ``robopi-ws2812-white.service``.  The RGB
answer sequence is supplied by the caller and never logged here.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
from pathlib import Path
from typing import Iterable, Optional

logger = logging.getLogger("rp_server.leds")

DEFAULT_DEVICE_PATH = "/dev/robopi-ws2812"
DEFAULT_RESTORE_SERVICE = "robopi-ws2812-white.service"
DEFAULT_PREPARE_S = 3.0
DEFAULT_ON_S = 1.5
DEFAULT_GAP_S = 0.5
LED_COUNT = 12

COLORS: dict[str, tuple[int, int, int]] = {
    "red": (255, 0, 0),
    "yellow": (255, 255, 0),
    "blue": (0, 0, 255),
    "green": (0, 255, 0),
}


class LampError(RuntimeError):
    """The LED board is unavailable or rejected a write."""


class LedBackend:
    """Port between pairing/lamp logic and the physical (or fake) light board."""

    available: bool = False

    def set_color(self, rgb: tuple[int, int, int]) -> None:
        raise NotImplementedError

    def all_off(self) -> None:
        raise NotImplementedError

    def restore_default(self) -> None:
        raise NotImplementedError


class RobopartyLedBackend(LedBackend):
    """Production backend using roboparty_leds and the boot-default service."""

    def __init__(self, *, enabled: bool = True,
                 device_path: str = DEFAULT_DEVICE_PATH,
                 restore_service: str = DEFAULT_RESTORE_SERVICE,
                 runner=None, controller_factory=None):
        self.device_path = str(device_path)
        self.restore_service = str(restore_service)
        self._runner = runner or subprocess.run
        self._leds = None
        self.available = False
        if not enabled:
            logger.info("LED board disabled by config; color pairing unavailable")
            return
        if not Path(self.device_path).exists() or not os.access(self.device_path, os.W_OK):
            logger.info("LED device %s not found or not writable; color pairing unavailable",
                        self.device_path)
            return
        try:
            factory = controller_factory
            if factory is None:
                from roboparty_leds import LEDController  # type: ignore
                factory = LEDController
            self._leds = factory()
            self.available = True
        except Exception as exc:
            self._leds = None
            logger.warning("LED board initialisation failed (%s); color pairing unavailable",
                           exc)

    def set_color(self, rgb: tuple[int, int, int]) -> None:
        if self._leds is None:
            raise LampError("LED board unavailable")
        self._leds.set_color([list(rgb)] * LED_COUNT)

    def all_off(self) -> None:
        if self._leds is None:
            raise LampError("LED board unavailable")
        self._leds.all_off()

    def restore_default(self) -> None:
        try:
            proc = self._runner(
                ["systemctl", "restart", self.restore_service],
                capture_output=True, text=True, timeout=5, check=False,
            )
        except Exception as exc:
            logger.warning("failed to restart %s: %s", self.restore_service, exc)
            return
        if getattr(proc, "returncode", 0) != 0:
            logger.warning("failed to restart %s: rc=%s %s", self.restore_service,
                           getattr(proc, "returncode", None),
                           (getattr(proc, "stderr", "") or "").strip())


class LampController:
    """Serialises LED writes and runs cancellable color-sequence playback."""

    def __init__(self, backend: Optional[LedBackend], *,
                 prepare_s: float = DEFAULT_PREPARE_S,
                 on_s: float = DEFAULT_ON_S,
                 gap_s: float = DEFAULT_GAP_S,
                 count: int = 4, sleep=None):
        self.backend = backend
        self.prepare_s = float(prepare_s)
        self.on_s = float(on_s)
        self.gap_s = float(gap_s)
        self.count = int(count)
        self._sleep = sleep
        self._taken_over = False
        self._playback: Optional[asyncio.Task] = None
        self._generation = 0
        self._write_lock: Optional[asyncio.Lock] = None

    @property
    def available(self) -> bool:
        return bool(self.backend is not None and getattr(self.backend, "available", False))

    @property
    def active(self) -> bool:
        return self._taken_over

    @property
    def timing(self) -> dict:
        return {
            "prepareS": self.prepare_s,
            "onS": self.on_s,
            "gapS": self.gap_s,
            "count": self.count,
        }

    def _get_sleep(self):
        return self._sleep or asyncio.sleep

    def _get_write_lock(self) -> asyncio.Lock:
        if self._write_lock is None:
            self._write_lock = asyncio.Lock()
        return self._write_lock

    async def _backend_call(self, name: str, *args) -> None:
        if not self.available:
            raise LampError("LED board unavailable")
        method = getattr(self.backend, name)
        lock = self._get_write_lock()
        async with lock:
            try:
                future = asyncio.to_thread(method, *args)
                try:
                    await asyncio.shield(future)
                except asyncio.CancelledError:
                    # Let the in-flight device write finish before releasing the
                    # write lock so a stale frame cannot interleave with the next.
                    try:
                        await future
                    except Exception:
                        pass
                    raise
            except LampError:
                raise
            except Exception as exc:
                logger.warning("LED %s failed: %s", name, exc)
                raise LampError(f"LED {name} failed") from exc

    async def _cancel_playback(self) -> None:
        task = self._playback
        self._generation += 1
        self._playback = None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def take_over(self) -> None:
        """Take ownership of the board, cancel playback, and turn all LEDs off."""
        if not self.available:
            raise LampError("LED board unavailable")
        self._taken_over = True
        await self._cancel_playback()
        await self._backend_call("all_off")

    def start_playback(self, sequence: Iterable[str]) -> asyncio.Task:
        """Schedule one sequence run without auto-looping (non-blocking)."""
        seq = list(sequence)
        if not self._taken_over:
            raise LampError("LED board not taken over")
        self._cancel_playback_sync()
        generation = self._generation
        task = asyncio.create_task(self._play(seq, generation))
        self._playback = task
        return task

    def _cancel_playback_sync(self) -> None:
        task = self._playback
        self._generation += 1
        self._playback = None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()

    async def replay(self, sequence: Iterable[str]) -> asyncio.Task:
        """Turn LEDs off and replay the same sequence on demand."""
        await self.take_over()
        return self.start_playback(sequence)

    async def _play(self, sequence: list[str], generation: int) -> None:
        sleep = self._get_sleep()
        try:
            if self.prepare_s > 0:
                await sleep(self.prepare_s)
            for index, name in enumerate(sequence):
                if generation != self._generation:
                    return
                rgb = COLORS.get(name)
                if rgb is None:
                    raise LampError(f"unknown LED color index {index}")
                await self._backend_call("set_color", rgb)
                if generation != self._generation:
                    return
                if self.on_s > 0:
                    await sleep(self.on_s)
                if generation != self._generation:
                    return
                await self._backend_call("all_off")
                if index != len(sequence) - 1 and self.gap_s > 0:
                    await sleep(self.gap_s)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("LED playback stopped: %s", exc)
        finally:
            if self._playback is asyncio.current_task():
                self._playback = None

    async def release(self) -> None:
        """Cancel playback, turn LEDs off and restore the boot-default service."""
        if not self._taken_over:
            return
        self._taken_over = False
        await self._cancel_playback()
        if self.available:
            try:
                await self._backend_call("all_off")
            except LampError:
                pass
            try:
                await self._backend_call("restore_default")
            except LampError:
                pass

    async def shutdown(self) -> None:
        await self.release()


def build_lamp_controller(config: dict | None) -> LampController:
    cfg = ((config or {}).get("leds") or {}) if isinstance(config, dict) else {}
    if "backend" in cfg:
        backend = cfg.get("backend")
    else:
        backend = RobopartyLedBackend(
            enabled=bool(cfg.get("enabled", True)),
            device_path=cfg.get("device_path", DEFAULT_DEVICE_PATH),
            restore_service=cfg.get("restore_service", DEFAULT_RESTORE_SERVICE),
            runner=cfg.get("runner"),
            controller_factory=cfg.get("controller_factory"),
        )
    return LampController(
        backend,
        prepare_s=float(cfg.get("prepare_s", DEFAULT_PREPARE_S)),
        on_s=float(cfg.get("on_s", DEFAULT_ON_S)),
        gap_s=float(cfg.get("gap_s", DEFAULT_GAP_S)),
        count=int(cfg.get("count", 4)),
        sleep=cfg.get("sleep"),
    )
