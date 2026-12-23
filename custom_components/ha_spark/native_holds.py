"""Durable native protection ownership, release transactions and transition steps.

Requests are verified on disk before Off. Only a verified owned hold can write
On, after restoration reads under guard.lock then native.lock. Shutdown never
releases; an explicit removal additionally needs fresh clear evidence.

A hold handed over to a purchase window (#769) leaves its switch On only while
that window is live (``native_handover``), and takes it back before any Slot 2
change; a failed take-back retries every tick behind a repair and a notice.

During a cell stop (#959) On waits for a verified 0 A; a move to Observe that can't
have it leaves the switch Off.
"""
import asyncio
from collections.abc import Iterable
from datetime import datetime
from typing import TYPE_CHECKING, Literal
from uuid import NAMESPACE_URL, uuid5

from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from . import native_handover, notify_target
from .authority_store import AuthorityState, HoldRecord
from .const import DOMAIN
from .native_evidence import EvidenceRead, NativeEvidence
from .native_hold import (
    DEGRADED_AFTER,
    RELEASE_BACKOFF,
    RELEASE_BACKOFF_AFTER,
    REPEAT_AFTER,
    advance_ev,
    hold_device,
    hold_identity_valid,
    remapped,
)
from .native_power import async_write_power_locked, decode_power, polled_power
from .solis_frames import FRAMES, Reading
from .solis_transport import valid_words
from .topology import Inverter, Topology, validate_topology

if TYPE_CHECKING:
    from .coordinator import SparkCoordinator

# The frames the overnight exclusion reads: Slot 1 times and battery power.
EXCLUSION_FRAMES = tuple(f for f in FRAMES if f.key in ("holding_43141", "input_33132"))
# The resident window's own freshness limit in native_evidence._window.
EXCLUSION_MAX_AGE_S = 60


class NativeHolds:
    def __init__(self, coordinator: "SparkCoordinator") -> None:
        self.coordinator = coordinator
        self.evidence = NativeEvidence(coordinator)
        self.lock = asyncio.Lock()
        self.backoff: dict[str, tuple[int, datetime]] = {}
        self.notices: dict[str, tuple[datetime, bool]] = {}
        # Memory only (ADR-0016): the latest corroborated add-on window end per
        # inverter. While it runs, the entity's empty list cannot release the
        # dispatch hold; a restart forgets it and the entity decides again.
        self.addon_backed: dict[str, datetime] = {}

    def topology(self) -> Topology | None:
        topology = validate_topology(self.coordinator.entry.options.get("topology"))
        return topology if isinstance(topology, Topology) else None

    def remapped(self) -> bool:
        state = self.coordinator.authority.state
        return state is not None and any(remapped(h.device, self.topology()) for h in state.holds)

    def _refusal(self, inverter: Inverter, state: AuthorityState, *, release: bool) -> str | None:
        c = self.coordinator
        current = c.authority.state
        if current is None:
            return "authority_unknown"
        if current.epoch != state.epoch or current.store_id != state.store_id:
            return "stale_authority"
        if not c.control.owned():
            return "not_owner"
        if self.remapped():
            return "held_identity_remapped"
        if not c.running or not c.native.polling or c.native.closed:
            return "not_available"
        reason = c.native.write_reason(inverter)
        if reason is not None:
            return reason
        if current.committed_mode not in ("protect", "optimise"):
            return "mode"
        manual = current.manual_session
        if not release and (manual is not None and not manual.keep_protection or
                            current.transition is not None
                            and current.transition.target == "observe"):
            return "mode"
        return None

    def handover_refusal(self, inverter: Inverter, state: AuthorityState) -> str | None:
        return self._refusal(inverter, state, release=False)

    async def _save(self, records: tuple[HoldRecord, ...], expected: AuthorityState) -> bool:
        c = self.coordinator
        state = c.authority.state
        if (state is None or state.epoch != expected.epoch or state.store_id != expected.store_id
                or not c.control.owned()):
            return False
        return records == state.holds or await c.authority.async_save(
            state.model_copy(update={"holds": records}))

    async def _replace(self, inverter: Inverter, records: tuple[HoldRecord, ...],
                       expected: AuthorityState) -> bool:
        state = self.coordinator.authority.state
        return state is not None and await self._save(tuple(
            h for h in state.holds if h.device != hold_device(inverter)) + records, expected)

    def _notice(self, key: str, now: datetime, message: str) -> None:
        """Fixed text and opaque ids only; one update after thirty minutes."""
        previous = self.notices.get(key)
        if previous is not None and (previous[1] or now - previous[0] < REPEAT_AFTER):
            return
        self.notices[key] = (previous[0] if previous else now, previous is not None)
        identifier = str(uuid5(NAMESPACE_URL, f"{self.coordinator.entry.entry_id}:{key}"))
        notify_target.async_notice(
            self.coordinator.hass, self.coordinator.entry,
            notification_id=f"ha_spark_hold_{identifier}",
            title="ha-spark protection", message=message)

    async def _async_notice(self, inverter: Inverter, state: AuthorityState, now: datetime,
                            kind: Literal["apply", "degraded", "release"], message: str) -> None:
        current = self.coordinator.authority.state
        if current is None:
            return
        records = tuple(h for h in current.holds if h.device == hold_device(inverter))
        at_key, repeated_key = f"{kind}_notice_at", f"{kind}_notice_repeated"
        sent = [getattr(h, at_key) for h in records if getattr(h, at_key) is not None]
        at = min(sent) if sent else None
        if at is not None and (now - at < REPEAT_AFTER
                              or any(getattr(h, repeated_key) for h in records)):
            return
        changes = {at_key: at or now, repeated_key: at is not None}
        if kind == "degraded":
            changes["degraded_notified"] = True
        elif kind == "release":
            changes["release_refused_notified"] = True
        if records and not await self._replace(inverter, tuple(
                h.model_copy(update=changes) for h in records), state):
            return
        self._notice(kind + ":" + inverter.id, now, message)

    def _clear_notice(self, key: str) -> None:
        self.notices.pop(key, None)
        identifier = str(uuid5(NAMESPACE_URL, f"{self.coordinator.entry.entry_id}:{key}"))
        notify_target.async_dismiss(self.coordinator.hass, f"ha_spark_hold_{identifier}")

    def _reclaim_issue_id(self, inverter: Inverter) -> str:
        key = uuid5(NAMESPACE_URL, f"{self.coordinator.entry.entry_id}:{inverter.id}")
        return f"hold_reclaim_failed_{key}"

    def record_taken_back(self, inverter: Inverter) -> None:
        """Off verified: the handover is over and its window is never handed over again."""
        writes = self.coordinator.writes
        handover = writes.handovers.pop(inverter.id, None)
        writes.off_owed.discard(inverter.id)
        if handover is not None:
            now = dt_util.utcnow()
            writes.reclaimed[inverter.id] = {
                end for end in writes.reclaimed.get(inverter.id, set()) if end > now
            } | {native_handover.minute(handover.end)}
        ir.async_delete_issue(self.coordinator.hass, DOMAIN, self._reclaim_issue_id(inverter))

    def _drop_handover(self, inverter: Inverter) -> None:
        """No hold of ours is left: the handover and any take-back owed or repair end."""
        self.coordinator.writes.handovers.pop(inverter.id, None)
        self.coordinator.writes.off_owed.discard(inverter.id)
        ir.async_delete_issue(self.coordinator.hass, DOMAIN, self._reclaim_issue_id(inverter))

    def _take_back_failed(self, inverter: Inverter) -> None:
        # shortcut: in memory only, a restart drops the repair; the hold's own notice remains.
        if inverter.id in self.coordinator.writes.handovers:
            # Owed until an Off is verified: no later check may call the handover live.
            self.coordinator.writes.off_owed.add(inverter.id)
            ir.async_create_issue(
                self.coordinator.hass, DOMAIN, self._reclaim_issue_id(inverter),
                is_fixable=False, severity=ir.IssueSeverity.ERROR,
                translation_key="hold_reclaim_failed",
                data={"entry_id": self.coordinator.entry.entry_id, "inverter_id": inverter.id})

    async def async_take_back_locked(self, inverter: Inverter, mismatches: set[str]) -> bool:
        """Before a change that ends a handover's protection: Off first.

        The caller holds native.lock. Writes the switch only, under the hold's own
        refusal (never toward Observe or in manual control without protection).
        False only when that Off failed while the hold still stands.
        """
        c = self.coordinator
        state = c.authority.state
        if inverter.id not in c.writes.handovers:
            return True
        if state is None or not any(h.device == hold_device(inverter) and h.owned
                                    for h in state.holds):
            # Released (or unknown): no hold of ours is left to take the switch back for.
            self._drop_handover(inverter)
            return True
        result = await async_write_power_locked(c.native, inverter, "off", recheck=lambda:
            self._refusal(inverter, state, release=False))
        if result.mismatch:
            mismatches.add(inverter.id)
        if result.outcome in ("applied", "unchanged"):
            self.record_taken_back(inverter)
            return True
        if result.outcome == "refused":
            return True
        self._take_back_failed(inverter)
        return False

    def _clear_notices(self, inverter: Inverter) -> None:
        for kind in ("apply", "degraded", "release"):
            self._clear_notice(kind + ":" + inverter.id)

    async def async_reconcile(self, now: datetime) -> bool:
        """Serialize whole-record saves with transitions and new add-on sessions."""
        async with self.coordinator.control.lock:
            now = max(now, dt_util.utcnow())
            return await self.async_reconcile_held(now)

    async def async_reconcile_held(self, now: datetime) -> bool:
        """One evaluator; the caller holds the authority controller lock."""
        async with self.lock:
            c = self.coordinator
            state = c.authority.state
            if state is None or not c.control.owned() or state.committed_mode == "observe":
                return False
            if state.manual_session is not None and not state.manual_session.keep_protection:
                return True
            if self.remapped():
                records = tuple(h.model_copy(update={"remap_notified": True})
                                if remapped(h.device, self.topology()) else h for h in state.holds)
                if (await self._save(records, state)
                        and any(not h.remap_notified for h in state.holds)):
                    self._notice("remap", now, "Held control mapping changed; the original hold is "
                                 "retained. Move to Observe before using the replacement mapping.")
                return False
            self._clear_notice("remap")
            # The overnight exclusion needs the resident window and battery
            # direction from this connection; after a reconnect the poll may
            # not have re-read them yet, so read them now (#981). A failed
            # read stays unknown, which still holds.
            for inverter in c.native.inverters.values():
                await c.native.async_refresh(inverter, EXCLUSION_FRAMES, now, EXCLUSION_MAX_AGE_S)
            # A re-read is stamped when it completes, after this tick's start; judged
            # at the start it would look future-dated, so not fresh. A later `now`
            # only ages every other reading: freshness is a maximum age.
            now = max(now, dt_util.utcnow())
            evidence = self.evidence.read(now)
            success = True
            for inverter in c.native.inverters.values():
                if not hold_identity_valid(inverter):
                    self._notice("apply:" + inverter.id, now,
                                 "A protection hold cannot represent the configured "
                                 "gateway identity.")
                    success = False
                    continue
                try:
                    verified = await self._reconcile(inverter, state, now, evidence)
                    current = c.authority.state
                    needed = (evidence.charging is True
                        or any(w.start <= now < w.end for w in evidence.dispatches)
                        or current is not None and any(
                            h.device == hold_device(inverter) and h.owned and h.confirmed
                            and not h.pending_release and (h.cause == "ev"
                                or h.trusted_end is not None and now < h.trusted_end)
                            for h in current.holds))
                    if not verified and needed:
                        await self._async_notice(inverter, state, now, "apply",
                                                 "A protection hold could not be applied.")
                    success = verified and success
                except Exception:
                    # Fixed outcome; one bad inverter never skips protection on peers.
                    await self._async_notice(inverter, state, now, "apply",
                                             "A protection hold could not be applied.")
                    success = False
            return success

    def _backed_end(self, inverter: Inverter, now: datetime, evidence: EvidenceRead,
                    records: Iterable[HoldRecord]) -> datetime | None:
        """The end a corroborated add-on window backs this inverter's dispatch hold to.

        Only an existing dispatch hold is backed, and only to the latest active
        corroborated window's end; the entry expires there and on a restart.
        """
        if not any(h.cause == "dispatch" for h in records):
            self.addon_backed.pop(inverter.id, None)
            return None
        ends = [w.end for w in evidence.corroborated if w.start <= now < w.end]
        if ends:
            self.addon_backed[inverter.id] = max(
                [*ends, self.addon_backed.get(inverter.id, ends[0])])
        backed = self.addon_backed.get(inverter.id)
        if backed is not None and now >= backed:
            del self.addon_backed[inverter.id]
            backed = None
        return backed

    async def _reconcile(self, inverter: Inverter, expected: AuthorityState, now: datetime,
                         evidence: EvidenceRead) -> bool:
        # Read each pass from one shared evidence observation, not one per inverter.
        c = self.coordinator
        state = c.authority.state
        if state is None:
            return False
        records = tuple(h for h in state.holds if h.device == hold_device(inverter))
        dispatch_end = max((w.end for w in evidence.dispatches if w.start <= now < w.end),
                           default=None)
        backed = self._backed_end(inverter, now, evidence, records)
        updated: list[HoldRecord] = []
        for h in records:
            h = h.model_copy(update={"remap_notified": False})
            if h.cause == "ev":
                h = advance_ev(h, evidence.charging, evidence.ev_report)
            elif dispatch_end is not None or backed is not None:
                # A backed hold lasts at least to its add-on window's end; the
                # entity may still correct its own end within that.
                ends = [e for e in (dispatch_end, backed) if e is not None]
                if not evidence.dispatch_trusted and h.trusted_end is not None:
                    # Untrusted entity: add-on windows only extend, never
                    # shorten, the last trusted end (ADR-0016).
                    ends.append(h.trusted_end)
                end = max(ends)
                h = h.model_copy(update={"pending_release": False, "trusted_end": end})
            else:
                # Unknown evidence re-arms an unfinished release until the last trusted end.
                h = h.model_copy(update={"pending_release": evidence.dispatch_trusted or (
                    h.trusted_end is not None and now >= h.trusted_end)})
            # A sibling vouches for liveness, not for this hold's own status:
            # a quiet own report still raises the degraded notice (#679).
            fresh = (evidence.charging is not None and not evidence.ev_via_sibling
                     if h.cause == "ev" else evidence.dispatch_trusted)
            since = None if fresh else h.evidence_stale_since or now
            h = h.model_copy(update={"evidence_stale_since": since,
                "degraded_notified": h.degraded_notified if not fresh else False,
                "degraded_notice_at": h.degraded_notice_at if not fresh else None,
                "degraded_notice_repeated": h.degraded_notice_repeated if not fresh else False})
            updated.append(h)
        records = tuple(updated)
        if not await self._replace(inverter, records, expected):
            return False
        if not any(h.evidence_stale_since for h in records):
            self._clear_notice("degraded:" + inverter.id)
        if any(h.evidence_stale_since and now - h.evidence_stale_since >= DEGRADED_AFTER
               for h in records):
            await self._async_notice(inverter, expected, now, "degraded",
                                     "Retaining a protection hold without fresh evidence; "
                                     "check its source.")
            state = c.authority.state
            if state is None:
                return False
            records = tuple(h for h in state.holds if h.device == hold_device(inverter))
        ev_wanted = evidence.charging is True and not evidence.overnight
        active = any(h.owned and not h.pending_release and (
            h.confirmed or h.cause == "dispatch" and h.trusted_end is not None
            and now < h.trusted_end) for h in records)
        wanted = ev_wanted or dispatch_end is not None or active
        if wanted:
            self.backoff.pop(inverter.id, None)
            mismatch = False
            async with c.native.lock:
                if self._refusal(inverter, expected, release=False) is not None:
                    return False
                before = polled_power(c.native, inverter, now)
                # A handover's switch is read fresh: a cached Off may predate its On.
                if before != "off" or inverter.id in c.writes.handovers:
                    read = await c.native.transport(inverter).read_holding(
                        43007, 1, device_id=inverter.gateway_unit_id)
                    before = decode_power(list(read.registers)) if read.error is None else None
                handover = c.writes.handovers.get(inverter.id)
                if handover is not None and before != "on":
                    if before == "off":
                        self.record_taken_back(inverter)
                    handover = None
                # An owner's Off is not our hold. Nor can an unconfirmed request
                # be promoted by finding Off after a restart.
                may_create = before != "off" or any(h.confirmed and h.owned for h in records)
                requests = {h.cause: h for h in records}
                if may_create:
                    if ev_wanted and "ev" not in requests:
                        requests["ev"] = HoldRecord(cause="ev", started_at=now,
                                                     device=hold_device(inverter))
                    if dispatch_end is not None and "dispatch" not in requests:
                        requests["dispatch"] = HoldRecord(cause="dispatch", started_at=now,
                            trusted_end=dispatch_end, device=hold_device(inverter))
                        self._backed_end(inverter, now, evidence, requests.values())
                if handover is not None:
                    checked_at = max(now, dt_util.utcnow())
                    if native_handover.live(c, inverter, handover, checked_at,
                                            self.evidence.read(checked_at)):
                        # The live window stands in for Off for every wanted cause.
                        return await self._replace(inverter, tuple(
                            h.model_copy(update={"confirmed": True})
                            for h in requests.values()), expected)
                records = tuple(h.model_copy(update={"confirmed": False}) if before != "off"
                                else h for h in requests.values())
                if not records:
                    return True
                if not await self._replace(inverter, records, expected):
                    return False
                if before == "off":
                    if any(h.confirmed and h.owned for h in records):
                        self._clear_notice("apply:" + inverter.id)
                        return await self._replace(inverter, tuple(h.model_copy(update={
                            "confirmed": True, "release_refused_since": None,
                            "release_refused_reason": None, "apply_notice_at": None,
                            "apply_notice_repeated": False}) for h in records), expected)
                    await self._async_notice(inverter, expected, now, "apply",
                                             "A protection hold could not be confirmed as owned.")
                    return False
                result = await async_write_power_locked(c.native, inverter, "off", recheck=lambda:
                    self._refusal(inverter, expected, release=False))
                mismatch = result.mismatch
                confirmed = result.outcome == "applied" or (
                    result.outcome == "unchanged" and any(h.confirmed and h.owned for h in records))
                if confirmed:
                    records = tuple(h.model_copy(update={"confirmed": True,
                        "release_refused_since": None, "release_refused_reason": None,
                        "apply_notice_at": None, "apply_notice_repeated": False})
                        for h in records)
                    confirmed = await self._replace(inverter, records, expected)
                    if confirmed:
                        self._clear_notice("apply:" + inverter.id)
                if inverter.id in c.writes.handovers:
                    if result.outcome in ("applied", "unchanged"):
                        self.record_taken_back(inverter)
                    else:
                        self._take_back_failed(inverter)
            if mismatch:
                await c.native.async_readback_mismatch(inverter.id)
            if not confirmed:
                await self._async_notice(inverter, expected, now, "apply",
                                         "A protection hold could not be applied.")
            return confirmed
        # No hold wanted: a handover ends with the ordinary release.
        if inverter.id in c.writes.handovers:
            self._drop_handover(inverter)
        return await self._release(inverter, expected, now)

    async def async_release(self, now: datetime, *, removal: bool = False) -> bool:
        async with self.coordinator.control.lock:
            now = max(now, dt_util.utcnow())
            return await self.async_release_held(now, removal=removal)

    async def async_release_held(self, now: datetime, *, removal: bool = False) -> bool:
        """Transition entry: authority lock precedes the guard and bus locks."""
        async with self.lock:
            c = self.coordinator
            state = c.authority.state
            if state is None or not c.control.owned() or self.remapped():
                return False
            if not state.holds:
                return True
            evidence = self.evidence.read(now)
            # The owner asked again after a failed release; a retry always passes removal.
            asked_again = (not removal and state.transition is not None
                           and "release_holds" in state.transition.failing_actions)
            success = True
            for inverter in c.native.inverters.values():
                records = [h for h in state.holds if h.device == hold_device(inverter)]
                backed = self._backed_end(inverter, now, evidence, records)
                if removal and any(
                    (evidence.charging is not False or evidence.ev_via_sibling)
                    if h.cause == "ev" else
                    (backed is not None or not (
                        h.trusted_end is not None and now >= h.trusted_end or
                        evidence.dispatch_trusted and not any(
                            w.start <= now < w.end for w in evidence.dispatches)))
                    for h in records
                ):
                    success = False
                    continue
                success = await self._release(inverter, state, now, handover=True,
                                              asked_again=asked_again) and success
            return success

    async def _release(self, inverter: Inverter, expected: AuthorityState, now: datetime,
                       *, handover: bool = False, asked_again: bool = False) -> bool:
        c = self.coordinator
        state = c.authority.state
        if state is None:
            return False
        records = tuple(h for h in state.holds if h.device == hold_device(inverter))
        if not records:
            return True
        guard = c.guard
        if guard is None:
            return False
        to_observe = (handover and expected.transition is not None
                      and expected.transition.target == "observe")
        backoff = self.backoff.get(inverter.id)
        if (backoff and backoff[0] >= RELEASE_BACKOFF_AFTER and now - backoff[1] < RELEASE_BACKOFF
                # Older failures must not hold up an owner who asks for Observe again (#1042),
                # or a move to Observe that leaves the switch Off.
                and not (to_observe
                         and (asked_again or c.writes.start_refusal(inverter) is not None))):
            return False
        mismatch = False
        reason: Literal["switch_unreadable", "schedule_unverified"] | None = None
        async with guard.lock:
            async with c.native.lock:
                if self._refusal(inverter, expected, release=True) is not None:
                    return False
                read = await c.native.transport(inverter).read_holding(
                    43007, 1, device_id=inverter.gateway_unit_id)
                before = decode_power(list(read.registers)) if read.error is None else None
                if before == "on":
                    return await self._replace(inverter, (), expected)
                if before == "off" and not any(h.confirmed and h.owned for h in records):
                    return await self._replace(inverter, (), expected) if handover or all(
                        h.pending_release for h in records) else False
                if before is None:
                    reason = "switch_unreadable"
                elif c.writes.start_refusal(inverter) is not None:
                    # A cell stop, and 0 A isn't verified: no On. Asked before the schedule
                    # is read or anything is saved, and it isn't a failed release.
                    if to_observe:
                        return await self._leave_off(inverter, expected, now)
                    return False
                elif not await self._restoration(inverter, expected, handover=handover):
                    if not handover and c.writes.fallback_reverifying(inverter, expected.epoch):
                        # The cell stop made fallback verify its schedule again: just wait.
                        return False
                    reason = "schedule_unverified"
                if reason is None:
                    if not await self._replace(inverter, tuple(h.model_copy(update={
                            "pending_release": True}) for h in records), expected):
                        return False
                    result = await async_write_power_locked(
                        c.native, inverter, "on", recheck=lambda:
                        self._refusal(inverter, expected, release=True)
                        or c.writes.start_refusal(inverter))
                    if result.outcome == "refused" and result.reason == "limits":
                        return False  # the start check again, lost since: not a failed release
                    mismatch = result.mismatch
                    if result.outcome in ("applied", "unchanged"):
                        saved = await self._replace(inverter, (), expected)
                        if saved:
                            self.backoff.pop(inverter.id, None)
                            self._clear_notices(inverter)
                        return saved
                    reason = "switch_unreadable"
        if mismatch:
            await c.native.async_readback_mismatch(inverter.id)
        count = self.backoff.get(inverter.id, (0, now))[0] + 1
        self.backoff[inverter.id] = count, now
        state = c.authority.state
        if state is not None:
            records = tuple(h.model_copy(update={
                "release_refused_since": h.release_refused_since or now,
                "release_refused_reason": reason,
            }) for h in state.holds if h.device == hold_device(inverter))
            if await self._replace(inverter, records, expected) and any(
                h.release_refused_since and now - h.release_refused_since >= DEGRADED_AFTER
                for h in records
            ):
                await self._async_notice(inverter, expected, now, "release",
                                         "A protection hold could not be released; "
                                         "restoration is not verified.")
        return False

    async def _leave_off(self, inverter: Inverter, expected: AuthorityState,
                         now: datetime) -> bool:
        """A move to Observe during a cell stop: the hold ends, the switch stays Off.

        Observe must not wait for a cut that failed, and no On may start the charge
        again. Nothing turns the switch On by itself; the owner is told.
        """
        if not await self._replace(inverter, (), expected):
            return False
        self._drop_handover(inverter)
        self.backoff.pop(inverter.id, None)
        self._clear_notices(inverter)
        # One notice for each move: it isn't a condition that persists.
        self.notices.pop("left_off:" + inverter.id, None)
        self._notice("left_off:" + inverter.id, now,
                     f"Inverter {inverter.id} was left Off. The cell safety check stopped its "
                     "charge and its charge current isn't confirmed at 0 A. ha-spark won't turn "
                     f"it on, even if you ask, {self.coordinator.cells.until(inverter.bank_id)}. "
                     "You can turn it on after that.")
        return True

    async def _restoration(self, inverter: Inverter, expected: AuthorityState, *,
                           handover: bool = False) -> bool:
        """Q9/Q10: no charging edits are replayed; require fresh resident read-back."""
        c = self.coordinator
        return (await c.writes.async_restoration_held(inverter, epoch=expected.epoch,
                                                       handover=handover)
                and self._refusal(inverter, expected, release=True) is None)


class NativeTransitionWriter:
    """Only protection and startup steps are implemented; other steps fail closed."""
    def __init__(self, coordinator: "SparkCoordinator") -> None:
        self.coordinator = coordinator

    async def async_barrier(self) -> None:
        await self.coordinator.writes.async_barrier()

    async def async_step(self, step: str, state: AuthorityState, *, removal: bool) -> bool:
        if step == "evaluate_protection":
            return await self.coordinator.holds.async_reconcile_held(dt_util.utcnow())
        if step == "release_holds":
            return await self.coordinator.holds.async_release_held(
                dt_util.utcnow(), removal=removal)
        if step in ("verify_fresh_plan", "write_fallback", "cancel_export"):
            return await self.coordinator.fallback.async_step(
                step, state, now=dt_util.utcnow(), removal=removal)
        return False

    async def async_startup(self, stage: str) -> bool:
        c = self.coordinator
        if stage == "connect":
            return not c.native.closed
        if stage == "read_device_state":
            if c.authority.state is not None and c.authority.state.committed_mode != "observe":
                async with c.native.lock:
                    for inverter in c.native.inverters.values():
                        transport = c.native.transport(inverter)
                        for address, count in ((43007, 1), (43141, 30), (33132, 21)):
                            epoch = transport.connection_epoch
                            result = await (transport.read_input if address < 40000 else
                                transport.read_holding)(address, count,
                                                        device_id=inverter.gateway_unit_id)
                            key = f"{'input' if address < 40000 else 'holding'}_{address}"
                            c.native.readings[inverter.id][key] = Reading(
                                dt_util.utcnow(), result.registers if result.error is None and
                                len(result.registers) == count and valid_words(result.registers)
                                else None, epoch)
            return True
        if stage == "read_evidence":
            c.holds.evidence.read(dt_util.utcnow())
            return True
        if stage == "reconcile_holds":
            await c.holds.async_reconcile(dt_util.utcnow())
            # Refused holds remain durable and visible; do not stop their retries.
            return c.authority.state is not None
        if stage == "reconcile_export":
            return await c.writes.async_reconcile_export(dt_util.utcnow())
        return False
