#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0
"""rclpy bridge: rp_server UDP joy state -> sensor_msgs/Joy on /joy.

Runs in the ROS environment under rp-joy-bridge.service. rp_server itself
stays ROS-free and only sends UDP datagrams.

Publishing is driven by packet arrival, not by a poll timer: the old 20 ms
timer quantised every frame to 20-27 ms, merged ~20 % of the app's frames,
and got later still when the control/inference RT threads crowded the CPU.
"""

import json
import os
import socket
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

# Order matches what joy_node publishes for an Xbox-style pad.
AXIS_ORDER = ("lx", "ly", "lt", "rx", "ry", "rt")
BTN_ORDER = ("a", "b", "x", "y", "lb", "rb", "ltb", "rtb",
             "select", "start", "mode", "ls", "rs",
             "du", "dd", "dl", "dr")
EXTRA_BTNS = 16

# rp_server sends one datagram per axis/button change, so a single app frame
# arrives as a burst of up to ~18 packets. Wait this long for the burst to
# finish, then publish one coherent frame.
BURST_GAP_S = 0.001
# Idle poll so the rx thread can notice stop() on Linux, where close() does
# not reliably interrupt a blocked recvfrom in another thread. A datagram
# still wakes the thread immediately, so this costs no latency.
RX_IDLE_TIMEOUT_S = 0.2
# A dying rx thread is respawned, but no faster than this, and the caller is
# told how many times it happened so a permanently broken socket is visible.
RESTART_MIN_INTERVAL_S = 1.0
# Watchdog: the rx thread is the only publisher, so if it ever dies nothing
# would be published again. Check its liveness and the packet flow twice a
# second; a silent upstream gets a neutral frame so a dead app cannot leave
# the robot driving on the last command.
WATCHDOG_PERIOD_S = 0.2
STALE_TIMEOUT_S = 0.5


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
        self._axes = [0.0] * len(AXIS_ORDER)
        self._buttons = [0] * (len(BTN_ORDER) + EXTRA_BTNS)
        self._pub = self.create_publisher(Joy, "/joy", 10)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", port))
        self._sock.settimeout(RX_IDLE_TIMEOUT_S)
        self._stop = threading.Event()
        # None until the first packet: silence only means "stop holding the
        # last command" after a session actually existed.
        self._last_rx = None
        self._stale = False
        self._last_restart = 0.0
        self._restarts = 0
        self._publish_failures = 0
        self._publish()
        self._start_rx()
        self.create_timer(WATCHDOG_PERIOD_S, self._watchdog)
        self.get_logger().info(f"rp joy bridge listening on udp 127.0.0.1:{port}")

    def _start_rx(self):
        self._rx = threading.Thread(target=self._rx_loop, name="joy-rx", daemon=True)
        self._rx.start()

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
        self.get_logger().warning(
            f"no joy packets for {STALE_TIMEOUT_S * 1000:.0f} ms; publishing neutral")
        self._zero()

    def _rx_loop(self):
        """Block on the socket; publish once per burst instead of every 20 ms."""
        while not self._stop.is_set():
            try:
                self._apply(self._sock.recv(65535))
            except socket.timeout:
                continue
            except OSError:
                return
            self._last_rx = time.monotonic()
            # Let the rest of this burst land before publishing.
            self._sock.settimeout(BURST_GAP_S)
            try:
                while not self._stop.is_set():
                    self._apply(self._sock.recv(65535))
                    self._last_rx = time.monotonic()
            except (socket.timeout, OSError):
                pass
            finally:
                self._sock.settimeout(RX_IDLE_TIMEOUT_S)
            self._stale = False
            self._publish()

    def _apply(self, data):
        try:
            state = json.loads(data)
        except (ValueError, TypeError):
            return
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

    def _zero(self):
        self._axes = [0.0] * len(AXIS_ORDER)
        self._buttons = [0] * (len(BTN_ORDER) + EXTRA_BTNS)
        self._publish()

    def _publish(self):
        msg = Joy()
        msg.axes = list(self._axes)
        msg.buttons = list(self._buttons)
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
        self._rx.join(timeout=1.0)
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
