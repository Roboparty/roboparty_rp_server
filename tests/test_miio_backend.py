# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

import asyncio

from rp_server.drivers.miio import (
    FrameDecoder,
    MiioBackend,
    MiioFrameError,
    MockMiioBackend,
    MSG_STATUS_RESP,
    encode_frame,
    parse_status,
)


def test_frame_roundtrip_and_incremental_decode():
    frame = encode_frame(MSG_STATUS_RESP, b'{"battery": {"soc": 87}}', 7)
    decoder = FrameDecoder()

    assert decoder.feed(frame[:5]) == []
    frames = decoder.feed(frame[5:])
    assert len(frames) == 1
    msg_type, seq, payload = frames[0]
    assert msg_type == MSG_STATUS_RESP
    assert seq == 7
    assert parse_status(payload)["battery"]["soc"] == 87


def test_bad_crc_is_rejected():
    frame = bytearray(encode_frame(MSG_STATUS_RESP, b"{}", 1))
    frame[-1] ^= 0xFF
    decoder = FrameDecoder()
    try:
        decoder.feed(bytes(frame))
    except MiioFrameError as exc:
        assert "crc" in str(exc)
    else:
        raise AssertionError("corrupt frame accepted")


def test_disabled_backend_is_degraded():
    backend = MiioBackend({"miio": {"enabled": False}})

    async def run():
        assert await backend.start() is False
        data = await backend.read()
        assert data["enabled"] is False
        assert data["online"] is False
        await backend.stop()

    asyncio.run(run())


def test_mock_backend_exposes_battery_and_module_status():
    backend = MockMiioBackend({
        "battery": {"soc": 80, "voltage": 48.0},
        "module": {"state": "online", "firmware": "1.2.3"},
        "online": True,
    })

    async def run():
        assert await backend.start() is True
        data = await backend.read()
        assert data["online"] is True
        assert data["battery"]["soc"] == 80
        assert data["module"]["state"] == "online"
        assert await backend.request_scene("pause") is True
        await backend.stop()

    asyncio.run(run())
