# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 mustaf-osman (https://github.com/mustaf-osman)
# Copyright (C) 2026 wentywenty (https://github.com/wentywenty)

"""Status routes plus opt-in debug actions.

/health, /sysinfo and /api/status are read-only. /debug/* is write-capable but
disabled unless RP_DEBUG_API=1; it still goes through the app-level admin
bearer check.
"""

from __future__ import annotations

import os

from fastapi import Request
from fastapi.responses import JSONResponse
from google.protobuf.json_format import MessageToDict

from ... import __version__
from ...protocol import INFERENCE_POLICY


def register(app, *, hardware_status, required_hardware, hardware_ready,
             miio, mock, developer_mode, policy, joy, telemetry, motor_errors,
             notices=None, status=None, lease=None, default_policy="", faults=None):
    @app.get("/health")
    async def health():
        ready = hardware_ready()
        return {
            "status": "ok" if ready else "degraded",
            "hw_ready": ready,
            "hardware": dict(hardware_status),
            "required_hardware": list(required_hardware),
            "miio": await miio.read(),
            "mock": mock,
            "developer_mode": developer_mode,
            "version": __version__,
        }

    @app.get("/sysinfo")
    async def sysinfo():
        import psutil
        try:
            load = list(psutil.getloadavg())
        except (AttributeError, OSError):
            load = [0.0, 0.0, 0.0]
        return {
            "cpu": psutil.cpu_percent(interval=0.1),
            "mem": psutil.virtual_memory().percent,
            "load": load,
        }

    @app.post("/debug/fault")
    async def debug_fault(request: Request):
        """Inject a fault condition/history event for field testing.

        Body: ``{"code": "SRV_...", "active": true|false, "detail_key": "",
        "text": "...", "fields": {...}}`` sets/clears a realtime condition
        (history is written on the absent -> present edge). ``{"code": "...",
        "event": true}`` records a history-only event. Gated by RP_DEBUG_API=1
        and the normal admin bearer check.
        """
        if os.environ.get("RP_DEBUG_API") != "1" or faults is None:
            return JSONResponse({"error": "debug api disabled"}, status_code=404)
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        code = str(body.get("code", "") or "").strip()
        if not code:
            return JSONResponse({"error": "code required"}, status_code=400)
        text = str(body.get("text", "") or "")
        fields = body.get("fields") or {}
        if body.get("event"):
            record = await faults.record_event(code, text=text, fields=fields)
            return {"ok": True, "event_code": code, "seq": record["seq"] if record else None}
        active = bool(body.get("active", True))
        detail_key = str(body.get("detail_key", "") or "")
        await faults.set_condition(code, detail_key, active=active,
                                   text=text, fields=fields)
        items = [item.code for item in faults.snapshot().items]
        return {"ok": True, "active_codes": items}

    @app.post("/debug/notice")
    async def debug_notice(request: Request):
        """Emit one notice into the live broadcast; field debugging only.

        Disabled unless RP_DEBUG_API=1, so a normal install has no write path
        over HTTP beyond pairing.
        """
        if os.environ.get("RP_DEBUG_API") != "1" or notices is None:
            return JSONResponse({"error": "debug api disabled"}, status_code=404)
        body = await request.json()
        env = await notices.emit(
            str(body.get("code", "DEBUG")),
            severity=str(body.get("severity", "info")),
            fields=body.get("fields") or {},
            sticky=bool(body.get("sticky", False)),
        )
        return {"seq": env.notice.seq}

    @app.post("/debug/policy/start")
    async def debug_policy_start(request: Request):
        """Start inference by hand; the pad's button uses the WS command."""
        if os.environ.get("RP_DEBUG_API") != "1":
            return JSONResponse({"error": "debug api disabled"}, status_code=404)
        if lease is not None and lease.stopped:
            # 和 ws 的 policy_command 同一条规则：急停闩锁着不许起推理。
            return JSONResponse({"error": "software stop latched; clear it first"},
                                status_code=409)
        body = {}
        try:
            body = await request.json()
        except ValueError:
            pass
        ok = await policy.start(INFERENCE_POLICY)
        return {"ok": ok, "state": policy.state}

    @app.get("/api/status")
    async def api_status():
        return JSONResponse({
            "hw_ready": hardware_ready(),
            "hardware": dict(hardware_status),
            "mock": mock,
            "developer_mode": developer_mode,
            "policy": policy.name,
            "policy_running": policy.running,
            "seq": status.last_seq,
            "route": status.route,
            "gamepad": {
                "present": status.gamepad_present,
                "active": status.gamepad_active,
            },
            "inference": {
                "state": status.inference_state,
                "policy": status.inference_policy,
            },
            "joy_device": joy.device_path,
            "motor_errors": await motor_errors(),
            "battery": MessageToDict(telemetry.last_battery.battery) if telemetry.last_battery else None,
            "imu": MessageToDict(telemetry.last_imu.imu) if telemetry.last_imu else None,
            "miio": await miio.read(),
        })
