# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 mustaf-osman (https://github.com/mustaf-osman)
# Copyright (C) 2026 wentywenty (https://github.com/wentywenty)

"""No-op joy driver.

The real gamepad path is drivers/joy_udp.py: rp_server sends named axis and
button state over UDP to a small ROS bridge that publishes sensor_msgs/Joy.
No /dev/input (uinput) device is created anymore.
"""

import logging

logger = logging.getLogger("rp_server.joy")


class DisabledJoyDriver:
    """No-op joy driver. No input device is created."""

    def __init__(self) -> None:
        self._ready = False

    def init(self) -> bool:
        self._ready = True
        logger.info("virtual joystick disabled; joy state is not published")
        return True

    def deinit(self) -> None:
        self._ready = False

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def device_path(self) -> str:
        return ""

    def set_button(self, name: str, state: str) -> None:
        pass

    def set_axis(self, name: str, value: float) -> None:
        pass

    def reset(self) -> None:
        pass
