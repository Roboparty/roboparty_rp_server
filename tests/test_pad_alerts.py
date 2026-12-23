"""Notice log, status snapshot and route arbitration; no hardware involved."""

import asyncio
import json
import os
import tempfile

import pytest

from rp_server.drivers.gamepad_probe import Gamepad
from rp_server.protocol import notices as codes
from rp_server.protocol.codec import Envelope
from rp_server.protocol.control_lease import ControlError, ControlLease
from rp_server.protocol.notices import NoticeLog
from rp_server.protocol.status import StatusService
from roboparty.v1 import status_pb2
from rp_server.route import RouteArbiter
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock


def test_notice_ring_is_monotonic_and_bounded():
    async def run():
        log = NoticeLog(capacity=3)
        for i in range(5):
            await log.emit("CODE", text=str(i))
        assert log.last_seq == 5
        tail = [env.notice.seq for env in log.tail(0)]
        assert tail == [3, 4, 5]
        assert [env.notice.seq for env in log.tail(4)] == [5]
    asyncio.run(run())


def test_notice_history_survives_restart(tmp_path):
    async def run():
        path = tmp_path / "events.json"
        first = NoticeLog(path=path)
        await first.emit(codes.INFERENCE_EXITED, severity="error",
                         text="推理已退出", sticky=True,
                         fields={"exit_code": 1})
        second = NoticeLog(path=path)
        assert second.last_seq == 1
        (env,) = second.tail(0)
        assert env.notice.code == codes.INFERENCE_EXITED
        assert env.notice.fields[0].key == "exit_code"
        assert env.notice.sticky is True
        # The sequence keeps growing instead of restarting at 1.
        await second.emit("NEXT")
        assert second.last_seq == 2
    asyncio.run(run())


def test_notice_survives_a_corrupt_history_file(tmp_path):
    path = tmp_path / "events.json"
    path.write_text("{not json", encoding="utf-8")
    log = NoticeLog(path=path)
    assert log.last_seq == 0
    assert log.tail(0) == []


def test_status_snapshot_carries_seq_and_state():
    async def run():
        log = NoticeLog()
        status = StatusService(notices=log)
        await status.set_gamepad(True, name="F710", device="/dev/input/event1",
                                 active=True)
        await status.set_route("gamepad")
        await status.set_inference("RUNNING", policy="default", pid=42)
        await log.emit("X")
        env = status.snapshot()
        assert env.status.route == status_pb2.ROUTE_STATE_GAMEPAD
        assert env.status.gamepad.active is True
        assert env.status.inference.state == status_pb2.InferenceStatus.STATE_RUNNING
        assert env.status.seq == 1
    asyncio.run(run())


def lease():
    handler = SimpleNamespace(joy=SimpleNamespace(reset=Mock()),
                              policy=SimpleNamespace(running=True, stop=AsyncMock()),
                              handle=AsyncMock(return_value=[]))
    return ControlLease(handler)


def test_gamepad_blocks_new_leases():
    async def run():
        blocked = [True]
        control = ControlLease(
            SimpleNamespace(joy=SimpleNamespace(reset=Mock()),
                            policy=SimpleNamespace(running=True, stop=AsyncMock()),
                            handle=AsyncMock(return_value=[])),
            blocked=lambda: blocked[0])
        with pytest.raises(ControlError, match="gamepad"):
            await control.acquire("pad")
        blocked[0] = False
        assert (await control.acquire("pad"))["status"] == "acquired"
    asyncio.run(run())


def test_revoke_keeps_inference_running():
    async def run():
        control = lease()
        await control.acquire("pad")
        assert await control.revoke("gamepad") == "pad"
        assert control.owner is None
        # A gamepad takeover must not stop the inference process.
        control.handler.policy.stop.assert_not_awaited()
        control.handler.joy.reset.assert_called_once()
    asyncio.run(run())


def test_route_follows_gamepad_presence(tmp_path):
    async def run():
        device = tmp_path / "event9"
        device.write_bytes(b"")
        found = Gamepad(device=str(device), name="F710")
        state = {"device": found}
        log = NoticeLog()
        status = StatusService(notices=log)
        control = ControlLease(
            SimpleNamespace(joy=SimpleNamespace(reset=Mock()),
                            policy=SimpleNamespace(running=True, stop=AsyncMock()),
                            handle=AsyncMock(return_value=[])),
            blocked=lambda: status.gamepad_present)
        flag = tmp_path / "route"
        arbiter = RouteArbiter(status=status, notice_log=log, lease=control,
                               config={"flag_path": str(flag), "debounce_s": 0,
                                       "poll_s": 0.01},
                               probe=lambda: state["device"])
        await arbiter.start()
        await arbiter._poll()
        # A present receiver owns the route immediately, even without input.
        assert arbiter.route == "gamepad"
        assert status.gamepad_present is True
        with pytest.raises(ControlError, match="gamepad"):
            await control.acquire("pad")
        assert control.owner is None
        assert flag.read_text(encoding="ascii").strip() == "gamepad"
        codes_seen = [env.notice.code for env in log.tail(0)]
        assert codes.PAD_BLOCKED_BY_GAMEPAD in codes_seen

        state["device"] = None
        os.unlink(device)
        await arbiter._poll()
        assert arbiter.route == "app"
        assert flag.read_text(encoding="ascii").strip() == "app"
        await arbiter.stop()
    asyncio.run(run())


def test_is_gamepad_reads_capability_bits(monkeypatch):
    from rp_server.drivers import gamepad_probe as probe

    abs_bits = bytes([0b11] + [0] * 7)                    # ABS_X + ABS_Y
    key_bits = bytes([0] * 38 + [0b1] + [0] * (96 - 39))  # BTN_SOUTH
    monkeypatch.setattr(probe, "_name", lambda fd: "F710")
    monkeypatch.setattr(probe.os, "open", lambda *args, **kwargs: 42)
    monkeypatch.setattr(probe.os, "close", lambda fd: None)
    monkeypatch.setattr(
        probe, "_bits",
        lambda fd, ev, size: abs_bits if ev == probe.EV_ABS else key_bits)
    assert probe.is_gamepad("/dev/input/event1") == Gamepad("/dev/input/event1", "F710")

    # 手柄接收器静默时没有按键能力位：能力位判定不认，交给 js* 那条路。
    monkeypatch.setattr(
        probe, "_bits",
        lambda fd, ev, size: abs_bits if ev == probe.EV_ABS else bytes(96))
    assert probe.is_gamepad("/dev/input/event1") is None


def test_route_stop_hands_the_flag_back(tmp_path):
    async def run():
        device = tmp_path / "event9"
        device.write_bytes(b"")
        log = NoticeLog()
        status = StatusService(notices=log)
        flag = tmp_path / "route"
        arbiter = RouteArbiter(
            status=status, notice_log=log, lease=None,
            config={"flag_path": str(flag), "debounce_s": 0},
            probe=lambda: Gamepad(device=str(device), name="F710"))
        await arbiter.start()
        await arbiter._poll()
        assert flag.read_text(encoding="ascii").strip() == "gamepad"

        # 服务停着时没人仲裁：标志必须交回 app，否则桥一直忽略掌机。
        await arbiter.stop()
        assert flag.read_text(encoding="ascii").strip() == "app"
    asyncio.run(run())


def test_status_fields_carry_readiness():
    async def run():
        log = NoticeLog()
        status = StatusService(notices=log)
        assert await status.set_inference(
            "RUNNING", policy="default", fields={"inference_ready": "false"}) is True
        fields = [(f.key, f.value) for f in status.snapshot().status.fields]
        assert fields == [("inference_ready", "false")]

        # 同样的字段不重复广播
        assert await status.set_inference(
            "RUNNING", policy="default", fields={"inference_ready": "false"}) is False

        await status.set_inference("RUNNING", policy="default", fields={})
        assert list(status.snapshot().status.fields) == []
    asyncio.run(run())


def test_once_notice_survives_restart_and_is_delivered_once(tmp_path):
    async def run():
        path = tmp_path / "events.json"
        log = NoticeLog(path=path)
        env = await log.emit(codes.PAIRING_BLOCK_WARNING, severity="warning",
                             text="pairing anomaly", once=True)
        assert log.tail(0) == []
        reloaded = NoticeLog(path=path)
        claimed = await reloaded.claim_pending()
        assert [item.notice.seq for item in claimed] == [env.notice.seq]
        assert claimed[0].notice.code == codes.PAIRING_BLOCK_WARNING
        assert claimed[0].notice.replayed is False
        # While in flight another connection cannot claim it concurrently.
        assert await reloaded.claim_pending() == []
        await reloaded.nack_pending([env.notice.seq])
        again = await reloaded.claim_pending()
        assert len(again) == 1
        await reloaded.ack_pending([env.notice.seq])
        after = NoticeLog(path=path)
        assert await after.claim_pending() == []
        assert after.tail(0) == []
        # Ordinary notices keep their normal replay behaviour.
        await after.emit("NORMAL", text="ok")
        assert [item.notice.code for item in after.tail(0)] == ["NORMAL"]
    asyncio.run(run())


def test_status_extra_fields_provider_exposes_stop_latch_truth():
    async def run():
        status = StatusService(notices=NoticeLog())
        latch = {"stopped": False, "fault": False}
        status.set_extra_fields_provider(lambda: {
            "control_stop_latched": "1" if latch["stopped"] else "0",
            "control_stop_fault": "1" if latch["fault"] else "0",
        })
        fields = {f.key: f.value for f in status.snapshot().status.fields}
        assert fields["control_stop_latched"] == "0"
        assert fields["control_stop_fault"] == "0"
        latch["stopped"] = True
        fields = {f.key: f.value for f in status.snapshot().status.fields}
        assert fields["control_stop_latched"] == "1"
        latch["fault"] = True
        fields = {f.key: f.value for f in status.snapshot().status.fields}
        assert fields["control_stop_fault"] == "1"
    asyncio.run(run())


def test_status_extra_fields_failure_does_not_break_snapshot():
    async def run():
        status = StatusService(notices=NoticeLog())

        def boom():
            raise RuntimeError("boom")

        status.set_extra_fields_provider(boom)
        env = status.snapshot()
        assert env.status.route == status_pb2.ROUTE_STATE_IDLE
    asyncio.run(run())
