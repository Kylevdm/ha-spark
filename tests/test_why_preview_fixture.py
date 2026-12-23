"""Build the legacy plan with a display-only preview through current_plan."""

from dataclasses import replace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from ha_spark.api.timeline import timeline_payload
from ha_spark.energy.horizon import compute_horizon_geometry
from ha_spark.energy.models import LoadForecast
from ha_spark.energy.plan_run import StoredPlanRun, current_plan
from ha_spark.energy.topology_record import LoadedTopology
from tests.test_native_limits import multi_bank
from tests.test_plan_why_fixtures import fixture_numbers
from tests.test_planner import cfg
from tests.test_planner_limits import inputs
from tests.test_ui_preview import fixture_payload
from tests.ui_preview import FIXED_TIME, TIMEZONE, preview_settings


async def build_preview_fixture(tmp_path, monkeypatch):
    at = FIXED_TIME.astimezone(ZoneInfo(TIMEZONE))
    config = cfg(capacity_kwh=100, voltage_v=52)
    geometry = compute_horizon_geometry(at, config.window_start, config.window_end, at.tzinfo)
    load = (0.5,) * len(geometry.slot_starts)
    base = inputs()
    inp = replace(
        base, soc=replace(base.soc, value=30, observed_at=at, reported_at=at), now=at,
        geometry=geometry, horizon_start=geometry.horizon_start,
        predicted_home_load_kwh=sum(load), load_slots=load, solar_slots=(0.0,) * len(load),
    )
    forecast = LoadForecast(sum(load), None, "fixture")
    monkeypatch.setattr("ha_spark.energy.plan_run.gather_inputs", AsyncMock(
        return_value=(inp, config, forecast),
    ))
    settings = preview_settings(tmp_path).model_copy(update={"tariff_provider": "fixed"})
    run = await current_plan(
        settings, None, source=None, limits=LoadedTopology("native", 1, multi_bank()),
        major_loads=(), session_cache=AsyncMock(),
    )
    assert run.plan.limits_source == "legacy"
    assert run.plan.limits_preview.limits_source == "native (preview only)"
    timeline = timeline_payload(StoredPlanRun(run, False), "observe", at)
    return fixture_numbers({
        "plan": [], "generated_at": at.isoformat(), "timeline": timeline,
        "cell_safety": None,
    })


async def test_legacy_with_native_preview_fixture_matches_builder(tmp_path, monkeypatch):
    assert fixture_payload("why-preview", "plan") == await build_preview_fixture(
        tmp_path, monkeypatch,
    )
