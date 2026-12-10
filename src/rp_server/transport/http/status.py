# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 mustaf-osman (https://github.com/mustaf-osman)
# Copyright (C) 2026 wentywenty (https://github.com/wentywenty)

"""Read-only status routes: /health, /sysinfo and /api/status."""

from __future__ import annotations

from fastapi.responses import JSONResponse
from google.protobuf.json_format import MessageToDict

from ... import __version__


def register(app, *, hardware_status, required_hardware, hardware_ready,
             miio, mock, developer_mode, policy, joy, telemetry, motor_errors):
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

    @app.get("/api/status")
    async def api_status():
        return JSONResponse({
            "hw_ready": hardware_ready(),
            "hardware": dict(hardware_status),
            "mock": mock,
            "developer_mode": developer_mode,
            "policy": policy.name,
            "policy_running": policy.running,
            "joy_device": joy.device_path,
            "motor_errors": await motor_errors(),
            "battery": MessageToDict(telemetry.last_battery.battery) if telemetry.last_battery else None,
            "imu": MessageToDict(telemetry.last_imu.imu) if telemetry.last_imu else None,
            "miio": await miio.read(),
        })
