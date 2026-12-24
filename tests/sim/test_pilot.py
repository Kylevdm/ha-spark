import json
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from ha_spark.config import Settings
from ha_spark.energy import horizon, planner
from ha_spark.energy.models import (
    ChargeIntent,
    ChargePlan,
    DatedChargeWindow,
    ExportIntent,
    PlannerConfig,
    PricePoint,
)
from ha_spark.energy.plan_view import SocPoint
from ha_spark.energy.soc_integrity import MAX_UNCHANGED, SocStatus
from tests.sim.house import Charge, Export, Hold, SelfUse
from tests.sim.judges import judge
from tests.sim.pilot import (
    STEP,
    STEPS_PER_SLOT,
    PlannerError,
    Replan,
    _plan_in_force,
    action_at,
    plan_at,
    plan_once,
    planner_config,
    run,
)
from tests.sim.scenario import (
    EV,
    HALF_HOUR,
    AxleEvent,
    DispatchSlot,
    DynamicTariff,
    Fault,
    ForecastError,
    FreeSession,
    IntelligentTariff,
    PlannerSettings,
    ReducedCapacity,
    Scenario,
    Series,
    SocOffset,
    StatusFault,
    generate,
    half_hour_starts,
)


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
    assert action_at(plan, start, geometry, ev_hold=True) == Charge(3.25, 71)
    assert action_at(plan, hour, geometry, ev_hold=True) == Charge(3.25, 64)
    assert action_at(plan, end + HALF_HOUR, geometry, ev_hold=True) == Hold()
    unavailable = replace(plan.soc, status=SocStatus.UNAVAILABLE)
    untrusted = replace(plan, soc=unavailable, charge_intent=replace(intent, soc=unavailable))
    no_limits = replace(plan, effective_limits=None)
    for refused in (untrusted, no_limits):
        for at in (start, half_hour, hour):
            assert action_at(refused, at, geometry) == Hold()
        ev_hold = replace(refused, charge_intent=replace(intent, ev_hold_active=True))
        assert action_at(ev_hold, end + HALF_HOUR, geometry) == Hold()
        assert action_at(refused, end + HALF_HOUR, geometry) == SelfUse()


@pytest.fixture
def case() -> Scenario:
    return Scenario.model_validate_json(_case_json())


def _plan(case: Scenario, now: datetime | None = None) -> Replan:
    return plan_at(case, planner_config(case), now or case.start, case.battery.starting_soc_pct)


def _dynamic(case: Scenario, *first_prices: float) -> DynamicTariff:
    rates = case.tariff
    return DynamicTariff(
        rate_peak=rates.rate_peak, rate_offpeak=rates.rate_offpeak, rate_export=rates.rate_export,
        import_prices=first_prices + (.40,) * (len(case.load.truth) - len(first_prices)),
    )


def test_dynamic_prices_move_the_cheap_slots() -> None:
    case = Scenario.model_validate_json(_case_json("2026-07-12T23:30Z", "00:30", "01:30"))
    base = _plan(case)
    changed = _plan(case.model_copy(update={"tariff": _dynamic(case, .3, .4, -.02, .02)}))
    assert changed.plan.slot_prices is not None and base.plan.slot_prices is not None
    assert changed.plan.slot_prices[:4] == (.3, .4, -.02, .02)
    assert base.plan.slot_prices[:4] == (.08, .08, .31, .31)
    assert changed.schedule.cheap_fracs[:4] == (0, 0, 1, 1)
    assert base.schedule.cheap_fracs[:4] == (1, 1, 0, 0)
    last = changed.inputs.dynamic_prices[-1]
    assert last.start.isoformat() == "2026-07-16T02:00:00+01:00"
    assert last.price == .40 and last.end - last.start == HALF_HOUR


def test_dynamic_price_list_starts_at_local_midnight() -> None:
    case = Scenario.model_validate_json(_case_json("2026-07-12T22:30Z", "23:30", "00:30"))
    case = case.model_copy(update={"tariff": _dynamic(case, .01, .3)})
    zone = ZoneInfo("Europe/London")
    # 23:30 on 12 July is the first price; it leaves the list at midnight.
    assert _plan(case).inputs.dynamic_prices[0].price == .01
    later = _plan(case, case.start + HALF_HOUR).inputs.dynamic_prices
    assert later[0] == PricePoint(datetime(2026, 7, 13, 0, tzinfo=zone),
                                 datetime(2026, 7, 13, 0, 30, tzinfo=zone), .3)


def test_intelligent_prices_keep_the_window_and_clip_the_feed() -> None:
    case = Scenario.model_validate_json(_case_json("2026-07-12T22:00Z"))
    tariff = IntelligentTariff(rate_peak=.31, rate_offpeak=.08, rate_export=.11)
    prices = (.7, .25) + (.2,) * 94 + (.19, .99) + (.4,) * (len(case.load.truth) - 98)
    now = case.start + HALF_HOUR
    base = _plan(case.model_copy(update={"tariff": tariff}), now)
    changed = _plan(case.model_copy(update={
        "tariff": tariff.model_copy(update={"import_prices": prices}),
    }), now)
    points = changed.inputs.dynamic_prices
    zone = ZoneInfo("Europe/London")
    assert len(points) == 96
    assert points[0] == PricePoint(datetime(2026, 7, 12, 23, 30, tzinfo=zone),
                                  datetime(2026, 7, 13, 0, tzinfo=zone), .25)
    assert points[0].start.tzinfo == points[0].end.tzinfo == zone
    assert points[-1].end == now + timedelta(hours=48) and points[-1].price == .19
    assert not base.inputs.dynamic_prices
    assert base.plan.slot_prices is not None and changed.plan.slot_prices is not None
    assert base.plan.slot_prices[0] == .31 and changed.plan.slot_prices[0] == .25
    assert changed.schedule.cheap_fracs == base.schedule.cheap_fracs


def test_settings_ignore_env_and_dotenv(
    case: Scenario, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    for key in ("HA_URL", "HA_TOKEN", "SUPERVISOR_TOKEN", "LOG_LEVEL"):
        monkeypatch.delenv(key, raising=False)
    base = _plan(case)
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    (tmp_path / ".env").write_text("SUPERVISOR_TOKEN=invented-dotenv-token\n", encoding="utf-8")
    assert _plan(case) == base
    unset = plan_once(base.inputs, planner_config(case), base.zone)
    assert unset.settings == Settings.model_construct()


def test_bst_dispatch_is_outside_the_local_window() -> None:
    case = Scenario.model_validate_json(_case_json("2026-07-13T04:30Z"))
    # 04:30 UTC would be inside; 05:30 BST is outside the window ending at 05:15.
    dispatch = DispatchSlot(start=case.start, end=case.start + HALF_HOUR)
    base = _plan(case)
    changed = _plan(case.model_copy(update={"dispatches": (dispatch,)}))
    start, end = changed.schedule.controlled_windows[0]
    assert (start.isoformat(), end.isoformat()) == (
        "2026-07-13T05:30:00+01:00", "2026-07-13T06:00:00+01:00",
    )
    assert changed.plan.charge_intent.holds == ((start, end),)
    assert changed.inputs.ev_hold_charging is None
    assert not base.schedule.controlled_windows and not base.plan.charge_intent.holds


class UnheldDispatch(AssertionError):
    pass


@pytest.mark.xfail(strict=True, raises=UnheldDispatch,
                   reason="#1120: Octopus dispatches are compared in UTC")
def test_intelligent_bst_dispatch_is_held() -> None:
    case = Scenario.model_validate_json(_case_json("2026-07-13T04:30Z"))
    changed = _plan(case.model_copy(update={
        "tariff": IntelligentTariff(rate_peak=.31, rate_offpeak=.08, rate_export=.11),
        "dispatches": (DispatchSlot(start=case.start, end=case.start + HALF_HOUR),),
    }))
    dispatch, = changed.inputs.dispatches
    if dispatch.start.tzinfo is not UTC or dispatch.end.tzinfo is not UTC:
        pytest.fail("the pilot must send UTC, as the Octopus reader does")
    if not changed.plan.charge_intent.holds:
        raise UnheldDispatch


def test_dispatch_purchase_needs_draw_and_unplugging_drops_the_hold(case: Scenario) -> None:
    start = case.start
    end = start + 2 * HALF_HOUR
    dispatch = DispatchSlot(start=start, end=end, charge_in_kwh=2, source="invented")
    ev = EV(start=start, end=start + HALF_HOUR, charge_kw=4)
    offered = case.model_copy(update={
        "dispatches": (dispatch,), "ev": ev, "dispatch_handover": True,
    })
    now = start + STEP
    active = _plan(offered, now)
    base = _plan(offered.model_copy(update={"dispatches": ()}), now)
    slot, = active.inputs.dispatch_purchase_slots
    assert (slot.start, slot.end, slot.charge_in_kwh, slot.source) == (now, ev.end, 2, "invented")
    purchase, = active.plan.daytime_purchases
    assert not purchase.refused and active.inputs.dispatch_handover
    assert not base.inputs.dispatch_purchase_slots and not base.plan.daytime_purchases
    idle = _plan(offered.model_copy(update={"ev": ev.model_copy(update={"charge_kw": 0})}), now)
    assert idle.inputs.dispatches and not idle.inputs.dispatch_purchase_slots
    slow = _plan(offered.model_copy(update={"ev": ev.model_copy(update={"charge_kw": 1})}), start)
    assert slow.inputs.dispatch_purchase_slots and slow.inputs.ev_charging
    assert not idle.inputs.ev_charging
    assert idle.inputs.car_plugged_in and idle.inputs.ev_hold_charging is False
    away = _plan(offered, ev.end)
    assert away.inputs.unrated_dispatches == active.inputs.dispatches
    assert not away.inputs.dispatches and not away.inputs.dispatch_purchase_slots
    assert not away.plan.charge_intent.holds
    assert not _plan(offered, end).inputs.unrated_dispatches


def test_free_electricity_overlay_is_executed() -> None:
    case = Scenario.model_validate_json(_case_json("2026-07-12T22:00Z"))
    free = FreeSession(start=case.start, end=case.start + HALF_HOUR,
                       kind="free_electricity", session_id="free")
    base = _plan(case)
    result = run(case.model_copy(update={"free_sessions": (free,)}))
    first, later, *_ = result.replans
    session, = first.inputs.free_sessions
    assert (session.start.isoformat(), session.end.isoformat()) == (
        "2026-07-12T23:00:00+01:00", "2026-07-12T23:30:00+01:00",
    )
    assert first.inputs.free_electricity_trusted and not later.inputs.free_sessions
    assert first.schedule.import_overlays[:1] == ("free_electricity",)
    assert first.schedule.battery_import_prices[:1] == (0,)
    assert not base.schedule.import_overlays and not base.plan.charge_intent.daytime_windows
    window, = first.plan.charge_intent.daytime_windows
    assert (window.start, window.end, window.energy_kwh) == (free.start, free.end, 1.625)
    assert all(isinstance(s.action, Charge) for s in result.steps[:6])
    assert result.steps[5].after_kwh == pytest.approx(8.025)


def test_happy_hour_debits_metered_import(case: Scenario) -> None:
    start = case.start
    known = FreeSession(start=start, end=start + 2 * HALF_HOUR, kind="happy_hour",
                        session_id="known", remaining_kwh=5)
    unknown = FreeSession(start=known.end, end=known.end + HALF_HOUR, kind="happy_hour",
                          session_id="unknown")
    result = run(case.model_copy(update={"free_sessions": (known, unknown)}))
    first, partly_used, ended, *_ = result.replans
    base = _plan(case)
    assert first.inputs.happy_hour_trusted
    assert first.inputs.happy_hour_remaining_kwh == {"known": 5}
    assert first.schedule.import_overlays[:3] == ("happy_hour", "happy_hour", None)
    assert not base.inputs.happy_hour_remaining_kwh and not base.schedule.import_overlays
    used = sum(s.flows.import_kwh for s in result.steps[:6])
    assert used == pytest.approx(.18 + 1.625 / .88)
    assert partly_used.inputs.happy_hour_remaining_kwh == {"known": pytest.approx(5 - used)}
    assert [s.session_id for s in ended.inputs.free_sessions] == ["unknown"]
    assert not ended.inputs.happy_hour_remaining_kwh and not ended.schedule.import_overlays


def test_happy_hour_counts_only_its_own_import_and_stops_at_zero(case: Scenario) -> None:
    start = case.start
    late = FreeSession(start=start + HALF_HOUR, end=start + 3 * HALF_HOUR, kind="happy_hour",
                       session_id="late", remaining_kwh=1)
    # The car imports 3 kWh in each half-hour, before the session as well as during it.
    ev = EV(start=start, end=late.end, charge_kw=6)
    result = run(case.model_copy(update={"free_sessions": (late,), "ev": ev}))
    assert [r.inputs.happy_hour_remaining_kwh for r in result.replans[:3]] == [
        {"late": 1}, {"late": 1}, {"late": 0},
    ]


def _axle(case: Scenario) -> AxleEvent:
    return AxleEvent(start=case.start + HALF_HOUR, end=case.start + 2 * HALF_HOUR,
                     direction="export", updated_at=case.start, rate_gbp_kwh=1.5)


@pytest.fixture
def export_case(case: Scenario) -> Scenario:
    battery = case.battery.model_copy(update={"starting_soc_pct": 80})
    return case.model_copy(update={"battery": battery})


def test_axle_prices_and_exports_only_for_export_events(export_case: Scenario) -> None:
    case = export_case
    axle = _axle(case)
    base = _plan(case)
    result = run(case.model_copy(update={"axle_event": axle}))
    first, _, ended, *_ = result.replans
    assert first.schedule.export_prices[:3] == (.11, 1.5, .11)
    assert not base.schedule.export_prices and base.plan.charge_intent.export is None
    event = first.inputs.flexibility_event
    assert event is not None
    assert (event.start, event.end, event.updated_at) == (axle.start, axle.end, axle.updated_at)
    export = first.plan.charge_intent.export
    assert export is not None and export.selected_slots == (axle.start,)
    assert sum(s.flows.export_kwh for s in result.steps[6:12]) == pytest.approx(1.265)
    assert ended.inputs.flexibility_event is None
    import_event = axle.model_copy(update={"direction": "import"})
    importing = run(case.model_copy(update={"axle_event": import_event}))
    assert importing.replans[0].inputs.flexibility_event is None
    assert importing.replans[0].inputs.flexibility_event_trusted
    # The product refuses an event dated in the future instead of planning from it.
    future = axle.model_copy(update={"updated_at": case.start + timedelta(minutes=6)})
    refused = _plan(case.model_copy(update={"axle_event": future}))
    assert refused.inputs.flexibility_event is None
    assert not refused.inputs.flexibility_event_trusted
    assert not refused.plan.charge_intent.export_trusted
    assert importing.replans[0].schedule.export_prices[:3] == (.11, .11, .11)
    assert all(r.plan.charge_intent.export is None for r in importing.replans)
    assert sum(s.flows.export_kwh for s in importing.steps[6:12]) == 0


def test_ev_load_and_hold_arrive_between_replans(export_case: Scenario) -> None:
    case = export_case
    axle = _axle(case)
    ev = EV(start=axle.start + STEP, end=axle.end + STEP, charge_kw=6)
    control = case.model_copy(update={"axle_event": axle})
    result = run(control.model_copy(update={"ev": ev}))
    before, drawing = result.replans[1:3]
    assert not before.inputs.ev_charging and before.inputs.ev_hold_charging is False
    assert drawing.inputs.ev_charging and drawing.inputs.ev_hold_charging is True
    base = _plan(control, axle.start)
    assert not base.inputs.ev_charging and base.inputs.ev_hold_charging is None
    assert before.inputs.load_slots == base.inputs.load_slots
    assert isinstance(result.steps[6].action, Export)
    held = result.steps[7]
    assert held.at == ev.start and held.replan_at == before.at and held.action == Hold()
    assert held.flows.load_kwh == held.flows.import_kwh == pytest.approx(.235 / 6 + .5)
    assert held.after_kwh == held.before_kwh and held.flows.export_kwh == 0
    assert isinstance(result.steps[13].action, SelfUse)


class DynamicSocMismatch(AssertionError):
    pass


@pytest.mark.parametrize("features", [
    pytest.param("dynamic", marks=pytest.mark.xfail(
        strict=True, raises=DynamicSocMismatch,
        reason="#1119: the path debits the full 05:00 slot although the window ends at 05:15",
    )),
    "handover", "refusal", "sessions", "axle", "overlap",
])
def test_judging_tariffs_and_events(case: Scenario, export_case: Scenario, features: str) -> None:
    start = case.start
    axle = _axle(case)
    if features == "dynamic":
        case = case.model_copy(update={"tariff": _dynamic(case, -.05, .40)})
    if features in ("handover", "refusal", "overlap"):
        case = case.model_copy(update={
            "tariff": IntelligentTariff(rate_peak=.31, rate_offpeak=.08, rate_export=.11),
            "dispatches": (DispatchSlot(start=axle.start, end=axle.end),),
            "ev": EV(start=axle.start, end=axle.end, charge_kw=4),
            "dispatch_handover": features != "refusal",
        })
    if features == "sessions":
        case = case.model_copy(update={"free_sessions": (
            FreeSession(start=start, end=axle.start, kind="free_electricity", session_id="free"),
            FreeSession(start=axle.start, end=axle.end, kind="happy_hour", session_id="hour",
                        remaining_kwh=6),
        )})
    if features in ("axle", "overlap"):
        case = case.model_copy(update={"axle_event": axle, "battery": export_case.battery})
    first, later = _plan(case), _plan(case, axle.start)
    if features == "overlap":
        # The plan won't buy from a dispatch during a paid export.
        assert later.inputs.dispatch_purchase_slots and not later.plan.daytime_purchases
    if features in ("handover", "refusal"):
        assert [p.refused for p in later.plan.daytime_purchases] == [features == "refusal"]
    if features == "sessions":
        assert {p.overlay for p in first.plan.daytime_purchases} == {
            "free_electricity", "happy_hour"}
    if features in ("axle", "overlap"):
        assert first.inputs.flexibility_event is not None
    findings = judge(case)
    if features == "dynamic" and findings:
        assert all(f.rule == 9 and ": expected " in f.message and f.message.startswith("after ")
                   for f in findings)
        for finding in findings:
            expected, actual = finding.message.split(": expected ")[1].split("%, house ")
            assert float(actual.rstrip("%")) - float(expected) == pytest.approx(1.275)
        raise DynamicSocMismatch(findings[0], f"{len(findings)} findings")
    assert findings == []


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


@pytest.mark.parametrize("kind", ["soc_unreadable", "soc_offset"])
def test_soc_fault(case: Scenario, kind: str) -> None:
    start, end = case.start, case.start + HALF_HOUR
    fault = (SocOffset(start=start, end=end, offset_pct=80) if kind == "soc_offset"
             else StatusFault(start=start, end=end, kind="soc_unreadable"))
    changed = case.model_copy(update={"faults": (fault,)})
    base, bad = _plan(case).inputs.soc, _plan(changed).inputs.soc
    assert base.ok and base.value == 32
    if kind == "soc_unreadable":
        assert bad.status is SocStatus.UNAVAILABLE and bad.raw_state == "unavailable"
        assert bad.value is None and bad.soc_now == 0
    else:
        assert bad.ok and bad.value == 100 and bad.reported_at == start
    assert _plan(changed, end) == _plan(case, end)


@pytest.mark.parametrize(("offsets", "reading"), [((10, 5), 47), ((10, -60), 0)])
def test_soc_offsets_add_and_stop_at_empty(
    case: Scenario, offsets: tuple[float, ...], reading: float,
) -> None:
    faults = tuple(SocOffset(start=case.start, end=case.start + HALF_HOUR, offset_pct=o)
                   for o in offsets)
    assert _plan(case.model_copy(update={"faults": faults})).inputs.soc.value == reading


@pytest.mark.parametrize("starts_early", [True, False])
def test_stuck_soc_freezes_at_first_step(case: Scenario, starts_early: bool) -> None:
    start = case.start
    first = start if starts_early else start + STEP
    end = start + MAX_UNCHANGED + 2 * HALF_HOUR
    faults = (
        StatusFault(kind="soc_stuck", start=start - STEP if starts_early else first, end=end),
        SocOffset(start=first, end=start + 3 * HALF_HOUR, offset_pct=7),
        StatusFault(kind="soc_unreadable", start=start + HALF_HOUR, end=start + 2 * HALF_HOUR),
    )
    base, bad = run(case), run(case.model_copy(update={"faults": faults}))
    readings = {r.at: r.inputs.soc for r in bad.replans}
    assert readings[start + HALF_HOUR].status is SocStatus.UNAVAILABLE
    frozen = 39 if starts_early else 38.85  # The first step uses .18 / 6 kWh.
    for at in (start + 2 * HALF_HOUR, start + MAX_UNCHANGED):
        assert readings[at].ok and readings[at].source_age_s == 0
        assert readings[at].value == pytest.approx(frozen) and readings[at].reported_at == first
    late = readings[end - HALF_HOUR]
    assert late.status is SocStatus.UNCHANGED_TOO_LONG and late.soc_now == 0
    assert late.value == pytest.approx(frozen) and late.age_s == (end - HALF_HOUR - first).seconds
    assert base.replans[2].inputs.soc.value == pytest.approx(29.925)
    assert all(r.inputs.soc.ok for r in base.replans)
    assert readings[end].ok and readings[end].reported_at == end
    assert readings[end].value == next(s.soc_after_pct for s in bad.steps if s.at == end - STEP)


@pytest.mark.parametrize("kind", ["solar_forecast_missing", "solar_forecast_wrong",
                                  "load_forecast_wrong"])
def test_forecast_fault(case: Scenario, kind: str) -> None:
    count = len(case.load.truth)
    case = case.model_copy(update={"load": Series(truth=(1,) * count),
                                   "solar": Series(truth=(.25,) * count),
                                   "export_p90_kw": (.75,) * count})
    start, end = case.start, case.start + HALF_HOUR
    solar_error = ForecastError(kind="solar_forecast_wrong", start=start, end=end, multiplier=2)
    faults: tuple[Fault, ...]
    if kind == "solar_forecast_missing":
        faults = (solar_error, StatusFault(kind="solar_forecast_missing", start=start, end=end))
    elif kind == "solar_forecast_wrong":
        faults = (solar_error, ForecastError(kind="solar_forecast_wrong", start=start,
                                             end=end, multiplier=1.5))
    else:
        faults = (ForecastError(kind="load_forecast_wrong", start=start, end=end, multiplier=.5),)
    changed = case.model_copy(update={"faults": faults})
    base, bad = _plan(case).inputs, _plan(changed).inputs
    assert base.load_slots and base.solar_slots
    assert (base.predicted_home_load_kwh, base.solar_tomorrow_kwh) == (48, 12)
    load, sun = {"solar_forecast_missing": (1, 0), "solar_forecast_wrong": (1, .75),
                 "load_forecast_wrong": (.5, .25)}[kind]
    assert bad.load_slots == (load,) * len(base.load_slots)
    assert bad.solar_slots == (sun,) * len(base.solar_slots)
    assert (bad.predicted_home_load_kwh, bad.solar_tomorrow_kwh) == (48 * load, 48 * sun)
    assert bad.solar_slots_known == (kind != "solar_forecast_missing",) * len(base.solar_slots)
    assert bad.export_p90_kw == (None if kind == "solar_forecast_missing" else base.export_p90_kw)
    assert _plan(changed, end) == _plan(case, end)


@pytest.mark.parametrize("drawing", [False, True], ids=["hold", "dated-window"])
def test_unreadable_dispatch_keeps_resident_intent(case: Scenario, drawing: bool) -> None:
    start, end = case.start, case.start + 2 * HALF_HOUR
    dispatch = DispatchSlot(start=start, end=end, charge_in_kwh=2)
    ev = EV(start=start, end=end, charge_kw=4) if drawing else None
    offered = case.model_copy(update={"dispatches": (dispatch,), "ev": ev,
                                      "dispatch_handover": True, "replan_offset_min": 5})
    fault = StatusFault(kind="dispatch_unreadable", start=start + STEP, end=start + HALF_HOUR)
    base, bad = run(offered), run(offered.model_copy(update={"faults": (fault,)}))
    before, unreadable, recovered, *_ = bad.replans
    assert before == base.replans[0]
    assert not unreadable.inputs.dispatches_trusted
    assert unreadable.inputs.dispatches == unreadable.inputs.unrated_dispatches == ()
    assert unreadable.inputs.dispatch_purchase_slots == ()
    assert base.replans[1].inputs.dispatches and base.replans[1].inputs.dispatches_trusted
    assert not unreadable.plan.charge_intent.hold_trusted
    assert not unreadable.plan.charge_intent.holds
    if drawing:
        assert base.replans[1].inputs.dispatch_purchase_slots
        assert not unreadable.plan.charge_intent.daytime_trusted
        assert not unreadable.plan.charge_intent.daytime_windows
        assert all(s.action == Charge(3.25, 40.125) for s in bad.steps[1:6])
    else:
        assert all(s.action == Hold() for s in bad.steps[1:6])
    assert bad.steps[5].after_kwh == pytest.approx(base.steps[5].after_kwh)
    assert recovered.inputs.dispatches_trusted
    healthy = base.replans[2].inputs
    assert recovered.inputs.dispatches == healthy.dispatches
    assert recovered.inputs.dispatch_purchase_slots == healthy.dispatch_purchase_slots


def test_hold_survives_repeated_unreadable_reads(case: Scenario) -> None:
    end = case.start + 3 * HALF_HOUR
    dispatch = DispatchSlot(start=case.start, end=end)
    fault = StatusFault(kind="dispatch_unreadable", start=case.start + STEP, end=end)
    result = run(case.model_copy(update={"dispatches": (dispatch,), "faults": (fault,)}))
    assert all(s.action == Hold() for s in result.steps[:18])
    assert result.steps[18].action == SelfUse()


def test_only_an_unreadable_source_keeps_the_old_intent(case: Scenario) -> None:
    base = _plan(case).plan
    start, end = case.start, case.start + HALF_HOUR
    export = ExportIntent(("export", start, end), start, end, 1, 3.68, (start,), (1,))
    past, current, ahead, new = (DatedChargeWindow(at, at + HALF_HOUR, 50, 1)
                                 for at in (start - HALF_HOUR, start, end, end + HALF_HOUR))
    old = replace(base, charge_intent=replace(
        base.charge_intent, holds=((start, end),), export=export,
        daytime_windows=(past, current, ahead),
    ))

    def in_force(old: ChargePlan | None, handover: bool = False, **changes: Any) -> ChargeIntent:
        plan = replace(base, charge_intent=replace(base.charge_intent, **changes))
        return _plan_in_force(old, plan, start, handover=handover).charge_intent

    # A trusted empty reading clears; an untrusted one doesn't.
    assert in_force(old) == base.charge_intent
    lost: dict[str, Any] = {"hold_trusted": False, "export_trusted": False,
                            "daytime_trusted": False}
    kept = in_force(old, **lost)
    assert (kept.holds, kept.export) == (((start, end),), export)
    # Only a window already under way is kept, and a readable source still replaces it.
    assert kept.daytime_windows == (current,)
    assert in_force(old, **lost, daytime_windows=(new,)).daytime_windows == (new,)
    # A lost SoC as well keeps the hold, but no export or dated window.
    unread = replace(base, soc=replace(base.soc, status=SocStatus.UNAVAILABLE),
                     charge_intent=replace(base.charge_intent, **lost))
    dark = _plan_in_force(old, unread, start, handover=False).charge_intent
    assert (dark.holds, dark.export, dark.daytime_windows) == (((start, end),), None, ())
    # Without trusted holds no export starts, and no window opens through the hold.
    blind: dict[str, Any] = {"hold_trusted": False, "daytime_trusted": False}
    other = replace(export, planned_export_kw=2)
    assert in_force(None, **blind, export=other).export is None
    assert in_force(old, **blind, export=other).export == export
    assert in_force(old, **blind).export is None
    idle = replace(old, charge_intent=replace(old.charge_intent, daytime_windows=()))
    assert not in_force(idle, **blind, daytime_windows=(current,)).daytime_windows
    assert in_force(idle, True, **blind, daytime_windows=(current,)).daytime_windows == (current,)


@pytest.mark.parametrize("offer", ["export", "session"])
def test_a_lost_dispatch_read_opens_nothing_through_the_hold(
    export_case: Scenario, offer: str,
) -> None:
    case = export_case
    start, end = case.start + HALF_HOUR, case.start + 2 * HALF_HOUR
    case = case.model_copy(update={
        "dispatches": (DispatchSlot(start=start, end=end),), "replan_offset_min": 5,
        "faults": (StatusFault(kind="dispatch_unreadable", start=case.start + STEP, end=end),),
        "axle_event": _axle(case) if offer == "export" else None,
        "free_sessions": (FreeSession(start=start, end=end, kind="happy_hour", session_id="hour",
                                      remaining_kwh=6),) if offer == "session" else (),
    })
    result = run(case)
    blind = result.replans[1].plan.charge_intent
    assert blind.export if offer == "export" else blind.daytime_windows
    assert all(s.action == Hold() for s in result.steps[6:12])


def test_programmed_charge_survives_a_lost_soc(case: Scenario) -> None:
    fault = StatusFault(kind="soc_unreadable", start=case.start + 7 * HALF_HOUR,
                        end=case.start + 11 * HALF_HOUR)
    base, bad = run(case), run(case.model_copy(update={"faults": (fault,)}))
    lost = [s for s in bad.steps if fault.start <= s.at < fault.end]
    assert not next(r for r in bad.replans if r.at == fault.start).plan.soc.ok
    before = next(r for r in bad.replans if r.at == fault.start - HALF_HOUR).plan.charge_intent
    assert {s.action for s in lost} == {Charge(3.25, before.target_soc_pct)}
    assert bad.steps[-1].at == base.steps[-1].at
    # With no earlier plan there is nothing programmed to continue.
    blind = fault.model_copy(update={"start": case.start, "end": case.start + 6 * HALF_HOUR})
    first = run(case.model_copy(update={"faults": (blind,)}))
    assert not any(isinstance(s.action, Charge) for s in first.steps[:36])


def test_unreadable_event_keeps_resident_export(export_case: Scenario) -> None:
    case = export_case
    axle = _axle(case).model_copy(update={"end": case.start + 3 * HALF_HOUR})
    offered = case.model_copy(update={"axle_event": axle})
    fault = StatusFault(kind="event_unreadable", start=axle.start, end=axle.start + HALF_HOUR)
    base, bad = run(offered), run(offered.model_copy(update={"faults": (fault,)}))
    # With no event source configured there is nothing to lose.
    unset = case.model_copy(update={"faults": (fault,)})
    assert _plan(unset, axle.start) == _plan(case, axle.start)
    assert not bad.replans[1].inputs.flexibility_event_trusted
    assert bad.replans[1].inputs.flexibility_event is None
    assert base.replans[1].inputs.flexibility_event_trusted
    assert base.replans[1].schedule.export_prices[0] == 1.5
    assert bad.replans[1].schedule.export_prices[0] == .11
    assert bad.replans[1].plan.charge_intent.export is None
    assert not bad.replans[1].plan.charge_intent.export_trusted
    assert bad.steps[6:12] == base.steps[6:12]
    assert sum(s.flows.export_kwh for s in bad.steps[6:12]) == pytest.approx(1.265)
    assert bad.replans[2] == base.replans[2] and bad.replans[2].inputs.flexibility_event is not None


def test_missed_replan_keeps_first_plan(case: Scenario) -> None:
    end = case.start + 2 * HALF_HOUR
    fault = StatusFault(kind="replan_missed", start=case.start, end=end)
    base, bad = run(case), run(case.model_copy(update={"faults": (fault,)}))
    assert bad.replans == (base.replans[0], *base.replans[2:])
    assert {s.replan_at for s in bad.steps[:12]} == {case.start}
    assert bad.steps[6].action == SelfUse() and bad.steps[12].replan_at == end


def test_reduced_capacity_loses_energy_between_steps(case: Scenario) -> None:
    zero = Series(truth=(0,) * len(case.load.truth))
    case = case.model_copy(update={"load": zero, "solar": zero})
    start = case.start
    faults = (
        ReducedCapacity(start=start + HALF_HOUR, end=start + 2 * HALF_HOUR, true_capacity_kwh=10),
        ReducedCapacity(start=start + 7 * STEP, end=start + 11 * STEP, true_capacity_kwh=5),
    )
    base, bad = run(case), run(case.model_copy(update={"faults": faults}))
    assert bad.config.capacity_kwh == base.config.capacity_kwh == 20
    for i, kwh, pct in [(5, 6.4, 32), (6, 3.2, 32), (7, 1.6, 32), (11, 1.6, 16), (12, 1.6, 8)]:
        step = bad.steps[i]
        assert base.steps[i].after_kwh == pytest.approx(6.4)
        assert step.before_kwh == step.after_kwh == pytest.approx(kwh)
        assert step.soc_after_pct == pytest.approx(pct) and step.flows.stored_change_kwh == 0
    assert bad.replans[2].inputs.soc_now == pytest.approx(8)


@pytest.mark.parametrize("seed", [0, 3, 5])
def test_hard_scenario_runs(seed: int) -> None:
    case = generate(seed, hard=True)
    result = run(case)
    assert len(result.steps) == STEPS_PER_SLOT * len(half_hour_starts(
        case.start, case.days, case.time_zone,
    ))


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
