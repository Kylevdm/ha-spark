"""Mode observations, isolated writer failures and calendar retention."""

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from ha_spark.authority import AuthorityStore, FallbackState, Transition
from ha_spark.config import Settings
from ha_spark.energy import activity
from ha_spark.energy.activity import ActivityEvent, ActivityRecorder, retention_cutoff
from ha_spark.energy.db_path import table_present

NOW = datetime(2028, 8, 31, 12, tzinfo=UTC)
TZ = ZoneInfo("Europe/London")


def rows(path):
    if not table_present(path, "activity"):
        return []
    with closing(sqlite3.connect(path)) as db:
        return db.execute(
            "SELECT at, code, source_id, text, fields FROM activity ORDER BY id",
        ).fetchall()


def event(source, at=NOW):
    return ActivityEvent(at, "mode_change", "protect", source, "Mode change",
                         {"from": "observe", "to": "protect", "requester": "cli", "seen": False})


@pytest.fixture
def recorder(tmp_path):
    settings = Settings(ha_url="http://ha.test", ha_token="t",
                        db_path=str(tmp_path / "activity.db"))
    return ActivityRecorder(settings.db_path, lambda: settings), settings


async def test_addon_commit_differences_and_source_dedup(recorder):
    capture, settings = recorder
    store = AuthorityStore(settings)
    store.initialise()
    state = store.state
    start = datetime.now(UTC)
    capture.addon_state(state)
    assert not capture._queue.qsize()
    for update in [
        {"epoch": 2}, {"last_changed_at": NOW},
        {"epoch": 3, "fallback": FallbackState(active=True, causes=("soc_integrity",))},
        {"transition": Transition(target="protect", steps=("release_holds",), started_at=NOW)},
    ]:
        state = state.model_copy(update=update)
        capture.addon_state(state)
    capture.addon_state(None)
    assert not capture._queue.qsize()
    for epoch, target, requester in [(4, "protect", "cli"), (5, "observe", "ingress"),
                                     (6, "optimise", "system")]:
        state = state.model_copy(update={
            "epoch": epoch, "committed_mode": target, "requester_kind": requester,
        })
        capture.addon_state(state)
    capture.addon_state(state.model_copy(update={"store_id": uuid4(), "committed_mode": "observe"}))
    assert capture._queue.qsize() == 3
    capture.put(event(f"mode:{state.store_id}:4:observe:protect"))
    capture.start()
    await capture.stop()
    saved = rows(settings.db_path)
    assert len(saved) == 3
    for row, source, target, requester in zip(
        saved, ("observe", "protect", "observe"), ("protect", "observe", "optimise"),
        ("cli", "ingress", "system"), strict=True,
    ):
        at, code, _, text, fields = row
        assert start <= datetime.fromisoformat(at) <= datetime.now(UTC)
        assert code == target and text == "Mode change"
        assert json.loads(fields) == {"from": source, "to": target, "requester": requester,
                                     "seen": False}


async def test_overflow_warns_once_until_a_successful_put(recorder, caplog):
    capture, settings = recorder
    for i in range(260):
        capture.put(event(str(i)))
    assert capture._queue.qsize() == 256
    first = capture._queue.get_nowait()
    capture._queue.task_done()
    capture.put(event("recovered"))
    for _ in range(4):
        capture.put(event("dropped"))
    capture.start()
    try:
        await asyncio.wait_for(capture._queue.join(), 5)
    finally:
        await capture.stop()
    assert caplog.messages == ["Activity queue full; events dropped"] * 2
    assert {row[2] for row in rows(settings.db_path)} == {
        str(i) for i in range(1, 256)
    } | {"recovered"}
    assert first.source_id == "0"


async def test_capture_and_write_failures_use_only_fixed_warnings(recorder, caplog, monkeypatch):
    capture, settings = recorder

    class Broken:
        def __getattribute__(self, name):
            raise ValueError("activity_failure_canary")

    capture.addon_state(Broken())
    capture.native_snapshot(Broken(), NOW)
    original = capture._write

    async def write(value):
        if value.source_id == "first":
            raise OSError("activity_failure_canary")
        await original(value)

    monkeypatch.setattr(capture, "_write", write)
    capture.put(event("first"))
    capture.put(event("second"))
    capture.start()
    await capture.stop()
    assert caplog.messages == ["Activity capture failed"] * 2 + ["Activity write failed"]
    assert "activity_failure_canary" not in caplog.text
    assert [row[2] for row in rows(settings.db_path)] == ["second"]


async def test_write_waits_for_another_writers_lock(recorder, caplog):
    # A dropped event is never retried, so ordinary contention must not drop one.
    capture, settings = recorder
    with closing(sqlite3.connect(settings.db_path, isolation_level=None)) as db:
        db.execute("BEGIN IMMEDIATE")
        capture.put(event("waited"))
        capture.start()
        await asyncio.sleep(0.5)
        db.execute("ROLLBACK")
        await asyncio.wait_for(capture._queue.join(), 5)
    await capture.stop()
    assert [row[2] for row in rows(settings.db_path)] == ["waited"]
    assert caplog.messages == []


@pytest.mark.parametrize(("value", "now", "expected"), [
    ("90d", NOW, "2028-06-02T12:00:00+00:00"),
    ("6m", NOW, "2028-02-29T13:00:00+00:00"),
    ("6m", NOW.replace(year=2027), "2027-02-28T13:00:00+00:00"),
    ("2y", NOW.replace(month=2, day=29), "2026-02-28T12:00:00+00:00"),
    ("1d", datetime(2026, 3, 29, 12, tzinfo=UTC), "2026-03-28T13:00:00+00:00"),
    ("9999y", NOW, None),
])
def test_retention_cutoff(value, now, expected):
    cutoff = datetime.fromisoformat(expected) if expected else None
    assert retention_cutoff(value, now, TZ) == cutoff


@pytest.mark.parametrize("value", ["90d", "6m", "2y"])
async def test_prune_keeps_boundary_and_newer_across_batches(recorder, monkeypatch, value):
    capture, settings = recorder
    settings.activity_retention = value
    settings.timezone = TZ.key
    monkeypatch.setattr(activity, "datetime", Mock(now=lambda _: NOW))
    cutoff = retention_cutoff(value, NOW, TZ)
    await capture._write(event("new", NOW))
    await capture._write(event("boundary", cutoff))
    with closing(sqlite3.connect(settings.db_path)) as db:
        db.executemany(
            "INSERT INTO activity (source_id, at, kind, code, text) VALUES (?, ?, ?, ?, ?)",
            [(str(i), activity._key(cutoff - timedelta(microseconds=1)), "mode_change", "protect",
              "Mode change") for i in range(1001)],
        )
        db.commit()
    capture.start()
    # A marker written after the startup prune is done.
    capture.put(event("marker"))
    await capture.stop()
    assert [row[2] for row in rows(settings.db_path)] == ["new", "boundary", "marker"]


async def test_no_retention_opens_nothing_and_missing_table_is_not_created(recorder, monkeypatch):
    capture, settings = recorder
    presence = Mock(wraps=table_present)
    connect = AsyncMock(side_effect=AssertionError("must not open for writing"))
    monkeypatch.setattr(activity, "table_present", presence)
    monkeypatch.setattr(activity.aiosqlite, "connect", connect)
    await capture._prune()
    presence.assert_not_called()
    settings.activity_retention = "90d"
    await capture._prune()
    assert not table_present(settings.db_path, "activity")
    with closing(sqlite3.connect(settings.db_path)) as db:
        db.execute("CREATE TABLE unrelated (n INTEGER)")
    await capture._prune()
    assert not table_present(settings.db_path, "activity")
    connect.assert_not_called()


async def test_next_prune_reads_live_settings_after_failure(recorder, monkeypatch, caplog):
    capture, settings = recorder
    original = capture._prune
    pruned = asyncio.Event()
    attempts = 0
    monkeypatch.setattr(activity, "_PRUNE_INTERVAL", 0.05)
    monkeypatch.setattr(activity, "datetime", Mock(now=lambda _: NOW))

    async def prune():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("activity_failure_canary")
        await original()
        if settings.activity_retention is not None:
            pruned.set()

    monkeypatch.setattr(capture, "_prune", prune)
    capture.put(event("old", NOW - timedelta(days=91)))
    capture.start()
    try:
        await asyncio.wait_for(capture._queue.join(), 2)
        assert len(rows(settings.db_path)) == 1
        settings.activity_retention = "90d"
        await asyncio.wait_for(pruned.wait(), 2)
    finally:
        await capture.stop()
    assert rows(settings.db_path) == []
    assert caplog.messages == ["Activity prune failed"]
