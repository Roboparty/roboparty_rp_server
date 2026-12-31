# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""SkillState projection, 5 Hz snapshot pushes and bridge status delivery."""

import asyncio
import base64
import json
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from rp_server.auth.device_key import load_or_create
from rp_server.protocol.codec import Envelope
from rp_server.protocol.skill_state import SkillStateService
from rp_server.protocol.skills import SkillCatalogService
from rp_server.ros_bridge import UnixLineBridge, encode_catalog, encode_status
from rp_server.ros_bridge_client import RosBridgeClient
from rp_server.transport.ws_server import create_app

TTL_S = 5


def _raw_status(**overrides):
    payload = {
        "type": "status",
        "timestamp_ms": 123_456,
        "state": "inference",
        "resetting": True,
        "active_policy": "default",
        "active_entry": "wave/motion/wave",
        "selected_entry": "dance0/motion/dance0",
        "switch_pending": True,
        "playback_progress": 0.42,
        "executable_entries": [
            "wave/motion/wave",
            "default/latent/foo",
            "dance0/motion/dance0",
            "wave/motion/wave",
        ],
        "can_return": True,
    }
    payload.update(overrides)
    return payload


async def _catalog():
    catalog = SkillCatalogService()
    await catalog.update_catalog([
        {"id": "wave/motion/wave", "kind": "motion", "policy": "wave"},
        {"id": "dance0/motion/dance0", "kind": "motion", "policy": "dance0"},
        {"id": "default/latent/foo", "kind": "latent", "policy": "default"},
        {"id": "default/live", "kind": "live", "policy": "default"},
    ])
    return catalog


def test_skill_state_service_filters_to_allowed_motion_and_passes_robot_values():
    async def run():
        catalog = await _catalog()
        broadcasts = []

        async def broadcast(env):
            broadcasts.append(env)

        service = SkillStateService(catalog=catalog, broadcast=broadcast,
                                    clock=lambda: 42.5)
        assert service.last_received_at is None
        # No snapshot yet is reported as stale/missing truthfully.
        assert service.stale is True
        assert service.missing is True
        initial = service.snapshot().skill_state
        assert initial.stale is True and initial.missing is True

        changed = await service.update_status(_raw_status())
        assert changed is True
        assert service.last_received_at == 42.5
        state = broadcasts[-1].skill_state
        assert state.timestamp_ms == 123_456
        assert state.state == "inference"
        assert state.resetting is True
        assert state.selected_skill == "dance0/motion/dance0"
        assert state.active_skill == "wave/motion/wave"
        assert state.switch_pending is True
        assert state.playback_progress == pytest.approx(0.42)
        assert list(state.executable_skills) == [
            "wave/motion/wave", "dance0/motion/dance0"
        ]
        assert state.can_return is True
        assert state.stale is False
        assert state.active_policy == "default"
        assert list(state.available_policies) == ["wave", "dance0", "default"]
        assert state.missing is False

        # The same heartbeat snapshot is broadcast again (no deduplication).
        await service.update_status(_raw_status(playback_progress=1.0))
        assert len(broadcasts) == 2
        assert broadcasts[-1].skill_state.playback_progress == pytest.approx(1.0)

        # Internal entries never appear as selected/active.
        await service.update_status(_raw_status(
            selected_entry="default/latent/foo",
            active_entry="default/live",
            executable_entries=["default/interrupt", "default/return"],
        ))
        state = broadcasts[-1].skill_state
        assert state.selected_skill == ""
        assert state.active_skill == ""
        assert state.executable_skills == []
        assert state.playback_progress == pytest.approx(0.42)
        # Raw robot selection stays available internally for restore.
        assert service.selected_entry_raw == "default/latent/foo"

    asyncio.run(run())


def test_skill_state_service_includes_per_policy_limits():
    async def run():
        catalog = await _catalog()
        service = SkillStateService(
            catalog=catalog,
            policy_limits_provider=lambda: [
                ("default", (-0.4, 0.6, -0.4, 0.4, -0.8, 0.8)),
                {"policy": "amp", "clip_cmd": [-0.5, 2.0, -0.6, 0.6, -1.57, 1.57]},
            ],
        )
        state = service.snapshot().skill_state
        limits = {item.policy: list(item.clip_cmd) for item in state.policy_limits}
        assert limits["default"] == pytest.approx([-0.4, 0.6, -0.4, 0.4, -0.8, 0.8])
        assert limits["amp"] == pytest.approx([-0.5, 2.0, -0.6, 0.6, -1.57, 1.57])

        def broken():
            raise OSError("disk gone")

        service.set_policy_limits_provider(broken)
        assert list(service.snapshot().skill_state.policy_limits) == []

    asyncio.run(run())


def test_skill_state_service_ignores_bad_payloads_and_defaults_to_empty():
    service = SkillStateService(catalog=SimpleNamespace(allowed_ids=set()))
    assert service.snapshot().skill_state.state == ""
    assert service.snapshot().skill_state.active_skill == ""
    assert service.snapshot().skill_state.active_policy == ""
    assert list(service.snapshot().skill_state.available_policies) == []
    assert service.snapshot().skill_state.playback_progress == 0.0
    assert asyncio.run(service.update_status("bad")) is False
    assert service.last_received_at is None


@pytest.mark.asyncio
async def test_ros_bridge_client_receives_status_and_replays_after_reconnect(tmp_path):
    path = tmp_path / "bridge.sock"
    status = encode_status(SimpleNamespace(
        stamp=SimpleNamespace(sec=1, nanosec=0),
        state="inference",
        resetting=False,
        active_policy="wave",
        active_entry="wave/motion/wave",
        selected_entry="wave/motion/wave",
        switch_pending=False,
        playback_progress=0.5,
        executable_entries=["wave/motion/wave"],
        can_return=True,
    ))
    server = UnixLineBridge(str(path))
    server.publish(encode_catalog(SimpleNamespace(entries=[
        SimpleNamespace(name="wave/motion/wave", kind="motion", policy="wave",
                        shortcuts=[]),
    ])), replay=True)
    server.publish(status, replay=True)
    server.start()
    received = []

    async def on_status(message):
        received.append(message)

    client = RosBridgeClient(str(path), on_status=on_status, reconnect_delay=0.05)
    await client.start()
    try:
        async def wait_for_count(count, timeout=3.0):
            deadline = asyncio.get_running_loop().time() + timeout
            while len(received) < count:
                remaining = deadline - asyncio.get_running_loop().time()
                assert remaining > 0, f"timed out waiting for status #{count}"
                await asyncio.sleep(0.02)

        await wait_for_count(1)
        assert received[0]["playback_progress"] == 0.5
        assert received[0]["replayed"] is True

        server.stop()
        second = UnixLineBridge(str(path))
        heartbeat = encode_status(SimpleNamespace(
            stamp=SimpleNamespace(sec=2, nanosec=0),
            state="inference",
            resetting=False,
            active_policy="wave",
            active_entry="wave/motion/wave",
            selected_entry="wave/motion/wave",
            switch_pending=False,
            playback_progress=1.0,
            executable_entries=["wave/motion/wave"],
            can_return=True,
        ))
        second.publish(heartbeat, replay=True)
        second.start()
        try:
            await wait_for_count(2)
            assert received[-1]["playback_progress"] == 1.0
            assert received[-1]["replayed"] is True
            live = encode_status(SimpleNamespace(
                stamp=SimpleNamespace(sec=3, nanosec=0),
                state="inference",
                resetting=False,
                active_policy="wave",
                active_entry="wave/motion/wave",
                selected_entry="wave/motion/wave",
                switch_pending=False,
                playback_progress=0.75,
                executable_entries=["wave/motion/wave"],
                can_return=True,
            ))
            second.publish(live)
            await wait_for_count(3)
            assert received[-1]["playback_progress"] == 0.75
            assert "replayed" not in received[-1]
        finally:
            second.stop()
    finally:
        await client.stop()
        server.stop()


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.delenv("RP_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("RP_DEVICE_KEY", raising=False)
    monkeypatch.delenv("RP_JWT_TTL", raising=False)
    monkeypatch.setattr("rp_server.transport.ws_server.MIN_JWT_TTL_S", 0)
    result = create_app({
        "server": {"mock": True},
        "transports": {},
        "tui": {"enabled": False},
        "auth": {"token_ttl_s": TTL_S},
        "skill": {
            "bridge_socket": str(tmp_path / "missing-bridge.sock"),
            "reconnect_delay_s": 0.05,
        },
        "identity": {"device_key": str(tmp_path / "key"),
                     "apps_path": str(tmp_path / "apps.json")},
    })
    result.state.test_key = load_or_create(tmp_path / "key")
    return result


def pair(app, scopes=("read",)):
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
    for _ in range(400):
        message = ws.receive()
        if message["type"] == "websocket.close":
            raise AssertionError("socket closed")
        if message.get("text") is None:
            continue
        payload = json.loads(message["text"])
        if payload.get("type") == kind:
            return payload
    raise AssertionError(f"no {kind!r} message received")


def recv_body(ws, body):
    for _ in range(400):
        message = ws.receive()
        if message["type"] == "websocket.close":
            raise AssertionError("socket closed")
        raw = message.get("bytes")
        if raw is None:
            continue
        env = Envelope()
        env.ParseFromString(raw)
        if env.WhichOneof("body") == body:
            return env
    raise AssertionError(f"no {body!r} envelope received")


def authenticate(ws, private, key_id):
    ws.send_json({"type": "auth_request", "device_id": key_id, "timestamp": 0})
    challenge = recv(ws, "challenge")["challenge_code"]
    ws.send_json({"type": "challenge_response", "device_id": key_id,
                  "signature": sign(private, f"{key_id}:{challenge}")})
    return recv(ws, "auth_result")


def test_ws_sends_filtered_skill_state_on_connect_and_each_update(app):
    private, key_id = pair(app)
    with TestClient(app) as client:
        client.portal.call(app.state.skills.update_catalog, [
            {"id": "wave/motion/wave", "kind": "motion", "policy": "wave"},
            {"id": "dance0/motion/dance0", "kind": "motion", "policy": "dance0"},
            {"id": "default/latent/foo", "kind": "latent", "policy": "default"},
        ])
        client.portal.call(app.state.skill_state.update_status, _raw_status())
        with client.websocket_connect(
                "/ws", subprotocols=["roboparty.v2.proto"]) as ws:
            authenticate(ws, private, key_id)
            recv_body(ws, "conn")
            recv_body(ws, "skill_catalog")
            initial = recv_body(ws, "skill_state").skill_state
            assert initial.timestamp_ms == 123_456
            assert initial.state == "inference"
            assert initial.resetting is True
            assert initial.selected_skill == "dance0/motion/dance0"
            assert initial.active_skill == "wave/motion/wave"
            assert initial.switch_pending is True
            assert initial.playback_progress == pytest.approx(0.42)
            assert list(initial.executable_skills) == [
                "wave/motion/wave", "dance0/motion/dance0"
            ]
            assert initial.can_return is True
            assert initial.stale is False
            assert initial.missing is False
            assert initial.active_policy == "default"
            assert list(initial.available_policies) == ["wave", "dance0", "default"]

            client.portal.call(
                app.state.skill_state.update_status,
                _raw_status(playback_progress=1.0),
            )
            updated = recv_body(ws, "skill_state").skill_state
            assert updated.playback_progress == pytest.approx(1.0)
            assert updated.active_skill == "wave/motion/wave"

            # Internal entries disappear even when the robot reports them.
            client.portal.call(
                app.state.skill_state.update_status,
                _raw_status(selected_entry="default/latent/foo",
                            active_entry="default/live",
                            executable_entries=["default/latent/foo"]),
            )
            filtered = recv_body(ws, "skill_state").skill_state
            assert filtered.selected_skill == ""
            assert filtered.active_skill == ""
            assert list(filtered.executable_skills) == []


def test_ws_idle_client_gets_empty_skill_state_snapshot(app):
    private, key_id = pair(app)
    with TestClient(app) as client, client.websocket_connect(
            "/ws", subprotocols=["roboparty.v2.proto"]) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        state = recv_body(ws, "skill_state").skill_state
        assert state.timestamp_ms == 0
        assert state.active_skill == ""
        assert state.executable_skills == []
        # Missing robot status must be reported as stale/missing, not normal.
        assert state.stale is True
        assert state.missing is True


def test_missing_and_stale_robot_status_are_reported_truthfully():
    async def run():
        broadcasts = []

        async def broadcast(env):
            broadcasts.append(env)

        clock = [100.0]
        service = SkillStateService(catalog=SimpleNamespace(allowed_ids=set()),
                                    broadcast=broadcast, clock=lambda: clock[0],
                                    stale_timeout_s=1.0)
        initial = service.snapshot().skill_state
        assert initial.missing is True
        assert initial.stale is True
        assert service.missing is True

        await service.update_status(_raw_status(), )
        fresh = broadcasts[-1].skill_state
        assert fresh.missing is False
        assert fresh.stale is False

        clock[0] += 1.5
        changed = await service.check_stale()
        assert changed is True
        stale = broadcasts[-1].skill_state
        assert stale.stale is True
        # Snapshot exists (not missing) but is stale/expired.
        assert stale.missing is False

        # Replayed snapshots do not claim fresh robot truth.
        await service.set_bridge_available(False)
        await service.update_status(_raw_status(replayed=True))
        assert broadcasts[-1].skill_state.stale is True
    asyncio.run(run())


def test_protection_four_states_from_real_robot_events_and_status():
    async def run():
        broadcasts = []

        async def broadcast(env):
            broadcasts.append(env)

        service = SkillStateService(catalog=SimpleNamespace(allowed_ids=set()),
                                    broadcast=broadcast)
        await service.update_status(_raw_status(state="inference"))
        assert broadcasts[-1].skill_state.protect_state == ""

        # Protection-class robot failure event -> protecting until status confirms disabled.
        handled = await service.on_robot_event({
            "operation": "play_selected", "outcome": "failed",
            "final_result": True, "code": 11, "state": "inference",
        })
        assert handled is True
        assert broadcasts[-1].skill_state.protect_state == "protecting"

        # Fresh status still non-disabled keeps protecting (no fake disabled).
        await service.update_status(_raw_status(state="inference"))
        assert broadcasts[-1].skill_state.protect_state == "protecting"

        # Robot confirms disabled -> protection resolved to disabled.
        await service.update_status(_raw_status(state="disabled"))
        assert broadcasts[-1].skill_state.protect_state == "disabled"

        # Losing fresh status truth -> protection unknown, not fake success.
        await service.set_bridge_available(False)
        assert broadcasts[-1].skill_state.protect_state == "unknown"

        # Explicit stop/disable failure -> protect_failed from real server error.
        await service.update_status(_raw_status(state="enabled"))
        await service.update_status(_raw_status(state="enabled"))  # clear disabled
        assert broadcasts[-1].skill_state.protect_state == ""
        await service.set_protect_state("protect_failed")
        assert broadcasts[-1].skill_state.protect_state == "protect_failed"

        # Non-protection events do not invent protection state.
        await service.set_protect_state("")
        assert await service.on_robot_event({"operation": "x", "outcome": "failed", "code": 0}) is False
        assert broadcasts[-1].skill_state.protect_state == ""
    asyncio.run(run())
