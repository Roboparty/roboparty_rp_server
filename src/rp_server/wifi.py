# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Async client for rp-priv and the Wi-Fi service used by HTTP routes.

``rp-server`` runs as ``robo``; every state-changing Wi-Fi operation goes
through the root executor (``rp-priv.service``) over its local socket.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from .priv import DEFAULT_SOCKET

MAX_RESPONSE_BYTES = 1024 * 1024


class WifiError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class PrivClient:
    def __init__(self, socket_path: str | Path | None = None, timeout: float = 60.0):
        self.socket_path = str(socket_path or os.environ.get("RP_PRIV_SOCKET") or DEFAULT_SOCKET)
        self.timeout = float(timeout)

    async def request(self, op: str, **params: Any) -> dict[str, Any]:
        payload = {"op": op, **params}
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(self.socket_path, limit=MAX_RESPONSE_BYTES + 1),
                timeout=5.0,
            )
        except (OSError, asyncio.TimeoutError) as exc:
            raise WifiError("UNAVAILABLE", "rp-priv service is unavailable") from exc
        try:
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"
            writer.write(encoded)
            await writer.drain()
            try:
                line = await asyncio.wait_for(reader.readline(), timeout=self.timeout)
            except ValueError as exc:
                raise WifiError("INTERNAL", "rp-priv response too large") from exc
            if not line:
                raise WifiError("UNAVAILABLE", "rp-priv closed the connection")
            if len(line) > MAX_RESPONSE_BYTES:
                raise WifiError("INTERNAL", "rp-priv response too large")
            try:
                response = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise WifiError("INTERNAL", "invalid rp-priv response") from exc
            if not isinstance(response, dict):
                raise WifiError("INTERNAL", "invalid rp-priv response")
            if not response.get("ok"):
                error = response.get("error") or {}
                raise WifiError(
                    str(error.get("code") or "COMMAND_FAILED"),
                    str(error.get("message") or "rp-priv operation failed"),
                )
            result = response.get("result")
            return result if isinstance(result, dict) else {}
        except asyncio.TimeoutError as exc:
            raise WifiError("TIMEOUT", f"rp-priv operation timed out: {op}") from exc
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


class WifiService:
    """Thin async facade over rp-priv operations."""

    def __init__(self, client: PrivClient | None = None, *, socket_path: str | Path | None = None):
        self.client = client or PrivClient(socket_path=socket_path)

    async def _op(self, op: str, **params: Any) -> dict[str, Any]:
        return await self.client.request(op, **params)

    async def status(self) -> dict[str, Any]:
        tasks = [
            asyncio.create_task(self._op("wifi_station_status")),
            asyncio.create_task(self._op("wifi_ap_status")),
        ]
        try:
            station, ap = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return {"available": True, "station": station, "ap": ap}

    async def scan(self) -> dict[str, Any]:
        return await self._op("wifi_station_scan")

    async def connect_station(self, *, ssid: str, password: str | None) -> dict[str, Any]:
        params: dict[str, Any] = {"ssid": ssid}
        if password is not None:
            params["password"] = password
        return await self._op("wifi_station_connect", **params)

    async def disconnect_station(self) -> dict[str, Any]:
        return await self._op("wifi_station_disconnect")

    async def configure_ap(
        self,
        *,
        custom_name: str | None = None,
        password: str | None = None,
        channel: str | None = None,
        hw_mode: str | None = None,
        country: str | None = None,
        addr: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        for key, value in (
            ("custom_name", custom_name),
            ("password", password),
            ("channel", channel),
            ("hw_mode", hw_mode),
            ("country", country),
            ("addr", addr),
        ):
            if value is not None:
                params[key] = value
        return await self._op("wifi_ap_configure", **params)

    async def restart_ap(self) -> dict[str, Any]:
        return await self._op("wifi_ap_restart")


__all__ = ["PrivClient", "WifiError", "WifiService"]
