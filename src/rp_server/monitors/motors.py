# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Motor state telemetry source (``MotorStates``).

Samples ``motors.get_states()`` once per tick; ``MotorErrorSource`` derives
error pushes from :attr:`last_states` so the driver is not polled twice.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

from ..protocol.codec import Envelope
from .common import now_ms

logger = logging.getLogger("rp_server.telemetry")

DEFAULT_STATE_HZ = 1
DEFAULT_ERROR_HZ = 10


class MotorStateSource:
    def __init__(self, motors, mock: bool = False,
                 state_hz: int = DEFAULT_STATE_HZ, error_hz: int = DEFAULT_ERROR_HZ,
                 on_sample=None):
        self._motors = motors
        self._mock = mock
        self._on_sample = on_sample
        self.state_period = 1.0 / max(state_hz, 1)
        self.sample_period = min(self.state_period, 1.0 / max(error_hz, 1))
        self.last_states: list[dict] = []
        self.last_message: Optional[Envelope] = None

    def sample(self) -> list[dict]:
        self.last_states = [] if self._mock else self._motors.get_states()
        return self.last_states

    @staticmethod
    def _message(states: list[dict]) -> Envelope:
        env = Envelope()
        env.header.timestamp_ms = now_ms()
        for state in states:
            motor = env.motors.motors.add()
            motor.id = state["id"]
            motor.position = state["position"]
            motor.speed = state["speed"]
            motor.torque = state["torque"]
            motor.temperature = state["temperature"]
            motor.error = state["error"]
            motor.mode = state["mode"]
            motor.response_count = state["response_count"]
        return env

    async def run(self, broadcast):
        next_state = 0.0
        # 从 True 起步：第一次读到空快照就要告警。
        was_reporting_states = True
        while True:
            states = self.sample()
            callback = self._on_sample
            if callback is not None:
                try:
                    result = callback(states)
                    if hasattr(result, "__await__"):
                        await result
                except Exception as exc:
                    logger.warning("motor state observer failed: %s", exc)
            now = time.monotonic()
            if now >= next_state:
                if states:
                    if not was_reporting_states:
                        logger.info("motor telemetry resumed")
                    # Keep the last good snapshot across a silent read, like
                    # ImuSource and BatterySource do.
                    self.last_message = self._message(states)
                    await broadcast(self.last_message)
                elif was_reporting_states:
                    # An empty snapshot would leave the oneof body unset, so the
                    # envelope would carry nothing but a header.
                    logger.warning("motor telemetry empty; not broadcasting")
                was_reporting_states = bool(states)
                next_state = now + self.state_period
            await asyncio.sleep(self.sample_period)
