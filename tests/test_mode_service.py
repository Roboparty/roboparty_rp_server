# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

import asyncio
from types import SimpleNamespace

from rp_server.protocol.codec import Envelope
from rp_server.protocol.mode_service import (
    CODE_NOT_A_MODE,
    CODE_NOT_AVAILABLE,
    CODE_OK,
    CODE_SKILL_ACTIVE,
    CODE_SWITCH_PENDING,
    ModeSwitchService,
)


class FakeAccess:
    def verify(self, token, scope):
        if token != "token":
            raise RuntimeError("bad token")


class FakeLease:
    stopped = False
    fault = False

    def __init__(self, owner="session"):
        self._owner = owner

    async def owner_session(self):
        return self._owner


class FakeBridge:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail or {}

    async def rpc(self, method, params=None, timeout_s=1.0):
        self.calls.append((method, params))
        failure = self.fail.get(method)
        if failure:
            return failure
        return {"ok": True, "success": True, "code": 0, "message": "ok"}


class FakeState:
    def __init__(self, **overrides):
        self.stale = False
        self.missing = False
        self.state_name = "inference"
        self.resetting = False
        self.active_skill_id = ""
        self.switch_pending = False
        self.active_policy = "default"
        self.available_policies = ["default", "amp"]
        self.selected_entry_raw = "default"
        self.__dict__.update(overrides)


def _env(request_id="r1", policy="amp"):
    env = Envelope()
    env.mode_switch.request_id = request_id
    env.mode_switch.policy = policy
    return env


def _service(state=None, bridge=None, lease=None, access=None):
    return ModeSwitchService(
        access=access or FakeAccess(),
        bridge=bridge or FakeBridge(),
        catalog=SimpleNamespace(),
        state=state or FakeState(),
        lease=lease or FakeLease(),
        route_provider=lambda: "app",
        status_route_provider=lambda: "app",
    )


def test_mode_switch_uses_select_policy_then_play_selected():
    bridge = FakeBridge()
    service = _service(bridge=bridge)
    out = asyncio.run(service.handle("session", "token", _env()))[0]
    assert out.mode_switch_result.accepted is True
    assert out.mode_switch_result.code == CODE_OK
    assert out.mode_switch_result.policy == "amp"
    assert bridge.calls == [("select_policy", {"name": "amp"}), ("play_selected", {})]


def test_mode_switch_gates_and_target_validation():
    async def run():
        active_skill = _service(state=FakeState(active_skill_id="wave/motion/wave"))
        res = (await active_skill.handle("session", "token", _env()))[0].mode_switch_result
        assert res.accepted is False and res.code == CODE_SKILL_ACTIVE

        pending = _service(state=FakeState(switch_pending=True))
        res = (await pending.handle("session", "token", _env()))[0].mode_switch_result
        assert res.accepted is False and res.code == CODE_SWITCH_PENDING

        not_mode = _service(state=FakeState(available_policies=["default", "wave"]))
        res = (await not_mode.handle("session", "token", _env(policy="wave")))[0].mode_switch_result
        assert res.accepted is False and res.code == CODE_NOT_A_MODE

        not_loaded = _service(state=FakeState(available_policies=["default"]))
        res = (await not_loaded.handle("session", "token", _env(policy="soft")))[0].mode_switch_result
        assert res.accepted is False and res.code == CODE_NOT_AVAILABLE

        same_bridge = FakeBridge()
        same = _service(bridge=same_bridge)
        res = (await same.handle("session", "token", _env(policy="default")))[0].mode_switch_result
        assert res.accepted is True and res.code == CODE_OK
        assert same_bridge.calls == []

    asyncio.run(run())


def test_mode_switch_restores_selection_when_play_fails():
    async def run():
        bridge = FakeBridge(fail={"play_selected": {
            "ok": True, "success": False, "code": 4, "message": "denied"}})
        service = _service(bridge=bridge)
        env = _env()
        service._state.selected_entry_raw = "wave/motion/wave"
        res = (await service.handle("session", "token", env))[0].mode_switch_result
        assert res.accepted is False
        assert res.code == 4
        assert bridge.calls == [
            ("select_policy", {"name": "amp"}),
            ("play_selected", {}),
            ("select_policy", {"name": "wave/motion/wave"}),
        ]

    asyncio.run(run())
