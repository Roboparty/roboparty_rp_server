# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 mustaf-osman (https://github.com/mustaf-osman)
# Copyright (C) 2026 wentywenty (https://github.com/wentywenty)

"""Build everything `create_app` needs from the config dict.

Config parsing and object construction live here so `create_app` can stay a
wiring step: build the runtime, attach `app.state`, add the HTTP middleware and
the lifespan hooks, then register the route modules. `min_jwt_ttl_s` is passed
in because the floor itself is a `ws_server` constant.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..auth.access import AccessPolicy
from ..auth.app_auth import DEFAULT_TTL
from ..auth.device_key import DEFAULT_PATH, identity_fields, load_or_create
from ..auth.pairing import PairingManager
from ..auth.tls import cert_spki_sha256
from ..drivers.bms import BMSDriver
from ..drivers.imu import IMUDriver
from ..drivers.imu_udp import UdpImuDriver
from ..drivers.joy import DisabledJoyDriver
from ..drivers.joy_udp import UdpJoyDriver
from ..drivers.leds import build_lamp_controller
from ..drivers.miio import MiioBackend, MockMiioBackend
from ..drivers.mock import (
    MockBmsDriver,
    MockImuDriver,
    MockJoyDriver,
    MockMotorsDriver,
    MockPolicyDriver,
)
from ..drivers.motors import MotorDriver
from ..drivers.policy import DEFAULT_LAUNCH_CMD, PolicyDriver, screen_instance_running
from ..drivers.ros_probe import service_ready_check
from ..monitors import TelemetryMonitor
from ..monitors.segment import SegmentRecorder
from ..protocol import INFERENCE_POLICY
from ..protocol.control_lease import ControlLease
from ..protocol.faults import FaultService, FaultStore
from ..policy_config import PolicyLimitReader
from ..protocol.handler import CommandHandler
from ..protocol.mode_service import ModeSwitchService
from ..protocol.notices import NoticeLog
from ..protocol.skill_events import SkillEventService
from ..protocol.skill_service import SkillService
from ..protocol.skill_state import SkillStateService
from ..protocol.skills import SkillCatalogService
from ..protocol.status import StatusService
from ..ros_bridge_client import RosBridgeClient, bridge_socket_path
from ..route import RouteArbiter
from ..state import AppState
from .board_about import BoardAbout
from .bt_server import BTServer
from .can_joy_listener import CANJoyListener
from .serial_server import SerialServer
from .tui_backend import TuiBackend
from .tui_info import BoardInfo
from .udp_listener import UDPJoyListener

logger = logging.getLogger("rp_server.transport")


@dataclass
class Runtime:
    """Every object `create_app` hands to the middleware, lifespan and routes."""

    mock: bool
    developer_mode: bool
    motors: Any
    imu: Any
    bms: Any
    miio: Any
    joy: Any
    policy: Any
    hardware_cfg: dict
    hardware_status: dict
    required_hardware: tuple
    segment_recorder: Any
    tui: Any
    board_info: BoardInfo
    pairing: Any
    leds: Any
    jwt_key: Any
    access: Any
    jwt_ttl_s: int
    tls_cfg: dict
    tls_spki: str
    software_sn_path: Path
    board_about: BoardAbout
    default_policy: str
    handler: Any
    lease: Any
    telemetry: Any
    rp: AppState
    serial_srv: Any
    bt_srv: Any
    udp_srv: Any
    can_joy_srv: Any
    notices: Any
    faults: Any
    status: Any
    skills: Any
    skill_state: Any
    skill_events: Any
    skill_service: Any
    mode_service: Any
    bridge: Any
    route: Any
    state_dir: Any


def build_runtime(config: dict, *, min_jwt_ttl_s: int) -> Runtime:
    # UDP and Bluetooth still bypass the control lease. Serial is enabled
    # explicitly and uses LeaseCommand/ControlLease like WebSocket clients.
    transports = config.get("transports", {})
    unsupported = [name for name in ("udp", "bluetooth") if transports.get(name)]
    if config.get("can_gamepad", {}).get("enabled"):
        unsupported.append("can_gamepad")
    if unsupported:
        raise ValueError("Unleased control transports must be disabled: " + ", ".join(unsupported))

    mock = bool(config.get("server", {}).get("mock")) or os.environ.get("RP_MOCK", "") in ("1", "true", "TRUE")
    if mock:
        config.setdefault("server", {})["mock"] = True
        logger.warning("running in MOCK mode (synthetic telemetry, no hardware pybind)",
                       extra={"event_type": "startup"})

    virtual_joy_env = os.environ.get("RP_VIRTUAL_JOY")
    if virtual_joy_env is None:
        virtual_joy = bool(config.get("server", {}).get("virtual_joy", True))
    else:
        virtual_joy = virtual_joy_env.strip().lower() in ("1", "true", "yes", "on")
    if not virtual_joy:
        logger.warning("virtual joystick disabled by config/env",
                       extra={"event_type": "startup"})

    # Mutable state belongs to the service user, never to the /opt install tree.
    log_dir_path = Path(config.get("logging", {}).get("dir", "logs"))
    # RP_STATE_DIR 先于 systemd 的 STATE_DIRECTORY：unit 里恒有值，否则覆盖点形同虚设。
    state_env = os.environ.get("RP_STATE_DIR") or os.environ.get("STATE_DIRECTORY")
    if state_env:
        state_dir = Path(state_env)
    elif log_dir_path.is_absolute():
        state_dir = log_dir_path.parent
    else:
        state_dir = Path.cwd()
    # Old notices are ephemeral only: events.json persistence is retired.
    notices = NoticeLog()
    fault_cfg = config.get("fault", {}) or {}
    fault_store = FaultStore(
        state_dir / "rp_server.sqlite3",
        retention_days=int(fault_cfg.get("retention_days", 30)),
        max_rows=int(fault_cfg.get("max_rows", 10000)),
    )
    faults = FaultService(fault_store)
    status = StatusService(notices=notices)
    skills = SkillCatalogService()
    skill_cfg = config.get("skill", {}) or {}
    skill_state = SkillStateService(
        catalog=skills,
        clock=skill_cfg.get("clock") or time.monotonic,
        stale_timeout_s=float(skill_cfg.get("stale_timeout_s", 1.0)),
    )
    skill_state.set_protect_callback(faults.on_protect_state)
    skill_events = SkillEventService()

    async def _bridge_connected() -> None:
        await skill_state.set_bridge_available(True)
        # A reconnecting pad/bridge must refresh the pad even when the stored
        # snapshots happen to be unchanged.
        await skills.republish()
        await skill_state.republish()

    async def _bridge_disconnected() -> None:
        await skill_state.set_bridge_available(False)

    async def _bridge_catalog(entries) -> None:
        # Every /policy_catalog message from the robot (initial load or
        # inference restart) refreshes connected pads even if entries match.
        changed = await skills.update_catalog(entries, force=True)
        if changed:
            # The allowed set changed; re-project state so filtered fields
            # (selected/active/executable) stay consistent with the catalog.
            await skill_state.republish()

    async def _bridge_event(raw) -> None:
        await skill_events.handle(raw)
        try:
            await faults.on_robot_event(raw)
        except Exception as exc:
            logger.warning("robot event fault hook failed: %s", exc)
        # Robot error/protection events drive the protection fallback state
        # (protecting -> disabled / protect_failed / unknown via stale).
        await skill_state.on_robot_event(raw)

    bridge = RosBridgeClient(
        bridge_socket_path(config),
        on_catalog=_bridge_catalog,
        on_status=skill_state.update_status,
        on_event=_bridge_event,
        on_connected=_bridge_connected,
        on_disconnected=_bridge_disconnected,
        reconnect_delay=float(skill_cfg.get("reconnect_delay_s", 1.0)),
    )

    # --- drivers ---
    imu_source = config.get("telemetry", {}).get("imu_source", "ros")
    if mock:
        motors = MockMotorsDriver()
        imu = MockImuDriver()
        bms = MockBmsDriver()
        miio = MockMiioBackend()
        joy = MockJoyDriver()
    else:
        motors = MotorDriver()
        if imu_source not in ("ros", "hardware"):
            raise ValueError("telemetry.imu_source must be ros or hardware")
        imu = IMUDriver() if imu_source == "hardware" else UdpImuDriver()
        bms = BMSDriver()
        miio = MiioBackend(config)
        joy = UdpJoyDriver() if virtual_joy else DisabledJoyDriver()
    robot_cfg = config.get("robot", {})
    default_policy = INFERENCE_POLICY
    policy_config_dir = (
        os.environ.get("RP_POLICY_CONFIG_DIR")
        or robot_cfg.get("policy_config_dir")
        or ""
    )
    if not policy_config_dir:
        robot_config_path = str(config.get("_robot_config_path") or "")
        if robot_config_path:
            policy_config_dir = str(Path(robot_config_path).parent / "configs")
    policy_limit_reader = PolicyLimitReader(
        policy_config_dir,
        suite_provider=lambda: INFERENCE_POLICY,
    )
    ready_service = str(robot_cfg.get("ready_service", "start_inference"))
    ready_timeout_s = float(robot_cfg.get("ready_timeout_s", 45.0))
    control_lock = robot_cfg.get("control_lock", "/dev/shm/roboparty-control.lock")
    dev_env = os.environ.get("RP_DEVELOPER_MODE")
    developer_mode = (
        dev_env.lower() in ("1", "true", "yes")
        if dev_env is not None
        else bool(robot_cfg.get("developer_mode", False))
    )
    if developer_mode:
        logger.warning("DEVELOPER MODE enabled: control lock is bypassed",
                       extra={"event_type": "startup"})
    log_dir = config.get("logging", {}).get("dir", "logs")
    seg_cfg = config.get("segments", {}) or {}
    segment_recorder = SegmentRecorder(
        seg_cfg.get("dir") or os.path.join(log_dir, "segments"),
        pre_window_s=seg_cfg.get("pre_window_s", 5.0),
        post_window_s=seg_cfg.get("post_window_s", 5.0),
        buffer_s=seg_cfg.get("buffer_s", 10.0),
        enabled=seg_cfg.get("enabled", True),
    )
    async def _policy_status() -> None:
        current = policy
        state = current.state
        if state == "FAIL" and current.exited_unexpectedly:
            state = "EXITED"
        # RUNNING 只说明进程活着；就绪服务失联时靠这个字段让掌机别说"运行中"。
        fields = {} if not current.probe_lost else {"inference_ready": "false"}
        await status.set_inference(state, policy=current.name or "",
                                   pid=current.pid,
                                   started_at_ms=current.started_at_ms,
                                   auto_started=current.auto_started,
                                   fields=fields)

    async def _policy_notice(code, *, severity="info", fields=None) -> None:
        try:
            await faults.on_policy_notice(code, fields=fields or {})
        except Exception as exc:
            logger.warning("inference fault hook failed: %s", exc)
        await notices.emit(code, severity=severity, fields=fields or {})

    if mock:
        policy = MockPolicyDriver(default_policy=default_policy)
    else:
        policy = PolicyDriver(
            robot_cfg.get("launch_cmd", DEFAULT_LAUNCH_CMD),
            ready_check=service_ready_check(ready_service),
            ready_timeout_s=ready_timeout_s,
            lock_path=control_lock,
            log_path=os.path.join(log_dir, "policy.log"),
            lifecycle_cb=segment_recorder.on_lifecycle,
            developer_mode=developer_mode,
            instance_check=screen_instance_running,
            notice_cb=_policy_notice,
            status_cb=_policy_status,
            default_policy=default_policy,
        )
    skill_state.set_policy_limits_provider(policy_limit_reader.limits)
    hardware_cfg = config.get("hardware", {})
    required_hardware = tuple(hardware_cfg.get("required", ("motors", "imu")))
    if not mock and imu_source == "ros":
        required_hardware = tuple(name for name in required_hardware if name != "imu")
    hardware_status = {
        "motors": mock,
        "imu": mock,
        "bms": mock,
        "miio": mock,
        "joy": mock,
    }

    # --- board-management backend (robopi-tui JSON-RPC) ---
    tui_cfg = config.get("tui", {})
    tui = TuiBackend(tui_cfg)
    identity_cfg = config.get("identity", {})
    pairing_cfg = config.get("pairing", {})
    device_identity = identity_fields(identity_cfg)
    software_sn_path = Path(identity_cfg.get("software_sn") or "/etc/roboparty/robot-sn")
    try:
        faults.set_robot_id(software_sn_path.read_text(encoding="utf-8").strip())
    except (OSError, UnicodeError):
        pass
    board_about = BoardAbout(
        config=config,
        software_sn_path=software_sn_path,
        product_path=Path(identity_cfg.get("product_json") or "/etc/roboparty/product.json"),
    )
    try:
        pair_ttl = int(pairing_cfg.get("code_ttl_s", 120) or 120)
    except (TypeError, ValueError):
        logger.warning("Ignoring invalid pairing.code_ttl_s=%r", pairing_cfg.get("code_ttl_s"))
        pair_ttl = 120
    if pair_ttl <= 0:
        pair_ttl = 120
    pairing_extra = {}
    for cfg_key, arg_key, default in (
            ("max_failures", "max_failures", 6),
            ("block_seconds", "block_seconds", 7200)):
        raw = pairing_cfg.get(cfg_key, default)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            logger.warning("Ignoring invalid pairing.%s=%r", cfg_key, raw)
            value = default
        pairing_extra[arg_key] = value if value > 0 else default
    pairing = PairingManager(
        identity_cfg.get("apps_path") or "/etc/rp-server/auth/apps.json",
        ttl=pair_ttl,
        now=pairing_cfg.get("clock") or time.time,
        single_owner=bool(pairing_cfg.get("single_owner", False)),
        preserve_admin=bool(pairing_cfg.get("preserve_admin", True)),
        color_rng=pairing_cfg.get("color_rng"),
        state_path=pairing_cfg.get("state_path"),
        audit_path=pairing_cfg.get("audit_path"),
        **pairing_extra,
    )
    leds = build_lamp_controller(config)
    try:
        jwt_key = load_or_create(Path(identity_cfg.get("device_key") or os.environ.get("RP_DEVICE_KEY") or DEFAULT_PATH))
    except Exception as exc:
        logger.warning("JWT signing key unavailable: %s", exc)
        jwt_key = None
    auth_cfg = config.get("auth", {})
    access = AccessPolicy(jwt_key, pairing, os.environ.get("RP_SERVICE_TOKEN", ""),
                          auth_cfg.get("service_scopes", ["read", "control", "admin"]))
    raw_ttl = auth_cfg.get("token_ttl_s", DEFAULT_TTL)
    try:
        jwt_ttl_s = int(raw_ttl)
    except (TypeError, ValueError):
        logger.warning("Ignoring invalid auth.token_ttl_s=%r", raw_ttl)
        jwt_ttl_s = DEFAULT_TTL
    env_ttl = os.environ.get("RP_JWT_TTL")
    if env_ttl:
        try:
            jwt_ttl_s = int(env_ttl)
        except ValueError:
            logger.warning("Ignoring invalid RP_JWT_TTL=%r", env_ttl)
    if jwt_ttl_s <= 0:
        logger.warning("Ignoring non-positive JWT TTL %ss, using %ss", jwt_ttl_s, DEFAULT_TTL)
        jwt_ttl_s = DEFAULT_TTL
    if jwt_ttl_s < min_jwt_ttl_s:
        logger.warning("JWT TTL %ss is below the %ss minimum, using %ss",
                       jwt_ttl_s, min_jwt_ttl_s, min_jwt_ttl_s)
        jwt_ttl_s = min_jwt_ttl_s

    tls_cfg = config.get("tls", {})
    tls_spki = cert_spki_sha256(tls_cfg.get("certfile") or "")
    board_info = BoardInfo(
        tui=tui,
        motors=motors,
        mock=mock,
        device_identity=device_identity,
        tls_cfg=tls_cfg,
        tls_spki=tls_spki,
        motor_cache_s=float(tui_cfg.get("motor_cache_s", 2.0)),
        identity_cache_s=float(tui_cfg.get("identity_cache_s", 60.0)),
        extra_features=("pair-color-v1",) if leds.available else (),
    )

    # --- protocol ---
    handler = CommandHandler(motors, imu, bms, joy, policy,
                             motor_errors=board_info.motor_errors,
                             default_policy=default_policy)
    control_cfg = config.get("control", {})
    lease = ControlLease(handler, float(control_cfg.get("lease_ttl_s", 3.0)),
                         float(control_cfg.get("input_timeout_s", 0.5)),
                         blocked=lambda: status.gamepad_present,
                         fault_cb=faults.on_stop_failed)
    # Expose control stop latch/fault truth in every RobotStatus snapshot; never
    # hide a latched software stop or a failed stop behind a normal status.
    status.set_extra_fields_provider(lambda: {
        "control_stop_latched": "1" if lease.stopped else "0",
        "control_stop_fault": "1" if getattr(lease, "fault", False) else "0",
    })
    # 急停闩锁由 lease 持有；挂到驱动上，三个启动入口就都走同一条检查。
    policy.start_blocked = lambda: lease.stopped

    # --- monitors ---
    # Mock drivers already provide synthetic samples, so the monitor reads the
    # normal driver path instead of generating a second set of fake values.
    async def _fault_observe(env) -> None:
        if env.WhichOneof("body") == "battery":
            await faults.on_battery(env.battery.soc)

    telemetry = TelemetryMonitor(imu, bms, motors, config, mock=False,
                                 recorder=segment_recorder,
                                 observer=_fault_observe,
                                 on_motor_states=faults.on_motor_states)
    faults.attach(telemetry.broadcast)
    notices.attach(telemetry.broadcast)
    status.attach(telemetry.broadcast)
    skills.attach(telemetry.broadcast)
    skill_state.attach(telemetry.broadcast)
    skill_events.attach(telemetry.broadcast)
    route = RouteArbiter(status=status, notice_log=notices, lease=lease,
                         config=config.get("route", {}), faults=faults)
    skill_lock = asyncio.Lock()
    skill_service = SkillService(
        access=access,
        bridge=bridge,
        catalog=skills,
        state=skill_state,
        lease=lease,
        route_provider=lambda: route.route,
        status_route_provider=lambda: status.route,
        clock=skill_cfg.get("clock") or time.monotonic,
        rpc_timeout_s=float(skill_cfg.get("rpc_timeout_s", 3.0)),
        assumed_active_ttl_s=float(skill_cfg.get("assumed_active_ttl_s", 1.0)),
        lock=skill_lock,
    )
    mode_service = ModeSwitchService(
        access=access,
        bridge=bridge,
        catalog=skills,
        state=skill_state,
        lease=lease,
        route_provider=lambda: route.route,
        status_route_provider=lambda: status.route,
        clock=skill_cfg.get("clock") or time.monotonic,
        rpc_timeout_s=float(skill_cfg.get("rpc_timeout_s", 3.0)),
        lock=skill_lock,
    )

    rp = AppState(
        config=config,
        hardware_status=hardware_status,
        required_hardware=required_hardware,
        motors=motors,
        imu=imu,
        bms=bms,
        miio=miio,
        joy=joy,
        policy=policy,
        handler=handler,
        telemetry=telemetry,
        mock=mock,
    )

    # --- transports ---
    transports_enabled = config.get("transports", {"ws": True, "serial": False, "bluetooth": False})

    scfg = config.get("serial", {})
    serial_srv = SerialServer(
        scfg.get("port", "/dev/ttyAMA0"),
        scfg.get("baudrate", 115200),
        handler,
        lease,
    ) if transports_enabled.get("serial") else None

    bcfg = config.get("bluetooth", {})
    bt_srv = BTServer(handler, channel=bcfg.get("channel", 1)) \
        if transports_enabled.get("bluetooth") else None

    ucfg = config.get("udp", {})
    auth_cfg = ucfg.get("auth", {})
    udp_srv = UDPJoyListener(
        handler,
        host=ucfg.get("host", "0.0.0.0"),
        port=ucfg.get("port", 9000),
        secret_key=auth_cfg.get("secret_key", ""),
        token_ttl=auth_cfg.get("token_ttl", 3600),
        session_timeout=ucfg.get("session_timeout", 10),
        telemetry=telemetry,
    ) if transports_enabled.get("udp") else None

    can_joy_cfg = config.get("can_gamepad", {})
    can_joy_payloads = can_joy_cfg.get("payloads")
    if can_joy_payloads is None:
        if "payload" in can_joy_cfg:
            can_joy_payloads = [can_joy_cfg["payload"]]
        else:
            can_joy_payloads = ["010001AA00000000", "010001AA00000001"]
    can_joy_srv = CANJoyListener(
        handler,
        interface=can_joy_cfg.get("interface", "can_top"),
        can_id=int(can_joy_cfg.get("can_id", 0x003)),
        payloads=tuple(bytes.fromhex(payload) for payload in can_joy_payloads),
        click_ms=int(can_joy_cfg.get("click_ms", 50)),
    ) if can_joy_cfg.get("enabled", False) else None

    return Runtime(
        mock=mock,
        developer_mode=developer_mode,
        motors=motors,
        imu=imu,
        bms=bms,
        miio=miio,
        joy=joy,
        policy=policy,
        hardware_cfg=hardware_cfg,
        hardware_status=hardware_status,
        required_hardware=required_hardware,
        segment_recorder=segment_recorder,
        tui=tui,
        board_info=board_info,
        pairing=pairing,
        leds=leds,
        jwt_key=jwt_key,
        access=access,
        jwt_ttl_s=jwt_ttl_s,
        tls_cfg=tls_cfg,
        tls_spki=tls_spki,
        software_sn_path=software_sn_path,
        board_about=board_about,
        default_policy=default_policy,
        handler=handler,
        lease=lease,
        telemetry=telemetry,
        rp=rp,
        serial_srv=serial_srv,
        bt_srv=bt_srv,
        udp_srv=udp_srv,
        can_joy_srv=can_joy_srv,
        notices=notices,
        faults=faults,
        status=status,
        skills=skills,
        skill_state=skill_state,
        skill_events=skill_events,
        skill_service=skill_service,
        mode_service=mode_service,
        bridge=bridge,
        route=route,
        state_dir=state_dir,
    )
