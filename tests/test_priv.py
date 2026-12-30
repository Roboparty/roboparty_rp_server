# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""rp-priv executor unit tests (no board or root required)."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from rp_server.priv import (
    PrivError,
    PrivExecutor,
    PrivServer,
    _read_env_file,
    _split_nmcli_line,
)


def result(stdout="", stderr="", code=0):
    return SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)


class FakeRunner:
    def __init__(self, handler=None):
        self.calls = []
        self.inputs = []
        self.handler = handler or (lambda cmd: result())

    def __call__(self, cmd, timeout=30.0, input_text=None):
        self.calls.append(list(cmd))
        self.inputs.append(input_text)
        return self.handler(cmd)


def make_executor(tmp_path, runner, **kwargs):
    default = tmp_path / "defaults"
    default.write_text(
        "WIFI_AP_IFACE=wlan1\n"
        "WIFI_AP_UPLINK=wlan0\n"
        "WIFI_AP_NAT=yes\n"
        "WIFI_AP_SSID=auto\n"
        "WIFI_AP_PASSWORD=auto\n"
        "WIFI_AP_ADDR=192.168.60.1/24\n"
        "WIFI_AP_CHANNEL=auto\n"
        "WIFI_AP_HW_MODE=auto\n"
        "WIFI_AP_COUNTRY=CN\n",
        encoding="utf-8",
    )
    serial = tmp_path / "serial"
    serial.write_text("60b7849a90ee2583\n", encoding="utf-8")
    product = tmp_path / "product.json"
    product.write_text('{"schema": 1, "product": "rp1"}', encoding="utf-8")
    kwargs.setdefault("restart_delay_s", 5.0)
    return PrivExecutor(
        config_path=tmp_path / "robopi-wifi-ap",
        default_config_path=default,
        run_dir=tmp_path / "run",
        runner=runner,
        serial_path=serial,
        product_config_path=product,
        **kwargs,
    )


def test_ap_status_default_and_custom_naming(tmp_path):
    runner = FakeRunner(lambda cmd: result(stdout="inactive\n") if cmd[:2] == ["systemctl", "is-active"] else result())
    executor = make_executor(tmp_path, runner)
    status = executor.ap_status()
    assert status["ssid"] == "roboparty-rp1-60b7849a90ee2583"
    assert status["is_default_name"] is True
    assert status["custom_name"] is None
    assert status["name_suffix"] == "-roboparty-rp1"
    assert status["custom_name_max"] == 18
    assert status["custom_name_supported"] is True


def test_configure_ap_builds_custom_name_and_fixed_channel(tmp_path):
    runner = FakeRunner()
    executor = make_executor(tmp_path, runner)
    result_payload = executor.configure_ap(custom_name="home_1", password="password123")
    assert result_payload["restart_scheduled"] is True
    ap = result_payload["ap"]
    assert ap["ssid"] == "home_1-roboparty-rp1"
    assert ap["custom_name"] == "home_1"
    assert ap["is_default_name"] is False
    values = _read_env_file(Path(tmp_path / "robopi-wifi-ap"))
    assert values["WIFI_AP_SSID"] == "home_1-roboparty-rp1"
    assert values["WIFI_AP_PASSWORD"] == "password123"
    assert values["WIFI_AP_CHANNEL"] == "6"
    assert values["WIFI_AP_HW_MODE"] == "g"
    assert values["WIFI_AP_ADDR"] == "192.168.60.1/24"
    assert os.stat(tmp_path / "robopi-wifi-ap").st_mode & 0o777 == 0o600
    # Finish the scheduled restart immediately for the test.
    executor.flush_pending()


def test_configure_ap_password_only_preserves_ssid_and_name_only_preserves_password(tmp_path):
    runner = FakeRunner()
    executor = make_executor(tmp_path, runner)
    executor.configure_ap(custom_name="home", password="oldpassword")
    executor.flush_pending()
    executor.configure_ap(password="newpassword")
    executor.flush_pending()
    values = _read_env_file(Path(tmp_path / "robopi-wifi-ap"))
    assert values["WIFI_AP_SSID"] == "home-roboparty-rp1"
    assert values["WIFI_AP_PASSWORD"] == "newpassword"
    executor.configure_ap(custom_name="office")
    executor.flush_pending()
    values = _read_env_file(Path(tmp_path / "robopi-wifi-ap"))
    assert values["WIFI_AP_SSID"] == "office-roboparty-rp1"
    assert values["WIFI_AP_PASSWORD"] == "newpassword"


def test_configure_ap_auto_password_is_materialized_when_only_name_changes(tmp_path):
    runner = FakeRunner(lambda cmd: result(stdout="inactive\n") if cmd[:2] == ["systemctl", "is-active"] else result())
    executor = make_executor(tmp_path, runner)
    executor.configure_ap(custom_name="home")
    executor.flush_pending()
    values = _read_env_file(Path(tmp_path / "robopi-wifi-ap"))
    # The default auto password belonged to the old default SSID and must be
    # preserved rather than recomputed from the new custom SSID.
    import hashlib
    expected = hashlib.sha1(b"roboparty-rp1-60b7849a90ee2583").hexdigest()[:8]
    assert values["WIFI_AP_PASSWORD"] == expected


def test_configure_ap_validation(tmp_path):
    executor = make_executor(tmp_path, FakeRunner())
    with pytest.raises(PrivError) as exc:
        executor.configure_ap(custom_name="bad name", password="password123")
    assert exc.value.code == "INVALID_PARAMS"
    with pytest.raises(PrivError):
        executor.configure_ap(custom_name="a" * 19, password="password123")
    with pytest.raises(PrivError):
        executor.configure_ap(custom_name="home", password="short")
    with pytest.raises(PrivError):
        executor.configure_ap(custom_name="home", password="pass\nword")


def test_scan_parsing_and_dedup(tmp_path):
    def handler(cmd):
        if cmd[:3] == ["nmcli", "-t", "-f"] and "wifi" in cmd:
            return result(
                stdout=(
                    "Home:AA\\:BB\\:CC\\:DD\\:EE\\:FF:40:WPA2:2437\n"
                    "Home:11\\:22\\:33\\:44\\:55\\:66:70:WPA2:5180\n"
                    "Guest:22\\:33\\:44\\:55\\:66\\:77:60:WPA2/WPA3:5180\n"
                    ":00\\:00\\:00\\:00\\:00\\:00:10:WPA2:2412\n"
                )
            )
        return result()

    executor = make_executor(tmp_path, FakeRunner(handler))
    payload = executor.scan_station()
    assert [n["ssid"] for n in payload["networks"]] == ["Home", "Guest"]
    assert payload["networks"][0]["signal"] == 70
    assert payload["networks"][0]["bssid"] == "11:22:33:44:55:66"
    assert payload["networks"][0]["freq"] == 5180


def test_split_nmcli_line_handles_escapes():
    assert _split_nmcli_line("A\\:B:CC\\:DD:80:WPA2:2437") == ["A:B", "CC:DD", "80", "WPA2", "2437"]


def test_station_connect_updates_existing_profile_and_disables_other_autoconnect(tmp_path):
    state = {"connected": False}

    def handler(cmd):
        if "device" in cmd and "show" in cmd and any("GENERAL.STATE" in part for part in cmd):
            if state["connected"]:
                return result(stdout=(
                    "GENERAL.STATE:100 (connected)\n"
                    "GENERAL.CONNECTION:RoboParty_5G\n"
                    "IP4.ADDRESS[1]:10.43.17.45/21\n"
                    "IP4.GATEWAY:10.43.16.1\n"
                ))
            return result(stdout="GENERAL.STATE:30 (disconnected)\n")
        if cmd[:3] == ["iw", "dev", "wlan0"]:
            return result(stdout="interface wlan0\n\tssid RoboParty_5G\n")
        if cmd[:3] == ["nmcli", "-t", "-f"] and "connection" in cmd:
            return result(stdout=(
                "u1:802-11-wireless:RoboParty_5G\n"
                "u2:802-11-wireless:OldNet\n"
            ))
        if cmd[:4] == ["nmcli", "-t", "-g", "802-11-wireless.ssid"]:
            uuid = cmd[-1]
            return result(stdout="RoboParty_5G\n" if uuid == "u1" else "OldNet\n")
        if cmd[:4] == ["nmcli", "-t", "-g", "connection.interface-name"]:
            return result(stdout="wlan0\n")
        if cmd[:3] == ["nmcli", "device", "wifi"] and "rescan" in cmd:
            return result()
        if cmd[:3] == ["nmcli", "connection", "modify"] and "connection.autoconnect" in cmd:
            return result()
        if cmd[:4] == ["nmcli", "connection", "edit", "uuid"]:
            return result()
        if cmd[:3] == ["nmcli", "connection", "up"]:
            state["connected"] = True
            return result()
        return result()

    executor = make_executor(tmp_path, FakeRunner(handler), sleep=lambda _: None)
    status = executor.connect_station(ssid="RoboParty_5G", password="password123")
    assert status["connected"] is True
    assert status["ip"] == "10.43.17.45"
    calls = [" ".join(call) for call in executor.runner.calls]
    assert any("connection edit uuid u1" in c for c in calls)
    assert any("set 802-11-wireless-security.psk password123" in (inp or "") for inp in executor.runner.inputs)
    assert not any("password123" in c for c in calls)
    assert any("connection modify uuid u1 connection.autoconnect yes" in c for c in calls)
    assert any("connection modify uuid u2 connection.autoconnect no" in c for c in calls)
    assert any("connection up uuid u1 ifname wlan0" in c for c in calls)


def test_scheduler_rolls_back_config_when_restart_fails(tmp_path):
    calls = {"restart": 0}

    def handler(cmd):
        if cmd[:2] == ["systemctl", "restart"]:
            calls["restart"] += 1
            if calls["restart"] == 1:
                return result(stderr="restart failed", code=1)
        return result(stdout="active\n" if cmd[:2] == ["systemctl", "is-active"] else "")

    executor = make_executor(tmp_path, FakeRunner(handler), restart_delay_s=0.01)
    old = tmp_path / "robopi-wifi-ap"
    old.write_text("WIFI_AP_SSID=old\n", encoding="utf-8")
    executor.configure_ap(custom_name="home", password="password123")
    for _ in range(100):
        if calls["restart"] >= 2:
            break
        import time
        time.sleep(0.01)
    assert calls["restart"] == 2
    assert old.read_text(encoding="utf-8") == "WIFI_AP_SSID=old\n"


def test_dispatch_errors_are_structured(tmp_path):
    executor = make_executor(tmp_path, FakeRunner())
    response = executor.dispatch({"op": "nope"})
    assert response["ok"] is False
    assert response["error"]["code"] == "UNKNOWN_OP"
    response = executor.dispatch({"op": "wifi_ap_configure", "custom_name": "bad name", "password": "password123"})
    assert response["error"]["code"] == "INVALID_PARAMS"


def test_configure_ap_rejects_bad_channel_addr_country_and_dash_ssid(tmp_path):
    executor = make_executor(tmp_path, FakeRunner())
    with pytest.raises(PrivError):
        executor.configure_ap(custom_name="home", password="password123", channel="auto")
    with pytest.raises(PrivError):
        executor.configure_ap(custom_name="home", password="password123", channel="99")
    with pytest.raises(PrivError):
        executor.configure_ap(custom_name="home", password="password123", addr="10.0.0.1/24\nbad")
    with pytest.raises(PrivError):
        executor.configure_ap(custom_name="home", password="password123", addr="10.0.0.1/16")
    with pytest.raises(PrivError):
        executor.configure_ap(custom_name="home", password="password123", country="cn")
    with pytest.raises(PrivError):
        executor.connect_station(ssid="--help", password="password123")


def test_configure_ap_rejects_concurrent_save_while_restart_pending(tmp_path):
    executor = make_executor(tmp_path, FakeRunner())
    executor.configure_ap(custom_name="home", password="password123")
    with pytest.raises(PrivError) as exc:
        executor.configure_ap(password="password456")
    assert exc.value.code == "BUSY"
    executor.flush_pending()


def test_new_profile_connect_uses_stdin_and_binds_autoconnect(tmp_path):
    state = {"connected": False, "name": ""}

    def handler(cmd):
        if "device" in cmd and "show" in cmd and any("GENERAL.STATE" in part for part in cmd):
            if state["connected"]:
                return result(stdout=(
                    "GENERAL.STATE:100 (connected)\n"
                    "GENERAL.CONNECTION:NewNet\n"
                    "IP4.ADDRESS[1]:10.43.18.9/21\n"
                    "IP4.GATEWAY:10.43.16.1\n"
                ))
            return result(stdout="GENERAL.STATE:30 (disconnected)\n")
        if cmd[:3] == ["iw", "dev", "wlan0"]:
            return result(stdout="interface wlan0\n\tssid NewNet\n")
        if cmd[:3] == ["nmcli", "-t", "-f"] and "connection" in cmd:
            return result(stdout=(
                "old1:802-11-wireless:OldBound\n"
                "free1:802-11-wireless:FreeProfile\n"
            ))
        if cmd[:4] == ["nmcli", "-t", "-g", "802-11-wireless.ssid"]:
            return result(stdout="OldBound\n" if cmd[-1] == "old1" else "FreeProfile\n")
        if cmd[:4] == ["nmcli", "-t", "-g", "connection.interface-name"]:
            return result(stdout="wlan0\n" if cmd[-1] == "old1" else "")
        if cmd[:3] == ["nmcli", "connection", "add"]:
            state["name"] = cmd[cmd.index("con-name") + 1]
            return result()
        if cmd[:4] == ["nmcli", "-t", "-g", "connection.uuid"]:
            return result(stdout="new-uuid\n")
        if cmd[:4] == ["nmcli", "connection", "edit", "uuid"]:
            return result()
        if cmd[:3] == ["nmcli", "connection", "modify"] and "connection.autoconnect" in cmd:
            return result()
        if cmd[:3] == ["nmcli", "connection", "up"]:
            state["connected"] = True
            return result()
        if cmd[:3] == ["nmcli", "device", "wifi"] and "rescan" in cmd:
            return result()
        return result()

    runner = FakeRunner(handler)
    executor = make_executor(tmp_path, runner, sleep=lambda _: None)
    status = executor.connect_station(ssid="NewNet", password="password123")
    assert status["connected"] is True
    assert status["ssid"] == "NewNet"
    calls = [" ".join(call) for call in runner.calls]
    assert any("connection add type wifi ifname wlan0 con-name" in c for c in calls)
    assert any("connection edit uuid new-uuid" in c for c in calls)
    assert any("set 802-11-wireless-security.psk password123" in (i or "") for i in runner.inputs)
    assert not any("password123" in c for c in calls)
    assert any("connection modify uuid new-uuid connection.autoconnect yes" in c for c in calls)
    assert any("connection modify uuid old1 connection.autoconnect no" in c for c in calls)
    assert not any("connection modify uuid free1" in c for c in calls)


def test_disconnect_failure_is_propagated(tmp_path):
    state = {"connected": True}

    def handler(cmd):
        if "device" in cmd and "show" in cmd and any("GENERAL.STATE" in part for part in cmd):
            if state["connected"]:
                return result(stdout=(
                    "GENERAL.STATE:100 (connected)\n"
                    "GENERAL.CONNECTION:Net\n"
                    "IP4.ADDRESS[1]:10.0.0.2/24\n"
                ))
            return result(stdout="GENERAL.STATE:30 (disconnected)\n")
        if cmd[:3] == ["iw", "dev", "wlan0"]:
            return result(stdout="interface wlan0\n\tssid Net\n")
        if cmd[:3] == ["nmcli", "device", "disconnect"]:
            return result(stderr="boom", code=1)
        return result()

    executor = make_executor(tmp_path, FakeRunner(handler), sleep=lambda _: None)
    with pytest.raises(PrivError) as exc:
        executor.disconnect_station()
    assert exc.value.code == "COMMAND_FAILED"


def test_ap_status_requires_model_metadata_for_naming(tmp_path):
    product = tmp_path / "product.json"
    product.write_text("{}", encoding="utf-8")
    runner = FakeRunner(lambda cmd: result(stdout="inactive\n") if cmd[:2] == ["systemctl", "is-active"] else result())
    default = tmp_path / "defaults"
    default.write_text("", encoding="utf-8")
    serial = tmp_path / "serial"
    serial.write_text("1234", encoding="utf-8")
    executor = PrivExecutor(
        config_path=tmp_path / "robopi-wifi-ap",
        default_config_path=default,
        run_dir=tmp_path / "run",
        runner=runner,
        serial_path=serial,
        product_config_path=product,
    )
    status = executor.ap_status()
    assert status["custom_name_supported"] is False
    with pytest.raises(PrivError):
        executor.configure_ap(custom_name="home", password="password123")


def test_priv_server_rejects_bad_json_and_serves_status(tmp_path):
    import json
    import socket
    import threading
    import time

    exec_ = make_executor(tmp_path, FakeRunner(lambda cmd: result(stdout="inactive\n") if cmd[:2] == ["systemctl", "is-active"] else result()))
    sock_path = tmp_path / "priv.sock"
    server = PrivServer(socket_path=sock_path, executor=exec_, allowed_uid=os.getuid())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for _ in range(50):
        if sock_path.exists():
            break
        time.sleep(0.02)
    client = socket.socket(socket.AF_UNIX)
    client.connect(str(sock_path))
    client.sendall(b"not-json\n")
    response = json.loads(client.recv(65536).decode())
    assert response["ok"] is False
    assert response["error"]["code"] == "BAD_REQUEST"
    client.close()
    client = socket.socket(socket.AF_UNIX)
    client.connect(str(sock_path))
    client.sendall(b'{"op":"wifi_ap_status"}\n')
    response = json.loads(client.recv(65536).decode())
    assert response["ok"] is True
    client.close()
    server.stop()
    thread.join(timeout=5)
