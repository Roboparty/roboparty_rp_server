# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""/ws receive-loop decoupling: slow commands run in background tasks."""

import asyncio
import base64
import json
import threading
import time
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from rp_server.auth.device_key import load_or_create
from rp_server.protocol.codec import Envelope
from rp_server.transport.ws_server import create_app

TTL_S = 5
CATALOG = [
    {"id": "wave/motion/wave", "kind": "motion"},
]


class BlockingPolicy:
    """Fake policy whose lifecycle calls block until the test releases them."""

    def __init__(self, running=False):
        self.running = running
        self.name = "mock"
        self.state = "RUNNING" if running else "STOPPED"
        self.pid = 0
        self.exit_code = -1
        self.message = ""
        self.updated_at_ms = 0
        self.starts = []
        self.stop_calls = 0
        self.start_entered = threading.Event()
        self.second_start_entered = threading.Event()
        self.stop_entered = threading.Event()
        self.release_start = threading.Event()
        self.release_stop = threading.Event()
        self.block_stop = False
        self.cancelled = threading.Event()
        self.active = 0
        self.max_active = 0

    async def start(self, name: str = "") -> bool:
        self.starts.append(name)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        if len(self.starts) == 1:
            self.start_entered.set()
        else:
            self.second_start_entered.set()
        try:
            while not self.release_start.is_set():
                await asyncio.sleep(0.005)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        finally:
            self.active -= 1
        self.running = True
        self.name = name
        self.state = "RUNNING"
        return True

    async def stop(self) -> bool:
        self.stop_calls += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.stop_entered.set()
        try:
            while self.block_stop and not self.release_stop.is_set():
                await asyncio.sleep(0.005)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        finally:
            self.active -= 1
        self.running = False
        self.name = "mock"
        self.state = "STOPPED"
        return True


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


def recv(ws, kind, collected=None):
    for _ in range(400):
        message = ws.receive()
        if message["type"] == "websocket.close":
            raise AssertionError("socket closed")
        if message.get("text") is None:
            continue
        payload = json.loads(message["text"])
        if payload.get("type") == kind:
            return payload
        if collected is not None:
            collected.append(payload)
    raise AssertionError(f"no {kind!r} message received")


def recv_body(ws, body, collected=None):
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
        if collected is not None:
            collected.append(env.WhichOneof("body"))
    raise AssertionError(f"no {body!r} envelope received")


def authenticate(ws, private, key_id):
    ws.send_json({"type": "auth_request", "device_id": key_id, "timestamp": 0})
    challenge = recv(ws, "challenge")["challenge_code"]
    ws.send_json({"type": "challenge_response", "device_id": key_id,
                  "signature": sign(private, f"{key_id}:{challenge}")})
    return recv(ws, "auth_result")


def connect(client):
    return client.websocket_connect("/ws", subprotocols=["roboparty.v2.proto"])


def use_policy(app, policy):
    app.state.rp.policy = policy
    app.state.rp.handler.policy = policy
    return policy


def policy_command(action, name=""):
    env = Envelope()
    env.policy_command.action = action
    env.policy_command.name = name
    return env


def acquire(ws):
    ws.send_json({"type": "lease.acquire"})
    assert recv(ws, "lease")["status"] == "acquired"


def control_frame(value=0.25):
    frame = Envelope()
    frame.control.axes.add(axis=1, value=value)
    return frame


def heartbeat(ws, collected=None):
    ws.send_json({"type": "heartbeat"})
    return recv(ws, "heartbeat", collected)


def configure_skill_state(client, app, *, active="", progress=0.0,
                          can_return=False):
    client.portal.call(app.state.skills.update_catalog, CATALOG)
    app.state.skill_state.stale = False
    client.portal.call(app.state.skill_state.update_status, {
        "type": "status",
        "timestamp_ms": 1000,
        "state": "inference",
        "resetting": False,
        "active_policy": "wave",
        "active_entry": active,
        "selected_entry": "wave/motion/wave",
        "switch_pending": False,
        "playback_progress": progress,
        "executable_entries": ["wave/motion/wave"],
        "can_return": can_return,
    })


def test_slow_policy_start_keeps_heartbeat_control_and_lease_alive(app):
    from roboparty.v1 import commands_pb2, responses_pb2

    policy = use_policy(app, BlockingPolicy())
    joy = app.state.rp.handler.joy
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        acquire(ws)

        start = policy_command(commands_pb2.PolicyCommand.ACTION_START, "beyondmimic")
        ws.send_bytes(start.SerializeToString())
        assert policy.start_entered.wait(1.0)

        # A control frame is still applied while policy.start is blocked.
        ws.send_bytes(control_frame(0.5).SerializeToString())
        collected = []
        heartbeat(ws, collected)
        assert joy.send.called
        assert not any(item.get("type") == "lease" and
                       item.get("status") == "expired" for item in collected)

        # Keep input fresh for longer than the 0.5s input-freshness timeout;
        # if the receive loop were blocked the lease would expire here.
        timer = threading.Timer(2.0, policy.release_start.set)
        timer.daemon = True
        timer.start()
        try:
            deadline = time.monotonic() + 0.8
            while time.monotonic() < deadline:
                started = time.monotonic()
                ws.send_bytes(control_frame(0.25).SerializeToString())
                collected = []
                heartbeat(ws, collected)
                elapsed = time.monotonic() - started
                assert elapsed < 0.4, "heartbeat was blocked behind policy start"
                assert not any(item.get("type") == "lease" and
                               item.get("status") == "expired"
                               for item in collected)
                time.sleep(0.1)
        finally:
            timer.cancel()

        assert client.portal.call(lambda: app.state.control.owner) is not None
        policy.release_start.set()
        result = recv_body(ws, "policy_response")
        assert result.policy_response.name == "beyondmimic"
        assert result.policy_response.state == responses_pb2.PolicyResponse.STATE_RUNNING


def test_slow_policy_start_response_targets_originating_connection(app):
    from roboparty.v1 import commands_pb2

    policy = use_policy(app, BlockingPolicy())
    private_a, key_a = pair(app)
    private_b, key_b = pair(app)
    with TestClient(app) as client:
        with connect(client) as ws_a, connect(client) as ws_b:
            authenticate(ws_a, private_a, key_a)
            authenticate(ws_b, private_b, key_b)
            recv_body(ws_a, "conn")
            recv_body(ws_b, "conn")

            ws_a.send_bytes(policy_command(
                commands_pb2.PolicyCommand.ACTION_START, "beyondmimic").SerializeToString())
            assert policy.start_entered.wait(1.0)
            policy.release_start.set()
            recv_body(ws_a, "policy_response")

            seen = []
            ws_b.send_json({"type": "heartbeat"})
            for _ in range(200):
                message = ws_b.receive()
                if message.get("text") is None:
                    raw = message.get("bytes")
                    if raw is not None:
                        env = Envelope()
                        env.ParseFromString(raw)
                        seen.append(env.WhichOneof("body"))
                    continue
                payload = json.loads(message["text"])
                if payload.get("type") == "heartbeat":
                    break
            assert "policy_response" not in seen


def test_policy_lifecycle_is_serialized_in_background(app):
    from roboparty.v1 import commands_pb2, responses_pb2

    policy = use_policy(app, BlockingPolicy())
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")

        ws.send_bytes(policy_command(
            commands_pb2.PolicyCommand.ACTION_START, "one").SerializeToString())
        assert policy.start_entered.wait(1.0)
        ws.send_bytes(policy_command(
            commands_pb2.PolicyCommand.ACTION_START, "two").SerializeToString())

        assert not policy.second_start_entered.wait(0.15)
        assert policy.starts == ["one"]
        assert policy.max_active == 1

        policy.release_start.set()
        first = recv_body(ws, "policy_response")
        assert first.policy_response.name == "one"
        assert first.policy_response.state == responses_pb2.PolicyResponse.STATE_RUNNING
        assert policy.second_start_entered.wait(1.0)
        second = recv_body(ws, "policy_response")
        assert second.policy_response.name == "two"
        assert policy.max_active == 1


def test_concurrent_policy_start_and_stop_are_serialized(app):
    from roboparty.v1 import commands_pb2, responses_pb2

    policy = use_policy(app, BlockingPolicy(running=True))
    policy.block_stop = True
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")

        ws.send_bytes(policy_command(
            commands_pb2.PolicyCommand.ACTION_START, "one").SerializeToString())
        assert policy.start_entered.wait(1.0)
        ws.send_bytes(policy_command(
            commands_pb2.PolicyCommand.ACTION_STOP).SerializeToString())

        # Stop must wait for the in-flight start instead of interleaving.
        assert not policy.stop_entered.wait(0.15)
        assert policy.max_active == 1

        policy.release_start.set()
        started = recv_body(ws, "policy_response")
        assert started.policy_response.name == "one"
        assert started.policy_response.state == responses_pb2.PolicyResponse.STATE_RUNNING
        assert policy.stop_entered.wait(1.0)
        assert policy.max_active == 1

        policy.release_stop.set()
        stopped = recv_body(ws, "policy_response")
        assert stopped.policy_response.state == responses_pb2.PolicyResponse.STATE_STOPPED
        assert policy.max_active == 1


def test_slow_skill_rpc_does_not_block_receive_loop(app):
    rpc_entered = threading.Event()
    rpc_release = threading.Event()

    async def slow_rpc(method, params=None, *, timeout_s=3.0):
        rpc_entered.set()
        try:
            while not rpc_release.is_set():
                await asyncio.sleep(0.005)
        except asyncio.CancelledError:
            raise
        return {"ok": True, "success": True, "code": 0, "message": "ok",
                "selected_entry": (params or {}).get("name", "")}

    app.state.ros_bridge.rpc = slow_rpc
    joy = app.state.rp.handler.joy
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        acquire(ws)
        configure_skill_state(client, app)

        request = Envelope()
        request.skill_execute.request_id = "slow-req"
        request.skill_execute.skill_id = "wave/motion/wave"
        ws.send_bytes(request.SerializeToString())
        assert rpc_entered.wait(1.0)

        timer = threading.Timer(2.0, rpc_release.set)
        timer.daemon = True
        timer.start()
        try:
            collected = []
            ws.send_bytes(control_frame(0.5).SerializeToString())
            started = time.monotonic()
            heartbeat(ws, collected)
            assert time.monotonic() - started < 0.4
            assert joy.send.called
            assert not any(item.get("type") == "lease" and
                           item.get("status") == "expired" for item in collected)

            deadline = time.monotonic() + 0.65
            while time.monotonic() < deadline:
                ws.send_bytes(control_frame(0.25).SerializeToString())
                started = time.monotonic()
                heartbeat(ws, collected)
                assert time.monotonic() - started < 0.4
                time.sleep(0.1)
            assert client.portal.call(lambda: app.state.control.owner) is not None
            assert not any(item.get("type") == "lease" and
                           item.get("status") == "expired" for item in collected)
        finally:
            timer.cancel()

        rpc_release.set()
        result = recv_body(ws, "skill_command_result")
        assert result.skill_command_result.request_id == "slow-req"
        assert result.skill_command_result.accepted is True


def test_slow_skill_abort_does_not_block_receive_loop(app):
    rpc_entered = threading.Event()
    rpc_release = threading.Event()

    async def slow_rpc(method, params=None, *, timeout_s=3.0):
        rpc_entered.set()
        while not rpc_release.is_set():
            await asyncio.sleep(0.005)
        return {"ok": True, "success": True, "code": 0, "message": "ok"}

    app.state.ros_bridge.rpc = slow_rpc
    joy = app.state.rp.handler.joy
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        acquire(ws)
        configure_skill_state(client, app, active="wave/motion/wave",
                              progress=0.4, can_return=True)

        request = Envelope()
        request.skill_abort.request_id = "slow-abort"
        ws.send_bytes(request.SerializeToString())
        assert rpc_entered.wait(1.0)

        timer = threading.Timer(2.0, rpc_release.set)
        timer.daemon = True
        timer.start()
        try:
            collected = []
            ws.send_bytes(control_frame(0.5).SerializeToString())
            started = time.monotonic()
            heartbeat(ws, collected)
            assert time.monotonic() - started < 0.4
            # Ordinary input stays suppressed while the skill is active.
            joy.send.assert_not_called()
            assert not any(item.get("type") == "lease" and
                           item.get("status") == "expired" for item in collected)
        finally:
            timer.cancel()

        rpc_release.set()
        result = recv_body(ws, "skill_command_result")
        assert result.skill_command_result.request_id == "slow-abort"
        assert result.skill_command_result.operation == "abort"
        assert result.skill_command_result.accepted is True


def test_software_stop_latches_synchronously_then_sends_ack(app):
    policy = use_policy(app, BlockingPolicy(running=True))
    policy.block_stop = True
    joy = app.state.rp.handler.joy
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        acquire(ws)

        stop = Envelope()
        stop.stop.status = "request"
        stop.stop.request_id = "s1"
        ws.send_bytes(stop.SerializeToString())
        assert policy.stop_entered.wait(1.0)

        # Latch is already active while process termination is still blocked.
        assert client.portal.call(lambda: app.state.control.stopped) is True
        # Stage 2 ("received") is sent immediately while process stop is blocked.
        received = recv_body(ws, "stop_ack").stop_ack
        assert received.request_id == "s1"
        assert received.status == "received"
        assert received.received is True
        assert received.confirmed is False

        sync = Envelope()
        sync.state_sync.request_id = "sync-stop"
        ws.send_bytes(sync.SerializeToString())
        sync_status = recv_body(ws, "status").status
        fields = {f.key: f.value for f in sync_status.fields}
        assert fields["control_stop_latched"] == "1"
        recv_body(ws, "skill_state")

        ws.send_bytes(control_frame(0.5).SerializeToString())
        assert recv(ws, "error")["code"] == "CONTROL_STOPPED"
        joy.send.assert_not_called()

        ws.send_json({"type": "lease.acquire"})
        assert recv(ws, "error")["code"] == "CONTROL_STOPPED"

        # Receive loop remains responsive while the stop runs in background.
        started = time.monotonic()
        heartbeat(ws)
        assert time.monotonic() - started < 0.4

        policy.release_stop.set()
        ack = recv_body(ws, "stop_ack")
        assert ack.stop_ack.request_id == "s1"
        assert ack.stop_ack.status == "stopped"
        assert ack.stop_ack.software_stopped is True
        assert ack.stop_ack.received is True
        assert ack.stop_ack.received_at_ms > 0

        clear = Envelope()
        clear.stop.status = "clear"
        clear.stop.request_id = "s2"
        ws.send_bytes(clear.SerializeToString())
        cleared = recv_body(ws, "stop_ack")
        assert cleared.stop_ack.request_id == "s2"
        assert cleared.stop_ack.status == "cleared"
        ws.send_bytes(sync.SerializeToString())
        cleared_status = recv_body(ws, "status").status
        cleared_fields = {f.key: f.value for f in cleared_status.fields}
        assert cleared_fields["control_stop_latched"] == "0"
        recv_body(ws, "skill_state")
        acquire(ws)


def test_reset_stops_policy_in_background_without_blocking_heartbeat(app):
    from roboparty.v1 import responses_pb2

    policy = use_policy(app, BlockingPolicy(running=True))
    policy.block_stop = True
    clock = [100.0]
    app.state.control.now = lambda: clock[0]
    private, key_id = pair(app, scopes=("read", "control", "admin"))
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        acquire(ws)

        reset = Envelope()
        reset.reset.SetInParent()
        ws.send_bytes(reset.SerializeToString())
        assert policy.stop_entered.wait(1.0)

        # Exceed both lease TTL and input freshness while reset is in flight:
        # the watchdog must not drop the owner.
        clock[0] += 10.0
        time.sleep(0.15)
        collected = []
        started = time.monotonic()
        heartbeat(ws, collected)
        assert time.monotonic() - started < 0.4
        assert not any(item.get("type") == "lease" and
                       item.get("status") == "expired" for item in collected)
        assert client.portal.call(lambda: app.state.control.owner) is not None

        policy.release_stop.set()
        response = recv_body(ws, "reset_response")
        assert response.reset_response.status == responses_pb2.ResponseStatus.RESPONSE_STATUS_OK
        assert client.portal.call(lambda: app.state.control.owner) is not None


def test_disconnect_cancels_blocked_background_policy_start(app):
    from roboparty.v1 import commands_pb2

    policy = use_policy(app, BlockingPolicy())
    private, key_id = pair(app)
    with TestClient(app) as client:
        with connect(client) as ws:
            authenticate(ws, private, key_id)
            recv_body(ws, "conn")
            ws.send_bytes(policy_command(
                commands_pb2.PolicyCommand.ACTION_START, "beyondmimic").SerializeToString())
            assert policy.start_entered.wait(1.0)
        # Leaving the websocket cancels the in-flight background task.
        assert policy.cancelled.wait(1.0)
        # A fresh connection still works after cleanup.
        private2, key2 = pair(app)
        with connect(client) as ws2:
            authenticate(ws2, private2, key2)
            recv_body(ws2, "conn")
            heartbeat(ws2)


def test_ws_pad_timeout_stops_forwarding_without_fake_neutral_frame(app):
    joy = app.state.rp.handler.joy
    joy.stop_forwarding = Mock()
    clock = [100.0]
    app.state.control.now = lambda: clock[0]
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        acquire(ws)
        ws.send_bytes(control_frame(0.5).SerializeToString())
        collected = []
        heartbeat(ws, collected)
        assert joy.send.call_count == 1
        joy.stop_forwarding.assert_not_called()

        # No fresh pad input: lease expires, forwarding stops, no reset/fake frame.
        clock[0] += 5.0
        time.sleep(0.15)
        expired = recv(ws, "lease")
        assert expired["status"] == "expired"
        assert joy.stop_forwarding.call_count >= 1
        joy.reset.assert_not_called()
        assert joy.send.call_count == 1

        # Old owner frame is rejected and not forwarded.
        ws.send_bytes(control_frame(0.25).SerializeToString())
        assert recv(ws, "error")["code"] == "LEASE_REQUIRED"
        assert joy.send.call_count == 1


def test_ws_release_stops_forwarding_without_stop_or_disable(app):
    joy = app.state.rp.handler.joy
    joy.stop_forwarding = Mock()
    policy = use_policy(app, BlockingPolicy(running=True))
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        acquire(ws)
        ws.send_bytes(control_frame(0.4).SerializeToString())
        heartbeat(ws)
        assert joy.send.call_count == 1
        ws.send_json({"type": "lease.release"})
        released = recv(ws, "lease")
        assert released["status"] == "released"
        assert released["reason"] == "manual_release"
        assert joy.stop_forwarding.call_count >= 1
        joy.reset.assert_not_called()
        joy.send.assert_called_once()
        assert policy.stop_calls == 0
        # Control is gone but session/telemetry stays; re-acquire works.
        ws.send_bytes(control_frame(0.4).SerializeToString())
        assert recv(ws, "error")["code"] == "LEASE_REQUIRED"
        acquire(ws)


def test_software_stop_failure_reports_failed_and_protect_failed(app):
    class StopFailPolicy(BlockingPolicy):
        async def stop(self) -> bool:
            self.stop_calls += 1
            return False

    policy = use_policy(app, StopFailPolicy(running=True))
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        acquire(ws)
        stop = Envelope()
        stop.stop.status = "request"
        stop.stop.request_id = "fail1"
        ws.send_bytes(stop.SerializeToString())
        received = recv_body(ws, "stop_ack").stop_ack
        assert received.status == "received"
        failed = recv_body(ws, "stop_ack").stop_ack
        assert failed.status == "failed"
        assert failed.confirmed is False
        assert failed.received is True
        state = client.portal.call(lambda: app.state.skill_state.snapshot()).skill_state
        # Stop failure is a real protection failure; not faked as disabled.
        assert state.protect_state == "protect_failed"
        assert state.state == ""
