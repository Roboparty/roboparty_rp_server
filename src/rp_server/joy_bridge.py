#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0
"""rclpy bridge: rp_server UDP joy state -> sensor_msgs/Joy on /joy.

Runs in the ROS environment under rp-joy-bridge.service. rp_server itself
stays ROS-free and only sends UDP datagrams.

Publishing is driven by packet arrival, not by a poll timer: the old 20 ms
timer quantised every frame to 20-27 ms, merged ~20 % of the app's frames,
and got later still when the control/inference RT threads crowded the CPU.
"""

import fcntl
import json
import os
import select
import socket
import struct
import sys
import threading
import time

try:
    import rclpy
    from rclpy.executors import ExternalShutdownException
    from rclpy.node import Node
    from sensor_msgs.msg import Joy
except ImportError as exc:  # pragma: no cover - ROS is required at runtime
    print(f"joy_bridge: rclpy/sensor_msgs not available: {exc}", file=sys.stderr)
    raise SystemExit(1)

from .drivers.joy_map import normalise  # noqa: E402 - after the ROS guard
from .drivers.gamepad_probe import EVENT, EV_ABS, EV_KEY  # noqa: E402

# Order matches what joy_node publishes for an Xbox-style pad.
AXIS_ORDER = ("lx", "ly", "lt", "rx", "ry", "rt")
BTN_ORDER = ("a", "b", "x", "y", "lb", "rb", "ltb", "rtb",
             "select", "start", "mode", "ls", "rs",
             "du", "dd", "dl", "dr")
EXTRA_BTNS = 16

# Idle poll so the rx thread can notice stop() on Linux, where close() does
# not reliably interrupt a blocked select() in another thread. A datagram
# still wakes the thread immediately, so this costs no latency.
RX_IDLE_TIMEOUT_S = 0.2
# Bound one wake-up's drain so a continuously non-empty queue still publishes.
DRAIN_LIMIT = 64
# A dying rx thread is respawned, but no faster than this, and the caller is
# told how many times it happened so a permanently broken socket is visible.
RESTART_MIN_INTERVAL_S = 1.0
# Watchdog: the rx thread is the only publisher, so if it ever dies nothing
# would be published again. Check its liveness and the packet flow twice a
# second; a silent upstream gets a neutral frame so a dead app cannot leave
# the robot driving on the last command.
WATCHDOG_PERIOD_S = 0.2
STALE_TIMEOUT_S = 0.5
# rp_server owns route selection and publishes it here; missing means "app",
# the safe direction (the pad keeps working, the gamepad does not).
ROUTE_FLAG = os.environ.get("RP_JOY_ROUTE_FLAG", "/dev/shm/roboparty-joy-route")
ROUTE_POLL_S = 0.2
# Linux evdev axis codes used by an Xbox-style pad (F710 in X mode).
ABS = {"lx": 0x00, "ly": 0x01, "rx": 0x03, "ry": 0x04, "lt": 0x02, "rt": 0x05}
BTN = {
    0x130: "a", 0x131: "b", 0x133: "x", 0x134: "y",
    0x136: "lb", 0x137: "rb", 0x138: "ltb", 0x139: "rtb",
    0x13A: "select", 0x13B: "start", 0x13C: "mode",
    0x13D: "ls", 0x13E: "rs",
}
HAT = {0x10: ("du", "dd"), 0x11: ("dl", "dr")}

# EVIOCGABS: axes report their own min/max (the F710 triggers are 0..255,
# not ±32767), so normalising with a fixed scale breaks them.
ABSINFO = struct.Struct("6i")


def _index(name, order, extra_base):
    if name in order:
        return order.index(name)
    if name.startswith("btn_") and name[4:].isdigit():
        i = int(name[4:])
        if 0 <= i < EXTRA_BTNS:
            return extra_base + i
    return None


class JoyBridge(Node):
    def __init__(self, port):
        super().__init__("rp_joy_bridge")
        # 两个源各存一份状态，避免切路由时互相污染。
        self._axes = [0.0] * len(AXIS_ORDER)
        self._buttons = [0] * (len(BTN_ORDER) + EXTRA_BTNS)
        self._pad_axes = [0.0] * len(AXIS_ORDER)
        self._pad_buttons = [0] * (len(BTN_ORDER) + EXTRA_BTNS)
        self._pub = self.create_publisher(Joy, "/joy", 10)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", port))
        self._sock.setblocking(False)
        self._stop = threading.Event()
        # None until the first packet: silence only means "stop holding the
        # last command" after a session actually existed.
        self._last_rx = None
        self._stale = False
        self._last_restart = 0.0
        self._restarts = 0
        self._publish_failures = 0
        self._route = "app"
        # rclpy timer, UDP thread and evdev thread all touch axes/buttons.
        self._lock = threading.Lock()
        self._ranges = {}
        self._evdev_stop = threading.Event()
        # No initial neutral publish: /joy must only receive real source input.
        self._start_rx()
        self._evdev = threading.Thread(target=self._evdev_loop, name="joy-evdev",
                                       daemon=True)
        self._evdev.start()
        self.create_timer(ROUTE_POLL_S, self._refresh_route)
        self.create_timer(WATCHDOG_PERIOD_S, self._watchdog)
        self.get_logger().info(f"rp joy bridge listening on udp 127.0.0.1:{port}")

    def _start_rx(self):
        self._rx = threading.Thread(target=self._rx_loop, name="joy-rx", daemon=True)
        self._rx.start()

    def _refresh_route(self):
        route = "app"
        try:
            with open(ROUTE_FLAG, encoding="ascii") as stream:
                route = stream.read().strip() or "app"
        except OSError:
            route = "app"
        if route not in ("app", "gamepad"):
            route = "app"
        if route == self._route:
            return
        self._route = route
        # The sources must not blend: drop old source state without publishing
        # a synthetic neutral frame.
        self._zero(publish=False)
        self._stale = False
        self._last_rx = None
        self.get_logger().info(f"joy route -> {route}")

    def _watchdog(self):
        if self._stop.is_set():
            return
        if not self._rx.is_alive():
            now = time.monotonic()
            if now - self._last_restart < RESTART_MIN_INTERVAL_S:
                return
            self._last_restart = now
            self._restarts += 1
            self.get_logger().error(
                f"joy rx thread stopped; restarting it (restart #{self._restarts})")
            if self._restarts == 6:
                self.get_logger().error(
                    "joy rx thread keeps dying; the UDP socket may be broken")
            self._start_rx()
            return
        if self._last_rx is None or self._stale:
            return
        if time.monotonic() - self._last_rx < STALE_TIMEOUT_S:
            return
        self._stale = True
        if self._route != "app":
            return
        # No pad control signal: stop forwarding to inference. Do not publish
        # a neutral/default/stale-hold frame.
        self._zero(publish=False)
        self.get_logger().warning(
            f"no joy packets for {STALE_TIMEOUT_S * 1000:.0f} ms; stopped forwarding")

    def _evdev_loop(self):
        """Read the physical gamepad and publish only while it owns the route.

        The device is reopened on unplug so a receiver that enumerates as a
        different event node still works.
        """
        while not self._evdev_stop.is_set():
            path = self._find_gamepad()
            if path is None:
                self._evdev_stop.wait(1.0)
                continue
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                self._evdev_stop.wait(1.0)
                continue
            self._read_ranges(fd)
            self.get_logger().info(f"gamepad source: {path}")
            try:
                while not self._evdev_stop.is_set():
                    ready, _, _ = select.select([fd], [], [], 0.2)
                    if not ready:
                        continue
                    try:
                        data = os.read(fd, EVENT.size * 64)
                    except OSError:
                        break
                    if not data:
                        break
                    self._apply_evdev(data)
                    if self._route == "gamepad":
                        self._publish()
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass
                # The gamepad vanished while it owned the route: stop
                # forwarding instead of publishing a fake neutral frame.
                if self._route == "gamepad":
                    self._zero(publish=False)

    def _read_ranges(self, fd):
        ranges = {}
        for name, code in ABS.items():
            try:
                buf = ABSINFO.pack(0, 0, 0, 0, 0, 0)
                buf = fcntl.ioctl(fd, (2 << 30) | (ABSINFO.size << 16) |
                                  (ord("E") << 8) | (0x40 + code), buf)
                _value, lo, hi, _fuzz, _flat, _res = ABSINFO.unpack(buf)
            except OSError:
                continue
            if hi > lo:
                ranges[name] = (lo, hi)
        with self._lock:
            self._ranges = ranges

    @staticmethod
    def _find_gamepad():
        from .drivers.gamepad_probe import scan
        found = scan()
        return found.device if found is not None else None

    def _apply_evdev(self, data):
        with self._lock:
            for offset in range(0, len(data) - EVENT.size + 1, EVENT.size):
                _sec, _usec, kind, code, value = EVENT.unpack_from(data, offset)
                if kind == EV_ABS:
                    for name, axis in ABS.items():
                        if code == axis:
                            self._pad_axes[_index(name, AXIS_ORDER, 0)] = \
                                self._normalise(name, value)
                            break
                    else:
                        if code in HAT:
                            self._hat(code, value)
                elif kind == EV_KEY:
                    button = BTN.get(code)
                    if button is not None:
                        self._pad_buttons[_index(button, BTN_ORDER, len(BTN_ORDER))] = \
                            1 if value else 0

    def _normalise(self, name, value):
        return normalise(name, value, self._ranges)

    def _hat(self, code, value):
        low, high = HAT[code]
        for name in (low, high):
            self._pad_buttons[_index(name, BTN_ORDER, len(BTN_ORDER))] = 0
        if value < 0:
            self._pad_buttons[_index(low, BTN_ORDER, len(BTN_ORDER))] = 1
        elif value > 0:
            self._pad_buttons[_index(high, BTN_ORDER, len(BTN_ORDER))] = 1

    def _drain(self):
        """Apply what is already queued; the newest frame wins."""
        applied = 0
        while not self._stop.is_set() and applied < DRAIN_LIMIT:
            try:
                data = self._sock.recv(65535)
            except BlockingIOError:  # empty queue
                break
            # Other errors are fatal: the watchdog restarts the thread.
            self._apply(data)
            self._last_rx = time.monotonic()
            applied += 1
        return applied

    def _rx_loop(self):
        """Block on the socket; publish on arrival instead of waiting out a burst."""
        while not self._stop.is_set():
            try:
                ready, _, _ = select.select(
                    [self._sock], [], [], RX_IDLE_TIMEOUT_S)
            except (OSError, ValueError):  # closed under us by stop()
                return
            if not ready:
                continue
            if self._drain() == 0:
                return
            self._stale = False
            if self._route == "app":
                self._publish()

    def _apply(self, data):
        try:
            state = json.loads(data)
        except (ValueError, TypeError):
            return
        with self._lock:
            self._apply_json(state)

    def _apply_json(self, state):
        for name, value in (state.get("axes") or {}).items():
            i = _index(name, AXIS_ORDER, 0)
            if i is not None:
                try:
                    self._axes[i] = max(-1.0, min(1.0, float(value)))
                except (TypeError, ValueError):
                    pass
        for name, value in (state.get("buttons") or {}).items():
            i = _index(name, BTN_ORDER, len(BTN_ORDER))
            if i is not None:
                self._buttons[i] = 1 if str(value).lower() == "down" else 0

    def _zero(self, publish: bool = True):
        with self._lock:
            self._axes = [0.0] * len(AXIS_ORDER)
            self._buttons = [0] * (len(BTN_ORDER) + EXTRA_BTNS)
            self._pad_axes = [0.0] * len(AXIS_ORDER)
            self._pad_buttons = [0] * (len(BTN_ORDER) + EXTRA_BTNS)
        if publish:
            self._publish()

    def _publish(self):
        with self._lock:
            if self._route == "gamepad":
                axes = list(self._pad_axes)
                buttons = list(self._pad_buttons)
            else:
                axes = list(self._axes)
                buttons = list(self._buttons)
        msg = Joy()
        msg.axes = axes
        msg.buttons = buttons
        try:
            self._pub.publish(msg)
        except Exception as exc:  # shutting down mid-flight, or a broken rmw
            self._publish_failures += 1
            if self._publish_failures % 100 == 1:
                self.get_logger().debug(
                    f"publish failed ({self._publish_failures}x): {exc}")

    def stop(self):
        # Let the rx thread notice the flag and exit on its own idle timeout
        # (<= RX_IDLE_TIMEOUT_S) before the fd disappears under it.
        self._stop.set()
        self._evdev_stop.set()
        self._rx.join(timeout=1.0)
        self._evdev.join(timeout=1.0)
        self._sock.close()


def main():
    rclpy.init()
    node = None
    try:
        node = JoyBridge(int(os.environ.get("RP_JOY_UDP_PORT", "9123")))
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        if node is not None:
            node.stop()
            node.destroy_node()
        try:
            rclpy.shutdown()
        except Exception:
            pass


if __name__ == "__main__":
    main()
