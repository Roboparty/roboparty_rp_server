# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Privileged Wi-Fi executor for rp_server.

The process runs as root from ``rp-priv.service`` and listens on a local
Unix-domain socket.  ``rp-server`` (user ``robo``) sends one JSON object per
line and never receives root privileges.  Every operation is allow-listed and
inputs are validated here, even when the HTTP layer already checked them.
"""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import logging
import os
import pwd
import re
import secrets
import shlex
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("rp_server.priv")

DEFAULT_SOCKET = "/run/roboparty/rp-priv.sock"
APP_CONFIG_PATH = Path("/etc/roboparty/robopi-wifi-ap")
DEFAULT_AP_CONFIG_PATH = Path("/etc/default/robopi-wifi-ap")
PRODUCT_CONFIG_PATH = Path("/etc/roboparty/product.json")
RUN_DIR = Path("/run/robopi-wifi-ap")
AP_SERVICE = "robopi-wifi-ap.service"
AP_IFACE = "wlan1"
STATION_IFACE = "wlan0"
AP_BRAND = "roboparty"

DEFAULT_AP_CONFIG = {
    "WIFI_AP_IFACE": AP_IFACE,
    "WIFI_AP_UPLINK": STATION_IFACE,
    "WIFI_AP_NAT": "yes",
    "WIFI_AP_SSID": "auto",
    "WIFI_AP_PASSWORD": "auto",
    "WIFI_AP_ADDR": "192.168.60.1/24",
    "WIFI_AP_CHANNEL": "auto",
    "WIFI_AP_HW_MODE": "auto",
    "WIFI_AP_COUNTRY": "CN",
}

MAX_REQUEST_BYTES = 64 * 1024

try:  # Installed by roboparty-start (roboparty_ap_setting library).
    from roboparty_ap_setting import write_ap_config as _write_ap_config_lib
except ImportError:  # local unit tests / minimal installs
    _write_ap_config_lib = None


class PrivError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[..., Any]


def _default_runner(cmd: list[str], timeout: float = 30.0, input_text: str | None = None) -> Any:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=input_text)


def _coerce_result(value: Any) -> CommandResult:
    return CommandResult(
        returncode=int(getattr(value, "returncode", 0) or 0),
        stdout=str(getattr(value, "stdout", "") or ""),
        stderr=str(getattr(value, "stderr", "") or ""),
    )


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        try:
            parts = shlex.split(value, comments=True)
        except ValueError:
            parts = [value.strip()]
        values[key] = parts[0] if parts else ""
    return values


def _write_env_file(path: Path, values: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(f"{key}={shlex.quote(str(value))}" for key, value in values.items()) + "\n"
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _split_nmcli_line(line: str) -> list[str]:
    """Split nmcli --escape output on unescaped colons."""
    fields: list[str] = []
    current: list[str] = []
    escaped = False
    for char in line:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ":":
            fields.append("".join(current))
            current = []
        else:
            current.append(char)
    if escaped:
        current.append("\\")
    fields.append("".join(current))
    return fields


def _clean_text(value: str, limit: int = 200) -> str:
    text = " ".join(str(value).strip().split())
    return text[:limit]


def _validate_ssid(ssid: Any) -> str:
    if not isinstance(ssid, str):
        raise PrivError("INVALID_PARAMS", "ssid must be a string")
    if not ssid or "\n" in ssid or "\r" in ssid or "\0" in ssid:
        raise PrivError("INVALID_PARAMS", "ssid must be 1-32 bytes without control characters")
    if ssid.startswith("-"):
        raise PrivError("INVALID_PARAMS", "ssid must not start with '-'")
    if len(ssid.encode("utf-8")) > 32:
        raise PrivError("INVALID_PARAMS", "ssid must be 1-32 bytes")
    return ssid


def _validate_country(country: Any) -> str:
    if not isinstance(country, str) or not re.fullmatch(r"[A-Z]{2}", country):
        raise PrivError("INVALID_PARAMS", "country must be a two-letter uppercase code")
    return country


def _validate_addr(addr: Any) -> str:
    if not isinstance(addr, str) or any(c in addr for c in "\r\n\0 \t"):
        raise PrivError("INVALID_PARAMS", "addr must be an IPv4 CIDR like 10.42.0.1/24")
    try:
        iface = ipaddress.IPv4Interface(addr)
    except ValueError as exc:
        raise PrivError("INVALID_PARAMS", "addr must be an IPv4 CIDR like 10.42.0.1/24") from exc
    if iface.network.prefixlen != 24:
        raise PrivError("INVALID_PARAMS", "addr must use a /24 network")
    return str(iface)


def _validate_channel(channel: Any, hw_mode: str) -> str:
    if isinstance(channel, bool) or not isinstance(channel, (str, int)):
        raise PrivError("INVALID_PARAMS", "channel must be a numeric channel")
    text = str(channel).strip()
    if not text.isdigit():
        raise PrivError("INVALID_PARAMS", "channel must be numeric (auto is not allowed)")
    value = int(text)
    if hw_mode == "g" and not 1 <= value <= 14:
        raise PrivError("INVALID_PARAMS", "2.4 GHz channel must be 1-14")
    if hw_mode == "a" and not 36 <= value <= 177:
        raise PrivError("INVALID_PARAMS", "5 GHz channel must be 36-177")
    return str(value)


def _validate_password(password: Any, *, required: bool = True) -> str | None:
    if password is None:
        if required:
            raise PrivError("INVALID_PARAMS", "password is required")
        return None
    if not isinstance(password, str):
        raise PrivError("INVALID_PARAMS", "password must be a string")
    if "\n" in password or "\r" in password or "\0" in password:
        raise PrivError("INVALID_PARAMS", "password must not contain control characters")
    if not 8 <= len(password) <= 63:
        raise PrivError("INVALID_PARAMS", "password must contain 8-63 characters")
    return password


class PrivExecutor:
    """Validated implementation behind every allowed rp-priv operation."""

    def __init__(
        self,
        *,
        config_path: Path = APP_CONFIG_PATH,
        default_config_path: Path = DEFAULT_AP_CONFIG_PATH,
        run_dir: Path = RUN_DIR,
        ap_service: str = AP_SERVICE,
        ap_interface: str = AP_IFACE,
        station_interface: str = STATION_IFACE,
        runner: Runner = _default_runner,
        sleep: Callable[[float], None] = time.sleep,
        restart_delay_s: float = 1.0,
        serial_path: Path = Path("/proc/device-tree/serial-number"),
        product_config_path: Path = PRODUCT_CONFIG_PATH,
    ):
        self.config_path = Path(config_path)
        self.default_config_path = Path(default_config_path)
        self.run_dir = Path(run_dir)
        self.ap_service = ap_service
        self.ap_interface = ap_interface
        self.station_interface = station_interface
        self.runner = runner
        self.sleep = sleep
        self.restart_delay_s = float(restart_delay_s)
        self.serial_path = Path(serial_path)
        self.product_config_path = Path(product_config_path)
        self._lock = threading.RLock()
        self._restart_timer: threading.Timer | None = None
        self._pending_restart = False
        self._pending_old_bytes: bytes | None = None
        self._pending_old_existed = False
        self._last_ap_error: str | None = None

    # ---- command helpers ----
    def _run(
        self,
        cmd: list[str],
        timeout: float = 30.0,
        *,
        input_text: str | None = None,
        secret: str | None = None,
    ) -> CommandResult:
        try:
            if input_text is None:
                result = self.runner(cmd, timeout=timeout)
            else:
                result = self.runner(cmd, timeout=timeout, input_text=input_text)
        except subprocess.TimeoutExpired as exc:
            raise PrivError("TIMEOUT", f"command timed out: {cmd[0]}") from exc
        except OSError as exc:
            raise PrivError("INTERNAL", f"cannot run {cmd[0]}: {exc}") from exc
        coerced = _coerce_result(result)
        if coerced.returncode != 0:
            detail = _clean_text(coerced.stderr or coerced.stdout or f"exit {coerced.returncode}")
            if secret:
                detail = detail.replace(secret, "***")
            raise PrivError("COMMAND_FAILED", detail)
        return coerced

    # ---- AP config ----
    def _effective_raw_config(self) -> dict[str, str]:
        values = dict(DEFAULT_AP_CONFIG)
        values.update(_read_env_file(self.default_config_path))
        values.update(_read_env_file(self.config_path))
        return values

    def _device_serial(self) -> str:
        try:
            serial = self.serial_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            serial = ""
        serial = "".join(c for c in serial.replace("\0", "").replace("\r", "").replace("\n", "")
                         if c.isalnum() or c in "._-")
        return serial or "unknown"

    def _product_model(self) -> str:
        try:
            data = json.loads(self.product_config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        product = data.get("product") if isinstance(data, dict) else ""
        if not isinstance(product, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,16}", product):
            return ""
        return product

    def _naming_rules(self) -> dict[str, Any] | None:
        model = self._product_model()
        if not model:
            return None
        suffix = f"-{AP_BRAND}-{model}"
        default_prefix = f"{AP_BRAND}-{model}-"
        max_len = 32 - len(suffix.encode("utf-8"))
        if max_len < 1:
            return None
        pattern = rf"^[A-Za-z0-9_-]{{1,{max_len}}}$"
        return {
            "model": model,
            "suffix": suffix,
            "default_prefix": default_prefix,
            "custom_name_max": max_len,
            "custom_name_pattern": pattern,
        }

    def _naming_fields(self, ssid: str) -> dict[str, Any]:
        rules = self._naming_rules()
        if rules is None:
            return {
                "ssid": ssid,
                "is_default_name": False,
                "custom_name": None,
                "name_suffix": "",
                "default_name_prefix": "",
                "custom_name_max": 0,
                "custom_name_pattern": "",
                "custom_name_supported": False,
                "model": "",
            }
        suffix = rules["suffix"]
        default_prefix = rules["default_prefix"]
        custom_name: str | None = None
        is_default = False
        if ssid.startswith(default_prefix) and len(ssid) > len(default_prefix):
            is_default = True
        elif ssid.endswith(suffix):
            prefix = ssid[: -len(suffix)]
            matcher = re.compile(rules["custom_name_pattern"])
            if matcher.fullmatch(prefix):
                custom_name = prefix
        return {
            "ssid": ssid,
            "is_default_name": is_default,
            "custom_name": custom_name,
            "name_suffix": suffix,
            "default_name_prefix": default_prefix,
            "custom_name_max": rules["custom_name_max"],
            "custom_name_pattern": rules["custom_name_pattern"],
            "custom_name_supported": True,
            "model": rules["model"],
        }

    def _validate_custom_name(self, name: Any) -> str:
        rules = self._naming_rules()
        if rules is None:
            raise PrivError("INVALID_PARAMS", "robot model metadata is unavailable")
        if not isinstance(name, str) or not re.fullmatch(rules["custom_name_pattern"], name):
            raise PrivError(
                "INVALID_PARAMS",
                f"custom_name must match {rules['custom_name_pattern']}",
            )
        return name

    def _resolve_ssid(self, ssid: str) -> str:
        if not ssid or ssid == "auto":
            rules = self._naming_rules()
            model = rules["model"] if rules else "unknown"
            return f"{AP_BRAND}-{model}-{self._device_serial()}"[:32]
        return ssid

    @staticmethod
    def _resolve_password(password: str, ssid: str) -> str:
        if not password or password == "auto":
            return hashlib.sha1(ssid.encode("utf-8")).hexdigest()[:8]
        return password

    def _current_ap_ssid(self, raw: dict[str, str] | None = None) -> str:
        if raw is None:
            raw = self._effective_raw_config()
        ssid = self._resolve_ssid(raw.get("WIFI_AP_SSID", "auto"))
        running = self._read_running_config()
        # The running hostapd config is the best source when the service was
        # started from an older config (e.g. before the first rename).
        return running.get("ssid") or ssid

    def _current_ap_password(self, raw: dict[str, str] | None = None) -> str:
        if raw is None:
            raw = self._effective_raw_config()
        running = self._read_running_config()
        if running.get("wpa_passphrase"):
            return running["wpa_passphrase"]
        ssid = self._resolve_ssid(raw.get("WIFI_AP_SSID", "auto"))
        return self._resolve_password(raw.get("WIFI_AP_PASSWORD", "auto"), ssid)

    def _read_running_config(self) -> dict[str, str]:
        conf = self.run_dir / "hostapd.conf"
        values: dict[str, str] = {}
        try:
            lines = conf.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return values
        for line in lines:
            if "=" not in line or line.lstrip().startswith("#"):
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
        return values

    def ap_status(self) -> dict[str, Any]:
        raw = self._effective_raw_config()
        ssid = self._current_ap_ssid(raw)
        enabled = False
        try:
            result = self._run(["systemctl", "is-active", self.ap_service], timeout=10)
            enabled = result.stdout.strip() == "active"
        except PrivError:
            enabled = False
        channel: int | None = None
        try:
            info = self._run(["iw", "dev", self.ap_interface, "info"], timeout=10).stdout
            match = re.search(r"channel\s+(\d+)", info)
            if match:
                channel = int(match.group(1))
        except PrivError:
            pass
        return {
            "enabled": enabled,
            "channel": channel,
            "addr": raw.get("WIFI_AP_ADDR", ""),
            "last_error": self._last_ap_error,
            **self._naming_fields(ssid),
        }

    def _restart_pending_locked(self) -> None:
        if not self._pending_restart:
            return
        self._pending_restart = False
        self._restart_timer = None
        old_bytes = self._pending_old_bytes
        old_existed = self._pending_old_existed
        self._pending_old_bytes = None
        self._pending_old_existed = False
        try:
            self._run(["systemctl", "restart", self.ap_service], timeout=35)
            self._last_ap_error = None
        except PrivError as exc:
            logger.error("robopi-wifi-ap restart failed: %s", exc.message)
            self._last_ap_error = exc.message
            try:
                if old_existed and old_bytes is not None:
                    self.config_path.write_bytes(old_bytes)
                    os.chmod(self.config_path, 0o600)
                elif not old_existed:
                    self.config_path.unlink(missing_ok=True)
                self._run(["systemctl", "restart", self.ap_service], timeout=35)
            except Exception as rollback_exc:
                logger.error("robopi-wifi-ap rollback failed: %s", rollback_exc)
                self._last_ap_error = f"{exc.message}; rollback failed: {rollback_exc}"

    def flush_pending(self) -> None:
        with self._lock:
            timer = self._restart_timer
            if timer is not None:
                timer.cancel()
            self._restart_pending_locked()

    def _schedule_restart(self, old_bytes: bytes | None, old_existed: bool) -> None:
        self._pending_restart = True
        self._pending_old_bytes = old_bytes
        self._pending_old_existed = old_existed
        self._last_ap_error = None
        if self._restart_timer is not None:
            self._restart_timer.cancel()

        def _restart() -> None:
            with self._lock:
                self._restart_pending_locked()

        timer = threading.Timer(self.restart_delay_s, _restart)
        timer.daemon = True
        self._restart_timer = timer
        timer.start()

    def configure_ap(
        self,
        *,
        custom_name: str | None = None,
        password: str | None = None,
        channel: str | None = None,
        hw_mode: str | None = None,
        country: str | None = None,
        addr: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._pending_restart:
                raise PrivError("BUSY", "AP configuration restart is pending; retry shortly")
            raw = self._effective_raw_config()
            old_ssid = self._current_ap_ssid(raw)
            old_password = self._current_ap_password(raw)
            if custom_name is not None:
                prefix = self._validate_custom_name(custom_name)
                rules = self._naming_rules()
                ssid = f"{prefix}{rules['suffix']}"
            else:
                ssid = old_ssid
            if len(ssid.encode("utf-8")) > 32:
                raise PrivError("INVALID_PARAMS", "ssid must be 1-32 bytes")
            if password is not None:
                final_password = _validate_password(password)
            else:
                final_password = old_password
            if final_password is None:
                raise PrivError("INVALID_PARAMS", "password is required")
            if "\n" in final_password or "\r" in final_password or "\0" in final_password:
                raise PrivError("INVALID_PARAMS", "password must not contain control characters")
            if not 8 <= len(final_password) <= 63:
                raise PrivError("INVALID_PARAMS", "password must contain 8-63 characters")
            existing_channel = raw.get("WIFI_AP_CHANNEL", "auto")
            existing_hw_mode = raw.get("WIFI_AP_HW_MODE", "auto")
            final_hw_mode = str(hw_mode) if hw_mode is not None else (
                existing_hw_mode if existing_hw_mode in ("a", "g") else "g"
            )
            if final_hw_mode not in ("a", "g"):
                raise PrivError("INVALID_PARAMS", "hw_mode must be a or g")
            if channel is not None:
                final_channel = _validate_channel(channel, final_hw_mode)
            elif existing_channel not in ("", "auto"):
                final_channel = _validate_channel(existing_channel, final_hw_mode)
            else:
                final_channel = "6"
            final_country = _validate_country(
                country if country is not None else raw.get("WIFI_AP_COUNTRY", "CN")
            )
            final_addr = _validate_addr(addr if addr is not None else raw.get("WIFI_AP_ADDR", "192.168.60.1/24"))
            values = {
                "WIFI_AP_IFACE": self.ap_interface,
                "WIFI_AP_UPLINK": self.station_interface,
                "WIFI_AP_NAT": "yes",
                "WIFI_AP_SSID": ssid,
                "WIFI_AP_PASSWORD": final_password,
                "WIFI_AP_ADDR": final_addr,
                "WIFI_AP_CHANNEL": final_channel,
                "WIFI_AP_HW_MODE": final_hw_mode,
                "WIFI_AP_COUNTRY": final_country,
            }
            old_existed = self.config_path.exists()
            old_bytes = self.config_path.read_bytes() if old_existed else None
            if _write_ap_config_lib is not None and self.config_path == APP_CONFIG_PATH:
                try:
                    _write_ap_config_lib(
                        ssid=ssid,
                        password=final_password,
                        addr=final_addr,
                        channel=final_channel,
                        hw_mode=final_hw_mode,
                        country=final_country,
                    )
                except ValueError as exc:
                    raise PrivError("INVALID_PARAMS", str(exc)) from exc
            else:
                _write_env_file(self.config_path, values)
            self._schedule_restart(old_bytes, old_existed)
            return {
                "restart_scheduled": True,
                "restart_delay_s": self.restart_delay_s,
                "ap": {
                    "enabled": True,
                    "channel": int(final_channel),
                    "addr": final_addr,
                    "last_error": None,
                    **self._naming_fields(ssid),
                },
            }

    def restart_ap(self) -> dict[str, Any]:
        with self._lock:
            if self._pending_restart:
                self.flush_pending()
            self._run(["systemctl", "restart", self.ap_service], timeout=35)
            self._last_ap_error = None
            return self.ap_status()

    # ---- station ----
    def station_status(self) -> dict[str, Any]:
        connected = False
        ssid = ""
        ip = ""
        gateway = ""
        try:
            out = self._run(
                ["nmcli", "-t", "-f", "GENERAL.STATE,GENERAL.CONNECTION,IP4.ADDRESS,IP4.GATEWAY",
                 "device", "show", self.station_interface],
                timeout=10,
            ).stdout
        except PrivError:
            out = ""
        for line in out.splitlines():
            key, sep, value = line.partition(":")
            if not sep:
                continue
            if key == "GENERAL.STATE":
                match = re.search(r"\(\s*([^)]+?)\s*\)", value)
                state_name = (match.group(1) if match else value).strip().lower()
                connected = state_name == "connected" or state_name.startswith("connected ")
            elif key == "GENERAL.CONNECTION":
                if not ssid and value and value != "--":
                    ssid = value
            elif key.startswith("IP4.ADDRESS") and value:
                ip = value.split("/", 1)[0]
            elif key.startswith("IP4.GATEWAY") and value:
                gateway = value
        if connected:
            try:
                info = self._run(["iw", "dev", self.station_interface, "info"], timeout=10).stdout
                match = re.search(r"^\s*ssid\s+(.+)$", info, re.MULTILINE)
                if match:
                    ssid = _clean_text(match.group(1), 64)
            except PrivError:
                pass
        else:
            ssid = ""
        return {
            "interface": self.station_interface,
            "connected": connected,
            "state": "connected" if connected else "disconnected",
            "ssid": ssid if connected else "",
            "ip": ip if connected else "",
            "gateway": gateway if connected else "",
        }

    def scan_station(self) -> dict[str, Any]:
        try:
            out = self._run(
                ["nmcli", "-t", "-f", "SSID,BSSID,SIGNAL,SECURITY,FREQ",
                 "device", "wifi", "list", "ifname", self.station_interface,
                 "--rescan", "yes"],
                timeout=25,
            ).stdout
        except PrivError as exc:
            raise PrivError("SCAN_FAILED", exc.message) from exc
        best: dict[str, dict[str, Any]] = {}
        for line in out.splitlines():
            fields = _split_nmcli_line(line)
            if len(fields) < 5:
                continue
            ssid, bssid, signal_raw, security, freq_raw = fields[:5]
            if not ssid:
                continue
            try:
                signal = int(signal_raw)
            except ValueError:
                signal = 0
            try:
                freq = int(str(freq_raw).split()[0])
            except (ValueError, IndexError):
                freq = 0
            entry = {
                "ssid": ssid,
                "bssid": bssid,
                "signal": signal,
                "security": security,
                "freq": freq,
            }
            previous = best.get(ssid)
            if previous is None or signal > previous["signal"]:
                best[ssid] = entry
        networks = sorted(best.values(), key=lambda item: (-item["signal"], item["ssid"]))
        return {"networks": networks}

    def _wifi_connections(self) -> list[dict[str, str]]:
        out = self._run(
            ["nmcli", "-t", "-f", "UUID,TYPE,NAME", "connection", "show"], timeout=10
        ).stdout
        result: list[dict[str, str]] = []
        for line in out.splitlines():
            fields = _split_nmcli_line(line)
            if len(fields) < 3:
                continue
            uuid, conn_type, name = fields[:3]
            if conn_type != "802-11-wireless":
                continue
            try:
                ssid = self._run(
                    ["nmcli", "-t", "-g", "802-11-wireless.ssid", "connection", "show", "uuid", uuid],
                    timeout=10,
                ).stdout.strip()
            except PrivError:
                ssid = ""
            try:
                iface = self._run(
                    ["nmcli", "-t", "-g", "connection.interface-name", "connection", "show", "uuid", uuid],
                    timeout=10,
                ).stdout.strip()
            except PrivError:
                iface = ""
            result.append({"uuid": uuid, "name": name, "ssid": ssid, "interface": iface})
        return result

    def _set_station_psk(self, uuid: str, password: str) -> None:
        script = (
            "set 802-11-wireless-security.key-mgmt wpa-psk\n"
            f"set 802-11-wireless-security.psk {password}\n"
            "save\n"
            "quit\n"
        )
        try:
            self._run(
                ["nmcli", "connection", "edit", "uuid", uuid],
                timeout=15,
                input_text=script,
                secret=password,
            )
        except PrivError as exc:
            raise PrivError("COMMAND_FAILED", "failed to store Wi-Fi password") from exc

    def connect_station(self, *, ssid: Any, password: Any = None) -> dict[str, Any]:
        ssid = _validate_ssid(ssid)
        password = _validate_password(password, required=False)
        with self._lock:
            try:
                self._run(
                    ["nmcli", "device", "wifi", "rescan", "ifname", self.station_interface],
                    timeout=8,
                )
            except PrivError:
                pass  # cached scan results can still allow the connect
            connections = self._wifi_connections()
            target = next(
                (c for c in connections if c["ssid"] == ssid and c["interface"] == self.station_interface),
                None,
            )
            if target is not None:
                target_uuid = target["uuid"]
                if password is not None:
                    self._set_station_psk(target_uuid, password)
            else:
                profile_name = f"rp-station-{secrets.token_hex(3)}"
                self._run([
                    "nmcli", "connection", "add", "type", "wifi",
                    "ifname", self.station_interface,
                    "con-name", profile_name, "ssid", ssid,
                ], timeout=10)
                target_uuid = self._run(
                    ["nmcli", "-t", "-g", "connection.uuid", "connection", "show", profile_name],
                    timeout=8,
                ).stdout.strip()
                if not target_uuid:
                    raise PrivError("CONNECT_FAILED", "could not determine new station profile UUID")
                if password is not None:
                    self._set_station_psk(target_uuid, password)
            self._run([
                "nmcli", "connection", "modify", "uuid", target_uuid,
                "connection.autoconnect", "yes",
            ], timeout=8)
            # Only one station profile should auto-connect on wlan0.
            for conn in connections:
                if conn["uuid"] == target_uuid:
                    continue
                if conn["interface"] == self.station_interface:
                    try:
                        self._run([
                            "nmcli", "connection", "modify", "uuid", conn["uuid"],
                            "connection.autoconnect", "no",
                        ], timeout=8)
                    except PrivError:
                        pass
            self._run([
                "nmcli", "connection", "up", "uuid", target_uuid,
                "ifname", self.station_interface,
            ], timeout=25)
            deadline = time.monotonic() + 12.0
            status = self.station_status()
            while not (status["connected"] and status["ip"]) and time.monotonic() < deadline:
                self.sleep(0.25)
                status = self.station_status()
            if not status["connected"]:
                raise PrivError("CONNECT_FAILED", "station did not connect")
            if not status["ip"]:
                raise PrivError("DHCP_TIMEOUT", "station connected without IPv4 address")
            return status

    def disconnect_station(self) -> dict[str, Any]:
        with self._lock:
            before = self.station_status()
            if not before["connected"]:
                return before
            self._run(["nmcli", "device", "disconnect", self.station_interface], timeout=15)
            status = self.station_status()
            deadline = time.monotonic() + 3.0
            while status["connected"] and time.monotonic() < deadline:
                self.sleep(0.2)
                status = self.station_status()
            if status["connected"]:
                raise PrivError("DISCONNECT_FAILED", "station is still connected")
            return status

    # ---- dispatch ----
    def dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        op = request.get("op")
        try:
            if op == "wifi_ap_status":
                return {"ok": True, "result": self.ap_status()}
            if op == "wifi_ap_configure":
                result = self.configure_ap(
                    custom_name=request.get("custom_name"),
                    password=request.get("password"),
                    channel=request.get("channel"),
                    hw_mode=request.get("hw_mode"),
                    country=request.get("country"),
                    addr=request.get("addr"),
                )
                return {"ok": True, "result": result}
            if op == "wifi_ap_restart":
                return {"ok": True, "result": self.restart_ap()}
            if op == "wifi_station_status":
                return {"ok": True, "result": self.station_status()}
            if op == "wifi_station_scan":
                return {"ok": True, "result": self.scan_station()}
            if op == "wifi_station_connect":
                result = self.connect_station(ssid=request.get("ssid"), password=request.get("password"))
                return {"ok": True, "result": result}
            if op == "wifi_station_disconnect":
                return {"ok": True, "result": self.disconnect_station()}
            raise PrivError("UNKNOWN_OP", f"unsupported operation: {op!r}")
        except PrivError as exc:
            return {"ok": False, "error": {"code": exc.code, "message": exc.message}}
        except Exception as exc:  # keep the service alive and avoid leaking secrets
            logger.exception("unexpected error in rp-priv operation %s", op)
            return {"ok": False, "error": {"code": "INTERNAL", "message": _clean_text(str(exc))}}


class PrivServer:
    """Small threaded Unix-socket JSON-line server."""

    def __init__(
        self,
        *,
        socket_path: str | Path = DEFAULT_SOCKET,
        executor: PrivExecutor | None = None,
        allowed_uid: int | None = None,
    ):
        self.socket_path = Path(socket_path)
        self.executor = executor or PrivExecutor()
        self.allowed_uid = _default_allowed_uid() if allowed_uid is None else allowed_uid
        self._server: Any = None

    def _peer_uid(self, sock: socket.socket) -> int:
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", creds)
        return uid

    def serve_forever(self) -> None:
        import socketserver

        parent = self.socket_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(parent, 0o750)
            group = pwd.getpwnam("robo").pw_gid
            os.chown(parent, 0, group)
        except (OSError, KeyError):
            pass
        self.socket_path.unlink(missing_ok=True)

        executor = self.executor
        allowed_uid = self.allowed_uid
        server_path = str(self.socket_path)
        peer_uid = self._peer_uid

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    uid = peer_uid(self.connection)
                except OSError:
                    return
                if uid != allowed_uid:
                    self._reply({"ok": False, "error": {"code": "FORBIDDEN", "message": "peer not allowed"}})
                    return
                line = self.rfile.readline(MAX_REQUEST_BYTES + 1)
                if not line or len(line) > MAX_REQUEST_BYTES:
                    self._reply({"ok": False, "error": {"code": "BAD_REQUEST", "message": "request too large"}})
                    return
                try:
                    request = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._reply({"ok": False, "error": {"code": "BAD_REQUEST", "message": "invalid json"}})
                    return
                if not isinstance(request, dict):
                    self._reply({"ok": False, "error": {"code": "BAD_REQUEST", "message": "request must be an object"}})
                    return
                # Never log the request itself: it can contain a Wi-Fi password.
                logger.info("rp-priv op=%s", request.get("op"))
                self._reply(executor.dispatch(request))

            def _reply(self, payload: dict[str, Any]):
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"
                try:
                    self.wfile.write(data)
                    self.wfile.flush()
                except OSError:
                    pass

        class BoundServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        old_umask = os.umask(0o177)
        try:
            self._server = BoundServer(server_path, Handler)
        finally:
            os.umask(old_umask)
        try:
            os.chmod(self.socket_path, 0o660)
            group = pwd.getpwnam("robo").pw_gid
            os.chown(self.socket_path, 0, group)
        except (OSError, KeyError):
            pass
        try:
            self._server.serve_forever()
        finally:
            self._server.server_close()
            self.socket_path.unlink(missing_ok=True)

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()


def _default_allowed_uid() -> int:
    try:
        return pwd.getpwnam("robo").pw_uid
    except KeyError:
        return -1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Privileged Wi-Fi executor for rp_server")
    parser.add_argument("--socket", default=os.environ.get("RP_PRIV_SOCKET", DEFAULT_SOCKET))
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    server = PrivServer(socket_path=args.socket)

    def _stop(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _stop)
    try:
        logger.info("rp-priv listening on %s", args.socket)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        # Finish a scheduled AP restart/rollback before systemd stops us.
        server.executor.flush_pending()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
