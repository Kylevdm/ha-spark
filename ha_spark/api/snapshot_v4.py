"""Validated v4 snapshot facts, deliberately disconnected from actuation and planning.

Only integration-owned authority, holds and export are read. Evidence and writer
claims degrade independently; no rejected value is included in a reason code.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BeforeValidator,
    Field,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from ha_spark.energy.topology import EntityId, FrozenModel, Percent, SafeId, Topology

Mode = Literal["observe", "protect", "optimise"]
Owner = Literal["addon", "pending_integration", "integration", "pending_addon"]
Code = Annotated[str, Field(strict=True, pattern=r"^[a-z_]{1,64}$")]
SocReason = Literal[
    "ok", "implausible", "read_failed", "unavailable", "malformed", "not_finite",
    "out_of_range", "report_time_unusable", "report_time_future", "stale",
    "unchanged_too_long", "disagreement",
]


def _timestamp_string(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid_timestamp")
    return value


def _utc_instant(value: datetime) -> datetime:
    try:
        return value.astimezone(UTC)
    except (OverflowError, ValueError):
        raise ValueError("invalid_timestamp") from None


Instant = Annotated[
    AwareDatetime, BeforeValidator(_timestamp_string), AfterValidator(_utc_instant),
]


class Transition(FrozenModel):
    """Ordered progress, not permission to execute a step."""

    target: Mode
    steps: Annotated[tuple[Code, ...], Field(max_length=32)]
    failing_actions: Annotated[tuple[Code, ...], Field(max_length=32)]


class ManualSession(FrozenModel):
    """UTC deadline, or explicitly until resumed."""

    deadline: Instant | None
    return_to: Mode
    keep_protection: bool = Field(strict=True)
    # The integration sends its #766 opt-in in every manual session (#768).
    override_soc_trust: bool = Field(default=False, strict=True)


class Fallback(FrozenModel):
    """Each cause recovers independently in the future authority implementation."""

    active: bool = Field(strict=True)
    causes: Annotated[
        tuple[Literal["soc_integrity", "addon_liveness"], ...], Field(max_length=2)
    ]


class Authority(FrozenModel):
    """Remote authority is information only, never an add-on write grant."""

    mode: Mode
    epoch: int = Field(strict=True, ge=1)
    store_identity: SafeId
    transition: Transition | None
    manual_session: ManualSession | None
    fallback: Fallback
    store_state: Literal["ok", "unknown", "save_failed"]


class Hold(FrozenModel):
    """Wire projection of a protection hold, not its durable ownership record."""

    cause: Literal["ev", "dispatch"]
    device_id: SafeId
    confirmed: bool = Field(strict=True)
    trusted_end: Instant | None


class Soc(FrozenModel):
    """Native observation; absent or invalid observations remain untrusted."""

    value: Percent | None
    read_at: Instant | None
    trust: Literal["trusted", "untrusted", "recovering"]
    reason: SocReason

    @model_validator(mode="after")
    def trusted_observation(self) -> Self:
        if self.trust == "trusted" and (self.value is None or self.read_at is None):
            raise ValueError("invalid_soc")
        if self.trust == "trusted" and self.reason == "disagreement":
            # A disagreement is never a trusted observation.
            raise ValueError("invalid_soc")
        return self


class BankSoc(FrozenModel):
    """The snapshot bank id and its optional native SoC."""

    id: SafeId
    soc: Soc | None = None


Voltage = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]


class PackTelemetry(FrozenModel):
    """Display and balancing full-charge evidence, never a write input."""

    trust: Literal["trusted", "untrusted"]
    reason: Literal[
        "ok", "no_reading", "bad_value", "link_down", "bus_problem", "report_time_future", "stale",
    ]
    read_at: Instant | None
    age_s: float | None = Field(strict=True, ge=0, allow_inf_nan=False)
    soc_pct: Percent | None
    voltage_v: Voltage | None
    current_a: float | None = Field(strict=True, ge=-100_000, le=100_000, allow_inf_nan=False)
    max_cell_v: Voltage | None
    min_cell_v: Voltage | None
    capacity_ah: float = Field(strict=True, gt=0, le=2000, allow_inf_nan=False)

    @model_validator(mode="after")
    def trusted_readings(self) -> Self:
        readings = (self.soc_pct, self.voltage_v, self.current_a, self.max_cell_v, self.min_cell_v)
        if self.trust == "trusted" and (
            self.reason != "ok" or None in (self.soc_pct, self.voltage_v, self.current_a,
                                            self.read_at)
        ):
            raise ValueError("invalid_pack_telemetry")
        if self.trust == "untrusted" and (self.reason == "ok" or readings != (None,) * 5):
            # An untrusted pack carries no reading (the integration sends it as null).
            raise ValueError("invalid_pack_telemetry")
        return self


class BankPackTelemetry(FrozenModel):
    """The source in use and the mapped battery packs for one bank."""

    source: Literal["packs", "inverter"] | None
    trust: Literal["trusted", "untrusted", "recovering"]
    reason: SocReason
    packs: dict[SafeId, PackTelemetry] = Field(max_length=16)


class BankCellSafety(FrozenModel):
    """One bank's cell safety verdict (#996 D8); fixed codes only, never a raw state.

    A stop state carries its since and reason, the pack and its reading cell when the
    reason has one, and an end that may still be unknown (null). An unavailable bank
    carries only its reason; a watching bank nothing at all.
    """

    state: Literal["stopped", "not_cut", "stopping", "unavailable", "watching"]
    reason: Literal[
        "cell_high", "pack_lost", "no_reading", "record_lost", "mapping_invalid",
        "no_cell_voltages", "gate_closed",
    ] | None = None
    since: Instant | None = None
    end: Instant | None = None
    pack_id: SafeId | None = None
    cell_v: Annotated[float, Field(strict=True, gt=0, lt=5, allow_inf_nan=False)] | None = None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        rest = (self.since, self.end, self.pack_id, self.cell_v)
        if self.state == "watching":
            ok = self.reason is None and all(value is None for value in rest)
        elif self.state == "unavailable":
            ok = (self.reason in ("mapping_invalid", "no_cell_voltages", "gate_closed")
                  and all(value is None for value in rest))
        else:  # a stop: since and a stop reason, a pack unless the record was lost
            ok = (self.since is not None
                  and self.reason in ("cell_high", "pack_lost", "no_reading", "record_lost")
                  and (self.pack_id is None) == (self.reason == "record_lost")
                  and (self.cell_v is None) == (self.reason in ("no_reading", "record_lost")))
        if not ok:
            raise ValueError("invalid_cell_safety")
        return self


class Device(FrozenModel):
    """Transport validation and capabilities, not an ownership handshake."""

    id: SafeId
    transport: Literal["legacy", "native"]
    validation: Literal["validated", "read_only"]
    reason: Literal[
        "unvalidated_identity", "identity_read_failed", "v2_tou_firmware", "caching_on",
        "gateway_not_owned", "unreachable", "held_identity_remapped",
    ] | None = None
    capabilities: Annotated[tuple[Code, ...], Field(max_length=32)]


class EvidenceSource(FrozenModel):
    """A successful native read or entity report, with an explicit maximum age."""

    source: Literal["entity", "native"] = "entity"
    entity_id: EntityId | None = None
    max_age_s: float = Field(strict=True, gt=0, le=86400, allow_inf_nan=False)
    validity: Literal["fresh", "stale", "future", "unknown"] | None = None
    age_s: float | None = Field(default=None, strict=True, ge=0, allow_inf_nan=False)
    via_sibling: bool | None = Field(default=None, strict=True)

    @model_validator(mode="after")
    def validate_source(self) -> Self:
        if (self.source == "entity") != (self.entity_id is not None):
            raise ValueError("invalid evidence source")
        # Freshness metadata must be self-consistent: fresh within its maximum
        # age, and a sibling only ever vouches for a fresh source.
        if (self.validity == "fresh" and (self.age_s is None or self.age_s > self.max_age_s)
                or self.via_sibling and self.validity != "fresh"):
            raise ValueError("invalid evidence freshness")
        return self


EVIDENCE_SOURCES = ("ev_status", "battery_direction", "ev_plug", "ev_power",
                    "live_dispatch", "adjusted_rate", "dispatch_grid_power")
_V7_EVIDENCE_FIELDS = {"dispatch_grid_invert", "ev_liveness_entity", "dispatch_liveness_entity"}
_V10_SUPERVISION_FIELDS = {"provenance"}


class Evidence(FrozenModel):
    """Native protection sources, also used by the add-on for purchase proof from v7."""

    ev_status: EvidenceSource
    battery_direction: EvidenceSource
    ev_plug: EvidenceSource | None = None
    ev_power: EvidenceSource | None = None
    live_dispatch: EvidenceSource | None = None
    adjusted_rate: EvidenceSource | None = None
    dispatch_grid_power: EvidenceSource | None = None
    dispatch_grid_invert: bool | None = Field(default=None, strict=True)
    ev_liveness_entity: EntityId | None = None
    dispatch_liveness_entity: EntityId | None = None

    @model_validator(mode="after")
    def validate_entity_sources(self) -> Self:
        if any(source is not None and source.source != "entity" for source in (
            self.ev_status, self.ev_plug, self.ev_power, self.live_dispatch,
            self.adjusted_rate, self.dispatch_grid_power,
        )):
            raise ValueError("invalid evidence source")
        if any(source is not None and source.via_sibling for source in (
            self.battery_direction, self.dispatch_grid_power,
        )):
            raise ValueError("invalid evidence freshness")
        return self


class FlexibilityEvents(FrozenModel):
    """Display-only owner opt-in and stored export ratings."""

    export_during_events: bool = Field(strict=True)
    export_enabled_at: Instant | None
    export_ratings_w: dict[SafeId, Annotated[
        float, Field(strict=True, gt=0, le=100000, allow_inf_nan=False),
    ]] = Field(max_length=8)

    @model_validator(mode="after")
    def enabled_state(self) -> Self:
        if self.export_during_events and (
                self.export_enabled_at is None or not self.export_ratings_w):
            raise ValueError("invalid_flexibility_events")
        return self


class Writer(FrozenModel):
    """Display-only claim for one connection's charge writer."""

    id: SafeId
    writer: bool = Field(strict=True)


class Event(FrozenModel):
    """Original event identity survives lifecycle notice retries."""

    direction: Literal["export"]
    start: Instant
    end: Instant


class Window(FrozenModel):
    """Dated export window; no register clock-face is accepted here."""

    start: Instant
    end: Instant


class ExportBound(FrozenModel):
    """Owner-confirmed rated output; this contract cannot validate the device."""

    watts: float = Field(strict=True, gt=0, le=100000, allow_inf_nan=False)
    validated: bool = Field(strict=True)
    reason: Code | None


class Supervision(FrozenModel):
    """An event-scoped owner supervision."""

    id: SafeId
    event: Event
    user_id: SafeId
    epoch: int = Field(strict=True, ge=1)
    ends_at: Instant
    # v10 (#1040): how the supervision came to be. An older add-on refuses the field.
    provenance: Literal["manual", "automatic"] | None = None


class ExportRecord(FrozenModel):
    """Read-only resident-state projection, not a request to arm a window."""

    event: Event
    window: Window
    store_identity: SafeId
    epoch: int = Field(strict=True, ge=1)
    supervision_id: SafeId
    state: Literal["armed", "active", "preserved", "stop_pending", "cleared", "unknown"]
    last_reconcile_at: Instant
    stop_reason: Code | None
    cleanup_verified: bool = Field(strict=True)


class StopLatch(FrozenModel):
    """Event-scoped stop, consumed by a later native export implementation."""

    event: Event
    window_end: Instant
    epoch: int = Field(strict=True, ge=1)


class ExportTransition(FrozenModel):
    """Bounded ordered notice log entry; the event survives an outage."""

    id: SafeId
    kind: Literal[
        "accepted", "armed", "started", "cleanup_verified", "aborted", "clock_hold", "tripped",
        "unverified",
    ]
    event: Event
    at: Instant
    reason: Code | None
    cleared: bool | None = None


class Export(FrozenModel):
    """One inverter's export facts and unacknowledged transitions."""

    inverter_id: SafeId
    bound: ExportBound | None
    supervision: Supervision | None
    record: ExportRecord | None
    stop_latch: StopLatch | None
    transitions: Annotated[tuple[ExportTransition, ...], Field(max_length=64)]


_OWNER: TypeAdapter[Owner] = TypeAdapter(Owner)
_HOLDS: TypeAdapter[tuple[Hold, ...]] = TypeAdapter(
    Annotated[tuple[Hold, ...], Field(max_length=16)],
)
_DEVICES: TypeAdapter[tuple[Device, ...]] = TypeAdapter(
    Annotated[tuple[Device, ...], Field(max_length=8)],
)
_EXPORT: TypeAdapter[tuple[Export, ...]] = TypeAdapter(
    Annotated[tuple[Export, ...], Field(max_length=8)],
)
_WRITERS: TypeAdapter[tuple[Writer, ...]] = TypeAdapter(
    Annotated[tuple[Writer, ...], Field(max_length=4)],
)


_PACK_TELEMETRY: TypeAdapter[dict[str, BankPackTelemetry]] = TypeAdapter(
    Annotated[dict[SafeId, BankPackTelemetry], Field(max_length=6)],
)


_CELL_SAFETY: TypeAdapter[dict[str, BankCellSafety]] = TypeAdapter(
    Annotated[dict[SafeId, BankCellSafety], Field(max_length=6)],
)


@dataclass(frozen=True)
class SnapshotV4:
    """Accepted inert v4 facts, kept separately from legacy intake."""

    owner: Owner
    authority: Authority | None = None
    holds: tuple[Hold, ...] = ()
    devices: tuple[Device, ...] = ()
    devices_reason: str | None = None
    banks: tuple[BankSoc, ...] = ()
    evidence: Evidence | None = None
    evidence_reason: str | None = None
    export: tuple[Export, ...] = ()
    export_reason: str | None = None
    writers: tuple[Writer, ...] = ()
    writers_reason: str | None = None
    flexibility_events: FlexibilityEvents | None = None
    flexibility_events_reason: str | None = None
    pack_telemetry: dict[str, BankPackTelemetry] | None = None
    pack_telemetry_reason: str | None = None
    cell_safety: dict[str, BankCellSafety] | None = None
    cell_safety_reason: str | None = None


def parse_snapshot_v4(raw: dict[str, object], topology: Topology | None) -> SnapshotV4:
    """Fatal identity/authority/device errors raise; optional facts degrade locally."""
    version = raw.get("api_version")
    owner = _OWNER.validate_python(raw.get("authority_owner"))
    authority = None
    holds: tuple[Hold, ...] = ()
    devices: tuple[Device, ...] = ()
    exports: tuple[Export, ...] = ()
    export_reason = None
    known = {i.id for i in topology.inverters} if topology else set()
    if owner == "integration":
        authority = Authority.model_validate(raw.get("authority"))
        holds = _HOLDS.validate_python(raw.get("holds"))
    devices_reason = None
    if raw.get("devices") is not None or owner == "integration":
        try:
            devices = _DEVICES.validate_python(raw.get("devices"))
            ids = [d.id for d in devices]
            if (len(ids) != len(set(ids)) or set(ids) != known
                    or any((d.validation == "read_only") != (d.reason is not None)
                           for d in devices)):
                raise ValueError
        except (ValidationError, ValueError, TypeError):
            if owner == "integration":
                raise ValueError("invalid_devices") from None
            # Elsewhere the spec rejects only the block.
            devices, devices_reason = (), "invalid_devices"
    if any(h.device_id not in known for h in holds):
        raise ValueError("invalid_holds")
    if owner == "integration" and raw.get("export") is not None:
        try:
            exports = _EXPORT.validate_python(raw["export"])
            ids = [e.inverter_id for e in exports]
            if (len(ids) != len(set(ids)) or not set(ids) <= known
                    # #1040: a supervision's provenance is a v10 field; below it the
                    # whole export block is refused, as an older peer would refuse it.
                    or (not isinstance(version, int) or version < 10) and any(
                        e.supervision is not None
                        and e.supervision.model_fields_set & _V10_SUPERVISION_FIELDS
                        for e in exports)):
                raise ValueError
        except (ValidationError, ValueError, TypeError):
            exports, export_reason = (), "invalid_export"
    flexibility_events, flexibility_events_reason = None, None
    if owner == "integration" and raw.get("flexibility_events") is not None:
        try:
            flexibility_events = FlexibilityEvents.model_validate(raw["flexibility_events"])
            if not set(flexibility_events.export_ratings_w) <= known:
                raise ValueError
        except (ValidationError, ValueError, TypeError):
            flexibility_events = None
            flexibility_events_reason = "invalid_flexibility_events"
    v9 = isinstance(version, int) and version >= 9
    v10 = isinstance(version, int) and version >= 10
    banks: list[BankSoc] = []
    bank_raw = raw.get("banks")
    for bank in topology.banks if topology else ():
        matches = [b for b in bank_raw if isinstance(b, dict) and b.get("id") == bank.id] if (
            isinstance(bank_raw, list) and len(bank_raw) <= 6
        ) else []
        try:
            parsed = (BankSoc.model_validate(matches[0]) if len(matches) == 1
                      else BankSoc(id=bank.id))
            if not v9 and parsed.soc is not None and parsed.soc.reason == "disagreement":
                parsed = BankSoc(id=bank.id)
        except ValidationError:
            parsed = BankSoc(id=bank.id)
        banks.append(parsed)
    pack_telemetry, pack_telemetry_reason = None, None
    if "pack_telemetry" in raw and not (owner == "integration" and v9):
        pack_telemetry_reason = "pack_telemetry_out_of_scope"
    elif "pack_telemetry" in raw:
        try:
            block = _PACK_TELEMETRY.validate_python(raw["pack_telemetry"])
            pack_ids = [pack_id for bank_packs in block.values() for pack_id in bank_packs.packs]
            if not block.keys() <= {b.id for b in banks} or len(pack_ids) != len(set(pack_ids)):
                raise ValueError
            pack_telemetry = block
        except (ValidationError, ValueError, TypeError):
            pack_telemetry_reason = "invalid_pack_telemetry"
    cell_safety, cell_safety_reason = None, None
    if "cell_safety" in raw and not (owner == "integration" and v10):
        cell_safety_reason = "cell_safety_out_of_scope"
    elif "cell_safety" in raw:
        try:
            safety = _CELL_SAFETY.validate_python(raw["cell_safety"])
            if not safety.keys() <= {b.id for b in banks}:
                raise ValueError
            cell_safety = safety
        except (ValidationError, ValueError, TypeError):
            cell_safety_reason = "invalid_cell_safety"
    evidence, evidence_reason = None, None
    if raw.get("evidence") is not None:
        try:
            parsed_evidence = Evidence.model_validate(raw["evidence"])
            if ((not isinstance(version, int) or version < 7)
                    and parsed_evidence.model_fields_set & _V7_EVIDENCE_FIELDS):
                raise ValueError
            evidence = parsed_evidence
        except (ValidationError, ValueError):
            evidence_reason = "invalid_evidence"
    writers: tuple[Writer, ...] = ()
    writers_reason = None
    guard = raw.get("supply_guard")
    if isinstance(guard, dict) and "connections" in guard:
        try:
            connections = guard["connections"]
            if not isinstance(connections, list):
                raise ValueError
            writers = _WRITERS.validate_python([
                {"id": c.get("id"), "writer": c.get("writer")} for c in connections
                if isinstance(c, dict)
            ])
            ids = [w.id for w in writers]
            known_connections = {c.id for c in topology.connections} if topology else set()
            if (len(writers) != len(connections) or len(set(ids)) != len(ids)
                    or not set(ids) <= known_connections):
                raise ValueError
        except (ValidationError, ValueError, TypeError):
            writers, writers_reason = (), "invalid_writer"
    return SnapshotV4(owner, authority, holds, devices, devices_reason, tuple(banks), evidence,
                      evidence_reason, exports, export_reason, writers, writers_reason,
                      flexibility_events, flexibility_events_reason,
                      pack_telemetry, pack_telemetry_reason, cell_safety, cell_safety_reason)
