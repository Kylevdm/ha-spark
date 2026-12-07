"""Read behaviour at the REST and mounted MCP adapters."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import respx
from fastapi.testclient import TestClient

from ha_spark import authority
from ha_spark.agent import tools
from ha_spark.api import server
from ha_spark.api.commands import CommandQueue
from ha_spark.api.server import AppState
from ha_spark.api.snapshot_v4 import Authority, Fallback
from ha_spark.daemon_channel import DaemonChannel
from ha_spark.energy import orchestrator, plan_run, publish, sources
from ha_spark.energy.ledger import ForecastLedger
from ha_spark.energy.models import FreeSession, LoadForecast
from ha_spark.energy.octopus import HappyHourBooking, HappyHourReading
from ha_spark.energy.plan_run import StoredPlanRun
from ha_spark.energy.session_allowance import SessionAllowanceCounter
from ha_spark.ha.rest import HomeAssistantRest
from tests.api_helpers import agent_state as _state
from tests.api_helpers import published_client
from tests.native_helpers import native_link
from tests.test_agent_tools_read import snapshot_run
from tests.test_solar_forecasts import _frozen_clock

GENERATED = datetime(2026, 10, 25, 1, 10, tzinfo=UTC)
NOW = GENERATED + timedelta(minutes=10)
SLOTS = tuple(i / 100 for i in range(48))


@pytest.fixture(autouse=True)
def frozen_snapshot_clock(monkeypatch):
    for module in (server, publish, tools, sources, orchestrator, authority):
        monkeypatch.setattr(module, "datetime", _frozen_clock(NOW))
    monkeypatch.setattr(server, "_heartbeat_now", lambda: NOW)
    # set_plan is called at the earlier instant by set_snapshot below.


def set_snapshot(state: AppState, monkeypatch, *, with_run: bool = True) -> StoredPlanRun:
    session = FreeSession("happy_hour", "fixture", GENERATED, GENERATED + timedelta(hours=1))
    record = snapshot_run(at=GENERATED, free_sessions=(session,), forecast=LoadForecast(
        12, SLOTS, "test", date(2026, 10, 25),
    ))
    with monkeypatch.context() as patch:
        patch.setattr(server, "datetime", _frozen_clock(GENERATED))
        state.set_plan(record.run.plan, record if with_run else None)
    return record


def read(client: TestClient, adapter: str, name: str, **arguments):
    if adapter == "rest":
        response = client.get(f"/agent/{name}", params=arguments)
        assert response.status_code == 200
        return response.json()
    response = client.post("/mcp/", headers={"Accept": "application/json, text/event-stream"},
                           json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": f"get_{name}", "arguments": arguments}})
    assert response.status_code == 200
    event = next(line for line in response.text.splitlines() if line.startswith("data: "))
    result = json.loads(event.removeprefix("data: "))["result"]
    assert not result.get("isError"), result
    return result["structuredContent"]


def forbidden(*args, **kwargs):
    raise AssertionError("Unexpected work during an API read")


@pytest.mark.parametrize("adapter", ["rest", "mcp"])
@pytest.mark.parametrize("snapshot", ["none", "plan_only", "undated_plan", "run"])
def test_snapshot_reads_serve_last_plan_or_unavailable(
    tmp_path: Path, monkeypatch, adapter, snapshot,
):
    for module in (tools, plan_run, sources):
        for name in ("current_plan", "gather_inputs"):
            monkeypatch.setattr(module, name, forbidden, raising=False)
    state = _state(tmp_path)
    if snapshot == "undated_plan":
        state = AppState(state.settings, state.settings_service.options_path,
                         settings_service=state.settings_service, plan=snapshot_run().run.plan)
    elif snapshot != "none":
        set_snapshot(state, monkeypatch, with_run=snapshot == "run")
    with published_client(state) as client:
        plan = read(client, adapter, "plan")
        forecast = read(client, adapter, "forecast")
        live = read(client, adapter, "state")

    expected_date = GENERATED.isoformat().replace("+00:00", "Z")
    if snapshot == "none":
        assert plan["status"] == "unavailable"
        assert plan["generated_at"] is plan["plan"] is plan["text"] is None
    else:
        assert plan["status"] == "ok"
        undated = snapshot == "undated_plan"
        assert plan["generated_at"] == (None if undated else expected_date)
        entities = {e["entity_id"]: e["state"] for e in plan["plan"]}
        assert "sensor.ha_spark_target_soc" in entities
        assert entities["sensor.ha_spark_last_run"] == (
            "unavailable" if undated else GENERATED.isoformat()
        )
    if snapshot != "run":
        assert plan["text"] is None
        assert forecast["status"] == live["status"] == "unavailable"
        assert forecast["generated_at"] is forecast["slots"] is forecast["load_kwh"] is None
        assert forecast["source"] is forecast["date"] is None
        assert live["generated_at"] is live["inputs"] is live["devices"] is None
    else:
        assert plan["text"]
        assert live["status"] == forecast["status"] == "ok"
        assert live["generated_at"] == forecast["generated_at"] == expected_date
        assert live["inputs"]["solar_tomorrow_kwh"] == 4
        assert "load_slots" not in live["inputs"]
        assert forecast["slots"] == list(SLOTS)
        assert forecast["date"] == "2026-10-25"


@pytest.mark.parametrize("adapter", ["rest", "mcp"])
@pytest.mark.parametrize("existing_db", [False, True])
@respx.mock
def test_all_six_reads_leave_no_planning_writes(tmp_path: Path, monkeypatch, adapter, existing_db):
    state = _state(
        tmp_path, happy_hour_enabled=True, load_model="auto",
        octopus_backend_api_url="http://octopus.test/v1", octopus_api_key="octopus-fixture-key",
        octopus_account_number="A-TEST",
    )
    stored = set_snapshot(state, monkeypatch)
    session, = stored.run.inputs.free_sessions
    assert session.kind == "happy_hour" and session.start <= NOW < session.end
    monkeypatch.setattr(sources, "fetch_happy_hours", AsyncMock(return_value=HappyHourReading(
        NOW, (HappyHourBooking(session.session_id, session.start, session.end),),
    )))
    db = Path(state.settings.db_path)
    if existing_db:
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE sentinel (value INTEGER)")
            conn.execute("INSERT INTO sentinel VALUES (?)", (42,))
            conn.commit()
    before = {p: p.read_bytes() for p in db.parent.iterdir() if p.is_file()}

    monkeypatch.setattr(orchestrator, "statistics_during_period", AsyncMock(return_value=[]))
    for cls, name in (
        (SessionAllowanceCounter, "update"), (ForecastLedger, "record_signals"),
        (ForecastLedger, "record_forecast"), (HomeAssistantRest, "call_service"),
        (DaemonChannel, "submit"), (CommandQueue, "enqueue"),
    ):
        monkeypatch.setattr(cls, name, forbidden)
    # Keep the credential DB (and its allowed last-seen update) separate so
    # the planning DB still starts missing in the fresh-DB case.
    auth_dir = tmp_path / "credentials"
    auth_dir.mkdir()
    with published_client(state, credential_db=auth_dir / "auth.db") as client:
        TOKEN = client.headers["Authorization"].split()[1]
        for name in ("plan", "state", "forecast", "predictions", "context", "statistics"):
            args = {"range": "day", "at": "2026-10-25"} if name == "statistics" else {}
            body = read(client, adapter, name, **args)
            assert TOKEN not in json.dumps(body)
            assert "octopus-fixture-key" not in json.dumps(body)
            if name == "predictions":
                assert body["decisions"] == []
            if name == "context":
                assert body["facts"] == []
            assert {p: p.read_bytes() for p in db.parent.iterdir() if p.is_file()} == before
            assert state.commands.sequence == 0
            assert not state.commands.pending


@pytest.mark.parametrize("adapter", ["rest", "mcp"])
@pytest.mark.parametrize(("owner", "mode"), [
    ("addon", "protect"),
    ("integration", "optimise"),
    ("marker_missing", "authority_unknown"),
    ("marker_corrupt", "authority_unknown"),
    ("marker_mismatch", "authority_unknown"),
    ("pending_integration", "authority_unknown"),
    ("pending_addon", "authority_unknown"),
    ("rollback_marker", "authority_unknown"),
    ("stale_integration", "authority_unknown"),
    ("no_executor", "authority_unknown"),
])
def test_snapshot_state_uses_confirmed_authority(tmp_path: Path, monkeypatch, adapter, owner, mode):
    seeded = _state(tmp_path)
    settings = seeded.settings
    store = authority.AuthorityStore(settings)
    store.initialise()
    assert store.state is not None
    if owner in ("addon", "pending_integration", "pending_addon", "no_executor"):
        store.save(store.state.model_copy(update={"committed_mode": "protect"}))
    else:
        assert store.handover("pending_integration") == "retired"
        if owner == "rollback_marker":
            assert store.handover("pending_addon") == "active"
        elif owner == "marker_missing":
            store.marker_path.unlink()
        elif owner == "marker_corrupt":
            store.marker_path.write_text("{not json", encoding="utf-8")
        elif owner == "marker_mismatch":
            marker = authority.RetirementMarker(store_id=uuid4(), ownership="retired")
            store.marker_path.write_text(marker.model_dump_json(), encoding="utf-8")
    executor = None if owner == "no_executor" else DaemonChannel(settings)
    if executor:
        executor.authority = store
    state = AppState(settings, tmp_path / "options.json", executor=executor,
                     settings_service=seeded.settings_service)
    if owner not in ("addon", "no_executor"):
        link = native_link(settings)
        v4 = link.v4
        assert v4 is not None
        remote = Authority(
            mode="optimise", epoch=7, store_identity="fixture", transition=None,
            manual_session=None, fallback=Fallback(active=False, causes=()), store_state="ok",
        )
        state.integration_link = replace(
            link, received_at=GENERATED if owner == "stale_integration" else NOW,
            v4=replace(
                v4, authority=remote,
                owner=owner if owner in ("pending_integration", "pending_addon") else "integration",
            ),
        )
    if owner == "marker_missing":
        native = state.native_status()
        assert native is not None
        assert native["mode"] == "optimise"
    set_snapshot(state, monkeypatch)
    with published_client(state) as client:
        assert read(client, adapter, "state")["operating_mode"] == mode
