# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Telemetry coordinator: owns clients and schedules the four sources.

Each source lives in its own module:
  * ``imu.py``          — 50Hz IMU samples
  * ``battery.py``      — 50Hz battery samples
  * ``motors.py``       — motor state sampling / 1Hz broadcasts
  * ``motor_errors.py`` — 10Hz error pushes derived from the same snapshot
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

from ..protocol.codec import Envelope
from .battery import BatterySource
from .imu import ImuSource
from .motor_errors import MotorErrorSource
from .motors import MotorStateSource

logger = logging.getLogger("rp_server.telemetry")


class TelemetryMonitor:

    def __init__(self, imu, bms, motors, config: dict, mock: bool = False,
                 recorder=None, observer=None, on_motor_states=None):
        tcfg = config.get("telemetry", {})
        self.clients: set[asyncio.Queue] = set()
        self.recorder = recorder
        self.observer = observer
        self._ws_intervals = {
            "imu": 1 / max(1, tcfg.get("imu_ws_hz", 10)),
            "battery": 1 / max(1, tcfg.get("battery_ws_hz", 1)),
        }
        self._next_send = {}
        self._imu_source = ImuSource(imu, mock, tcfg.get("imu_hz", 50))
        self._battery_source = BatterySource(bms, mock, tcfg.get("battery_hz", 50))
        self._motor_source = MotorStateSource(
            motors, mock, tcfg.get("motor_hz", 1), tcfg.get("error_hz", 10),
            on_sample=on_motor_states)
        self._error_source = MotorErrorSource(
            self._motor_source, tcfg.get("error_hz", 10))
        self._tasks: list[asyncio.Task] = []

    @property
    def last_imu(self) -> Optional[Envelope]:
        return self._imu_source.last_message

    @property
    def last_battery(self) -> Optional[Envelope]:
        return self._battery_source.last_message

    @property
    def last_motors(self) -> Optional[Envelope]:
        return self._motor_source.last_message

    @property
    def last_errors(self) -> list[Envelope]:
        return list(self._error_source.last_messages)

    def add_client(self, q: asyncio.Queue):
        self.clients.add(q)

    def remove_client(self, q: asyncio.Queue):
        self.clients.discard(q)

    async def next_for_client(self, queue: asyncio.Queue) -> Envelope:
        while True:
            msg = await queue.get()
            if msg.WhichOneof("body") != "imu":
                return msg
            # A slow socket may still have queued frames from before a pause.
            if self.last_imu is not None and 0 <= time.time_ns() // 1_000_000 - msg.header.timestamp_ms < 1000:
                return msg

    async def broadcast(self, msg: Envelope):
        if self.recorder is not None:
            self.recorder.record(msg)
        if self.observer is not None:
            try:
                result = self.observer(msg)
                if hasattr(result, "__await__"):
                    await result
            except Exception as exc:
                logger.warning("telemetry observer failed: %s", exc)
        body = msg.WhichOneof("body")
        if body in self._ws_intervals:
            now = time.monotonic()
            due = self._next_send.get(body, now)
            if now < due:
                return
            period = self._ws_intervals[body]
            # Keep the target cadence despite small polling delays; reset after silence.
            self._next_send[body] = due + period if now - due < period else now + period
        dead = []
        for q in self.clients:
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                # Slow client: drop the oldest telemetry sample, keep the
                # connection alive. Only give up if the queue is still full.
                try:
                    q.get_nowait()
                    q.put_nowait(msg)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    dead.append(q)
        for q in dead:
            self.clients.discard(q)

    async def start(self):
        if self._tasks:
            return
        self._tasks = [
            asyncio.create_task(source.run(self.broadcast))
            for source in (self._imu_source, self._battery_source,
                           self._motor_source, self._error_source)
        ]

    async def stop(self):
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()
