# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""App-initiated 6-digit code pairing sessions and signed identity payload."""

import asyncio
import base64
import hashlib
import json
import logging
import re
import time
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from rp_server.auth.app_auth import issue_token
from rp_server.auth.device_key import load_or_create
from rp_server.auth.pairing import PairingError, PairingManager
from rp_server.auth.tls import ensure_self_signed
from rp_server.drivers.leds import LedBackend
from rp_server.protocol.codec import Envelope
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


def test_six_wrong_codes_ban_key_for_two_hours_then_expire(tmp_path):
    clock = [1000.0]
    manager = PairingManager(tmp_path / 'apps.json', now=lambda: clock[0])
    key, public = app_keypair()
    session = start(manager, public)
    wrong = "000000" if session["code"] != "000000" else "000001"
    for index in range(5):
        with pytest.raises(PairingError) as exc:
            manager.submit_code(session["sessionId"], public, wrong)
        assert exc.value.code == "PAIR_CODE_INVALID"
        assert exc.value.remaining_attempts == 5 - index
    with pytest.raises(PairingError) as exc:
        manager.submit_code(session["sessionId"], public, wrong)
    assert exc.value.code == "PAIR_BLOCKED"
    assert exc.value.remaining_seconds == 7200
    assert exc.value.blocked_until == 1000.0 + 7200
    assert exc.value.alert["appKeyId"]

    # The blocked key cannot start a new session and the active session was
    # dropped so another key is not held hostage.
    clock[0] += 100
    with pytest.raises(PairingError) as exc:
        manager.start_session(public)
    assert exc.value.code == "PAIR_BLOCKED"
    assert exc.value.remaining_seconds == 7100
    assert exc.value.alert is None

    # Another public key is unaffected and can pair normally.
    _, other_public = app_keypair()
    other_session = manager.start_session(other_public, "other")
    other_app = manager.submit_code(other_session["sessionId"], other_public,
                                    other_session["code"], "other")
    assert other_app["appKeyId"]
    assert manager.get_app(other_app["appKeyId"])["revoked"] is False

    # A fresh manager (rp_server restart) still sees the persisted ban.
    reloaded = PairingManager(tmp_path / 'apps.json', now=lambda: clock[0])
    with pytest.raises(PairingError) as exc:
        reloaded.start_session(public)
    assert exc.value.code == "PAIR_BLOCKED"
    assert exc.value.remaining_seconds == 7100

    # After the two-hour window the same key can pair again.
    clock[0] = 1000.0 + 7201
    fresh = reloaded.start_session(public, "phone")
    app = reloaded.submit_code(fresh["sessionId"], public, fresh["code"], "phone")
    assert reloaded.get_app(app["appKeyId"])["revoked"] is False

    state_path = tmp_path / 'pairing-state.json'
    audit_path = tmp_path / 'pairing-audit.jsonl'
    assert state_path.stat().st_mode & 0o777 == 0o600
    assert audit_path.stat().st_mode & 0o777 == 0o600
    state = json.loads(state_path.read_text())
    assert public not in state_path.read_text()
    audit_text = audit_path.read_text()
    events = [json.loads(line) for line in audit_text.splitlines()]
    assert "pairing_blocked" in [event["event"] for event in events]
    assert "pairing_block_expired" in [event["event"] for event in events]
    blocked = next(event for event in events if event["event"] == "pairing_blocked")
    assert blocked["failureCount"] == 6
    assert blocked["method"] == "code"
    assert public not in audit_text
    assert wrong not in audit_text
    assert "signature" not in audit_text.lower()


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


def test_default_multi_device_pairing_keeps_previous_user_keys(tmp_path):
    manager = PairingManager(tmp_path / 'apps.json', now=lambda: 1000.0)
    _, first_pub = app_keypair()
    _, second_pub = app_keypair()
    first_session = manager.start_session(first_pub, 'old-phone')
    first = manager.submit_code(first_session["sessionId"], first_pub,
                                first_session["code"], 'old-phone')
    second_session = manager.start_session(second_pub, 'new-phone')
    second = manager.submit_code(second_session["sessionId"], second_pub,
                                 second_session["code"], 'new-phone')

    assert first['replaced'] == []
    assert second['replaced'] == []
    assert manager.get_app(first['appKeyId'])['revoked'] is False
    assert manager.get_app(second['appKeyId'])['revoked'] is False
    assert {app['appKeyId'] for app in manager.list_apps()} == {
        first['appKeyId'], second['appKeyId']}


TUI_SCRIPT = """\
import json, sys
req = json.loads(sys.stdin.readline())
result = {"identity": {"serial": "SN-1", "serialSource": "device-tree",
                       "machineId": "machine-1", "model": "robopi2",
                       "hostname": "robopi2"}}
print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}))
"""


def make_app(tmp_path, monkeypatch, clock=None, ttl=2, leds=None,
             pairing_extra=None, real_clock=False):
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
    pairing_cfg = {"code_ttl_s": ttl, "clock": lambda: clock[0]}
    if real_clock:
        pairing_cfg.pop("clock")
    pairing_cfg.update(pairing_extra or {})
    config = {
        "server": {"mock": True},
        "transports": {},
        "tui": {"enabled": True, "executable": str(exe)},
        "tls": {"enabled": True, "certfile": str(cert), "keyfile": str(keyfile)},
        "pairing": pairing_cfg,
        "identity": {
            "device_key": str(tmp_path / "key"),
            "apps_path": str(tmp_path / "apps.json"),
            "software_sn": str(sn),
        },
    }
    if leds is not None:
        config["leds"] = leds
    app = create_app(config)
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


def fake_sleep(backend):
    async def sleep(duration):
        backend.events.append(("sleep", duration))
        await asyncio.sleep(0)
    return sleep


def wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


def color_count(backend):
    return sum(1 for event in backend.events if event[0] == "color")


def color_app(tmp_path, monkeypatch, sequence=("red", "red", "blue", "green"),
              ttl=60, **kwargs):
    backend = FakeLedBackend()
    picks = iter(sequence)

    def choice(colors):
        return next(picks)

    app = make_app(
        tmp_path, monkeypatch, ttl=ttl,
        leds={"backend": backend, "sleep": fake_sleep(backend)},
        pairing_extra={"color_rng": choice},
        **kwargs,
    )
    return app, backend


def test_http_color_session_displays_timing_replay_and_success_saves_identity(
        tmp_path, monkeypatch, caplog):
    clock = [100.0]
    app, backend = color_app(tmp_path, monkeypatch, clock=clock, ttl=60)
    key, public = app_keypair()
    caplog.set_level(logging.DEBUG)
    with TestClient(app) as client:
        identity = client.get("/identity").json()
        assert "pair-color-v1" in identity["features"]

        started = client.post("/pair/session/start",
                              json={"appPublicKey": public,
                                    "deviceName": "handheld",
                                    "method": "color"})
        assert started.status_code == 200, started.text
        body = started.json()
        assert set(body) == {"sessionId", "method", "expiresAt", "ttl", "timing"}
        assert body["method"] == "color"
        assert body["timing"] == {
            "prepareS": 3.0, "onS": 1.5, "gapS": 0.5, "count": 4,
        }
        lowered = started.text.lower()
        for word in ("red", "yellow", "blue", "green", "sequence"):
            assert word not in lowered

        assert wait_until(lambda: color_count(backend) == 4
                          and backend.events[-1] == ("off",))
        assert sum(1 for event in backend.events if event[0] == "sleep"
                   and event[1] == 3.0) == 1
        assert sum(1 for event in backend.events if event[0] == "sleep"
                   and event[1] == 1.5) == 4
        assert sum(1 for event in backend.events if event[0] == "sleep"
                   and event[1] == 0.5) == 3
        # Initial all-off takeover precedes the preparation delay.
        assert backend.events[0] == ("off",)
        assert backend.events[1] == ("sleep", 3.0)
        assert [event[1] for event in backend.events if event[0] == "color"] == [
            (255, 0, 0), (255, 0, 0), (0, 0, 255), (0, 255, 0),
        ]
        # No auto-loop.
        settled = len(backend.events)
        time.sleep(0.05)
        assert len(backend.events) == settled

        before_replay = len(backend.events)
        replayed = client.post("/pair/session/replay", json={
            "sessionId": body["sessionId"], "appPublicKey": public})
        assert replayed.status_code == 200, replayed.text
        assert replayed.json()["ok"] is True
        assert "timing" in replayed.json()
        assert wait_until(lambda: color_count(backend) == 8
                          and backend.events[-1] == ("off",))
        assert backend.events[before_replay:] == [
            ("off",), ("sleep", 3.0),
            ("color", (255, 0, 0)), ("sleep", 1.5), ("off",), ("sleep", 0.5),
            ("color", (255, 0, 0)), ("sleep", 1.5), ("off",), ("sleep", 0.5),
            ("color", (0, 0, 255)), ("sleep", 1.5), ("off",), ("sleep", 0.5),
            ("color", (0, 255, 0)), ("sleep", 1.5), ("off",),
        ]

        wrong = client.post("/pair/session/verify", json={
            "sessionId": body["sessionId"],
            "colors": ["green", "green", "green", "green"],
            "appPublicKey": public, "deviceName": "handheld"})
        assert wrong.status_code == 400
        assert wrong.json()["error"]["code"] == "PAIR_COLOR_INVALID"
        assert ("restore",) not in backend.events
        assert app.state.leds.active is True

        verified = client.post("/pair/session/verify", json={
            "sessionId": body["sessionId"],
            "colors": ["red", "red", "blue", "green"],
            "appPublicKey": public, "deviceName": "handheld"})
        assert verified.status_code == 200, verified.text
        result = verified.json()
        assert result["ok"] is True
        assert result["appKeyId"]
        assert result["identity"]["tlsSpkiSha256"]
        assert result["identity"]["deviceSpkiSha256"]
        assert "sequence" not in result
        assert "colors" not in result
        assert backend.events[-2:] == [("off",), ("restore",)]
        assert backend.events.count(("restore",)) == 1
        assert app.state.leds.active is False

        again = client.post("/pair/session/verify", json={
            "sessionId": body["sessionId"],
            "colors": ["red", "red", "blue", "green"],
            "appPublicKey": public})
        assert again.status_code == 400
        assert again.json()["error"]["code"] == "PAIR_SESSION_INVALID"

        # The hidden answer must not appear in any server log record.
        messages = " ".join(record.getMessage() for record in caplog.records
                            if record.name.startswith("rp_server"))
        lowered_log = messages.lower()
        for word in ("yellow", "blue", "green", "red red", "signature"):
            assert word not in lowered_log


def test_color_wrong_attempts_ban_on_sixth_and_restore_lamp(tmp_path, monkeypatch):
    app, backend = color_app(tmp_path, monkeypatch)
    key, public = app_keypair()
    with TestClient(app) as client:
        started = client.post("/pair/session/start", json={
            "appPublicKey": public, "method": "color"}).json()
        assert wait_until(lambda: color_count(backend) == 4)
        wrong = ["green", "green", "green", "green"]
        for index in range(5):
            rejected = client.post("/pair/session/verify", json={
                "sessionId": started["sessionId"], "colors": wrong,
                "appPublicKey": public})
            assert rejected.status_code == 400
            error = rejected.json()["error"]
            assert error["code"] == "PAIR_COLOR_INVALID"
            assert error["remainingAttempts"] == 5 - index
            assert app.state.leds.active is True
        rejected = client.post("/pair/session/verify", json={
            "sessionId": started["sessionId"], "colors": wrong,
            "appPublicKey": public})
        assert rejected.status_code == 429
        error = rejected.json()["error"]
        assert error["code"] == "PAIR_BLOCKED"
        assert error["remainingSeconds"] == 7200
        assert error["remainingAttempts"] == 0
        assert app.state.leds.active is False
        assert backend.events.count(("restore",)) == 1
        assert backend.events[-1] == ("restore",)
        again = client.post("/pair/session/verify", json={
            "sessionId": started["sessionId"],
            "colors": ["red", "red", "blue", "green"],
            "appPublicKey": public})
        assert again.status_code == 429
        assert again.json()["error"]["code"] == "PAIR_BLOCKED"


def test_color_cancel_releases_lamp_and_invalidates_session(tmp_path, monkeypatch):
    app, backend = color_app(tmp_path, monkeypatch)
    key, public = app_keypair()
    with TestClient(app) as client:
        started = client.post("/pair/session/start", json={
            "appPublicKey": public, "method": "color"}).json()
        cancel = client.post("/pair/session/cancel", json={
            "sessionId": started["sessionId"], "appPublicKey": public})
        assert cancel.status_code == 200, cancel.text
        assert cancel.json() == {"ok": True}
        assert app.state.leds.active is False
        assert backend.events[-1] == ("restore",)
        assert backend.events.count(("restore",)) == 1
        # Cancellation is idempotent and never restores twice.
        cancel_again = client.post("/pair/session/cancel", json={
            "sessionId": started["sessionId"], "appPublicKey": public})
        assert cancel_again.status_code == 200
        assert backend.events.count(("restore",)) == 1
        verify = client.post("/pair/session/verify", json={
            "sessionId": started["sessionId"],
            "colors": ["red", "red", "blue", "green"],
            "appPublicKey": public})
        assert verify.status_code == 400
        assert verify.json()["error"]["code"] in (
            "PAIR_SESSION_INVALID", "PAIR_SESSION_EXPIRED")
        replay = client.post("/pair/session/replay", json={
            "sessionId": started["sessionId"], "appPublicKey": public})
        assert replay.status_code == 400


def test_color_session_timeout_releases_lamp_and_reports_expired(tmp_path, monkeypatch):
    app, backend = color_app(tmp_path, monkeypatch, ttl=1, real_clock=True)
    key, public = app_keypair()
    with TestClient(app) as client:
        started = client.post("/pair/session/start", json={
            "appPublicKey": public, "method": "color"})
        assert started.status_code == 200, started.text
        session_id = started.json()["sessionId"]
        assert wait_until(lambda: ("restore",) in backend.events, timeout=3.0)
        assert app.state.leds.active is False
        assert backend.events.count(("restore",)) == 1
        expired = client.post("/pair/session/verify", json={
            "sessionId": session_id,
            "colors": ["red", "red", "blue", "green"],
            "appPublicKey": public})
        assert expired.status_code == 400
        assert expired.json()["error"]["code"] == "PAIR_SESSION_EXPIRED"
        replay = client.post("/pair/session/replay", json={
            "sessionId": session_id, "appPublicKey": public})
        assert replay.status_code == 400
        assert replay.json()["error"]["code"] == "PAIR_SESSION_EXPIRED"
        assert backend.events.count(("restore",)) == 1


def test_color_method_disabled_without_led_falls_back_to_code(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch, leds={"enabled": False},
                   pairing_extra={})
    key, public = app_keypair()
    with TestClient(app) as client:
        identity = client.get("/identity").json()
        assert "pair-color-v1" not in identity["features"]
        unsupported = client.post("/pair/session/start", json={
            "appPublicKey": public, "method": "color"})
        assert unsupported.status_code == 400
        assert unsupported.json()["error"]["code"] == "PAIR_METHOD_UNSUPPORTED"
        started = client.post("/pair/session/start", json={
            "appPublicKey": public, "method": "code"})
        assert started.status_code == 200, started.text
        assert started.json()["method"] == "code"
        assert "sequence" not in started.text.lower()
        assert "timing" not in started.json()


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


def _key_id(public_key: str) -> str:
    return hashlib.sha256(base64.b64decode(public_key)).hexdigest()[:16]


def _ws_recv_json(ws, kind):
    for _ in range(400):
        message = ws.receive()
        if message["type"] == "websocket.close":
            raise AssertionError("websocket closed")
        raw = message.get("text")
        if raw is None:
            continue
        payload = json.loads(raw)
        if payload.get("type") == kind:
            return payload
    raise AssertionError(f"no {kind!r} message received")


def _ws_recv_body(ws, body):
    for _ in range(400):
        message = ws.receive()
        if message["type"] == "websocket.close":
            raise AssertionError("websocket closed")
        raw = message.get("bytes")
        if raw is None:
            continue
        env = Envelope()
        env.ParseFromString(raw)
        if env.WhichOneof("body") == body:
            return env
    raise AssertionError(f"no {body!r} envelope received")


def _ws_authenticate(ws, private, key_id):
    ws.send_json({"type": "auth_request", "device_id": key_id, "timestamp": 0})
    challenge = _ws_recv_json(ws, "challenge")["challenge_code"]
    signature = base64.b64encode(
        private.sign(f"{key_id}:{challenge}".encode(), ec.ECDSA(hashes.SHA256()))
    ).decode()
    ws.send_json({"type": "challenge_response", "device_id": key_id,
                  "signature": signature})
    assert _ws_recv_json(ws, "auth_result")["ok"] is True


def _register_ws_app(app):
    private = ec.generate_private_key(ec.SECP256R1())
    der = private.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    public = base64.b64encode(der).decode()
    pairing = app.state.pairing
    entry = pairing.register(pairing.generate_code()["code"], public, "watch")
    return private, entry["appKeyId"], public


def test_failures_are_per_key_across_code_and_color_and_audit_redacts(tmp_path):
    clock = [1000.0]
    manager = PairingManager(tmp_path / 'apps.json', now=lambda: clock[0],
                             color_rng=lambda colors: "red")
    _, public = app_keypair()
    color_session = manager.start_session(public, "pad", "color")
    wrong_colors = ["blue", "blue", "blue", "blue"]
    for _ in range(3):
        with pytest.raises(PairingError) as exc:
            manager.submit_color(color_session["sessionId"], public, wrong_colors)
        assert exc.value.code == "PAIR_COLOR_INVALID"
    code_session = manager.start_session(public, "pad", "code")
    wrong = "000000" if code_session["code"] != "000000" else "000001"
    for _ in range(2):
        with pytest.raises(PairingError) as exc:
            manager.submit_code(code_session["sessionId"], public, wrong)
        assert exc.value.code == "PAIR_CODE_INVALID"
    with pytest.raises(PairingError) as exc:
        manager.submit_code(code_session["sessionId"], public, wrong)
    assert exc.value.code == "PAIR_BLOCKED"
    assert exc.value.alert["failureCount"] == 6
    state = json.loads((tmp_path / "pairing-state.json").read_text())
    key_id = _key_id(public)
    assert state["keys"][key_id]["failures"] == 6
    assert state["keys"][key_id]["blockedUntil"] == 1000.0 + 7200
    audit_text = (tmp_path / "pairing-audit.jsonl").read_text()
    assert public not in audit_text
    assert wrong not in audit_text
    assert code_session["code"] not in audit_text
    assert "blue" not in audit_text
    assert "red" not in audit_text
    assert "signature" not in audit_text.lower()


def test_http_ban_survives_restart_reports_remaining_and_isolates_keys(
        tmp_path, monkeypatch, caplog):
    clock = [200.0]
    caplog.set_level(logging.INFO, logger="rp_server.transport")
    app = make_app(tmp_path, monkeypatch, clock=clock, ttl=120)
    banned_key, banned_public = app_keypair()
    _, other_public = app_keypair()
    with TestClient(app) as client:
        started = client.post("/pair/session/start", json={
            "appPublicKey": banned_public, "deviceName": "pad", "method": "code"})
        assert started.status_code == 200
        code = re.findall(r"pairing code: (\d{6})", caplog.text)[-1]
        wrong = "000000" if code != "000000" else "000001"
        for index in range(5):
            rejected = client.post("/pair/session/verify", json={
                "sessionId": started.json()["sessionId"], "code": wrong,
                "appPublicKey": banned_public, "deviceName": "pad"})
            assert rejected.status_code == 400
            error = rejected.json()["error"]
            assert error["code"] == "PAIR_CODE_INVALID"
            assert error["remainingAttempts"] == 5 - index
        rejected = client.post("/pair/session/verify", json={
            "sessionId": started.json()["sessionId"], "code": wrong,
            "appPublicKey": banned_public, "deviceName": "pad"})
        assert rejected.status_code == 429
        error = rejected.json()["error"]
        assert error["code"] == "PAIR_BLOCKED"
        assert error["remainingSeconds"] == 7200
        assert error["blockedUntil"] == 200.0 + 7200
        assert error["remainingAttempts"] == 0

        blocked_start = client.post("/pair/session/start", json={
            "appPublicKey": banned_public, "deviceName": "pad", "method": "code"})
        assert blocked_start.status_code == 429
        assert blocked_start.json()["error"]["code"] == "PAIR_BLOCKED"
        assert blocked_start.json()["error"]["remainingSeconds"] == 7200

        other_start = client.post("/pair/session/start", json={
            "appPublicKey": other_public, "deviceName": "other", "method": "code"})
        assert other_start.status_code == 200
        other_code = re.findall(r"pairing code: (\d{6})", caplog.text)[-1]
        other_verify = client.post("/pair/session/verify", json={
            "sessionId": other_start.json()["sessionId"], "code": other_code,
            "appPublicKey": other_public, "deviceName": "other"})
        assert other_verify.status_code == 200, other_verify.text
        assert other_verify.json()["appKeyId"]

    audit_text = (tmp_path / "pairing-audit.jsonl").read_text()
    assert banned_public not in audit_text
    assert code not in audit_text
    assert wrong not in audit_text
    assert "pairing_blocked" in audit_text

    clock[0] += 100
    restarted = make_app(tmp_path, monkeypatch, clock=clock, ttl=120)
    with TestClient(restarted) as client:
        still = client.post("/pair/session/start", json={
            "appPublicKey": banned_public, "deviceName": "pad", "method": "code"})
        assert still.status_code == 429
        assert still.json()["error"]["code"] == "PAIR_BLOCKED"
        assert still.json()["error"]["remainingSeconds"] == 7100

        clock[0] += 7200
        allowed = client.post("/pair/session/start", json={
            "appPublicKey": banned_public, "deviceName": "pad", "method": "code"})
        assert allowed.status_code == 200, allowed.text
        new_code = re.findall(r"pairing code: (\d{6})", caplog.text)[-1]
        verified = client.post("/pair/session/verify", json={
            "sessionId": allowed.json()["sessionId"], "code": new_code,
            "appPublicKey": banned_public, "deviceName": "pad"})
        assert verified.status_code == 200, verified.text


def test_first_connected_device_gets_ban_warning_once_across_restart(
        tmp_path, monkeypatch, caplog):
    clock = [300.0]
    caplog.set_level(logging.INFO, logger="rp_server.transport")
    app = make_app(tmp_path, monkeypatch, clock=clock, ttl=120)
    private, key_id, _ = _register_ws_app(app)
    with TestClient(app) as client:
        _, banned_public = app_keypair()
        banned_key_id = _key_id(banned_public)
        started = client.post("/pair/session/start", json={
            "appPublicKey": banned_public, "deviceName": "bad", "method": "code"})
        assert started.status_code == 200
        code = re.findall(r"pairing code: (\d{6})", caplog.text)[-1]
        wrong = "000000" if code != "000000" else "000001"
        rejected = None
        for _ in range(6):
            rejected = client.post("/pair/session/verify", json={
                "sessionId": started.json()["sessionId"], "code": wrong,
                "appPublicKey": banned_public, "deviceName": "bad"})
        assert rejected.status_code == 429
        assert rejected.json()["error"]["code"] == "PAIR_BLOCKED"

    # Restart rp_server before anyone connects: the warning is in the
    # fault history (SQLite) and survives the restart; no old Notice replay.
    clock[0] += 50
    restarted = make_app(tmp_path, monkeypatch, clock=clock, ttl=120)
    with TestClient(restarted) as client:
        with client.websocket_connect(
                "/ws", subprotocols=["roboparty.v2.proto"]) as ws:
            _ws_authenticate(ws, private, key_id)
            assert _ws_recv_body(ws, "conn").conn.protocol_version == 2
            _ws_recv_body(ws, "status")
            _ws_recv_body(ws, "fault_state")
            req = Envelope()
            req.fault_sync.since_seq = 0
            req.fault_sync.limit = 100
            ws.send_bytes(req.SerializeToString())
            resp = _ws_recv_body(ws, "fault_sync_response").fault_sync_response
            record = next(r for r in resp.records if r.code == "SRV_PAIRING_BLOCK_WARNING")
            assert record.severity == 2
            fields = {field.key: field.value for field in record.fields}
            assert fields["appKeyId"] == banned_key_id
            assert fields["failureCount"] == "6"
            assert banned_public not in str(fields)
            assert code not in str(fields) and wrong not in str(fields)

        # A second connection sees the same history record, no fresh notice.
        with client.websocket_connect(
                "/ws", subprotocols=["roboparty.v2.proto"]) as ws:
            _ws_authenticate(ws, private, key_id)
            _ws_recv_body(ws, "conn")
            _ws_recv_body(ws, "status")
            _ws_recv_body(ws, "fault_state")
            ws.send_json({"type": "lease.acquire"})
            seen_notice = False
            lease = None
            for _ in range(100):
                message = ws.receive()
                if message.get("text"):
                    payload = json.loads(message["text"])
                    if payload.get("type") == "lease":
                        lease = payload
                        break
                elif message.get("bytes"):
                    env = Envelope()
                    env.ParseFromString(message["bytes"])
                    if env.WhichOneof("body") == "notice":
                        seen_notice = True
            assert lease is not None and lease["status"] == "acquired"
            assert seen_notice is False

    # History stays across another restart (now from SQLite).
    restarted_again = make_app(tmp_path, monkeypatch, clock=clock, ttl=120)
    with TestClient(restarted_again) as client:
        with client.websocket_connect(
                "/ws", subprotocols=["roboparty.v2.proto"]) as ws:
            _ws_authenticate(ws, private, key_id)
            _ws_recv_body(ws, "conn")
            _ws_recv_body(ws, "status")
            _ws_recv_body(ws, "fault_state")
            req = Envelope()
            req.fault_sync.since_seq = 0
            req.fault_sync.limit = 100
            ws.send_bytes(req.SerializeToString())
            resp = _ws_recv_body(ws, "fault_sync_response").fault_sync_response
            assert any(r.code == "SRV_PAIRING_BLOCK_WARNING" for r in resp.records)


class _LocalClientApp:
    """ASGI wrapper that exposes a loopback peer to all TestClient versions."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            scope = dict(scope, client=("127.0.0.1", 50000))
        await self.app(scope, receive, send)


def _pair_http(client, caplog, public, name):
    started = client.post("/pair/session/start", json={
        "appPublicKey": public, "deviceName": name, "method": "code"})
    assert started.status_code == 200, started.text
    code = re.findall(r"pairing code: (\d{6})", caplog.text)[-1]
    verified = client.post("/pair/session/verify", json={
        "sessionId": started.json()["sessionId"], "code": code,
        "appPublicKey": public, "deviceName": name})
    assert verified.status_code == 200, verified.text
    return verified.json()


def _http_auth_token(client, private, app_key_id):
    challenge_response = client.post("/auth/challenge", json={"appKeyId": app_key_id})
    assert challenge_response.status_code == 200, challenge_response.text
    challenge = challenge_response.json()["challenge"]
    signature = base64.b64encode(private.sign(
        f"{app_key_id}:{challenge}".encode(), ec.ECDSA(hashes.SHA256()))).decode()
    token_response = client.post("/auth/token", json={
        "appKeyId": app_key_id, "signature": signature})
    assert token_response.status_code == 200, token_response.text
    return token_response.json()["token"]


def test_multi_device_trust_list_http_auth_revoke_and_cli_consistency(
        tmp_path, monkeypatch, caplog):
    clock = [100.0]
    caplog.set_level(logging.INFO, logger="rp_server.transport")
    app = make_app(tmp_path, monkeypatch, clock=clock, ttl=120)
    key_a, public_a = app_keypair()
    key_b, public_b = app_keypair()
    with TestClient(_LocalClientApp(app)) as client:
        first = _pair_http(client, caplog, public_a, "phone-a")
        second = _pair_http(client, caplog, public_b, "phone-b")
        assert first["replaced"] == [] and second["replaced"] == []
        assert app.state.pairing.get_app(first["appKeyId"])["revoked"] is False
        assert app.state.pairing.get_app(second["appKeyId"])["revoked"] is False

        # The trust list and revoke routes are not unauthenticated public APIs.
        assert client.get("/api/pairing/apps").status_code == 401
        assert client.delete(
            f"/api/pairing/apps/{second['appKeyId']}").status_code == 401

        # A previously paired device authenticates directly over HTTP with its
        # app key challenge (no re-pairing) and sees every paired device.
        token_a = _http_auth_token(client, key_a, first["appKeyId"])
        headers_a = {"Authorization": "Bearer " + token_a}
        listed = client.get("/api/pairing/apps", headers=headers_a)
        assert listed.status_code == 200, listed.text
        apps = listed.json()["apps"]
        assert {entry["appKeyId"] for entry in apps} == {
            first["appKeyId"], second["appKeyId"]}
        assert all("publicKey" not in entry for entry in apps)
        # Local operator CLI reads the same records and shape.
        assert client.get("/pair/apps").json() == listed.json()

        token_b = _http_auth_token(client, key_b, second["appKeyId"])
        headers_b = {"Authorization": "Bearer " + token_b}
        assert client.get("/api/about", headers=headers_b).status_code == 200

        # Read-only tokens cannot revoke trust entries.
        device_key = load_or_create(tmp_path / "key")
        read_only, _ = issue_token(device_key, first["appKeyId"], ["read"], 900)
        forbidden = client.delete(
            f"/api/pairing/apps/{second['appKeyId']}",
            headers={"Authorization": "Bearer " + read_only})
        assert forbidden.status_code == 403

        revoked = client.delete(
            f"/api/pairing/apps/{second['appKeyId']}", headers=headers_a)
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["ok"] is True
        assert revoked.json()["app"]["revoked"] is True
        assert revoked.json()["app"]["revokedReason"] == "revoked-by-app"
        assert client.get("/pair/apps").json() == client.get(
            "/api/pairing/apps", headers=headers_a).json()
        listed_after = client.get("/api/pairing/apps", headers=headers_a).json()["apps"]
        states = {entry["appKeyId"]: entry["revoked"] for entry in listed_after}
        assert states == {first["appKeyId"]: False, second["appKeyId"]: True}
        # Local revoke stays compatible and idempotent.
        assert client.post("/pair/revoke", json={
            "appKeyId": second["appKeyId"]}).json()["ok"] is True

        # The revoked key's existing token, new HTTP challenge and WS
        # challenge auth are all rejected; the remaining key stays valid.
        assert client.get("/api/about", headers=headers_b).status_code == 401
        denied_challenge = client.post(
            "/auth/challenge", json={"appKeyId": second["appKeyId"]})
        assert denied_challenge.status_code == 401
        with client.websocket_connect("/ws-json") as ws:
            ws.send_json({"type": "auth_request", "device_id": second["appKeyId"]})
            failed = _ws_recv_json(ws, "auth_result")
            assert failed["ok"] is False
        assert client.get("/api/about", headers=headers_a).status_code == 200
        # Unpaired key can still only reach the handshake, never read state.
        with client.websocket_connect("/ws-json") as ws:
            ws.send_json({"type": "auth_request", "device_id": "not-paired"})
            failed = _ws_recv_json(ws, "auth_result")
            assert failed["ok"] is False
        assert client.get("/api/about", headers={"Authorization": "Bearer bogus"}).status_code == 401
