"""Run one ideal inverter on a fixed tariff, without live sources or writes.

Read exact SoC at the start, then replan every real half-hour plus the offset.
Spread each slot's true load
and solar evenly over six steps. Sample intent at each five-minute step start,
so an edge inside a step takes effect at the next step. Request the effective
bank limit, with no current pacing, rounding, or device lag. Stop buying grid
energy at the target, but prevent discharge until the window ends. Both charge
and hold allow passive solar charging even above the target. Export requests
the planned power for each selected slot. The house enforces physical limits
(including connection headroom), with the configured minimum SoC as its floor.
Neither the inverter nor the pilot repairs a plan that misses its target.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from ha_spark.energy import horizon, planner, tariff
from ha_spark.energy.horizon import HorizonGeometry
from ha_spark.energy.models import ChargePlan, PlannerConfig, PlannerInputs
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus
from ha_spark.energy.tariff import TariffSchedule
from tests.sim.house import STEP_MINUTES, Action, Charge, Export, Flows, Hold, SelfUse, step
from tests.sim.scenario import HALF_HOUR, FixedTariff, Scenario, half_hour_starts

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
    if not isinstance(tariff, FixedTariff):
        raise NotImplementedError(f"the pilot does not support {tariff.kind} tariffs yet")
    for feature in ("dispatches", "free_sessions", "axle_event", "ev", "faults"):
        if getattr(scenario, feature):
            raise NotImplementedError(f"the pilot does not support {feature} yet")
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
    p90 = scenario.export_p90_kw
    return replace(
        inputs,
        solar_tomorrow_kwh=sum(solar[i] for i in served),
        predicted_home_load_kwh=sum(load[i] for i in served),
        load_slots=tuple(load[i] for i in slots),
        solar_slots=tuple(solar[i] for i in slots),
        solar_slots_known=(True,) * len(slots),
        export_p90_kw=tuple(p90[i] for i in slots) if p90 is not None else None,
    )


def plan_once(
    inputs: PlannerInputs, config: PlannerConfig, zone: ZoneInfo, *,
    scenario: Scenario | None = None,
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
    try:
        schedule = tariff.fixed_schedule(inputs, config)
        schedule = tariff.apply_import_overlay(schedule, inputs, config)
        plan = planner.compute_plan(inputs, config, schedule)
    except Exception as exc:
        raise PlannerError(now) from exc
    # UTC, so adding time to it counts real minutes across a clock change.
    return Replan(now.astimezone(UTC), zone, inputs, schedule, plan)


def plan_at(scenario: Scenario, config: PlannerConfig, now: datetime, soc_pct: float) -> Replan:
    inputs = PlannerInputs(
        soc=SocMeasurement(
            status=SocStatus.OK, observed_at=now, value=soc_pct, raw_state=str(soc_pct),
            reported_at=now, age_s=0.0, max_age_s=600.0,
        ),
        solar_tomorrow_kwh=0, predicted_home_load_kwh=0,
        # The planner reads dates and times of day from this clock's zone.
        now=now.astimezone(ZoneInfo(scenario.time_zone)),
    )
    return plan_once(inputs, config, ZoneInfo(scenario.time_zone), scenario=scenario)


def action_at(plan: ChargePlan, at: datetime, geometry: HorizonGeometry) -> Action:
    at = at.astimezone(UTC)
    intent = plan.charge_intent
    if plan.soc.ok and plan.effective_limits is not None:
        if (export := intent.export) is not None:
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
    return Hold() if intent.hold_active(at) else SelfUse()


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
    for i, at in enumerate(half_hour_starts(scenario.start, scenario.days, scenario.time_zone)):
        load = scenario.load.truth[i] / STEPS_PER_SLOT
        solar = scenario.solar.truth[i] / STEPS_PER_SLOT
        for j in range(STEPS_PER_SLOT):
            start = at + j * STEP
            if start == scenario.start or j * STEP == offset:
                replan = plan_at(scenario, config, start, soc_pct)
                if inspect is not None:
                    inspect(replan)
                replans.append(replan)
            active = replans[-1]
            geometry = active.inputs.geometry
            assert geometry is not None
            action = action_at(active.plan, start, geometry)
            before = stored
            stored, flows = step(
                battery, before, action, load, solar, min_soc=config.min_soc,
                supply_limit_kw=supply_limit_kw, export_limit_kw=config.dno_export_limit_kw,
            )
            soc_pct = stored / battery.true_capacity_kwh * 100
            steps.append(HouseStep(start, active.at, before, stored, soc_pct, action, flows))
    return Run(scenario, config, tuple(replans), tuple(steps))
