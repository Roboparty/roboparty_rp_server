# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""In-band JWT renewal on an established /ws-json session."""

import base64
import time

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from rp_server.auth.app_auth import issue_token
from rp_server.auth.device_key import load_or_create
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
    return result


def pair(app, scopes=("read", "control")):
    private = ec.generate_private_key(ec.SECP256R1())
    der = private.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo)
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
        payload = ws.receive_json()
        if payload.get("type") == kind:
            return payload
    raise AssertionError(f"no {kind!r} message received")


def authenticate(ws, private, key_id, token=None):
    request = {"type": "auth_request", "device_id": key_id, "timestamp": 0}
    if token:
        request["token"] = token
    ws.send_json(request)
    challenge = recv(ws, "challenge")["challenge_code"]
    ws.send_json({"type": "challenge_response", "device_id": key_id,
                  "signature": sign(private, f"{key_id}:{challenge}")})
    return recv(ws, "auth_result")


def test_renewal_keeps_both_tokens_and_survives_old_expiry(app):
    private, key_id = pair(app)
    with TestClient(app) as client:
        with client.websocket_connect("/ws-json") as ws:
            first = authenticate(ws, private, key_id)
            assert first["ok"] is True
            old_token = first["token"]

            time.sleep(TTL_S / 2 + 0.3)  # past the server's TTL/2 gate  # past TTL/2, so renewal is allowed
            renewed = authenticate(ws, private, key_id)
            assert renewed["ok"] is True and renewed["renew"] is True
            new_token = renewed["token"]
            assert new_token != old_token
            assert renewed["expires_at"] > first["expires_at"]
            assert renewed["expires_in_ms"] <= TTL_S * 1000 + 100

            # Both tokens are accepted while the old one is unexpired.
            ws.send_json({"type": "heartbeat", "token": old_token})
            recv(ws, "heartbeat")  # no exception == socket still open

            # Wait until the old token's exp (reported in ms) has certainly
            # passed. The watchdog and the per-message check must already be
            # using the renewed token, or this heartbeat closes with 1008.
            wait_s = (first["expires_at"] + 300 - int(time.time() * 1000)) / 1000
            if wait_s > 0:
                time.sleep(wait_s)
            assert renewed["expires_at"] > int(time.time() * 1000)
            ws.send_json({"type": "heartbeat", "token": new_token})
            recv(ws, "heartbeat")  # no exception == socket still open


def test_renewal_must_use_the_session_app_key(app):
    owner, owner_id = pair(app)
    _, other_id = pair(app)
    with TestClient(app) as client:
        with client.websocket_connect("/ws-json") as ws:
            first = authenticate(ws, owner, owner_id)
            assert first["ok"] is True

            ws.send_json({"type": "auth_request", "device_id": other_id})
            rejected = recv(ws, "auth_result")
            assert rejected["ok"] is False and rejected["renew"] is True

            # A failed renewal must not close the socket or drop the lease.
            ws.send_json({"type": "heartbeat", "token": first["token"]})
            recv(ws, "heartbeat")  # no exception == socket still open


def test_early_renewal_is_refused(app):
    private, key_id = pair(app)
    with TestClient(app) as client:
        with client.websocket_connect("/ws-json") as ws:
            first = authenticate(ws, private, key_id)
            assert first["ok"] is True

            # Right after issuance more than half the TTL remains.
            ws.send_json({"type": "auth_request", "device_id": key_id,
                          "token": first["token"]})
            early = recv(ws, "auth_result")
            assert early["ok"] is False and early["renew"] is True
            assert "early" in early["reason"]

            ws.send_json({"type": "heartbeat", "token": first["token"]})
            recv(ws, "heartbeat")  # no exception == socket still open


def test_renewal_after_lost_response_uses_presented_token(app):
    """The client keeps its old token if the renewal reply is lost."""
    private, key_id = pair(app)
    with TestClient(app) as client:
        with client.websocket_connect("/ws-json") as ws:
            first = authenticate(ws, private, key_id)
            time.sleep(TTL_S / 2 + 0.3)  # past the server's TTL/2 gate
            renewed = authenticate(ws, private, key_id, token=first["token"])
            assert renewed["ok"] is True and renewed["renew"] is True

            # The server holds a fresh token, but the client can only present
            # the older one; this compensation is allowed once.
            again = authenticate(ws, private, key_id, token=first["token"])
            assert again["ok"] is True and again["renew"] is True

            # A second immediate retry with the same old token is refused.
            ws.send_json({"type": "auth_request", "device_id": key_id,
                          "token": first["token"]})
            refused = recv(ws, "auth_result")
            assert refused["ok"] is False and "early" in refused["reason"]

            # Once TTL/2 passes, the normal gate reopens and the flag clears.
            time.sleep(TTL_S / 2 + 0.5)  # gate reopens, compensation flag clears
            normal = authenticate(ws, private, key_id, token=again["token"])
            assert normal["ok"] is True


def test_token_from_another_app_is_rejected(app):
    owner, owner_id = pair(app)
    _, other_id = pair(app)
    foreign, _ = issue_token(app.state.test_key, other_id, ["read", "control"], ttl=300)
    with TestClient(app) as client:
        with client.websocket_connect("/ws-json") as ws:
            first = authenticate(ws, owner, owner_id)
            assert first["ok"] is True

            ws.send_json({"type": "heartbeat", "token": foreign})
            failed = recv(ws, "auth_result")
            assert failed["ok"] is False
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()


def test_configured_ttl_is_applied(app):
    """`auth.token_ttl_s` is what the app uses to schedule renewal."""
    private, key_id = pair(app, scopes=("read",))
    with TestClient(app) as client:
        with client.websocket_connect("/ws-json") as ws:
            result = authenticate(ws, private, key_id)
            assert result["ok"] is True
            assert (TTL_S - 1) * 1000 <= result["expires_in_ms"] <= TTL_S * 1000
            assert result["expires_at"] - int(time.time() * 1000) <= TTL_S * 1000 + 100


def test_short_ttl_is_clamped(tmp_path, monkeypatch):
    monkeypatch.delenv("RP_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("RP_DEVICE_KEY", raising=False)
    monkeypatch.delenv("RP_JWT_TTL", raising=False)
    app = create_app({
        "server": {"mock": True},
        "transports": {},
        "tui": {"enabled": False},
        "auth": {"token_ttl_s": TTL_S},
        "identity": {"device_key": str(tmp_path / "key"),
                     "apps_path": str(tmp_path / "apps.json")},
    })
    private, key_id = pair(app)
    with TestClient(app) as client:
        with client.websocket_connect("/ws-json") as ws:
            result = authenticate(ws, private, key_id)
            assert result["ok"] is True
            assert 59_000 <= result["expires_in_ms"] <= 60_000


def test_revoked_key_rejects_renewal_and_new_handshake(app):
    owner, owner_id = pair(app)
    other, other_id = pair(app)
    with TestClient(app) as client:
        with client.websocket_connect("/ws-json") as ws:
            first = authenticate(ws, owner, owner_id)
            assert first["ok"] is True
            assert app.state.pairing.revoke(owner_id, reason="revoked-by-app") is True
            ws.send_json({"type": "heartbeat", "token": first["token"]})
            failed = recv(ws, "auth_result")
            assert failed["ok"] is False
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()

        with client.websocket_connect("/ws-json") as ws:
            ws.send_json({"type": "auth_request", "device_id": owner_id,
                          "timestamp": 0})
            rejected = recv(ws, "auth_result")
            assert rejected["ok"] is False

        with client.websocket_connect("/ws-json") as ws:
            still = authenticate(ws, other, other_id)
            assert still["ok"] is True
