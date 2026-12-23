"""Poll the add-on and enforce a session-local liveness deadline independently.

Native authority is local only on integration-owned sites; the legacy mirror
never grants local write permission. Ownership changes through the durable
Observe-only handshake, not a snapshot grant. Unloading fences off replies
from the previous discovery. Apply commands use the verified charge boundary;
the production guard shares that boundary; native holds own protection steps.
Command dispatch and export supervision are provided by their dedicated mixins.
"""

import asyncio
import logging
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import flexibility_events, native_handover, notify_target, wire
from .authority import AuthorityStore
from .authority_control import AuthorityControl
from .authority_store import EventIdentity
from .cell_loop import CellSafety
from .channel import Outcome, PollResult, async_poll
from .command_dispatch import CommandConsumer, CommandDispatch
from .const import DOMAIN
from .native import NativeDevices
from .native_clock import NativeClock
from .native_export_supervision import ExportSupervisor
from .native_fallback_control import NativeFallback
from .native_holds import NativeHolds, NativeTransitionWriter
from .native_power import polled_power
from .native_soc import NativeSoc
from .native_tripwire import ExportTripwire
from .native_write import NativeChargeBoundary
from .ownership import OwnershipStore
from .pack_health import PackHealth
from .pack_trust import PackView
from .topology import Topology, validate_topology
from .transitions import Preconditions, TransitionDecision, return_refused_message
from .wire import Summary, build_snapshot

if TYPE_CHECKING:
    from .guard_loop import SupplyGuardLoop
    from .solcast_coordinator import SolcastCoordinator

_LOGGER = logging.getLogger(__name__)


def power_reading(state: State) -> tuple[float, str] | None:
    """A finite W or kW power state as (value, unit), unconverted; else None."""
    try:
        value = float(state.state)
        unit = state.attributes.get("unit_of_measurement")
        if isfinite(value) and unit in ("W", "kW"):
            return value, unit
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def power_w(state: State) -> float | None:
    """A W or kW power state as signed watts; None unless a finite W/kW number."""
    reading = power_reading(state)
    if reading is None:
        return None
    value, unit = reading
    return value * 1000 if unit == "kW" else value


class SparkCoordinator(CommandDispatch, ExportSupervisor, DataUpdateCoordinator[bool]):
    """Own connection acceptance, fixed outcome records and the deadline timer."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry[Any], release_version: str) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name="ha-spark",
                         update_interval=timedelta(seconds=30))
        self.entry = entry
        # Transition ids offered in the last snapshot built; only these may be acked.
        self.emitted_transitions: frozenset[str] = frozenset()
        # Events whose supervision the owner ended this session (#1034); the durable
        # mark is in the export log, and this one also covers a save that failed.
        self.owner_ended_events: set[EventIdentity] = set()
        self.authority = AuthorityStore(hass, entry.entry_id, self.async_update_listeners)
        self.control = AuthorityControl(entry, self.authority)
        self.ownership = OwnershipStore(
            hass, entry.entry_id, self.authority, lambda: entry.options.get("topology"),
        )
        self.control.owner_source = lambda: (
            self.ownership.verified and not self.ownership.reconcile
            and self.ownership.owner == "integration")
        self.native = NativeDevices(
            hass, entry,
            owned=lambda: self.ownership.verified and self.ownership.owner == "integration",
            # The last accepted overlay report survives add-on liveness loss;
            # local protection must keep working without the add-on. Every new
            # accepted report still rechecks this fence, including a missing block.
            # No age limit, by design: one would disable the supply guard and
            # fallback in the add-on-loss case they exist for. `apply` only
            # arrives from a live add-on (so its summary is fresh), and owner
            # clock sync is an explicit owner action.
            overlay=lambda: self.summary.legacy_overlay if self.summary else None,
            changed=self.async_update_listeners,
        )
        self.clock = NativeClock(self)
        self.soc = NativeSoc(self)
        self.packs = PackView(self)
        self.pack_health = PackHealth(self)
        self.control.preconditions = lambda: Preconditions(
            devices_validated=self._devices_validated(),
            evidence_configured=self.holds.evidence.configured,
            limits_confirmed=self._limits_confirmed(),
            fallback_valid=self.fallback.valid(),
            grid_charge_permitted=self.fallback.grid_charge_permitted(dt_util.utcnow()),
            live_session=(self.connected
                          and self.control.permits_non_protection(dt_util.utcnow())),
            soc_trusted=self.soc.all_trusted, soc_recovered=self.soc.recovered,
        )
        self.solcast: SolcastCoordinator | None = None
        self.guard: SupplyGuardLoop | None = None
        self.writes = NativeChargeBoundary(self)
        self.cells = CellSafety(self)
        self.tripwire = ExportTripwire(self)
        self.holds = NativeHolds(self)
        self.fallback = NativeFallback(self)
        self.native.held_remapped = self.holds.remapped
        self.native.current_polled = self.writes.current_read
        self.control.writer = NativeTransitionWriter(self)
        self.control.manual_resumed = self.writes.async_reverify_windows
        self.control.return_notice = self._return_notice
        self.control.write_barrier = self.writes.async_barrier
        self.release_version = release_version
        self.api_version = max(wire.SUPPORTED_API_VERSIONS)
        self.addon_api_version: int | None = None
        # The api_version both sides used on the last counted heartbeat (#769).
        self.counted_api_version: int | None = None
        self.connected = False
        self.last_counted: datetime | None = None
        # The latest counted summary; entities show it only while connected.
        self.summary: Summary | None = None
        self.last_outcome: Outcome | None = None
        self.last_outcome_at: datetime | None = None
        self._running = True
        self._ended = False
        self._cancel_deadline: Callable[[], None] | None = None
        # Interval ticks run as tracked tasks so unload can end them first.
        self._ticks: set[asyncio.Task[None]] = set()
        self._ticking = True
        # Receiver incarnation is distinct from the add-on's per-boot bearer session.
        # A fresh incarnation makes the add-on drop commands from before HA restarted.
        self.integration_session_id = str(uuid4())
        self.command_consumer: CommandConsumer | None = None
        self._command_fetching = False
        self._command_queued = False

    @property
    def running(self) -> bool:
        """False from the moment unload or shutdown begins; write paths fence on it."""
        return self._running

    def _return_notice(self, decision: TransitionDecision) -> None:
        """Say why a manual session ended in Protect; withdraw that once Optimise is entered."""
        notice = "ha_spark_return_to_optimise"
        if decision.reasons:
            notify_target.async_notice(
                self.hass, self.entry, notification_id=notice, title="ha-spark is in Protect",
                message=return_refused_message(decision.reasons))
        elif decision.state is not None and decision.state.committed_mode == "optimise":
            notify_target.async_dismiss(self.hass, notice)

    def _devices_validated(self) -> bool:
        """Every inverter of the current topology, matched against current probe evidence."""
        topology = validate_topology(self.entry.options.get("topology"))
        return isinstance(topology, Topology) and bool(topology.inverters) and all(
            i.transport == "native" and self.native.write_reason(i) is None
            and polled_power(self.native, i, dt_util.utcnow()) is not None
            for i in topology.inverters
        )

    def _limits_confirmed(self) -> bool:
        topology = validate_topology(self.entry.options.get("topology"))
        return isinstance(topology, Topology) and all(i.confirmed for i in topology.inverters)

    async def async_reprobe(self, inverter_id: str) -> bool:
        """Native admin command seam; authentication belongs to the caller boundary."""
        previous = self.native.identities.get(inverter_id)
        found = await self.native.async_reprobe(inverter_id)
        # A Re-probe that changes the identity invalidates that inverter's bound
        # until a new supervise_export (Q22a): its supervision rows are dropped.
        async with self.control.lock:
            state = self.authority.state
            probe = self.native.probes.get(inverter_id)
            identity = tuple(probe.identity) if probe is not None else None
            # A failed read drops the bound, but is not evidence of a replacement.
            if identity and (inverter_id in self.native.identity_changed
                             or previous is not None and identity != previous
                             or state is not None and any(
                                 row.inverter_id == inverter_id and row.identity != identity
                                 for row in state.export_supervisions)):
                if not self._export_device_changed_locked({inverter_id}):
                    return found
            if state is not None:
                kept = tuple(row for row in state.export_supervisions
                             if row.inverter_id != inverter_id or row.identity == identity)
                if len(kept) != len(state.export_supervisions):
                    await self.authority.async_save(state.model_copy(update={
                        "export_supervisions": kept, "last_changed_at": dt_util.utcnow()}))
                # The identity latch is cleared only by the tick's verified drop.
        return found

    @callback
    def _clear_deadline(self) -> None:
        if self._cancel_deadline is not None:
            self._cancel_deadline()
            self._cancel_deadline = None

    @callback
    def _expire(self, _now: datetime) -> None:
        self._cancel_deadline = None
        self.connected = False
        self.fallback.liveness_lost()
        self.data = False
        self.async_update_listeners()

    def interval_tick(
        self, job: Callable[[datetime], Coroutine[Any, Any, None]], name: str,
    ) -> Callable[[datetime], None]:
        """An interval callback whose runs end with this session, never after it."""

        @callback
        def fire(now: datetime) -> None:
            if not self._ticking:
                return
            task = self.entry.async_create_background_task(self.hass, job(now), name)
            self._ticks.add(task)
            task.add_done_callback(self._ticks.discard)

        return fire

    async def async_stop_ticks(self) -> None:
        """Cancel and await every in-flight tick before unload changes any state.

        A tick that outlives its session would save authority from stale memory
        (#672), and this session's own shutdown would read as add-on loss. A
        save already writing still lands whole (it is shielded).
        """
        self._ticking = False
        tasks = list(self._ticks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks)

    async def async_shutdown(self) -> None:
        """Stop applying results before cancelling timers and scheduled polls."""
        self._running = False
        # Close persistence before this session's own shutdown can read as
        # evidence: a later session owns the same authority and ownership files.
        await self.authority.async_close()
        await self.ownership.async_close()
        self.connected = False
        self._clear_deadline()
        await self.native.async_close()
        await super().async_shutdown()

    @callback
    def async_stop(self) -> None:
        """Fence off replies the moment unloading starts, before platforms go."""
        self._running = False
        self.native.polling = False

    def _solar_forecast(self, api_version: int) -> dict[str, object] | None:
        """The snapshot's forecast field; a failure to build it never blocks the heartbeat."""
        if api_version < 2 or self.solcast is None:
            return None
        try:
            return self.solcast.snapshot_forecast(dt_util.utcnow())
        except Exception:  # noqa: BLE001 - its text may never reach HA's update logging
            # Still configured: the add-on stays native and plans with zero solar.
            return {"status": "stale", "fetched_at": None, "calls_used": 0,
                    "calls_limit": self.solcast.calls_limit, "slots": []}

    def _topology_snapshot(self) -> tuple[dict[str, object], list[dict[str, object]]]:
        """Read stored configuration and source timestamps; never echo invalid state."""
        options = self.entry.options
        if "topology_revision" not in options:
            return {"configured": False}, []
        raw = options.get("topology")
        block = {"configured": True, "revision": options["topology_revision"], "topology": raw}
        topology = validate_topology(raw)
        readings: list[dict[str, object]] = []
        if isinstance(topology, Topology):
            for load in topology.major_loads:
                state = self.hass.states.get(load.power_entity) if load.power_entity else None
                draw = None
                reported = None
                if state is not None:
                    reported = state.last_reported.astimezone(UTC).isoformat()
                    power = power_reading(state)
                    # A major load's draw is never negative; kW passes through unconverted.
                    if power is not None and power[0] >= 0:
                        draw = power[0] / 1000 if power[1] == "W" else power[0]
                readings.append({"id": load.id, "draw_kw": draw, "reported_at": reported})
        return block, readings

    def _guard_snapshot(self) -> dict[str, object] | None:
        """The v3 guard block; a failure to build it never blocks the heartbeat.

        The revision is the topology revision the guard was started with: options
        edits reload the entry, so the two can never disagree. Ids are the
        topology's connection ids, or the add-on drops the whole block.
        """
        guard = self.guard
        if guard is None or not guard.started or not guard.states:
            return None
        try:
            revision = self.entry.options.get("topology_revision")
            if type(revision) is not int or revision < 0:
                return None
            allowances = guard.allowance_kw
            connections: list[dict[str, object]] = []
            for connection in guard.topology.connections:
                allowance = allowances.get(connection.id)
                if allowance is not None and not (isfinite(allowance) and 0 <= allowance <= 60):
                    # Never invented or clamped: an out-of-contract value sends no
                    # block, which the add-on reads as "no guard information".
                    return None
                connections.append({"id": connection.id, "allowance_kw": allowance})
            return {
                # A simulated (Observe) limit writes nothing: never report it as
                # limiting. The v4 block has no simulation marker.
                "limiting": guard.limiting and not guard.simulated,
                "connections": connections,
                "restores_left": min(guard.restores_left.values()),
                "revision": revision,
            }
        except Exception:  # noqa: BLE001 - its text may never reach HA's update logging
            return None

    def _manual_clock(self) -> dict[str, str | None]:
        """The zone and time `until_tomorrow` resolves with; an invalid zone is None."""
        from .owner_services import _manual_time

        try:
            zone = self.control.household_zone()
            return {"household_time_zone": zone.key if zone is not None else None,
                    "manual_until_time": _manual_time(self.entry).strftime("%H:%M")}
        except Exception:  # noqa: BLE001 - a preview field never blocks the heartbeat
            return {}

    def _pack_telemetry_snapshot(self, now: datetime) -> dict[str, object]:
        block: dict[str, object] = {}
        for bank_id, bank in self.packs.banks(now).items():
            packs: dict[str, object] = {}
            for pack in bank.packs:
                reading, read_at = pack.reading, pack.read_at
                packs[pack.pack_id] = {
                    "trust": pack.trust,
                    "reason": pack.reason,
                    "read_at": read_at.isoformat() if read_at is not None else None,
                    "age_s": ((now - read_at).total_seconds()
                              if read_at is not None and read_at <= now else None),
                    "soc_pct": reading.soc if reading is not None else None,
                    "voltage_v": reading.voltage_v if reading is not None else None,
                    "current_a": reading.current_a if reading is not None else None,
                    "max_cell_v": reading.max_cell_v if reading is not None else None,
                    "min_cell_v": reading.min_cell_v if reading is not None else None,
                    "capacity_ah": pack.capacity_ah,
                }
            bank_view = self.soc.bank(bank_id)
            block[bank_id] = {
                "source": self.soc.source_in_use(bank_id),
                "trust": bank_view.trust,
                "reason": bank_view.reason,
                "packs": packs,
            }
        return block

    def _cell_safety_snapshot(self) -> dict[str, object]:
        """The v10 cell safety block (#996 D8): fixed codes, times and checked numbers.

        One entry for every bank in the pack mapping and every bank with a stop, so a
        stop whose mapping is gone is still told. An invalid mapping names no banks, so
        every bank says why it has no check. Only banks in the topology are sent: the
        add-on refuses the whole block for one it doesn't know. An empty block (no bank)
        is omitted by the caller; a failure here drops the block, never the heartbeat.
        """
        topology = validate_topology(self.entry.options.get("topology"))
        known = {b.id for b in topology.banks} if isinstance(topology, Topology) else set()
        mapping = self.packs.mapping
        mapped = {b.bank_id for b in mapping.banks} if mapping is not None else known
        block: dict[str, object] = {}
        for bank_id in sorted((mapped | set(self.cells.stops)) & known):
            status = self.cells.status(bank_id)
            block[bank_id] = {
                "state": status.state,
                "reason": status.reason,
                "since": status.since.isoformat() if status.since is not None else None,
                "end": status.end.isoformat() if status.end is not None else None,
                "pack_id": status.pack_id,
                "cell_v": status.volts,
            }
        return block

    def _ownership_snapshot(self, snapshot: dict[str, object]) -> None:
        """Project local validation without granting hardware permission."""
        version = snapshot["api_version"]
        if not isinstance(version, int) or version < 4:
            return
        owner = self.ownership.owner if self.ownership.verified else "pending_integration"
        snapshot["authority_owner"] = owner
        guard_block = snapshot.get("supply_guard")
        if self.guard is not None and isinstance(guard_block, dict):
            connections = guard_block.get("connections")
            if isinstance(connections, list):
                for connection in connections:
                    if isinstance(connection, dict) and isinstance(connection.get("id"), str):
                        connection["writer"] = self.guard.owns_connection(connection["id"])
        topology = validate_topology(self.entry.options.get("topology"))
        if isinstance(topology, Topology):
            devices: list[dict[str, object]] = []
            for inverter in topology.inverters:
                reason = (self.native.fence_reason(inverter) if inverter.transport == "native"
                          else "unvalidated_identity")
                device: dict[str, object] = {
                    "id": inverter.id, "transport": inverter.transport,
                    "validation": "read_only" if reason else "validated", "capabilities": [],
                }
                if reason:
                    # Preserve the v4 device-reason contract with older add-ons.
                    device["reason"] = ("gateway_not_owned" if reason in (
                        "modbus_hub_conflict", "modbus_hub_unreadable") else reason)
                devices.append(device)
            snapshot["devices"] = devices
        if owner != "integration":
            return
        state = self.authority.state
        if state is None:
            # Omit the required authority block: the add-on drops this snapshot
            # whole. Never invent an identity, epoch or mode for damaged storage.
            snapshot.pop("authority_owner", None)
            return
        transition = state.transition
        snapshot["authority"] = {
            "mode": state.committed_mode if state else "observe",
            "epoch": state.epoch if state else 1,
            "store_identity": str(state.store_id) if state else self.entry.entry_id,
            "transition": ({"target": transition.target, "steps": list(transition.steps),
                            "failing_actions": list(transition.failing_actions)}
                           if transition else None),
            "manual_session": (state.manual_session.model_dump(mode="json")
                               if state and state.manual_session else None),
            "fallback": {"active": state.fallback.active if state else False,
                         "causes": list(state.fallback.causes) if state else []},
            "store_state": ("ok" if state else "save_failed"
                            if self.authority.status == "save_failed" else "unknown"),
        }
        snapshot["holds"] = [{"cause": h.cause, "device_id": h.device.power_switch,
                              "confirmed": h.confirmed,
                              "trusted_end": h.trusted_end.isoformat() if h.trusted_end else None}
                             for h in state.holds]
        evidence = self.holds.evidence.options()
        if evidence is not None and evidence.configured:
            sources = evidence.snapshot()
            for key, result in self.holds.evidence.freshness(dt_util.utcnow()).items():
                source = sources[key]
                if isinstance(source, dict):
                    source.update(validity=result.validity, age_s=result.age_s,
                                  via_sibling=result.via_sibling)
            if version >= 7:
                sources.update(
                    dispatch_grid_invert=evidence.dispatch_grid_invert,
                    ev_liveness_entity=evidence.ev_liveness_entity,
                    dispatch_liveness_entity=evidence.dispatch_liveness_entity,
                )
            snapshot["evidence"] = sources
        snapshot["banks"] = self.soc.snapshot(version)
        if version >= 9:
            try:
                if pack_telemetry := self._pack_telemetry_snapshot(dt_util.utcnow()):
                    snapshot["pack_telemetry"] = pack_telemetry
            except Exception:  # noqa: BLE001 - a display block never blocks the heartbeat
                snapshot.pop("pack_telemetry", None)
        if version >= 10:
            try:
                if cell_safety := self._cell_safety_snapshot():
                    snapshot["cell_safety"] = cell_safety
            except Exception:  # noqa: BLE001 - a display block never blocks the heartbeat
                snapshot.pop("cell_safety", None)
        try:
            options = flexibility_events.stored(
                self.entry.options.get(flexibility_events.OPTION_KEY))
            snapshot["flexibility_events"] = options.model_dump(mode="json", include={
                "export_during_events", "export_enabled_at", "export_ratings_w",
            })
        except Exception:  # noqa: BLE001 - a display block never blocks the heartbeat
            snapshot.pop("flexibility_events", None)
        if isinstance(topology, Topology):
            try:
                entries = self._export_snapshot(state, topology)
                snapshot["export"] = entries
                if version >= 10:
                    # #1040: the supervision's provenance, matched by its id. Below v10
                    # it stays absent; an older add-on refuses unknown fields there.
                    provenance = {str(row.id): row.provenance
                                  for row in state.export_supervisions}
                    for entry in entries:
                        supervision = entry.get("supervision")
                        if isinstance(supervision, dict):
                            row_id = supervision.get("id")
                            if isinstance(row_id, str) and row_id in provenance:
                                supervision["provenance"] = provenance[row_id]
            except Exception:  # noqa: BLE001 - a bad export view never blocks the heartbeat
                self.emitted_transitions = frozenset()
                snapshot.pop("export", None)

    async def _async_update_data(self) -> bool:
        if not self._running or self._ended:
            return self.connected
        if not self.ownership.loaded:
            await self.authority.async_load()
            await self.ownership.async_load()
        if not self.ownership.verified:
            # An unverified pending record must not even request a handover.
            self.connected = False
            self.last_outcome = Outcome.MALFORMED
            self.last_outcome_at = dt_util.utcnow()
            return False
        now = dt_util.utcnow()
        self.soc.observe(now)
        self.packs.observe(now)
        data = self.entry.data
        api_version = self.api_version
        envelope = None
        topology, major_loads = self._topology_snapshot()
        try:
            snapshot = build_snapshot(site_id=data["site_id"],
                                      release_version=self.release_version,
                                      sent_at=dt_util.utcnow(), api_version=api_version,
                                      solar_forecast=self._solar_forecast(api_version),
                                      topology=topology, major_loads=major_loads,
                                      supply_guard=self._guard_snapshot(),
                                      dispatch_handover=native_handover.opted_in(
                                          self.entry.options),
                                      **self._manual_clock())
        except (KeyError, ValueError):
            # Raised text would carry the stored value; HA logs an update's exceptions.
            result = PollResult(Outcome.MALFORMED)
        else:
            session = async_get_clientsession(self.hass)
            url = f"http://{data['host']}:{data['port']}/integration/heartbeat"
            self._ownership_snapshot(snapshot)
            result = await async_poll(session, url=url, token=data["auth_token"], snapshot=snapshot)
            envelope = result.envelope
            if result.outcome is Outcome.VERSION_REFUSED:
                assert envelope is not None and envelope.supported_api_versions is not None
                common = wire.SUPPORTED_API_VERSIONS & envelope.supported_api_versions
                if common:
                    if not self._running or self._ended or self.entry.data is not data:
                        return self.connected
                    api_version = max(common)
                    if api_version < 4:
                        await self.ownership.async_abort("ownership_peer_version")
                    try:
                        snapshot = build_snapshot(site_id=data["site_id"],
                                                  release_version=self.release_version,
                                                  sent_at=dt_util.utcnow(), api_version=api_version,
                                                  solar_forecast=self._solar_forecast(api_version),
                                                  topology=topology, major_loads=major_loads,
                                                  supply_guard=self._guard_snapshot(),
                                                  dispatch_handover=native_handover.opted_in(
                                                      self.entry.options),
                                                  **self._manual_clock())
                    except (KeyError, ValueError):
                        result = PollResult(Outcome.MALFORMED)
                    else:
                        if not self.ownership.verified:
                            # Ownership may have changed while the first attempt was out.
                            result = PollResult(Outcome.MALFORMED)
                        else:
                            self._ownership_snapshot(snapshot)
                            result = await async_poll(
                                session, url=url, token=data["auth_token"], snapshot=snapshot,
                            )
                    envelope = result.envelope or envelope
                if result.outcome is Outcome.VERSION_REFUSED:
                    result = PollResult(Outcome.VERSION_SKEW, envelope=envelope)
        # A new discovery replaces entry.data at once and reloads later: a reply to the old
        # connection data must not count against the new session.
        if not self._running or self._ended or self.entry.data is not data:
            return self.connected
        self.api_version = api_version
        if envelope is not None:
            self.addon_api_version = envelope.api_version
        now = dt_util.utcnow()
        outcome = result.outcome
        summary = result.summary
        if summary is not None:
            if summary.session_id != data["session_id"]:
                outcome = Outcome.SESSION_MISMATCH
            elif summary.loop_tick is None:
                outcome = Outcome.NULL_TICK
            elif summary.loop_tick < now - timedelta(seconds=120):
                outcome = Outcome.STALE_TICK
            elif summary.loop_tick > now + timedelta(seconds=5):
                outcome = Outcome.FUTURE_TICK
        self.last_outcome = outcome
        self.last_outcome_at = now
        self.fallback.observe_outcome(outcome, now)
        if outcome in (Outcome.VERSION_REFUSED, Outcome.VERSION_SKEW):
            self.counted_api_version = None
        if outcome is Outcome.COUNTED:
            # The request's version and the reply's, never one proposed and unanswered.
            self.counted_api_version = (min(api_version, envelope.api_version)
                                        if envelope is not None else None)
            if self.control.owned() and summary is not None:
                await self.control.async_new_session(summary.session_id, now=now)
            ir.async_delete_issue(self.hass, DOMAIN, "api_version_skew")
            self.connected = True
            self.last_counted = now
            self.summary = summary
            if summary is not None:
                await self.ownership.async_advance(summary)
                await self._async_ack_export_transitions(summary.export_acks, now)
            self.native.recheck()
            self.async_commands_pending()
            self._clear_deadline()
            self._cancel_deadline = async_call_later(self.hass, 120, self._expire)
            if (self.solcast is not None and summary is not None
                    and summary.charge_window_start is not None):
                # Even a hung quota store must not delay heartbeat completion.
                self.entry.async_create_background_task(
                    self.hass,
                    self.solcast.async_learn_window_start(summary.charge_window_start),
                    "Solcast charge window",
                )
        elif outcome in {
            Outcome.UNAUTHORIZED, Outcome.SESSION_MISMATCH,
            Outcome.VERSION_SKEW, Outcome.INCOMPATIBLE,
        }:
            self._ended = True
            self.connected = False
            self._clear_deadline()
            if outcome in {Outcome.VERSION_SKEW, Outcome.INCOMPATIBLE}:
                assert envelope is not None
                ir.async_create_issue(
                    self.hass, DOMAIN, "api_version_skew", is_fixable=False,
                    severity=ir.IssueSeverity.ERROR, translation_key="api_version_skew",
                    translation_placeholders={
                        "addon_release": envelope.release_version,
                        "addon_api_version": str(envelope.api_version),
                        "integration_api_version": str(self.api_version),
                        "supported": ", ".join(map(str, sorted(wire.SUPPORTED_API_VERSIONS))),
                        "addon_supported": (
                            ", ".join(map(str, sorted(envelope.supported_api_versions)))
                            if envelope.supported_api_versions is not None else "unknown"
                        ),
                    },
                )
        return self.connected
