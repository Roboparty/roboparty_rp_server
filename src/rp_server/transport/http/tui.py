# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 mustaf-osman (https://github.com/mustaf-osman)
# Copyright (C) 2026 wentywenty (https://github.com/wentywenty)

"""Board-management backend: a JSON-RPC proxy to robopi-tui under /tui/*.

A TuiError becomes an HTTP status from the table below instead of a 500, so the
app can tell "disabled" from "robopi-tui is not installed" from "job busy".
"""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse

from ..tui_backend import TuiError

_TUI_HTTP_STATUS = {
    "DISABLED": 403,
    "PERMISSION_DENIED": 403,
    "UNAVAILABLE": 503,
    "TIMEOUT": 504,
    "BAD_RESPONSE": 502,
    "NOT_FOUND": 404,
    "BUSY": 409,
    "REQUEST_CONFLICT": 409,
    "INTERRUPTED_JOB": 409,
    "UNSUPPORTED_TASK": 400,
    "INVALID_PARAMS": 400,
    "PARSE_ERROR": 400,
}


def _tui_error_response(exc: TuiError) -> JSONResponse:
    status = _TUI_HTTP_STATUS.get(exc.code, 500)
    return JSONResponse(
        {"error": {"code": exc.code, "message": str(exc)}},
        status_code=status,
    )


def register(app, *, tui):
    def require_tui():
        if not tui.enabled:
            raise TuiError("DISABLED", "tui backend disabled (tui.enabled=false)")
        if not tui.available:
            raise TuiError("UNAVAILABLE", "robopi-tui executable not found")

    @app.get("/tui/health")
    async def tui_health():
        return {
            "enabled": tui.enabled,
            "available": tui.available,
            "executable": tui.executable,
            "server": tui.server,
            "allow_jobs": tui.allow_jobs,
        }

    @app.get("/tui/tasks")
    async def tui_tasks():
        try:
            require_tui()
            return await tui.tasks()
        except TuiError as exc:
            return _tui_error_response(exc)

    @app.get("/tui/tasks/{task_id}")
    async def tui_task(task_id: str):
        try:
            require_tui()
            return await tui.describe(task_id)
        except TuiError as exc:
            return _tui_error_response(exc)

    @app.get("/tui/snapshot")
    async def tui_snapshot():
        try:
            require_tui()
            return await tui.snapshot()
        except TuiError as exc:
            return _tui_error_response(exc)

    @app.get("/tui/jobs")
    async def tui_jobs(limit: int = 20):
        try:
            require_tui()
            return await tui.jobs(max(1, min(int(limit), 100)))
        except TuiError as exc:
            return _tui_error_response(exc)

    @app.get("/tui/jobs/active")
    async def tui_active_job():
        try:
            require_tui()
            return await tui.active_job()
        except TuiError as exc:
            return _tui_error_response(exc)

    @app.get("/tui/jobs/{job_id}")
    async def tui_job(job_id: str):
        try:
            require_tui()
            return await tui.job(job_id)
        except TuiError as exc:
            return _tui_error_response(exc)

    @app.post("/tui/jobs")
    async def tui_start_job(request: Request):
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(
                {"error": {"code": "INVALID_PARAMS", "message": "invalid json"}},
                status_code=400,
            )
        if not isinstance(body, dict):
            return JSONResponse(
                {"error": {"code": "INVALID_PARAMS", "message": "JSON object required"}},
                status_code=400,
            )
        task_id = str(body.get("taskId", "")).strip()
        if not task_id:
            return JSONResponse(
                {"error": {"code": "INVALID_PARAMS", "message": "taskId required"}},
                status_code=400,
            )
        try:
            require_tui()
            return await tui.start_job(task_id, body.get("requestId"))
        except TuiError as exc:
            return _tui_error_response(exc)

    @app.post("/tui/jobs/{job_id}/acknowledge")
    async def tui_acknowledge(job_id: str):
        try:
            require_tui()
            return await tui.acknowledge(job_id)
        except TuiError as exc:
            return _tui_error_response(exc)
