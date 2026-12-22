# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 mustaf-osman (https://github.com/mustaf-osman)
# Copyright (C) 2026 wentywenty (https://github.com/wentywenty)

"""Pairing routes: public /identity, app-initiated 6-digit code sessions and
localhost-only operator management.

The legacy pairing URI/QR payload is gone. The app starts a session with its
public key, the robot prints the one-time 6-digit code to its service log only,
and a correct code returns a device-key-signed identity payload carrying the TLS
SPKI pin and board identity so the app can save the pin automatically.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse

from ...auth.pairing import PairingError

logger = logging.getLogger("rp_server.transport")


def register(app, *, pairing, board_identity, tls_cfg, tls_spki, jwt_key,
             software_sn_path: Path):
    pair_attempts: dict[str, list] = {}

    def _local_only(request: Request) -> bool:
        host = request.client.host if request.client else ""
        return host in ("127.0.0.1", "::1", "localhost")

    def _pair_error(exc: PairingError) -> JSONResponse:
        status = {"LOCAL_ONLY": 403, "PAIR_CODE_LOCKED": 429,
                  "PAIR_SESSION_ACTIVE": 409,
                  "PAIR_SESSION_MISMATCH": 403,
                  "PAIR_CODE_INVALID": 400, "PAIR_CODE_EXPIRED": 400,
                  "PAIR_SESSION_INVALID": 400, "PAIR_SESSION_EXPIRED": 400,
                  "PAIR_METHOD_UNSUPPORTED": 400,
                  "INVALID_PARAMS": 400,
                  "INVALID_PUBLIC_KEY": 400}.get(exc.code, 400)
        return JSONResponse({"error": {"code": exc.code, "message": str(exc)}},
                            status_code=status)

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
        try:
            session = pairing.start_session(
                public_key, str(body.get("deviceName", "")), method)
        except PairingError as exc:
            return _pair_error(exc)
        # The code is an operator-visible secret printed once to the service
        # log; it is never returned in the HTTP response.
        code = session.pop("code")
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
        code = str(body.get("code", "")).strip()
        public_key = str(body.get("appPublicKey", "")).strip()
        if not session_id or not code or not public_key:
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "sessionId, code and appPublicKey required"}},
                                status_code=400)
        try:
            app_info = pairing.submit_code(
                session_id, public_key, code, str(body.get("deviceName", "")))
        except PairingError as exc:
            return _pair_error(exc)
        full = await board_identity()
        identity_doc = _identity_payload(app_info, full)
        return {
            "ok": True,
            "appKeyId": app_info["appKeyId"],
            "scopes": app_info["scopes"],
            "replaced": app_info["replaced"],
            "identity": identity_doc,
        }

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
