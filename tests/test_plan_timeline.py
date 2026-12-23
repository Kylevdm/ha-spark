"""Ingress serialises the stored planner view, never recomputing a plan."""

import json
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from ha_spark.api.server import INGRESS_PROXY_IP, build_app
from ha_spark.api.status_view import SocProjection
from ha_spark.energy.models import FreeSession, LoadForecast, PlannerInputs
from ha_spark.energy.plan_run import PlanRun, StoredPlanRun
from ha_spark.energy.plan_view import _SOC_MASKED
from ha_spark.energy.planner import compute_plan
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus
from ha_spark.energy.tariff import apply_import_overlay, fixed_schedule
from tests.api_helpers import outside_ingress_client, owner_client
from tests.test_api import _soc, _state
from tests.test_planner import cfg
from tests.test_planner_slots_view import LONDON, slot_inputs


def stored_run(*, slots=True, measurement=None, free_sessions=()):
    inputs = PlannerInputs(
        soc=measurement or _soc(40), solar_tomorrow_kwh=4, predicted_home_load_kwh=12,
        load_slots=(0.25,) * 48 if slots else None,
        horizon_start=datetime(2026, 10, 25, 0, 30, tzinfo=UTC),
        now=datetime(2026, 10, 25, 1, 10, tzinfo=UTC),
    )
    inputs = replace(inputs, free_sessions=free_sessions)
    config = cfg()
    schedule = apply_import_overlay(fixed_schedule(inputs, config), inputs, config)
    plan = compute_plan(inputs, config, schedule)
    return StoredPlanRun(PlanRun(
        plan, inputs, config, schedule, "test", LoadForecast(12, None, "test"),
        ZoneInfo("Europe/London"),
    ), False)


@pytest.mark.parametrize("slots", [True, False])
def test_ingress_timeline_contract_and_household_dst(tmp_path, slots, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 25, 1, 10, tzinfo=UTC)

    monkeypatch.setattr("ha_spark.energy.publish.datetime", Clock)
    monkeypatch.setattr("ha_spark.api.server.datetime", Clock)
    state = _state(tmp_path)
    record = stored_run(slots=slots)
    state.set_plan(record.run.plan, record)
    # The daemon publishes the tick's observation verdict with the plan.
    state.soc_observation_ok = True
    with owner_client(state) as client:
        body = client.get("/api/plan").json()
        mode = client.get("/api/health").json()["operating_mode"]
    timeline = body.pop("timeline")
    assert body.pop("cell_safety") is None
    assert set(timeline) == {
        "model", "operating_mode", "strategy", "headline", "costs", "lines",
        "horizon_start", "today_start", "slot_minutes", "now", "slots", "soc", "why",
    }
    assert timeline["why"] == json.loads(json.dumps(asdict(record.run.why), allow_nan=False))
    assert timeline["model"] == ("slots" if slots else "daily")
    assert timeline["operating_mode"] == mode
    assert timeline["strategy"] == record.run.plan.strategy
    assert timeline["headline"] == {
        "soc_now": 40, "target_soc": record.run.plan.target_soc,
        "required_kwh": record.run.plan.required_kwh, "min_soc": 20, "capacity_kwh": 26.88,
    }
    assert timeline["costs"] == {
        "planned": record.run.plan.planned_cost, "baseline": record.run.plan.baseline_cost,
        "export_revenue": record.run.plan.export_revenue,
    }
    assert [line["text"] for line in timeline["lines"]] == [
        line.text for line in record.run.plan.view.lines
    ]
    assert any(line["kind"] == "charge" for line in timeline["lines"])
    assert timeline["slot_minutes"] == 30
    assert timeline["horizon_start"] == "2026-10-25T01:30:00+01:00"
    assert timeline["now"] == "2026-10-25T01:10:00+00:00"
    assert timeline["today_start"] == "2026-10-25T00:00:00+01:00"
    if slots:
        assert len(timeline["slots"]) == 48
        assert timeline["slots"][0]["start"] == "2026-10-25T01:30:00+01:00"
        assert timeline["slots"][1]["start"] == "2026-10-25T01:00:00+00:00"
        assert timeline["slots"][0]["load_kwh"] == 0.25
    else:
        assert timeline["slots"] is None
    if slots:
        assert timeline["soc"][0] == {"at": timeline["now"], "soc_pct": 40}
        assert timeline["soc"] == [
            {"at": point.at.astimezone(LONDON).isoformat(), "soc_pct": point.soc_pct}
            for point in record.run.plan.view.soc
        ]
    else:
        assert timeline["soc"] is None
    with TestClient(build_app(state)) as client:
        response = client.get("/api/plan")
    assert response.json() == body
    assert set(response.json()) == {"plan", "generated_at"}
    # The existing response's encoding and key order also stay unchanged.
    with TestClient(build_app(state)) as client:
        assert response.content == client.get("/api/plan").content
    with outside_ingress_client(state, True) as client:
        assert client.get("/api/plan").status_code == 404
    with TestClient(build_app(state, ingress_peer=INGRESS_PROXY_IP),
                    client=("192.0.2.1", 50000)) as client:
        assert client.get("/api/plan", headers={
            "X-Forwarded-For": INGRESS_PROXY_IP, "X-Remote-User-Id": "owner",
        }).status_code == 403


@pytest.mark.parametrize("now,expected", [
    # The request's clock decides today_start, on both DST days ...
    (datetime(2026, 3, 29, 12, tzinfo=UTC), "2026-03-29T00:00:00+00:00"),
    (datetime(2026, 10, 25, 12, tzinfo=UTC), "2026-10-25T00:00:00+01:00"),
    # ... and for a plan computed yesterday, whose horizon starts before today.
    (datetime(2026, 10, 26, 12, tzinfo=UTC), "2026-10-26T00:00:00+00:00"),
])
def test_ingress_timeline_today_start_for_dst_and_stale_horizon(
    tmp_path, monkeypatch, now, expected,
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz is not None else now

    monkeypatch.setattr("ha_spark.api.server.datetime", Clock)
    state = _state(tmp_path)
    record = stored_run()
    state.set_plan(record.run.plan, record)
    with owner_client(state) as client:
        timeline = client.get("/api/plan").json()["timeline"]
    assert timeline["today_start"] == expected
    assert timeline["now"] == record.run.inputs.now.astimezone(LONDON).isoformat()
    assert timeline["horizon_start"] == "2026-10-25T01:30:00+01:00"
    if now.day == 26:
        assert datetime.fromisoformat(timeline["horizon_start"]) < datetime.fromisoformat(expected)


@pytest.mark.parametrize("known", [None, (False, True)])
def test_ingress_timeline_unknown_solar_is_null_not_genuine_zero(tmp_path, known):
    record = stored_run()
    inputs = replace(
        record.run.inputs, solar_slots=(0.0,) * 48,
        solar_slots_known=(known + (True,) * 46 if known is not None else None),
    )
    plan = compute_plan(inputs, record.run.cfg, record.run.schedule)
    record = replace(record, run=replace(record.run, inputs=inputs, plan=plan))
    state = _state(tmp_path)
    state.set_plan(plan, record)
    with owner_client(state) as client:
        slots = client.get("/api/plan").json()["timeline"]["slots"]
    for field in ("solar_kwh", "solar_raw_kwh"):
        assert slots[0][field] == (None if known is not None else 0.0)
        assert slots[1][field] == 0.0


def test_ingress_timeline_null_without_stored_run(tmp_path):
    state = _state(tmp_path)
    with owner_client(state) as client:
        assert client.get("/api/plan").json() == {
            "plan": None, "generated_at": None, "timeline": None, "cell_safety": None,
        }
        state.set_plan(stored_run().run.plan)
        assert client.get("/api/plan").json()["timeline"] is None
        record = stored_run()
        bare = replace(record.run.plan, view=None)
        state.set_plan(bare, replace(record, run=replace(record.run, plan=bare)))
        assert client.get("/api/plan").json()["timeline"] is None


@pytest.mark.parametrize("slots", [True, False])
def test_ingress_timeline_untrusted_soc(tmp_path, slots):
    state = _state(tmp_path)
    record = stored_run(slots=slots, measurement=SocMeasurement(
        status=SocStatus.READ_FAILED, observed_at=datetime(2026, 10, 25, tzinfo=UTC),
    ))
    state.set_plan(record.run.plan, record)
    with owner_client(state) as client:
        timeline = client.get("/api/plan").json()["timeline"]
    assert timeline["headline"] == {
        "soc_now": None, "target_soc": None, "required_kwh": None,
        "min_soc": 20, "capacity_kwh": 26.88,
    }
    assert timeline["costs"] == {"planned": None, "baseline": None, "export_revenue": None}
    assert timeline["why"]["summary"] == "SoC is not trusted, so the plan's figures are hidden."
    assert timeline["why"]["soc_reason"] == "SoC read from Home Assistant failed"
    assert timeline["why"]["forecast_sentence"] is None
    assert timeline["lines"] == [{
        "kind": "warning", "start": None, "end": None, "kwh": None,
        "text": "SoC read from Home Assistant failed",
    }]
    if slots:
        assert len(timeline["slots"]) == 48
        assert all(slot["actions"] == [] for slot in timeline["slots"])
    else:
        assert timeline["slots"] is None
    assert timeline["soc"] == ([] if slots else None)


def test_ingress_plan_masks_a_trusted_plan_when_only_the_observation_is_bad(tmp_path):
    """The current observation gates /api/plan, as it gates /api/status.

    The plan was computed from a trusted reading and the stored plan and run
    keep it; the next observation failed, so the payload is masked exactly as
    a plan made with an untrusted SoC is, and an observation that is ok again
    unmasks it.
    """
    state = _state(tmp_path)
    record = stored_run()
    state.set_plan(record.run.plan, record)
    # The daemon publishes the tick's observation verdict with the plan.
    state.soc_observation_ok = True
    state.soc_observation_ok = False
    state.soc_projection = SocProjection(
        SocStatus.STALE, None, datetime(2026, 10, 25, 1, 20, tzinfo=UTC),
    )
    with owner_client(state) as client:
        body = client.get("/api/plan").json()
    timeline = body["timeline"]
    assert timeline["headline"] == {
        "soc_now": None, "target_soc": None, "required_kwh": None,
        "min_soc": 20, "capacity_kwh": 26.88,
    }
    assert timeline["costs"] == {"planned": None, "baseline": None, "export_revenue": None}
    assert timeline["why"]["summary"] == _SOC_MASKED
    assert timeline["why"]["soc_trusted"] is False
    # The one-source failure sentence of the current observation, not the plan's.
    assert timeline["why"]["soc_reason"] == "SoC report is stale"
    assert timeline["why"]["forecast_sentence"] is None
    assert timeline["soc"] == []
    assert timeline["lines"][0] == {
        "kind": "warning", "start": None, "end": None, "kwh": None,
        "text": "SoC report is stale",
    }
    assert all(slot["actions"] == [] for slot in timeline["slots"])
    # The legacy sensor payload hides the same SoC-derived states.
    by_id = {entity["entity_id"]: entity for entity in body["plan"]}
    for entity_id in (
        "sensor.ha_spark_charge_needed_kwh", "sensor.ha_spark_target_soc",
        "sensor.ha_spark_soc_now", "sensor.ha_spark_deficit_kwh",
        "sensor.ha_spark_planned_cost", "sensor.ha_spark_baseline_cost",
    ):
        assert by_id[entity_id]["state"] == "unavailable", entity_id
    # The stored plan and run are unchanged, and an ok observation unmasks.
    assert record.run.plan.soc.ok and record.run.plan.view.soc
    state.soc_observation_ok = True
    with owner_client(state) as client:
        unmasked = client.get("/api/plan").json()
    assert unmasked["timeline"]["why"]["soc_trusted"] is True
    assert unmasked["timeline"]["headline"]["soc_now"] == 40
    assert unmasked["timeline"]["soc"]
    unmasked_by_id = {entity["entity_id"]: entity for entity in unmasked["plan"]}
    assert unmasked_by_id["sensor.ha_spark_target_soc"]["state"] != "unavailable"


def test_ingress_timeline_uses_daemon_authority_mode(tmp_path):
    state = _state(tmp_path)
    record = stored_run()
    state.set_plan(record.run.plan, record)
    # The daemon publishes the tick's observation verdict with the plan.
    state.soc_observation_ok = True
    state.executor = Mock()
    state.executor.authority_status.return_value = {"mode": "protect"}
    with owner_client(state) as client:
        timeline = client.get("/api/plan").json()["timeline"]
    assert timeline["operating_mode"] == "protect"


def test_timeline_payload_lists_daytime_purchase_and_omits_session_id(tmp_path):
    now = datetime(2026, 10, 25, 1, 10, tzinfo=UTC)
    session_start = now.replace(hour=12, minute=0)
    session_end = session_start + timedelta(hours=1)
    record = stored_run(free_sessions=(
        FreeSession("free_electricity", "private-canary-id", session_start, session_end),
    ))
    assert record.run.plan.daytime_purchases
    purchase, = record.run.plan.daytime_purchases
    state = _state(tmp_path)
    state.set_plan(record.run.plan, record)
    # The daemon publishes the tick's observation verdict with the plan.
    state.soc_observation_ok = True
    with owner_client(state) as client:
        timeline = client.get("/api/plan").json()["timeline"]
    purchase_line = next(line for line in timeline["lines"] if line["text"] == purchase.reason)
    assert purchase_line["kind"] == "charge"
    assert purchase_line["kwh"] == pytest.approx(purchase.energy_kwh)
    assert purchase_line["start"] == purchase.start.isoformat()
    assert purchase_line["end"] == purchase.end.isoformat()
    assert any("charge" in slot["actions"] for slot in timeline["slots"]
               if slot["start"] == purchase.start.isoformat())
    soc = {datetime.fromisoformat(p["at"]): p["soc_pct"] for p in timeline["soc"]}
    assert soc[purchase.end] > soc[purchase.start]  # the SoC rises through the purchase
    json_text = json.dumps(timeline)
    assert "private-canary-id" not in json_text


def test_timeline_observe_suffix_only_on_purchase_lines_and_only_in_observe(tmp_path):
    now = datetime(2026, 10, 25, 1, 10, tzinfo=UTC)
    session_start = now.replace(hour=12, minute=0)
    session_end = session_start + timedelta(hours=1)
    record = stored_run(free_sessions=(
        FreeSession("free_electricity", "x", session_start, session_end),
    ))
    purchase, = record.run.plan.daytime_purchases
    state = _state(tmp_path)
    state.set_plan(record.run.plan, record)
    # The daemon publishes the tick's observation verdict with the plan.
    state.soc_observation_ok = True
    state.executor = Mock()
    state.executor.authority_status.return_value = {"mode": "observe"}
    with owner_client(state) as client:
        timeline = client.get("/api/plan").json()["timeline"]
    suffix = " Simulated in Observe: nothing is written."
    state.executor.authority_status.return_value = {"mode": "optimise"}
    with owner_client(state) as client:
        optimise = client.get("/api/plan").json()["timeline"]
    assert all(suffix not in line["text"] for line in optimise["lines"])
    # Observe differs only in the mode and the purchase line's suffix.
    expected = dict(optimise, operating_mode="observe", lines=[
        dict(line, text=line["text"] + suffix) if line["text"] == purchase.reason else line
        for line in optimise["lines"]
    ])
    assert timeline == expected
    assert any(line["text"] == purchase.reason + suffix for line in timeline["lines"])


@pytest.mark.parametrize("now", [
    datetime(2026, 3, 29, 0, 17, tzinfo=UTC),
    datetime(2026, 10, 25, 0, 17, tzinfo=UTC),
])
def test_ingress_slots_preserve_remaining_numbers_and_household_offsets(tmp_path, now):
    config = cfg(solar_haircut_k=0.5)
    inputs = slot_inputs(now, config)
    schedule = fixed_schedule(inputs, config)
    plan = compute_plan(inputs, config, schedule)
    record = StoredPlanRun(PlanRun(
        plan, inputs, config, schedule, "test", LoadForecast(12, None, "test"), LONDON,
    ), False)
    state = _state(tmp_path)
    state.set_plan(plan, record)
    # The daemon publishes the tick's observation verdict with the plan.
    state.soc_observation_ok = True
    with owner_client(state) as client:
        timeline = client.get("/api/plan").json()["timeline"]
    assert timeline["soc"][0] == {"at": now.astimezone(LONDON).isoformat(), "soc_pct": 30}
    assert timeline["soc"] == [
        {"at": point.at.astimezone(LONDON).isoformat(), "soc_pct": point.soc_pct}
        for point in plan.view.soc
    ]
    for i, slot in enumerate(timeline["slots"]):
        source = plan.view.slots[i]
        assert slot == {
            "start": source.start.astimezone(LONDON).isoformat(),
            "import_price": schedule.prices[i], "export_price": schedule.export_rate,
            "cheap_frac": schedule.cheap_fracs[i],
            "load_kwh": pytest.approx(0.6 * (13 / 30 if i == 0 else 1)),
            "solar_kwh": pytest.approx(0.1 * (13 / 30 if i == 0 else 1)),
            "solar_raw_kwh": pytest.approx(0.2 * (13 / 30 if i == 0 else 1)),
            "actions": list(source.actions),
        }
    assert timeline["slots"][0]["actions"] == ["charge"]
    assert timeline["slots"][0]["start"][-6:] != timeline["slots"][6]["start"][-6:]


@pytest.mark.parametrize("connected", [True, False])
def test_ingress_plan_cell_safety_matches_the_link_and_outside_is_unchanged(
    tmp_path, monkeypatch, connected,
):
    from ha_spark.api.snapshot_v4 import BankCellSafety
    from tests.native_helpers import native_link

    state = _state(tmp_path)
    record = stored_run()
    state.set_plan(record.run.plan, record)
    state.soc_observation_ok = True
    state.executor = Mock()
    state.executor.authority_status.return_value = {"mode": "protect"}
    state.settings = state.settings.model_copy(update={"timezone": "Asia/Tokyo"})
    settings = state.settings
    link = native_link(settings)
    now = datetime(2026, 10, 25, 1, 10, tzinfo=UTC)
    received = now if connected else now - timedelta(seconds=200)
    state.integration_link = replace(
        link,
        received_at=received,
        snapshot=link.snapshot.model_copy(update={
            "api_version": 10, "sent_at": received,
            "household_time_zone": "Asia/Tokyo",
        }),
        v4=replace(link.v4, cell_safety={
            "bank": BankCellSafety(
                state="stopped", reason="cell_high", since=now.isoformat(),
                end="2026-10-25T20:35:00+00:00", pack_id="pack_a", cell_v=3.66,
            ),
        }),
    )
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz is not None else now

    monkeypatch.setattr("ha_spark.api.server.datetime", Clock)
    monkeypatch.setattr("ha_spark.energy.publish.datetime", Clock)
    with owner_client(state) as client:
        body = client.get("/api/plan").json()
    with TestClient(build_app(state)) as client:
        outside = client.get("/api/plan").json()
    if connected:
        assert body["cell_safety"] == {
            "bank": {
                "state": "stopped",
                "sentence": "Charging stopped until 05:35: a cell in pack pack_a reached 3.66 V.",
                "warn": True,
            },
        }
    else:
        assert body["cell_safety"] is None
        assert "Charging stopped" not in json.dumps(body)
    assert outside == {"plan": body["plan"], "generated_at": body["generated_at"]}
    assert "cell_safety" not in outside and "timeline" not in outside
