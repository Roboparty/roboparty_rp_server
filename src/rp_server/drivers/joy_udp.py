# SPDX-License-Identifier: GPL-3.0
"""Publish gamepad state to the local ROS joy bridge over UDP.

Replaces the uinput virtual gamepad. rp_server stays ROS-free: it sends
named axis/button state to a small rclpy bridge that owns the /joy topic.
"""

import json
import logging
import os
import socket
from typing import Mapping, Optional

logger = logging.getLogger("rp_server.joy_udp")


class UdpJoyDriver:
    """Send full gamepad state to the joy bridge over localhost UDP."""

    def __init__(self, host=None, port=None):
        self._host = host or os.environ.get("RP_JOY_HOST", "127.0.0.1")
        self._port = int(port or os.environ.get("RP_JOY_UDP_PORT", "9123"))
        self._sock = None
        self._axes = {}
        self._buttons = {}
        self._forwarding = False

    def init(self) -> bool:
        try:
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            logger.info("joy state -> udp://%s:%s", self._host, self._port)
            return True
        except OSError as exc:
            logger.error("joy udp init failed: %s", exc)
            self._sock = None
            return False

    def deinit(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    @property
    def ready(self) -> bool:
        return self._sock is not None

    @property
    def device_path(self) -> str:
        return f"udp://{self._host}:{self._port}" if self._sock is not None else ""

    def send(self, axes: Optional[Mapping[str, float]] = None,
             buttons: Optional[Mapping[str, str]] = None):
        """Merge one control frame and publish the whole state in one datagram.

        Clients resend every field each frame, so sending per field would put
        ~16 datagrams of the gradually updated state on the wire per frame.
        Empty frames do not publish and must not keep stale input alive.
        """
        if not axes and not buttons:
            return
        for name, value in (axes or {}).items():
            self._set_axis(name, value)
        for name, state in (buttons or {}).items():
            self._set_button(name, state)
        # Publish only when a real control frame contributed input. Never
        # publish a neutral/default frame on behalf of a vanished pad.
        self._forwarding = True
        self._write()

    def _set_button(self, name: str, state: str):
        self._buttons[name.lower().strip()] = (
            "down" if str(state).lower() == "down" else "up")

    def _set_axis(self, name: str, value: float):
        try:
            clamped = max(-1.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            return
        self._axes[name.lower().strip()] = clamped

    def stop_forwarding(self) -> None:
        """Drop cached pad state and stop publishing without sending a fake frame."""
        self._axes.clear()
        self._buttons.clear()
        self._forwarding = False

    def reset(self):
        # Explicit reset/stop drops the stale pad state; it must not masquerade
        # as a fresh neutral control frame from the pad.
        self.stop_forwarding()

    def _write(self):
        if self._sock is None or not self._forwarding:
            return
        payload = json.dumps(
            {"axes": self._axes, "buttons": self._buttons}).encode()
        try:
            self._sock.sendto(payload, (self._host, self._port))
        except OSError as exc:
            logger.debug("joy udp send failed: %s", exc)
