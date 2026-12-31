# SPDX-License-Identifier: GPL-3.0
"""Connection-bound control ownership with independent input freshness."""

import asyncio
import logging
import math
import threading
import time

logger = logging.getLogger("rp_server.control")


class ControlError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class ControlLease:
    def __init__(self, handler, ttl_s=3.0, input_timeout_s=0.5, now=time.monotonic,
                 blocked=None, signal_lost=None, fault_cb=None):
        if not all(math.isfinite(v) and v > 0 for v in (ttl_s, input_timeout_s)):
            raise ValueError("control timeouts must be positive finite seconds")
        self.handler = handler
        self.ttl_s = ttl_s
        self.input_timeout_s = input_timeout_s
        self.now = now
        self.blocked = blocked
        # Structured hook reserved for a future "pad signal lost" event.
        # rp_server currently stops forwarding; a robot motion node can later
        # subscribe to this event when it supports one.
        self.signal_lost = signal_lost
        self.fault_cb = fault_cb
        self.owner = None
        self.deadline = 0.0
        self.last_input = None
        # Lease state is only ever mutated synchronously, so a re-entrant
        # thread lock lets the synchronous stop latch share the same
        # critical section without holding it across await points.
        self._lock = threading.RLock()
        self._stop_lock = asyncio.Lock()
        self.fault = False
        self.stopped = False
        self._stopping = False
        self._stop_requests = 0
        self._inflight = 0
        self._owner_generation = 0

    def status(self, status):
        return {"type": "lease", "status": status,
                "ttl_ms": round(self.ttl_s * 1000),
                "input_timeout_ms": round(self.input_timeout_s * 1000)}

    def _clear_owner_locked(self):
        if self.owner is not None:
            self.owner = None
            self._owner_generation += 1
            self._inflight = 0
        self.last_input = None

    def _halt_pad_forwarding(self) -> None:
        """Stop forwarding pad input without publishing a neutral/default frame."""
        joy = getattr(self.handler, "joy", None)
        if joy is None:
            return
        halt = getattr(joy, "stop_forwarding", None)
        if callable(halt):
            halt()
        else:  # test doubles / legacy drivers without stop_forwarding
            reset = getattr(joy, "reset", None)
            if callable(reset):
                reset()

    def _notify_signal_lost(self, reason: str) -> None:
        callback = self.signal_lost
        if callback is None:
            return
        try:
            callback(reason)
        except Exception as exc:
            logger.warning("pad signal-lost hook failed: %s", exc)

    def latch_stop(self) -> None:
        """Latch a software stop synchronously on the receive path.

        The process exit runs in a background task; this only makes subsequent
        acquire/control requests fail immediately and stops pad forwarding.
        """
        with self._lock:
            self.stopped = True
            self._clear_owner_locked()
            self._halt_pad_forwarding()
        self._notify_signal_lost("stop_latched")

    async def _perform_stop_serialized(self):
        try:
            async with self._stop_lock:
                await self._perform_stop("software-stop")
        finally:
            with self._lock:
                self._stop_requests = max(0, self._stop_requests - 1)
                self._stopping = self._stop_requests > 0

    @staticmethod
    def _log_detached_stop(task):
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning("software stop finished after caller cancelled: %s", exc,
                           extra={"event_type": "lease"})

    async def _perform_stop(self, reason):
        with self._lock:
            self._clear_owner_locked()
            self._halt_pad_forwarding()
        # Keep ownership unavailable until stopping has finished, including failures.
        logger.info("control released: reason=%s", reason, extra={"event_type": "lease"})
        self._notify_signal_lost(reason)
        errors = []
        try:
            if self.handler.policy.running:
                stopped = await self.handler.policy.stop()
                if stopped is False:
                    errors.append(RuntimeError("policy process did not stop"))
            elif getattr(self.handler.policy, "failed", False):
                errors.append(RuntimeError("policy process failed without an explicit stop"))
        except Exception as exc:
            errors.append(exc)
        if errors:
            with self._lock:
                first = not self.fault
                self.fault = True
            logger.error("software stop failed; control blocked: %s", errors, extra={"event_type": "lease"})
            if first and self.fault_cb is not None:
                try:
                    result = self.fault_cb("; ".join(str(e) for e in errors))
                    if hasattr(result, "__await__"):
                        await result
                except Exception as exc:
                    logger.warning("stop-failed fault hook failed: %s", exc)
            raise ControlError("STOP_FAILED", "software stop failed; operator recovery required")

    def _drop_owner_locked(self, reason):
        """Drop ownership and stop forwarding pad input; keep inference running.

        Never sends a neutral/default frame: with no pad signal rp_server simply
        stops forwarding to the inference node.
        """
        if self.owner is None:
            return None
        owner = self.owner
        self._clear_owner_locked()
        try:
            self._halt_pad_forwarding()
        except Exception as exc:
            logger.warning("joy stop_forwarding on release failed: %s", exc)
        logger.info("control released: reason=%s", reason, extra={"event_type": "lease"})
        self._notify_signal_lost(reason)
        return owner

    def _expire_locked(self):
        # A long in-flight operation (e.g. reset stopping inference) keeps the
        # owner alive so the receive loop / watchdog cannot falsely expire it.
        if self.owner is None or self._inflight > 0:
            return
        if (self.now() >= self.deadline or
                (self.last_input is not None and
                 self.now() - self.last_input >= self.input_timeout_s)):
            self._drop_owner_locked("timeout")

    async def expire(self):
        with self._lock:
            self._expire_locked()

    async def owner_session(self):
        """Return the current live owner after refreshing expiry, or None."""
        with self._lock:
            self._expire_locked()
            return self.owner

    async def acquire(self, session, authorize=None):
        with self._lock:
            self._expire_locked()
            if authorize:
                authorize()
            if self.fault:
                raise ControlError("STOP_FAILED", "control blocked after stop failure")
            if self.stopped:
                raise ControlError("CONTROL_STOPPED", "software stop latched; send stop clear first")
            if self._stopping:
                raise ControlError("CONTROL_BUSY", "control stop in progress")
            if self.blocked is not None and self.blocked():
                raise ControlError("CONTROL_BUSY",
                                   "physical gamepad is connected; unplug it first")
            if self.owner not in (None, session):
                raise ControlError("CONTROL_BUSY", "another session owns control")
            if self.owner is None:
                self.last_input = None
                self._owner_generation += 1
                self._inflight = 0
            self.owner = session
            self.deadline = self.now() + self.ttl_s
            logger.info("control acquired: session=%s ttl_s=%s", str(session)[:8], self.ttl_s,
                    extra={"event_type": "lease"})
            return self.status("acquired")

    async def heartbeat(self, session):
        with self._lock:
            self._expire_locked()
            if self.owner == session:
                self.deadline = self.now() + self.ttl_s

    async def release(self, session, reason="release"):
        with self._lock:
            if self.owner == session:
                self._drop_owner_locked(reason)
            return self.status("released")

    async def revoke(self, reason="gamepad"):
        """Take ownership back without stopping inference (gamepad takeover)."""
        with self._lock:
            return self._drop_owner_locked(reason)

    async def stop(self, latch=False):
        if latch:
            self.latch_stop()
        with self._lock:
            self._stop_requests += 1
            self._stopping = True
            self._clear_owner_locked()
        task = asyncio.create_task(self._perform_stop_serialized())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # The shielded stop task keeps reaping the process; the cancelled
            # connection/task does not need to wait for it.
            task.add_done_callback(self._log_detached_stop)
            raise

    async def clear_stop(self):
        async with self._stop_lock:
            with self._lock:
                self.stopped = False
                logger.info("control stop cleared", extra={"event_type": "lease"})
                return self.status("cleared")

    @staticmethod
    def _has_valid_input(env, body: str) -> bool:
        if body == "control":
            return bool(env.control.axes) or bool(env.control.buttons)
        if body == "joystick":
            return True
        if body == "button":
            return True
        return True

    async def dispatch(self, session, env, authorize=None, suppress=None):
        body = env.WhichOneof("body")
        if body == "control" and not self._has_valid_input(env, body):
            # Empty control frames are not pad input: do not forward and do not
            # refresh input freshness. Lease TTL/heartbeat still applies.
            with self._lock:
                self._expire_locked()
                if authorize:
                    authorize()
                if self.stopped:
                    raise ControlError("CONTROL_STOPPED",
                                       "software stop latched; send stop clear first")
                if self.owner != session:
                    raise ControlError("LEASE_REQUIRED", "explicit lease.acquire required")
                self.deadline = self.now() + self.ttl_s
            return []
        with self._lock:
            self._expire_locked()
            if authorize:
                authorize()
            if self.stopped:
                raise ControlError("CONTROL_STOPPED",
                                   "software stop latched; send stop clear first")
            if self.owner != session:
                raise ControlError("LEASE_REQUIRED", "explicit lease.acquire required")
            # Reject non-finite input before touching the device or freshness clock.
            values = ([axis.value for axis in env.control.axes] if body == "control"
                      else [env.joystick.value] if body == "joystick" else [])
            if not all(math.isfinite(value) for value in values):
                raise ControlError("INVALID_INPUT", "control values must be finite")
            if (suppress is not None and body in ("control", "joystick", "button")
                    and suppress()):
                # An active motion skill owns the robot: ignore ordinary input
                # without forwarding or acking, but keep the lease/freshness
                # bookkeeping alive so heartbeats and the abort path keep working.
                self.deadline = self.now() + self.ttl_s
                self.last_input = self.now()
                return []
            generation = self._owner_generation
            self._inflight += 1
        completed = False
        try:
            result = await self.handler.handle(env)
            completed = True
        finally:
            with self._lock:
                if self._owner_generation == generation:
                    if self._inflight > 0:
                        self._inflight -= 1
                    if completed and self.owner == session:
                        now = self.now()
                        self.deadline = now + self.ttl_s
                        if body in ("control", "joystick", "button", "reset"):
                            self.last_input = now
        return result
