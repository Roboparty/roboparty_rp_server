# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""ROS sidecar bridge: /imu over UDP and robot topics over a Unix socket.

Runs inside the ROS environment via ``rp-ros-bridge.service``. rp_server stays
ROS-free and talks to this process through a local Unix domain socket carrying
newline-delimited JSON messages. The bridge keeps the latest catalog and robot
status snapshots and replays them to every new/reconnected client, so a
restarted rp_server recovers them without restarting the robot or the inference
node.
"""

import json
import logging
import os
import queue
import selectors
import socket
import threading
import time

from .ros_bridge_client import DEFAULT_BRIDGE_SOCKET

logger = logging.getLogger("rp_server.ros_bridge")

IMU_ADDRESS = ("127.0.0.1", int(os.environ.get("RP_IMU_UDP_PORT", "9124")))
IMU_SENDER = "ros:/imu"
CATALOG_TOPIC = "/policy_catalog"
STATUS_TOPIC = "/robot_status"
IMU_TOPIC = "/imu"
MAX_LINE_BYTES = 1 << 20


def encode_imu(msg) -> bytes:
    q, g = msg.orientation, msg.angular_velocity
    return json.dumps({
        "received": time.monotonic(),
        "quat": [q.w, q.x, q.y, q.z],
        "ang_vel": [g.x, g.y, g.z],
    }).encode()


def encode_catalog(msg) -> dict:
    """Normalize a ROS PolicyCatalog message into the bridge JSON shape."""
    entries = []
    for entry in getattr(msg, "entries", None) or []:
        entries.append({
            "id": str(getattr(entry, "name", "") or ""),
            "kind": str(getattr(entry, "kind", "") or ""),
            "policy": str(getattr(entry, "policy", "") or ""),
            "shortcuts": [str(item) for item in (getattr(entry, "shortcuts", None) or [])],
        })
    return {"type": "catalog", "entries": entries}


def encode_status(msg) -> dict:
    """Normalize a ROS RobotStatus message into the bridge JSON shape.

    The bridge forwards the raw robot snapshot; skill filtering happens in
    rp_server. Every message is published (5 Hz heartbeat + changes), while
    only the newest one is kept as the replay snapshot.
    """
    stamp = getattr(msg, "stamp", None)
    sec = int(getattr(stamp, "sec", 0) or 0)
    nanosec = int(getattr(stamp, "nanosec", 0) or 0)
    try:
        progress = float(getattr(msg, "playback_progress", 0.0) or 0.0)
    except (TypeError, ValueError):
        progress = 0.0
    entries = getattr(msg, "executable_entries", None) or []
    return {
        "type": "status",
        "timestamp_ms": sec * 1000 + nanosec // 1_000_000,
        "state": str(getattr(msg, "state", "") or ""),
        "resetting": bool(getattr(msg, "resetting", False)),
        "active_policy": str(getattr(msg, "active_policy", "") or ""),
        "active_entry": str(getattr(msg, "active_entry", "") or ""),
        "selected_entry": str(getattr(msg, "selected_entry", "") or ""),
        "switch_pending": bool(getattr(msg, "switch_pending", False)),
        "playback_progress": progress,
        "executable_entries": [str(item) for item in entries],
        "can_return": bool(getattr(msg, "can_return", False)),
    }


class UnixLineBridge:
    """Threaded newline-delimited JSON server on a local Unix socket.

    ``publish(message, replay=True)`` stores the latest snapshot by message type
    and broadcasts it to every connected client. New connections receive all
    stored snapshots immediately. Future status/event notifications can be
    published through the same path, and inbound RPC lines are handed to
    ``on_message`` (which may return a dict reply or None).
    """

    def __init__(self, path: str | None = None, *, on_message=None):
        self.path = str(path or os.environ.get("RP_ROS_BRIDGE_SOCKET")
                        or DEFAULT_BRIDGE_SOCKET)
        self.on_message = on_message
        self._selector = None
        self._listener = None
        self._wake_r = None
        self._wake_w = None
        self._outbox: queue.SimpleQueue = queue.SimpleQueue()
        self._replays: dict[str, dict] = {}
        self._clients: dict[socket.socket, bytearray] = {}
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._thread = None

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return self
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if os.path.exists(self.path):
            os.unlink(self.path)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.setblocking(False)
        listener.bind(self.path)
        try:
            os.chmod(self.path, 0o660)
        except OSError:
            pass
        listener.listen(8)
        wake_r, wake_w = socket.socketpair()
        wake_r.setblocking(False)
        wake_w.setblocking(False)
        selector = selectors.DefaultSelector()
        selector.register(listener, selectors.EVENT_READ, None)
        selector.register(wake_r, selectors.EVENT_READ, "wake")
        self._listener = listener
        self._wake_r, self._wake_w = wake_r, wake_w
        self._selector = selector
        self._stopping.clear()
        self._thread = threading.Thread(target=self._serve, name="ros-bridge-socket",
                                        daemon=True)
        self._thread.start()
        logger.info("ROS bridge listening on %s", self.path)
        return self

    def stop(self):
        self._stopping.set()
        wake_w = self._wake_w
        if wake_w is not None:
            try:
                wake_w.send(b"x")
            except OSError:
                pass
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=2.0)
        selector, self._selector = self._selector, None
        if selector is not None:
            try:
                selector.close()
            except OSError:
                pass
        for conn in list(self._clients):
            self._close_client(conn)
        self._clients.clear()
        for sock in (self._wake_r, self._wake_w):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        self._wake_r = self._wake_w = None
        listener, self._listener = self._listener, None
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        try:
            if os.path.exists(self.path):
                os.unlink(self.path)
        except OSError:
            pass

    def publish(self, message: dict, *, replay: bool = False) -> None:
        if not isinstance(message, dict):
            return
        if replay and message.get("type"):
            with self._lock:
                self._replays[str(message["type"])] = message
        if self._listener is None:
            return
        self._outbox.put(message)
        self._wake()

    def _wake(self):
        wake_w = self._wake_w
        if wake_w is None:
            return
        try:
            wake_w.send(b"x")
        except BlockingIOError:
            pass
        except OSError:
            pass

    def _serve(self):
        selector = self._selector
        while not self._stopping.is_set():
            try:
                events = selector.select(timeout=0.2)
            except OSError:
                break
            for key, _ in events:
                if key.data is None:
                    self._accept()
                elif key.data == "wake":
                    self._drain_wake()
                    self._flush_outbox()
                else:
                    self._read_client(key.fileobj)
            if self._stopping.is_set():
                break

    def _drain_wake(self):
        wake_r = self._wake_r
        if wake_r is None:
            return
        try:
            while wake_r.recv(4096):
                pass
        except (BlockingIOError, OSError):
            pass

    def _accept(self):
        listener = self._listener
        while listener is not None:
            try:
                conn, _ = listener.accept()
            except BlockingIOError:
                return
            except OSError:
                return
            conn.settimeout(1.0)
            self._clients[conn] = bytearray()
            self._selector.register(conn, selectors.EVENT_READ, "client")
            with self._lock:
                replays = list(self._replays.values())
            for message in replays:
                self._send_json(conn, message)

    def _flush_outbox(self):
        while True:
            try:
                message = self._outbox.get_nowait()
            except queue.Empty:
                return
            for conn in list(self._clients):
                self._send_json(conn, message)

    def _send_json(self, conn, message: dict):
        try:
            line = json.dumps(message, separators=(",", ":"), ensure_ascii=False) + "\n"
            conn.sendall(line.encode("utf-8"))
        except (OSError, socket.timeout):
            self._close_client(conn)

    def _close_client(self, conn):
        self._clients.pop(conn, None)
        selector = self._selector
        if selector is not None:
            try:
                selector.unregister(conn)
            except (KeyError, ValueError, OSError):
                pass
        try:
            conn.close()
        except OSError:
            pass

    def _read_client(self, conn):
        buf = self._clients.get(conn)
        if buf is None:
            return
        try:
            data = conn.recv(4096)
        except socket.timeout:
            return
        except OSError:
            self._close_client(conn)
            return
        if not data:
            self._close_client(conn)
            return
        buf.extend(data)
        if len(buf) > MAX_LINE_BYTES:
            logger.warning("ROS bridge client line too large; closing connection")
            self._close_client(conn)
            return
        while True:
            newline = buf.find(b"\n")
            if newline < 0:
                break
            raw = bytes(buf[:newline])
            del buf[:newline + 1]
            if not raw.strip():
                continue
            self._handle_client_line(conn, raw)

    def _handle_client_line(self, conn, raw: bytes):
        try:
            message = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            logger.warning("ignoring invalid JSON line from rp_server")
            return
        if not isinstance(message, dict):
            return
        if self.on_message is None:
            return
        try:
            reply = self.on_message(message)
        except Exception:
            logger.warning("ROS bridge message handler failed", exc_info=True)
            return
        if isinstance(reply, dict):
            self._send_json(conn, reply)


class BridgeController:
    """Turns ROS callbacks into bridge channel messages."""

    def __init__(self, bridge: UnixLineBridge, *, send_imu=None):
        self.bridge = bridge
        self._send_imu = send_imu

    def on_catalog(self, msg):
        self.bridge.publish(encode_catalog(msg), replay=True)

    def on_status(self, msg):
        self.bridge.publish(encode_status(msg), replay=True)

    def on_imu(self, msg):
        if self._send_imu is not None:
            self._send_imu(encode_imu(msg))


def attach_node(node, controller: BridgeController, *, catalog_type, status_type,
                imu_type, catalog_qos, status_qos, imu_qos):
    """Wire ROS subscriptions on ``node``; types/QoS are injected for tests."""
    node.create_subscription(catalog_type, CATALOG_TOPIC, controller.on_catalog,
                             catalog_qos)
    node.create_subscription(status_type, STATUS_TOPIC, controller.on_status,
                             status_qos)
    node.create_subscription(imu_type, IMU_TOPIC, controller.on_imu, imu_qos)


def main():
    import rclpy
    from rclpy.executors import ExternalShutdownException
    from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
    from roboparty_inference.msg import PolicyCatalog, RobotStatus
    from sensor_msgs.msg import Imu

    rclpy.init()
    node = rclpy.create_node("rp_ros_bridge")
    bridge = UnixLineBridge().start()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        sender.setblocking(False)

        def send_imu(payload: bytes):
            try:
                sender.sendto(payload, IMU_ADDRESS)
            except BlockingIOError:
                pass

        controller = BridgeController(bridge, send_imu=send_imu)
        imu_qos = QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT)
        catalog_qos = QoSProfile(
            depth=1,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.TRANSIENT_LOCAL,
        )
        status_qos = QoSProfile(
            depth=1,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.TRANSIENT_LOCAL,
        )
        attach_node(node, controller, catalog_type=PolicyCatalog,
                    status_type=RobotStatus, imu_type=Imu,
                    catalog_qos=catalog_qos, status_qos=status_qos,
                    imu_qos=imu_qos)
        try:
            rclpy.spin(node)
        except (ExternalShutdownException, KeyboardInterrupt):
            pass
        finally:
            bridge.stop()
            node.destroy_node()
            rclpy.try_shutdown()


if __name__ == "__main__":
    main()
