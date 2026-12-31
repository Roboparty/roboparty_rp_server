# SPDX-License-Identifier: GPL-3.0
# Copyright (C) 2026 RoboParty

"""Fault reports: realtime fault state + append-only SQLite history.

The fault catalog lives in code (`CATALOG`, `SRV_*` codes). Each history row
snapshots severity/name/text so clients never need a second catalog. Realtime
items are derived from live conditions (never persisted, no ids); a history
row is written on the absent -> present edge BEFORE the realtime state is
published (so anything visible as realtime already exists in history).
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Optional

from roboparty.v1 import fault_pb2

from .codec import Envelope

logger = logging.getLogger("rp_server.faults")

SRC_SERVER = "server"
LEVEL1 = int(fault_pb2.FAULT_SEVERITY_LEVEL1)
LEVEL2 = int(fault_pb2.FAULT_SEVERITY_LEVEL2)
LEVEL3 = int(fault_pb2.FAULT_SEVERITY_LEVEL3)

DEFAULT_RETENTION_DAYS = 30
DEFAULT_MAX_ROWS = 10000

# code -> severity level. Display names/texts live in the client catalog.
CATALOG: dict[str, int] = {
    "SRV_INFERENCE_EXITED": LEVEL1,
    "SRV_INFERENCE_START_FAILED": LEVEL1,
    "SRV_INFERENCE_LOST": LEVEL1,
    "SRV_STOP_FAILED": LEVEL1,
    "SRV_PROTECT_FAILED": LEVEL1,
    "SRV_MOTOR_FAULT": LEVEL1,
    "SRV_MOTOR_OFFLINE": LEVEL1,
    "SRV_JOINT_LIMIT": LEVEL1,
    "SRV_ROBOT_FALL": LEVEL1,
    "SRV_ROBOT_INTERNAL_ERROR": LEVEL1,
    "SRV_ROBOT_ACTION_INVALID": LEVEL2,
    "SRV_PAD_BLOCKED_BY_GAMEPAD": LEVEL2,
    "SRV_PAIRING_BLOCK_WARNING": LEVEL2,
    "SRV_LOW_BATTERY": LEVEL2,
}

def _pairs(fields) -> list[tuple[str, str]]:
    if not fields:
        return []
    if isinstance(fields, dict):
        return [(str(k), str(v)) for k, v in fields.items()]
    out = []
    for item in fields:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            out.append((str(item[0]), str(item[1])))
        elif hasattr(item, "key") and hasattr(item, "value"):
            out.append((str(item.key), str(item.value)))
    return out


def _fields_json(fields: list[tuple[str, str]]) -> str:
    return json.dumps([[k, v] for k, v in fields], ensure_ascii=False)


def _row_fields(raw: str) -> list[tuple[str, str]]:
    try:
        data = json.loads(raw or "[]")
    except ValueError:
        return []
    return [(str(k), str(v)) for k, v in data if isinstance(k, (str, int))]


def record_to_proto(row: dict) -> fault_pb2.FaultRecord:
    fields = _row_fields(row.get("fields", "[]"))
    rec = fault_pb2.FaultRecord(
        id=int(row["id"]),
        seq=int(row["seq"]),
        source=str(row["source"]),
        robot_id=str(row["robot_id"]),
        code=str(row["code"]),
        severity=int(row["severity"]),
        at_ms=int(row["at_ms"]),
        updated_at_ms=int(row["updated_at_ms"]),
    )
    for key, value in fields:
        rec.fields.add(key=key, value=value)
    return rec


class FaultStore:
    """Single-connection SQLite store for append-only fault history."""

    def __init__(self, path: str | Path, *, retention_days: int = DEFAULT_RETENTION_DAYS,
                 max_rows: int = DEFAULT_MAX_ROWS, now: Callable[[], float] = time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.retention_days = max(1, int(retention_days))
        self.max_rows = max(1, int(max_rows))
        self._now = now
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(self.path), timeout=10, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._create_table_locked()
            self._migrate_snapshot_columns_locked()
            self._db.execute("CREATE INDEX IF NOT EXISTS faults_code ON faults(code)")
            self._db.commit()
            self._prune_locked()

    def close(self) -> None:
        with self._lock:
            try:
                self._db.close()
            except Exception:
                pass

    def _create_table_locked(self) -> None:
        self._db.execute("""
            CREATE TABLE IF NOT EXISTS faults (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                seq INTEGER NOT NULL UNIQUE,
                source TEXT NOT NULL,
                robot_id TEXT NOT NULL DEFAULT '',
                code TEXT NOT NULL,
                severity INTEGER NOT NULL,
                fields TEXT NOT NULL DEFAULT '[]',
                detail_key TEXT NOT NULL DEFAULT '',
                at_ms INTEGER NOT NULL,
                updated_at_ms INTEGER NOT NULL
            )
        """)

    def _migrate_snapshot_columns_locked(self) -> None:
        cols = {row[1] for row in self._db.execute("PRAGMA table_info(faults)")}
        if not cols or ("name" not in cols and "text" not in cols):
            return
        self._db.execute("ALTER TABLE faults RENAME TO faults_old")
        self._create_table_locked()
        self._db.execute("""
            INSERT INTO faults(id, seq, source, robot_id, code, severity, fields,
                               detail_key, at_ms, updated_at_ms)
            SELECT id, seq, source, robot_id, code, severity, fields,
                   detail_key, at_ms, updated_at_ms FROM faults_old
        """)
        self._db.execute("DROP TABLE faults_old")
        self._db.commit()

    def _next_seq_locked(self) -> int:
        row = self._db.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM faults").fetchone()
        return int(row["m"]) + 1

    def _prune_locked(self) -> None:
        now_ms = int(self._now() * 1000)
        cutoff = now_ms - self.retention_days * 86400 * 1000
        self._db.execute("DELETE FROM faults WHERE at_ms < ? AND updated_at_ms < ?",
                         (cutoff, cutoff))
        self._db.execute("""
            DELETE FROM faults WHERE id NOT IN (
                SELECT id FROM faults ORDER BY at_ms DESC, id DESC LIMIT ?
            )
        """, (self.max_rows,))
        self._db.commit()

    def append(self, *, code: str, severity: int,
               fields: Iterable[tuple[str, str]] = (), detail_key: str = "",
               source: str = SRC_SERVER, robot_id: str = "",
               at_ms: Optional[int] = None, updated_at_ms: Optional[int] = None,
               prune: bool = True) -> dict:
        pairs = _pairs(fields)
        now_ms = int(self._now() * 1000)
        at = int(at_ms if at_ms is not None else now_ms)
        updated = int(updated_at_ms if updated_at_ms is not None else now_ms)
        with self._lock:
            seq = self._next_seq_locked()
            cur = self._db.execute(
                """INSERT INTO faults(seq, source, robot_id, code, severity,
                       fields, detail_key, at_ms, updated_at_ms)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (seq, source, robot_id, code, int(severity),
                 _fields_json(pairs), detail_key, at, updated),
            )
            self._db.commit()
            if prune:
                self._prune_locked()
            row = self._db.execute("SELECT * FROM faults WHERE id = ?",
                                   (cur.lastrowid,)).fetchone()
            if row is None:
                raise RuntimeError("fault record pruned immediately")
            return dict(row)

    def update(self, record_id: int, *, severity: Optional[int] = None,
               fields: Optional[Iterable[tuple[str, str]]] = None,
               updated_at_ms: Optional[int] = None) -> Optional[dict]:
        sets = []
        args: list = []
        if severity is not None:
            sets.append("severity = ?")
            args.append(int(severity))
        if fields is not None:
            sets.append("fields = ?")
            args.append(_fields_json(_pairs(fields)))
        now_ms = int(updated_at_ms if updated_at_ms is not None else self._now() * 1000)
        with self._lock:
            seq = self._next_seq_locked()
            sets.extend(["seq = ?", "updated_at_ms = ?"])
            args.extend([seq, now_ms, int(record_id)])
            self._db.execute(f"UPDATE faults SET {', '.join(sets)} WHERE id = ?", args)
            self._db.commit()
            self._prune_locked()
            row = self._db.execute("SELECT * FROM faults WHERE id = ?",
                                   (int(record_id),)).fetchone()
            return dict(row) if row is not None else None

    def sync(self, since_seq: int = 0, limit: int = 100) -> tuple[list[dict], int, bool, int]:
        limit = max(1, min(int(limit or 100), 500))
        since = max(0, int(since_seq or 0))
        with self._lock:
            server_row = self._db.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM faults").fetchone()
            server_seq = int(server_row["m"])
            rows = self._db.execute(
                "SELECT * FROM faults WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                (since, limit + 1),
            ).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        records = [dict(r) for r in rows]
        next_seq = int(records[-1]["seq"]) if records else since
        return records, next_seq, has_more, server_seq

    def list_recent(self, limit: int = 100) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM faults ORDER BY at_ms DESC, id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def count(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT COUNT(*) AS c FROM faults").fetchone()["c"])


class FaultService:
    """Derives realtime faults from live state and records history on edges."""

    def __init__(self, store: FaultStore, *, robot_id: str = "",
                 broadcast: Optional[Callable] = None,
                 clock: Callable[[], float] = time.time):
        self._store = store
        self._robot_id = robot_id
        self._broadcast = broadcast
        self._clock = clock
        # (code, detail_key) -> {"fields": [(k,v)]}
        self._conditions: dict[tuple[str, str], dict] = {}
        self._lock = asyncio.Lock()
        # (code, detail_key) -> failed record waiting to be retried on next edge.
        self._pending: dict[tuple[str, str], dict] = {}
        # Battery hysteresis state.
        self._battery_low = False
        self._battery_critical = False

    def attach(self, broadcast) -> None:
        self._broadcast = broadcast

    def set_robot_id(self, robot_id: str) -> None:
        self._robot_id = str(robot_id or "")

    def close(self) -> None:
        self._store.close()

    # ------------------------------------------------------------------
    # Store / broadcast helpers
    # ------------------------------------------------------------------

    def _catalog(self, code: str) -> int:
        return CATALOG.get(code, LEVEL1)

    def _log_fault(self, code: str, severity: int, fields: list[tuple[str, str]]) -> None:
        logger.info("fault %s level=%d fields=%s", code, severity, dict(fields),
                    extra={"event_type": "fault", "fault_code": code})

    def _append_history(self, *, code: str, severity: int,
                        fields: list[tuple[str, str]], detail_key: str) -> Optional[dict]:
        key = (code, detail_key)
        item = self._pending.get(key) or {
            "code": code, "severity": severity,
            "fields": fields, "detail_key": detail_key,
        }
        try:
            record = self._store.append(
                code=item["code"], severity=item["severity"],
                fields=item["fields"], detail_key=item["detail_key"],
                source=SRC_SERVER, robot_id=self._robot_id,
            )
        except Exception as exc:
            logger.warning("fault history write failed; retry pending: %s", exc,
                           extra={"event_type": "fault"})
            self._pending[key] = item
            return None
        self._pending.pop(key, None)
        self._log_fault(record["code"], record["severity"], _row_fields(record["fields"]))
        logger.info("fault history recorded id=%s seq=%s code=%s",
                    record["id"], record["seq"], record["code"],
                    extra={"event_type": "fault", "fault_code": record["code"]})
        return record

    @staticmethod
    def _record_envelope(record: dict) -> Envelope:
        env = Envelope()
        env.header.timestamp_ms = int(record["updated_at_ms"])
        env.fault_record.CopyFrom(record_to_proto(record))
        return env

    async def _broadcast_env(self, env: Envelope) -> None:
        callback = self._broadcast
        if callback is None:
            return
        try:
            await callback(env)
        except Exception as exc:
            logger.warning("fault broadcast failed: %s", exc)

    async def _publish_records(self, records: list[dict]) -> None:
        for record in records:
            await self._broadcast_env(self._record_envelope(record))

    def snapshot(self) -> fault_pb2.FaultState:
        state = fault_pb2.FaultState(updated_at_ms=int(self._clock() * 1000))
        grouped: dict[str, list[tuple[str, dict]]] = {}
        for (code, detail_key), info in self._conditions.items():
            grouped.setdefault(code, []).append((detail_key, info))
        for code in sorted(grouped):
            entries = sorted(grouped[code], key=lambda item: item[0])
            severity = self._catalog(code)
            item = state.items.add(
                source=SRC_SERVER, robot_id=self._robot_id, code=code,
                severity=severity,
            )
            if code == "SRV_LOW_BATTERY":
                # Critical hides low in the merged realtime view.
                low_entry = dict(entries).get("critical")
                if low_entry is not None:
                    entries = [("critical", low_entry)]
                else:
                    entries = [("low", entries[0][1])]
            if len(entries) == 1:
                detail_key, info = entries[0]
                fields = list(info.get("fields") or [])
                if detail_key and not any(k == "detail_key" for k, _ in fields):
                    fields.append(("detail_key", detail_key))
            else:
                keys = [key for key, _ in entries]
                fields = [("count", str(len(entries))),
                          ("detail_keys", ",".join(str(k) for k in keys))]
                if code in ("SRV_MOTOR_FAULT", "SRV_MOTOR_OFFLINE"):
                    fields.append(("motor_ids", ",".join(str(k) for k in keys)))
            for key, value in fields:
                item.fields.add(key=str(key), value=str(value))
        return state

    def snapshot_envelope(self) -> Envelope:
        env = Envelope()
        env.header.timestamp_ms = int(self._clock() * 1000)
        env.fault_state.CopyFrom(self.snapshot())
        return env

    async def publish_state(self) -> None:
        await self._broadcast_env(self.snapshot_envelope())

    def sync_envelope(self, since_seq: int = 0, limit: int = 100) -> Envelope:
        rows, next_seq, has_more, server_seq = self._store.sync(since_seq, limit)
        env = Envelope()
        env.header.timestamp_ms = int(self._clock() * 1000)
        resp = env.fault_sync_response
        for row in rows:
            resp.records.add().CopyFrom(record_to_proto(row))
        resp.next_seq = next_seq
        resp.has_more = has_more
        resp.server_seq = server_seq
        return env

    # ------------------------------------------------------------------
    # Condition update (single source of truth for realtime + history edge)
    # ------------------------------------------------------------------

    async def update_code(self, code: str, details: dict[str, dict]) -> bool:
        async with self._lock:
            return await self._apply_code_locked(code, details)

    async def _apply_code_locked(self, code: str, details: dict[str, dict]) -> bool:
        """Apply a code update while holding ``self._lock``."""
        if True:
            existing = {key: info for (c, key), info in self._conditions.items() if c == code}
            normalized = {}
            for key, info in details.items():
                normalized[key] = {"fields": _pairs(info.get("fields"))}
            changed = False
            # A pending condition that is no longer active becomes history-only
            # (it did occur, but retrying must not resurrect it in realtime).
            for pkey, pitem in list(self._pending.items()):
                if pkey[0] == code and pkey[1] not in normalized:
                    pitem["event"] = True
            # Write history for newly-active details BEFORE exposing realtime.
            for key in sorted(normalized):
                if key not in existing:
                    severity = self._catalog(code)
                    info = normalized[key]
                    record = self._append_history(
                        code=code, severity=severity,
                        fields=info["fields"], detail_key=key,
                    )
                    if record is None:
                        # Keep old state; retry on next update.
                        continue
                    self._conditions[(code, key)] = info
                    changed = True
                    await self._publish_records([record])
                else:
                    if self._conditions[(code, key)] != normalized[key]:
                        self._conditions[(code, key)] = normalized[key]
                        changed = True
            for key in sorted(existing):
                if key not in normalized:
                    self._conditions.pop((code, key), None)
                    changed = True
            if changed:
                await self._broadcast_env(self.snapshot_envelope())
            return changed

    async def set_condition(self, code: str, detail_key: str = "", *,
                            active: bool = True, text: str = "",
                            fields=None) -> bool:
        if not active:
            return await self.clear_code(code, detail_key)
        async with self._lock:
            current = {key: info for (c, key), info in self._conditions.items() if c == code}
            existing = current.get(detail_key, {})
            current[detail_key] = {
                "fields": _pairs(fields) if fields else existing.get("fields", []),
            }
            return await self._apply_code_locked(code, current)

    async def clear_code(self, code: str, detail_key: Optional[str] = None) -> bool:
        async with self._lock:
            current = {key: info for (c, key), info in self._conditions.items() if c == code}
            if detail_key is None:
                current = {}
            else:
                current.pop(detail_key, None)
            return await self._apply_code_locked(code, current)

    async def record_event(self, code: str, *, text: str = "", fields=None,
                           severity: Optional[int] = None) -> Optional[dict]:
        """History-only occurrence (one-shot failure events, no realtime)."""
        async with self._lock:
            cat_sev = self._catalog(code)
            sev = cat_sev if severity is None else int(severity)
            record = self._append_history(
                code=code, severity=sev, fields=_pairs(fields), detail_key="",
            )
            if record is None:
                item = self._pending.get((code, ""))
                if item is not None:
                    item["event"] = True
            if record is not None:
                await self._publish_records([record])
            return record

    async def retry_pending(self) -> list[dict]:
        """Retry history writes that failed earlier; publish what succeeds."""
        written: list[dict] = []
        changed_state = False
        async with self._lock:
            for key, item in list(self._pending.items()):
                try:
                    record = self._store.append(
                        code=item["code"], severity=item["severity"],
                        fields=item["fields"], detail_key=item["detail_key"],
                        source=SRC_SERVER, robot_id=self._robot_id,
                    )
                except Exception as exc:
                    logger.warning("fault history retry failed: %s", exc,
                                   extra={"event_type": "fault"})
                    continue
                self._pending.pop(key, None)
                written.append(record)
                logger.info("fault history recorded (retry) id=%s seq=%s code=%s",
                            record["id"], record["seq"], record["code"],
                            extra={"event_type": "fault", "fault_code": record["code"]})
                if not item.get("event"):
                    self._conditions[(item["code"], item["detail_key"])] = {
                        "fields": item["fields"],
                    }
                    changed_state = True
            if written:
                await self._publish_records(written)
            if changed_state:
                await self._broadcast_env(self.snapshot_envelope())
        return written

    async def run_retry_loop(self, interval_s: float = 5.0) -> None:
        while True:
            await asyncio.sleep(max(0.5, float(interval_s)))
            try:
                await self.retry_pending()
            except Exception as exc:
                logger.warning("fault retry loop error: %s", exc)

    # ------------------------------------------------------------------
    # Signal hooks
    # ------------------------------------------------------------------

    async def on_policy_notice(self, code: str, *, text: str = "", fields=None) -> None:
        fields = _pairs(fields)
        if code == "INFERENCE_EXITED":
            await self.clear_code("SRV_INFERENCE_LOST")
            await self.clear_code("SRV_INFERENCE_START_FAILED")
            await self.set_condition("SRV_INFERENCE_EXITED", active=True,
                                     text=text, fields=fields)
        elif code == "INFERENCE_START_FAILED":
            await self.clear_code("SRV_INFERENCE_EXITED")
            await self.clear_code("SRV_INFERENCE_LOST")
            await self.set_condition("SRV_INFERENCE_START_FAILED", active=True,
                                     text=text, fields=fields)
        elif code == "INFERENCE_LOST":
            await self.set_condition("SRV_INFERENCE_LOST", active=True,
                                     text=text, fields=fields)
        elif code == "INFERENCE_STARTED":
            for fault_code in ("SRV_INFERENCE_EXITED", "SRV_INFERENCE_START_FAILED",
                               "SRV_INFERENCE_LOST"):
                await self.clear_code(fault_code)
        elif code == "INFERENCE_STOPPED":
            # Normal stop only clears lost/start-failed; an unexpected exit
            # stays active until inference is really restarted.
            await self.clear_code("SRV_INFERENCE_LOST")
            await self.clear_code("SRV_INFERENCE_START_FAILED")
        elif code == "INFERENCE_RECOVERED":
            await self.clear_code("SRV_INFERENCE_LOST")

    async def on_motor_states(self, states: list[dict]) -> None:
        if not states:
            await self.set_condition("SRV_MOTOR_OFFLINE", active=True)
            return
        await self.clear_code("SRV_MOTOR_OFFLINE")
        details: dict[str, dict] = {}
        for state in states:
            try:
                code = int(state.get("error") or 0)
            except (TypeError, ValueError):
                code = 0
            if code == 0:
                continue
            motor_id = str(state.get("id", ""))
            error_name = str(state.get("name") or "")
            fields = [("motor_id", motor_id), ("error_code", str(code))]
            if error_name:
                fields.append(("error_name", error_name))
            if state.get("type"):
                fields.append(("motor_type", str(state["type"])))
            details[motor_id] = {"fields": fields}
        await self.update_code("SRV_MOTOR_FAULT", details)

    async def on_battery(self, soc: Optional[float]) -> None:
        if soc is None:
            return
        try:
            value = float(soc)
        except (TypeError, ValueError):
            return
        changed = False
        if value <= 10.0 and not self._battery_critical:
            self._battery_critical = True
            changed = True
        elif value >= 12.0 and self._battery_critical:
            self._battery_critical = False
            changed = True
        if value <= 20.0 and not self._battery_low:
            self._battery_low = True
            changed = True
        elif value >= 22.0 and self._battery_low:
            self._battery_low = False
            changed = True
        if not changed:
            return
        details: dict[str, dict] = {}
        if self._battery_low:
            details["low"] = {
                "fields": [("soc", f"{value:.0f}"), ("threshold", "20")],
            }
        if self._battery_critical:
            details["critical"] = {
                "fields": [("soc", f"{value:.0f}"), ("threshold", "10")],
            }
        await self.update_code("SRV_LOW_BATTERY", details)


    async def on_protect_state(self, state: str) -> None:
        state = str(state or "").strip().lower()
        if state == "protect_failed":
            await self.set_condition("SRV_PROTECT_FAILED", active=True)
        else:
            await self.clear_code("SRV_PROTECT_FAILED")
        if state in ("", "disabled"):
            for code in ("SRV_JOINT_LIMIT", "SRV_ROBOT_FALL",
                         "SRV_ROBOT_INTERNAL_ERROR", "SRV_ROBOT_ACTION_INVALID"):
                await self.clear_code(code)

    ROBOT_EVENT_FAULTS = {
        10: "SRV_MOTOR_OFFLINE",
        12: "SRV_JOINT_LIMIT",
        13: "SRV_ROBOT_FALL",
        14: "SRV_ROBOT_ACTION_INVALID",
        99: "SRV_ROBOT_INTERNAL_ERROR",
    }

    async def on_robot_event(self, raw: dict) -> None:
        if not isinstance(raw, dict):
            return
        try:
            robot_code = int(raw.get("code") or 0)
        except (TypeError, ValueError):
            robot_code = 0
        fault_code = self.ROBOT_EVENT_FAULTS.get(robot_code)
        if fault_code is None:
            return
        outcome = str(raw.get("outcome") or "").lower()
        state = str(raw.get("state") or "").strip().lower()
        if outcome == "cancelled":
            return
        if state == "disabled":
            await self.clear_code(fault_code)
            return
        fields = [("robot_code", str(robot_code))]
        message = str(raw.get("message") or "")
        if message:
            fields.append(("message", message))
        await self.set_condition(fault_code, active=True, fields=fields)

    async def on_stop_failed(self, reason: str = "") -> None:
        await self.set_condition("SRV_STOP_FAILED", active=True)

    async def on_gamepad_present(self, present: bool, *, name: str = "",
                                 device: str = "") -> None:
        if present:
            fields = []
            if name:
                fields.append(("name", name))
            if device:
                fields.append(("device", device))
            await self.set_condition("SRV_PAD_BLOCKED_BY_GAMEPAD", active=True,
                                     fields=fields)
        else:
            await self.clear_code("SRV_PAD_BLOCKED_BY_GAMEPAD")

    async def on_pairing_block_warning(self, fields=None) -> None:
        await self.record_event("SRV_PAIRING_BLOCK_WARNING", fields=_pairs(fields))
