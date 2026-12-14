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

from ...auth.app_auth import AuthError
from ...protocol.codec import Envelope
from ...protocol.control_lease import ControlError
from ..json_gateway import skill_envelope
from .auth import now_ms

from roboparty.v1 import auth_pb2, commands_pb2, responses_pb2

logger = logging.getLogger("rp_server.transport")


class ControlSessions:
    """Lease bookkeeping and message handlers for every WebSocket session."""

    def __init__(self, *, handler, lease, access):
        self._handler = handler
        self._lease = lease
        self._access = access
        self._holders: set = set()

    async def dispatch(self, session, token, env):
        """Scope-check `token`, then route one Envelope to the handler or the lease."""
        body = env.WhichOneof("body")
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
        return await self._lease.dispatch(session, env,
                                          lambda: self._access.verify(token, scope))

    async def lease_message(self, ws, session, token, msg):
        """JSON heartbeat / lease.acquire / lease.release; False for anything else."""
        kind = msg.get("type")
        if kind == "heartbeat":
            self._access.verify(token, "read")
            await self._lease.heartbeat(session)
            await ws.send_json({"type": "heartbeat", "timestamp": now_ms()})
        elif kind in ("lease.acquire", "lease.release"):
            self._access.verify(token, "control")
            result = (await self._lease.acquire(session, lambda: self._access.verify(token, "control"))
                      if kind == "lease.acquire"
                      else await self._lease.release(session))
            if kind == "lease.acquire":
                self._holders.add(session)
            else:
                self._holders.discard(session)
            await ws.send_json(result)
        else:
            return False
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
                if self._lease.owner == session:
                    self._access.verify(token, "control")
                    await self._lease.expire()
                    if self._lease.owner != session:
                        self._holders.discard(session)
                        await ws.send_json(self._lease.status("expired"))
                elif session in self._holders:
                    self._holders.discard(session)
                    await ws.send_json(self._lease.status("released"))
            except (AuthError, ControlError):
                try:
                    await self._lease.release(session, "credential-invalid")
                finally:
                    await ws.close(code=1008)
                return

    async def disconnect(self, session):
        """The connection is gone: give the lease back and forget the session."""
        await self._lease.release(session, "disconnect")
        self._holders.discard(session)
