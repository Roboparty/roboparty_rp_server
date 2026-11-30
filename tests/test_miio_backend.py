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


def test_read_loop_survives_malformed_frame():
    backend = MiioBackend({"miio": {"enabled": True}})
    good = encode_frame(MSG_STATUS_RESP, b'{"battery": {"soc": 55}}', 3)
    chunks = [b"\x00\x11", good]

    class Reader:
        async def read(self, _size):
            if chunks:
                return chunks.pop(0)
            raise ConnectionError("closed")

    async def run():
        try:
            await backend._read_loop(Reader())
        except ConnectionError:
            pass

    asyncio.run(run())
    assert backend._status["battery"]["soc"] == 55


def test_run_reconnects_after_read_loop_exit(monkeypatch):
    import pytest
    from rp_server.drivers import miio as miio_mod

    if miio_mod.serial_asyncio is None:
        pytest.skip("pyserial-asyncio not installed")

    opens = []

    class Reader:
        async def read(self, _size):
            return b""  # EOF -> ConnectionError

    class Writer:
        def write(self, _data):
            pass

        async def drain(self):
            pass

        def close(self):
            pass

        async def wait_closed(self):
            pass

    async def fake_open(url, baudrate):
        opens.append(url)
        return Reader(), Writer()

    monkeypatch.setattr(
        miio_mod.serial_asyncio, "open_serial_connection", fake_open)
    backend = MiioBackend({"miio": {"enabled": True, "reconnect_s": 0.1}})

    async def run():
        task = asyncio.create_task(backend._run())
        try:
            for _ in range(50):
                if len(opens) >= 2:
                    break
                await asyncio.sleep(0.05)
        finally:
            backend._stop.set()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(run())
    assert len(opens) >= 2
