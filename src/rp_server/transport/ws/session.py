# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 mustaf-osman (https://github.com/mustaf-osman)
# Copyright (C) 2026 wentywenty (https://github.com/wentywenty)

"""Control-session helpers shared by the /ws-json and /ws endpoints.

The control lease is keyed by connection, not by token, so both endpoints reach
it through a per-connection session id. This module owns that bookkeeping: the
set of sessions that believe they hold the lease, the scope-guarded dispatch of
one Envelope, the JSON control-plane messages (heartbeat, lease, skill_action,
stop), the watchdog that drops a session whose credential or lease is gone, and
the cleanup when a connection ends.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from typing import Optional

from ...auth.app_auth import AuthError
from ...protocol.codec import Envelope
from ...protocol.control_lease import ControlError
from ..json_gateway import skill_envelope
from .auth import now_ms

from roboparty.v1 import auth_pb2, commands_pb2, responses_pb2

logger = logging.getLogger("rp_server.transport")

TAKEOVER_TIMEOUT_S = 15.0


class ControlSessions:
    """Lease bookkeeping and message handlers for every WebSocket session."""

    def __init__(self, *, handler, lease, access, pairing=None,
                 skill_service=None,
                 takeover_timeout_s: float = TAKEOVER_TIMEOUT_S,
                 now=time.monotonic):
        self._handler = handler
        self._lease = lease
        self._access = access
        self._pairing = pairing
        self._skill_service = skill_service
        self._takeover_timeout_s = float(takeover_timeout_s)
        self._now = now
        self._holders: set = set()
        # Per-connection info used for cross-session takeover messages.
        self._connections: dict[str, dict] = {}
        # At most one pending takeover confirmation request at a time.
        self._takeover: Optional[dict] = None

    def register(self, session, ws, app_key_id: str = "") -> None:
        """Remember a connected (already authenticated) session for takeover."""
        app = None
        if self._pairing is not None and app_key_id:
            try:
                app = self._pairing.get_app(app_key_id)
            except Exception:
                app = None
        device_name = ""
        if isinstance(app, dict):
            device_name = str(app.get("deviceName") or "")
        self._connections[session] = {
            "ws": ws,
            "appKeyId": str(app_key_id or ""),
            "deviceName": device_name or str(app_key_id or "unknown"),
            "sendLock": asyncio.Lock(),
        }

    def _owner_view(self, session: str) -> dict:
        conn = self._connections.get(session)
        if not conn:
            return {}
        return {"appKeyId": conn.get("appKeyId", ""),
                "deviceName": conn.get("deviceName", "")}

    async def _send(self, session: str, payload: dict) -> bool:
        conn = self._connections.get(session)
        if conn is None:
            return False
        try:
            async with conn["sendLock"]:
                await conn["ws"].send_json(payload)
            return True
        except Exception as exc:
            logger.debug("takeover message send failed: %s", exc)
            return False

    def _takeover_request_payload(self, req: dict) -> dict:
        remaining_ms = max(0, int((req["expiresAt"] - self._now()) * 1000))
        return {
            "type": "takeover_request",
            "request_id": req["requestId"],
            "from_app_key_id": req.get("fromAppKeyId", ""),
            "from_device_name": req.get("fromDeviceName", ""),
            "from_device": req.get("fromDeviceName", "") or req.get("fromAppKeyId", ""),
            "expires_in_ms": remaining_ms,
            "message": (
                f"掌机 {req.get('fromDeviceName') or req.get('fromAppKeyId') or '另一台设备'} "
                "请求接管控制权，请确认是否让出控制"),
        }

    async def _expire_takeover(self) -> None:
        req = self._takeover
        if req is None:
            return
        if self._now() < req["expiresAt"]:
            return
        self._takeover = None
        rid = req["requestId"]
        await self._send(req["fromSession"], {
            "type": "takeover_result", "request_id": rid, "status": "expired",
            "message": ("接管确认请求已超时；请先在上一个掌机上手动取消操控或断连后再重试"),
        })
        await self._send(req["toSession"], {
            "type": "takeover_result", "request_id": rid, "status": "expired",
            "message": "接管确认请求已超时",
        })

    async def _cancel_takeover_from(self, session: str, status: str,
                                     message: str) -> None:
        req = self._takeover
        if req is None or req["fromSession"] != session:
            return
        self._takeover = None
        await self._send(req["toSession"], {
            "type": "takeover_result", "request_id": req["requestId"],
            "status": status, "message": message,
        })

    async def _owner_released(self, session: str, reason: str) -> None:
        """The previous owner released/timed out/disconnected: no confirmation needed."""
        req = self._takeover
        if req is None or req["toSession"] != session:
            return
        self._takeover = None
        await self._send(req["fromSession"], {
            "type": "takeover_result", "request_id": req["requestId"],
            "status": "released", "reason": reason,
            "message": "上一个掌机已释放控制权，可以接管",
        })

    async def _notify_busy_owner(self, ws, session, owner_session: str,
                                 owner_app: dict, req: dict) -> None:
        owner = self._owner_view(owner_session)
        await ws.send_json({
            "type": "error",
            "code": "CONTROL_BUSY",
            "reason": "CONTROL_BUSY_BY_OTHER",
            "message": (
                "上一个掌机正在操控，已向其发送接管确认请求；请先在上一个掌机上"
                "手动取消操控或断连，或等待上一台确认释放控制权后再连接"),
            "owner": owner,
            "takeover": {
                "request_id": req["requestId"],
                "status": "pending",
                "expires_in_ms": max(0, int((req["expiresAt"] - self._now()) * 1000)),
            },
        })

    async def _handle_busy_acquire(self, ws, session: str) -> None:
        owner_session = self._lease.owner
        if owner_session is None or owner_session == session:
            # Expired between acquire and inspection; caller can retry.
            await ws.send_json({
                "type": "error", "code": "CONTROL_BUSY",
                "reason": "CONTROL_BUSY_BY_OTHER",
                "message": "控制权正在交接，请重试连接",
            })
            return
        await self._expire_takeover()
        owner_app = self._owner_view(owner_session)
        existing = self._takeover
        if existing is not None and existing["toSession"] != owner_session:
            # The owner changed since the request was created.
            self._takeover = None
            await self._send(existing["fromSession"], {
                "type": "takeover_result",
                "request_id": existing["requestId"],
                "status": "superseded",
                "message": "控制端已变化，请重试连接",
            })
            await self._send(existing["toSession"], {
                "type": "takeover_result",
                "request_id": existing["requestId"],
                "status": "cancelled",
                "message": "接管请求已失效",
            })
            existing = None
        if existing is not None and existing["toSession"] == owner_session:
            if existing["fromSession"] == session:
                # Same requester retried: resend/keep the same request id.
                req = existing
                await self._send(owner_session, self._takeover_request_payload(req))
                await self._notify_busy_owner(ws, session, owner_session, owner_app, req)
                return
            # Another device is already asking: supersede it.
            self._takeover = None
            await self._send(existing["fromSession"], {
                "type": "takeover_result",
                "request_id": existing["requestId"],
                "status": "superseded",
                "message": "已有新的设备发起接管请求，请稍后重试",
            })
            await self._send(existing["toSession"], {
                "type": "takeover_result",
                "request_id": existing["requestId"],
                "status": "cancelled",
                "message": "接管请求已被新的设备取代",
            })
        if not owner_app:
            # Owner is not a WS session we can ask (e.g. local service token).
            await ws.send_json({
                "type": "error",
                "code": "CONTROL_BUSY",
                "reason": "CONTROL_BUSY_BY_OTHER",
                "message": (
                    "上一个控制端正在操控，请先在上一个掌机上手动取消操控或"
                    "断连后再连接"),
                "owner": {},
                "takeover": None,
            })
            return
        from_app = self._owner_view(session)
        req = {
            "requestId": secrets.token_hex(8),
            "fromSession": session,
            "toSession": owner_session,
            "fromAppKeyId": from_app.get("appKeyId", ""),
            "fromDeviceName": from_app.get("deviceName", ""),
            "expiresAt": self._now() + self._takeover_timeout_s,
        }
        sent = await self._send(owner_session, self._takeover_request_payload(req))
        if not sent:
            await ws.send_json({
                "type": "error",
                "code": "CONTROL_BUSY",
                "reason": "CONTROL_BUSY_BY_OTHER",
                "message": (
                    "上一个控制端正在操控，请先在上一个掌机上手动取消操控或"
                    "断连后再连接"),
                "owner": owner_app,
                "takeover": None,
            })
            return
        self._takeover = req
        await self._notify_busy_owner(ws, session, owner_session, owner_app, req)

    async def dispatch(self, session, token, env):
        """Scope-check `token`, then route one Envelope to the handler or the lease."""
        body = env.WhichOneof("body")
        if body in ("skill_execute", "skill_abort"):
            # Skill requests return SkillCommandResult with their own error
            # codes (including control-scope / lease denials), so they are
            # verified inside the skill service instead of raising JSON errors.
            if self._skill_service is None:
                return []
            return await self._skill_service.handle(session, token, env)
        scope = "read" if body == "query" else "admin" if body == "reset" else "control"
        self._access.verify(token, scope)
        if body == "query":
            return await self._handler.handle(env)
        if body == "policy_command" and env.policy_command.action == commands_pb2.PolicyCommand.ACTION_START:
            # Starting inference is not motion input: a pad that lost the lease
            # (idle, or a gamepad took over) must still be able to recover it.
            # A latched software stop is different: it means the operator
            # stopped the robot on purpose and must clear it first.
            self._access.verify(token, "control")
            if self._lease.stopped:
                raise ControlError("CONTROL_STOPPED",
                                   "software stop latched; send stop clear first")
            return await self._handler.handle(env)
        if body == "policy_command" and env.policy_command.action == commands_pb2.PolicyCommand.ACTION_STOP:
            try:
                await self._lease.stop()
                state = responses_pb2.PolicyResponse.STATE_STOPPED
            except ControlError as exc:
                logger.warning("policy stop failed: %s", exc)
                state = responses_pb2.PolicyResponse.STATE_FAIL
            response = Envelope()
            response.header.timestamp_ms = now_ms()
            response.policy_response.CopyFrom(
                self._handler._policy_response(env.policy_command.name, state))
            return [response]
        if body == "stop":
            request_id = env.stop.request_id or secrets.token_hex(8)
            response = Envelope()
            response.header.timestamp_ms = now_ms()
            response.stop_ack.request_id = request_id
            response.stop_ack.confirmed_at_ms = now_ms()
            # rp_server can confirm the software stop only. Motor power-off and
            # a physical E-stop are separate states; report them as unknown
            # until a verified source exists.
            response.stop_ack.motor_state = "unknown"
            response.stop_ack.estop_state = "unknown"
            if env.stop.status == "clear":
                await self._lease.clear_stop()
                response.stop_ack.status = "cleared"
                response.stop_ack.state = auth_pb2.StopAck.STATE_STOPPED
                response.stop_ack.confirmed = True
                response.stop_ack.software_stopped = False
                response.stop_ack.reason = "software stop latch cleared"
            else:
                try:
                    await self._lease.stop(latch=True)
                    self._holders.discard(session)
                    response.stop_ack.status = "stopped"
                    response.stop_ack.state = auth_pb2.StopAck.STATE_STOPPED
                    response.stop_ack.confirmed = True
                    response.stop_ack.software_stopped = True
                    response.stop_ack.reason = (
                        "software stop confirmed; motor/e-stop state not verified")
                except ControlError as exc:
                    response.stop_ack.status = "failed"
                    response.stop_ack.state = auth_pb2.StopAck.STATE_FAILED
                    response.stop_ack.confirmed = False
                    response.stop_ack.software_stopped = False
                    response.stop_ack.reason = str(exc)
            return [response]
        suppress = None
        if self._skill_service is not None:
            suppress = self._skill_service.has_active_skill
        return await self._lease.dispatch(session, env,
                                          lambda: self._access.verify(token, scope),
                                          suppress=suppress)

    async def lease_message(self, ws, session, token, msg):
        """JSON heartbeat / lease.acquire / lease.release; False for anything else."""
        kind = msg.get("type")
        if kind == "heartbeat":
            self._access.verify(token, "read")
            await self._lease.heartbeat(session)
            await self._expire_takeover()
            await ws.send_json({"type": "heartbeat", "timestamp": now_ms()})
        elif kind == "lease.acquire":
            self._access.verify(token, "control")
            await self._expire_takeover()
            try:
                result = await self._lease.acquire(
                    session, lambda: self._access.verify(token, "control"))
            except ControlError as exc:
                if exc.code == "CONTROL_BUSY" and self._lease.owner not in (None, session):
                    await self._handle_busy_acquire(ws, session)
                    return True
                raise
            self._holders.add(session)
            await self._cancel_takeover_from(session, "cancelled",
                                             "请求方已获得控制权")
            await ws.send_json(result)
        elif kind == "lease.release":
            self._access.verify(token, "control")
            was_owner = self._lease.owner == session
            result = await self._lease.release(session)
            self._holders.discard(session)
            if was_owner:
                response = dict(result)
                response["reason"] = "manual_release"
                await ws.send_json(response)
                await self._owner_released(session, "manual_release")
            else:
                await ws.send_json(result)
            await self._cancel_takeover_from(session, "cancelled",
                                             "接管请求已取消")
        else:
            return False
        return True

    async def takeover_message(self, ws, session, token, msg):
        """JSON takeover_response from the current control owner; False if not one."""
        if msg.get("type") != "takeover_response":
            return False
        self._access.verify(token, "control")
        request_id = str(msg.get("request_id", "") or "").strip()
        raw = msg.get("accept")
        if isinstance(raw, str):
            accept = raw.strip().lower() in ("1", "true", "yes", "accept")
        else:
            accept = bool(raw)
        await self._expire_takeover()
        req = self._takeover
        if req is None or not request_id or request_id != req["requestId"]:
            await ws.send_json({
                "type": "error", "code": "TAKEOVER_REQUEST_INVALID",
                "request_id": request_id,
                "message": "takeover request is missing, expired or already handled",
            })
            return True
        if self._lease.owner != session or req["toSession"] != session:
            await ws.send_json({
                "type": "error", "code": "TAKEOVER_NOT_ALLOWED",
                "request_id": request_id,
                "message": "only the current control owner may answer a takeover request",
            })
            return True
        self._takeover = None
        if accept:
            # Hand control over without stopping inference or clearing a
            # latched software stop: reuse the normal release path.
            await self._lease.release(session, "takeover")
            self._holders.discard(session)
            lease_msg = dict(self._lease.status("released"))
            lease_msg["reason"] = "takeover_accepted"
            lease_msg["request_id"] = request_id
            await self._send(session, lease_msg)
            await self._send(session, {
                "type": "takeover_result", "request_id": request_id,
                "status": "accepted",
                "message": "已确认让出控制权，下一个掌机可以接管",
            })
            await self._send(req["fromSession"], {
                "type": "takeover_result", "request_id": request_id,
                "status": "accepted",
                "message": "上一个掌机已确认释放控制权，现在可以接管",
            })
            logger.info("control takeover accepted: from=%s to=%s",
                        req["fromSession"][:8], session[:8],
                        extra={"event_type": "lease"})
        else:
            await self._send(session, {
                "type": "takeover_result", "request_id": request_id,
                "status": "rejected",
                "message": "已拒绝接管请求，你仍持有控制权",
            })
            await self._send(req["fromSession"], {
                "type": "takeover_result", "request_id": request_id,
                "status": "rejected",
                "message": "上一个掌机拒绝了接管请求，你未获得控制权；请先在上一个掌机上手动取消操控或断连后再试",
            })
            logger.info("control takeover rejected: from=%s by=%s",
                        req["fromSession"][:8], session[:8],
                        extra={"event_type": "lease"})
        return True

    async def skill_action_message(self, ws, session, token, msg):
        """JSON skill_action plus its two-phase ack; False if msg is not one."""
        if msg.get("type") != "skill_action":
            return False
        await self.dispatch(session, token, skill_envelope(msg))
        request_id = str(msg.get("request_id", ""))
        await ws.send_json({"type": "skill_action_ack_received",
                            "request_id": request_id, "timestamp": now_ms()})
        # There is no skill executor yet: never claim physical completion.
        logger.info("skill action unsupported: request=%s", request_id,
                    extra={"event_type": "skill"})
        await ws.send_json({"type": "skill_action_ack_completed",
                            "request_id": request_id, "status": "unsupported",
                            "execution_time_ms": 0, "timestamp": now_ms()})
        return True

    async def stop_message(self, ws, session, token, msg):
        """JSON software stop request/clear; False if msg is not a stop message."""
        if msg.get("type") != "stop":
            return False
        status = str(msg.get("status", ""))
        request_id = str(msg.get("request_id", "") or secrets.token_hex(8))
        if status == "request":
            self._access.verify(token, "control")
            try:
                await self._lease.stop(latch=True)
                self._holders.discard(session)
                await ws.send_json({
                    "type": "stop", "status": "stopped",
                    "request_id": request_id, "state": "STOPPED",
                    "confirmed": True,
                    "reason": "process exited and stop confirmed",
                    "timestamp": now_ms()})
            except ControlError as exc:
                await ws.send_json({
                    "type": "stop", "status": "failed",
                    "request_id": request_id, "state": "FAIL",
                    "confirmed": False, "reason": str(exc),
                    "timestamp": now_ms()})
        elif status == "clear":
            self._access.verify(token, "control")
            await self._lease.clear_stop()
            await ws.send_json({"type": "stop", "status": "cleared",
                                "request_id": request_id,
                                "state": "STOPPED", "confirmed": True,
                                "reason": "software stop latch cleared",
                                "timestamp": now_ms()})
        return True

    async def watchdog(self, ws, session, token_getter):
        """Expire the lease, tell the client when it lost it, and close the
        socket once the session token stops verifying."""
        while True:
            await asyncio.sleep(0.05)
            token = token_getter()
            try:
                self._access.verify(token, "read")
                await self._expire_takeover()
                if self._lease.owner == session:
                    self._access.verify(token, "control")
                    await self._lease.expire()
                    if self._lease.owner != session:
                        self._holders.discard(session)
                        expired = dict(self._lease.status("expired"))
                        expired["reason"] = "timeout"
                        await ws.send_json(expired)
                        await self._owner_released(session, "timeout")
                elif session in self._holders:
                    self._holders.discard(session)
                    await ws.send_json(self._lease.status("released"))
            except (AuthError, ControlError):
                was_owner = self._lease.owner == session
                try:
                    await self._lease.release(session, "credential-invalid")
                finally:
                    if was_owner:
                        await self._owner_released(session, "credential-invalid")
                    await ws.close(code=1008)
                return

    async def disconnect(self, session):
        """The connection is gone: give the lease back and forget the session."""
        was_owner = self._lease.owner == session
        await self._lease.release(session, "disconnect")
        self._holders.discard(session)
        await self._cancel_takeover_from(session, "cancelled",
                                         "接管请求方已断开")
        if was_owner:
            await self._owner_released(session, "disconnect")
        self._connections.pop(session, None)
