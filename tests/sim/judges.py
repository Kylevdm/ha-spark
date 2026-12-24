"""Judge what the planner promised, without borrowing its sizing arithmetic."""

from collections.abc import Iterator
from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from functools import cache
from math import ceil, isfinite
from types import UnionType
from typing import Literal, Union, get_args, get_origin, get_type_hints

from pydantic import BaseModel

from ha_spark.energy.balancing import BALANCING_INTERVAL
from ha_spark.energy.horizon import HorizonGeometry
from ha_spark.energy.models import ChargePlan, PlannerConfig, PlannerInputs
from ha_spark.energy.plan_view import PlanView
from tests.sim.pilot import STEP, PlannerError, Replan, Run, plan_once, planner_config, run
from tests.sim.scenario import HALF_HOUR, Scenario

EPS = 1e-8
SOLIS_CHARGE_A = 62.5


@dataclass(frozen=True)
class Finding:
    rule: int
    at: datetime
    message: str


@cache
def _members(cls: type) -> dict[str, object]:
    # ChargePlan imports PlanView only for type checking.
    hints = get_type_hints(cls, localns={"PlanView": PlanView})
    if issubclass(cls, BaseModel):
        return {name: hints[name] for name in cls.model_fields}
    assert is_dataclass(cls)
    return {f.name: hints[f.name] for f in fields(cls)}


def _malformed(value: object, hint: object, path: str) -> Iterator[str]:
    origin, args = get_origin(hint), get_args(hint)
    if origin in (UnionType, Union):
        if value is not None or type(None) not in args:
            yield from min((list(_malformed(value, arm, path))
                            for arm in args if arm is not type(None)), key=len)
    elif origin is Literal:
        if value not in args:
            yield f"{path}: {value!r} not in {args!r}"
    elif isinstance(cls := origin or hint, type):
        matches = type(value) in (float, int) if cls is float else isinstance(value, cls)
        if not matches or (cls is int and isinstance(value, bool)):
            yield f"{path}: expected {cls.__name__}, got {type(value).__name__}"
        elif isinstance(value, float) and not isfinite(value):
            yield f"{path}: non-finite {value}"
        elif isinstance(value, datetime) and value.utcoffset() is None:
            yield f"{path}: naive datetime"
        elif isinstance(value, tuple) and args:
            repeated = args[-1] is Ellipsis
            if not repeated and len(value) != len(args):
                yield f"{path}: tuple length {len(value)}, expected {len(args)}"
            else:
                for i, item in enumerate(value):
                    yield from _malformed(item, args[0 if repeated else i], f"{path}[{i}]")
        elif is_dataclass(cls) or issubclass(cls, BaseModel):
            actual_type: type = type(value)
            for name, annotation in _members(actual_type).items():
                yield from _malformed(getattr(value, name), annotation, f"{path}.{name}")
    else:
        raise TypeError(f"Unsupported annotation {hint!r} at {path}")


def _within(value: object, low: float, high: float) -> bool:
    return isinstance(value, (int, float)) and low - EPS <= value <= high + EPS


def _planner_failure(error: PlannerError) -> Finding:
    cause = error.__cause__
    return Finding(1, error.at, f"{type(cause).__name__}: {cause}")


def _clock(replan: Replan, config: PlannerConfig) -> tuple[datetime, datetime, datetime, datetime]:
    at, zone = replan.at, replan.zone
    local = at.astimezone(zone)
    first = at - timedelta(minutes=local.minute % 30, seconds=local.second,
                           microseconds=local.microsecond)

    def wall(day: date, clock: time) -> datetime:
        # Use the first occurrence in a repeat and resolve forward in a gap.
        return datetime.combine(day, clock, zone).replace(fold=0).astimezone(UTC)

    wrap = timedelta(days=config.window_end <= config.window_start)
    days = (local.date() + timedelta(days=i) for i in (-1, 0, 1))
    windows = ((wall(d, config.window_start), wall(d + wrap, config.window_end)) for d in days)
    opening, closing = next((s, e) for s, e in windows if s <= at < e or at < s)
    close_day = closing.astimezone(zone).date()
    end = next(s for i in range(3)
               if (s := wall(close_day + timedelta(days=i), config.window_start)) >= closing)
    return first, opening, closing, end


def _changed(before: object, after: object) -> bool:
    # Datetime equality can hide a different fold in the repeated hour.
    return before != after or repr(before) != repr(after)


def _export_commands(
    replan: Replan, config: PlannerConfig, starts: tuple[datetime, ...], served_day: date,
) -> Iterator[str]:
    inputs, zone = replan.inputs, replan.zone
    export = replan.plan.charge_intent.export
    assert export is not None and inputs.load_slots is not None
    solar = inputs.solar_slots or (0.0,) * len(starts)
    local = tuple(s.astimezone(zone) for s in starts)
    # The served day's sun also flags likely daylight at today's same wall time.
    daylight = {s.time() for s, sun in zip(local, solar, strict=True)
                if s.date() == served_day and sun > 1e-9}
    indices = {s: i for i, s in enumerate(starts)}
    today = replan.at.astimezone(zone).date()
    for slot in export.selected_slots:
        i = indices.get(slot.astimezone(UTC))
        if i is None:
            yield f"export slot {slot} is not a horizon slot"
            continue
        # Reported export can be clipped, but the inverter's command is fixed.
        ceiling = config.battery_discharge_ceiling_kw
        command = ceiling - 2 * inputs.load_slots[i]
        if local[i].date() != today:
            command += 2 * solar[i] * config.solar_haircut_k
        else:
            p90 = inputs.export_p90_kw[i] if inputs.export_p90_kw is not None else None
            if p90 is not None:
                command = max(command, ceiling + p90)
            elif solar[i] > 1e-9 or local[i].time() in daylight:
                yield f"export slot {slot} is in daylight without P90 evidence"
        if command > config.dno_export_limit_kw + EPS:
            yield f"export slot {slot}: discharge command {command:g} kW over DNO limit"


def judge_replan(replan: Replan, config: PlannerConfig) -> list[Finding]:
    at, inputs, plan = replan.at, replan.inputs, replan.plan
    geo, schedule = inputs.geometry, replan.schedule
    out = [Finding(1, at, m) for m in _malformed(plan, ChargePlan, "plan")]
    if geo is not None:
        out.extend(Finding(1, at, m) for m in _malformed(geo, HorizonGeometry, "geometry"))
    if out:
        return out
    intent = plan.charge_intent

    def report(rule: int, message: str) -> None:
        out.append(Finding(rule, at, message))

    def replay(evidence: PlannerInputs = inputs) -> Replan | None:
        try:
            return plan_once(evidence, config, replan.zone, settings=replan.settings)
        except PlannerError as error:
            out.append(_planner_failure(error))
            return None

    if (again := replay()) is not None and _changed(replan, again):
        for field in fields(plan):
            if _changed(getattr(plan, field.name), getattr(again.plan, field.name, None)):
                report(2, f"{field.name} changed on replay")
                break
        else:
            report(2, "geometry or schedule changed on replay")

    purchases = plan.daytime_purchases
    admitted = [p for p in purchases if not p.refused]
    if not inputs.soc.ok:
        if plan.soc.ok or intent.soc.ok or intent.daytime_windows or admitted:
            report(4, f"input SoC {inputs.soc.status}; plan/intent ok={plan.soc.ok}/{intent.soc.ok}"
                   f", {len(intent.daytime_windows)} dated windows, {len(admitted)} admissions")
        other = 100.0 if inputs.soc.value != 100.0 else 0.0
        reading = replace(inputs.soc, value=other, raw_state=str(other))
        if (alternate := replay(replace(inputs, soc=reading))) is not None:
            normalized = replace(alternate.plan, soc=plan.soc, charge_intent=replace(
                alternate.plan.charge_intent, soc=intent.soc,
            ))
            for field in fields(plan):
                if _changed(getattr(plan, field.name), getattr(normalized, field.name)):
                    report(4, f"{field.name} depends on the rejected SoC")
                    break

    if (export := intent.export) is not None:
        event, powers = inputs.flexibility_event, (export.planned_export_kw, *export.slot_export_kw)
        if (not export.selected_slots or len(export.selected_slots) != len(export.slot_export_kw)
                or any(not _within(p, 0, config.dno_export_limit_kw) for p in powers)):
            report(5, f"{export.selected_slots!r}: power {powers!r} vs "
                   f"{config.dno_export_limit_kw:g} kW DNO limit")
        if event is None or event.direction != "export" or any(
            not event.start.astimezone(UTC) <= slot.astimezone(UTC)
            <= event.end.astimezone(UTC) - HALF_HOUR for slot in export.selected_slots
        ):
            report(5, f"slots {export.selected_slots!r} outside export event {event!r}")

    # The refusal flag describes the decision, not whether sizing respected it.
    offers = purchases or inputs.dispatch_purchase_slots or inputs.free_sessions
    if offers and not admitted and (ordinary := replay(replace(
        inputs, dispatch_purchase_slots=(), free_sessions=(),
    ))) is not None:
        for actual_obj, expected_obj, names in (
            (plan, ordinary.plan, ("required_kwh", "target_soc", "planned_cost", "soc_path")),
            (intent, ordinary.plan.charge_intent, ("expected_window_start_soc", "target_soc_pct")),
        ):
            for name in names:
                actual, expected = getattr(actual_obj, name), getattr(expected_obj, name)
                if actual != expected:
                    report(6, f"{name} with refusals: {actual!r}; without offers: {expected!r}")
        if intent.daytime_windows != ordinary.plan.charge_intent.daytime_windows:
            report(6, f"dated windows despite refusals: {intent.daytime_windows!r}")
    else:
        allowed = {(p.start.astimezone(UTC), p.end.astimezone(UTC)) for p in admitted}
        for w in intent.daytime_windows:
            if (w.start.astimezone(UTC), w.end.astimezone(UTC)) not in allowed:
                report(6, f"dated window {w!r} has no admitted purchase")

    owner_kw = config.max_current_a * config.voltage_v / 1000
    bank_kw = owner_kw
    if config.driver_kind == "solis":
        bank_kw = min(bank_kw, SOLIS_CHARGE_A * config.voltage_v / 1000)
    if plan.effective_limits is not None:
        banks = plan.effective_limits.banks
        if len(banks) != 1 or any(
            not _within(b.charge_kw, 0, bank_kw) or not _within(b.bank_charge_kw, 0, owner_kw)
            for b in banks
        ):
            report(7, f"effective banks {banks!r} vs {bank_kw:g} kW effective, "
                   f"{owner_kw:g} kW bank")

    if geo is None:
        report(8, "missing geometry")
        return out
    first, opening, closing, end = _clock(replan, config)
    for name, actual, expected in (
        ("window start", geo.window_start, opening), ("window end", geo.window_end, closing),
        ("horizon end", geo.horizon_end, end), ("intent start", intent.window_start_at, opening),
    ):
        if actual is None or actual.astimezone(UTC) != expected:
            report(8, f"{name} {actual} != {expected}")
    starts = tuple(first + i * HALF_HOUR for i in range(ceil((end - first) / HALF_HOUR)))
    bounds = (geo.horizon_start.astimezone(UTC), geo.horizon_end.astimezone(UTC))
    if tuple(s.astimezone(UTC) for s in geo.slot_starts) != starts or bounds != (first, end):
        report(8, f"slot_starts: expected continuous half-hours from {first} to {end}")
    remaining = (first + HALF_HOUR - at) / HALF_HOUR
    if abs(geo.slot0_remaining_frac - remaining) > EPS:
        report(8, f"slot0_remaining_frac {geo.slot0_remaining_frac} != {remaining}")
    fracs = tuple(max(0.0, (min(s + HALF_HOUR, closing) - max(s, at, opening))
                      / (s + HALF_HOUR - max(s, at))) for s in starts)
    if len(geo.window_fracs) == len(fracs) and any(
        abs(a - b) > EPS for a, b in zip(geo.window_fracs, fracs, strict=True)
    ):
        report(8, f"window_fracs {geo.window_fracs!r} != {fracs!r}")
    view_slots = plan.view.slots if plan.view is not None else None
    if view_slots is not None and tuple(s.start.astimezone(UTC) for s in view_slots) != starts:
        report(8, "view.slots starts differ from the clock")
    if (intent.window_start, intent.window_end) != (config.window_start, config.window_end):
        report(8, f"intent clock {intent.window_start}–{intent.window_end}; "
               f"configured {config.window_start}–{config.window_end}")
    lengths = [len(a) if a is not None else None for a in (
        geo.window_fracs, inputs.load_slots, inputs.solar_slots, inputs.solar_slots_known,
        schedule.prices, schedule.cheap_fracs, plan.slot_prices,
    )] + [len(a) for a in (inputs.export_p90_kw, schedule.export_prices or None, view_slots)
          if a is not None]
    if any(n != len(starts) for n in lengths):
        report(8, f"series lengths {lengths}, expected {len(starts)} slots")
    elif export is not None:
        served_day = closing.astimezone(replan.zone).date()
        for message in _export_commands(replan, config, starts, served_day):
            report(5, message)

    supply_kw = config.supply_max_current_a * config.supply_voltage_v / 1000

    def energy(slot: datetime, load: float, start: datetime, end: datetime) -> float:
        lo, hi = max(slot, at, start.astimezone(UTC)), min(slot + HALF_HOUR, end.astimezone(UTC))
        hours = max(0.0, (hi - lo).total_seconds() / 3600)
        return hours * max(0.0, min(bank_kw, (supply_kw - 2 * load) * config.charge_efficiency))

    loads = inputs.load_slots or ()
    available = sum(energy(s, load, opening, closing)
                    for s, load in zip(starts, loads, strict=False))
    if not _within(plan.required_kwh, 0, available):
        report(7, f"required {plan.required_kwh!r} kWh vs {available:.6f} kWh window capacity")
    totals = [0.0] * len(starts)
    for purchase in admitted:
        (lo, hi), ledger = purchase.slot_range, purchase.slot_energy_kwh
        if not 0 <= lo < hi <= min(len(starts), len(loads)) or len(ledger) != hi - lo:
            report(7, f"purchase range {purchase.slot_range}, ledger {ledger!r}")
            continue
        if abs(purchase.energy_kwh - sum(ledger)) > EPS:
            report(7, f"purchase energy_kwh {purchase.energy_kwh} != ledger sum {sum(ledger)}")
        for i, value in enumerate(ledger, lo):
            totals[i] += value
            maximum = energy(starts[i], loads[i], purchase.start, purchase.end)
            if not _within(value, 0, maximum):
                report(7, f"purchase slot {i}: {value!r} kWh vs {maximum:.6f} kWh capacity")
    for i, (slot, load, total) in enumerate(zip(starts, loads, totals, strict=False)):
        if total and not _within(total, 0, energy(slot, load, slot, slot + HALF_HOUR)):
            report(7, f"combined purchases in slot {i}: {total:.6f} kWh exceeds capacity")

    happy = [(p.start.astimezone(UTC), p.end.astimezone(UTC), p) for p in admitted
             if p.overlay == "happy_hour" and any(
                 s.kind == "happy_hour" and max(s.start.astimezone(UTC), p.start.astimezone(UTC))
                 < min(s.end.astimezone(UTC), p.end.astimezone(UTC)) for s in inputs.free_sessions
             )]
    soc = inputs.soc.value if inputs.soc.ok and inputs.soc.value is not None else 0.0
    low = min(config.min_soc, soc)
    high = config.target_cap
    ref = inputs.balancing_reference_at
    if ref is not None and opening - ref >= BALANCING_INTERVAL:
        high = 100.0
    elif (before := [(s, e, p) for s, e, p in happy if at < e <= opening]) and config.capacity_kwh:
        # Only energy still stored at opening can justify carrying a higher target.
        stored = soc * config.capacity_kwh / 100 - inputs.pre_window_drain_kwh
        floor = low * config.capacity_kwh / 100
        solar = inputs.solar_slots or (0.0,) * len(loads)
        for i, (slot, load, sun) in enumerate(zip(starts, loads, solar, strict=False)):
            start, stop = max(at, slot), min(opening, slot + HALF_HOUR)
            if stop <= start:
                break
            free = sum(max(0.0, (min(stop, e) - max(start, s)) / HALF_HOUR) for s, e, _ in before)
            drain = max(0.0, load - sun * config.solar_haircut_k) * max(
                0.0, (stop - start) / HALF_HOUR - free,
            )
            added = sum(p.slot_energy_kwh[i - p.slot_range[0]] for _, _, p in before
                        if 0 <= i - p.slot_range[0] < len(p.slot_energy_kwh))
            stored = min(config.capacity_kwh, max(floor, stored - drain) + added)
        high = max(high, stored / config.capacity_kwh * 100)
    happy_bounds = {(s, e, p.energy_kwh) for s, e, p in happy}
    targets = [("target_soc", plan.target_soc, high),
               ("target_soc_pct", intent.target_soc_pct, high)]
    for w in intent.daytime_windows:
        is_happy = (w.start.astimezone(UTC), w.end.astimezone(UTC), w.energy_kwh) in happy_bounds
        targets.append(("dated target_soc_pct", w.target_soc_pct,
                        100.0 if is_happy else config.target_cap))
    for name, target, ceiling in targets:
        if not _within(target, low, ceiling):
            report(3, f"{name} {target!r}% outside [{low:.4f}, {ceiling:.4f}]%")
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
    load, solar, ev = case.load, case.solar, case.ev
    eligible = [
        (load.forecast is None or load.forecast[i] == demand)
        and (solar.forecast is None or solar.forecast[i] == sun)
        and sun <= demand and (not sun or config.solar_haircut_k == 1)
        and 2 * demand <= case.battery.discharge_limit_kw
        and not (ev and ev.charge_kw > 0 and slot < ev.end and ev.start < slot + HALF_HOUR)
        for i, (demand, sun) in enumerate(zip(load.truth, solar.truth, strict=True))
        for slot in (case.start + i * HALF_HOUR,)
    ]
    faults = tuple(f for f in case.faults if f.kind != "replan_missed")
    for replan in result.replans:
        if any(f.start <= replan.at < f.end for f in faults):
            continue
        geo, plan = replan.inputs.geometry, replan.plan
        # Ordinary SoC comparisons don't account for exports or buys such as Happy Hour.
        if (geo is None or plan.charge_intent.export
                or any(not p.refused for p in plan.daytime_purchases)):
            continue
        start_index = (replan.at - case.start) // HALF_HOUR
        stop = min(end, next((case.start + j * HALF_HOUR for j in range(start_index, len(eligible))
                              if not eligible[j]), end))
        stop = min(stop, min((f.start for f in faults if replan.at < f.start), default=end))
        # An edge off the five-minute grid has no simultaneous house reading.
        if replan.at < (opening := geo.window_start) <= stop and opening in soc:
            yield SocPoint(replan.at, opening, "start",
                           plan.charge_intent.expected_window_start_soc, soc[opening])
        if replan.at < (closing := geo.window_end) <= stop:
            start_soc = plan.charge_intent.expected_window_start_soc
            if closing in soc:
                target = None if start_soc is None else max(
                    start_soc, plan.charge_intent.target_soc_pct,
                )
                required = None if start_soc is None else (
                    start_soc + plan.required_kwh / config.capacity_kwh * 100
                )
                yield SocPoint(replan.at, closing, "target", target, soc[closing])
                yield SocPoint(replan.at, closing, "required", required, soc[closing])
            path = dict(plan.soc_path)
            # Use the clock for the required points so a missing path cannot pass.
            for at in (geo.window_end, *(s for s in geo.slot_starts if s > geo.window_end)):
                if at > stop or at >= geo.horizon_end:
                    break
                if at in soc:
                    yield SocPoint(replan.at, at, "after", path.get(at), soc[at])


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
