"""Fault store / realtime derivation / history edge semantics."""

import asyncio
from rp_server.protocol.codec import Envelope
from rp_server.protocol.faults import (
    FaultService,
    FaultStore,
    LEVEL1,
    LEVEL2,
    record_to_proto,
)


def run(coro):
    return asyncio.run(coro)


def test_store_append_sync_and_update_cursor(tmp_path):
    clock = [1_700_000_000.0]
    store = FaultStore(tmp_path / "state.sqlite3", now=lambda: clock[0])
    first = store.append(
        code="SRV_MOTOR_FAULT", severity=LEVEL1,
        fields=[("motor_id", "1")], detail_key="1",
    )
    assert first["seq"] == 1
    second = store.append(
        code="SRV_MOTOR_FAULT", severity=LEVEL1,
        fields=[("motor_id", "2")], detail_key="2",
    )
    assert second["seq"] == 2

    rows, next_seq, has_more, server_seq = store.sync(0, 1)
    assert [r["detail_key"] for r in rows] == ["1"]
    assert next_seq == 1 and has_more is True and server_seq == 2

    rows, next_seq, has_more, server_seq = store.sync(1, 10)
    assert [r["detail_key"] for r in rows] == ["2"]
    assert next_seq == 2 and has_more is False

    updated = store.update(second["id"], severity=LEVEL2,
                           fields=[("motor_id", "2"), ("duration_ms", "3000")])
    assert updated["seq"] == 3
    rows, next_seq, has_more, server_seq = store.sync(2, 10)
    assert len(rows) == 1 and rows[0]["id"] == second["id"]
    assert rows[0]["severity"] == LEVEL2 and rows[0]["seq"] == 3
    assert server_seq == 3

    # Empty sync reports the cursor unchanged but exposes the server head.
    rows, next_seq, has_more, server_seq = store.sync(3, 10)
    assert rows == [] and next_seq == 3 and has_more is False and server_seq == 3
    store.close()


def test_store_retention_and_row_cap(tmp_path):
    clock = [1_700_000_000.0]
    store = FaultStore(tmp_path / "state.sqlite3", retention_days=30,
                       max_rows=3, now=lambda: clock[0])
    for i in range(5):
        store.append(code="SRV_MOTOR_FAULT", severity=LEVEL1,
                     fields=[("motor_id", str(i))], detail_key=str(i))
    assert store.count() == 3
    # Advance past 30 days: everything is pruned.
    clock[0] += 31 * 86400
    store.append(code="SRV_MOTOR_FAULT", severity=LEVEL1,
                 fields=[], detail_key="9")
    assert store.count() == 1
    store.close()


def test_service_realtime_merges_details_but_history_splits_per_entity(tmp_path):
    async def scenario():
        store = FaultStore(tmp_path / "state.sqlite3")
        broadcasts = []

        async def broadcast(env):
            broadcasts.append(env)

        service = FaultService(store, robot_id="SN1", broadcast=broadcast)

        await service.on_motor_states([
            {"id": 3, "error": 4, "name": "EVO_DRV_ERROR", "type": "EVO"},
            {"id": 7, "error": 2, "name": "EVO_UNDER_VOLTAGE", "type": "EVO"},
        ])
        state_envs = [e for e in broadcasts if e.WhichOneof("body") == "fault_state"]
        record_envs = [e for e in broadcasts if e.WhichOneof("body") == "fault_record"]
        assert len(state_envs) == 1
        assert len(record_envs) == 2
        items = list(state_envs[-1].fault_state.items)
        assert len(items) == 1
        item = items[0]
        assert item.code == "SRV_MOTOR_FAULT" and item.severity == LEVEL1
        fields = {f.key: f.value for f in item.fields}
        assert fields["count"] == "2"
        assert fields["detail_keys"] == "3,7"
        assert fields["motor_ids"] == "3,7"

        history = store.list_recent()
        assert {row["detail_key"] for row in history} == {"3", "7"}
        assert all(row["code"] == "SRV_MOTOR_FAULT" for row in history)

        # Same snapshot again: no new history and no state broadcast.
        before_records = len(record_envs)
        before_states = len(state_envs)
        await service.on_motor_states([
            {"id": 3, "error": 4, "name": "EVO_DRV_ERROR", "type": "EVO"},
            {"id": 7, "error": 2, "name": "EVO_UNDER_VOLTAGE", "type": "EVO"},
        ])
        assert len([e for e in broadcasts if e.WhichOneof("body") == "fault_record"]) == before_records
        assert len([e for e in broadcasts if e.WhichOneof("body") == "fault_state"]) == before_states

        # One motor recovers: realtime now shows a single item; no history change.
        await service.on_motor_states([
            {"id": 3, "error": 4, "name": "EVO_DRV_ERROR", "type": "EVO"},
            {"id": 7, "error": 0, "name": "EVO_NO_ERROR", "type": "EVO"},
        ])
        state = service.snapshot()
        assert len(state.items) == 1
        fields = {f.key: f.value for f in state.items[0].fields}
        assert fields.get("detail_key") == "3"
        assert store.count() == 2
        store.close()

    run(scenario())


def test_service_battery_thresholds_and_hysteresis(tmp_path):
    async def scenario():
        store = FaultStore(tmp_path / "state.sqlite3")
        service = FaultService(store)
        await service.on_battery(50.0)
        assert len(service.snapshot().items) == 0
        assert store.count() == 0

        await service.on_battery(20.0)
        assert [r["detail_key"] for r in store.list_recent()] == ["low"]
        assert service.snapshot().items[0].severity == LEVEL2

        await service.on_battery(10.0)
        keys = {r["detail_key"] for r in store.list_recent()}
        assert keys == {"low", "critical"}
        # Realtime merged view prefers critical.
        item = service.snapshot().items[0]
        fields = {f.key: f.value for f in item.fields}
        assert fields.get("threshold") == "10"

        # Hysteresis: 21% keeps low active (no new record); 22% clears it.
        await service.on_battery(21.0)
        assert store.count() == 2
        assert service.snapshot().items
        await service.on_battery(22.0)
        assert store.count() == 2
        assert len(service.snapshot().items) == 0
        service.close()

    run(scenario())


def test_service_protect_robot_events_and_stop_failed(tmp_path):
    async def scenario():
        store = FaultStore(tmp_path / "state.sqlite3")
        service = FaultService(store)
        await service.on_robot_event({"code": 12, "outcome": "failed", "state": "protecting"})
        await service.on_robot_event({"code": 13, "outcome": "failed", "state": "protecting"})
        codes = {r["code"] for r in store.list_recent()}
        assert codes == {"SRV_JOINT_LIMIT", "SRV_ROBOT_FALL"}
        state_codes = {i.code for i in service.snapshot().items}
        assert state_codes == {"SRV_JOINT_LIMIT", "SRV_ROBOT_FALL"}

        await service.on_protect_state("disabled")
        assert len(service.snapshot().items) == 0
        # cleared condition recurring writes a new history row
        await service.on_robot_event({"code": 12, "outcome": "failed", "state": "protecting"})
        assert sum(1 for r in store.list_recent() if r["code"] == "SRV_JOINT_LIMIT") == 2

        await service.on_protect_state("protect_failed")
        assert {i.code for i in service.snapshot().items} >= {"SRV_PROTECT_FAILED"}

        await service.on_stop_failed("boom")
        assert "SRV_STOP_FAILED" in {i.code for i in service.snapshot().items}
        assert sum(1 for r in store.list_recent() if r["code"] == "SRV_STOP_FAILED") == 1
        await service.on_stop_failed("boom again")
        assert sum(1 for r in store.list_recent() if r["code"] == "SRV_STOP_FAILED") == 1
        service.close()

    run(scenario())


def test_service_policy_lifecycle_rules(tmp_path):
    async def scenario():
        store = FaultStore(tmp_path / "state.sqlite3")
        service = FaultService(store)
        await service.on_policy_notice("INFERENCE_LOST", text="lost")
        assert [i.code for i in service.snapshot().items] == ["SRV_INFERENCE_LOST"]
        await service.on_policy_notice("INFERENCE_EXITED", text="exited", fields={"exit_code": 1})
        assert [i.code for i in service.snapshot().items] == ["SRV_INFERENCE_EXITED"]
        await service.on_policy_notice("INFERENCE_STARTED", text="ok")
        assert len(service.snapshot().items) == 0
        await service.on_policy_notice("INFERENCE_START_FAILED", text="fail")
        assert [i.code for i in service.snapshot().items] == ["SRV_INFERENCE_START_FAILED"]
        await service.on_policy_notice("INFERENCE_STOPPED", text="stopped")
        assert len(service.snapshot().items) == 0
        record_codes = [r["code"] for r in store.list_recent()]
        assert record_codes.count("SRV_INFERENCE_LOST") == 1
        service.close()

    run(scenario())


def test_sync_envelope_and_record_envelope(tmp_path):
    store = FaultStore(tmp_path / "state.sqlite3")
    service = FaultService(store, robot_id="SN1")
    row = store.append(code="SRV_ROBOT_FALL", severity=LEVEL1,
                       fields=[("robot_code", "12")], detail_key="")
    env = service.sync_envelope(0, 100)
    assert env.WhichOneof("body") == "fault_sync_response"
    resp = env.fault_sync_response
    assert len(resp.records) == 1
    assert resp.records[0].code == "SRV_ROBOT_FALL"
    assert resp.records[0].source == "server"
    assert resp.server_seq == 1
    rec = record_to_proto(row)
    assert rec.id == row["id"] and rec.seq == 1
    store.close()


def test_retry_pending_writes_failed_conditions_without_duplicates(tmp_path):
    async def scenario():
        store = FaultStore(tmp_path / "state.sqlite3")
        broadcasts = []

        async def broadcast(env):
            broadcasts.append(env)

        service = FaultService(store, broadcast=broadcast)
        real_append = store.append
        attempts = {"n": 0}

        def flaky_append(**kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise OSError("disk full")
            return real_append(**kwargs)

        store.append = flaky_append  # type: ignore[method-assign]
        await service.set_condition("SRV_INFERENCE_LOST", active=True, text="lost")
        assert store.count() == 0
        assert len(service.snapshot().items) == 0
        assert all(e.WhichOneof("body") != "fault_record" for e in broadcasts)

        written = await service.retry_pending()
        assert len(written) == 1 and store.count() == 1
        items = service.snapshot().items
        assert [i.code for i in items] == ["SRV_INFERENCE_LOST"]
        # Next update must not write the same occurrence again.
        await service.retry_pending()
        assert store.count() == 1
        service.close()

    run(scenario())


def test_store_migrates_legacy_name_text_snapshot_columns(tmp_path):
    import sqlite3
    path = tmp_path / "state.sqlite3"
    legacy = sqlite3.connect(str(path))
    legacy.execute("""
        CREATE TABLE faults (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            seq INTEGER NOT NULL UNIQUE,
            source TEXT NOT NULL,
            robot_id TEXT NOT NULL DEFAULT '',
            code TEXT NOT NULL,
            severity INTEGER NOT NULL,
            name TEXT NOT NULL DEFAULT '',
            text TEXT NOT NULL DEFAULT '',
            fields TEXT NOT NULL DEFAULT '[]',
            detail_key TEXT NOT NULL DEFAULT '',
            at_ms INTEGER NOT NULL,
            updated_at_ms INTEGER NOT NULL
        )
    """)
    import time as _time
    now_ms = int(_time.time() * 1000)
    legacy.execute("""
        INSERT INTO faults(seq, source, robot_id, code, severity, name, text,
            fields, detail_key, at_ms, updated_at_ms)
        VALUES (1, 'server', 'SN', 'SRV_INFERENCE_EXITED', 1, '旧文案', '旧快照',
            '[["exit_code","0"],["duration_s","1.5"]]', '', ?, ?)
    """, (now_ms, now_ms))
    legacy.commit()
    legacy.close()

    store = FaultStore(path)
    cols = [r[1] for r in store._db.execute("PRAGMA table_info(faults)")]
    assert "name" not in cols and "text" not in cols
    rows = store.list_recent()
    assert len(rows) == 1 and rows[0]["code"] == "SRV_INFERENCE_EXITED"
    rec = record_to_proto(rows[0])
    assert rec.code == "SRV_INFERENCE_EXITED"
    assert {f.key: f.value for f in rec.fields}["exit_code"] == "0"
    store.close()


def test_inference_stopped_does_not_clear_unexpected_exit(tmp_path):
    async def scenario():
        store = FaultStore(tmp_path / "state.sqlite3")
        service = FaultService(store)
        await service.on_policy_notice("INFERENCE_EXITED", text="exited",
                                      fields={"exit_code": 1})
        await service.on_policy_notice("INFERENCE_STOPPED", text="stopped")
        assert [i.code for i in service.snapshot().items] == ["SRV_INFERENCE_EXITED"]
        await service.on_policy_notice("INFERENCE_STARTED", text="started")
        assert len(service.snapshot().items) == 0
        service.close()

    run(scenario())


def test_json_gateway_serializes_notice_without_text():
    from rp_server.transport.json_gateway import telemetry_json
    env = Envelope()
    env.notice.seq = 7
    env.notice.code = "INFERENCE_STARTED"
    env.notice.severity = 1
    env.notice.sticky = False
    env.notice.fields.add(key="reason_code", value="2")
    payload = telemetry_json(env)
    assert payload["type"] == "notice"
    assert payload["code"] == "INFERENCE_STARTED"
    assert "text" not in payload
    assert payload["fields"] == {"reason_code": "2"}
