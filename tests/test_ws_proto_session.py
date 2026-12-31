# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 RoboParty

"""In-band JSON auth and JSON control plane on the protobuf /ws endpoint."""

import base64
import json
import time
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from rp_server.auth.device_key import load_or_create
from rp_server.protocol.codec import Envelope
from rp_server.transport.ws_server import create_app

TTL_S = 5  # auth.token_ttl_s in the fixture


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
        "identity": {"device_key": str(tmp_path / "key"),
                     "apps_path": str(tmp_path / "apps.json")},
    })
    result.state.test_key = load_or_create(tmp_path / "key")
    # Swap in a spy so tests can assert a control frame actually reached the driver.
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
            raise WebSocketDisconnect(message["code"])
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
            raise WebSocketDisconnect(message["code"])
        raw = message.get("bytes")
        if raw is None:
            continue
        env = Envelope()
        env.ParseFromString(raw)
        if env.WhichOneof("body") == body:
            return env
    raise AssertionError(f"no {body!r} envelope received")


def authenticate(ws, private, key_id, token=None):
    request = {"type": "auth_request", "device_id": key_id, "timestamp": 0}
    if token:
        request["token"] = token
    ws.send_json(request)
    challenge = recv(ws, "challenge")["challenge_code"]
    ws.send_json({"type": "challenge_response", "device_id": key_id,
                  "signature": sign(private, f"{key_id}:{challenge}")})
    return recv(ws, "auth_result")


def connect(client):
    return client.websocket_connect("/ws", subprotocols=["roboparty.v2.proto"])


def test_ws_authenticates_in_band_then_serves_pb_and_json(app):
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        result = authenticate(ws, private, key_id)
        assert result["ok"] is True

        conn = recv_body(ws, "conn")
        assert conn.conn.protocol_version == 2

        ws.send_json({"type": "lease.acquire"})
        assert recv(ws, "lease")["status"] == "acquired"

        frame = Envelope()
        frame.header.sequence = 7
        frame.control.axes.add(axis=1, value=0.5)
        frame.control.buttons.add(button=1, state=2)
        ws.send_bytes(frame.SerializeToString())

        ws.send_json({"type": "skill_action", "action_id": "wave",
                      "request_id": "r1", "sequence": 1})
        assert recv(ws, "skill_action_ack_received")["request_id"] == "r1"
        assert recv(ws, "skill_action_ack_completed")["status"] == "unsupported"

        stop = Envelope()
        stop.stop.status = "request"
        stop.stop.request_id = "s1"
        ws.send_bytes(stop.SerializeToString())
        received = recv_body(ws, "stop_ack").stop_ack
        assert received.status == "received"
        assert received.request_id == "s1"
        assert received.received is True and received.confirmed is False
        final = recv_body(ws, "stop_ack").stop_ack
        assert final.status == "stopped"


def test_ws_applies_the_control_frame(app):
    private, key_id = pair(app)
    joy = app.state.rp.handler.joy
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        ws.send_json({"type": "lease.acquire"})
        assert recv(ws, "lease")["status"] == "acquired"

        frame = Envelope()
        frame.control.axes.add(axis=1, value=0.5)
        frame.control.axes.add(axis=5, value=-0.25)
        frame.control.buttons.add(button=1, state=2)
        ws.send_bytes(frame.SerializeToString())
        # A heartbeat round trip proves the frame was processed before asserting.
        ws.send_json({"type": "heartbeat"})
        recv(ws, "heartbeat")

    joy.send.assert_called_once_with({"lx": 0.5, "lt": -0.25}, {"a": "down"})


def test_ws_rejects_frames_before_authentication(app):
    with TestClient(app) as client, connect(client) as ws:
        frame = Envelope()
        frame.control.axes.add(axis=1, value=0.5)
        ws.send_bytes(frame.SerializeToString())
        assert recv(ws, "auth_result")["ok"] is False
        closed = ws.receive()
        assert closed["type"] == "websocket.close"
        assert closed["code"] == 1008
    assert app.state.control.owner is None


def test_ws_rejects_a_bad_signature(app):
    _, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        ws.send_json({"type": "auth_request", "device_id": key_id})
        recv(ws, "challenge")
        ws.send_json({"type": "challenge_response", "device_id": key_id,
                      "signature": base64.b64encode(b"not-a-signature").decode()})
        assert recv(ws, "auth_result")["ok"] is False
        closed = ws.receive()
        assert closed["type"] == "websocket.close"
        assert closed["code"] == 1008
    assert app.state.control.owner is None


def test_ws_rejects_an_invalid_bearer(app):
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                    "/ws", headers={"Authorization": "Bearer not-a-token"},
                    subprotocols=["roboparty.v2.proto"]):
                pass


def test_ws_reports_an_unexpected_failure_and_stays_open(app):
    private, key_id = pair(app)

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    app.state.control.acquire = boom
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")

        ws.send_json({"type": "lease.acquire"})
        assert recv(ws, "error")["code"] == "INTERNAL"

        ws.send_json({"type": "heartbeat"})
        assert recv(ws, "heartbeat")["type"] == "heartbeat"


def test_ws_telemetry_sender_drops_only_bodyless_envelopes(app):
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        queue = next(iter(app.state.rp.telemetry.clients))

        bodyless, empty_motors = Envelope(), Envelope()
        bodyless.header.timestamp_ms = 1_000_001
        empty_motors.header.timestamp_ms = 1_000_002
        empty_motors.motors.SetInParent()  # oneof set, zero motors
        client.portal.call(queue.put_nowait, bodyless)
        client.portal.call(queue.put_nowait, empty_motors)

        # Both go through the same FIFO queue, so if the body-less one were
        # forwarded it would arrive before the motors envelope.
        stamps = set()
        for _ in range(400):
            message = ws.receive()
            raw = message.get("bytes")
            if raw is None:
                continue
            env = Envelope()
            env.ParseFromString(raw)
            stamps.add(env.header.timestamp_ms)
            if env.header.timestamp_ms == 1_000_002:
                break
        assert 1_000_002 in stamps
        assert 1_000_001 not in stamps


def test_ws_json_regression_after_the_auth_refactor(app):
    private, key_id = pair(app)
    joy = app.state.rp.handler.joy
    with TestClient(app) as client, client.websocket_connect("/ws-json") as ws:
        result = authenticate(ws, private, key_id)
        assert result["ok"] is True

        ws.send_json({"type": "lease.acquire"})
        assert recv(ws, "lease")["status"] == "acquired"

        ws.send_json({"type": "control", "sequence": 1, "timestamp": 0,
                      "left_stick_x": 0.5, "btn_a": True})
        ws.send_json({"type": "heartbeat"})
        recv(ws, "heartbeat")
        axes, buttons = joy.send.call_args.args
        assert axes["lx"] == 0.5
        assert buttons["a"] == "down"

        ws.send_json({"type": "stop", "status": "request", "request_id": "s1"})
        received = recv(ws, "stop")
        assert received["status"] == "received"
        assert received["received"] is True
        assert recv(ws, "stop")["status"] == "stopped"
        ws.send_json({"type": "stop", "status": "clear"})
        assert recv(ws, "stop")["status"] == "cleared"

        time.sleep(TTL_S / 2 + 0.3)  # past the server's TTL/2 gate
        renewed = authenticate(ws, private, key_id, token=result["token"])
        assert renewed["ok"] is True and renewed["renew"] is True


def test_ws_unknown_text_frame_errors_without_dropping_the_socket(app):
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")

        ws.send_json({"type": "nonsense"})
        assert recv(ws, "error")["code"] == "INVALID_MESSAGE"

        ws.send_json({"type": "heartbeat"})
        assert recv(ws, "heartbeat")["type"] == "heartbeat"


def test_ws_requires_the_proto_subprotocol(app):
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws"):
                pass


def test_ws_renews_in_band_and_refuses_early_renewal(app):
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        first = authenticate(ws, private, key_id)
        assert first["ok"] is True
        recv_body(ws, "conn")

        ws.send_json({"type": "auth_request", "device_id": key_id,
                      "token": first["token"]})
        early = recv(ws, "auth_result")
        assert early["ok"] is False and early["renew"] is True

        time.sleep(TTL_S / 2 + 0.3)  # past the server's TTL/2 gate
        renewed = authenticate(ws, private, key_id, token=first["token"])
        assert renewed["ok"] is True and renewed["renew"] is True
        assert renewed["token"] != first["token"]

        ws.send_json({"type": "heartbeat"})
        assert recv(ws, "heartbeat")["type"] == "heartbeat"


def test_ws_pushes_status_then_replays_notice_tail(app):
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        status = recv_body(ws, "status")
        assert status.status.route == 1  # ROUTE_STATE_APP
        assert status.status.seq == 0

    # A notice emitted while nobody is connected must reach the next client,
    # otherwise a reconnecting pad cannot learn why inference died.
    import asyncio
    asyncio.run(app.state.notices.emit("INFERENCE_EXITED", severity="error",
                                       fields={"exit_code": 1}))

    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        status = recv_body(ws, "status")
        assert status.status.seq == 1
        notice = recv_body(ws, "notice")
        assert notice.notice.code == "INFERENCE_EXITED"
        assert notice.notice.seq == 1


def test_ws_state_sync_returns_truth_snapshots_and_missing_status_is_truthful(app):
    from roboparty.v1 import commands_pb2
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        # Initial truth snapshot: robot status missing/stale, never normal.
        initial = recv_body(ws, "skill_state").skill_state
        assert initial.stale is True
        assert initial.missing is True

        sync = Envelope()
        sync.state_sync.request_id = "r1"
        ws.send_bytes(sync.SerializeToString())
        status = recv_body(ws, "status").status
        skill = recv_body(ws, "skill_state").skill_state
        assert status is not None
        assert skill.missing is True and skill.stale is True

        # Once real robot status arrives, resync returns fresh truth.
        client.portal.call(app.state.skill_state.update_status, {
            "type": "status", "timestamp_ms": 10, "state": "disabled",
            "resetting": False, "active_policy": "default",
            "active_entry": "", "selected_entry": "", "switch_pending": False,
            "playback_progress": 0.0, "executable_entries": [], "can_return": False,
        })
        recv_body(ws, "skill_state")  # update broadcast
        ws.send_bytes(sync.SerializeToString())
        recv_body(ws, "status")
        fresh = recv_body(ws, "skill_state").skill_state
        assert fresh.missing is False
        assert fresh.stale is False
        assert fresh.state == "disabled"
