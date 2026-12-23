# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Bridge RPC and /ws skill execution gates, orchestration and abort flow."""

import asyncio
import base64
import json
import socket
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from rp_server.auth.device_key import load_or_create
from rp_server.protocol.codec import Envelope
from rp_server.ros_bridge import (
    BridgeController,
    RosServiceInvoker,
    UnixLineBridge,
    encode_catalog,
    encode_status,
)
from rp_server.ros_bridge_client import RosBridgeClient
from rp_server.transport.ws_server import create_app

TTL_S = 5

CATALOG = [
    {"id": "wave/motion/wave", "kind": "motion"},
    {"id": "dance0/motion/dance0", "kind": "motion"},
    {"id": "default/latent/foo", "kind": "latent"},
    {"id": "default/live", "kind": "live"},
]


# ---------------------------------------------------------------------------
# Bridge service invoker / Unix socket RPC
# ---------------------------------------------------------------------------


class FakeFuture:
    def __init__(self, result=None, *, done=True):
        self._result = result
        self._done = done
        self.cancelled = False

    def done(self):
        return self._done

    def result(self):
        return self._result

    def cancel(self):
        self.cancelled = True
        return True


class FakeServiceClient:
    def __init__(self, future):
        self.future = future
        self.requests = []

    def call_async(self, request):
        self.requests.append(request)
        return self.future


def test_ros_service_invoker_normalizes_select_trigger_and_timeout():
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    def clock():
        return now[0]

    builders = {
        "select_policy": lambda params: SimpleNamespace(name=params.get("name", "")),
        "play_selected": lambda params: SimpleNamespace(),
        "return_to_initial": lambda params: SimpleNamespace(),
    }
    select_client = FakeServiceClient(FakeFuture(SimpleNamespace(
        success=True, code=0, message="selected",
        selected_entry="wave/motion/wave")))
    play_client = FakeServiceClient(FakeFuture(SimpleNamespace(
        success=False, message="busy")))
    return_client = FakeServiceClient(FakeFuture(SimpleNamespace(
        success=True, message="queued")))
    invoker = RosServiceInvoker(
        {"select_policy": select_client, "play_selected": play_client,
         "return_to_initial": return_client},
        builders, timeout_s=1.0, clock=clock, sleep=sleep)

    selected = invoker.call("select_policy", {"name": "wave"})
    assert selected == {
        "ok": True, "success": True, "code": 0, "message": "selected",
        "selected_entry": "wave/motion/wave",
    }
    assert select_client.requests[0].name == "wave"

    played = invoker.call("play_selected", {})
    assert played["ok"] is True and played["success"] is False
    assert played["code"] == 1 and played["message"] == "busy"

    returned = invoker.call("return_to_initial", {})
    assert returned["success"] is True and returned["code"] == 0

    unknown = invoker.call("not_a_service", {})
    assert unknown["ok"] is False and unknown["success"] is False

    never = FakeFuture(done=False)
    stuck = RosServiceInvoker({"play_selected": FakeServiceClient(never)},
                              builders, timeout_s=0.05, clock=clock,
                              sleep=sleep, poll_s=0.01)
    timed_out = stuck.call("play_selected", {})
    assert timed_out["ok"] is False
    assert timed_out["timeout"] is True
    assert timed_out["code"] == 6
    assert never.cancelled is True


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


def test_unix_bridge_rpc_roundtrip_correlates_concurrent_requests(tmp_path):
    path = tmp_path / "bridge.sock"
    calls = []

    def rpc_call(method, params):
        calls.append((method, params))
        if method == "select_policy":
            time.sleep(0.05)
            return {"ok": True, "success": True, "code": 0, "message": "ok",
                    "selected_entry": params.get("name", "")}
        return {"ok": True, "success": True, "code": 0, "message": "done"}

    bridge = UnixLineBridge(str(path))
    controller = BridgeController(bridge, rpc_call=rpc_call)
    bridge.on_message = controller.on_message
    bridge.start()
    try:
        with _connect(path) as client:
            client.sendall(b'{"type":"rpc","request_id":"r1","method":"select_policy","params":{"name":"wave/motion/wave"}}\n')
            client.sendall(b'{"type":"rpc","request_id":"r2","method":"return_to_initial","params":{}}\n')
            first = _recv_json(client)
            second = _recv_json(client)
            by_id = {first["request_id"]: first, second["request_id"]: second}
            assert set(by_id) == {"r1", "r2"}
            assert by_id["r1"]["type"] == "rpc_result"
            assert by_id["r1"]["selected_entry"] == "wave/motion/wave"
            assert by_id["r2"]["method"] == "return_to_initial"
            assert by_id["r2"]["success"] is True
        assert ("select_policy", {"name": "wave/motion/wave"}) in calls
        assert ("return_to_initial", {}) in calls
    finally:
        bridge.stop()


@pytest.mark.asyncio
async def test_ros_bridge_client_rpc_and_unavailable(tmp_path):
    path = tmp_path / "bridge.sock"

    def rpc_call(method, params):
        return {"ok": True, "success": True, "code": 0, "message": "ok",
                "selected_entry": params.get("name", "")}

    bridge = UnixLineBridge(str(path))
    controller = BridgeController(bridge, rpc_call=rpc_call)
    bridge.on_message = controller.on_message
    bridge.start()
    client = RosBridgeClient(str(path), reconnect_delay=0.05)
    await client.start()
    try:
        deadline = asyncio.get_running_loop().time() + 2.0
        while not client.connected:
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)
        reply = await client.rpc("select_policy", {"name": "wave/motion/wave"},
                                 timeout_s=1.0)
        assert reply["success"] is True
        assert reply["selected_entry"] == "wave/motion/wave"
        # A second request gets its own request id and reply.
        second = await client.rpc("play_selected", {}, timeout_s=1.0)
        assert second["success"] is True

        bridge.stop()
        deadline = asyncio.get_running_loop().time() + 2.0
        while client.connected:
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)
        unavailable = await client.rpc("play_selected", {}, timeout_s=0.5)
        assert unavailable["unavailable"] is True
        assert unavailable["code"] == 22
    finally:
        await client.stop()
        bridge.stop()


# ---------------------------------------------------------------------------
# /ws skill service tests
# ---------------------------------------------------------------------------


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.delenv("RP_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("RP_DEVICE_KEY", raising=False)
    monkeypatch.delenv("RP_JWT_TTL", raising=False)
    monkeypatch.setattr("rp_server.transport.ws_server.MIN_JWT_TTL_S", 0)
    result = create_app({
        "server": {"mock": True},
        "transports": {},
        "tui": {"enabled": False},
        "auth": {"token_ttl_s": TTL_S},
        "skill": {
            "bridge_socket": str(tmp_path / "missing-bridge.sock"),
            "reconnect_delay_s": 0.05,
            "rpc_timeout_s": 0.5,
            "assumed_active_ttl_s": 0.5,
        },
        "identity": {"device_key": str(tmp_path / "key"),
                     "apps_path": str(tmp_path / "apps.json")},
    })
    result.state.test_key = load_or_create(tmp_path / "key")
    result.state.rp.handler.joy = Mock()
    return result


def pair(app, scopes=("read", "control")):
    private = ec.generate_private_key(ec.SECP256R1())
    der = private.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    pairing = app.state.pairing
    entry = pairing.register(pairing.generate_code()["code"],
                             base64.b64encode(der).decode())
    apps = pairing._load_apps()
    apps[entry["appKeyId"]]["scopes"] = list(scopes)
    pairing._save_apps(apps)
    return private, entry["appKeyId"]


def sign(private, message):
    return base64.b64encode(
        private.sign(message.encode(), ec.ECDSA(hashes.SHA256()))).decode()


def recv(ws, kind):
    for _ in range(400):
        message = ws.receive()
        if message["type"] == "websocket.close":
            raise AssertionError("socket closed")
        if message.get("text") is None:
            continue
        payload = json.loads(message["text"])
        if payload.get("type") == kind:
            return payload
    raise AssertionError(f"no {kind!r} message received")


def recv_body(ws, body):
    for _ in range(400):
        message = ws.receive()
        if message["type"] == "websocket.close":
            raise AssertionError("socket closed")
        raw = message.get("bytes")
        if raw is None:
            continue
        env = Envelope()
        env.ParseFromString(raw)
        if env.WhichOneof("body") == body:
            return env
    raise AssertionError(f"no {body!r} envelope received")


def authenticate(ws, private, key_id):
    ws.send_json({"type": "auth_request", "device_id": key_id, "timestamp": 0})
    challenge = recv(ws, "challenge")["challenge_code"]
    ws.send_json({"type": "challenge_response", "device_id": key_id,
                  "signature": sign(private, f"{key_id}:{challenge}")})
    return recv(ws, "auth_result")


def connect(client):
    return client.websocket_connect("/ws", subprotocols=["roboparty.v2.proto"])


def wait_connected(client, app, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not app.state.ros_bridge.connected:
        assert time.monotonic() < deadline, "bridge client did not connect"
        client.portal.call(asyncio.sleep, 0.02)


def configure_state(client, app, *, state="inference", selected="wave/motion/wave",
                    active="", progress=0.0,
                    executable=("wave/motion/wave", "dance0/motion/dance0"),
                    can_return=False, stale=False, active_policy="default"):
    client.portal.call(app.state.skills.update_catalog, CATALOG)
    app.state.skill_state.stale = stale
    client.portal.call(app.state.skill_state.update_status, {
        "type": "status",
        "timestamp_ms": 1000,
        "state": state,
        "resetting": False,
        "active_policy": active_policy,
        "active_entry": active,
        "selected_entry": selected,
        "switch_pending": False,
        "playback_progress": progress,
        "executable_entries": list(executable),
        "can_return": can_return,
    })


def acquire(ws):
    ws.send_json({"type": "lease.acquire"})
    assert recv(ws, "lease")["status"] == "acquired"


def execute(ws, request_id, skill_id):
    env = Envelope()
    env.skill_execute.request_id = request_id
    env.skill_execute.skill_id = skill_id
    ws.send_bytes(env.SerializeToString())
    return recv_body(ws, "skill_command_result").skill_command_result


def abort(ws, request_id):
    env = Envelope()
    env.skill_abort.request_id = request_id
    ws.send_bytes(env.SerializeToString())
    return recv_body(ws, "skill_command_result").skill_command_result


def fake_rpc(handler=None):
    calls = []

    async def rpc(method, params=None, *, timeout_s=3.0):
        calls.append((method, dict(params or {})))
        if handler is not None:
            result = handler(method, params or {})
            if isinstance(result, dict):
                return result
        return {"ok": True, "success": True, "code": 0, "message": "ok",
                "selected_entry": (params or {}).get("name", "")}

    return rpc, calls


def test_ws_execute_calls_select_then_play_and_echoes_request_id(app):
    rpc, calls = fake_rpc()
    app.state.ros_bridge.rpc = rpc
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        acquire(ws)
        configure_state(client, app)
        result = execute(ws, "req-1", "wave/motion/wave")
        assert result.accepted is True
        assert result.code == 0
        assert result.request_id == "req-1"
        assert result.skill_id == "wave/motion/wave"
        assert result.operation == "execute"
        assert calls == [
            ("select_policy", {"name": "wave/motion/wave"}),
            ("play_selected", {}),
        ]


def test_ws_execute_select_failure_skips_play(app):
    def handler(method, params):
        if method == "select_policy":
            return {"ok": True, "success": False, "code": 3,
                    "message": "invalid selection"}
        return {"ok": True, "success": True, "code": 0, "message": "ok"}

    rpc, calls = fake_rpc(handler)
    app.state.ros_bridge.rpc = rpc
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        acquire(ws)
        configure_state(client, app)
        result = execute(ws, "req-select-fail", "wave/motion/wave")
        assert result.accepted is False
        assert result.code == 3
        assert result.message == "invalid selection"
        assert result.request_id == "req-select-fail"
        assert calls == [("select_policy", {"name": "wave/motion/wave"})]


def test_ws_execute_play_failure_restores_previous_selection_without_return(app):
    def handler(method, params):
        if method == "play_selected":
            return {"ok": True, "success": False, "code": 0,
                    "message": "play busy"}
        return {"ok": True, "success": True, "code": 0, "message": "ok"}

    rpc, calls = fake_rpc(handler)
    app.state.ros_bridge.rpc = rpc
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        acquire(ws)
        configure_state(client, app, selected="dance0/motion/dance0")
        result = execute(ws, "req-play-fail", "wave/motion/wave")
        assert result.accepted is False
        assert result.code == 1
        assert result.message == "play busy"
        assert calls == [
            ("select_policy", {"name": "wave/motion/wave"}),
            ("play_selected", {}),
            ("select_policy", {"name": "dance0/motion/dance0"}),
        ]
        assert all(method != "return_to_initial" for method, _ in calls)


def test_ws_execute_play_failure_restores_non_motion_original_selection(app):
    def handler(method, params):
        if method == "play_selected":
            return {"ok": True, "success": False, "code": 0,
                    "message": "play busy"}
        return {"ok": True, "success": True, "code": 0, "message": "ok"}

    rpc, calls = fake_rpc(handler)
    app.state.ros_bridge.rpc = rpc
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        acquire(ws)
        # The default selection is often a non-motion entry filtered out of
        # SkillState, but play failure must still restore that original name.
        configure_state(client, app, selected="default")
        result = execute(ws, "req-play-fail-non-motion", "wave/motion/wave")
        assert result.accepted is False
        assert result.code == 1
        assert result.message == "play busy"
        assert calls == [
            ("select_policy", {"name": "wave/motion/wave"}),
            ("play_selected", {}),
            ("select_policy", {"name": "default"}),
        ]
        assert all(method != "return_to_initial" for method, _ in calls)


def test_ws_execute_timeout_and_bridge_unavailable_codes(app):
    def handler(method, params):
        if params.get("name") == "dance0/motion/dance0":
            return {"ok": False, "success": False, "timeout": True,
                    "code": 6, "message": "select_policy service timed out"}
        return {"ok": False, "success": False, "unavailable": True,
                "code": 22, "message": "ROS bridge unavailable"}

    rpc, calls = fake_rpc(handler)
    app.state.ros_bridge.rpc = rpc
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        acquire(ws)
        configure_state(client, app)
        unavailable = execute(ws, "req-unavailable", "wave/motion/wave")
        assert unavailable.accepted is False
        assert unavailable.code == 22
        assert calls == [("select_policy", {"name": "wave/motion/wave"})]

        configured = execute(ws, "req-timeout", "dance0/motion/dance0")
        assert configured.accepted is False
        assert configured.code == 6
        assert configured.message == "select_policy service timed out"


def test_ws_abort_calls_return_to_initial_and_requires_active_skill(app):
    rpc, calls = fake_rpc()
    app.state.ros_bridge.rpc = rpc
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        acquire(ws)
        configure_state(client, app, active="wave/motion/wave",
                        progress=1.0, can_return=True)
        result = abort(ws, "abort-1")
        assert result.accepted is True
        assert result.code == 0
        assert result.request_id == "abort-1"
        assert result.operation == "abort"
        assert result.skill_id == "wave/motion/wave"
        assert calls == [("return_to_initial", {})]

        configure_state(client, app, active="")
        rejected = abort(ws, "abort-2")
        assert rejected.accepted is False
        assert rejected.code == 1
        assert rejected.request_id == "abort-2"
        assert calls == [("return_to_initial", {})]


def test_ws_skill_gates_matrix(app):
    rpc, calls = fake_rpc()
    app.state.ros_bridge.rpc = rpc

    # Read-only token gets a synchronous SkillCommandResult denial.
    read_private, read_key = pair(app, scopes=("read",))
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, read_private, read_key)
        recv_body(ws, "conn")
        result = execute(ws, "read-req", "wave/motion/wave")
        assert result.accepted is False
        assert result.request_id == "read-req"
        assert "control" in result.message.lower()

    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        configure_state(client, app)

        # No lease.
        result = execute(ws, "no-lease", "wave/motion/wave")
        assert result.accepted is False and result.code == 1
        assert "lease" in result.message.lower()
        acquire(ws)

        # Route is not app.
        app.state.route._route = "gamepad"
        result = execute(ws, "route", "wave/motion/wave")
        assert result.accepted is False and result.code == 1
        assert "route" in result.message.lower()
        app.state.route._route = "app"

        # Software stop latch.
        app.state.control.stopped = True
        result = execute(ws, "stop", "wave/motion/wave")
        assert result.accepted is False and result.code == 1
        assert "stop" in result.message.lower()
        app.state.control.stopped = False

        # Stale state consumes the SkillState.stale field.
        app.state.skill_state.stale = True
        result = execute(ws, "stale", "wave/motion/wave")
        assert result.accepted is False and result.code == 22
        assert "stale" in result.message.lower()
        app.state.skill_state.stale = False

        # Non-inference.
        configure_state(client, app, state="reset")
        result = execute(ws, "state", "wave/motion/wave")
        assert result.accepted is False and result.code == 1
        assert "inference" in result.message.lower()
        configure_state(client, app)

        # Invalid / non-motion skill.
        result = execute(ws, "not-skill", "default/latent/foo")
        assert result.accepted is False and result.code == 20
        result = execute(ws, "blank-skill", "")
        assert result.accepted is False and result.code == 20

        # Not in executable list.
        configure_state(client, app, executable=("dance0/motion/dance0",))
        result = execute(ws, "not-exec", "wave/motion/wave")
        assert result.accepted is False and result.code == 21
        configure_state(client, app)

        # Active skill (including completed hold-last-frame) blocks new skills.
        configure_state(client, app, active="wave/motion/wave", progress=1.0,
                        executable=("wave/motion/wave", "dance0/motion/dance0"))
        result = execute(ws, "active", "dance0/motion/dance0")
        assert result.accepted is False and result.code == 23
        assert "active" in result.message.lower()

        # An internal raw active_entry is filtered out and does not lock skills.
        configure_state(client, app, active="default/latent/foo",
                        active_policy="default", selected="wave/motion/wave")
        result = execute(ws, "internal-active", "wave/motion/wave")
        assert result.accepted is True and result.code == 0

    # No gate rejection (except the allowed internal-active execute) hit RPCs.
    assert calls == [
        ("select_policy", {"name": "wave/motion/wave"}),
        ("play_selected", {}),
    ]


def test_ws_assumed_active_blocks_immediate_duplicate_execute(app):
    rpc, calls = fake_rpc()
    app.state.ros_bridge.rpc = rpc
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        acquire(ws)
        configure_state(client, app)
        first = execute(ws, "first", "wave/motion/wave")
        assert first.accepted is True and first.code == 0
        # Snapshot still has empty active_entry (5 Hz lag); the assumed active
        # reservation rejects an immediate duplicate.
        second = execute(ws, "second", "dance0/motion/dance0")
        assert second.accepted is False and second.code == 23
        assert calls == [
            ("select_policy", {"name": "wave/motion/wave"}),
            ("play_selected", {}),
        ]


def _drain_until_heartbeat(ws):
    import json as _json

    bodies = []
    ws.send_json({"type": "heartbeat"})
    for _ in range(400):
        message = ws.receive()
        if message["type"] == "websocket.close":
            raise AssertionError("socket closed")
        raw = message.get("bytes")
        if raw is not None:
            env = Envelope()
            env.ParseFromString(raw)
            bodies.append(env.WhichOneof("body"))
            continue
        if message.get("text"):
            payload = _json.loads(message["text"])
            if payload.get("type") == "heartbeat":
                return bodies
    raise AssertionError("no heartbeat received")


def test_ws_active_skill_suppresses_control_until_cleared_and_keeps_stop(app):
    rpc, _ = fake_rpc()
    app.state.ros_bridge.rpc = rpc
    joy = app.state.rp.handler.joy
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        acquire(ws)
        configure_state(client, app, active="wave/motion/wave", progress=0.4)

        frame = Envelope()
        frame.control.axes.add(axis=1, value=0.5)
        frame.control.buttons.add(button=1, state=2)
        ws.send_bytes(frame.SerializeToString())
        button = Envelope()
        button.button.id = 9
        button.button.button = 1
        button.button.state = 2
        ws.send_bytes(button.SerializeToString())
        bodies = _drain_until_heartbeat(ws)
        assert "button_ack" not in bodies
        joy.send.assert_not_called()

        # Abort remains available while ordinary input is suppressed.
        result = abort(ws, "abort-active")
        assert result.accepted is True
        configure_state(client, app, active="", progress=0.0)

        frame2 = Envelope()
        frame2.control.axes.add(axis=1, value=0.5)
        ws.send_bytes(frame2.SerializeToString())
        _drain_until_heartbeat(ws)
        joy.send.assert_any_call({"lx": 0.5}, {})

        # Independent software stop still works.
        stop = Envelope()
        stop.stop.status = "request"
        stop.stop.request_id = "s1"
        ws.send_bytes(stop.SerializeToString())
        assert recv_body(ws, "stop_ack").stop_ack.status == "received"
        assert recv_body(ws, "stop_ack").stop_ack.status == "stopped"


def test_ws_skill_execute_over_real_unix_bridge_socket(tmp_path, monkeypatch):
    monkeypatch.delenv("RP_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("RP_DEVICE_KEY", raising=False)
    monkeypatch.delenv("RP_JWT_TTL", raising=False)
    monkeypatch.setattr("rp_server.transport.ws_server.MIN_JWT_TTL_S", 0)
    path = tmp_path / "bridge.sock"
    calls = []

    def rpc_call(method, params):
        calls.append((method, params))
        return {"ok": True, "success": True, "code": 0, "message": "ok",
                "selected_entry": params.get("name", "")}

    bridge = UnixLineBridge(str(path))
    controller = BridgeController(bridge, rpc_call=rpc_call)
    bridge.on_message = controller.on_message
    bridge.publish(encode_catalog(SimpleNamespace(entries=[
        SimpleNamespace(name="wave/motion/wave", kind="motion",
                        policy="wave", shortcuts=[]),
    ])), replay=True)
    status_msg = encode_status(SimpleNamespace(
        stamp=SimpleNamespace(sec=2, nanosec=0),
        state="inference", resetting=False, active_policy="wave",
        active_entry="", selected_entry="wave/motion/wave",
        switch_pending=False, playback_progress=0.0,
        executable_entries=["wave/motion/wave"], can_return=False,
    ))
    bridge.publish(status_msg, replay=True)
    bridge.start()
    app = create_app({
        "server": {"mock": True},
        "transports": {},
        "tui": {"enabled": False},
        "auth": {"token_ttl_s": TTL_S},
        "skill": {
            "bridge_socket": str(path),
            "reconnect_delay_s": 0.05,
            "rpc_timeout_s": 1.0,
        },
        "identity": {"device_key": str(tmp_path / "key"),
                     "apps_path": str(tmp_path / "apps.json")},
    })
    app.state.test_key = load_or_create(tmp_path / "key")
    app.state.rp.handler.joy = Mock()
    private, key_id = pair(app)
    try:
        with TestClient(app) as client, connect(client) as ws:
            wait_connected(client, app)
            # Replayed status is not a live heartbeat; publish one live frame.
            bridge.publish(status_msg)
            deadline = time.monotonic() + 2.0
            while (not app.state.skills.allowed_ids
                   or app.state.skill_state.state_name != "inference"
                   or app.state.skill_state.last_received_at is None):
                assert time.monotonic() < deadline
                client.portal.call(asyncio.sleep, 0.02)
            authenticate(ws, private, key_id)
            recv_body(ws, "conn")
            acquire(ws)
            result = execute(ws, "socket-req", "wave/motion/wave")
            assert result.accepted is True and result.code == 0
            assert result.request_id == "socket-req"
            assert calls == [
                ("select_policy", {"name": "wave/motion/wave"}),
                ("play_selected", {}),
            ]
    finally:
        bridge.stop()
