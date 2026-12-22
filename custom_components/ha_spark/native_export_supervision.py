"""Event-scoped native export supervision and snapshot projection."""
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from homeassistant.util import dt as dt_util

from . import flexibility_events, native_export_log, notify_target
from .authority_store import EventIdentity, ExportSupervision, GatewayClaim
from .commands import (
    Command,
    CommandResult,
    EndSupervisionPayload,
    ExportNone,
    ExportUntrusted,
    ExportWindow,
    SupervisionPayload,
)
from .native_export import (
    DeviceExportFact,
    bound_refusal,
    claim_from_raw,
    event_from_raw,
    latest_latch,
    latest_record,
    ratings_bound_refusal,
    ratings_refusal,
    record_is_live,
    site_export_limit_w,
    snapshot_event,
)
from .topology import Topology, validate_topology

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .authority import AuthorityStore
    from .authority_control import AuthorityControl
    from .guard_loop import SupplyGuardLoop
    from .native import NativeDevices
    from .native_write import NativeChargeBoundary


class ExportSupervisor:
    """Durable export supervision under the coordinator's control lock."""

    if TYPE_CHECKING:
        entry: ConfigEntry[Any]
        hass: HomeAssistant
        authority: AuthorityStore
        control: AuthorityControl
        native: NativeDevices
        guard: SupplyGuardLoop | None
        writes: NativeChargeBoundary
        emitted_transitions: frozenset[str]
        owner_ended_events: set[EventIdentity]

        async def _async_admin_user(self, payload: Any) -> str | None:
            ...

    def _export_facts(self, topology: Topology) -> dict[str, DeviceExportFact]:
        raw_claims = self.entry.options.get("gateway_claims")
        claims = raw_claims if isinstance(raw_claims, list) else []
        facts: dict[str, DeviceExportFact] = {}
        for inverter in topology.inverters:
            if inverter.transport != "native":
                facts[inverter.id] = DeviceExportFact(False)
                continue
            claim = next((claim_from_raw(raw) for raw in claims
                          if isinstance(raw, dict)
                          and raw.get("host") == inverter.gateway_host
                          and raw.get("port") == inverter.gateway_port
                          and raw.get("unit_id") == inverter.gateway_unit_id), None)
            probe = self.native.probes.get(inverter.id)
            identity = tuple(probe.identity) if probe is not None else None
            if identity is not None and len(identity) != 3:
                identity = None
            facts[inverter.id] = DeviceExportFact(
                validated=self.native.write_reason(inverter) is None,
                identity=identity, claim=claim,
            )
        return facts

    def _topology_and_limits(self) -> tuple[Topology | None, Any]:
        from .topology import effective_limits

        topology = validate_topology(self.entry.options.get("topology"))
        if not isinstance(topology, Topology):
            return None, None
        return topology, effective_limits(topology)

    def export_opt_in_refusal(self, ratings: Mapping[str, float]) -> str | None:
        """Opt-in ratings checked as a manual supervision's are, for every native inverter."""
        topology, limits = self._topology_and_limits()
        guard = self.guard
        if topology is None or limits is None:
            return "limits"
        if guard is not None:
            if not guard.boundary_open:
                return "limits"
            topology, limits = guard.topology, guard.limits
        native = {inverter.id for inverter in topology.inverters
                  if inverter.transport == "native"}
        if not native or set(ratings) != native:
            return "missing_rating"
        return ratings_bound_refusal(ratings, topology, limits, self._export_facts(topology))

    async def async_set_export_during_events(
        self, *, enabled: bool, user_id: str, now: datetime,
    ) -> str | None:
        """Switch the export opt-in for a verified admin; off keeps the ratings."""
        async with self.control.lock:
            current = flexibility_events.stored(
                self.entry.options.get(flexibility_events.OPTION_KEY))
            if enabled:
                reason = self.export_opt_in_refusal(current.export_ratings_w)
                if reason is not None:
                    return reason
            updated = current.model_copy(update={
                "export_during_events": enabled,
                "export_enabled_by": user_id if enabled else None,
                "export_enabled_at": now if enabled else None,
            })
            self.hass.config_entries.async_update_entry(self.entry, options={
                **self.entry.options,
                flexibility_events.OPTION_KEY: updated.model_dump(mode="json"),
            })
            return None

    async def _async_supervise_export(self, command: Command) -> CommandResult:
        async with self.control.lock:
            return await self._async_supervise_export_locked(command)

    async def _async_supervise_export_locked(self, command: Command) -> CommandResult:
        base = CommandResult(session_id=command.session_id, sequence=command.sequence,
                             outcome="refused")
        payload = SupervisionPayload.model_validate(command.payload)
        confirming_user = await self._async_admin_user(payload)
        if confirming_user is None:
            return base.model_copy(update={"reason": "not_admin"})
        if not self.control.owned():
            return base.model_copy(update={"reason": "not_owner"})
        state = self.authority.state
        if state is None:
            return base.model_copy(update={"reason": "authority_unknown"})
        if command.epoch != state.epoch:
            return base.model_copy(update={"reason": "stale_authority"})
        event = event_from_raw(payload.event)
        if event is None:
            return base.model_copy(update={"reason": "invalid_intent"})
        return await self._async_supervise_event_locked(
            command, event, payload.ratings_w, confirming_user, provenance="manual")

    async def _async_supervise_event_locked(
        self, command: Command, event: EventIdentity, ratings: Mapping[str, float],
        confirming_user: str, *, provenance: Literal["manual", "automatic"],
    ) -> CommandResult:
        base = CommandResult(session_id=command.session_id, sequence=command.sequence,
                             outcome="refused")
        if not self.control.owned():
            return base.model_copy(update={"reason": "not_owner"})
        state = self.authority.state
        if state is None:
            return base.model_copy(update={"reason": "authority_unknown"})
        if command.epoch != state.epoch:
            return base.model_copy(update={"reason": "stale_authority"})
        now = dt_util.utcnow()
        if (state.committed_mode != "optimise" or state.manual_session is not None
                or state.fallback.active
                or state.transition is not None and state.transition.target != "optimise"):
            return base.model_copy(update={"reason": "mode"})
        topology, limits = self._topology_and_limits()
        guard = self.guard
        if topology is None or limits is None:
            return base.model_copy(update={"reason": "limits"})
        if guard is not None:
            if not guard.boundary_open:
                return base.model_copy(update={"reason": "limits"})
            topology, limits = guard.topology, guard.limits
        if provenance == "automatic" and set(ratings) & self.native.identity_changed:
            return base.model_copy(update={"reason": "export_bound_unverified"})
        facts = self._export_facts(topology)
        reason = ratings_refusal(event, ratings, topology, limits, facts, now=now)
        if reason is not None:
            return base.model_copy(update={"reason": reason})
        supervision_id = uuid4()
        rows: list[ExportSupervision] = []
        for inverter_id in ratings:
            fact = facts[inverter_id]
            identity = fact.identity
            claim = fact.claim
            if identity is None or len(identity) != 3 or claim is None:
                return base.model_copy(update={"reason": "export_bound_unverified"})
            rows.append(ExportSupervision(
                inverter_id=inverter_id, id=supervision_id, event=event,
                confirming_user_id=confirming_user, epoch=state.epoch,
                ends_at=event.end, rating_w=ratings[inverter_id], provenance=provenance,
                identity=(identity[0], identity[1], identity[2]), claim=claim,
            ))
        # Re-supervising the same event replaces its rows; other events stay.
        kept = tuple(row for row in state.export_supervisions if row.event != event)
        candidate = state.model_copy(update={
            "export_supervisions": kept + tuple(rows), "last_changed_at": now,
        })
        for row in rows:
            candidate = native_export_log.with_append(
                candidate, inverter_id=row.inverter_id, event=event,
                kind="accepted", at=now, source=provenance,
            )
        if not await self.authority.async_save(candidate):
            return base.model_copy(update={"reason": "authority_unknown"})
        return base.model_copy(update={"outcome": "applied", "reason": None,
                                       "epoch": state.epoch})

    async def async_supervise_export_intents(
        self, command: Command, intents: list[ExportNone | ExportUntrusted | ExportWindow],
        *, malformed: bool,
    ) -> None:
        """Supervise unanimous trusted flexibility events, never inside a group lock."""
        async with self.control.lock:
            options = flexibility_events.stored(
                self.entry.options.get(flexibility_events.OPTION_KEY))
            if not options.export_during_events or malformed or not intents:
                return
            if any(isinstance(intent, ExportUntrusted) for intent in intents):
                return
            windows = [intent for intent in intents if isinstance(intent, ExportWindow)]
            event = event_from_raw(windows[0].event.model_dump()) if windows else None
            if windows and (len(windows) != len(intents) or event is None
                            or any(event_from_raw(intent.event.model_dump()) != event
                                   for intent in windows)):
                return
            state = self.authority.state
            if (not self.control.owned() or state is None or command.epoch != state.epoch):
                return
            # A first probe after restart has no previous in-memory identity.
            identities = self.native.identities
            changed = {row.inverter_id for row in state.export_supervisions
                       if row.inverter_id in options.export_ratings_w
                       and identities.get(row.inverter_id)
                       and identities[row.inverter_id] != row.identity}
            if changed:
                self._export_device_changed_locked(changed)
                return  # Keep durable evidence until the stale-bound pass saves its drop.
            # Manual supervision belongs to the owner, not the opt-in reconciler.
            if any(row.provenance == "manual" for row in state.export_supervisions):
                return
            tripped = event is not None and (
                any(row.event == event for row in state.stop_latches)
                or any(row.event == event and row.kind == "tripped"
                       for row in state.export_transitions))
            # A changed device cannot inherit consent; a trip still retires its peers.
            if not tripped and set(options.export_ratings_w) & self.native.identity_changed:
                return
            # A trusted none ends only the inverters it names; others keep their rows.
            named = {intent.inverter_id for intent in intents}
            dropped = tuple(row for row in state.export_supervisions
                            if row.provenance == "automatic" and (row.event != event or tripped)
                            and (event is not None or row.inverter_id in named))
            if dropped:
                kept = tuple(row for row in state.export_supervisions if row not in dropped)
                if not await self.authority.async_save(state.model_copy(update={
                        "export_supervisions": kept, "last_changed_at": dt_util.utcnow()})):
                    return
                cleared = True
                for inverter_id in dict.fromkeys(row.inverter_id for row in dropped):
                    clear_result = await self.writes.async_clear_export(
                        inverter_id, epoch=state.epoch)
                    cleared = cleared and clear_result.outcome in ("applied", "unchanged")
                if not cleared:
                    if tripped and event is not None:
                        await self._async_export_refusal_locked(
                            event, options.export_ratings_w, "tripped", dt_util.utcnow())
                    return
                state = self.authority.state
                if state is None:
                    return
            now = dt_util.utcnow()
            if event is None or event.end <= now:
                return
            if not tripped and (event in self.owner_ended_events or
                                native_export_log.owner_ended(state.export_transitions, event)):
                return  # The owner ended this event: only they can supervise it again.
            if not tripped and any(row.event == event for row in state.export_supervisions):
                return
            reason = "tripped" if tripped else None
            if reason is None:
                for inverter_id in options.export_ratings_w:
                    record = latest_record(state.export_records, inverter_id)
                    if (record is not None and record.state != "cleared"
                            and record.event != event):
                        return  # The group pass owns retrying the zero-confirmed clear.
                user_id = options.export_enabled_by
                user = (await self.hass.auth.async_get_user(user_id)
                        if user_id is not None and user_id != "cli" else None)
                if event.end <= dt_util.utcnow():
                    return
                if user is None or not user.is_admin or user.system_generated:
                    reason = "not_admin"
                else:
                    assert user_id is not None
                    result = await self._async_supervise_event_locked(
                        command, event, options.export_ratings_w, user_id,
                        provenance="automatic")
                    if result.outcome == "applied" or result.reason == "authority_unknown":
                        return  # A failed save has no log or notice effects either.
                    reason = result.reason
            if reason is not None:
                await self._async_export_refusal_locked(
                    event, options.export_ratings_w, reason, dt_util.utcnow())

    async def _async_export_refusal_locked(
        self, event: EventIdentity, ratings: Mapping[str, float], reason: str, now: datetime,
    ) -> None:
        state = self.authority.state
        if state is None or event.end <= dt_util.utcnow():
            return
        already = any(row.kind == "refused" and row.event == event and row.reason == reason
                      for row in state.export_transitions)
        candidate = state
        for inverter_id in ratings:
            candidate = native_export_log.with_append(
                candidate, inverter_id=inverter_id, event=event, kind="refused",
                reason=reason, at=now, source="automatic")
        if (candidate is state or not await self.authority.async_save(candidate) or already
                or event.end <= dt_util.utcnow()):
            return
        start, end = event.start.astimezone(UTC).isoformat(), event.end.astimezone(UTC).isoformat()
        key = f"{self.entry.entry_id}:export:{event.direction}:{start}:{end}:{reason}"
        notify_target.async_notice(
            self.hass, self.entry, notification_id=str(uuid5(NAMESPACE_URL, key)),
            title="ha-spark export", message=f"Export event {start} to {end}: {reason}.")

    async def _async_end_supervision(self, command: Command) -> CommandResult:
        async with self.control.lock:
            return await self._async_end_supervision_locked(command)

    async def _async_end_supervision_locked(self, command: Command) -> CommandResult:
        base = CommandResult(session_id=command.session_id, sequence=command.sequence,
                             outcome="refused")
        payload = EndSupervisionPayload.model_validate(command.payload)
        if await self._async_admin_user(payload) is None:
            return base.model_copy(update={"reason": "not_admin"})
        if not self.control.owned():
            return base.model_copy(update={"reason": "not_owner"})
        state = self.authority.state
        if state is None:
            return base.model_copy(update={"reason": "authority_unknown"})
        if command.epoch != state.epoch:
            return base.model_copy(update={"reason": "stale_authority"})
        try:
            supervision_id = UUID(payload.supervision_id)
        except ValueError:
            return base.model_copy(update={"reason": "invalid_intent"})
        dropped = tuple(row for row in state.export_supervisions
                        if row.id == supervision_id)
        kept = tuple(row for row in state.export_supervisions
                     if row.id != supervision_id)
        if not dropped:
            return base.model_copy(update={"reason": "invalid_intent"})
        now = dt_util.utcnow()
        event = dropped[0].event
        # In memory first: a failed save must not let the opt-in take the event up again.
        self.owner_ended_events.add(event)
        candidate = state.model_copy(update={
            "export_supervisions": kept, "last_changed_at": now,
        })
        for inverter_id in dict.fromkeys(row.inverter_id for row in dropped):
            candidate = native_export_log.with_append(
                candidate, inverter_id=inverter_id, event=event, kind="refused",
                reason=native_export_log.OWNER_ENDED, at=now)
        if not await self.authority.async_save(candidate):
            return base.model_copy(update={"reason": "authority_unknown"})
        # Authority to export ended with that save; the clear is a separate
        # cleanup obligation whose failure keeps its records for the tick.
        cleared = True
        for inverter_id in dict.fromkeys(row.inverter_id for row in dropped):
            result = await self.writes.async_clear_export(
                inverter_id, epoch=state.epoch)
            cleared = cleared and result.outcome in ("applied", "unchanged")
        return base.model_copy(update={
            "outcome": "applied" if cleared else "unverified",
            "reason": None if cleared else None, "epoch": state.epoch,
        })

    async def async_expire_supervisions(self, now: datetime) -> None:
        """End event-scoped supervisions; the cleanup obligation is separate."""
        async with self.control.lock:
            state = self.authority.state
            if state is None:
                return
            pruned = native_export_log.with_pruned(state, now)
            if pruned is not state:
                if not await self.authority.async_save(pruned):
                    return
                state = self.authority.state
                if state is None:
                    return
            kept = tuple(row for row in state.export_supervisions if row.ends_at > now)
            # A stop latch lasts to its window end and no longer.
            latches = tuple(row for row in state.stop_latches if row.window_end > now)
            if (len(kept) == len(state.export_supervisions)
                    and len(latches) == len(state.stop_latches)):
                return
            await self.authority.async_save(state.model_copy(update={
                "export_supervisions": kept, "stop_latches": latches,
                "last_changed_at": now,
            }))

    async def async_abort_held_exports(self, now: datetime) -> None:
        """Log ``aborted`` for each held event that started without a verified arm.

        Log only (#406): it never writes a device, grants arming or changes a record.
        Setup runs it once before any heartbeat can acknowledge and prune the hold.
        """
        async with self.control.lock:
            state = self.authority.state
            if state is None:
                return
            candidate = state
            for inverter_id, event in native_export_log.held_at_start(
                    state.export_transitions, now):
                record = latest_record(candidate.export_records, inverter_id)
                if (record is not None and record.event == event
                        and record.state in ("armed", "active", "preserved")):
                    continue  # re-armed and verified after the hold
                candidate = native_export_log.with_append(
                    candidate, inverter_id=inverter_id, event=event, kind="aborted",
                    at=now, reason="unverified",
                    cleared=record is None or record.state == "cleared")
            if candidate is not state:
                await self.authority.async_save(candidate)

    async def _async_ack_export_transitions(
        self, acks: tuple[str, ...] | None, now: datetime,
    ) -> None:
        """Acknowledged ids hide/prune rows; they never change control state."""
        if not acks:
            return
        async with self.control.lock:
            state = self.authority.state
            if state is None:
                return
            emitted = [ack for ack in acks if ack in self.emitted_transitions]
            candidate = native_export_log.with_acks(state, emitted, now)
            if candidate is not state:
                await self.authority.async_save(candidate)

    async def async_retry_export_records(self, now: datetime) -> None:
        """Retry every non-live, non-cleared record in any owned non-Observe mode.

        The restart re-verification also runs here first, so a record loaded while
        the device was still unvalidated is never kept from the record alone. A
        fallback entry's own cancel is retried with the transition policy; every
        other cleanup only ever writes a discharge-half zero.
        """
        async with self.control.lock:
            state = self.authority.state
            if (state is None or state.committed_mode == "observe"
                    or not self.control.owned()
                    or state.transition is not None
                    and "cancel_export" in state.transition.steps):
                return
            fallback = state.fallback.active
        await self.writes.async_reconcile_pending(now)
        async with self.control.lock:
            state = self.authority.state
            if (state is None or state.committed_mode == "observe"
                    or not self.control.owned() or state.fallback.active != fallback
                    or state.transition is not None
                    and "cancel_export" in state.transition.steps):
                return
            for inverter in self.native.inverters.values():
                state = self.authority.state
                if state is None:
                    return
                record = latest_record(state.export_records, inverter.id)
                if record is None or record.state == "cleared":
                    continue
                if record_is_live(
                        record, now=now, epoch=state.epoch, store_id=state.store_id,
                        supervisions=state.export_supervisions,
                        stop_latches=state.stop_latches,
                        fallback_active=state.fallback.active):
                    continue
                if state.fallback.active:
                    await self.writes.async_cancel_export(inverter.id, epoch=state.epoch)
                else:
                    await self.writes.async_clear_export(
                        inverter.id, epoch=state.epoch, cleanup=True)

    def _export_device_changed_locked(self, affected: set[str]) -> bool:
        """Revoke rated-device consent before discarding durable identity evidence."""
        opt_in = flexibility_events.stored(
            self.entry.options.get(flexibility_events.OPTION_KEY))
        affected = affected & set(opt_in.export_ratings_w)
        if not affected:
            return True
        self.native.identity_changed |= affected
        if not opt_in.export_during_events:
            return True
        self.hass.config_entries.async_update_entry(self.entry, options={
            **self.entry.options,
            flexibility_events.OPTION_KEY: flexibility_events.switched_off(
                self.entry.options.get(flexibility_events.OPTION_KEY)),
        })
        if flexibility_events.stored(self.entry.options.get(
                flexibility_events.OPTION_KEY)).export_during_events:
            return False
        notify_target.async_notice(
            self.hass, self.entry,
            notification_id=str(uuid5(NAMESPACE_URL,
                f"{self.entry.entry_id}:export:device_changed")),
            title="ha-spark export",
            message="Export during events was switched off because an inverter's "
                    "identity or gateway claim changed.")
        return True

    async def async_drop_stale_bounds(
        self, *, claims: object = None, now: datetime | None = None,
        proposed_topology: object = None,
    ) -> bool:
        """Drop supervision rows whose identity or claim can no longer hold (W9-2).

        A re-probe that changed an inverter's identity, or a gateway claim edit,
        ends that inverter's bound. Rows are dropped under the authority lock and
        the in-memory identity latch is cleared only once the save verified.
        """
        changed = set(self.native.identity_changed)
        topology = validate_topology(proposed_topology if proposed_topology is not None
                                     else self.entry.options.get("topology"))
        raw_claims = claims if claims is not None else self.entry.options.get("gateway_claims")
        current: dict[str, GatewayClaim | None] = {}
        if isinstance(topology, Topology):
            for inverter in topology.inverters:
                claim = next((claim_from_raw(raw) for raw in (
                    raw_claims if isinstance(raw_claims, list) else [])
                    if isinstance(raw, dict)
                    and raw.get("host") == inverter.gateway_host
                    and raw.get("port") == inverter.gateway_port
                    and raw.get("unit_id") == inverter.gateway_unit_id), None)
                current[inverter.id] = claim
        async with self.control.lock:
            affected = set(changed)
            if claims is not None:
                affected |= flexibility_events.changed_rated_claims(
                    self.entry.options, claims, proposed_topology=proposed_topology)
            state = self.authority.state
            identities = self.native.identities
            if state is not None:
                affected |= {row.inverter_id for row in state.export_supervisions
                             if (bool(identities.get(row.inverter_id))
                                 and identities[row.inverter_id] != row.identity)
                             or row.inverter_id in current
                             and current[row.inverter_id] != row.claim}
            if not self._export_device_changed_locked(affected):
                return False
            changed |= affected
            if state is None:
                return False
            kept = tuple(row for row in state.export_supervisions
                         if row.inverter_id not in changed
                         and identities.get(row.inverter_id, row.identity) == row.identity
                         and (row.inverter_id not in current
                              or current[row.inverter_id] == row.claim))
            if len(kept) == len(state.export_supervisions):
                self.native.identity_changed -= changed
                return True
            saved = await self.authority.async_save(state.model_copy(update={
                "export_supervisions": kept,
                "last_changed_at": now or dt_util.utcnow()}))
            if saved:
                self.native.identity_changed -= changed
            return saved

    def _export_snapshot(self, state: Any, topology: Topology) -> list[dict[str, object]]:
        from .topology import effective_limits

        limits = effective_limits(topology)
        facts = self._export_facts(topology)
        banks = {bank.id: bank for bank in topology.banks}
        years = state.export_supervisions
        entries: list[dict[str, object]] = []
        emitted: set[str] = set()
        for inverter in topology.inverters:
            if inverter.transport != "native":
                continue
            record = latest_record(state.export_records, inverter.id)
            supervision = (next((row for row in reversed(years)
                                 if row.inverter_id == inverter.id
                                 and record is not None and row.event == record.event), None)
                           or next((row for row in reversed(years)
                                    if row.inverter_id == inverter.id), None))
            bound = None
            if supervision is not None:
                fact = facts.get(inverter.id, DeviceExportFact(False))
                connection_id = banks[inverter.bank_id].connection_id
                limit_w = site_export_limit_w(topology, limits, connection_id)
                total_w = sum(row.rating_w for row in years if row.event == supervision.event
                              and banks[next(i.bank_id for i in topology.inverters
                                             if i.id == row.inverter_id)].connection_id
                              == connection_id)
                reason = bound_refusal(supervision, fact, site_limit_w=limit_w,
                                       connection_sum_w=total_w)
                bound = {"watts": supervision.rating_w,
                         "validated": reason is None, "reason": reason}
            latch = latest_latch(state.stop_latches, inverter.id)
            transitions = [
                {"id": str(row.id), "kind": row.kind,
                 "event": snapshot_event(row.event),
                 "at": row.at.isoformat(),
                 "reason": row.reason, "cleared": row.cleared}
                for row in native_export_log.visible(state.export_transitions, inverter.id)
            ]
            emitted.update(str(row["id"]) for row in transitions)
            entries.append({
                "inverter_id": inverter.id,
                "bound": bound,
                "supervision": ({
                    "id": str(supervision.id), "event": snapshot_event(supervision.event),
                    "user_id": supervision.confirming_user_id,
                    "epoch": supervision.epoch,
                    "ends_at": supervision.ends_at.isoformat(),
                } if supervision is not None else None),
                "record": ({
                    "event": snapshot_event(record.event),
                    "window": {"start": record.window.start.isoformat(),
                               "end": record.window.end.isoformat()},
                    "store_identity": str(record.store_id), "epoch": record.epoch,
                    "supervision_id": str(record.supervision_id), "state": record.state,
                    "last_reconcile_at": record.last_reconcile_at.isoformat(),
                    "stop_reason": record.stop_reason,
                    "cleanup_verified": record.cleanup_verified,
                } if record is not None else None),
                "stop_latch": ({
                    "event": snapshot_event(latch.event),
                    "window_end": latch.window_end.isoformat(), "epoch": latch.epoch,
                } if latch is not None else None),
                "transitions": transitions,
            })
        self.emitted_transitions = frozenset(emitted)
        return entries
