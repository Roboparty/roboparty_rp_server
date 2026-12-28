# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 mustaf-osman (https://github.com/mustaf-osman)
# Copyright (C) 2026 wentywenty (https://github.com/wentywenty)

"""subprocess → ros2 launch inference_node"""

import asyncio
import logging
import os
import re
import shutil
import shlex
import signal
import subprocess
import time
import uuid
from pathlib import Path

from ..protocol import notices as codes

logger = logging.getLogger("rp_server.policy")

# ROS 2 package names use underscores. {policy} is replaced with the validated
# PolicyCommand.name before launching.
DEFAULT_LAUNCH_CMD = "ros2 launch roboparty_inference inference.launch.py robot:=rpo policy:={policy}"
_POLICY_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def screen_instance_running(session: str = "inference_session") -> bool:
    """Return True when a live screen session with this name exists."""
    if shutil.which("screen") is None:
        return False
    try:
        result = subprocess.run(
            ["screen", "-ls"], capture_output=True, text=True, timeout=2.0
        )
    except Exception:
        return False
    for line in result.stdout.splitlines():
        if session in line and "(Dead" not in line:
            return True
    return False


class PolicyDriver:
    """Manage ros2 inference_node as a subprocess.

    ``start`` only reports success after the optional readiness callback
    succeeds.  ``stop`` only reports success after the whole process group has
    exited.  A process that exits without an explicit stop is reported as
    ``FAIL`` instead of silently looking like a normal stop.
    """

    def __init__(self, launch_cmd: str = DEFAULT_LAUNCH_CMD, ready_check=None,
                 ready_timeout_s: float = 15.0, lock_path: str | None = None,
                 log_path: str | None = None, lifecycle_cb=None,
                 developer_mode: bool = False, instance_check=None,
                 notice_cb=None, status_cb=None, probe_interval_s: float = 5.0,
                 start_blocked=None, default_policy: str = ""):
        self._launch_cmd = launch_cmd
        self._log_path = log_path
        self._log_file = None
        self._lifecycle_cb = lifecycle_cb
        self._notice_cb = notice_cb
        self._status_cb = status_cb
        self._start_blocked = start_blocked
        self._default_policy = str(default_policy or "").strip()
        self._probe_interval_s = float(probe_interval_s)
        self._probe_task = None
        self._probe_lost = False
        self._ready_reached = False
        self._auto_started = False
        self.session_id = ""
        self._started_at = 0.0
        self._watch_task = None
        self._proc: subprocess.Popen | None = None
        self._name = ""
        self._ready_check = ready_check
        self._ready_timeout_s = ready_timeout_s
        self._lock_path = lock_path
        self._developer_mode = developer_mode
        self._instance_check = instance_check
        self._stop_requested = False
        self._starting = False
        self._stopping = False
        self._lifecycle_lock = asyncio.Lock()
        self._failed = False
        self._exit_code: int | None = None
        self._message = ""
        self._updated_at_ms = int(time.time() * 1000)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self, name: str = "", auto: bool = False) -> bool:
        async with self._lifecycle_lock:
            try:
                return await self._start(name, auto)
            except asyncio.CancelledError:
                await self._cleanup_cancelled_start()
                raise

    async def _cleanup_cancelled_start(self) -> None:
        """A cancelled start must not leave an untracked inference process."""
        self._cancel_probe()
        if self._proc is not None:
            await self._terminate()
            self._proc = None
        self._starting = False
        self._stopping = False
        self._message = "stopped"
        self._updated_at_ms = int(time.time() * 1000)
        self._close_log()

    async def _start(self, name: str = "", auto: bool = False) -> bool:
        if self._proc is not None:
            if self._proc.poll() is None:
                # 进程活着但就绪服务失联：人工重启就是要换掉它，直接拒绝会让按钮永远无效。
                if not self._probe_lost:
                    return False
                await self._terminate()
                self._proc = None
            else:
                try:
                    self._proc.wait()
                except Exception:
                    pass
        self._close_log()
        self._proc = None
        self._failed = False
        self._exit_code = None
        self._stop_requested = False
        self._ready_reached = False
        self._probe_lost = False
        self._auto_started = bool(auto)
        self._starting = True
        self._stopping = False
        self._message = "starting"
        self._updated_at_ms = int(time.time() * 1000)
        await self._sync_status()

        policy = str(name or "").strip() or self._default_policy
        if not policy:
            return await self._fail_start(
                "no policy configured",
                "推理启动失败：未指定策略，且未配置 robot.auto_start_policy",
                reason="no_policy")
        if not _POLICY_NAME.fullmatch(policy):
            logger.error("invalid policy name: %r", name, extra={"event_type": "policy"})
            return await self._fail_start(
                "invalid policy name", f"推理启动失败：policy 名称非法（{name!r}）")
        if self._start_blocked is not None and self._start_blocked():
            # 急停闩锁对**所有**启动入口生效（WS、/debug、开机自启），不靠调用方各查一遍。
            return await self._fail_start(
                "software stop latched", "推理启动失败：急停闩锁中，请先解除",
                reason="estopped")
        if self._lock_path and not self._developer_mode:
            # A just-crashed inference releases its lock a few seconds later;
            # an operator restart should wait for it instead of failing once.
            if not await self._wait_for_lock():
                return await self._fail_start(
                    "control lock busy", "推理启动失败：控制锁被占用",
                    reason="control_lock")
        if self._proc is None and self._instance_check is not None and self._instance_check():
            # PRD: repeated start returns the existing instance or an explicit
            # conflict; never kill an existing inference just to restart it.
            return await self._fail_start(
                "inference instance already running", "推理启动失败：已有推理实例在运行",
                reason="instance_exists")

        self.session_id = uuid.uuid4().hex
        self._started_at = time.time()
        self._name = policy
        self._emit("starting", policy=policy)
        command = self._launch_cmd
        if "{policy}" in command:
            command = command.replace("{policy}", policy)
        elif re.search(r"policy:=\S+", command):
            command = re.sub(r"policy:=\S+", f"policy:={policy}", command)
        env = os.environ.copy()
        # Default to affinity mode so inference can start as robo without
        # passwordless sudo; isolated cpuset mode remains opt-in through the
        # service environment (ROBOT_CONTROL_ISOLATION=isolated).
        if not env.get("ROBOT_CONTROL_ISOLATION"):
            env["ROBOT_CONTROL_ISOLATION"] = "affinity"
        if self._developer_mode:
            logger.warning("DEVELOPER MODE: bypassing control lock %s",
                           self._lock_path, extra={"event_type": "policy"})
            # start_robot.sh checks this and skips its own lock acquisition.
            env["ROBOPARTY_CONTROL_LOCK_HELD"] = "1"
        elif self._lock_path:
            command = self._locked_command(self._lock_path, command)
        if self._log_path:
            Path(self._log_path).parent.mkdir(parents=True, exist_ok=True)
            self._log_file = open(self._log_path, "ab", buffering=0)
            logger.info("policy log: %s", self._log_path, extra={"event_type": "policy"})
        try:
            self._proc = subprocess.Popen(
                command, shell=True, env=env,
                stdout=self._log_file or subprocess.DEVNULL,
                stderr=subprocess.STDOUT if self._log_file else subprocess.DEVNULL,
                # Put the shell and all ros2-launched children in one process
                # group so stop() can terminate the whole tree.
                start_new_session=True,
            )
            self._name = policy
            logger.info("policy started: %s (pid %d)", policy, self._proc.pid,
                        extra={"event_type": "policy"})
            self._watch_task = asyncio.create_task(self._watch(self._proc))
        except Exception as exc:
            self._close_log()
            logger.error("policy start failed: %s", exc, extra={"event_type": "policy"})
            return await self._fail_start(
                "start failed", f"推理启动失败：{exc}",
                reason="start_error", error=str(exc))

        if self._lock_path and not self._developer_mode:
            await asyncio.sleep(0.5)
            if self._proc is None or self._proc.poll() is not None:
                logger.error("policy failed to acquire control lock: %s", self._lock_path,
                             extra={"event_type": "policy"})
                self._proc = None
                self._name = ""
                return await self._fail_start(
                    "control lock busy", "推理启动失败：控制锁被占用",
                    reason="control_lock")

        if self._ready_check is not None and not await self._wait_ready():
            logger.error("policy readiness failed: %s", policy, extra={"event_type": "policy"})
            await self._terminate()
            self._proc = None
            self._name = ""
            return await self._fail_start(
                "readiness probe failed", "推理启动失败：就绪服务未在超时内出现",
                reason="readiness")
        self._starting = False
        self._ready_reached = True
        self._message = "ready"
        self._updated_at_ms = int(time.time() * 1000)
        self._emit("running")
        await self._notify(codes.INFERENCE_STARTED, "info",
                           f"推理已启动（{policy}）", policy=policy)
        await self._sync_status()
        if self._ready_check is not None and self._probe_interval_s > 0:
            self._probe_task = asyncio.create_task(self._probe_loop(self._proc))
        return True

    async def _fail_start(self, message: str, text: str, **extra) -> bool:
        """Record a failed start, tell the pad, and always return False."""
        self._starting = False
        self._failed = True
        self._message = message
        self._updated_at_ms = int(time.time() * 1000)
        self._emit("failed", **extra)
        await self._notify(codes.INFERENCE_START_FAILED, "error", text)
        await self._sync_status()
        return False

    async def _wait_for_lock(self, timeout_s: float = 10.0) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while loop.time() < deadline:
            try:
                result = await asyncio.to_thread(
                    subprocess.run,
                    ["flock", "-n", self._lock_path, "true"],
                    capture_output=True, timeout=2,
                )
            except (OSError, subprocess.SubprocessError):
                return False
            if result.returncode == 0:
                return True
            await asyncio.sleep(0.3)
        return False

    @staticmethod
    def _locked_command(lock_path: str, command: str) -> str:
        return "flock -n {} env ROBOPARTY_CONTROL_LOCK_HELD=1 bash -c {}".format(
            shlex.quote(lock_path), shlex.quote(command))

    async def _watch(self, proc) -> None:
        code = await asyncio.to_thread(proc.wait)
        if self._proc is not proc or self._stop_requested:
            return
        self._exit_code = code
        self._failed = True
        self._message = f"exited unexpectedly (code {code})"
        self._updated_at_ms = int(time.time() * 1000)
        self._emit("failed", reason="exited", exit_code=code)
        if not self._ready_reached:
            # start() reports this as INFERENCE_START_FAILED; a second
            # "exited" notice for a process that never ran is noise.
            await self._sync_status()
            return
        reason = self._tail_reason()
        duration = round(time.time() - self._started_at, 1) if self._started_at else 0
        text = f"推理已退出（code {code}，运行 {duration}s）"
        if reason:
            text += f"：{reason}"
        await self._notify(codes.INFERENCE_EXITED, "error", text,
                           exit_code=code, duration_s=duration)
        await self._sync_status()
        self._close_log()

    def _cancel_probe(self) -> None:
        task, self._probe_task = self._probe_task, None
        if task is not None and not task.done():
            task.cancel()

    def _cancel_watch(self) -> None:
        task, self._watch_task = self._watch_task, None
        if task is not None and not task.done():
            task.cancel()

    async def _wait_ready(self) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._ready_timeout_s
        while loop.time() < deadline:
            if self._proc is None or self._proc.poll() is not None:
                self._exit_code = self._proc.returncode if self._proc else None
                return False
            try:
                if await self._ready_check():
                    return True
            except Exception as exc:
                logger.warning("policy readiness probe failed: %s", exc, extra={"event_type": "policy"})
            await asyncio.sleep(0.2)
        return False

    async def stop(self) -> bool:
        async with self._lifecycle_lock:
            return await self._stop()

    async def _stop(self) -> bool:
        proc = self._proc
        if proc is None:
            return True
        self._emit("stopping")
        await self._sync_status()
        self._cancel_watch()
        self._cancel_probe()
        self._stop_requested = True
        self._stopping = True
        if proc.poll() is None:
            try:
                self._signal_group(proc, signal.SIGTERM)
                try:
                    await asyncio.to_thread(proc.wait, 5)
                except subprocess.TimeoutExpired:
                    logger.warning("policy did not exit in 5s, sending SIGKILL", extra={"event_type": "policy"})
                    self._signal_group(proc, signal.SIGKILL)
                    await asyncio.to_thread(proc.wait)
            except Exception as exc:
                logger.warning("policy stop error: %s", exc, extra={"event_type": "policy"})
                self._stop_requested = False
                self._failed = True
                self._stopping = False
                self._message = f"stop failed: {exc}"
                self._updated_at_ms = int(time.time() * 1000)
                self._emit("failed", reason="stop_error", error=str(exc))
                return False
        self._exit_code = proc.returncode
        self._proc = None
        self._stopping = False
        self._message = "stopped"
        self._updated_at_ms = int(time.time() * 1000)
        await self._notify(codes.INFERENCE_STOPPED, "info", "推理已停止")
        await self._sync_status()
        self._emit("stopped", exit_code=self._exit_code,
                   duration_s=round(time.time() - self._started_at, 3))
        self._name = ""
        self._close_log()
        return True

    async def _terminate(self) -> bool:
        proc = self._proc
        if proc is None:
            return True
        self._cancel_watch()
        try:
            if proc.poll() is None:
                self._signal_group(proc, signal.SIGTERM)
                try:
                    await asyncio.to_thread(proc.wait, 5)
                except subprocess.TimeoutExpired:
                    self._signal_group(proc, signal.SIGKILL)
                    await asyncio.to_thread(proc.wait)
            self._exit_code = proc.returncode
            self._close_log()
            return True
        except Exception as exc:
            logger.warning("policy terminate error: %s", exc, extra={"event_type": "policy"})
            return False

    def _emit(self, phase: str, **extra) -> None:
        payload = {"policy": self._name, **extra}
        logger.info("inference lifecycle: phase=%s policy=%s session=%s",
                    phase, self._name, self.session_id,
                    extra={"event_type": "inference",
                           "inference_session_id": self.session_id,
                           "phase": phase})
        callback = self._lifecycle_cb
        if callback is not None:
            try:
                callback(phase, self.session_id, self._name, payload)
            except Exception as exc:
                logger.warning("inference lifecycle callback failed: %s", exc)

    async def _notify(self, code: str, severity: str, text: str, **fields) -> None:
        callback = self._notice_cb
        if callback is None:
            return
        try:
            await callback(code, severity=severity, text=text, fields=fields)
        except Exception as exc:
            logger.warning("inference notice failed: %s", exc)

    async def _sync_status(self) -> None:
        callback = self._status_cb
        if callback is None:
            return
        try:
            await callback()
        except Exception as exc:
            logger.warning("inference status update failed: %s", exc)

    def _tail_reason(self, limit: int = 2048) -> str:
        """Last error-looking line from policy.log, for a one-line summary."""
        if not self._log_path:
            return ""
        try:
            with open(self._log_path, "rb") as stream:
                stream.seek(0, os.SEEK_END)
                size = stream.tell()
                stream.seek(max(0, size - limit))
                text = stream.read().decode("utf-8", "replace")
        except OSError:
            return ""
        marker = ("traceback", "error", "exception", "failed", "cannot", "no such")
        for line in reversed(text.splitlines()):
            stripped = line.strip()
            if stripped and any(word in stripped.lower() for word in marker):
                return stripped[:200]
        return ""

    async def _probe_loop(self, proc) -> None:
        """Report an inference that is still alive but no longer serving."""
        while self._proc is proc and proc.poll() is None:
            await asyncio.sleep(self._probe_interval_s)
            if self._proc is not proc or proc.poll() is not None:
                return
            try:
                ready = await self._ready_check()
            except Exception:
                ready = False
            if ready:
                if self._probe_lost:
                    self._probe_lost = False
                    await self._notify(codes.INFERENCE_RECOVERED, "info",
                                       "推理服务已恢复")
                    await self._sync_status()
                continue
            if not self._probe_lost:
                self._probe_lost = True
                await self._notify(
                    codes.INFERENCE_LOST, "warning",
                    "推理进程还在，但就绪服务已失联，请检查推理节点")
                await self._sync_status()

    def _close_log(self) -> None:
        if self._log_file is not None:
            try:
                self._log_file.close()
            except OSError:
                pass
            self._log_file = None

    @staticmethod
    def _signal_group(proc: subprocess.Popen, sig: int) -> None:
        """Signal the whole process group, falling back to the shell only."""
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.send_signal(sig)
            except (ProcessLookupError, OSError):
                pass

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    @property
    def developer_mode(self) -> bool:
        return self._developer_mode

    @property
    def failed(self) -> bool:
        if self._proc is not None and self._proc.poll() is not None and not self._stop_requested:
            return True
        return self._failed

    @property
    def state(self) -> str:
        if self._starting:
            return "STARTING"
        if self._stopping:
            return "STOPPING"
        if self._proc is not None and self._proc.poll() is None:
            return "RUNNING"
        if self._failed or (self._proc is not None and not self._stop_requested):
            if self._proc is not None and self._proc.poll() is not None:
                self._exit_code = self._proc.returncode
                self._message = f"exited unexpectedly (code {self._proc.returncode})"
                self._updated_at_ms = int(time.time() * 1000)
            return "FAIL"
        return "STOPPED"

    @property
    def name(self) -> str:
        return self._name

    @property
    def pid(self) -> int:
        return self._proc.pid if self._proc is not None else 0

    @property
    def exit_code(self) -> int:
        return self._exit_code if self._exit_code is not None else -1

    @property
    def message(self) -> str:
        return self._message

    @property
    def auto_started(self) -> bool:
        return self._auto_started

    @property
    def exited_unexpectedly(self) -> bool:
        return self._exit_code is not None and not self._stop_requested

    @property
    def probe_lost(self) -> bool:
        """Process is alive but the readiness service stopped answering."""
        return self._probe_lost

    @property
    def started_at_ms(self) -> int:
        return int(self._started_at * 1000) if self._started_at else 0

    @property
    def updated_at_ms(self) -> int:
        return self._updated_at_ms
