# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Single-control ownership, takeover confirmation and pairing gate tests."""

import base64
import json
import logging
import time
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from rp_server.auth.app_auth import issue_token
from rp_server.auth.device_key import load_or_create
from rp_server.drivers.leds import LedBackend
from rp_server.protocol.codec import Envelope
from rp_server.transport.ws_server import create_app


class FakeLedBackend(LedBackend):
    def __init__(self):
        self.available = True
        self.events = []

    def set_color(self, rgb):
        self.events.append(("color", tuple(rgb)))

    def all_off(self):
        self.events.append(("off",))

    def restore_default(self):
        self.events.append(("restore",))


async def _fake_sleep(_seconds):
    import asyncio
    await asyncio.sleep(0)


def make_app(tmp_path, monkeypatch, *, takeover_timeout_s=15.0, clock=None,
             leds=None):
    monkeypatch.delenv("RP_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("RP_DEVICE_KEY", raising=False)
    control = {"takeover_timeout_s": takeover_timeout_s}
    if clock is not None:
        control["takeover_clock"] = lambda: clock[0]
    config = {
        "server": {"mock": True},
        "transports": {},
        "tui": {"enabled": False},
        "control": control,
        "identity": {"device_key": str(tmp_path / "key"),
                     "apps_path": str(tmp_path / "apps.json")},
    }
    if leds is not None:
        config["leds"] = leds
    app = create_app(config)
    app.state.test_key = load_or_create(tmp_path / "key")
    app.state.rp.joy.reset = Mock()
    app.state.rp.motors.clear_errors = Mock()
    app.state.rp.policy.stop = AsyncMock()
    return app


def _ec_key():
    key = ec.generate_private_key(ec.SECP256R1())
    der = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return key, base64.b64encode(der).decode()


def pair_key(app, name="phone", scopes=("read", "control")):
    key, pub = _ec_key()
    pairing = app.state.pairing
    entry = pairing.register(pairing.generate_code()["code"], pub, name)
    if tuple(scopes) != ("read", "control"):
        apps = pairing._load_apps()
        apps[entry["appKeyId"]]["scopes"] = list(scopes)
        pairing._save_apps(apps)
    return key, entry["appKeyId"]


def sign(key, message):
    return base64.b64encode(
        key.sign(message.encode(), ec.ECDSA(hashes.SHA256()))).decode()


def headers(token, subprotocol=False):
    values = {"Authorization": "Bearer " + token}
    if subprotocol:
        values["Sec-WebSocket-Protocol"] = "roboparty.v2.proto"
    return values


def recv_json(ws, wanted_type=None, timeout_messages=400):
    for _ in range(timeout_messages):
        message = ws.receive()
        if message["type"] == "websocket.close":
            raise WebSocketDisconnect(message["code"])
        if message.get("text") is None:
            continue
        payload = json.loads(message["text"])
        if wanted_type is None or payload.get("type") == wanted_type:
            return payload
    raise AssertionError(f"no {wanted_type!r} JSON message")


def authenticate_ws(ws, key, subject):
    ws.send_json({"type": "auth_request", "device_id": subject})
    challenge = recv_json(ws, "challenge")["challenge_code"]
    ws.send_json({"type": "challenge_response", "device_id": subject,
                  "signature": sign(key, f"{subject}:{challenge}")})
    assert recv_json(ws, "auth_result")["ok"] is True


def recv_envelope(ws, body):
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


def test_pairing_rejected_while_controlling_and_allowed_after_release_timeout(
        tmp_path, monkeypatch, caplog):
    app = make_app(tmp_path, monkeypatch)
    _, owner_key, owner_token = _issue_token(app)
    other_key, other_pub = _ec_key()
    caplog.set_level(logging.INFO, logger="rp_server.transport")
    with TestClient(app) as client:
        with client.websocket_connect(
                "/ws", headers=headers(owner_token, True),
                subprotocols=["roboparty.v2.proto"]) as ws:
            ws.receive_bytes()
            ws.send_json({"type": "lease.acquire"})
            assert recv_json(ws, "lease")["status"] == "acquired"

            for method in ("code", "color"):
                busy = client.post("/pair/session/start", json={
                    "appPublicKey": other_pub, "deviceName": "second",
                    "method": method})
                assert busy.status_code == 409, busy.text
                assert busy.json()["error"]["code"] == "PAIR_BUSY_CONTROLLING"
            assert "pairing code:" not in caplog.text

            # Releasing control allows pairing again immediately.
            ws.send_json({"type": "lease.release"})
            released = recv_json(ws, "lease")
            assert released["status"] == "released"
            assert released["reason"] == "manual_release"
            allowed = client.post("/pair/session/start", json={
                "appPublicKey": other_pub, "deviceName": "second",
                "method": "code"})
            assert allowed.status_code == 200, allowed.text
            assert "pairing code:" in caplog.text

        # Disconnect also releases: reacquire, then close the socket.
        with client.websocket_connect(
                "/ws", headers=headers(owner_token, True),
                subprotocols=["roboparty.v2.proto"]) as ws:
            ws.receive_bytes()
            ws.send_json({"type": "lease.acquire"})
            assert recv_json(ws, "lease")["status"] == "acquired"
        deadline = time.monotonic() + 2.0
        while app.state.control.owner is not None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert app.state.control.owner is None

        # Lease timeout (deadline/input freshness) also stops blocking pairing.
        with client.websocket_connect(
                "/ws", headers=headers(owner_token, True),
                subprotocols=["roboparty.v2.proto"]) as ws:
            ws.receive_bytes()
            ws.send_json({"type": "lease.acquire"})
            assert recv_json(ws, "lease")["status"] == "acquired"
            app.state.control.deadline = 0.0
            after_timeout = client.post("/pair/session/start", json={
                "appPublicKey": other_pub, "deviceName": "second",
                "method": "code"})
            assert after_timeout.status_code == 200, after_timeout.text


def test_color_pairing_busy_does_not_take_over_led_board(tmp_path, monkeypatch):
    backend = FakeLedBackend()
    app = make_app(
        tmp_path, monkeypatch,
        leds={"backend": backend, "sleep": _fake_sleep})
    _, _, owner_token = _issue_token(app)
    _, other_pub = _ec_key()
    assert backend.available
    with TestClient(app) as client:
        with client.websocket_connect(
                "/ws", headers=headers(owner_token, True),
                subprotocols=["roboparty.v2.proto"]) as ws:
            ws.receive_bytes()
            ws.send_json({"type": "lease.acquire"})
            assert recv_json(ws, "lease")["status"] == "acquired"
            busy = client.post("/pair/session/start", json={
                "appPublicKey": other_pub, "deviceName": "second",
                "method": "color"})
            assert busy.status_code == 409
            assert busy.json()["error"]["code"] == "PAIR_BUSY_CONTROLLING"
            assert backend.events == []
            assert app.state.leds.active is False
            assert app.state.pairing.session_info() is None


def _issue_token(app, scopes=("read", "control")):
    key, key_id = pair_key(app)
    token, _ = issue_token(app.state.test_key, key_id, list(scopes), 900)
    return key, key_id, token


def test_unpaired_device_cannot_acquire_control(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    key, _ = _ec_key()
    # An unknown key never passes the handshake challenge.
    with TestClient(app) as client:
        with client.websocket_connect("/ws-json") as ws:
            ws.send_json({"type": "auth_request", "device_id": "not-paired"})
            result = recv_json(ws, "auth_result")
            assert result["ok"] is False
            closed = ws.receive()
            assert closed["type"] == "websocket.close"
    assert app.state.control.owner is None


def test_same_app_stale_connection_gets_previous_connection_not_released_copy(
        tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    key, subject, _ = _issue_token(app)
    with TestClient(app) as client:
        with client.websocket_connect(
                "/ws", subprotocols=["roboparty.v2.proto"]) as ws_a, \
             client.websocket_connect(
                "/ws", subprotocols=["roboparty.v2.proto"]) as ws_b:
            authenticate_ws(ws_a, key, subject)
            authenticate_ws(ws_b, key, subject)
            recv_envelope(ws_a, "conn")
            recv_envelope(ws_b, "conn")
            ws_a.send_json({"type": "lease.acquire"})
            assert recv_json(ws_a, "lease")["status"] == "acquired"
            ws_b.send_json({"type": "lease.acquire"})
            busy = recv_json(ws_b, "error")
            assert busy["code"] == "CONTROL_BUSY"
            assert busy["reason"] == "CONTROL_BUSY_BY_OTHER"
            assert busy["message"] == "上一次连接尚未释放，请稍后重试"
            assert "takeover" not in busy
            ws_a.send_json({"type": "heartbeat"})
            assert recv_json(ws_a, "heartbeat")["type"] == "heartbeat"


def test_takeover_confirm_reject_forgery_and_release(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    key_a, subject_a, _ = _issue_token(app)
    key_b, subject_b, _ = _issue_token(app)
    with TestClient(app) as client:
        with client.websocket_connect(
                "/ws", subprotocols=["roboparty.v2.proto"]) as ws_a, \
             client.websocket_connect(
                "/ws", subprotocols=["roboparty.v2.proto"]) as ws_b:
            authenticate_ws(ws_a, key_a, subject_a)
            authenticate_ws(ws_b, key_b, subject_b)
            recv_envelope(ws_a, "conn")
            recv_envelope(ws_b, "conn")
            ws_a.send_json({"type": "lease.acquire"})
            assert recv_json(ws_a, "lease")["status"] == "acquired"

            # Normal busy acquire rejects B with the PRD copy and must not
            # create a takeover request or notify A.
            ws_b.send_json({"type": "lease.acquire"})
            busy = recv_json(ws_b, "error")
            assert busy["code"] == "CONTROL_BUSY"
            assert busy["reason"] == "CONTROL_BUSY_BY_OTHER"
            assert busy["message"] == "该机器人正在被其他终端控制，请先在该终端结束控制并断开连接。"
            assert busy["owner"]["appKeyId"] == subject_a
            assert "takeover" not in busy
            ws_a.send_json({"type": "heartbeat"})
            assert recv_json(ws_a, "heartbeat")["type"] == "heartbeat"

            # Reserved capability: explicit takeover.request still triggers the
            # confirmation flow for future stages.
            ws_b.send_json({"type": "takeover.request"})
            busy = recv_json(ws_b, "error")
            assert busy["code"] == "CONTROL_BUSY"
            assert busy["takeover"]["status"] == "pending"
            request_id = busy["takeover"]["request_id"]
            assert request_id

            request = recv_json(ws_a, "takeover_request")
            assert request["request_id"] == request_id
            assert request["from_app_key_id"] == subject_b
            assert request["from_device_name"].startswith("phone")
            assert request["expires_in_ms"] > 0

            # Only the current owner may answer; B cannot forge a confirm.
            ws_b.send_json({"type": "takeover_response",
                            "request_id": request_id, "accept": True})
            denied = recv_json(ws_b, "error")
            assert denied["code"] == "TAKEOVER_NOT_ALLOWED"
            assert app.state.control.owner is not None

            # Wrong/unknown request id is rejected even from the owner.
            ws_a.send_json({"type": "takeover_response",
                            "request_id": "bogus", "accept": True})
            invalid = recv_json(ws_a, "error")
            assert invalid["code"] == "TAKEOVER_REQUEST_INVALID"

            # Owner rejects: B stays without control and A keeps the lease.
            ws_a.send_json({"type": "takeover_response",
                            "request_id": request_id, "accept": False})
            result_b = recv_json(ws_b, "takeover_result")
            assert result_b["request_id"] == request_id
            assert result_b["status"] == "rejected"
            assert "未获得控制权" in result_b["message"]
            a_result = recv_json(ws_a, "takeover_result")
            assert a_result["status"] == "rejected"
            assert app.state.control.owner is not None
            # B does not hold any lease; a control frame is rejected.
            frame = Envelope()
            frame.joystick.axis = 1
            frame.joystick.value = 0.5
            ws_b.send_bytes(frame.SerializeToString())
            assert recv_json(ws_b, "error")["code"] == "LEASE_REQUIRED"

            # A second explicit request can be confirmed by A; release only
            # drops ownership (inference keeps running), then B can acquire.
            ws_b.send_json({"type": "takeover.request"})
            busy2 = recv_json(ws_b, "error")
            assert busy2["reason"] == "CONTROL_BUSY_BY_OTHER"
            request2 = recv_json(ws_a, "takeover_request")
            rid2 = request2["request_id"]
            ws_a.send_json({"type": "takeover_response",
                            "request_id": rid2, "accept": True})
            released_a = recv_json(ws_a, "lease")
            assert released_a["status"] == "released"
            assert released_a["reason"] == "takeover_accepted"
            a_accepted = recv_json(ws_a, "takeover_result")
            assert a_accepted["status"] == "accepted"
            b_accepted = recv_json(ws_b, "takeover_result")
            assert b_accepted["status"] == "accepted"
            app.state.rp.policy.stop.assert_not_awaited()

            ws_b.send_json({"type": "lease.acquire"})
            assert recv_json(ws_b, "lease")["status"] == "acquired"
            assert app.state.control.owner is not None

            # B's own release also drops control cleanly for a later acquire.
            ws_b.send_json({"type": "lease.release"})
            assert recv_json(ws_b, "lease")["status"] == "released"
            ws_b.send_json({"type": "lease.acquire"})
            assert recv_json(ws_b, "lease")["status"] == "acquired"


def test_takeover_released_on_owner_disconnect_and_timeout_requires_retry(
        tmp_path, monkeypatch):
    clock = [100.0]
    app = make_app(tmp_path, monkeypatch, takeover_timeout_s=5.0, clock=clock)
    key_a, subject_a, _ = _issue_token(app)
    key_b, subject_b, _ = _issue_token(app)
    with TestClient(app) as client:
        ws_a = client.websocket_connect(
            "/ws", subprotocols=["roboparty.v2.proto"])
        with ws_a, client.websocket_connect(
                "/ws", subprotocols=["roboparty.v2.proto"]) as ws_b:
            authenticate_ws(ws_a, key_a, subject_a)
            authenticate_ws(ws_b, key_b, subject_b)
            recv_envelope(ws_a, "conn")
            recv_envelope(ws_b, "conn")
            ws_a.send_json({"type": "lease.acquire"})
            assert recv_json(ws_a, "lease")["status"] == "acquired"

            # Normal busy acquire does not notify A; explicit request can time out.
            ws_b.send_json({"type": "lease.acquire"})
            busy0 = recv_json(ws_b, "error")
            assert "takeover" not in busy0
            ws_b.send_json({"type": "takeover.request"})
            busy = recv_json(ws_b, "error")
            rid = busy["takeover"]["request_id"]
            req_a = recv_json(ws_a, "takeover_request")
            assert req_a["request_id"] == rid
            clock[0] += 6.0
            ws_a.send_json({"type": "heartbeat"})
            assert recv_json(ws_a, "heartbeat")["type"] == "heartbeat"
            expired_b = recv_json(ws_b, "takeover_result")
            assert expired_b["request_id"] == rid
            assert expired_b["status"] == "expired"
            assert app.state.control.owner is not None

            # Expired request cannot be confirmed afterwards.
            ws_a.send_json({"type": "takeover_response",
                            "request_id": rid, "accept": True})
            assert recv_json(ws_a, "error")["code"] == "TAKEOVER_REQUEST_INVALID"

            # Owner disconnects while another request is pending: B is told
            # it can take over without confirmation.
            ws_b.send_json({"type": "takeover.request"})
            busy2 = recv_json(ws_b, "error")
            rid2 = busy2["takeover"]["request_id"]
            req_a2 = recv_json(ws_a, "takeover_request")
            assert req_a2["request_id"] == rid2
            ws_a.close()
            result = recv_json(ws_b, "takeover_result")
            assert result["request_id"] == rid2
            assert result["status"] == "released"
            deadline = time.monotonic() + 2.0
            while app.state.control.owner is not None and time.monotonic() < deadline:
                time.sleep(0.01)
            ws_b.send_json({"type": "lease.acquire"})
            assert recv_json(ws_b, "lease")["status"] == "acquired"


def test_takeover_does_not_bypass_software_stop_latch(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    key_a, subject_a, _ = _issue_token(app)
    key_b, subject_b, _ = _issue_token(app)
    with TestClient(app) as client:
        with client.websocket_connect(
                "/ws", subprotocols=["roboparty.v2.proto"]) as ws_a, \
             client.websocket_connect(
                "/ws", subprotocols=["roboparty.v2.proto"]) as ws_b:
            authenticate_ws(ws_a, key_a, subject_a)
            authenticate_ws(ws_b, key_b, subject_b)
            recv_envelope(ws_a, "conn")
            recv_envelope(ws_b, "conn")
            ws_a.send_json({"type": "lease.acquire"})
            assert recv_json(ws_a, "lease")["status"] == "acquired"
            ws_b.send_json({"type": "takeover.request"})
            busy = recv_json(ws_b, "error")
            rid = busy["takeover"]["request_id"]
            recv_json(ws_a, "takeover_request")
            ws_a.send_json({"type": "takeover_response",
                            "request_id": rid, "accept": True})
            recv_json(ws_a, "lease")
            recv_json(ws_a, "takeover_result")
            recv_json(ws_b, "takeover_result")

            # Latch software stop on A's socket, then try to acquire as B.
            stop = Envelope()
            stop.stop.status = "request"
            stop.stop.request_id = "s1"
            ws_a.send_bytes(stop.SerializeToString())
            assert recv_envelope(ws_a, "stop_ack").stop_ack.status == "received"
            assert recv_envelope(ws_a, "stop_ack").stop_ack.status == "stopped"
            ws_b.send_json({"type": "lease.acquire"})
            stopped = recv_json(ws_b, "error")
            assert stopped["code"] == "CONTROL_STOPPED"
            clear = Envelope()
            clear.stop.status = "clear"
            clear.stop.request_id = "s2"
            ws_b.send_bytes(clear.SerializeToString())
            assert recv_envelope(ws_b, "stop_ack").stop_ack.status == "cleared"
            ws_b.send_json({"type": "lease.acquire"})
            assert recv_json(ws_b, "lease")["status"] == "acquired"
