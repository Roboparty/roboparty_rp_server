# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Wi-Fi configuration routes backed by the root rp-priv executor.

All routes require a paired app credential.  Middleware grants GET ``read``
and mutating requests ``control`` for ``/api/wifi/*``; the service itself
performs state changes through ``rp-priv`` only.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from ...wifi import WifiError

logger = logging.getLogger("rp_server.transport")

_STATUS_BY_CODE = {
    "INVALID_PARAMS": 400,
    "BAD_REQUEST": 400,
    "UNKNOWN_OP": 400,
    "FORBIDDEN": 403,
    "BUSY": 409,
    "UNAVAILABLE": 503,
    "TIMEOUT": 504,
    "SCAN_FAILED": 502,
    "CONNECT_FAILED": 502,
    "DISCONNECT_FAILED": 502,
    "DHCP_TIMEOUT": 504,
    "COMMAND_FAILED": 502,
    "INTERNAL": 500,
}


def _error(exc: WifiError) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": exc.code, "message": exc.message}},
        status_code=_STATUS_BY_CODE.get(exc.code, 500),
    )


async def _json_object(request: Request) -> dict[str, Any] | None:
    try:
        body = await request.json()
    except Exception:
        return None
    return body if isinstance(body, dict) else None


def register(app, *, wifi=None):
    def service():
        return getattr(app.state, "wifi", None)

    async def _call(coro):
        wifi_service = service()
        if wifi_service is None:
            return JSONResponse(
                {"error": {"code": "UNAVAILABLE", "message": "rp-priv service is unavailable"}},
                status_code=503,
            )
        try:
            return await coro(wifi_service)
        except WifiError as exc:
            return _error(exc)
        except Exception as exc:  # never leak a password through a traceback message
            logger.exception("wifi route failed")
            return JSONResponse(
                {"error": {"code": "INTERNAL", "message": type(exc).__name__}},
                status_code=500,
            )

    @app.get("/api/wifi/status")
    async def wifi_status(request: Request):
        async def run(wifi_service):
            return await wifi_service.status()

        return await _call(run)

    @app.post("/api/wifi/scan")
    async def wifi_scan(request: Request):
        async def run(wifi_service):
            return await wifi_service.scan()

        return await _call(run)

    @app.post("/api/wifi/station/connect")
    async def wifi_station_connect(request: Request):
        body = await _json_object(request)
        if body is None:
            return JSONResponse(
                {"error": {"code": "INVALID_PARAMS", "message": "JSON object required"}},
                status_code=400,
            )
        ssid = body.get("ssid")
        password = body.get("password")
        if password == "":
            password = None
        if not isinstance(ssid, str) or not ssid:
            return JSONResponse(
                {"error": {"code": "INVALID_PARAMS", "message": "ssid is required"}},
                status_code=400,
            )
        if password is not None and not isinstance(password, str):
            return JSONResponse(
                {"error": {"code": "INVALID_PARAMS", "message": "password must be a string"}},
                status_code=400,
            )

        async def run(wifi_service):
            return await wifi_service.connect_station(ssid=ssid, password=password)

        return await _call(run)

    @app.post("/api/wifi/station/disconnect")
    async def wifi_station_disconnect(request: Request):
        async def run(wifi_service):
            return await wifi_service.disconnect_station()

        return await _call(run)

    @app.post("/api/wifi/ap/restart")
    async def wifi_ap_restart(request: Request):
        async def run(wifi_service):
            return await wifi_service.restart_ap()

        return await _call(run)

    @app.put("/api/wifi/ap")
    async def wifi_ap_configure(request: Request):
        body = await _json_object(request)
        if body is None:
            return JSONResponse(
                {"error": {"code": "INVALID_PARAMS", "message": "JSON object required"}},
                status_code=400,
            )
        allowed = ("custom_name", "password", "channel", "hw_mode", "country", "addr")
        params: dict[str, Any] = {}
        for key in allowed:
            if key in body and body[key] is not None:
                params[key] = body[key]
        if not params:
            return JSONResponse(
                {"error": {"code": "INVALID_PARAMS", "message": "no AP fields provided"}},
                status_code=400,
            )
        for key in ("custom_name", "password", "country", "addr"):
            if key in params and not isinstance(params[key], str):
                return JSONResponse(
                    {"error": {"code": "INVALID_PARAMS", "message": f"{key} must be a string"}},
                    status_code=400,
                )
        for key in ("channel", "hw_mode"):
            if key in params and not isinstance(params[key], (str, int)):
                return JSONResponse(
                    {"error": {"code": "INVALID_PARAMS", "message": f"{key} is invalid"}},
                    status_code=400,
                )

        async def run(wifi_service):
            result = await wifi_service.configure_ap(**params)
            # Log only non-secret metadata.
            ap = result.get("ap") or {}
            logger.info("wifi AP configured ssid=%s", ap.get("ssid", ""))
            return result

        return await _call(run)
