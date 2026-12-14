# SPDX-License-Identifier: GPL-3.0
"""Detect physical gamepads through /dev/input without a third-party library.

Two sources, in order: the joystick node (``/sys/class/input/js*``, present
even for a receiver whose handheld unit is switched off) and the capability
bits of an event node (absolute X/Y axes plus a south button), for devices that
never create a ``js*`` node. The receiver can renumber after a replug, so
nothing is keyed on a fixed path.
"""

from __future__ import annotations

import array
import fcntl
import glob
import os
import struct
from dataclasses import dataclass

EV_KEY = 0x01
EV_ABS = 0x03
EVENT = struct.Struct("llHHi")
ABS_X = 0x00
ABS_Y = 0x01
BTN_SOUTH = 0x130

_ABS_BYTES = 8      # ABS_CNT is 0x40, so 8 bytes cover every axis bit
_KEY_BYTES = 96     # BTN_SOUTH (0x130) lives inside the first 96 bytes


def _ioc(direction: int, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord("E") << 8) | nr


def _bits(fd: int, ev: int, size: int) -> bytes:
    buf = array.array("B", [0] * size)
    fcntl.ioctl(fd, _ioc(2, 0x20 + ev, size), buf, True)
    return bytes(buf)


def _name(fd: int) -> str:
    buf = array.array("B", [0] * 256)
    fcntl.ioctl(fd, _ioc(2, 0x06, 256), buf, True)
    raw = bytes(buf).split(b"\0", 1)[0]
    return raw.decode("utf-8", "replace")


@dataclass(frozen=True)
class Gamepad:
    device: str
    name: str


def is_gamepad(path: str) -> Gamepad | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        abs_bits = _bits(fd, EV_ABS, _ABS_BYTES)
        key_bits = _bits(fd, EV_KEY, _KEY_BYTES)
        has_xy = (abs_bits[ABS_X // 8] >> (ABS_X % 8)) & 1 and \
                 (abs_bits[ABS_Y // 8] >> (ABS_Y % 8)) & 1
        has_south = (key_bits[BTN_SOUTH // 8] >> (BTN_SOUTH % 8)) & 1
        if has_xy and has_south:
            return Gamepad(device=path, name=_name(fd))
        return None
    except OSError:
        return None
    finally:
        os.close(fd)


def scan(dev_dir: str = "/dev/input", prefer: str = "") -> Gamepad | None:
    """Return the first gamepad, preferring the configured device path.

    Presence comes from the joystick node first: a wireless receiver whose
    handheld unit is switched off still enumerates as ``jsN`` but reports no key
    bits, and this design treats "plugged in" as ownership.
    """
    if prefer:
        found = _from_js(prefer) or is_gamepad(prefer)
        if found is not None:
            return found
    for js in sorted(glob.glob("/sys/class/input/js*")):
        found = _from_js(js)
        if found is not None:
            return found
    for path in sorted(glob.glob(os.path.join(dev_dir, "event*"))):
        found = is_gamepad(path)
        if found is not None:
            return found
    return None


def _from_js(js_path: str) -> Gamepad | None:
    """Map a jsN node (from /sys or /dev) to its event node."""
    event = _event_for(os.path.realpath(os.path.join(js_path, "device")))
    if event is None or not os.path.exists(event):
        return None
    return Gamepad(device=event, name=_sys_name(js_path))


def _event_for(input_device: str) -> str | None:
    for event in glob.glob("/sys/class/input/event*"):
        if os.path.realpath(os.path.join(event, "device")) == input_device:
            return os.path.join("/dev/input", os.path.basename(event))
    return None


def _sys_name(node: str) -> str:
    try:
        with open(os.path.join(node, "device", "name"), encoding="utf-8") as stream:
            return stream.read().strip()
    except OSError:
        return ""
