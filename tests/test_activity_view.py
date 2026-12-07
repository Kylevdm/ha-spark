"""Activity projections and the ingress route against temporary SQLite stores."""

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from ha_spark.api.activity_view import activity_payload, axle_rows, slot_payload, slot_rows
from ha_spark.api.server import AppState, build_app
from ha_spark.energy.activity import ActivityEvent, ActivityRecorder
from ha_spark.energy.axle_events import AxleEvent, AxleEventStore
from ha_spark.energy.readiness_ledger import ReadinessLedger, SlotRecord
from ha_spark.energy.slot_measurements import day_bounds
from ha_spark.energy.topology import ConnectionLimits, EffectiveLimits
from tests.test_ui_preview import fixture_payload, freeze_clock
from tests.ui_preview import FIXED_TIME, TIMEZONE, preview_settings

TZ = ZoneInfo(TIMEZONE)
TODAY = FIXED_TIME.astimezone(TZ).date()
START, END = day_bounds(TODAY, TIMEZONE)
SLOT_KEYS = {
    "slot_start", "operating_mode", "native_mode", "ask", "charge_window_fraction",
    "charge_current_a", "export_kw", "hold_state", "import_rate", "export_rate", "event_rate",
}
AXLE_KEYS = {"direction", "start", "end", "accepted_at", "committed_kwh", "rate_gbp_kwh",
             "cancelled_at", "stop_reason"}
CANARIES = ["revision_canary", "sensor.example_forecast_canary", "limit_source_canary",
            "connection_canary", "mode_canary", "corrupt_canary"]


def slot(at: datetime = START, **overrides: object) -> SlotRecord:
    return SlotRecord.model_validate({
        "slot_start": at, "operating_mode": CANARIES[4], "revision_id": CANARIES[0],
        "issued_at": at, "charge_window_fraction": 1, "charge_current_a": 24.5,
        "export_kw": 0, "hold_state": "not_held", "v2l_available": True, "start_energy_kwh": 3,
        "capacity_kwh": 10, "min_soc": 10, "target_cap": 90, "voltage_v": 50,
        "charge_efficiency": 0.9, "max_current_a": 25, "battery_discharge_ceiling_kw": 3.6,
        "import_rate": 0.08, "export_rate": 0.15, "event_rate": None,
        "forecast_model": CANARIES[1], "config_generation": 1, "limits_source": CANARIES[2],
        "effective_limits": EffectiveLimits(inverters=(), banks=(), connections=(
            ConnectionLimits(id=CANARIES[3], import_kw=4, site_export_kw=3),
        )), **overrides,
    })


def axle(at: datetime = START - timedelta(minutes=30)) -> AxleEvent:
    return AxleEvent(start=at, end=at + timedelta(hours=1), accepted_at=at - timedelta(hours=1),
                     rate_gbp_kwh=0.4)


@pytest.mark.parametrize(("export_kw", "fraction", "current", "held", "ask"), [
    (3, 1, 24, True, "export"), (0, 0.5, 24, True, "charge"), (0, 1, 24, False, "charge"),
    (0, 1, None, True, "charge_unrecorded"), (0, 0, 24, True, "hold"), (0, 0, 24, False, "none"),
    (0, 1, None, False, "charge_unrecorded"), (0, 1, 0, False, "none"), (0, 1, -1, False, "none"),
    (3, 1, None, True, "export"), (0, 0, None, False, "none"), (0, 0, None, True, "hold"),
    (0, 1, 0, True, "hold"), (0, 1, -1, True, "hold"),
])
def test_slot_allowlist_and_ask(export_kw, fraction, current, held, ask):
    view = slot_payload(slot(export_kw=export_kw, charge_window_fraction=fraction,
                             charge_current_a=current, hold_state="held" if held else "not_held"),
                        TZ)
    assert set(view) == SLOT_KEYS
    assert view["operating_mode"] == "other" and view["ask"] == ask
    assert view["charge_current_a"] == current


def test_projection_orders_instants_in_repeated_hour():
    day = date(2026, 10, 25)
    start, end = day_bounds(day, TIMEZONE)
    early = start + timedelta(hours=1, minutes=30)
    late = early + timedelta(minutes=30)
    records = slot_rows([slot(early), slot(late)], start, end, TZ)
    events = axle_rows([axle(early), axle(late)], TZ)
    expected = ["2026-10-25T01:00:00+00:00", "2026-10-25T01:30:00+01:00"]
    assert [row["slot_start"] for row in records] == expected
    assert [event["start"] for event in events] == expected
    assert set(events[0]) == AXLE_KEYS


@pytest.mark.parametrize(("offset", "first_offset", "available", "older", "newer"), [
    (0, -2, True, "2026-01-15", None), (-1, -3, True, "2026-01-14", "2026-01-16"),
    (-1, -1, True, None, "2026-01-16"), (0, -1, False, None, None),
    (0, None, True, None, None),
])
def test_calendar_paging(offset, first_offset, available, older, newer):
    day = TODAY + timedelta(days=offset)
    start, end = day_bounds(day, TIMEZONE)
    first = START + timedelta(days=first_offset) if first_offset is not None else None
    view = activity_payload(day, start, end, FIXED_TIME, TZ,
                            [] if available else None, first, [], None)
    assert view["day"]["older"] == older and view["day"]["newer"] == newer


@pytest.mark.parametrize(("day", "hours", "start_offset", "end_offset"), [
    (date(2026, 3, 29), 23, "+00:00", "+01:00"),
    (date(2026, 10, 25), 25, "+01:00", "+00:00"),
])
def test_clock_change_day(day, hours, start_offset, end_offset):
    start, end = day_bounds(day, TIMEZONE)
    bounds = activity_payload(day, start, end, end, TZ, [], None, [], None)["day"]
    assert bounds["start"] == f"{day}T00:00:00{start_offset}"
    assert bounds["end"] == f"{day + timedelta(days=1)}T00:00:00{end_offset}"
    assert datetime.fromisoformat(bounds["end"]) - datetime.fromisoformat(bounds["start"]) == (
        timedelta(hours=hours)
    )


@pytest.fixture
def state(tmp_path, monkeypatch):
    freeze_clock(monkeypatch)
    return AppState(preview_settings(tmp_path), tmp_path / "options.json")


def client_for(state, peer="testclient"):
    # No owner headers (or daemon executor) are needed to use this read.
    return TestClient(build_app(state, ingress_peer=peer))


def inventory(directory, path):
    files = {file.name: file.read_bytes() for file in directory.iterdir()}
    schema = []
    if path.exists():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            schema = db.execute("SELECT * FROM sqlite_master ORDER BY name").fetchall()
    return files, schema


@pytest.mark.parametrize("storage", ["fresh", "neither", "slots", "axle", "both", "corrupt-slot",
                                     "corrupt-axle"])
async def test_activity_route_respects_each_source_and_never_writes(tmp_path, state, caplog,
                                                                  storage):
    path = Path(state.settings.db_path)
    has_slots = storage in {"slots", "both", "corrupt-slot", "corrupt-axle"}
    has_axle = storage in {"axle", "both", "corrupt-slot", "corrupt-axle"}
    if has_slots:
        ledger = ReadinessLedger(str(path))
        for at in (START, START + timedelta(hours=1), START - timedelta(days=1), FIXED_TIME):
            await ledger.record(slot(at))
    if has_axle:
        at_end = axle(END)
        before = axle(START - timedelta(hours=1))  # Ends exactly at midnight; not overlapping.
        await AxleEventStore(str(path))._record((axle(), at_end, before), ())
    if storage in {"neither", "corrupt-slot", "corrupt-axle"}:
        with closing(sqlite3.connect(path)) as db:
            if storage == "neither":
                db.execute("CREATE TABLE unrelated (value INTEGER)")
            elif storage == "corrupt-slot":
                db.execute("UPDATE readiness_slots SET payload = ?", (CANARIES[5],))
            else:
                db.execute("UPDATE axle_events SET stop_reason = ?", (CANARIES[5],))
            db.commit()
    before = inventory(tmp_path, path)
    slots_ok = has_slots and storage != "corrupt-slot"
    axle_ok = has_axle and storage != "corrupt-axle"
    with client_for(state) as client:
        response = client.get("/api/activity")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert inventory(tmp_path, path) == before
    view = response.json()
    assert set(view) == {"day", "sources", "slots", "axle_events", "events", "soc"}
    assert view["day"] == {
        "date": TODAY.isoformat(), "older": "2026-01-15" if slots_ok else None, "newer": None,
        "start": START.astimezone(TZ).isoformat(), "end": END.astimezone(TZ).isoformat(),
    }
    assert view["sources"] == {"readiness_slots": "ok" if slots_ok else "unavailable",
                               "axle_events": "ok" if axle_ok else "unavailable",
                               "activity": "unavailable"}
    assert view["events"] == []
    assert len(view["slots"]) == (2 if slots_ok else 0)
    assert view["soc"] == ([{
        "at": at.isoformat(), "planned_pct": None, "actual_pct": 30.0,
    } for at in (START, START + timedelta(hours=1))] if slots_ok else [])
    assert len(view["axle_events"]) == (1 if axle_ok else 0)
    if slots_ok:
        assert [row["slot_start"] for row in view["slots"]] == [
            (START + timedelta(hours=1)).isoformat(), START.isoformat(),
        ]
        assert view["slots"][0]["operating_mode"] == "other"
        assert view["slots"][0].keys() == fixture_payload("base", "activity")["slots"][0].keys()
        assert set(view["slots"][0]) == SLOT_KEYS
    if axle_ok:
        assert view["axle_events"][0]["start"] == axle().start.isoformat()
        assert view["axle_events"][0].keys() == fixture_payload("base", "activity")[
            "axle_events"][0].keys()
        assert set(view["axle_events"][0]) == AXLE_KEYS
    assert not any(c in response.text or c in caplog.text for c in CANARIES)
    expected_warnings = ([] if slots_ok else ["Readiness slots read failed"]) + (
        [] if axle_ok else ["Axle events read failed"]
    )
    assert sorted(record.getMessage() for record in caplog.records
                  if record.name == "ha_spark.api.activity_view") == sorted(expected_warnings)


async def test_soc_uses_only_overnight_and_trusted_energy_at_each_instant(state, caplog):
    day = date(2025, 10, 26)
    start, _ = day_bounds(day, TIMEZONE)
    ledger = ReadinessLedger(state.settings.db_path)
    evidence = {
        "planned_soc_pct": 89.123, "planned_soc_issued_at": datetime.fromisoformat("2001-01-01"),
        "soc_status": "status_canary", "soc_value_pct": 87.123, "forecast_load_kwh": 11.123,
        "forecast_solar_kwh": 12.123, "planned_purchase_kwh": 13.123,
    }
    for minute, energy, capacity, planned, native in (
        (150, 1e308, 1, 32, "protect"), (120, None, 10, 31, "mode_canary"),
        (90, 3, 10, 30, "observe"), (60, 3, 0, None, None),
    ):
        await ledger.record(slot(start + timedelta(minutes=minute), start_energy_kwh=energy,
                                 capacity_kwh=capacity, overnight_soc_pct=planned,
                                 native_mode=native, **evidence))
    with client_for(state) as client:
        response = client.get(f"/api/activity?day={day}")
    view = response.json()
    assert view["soc"] == [
        {"at": "2025-10-26T01:00:00+01:00", "planned_pct": None, "actual_pct": None},
        {"at": "2025-10-26T01:30:00+01:00", "planned_pct": 30, "actual_pct": 30},
        {"at": "2025-10-26T01:00:00+00:00", "planned_pct": 31, "actual_pct": None},
        {"at": "2025-10-26T01:30:00+00:00", "planned_pct": 32, "actual_pct": None},
    ]
    assert [r["native_mode"] for r in view["slots"]] == ["protect", "unknown", "observe", None]
    assert all(set(r) == SLOT_KEYS for r in view["slots"])
    for private in (*evidence, "capacity_kwh", "start_energy_kwh", "1e+308", "mode_canary",
                    "2001-01-01", *(str(v) for v in evidence.values())):
        assert private not in response.text + caplog.text


async def test_activity_mode_rows_at_day_bounds_and_repeated_hour(state, tmp_path):
    day = date(2025, 10, 26)
    start, end = day_bounds(day, TIMEZONE)
    path = Path(state.settings.db_path)
    recorder = ActivityRecorder(str(path), lambda: state.settings)
    fields = {"from": "observe", "to": "protect", "requester": "unknown", "seen": True}
    for i, at in enumerate((start - timedelta(microseconds=1), start,
                            start + timedelta(hours=1, minutes=30),
                            start + timedelta(hours=2), end)):
        await recorder._write(ActivityEvent(at, "mode_change", "protect", f"row-{i}",
                                            "Mode change", fields))
    await recorder._write(ActivityEvent(start, "future_kind", "ignored", "future", "", None))
    before = inventory(tmp_path, path)
    with client_for(state) as client:
        view = client.get(f"/api/activity?day={day}").json()
        empty = client.get("/api/activity").json()
    assert view["sources"]["activity"] == empty["sources"]["activity"] == "ok"
    assert empty["events"] == []
    assert view["day"]["older"] is None
    assert view["events"] == [{"at": at, "kind": "mode_change", **fields} for at in (
        "2025-10-26T01:00:00+00:00", "2025-10-26T01:30:00+01:00", "2025-10-26T00:00:00+01:00",
    )]
    assert inventory(tmp_path, path) == before
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM activity")
    before = inventory(tmp_path, path)
    with client_for(state) as client:
        empty_table = client.get(f"/api/activity?day={day}").json()
    assert empty_table["sources"]["activity"] == "ok" and empty_table["events"] == []
    assert inventory(tmp_path, path) == before


@pytest.mark.parametrize(("kind", "fields", "local"), [
    ("export", {"code": "armed", "window": {"start": "2025-10-26T00:30:00+00:00",
                                            "end": "2025-10-26T01:30:00+00:00"}},
     {"code": "armed", "window": {"start": "2025-10-26T01:30:00+01:00",
                                   "end": "2025-10-26T01:30:00+00:00"}}),
    ("command", {"command": "sync_clock", "outcome": "refused", "reason": None}, None),
    ("notification", {"code": "v2l_request"}, None),
])
async def test_activity_event_shapes_and_invalid_rows(state, kind, fields, local):
    day = date(2025, 10, 26)
    start, _ = day_bounds(day, TIMEZONE)
    path = state.settings.db_path
    await ReadinessLedger(path).record(slot(start))
    await AxleEventStore(path)._record((axle(start),), ())
    recorder = ActivityRecorder(path, lambda: state.settings)
    recorder.start()
    recorder.put(ActivityEvent(start, kind, "code", "source_id", "Fixed text", fields))
    await recorder.stop()
    with client_for(state) as client:
        url = f"/api/activity?day={day}"
        valid = client.get(url).json()
        assert valid["sources"] == dict.fromkeys(("readiness_slots", "axle_events", "activity"),
                                                 "ok")
        assert valid["events"] == [{"at": "2025-10-26T00:00:00+01:00", "kind": kind,
                                    **(local or fields)}]
        for raw in ("not json", json.dumps(fields | {"extra": "private_canary"}),
                    json.dumps(fields | {next(iter(fields)): "invalid code"})):
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE activity SET fields = ?", (raw,))
            invalid = client.get(url)
            assert invalid.status_code == 200 and "private_canary" not in invalid.text
            assert invalid.json() == valid | {"events": [], "sources":
                                              valid["sources"] | {"activity": "unavailable"}}


@pytest.mark.parametrize("fields", ["activity_canary", '{"from":"observe","to":"protect",'
                                    '"requester":"cli","seen":false,"extra":"activity_canary"}',
                                    '{"from":"observe","to":"protect","requester":"cli","seen":0}'])
async def test_corrupt_activity_degrades_only_this_source(state, caplog, fields):
    path = state.settings.db_path
    await ReadinessLedger(path).record(slot())
    await AxleEventStore(path)._record((axle(),), ())
    recorder = ActivityRecorder(path, lambda: state.settings)
    await recorder._write(ActivityEvent(START, "mode_change", "protect", "source", "", None))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE activity SET fields = ?", (fields,))
    with client_for(state) as client:
        response = client.get("/api/activity")
    view = response.json()
    assert view["sources"] == {"activity": "unavailable", "readiness_slots": "ok",
                               "axle_events": "ok"}
    assert not view["events"] and view["slots"] and view["axle_events"]
    assert caplog.messages.count("Activity read failed") == 1
    assert "activity_canary" not in response.text + caplog.text


async def test_available_empty_day_and_navigation(state):
    path = state.settings.db_path
    await ReadinessLedger(path).record(slot())
    await AxleEventStore(path)._record((), ())
    with client_for(state) as client:
        first = client.get("/api/activity?day=2026-01-16").json()
        previous = client.get("/api/activity?day=2026-01-15").json()
    assert first["day"]["older"] is None and first["day"]["newer"] is None
    assert previous["day"]["date"] == "2026-01-15"
    assert previous["day"]["newer"] == "2026-01-16"
    assert previous["slots"] == previous["axle_events"] == []
    assert previous["sources"]["readiness_slots"] == previous["sources"]["axle_events"] == "ok"


@pytest.mark.parametrize("query", ["day=2026-1-16", "day=20260116", "day=", "day=2026-W03-5",
                                   "day=2026-01-17", "day=2026-01-16&day=2026-01-16",
                                   "day=2026-01-16&extra=private", "extra=private"])
def test_invalid_activity_day_is_fixed_and_uncacheable(state, query):
    with client_for(state) as client:
        response = client.get(f"/api/activity?{query}")
    assert response.status_code == 400
    assert response.json() == {"error": "invalid activity day"}
    assert response.headers["Cache-Control"] == "no-store"


def test_activity_respects_peer_repair_and_read_only_method(state):
    with client_for(state, peer="other") as client:
        assert client.get("/api/activity").status_code == 403
    with client_for(state) as client:
        assert client.post("/api/activity").status_code == 405
        state.settings_service.repair = ["unavailable configuration"]
        response = client.get("/api/activity")
        assert response.status_code == 503
        assert response.json() == {"error": "configuration_repair"}
