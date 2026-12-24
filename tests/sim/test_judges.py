from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal, cast
from zoneinfo import ZoneInfo

import pytest

from ha_spark.config import Settings
from ha_spark.energy import horizon, planner, sources, tariff
from ha_spark.energy.models import (
    ChargeIntent,
    ChargePlan,
    DatedChargeWindow,
    DaytimePurchase,
    DispatchSlot,
    ExportIntent,
    ExportSkip,
    FlexibilityEvent,
    FreeSession,
    PlannerConfig,
    PlannerInputs,
    PricePoint,
)
from ha_spark.energy.plan_view import SocPoint as DisplaySocPoint
from ha_spark.energy.soc_integrity import SocStatus
from ha_spark.energy.tariff import TariffSchedule
from tests.sim import judges, pilot, scenario
from tests.sim.house import Action, Charge, Export, Hold, HouseInvariantError
from tests.sim.judges import (
    Finding,
    SocPoint,
    _export_funding,
    judge,
    judge_replan,
    judge_soc,
    soc_points,
)
from tests.sim.scenario import EV, HALF_HOUR, FaultStatus, Scenario, StatusFault, generate
from tests.sim.test_pilot import _axle, _case_json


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
    assert {p.edge for p in soc_points(result)} == {"start", "after", "target", "required"}
    return result


@pytest.fixture(scope="module")
def uneven_case(uneven_run: pilot.Run) -> Scenario:
    return uneven_run.scenario


@pytest.fixture(scope="module")
def baseline(uneven_run: pilot.Run) -> tuple[pilot.Replan, PlannerConfig]:
    replan = uneven_run.replans[0]
    assert judge_replan(replan, uneven_run.config) == []
    return replan, uneven_run.config


_DISPLAY_SERIES = planner._soc_series


@pytest.fixture(scope="module", autouse=True)
def skip_display() -> Iterator[None]:
    def empty(*args: object, **kwargs: object) -> tuple[DisplaySocPoint, ...]:
        return ()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(planner, "_soc_series", empty)
        yield


@pytest.mark.parametrize(("bug", "rule", "message"), [
    ("swapped-weights", 9, "after"), ("elapsed-slot", 9, "start"),
    ("refused-bought", 6, "required_kwh with refusals"), ("clock-hour", 8, "window end"),
    ("no-dno-limit", 5, "DNO limit"), ("no-over-limit-refusal", 5, "discharge command"),
    ("cap-for-floor", 9, "after"), ("early-target-high", 9, "target"),
    ("no-room-limit", 9, "required"),
    ("no-pre-window-drain", 9, "start"), ("trust-soc", 4, "plan/intent ok=True/True"),
    ("raise", 1, "planted planner error"), ("nan", 1, "charge_intent.target_soc_pct"),
    ("nondeterministic", 2, "planned_cost"), ("over-power", 7, "15.437500 kWh window capacity"),
    ("over-cap", 3, "target_soc"),
])
def test_planted_bug(
    monkeypatch: pytest.MonkeyPatch, bug: str, rule: int, message: str, uneven_case: Scenario,
) -> None:
    case = (Scenario.model_validate_json(_case_json("2026-03-28T23:00:00Z", "23:30"))
            if bug == "clock-hour" else uneven_case)
    if bug == "no-room-limit":
        case = case.model_copy(update={"planner": case.planner.model_copy(update={
            "strategy": "fill", "target_cap": 45.0,
        })})
    export_bug = bug in ("no-dno-limit", "no-over-limit-refusal")
    config = pilot.planner_config(case)
    base = pilot.plan_at(case, config, case.start, 80 if export_bug else 32)
    inputs = base.inputs
    if export_bug:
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
    if export_bug:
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
            return replace(bought, daytime_purchases=plan.daytime_purchases,
                           charge_intent=replace(bought.charge_intent, daytime_windows=()))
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
            # A 4.75-hour window at 3.25 kW stores 15.4375 kWh.
            return replace(plan, required_kwh=15.44)
        if inputs.now == case.start:
            if bug == "early-target-high":
                return replace(plan, target_soc=plan.target_soc + 3, charge_intent=replace(
                    intent, target_soc_pct=intent.target_soc_pct + 3,
                ))
            if bug == "no-room-limit":
                # Fill requests the full window capacity even if the battery has less room.
                return replace(plan, required_kwh=15.4375)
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
    elif bug == "no-over-limit-refusal":
        select = planner._select_export_suffix

        def admit_clipped(
            slots: list[planner._EventSlot], available: float, schedule: TariffSchedule,
            limits: planner._PlanningLimits, reserve: planner._Reserve | None = None,
        ) -> tuple[list[tuple[planner._EventSlot, float]], tuple[ExportSkip, ...], float]:
            # Feed clipped power to admission as well as to the energy ledger.
            min_load = limits.bank.discharge_kw - limits.connection.site_export_kw
            clipped = [s._replace(load_kw=max(s.load_kw, min_load + s.solar_kw)) for s in slots]
            chosen, skips, spent = select(clipped, available, schedule, limits, reserve)
            originals = {s.start: s for s in slots}
            return [(originals[s.start], kw) for s, kw in chosen], skips, spent

        monkeypatch.setattr(planner, "_select_export_suffix", admit_clipped)
    else:
        monkeypatch.setattr(planner, "compute_plan", mutated)

    if rule in (1, 9):
        findings = judge(case)
    else:
        changed = pilot.plan_once(inputs, config, base.zone)
        if bug == "no-over-limit-refusal":
            export = changed.plan.charge_intent.export
            assert export is not None
            assert export.planned_export_kw == config.dno_export_limit_kw
            assert export.slot_export_kw == (config.dno_export_limit_kw,)
        findings = judge_replan(changed, config)
    assert any(f.rule == rule and message in f.message for f in findings), findings
    if bug == "refused-bought":
        assert {f.rule for f in findings} == {6}
        assert all("with refusals" in f.message for f in findings), findings


@pytest.mark.parametrize("seed", range(8))
def test_generated_rules(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    if seed < 2:  # Keep two seeds checking the display series.
        monkeypatch.setattr(planner, "_soc_series", _DISPLAY_SERIES)
    assert judge(generate(seed, perfect_forecast=seed % 2 == 0)) == []


class SocMismatch(AssertionError):
    pass


@pytest.mark.parametrize(("seed", "feature"), [
    (5, None), (13, Hold), (27, Charge), (44, Export),
    pytest.param(24, None, marks=pytest.mark.xfail(
        strict=True, raises=SocMismatch, reason="#1113: battery below min_soc",
    )),
])
def test_hard_soc_coverage(
    seed: int, feature: type[Action] | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = generate(seed, hard=True, perfect_forecast=True)
    battery = case.battery.model_copy(update={
        "true_capacity_kwh": case.battery.configured_capacity_kwh,
    })
    case = case.model_copy(update={"battery": battery})
    runs: list[pilot.Run] = []

    def record(result: pilot.Run) -> list[Finding]:
        runs.append(result)
        return judge_soc(result)

    monkeypatch.setattr(judges, "judge_soc", record)
    findings = judge(case)
    result, = runs
    points = list(soc_points(result))
    assert points
    if feature is not None:
        latest = {p.replan_at: p.at for p in points}
        ends: list[tuple[datetime, datetime]] = []
        for replan in result.replans:
            intent = replan.plan.charge_intent
            if feature is Hold:
                ends.extend((replan.at, e.astimezone(UTC)) for _, e in intent.holds)
            elif feature is Charge:
                ends.extend((replan.at, w.end) for w in intent.daytime_windows)
            elif intent.export:
                ends.extend((replan.at, s + HALF_HOUR) for s in intent.export.selected_slots)
        actions = {step.at + pilot.STEP: type(step.action) for step in result.steps}
        assert any(at < end <= latest.get(at, at) and actions.get(end) is feature
                   for at, end in ends)
    if findings:
        assert seed == 24 and {f.rule for f in findings} == {9}, findings
        assert findings[0].message.startswith("required")
        raise SocMismatch(findings)


@pytest.mark.usefixtures("skip_display")
@pytest.mark.parametrize(("seed", "start_min", "after_min", "hours", "varied"), [
    (0, 3, 26, 24, False), (4, 36, 360, 23, False), (5, 36, 504, 25, False),
    (11, 1, 429, 24, True), (21, 1, 351, 23, True),
    pytest.param(46, 3, 407, 23, False, marks=pytest.mark.xfail(
        strict=True, raises=SocMismatch, reason="#1112: battery above the target cap",
    )),
    pytest.param(56, 1, 45, 24, False, marks=pytest.mark.xfail(
        strict=True, raises=SocMismatch, reason="#1113: battery below min_soc",
    )),
])
def test_generated_soc_coverage(
    seed: int, start_min: int, after_min: int, hours: int, varied: bool,
) -> None:
    case = generate(seed, perfect_forecast=True)
    battery = case.battery.model_copy(update={
        "true_capacity_kwh": case.battery.configured_capacity_kwh,
    })
    case = case.model_copy(update={"battery": battery})
    if varied:
        solar = tuple(min(sun, 0.6 * load) for sun, load in zip(
            case.solar.truth, case.load.truth, strict=True,
        ))
        case = case.model_copy(update={
            "planner": case.planner.model_copy(update={
                "window_start": time(0, 15), "window_end": time(5, 15), "solar_haircut_k": 1.0,
            }),
            "solar": case.solar.model_copy(update={"truth": solar}),
        })
    config = pilot.planner_config(case)

    def inspect(replan: pilot.Replan) -> None:
        assert judge_replan(replan, config) == []

    result = pilot.run(case, inspect=inspect)
    assert len(result.steps) == 12 * hours
    points = list(soc_points(result))
    counts = Counter(p.edge for p in points)
    assert counts["start"] >= start_min
    assert counts["after"] >= after_min
    if varied:
        assert any(p.edge == "after" and p.at > case.start
                   and case.solar.truth[(p.at - case.start - pilot.STEP) // HALF_HOUR] > 0
                   for p in points)
        assert any(p.edge == "start" and (p.at - case.start) % HALF_HOUR
                   and (p.at - case.start) % pilot.STEP == timedelta(0) for p in points)
    if findings := judge_soc(result):
        raise SocMismatch(findings)


@pytest.mark.parametrize(("fault", "path"), [
    ("none", "plan:"), ("object", "plan:"), ("required", "plan.required_kwh:"),
    ("intent", "plan.charge_intent:"), ("container", "plan.soc_path:"),
    ("tuple", "plan.charge_intent.holds[0]:"), ("naive", "plan.soc_path[0][0]:"),
    ("geometry", "geometry.slot_starts[0]:"), ("infinite", "plan.required_kwh:"),
    ("optional", "plan.charge_intent.expected_window_start_soc:"),
    ("literal", "plan.limits_source:"), ("bool-index", "geometry.window_slot_range[0]:"),
])
def test_malformed_fields_are_findings(
    baseline: tuple[pilot.Replan, PlannerConfig], monkeypatch: pytest.MonkeyPatch,
    fault: str, path: str,
) -> None:
    replan, config = baseline
    plan, geo = replan.plan, replan.inputs.geometry
    assert geo is not None
    naive = replan.at.replace(tzinfo=None)
    if fault == "geometry":
        geo = replace(geo, slot_starts=(naive, *geo.slot_starts[1:]))
    elif fault == "bool-index":
        geo = replace(geo, window_slot_range=(True, geo.window_slot_range[1]))
    bad: object = {
        "none": None, "object": {}, "intent": replace(plan, charge_intent=cast(ChargeIntent, None)),
        "container": replace(plan, soc_path=cast(tuple[tuple[datetime, float], ...], [])),
        "required": replace(plan, required_kwh=cast(float, None), slot_prices=(0.08,)),
        "tuple": replace(plan, charge_intent=replace(plan.charge_intent,
                         holds=((replan.at,),))),  # type: ignore[arg-type]
        "naive": replace(plan, soc_path=((naive, 20.0),)),
        "optional": replace(plan, charge_intent=replace(
            plan.charge_intent, expected_window_start_soc=float("nan"))),
        "literal": replace(plan, limits_source="guess"),  # type: ignore[arg-type]
        "bool-index": plan,
        "infinite": replace(plan, required_kwh=float("inf")), "geometry": plan,
    }[fault]  # All malformed variants are fed through the same boundary.
    calls: list[PlannerInputs] = []

    def record(inputs: PlannerInputs, cfg: PlannerConfig, schedule: TariffSchedule) -> ChargePlan:
        calls.append(inputs)
        return plan

    monkeypatch.setattr(planner, "compute_plan", record)
    changed = replace(replan, plan=cast(ChargePlan, bad),
                      inputs=replace(replan.inputs, geometry=geo))
    findings = judge_replan(changed, config)
    assert not calls
    assert [f.rule for f in findings] == [1]
    assert findings[0].message.startswith(path)


@pytest.mark.parametrize(("fault", "rule", "message"), [
    ("below-floor", 3, "outside"), ("untrusted-floor", 2, "target_soc changed"),
    ("dated-target", 3, "outside"),
    ("untrusted-window", 4, "1 dated windows, 0 admissions"),
    ("untrusted-purchase", 4, "0 dated windows, 1 admissions"),
    ("outside-event", 5, "outside export event"),
    ("import-event", 5, "outside export event"),
    ("at-event-end", 5, "outside export event"),
    ("no-export-slots", 5, "DNO limit"),
    ("planned-export-power", 5, "DNO limit"), ("slot-export-power", 5, "DNO limit"),
    ("export-supply-power", 5, "kW supply limit"),
    ("export-supply-command", 5, "over supply limit"),
    ("export-p90", 5, "discharge command"), ("export-no-p90", 5, "without P90"),
    ("export-served-daylight", 5, "without P90"), ("export-tomorrow-solar", 5, "discharge command"),
    ("export-past-horizon", 5, "not a horizon slot"), ("export-short-p90", 8, "series lengths"),
    ("required_kwh", 6, "required_kwh with refusals"),
    ("target_soc", 6, "target_soc with refusals"),
    ("planned_cost", 6, "planned_cost with refusals"),
    ("expected_window_start_soc", 6, "expected_window_start_soc with refusals"),
    ("target_soc_pct", 6, "target_soc_pct with refusals"),
    ("soc_path", 6, "soc_path with refusals"),
    ("refused-window", 6, "dated windows despite refusals"),
    ("unmatched-window", 6, "has no admitted purchase"),
    ("unoffered-window", 6, "has no admitted purchase"),
    ("bank-limits", 7, "effective banks"),
    ("bank-charge", 7, "effective banks"),
    ("two-banks", 7, "effective banks"),
    ("driver-limit", 7, "3.25 kW effective"),
    ("supply-capacity", 7, "6.085200 kWh window capacity"),
    ("battery-capacity", 7, "window capacity"),
    ("purchase-energy", 7, "purchase slot 0:"), ("purchase-elapsed", 7, "purchase slot 0:"),
    ("purchase-range", 7, "purchase range"),
    ("purchase-ledger", 7, "purchase range"),
    ("purchase-total", 7, "purchase energy_kwh"),
    ("purchase-combined", 7, "combined purchases in slot 0"),
    ("unknown-allowance", 7, "bought with no known allowance"),
    ("slot-spacing", 8, "expected continuous half-hours"),
    ("first-slot", 8, "expected continuous half-hours"),
    ("horizon-start", 8, "expected continuous half-hours"),
    ("last-slot", 8, "expected continuous half-hours"),
    ("intent-clock", 8, "intent clock"),
    ("intent-start", 8, "intent start"),
    ("slot0-remaining", 8, "slot0_remaining_frac"),
    ("window-fracs", 8, "window_fracs"),
    ("view-start", 8, "view.slots starts"),
    ("slot-prices-length", 8, "series lengths"),
])
def test_tampered_replan(
    baseline: tuple[pilot.Replan, PlannerConfig], fault: str, rule: int, message: str,
) -> None:
    ordinary, config = baseline
    replan = ordinary
    inputs = ordinary.inputs
    now = ordinary.at
    start = now + (18 if fault == "export-tomorrow-solar" else 1) * HALF_HOUR
    event = FlexibilityEvent(start, start + HALF_HOUR, "export", now, 1)
    dispatch = DispatchSlot(now, now + HALF_HOUR)
    with_dispatch = replace(inputs, dispatches=(dispatch,), dispatch_purchase_slots=(dispatch,))
    if rule == 5 or fault == "export-short-p90":
        inputs = replace(inputs, flexibility_event=event, soc=replace(inputs.soc, value=80))
    elif rule == 6 and fault not in ("unmatched-window", "unoffered-window"):
        inputs = with_dispatch
    elif fault in ("dated-target", "unmatched-window", "purchase-energy", "purchase-range",
                   "purchase-ledger", "purchase-total", "purchase-combined", "purchase-elapsed"):
        inputs = replace(with_dispatch, dispatch_handover=True)
        if fault == "purchase-elapsed":
            inputs = replace(inputs, now=now + 4 * pilot.STEP)
    elif rule == 4 or fault == "untrusted-floor":
        inputs = replace(inputs, soc=replace(inputs.soc, status=SocStatus.UNAVAILABLE))
    elif fault == "supply-capacity":
        config = replace(config, supply_max_current_a=10)
    elif fault == "unknown-allowance":
        inputs = replace(inputs, free_sessions=(FreeSession(
            "happy_hour", "booked", now, now + HALF_HOUR,
        ),), happy_hour_remaining_kwh={"booked": 16})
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
    elif fault == "untrusted-floor":
        assert inputs.soc.value == 32 and plan.target_soc > 0
        plan = replace(plan, target_soc=0.0)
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
    elif rule == 5 or fault == "export-short-p90":
        export = intent.export
        assert export is not None
        if fault == "import-event":
            inputs = replace(inputs, flexibility_event=replace(event, direction="import"))
        elif fault == "planned-export-power":
            export = replace(export, planned_export_kw=config.dno_export_limit_kw + 1)
        elif fault == "slot-export-power":
            export = replace(export, slot_export_kw=(config.dno_export_limit_kw + 1,))
        elif fault in ("export-supply-power", "export-supply-command"):
            # Leave the DNO ceiling intact while lowering the service limit.
            config = replace(config, supply_max_current_a=10)
        elif fault == "export-short-p90":
            inputs = replace(inputs, export_p90_kw=(None,))
        elif fault == "export-p90":
            p90 = tuple(1.0 if s == start else None for s in geo.slot_starts)
            inputs = replace(inputs, export_p90_kw=p90)
        elif fault in ("export-no-p90", "export-served-daylight", "export-tomorrow-solar"):
            sun_at = start + timedelta(days=1) if fault == "export-served-daylight" else start
            assert sun_at in geo.slot_starts and inputs.solar_slots is not None
            solar = tuple(1.0 if s == sun_at else sun for s, sun in zip(
                geo.slot_starts, inputs.solar_slots, strict=True,
            ))
            # A series with a missing point supplies no evidence for that slot.
            inputs = replace(inputs, solar_slots=solar, export_p90_kw=(None,) * len(solar))
        elif fault == "export-past-horizon":
            slot = geo.slot_starts[-1] + HALF_HOUR
            inputs = replace(inputs, flexibility_event=replace(event, end=slot + HALF_HOUR))
            export = replace(export, selected_slots=(slot,))
        else:
            slot = now if fault == "outside-event" else event.end
            export = (replace(export, selected_slots=(), slot_export_kw=())
                      if fault == "no-export-slots" else replace(export, selected_slots=(slot,)))
        plan = replace(plan, charge_intent=replace(intent, export=export))
    elif fault == "expected_window_start_soc":
        plan = replace(plan, charge_intent=replace(intent, expected_window_start_soc=17.0))
    elif fault == "target_soc_pct":
        plan = replace(plan, charge_intent=replace(intent, target_soc_pct=17.0))
    elif rule == 6:
        assert plan.planned_cost is not None
        plan = {
            "required_kwh": replace(plan, required_kwh=0.0),
            "target_soc": replace(plan, target_soc=config.min_soc),
            "planned_cost": replace(plan, planned_cost=plan.planned_cost + 1),
            "soc_path": replace(plan, soc_path=()),
        }[fault]
    elif fault in ("bank-limits", "driver-limit", "bank-charge", "two-banks"):
        limits = plan.effective_limits
        assert limits is not None
        bank, = limits.banks
        bank_kw = config.max_current_a * config.voltage_v / 1000
        charge = bank_kw + 1 if fault == "bank-limits" else 3.26
        banks = {
            "bank-charge": (bank.model_copy(update={"bank_charge_kw": bank_kw + 1}),),
            "two-banks": (bank, bank),
        }.get(fault, (bank.model_copy(update={"charge_kw": charge}),))
        plan = replace(plan, effective_limits=limits.model_copy(update={"banks": banks}))
    elif fault in ("supply-capacity", "battery-capacity"):
        # The 2.3 kW supply leaves 6.915 kWh after the window's load, storing 88% of it.
        # That is the limit for the first; 25 kWh is beyond the bank but not the supply.
        plan = replace(plan, required_kwh=6.09 if fault == "supply-capacity" else 25.0)
    elif fault == "unknown-allowance":
        purchase, = plan.daytime_purchases
        assert purchase.energy_kwh > 0 and not purchase.refused
        inputs = replace(inputs, happy_hour_remaining_kwh={})
    elif fault == "purchase-combined":
        purchase, = plan.daytime_purchases
        purchase = replace(purchase, energy_kwh=1.0, slot_energy_kwh=(1.0,))
        plan = replace(plan, daytime_purchases=(purchase, replace(purchase, session_id="other")))
    elif fault == "purchase-elapsed":
        purchase, = plan.daytime_purchases
        window, = intent.daytime_windows
        # Leave the start in the past so only clipping to now can catch the extra energy.
        plan = replace(plan, daytime_purchases=(replace(
            purchase, start=now, energy_kwh=1.0, slot_energy_kwh=(1.0,),
        ),), charge_intent=replace(intent, daytime_windows=(replace(window, start=now),)))
    elif fault.startswith("purchase-"):
        purchase, = plan.daytime_purchases
        purchase = {
            "purchase-energy": replace(purchase, slot_energy_kwh=(3.0,)),
            "purchase-range": replace(purchase, slot_range=(-1, 0)),
            "purchase-ledger": replace(purchase, slot_energy_kwh=()),
            "purchase-total": replace(purchase, energy_kwh=purchase.energy_kwh + 0.01),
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
    elif fault == "intent-start":
        plan = replace(plan, charge_intent=replace(intent, window_start_at=start))
    elif fault == "slot0-remaining":
        geo = replace(geo, slot0_remaining_frac=0.9)
    elif fault == "window-fracs":
        geo = replace(geo, window_fracs=(0.1, *geo.window_fracs[1:]))
    elif fault == "slot-prices-length":
        plan = replace(plan, slot_prices=(0.08,))
    elif fault == "view-start":
        view = plan.view
        assert view is not None and view.slots is not None
        first_slot, *rest = view.slots
        plan = replace(plan, view=replace(view, slots=(replace(first_slot, start=start), *rest)))

    tampered = replace(replan, plan=plan, inputs=replace(inputs, geometry=geo))
    findings = judge_replan(tampered, config)
    # The untrusted window has no offer; the tampered floor also differs on alternate replay.
    also = {"untrusted-window": {6}, "untrusted-floor": {4}}.get(fault, set())
    # A short P90 series of missing values changes no plan on replay.
    expected = {rule} if fault == "export-short-p90" else {2, rule}
    assert {f.rule for f in findings} == expected | also, findings
    assert any(f.rule == rule and message in f.message for f in findings), findings


def test_missing_geometry_is_a_finding(baseline: tuple[pilot.Replan, PlannerConfig]) -> None:
    replan, config = baseline
    findings = judge_replan(replace(replan, inputs=replace(replan.inputs, geometry=None)), config)
    assert (8, "missing geometry") in {(f.rule, f.message) for f in findings}


def test_floor_is_the_soc_when_already_below_the_reserve(
    baseline: tuple[pilot.Replan, PlannerConfig],
) -> None:
    base, config = baseline
    inputs = replace(base.inputs, soc=replace(base.inputs.soc, value=5.0))
    real = pilot.plan_once(inputs, config, base.zone)
    for target, found in ((5.0, False), (4.9, True)):
        plan = replace(real.plan, target_soc=target)
        assert found is any(f.rule == 3 for f in judge_replan(replace(real, plan=plan), config))


def test_balancing_exception_waits_until_due(
    baseline: tuple[pilot.Replan, PlannerConfig],
) -> None:
    base, config = baseline
    geo = base.inputs.geometry
    assert geo is not None
    reference = geo.window_start - timedelta(days=7) + pilot.STEP
    real = pilot.plan_once(replace(base.inputs, balancing_reference_at=reference), config,
                           base.zone)
    assert judge_replan(real, config) == []
    plan = replace(real.plan, target_soc=100.0)
    assert any(f.rule == 3 for f in judge_replan(replace(real, plan=plan), config))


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


@pytest.mark.parametrize("planned", ["export", "purchase"])
@pytest.mark.usefixtures("skip_display")
def test_soc_comparison_includes_exports_and_purchases(planned: str) -> None:
    case = Scenario.model_validate_json(_case_json())
    start = case.start + HALF_HOUR
    end = start + HALF_HOUR
    if planned == "export":
        case = case.model_copy(update={"axle_event": _axle(case), "battery":
                               case.battery.model_copy(update={"starting_soc_pct": 80})})
    else:
        case = case.model_copy(update={"free_sessions": (scenario.FreeSession(
            kind="free_electricity", session_id="free", start=start, end=end,
        ),)})
    result = pilot.run(case)
    first, *later = result.replans
    assert first.plan.charge_intent.export if planned == "export" else (
        first.plan.charge_intent.daytime_windows
    )
    assert any(p.replan_at == first.at and p.at >= end for p in soc_points(result))
    assert judge_soc(result) == []
    # An older plan without the feature cannot vouch for the later plan's actions.
    plain = pilot.plan_at(case.model_copy(update={"axle_event": None, "free_sessions": ()}),
                          result.config, case.start, case.battery.starting_soc_pct)
    changed = replace(result, replans=(plain, *later))
    assert not any(p.replan_at == plain.at and p.at > start for p in soc_points(changed))


@pytest.mark.parametrize("change", ["later-export", "past-horizon", "other-action", "clipped"])
def test_soc_comparison_stops_at_what_a_plan_cannot_know(change: str) -> None:
    case = Scenario.model_validate_json(_case_json())
    case = case.model_copy(update={"axle_event": _axle(case), "battery":
                           case.battery.model_copy(update={"starting_soc_pct": 80})})
    result = pilot.run(case)
    first, second, *later = result.replans
    assert first.inputs.geometry is not None
    until = {p.at for p in soc_points(result) if p.replan_at == first.at}
    stop = second.at
    if change == "later-export":
        plan = replace(second.plan, charge_intent=replace(second.plan.charge_intent, export=None))
        result = replace(result, replans=(first, replace(second, plan=plan), *later))
    elif change == "past-horizon":
        # The first plan never looked this far, so this is no disagreement.
        end = first.inputs.geometry.horizon_end + HALF_HOUR
        window = DatedChargeWindow(end - HALF_HOUR, end, 50)
        plan = replace(second.plan, charge_intent=replace(
            second.plan.charge_intent, daytime_windows=(window,)))
        result = replace(result, replans=(first, replace(second, plan=plan), *later))
    elif change == "other-action":
        stop += 2 * HALF_HOUR
        result = replace(result, steps=tuple(
            replace(step, action=Hold()) if step.at == stop else step for step in result.steps
        ))
    else:
        # The export and the house load no longer fit the inverter together.
        battery = case.battery.model_copy(update={"discharge_limit_kw": 2.9})
        result = replace(result, scenario=case.model_copy(update={"battery": battery}))
    compared = {p.at for p in soc_points(result) if p.replan_at == first.at}
    assert max(until) > stop
    assert compared == (until if change == "past-horizon" else {at for at in until if at <= stop})


@pytest.mark.parametrize("condition", [
    "solar-surplus", "haircut", "discharge-limit", "solar-forecast", "ev-draw",
])
def test_soc_comparison_stops_at_ineligible_slot(uneven_run: pilot.Run, condition: str) -> None:
    case, config = uneven_run.scenario, uneven_run.config
    i = 16
    stop = case.start + i * HALF_HOUR
    if condition == "discharge-limit":
        load = case.load.truth
        load = (*load[:i], case.battery.discharge_limit_kw / 2 + 0.1, *load[i + 1:])
        case = case.model_copy(update={"load": case.load.model_copy(update={"truth": load})})
    elif condition == "ev-draw":
        case = case.model_copy(update={
            "ev": EV(start=stop + pilot.STEP, end=stop + 2 * pilot.STEP, charge_kw=4),
        })
    elif condition == "solar-forecast":
        solar = case.solar.truth
        solar = (*solar[:i], solar[i] + 0.01, *solar[i + 1:])
        case = case.model_copy(update={"solar": case.solar.model_copy(update={"forecast": solar})})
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


@pytest.mark.parametrize("kind", ["soc_unreadable", "replan_missed"])
def test_soc_comparison_eligibility_with_fault(uneven_run: pilot.Run, kind: FaultStatus) -> None:
    case = uneven_run.scenario
    start = case.start + 5 * HALF_HOUR
    end = start + 2 * HALF_HOUR + timedelta(minutes=20)
    fault = StatusFault(kind=kind, start=start, end=end)
    # Beyond the last plan with points, so only the nearer fault may stop a comparison.
    later = StatusFault(kind=kind, start=case.start + 40 * HALF_HOUR,
                        end=case.start + 41 * HALF_HOUR)
    points = list(soc_points(uneven_run))
    assert any(p.replan_at < start == p.at for p in points)
    assert any(p.replan_at < start < p.at for p in points)
    assert any(start <= p.replan_at < end for p in points)
    assert any(p.replan_at == end for p in points)
    changed = replace(uneven_run, scenario=case.model_copy(update={"faults": (fault, later)}))
    assert list(soc_points(changed)) == (points if kind == "replan_missed" else [
        p for p in points if p.at <= start or p.replan_at >= end and p.at <= later.start
    ])
    if kind == "soc_unreadable":
        # A later plan that differs can't extend a comparison the fault already ended.
        geo = uneven_run.replans[0].inputs.geometry
        assert geo is not None
        buy = DatedChargeWindow(geo.horizon_end - HALF_HOUR, geo.horizon_end, 50)
        replans = tuple(replace(r, plan=replace(r.plan, charge_intent=replace(
            r.plan.charge_intent, daytime_windows=(buy,)))) if r.at > geo.window_end else r
            for r in uneven_run.replans)
        early = [p for p in soc_points(replace(changed, replans=replans)) if p.replan_at < start]
        assert early == [p for p in points if p.at <= start]


@pytest.mark.parametrize("rule", [1, 3, 4, 5, 7, 8])
def test_invalid_plan_never_reaches_house(
    monkeypatch: pytest.MonkeyPatch, uneven_case: Scenario, rule: int,
) -> None:
    original = planner.compute_plan
    actions: list[datetime] = []

    def invalid(inputs: PlannerInputs, cfg: PlannerConfig, schedule: TariffSchedule) -> ChargePlan:
        if rule == 1:
            return cast(ChargePlan, None)
        plan = original(inputs, cfg, schedule)
        intent = plan.charge_intent
        if rule == 3:
            return replace(plan, target_soc=cfg.target_cap + 1)
        if rule == 4:
            return replace(plan, soc=replace(plan.soc, status=SocStatus.OK))
        if rule == 5:
            assert inputs.geometry is not None
            start = inputs.geometry.slot_starts[0]
            end = start + HALF_HOUR
            export = ExportIntent(("export", start, end), start, end, 0.5, 3.68, (start,), (0.5,))
            return replace(plan, charge_intent=replace(intent, export=export))
        if rule == 7:
            return replace(plan, required_kwh=100.0)
        return replace(plan, charge_intent=replace(intent, window_end=time(5, 16)))

    def record(
        plan: ChargePlan, at: datetime, geometry: horizon.HorizonGeometry, *, ev_hold: bool = False,
    ) -> Action:
        actions.append(at)
        return original_action(plan, at, geometry, ev_hold=ev_hold)

    original_action = pilot.action_at
    if rule == 4:
        start = uneven_case.start
        fault = StatusFault(kind="soc_unreadable", start=start, end=start + HALF_HOUR)
        uneven_case = uneven_case.model_copy(update={"faults": (fault,)})
    monkeypatch.setattr(planner, "compute_plan", invalid)
    monkeypatch.setattr(pilot, "action_at", record)
    findings = judge(uneven_case)
    assert not actions
    assert {f.rule for f in findings} == {rule}


def test_house_error_is_not_a_planner_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise HouseInvariantError("planted house error")

    monkeypatch.setattr(pilot, "step", fail)
    with pytest.raises(HouseInvariantError, match="planted house error"):
        judge(Scenario.model_validate_json(_case_json()))


@pytest.mark.parametrize("one_shot", [False, True])
def test_untrusted_reading_cannot_size_plan(
    baseline: tuple[pilot.Replan, PlannerConfig], monkeypatch: pytest.MonkeyPatch, one_shot: bool,
) -> None:
    base, config = baseline
    # At zero, leaking the rejected value happens to agree with the safe fallback.
    rejected = replace(base.inputs.soc, status=SocStatus.STALE, value=42.0 if one_shot else 0.0)
    inputs = replace(base.inputs, soc=rejected)
    original = planner.compute_plan
    calls: list[float | None] = []

    def leaking(inputs: PlannerInputs, cfg: PlannerConfig, schedule: TariffSchedule) -> ChargePlan:
        calls.append(inputs.soc.value)
        plan = original(inputs, cfg, schedule)
        if not one_shot or len(calls) == 1:
            return replace(plan, usable_now_kwh=plan.usable_now_kwh + (inputs.soc.value or 0) / 10)
        return plan

    monkeypatch.setattr(planner, "compute_plan", leaking)
    replan = pilot.plan_once(inputs, config, base.zone)
    assert not replan.plan.soc.ok and not replan.plan.charge_intent.soc.ok
    findings = judge_replan(replan, config)
    assert any(f.rule == 4 and "usable_now_kwh" in f.message for f in findings), findings
    assert calls == [rejected.value, rejected.value, 100.0]


@pytest.mark.parametrize("fault", ["balancing-dated", "forged-hour", "wrong-window", "after"])
def test_cap_exceptions_are_local(
    baseline: tuple[pilot.Replan, PlannerConfig], fault: str,
) -> None:
    base, config = baseline
    geo = base.inputs.geometry
    assert geo is not None
    start = geo.window_end + HALF_HOUR if fault == "after" else base.at
    session = FreeSession("happy_hour", "booked", start, start + 2 * HALF_HOUR)
    inputs = replace(base.inputs, free_sessions=(session,),
                     happy_hour_remaining_kwh={"booked": 16.0})
    if fault == "balancing-dated":
        inputs = replace(inputs, balancing_reference_at=geo.window_start - timedelta(days=7))
    real = pilot.plan_once(inputs, config, base.zone)
    assert judge_replan(real, config) == []
    plan, intent = real.plan, real.plan.charge_intent
    window, = intent.daytime_windows
    purchase, = plan.daytime_purchases
    assert not purchase.refused
    if fault == "after":
        plan = replace(plan, target_soc=99.0, charge_intent=replace(intent, target_soc_pct=99.0))
    else:
        window = replace(window, target_soc_pct=100.0)
        if fault == "balancing-dated":
            plan = replace(plan, daytime_purchases=(replace(purchase, overlay="free_electricity"),))
        elif fault == "forged-hour":
            # Same booking ID, but the session opens only when the purchase ends.
            inputs = replace(inputs, free_sessions=(replace(
                session, start=session.end, end=session.end + HALF_HOUR,
            ),))
        else:
            window = replace(window, end=window.end + HALF_HOUR)
        plan = replace(plan, charge_intent=replace(intent, daytime_windows=(window,)))
    findings = judge_replan(replace(real, inputs=inputs, plan=plan), config)
    bad_targets = [f.message.split(" outside")[0] for f in findings if f.rule == 3]
    assert bad_targets == (["target_soc 99.0%", "target_soc_pct 99.0%"] if fault == "after" else
                           ["dated target_soc_pct 100.0%"]), findings


@pytest.mark.parametrize(("starting_soc", "solar_kwh", "extra_drain_kwh", "carried_soc"), [
    (85.0, 0.0, 0.0, 94.825), (85.0, 0.2, 0.0, 95.825), (83.0, 0.0, 0.2, 93.075),
])
def test_only_carried_happy_hour_energy_can_raise_overnight_targets(
    starting_soc: float, solar_kwh: float, extra_drain_kwh: float, carried_soc: float,
) -> None:
    case = Scenario.model_validate_json(_case_json())
    config = pilot.planner_config(case)
    base = pilot.plan_at(case, config, case.start, starting_soc)
    session = FreeSession("happy_hour", "booked", base.at, base.at + timedelta(hours=1))
    solar = base.inputs.solar_slots
    assert solar is not None
    inputs = replace(base.inputs, free_sessions=(session,),
                     happy_hour_remaining_kwh={"booked": 16.0},
                     pre_window_drain_kwh=extra_drain_kwh,
                     solar_slots=(*solar[:2], solar_kwh, *solar[3:]))
    real = pilot.plan_once(inputs, config, base.zone)
    # The lower starting SoC leaves room for the whole 3.25 kWh buy despite the extra drain.
    assert real.plan.charge_intent.expected_window_start_soc == pytest.approx(carried_soc)
    assert real.plan.target_soc == real.plan.charge_intent.target_soc_pct == config.target_cap
    for target in (carried_soc, carried_soc + 0.001):
        plan = replace(real.plan, target_soc=target, charge_intent=replace(
            real.plan.charge_intent, target_soc_pct=target,
        ))
        findings = judge_replan(replace(real, plan=plan), config)
        assert sum(f.rule == 3 for f in findings) == (0 if target == carried_soc else 2), findings


def test_an_idle_car_leaves_every_soc_point(uneven_run: pilot.Run) -> None:
    case = uneven_run.scenario
    idle = case.model_copy(update={"ev": EV(start=case.start, end=case.start + 9 * HALF_HOUR)})
    assert list(soc_points(replace(uneven_run, scenario=idle))) == list(soc_points(uneven_run))


@pytest.mark.parametrize("slot", [1, 16])  # Before the charge window, and after it.
def test_a_drawing_car_only_excludes_its_own_slot(uneven_run: pilot.Run, slot: int) -> None:
    case = uneven_run.scenario
    window = case.start + slot * HALF_HOUR, case.start + (slot + 1) * HALF_HOUR
    car = case.model_copy(update={"ev": EV(start=window[0], end=window[1], charge_kw=4)})
    kept = list(soc_points(replace(uneven_run, scenario=car)))

    def clear(p: SocPoint) -> bool:
        # A plan made in the slot compares nothing beyond its own start.
        return p.at <= window[0] or p.replan_at >= window[1]

    control = [p for p in soc_points(uneven_run) if clear(p)]
    if slot == 1:  # The next plan, made in the following slot, is compared again.
        assert any(p.replan_at == window[1] + timedelta(minutes=20) for p in control)
    else:
        assert any(p.at == window[0] for p in control)
    assert kept == control


def test_early_replan_path_is_checked(uneven_run: pilot.Run) -> None:
    first, *later = uneven_run.replans
    geo = first.inputs.geometry
    assert geo is not None and later[0].at < geo.window_end
    missing = replace(first, plan=replace(first.plan, soc_path=()))
    findings = judge_soc(replace(uneven_run, replans=(missing, *later)))
    assert findings and all(f.at == first.at and "after" in f.message for f in findings)
    assert any(str(geo.window_end) in f.message for f in findings)


@pytest.mark.usefixtures("skip_display")
@pytest.mark.parametrize("always_open", [False, True])
def test_soc_points_at_uncomparable_edges(always_open: bool) -> None:
    start, end = ("00:30", "00:30") if always_open else ("00:32", "05:13")
    case = Scenario.model_validate_json(_case_json(window_start=start, window_end=end))
    result = pilot.run(case)
    geo = result.replans[0].inputs.geometry
    assert geo is not None
    points = list(soc_points(result))
    if always_open:
        assert geo.window_end == geo.horizon_end <= result.steps[-1].at
        assert not result.replans[0].plan.soc_path
        assert not any(p.edge == "after" for p in points)
    else:
        assert not any(p.at in (geo.window_start, geo.window_end) for p in points)
        assert any(p.edge == "after" for p in points)
    assert judge_soc(result) == []


@pytest.mark.parametrize(("start", "end", "field", "wrong"), [
    ("01:30", "05:00", "window_start", "2026-03-29T00:30Z"),
    ("00:30", "01:30", "window_end", "2026-03-29T00:30Z"),
    ("01:30", "02:00", "horizon_end", "2026-03-30T00:30Z"),
])
def test_spring_gap_boundaries(start: str, end: str, field: str, wrong: str) -> None:
    case = Scenario.model_validate_json(_case_json("2026-03-28T22:00Z", start, end))
    config = pilot.planner_config(case)
    base = pilot.plan_at(case, config, case.start, 32)
    assert judge_replan(base, config) == []
    geo = base.inputs.geometry
    assert geo is not None
    if field == "horizon_end":
        assert geo.window_end < geo.window_start == geo.horizon_end
        assert geo.horizon_end == datetime(2026, 3, 29, 1, 30, tzinfo=UTC)
        assert not any(geo.window_fracs)
    instant = datetime.fromisoformat(wrong)
    bad_geo = {"window_start": replace(geo, window_start=instant),
               "window_end": replace(geo, window_end=instant),
               "horizon_end": replace(geo, horizon_end=instant)}[field]
    changed = replace(base, inputs=replace(base.inputs, geometry=bad_geo))
    findings = judge_replan(changed, config)
    assert any(f.rule == 8 and f.message.startswith(field.replace("_", " "))
               for f in findings), findings


def test_replay_detects_different_fold(
    baseline: tuple[pilot.Replan, PlannerConfig], monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, config = baseline
    repeat = datetime(2026, 10, 25, 1, 30, tzinfo=base.zone)
    original = planner.compute_plan
    calls = 0

    def alternating(
        inputs: PlannerInputs, cfg: PlannerConfig, schedule: TariffSchedule,
    ) -> ChargePlan:
        nonlocal calls
        plan = original(inputs, cfg, schedule)
        start = repeat.replace(fold=calls % 2)
        calls += 1
        return replace(plan, charge_intent=replace(plan.charge_intent, holds=(
            (start, datetime(2026, 10, 25, 3, tzinfo=base.zone)),
        )))

    monkeypatch.setattr(planner, "compute_plan", alternating)
    assert repeat == repeat.replace(fold=1)
    assert repeat.replace(fold=1).astimezone(UTC) - repeat.astimezone(UTC) == timedelta(hours=1)
    findings = judge_replan(pilot.plan_once(base.inputs, config, base.zone), config)
    assert [(f.rule, f.message) for f in findings] == [(2, "charge_intent changed on replay")]


@pytest.mark.usefixtures("skip_display")
@pytest.mark.parametrize(("bug", "rule", "message"), [
    ("ignore-allowance", 7, "allowance"), ("unfunded-export", 5, "kWh funded"),
    ("export-in-hold", 5, "overlaps a dispatch hold"),
    ("buy-in-export", 5, "overlaps a dated charge window"),
    ("low-dated-target", 9, "start"), ("round-dispatch", 8, "dispatch overlap"),
])
def test_planted_event_bug(
    monkeypatch: pytest.MonkeyPatch, bug: str, rule: int, message: str,
) -> None:
    case = Scenario.model_validate_json(_case_json())
    config = pilot.planner_config(case)
    base = pilot.plan_at(case, config, case.start, 32)
    inputs = base.inputs
    start, end = case.start + HALF_HOUR, case.start + 2 * HALF_HOUR
    if rule == 5:
        event = FlexibilityEvent(start, end, "export", base.at, 1)
        inputs = replace(inputs, flexibility_event=event,
                         soc=replace(inputs.soc, value=17 if bug == "unfunded-export" else 80))
    if bug in ("ignore-allowance", "buy-in-export"):
        kind: Literal["happy_hour", "free_electricity"] = (
            "happy_hour" if bug == "ignore-allowance" else "free_electricity"
        )
        session = FreeSession(kind, "booked", start, end if rule == 5 else end + HALF_HOUR)
        inputs = replace(inputs, free_sessions=(session,), happy_hour_remaining_kwh={"booked": 3})
    if bug in ("export-in-hold", "round-dispatch"):
        offset = timedelta(minutes=10) if rule == 8 else timedelta(0)
        dispatch = DispatchSlot(start + offset, end)
        inputs = replace(inputs, dispatches=(dispatch,))
    if bug == "low-dated-target":
        case = case.model_copy(update={"free_sessions": (scenario.FreeSession(
            kind="free_electricity", session_id="free", start=start, end=end,
        ),)})
        assert pilot.plan_at(case, config, start, 32).plan.charge_intent.daytime_windows
        assert judge(case) == []
    baseline = pilot.plan_once(inputs, config, base.zone)
    assert judge_replan(baseline, config) == []

    if bug == "ignore-allowance":
        purchase, = baseline.plan.daytime_purchases
        assert not purchase.refused and "limited by the Happy Hour allowance" in purchase.reason
        overlay = tariff.apply_import_overlay

        def ignore(
            schedule: TariffSchedule, evidence: PlannerInputs, cfg: PlannerConfig,
        ) -> TariffSchedule:
            # Give every booking the full allowance, even if the meter has used it.
            return overlay(schedule, replace(
                evidence, happy_hour_remaining_kwh={"booked": 16},
            ), cfg)

        monkeypatch.setattr(sources, "apply_import_overlay", ignore)
    elif bug in ("unfunded-export", "export-in-hold"):
        assert baseline.plan.charge_intent.export is None
        assert any(("funding" if bug == "unfunded-export" else "dispatch hold") in s.reason
                   for s in baseline.plan.export_skips)
        select = planner._select_export_suffix

        def wrong_suffix(
            slots: list[planner._EventSlot], available: float, schedule: TariffSchedule,
            limits: planner._PlanningLimits, reserve: planner._Reserve | None = None,
        ) -> tuple[list[tuple[planner._EventSlot, float]], tuple[ExportSkip, ...], float]:
            if bug == "unfunded-export":
                # Select the suffix as if the battery had unlimited energy.
                available = float("inf")
            else:
                # Forget dispatch holds when selecting export slots.
                schedule = replace(schedule, controlled_windows=())
            return select(slots, available, schedule, limits, reserve)

        monkeypatch.setattr(planner, "_select_export_suffix", wrong_suffix)
    elif bug == "round-dispatch":
        assert 0 < baseline.schedule.cheap_fracs[1] < 1
        cheap = tariff._cheap_fractions

        def rounded(
            n_slots: int, window_hours: float, horizon_start: datetime | None,
            dispatches: tuple[DispatchSlot, ...], evidence: PlannerInputs, cfg: PlannerConfig,
        ) -> list[float]:
            # Count any dispatch overlap as a whole cheap half-hour.
            fracs = cheap(n_slots, window_hours, horizon_start, dispatches, evidence, cfg)
            ordinary = cheap(n_slots, window_hours, horizon_start, (), evidence, cfg)
            return [1.0 if f > o else f for f, o in zip(fracs, ordinary, strict=True)]

        monkeypatch.setattr(tariff, "_cheap_fractions", rounded)
    else:
        original = planner.compute_plan
        if bug == "buy-in-export":
            assert baseline.plan.charge_intent.export and not baseline.plan.daytime_purchases
            offered = pilot.plan_once(replace(inputs, flexibility_event=None), config, base.zone)
            assert offered.plan.charge_intent.daytime_windows

        def wrong_window(
            evidence: PlannerInputs, cfg: PlannerConfig, schedule: TariffSchedule,
        ) -> ChargePlan:
            plan = original(evidence, cfg, schedule)
            intent = plan.charge_intent
            if bug == "low-dated-target":
                # Understate the dated window target by five SoC points.
                windows = tuple(replace(w, target_soc_pct=w.target_soc_pct - 5)
                                for w in intent.daytime_windows)
                return replace(plan, charge_intent=replace(intent, daytime_windows=windows))
            # Admit the purchase that the export guard would have blocked.
            return replace(plan, daytime_purchases=offered.plan.daytime_purchases,
                           charge_intent=replace(intent,
                               daytime_windows=offered.plan.charge_intent.daytime_windows))

        monkeypatch.setattr(planner, "compute_plan", wrong_window)

    changed = pilot.plan_once(inputs, config, base.zone)
    if rule == 5:
        assert changed.plan.charge_intent.export is not None
    findings = judge(case) if rule == 9 else judge_replan(changed, config)
    assert any(f.rule == rule and message in f.message for f in findings), findings


@pytest.mark.usefixtures("skip_display")
def test_mixed_refusal_cannot_add_energy(
    uneven_case: Scenario, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = pilot.planner_config(uneven_case)
    base = pilot.plan_at(uneven_case, config, uneven_case.start, 32)
    start, end = base.at, base.at + HALF_HOUR
    dispatch = DispatchSlot(start, end)
    session = FreeSession("free_electricity", "free", end, end + HALF_HOUR)
    inputs = replace(base.inputs, dispatches=(dispatch,), dispatch_purchase_slots=(dispatch,),
                     free_sessions=(session,))
    baseline = pilot.plan_once(inputs, config, base.zone)
    assert [(p.overlay, p.refused) for p in baseline.plan.daytime_purchases] == [
        ("dispatch", True), ("free_electricity", False),
    ]
    assert judge_replan(baseline, config) == []
    original = planner.compute_plan

    def leak(inputs: PlannerInputs, cfg: PlannerConfig, schedule: TariffSchedule) -> ChargePlan:
        plan = original(inputs, cfg, schedule)
        # Count the refused dispatch's energy alongside the admitted session.
        return replace(plan, required_kwh=plan.required_kwh + sum(
            p.energy_kwh for p in plan.daytime_purchases if p.refused
        ))

    monkeypatch.setattr(planner, "compute_plan", leak)
    changed = pilot.plan_once(inputs, config, base.zone)
    findings = judge_replan(changed, config)
    assert [(f.rule, f.message.split(":")[0]) for f in findings] == [
        (6, "required_kwh with refusals"),
    ]


def test_refusal_replay_keeps_the_admitted_part_of_a_session(
    baseline: tuple[pilot.Replan, PlannerConfig], monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, config = baseline
    a, b, c, d = (base.at + i * HALF_HOUR for i in range(4))
    split = FreeSession("free_electricity", "split", a, c)
    refused = FreeSession("free_electricity", "refused", c, d)
    inputs = replace(base.inputs, dispatches=(DispatchSlot(a, b), DispatchSlot(c, d)),
                     free_sessions=(split, refused))
    plan = pilot.plan_once(inputs, config, base.zone)
    assert [(p.session_id, p.refused) for p in plan.plan.daytime_purchases] == [
        ("split", True), ("split", False), ("refused", True),
    ]
    original = planner.compute_plan
    seen: list[tuple[FreeSession, ...]] = []

    def record(inputs: PlannerInputs, cfg: PlannerConfig, schedule: TariffSchedule) -> ChargePlan:
        seen.append(inputs.free_sessions)
        return original(inputs, cfg, schedule)

    monkeypatch.setattr(planner, "compute_plan", record)
    assert judge_replan(plan, config) == []
    assert seen == [(split, refused), (split,)]

    def stray(inputs: PlannerInputs, cfg: PlannerConfig, schedule: TariffSchedule) -> ChargePlan:
        made = original(inputs, cfg, schedule)
        # Open a window nobody bought, whatever the offers were.
        extra = DatedChargeWindow(d, d + HALF_HOUR, 50)
        return replace(made, charge_intent=replace(
            made.charge_intent, daytime_windows=(*made.charge_intent.daytime_windows, extra)))

    monkeypatch.setattr(planner, "compute_plan", stray)
    findings = judge_replan(pilot.plan_once(inputs, config, base.zone), config)
    assert any(f.rule == 6 and "no admitted purchase" in f.message for f in findings), findings


@pytest.mark.parametrize(("event", "slot", "needed"), [
    # Ends before the window: gross load, cheap or not. A third of an hour at 1 kW, two
    # half-hours of 0.5 kWh, then 0.5 kWh exported.
    ((2, 3), 2, 1 / 3 + 2 * 0.5 + 0.5),
    # Runs into the window: 22:30 is cheap and drains nothing, 23:00 and 23:30 are gross, and
    # three half-hours after midnight are net of half the sun. 00:30 is cheap but in the event.
    ((4, 7), 6, 1 / 3 + 2 * 0.5 + 3 * 0.4 + 0.5),
    # After the window: tonight's charge can pay for it.
    ((16, 17), 16, None),
])
def test_export_funding(
    baseline: tuple[pilot.Replan, PlannerConfig], event: tuple[int, int], slot: int,
    needed: float | None,
) -> None:
    base, config = baseline
    config = replace(config, solar_haircut_k=0.5)
    geo = base.inputs.geometry
    assert geo is not None
    starts = tuple(at.astimezone(UTC) for at in geo.slot_starts)
    opening, closing = geo.window_start.astimezone(UTC), geo.window_end.astimezone(UTC)
    assert starts[5] == opening and starts[4].hour == 0
    start, end = (starts[i] for i in event)
    export = ExportIntent(("export", start, end), start, end, 1, 3.68, (starts[slot],), (1,))
    replan = replace(
        base, at=starts[0] + timedelta(minutes=10),
        inputs=replace(base.inputs, load_slots=(0.5,) * len(starts),
                       solar_slots=(0.2,) * len(starts),
                       soc=replace(base.inputs.soc, value=config.min_soc + 1),
                       flexibility_event=FlexibilityEvent(start, end, "export", base.at, 1)),
        schedule=replace(base.schedule, cheap_fracs=tuple(
            float(i in (1, 5)) for i in range(len(starts)))),
        plan=replace(base.plan, charge_intent=replace(base.plan.charge_intent, export=export)),
    )
    # Only the purchase finished before the export can pay for it.
    bought = [DaytimePurchase((i, i + 1), starts[i], starts[i + 1], "dispatch", "", "", 0.1,
                              energy, "", (energy,)) for i, energy in ((0, 0.3), (8, 0.7))]
    messages = list(_export_funding(replan, config, starts, closing, opening, bought))
    # One point of 20 kWh is stored above the reserve.
    assert messages == ([] if needed is None else [
        f"export needs {needed:.6f} kWh through {starts[slot + 1]}; only 0.500000 kWh funded",
    ])


def test_happy_hour_allowance(baseline: tuple[pilot.Replan, PlannerConfig]) -> None:
    base, config = baseline
    session = FreeSession("happy_hour", "booked", base.at, base.at + 2 * HALF_HOUR)
    inputs = replace(base.inputs, free_sessions=(session,), happy_hour_remaining_kwh={"booked": 16})
    replan = pilot.plan_once(inputs, config, base.zone)
    purchase, = replan.plan.daytime_purchases
    assert base.inputs.load_slots is not None and base.inputs.load_slots[:2] == (1.2, 0.235)

    def over(remaining: float, energy: float) -> bool:
        plan = replace(replan.plan, daytime_purchases=(replace(purchase, energy_kwh=energy),))
        changed = replace(replan, plan=plan, inputs=replace(
            inputs, happy_hour_remaining_kwh={"booked": remaining}))
        return any(f.rule == 7 and f.message.endswith("allowance")
                   for f in judge_replan(changed, config))

    # The meter counts the purchase before charging losses, the house load and a 1.6 kWh margin.
    used = purchase.energy_kwh / 0.88 + 1.435 + 1.6
    assert over(used - 0.01, purchase.energy_kwh) and not over(used + 0.01, purchase.energy_kwh)
    # A larger reading is no larger allowance: the scheme gives 16 kWh.
    most = (16 - 1.6 - 1.435) * 0.88
    assert over(100, most + 0.01) and not over(100, most - 0.01)

    # Two booked hours that each use their own allowance.
    other = replace(session, session_id="other", start=session.end,
                    end=session.end + 2 * HALF_HOUR)
    both = pilot.plan_once(replace(
        inputs, free_sessions=(session, other),
        happy_hour_remaining_kwh={"booked": 6, "other": 6},
    ), config, base.zone)
    first_buy, second_buy = both.plan.daytime_purchases
    assert (first_buy.energy_kwh + second_buy.energy_kwh) / 0.88 > 6 - 1.6
    assert judge_replan(both, config) == []


def test_dispatch_share_counts_only_the_time_left(
    baseline: tuple[pilot.Replan, PlannerConfig],
) -> None:
    base, config = baseline
    # Twenty minutes of dispatch, ten of them gone: half of what is left of the slot.
    dispatch = DispatchSlot(base.at, base.at + timedelta(minutes=20))
    now = base.at + timedelta(minutes=10)
    replan = pilot.plan_once(
        replace(base.inputs, now=now.astimezone(base.zone), dispatches=(dispatch,)),
        config, base.zone, settings=Settings.model_construct(tariff_provider="octopus_intelligent"),
    )
    assert replan.schedule.cheap_fracs[0] == pytest.approx(0.5)
    assert judge_replan(replan, config) == []
    wrong = replace(replan.schedule, cheap_fracs=(1.0, *replan.schedule.cheap_fracs[1:]))
    assert any(f.rule == 8 and "dispatch overlap" in f.message
               for f in judge_replan(replace(replan, schedule=wrong), config))


@pytest.mark.parametrize("provider", ["fixed", "octopus_intelligent", "dynamic"])
@pytest.mark.parametrize("hours", [1, 4])
def test_dispatch_hold_follows_the_local_window(
    baseline: tuple[pilot.Replan, PlannerConfig], hours: int,
    provider: Literal["fixed", "octopus_intelligent", "dynamic"],
) -> None:
    base, config = baseline
    start = base.at + timedelta(hours=hours)
    dispatch = DispatchSlot(start, start + HALF_HOUR)
    assert base.inputs.geometry is not None
    # Only a dynamic tariff reads these: its cheap slots are then 02:30 on, not the window.
    prices = tuple(PricePoint(at, at + HALF_HOUR, 0.1 if 9 <= i < 19 else 0.3)
                   for i, at in enumerate(base.inputs.geometry.slot_starts))
    inputs = replace(base.inputs, dispatches=(dispatch,),
                     dynamic_prices=prices if provider == "dynamic" else ())
    replan = pilot.plan_once(inputs, config, base.zone,
                             settings=Settings.model_construct(tariff_provider=provider))
    assert bool(replan.plan.charge_intent.holds) is (hours == 1)
    assert judge_replan(replan, config) == []
    holds = () if hours == 1 else ((dispatch.start, dispatch.end),)
    plan = replace(replan.plan, charge_intent=replace(replan.plan.charge_intent, holds=holds))
    assert any(f.rule == 8 and f"expected {hours == 1} locally" in f.message
               for f in judge_replan(replace(replan, plan=plan), config))
