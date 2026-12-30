# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Skill execution service: gates, serialized orchestration and command results.

The pad sends ``SkillExecuteRequest`` / ``SkillAbortRequest`` protobuf frames.
rp_server validates permission, lease ownership, input route, stop latch, stale
state, robot inference state, catalog membership, active-skill lock and
executable list, then calls the bridge RPCs:

* execute: ``select_policy(skill_id)`` then ``play_selected()``; a play failure
  restores the previous *allowed* selection when possible, and never triggers
  an automatic return.
* abort: ``return_to_initial()`` while an allowed skill is active (including the
  progress == 1.0 hold-last-frame state).

Every request produces exactly one synchronous ``SkillCommandResult`` with the
request id echoed back. Only local gate/in-flight bookkeeping lives here; the
robot remains the final safety authority.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Optional

from ..auth.app_auth import AuthError
from .codec import Envelope

logger = logging.getLogger("rp_server.skill_service")

# rp_server skill error codes (see skill.proto / spec).
CODE_OK = 0
CODE_INVALID_STATE = 1
CODE_TIMEOUT = 6
CODE_NOT_A_SKILL = 20
CODE_NOT_EXECUTABLE = 21
CODE_BRIDGE_UNAVAILABLE = 22
CODE_SKILL_ACTIVE = 23


class SkillService:
    def __init__(self, *, access, bridge, catalog, state, lease,
                 route_provider: Optional[Callable[[], str]] = None,
                 status_route_provider: Optional[Callable[[], str]] = None,
                 clock: Callable[[], float] = time.monotonic,
                 rpc_timeout_s: float = 3.0,
                 assumed_active_ttl_s: float = 1.0,
                 lock: Optional[asyncio.Lock] = None):
        self._access = access
        self._bridge = bridge
        self._catalog = catalog
        self._state = state
        self._lease = lease
        self._route_provider = route_provider
        self._status_route_provider = status_route_provider
        self._clock = clock
        self._rpc_timeout_s = max(0.05, float(rpc_timeout_s))
        self._assumed_active_ttl_s = max(0.05, float(assumed_active_ttl_s))
        # Serializes execute/abort orchestration so two select/play sequences
        # can never interleave on the shared robot selection. Mode switching
        # may share this lock so those sequences cannot interleave either.
        self._lock = lock or asyncio.Lock()
        # After play_selected succeeds the robot's 5 Hz snapshot may lag a few
        # hundred ms; keep the skill reserved until the snapshot shows active.
        self._assumed_active: Optional[tuple[str, float]] = None

    # ------------------------------------------------------------------
    # In-flight / active bookkeeping
    # ------------------------------------------------------------------

    def _current_active(self) -> str:
        state_active = self._state.active_skill_id
        if state_active:
            # The robot snapshot is authoritative once it reports an active
            # allowed motion entry.
            self._assumed_active = None
            return state_active
        assumed = self._assumed_active
        if assumed is not None:
            skill_id, until = assumed
            if self._clock() < until:
                return skill_id
            self._assumed_active = None
        return ""

    def has_active_skill(self) -> bool:
        """True while an allowed skill is active (used to suppress normal input)."""
        return bool(self._current_active())

    # ------------------------------------------------------------------
    # Gates and helpers
    # ------------------------------------------------------------------

    def _route_ok(self) -> bool:
        route = self._route_provider() if self._route_provider is not None else "app"
        status_route = (self._status_route_provider()
                        if self._status_route_provider is not None else "app")
        if route != "app":
            return False
        # status route can lag at boot ("idle"); only gamepad is a hard block.
        return status_route != "gamepad"

    async def _check_gates(self, session, token) -> Optional[tuple[int, str]]:
        try:
            self._access.verify(token, "control")
        except AuthError as exc:
            return CODE_INVALID_STATE, str(exc) or "control scope required"
        owner = await self._lease.owner_session()
        if owner != session:
            return CODE_INVALID_STATE, "control lease required"
        if not self._route_ok():
            return CODE_INVALID_STATE, "input route is not app"
        if self._lease.stopped or getattr(self._lease, "fault", False):
            return CODE_INVALID_STATE, "software stop latched"
        if self._state.stale:
            return CODE_BRIDGE_UNAVAILABLE, "robot skill state is stale"
        if self._state.state_name != "inference" or self._state.resetting:
            return CODE_INVALID_STATE, "robot state is not inference"
        return None

    async def _rpc(self, method: str, params: Optional[dict] = None) -> dict:
        try:
            result = await self._bridge.rpc(
                method, dict(params or {}), timeout_s=self._rpc_timeout_s)
        except Exception as exc:
            logger.warning("skill RPC %s failed: %s", method, exc,
                           extra={"event_type": "skill"})
            return {
                "ok": False,
                "success": False,
                "unavailable": True,
                "code": CODE_BRIDGE_UNAVAILABLE,
                "message": f"ROS bridge unavailable: {exc}",
            }
        if not isinstance(result, dict):
            return {
                "ok": False,
                "success": False,
                "unavailable": True,
                "code": CODE_BRIDGE_UNAVAILABLE,
                "message": "ROS bridge returned an invalid RPC result",
            }
        return result

    @staticmethod
    def _rpc_failure(result: dict) -> Optional[tuple[int, str]]:
        if result.get("unavailable"):
            return (CODE_BRIDGE_UNAVAILABLE,
                    str(result.get("message") or "ROS bridge unavailable"))
        if result.get("timeout"):
            return (CODE_TIMEOUT,
                    str(result.get("message") or "ROS service timed out"))
        if not result.get("ok", False):
            try:
                code = int(result.get("code") or 0)
            except (TypeError, ValueError):
                code = 0
            if code <= 0:
                code = CODE_INVALID_STATE
            return (code, str(result.get("message") or "ROS bridge RPC failed"))
        if not result.get("success", False):
            message = str(result.get("message") or "")
            try:
                code = int(result.get("code") or 0)
            except (TypeError, ValueError):
                code = 0
            if code <= 0:
                code = CODE_INVALID_STATE
            return (code, message or "robot rejected the request")
        return None

    @staticmethod
    def _result(request_id, skill_id: str, operation: str, accepted: bool,
                code: int, message: str) -> Envelope:
        env = Envelope()
        env.header.timestamp_ms = time.time_ns() // 1_000_000
        result = env.skill_command_result
        result.request_id = str(request_id or "")
        result.skill_id = str(skill_id or "")
        result.operation = operation
        result.accepted = bool(accepted)
        result.code = max(0, int(code)) & 0xFFFFFFFF
        result.message = str(message or "")
        return env

    async def _restore_selection(self, previous: str, current: str) -> None:
        if not previous or previous == current:
            return
        result = await self._rpc("select_policy", {"name": previous})
        failure = self._rpc_failure(result)
        if failure is not None:
            logger.warning("failed to restore previous selection %s: %s",
                           previous, failure[1], extra={"event_type": "skill"})
        else:
            logger.info("restored previous selection: %s", previous,
                        extra={"event_type": "skill"})

    # ------------------------------------------------------------------
    # Requests
    # ------------------------------------------------------------------

    async def handle(self, session, token, env: Envelope) -> list[Envelope]:
        body = env.WhichOneof("body")
        if body == "skill_execute":
            req = env.skill_execute
            return [await self._execute(session, token, req.request_id,
                                        req.skill_id)]
        if body == "skill_abort":
            req = env.skill_abort
            return [await self._abort(session, token, req.request_id)]
        return []

    async def _execute(self, session, token, request_id,
                       skill_id: str) -> Envelope:
        skill_id = str(skill_id or "")

        def reject(code: int, message: str) -> Envelope:
            return self._result(request_id, skill_id, "execute", False,
                                code, message)

        async with self._lock:
            gate = await self._check_gates(session, token)
            if gate is not None:
                return reject(*gate)
            if not skill_id or skill_id not in self._catalog.allowed_ids:
                return reject(CODE_NOT_A_SKILL,
                              f"skill is not an allowed motion skill: {skill_id}")
            active = self._current_active()
            if active:
                return reject(CODE_SKILL_ACTIVE,
                              f"another skill is active: {active}")
            if skill_id not in self._state.executable_skill_ids:
                return reject(CODE_NOT_EXECUTABLE,
                              f"skill is not executable right now: {skill_id}")

            # Restore the robot's raw selection too: the default selection is
            # often a non-motion entry filtered out of SkillState.
            previous_selected = self._state.selected_entry_raw
            select_result = await self._rpc("select_policy", {"name": skill_id})
            failure = self._rpc_failure(select_result)
            if failure is not None:
                return reject(*failure)

            play_result = await self._rpc("play_selected", {})
            failure = self._rpc_failure(play_result)
            if failure is not None:
                await self._restore_selection(previous_selected, skill_id)
                return reject(*failure)

            self._assumed_active = (
                skill_id, self._clock() + self._assumed_active_ttl_s)
            message = str(play_result.get("message") or "") or "ok"
            logger.info("skill execute accepted: skill=%s request=%s",
                        skill_id, request_id, extra={"event_type": "skill"})
            return self._result(request_id, skill_id, "execute", True,
                                CODE_OK, message)

    async def _abort(self, session, token, request_id) -> Envelope:
        active = ""

        def reject(code: int, message: str) -> Envelope:
            return self._result(request_id, active, "abort", False,
                                code, message)

        async with self._lock:
            active = self._current_active()
            gate = await self._check_gates(session, token)
            if gate is not None:
                return reject(*gate)
            if not active:
                return reject(CODE_INVALID_STATE, "no active skill to abort")

            result = await self._rpc("return_to_initial", {})
            failure = self._rpc_failure(result)
            if failure is not None:
                return reject(*failure)
            self._assumed_active = None
            message = str(result.get("message") or "") or "ok"
            logger.info("skill abort accepted: skill=%s request=%s",
                        active, request_id, extra={"event_type": "skill"})
            return self._result(request_id, active, "abort", True,
                                CODE_OK, message)
