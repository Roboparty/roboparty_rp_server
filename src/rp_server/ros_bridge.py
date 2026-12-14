# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Forward inference's /imu to the local ROS-free server."""

import json
import os
import socket
import time

IMU_ADDRESS = ("127.0.0.1", int(os.environ.get("RP_IMU_UDP_PORT", "9124")))
IMU_SENDER = "ros:/imu"


def encode_imu(msg) -> bytes:
    q, g = msg.orientation, msg.angular_velocity
    return json.dumps({
        "received": time.monotonic(),
        "quat": [q.w, q.x, q.y, q.z],
        "ang_vel": [g.x, g.y, g.z],
    }).encode()


def main():
    import rclpy
    from rclpy.executors import ExternalShutdownException
    from rclpy.qos import QoSProfile, ReliabilityPolicy
    from sensor_msgs.msg import Imu

    rclpy.init()
    node = rclpy.create_node("rp_ros_bridge")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        sender.setblocking(False)

        def forward(msg):
            try:
                sender.sendto(encode_imu(msg), IMU_ADDRESS)
            except BlockingIOError:
                pass

        qos = QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT)
        node.create_subscription(Imu, "/imu", forward, qos)
        try:
            rclpy.spin(node)
        except (ExternalShutdownException, KeyboardInterrupt):
            pass
        finally:
            node.destroy_node()
            rclpy.try_shutdown()


if __name__ == "__main__":
    main()
