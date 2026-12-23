# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 mustaf-osman (https://github.com/mustaf-osman)
# Copyright (C) 2026 wentywenty (https://github.com/wentywenty)

"""The /ws-json gateway for the legacy-style app (WSS when TLS is on).

Every frame is JSON: the app-key handshake (or a Bearer header), in-band token
renewal, heartbeat and lease messages, control packets, software stop and
skill actions. Telemetry is pushed from a per-connection queue.
"""

from __future__ import annotations

import asyncio
import logging
import secrets

from fastapi import WebSocket, WebSocketDisconnect

from ...auth.app_auth import AuthError, issue_token
from ...protocol.control_lease import ControlError
from ..json_gateway import control_envelope, telemetry_json
from .auth import JsonAuthSession, auth_fail, auth_result, handshake

logger = logging.getLogger("rp_server.transport")


def register(app, *, access, pairing, jwt_key, jwt_ttl_s, telemetry, sessions,
             notices=None):
    @app.websocket("/ws-json")
    async def ws_json(ws: WebSocket):
        await ws.accept()
        direct_token = None
        header = ws.headers.get("authorization")
        if header:
            try:
                direct_token = access.bearer(header)
                access.verify(direct_token, "read")
            except AuthError as exc:
                await auth_fail(ws, str(exc))
                return
        if direct_token is not None:
            session_token = direct_token
            expires_ms = 0
            app_key_id = "local-service"
        else:
            result = await handshake(ws, ws.receive_json, access=access,
                                     pairing=pairing, jwt_key=jwt_key)
            if result is None:
                return
            app_key_id, scopes = result
            session_token, expires_ms = issue_token(jwt_key, app_key_id, scopes,
                                                    ttl=jwt_ttl_s)
        await ws.send_json(auth_result(session_token, expires_ms))
        logger.info("JSON WSS authenticated: app=%s", app_key_id, extra={"event_type": "auth"})
        if notices is not None:
            async def _send_pending(env):
                payload = telemetry_json(env)
                if payload:
                    await ws.send_json(payload)
            await notices.deliver_pending(_send_pending)

        auth_session = JsonAuthSession(ws=ws, access=access, pairing=pairing,
                                       jwt_key=jwt_key, jwt_ttl_s=jwt_ttl_s,
                                       app_key_id=app_key_id, token=session_token,
                                       expires_ms=expires_ms,
                                       direct_token=direct_token, label="JSON WSS")

        queue: asyncio.Queue = asyncio.Queue(maxsize=256)
        telemetry.add_client(queue)

        async def sender():
            while True:
                env = await telemetry.next_for_client(queue)
                payload = telemetry_json(env)
                if payload:
                    try:
                        await ws.send_json(payload)
                    except Exception:
                        break

        send_task = asyncio.create_task(sender())
        session = secrets.token_hex(16)
        sessions.register(session, ws, app_key_id)
        watch_task = asyncio.create_task(
            sessions.watchdog(ws, session, lambda: auth_session.token))

        try:
            while True:
                msg = await ws.receive_json()
                if not isinstance(msg, dict):
                    continue
                try:
                    auth_session.claims_for(msg)
                except AuthError:
                    await auth_fail(ws, "token expired or invalid")
                    break
                kind = msg.get("type")
                try:
                    if await auth_session.renewal_message(msg):
                        continue
                    if await sessions.lease_message(ws, session, auth_session.token, msg):
                        continue
                    if await sessions.takeover_message(ws, session, auth_session.token, msg):
                        continue
                    if kind == "control":
                        await sessions.dispatch(session, auth_session.token,
                                                control_envelope(msg))
                    elif kind == "stop":
                        await sessions.stop_message(ws, session, auth_session.token, msg)
                    elif kind == "skill_action":
                        await sessions.skill_action_message(ws, session, auth_session.token, msg)
                except (AuthError, ControlError) as exc:
                    await ws.send_json({"type": "error", "code": exc.code, "message": str(exc)})
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.debug("JSON WS session ended: %s", exc)
        finally:
            sessions.mark_closed(session)
            watch_task.cancel()
            send_task.cancel()
            await asyncio.gather(watch_task, send_task, return_exceptions=True)
            telemetry.remove_client(queue)
            await sessions.disconnect(session)
