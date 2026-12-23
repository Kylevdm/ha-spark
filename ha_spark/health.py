"""The ``health``/doctor command: probe everything ha-spark depends on.

Checks the HA REST API (via the Supervisor proxy or a dev URL), the HA WebSocket
auth handshake, the remote Ollama endpoint, and that the SQLite path is writable.
Output is human-readable. The exit code is ``0`` (all green), ``1`` (a critical
dependency failed — HA or SQLite), or ``2`` (degraded — only Ollama is down, for
which the deterministic offline parser is a valid fallback).
"""

from __future__ import annotations

import asyncio
import math
import re
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, tzinfo
from enum import Enum
from pathlib import Path
from uuid import UUID

import aiosqlite
import httpx
from pydantic import ValidationError

from ha_spark.api.site_pairing import load_pairing
from ha_spark.api.snapshot_v4 import Evidence, FlexibilityEvents
from ha_spark.api.topology_intake import (
    INVALID_MAJOR_LOADS,
    INVALID_SUPPLY_GUARD,
    INVALID_TOPOLOGY,
    TOPOLOGY_NOT_CONFIGURED,
)
from ha_spark.authority import load_authority, retirement_status
from ha_spark.config import Settings
from ha_spark.daemon_channel import submit_socket
from ha_spark.devices.inverters.solis_clock import (
    FAIL_AT,
    UNREADABLE,
    clock_entity,
    clock_error,
    clock_refusal,
    describe_error,
)
from ha_spark.energy.axle import AxleApiError, read_axle_event
from ha_spark.energy.derived_base_load import missing_ev_component_note
from ha_spark.energy.energy_ledger import missing_ledger_components
from ha_spark.energy.evidence_freshness import EvidenceFreshness
from ha_spark.energy.forecast import intervals_from_hourly_stats, load_timezone
from ha_spark.energy.ledger import ForecastLedger
from ha_spark.energy.meter_pull import meter_history_configured, read_meter_history
from ha_spark.energy.models import FreeSession
from ha_spark.energy.octopus import (
    HappyHourBooking,
    OctopusApiError,
    fetch_agreement_rates,
    fetch_free_electricity_sessions,
    fetch_happy_hours,
    fetch_planned_dispatches,
    fetch_standard_unit_rates,
    free_electricity_source,
    happy_hour_source,
)
from ha_spark.energy.planner import LIMITS_UNAVAILABLE_REASON
from ha_spark.energy.profile import history_coverage
from ha_spark.energy.session_allowance import (
    AllowanceOutcome,
    SessionAllowanceCounter,
    read_grid_import,
)
from ha_spark.energy.soc_integrity import SocStatus
from ha_spark.energy.solar_source import load_solar_source_kind
from ha_spark.energy.sources import (
    build_config,
    evidence_settings,
    parse_time,
    read_dispatch_evidence,
    read_dispatches_and_live,
    read_ev_hold_status,
)
from ha_spark.energy.tariff import in_overnight_window
from ha_spark.energy.topology import (
    Topology,
    effective_limits,
    legacy_topology,
    reserve_advisory,
    validate_charge_capacity,
)
from ha_spark.energy.topology_record import (
    PREVIEW_REASON,
    TOPOLOGY_RECORD_UNAVAILABLE,
    TOPOLOGY_SAVE_FAILED,
    UNAVAILABLE_REASON,
    LoadedTopology,
    load_topology_record,
    select_limits,
)
from ha_spark.ha.rest import HomeAssistantRest
from ha_spark.ha.statistics import statistics_during_period
from ha_spark.ha.websocket import (
    HomeAssistantAuthError,
    HomeAssistantWebSocket,
    _ws_failure,
)
from ha_spark.ollama import OllamaClient


class Status(Enum):
    """Outcome of a single health check."""

    OK = "ok"
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True)
class CheckResult:
    """The result of one health check."""

    name: str
    status: Status
    detail: str


# Checks ha-spark cannot run without. Ollama is deliberately excluded: when it is
# unreachable the offline intent parser takes over, so that is degraded, not broken.
_CRITICAL = frozenset({"HA REST", "HA WS", "SQLite", "Operating mode", "Configuration"})

_GLYPH = {Status.OK: "✓", Status.WARN: "⚠", Status.FAIL: "✗"}


# Matches SiteSnapshot.release_version: version characters only, safe to print.
_RELEASE_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}")


async def check_ha_rest(settings: Settings) -> CheckResult:
    """Probe the HA REST API by fetching ``/config``."""
    try:
        async with HomeAssistantRest(
            settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
        ) as rest:
            config = await rest.get_config()
        version = config.get("version", "?")
        return CheckResult("HA REST", Status.OK, f"HA {version} @ {settings.ha_rest_url}")
    except Exception as exc:  # noqa: BLE001 - a doctor reports failures, never raises
        return CheckResult("HA REST", Status.FAIL, f"{settings.ha_rest_url}: {exc!r}")


async def check_notify_service(settings: Settings) -> CheckResult:
    """Check that the configured notification service exists in Home Assistant."""
    if not settings.notify_service:
        return CheckResult("Notify service", Status.OK, "not configured")
    try:
        async with HomeAssistantRest(
            settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
        ) as rest:
            domains = await rest.get_services()
        for domain in domains:
            if not isinstance(domain, dict) or domain.get("domain") != "notify":
                continue
            services = domain.get("services")
            if isinstance(services, dict) and settings.notify_service in services:
                return CheckResult("Notify service", Status.OK, "available in Home Assistant")
    except Exception:  # noqa: BLE001 - an unreadable registry degrades health
        return CheckResult("Notify service", Status.WARN, "could not read HA services")
    return CheckResult("Notify service", Status.WARN, "configured service is missing in HA")


async def check_ha_websocket(settings: Settings) -> CheckResult:
    """Probe the HA WebSocket API by completing the auth handshake."""
    try:
        version = await HomeAssistantWebSocket.probe(
            settings.ha_websocket_url, settings.auth_token, timeout=settings.ha_timeout
        )
        return CheckResult("HA WS", Status.OK, f"auth ok (HA {version})")
    except HomeAssistantAuthError as exc:
        # Its text is our own words plus a checked short token.
        return CheckResult("HA WS", Status.FAIL, f"{settings.ha_websocket_url}: {exc}")
    except Exception as exc:  # noqa: BLE001
        # Our own words only: an exception's text can carry the server's close
        # reason, so name the class and, for a close, its numeric code.
        return CheckResult(
            "HA WS", Status.FAIL, f"{settings.ha_websocket_url}: {_ws_failure(exc)}"
        )


async def check_ollama(settings: Settings) -> CheckResult:
    """Probe the remote Ollama endpoint and that the configured model is present."""
    try:
        async with OllamaClient(
            settings.ollama_url, timeout=settings.ollama_health_timeout
        ) as client:
            models = await client.list_models()
    except Exception as exc:  # noqa: BLE001
        return CheckResult(
            "Ollama",
            Status.WARN,
            f"unreachable @ {settings.ollama_url} ({exc!r}); "
            "offline parser will be used, LLM features limited",
        )
    if settings.ollama_model in models:
        return CheckResult(
            "Ollama", Status.OK, f"{settings.ollama_model} @ {settings.ollama_url}"
        )
    return CheckResult(
        "Ollama",
        Status.WARN,
        f"reachable but '{settings.ollama_model}' not pulled "
        f"(ollama pull {settings.ollama_model}); have {models or 'none'}",
    )


async def check_sqlite(settings: Settings) -> CheckResult:
    """Confirm the SQLite path is writable (creates the data dir if absent)."""
    try:
        path = Path(settings.db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(str(path)) as db:
            await db.execute("CREATE TABLE IF NOT EXISTS _ha_spark_healthcheck (ts TEXT)")
            await db.execute("INSERT INTO _ha_spark_healthcheck (ts) VALUES ('ok')")
            await db.execute("DELETE FROM _ha_spark_healthcheck")
            await db.execute("DROP TABLE _ha_spark_healthcheck")
            await db.commit()
        return CheckResult("SQLite", Status.OK, f"writable @ {settings.db_path}")
    except Exception as exc:  # noqa: BLE001
        return CheckResult("SQLite", Status.FAIL, f"{settings.db_path}: {exc!r}")


async def check_ha_timezone(settings: Settings) -> CheckResult:
    """Compare HA's ``time_zone`` with the household clock (the ``timezone`` option).

    A mismatch only warns (#155): Axle times always carry an offset, so it
    touches times without one (Octopus dispatches) and the local day.
    """
    try:
        async with HomeAssistantRest(
            settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
        ) as rest:
            config = await rest.get_config()
    except Exception as exc:  # noqa: BLE001
        return CheckResult("Household clock", Status.WARN, f"HA time_zone unreadable: {exc!r}")
    ha_zone = config.get("time_zone")
    if ha_zone == settings.timezone:
        return CheckResult("Household clock", Status.OK, f"{settings.timezone} (HA agrees)")
    return CheckResult(
        "Household clock",
        Status.WARN,
        f"HA time_zone is {ha_zone!r} but ha-spark timezone is {settings.timezone!r}; "
        "times without an offset and the local day may be misread",
    )


_SOLIS_READBACK_FIELDS = (
    "timed_charge_current",
    "timed_discharge_current",
    "work_mode_bitfield",
    "timed_charge_start_hours",
    "timed_charge_start_minutes",
    "timed_charge_end_hours",
    "timed_charge_end_minutes",
    "timed_discharge_start_hours",
    "timed_discharge_start_minutes",
    "timed_discharge_end_hours",
    "timed_discharge_end_minutes",
)


async def check_legacy_solis_transport(settings: Settings, device_id: str) -> CheckResult:
    """The legacy overlay transport of one Solis inverter (#567); reads only.

    Every read-back sensor the driver verifies a write against must be readable.
    """
    name = f"Solis transport ({device_id})"
    if not settings.solis_control_hub:
        return CheckResult(name, Status.FAIL, "no control path")
    entity = ""
    try:
        async with HomeAssistantRest(
            settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
        ) as rest:
            for field in _SOLIS_READBACK_FIELDS:
                entity = f"sensor.{settings.solis_control_hub}_{field}"
                if not math.isfinite(float((await rest.get_state(entity)).state)):
                    raise ValueError
    except Exception:  # noqa: BLE001 - untrusted states and HTTP failures degrade health
        return CheckResult(name, Status.FAIL, f"overlay hub missing: {entity}")
    return CheckResult(
        name, Status.OK,
        "overlay hub readable; warning: HA 2027.10 removes YAML modbus: hubs",
    )


async def check_inverter_clock(settings: Settings) -> CheckResult:
    """Compare the Solis inverter clock with the household clock (#161)."""
    entity = clock_entity(settings.solis_control_hub)
    try:
        async with HomeAssistantRest(
            settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
        ) as rest:
            state = await rest.get_state(entity)
    except Exception as exc:  # noqa: BLE001
        return CheckResult(
            "Inverter clock",
            Status.WARN,
            f"{entity}: {exc!r}; add the clock sensor from "
            "docs/solis-control-modbus-overlay.yaml; export windows are refused until it reads",
        )
    tz = load_timezone(settings.timezone)
    tolerance = timedelta(minutes=settings.inverter_clock_tolerance_minutes)
    error = clock_error(state, tz)
    refusal = clock_refusal(state, datetime.now(UTC), tz, tolerance)
    if error is None:
        return CheckResult(
            "Inverter clock", Status.WARN, f"{entity} {UNREADABLE}; export windows are refused"
        )
    if refusal is None:
        return CheckResult(
            "Inverter clock", Status.OK, f"{describe_error(error)} of {settings.timezone}"
        )
    status = Status.FAIL if abs(error) >= FAIL_AT else Status.WARN
    return CheckResult("Inverter clock", status, f"{refusal}; export windows are refused")


def _evidence_options(view: dict[str, object]) -> Evidence | None:
    try:
        return Evidence.model_validate(view.get("evidence_options"))
    except ValidationError:
        return None


async def _check_native_ev_status(settings: Settings) -> CheckResult:
    try:
        reply = await submit_socket(settings, "integration_link")
    except OSError:
        reply = None
    view = (reply.integration_link or {}) if reply is not None and reply.error is None else {}
    options = _evidence_options(view)
    prefix = "from the integration"
    fresh = False
    if options is not None:
        effective = evidence_settings(settings, options)
        try:
            async with HomeAssistantRest(
                settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
            ) as rest:
                read = await read_dispatch_evidence(effective, rest, (), read_all=True)
            evidence = read.evidence
            fresh = any(value is not None for value in (
                evidence.ev_status_value, evidence.car_power_kw, evidence.grid_import_kw,
            ))
        except Exception:  # noqa: BLE001 - a failed read supplies no fresh evidence
            pass
    if fresh:
        return CheckResult("EV status", Status.OK, f"{prefix}; fresh draw source available")
    if view.get("dispatch_handover") is True:
        return CheckResult("EV status", Status.WARN,
                           f"{prefix}; dispatch handover enabled but no fresh draw source")
    detail = "evidence options unavailable" if options is None else "no fresh draw source"
    return CheckResult("EV status", Status.OK, f"{prefix}; {detail}")


async def check_ev_status(settings: Settings) -> CheckResult:
    """Show which evidence source is in effect and whether it can be read."""
    if retirement_status(settings) is not None:
        return await _check_native_ev_status(settings)
    source = "from add-on settings"
    entity = settings.ev_status_entity
    if not entity:
        return CheckResult("EV status", Status.OK,
                           f"{source}; not configured; EV charging holds disabled")
    try:
        async with HomeAssistantRest(
            settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
        ) as rest:
            charging = await read_ev_hold_status(settings, rest)
    except Exception:  # noqa: BLE001 - health reports failures, never raises
        charging = None
    if charging is None:
        return CheckResult("EV status", Status.WARN, f"{source}; {entity} unreadable")
    detail = "charging hold active" if charging else "readable; no charging hold"
    return CheckResult("EV status", Status.OK, f"{source}; {entity}: {detail}")


_REQUIRED_ENTITY_FIELDS = (
    "soc_entity",
    "battery_voltage_entity",
    "solar_tomorrow_entity",
    "octopus_rate_entity",
    "dispatch_entity",
    "ev_plug_entity",
    "ev_status_entity",
    "consumption_energy_entity",
    "charge_current_entity",
    "inverter_power_switch_entity",
)


def check_entity_config(settings: Settings) -> CheckResult:
    """Flag required entity fields left blank (ships unconfigured by default)."""
    native_solar = load_solar_source_kind(settings) == "native"
    native = retirement_status(settings) is not None
    legacy_fields = {"soc_entity", "battery_voltage_entity", "charge_current_entity",
                     "inverter_power_switch_entity", "octopus_rate_entity", "dispatch_entity",
                     "ev_plug_entity", "ev_status_entity"}
    unset = [f for f in _REQUIRED_ENTITY_FIELDS if not getattr(settings, f)
             and not (native_solar and f == "solar_tomorrow_entity")
             and not (native and f in legacy_fields)]
    if not settings.battery_power_entity:
        unset.append("battery_power_entity (glitch and stuck-SoC protection are off)")
    if not unset:
        return CheckResult("Entity config", Status.OK, "all required entities configured")
    return CheckResult(
        "Entity config",
        Status.WARN,
        f"unset: {', '.join(unset)} — run `ha-spark onboard` or set a preset",
    )


async def check_ledger_components(settings: Settings, now: datetime) -> CheckResult:
    fields = {
        "grid_import": "derive_grid_import_entity",
        "grid_export": "derive_grid_export_entity",
        "solar_generation": "derive_solar_generation_entity",
        "battery_charge": "derive_battery_charge_entity",
        "battery_discharge": "derive_battery_discharge_entity",
        "ev_charge": "derive_ev_charge_entity",
        "v2l": "v2l_power_entity",
    }
    missing = await missing_ledger_components(settings, now)
    if not missing:
        return CheckResult("Ledger sensors", Status.OK, "no missing ledger sensors detected")
    names = ", ".join(f"{field} ({getattr(settings, field)})"
                      for field in (fields[component] for component in missing))
    return CheckResult(
        "Ledger sensors", Status.WARN,
        f"{names} recorded nothing for a whole day. "
        "Statistics and savings may be incomplete. History can be refilled for about 10 days.",
    )


def _derived_ev_warnings(settings: Settings, *, dispatch_seen: bool = False) -> list[CheckResult]:
    if not settings.derive_grid_import_entity:
        return []
    note = missing_ev_component_note(settings, dispatch_seen=dispatch_seen)
    return [CheckResult("Derived EV component", Status.WARN, note)] if note else []


async def check_load_history(settings: Settings) -> CheckResult:
    """Report whether the load forecast has enough history for a slot profile."""
    entity = settings.consumption_energy_entity
    try:
        start = datetime.now(UTC) - timedelta(days=settings.profile_history_days)
        rows = await statistics_during_period(
            settings.ha_websocket_url,
            settings.auth_token,
            entity,
            start,
            period="hour",
            timeout=settings.ha_timeout,
        )
        intervals = intervals_from_hourly_stats(rows)
        if not intervals:
            return CheckResult(
                "Load history",
                Status.WARN,
                f"no hourly history for {entity}; see `ha-spark backfill-load`",
            )
        days, weekend_days = history_coverage(intervals, load_timezone(settings.timezone))
        if days >= settings.profile_min_days and weekend_days >= 2:
            return CheckResult(
                "Load history",
                Status.OK,
                f"slot profile ready ({days}d incl. {weekend_days} weekend) from {entity}",
            )
        return CheckResult(
            "Load history",
            Status.WARN,
            f"{days}/{settings.profile_min_days} days, {weekend_days}/2 weekend days "
            f"for {entity} — daily-median fallback; see `ha-spark backfill-load`",
        )
    except Exception as exc:  # noqa: BLE001
        return CheckResult("Load history", Status.WARN, f"{entity}: {exc!r}")


async def check_supply_guard(settings: Settings) -> CheckResult:
    """Confirm the supply-guard sensor reads as a number (or report it disabled)."""
    entity = settings.grid_power_entity
    if not entity:
        return CheckResult(
            "Supply guard", Status.OK, "disabled (grid_power_entity not set)"
        )
    try:
        async with HomeAssistantRest(
            settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
        ) as rest:
            state = await rest.get_state(entity)
        watts = float(state.state)
    except Exception as exc:  # noqa: BLE001
        return CheckResult(
            "Supply guard",
            Status.WARN,
            f"{entity}: {exc!r} — guard will skip ticks until it reads",
        )
    return CheckResult(
        "Supply guard",
        Status.OK,
        f"{watts:g} W from {entity} (limit {settings.supply_max_current_a:g} A)",
    )


async def _check_dynamic_tariff(settings: Settings) -> CheckResult:
    entity = settings.dynamic_rates_entity
    if not entity:
        return CheckResult("Tariff provider", Status.WARN, "dynamic_rates_entity not set")
    try:
        async with HomeAssistantRest(
            settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
        ) as rest:
            state = await rest.get_state(entity)
        rates = state.attributes.get("rates")
        n = len(rates) if isinstance(rates, list) else 0
    except Exception as exc:  # noqa: BLE001
        return CheckResult(
            "Tariff provider",
            Status.WARN,
            f"{entity}: {exc!r} — plans fall back to the fixed rate/window",
        )
    if not n:
        return CheckResult(
            "Tariff provider",
            Status.WARN,
            f"{entity}: no `rates` attribute — plans fall back to the fixed rate/window",
        )
    return CheckResult("Tariff provider", Status.OK, f"{n} rate slots from {entity}")


async def _check_octopus_intelligent_tariff(
    settings: Settings, client: httpx.AsyncClient,
) -> CheckResult:
    """Confirm dispatches and either rate source are readable without exposing secrets."""
    try:
        dispatches = await fetch_planned_dispatches(settings, client)
    except OctopusApiError:
        return CheckResult(
            "Tariff provider", Status.WARN,
            "Octopus dispatch read failed — plans fall back to the fixed rate/window",
        )
    rest_reason = "no standard rate slots"
    try:
        rates = await fetch_standard_unit_rates(
            settings, client,
            period_from=datetime.now(UTC),
            period_to=datetime.now(UTC) + timedelta(hours=48),
        )
    except OctopusApiError as exc:
        rates = ()
        rest_reason = str(exc)
    if rates:
        return CheckResult(
            "Tariff provider", Status.OK,
            f"{len(rates)} rate slots, {len(dispatches)} planned dispatch(es)",
        )
    try:
        live = await fetch_agreement_rates(settings, client)
    except OctopusApiError as exc:
        return CheckResult(
            "Tariff provider", Status.WARN,
            f"no live rates ({rest_reason}; {exc}) — plans fall back to the fixed rate/window",
        )
    return CheckResult(
        "Tariff provider", Status.OK,
        f"day {live.peak * 100:.2f}p / night {live.offpeak * 100:.2f}p "
        f"(account agreement), {len(dispatches)} planned dispatch(es)",
    )


async def check_free_electricity(
    settings: Settings, *, client: httpx.AsyncClient | None = None,
) -> CheckResult:
    """Report campaign eligibility and listed times without account or event identifiers."""
    name = "Free Electricity"
    source = free_electricity_source(settings)
    if source == "disabled":
        return CheckResult(name, Status.OK, "disabled")
    if source == "not_configured":
        return CheckResult(
            name, Status.OK, "not configured — set Octopus API key and account number",
        )
    async with (
        nullcontext(client) if client is not None
        else httpx.AsyncClient(timeout=settings.ha_timeout)
    ) as octopus:
        result = await fetch_free_electricity_sessions(settings, octopus)
    if result.failed:
        return CheckResult(name, Status.WARN, f"read failed ({result.reason})")
    if result.state == "not_enrolled":
        return CheckResult(name, Status.OK, "not enrolled")
    # The reader returns past events too; only a session not yet over is listed.
    times = "; ".join(
        f"{session.start.isoformat()} to {session.end.isoformat()}"
        for session in result.sessions if session.end > result.read_at
    )
    if not times:
        return CheckResult(name, Status.OK, "no session")
    return CheckResult(name, Status.OK, f"listed: {times}")


async def check_export_event_provider(settings: Settings) -> CheckResult:
    """Confirm that the Axle event source can be read without exposing its token."""
    if settings.export_event_provider == "none":
        return CheckResult("Export event provider", Status.OK, "none (disabled)")
    try:
        async with HomeAssistantRest(
            settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
        ) as rest:
            event = await read_axle_event(settings, rest)
    except AxleApiError as exc:
        return CheckResult(
            "Export event provider",
            Status.WARN,
            f"Axle event source unavailable: {exc}; plans keep the base schedule",
        )
    if event is None:
        return CheckResult("Export event provider", Status.OK, "Axle has no event scheduled")
    return CheckResult(
        "Export event provider",
        Status.OK,
        f"Axle export event {event.start.isoformat()} to {event.end.isoformat()}",
    )


async def _happy_hour_allowance_notes(
    settings: Settings, bookings: tuple[HappyHourBooking, ...], now: datetime, tz: tzinfo,
) -> list[str]:
    """Report each booking's allowance or saved-baseline status without writing."""
    sessions = tuple(
        FreeSession("happy_hour", booking.event_id, booking.start, booking.end)
        for booking in bookings if booking.end > now
    )
    if not sessions:
        return []
    try:
        async with HomeAssistantRest(
            settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout,
        ) as rest:
            grid_import = await read_grid_import(settings, rest, now)
        outcome = await SessionAllowanceCounter.from_settings(settings).inspect(
            sessions, reading=grid_import.reading, reason=grid_import.reason, now=now,
        )
    except Exception as exc:  # noqa: BLE001 - a diagnostic must never abort health
        outcome = AllowanceOutcome(reason=f"counter read failed ({type(exc).__name__})")
    notes = []
    for session in sessions:
        reason = outcome.session_reasons.get(session.session_id) or outcome.reason
        if reason:
            status = f"allowance unusable: {reason}"
        elif now >= session.start:
            status = f"underway: {outcome.remaining_kwh[session.session_id]:.2f} kWh remaining"
        elif (baseline := outcome.baseline_at.get(session.session_id)) is not None:
            status = f"baseline saved at {baseline.astimezone(tz):%Y-%m-%d %H:%M}"
        else:
            status = "no baseline yet"
        notes.append(f"{session.start.astimezone(tz):%Y-%m-%d %H:%M}: {status}")
    return notes


async def check_happy_hour(
    settings: Settings, *, client: httpx.AsyncClient | None = None,
) -> CheckResult:
    """Report the Weekend Happy Hour booking source without exposing its credentials."""
    source = happy_hour_source(settings)
    if source == "disabled":
        return CheckResult("Happy Hour", Status.OK, "disabled")
    if source == "not_configured":
        missing: list[str] = []
        if not settings.octopus_api_key:
            missing.append("the Octopus API key")
        if not settings.octopus_account_number:
            missing.append("the Octopus account number")
        if not settings.octopus_backend_api_url.strip():
            missing.append("the Octopus backend endpoint")
        names = ", ".join(missing[:-1]) + f" and {missing[-1]}" if len(missing) > 1 else missing[0]
        return CheckResult("Happy Hour", Status.OK, f"not configured; set {names}")
    async with (
        nullcontext(client) if client is not None
        else httpx.AsyncClient(timeout=settings.ha_timeout)
    ) as octopus:
        reading = await fetch_happy_hours(settings, octopus)
    if reading.failed:
        kind = f" ({reading.failure})" if reading.failure is not None else ""
        return CheckResult(
            "Happy Hour", Status.WARN,
            f"Happy Hour read failed{kind}; no Happy Hour is planned",
        )
    if not reading.bookings:
        return CheckResult("Happy Hour", Status.OK, "no booking")
    tz = load_timezone(settings.timezone)
    times = ", ".join(
        f"{booking.start.astimezone(tz):%Y-%m-%d %H:%M}-{booking.end.astimezone(tz):%H:%M}"
        for booking in reading.bookings
    )
    detail = f"booked: {times}"
    notes = await _happy_hour_allowance_notes(settings, reading.bookings, datetime.now(UTC), tz)
    if notes:
        detail += "; " + "; ".join(notes)
    return CheckResult("Happy Hour", Status.OK, detail)


async def check_meter_history(settings: Settings) -> CheckResult:
    """Report local meter history and the daemon's last pull; no supplier request."""
    name = "Meter history"
    configured = meter_history_configured(settings)
    try:
        history = await read_meter_history(settings.db_path)
    except Exception:
        if not configured:
            return CheckResult(name, Status.OK, "not configured")
        return CheckResult(name, Status.WARN, "store_unavailable")

    def stamp(value: datetime) -> str:
        return f"{value.astimezone(UTC):%Y-%m-%d %H:%M} UTC"

    details = [] if configured else ["not configured"]
    if history.first_start is not None and history.latest_end is not None:
        details.append(f"stored range: {stamp(history.first_start)} to {stamp(history.latest_end)}")
    else:
        details.append("no stored intervals")
    if history.last_attempt is not None and history.outcome is not None:
        details.append(f"last pull: {stamp(history.last_attempt)} ({history.outcome.value})")
    else:
        details.append("no pull yet")
    if history.last_success is not None:
        details.append(f"last successful pull: {stamp(history.last_success)}")
    status = Status.WARN if configured and history.outcome and history.outcome.failed else Status.OK
    return CheckResult(name, status, "; ".join(details))


async def check_tariff_provider(
    settings: Settings, *, client: httpx.AsyncClient | None = None,
) -> CheckResult:
    """Confirm the configured tariff provider reads end-to-end (`fixed` needs no live read)."""
    if settings.tariff_provider == "dynamic":
        return await _check_dynamic_tariff(settings)
    if settings.tariff_provider == "octopus_intelligent":
        async with (
            nullcontext(client) if client is not None
            else httpx.AsyncClient(timeout=settings.ha_timeout)
        ) as octopus:
            return await _check_octopus_intelligent_tariff(settings, octopus)
    return CheckResult("Tariff provider", Status.OK, "fixed (no live source)")


async def check_operating_mode(settings: Settings) -> CheckResult:
    """Read the store without initialisation; query only the daemon's live fault flag."""
    result = load_authority(settings)
    reply = await submit_socket(settings, "authority_status")
    if reply is not None and reply.authority is None:
        # A reachable daemon whose live status is unreadable may be hiding a save failure.
        return CheckResult("Operating mode", Status.FAIL, "daemon authority status unavailable")
    if reply is not None and reply.authority is not None:
        if reply.authority.get("save_failed"):
            return CheckResult("Operating mode", Status.FAIL, "authority save failure")
        if reply.authority.get("mode") == "authority_unknown":
            return CheckResult("Operating mode", Status.FAIL, "authority_unknown")
        if reply.authority.get("suspended"):
            return CheckResult("Operating mode", Status.FAIL, "suspended: configuration_repair")
        if reply.authority.get("authority_owner") == "integration":
            mode = reply.authority.get("mode")
            if mode in ("observe", "protect", "optimise"):
                return CheckResult("Operating mode", Status.OK, f"integration: {mode}")
            return CheckResult("Operating mode", Status.FAIL, "integration authority unavailable")
    if result.status == "uninitialised":
        # No daemon of this version has started yet; nothing can write either way.
        return CheckResult("Operating mode", Status.WARN, "uninitialised (daemon not yet started)")
    if result.status != "known" or result.state is None:
        return CheckResult("Operating mode", Status.FAIL, result.status)
    return CheckResult("Operating mode", Status.OK, result.state.committed_mode)


async def check_integration_link(settings: Settings) -> CheckResult:
    """Read daemon-only liveness; a missing integration is never a failure.

    Only validated values are printed: the reply is another process's output.
    """
    try:
        reply = await submit_socket(settings, "integration_link")
    except OSError:
        return CheckResult("Integration link", Status.WARN, "unknown (daemon connection lost)")
    if reply is None:
        # The add-on's startup health runs before the daemon: no link to report is not a fault.
        return CheckResult("Integration link", Status.OK, "unknown (no daemon running)")
    view = reply.integration_link
    state = view.get("state") if view is not None else None
    if reply.error is not None or view is None or state not in (
        "connected", "never_connected", "unreachable", "version_skew",
    ):
        return CheckResult("Integration link", Status.WARN, "unknown")
    detail = str(state)
    version = view.get("integration_release_version")
    if isinstance(version, str) and _RELEASE_VERSION.fullmatch(version):
        detail += f"; integration {version}"
    age = view.get("snapshot_age_s")
    if state == "connected" and type(age) is int and age >= 0:
        detail += f"; snapshot age {age}s"
    topology_reason = view.get("topology_reason")
    if topology_reason in (
        INVALID_TOPOLOGY, TOPOLOGY_NOT_CONFIGURED, TOPOLOGY_SAVE_FAILED,
        TOPOLOGY_RECORD_UNAVAILABLE,
    ):
        detail += f"; {topology_reason}"
    for field, code in (("major_loads_reason", INVALID_MAJOR_LOADS),
                        ("supply_guard_reason", INVALID_SUPPLY_GUARD)):
        if view.get(field) == code:
            detail += f"; {code}"
    source = view.get("solar_source")
    if source in ("native", "entities"):
        detail += f"; solar: {source}"
    if source == "native":
        solar_status = view.get("solar_status")
        if solar_status in ("ok", "stale", "auth_failed", "quota_exhausted", "no_data"):
            detail += f"; {solar_status}"
        fetch_age = view.get("solar_fetch_age_s")
        if type(fetch_age) is int and fetch_age >= 0:
            detail += f"; fetch age {fetch_age}s"
    return CheckResult(
        "Integration link", Status.OK if state == "connected" else Status.WARN, detail,
    )


async def check_authority_owner(settings: Settings) -> CheckResult:
    """Allowlisted owner, handshake and freshness diagnostics; never a permission."""
    try:
        reply = await submit_socket(settings, "integration_link")
    except OSError:
        reply = None
    view = reply.integration_link if reply is not None and reply.error is None else None
    owner = view.get("authority_owner") if view is not None else None
    retired = retirement_status(settings)
    if retired is not None and owner in (None, "addon"):
        # The durable marker, not a missing or stale snapshot, says who owns the site.
        owner = "integration" if retired == "retired" else "pending_addon"
    if owner not in ("addon", "integration", "pending_integration", "pending_addon"):
        return CheckResult("Authority owner", Status.WARN, "unknown; snapshot unavailable")
    state = view.get("state") if view is not None else None
    fresh = state == "connected"
    pending = owner in ("pending_integration", "pending_addon")
    return CheckResult(
        "Authority owner", Status.OK if fresh and not pending else Status.WARN,
        f"{owner}; handshake {'pending' if pending else 'settled'}; "
        f"snapshot {'fresh' if fresh else 'unavailable'}",
    )


async def check_site_pairing(settings: Settings) -> CheckResult:
    """Read pairing from disk and allowlist only the daemon's canonical refused id."""
    paired, trusted = load_pairing(settings)
    if not trusted:
        return CheckResult("Site pairing", Status.WARN, "pairing record untrusted")
    detail = f"paired {paired}" if paired is not None else "not paired"
    try:
        reply = await submit_socket(settings, "integration_link")
    except OSError:
        reply = None
    view = reply.integration_link if reply is not None and reply.error is None else None
    refused = view.get("refused_site_id") if view is not None else None
    try:
        valid = isinstance(refused, str) and str(UUID(refused)) == refused
    except Exception:  # noqa: BLE001 - untrusted diagnostics must never abort health
        valid = False
    if valid and refused != paired:
        return CheckResult(
            "Site pairing", Status.WARN,
            f"{detail}; last refused {refused} (site_not_paired; see ha-spark pair --replace)",
        )
    return CheckResult("Site pairing", Status.OK, detail)


async def check_native_soc(settings: Settings) -> CheckResult:
    """Report only validated snapshot SoC diagnostics from the local daemon."""
    try:
        reply = await submit_socket(settings, "integration_link")
    except OSError:
        return CheckResult("Native SoC", Status.WARN, "unknown (daemon connection lost)")
    if reply is None:
        return CheckResult("Native SoC", Status.WARN, "unknown (no daemon running)")
    view = reply.integration_link if reply.error is None else None
    status = view.get("native_soc_status") if view is not None else None
    if not isinstance(status, str) or status not in {s.value for s in SocStatus}:
        return CheckResult("Native SoC", Status.WARN, "unknown")
    if status != SocStatus.OK.value:
        return CheckResult(
            "Native SoC", Status.FAIL,
            f"snapshot SoC {status}; SoC-derived writes are blocked",
        )
    pct = view.get("native_soc_pct") if view is not None else None
    age = view.get("native_soc_age_s") if view is not None else None
    if (not isinstance(pct, (int, float)) or isinstance(pct, bool)
            or not 0 <= pct <= 100 or not math.isfinite(pct)
            or not isinstance(age, int) or isinstance(age, bool) or age < 0):
        return CheckResult("Native SoC", Status.WARN, "unknown")
    return CheckResult(
        "Native SoC", Status.OK, f"snapshot SoC {pct:g}%; trusted; read {age}s ago",
    )


async def check_flexibility_events(settings: Settings) -> CheckResult:
    """Re-validate the display-only IPC projection; never expose rejected values."""
    unavailable = CheckResult(
        "Export during events", Status.WARN, "integration state unavailable")
    try:
        reply = await submit_socket(settings, "integration_link")
        view = reply.integration_link if reply is not None and reply.error is None else None
        if not isinstance(view, dict) or view.get("state") != "connected":
            return unavailable
        events = FlexibilityEvents.model_validate(view.get("flexibility_events"))
        ratings = ", ".join(
            f"{key} {watts:.0f} W" for key, watts in sorted(events.export_ratings_w.items()))
        state = (f"on since {events.export_enabled_at.isoformat()}"
                 if events.export_during_events and events.export_enabled_at else "off")
        return CheckResult(
            "Export during events", Status.OK,
            f"{state}; ratings {ratings}" if ratings else f"{state}; no ratings")
    except Exception:  # noqa: BLE001 - no diagnostic failure may abort the other health rows
        return unavailable


def check_hold_release(settings: Settings) -> list[CheckResult]:
    """A WARN per owned hold whose release has been refused (#449); nothing otherwise.

    Reads the stored records only; names the reason category, never a state value.
    """
    result = load_authority(settings)
    if result.status != "known" or result.state is None:
        return []
    reasons = {
        "switch_unreadable": "power switch unreadable",
        "schedule_unverified": "schedule to restore not verified",
    }
    return [
        CheckResult(
            "Hold release", Status.WARN,
            f"{h.cause} hold release refused since "
            f"{h.release_refused_since.astimezone(UTC):%Y-%m-%d %H:%M} UTC: "
            f"{reasons.get(h.release_refused_reason or '', 'refused')}; battery still held",
        )
        for h in result.state.holds if h.release_refused_since is not None
    ]


def _evidence_detail(evidence: EvidenceFreshness) -> str:
    detail = (
        f"{evidence.validity}; effective report={evidence.reported_at}; "
        f"age={evidence.age_s}s; max-age={evidence.max_age_s}s; "
        f"sibling={'yes' if evidence.via_sibling else 'no'}"
    )
    return detail + (f"; {evidence.reason}" if evidence.reason else "")


def _evidence_number(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _integration_evidence_rows(raw: object) -> list[CheckResult]:
    """Validate the complete IPC projection before printing any of it."""
    unavailable = [CheckResult("Evidence", Status.WARN, "integration evidence unavailable")]
    if not isinstance(raw, dict) or not raw:
        return unavailable
    rows = []
    for source, item in raw.items():
        if source not in ("ev_status", "ev_plug", "ev_power", "live_dispatch",
                          "adjusted_rate", "dispatch_grid_power", "battery_direction"):
            return unavailable
        if not isinstance(item, dict):
            return unavailable
        validity, age, maximum, sibling = (
            item.get("validity"), item.get("age_s"), item.get("max_age_s"),
            item.get("via_sibling"))
        if (not isinstance(validity, str) or validity not in (
                "fresh", "stale", "future", "unknown") or type(sibling) is not bool
                or not _evidence_number(maximum)
                or not isinstance(maximum, (int, float)) or not 0 < maximum <= 86400
                or (age is not None and not _evidence_number(age))
                or (validity in ("fresh", "stale") and age is None)
                or (validity == "fresh" and isinstance(age, (int, float)) and age > maximum)
                or (sibling and (validity != "fresh" or source in (
                    "battery_direction", "dispatch_grid_power")))):
            return unavailable
        rows.append(CheckResult(
            f"Evidence {source}", Status.OK if validity == "fresh" else Status.WARN,
            f"integration; {validity}; age={age}s; max-age={maximum}s; "
            f"sibling={'yes' if sibling else 'no'}"))
    return rows


async def check_evidence_freshness(
    settings: Settings, *, client: httpx.AsyncClient | None = None,
) -> list[CheckResult]:
    """Read-only source validity; no hardware or authority-store writes.

    Supplier validity describes this diagnostic's own fetch, not a cached
    planner fetch. PlannerInputs separately retains the gather_inputs fetch time.
    """
    try:
        reply = await submit_socket(settings, "integration_link")
    except OSError:
        reply = None
    view = reply.integration_link if reply is not None and reply.error is None else None
    integration = view is not None and view.get("authority_owner") == "integration"
    integration_rows: list[CheckResult] = []
    if integration:
        # A snapshot older than the link window says nothing about current freshness.
        integration_rows = _integration_evidence_rows(
            view.get("evidence") if view and view.get("state") == "connected" else None)
    # On a retired site the dispatch rows above are the integration's own
    # observations. The EV status check separately probes purchase sources.
    dispatch_settings = evidence_settings(settings, None)
    reports: dict[str, datetime | None] = {}
    async with HomeAssistantRest(
        settings.ha_rest_url, settings.auth_token, timeout=settings.ha_timeout
    ) as rest:
        dispatches, _trusted, live = await read_dispatches_and_live(
            dispatch_settings, rest, report_times=reports
        )
        if settings.tariff_provider == "octopus_intelligent":
            try:
                async with (
                    nullcontext(client) if client is not None
                    else httpx.AsyncClient(timeout=settings.ha_timeout)
                ) as octopus:
                    await fetch_planned_dispatches(settings, octopus)
                reports["octopus_dispatch"] = datetime.now(UTC)
            except OctopusApiError:
                pass  # Unknown, never a trusted-empty schedule.
        snapshot = await read_dispatch_evidence(
            dispatch_settings, rest, dispatches, live_dispatch=live,
            report_times=reports, read_all=True,
        )
    results = integration_rows
    # run_health reports the provider warning even if an evidence read fails.
    if settings.tariff_provider != "octopus_intelligent" and (dispatches or live is True):
        results.extend(_derived_ev_warnings(settings, dispatch_seen=True))
    for source, evidence in snapshot.freshness.items():
        if integration and source not in ("battery_power", "octopus_dispatch"):
            continue  # The integration's own rows above gate holds on this site.
        detail = _evidence_detail(evidence)
        if source == "battery_power":
            detail += f"; direction={snapshot.battery_direction}"
            if settings.battery_power_discharge_sign is None:
                detail += "; set battery_power_discharge_sign"
        results.append(CheckResult(
            f"Evidence {source}",
            Status.OK if evidence.validity == "fresh" else Status.WARN,
            detail,
        ))
    return results


async def check_effective_limits(
    settings: Settings, *, topology: Topology | None = None,
    overnight_base_load_kw: float | None = None,
    source: str = "legacy", note: str | None = None,
) -> CheckResult:
    """Show effective budgets and their source; forecast evidence adds a reserve advisory.

    Missing or unusable forecast evidence skips the advisory, never blocks health.
    """
    try:
        cfg = build_config(settings, settings.battery_voltage_v)
        topology = topology if topology is not None else legacy_topology(cfg, cfg.driver_kind)
        limits = effective_limits(topology)
        bank, connection = limits.banks[0], limits.connections[0]
        validate_charge_capacity(
            bank, connection,
            charge_efficiency=cfg.charge_efficiency if cfg.charge_efficiency > 0 else 1.0,
        )
    except (ValidationError, ValueError):
        return CheckResult("Effective limits", Status.WARN, LIMITS_UNAVAILABLE_REASON)
    if overnight_base_load_kw is not None:
        advisory = reserve_advisory(topology, connection, overnight_base_load_kw)
        if advisory is not None:
            return CheckResult("Effective limits", Status.WARN, advisory)
    detail = (
        f"{source}: charge {bank.charge_kw:.2f} kW DC; discharge {bank.discharge_kw:.2f} kW; "
        f"import {connection.import_kw:.2f} kW; site export {connection.site_export_kw:.2f} kW"
    )
    return CheckResult("Effective limits", Status.OK,
                       detail if note is None else f"{detail}; {note}")


async def _overnight_base_load_kw(settings: Settings) -> float | None:
    """The latest recorded load forecast's peak kW over the charge window, or None."""
    try:
        tz = load_timezone(settings.timezone)
        async with ForecastLedger(settings.db_path) as ledger:
            records = await ledger.forecasts_since(datetime.now(tz).date() - timedelta(days=1))
        slots = max(
            (r for r in records if r.slots is not None and len(r.slots) == 48),
            key=lambda r: r.made_at, default=None,
        )
        if slots is None or slots.slots is None:
            return None
        start, end = parse_time(settings.charge_window_start), parse_time(
            settings.charge_window_end)
        window = [
            float(kwh) * 2 for i, kwh in enumerate(slots.slots)
            if in_overnight_window(time(i // 2, 30 * (i % 2)), start, end)
        ]
        return max(window) if window and all(math.isfinite(v) for v in window) else None
    except Exception:  # noqa: BLE001 - advisory evidence only; never blocks health
        return None


async def check_limits(settings: Settings) -> CheckResult:
    """The limits source (#542): legacy, native or native (preview only), with advisory."""
    selection = select_limits(load_topology_record(settings), settings)
    if selection.source == "unavailable":
        return CheckResult("Effective limits", Status.WARN, UNAVAILABLE_REASON)
    overnight = await _overnight_base_load_kw(settings)
    if selection.source == "native (preview only)":
        if selection.preview is None:
            return CheckResult("Effective limits", Status.WARN, PREVIEW_REASON)
        writer = "native" if selection.actuation is not None else "legacy"
        return await check_effective_limits(
            settings, topology=selection.preview, overnight_base_load_kw=overnight,
            source=selection.source,
            note=f"{PREVIEW_REASON}; the writer keeps the {writer} limits",
        )
    return await check_effective_limits(
        settings, topology=selection.actuation, overnight_base_load_kw=overnight,
        source=selection.source,
    )


async def check_native_solis_transports(
    settings: Settings, inverter_ids: tuple[str, ...],
) -> list[CheckResult]:
    """Read validation for all native inverters in one read-only daemon request."""
    if not inverter_ids:
        return []
    view: dict[str, object] | None = None
    try:
        reply = await submit_socket(settings, "integration_link")
        if reply is not None and reply.error is None:
            view = reply.integration_link
    except OSError:
        pass
    devices = view.get("devices") if view is not None else None
    results = []
    for inverter_id in inverter_ids:
        status, detail = Status.WARN, "validation unknown"
        if settings.solis_control_hub:
            status, detail = Status.FAIL, "inconsistent"
        elif view is not None and view.get("state") == "connected" and isinstance(devices, list):
            matches = [d for d in devices if isinstance(d, dict) and d.get("id") == inverter_id]
            if len(matches) == 1 and matches[0].get("transport") == "native":
                device = matches[0]
                if device.get("validation") == "validated" and device.get("reason") is None:
                    status, detail = Status.OK, "validated"
                elif device.get("validation") == "read_only" and device.get("reason") in (
                    "unvalidated_identity", "identity_read_failed", "v2_tou_firmware",
                    "caching_on", "gateway_not_owned", "unreachable",
                ):
                    detail = str(device["reason"])
        results.append(CheckResult(f"Solis transport ({inverter_id})", status, detail))
    return results


async def check_topology_record(settings: Settings) -> CheckResult:
    """Read the same durable acceptance record as daemon, CLI and agent previews."""
    loaded = load_topology_record(settings)
    detail: str = loaded.kind
    if loaded.revision is not None:
        detail += f"; revision {loaded.revision}"
    if loaded.reason is not None:
        detail += f"; {loaded.reason}"
    return CheckResult("Topology", Status.WARN if loaded.kind == "unavailable" else Status.OK,
                       detail)


def check_discharge_ceiling(settings: Settings, loaded: LoadedTopology) -> list[CheckResult]:
    """Warn when accepted native discharge exceeds the effective legacy ceiling.

    The default (3.68 kW, the G98 bound) is compared too, set or not.
    """
    if loaded.kind != "native" or loaded.topology is None:
        return []
    try:
        limits = effective_limits(loaded.topology)
    except (ValidationError, ValueError):
        return []
    ceiling = settings.battery_discharge_ceiling_kw
    banks = {bank.id: bank for bank in loaded.topology.banks}
    results = []
    for inverter, limit in zip(loaded.topology.inverters, limits.inverters, strict=True):
        if inverter.transport != "native":
            continue
        bank = banks[inverter.bank_id]
        kw = limit.discharge_a * bank.nominal_voltage_v / 1000
        if kw > ceiling:
            amps = math.floor(ceiling * 1000 / bank.nominal_voltage_v)
            results.append(CheckResult(
                "Discharge ceiling", Status.WARN,
                f"native discharge {kw:.2f} kW ({inverter.id}) is above "
                f"battery_discharge_ceiling_kw {ceiling:.2f} kW; "
                f"set its DC discharge limit to {amps} A to keep the lower ceiling",
            ))
    return results


async def run_health(settings: Settings) -> list[CheckResult]:
    """Run all checks concurrently, returning results in a stable order."""
    loaded = load_topology_record(settings)
    native_ids = tuple(
        inv.id for inv in loaded.topology.inverters if inv.transport == "native"
    ) if loaded.topology is not None else ()
    native_rows = await check_native_solis_transports(settings, native_ids) if native_ids else []
    # An all-native topology has no overlay path to check; the synthesized
    # main_inverter device would otherwise always report "no control path".
    all_native = loaded.topology is not None and len(native_ids) == len(
        loaded.topology.inverters
    ) > 0
    uses_octopus = (
        settings.tariff_provider == "octopus_intelligent"
        or free_electricity_source(settings) == "active"
        or happy_hour_source(settings) == "active"
    )
    async with (
        httpx.AsyncClient(timeout=settings.ha_timeout) if uses_octopus else nullcontext()
    ) as client:
        octopus = {"client": client} if client is not None else {}
        results = await asyncio.gather(
            check_operating_mode(settings),
            check_integration_link(settings),
            check_authority_owner(settings),
            check_site_pairing(settings),
            *([check_native_soc(settings), check_flexibility_events(settings)]
              if retirement_status(settings) is not None else []),
            check_ha_rest(settings),
            *([check_notify_service(settings)] if settings.notify_service else []),
            check_ha_websocket(settings),
            check_ollama(settings),
            check_sqlite(settings),
            check_load_history(settings),
            check_supply_guard(settings),
            check_limits(settings),
            check_topology_record(settings),
            check_tariff_provider(settings, **octopus),
            check_free_electricity(settings, **octopus),
            check_export_event_provider(settings),
            check_happy_hour(settings, **octopus),
            check_meter_history(settings),
            check_ha_timezone(settings),
            *([check_ev_status(settings)] if (
                settings.ev_status_entity or retirement_status(settings) is not None
            ) else []),
            *(
                check_legacy_solis_transport(settings, device.id)
                for device in settings.devices
                if device.type == "inverter" and device.driver == "solis"
                and device.id not in native_ids and not all_native
            ),
            *(
                [check_inverter_clock(settings)]
                if settings.inverter == "solis" and settings.solis_control_hub
                else []
            ),
        )
        try:
            evidence = await check_evidence_freshness(settings, **octopus)
        except Exception as exc:  # noqa: BLE001 - a diagnostic must never abort health
            evidence = [CheckResult(
                "Evidence freshness", Status.WARN, f"could not read ({type(exc).__name__})"
            )]
    ledger_sensors = await check_ledger_components(settings, datetime.now(UTC))
    return [*results, *native_rows, *check_discharge_ceiling(settings, loaded),
            check_entity_config(settings), ledger_sensors, *_derived_ev_warnings(settings),
            *check_hold_release(settings), *evidence]


async def run_repair_health(bootstrap: Settings, reasons: list[str]) -> list[CheckResult]:
    """Configuration repair: report the suspension and the stored authority, nothing live.

    Reasons name fields only. No HA, supplier or device check runs without a
    trusted configuration.
    """
    loaded = load_authority(bootstrap)
    stored = "authority unknown"
    if loaded.status == "known" and loaded.state is not None:
        transition = loaded.state.transition
        stored = (
            f"stored mode {loaded.state.committed_mode}, {len(loaded.state.holds)} hold(s), "
            f"transition {transition.target if transition else 'none'}"
        )
    detail = (
        "configuration repair: protection and optimisation suspended "
        f"({stored}); {'; '.join(reasons)}"
    )
    return [
        CheckResult("Configuration", Status.FAIL, detail),
        await check_operating_mode(bootstrap),
        await check_integration_link(bootstrap),
        await check_site_pairing(bootstrap),
    ]


def format_report(results: list[CheckResult]) -> str:
    """Render results as aligned ``glyph name  detail`` lines."""
    width = max((len(r.name) for r in results), default=0)
    return "\n".join(f"{_GLYPH[r.status]} {r.name:<{width}}  {r.detail}" for r in results)


def exit_code(results: list[CheckResult]) -> int:
    """0 = all green, 1 = a critical check failed, 2 = degraded (Ollama only)."""
    if any(r.status is Status.FAIL and r.name in _CRITICAL for r in results):
        return 1
    if any(r.status is not Status.OK for r in results):
        return 2
    return 0
