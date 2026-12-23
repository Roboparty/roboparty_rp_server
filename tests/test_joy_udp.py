# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""UDP joy driver: one datagram per control frame, not one per field."""

import json

from rp_server.drivers.joy_udp import UdpJoyDriver


class FakeSocket:
    def __init__(self):
        self.sent = []

    def sendto(self, payload, addr):
        self.sent.append(json.loads(payload))


def _driver():
    driver = UdpJoyDriver(host="127.0.0.1", port=9123)
    driver._sock = FakeSocket()
    return driver


def test_control_frame_is_one_datagram():
    driver = _driver()
    driver.send({"lx": 0.5, "lt": -0.25}, {"a": "down"})
    assert driver._sock.sent == [{
        "axes": {"lx": 0.5, "lt": -0.25},
        "buttons": {"a": "down"},
    }]


def test_send_normalises_names_and_clamps_values():
    driver = _driver()
    driver.send({" LX ": 2.0}, {"A": "DOWN", "b": "up"})
    assert driver._sock.sent == [{
        "axes": {"lx": 1.0},
        "buttons": {"a": "down", "b": "up"},
    }]


def test_single_field_paths_publish_one_datagram_each():
    driver = _driver()
    driver.send(axes={"lx": 0.5})
    driver.send(buttons={"a": "down"})
    assert driver._sock.sent == [
        {"axes": {"lx": 0.5}, "buttons": {}},
        {"axes": {"lx": 0.5}, "buttons": {"a": "down"}},
    ]


def test_empty_frame_still_publishes():
    driver = _driver()
    driver.send()
    assert driver._sock.sent == [{"axes": {}, "buttons": {}}]
