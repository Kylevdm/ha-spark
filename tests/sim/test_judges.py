from dataclasses import replace
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from ha_spark.energy import horizon, planner
from ha_spark.energy.models import (
    ChargePlan,
    DatedChargeWindow,
    DaytimePurchase,
    DispatchSlot,
    ExportIntent,
    FlexibilityEvent,
    FreeSession,
    PlannerConfig,
    PlannerInputs,
)
from ha_spark.energy.soc_integrity import SocStatus
from ha_spark.energy.tariff import TariffSchedule
from tests.sim import pilot
from tests.sim.house import Action, HouseInvariantError
from tests.sim.judges import judge, judge_replan, judge_soc, soc_points
from tests.sim.scenario import HALF_HOUR, Scenario, generate
from tests.sim.test_pilot import _case_json


@pytest.fixture(scope="module")
def uneven_run() -> pilot.Run:
    case = Scenario.model_validate_json(_case_json())
    loads = list(case.load.truth)
    loads[0], loads[14], loads[15] = 1.2, 1.2, 0.2
    case = case.model_copy(update={
        "load": case.load.model_copy(update={"truth": tuple(loads)}),
        "replan_offset_min": 20,
    })
    assert judge(case) == []
    result = pilot.run(case)
    assert {p.edge for p in soc_points(result)} == {"start", "after"}
    return result


@pytest.fixture(scope="module")
def uneven_case(uneven_run: pilot.Run) -> Scenario:
    return uneven_run.scenario


@pytest.fixture(scope="module")
def baseline(uneven_run: pilot.Run) -> tuple[pilot.Replan, PlannerConfig]:
    replan = uneven_run.replans[0]
    assert judge_replan(replan, uneven_run.config) == []
    return replan, uneven_run.config


@pytest.mark.parametrize(("bug", "rule"), [
    ("swapped-weights", 9), ("elapsed-slot", 9), ("refused-bought", 6), ("clock-hour", 8),
    ("no-dno-limit", 5), ("cap-for-floor", 9), ("no-pre-window-drain", 9), ("trust-soc", 4),
    ("raise", 1), ("nan", 1), ("nondeterministic", 2), ("over-power", 7), ("over-cap", 3),
])
def test_planted_bug(
    monkeypatch: pytest.MonkeyPatch, bug: str, rule: int, uneven_case: Scenario,
) -> None:
    case = (Scenario.model_validate_json(_case_json("2026-03-28T23:00:00Z", "23:30"))
            if bug == "clock-hour" else uneven_case)
    config = pilot.planner_config(case)
    base = pilot.plan_at(case, config, case.start, 80 if bug == "no-dno-limit" else 32)
    inputs = base.inputs
    if bug == "no-dno-limit":
        config = replace(config, dno_export_limit_kw=1.0)
        start = case.start + HALF_HOUR
        event = FlexibilityEvent(start, start + HALF_HOUR, "export", case.start, 1)
        inputs = replace(inputs, flexibility_event=event)
    elif bug == "refused-bought":
        dispatch = DispatchSlot(case.start, case.start + HALF_HOUR)
        inputs = replace(inputs, dispatches=(dispatch,), dispatch_purchase_slots=(dispatch,))
    elif bug == "trust-soc":
        inputs = replace(inputs, soc=replace(inputs.soc, status=SocStatus.UNAVAILABLE))
    baseline = pilot.plan_once(inputs, config, base.zone)
    if bug == "no-dno-limit":
        assert baseline.plan.charge_intent.export is None
        assert any("DNO" in skip.reason for skip in baseline.plan.export_skips)
    if bug == "refused-bought":
        purchase, = baseline.plan.daytime_purchases
        assert purchase.refused and purchase.energy_kwh > 0
    assert judge_replan(baseline, config) == []

    original = planner.compute_plan
    calls = 0

    def mutated(inputs: PlannerInputs, cfg: PlannerConfig, schedule: TariffSchedule) -> ChargePlan:
        nonlocal calls
        calls += 1
        if bug == "raise":
            raise ValueError("planted planner error")
        if bug == "no-dno-limit":
            # Size and admit export as if the connection had no export constraint.
            cfg = replace(cfg, dno_export_limit_kw=100.0)
        if bug == "trust-soc":
            # Treat a rejected reading as if the sensor had passed its checks.
            inputs = replace(inputs, soc=replace(inputs.soc, status=SocStatus.OK))
        plan = original(inputs, cfg, schedule)
        intent = plan.charge_intent
        if bug == "refused-bought" and plan.daytime_purchases:
            # Keep the refusal in the diagnostics, but use the purchase in the sums.
            bought = original(replace(inputs, dispatch_handover=True), cfg, schedule)
            assert bought.charge_intent.daytime_windows
            return replace(bought, daytime_purchases=plan.daytime_purchases)
        if bug == "no-pre-window-drain":
            # Project the measured SoC forward without debiting intervening demand.
            return replace(plan, charge_intent=replace(
                intent, expected_window_start_soc=inputs.soc_now,
            ))
        if bug == "over-cap":
            return replace(plan, target_soc=cfg.target_cap + 1)
        if bug == "nan":
            return replace(plan, charge_intent=replace(intent, target_soc_pct=float("nan")))
        if bug == "nondeterministic":
            return replace(plan, planned_cost=float(calls % 2))
        if bug == "over-power":
            return replace(plan, required_kwh=100.0)
        return plan

    if bug == "clock-hour":
        original_at = horizon._at

        def extra_hour(day: date, clock_time: time, zone: ZoneInfo) -> datetime:
            # Keep using GMT for the window end after the spring jump.
            at = original_at(day, clock_time, zone)
            if (day, clock_time) == (date(2026, 3, 29), time(5, 15)):
                at += timedelta(hours=1)
            return at

        monkeypatch.setattr(horizon, "_at", extra_hour)
    elif bug == "elapsed-slot":
        # Count a partly spent slot at its full energy.
        monkeypatch.setattr(planner, "_slot0_remaining", lambda geometry: 1.0)
    elif bug in ("swapped-weights", "cap-for-floor"):
        original_path = planner._soc_path

        def wrong_path(
            geo: horizon.HorizonGeometry, net: list[float], schedule: TariffSchedule,
            export: ExportIntent | None, target: float, cfg: PlannerConfig,
            purchases: tuple[DaytimePurchase, ...] = (),
        ) -> tuple[tuple[datetime, float], ...]:
            if bug == "swapped-weights":
                # Apply each edge slot's tariff weight to its neighbour's load.
                i = geo.window_slot_range[1] - 1
                weights = list(schedule.cheap_fracs)
                weights[i], weights[i + 1] = weights[i + 1], weights[i]
                schedule = replace(schedule, cheap_fracs=tuple(weights))
            else:
                # Stop the discharge ledger at the target cap, not the reserve floor.
                cfg = replace(cfg, min_soc=cfg.target_cap)
            return original_path(geo, net, schedule, export, target, cfg, purchases)

        monkeypatch.setattr(planner, "_soc_path", wrong_path)
    else:
        monkeypatch.setattr(planner, "compute_plan", mutated)

    if rule == 9:
        findings = judge_soc(pilot.run(case))
    elif rule == 1:
        findings = judge(case)
    else:
        findings = judge_replan(pilot.plan_once(inputs, config, base.zone), config)
    assert rule in {f.rule for f in findings}, findings


@pytest.mark.parametrize("seed", range(8))
def test_generated_rules(seed: int) -> None:
    assert judge(generate(seed, perfect_forecast=seed % 2 == 0)) == []


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="#1112: planner clips SoC to 87.30%; house still holds 89.19%")
def test_perfect_forecast_preserves_soc_already_above_target_cap() -> None:
    assert judge(generate(46, perfect_forecast=True)) == []


def test_malformed_fields_are_findings(uneven_case: Scenario) -> None:
    config = pilot.planner_config(uneven_case)
    replan = pilot.plan_at(uneven_case, config, uneven_case.start, 32)
    bad = replace(replan.plan, required_kwh=None, slot_prices=(0.08,))  # type: ignore[arg-type]
    findings = judge_replan(replace(replan, plan=bad), config)
    assert {1, 7, 8} <= {f.rule for f in findings}


@pytest.mark.parametrize(("fault", "rule", "message"), [
    ("below-floor", 3, "outside"),
    ("dated-target", 3, "outside"),
    ("untrusted-window", 4, "1 dated windows, 0 admissions"),
    ("untrusted-purchase", 4, "0 dated windows, 1 admissions"),
    ("outside-event", 5, "outside export event"),
    ("import-event", 5, "outside export event"),
    ("at-event-end", 5, "outside export event"),
    ("required_kwh", 6, "required_kwh with refusals"),
    ("target_soc", 6, "target_soc with refusals"),
    ("planned_cost", 6, "planned_cost with refusals"),
    ("soc_path", 6, "soc_path with refusals"),
    ("refused-window", 6, "dated windows despite refusals"),
    ("unmatched-window", 6, "has no admitted purchase"),
    ("unoffered-window", 6, "has no admitted purchase"),
    ("bank-limits", 7, "effective banks"),
    ("supply-capacity", 7, "window capacity"),
    ("battery-capacity", 7, "window capacity"),
    ("purchase-energy", 7, "purchase slot 0:"),
    ("purchase-range", 7, "purchase range"),
    ("purchase-ledger", 7, "purchase range"),
    ("slot-spacing", 8, "expected continuous half-hours"),
    ("first-slot", 8, "expected continuous half-hours"),
    ("horizon-start", 8, "expected continuous half-hours"),
    ("last-slot", 8, "expected continuous half-hours"),
    ("intent-clock", 8, "intent clock"),
])
def test_tampered_replan(
    baseline: tuple[pilot.Replan, PlannerConfig], fault: str, rule: int, message: str,
) -> None:
    ordinary, config = baseline
    replan = ordinary
    inputs = ordinary.inputs
    now = ordinary.at
    start = now + HALF_HOUR
    event = FlexibilityEvent(start, start + HALF_HOUR, "export", now, 1)
    dispatch = DispatchSlot(now, start)
    with_dispatch = replace(inputs, dispatches=(dispatch,), dispatch_purchase_slots=(dispatch,))
    if rule == 5:
        inputs = replace(inputs, flexibility_event=event, soc=replace(inputs.soc, value=80))
    elif rule == 6 and fault not in ("unmatched-window", "unoffered-window"):
        inputs = with_dispatch
    elif fault in ("dated-target", "unmatched-window", "purchase-energy", "purchase-range",
                   "purchase-ledger"):
        inputs = replace(with_dispatch, dispatch_handover=True)
    elif rule == 4:
        inputs = replace(inputs, soc=replace(inputs.soc, status=SocStatus.UNAVAILABLE))
    elif fault == "supply-capacity":
        config = replace(config, supply_max_current_a=10)
    if inputs != ordinary.inputs or fault == "supply-capacity":
        replan = pilot.plan_once(inputs, config, ordinary.zone)
        assert judge_replan(replan, config) == []

    plan, inputs = replan.plan, replan.inputs
    intent, geo = plan.charge_intent, inputs.geometry
    assert geo is not None
    if rule == 6 and fault not in ("unmatched-window", "unoffered-window"):
        purchase, = plan.daytime_purchases
        assert purchase.refused
    if fault == "below-floor":
        plan = replace(plan, target_soc=config.min_soc - 1)
    elif fault in ("dated-target", "unmatched-window"):
        window, = intent.daytime_windows
        # Change only the target or only the match to the purchase ledger.
        window = (replace(window, target_soc_pct=config.target_cap + 1)
                  if fault == "dated-target" else replace(window, end=window.end + HALF_HOUR))
        plan = replace(plan, charge_intent=replace(intent, daytime_windows=(window,)))
    elif fault in ("untrusted-window", "refused-window", "unoffered-window"):
        window = DatedChargeWindow(now, start, config.min_soc)
        plan = replace(plan, charge_intent=replace(intent, daytime_windows=(window,)))
    elif fault == "untrusted-purchase":
        admitted = pilot.plan_once(replace(with_dispatch, dispatch_handover=True), config,
                                   replan.zone)
        purchase, = admitted.plan.daytime_purchases
        assert not purchase.refused
        plan = replace(plan, daytime_purchases=(purchase,))
    elif rule == 5:
        export = intent.export
        assert export is not None
        if fault == "import-event":
            inputs = replace(inputs, flexibility_event=replace(event, direction="import"))
        else:
            slot = now if fault == "outside-event" else event.end
            plan = replace(plan, charge_intent=replace(
                intent, export=replace(export, selected_slots=(slot,)),
            ))
    elif rule == 6:
        assert plan.planned_cost is not None
        plan = {
            "required_kwh": replace(plan, required_kwh=0.0),
            "target_soc": replace(plan, target_soc=config.min_soc),
            "planned_cost": replace(plan, planned_cost=plan.planned_cost + 1),
            "soc_path": replace(plan, soc_path=()),
        }[fault]
    elif fault == "bank-limits":
        limits = plan.effective_limits
        assert limits is not None
        bank, = limits.banks
        bank_kw = config.max_current_a * config.voltage_v / 1000
        bank = bank.model_copy(update={"charge_kw": bank_kw + 1})
        plan = replace(plan, effective_limits=limits.model_copy(update={"banks": (bank,)}))
    elif fault in ("supply-capacity", "battery-capacity"):
        # 8 kWh fits the bank but not the restricted supply; 25 kWh is the reverse.
        plan = replace(plan, required_kwh=8.0 if fault == "supply-capacity" else 25.0)
    elif fault.startswith("purchase-"):
        purchase, = plan.daytime_purchases
        purchase = {
            "purchase-energy": replace(purchase, slot_energy_kwh=(3.0,)),
            "purchase-range": replace(purchase, slot_range=(-1, 0)),
            "purchase-ledger": replace(purchase, slot_energy_kwh=()),
        }[fault]
        plan = replace(plan, daytime_purchases=(purchase,))
    elif fault == "slot-spacing":
        slots = geo.slot_starts
        geo = replace(geo, slot_starts=(slots[0], slots[1] + pilot.STEP, *slots[2:]))
    elif fault == "first-slot":
        # Shift every slot so spacing stays valid and the last still covers the end.
        geo = replace(geo, slot_starts=tuple(s + pilot.STEP for s in geo.slot_starts))
    elif fault == "horizon-start":
        geo = replace(geo, horizon_start=geo.horizon_start + pilot.STEP)
    elif fault == "last-slot":
        geo = replace(geo, horizon_end=geo.horizon_end + HALF_HOUR)
    elif fault == "intent-clock":
        plan = replace(plan, charge_intent=replace(intent, window_end=time(5, 16)))

    tampered = replace(replan, plan=plan, inputs=replace(inputs, geometry=geo))
    findings = judge_replan(tampered, config)
    # A window from an untrusted SoC was never offered either.
    also = {6} if fault == "untrusted-window" else set()
    assert {f.rule for f in findings} == {2, rule} | also, findings
    assert any(f.rule == rule and message in f.message for f in findings), findings


@pytest.mark.parametrize("exception", ["balancing", "happy-hour"])
def test_above_cap_exception(baseline: tuple[pilot.Replan, PlannerConfig], exception: str) -> None:
    replan, config = baseline
    inputs = replan.inputs
    if exception == "balancing":
        geo = inputs.geometry
        assert geo is not None
        inputs = replace(inputs, soc=replace(inputs.soc, value=50),
                         balancing_reference_at=geo.window_start - timedelta(days=7))
    else:
        booking = FreeSession("happy_hour", "booked", replan.at, replan.at + 2 * HALF_HOUR)
        inputs = replace(inputs, soc=replace(inputs.soc, value=85), free_sessions=(booking,),
                         happy_hour_remaining_kwh={booking.session_id: 16.0})
    real = pilot.plan_once(inputs, config, replan.zone)
    intent = real.plan.charge_intent
    if exception == "balancing":
        assert real.plan.balancing_due
        target = intent.target_soc_pct
    else:
        purchase, = real.plan.daytime_purchases
        assert purchase.overlay == "happy_hour" and not purchase.refused
        window, = intent.daytime_windows
        target = window.target_soc_pct
    assert config.target_cap < target == 100
    assert judge_replan(real, config) == []


@pytest.mark.parametrize("condition", ["solar-surplus", "haircut", "discharge-limit"])
def test_soc_comparison_stops_at_ineligible_slot(uneven_run: pilot.Run, condition: str) -> None:
    case, config = uneven_run.scenario, uneven_run.config
    i = 16
    stop = case.start + i * HALF_HOUR
    if condition == "discharge-limit":
        load = case.load.truth
        load = (*load[:i], case.battery.discharge_limit_kw / 2 + 0.1, *load[i + 1:])
        case = case.model_copy(update={"load": case.load.model_copy(update={"truth": load})})
    else:
        solar = case.solar.truth
        sun = case.load.truth[i] * (2 if condition == "solar-surplus" else 0.5)
        solar = (*solar[:i], sun, *solar[i + 1:])
        case = case.model_copy(update={"solar": case.solar.model_copy(update={"truth": solar})})
        if condition == "haircut":
            config = replace(config, solar_haircut_k=0.5)

    # Keep the sampled run fixed; only change which points are comparable.
    control = [p for p in soc_points(uneven_run) if p.replan_at < stop]
    assert any(p.at == stop for p in control)
    assert any(p.at > stop for p in control)
    changed = replace(uneven_run, scenario=case, config=config)
    assert [p for p in soc_points(changed) if p.replan_at < stop] == [
        p for p in control if p.at <= stop
    ]


def test_invalid_plan_never_reaches_house(
    monkeypatch: pytest.MonkeyPatch, uneven_case: Scenario,
) -> None:
    original = planner.compute_plan
    actions: list[datetime] = []

    def invalid(inputs: PlannerInputs, cfg: PlannerConfig, schedule: TariffSchedule) -> ChargePlan:
        return replace(original(inputs, cfg, schedule), target_soc=cfg.target_cap + 1)

    def record(plan: ChargePlan, at: datetime, geometry: horizon.HorizonGeometry) -> Action:
        actions.append(at)
        return original_action(plan, at, geometry)

    original_action = pilot.action_at
    monkeypatch.setattr(planner, "compute_plan", invalid)
    monkeypatch.setattr(pilot, "action_at", record)
    findings = judge(uneven_case)
    assert not actions
    assert {f.rule for f in findings} == {3}


def test_house_error_is_not_a_planner_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise HouseInvariantError("planted house error")

    monkeypatch.setattr(pilot, "step", fail)
    with pytest.raises(HouseInvariantError, match="planted house error"):
        judge(Scenario.model_validate_json(_case_json()))
