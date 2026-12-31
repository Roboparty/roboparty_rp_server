# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Wi-Fi HTTP API auth-scope and error-mapping tests with a fake rp-priv."""

import base64
from unittest.mock import AsyncMock, Mock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from fastapi.testclient import TestClient

from rp_server.auth.app_auth import issue_token
from rp_server.auth.device_key import load_or_create
from rp_server.transport.ws_server import create_app
from rp_server.wifi import WifiError


class FakeWifi:
    def __init__(self):
        self.calls = []
        self.ap_result = {
            "restart_scheduled": True,
            "restart_delay_s": 1.0,
            "ap": {
                "enabled": True,
                "channel": 6,
                "addr": "192.168.60.1/24",
                "ssid": "home-roboparty-rp1",
                "is_default_name": False,
                "custom_name": "home",
                "name_suffix": "-roboparty-rp1",
                "custom_name_max": 18,
                "custom_name_pattern": "^[A-Za-z0-9_-]{1,18}$",
                "custom_name_supported": True,
            },
        }
        self.fail = None

    async def status(self):
        self.calls.append(("status", {}))
        if self.fail:
            raise self.fail
        return {
            "available": True,
            "station": {"connected": True, "ssid": "RoboParty_5G", "ip": "10.43.17.45",
                        "gateway": "10.43.16.1", "interface": "wlan0", "state": "connected"},
            "ap": self.ap_result["ap"],
        }

    async def scan(self):
        self.calls.append(("scan", {}))
        if self.fail:
            raise self.fail
        return {"networks": [{"ssid": "Home", "bssid": "aa:bb", "signal": 80,
                              "security": "WPA2", "freq": 2437}]}

    async def connect_station(self, *, ssid, password):
        self.calls.append(("connect", {"ssid": ssid, "password": password}))
        if self.fail:
            raise self.fail
        return {"connected": True, "ssid": ssid, "ip": "10.43.17.45"}

    async def disconnect_station(self):
        self.calls.append(("disconnect", {}))
        return {"connected": False}

    async def configure_ap(self, **params):
        self.calls.append(("ap", dict(params)))
        if self.fail:
            raise self.fail
        return self.ap_result


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.delenv("RP_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("RP_DEVICE_KEY", raising=False)
    app = create_app({"server": {"mock": True}, "transports": {},
                      "tui": {"enabled": False},
                      "identity": {"device_key": str(tmp_path / "key"),
                                   "apps_path": str(tmp_path / "apps.json")}})
    app.state.test_key = load_or_create(tmp_path / "key")
    app.state.rp.joy.reset = Mock()
    app.state.rp.motors.clear_errors = Mock()
    app.state.rp.policy.stop = AsyncMock()
    app.state.wifi = FakeWifi()
    return app


def token(app, scopes=("read", "control")):
    key = ed25519.Ed25519PrivateKey.generate()
    pub = base64.b64encode(key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).decode()
    pairing = app.state.pairing
    entry = pairing.register(pairing.generate_code()["code"], pub)
    apps = pairing._load_apps()
    apps[entry["appKeyId"]]["scopes"] = list(scopes)
    pairing._save_apps(apps)
    value, _ = issue_token(app.state.test_key, entry["appKeyId"], list(scopes), 900)
    return value


def auth(value):
    return {"Authorization": "Bearer " + value}


def test_wifi_routes_require_paired_app_and_scope(app):
    paired = token(app)
    read_only = token(app, ("read",))
    with TestClient(app) as client:
        assert client.get("/api/wifi/status").status_code == 401
        status = client.get("/api/wifi/status", headers=auth(paired))
        assert status.status_code == 200
        assert status.json()["station"]["ssid"] == "RoboParty_5G"
        assert client.get("/api/wifi/status", headers=auth(read_only)).status_code == 200
        assert client.post("/api/wifi/scan", headers=auth(read_only)).status_code == 403
        assert client.post("/api/wifi/scan", headers=auth(paired)).status_code == 200
        assert client.post("/api/wifi/station/connect", headers=auth(read_only),
                           json={"ssid": "Home", "password": "pw"}).status_code == 403
        response = client.post("/api/wifi/station/connect", headers=auth(paired),
                               json={"ssid": "Home", "password": "password123"})
        assert response.status_code == 200
        assert response.json()["ssid"] == "Home"
        assert "password123" not in response.text
        assert client.put("/api/wifi/ap", headers=auth(read_only),
                          json={"custom_name": "home"}).status_code == 403
        assert client.put("/api/wifi/ap", headers=auth(paired),
                          json={"custom_name": "home"}).status_code == 200


def test_wifi_ap_route_forwards_only_provided_fields(app):
    paired = token(app)
    with TestClient(app) as client:
        response = client.put("/api/wifi/ap", headers=auth(paired),
                              json={"custom_name": "home", "password": "password123"})
        assert response.status_code == 200
        assert response.json()["ap"]["ssid"] == "home-roboparty-rp1"
        assert app.state.wifi.calls[-1] == ("ap", {"custom_name": "home", "password": "password123"})
        assert client.put("/api/wifi/ap", headers=auth(paired), json={}).status_code == 400
        assert client.put("/api/wifi/ap", headers=auth(paired),
                          json={"custom_name": 1}).status_code == 400


def test_wifi_route_maps_priv_errors_and_hides_details(app):
    paired = token(app)
    app.state.wifi.fail = WifiError("INVALID_PARAMS", "bad input")
    with TestClient(app) as client:
        response = client.post("/api/wifi/station/connect", headers=auth(paired),
                               json={"ssid": "Home", "password": "password123"})
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "INVALID_PARAMS"
        assert "password123" not in response.text
    app.state.wifi.fail = WifiError("UNAVAILABLE", "rp-priv service is unavailable")
    with TestClient(app) as client:
        assert client.get("/api/wifi/status", headers=auth(paired)).status_code == 503
