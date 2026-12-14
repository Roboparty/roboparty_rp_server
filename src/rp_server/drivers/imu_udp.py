# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Local IMU stream. Silence is normal while inference is paused."""

import json
import logging
import math
import socket
import time

from ..ros_bridge import IMU_ADDRESS, IMU_SENDER

STALE_SECONDS = 1.0


class UdpImuDriver:
    def __init__(self, address=IMU_ADDRESS):
        self._address = address
        self._sock = None
        self._received = None

    def init(self, config: dict) -> bool:
        try:
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._sock.setblocking(False)
            self._sock.bind(self._address)
            return True
        except OSError:
            logging.getLogger(__name__).exception("Cannot listen for /imu on %s", self._address)
            self.deinit()
            return False

    def deinit(self):
        if self._sock is not None:
            self._sock.close()
            self._sock = None
        self._received = None

    @property
    def ready(self) -> bool:
        return self._received is not None and time.monotonic() - self._received < STALE_SECONDS

    def read_pending(self):
        if self._sock is None:
            return
        for _ in range(64):
            try:
                packet = self._sock.recv(1024)
            except BlockingIOError:
                return
            sample = self._decode(packet)
            if sample is not None:
                yield sample

    def read(self):
        return next(self.read_pending(), None)

    def _decode(self, packet):
        try:
            data = json.loads(packet)
            q, g, received = data["quat"], data["ang_vel"], data["received"]
            if not (isinstance(q, list) and len(q) == 4 and isinstance(g, list) and len(g) == 3):
                return None
            if not all(type(v) in (float, int) and math.isfinite(v) for v in [*q, *g, received]):
                return None
            # Both services run on the same host and share CLOCK_MONOTONIC.
            if not 0 <= time.monotonic() - received < STALE_SECONDS or not 0.99 < math.hypot(*q) < 1.01:
                return None
            if self._received is not None and received <= self._received:
                return None
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            return None
        self._received = received
        return {"quat": q, "ang_vel": g, "device_id": IMU_SENDER}
