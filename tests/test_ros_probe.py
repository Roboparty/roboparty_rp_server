# SPDX-License-Identifier: GPL-3.0
"""Readiness probes must fail closed when ROS cannot be queried."""

import asyncio

from rp_server.drivers import ros_probe


def test_readiness_fails_closed_without_ros(monkeypatch):
    async def no_ros(timeout_s=5.0):
        return None

    monkeypatch.setattr(ros_probe, "services", no_ros)
    check = ros_probe.service_ready_check("start_inference")
    assert asyncio.run(check()) is False


def test_readiness_checks_service_name(monkeypatch):
    async def fake_services(timeout_s=5.0):
        return {"/start_inference"}

    monkeypatch.setattr(ros_probe, "services", fake_services)
    check = ros_probe.service_ready_check("start_inference")
    assert asyncio.run(check()) is True

    missing = ros_probe.service_ready_check("not_running")
    assert asyncio.run(missing()) is False


def test_ros_setup_prefers_env_then_distro(tmp_path, monkeypatch):
    monkeypatch.delenv("ROS_SETUP", raising=False)
    monkeypatch.delenv("ROS_DISTRO", raising=False)
    assert ros_probe._ros_setup(str(tmp_path)) == ""

    jazzy = tmp_path / "jazzy" / "setup.bash"
    jazzy.parent.mkdir()
    jazzy.write_text("", encoding="utf-8")
    assert ros_probe._ros_setup(str(tmp_path)) == str(jazzy)

    # An explicit distro must not silently fall back to another one.
    monkeypatch.setenv("ROS_DISTRO", "humble")
    assert ros_probe._ros_setup(str(tmp_path)) == ""

    humble = tmp_path / "humble" / "setup.bash"
    humble.parent.mkdir()
    humble.write_text("", encoding="utf-8")
    assert ros_probe._ros_setup(str(tmp_path)) == str(humble)

    monkeypatch.setenv("ROS_SETUP", "/custom/setup.bash")
    assert ros_probe._ros_setup(str(tmp_path)) == "/custom/setup.bash"
