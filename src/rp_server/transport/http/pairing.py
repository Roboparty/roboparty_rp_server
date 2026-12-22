# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 mustaf-osman (https://github.com/mustaf-osman)
# Copyright (C) 2026 wentywenty (https://github.com/wentywenty)

"""Pairing routes: public /identity, app-initiated 6-digit code / 4-color
sessions and localhost-only operator management.

The legacy pairing URI/QR payload is gone. The app starts a session with its
public key and method.  For ``code`` the robot prints the one-time 6-digit code
to its service log only.  For ``color`` the robot takes over the RP1 LED board,
turns it off for a short preparation delay, then displays a random 4-color
sequence (red/yellow/blue/green, adjacent repeats allowed) once; the app may
request a replay.  The sequence is never returned by the public API or logged.
On success either method returns a device-key-signed identity payload carrying
the TLS SPKI pin and board identity so the app can save the pin automatically.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse

from ...auth.pairing import PairingError
from ...drivers.leds import LampError
from ...protocol import notices as notice_codes

logger = logging.getLogger("rp_server.transport")

TERMINAL_SESSION_ERRORS = {
    "PAIR_SESSION_EXPIRED",
    "PAIR_SESSION_INVALID",
    "PAIR_BLOCKED",
    "PAIR_COLOR_LOCKED",
    "PAIR_CODE_LOCKED",
}


def register(app, *, pairing, board_identity, tls_cfg, tls_spki, jwt_key,
             software_sn_path: Path, lamp=None, notices=None):
    pair_attempts: dict[str, list] = {}
    color_timers: dict[str, asyncio.Task] = {}
    color_state: dict = {"active": None}

    def _local_only(request: Request) -> bool:
        host = request.client.host if request.client else ""
        return host in ("127.0.0.1", "::1", "localhost")

    def _pair_error(exc: PairingError) -> JSONResponse:
        status = {"LOCAL_ONLY": 403, "PAIR_CODE_LOCKED": 429,
                  "PAIR_COLOR_LOCKED": 429, "PAIR_BLOCKED": 429,
                  "PAIR_SESSION_ACTIVE": 409,
                  "PAIR_SESSION_MISMATCH": 403,
                  "PAIR_CODE_INVALID": 400, "PAIR_CODE_EXPIRED": 400,
                  "PAIR_COLOR_INVALID": 400,
                  "PAIR_SESSION_INVALID": 400, "PAIR_SESSION_EXPIRED": 400,
                  "PAIR_METHOD_UNSUPPORTED": 400,
                  "PAIR_COLOR_UNAVAILABLE": 503,
                  "INVALID_PARAMS": 400,
                  "INVALID_PUBLIC_KEY": 400}.get(exc.code, 429 if exc.code == "PAIR_RATE_LIMITED" else 400)
        error = {"code": exc.code, "message": str(exc)}
        if getattr(exc, "remaining_seconds", None) is not None:
            error["remainingSeconds"] = int(exc.remaining_seconds)
        if getattr(exc, "blocked_until", None) is not None:
            error["blockedUntil"] = exc.blocked_until
        if getattr(exc, "remaining_attempts", None) is not None:
            error["remainingAttempts"] = int(exc.remaining_attempts)
        return JSONResponse({"error": error}, status_code=status)

    async def _emit_block_warning(exc: PairingError) -> None:
        alert = getattr(exc, "alert", None)
        if exc.code != "PAIR_BLOCKED" or not alert or notices is None:
            return
        key_id = str(alert.get("appKeyId", ""))
        failures = alert.get("failureCount", "?")
        seconds = alert.get("blockSeconds", 0)
        text = (f"安全警告：历史配对异常，掌机公钥 {key_id} 因累计 {failures} 次"
                f"配对验证失败已被禁止配对 {seconds} 秒，请确认现场设备安全")
        await notices.emit(
            notice_codes.PAIRING_BLOCK_WARNING,
            severity="warning",
            text=text,
            fields={key: str(value) for key, value in alert.items()},
            once=True,
        )

    def _rate_limited(request: Request) -> bool:
        client = request.client.host if request.client else "unknown"
        window = pair_attempts.setdefault(client, [time.monotonic(), 0])
        if time.monotonic() - window[0] > 60:
            window[:] = [time.monotonic(), 0]
        window[1] += 1
        return window[1] > 10

    async def _read_json_object(request: Request) -> dict | None:
        try:
            body = await request.json()
        except Exception:
            return None
        return body if isinstance(body, dict) else None

    def _read_software_sn() -> str:
        try:
            return software_sn_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""

    def _identity_payload(app_info: dict, identity: dict) -> dict:
        data = {
            "version": 1,
            "tlsEnabled": bool(tls_cfg.get("enabled")),
            "tlsSpkiSha256": tls_spki,
            "deviceSpkiSha256": identity.get("spkiSha256"),
            "devicePublicKey": identity.get("devicePublicKey"),
            "softwareSn": _read_software_sn(),
            "serial": identity.get("serial", ""),
            "machineId": identity.get("machineId", ""),
            "appKeyId": app_info.get("appKeyId", ""),
        }
        canonical = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
        signature = None
        if jwt_key is not None:
            try:
                signature = base64.b64encode(jwt_key.sign(canonical)).decode("ascii")
            except Exception as exc:
                logger.warning("pairing payload signing failed: %s", exc)
        payload = dict(data)
        payload["signedPayload"] = base64.urlsafe_b64encode(canonical).decode("ascii").rstrip("=")
        payload["signature"] = signature
        return payload

    def _timing() -> dict:
        if lamp is None:
            return {"prepareS": 3.0, "onS": 1.5, "gapS": 0.5, "count": 4}
        return lamp.timing

    def _cancel_timer(session_id: str) -> None:
        task = color_timers.pop(session_id, None)
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()

    async def _release_color(session_id: str | None = None) -> None:
        active = color_state.get("active")
        if active is None:
            return
        if session_id is not None and active != session_id:
            return
        _cancel_timer(active)
        color_state["active"] = None
        if lamp is not None:
            try:
                await lamp.release()
            except Exception as exc:
                logger.warning("LED release failed: %s", exc)

    def _schedule_timer(session_id: str) -> None:
        _cancel_timer(session_id)
        task = asyncio.create_task(_watch_expiry(session_id))
        color_timers[session_id] = task

    async def _watch_expiry(session_id: str) -> None:
        try:
            while True:
                remaining = pairing.session_remaining(session_id)
                if remaining is None:
                    return
                # Real-time wakeup; an injected pairing clock can keep the
                # session alive longer, in which case we simply resleep.
                await asyncio.sleep(max(0.01, remaining))
                if pairing.expire_session(session_id):
                    await _release_color(session_id)
                    return
                if pairing.session_remaining(session_id) is None:
                    return
        except asyncio.CancelledError:
            raise
        finally:
            current = asyncio.current_task()
            if color_timers.get(session_id) is current:
                color_timers.pop(session_id, None)

    async def _shutdown() -> None:
        for task in list(color_timers.values()):
            task.cancel()
        color_timers.clear()
        await _release_color()

    @app.on_event("shutdown")
    async def _shutdown_event():
        await _shutdown()

    @app.get("/identity")
    async def identity():
        # Public handshake view only. Full identity/SN/keys live behind the
        # authenticated /api/about endpoint.
        full = await board_identity()
        return {
            "server": full.get("server", "rp_server"),
            "protocolVersion": full.get("protocolVersion"),
            "features": list(full.get("features") or []),
            "spkiSha256": full.get("spkiSha256"),
            "tlsSpkiSha256": full.get("tlsSpkiSha256"),
            "tlsEnabled": full.get("tlsEnabled"),
        }

    @app.post("/pair/session/start")
    async def pair_session_start(request: Request):
        if _rate_limited(request):
            return JSONResponse({"error": {"code": "PAIR_RATE_LIMITED",
                                             "message": "too many pairing attempts"}},
                                status_code=429)
        body = await _read_json_object(request)
        if body is None:
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "JSON object required"}}, status_code=400)
        public_key = str(body.get("appPublicKey", "")).strip()
        if not public_key:
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "appPublicKey required"}}, status_code=400)
        method = str(body.get("method", "code") or "code").strip().lower()
        if method == "color" and (lamp is None or not lamp.available):
            return _pair_error(PairingError(
                "PAIR_METHOD_UNSUPPORTED",
                "color pairing is not supported on this device; use 6-digit code"))
        previous = pairing.session_info()
        try:
            session = pairing.start_session(
                public_key, str(body.get("deviceName", "")), method)
        except PairingError as exc:
            await _emit_block_warning(exc)
            return _pair_error(exc)
        if method == "color":
            # The hidden sequence is for the LED controller only; it is never
            # logged or returned in the HTTP response.
            sequence = session.pop("sequence", [])
            session_id = session["sessionId"]
            if previous is not None and previous.get("method") == "color":
                await _release_color(previous.get("sessionId"))
            if color_state.get("active") is not None:
                await _release_color()
            try:
                await lamp.take_over()
            except LampError as exc:
                pairing.abort_session(session_id)
                await _release_color()
                logger.warning("color pairing LED takeover failed: %s", exc)
                return _pair_error(PairingError(
                    "PAIR_COLOR_UNAVAILABLE", "LED light board unavailable"))
            color_state["active"] = session_id
            try:
                lamp.start_playback(sequence)
            except Exception as exc:
                pairing.abort_session(session_id)
                await _release_color(session_id)
                logger.warning("color pairing playback failed: %s", exc)
                return _pair_error(PairingError(
                    "PAIR_COLOR_UNAVAILABLE", "LED light board unavailable"))
            _schedule_timer(session_id)
            result = dict(session)
            result["timing"] = _timing()
            return result
        # The code is an operator-visible secret printed once to the service
        # log; it is never returned in the HTTP response.
        code = session.pop("code")
        if previous is not None and previous.get("method") == "color":
            await _release_color(previous.get("sessionId"))
        if color_state.get("active") is not None:
            await _release_color()
        logger.info("pairing code: %s", code)
        return session

    @app.post("/pair/session/verify")
    async def pair_session_verify(request: Request):
        if _rate_limited(request):
            return JSONResponse({"error": {"code": "PAIR_RATE_LIMITED",
                                             "message": "too many pairing attempts"}},
                                status_code=429)
        body = await _read_json_object(request)
        if body is None:
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "JSON object required"}}, status_code=400)
        session_id = str(body.get("sessionId", "")).strip()
        public_key = str(body.get("appPublicKey", "")).strip()
        colors = body.get("colors")
        if colors is not None:
            if not session_id or not public_key:
                return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                                 "message": "sessionId, colors and appPublicKey required"}},
                                    status_code=400)
            try:
                app_info = pairing.submit_color(
                    session_id, public_key, colors, str(body.get("deviceName", "")))
            except PairingError as exc:
                if (exc.code in TERMINAL_SESSION_ERRORS
                        and color_state.get("active") == session_id):
                    await _release_color(session_id)
                await _emit_block_warning(exc)
                return _pair_error(exc)
            if color_state.get("active") == session_id:
                await _release_color(session_id)
        else:
            code = str(body.get("code", "")).strip()
            if not session_id or not code or not public_key:
                return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                                 "message": "sessionId, code and appPublicKey required"}},
                                    status_code=400)
            try:
                app_info = pairing.submit_code(
                    session_id, public_key, code, str(body.get("deviceName", "")))
            except PairingError as exc:
                if (exc.code in TERMINAL_SESSION_ERRORS
                        and color_state.get("active") == session_id):
                    await _release_color(session_id)
                await _emit_block_warning(exc)
                return _pair_error(exc)
            if color_state.get("active") == session_id:
                await _release_color(session_id)
        full = await board_identity()
        identity_doc = _identity_payload(app_info, full)
        return {
            "ok": True,
            "appKeyId": app_info["appKeyId"],
            "scopes": app_info["scopes"],
            "replaced": app_info["replaced"],
            "identity": identity_doc,
        }

    @app.post("/pair/session/replay")
    async def pair_session_replay(request: Request):
        if _rate_limited(request):
            return JSONResponse({"error": {"code": "PAIR_RATE_LIMITED",
                                             "message": "too many pairing attempts"}},
                                status_code=429)
        body = await _read_json_object(request)
        if body is None:
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "JSON object required"}}, status_code=400)
        session_id = str(body.get("sessionId", "")).strip()
        public_key = str(body.get("appPublicKey", "")).strip()
        if not session_id or not public_key:
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "sessionId and appPublicKey required"}},
                                status_code=400)
        try:
            sequence = pairing.replay_sequence(session_id, public_key)
        except PairingError as exc:
            if (exc.code in TERMINAL_SESSION_ERRORS
                    and color_state.get("active") == session_id):
                await _release_color(session_id)
            await _emit_block_warning(exc)
            return _pair_error(exc)
        if lamp is None or not lamp.available:
            return _pair_error(PairingError(
                "PAIR_COLOR_UNAVAILABLE", "LED light board unavailable"))
        if color_state.get("active") != session_id:
            return _pair_error(PairingError(
                "PAIR_SESSION_INVALID", "pairing session has no active LED takeover"))
        try:
            await lamp.replay(sequence)
        except LampError as exc:
            logger.warning("color pairing replay failed: %s", exc)
            return _pair_error(PairingError(
                "PAIR_COLOR_UNAVAILABLE", "LED light board unavailable"))
        return {"ok": True, "timing": _timing()}

    @app.post("/pair/session/cancel")
    async def pair_session_cancel(request: Request):
        body = await _read_json_object(request)
        if body is None:
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "JSON object required"}}, status_code=400)
        session_id = str(body.get("sessionId", "")).strip()
        public_key = str(body.get("appPublicKey", "")).strip()
        if not session_id or not public_key:
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "sessionId and appPublicKey required"}},
                                status_code=400)
        try:
            pairing.cancel_session(session_id, public_key)
        except PairingError as exc:
            if exc.code == "PAIR_SESSION_EXPIRED" and color_state.get("active") == session_id:
                await _release_color(session_id)
            return _pair_error(exc)
        if color_state.get("active") == session_id:
            await _release_color(session_id)
        return {"ok": True}

    @app.get("/pair/apps")
    async def pair_apps(request: Request):
        if not _local_only(request):
            return _pair_error(PairingError("LOCAL_ONLY", "app list is localhost-only"))
        return {"apps": pairing.list_apps()}

    @app.post("/pair/revoke")
    async def pair_revoke(request: Request):
        if not _local_only(request):
            return _pair_error(PairingError("LOCAL_ONLY", "revoke is localhost-only"))
        body = await _read_json_object(request)
        if body is None:
            body = {}
        app_key_id = str(body.get("appKeyId", "")).strip()
        if not app_key_id:
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "appKeyId required"}}, status_code=400)
        return {"ok": pairing.revoke(app_key_id)}
