"""Savings route through the real ingress app and a temporary SQLite ledger."""

import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from ha_spark.api import server
from ha_spark.api.server import AppState, build_app
from ha_spark.energy.axle_events import AxleEvent, AxleEventStore
from ha_spark.energy.energy_ledger import ComponentFlow, EnergyLedger
from ha_spark.energy.ledger_repair import _finish_repair, claim_repair
from ha_spark.energy.slot_measurements import HALF_HOUR, day_bounds
from ha_spark.health import Status, check_ledger_components
from tests.test_owner_mode import settings_at
from tests.test_savings_view import priced_passes as priced_passes
from tests.test_stats_cost import happy_hour, row

NOW = datetime(2026, 1, 20, 23, tzinfo=UTC)
WEEK = datetime(2026, 1, 18, 23, tzinfo=UTC)  # Monday at midnight in Paris.
FIRST = datetime(2026, 1, 15, 11, tzinfo=UTC)
CANARIES = ("session_canary", "revision_canary", "example_hidden_flow")
NULLS = dict.fromkeys(("start", "end", "actual_cost", "no_battery_cost", "battery_savings",
                       "axle_earnings", "free_session_value", "coverage_pct"))


@pytest.fixture
def state(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr("ha_spark.api.server.datetime", Clock)
    settings = settings_at(tmp_path).model_copy(update={"timezone": "Europe/Paris"})
    return AppState(settings, tmp_path / "options.json")


def client_for(state):
    # The socket peer grants ingress access; no owner write headers are needed.
    return TestClient(build_app(state, ingress_peer="testclient"))


def make_ledger(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE energy_ledger_slots (slot_start TEXT PRIMARY KEY, payload TEXT)")


def check_shape(response, ledger, *, missing=()):
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    result = response.json()
    assert result.keys() == {"ledger", "ranges", "missing_components"}
    assert result["ledger"] == ledger
    assert result["missing_components"] == list(missing)
    assert [entry["range"] for entry in result["ranges"]] == ["week", "month", "all"]
    for entry in result["ranges"]:
        assert entry.keys() == NULLS.keys() | {"range"}
        if ledger == "unavailable":
            assert entry == {"range": entry["range"], **NULLS}
    return result["ranges"]


@pytest.mark.asyncio
async def test_matches_statistics_and_keeps_pricing_evidence_private(state, priced_passes):
    path = state.settings.db_path
    make_ledger(path)
    lead = WEEK - HALF_HOUR
    session = happy_hour(lead, session_id=CANARIES[0], revision_id=CANARIES[1])
    first = row(FIRST)
    first.components["grid_import"] = ComponentFlow(kwh=3, provenance="hourly_backfill")
    second_half = row(WEEK, imported=6, house=6, solar=0, exported=0, **session)
    second_half.components[CANARIES[2]] = ComponentFlow(kwh=1, provenance="boundary")
    event_start = WEEK + HALF_HOUR
    rows = [first, row(lead, imported=12, house=12, solar=0, exported=0, **session),
            second_half, row(event_start, exported=2)]
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany("INSERT INTO energy_ledger_slots VALUES (?, ?)",
                       [(r.slot_start.isoformat(), r.model_dump_json()) for r in rows])
    event = AxleEvent(start=event_start, end=event_start + HALF_HOUR, accepted_at=lead,
                      rate_gbp_kwh=0.5, committed_kwh=2)
    await AxleEventStore(path)._record((event,), ())

    with client_for(state) as client:
        response = client.get("/api/savings")
        week, month, all_time = check_shape(response, "ok")
        assert all(canary not in response.text for canary in CANARIES)
        history = client.get("/api/history?range=month")
    assert history.status_code == 200
    history = history.json()
    for key in ("actual_cost", "no_battery_cost", "battery_savings"):
        assert month[key] == history["range_totals"][key]
    assert month["coverage_pct"] / 100 == history["range_totals"]["cost_coverage"]
    assert month["axle_earnings"] == sum(
        day["earnings_gbp"] for day in history["axle"]["earnings_by_day"]
    ) == 1.0
    assert month["battery_savings"] == 1.5  # Includes the Axle credit, not the free-session value.
    assert month["free_session_value"] == 4.0
    assert [entry["start"] for entry in (week, month, all_time)] == [
        "2026-01-19T00:00:00+01:00", "2026-01-01T00:00:00+01:00", "2026-01-15T12:00:00+01:00",
    ]
    assert {entry["end"] for entry in (week, month, all_time)} == {"2026-01-21T00:00:00+01:00"}
    assert week["free_session_value"] == 1.0  # The earlier half-hour prices this one but adds £0.
    assert all_time["coverage_pct"] == 100 * (3 / 264)
    assert priced_passes == [("day", 2), ("slot", 2), ("day", 3), ("slot", 3),
                             ("month", 3), ("slot", 3)]


def schema(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT * FROM sqlite_master").fetchall()


@pytest.mark.parametrize("exists", [False, True])
def test_missing_ledger_is_unavailable_without_creating_a_store(state, tmp_path, exists):
    path = tmp_path / "other.sqlite"
    state.settings = state.settings.model_copy(update={"db_path": str(path)})
    if exists:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE unrelated (value INT)")
        original_schema = schema(path)
    files = sorted(tmp_path.iterdir())
    with client_for(state) as client:
        check_shape(client.get("/api/savings"), "unavailable")
    assert sorted(tmp_path.iterdir()) == files
    if exists:
        assert schema(path) == original_schema


def test_empty_ledger_keeps_calendar_bounds(state, priced_passes):
    make_ledger(state.settings.db_path)
    with client_for(state) as client:
        week, month, all_time = check_shape(client.get("/api/savings"), "ok")
    for entry in (week, month):
        assert entry["start"] is not None and entry["end"] is not None
        assert entry["coverage_pct"] == entry["axle_earnings"] == 0.0
        assert all(entry[key] is None for key in
                   ("actual_cost", "no_battery_cost", "battery_savings", "free_session_value"))
    assert all_time == {"range": "all", **NULLS}
    assert priced_passes == [("day", 0), ("slot", 0)] * 2


@pytest.mark.parametrize("failure", ["database", "row", "reader", "aggregation"])
def test_failed_read_is_unavailable_with_fixed_warning(state, monkeypatch, caplog, failure):
    path = state.settings.db_path

    def fail(*args):
        raise RuntimeError("failure_canary")

    if failure == "database":
        with open(path, "w") as file:
            file.write("not a database")
    else:
        make_ledger(path)
    if failure == "row":
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO energy_ledger_slots VALUES (?, ?)",
                       (WEEK.isoformat(), "failure_canary"))
    if failure == "reader":
        async def slots(*args):
            fail()
        monkeypatch.setattr(EnergyLedger, "slots", slots)
    if failure == "aggregation":
        monkeypatch.setattr("ha_spark.api.server.savings_range", fail)
    with client_for(state) as client:
        response = client.get("/api/savings")
        check_shape(response, "unavailable")
    assert "failure_canary" not in response.text
    assert [r.getMessage() for r in caplog.records if r.name == "ha_spark.api.server"] == [
        "Savings read failed",
    ]


def test_repair_gate_blocks_savings_before_reading(state, monkeypatch):
    def fail(*args):
        pytest.fail("Ledger accessed during configuration repair")

    state.settings_service.repair = ["repair_canary"]
    monkeypatch.setattr("ha_spark.api.server.table_present", fail)
    with client_for(state) as client:
        response = client.get("/api/savings")
    assert response.status_code == 503
    assert response.json() == {"error": "configuration_repair"}


@pytest.fixture
def first_slot_reads():
    # The all-time aggregation reads first_slot once, even for an empty ledger.
    with patch.object(EnergyLedger, "first_slot", autospec=True,
                      side_effect=EnergyLedger.first_slot) as spy:
        yield spy


def test_savings_cache_expires_at_utc_half_hour(state, monkeypatch, first_slot_reads):
    make_ledger(state.settings.db_path)
    state.settings = state.settings.model_copy(update={"timezone": "Asia/Kathmandu"})
    boundary = NOW + HALF_HOUR
    with client_for(state) as client:
        first = check_shape(client.get("/api/savings"), "ok")
        monkeypatch.setitem(globals(), "NOW", boundary - timedelta(seconds=1))
        assert check_shape(client.get("/api/savings"), "ok") == first
        assert first_slot_reads.call_count == 1
        monkeypatch.setitem(globals(), "NOW", boundary)
        assert check_shape(client.get("/api/savings"), "ok") != first
        assert first_slot_reads.call_count == 2


async def test_concurrent_savings_requests_share_one_pass(state, monkeypatch, first_slot_reads):
    make_ledger(state.settings.db_path)
    barrier = asyncio.Barrier(2)
    read_repair = server.last_repair

    async def simultaneous_lookup(db_path):
        repair = await read_repair(db_path)
        await asyncio.wait_for(barrier.wait(), timeout=5)
        return repair

    monkeypatch.setattr(server, "last_repair", simultaneous_lookup)
    app = build_app(state, ingress_peer="testclient")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("testclient", 1)),
        base_url="http://local",
    ) as client:
        first, second = await asyncio.gather(client.get("/api/savings"), client.get("/api/savings"))
    assert check_shape(first, "ok") == check_shape(second, "ok")
    assert first_slot_reads.call_count == 1


async def test_savings_cache_invalidated_on_repair_claim_and_finish(state, first_slot_reads):
    path = state.settings.db_path
    make_ledger(path)
    with client_for(state) as client:
        check_shape(client.get("/api/savings"), "ok")
        assert first_slot_reads.call_count == 1
        repair_id = await claim_repair(path, NOW)
        assert repair_id is not None
        check_shape(client.get("/api/savings"), "ok")
        assert first_slot_reads.call_count == 2
        assert await _finish_repair(path, repair_id, "done", NOW, 1, 0, 0)
        check_shape(client.get("/api/savings"), "ok")
        assert first_slot_reads.call_count == 3


def test_savings_unavailable_is_not_cached(state):
    with client_for(state) as client:
        check_shape(client.get("/api/savings"), "unavailable")
        make_ledger(state.settings.db_path)
        check_shape(client.get("/api/savings"), "ok")


@pytest.mark.parametrize("setting", ["db_path", "timezone", "derive_solar_generation_entity"])
def test_savings_cache_invalidated_by_settings(state, tmp_path, first_slot_reads, setting):
    make_ledger(state.settings.db_path)
    other_db = str(tmp_path / "other.sqlite")
    make_ledger(other_db)
    value = {"db_path": other_db, "timezone": "UTC",
             "derive_solar_generation_entity": "sensor.replacement"}[setting]
    with client_for(state) as client:
        check_shape(client.get("/api/savings"), "ok")
        state.settings = state.settings.model_copy(update={setting: value})
        check_shape(client.get("/api/savings"), "ok")
    assert first_slot_reads.call_count == 2


def test_savings_failure_preserves_cached_entry_for_another_key(state, tmp_path, first_slot_reads):
    settings = state.settings
    make_ledger(settings.db_path)
    broken_db = tmp_path / "broken.sqlite"
    broken_db.write_text("not a database")
    with client_for(state) as client:
        first = check_shape(client.get("/api/savings"), "ok")
        state.settings = settings.model_copy(update={"db_path": str(broken_db)})
        check_shape(client.get("/api/savings"), "unavailable")
        state.settings = settings
        assert check_shape(client.get("/api/savings"), "ok") == first
    assert first_slot_reads.call_count == 1


def store_slots(path, rows):
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany("INSERT OR REPLACE INTO energy_ledger_slots VALUES (?, ?)",
                       [(r.slot_start.isoformat(), r.model_dump_json()) for r in rows])


def ledger_bytes(path):
    return path.read_bytes() if path.exists() else None


@pytest.mark.parametrize(("day", "count"), [
    (date(2026, 1, 20), 48), (date(2026, 3, 29), 46), (date(2026, 10, 25), 50),
])
async def test_missing_sensor_on_a_complete_local_day(state, monkeypatch, day, count):
    entities = {"derive_solar_generation_entity": "sensor.solar_canary",
                "v2l_power_entity": "sensor.v2l_canary"}
    state.settings = state.settings.model_copy(update=entities)
    start, end = day_bounds(day, state.settings.timezone)
    assert (end - start) // HALF_HOUR == count
    due = end + timedelta(hours=2)
    path = Path(state.settings.db_path)
    make_ledger(path)
    rows = [row(start + i * HALF_HOUR, solar=None) for i in range(count)]
    store_slots(path, rows)

    # Even a whole day of gaps is ignored before its fill has had a chance.
    early = await check_ledger_components(state.settings, due - timedelta(seconds=1))
    assert early.status is Status.OK
    monkeypatch.setitem(globals(), "NOW", due)
    original = await asyncio.to_thread(path.read_bytes)
    with respx.mock(assert_all_called=False) as ha, client_for(state) as client:
        response = client.get("/api/savings")
        check_shape(response, "ok", missing=("solar_generation", "v2l"))
        assert ha.calls.call_count == 0
    assert await asyncio.to_thread(path.read_bytes) == original
    for private in (*entities, *entities.values()):
        assert private not in response.text

    warning = await check_ledger_components(state.settings, due)
    assert warning.name == "Ledger sensors"
    assert warning.status is Status.WARN
    for field, entity in entities.items():
        assert f"{field} ({entity})" in warning.detail
    assert "Statistics and savings" in warning.detail and "about 10 days" in warning.detail

    # The only values in the whole day, even when zero, clear both warnings.
    rows[-1].components["solar_generation"] = ComponentFlow(kwh=0, provenance="statistics_fill")
    rows[-1].components["v2l"] = ComponentFlow(kwh=0, provenance="boundary")
    store_slots(path, rows[-1:])
    monkeypatch.setitem(globals(), "NOW", due + HALF_HOUR)
    with client_for(state) as client:
        check_shape(client.get("/api/savings"), "ok")
    cleared = await check_ledger_components(state.settings, due + HALF_HOUR)
    assert cleared.name == "Ledger sensors"
    assert cleared.status is Status.OK


async def test_before_fill_due_checks_day_before_yesterday(state, monkeypatch):
    state.settings = state.settings.model_copy(
        update={"derive_solar_generation_entity": "sensor.pv"},
    )
    day = date(2026, 1, 19)
    start, end = day_bounds(day, state.settings.timezone)
    _, yesterday_end = day_bounds(day + timedelta(days=1), state.settings.timezone)
    now = yesterday_end + timedelta(hours=1)
    monkeypatch.setitem(globals(), "NOW", now)
    path = state.settings.db_path
    make_ledger(path)
    # Yesterday has a value; the day before (the day being checked) does not.
    rows = [row(start + i * HALF_HOUR, solar=None) for i in range(48)]
    store_slots(path, [*rows, row(end, solar=0)])
    with client_for(state) as client:
        check_shape(client.get("/api/savings"), "ok", missing=("solar_generation",))
    warning = await check_ledger_components(state.settings, now)
    assert warning.status is Status.WARN
    assert "derive_solar_generation_entity (sensor.pv)" in warning.detail


@pytest.mark.parametrize("coverage", ["no_file", "no_table", "empty", "partial", "unreadable"])
async def test_no_missing_sensor_warning_without_a_readable_full_day(state, coverage):
    settings = state.settings.model_copy(update={"derive_solar_generation_entity": "sensor.pv"})
    path = Path(settings.db_path)
    start, end = day_bounds(date(2026, 1, 20), settings.timezone)
    if coverage == "no_table":
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE unrelated (value INT)")
    elif coverage != "no_file":
        make_ledger(path)
    if coverage == "partial":
        # A row immediately outside the day cannot make up for a gap inside it.
        store_slots(path, [row(start + i * HALF_HOUR, solar=None) for i in range(1, 49)])
    if coverage == "unreadable":
        store_slots(path, [row(start + i * HALF_HOUR, solar=None) for i in range(48)])
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE energy_ledger_slots SET payload = ? WHERE slot_start = ?",
                       ("invalid row", start.isoformat()))
    before = await asyncio.to_thread(ledger_bytes, path)
    result = await check_ledger_components(settings, end + timedelta(hours=2))
    assert result.status is Status.OK
    assert await asyncio.to_thread(ledger_bytes, path) == before
