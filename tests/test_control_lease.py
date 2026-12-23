"""Offline ownership tests; no drivers or real clocks are involved."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from rp_server.protocol.codec import Envelope
from rp_server.protocol.control_lease import ControlError, ControlLease


def setup():
    clock = [10.0]
    handler = SimpleNamespace(joy=SimpleNamespace(reset=Mock()),
                              policy=SimpleNamespace(running=True, stop=AsyncMock()),
                              handle=AsyncMock(return_value=[]))
    lease = ControlLease(handler, now=lambda: clock[0])
    env = Envelope()
    env.control.axes.add(axis=1, value=0.5)
    return lease, handler, clock, env


def test_exclusive_and_disconnect_never_clears_motor_errors():
    async def run():
        lease, handler, _, env = setup()
        await lease.acquire("a")
        with pytest.raises(ControlError, match="another session"):
            await lease.acquire("b")
        await lease.dispatch("a", env)
        await lease.release("b")
        handler.joy.reset.assert_not_called()
        await lease.release("a", "disconnect")
        handler.joy.reset.assert_called_once()
        # Disconnecting only means "nobody is driving"; inference must survive.
        handler.policy.stop.assert_not_awaited()
        with pytest.raises(ControlError, match="lease.acquire"):
            await lease.dispatch("reconnected-a", env)
    asyncio.run(run())


def test_heartbeat_does_not_refresh_input_and_expired_owner_must_reacquire():
    async def run():
        lease, handler, clock, env = setup()
        await lease.acquire("a")
        await lease.dispatch("a", env)
        clock[0] += 0.4
        await lease.heartbeat("a")
        clock[0] += 0.11
        await lease.expire()
        assert lease.owner is None
        with pytest.raises(ControlError):
            await lease.dispatch("a", env)
        assert handler.handle.await_count == 1
        await lease.acquire("a")
        await lease.dispatch("a", env)
    asyncio.run(run())


def test_lease_timeout_releases_without_stopping_inference():
    async def run():
        lease, handler, clock, _ = setup()
        await lease.acquire("a")
        clock[0] += 4
        await lease.expire()
        assert lease.owner is None
        handler.joy.reset.assert_called_once()
        handler.policy.stop.assert_not_awaited()
        await lease.acquire("b")
        assert lease.owner == "b"
    asyncio.run(run())


def test_stop_failure_latches_and_nonfinite_input_is_rejected():
    async def run():
        lease, handler, _, env = setup()
        await lease.acquire("a")
        env.control.axes[0].value = float("nan")
        with pytest.raises(ControlError, match="finite"):
            await lease.dispatch("a", env)
        handler.handle.assert_not_awaited()
        handler.policy.stop.side_effect = RuntimeError("failed")
        with pytest.raises(ControlError, match="stop failed"):
            await lease.stop(latch=True)
        with pytest.raises(ControlError, match="blocked"):
            await lease.acquire("b")
    asyncio.run(run())


def test_expiry_does_not_block_the_next_owner():
    async def run():
        lease, handler, clock, _ = setup()
        await lease.acquire("a")
        clock[0] += 4
        await lease.expire()
        await lease.acquire("b")
        assert lease.owner == "b"
        handler.policy.stop.assert_not_awaited()
    asyncio.run(run())


def test_explicit_stop_latches_until_cleared():
    async def run():
        lease, _, _, _ = setup()
        await lease.acquire("a")
        await lease.stop(latch=True)
        assert lease.stopped
        with pytest.raises(ControlError, match="latched"):
            await lease.acquire("a")
        await lease.clear_stop()
        await lease.acquire("a")
        assert lease.owner == "a"
    asyncio.run(run())


def test_stop_latches_when_policy_stop_is_not_confirmed():
    async def run():
        lease, handler, _, _ = setup()
        handler.policy.stop.return_value = False
        await lease.acquire("a")
        with pytest.raises(ControlError, match="stop failed"):
            await lease.stop(latch=True)
        assert lease.fault is True
    asyncio.run(run())


def test_inflight_reset_keeps_owner_until_completion_then_idles_normally():
    async def run():
        clock = [10.0]
        entered = asyncio.Event()
        release = asyncio.Event()
        handler = SimpleNamespace(joy=SimpleNamespace(reset=Mock()),
                                  policy=SimpleNamespace(running=False, stop=AsyncMock()))

        async def handle(env):
            if env.WhichOneof("body") == "reset":
                entered.set()
                await release.wait()
            return []

        handler.handle = handle
        lease = ControlLease(handler, now=lambda: clock[0])
        reset = Envelope()
        reset.reset.SetInParent()
        control = Envelope()
        control.control.axes.add(axis=1, value=0.5)

        await lease.acquire("a")
        task = asyncio.create_task(lease.dispatch("a", reset))
        await entered.wait()

        # Longer than both TTL and input freshness: the in-flight operation
        # keeps the owner, while heartbeats and controls still refresh it.
        clock[0] += 10.0
        await lease.expire()
        assert lease.owner == "a"
        assert await lease.owner_session() == "a"
        await lease.heartbeat("a")
        await lease.dispatch("a", control)
        assert lease.owner == "a"

        release.set()
        await task
        await lease.expire()
        assert lease.owner == "a"

        # After the operation finishes, normal input-freshness timeout resumes.
        clock[0] += 0.6
        await lease.expire()
        assert lease.owner is None

    asyncio.run(run())


def test_release_and_latch_stop_revoke_inflight_reset_without_restore():
    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()
        handler = SimpleNamespace(joy=SimpleNamespace(reset=Mock()),
                                  policy=SimpleNamespace(running=False, stop=AsyncMock()))

        async def handle(env):
            if env.WhichOneof("body") == "reset":
                entered.set()
                await release.wait()
            return []

        handler.handle = handle
        lease = ControlLease(handler)
        reset = Envelope()
        reset.reset.SetInParent()

        await lease.acquire("a")
        task = asyncio.create_task(lease.dispatch("a", reset))
        await entered.wait()
        await lease.release("a", "disconnect")
        assert lease.owner is None
        release.set()
        await task
        assert lease.owner is None

        entered.clear()
        release.clear()
        await lease.acquire("a")
        task = asyncio.create_task(lease.dispatch("a", reset))
        await entered.wait()
        lease.latch_stop()
        assert lease.stopped is True and lease.owner is None
        with pytest.raises(ControlError, match="latched"):
            await lease.acquire("b")
        release.set()
        await task
        assert lease.owner is None

    asyncio.run(run())


def test_no_pad_signal_stops_forwarding_without_fake_neutral_frame():
    async def run():
        clock = [10.0]
        halted = []
        lost = []
        handler = SimpleNamespace(
            joy=SimpleNamespace(
                stop_forwarding=lambda: halted.append("halt"),
                reset=Mock(),
                send=Mock(),
            ),
            policy=SimpleNamespace(running=True, stop=AsyncMock()),
            handle=AsyncMock(return_value=[]),
        )
        lease = ControlLease(
            handler, now=lambda: clock[0],
            signal_lost=lambda reason: lost.append(reason),
        )
        env = Envelope()
        env.control.axes.add(axis=1, value=0.5)
        await lease.acquire("pad")
        await lease.dispatch("pad", env)
        assert handler.handle.await_count == 1
        assert halted == [] and lost == []

        # Input freshness timeout drops ownership and stops forwarding; it
        # never calls reset() (neutral fake frame) or policy.stop().
        clock[0] += 0.6
        await lease.expire()
        assert lease.owner is None
        assert halted == ["halt"]
        assert lost == ["timeout"]
        handler.joy.reset.assert_not_called()
        handler.joy.send.assert_not_called()
        handler.policy.stop.assert_not_awaited()

        # A later frame from the old owner is rejected (not forwarded).
        with pytest.raises(ControlError, match="lease.acquire"):
            await lease.dispatch("pad", env)
        assert handler.handle.await_count == 1

        # Explicit release also stops forwarding without a fake neutral frame.
        await lease.acquire("pad")
        await lease.release("pad", "manual_release")
        assert halted == ["halt", "halt"]
        assert lost[-1] == "manual_release"
        handler.joy.reset.assert_not_called()
        handler.joy.send.assert_not_called()
        handler.policy.stop.assert_not_awaited()

        # Software stop latches and stops forwarding without sending fake zeros.
        await lease.acquire("pad")
        await lease.stop(latch=True)
        assert all(item == "halt" for item in halted)
        handler.joy.reset.assert_not_called()
        handler.joy.send.assert_not_called()
        assert "software-stop" in lost or "stop_latched" in lost
    asyncio.run(run())


def test_empty_control_frame_is_not_valid_input_and_does_not_refresh_freshness():
    async def run():
        clock = [20.0]
        halted = []
        handler = SimpleNamespace(
            joy=SimpleNamespace(
                stop_forwarding=lambda: halted.append("halt"),
                reset=Mock(),
            ),
            policy=SimpleNamespace(running=True, stop=AsyncMock()),
            handle=AsyncMock(return_value=[]),
        )
        lease = ControlLease(handler, now=lambda: clock[0])
        await lease.acquire("pad")
        valid = Envelope()
        valid.control.axes.add(axis=1, value=0.5)
        await lease.dispatch("pad", valid)
        handler.handle.assert_awaited_once()
        clock[0] += 0.4
        empty = Envelope()
        empty.control.SetInParent()
        assert await lease.dispatch("pad", empty) == []
        handler.handle.assert_awaited_once()
        # Empty frame did not refresh last_input: freshness timeout still applies.
        clock[0] += 0.2
        await lease.expire()
        assert lease.owner is None
        assert halted == ["halt"]
        handler.joy.reset.assert_not_called()
    asyncio.run(run())
