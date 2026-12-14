"""Per-bank trust from validated native frames only; no additional bus traffic.

A failed live frame ages the last good read. Lost validation or a connection
incarnation change masks trust immediately. Collection and failure counting run
only for the confirmed integration owner with a working authority store.

A bank with mapped packs has two SoC sources (#968 D6-D8, ADR-0018). The packs
lead once they have passed their own checks at every minute tick for
`soc_recovery_minutes`; until then the trusted inverter does. A pack-led bank is
re-checked live at every read, and a failure makes it untrusted, never the
inverter mid-tick. Sources more than 3 points apart for 5 minutes latch a
disagreement. Failures count per bank, only for the source in use. A bank
without packs behaves exactly as before.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import TYPE_CHECKING, Literal

from pydantic import ValidationError

from .native_hold import fresh
from .soc_trust import BankTrust, PackSocMonitor, Policy, SocMonitor
from .solis_frames import POINTS, Reading, decode
from .topology import Inverter, Topology, validate_topology

if TYPE_CHECKING:
    from .coordinator import SparkCoordinator
    from .pack_trust import BankPackEvidence

Source = Literal["packs", "inverter"]
DISAGREE_POINTS = 3.0
DISAGREE_MINUTES = 5


@dataclass
class _Disagreement:
    """D7 latch, memory only."""

    minute: int | None = None
    over_since: int | None = None
    clear_since: int | None = None
    latched: bool = False


@dataclass
class _BankCount:
    """D8 count for a bank with packs: minutes whose source in use is not trusted."""

    minute: int | None = None
    failures: int = 0
    blocked: bool = False
    since: int | None = None
    source: Source | None = None
    last_ok: int | None = None
    recovery_ready: bool = False

    def reset_recovery(self) -> None:
        self.since = self.source = self.last_ok = None
        self.recovery_ready = False


class NativeSoc:
    """Read-only narrowing seam for writers, fallback, preconditions and snapshots."""

    def __init__(self, coordinator: SparkCoordinator) -> None:
        self.coordinator = coordinator
        topology = validate_topology(coordinator.entry.options.get("topology"))
        self.topology = topology if isinstance(topology, Topology) else None
        try:
            self.policy: Policy | None = Policy.model_validate(dict(coordinator.entry.options))
        except ValidationError:
            self.policy = None
        self.monitors = {b.id: SocMonitor(self.policy) for b in self.topology.banks} if (
            self.topology and self.policy) else {}
        self._good: dict[str, Reading] = {}
        self.pack_monitors: dict[str, PackSocMonitor] = {}
        self.legacy_monitors: dict[str, SocMonitor] = {}
        self._streak: dict[str, tuple[int, int]] = {}
        self._lead: set[str] = set()
        self._disagree: dict[str, _Disagreement] = {}
        self._count: dict[str, _BankCount] = {}

    def _owned(self) -> bool:
        c = self.coordinator
        return (c.ownership.verified and c.ownership.owner == "integration"
                and c.authority.state is not None)

    def _pack_banks(self) -> set[str]:
        """Banks with a valid pack mapping; empty when the mapping is invalid or absent."""
        packs = getattr(self.coordinator, "packs", None)
        mapping = packs.mapping if packs is not None else None
        if mapping is None or self.topology is None:
            return set()
        return {b.bank_id for b in mapping.banks} & {b.id for b in self.topology.banks}

    def _source(self, bank_id: str) -> Inverter | None:
        sources = [i for i in self.coordinator.native.inverters.values() if i.bank_id == bank_id]
        return sources[0] if len(sources) == 1 else None

    def _v2l_power(self, bank_id: str, now: datetime) -> float | None:
        if self.topology is None:
            return None
        entity_id = next((c.power_entity for c in self.topology.v2l_chargers
                          if c.bank_id == bank_id), None)
        state = self.coordinator.hass.states.get(entity_id) if entity_id else None
        if (state is None or state.attributes.get("unit_of_measurement") != "W"
                or not fresh(state.last_reported, now, 120)):
            return None
        try:
            watts = float(state.state)
        except (ValueError, OverflowError):
            return None
        return watts if isfinite(watts) and watts >= 0 else None

    def observe(self, now: datetime) -> None:
        """Minute-deduplicated observations; last-good cache is never a reconnect substitute."""
        if not self._owned() or self.topology is None or self.policy is None:
            return
        state = self.coordinator.authority.state
        assert state is not None
        fallback = state.fallback.active and "soc_integrity" in state.fallback.causes
        native = self.coordinator.native
        pack_banks = self._pack_banks()
        evidence = self.coordinator.packs.banks(now) if pack_banks else {}
        for bank in self.topology.banks:
            source = self._source(bank.id)
            if source is None:
                # Ruling 5: no single native source is never trusted, never counted.
                continue
            valid = native.reason(source) is None
            reading = native.reading(source, "input_33132")
            previous = self._good.get(bank.id)
            if previous is not None and previous.epoch != native.transport(source).connection_epoch:
                valid = False
            if not valid:
                self._good.pop(bank.id, None)
            elif reading is not None and not reading.settling:
                self._good[bank.id] = reading
            good = self._good.get(bank.id)
            value = power = None
            if good is not None and good.registers is not None:
                value = decode(next(p for p in POINTS if p.address == 33139),
                               good.registers, None, frame=True)
                power = decode(next(p for p in POINTS if p.kind == "battery"),
                               good.registers, None, frame=True)
            self.monitors[bank.id].observe(
                value, read_at=good.read_at if good else None, now=now,
                power_w=power if isinstance(power, float) and reading is not None else None,
                capacity_kwh=bank.usable_capacity_kwh, valid=valid,
                # A bank with packs counts and recovers per source in use (D8), never through
                # the inverter monitor's own clock.
                fallback_active=fallback and bank.id not in pack_banks,
                v2l_power_w=self._v2l_power(bank.id, now),
                count=bank.id not in pack_banks,
            )
            if bank.id in pack_banks:
                # Below api_version 9 a peer gets the inverter's view exactly as before #968:
                # a separate monitor fed as before, read only by `snapshot` (never by a write).
                self.legacy_monitors.setdefault(bank.id, SocMonitor(self.policy)).observe(
                    value, read_at=good.read_at if good else None, now=now,
                    power_w=power if isinstance(power, float) and reading is not None else None,
                    capacity_kwh=bank.usable_capacity_kwh, valid=valid, fallback_active=fallback,
                    v2l_power_w=self._v2l_power(bank.id, now),
                )
                self._observe_packs(bank.id, evidence.get(bank.id), now, fallback)

    def _observe_packs(self, bank_id: str, evidence: BankPackEvidence | None, now: datetime,
                       fallback: bool) -> None:
        """D5-D8 for one bank with packs, at most once per wall minute each."""
        minute = int(now.timestamp() // 60)
        assert self.policy is not None
        # Waits count passing minute ticks: N consecutive ticks are N minutes.
        recovery = self.policy.soc_recovery_minutes
        monitor = self.pack_monitors.setdefault(bank_id, PackSocMonitor(self.policy))
        if monitor.last_minute is not None and minute < monitor.last_minute:
            return  # An earlier minute never advances or resets the source state.
        pack_ok = monitor.observe(evidence, now).reason == "ok"
        # D6: a continuous streak of passing minute ticks.
        streak = self._streak.get(bank_id)
        if not pack_ok:
            self._streak.pop(bank_id, None)
        elif streak is None or streak[1] not in (minute, minute - 1):
            self._streak[bank_id] = (minute, minute)
        else:
            self._streak[bank_id] = (streak[0], minute)
        streak = self._streak.get(bank_id)
        if streak is not None and minute - streak[0] + 1 >= recovery:
            self._lead.add(bank_id)
        else:
            self._lead.discard(bank_id)
        # D7: inverter vs the packs' plain mean, both passing their own checks.
        d = self._disagree.setdefault(bank_id, _Disagreement())
        if d.minute != minute:
            if d.minute != minute - 1:
                d.over_since = d.clear_since = None
            d.minute = minute
            inverter = self.monitors[bank_id].view
            mean = evidence.mean_soc if evidence is not None else None
            if (pack_ok and mean is not None and inverter.reason == "ok"
                    and inverter.value is not None):
                if abs(inverter.value - mean) > DISAGREE_POINTS:
                    d.clear_since = None
                    d.over_since = minute if d.over_since is None else d.over_since
                    if minute - d.over_since + 1 >= DISAGREE_MINUTES:
                        d.latched = True
                else:
                    d.over_since = None
                    if d.latched:
                        d.clear_since = minute if d.clear_since is None else d.clear_since
                        if minute - d.clear_since + 1 >= recovery:
                            d.latched, d.clear_since = False, None
            else:
                # Losing either source neither advances nor clears the latch.
                d.over_since = d.clear_since = None
        # D8: count minutes whose source in use is not trusted.
        source: Source | None = None
        if not d.latched:
            if bank_id in self._lead:
                source = "packs"
            elif self.inverter_view(bank_id).reason == "ok":
                source = "inverter"
        c = self._count.setdefault(bank_id, _BankCount())
        if c.minute == minute:
            return
        c.minute = minute
        if fallback:
            c.blocked = True
        if source is None:
            c.failures += 1
            c.blocked |= c.failures >= self.policy.soc_failure_threshold
            c.reset_recovery()
        elif c.blocked:
            if c.since is None or c.source != source or c.last_ok != minute - 1:
                c.reset_recovery()
                c.since, c.source = minute, source
            c.last_ok = minute
            assert c.since is not None
            c.recovery_ready = minute - c.since + 1 >= recovery
            if c.recovery_ready and not fallback:
                c.blocked, c.failures = False, 0
                c.reset_recovery()
        else:
            c.failures = 0

    def bank(self, bank_id: str) -> BankTrust:
        """The one bank view every SoC-gated write reads (D9), recomputed live."""
        if bank_id not in self._pack_banks():
            return self.inverter_view(bank_id)
        if self.monitors.get(bank_id) is None or self._source(bank_id) is None or not self._owned():
            return BankTrust()
        d = self._disagree.get(bank_id)
        if d is not None and d.latched:
            return BankTrust(None, None, "untrusted", "disagreement")
        if bank_id in self._lead:
            now = datetime.now(UTC)
            streak = self._streak.get(bank_id)
            if streak is None or streak[1] < int(now.timestamp() // 60) - 1:
                # A missed minute tick ends the lead; fresh reports never stand in for it.
                return BankTrust(None, None, "untrusted", "stale")
            monitor = self.pack_monitors.get(bank_id)
            result = (monitor.check(self.coordinator.packs.bank(bank_id, now), now)
                      if monitor is not None else BankTrust())
            if result.reason != "ok":
                return BankTrust(result.value, result.read_at, "untrusted", result.reason)
            view = BankTrust(result.value, result.read_at, "trusted", "ok")
        else:
            view = self.inverter_view(bank_id)
        count = self._count.get(bank_id)
        state = self.coordinator.authority.state
        if view.trust == "trusted" and ((count is not None and count.blocked) or (
                state is not None and state.fallback.active
                and "soc_integrity" in state.fallback.causes)):
            return BankTrust(view.value, view.read_at, "recovering", "ok")
        return view

    def source_in_use(self, bank_id: str) -> Source | None:
        if bank_id not in self._pack_banks():
            return "inverter" if self.inverter_view(bank_id).reason == "ok" else None
        if not self._owned() or self.disagreement(bank_id):
            return None
        if bank_id in self._lead:
            return "packs"
        return "inverter" if self.inverter_view(bank_id).reason == "ok" else None

    def disagreement(self, bank_id: str) -> bool:
        d = self._disagree.get(bank_id)
        return d is not None and d.latched and bank_id in self._pack_banks()

    def inverter_view(self, bank_id: str, *, legacy: bool = False) -> BankTrust:
        """The inverter's own view; live masking applies between ticks and before the first read.

        `legacy` reads a bank with packs through the monitor fed as before #968, for the wire
        below api_version 9 only.
        """
        monitor = (self.legacy_monitors.get(bank_id)
                   if legacy and bank_id in self._pack_banks() else self.monitors.get(bank_id))
        source = self._source(bank_id)
        if monitor is None or source is None or not self._owned():
            return BankTrust()
        view = monitor.view
        native = self.coordinator.native
        good = self._good.get(bank_id)
        if native.reason(source) is not None or (
                good is not None and good.epoch != native.transport(source).connection_epoch):
            return BankTrust(view.value, view.read_at, "untrusted", "read_failed")
        current = native.reading(source, "input_33132")
        if current is not None and current.registers is not None and not current.settling:
            value = decode(next(p for p in POINTS if p.address == 33139),
                           current.registers, None, frame=True)
            if value is None:
                return BankTrust(None, current.read_at, "untrusted", "out_of_range")
        if view.read_at is not None and self.policy is not None:
            age = datetime.now(UTC) - view.read_at
            if age < timedelta(0):
                return BankTrust(view.value, view.read_at, "untrusted", "report_time_future")
            if age > timedelta(minutes=self.policy.soc_max_report_age_minutes):
                return BankTrust(view.value, view.read_at, "untrusted", "stale")
        state = self.coordinator.authority.state
        if (view.trust == "trusted" and state is not None and state.fallback.active
                and "soc_integrity" in state.fallback.causes):
            return BankTrust(view.value, view.read_at, "recovering", "ok")
        return view

    def trusted(self, bank_id: str) -> bool:
        return self.bank(bank_id).trust == "trusted"

    def increases_allowed(self, bank_id: str) -> bool:
        return self.trusted(bank_id)

    @property
    def fallback_requested(self) -> bool:
        if not self._owned():
            return False
        packs = self._pack_banks()
        for key, m in self.monitors.items():
            if key in packs:
                c = self._count.get(key)
                if c is not None and c.blocked and not c.recovery_ready:
                    return True
            elif m.fallback_requested:
                return True
        return False

    @property
    def recovery_ready(self) -> bool:
        packs = self._pack_banks()

        def ready(key: str, m: SocMonitor) -> bool:
            if key in packs:
                c = self._count.get(key)
                return c is not None and (c.recovery_ready or self.trusted(key))
            return m.recovery_ready or self.trusted(key)

        return self._owned() and bool(self.monitors) and all(
            self.bank(key).reason == "ok" and ready(key, m) for key, m in self.monitors.items())

    @property
    def all_trusted(self) -> bool:
        return bool(self.monitors) and all(self.trusted(key) for key in self.monitors)

    @property
    def recovered(self) -> bool:
        state = self.coordinator.authority.state
        return (state is not None and "soc_integrity" not in state.fallback.causes
                and self.all_trusted)

    def snapshot(self, api_version: int = 8) -> list[dict[str, object]]:
        """Per-bank SoC for the wire (#968 D10).

        From api_version 9 it is the SoC in use (`bank`), `disagreement` included. Below 9 it is
        the inverter's SoC, and a disagreement is sent as implausible (owner ruling).
        """
        banks: list[dict[str, object]] = []
        if self.topology is None:
            return banks
        for bank in self.topology.banks:
            if api_version >= 9:
                view = self.bank(bank.id)
            else:
                view = self.inverter_view(bank.id, legacy=True)
                if self.disagreement(bank.id):
                    view = BankTrust(view.value, view.read_at, "untrusted", "implausible")
            banks.append({"id": bank.id, "soc": {
                "value": view.value, "read_at": view.read_at.isoformat() if view.read_at else None,
                "trust": view.trust, "reason": view.reason,
            } if self._source(bank.id) else None})
        return banks
