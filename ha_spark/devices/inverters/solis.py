"""Solis inverter driver: native timed-slot charge control over a thin HA
``modbus:`` overlay (the ``solis_control`` hub stood up in #90), plus the
declarative power-switch reconcile (ADR-0003 rule 2, #140): ha-spark owns both
edges of the whole-inverter enable, driving it to ``Off`` while a dispatch hold
is active and ``On`` otherwise. That reconcile is ``reconcile_holds``, a seam of
its own rather than a step of ``apply`` (#143) — it answers to the clock, not to
a plan diff, so it runs every minute while ``apply`` stays half-hourly.

Control surface (decided in #82, validated by live-fire #83, register map from
#100/#80 — **no tier-A source; cross-checked live 2026-09-08**): the timed-slot
holding registers, written *natively* via ``modbus.write_register`` and read
back through the overlay's own ``sensor.<hub>_*`` entities. ha-spark never
imports pymodbus — HA owns the connection; this is a normal HA service call.

The solax integration's "update charge/discharge times" button is itself a
multi-register block write starting at 43143, so there is **no separate commit
step**: writing the 8-register window block *is* the commit (see
``docs/solis-control-modbus-overlay.yaml`` and RUN-83-log). The charge-current
register (43141) is a standalone single-register write that applies on write.

Slot windows carry a clock face and no date, so an export window is only
programmed once that clock face next comes round *at* its own event (#144).
Until then the event is deferred and re-offered each tick; without this, an
Axle event with a day's notice would discharge the battery a day early, outside
the paid window. The inverter fires that face on its *own* clock, so arming also
requires a fresh inverter-clock reading that agrees with the household clock
(#161).

The shared authority gate decides side effects for each ownership class:
``simulate`` logs intended writes, ``on`` permits real ``call_service``, and
refused authority emits a non-verified ``[REFUSED]`` line without writing.
Each write isolates its own failure and reads back to confirm the device took it.
The forced-charge program (window + current) additionally refuses when grid charging
is not permitted by the
inverter's work mode (bit 5); the live rate-tier throttle is not so gated. The
SoC fallback uses the same forced-charge sequence with an explicitly configured
current and the configured cheap-rate window, validated as one schedule before
every apply (#422): an above-limit current is blocked with the case named,
never silently clamped, and the schedule it applies is charge-only through
controls that read back.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING, Literal, NamedTuple, TypeVar
from zoneinfo import ZoneInfo

import httpx

from ha_spark.authority import AuthorityState, AuthorityStore, HoldDevice, HoldRecord
from ha_spark.devices.base import (
    Capability,
    ClockSyncOutcome,
    HoldContract,
    HoldValidation,
    fmt_hhmm,
)
from ha_spark.devices.execution import (
    ExecutionContext,
    Ownership,
    ReleaseBackoff,
    device_action,
    execution_context,
)
from ha_spark.devices.inverters.solis_clock import (
    CLOCK_SYNC_REG,
    STALE_AFTER,
    clock_entity,
    clock_error,
    clock_refusal,
    clock_registers,
    describe_error,
)
from ha_spark.devices.outcomes import ActionLine, ActionOutcome, is_verified
from ha_spark.devices.registry import register
from ha_spark.energy.evidence_freshness import check_report_time
from ha_spark.energy.export_notifications import (
    ExportNotificationStore,
    make_notice,
    parse_event_id,
    send_once,
)
from ha_spark.energy.export_store import ExportEventStore
from ha_spark.energy.models import ChargeIntent, ExportIntent, window_hours
from ha_spark.energy.soc_integrity import MAX_UNCHANGED, SocMeasurement, SocStatus
from ha_spark.energy.topology import (
    FIXED_EXPORT_CEILING_REFUSAL,
    FIXED_EXPORT_COMMAND_A,
    BatteryBank,
    EffectiveLimits,
    LegacyTopology,
    Topology,
    charge_setpoint_a,
    driver_capabilities,
    effective_limits,
    legacy_topology,
)
from ha_spark.logging import get_logger

if TYPE_CHECKING:  # avoid an import cycle: config imports devices.base at runtime
    from ha_spark.config import DeviceConfig, Settings
    from ha_spark.ha.models import EntityState
    from ha_spark.ha.rest import HomeAssistantRest

log = get_logger(__name__)

# --- Solis S5 AC-coupled register map (holding registers). No tier-A source;
# from #80/#100 reverse-engineering, cross-checked against the live inverter
# 2026-09-08. The window block matches solax-modbus's WRITE_MULTI for the
# "update charge/discharge times" button (plugin_solis.py). ---
_CHARGE_CURRENT_REG = 43141  # DC amps x10 (raw 600 == 60.0 A)
_DISCHARGE_CURRENT_REG = 43142  # DC amps x10 (raw 625 == 62.5 A)
# WRITE_MULTIPLE base per slot; 8 consecutive registers, in this order:
#   charge start h/m, charge end h/m, discharge start h/m, discharge end h/m.
_SLOT_BLOCK_REG = {1: 43143, 2: 43153, 3: 43163}
# Overlay sensor suffixes for the 8-register window block, block order.
_WINDOW_FIELDS = (
    "timed_charge_start_hours",
    "timed_charge_start_minutes",
    "timed_charge_end_hours",
    "timed_charge_end_minutes",
    "timed_discharge_start_hours",
    "timed_discharge_start_minutes",
    "timed_discharge_end_hours",
    "timed_discharge_end_minutes",
)
_SLOT_SUFFIX = {1: "", 2: "_2", 3: "_3"}


def _window_part(index: int, value: float | None) -> int | None:
    """A whole hour (even index) or minute (odd index) window field, else ``None``."""
    maximum = 23 if index % 2 == 0 else 59
    if value is None or not math.isfinite(value) or not value.is_integer():
        return None
    return int(value) if 0 <= value <= maximum else None
# Current register scale: the overlay sensor decodes raw/10 to amps; encode x10.
_CURRENT_SCALE = 10.0
# HA's update_entity service is asynchronous with respect to the Modbus
# overlay sensors. The ~5 s write-to-read-back latency first seen (#164) came
# from the RS485 gateway's storage mode, not the overlay's scan_interval; with
# storage off a landed write reads back in ~1.5 s median, <=7 s (#287). Observe
# for up to ~15 s after each write: it costs nothing once a write lands, it is
# the headroom the zero-confirm loop runs inside, and it is deliberately finite
# so a stale overlay can never hold the caller.
_READ_BACK_ATTEMPTS = 16
_READ_BACK_DELAY_SECONDS = 1.0
# After this many consecutive refused releases, the schedule check that a
# release needs runs at most once per interval (#448). Starting defaults.
_RELEASE_BACKOFF_AFTER = 5
_RELEASE_BACKOFF_INTERVAL = timedelta(minutes=10)
# The gap must outlast the ~4 s spurious 0.0 the overlay reports around program
# writes (#178); five reads assume _READ_BACK_DELAY_SECONDS stays at 1.0 s.
_ZERO_CONFIRM_GAP_READS = 5
# Work-mode bitfield: bit 5 (mask 32) == grid charging permitted. A forced grid
# charge is refused by firmware when this is unset, so assert it, never write it.
_GRID_CHARGE_BIT = 1 << 5
# The fixed export command shared with the planner's export selection (#557 T4).
_FIXED_EXPORT_A = FIXED_EXPORT_COMMAND_A["solis"]
assert _FIXED_EXPORT_A is not None
_EXPORT_CURRENT_A: float = _FIXED_EXPORT_A
_EXPORT_CURRENT_RAW = 625
# Shared verbatim with the planner's export selection (#536/#537).
FIXED_EXPORT_REFUSAL = FIXED_EXPORT_CEILING_REFUSAL
# A sync is confirmed only when the read-back is this close to the household
# clock: the write truncates to whole seconds and a poll adds a little latency.
_CLOCK_SYNC_READ_BACK = timedelta(seconds=10)
T = TypeVar("T")


def _refused(mode: str) -> ActionLine:
    return ActionLine(f"[REFUSED] {mode.removeprefix('refuse:')}", ActionOutcome.REFUSED)


class _ApplyResult(NamedTuple):
    """Action lines and read-back verdicts from one forced-charge apply pass."""

    lines: list[ActionLine]
    current_ok: bool
    window_verified: bool
    cleanup_ok: bool


def _is_zero_target(target: float | list[int]) -> bool:
    if isinstance(target, list):
        return not any(target)
    return target == 0


def _discharge_half(
    export_window: tuple[datetime, datetime] | None, kept_discharge: list[int] | None
) -> list[int]:
    """Slot 1's discharge half: the export window, a kept one, or zeros."""
    if export_window is not None:
        start, end = export_window
        return [start.hour, start.minute, end.hour, end.minute]
    return kept_discharge or [0, 0, 0, 0]


# A legacy setting outside the topology envelope narrows every limit to zero.
_LIMITS_INVALID = "the legacy limits are outside the supported topology"


def legacy_limits(settings: Settings) -> tuple[LegacyTopology, EffectiveLimits] | None:
    """The legacy Solis topology and its effective limits under ``settings``.

    ``None`` when the settings fall outside the topology envelope: callers then
    narrow to zero (no charge current, no export, no fallback, no supply
    headroom), never to a default limit.
    """
    from ha_spark.energy.sources import build_config  # import cycle, see apply

    try:
        topology = legacy_topology(build_config(settings, settings.battery_voltage_v), "solis")
    except (ValueError, TypeError):
        return None
    return topology, effective_limits(topology)


# After native acceptance an unusable durable record narrows every limit to zero.
_LIMITS_UNAVAILABLE = "the accepted topology record is unavailable"


def active_limits(
    settings: Settings, execution: ExecutionContext | None = None,
) -> tuple[Topology, EffectiveLimits] | str:
    """The limits driving this writer under the context's accepted record (#542).

    A native topology drives it only on an exact single-inverter match; otherwise
    the last accepted supported topology, else the legacy settings. A reason
    string narrows every limit to zero (no current, no export, no fallback).
    """
    from ha_spark.energy.topology_record import select_limits  # import cycle, see apply

    context = execution or execution_context()
    selection = select_limits(context.limits_in_force(settings), settings)
    if selection.source == "unavailable":
        return _LIMITS_UNAVAILABLE
    if selection.actuation is None:
        limits = legacy_limits(settings)
        return _LIMITS_INVALID if limits is None else limits
    return selection.actuation, effective_limits(selection.actuation)


def _bank(topology: Topology, effective: EffectiveLimits) -> BatteryBank:
    """The bank holding this writer's single inverter."""
    return next(b for b in topology.banks if b.id == effective.inverters[0].bank_id)


def _charge_limit_a(topology: Topology, effective: EffectiveLimits) -> float:
    """The effective per-inverter charge limit capped by its bank's DC charge limit."""
    return min(effective.inverters[0].charge_a, _bank(topology, effective).charge_limit_a)


def charge_voltage_v(settings: Settings, execution: ExecutionContext | None = None) -> float:
    """DC volts for this writer's W<->A conversions: the active bank's nominal voltage.

    Equal to ``battery_voltage_v`` for the legacy topology; unusable limits keep
    the setting (every command then narrows to zero anyway).
    """
    limits = active_limits(settings, execution)
    if isinstance(limits, str):
        return settings.battery_voltage_v
    return _bank(*limits).nominal_voltage_v


def _commanded_current_a(
    settings: Settings, requested_a: float, execution: ExecutionContext | None = None,
) -> int:
    """Whole amps at or below the effective inverter and bank charge limits, rounded down."""
    limits = active_limits(settings, execution)
    if isinstance(limits, str):
        return 0
    topology, effective = limits
    try:
        amps = charge_setpoint_a(
            min(requested_a, _bank(topology, effective).charge_limit_a),
            topology.inverters[0],
            effective.inverters[0],
        )
    except ValueError:
        return 0
    return 0 if amps is None else math.floor(amps)


def _fixed_export_refusal(
    settings: Settings, execution: ExecutionContext | None = None,
) -> str | None:
    """Refuse the fixed export command above the inverter's or bank's discharge ceiling.

    Compared in amps, so the legacy bank's exact kW export ceiling never takes a
    current round trip. In addition to every other export gate.
    """
    limits = active_limits(settings, execution)
    if isinstance(limits, str):
        return limits
    topology, effective = limits
    inverter = effective.inverters[0]
    bank = next(b for b in topology.banks if b.id == inverter.bank_id)
    bank_a = min(
        bank.discharge_limit_a,
        sum(i.discharge_a for i in effective.inverters if i.bank_id == bank.id),
    )
    if _EXPORT_CURRENT_A > min(inverter.discharge_a, bank_a):
        return FIXED_EXPORT_REFUSAL
    return None


@dataclass(frozen=True)
class FallbackSchedule:
    """A validated fallback charge schedule (#422): current and window, export off.

    Export/discharge is disabled by construction and the controls are the
    fixed read-back-capable set, so the schedule the device applies can only
    be a bounded charge in the configured cheap window.
    """

    current_a: int
    window_start: time
    window_end: time


# The fallback's own controls, each one written and read back through the
# overlay (43141 current, 43143 window block). A control outside this set may
# not carry a fallback: it has no verified read-back path here.
_FALLBACK_CONTROLS = frozenset({Capability.CHARGE_WINDOW, Capability.CHARGE_RATE})


def validate_fallback_schedule(
    settings: Settings,
    *,
    export: ExportIntent | None = None,
    controls: frozenset[Capability] = _FALLBACK_CONTROLS,
    execution: ExecutionContext | None = None,
) -> FallbackSchedule | str:
    """Validate the fallback charge schedule; one named reason per invalid case.

    Pure: settings (plus the candidate's own export and controls, which the
    fallback's construction never varies) → either a valid schedule or the
    named reason it is invalid, so the caller blocks with the case named
    instead of clamping (#422). Re-run immediately before every apply against
    the settings in force then: a limit lowered below the fallback current
    blocks the next apply.
    """
    if export is not None:
        return "the fallback schedule must not program export or discharge"
    unsupported = sorted(str(control) for control in controls - _FALLBACK_CONTROLS)
    if unsupported:
        return f"fallback control {', '.join(unsupported)} has no read-back support"
    configured = settings.solis_fallback_current_a
    if configured is None:
        return "solis_fallback_current_a is not configured"
    if not math.isfinite(configured):
        return "solis_fallback_current_a is not a finite current"
    if configured < 1:
        return "solis_fallback_current_a must be a current of at least 1 A"
    if not math.isfinite(settings.max_charge_current_a) or settings.max_charge_current_a <= 0:
        return "max_charge_current_a is not a positive finite limit"
    if configured > settings.max_charge_current_a:
        return (
            f"solis_fallback_current_a ({configured:g} A) is above max_charge_current_a "
            f"({settings.max_charge_current_a:g} A)"
        )
    ceiling_a = driver_capabilities("solis").charge_ceiling_a
    if ceiling_a is None or configured > ceiling_a:
        return (
            f"solis_fallback_current_a ({configured:g} A) is above the inverter "
            f"register limit ({ceiling_a:g} A)"
        )
    if not math.isfinite(settings.battery_voltage_v) or settings.battery_voltage_v <= 0:
        return "battery_voltage_v is not a positive finite limit"
    if not math.isfinite(settings.supply_max_current_a) or settings.supply_max_current_a <= 0:
        return "supply_max_current_a is not a positive finite limit"
    if not math.isfinite(settings.supply_voltage_v) or settings.supply_voltage_v <= 0:
        return "supply_voltage_v is not a positive finite limit"
    window: dict[str, time] = {}
    for side, raw in (
        ("start", settings.charge_window_start),
        ("end", settings.charge_window_end),
    ):
        try:
            parsed = time.fromisoformat(raw)
        except ValueError:
            return f"charge_window_{side} '{raw}' is not a valid HH:MM time"
        # Python 3.14 reads hour 24 as midnight; the clock face has no 24:00.
        if raw.removeprefix("T").startswith("24"):
            return f"charge_window_{side} '{raw}' is not a valid HH:MM time"
        # The household clock face the Slot 1 registers encode is naive whole
        # minutes: an offset-attached or sub-minute time is not a time on it.
        if parsed.tzinfo is not None or parsed.second or parsed.microsecond:
            return f"charge_window_{side} '{raw}' is not a time on the household clock"
        window[side] = parsed
    if window["start"] == window["end"]:
        return "the fallback charge window is zero-length"
    # After the window checks: the effective limits are derived from settings
    # that include the window, so a bad window keeps its own named reason.
    limits = active_limits(settings, execution)
    if isinstance(limits, str):
        return limits
    topology, effective = limits
    # Native limits replace the legacy fields (#542): the effective inverter
    # and bank charge limits and the bank's nominal voltage. For the legacy
    # topology these equal the checks above, so their reasons come first.
    bank = _bank(topology, effective)
    limit_a = _charge_limit_a(topology, effective)
    if configured > limit_a:
        return (
            f"solis_fallback_current_a ({configured:g} A) is above the effective "
            f"charge limit ({limit_a:g} A)"
        )
    charge_w = configured * bank.nominal_voltage_v
    supply_w = effective.connections[0].import_kw * 1000
    if charge_w > supply_w:
        return (
            f"fallback charge power ({charge_w:.0f} W) is above the site supply limit "
            f"({supply_w:.0f} W)"
        )
    return FallbackSchedule(
        current_a=math.floor(configured + 1e-9),
        window_start=window["start"],
        window_end=window["end"],
    )


def validated_fallback_current_a(
    settings: Settings, execution: ExecutionContext | None = None,
) -> int | None:
    """The validated fallback current, or ``None`` while the schedule is invalid."""
    result = validate_fallback_schedule(settings, execution=execution)
    return result.current_a if isinstance(result, FallbackSchedule) else None


@register("solis")
class SolisDevice:
    """Solis: native timed-slot charge (modbus overlay) + power-switch hold."""

    capabilities = frozenset(
        {
            Capability.CHARGE_WINDOW,
            Capability.CHARGE_RATE,
            Capability.STOP_DISCHARGE,
            Capability.FALLBACK_SCHEDULE,
            Capability.EXPORT_WINDOW,
            Capability.CLOCK_SYNC,
        }
    )
    # Transitional `Charger`-protocol compat (`chargers.charger_for`);
    # superseded by `Capability.CHARGE_RATE in capabilities` in Task 6.
    supports_live_rate = True

    def __init__(
        self, config: DeviceConfig, settings: Settings, rest: HomeAssistantRest,
        *, execution: ExecutionContext | None = None,
    ) -> None:
        self._execution = execution or execution_context()
        self._coordinator = self._execution.coordinator_for(config, settings)
        self._config = config
        self._settings = settings
        self._rest = rest
        self._hub = settings.solis_control_hub
        self._slave = settings.solis_modbus_slave

    async def _diagnostic_number(self, field: str) -> float | None:
        """Read an overlay value without refreshing, writing, or substituting config."""
        try:
            state = await self._rest.get_state(self._sensor(field))
            value = float(state.state)
            return value if math.isfinite(value) else None
        except (httpx.HTTPError, ValueError, TypeError):
            return None

    async def hold_validation(self) -> HoldValidation:
        """Qualify this model, never the Solis driver family as a whole."""
        identity: dict[str, int | None] = {}
        for address, field in ((33000, "model_word"), (35000, "inverter_type_definition"),
                               (33289, "tou_version")):
            value = await self._diagnostic_number(field)
            identity[str(address)] = (
                int(value) if value is not None and value.is_integer() and 0 <= value <= 65535
                else None
            )
        words = ", ".join(
            f"{address}=0x{value:04X}" if value is not None else f"{address}=unknown"
            for address, value in identity.items()
        )
        source = "inverter read"
        reason = "validated reference identity"
        mismatch = any(identity[key] is not None and identity[key] != expected
                       for key, expected in (("33000", 0x0026), ("35000", 0x2031)))
        if mismatch:
            reason = f"not validated: Solis model differs from reference ({words})"
        elif identity["33289"] == 0xAA55:
            reason = f"not validated: V2 TOU is incompatible with V1 slots ({words})"
        elif identity["33000"] is None or identity["35000"] is None:
            source = "owner confirmation" if self._settings.solis_model_confirmed else "unreadable"
            reason = ("validated reference identity by owner confirmation" if
                      self._settings.solis_model_confirmed else
                      f"not validated: identity unreadable, no owner confirmation ({words})")
        contract = None
        readable = identity["33000"] is not None and identity["35000"] is not None
        if (not mismatch and identity["33289"] != 0xAA55
                and (readable or self._settings.solis_model_confirmed)):
            contract = HoldContract(
                hold="whole-inverter power switch Off; preserve resident schedule",
                release="power switch On only after readable pre-read; restore confirmed schedule",
                read_back="verify switch, slot 1 and charge current through HA",
                evidence_freshness=(
                    "fresh source reports required; cached state alone is insufficient"
                ),
            )
        return HoldValidation(identity, source, contract, reason)

    async def resident_charge_window(self) -> tuple[time, time] | None:
        """The resident slot-1 charge window read back; unknown ⇒ ``None``.

        The same overlay GETs ``resident_diagnostic`` makes (#418): no refresh,
        no write, and the configured window is never substituted for the
        resident one. ``None`` is "unknown", and unknown is not verified (#420).
        """
        parts: list[int] = []
        for index, field in enumerate(_WINDOW_FIELDS[:4]):
            part = _window_part(index, await self._diagnostic_number(field))
            if part is None:
                return None
            parts.append(part)
        return (time(parts[0], parts[1]), time(parts[2], parts[3]))

    async def verified_resident_charge_window(self, now: datetime) -> tuple[time, time] | None:
        """The resident slot-1 charge window only when every field reports fresh (#444).

        A cached HA state is not a live picture. The overlay advances
        ``last_reported`` only on change, so an unchanged field may be vouched
        for by the hub's inverter clock, which changes every poll (#419's
        sibling rule, capped at ``MAX_UNCHANGED``), against the inverter-side
        ``battery_power_max_age_seconds``. GETs only; any stale, future,
        unknown or unreadable field means unknown (``None``).
        """
        max_age = self._settings.battery_power_max_age_seconds
        if max_age is None:
            return None
        # A field older than MAX_UNCHANGED is stale even under a longer max-age.
        max_age = min(max_age, MAX_UNCHANGED.total_seconds())
        sibling: datetime | None = None
        try:
            clock = await self._rest.get_state(clock_entity(self._hub))
            if clock.state not in ("unavailable", "unknown", ""):
                sibling = clock.last_reported
        except httpx.HTTPError:
            pass
        parts: list[int] = []
        for index, field in enumerate(_WINDOW_FIELDS[:4]):
            try:
                state = await self._rest.get_state(self._sensor(field))
                value: float | None = float(state.state)
            except httpx.HTTPError:
                return None
            except (ValueError, TypeError):
                value = None
            part = _window_part(index, value)
            freshness = check_report_time(
                state.last_reported, now=now, max_age_s=max_age,
                option="battery_power_max_age_seconds", sibling_reported_at=sibling,
            )
            if part is None or freshness.validity != "fresh":
                return None
            parts.append(part)
        return (time(parts[0], parts[1]), time(parts[2], parts[3]))

    async def verified_charge_current_a(self, now: datetime) -> float | None:
        """Read Slot 1's current with the resident window's report-time rule; GETs only."""
        max_age = self._settings.battery_power_max_age_seconds
        if max_age is None:
            return None
        max_age = min(max_age, MAX_UNCHANGED.total_seconds())
        try:
            clock = await self._rest.get_state(clock_entity(self._hub))
            state = await self._rest.get_state(self._sensor("timed_charge_current"))
            current = float(state.state)
        except (httpx.HTTPError, ValueError, TypeError):
            return None
        if not math.isfinite(current) or current < 0:
            return None
        sibling = clock.last_reported if clock.state not in ("unavailable", "unknown", "") else None
        freshness = check_report_time(
            state.last_reported, now=now, max_age_s=max_age,
            option="battery_power_max_age_seconds", sibling_reported_at=sibling,
        )
        return current if freshness.validity == "fresh" else None

    async def resident_diagnostic(self) -> dict[str, object]:
        """Read slot 1, 43141 and the configured switch; unknown never means configured."""
        window = await self.resident_charge_window()
        current = await self._diagnostic_number("timed_charge_current")
        switch = "unknown"
        entity = self._config.entities.get("power_switch", "")
        if entity:
            try:
                state = (await self._rest.get_state(entity)).state.strip().lower()
                if state in {"on", "off"}:
                    switch = state
            except httpx.HTTPError:
                pass
        fresh = window is not None and (
            await self.verified_resident_charge_window(datetime.now(UTC)) == window
        )
        return {
            "charge_window": (
                f"{fmt_hhmm(window[0])}–{fmt_hhmm(window[1])}" if window else "unknown"
            ),
            "charge_window_fresh": ("yes" if fresh else "no") if window else "unknown",
            "charge_current_a": current if current is not None and current >= 0 else "unknown",
            "power_switch": switch,
        }

    # --- planning ---

    def planned_rate_w(self, intent: ChargeIntent) -> float:
        return solis_current_a(intent, self._settings, self._execution) * charge_voltage_v(
            self._settings, self._execution
        )

    # --- apply: the forced-charge sequence ---

    @device_action(Ownership.CHARGING)
    async def apply_fallback(self, soc: SocMeasurement) -> list[ActionLine]:
        """Apply the validated cheap-window fallback using the normal Solis gates.

        The SoC reading is carried for timing and diagnostics only. The plan
        target, plan window, and any planned export cannot affect this request.
        The schedule is re-validated here, immediately before every apply,
        against the settings in force now (#422): an above-limit current is
        blocked with the case named, never clamped.
        """
        validated = validate_fallback_schedule(self._settings, execution=self._execution)
        if isinstance(validated, str):
            return [
                ActionLine(
                    f"[BLOCKED] Solis fallback invalid: {validated}", ActionOutcome.BLOCKED
                )
            ]
        intent = ChargeIntent(
            target_soc_pct=0.0,
            soc=soc,
            window_start=validated.window_start,
            window_end=validated.window_end,
        )
        mode = self._coordinator.mode
        if mode.startswith("refuse:"):
            return [_refused(mode)]
        description = (
            f"Solis fallback at {validated.current_a} A in "
            f"{fmt_hhmm(validated.window_start)}-{fmt_hhmm(validated.window_end)}"
        )
        if mode == "simulate":
            return [
                ActionLine(
                    f"[SIMULATE] {description} would be programmed (not written)",
                    ActionOutcome.SIMULATED,
                )
            ]
        if mode != "on":
            return [
                ActionLine(
                    f"[SKIP] {description} not written (mode {mode})", ActionOutcome.SIMULATED
                )
            ]

        result = await self._apply(intent, validated.current_a)
        if result.current_ok and result.window_verified and result.cleanup_ok:
            result.lines.append(
                ActionLine(f"[FALLBACK] {description} read-back verified", ActionOutcome.VERIFIED)
            )
        else:
            detail = next(
                (line for line in result.lines if not is_verified(line)),
                "real read-back verification was not completed",
            )
            result.lines.append(
                ActionLine(f"[FAILED] {description} unconfirmed: {detail}", ActionOutcome.FAILED)
            )
        return result.lines

    async def apply(self, intent: ChargeIntent) -> list[ActionLine]:
        return (await self._apply(intent, None)).lines

    @device_action(Ownership.CHARGING)
    async def _apply(
        self, intent: ChargeIntent, fallback_current_a: float | None, *, releasing: bool = False
    ) -> _ApplyResult:
        mode = self._coordinator.mode
        if mode.startswith("refuse:"):
            return _ApplyResult([_refused(mode)], False, False, False)
        # load_timezone, not ZoneInfo: a minimal container without tzdata (or a
        # typo'd option) must degrade to UTC, not raise before the reconcile and
        # the SoC guard have run and cost the daemon every device write.
        # Imported here for the same reason as the TYPE_CHECKING block above:
        # forecast imports config, which imports devices.base at runtime.
        from ha_spark.energy.forecast import load_timezone

        tz = load_timezone(self._settings.timezone)
        now = datetime.now(tz)
        # The power-switch reconcile is not here: it is `reconcile_holds`, its own
        # per-minute seam (#143). Every caller makes one pass before it applies,
        # so the switch has already settled by the time `_require_power_switch_on`
        # reads it — otherwise export would be refused on the very tick a hold
        # ends, against a state already being corrected.
        lines: list[ActionLine] = []
        # SoC-unreadable guard: soc_now==0 from a dead sensor would size a max charge.
        # Apply this safety decision in every mode; the write helpers below
        # suppress side effects while simulate reports the block as a preview.
        if not intent.soc.ok and fallback_current_a is None:
            prefix = "[SIMULATE] " if mode == "simulate" else ""
            line = ActionLine(
                f"{prefix}[BLOCKED] {intent.soc.reason}; not charging to "
                f"{intent.target_soc_pct:.0f}%",
                (ActionOutcome.SIMULATED if prefix else ActionOutcome.BLOCKED),
            )
            log.warning(line)
            lines.append(line)
            return _ApplyResult(lines, False, False, False)
        current_a = _commanded_current_a(
            self._settings,
            solis_current_a(intent, self._settings, self._execution)
            if fallback_current_a is None
            else fallback_current_a,
            self._execution,
        )
        raw_export = getattr(intent, "export", None)
        export_store = ExportEventStore(self._settings.db_path)
        previous_export_record = None
        is_fallback = fallback_current_a is not None
        if mode == "on" and raw_export is None and export_store.exists and not is_fallback:
            async with export_store:
                previous_export_record = await export_store.load()
        export_error: str | None = None
        preserve_resident_export = False
        if (
            mode in ("on", "simulate")
            and raw_export is None
            and not getattr(intent, "export_trusted", True)
            and await self._has_live_verified_export(now)
        ):
            prefix = "[SIMULATE] " if mode == "simulate" else ""
            line = ActionLine(
                f"{prefix}[SKIP] Axle event read untrusted; preserving the verified export window",
                (ActionOutcome.SIMULATED if prefix else ActionOutcome.UNCHANGED_VERIFIED),
            )
            log.warning(line)
            return _ApplyResult([line], False, False, False)
        export = _export_window(intent, tz)
        export_ready = export is not None
        # Slot 1's verified discharge half, kept when an untrusted hold read
        # refuses a new window (#143 §3).
        kept_discharge: list[int] | None = None
        if (
            is_fallback
            and mode in ("on", "simulate")
            and export_store.exists
            and await self._has_live_verified_export(now)
        ):
            try:
                resident = await self._read_slot_block(1)
            except Exception:  # noqa: BLE001 - never clobber an unreadable live export
                line = ActionLine(
                    "[BLOCKED] Solis fallback held: live verified export slot 1 is unreadable",
                    ActionOutcome.BLOCKED,
                )
                log.info(line)
                return _ApplyResult([line], False, False, False)
            if any(resident[4:]):
                kept_discharge = resident[4:]
        if raw_export is not None and export is None:
            export_ready = False
            export_error = "malformed export window"
            lines.append(
                ActionLine(f"[BLOCKED] export refused: {export_error}", ActionOutcome.BLOCKED)
            )
        elif export_ready:
            assert export is not None
            export_error = _validate_export(intent, export)
            if export_error is None:
                export_error = _fixed_export_refusal(self._settings, self._execution)
            if export_error is None:
                export_error = _export_not_yet_armed(export, now)
                if export_error is not None and mode in ("on", "simulate"):
                    preserve_resident_export = await self._has_matching_live_verified_export(
                        raw_export, export, now
                    )
            if export_error is None and intent.hold_overlaps(*export):
                # Hold beats export on overlap: the reconcile will hold the
                # inverter `Off` inside the event, so refuse the whole window
                # rather than program a discharge that is cut mid-slot. Tested
                # against the window, not the clock: a morning dispatch must not
                # refuse an evening event, and an evening dispatch must refuse it
                # even when the plan is computed hours earlier.
                export_error = "a dispatch hold overlaps the export window"
            if export_error is None and not intent.hold_trusted:
                export_error, kept_discharge = await self._untrusted_holds_export(
                    export, mode, now
                )
            # After the hold checks, so a terminal refusal is never reported
            # as the retryable clock hold. A read, so `simulate` takes it too.
            if export_error is None and mode in ("on", "simulate"):
                export_error = await self._clock_refusal(raw_export, export, now, tz)
            # A release programs the plan before its own On write (#424), which
            # follows only once this pass reads back; the switch is Off until then.
            if mode in ("on", "simulate") and export_error is None and not releasing:
                export_error = await self._require_power_switch_on()
            if export_error is not None:
                export_ready = False
                prefix = "[SIMULATE] " if mode == "simulate" else ""
                lines.append(
                    ActionLine(
                        f"{prefix}[BLOCKED] export refused: {export_error}",
                        (ActionOutcome.SIMULATED if prefix else ActionOutcome.BLOCKED),
                    )
                )
            else:
                discharge_ok, discharge_line = await self._write_discharge_current_result()
                lines.append(discharge_line)
                export_ready = discharge_ok
                if not discharge_ok:
                    export_error = "discharge current was not confirmed"
                    lines.append(
                        ActionLine(
                            "[BLOCKED] export refused: discharge current was not confirmed",
                            ActionOutcome.BLOCKED,
                        )
                    )
        # Grid-charge gate for the whole forced-charge program: read the work
        # mode once. A real write is refused when bit 5 is unset (firmware would
        # ignore the force anyway), and simulate must preview the same decision.
        blocked = (
            await self._assert_grid_charge_allowed()
            if mode in ("on", "simulate")
            else None
        )
        # Current is the safety prerequisite for slot 1. If an existing window
        # is active at another current, deactivate it and confirm zero before
        # attempting the current transition. This leaves a failed transition
        # safe at zero rather than continuing an old, higher-rate window.
        deactivation_line: ActionLine | None = None
        preserve_prefix = "[SIMULATE] " if mode == "simulate" else ""
        preserve_line = ActionLine(
            f"{preserve_prefix}[SKIP] preserving the verified export window "
            "while it is not yet armed",
            (ActionOutcome.SIMULATED if preserve_prefix else ActionOutcome.UNCHANGED_VERIFIED),
        )
        if preserve_resident_export:
            current_ok = True
            current_line = preserve_line
        elif mode == "on" and blocked is None:
            current_ok, current_line, deactivation_line = await self._prepare_slot_one_current(
                intent,
                _discharge_half(export if export_ready else None, kept_discharge),
                current_a=current_a,
                fallback=is_fallback,
            )
        else:
            current_ok, current_line = await self._write_charge_current_result(
                intent, blocked, current_a=current_a, fallback=is_fallback
            )
        if deactivation_line is not None:
            lines.append(deactivation_line)
        lines.append(current_line)
        window_block = None if current_ok else (blocked or "planned current was not confirmed")
        if preserve_resident_export:
            window_line = preserve_line
        else:
            window_line = await self._write_charge_window(
                intent,
                window_block,
                export_window=export if export_ready else None,
                kept_discharge=kept_discharge,
                charge_current_a=current_a,
            )
        lines.append(window_line)
        window_verified = is_verified(window_line)
        if mode == "on" and raw_export is not None and export_ready and not window_verified:
            export_ready = False
            export_error = "timed export window was not confirmed"
        # Zero-guard the slots the planner does not drive so a stale manual
        # window (charge 2/3, any discharge) can't actuate behind the plan.
        cleanup_ok = True
        for slot in (2, 3):
            slot_ok, slot_line = await self._zero_guard_slot(slot)
            lines.append(slot_line)
            cleanup_ok = cleanup_ok and slot_ok
        if mode in ("on", "simulate") and not is_fallback:
            if raw_export is not None or export_store.exists:
                await self._persist_export_state(raw_export, export, export_ready, window_line)
            await self._notify_export_lifecycle(
                raw_export,
                export,
                export_ready,
                export_error,
                window_line,
                now,
                previous_export_record,
                mode,
            )
        return _ApplyResult(lines, current_ok, window_verified, cleanup_ok)

    async def set_charge_rate(self, watts: float) -> ActionLine:
        voltage_v = charge_voltage_v(self._settings, self._execution)
        amps = (
            _commanded_current_a(self._settings, watts / voltage_v, self._execution)
            if voltage_v > 0
            else 0
        )
        return await self._set_current(amps, f"set charge current to {amps} A ({watts:.0f} W)")

    async def read_charge_rate(self) -> float:
        """Read the live charge-current register (via the overlay sensor).

        Does not catch: callers isolate read failures (the supply guard skips
        the tick)."""
        state = await self._rest.get_state(self._sensor("timed_charge_current"))
        return float(state.state) * charge_voltage_v(self._settings, self._execution)

    # --- internal writes (mode-gated, failure-isolated, read-back verified) ---

    @device_action(Ownership.CHARGING)
    async def _write_charge_window(
        self,
        intent: ChargeIntent,
        blocked: str | None,
        *,
        export_window: tuple[datetime, datetime] | None = None,
        kept_discharge: list[int] | None = None,
        charge_current_a: float | None = None,
    ) -> ActionLine:
        """Program charge slot 1's window block, write-if-changed, read-back verified.

        Writing the 8-register block at 43143, including its optional discharge
        half, is the commit. There is no separate commit step."""
        desc = (
            f"set charge window {fmt_hhmm(intent.window_start)}-{fmt_hhmm(intent.window_end)} "
            f"for the {window_hours(intent.window_start, intent.window_end):.1f} h window"
        )
        if export_window is not None:
            export_start, export_end = export_window
            desc += (
                f" and export {export_start:%H:%M}-{export_end:%H:%M}"
                f" at {_EXPORT_CURRENT_A:g} A"
            )
        elif kept_discharge is not None:
            desc += " and keep the verified export window"
        mode = self._coordinator.mode
        if mode.startswith("refuse:"):
            return _refused(mode)
        keeps_discharge = export_window is not None or kept_discharge is not None
        current_a = (
            solis_current_a(intent, self._settings, self._execution)
            if charge_current_a is None
            else charge_current_a
        )
        zero_charge = keeps_discharge and current_a <= 0
        if mode == "simulate":
            if blocked:
                if not keeps_discharge:
                    line = ActionLine(
                        f"[SIMULATE] [BLOCKED] {desc}: {blocked}", ActionOutcome.SIMULATED
                    )
                    log.warning(line)
                    return line
                if not zero_charge:
                    try:
                        await self._read_slot_block(1)
                    except Exception:  # noqa: BLE001 - match the live fail-closed check
                        line = ActionLine(
                            f"[SIMULATE] [BLOCKED] {desc}: slot 1 state unreadable",
                            ActionOutcome.SIMULATED,
                        )
                        log.warning(line)
                        return line
                charge_action = (
                    "clear the charge schedule"
                    if zero_charge
                    else "preserve the resident charge schedule"
                )
                if export_window is not None:
                    export_start, export_end = export_window
                    export_action = (
                        f"set export {export_start:%H:%M}-{export_end:%H:%M}"
                        f" at {_EXPORT_CURRENT_A:g} A"
                    )
                else:
                    export_action = "keep the verified export window"
                line = ActionLine(
                    f"[SIMULATE] would {charge_action} and {export_action}", ActionOutcome.SIMULATED
                )
                log.info(line)
                return line
            log.info("[SIMULATE] would %s", desc)
            return ActionLine(f"[SIMULATE] would {desc}", ActionOutcome.SIMULATED)
        if mode in ("off", "observe"):
            return ActionLine(f"[{mode.upper()}] computed: {desc}", ActionOutcome.SIMULATED)
        if blocked and not keeps_discharge:
            # Grid-charge permission is not a prerequisite for clearing a
            # resident discharge schedule. Inspect the block first so an
            # ordinary blocked charge request still reports BLOCKED when no
            # export window is resident. A failed inspection fails closed.
            try:
                existing = await self._read_slot_block(1)
            except Exception:
                return ActionLine(f"[BLOCKED] {desc}: {blocked}", ActionOutcome.BLOCKED)
            if any(existing[4:]):
                return await self._clear_discharge_window(desc)
            return ActionLine(f"[BLOCKED] {desc}: {blocked}", ActionOutcome.BLOCKED)
        if blocked and keeps_discharge and not zero_charge:
            # An export write must not be gated by the charge-only work-mode
            # bit. Preserve the resident charge half and replace the discharge
            # half in one atomic Slot 1 block.
            try:
                existing = await self._read_slot_block(1)
            except Exception:  # noqa: BLE001 - fail closed
                return ActionLine(f"[FAILED] {desc}: slot 1 state unreadable", ActionOutcome.FAILED)
            charge_values = existing[:4]
        elif zero_charge:
            charge_values = [0, 0, 0, 0]
        else:
            charge_values = [
                intent.window_start.hour,
                intent.window_start.minute,
                intent.window_end.hour,
                intent.window_end.minute,
            ]
        discharge_values = _discharge_half(export_window, kept_discharge)
        want_block = [*charge_values, *discharge_values]
        try:
            wrote, zero_confirmed = await self._apply_slot_block(1, want_block)
            mismatch = (
                None
                if zero_confirmed
                else await self._verify_slot_block(1, want_block, refresh=wrote)
            )
        except Exception:  # noqa: BLE001 - isolate per action
            log.error("[FAILED] %s", desc)
            return ActionLine(f"[FAILED] {desc}", ActionOutcome.FAILED)
        if mismatch:
            log.warning("[WARNING] %s, but %s", desc, mismatch)
            return ActionLine(f"[WARNING] {desc}, but {mismatch}", ActionOutcome.UNVERIFIED)
        return (
            ActionLine(f"[APPLIED] {desc}", ActionOutcome.VERIFIED)
            if wrote
            else ActionLine(f"[SKIP] {desc} (already set)", ActionOutcome.UNCHANGED_VERIFIED)
        )

    @device_action(Ownership.CHARGING)
    async def _clear_discharge_window(self, desc: str) -> ActionLine:
        """Clear only Slot 1's discharge half, preserving any charge schedule."""
        mode = self._coordinator.mode
        if mode.startswith("refuse:"):
            return _refused(mode)
        safe_desc = desc.replace("set charge window", "set timed charge schedule")
        clear_desc = f"clear timed export window ({safe_desc})"
        if mode == "simulate":
            return ActionLine(f"[SIMULATE] would {clear_desc}", ActionOutcome.SIMULATED)
        if mode in ("off", "observe"):
            return ActionLine(f"[{mode.upper()}] computed: {clear_desc}", ActionOutcome.SIMULATED)
        try:
            existing = await self._read_slot_block(1)
            want = existing[:4] + [0, 0, 0, 0]
            wrote, zero_confirmed = await self._apply_slot_block(1, want)
            mismatch = (
                None
                if zero_confirmed
                else await self._verify_slot_block(1, want, refresh=wrote)
            )
        except Exception:  # noqa: BLE001 - cleanup is failure-isolated
            log.error("[FAILED] %s", clear_desc)
            return ActionLine(f"[FAILED] {clear_desc}", ActionOutcome.FAILED)
        if mismatch:
            return ActionLine(f"[WARNING] {clear_desc}, but {mismatch}", ActionOutcome.UNVERIFIED)
        return (
            ActionLine(f"[APPLIED] {clear_desc}", ActionOutcome.VERIFIED)
            if wrote
            else ActionLine(
                f"[SKIP] {clear_desc} (already clear)", ActionOutcome.UNCHANGED_VERIFIED
            )
        )

    @device_action(Ownership.CHARGING)
    async def _write_charge_current_result(
        self,
        intent: ChargeIntent,
        blocked: str | None,
        *,
        current_a: float | None = None,
        fallback: bool = False,
    ) -> tuple[bool, ActionLine]:
        """Write and freshly verify the planned current, returning success separately."""
        # Whole amps at or below the effective limit, min(owner, 62.5 A driver ceiling).
        amps = _commanded_current_a(
            self._settings,
            solis_current_a(intent, self._settings, self._execution)
            if current_a is None else current_a,
            self._execution,
        )
        desc = _charge_current_description(
            intent, self._settings, amps, fallback=fallback
        )
        mode = self._coordinator.mode
        if mode.startswith("refuse:"):
            return False, _refused(mode)
        if blocked and mode in ("on", "simulate"):
            prefix = "[SIMULATE] " if mode == "simulate" else ""
            line = ActionLine(
                f"{prefix}[BLOCKED] {desc}: {blocked}",
                (ActionOutcome.SIMULATED if prefix else ActionOutcome.BLOCKED),
            )
            log.warning(line)
            return False, line
        return await self._set_current_result(amps, desc)

    @device_action(Ownership.CHARGING)
    async def _prepare_slot_one_current(
        self,
        intent: ChargeIntent,
        planned_discharge: list[int],
        *,
        current_a: float | None = None,
        fallback: bool = False,
    ) -> tuple[bool, ActionLine, ActionLine | None]:
        """Make slot 1 safe before changing its planned charge current.

        ``planned_discharge`` is the discharge half this apply will program."""
        amps = _commanded_current_a(
            self._settings,
            solis_current_a(intent, self._settings, self._execution)
            if current_a is None else current_a,
            self._execution,
        )
        current_desc = _charge_current_description(
            intent, self._settings, amps, fallback=fallback
        )
        mode = self._coordinator.mode
        if mode.startswith("refuse:"):
            return False, _refused(mode), None
        zeros = [0] * len(_WINDOW_FIELDS)
        try:
            resident = await self._read_slot_block(1)
            active = resident != zeros
            if not active:
                zero_confirmed = await self._confirm_zero_target(
                    zeros, lambda: self._verify_slot_block(1, zeros)
                )
                active = zero_confirmed is not True
        except Exception:  # noqa: BLE001 - do not guess at an active window
            line = ActionLine(
                f"[FAILED] {current_desc}: slot 1 state unreadable", ActionOutcome.FAILED
            )
            log.error(line)
            return False, line, None
        if not active:
            ok, line = await self._set_current_result(amps, current_desc)
            return ok, line, None

        try:
            current = await self._read_current_a()
            needs_deactivation = abs(current - amps) > 0.5
        except Exception:
            needs_deactivation = True
        if needs_deactivation:
            # Only the charge half needs deactivating (#218): the planned export
            # window is kept so a mid-event replan doesn't interrupt it. Kept only
            # on an exact match, so a misread sensor (#178) is never written back.
            keep_discharge = None
            desc = "deactivate timed slot 1 window"
            if any(planned_discharge) and resident[4:] == planned_discharge:
                keep_discharge = planned_discharge
                desc = "deactivate timed slot 1 charge window, keeping its export window"
            deactivated, deactivation_line = await self._zero_slot(
                1, desc, keep_discharge=keep_discharge
            )
            if not deactivated:
                line = ActionLine(
                    f"[BLOCKED] {current_desc}: slot 1 was not safely deactivated",
                    ActionOutcome.BLOCKED,
                )
                log.warning(line)
                return False, line, deactivation_line
            ok, line = await self._set_current_result(amps, current_desc)
            return ok, line, deactivation_line

        ok, line = await self._set_current_result(amps, current_desc)
        return ok, line, None

    async def _zero_guard_slot(self, slot: int) -> tuple[bool, ActionLine]:
        """Zero a non-driven slot's window block, but only if it is non-zero
        (register endurance: steady state costs zero writes)."""
        desc = f"zero timed slot {slot} window"
        return await self._zero_slot(slot, desc)

    @device_action(Ownership.CHARGING)
    async def _zero_slot(
        self, slot: int, desc: str, *, keep_discharge: list[int] | None = None
    ) -> tuple[bool, ActionLine]:
        """Zero a slot and confirm it, returning whether zero was confirmed.

        ``keep_discharge`` zeroes only the charge half, writing these four
        registers back as the discharge half in the same atomic block."""
        mode = self._coordinator.mode
        if mode.startswith("refuse:"):
            return False, _refused(mode)
        if mode == "simulate":
            return True, ActionLine(
                f"[SIMULATE] would {desc} (if non-zero)", ActionOutcome.SIMULATED
            )
        if mode in ("off", "observe"):
            return True, ActionLine(
                f"[{mode.upper()}] computed: {desc} (if non-zero)", ActionOutcome.SIMULATED
            )
        want = [0] * 4 + (keep_discharge or [0] * 4)
        try:
            current = await self._read_slot_block(slot)
            if current == want:
                zero_confirmed = await self._confirm_zero_target(
                    want, lambda: self._verify_slot_block(slot, want)
                )
                if zero_confirmed is not False:
                    half = " charge half" if keep_discharge else ""
                    return True, ActionLine(
                        f"[SKIP] slot {slot}{half} already zeroed", ActionOutcome.UNCHANGED_VERIFIED
                    )
            await self._write_register(_SLOT_BLOCK_REG[slot], want)
            mismatch = await self._verify_slot_block(slot, want, refresh=True)
        except Exception:  # noqa: BLE001
            log.error("[FAILED] %s", desc)
            return False, ActionLine(f"[FAILED] {desc}", ActionOutcome.FAILED)
        if mismatch:
            return False, ActionLine(f"[WARNING] {desc}, but {mismatch}", ActionOutcome.UNVERIFIED)
        return True, ActionLine(f"[APPLIED] {desc}", ActionOutcome.VERIFIED)

    async def _set_current(self, amps: float, desc: str) -> ActionLine:
        """Live charge-rate write (rate tier / supply guard). Single register,
        no commit block needed."""
        _ok, line = await self._set_current_result(amps, desc)
        return line

    @device_action(Ownership.CHARGING)
    async def _set_current_result(self, amps: float, desc: str) -> tuple[bool, ActionLine]:
        """Set current and return whether its post-write value was confirmed."""
        mode = self._coordinator.mode
        if mode.startswith("refuse:"):
            return False, _refused(mode)
        if mode == "simulate":
            log.info("[SIMULATE] would %s", desc)
            return True, ActionLine(f"[SIMULATE] would {desc}", ActionOutcome.SIMULATED)
        if mode in ("off", "observe"):
            return True, ActionLine(f"[{mode.upper()}] computed: {desc}", ActionOutcome.SIMULATED)
        try:
            wrote, zero_confirmed = await self._apply_current(
                round(amps * _CURRENT_SCALE), amps
            )
            mismatch = (
                None if zero_confirmed else await self._verify_current(amps, refresh=wrote)
            )
        except Exception:  # noqa: BLE001 - isolate per write
            log.error("[FAILED] %s", desc)
            return False, ActionLine(f"[FAILED] {desc}", ActionOutcome.FAILED)
        if mismatch:
            log.warning("[WARNING] %s, but %s", desc, mismatch)
            return False, ActionLine(f"[WARNING] {desc}, but {mismatch}", ActionOutcome.UNVERIFIED)
        return True, ActionLine(f"[APPLIED] {desc}", ActionOutcome.VERIFIED)

    async def reconcile_holds(self, intent: ChargeIntent, now: datetime) -> list[ActionLine]:
        """Converge the whole-inverter enable on the state the clock implies (#140).

        Desired state includes durable owned holds as well as the fresh intent.
        Persist a request before writing Off, and confirmation only after read-back.
        An already-Off switch without a record belongs to the owner: this seam
        neither claims it nor turns it On. Unconfirmed requests are re-read, not
        treated as proof that a write landed.

        Read-first, and deliberately cheap enough for the per-minute cadence it
        is driven at (#143): steady state is one *cached* ``GET`` of the select
        and zero register writes. The read hits HA's state machine, not modbus,
        and the read-back does not call ``homeassistant.update_entity``, so
        nothing here forces an inverter poll. The register is written only at a
        genuine hold edge, to correct an external change, or to retry a failure.

        Holding is exempt from the SoC guard in ``apply``: it commands no
        SoC-derived magnitude. Releasing is not (#424): in Optimise the On waits
        for this plan to apply and read back, or for the verified fallback
        schedule (Q3), so a dead SoC sensor keeps a held switch ``Off``, visibly.
        After five refused releases in a row the schedule check runs at most
        every 10 minutes (#448); holding and ``Off`` retries are never delayed.

        It must never read export state. If the switch is ``On`` during a paid
        export that is because no hold is active, not because export asked —
        ``_require_power_switch_on`` stays a read-only refusal.
        """
        return await self._reconcile_power_switch(intent, now)

    @device_action(Ownership.PROTECTION)
    async def _reconcile_power_switch(
        self, intent: ChargeIntent, now: datetime
    ) -> list[ActionLine]:
        store = self._execution.authority
        identity = HoldDevice(
            driver=self._config.driver,
            power_switch=self._config.entities.get("power_switch", ""),
            hub=self._settings.solis_control_hub, slave=self._settings.solis_modbus_slave,
        )
        records = tuple(h for h in store.state.holds if h.device == identity) if (
            store is not None and store.state is not None
        ) else ()
        retained = any(
            h.cause == "ev" and h.confirmed and not h.pending_release
            or h.cause == "dispatch" and h.trusted_end is not None and now < h.trusted_end
            and h.confirmed and not intent.hold_trusted
            for h in records
        )
        wanted = "Off" if intent.hold_active(now) or retained else "On"
        desc = f"set inverter power switch to {wanted}"
        if wanted == "Off":
            # Holding again ends the refused-release episode; Off is never backed off.
            self._execution.release_backoff.pop(identity, None)
        mode = self._coordinator.mode
        if mode.startswith("refuse:"):
            return [_refused(mode)]
        if mode == "simulate":
            return [ActionLine(f"[SIMULATE] would {desc}", ActionOutcome.SIMULATED)]
        if mode in ("off", "observe"):
            return [ActionLine(f"[{mode.upper()}] computed: {desc}", ActionOutcome.SIMULATED)]
        entity = self._config.entities.get("power_switch", "")
        if not entity:
            return [ActionLine(
                "[SKIP] no power_switch entity configured; discharge left as-is",
                ActionOutcome.UNVERIFIED,
            )]
        try:
            # The pre-read suppresses a redundant write, and on a failure it
            # decides asymmetrically (#143): unreadable evidence may *close* a
            # hold, never open one. Falling through to `Off` keeps a flaky GET
            # on the tick a dispatch opens from dropping the hold; falling
            # through to `On` at the per-minute cadence would instead be up to
            # 60 blind, unverifiable releases an hour through an HA outage, each
            # one freeing a battery ha-spark can no longer see to discharge.
            current: str | None = None
            try:
                current = (await self._rest.get_state(entity)).state.strip().lower()
                if current == wanted.lower():
                    self._execution.release_backoff.pop(identity, None)
                    if wanted == "Off" and records and store is not None:
                        # Only a confirmed owned record makes this Off ours: then a
                        # cause that starts under it (EV during a dispatch, or the
                        # reverse) is recorded and survives the other's release.
                        # An unconfirmed request is never promoted by finding Off
                        # (#446): its write may not have landed and the owner
                        # switched Off since. It stays unconfirmed, so never released.
                        owned = any(h.owned and h.confirmed for h in records)
                        self._save_hold_request(
                            store, identity, intent, now, records, confirmed=owned,
                            create=owned,
                        )
                    elif (
                        wanted == "On" and records and store is not None
                        and store.state is not None
                    ):
                        # Nothing retains these holds and the switch already reads
                        # On: they no longer hold anything, so drop them (no write).
                        store.save_holds(
                            tuple(h for h in store.state.holds if h.device != identity)
                        )
                    return [ActionLine(
                        f"[SKIP] {desc} (already set)", ActionOutcome.UNCHANGED_VERIFIED
                    )]
                if wanted == "On" and current != "off":
                    # Q2: every On needs a readable switch; `unavailable` is not Off.
                    log.warning("Power-switch state is not on/off; not releasing a hold")
                    self._mark_release_refused(store, identity, "switch_unreadable", now)
                    return [ActionLine(
                        f"[WARNING] {desc} refused: state is not on/off; "
                        "a hold is never released blind",
                        ActionOutcome.REFUSED,
                    )]
            except Exception:  # noqa: BLE001 - direction decides
                if wanted == "On":
                    # Not a benign skip: while the reads stay broken the inverter
                    # is left disabled, the house entirely on grid import. This
                    # direction is still the safe one, and it is unbounded on
                    # purpose: Q2 (#426) refuses every blind On, the relinquish
                    # path's included, so the refusal stays visible instead.
                    log.warning("Power-switch unreadable; not releasing a hold")
                    self._mark_release_refused(store, identity, "switch_unreadable", now)
                    return [ActionLine(
                        f"[WARNING] {desc} refused: state unreadable; "
                        "a hold is never released blind",
                        ActionOutcome.REFUSED,
                    )]
                log.warning("Power-switch pre-read failed; writing %s anyway", wanted)
            if wanted == "On" and not any(h.owned and h.confirmed for h in records):
                # An unconfirmed request is not proof ha-spark turned it Off: its
                # write may never have landed and the owner switched Off since.
                return [ActionLine(
                    "[SKIP] owner-Off switch has no confirmed owned hold; left as-is",
                    ActionOutcome.UNVERIFIED,
                )]
            assert store is not None and store.state is not None
            schedule_lines: list[ActionLine] = []
            if wanted == "On":
                backoff = self._execution.release_backoff.get(identity)
                if (
                    backoff is not None and backoff.last_at is not None
                    and backoff.refusals >= _RELEASE_BACKOFF_AFTER
                    and now < backoff.last_at + _RELEASE_BACKOFF_INTERVAL
                ):
                    # No schedule writes or re-reads until the interval passes; the
                    # same refusal line again, so the per-minute reconcile logs it at DEBUG.
                    self._mark_release_refused(store, identity, "schedule_unverified", now)
                    return [ActionLine(backoff.line, ActionOutcome.REFUSED)]
                schedule_lines, refusal = await self._confirm_restore_schedule(
                    intent, store.state
                )
                if refusal is not None:
                    log.warning("[REFUSED] %s: %s; hold kept", desc, refusal)
                    self._mark_release_refused(store, identity, "schedule_unverified", now)
                    backoff = self._execution.release_backoff.setdefault(
                        identity, ReleaseBackoff()
                    )
                    backoff.refusals += 1
                    backoff.last_at = now
                    backoff.line = f"[REFUSED] {desc} refused: {refusal}; hold kept" + (
                        f"; retrying every {_RELEASE_BACKOFF_INTERVAL.seconds // 60} min"
                        if backoff.refusals >= _RELEASE_BACKOFF_AFTER else ""
                    )
                    return [*schedule_lines, ActionLine(backoff.line, ActionOutcome.REFUSED)]
            if wanted == "Off":
                self._save_hold_request(store, identity, intent, now, records, confirmed=False)
            else:
                store.save_holds(tuple(
                    h.model_copy(update={"pending_release": True}) if h.device == identity else h
                    for h in store.state.holds
                ))
            # #446: a request already found on an ambiguous Off is confirmed only
            # by an Off written over a switch that read On, never by a blind write.
            ambiguous = wanted == "Off" and current != "on" and any(
                h.unowned_notified for h in records) and not any(
                h.owned and h.confirmed for h in records)
            mismatch = await self._select_option(entity, wanted)
            if not mismatch and store is not None and store.state is not None:
                if wanted == "Off":
                    self._save_hold_request(
                        store, identity, intent, now, store.state.holds,
                        confirmed=not ambiguous,
                    )
                else:
                    store.save_holds(tuple(h for h in store.state.holds if h.device != identity))
                    self._execution.release_backoff.pop(identity, None)
        except Exception:  # noqa: BLE001 - isolate this action's failure
            log.error("[FAILED] %s", desc)
            return [ActionLine(f"[FAILED] {desc}", ActionOutcome.FAILED)]
        return [*schedule_lines, (
            ActionLine(f"[WARNING] {desc}, but {mismatch}", ActionOutcome.UNVERIFIED)
            if mismatch
            else ActionLine(f"[APPLIED] {desc}", ActionOutcome.VERIFIED)
        )]

    async def _confirm_restore_schedule(
        self, intent: ChargeIntent, state: AuthorityState
    ) -> tuple[list[ActionLine], str | None]:
        """Confirm the schedule a release hands the battery back to (#424).

        Returns the lines it produced and a refusal reason, ``None`` once confirmed.
        Protect never programs the charge schedule, so the resident slot-1 window
        and charge current must read back. Optimise re-applies what it restores and needs current,
        slot 1 and the guarded slots all read back: the validated fallback
        schedule while fallback is active (Q3), else this plan, under ``_apply``'s
        own SoC guard. Nested in the reconcile's action, ``_apply`` still takes
        the charging decision, so Protect could not write here even by mistake.
        """
        if state.committed_mode == "protect":
            return [], await self._resident_schedule_problem()
        if state.fallback.active:
            validated = validate_fallback_schedule(self._settings, execution=self._execution)
            if isinstance(validated, str):
                return [], f"fallback schedule invalid: {validated}"
            result = await self._apply(
                ChargeIntent(
                    target_soc_pct=0.0, soc=intent.soc,
                    window_start=validated.window_start, window_end=validated.window_end,
                ),
                validated.current_a,
            )
        else:
            result = await self._apply(intent, None, releasing=True)
        if result.current_ok and result.window_verified and result.cleanup_ok:
            return result.lines, None
        detail = next(
            (line for line in result.lines if not is_verified(line)), "read-back incomplete"
        )
        return result.lines, f"schedule not confirmed: {detail}"

    async def _resident_schedule_problem(self) -> str | None:
        """Why the resident slot-1 window and charge current don't read back, else ``None``."""
        current = await self._diagnostic_number("timed_charge_current")
        if await self.resident_charge_window() is None or current is None or current < 0:
            return "resident schedule unreadable"
        return None

    @device_action(Ownership.PROTECTION)
    async def release_holds(self) -> list[ActionLine]:
        """Handover step: release ha-spark's own holds on this inverter for → Observe.

        The owner's explicit handover (ADR-0007), so no fresh clearing evidence
        is needed, but the rest of the release order stands: the resident
        schedule must read back, the switch must be readable (Q2), and the
        records clear only after the On reads back. An Off switch whose request
        was never confirmed may be the owner's own Off: its record is dropped
        and the switch left alone. Any failure keeps the records and reports.
        """
        store = self._execution.authority
        identity = HoldDevice(
            driver=self._config.driver,
            power_switch=self._config.entities.get("power_switch", ""),
            hub=self._settings.solis_control_hub, slave=self._settings.solis_modbus_slave,
        )
        records = tuple(h for h in store.state.holds if h.device == identity) if (
            store is not None and store.state is not None
        ) else ()
        if not records:
            return []
        desc = "release ha-spark's hold: set inverter power switch to On"
        mode = self._coordinator.mode
        if mode.startswith("refuse:"):
            return [_refused(mode)]
        if mode == "simulate":
            return [ActionLine(f"[SIMULATE] would {desc}", ActionOutcome.SIMULATED)]
        if mode in ("off", "observe"):
            return [ActionLine(f"[{mode.upper()}] computed: {desc}", ActionOutcome.SIMULATED)]
        assert store is not None and store.state is not None
        entity = identity.power_switch
        try:
            try:
                current = (await self._rest.get_state(entity)).state.strip().lower()
            except Exception:  # noqa: BLE001 - Q2: never release blind
                log.warning("Power-switch unreadable; not releasing a hold")
                self._mark_release_refused(store, identity, "switch_unreadable", datetime.now(UTC))
                return [ActionLine(
                    f"[WARNING] {desc} refused: state unreadable; "
                    "a hold is never released blind",
                    ActionOutcome.REFUSED,
                )]
            if current == "on":
                store.save_holds(tuple(h for h in store.state.holds if h.device != identity))
                return [ActionLine(
                    f"[SKIP] {desc} (already set)", ActionOutcome.UNCHANGED_VERIFIED
                )]
            if current != "off":
                log.warning("Power-switch state is not on/off; not releasing a hold")
                self._mark_release_refused(store, identity, "switch_unreadable", datetime.now(UTC))
                return [ActionLine(
                    f"[WARNING] {desc} refused: state is not on/off; "
                    "a hold is never released blind",
                    ActionOutcome.REFUSED,
                )]
            if not any(h.owned and h.confirmed for h in records):
                store.save_holds(tuple(h for h in store.state.holds if h.device != identity))
                log.warning("Unconfirmed hold dropped; power switch left Off")
                return [ActionLine(
                    "[SKIP] power switch left Off: ha-spark's hold request was never "
                    "confirmed, so the Off may be the owner's; record dropped",
                    ActionOutcome.UNCHANGED_VERIFIED,
                )]
            problem = await self._resident_schedule_problem()
            if problem is not None:
                log.warning("[REFUSED] %s: %s; hold kept", desc, problem)
                self._mark_release_refused(
                    store, identity, "schedule_unverified", datetime.now(UTC)
                )
                return [ActionLine(
                    f"[REFUSED] {desc} refused: {problem}; hold kept", ActionOutcome.REFUSED,
                )]
            store.save_holds(tuple(
                h.model_copy(update={"pending_release": True}) if h.device == identity else h
                for h in store.state.holds
            ))
            mismatch = await self._select_option(entity, "On")
            if not mismatch:
                store.save_holds(tuple(h for h in store.state.holds if h.device != identity))
        except Exception:  # noqa: BLE001 - isolate this action's failure
            log.error("[FAILED] %s", desc)
            return [ActionLine(f"[FAILED] {desc}", ActionOutcome.FAILED)]
        if mismatch:
            return [ActionLine(f"[WARNING] {desc}, but {mismatch}", ActionOutcome.UNVERIFIED)]
        return [ActionLine(f"[APPLIED] {desc}", ActionOutcome.VERIFIED)]

    @device_action(Ownership.CHARGING)
    async def cancel_export(self) -> list[ActionLine]:
        """Handover step: cancel automatic export before leaving Optimise.

        Clears slot 1's discharge half and zeroes slots 2 and 3, each read back,
        then clears the export record and sends the supervised cleanup notice.
        Unlike the safe state, a live verified export is cancelled, not kept. A
        failed clear keeps the record, so the export stays visible as live.
        """
        desc = "cancel automatic export"
        mode = self._coordinator.mode
        if mode.startswith("refuse:"):
            return [_refused(mode)]
        if mode == "simulate":
            return [ActionLine(f"[SIMULATE] would {desc}", ActionOutcome.SIMULATED)]
        if mode in ("off", "observe"):
            return [ActionLine(f"[{mode.upper()}] computed: {desc}", ActionOutcome.SIMULATED)]
        export_store = ExportEventStore(self._settings.db_path)
        previous_record = None
        if export_store.exists:
            async with export_store:
                previous_record = await export_store.load()
        window_line = await self._clear_discharge_window(desc)
        lines = [window_line]
        for slot in (2, 3):
            _ok, line = await self._zero_guard_slot(slot)
            lines.append(line)
        if not all(is_verified(line) for line in lines) or not export_store.exists:
            return lines
        try:
            async with export_store:
                await export_store.clear()
        except Exception:  # noqa: BLE001 - the record stays as evidence of export
            log.error("[FAILED] clear the export record")
            return [*lines, ActionLine("[FAILED] clear the export record", ActionOutcome.FAILED)]
        try:
            await self._notify_export_lifecycle(
                None, None, False, None, window_line, datetime.now(UTC), previous_record, mode,
            )
        except Exception:  # noqa: BLE001 - notification is never a gate
            log.warning("Export cleanup notice failed")
        return lines

    @device_action(Ownership.CHARGING)
    async def write_fallback(self) -> list[ActionLine]:
        """Handover step: write the fallback window and current as the owner's schedule.

        Runs after ``cancel_export`` verified. A remaining export record refuses
        the step instead of preserving the export the way ``apply_fallback`` does.
        The schedule is re-validated now, and every ``_apply`` guard still runs.
        """
        validated = validate_fallback_schedule(self._settings, execution=self._execution)
        if isinstance(validated, str):
            return [ActionLine(
                f"[BLOCKED] Solis fallback invalid: {validated}", ActionOutcome.BLOCKED
            )]
        mode = self._coordinator.mode
        if mode.startswith("refuse:"):
            return [_refused(mode)]
        desc = (
            f"Solis fallback at {validated.current_a} A in "
            f"{fmt_hhmm(validated.window_start)}-{fmt_hhmm(validated.window_end)} "
            "as the owner's schedule"
        )
        if mode == "simulate":
            return [ActionLine(f"[SIMULATE] would write {desc}", ActionOutcome.SIMULATED)]
        if mode != "on":
            return [ActionLine(f"[SKIP] {desc} not written (mode {mode})", ActionOutcome.SIMULATED)]
        if ExportEventStore(self._settings.db_path).exists:
            return [ActionLine(
                f"[REFUSED] {desc}: automatic export is not cancelled", ActionOutcome.REFUSED
            )]
        intent = ChargeIntent(
            target_soc_pct=0.0, soc=SocMeasurement(SocStatus.UNAVAILABLE, datetime.now(UTC)),
            window_start=validated.window_start, window_end=validated.window_end,
        )
        result = await self._apply(intent, validated.current_a)
        if result.current_ok and result.window_verified and result.cleanup_ok:
            return [*result.lines, ActionLine(
                f"[APPLIED] {desc} read-back verified", ActionOutcome.VERIFIED
            )]
        detail = next(
            (line for line in result.lines if not is_verified(line)), "read-back incomplete"
        )
        return [*result.lines, ActionLine(
            f"[FAILED] {desc} unconfirmed: {detail}", ActionOutcome.FAILED
        )]

    @staticmethod
    def _mark_release_refused(
        store: AuthorityStore | None, identity: HoldDevice,
        reason: Literal["switch_unreadable", "schedule_unverified"], now: datetime,
    ) -> None:
        """Record that this device's owned, confirmed holds wait on a refused release (#449).

        Bookkeeping only: a failed save is logged and never turns the refusal
        into anything else. The start time is kept across repeated refusals.
        """
        if store is None or store.state is None:
            return
        try:
            store.save_holds(tuple(
                h.model_copy(update={
                    "release_refused_since": h.release_refused_since or now,
                    "release_refused_reason": reason,
                })
                if h.device == identity and h.owned and h.confirmed else h
                for h in store.state.holds
            ))
        except Exception:  # noqa: BLE001 - bookkeeping never changes the refusal
            log.warning("Recording the refused hold release failed")

    def _clear_release_refused(self) -> None:
        """This device's switch read back On: its release is no longer refused (#449).

        Only the refusal metadata, and the notice flag so the next episode
        notifies again: the records themselves still clear through
        reconciliation, as before. Bookkeeping failures are logged and ignored.
        """
        store = self._execution.authority
        if store is None or store.state is None:
            return
        identity = HoldDevice(
            driver=self._config.driver,
            power_switch=self._config.entities.get("power_switch", ""),
            hub=self._settings.solis_control_hub, slave=self._settings.solis_modbus_slave,
        )
        try:
            store.save_holds(tuple(
                h.model_copy(update={
                    "release_refused_since": None, "release_refused_reason": None,
                    "release_refused_notified": False,
                })
                if h.device == identity else h
                for h in store.state.holds
            ))
        except Exception:  # noqa: BLE001 - bookkeeping never changes the outcome
            log.warning("Clearing the refused hold release failed")

    def _save_hold_request(
        self, store: AuthorityStore, identity: HoldDevice, intent: ChargeIntent,
        now: datetime, records: tuple[HoldRecord, ...], *, confirmed: bool,
        create: bool = True,
    ) -> None:
        assert store.state is not None
        existing = {h.cause: h for h in records if h.device == identity}
        if create and intent.ev_hold_active and "ev" not in existing:
            existing["ev"] = HoldRecord(cause="ev", started_at=now, device=identity)
        ends = [end if end.tzinfo else end.replace(tzinfo=now.tzinfo)
                for start, end in intent.holds
                if (start if start.tzinfo else start.replace(tzinfo=now.tzinfo)) <= now
                < (end if end.tzinfo else end.replace(tzinfo=now.tzinfo))]
        if ends and intent.hold_trusted and (create or "dispatch" in existing):
            previous = existing.get("dispatch")
            existing["dispatch"] = (
                previous.model_copy(update={"trusted_end": max(ends)}) if previous else
                HoldRecord(cause="dispatch", started_at=now, device=identity, trusted_end=max(ends))
            )
        store.save_holds(
            tuple(h for h in store.state.holds if h.device != identity)
            # Holding again ends a refused-release episode short of release; the
            # notice flag stays until a verified On clears the record (#449).
            + tuple(h.model_copy(update={
                "confirmed": confirmed,
                "release_refused_since": None,
                "release_refused_reason": None,
                **({"unowned_notified": False} if confirmed else {}),
            }) for h in existing.values())
        )

    async def write_safe_state(self) -> list[ActionLine]:
        """Leave the inverter self-managing when ha-spark stops steering (#143 §5).

        Inverter ``On``, Slot 1 charging across the configured cheap window, and
        a discharge window that is zeroed unless it is a verified export still
        running. The scheduler decides *when* (past every known hold end with no
        trusted picture, or a clean shutdown) and fires it once; this only writes.
        An unreadable switch is refused, not written ``On`` (Q2): every On needs a
        readable switch, and the refusal stays visible. Retries are not this
        method's: they belong to the read-first reconcile and ``apply``, which
        never write blind, so broken reads cannot cost the inverter a register
        write a minute. Each action is gated and isolated like every other write;
        it never touches the charge or discharge current.
        """
        return [await self._write_safe_power_switch(), await self._write_safe_slot_block()]

    async def write_safe_window(self) -> list[ActionLine]:
        """The safe state's charge window alone, for a shutdown that keeps a hold (#426).

        A charging-class slot write; the power switch is never touched, so it
        cannot create an unowned protection write.
        """
        return [await self._write_safe_slot_block()]

    @device_action(Ownership.PROTECTION)
    async def _write_safe_power_switch(self) -> ActionLine:
        desc = "set inverter power switch to On (relinquishing control)"
        mode = self._coordinator.mode
        if mode.startswith("refuse:"):
            return _refused(mode)
        if mode == "simulate":
            return ActionLine(f"[SIMULATE] would {desc}", ActionOutcome.SIMULATED)
        if mode in ("off", "observe"):
            return ActionLine(f"[{mode.upper()}] computed: {desc}", ActionOutcome.SIMULATED)
        entity = self._config.entities.get("power_switch", "")
        if not entity:
            return ActionLine(
                "[SKIP] no power_switch entity configured; discharge left as-is",
                ActionOutcome.UNVERIFIED,
            )
        try:
            try:
                current = (await self._rest.get_state(entity)).state.strip().lower()
            except Exception:  # noqa: BLE001 - Q2: unreadable is refused, not written
                current = None
            if current == "on":
                self._clear_release_refused()
                return ActionLine(
                    f"[SKIP] {desc} (already set)", ActionOutcome.UNCHANGED_VERIFIED
                )
            if current != "off":
                log.warning("Power-switch state unreadable or not on/off; not writing On")
                self._mark_release_refused(
                    self._execution.authority,
                    HoldDevice(
                        driver=self._config.driver, power_switch=entity,
                        hub=self._settings.solis_control_hub,
                        slave=self._settings.solis_modbus_slave,
                    ),
                    "switch_unreadable", datetime.now(UTC),
                )
                return ActionLine(
                    f"[WARNING] {desc} refused: state unreadable or not on/off",
                    ActionOutcome.REFUSED,
                )
            store = self._execution.authority
            records = [h for h in store.state.holds if h.device.power_switch == entity] if (
                store is not None and store.state is not None
            ) else []
            if records and not any(h.owned and h.confirmed for h in records):
                # #446: an Off held only by unconfirmed requests may be the owner's.
                return ActionLine(
                    "[SKIP] owner-Off switch has no confirmed owned hold; left as-is",
                    ActionOutcome.UNVERIFIED,
                )
            mismatch = await self._select_option(entity, "On")
        except Exception:  # noqa: BLE001 - isolate this action's failure
            log.error("[FAILED] %s", desc)
            return ActionLine(f"[FAILED] {desc}", ActionOutcome.FAILED)
        if mismatch:
            return ActionLine(f"[WARNING] {desc}, but {mismatch}", ActionOutcome.UNVERIFIED)
        self._clear_release_refused()
        return ActionLine(f"[APPLIED] {desc}", ActionOutcome.VERIFIED)

    @device_action(Ownership.CHARGING)
    async def _write_safe_slot_block(self) -> ActionLine:
        # Imported here for the same import-cycle reason as in `apply`.
        from ha_spark.energy.sources import parse_time

        try:
            start = parse_time(self._settings.charge_window_start)
            end = parse_time(self._settings.charge_window_end)
        except ValueError:
            line = ActionLine(
                "[FAILED] set charge window (relinquishing control)", ActionOutcome.FAILED
            )
            log.error(line)
            return line
        charge = [start.hour, start.minute, end.hour, end.minute]
        desc = f"set charge window {fmt_hhmm(start)}-{fmt_hhmm(end)} (relinquishing control)"
        mode = self._coordinator.mode
        if mode.startswith("refuse:"):
            return _refused(mode)
        if mode == "simulate":
            return ActionLine(f"[SIMULATE] would {desc}", ActionOutcome.SIMULATED)
        if mode in ("off", "observe"):
            return ActionLine(f"[{mode.upper()}] computed: {desc}", ActionOutcome.SIMULATED)
        try:
            async with ExportEventStore(self._settings.db_path) as store:
                record = await store.load()
            export_live = record is not None and record[1] > datetime.now(UTC)
            try:
                resident: list[int] | None = await self._read_slot_block(1)
            except Exception:  # noqa: BLE001 - decided below
                log.warning("Slot 1 pre-read failed")
                resident = None
            if resident is None:
                if export_live:
                    # A blind block write cannot carry a window it cannot see:
                    # it would zero a paid export mid-event.
                    line = ActionLine(
                        f"[BLOCKED] {desc}: slot 1 unreadable while a verified export is live",
                        ActionOutcome.BLOCKED,
                    )
                    log.warning(line)
                    return line
                discharge = [0, 0, 0, 0]
            else:
                # Same keep rule as #143 §3: only a window ha-spark verified and
                # recorded, whose end is still ahead. Anything else is zeroed.
                kept = resident[4:]
                discharge = kept if export_live and any(kept) else [0, 0, 0, 0]
            want = [*charge, *discharge]
            if resident == want:
                zero_confirmed = await self._confirm_zero_target(
                    want, lambda: self._verify_slot_block(1, want)
                )
                if zero_confirmed is not False:
                    return ActionLine(
                        f"[SKIP] {desc} (already set)", ActionOutcome.UNCHANGED_VERIFIED
                    )
            await self._write_register(_SLOT_BLOCK_REG[1], want)
            mismatch = await self._verify_slot_block(1, want, refresh=True)
        except Exception:  # noqa: BLE001 - isolate this action's failure
            log.error("[FAILED] %s", desc)
            return ActionLine(f"[FAILED] {desc}", ActionOutcome.FAILED)
        return (
            ActionLine(f"[WARNING] {desc}, but {mismatch}", ActionOutcome.UNVERIFIED)
            if mismatch
            else ActionLine(f"[APPLIED] {desc}", ActionOutcome.VERIFIED)
        )

    async def _select_option(self, entity: str, option: str) -> str | None:
        """Write a select option and confirm it; returns the read-back mismatch."""
        self._coordinator.confirm_write()
        await self._rest.call_service(
            "select", "select_option", {"entity_id": entity, "option": option}
        )
        return await self._read_back_option(entity, option)

    @device_action(Ownership.CHARGING)
    async def _write_discharge_current_result(self) -> tuple[bool, ActionLine]:
        """Set and verify the fixed full-rate command used for paid export."""
        desc = f"set timed discharge current to {_EXPORT_CURRENT_A:g} A for export"
        mode = self._coordinator.mode
        if mode.startswith("refuse:"):
            return False, _refused(mode)
        if mode == "simulate":
            return True, ActionLine(f"[SIMULATE] would {desc}", ActionOutcome.SIMULATED)
        if mode in ("off", "observe"):
            return True, ActionLine(f"[{mode.upper()}] computed: {desc}", ActionOutcome.SIMULATED)
        try:
            wrote = await self._apply_discharge_current(_EXPORT_CURRENT_RAW)
            mismatch = await self._verify_discharge_current(
                _EXPORT_CURRENT_A, refresh=wrote
            )
        except Exception:  # noqa: BLE001 - isolate export action
            log.error("[FAILED] %s", desc)
            return False, ActionLine(f"[FAILED] {desc}", ActionOutcome.FAILED)
        if mismatch:
            log.warning("[WARNING] %s, but %s", desc, mismatch)
            return False, ActionLine(f"[WARNING] {desc}, but {mismatch}", ActionOutcome.UNVERIFIED)
        line = (
            ActionLine(f"[APPLIED] {desc}", ActionOutcome.VERIFIED)
            if wrote
            else ActionLine(f"[SKIP] {desc} (already set)", ActionOutcome.UNCHANGED_VERIFIED)
        )
        return True, line

    async def _untrusted_holds_export(
        self, export: tuple[datetime, datetime], mode: str, now: datetime
    ) -> tuple[str | None, list[int] | None]:
        """Refuse a *new* export window while hold data is untrusted (#143 §3).

        Returns the refusal (``None`` to proceed) and the Slot 1 discharge half
        to keep in place of the refused window.

        A failed dispatch read leaves the holds empty, so ``hold_overlaps``
        would admit a window across a dispatch ha-spark can no longer see, and
        the reconcile would then drive the switch ``Off`` mid-event and kill the
        export half-delivered. Same class of refusal as #132's underfunded
        event, and the next tick retries.

        An already-programmed window is left alone. When it is this very window,
        re-applying it is a write-if-changed no-op. When it differs — a trusted
        plan trimmed the event around a dispatch, and with the holds gone the
        planner now offers the whole event — refusing must not zero it, or the
        paid window is cleared on every tick the read stays down. Only a window
        ha-spark verified and recorded, and whose end is still ahead, is kept:
        anything else resident stays subject to the usual guard. It is captured
        here, before the charge-current step can deactivate Slot 1. Simulate
        reads the same resident state as ``on`` but suppresses its writes.
        """
        refusal = "hold data untrusted; not programming a new export window"
        if mode not in ("on", "simulate"):
            return refusal, None
        try:
            resident = (await self._read_slot_block(1))[4:]
        except Exception:  # noqa: BLE001 - fail closed
            return refusal, None
        start, end = export
        if resident == [start.hour, start.minute, end.hour, end.minute]:
            return None, None
        if any(resident):
            async with ExportEventStore(self._settings.db_path) as store:
                record = await store.load()
            if record is not None and record[1] > now.astimezone(UTC):
                return f"{refusal}; keeping the verified window already in Slot 1", resident
        return refusal, None

    async def _clock_refusal(
        self,
        raw_export: object,
        export: tuple[datetime, datetime],
        now: datetime,
        tz: ZoneInfo,
    ) -> str | None:
        """Refuse to *arm* an export window on a clock ha-spark cannot vouch for (#161).

        Gates arming only. A window already verified and recorded passed this
        check when it was armed, and a clock cannot drift minutes within one
        event, so a stale or unreadable blip mid-event must not clear a paid
        export (the same reasoning as #148). The runbook's abort covers the rest.
        Judged on the durable record alone, not a Slot 1 read: that read shares
        the hub with the clock sensor, so both can fail on the same blip.
        """
        start, end = export
        store = ExportEventStore(self._settings.db_path)
        if store.exists:
            async with store:
                record = await store.load()
            if (
                record is not None
                and record[0] == _export_identity(raw_export, start, end)
                and record[1] > now.astimezone(UTC)
            ):
                return None
        try:
            state = await self._rest.get_state(clock_entity(self._hub))
        except Exception:  # noqa: BLE001 - unreadable is refused below
            state = None
        tolerance = timedelta(minutes=self._settings.inverter_clock_tolerance_minutes)
        return clock_refusal(state, now, tz, tolerance)

    @device_action(Ownership.CLOCK)
    async def sync_clock(self) -> tuple[ClockSyncOutcome, list[ActionLine]]:
        """Set the inverter clock from the household clock and confirm it (#161).

        Run by the operator (``python -m ha_spark solis sync-clock``) and, when
        ``inverter_clock_dst_sync`` is on, by the daemon at a daylight-saving
        change; never to correct drift. Writes the six-register block at 43000
        whatever the error beforehand, then refreshes the clock sensor and reads
        it back. Returns ``synced``, ``failed``, or ``not_written`` (outside
        ``on``: this is the one place the write is gated) with lines reporting
        the error before and after. ``not_written`` is not a success, so the
        runbook step cannot pass by accident in ``simulate``.
        """
        from ha_spark.energy.forecast import load_timezone  # import cycle, see apply

        tz = load_timezone(self._settings.timezone)
        desc = f"sync inverter clock to {self._settings.timezone}"
        entity = clock_entity(self._hub)
        try:
            before = clock_error(await self._rest.get_state(entity), tz)
        except Exception:  # noqa: BLE001 - reported, and synced regardless
            before = None
        zone = self._settings.timezone
        before_text = "unreadable" if before is None else f"{describe_error(before)} {zone}"
        lines = [ActionLine(f"inverter clock before: {before_text}", ActionOutcome.UNVERIFIED)]
        mode = self._coordinator.mode
        if mode.startswith("refuse:"):
            return "not_written", [_refused(mode)]
        if mode != "on":
            lines.append(
                ActionLine(
                    f"[{mode.upper()}] would {desc}; not written (mode is {mode})",
                    ActionOutcome.SIMULATED,
                )
            )
            return "not_written", lines

        after: list[timedelta] = []  # the confirming reading, kept for the report

        def confirmed(state: EntityState) -> bool:
            error = clock_error(state, tz)
            ok = (
                error is not None
                and state.last_updated is not None
                and datetime.now(UTC) - state.last_updated <= STALE_AFTER
                and abs(error) <= _CLOCK_SYNC_READ_BACK
            )
            if ok and error is not None:
                after.append(error)
            return ok

        def describe(state: EntityState) -> str:
            error = clock_error(state, tz)
            return "read back unreadable" if error is None else f"read back {describe_error(error)}"

        try:
            await self._write_register(CLOCK_SYNC_REG, clock_registers(datetime.now(UTC), tz))
            mismatch = await self._verify_read_back(
                lambda: self._rest.get_state(entity),
                confirmed,
                describe,
                refresh_entities=(entity,),
            )
        except Exception:  # noqa: BLE001 - isolate this action's failure
            log.error("[FAILED] %s", desc)
            lines.append(ActionLine(f"[FAILED] {desc}", ActionOutcome.FAILED))
            return "failed", lines
        if mismatch:
            log.warning("[WARNING] %s, but %s", desc, mismatch)
            lines.append(ActionLine(f"[WARNING] {desc}, but {mismatch}", ActionOutcome.UNVERIFIED))
            return "failed", lines
        lines.append(
            ActionLine(
                f"[APPLIED] {desc} (now {describe_error(after[-1])})", ActionOutcome.VERIFIED
            )
        )
        return "synced", lines

    async def _require_power_switch_on(self) -> str | None:
        entity = self._config.entities.get("power_switch", "")
        if not entity:
            return "power_switch entity is not configured"
        try:
            state = await self._rest.get_state(entity)
        except Exception:  # noqa: BLE001 - fail closed
            return "power_switch state unreadable"
        return None if state.state.strip().lower() == "on" else f"power_switch is {state.state!r}"

    async def _persist_export_state(
        self,
        raw_export: object,
        export: tuple[datetime, datetime] | None,
        export_ready: bool,
        window_line: str,
    ) -> None:
        """Record only a fully verified event; clear state for cancellation/failure."""
        try:
            async with ExportEventStore(self._settings.db_path) as store:
                if export is not None and export_ready and is_verified(window_line):
                    start, end = export
                    await store.save(_export_identity(raw_export, start, end), end)
                elif export is None and is_verified(window_line):
                    await store.clear()
        except Exception:  # noqa: BLE001 - persistence cannot undo HA writes
            log.error("Export event state persistence failed")

    async def _notify_export_lifecycle(
        self,
        raw_export: object,
        export: tuple[datetime, datetime] | None,
        export_ready: bool,
        export_error: str | None,
        window_line: str,
        now: datetime,
        previous_record: tuple[str, datetime] | None,
        mode: str,
    ) -> None:
        """Notify only verified export transitions; notification is never a gate."""
        service = self._settings.notify_service
        if not service:
            return
        store = ExportNotificationStore(self._settings.db_path)
        if mode != "on":
            context = _export_notification_context(raw_export, export)
            if context is None or not export_ready or export_error is not None:
                return
            event_id, start, end, planned_kw, dno_limit_kw = context
            await send_once(
                store,
                self._rest,
                service,
                make_notice(
                    "accepted",
                    event_id,
                    start,
                    end,
                    planned_export_kw=planned_kw,
                    dno_export_limit_kw=dno_limit_kw,
                ),
            )
            return
        if raw_export is None:
            if previous_record is None or not is_verified(window_line):
                return
            parsed = parse_event_id(previous_record[0])
            if parsed is None:
                return
            _, start, end = parsed
            await send_once(
                store,
                self._rest,
                service,
                make_notice("cleanup", previous_record[0], start, end),
            )
            return

        context = _export_notification_context(raw_export, export)
        if context is None:
            return
        event_id, start, end, planned_kw, dno_limit_kw = context
        if export_ready and is_verified(window_line):
            await send_once(
                store,
                self._rest,
                service,
                make_notice(
                    "accepted",
                    event_id,
                    start,
                    end,
                    planned_export_kw=planned_kw,
                    dno_export_limit_kw=dno_limit_kw,
                ),
            )
            if now.astimezone(UTC) >= start.astimezone(UTC):
                await send_once(
                    store,
                    self._rest,
                    service,
                    make_notice("started", event_id, start, end),
                )
            return
        if export_error is not None and "inverter clock" in export_error:
            # Retryable, not an abort: a sync before the event lets it arm.
            await send_once(
                store,
                self._rest,
                service,
                make_notice("clock", event_id, start, end, reason=export_error),
            )
            return
        if export_error is None or any(
            retryable in export_error
            for retryable in ("not yet armed", "hold data untrusted")
        ):
            return
        safe_state = (
            "no export window remains programmed"
            if is_verified(window_line)
            else "the Solis export state was not verified; switch to Observe and inspect it"
        )
        await send_once(
            store,
            self._rest,
            service,
            make_notice(
                "aborted",
                event_id,
                start,
                end,
                reason=export_error,
                safe_state=safe_state,
            ),
        )

    async def _has_live_verified_export(self, now: datetime) -> bool:
        """Return whether the last verified Axle export is still in progress.

        A failed Axle read is not a cancellation. Keep the whole apply pass
        away from Slot 1 while the durable record says a verified event has not
        ended; otherwise the ordinary no-export path would clear a paid event
        during a transient provider failure (#148).
        """
        async with ExportEventStore(self._settings.db_path) as store:
            record = await store.load()
        return record is not None and record[1] > now.astimezone(UTC)

    async def _has_matching_live_verified_export(
        self,
        raw_export: object,
        export: tuple[datetime, datetime],
        now: datetime,
    ) -> bool:
        """Return whether the refused event is already verified and resident in Slot 1."""
        start, end = export
        async with ExportEventStore(self._settings.db_path) as store:
            record = await store.load()
        if (
            record is None
            or record[0] != _export_identity(raw_export, start, end)
            or record[1] <= now.astimezone(UTC)
        ):
            return False
        try:
            resident = await self._read_slot_block(1)
        except Exception:  # noqa: BLE001 - fail closed around a resident write
            return False
        return resident[4:] == [start.hour, start.minute, end.hour, end.minute]

    # --- modbus helpers ---

    def _sensor(self, field: str) -> str:
        return f"sensor.{self._hub}_{field}"

    async def _write_register(self, address: int, value: int | list[int]) -> None:
        self._coordinator.confirm_write()
        await self._rest.call_service(
            "modbus",
            "write_register",
            {"hub": self._hub, "slave": self._slave, "address": address, "value": value},
        )

    async def _apply_slot_block(self, slot: int, want: list[int]) -> tuple[bool, bool]:
        """Return whether written and whether a zero was already confirmed."""
        if await self._read_slot_block(slot) == want:
            zero_confirmed = await self._confirm_zero_target(
                want, lambda: self._verify_slot_block(slot, want)
            )
            if zero_confirmed is not False:
                return False, zero_confirmed is True
        await self._write_register(_SLOT_BLOCK_REG[slot], want)
        return True, False

    async def _apply_current(self, want_raw: int, amps: float) -> tuple[bool, bool]:
        """Return whether written and whether a zero was already confirmed."""
        current = await self._read_current_a()
        if abs(current - amps) <= 0.5:
            zero_confirmed = await self._confirm_zero_target(
                amps, lambda: self._verify_current(amps)
            )
            if zero_confirmed is not False:
                return False, zero_confirmed is True
        await self._write_register(_CHARGE_CURRENT_REG, want_raw)
        return True, False

    async def _confirm_zero_target(
        self,
        target: float | list[int],
        verify: Callable[[], Awaitable[str | None]],
    ) -> bool | None:
        """Return None for non-zero targets, else whether the zero was confirmed."""
        if not _is_zero_target(target):
            return None
        return await verify() is None

    async def _apply_discharge_current(self, want_raw: int) -> bool:
        """Write the fixed export current only when its read-back differs."""
        if abs(await self._read_discharge_current_a() - _EXPORT_CURRENT_A) <= 0.5:
            return False
        await self._write_register(_DISCHARGE_CURRENT_REG, want_raw)
        return True

    async def _read_slot_block(self, slot: int) -> list[int]:
        # Parse strictly (not via the tolerant _to_float): an unreadable slot
        # register must raise so the caller degrades to [FAILED]/read-back
        # mismatch, never coerce to a default that could mis-decide a write.
        suffix = _SLOT_SUFFIX[slot]
        out: list[int] = []
        for field in _WINDOW_FIELDS:
            state = await self._rest.get_state(self._sensor(field + suffix))
            out.append(int(float(state.state)))
        return out

    async def _read_current_a(self) -> float:
        state = await self._rest.get_state(self._sensor("timed_charge_current"))
        return float(state.state)

    async def _read_discharge_current_a(self) -> float:
        state = await self._rest.get_state(self._sensor("timed_discharge_current"))
        return float(state.state)

    async def _verify_slot_block(
        self, slot: int, want: list[int], *, refresh: bool = False
    ) -> str | None:
        entities = tuple(
            self._sensor(field + _SLOT_SUFFIX[slot]) for field in _WINDOW_FIELDS
        )
        return await self._verify_read_back(
            lambda: self._read_slot_block(slot),
            lambda got: got == want,
            lambda got: f"read back slot {slot} {got} (wanted {want})",
            zero_target=want,
            refresh_entities=entities if refresh else None,
        )

    async def _verify_current(self, amps: float, *, refresh: bool = False) -> str | None:
        return await self._verify_read_back(
            self._read_current_a,
            lambda got: abs(got - amps) <= 0.5,
            lambda got: f"read back {got:g} A (wanted {amps:g} A)",
            zero_target=amps,
            refresh_entities=(self._sensor("timed_charge_current"),) if refresh else None,
        )

    async def _verify_discharge_current(
        self, amps: float, *, refresh: bool = False
    ) -> str | None:
        return await self._verify_read_back(
            self._read_discharge_current_a,
            lambda got: abs(got - amps) <= 0.5,
            lambda got: f"read back discharge {got:g} A (wanted {amps:g} A)",
            zero_target=amps,
            refresh_entities=(self._sensor("timed_discharge_current"),) if refresh else None,
        )

    async def _verify_read_back(
        self,
        read: Callable[[], Awaitable[T]],
        matches: Callable[[T], bool],
        describe_mismatch: Callable[[T], str],
        *,
        zero_target: float | list[int] | None = None,
        refresh_entities: tuple[str, ...] | None = None,
    ) -> str | None:
        """Refresh once, then perform a small bounded read-back observation."""
        if refresh_entities is not None:
            try:
                await self._refresh_entities(refresh_entities)
            except Exception:  # noqa: BLE001 - verification must degrade safely
                return "read-back refresh failed"
        mismatch: str | None = None
        last_exc: Exception | None = None
        first_match_at: int | None = None
        confirm_zero = zero_target is not None and _is_zero_target(zero_target)
        for attempt in range(_READ_BACK_ATTEMPTS):
            try:
                got = await read()
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                first_match_at = None
            else:
                last_exc = None
                mismatch = None if matches(got) else describe_mismatch(got)
                if mismatch is None:
                    if not confirm_zero:
                        return None
                    if first_match_at is None:
                        first_match_at = attempt
                    elif attempt - first_match_at >= _ZERO_CONFIRM_GAP_READS:
                        return None
                else:
                    first_match_at = None
            if attempt + 1 < _READ_BACK_ATTEMPTS:
                await asyncio.sleep(_READ_BACK_DELAY_SECONDS)
        if last_exc is not None:
            return "read-back failed"
        return mismatch or "read-back failed"

    async def _refresh_entities(self, entity_ids: tuple[str, ...]) -> None:
        await self._rest.call_service(
            "homeassistant", "update_entity", {"entity_id": list(entity_ids)}
        )

    async def _assert_grid_charge_allowed(self) -> str | None:
        """None when grid charging is permitted; else a reason string (refuse)."""
        try:
            state = await self._rest.get_state(self._sensor("work_mode_bitfield"))
            bitfield = int(float(state.state))
        except Exception:  # noqa: BLE001
            return "work mode unreadable"
        if not bitfield & _GRID_CHARGE_BIT:
            return f"grid charging not permitted (work mode bitfield {bitfield}, bit 5 unset)"
        return None

    async def _read_back_option(self, entity: str, wanted: str) -> str | None:
        """Confirm a select took the option, within the same bounded read-back
        window as every other read-back here.

        HA's state machine is asynchronous with respect to the overlay, so the
        first read after a write can still carry the old option. Without the
        retry the reconcile reports a mismatch it would have seen settle, and —
        because it remembers nothing and now runs every minute — writes the
        register again on the next pass, and the one after that. The bound stays
        finite so a permanently stale overlay can never hold the caller."""
        got = ""
        for attempt in range(_READ_BACK_ATTEMPTS):
            if attempt:
                await asyncio.sleep(_READ_BACK_DELAY_SECONDS)
            try:
                got = str((await self._rest.get_state(entity)).state)
            except Exception:  # noqa: BLE001
                return "read-back failed"
            if got.lower() == wanted.lower():
                return None
        return f"read back {got!r} (wanted {wanted!r})"


def _export_window(intent: ChargeIntent, tz: ZoneInfo) -> tuple[datetime, datetime] | None:
    """Read the optional planner export value without coupling to its model type.

    Resolved to ``tz`` — the household clock the inverter runs on. The Slot 1
    window registers hold local wall-clock time, and the charge half of that
    same block is written from ``intent.window_start``, a local ``time``. Both
    halves must share one basis or a BST event is programmed an hour early.
    """
    value = getattr(intent, "export", None)
    if value is None:
        return None
    get = (
        value.get
        if isinstance(value, dict)
        else lambda name, default=None: getattr(value, name, default)
    )
    start = get("window_start", get("start", get("selected_start")))
    end = get("window_end", get("end", get("selected_end")))
    if not isinstance(start, datetime) or not isinstance(end, datetime):
        return None
    if start.tzinfo is None or end.tzinfo is None:
        return None
    return start.astimezone(tz), end.astimezone(tz)


def _validate_export(intent: ChargeIntent, export: tuple[datetime, datetime]) -> str | None:
    """Fail closed on malformed export values and untrusted SoC observations."""
    start, end = export
    value = getattr(intent, "export", None)
    get = (
        value.get
        if isinstance(value, dict)
        else lambda name, default=None: getattr(value, name, default)
    )
    planned_kw = get("planned_export_kw")
    dno_kw = get("dno_export_limit_kw")
    if not isinstance(planned_kw, (int, float)) or not math.isfinite(float(planned_kw)):
        return "planned export power is not finite"
    if float(planned_kw) <= 0:
        return "planned export power is not positive"
    if dno_kw is not None and (
        not isinstance(dno_kw, (int, float))
        or not math.isfinite(float(dno_kw))
        or float(dno_kw) <= 0
    ):
        return "DNO export limit is invalid"
    if end <= start or end <= datetime.now(UTC):
        return "export window is stale or empty"
    soc = intent.soc.soc_now
    if not intent.soc.ok or not math.isfinite(soc) or not 0 <= soc <= 100:
        return intent.soc.reason if not intent.soc.ok else "SoC is outside 0-100%"
    return None


def _next_wall_clock_occurrence(wall: datetime, now: datetime) -> datetime:
    """First moment at or after ``now`` showing ``wall``'s clock face.

    Recombines a date with the time of day rather than adding a ``timedelta``,
    so a DST boundary in between moves the UTC offset and leaves the clock face
    alone — which is what the Slot 1 registers actually hold.

    Comparisons are made on the absolute instant (``astimezone(UTC)``), never
    between two same-zone aware datetimes: Python compares those by clock face
    and ignores ``fold``, which would make the two distinct 01:30s of a
    fall-back night look identical. ``fold`` is then forced to 0 on the
    candidate — ``datetime.time()`` carries it through, so it has to be cleared
    deliberately — making this the *first* 01:30 of such a night, which is
    exactly the one the register fires on.
    """
    face = wall.time().replace(fold=0)
    today = datetime.combine(now.date(), face, tzinfo=now.tzinfo)
    if today.astimezone(UTC) >= now.astimezone(UTC):
        return today
    return datetime.combine(now.date() + timedelta(days=1), face, tzinfo=now.tzinfo)


def _clock_window_open(t: time, start: time, end: time) -> bool:
    """True when clock time ``t`` is inside ``[start, end)``, which may wrap midnight."""
    if start < end:
        return start <= t < end
    if start > end:
        return t >= start or t < end
    return False


def _export_not_yet_armed(export: tuple[datetime, datetime], now: datetime) -> str | None:
    """Refuse a window whose clock face would come round before its own event.

    The Slot 1 discharge registers carry a time of day and no date, while the
    planner's 24 h horizon offers an event as soon as it enters the horizon.
    Programming tomorrow's 18:30 event at noon today would discharge the battery
    at 18:30 *today* — intentional export outside a paid window, which costs a
    peak-rate refill and earns nothing.

    This is a deferral, not a terminal abort: the event is re-offered on every
    tick and arms itself once the next time its window opens is the event's own,
    so no scheduling state is needed. A window already under way stays armed, so a
    day-of pickup still delivers the remainder instead of waiting a day.

    Passing the start's clock face is not enough: until the clock also leaves
    the window, programming it puts the inverter inside it at once. Tuesday's
    18:30-19:30 programmed at Monday 18:31 would export unpaid until Monday
    19:30, so an earlier day's still-open window is refused too.

    An event inside a fall-back night's repeated hour is refused outright rather
    than armed: its clock face comes round twice, the register fires on the
    first, and the event may mean the second. Refusing loses one event an hour
    before the clocks go back; arming could export an hour early, unpaid.
    """
    start, end = export
    if now.astimezone(UTC) >= start.astimezone(UTC):
        return None
    if _clock_window_open(now.time(), start.time(), end.time()):
        return (
            f"the {start:%H:%M}-{end:%H:%M} window is already open on the clock at "
            f"{now:%a %d %b %H:%M}, before the event starts {start:%a %d %b %H:%M}; "
            "not yet armed"
        )
    occurrence = _next_wall_clock_occurrence(start, now)
    if occurrence.astimezone(UTC) == start.astimezone(UTC):
        return None
    return (
        f"the {start:%H:%M} window would next fire {occurrence:%a %d %b %H:%M}, "
        f"before the event starts {start:%a %d %b %H:%M}; not yet armed"
    )


def _export_identity(value: object, start: datetime, end: datetime) -> str:
    """Return the original Axle identity, not a shortened selected window."""
    identity = (
        value.get("event_identity")
        if isinstance(value, dict)
        else getattr(value, "event_identity", None)
    )
    if isinstance(identity, tuple) and len(identity) == 3:
        direction, event_start, event_end = identity
        if (
            isinstance(direction, str)
            and isinstance(event_start, datetime)
            and isinstance(event_end, datetime)
        ):
            return (
                f"{direction}|{event_start.astimezone(UTC).isoformat()}|"
                f"{event_end.astimezone(UTC).isoformat()}"
            )
    # Compatibility for a third-party adapter that has not yet supplied the
    # resolved identity; planner-owned ExportIntent always does.
    return f"export|{start.astimezone(UTC).isoformat()}|{end.astimezone(UTC).isoformat()}"


def _export_notification_context(
    value: object, resolved: tuple[datetime, datetime] | None
) -> tuple[str, datetime, datetime, float | None, float | None] | None:
    """Extract notification-safe identity and planning details from an export value."""
    get = (
        value.get
        if isinstance(value, dict)
        else lambda name, default=None: getattr(value, name, default)
    )
    identity = get("event_identity")
    if isinstance(identity, tuple) and len(identity) == 3:
        direction, start, end = identity
        if (
            isinstance(direction, str)
            and isinstance(start, datetime)
            and isinstance(end, datetime)
            and start.tzinfo is not None
            and end.tzinfo is not None
        ):
            return (
                _export_identity(value, start, end),
                start,
                end,
                _finite_number(get("planned_export_kw")),
                _finite_number(get("dno_export_limit_kw")),
            )
    if resolved is None:
        return None
    start, end = resolved
    return (
        _export_identity(value, start, end),
        start,
        end,
        _finite_number(get("planned_export_kw")),
        _finite_number(get("dno_export_limit_kw")),
    )


def _finite_number(value: object) -> float | None:
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return float(value)
    return None


def _charge_current_description(
    intent: ChargeIntent, settings: Settings, amps: int, *, fallback: bool
) -> str:
    if fallback:
        return (
            f"set timed charge current to {amps} A for configured window "
            f"{fmt_hhmm(intent.window_start)}-{fmt_hhmm(intent.window_end)}"
        )
    return (
        f"set timed charge current to {amps} A over "
        f"{charge_hours(intent, settings):.1f} h of the window"
    )


def _window_elapsed(intent: ChargeIntent, settings: Settings) -> tuple[float, float]:
    """The window's length and the hours of it elapsed when the plan's SoC was
    observed (outside the window when not strictly between 0 and the length)."""
    from ha_spark.energy.forecast import load_timezone  # import cycle, see apply

    full = window_hours(intent.window_start, intent.window_end)
    local = intent.soc.observed_at.astimezone(load_timezone(settings.timezone))
    minute = local.hour * 60 + local.minute + local.second / 60
    start = intent.window_start.hour * 60 + intent.window_start.minute
    return full, (minute - start) % (24 * 60) / 60


def charge_hours(intent: ChargeIntent, settings: Settings) -> float:
    """Hours the charge current is sized over: what is left of the window when
    the plan's SoC was observed inside it, else the full window (#181).

    A mid-window replan spreading the remaining energy over the full window
    undercharges: at 03:30 it programmed 14 A where 41 A was needed.
    """
    full, elapsed = _window_elapsed(intent, settings)
    return full - elapsed if 0 < elapsed < full else full


def _sizing_soc(intent: ChargeIntent, settings: Settings) -> float:
    """The SoC the charge current is sized from (#402).

    Observed before the window, it is the plan's expected SoC at window start:
    sizing from the observed SoC would ignore the evening drain and undercharge.
    Inside the window it is the observed SoC (#181). An untrusted measurement
    always sizes from its 0, never from the projection, and is refused at the
    gate; a plan without a projection keeps the observed SoC.
    """
    full, elapsed = _window_elapsed(intent, settings)
    if (
        intent.soc.ok
        and intent.expected_window_start_soc is not None
        and math.isfinite(intent.expected_window_start_soc)
        and not 0 < elapsed < full
    ):
        return intent.expected_window_start_soc
    return intent.soc_now


def solis_current_a(
    intent: ChargeIntent, settings: Settings, execution: ExecutionContext | None = None,
) -> float:
    """DC charge current (A) for the intent — the legacy planner sizing, inverted.

    Balancing with trusted SoC requests the limit even at the target. Otherwise
    a target at or below the sizing SoC sizes 0 A. Both requests are capped at
    the effective per-inverter limit, min(owner, 62.5 A driver ceiling), and the
    bank's DC charge limit; writes round down to whole amps. Amps convert at
    the active bank's nominal voltage.
    """
    needed_kwh = max(
        0.0,
        (intent.target_soc_pct - _sizing_soc(intent, settings))
        / 100.0
        * settings.battery_capacity_kwh,
    )
    eff = settings.charge_efficiency if settings.charge_efficiency > 0 else 1.0
    purchase = needed_kwh / eff
    kwh_per_amp = charge_hours(intent, settings) * charge_voltage_v(settings, execution) / 1000.0
    if kwh_per_amp <= 0:
        return 0.0
    limits = active_limits(settings, execution)
    limit_a = 0.0 if isinstance(limits, str) else _charge_limit_a(*limits)
    if intent.balancing_current and intent.soc.ok:
        return limit_a
    return min(limit_a, purchase / kwh_per_amp)
