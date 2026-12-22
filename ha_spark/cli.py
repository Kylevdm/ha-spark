"""ha-spark: a local-first energy planner and agent for Home Assistant.

Reads live state over the HA REST/WebSocket APIs, plans the overnight battery
charge deterministically, and (per the site operating mode) applies it to the inverter.
Runtime owner inputs live in the settings document and secrets file. Bootstrap
credentials and the development data path come from the environment.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import signal
import sys
from dataclasses import asdict
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from getpass import getpass
from pathlib import Path
from typing import Any
from uuid import UUID

import yaml

from ha_spark.api.site_pairing import REPLACE_TEXT
from ha_spark.authority import authority_view, load_authority, retirement_status
from ha_spark.config import _SECRET_OPTION_KEYS, ConfigError, Settings, load_settings
from ha_spark.daemon_channel import (
    MAX_CONFIG_BYTES,
    REFUSED,
    RESPONSE_UNAVAILABLE,
    DaemonAlreadyRunning,
    Duration,
    ModeTarget,
    Reply,
    submit_socket,
)
from ha_spark.dashboard import build_dashboard
from ha_spark.devices import get_device
from ha_spark.devices.inverters.solis_clock import clock_entity, clock_error, describe_error
from ha_spark.energy import habits
from ha_spark.energy.axle_events import window_evidence
from ha_spark.energy.context import KINDS, ContextStore
from ha_spark.energy.derived_base_load import (
    BACKFILL_NAME,
    backfill_derived_load,
    derive_specs_from_settings,
)
from ha_spark.energy.energy_ledger import EnergyLedger
from ha_spark.energy.eval import actual_kwh_by_date
from ha_spark.energy.evening_forecast import EveningForecastStore
from ha_spark.energy.forecast import load_timezone
from ha_spark.energy.ledger import ForecastLedger
from ha_spark.energy.ledger import read_forecast_history as _read_forecast_history
from ha_spark.energy.ledger_repair import claim_repair, run_ledger_repair
from ha_spark.energy.models import ConsumptionInterval
from ha_spark.energy.octopus import OctopusApiError, fetch_consumption, parse_octopus_csv
from ha_spark.energy.onboarding import (
    BACKFILL_LOOKBACK_DAYS,
    BACKFILL_STATISTIC_ID,
    SUPPORTED_UNITS,
    backfill_load,
    statistic_unit,
)
from ha_spark.energy.plan_run import current_plan
from ha_spark.energy.readiness import load_readiness
from ha_spark.energy.readiness_ledger import ReadinessLedger, slot_start
from ha_spark.energy.readiness_measurements import COMPONENTS, ReadinessDays
from ha_spark.energy.report import format_plan
from ha_spark.energy.scheduler import run_forever
from ha_spark.energy.solar_source import (
    NATIVE_PREVIEW_NOTE,
    NATIVE_SOC_PREVIEW_NOTE,
    solar_source_from_store,
)
from ha_spark.energy.sources import _to_float
from ha_spark.energy.stats import (
    LoadAccuracy,
    RangeStats,
    RangeTotals,
    Resolution,
    StatsResult,
    clamp_end,
    compute_stats,
    load_accuracy,
    meter_reconciliation,
    provenance_counts,
    range_bounds,
    solar_accuracy,
    summarise,
)
from ha_spark.energy.store import ConsumptionStore, read_consumption
from ha_spark.energy.v2l import delivered_fraction, load_session, savings
from ha_spark.ha.models import StateChangedEvent
from ha_spark.ha.rest import HomeAssistantRest, HomeAssistantRestError, notify
from ha_spark.ha.state_cache import StateCache
from ha_spark.ha.statistics import list_statistic_ids, statistics_during_period
from ha_spark.ha.websocket import HomeAssistantWebSocket
from ha_spark.health import (
    Status,
    check_load_history,
    exit_code,
    format_report,
    run_health,
    run_repair_health,
)
from ha_spark.logging import setup_logging
from ha_spark.mode_preconditions import entry_preconditions
from ha_spark.onboarding_discover import FieldProposal, propose
from ha_spark.presets import get_preset, preset_names
from ha_spark.router import route_message
from ha_spark.settings_service import ConfigurationRepair, SettingsService


def _print_load_accuracy(accuracy: LoadAccuracy) -> None:
    print("Load accuracy (vs derived base load):")
    if not accuracy.days:
        print("  no recorded forecasts")
        return
    for day in accuracy.days:
        if day.error_kwh is None:
            print(
                f"  {day.day} {day.model}: no daily score "
                f"({day.covered_slots}/{day.total_slots} slots covered)"
            )
        else:
            median = (
                "—" if day.median_error_kwh is None
                else f"{day.median_error_kwh:.2f} kWh"
            )
            print(
                f"  {day.day} {day.model}: daily error {day.error_kwh:.2f} kWh; "
                f"median {median}"
            )
    for model in accuracy.models:
        daily = "—" if model.daily_mae_kwh is None else f"{model.daily_mae_kwh:.2f} kWh"
        shape = "—" if model.shape_mae_kwh is None else f"{model.shape_mae_kwh:.3f} kWh"
        print(
            f"  {model.model}: daily MAE {daily} over {model.days} day(s); "
            f"shape MAE {shape} over {model.shape_slots} slot(s)"
        )


async def _print_solar_accuracy(
    settings: Settings, first: date, last: date, stats: StatsResult, *, show_slots: bool,
) -> None:
    try:
        forecast = await EveningForecastStore(settings.db_path).slots(
            first, last + timedelta(days=1),
        )
    except Exception:
        print("Solar coverage: unavailable (could not read evening-plan forecast)")
        return
    # Sum the same individual errors as the daily scores, rather than comparing
    # forecast and measured range totals (where positive and negative errors cancel).
    accuracy = solar_accuracy(stats, forecast)

    def energy(kwh: float | None) -> str:
        return "—" if kwh is None else f"{kwh:g} kWh"

    if forecast and show_slots:
        print("Evening-plan solar forecast vs measured:")
        for slot in accuracy.slots:
            if slot.forecast is None:
                continue
            band = (
                "" if slot.band_hit is None else f"; P10–P90 {'hit' if slot.band_hit else 'miss'}"
            )
            print(
                f"{slot.start.isoformat(timespec='minutes')} "
                f"P10={energy(slot.forecast.p10_kwh)} P50={energy(slot.forecast.p50_kwh)} "
                f"P90={energy(slot.forecast.p90_kwh)} measured={energy(slot.measured_kwh)} "
                f"error={energy(slot.error_kwh)}{band}"
            )
    print(
        f"Solar accuracy: MAE={energy(accuracy.mae_kwh)}; "
        f"bias (forecast − measured)={energy(accuracy.bias_kwh)}"
    )
    reason = f"; {accuracy.reason}" if accuracy.reason else ""
    print(
        f"Solar coverage: {accuracy.scored_slots}/{accuracy.coverage_slots} slots "
        f"({accuracy.coverage:.1%}){reason}"
    )


def _stats_energy(kwh: float | None) -> str:
    return "—" if kwh is None else f"{kwh:g} kWh"


def _print_slot_flows(stats: RangeStats, tz: tzinfo) -> None:
    for bucket in stats.buckets:
        instant = bucket.start.isoformat(timespec="minutes")
        row = bucket.slot
        if row is None:
            print(f"{instant} gap")
            continue
        flows = [
            f"{name}={_stats_energy(flow.kwh)} ({flow.provenance})"
            if (flow := row.components.get(name)) is not None else f"{name}=— (absent)"
            for name in COMPONENTS
        ]
        rates = "unpriced"
        if row.import_rate is not None and row.export_rate is not None:
            rates = f"import={row.import_rate:g} export={row.export_rate:g} GBP/kWh"
        session: str = row.import_session or "none"
        if row.session_start is not None and row.session_end is not None:
            session += (
                f" [{row.session_start.astimezone(tz).isoformat(timespec='minutes')}, "
                f"{row.session_end.astimezone(tz).isoformat(timespec='minutes')})"
            )
        resolution = (
            "; lower resolution (hourly)"
            if any(flow.provenance == "hourly_backfill" for flow in row.components.values())
            else ""
        )
        print(
            f"{instant} {'; '.join(flows)}; house_load={_stats_energy(row.house_load_kwh)}; "
            f"base_load={_stats_energy(row.base_load_kwh)}"
            f"{' (clamped)' if row.negative_clamped else ''}; "
            f"{rates}; session={session}{resolution}"
        )


def _stats_flows(totals: RangeTotals) -> str:
    energy = totals.energy
    flows = "; ".join(f"{name}={_stats_energy(kwh)}" for name, kwh in energy.components_kwh.items())
    return (f"{flows}; house_load={_stats_energy(energy.house_load_kwh)}; "
            f"base_load={_stats_energy(energy.base_load_kwh)}")


def _stats_money(cost: float | None) -> str:
    return "unknown" if cost is None else f"{cost:.2f} GBP"


def _stats_cost_totals(totals: RangeTotals) -> str:
    return (f"Actual cost={_stats_money(totals.actual_cost)}; "
            f"No-battery cost={_stats_money(totals.no_battery_cost)}; "
            f"Battery savings={_stats_money(totals.battery_savings)}")


async def _cmd_stats(settings: Settings, *, kind: str, at: str | None) -> int:
    tz = load_timezone(settings.timezone)
    now = datetime.now(tz)
    try:
        if at is None:
            day = now.date()
        else:
            day = date.fromisoformat(at)
            if day.isoformat() != at:
                raise ValueError
        start, end = range_bounds(kind, day, tz)
    except (ValueError, OverflowError):
        print("--at must be a valid YYYY-MM-DD date", file=sys.stderr)
        return 2
    ledger = EnergyLedger(settings.db_path)
    try:
        if kind == "all":
            start, _ = range_bounds(kind, now.date(), tz, first_slot=await ledger.first_slot())
            end = now.astimezone(UTC)
        else:
            end = clamp_end(start, end, now)
        rows = await ledger.slots(start - timedelta(minutes=30), end)  # + pricing context
    except Exception:
        print("Could not read energy ledger", file=sys.stderr)
        return 1
    resolution: Resolution = ("slot" if kind == "day"
                              else "day" if kind in ("week", "month", "year")
                              else "month")
    try:
        events, event_rows = await window_evidence(settings.db_path, start, end)
    except Exception:
        print("Could not read Axle event history", file=sys.stderr)
        return 1
    stats = summarise(rows, start, end, tz, resolution, events, event_rows=event_rows)
    if resolution == "slot":
        _print_slot_flows(stats, tz)
    else:
        for bucket in stats.buckets:
            totals = bucket.totals
            hourly = "; lower resolution (hourly)" if totals.lower_resolution else ""
            print(
                f"{bucket.start.date()} {_stats_flows(totals)}; {_stats_cost_totals(totals)}; "
                f"energy coverage={totals.energy_coverage:.1%}; "
                f"cost coverage={totals.cost_coverage:.1%}{hourly}"
            )
    print(f"Totals: {_stats_flows(stats.totals)}")
    print(
        f"Coverage: {stats.totals.covered_slots}/{stats.totals.total_slots} slots "
        f"({stats.totals.energy_coverage:.1%})"
    )
    result = compute_stats(rows, start, end, tz)
    counts = provenance_counts(result)
    gaps = counts.get("gap", 0) + counts.get("absent", 0) + counts.get("rejected", 0)
    print(
        f"Grid import: filled {counts.get('statistics_fill', 0)} (statistics_fill), "
        f"distributed {counts.get('distributed', 0)}, gaps {gaps}"
    )
    if result.buckets:
        first = result.buckets[0].start.date()
        last = result.buckets[-1].start.date()
        try:
            forecasts = await _read_forecast_history(settings.db_path, first, last)
        except Exception:
            print("Load accuracy: unavailable")
        else:
            _print_load_accuracy(load_accuracy(result, forecasts, tz))
        await _print_solar_accuracy(settings, first, last, result, show_slots=resolution == "slot")
    _print_costs(stats, show_slots=resolution == "slot")
    try:
        meter_intervals = await read_consumption(settings.db_path, start, end)
    except Exception:
        print("Meter reconciliation: unavailable (could not read meter history)")
    else:
        reconciliation = meter_reconciliation(result, meter_intervals, tz)

        def percent(fraction: float | None) -> str:
            return "unknown" if fraction is None else f"{fraction:.1%}"

        for local_day, fraction in reconciliation.by_day.items():
            print(f"Meter reconciliation {local_day}: {percent(fraction)}")
        print(
            f"Meter reconciliation for range: {percent(reconciliation.range_fraction)} "
            f"({reconciliation.covered_days}/{len(reconciliation.by_day)} days covered)"
        )
    return 0


def _print_costs(stats: RangeStats, *, show_slots: bool) -> None:
    if show_slots:
        print("Slot costs:")
    for bucket in stats.buckets if show_slots else ():
        slot = bucket.cost
        if slot is None:
            continue
        instant = slot.start.isoformat(timespec="minutes")
        inputs = slot.inputs
        if inputs is None:
            print(f"{instant} unpriced ({slot.reason})")
            continue
        rates = inputs.rates
        session = {"free_electricity": "Free Electricity", "happy_hour": "Happy Hour"}.get(
            rates.import_session or "", "none",
        )
        if rates.session_suppressed_by is not None:
            session += " (" + {
                "hold": "hold", "axle_export": "Axle event", "no_purchase_room": "no purchase room",
            }[rates.session_suppressed_by] + ")"
        if rates.session_remaining_kwh is not None:
            session += f", captured remaining allowance={rates.session_remaining_kwh:g} kWh"
        print(
            f"{instant} import={inputs.grid_import_kwh:g} kWh; "
            f"export={inputs.grid_export_kwh:g} kWh; house={inputs.house_load_kwh:g} kWh; "
            f"solar={inputs.solar_kwh:g} kWh; import_rate={rates.import_rate:g} GBP/kWh; "
            f"export_rate={rates.export_rate:g} GBP/kWh; session={session}; "
            f"free import={inputs.free_import_kwh:g} kWh; "
            f"no-battery import={inputs.no_battery_import_kwh:g} kWh; "
            f"no-battery export={inputs.no_battery_export_kwh:g} kWh; "
            f"no-battery free import={inputs.no_battery_free_import_kwh:g} kWh; "
            f"Axle earnings (estimated)={inputs.axle_earnings:g} GBP; "
            f"Actual cost={_stats_money(slot.actual_cost)}; "
            f"No-battery cost={_stats_money(slot.no_battery_cost)}; "
            f"Battery savings={_stats_money(slot.battery_savings)}"
        )
    print("Actual cost = (import - free import) × import rate - export × export rate "
          "- Axle earnings (estimated)")
    print("No-battery cost = (max(0, house - solar) - no-battery free import) × import rate "
          "- max(0, solar - house) × export rate")
    print("Battery savings = no-battery cost - actual cost (the battery and ha-spark together)")
    print("Standing charges excluded. Free Electricity covers all import; Happy Hour covers up to "
          "16 kWh per booked hour, tracked separately for actual and no-battery import.")
    totals = stats.totals
    print(f"Cost totals: {_stats_cost_totals(totals)}")
    print(
        f"Cost coverage: {totals.priced_slots}/{totals.total_slots} slots "
        f"({totals.cost_coverage:.1%})"
    )
    for day, earnings in stats.axle_earnings_by_day:
        if earnings == 0 and day not in stats.axle_event_days:  # Only days an event touched.
            continue
        print(f"Axle earnings (estimated) {day}: {_stats_money(earnings)}")
    rate = stats.axle.delivery_rate
    print("Axle delivery rate: " + ("unknown" if rate is None else f"{rate:.1%}"))


async def _cmd_exclude_before(settings: Settings, value: str) -> int:
    try:
        cutoff = date.fromisoformat(value)
        if cutoff.isoformat() != value:
            raise ValueError
        await ReadinessDays(settings.db_path).exclude_before(cutoff, settings.timezone)
    except ValueError:
        print("Use YYYY-MM-DD, no later than today in the household time zone", file=sys.stderr)
        return 2
    except Exception:
        print("Could not save readiness exclusion", file=sys.stderr)
        return 1
    print(f"Excluded readiness days before {cutoff} for the base-load rebuild.")
    return 0


async def _cmd_readiness_show(settings: Settings) -> int:
    try:
        result = await load_readiness(settings)
    except Exception:
        print("Could not evaluate readiness evidence", file=sys.stderr)
        return 1
    print(result.model_dump_json(indent=2))
    return 0


async def _cmd_readiness_slots(settings: Settings, *, days: int) -> int:
    """List recorded starts and gaps on household-local calendar days."""
    if days <= 0:
        print("--days must be positive", file=sys.stderr)
        return 2
    tz = load_timezone(settings.timezone)
    now = datetime.now(tz)
    first = now.date() - timedelta(days=days - 1)
    start = datetime.combine(first, time.min, tzinfo=tz).astimezone(UTC)
    end = slot_start(now) + timedelta(minutes=30)
    try:
        rows = {r.slot_start: r for r in await ReadinessLedger(settings.db_path).slots(start, end)}
    except Exception:
        print("Could not read readiness ledger", file=sys.stderr)
        return 1
    for offset in range(days):
        day = first + timedelta(days=offset)
        cursor = datetime.combine(day, time.min, tzinfo=tz).astimezone(UTC)
        stop = min(
            end, datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz).astimezone(UTC)
        )
        starts = []
        while cursor < stop:
            starts.append(cursor)
            cursor += timedelta(minutes=30)
        count = sum(t in rows for t in starts)
        print(f"{day}: {count}/{len(starts)} slots recorded")
        for instant in starts:
            row = rows.get(instant)
            if row is None:
                print(f"  gap {instant.isoformat()}")
            else:
                print(f"  {instant.isoformat()} {row.operating_mode} {row.revision_id}")
    return 0


async def _cmd_readiness_coverage(settings: Settings, *, days: int) -> int:
    """Report saved closed-day provenance and every exclusion, without rejoining."""
    if days <= 0:
        print("--days must be positive", file=sys.stderr)
        return 2
    today = datetime.now(load_timezone(settings.timezone)).date()
    try:
        rows = {row.local_date: row for row in await ReadinessDays(settings.db_path).days()}
    except Exception:
        print("Could not read readiness day snapshots", file=sys.stderr)
        return 1
    for offset in range(days, 0, -1):
        day = today - timedelta(days=offset)
        row = rows.get(day)
        if row is None:
            print(f"{day}: excluded — day snapshot missing (gap)")
            continue
        print(f"{day}: {'qualifying' if row.qualifying else 'excluded'} ({len(row.slots)} slots)")
        for name in COMPONENTS:
            counts = {
                provenance: sum(
                    slot.components[name].provenance == provenance for slot in row.slots
                )
                for provenance in ("measured", "hourly_spread", "substituted", "absent")
            }
            print(f"  {name}: " + " ".join(f"{key}={value}" for key, value in counts.items()))
        for reason in row.reasons:
            print(f"  {reason}")
    return 0


async def _cmd_v2l(settings: Settings) -> int:
    """Print the live V2L tally: current power, session energy, and savings."""
    if not settings.v2l_power_entity:
        print("V2L not configured (set v2l_power_entity).", file=sys.stderr)
        return 2
    session = load_session(settings)
    async with HomeAssistantRest(
        settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
    ) as rest:
        try:
            power_w = _to_float((await rest.get_state(settings.v2l_power_entity)).state, 0.0)
        except Exception as exc:  # noqa: BLE001 - report and exit non-zero
            print(f"Could not read {settings.v2l_power_entity}: {exc}", file=sys.stderr)
            return 1
    avoided, refill, net = savings(
        session.kwh_delivered,
        settings.v2l_peak_rate_gbp,
        settings.v2l_offpeak_rate_gbp,
        settings.v2l_round_trip_efficiency,
        delivered_fraction(settings),
    )
    print(f"V2L power now:  {power_w:.0f} W")
    print(f"Session energy: {session.kwh_delivered:.2f} kWh (peak {session.peak_power_w:.0f} W)")
    print(f"Avoided import: GBP {avoided:.2f}")
    print(f"Refill cost:    GBP {refill:.2f}")
    print(f"Net benefit:    GBP {net:.2f}")
    return 0


async def _cmd_repair_stats(settings: Settings) -> int:
    """Run the ledger repair inline: re-check history, re-fill gaps, report counts."""
    now = datetime.now(UTC)
    repair_id = await claim_repair(settings.db_path, now)
    if repair_id is None:
        print("[REFUSED] a statistics repair is already running", file=sys.stderr)
        return 1
    run = await run_ledger_repair(settings, repair_id, now)
    if run.status == "failed":
        print("Statistics repair failed", file=sys.stderr)
        return 1
    print(f"checked {run.checked_days} days, fixed {run.fixed_slots} slots, "
          f"{run.still_gaps} still gaps")
    return 0


async def _cmd_states(settings: Settings, *, domain: str | None, watch: bool) -> int:
    """Seed the state cache from HA and print it; optionally stream live updates."""
    cache = StateCache()
    async with HomeAssistantRest(
        settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
    ) as rest:
        await cache.seed(rest)

    entities = cache.by_domain(domain) if domain else cache.all()
    for state in entities:
        print(f"{state.entity_id:<45} {state.state:<20} {state.friendly_name}")
    print(f"\n{len(entities)} entit{'y' if len(entities) == 1 else 'ies'} shown.")

    if not watch:
        return 0

    ws = HomeAssistantWebSocket(settings.ha_websocket_url, settings.auth_token)
    ws.add_listener(cache.on_state_changed)

    async def _print_change(event: StateChangedEvent) -> None:
        if domain and not event.entity_id.startswith(f"{domain}."):
            return
        new = event.new_state.state if event.new_state else "<removed>"
        print(f"  ~ {event.entity_id} -> {new}")

    ws.add_listener(_print_change)
    ws.start()
    print("\nWatching for changes (Ctrl-C to stop)...")
    try:
        await asyncio.Event().wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await ws.stop()
    return 0


async def _cmd_health(settings: Settings) -> int:
    """Run the dependency checks, print the report, and return its exit code."""
    results = await run_health(settings)
    print(format_report(results))
    return exit_code(results)


async def _cmd_repair_health(repair: ConfigurationRepair) -> int:
    """Configuration repair: the critical Configuration check fails, so exit non-zero."""
    results = await run_repair_health(repair.bootstrap, repair.reasons)
    print(format_report(results))
    return exit_code(results)


def _repair_message(repair: ConfigurationRepair) -> str:
    return (
        f"Configuration repair: {repair}. Protection and optimisation are suspended; "
        "import a valid configuration with `ha-spark config import FILE`."
    )


async def _cmd_notify_test(settings: Settings) -> int:
    """Send one test notice so the owner can confirm delivery."""
    if not settings.notify_service:
        print("Set notify_service before running notify-test.", file=sys.stderr)
        return 2
    try:
        async with HomeAssistantRest(
            settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
        ) as rest:
            await notify(
                rest,
                settings.notify_service,
                "ha-spark test notification",
                "This is a test notification from ha-spark. Please confirm it arrived.",
            )
    except HomeAssistantRestError:
        print("Could not send test notification through Home Assistant.", file=sys.stderr)
        return 1
    print("Test notification sent. Please confirm it arrived on your device.")
    return 0


async def _cmd_solis_sync_clock(settings: Settings) -> int:
    """Set the Solis inverter clock from the household clock and read it back (#161).

    Exit 0 = synced and confirmed, 1 = not written or not confirmed (including
    any mode but ``on``), 2 = not a Solis install.
    """
    if settings.inverter != "solis":
        print(f"sync-clock is Solis-only; inverter is {settings.inverter}", file=sys.stderr)
        return 2
    print(_DAEMON_WAIT, file=sys.stderr)
    reply = await submit_socket(settings, "sync_clock")
    if reply is None:
        # Read-only: report the clock error so the operator still sees it. With no
        # legacy hub there is no legacy clock sensor; the integration owns the clock.
        if settings.solis_control_hub:
            print(f"inverter clock: {await _read_clock_error(settings)}")
        else:
            print(f"inverter clock: {_NATIVE_CLOCK}")
        print(REFUSED)
        return 1
    _print_reply(reply)
    return 0 if reply.synced else 1


_NATIVE_CLOCK = "managed by the ha-spark integration (see its clock repair)"
_DAEMON_WAIT = "Submitting to the ha-spark daemon; it runs on its next tick (up to a minute)."


async def _read_clock_error(settings: Settings) -> str:
    """The Solis clock error against the household clock, or ``unreadable``."""
    tz = load_timezone(settings.timezone)
    try:
        async with HomeAssistantRest(
            settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
        ) as rest:
            error = clock_error(
                await rest.get_state(clock_entity(settings.solis_control_hub)), tz
            )
    except Exception:  # noqa: BLE001 - a read-only report never fails the command
        error = None
    return "unreadable" if error is None else f"{describe_error(error)} {settings.timezone}"


def _print_reply(reply: Reply) -> None:
    if reply.text:
        print(reply.text)
    for line in reply.lines:
        print(line.text)
    if reply.error:
        print(f"[REFUSED] {reply.error}")


async def _cmd_export_supervise(settings: Settings, *, ratings: list[str],
                                event: str | None) -> int:
    """Arm one planned Axle event with the owner's confirmed inverter ratings."""
    values: dict[str, float] = {}
    for item in ratings:
        inverter, separator, raw = item.partition("=")
        try:
            rating = float(raw)
        except ValueError:
            rating = 0.0
        if not separator or not inverter or rating <= 0 or rating != rating:
            print("--rating must be <inverter>=<positive watts>", file=sys.stderr)
            return 2
        values[inverter] = rating
    reply = await submit_socket(settings, "supervise_export", event=event, ratings_w=values)
    if reply is None or reply.error:
        print(REFUSED if reply is None else f"[REFUSED] {reply.error}")
        return 1
    print(json.dumps(reply.authority, indent=2))
    return 0


async def _cmd_export_end(settings: Settings, supervision_id: str) -> int:
    """End one supervision early; the export cleanup follows the same gate."""
    reply = await submit_socket(settings, "end_supervision", supervision_id=supervision_id)
    if reply is None or reply.error:
        print(REFUSED if reply is None else f"[REFUSED] {reply.error}")
        return 1
    print(json.dumps(reply.authority, indent=2))
    return 0


async def _cmd_plan(settings: Settings, *, apply: bool) -> int:
    """Print a plan; only the running daemon may apply it."""
    if apply:
        print(_DAEMON_WAIT, file=sys.stderr)
        reply = await submit_socket(settings, "apply")
        if reply is not None:
            _print_reply(reply)
            return 1 if reply.error else 0
    source = solar_source_from_store(settings)
    native_soc_preview = retirement_status(settings) is not None
    async with HomeAssistantRest(
        settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
    ) as rest:
        run = await current_plan(
            settings, rest, source=source, native_soc_preview=native_soc_preview,
        )
        print(format_plan(
            run.plan, run.load_source, forecast_date=run.forecast.target_date, tz=run.tz,
            why=run.why, native_soc_preview=native_soc_preview,
        ))
        if source.kind == "native":
            print(NATIVE_PREVIEW_NOTE)
        if native_soc_preview:
            print(NATIVE_SOC_PREVIEW_NOTE)
        if apply:
            print(REFUSED)
    return 0


async def _cmd_ask(settings: Settings, message: str) -> int:
    """Route a natural-language message: Ollama if reachable, offline parser if not."""
    async with HomeAssistantRest(
        settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
    ) as rest:
        result = await route_message(message, settings, rest)
    print(f"[{result.source}] {result.text}")
    return 0


async def _cmd_run(settings: Settings, *, once: bool) -> int:
    """Run the planner daemon: compute & apply once, or loop half-hourly."""
    if once:
        print(_DAEMON_WAIT, file=sys.stderr)
        reply = await submit_socket(settings, "replan")
        if reply is not None:
            _print_reply(reply)
            return 0
        await _cmd_plan(settings, apply=False)
        print(REFUSED)
        return 0
    # The add-on stops with SIGTERM, whose default action exits without
    # unwinding: cancel the loop instead so its `finally` hands control back to
    # the inverter (#143 §5). Cancel once only: uvicorn re-raises the SIGTERM it
    # captured when its server stops, inside that very `finally`, and a second
    # cancel would cut the safe-state write short.
    task = asyncio.current_task()
    assert task is not None  # always called from inside the event loop

    def _cancel_once() -> None:
        if not task.cancelling():
            task.cancel()

    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, _cancel_once)
    try:
        await run_forever(settings)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    except DaemonAlreadyRunning:
        print("[REFUSED] ha-spark daemon already running", file=sys.stderr)
        return 1
    except ConfigError as exc:
        # The daemon loads again under its executor lock before initialising.
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
    return 0


_STATUS_GLYPH = {"match": "✓", "differs": "≠", "missing": "·"}


def _resolve_field(prop: FieldProposal, preset: dict[str, str]) -> tuple[str, str] | None:
    """The entity to propose for a field and where it came from, or None."""
    if prop.best is not None:
        return prop.best.entity_id, "discovered"
    if prop.config_field in preset:
        return preset[prop.config_field], "preset"
    return None


async def _cmd_onboard(
    settings: Settings, *, as_json: bool, write: bool, preset_name: str | None
) -> int:
    """Propose entity mappings from a live state dump, then check load readiness."""
    preset: dict[str, str] = {}
    if preset_name:
        try:
            preset = get_preset(preset_name)
        except KeyError:
            print(
                f"Unknown preset {preset_name!r}; available: {', '.join(preset_names())}",
                file=sys.stderr,
            )
            return 2

    async with HomeAssistantRest(
        settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
    ) as rest:
        states = await rest.get_states()
    proposals = propose(states, settings)

    if as_json:
        payload = {
            p.config_field: {
                "current": p.current,
                "status": p.status,
                "optional": p.optional,
                "candidates": [
                    {"entity_id": c.entity_id, "score": c.score, "reasons": list(c.reasons)}
                    for c in p.candidates
                ],
            }
            for p in proposals
        }
        print(json.dumps(payload, indent=2))
        return 0

    print(f"Entity discovery ({len(states)} entities scanned):")
    for p in proposals:
        glyph = _STATUS_GLYPH[p.status]
        opt = " (optional)" if p.optional else ""
        print(f"  {glyph} {p.config_field}{opt}")
        print(f"      configured: {p.current or '<unset>'}")
        if p.best is not None:
            print(f"      proposed:   {p.best.entity_id}  [{', '.join(p.best.reasons)}]")
            for alt in p.candidates[1:]:
                print(f"      alt:        {alt.entity_id}")
        elif p.config_field in preset:
            print(f"      preset:     {preset[p.config_field]}  [{preset_name}]")
        else:
            print("      no candidate found")

    if write:
        print("\nSave the following settings fragment as onboard.yaml, then review it.")
        print("Import replaces non-secret inputs; merge with `ha-spark config export` first")
        print("if you want to keep other settings. Omitted secrets are unchanged.")
        print("```yaml")
        # Pin the current transport: a fragment without the hub would import like a
        # pre-0.31 export and get the legacy `solis_control` hub (#567).
        print(f"solis_control_hub: {json.dumps(settings.solis_control_hub)}    # current")
        for p in proposals:
            resolved = _resolve_field(p, preset)
            if resolved is None:
                continue
            entity_id, origin = resolved
            print(f"{p.config_field}: {entity_id}    # {origin}")
            if (
                p.config_field == "dispatch_grid_power_entity"
                and entity_id == preset.get("dispatch_grid_power_entity")
            ):
                invert = preset.get("dispatch_grid_power_invert", "false")
                print(f"dispatch_grid_power_invert: {invert}")
        print("```")
        print("ha-spark config import onboard.yaml")

    print()
    result = await check_load_history(settings)
    print(format_report([result]))
    return 0 if result.status is Status.OK else 2


async def _cmd_generate_dashboard(settings: Settings, *, output: str) -> int:
    """Render a Lovelace dashboard from configured entity fields and write it to disk."""
    async with HomeAssistantRest(
        settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
    ) as rest:
        dashboard = await build_dashboard(settings, rest)
    Path(output).write_text(  # noqa: ASYNC240 (one-shot CLI write, not a server loop)
        yaml.safe_dump(dashboard, sort_keys=False), encoding="utf-8"
    )
    print(f"Wrote dashboard to {output}")
    return 0


async def _cmd_rebuild_load(settings: Settings) -> int:
    reply = await submit_socket(settings, "rebuild_load")
    if reply is None:
        print("Run --derive --replace where the ha-spark daemon runs.", file=sys.stderr)
        return 2
    if reply.error == RESPONSE_UNAVAILABLE:
        print("Lost daemon reply. The rebuild may have run; running it again is safe.",
              file=sys.stderr)
        return 1
    if reply.error:
        print(reply.error, file=sys.stderr)
        return 1
    print(reply.text)
    return 0


async def _cmd_backfill_load(
    settings: Settings, *, source: str | None, list_only: bool, derive: bool
) -> int:
    """Backfill ha_spark:house_load from an existing statistic, or list candidates.

    Two paths write the same external id (``ha_spark:house_load``) so the
    forecast chain (``consumption_energy_entity``) consumes the result
    unchanged — no need to repoint between paths:

    - The source-entity path (``--from`` / ``backfill_source_entity`` in the store)
      copies a single power/energy sensor's hourly rows into the target.
    - The derived path (``--derive``, enabled by setting any
      ``derive_*_entity`` option) computes base load by energy balance
      over per-component statistic IDs and writes the result to the same
      target.

    The two paths are mutually exclusive at dispatch so they never run
    in the same session. ``--list`` shows backfill-capable source
    candidates regardless of which path is in use.
    """
    if list_only:
        metas = await list_statistic_ids(
            settings.ha_websocket_url, settings.auth_token, timeout=settings.ha_timeout
        )
        candidates = [m for m in metas if statistic_unit(m) in SUPPORTED_UNITS]
        for meta in sorted(candidates, key=lambda m: str(m.get("statistic_id"))):
            kind = "mean power" if meta.get("has_mean") else "energy sum"
            print(f"{meta['statistic_id']:<70} {statistic_unit(meta):<4} ({kind})")
        print(f"\n{len(candidates)} backfill-capable statistics.")
        return 0
    if derive:
        specs = derive_specs_from_settings(settings)
        if not specs.get("grid_import") or not specs["grid_import"].entity_id:
            print(
                "Derived backfill requires DERIVE_GRID_IMPORT_ENTITY; "
                "configure it or use --from for the source-entity path.",
                file=sys.stderr,
            )
            return 2
        from datetime import UTC, datetime, timedelta  # local import: keeps CLI startup lean

        start = datetime.now(UTC) - timedelta(days=BACKFILL_LOOKBACK_DAYS)
        try:
            result = await backfill_derived_load(
                settings,
                specs,
                statistic_id=BACKFILL_STATISTIC_ID,
                statistic_name=BACKFILL_NAME,
                start=start,
            )
        except (ValueError, RuntimeError) as exc:
            print(f"Derived backfill failed: {exc}", file=sys.stderr)
            return 2
        print(
            f"Imported {result.rows_imported} hourly stats ({result.span}) "
            f"into {BACKFILL_STATISTIC_ID}."
        )
        if result.negative_clamped:
            print(
                f"⚠ {result.negative_clamped} hour(s) had a negative derived base "
                "(clamped to zero) — check derive_invert_* flags."
            )
        if result.degradation:
            print("Notes:")
            for note in result.degradation:
                print(f"  {note}")
        print(
            f"{BACKFILL_STATISTIC_ID} now holds the derived base-load series; "
            "run `ha-spark config set consumption_energy_entity=ha_spark:house_load` "
            "and `ha-spark onboard` to confirm readiness."
        )
        return 0
    entity = source or settings.backfill_source_entity
    if not entity:
        print(
            "No source entity: pass --from <entity_id> or run "
            "`ha-spark config set backfill_source_entity=<entity_id>` "
            "(use --list to see candidates).",
            file=sys.stderr,
        )
        return 2
    try:
        count, span = await backfill_load(settings, entity)
    except (ValueError, RuntimeError) as exc:
        print(f"Backfill failed: {exc}", file=sys.stderr)
        return 2
    print(f"Imported {count} hourly stats ({span}) from {entity} into {BACKFILL_STATISTIC_ID}.")
    print(
        f"Run `ha-spark config set consumption_energy_entity={BACKFILL_STATISTIC_ID}` "
        "to use it for the load "
        "forecast, then run `ha-spark onboard` to confirm readiness."
    )
    return 0


async def _store_and_report(
    settings: Settings, intervals: list[ConsumptionInterval], source: str
) -> int:
    """Upsert intervals into the consumption store and print a summary."""
    async with ConsumptionStore(settings.db_path) as store:
        changed = await store.upsert(intervals, source)
        count, first, last = await store.summary()
    print(f"Imported {len(intervals)} intervals ({changed} new/updated).")
    if first and last:
        print(
            f"Store now holds {count} intervals: "
            f"{first:%Y-%m-%d %H:%M} .. {last:%Y-%m-%d %H:%M} UTC"
        )
    return 0


def _cmd_import_csv(settings: Settings, paths: list[str]) -> int:
    """Ingest Octopus dashboard CSV export(s) into the consumption store."""
    intervals: list[ConsumptionInterval] = []
    for path in paths:
        try:
            text = Path(path).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            print(f"Could not import {path}: unreadable CSV file", file=sys.stderr)
            return 2
        try:
            intervals.extend(parse_octopus_csv(text))
        except ValueError as exc:
            print(f"Could not import {path}: {exc}", file=sys.stderr)
            return 2
    return asyncio.run(_store_and_report(settings, intervals, "csv"))


def _cmd_backtest() -> int:
    """Retired: point old invocations at the statistics command."""
    print(
        "backtest has been retired; use `ha-spark stats --range day`.",
        file=sys.stderr,
    )
    return 2


def _cmd_forecast_eval() -> int:
    """Retired: point old invocations at the statistics command."""
    print(
        "forecast-eval has been retired; use `ha-spark stats --range day`.",
        file=sys.stderr,
    )
    return 2


async def _cmd_learn_factors(settings: Settings) -> int:
    """Report what the habit learner derives from recorded history (6E)."""
    tz = load_timezone(settings.timezone)
    tomorrow = (datetime.now(tz) + timedelta(days=1)).date()
    since = datetime.now(UTC) - timedelta(days=settings.profile_history_days)

    rows = await statistics_during_period(
        settings.ha_websocket_url,
        settings.auth_token,
        settings.consumption_energy_entity,
        since,
        period="day",
        timeout=settings.ha_timeout,
    )
    daily_actuals = actual_kwh_by_date(rows)

    away_dates: set[date] = set()
    async with ContextStore(settings.db_path) as store:
        for e in await store.list_all():
            if e.kind != "away":
                continue
            d = e.start_date
            while d <= e.end_date:
                away_dates.add(d)
                d += timedelta(days=1)
    async with ForecastLedger(settings.db_path) as ledger:
        occ_samples = await ledger.signal_history("occupancy_home_frac", since)

    factor, n = habits.learn_away_factor(daily_actuals, away_dates)
    predicted_occ = habits.predict_occupancy(occ_samples, tomorrow, tz)

    print("Learned habits:")
    if factor is not None:
        print(f"  Away load factor   {factor:.2f}  (from {n} past away days; auto-applied)")
    else:
        print(
            f"  Away load factor   not enough away history ({n} usable day(s); "
            f"need {habits.MIN_AWAY_SAMPLES}) — using configured "
            f"{settings.away_load_factor:.2f}"
        )
    if predicted_occ is not None:
        print(f"  Occupancy tomorrow ~{predicted_occ * 100:.0f}% home ({tomorrow:%a %d %b})")
    else:
        print("  Occupancy tomorrow not enough occupancy history yet")

    ctx = habits.HabitContext(
        target_date=tomorrow,
        predicted_occupancy=predicted_occ,
        away_active=any(d == tomorrow for d in away_dates),
        learned_away_factor=factor,
    )
    actions = habits.predict_actions(ctx)
    if actions:
        print("Advisory predictions for tomorrow:")
        for a in actions:
            print(f"  - {a.action} ({a.confidence * 100:.0f}%): {a.reason}")
    return 0


async def _cmd_context(settings: Settings, args: argparse.Namespace) -> int:
    """Add, list, or remove date-ranged context facts the planner consumes."""
    async with ContextStore(settings.db_path) as store:
        if args.context_command == "add":
            try:
                start = date.fromisoformat(args.start)
                end = date.fromisoformat(args.end) if args.end else start
            except ValueError as exc:
                print(f"Bad date (expected YYYY-MM-DD): {exc}", file=sys.stderr)
                return 2
            try:
                entry_id = await store.add(
                    args.kind, start, end, note=args.note or "", factor=args.factor
                )
            except ValueError as exc:
                print(f"Could not add context: {exc}", file=sys.stderr)
                return 2
            print(f"Added context [{entry_id}] {args.kind} {start} .. {end}.")
            return 0

        if args.context_command == "remove":
            removed = await store.remove(args.id)
            if not removed:
                print(f"No context with id {args.id}.", file=sys.stderr)
                return 2
            print(f"Removed context [{args.id}].")
            return 0

        entries = await store.list_all()

    if not entries:
        print("No context facts stored. Add one with `ha-spark context add`.")
        return 0
    today = datetime.now(load_timezone(settings.timezone)).date()
    print(f"{len(entries)} context fact(s):")
    for e in entries:
        active = e.start_date <= today <= e.end_date
        factor = e.factor(settings)
        span = (
            f"{e.start_date}"
            if e.start_date == e.end_date
            else f"{e.start_date} .. {e.end_date}"
        )
        note = f"  — {e.note}" if e.note else ""
        flag = "active" if active else "      "
        print(f"  [{e.id}] {flag} {e.kind:<10} {span}  ×{factor:.2f}{note}")
    return 0


async def _cmd_pull_consumption(settings: Settings, *, days: int) -> int:
    """Pull half-hourly consumption from the Octopus API (incremental)."""
    period_from = datetime.now(UTC) - timedelta(days=days)
    async with ConsumptionStore(settings.db_path) as store:
        latest = await store.latest_interval_start()
    if latest is not None and latest > period_from:
        period_from = latest  # incremental: re-fetch the newest interval onward
    try:
        intervals = await fetch_consumption(settings, period_from=period_from)
    except OctopusApiError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return await _store_and_report(settings, intervals, "api")


_EPILOG = """\
examples:
  ha-spark states --domain sensor          list all sensor entities
  ha-spark states --watch                  list entities, then stream live changes
  ha-spark health                          probe HA / Ollama / SQLite / load history
  ha-spark notify-test                     send a test notice and confirm delivery
  ha-spark onboard                         check load-history readiness for the forecast
  ha-spark plan                            compute tonight's charge plan
  ha-spark plan --apply                    ...and run the charger (per operating mode)
  ha-spark ask "what's tonight's plan"     answer via Ollama, or offline if unreachable
  ha-spark run                             daemon: plan + apply every half-hour
  ha-spark run --once                      plan + apply immediately, then exit
  ha-spark backfill-load --list            show statistics usable as a load source
  ha-spark backfill-load --from sensor.x   rebuild house-load history from sensor.x
  ha-spark import-csv export.csv           import an Octopus dashboard CSV (meter history)
  ha-spark pull-consumption --days 60      pull grid import from the Octopus API
  ha-spark stats --range week              measured flows, costs, coverage and accuracy
  ha-spark repair-stats                   re-check and re-fill stored energy statistics
  ha-spark learn-factors                   show learned away factor + occupancy
  ha-spark context add away --from 2026-07-01 --to 2026-07-14   record a holiday
  ha-spark context list                    show stored context facts
  ha-spark context remove 3                delete a context fact by id
  ha-spark solis sync-clock                set the inverter clock from the household clock
"""


class _ModeActionParser(argparse.ArgumentParser):
    def _get_option_tuples(
        self, option_string: str,
    ) -> list[tuple[argparse.Action, str, str | None]]:
        # Keep existing abbreviations for other options, but require the full prompt bypass.
        if option_string.partition("=")[0] in ("--y", "--ye"):
            return []
        return super()._get_option_tuples(option_string)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ha-spark",
        description=__doc__,
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    readiness = sub.add_parser("readiness", help="inspect readiness evidence or exclude days")
    readiness_sub = readiness.add_subparsers(dest="readiness_command", required=True)
    exclude = readiness_sub.add_parser("exclude-before", help="exclude days before a rebuild")
    exclude.add_argument("cutoff", metavar="YYYY-MM-DD")
    readiness_sub.add_parser("show", help="show current readiness evaluation and evidence")
    coverage = readiness_sub.add_parser("coverage", help="show closed-day measurements and gaps")
    coverage.add_argument("--days", type=int, default=21)
    slots = readiness_sub.add_parser("slots", help="list recorded slots and gaps")
    slots.add_argument("--days", type=int, default=7, help="household-local days (default: 7)")

    stats = sub.add_parser("stats", help="show measured flows and coverage (read-only)")
    stats.add_argument("--range", choices=("day", "week", "month", "year", "all"), required=True,
                       help="household calendar range (weeks start on Monday)")
    stats.add_argument("--at", metavar="YYYY-MM-DD",
                       help="household date (default: today); all always runs through now")

    p_inverter = sub.add_parser("inverter", help="Read model identity and resident schedule")
    p_inverter.add_subparsers(dest="inverter_command", required=True).add_parser("show")

    config = sub.add_parser("config", help="Read or change owner configuration")
    config_sub = config.add_subparsers(dest="config_command", required=True)
    config_sub.add_parser("show")
    config_sub.add_parser("export")
    config_sub.add_parser("set").add_argument("assignments", nargs="+")
    secret = config_sub.add_parser("set-secret")
    secret.add_argument("key")
    secret.add_argument("--clear", action="store_true")
    config_sub.add_parser("import").add_argument("file", type=Path)

    api_client = sub.add_parser("api-client", help="Manage read-only API client credentials")
    client_sub = api_client.add_subparsers(dest="client_command", required=True)
    client_sub.add_parser("create").add_argument("name")
    client_sub.add_parser("list")
    client_sub.add_parser("revoke").add_argument("name")
    set_level = client_sub.add_parser("set-level")
    set_level.add_argument("name")
    set_level.add_argument("level", choices=("read",))

    pair = sub.add_parser("pair", help="Replace pairing after re-adding the integration")
    pair.add_argument("--replace", action="store_true", required=True)
    pair.add_argument("--from", dest="from_site", required=True)
    pair.add_argument("--to", dest="to_site", required=True)

    p_mode = sub.add_parser("mode", help="Show or change operating-mode authority")
    mode_sub = p_mode.add_subparsers(dest="mode_command", required=True,
                                     parser_class=_ModeActionParser)
    mode_sub.add_parser("show")
    mode_sub.add_parser("set").add_argument("target", choices=("observe", "protect", "optimise"))
    manual = mode_sub.add_parser("manual")
    manual.add_argument("--duration", choices=("one_hour", "until_tomorrow", "until_resumed"),
                        default="one_hour")
    manual.add_argument("--no-keep-protection", action="store_true")
    manual.add_argument("--yes", action="store_true", help="Skip the confirmation prompt")
    mode_sub.add_parser("resume")
    mode_sub.add_parser("confirm-observe")

    p_export = sub.add_parser("export", help="Supervise a planned Axle export event")
    export_sub = p_export.add_subparsers(dest="export_command", required=True, metavar="ACTION")
    p_supervise = export_sub.add_parser(
        "supervise",
        help="Arm the current planned export event with owner-confirmed ratings",
        description="Send the admin-only supervise_export command for the current planned "
        "event. Every connection inverter needs its confirmed rated AC output.",
    )
    p_supervise.add_argument("--event", default=None,
                             help="Planned event identity (default: the current plan's event)")
    p_supervise.add_argument("--rating", action="append", default=[], required=True,
                             metavar="INVERTER=W",
                             help="Confirmed rated AC output in watts (repeat per inverter)")
    export_sub.add_parser("end", help="End a supervision early").add_argument(
        "supervision_id", help="Supervision id from the mode status")

    p_states = sub.add_parser(
        "states",
        help="List Home Assistant entity states",
        description="List every entity HA knows about (entity_id, state, friendly name), "
        "seeded over REST. With --watch, keep streaming state changes over WebSocket "
        "until Ctrl-C.",
    )
    p_states.add_argument(
        "--domain",
        metavar="DOMAIN",
        help="Only show entities of this domain (e.g. light, sensor, number)",
    )
    p_states.add_argument(
        "--watch",
        action="store_true",
        help="After listing, stream live state changes over WebSocket (Ctrl-C to stop)",
    )

    sub.add_parser(
        "v2l",
        help="Show the live V2L tally (power, session energy, savings)",
        description="Read the V2L discharge-power sensor and print the current "
        "session's energy delivered and efficiency-discounted net saving.",
    )

    sub.add_parser(
        "health",
        help="Probe HA, Ollama, storage and load history; exit non-zero on failure",
        description="Doctor command: checks the HA REST API, the HA WebSocket auth "
        "handshake, the Ollama endpoint, that the SQLite path is writable, and whether "
        "the load forecast has enough history. Exit 0 = all green, 1 = a critical "
        "dependency (HA/SQLite) failed, 2 = degraded (e.g. Ollama down, thin history).",
    )

    sub.add_parser(
        "notify-test",
        help="Send one test notification and ask for delivery confirmation",
    )

    sub.add_parser(
        "repair-stats",
        help="Re-check and re-fill stored energy-ledger history (writes the ledger only)",
        description="Owner-run repair of the stored energy ledger: re-check every stored "
            "day against the plausibility rule, clear values that fail it as rejected "
            "gaps, and re-fill gaps from Home Assistant statistics (five-minute where "
            "retained, hourly otherwise) without touching values that pass. One run at "
            "a time; reports checked days, fixed slots and remaining gaps.",
    )

    p_onboard = sub.add_parser(
        "onboard",
        help="Propose entity mappings from live HA state, then check load readiness",
        description="Scan Home Assistant's entities and propose which one maps to each "
        "ha-spark config field (battery SoC, solar forecast, dispatch sensor, charge "
        "current control, ...), ranked by device class / unit / name. Then report "
        "whether consumption_energy_entity has enough hourly history for the slot-profile "
        "forecast. Exit 0 when ready, 2 otherwise — fix gaps with `backfill-load`. "
        "Proposals are advisory: review and save with `ha-spark config set KEY=VALUE` "
        "or import the --write fragment.",
    )
    p_onboard.add_argument(
        "--json", dest="as_json", action="store_true",
        help="Emit the discovery proposals as JSON (skips the readiness check output)",
    )
    p_onboard.add_argument(
        "--write", action="store_true",
        help="Print an import-ready settings fragment and the config import command",
    )
    p_onboard.add_argument(
        "--preset", dest="preset", metavar="NAME", choices=preset_names(),
        help=f"Fill unmatched fields from a vendor preset ({', '.join(preset_names())})",
    )

    p_dash = sub.add_parser(
        "generate-dashboard",
        help="Render a Lovelace dashboard YAML file from configured entity fields",
        description="Build a Lovelace dashboard from whichever entity-id fields are "
        "already set in config (battery SoC, solar, EV/charger, grid/tariff, ...), "
        "labelling each with its live HA friendly_name where reachable. Re-run any "
        "time config changes — no onboarding re-run needed.",
    )
    p_dash.add_argument(
        "--output",
        required=True,
        metavar="PATH",
        help="File path to write the Lovelace YAML to",
    )

    p_plan = sub.add_parser(
        "plan",
        help="Compute the overnight battery charge plan",
        description="Read live HA state (SoC, Solcast solar, Octopus dispatches, load "
        "forecast), compute the overnight charge deterministically, and print the plan "
        "with projected two-rate costs.",
    )
    p_plan.add_argument(
        "--apply",
        action="store_true",
        help="Run the charger with the computed plan. The daemon's site operating mode "
        "gates side effects: Observe (the default) logs intended writes only",
    )

    p_ask = sub.add_parser(
        "ask",
        help="Ask a natural-language question (Ollama, with offline fallback)",
        description="Route a message through the LLM router: a fast /api/tags probe "
        "checks the remote Ollama endpoint; if reachable the message is answered by "
        "OLLAMA_MODEL, otherwise the deterministic offline parser answers energy "
        "queries (plan, soc, solar, strategy, mode, window). A context statement "
        "(\"I'm away next week\") is extracted into a context fact, and a context "
        "question lists stored facts — both before plain chat. The output is "
        "prefixed with [ollama] or [offline] to show which tier answered.",
    )
    p_ask.add_argument(
        "message",
        nargs="+",
        metavar="MESSAGE",
        help="The question to ask (multiple words are joined with spaces)",
    )

    p_run = sub.add_parser(
        "run",
        help="Daemon: compute & apply the plan every half-hour",
        description="Long-running loop that recomputes the charge plan every local "
        "half-hour slot. Writes are gated by the site operating mode.",
    )
    p_run.add_argument(
        "--once",
        action="store_true",
        help="Compute & apply immediately and exit (skip the daily schedule)",
    )

    p_bf = sub.add_parser(
        "backfill-load",
        help="Rebuild house-load history from an existing HA statistic",
        description="Rebuild ha_spark:house_load history for the load forecast. Two "
        "paths write the same external id (the forecast chain consumes it "
        "unchanged, no need to repoint ``consumption_energy_entity``): the "
        "source-entity path (``--from`` / stored ``backfill_source_entity``) copies a "
        "single power/energy sensor's hourly rows into ``ha_spark:house_load``, "
        "and the derived path (``--derive``) computes base load by energy "
        "balance over per-component statistic IDs (``derive_grid_import_entity`` "
        "etc., with explicit invert flags) and writes the result to the same id. "
        "Both paths are idempotent (recorder upserts by statistic_id+start); "
        "they are mutually exclusive at dispatch. ``--list`` shows "
        "backfill-capable source candidates regardless of path. Save a default with "
        "`ha-spark config set backfill_source_entity=<entity_id>`.",
    )
    p_bf.add_argument(
        "--from",
        dest="source",
        metavar="ENTITY_ID",
        help="Source statistic to build history from (default: stored backfill_source_entity). "
        "Mutually exclusive with --derive.",
    )
    p_bf.add_argument(
        "--list",
        dest="list_only",
        action="store_true",
        help="List backfill-capable statistics (with units) instead of importing",
    )
    p_bf.add_argument(
        "--replace", action="store_true",
        help="With --derive, clear and rebuild all house-load statistics in the daemon",
    )
    p_bf.add_argument(
        "--derive",
        dest="derive",
        action="store_true",
        help="Derive base load from per-component statistic IDs (DERIVE_*_ENTITY "
        "options). Writes the derived series into ha_spark:house_load.",
    )

    p_csv = sub.add_parser(
        "import-csv",
        help="Import Octopus grid-import CSV export(s) into the meter history store",
        description="Parse half-hourly consumption CSV(s) exported from the Octopus "
        "dashboard into the meter history store. This is grid *import* used for "
        "reconciliation in `stats`; it does not feed the load forecast.",
    )
    p_csv.add_argument("paths", nargs="+", metavar="PATH", help="CSV file(s) to import")

    p_pull = sub.add_parser(
        "pull-consumption",
        help="Pull grid import from the Octopus API into the meter history store",
        description="Fetch half-hourly grid import from the Octopus REST API "
        "(needs OCTOPUS_API_KEY, OCTOPUS_MPAN, OCTOPUS_METER_SERIAL). Incremental: "
        "resumes from the newest stored interval; used for reconciliation in `stats`.",
    )
    p_pull.add_argument(
        "--days",
        type=int,
        default=30,
        metavar="N",
        help="History window to fetch when the store is empty (default: 30)",
    )

    p_fe = sub.add_parser(
        "forecast-eval",
        help="Retired: use `stats`",
        description="Retired. Use `ha-spark stats --range day` to report load "
        "accuracy against the energy ledger's derived base load.",
    )
    p_fe.add_argument(
        "--days",
        type=int,
        default=14,
        metavar="N",
        help="Ignored; kept so old invocations parse",
    )

    sub.add_parser(
        "learn-factors",
        help="Report habits learned from recorded history (away factor, occupancy)",
        description="Show what the habit learner derives from the signal/forecast/context "
        "history: the away load factor learned from past away periods (auto-applied to the "
        "plan once enough away days exist), tomorrow's predicted occupancy fraction, and "
        "the advisory habit predictions for tomorrow.",
    )

    p_ctx = sub.add_parser(
        "context",
        help="Manage date-ranged context facts (away/guests) the planner uses",
        description="Record household context the deterministic planner consumes as a "
        "load multiplier: an `away` holiday lightens the forecast, `guests` heightens "
        "it, and `high_usage`/`low_usage` apply a custom --factor. Active facts are "
        "printed with each plan.",
    )
    ctx_sub = p_ctx.add_subparsers(dest="context_command", required=True, metavar="ACTION")
    p_ctx_add = ctx_sub.add_parser("add", help="Add a context fact")
    p_ctx_add.add_argument("kind", choices=KINDS, help="The kind of fact")
    p_ctx_add.add_argument(
        "--from", dest="start", required=True, metavar="YYYY-MM-DD", help="First day (inclusive)"
    )
    p_ctx_add.add_argument(
        "--to", dest="end", metavar="YYYY-MM-DD", help="Last day (inclusive; default: same day)"
    )
    p_ctx_add.add_argument("--note", metavar="TEXT", help="Optional free-text note")
    p_ctx_add.add_argument(
        "--factor",
        type=float,
        metavar="X",
        help="Load multiplier for high_usage/low_usage facts (away/guests use config)",
    )
    ctx_sub.add_parser("list", help="List all stored context facts")
    p_ctx_rm = ctx_sub.add_parser("remove", help="Remove a context fact by id")
    p_ctx_rm.add_argument("id", type=int, metavar="ID", help="The fact id (see `context list`)")

    p_solis = sub.add_parser(
        "solis",
        help="Solis inverter operations (e.g. sync-clock)",
        description="Operator-run Solis inverter operations.",
    )
    solis_sub = p_solis.add_subparsers(dest="solis_command", required=True, metavar="ACTION")
    solis_sub.add_parser(
        "sync-clock",
        help="Set the inverter clock from the household clock and read it back",
        description="Write the household clock (the `timezone` option) to the Solis "
        "clock registers (holding 43000) through the solis_control modbus hub, then "
        "read it back. Writes only when the site operating mode authorises it. "
        "Exit 0 = synced and confirmed, 1 = not written or not confirmed, 2 = not Solis.",
    )

    p_bt = sub.add_parser(
        "backtest",
        help="Retired: use `stats`",
        description="Retired. Use `ha-spark stats --range day` to see measured costs, "
        "battery savings and meter reconciliation.",
    )
    p_bt.add_argument(
        "--days",
        type=int,
        default=30,
        metavar="N",
        help="Ignored; kept so old invocations parse",
    )

    return parser


def _import_file(path: Path) -> dict[str, Any]:
    """Size-limited safe parsing; parser exceptions never cross the CLI boundary."""
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_CONFIG_BYTES + 1)
        if len(raw) > MAX_CONFIG_BYTES:
            raise ConfigError("Configuration import too large")
        text = raw.decode("utf-8")
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            value = yaml.safe_load(text)
        if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
            raise ConfigError("Invalid configuration document")
        # Also reject YAML-only objects and cyclic aliases before sending JSON.
        json.dumps(value)
        return value
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f": line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise ConfigError(f"Invalid configuration YAML{location}") from None
    except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
        raise ConfigError("Invalid or unreadable configuration import") from None


async def _cmd_config(settings: Settings, args: argparse.Namespace) -> int:
    command = args.config_command
    if command in {"show", "export"}:
        reply = await submit_socket(
            settings, "config_show" if command == "show" else "config_export",
        )
        if reply is None:
            service = SettingsService(settings=settings)
            try:
                service.load(validate=False)
            except ConfigurationRepair:
                if command == "export":
                    raise
            reply = Reply(config=service.read_view() if command == "show" else service.export())
    else:
        changes: dict[str, Any] = {}
        document = None
        if command == "set":
            for assignment in args.assignments:
                key, separator, value = assignment.partition("=")
                if not separator:
                    print("[REFUSED] expected KEY=VALUE")
                    return 2
                if key in _SECRET_OPTION_KEYS:
                    print("[REFUSED] use config set-secret for secret fields")
                    return 2
                try:
                    changes[key] = json.loads(value)
                except json.JSONDecodeError:
                    changes[key] = value
        elif command == "import":
            try:
                document = _import_file(args.file)
            except ConfigError as exc:
                print(f"[REFUSED] {exc}")
                return 2
        shown = await submit_socket(settings, "config_show")
        if shown is None or shown.error or shown.config is None:
            print(REFUSED if shown is None else "[REFUSED] configuration unavailable")
            return 1
        repairing = shown.config.get("status") == "configuration_repair"
        if repairing and command != "import":
            print("[REFUSED] configuration_repair: only `config import` is accepted")
            return 1
        revision = None if repairing else shown.config["revision"]
        if repairing:
            reply = await submit_socket(settings, "config_import", document=document,
                                        repair_token=shown.config["repair_token"])
        elif command == "set":
            reply = await submit_socket(settings, "config_save",
                                        expected_revision=revision, changes=changes)
        elif command == "import":
            reply = await submit_socket(settings, "config_import",
                                        expected_revision=revision, document=document)
        else:
            secret: str | dict[str, bool]
            if args.clear:
                secret = {"clear": True}
            else:
                secret = getpass("Secret: ") if sys.stdin.isatty() else sys.stdin.readline().rstrip(
                    "\r\n"
                )
            reply = await submit_socket(settings, "config_set_secret",
                                        expected_revision=revision, field=args.key, value=secret)
    if reply is None or reply.error:
        print(REFUSED if reply is None else f"[REFUSED] {reply.error}")
        if reply is not None:
            for reason in reply.reasons:
                print(reason)
            if reply.config is not None:
                print(json.dumps(reply.config))
        return 1
    print(json.dumps(reply.config, indent=2))
    return 0


def _canonical_site(value: str) -> bool:
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


async def _cmd_pair_replace(settings: Settings, from_site: str, to_site: str) -> int:
    """Confirm locally, then submit once; only the daemon persists the pairing."""
    if not (_canonical_site(from_site) and _canonical_site(to_site)):
        # Sends nothing: an over-long id would otherwise fail locally as an unknown outcome.
        print(f"[REFUSED] invalid_site_id: {REPLACE_TEXT['invalid_site_id']}")
        return 2
    try:
        confirmation = await asyncio.to_thread(input, "Type the new site id again to confirm: ")
        confirmed = confirmation.strip() == to_site
    except EOFError:
        confirmed = False
    if not confirmed:
        print("[REFUSED] confirmation did not match; nothing was sent")
        return 2
    reply = await submit_socket(settings, "pair_replace", from_site=from_site, to_site=to_site)
    if reply is None:
        print(REFUSED)
        return 1
    if reply.error == RESPONSE_UNAVAILABLE:
        print("[REFUSED] outcome unknown; check ha-spark health before trying again")
        return 1
    if reply.error:
        print(f"[REFUSED] {reply.error}: {reply.text}" if reply.text
              else f"[REFUSED] {reply.error}")
        if reply.error == "pairing_save_failed":
            print("The new pairing may have been saved; check ha-spark health before trying again")
        return 1
    print("Pairing replaced; the new entry's next snapshot will be accepted")
    return 0


def _manual_preview_words(
    duration: Duration, preview: dict[str, str | None] | None,
) -> tuple[str, datetime | None]:
    if preview is None or preview["duration"] != duration or preview["reason"] is not None:
        raise ValueError("invalid preview")
    instant = preview["deadline"]
    local_time = preview["local_time"]
    if duration == "until_resumed":
        if instant is not None or local_time is not None:
            raise ValueError("unexpected end time")
        return "until you resume", None
    deadline = datetime.fromisoformat(instant or "")
    if deadline.tzinfo is None:
        raise ValueError("missing deadline offset")
    if local_time is not None and time.fromisoformat(local_time).strftime("%H:%M") != local_time:
        raise ValueError("invalid local time")
    if duration == "one_hour":
        return f"for 1 hour (until about {local_time})" if local_time else "for 1 hour", None
    day, local_date, zone = preview["day"], preview["local_date"], preview["zone"]
    if not local_time or day not in ("today", "tomorrow") or not local_date or not zone:
        raise ValueError("missing morning preview")
    date.fromisoformat(local_date)
    return f"until {local_time} {day} ({local_date}, {zone})", deadline


async def _cmd_mode_set(
    settings: Settings, target: ModeTarget, *, confirm: bool = False,
    duration: Duration = "one_hour", keep_protection: bool = True, yes: bool = False,
) -> int:
    """Submit one owner request with the epoch seen; never retry a conflict."""
    epoch = None
    deadline = None
    return_mode = "the previous operating mode"
    if not confirm:
        status = await submit_socket(settings, "authority_status")
        if status is None or status.error or status.authority is None:
            print(REFUSED if status is None else f"[REFUSED] {status.error}")
            return 1
        epoch = status.authority.get("epoch")
        mode = status.authority.get("mode")
        if target == "manual" and mode == "observe":
            print("[REFUSED] manual control needs Protect or Optimise; nothing was sent")
            return 2
        if mode in ("protect", "optimise"):
            return_mode = mode.capitalize()
    if target == "manual":
        reply = await submit_socket(settings, "manual_preview", duration=duration)
        preview = reply.manual_preview if reply is not None and not reply.error else None
        if (duration == "until_tomorrow" and preview and preview.get("duration") == duration
                and preview.get("reason") in ("integration_update_required", "deadline_unknown")):
            print(f"[REFUSED] {preview['reason']}; nothing was sent")
            return 2
        try:
            end, deadline = _manual_preview_words(duration, preview)
        except (KeyError, ValueError):
            print("[REFUSED] preview unavailable; nothing was sent")
            return 2
        protection = "stays on" if keep_protection else "is off"
        print(f"Manual control {end}. Then ha-spark returns to {return_mode}. "
              f"Car protection {protection}.")
        if not yes:
            try:
                answer = await asyncio.to_thread(input, "Start manual control? [y/N] ")
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                print("[REFUSED] not confirmed; nothing was sent")
                return 2
    if deadline is not None:
        reply = await submit_socket(
            settings, "mode", target=target, expected_epoch=epoch, duration=duration,
            keep_protection=keep_protection, expected_deadline=deadline,
        )
    elif target in ("manual", "resume"):
        reply = await submit_socket(settings, "mode", target=target, expected_epoch=epoch,
                                    duration=duration, keep_protection=keep_protection)
    else:
        reply = await submit_socket(settings, "mode", target=target, expected_epoch=epoch)
    if reply is None or reply.error:
        # An integration's refusal names its reasons but carries no text.
        words = (reply.text or "; ".join(reply.reasons)) if reply else ""
        detail = f": {words}" if words else ""
        print(REFUSED if reply is None else f"[REFUSED] {reply.error}{detail}")
        return 1
    print(json.dumps(reply.authority, indent=2))
    return 0


async def _cmd_mode_show(settings: Settings) -> int:
    """Read authority and live entry conditions without creating or saving state."""
    status = await submit_socket(settings, "authority_status")
    if (status is not None and status.authority is not None
            and status.authority.get("authority_owner") == "integration"):
        print(json.dumps(status.authority, indent=2))
        return 0
    loaded = load_authority(settings)
    view = authority_view(loaded.state, known=loaded.status == "known")
    view["load_status"] = loaded.status
    view["preconditions"] = await entry_preconditions(settings)
    print(json.dumps(view, indent=2))
    return 0


def _daemon_repair(settings: Settings) -> ConfigurationRepair | None:
    """A running daemon's repair state, which a read-only load can miss.

    The daemon validates fully and re-checks a pending restart change; the
    diagnostic load does neither, so ask the daemon before reporting normally.
    """
    async def ask() -> ConfigurationRepair | None:
        status = await submit_socket(settings, "authority_status")
        if (
            status is None or status.authority is None
            or status.authority.get("suspended") != "configuration_repair"
        ):
            return None
        shown = await submit_socket(settings, "config_show")
        reasons = shown.config.get("reasons") if shown and shown.config else None
        if not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons):
            reasons = ["configuration_repair"]
        return ConfigurationRepair(reasons, settings)

    return asyncio.run(ask())


def _cmd_mode_show_repair(repair: ConfigurationRepair) -> int:
    """The stored authority, read only, marked suspended; no live preconditions."""
    loaded = load_authority(repair.bootstrap)
    view = authority_view(loaded.state, known=loaded.status == "known")
    view["load_status"] = loaded.status
    view["suspended"] = "configuration_repair"
    print(json.dumps(view, indent=2))
    print(_repair_message(repair), file=sys.stderr)
    return 2


async def _cmd_inverter_show(settings: Settings) -> int:
    """Only HA GETs: no execution, authority-store access, or entity refresh service."""
    diagnostics = []
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        for config in settings.devices:
            if config.type != "inverter":
                continue
            device = get_device(config, settings, rest)
            validation = await device.hold_validation()
            diagnostics.append({
                "driver": config.driver,
                **asdict(validation),
                "validated": validation.validated,
                "resident": await device.resident_diagnostic(),
            })
    print(json.dumps(diagnostics, indent=2))
    return 0


async def _cmd_api_client(settings: Settings, args: argparse.Namespace) -> int:
    if args.client_command == "create":
        reply = await submit_socket(settings, "api_client_create", client_name=args.name)
    elif args.client_command == "list":
        reply = await submit_socket(settings, "api_client_list")
    elif args.client_command == "revoke":
        reply = await submit_socket(settings, "api_client_revoke", client_name=args.name)
    else:
        reply = await submit_socket(settings, "api_client_set_level", client_name=args.name,
                                    client_level=args.level)
    if reply is None:
        print("[REFUSED] no ha-spark daemon running")
        return 2
    if reply.error is not None:
        print(f"[REFUSED] {reply.error}")
        return 1
    if reply.text:
        print(reply.text)
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # argparse echoes unexpected arguments; secret entry must never echo argv.
    if argv[:2] == ["config", "set-secret"]:
        tail = [item for item in argv[2:] if item != "--clear"]
        if len(tail) != 1 or tail[0] not in _SECRET_OPTION_KEYS:
            print("[REFUSED] set-secret requires a secret field; value comes from stdin")
            return 2
    parser = build_parser()
    if argv and argv[0] in {"api-client", "config", "stats"}:
        # argparse errors echo the offending arguments, which can contain secrets.
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                args = parser.parse_args(argv)
        except SystemExit as exc:
            if exc.code == 0:
                raise
            if argv[0] == "stats":
                print("Invalid stats command; see `ha-spark stats --help`", file=sys.stderr)
            elif argv[0] == "api-client":
                print("[REFUSED] invalid API client command; see `ha-spark api-client --help`")
            else:
                print("[REFUSED] invalid config command; see `ha-spark config --help`")
            return 2
    else:
        args = parser.parse_args(argv)

    if args.command == "config":
        try:
            return asyncio.run(_cmd_config(Settings(), args))
        except (ConfigError, ValueError, OSError, EOFError):
            print("[REFUSED] configuration command failed")
            return 2

    if args.command == "api-client":
        try:
            return asyncio.run(_cmd_api_client(Settings(), args))
        except (ConfigError, ValueError, OSError):
            print("[REFUSED] API client command failed")
            return 2

    if args.command == "stats":
        try:
            settings = load_settings(validate=False)
        except (ConfigurationRepair, ConfigError):
            print("Could not read settings", file=sys.stderr)
            return 2
        return asyncio.run(_cmd_stats(settings, kind=args.range, at=args.at))

    # Diagnostic paths use the settings service's read-only load (a seed preview
    # before the initialisation marker), which never writes. Skip credential and
    # cross-field tariff checks so diagnostics can report what's wrong. Quiet logs
    # keep the report clean; failure detail is carried in each check result.
    if args.command == "readiness":
        try:
            settings = load_settings(validate=False)
        except ConfigurationRepair as repair:
            print(_repair_message(repair), file=sys.stderr)
            return 2
        except ConfigError as exc:
            print(f"Configuration error: {exc}", file=sys.stderr)
            return 2
        if (suspended := _daemon_repair(settings)) is not None:
            print(_repair_message(suspended), file=sys.stderr)
            return 2
        if args.readiness_command == "exclude-before":
            return asyncio.run(_cmd_exclude_before(settings, args.cutoff))
        if args.readiness_command == "show":
            return asyncio.run(_cmd_readiness_show(settings))
        if args.readiness_command == "coverage":
            return asyncio.run(_cmd_readiness_coverage(settings, days=args.days))
        return asyncio.run(_cmd_readiness_slots(settings, days=args.days))

    if args.command == "pair":
        try:
            settings = load_settings(validate=False)
        except ConfigurationRepair as repair:
            settings = repair.bootstrap
        except ConfigError as exc:
            print(f"Configuration error: {exc}", file=sys.stderr)
            return 2
        return asyncio.run(_cmd_pair_replace(settings, args.from_site, args.to_site))

    if args.command == "mode":
        try:
            settings = load_settings(validate=False)
        except ConfigurationRepair as repair:
            if args.mode_command == "show":
                return _cmd_mode_show_repair(repair)
            # Requests still reach the daemon, which refuses them in repair.
            settings = repair.bootstrap
        except ConfigError as exc:
            print(f"Configuration error: {exc}", file=sys.stderr)
            return 2
        if args.mode_command == "show":
            if (suspended := _daemon_repair(settings)) is not None:
                return _cmd_mode_show_repair(suspended)
            return asyncio.run(_cmd_mode_show(settings))
        return asyncio.run(_cmd_mode_set(
            settings, (args.target if args.mode_command == "set" else args.mode_command
                       if args.mode_command in ("manual", "resume") else "observe"),
            confirm=args.mode_command == "confirm-observe",
            duration=getattr(args, "duration", "one_hour"),
            keep_protection=not getattr(args, "no_keep_protection", False),
            yes=getattr(args, "yes", False),
        ))

    if args.command == "health":
        try:
            settings = load_settings(validate=False)
        except ConfigurationRepair as repair:
            setup_logging("WARNING")
            return asyncio.run(_cmd_repair_health(repair))
        except ConfigError as exc:
            print(f"Configuration error: {exc}", file=sys.stderr)
            return 2
        setup_logging("WARNING")
        if (suspended := _daemon_repair(settings)) is not None:
            return asyncio.run(_cmd_repair_health(suspended))
        return asyncio.run(_cmd_health(settings))

    if args.command == "forecast-eval":
        # Retired: point at `stats` without loading settings or touching anything.
        return _cmd_forecast_eval()

    if args.command == "backtest":
        # Retired: point at `stats` without loading settings or touching anything.
        return _cmd_backtest()

    try:
        settings = load_settings()
    except ConfigurationRepair as repair:
        if args.command != "run" or args.once:
            print(_repair_message(repair), file=sys.stderr)
            return 2
        # The daemon starts in repair from the bootstrap settings alone.
        settings = repair.bootstrap
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    setup_logging(settings.log_level)

    if args.command == "inverter":
        return asyncio.run(_cmd_inverter_show(settings))

    if args.command == "states":
        return asyncio.run(_cmd_states(settings, domain=args.domain, watch=args.watch))

    if args.command == "notify-test":
        return asyncio.run(_cmd_notify_test(settings))

    if args.command == "v2l":
        return asyncio.run(_cmd_v2l(settings))

    if args.command == "repair-stats":
        return asyncio.run(_cmd_repair_stats(settings))

    if args.command == "plan":
        return asyncio.run(_cmd_plan(settings, apply=args.apply))

    if args.command == "ask":
        return asyncio.run(_cmd_ask(settings, " ".join(args.message)))

    if args.command == "run":
        return asyncio.run(_cmd_run(settings, once=args.once))

    if args.command == "onboard":
        return asyncio.run(
            _cmd_onboard(
                settings, as_json=args.as_json, write=args.write, preset_name=args.preset
            )
        )

    if args.command == "generate-dashboard":
        return asyncio.run(_cmd_generate_dashboard(settings, output=args.output))

    if args.command == "backfill-load":
        if args.replace and (not args.derive or args.list_only):
            print("--replace requires --derive and cannot use --list", file=sys.stderr)
            return 2
        if args.derive and (args.source or settings.backfill_source_entity
                            or args.replace and args.source is not None):
            print(
                "--derive and --from / stored backfill_source_entity are mutually exclusive; "
                "pick one path.",
                file=sys.stderr,
            )
            return 2
        if args.replace:
            return asyncio.run(_cmd_rebuild_load(settings))
        return asyncio.run(
            _cmd_backfill_load(
                settings,
                source=args.source,
                list_only=args.list_only,
                derive=args.derive,
            )
        )

    if args.command == "import-csv":
        return _cmd_import_csv(settings, args.paths)

    if args.command == "pull-consumption":
        return asyncio.run(_cmd_pull_consumption(settings, days=args.days))

    if args.command == "learn-factors":
        return asyncio.run(_cmd_learn_factors(settings))

    if args.command == "context":
        return asyncio.run(_cmd_context(settings, args))

    if args.command == "solis":
        return asyncio.run(_cmd_solis_sync_clock(settings))

    if args.command == "export":
        if args.export_command == "supervise":
            return asyncio.run(_cmd_export_supervise(
                settings, ratings=args.rating, event=args.event))
        return asyncio.run(_cmd_export_end(settings, args.supervision_id))

    parser.error(f"unknown command: {args.command}")
    return 2  # pragma: no cover - argparse exits first


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
