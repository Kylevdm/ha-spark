"""Per-pack SoC trust from Home Assistant states (#968 D3, D4; ADR-0018). Read-only.

A pack is trusted only when every mapped numeric reading is present, finite and
in its unit and range, its link (if mapped) reads good, its bank's bus problem
entity is not `on`, and its SoC entity's own report time is fresh. Freshness
uses only that entity's `last_reported`. A sibling reading never keeps the SoC
fresh. The freshness limit is the lesser of the pack's limit and the owner's
SoC age policy, taken at read time.

Bank evidence exists only while every pack in the bank is trusted. Judgements are
recomputed from live states on every call, so a write-time read sees the packs
as they are and advances nothing. `PackView.observe` (minute tick) is the only
state change, and it only records which packs have reported well since load.

Nothing here writes, calls a service or logs a reading.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite
from typing import TYPE_CHECKING, Literal

from homeassistant.core import State
from pydantic import ValidationError

from .pack_options import BankPacks, PackMap, PackTelemetry, validate_pack_telemetry
from .soc_trust import Policy
from .topology import Topology, validate_topology

if TYPE_CHECKING:
    from .coordinator import SparkCoordinator

PackReason = Literal[
    "ok", "no_reading", "bad_value", "link_down", "bus_problem", "report_time_future", "stale",
]
StateGetter = Callable[[str], State | None]

_MISSING = {"unknown", "unavailable", ""}


@dataclass(frozen=True)
class PackReading:
    """Readings that passed every check. Current is charge-positive."""

    soc: float
    voltage_v: float
    current_a: float
    max_cell_v: float | None = None
    min_cell_v: float | None = None


@dataclass(frozen=True)
class PackJudgement:
    pack_id: str
    bank_id: str
    capacity_ah: float
    trust: Literal["trusted", "untrusted"] = "untrusted"
    reason: PackReason = "no_reading"
    reading: PackReading | None = None
    read_at: datetime | None = None

    @property
    def trusted(self) -> bool:
        return self.trust == "trusted"


@dataclass(frozen=True)
class BankPackEvidence:
    """Bank-level pack values. All None unless every pack is trusted (D3, D4)."""

    bank_id: str
    packs: tuple[PackJudgement, ...]
    capacity_ah: float
    weighted_soc: float | None = None
    mean_soc: float | None = None
    current_a: float | None = None
    read_at: datetime | None = None

    @property
    def trusted(self) -> bool:
        return self.weighted_soc is not None


def effective_max_age(pack: PackMap, policy: Policy) -> timedelta:
    """The pack's own limit, never longer than the owner's SoC age policy."""
    return timedelta(seconds=min(pack.max_age_s, policy.soc_max_report_age_minutes * 60))


def _missing(state: State | None) -> bool:
    return state is None or state.state.strip().lower() in _MISSING


def _number(state: State | None, unit: str) -> float | None:
    """A finite reading in exactly `unit`, or None. Booleans and text are refused."""
    if _missing(state) or state is None:
        return None
    if state.attributes.get("unit_of_measurement") != unit:
        return None
    raw = state.state.strip()
    if raw.lower() in {"true", "false", "on", "off"}:
        return None
    try:
        value = float(raw)
    except (ValueError, OverflowError):
        return None
    return value if isfinite(value) else None


def _reading(pack: PackMap, states: StateGetter) -> PackReading | None:
    soc = _number(states(pack.soc_entity), "%")
    voltage = _number(states(pack.voltage_entity), "V")
    current = _number(states(pack.current_entity), "A")
    if soc is None or voltage is None or current is None:
        return None
    if not 0 <= soc <= 100 or voltage <= 0:
        return None
    cells: list[float | None] = []
    for entity in (pack.max_cell_entity, pack.min_cell_entity):
        if entity is None:
            cells.append(None)
            continue
        cell = _number(states(entity), "V")
        if cell is None or cell <= 0:
            return None
        cells.append(cell)
    if pack.current_sign == "discharge_positive":
        current = -current
    return PackReading(soc, voltage, current, cells[0], cells[1])


def judge_pack(pack: PackMap, bank: BankPacks, states: StateGetter, now: datetime,
               policy: Policy, *, seen: bool) -> PackJudgement:
    """Judge one pack. Pure and never raises. The first failing rule wins."""
    untrusted = PackJudgement(pack.id, bank.bank_id, pack.capacity_ah)
    soc_state = states(pack.soc_entity)
    if soc_state is None or (not seen and _missing(soc_state)):
        return untrusted
    if any(states(entity) is None for entity in (
            pack.voltage_entity, pack.current_entity, pack.max_cell_entity, pack.min_cell_entity)
           if entity is not None):
        # A mapped entity that has disappeared is no reading (D2), not a bad value.
        return untrusted
    if pack.link_entity is not None:
        link = states(pack.link_entity)
        if link is None or link.state != pack.link_good:
            return PackJudgement(pack.id, bank.bank_id, pack.capacity_ah, reason="link_down")
    if bank.bus_problem_entity is not None:
        # Only a reported problem untrusts. An unavailable entity raises a repair (D11).
        bus = states(bank.bus_problem_entity)
        if bus is not None and bus.state == "on":
            return PackJudgement(pack.id, bank.bank_id, pack.capacity_ah, reason="bus_problem")
    reading = _reading(pack, states)
    if reading is None:
        return PackJudgement(pack.id, bank.bank_id, pack.capacity_ah, reason="bad_value")
    read_at = soc_state.last_reported
    if read_at is None or read_at.utcoffset() is None:
        return PackJudgement(pack.id, bank.bank_id, pack.capacity_ah, reason="stale")
    if read_at > now:
        return PackJudgement(pack.id, bank.bank_id, pack.capacity_ah,
                             reason="report_time_future", read_at=read_at)
    if now - read_at > effective_max_age(pack, policy):
        return PackJudgement(pack.id, bank.bank_id, pack.capacity_ah, reason="stale",
                             read_at=read_at)
    return PackJudgement(pack.id, bank.bank_id, pack.capacity_ah, "trusted", "ok",
                         reading, read_at)


def bank_evidence(bank: BankPacks, judgements: Sequence[PackJudgement]) -> BankPackEvidence:
    """Bank values from trusted packs only. One untrusted pack withholds them all."""
    packs = tuple(judgements)
    capacity = sum(p.capacity_ah for p in bank.packs)
    blank = BankPackEvidence(bank.bank_id, packs, capacity)
    if (len(packs) != len(bank.packs) or not packs or capacity <= 0
            or any(not p.trusted or p.reading is None or p.read_at is None for p in packs)):
        return blank
    readings = [p.reading for p in packs if p.reading is not None]
    weighted = sum(r.soc * p.capacity_ah for r, p in zip(readings, packs, strict=True)) / capacity
    mean = sum(r.soc for r in readings) / len(readings)
    current = sum(r.current_a for r in readings)
    if not (isfinite(weighted) and isfinite(mean) and isfinite(current)):
        return blank
    oldest = min(p.read_at for p in packs if p.read_at is not None)
    return BankPackEvidence(bank.bank_id, packs, capacity, weighted, mean, current, oldest)


def owned(coordinator: SparkCoordinator) -> bool:
    """The inverter SoC gate (NativeSoc._owned): verified integration owner, authority loaded."""
    return (coordinator.ownership.verified and coordinator.ownership.owner == "integration"
            and coordinator.authority.state is not None)


class PackView:
    """Live pack view. Collects nothing without the gate, a valid mapping and a policy."""

    def __init__(self, coordinator: SparkCoordinator) -> None:
        self.coordinator = coordinator
        options = coordinator.entry.options
        topology = validate_topology(options.get("topology"))
        self.mapping: PackTelemetry | None = validate_pack_telemetry(
            options.get("pack_telemetry"), topology if isinstance(topology, Topology) else None)
        try:
            self.policy: Policy | None = Policy.model_validate(dict(options))
        except ValidationError:
            self.policy = None
        # Packs with a good report since this load. A reload (any options save) resets it.
        self._seen: set[str] = set()

    def is_open(self) -> bool:
        """The pack gate: a valid mapping, a policy and a verified integration owner."""
        return (self.mapping is not None and bool(self.mapping.banks)
                and self.policy is not None and owned(self.coordinator))

    def _judge(self, bank: BankPacks, now: datetime) -> list[PackJudgement]:
        assert self.policy is not None
        states = self.coordinator.hass.states.get
        return [judge_pack(p, bank, states, now, self.policy, seen=p.id in self._seen)
                for p in bank.packs]

    def observe(self, now: datetime) -> None:
        """Minute tick only: remember packs that have reported well."""
        if not self.is_open():
            self._seen.clear()
            return
        assert self.mapping is not None
        for bank in self.mapping.banks:
            for judgement in self._judge(bank, now):
                if judgement.trusted:
                    self._seen.add(judgement.pack_id)

    def banks(self, now: datetime) -> dict[str, BankPackEvidence]:
        """Live evidence per mapped bank; empty when the gate is closed."""
        if not self.is_open():
            return {}
        assert self.mapping is not None
        return {b.bank_id: bank_evidence(b, self._judge(b, now)) for b in self.mapping.banks}

    def bank(self, bank_id: str, now: datetime) -> BankPackEvidence | None:
        return self.banks(now).get(bank_id)
