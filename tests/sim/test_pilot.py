import json
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from ha_spark.energy import horizon, planner
from ha_spark.energy.models import DatedChargeWindow, ExportIntent, PlannerConfig
from ha_spark.energy.plan_view import SocPoint
from ha_spark.energy.soc_integrity import SocStatus
from tests.sim.house import Charge, Export, Hold, SelfUse
from tests.sim.pilot import (
    STEP,
    STEPS_PER_SLOT,
    PlannerError,
    action_at,
    plan_at,
    planner_config,
    run,
)
from tests.sim.scenario import HALF_HOUR, PlannerSettings, Scenario, generate, half_hour_starts


@pytest.fixture(autouse=True)
def skip_display_soc_series(monkeypatch: pytest.MonkeyPatch) -> None:
    def empty_series(*args: object, **kwargs: object) -> tuple[SocPoint, ...]:
        return ()

    # The pilot follows the intent and SoC path, not the display series.
    monkeypatch.setattr(planner, "_soc_series", empty_series)


def _case_json(
    start: str = "2026-01-12T22:00:00Z",
    window_start: str = "00:30",
    window_end: str = "05:15",
    days: int = 1,
) -> str:
    zone = "Europe/London"
    slots = half_hour_starts(datetime.fromisoformat(start), days, zone, include_tail=True)
    load = [0.18 + 0.055 * (i % 8) for i in range(len(slots))]
    solar = [0.04 + 0.02 * (i % 5) if 8 <= at.hour < 16 else 0.0 for i, at in enumerate(slots)]
    return json.dumps({
        "seed": 1104, "start": start, "days": days, "time_zone": zone,
        "battery": {
            "true_capacity_kwh": 20, "configured_capacity_kwh": 20, "starting_soc_pct": 32,
            "charge_limit_kw": 5, "discharge_limit_kw": 3, "charge_efficiency": 0.88,
        },
        "planner": {
            "voltage_v": 52, "min_soc": 15, "target_cap": 92, "solar_haircut_k": 1,
            "window_start": window_start, "window_end": window_end, "dno_export_limit_kw": 3.68,
            "supply_max_current_a": 60, "supply_voltage_v": 230, "buffer_pct": 5,
        },
        "load": {"truth": load}, "solar": {"truth": solar},
        "tariff": {"kind": "fixed", "rate_peak": 0.31, "rate_offpeak": 0.08, "rate_export": 0.11},
    })


def test_json_day_and_repeatability() -> None:
    case = Scenario.model_validate_json(_case_json(window_start="00:32", window_end="05:13"))
    result = run(case)
    assert result == run(case)
    assert [r.at for r in result.replans] == [case.start + i * HALF_HOUR for i in range(48)]
    assert [step.at for step in result.steps] == [case.start + i * STEP for i in range(288)]
    for i, replan in enumerate(result.replans):
        steps = result.steps[i * 6:(i + 1) * 6]
        assert sum(step.flows.load_kwh for step in steps) == pytest.approx(case.load.truth[i])
        assert sum(step.flows.solar_kwh for step in steps) == pytest.approx(case.solar.truth[i])
        assert replan.inputs.soc.observed_at == replan.inputs.soc.reported_at == replan.at
        expected_soc = (
            result.steps[i * 6 - 1].soc_after_pct if i else case.battery.starting_soc_pct
        )
        assert replan.inputs.soc_now == expected_soc
    charging = [step.at for step in result.steps if isinstance(step.action, Charge)]
    assert min(charging) == datetime(2026, 1, 13, 0, 35, tzinfo=UTC)
    assert max(charging) == datetime(2026, 1, 13, 5, 10, tzinfo=UTC)


def test_inputs_keep_whole_slots_and_sum_the_served_local_date() -> None:
    case = Scenario.model_validate_json(_case_json("2026-03-28T23:00:00Z", "23:30", "05:10"))
    inputs = plan_at(case, planner_config(case), case.start + timedelta(minutes=37), 32).inputs
    geometry = inputs.geometry
    assert geometry is not None
    assert geometry.slot0_remaining_frac == pytest.approx(23 / 30)
    assert inputs.load_slots == case.load.truth[1:1 + len(geometry.slot_starts)]
    assert inputs.solar_slots == case.solar.truth[1:1 + len(geometry.slot_starts)]
    # The 23-hour served date starts at index 2; the case starts one real hour before it.
    assert inputs.predicted_home_load_kwh == pytest.approx(sum(case.load.truth[2:48]))
    assert inputs.solar_tomorrow_kwh == pytest.approx(sum(case.solar.truth[2:48]))


@pytest.mark.parametrize(("start", "window_start", "window_end", "slots", "window_minutes"), [
    ("2026-01-12T22:00:00Z", "00:30", "05:15", 48, 285),
    ("2026-03-28T23:00:00Z", "23:30", "05:10", 46, 280),
])
def test_perfect_forecast_tracks_after_window(
    start: str, window_start: str, window_end: str, slots: int, window_minutes: int,
) -> None:
    # The planner only drains net load: haircut is 1, solar never exceeds load,
    # capacities match, and even gross load stays below the discharge limit.
    case = Scenario.model_validate_json(_case_json(start, window_start, window_end))
    result = run(case)
    assert len(result.replans) == slots
    geometry = result.replans[0].inputs.geometry
    assert geometry is not None
    assert geometry.window_end - geometry.window_start == timedelta(minutes=window_minutes)
    last = max((r for r in result.replans if r.at <= geometry.window_end), key=lambda r: r.at)
    actual = {step.at + STEP: step.soc_after_pct for step in result.steps}
    compared = [
        (at, expected) for at, expected in last.plan.soc_path
        if at >= geometry.window_end and at <= result.steps[-1].at + STEP
    ]
    values = [actual[at] for at, _ in compared]
    assert len(compared) >= 30
    assert max(values) - min(values) > 40
    for at, expected in compared:
        assert abs(actual[at] - expected) <= 1, (at, actual[at], expected)


def test_every_replan_drives_the_house() -> None:
    # Loads differ from day to day, so keeping an old plan would buy the wrong amount.
    case = Scenario.model_validate_json(_case_json(days=3))
    load = tuple(v * (0.4 if (i // 48) % 2 else 1.5) for i, v in enumerate(case.load.truth))
    case = case.model_copy(update={"load": case.load.model_copy(update={"truth": load})})
    result = run(case)
    assert len(result.steps) == len(result.replans) * STEPS_PER_SLOT == 144 * STEPS_PER_SLOT
    for i, replan in enumerate(result.replans):
        assert replan.plan == planner.compute_plan(replan.inputs, result.config, replan.schedule)
        if i:
            assert replan.inputs.soc_now == result.steps[i * STEPS_PER_SLOT - 1].soc_after_pct
        geometry = replan.inputs.geometry
        assert geometry is not None
        for step in result.steps[i * STEPS_PER_SLOT:(i + 1) * STEPS_PER_SLOT]:
            assert step.action == action_at(replan.plan, step.at, geometry)
    targets = {round(r.plan.charge_intent.target_soc_pct) for r in result.replans}
    assert len(targets) > 1


def test_tail_covers_the_longest_horizon() -> None:
    # A late, short window just before the 25-hour day looks furthest past the scenario's end.
    text = _case_json("2026-10-23T00:00:00+01:00", window_start="22:35", window_end="23:05")
    assert len(run(Scenario.model_validate_json(text)).replans) == 48


def test_planner_gets_the_household_clock_and_p90() -> None:
    case = Scenario.model_validate_json(_case_json("2026-07-12T22:00:00Z"))
    p90 = tuple(i / 100 for i in range(len(case.load.truth)))
    case = case.model_copy(update={"export_p90_kw": p90})
    inputs = plan_at(case, planner_config(case), case.start + HALF_HOUR, 32).inputs
    assert inputs.now is not None and inputs.geometry is not None
    assert inputs.now == case.start + HALF_HOUR
    assert inputs.now.utcoffset() == timedelta(hours=1)
    assert inputs.export_p90_kw == p90[1:1 + len(inputs.geometry.slot_starts)]


def test_first_plan_sees_forecast_not_truth() -> None:
    case = Scenario.model_validate_json(_case_json())
    case = case.model_copy(update={
        "load": case.load.model_copy(update={"forecast": case.load.truth}),
        "solar": case.solar.model_copy(update={"forecast": case.solar.truth}),
    })
    changed_truth = case.model_copy(update={
        "load": case.load.model_copy(update={"truth": tuple(v * 1.6 for v in case.load.truth)}),
        "solar": case.solar.model_copy(update={"truth": tuple(v * 0.3 for v in case.solar.truth)}),
        "battery": case.battery.model_copy(update={"true_capacity_kwh": 13}),
    })
    baseline, changed = run(case), run(changed_truth)
    assert baseline.replans[0].plan == changed.replans[0].plan
    assert baseline.steps[-1].soc_after_pct != changed.steps[-1].soc_after_pct
    changed_forecast = case.model_copy(update={
        "load": case.load.model_copy(update={"forecast": changed_truth.load.truth}),
    })
    assert baseline.replans[0].plan.target_soc != run(changed_forecast).replans[0].plan.target_soc


def test_every_setting_reaches_the_planner() -> None:
    config = planner_config(Scenario.model_validate_json(_case_json()).model_copy(update={
        "planner": PlannerSettings(
            voltage_v=50, min_soc=11, target_cap=93, solar_haircut_k=0.7,
            window_start=time(1, 5), window_end=time(4, 45), dno_export_limit_kw=2.5,
            supply_max_current_a=41, supply_voltage_v=235, buffer_pct=7, strategy="fill",
            driver_kind="alphaess",
        ),
    }))
    assert config == PlannerConfig(
        capacity_kwh=20, voltage_v=50, min_soc=11, target_cap=93, max_current_a=100,
        solar_haircut_k=0.7, window_start=time(1, 5), window_end=time(4, 45),
        battery_discharge_ceiling_kw=3, dno_export_limit_kw=2.5, supply_max_current_a=41,
        supply_voltage_v=235, rate_offpeak=0.08, rate_peak=0.31, rate_export=0.11,
        buffer_pct=7, charge_efficiency=0.88, strategy="fill", driver_kind="alphaess",
    )


def test_house_runs_on_the_truth_and_the_site_limits() -> None:
    data = json.loads(_case_json())
    load = data["load"]["truth"]
    noon = [28 <= i % 48 < 32 for i in range(len(load))]  # 12:00 to 14:00; the case starts at 22:00
    data["load"] = {"truth": [v * 1.7 for v in load], "forecast": load}
    data["solar"] = {"truth": [6.0 if n else 0.0 for n in noon], "forecast": [0.0] * len(load)}
    data["battery"]["true_capacity_kwh"] = 13
    # 10 A at 230 V is 2.3 kW, less than the 3.25 kW charge; the site may export 1 kW.
    data["planner"].update(supply_max_current_a=10, dno_export_limit_kw=1)
    case = Scenario.model_validate_json(json.dumps(data))
    steps = run(case).steps
    for i in range(48):
        slot = steps[i * 6:(i + 1) * 6]
        assert sum(s.flows.load_kwh for s in slot) == pytest.approx(case.load.truth[i])
        assert sum(s.flows.solar_kwh for s in slot) == pytest.approx(case.solar.truth[i])
    assert all(s.soc_after_pct == pytest.approx(s.after_kwh / 13 * 100) for s in steps)
    # The floor is 15 % of the true 13 kWh.
    assert min(s.after_kwh for s in steps) == pytest.approx(1.95)
    charging = [s.flows.import_kwh for s in steps if isinstance(s.action, Charge)]
    assert max(charging) == pytest.approx(2.3 / 12)
    assert max(s.flows.export_kwh for s in steps) == pytest.approx(1 / 12)


def test_action_precedence_and_trust() -> None:
    first = run(Scenario.model_validate_json(_case_json())).replans[0]
    geometry = first.inputs.geometry
    assert geometry is not None
    start, end = geometry.window_start, geometry.window_end
    half_hour = start + HALF_HOUR
    hour = half_hour + HALF_HOUR
    export = ExportIntent(("export", start, hour), start, hour, 1.4, 3.68, (start,), (1.8,))
    intent = replace(
        first.plan.charge_intent,
        target_soc_pct=64,
        export=export,
        daytime_windows=(DatedChargeWindow(start, hour, 71),),
        holds=((start, end + HALF_HOUR),),
    )
    plan = replace(first.plan, charge_intent=intent)
    assert action_at(plan, start, geometry) == Export(1.8)
    assert action_at(plan, half_hour, geometry) == Charge(3.25, 71)
    assert action_at(plan, hour, geometry) == Charge(3.25, 64)
    assert action_at(plan, end, geometry) == Hold()
    assert action_at(plan, end + HALF_HOUR, geometry) == SelfUse()
    unavailable = replace(plan.soc, status=SocStatus.UNAVAILABLE)
    untrusted = replace(plan, soc=unavailable, charge_intent=replace(intent, soc=unavailable))
    no_limits = replace(plan, effective_limits=None)
    for refused in (untrusted, no_limits):
        for at in (start, half_hour, hour):
            assert action_at(refused, at, geometry) == Hold()
        ev_hold = replace(refused, charge_intent=replace(intent, ev_hold_active=True))
        assert action_at(ev_hold, end + HALF_HOUR, geometry) == Hold()
        assert action_at(refused, end + HALF_HOUR, geometry) == SelfUse()


@pytest.mark.parametrize("feature", ["dispatches", "free_sessions", "axle_event", "ev", "faults"])
def test_run_rejects_unsupported_inputs(feature: str) -> None:
    data = json.loads(_case_json())
    window = {"start": data["start"], "end": "2026-01-13T01:00:00Z"}
    data[feature] = {
        "dispatches": [window],
        "free_sessions": [dict(window, kind="free_electricity", session_id="invented")],
        "axle_event": dict(window, direction="export", updated_at=data["start"], rate_gbp_kwh=1),
        "ev": window,
        "faults": [dict(window, kind="soc_unreadable")],
    }[feature]
    with pytest.raises(NotImplementedError, match=feature):
        run(Scenario.model_validate_json(json.dumps(data)))


@pytest.mark.parametrize("kind", ["dynamic", "intelligent"])
def test_run_rejects_non_fixed_tariffs(kind: str) -> None:
    data = json.loads(_case_json())
    data["tariff"].update(kind=kind, import_prices=[0.2] * len(data["load"]["truth"]))
    with pytest.raises(NotImplementedError, match=kind):
        run(Scenario.model_validate_json(json.dumps(data)))


def test_forecast_rejects_unknown_horizon_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    case = Scenario.model_validate_json(_case_json())
    missing = case.start + STEP
    original = horizon.compute_horizon_geometry

    def shifted(now: datetime, start: time, end: time, zone: ZoneInfo) -> horizon.HorizonGeometry:
        geo = original(now, start, end, zone)
        return replace(geo, slot_starts=(missing, *geo.slot_starts[1:]))

    monkeypatch.setattr(horizon, "compute_horizon_geometry", shifted)
    with pytest.raises(PlannerError) as caught:
        plan_at(case, planner_config(case), case.start, 32)
    assert caught.value.at == case.start
    cause = caught.value.__cause__
    assert isinstance(cause, ValueError)
    assert missing.isoformat() in str(cause)


def test_generated_cases_run() -> None:
    for seed in range(10):
        case = generate(seed)
        slots = half_hour_starts(case.start, case.days, case.time_zone)
        result = run(case)
        assert len(result.steps) == len(slots) * STEPS_PER_SLOT, f"seed {seed}"
        offset = timedelta(minutes=case.replan_offset_min)
        replans = sorted({case.start, *(at + offset for at in slots)})
        assert [r.at for r in result.replans] == replans
        for step in result.steps:
            assert step.replan_at == max(at for at in replans if at <= step.at)
