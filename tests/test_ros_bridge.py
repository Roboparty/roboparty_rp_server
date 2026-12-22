# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""ROS sidecar Unix socket channel, catalog encoding and fake-ROS wiring."""

import json
import socket
import time
from types import SimpleNamespace

from rp_server.ros_bridge import (
    BridgeController,
    UnixLineBridge,
    attach_node,
    encode_catalog,
    encode_imu,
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


def test_unix_bridge_replays_latest_catalog_and_survives_reconnect(tmp_path):
    path = tmp_path / "bridge.sock"
    bridge = UnixLineBridge(str(path))
    first = encode_catalog(_catalog(("wave/motion/wave", "motion", "wave", [])))
    bridge.publish(first, replay=True)
    bridge.start()
    try:
        with _connect(path) as client:
            assert _recv_json(client) == first

            second = encode_catalog(_catalog(
                ("wave/motion/wave", "motion", "wave", []),
                ("dance0/motion/dance0", "motion", "dance0", []),
            ))
            bridge.publish(second, replay=True)
            assert _recv_json(client) == second

        # Reconnect: the cached latest snapshot is replayed without new ROS data.
        with _connect(path) as client:
            assert _recv_json(client) == second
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


def test_attach_node_wires_catalog_and_imu_with_injected_types_and_qos():
    class FakeNode:
        def __init__(self):
            self.subscriptions = []

        def create_subscription(self, msg_type, topic, callback, qos):
            self.subscriptions.append((msg_type, topic, callback, qos))

    node = FakeNode()
    bridge = SimpleNamespace(published=[], publish=lambda msg, replay=False:
                             bridge.published.append((msg, replay)))
    sent_imu = []
    controller = BridgeController(bridge, send_imu=sent_imu.append)
    catalog_type, imu_type = object(), object()
    catalog_qos, imu_qos = object(), object()
    attach_node(node, controller, catalog_type=catalog_type, imu_type=imu_type,
                catalog_qos=catalog_qos, imu_qos=imu_qos)

    assert [(item[0], item[1], item[3]) for item in node.subscriptions] == [
        (catalog_type, "/policy_catalog", catalog_qos),
        (imu_type, "/imu", imu_qos),
    ]

    catalog_cb = node.subscriptions[0][2]
    catalog_cb(_catalog(("wave/motion/wave", "motion", "wave", [])))
    assert bridge.published[0][1] is True
    assert bridge.published[0][0]["entries"][0]["id"] == "wave/motion/wave"

    imu_cb = node.subscriptions[1][2]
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
