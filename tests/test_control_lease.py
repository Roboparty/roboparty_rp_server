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
