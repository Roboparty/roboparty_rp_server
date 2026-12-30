"""Soak-oriented offline tests: concurrency, flapping, and failure paths."""

import asyncio
import os
import struct

import pytest

from rp_server.drivers import policy as policy_mod
from rp_server.protocol import notices as codes
from rp_server.protocol.notices import NoticeLog
from rp_server.protocol.status import StatusService
from rp_server.route import RouteArbiter
from rp_server.drivers.gamepad_probe import Gamepad
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock


def test_many_concurrent_notices_keep_seq_dense_and_bounded(tmp_path):
    async def run():
        log = NoticeLog(path=tmp_path / "events.json", capacity=32)

        async def emit(i):
            await log.emit(f"CODE_{i % 3}", text=str(i))

        await asyncio.gather(*(emit(i) for i in range(300)))
        assert log.last_seq == 300
        seqs = [env.notice.seq for env in log.tail(0)]
        assert seqs == list(range(269, 301))
        # The file is rewritten on every emit; it must still parse and match.
        reloaded = NoticeLog(path=tmp_path / "events.json")
        assert reloaded.last_seq == 300
    asyncio.run(run())


def test_route_flapping_settles_and_never_raises(tmp_path):
    async def run():
        state = {"device": None}
        log = NoticeLog()
        status = StatusService(notices=log)
        flag = tmp_path / "route"
        device = tmp_path / "event7"
        device.write_bytes(b"")
        found = Gamepad(device=str(device), name="F710")
        arbiter = RouteArbiter(status=status, notice_log=log, lease=None,
                               config={"flag_path": str(flag), "debounce_s": 0,
                                       "poll_s": 0.001},
                               probe=lambda: state["device"])
        await arbiter.start()
        for _ in range(50):
            state["device"] = found
            await arbiter._poll()
            state["device"] = None
            os.unlink(device) if os.path.exists(device) else None
            await arbiter._poll()
            device.write_bytes(b"")
        state["device"] = found
        await arbiter._poll()
        assert arbiter.route == "gamepad"
        assert flag.read_text(encoding="ascii").strip() == "gamepad"
        await arbiter.stop()
    asyncio.run(run())


def test_route_flag_is_repaired_when_deleted(tmp_path):
    async def run():
        device = tmp_path / "event8"
        device.write_bytes(b"")
        found = Gamepad(device=str(device), name="F710")
        log = NoticeLog()
        status = StatusService(notices=log)
        flag = tmp_path / "route"
        arbiter = RouteArbiter(status=status, notice_log=log, lease=None,
                               config={"flag_path": str(flag), "debounce_s": 0},
                               probe=lambda: found)
        await arbiter.start()
        await arbiter._poll()
        assert flag.read_text(encoding="ascii").strip() == "gamepad"
        flag.unlink()  # /dev/shm 被清理
        await arbiter._poll()
        assert flag.read_text(encoding="ascii").strip() == "gamepad"
        await arbiter.stop()
    asyncio.run(run())


def test_policy_start_uses_fixed_app_suite_even_for_invalid_requested_name(tmp_path):
    async def run():
        seen = []

        async def notice(code, *, severity="info", text="", fields=None):
            seen.append((code, text))

        driver = policy_mod.PolicyDriver(
            "bash -c 'sleep 5'", notice_cb=notice, status_cb=AsyncMock())
        try:
            ok = await driver.start("bad name!")
            assert ok is True
            assert driver.name == "app"
            assert driver.state != "FAIL"
            assert [(c, t) for c, t in seen if c == codes.INFERENCE_STARTED] == [
                (codes.INFERENCE_STARTED, "推理已启动")
            ]
        finally:
            await driver.stop()
    asyncio.run(run())


def test_bridge_normalises_trigger_range_and_sticks():
    from rp_server.drivers.joy_map import normalise

    ranges = {"lt": (0, 255), "lx": (-32767, 32767)}
    # A 0..255 trigger rests at +1 and bottoms at -1, like joy_node reported.
    assert normalise("lt", 0, ranges) == pytest.approx(1.0)
    assert normalise("lt", 255, ranges) == pytest.approx(-1.0)
    # A symmetric stick maps to -1..1 with the existing sign convention.
    assert normalise("lx", -32767, ranges) == pytest.approx(-1.0)
    assert normalise("lx", 32767, ranges) == pytest.approx(1.0)


def test_every_module_byte_compiles():
    """ROS-only modules are never imported by the suite; at least compile them.

    A broken import block in joy_bridge.py once passed every test this way and
    only surfaced when systemd restarted the bridge.
    """
    import pathlib
    import py_compile

    root = pathlib.Path(__file__).resolve().parents[1] / "src" / "rp_server"
    broken = []
    for path in root.rglob("*.py"):
        try:
            py_compile.compile(str(path), doraise=True)
        except py_compile.PyCompileError as exc:
            broken.append(str(exc))
    assert not broken, "\n".join(broken)


def test_boot_marker_is_once_per_boot(tmp_path):
    from rp_server.transport.autostart import claim_boot

    marker = tmp_path / ".autostart-boot"
    assert claim_boot((marker,), "boot-a") is True
    assert claim_boot((marker,), "boot-a") is False
    # A marker from an older boot must not block this boot's single start.
    assert claim_boot((marker,), "boot-b") is True
    assert claim_boot((marker,), "boot-b") is False
    assert claim_boot((marker,), "") is False


def test_boot_marker_race_has_one_winner(tmp_path):
    import threading
    from rp_server.transport.autostart import claim_boot

    marker = tmp_path / ".autostart-boot"
    results = []
    lock = threading.Lock()

    def worker():
        won = claim_boot((marker,), "same-boot")
        with lock:
            results.append(won)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(True) == 1
