# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""App-initiated 6-digit code pairing sessions and signed identity payload."""

import base64
import json
import logging
import re
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from rp_server.auth.pairing import PairingError, PairingManager
from rp_server.auth.tls import ensure_self_signed
from rp_server.transport.ws_server import create_app


def app_keypair():
    key = ec.generate_private_key(ec.SECP256R1())
    der = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return key, base64.b64encode(der).decode()


def app_public_key() -> str:
    return app_keypair()[1]


def start(manager, public_key=None, device_name="phone"):
    return manager.start_session(public_key or app_public_key(), device_name)


def test_session_code_is_one_time_and_persists(tmp_path):
    clock = [1000.0]
    manager = PairingManager(tmp_path / 'apps.json', ttl=60, now=lambda: clock[0])
    assert manager.list_apps() == []
    _, public = app_keypair()
    session = manager.start_session(public)
    assert session["sessionId"]
    assert re.fullmatch(r"\d{6}", session["code"])
    assert session["method"] == "code"
    assert session["ttl"] == 60

    app = manager.submit_code(session["sessionId"], public, session["code"], 'phone')
    assert app['appKeyId'] and app['scopes'] == ['read', 'control']
    assert (tmp_path / 'apps.json').stat().st_mode & 0o777 == 0o600
    stored = json.loads((tmp_path / 'apps.json').read_text())
    assert app['appKeyId'] in stored
    with pytest.raises(PairingError) as exc:
        manager.submit_code(session["sessionId"], manager._load_apps()[app['appKeyId']]["publicKey"],
                            session["code"], 'phone')
    assert exc.value.code == 'PAIR_SESSION_INVALID'


def test_wrong_and_expired_code_are_rejected(tmp_path):
    clock = [1000.0]
    manager = PairingManager(tmp_path / 'apps.json', ttl=1, now=lambda: clock[0])
    key, public = app_keypair()
    session = start(manager, public)
    wrong = "000000" if session["code"] != "000000" else "000001"
    with pytest.raises(PairingError) as exc:
        manager.submit_code(session["sessionId"], public, wrong)
    assert exc.value.code == 'PAIR_CODE_INVALID'

    session = manager.start_session(public)
    clock[0] += 2
    with pytest.raises(PairingError) as exc:
        manager.submit_code(session["sessionId"], public, session["code"])
    assert exc.value.code == 'PAIR_SESSION_EXPIRED'
    assert manager.list_apps() == []


def test_single_active_session_rejects_other_app_and_restart_invalidates_code(tmp_path):
    manager = PairingManager(tmp_path / 'apps.json', now=lambda: 1000.0)
    _, first_pub = app_keypair()
    _, second_pub = app_keypair()
    first = manager.start_session(first_pub)
    with pytest.raises(PairingError) as exc:
        manager.start_session(second_pub)
    assert exc.value.code == "PAIR_SESSION_ACTIVE"
    old_code = first["code"]
    old_id = first["sessionId"]
    restarted = manager.start_session(first_pub)
    assert restarted["sessionId"] != old_id
    with pytest.raises(PairingError) as exc:
        manager.submit_code(old_id, first_pub, old_code)
    assert exc.value.code == "PAIR_SESSION_INVALID"


def test_repeated_wrong_codes_lock_session(tmp_path):
    manager = PairingManager(tmp_path / 'apps.json', now=lambda: 1000.0)
    key, public = app_keypair()
    session = start(manager, public)
    wrong = "000000" if session["code"] != "000000" else "000001"
    for _ in range(2):
        with pytest.raises(PairingError) as exc:
            manager.submit_code(session["sessionId"], public, wrong)
        assert exc.value.code == "PAIR_CODE_INVALID"
    with pytest.raises(PairingError) as exc:
        manager.submit_code(session["sessionId"], public, wrong)
    assert exc.value.code == "PAIR_CODE_LOCKED"
    with pytest.raises(PairingError) as exc:
        manager.submit_code(session["sessionId"], public, session["code"])
    assert exc.value.code == "PAIR_SESSION_INVALID"


def test_revoke_and_invalid_key(tmp_path):
    manager = PairingManager(tmp_path / 'apps.json', now=lambda: 1000.0)
    _, public = app_keypair()
    session = manager.start_session(public)
    with pytest.raises(PairingError) as exc:
        manager.submit_code(session["sessionId"], 'not-base64', session["code"])
    assert exc.value.code == 'INVALID_PUBLIC_KEY'

    app = manager.submit_code(session["sessionId"], public, session["code"], 'tablet')
    assert manager.revoke(app['appKeyId']) is True
    listed = manager.list_apps()
    assert listed[0]['revoked'] is True
    assert manager.revoke('missing') is False


def test_single_owner_replaces_previous_user_key(tmp_path):
    manager = PairingManager(tmp_path / 'apps.json', single_owner=True, now=lambda: 1000.0)
    _, first_pub = app_keypair()
    _, second_pub = app_keypair()
    first_session = manager.start_session(first_pub, 'old-phone')
    first = manager.submit_code(first_session["sessionId"], first_pub,
                                first_session["code"], 'old-phone')
    second_session = manager.start_session(second_pub, 'new-phone')
    second = manager.submit_code(second_session["sessionId"], second_pub,
                                 second_session["code"], 'new-phone')

    assert second['replaced'] == [first['appKeyId']]
    old = manager.get_app(first['appKeyId'])
    assert old['revoked'] is True
    assert old['revokedReason'] == 'replaced-by-new-pairing'
    assert old['replacedBy'] == second['appKeyId']
    assert manager.get_app(second['appKeyId'])['revoked'] is False


def test_single_owner_preserves_admin_key(tmp_path):
    path = tmp_path / 'apps.json'
    manager = PairingManager(path, single_owner=True, preserve_admin=True,
                             now=lambda: 1000.0)
    _, admin_pub = app_keypair()
    admin_session = manager.start_session(admin_pub, 'admin')
    admin = manager.submit_code(admin_session["sessionId"], admin_pub,
                                admin_session["code"], 'admin')
    stored = json.loads(path.read_text())
    stored[admin['appKeyId']]['scopes'].append('admin')
    path.write_text(json.dumps(stored))

    _, user_pub = app_keypair()
    user_session = manager.start_session(user_pub, 'user')
    user = manager.submit_code(user_session["sessionId"], user_pub,
                               user_session["code"], 'user')
    assert manager.get_app(admin['appKeyId'])['revoked'] is False
    assert manager.get_app(user['appKeyId'])['revoked'] is False


TUI_SCRIPT = """\
import json, sys
req = json.loads(sys.stdin.readline())
result = {"identity": {"serial": "SN-1", "serialSource": "device-tree",
                       "machineId": "machine-1", "model": "robopi2",
                       "hostname": "robopi2"}}
print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}))
"""


def make_app(tmp_path, monkeypatch, clock=None, ttl=2):
    monkeypatch.delenv("RP_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("RP_DEVICE_KEY", raising=False)
    exe = tmp_path / "robopi-tui"
    exe.write_text("#!/usr/bin/env python3\n" + TUI_SCRIPT)
    exe.chmod(0o755)
    sn = tmp_path / "robot-sn"
    sn.write_text("SW-SN-1\n", encoding="utf-8")
    cert = tmp_path / "tls.crt"
    keyfile = tmp_path / "tls.key"
    assert ensure_self_signed(cert, keyfile)
    clock = clock or [100.0]
    app = create_app({
        "server": {"mock": True},
        "transports": {},
        "tui": {"enabled": True, "executable": str(exe)},
        "tls": {"enabled": True, "certfile": str(cert), "keyfile": str(keyfile)},
        "pairing": {"code_ttl_s": ttl, "clock": lambda: clock[0]},
        "identity": {
            "device_key": str(tmp_path / "key"),
            "apps_path": str(tmp_path / "apps.json"),
            "software_sn": str(sn),
        },
    })
    app.state.rp.joy.reset = Mock()
    app.state.rp.motors.clear_errors = Mock()
    app.state.rp.policy.stop = AsyncMock()
    return app


def _urlsafe_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def test_http_session_prints_only_code_and_returns_signed_identity(tmp_path, monkeypatch, caplog):
    clock = [100.0]
    app = make_app(tmp_path, monkeypatch, clock=clock, ttl=2)
    key, public = app_keypair()
    caplog.set_level(logging.INFO, logger="rp_server.transport")
    with TestClient(app) as client:
        started = client.post("/pair/session/start",
                              json={"appPublicKey": public,
                                    "deviceName": "handheld", "method": "code"})
        assert started.status_code == 200
        body = started.json()
        assert set(body) == {"sessionId", "method", "expiresAt", "ttl"}
        assert body["method"] == "code" and body["ttl"] == 2
        assert "uri" not in started.text and "roboparty://" not in started.text
        match = re.search(r"pairing code: (\d{6})", caplog.text)
        assert match, caplog.text
        code = match.group(1)
        assert code not in started.text

        # Single active session: another app key is rejected while this one lives.
        _, other_public = app_keypair()
        busy = client.post("/pair/session/start",
                           json={"appPublicKey": other_public, "method": "code"})
        assert busy.status_code == 409
        assert busy.json()["error"]["code"] == "PAIR_SESSION_ACTIVE"

        wrong = "000000" if code != "000000" else "000001"
        rejected = client.post("/pair/session/verify", json={
            "sessionId": body["sessionId"], "code": wrong,
            "appPublicKey": public, "deviceName": "handheld"})
        assert rejected.status_code == 400
        assert rejected.json()["error"]["code"] == "PAIR_CODE_INVALID"

        verified = client.post("/pair/session/verify", json={
            "sessionId": body["sessionId"], "code": code,
            "appPublicKey": public, "deviceName": "handheld"})
        assert verified.status_code == 200, verified.text
        result = verified.json()
        assert result["ok"] is True
        assert result["appKeyId"]
        identity = result["identity"]
        assert identity["serial"] == "SN-1"
        assert identity["machineId"] == "machine-1"
        assert identity["softwareSn"] == "SW-SN-1"
        assert identity["tlsEnabled"] is True
        assert identity["tlsSpkiSha256"]
        assert identity["deviceSpkiSha256"]
        assert identity["devicePublicKey"]
        assert identity["appKeyId"] == result["appKeyId"]
        assert code not in verified.text
        assert "uri" not in result
        signed_bytes = _urlsafe_decode(identity["signedPayload"])
        device_key = serialization.load_der_public_key(
            base64.b64decode(identity["devicePublicKey"]))
        device_key.verify(base64.b64decode(identity["signature"]), signed_bytes)
        signed = json.loads(signed_bytes)
        assert signed["tlsSpkiSha256"] == identity["tlsSpkiSha256"]
        assert signed["serial"] == "SN-1"
        assert signed["softwareSn"] == "SW-SN-1"

        # One-time: reusing the session fails.
        again = client.post("/pair/session/verify", json={
            "sessionId": body["sessionId"], "code": code,
            "appPublicKey": public})
        assert again.status_code == 400
        assert again.json()["error"]["code"] == "PAIR_SESSION_INVALID"

        # A new session expires after the short TTL.
        restarted = client.post("/pair/session/start",
                                json={"appPublicKey": public, "method": "code"})
        assert restarted.status_code == 200
        clock[0] += 5
        latest_code = re.findall(r"pairing code: (\d{6})", caplog.text)[-1]
        expired = client.post("/pair/session/verify", json={
            "sessionId": restarted.json()["sessionId"],
            "code": latest_code,
            "appPublicKey": public})
        assert expired.status_code == 400
        assert expired.json()["error"]["code"] in ("PAIR_SESSION_EXPIRED", "PAIR_SESSION_INVALID")


def test_old_uri_routes_removed_and_public_surface_tight(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        for path in ("/pair/code", "/pair/register"):
            assert client.post(path, json={}).status_code in (401, 404, 405)
        # Pairing session endpoints are reachable without a bearer token; normal
        # APIs still require authentication.
        assert client.post("/pair/session/start", json={}).status_code == 400
        assert client.get("/api/about").status_code == 401
        assert client.get("/api/status").status_code == 401
