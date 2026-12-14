# SPDX-License-Identifier: GPL-3.0
"""Best-effort ROS 2 readiness probes used by the policy driver."""

import asyncio
import logging
import os
import shlex
import shutil
import subprocess
from pathlib import Path

logger = logging.getLogger("rp_server.ros_probe")

ROS_SETUP_CANDIDATES = ("humble", "jazzy")
_env_cache = None


def _ros_setup(root: str | Path = "/opt/ros") -> str:
    """Pick the ROS 2 setup script to source: ROS_SETUP, ROS_DISTRO, then a default."""
    explicit = os.environ.get("ROS_SETUP", "").strip()
    if explicit:
        return explicit
    root = Path(root)
    distro = os.environ.get("ROS_DISTRO", "").strip()
    for name in (distro,) if distro else ROS_SETUP_CANDIDATES:
        candidate = root / name / "setup.bash"
        if candidate.is_file():
            return str(candidate)
    return ""


def _ros_env():
    """Return an environment where ``ros2`` exists.

    The unit starts rp_server as a normal user whose PATH has no ROS CLI, so
    /opt/ros/*/setup.bash has to be sourced. Doing it here keeps rp_server
    self-contained instead of relying on a helper from another package.
    """
    global _env_cache
    if _env_cache is not None:
        return _env_cache
    env = os.environ.copy()
    setup = _ros_setup()
    if setup:
        try:
            proc = subprocess.run(
                ["bash", "-c", f". {shlex.quote(setup)} >/dev/null 2>&1; env -0"],
                capture_output=True, timeout=10,
            )
            if proc.returncode == 0 and proc.stdout:
                for item in proc.stdout.split(b"\0"):
                    if b"=" not in item:
                        continue
                    key, value = item.split(b"=", 1)
                    env[key.decode()] = value.decode(errors="replace")
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("ROS environment resolution failed: %s", exc)
    _env_cache = env
    return env


async def services(timeout_s: float = 5.0):
    """Return the current service names, or None when ROS is unavailable."""
    # Resolving the ROS environment shells out once and can take a few
    # seconds on a cold boot; keep it off the event loop.
    env = await asyncio.to_thread(_ros_env)
    if not shutil.which("ros2", path=env.get("PATH")):
        logger.warning("ros2 not found; readiness probe skipped")
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            "ros2", "service", "list",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
    except Exception as exc:
        logger.warning("ros2 service list failed to start: %s", exc)
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout_s)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        logger.warning("ros2 service list timed out")
        return None
    if proc.returncode != 0:
        return None
    return {line.strip() for line in out.decode(errors="replace").splitlines() if line.strip()}


def service_ready_check(name: str, timeout_s: float = 5.0):
    """Build an async check for a service such as ``start_inference``."""

    target = name if name.startswith("/") else "/" + name

    async def check() -> bool:
        current = await services(timeout_s)
        if current is None:
            # Cannot verify readiness without ROS. Reporting success here would
            # claim STATE_RUNNING for a process that may not be accepting
            # control, so fail closed instead.
            logger.error("readiness probe unavailable: ros2 not found")
            return False
        return target in current or target.lstrip("/") in current

    check.__name__ = f"service_ready_check({target})"
    return check
