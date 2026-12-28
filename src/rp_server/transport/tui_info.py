# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 mustaf-osman (https://github.com/mustaf-osman)
# Copyright (C) 2026 wentywenty (https://github.com/wentywenty)

"""Cached board information read through the robopi-tui backend.

`motor_errors` and `identity` are the two read-only views the status and pairing
routes and the command handler need. Both are TTL-cached because a TUI query is
a subprocess round-trip; the motor view falls back to the direct driver.
"""

from __future__ import annotations

import logging
import time

from ..protocol import PROTOCOL_FEATURES, PROTOCOL_VERSION

logger = logging.getLogger("rp_server.transport")


class BoardInfo:
    def __init__(self, *, tui, motors, mock, device_identity, tls_cfg, tls_spki,
                 motor_cache_s=2.0, identity_cache_s=60.0, extra_features=()):
        self._tui = tui
        self._motors = motors
        self._mock = mock
        self._device_identity = device_identity
        self._tls_cfg = tls_cfg
        self._tls_spki = tls_spki
        self._motor_cache_s = motor_cache_s
        self._identity_cache_s = identity_cache_s
        self._extra_features = tuple(extra_features or ())
        # Use an explicit unset sentinel: time.monotonic() can start near 0
        # on a freshly booted host, and 0.0 would otherwise look like a fresh
        # cache entry for the first TTL seconds.
        self._motor_cache = {"at": None, "rows": []}
        self._identity_cache = {"at": None, "data": {}}

    async def motor_errors(self) -> list[dict]:
        """Read-only motor errors from TUI; fall back to the direct driver."""
        now = time.monotonic()
        if (self._motor_cache["at"] is not None
                and now - self._motor_cache["at"] < self._motor_cache_s):
            return list(self._motor_cache["rows"])
        if self._mock:
            rows = list(self._motors.get_errors())
        elif self._tui.enabled and self._tui.available:
            try:
                data = await self._tui.motor_errors()
            except Exception as exc:
                logger.warning("TUI motor query failed, using direct driver: %s", exc)
                rows = list(self._motors.get_errors())
            else:
                rows = []
                for motor in data.get("motors", []):
                    code = int(motor.get("error") or 0)
                    if not motor.get("feedback"):
                        rows.append({"id": motor.get("id", 0), "code": 0,
                                     "name": "NO_FEEDBACK",
                                     "type": motor.get("type", "")})
                    elif code:
                        rows.append({"id": motor.get("id", 0), "code": code,
                                     "name": motor.get("errorName", ""),
                                     "type": motor.get("type", "")})
        else:
            rows = list(self._motors.get_errors())
        self._motor_cache.update(at=now, rows=rows)
        return list(rows)

    async def identity(self) -> dict:
        """Public robot identity; SN/model come from TUI, never from rp_server."""
        now = time.monotonic()
        if (self._identity_cache["at"] is not None
                and now - self._identity_cache["at"] < self._identity_cache_s):
            return dict(self._identity_cache["data"])
        data = {
            "serial": "",
            "serialSource": "",
            "machineId": "",
            "model": "",
            "hostname": "",
            "identitySource": "unavailable",
            "protocolVersion": PROTOCOL_VERSION,
            "features": list(PROTOCOL_FEATURES) + [
                feature for feature in self._extra_features
                if feature not in PROTOCOL_FEATURES
            ],
            "server": "rp_server",
            "spkiSha256": self._device_identity["spkiSha256"],
            "devicePublicKey": self._device_identity["devicePublicKey"],
            "deviceKeySource": self._device_identity["deviceKeySource"],
            "tlsSpkiSha256": self._tls_spki,
            "tlsEnabled": bool(self._tls_cfg.get("enabled")),
        }
        if self._tui.enabled and self._tui.available:
            try:
                ident = await self._tui.identity()
            except Exception as exc:
                logger.warning("TUI identity query failed: %s", exc)
            else:
                data.update({
                    "serial": ident.get("serial", "") or "",
                    "serialSource": ident.get("serialSource", "") or "",
                    "machineId": ident.get("machineId", "") or "",
                    "model": ident.get("model", "") or "",
                    "hostname": ident.get("hostname", "") or "",
                    "identitySource": "tui",
                })
        elif not self._tui.enabled:
            data["identitySource"] = "disabled"
        self._identity_cache.update(at=now, data=data)
        return dict(data)
