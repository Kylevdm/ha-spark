"""Judge what the planner promised, without borrowing its sizing arithmetic."""

from collections.abc import Iterator
from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import UTC, datetime, timedelta
from math import isfinite

from pydantic import BaseModel

from ha_spark.energy.balancing import BALANCING_INTERVAL
from ha_spark.energy.models import PlannerConfig
from tests.sim.pilot import STEP, PlannerError, Replan, Run, plan_once, planner_config, run
from tests.sim.scenario import HALF_HOUR, Scenario

EPS = 1e-8


@dataclass(frozen=True)
class Finding:
    rule: int
    at: datetime
    message: str


def _nonfinite(value: object, path: str = "plan") -> Iterator[str]:
    if isinstance(value, float):
        if not isfinite(value):
            yield f"{path} = {value}"
    elif value is None or isinstance(value, (str, int, datetime, timedelta)):
        return
    elif is_dataclass(value) and not isinstance(value, type):
        for field in fields(value):
            item = getattr(value, field.name)
            name = f"{path}.{field.name}"
            if item is None and field.type in (float, "float"):
                yield f"{name} = None, expected a number"
            yield from _nonfinite(item, name)
    elif isinstance(value, BaseModel):
        yield from _nonfinite(dict(value), path)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _nonfinite(key, f"{path} key")
            yield from _nonfinite(item, f"{path}[{key!r}]")
    elif isinstance(value, (tuple, list)):
        for i, item in enumerate(value):
            yield from _nonfinite(item, f"{path}[{i}]")


def _within(value: object, low: float, high: float) -> bool:
    return isinstance(value, (int, float)) and low - EPS <= value <= high + EPS


def _planner_failure(error: PlannerError) -> Finding:
    cause = error.__cause__
    return Finding(1, error.at, f"{type(cause).__name__}: {cause}")


def judge_replan(replan: Replan, config: PlannerConfig) -> list[Finding]:
    at, inputs, plan = replan.at, replan.inputs, replan.plan
    intent, geo, schedule = plan.charge_intent, inputs.geometry, replan.schedule
    out = [Finding(1, at, message) for message in _nonfinite(plan)]

    def report(rule: int, message: str) -> None:
        out.append(Finding(rule, at, message))

    def replay(strip: bool = False) -> Replan | None:
        evidence = inputs
        if strip:
            evidence = replace(inputs, dispatch_purchase_slots=(), free_sessions=())
        try:
            return plan_once(evidence, config, replan.zone)
        except PlannerError as error:
            out.append(_planner_failure(error))
            return None

    again = replay() if not out else None
    if again is not None and again != replan:
        for field in fields(plan):
            before, after = getattr(plan, field.name), getattr(again.plan, field.name)
            if before != after:
                report(2, f"{field.name}: {before!r} != {after!r} on replay")
                break
        else:
            report(2, "input geometry or schedule changed on replay")

    # Admission is a planner decision; use its ledger only to grant the exception.
    purchases = plan.daytime_purchases
    admitted = [p for p in purchases if not p.refused]
    balance_due = (geo is not None and inputs.balancing_reference_at is not None
                   and geo.window_start - inputs.balancing_reference_at >= BALANCING_INTERVAL)
    low = min(config.min_soc, inputs.soc_now)
    high = 100.0 if balance_due or any(p.overlay == "happy_hour" for p in admitted) else (
        config.target_cap
    )
    for target in (plan.target_soc, intent.target_soc_pct,
                   *(w.target_soc_pct for w in intent.daytime_windows)):
        if not _within(target, low, high):
            report(3, f"target {target!r}% outside [{low:.4f}, {high:.4f}]%")
    if not inputs.soc.ok and (plan.soc.ok or intent.soc.ok or intent.daytime_windows or admitted):
        report(4, f"input SoC {inputs.soc.status}; plan/intent ok={plan.soc.ok}/{intent.soc.ok}, "
               f"{len(intent.daytime_windows)} dated windows, {len(admitted)} admissions")

    if (export := intent.export) is not None:
        event = inputs.flexibility_event
        powers = (export.planned_export_kw, *export.slot_export_kw)
        if (not export.selected_slots or len(export.selected_slots) != len(export.slot_export_kw)
                or any(not _within(p, 0, config.dno_export_limit_kw) for p in powers)):
            report(5, f"{export.selected_slots!r}: power {powers!r} vs "
                   f"{config.dno_export_limit_kw:g} kW DNO limit")
        if event is None or event.direction != "export" or any(
            not event.start.astimezone(UTC) <= slot.astimezone(UTC)
            <= event.end.astimezone(UTC) - HALF_HOUR
            for slot in export.selected_slots
        ):
            report(5, f"slots {export.selected_slots!r} outside export event {event!r}")

    # The refusal flag describes the decision, not whether sizing respected it.
    offers = purchases or inputs.dispatch_purchase_slots or inputs.free_sessions
    if offers and not admitted and (ordinary := replay(strip=True)) is not None:
        for name in ("required_kwh", "target_soc", "planned_cost", "soc_path"):
            actual, expected = getattr(plan, name), getattr(ordinary.plan, name)
            if actual != expected:
                report(6, f"{name} with refusals: {actual!r}; without offers: {expected!r}")
        if intent.daytime_windows != ordinary.plan.charge_intent.daytime_windows:
            report(6, f"dated windows despite refusals: {intent.daytime_windows!r}")
    else:
        # Also catches a window nothing was offered for.
        allowed = {(p.start, p.end) for p in admitted}
        for window in intent.daytime_windows:
            if (window.start, window.end) not in allowed:
                report(6, f"dated window {window!r} has no admitted purchase")

    bank_kw = config.max_current_a * config.voltage_v / 1000
    if plan.effective_limits is not None:
        banks = plan.effective_limits.banks
        if len(banks) != 1 or any(
            not _within(p, 0, bank_kw) for b in banks for p in (b.charge_kw, b.bank_charge_kw)
        ):
            report(7, f"effective banks {banks!r} vs {bank_kw:g} kW configured")

    if geo is None:
        report(8, "missing geometry")
        return out
    starts = tuple(s.astimezone(UTC) for s in geo.slot_starts)
    local = at.astimezone(replan.zone)
    first = at - timedelta(minutes=local.minute % 30, seconds=local.second,
                           microseconds=local.microsecond)
    end = geo.horizon_end.astimezone(UTC)
    if (not starts or starts[0] != first or geo.horizon_start != first
            or not starts[-1] < end <= starts[-1] + HALF_HOUR
            or any(b - a != HALF_HOUR for a, b in zip(starts, starts[1:], strict=False))):
        report(8, f"{len(starts)} slots from {starts[:1]} to {starts[-1:]}, now {at}, end {end}; "
               "expected continuous half-hours")

    # Resolve the configured wall times on the household calendar, not by adding 24 UTC hours.
    def wall(offset: int, *, close: bool = False) -> datetime:
        clock = config.window_end if close else config.window_start
        return datetime.combine(local.date() + timedelta(days=offset), clock)

    def absolute(naive: datetime) -> datetime:
        return naive.replace(tzinfo=replan.zone, fold=0).astimezone(UTC)

    wrap = int(config.window_end <= config.window_start)
    day = next(i for i in (-1, 0, 1) if at < absolute(wall(i))
               or absolute(wall(i)) <= at < absolute(wall(i + wrap, close=True)))
    opening, closing = wall(day), wall(day + wrap, close=True)
    following = next(wall(i) for i in range(day + 1, day + 4)
                     if absolute(wall(i)) >= absolute(closing))
    for name, actual, expected_wall in (
        ("window start", geo.window_start, opening), ("window end", geo.window_end, closing),
        ("horizon end", end, following), ("intent start", intent.window_start_at, opening),
    ):
        expected = absolute(expected_wall)
        if expected.astimezone(replan.zone).replace(tzinfo=None) == expected_wall:
            if actual != expected:
                report(8, f"{name} {actual} != {expected} ({expected_wall} local)")
    if (intent.window_start, intent.window_end) != (config.window_start, config.window_end):
        report(8, f"intent clock {intent.window_start}–{intent.window_end}; "
               f"configured {config.window_start}–{config.window_end}")
    arrays = (geo.window_fracs, inputs.load_slots, inputs.solar_slots, inputs.solar_slots_known,
              schedule.prices, schedule.cheap_fracs, plan.slot_prices)
    lengths = [len(a) if a is not None else None for a in arrays]
    optional = (inputs.export_p90_kw, schedule.export_prices or None,
                plan.view.slots if plan.view is not None else None)
    lengths.extend(len(a) for a in optional if a is not None)
    if any(n != len(starts) for n in lengths):
        report(8, f"series lengths {lengths}, expected {len(starts)} slots")
    if any(len(bounds) != 2 for bounds in intent.holds):
        report(8, f"malformed hold bounds {intent.holds!r}")
    for point in plan.soc_path:
        if len(point) != 2 or not isinstance(point[1], (int, float)):
            report(1, f"malformed SoC path point {point!r}")

    supply_kw = config.supply_max_current_a * config.supply_voltage_v / 1000

    def energy(slot: datetime, load: float, start: datetime, end: datetime) -> float:
        hours = max(0.0, (min(slot + HALF_HOUR, end.astimezone(UTC))
                          - max(slot, at, start.astimezone(UTC))).total_seconds() / 3600)
        return hours * max(0.0, min(bank_kw, (supply_kw - 2 * load) * config.charge_efficiency))

    loads = inputs.load_slots or ()
    available = sum(energy(s, load, absolute(opening), absolute(closing))
                    for s, load in zip(starts, loads, strict=False))
    if not _within(plan.required_kwh, 0, available):
        report(7, f"required {plan.required_kwh!r} kWh vs {available:.6f} kWh window capacity")
    for purchase in admitted:
        if len(purchase.slot_range) != 2:
            report(7, f"invalid purchase slot range {purchase.slot_range!r}")
            continue
        lo, hi = purchase.slot_range
        ledger = purchase.slot_energy_kwh
        if not 0 <= lo < hi <= min(len(starts), len(loads)) or len(ledger) != hi - lo:
            report(7, f"purchase range {purchase.slot_range}, ledger {ledger!r}")
            continue
        for i, value in enumerate(ledger, lo):
            maximum = energy(starts[i], loads[i], purchase.start, purchase.end)
            if not _within(value, 0, maximum):
                report(7, f"purchase slot {i}: {value!r} kWh vs {maximum:.6f} kWh capacity")
    return out


@dataclass(frozen=True)
class SocPoint:
    replan_at: datetime
    at: datetime
    edge: str
    expected: float | None
    actual: float


def soc_points(result: Run) -> Iterator[SocPoint]:
    case, config = result.scenario, result.config
    if case.battery.true_capacity_kwh != config.capacity_kwh or not result.steps:
        return
    soc = {s.at + STEP: s.soc_after_pct for s in result.steps}
    soc[case.start] = case.battery.starting_soc_pct
    end = result.steps[-1].at + STEP
    load, solar = case.load, case.solar
    eligible = [
        (load.forecast is None or load.forecast[i] == demand)
        and (solar.forecast is None or solar.forecast[i] == sun)
        and sun <= demand and (not sun or config.solar_haircut_k == 1)
        and 2 * demand <= case.battery.discharge_limit_kw
        for i, (demand, sun) in enumerate(zip(load.truth, solar.truth, strict=True))
    ]
    for i, replan in enumerate(result.replans):
        geo, plan = replan.inputs.geometry, replan.plan
        if (geo is None or plan.charge_intent.export
                or any(not p.refused for p in plan.daytime_purchases)):
            continue
        start_index = (replan.at - case.start) // HALF_HOUR
        stop = next((case.start + j * HALF_HOUR for j in range(start_index, len(eligible))
                     if not eligible[j]), end)
        stop = min(stop, end)

        def sample(at: datetime) -> float:
            # The pilot samples edges at the next five-minute tick.
            return soc[at + (case.start - at) % STEP]

        if replan.at < geo.window_start <= stop:
            yield SocPoint(replan.at, geo.window_start, "start",
                           plan.charge_intent.expected_window_start_soc, sample(geo.window_start))
        if (replan.at < geo.window_end <= stop and
                (i + 1 == len(result.replans) or result.replans[i + 1].at >= geo.window_end)):
            path = {point[0]: point[1] for point in plan.soc_path if len(point) == 2}
            # Use the clock for the required points so a missing path cannot pass.
            for at in (geo.window_end, *(s for s in geo.slot_starts if s > geo.window_end)):
                if at > stop:
                    break
                yield SocPoint(replan.at, at, "after", path.get(at), sample(at))


def judge_soc(result: Run) -> list[Finding]:
    return [Finding(9, p.replan_at, f"{p.edge} {p.at}: "
                    f"expected {p.expected!r}%, house {p.actual:.6f}%")
            for p in soc_points(result) if not _within(p.expected, p.actual - 1, p.actual + 1)]


class _InvalidPlan(Exception):
    pass


def judge(scenario: Scenario) -> list[Finding]:
    config = planner_config(scenario)
    findings: list[Finding] = []

    def inspect(replan: Replan) -> None:
        new = judge_replan(replan, config)
        findings.extend(new)
        # Don't give malformed actions or clock geometry to the house.
        if any(f.rule in (1, 3, 4, 5, 7, 8) for f in new):
            raise _InvalidPlan

    try:
        result = run(scenario, inspect=inspect)
    except PlannerError as error:
        findings.append(_planner_failure(error))
    except _InvalidPlan:
        pass
    else:
        findings.extend(judge_soc(result))
    return findings
