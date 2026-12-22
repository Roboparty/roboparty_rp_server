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
                 clock: Optional[Callable[[], float]] = None):
        self._catalog = catalog
        self._broadcast = broadcast
        self._clock = clock or time.monotonic
        self._raw: dict = {}
        self._has_status = False
        self._last_received: Optional[float] = None

    def attach(self, broadcast) -> None:
        self._broadcast = broadcast

    @property
    def last_received_at(self) -> Optional[float]:
        """Clock reading of the latest robot snapshot; None before any status."""
        return self._last_received

    @property
    def stale(self) -> bool:
        # Stale-timeout detection is part of the reconnect/stale ticket.
        return False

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

    def _build(self) -> skill_pb2.SkillState:
        allowed = self._allowed_ids()
        raw = self._raw

        selected = str(raw.get("selected_entry") or "")
        active = str(raw.get("active_entry") or "")

        executable: list[str] = []
        seen: set[str] = set()
        entries = raw.get("executable_entries") or []
        if isinstance(entries, (list, tuple)):
            for item in entries:
                if not isinstance(item, str) or not item or item in seen:
                    continue
                if item not in allowed:
                    continue
                seen.add(item)
                executable.append(item)

        return skill_pb2.SkillState(
            timestamp_ms=_as_int(raw.get("timestamp_ms")),
            state=str(raw.get("state") or ""),
            resetting=_as_bool(raw.get("resetting", False)),
            selected_skill=selected if selected in allowed else "",
            active_skill=active if active in allowed else "",
            switch_pending=_as_bool(raw.get("switch_pending", False)),
            playback_progress=_as_float(raw.get("playback_progress", 0.0)),
            executable_skills=executable,
            can_return=_as_bool(raw.get("can_return", False)),
            stale=self.stale,
        )

    def snapshot(self) -> Envelope:
        env = Envelope()
        env.header.timestamp_ms = int(time.time() * 1000)
        env.skill_state.CopyFrom(self._build())
        return env

    async def update_status(self, raw) -> bool:
        """Replace the cached robot snapshot and broadcast the projected state."""
        if not isinstance(raw, dict):
            return False
        self._raw = dict(raw)
        self._has_status = True
        self._last_received = self._clock()
        if self._broadcast is not None:
            try:
                await self._broadcast(self.snapshot())
            except Exception as exc:
                logger.warning("skill state broadcast failed: %s", exc)
        return True
