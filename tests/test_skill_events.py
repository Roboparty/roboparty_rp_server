# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Skill event filtering, stale detection and bridge reconnect/catalog refresh."""

import asyncio
import base64
import json
import time
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from rp_server.auth.device_key import load_or_create
from rp_server.protocol.codec import Envelope
from rp_server.protocol.skill_events import (
    SKILL_EVENT_OPERATIONS,
    SkillEventService,
    encode_skill_event,
)
from rp_server.protocol.skill_state import SkillStateService
from rp_server.protocol.skills import SkillCatalogService
from rp_server.ros_bridge import UnixLineBridge, encode_event
from rp_server.ros_bridge_client import RosBridgeClient
from rp_server.transport.ws_server import create_app

TTL_S = 5


def _event(**overrides):
    values = dict(
        stamp=SimpleNamespace(sec=5, nanosec=250_000_000),
        operation="play_selected",
        outcome="failed",
        final_result=True,
        code=2,
        message="busy",
        state="inference",
        joints=["left_hip"],
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _raw_event(**overrides):
    payload = {
        "type": "event",
        "operation": "play_selected",
        "outcome": "timeout",
        "final_result": True,
        "code": 6,
        "message": "play timed out",
        "state": "inference",
        "timestamp_ms": 1234,
        "joints": [],
    }
    payload.update(overrides)
    return payload


def _raw_status(**overrides):
    payload = {
        "type": "status",
        "timestamp_ms": 1000,
        "state": "inference",
        "resetting": False,
        "active_policy": "default",
        "active_entry": "",
        "selected_entry": "wave/motion/wave",
        "switch_pending": False,
        "playback_progress": 0.0,
        "executable_entries": ["wave/motion/wave", "dance0/motion/dance0"],
        "can_return": False,
    }
    payload.update(overrides)
    return payload


def test_skill_event_mapping_filters_operations_and_never_invents_request_id():
    assert SKILL_EVENT_OPERATIONS == {
        "select_policy", "play_selected", "return_to_initial"}

    mapped = encode_skill_event(_raw_event())
    assert mapped.operation == "play_selected"
    assert mapped.outcome == "timeout"
    assert mapped.final_result is True
    assert mapped.code == 6
    assert mapped.message == "play timed out"
    assert mapped.state == "inference"
    assert mapped.timestamp_ms == 1234
    names = [field.name for field in mapped.DESCRIPTOR.fields]
    assert "request_id" not in names

    # Non-skill operations and malformed payloads are ignored.
    assert encode_skill_event(_raw_event(operation="reset_joints")) is None
    assert encode_skill_event(_raw_event(operation="clear_errors")) is None
    assert encode_skill_event(_raw_event(operation="")) is None
    assert encode_skill_event("bad") is None


@pytest.mark.asyncio
async def test_skill_event_service_broadcasts_only_filtered_events():
    broadcasts = []

    async def broadcast(env):
        broadcasts.append(env)

    service = SkillEventService(broadcast=broadcast)
    assert await service.handle(_raw_event(operation="play_selected")) is True
    assert len(broadcasts) == 1
    assert broadcasts[0].WhichOneof("body") == "skill_event"
    assert broadcasts[0].skill_event.operation == "play_selected"
    assert broadcasts[0].skill_event.code == 6

    for operation in ("reset_joints", "set_zeros", "select_policy_other"):
        assert await service.handle(_raw_event(operation=operation)) is False
    assert await service.handle("bad") is False
    assert len(broadcasts) == 1

    for operation in ("select_policy", "return_to_initial"):
        assert await service.handle(_raw_event(operation=operation)) is True
    assert [env.skill_event.operation for env in broadcasts] == [
        "play_selected", "select_policy", "return_to_initial"]


@pytest.mark.asyncio
async def test_skill_state_stale_timeout_and_bridge_loss_with_injected_clock():
    now = [100.0]
    broadcasts = []

    async def broadcast(env):
        broadcasts.append(env)

    catalog = SkillCatalogService()
    await catalog.update_catalog([
        {"id": "wave/motion/wave", "kind": "motion"},
        {"id": "dance0/motion/dance0", "kind": "motion"},
    ])
    service = SkillStateService(catalog=catalog, broadcast=broadcast,
                                clock=lambda: now[0], stale_timeout_s=1.0)

    await service.update_status(_raw_status())
    assert service.stale is False
    assert broadcasts[-1].skill_state.stale is False

    # 5 missed 5 Hz heartbeats: still fresh just before 1 s, stale at 1 s.
    now[0] = 100.9
    assert await service.check_stale() is False
    assert service.stale is False
    now[0] = 101.0
    assert await service.check_stale() is True
    assert service.stale is True
    assert broadcasts[-1].skill_state.stale is True
    # Stale transition is broadcast once, not on every watchdog tick.
    count = len(broadcasts)
    assert await service.check_stale() is False
    assert len(broadcasts) == count

    # Replayed bridge snapshots still update the visible snapshot and broadcast,
    # but cannot refresh the heartbeat clock or clear stale.
    now[0] = 101.05
    await service.update_status(_raw_status(playback_progress=0.25,
                                            replayed=True))
    assert service.stale is True
    assert service.last_received_at == 100.0
    assert broadcasts[-1].skill_state.stale is True
    assert broadcasts[-1].skill_state.playback_progress == pytest.approx(0.25)

    # A fresh live robot snapshot clears stale and is broadcast immediately.
    now[0] = 101.5
    await service.update_status(_raw_status(playback_progress=0.5))
    assert service.stale is False
    assert service.last_received_at == 101.5
    assert broadcasts[-1].skill_state.stale is False

    # Losing the bridge marks stale; reconnecting waits for a live status.
    assert await service.set_bridge_available(False) is True
    assert service.stale is True
    assert broadcasts[-1].skill_state.stale is True
    assert await service.set_bridge_available(True) is False
    assert service.stale is True
    await service.update_status(_raw_status(replayed=True))
    assert service.stale is True
    assert broadcasts[-1].skill_state.stale is True
    await service.update_status(_raw_status())
    assert service.stale is False


@pytest.mark.asyncio
async def test_replay_only_status_expires_stale_without_live_heartbeat():
    now = [10.0]
    broadcasts = []

    async def broadcast(env):
        broadcasts.append(env)

    service = SkillStateService(catalog=SkillCatalogService(),
                                broadcast=broadcast, clock=lambda: now[0],
                                stale_timeout_s=1.0)
    await service.update_status(_raw_status(replayed=True))
    # The replayed snapshot is visible, but it is not a live heartbeat, so it
    # is reported stale truthfully (never as fresh/normal robot status).
    assert service.last_received_at is None
    assert service.stale is True
    assert service.missing is False  # cached snapshot exists, but stale
    assert service.snapshot().skill_state.state == "inference"
    assert service.snapshot().skill_state.stale is True
    assert broadcasts[-1].skill_state.state == "inference"
    assert broadcasts[-1].skill_state.stale is True

    now[0] = 10.9
    assert await service.check_stale() is False
    assert service.stale is True
    # A live status heartbeat clears stale, then expires after timeout.
    await service.update_status(_raw_status())
    assert service.stale is False
    assert service.last_received_at == 10.9
    now[0] = 12.0
    assert await service.check_stale() is True
    assert service.stale is True
    assert broadcasts[-1].skill_state.stale is True


@pytest.mark.asyncio
async def test_ros_bridge_client_receives_events_and_replays_after_reconnect(tmp_path):
    path = tmp_path / "bridge.sock"
    first = UnixLineBridge(str(path))
    first.publish(encode_event(_event(code=2, message="busy")), history=32)
    first.start()
    received = []

    async def on_event(message):
        received.append(message)

    client = RosBridgeClient(str(path), on_event=on_event, reconnect_delay=0.05)
    await client.start()
    try:
        async def wait_for_count(count, timeout=3.0):
            deadline = asyncio.get_running_loop().time() + timeout
            while len(received) < count:
                remaining = deadline - asyncio.get_running_loop().time()
                assert remaining > 0, f"timed out waiting for event #{count}"
                await asyncio.sleep(0.02)

        await wait_for_count(1)
        assert received[0]["operation"] == "play_selected"
        assert received[0]["code"] == 2

        first.stop()
        second = UnixLineBridge(str(path))
        second.publish(encode_event(_event(
            operation="return_to_initial", outcome="cancelled", code=5,
            message="cancelled")), history=32)
        second.start()
        try:
            await wait_for_count(2)
            assert received[-1]["operation"] == "return_to_initial"
            assert received[-1]["code"] == 5
        finally:
            second.stop()
    finally:
        await client.stop()
        first.stop()


# ---------------------------------------------------------------------------
# /ws end-to-end: events, stale gate, bridge reconnect and catalog refresh
# ---------------------------------------------------------------------------


def _new_app(tmp_path, monkeypatch, name, **skill_cfg):
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("RP_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("RP_DEVICE_KEY", raising=False)
    monkeypatch.delenv("RP_JWT_TTL", raising=False)
    monkeypatch.setattr("rp_server.transport.ws_server.MIN_JWT_TTL_S", 0)
    settings = {
        "bridge_socket": str(root / "missing-bridge.sock"),
        "reconnect_delay_s": 0.05,
        "stale_timeout_s": 1000.0,
        "stale_tick_s": 60.0,
        "rpc_timeout_s": 0.5,
        "assumed_active_ttl_s": 0.5,
    }
    settings.update(skill_cfg)
    app = create_app({
        "server": {"mock": True},
        "transports": {},
        "tui": {"enabled": False},
        "auth": {"token_ttl_s": TTL_S},
        "skill": settings,
        "identity": {"device_key": str(root / "key"),
                     "apps_path": str(root / "apps.json")},
    })
    app.state.test_key = load_or_create(root / "key")
    return app


def pair(app, scopes=("read", "control")):
    private = ec.generate_private_key(ec.SECP256R1())
    der = private.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    pairing = app.state.pairing
    entry = pairing.register(pairing.generate_code()["code"],
                             base64.b64encode(der).decode())
    apps = pairing._load_apps()
    apps[entry["appKeyId"]]["scopes"] = list(scopes)
    pairing._save_apps(apps)
    return private, entry["appKeyId"]


def sign(private, message):
    return base64.b64encode(
        private.sign(message.encode(), ec.ECDSA(hashes.SHA256()))).decode()


def recv(ws, kind):
    for _ in range(600):
        message = ws.receive()
        if message["type"] == "websocket.close":
            raise AssertionError("socket closed")
        if message.get("text") is None:
            continue
        payload = json.loads(message["text"])
        if payload.get("type") == kind:
            return payload
    raise AssertionError(f"no {kind!r} message received")


def recv_body_until(ws, body, predicate=None):
    for _ in range(800):
        message = ws.receive()
        if message["type"] == "websocket.close":
            raise AssertionError("socket closed")
        raw = message.get("bytes")
        if raw is None:
            continue
        env = Envelope()
        env.ParseFromString(raw)
        if env.WhichOneof("body") != body:
            continue
        if predicate is None or predicate(env):
            return env
    raise AssertionError(f"no matching {body!r} envelope received")


def recv_body(ws, body):
    return recv_body_until(ws, body)


def authenticate(ws, private, key_id):
    ws.send_json({"type": "auth_request", "device_id": key_id, "timestamp": 0})
    challenge = recv(ws, "challenge")["challenge_code"]
    ws.send_json({"type": "challenge_response", "device_id": key_id,
                  "signature": sign(private, f"{key_id}:{challenge}")})
    return recv(ws, "auth_result")


def connect(client):
    return client.websocket_connect("/ws", subprotocols=["roboparty.v2.proto"])


def wait_client_connected(client, app, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not app.state.ros_bridge.connected:
        assert time.monotonic() < deadline, "bridge client did not connect"
        client.portal.call(asyncio.sleep, 0.02)


def acquire(ws):
    ws.send_json({"type": "lease.acquire"})
    assert recv(ws, "lease")["status"] == "acquired"


def execute(ws, request_id, skill_id):
    env = Envelope()
    env.skill_execute.request_id = request_id
    env.skill_execute.skill_id = skill_id
    ws.send_bytes(env.SerializeToString())
    return recv_body(ws, "skill_command_result").skill_command_result


def abort(ws, request_id):
    env = Envelope()
    env.skill_abort.request_id = request_id
    ws.send_bytes(env.SerializeToString())
    return recv_body(ws, "skill_command_result").skill_command_result


def test_ws_skill_events_reach_clients_from_real_bridge(tmp_path, monkeypatch):
    sock = tmp_path / "bridge.sock"
    bridge = UnixLineBridge(str(sock))
    bridge.publish({"type": "catalog", "entries": [
        {"id": "wave/motion/wave", "kind": "motion", "policy": "wave",
         "shortcuts": []},
    ]}, replay=True)
    bridge.publish(_raw_status(), replay=True)
    bridge.start()
    app = _new_app(tmp_path, monkeypatch, "events", bridge_socket=str(sock))
    private, key_id = pair(app)
    try:
        with TestClient(app) as client, connect(client) as ws:
            wait_client_connected(client, app)
            authenticate(ws, private, key_id)
            recv_body(ws, "conn")
            wait = client.portal.call
            deadline = time.monotonic() + 2.0
            while app.state.skill_state.state_name != "inference":
                assert time.monotonic() < deadline
                wait(asyncio.sleep, 0.02)

            bridge.publish(encode_event(_event(
                operation="play_selected", outcome="timeout", code=6,
                message="play timed out", state="inference")), history=32)
            event = recv_body_until(
                ws, "skill_event",
                lambda env: env.skill_event.operation == "play_selected").skill_event
            assert event.outcome == "timeout"
            assert event.final_result is True
            assert event.code == 6
            assert event.message == "play timed out"
            assert event.state == "inference"
            assert event.timestamp_ms == 5_250

            # Non-skill operations never leak into SkillEvent.
            bridge.publish(encode_event(_event(
                operation="reset_joints", code=0, message="reset queued")),
                history=32)
            ws.send_json({"type": "heartbeat"})
            for _ in range(200):
                message = ws.receive()
                if message.get("text"):
                    payload = json.loads(message["text"])
                    if payload.get("type") == "heartbeat":
                        break
                    continue
                raw = message.get("bytes")
                if raw is not None:
                    env = Envelope()
                    env.ParseFromString(raw)
                    assert env.WhichOneof("body") != "skill_event"
            else:
                raise AssertionError("no heartbeat received")
    finally:
        bridge.stop()


def test_ws_stale_locks_execute_and_abort_then_recovers(tmp_path, monkeypatch):
    now = [100.0]
    app = _new_app(tmp_path, monkeypatch, "stale",
                   clock=lambda: now[0], stale_timeout_s=1.0)
    calls = []

    async def rpc(method, params=None, *, timeout_s=3.0):
        calls.append((method, dict(params or {})))
        return {"ok": True, "success": True, "code": 0, "message": "ok",
                "selected_entry": (params or {}).get("name", "")}

    app.state.ros_bridge.rpc = rpc
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        acquire(ws)
        client.portal.call(app.state.skills.update_catalog, [
            {"id": "wave/motion/wave", "kind": "motion"},
            {"id": "dance0/motion/dance0", "kind": "motion"},
        ])
        client.portal.call(app.state.skill_state.update_status, _raw_status(
            active_entry="wave/motion/wave", can_return=True))
        state = recv_body_until(
            ws, "skill_state", lambda env: env.skill_state.active_skill).skill_state
        assert state.stale is False

        now[0] = 101.2
        assert client.portal.call(app.state.skill_state.check_stale) is True
        stale = recv_body_until(
            ws, "skill_state", lambda env: env.skill_state.stale).skill_state
        assert stale.active_skill == "wave/motion/wave"

        rejected_execute = execute(ws, "stale-exec", "wave/motion/wave")
        assert rejected_execute.accepted is False
        assert rejected_execute.code == 22
        rejected_abort = abort(ws, "stale-abort")
        assert rejected_abort.accepted is False
        assert rejected_abort.code == 22
        assert calls == []

        now[0] = 102.0
        client.portal.call(app.state.skill_state.update_status, _raw_status(
            active_entry="wave/motion/wave", can_return=True))
        fresh = recv_body_until(
            ws, "skill_state",
            lambda env: env.skill_state.active_skill and not env.skill_state.stale)
        assert fresh.skill_state.stale is False
        recovered_abort = abort(ws, "fresh-abort")
        assert recovered_abort.accepted is True
        assert calls == [("return_to_initial", {})]

        client.portal.call(app.state.skill_state.update_status, _raw_status())
        recv_body_until(
            ws, "skill_state",
            lambda env: not env.skill_state.active_skill and not env.skill_state.stale)
        executed = execute(ws, "fresh-exec", "wave/motion/wave")
        assert executed.accepted is True
        assert calls[-2:] == [
            ("select_policy", {"name": "wave/motion/wave"}),
            ("play_selected", {}),
        ]


def test_bridge_disconnect_stales_and_reconnect_restores_catalog_and_state(
        tmp_path, monkeypatch):
    sock = tmp_path / "bridge.sock"
    first = UnixLineBridge(str(sock))
    first.publish({"type": "catalog", "entries": [
        {"id": "wave/motion/wave", "kind": "motion", "policy": "wave",
         "shortcuts": []},
    ]}, replay=True)
    first.publish(_raw_status(), replay=True)
    first.start()
    second = None
    app = _new_app(tmp_path, monkeypatch, "reconnect",
                   bridge_socket=str(sock), stale_timeout_s=1000.0)
    private, key_id = pair(app)
    try:
        with TestClient(app) as client, connect(client) as ws:
            wait_client_connected(client, app)
            authenticate(ws, private, key_id)
            recv_body(ws, "conn")
            deadline = time.monotonic() + 2.0
            while not app.state.skills.allowed_ids:
                assert time.monotonic() < deadline
                client.portal.call(asyncio.sleep, 0.02)
            replayed = recv_body_until(
                ws, "skill_state",
                lambda env: env.skill_state.state == "inference"
                and env.skill_state.stale)
            assert replayed.skill_state.stale is True
            # A live robot status heartbeat clears stale; replay alone does not.
            first.publish(_raw_status())
            recv_body_until(
                ws, "skill_state",
                lambda env: env.skill_state.state == "inference"
                and not env.skill_state.stale)

            # An inference restart republishes /policy_catalog even when the
            # motion entries are identical; pads still get a fresh catalog push.
            first.publish({"type": "catalog", "entries": [
                {"id": "wave/motion/wave", "kind": "motion", "policy": "wave",
                 "shortcuts": []},
            ]}, replay=True)
            recv_body_until(
                ws, "skill_catalog",
                lambda env: [e.id for e in env.skill_catalog.entries]
                == ["wave/motion/wave"])

            # Catalog changes pushed from the robot.
            first.publish({"type": "catalog", "entries": [
                {"id": "wave/motion/wave", "kind": "motion", "policy": "wave",
                 "shortcuts": []},
                {"id": "dance0/motion/dance0", "kind": "motion",
                 "policy": "dance0", "shortcuts": []},
            ]}, replay=True)
            refreshed = recv_body_until(
                ws, "skill_catalog",
                lambda env: len(env.skill_catalog.entries) == 2)
            assert [e.id for e in refreshed.skill_catalog.entries] == [
                "wave/motion/wave", "dance0/motion/dance0"]

            # Bridge goes away: state is stale and gated until the robot
            # snapshot comes back.
            first.stop()
            stale = recv_body_until(
                ws, "skill_state", lambda env: env.skill_state.stale)
            assert stale.skill_state.stale is True

            second = UnixLineBridge(str(sock))
            second.publish({"type": "catalog", "entries": [
                {"id": "wave/motion/wave", "kind": "motion", "policy": "wave",
                 "shortcuts": []},
                {"id": "reach/motion/reach", "kind": "motion",
                 "policy": "reach", "shortcuts": []},
            ]}, replay=True)
            second.publish(_raw_status(
                active_entry="reach/motion/reach",
                playback_progress=0.7,
                can_return=True,
                executable_entries=["wave/motion/wave", "reach/motion/reach"],
            ), replay=True)
            second.start()

            restored_catalog = recv_body_until(
                ws, "skill_catalog",
                lambda env: any(e.id == "reach/motion/reach"
                                for e in env.skill_catalog.entries))
            assert [e.id for e in restored_catalog.skill_catalog.entries] == [
                "wave/motion/wave", "reach/motion/reach"]
            # Reconnecting replays the cached status (visible snapshot), but it
            # is not a live heartbeat: stale stays true until a live status.
            replayed_state = recv_body_until(
                ws, "skill_state",
                lambda env: env.skill_state.state == "inference"
                and env.skill_state.stale
                and env.skill_state.active_skill == "reach/motion/reach")
            assert replayed_state.skill_state.playback_progress == pytest.approx(0.7)

            second.publish(_raw_status(
                active_entry="reach/motion/reach",
                playback_progress=0.7,
                can_return=True,
                executable_entries=["wave/motion/wave", "reach/motion/reach"],
            ))
            restored_state = recv_body_until(
                ws, "skill_state",
                lambda env: env.skill_state.state == "inference"
                and not env.skill_state.stale
                and env.skill_state.active_skill == "reach/motion/reach")
            assert restored_state.skill_state.playback_progress == pytest.approx(0.7)
    finally:
        if second is not None:
            second.stop()
        first.stop()
