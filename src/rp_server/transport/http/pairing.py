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
import secrets
import time
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse

from ...auth.app_auth import issue_token, verify_app_signature
from ...auth.pairing import PairingError
from ...drivers.leds import LampError
from ...protocol import notices as notice_codes

logger = logging.getLogger("rp_server.transport")

AUTH_CHALLENGE_TTL_S = 10

TERMINAL_SESSION_ERRORS = {
    "PAIR_SESSION_EXPIRED",
    "PAIR_SESSION_INVALID",
    "PAIR_BLOCKED",
    "PAIR_COLOR_LOCKED",
    "PAIR_CODE_LOCKED",
}


def register(app, *, pairing, board_identity, tls_cfg, tls_spki, jwt_key,
             jwt_ttl_s: int = 900, software_sn_path: Path, lamp=None, notices=None,
             lease=None, faults=None):
    pair_attempts: dict[str, list] = {}
    color_timers: dict[str, asyncio.Task] = {}
    color_state: dict = {"active": None}
    http_challenges: dict[str, list[tuple[str, float]]] = {}

    def _app_view(app_info: dict) -> dict:
        return {
            "appKeyId": app_info.get("appKeyId", ""),
            "deviceName": app_info.get("deviceName", ""),
            "scopes": list(app_info.get("scopes") or []),
            "createdAt": app_info.get("createdAt", ""),
            "revoked": bool(app_info.get("revoked")),
            "revokedAt": app_info.get("revokedAt"),
            "revokedReason": app_info.get("revokedReason"),
        }

    def _apps_response() -> dict:
        return {"apps": [_app_view(app) for app in pairing.list_apps()]}

    def _auth_error(code: str, message: str, status_code: int = 401) -> JSONResponse:
        return JSONResponse({"error": {"code": code, "message": message}},
                            status_code=status_code)

    def _clean_challenges() -> None:
        now = time.monotonic()
        for key, entries in list(http_challenges.items()):
            fresh = [entry for entry in entries if entry[1] >= now]
            if fresh:
                http_challenges[key] = fresh
            else:
                http_challenges.pop(key, None)

    def _local_only(request: Request) -> bool:
        host = request.client.host if request.client else ""
        return host in ("127.0.0.1", "::1", "localhost")

    def _pair_error(exc: PairingError) -> JSONResponse:
        status = {"LOCAL_ONLY": 403, "PAIR_CODE_LOCKED": 429,
                  "PAIR_COLOR_LOCKED": 429, "PAIR_BLOCKED": 429,
                  "PAIR_SESSION_ACTIVE": 409, "PAIR_BUSY_CONTROLLING": 409,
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
        if exc.code != "PAIR_BLOCKED" or not alert or (notices is None and faults is None):
            return
        fields = {key: str(value) for key, value in alert.items()}
        if notices is not None:
            await notices.emit(
                notice_codes.PAIRING_BLOCK_WARNING,
                severity="warning",
                fields=fields,
                once=True,
            )
        if faults is not None:
            try:
                await faults.on_pairing_block_warning(fields)
            except Exception as exc:
                logger.warning("pairing block fault record failed: %s", exc)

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
        # A handheld that currently holds/controls the robot must cancel
        # control or disconnect before anyone may start a new pairing session.
        # Check before creating a session or touching the LED board.
        if lease is not None and await lease.owner_session() is not None:
            return _pair_error(PairingError(
                "PAIR_BUSY_CONTROLLING",
                "robot is being controlled by another handheld; "
                "cancel control or disconnect on that handheld before pairing"))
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

    @app.post("/auth/challenge")
    async def auth_challenge(request: Request):
        body = await _read_json_object(request)
        if body is None:
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "JSON object required"}}, status_code=400)
        app_key_id = str(body.get("appKeyId", "")).strip()
        if not app_key_id:
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "appKeyId required"}}, status_code=400)
        app = pairing.get_app(app_key_id)
        if not app or app.get("revoked"):
            return _auth_error("UNAUTHORIZED", "app key is not paired or was revoked")
        _clean_challenges()
        challenge = secrets.token_hex(16)
        entries = http_challenges.setdefault(app_key_id, [])
        entries.append((challenge, time.monotonic() + AUTH_CHALLENGE_TTL_S))
        # Bound in-flight challenges per app; normal clients need one at a time.
        if len(entries) > 8:
            del entries[:-8]
        return {"challenge": challenge, "expiresIn": AUTH_CHALLENGE_TTL_S}

    @app.post("/auth/token")
    async def auth_token(request: Request):
        body = await _read_json_object(request)
        if body is None:
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "JSON object required"}}, status_code=400)
        app_key_id = str(body.get("appKeyId", "")).strip()
        signature = str(body.get("signature", "")).strip()
        if not app_key_id or not signature:
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "appKeyId and signature required"}},
                                status_code=400)
        app = pairing.get_app(app_key_id)
        if not app or app.get("revoked"):
            return _auth_error("UNAUTHORIZED", "app key is not paired or was revoked")
        if not http_challenges.get(app_key_id):
            return _auth_error("AUTH_CHALLENGE_REQUIRED",
                               "request a fresh auth challenge first")
        _clean_challenges()
        candidates = http_challenges.get(app_key_id)
        if not candidates:
            return _auth_error("AUTH_CHALLENGE_EXPIRED", "auth challenge expired")
        matched = None
        for challenge, _expires in candidates:
            if verify_app_signature(app, f"{app_key_id}:{challenge}", signature):
                matched = challenge
                break
        if matched is None:
            return _auth_error("INVALID_SIGNATURE", "invalid challenge signature")
        remaining = [entry for entry in candidates if entry[0] != matched]
        if remaining:
            http_challenges[app_key_id] = remaining
        else:
            http_challenges.pop(app_key_id, None)
        scopes = list(app.get("scopes") or [])
        if "read" not in scopes:
            return _auth_error("FORBIDDEN", "read scope required", 403)
        if jwt_key is None:
            return _auth_error("IDENTITY_UNAVAILABLE", "server identity unavailable", 503)
        token, expires_ms = issue_token(jwt_key, app_key_id, scopes, ttl=jwt_ttl_s)
        return {
            "ok": True,
            "token": token,
            "expires_at": expires_ms,
            "expires_in_ms": max(0, expires_ms - int(time.time() * 1000)),
            "scopes": scopes,
        }

    @app.get("/api/pairing/apps")
    async def api_pairing_apps():
        # Bearer/read is enforced by the app-level HTTP middleware.
        return _apps_response()

    @app.delete("/api/pairing/apps/{app_key_id}")
    async def api_pairing_revoke(app_key_id: str):
        # Bearer/control is enforced by the app-level HTTP middleware so a
        # paired handheld with control scope can manage the robot's trust list.
        key_id = app_key_id.strip()
        if not key_id:
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "appKeyId required"}}, status_code=400)
        if not pairing.revoke(key_id, reason="revoked-by-app"):
            return JSONResponse({"error": {"code": "PAIR_APP_NOT_FOUND",
                                             "message": "app key not found"}},
                                status_code=404)
        app = pairing.get_app(key_id)
        return {"ok": True, "app": _app_view(app) if app else None}

    @app.get("/pair/apps")
    async def pair_apps(request: Request):
        if not _local_only(request):
            return _pair_error(PairingError("LOCAL_ONLY", "app list is localhost-only"))
        return _apps_response()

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
        return {"ok": pairing.revoke(app_key_id, reason="revoked-by-admin")}
