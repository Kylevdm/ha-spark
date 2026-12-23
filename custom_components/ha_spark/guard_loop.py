"""Independent report-driven supply guard with a local-authority native writer.

HA 2026.10.3 source: helpers/event.py async_track_state_report_event documents
that unchanged updates fire state_reported, opposite of state_changed. core.py
State.last_reported documents using event.data['last_reported'] for reports
(the State object can be mutated again), and last_updated for changed events.
Both subscriptions are required. Positive grid watts mean import.

Legacy sites use the summary for warn-only display. Native sites use durable
local authority and the one charge-write boundary. Persisted cuts are ceilings,
never restore targets; only fresh owner or plan requests permit restoration.
The export tripwire shares each connection's grid reading but never changes a guard rule.
"""

import asyncio
import hashlib
import json
from collections import deque
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Annotated, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    Event,
    EventStateChangedData,
    EventStateReportedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from .authority import authority_owner
from .clamp import ChargeWriter, ClampedWriter, DeviceIntent
from .const import DOMAIN
from .coordinator import SparkCoordinator, power_w
from .solis_frames import POINTS, decode
from .supply_guard import (
    MODE_OBSERVE,
    AuthorityMirror,
    GuardDecision,
    GuardInputs,
    GuardReading,
    GuardState,
    InverterMeasurement,
    mirror_permits,
    step,
)
from .topology import (
    MajorLoad,
    Topology,
    driver_capabilities,
    effective_limits,
    is_running,
    major_load_reserve_kw,
)


class StoredGuard(BaseModel):
    """Strict durable subset; transient report counters never survive restart."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    cut_kw: Annotated[float, Field(ge=0, le=1000, allow_inf_nan=False)] | None
    latched: Annotated[bool, Field(strict=True)]
    missing_since: AwareDatetime | None
    restores_used: Annotated[int, Field(strict=True, ge=0, le=48)]
    restore_day: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
    epoch: Annotated[int, Field(strict=True, ge=0)] | None
    display_only: Annotated[bool, Field(strict=True)] = False
    fingerprint: str | None = None


# The GuardState fields a save persists: StoredGuard's, less the per-connection fingerprint.
_DURABLE_FIELDS = tuple(name for name in StoredGuard.model_fields if name != "fingerprint")


def _durable(state: GuardState) -> dict[str, object]:
    """The saved form of one connection's durable fields; dates as ISO text."""
    saved: dict[str, object] = {}
    for name in _DURABLE_FIELDS:
        value = getattr(state, name)
        saved[name] = value.isoformat() if isinstance(value, date) else value
    return saved


def mirror_from(coordinator: SparkCoordinator) -> AuthorityMirror | None:
    """Local store on native sites; a counted summary is only a legacy mirror."""
    if coordinator.control.owned():
        state = coordinator.authority.state
        return (AuthorityMirror(state.committed_mode, state.epoch,
                                state.manual_session is not None, False,
                                state.transition.target if state.transition else None)
                if state is not None else None)
    if not coordinator.connected or coordinator.summary is None:
        return None
    authority = coordinator.summary.authority
    return AuthorityMirror(authority.mode, None, False, authority.save_failed,
                           authority.transition_target)


class SupplyGuardLoop:
    """Per-entry state, storage and one serialised clamp/write boundary."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry[Any], coordinator: SparkCoordinator,
        topology: Topology, *, writer: ChargeWriter | None = None,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self.topology = topology
        self.limits = effective_limits(topology)
        self.lock = asyncio.Lock()
        self.last_requested_a: dict[str, float] = {}
        self.states: dict[str, GuardState] = {}
        self._saved_states: dict[str, GuardState] = {}
        self.decisions: dict[str, GuardDecision] = {}
        self.store: Store[dict[str, object]] = Store(
            hass, 1, f"{DOMAIN}.supply_guard.{entry.entry_id}", atomic_writes=True,
        )
        self.writer = ClampedWriter(writer, self) if writer is not None else None
        self._unsubs: list[Callable[[], None]] = []
        self._readings: dict[str, tuple[float | None, datetime | None]] = {}
        # Bounded in-memory event trail for the diagnostics download only.
        self._history: deque[dict[str, object]] = deque(maxlen=48)
        self._active = False
        self._stopped = False
        self._save_failed = False
        # A saved guard store that could not be read at start (#557): fixed marker only.
        self._store_unreadable = False
        # True only on an integration-owned site whose committed mode is Observe.
        self._simulated = False
        self.native_writer = coordinator.writes
        coordinator.control.manual_started = self.async_manual_start
        self._request_epoch: int | None = None
        self._manual_epoch: int | None = None
        self._manual_read_at: datetime | None = None
        self._poll_times: dict[str, datetime] = {}
        self._manual_baseline: dict[str, float] = {}
        self._manual_cut_unseeded: dict[str, set[str]] = {}
        self._manual_edit_before: tuple[str, datetime | None] | None = None

    def allowance_for(self, bank_id: str) -> float | None:
        """Connection allowance, split by the clamp rather than counted per bank."""
        bank = next((b for b in self.topology.banks if b.id == bank_id), None)
        if bank is None:
            return 0
        state = self.states.get(bank.connection_id)
        return state.allowance_kw if state else 0

    @property
    def boundary_open(self) -> bool:
        """Started, not stopping, store working; else native applies are fenced."""
        return self._active and not self._stopped and not self._save_failed

    def permits_writes(self) -> bool:
        """Only a verified integration owner can actuate, independent of the add-on."""
        return (self.boundary_open and self.coordinator.control.owned()
                and mirror_permits(mirror_from(self.coordinator)))

    def owns_connection(self, connection_id: str) -> bool:
        banks = {b.id for b in self.topology.banks if b.connection_id == connection_id}
        return self.coordinator.control.owned() and any(
            i.transport == "native" and i.bank_id in banks for i in self.topology.inverters)

    def _fingerprint(self, connection_id: str) -> str:
        """Bind replay to the connection record, effective limit and membership."""
        connection = next(c for c in self.topology.connections if c.id == connection_id)
        banks = sorted(b.id for b in self.topology.banks if b.connection_id == connection_id)
        inverters = sorted(i.id for i in self.topology.inverters if i.bank_id in banks)
        limit = next(c.import_kw for c in self.limits.connections if c.id == connection_id)
        data = [connection.model_dump(mode="json"), limit, banks, inverters]
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def request_current(self, inverter_id: str, current_a: float) -> float | None:
        """Record a new owner/plan request under the boundary lock, never a guard cut."""
        state = self.coordinator.authority.state
        if state is not None and self._request_epoch != state.epoch:
            self.last_requested_a.clear()
            self._request_epoch = state.epoch
            # A pending warning can't count requests that the epoch change retired.
            if self._manual_cut_unseeded:
                connections = {b.id: b.connection_id for b in self.topology.banks}
                for inv in self.topology.inverters:
                    pending = self._manual_cut_unseeded.get(connections[inv.bank_id])
                    if pending is not None:
                        pending.add(inv.id)
        previous = self.last_requested_a.get(inverter_id)
        self.last_requested_a[inverter_id] = current_a
        if any(inverter_id in pending for pending in self._manual_cut_unseeded.values()):
            self._manual_edit_before = (inverter_id, self.native_writer.written_at.get(inverter_id))
        return previous

    def _manual_cut_issue_id(self, key: str) -> str:
        return f"guard_manual_cut_{self.entry.entry_id}_{key}"

    def _delete_manual_cut_issue(self, key: str) -> None:
        del self._manual_cut_unseeded[key]
        ir.async_delete_issue(self.hass, DOMAIN, self._manual_cut_issue_id(key))

    def manual_current_edited(self, inverter_id: str) -> None:
        """Clear the warning once all skipped inverters have verified owner edits."""
        before = self._manual_edit_before
        if before is None or before[0] != inverter_id:
            return
        self._manual_edit_before = None
        # The entity hook also runs for counted failures. Only a verified commit
        # replaces the stamp, even when two commits have the same wall-clock time.
        stamp = self.native_writer.written_at.get(inverter_id)
        if stamp is None or stamp is before[1]:
            return
        for key, pending in self._manual_cut_unseeded.items():
            if inverter_id in pending:
                pending.remove(inverter_id)
                if not pending:
                    self._delete_manual_cut_issue(key)
                break

    def _clear_manual_cut_issues(self, *, session_ended: bool) -> None:
        for key in tuple(self._manual_cut_unseeded):
            if session_ended or self.states[key].cut_kw is None:
                self._delete_manual_cut_issue(key)
        if not self._manual_cut_unseeded:
            self._manual_edit_before = None

    async def async_manual_start(self) -> None:
        """Seed the manual restore ceiling from fresh hardware, never an old plan."""
        async with self.lock:
            await self._manual_start_locked()

    async def _manual_start_locked(self, *, seed: bool = True) -> None:
        if self._stopped:
            return
        state = self.coordinator.authority.state
        if not self.coordinator.control.owned() or state is None or state.manual_session is None:
            return
        residents = await self.native_writer.async_residents_locked()
        state = self.coordinator.authority.state
        if (self._stopped or not self.coordinator.control.owned()
                or state is None or state.manual_session is None):
            return
        self.last_requested_a.clear()
        self._manual_baseline = residents
        if seed:
            self._clear_manual_cut_issues(session_ended=True)
            cut_banks = {b.id: b.connection_id for b in self.topology.banks
                         if (saved := self.states.get(b.connection_id)) is not None
                         and saved.cut_kw is not None}
            for inverter in self.topology.inverters:
                if inverter.bank_id in cut_banks:
                    key = cut_banks[inverter.bank_id]
                    self._manual_cut_unseeded.setdefault(key, set()).add(inverter.id)
                elif inverter.id in residents:
                    self.last_requested_a[inverter.id] = residents[inverter.id]
            for key in self._manual_cut_unseeded:
                ir.async_create_issue(
                    self.hass, DOMAIN, self._manual_cut_issue_id(key), is_fixable=False,
                    severity=ir.IssueSeverity.WARNING, translation_key="guard_manual_cut",
                )
        self._request_epoch = self._manual_epoch = state.epoch
        self._manual_read_at = dt_util.utcnow()

    async def _requests_locked(self) -> dict[str, float]:
        state = self.coordinator.authority.state
        if not self.permits_writes() or state is None:
            return dict(self.last_requested_a)
        if (self._request_epoch is not None and self._request_epoch != state.epoch
                and not (state.manual_session is not None and self._manual_epoch is not None)):
            self.last_requested_a.clear()
        self._request_epoch = state.epoch
        if state.manual_session is not None:
            if self._manual_epoch is None:
                # A restart is not a new owner request. Establish a comparison
                # baseline, but never turn the saved cut into a restore target.
                await self._manual_start_locked(seed=False)
            unseeded = {i for pending in self._manual_cut_unseeded.values() for i in pending}
            for inverter in self.topology.inverters:
                # A change to a held register could be a guard cut, not an owner edit.
                if inverter.id in unseeded:
                    continue
                reading = self.coordinator.native.reading(inverter, "holding_43141")
                if (reading is None or reading.registers is None
                        or self._manual_read_at is None or reading.read_at <= self._manual_read_at
                        or reading.read_at <= self.native_writer.written_at.get(
                            inverter.id, self._manual_read_at)
                        or reading.read_at <= self._poll_times.get(inverter.id,
                                                                 self._manual_read_at)):
                    continue
                self._poll_times[inverter.id] = reading.read_at
                current = reading.registers[0] / 10
                previous = self.native_writer.written_a.get(
                    inverter.id, self._manual_baseline.get(inverter.id))
                if current != previous and current != self.last_requested_a.get(inverter.id):
                    self.last_requested_a[inverter.id] = current
                    bank = next(b for b in self.topology.banks if b.id == inverter.bank_id)
                    saved = self.states.get(bank.connection_id)
                    if saved is not None and saved.cut_kw is not None:
                        self.states[bank.connection_id] = replace(saved, restored=True)
        else:
            self._manual_epoch = None
        residents = await self.native_writer.async_residents_locked()
        if state.manual_session is not None and self._manual_epoch is not None:
            # A poll that landed while this read waited for the bus is not in
            # the cache above. A fresh resident below the ceiling that differs
            # from our own last verified write is the owner's latest value, so
            # it may only lower the ceiling; raising it needs a newer poll.
            for inverter in self.topology.inverters:
                resident = residents.get(inverter.id)
                ceiling = self.last_requested_a.get(inverter.id)
                previous = self.native_writer.written_a.get(
                    inverter.id, self._manual_baseline.get(inverter.id))
                if (resident is None or ceiling is None or resident >= ceiling
                        or resident == previous):
                    continue
                self.last_requested_a[inverter.id] = resident
                bank = next(b for b in self.topology.banks if b.id == inverter.bank_id)
                saved = self.states.get(bank.connection_id)
                if saved is not None and saved.cut_kw is not None:
                    self.states[bank.connection_id] = replace(saved, restored=True)
        return {**residents, **self.last_requested_a}

    def diagnostics(self) -> dict[str, object]:
        """Bounded state, event history and raw readings for the diagnostics download.

        No secret, token or site identifier is held here; entity ids are consumed
        HA state references, as everywhere else in this integration.
        """
        connections: list[dict[str, object]] = []
        for key, guard_state in self.states.items():
            decision = self.decisions.get(key)
            connections.append({
                "id": key,
                "cut_kw": guard_state.cut_kw,
                "latched": guard_state.latched,
                "restores_left": guard_state.restores_left,
                "dormant_reason": guard_state.dormant_reason,
                "warn_reason": decision.warn_reason if decision is not None else None,
                "simulated": self.simulated,
            })
        readings = {
            entity: {"power_w": power,
                     "reported_at": reported.isoformat() if reported is not None else None}
            for entity, (power, reported) in self._readings.items()
        }
        return {"connections": connections, "history": list(self._history),
                "readings": readings, "store_unreadable": self._store_unreadable}

    @property
    def started(self) -> bool:
        """Entity availability: the loop runs without the add-on, but not before start."""
        return self._active

    def _observe(self, mirror: AuthorityMirror | None) -> bool:
        """Committed Observe on an integration-owned site: the guard only simulates."""
        return (self.coordinator.control.owned() and mirror is not None
                and mirror.mode == MODE_OBSERVE)

    @property
    def simulated(self) -> bool:
        """Observe on an integration-owned site: the shown limit is never latched or saved."""
        return self._simulated

    @property
    def limiting(self) -> bool:
        """Site visibility for ticket 11; raw readings stay internal."""
        return any(s.limiting for s in self.states.values())

    @property
    def allowance_kw(self) -> dict[str, float | None]:
        """Per-connection ceilings for snapshot and diagnostics consumers."""
        return {key: s.allowance_kw for key, s in self.states.items()}

    @property
    def restores_left(self) -> dict[str, int]:
        """Per-connection daily restore budget."""
        return {key: s.restores_left for key, s in self.states.items()}

    def _now(self) -> datetime:
        summary = self.coordinator.summary
        zone_name = summary.household_timezone if summary else None
        zone = dt_util.get_time_zone(zone_name or self.hass.config.time_zone)
        if zone is None:
            zone = dt_util.get_time_zone(self.hass.config.time_zone)
        return dt_util.utcnow().astimezone(zone)

    def _power(self, entity: str | None) -> tuple[float | None, datetime | None]:
        if entity in self._readings:
            return self._readings[entity]
        state = self.hass.states.get(entity) if entity else None
        return self._state_power(state, state.last_reported if state else None)

    @staticmethod
    def _state_power(state: State | None, reported: datetime | None) -> tuple[
        float | None, datetime | None,
    ]:
        if state is None:
            return None, None
        return power_w(state), reported

    async def async_start(self) -> None:
        """Load cuts before subscribing; entry unload can fence a pending load."""
        async with self.lock:
            if self._stopped or self._active:
                return
            now = self._now()
            local = self.coordinator.authority.state
            if self.coordinator.control.owned() and local is not None:
                self._request_epoch = local.epoch
            self.states = {c.id: GuardState(restore_day=now.date(),
                                          dormant_reason="awaiting_reading")
                           for c in self.topology.connections}
            try:
                raw = await self.store.async_load()
                if raw is not None:
                    if not isinstance(raw, dict):
                        raise ValueError("invalid_guard_store")
                    # A topology edit keeps the cuts of connections that still
                    # exist; new ones start fresh and removed ones are dropped.
                    loaded: dict[str, GuardState] = {}
                    for key, value in raw.items():
                        if key not in self.states:
                            continue
                        record = StoredGuard.model_validate(value)
                        if self.coordinator.control.owned():
                            state = self.coordinator.authority.state
                            if (state is None or record.epoch != state.epoch
                                    or record.fingerprint != self._fingerprint(key)):
                                continue
                        loaded[key] = GuardState(
                            cut_kw=record.cut_kw, latched=record.latched,
                            missing_since=record.missing_since, restores_used=record.restores_used,
                            restore_day=date.fromisoformat(record.restore_day), epoch=record.epoch,
                            restored=record.cut_kw is not None, dormant_reason="awaiting_reading",
                            display_only=record.display_only,
                        )
                    self._saved_states = loaded
                    self.states.update(loaded)
            except Exception:
                # Corruption is a fresh, dormant machine until a good reading.
                self._store_unreadable = True
            if self._stopped:
                return
            self._active = True
            ids = list(self._watched())
            self._unsubs = [
                async_track_state_change_event(self.hass, ids, self._changed),
                async_track_state_report_event(self.hass, ids, self._reported),
                async_track_time_interval(self.hass, self._tick, timedelta(seconds=5)),
            ]
            self.entry.async_on_unload(self._cancel_subscriptions)
        await self.async_evaluate()
        if self._active:
            # Entities become available the moment the loop runs, before any change.
            self.coordinator.async_update_listeners()

    def _watched(self) -> set[str]:
        """Every power entity the guard reads: grids, inverter ports and major loads."""
        entities = {c.grid_power_entity for c in self.topology.connections}
        entities.update(i.grid_port_power_entity or i.battery_power_entity
                        for i in self.topology.inverters)
        entities.update(load.power_entity for load in self.topology.major_loads)
        return {entity for entity in entities if entity is not None}

    @callback
    def _changed(self, event: Event[EventStateChangedData]) -> None:
        state = event.data["new_state"]
        self._readings[event.data["entity_id"]] = self._state_power(
            state, state.last_updated if state else None,
        )
        self._schedule()

    @callback
    def _reported(self, event: Event[EventStateReportedData]) -> None:
        self._readings[event.data["entity_id"]] = self._state_power(
            event.data["new_state"], event.data["last_reported"],
        )
        self._schedule()

    @callback
    def _tick(self, now: datetime) -> None:
        self._schedule()

    @callback
    def _schedule(self) -> None:
        if self._active:
            # Capture each event now: queued coroutines must not all see the last
            # state when several reports arrive before the boundary lock is free.
            readings = {entity: self._power(entity) for entity in self._watched()}
            self.entry.async_create_background_task(self.hass, self.async_evaluate(readings),
                                                    "Supply guard reading")

    async def _save(self) -> None:
        owned = self.coordinator.control.owned()
        states = {key: replace(s, display_only=False) if owned and s.display_only else s
                  for key, s in self.states.items()}
        data: dict[str, object] = {
            key: {**_durable(s), "fingerprint": self._fingerprint(key)}
            for key, s in states.items()
        }
        try:
            await self.store.async_save(data)
            persisted = await Store[dict[str, object]](
                self.hass, 1, self.store.key, atomic_writes=True,
            ).async_load()
            if persisted != data:
                self._save_failed = True
            else:
                self._saved_states = states
        except asyncio.CancelledError:
            self._save_failed = True
            raise
        except Exception:
            self._save_failed = True

    def _retain_saved_ceiling(self, key: str, live: GuardState) -> GuardState:
        saved = self._saved_states.get(key)
        if saved is None:
            return live
        display_only = ((live.cut_kw is None or live.display_only)
                        and (saved.cut_kw is None or saved.display_only))
        if saved.cut_kw is not None and (live.cut_kw is None or saved.cut_kw < live.cut_kw):
            live = replace(live, cut_kw=saved.cut_kw, epoch=saved.epoch, restored=True,
                           headroom_since=None)
        if saved.restore_day > live.restore_day:
            live = replace(live, restore_day=saved.restore_day, restores_used=saved.restores_used)
        elif saved.restore_day == live.restore_day:
            live = replace(live, restores_used=max(saved.restores_used, live.restores_used))
        if saved.cut_kw is not None and saved.epoch is not None and not saved.display_only:
            live = replace(live, epoch=saved.epoch)
        return replace(live, latched=live.latched or saved.latched,
                       display_only=live.cut_kw is not None and display_only)

    async def async_evaluate(
        self, readings: dict[str, tuple[float | None, datetime | None]] | None = None,
    ) -> None:
        """Timer and reports share the write boundary, independently of polling."""
        async with self.lock:
            if not self._active:
                return
            now = self._now()

            def read(entity: str | None) -> tuple[float | None, datetime | None]:
                if readings is not None:
                    return readings.get(entity, (None, None)) if entity else (None, None)
                return self._power(entity)

            real_mirror = mirror_from(self.coordinator)
            simulating = self._observe(real_mirror)
            flipped = simulating != self._simulated
            if flipped:
                # Entering or leaving Observe starts every connection clean: the
                # daily restore budget is kept, cuts, latches and epochs are not.
                # The reset itself never triggers a save.
                self._simulated = simulating
                self.states = {
                    key: GuardState(restore_day=old.restore_day,
                                    restores_used=old.restores_used,
                                    dormant_reason="awaiting_reading")
                    for key, old in self.states.items()
                }
            if simulating:
                # The reason is the mode, never the save-failure None.
                mirror = real_mirror
            elif self._save_failed and real_mirror is not None:
                # A failed guard save is a known state that permits no writes:
                # keep the real mirror, marked failed (`writes_not_permitted`).
                mirror = replace(real_mirror, save_failed=True)
            else:
                mirror = real_mirror
            before = self.states.copy()
            requests = await self._requests_locked()
            writes: set[str] = set()
            replay: set[str] = set()
            restores: dict[str, GuardState] = {}
            for connection in self.topology.connections:
                banks = [b for b in self.topology.banks if b.connection_id == connection.id]
                bank_ids = {b.id for b in banks}
                inverters = [i for i in self.topology.inverters if i.bank_id in bank_ids]
                measurements = []
                for inv in inverters:
                    if self.coordinator.control.owned() and inv.transport == "native":
                        reading = self.coordinator.native.reading(inv, "input_33132")
                        point = next(p for p in POINTS if p.address == 33151)
                        value = decode(point, reading.registers, None, frame=True) if (
                            reading is not None and reading.registers is not None) else None
                        power = float(value) if isinstance(value, (int, float)) else None
                        # Same owner-set sign rule as the entity path below.
                        if power is not None and inv.power_sign == "negative_import":
                            power = -power
                        measurements.append(InverterMeasurement(
                            inv.id, power, reading.read_at if reading else None))
                        continue
                    entity = inv.grid_port_power_entity or inv.battery_power_entity
                    if entity:
                        power, reported = read(entity)
                        if power is not None and inv.power_sign == "negative_import":
                            power = -power
                        unadjusted = power
                        if power is not None and not inv.grid_port_power_entity:
                            bank = next(b for b in banks if b.id == inv.bank_id)
                            eta = bank.one_way_charge_efficiency
                            power = power / eta if power >= 0 else power * eta
                        measurements.append(InverterMeasurement(
                            inv.id, power, reported, unadjusted,
                        ))
                loads = [load for load in self.topology.major_loads
                         if load.connection_id == connection.id]

                def running(load: MajorLoad) -> bool:
                    power, reported = read(load.power_entity)
                    return is_running(load, power / 1000 if power is not None else None,
                                      reported, now)

                reserve = major_load_reserve_kw(loads, running)
                lossless_requested = sum(
                    max(0, requests.get(i.id, 0)) * b.nominal_voltage_v / 1000
                    for b in banks for i in inverters if i.bank_id == b.id
                )
                requested = sum(
                    max(0, requests.get(i.id, 0)) * b.nominal_voltage_v
                    / b.one_way_charge_efficiency / 1000
                    for b in banks for i in inverters if i.bank_id == b.id
                )
                power, reported = read(connection.grid_power_entity)
                if self.coordinator.tripwire.observe(connection.id, power, reported, now):
                    # The trip takes control.lock first: never await it under guard.lock.
                    self.coordinator.tripwire.spawn(connection.id, now)
                limit = next(c for c in self.limits.connections if c.id == connection.id)
                key = connection.id
                owned = self.coordinator.control.owned()
                observe_only = self._simulated or not owned or (
                    self.writer is None and not self.owns_connection(key))
                non_writing = observe_only and not self._simulated and self.writer is None
                previous = before[key]
                current = self.states[key]
                if non_writing:
                    # Simulation resets the display machine, not the last saved ceiling.
                    current = self._retain_saved_ceiling(key, current)
                display_only = non_writing and not owned and (
                    current.cut_kw is None or current.display_only)
                state, decision = step(current, GuardInputs(
                    limit_kw=limit.import_kw, requested_kw=requested, reserve_kw=reserve,
                    lossless_requested_kw=lossless_requested,
                    reading=GuardReading(power, reported), measurements=tuple(measurements),
                    mirror=mirror, grid_configured=connection.grid_power_entity is not None,
                    controllable=any(driver_capabilities(i.driver_kind).setpoint_step_a is not None
                                     for i in inverters), household_day=now.date(),
                    observe_only=observe_only,
                    # A cell stop defers a restore and changes nothing else here: the cut,
                    # latch and budget wait as they are until it has ended (#959 D5).
                    restore_allowed=(any(i.id in self.last_requested_a for i in inverters)
                                     and not any(self.native_writer.cell_limited(b.id)
                                                 for b in banks)),
                ), now)
                if non_writing:
                    can_clear = (display_only and not current.latched
                                 and authority_owner(self.entry) == "addon")
                    if not can_clear:
                        state = replace(state, headroom_since=None)
                        if current.cut_kw is not None and (
                            state.cut_kw is None or state.cut_kw > current.cut_kw
                        ):
                            state = replace(state, cut_kw=current.cut_kw, restored=current.restored)
                            decision = replace(decision, allowance_kw=current.cut_kw)
                    # A warn-only tightening doesn't grant replay in the mirror's epoch.
                    if (current.cut_kw is not None and not display_only
                            and current.epoch is not None):
                        state = replace(state, epoch=current.epoch)
                    # step's household-day rollover still applies; observe_only cannot spend.
                    state = replace(state, latched=state.latched or current.latched)
                state = replace(state, display_only=state.cut_kw is not None and display_only)
                if (decision.write and self.writer is None and previous.cut_kw is not None
                        and (state.cut_kw is None or state.cut_kw > previous.cut_kw)):
                    restores[connection.id] = state
                    # Keep the old ceiling and budget durable until the restore verifies.
                    state = replace(state, cut_kw=previous.cut_kw, latched=previous.latched,
                                    restores_used=(previous.restores_used
                                                   if state.restore_day == previous.restore_day
                                                   else 0), headroom_since=None, restored=True)
                self.states[connection.id] = state
                self.decisions[connection.id] = decision
                if decision.write:
                    writes.update(i.id for i in inverters)
                    if before[connection.id].restored:
                        replay.update(i.id for i in inverters)
            if not self._simulated and (restores or any(
                any(getattr(before[key], field) != getattr(state, field)
                    for field in _DURABLE_FIELDS) for key, state in self.states.items()
            )):
                await self._save()
                if self._save_failed:
                    # A failed restore save must not remove the retained ceiling
                    # at the clamp boundary. New cuts are still kept in memory.
                    for key, previous in before.items():
                        current = self.states[key]
                        if key in restores or (previous.cut_kw is not None and (
                            current.cut_kw is None or current.cut_kw > previous.cut_kw
                        )):
                            self.states[key] = replace(current, cut_kw=previous.cut_kw,
                                                       latched=previous.latched,
                                                       display_only=previous.display_only,
                                                       dormant_reason="guard_save_failed")
                    self.decisions = {
                        key: replace(decision, write=False, warn_reason="guard_save_failed")
                        for key, decision in self.decisions.items()
                    }
            if (self.writer is None and self.coordinator.control.owned()
                    and not self._save_failed and mirror is not None):
                for connection in self.topology.connections:
                    member_banks = {b.id for b in self.topology.banks
                                    if b.connection_id == connection.id}
                    selected = {i.id: requests[i.id] for i in self.topology.inverters
                                if i.bank_id in member_banks and i.id in writes
                                and i.id in requests}
                    if not selected or self._save_failed:
                        continue
                    key = connection.id
                    restore = restores.get(key)
                    retained = self.states[key]
                    if restore is not None:
                        # Only this locked transaction may use the proposed allowance.
                        self.states[key] = restore
                    # The guard keeps its own allowance during a cell stop, so there its
                    # writes may only lower: they must not raise a stopped inverter.
                    limited = {i.id for i in self.topology.inverters
                               if self.native_writer.cell_limited(i.bank_id)}
                    try:
                        result = await self.native_writer.async_guard_locked(
                            selected, epoch=mirror.epoch or 0,
                            lower_only=bool(replay.intersection(selected)),
                            cut_only=set(selected).difference(self.last_requested_a) | limited,
                            require_target=restore is not None)
                        failed = result.outcome not in ("applied", "unchanged")
                    except Exception:
                        failed = True
                    except BaseException:
                        if restore is not None:
                            self.states[key] = retained
                        raise
                    if failed:
                        self.decisions[key] = replace(self.decisions[key], write=False,
                                                      warn_reason="guard_write_failed")
                        self.states[key] = replace(retained, restored=True)
                        if restore is None:
                            await self._save()
                    elif restore is not None:
                        try:
                            await self._save()
                        finally:
                            if self._save_failed:
                                self.states[key] = replace(
                                    retained, restores_used=restore.restores_used,
                                    dormant_reason="guard_save_failed")
                                self.decisions[key] = replace(
                                    self.decisions[key], write=False,
                                    warn_reason="guard_save_failed")
            if self.writer is not None and not self._save_failed:
                for inv in self.topology.inverters:
                    requested_a = self.last_requested_a.get(inv.id, 0)
                    if inv.id in writes and requested_a > 0 and self._active:
                        try:
                            await self.writer.async_write_locked(DeviceIntent(
                                inv.id, inv.bank_id, requested_a,
                            ))
                        except Exception:
                            # A writer's exception may contain device data. Keep
                            # the cut; publish only a fixed failure outcome.
                            bank = next(b for b in self.topology.banks if b.id == inv.bank_id)
                            decision = self.decisions[bank.connection_id]
                            self.decisions[bank.connection_id] = replace(
                                decision, write=False, warn_reason="guard_write_failed",
                            )
            local = self.coordinator.authority.state
            self._clear_manual_cut_issues(
                session_ended=local is not None and local.manual_session is None)
            for key, guard_state in self.states.items():
                prior = before.get(key)
                if prior is None:
                    continue
                if prior.cut_kw is not None and guard_state.cut_kw is None:
                    self._history.append({"at": now.isoformat(), "connection_id": key,
                                          "event": "restore",
                                          "allowance_kw": guard_state.allowance_kw})
                if (guard_state.cut_kw is not None
                        and (prior.cut_kw is None or guard_state.cut_kw < prior.cut_kw)):
                    self._history.append({"at": now.isoformat(), "connection_id": key,
                                          "event": "cut", "allowance_kw": guard_state.cut_kw})
                if guard_state.latched and not prior.latched:
                    self._history.append({"at": now.isoformat(), "connection_id": key,
                                          "event": "latch",
                                          "allowance_kw": guard_state.allowance_kw})
            if flipped or any(
                (prior.limiting, prior.allowance_kw, prior.restores_left)
                != (guard_state.limiting, guard_state.allowance_kw, guard_state.restores_left)
                for key, guard_state in self.states.items()
                if (prior := before.get(key)) is not None
            ):
                # Entities and the snapshot follow the guard, never the 30 s poll
                # clock. The heartbeat task is never awaited inside this lock.
                # async_refresh rather than async_request_refresh: the debouncer
                # would only batch a second change, and its cooldown timer must
                # not outlive the loop's own change notifications.
                self.coordinator.async_update_listeners()
                self.entry.async_create_background_task(
                    self.hass, self.coordinator.async_refresh(),
                    "Supply guard heartbeat",
                )

    @callback
    def _cancel_subscriptions(self) -> None:
        # HA also calls this on unload: unsubscribe exactly once even when the
        # platforms fail to unload after our explicit stop.
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    async def async_stop(self) -> None:
        """Fence queued callbacks and finish any in-flight write before return."""
        self._stopped = True
        self._active = False
        self._cancel_subscriptions()
        async with self.lock:
            self._clear_manual_cut_issues(session_ended=True)
            # A stop right after an Observe commit, before any evaluate, saves nothing either.
            if (self.states and not self._simulated
                    and not self._observe(mirror_from(self.coordinator))):
                await self._save()
