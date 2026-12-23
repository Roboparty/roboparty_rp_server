# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Skill state service: the skill-facing view of the robot status snapshot.

The robot publishes raw RobotStatus snapshots (5 Hz heartbeat + changes) on
/robot_status. The bridge forwards them over the Unix socket; this service
keeps the latest one and projects it into ``SkillState``:

* ``selected_skill`` / ``active_skill`` only appear when the robot entry is a
  motion skill in ``SkillCatalogService.allowed_ids``; internal policy entries
  become empty strings.
* ``executable_skills`` is filtered to the same allowed set.
* ``state``, ``resetting``, ``switch_pending``, ``playback_progress``,
  ``can_return`` and the robot timestamp pass through unchanged.

Every incoming snapshot is broadcast (5 Hz heartbeat included), mirroring
``StatusService``/``SkillCatalogService`` push semantics. Stale detection is
layered on later; ``clock`` is the injection seam for those timeout checks.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Optional

from roboparty.v1 import skill_pb2

from .codec import Envelope

logger = logging.getLogger("rp_server.skill_state")


def _as_bool(value) -> bool:
    return bool(value)


def _as_float(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _as_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


class SkillStateService:
    def __init__(self, *, catalog=None, broadcast: Optional[Callable] = None,
                 clock: Optional[Callable[[], float]] = None,
                 stale_timeout_s: float = 1.0):
        self._catalog = catalog
        self._broadcast = broadcast
        self._clock = clock or time.monotonic
        self._raw: dict = {}
        self._has_status = False
        self._last_received: Optional[float] = None
        self._stale_timeout_s = max(0.05, float(stale_timeout_s))
        self._stale = False
        self._stale_source = "none"
        self._bridge_down = False
        self._started_at = self._clock()

    def attach(self, broadcast) -> None:
        self._broadcast = broadcast

    @property
    def stale_timeout_s(self) -> float:
        return self._stale_timeout_s

    @property
    def stale(self) -> bool:
        return self._stale

    @stale.setter
    def stale(self, value: bool) -> None:
        # Kept writable for gate tests and explicit overrides; automatic
        # expiry tracks its own source so a manual flag is not cleared by the
        # watchdog on the next tick.
        self._stale = bool(value)
        self._stale_source = "manual" if self._stale else "none"

    @property
    def last_received_at(self) -> Optional[float]:
        """Clock reading of the latest robot snapshot; None before any status."""
        return self._last_received

    async def _broadcast_current(self) -> None:
        if self._broadcast is None:
            return
        try:
            await self._broadcast(self.snapshot())
        except Exception as exc:
            logger.warning("skill state broadcast failed: %s", exc)

    async def set_bridge_available(self, available: bool) -> bool:
        """Record bridge connectivity; losing the bridge makes state stale.

        Reconnecting does not clear stale by itself: the bridge replays the
        cached robot snapshot right away, and only receiving fresh status
        clears the flag (truth comes from the robot, not from the socket).
        """
        if available:
            self._bridge_down = False
            return False
        self._bridge_down = True
        if self._stale:
            return False
        self._stale = True
        self._stale_source = "auto"
        await self._broadcast_current()
        return True

    async def check_stale(self) -> bool:
        """Expire the snapshot after stale_timeout_s without a status update.

        Returns True when the stale flag changed and a snapshot was broadcast.
        """
        now = self._clock()
        if self._bridge_down:
            expired = True
        else:
            reference = (self._last_received
                         if self._last_received is not None else self._started_at)
            expired = reference is not None and (
                now - reference >= self._stale_timeout_s)
        if expired:
            if self._stale:
                return False
            self._stale = True
            self._stale_source = "auto"
            logger.warning("robot skill state expired after %.2fs without status",
                           self._stale_timeout_s, extra={"event_type": "skill"})
            await self._broadcast_current()
            return True
        if self._stale and self._stale_source == "auto":
            self._stale = False
            self._stale_source = "none"
            await self._broadcast_current()
            return True
        return False

    async def republish(self) -> None:
        await self._broadcast_current()

    async def run_watchdog(self, interval_s: float = 0.1) -> None:
        period = max(0.02, float(interval_s))
        while True:
            await asyncio.sleep(period)
            try:
                await self.check_stale()
            except Exception:
                logger.warning("skill stale watchdog failed", exc_info=True)

    def _allowed_ids(self) -> set[str]:
        catalog = self._catalog
        if catalog is None:
            return set()
        allowed = getattr(catalog, "allowed_ids", None)
        if callable(allowed):
            allowed = allowed()
        if not allowed:
            return set()
        try:
            return set(allowed)
        except TypeError:
            return set()

    def _available_policies(self) -> list[str]:
        catalog = self._catalog
        if catalog is None:
            return []
        policies = getattr(catalog, "policies", None)
        if callable(policies):
            policies = policies()
        if not policies:
            return []
        try:
            return [str(item) for item in policies if str(item or "").strip()]
        except TypeError:
            return []

    def _executable_entries(self, allowed: set[str]) -> list[str]:
        executable: list[str] = []
        seen: set[str] = set()
        entries = self._raw.get("executable_entries") or []
        if isinstance(entries, (list, tuple)):
            for item in entries:
                if not isinstance(item, str) or not item or item in seen:
                    continue
                if item not in allowed:
                    continue
                seen.add(item)
                executable.append(item)
        return executable

    def _filtered_entry(self, key: str, allowed: set[str]) -> str:
        entry = str(self._raw.get(key) or "")
        return entry if entry in allowed else ""

    @property
    def state_name(self) -> str:
        return str(self._raw.get("state") or "")

    @property
    def resetting(self) -> bool:
        return _as_bool(self._raw.get("resetting", False))

    @property
    def selected_skill_id(self) -> str:
        return self._filtered_entry("selected_entry", self._allowed_ids())

    @property
    def selected_entry_raw(self) -> str:
        """Robot's original selected_entry (may be a non-motion entry)."""
        return str(self._raw.get("selected_entry") or "")

    @property
    def active_skill_id(self) -> str:
        return self._filtered_entry("active_entry", self._allowed_ids())

    @property
    def active_policy(self) -> str:
        return str(self._raw.get("active_policy") or "")

    @property
    def executable_skill_ids(self) -> list[str]:
        return self._executable_entries(self._allowed_ids())

    def _build(self) -> skill_pb2.SkillState:
        allowed = self._allowed_ids()
        raw = self._raw
        selected = str(raw.get("selected_entry") or "")
        active = str(raw.get("active_entry") or "")

        return skill_pb2.SkillState(
            timestamp_ms=_as_int(raw.get("timestamp_ms")),
            state=str(raw.get("state") or ""),
            resetting=_as_bool(raw.get("resetting", False)),
            selected_skill=selected if selected in allowed else "",
            active_skill=active if active in allowed else "",
            switch_pending=_as_bool(raw.get("switch_pending", False)),
            playback_progress=_as_float(raw.get("playback_progress", 0.0)),
            executable_skills=self._executable_entries(allowed),
            can_return=_as_bool(raw.get("can_return", False)),
            stale=bool(self.stale),
            active_policy=str(raw.get("active_policy") or ""),
            available_policies=self._available_policies(),
        )

    def snapshot(self) -> Envelope:
        env = Envelope()
        env.header.timestamp_ms = int(time.time() * 1000)
        env.skill_state.CopyFrom(self._build())
        return env

    async def update_status(self, raw) -> bool:
        """Replace the cached robot snapshot and broadcast the projected state.

        Replayed bridge snapshots (``replayed: true``) are shown to clients but
        do not prove a fresh robot heartbeat: they neither refresh
        ``last_received`` nor clear stale/bridge-down. Only live status snapshots
        clear stale.
        """
        if not isinstance(raw, dict):
            return False
        replayed = bool(raw.get("replayed", False))
        self._raw = dict(raw)
        self._has_status = True
        if not replayed:
            self._last_received = self._clock()
            self._bridge_down = False
            self._stale = False
            self._stale_source = "none"
        await self._broadcast_current()
        return True
