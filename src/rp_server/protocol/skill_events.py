# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Skill event service: filtered /robot_events notifications.

The robot publishes operation results on /robot_events for button input, ROS
services and internal tasks. Only the three skill operations
(``select_policy`` / ``play_selected`` / ``return_to_initial``) are exposed to
the pad as ``SkillEvent``; rp_server never fabricates lifecycle events or a
request id. Events are auxiliary error/final-result hints, while SkillState
snapshots remain the primary state source.
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Optional

from roboparty.v1 import skill_pb2

from .codec import Envelope

logger = logging.getLogger("rp_server.skill_events")

SKILL_EVENT_OPERATIONS = frozenset(
    ("select_policy", "play_selected", "return_to_initial")
)


def _as_bool(value) -> bool:
    return bool(value)


def _as_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def encode_skill_event(raw: dict) -> Optional[skill_pb2.SkillEvent]:
    """Map a raw bridge event line to SkillEvent, or None when not a skill op."""
    if not isinstance(raw, dict):
        return None
    operation = str(raw.get("operation") or "")
    if operation not in SKILL_EVENT_OPERATIONS:
        return None
    return skill_pb2.SkillEvent(
        operation=operation,
        outcome=str(raw.get("outcome") or ""),
        final_result=_as_bool(raw.get("final_result", False)),
        code=max(0, _as_int(raw.get("code"))) & 0xFFFFFFFF,
        message=str(raw.get("message") or ""),
        state=str(raw.get("state") or ""),
        timestamp_ms=max(0, _as_int(raw.get("timestamp_ms"))),
    )


class SkillEventService:
    def __init__(self, *, broadcast: Optional[Callable] = None):
        self._broadcast = broadcast

    def attach(self, broadcast) -> None:
        self._broadcast = broadcast

    async def handle(self, raw: dict) -> bool:
        """Broadcast a filtered SkillEvent; returns True when forwarded."""
        event = encode_skill_event(raw)
        if event is None:
            return False
        env = Envelope()
        env.header.timestamp_ms = time.time_ns() // 1_000_000
        env.skill_event.CopyFrom(event)
        if self._broadcast is not None:
            try:
                await self._broadcast(env)
            except Exception as exc:
                logger.warning("skill event broadcast failed: %s", exc)
        return True
