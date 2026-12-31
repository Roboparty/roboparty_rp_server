# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 mustaf-osman (https://github.com/mustaf-osman)
# Copyright (C) 2026 wentywenty (https://github.com/wentywenty)

"""Transport layer — FastAPI + WebSocket (protobuf) + Serial + Bluetooth + UDP."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .. import __version__
from ..auth.app_auth import AuthError
from .autostart import claim_boot
from .bootstrap import build_runtime
from .http import about as about_routes
from .http import pairing as pairing_routes
from .http import status as status_routes
from .http import tui as tui_routes
from .http import wifi as wifi_routes
from .ws import json_endpoint, proto_endpoint
from .ws.session import ControlSessions
from ..wifi import WifiService

logger = logging.getLogger("rp_server.transport")

# Paired-app JWTs shorter than this leave no room for 2/3 renewal + retries.
MIN_JWT_TTL_S = 60


def _missing_hardware(status: dict[str, bool], required: tuple[str, ...]) -> list[str]:
    return [name for name in required if not status.get(name, False)]


def create_app(config: dict) -> FastAPI:
    app = FastAPI(title="RoboParty RP Server", version=__version__)
    rt = build_runtime(config, min_jwt_ttl_s=MIN_JWT_TTL_S)
    app.state.pairing = rt.pairing
    app.state.leds = rt.leds
    app.state.control = rt.lease
    app.state.segment_recorder = rt.segment_recorder
    app.state.rp = rt.rp
    app.state.tui = rt.tui
    app.state.notices = rt.notices
    app.state.faults = rt.faults
    app.state.status = rt.status
    app.state.skills = rt.skills
    app.state.skill_state = rt.skill_state
    app.state.skill_events = rt.skill_events
    app.state.skill_service = rt.skill_service
    app.state.mode_service = rt.mode_service
    app.state.ros_bridge = rt.bridge
    app.state.route = rt.route
    app.state.board_about = rt.board_about
    wifi_cfg = config.get("wifi", {}) or {}
    app.state.wifi = WifiService(socket_path=wifi_cfg.get("priv_socket"))
    control_cfg = config.get("control", {}) or {}
    try:
        takeover_timeout_s = float(control_cfg.get("takeover_timeout_s", 15.0))
    except (TypeError, ValueError):
        takeover_timeout_s = 15.0
    if takeover_timeout_s <= 0:
        takeover_timeout_s = 15.0
    async def _resync_snapshots(_session):
        # Re-send current truth snapshots; stale/missing flags stay truthful.
        await rt.skill_state.check_stale()
        return [rt.status.snapshot(), rt.skill_state.snapshot(),
                rt.faults.snapshot_envelope()]

    sessions = ControlSessions(
        handler=rt.handler, lease=rt.lease, access=rt.access,
        pairing=rt.pairing, skill_service=rt.skill_service,
        mode_service=rt.mode_service,
        takeover_timeout_s=takeover_timeout_s,
        now=control_cfg.get("takeover_clock") or time.monotonic,
        resync=_resync_snapshots,
        protect_state=rt.skill_state.set_protect_state,
        faults=rt.faults)

    def hardware_ready() -> bool:
        rt.hardware_status["imu"] = rt.imu.ready
        return not _missing_hardware(rt.hardware_status, rt.required_hardware)

    @app.middleware("http")
    async def authorize_http(request: Request, call_next):
        path = request.url.path
        # Pairing keeps its own session/code and local-operator checks in
        # http/pairing.py; everything else needs a bearer token.
        public = {"/health", "/identity", "/public/about",
                  "/pair/session/start", "/pair/session/verify",
                  "/pair/session/replay", "/pair/session/cancel",
                  "/auth/challenge", "/auth/token",
                  "/pair/apps", "/pair/revoke"}
        if path not in public:
            if path == "/api/pairing/apps" or path.startswith("/api/pairing/apps/"):
                required = "read" if request.method in ("GET", "HEAD") else "control"
            elif path == "/api/wifi" or path.startswith("/api/wifi/"):
                required = "read" if request.method in ("GET", "HEAD") else "control"
            else:
                required = "read" if request.method in ("GET", "HEAD") else "admin"
            try:
                rt.access.verify(rt.access.bearer(request.headers.get("authorization")), required)
            except AuthError as exc:
                return JSONResponse({"error": {"code": exc.code, "message": str(exc)}},
                                    status_code=403 if exc.code == "FORBIDDEN" else 401)
        return await call_next(request)

    # --- lifespan ---
    @app.on_event("startup")
    async def on_startup():
        rt.hardware_status.update({
            "motors": rt.motors.init(config),
            "imu": rt.imu.init(config),
            "bms": rt.bms.init(config),
            "joy": rt.joy.init(),
        })
        await rt.miio.start()
        rt.hardware_status["miio"] = rt.miio.ready
        missing = _missing_hardware(rt.hardware_status, rt.required_hardware)
        if missing:
            message = f"required hardware unavailable: {', '.join(missing)}"
            if rt.hardware_cfg.get("fail_startup_if_unavailable", False):
                logger.critical(message)
                raise RuntimeError(message)
            logger.error("%s (service remains degraded)", message)
        elif rt.mock:
            logger.info("mock hardware backend ready: %s", ", ".join(rt.required_hardware),
                        extra={"event_type": "startup"})
        else:
            logger.info("required hardware ready: %s", ", ".join(rt.required_hardware))
        await rt.telemetry.start()
        await rt.bridge.start()
        app.state.fault_retry_task = asyncio.create_task(
            rt.faults.run_retry_loop(5.0), name="fault-retry")
        stale_tick_s = float((config.get("skill", {}) or {}).get("stale_tick_s", 0.1))
        app.state.skill_stale_task = asyncio.create_task(
            rt.skill_state.run_watchdog(stale_tick_s), name="skill-stale-watchdog")
        await rt.route.start()
        auto_policy = rt.default_policy
        # Once per boot only: a service restart (Restart=always) or a crash
        # loop must never re-initialise motors behind the operator's back.
        # /run is root-owned, and the unit runs as robo, so key off boot_id in
        # the service's own state directory instead.
        marker = rt.state_dir / ".autostart-boot"
        fallback = Path("/dev/shm/roboparty-rp-server.autostart")
        boot_id = ""
        try:
            boot_id = open("/proc/sys/kernel/random/boot_id", encoding="ascii").read().strip()
        except OSError:
            pass
        if auto_policy and claim_boot((marker, fallback), boot_id):
            async def _autostart():
                # Give the ROS graph a moment to settle after boot, then start
                # exactly once: a crash is reported and never auto-restarted.
                await asyncio.sleep(float(config.get("robot", {}).get(
                    "auto_start_delay_s", 5.0)))
                if rt.policy.running:
                    # Someone started it by hand during the delay; never
                    # replace a live instance.
                    return
                await rt.policy.start(auto_policy, auto=True)
            app.state.auto_start_task = asyncio.create_task(_autostart())
        if rt.serial_srv:
            await rt.serial_srv.start()
        if rt.bt_srv:
            await rt.bt_srv.start()
        if rt.udp_srv:
            await rt.udp_srv.start()
        if rt.can_joy_srv and not rt.mock:
            await rt.can_joy_srv.start()
        logger.info("rp_server ready mock=%s port_cfg=%s", rt.mock, config.get("server", {}),
                    extra={"event_type": "startup"})

    @app.on_event("shutdown")
    async def on_shutdown():
        task = getattr(app.state, "auto_start_task", None)
        if task is not None:
            task.cancel()
        stale_task = getattr(app.state, "skill_stale_task", None)
        if stale_task is not None:
            stale_task.cancel()
            await asyncio.gather(stale_task, return_exceptions=True)
        fault_retry = getattr(app.state, "fault_retry_task", None)
        if fault_retry is not None:
            fault_retry.cancel()
            await asyncio.gather(fault_retry, return_exceptions=True)
        await rt.route.stop()
        await rt.bridge.stop()
        try:
            # A normal service shutdown is not an operator "software stop
            # failed" fault (inference may already have exited).
            rt.lease.fault_cb = None
            await rt.lease.stop()
        except Exception as exc:
            # A policy that already died makes the stop unconfirmed; that must
            # not turn a normal shutdown into a traceback.
            logger.warning("control stop during shutdown: %s", exc)
        if rt.bt_srv:
            await rt.bt_srv.stop()
        if rt.udp_srv:
            rt.udp_srv.stop()
        if rt.can_joy_srv:
            await rt.can_joy_srv.stop()
        if rt.serial_srv:
            await rt.serial_srv.stop()
        await rt.telemetry.stop()
        try:
            await rt.leds.shutdown()
        except Exception as exc:
            logger.warning("LED shutdown cleanup failed: %s", exc)
        rt.segment_recorder.close()
        if rt.policy.running:
            await rt.policy.stop()
        try:
            rt.faults.close()
        except Exception as exc:
            logger.warning("fault store close failed: %s", exc)
        await rt.miio.stop()
        rt.joy.deinit()
        rt.imu.deinit()
        rt.bms.deinit()
        rt.motors.deinit()

    # --- routes ---
    status_routes.register(app, hardware_status=rt.hardware_status,
                           required_hardware=rt.required_hardware,
                           hardware_ready=hardware_ready,
                           miio=rt.miio, mock=rt.mock, developer_mode=rt.developer_mode,
                           policy=rt.policy, joy=rt.joy, telemetry=rt.telemetry,
                           motor_errors=rt.board_info.motor_errors,
                           notices=rt.notices, status=rt.status, lease=rt.lease,
                           default_policy=rt.default_policy, faults=rt.faults)
    about_routes.register(app, board_identity=rt.board_info.identity,
                          board_about=rt.board_about,
                          hardware_status=rt.hardware_status,
                          required_hardware=rt.required_hardware,
                          hardware_ready=hardware_ready)
    pairing_routes.register(app, pairing=rt.pairing,
                            board_identity=rt.board_info.identity,
                            tls_cfg=rt.tls_cfg, tls_spki=rt.tls_spki,
                            jwt_key=rt.jwt_key, jwt_ttl_s=rt.jwt_ttl_s,
                            software_sn_path=rt.software_sn_path,
                            lamp=rt.leds, notices=rt.notices, lease=rt.lease,
                            faults=rt.faults)
    tui_routes.register(app, tui=rt.tui)
    wifi_routes.register(app, wifi=app.state.wifi)
    json_endpoint.register(app, access=rt.access, pairing=rt.pairing, jwt_key=rt.jwt_key,
                           jwt_ttl_s=rt.jwt_ttl_s, telemetry=rt.telemetry,
                           sessions=sessions, notices=rt.notices)
    proto_endpoint.register(app, access=rt.access, pairing=rt.pairing, jwt_key=rt.jwt_key,
                            jwt_ttl_s=rt.jwt_ttl_s, telemetry=rt.telemetry,
                            sessions=sessions, hardware_ready=hardware_ready,
                            notices=rt.notices, status=rt.status, skills=rt.skills,
                            skill_state=rt.skill_state, faults=rt.faults)

    return app
