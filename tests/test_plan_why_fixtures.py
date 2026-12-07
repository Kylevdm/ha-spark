"""Keep the Answer scenarios' explanations tied to computed plans."""

from dataclasses import replace
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest

from ha_spark.api.timeline import timeline_payload
from ha_spark.energy.horizon import compute_horizon_geometry
from ha_spark.energy.models import DispatchSlot, FlexibilityEvent, LoadForecast, PlannerInputs
from ha_spark.energy.plan_run import PlanRun, StoredPlanRun
from ha_spark.energy.planner import compute_plan
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus
from ha_spark.energy.tariff import fixed_schedule
from ha_spark.energy.topology_record import PREVIEW_REASON
from tests.test_native_limits import single
from tests.test_planner import cfg
from tests.test_ui_preview import fixture_payload
from tests.ui_preview import FIXED_TIME, TIMEZONE

SCENARIOS = ("base", "native", "why-normal", "why-export", "why-untrusted",
             "observation-untrusted")


def scenario_plan(scenario):
    """Reuse base's synthetic half-hour inputs at the preview clock."""
    slots = fixture_payload("base", "plan")["timeline"]["slots"]
    tz = ZoneInfo(TIMEZONE)
    config = cfg(solar_haircut_k=0.85)
    at = FIXED_TIME
    if scenario == "native":
        config = replace(config, capacity_kwh=100, voltage_v=52)
    soc_pct = {"why-normal": 65, "why-export": 58}.get(scenario, 30)
    soc = SocMeasurement(status=SocStatus.OK, value=soc_pct, observed_at=at, reported_at=at)
    if scenario == "why-untrusted":
        soc = replace(soc, status=SocStatus.STALE)
    g = compute_horizon_geometry(at, config.window_start, config.window_end, tz)
    # Match the original UI fixture's deliberately abbreviated 24-hour horizon.
    n = len(slots)
    geometry = replace(g, horizon_end=at + timedelta(minutes=30 * n),
                       slot_starts=g.slot_starts[:n], window_fracs=g.window_fracs[:n])
    load = tuple(slot["load_kwh"] for slot in slots)
    solar = tuple(slot["solar_raw_kwh"] or 0.0 for slot in slots)
    inputs = PlannerInputs(
        soc=soc, solar_tomorrow_kwh=sum(solar), predicted_home_load_kwh=sum(load),
        now=at, horizon_start=at, geometry=geometry, load_slots=load, solar_slots=solar,
        solar_slots_known=tuple(slot["solar_raw_kwh"] is not None for slot in slots),
        dispatches=(DispatchSlot(at.replace(hour=16), at.replace(hour=17, minute=30), -6),),
        flexibility_event=FlexibilityEvent(
            at.replace(hour=18), at.replace(hour=20), "export", at, 1,
        ) if scenario == "why-export" else None,
    )
    schedule = fixed_schedule(inputs, config)
    if scenario == "native":
        applied = compute_plan(inputs, config, schedule, topology=single())
        preview = compute_plan(inputs, config, schedule, topology=single(charge=50))
        plan = replace(applied, limits_source="native", limits_preview=replace(
            preview, limits_source="native (preview only)", limits_reason=PREVIEW_REASON,
        ))
    else:
        plan = compute_plan(inputs, config, schedule)
    forecast = LoadForecast(sum(load), None, "fixture")
    run = PlanRun(plan, inputs, config, schedule, "fixture", forecast, tz=tz)
    # "observation-untrusted" is a plan computed from a trusted reading whose
    # current observation has since failed: only the flag masks it, never a
    # change to the stored plan or run.
    observed = (SocMeasurement(SocStatus.STALE, at)
                if scenario == "observation-untrusted" else None)
    timeline = timeline_payload(
        StoredPlanRun(run, False), "observe", at,
        soc_observation_ok=observed is None, observed=observed,
    )
    assert timeline is not None
    return {"plan": [], "generated_at": at.isoformat(), "timeline": timeline}


def fixture_numbers(value):
    """Round float tails for checked-in JSON; ISO instants stay exact."""
    if isinstance(value, float):
        return round(value, 6)
    if isinstance(value, dict):
        return {key: fixture_numbers(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [fixture_numbers(item) for item in value]
    return value


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_fixture_why_matches_the_builder(scenario):
    fixture = fixture_payload(scenario, "plan")["timeline"]
    expected = fixture_numbers(scenario_plan(scenario)["timeline"])
    assert fixture["why"] == expected["why"]
    if scenario != "base":
        assert fixture == expected
    else:
        # Base retains its original rounded chart and headline.
        assert fixture["headline"] == pytest.approx(expected["headline"], abs=0.00005)
        assert fixture["costs"]["planned"] == pytest.approx(
            expected["costs"]["planned"], abs=0.00005,
        )
        assert not fixture["why"]["inverter_allocations"]
