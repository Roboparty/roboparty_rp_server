# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""ROS sidecar Unix socket channel, catalog encoding and fake-ROS wiring."""

import json
import socket
import threading
import time
from types import SimpleNamespace

from rp_server.ros_bridge import (
    BridgeController,
    UnixLineBridge,
    attach_node,
    encode_catalog,
    encode_event,
    encode_imu,
    encode_status,
)


def _catalog(*entries):
    return SimpleNamespace(entries=[
        SimpleNamespace(name=name, kind=kind, policy=policy,
                        shortcuts=list(shortcuts))
        for name, kind, policy, shortcuts in entries
    ])


def _connect(path):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(2.0)
    sock.connect(str(path))
    return sock


def _recv_json(sock):
    data = b""
    while b"\n" not in data:
        chunk = sock.recv(4096)
        assert chunk, "bridge closed before sending a line"
        data += chunk
    return json.loads(data.split(b"\n", 1)[0])


def _recv_jsons(sock, count):
    data = b""
    messages = []
    while len(messages) < count:
        chunk = sock.recv(4096)
        assert chunk, "bridge closed before sending a line"
        data += chunk
        while b"\n" in data and len(messages) < count:
            line, data = data.split(b"\n", 1)
            messages.append(json.loads(line))
    return messages


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_catalog_encoding_preserves_raw_entries_and_kinds():
    payload = encode_catalog(_catalog(
        ("wave/motion/wave", "motion", "wave", ["LB"]),
        ("default/latent/foo", "latent", "default", []),
        ("default/live", "live", "default", []),
    ))
    assert payload["type"] == "catalog"
    assert payload["entries"] == [
        {"id": "wave/motion/wave", "kind": "motion", "policy": "wave",
         "shortcuts": ["LB"]},
        {"id": "default/latent/foo", "kind": "latent", "policy": "default",
         "shortcuts": []},
        {"id": "default/live", "kind": "live", "policy": "default",
         "shortcuts": []},
    ]


def _status(**overrides):
    values = dict(
        stamp=SimpleNamespace(sec=123, nanosec=456_000_000),
        state="inference",
        resetting=False,
        active_policy="wave",
        active_entry="wave/motion/wave",
        selected_entry="dance0/motion/dance0",
        switch_pending=True,
        playback_progress=0.5,
        executable_entries=["wave/motion/wave", "dance0/motion/dance0"],
        can_return=True,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_status_encoding_forwards_raw_snapshot_and_timestamp():
    payload = encode_status(_status(playback_progress=1.0))
    assert payload == {
        "type": "status",
        "timestamp_ms": 123_456,
        "state": "inference",
        "resetting": False,
        "active_policy": "wave",
        "active_entry": "wave/motion/wave",
        "selected_entry": "dance0/motion/dance0",
        "switch_pending": True,
        "playback_progress": 1.0,
        "executable_entries": ["wave/motion/wave", "dance0/motion/dance0"],
        "can_return": True,
    }


def test_unix_bridge_replays_latest_status_alongside_catalog(tmp_path):
    path = tmp_path / "bridge.sock"
    first = encode_status(_status(playback_progress=0.0))
    bridge = UnixLineBridge(str(path))
    bridge.publish(first, replay=True)
    bridge.start()
    try:
        with _connect(path) as client:
            assert _recv_json(client) == {**first, "replayed": True}
            # Heartbeat and change messages are both forwarded, while replay
            # keeps only the newest snapshot. Live broadcasts are not marked.
            second = encode_status(_status(playback_progress=1.0))
            bridge.publish(second, replay=True)
            assert _recv_json(client) == second
        with _connect(path) as client:
            assert _recv_json(client) == {**second, "replayed": True}
        assert "replayed" not in second
    finally:
        bridge.stop()


def test_unix_bridge_replays_latest_catalog_and_survives_reconnect(tmp_path):
    path = tmp_path / "bridge.sock"
    bridge = UnixLineBridge(str(path))
    first = encode_catalog(_catalog(("wave/motion/wave", "motion", "wave", [])))
    bridge.publish(first, replay=True)
    bridge.start()
    try:
        with _connect(path) as client:
            assert _recv_json(client) == {**first, "replayed": True}

            second = encode_catalog(_catalog(
                ("wave/motion/wave", "motion", "wave", []),
                ("dance0/motion/dance0", "motion", "dance0", []),
            ))
            bridge.publish(second, replay=True)
            assert _recv_json(client) == second

        # Reconnect: the cached latest snapshot is replayed without new ROS data.
        with _connect(path) as client:
            assert _recv_json(client) == {**second, "replayed": True}
        assert "replayed" not in second
    finally:
        bridge.stop()
    assert not path.exists()


def test_unix_bridge_line_protocol_and_invalid_input(tmp_path):
    path = tmp_path / "bridge.sock"
    seen = []

    def on_message(message):
        seen.append(message)
        if message.get("type") == "rpc":
            return {"type": "rpc_result",
                    "request_id": message.get("request_id"),
                    "ok": True}
        return None

    bridge = UnixLineBridge(str(path), on_message=on_message).start()
    try:
        with _connect(path) as client:
            client.sendall(b"not json\n")
            client.sendall(b'{"type":"rpc","request_id":"r1","method":"ping"}\n')
            reply = _recv_json(client)
            assert reply == {"type": "rpc_result", "request_id": "r1", "ok": True}
        assert _wait_for(lambda: len(seen) == 1)
        assert seen[0]["method"] == "ping"
    finally:
        bridge.stop()


def test_attach_node_wires_catalog_status_event_and_imu_with_injected_types_and_qos():
    class FakeNode:
        def __init__(self):
            self.subscriptions = []

        def create_subscription(self, msg_type, topic, callback, qos):
            self.subscriptions.append((msg_type, topic, callback, qos))

    node = FakeNode()
    bridge = SimpleNamespace(published=[],
                             publish=lambda msg, replay=False, history=0:
                             bridge.published.append((msg, replay, history)))
    sent_imu = []
    controller = BridgeController(bridge, send_imu=sent_imu.append)
    catalog_type, status_type, event_type, imu_type = (
        object(), object(), object(), object())
    catalog_qos, status_qos, event_qos, imu_qos = (
        object(), object(), object(), object())
    attach_node(node, controller, catalog_type=catalog_type, status_type=status_type,
                imu_type=imu_type, catalog_qos=catalog_qos,
                status_qos=status_qos, imu_qos=imu_qos,
                event_type=event_type, event_qos=event_qos)

    assert [(item[0], item[1], item[3]) for item in node.subscriptions] == [
        (catalog_type, "/policy_catalog", catalog_qos),
        (status_type, "/robot_status", status_qos),
        (event_type, "/robot_events", event_qos),
        (imu_type, "/imu", imu_qos),
    ]

    catalog_cb = node.subscriptions[0][2]
    catalog_cb(_catalog(("wave/motion/wave", "motion", "wave", [])))
    assert bridge.published[0][1] is True
    assert bridge.published[0][0]["entries"][0]["id"] == "wave/motion/wave"

    status_cb = node.subscriptions[1][2]
    status_cb(_status(playback_progress=0.25))
    assert bridge.published[1][1] is True
    assert bridge.published[1][0]["type"] == "status"
    assert bridge.published[1][0]["playback_progress"] == 0.25

    event_cb = node.subscriptions[2][2]
    event_cb(_event())
    assert bridge.published[2][0]["type"] == "event"
    assert bridge.published[2][2] == 32

    imu_cb = node.subscriptions[3][2]
    msg = SimpleNamespace(
        orientation=SimpleNamespace(x=0, y=0, z=0.6, w=0.8),
        angular_velocity=SimpleNamespace(x=-1, y=0, z=2),
    )
    imu_cb(msg)
    assert len(sent_imu) == 1
    payload = json.loads(sent_imu[0])
    decoded = json.loads(encode_imu(msg))
    assert payload["quat"] == decoded["quat"] == [0.8, 0, 0, 0.6]
    assert payload["ang_vel"] == decoded["ang_vel"] == [-1, 0, 2]


def _event(**overrides):
    values = dict(
        stamp=SimpleNamespace(sec=10, nanosec=250_000_000),
        operation="play_selected",
        outcome="failed",
        final_result=True,
        code=2,
        message="busy",
        state="inference",
        joints=["left_hip"],
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_event_encoding_forwards_raw_operation_result_and_joints():
    payload = encode_event(_event())
    assert payload == {
        "type": "event",
        "operation": "play_selected",
        "outcome": "failed",
        "final_result": True,
        "code": 2,
        "message": "busy",
        "state": "inference",
        "timestamp_ms": 10_250,
        "joints": ["left_hip"],
    }


def test_unix_bridge_replays_event_history_on_new_connection(tmp_path):
    path = tmp_path / "bridge.sock"
    bridge = UnixLineBridge(str(path))
    events = [encode_event(_event(code=index, message=f"e{index}"))
              for index in range(3)]
    for event in events:
        bridge.publish(event, history=32)
    bridge.start()
    try:
        with _connect(path) as client:
            received = _recv_jsons(client, len(events))
        assert [item["code"] for item in received] == [0, 1, 2]
        assert all(item["replayed"] is True for item in received)
        bridge.publish(encode_event(_event(code=3, message="e3")), history=32)
        with _connect(path) as client:
            replayed = _recv_jsons(client, 4)
        # Reconnect replays the bounded history (oldest first), not just the last.
        assert [item["code"] for item in replayed] == [0, 1, 2, 3]
        assert all(item["replayed"] is True for item in replayed)
        assert all("replayed" not in event for event in events)
    finally:
        bridge.stop()


def test_unix_bridge_replay_and_concurrent_publish_are_ordered_without_duplicates(
        tmp_path):
    path = tmp_path / "bridge.sock"
    bridge = UnixLineBridge(str(path))
    bridge.publish(encode_status(_status(
        stamp=SimpleNamespace(sec=0, nanosec=0))), replay=True)
    bridge.start()
    stop = threading.Event()

    def publisher():
        for index in range(1, 60):
            if stop.is_set():
                return
            bridge.publish(encode_status(_status(
                stamp=SimpleNamespace(sec=index, nanosec=0))), replay=True)
            time.sleep(0.001)

    thread = threading.Thread(target=publisher)
    thread.start()
    try:
        for _ in range(4):
            with _connect(path) as client:
                client.settimeout(0.05)
                data = b""
                timestamps = []
                while True:
                    try:
                        chunk = client.recv(4096)
                    except socket.timeout:
                        break
                    assert chunk
                    data += chunk
                    while b"\n" in data:
                        line, data = data.split(b"\n", 1)
                        timestamps.append(json.loads(line)["timestamp_ms"])
                assert timestamps == sorted(timestamps)
                assert len(timestamps) == len(set(timestamps))
                assert timestamps
    finally:
        stop.set()
        thread.join(timeout=2.0)
        bridge.stop()
