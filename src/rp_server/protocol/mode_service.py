# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Motion-mode switching (walk/run/follow) over the skill policy RPCs.

Mode switching uses the same robot calls as skill playback
(``select_policy`` + ``play_selected``); rp_server only adds mode-specific
gates and exposes a dedicated request/result so skill playback state and mode
switching cannot be confused.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Optional

from ..auth.app_auth import AuthError
from .codec import Envelope

logger = logging.getLogger("rp_server.mode_service")

CODE_OK = 0
CODE_INVALID_STATE = 1
CODE_TIMEOUT = 6
CODE_NOT_A_MODE = 20
CODE_NOT_AVAILABLE = 21
CODE_BRIDGE_UNAVAILABLE = 22
CODE_SKILL_ACTIVE = 23
CODE_SWITCH_PENDING = 24

MODE_POLICIES = ("default", "amp", "soft")


class ModeSwitchService:
    def __init__(self, *, access, bridge, catalog, state, lease,
                 route_provider: Optional[Callable[[], str]] = None,
                 status_route_provider: Optional[Callable[[], str]] = None,
                 clock: Callable[[], float] = time.monotonic,
                 rpc_timeout_s: float = 3.0,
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
        self._lock = lock or asyncio.Lock()

    def _route_ok(self) -> bool:
        route = self._route_provider() if self._route_provider is not None else "app"
        status_route = (self._status_route_provider()
                        if self._status_route_provider is not None else "app")
        return route == "app" and status_route != "gamepad"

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
        if self._state.stale or self._state.missing:
            return CODE_BRIDGE_UNAVAILABLE, "robot skill state is stale"
        if self._state.state_name != "inference" or self._state.resetting:
            return CODE_INVALID_STATE, "robot state is not inference"
        if self._state.active_skill_id:
            return CODE_SKILL_ACTIVE, "an active skill must return before switching mode"
        if self._state.switch_pending:
            return CODE_SWITCH_PENDING, "another mode switch is pending"
        return None

    async def _rpc(self, method: str, params: Optional[dict] = None) -> dict:
        try:
            result = await self._bridge.rpc(
                method, dict(params or {}), timeout_s=self._rpc_timeout_s)
        except Exception as exc:
            logger.warning("mode RPC %s failed: %s", method, exc,
                           extra={"event_type": "mode"})
            return {
                "ok": False, "success": False, "unavailable": True,
                "code": CODE_BRIDGE_UNAVAILABLE,
                "message": f"ROS bridge unavailable: {exc}",
            }
        if not isinstance(result, dict):
            return {
                "ok": False, "success": False, "unavailable": True,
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
    def _result(request_id, policy: str, accepted: bool, code: int,
                message: str) -> Envelope:
        env = Envelope()
        env.header.timestamp_ms = time.time_ns() // 1_000_000
        result = env.mode_switch_result
        result.request_id = str(request_id or "")
        result.policy = str(policy or "")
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
                           previous, failure[1], extra={"event_type": "mode"})

    async def handle(self, session, token, env: Envelope) -> list[Envelope]:
        if env.WhichOneof("body") != "mode_switch":
            return []
        req = env.mode_switch
        request_id = str(req.request_id or "")
        requested = str(req.policy or "").strip()
        target = requested.lower()

        def reject(code: int, message: str) -> Envelope:
            return self._result(request_id, requested, False, code, message)

        async with self._lock:
            gate = await self._check_gates(session, token)
            if gate is not None:
                return [reject(*gate)]
            if target not in MODE_POLICIES:
                return [reject(CODE_NOT_A_MODE,
                               f"policy is not a motion mode: {requested}")]
            available = {str(item).strip().lower()
                         for item in self._state.available_policies}
            if target not in available:
                return [reject(CODE_NOT_AVAILABLE,
                               f"mode is not loaded by the robot: {target}")]
            if target == self._state.active_policy.strip().lower():
                return [self._result(request_id, target, True, CODE_OK,
                                     "already active")]

            previous = self._state.selected_entry_raw
            select_result = await self._rpc("select_policy", {"name": target})
            failure = self._rpc_failure(select_result)
            if failure is not None:
                return [reject(*failure)]

            play_result = await self._rpc("play_selected", {})
            failure = self._rpc_failure(play_result)
            if failure is not None:
                await self._restore_selection(previous, target)
                return [reject(*failure)]

            message = str(play_result.get("message") or "") or "ok"
            logger.info("mode switch accepted: mode=%s request=%s",
                        target, request_id, extra={"event_type": "mode"})
            return [self._result(request_id, target, True, CODE_OK, message)]
