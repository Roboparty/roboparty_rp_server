# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 RoboParty

"""In-band JSON auth shared by the /ws-json and /ws WebSocket endpoints.

Both endpoints authenticate the same way: an optional ``Authorization: Bearer``
header at connect, otherwise an app-key challenge-response over JSON text
frames. The control lease is keyed by connection, not by token, so replacing
the session JWT in-band never disturbs control; only the newest token is kept.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time

from ...auth.app_auth import AuthError, issue_token, verify_app_signature
from ...protocol import PROTOCOL_FEATURES, PROTOCOL_VERSION

logger = logging.getLogger("rp_server.transport")

#: Seconds a client has to answer a challenge (handshake and renewal).
CHALLENGE_TTL_S = 10


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def expires_in_ms(expires_ms: int) -> int:
    """Remaining lifetime in ms; 0 for non-expiring service-token sessions."""
    return max(0, expires_ms - now_ms()) if expires_ms else 0


def auth_result(token: str, expires_ms: int, renew: bool = False) -> dict:
    payload = {"type": "auth_result", "ok": True, "token": token,
               "expires_at": expires_ms, "expires_in_ms": expires_in_ms(expires_ms),
               "protocol_version": PROTOCOL_VERSION,
               "features": list(PROTOCOL_FEATURES)}
    if renew:
        payload["renew"] = True
    return payload


async def auth_fail(ws, reason: str) -> None:
    logger.warning("auth failed: %s", reason, extra={"event_type": "auth"})
    try:
        await ws.send_json({"type": "auth_result", "ok": False, "reason": reason})
    except Exception:
        pass
    try:
        await ws.close(code=1008)
    except Exception:
        pass


async def handshake(ws, read_json, *, access, pairing, jwt_key):
    """App-key challenge-response over JSON text frames.

    Returns ``(app_key_id, scopes)``; the caller issues the JWT so each endpoint
    keeps its own TTL and message order. On any failure this sends
    ``auth_result ok=false``, closes with 1008 and returns ``None``.
    """
    if jwt_key is None:
        await auth_fail(ws, "server identity unavailable")
        return None
    try:
        first = await asyncio.wait_for(read_json(), CHALLENGE_TTL_S)
    except Exception:
        await auth_fail(ws, "auth request required")
        return None
    if not isinstance(first, dict) or first.get("type") != "auth_request":
        await auth_fail(ws, "auth request required")
        return None
    app_key_id = str(first.get("device_id", "")).strip()
    app = pairing.get_app(app_key_id) if app_key_id else None
    if not app or app.get("revoked"):
        await auth_fail(ws, "app key is not paired or was revoked")
        return None
    challenge = secrets.token_hex(16)
    await ws.send_json({"type": "challenge", "challenge_code": challenge,
                        "timestamp": now_ms()})
    try:
        response = await asyncio.wait_for(read_json(), CHALLENGE_TTL_S)
    except Exception:
        await auth_fail(ws, "challenge response timeout")
        return None
    if (not isinstance(response, dict)
            or response.get("type") != "challenge_response"
            or str(response.get("device_id", "")) != app_key_id
            or not verify_app_signature(app, f"{app_key_id}:{challenge}",
                                        str(response.get("signature", "")))):
        await auth_fail(ws, "invalid challenge signature")
        return None
    scopes = list(app.get("scopes", []))
    if "read" not in scopes:
        await auth_fail(ws, "read scope required")
        return None
    return app_key_id, scopes


class JsonAuthSession:
    """Session token state plus in-band renewal for one WebSocket connection."""

    def __init__(self, *, ws, access, pairing, jwt_key, jwt_ttl_s, app_key_id,
                 token, expires_ms, direct_token=None, label="WSS"):
        self._ws = ws
        self._access = access
        self._pairing = pairing
        self._jwt_key = jwt_key
        self._jwt_ttl_s = jwt_ttl_s
        self._app_key_id = app_key_id
        self._direct_token = direct_token
        self._label = label
        self.token = token
        self.expires_ms = expires_ms
        self.issued_mono = time.monotonic()
        self.compensated = False
        self._challenge_code = None
        self._challenge_key = None
        self._challenge_at = 0.0

    def claims_for(self, msg: dict) -> dict:
        """Verify the token a JSON message carries, or the session token."""
        token = str(msg.get("token") or self.token)
        if self._direct_token is not None:
            # Service tokens are not JWTs and cannot be renewed or swapped.
            if token != self._direct_token:
                raise AuthError("INVALID_TOKEN", "token must belong to this session")
            return self._access.verify(token)
        claims = self._access.verify(token)
        if str(claims.get("sub", "")) != self._app_key_id:
            raise AuthError("INVALID_TOKEN", "token was issued for another app")
        return claims

    async def _reject(self, reason: str) -> bool:
        await self._ws.send_json({"type": "auth_result", "ok": False,
                                  "renew": True, "reason": reason})
        return True

    async def renewal_message(self, msg: dict) -> bool:
        """Handle one in-band renewal message; False if msg is not one.

        Failure never closes the socket itself: the old token stays usable
        until it expires, so a failed renewal cannot drop control before then.
        """
        kind = msg.get("type")
        if kind not in ("auth_request", "challenge_response"):
            return False
        if self._direct_token is not None or self._jwt_key is None:
            return await self._reject("renewal needs a paired app key")
        if kind == "auth_request":
            key_id = str(msg.get("device_id", "") or "").strip()
            if key_id != self._app_key_id:
                return await self._reject("renewal must use the session app key")
            app = self._pairing.get_app(key_id)
            if not app or app.get("revoked"):
                return await self._reject("app key is not paired or was revoked")
            presented = str(msg.get("token") or self.token)
            try:
                presented_claims = self._access.verify(presented)
            except AuthError as exc:
                return await self._reject(str(exc))
            if time.monotonic() - self.issued_mono < self._jwt_ttl_s / 2:
                # Before TTL/2 only a client holding an older (starved) token
                # may renew, and only once per issuance: covers a lost reply
                # without letting one session mint tokens continuously.
                older = int(presented_claims["exp"]) * 1000 < self.expires_ms
                if not older or self.compensated:
                    return await self._reject("renewal requested too early")
                self.compensated = True
            else:
                self.compensated = False
            self._challenge_code = secrets.token_hex(16)
            self._challenge_key = key_id
            self._challenge_at = time.monotonic()
            await self._ws.send_json({"type": "challenge",
                                      "challenge_code": self._challenge_code,
                                      "timestamp": now_ms()})
            return True
        code, key_id, issued_at = self._challenge_code, self._challenge_key, self._challenge_at
        self._challenge_code = self._challenge_key = None
        self._challenge_at = 0.0
        if (not code or key_id != self._app_key_id
                or time.monotonic() - issued_at > CHALLENGE_TTL_S):
            return await self._reject("no unexpired challenge for this session")
        app = self._pairing.get_app(key_id)
        if (not app or app.get("revoked")
                or not verify_app_signature(app, f"{key_id}:{code}",
                                            str(msg.get("signature", "")))):
            return await self._reject("invalid challenge signature")
        scopes = list(app.get("scopes", []))
        if "read" not in scopes:
            return await self._reject("read scope required")
        token, expires_ms = issue_token(self._jwt_key, key_id, scopes, ttl=self._jwt_ttl_s)
        self.token = token
        self.expires_ms = expires_ms
        self.issued_mono = time.monotonic()
        await self._ws.send_json(auth_result(token, expires_ms, renew=True))
        logger.info("%s token renewed: app=%s", self._label, key_id,
                    extra={"event_type": "auth"})
        return True
