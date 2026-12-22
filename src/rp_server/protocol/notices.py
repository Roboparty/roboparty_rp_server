# SPDX-License-Identifier: GPL-3.0
"""Monotonic notice log with a small, persisted tail.

Notices are one-shot events ("what happened"). They carry a ``seq`` so a
client that reconnects can tell whether it missed any, and the newest few are
kept both in memory and on disk so "why did inference die?" still has an
answer after rp_server itself restarts.

Persistence is deliberately tiny and atomic: a fixed-size ring written to a
temp file and renamed. Losing the file costs history, never control.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional

from roboparty.v1 import status_pb2

from .codec import Envelope

logger = logging.getLogger("rp_server.notice")

CAPACITY = 32

SEVERITY = {
    "info": status_pb2.NOTICE_SEVERITY_INFO,
    "warning": status_pb2.NOTICE_SEVERITY_WARNING,
    "error": status_pb2.NOTICE_SEVERITY_ERROR,
}

# Codes that later tasks own. Keeping them in one place stops the server and
# the clients from drifting into near-duplicate names.
PAD_BLOCKED_BY_GAMEPAD = "PAD_BLOCKED_BY_GAMEPAD"
ROUTE_APP_ACTIVE = "ROUTE_APP_ACTIVE"
INFERENCE_EXITED = "INFERENCE_EXITED"
INFERENCE_STARTED = "INFERENCE_STARTED"
INFERENCE_START_FAILED = "INFERENCE_START_FAILED"
INFERENCE_STOPPED = "INFERENCE_STOPPED"
INFERENCE_LOST = "INFERENCE_LOST"
INFERENCE_RECOVERED = "INFERENCE_RECOVERED"
PAIRING_BLOCK_WARNING = "PAIRING_BLOCK_WARNING"


class NoticeLog:
    def __init__(self, broadcast: Optional[Callable] = None,
                 path: Optional[str | Path] = None, capacity: int = CAPACITY):
        self._broadcast = broadcast
        self._path = Path(path) if path else None
        self._capacity = capacity
        self._items: list[status_pb2.Notice] = []
        self._seq = 0
        # One-shot notices (e.g. the pair-ban security warning) are persisted
        # in the ring but excluded from regular replay; the next authenticated
        # connection claims them once.
        self._once: set[int] = set()
        self._pending: list[int] = []
        self._inflight: set[int] = set()
        self._lock = asyncio.Lock()
        self._load()

    def attach(self, broadcast) -> None:
        self._broadcast = broadcast

    @property
    def last_seq(self) -> int:
        return self._seq

    def tail(self, after_seq: int = 0) -> list[Envelope]:
        """Envelopes for every retained notice newer than ``after_seq``."""
        out = []
        for notice in self._items:
            if notice.seq <= after_seq or notice.seq in self._once:
                continue
            env = Envelope()
            env.notice.CopyFrom(notice)
            out.append(env)
        return out

    async def emit(self, code: str, *, severity: str = "info", text: str = "",
                   fields: Optional[dict] = None, sticky: bool = False,
                   once: bool = False) -> Envelope:
        async with self._lock:
            self._seq += 1
            notice = status_pb2.Notice(
                seq=self._seq,
                code=code,
                severity=SEVERITY.get(severity, status_pb2.NOTICE_SEVERITY_INFO),
                text=text,
                at_ms=int(time.time() * 1000),
                sticky=sticky,
            )
            for key, value in (fields or {}).items():
                notice.fields.add(key=str(key), value=str(value))
            self._items.append(notice)
            if len(self._items) > self._capacity:
                del self._items[: len(self._items) - self._capacity]
            if once:
                self._once.add(notice.seq)
                self._pending.append(notice.seq)
            kept = {item.seq for item in self._items}
            self._pending = [seq for seq in self._pending if seq in kept]
            self._save()
            env = Envelope()
            env.notice.CopyFrom(notice)
        logger.info("notice %s seq=%d %s", code, notice.seq, text,
                    extra={"event_type": "notice", "code": code})
        # One-shot notices are held for the next authenticated connection.
        if not once and self._broadcast is not None:
            try:
                await self._broadcast(env)
            except Exception as exc:  # a dead client must not break the caller
                logger.warning("notice broadcast failed: %s", exc)
        return env

    async def claim_pending(self) -> list[Envelope]:
        """Claim pending one-shot notices for delivery (not yet consumed).

        They stay persisted as pending until :meth:`ack_pending` is called, so
        a failed send can be retried by :meth:`nack_pending` and a restart in
        between never loses the warning.
        """
        async with self._lock:
            by_seq = {item.seq: item for item in self._items}
            claimed: list[int] = []
            out: list[Envelope] = []
            for seq in self._pending:
                if seq in self._inflight:
                    continue
                notice = by_seq.get(seq)
                if notice is None:
                    continue
                self._inflight.add(seq)
                claimed.append(seq)
                env = Envelope()
                env.notice.CopyFrom(notice)
                env.notice.replayed = False
                out.append(env)
            return out

    async def ack_pending(self, seqs) -> None:
        async with self._lock:
            ids = {int(seq) for seq in seqs}
            if not ids:
                return
            self._inflight.difference_update(ids)
            before = list(self._pending)
            self._pending = [seq for seq in self._pending if seq not in ids]
            if self._pending != before:
                self._save()

    async def nack_pending(self, seqs) -> None:
        async with self._lock:
            self._inflight.difference_update(int(seq) for seq in seqs)

    async def deliver_pending(self, send) -> int:
        """Send pending one-shot notices once via ``send(envelope)``."""
        pending = await self.claim_pending()
        if not pending:
            return 0
        sent: list[int] = []
        try:
            for env in pending:
                await send(env)
                sent.append(env.notice.seq)
        except Exception:
            await self.ack_pending(sent)
            await self.nack_pending([env.notice.seq for env in pending
                                     if env.notice.seq not in set(sent)])
            raise
        await self.ack_pending(sent)
        return len(sent)

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("notice history unreadable (%s); starting empty", exc)
            return
        for item in raw.get("items", []):
            try:
                notice = status_pb2.Notice(
                    seq=int(item["seq"]),
                    code=str(item["code"]),
                    severity=int(item.get("severity", 1)),
                    text=str(item.get("text", "")),
                    at_ms=int(item.get("at_ms", 0)),
                    sticky=bool(item.get("sticky", False)),
                )
                for field in item.get("fields", []):
                    notice.fields.add(key=str(field.get("key", "")),
                                      value=str(field.get("value", "")))
                self._items.append(notice)
                if bool(item.get("once", False)):
                    self._once.add(notice.seq)
            except (KeyError, TypeError, ValueError):
                continue
        self._items = self._items[-self._capacity:]
        kept = {n.seq for n in self._items}
        self._once = {seq for seq in self._once if seq in kept}
        self._seq = max((n.seq for n in self._items), default=0)
        try:
            pending = [int(seq) for seq in raw.get("pending", [])]
        except (TypeError, ValueError):
            pending = []
        self._pending = [seq for seq in dict.fromkeys(pending) if seq in kept]

    def _save(self) -> None:
        if self._path is None:
            return
        payload = {
            "items": [
                {"seq": n.seq, "code": n.code, "severity": int(n.severity),
                 "text": n.text, "at_ms": n.at_ms, "sticky": n.sticky,
                 "once": n.seq in self._once,
                 "fields": [{"key": f.key, "value": f.value} for f in n.fields]}
                for n in self._items
            ],
            "pending": list(self._pending),
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(self._path.parent),
                                       prefix=".events-")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(payload, stream, ensure_ascii=False)
                os.replace(tmp, self._path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        except OSError as exc:
            # History is best effort; never turn a write failure into a fault.
            logger.warning("notice history not saved: %s", exc)
