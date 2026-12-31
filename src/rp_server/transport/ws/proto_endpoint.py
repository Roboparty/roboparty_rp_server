# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 mustaf-osman (https://github.com/mustaf-osman)
# Copyright (C) 2026 wentywenty (https://github.com/wentywenty)

"""The /ws endpoint: one protobuf Envelope per binary frame.

Binary frames carry the roboparty.v1 Envelope (control, queries, policy, stop).
Text frames carry the JSON plane: the app-key handshake when no Bearer header is
presented, in-band token renewal, heartbeat, lease and skill actions.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time

from fastapi import WebSocket, WebSocketDisconnect

from ...auth.app_auth import AuthError, issue_token
from ...protocol import PROTOCOL_FEATURES, PROTOCOL_VERSION
from ...protocol.codec import CODEC, Envelope
from ...protocol.control_lease import ControlError
from .auth import JsonAuthSession, auth_result, handshake, now_ms

logger = logging.getLogger("rp_server.transport")
packet_logger = logging.getLogger("rp_server.packets")


def _conn_envelope(connected: bool, hardware_ok: bool) -> Envelope:
    env = Envelope()
    env.header.timestamp_ms = now_ms()
    env.conn.connected = connected
    env.conn.hardware_ok = hardware_ok
    env.conn.protocol_version = PROTOCOL_VERSION
    env.conn.features.extend(PROTOCOL_FEATURES)
    return env


async def send_text_error(ws, code: str, message: str) -> bool:
    """Send a JSON error frame; False when the socket is already gone."""
    try:
        await ws.send_json({"type": "error", "code": code, "message": message})
        return True
    except (WebSocketDisconnect, RuntimeError):
        return False


def register(app, *, access, pairing, jwt_key, jwt_ttl_s, telemetry, sessions,
             hardware_ready, notices=None, status=None, skills=None,
             skill_state=None, faults=None):
    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        subprotocols = ws.scope.get("subprotocols") or []
        if "roboparty.v2.proto" not in subprotocols:
            await ws.close(code=1002)
            return
        # Bearer stays optional: the app authenticates in-band over JSON text
        # frames, like /ws-json. A presented-but-invalid header is still fatal.
        direct_token = None
        header = ws.headers.get("authorization")
        if header:
            try:
                direct_token = access.bearer(header)
                access.verify(direct_token, "read")
            except AuthError:
                await ws.close(code=1008)
                return
        client_addr = ws.client.host if ws.client else "unknown"
        logger.info("WebSocket 连接建立: %s", client_addr, extra={"event_type": "connection"})
        connect_time = time.time()

        await ws.accept(subprotocol="roboparty.v2.proto")

        async def read_json():
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                raise WebSocketDisconnect
            frame = message.get("text")
            if frame is None:
                raise ValueError("expected a JSON text frame")
            return json.loads(frame)

        if direct_token is None:
            result = await handshake(ws, read_json, access=access,
                                     pairing=pairing, jwt_key=jwt_key)
            if result is None:
                return
            app_key_id, scopes = result
            session_token, expires_ms = issue_token(jwt_key, app_key_id, scopes,
                                                    ttl=jwt_ttl_s)
            await ws.send_json(auth_result(session_token, expires_ms))
            logger.info("WS authenticated: app=%s", app_key_id, extra={"event_type": "auth"})
        else:
            app_key_id, session_token, expires_ms = "local-service", direct_token, 0
        auth_session = JsonAuthSession(ws=ws, access=access, pairing=pairing,
                                       jwt_key=jwt_key, jwt_ttl_s=jwt_ttl_s,
                                       app_key_id=app_key_id, token=session_token,
                                       expires_ms=expires_ms,
                                       direct_token=direct_token, label="WS")

        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        telemetry.add_client(q)

        async def sender():
            while True:
                env = await telemetry.next_for_client(q)
                # A body-less envelope carries only a header; /ws-json already
                # drops these, so keep both endpoints consistent.
                if env.WhichOneof("body") is None:
                    logger.debug("WS: dropping body-less telemetry envelope")
                    continue
                try:
                    await ws.send_bytes(CODEC.encode(env))
                except Exception:
                    break

        send_task = asyncio.create_task(sender())
        session = secrets.token_hex(16)

        async def send_env(env):
            await ws.send_bytes(CODEC.encode(env))

        sessions.register(session, ws, app_key_id, send_env=send_env)
        watch_task = asyncio.create_task(
            sessions.watchdog(ws, session, lambda: auth_session.token))
        try:
            await ws.send_bytes(CODEC.encode(
                _conn_envelope(True, hardware_ready())))
            # Truth first (full snapshot), then the events the client may have
            # missed: a reconnecting pad must not depend on having been online.
            if status is not None:
                await ws.send_bytes(CODEC.encode(status.snapshot()))
            if skills is not None:
                # Same truth-first rule as status: a reconnecting pad gets the
                # current filtered motion catalog even if nothing changes later.
                await ws.send_bytes(CODEC.encode(skills.snapshot()))
            if skill_state is not None:
                # Latest filtered robot snapshot; later 5 Hz updates arrive via
                # the telemetry broadcast queue.
                await ws.send_bytes(CODEC.encode(skill_state.snapshot()))
            if faults is not None:
                # Realtime fault truth first; history is pulled by the client
                # with fault_sync (since_seq cursor), records also stream in.
                await ws.send_bytes(CODEC.encode(faults.snapshot_envelope()))
            if notices is not None:
                # One-shot notices (e.g. the pair-ban history warning) go to
                # the next authenticated connection once, as a fresh banner.
                await notices.deliver_pending(
                    lambda env: ws.send_bytes(CODEC.encode(env)))
                # Sticky notices describe a condition that is either current
                # (status carries it) or resolved; replaying them would revive
                # a "unplug the gamepad" banner long after it was fixed.
                for env in notices.tail(0):
                    if env.notice.sticky:
                        continue
                    env.notice.replayed = True
                    await ws.send_bytes(CODEC.encode(env))
            while True:
                message = await ws.receive()
                if message["type"] == "websocket.disconnect":
                    break
                if message.get("text") is not None:
                    try:
                        msg = json.loads(message["text"])
                        if not isinstance(msg, dict):
                            raise ControlError("INVALID_MESSAGE", "expected a JSON object")
                        if await auth_session.renewal_message(msg):
                            continue
                        if await sessions.lease_message(ws, session, auth_session.token, msg):
                            continue
                        if await sessions.takeover_message(ws, session, auth_session.token, msg):
                            continue
                        if not await sessions.skill_action_message(ws, session, auth_session.token, msg):
                            raise ControlError(
                                "INVALID_MESSAGE",
                                "expected lease, heartbeat, auth or skill_action message")
                    except (ValueError, AuthError, ControlError) as exc:
                        if not await send_text_error(
                                ws, getattr(exc, "code", "INVALID_MESSAGE"), str(exc)):
                            break
                    except WebSocketDisconnect:
                        raise
                    except Exception:
                        # Still answer: a silent failure would leave the app
                        # waiting on its deferred until it times out.
                        logger.warning("WS 文本帧处理失败", exc_info=True,
                                       extra={"event_type": "command"})
                        if not await send_text_error(ws, "INTERNAL", "internal error"):
                            break
                    continue
                raw = message.get("bytes")
                if raw is None:
                    continue
                try:
                    env = CODEC.decode(raw)
                except Exception:
                    logger.debug("WS: invalid protobuf frame (%d bytes)", len(raw))
                    continue
                body = env.WhichOneof("body")
                packet_logger.info("WS_RECV src=%s body=%s size=%d",
                                   client_addr, body, len(raw))
                if body is None:
                    continue
                try:
                    responses = await sessions.dispatch(session, auth_session.token, env)
                    if responses and not await sessions.send_envelopes(session, responses):
                        break
                except (AuthError, ControlError) as exc:
                    await ws.send_json({"type": "error", "code": exc.code, "message": str(exc)})
                except Exception as exc:
                    logger.warning("命令执行失败: %s (body=%s)", exc, body,
                                   extra={"event_type": "command"})
        except WebSocketDisconnect:
            pass
        finally:
            sessions.mark_closed(session)
            watch_task.cancel()
            send_task.cancel()
            await asyncio.gather(watch_task, send_task, return_exceptions=True)
            telemetry.remove_client(q)
            await sessions.disconnect(session)
            duration = time.time() - connect_time
            logger.info("WebSocket 连接断开: %s (时长: %.1fs)", client_addr, duration,
                        extra={"event_type": "connection"})
