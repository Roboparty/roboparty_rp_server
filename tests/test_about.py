# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""About-device HTTP views and board collector tests (no board required)."""

import base64
import json
from dataclasses import dataclass
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from fastapi.testclient import TestClient

from rp_server.auth.app_auth import issue_token
from rp_server.auth.device_key import load_or_create
from rp_server.transport.board_about import BoardAbout
from rp_server.transport.ws_server import create_app

TUI_SCRIPT = """\
import json, sys
req = json.loads(sys.stdin.readline())
result = {"identity": {"serial": "SN-1", "serialSource": "device-tree",
                       "machineId": "machine-1", "model": "robopi2",
                       "hostname": "rdk-x5"}}
print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}))
"""


class FakeProc:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


@dataclass
class FakeClock:
    now: float = 100.0

    def __call__(self):
        return self.now


def make_app(tmp_path, monkeypatch, *, firmware="", product=True):
    monkeypatch.delenv("RP_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("RP_DEVICE_KEY", raising=False)
    monkeypatch.delenv("RP_FIRMWARE_VERSION", raising=False)
    exe = tmp_path / "robopi-tui"
    exe.write_text("#!/usr/bin/env python3\n" + TUI_SCRIPT)
    exe.chmod(0o755)
    sn = tmp_path / "robot-sn"
    sn.write_text("SW-SN-1\n", encoding="utf-8")
    product_file = tmp_path / "product.json"
    if product:
        product_file.write_text(json.dumps({
            "schema": 1, "board": "rdkx5", "product": "rpo",
            "profile": "auto", "dof": 0, "sku": "", "extra": "drop",
        }), encoding="utf-8")
    app = create_app({
        "server": {"mock": True},
        "transports": {},
        "tui": {"enabled": True, "executable": str(exe)},
        "log_server": {"firmware_version": firmware},
        "identity": {
            "device_key": str(tmp_path / "key"),
            "apps_path": str(tmp_path / "apps.json"),
            "software_sn": str(sn),
            "product_json": str(product_file),
        },
    })
    app.state.rp.joy.reset = Mock()
    app.state.rp.motors.clear_errors = Mock()
    app.state.rp.policy.stop = AsyncMock()
    app.state.test_key = load_or_create(tmp_path / "key")
    app.state.board_about._package_runner = lambda *args, **kwargs: FakeProc(
        stdout=(
            "roboparty-rp-server\t1.7.5-1\tii \n"
            "robopi-tui\t1.1.9\tii \n"
            "roboparty-compat\t\tun \n"
            "roboparty-base\t1.1.15-1\tii \n"
        )
    )
    return app


def read_token(app):
    key = ed25519.Ed25519PrivateKey.generate()
    pub = base64.b64encode(key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).decode()
    pairing = app.state.pairing
    entry = pairing.register(pairing.generate_code()["code"], pub)
    apps = pairing._load_apps()
    apps[entry["appKeyId"]]["scopes"] = ["read"]
    pairing._save_apps(apps)
    token, _ = issue_token(app.state.test_key, entry["appKeyId"], ["read"], 900)
    return token


def test_public_about_is_limited_and_unauthenticated(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        response = client.get("/public/about")
        assert response.status_code == 200
        body = response.json()
        assert set(body) == {"server", "serverVersion", "protocolVersion", "features", "model"}
        assert body["model"] == "robopi2"
        assert body["server"] == "rp_server"


def test_identity_is_tightened_to_handshake_fields(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        body = client.get("/identity").json()
        assert set(body) == {
            "server", "protocolVersion", "features",
            "spkiSha256", "tlsSpkiSha256", "tlsEnabled",
        }
        assert "serial" not in body
        assert "machineId" not in body
        assert "model" not in body
        assert "devicePublicKey" not in body
        assert "pair-pin-v2" in body["features"]
        assert "pair-code-v1" in body["features"]
        assert "skill-direct-v1" in body["features"]


def test_api_about_requires_read_token_and_returns_full_view(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch, firmware="fw-2.0")
    with TestClient(app) as client:
        assert client.get("/api/about").status_code == 401
        token = read_token(app)
        response = client.get("/api/about", headers={"Authorization": "Bearer " + token})
        assert response.status_code == 200
        body = response.json()
        assert body["identity"]["serial"] == "SN-1"
        assert body["identity"]["softwareSn"] == "SW-SN-1"
        assert body["identity"]["model"] == "robopi2"
        assert body["identity"]["identitySource"] == "tui"
        assert body["keys"]["spkiSha256"]
        assert body["firmwareVersion"] == "fw-2.0"
        assert body["debPackages"] == [
            {"name": "roboparty-base", "version": "1.1.15-1"},
            {"name": "roboparty-rp-server", "version": "1.7.5-1"},
            {"name": "robopi-tui", "version": "1.1.9"},
        ]
        assert body["debPackagesStatus"] == "ok"
        assert body["hardware"]["required"] == ["motors", "imu"]
        assert set(body["hardware"]["status"]) == {"motors", "imu", "bms", "miio", "joy"}
        assert body["product"] == {
            "schema": 1, "board": "rdkx5", "product": "rpo",
            "profile": "auto", "dof": 0, "sku": "",
        }


def test_api_about_missing_optional_sources_stay_empty(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch, product=False)
    app.state.board_about._package_runner = lambda *args, **kwargs: FakeProc(returncode=1)
    with TestClient(app) as client:
        token = read_token(app)
        body = client.get("/api/about", headers={"Authorization": "Bearer " + token}).json()
        assert body["firmwareVersion"] is None
        assert body["debPackages"] == []
        assert body["debPackagesStatus"] == "unavailable"
        assert body["product"] is None


def test_board_about_collector_units(tmp_path, monkeypatch):
    config = {"log_server": {"firmware_version": "cfg-fw"}}
    sn = tmp_path / "sn"
    sn.write_text("sn-\x00-1\n", encoding="utf-8")
    product = tmp_path / "product.json"
    product.write_text(json.dumps({"board": "rdkx5", "secret": "drop"}), encoding="utf-8")
    clock = FakeClock()
    calls = []

    def runner(*args, **kwargs):
        calls.append((args, kwargs))
        return FakeProc(stdout=(
            "roboparty-motors\t2.3.4-1\tii \n"
            "roboparty-go\t\tun \n"
            "roboparty-base\t1.1.15-1\tii \n"
        ))

    about = BoardAbout(config=config, software_sn_path=sn, product_path=product,
                       package_runner=runner, clock=clock)
    assert about.software_sn() == "sn--1"
    assert about.firmware_version() == "cfg-fw"
    assert about.product() == {"board": "rdkx5"}
    packages, status = about.deb_packages()
    assert status == "ok"
    assert packages == [
        {"name": "roboparty-base", "version": "1.1.15-1"},
        {"name": "roboparty-motors", "version": "2.3.4-1"},
    ]
    # Cached within the TTL; runner is not called again.
    about.deb_packages()
    assert len(calls) == 1
    clock.now += 61.0
    about.deb_packages()
    assert len(calls) == 2

    monkeypatch.setenv("RP_FIRMWARE_VERSION", "env-fw")
    assert about.firmware_version() == "env-fw"
    monkeypatch.delenv("RP_FIRMWARE_VERSION")

    broken = BoardAbout(config={}, software_sn_path=tmp_path / "missing",
                        product_path=tmp_path / "missing", package_runner=lambda *a, **k: (_ for _ in ()).throw(OSError("no dpkg")))
    assert broken.software_sn() == ""
    assert broken.firmware_version() is None
    assert broken.product() is None
    assert broken.deb_packages() == ([], "unavailable")
