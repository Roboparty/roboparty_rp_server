# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Skill protocol contract, catalog filtering and /ws catalog pushes."""

import asyncio
import base64
import json

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from rp_server.auth.device_key import load_or_create
from rp_server.protocol import PROTOCOL_FEATURES
from rp_server.protocol.codec import Envelope
from rp_server.protocol.skills import SkillCatalogService
from rp_server.ros_bridge import UnixLineBridge, encode_catalog
from rp_server.ros_bridge_client import RosBridgeClient
from rp_server.transport.ws_server import create_app
from types import SimpleNamespace

TTL_S = 5


def _catalog_entries():
    return [
        ("wave/motion/wave", "motion"),
        ("dance0/motion/dance0", "motion"),
        ("default/latent/foo", "latent"),
        ("default/live", "live"),
        ("default/interrupt", "interrupt"),
        ("default/return", "return"),
    ]


def _raw_entries():
    return [{"id": name, "kind": kind} for name, kind in _catalog_entries()]


def test_skill_contract_field_numbers_and_shapes():
    env_fields = Envelope.DESCRIPTOR.fields_by_name
    assert env_fields["skill_execute"].number == 23
    assert env_fields["skill_abort"].number == 24
    assert env_fields["skill_catalog"].number == 47
    assert env_fields["skill_state"].number == 48
    assert env_fields["skill_command_result"].number == 49
    assert env_fields["skill_event"].number == 50
    assert env_fields["state_sync"].number == 25
    assert env_fields["mode_switch"].number == 26
    assert env_fields["mode_switch_result"].number == 51
    assert "skill-direct-v1" in PROTOCOL_FEATURES
    assert "mode-switch-v1" in PROTOCOL_FEATURES

    from roboparty.v1 import skill_pb2

    assert [f.name for f in skill_pb2.SkillEntry.DESCRIPTOR.fields] == ["id", "kind"]
    assert [f.name for f in skill_pb2.SkillState.DESCRIPTOR.fields] == [
        "timestamp_ms", "state", "resetting", "selected_skill", "active_skill",
        "switch_pending", "playback_progress", "executable_skills", "can_return",
        "stale", "active_policy", "available_policies",
        "missing", "protect_state", "policy_limits",
    ]
    assert [f.name for f in skill_pb2.PolicyLimit.DESCRIPTOR.fields] == [
        "policy", "clip_cmd",
    ]
    assert [f.name for f in skill_pb2.ModeSwitchRequest.DESCRIPTOR.fields] == [
        "request_id", "policy",
    ]
    assert [f.name for f in skill_pb2.ModeSwitchResult.DESCRIPTOR.fields] == [
        "request_id", "policy", "accepted", "code", "message",
    ]
    assert [f.name for f in skill_pb2.SkillCommandResult.DESCRIPTOR.fields] == [
        "request_id", "skill_id", "operation", "accepted", "code", "message",
    ]
    assert [f.name for f in skill_pb2.SkillEvent.DESCRIPTOR.fields] == [
        "operation", "outcome", "final_result", "code", "message", "state",
        "timestamp_ms",
    ]

    execute = Envelope()
    execute.skill_execute.request_id = "r1"
    execute.skill_execute.skill_id = "wave/motion/wave"
    decoded = Envelope()
    decoded.ParseFromString(execute.SerializeToString())
    assert decoded.WhichOneof("body") == "skill_execute"
    assert decoded.skill_execute.skill_id == "wave/motion/wave"

    abort = Envelope()
    abort.skill_abort.request_id = "r2"
    decoded = Envelope()
    decoded.ParseFromString(abort.SerializeToString())
    assert decoded.WhichOneof("body") == "skill_abort"

    for field in ("skill_catalog", "skill_state", "skill_command_result",
                  "skill_event"):
        env = Envelope()
        getattr(env, field).SetInParent()
        decoded = Envelope()
        decoded.ParseFromString(env.SerializeToString())
        assert decoded.WhichOneof("body") == field


def test_catalog_service_filters_only_motion_and_broadcasts_on_change():
    broadcasts = []

    async def broadcast(env):
        broadcasts.append(env)

    async def run():
        service = SkillCatalogService(broadcast=broadcast)
        assert list(service.snapshot().skill_catalog.entries) == []
        changed = await service.update_catalog([
            {"id": "wave/motion/wave", "kind": "motion", "policy": "wave"},
            {"id": "default/policy", "kind": "policy", "policy": "default"},
            {"id": "default/latent/x", "kind": "latent", "policy": "default"},
            {"id": "default/live", "kind": "live", "policy": "default"},
            {"id": "default/interrupt", "kind": "interrupt", "policy": "default"},
            {"id": "default/return", "kind": "return", "policy": "default"},
            {"id": "wave/motion/wave", "kind": "motion", "policy": "wave"},
            {"id": "", "kind": "motion"},
            "bad",
        ])
        assert changed is True
        assert [(e.id, e.kind) for e in service.snapshot().skill_catalog.entries] == [
            ("wave/motion/wave", "motion")
        ]
        assert [(e.id, e.kind) for e in broadcasts[-1].skill_catalog.entries] == [
            ("wave/motion/wave", "motion")
        ]
        assert service.policies == ["wave", "default"]
        # Same entries with a new policy list still broadcasts and updates policies.
        assert await service.update_catalog([
            {"id": "wave/motion/wave", "kind": "motion", "policy": "wave"},
            {"id": "amp/live", "kind": "live", "policy": "amp"},
        ]) is True
        assert service.policies == ["wave", "amp"]
        assert await service.update_catalog([
            {"id": "wave/motion/wave", "kind": "motion", "policy": "wave"},
            {"id": "amp/live", "kind": "live", "policy": "amp"},
        ]) is False
        assert len(broadcasts) == 2

    asyncio.run(run())


@pytest.mark.asyncio
async def test_ros_bridge_client_receives_catalog_and_reconnects(tmp_path):
    path = tmp_path / "bridge.sock"
    first_server = UnixLineBridge(str(path))
    first_server.publish(encode_catalog(SimpleNamespace(entries=[
        SimpleNamespace(name="wave/motion/wave", kind="motion", policy="wave",
                        shortcuts=[]),
    ])), replay=True)
    first_server.start()
    received = []

    async def on_catalog(entries):
        received.append(entries)

    client = RosBridgeClient(str(path), on_catalog=on_catalog, reconnect_delay=0.05)
    await client.start()
    try:
        async def wait_for_count(count, timeout=3.0):
            deadline = asyncio.get_running_loop().time() + timeout
            while len(received) < count:
                remaining = deadline - asyncio.get_running_loop().time()
                assert remaining > 0, f"timed out waiting for catalog #{count}"
                await asyncio.sleep(0.02)

        await wait_for_count(1)
        assert received[0][0]["id"] == "wave/motion/wave"

        first_server.stop()
        second_server = UnixLineBridge(str(path))
        second_server.publish(encode_catalog(SimpleNamespace(entries=[
            SimpleNamespace(name="wave/motion/wave", kind="motion", policy="wave",
                            shortcuts=[]),
            SimpleNamespace(name="dance1/motion/dance1", kind="motion",
                            policy="dance1", shortcuts=[]),
        ])), replay=True)
        second_server.start()
        try:
            await wait_for_count(2)
            assert [item["id"] for item in received[-1]] == [
                "wave/motion/wave", "dance1/motion/dance1"
            ]
        finally:
            second_server.stop()
    finally:
        await client.stop()
        first_server.stop()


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


def connect(client):
    return client.websocket_connect("/ws", subprotocols=["roboparty.v2.proto"])


def test_ws_authenticated_read_client_receives_filtered_catalog(app):
    private, key_id = pair(app, scopes=("read",))
    with TestClient(app) as client:
        client.portal.call(app.state.skills.update_catalog, _raw_entries())
        with connect(client) as ws:
            result = authenticate(ws, private, key_id)
            assert result["ok"] is True
            assert "skill-direct-v1" in result["features"]

            conn = recv_body(ws, "conn")
            assert "skill-direct-v1" in conn.conn.features

            catalog = recv_body(ws, "skill_catalog")
            assert [(e.id, e.kind) for e in catalog.skill_catalog.entries] == [
                ("wave/motion/wave", "motion"),
                ("dance0/motion/dance0", "motion"),
            ]


def test_ws_catalog_update_is_broadcast_to_connected_clients(app):
    private, key_id = pair(app)
    with TestClient(app) as client, connect(client) as ws:
        authenticate(ws, private, key_id)
        recv_body(ws, "conn")
        initial = recv_body(ws, "skill_catalog")
        assert list(initial.skill_catalog.entries) == []

        client.portal.call(app.state.skills.update_catalog, _raw_entries())
        updated = recv_body(ws, "skill_catalog")
        assert [e.id for e in updated.skill_catalog.entries] == [
            "wave/motion/wave", "dance0/motion/dance0"
        ]


def test_ws_pairing_without_read_scope_cannot_connect_or_get_catalog(app):
    private, key_id = pair(app, scopes=("control",))
    with TestClient(app) as client:
        client.portal.call(app.state.skills.update_catalog, _raw_entries())
        with connect(client) as ws:
            result = authenticate(ws, private, key_id)
            assert result["ok"] is False
