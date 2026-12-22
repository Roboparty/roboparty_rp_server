# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 mustaf-osman (https://github.com/mustaf-osman)
# Copyright (C) 2026 wentywenty (https://github.com/wentywenty)

"""Pairing routes: the public /identity view and the localhost-only /pair/* flow.

Code generation and registration are restricted to the local operator; the
returned pairing URI carries the robot's TLS and device pins, signed with the
device key so the app can check them before it trusts the connection.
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
                  "PAIR_CODE_INVALID": 400, "PAIR_CODE_EXPIRED": 400,
                  "INVALID_PUBLIC_KEY": 400}.get(exc.code, 400)
        return JSONResponse({"error": {"code": exc.code, "message": str(exc)}},
                            status_code=status)

    def _read_software_sn() -> str:
        try:
            return software_sn_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""

    def _pair_payload(result: dict, identity: dict) -> dict:
        data = {
            "version": 1,
            "code": result["code"],
            "expiresAt": result["expiresAt"],
            "tlsEnabled": bool(tls_cfg.get("enabled")),
            "tlsSpkiSha256": tls_spki,
            "deviceSpkiSha256": identity.get("spkiSha256"),
            "softwareSn": _read_software_sn(),
            "serial": identity.get("serial", ""),
            "machineId": identity.get("machineId", ""),
        }
        canonical = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
        signature = None
        if jwt_key is not None:
            try:
                signature = base64.b64encode(jwt_key.sign(canonical)).decode("ascii")
            except Exception as exc:
                logger.warning("pairing payload signing failed: %s", exc)
        payload = dict(data, signature=signature)
        encoded = base64.urlsafe_b64encode(
            json.dumps(payload, separators=(",", ":")).encode()
        ).decode("ascii").rstrip("=")
        return {"payload": payload, "uri": "roboparty://pair?data=" + encoded}

    @app.get("/identity")
    async def identity():
        # Public handshake view only. Full identity/SN/keys live behind the
        # authenticated /api/about endpoint; /pair/code still uses the full
        # board_identity() internally.
        full = await board_identity()
        return {
            "server": full.get("server", "rp_server"),
            "protocolVersion": full.get("protocolVersion"),
            "features": list(full.get("features") or []),
            "spkiSha256": full.get("spkiSha256"),
            "tlsSpkiSha256": full.get("tlsSpkiSha256"),
            "tlsEnabled": full.get("tlsEnabled"),
        }

    @app.post("/pair/code")
    async def pair_code(request: Request):
        if not _local_only(request):
            return _pair_error(PairingError("LOCAL_ONLY", "pair code is localhost-only"))
        result = pairing.generate_code()
        result.update(_pair_payload(result, await board_identity()))
        return result

    @app.post("/pair/register")
    async def pair_register(request: Request):
        client = request.client.host if request.client else "unknown"
        window = pair_attempts.setdefault(client, [time.monotonic(), 0])
        if time.monotonic() - window[0] > 60:
            window[:] = [time.monotonic(), 0]
        window[1] += 1
        if window[1] > 10:
            return JSONResponse({"error": {"code": "PAIR_RATE_LIMITED",
                                             "message": "too many pairing attempts"}},
                                status_code=429)
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "invalid json"}}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "JSON object required"}}, status_code=400)
        code = str(body.get("code", "")).strip()
        public_key = str(body.get("appPublicKey", "")).strip()
        if not code or not public_key:
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "code and appPublicKey required"}},
                                status_code=400)
        try:
            app_info = pairing.register(code, public_key, str(body.get("deviceName", "")))
        except PairingError as exc:
            return _pair_error(exc)
        return {"ok": True, **app_info}

    @app.get("/pair/apps")
    async def pair_apps(request: Request):
        if not _local_only(request):
            return _pair_error(PairingError("LOCAL_ONLY", "app list is localhost-only"))
        return {"apps": pairing.list_apps()}

    @app.post("/pair/revoke")
    async def pair_revoke(request: Request):
        if not _local_only(request):
            return _pair_error(PairingError("LOCAL_ONLY", "revoke is localhost-only"))
        try:
            body = await request.json()
        except Exception:
            body = {}
        app_key_id = str((body or {}).get("appKeyId", "")).strip()
        if not app_key_id:
            return JSONResponse({"error": {"code": "INVALID_PARAMS",
                                             "message": "appKeyId required"}}, status_code=400)
        return {"ok": pairing.revoke(app_key_id)}
