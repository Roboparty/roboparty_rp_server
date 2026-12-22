# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""LED compatibility layer, color-sequence timing, cancellation and pairing manager."""

import asyncio
import base64
import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from rp_server.auth.pairing import PairingError, PairingManager
from rp_server.drivers.leds import (
    LampController,
    LedBackend,
    RobopartyLedBackend,
    build_lamp_controller,
)


class FakeLedBackend(LedBackend):
    def __init__(self, available=True):
        self.available = available
        self.events = []

    def set_color(self, rgb):
        self.events.append(("color", tuple(rgb)))

    def all_off(self):
        self.events.append(("off",))

    def restore_default(self):
        self.events.append(("restore",))


def make_sleep(events):
    async def sleep(duration):
        events.append(("sleep", duration))
        await asyncio.sleep(0)
    return sleep


EXPECTED_PATTERN = [
    ("off",),
    ("sleep", 3.0),
    ("color", (255, 0, 0)),
    ("sleep", 1.5),
    ("off",),
    ("sleep", 0.5),
    ("color", (255, 0, 0)),
    ("sleep", 1.5),
    ("off",),
    ("sleep", 0.5),
    ("color", (0, 0, 255)),
    ("sleep", 1.5),
    ("off",),
    ("sleep", 0.5),
    ("color", (0, 255, 0)),
    ("sleep", 1.5),
    ("off",),
]


def test_lamp_controller_sequence_timing_replay_and_release():
    async def run():
        backend = FakeLedBackend()
        sleep = make_sleep(backend.events)
        lamp = LampController(backend, sleep=sleep)
        assert lamp.available
        assert lamp.timing == {"prepareS": 3.0, "onS": 1.5, "gapS": 0.5, "count": 4}

        await lamp.take_over()
        task = lamp.start_playback(["red", "red", "blue", "green"])
        await task
        # Adjacent repeats are displayed as two separate red flashes, with an
        # initial all-off preparation and an explicit off gap between flashes.
        assert backend.events == EXPECTED_PATTERN
        assert lamp.active
        # No auto-loop: nothing else happens after the single sequence.
        await asyncio.sleep(0)
        assert backend.events == EXPECTED_PATTERN

        before = len(backend.events)
        replay_task = await lamp.replay(["red", "red", "blue", "green"])
        await replay_task
        assert backend.events[before:] == EXPECTED_PATTERN

        await lamp.release()
        assert backend.events[-1] == ("restore",)
        assert backend.events[-2] == ("off",)
        assert not lamp.active
        # Idempotent release: no second service restart.
        restores = backend.events.count(("restore",))
        await lamp.release()
        assert backend.events.count(("restore",)) == restores

    asyncio.run(run())


def test_lamp_playback_is_nonblocking_cancellable_and_replaces_stale_playback():
    async def run():
        backend = FakeLedBackend()
        gates = []
        calls = []

        async def gated_sleep(duration):
            calls.append(duration)
            gate = asyncio.Event()
            gates.append(gate)
            await gate.wait()

        lamp = LampController(backend, sleep=gated_sleep)
        await lamp.take_over()
        assert backend.events == [("off",)]
        first = lamp.start_playback(["red", "yellow", "blue", "green"])
        # Playback is scheduled in the background and returns immediately.
        await asyncio.sleep(0)
        assert not first.done()
        assert backend.events == [("off",)]
        assert calls == [3.0]

        # Replay cancels the pending first run before any color is written.
        second = await lamp.replay(["blue", "green", "blue", "green"])
        await asyncio.sleep(0)
        assert first.cancelled()
        assert backend.events == [("off",), ("off",)]
        assert calls == [3.0, 3.0]

        # Let the new preparation and first color run, then cancel mid-flash.
        gates[-1].set()
        for _ in range(200):
            if ("color", (0, 0, 255)) in backend.events:
                break
            await asyncio.sleep(0.005)
        assert ("color", (0, 0, 255)) in backend.events
        assert ("color", (255, 0, 0)) not in backend.events
        assert not second.done()

        release = asyncio.create_task(lamp.release())
        await asyncio.wait_for(release, timeout=0.5)
        assert second.cancelled()
        assert not lamp.active
        assert backend.events[-1] == ("restore",)
        assert ("color", (255, 255, 0)) not in backend.events

    asyncio.run(run())


def test_roboparty_backend_capability_and_service_restore(tmp_path):
    device = tmp_path / "ws2812"
    device.write_text("", encoding="utf-8")
    calls = []

    class FakeController:
        def __init__(self):
            self.colors = []
            self.off = 0

        def set_color(self, colors):
            self.colors.append(colors)

        def all_off(self):
            self.off += 1

    controller = FakeController()
    runs = []

    def runner(*args, **kwargs):
        runs.append((args, kwargs))
        return type("Proc", (), {"returncode": 0, "stderr": ""})()

    backend = RobopartyLedBackend(
        device_path=str(device),
        restore_service="robopi-ws2812-white.service",
        runner=runner,
        controller_factory=lambda: controller,
    )
    assert backend.available
    backend.set_color((10, 20, 30))
    assert controller.colors == [[[10, 20, 30]] * 12]
    backend.all_off()
    assert controller.off == 1
    backend.restore_default()
    assert runs[0][0][0] == ["systemctl", "restart", "robopi-ws2812-white.service"]

    missing = RobopartyLedBackend(
        device_path=str(tmp_path / "missing"), runner=runner,
        controller_factory=lambda: controller)
    assert not missing.available
    disabled = RobopartyLedBackend(enabled=False, device_path=str(device))
    assert not disabled.available

    def broken():
        raise OSError("busy")

    broken_backend = RobopartyLedBackend(
        device_path=str(device), runner=runner, controller_factory=broken)
    assert not broken_backend.available


def test_build_lamp_controller_injects_fake_backend():
    backend = FakeLedBackend(available=False)
    lamp = build_lamp_controller({"leds": {"backend": backend, "prepare_s": 0.1}})
    assert lamp.backend is backend
    assert not lamp.available
    assert lamp.timing["prepareS"] == 0.1


def test_color_sequence_generation_allows_adjacent_repeats_and_validation(tmp_path):
    manager = PairingManager(
        tmp_path / "apps.json", now=lambda: 100.0,
        color_rng=lambda colors: "red")
    public = base64.b64encode(ec.generate_private_key(ec.SECP256R1()).public_key()
                              .public_bytes(serialization.Encoding.DER,
                                            serialization.PublicFormat.SubjectPublicKeyInfo)
                              ).decode()
    session = manager.start_session(public, "pad", "color")
    assert session["method"] == "color"
    assert session["sequence"] == ["red", "red", "red", "red"]
    session_id = session["sessionId"]
    assert manager.replay_sequence(session_id, public) == ["red"] * 4

    with pytest.raises(PairingError) as exc:
        manager.submit_color(session_id, public, ["red", "red"])
    assert exc.value.code == "INVALID_PARAMS"

    with pytest.raises(PairingError) as exc:
        manager.submit_code(session_id, public, "123456")
    assert exc.value.code == "PAIR_METHOD_UNSUPPORTED"

    with pytest.raises(PairingError) as exc:
        manager.submit_color(session_id, public, ["red", "red", "red", "blue"])
    assert exc.value.code == "PAIR_COLOR_INVALID"
    app = manager.submit_color(session_id, public, ["red", "red", "red", "red"])
    assert app["appKeyId"]
    stored = json.loads((tmp_path / "apps.json").read_text())
    assert app["appKeyId"] in stored
