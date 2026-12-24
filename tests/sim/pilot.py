"""Run one ideal inverter without live sources or writes.

Plan at the start, then every real half-hour plus the offset unless a replan is
missed. Check SoC without the product's energy-flow check or fallback charging
schedule. Lost capacity takes its share of stored energy between steps, outside
the step balance; restored capacity adds no energy.
While SoC is untrusted the overnight charge already programmed keeps running to
its old target, and exports and dated windows stop.
Spread each slot's true load and solar evenly over six steps.
Sample intent at each five-minute step start,
so an edge inside a step takes effect at the next step. Request the effective
bank limit, with no current pacing, rounding, or device lag. Stop buying grid
energy at the target, but prevent discharge until the window ends. Both charge
and hold allow passive solar charging even above the target. Export requests
the planned power for each selected slot. The house enforces physical limits
(including connection headroom), with the configured minimum SoC as its floor.
Neither the inverter nor the pilot repairs a plan that misses its target.
The car adds to metered load, not the forecast. Check EV hold every five minutes
instead of every minute. It blocks discharge, even for export, but unlike the
real coarse hold it leaves window charging enabled. It ends with the car's draw;
the add-on waits for several clear readings. Debit session allowances
by metered import, assigning each step to the sessions open at its start.
Dispatches and Axle events keep the zone their readers give them. Prices and
sessions use local time and the planner compares them as instants. A dynamic
price list starts at today's local midnight, and all its future prices are known.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from math import prod
from zoneinfo import ZoneInfo

from ha_spark.config import Settings
from ha_spark.energy import horizon, planner, sources
from ha_spark.energy.axle import AxleApiError, parse_axle_event
from ha_spark.energy.dispatch_evidence import (
    DispatchEvidence,
    draw_confirmed_dispatches,
    partition_dispatches,
)
from ha_spark.energy.horizon import HorizonGeometry
from ha_spark.energy.models import (
    ChargePlan,
    DispatchSlot,
    FreeSession,
    PlannerConfig,
    PlannerInputs,
    PricePoint,
)
from ha_spark.energy.soc_integrity import SocMeasurement, check_soc
from ha_spark.energy.tariff import TariffSchedule
from ha_spark.ha.models import EntityState
from tests.sim.house import (
    STEP_HOURS,
    STEP_MINUTES,
    Action,
    Charge,
    Export,
    Flows,
    Hold,
    SelfUse,
    step,
)
from tests.sim.scenario import (
    HALF_HOUR,
    Fault,
    FixedTariff,
    ForecastError,
    IntelligentTariff,
    ReducedCapacity,
    Scenario,
    SocOffset,
    StatusFault,
    half_hour_starts,
)

STEP = timedelta(minutes=STEP_MINUTES)
STEPS_PER_SLOT = HALF_HOUR // STEP


class PlannerError(RuntimeError):
    def __init__(self, at: datetime) -> None:
        self.at = at
        super().__init__(f"Planning failed at {at.isoformat()}")


@dataclass(frozen=True)
class Replan:
    at: datetime
    zone: ZoneInfo
    inputs: PlannerInputs
    schedule: TariffSchedule
    plan: ChargePlan
    settings: Settings


@dataclass(frozen=True)
class HouseStep:
    at: datetime
    replan_at: datetime
    before_kwh: float
    after_kwh: float
    soc_after_pct: float
    action: Action
    flows: Flows


@dataclass(frozen=True)
class Run:
    scenario: Scenario
    config: PlannerConfig
    replans: tuple[Replan, ...]
    steps: tuple[HouseStep, ...]


def planner_config(scenario: Scenario) -> PlannerConfig:
    settings, battery, tariff = scenario.planner, scenario.battery, scenario.tariff
    return PlannerConfig(
        capacity_kwh=battery.configured_capacity_kwh,
        voltage_v=settings.voltage_v,
        min_soc=settings.min_soc,
        target_cap=settings.target_cap,
        max_current_a=battery.charge_limit_kw * 1000 / settings.voltage_v,
        solar_haircut_k=settings.solar_haircut_k,
        window_start=settings.window_start,
        window_end=settings.window_end,
        battery_discharge_ceiling_kw=battery.discharge_limit_kw,
        dno_export_limit_kw=settings.dno_export_limit_kw,
        supply_max_current_a=settings.supply_max_current_a,
        supply_voltage_v=settings.supply_voltage_v,
        rate_offpeak=tariff.rate_offpeak,
        rate_peak=tariff.rate_peak,
        rate_export=tariff.rate_export,
        buffer_pct=settings.buffer_pct,
        charge_efficiency=battery.charge_efficiency,
        strategy=settings.strategy,
        driver_kind=settings.driver_kind,
    )


def _active_faults(scenario: Scenario, now: datetime) -> tuple[Fault, ...]:
    return tuple(f for f in scenario.faults if f.start <= now < f.end)


def _with_forecasts(
    inputs: PlannerInputs, scenario: Scenario, geometry: HorizonGeometry, zone: ZoneInfo,
) -> PlannerInputs:
    starts = half_hour_starts(scenario.start, scenario.days, scenario.time_zone, include_tail=True)
    by_start = {at: i for i, at in enumerate(starts)}
    try:
        slots = [by_start[at] for at in geometry.slot_starts]
    except KeyError as exc:
        raise PlannerError(inputs.now or geometry.horizon_start) from ValueError(
            f"Horizon slot {exc.args[0].isoformat()} is not a scenario half-hour"
        )
    # A date at the edge of the supplied series can have only partial coverage.
    served = [i for i, at in enumerate(starts) if at.astimezone(zone).date() == geometry.served_day]
    load = scenario.load.forecast if scenario.load.forecast is not None else scenario.load.truth
    solar = scenario.solar.forecast if scenario.solar.forecast is not None else scenario.solar.truth
    assert inputs.now is not None
    faults = _active_faults(scenario, inputs.now)
    missing = any(f.kind == "solar_forecast_missing" for f in faults)
    load_factor = prod(f.multiplier for f in faults
                       if isinstance(f, ForecastError) and f.kind == "load_forecast_wrong")
    solar_factor = prod(f.multiplier for f in faults
                       if isinstance(f, ForecastError) and f.kind == "solar_forecast_wrong")
    p90 = None if missing else scenario.export_p90_kw
    return replace(
        inputs,
        solar_tomorrow_kwh=0.0 if missing else sum(solar[i] for i in served) * solar_factor,
        predicted_home_load_kwh=sum(load[i] for i in served) * load_factor,
        load_slots=tuple(load[i] * load_factor for i in slots),
        solar_slots=(sources._solar_slots({}, geometry.slot_starts, zone) if missing
                     else tuple(solar[i] * solar_factor for i in slots)),
        solar_slots_known=(sources._solar_slots_known({}, geometry.slot_starts, zone) if missing
                           else (True,) * len(slots)),
        export_p90_kw=tuple(p90[i] for i in slots) if p90 is not None else None,
    )


def plan_once(
    inputs: PlannerInputs, config: PlannerConfig, zone: ZoneInfo, *,
    scenario: Scenario | None = None, settings: Settings | None = None,
) -> Replan:
    now = inputs.now
    assert now is not None
    try:
        geometry = horizon.compute_horizon_geometry(
            now, config.window_start, config.window_end, zone,
        )
    except Exception as exc:
        raise PlannerError(now) from exc
    inputs = replace(inputs, geometry=geometry, horizon_start=geometry.horizon_start)
    if scenario is not None:
        inputs = _with_forecasts(inputs, scenario, geometry, zone)
    if settings is None:
        # Construct from defaults without invoking any settings sources.
        settings = Settings.model_construct()
    try:
        schedule = sources.build_schedule(settings, inputs, config)
        plan = planner.compute_plan(inputs, config, schedule)
    except Exception as exc:
        raise PlannerError(now) from exc
    # UTC, so adding time to it counts real minutes across a clock change.
    return Replan(now.astimezone(UTC), zone, inputs, schedule, plan, settings)


def _price_points(scenario: Scenario, now: datetime, zone: ZoneInfo) -> tuple[PricePoint, ...]:
    tariff = scenario.tariff
    if isinstance(tariff, FixedTariff) or tariff.import_prices is None:
        return ()
    limit = now + timedelta(hours=48)
    midnight = now.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
    points: list[PricePoint] = []
    for i, price in enumerate(tariff.import_prices):
        start = scenario.start + i * HALF_HOUR
        end = start + HALF_HOUR
        if isinstance(tariff, IntelligentTariff):
            listed = end > now and start < limit
        else:
            listed = start >= midnight.astimezone(UTC)
        if not listed:
            continue
        points.append(PricePoint(start.astimezone(zone), end.astimezone(zone), price))
    return tuple(points)


def _offset_soc(soc_pct: float, faults: tuple[Fault, ...]) -> float:
    offsets = [f.offset_pct for f in faults if isinstance(f, SocOffset)]
    return min(100.0, max(0.0, soc_pct + sum(offsets))) if offsets else soc_pct


def _read_soc(
    now: datetime, soc_pct: float, faults: tuple[Fault, ...],
    frozen_soc: Mapping[StatusFault, tuple[datetime, float]], settings: Settings,
) -> SocMeasurement:
    reported, value = now, _offset_soc(soc_pct, faults)
    stuck = next((f for f in faults if isinstance(f, StatusFault) and f.kind == "soc_stuck"), None)
    if stuck is not None:
        reported, value = frozen_soc.get(stuck, (reported, value))
    raw = "unavailable" if any(f.kind == "soc_unreadable" for f in faults) else str(value)
    return check_soc(
        EntityState(entity_id="sensor.sim_soc", state=raw, last_reported=reported),
        observed_at=now, max_age=timedelta(minutes=settings.soc_max_report_age_minutes),
        source=EntityState(entity_id="sensor.sim_voltage", state="52", last_reported=now),
    )


def plan_at(
    scenario: Scenario, config: PlannerConfig, now: datetime, soc_pct: float, *,
    session_import_kwh: Mapping[str, float] | None = None,
    frozen_soc: Mapping[StatusFault, tuple[datetime, float]] | None = None,
) -> Replan:
    now = now.astimezone(UTC)
    zone = ZoneInfo(scenario.time_zone)
    local = now.astimezone(zone)
    faults = _active_faults(scenario, now)
    ev, axle, kind = scenario.ev, scenario.axle_event, scenario.tariff.kind
    dispatches_trusted = not any(f.kind == "dispatch_unreadable" for f in faults)
    plugged = ev is not None and ev.start <= now < ev.end
    power = ev.charge_kw if ev is not None and plugged else 0.0
    evidence = DispatchEvidence() if ev is None else DispatchEvidence(
        plug_value="ev connected" if plugged else "ev disconnected", car_power_kw=power,
        ev_status_value="charging" if power > 0 else None,
    )
    # Octopus dispatches reach the planner in UTC, and a Home Assistant entity's in local time.
    dispatch_zone = UTC if kind == "intelligent" else zone
    unrated = tuple(
        DispatchSlot(d.start.astimezone(dispatch_zone), d.end.astimezone(dispatch_zone),
                     d.charge_in_kwh, d.source)
        for d in scenario.dispatches if dispatches_trusted and now < d.end
    )
    dispatches, _ = partition_dispatches(unrated, evidence, local)
    sessions = tuple(s for s in scenario.free_sessions if now < s.end)
    imported = session_import_kwh or {}
    try:
        event = parse_axle_event({
            "start_time": axle.start.isoformat(), "end_time": axle.end.isoformat(),
            "updated_at": axle.updated_at.isoformat(), "import_export": axle.direction,
        } if axle is not None else None, now=now,
            rate_gbp_kwh=axle.rate_gbp_kwh if axle is not None else 1.0)
        event_trusted = True
    except AxleApiError:
        event, event_trusted = None, False
    if axle is not None and any(f.kind == "event_unreadable" for f in faults):
        event, event_trusted = None, False
    settings = Settings.model_construct(
        tariff_provider="octopus_intelligent" if kind == "intelligent" else kind,
        export_event_provider="axle" if axle is not None else "none",
        axle_event_rate_gbp_kwh=axle.rate_gbp_kwh if axle is not None else 1.0,
    )
    inputs = PlannerInputs(
        soc=_read_soc(now, soc_pct, faults, frozen_soc or {}, settings),
        solar_tomorrow_kwh=0, predicted_home_load_kwh=0, now=local,
        dynamic_prices=_price_points(scenario, now, zone),
        unrated_dispatches=unrated, dispatches=dispatches, dispatches_trusted=dispatches_trusted,
        dispatch_purchase_slots=draw_confirmed_dispatches(dispatches, evidence, local),
        dispatch_handover=scenario.dispatch_handover,
        car_plugged_in=plugged, ev_charging=power > 0,
        ev_hold_charging=None if ev is None else power > 0,
        free_sessions=tuple(FreeSession(s.kind, s.session_id, s.start.astimezone(zone),
                                        s.end.astimezone(zone)) for s in sessions),
        free_electricity_trusted=True, happy_hour_trusted=True,
        happy_hour_remaining_kwh={
            s.session_id: max(0.0, s.remaining_kwh - imported.get(s.session_id, 0.0))
            for s in sessions if s.kind == "happy_hour" and s.remaining_kwh is not None
        },
        flexibility_event=event, flexibility_event_trusted=event_trusted,
    )
    return plan_once(inputs, config, zone, scenario=scenario, settings=settings)


def action_at(
    plan: ChargePlan, at: datetime, geometry: HorizonGeometry, *, ev_hold: bool = False,
) -> Action:
    at = at.astimezone(UTC)
    intent = plan.charge_intent
    if plan.soc.ok and plan.effective_limits is not None:
        if not ev_hold and (export := intent.export) is not None:
            for start, power in zip(export.selected_slots, export.slot_export_kw, strict=True):
                start = start.astimezone(UTC)
                if start <= at < start + HALF_HOUR:
                    return Export(power)
        power = plan.effective_limits.banks[0].charge_kw
        for window in intent.daytime_windows:
            if window.start <= at < window.end:
                return Charge(power, window.target_soc_pct)
        if geometry.window_start <= at < geometry.window_end:
            return Charge(power, intent.target_soc_pct)
    return Hold() if ev_hold or intent.hold_active(at) else SelfUse()


def _plan_in_force(
    old: ChargePlan | None, new: ChargePlan, at: datetime, *, handover: bool,
) -> ChargePlan:
    """What the inverter does after a replan: an unreadable source clears and starts nothing."""
    intent = new.charge_intent
    before = old.charge_intent if old is not None else None
    if old is not None and before is not None and old.soc.ok and not new.soc.ok:
        # Nothing is written without a trusted SoC, so the programmed charge stays.
        new = replace(new, soc=old.soc, effective_limits=old.effective_limits)
        intent = replace(intent, soc=before.soc, target_soc_pct=before.target_soc_pct,
                         export=None, export_trusted=True, daytime_windows=(), daytime_trusted=True)
    holds, export, windows = intent.holds, intent.export, intent.daytime_windows
    if not intent.hold_trusted:
        holds = before.holds if before is not None else ()
        if export is not None:
            export = before.export if before is not None else None
        if not handover:
            windows = tuple(w for w in windows
                            if not any(s < w.end and w.start < e for s, e in holds))
    if before is not None:
        if export is None and not intent.export_trusted:
            export = before.export
        if not windows and not intent.daytime_trusted:
            windows = tuple(w for w in before.daytime_windows if w.start <= at < w.end)
    return replace(new, charge_intent=replace(
        intent, holds=holds, export=export, daytime_windows=windows,
    ))


def run(scenario: Scenario, *, inspect: Callable[[Replan], None] | None = None) -> Run:
    config = planner_config(scenario)
    battery = scenario.battery
    stored = battery.starting_kwh
    # Preserve the exact initial reading instead of round-tripping through true capacity.
    soc_pct = battery.starting_soc_pct
    supply_limit_kw = config.supply_max_current_a * config.supply_voltage_v / 1000
    replans: list[Replan] = []
    steps: list[HouseStep] = []
    offset = timedelta(minutes=scenario.replan_offset_min)
    session_import_kwh: dict[str, float] = {}
    frozen_soc: dict[StatusFault, tuple[datetime, float]] = {}
    active_plan: ChargePlan | None = None
    ev = scenario.ev
    counted = tuple(s for s in scenario.free_sessions
                    if s.kind == "happy_hour" and s.remaining_kwh is not None)
    for i, at in enumerate(half_hour_starts(scenario.start, scenario.days, scenario.time_zone)):
        load = scenario.load.truth[i] / STEPS_PER_SLOT
        solar = scenario.solar.truth[i] / STEPS_PER_SLOT
        for j in range(STEPS_PER_SLOT):
            start = at + j * STEP
            faults = _active_faults(scenario, start)
            capacity = min((f.true_capacity_kwh for f in faults if isinstance(f, ReducedCapacity)),
                           default=scenario.battery.true_capacity_kwh)
            if capacity != battery.true_capacity_kwh:
                if capacity < battery.true_capacity_kwh:
                    stored = min(capacity, stored * (capacity / battery.true_capacity_kwh))
                else:
                    soc_pct = stored / capacity * 100
                battery = battery.model_copy(update={"true_capacity_kwh": capacity})
            for fault in faults:
                if isinstance(fault, StatusFault) and fault.kind == "soc_stuck":
                    frozen_soc.setdefault(fault, (start, _offset_soc(soc_pct, faults)))
            if active_plan is None or (j * STEP == offset and not any(
                f.kind == "replan_missed" for f in faults
            )):
                replan = plan_at(scenario, config, start, soc_pct,
                                 session_import_kwh=session_import_kwh, frozen_soc=frozen_soc)
                if inspect is not None:
                    inspect(replan)
                replans.append(replan)
                active_plan = _plan_in_force(active_plan, replan.plan, start,
                                             handover=scenario.dispatch_handover)
            active = replans[-1]
            geometry = active.inputs.geometry
            assert geometry is not None
            ev_kw = ev.charge_kw if ev is not None and ev.start <= start < ev.end else 0.0
            action = action_at(active_plan, start, geometry, ev_hold=ev_kw > 0)
            before = stored
            stored, flows = step(
                battery, before, action, load + ev_kw * STEP_HOURS, solar, min_soc=config.min_soc,
                supply_limit_kw=supply_limit_kw, export_limit_kw=config.dno_export_limit_kw,
            )
            for s in counted:
                if s.start <= start < s.end:
                    session_import_kwh[s.session_id] = (
                        session_import_kwh.get(s.session_id, 0.0) + flows.import_kwh
                    )
            soc_pct = stored / battery.true_capacity_kwh * 100
            steps.append(HouseStep(start, active.at, before, stored, soc_pct, action, flows))
    return Run(scenario, config, tuple(replans), tuple(steps))
