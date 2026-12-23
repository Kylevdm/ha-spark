"""The add-on's half of the add-on/integration wire contract (#324).

`api_version` is an integer, separate from the release version. A receiver may
ignore an unknown field only if ignoring it keeps every meaning and safety
obligation it already has. A field the receiver must act on, a change of ownership
or source of truth, or a change to what an absent field means always bumps
`api_version`. An optional field is not compatible by that fact alone.

The integration's matching constant is `custom_components/ha_spark/wire.py`.
Both suites compare their constant with `tests/fixtures/contract/contract.json`,
so neither half can move a contract version alone.
"""

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING, Final
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from ha_spark import __version__
from ha_spark.api.cell_safety_view import cell_safety_sentence
from ha_spark.api.plan_status import PlanStatus, resolve
from ha_spark.api.snapshot_v4 import EVIDENCE_SOURCES, Evidence, SnapshotV4
from ha_spark.api.topology_intake import MajorLoadReading, SupplyGuardBlock
from ha_spark.authority import AuthorityState, HoldRecord
from ha_spark.config import Settings
from ha_spark.energy.forecast import load_timezone
from ha_spark.energy.horizon import compute_horizon_geometry
from ha_spark.energy.models import ChargePlan
from ha_spark.energy.plan_view import _SOC_MASKED
from ha_spark.energy.soc_integrity import SocStatus
from ha_spark.energy.solar_source import ParsedSolarForecast
from ha_spark.energy.topology import MajorLoadObservation
from ha_spark.energy.topology_record import LoadedTopology
from ha_spark.energy.v2l import V2LSession, delivered_fraction, savings

if TYPE_CHECKING:
    from ha_spark.energy.plan_run import PlanRun

API_VERSION: Final = 10
SUPPORTED_API_VERSIONS: Final = frozenset({1, 2, 3, 4, 5, 6, 7, 8, 9, 10})


class SiteSnapshot(BaseModel):
    """Strict identity and a raw, independently validated native forecast field."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    api_version: int = Field(strict=True, ge=1)
    # Version characters only: health and the CLI print it, so no control or escape sequences.
    release_version: str = Field(
        strict=True, min_length=1, max_length=64, pattern=r"^[0-9A-Za-z][0-9A-Za-z.+_-]*$",
    )
    site_id: str = Field(strict=True)
    sent_at: AwareDatetime
    solar_forecast: object = None
    # v6 owner opt-in (#769), read only through `dispatch_handover`; any other value refuses.
    dispatch_handover: object = None
    # v8 manual-control clock (#883), read only through `manual_clock`.
    household_time_zone: object = None
    manual_until_time: object = None

    @field_validator("site_id")
    @classmethod
    def canonical_site_id(cls, value: str) -> str:
        return str(UUID(value))

    @field_validator("sent_at", mode="before")
    @classmethod
    def string_timestamp(cls, value: object) -> object:
        # Pydantic parses the string (RFC 3339, strict offsets); refuse its unix-number form.
        if not isinstance(value, str):
            raise ValueError("timestamp must be a string")
        return value

    @field_validator("sent_at")
    @classmethod
    def utc_timestamp(cls, value: datetime) -> datetime:
        try:
            return value.astimezone(UTC)
        except OverflowError:
            # Pydantic wraps only ValueError: year 1 at +14:00 would otherwise escape as a 500.
            raise ValueError("timestamp out of range") from None


@dataclass(frozen=True)
class IntegrationLink:
    """Last accepted snapshot and outcome, held only in daemon memory."""

    snapshot: SiteSnapshot | None
    received_at: datetime | None
    skew: bool
    solar_forecast: ParsedSolarForecast = ParsedSolarForecast("entities")
    topology: LoadedTopology = LoadedTopology()
    major_loads: tuple[MajorLoadReading, ...] = ()
    supply_guard: SupplyGuardBlock | None = None
    major_loads_reason: str | None = None
    supply_guard_reason: str | None = None
    v4: SnapshotV4 | None = None
    authority_identity: str | None = None
    authority_epoch: int | None = None


def dispatch_handover(link: IntegrationLink | None) -> bool:
    """The integration's owner opt-in, from a v6 snapshot only; anything else refuses."""
    snapshot = link.snapshot if link is not None else None
    return (snapshot is not None and snapshot.api_version >= 6
            and snapshot.dispatch_handover is True)


def snapshot_evidence(link: IntegrationLink | None, now: datetime) -> Evidence | None:
    """Read evidence options only from a current integration-owned v7 snapshot."""
    if (link is None or link.skew or link.snapshot is None or link.snapshot.api_version < 7
            or link.received_at is None or not 0 <= (now - link.received_at).total_seconds() <= 90
            or abs((now - link.snapshot.sent_at).total_seconds()) > 300
            or link.v4 is None or link.v4.owner != "integration" or link.v4.evidence_reason):
        return None
    return link.v4.evidence


def manual_clock(link: IntegrationLink | None, now: datetime) -> tuple[ZoneInfo, time] | None:
    """The zone and time a current integration-owned v8 snapshot resolves `until_tomorrow` with.

    None when either is missing or invalid: the add-on then can't preview, and never guesses.
    """
    if (link is None or link.skew or link.snapshot is None or link.snapshot.api_version < 8
            or link.received_at is None or not 0 <= (now - link.received_at).total_seconds() <= 90
            or link.v4 is None or link.v4.owner != "integration"):
        return None
    zone, at = link.snapshot.household_time_zone, link.snapshot.manual_until_time
    if (not isinstance(zone, str) or not 1 <= len(zone) <= 64 or not isinstance(at, str)
            or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", at)):
        return None
    try:
        return ZoneInfo(zone), time.fromisoformat(at)
    except (KeyError, ValueError, OSError):  # unknown, malformed, or a directory such as "Europe"
        return None


def snapshot_acceptable(
    previous: IntegrationLink, snapshot: SiteSnapshot, now: datetime,
    *, paired_site: str | None = None, v4: SnapshotV4 | None = None,
) -> bool:
    """Check pairing, clock, ordering and authority monotonicity without mutation."""
    if abs((snapshot.sent_at - now).total_seconds()) > 300:
        return False
    if paired_site is not None and snapshot.site_id != paired_site:
        return False
    if previous.snapshot is not None and (
        snapshot.site_id != previous.snapshot.site_id
        or snapshot.sent_at < previous.snapshot.sent_at
    ):
        return False
    authority = v4.authority if v4 else None
    return not (
        authority is not None and authority.store_identity == previous.authority_identity
        and previous.authority_epoch is not None and authority.epoch < previous.authority_epoch
    )


def major_load_observations(link: IntegrationLink) -> tuple[MajorLoadObservation, ...]:
    """The accepted snapshot's major-load readings as planner observations (#542)."""
    return tuple(
        MajorLoadObservation(r.id, r.draw_kw, r.reported_at) for r in link.major_loads
    )


def _pack_telemetry_view(link: IntegrationLink, now: datetime) -> dict[str, object] | None:
    """Allowlisted pack display evidence (#968 D10); never a planning input.

    The age is computed at request time from the SoC report, not the wire's
    send-time age. An untrusted pack carries no reading (the wire model
    guarantees it), so no figure is copied for one.
    """
    v4 = link.v4
    if v4 is None or v4.owner != "integration" or v4.pack_telemetry_reason is not None:
        return None
    if v4.pack_telemetry is None:
        return None
    banks: dict[str, object] = {}
    for bank_id, bank in v4.pack_telemetry.items():
        packs: dict[str, object] = {}
        for pack_id, pack in bank.packs.items():
            age = (
                max(0, int((now - pack.read_at).total_seconds()))
                if pack.read_at is not None else None
            )
            packs[pack_id] = {
                "trust": pack.trust, "reason": pack.reason, "age_s": age,
                "soc_pct": pack.soc_pct, "voltage_v": pack.voltage_v,
                "current_a": pack.current_a, "max_cell_v": pack.max_cell_v,
                "min_cell_v": pack.min_cell_v, "capacity_ah": pack.capacity_ah,
            }
        banks[bank_id] = {"source": bank.source, "trust": bank.trust,
                          "reason": bank.reason, "packs": packs}
    return banks


def _cell_safety_view(
    link: IntegrationLink, timezone: str,
) -> dict[str, object] | None:
    """Allowlisted cell safety wording (#996 D8); display only, never planner input."""
    v4 = link.v4
    if v4 is None or v4.owner != "integration" or v4.cell_safety_reason is not None:
        return None
    if v4.cell_safety is None:
        return None
    authority = v4.authority
    mode = authority.mode if authority is not None else None
    manual = authority is not None and authority.manual_session is not None
    return {
        bank_id: {
            "state": bank.state,
            "sentence": cell_safety_sentence(bank, timezone, mode, manual),
            "warn": bank.state != "watching" and bank.reason != "no_cell_voltages",
        }
        for bank_id, bank in v4.cell_safety.items()
    }


def link_view(
    link: IntegrationLink, now: datetime, *, timezone: str = "UTC",
) -> dict[str, object]:
    """Allowlisted read-only diagnostics; liveness grants no authority."""
    snapshot = link.snapshot
    age = (now - link.received_at).total_seconds() if link.received_at is not None else None
    state = "never_connected"
    if link.skew:
        state = "version_skew"
    elif snapshot is not None:
        state = "connected" if age is not None and age <= 90 else "unreachable"
    forecast = link.solar_forecast.forecast
    solar_age = (
        (now - forecast.fetched_at).total_seconds()
        if forecast is not None and forecast.fetched_at is not None else None
    )
    solar: dict[str, object] = {"solar_source": link.solar_forecast.kind}
    if link.solar_forecast.kind == "native":
        solar.update(
            solar_status=forecast.status if forecast is not None else "no_data",
            solar_fetch_age_s=max(0, int(solar_age)) if solar_age is not None else None,
        )
    return {
        **solar,
        "devices": [
            {"id": device.id, "transport": device.transport,
             "validation": device.validation, "reason": device.reason}
            for device in link.v4.devices
        ] if link.v4 is not None and link.v4.devices_reason is None else None,
        "authority_owner": link.v4.owner if link.v4 is not None else "addon",
        "evidence": {
            key: {"validity": source.validity, "age_s": source.age_s,
                  "max_age_s": source.max_age_s, "via_sibling": source.via_sibling}
            for key in EVIDENCE_SOURCES
            if (source := getattr(link.v4.evidence, key)) is not None
            and source.source == "entity"
        } if (link.v4 is not None and link.v4.owner == "integration"
              and link.v4.evidence is not None and link.v4.evidence_reason is None) else None,
        "flexibility_events": link.v4.flexibility_events.model_dump(mode="json") if (
            link.v4 is not None and link.v4.owner == "integration"
            and link.v4.flexibility_events is not None
            and link.v4.flexibility_events_reason is None
        ) else None,
        "pack_telemetry": _pack_telemetry_view(link, now),
        # An old stop, or an old "watching", is never shown as current.
        "cell_safety": _cell_safety_view(link, timezone) if state == "connected" else None,
        "topology_source": link.topology.kind,
        "topology_revision": link.topology.revision,
        "topology_reason": link.topology.reason,
        "major_loads_reason": link.major_loads_reason,
        "supply_guard_reason": link.supply_guard_reason,
        "state": state,
        "site_id": snapshot.site_id if snapshot is not None else None,
        "integration_release_version": snapshot.release_version if snapshot is not None else None,
        "api_version": snapshot.api_version if snapshot is not None else None,
        "sent_at": snapshot.sent_at.isoformat() if snapshot is not None else None,
        "snapshot_age_s": max(0, int(age)) if snapshot is not None and age is not None else None,
    }


def version_refusal() -> dict[str, object]:
    """The frozen version envelope; never includes a version-specific body."""
    return {
        "api_version": API_VERSION,
        "release_version": __version__,
        "supported_api_versions": sorted(SUPPORTED_API_VERSIONS),
    }


@dataclass(frozen=True)
class AuthorityInputs:
    """The authority store as the daemon holds it, for allowlisted projections only."""

    state: AuthorityState | None
    known: bool
    save_failed: bool


def plan_summary(
    *, api_version: int, session_id: str, built_at: datetime, loop_tick: datetime | None,
    plan: ChargePlan | None = None, plan_at: datetime | None = None,
    soc_observation_ok: bool = False, session: V2LSession | None = None,
    settings: Settings | None = None, authority: AuthorityInputs | None = None,
    guard_limited: bool = False, topology: LoadedTopology | None = None,
    export_acks: Iterable[str] = (), plan_run: "PlanRun | None" = None,
) -> dict[str, object]:
    """Project the envelope, display numbers and versioned dispatch evidence."""
    result: dict[str, object] = {
        "api_version": api_version,
        "release_version": __version__,
        "session_id": session_id,
        "loop_tick": loop_tick.isoformat() if loop_tick is not None else None,
        "built_at": built_at.isoformat(),
        "commands_pending": False,
        "plan": plan_block(
            plan, plan_at, soc_observation_ok, built_at,
            settings.timezone if settings is not None else "UTC",
            authority.state.holds if authority is not None and authority.state is not None else (),
            guard_limited=guard_limited, api_version=api_version,
        ),
        "v2l": v2l_block(session, settings),
        "authority": authority_block(authority or AuthorityInputs(None, False, False)),
    }
    if api_version >= 2:
        start = None
        if settings is not None:
            geometry = compute_horizon_geometry(
                built_at, time.fromisoformat(settings.charge_window_start),
                time.fromisoformat(settings.charge_window_end),
                load_timezone(settings.timezone),
            )
            start = (geometry.window_start if geometry.window_start > built_at
                     else geometry.horizon_end).isoformat()
        result["charge_window_start"] = start
    if api_version >= 3 and settings is not None:
        # Omitted rather than guessed: the integration then keeps HA's configured zone.
        result["household_timezone"] = settings.timezone
    if api_version >= 4:
        inputs = authority or AuthorityInputs(None, False, False)
        state = inputs.state if inputs.known else None
        result["addon_authority"] = {
            "active": "active",
            "mode": state.committed_mode if state else "authority_unknown",
            "holds_present": bool(state.holds) if state else False,
            "store_state": ("save_failed" if inputs.save_failed else "ok" if state else "unknown"),
        }
        if settings is not None:
            from ha_spark.authority import retirement_status

            retired = retirement_status(settings)
            if retired is not None and not inputs.save_failed:
                result["addon_authority"] = {
                    "active": retired, "mode": "observe", "holds_present": False,
                    "store_state": "ok",
                }
        result["legacy_overlay"] = {
            inverter.id: bool(settings and settings.solis_control_hub
                              and inverter.driver_kind == "solis")
            for inverter in (topology.topology.inverters
                             if topology is not None and topology.topology is not None else ())
        }
        result["export_acks"] = list(export_acks)
    if api_version >= 7:
        result["addon_dispatches"] = _addon_dispatches(settings, plan_run)
    return result


def _addon_dispatches(settings: Settings | None, run: "PlanRun | None") -> dict[str, object] | None:
    if settings is None or settings.tariff_provider != "octopus_intelligent" or run is None:
        return None
    inputs = run.inputs
    report = inputs.evidence_freshness.get("octopus_dispatch")
    fetched_at = _instant(report.own_reported_at) if report is not None else None
    if not inputs.dispatches_trusted or fetched_at is None or inputs.now is None:
        return None
    geometry = inputs.geometry or compute_horizon_geometry(
        inputs.now, run.cfg.window_start, run.cfg.window_end,
        run.tz if isinstance(run.tz, ZoneInfo) else load_timezone(settings.timezone),
    )
    windows = [w for w in inputs.unrated_dispatches
               if w.start < geometry.horizon_end and w.end > geometry.horizon_start]
    # Validate the source window before clipping can hide an implausible one.
    if any(not timedelta(0) < w.end - w.start <= timedelta(hours=12) for w in windows):
        return None
    clipped = sorted(
        (max(w.start, geometry.horizon_start), min(w.end, geometry.horizon_end))
        for w in windows
    )[:16]
    return {"fetched_at": fetched_at, "windows": [
        {"start": start.isoformat(), "end": end.isoformat()} for start, end in clipped
    ]}


_RAW_STATE_STATUSES: Final = {
    SocStatus.UNAVAILABLE: "SoC sensor unavailable",
    SocStatus.MALFORMED: "SoC state is not a number",
    SocStatus.NOT_FINITE: "SoC state is not finite",
}


def _instant(value: datetime | None) -> str | None:
    """ISO 8601 for an aware instant the integration can normalise to UTC, else None."""
    if value is None or value.utcoffset() is None:
        return None
    try:
        value.astimezone(UTC)
    except OverflowError:
        return None
    return value.isoformat()


def authority_block(authority: AuthorityInputs) -> dict[str, object]:
    """Aggregate store facts only; never relay per-device records or driver text."""
    state = authority.state if authority.known else None
    transition = state.transition if state else None
    dispatch_ends = [hold.trusted_end for hold in state.holds
                     if hold.cause == "dispatch" and hold.trusted_end is not None] if state else []
    return {
        "mode": state.committed_mode if state else "authority_unknown",
        "transition_target": transition.target if transition else None,
        "last_changed_at": _instant(state.last_changed_at) if state else None,
        "save_failed": authority.save_failed,
        "fallback": {
            "active": state.fallback.active if state else False,
            "causes": sorted({cause for cause in state.fallback.causes
                              if cause in {"soc_integrity"}}) if state else [],
        },
        "holds": {
            "ev": {"active": any(h.cause == "ev" for h in state.holds) if state else False},
            "dispatch": {
                "active": any(h.cause == "dispatch" for h in state.holds) if state else False,
                "trusted_end": _instant(max(dispatch_ends)) if dispatch_ends else None,
            },
        },
    }


def _finite(value: object, ndigits: int) -> float | None:
    """A rounded finite number, else None: one bad value never fails the heartbeat."""
    if not isinstance(value, (int, float)) or type(value) not in (int, float):
        return None
    try:
        rounded = round(float(value), ndigits)
    except OverflowError:
        return None
    return rounded if math.isfinite(rounded) else None


def plan_block(
    plan: ChargePlan | None, computed_at: datetime | None, soc_observation_ok: bool,
    now: datetime, timezone: str, holds: tuple[HoldRecord, ...],
    *, guard_limited: bool = False, api_version: int = API_VERSION, include_later: bool = False,
) -> dict[str, object] | None:
    """Allowlisted numbers and status; never device identifiers or driver text.

    ``include_later`` adds ``later_change`` for the ingress status only; the
    integration's plan summary never carries it.
    """
    if plan is None or computed_at is None:
        return None
    # An unloadable zone degrades to UTC, as everywhere else, never a failed heartbeat;
    # unrepresentable plan times leave the action unknown rather than fail it.
    status: PlanStatus | None
    try:
        status = resolve(plan, holds, now, load_timezone(timezone), guard_limited=guard_limited)
    except (ArithmeticError, TypeError, ValueError):
        status = None
    if plan.soc.status in _RAW_STATE_STATUSES:
        # These reasons quote the SoC entity's raw state, which is household text.
        soc_reason = _RAW_STATE_STATUSES[plan.soc.status]
    else:
        try:
            soc_reason = "".join(c for c in plan.soc.reason if c.isprintable())[:200]
        except (ArithmeticError, TypeError, ValueError):
            soc_reason = ""
    soc_status = plan.soc.status
    if api_version < 9 and soc_status == SocStatus.DISAGREEMENT:
        soc_status = SocStatus.IMPLAUSIBLE
    soc_trusted = plan.soc.ok and soc_observation_ok
    export_pct = _finite(plan.export_soc_needed_pct, 0) if soc_trusted else None
    export_at = _instant(plan.export_soc_needed_at) if export_pct is not None else None
    block: dict[str, object] = {
        "computed_at": computed_at.isoformat(),
        "soc_trusted": soc_trusted,
        "charge_needed_kwh": _finite(plan.required_kwh, 2) if soc_trusted else None,
        "target_soc_pct": _finite(plan.target_soc, 0) if soc_trusted else None,
        "forecast_load_kwh": _finite(plan.load_kwh, 2),
        "solar_forecast_kwh": _finite(plan.effective_solar_kwh, 2),
        "deficit_kwh": _finite(plan.deficit_kwh, 2) if soc_trusted else None,
        "planned_cost_gbp": _finite(plan.planned_cost, 2) if soc_trusted else None,
        "baseline_cost_gbp": _finite(plan.baseline_cost, 2) if soc_trusted else None,
        "status": {
            "action": status.action if status else None,
            "reason": (status.reason if soc_trusted else _SOC_MASKED) if status else None,
            "model": plan.model if plan.model in {"daily", "slots"} else "daily",
            "strategy": plan.strategy if plan.strategy in {"deficit", "fill"} else "deficit",
            "soc_status": soc_status.value,
            # The reason can embed the SoC entity's raw state: printable, bounded, never empty.
            "soc_reason": soc_reason or soc_status.value,
            "export_soc_needed_pct": export_pct if export_at is not None else None,
            "export_soc_needed_at": export_at,
        },
        "next_change": {
            "at": status.next_at.isoformat(), "action": status.next_action,
            "reason": status.next_reason if soc_trusted else _SOC_MASKED,
        } if status is not None and status.next_at is not None else None,
    }
    if include_later:
        block["later_change"] = {
            "at": status.later_at.isoformat(), "action": status.later_action,
            "reason": status.later_reason if soc_trusted else _SOC_MASKED,
        } if status is not None and status.later_at is not None else None
    return block


def v2l_block(session: V2LSession | None, settings: Settings | None) -> dict[str, object] | None:
    """Session values use the existing savings and reset semantics.

    The session file is the add-on's own but unvalidated: any non-number or
    non-finite value, input or result, makes the block null rather than invented.
    """
    if (settings is None or not settings.v2l_power_entity or session is None
            or session.last_sample_ts is None):
        return None
    kwh, peak = _finite(session.kwh_delivered, 6), _finite(session.peak_power_w, 6)
    if kwh is None or peak is None:
        return None
    avoided, refill, net = savings(
        kwh, settings.v2l_peak_rate_gbp, settings.v2l_offpeak_rate_gbp,
        settings.v2l_round_trip_efficiency, delivered_fraction(settings),
    )
    block: dict[str, object] = {
        "energy_kwh": _finite(kwh, 2), "net_saving_gbp": _finite(net, 2),
        "avoided_gbp": _finite(avoided, 2), "refill_cost_gbp": _finite(refill, 2),
        "peak_power_w": _finite(peak, 0),
    }
    return None if None in block.values() else block
