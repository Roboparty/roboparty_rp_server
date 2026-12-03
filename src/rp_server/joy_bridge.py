#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0
"""rclpy bridge: rp_server UDP joy state -> sensor_msgs/Joy on /joy.

Runs in the ROS environment under rp-joy-bridge.service. rp_server itself
stays ROS-free and only sends UDP datagrams.
"""

import json
import os
import socket
import sys

try:
    import rclpy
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
        self._sock.setblocking(False)
        self._publish()
        self.create_timer(0.02, self._poll)
        self.get_logger().info(f"rp joy bridge listening on udp 127.0.0.1:{port}")

    def _poll(self):
        updated = False
        while True:
            try:
                data, _ = self._sock.recvfrom(65535)
            except BlockingIOError:
                break
            except OSError:
                break
            try:
                state = json.loads(data)
            except (ValueError, TypeError):
                continue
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
            updated = True
        if updated:
            self._publish()

    def _publish(self):
        msg = Joy()
        msg.axes = list(self._axes)
        msg.buttons = list(self._buttons)
        self._pub.publish(msg)


def main():
    rclpy.init()
    node = JoyBridge(int(os.environ.get("RP_JOY_UDP_PORT", "9123")))
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
