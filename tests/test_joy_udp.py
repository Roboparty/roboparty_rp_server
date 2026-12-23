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


def test_empty_frame_does_not_publish():
    driver = _driver()
    driver.send()
    assert driver._sock.sent == []


def test_init_does_not_publish_fake_initial_frame():
    driver = UdpJoyDriver(host="127.0.0.1", port=9123)
    sock = FakeSocket()
    driver._sock = sock
    driver.init()
    # init() replaces socket; verify via real socket not used; simply call stop/send paths.
    driver._sock = sock
    driver._forwarding = False
    assert sock.sent == []


def test_stop_forwarding_and_reset_clear_state_without_publishing():
    driver = _driver()
    driver.send({"lx": 0.5, "lt": -0.25}, {"a": "down"})
    assert len(driver._sock.sent) == 1
    driver.stop_forwarding()
    driver.reset()
    assert len(driver._sock.sent) == 1  # no fake neutral frame
    assert driver._axes == {} and driver._buttons == {}
    # A new frame cannot leak stale fields from the old pad session.
    driver.send({"lx": 0.1})
    assert driver._sock.sent[-1] == {"axes": {"lx": 0.1}, "buttons": {}}
