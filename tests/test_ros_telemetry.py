# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from rp_server.drivers.imu_udp import UdpImuDriver
from rp_server.monitors.imu import ImuSource
from rp_server.monitors.manager import TelemetryMonitor
from rp_server.protocol.codec import Envelope
from rp_server.ros_bridge import encode_imu
from rp_server.transport.json_gateway import telemetry_json


def test_bridge_loopback_and_expiry(monkeypatch):
    clock = Mock(return_value=10.0)
    monkeypatch.setattr('time.monotonic', clock)
    msg = SimpleNamespace(orientation=SimpleNamespace(x=0, y=0, z=0.6, w=0.8),
                          angular_velocity=SimpleNamespace(x=-1, y=0, z=2))
    imu = UdpImuDriver(('127.0.0.1', 0))
    assert imu.init({}) and not imu.ready
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            addr = imu._sock.getsockname()
            sender.sendto(b'bad', addr)
            sender.sendto(encode_imu(msg), addr)
            sample = telemetry_json(ImuSource._message(imu.read()))
            assert sample['quat'] == [0.8, 0, 0, 0.6]
            assert sample['ang_vel'] == [-1, 0, 2]
            assert 'temp' not in sample and 'lin_acc' not in sample
            assert imu.ready and imu.read() is None
            sender.sendto(encode_imu(msg), addr)
            clock.return_value += 2
            assert not imu.ready and imu.read() is None
            msg.orientation.w = float('nan')
            sender.sendto(encode_imu(msg), addr)
            assert imu.read() is None
            msg.orientation.w = 0.8
            sender.sendto(encode_imu(msg), addr)
            assert imu.read() and imu.ready
    finally:
        imu.deinit()
    assert not imu.ready


@pytest.mark.asyncio
async def test_ws_limits_preserve_recording(monkeypatch):
    recorder = Mock()
    monitor = TelemetryMonitor(None, None, None, {}, recorder=recorder)
    queue = asyncio.Queue()
    monitor.add_client(queue)
    imu, battery = Envelope(), Envelope()
    imu.imu.w = 1
    battery.battery.temp = 30
    clock = Mock()
    monkeypatch.setattr('rp_server.monitors.manager.time', SimpleNamespace(monotonic=clock))
    for tick in range(100):
        clock.return_value = tick / 50
        await monitor.broadcast(imu)
        await monitor.broadcast(battery)
    assert recorder.record.call_count == 200
    sent = [queue.get_nowait() for _ in range(queue.qsize())]
    assert sent.count(imu) == 20
    assert sent.count(battery) == 2


@pytest.mark.asyncio
async def test_slow_socket_drops_imu_after_pause():
    monitor = TelemetryMonitor(None, None, None, {})
    queue = asyncio.Queue()
    sample = ImuSource._message({'quat': [1, 0, 0, 0], 'ang_vel': [0, 0, 0]})
    queue.put_nowait(sample)
    battery = Envelope()
    battery.battery.soc = 42
    queue.put_nowait(battery)
    assert await monitor.next_for_client(queue) is battery
