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


class NoticeLog:
    def __init__(self, broadcast: Optional[Callable] = None,
                 path: Optional[str | Path] = None, capacity: int = CAPACITY):
        self._broadcast = broadcast
        self._path = Path(path) if path else None
        self._capacity = capacity
        self._items: list[status_pb2.Notice] = []
        self._seq = 0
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
            if notice.seq <= after_seq:
                continue
            env = Envelope()
            env.notice.CopyFrom(notice)
            out.append(env)
        return out

    async def emit(self, code: str, *, severity: str = "info", text: str = "",
                   fields: Optional[dict] = None, sticky: bool = False) -> Envelope:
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
            self._save()
            env = Envelope()
            env.notice.CopyFrom(notice)
        logger.info("notice %s seq=%d %s", code, notice.seq, text,
                    extra={"event_type": "notice", "code": code})
        if self._broadcast is not None:
            try:
                await self._broadcast(env)
            except Exception as exc:  # a dead client must not break the caller
                logger.warning("notice broadcast failed: %s", exc)
        return env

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
            except (KeyError, TypeError, ValueError):
                continue
        self._items = self._items[-self._capacity:]
        self._seq = max((n.seq for n in self._items), default=0)

    def _save(self) -> None:
        if self._path is None:
            return
        payload = {"items": [
            {"seq": n.seq, "code": n.code, "severity": int(n.severity),
             "text": n.text, "at_ms": n.at_ms, "sticky": n.sticky,
             "fields": [{"key": f.key, "value": f.value} for f in n.fields]}
            for n in self._items
        ]}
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
