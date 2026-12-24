"""Replayable inputs for invented houses, with truth separate from forecasts."""

from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from math import pi, sin
from random import Random
from typing import Annotated, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Energy = Annotated[float, Field(ge=0, le=1000)]  # kWh
Power = Annotated[float, Field(ge=0, le=100)]  # kW
Percent = Annotated[float, Field(ge=0, le=100)]
Efficiency = Annotated[float, Field(ge=0.01, le=1)]
Price = Annotated[float, Field(ge=-10, le=10)]  # GBP/kWh
HALF_HOUR = timedelta(minutes=30)
# The planner's horizon can run to the window start two local days ahead: 49 real hours
# across the autumn clock change, plus the part slot it starts in.
TAIL_SLOTS = 100


def _utc(value: datetime) -> datetime:
    try:
        return value.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("instant must fit in the UTC calendar") from exc


def _naive(value: time) -> time:
    if value.tzinfo is not None:
        raise ValueError("a daily window time is household wall time, without a zone")
    return value


WallTime = Annotated[time, AfterValidator(_naive)]
Instant = Annotated[AwareDatetime, AfterValidator(_utc)]


def half_hour_starts(
    start: datetime, days: int, time_zone: str, *, include_tail: bool = False
) -> tuple[datetime, ...]:
    """Index real half-hours in UTC, ending at the same local wall time days later."""
    try:
        zone = ZoneInfo(time_zone)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("time_zone must be an IANA zone name") from exc
    if start.utcoffset() is None:
        raise ValueError("start must be timezone-aware")
    first = start.astimezone(UTC)
    local = first.astimezone(zone)
    if local.minute % 30 or local.second or local.microsecond:
        raise ValueError("start must be on a local half-hour boundary")
    wall_end = local.replace(tzinfo=None) + timedelta(days=days)
    # Take the first occurrence of an ambiguous end; a skipped end cannot be represented.
    end = wall_end.replace(tzinfo=zone, fold=0).astimezone(UTC)
    if end.astimezone(zone).replace(tzinfo=None) != wall_end:
        raise ValueError("scenario end falls in a clock gap")
    count, remainder = divmod(end - first, HALF_HOUR)
    if remainder:
        raise ValueError("scenario must span whole real half-hours")
    return tuple(first + i * HALF_HOUR for i in range(count + (TAIL_SLOTS if include_tail else 0)))


class Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, allow_inf_nan=False)


class Battery(Model):
    true_capacity_kwh: float = Field(gt=0, le=1000)
    configured_capacity_kwh: float = Field(gt=0, le=1000)
    starting_soc_pct: Percent
    charge_limit_kw: Power
    discharge_limit_kw: Power
    charge_efficiency: Efficiency
    solar_efficiency: Efficiency = 1.0

    @property
    def starting_kwh(self) -> float:
        # Rounding must not start a full battery above its capacity.
        return min(
            self.true_capacity_kwh, self.true_capacity_kwh * self.starting_soc_pct / 100
        )


class PlannerSettings(Model):
    voltage_v: float = Field(gt=0, le=1000)
    min_soc: Percent
    target_cap: Percent
    solar_haircut_k: float = Field(ge=0, le=1)
    window_start: WallTime
    window_end: WallTime
    dno_export_limit_kw: Power
    supply_max_current_a: float = Field(ge=0, le=1000)
    supply_voltage_v: float = Field(gt=0, le=1000)
    buffer_pct: Percent
    strategy: Literal["deficit", "fill"] = "deficit"
    driver_kind: Literal["solis", "alphaess"] = "solis"

    @model_validator(mode="after")
    def check_soc_range(self) -> Self:
        if self.min_soc >= self.target_cap:
            raise ValueError("min_soc must be less than target_cap")
        return self


class Series(Model):
    truth: tuple[Energy, ...]
    forecast: tuple[Energy, ...] | None = None  # None shares the truth series.


class FixedRates(Model):
    rate_peak: Price
    rate_offpeak: Price
    rate_export: Price


class FixedTariff(FixedRates):
    kind: Literal["fixed"] = "fixed"


class IntelligentTariff(FixedRates):
    kind: Literal["intelligent"] = "intelligent"
    import_prices: tuple[Price, ...] | None = None


class DynamicTariff(FixedRates):  # The two rates are the planner's fallback.
    kind: Literal["dynamic"] = "dynamic"
    import_prices: tuple[Price, ...]


class Window(Model):
    start: Instant
    end: Instant

    @model_validator(mode="after")
    def check_order(self) -> Self:
        if self.end <= self.start:
            raise ValueError("end must be after start")
        return self


class DispatchSlot(Window):
    charge_in_kwh: Energy = 0.0
    source: str = ""


class FreeSession(Window):
    kind: Literal["free_electricity", "happy_hour"]
    session_id: str
    remaining_kwh: Energy | None = None  # Happy Hour allowance; None is unknown, not zero.


class AxleEvent(Window):
    direction: Literal["import", "export"]
    updated_at: Instant
    rate_gbp_kwh: float = Field(ge=0, le=10)  # The setting it stands for can't be negative.


class EV(Window):
    charge_kw: Power = 0.0  # Zero describes a plugged-in car not drawing power.


FaultStatus = Literal[
    "soc_unreadable", "soc_stuck", "solar_forecast_missing",
    "dispatch_unreadable", "event_unreadable", "replan_missed",
]


class StatusFault(Window):
    kind: FaultStatus


class SocOffset(Window):
    kind: Literal["soc_offset"] = "soc_offset"
    offset_pct: float = Field(ge=-100, le=100)


class ForecastError(Window):
    kind: Literal["solar_forecast_wrong", "load_forecast_wrong"]
    multiplier: float = Field(ge=0, le=10)


class ReducedCapacity(Window):
    kind: Literal["true_capacity_below_configured"] = "true_capacity_below_configured"
    true_capacity_kwh: float = Field(gt=0, le=1000)


Fault = Annotated[
    StatusFault | SocOffset | ForecastError | ReducedCapacity, Field(discriminator="kind")
]
Tariff = Annotated[FixedTariff | DynamicTariff | IntelligentTariff, Field(discriminator="kind")]


class Scenario(Model):
    seed: int = Field(ge=-(2**63), lt=2**63)
    start: Instant
    days: int = Field(ge=1, le=7)
    replan_offset_min: int = Field(default=0, ge=0, le=25, multiple_of=5)
    time_zone: str
    battery: Battery
    planner: PlannerSettings
    load: Series
    solar: Series
    tariff: Tariff
    export_p90_kw: tuple[Power | None, ...] | None = None  # Evidence, not an energy forecast.
    dispatches: tuple[DispatchSlot, ...] = ()
    dispatch_handover: bool = False
    free_sessions: tuple[FreeSession, ...] = ()
    axle_event: AxleEvent | None = None
    ev: EV | None = None
    faults: tuple[Fault, ...] = ()

    @model_validator(mode="after")
    def check_series_and_capacity(self) -> Self:
        try:
            count = len(half_hour_starts(self.start, self.days, self.time_zone, include_tail=True))
        except OverflowError as exc:
            raise ValueError("scenario and forecast tail must fit in the calendar") from exc
        for name, series in (("load", self.load), ("solar", self.solar)):
            if len(series.truth) != count or (
                series.forecast is not None and len(series.forecast) != count
            ):
                raise ValueError(f"{name} truth and forecast must cover {count} half-hours")
        prices = None if isinstance(self.tariff, FixedTariff) else self.tariff.import_prices
        for name, values in (("import prices", prices), ("export P90", self.export_p90_kw)):
            if values is not None and len(values) != count:
                raise ValueError(f"{name} must cover {count} half-hours")
        for fault in self.faults:
            if isinstance(fault, ReducedCapacity) and (
                fault.true_capacity_kwh >= self.battery.configured_capacity_kwh
            ):
                raise ValueError("capacity fault must be below configured capacity")
        return self


def _local_hour(at: datetime, zone: ZoneInfo) -> float:
    local = at.astimezone(zone)
    return local.hour + local.minute / 60


def generate(seed: int, *, perfect_forecast: bool = False, hard: bool = False) -> Scenario:
    rng = Random(seed)
    time_zone = "Europe/London"
    # Bias starts towards clock changes so a short hunt exercises both.
    month, day = rng.choice(((3, 29), (7, 1), (10, 25)))
    zone = ZoneInfo(time_zone)
    start = datetime(2026, month, day, tzinfo=zone) + timedelta(days=rng.randint(-1, 1))
    slots = half_hour_starts(start, 1, time_zone, include_tail=True)
    # Size each house so that some plans need no charge, some a part and some hit the cap.
    load_scale = rng.uniform(4, 24) / 48
    solar_peak = rng.choice((0.0, rng.uniform(0.2, 2.5)))
    load, solar = _truth(rng, slots, zone, load_scale, solar_peak)

    def series(truth: tuple[float, ...]) -> Series:
        forecast = None if perfect_forecast else tuple(v * rng.uniform(0.6, 1.4) for v in truth)
        return Series(truth=truth, forecast=forecast)

    capacity = rng.uniform(5, 30)
    window_start, window_end = rng.choice((
        (time(23, 30), time(5, 30)), (time(0, 30), time(4, 30)), (time(1), time(6)),
    ))
    case = Scenario(
        seed=seed, start=start, days=1, time_zone=time_zone,
        battery=Battery(
            configured_capacity_kwh=capacity,
            true_capacity_kwh=capacity * rng.choice((0.7, 0.85, 1.0)),
            starting_soc_pct=rng.uniform(0, 100), charge_limit_kw=rng.uniform(2, 6),
            discharge_limit_kw=rng.uniform(2, 6), charge_efficiency=rng.uniform(0.75, 1),
        ),
        planner=PlannerSettings(
            voltage_v=52, min_soc=rng.uniform(5, 30), target_cap=rng.uniform(75, 100),
            solar_haircut_k=rng.uniform(0.6, 1), window_start=window_start,
            window_end=window_end, dno_export_limit_kw=rng.uniform(1, 6),
            supply_max_current_a=rng.uniform(25, 80), supply_voltage_v=230,
            buffer_pct=rng.choice((0.0, rng.uniform(5, 30))),
            strategy=rng.choice(("deficit", "deficit", "fill")),
        ),
        load=series(load), solar=series(solar),
        tariff=FixedTariff(rate_peak=0.31, rate_offpeak=0.08, rate_export=0.11),
        replan_offset_min=rng.randrange(0, 30, 5),
    )
    return _hard_day(case, rng, zone, load_scale, solar_peak, perfect_forecast) if hard else case


def _truth(
    rng: Random, slots: tuple[datetime, ...], zone: ZoneInfo, load_scale: float, solar_peak: float,
) -> tuple[tuple[float, ...], tuple[float, ...]]:
    return (
        tuple(load_scale * rng.uniform(0.2, 1.8) for _ in slots),
        tuple(solar_peak * rng.uniform(0.3, 1) * max(0.0, sin(pi * (_local_hour(s, zone) - 6) / 12))
              for s in slots),
    )


def _hard_series(
    rng: Random, truth: tuple[float, ...], dates: tuple[date, ...], perfect: bool,
) -> Series:
    if perfect:
        return Series(truth=truth)
    factors = {day: rng.uniform(0.6, 1.5) for day in dict.fromkeys(dates)}
    return Series(truth=truth, forecast=tuple(
        value * rng.uniform(0.6, 1.4) * factors[day]
        for value, day in zip(truth, dates, strict=True)
    ))


def _hard_tariff(rng: Random, clocks: tuple[time, ...], opening: time, closing: time) -> Tariff:
    kind = rng.randrange(3)
    if kind == 0:
        return FixedTariff(rate_peak=.31, rate_offpeak=.08, rate_export=.11)
    if kind == 1:
        prices = tuple(rng.uniform(-.035, .45) for _ in clocks)
        return DynamicTariff(rate_peak=.31, rate_offpeak=.08, rate_export=.11, import_prices=prices)
    # The published list has two rates, here a little below the configured ones.
    published = tuple(
        .07 if (opening <= at < closing if opening < closing else at >= opening or at < closing)
        else .28 for at in clocks
    )
    return IntelligentTariff(rate_peak=.31, rate_offpeak=.08, rate_export=.11,
                             import_prices=rng.choice((None, published)))


def _hard_fault(
    rng: Random, window: Callable[[int, list[int]], Window], battery: Battery,
    dispatch_interiors: list[int], events: list[int],
) -> Fault:
    statuses: tuple[FaultStatus, ...] = (
        "soc_unreadable", "soc_stuck", "solar_forecast_missing",
        "dispatch_unreadable", "event_unreadable", "replan_missed",
    )
    kind = rng.randrange(10)
    while kind == 4 and not events:  # Without an event source there is nothing to lose.
        kind = rng.randrange(10)
    # Let a readable dispatch start first, so an unreadable read can keep its hold.
    near = {3: dispatch_interiors, 4: [i - 1 for i in events if i > 1]}
    candidates = near.get(kind, []) if rng.random() < .5 else []
    span = window(rng.randint(2, 12), candidates)
    start, end = span.start, span.end
    if kind < 6:
        return StatusFault(kind=statuses[kind], start=start, end=end)
    if kind == 6:
        return SocOffset(start=start, end=end, offset_pct=rng.uniform(-25, 25))
    if kind < 9:
        return ForecastError(kind="solar_forecast_wrong" if kind == 7 else "load_forecast_wrong",
                             start=start, end=end, multiplier=rng.choice((.5, 1.5, 2.0)))
    return ReducedCapacity(start=start, end=end, true_capacity_kwh=rng.uniform(.5, .85) * min(
        battery.true_capacity_kwh, battery.configured_capacity_kwh,
    ))


def _hard_day(
    case: Scenario, rng: Random, zone: ZoneInfo, load_scale: float, solar_peak: float,
    perfect: bool,
) -> Scenario:
    days = rng.randint(1, 3)
    midnight = case.start.astimezone(zone)
    while True:
        start = midnight + rng.randrange(48) * HALF_HOUR
        end = start + timedelta(days=days)
        if all(at.utcoffset() == at.replace(fold=1).utcoffset() for at in (start, end)):
            break
    slots = half_hour_starts(start, days, case.time_zone, include_tail=True)
    count = len(slots) - TAIL_SLOTS
    local = tuple(s.astimezone(zone) for s in slots)
    dates = tuple(s.date() for s in local)
    load, solar = _truth(rng, slots, zone, load_scale, solar_peak)

    def window(length: int, candidates: list[int] | None = None) -> Window:
        starts = [i for i in candidates or [] if i + length <= count]
        i = rng.choice(starts) if starts else rng.randrange(count - length + 1)
        return Window(start=slots[i], end=slots[i + length])

    axle = None
    overlap = []
    if rng.random() < .5:
        event = window(rng.randint(2, 4), [i for i, s in enumerate(local[:count])
                                          if 17 <= s.hour < 21])
        axle = AxleEvent(start=event.start, end=event.end, updated_at=slots[0],
                         direction="export", rate_gbp_kwh=rng.uniform(.7, 2))
        overlap = [slots.index(event.start)]
    edges = [i for i, s in enumerate(local[:count]) if s.time() in (
        case.planner.window_start, case.planner.window_end,
    )]
    dispatches = []
    for _ in range(rng.randrange(3)):
        length = rng.randint(1, 4)
        near_window = edges + [i - length for i in edges if i >= length]
        slot = window(length, rng.choice((None, near_window, overlap)))
        dispatches.append(DispatchSlot(start=slot.start, end=slot.end, source="invented",
                                       charge_in_kwh=length * 2))
    ev = None
    if rng.random() < (.85 if dispatches else .35):
        draw = rng.choice(dispatches) if dispatches and rng.random() < .85 else window(4)
        ev = EV(start=draw.start, end=draw.end, charge_kw=rng.choice((3.6, 7.0)))
    sessions = []
    for kind in ("free_electricity", "happy_hour"):
        if rng.random() < .5:
            session = window(rng.randint(1, 4))
            allowance = rng.choice((None, 3.0, 6.0)) if kind == "happy_hour" else None
            sessions.append(FreeSession(kind=kind, session_id=kind, start=session.start,
                                        end=session.end, remaining_kwh=allowance))
    return Scenario(
        seed=case.seed, start=start, days=days, time_zone=case.time_zone,
        replan_offset_min=case.replan_offset_min, battery=case.battery, planner=case.planner,
        load=_hard_series(rng, load, dates, perfect),
        solar=_hard_series(rng, solar, dates, perfect),
        tariff=_hard_tariff(rng, tuple(s.time() for s in local), case.planner.window_start,
                            case.planner.window_end), dispatches=tuple(dispatches), ev=ev,
        dispatch_handover=bool(dispatches) and rng.random() < .5, free_sessions=tuple(sessions),
        axle_event=axle, export_p90_kw=(tuple(2 * v * 1.2 for v in solar)
                                      if rng.random() < .5 else None),
        faults=tuple(_hard_fault(rng, window, case.battery,
                                 [slots.index(d.start) + 1 for d in dispatches
                                  if d.end - d.start > HALF_HOUR], overlap)
                     for _ in range(rng.randrange(3))),
    )
