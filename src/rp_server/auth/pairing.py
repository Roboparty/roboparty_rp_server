# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Pairing sessions: app-initiated 6-digit code or 4-color sequence + app keys.

Flow:
1. App sends ``POST /pair/session/start`` with its public key and method.
2. The server creates the single active short-lived session. For ``code`` it
   prints the 6-digit code to the service log; for ``color`` it generates a
   random 4-color sequence (red/yellow/blue/green, adjacent repeats allowed)
   that is never logged or returned over HTTP and drives the LED board.
3. App sends ``POST /pair/session/verify`` with the session id and code or
   colors; a color session can be replayed via ``/pair/session/replay`` and
   cancelled via ``/pair/session/cancel``.
4. On success the server stores the app key in
   ``/etc/rp-server/auth/apps.json`` (0600) and returns a device-signed
   identity payload (TLS pin, device key, serial/softwareSn/machineId).

The legacy low-level ``generate_code`` / ``register`` helpers remain for
local tooling and tests; the HTTP pairing routes use the session flow.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time
from typing import Optional

logger = logging.getLogger("rp_server.pairing")

DEFAULT_APPS = Path("/etc/rp-server/auth/apps.json")
CODE_TTL = 120
MAX_ATTEMPTS = 3
MAX_PAIRING_FAILURES = 6
PAIR_BLOCK_SECONDS = 2 * 60 * 60
DEFAULT_SCOPES = ("read", "control")
PAIR_METHODS = ("code", "color")
PAIR_COLORS = ("red", "yellow", "blue", "green")
PAIR_COLOR_ROUNDS = 4


class PairingError(RuntimeError):
    def __init__(self, code: str, message: str, *,
                 remaining_seconds: Optional[int] = None,
                 blocked_until: Optional[float] = None,
                 remaining_attempts: Optional[int] = None,
                 alert: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.remaining_seconds = remaining_seconds
        self.blocked_until = blocked_until
        self.remaining_attempts = remaining_attempts
        # Only set on the failure that newly triggers a block, for the
        # one-shot history warning. Never contains the answer or full key.
        self.alert = alert


def _atomic_json(path: Path, data: dict):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".apps-", delete=False) as stream:
            name = stream.name
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(name, 0o600)
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def _key_info(public_key_b64: str) -> tuple[str, str]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519

    try:
        der = base64.b64decode(public_key_b64, validate=True)
        key = serialization.load_der_public_key(der)
    except Exception as exc:
        raise PairingError("INVALID_PUBLIC_KEY", f"invalid app public key: {exc}") from exc
    if not isinstance(key, (ec.EllipticCurvePublicKey, ed25519.Ed25519PublicKey)):
        raise PairingError("INVALID_PUBLIC_KEY", "unsupported app key type")
    key_id = hashlib.sha256(der).hexdigest()[:16]
    return key_id, base64.b64encode(der).decode("ascii")


class PairingManager:
    def __init__(self, apps_path: Path = DEFAULT_APPS, ttl: int = CODE_TTL,
                 now=time.time, single_owner: bool = False,
                 preserve_admin: bool = True, color_rng=None,
                 color_rounds: int = PAIR_COLOR_ROUNDS,
                 state_path: Optional[Path] = None,
                 audit_path: Optional[Path] = None,
                 max_failures: int = MAX_PAIRING_FAILURES,
                 block_seconds: int = PAIR_BLOCK_SECONDS):
        self.apps_path = Path(apps_path)
        self.state_path = (Path(state_path) if state_path is not None
                           else self.apps_path.with_name("pairing-state.json"))
        self.audit_path = (Path(audit_path) if audit_path is not None
                           else self.apps_path.with_name("pairing-audit.jsonl"))
        self.max_failures = max(1, int(max_failures))
        self.block_seconds = max(1, int(block_seconds))
        self.ttl = ttl
        self._now = now
        self.single_owner = bool(single_owner)
        self.preserve_admin = bool(preserve_admin)
        self._color_choice = color_rng or secrets.choice
        self.color_rounds = int(color_rounds)
        self._lock = threading.Lock()
        self._codes: dict[str, dict] = {}
        self._session: Optional[dict] = None
        self._expired_session_id: Optional[str] = None

    def _clean(self):
        now = self._now()
        for code in list(self._codes):
            if self._codes[code]["expires"] < now:
                del self._codes[code]
        if self._session is not None and self._session["expiresAt"] < now:
            self._expired_session_id = self._session["sessionId"]
            self._session = None

    def generate_code(self) -> dict:
        with self._lock:
            self._clean()
            code = f"{secrets.randbelow(1_000_000):06d}"
            expires = self._now() + self.ttl
            self._codes[code] = {"expires": expires, "attempts": 0}
            return {"code": code, "expiresAt": expires, "ttl": self.ttl}

    def _load_apps(self) -> dict:
        try:
            data = json.loads(self.apps_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logger.warning("cannot read apps.json: %s", exc)
            return {}
        return data if isinstance(data, dict) else {}

    def _save_apps(self, apps: dict):
        _atomic_json(self.apps_path, apps)

    def _load_state(self) -> dict:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"version": 1, "keys": {}}
        except (OSError, ValueError) as exc:
            logger.warning("cannot read pairing state: %s", exc)
            return {"version": 1, "keys": {}}
        if not isinstance(data, dict):
            return {"version": 1, "keys": {}}
        if not isinstance(data.get("keys"), dict):
            data["keys"] = {}
        data.setdefault("version", 1)
        return data

    def _save_state(self, state: dict):
        _atomic_json(self.state_path, state)

    def _audit(self, event: str, key_id: str, **fields) -> None:
        entry = {"at": self._now(), "event": event, "appKeyId": key_id}
        for key, value in fields.items():
            if value is not None:
                entry[key] = value
        line = json.dumps(entry, ensure_ascii=False, sort_keys=True)
        try:
            self.audit_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(str(self.audit_path),
                         os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, (line + "\n").encode("utf-8"))
            finally:
                os.close(fd)
        except OSError as exc:
            logger.warning("pairing audit write failed: %s", exc)

    def _block_error(self, blocked_until: float, now: float) -> PairingError:
        remaining = max(0, int(math.ceil(blocked_until - now)))
        return PairingError(
            "PAIR_BLOCKED",
            f"pairing is blocked for {remaining} seconds due to too many failed attempts",
            remaining_seconds=remaining, blocked_until=blocked_until,
            remaining_attempts=0)

    def _check_blocked(self, key_id: str) -> None:
        """Raise PAIR_BLOCKED while active; clear an expired block in place.

        Caller must hold ``self._lock``. A ban is per app public key, so another
        handheld key can still pair freely.
        """
        now = self._now()
        state = self._load_state()
        keys = state["keys"]
        record = keys.get(key_id)
        if not isinstance(record, dict):
            return
        raw_until = record.get("blockedUntil")
        if not raw_until:
            return
        try:
            blocked_until = float(raw_until)
        except (TypeError, ValueError):
            blocked_until = 0.0
        if blocked_until > now:
            raise self._block_error(blocked_until, now)
        keys.pop(key_id, None)
        self._save_state(state)
        self._audit("pairing_block_expired", key_id, blockedUntil=blocked_until)

    def _record_failure(self, key_id: str, method: str, code: str,
                        message: str) -> PairingError:
        """Count one verification failure for ``key_id``; block on the 6th.

        Caller must hold ``self._lock``.
        """
        now = self._now()
        state = self._load_state()
        keys = state["keys"]
        record = keys.get(key_id)
        if not isinstance(record, dict):
            record = {}
        failures = int(record.get("failures") or 0) + 1
        record["appKeyId"] = key_id
        record["failures"] = failures
        if not record.get("firstFailureAt"):
            record["firstFailureAt"] = now
        record["lastFailureAt"] = now
        remaining_attempts = max(0, self.max_failures - failures)
        if failures >= self.max_failures:
            blocked_until = now + self.block_seconds
            record["blockedUntil"] = blocked_until
            record["blockedAt"] = now
            keys[key_id] = record
            self._save_state(state)
            alert = {
                "appKeyId": key_id,
                "failureCount": failures,
                "method": method,
                "blockedUntil": blocked_until,
                "blockSeconds": self.block_seconds,
            }
            self._audit("pairing_blocked", key_id, method=method,
                        failureCount=failures, blockedUntil=blocked_until,
                        blockSeconds=self.block_seconds, reason=code)
            logger.warning("pairing blocked app=%s failures=%d until=%.0f",
                           key_id, failures, blocked_until)
            # A banned key must not keep the single active session hostage.
            if (self._session is not None
                    and self._session.get("appKeyId") == key_id):
                self._session = None
            return PairingError(
                "PAIR_BLOCKED",
                f"pairing blocked for {self.block_seconds} seconds after "
                f"{self.max_failures} failed attempts",
                remaining_seconds=self.block_seconds,
                blocked_until=blocked_until,
                remaining_attempts=0,
                alert=alert)
        keys[key_id] = record
        self._save_state(state)
        self._audit("pairing_failure", key_id, method=method,
                    failureCount=failures,
                    remainingAttempts=remaining_attempts, reason=code)
        return PairingError(
            code, f"{message} ({remaining_attempts} attempts remaining)",
            remaining_attempts=remaining_attempts)

    def _clear_failures(self, key_id: str, method: str) -> None:
        state = self._load_state()
        if key_id in state["keys"]:
            state["keys"].pop(key_id, None)
            self._save_state(state)
        self._audit("pairing_success", key_id, method=method)

    def register(self, code: str, public_key: str, device_name: str = "") -> dict:
        with self._lock:
            self._clean()
            entry = self._codes.get(code)
            if entry is None:
                raise PairingError("PAIR_CODE_INVALID", "pair code is invalid or expired")
            if entry["attempts"] >= MAX_ATTEMPTS:
                del self._codes[code]
                raise PairingError("PAIR_CODE_LOCKED", "too many attempts")
            entry["attempts"] += 1
            key_id, normalized = _key_info(public_key)
            apps = self._load_apps()
            replaced = []
            if self.single_owner:
                for other_id, other in apps.items():
                    if other_id == key_id or other.get("revoked"):
                        continue
                    if self.preserve_admin and "admin" in set(other.get("scopes") or []):
                        continue
                    other["revoked"] = True
                    other["revokedAt"] = datetime.datetime.now(
                        datetime.timezone.utc).isoformat()
                    other["revokedReason"] = "replaced-by-new-pairing"
                    other["replacedBy"] = key_id
                    replaced.append(other_id)
            app = {
                "appKeyId": key_id,
                "publicKey": normalized,
                "deviceName": device_name[:80],
                "scopes": list(DEFAULT_SCOPES),
                "createdAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "revoked": False,
            }
            apps[key_id] = app
            self._save_apps(apps)
            self._clear_failures(key_id, "code")
            del self._codes[code]
            logger.info("paired app %s (%s); replaced=%d", key_id,
                        device_name[:40], len(replaced))
            public_app = dict(app)
            public_app["replaced"] = replaced
            return public_app

    def start_session(self, public_key: str, device_name: str = "",
                      method: str = "code") -> dict:
        """Start/replace the single active pairing session.

        For a ``code`` session the returned dict contains the one-time ``code``
        for the caller to print; for a ``color`` session it contains the hidden
        ``sequence`` for the LED controller.  HTTP handlers must strip both
        before responding.
        """
        method = str(method or "code").strip().lower()
        if method not in PAIR_METHODS:
            raise PairingError("PAIR_METHOD_UNSUPPORTED",
                               f"unsupported pairing method: {method}")
        key_id, normalized = _key_info(public_key)
        with self._lock:
            self._clean()
            now = self._now()
            self._check_blocked(key_id)
            active = self._session
            if active is not None and active["expiresAt"] >= now:
                if active["appKeyId"] != key_id:
                    raise PairingError("PAIR_SESSION_ACTIVE",
                                       "another pairing session is active")
            code = f"{secrets.randbelow(1_000_000):06d}"
            sequence = [
                self._color_choice(PAIR_COLORS) for _ in range(self.color_rounds)
            ] if method == "color" else []
            sequence = [str(color).strip().lower() for color in sequence]
            if any(color not in PAIR_COLORS for color in sequence):
                raise PairingError("PAIR_METHOD_UNSUPPORTED",
                                   "color sequence generator returned invalid color")
            session_id = secrets.token_urlsafe(16)
            expires = int(now + self.ttl)
            self._expired_session_id = None
            self._session = {
                "sessionId": session_id,
                "appKeyId": key_id,
                "publicKey": normalized,
                "deviceName": str(device_name or "")[:80],
                "method": method,
                "code": code,
                "sequence": sequence,
                "expiresAt": expires,
                "attempts": 0,
            }
            logger.info("pairing session started app=%s method=%s ttl=%ss",
                        key_id, method, self.ttl)
            result = {
                "sessionId": session_id,
                "method": method,
                "expiresAt": expires,
                "ttl": self.ttl,
            }
            if method == "code":
                result["code"] = code
            else:
                result["sequence"] = list(sequence)
            return result

    def session_info(self) -> Optional[dict]:
        """Sanitised metadata of the current session (never the answer)."""
        with self._lock:
            session = self._session
            if session is None:
                return None
            return {
                "sessionId": session["sessionId"],
                "appKeyId": session["appKeyId"],
                "method": session["method"],
                "expiresAt": session["expiresAt"],
            }

    def session_remaining(self, session_id: str) -> Optional[float]:
        with self._lock:
            session = self._session
            if session is None or session["sessionId"] != str(session_id or ""):
                return None
            return max(0.0, session["expiresAt"] - self._now())

    def expire_session(self, session_id: str) -> bool:
        """Drop the active session if it is due; returns True when cleared."""
        with self._lock:
            session = self._session
            if session is None or session["sessionId"] != str(session_id or ""):
                return False
            if session["expiresAt"] > self._now():
                return False
            self._expired_session_id = session["sessionId"]
            self._session = None
            return True

    def abort_session(self, session_id: str) -> bool:
        with self._lock:
            session = self._session
            if session is None or session["sessionId"] != str(session_id or ""):
                return False
            self._session = None
            return True

    def cancel_session(self, session_id: str, public_key: str) -> bool:
        key_id, _ = _key_info(public_key)
        with self._lock:
            session = self._session
            if session is None:
                return False
            now = self._now()
            if session["expiresAt"] < now:
                self._session = None
                if (session["sessionId"] == str(session_id or "")
                        and session["appKeyId"] == key_id):
                    return True
                raise PairingError("PAIR_SESSION_EXPIRED", "pairing session expired")
            if session["sessionId"] != str(session_id or ""):
                raise PairingError("PAIR_SESSION_INVALID", "pairing session is invalid")
            if session["appKeyId"] != key_id:
                raise PairingError("PAIR_SESSION_MISMATCH",
                                   "app public key does not match pairing session")
            self._session = None
            return True

    def replay_sequence(self, session_id: str, public_key: str) -> list[str]:
        """Validate a live color session and return its hidden sequence."""
        key_id, _ = _key_info(public_key)
        with self._lock:
            session = self._session
            now = self._now()
            self._check_blocked(key_id)
            if session is None:
                if self._expired_session_id == str(session_id or ""):
                    raise PairingError("PAIR_SESSION_EXPIRED", "pairing session expired")
                raise PairingError("PAIR_SESSION_INVALID",
                                   "pairing session is invalid or was already used")
            if session["expiresAt"] < now:
                self._expired_session_id = session["sessionId"]
                self._session = None
                raise PairingError("PAIR_SESSION_EXPIRED", "pairing session expired")
            if session["sessionId"] != str(session_id or ""):
                raise PairingError("PAIR_SESSION_INVALID", "pairing session is invalid")
            if session["appKeyId"] != key_id:
                raise PairingError("PAIR_SESSION_MISMATCH",
                                   "app public key does not match pairing session")
            if session["method"] != "color":
                raise PairingError("PAIR_METHOD_UNSUPPORTED",
                                   "pairing session is not a color session")
            return list(session.get("sequence") or [])

    def submit_code(self, session_id: str, public_key: str, code: str,
                    device_name: str = "") -> dict:
        key_id, normalized = _key_info(public_key)
        with self._lock:
            session = self._session
            now = self._now()
            self._check_blocked(key_id)
            if session is None:
                if self._expired_session_id == str(session_id or ""):
                    raise PairingError("PAIR_SESSION_EXPIRED", "pairing session expired")
                raise PairingError("PAIR_SESSION_INVALID",
                                   "pairing session is invalid or was already used")
            if session["expiresAt"] < now:
                self._expired_session_id = session["sessionId"]
                self._session = None
                raise PairingError("PAIR_SESSION_EXPIRED", "pairing session expired")
            if session["sessionId"] != str(session_id or ""):
                raise PairingError("PAIR_SESSION_INVALID", "pairing session is invalid")
            if session["appKeyId"] != key_id:
                raise PairingError("PAIR_SESSION_MISMATCH",
                                   "app public key does not match pairing session")
            if session["method"] != "code":
                raise PairingError("PAIR_METHOD_UNSUPPORTED",
                                   "pairing session is not a code session")
            if not secrets.compare_digest(str(code or "").strip(), session["code"]):
                session["attempts"] += 1
                raise self._record_failure(key_id, "code", "PAIR_CODE_INVALID",
                                           "pair code is incorrect")
            name = str(device_name or "").strip() or session["deviceName"]
            app = self._register_app(key_id, normalized, name, method="code")
            self._session = None
            return app

    def submit_color(self, session_id: str, public_key: str,
                     colors, device_name: str = "") -> dict:
        key_id, normalized = _key_info(public_key)
        if not isinstance(colors, (list, tuple)) or len(colors) != self.color_rounds:
            raise PairingError(
                "INVALID_PARAMS",
                f"colors must contain {self.color_rounds} entries")
        submitted = tuple(str(color or "").strip().lower() for color in colors)
        with self._lock:
            session = self._session
            now = self._now()
            self._check_blocked(key_id)
            if session is None:
                if self._expired_session_id == str(session_id or ""):
                    raise PairingError("PAIR_SESSION_EXPIRED", "pairing session expired")
                raise PairingError("PAIR_SESSION_INVALID",
                                   "pairing session is invalid or was already used")
            if session["expiresAt"] < now:
                self._expired_session_id = session["sessionId"]
                self._session = None
                raise PairingError("PAIR_SESSION_EXPIRED", "pairing session expired")
            if session["sessionId"] != str(session_id or ""):
                raise PairingError("PAIR_SESSION_INVALID", "pairing session is invalid")
            if session["appKeyId"] != key_id:
                raise PairingError("PAIR_SESSION_MISMATCH",
                                   "app public key does not match pairing session")
            if session["method"] != "color":
                raise PairingError("PAIR_METHOD_UNSUPPORTED",
                                   "pairing session is not a color session")
            expected = tuple(session.get("sequence") or ())
            if not secrets.compare_digest("|".join(submitted), "|".join(expected)):
                session["attempts"] += 1
                raise self._record_failure(key_id, "color", "PAIR_COLOR_INVALID",
                                           "color sequence is incorrect")
            name = str(device_name or "").strip() or session["deviceName"]
            app = self._register_app(key_id, normalized, name, method="color")
            self._session = None
            return app

    def _register_app(self, key_id: str, normalized: str,
                      device_name: str, method: str = "code") -> dict:
        apps = self._load_apps()
        replaced = []
        if self.single_owner:
            for other_id, other in apps.items():
                if other_id == key_id or other.get("revoked"):
                    continue
                if self.preserve_admin and "admin" in set(other.get("scopes") or []):
                    continue
                other["revoked"] = True
                other["revokedAt"] = datetime.datetime.now(
                    datetime.timezone.utc).isoformat()
                other["revokedReason"] = "replaced-by-new-pairing"
                other["replacedBy"] = key_id
                replaced.append(other_id)
        app = {
            "appKeyId": key_id,
            "publicKey": normalized,
            "deviceName": device_name[:80],
            "scopes": list(DEFAULT_SCOPES),
            "createdAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "revoked": False,
        }
        apps[key_id] = app
        self._save_apps(apps)
        self._clear_failures(key_id, method)
        logger.info("paired app %s (%s); replaced=%d", key_id,
                    device_name[:40], len(replaced))
        public_app = dict(app)
        public_app["replaced"] = replaced
        return public_app

    def get_app(self, app_key_id: str) -> Optional[dict]:
        with self._lock:
            return self._load_apps().get(app_key_id)

    def list_apps(self) -> list[dict]:
        with self._lock:
            return list(self._load_apps().values())

    def revoke(self, app_key_id: str, reason: str = "revoked-by-admin") -> bool:
        key_id = str(app_key_id or "").strip()
        with self._lock:
            apps = self._load_apps()
            app = apps.get(key_id)
            if app is None:
                return False
            if app.get("revoked"):
                return True
            app["revoked"] = True
            app["revokedAt"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
            app["revokedReason"] = str(reason or "revoked-by-admin")[:80]
            self._save_apps(apps)
            self._audit("pairing_revoked", key_id, reason=app["revokedReason"])
            return True
