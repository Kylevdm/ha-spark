"""The deterministic charge planner — pure functions, no I/O.

v1 model (daily energy balance, used when no per-slot forecast is available):

    effective_solar = served_day_solar * haircut_k
    cheap_covered   = home-load energy during daytime dispatch slots (cheap grid)
    deficit         = max(0, home_load - effective_solar - cheap_covered)
    usable_now      = capacity * (soc_now - min_soc) / 100
    usable_at_window= usable_now - pre_window_drain   (load before the window opens)
    buffered        = deficit * (1 + buffer_pct / 100)
    required        = clamp(buffered - usable_at_window, 0,
                            min(room_to_cap, window_charge_limit))
    purchase        = required / charge_efficiency   (AC kWh bought)

``window_charge_limit`` is what the charge window can add within effective limits
(only the rest of the window once it has started).

``compute_plan`` turns ``required``/``purchase`` into a ``target_soc`` and emits
a ``ChargeIntent``; per-inverter charge mechanics (e.g. amps sizing for Solis)
are the adapter's job, not the planner's.

With ``strategy="fill"`` the sizing instead charges to the target cap every
night (``required = battery_room``) — optimal once the export rate exceeds
off-peak; the carried-over surplus is an asset the cost projection does not
model.

v2 model (per-slot horizon, when ``inputs.load_slots`` is set): geometry locates
half-hour slots and the running-or-next charge window. Slots inside the fixed
window, or overlapping an Octopus dispatch, are "cheap"; the battery only needs
to cover the *expensive* slots' net load (load - solar).

Pre-window outflow P includes expensive net load before the window, selected
exports before it. Legacy inputs also carry their separate pre-window drain.
The reach-charge-window reservation traces P but is never funded by charging.
Explicit geometry sizes charging from E_ws = max(min(0, usable_now), usable_now - P)
— a battery below its reserve does not discharge, so the gap stays negative —
against the larger of post-window reservations and the buffered post-window
deficit. Its target is the SoC to reach at the window end, not the observed SoC
plus a purchase that would ignore the evening drain. Legacy inputs keep their
original numbers; the daily-balance fallback above is unchanged. Both models
also project a two-rate cost (off-peak/peak) with and without the battery.

Each slot's forecast power is full-slot (kWh x 2); energy totals carry only the
remaining part of a part-elapsed slot 0, while the DNO/supply/export-capacity
checks compare full-slot power (#400).

Events on explicit current-slot horizons use one suffix planner. Events before
window end can spend only the battery energy already present; events before
window start initially protect all house load through the window, without a
solar or dispatch discount. Only bounded, strictly profitable post-event
buy-back can spend that protection. Events outside the horizon are skipped.

Daytime dispatch slots are expressed as ``holds`` on the ``ChargeIntent``, so
the battery holds (doesn't discharge) while cheap grid covers the house.

A daytime purchase is a named charge towards the target cap, with evidence,
price and reason. The import-price overlay supplies free session candidates
(Free Electricity or Happy Hour, within its session allowance). Explicit dynamic
prices below the overnight price and a started dispatch half-hour with trusted
car-draw evidence can also buy. Purchases respect effective limits and the
major-load reserve; the next overnight purchase shrinks by what was bought,
not by an anticipated session. A purchase inside an EV or dispatch hold on a
coarse-hold inverter such as Solis remains a refused diagnostic: no energy,
cost or SoC benefit, no smaller overnight purchase and no dated charge window.
Admitted purchases can produce a dated charge device intent; only the gated
native Solis integration actuates it. Plan surfaces show purchase reasons and
refusals, never a purchase saving figure.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from typing import NamedTuple

from pydantic import ValidationError

from ha_spark.energy.balancing import BALANCING_INTERVAL
from ha_spark.energy.horizon import HorizonGeometry
from ha_spark.energy.models import (
    FULL_SPEED_HOURS,
    ChargeIntent,
    ChargePlan,
    DatedChargeWindow,
    DaytimePurchase,
    ExportIntent,
    ExportSkip,
    FlexibilityEvent,
    FreeSession,
    PlannerConfig,
    PlannerInputs,
    Reservation,
    align,
)
from ha_spark.energy.plan_view import SocPoint, build_plan_view
from ha_spark.energy.tariff import (
    TariffSchedule,
    _axle_export_slot_flags,
    _controlled_windows,
    _hold_slot_names,
    _negative_price_slots,
    _slot_overlap,
)
from ha_spark.energy.topology import (
    FIXED_EXPORT_CEILING_REFUSAL,
    FIXED_EXPORT_COMMAND_A,
    BankLimits,
    ConnectionLimits,
    EffectiveLimits,
    InverterAllocation,
    LegacyTopology,
    MajorLoad,
    MajorLoadObservation,
    Topology,
    charge_capacity_kw,
    driver_capabilities,
    effective_limits,
    is_running,
    legacy_topology,
    major_load_reserve_kw,
    reserve_advisory,
    split_bank_allocation,
    validate_charge_capacity,
)

V2L_NEEDED_KWH = 1.0

LIMITS_UNAVAILABLE_REASON = (
    "Planning limits are unavailable: the limit settings are outside the supported range."
)


class _PlanningLimits(NamedTuple):
    """The single bank and connection used by every sizing and export check."""

    bank: BankLimits
    connection: ConnectionLimits
    fixed_export_refused: bool
    hardware_id: str


def _planning_limits(topology: Topology, limits: EffectiveLimits) -> _PlanningLimits:
    if len(topology.banks) != 1 or len(topology.connections) != 1:
        raise ValueError("unsupported_planning_topology")
    if limits != effective_limits(topology):
        raise ValueError("inconsistent_planning_limits")
    bank = topology.banks[0]
    bank_limits = limits.banks[0]
    commands = [FIXED_EXPORT_COMMAND_A[i.driver_kind] for i in topology.inverters]
    refused = any(
        command is not None and command > limit.discharge_a
        for command, limit in zip(commands, limits.inverters, strict=True)
    )
    # Legacy exact-kW discharge is a planning ceiling, not an owner-entered
    # DC amp ceiling. Never round-trip it through the live battery voltage.
    if not isinstance(topology, LegacyTopology):
        refused |= sum(command or 0 for command in commands) > min(
            bank.discharge_limit_a, sum(i.discharge_a for i in limits.inverters)
        )
    hardware_id = (
        bank.id if bank.charge_limit_a < sum(i.charge_a for i in limits.inverters)
        else limits.inverters[0].id
    )
    return _PlanningLimits(bank_limits, limits.connections[0], refused, hardware_id)


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _clock(t: datetime, inputs: PlannerInputs) -> str:
    """``HH:MM`` of ``t`` on the household clock (geometry instants are UTC)."""
    if inputs.now is not None and t.tzinfo is not None:
        t = t.astimezone(inputs.now.tzinfo)
    return t.strftime("%H:%M")


def _post_window_first(geometry: HorizonGeometry) -> int:
    """First slot after the running-or-next window; a part-covered last slot counts as after."""
    first = geometry.window_slot_range[1]
    if first and 0 < geometry.window_fracs[first - 1] < 1:
        first -= 1
    return first


def _slot0_remaining(geometry: HorizonGeometry | None) -> float:
    """Fraction of horizon slot 0 still to come (#400).

    Only slot 0 can be part-elapsed (the horizon starts at the current
    half-hour); a legacy input's geometry keeps the whole slot. Energy totals
    carry this fraction of slot 0, while power-based safety checks (DNO,
    supply, export capacity) compare the full slot instead.
    """
    return geometry.slot0_remaining_frac if geometry is not None else 1.0


def _slot_hours(geometry: HorizonGeometry | None, index: int) -> float:
    """Hours of horizon slot ``index`` still to come (see ``_slot0_remaining``)."""
    return 0.5 * (_slot0_remaining(geometry) if index == 0 else 1.0)


def _pre_window_share(geometry: HorizonGeometry | None, index: int) -> float:
    """Fraction of slot ``index``'s part still to come that falls before the
    window opens: the pre-window half of a slot the window starts inside."""
    if geometry is None:
        return 0.0
    end = geometry.slot_starts[index] + timedelta(minutes=30)
    hours = _slot_hours(geometry, index)
    before = (geometry.window_start - (end - timedelta(hours=hours))).total_seconds() / 3600.0
    return min(1.0, max(0.0, before / hours))


def _hours_left(start: datetime, now: datetime | None) -> float:
    """Hours of the half-hour slot at ``start`` still to come at ``now``.

    For a pre-horizon slot (a same-day export before tonight's window), which
    the horizon geometry does not cover, the time left is read off the clock.
    """
    if now is None:
        return 0.5
    return max(
        0.0, min(0.5, (start + timedelta(minutes=30) - now).total_seconds() / 3600.0)
    )


def _slot_reservation(
    inputs: PlannerInputs,
    cfg: PlannerConfig,
    schedule: TariffSchedule,
    net: list[float],
) -> Reservation:
    """Build the tracer reservation for the slot-model horizon.

    The reservation ends at the first cheap slot after the current expensive
    run. If no later cheap slot is represented, the horizon end is the hard
    target. This makes the existing fixed schedule (cheap window first,
    expensive daytime afterward) reserve exactly its expensive-slot need.
    """
    fracs = schedule.cheap_fracs
    geometry = inputs.geometry_for(cfg)
    first = geometry.window_slot_range[0] if geometry is not None else 0
    first_expensive = next(
        (i for i in range(first, len(fracs)) if fracs[i] < 1.0 - 1e-9),
        None,
    )
    if first_expensive is None:
        target_slot = len(net)
    else:
        target_slot = next(
            (
                i
                for i in range(first_expensive + 1, len(fracs))
                if fracs[i] > 1e-9
            ),
            len(net),
        )

    expensive_need = sum(
        (1.0 - fraction) * energy
        for fraction, energy in zip(fracs[first:target_slot], net[first:target_slot], strict=True)
    )
    buffered_need = expensive_need * (1.0 + cfg.buffer_pct / 100.0)
    usable_capacity = max(0.0, cfg.capacity_kwh * (cfg.target_cap - cfg.min_soc) / 100.0)
    energy = min(buffered_need, usable_capacity)
    shortfall = max(0.0, buffered_need - energy)

    target_time = None
    target_label = f"slot {target_slot}"
    if geometry is not None:
        target_time = (
            geometry.slot_starts[target_slot] if target_slot < len(net) else geometry.horizon_end
        )
        target_label = (
            _clock(target_time, inputs) if target_slot < len(net) else "the horizon end"
        )

    if expensive_need <= 1e-9:
        reason = "No expensive forecast load needs to be carried to the next cheap slot."
    elif target_slot < len(net):
        reason = (
            f"Reserving {energy:.2f} kWh to cover forecast house load until the "
            f"{target_label} cheap slot."
        )
    else:
        reason = (
            f"Reserving {energy:.2f} kWh to cover forecast house load through the "
            "planning horizon because no later cheap slot appears in the horizon."
        )
    if shortfall > 1e-9:
        reason = (
            f"{reason[:-1]} The reservation is capped at usable battery capacity, "
            f"leaving a {shortfall:.2f} kWh forecast shortfall."
        )

    return Reservation(
        name="reach-next-cheap-slot",
        target_slot=target_slot,
        energy_kwh=energy,
        obligation_kind="reach-next-cheap-slot",
        reason=reason,
        target_time=target_time,
    )


def _slot_charge_capacity(
    inputs: PlannerInputs, cfg: PlannerConfig, limits: _PlanningLimits, efficiency: float,
    index: int, loads: tuple[MajorLoad, ...],
    observations: tuple[MajorLoadObservation, ...], *, without_reserve: bool = False,
) -> float:
    """The shared overnight/daytime stored-power ceiling, including the reserve."""
    geometry = inputs.geometry_for(cfg)
    evidence = {observation.load_id: observation for observation in observations}
    running: dict[str, float] = {}
    for major in loads:
        observation = evidence.get(major.id)
        if (major.power_entity is not None and observation is not None and inputs.now is not None
                and is_running(major, observation.reading_kw, observation.reported_at, inputs.now)):
            assert observation.reading_kw is not None
            running[major.id] = observation.reading_kw
    slot_start = (
        geometry.slot_starts[index] if geometry is not None
        else inputs.horizon_start + timedelta(minutes=30 * index)
        if inputs.horizon_start is not None else None
    )
    expected = {
        major.id for major in loads if major.dispatch_driven
        and slot_start is not None
        and any(_overlaps(slot_start, slot_start + timedelta(minutes=30),
                          (dispatch.start, dispatch.end)) for dispatch in inputs.dispatches)
    }
    active_kw = sum(
        running[major.id] if major.id in running else major.effective_demand_kw
        for major in loads if major.id in running or major.id in expected
    )

    def excluded(major: MajorLoad) -> bool:
        return major.id in running or major.id in expected

    reserve_kw = 0.0 if without_reserve else major_load_reserve_kw(loads, exclude=excluded)
    assert inputs.load_slots is not None
    return charge_capacity_kw(
        limits.bank, limits.connection, charge_efficiency=efficiency,
        base_load_kw=inputs.load_slots[index] * 2, active_major_loads_kw=active_kw,
        reserve_kw=reserve_kw,
    )


def _with_timezone(now: datetime, zone: tzinfo | None) -> datetime:
    """Read a naive clock on the caller's horizon zone without shifting it."""
    return now.replace(tzinfo=zone) if now.tzinfo is None else now


def _window_charge_limit(
    inputs: PlannerInputs, cfg: PlannerConfig, limits: _PlanningLimits, efficiency: float,
    loads: tuple[MajorLoad, ...] = (),
    observations: tuple[MajorLoadObservation, ...] = (),
    *,
    without_reserve: bool = False,
) -> tuple[float, str]:
    """Stored DC kWh within effective limits, counting only the remaining window."""
    geometry = inputs.geometry_for(cfg)
    binding_id = limits.hardware_id
    validate_charge_capacity(limits.bank, limits.connection, charge_efficiency=efficiency)
    if inputs.load_slots is not None:
        energy = 0.0
        for i, _load in enumerate(inputs.load_slots):
            if geometry is not None:
                start = max(geometry.slot_starts[i], geometry.window_start)
                if inputs.now is not None:
                    now = _with_timezone(
                        inputs.now, inputs.horizon_start.tzinfo if inputs.horizon_start else UTC,
                    )
                    start = max(start, now.astimezone(UTC))
                end = min(
                    geometry.slot_starts[i] + timedelta(minutes=30), geometry.window_end
                )
                hours = max(0.0, (end - start).total_seconds() / 3600.0)
            else:
                hours = max(0.0, min(0.5, cfg.window_hours - i * 0.5))
            if hours <= 0:
                continue
            capacity = _slot_charge_capacity(
                inputs, cfg, limits, efficiency, i, loads, observations,
                without_reserve=without_reserve,
            )
            if capacity < min(limits.bank.charge_kw, limits.bank.bank_charge_kw) - 1e-9:
                binding_id = limits.connection.id
            energy += capacity * hours
        return energy, binding_id
    # No per-slot load: retain the daily model's DC power × remaining hours.
    hours = cfg.window_hours
    if inputs.now is not None and inputs.horizon_start is not None:
        elapsed = (inputs.now - inputs.horizon_start).total_seconds() / 3600.0
        if 0.0 <= elapsed <= hours:
            hours -= elapsed
    return max(0.0, limits.bank.charge_kw * hours), binding_id


def _remaining_window_hours(inputs: PlannerInputs, cfg: PlannerConfig) -> float:
    """Hours the commanded current is sized over: the driver's ``solis_current_a``
    relation. The full window before it opens, what is left of it once the plan
    is made inside it (see ``_window_charge_limit``'s remaining-hours rule)."""
    geometry = inputs.geometry_for(cfg)
    if geometry is not None and inputs.now is not None:
        now = _with_timezone(inputs.now, geometry.horizon_start.tzinfo)
        if geometry.window_start < now < geometry.window_end:
            return max(0.0, (geometry.window_end - now).total_seconds() / 3600.0)
    return cfg.window_hours


def _overlaps(
    start: datetime, end: datetime, window: tuple[datetime, datetime]
) -> bool:
    return start < window[1] and window[0] < end


class _EventSlot(NamedTuple):
    """One complete paid-event slot offered for export."""

    start: datetime
    solar_kw: float
    load_kw: float
    # Hours of the slot left to export: under 0.5 for the slot in progress.
    hours: float = 0.5
    # A skip reason that rules the slot out before any other check.
    refused: str | None = None


class _Reserve(NamedTuple):
    """The post-event reservation an event may spend when buying it back pays (#207)."""

    # What the battery holds of the reservation, above ``min_soc``.
    energy: float
    event_rate: float
    efficiency: float
    # The worst import price over the slots a shortfall of this many kWh lands in.
    price_for: Callable[[float], float]

    def buy_back(self, shortfall: float) -> float:
        """GBP/kWh to buy ``shortfall`` back, after round-trip losses."""
        return self.price_for(shortfall) / self.efficiency

    def funds(self, shortfall: float) -> bool:
        return shortfall <= self.energy + 1e-9 and self.event_rate > self.buy_back(shortfall)

    def funding(self, spent: float) -> str:
        return (
            f"Funded {spent:.2f} kWh from the post-event reserve: "
            f"£{self.event_rate:.2f} event vs £{self.buy_back(spent):.2f} buy-back."
        )


_EXPORT_FUNDING_SKIP_REASON = (
    "Skipped paid slot: funding it would consume reserved house or post-event energy."
)
_EXPORT_LATER_UNAVAILABLE_SKIP_REASON = (
    "Skipped paid slot: a later slot is unavailable, so one timed window cannot cover it."
)


def _slot_export_kw(slot: _EventSlot, limits: _PlanningLimits) -> float:
    unconstrained_export_kw = max(
        0.0, limits.bank.discharge_kw + slot.solar_kw - slot.load_kw
    )
    return min(limits.connection.site_export_kw, unconstrained_export_kw)


def _export_soc_needed(
    slots: list[_EventSlot],
    selected: list[tuple[_EventSlot, float]],
    skips: tuple[ExportSkip, ...],
    house_energy_by_start: dict[datetime, float],
    buffered_post_energy: float,
    cfg: PlannerConfig,
    limits: _PlanningLimits,
) -> tuple[float | None, datetime | None]:
    """Return the SoC needed at the counted suffix start, when funding was skipped."""
    if not any(skip.reason == _EXPORT_FUNDING_SKIP_REASON for skip in skips):
        return None, None

    selected_power = {slot.start: power for slot, power in selected}
    skip_reason_by_start = {skip.start: skip.reason for skip in skips}
    counted_reverse: list[_EventSlot] = []
    funding_in_suffix = False
    for slot in reversed(slots):
        if slot.start in selected_power:
            counted_reverse.append(slot)
            continue
        reason = skip_reason_by_start.get(slot.start)
        if reason == _EXPORT_FUNDING_SKIP_REASON:
            funding_in_suffix = True
            counted_reverse.append(slot)
        elif reason == _EXPORT_LATER_UNAVAILABLE_SKIP_REASON and funding_in_suffix:
            counted_reverse.append(slot)
        else:
            # A DNO, supply, hold, daylight, or capacity refusal ends the
            # suffix. Slots before it cannot be added by more battery energy.
            break
    if not funding_in_suffix or not counted_reverse or cfg.capacity_kwh <= 0:
        return None, None
    counted_slots = list(reversed(counted_reverse))
    counted_export_energy = sum(
        (selected_power[slot.start] if slot.start in selected_power
         else _slot_export_kw(slot, limits))
        * slot.hours
        for slot in counted_slots
    )
    counted_house_energy = sum(house_energy_by_start[slot.start] for slot in counted_slots)
    needed_pct = cfg.min_soc + 100.0 * (
        counted_house_energy + counted_export_energy + buffered_post_energy
    ) / cfg.capacity_kwh
    return needed_pct, counted_slots[0].start


_EXPORT_LIMIT_REFUSAL = (
    "Skipped paid slot: the fixed discharge command would exceed "
    "the DNO or supply limit."
)


def _select_export_suffix(
    slots: list[_EventSlot],
    available: float,
    schedule: TariffSchedule,
    limits: _PlanningLimits,
    reserve: _Reserve | None = None,
) -> tuple[list[tuple[_EventSlot, float]], tuple[ExportSkip, ...], float]:
    """Walk an event's complete slots backwards and keep one fundable suffix.

    ``slots`` is in time order, and ``available`` is the battery energy left for
    export once house load and the post-event reservation are protected. A slot
    ``available`` can't fund may spend the ``reserve`` when buying it back costs
    less than the event pays. Returns the selected slots with their export
    power, then the skips, both in time order, then the reserve spent.
    """
    selected: list[tuple[_EventSlot, float]] = []
    skips: list[ExportSkip] = []
    contiguous = True
    spent = 0.0
    for slot in reversed(slots):
        start = slot.start
        end = start + timedelta(minutes=30)
        unconstrained_export_kw = max(
            0.0, limits.bank.discharge_kw + slot.solar_kw - slot.load_kw
        )
        export_kw = _slot_export_kw(slot, limits)
        held = any(_overlaps(start, end, window) for window in schedule.controlled_windows)
        # House load is already reserved across the entire event, even for a
        # skipped slot. Selecting this slot only consumes export energy.
        energy = export_kw * slot.hours
        if slot.refused is not None:
            contiguous = False
            skips.append(ExportSkip(start, slot.refused))
        elif held:
            contiguous = False
            skips.append(
                ExportSkip(start, "Skipped paid slot: it overlaps an Octopus dispatch hold.")
            )
        elif unconstrained_export_kw > limits.connection.site_export_kw + 1e-9:
            contiguous = False
            skips.append(
                ExportSkip(
                    start,
                    _EXPORT_LIMIT_REFUSAL,
                )
            )
        elif limits.fixed_export_refused:
            contiguous = False
            skips.append(ExportSkip(start, f"Skipped paid slot: {FIXED_EXPORT_CEILING_REFUSAL}."))
        elif export_kw <= 1e-9:
            contiguous = False
            skips.append(
                ExportSkip(
                    start,
                    "Skipped paid slot: forecast house load leaves no export capacity.",
                )
            )
        elif not contiguous:
            skips.append(
                ExportSkip(
                    start,
                    _EXPORT_LATER_UNAVAILABLE_SKIP_REASON,
                )
            )
        elif energy > available + 1e-9 and not (
            reserve is not None and reserve.funds(spent + energy - available)
        ):
            contiguous = False
            skips.append(
                ExportSkip(start, _EXPORT_FUNDING_SKIP_REASON)
            )
        else:
            selected.append((slot, export_kw))
            drawn = min(energy, available)
            available -= drawn
            spent += energy - drawn
    selected.reverse()
    return selected, tuple(reversed(skips)), spent


def _export_intent(
    event: FlexibilityEvent,
    limits: _PlanningLimits,
    window_start: datetime,
    selected: list[tuple[_EventSlot, float]],
) -> ExportIntent:
    starts = tuple(slot.start for slot, _ in selected)
    powers = tuple(power for _, power in selected)
    return ExportIntent(
        event_identity=event.identity,
        window_start=window_start,
        window_end=starts[-1] + timedelta(minutes=30),
        planned_export_kw=min(powers),
        dno_export_limit_kw=limits.connection.site_export_kw,
        selected_slots=starts,
        slot_export_kw=powers,
    )


_DAYLIGHT_REFUSAL = (
    "Skipped paid slot: for a same-day slot in daylight the fixed discharge command "
    "isn't checked against the DNO limit, even with today's solar forecast."
)


def _event_export_plan(
    inputs: PlannerInputs,
    cfg: PlannerConfig,
    schedule: TariffSchedule,
    net: list[float],
    charge_limit: float,
    pre_window_outflow: float,
    limits: _PlanningLimits,
) -> tuple[
    ExportIntent | None,
    tuple[Reservation, ...],
    tuple[ExportSkip, ...],
    str | None,
    float | None,
    datetime | None,
    bool,
]:
    """Reserve and select one contiguous, fully fundable Axle export suffix.

    Work backwards from the event end.  That preserves the energy needed from
    the event end to the next cheap slot before admitting an export slot, and a
    suffix maps directly to an inverter's single timed-discharge window.

    The post-event reservation funds a slot only when buying the shortfall back
    costs less than the event pays (#207); the funding value then says so.
    The last value says whether ``charge_limit`` (what the charge window can
    add), not the target cap, limited the energy for the event (#208).
    """
    event = inputs.flexibility_event
    if event is None or event.direction != "export" or inputs.horizon_start is None:
        return None, (), (), None, None, None, False
    geometry = inputs.geometry_for(cfg)
    assert geometry is not None
    event_slots: list[int] = []
    for i, start in enumerate(geometry.slot_starts):
        end = start + timedelta(minutes=30)
        if event.start <= start and end <= event.end:
            event_slots.append(i)
    if not event_slots:
        return None, (), (
            ExportSkip(
                event.start,
                "Skipped paid event: it contains no complete slot in the planning horizon.",
            ),
        ), None, None, None, False

    solar_slots = inputs.solar_slots or (0.0,) * len(net)
    today_slots: set[int] = set()
    served_daylight: set[tuple[int, int]] = set()
    if inputs.geometry is not None and inputs.now is not None:
        for i, start in enumerate(geometry.slot_starts):
            local = start.astimezone(inputs.now.tzinfo)
            if local.date() == inputs.now.date():
                today_slots.add(i)
            if local.date() == geometry.served_day and solar_slots[i] > 1e-9:
                served_daylight.add((local.hour, local.minute))
        # Today's solar never funds an event: protect the house without its
        # discount, including the load before and after the paid slots.
        net = list(net)
        for i in today_slots:
            if inputs.load_slots is not None:
                net[i] = inputs.load_slots[i] * (_slot0_remaining(geometry) if i == 0 else 1.0)

    daylight_slots: set[int] = set()
    if inputs.now is not None:
        for i in today_slots:
            local = geometry.slot_starts[i].astimezone(inputs.now.tzinfo)
            if solar_slots[i] > 1e-9 or (local.hour, local.minute) in served_daylight:
                daylight_slots.add(i)

    # Funding before window end: charging that has not happened cannot fund
    # an event. Legacy window-start horizons retain the overlap-only rule.
    charge_window_conflict = any(geometry.window_fracs[i] > 0 for i in event_slots)
    battery_funded = charge_window_conflict or (
        inputs.geometry is not None
        and geometry.slot_starts[event_slots[0]] < geometry.window_end
    )
    pre_window_event = inputs.geometry is not None and event.end <= geometry.window_start
    if pre_window_event and inputs.load_slots is not None:
        # Strict pre-window protection: no solar or cheap-grid discount, even
        # for a dispatch between the event and the window. Only the bounded,
        # strictly profitable reserve buy-back below may spend this obligation.
        net = [load * _slot_hours(geometry, i) * 2 for i, load in enumerate(inputs.load_slots)]
    usable_capacity = max(0.0, cfg.capacity_kwh * (cfg.target_cap - cfg.min_soc) / 100.0)
    charge_capped = False
    if battery_funded:
        usable_capacity = max(
            0.0, cfg.capacity_kwh * (inputs.soc_now - cfg.min_soc) / 100.0
        )
    else:
        # The window can't always fill to the cap: 62.5 A for six hours adds
        # less than a deep battery's room below the cap.
        # Below the reserve the charge fills the gap before it can fund an
        # export (#1113); legacy callers keep the floor at the reserve.
        held = cfg.capacity_kwh * (inputs.soc_now - cfg.min_soc) / 100.0
        gap = min(0.0, held) if inputs.geometry is not None else 0.0
        reachable = max(0.0, max(gap, held - pre_window_outflow) + charge_limit)
        charge_capped = reachable < usable_capacity - 1e-9
        usable_capacity = min(usable_capacity, reachable)

    # The named post-event reservation is computed first and spent to deliver
    # an event only when buying it back pays (#207).  Like the existing
    # reservation, it carries the planner safety buffer.
    after_event = event_slots[-1] + 1
    target_slot = (
        geometry.window_slot_range[0] if pre_window_event else next(
            (i for i in range(after_event, len(net)) if schedule.cheap_fracs[i] > 1e-9),
            len(net),
        )
    )
    post_needs = [
        net[i] if pre_window_event else (1.0 - schedule.cheap_fracs[i]) * net[i]
        for i in range(after_event, target_slot)
    ]
    # A window covering no slot (both ends in a DST gap) leaves target_slot
    # before the event: there is no straddled slot to add.
    if pre_window_event and after_event <= target_slot < len(net):
        post_needs.append(_pre_window_share(geometry, target_slot) * net[target_slot])
    post_need = sum(post_needs)
    buffered_post_energy = post_need * (1.0 + cfg.buffer_pct / 100.0)
    post_energy = (
        buffered_post_energy if pre_window_event else min(buffered_post_energy, usable_capacity)
    )

    def shortfall_price(shortfall: float) -> float:
        # The battery serves the slots after the event in order and runs dry at
        # the end of the stretch, so a shortfall is bought in its last slots.
        worst = 0.0
        for i, need in reversed(list(enumerate(post_needs, start=after_event))):
            if need <= 1e-9:
                continue
            worst = max(worst, schedule.prices[i])
            shortfall -= need
            if shortfall <= 1e-9:
                break
        return worst

    # House energy from the end of overnight cheap coverage through the event
    # is also a concrete obligation. Without it, a plan can look funded on
    # paper yet spend the event reservation serving daytime load — including
    # an event slot skipped for lack of export funding — before export starts.
    window_end_slot = _post_window_first(geometry)
    pre_event_start = (
        0 if inputs.geometry is not None and battery_funded
        else min(window_end_slot, event_slots[0])
    )
    pre_event_house_energy = sum(
        net[i] if pre_window_event else (1.0 - schedule.cheap_fracs[i]) * net[i]
        for i in range(pre_event_start, event_slots[0])
    )
    # Cheap grid never serves a slot while it is being exported: preserve its
    # whole forecast house load even when the event overlaps the charge window.
    event_house_energy = sum(net[i] for i in event_slots)
    house_through_event_energy = pre_event_house_energy + event_house_energy
    available = max(0.0, usable_capacity - post_energy - house_through_event_energy)
    reserve = _Reserve(
        energy=min(post_energy, max(0.0, usable_capacity - house_through_event_energy)),
        event_rate=event.rate_gbp_kwh,
        efficiency=cfg.charge_efficiency if cfg.charge_efficiency > 0 else 1.0,
        price_for=shortfall_price,
    )
    # P90 bounds the fixed command without load credit or a slot-0 fraction.
    # It never enters solar_kw, funding, or selected export power.
    refusals = {i: _DAYLIGHT_REFUSAL for i in daylight_slots}
    if inputs.export_p90_kw is not None:
        for i in today_slots:
            # A horizon the evidence doesn't align with gives no evidence.
            p90 = inputs.export_p90_kw[i] if i < len(inputs.export_p90_kw) else None
            if p90 is not None:
                if limits.bank.discharge_kw + p90 > limits.connection.site_export_kw + 1e-9:
                    refusals[i] = _EXPORT_LIMIT_REFUSAL
                else:
                    refusals.pop(i, None)
    slots = [
        _EventSlot(
            geometry.slot_starts[i],
            0.0 if i in today_slots else solar_slots[i] * cfg.solar_haircut_k * 2,
            inputs.load_slots[i] * 2 if inputs.load_slots is not None else 0.0,
            _slot_hours(geometry, i),
            refused=refusals.get(i),
        )
        for i in event_slots
    ]
    selected, skips, spent = _select_export_suffix(slots, available, schedule, limits, reserve)
    house_energy_by_start = {
        slot.start: net[i] for slot, i in zip(slots, event_slots, strict=True)
    }
    needed_pct, needed_at = _export_soc_needed(
        slots, selected, skips, house_energy_by_start, buffered_post_energy, cfg, limits
    )
    if not selected:
        return None, (), skips, None, needed_pct, needed_at, charge_capped

    post_energy -= spent
    target_time = (
        geometry.slot_starts[target_slot] if target_slot < len(net) else geometry.horizon_end
    )
    reason = (
        f"Reserving {post_energy:.2f} kWh after the Axle event to cover forecast house "
        f"load until the {_clock(target_time, inputs)} cheap slot."
        if target_slot < len(net)
        else (
            f"Reserving {post_energy:.2f} kWh after the Axle event through "
            "the planning horizon."
        )
    )
    if spent > 1e-9:
        reason += f" The other {spent:.2f} kWh funds the paid export and is bought back."
    post = Reservation(
        name="reach-next-cheap-slot",
        target_slot=target_slot,
        energy_kwh=post_energy,
        obligation_kind="reach-next-cheap-slot",
        reason=reason,
        target_time=target_time,
    )

    window_start = selected[0][0].start
    if inputs.geometry is not None and window_start == slots[0].start:
        # Kept armed start: dropping an elapsed slot must not rewrite the
        # resident window. Align to the first complete event slot in real time.
        half_hour = timedelta(minutes=30)
        window_start -= ((window_start - event.start.astimezone(UTC)) // half_hour) * half_hour
    export = _export_intent(event, limits, window_start, selected)
    event_energy = house_through_event_energy + sum(power * slot.hours for slot, power in selected)
    event_reservation = Reservation(
        name="axle-export-event",
        target_slot=event_slots[slots.index(selected[-1][0])] + 1,
        energy_kwh=event_energy,
        obligation_kind="axle-export-event",
        reason=(
            f"Reserving {event_energy:.2f} kWh for forecast house load before and during "
            "paid Axle export from "
            f"{_clock(export.window_start, inputs)} "
            f"to {_clock(export.window_end, inputs)}, while protecting house load."
        ),
        target_time=export.window_end,
    )
    funding = reserve.funding(spent) if spent > 1e-9 else None
    return (
        export,
        (event_reservation, post),
        skips,
        funding,
        needed_pct,
        needed_at,
        charge_capped,
    )


def _run_out_at(
    geometry: HorizonGeometry, net: list[float], schedule: TariffSchedule,
    export: ExportIntent | None, energy: float, *, before_window: bool,
) -> datetime | None:
    """Walk the forecast drain up to the window, or from its end to the horizon."""
    exported = (
        dict(zip(export.selected_slots, export.slot_export_kw, strict=True)) if export else {}
    )
    slot = timedelta(minutes=30)
    now = geometry.horizon_start + slot * (1 - geometry.slot0_remaining_frac)
    first = 0 if before_window else _post_window_first(geometry)
    stop = min(geometry.window_slot_range[0] + 1, len(net)) if before_window else len(net)
    for i in range(first, stop):
        start = geometry.slot_starts[i]
        lo, hi = max(start, now), start + slot
        if before_window:
            end = min(hi, geometry.window_start)
            begin = lo
        else:
            end = min(hi, geometry.horizon_end)
            begin = max(lo, geometry.window_end)
        if begin >= end:
            continue
        share = (end - begin) / (hi - lo)
        # As in _soc_path, an export slot drains all of the house load too.
        drain = (share if start in exported else min(share, 1 - schedule.cheap_fracs[i])) * net[i]
        drain += exported.get(start, 0.0) * (end - begin).total_seconds() / 3600
        if energy < drain:
            return begin + (end - begin) * (max(0.0, energy) / drain) if drain else begin
        energy -= drain
    return None


def _soc_path(
    geometry: HorizonGeometry,
    net: list[float],
    schedule: TariffSchedule,
    export: ExportIntent | None,
    target_soc: float,
    cfg: PlannerConfig,
    daytime_purchases: tuple[DaytimePurchase, ...] = (),
    *, keep_gap: bool = True,
) -> tuple[tuple[datetime, float], ...]:
    """Expected SoC at each slot start from the window end, if the plan holds.

    Starts at ``target_soc`` when the window closes, then drains each slot's
    uncovered house load, or all of it plus the export in a selected export
    slot. A battery below ``min_soc`` does not discharge; one above it stops
    there.
    """
    exported = (
        {
            start: power * _slot_hours(geometry, geometry.slot_starts.index(start))
            for start, power in
            zip(export.selected_slots, export.slot_export_kw, strict=True)
            if start in geometry.slot_starts
        }
        if export is not None
        else {}
    )
    path: list[tuple[datetime, float]] = []
    soc = target_soc
    ceiling = max(cfg.target_cap, soc)
    happy_hour_slots = {i for p in daytime_purchases if p.overlay == "happy_hour" and not p.refused
                        for i in range(*p.slot_range)}
    first = _post_window_first(geometry)
    for i in range(first, len(net)):
        start = geometry.slot_starts[i]
        path.append((geometry.window_end if geometry.window_fracs[i] > 0 else start, soc))
        drain = (
            net[i] + exported[start]
            if start in exported
            else (1.0 - schedule.cheap_fracs[i]) * net[i]
        )
        # A battery below the reserve does not discharge; one above it stops
        # there, so the drain never lifts a low reading up to the reserve.
        floor = min(cfg.min_soc, soc) if keep_gap else cfg.min_soc
        soc = max(floor, soc - drain / cfg.capacity_kwh * 100.0)
        added = _daytime_slot_energy(daytime_purchases, i)
        if i in happy_hour_slots:
            ceiling = 100.0
        soc = min(ceiling, soc + added / cfg.capacity_kwh * 100.0)
    return tuple(path)


def _soc_series(
    plan: ChargePlan,
    inputs: PlannerInputs,
    cfg: PlannerConfig,
    schedule: TariffSchedule,
    net: list[float],
) -> tuple[SocPoint, ...]:
    """View-only forecast through the window, then after it.

    All arithmetic is on absolute instants. ``net`` already carries the solar
    haircut and slot-0 remainder used for sizing; ``required_kwh`` is stored
    energy, so charging efficiency must not be applied a second time.
    """
    geometry = inputs.geometry_for(cfg)
    if (not plan.soc.ok or geometry is None or cfg.capacity_kwh <= 0
            or geometry.horizon_start.tzinfo is None):
        return ()
    # Explicit geometry keeps stored energy above the cap and below the
    # reserve in the forecast; legacy callers keep the original clamps.
    explicit = inputs.geometry is not None
    now = (inputs.now or geometry.horizon_start).astimezone(UTC)
    window_start = geometry.window_start.astimezone(UTC)
    window_end = geometry.window_end.astimezone(UTC)
    charge_start = max(now, window_start)
    charge_seconds = max(0.0, (window_end - charge_start).total_seconds())
    admitted = tuple(p for p in plan.daytime_purchases if not p.refused)
    # The view must carry any above-cap energy into and out of the overnight
    # window. This ceiling is not an overnight charging target.
    before_happy_hours = {i: p for p in admitted
                          if p.overlay == "happy_hour" and p.end <= window_start
                          for i in range(*p.slot_range)}
    before_ceiling = 100.0 if before_happy_hours else cfg.target_cap
    balancing = plan.charge_intent.balancing
    after_ceiling = (100.0 if balancing or any(p.overlay == "happy_hour" for p in admitted)
                     else cfg.target_cap)
    path = {at.astimezone(UTC): value for at, value in plan.soc_path}
    times = {now, *(at.astimezone(UTC) for at in geometry.slot_starts if at > now),
             *(at for at in (window_start, window_end) if at > now),
             *(at for p in admitted for at in (p.start, p.end) if at > now)}
    if not path:
        times = {at for at in times if at <= window_end}
    exported = dict(zip(
        plan.charge_intent.export.selected_slots, plan.charge_intent.export.slot_export_kw,
        strict=True,
    )) if plan.charge_intent.export else {}
    soc = inputs.soc_now
    points = [SocPoint(now, soc)]
    previous = now
    for at in sorted(times - {now}):
        if at <= window_end:
            drain = 0.0
            for i, start in enumerate(geometry.slot_starts[:len(net)]):
                lo = max(start.astimezone(UTC), now)
                hi = start.astimezone(UTC) + timedelta(minutes=30)
                before_end = min(hi, window_start)
                before_seconds = max(0.0, (before_end - lo).total_seconds())
                before_load = min(_pre_window_share(geometry, i),
                                  1.0 - schedule.cheap_fracs[i]) * net[i]
                before_export = exported.get(start, 0.0) * _slot_hours(geometry, i) \
                    if start < window_start else 0.0
                overlap = max(0.0, (min(at, before_end) - max(previous, lo)).total_seconds())
                if (hour := before_happy_hours.get(i)) is not None:
                    # Net load already excludes the session's share. Spread
                    # the remaining drain only outside the Happy Hour.
                    a, b = max(lo, hour.start), min(before_end, hour.end)
                    before_seconds -= max(0.0, (b - a).total_seconds())
                    overlap -= max(0.0, (min(at, b) - max(previous, a)).total_seconds())
                if before_seconds > 0:
                    drain += (before_load + before_export) * overlap / before_seconds
                inside_start, inside_end = max(lo, window_start), min(hi, window_end)
                inside_seconds = max(0.0, (inside_end - inside_start).total_seconds())
                overlap = max(0.0, (min(at, inside_end)
                                   - max(previous, inside_start)).total_seconds())
                if inside_seconds > 0:
                    # Uncovered load after the window closes is not due yet.
                    after_share = max(0.0, (hi - max(lo, window_end)).total_seconds()) \
                        / max(1.0, (hi - lo).total_seconds())
                    after_load = min(after_share, 1.0 - schedule.cheap_fracs[i]) * net[i]
                    inside_load = max(0.0, (1.0 - schedule.cheap_fracs[i]) * net[i]
                                      - before_load - after_load)
                    if start >= window_start and start in exported:
                        inside_load = (net[i] + exported[start] * _slot_hours(geometry, i)) \
                            * inside_seconds / max(1.0, (hi - lo).total_seconds())
                    drain += inside_load * overlap / inside_seconds
            # Legacy inputs can carry a pre-window drain outside the slots.
            lead = (window_start - now).total_seconds()
            if inputs.pre_window_drain_kwh and lead > 0:
                drain += inputs.pre_window_drain_kwh * max(0.0, (
                    min(at, window_start) - previous).total_seconds()) / lead
            seconds = max(0.0, (min(at, window_end)
                                - max(previous, charge_start)).total_seconds())
            added = plan.required_kwh * seconds / charge_seconds if charge_seconds else 0.0
            for p in admitted:
                for i in range(*p.slot_range):
                    lo = max(p.start, geometry.slot_starts[i])
                    hi = min(p.end, geometry.slot_starts[i] + timedelta(minutes=30))
                    seconds = max(0.0, (hi - lo).total_seconds())
                    overlap = max(0.0, (min(at, hi) - max(previous, lo)).total_seconds())
                    if seconds > 0:
                        added += _daytime_slot_energy((p,), i) * overlap / seconds
            # Stored energy above the cap is real: only the physical full
            # bound limits an explicit forecast (#1112).
            ceiling = (100.0 if explicit or (balancing and at > window_start)
                       else before_ceiling)
            soc = min(ceiling, max(min(soc, cfg.min_soc),
                                  soc + (added - drain) / cfg.capacity_kwh * 100))
        elif admitted:
            # Partial session bounds may fall between the slot-start ledger's
            # points. Integrate those intervals too, without discharging inside
            # the session or applying charging losses a second time.
            drain = added = 0.0
            for i, start in enumerate(geometry.slot_starts):
                lo = max(start, now, window_end)
                hi = start + timedelta(minutes=30)
                seconds = max(0.0, (hi - lo).total_seconds())
                overlap = max(0.0, (min(at, hi) - max(previous, lo)).total_seconds())
                covered_seconds = covered_overlap = 0.0
                for p in admitted:
                    if not p.slot_range[0] <= i < p.slot_range[1]:
                        continue
                    a, b = max(lo, p.start), min(hi, p.end)
                    duration = max(0.0, (b - a).total_seconds())
                    part = max(0.0, (min(at, b) - max(previous, a)).total_seconds())
                    covered_seconds += duration
                    covered_overlap += part
                    if duration > 0:
                        added += _daytime_slot_energy((p,), i) * part / duration
                if seconds > covered_seconds:
                    drain += ((1 - schedule.cheap_fracs[i]) * net[i]
                              * (overlap - covered_overlap) / (seconds - covered_seconds))
                if seconds > 0:
                    drain += exported.get(start, 0.0) * overlap / 3600
            # As before the window: a battery below the reserve does not
            # discharge, and stored energy above the cap is kept (#1112, #1113).
            floor = min(soc, cfg.min_soc) if explicit else cfg.min_soc
            ceiling = 100.0 if explicit else after_ceiling
            soc = min(ceiling, max(floor,
                                   soc + (added - drain) / cfg.capacity_kwh * 100))
        # Never feed the forecast back into soc_path. At matching
        # instants that ledger is authoritative, including the window end.
        soc = path.get(at, soc)
        points.append(SocPoint(at, soc))
        previous = at
    return tuple(points)


_IMPORT_LABELS = {"free_electricity": "Free Electricity", "happy_hour": "Happy Hour"}


def _coarse_hold(topology: Topology | None, cfg: PlannerConfig) -> bool:
    """Whether an effective planned inverter refuses a charge while it holds."""
    if topology is None or not topology.inverters:
        # No planned inverter to ask: fall back to the configured driver
        # rather than assuming a hold never blocks a charge.
        return driver_capabilities(cfg.driver_kind).coarse_hold
    return any(driver_capabilities(inverter.driver_kind).coarse_hold
               for inverter in topology.inverters)


def _dispatch_purchase_flags(
    inputs: PlannerInputs, geometry: HorizonGeometry,
) -> tuple[bool, ...]:
    """Slots overlapping the current started half-hour of draw proof.

    The planner re-clips the supplied proof as a seam defence: a caller cannot
    turn a long dispatch into a long purchase by passing its whole interval.
    """
    now = (inputs.now or geometry.horizon_start).astimezone(UTC)
    half_hour_end = now.replace(
        minute=0 if now.minute < 30 else 30, second=0, microsecond=0
    ) + timedelta(minutes=30)
    flags = [False] * len(geometry.slot_starts)
    for dispatch in inputs.dispatch_purchase_slots:
        start = align(dispatch.start, geometry.horizon_start).astimezone(UTC)
        end = align(dispatch.end, geometry.horizon_start).astimezone(UTC)
        if not start <= now < end:
            continue
        start, end = max(start, now), min(end, half_hour_end)
        if start >= end:
            continue
        for i, share in enumerate(_slot_overlap(geometry, start, end)):
            if share > 0:
                flags[i] = True
    return tuple(flags)


def _run_amount(
    energy: float, cap: float, capacities: list[float], budget: float = float("inf"),
) -> float:
    """The smallest of target headroom, allowance budget and charge capacity."""
    return min(max(0.0, cap - energy), budget, sum(capacities))


def _delivered_amounts(amount: float, capacities: list[float]) -> tuple[float, ...]:
    """Spread one run's stored energy across its slots, never exceeding a slot."""
    left = amount
    delivered: list[float] = []
    for capacity in capacities:
        added = min(left, capacity)
        delivered.append(added)
        left -= added
    return tuple(delivered)


@dataclass
class _DaytimeProjection:
    """Local battery projection for one pass before or after the overnight window."""

    inputs: PlannerInputs
    cfg: PlannerConfig
    schedule: TariffSchedule
    geometry: HorizonGeometry
    limits: _PlanningLimits
    efficiency: float
    loads: tuple[MajorLoad, ...]
    observations: tuple[MajorLoadObservation, ...]
    net: list[float]
    exported: dict[datetime, float]
    cap: float
    energy: float
    remaining: list[float]
    preserve_above_cap: bool
    spent: dict[str, float] = field(default_factory=dict)
    purchases: list[DaytimePurchase] = field(default_factory=list)
    windows: list[DatedChargeWindow] = field(default_factory=list)


def _daytime_run_capacity(
    projection: _DaytimeProjection, start: datetime, end: datetime, first: int, stop: int,
) -> tuple[list[float], list[float]]:
    """Per-slot stored-energy capacity and real-time share of one run."""
    geometry = projection.geometry
    capacities: list[float] = []
    shares: list[float] = []
    for k in range(first, stop):
        slot_start = geometry.slot_starts[k].astimezone(UTC)
        lo = max(start, slot_start)
        hi = min(end, slot_start + timedelta(minutes=30))
        hours = max(0.0, (hi - lo).total_seconds() / 3600)
        shares.append(hours / _slot_hours(geometry, k))
        capacities.append(_daytime_slot_capacity(projection, k) * hours)
    return capacities, shares


def _daytime_slot_capacity(projection: _DaytimeProjection, index: int) -> float:
    return _slot_charge_capacity(
        projection.inputs, projection.cfg, projection.limits, projection.efficiency,
        index, projection.loads, projection.observations,
    )


def _drain_daytime_slot(projection: _DaytimeProjection, index: int) -> None:
    """Advance the projected battery through one slot's ordinary outflow."""
    slot = projection.geometry.slot_starts[index]
    if slot in projection.exported:
        drain = (projection.net[index]
                 + projection.exported[slot] * _slot_hours(projection.geometry, index))
    else:
        drain = (1 - projection.schedule.cheap_fracs[index]) * projection.net[index]
    # A battery below the reserve does not discharge; one above it stops there.
    projection.energy = max(min(0.0, projection.energy), projection.energy - drain)


def _import_loser_label(schedule: TariffSchedule, index: int) -> str | None:
    if index >= len(schedule.import_overlay_losers):
        return None
    kind = schedule.import_overlay_losers[index]
    return _IMPORT_LABELS.get(kind, kind) if kind else None


def _explicit_import_price(schedule: TariffSchedule, index: int) -> float | None:
    return (schedule.explicit_import_prices[index]
            if index < len(schedule.explicit_import_prices) else None)


def _is_dynamic_purchase(
    schedule: TariffSchedule, geometry: HorizonGeometry, index: int,
) -> bool:
    """Use only an explicit price below the selected overnight average (#696)."""
    live = _explicit_import_price(schedule, index)
    average = schedule.overnight_average_price
    # A tolerance so float summation of the average (which differs across
    # Python versions) never lets an equal price count as "below" it.
    return (live is not None and average is not None and live < average - 1e-9
            and geometry.window_fracs[index] == 0)


def _daytime_dispatch_run(
    projection: _DaytimeProjection, i: int, j: int, coarse_hold: bool,
) -> None:
    """Price a started dispatch at off-peak; a coarse hold can refuse it."""
    inputs, cfg, geometry = projection.inputs, projection.cfg, projection.geometry
    schedule = projection.schedule
    covering = tuple(
        dispatch for dispatch in inputs.dispatch_purchase_slots
        if any(_slot_overlap(geometry, dispatch.start, dispatch.end)[k] > 0
               for k in range(i, j))
    )
    slot_start = geometry.slot_starts[i].astimezone(UTC)
    slot_end = geometry.slot_starts[j - 1].astimezone(UTC) + timedelta(minutes=30)
    run_start = max(
        slot_start,
        (inputs.now or geometry.horizon_start).astimezone(UTC),
        min(align(d.start, geometry.horizon_start).astimezone(UTC)
            for d in covering),
    )
    run_end = min(
        slot_end,
        max(align(d.end, geometry.horizon_start).astimezone(UTC)
            for d in covering),
    )
    capacities, _ = _daytime_run_capacity(projection, run_start, run_end, i, j)
    amount = _run_amount(projection.energy, projection.cap, capacities)
    for k in range(i, j):
        _drain_daytime_slot(projection, k)
    if amount > 1e-9:
        price = schedule.cheap_rate
        start, end = run_start, run_end
        evidence = (f"started dispatch with the car drawing "
                    f"{_clock(start, inputs)}–{_clock(end, inputs)}")
        reason = (f"Buy {amount:.2f} kWh from the {evidence} at "
                  f"£{price:g}/kWh")
        refused = coarse_hold and not inputs.dispatch_handover
        if refused:
            reason += ", but the dispatch hold refuses it."
        else:
            reason += "."
        delivered = _delivered_amounts(amount, capacities)
        if not refused:
            projection.energy = min(projection.cap, projection.energy + amount)
        projection.purchases.append(DaytimePurchase(
            slot_range=(i, j), start=start, end=end,
            overlay="dispatch", evidence=evidence, session_id="",
            effective_price=price, energy_kwh=amount, reason=reason,
            slot_energy_kwh=delivered, refused=refused,
        ))
        if not refused:
            projection.windows.append(DatedChargeWindow(
                start, end,
                min(cfg.target_cap,
                    cfg.min_soc + projection.energy / cfg.capacity_kwh * 100),
                amount,
            ))


def _daytime_blocked_run(
    projection: _DaytimeProjection, i: int, stop: int, first: int,
    refusable: tuple[bool, ...], negative_price: tuple[bool, ...],
    hold_names: tuple[str | None, ...],
) -> int:
    """Record any coarse-hold refusal without buying or reserving energy."""
    inputs, geometry = projection.inputs, projection.geometry
    schedule, efficiency = projection.schedule, projection.efficiency
    suppressed = (
        schedule.suppressed_import_sessions[i]
        if i < len(schedule.suppressed_import_sessions) else None
    )
    suppressed_reason = (
        schedule.import_suppression_reasons[i]
        if i < len(schedule.import_suppression_reasons) else None
    )
    # Under a coarse hold the refusal follows the admitted precedence:
    # a negative explicit price beats a session, then the session,
    # then a positive explicit price below the overnight average.
    negative_refusal = (refusable[i] and negative_price[i]
                        and _is_dynamic_purchase(schedule, geometry, i))
    if (refusable[i] and not negative_refusal
            and suppressed is not None
            and suppressed_reason == "EV or dispatch hold"
            and geometry.window_fracs[i] == 0
            and not (suppressed.kind == "happy_hour" and first > 0
                     and suppressed.start.astimezone(UTC)
                     < geometry.window_start)):
        # The held run of a session is refused even when another part
        # of the same session is admitted outside the hold. The
        # refusal is diagnostic only: it changes no energy, cost, SoC,
        # intent or overnight sizing.
        j = i + 1
        while (
            j < stop
            and j < len(schedule.suppressed_import_sessions)
            and schedule.suppressed_import_sessions[j] == suppressed
            and j < len(schedule.import_suppression_reasons)
            and schedule.import_suppression_reasons[j] == suppressed_reason
            and refusable[j] and not negative_price[j]
            and geometry.window_fracs[j] == 0
        ):
            j += 1
        start = max(
            suppressed.start.astimezone(UTC),
            geometry.slot_starts[i].astimezone(UTC),
            (inputs.now or geometry.horizon_start).astimezone(UTC),
        )
        end = min(
            suppressed.end.astimezone(UTC),
            geometry.slot_starts[j - 1].astimezone(UTC)
            + timedelta(minutes=30),
        )
        capacities, _ = _daytime_run_capacity(projection, start, end, i, j)
        refused_allowance = (
            schedule.import_allowances[i]
            if i < len(schedule.import_allowances) else None
        )
        refused_budget = (
            max(0.0, refused_allowance * efficiency
                - projection.spent.get(suppressed.session_id, 0.0))
            if refused_allowance is not None else float("inf")
        )
        amount = _run_amount(projection.energy, projection.cap, capacities, refused_budget)
        for k in range(i, j):
            _drain_daytime_slot(projection, k)
        if amount > 1e-9:
            refused_label = _IMPORT_LABELS.get(
                suppressed.kind, suppressed.kind,
            )
            evidence_kind = (
                "booked hour" if suppressed.kind == "happy_hour"
                else "listed session"
            )
            evidence = (
                f"{evidence_kind} "
                f"{_clock(start, inputs)}–{_clock(end, inputs)}"
            )
            hold = hold_names[i] or "EV or dispatch hold"
            reason = (
                f"Would buy {amount:.2f} kWh from {refused_label} at £0/kWh "
                f"using the {evidence}, but the {hold} refuses it."
            )
            projection.purchases.append(DaytimePurchase(
                slot_range=(i, j), start=start, end=end,
                overlay=suppressed.kind, evidence=evidence,
                session_id=suppressed.session_id, effective_price=0.0,
                energy_kwh=amount, reason=reason,
                slot_energy_kwh=_delivered_amounts(amount, capacities),
                refused=True,
            ))
        return j
    if refusable[i] and _is_dynamic_purchase(schedule, geometry, i):
        hours = _slot_hours(geometry, i)
        capacities = [_daytime_slot_capacity(projection, i) * hours]
        amount = _run_amount(projection.energy, projection.cap, capacities)
        _drain_daytime_slot(projection, i)
        if amount > 1e-9:
            slot_start = geometry.slot_starts[i].astimezone(UTC)
            start = max(
                slot_start,
                (inputs.now or geometry.horizon_start).astimezone(UTC),
            )
            end = slot_start + timedelta(minutes=30)
            live_price = _explicit_import_price(schedule, i)
            assert live_price is not None
            price = live_price
            winning = ("negative explicit tariff price" if negative_price[i]
                       else "explicit tariff price")
            evidence = (
                f"{winning} £{price:g}/kWh for "
                f"{_clock(start, inputs)}–{_clock(end, inputs)}"
            )
            hold = hold_names[i] or "EV or dispatch hold"
            reason = (
                f"Would buy {amount:.2f} kWh using the {evidence}, "
                f"but the {hold} refuses it."
            )
            projection.purchases.append(DaytimePurchase(
                slot_range=(i, i + 1), start=start, end=end,
                overlay="dynamic_price", evidence=evidence, session_id="",
                effective_price=price, energy_kwh=amount, reason=reason,
                slot_energy_kwh=(amount,), refused=True,
            ))
        return i + 1
    _drain_daytime_slot(projection, i)
    return i + 1


def _daytime_dynamic_slot(
    projection: _DaytimeProjection, i: int, negative: bool,
    session: FreeSession | None, overlay: str | None,
) -> None:
    """Buy from an explicit price if it beats the overnight price."""
    inputs, cfg, geometry = projection.inputs, projection.cfg, projection.geometry
    schedule = projection.schedule
    overnight_average = schedule.overnight_average_price
    # Precedence at this slot: a hold/event/export is already excluded
    # above, then a negative explicit price (here), then the reserved
    # Power-up slot (#684, not built), then the session overlays below.
    # An explicit live price below the selected overnight average is
    # top-rung evidence (#696); the fallback-filled ``prices`` entry is
    # never evidence, hence the separate live field.
    if _is_dynamic_purchase(schedule, geometry, i):
        live_price = _explicit_import_price(schedule, i)
        assert live_price is not None
        hours = _slot_hours(geometry, i)
        capacity = _daytime_slot_capacity(projection, i) * hours
        amount = min(max(0.0, projection.cap - projection.energy), capacity)
        if amount > 1e-9:
            slot_start = geometry.slot_starts[i].astimezone(UTC)
            start = max(
                slot_start, (inputs.now or geometry.horizon_start).astimezone(UTC)
            )
            end = slot_start + timedelta(minutes=30)
            _drain_daytime_slot(projection, i)
            projection.energy = min(projection.cap, projection.energy + amount)
            price = live_price
            winning = ("negative explicit tariff price" if negative
                       else "explicit tariff price")
            evidence = (f"{winning} £{price:g}/kWh for "
                        f"{_clock(start, inputs)}–{_clock(end, inputs)}")
            reason = f"Buy {amount:.2f} kWh using the {evidence}"
            if overnight_average is not None:
                reason += (f", below the £{overnight_average:g}/kWh average "
                           f"overnight price")
            loser = _import_loser_label(schedule, i)
            if loser is None and session is not None:
                loser = _IMPORT_LABELS.get(overlay or "", overlay)
            if loser:
                reason += f"; {loser} was set aside in this slot"
            reason += "."
            projection.purchases.append(DaytimePurchase(
                slot_range=(i, i + 1), start=start, end=end,
                overlay="dynamic_price", evidence=evidence, session_id="",
                effective_price=price, energy_kwh=amount, reason=reason,
                slot_energy_kwh=(amount,),
            ))
            projection.windows.append(DatedChargeWindow(
                start, end,
                min(cfg.target_cap,
                    cfg.min_soc + projection.energy / cfg.capacity_kwh * 100),
                amount,
            ))
            return
    _drain_daytime_slot(projection, i)


def _daytime_session_run(
    projection: _DaytimeProjection, i: int, j: int, session: FreeSession,
    overlay: str, budget: float,
) -> None:
    """Buy or hold full within a contiguous free session and its allowance."""
    inputs, cfg, geometry = projection.inputs, projection.cfg, projection.geometry
    schedule = projection.schedule
    happy_hour = overlay == "happy_hour"
    start = max(session.start.astimezone(UTC), geometry.slot_starts[i].astimezone(UTC),
                (inputs.now or geometry.horizon_start).astimezone(UTC))
    end = min(session.end.astimezone(UTC),
              geometry.slot_starts[j - 1].astimezone(UTC) + timedelta(minutes=30))
    capacities, shares = _daytime_run_capacity(projection, start, end, i, j)
    window_cap_pct = 100.0 if happy_hour else cfg.target_cap
    run_cap = (
        max(0.0, cfg.capacity_kwh * (100.0 - cfg.min_soc) / 100)
        if happy_hour else projection.cap
    )
    bounds = (max(0.0, run_cap - projection.energy), budget, sum(capacities))
    amount = min(bounds)
    hold_full = False
    if happy_hour and amount <= 1e-9:
        # Hold only if headroom ran out, not if allowance or charging
        # capacity did. An ineligible run leaves ordinary discharge intact.
        hold_full = bounds[0] == amount and budget > 0 and bounds[2] > 0
        if not hold_full:
            for k in range(i, j):
                _drain_daytime_slot(projection, k)
            return
        amount = 0.0
    projection.preserve_above_cap |= happy_hour
    for k, share in zip(range(i, j), shares, strict=True):
        projection.remaining[k] *= 1 - share
    projection.spent[session.session_id] = projection.spent.get(session.session_id, 0.0) + amount
    delivered = _delivered_amounts(amount, capacities)
    # A later session must not erase energy already stored above the
    # ordinary target cap. Its own purchase is still sized to that cap.
    # Explicit geometry always keeps stored energy (#1112); legacy callers
    # keep the original flag.
    keep_stored = projection.preserve_above_cap or projection.inputs.geometry is not None
    ceiling = (
        max(run_cap, projection.energy)
        if keep_stored and not happy_hour else run_cap
    )
    for k, added in zip(range(i, j), delivered, strict=True):
        drain = (1 - schedule.cheap_fracs[k]) * projection.remaining[k]
        projection.energy = min(
            ceiling, max(min(0.0, projection.energy), projection.energy - drain) + added,
        )
    if amount > 1e-9 or hold_full:
        price = schedule.battery_import_prices[i]
        evidence = (f"{'booked hour' if happy_hour else 'listed session'} "
                    f"{_clock(session.start, inputs)}–{_clock(session.end, inputs)}")
        label = _IMPORT_LABELS.get(overlay, overlay)
        if hold_full:
            reason = (f"Hold the battery full through the Happy Hour "
                      f"{_clock(start, inputs)}–{_clock(end, inputs)} (booked hour): "
                      "the house runs on free import")
        else:
            reason = (f"Buy {amount:.2f} kWh from {label} at £{price:g}/kWh using the "
                      f"{evidence}")
            if happy_hour:
                bound = ("the headroom to 100%", "the Happy Hour allowance",
                         "the charge rate")[bounds.index(amount)]
                reason += f"; limited by {bound}"
        set_aside: list[str] = []
        for k in range(i, j):
            other = _import_loser_label(schedule, k)
            if other and other != label and other not in set_aside:
                set_aside.append(other)
        if set_aside:
            reason += f"; {' and '.join(set_aside)} set aside by precedence"
        reason += "."
        projection.purchases.append(DaytimePurchase(
            slot_range=(i, j), start=start, end=end, overlay=overlay,
            evidence=evidence, session_id=session.session_id, effective_price=price,
            energy_kwh=amount, reason=reason, slot_energy_kwh=delivered,
        ))
        # A Happy Hour that fills to full (or holds) targets 100 %, which
        # native apply sends at the bank limit (ADR-0017). An allowance- or
        # rate-bound fill keeps its projected SoC, so it stays evenly sized.
        fills_to_full = happy_hour and (hold_full or amount == bounds[0])
        projection.windows.append(DatedChargeWindow(
            start, end,
            100.0 if fills_to_full else min(
                window_cap_pct, cfg.min_soc + projection.energy / cfg.capacity_kwh * 100,
            ),
            amount,
        ))


def _daytime_purchases(
    inputs: PlannerInputs, cfg: PlannerConfig, schedule: TariffSchedule,
    geometry: HorizonGeometry, net: list[float], initial_energy: float,
    first: int, stop: int, limits: _PlanningLimits, efficiency: float,
    loads: tuple[MajorLoad, ...], observations: tuple[MajorLoadObservation, ...],
    export: ExportIntent | None, coarse_hold: bool, *, preserve_above_cap: bool = False,
) -> tuple[tuple[DaytimePurchase, ...], tuple[DatedChargeWindow, ...], list[float], float]:
    """Greedily fill dated overlay runs and explicit cheap slots in time order,
    never borrowing a future buy."""
    exported = dict(zip(export.selected_slots, export.slot_export_kw, strict=True)) \
        if export else {}
    # ``initial_energy`` arrives floored by the caller: below the reserve the
    # battery holds its gap (negative), which charging fills first (#1113).
    projection = _DaytimeProjection(
        inputs, cfg, schedule, geometry, limits, efficiency, loads, observations, net, exported,
        cap=max(0.0, cfg.capacity_kwh * (cfg.target_cap - cfg.min_soc) / 100),
        energy=initial_energy, remaining=list(net), preserve_above_cap=preserve_above_cap,
    )
    hold_names = _hold_slot_names(schedule, inputs, geometry)
    axle = _axle_export_slot_flags(inputs, geometry)
    negative_price = _negative_price_slots(schedule, len(net))
    # Axle events and selected exports win over every purchase. Holds also
    # block purchases other than a started dispatch with car-draw evidence.
    export_blocked = tuple(
        axle[i] or slot in exported for i, slot in enumerate(geometry.slot_starts)
    )
    blocked = tuple(hold_names[i] is not None or export_blocked[i] for i in range(len(net)))
    refusable = tuple(
        coarse_hold and hold_names[i] is not None and not export_blocked[i]
        for i in range(len(net))
    )
    dispatch_purchase = tuple(
        flag and not export_blocked[i]
        for i, flag in enumerate(_dispatch_purchase_flags(inputs, geometry))
    )

    i = first
    while i < stop:
        if dispatch_purchase[i]:
            j = i + 1
            while j < stop and dispatch_purchase[j]:
                j += 1
            _daytime_dispatch_run(projection, i, j, coarse_hold)
            i = j
            continue
        if blocked[i]:
            i = _daytime_blocked_run(
                projection, i, stop, first, refusable, negative_price, hold_names,
            )
            continue
        session = schedule.import_sessions[i] if i < len(schedule.import_sessions) else None
        overlay = (schedule.import_overlays[i]
                   if i < len(schedule.import_overlays) else None)
        allowance = (schedule.import_allowances[i]
                     if i < len(schedule.import_allowances) else None)
        budget = (max(0.0, allowance * efficiency - projection.spent.get(session.session_id, 0.0))
                  if allowance is not None and session is not None else float("inf"))
        happy_hour = overlay == "happy_hour"
        negative = negative_price[i]
        eligible = (session is not None and overlay is not None and budget > 1e-9
                    and (not happy_hour or allowance is not None)
                    and geometry.window_fracs[i] == 0
                    and not negative
                    # A booked hour straddling the overnight window buys only
                    # before it, never spending its allowance again after it.
                    and not (overlay == "happy_hour" and first > 0
                             and session.start.astimezone(UTC) < geometry.window_start))
        if not eligible:
            _daytime_dynamic_slot(projection, i, negative, session, overlay)
            i += 1
            continue
        assert session is not None and overlay is not None
        j = i + 1
        while (j < stop and not blocked[j] and not negative_price[j]
               and schedule.import_sessions[j] == session
               and (not happy_hour or (j < len(schedule.import_allowances)
                                       and (schedule.import_allowances[j] or 0) > 0))
               and geometry.window_fracs[j] == 0):
            j += 1
        _daytime_session_run(projection, i, j, session, overlay, budget)
        i = j
    return (tuple(projection.purchases), tuple(projection.windows),
            projection.remaining, projection.energy)


def _daytime_slot_energy(purchases: tuple[DaytimePurchase, ...], index: int) -> float:
    """Stored energy assigned to one slot, without reapplying efficiency."""
    return sum(p.slot_energy_kwh[index - p.slot_range[0]] for p in purchases
               if not p.refused and p.slot_range[0] <= index < p.slot_range[1])


def compute_plan(
    inputs: PlannerInputs, cfg: PlannerConfig, schedule: TariffSchedule,
    *, topology: Topology | None = None, limits: EffectiveLimits | None = None,
    major_loads: tuple[MajorLoadObservation, ...] = (),
    limits_unavailable: str | None = None,
) -> ChargePlan:
    """Compute the charge plan from live inputs, config, and a tariff schedule.

    ``schedule`` is the sole tariff contract: per-slot import prices/cheap
    fractions plus the controlled (held) windows and representative rates. It is
    required — a missing schedule was a silent revert to the ``fixed`` provider
    that let callers describe a different plan than the daemon applied (#91).
    For the legacy fixed-window two-rate behaviour, pass ``fixed_schedule``.
    Omitted topology and limits use the legacy adapter; unsupported shapes or
    invalid limits fail closed, as does ``limits_unavailable`` (its reason).
    Major-load observations are evaluated once at ``inputs.now``; expected EV
    demand comes only from planned dispatch slots. Native single-bank plans
    also carry per-inverter charge allocations, split from the bank's
    commanded current; legacy and fail-closed plans carry none.
    """
    effective_solar = inputs.served_day_solar_kwh * cfg.solar_haircut_k

    # Daytime dispatch slots (the schedule's controlled windows) run the house
    # off cheap grid so that load needn't come from the battery; in the daily
    # model approximate it as avg home power over the window duration (the slot
    # model accounts for it per-slot instead).
    avg_home_power_kw = inputs.predicted_home_load_kwh / 24.0
    controlled = schedule.controlled_windows

    usable_now = cfg.capacity_kwh * (inputs.soc_now - cfg.min_soc) / 100.0
    geometry = inputs.geometry_for(cfg)
    # Use the start of this window, not the replan time. The full record changes
    # only when a window closes, so replanning cannot move the decision mid-window.
    balancing_due = (
        inputs.balancing_reference_at is not None
        and geometry is not None
        and geometry.window_start - inputs.balancing_reference_at >= BALANCING_INTERVAL
    )
    overnight_cap = 100.0 if balancing_due else cfg.target_cap
    battery_room = max(0.0, cfg.capacity_kwh * (overnight_cap - inputs.soc_now) / 100.0)

    expensive_load_kwh: float | None = None
    reservations: tuple[Reservation, ...] = ()
    export: ExportIntent | None = None
    export_skips: tuple[ExportSkip, ...] = ()
    export_funding: str | None = None
    export_soc_needed_pct: float | None = None
    export_soc_needed_at: datetime | None = None
    overnight_charge_capped = False
    efficiency = cfg.charge_efficiency if cfg.charge_efficiency > 0 else 1.0
    limits_reason = None
    binding_id = ""
    no_reserve_limit = 0.0
    advisory = None
    try:
        if limits_unavailable is not None:
            raise ValueError("limits_unavailable")
        topology = topology if topology is not None else legacy_topology(cfg, cfg.driver_kind)
        limits = limits if limits is not None else effective_limits(topology)
        planning_limits = _planning_limits(topology, limits)
        loads = tuple(load for load in topology.major_loads
                      if load.connection_id == planning_limits.connection.id)
        charge_limit, _ = _window_charge_limit(
            inputs, cfg, planning_limits, efficiency, loads, major_loads,
        )
        # The hardware reason names what binds without the reserve; the reserve
        # has its own reason, so it must not relabel a bank limit as the connection.
        no_reserve_limit, binding_id = _window_charge_limit(
            inputs, cfg, planning_limits, efficiency, loads, major_loads, without_reserve=True,
        )
        if inputs.load_slots is not None:
            window_loads = [
                load * 2 for i, load in enumerate(inputs.load_slots)
                if (geometry.window_fracs[i] > 0 if geometry is not None
                    else i * 0.5 < cfg.window_hours)
            ]
            if window_loads:
                advisory = reserve_advisory(topology, planning_limits.connection, max(window_loads))
    except (ValidationError, ValueError):
        topology, limits = None, None
        limits_reason = limits_unavailable or LIMITS_UNAVAILABLE_REASON
        charge_limit = 0.0
        planning_limits = _PlanningLimits(
            BankLimits(id="", connection_id="", charge_a=0, charge_kw=0,
                       bank_charge_kw=0, discharge_kw=0),
            ConnectionLimits(id="", import_kw=0, site_export_kw=0), True, "",
        )
    coarse_hold = _coarse_hold(topology, cfg)
    pre_window_outflow = inputs.pre_window_drain_kwh
    window_first = geometry.window_slot_range[0] if geometry is not None else 0
    if inputs.load_slots is not None:
        # --- v2 per-slot horizon: cost against the schedule's per-slot prices ---
        model = "slots"
        n = len(inputs.load_slots)
        solar_slots = inputs.solar_slots or (0.0,) * n
        net = [
            max(0.0, load - solar * cfg.solar_haircut_k)
            for load, solar in zip(inputs.load_slots, solar_slots, strict=False)
        ]
        # Energy totals (reservations, funding, the SoC ledger, the
        # deficit) carry only what is left of a part-elapsed slot 0; the
        # power-based checks read full-slot powers instead (#400).
        if net:
            net[0] *= _slot0_remaining(geometry)
        fracs = schedule.cheap_fracs
        prices = schedule.prices
        expensive_need = sum((1.0 - f) * e for f, e in zip(fracs, net, strict=True))
        expensive_load_kwh = expensive_need
        # Load before the window is carried from now (reach-charge-window),
        # so the deficit is the post-window peak load (legacy: whole horizon).
        # A window opening inside a slot splits it: its expensive load before
        # the window opens is carried from now too.
        straddle = (
            min(_pre_window_share(geometry, window_first), 1.0 - fracs[window_first])
            * net[window_first]
            if window_first < n else 0.0
        )
        deficit = sum((1.0 - fracs[i]) * net[i] for i in range(window_first, n)) - straddle
        pre_window_outflow += (
            sum((1.0 - fracs[i]) * net[i] for i in range(window_first)) + straddle
        )
        # Dispatch-covered load outside the fixed window (for the report).
        # Clockless legacy arrays keep the original fixed-window indexing.
        window_fracs = (
            geometry.window_fracs if geometry is not None
            else tuple(1.0 if i < int(cfg.window_hours * 2) else 0.0 for i in range(n))
        )
        cheap_covered = sum(
            max(0.0, f - w) * e
            for f, w, e in zip(fracs, window_fracs, net, strict=True)
        )
        baseline_cost = sum(e * p for p, e in zip(prices, net, strict=True))
        cheap_net = sum(f * e for f, e in zip(fracs, net, strict=True))
        export_kwh = sum(
            max(0.0, solar * cfg.solar_haircut_k - load)
            * (_slot0_remaining(geometry) if i == 0 else 1.0)
            for i, (load, solar) in enumerate(zip(inputs.load_slots, solar_slots, strict=False))
        )
        (
            export,
            event_reservations,
            export_skips,
            export_funding,
            export_soc_needed_pct,
            export_soc_needed_at,
            overnight_charge_capped,
        ) = _event_export_plan(
            inputs, cfg, schedule, net, charge_limit, pre_window_outflow, planning_limits
        )
        slot_reservation = _slot_reservation(inputs, cfg, schedule, net)
        reservations = event_reservations or (slot_reservation,)
        if event_reservations and all(
            reservation.target_slot <= window_first for reservation in event_reservations
        ):
            # A pre-window event's reservations are carried from now, never
            # charged; tonight's charge still owes the post-window one (#403).
            reservations = (*event_reservations, slot_reservation)
    else:
        # --- v1 daily balance ---
        model = "daily"
        cheap_covered = (
            sum(max(0.0, (b - a).total_seconds() / 3600.0) for a, b in controlled)
            * avg_home_power_kw
        )
        deficit = max(0.0, inputs.predicted_home_load_kwh - effective_solar - cheap_covered)
        # Daily-total cost approximation: window-time load is off-peak even
        # without a battery; dispatch slots cover `cheap_covered` off-peak.
        net_total = max(0.0, inputs.predicted_home_load_kwh - effective_solar)
        window_load = inputs.predicted_home_load_kwh * schedule.window_hours / 24.0
        cheap_net = min(net_total, cheap_covered + window_load)
        baseline_cost = (
            cheap_net * schedule.cheap_rate + (net_total - cheap_net) * schedule.standard_rate
        )
        export_kwh = max(0.0, effective_solar - inputs.predicted_home_load_kwh)

    buffered_deficit = deficit * (1.0 + cfg.buffer_pct / 100.0)
    # On legacy inputs, the separate drain still covers load outside
    # the slot horizon. Selected exports before the window spend energy too.
    pre_window_export_kwh = (
        sum(
            power * _hours_left(start, inputs.now)
            for start, power in zip(export.selected_slots, export.slot_export_kw, strict=True)
            if start < geometry.window_start
        )
        if export is not None and geometry is not None
        else 0.0
    )
    pre_window_outflow += pre_window_export_kwh
    # The gap below the reserve is not house load either (#1113).
    held_now = max(0.0, usable_now) if inputs.geometry is not None else usable_now
    shortfall_before_window = (
        max(0.0, pre_window_outflow - held_now) if inputs.load_slots is not None else 0.0
    )
    # Purchases can replace `net`, but the run-out estimates don't count them.
    original_net = net if inputs.load_slots is not None else []
    daytime_purchases: tuple[DaytimePurchase, ...] = ()
    daytime_windows: tuple[DatedChargeWindow, ...] = ()
    slots_ready = inputs.load_slots is not None and geometry is not None
    sessions_ready = (
        slots_ready
        and len(schedule.import_sessions) == len(schedule.import_overlays)
        == len(schedule.battery_import_prices) == len(schedule.import_allowances)
        == len(net) and bool(schedule.import_sessions)
    )
    # Live-price provenance must cover the horizon before it can buy anything;
    # an uncovered slot is ``None`` and never evidence.
    dynamic_ready = (
        slots_ready
        and len(schedule.explicit_import_prices) == len(net)
        and any(price is not None for price in schedule.explicit_import_prices)
    )
    dispatch_ready = slots_ready and bool(inputs.dispatch_purchase_slots)
    daytime_enabled = (inputs.load_slots is not None and geometry is not None
                       and (sessions_ready or dynamic_ready or dispatch_ready)
                       and limits_reason is None and inputs.soc.ok and cfg.capacity_kwh > 0)
    daytime_balance = None
    before_ceiling = cfg.target_cap
    if daytime_enabled and geometry is not None:
        # The walk starts from what the battery holds now. Below the reserve it
        # does not discharge, so the pre-window drain is imported rather than
        # drawn and the gap stays negative (#1113). Legacy callers keep the
        # original floor at the reserve.
        walk_start = usable_now - inputs.pre_window_drain_kwh
        if inputs.geometry is not None:
            walk_start = max(min(0.0, usable_now), walk_start)
        else:
            walk_start = max(0.0, walk_start)
        before, windows, daytime_net, balance = _daytime_purchases(
            inputs, cfg, schedule, geometry, net,
            walk_start, 0, window_first,
            planning_limits, efficiency, loads, major_loads, export, coarse_hold,
        )
        admitted_before = tuple(purchase for purchase in before if not purchase.refused)
        if admitted_before:
            if any(p.overlay == "happy_hour" for p in admitted_before):
                before_ceiling = 100.0
            daytime_purchases, daytime_windows = before, windows
            net = daytime_net
            pre_window_outflow = inputs.pre_window_drain_kwh + sum(
                (1 - schedule.cheap_fracs[i]) * net[i] for i in range(window_first)
            ) + straddle + pre_window_export_kwh
            # The walk above already spent the exports in the slots it
            # covered; only an export outside them is still to subtract.
            walked_export_kwh = sum(
                power * _slot_hours(geometry, geometry.slot_starts.index(start))
                for start, power in zip(export.selected_slots, export.slot_export_kw, strict=True)
                if start in geometry.slot_starts[:window_first]
            ) if export is not None else 0.0
            # The straddle and any un-walked export drain the walk's balance; a
            # battery below the reserve does not discharge, so the gap stays.
            daytime_balance = max(min(0.0, balance), balance - straddle - max(
                0.0, pre_window_export_kwh - walked_export_kwh))
        else:
            # Refused purchases are diagnostics only: their slots stay exactly
            # as the ordinary hold made them, so tonight's sizing is unchanged.
            daytime_purchases = before
    usable_at_window = (daytime_balance if daytime_balance is not None
                        else usable_now - pre_window_outflow)
    if inputs.load_slots is not None and inputs.geometry is not None:
        # Explicit current-slot geometry uses the window-start balance, floored
        # at what the battery holds now: below the reserve it does not
        # discharge, so pre-window load is imported rather than drawn and the
        # gap stays negative for sizing (#1113). Legacy inputs and the daily
        # fallback retain their original numbers.
        usable_at_window = max(min(0.0, usable_now), usable_at_window)
        battery_room = max(
            0.0, cfg.capacity_kwh * (overnight_cap - cfg.min_soc) / 100.0
            - usable_at_window,
        )
    else:
        battery_room += pre_window_export_kwh
    # Tonight's charge funds only the reservations targeted after the window
    # start; earlier ones are carried from now (#394).
    charge_funded = tuple(
        reservation for reservation in reservations if reservation.target_slot > window_first
    )
    reservation_need = sum(reservation.energy_kwh for reservation in charge_funded)
    obligation = max(reservation_need, buffered_deficit)
    export_overlaps_charge = (
        export is not None
        and geometry is not None
        and any(
            start in export.selected_slots and fraction > 0
            for start, fraction in zip(geometry.slot_starts, geometry.window_fracs, strict=True)
        )
    )
    if export_overlaps_charge:
        # The timed window cannot charge and discharge in the same slot.
        # Export wins; the existing battery energy was already used to vet it.
        required = 0.0
    elif balancing_due or cfg.strategy == "fill":
        # Balancing fills regardless of strategy. Ordinary fill is optimal
        # once export pays more than off-peak; any surplus carries over.
        required = min(battery_room, charge_limit)
    else:
        # The reservation only reaches the next cheap slot, which assumes that
        # slot can refill the battery. A short daytime dispatch cannot, so it
        # is a floor on the overnight buy, not the whole obligation — the
        # buffered horizon deficit still stands.
        required = _clamp(
            obligation - usable_at_window,
            0.0,
            min(battery_room, charge_limit),
        )
    usable_after_charge = usable_at_window + required
    if balancing_due and (inputs.load_slots is None or inputs.geometry is None):
        # Legacy callers keep the original floor at the reserve.
        usable_after_charge = max(0.0, usable_after_charge)
    if inputs.load_slots is not None and inputs.geometry is not None:
        # The gap below the reserve is not house load: only energy actually
        # stored after the charge serves the deficit (#1113).
        uncovered = max(0.0, buffered_deficit - max(0.0, usable_after_charge))
    else:
        uncovered = max(0.0, buffered_deficit - usable_at_window - required)
        if balancing_due:
            uncovered = max(0.0, buffered_deficit - usable_after_charge)
    shortfall_after_window = uncovered if inputs.load_slots is not None else 0.0
    run_out_before = run_out_after = None
    if inputs.load_slots is not None and geometry is not None:
        run_out_before = _run_out_at(
            geometry, original_net, schedule, export, held_now - inputs.pre_window_drain_kwh,
            before_window=True,
        )
        # A negative balance would read as running out in the first slot with
        # no drain; after the window pass at least the reserve floor (#1113).
        # Legacy callers keep the original value.
        after_energy = (max(0.0, usable_after_charge) if inputs.geometry is not None
                        else usable_after_charge)
        run_out_after = _run_out_at(
            geometry, original_net, schedule, export, after_energy,
            before_window=False,
        )
    if inputs.load_slots is not None and inputs.geometry is not None:
        # A shortfall before the window is imported at the standard rate.
        uncovered += max(0.0, pre_window_outflow - held_now)
    # The grid supplies required/efficiency AC kWh to store `required` kWh
    # (round-trip: AC->DC charging now, DC->AC discharge to the load later).
    purchase = required / efficiency
    planned_cost = (cheap_net + purchase) * schedule.cheap_rate + uncovered * schedule.standard_rate

    # Paid-event export exists only in the planned path: without the battery
    # there is no dispatched export to sell.  Use the schedule's Axle overlay
    # when present, falling back to the validated event rate for pure-plan
    # callers that pass a fixed schedule in tests or tools.
    paid_export_revenue = 0.0
    if export is not None and inputs.horizon_start is not None:
        for start, power_kw in zip(export.selected_slots, export.slot_export_kw, strict=True):
            slot = (
                geometry.slot_starts.index(start)
                if geometry is not None and start in geometry.slot_starts else -1
            )
            rate = (
                schedule.export_prices[slot]
                if 0 <= slot < len(schedule.export_prices)
                else (inputs.flexibility_event.rate_gbp_kwh if inputs.flexibility_event else 0.0)
            )
            hours = _slot_hours(geometry, slot) if slot >= 0 else _hours_left(start, inputs.now)
            paid_export_revenue += power_kw * hours * rate
        planned_cost -= paid_export_revenue

    # Incidental solar surplus is identical with or without overnight charge,
    # so it adjusts both projections. Paid-export revenue above changes only
    # the planned path.
    export_revenue: float | None = paid_export_revenue or None
    if schedule.export_rate > 0:
        solar_export_revenue = export_kwh * schedule.export_rate
        export_revenue = (export_revenue or 0.0) + solar_export_revenue
        baseline_cost -= solar_export_revenue
        planned_cost -= solar_export_revenue

    target_soc = inputs.soc_now
    if cfg.capacity_kwh > 0:
        target_soc += required / cfg.capacity_kwh * 100.0

    expected_window_start_soc = None
    if inputs.load_slots is not None and cfg.capacity_kwh > 0 and inputs.geometry is not None:
        # A rate-based charger sizes from this before the window (#402), so it
        # is set only where the target is built from E_ws: a legacy target
        # (soc_now + required) already prices in the drain. Without a daytime
        # purchase, never above the observed SoC. It sizes from what the
        # battery holds: below the reserve the gap stays negative, and stored
        # energy above the cap is real (#1112, #1113).
        expected_window_start_soc = min(
            100.0 if daytime_balance is not None else inputs.soc_now,
            cfg.min_soc + usable_at_window / cfg.capacity_kwh * 100.0,
        )
        if window_first > 0 and export_overlaps_charge:
            # Export wins the window (required = 0). Decision B's target
            # (min_soc + O) can sit above the expected window-start SoC, which
            # a rate-based charger would turn into current in the export window.
            target_soc = expected_window_start_soc
        elif balancing_due and not export_overlaps_charge:
            target_soc = cfg.min_soc + (usable_at_window + required) / cfg.capacity_kwh * 100
        elif window_first > 0:
            target_energy = usable_at_window + required
            if pre_window_outflow > 0 and required == 0 and daytime_balance is None:
                target_energy = obligation
            target_soc = cfg.min_soc + target_energy / cfg.capacity_kwh * 100.0

    if limits_reason is not None or charge_limit <= 0:
        # Zero capacity must not leave a positive charge target through the
        # reservation-only target branch above; it only ever narrows the target.
        target_soc = min(
            target_soc,
            expected_window_start_soc if expected_window_start_soc is not None else inputs.soc_now,
        )

    target_soc = _clamp(target_soc, 0.0, overnight_cap)

    if daytime_enabled and geometry is not None:
        # The walk starts from the energy the window leaves. Below the reserve
        # the gap stays negative (#1113); legacy callers keep the original
        # floor at the reserve.
        after_start = usable_after_charge
        if inputs.geometry is None:
            after_start = max(0.0, after_start)
        after, windows, daytime_net, _ = _daytime_purchases(
            inputs, cfg, schedule, geometry, net, after_start,
            geometry.window_slot_range[1], len(net), planning_limits, efficiency,
            loads, major_loads, export, coarse_hold,
            # Carry the overnight energy forward without raising the buy cap.
            preserve_above_cap=balancing_due or before_ceiling > cfg.target_cap,
        )
        if after:
            daytime_purchases += after
            daytime_windows += windows
            net = daytime_net

    soc_path: tuple[tuple[datetime, float], ...] = ()
    if (
        inputs.load_slots is not None
        and geometry is not None
        and cfg.capacity_kwh > 0
        and not export_overlaps_charge
    ):
        path_start_soc = (
            # Stored energy above the cap and below the reserve is real; only
            # the physical bounds limit the forecast (#1112, #1113).
            _clamp(
                cfg.min_soc + usable_after_charge / cfg.capacity_kwh * 100,
                0.0, 100.0,
            ) if inputs.geometry is not None else target_soc
        )
        soc_path = _soc_path(
            geometry, net, schedule, export, path_start_soc, cfg, daytime_purchases,
            keep_gap=inputs.geometry is not None,
        )

    admitted_purchases = tuple(
        purchase for purchase in daytime_purchases if not purchase.refused
    )
    if admitted_purchases and geometry is not None:
        # Free Electricity covers only battery buys. Happy Hour also credits
        # house imports inside an admitted purchase; sizing reserved gross load.
        energy = usable_now - inputs.pre_window_drain_kwh
        if inputs.geometry is not None:
            # Below the reserve the battery does not discharge (#1113).
            energy = max(min(0.0, usable_now), energy)
        else:
            energy = max(0.0, energy)
        house_cost = 0.0
        ceiling = before_ceiling
        for i, demand in enumerate(net):
            covered = schedule.cheap_fracs[i] * demand
            drain = demand - covered
            # The gap below the reserve is not an import (#1113).
            missing = max(0.0, drain - max(0.0, energy))
            house_import = original_net[i] - demand + covered + missing
            house_cost += house_import * schedule.prices[i]
            for p in admitted_purchases:
                if p.overlay == "happy_hour" and p.slot_range[0] <= i < p.slot_range[1]:
                    ceiling = 100.0
                    lo = max(p.start, geometry.slot_starts[i].astimezone(UTC))
                    hi = min(p.end, geometry.slot_starts[i].astimezone(UTC)
                             + timedelta(minutes=30))
                    share = max(0.0, (hi - lo).total_seconds() / 3600) / _slot_hours(geometry, i)
                    credited = min(house_import, original_net[i] * share)
                    house_cost -= credited * (schedule.prices[i] - p.effective_price)
            energy = max(min(0.0, energy), energy - drain)
            energy += _daytime_slot_energy(admitted_purchases, i)
            if charge_limit > 0:
                hours = _slot_hours(geometry, i) * geometry.window_fracs[i]
                remaining_hours = sum(_slot_hours(geometry, k) * f
                                      for k, f in enumerate(geometry.window_fracs))
                if remaining_hours > 0:
                    if balancing_due and hours > 0 and not export_overlaps_charge:
                        ceiling = overnight_cap
                    energy += required * hours / remaining_hours
            if inputs.geometry is not None:
                # Stored energy above the cap is real; only full bounds it.
                energy = min(cfg.capacity_kwh * (100.0 - cfg.min_soc) / 100, energy)
            else:
                energy = min(cfg.capacity_kwh * (ceiling - cfg.min_soc) / 100, energy)
        planned_cost = house_cost + purchase * schedule.cheap_rate - (export_revenue or 0.0)
        planned_cost += sum(p.energy_kwh / efficiency * p.effective_price
                            for p in admitted_purchases)

    # This reservation is carried from now, never funded by charging.
    if inputs.load_slots is not None and pre_window_outflow > 0:
        reason = (
            f"Reserving {pre_window_outflow:.2f} kWh to cover forecast house load until the "
            f"{cfg.window_start:%H:%M} charge window."
        )
        shortfall = max(0.0, pre_window_outflow - held_now)
        if shortfall > 1e-9:
            reason += (
                f" A {shortfall:.2f} kWh shortfall will be imported before the charge window."
            )
        reservations = (
            Reservation(
                name="reach-charge-window", target_slot=window_first,
                energy_kwh=pre_window_outflow, obligation_kind="reach-charge-window",
                reason=reason, target_time=geometry.window_start if geometry is not None else None,
            ),
            *reservations,
        )

    full_speed = (
        topology is not None
        and not isinstance(topology, LegacyTopology)
        and all(inverter.transport == "native" for inverter in topology.inverters)
        and limits is not None
        and limits_reason is None
        and inputs.soc.ok
        and not export_overlaps_charge
        and shortfall_after_window > V2L_NEEDED_KWH
    )
    holds = controlled
    intent = ChargeIntent(
        target_soc_pct=target_soc,
        expected_window_start_soc=expected_window_start_soc,
        full_speed=full_speed,
        balancing=balancing_due,
        balancing_current=(
            balancing_due and not export_overlaps_charge and limits_reason is None
            and charge_limit > 0 and inputs.soc.ok
        ),
        soc=inputs.soc,
        window_start=cfg.window_start,
        window_end=cfg.window_end,
        window_start_at=geometry.window_start if geometry is not None else None,
        holds=holds,
        daytime_windows=daytime_windows,
        export=export,
        hold_trusted=inputs.dispatches_trusted,
        export_trusted=inputs.flexibility_event_trusted,
        daytime_trusted=(inputs.free_electricity_trusted and inputs.happy_hour_trusted
                         and inputs.dispatches_trusted),
        octopus_dispatch_reported_at=(
            octopus.own_reported_at
            if (octopus := inputs.evidence_freshness.get("octopus_dispatch")) is not None
            else None
        ),
        # Inputs built outside gather_inputs (backtest, tests) set no unrated list;
        # their dispatches were never rated, so they are the unrated set.
        unrated_holds=_controlled_windows(
            inputs.unrated_dispatches or inputs.dispatches,
            cfg.window_start,
            cfg.window_end,
            inputs.now.tzinfo if inputs.now is not None else None,
        ),
    )

    charge_need = min(
        battery_room,
        battery_room if balancing_due or cfg.strategy == "fill"
        else max(0.0, obligation - usable_at_window),
    )
    limited = (limits_reason is None and not export_overlaps_charge
               and charge_limit < charge_need - 1e-9)
    reserve_limited = limited and no_reserve_limit >= charge_need - 1e-9
    inverter_allocations: tuple[InverterAllocation, ...] = ()
    if topology is not None and limits is not None and not isinstance(topology, LegacyTopology):
        # The bank's commanded current uses the driver's sizing relation, then
        # is split across the bank's inverters within their own limits. Legacy
        # plans keep no allocations and so do fail-closed ones.
        bank = topology.banks[0]
        bank_room_a = bank.charge_limit_a
        kwh_per_amp = _remaining_window_hours(inputs, cfg) * bank.nominal_voltage_v / 1000
        if full_speed:
            # Mirrors the native apply: what is left within one replan interval.
            kwh_per_amp = min(kwh_per_amp, FULL_SPEED_HOURS * bank.nominal_voltage_v / 1000)
        if intent.balancing_current:
            bank_a = min(planning_limits.bank.charge_a, bank_room_a)
        else:
            bank_a = (
                min(planning_limits.bank.charge_a, bank_room_a, required / efficiency / kwh_per_amp)
                if kwh_per_amp > 0 else 0.0
            )
        inverter_allocations = split_bank_allocation(
            bank_a, topology, limits, planning_limits.bank.id
        )
    plan = ChargePlan(
        soc=inputs.soc,
        capacity_kwh=cfg.capacity_kwh,
        solar_kwh=inputs.served_day_solar_kwh,
        effective_solar_kwh=effective_solar,
        load_kwh=inputs.predicted_home_load_kwh,
        cheap_covered_kwh=cheap_covered,
        usable_now_kwh=usable_now,
        deficit_kwh=deficit,
        buffer_pct=cfg.buffer_pct,
        required_kwh=required,
        target_soc=target_soc,
        window_hours=cfg.window_hours,
        ev_charging=inputs.ev_charging,
        ha_template_needed=inputs.ha_template_needed,
        charge_intent=intent,
        model=model,
        expensive_load_kwh=expensive_load_kwh,
        slot_prices=schedule.prices or None,
        baseline_cost=baseline_cost,
        planned_cost=planned_cost,
        charge_efficiency=efficiency,
        export_revenue=export_revenue,
        strategy=cfg.strategy,
        pre_window_drain_kwh=(
            pre_window_outflow if inputs.load_slots is not None else inputs.pre_window_drain_kwh
        ),
        # Octopus reports planned charge_in_kwh as negative (energy into the
        # car); report the magnitude.
        dispatch_ev_kwh=(
            sum(abs(d.charge_in_kwh) for d in inputs.dispatches) if inputs.dispatches else None
        ),
        reservations=reservations,
        daytime_purchases=daytime_purchases,
        charge_funded_reservations=charge_funded,
        shortfall_after_window_kwh=shortfall_after_window,
        shortfall_before_window_kwh=shortfall_before_window,
        run_out_after_window_at=run_out_after,
        run_out_before_window_at=run_out_before,
        export_skips=export_skips,
        export_funding=export_funding,
        export_soc_needed_pct=export_soc_needed_pct,
        export_soc_needed_at=export_soc_needed_at,
        overnight_charge_capped=overnight_charge_capped,
        soc_path=soc_path,
        topology=topology,
        effective_limits=limits,
        limits_reason=limits_reason,
        reserve_advisory=advisory,
        reserve_limit_reason=(
            "Charging limited by the major-load reserve."
            if reserve_limited else None
        ),
        hardware_limit_reason=(
            f"Charging limited by hardware: {binding_id}."
            if limited and not reserve_limited else None
        ),
        inverter_allocations=inverter_allocations,
        balancing_due=balancing_due,
        balancing_reaches_full=(
            not export_overlaps_charge and required >= battery_room and target_soc >= 100.0 - 1e-9
            if balancing_due else None
        ),
    )
    series = _soc_series(plan, inputs, cfg, schedule, net) if model == "slots" else ()
    return replace(plan, view=build_plan_view(plan, cfg, inputs, schedule, series))
