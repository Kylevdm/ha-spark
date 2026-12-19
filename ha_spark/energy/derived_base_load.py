"""Derived base-load history from HA component energy statistics.

ADR-0001: base load is what the house consumes with the plannable sources and
sinks stripped out (no battery charging, no EV charging). It is *derived* by
energy balance, never trusted from a single user-supplied sensor, because the
sensor cannot tell "the house is heavy" from "the battery is charging" — so
training on it teaches the planner to chase its own overnight setpoints.

Per hour, the formula is:

    base = grid_import - grid_export + solar_generation
           + battery_discharge - battery_charge - ev_charge

The balance is pure over canonical-direction kWh series. Grid import is
required. Optional gaps contribute zero, but an unsupported unit refuses
the derivation: treating a misconfigured meter as absent would bias the
forecast. Missing grid-import hours and implausible balances are carried
with zero change (see "Implausible base-load hour" in CONTEXT.md), so an
upsert by ``(statistic_id, start)`` never leaves a stale row inside the span.

Both the source-entity path (``ha-spark backfill-load --from``) and this
derived path write the same external id (``ha_spark:house_load``) so the
forecast chain consumes the result unchanged — no need to repoint
``consumption_energy_entity`` between paths. The two paths remain
mutually exclusive at the CLI level: choose one or the other, never both.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from math import isfinite

from ha_spark.config import Settings
from ha_spark.energy.onboarding import (
    BACKFILL_NAME,
    BACKFILL_STATISTIC_ID,
    ENERGY_FACTORS,
    POWER_FACTORS,
    SUPPORTED_UNITS,
    statistic_unit,
    to_import_stats,
)
from ha_spark.energy.topology import Topology, effective_limits
from ha_spark.ha.statistics import (
    clear_statistics,
    import_statistics,
    list_statistic_ids,
    statistics_during_period,
)
from ha_spark.logging import get_logger

log = get_logger(__name__)

# Re-export so the derived path can talk about its target without re-declaring
# the same constant. Both paths write to ``ha_spark:house_load``; the user
# never has to repoint ``consumption_energy_entity``.
__all__ = [
    "BACKFILL_STATISTIC_ID",
    "BACKFILL_NAME",
    "COMPONENTS",
    "REQUIRED_COMPONENTS",
    "ROLLING_WINDOW_HOURS",
    "DEFAULT_BASE_LOAD_CEILING_KW",
    "base_load_ceiling_kw",
    "site_base_load_ceiling_kw",
    "ComponentSpec",
    "ComponentSeries",
    "DeriveResult",
    "DerivedBackfillResult",
    "derive_base_load",
    "derive_specs_from_settings",
    "build_component_series",
    "import_rows_for",
    "last_imported_sum",
    "latest_target_before",
    "backfill_derived_load",
    "RebuildError",
    "rebuild_derived_load",
    "rerive_trailing_window",
]

# Component canonical-direction names. Used as keys in derive_base_load and
# surfaced in the per-component coverage report.
COMPONENTS: tuple[str, ...] = (
    "grid_import",
    "grid_export",
    "solar_generation",
    "battery_charge",
    "battery_discharge",
    "ev_charge",
)
REQUIRED_COMPONENTS: frozenset[str] = frozenset({"grid_import"})

# Trailing window the scheduled run re-derives each cycle.
ROLLING_WINDOW_HOURS = 48

# Physical ceiling on one hour's derived base load, in kW: the site cannot
# draw more than its grid import limit plus its battery discharge limit.
# When the limits are incomplete, the 100 A single-supply equivalent
# (240 V x 100 A) stands in.
DEFAULT_BASE_LOAD_CEILING_KW = 24.0

ANCHOR_LOOKUP_DAYS = 7
_RECORDER_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class ComponentSeries:
    """One component's hourly kWh, already in canonical direction (positive = canonical flow)."""

    entity_id: str
    hourly: dict[datetime, float]  # start_utc -> hourly kWh (positive canonical)
    rejected_rows: int = 0  # non-finite rows dropped at build time

    def coverage(self) -> tuple[datetime | None, datetime | None]:
        if not self.hourly:
            return None, None
        starts = sorted(self.hourly)
        return starts[0], starts[-1]


@dataclass(frozen=True)
class DeriveResult:
    """Output of :func:`derive_base_load` — pure, no IO."""

    hourly: list[tuple[datetime, float]]  # base-load hourly kWh, sorted by start
    degradation: list[str] = field(default_factory=list)  # human-readable notes
    negative_clamped: int = 0  # count of hours where base was clamped to 0
    skipped_hours: int = 0  # span hours with no grid-import row (carried)
    implausible_hours: int = 0  # hours above the ceiling (carried)
    coverage: dict[str, tuple[datetime | None, datetime | None]] = field(default_factory=dict)


def base_load_ceiling_kw(topology: Topology | None) -> float:
    """The site's physical per-hour base-load ceiling in kW.

    The import budget of every connection plus the discharge budget of every
    bank, both from ``effective_limits`` (the same validated owner limits
    the writer uses). Use the default if any connection or bank has no
    positive effective limit, or if any inverter is unconfirmed: a partial
    sum could discard valid hours. An hour above the ceiling is an
    *implausible base-load hour* (CONTEXT.md).
    """
    if topology is None or any(not inverter.confirmed for inverter in topology.inverters):
        return DEFAULT_BASE_LOAD_CEILING_KW
    limits = effective_limits(topology)
    if any(connection.import_kw <= 0 for connection in limits.connections) or any(
        bank.discharge_kw <= 0 for bank in limits.banks
    ):
        return DEFAULT_BASE_LOAD_CEILING_KW
    return sum(connection.import_kw for connection in limits.connections) + sum(
        bank.discharge_kw for bank in limits.banks
    )


def site_base_load_ceiling_kw(settings: Settings) -> float:
    """The ceiling for this site, from the accepted topology record in force.

    The daemon's in-memory record when it has one, else the durable record —
    the same route every other limits consumer already takes; no new setting.
    """
    from ha_spark.devices.execution import execution_context  # deferred: import cycle

    return base_load_ceiling_kw(execution_context().limits_in_force(settings).topology)


def base_load_balance(
    grid_import: float,
    grid_export: float,
    solar_generation: float,
    battery_discharge: float,
    battery_charge: float,
    ev_charge: float,
) -> float:
    """Unclamped energy balance for one interval, in canonical direction."""
    return (
        grid_import - grid_export + solar_generation + battery_discharge
        - battery_charge - ev_charge
    )


def derive_base_load(
    grid_import: ComponentSeries,
    *,
    grid_export: ComponentSeries | None = None,
    solar_generation: ComponentSeries | None = None,
    battery_discharge: ComponentSeries | None = None,
    battery_charge: ComponentSeries | None = None,
    ev_charge: ComponentSeries | None = None,
    ceiling_kw: float | None = None,
    interval_hours: float = 1.0,
    span_start: datetime | None = None,
) -> DeriveResult:
    """Compute per-interval base load by the energy-balance formula.

    Pure: takes already-converted canonical-direction kWh series, returns
    the derived base-load plus a report. ``grid_import`` is required (the
    function raises ``ValueError`` when it has no rows at all). The span is
    every interval from ``span_start`` (default: the first grid-import row)
    to the last grid-import row; an interval inside the span with no
    grid-import row is *carried* — a zero-change row — so a rewritten
    window never keeps a stale row. Intervals present in ``grid_import``
    but missing from an optional component contribute zero (important for
    pre-device history).

    ``ceiling_kw`` is the site's physical per-hour ceiling
    (:func:`base_load_ceiling_kw`); the default stands in when omitted. An
    hour whose balance exceeds ``ceiling_kw * interval_hours`` is an
    implausible base-load hour and is carried, never clamped to the ceiling
    and never estimated; the count and the ceiling appear in the
    degradation notes. ``interval_hours`` makes the slot length explicit
    (hourly by default; a half-hour slot can hold at most half as much),
    and a span step of that length walks the window. An hour exactly at
    the ceiling is valid.

    The returned :attr:`DeriveResult.coverage` map reports a real
    ``(earliest, latest)`` hour range for *every* configured component
    (even one with no rows — its range is ``(None, None)`` and the report
    states it as "none") so the operator can see which components
    contributed data to the derivation and which are absent or short.
    """
    if not grid_import.hourly:
        raise ValueError(
            "Grid import component has no hourly rows; cannot derive base load"
        )
    step = timedelta(hours=interval_hours)
    if step <= timedelta(0):
        raise ValueError("interval_hours must be a positive number of hours")
    ceiling = ceiling_kw if ceiling_kw is not None else DEFAULT_BASE_LOAD_CEILING_KW
    slot_ceiling_kwh = ceiling * interval_hours
    degradation: list[str] = []

    all_components: dict[str, ComponentSeries | None] = {
        "grid_import": grid_import,
        "grid_export": grid_export,
        "solar_generation": solar_generation,
        "battery_discharge": battery_discharge,
        "battery_charge": battery_charge,
        "ev_charge": ev_charge,
    }
    coverage: dict[str, tuple[datetime | None, datetime | None]] = {
        name: comp.coverage() if comp is not None else (None, None)
        for name, comp in all_components.items()
    }
    for name, comp in all_components.items():
        if comp is None:
            degradation.append(
                f"component '{name}' not configured — omitted, treated as zero"
            )

    negative_clamped = 0
    skipped_hours = 0
    implausible_hours = 0
    nonfinite_hours = 0
    last = max(grid_import.hourly)
    hourly: list[tuple[datetime, float]] = []
    cursor = span_start if span_start is not None else min(grid_import.hourly)
    while cursor <= last:
        gi = grid_import.hourly.get(cursor)
        if gi is None:
            # No grid-import row: carry the hour (change 0, prior sum
            # preserved) so a rewritten window holds no stale row.
            skipped_hours += 1
            hourly.append((cursor, 0.0))
            cursor += step
            continue
        ge = grid_export.hourly.get(cursor, 0.0) if grid_export else 0.0
        sol = solar_generation.hourly.get(cursor, 0.0) if solar_generation else 0.0
        bd = battery_discharge.hourly.get(cursor, 0.0) if battery_discharge else 0.0
        bc = battery_charge.hourly.get(cursor, 0.0) if battery_charge else 0.0
        ev = ev_charge.hourly.get(cursor, 0.0) if ev_charge else 0.0
        raw = base_load_balance(gi, ge, sol, bd, bc, ev)
        change = 0.0
        if not isfinite(raw):
            nonfinite_hours += 1
        elif raw < 0:
            negative_clamped += 1
        elif round(raw - slot_ceiling_kwh, 6) > 0:
            implausible_hours += 1
        else:
            rounded = round(raw, 4)
            change = rounded if rounded <= slot_ceiling_kwh else raw
        hourly.append((cursor, change))
        cursor += step
    if skipped_hours:
        degradation.append(
            f"{skipped_hours} hour(s) had no grid-import row — carried with zero change"
        )
    if implausible_hours:
        degradation.append(
            f"{implausible_hours} implausible base-load hour(s) above the "
            f"{slot_ceiling_kwh:g} kWh/{interval_hours:g}h ceiling — carried with zero change"
        )
    if nonfinite_hours:
        degradation.append(f"{nonfinite_hours} non-finite base-load balance(s) — carried")
    return DeriveResult(
        hourly=hourly,
        degradation=degradation,
        negative_clamped=negative_clamped,
        skipped_hours=skipped_hours,
        implausible_hours=implausible_hours,
        coverage=coverage,
    )


def import_rows_for(
    hourly: list[tuple[datetime, float]], *, start_sum: float = 0.0
) -> list[dict[str, object]]:
    """Build the cumulative-sum recorder rows for a derived hourly series.

    A leading carried row must preserve the anchor even if the existing
    statistic's sum has more precision than a new sum would be stored with.
    """
    rows: list[dict[str, object]] = to_import_stats(hourly, start_sum=start_sum)
    for row in rows:
        if row["state"] != 0.0:
            break
        row["sum"] = start_sum
    return rows


def last_imported_sum(rows: list[dict[str, object]]) -> tuple[datetime, float] | None:
    """Pick the last row's (start, cumulative sum) so the rolling rerive can anchor.

    HA does not expose a single-shot "max(sum)" for an external statistic;
    the smallest suitable helper is to ask the caller to pass the last row
    from a recent ``statistics_during_period`` pull (which the existing
    backfill already needs for hourly rows). Returns ``None`` when no rows.
    """
    if not rows:
        return None
    last = max(rows, key=lambda r: float(r.get("start") or 0.0))  # type: ignore[arg-type]
    raw_start: object = last.get("start")
    raw_sum: object = last.get("sum")
    if raw_start is None or raw_sum is None:
        return None
    return datetime.fromtimestamp(float(raw_start) / 1000, UTC), float(raw_sum)  # type: ignore[arg-type]


def latest_target_before(
    rows: list[dict[str, object]], before: datetime
) -> tuple[datetime, float] | None:
    """Latest target row strictly before ``before``, used as the rerive anchor.

    A row inside the recompute window cannot anchor the cumulative sum,
    because the rerive will overwrite it (the recorder upserts by start);
    only a row *before* the window lets the running total continue forward
    without double-counting or losing prior history. Returns ``None`` when
    no row in ``rows`` precedes ``before``.
    """
    candidates: list[tuple[datetime, float]] = []
    for row in rows:
        raw_start: object = row.get("start")
        raw_sum: object = row.get("sum")
        if raw_start is None or raw_sum is None:
            continue
        start_ms = float(raw_start)  # type: ignore[arg-type]
        total = float(raw_sum)  # type: ignore[arg-type]
        if not isfinite(start_ms) or not isfinite(total):
            continue  # a NaN or infinite sum is no anchor
        start = datetime.fromtimestamp(start_ms / 1000, UTC)
        if start < before:
            candidates.append((start, total))
    if not candidates:
        return None
    return max(candidates, key=lambda pair: pair[0])


def derive_specs_from_settings(settings: Settings) -> dict[str, ComponentSpec]:
    """Map the flat ``derive_*_entity`` / ``derive_invert_*`` Settings to ComponentSpecs.

    Single source of truth for the per-component entity-id / invert-flag
    pair: both the ``backfill-load --derive`` CLI path and the scheduler's
    rolling rerive read from here so they cannot drift.

    Grid import is always included (even with a blank entity id) so the
    call site can report the clearer "required component missing" error
    rather than a generic "no grid import in specs". Optional components
    with a blank entity id are omitted; ``derive_base_load`` degrades
    those with an "omitted" note in the report.
    """
    pairs: tuple[tuple[str, str, str], ...] = (
        ("grid_import", "derive_grid_import_entity", "derive_invert_grid_import"),
        ("grid_export", "derive_grid_export_entity", "derive_invert_grid_export"),
        (
            "solar_generation",
            "derive_solar_generation_entity",
            "derive_invert_solar_generation",
        ),
        (
            "battery_charge",
            "derive_battery_charge_entity",
            "derive_invert_battery_charge",
        ),
        (
            "battery_discharge",
            "derive_battery_discharge_entity",
            "derive_invert_battery_discharge",
        ),
        ("ev_charge", "derive_ev_charge_entity", "derive_invert_ev_charge"),
    )
    specs: dict[str, ComponentSpec] = {}
    for name, ent_field, inv_field in pairs:
        entity_id = str(getattr(settings, ent_field) or "")
        invert = bool(getattr(settings, inv_field))
        if entity_id or name == "grid_import":
            specs[name] = ComponentSpec(entity_id=entity_id, invert=invert)
    return specs


# --- integration with HA long-term statistics ---


@dataclass(frozen=True)
class ComponentSpec:
    """The configured statistic id + invert flag for one component."""

    entity_id: str
    invert: bool = False


def build_component_series(
    spec: ComponentSpec,
    raw_rows: list[dict[str, object]],
    unit: str,
) -> ComponentSeries:
    """Convert one component's raw hourly rows to a canonical-direction series.

    Unit handling stays in one place (``POWER_FACTORS`` / ``ENERGY_FACTORS``
    in ``energy/onboarding.py``) — the same constants the source-entity
    backfill uses — but here we deliberately *do not* clamp negatives to
    zero before applying the invert flag. The legacy
    ``hourly_kwh_from_stats`` clamps for the source-entity path (where a
    negative reading is genuinely a sensor error and should be erased);
    for the derived path a signed / net sensor (e.g. "net_battery"
    reporting +kWh during charge and −kWh during discharge) needs its
    sign preserved so an explicit ``invert=True`` flips it to a positive
    canonical contribution. Clamping before invert was silently zeroing
    every positive source once invert was set; the formula's
    ``negative_clamped`` counter now reports any sign-convention warning
    it actually produces, instead of always-zero contributions hiding it.
    """
    if unit in POWER_FACTORS:
        factor, key = POWER_FACTORS[unit], "mean"
    elif unit in ENERGY_FACTORS:
        factor, key = ENERGY_FACTORS[unit], "change"
    else:
        raise ValueError(
            f"Unsupported unit {unit!r} for {spec.entity_id}; "
            f"need one of {sorted(SUPPORTED_UNITS)}"
        )
    sign = -1.0 if spec.invert else 1.0
    hourly: dict[datetime, float] = {}
    rejected = 0
    for row in raw_rows:
        raw_start: object = row.get("start")
        value: object = row.get(key)
        if raw_start is None or value is None:
            continue
        start_ms = float(raw_start)  # type: ignore[arg-type]
        reading = float(value)  # type: ignore[arg-type]
        if not isfinite(start_ms) or not isfinite(reading):
            # NaN or infinity in a timestamp or value is not a reading: drop
            # the row (a dropped grid-import hour is later carried; a dropped
            # optional value counts as missing, i.e. zero).
            rejected += 1
            continue
        start = datetime.fromtimestamp(start_ms / 1000, UTC)
        # Preserve the sign of the raw reading through the conversion.
        hourly[start] = round(reading * factor * sign, 4)
    return ComponentSeries(entity_id=spec.entity_id, hourly=hourly, rejected_rows=rejected)


async def _fetch_component(
    settings: Settings, spec: ComponentSpec, start: datetime
) -> ComponentSeries | None:
    """Fetch hourly rows; return None for missing metadata, reject unsupported units."""
    metas = await list_statistic_ids(
        settings.ha_websocket_url, settings.auth_token, timeout=settings.ha_timeout
    )
    meta = next((m for m in metas if m.get("statistic_id") == spec.entity_id), None)
    if meta is None:
        return None
    unit = statistic_unit(meta)
    rows = await statistics_during_period(
        settings.ha_websocket_url,
        settings.auth_token,
        spec.entity_id,
        start,
        period="hour",
        timeout=settings.ha_timeout,
    )
    return build_component_series(spec, rows, unit)


def missing_ev_component_note(settings: Settings, *, dispatch_seen: bool = False) -> str | None:
    if settings.derive_ev_charge_entity:
        return None
    if settings.tariff_provider == "octopus_intelligent":
        reason = "octopus_intelligent is configured"
    elif dispatch_seen:
        reason = "an EV dispatch was seen"
    else:
        return None
    return f"{reason} but derive_ev_charge_entity is unset — EV charging counts as base load"


async def _gather_components(
    settings: Settings,
    specs: dict[str, ComponentSpec],
    start: datetime,
) -> tuple[dict[str, ComponentSeries], list[str]]:
    """Fetch and convert every configured component.

    Missing metadata → degradation note, no series returned for that
    component. An unsupported unit on any configured component propagates
    as ``ValueError`` — the caller decides whether to refuse the whole
    derivation (a wrong unit must never be silently counted as zero).
    Non-finite rows are dropped at build time and counted in the notes.
    """
    series: dict[str, ComponentSeries] = {}
    notes: list[str] = []
    for name, spec in specs.items():
        if not spec.entity_id:
            notes.append(f"component '{name}' not configured — treated as zero")
            continue
        comp = await _fetch_component(settings, spec, start)
        if comp is None or (name != "grid_import" and not comp.hourly and not comp.rejected_rows):
            notes.append(
                f"component '{name}' ({spec.entity_id}) has no long-term statistics — "
                "treated as zero"
            )
            continue
        if comp.rejected_rows:
            notes.append(
                f"component '{name}' ({spec.entity_id}): {comp.rejected_rows} "
                "non-finite row(s) rejected — counted as missing"
            )
        series[name] = comp
    return series, notes


@dataclass(frozen=True)
class DerivedBackfillResult:
    """A derived backfill run: rows + degradation report + coverage ranges."""

    rows_imported: int
    span: str  # human date range
    degradation: list[str]  # per-component notes + sign warnings
    negative_clamped: int
    coverage: dict[str, tuple[datetime | None, datetime | None]]


def _coverage_line(
    coverage: dict[str, tuple[datetime | None, datetime | None]]
) -> str:
    """One-line per-component coverage summary (None when not configured)."""
    lines: list[str] = []
    for name in COMPONENTS:
        start, end = coverage.get(name, (None, None))
        if start is None and end is None:
            lines.append(f"{name}=none")
            continue
        lines.append(f"{name}={start:%Y-%m-%d %H:%M}..{end:%Y-%m-%d %H:%M}")
    return "; ".join(lines)


def _format_degradation(
    notes: list[str],
    *,
    negative_clamped: int,
    coverage: dict[str, tuple[datetime | None, datetime | None]],
) -> list[str]:
    """Format the backfill report lines: degradation notes + sign warning + coverage."""
    out = list(notes)
    if negative_clamped:
        out.append(
            f"{negative_clamped} hour(s) had a negative derived base; "
            "clamped to zero — check component invert flags"
        )
    out.append("coverage: " + _coverage_line(coverage))
    return out


async def backfill_derived_load(
    settings: Settings,
    specs: dict[str, ComponentSpec],
    *,
    statistic_id: str,
    statistic_name: str,
    start: datetime,
) -> DerivedBackfillResult:
    """Fetch each configured component and import the derived base-load series.

    ``specs`` is the full mapping (all six components; missing ones contribute
    zero). Grid import is required — the function raises ``ValueError``
    when it is unconfigured, has no statistics, or has no rows.
    """
    rows, report = await _prepare_history(settings, specs, start, require_all=False)
    await _import_history(settings, statistic_id, statistic_name, rows)
    return report


def _check_coverage(
    specs: dict[str, ComponentSpec], series: dict[str, ComponentSeries],
) -> list[str]:
    """Refuse a component that would silently count as zero; report smaller gaps.

    A late start is normal (pre-device history). A component that stops long
    before grid import ends, or never overlaps it, is not.
    """
    grid = series["grid_import"].hourly
    notes: list[str] = []
    for name, spec in specs.items():
        if not spec.entity_id:
            continue
        hours = series[name].hourly if name in series else {}
        if not hours or not grid:
            raise RebuildError(f"Nothing cleared: no readable statistics for {name}")
        if (min(hours) > max(grid)
                or max(grid) - max(hours) > timedelta(hours=ROLLING_WINDOW_HOURS)):
            raise RebuildError(f"Nothing cleared: {name} statistics stop before grid import's")
        gaps = sum(1 for hour in grid if min(hours) <= hour and hour not in hours)
        if gaps and name != "grid_import":
            notes.append(f"component '{name}' has no row for {gaps} hour(s) — counted as zero")
    return notes


async def _prepare_history(
    settings: Settings, specs: dict[str, ComponentSpec], start: datetime, *, require_all: bool,
) -> tuple[list[dict[str, object]], DerivedBackfillResult]:
    grid_spec = specs.get("grid_import")
    if grid_spec is None or not grid_spec.entity_id:
        raise ValueError(
            "Grid import component (derive_grid_import_entity) is required for "
            "derived base load; configure it or use --from for source-entity backfill"
        )

    series, notes = await _gather_components(settings, specs, start)
    if ev_note := missing_ev_component_note(settings):
        notes.append(ev_note)
    grid_import = series.get("grid_import")
    if grid_import is None:
        raise ValueError(
            f"Grid import component {grid_spec.entity_id} could not be read; "
            "check long-term statistics availability and unit (W/kW/kWh/Wh)"
        )

    if require_all:
        notes.extend(_check_coverage(specs, series))

    result = derive_base_load(
        grid_import,
        grid_export=series.get("grid_export"),
        solar_generation=series.get("solar_generation"),
        battery_discharge=series.get("battery_discharge"),
        battery_charge=series.get("battery_charge"),
        ev_charge=series.get("ev_charge"),
        ceiling_kw=site_base_load_ceiling_kw(settings),
    )

    rows = import_rows_for(result.hourly)
    if not rows:
        raise ValueError("No derived base-load rows")
    first, _ = result.hourly[0]
    last, _ = result.hourly[-1]
    return rows, DerivedBackfillResult(
        rows_imported=len(rows),
        span=f"{first:%Y-%m-%d %H:%M} .. {last:%Y-%m-%d %H:%M} UTC",
        degradation=_format_degradation(
            [*notes, *result.degradation],
            negative_clamped=result.negative_clamped,
            coverage=result.coverage,
        ),
        negative_clamped=result.negative_clamped,
        coverage=result.coverage,
    )


async def _import_history(
    settings: Settings, statistic_id: str, statistic_name: str, rows: list[dict[str, object]],
) -> None:
    await import_statistics(
        settings.ha_websocket_url,
        settings.auth_token,
        statistic_id=statistic_id,
        name=statistic_name,
        unit_of_measurement="kWh",
        stats=rows,
        timeout=max(settings.ha_timeout, 60.0),
    )


_history_lock = asyncio.Lock()
_rebuilding = False  # Includes waiting for an in-flight rolling refresh.


class RebuildError(RuntimeError):
    """Safe to return over the daemon channel, unlike recorder exceptions."""


async def rebuild_derived_load(
    settings: Settings, *, statistic_id: str = BACKFILL_STATISTIC_ID,
) -> DerivedBackfillResult:
    global _rebuilding
    if statistic_id != BACKFILL_STATISTIC_ID:
        raise ValueError(f"Can only replace {BACKFILL_STATISTIC_ID}")
    if _rebuilding:
        raise RebuildError("Base-load rebuild already running")
    _rebuilding = True
    try:
        async with _history_lock:
            try:
                specs = derive_specs_from_settings(settings)
                if any(spec.entity_id == statistic_id for spec in specs.values()):
                    raise RebuildError(
                        f"Nothing cleared: {statistic_id} can't be one of its own components"
                    )
                rows, report = await _prepare_history(
                    settings, specs, _RECORDER_EPOCH, require_all=True,
                )
            except RebuildError:
                raise
            except Exception:
                raise RebuildError(
                    "Nothing cleared: check grid import and all configured components for "
                    "readable statistics and supported units; no history could be derived"
                ) from None
            failed = False
            try:
                await clear_statistics(
                    settings.ha_websocket_url, settings.auth_token,
                    statistic_id=statistic_id, timeout=max(settings.ha_timeout, 60.0),
                )
            except Exception:  # noqa: BLE001 - reported below, after the import
                # A clear whose reply is lost may still run. The recorder works in order, so
                # the import goes out anyway rather than leaving the statistic empty.
                failed = True
            try:
                await _import_history(settings, statistic_id, BACKFILL_NAME, rows)
            except Exception:  # noqa: BLE001 - reported below
                failed = True
            if failed:
                raise RebuildError(
                    "The rebuild was not confirmed: base-load history may be missing, partial or "
                    "still hold old rows. Run the same command again."
                )
            return report
    finally:
        _rebuilding = False


def _ceil_hour(moment: datetime) -> datetime:
    """The first whole hour at or after ``moment`` (UTC hour boundaries)."""
    floor = moment.replace(minute=0, second=0, microsecond=0)
    return floor if floor == moment else floor + timedelta(hours=1)


async def rerive_trailing_window(
    settings: Settings,
    specs: dict[str, ComponentSpec],
    *,
    statistic_id: str,
    statistic_name: str,
    window_hours: int = ROLLING_WINDOW_HOURS,
    dispatch_seen: bool = False,
) -> DerivedBackfillResult | None:
    """Recompute the trailing window from current component statistics.

    Late-arriving or corrected component rows inside the window must
    overwrite the existing target rows in that window so the consumer
    never trains on a stale base load (component stats settle over
    hours, not instantly). The rewritten span is every hour from the
    first whole hour of the window to the last grid-import hour; each
    hour is either derived or carried, so no stale row survives. The
    cumulative ``sum`` anchors on the latest target row strictly *before*
    the span — a row inside the window cannot anchor because this rerive
    will overwrite it — and a target with rows but no anchor is left
    untouched with a warning. A fresh target can start at zero.

    Returns ``None`` when grid import is unconfigured (caller logs and
    continues — the no-grid-import skip path stays intact). An unsupported
    component unit returns a zero-row result carrying the reason. Other
    failures propagate to the caller, which catches and logs; this helper
    is best-effort and must never block the scheduled plan.
    """
    if _rebuilding or _history_lock.locked():
        note = "Base-load writer busy; the next plan run refreshes the trailing window"
        return DerivedBackfillResult(0, "", [note], 0, {})
    async with _history_lock:
        return await _refresh_window(
            settings, specs, statistic_id, statistic_name, window_hours, dispatch_seen,
        )


async def _refresh_window(
    settings: Settings, specs: dict[str, ComponentSpec], statistic_id: str,
    statistic_name: str, window_hours: int, dispatch_seen: bool,
) -> DerivedBackfillResult | None:
    grid_spec = specs.get("grid_import")
    if grid_spec is None or not grid_spec.entity_id:
        return None

    ev_note = missing_ev_component_note(settings, dispatch_seen=dispatch_seen)
    notes = [ev_note] if ev_note else []
    span_start = _ceil_hour(datetime.now(UTC) - timedelta(hours=window_hours))

    # Search recent history first. On a miss, look back to the recorder epoch:
    # a backfill horizon cannot distinguish an older target from an empty one.
    anchor_rows = await statistics_during_period(
        settings.ha_websocket_url,
        settings.auth_token,
        statistic_id,
        span_start - timedelta(days=ANCHOR_LOOKUP_DAYS),
        period="hour",
        timeout=settings.ha_timeout,
        end_time=span_start,
    )
    anchor = latest_target_before(anchor_rows, span_start)
    if anchor is None:
        wide_rows = await statistics_during_period(
            settings.ha_websocket_url,
            settings.auth_token,
            statistic_id,
            _RECORDER_EPOCH,
            period="hour",
            timeout=settings.ha_timeout,
        )
        anchor = latest_target_before(wide_rows, span_start)
        if anchor is None and (anchor_rows or wide_rows):
            note = (
                f"{statistic_id} has rows but no usable sum before the recompute window; "
                "not rewriting without an anchor. Rolling refresh will resume once usable "
                "history is older than the window; run a full backfill if this persists"
            )
            log.warning("Derived base-load rerive: %s", note)
            return DerivedBackfillResult(
                rows_imported=0,
                span="",
                degradation=[*notes, note],
                negative_clamped=0,
                coverage={},
            )

    try:
        series, component_notes = await _gather_components(settings, specs, span_start)
    except ValueError as exc:
        note = f"derived base load refused: {exc}"
        log.warning("Derived base-load rerive: %s", note)
        return DerivedBackfillResult(
            rows_imported=0,
            span="",
            degradation=[*notes, note],
            negative_clamped=0,
            coverage={},
        )
    notes.extend(component_notes)
    grid_import = series.get("grid_import")
    if grid_import is None or not any(start >= span_start for start in grid_import.hourly):
        return DerivedBackfillResult(
            rows_imported=0,
            span="",
            degradation=[
                *notes, f"grid import {grid_spec.entity_id} unreadable; skipping rolling rerive"
            ],
            negative_clamped=0,
            coverage={},
        )

    derived = derive_base_load(
        grid_import,
        grid_export=series.get("grid_export"),
        solar_generation=series.get("solar_generation"),
        battery_discharge=series.get("battery_discharge"),
        battery_charge=series.get("battery_charge"),
        ev_charge=series.get("ev_charge"),
        ceiling_kw=site_base_load_ceiling_kw(settings),
        span_start=span_start,
    )
    hourly = derived.hourly
    start_sum = anchor[1] if anchor is not None else 0.0
    rows = import_rows_for(hourly, start_sum=start_sum)
    await _import_history(settings, statistic_id, statistic_name, rows)
    first, _ = hourly[0]
    last, _ = hourly[-1]
    return DerivedBackfillResult(
        rows_imported=len(rows),
        span=f"{first:%Y-%m-%d %H:%M} .. {last:%Y-%m-%d %H:%M} UTC",
        degradation=_format_degradation(
            [*notes, *derived.degradation],
            negative_clamped=derived.negative_clamped,
            coverage=derived.coverage,
        ),
        negative_clamped=derived.negative_clamped,
        coverage=derived.coverage,
    )
