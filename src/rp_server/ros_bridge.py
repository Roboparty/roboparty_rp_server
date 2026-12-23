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

import inspect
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
EVENT_TOPIC = "/robot_events"
IMU_TOPIC = "/imu"
MAX_LINE_BYTES = 1 << 20
MAX_EVENT_HISTORY = 32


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


def encode_event(msg) -> dict:
    """Normalize a ROS RobotEvent message into the bridge JSON shape.

    The raw event is forwarded as-is; rp_server filters operations and maps it
    into ``SkillEvent``. ``joints`` stays on the bridge line for diagnostics.
    """
    stamp = getattr(msg, "stamp", None)
    sec = int(getattr(stamp, "sec", 0) or 0)
    nanosec = int(getattr(stamp, "nanosec", 0) or 0)
    try:
        code = int(getattr(msg, "code", 0) or 0)
    except (TypeError, ValueError):
        code = 0
    joints = getattr(msg, "joints", None) or []
    return {
        "type": "event",
        "operation": str(getattr(msg, "operation", "") or ""),
        "outcome": str(getattr(msg, "outcome", "") or ""),
        "final_result": bool(getattr(msg, "final_result", False)),
        "code": code,
        "message": str(getattr(msg, "message", "") or ""),
        "state": str(getattr(msg, "state", "") or ""),
        "timestamp_ms": sec * 1000 + nanosec // 1_000_000,
        "joints": [str(item) for item in joints],
    }


class UnixLineBridge:
    """Threaded newline-delimited JSON server on a local Unix socket.

    ``publish(message, replay=True)`` stores the latest snapshot by message type
    and broadcasts it to every connected client; ``history=N`` additionally
    keeps the last N messages for transient_local-style replay. New connections
    receive the stored snapshots and history immediately. Inbound RPC lines are
    handed to ``on_message``: it may return a dict reply immediately or accept a
    second ``reply`` callback for asynchronous responses (sent only to that
    client, thread-safely).

    Broadcasts and connection replays are ordered by a publish sequence: a new
    client's replay baseline is captured atomically with its stored snapshots,
    so messages queued before accept are never duplicated or reordered relative
    to the replay.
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
        self._history: list[dict] = []
        self._seq = 0
        self._client_floor: dict[socket.socket, int] = {}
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
        self._client_floor.clear()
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

    def publish(self, message: dict, *, replay: bool = False,
                history: int = 0) -> None:
        if not isinstance(message, dict):
            return
        with self._lock:
            self._seq += 1
            seq = self._seq
            if replay and message.get("type"):
                self._replays[str(message["type"])] = message
            if history > 0:
                self._history.append(message)
                overflow = len(self._history) - int(history)
                if overflow > 0:
                    del self._history[:overflow]
        if self._listener is None:
            return
        self._outbox.put((seq, None, message))
        self._wake()

    def _reply_to(self, conn, message: dict) -> None:
        if not isinstance(message, dict):
            return
        if self._listener is None:
            return
        self._outbox.put((None, conn, message))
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
            with self._lock:
                self._clients[conn] = bytearray()
                # Everything published up to this point is either in the replay
                # we send now or stale history; skip its queued outbox copy for
                # this client so replay and live broadcasts never interleave.
                self._client_floor[conn] = self._seq
                replays = list(self._replays.values()) + list(self._history)
            self._selector.register(conn, selectors.EVENT_READ, "client")
            for message in replays:
                # Mark replays without mutating the stored snapshot/history.
                replay = dict(message)
                replay["replayed"] = True
                self._send_json(conn, replay)

    def _flush_outbox(self):
        while True:
            try:
                seq, target, message = self._outbox.get_nowait()
            except queue.Empty:
                return
            if target is None:
                targets = list(self._clients)
            elif target in self._clients:
                targets = [target]
            else:
                targets = []
            for conn in targets:
                if target is None and seq is not None:
                    if seq <= self._client_floor.get(conn, -1):
                        continue
                self._send_json(conn, message)

    def _send_json(self, conn, message: dict):
        try:
            line = json.dumps(message, separators=(",", ":"), ensure_ascii=False) + "\n"
            conn.sendall(line.encode("utf-8"))
        except (OSError, socket.timeout):
            self._close_client(conn)

    def _close_client(self, conn):
        self._clients.pop(conn, None)
        self._client_floor.pop(conn, None)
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
            if self._accepts_reply(self.on_message):
                reply = self.on_message(message, lambda payload: self._reply_to(conn, payload))
            else:
                reply = self.on_message(message)
        except Exception:
            logger.warning("ROS bridge message handler failed", exc_info=True)
            return
        if isinstance(reply, dict):
            self._send_json(conn, reply)

    @staticmethod
    def _accepts_reply(handler) -> bool:
        try:
            sig = inspect.signature(handler)
        except (TypeError, ValueError):
            return False
        for param in sig.parameters.values():
            if param.kind == param.VAR_POSITIONAL:
                return True
        positional = [p for p in sig.parameters.values()
                      if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        return len(positional) >= 2


class RosServiceInvoker:
    """Call ROS service clients and normalize replies for the JSON channel.

    Polls the service future from a bridge worker thread while the main rclpy
    executor keeps spinning. Each call has an independent timeout so a stuck
    service never blocks the Unix socket loop or other requests.
    """

    METHODS = ("select_policy", "play_selected", "return_to_initial")

    def __init__(self, clients: dict, request_builders: dict, *,
                 timeout_s: float = 2.0, clock=time.monotonic,
                 sleep=time.sleep, poll_s: float = 0.01):
        self._clients = clients or {}
        self._request_builders = request_builders or {}
        self._timeout_s = max(0.05, float(timeout_s))
        self._clock = clock
        self._sleep = sleep
        self._poll_s = max(0.001, float(poll_s))

    def call(self, method: str, params=None) -> dict:
        params = params if isinstance(params, dict) else {}
        client = self._clients.get(method)
        builder = self._request_builders.get(method)
        if method not in self.METHODS or client is None or builder is None:
            return {"ok": False, "success": False, "code": 1,
                    "message": f"unknown ROS service: {method}"}
        try:
            request = builder(params)
        except Exception as exc:
            return {"ok": False, "success": False, "code": 1,
                    "message": f"invalid RPC params: {exc}"}
        deadline = self._clock() + self._timeout_s
        wait = getattr(client, "wait_for_service", None)
        if callable(wait):
            try:
                remaining = max(0.0, deadline - self._clock())
                if wait(timeout_sec=remaining) is False:
                    return self._timeout(method)
            except Exception:
                pass
        try:
            future = client.call_async(request)
        except Exception as exc:
            return {"ok": False, "success": False, "code": 99,
                    "message": f"{method} service call failed: {exc}"}
        while not future.done():
            now = self._clock()
            if now >= deadline:
                cancel = getattr(future, "cancel", None)
                if callable(cancel):
                    try:
                        cancel()
                    except Exception:
                        pass
                return self._timeout(method)
            self._sleep(min(self._poll_s, max(0.0, deadline - now)))
        try:
            response = future.result()
        except Exception as exc:
            return {"ok": False, "success": False, "code": 99,
                    "message": f"{method} service failed: {exc}"}
        return self._encode_response(method, response)

    @staticmethod
    def _timeout(method: str) -> dict:
        return {"ok": False, "success": False, "timeout": True, "code": 6,
                "message": f"{method} service timed out"}

    @staticmethod
    def _encode_response(method: str, response) -> dict:
        success = bool(getattr(response, "success", False))
        message = str(getattr(response, "message", "") or "")
        if method == "select_policy":
            try:
                code = int(getattr(response, "code", 0) or 0)
            except (TypeError, ValueError):
                code = 0
            return {
                "ok": True,
                "success": success,
                "code": code,
                "message": message,
                "selected_entry": str(getattr(response, "selected_entry", "") or ""),
            }
        return {
            "ok": True,
            "success": success,
            "code": 0 if success else 1,
            "message": message,
        }


class BridgeController:
    """Turns ROS callbacks and bridge RPC lines into channel messages."""

    def __init__(self, bridge: UnixLineBridge, *, send_imu=None, rpc_call=None):
        self.bridge = bridge
        self._send_imu = send_imu
        self._rpc_call = rpc_call

    def on_catalog(self, msg):
        self.bridge.publish(encode_catalog(msg), replay=True)

    def on_status(self, msg):
        self.bridge.publish(encode_status(msg), replay=True)

    def on_event(self, msg):
        self.bridge.publish(encode_event(msg), history=MAX_EVENT_HISTORY)

    def on_imu(self, msg):
        if self._send_imu is not None:
            self._send_imu(encode_imu(msg))

    def on_message(self, message, reply=None):
        if not isinstance(message, dict) or message.get("type") != "rpc":
            return None
        request_id = str(message.get("request_id") or "")
        method = str(message.get("method") or "")
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}
        if not params and message.get("name") is not None:
            params = {"name": message.get("name")}

        def _run():
            try:
                if self._rpc_call is None:
                    result = {"ok": False, "success": False, "code": 1,
                              "message": "ROS bridge RPC unavailable"}
                else:
                    result = self._rpc_call(method, params)
                if not isinstance(result, dict):
                    result = {"ok": False, "success": False, "code": 99,
                              "message": "invalid RPC result"}
            except Exception as exc:
                logger.warning("ROS bridge RPC failed: %s", exc, exc_info=True)
                result = {"ok": False, "success": False, "code": 99,
                          "message": str(exc)}
            payload = {"type": "rpc_result", "request_id": request_id,
                       "method": method}
            payload.update(result)
            if reply is not None:
                reply(payload)
            else:
                self.bridge.publish(payload)

        if reply is None:
            _run()
        else:
            threading.Thread(target=_run, name="ros-bridge-rpc",
                             daemon=True).start()
        return None


def attach_node(node, controller: BridgeController, *, catalog_type, status_type,
                imu_type, catalog_qos, status_qos, imu_qos,
                event_type=None, event_qos=None):
    """Wire ROS subscriptions on ``node``; types/QoS are injected for tests."""
    node.create_subscription(catalog_type, CATALOG_TOPIC, controller.on_catalog,
                             catalog_qos)
    node.create_subscription(status_type, STATUS_TOPIC, controller.on_status,
                             status_qos)
    if event_type is not None:
        node.create_subscription(event_type, EVENT_TOPIC, controller.on_event,
                                 event_qos)
    node.create_subscription(imu_type, IMU_TOPIC, controller.on_imu, imu_qos)


def main():
    import rclpy
    from rclpy.executors import ExternalShutdownException
    from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
    from roboparty_inference.msg import PolicyCatalog, RobotEvent, RobotStatus
    from roboparty_inference.srv import SelectPolicy
    from sensor_msgs.msg import Imu
    from std_srvs.srv import Trigger

    rclpy.init()
    node = rclpy.create_node("rp_ros_bridge")
    bridge = UnixLineBridge()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        sender.setblocking(False)

        def send_imu(payload: bytes):
            try:
                sender.sendto(payload, IMU_ADDRESS)
            except BlockingIOError:
                pass

        select_client = node.create_client(SelectPolicy, "/select_policy")
        play_client = node.create_client(Trigger, "/play_selected")
        return_client = node.create_client(Trigger, "/return_to_initial")
        invoker = RosServiceInvoker(
            {
                "select_policy": select_client,
                "play_selected": play_client,
                "return_to_initial": return_client,
            },
            {
                "select_policy": lambda params: SelectPolicy.Request(
                    name=str(params.get("name") or "")),
                "play_selected": lambda params: Trigger.Request(),
                "return_to_initial": lambda params: Trigger.Request(),
            },
            timeout_s=float(os.environ.get("RP_SKILL_SERVICE_TIMEOUT_S", "2.0")),
        )
        controller = BridgeController(bridge, send_imu=send_imu,
                                      rpc_call=invoker.call)
        bridge.on_message = controller.on_message
        bridge.start()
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
        event_qos = QoSProfile(
            depth=32,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.TRANSIENT_LOCAL,
        )
        attach_node(node, controller, catalog_type=PolicyCatalog,
                    status_type=RobotStatus, imu_type=Imu,
                    catalog_qos=catalog_qos, status_qos=status_qos,
                    imu_qos=imu_qos, event_type=RobotEvent,
                    event_qos=event_qos)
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
