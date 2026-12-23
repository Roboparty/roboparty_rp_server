# SPDX-License-Identifier: GPL-3.0
"""Declarative robot status: the single place that answers "what is true now".

Every consumer (WebSocket push, HTTP status, the pad's status card) reads the
same object. Updates are coalesced: a field change broadcasts one full
snapshot, so a client never has to merge partial updates.
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Optional

from roboparty.v1 import status_pb2

from .codec import Envelope
from .enums import INFERENCE_STATE_BY_NAME, ROUTE_STATE_BY_NAME

logger = logging.getLogger("rp_server.status")



class StatusService:
    def __init__(self, *, notices=None, broadcast: Optional[Callable] = None):
        self._notices = notices
        self._broadcast = broadcast
        self._route = status_pb2.ROUTE_STATE_IDLE
        self._gamepad = status_pb2.GamepadStatus()
        self._inference = status_pb2.InferenceStatus(
            state=status_pb2.InferenceStatus.STATE_STOPPED)
        self._fields: dict[str, str] = {}
        self._extra_fields_provider = None

    def attach(self, broadcast) -> None:
        self._broadcast = broadcast

    def set_extra_fields_provider(self, provider) -> None:
        """Live truth fields (e.g. control stop latch) evaluated on every snapshot."""
        self._extra_fields_provider = provider

    # ------------------------------------------------------------------
    # Readers
    # ------------------------------------------------------------------

    def snapshot(self) -> Envelope:
        env = Envelope()
        env.status.CopyFrom(self._build())
        return env

    @property
    def route(self) -> str:
        for name, value in ROUTE_STATE_BY_NAME.items():
            if value == self._route:
                return name
        return "idle"

    @property
    def gamepad_present(self) -> bool:
        return self._gamepad.present

    @property
    def last_seq(self) -> int:
        return self._notices.last_seq if self._notices is not None else 0

    @property
    def inference_state(self) -> int:
        return self._inference.state

    @property
    def inference_policy(self) -> str:
        return self._inference.policy

    @property
    def gamepad_active(self) -> bool:
        return self._gamepad.present and self._gamepad.active

    def _build(self) -> status_pb2.RobotStatus:
        fields = dict(self._fields)
        if self._extra_fields_provider is not None:
            try:
                fields.update(self._extra_fields_provider() or {})
            except Exception as exc:
                logger.warning("status extra fields provider failed: %s", exc)
        return status_pb2.RobotStatus(
            seq=self._notices.last_seq if self._notices is not None else 0,
            updated_at_ms=int(time.time() * 1000),
            route=self._route,
            gamepad=self._gamepad,
            inference=self._inference,
            fields=[status_pb2.Field(key=key, value=str(value))
                    for key, value in fields.items()],
        )

    # ------------------------------------------------------------------
    # Writers
    # ------------------------------------------------------------------

    async def set_route(self, route: str) -> bool:
        value = ROUTE_STATE_BY_NAME.get(route)
        if value is None or value == self._route:
            return False
        self._route = value
        await self._publish()
        return True

    async def set_gamepad(self, present: bool, name: str = "",
                          device: str = "", active: bool = False,
                          last_input_ms: int = 0) -> bool:
        if (present == self._gamepad.present and name == self._gamepad.name
                and device == self._gamepad.device
                and active == self._gamepad.active
                and last_input_ms == self._gamepad.last_input_ms):
            return False
        self._gamepad.present = present
        self._gamepad.name = name
        self._gamepad.device = device
        self._gamepad.active = active
        self._gamepad.last_input_ms = last_input_ms
        await self._publish()
        return True

    async def set_inference(self, state: str, *, policy: str = "", pid: int = 0,
                            started_at_ms: int = 0, auto_started: bool = False,
                            fields: dict[str, str] | None = None) -> bool:
        mapped = INFERENCE_STATE_BY_NAME.get(state, status_pb2.InferenceStatus.STATE_UNSPECIFIED)
        fields = dict(fields or {})
        if (mapped == self._inference.state and policy == self._inference.policy
                and pid == self._inference.pid
                and started_at_ms == self._inference.started_at_ms
                and auto_started == self._inference.auto_started
                and fields == self._fields):
            return False
        self._inference.state = mapped
        self._inference.policy = policy
        self._inference.pid = pid
        self._inference.started_at_ms = started_at_ms
        self._inference.auto_started = auto_started
        self._fields = fields
        await self._publish()
        return True

    async def _publish(self) -> None:
        if self._broadcast is None:
            return
        try:
            await self._broadcast(self.snapshot())
        except Exception as exc:
            logger.warning("status broadcast failed: %s", exc)
