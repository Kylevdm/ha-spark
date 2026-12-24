"""Tariff providers — turn a user's tariff into one normalised schedule.

A :class:`TariffSchedule` is the *sole contract* between tariff logic and the
planner: per-slot import prices and supplier-controlled cheap fractions over the
horizon, plus the daytime controlled windows the battery holds through, plus the
representative rates the daily-balance model and charge-purchase costing use.
When the horizon starts at the current half-hour (#394) the schedule also
carries the *charge cycle* — the running-or-next window start to the next
window start — so the cheap pattern stays anchored to the window for
non-planner consumers (the cost backtest classifies against it).

The ``fixed`` provider reproduces the legacy fixed-window two-rate behaviour
exactly (the golden baseline pins this). ``dynamic`` costs each slot at its
live price from an HA half-hourly price sensor, falling back to ``fixed``
whenever there's no usable live read; its cheap set is chosen over the charge
cycle, so a replan at any hour selects exactly the slots a window-start
replan selected (#399). ``octopus_intelligent`` keeps the fixed
provider's dispatch/window folding exactly (dispatches sourced from the
Octopus API instead of an HA sensor) and overlays live per-slot prices from
the Octopus standard-unit-rates API. When that is empty or unavailable, current
account agreement rates price the same configured window and dispatches.

The import-price overlay selects one offer per slot: holds, Axle export events,
negative explicit prices, Free Electricity, then Happy Hour. A free session is
an enrolled Free Electricity Session or a booked Happy Hour. Free Electricity
has no cap; each Happy Hour's session allowance is 16 kWh less a fixed 10%
margin, forecast house load and counted grid import. An unusable counter leaves
the ordinary tariff in force. The schedule carries the winning offer, evidence,
price and offers set aside for the planner's daytime purchases; it grants no
write authority.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta, tzinfo
from typing import Protocol

from ha_spark.energy.horizon import HorizonGeometry
from ha_spark.energy.models import (
    DispatchSlot,
    FlexibilityEvent,
    FreeSession,
    PlannerConfig,
    PlannerInputs,
    PricePoint,
    align,
)

HAPPY_HOUR_ALLOWANCE_KWH = 16.0
HAPPY_HOUR_MARGIN = 0.10


def in_overnight_window(t: time, start: time, end: time) -> bool:
    """True if clock time ``t`` falls in the charge window (which may wrap midnight).

    Legacy end-inclusive clock membership; the horizon geometry (#395) uses
    half-open ``[start, end)`` — kept apart for its non-geometry callers.
    """
    if start <= end:
        return start <= t <= end
    return t >= start or t <= end


_in_overnight_window = in_overnight_window


def _hours_since(origin: datetime, dt: datetime, *, absolute: bool = False) -> float:
    """Hours from ``origin`` to ``dt``, coercing a naive ``dt`` into origin's tz."""
    if dt.tzinfo is None and origin.tzinfo is not None:
        dt = dt.replace(tzinfo=origin.tzinfo)
    elif dt.tzinfo is not None and origin.tzinfo is None:
        origin = origin.replace(tzinfo=dt.tzinfo)
    if absolute and origin.tzinfo is not None and dt.tzinfo is not None:
        origin, dt = origin.astimezone(UTC), dt.astimezone(UTC)
    return (dt - origin).total_seconds() / 3600.0


def _cheap_fractions(
    n_slots: int,
    window_hours: float,
    horizon_start: datetime | None,
    dispatches: tuple[DispatchSlot, ...],
    inputs: PlannerInputs,
    cfg: PlannerConfig,
) -> list[float]:
    """Per-slot fraction billed off-peak: the fixed window plus dispatch overlap."""
    geometry = inputs.geometry_for(cfg)
    fracs = (
        list(geometry.window_fracs) if geometry is not None
        else [1.0 if i < int(window_hours * 2) else 0.0 for i in range(n_slots)]
    )
    if horizon_start is None:
        return fracs
    absolute = inputs.geometry is not None
    origin = inputs.now if absolute and inputs.now is not None else horizon_start
    for d in dispatches:
        a = _hours_since(origin, d.start, absolute=absolute)
        b = _hours_since(origin, d.end, absolute=absolute)
        for i in range(n_slots):
            slot_start = (
                _hours_since(origin, geometry.slot_starts[i], absolute=absolute)
                if geometry is not None else i * 0.5
            )
            slot_end = slot_start + 0.5
            # Slot 0's fraction is over its part still to come, as its window
            # coverage is.
            length = 0.5 * (geometry.slot0_remaining_frac if geometry and i == 0 else 1.0)
            overlap = max(0.0, min(b, slot_end) - max(a, slot_end - length)) / length
            if overlap > 0:
                fracs[i] = min(1.0, fracs[i] + overlap)
    return fracs


def _geometry_origin(inputs: PlannerInputs, geometry: HorizonGeometry) -> datetime:
    """The clock supplier timestamps are read on: the replan time when the
    inputs carry one, else the horizon start (as :func:`_cheap_fractions`
    reads it for a real geometry)."""
    return inputs.now if inputs.now is not None else geometry.horizon_start


def _cycle_slot_starts(geometry: HorizonGeometry) -> tuple[datetime, ...]:
    """Charge-cycle slot starts: 30 real minutes apart from the running-or-next
    window start to the next window start (the horizon end) — 48 slots on an
    ordinary day, 46/50 across a DST change (decision C, #399)."""
    total = (geometry.horizon_end - geometry.window_start).total_seconds()
    return tuple(
        geometry.window_start + timedelta(seconds=1800 * j)
        for j in range(math.ceil(total / 1800.0))
    )


def _cycle_cheap_slots(
    inputs: PlannerInputs, geometry: HorizonGeometry
) -> tuple[tuple[datetime, float], ...]:
    """The fixed provider's window+dispatch folding over the charge cycle.

    Each cycle slot carries its window-coverage fraction plus dispatch
    overlap, capped at 1.0 so a partial slot never double-discounts a
    dispatch/window — the same rule :func:`_cheap_fractions` folds onto the
    horizon slots. Elapsed slots (a running window) are included: the cycle is
    the whole window-to-window stretch.
    """
    origin = _geometry_origin(inputs, geometry)
    ws = _hours_since(origin, geometry.window_start, absolute=True)
    we = _hours_since(origin, geometry.window_end, absolute=True)
    dispatches: list[tuple[float, float]] = []
    for d in inputs.dispatches:
        da = _hours_since(origin, d.start, absolute=True)
        db = _hours_since(origin, d.end, absolute=True)
        dispatches.append((da, db))
    slots: list[tuple[datetime, float]] = []
    for start in _cycle_slot_starts(geometry):
        a = _hours_since(origin, start, absolute=True)
        b = a + 0.5
        frac = max(0.0, min(b, we) - max(a, ws)) / 0.5
        for da, db in dispatches:
            frac = min(1.0, frac + max(0.0, min(b, db) - max(a, da)) / 0.5)
        slots.append((start, frac))
    return tuple(slots)


def _project_prices(
    starts: Sequence[datetime],
    points: tuple[PricePoint, ...],
    origin: datetime,
    *,
    absolute: bool,
) -> list[float | None]:
    """Project price points onto 30-minute slot starts: last match wins,
    ``None`` where uncovered. The one projection for cycle and horizon pricing (#408).
    """
    prices: list[float | None] = [None] * len(starts)
    for pt in points:
        a = _hours_since(origin, pt.start, absolute=absolute)
        b = _hours_since(origin, pt.end, absolute=absolute)
        for j, start in enumerate(starts):
            sa = _hours_since(origin, start, absolute=absolute)
            if max(a, sa) < min(b, sa + 0.5):
                prices[j] = pt.price
    return prices


def _fully_covered_prices(
    starts: Sequence[datetime],
    points: tuple[PricePoint, ...],
    origin: datetime,
    *,
    absolute: bool,
    now: datetime | None = None,
) -> list[float | None]:
    """Per-slot live price only where one original interval covers the slot.

    Purchase evidence needs the whole remaining charge interval priced by the
    same read: a point that merely overlaps the slot, a projection between
    reads, or the fallback fill is never evidence (#696). ``now`` trims slot 0
    to its part still to come.
    """
    prices: list[float | None] = [None] * len(starts)
    for j, start in enumerate(starts):
        sa = _hours_since(origin, start, absolute=absolute)
        lo = (
            max(sa, _hours_since(origin, now, absolute=absolute))
            if j == 0 and now is not None else sa
        )
        hi = sa + 0.5
        for pt in points:
            a = _hours_since(origin, pt.start, absolute=absolute)
            b = _hours_since(origin, pt.end, absolute=absolute)
            if a <= lo + 1e-9 and b >= hi - 1e-9:
                prices[j] = pt.price
    return prices


def _cycle_slot_prices(
    starts: tuple[datetime, ...],
    points: tuple[PricePoint, ...],
    inputs: PlannerInputs,
    geometry: HorizonGeometry,
) -> list[float | None]:
    """Per-cycle-slot live price via :func:`_project_prices`, elapsed slots
    included; ``None`` where the feed misses, as for the horizon slots."""
    return _project_prices(starts, points, _geometry_origin(inputs, geometry), absolute=True)


def _carry_cycle_marks(
    geometry: HorizonGeometry,
    starts: tuple[datetime, ...],
    cheapest: set[int],
    inputs: PlannerInputs,
) -> list[float]:
    """Carry the cycle's cheap marks onto the horizon slots by real overlap
    (a window boundary off the half-hour splits a mark across two slots).
    Slots before the window are never marked; slot 0's fraction is over its
    part still to come."""
    origin = _geometry_origin(inputs, geometry)
    horizon = [_hours_since(origin, s, absolute=True) for s in geometry.slot_starts]
    fracs = [0.0] * len(horizon)
    for j in sorted(cheapest):
        a = _hours_since(origin, starts[j], absolute=True)
        b = a + 0.5
        for i, sa in enumerate(horizon):
            length = 0.5 * (geometry.slot0_remaining_frac if i == 0 else 1.0)
            overlap = max(0.0, min(b, sa + 0.5) - max(a, sa + 0.5 - length))
            if overlap > 0:
                fracs[i] = min(1.0, fracs[i] + overlap / length)
    return fracs


@dataclass(frozen=True)
class TariffSchedule:
    """Normalised tariff over the planning horizon — the sole contract to the planner.

    ``prices``/``cheap_fracs``/``export_prices`` fields are per-slot over the
    48-slot horizon (empty on the v1 daily path, which has no horizon).
    ``cheap_fracs[i]`` is the
    supplier-controlled-cheap fraction of slot ``i``: during it, cheap grid runs
    the house so the battery need not, and import is billed at ``cheap_rate``.
    ``controlled_windows`` are the daytime dispatch windows the battery holds
    through. ``cheap_rate``/``standard_rate``/``export_rate`` and
    ``window_hours`` feed the daily-balance model and charge-purchase costing.
    ``window_start`` is the charge window's local start clock time — slot 0 of
    ``cheap_fracs``/``prices`` on a legacy, window-anchored horizon — so the
    schedule anchors its per-slot pattern to the clock on its own (the cost
    backtest classifies stored import against it). A current-half-hour
    horizon (#394) anchors its cheap pattern to the charge cycle instead and
    exposes it as ``cycle_cheap_slots``; empty keeps the legacy anchoring
    above.
    """

    cheap_rate: float
    standard_rate: float
    export_rate: float
    window_hours: float
    window_start: time | None = None
    prices: tuple[float, ...] = ()
    # Per-slot explicit live import price from a dynamic-tariff feed (#696),
    # ``None`` where the feed gave no reading for that slot. This is
    # provenance, not costing: ``prices`` fills an uncovered slot with the
    # fallback standard rate, which is never purchase evidence.
    explicit_import_prices: tuple[float | None, ...] = ()
    # Average price the selected overnight charge slots pay (#696), including
    # the fallback rate where that selection already used it. A live daytime
    # slot must beat this average; ``None`` on a fixed schedule or when no
    # slot was selected.
    overnight_average_price: float | None = None
    cheap_fracs: tuple[float, ...] = ()
    controlled_windows: tuple[tuple[datetime, datetime], ...] = ()
    export_prices: tuple[float, ...] = ()
    # The charge cycle the cheap pattern was chosen/folded over (#399), for
    # non-planner consumers: each cycle slot's absolute start instant with its
    # supplier-controlled-cheap fraction, 30 real minutes apart from the
    # running-or-next window start to the next window start (46/48/50 slots
    # across a DST change; elapsed slots included). Empty on legacy,
    # window-anchored inputs — their ``cheap_fracs`` is the cycle already.
    cycle_cheap_slots: tuple[tuple[datetime, float], ...] = ()
    battery_import_prices: tuple[float, ...] = ()
    import_overlays: tuple[str | None, ...] = ()
    import_allowances: tuple[float | None, ...] = ()
    # Retains dated eligibility and identity at the schedule/planner seam.
    import_sessions: tuple[FreeSession | None, ...] = ()
    # Per-slot offer set aside by a higher-precedence overlay (#695): the
    # session kind that lost to a negative price, an Axle export event or a
    # hold. ``None`` where no offer was set aside.
    import_overlay_losers: tuple[str | None, ...] = ()
    # Session candidates whose slot was won by a hold or Axle export event,
    # kept for the coarse-hold refusal display (#697). Never an overlay: the
    # effective import price stays the hold/event/base price.
    suppressed_import_sessions: tuple[FreeSession | None, ...] = ()
    import_suppression_reasons: tuple[str | None, ...] = ()


def _slot_overlap(
    geometry: HorizonGeometry, start: datetime, end: datetime,
) -> list[float]:
    """Fraction of each slot's full half-hour overlapped by ``[start, end)``.

    Slot 0 counts only the part still to come, so its fraction never exceeds
    what remains of the half-hour (the session-allowance house load rule).
    """
    reference = geometry.horizon_start
    a, b = align(start, reference).astimezone(UTC), align(end, reference).astimezone(UTC)
    overlaps: list[float] = []
    for i, slot_start in enumerate(geometry.slot_starts):
        slot_end = slot_start.astimezone(UTC) + timedelta(minutes=30)
        length = timedelta(
            minutes=30 * (geometry.slot0_remaining_frac if i == 0 else 1)
        )
        lo = slot_end - length
        overlaps.append(
            max(0.0, (min(b, slot_end) - max(a, lo)).total_seconds()) / 1800.0
        )
    return overlaps


def _hold_slot_names(
    schedule: TariffSchedule, inputs: PlannerInputs, geometry: HorizonGeometry,
) -> tuple[str | None, ...]:
    """Name the hold that owns each slot; a current EV hold takes slot 0 (#695)."""
    names: list[str | None] = [None] * len(geometry.slot_starts)
    for start, end in schedule.controlled_windows:
        for i, share in enumerate(_slot_overlap(geometry, start, end)):
            if share > 0:
                names[i] = "dispatch hold"
    if names and inputs.ev_hold_charging is True:
        names[0] = "EV hold"
    return tuple(names)


def _axle_export_slot_flags(
    inputs: PlannerInputs, geometry: HorizonGeometry,
) -> tuple[bool, ...]:
    """Slots inside an Axle export event, scheduled or not (#695)."""
    event = inputs.flexibility_event
    if event is None or event.direction != "export":
        return (False,) * len(geometry.slot_starts)
    return tuple(share > 0 for share in _slot_overlap(geometry, event.start, event.end))


def _negative_price_slots(schedule: TariffSchedule, n_slots: int) -> tuple[bool, ...]:
    """Slots with an explicit negative tariff price (#695)."""
    flags: list[bool] = []
    for i in range(n_slots):
        price = (schedule.explicit_import_prices[i]
                 if i < len(schedule.explicit_import_prices) else None)
        flags.append(price is not None and price < 0)
    return tuple(flags)


def apply_import_overlay(
    schedule: TariffSchedule, inputs: PlannerInputs, cfg: PlannerConfig,
) -> TariffSchedule:
    """Layer the winning import offer over battery prices (#695).

    Precedence is holds, Axle export events, negative explicit prices, the
    reserved Power-up place (#684, not built), Free Electricity, then Happy
    Hour. A held or Axle-event slot takes no session overlay; a negative price
    beats a session and spends none of its allowance. Coverage and gross house
    load use only the real interval still to come. Base house prices remain
    available; the planner credits Happy Hour load only when it actually buys
    within the session's allowance.
    """
    geometry = inputs.geometry_for(cfg)
    if inputs.load_slots is None or geometry is None:
        return schedule
    # A schedule that does not price every horizon slot is left alone, never
    # part-overlaid and never an error.
    if (len(schedule.prices) != len(geometry.slot_starts)
            or len(inputs.load_slots) != len(schedule.prices)):
        return schedule
    sessions: list[FreeSession | None] = [None] * len(schedule.prices)
    allowances: list[float | None] = [None] * len(schedule.prices)
    losers: list[str | None] = [None] * len(schedule.prices)
    suppressed: list[FreeSession | None] = [None] * len(schedule.prices)
    suppression_reasons: list[str | None] = [None] * len(schedule.prices)
    n_slots = len(schedule.prices)
    hold_names = _hold_slot_names(schedule, inputs, geometry)
    axle = _axle_export_slot_flags(inputs, geometry)
    negative = _negative_price_slots(schedule, n_slots)
    # Precedence, highest first: holds and Axle events (above), then a
    # negative explicit price (``negative``), then the reserved Power-up slot
    # (#684, not built), then Free Electricity, then Happy Hour. One session
    # overlay per slot, never stacked.
    for session in sorted(inputs.free_sessions, key=lambda s: s.kind != "free_electricity"):
        if (session.kind not in ("free_electricity", "happy_hour")
                or session.start.utcoffset() is None
                or session.end.utcoffset() is None):
            continue
        a, b = session.start.astimezone(UTC), session.end.astimezone(UTC)
        if b <= a:
            continue
        overlaps = _slot_overlap(geometry, session.start, session.end)
        allowance = None
        if session.kind == "happy_hour":
            # An absent or unusable remaining count fails closed: a booking
            # never assumes its full allowance when the counter cannot prove it.
            r = inputs.happy_hour_remaining_kwh.get(session.session_id)
            if (r is None or isinstance(r, bool) or not isinstance(r, (int, float))
                    or not math.isfinite(r) or r <= 0):
                continue
            # Subtract the full margin: r - 1.6 is narrower than 0.9 * r.
            house = sum(max(0.0, load) * share for load, share in
                        zip(inputs.load_slots, overlaps, strict=True))
            allowance = (min(r, HAPPY_HOUR_ALLOWANCE_KWH)
                         - HAPPY_HOUR_MARGIN * HAPPY_HOUR_ALLOWANCE_KWH - house)
            if not math.isfinite(allowance) or allowance <= 0:
                continue
        for i, share in enumerate(overlaps):
            if share <= 0:
                continue
            if sessions[i] is not None:
                # A higher-precedence session already owns this slot.
                if losers[i] is None:
                    losers[i] = session.kind
                continue
            held = hold_names[i] is not None
            if held or axle[i] or negative[i]:
                if suppressed[i] is None:
                    suppressed[i] = session
                    suppression_reasons[i] = (
                        "EV or dispatch hold" if held
                        else "Axle export event" if axle[i]
                        else "negative tariff price"
                    )
                    if held:
                        # The refused diagnostic is sized with the same
                        # allowance the admitted purchase would use (#697).
                        allowances[i] = allowance
                if losers[i] is None:
                    losers[i] = session.kind
                continue
            sessions[i] = session
            allowances[i] = allowance
    if not any(sessions) and not any(suppressed) and not any(losers):
        return schedule
    return replace(
        schedule,
        battery_import_prices=tuple(0.0 if s else p for s, p in
                                    zip(sessions, schedule.prices, strict=True)),
        import_overlays=tuple(s.kind if s else None for s in sessions),
        import_allowances=tuple(allowances),
        import_sessions=tuple(sessions),
        import_overlay_losers=tuple(losers) if any(losers) else (),
        suppressed_import_sessions=tuple(suppressed) if any(suppressed) else (),
        import_suppression_reasons=(
            tuple(suppression_reasons) if any(suppressed) else ()
        ),
    )


class TariffProvider(Protocol):
    """Turns live inputs + config into one normalised :class:`TariffSchedule`."""

    def schedule(self, inputs: PlannerInputs, cfg: PlannerConfig) -> TariffSchedule: ...


def _controlled_windows(
    dispatches: tuple[DispatchSlot, ...], window_start: time, window_end: time,
    zone: tzinfo | None,
) -> tuple[tuple[datetime, datetime], ...]:
    """Hold when the dispatch starts outside the overnight window on the household clock.

    Compare only the start on that clock; keep the original bounds. Naive
    starts are already wall times. Legacy inputs without a zone use the clock
    as supplied rather than guessing a zone.
    """
    holds = []
    for d in dispatches:
        start = d.start
        if zone is not None and start.utcoffset() is not None:
            start = start.astimezone(zone)
        if not _in_overnight_window(start.time(), window_start, window_end):
            holds.append((d.start, d.end))
    return tuple(holds)


@dataclass(frozen=True)
class FixedTariffProvider:
    """Legacy fixed-window two-rate tariff: off-peak inside the window/dispatches."""

    cheap_rate: float
    standard_rate: float
    export_rate: float

    def schedule(self, inputs: PlannerInputs, cfg: PlannerConfig) -> TariffSchedule:
        controlled = _controlled_windows(
            inputs.dispatches, cfg.window_start, cfg.window_end,
            inputs.now.tzinfo if inputs.now is not None else None,
        )
        prices: tuple[float, ...] = ()
        cheap_fracs: tuple[float, ...] = ()
        cycle: tuple[tuple[datetime, float], ...] = ()
        if inputs.load_slots is not None:
            fracs = _cheap_fractions(
                len(inputs.load_slots), cfg.window_hours, inputs.horizon_start, inputs.dispatches,
                inputs, cfg,
            )
            cheap_fracs = tuple(fracs)
            prices = tuple(
                f * self.cheap_rate + (1.0 - f) * self.standard_rate for f in fracs
            )
            if inputs.geometry is not None:
                # A real geometry exposes the cycle for non-planner consumers
                # (the cost backtest); legacy inputs are window-anchored already.
                cycle = _cycle_cheap_slots(inputs, inputs.geometry)
        return TariffSchedule(
            cheap_rate=self.cheap_rate,
            standard_rate=self.standard_rate,
            export_rate=self.export_rate,
            window_hours=cfg.window_hours,
            window_start=cfg.window_start,
            prices=prices,
            cheap_fracs=cheap_fracs,
            controlled_windows=controlled,
            cycle_cheap_slots=cycle,
        )


def fixed_schedule(inputs: PlannerInputs, cfg: PlannerConfig) -> TariffSchedule:
    """The default schedule: reproduces the legacy two-rate behaviour from ``cfg``."""
    return FixedTariffProvider(
        cheap_rate=cfg.rate_offpeak,
        standard_rate=cfg.rate_peak,
        export_rate=cfg.rate_export,
    ).schedule(inputs, cfg)


def _slot_prices_from_points(
    n_slots: int, horizon_start: datetime | None, points: tuple[PricePoint, ...],
    inputs: PlannerInputs, cfg: PlannerConfig, *, full_coverage: bool = False,
) -> list[float | None]:
    """Per-horizon-slot live price; ``None`` where uncovered.

    The default is the overlap projection used for costing. ``full_coverage``
    instead requires one original price interval to cover every slot's whole
    remaining charge interval, for purchase evidence (#696).
    """
    prices: list[float | None] = [None] * n_slots
    if horizon_start is None or not points:
        return prices
    geometry = inputs.geometry_for(cfg)
    absolute = inputs.geometry is not None
    origin = inputs.now if absolute and inputs.now is not None else horizon_start
    starts = (
        [geometry.slot_starts[i] for i in range(n_slots)] if geometry is not None
        else [horizon_start + timedelta(minutes=30 * i) for i in range(n_slots)]
    )
    if full_coverage:
        return _fully_covered_prices(
            starts, points, origin, absolute=absolute,
            now=inputs.now if absolute else None,
        )
    return _project_prices(starts, points, origin, absolute=absolute)


@dataclass(frozen=True)
class DynamicTariffProvider:
    """Half-hourly HA price-sensor tariff: costs each slot at its live price.

    The physical charge window stays ``cfg.window_start``/``window_end`` (a
    later ticket may change that); this provider only re-derives which slots
    count as "cheap" for costing — the ``window_hours``-worth of slots with the
    lowest live price over the charge cycle (the running-or-next window start
    to the next window start), instead of a fixed clock window, so a replan at
    any hour selects exactly the slots a window-start replan selected (#399).
    Falls back to
    ``fallback`` (the fixed schedule) whenever there's no v2 slot horizon or no
    usable live price for any slot — a sensor hiccup degrades a plan, it never
    blocks one.
    """

    fallback: FixedTariffProvider

    def schedule(self, inputs: PlannerInputs, cfg: PlannerConfig) -> TariffSchedule:
        if inputs.load_slots is None or not inputs.dynamic_prices:
            return self.fallback.schedule(inputs, cfg)
        n = len(inputs.load_slots)
        raw_prices = _slot_prices_from_points(
            n, inputs.horizon_start, inputs.dynamic_prices, inputs, cfg
        )
        if not any(p is not None for p in raw_prices):
            return self.fallback.schedule(inputs, cfg)
        explicit_prices = _slot_prices_from_points(
            n, inputs.horizon_start, inputs.dynamic_prices, inputs, cfg,
            full_coverage=True,
        )
        # ponytail: an uncovered slot (partial sensor read) costs at the
        # standard rate rather than being guessed at.
        prices = [p if p is not None else self.fallback.standard_rate for p in raw_prices]
        n_window = int(cfg.window_hours * 2)
        geometry = inputs.geometry
        if geometry is None:
            # Legacy, window-anchored horizon: the horizon *is* the charge
            # cycle, so the selection is exactly the pre-#399 one and no
            # separate cycle view is exposed.
            cheapest = set(sorted(range(n), key=lambda i: prices[i])[:n_window])
            comparison_prices = prices
            cheap_fracs = tuple(1.0 if i in cheapest else 0.0 for i in range(n))
            cycle: tuple[tuple[datetime, float], ...] = ()
        else:
            # The cheap set is chosen over the charge cycle — the running-or-
            # next window start to the next window start (decision C) — elapsed
            # slots included, so a mid-day or in-window replan selects exactly
            # the slots a window-start replan selected. An elapsed slot prices
            # from the feed, else the standard rate; its mark carries onto the
            # horizon or falls off it (already past). Slots before the window
            # are priced live but never cheap (no daytime charging, #236).
            starts = _cycle_slot_starts(geometry)
            cycle_prices = [
                p if p is not None else self.fallback.standard_rate
                for p in _cycle_slot_prices(starts, inputs.dynamic_prices, inputs, geometry)
            ]
            cheapest = set(
                sorted(range(len(starts)), key=lambda j: cycle_prices[j])[:n_window]
            )
            comparison_prices = cycle_prices
            cheap_fracs = tuple(_carry_cycle_marks(geometry, starts, cheapest, inputs))
            cycle = tuple(
                (start, 1.0 if j in cheapest else 0.0) for j, start in enumerate(starts)
            )
        overnight_average = (
            sum(comparison_prices[i] for i in cheapest) / len(cheapest)
            if cheapest else None
        )
        controlled = _controlled_windows(
            inputs.dispatches, cfg.window_start, cfg.window_end,
            inputs.now.tzinfo if inputs.now is not None else None,
        )
        return TariffSchedule(
            cheap_rate=self.fallback.cheap_rate,
            standard_rate=self.fallback.standard_rate,
            export_rate=self.fallback.export_rate,
            window_hours=cfg.window_hours,
            window_start=cfg.window_start,
            prices=tuple(prices),
            explicit_import_prices=tuple(explicit_prices),
            overnight_average_price=overnight_average,
            cheap_fracs=cheap_fracs,
            controlled_windows=controlled,
            cycle_cheap_slots=cycle,
        )


@dataclass(frozen=True)
class OctopusIntelligentProvider:
    """Octopus Intelligent: dispatch windows + per-slot prices from the Octopus API.

    Dispatch/cheap-window costing is identical to ``fallback`` (the same
    ``_cheap_fractions``/``_controlled_windows`` folding as the fixed
    provider) — dispatches are supplier-controlled cheap windows exactly as
    they are today, per spec. The only thing this provider adds is live
    per-slot import prices (``inputs.dynamic_prices``, sourced from the
    Octopus standard-unit-rates API rather than a generic HA sensor) laid
    over that same schedule, for accurate cost reporting. Falls back to
    ``fallback`` verbatim whenever there's no v2 slot horizon or no usable
    slot price. That fallback uses current account agreement rates when available,
    otherwise configured rates; neither changes cheap timing. An API hiccup
    degrades a plan, it never blocks one.
    """

    fallback: FixedTariffProvider

    def schedule(self, inputs: PlannerInputs, cfg: PlannerConfig) -> TariffSchedule:
        base = self.fallback.schedule(inputs, cfg)
        if inputs.load_slots is None or not inputs.dynamic_prices:
            return base
        raw_prices = _slot_prices_from_points(
            len(inputs.load_slots), inputs.horizon_start, inputs.dynamic_prices, inputs, cfg
        )
        if not any(p is not None for p in raw_prices):
            return base
        prices = tuple(
            p if p is not None else self.fallback.standard_rate for p in raw_prices
        )
        return replace(base, prices=prices)


def _event_export_prices(
    n_slots: int,
    horizon_start: datetime | None,
    event: FlexibilityEvent | None,
    default_rate: float,
    inputs: PlannerInputs,
    cfg: PlannerConfig,
) -> tuple[float, ...]:
    """Price only the part of the slot horizon covered by an export event."""
    prices = [default_rate] * n_slots
    if horizon_start is None or event is None or event.direction != "export":
        return tuple(prices)
    geometry = inputs.geometry_for(cfg)
    absolute = inputs.geometry is not None
    origin = inputs.now if absolute and inputs.now is not None else horizon_start
    start = _hours_since(origin, event.start, absolute=absolute)
    end = _hours_since(origin, event.end, absolute=absolute)
    for i in range(n_slots):
        slot_start = (
            _hours_since(origin, geometry.slot_starts[i], absolute=absolute)
            if geometry is not None else i * 0.5
        )
        slot_end = slot_start + 0.5
        if max(start, slot_start) < min(end, slot_end):
            prices[i] = event.rate_gbp_kwh
    return tuple(prices)


@dataclass(frozen=True)
class AxleTariffProvider:
    """Overlay a validated Axle export event on the existing tariff schedule."""

    fallback: TariffProvider
    event_rate_gbp_kwh: float | None = None

    def schedule(self, inputs: PlannerInputs, cfg: PlannerConfig) -> TariffSchedule:
        base = self.fallback.schedule(inputs, cfg)
        if inputs.load_slots is None:
            return base
        default_rate = base.export_rate
        event = inputs.flexibility_event
        if event is not None and self.event_rate_gbp_kwh is not None:
            event = replace(event, rate_gbp_kwh=self.event_rate_gbp_kwh)
        return replace(
            base,
            export_prices=_event_export_prices(
                len(inputs.load_slots),
                inputs.horizon_start,
                event,
                default_rate,
                inputs,
                cfg,
            ),
        )
