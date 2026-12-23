"""One serialised, clamped and verified native charge-current boundary.

Lock order is guard then native bus. No caller-supplied SoC exemption exists.
Plan current limits, charge windows and guard ceilings share this boundary.
The guard policy permits only current changes, never window activation.
Resident state is evidence only after exact read-back, never a requested value.
Export transactions live in NativeExportWrites and share these checks and locks.
A cell stop (#959) enters as one question, ``cell_limited``: the clamp, the guard and
the start check ask it, and ``async_cell_cut_locked`` is the only write it adds.
"""
import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, time
from enum import Enum
from math import floor
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from homeassistant.util import dt as dt_util
from pydantic import ValidationError

from . import native_handover
from .authority_store import AuthorityState, EventIdentity
from .clamp import DeviceIntent, clamp_intent
from .commands import (
    ApplyPayload,
    ChargeCurrentLimit,
    ChargeWindow,
    Command,
    CommandResult,
    DatedChargeNone,
    DatedChargeUntrusted,
    DatedChargeWindow,
    ExportNone,
    ExportUntrusted,
    ExportWindow,
    IntentResult,
    WriteReason,
)
from .native_dated_write import NativeDatedChargeWrites
from .native_export import (
    event_from_raw,
    fixed_export_refusal,
)
from .native_verify import async_verified_write_locked
from .solis_frames import Reading
from .solis_transport import Transport, valid_words
from .topology import Inverter, effective_limits, validate_topology

CHARGE_CURRENT_REG = 43141
GRID_CHARGE_PERMITTED_REG = 33132
CLOCK_REG = 33022
MAX_CURRENT_TENTHS = 625
# Register 33132 bit 5: the inverter permits grid charging.
GRID_CHARGE_PERMITTED_BIT = 32

CHARGE_BLOCK_FRAME = f"holding_{CHARGE_CURRENT_REG}"
CLOCK_FRAME = f"input_{CLOCK_REG}"

if TYPE_CHECKING:
    from .coordinator import SparkCoordinator
    from .guard_loop import SupplyGuardLoop
    from .native_slots import NativeSlots

log = logging.getLogger(__name__)

verify_sleep = asyncio.sleep
_SEVERITY = ("applied", "unchanged", "deferred", "refused", "unverified", "failed")

# One inverter's result of a cell stop's cut (#959 D5). ``permission_off``: grid charging was
# read as not permitted, so there is nothing to cut. ``not_cut``: this mode makes no cut.
CellCut = Literal["zero", "permission_off", "failed", "not_cut"]


def current_word(current: float) -> int:
    """Tenths of an amp, floored so a write is never above the clamped request."""
    return floor(round(max(current, 0.0) * 10, 6))


class WritePolicy(Enum):
    """The authority rule a boundary write is judged under (#598)."""

    PLAN = "plan"
    GUARD = "guard"
    FALLBACK = "fallback"
    CLEANUP = "cleanup"
    TRANSITION = "transition"


@dataclass(frozen=True)
class EntityPolicy:
    """An owner entity write of one control (charge, discharge, power, ...)."""

    control: str


Policy = WritePolicy | EntityPolicy


def slot_policy(*, fallback: bool, transition: bool, cleanup: bool) -> WritePolicy:
    """The policy a NativeSlots' flags select: fallback, then cleanup, then transition."""
    if fallback:
        return WritePolicy.FALLBACK
    if cleanup:
        return WritePolicy.CLEANUP
    if transition:
        return WritePolicy.TRANSITION
    return WritePolicy.PLAN


def inverter_by_id(guard: "SupplyGuardLoop", inverter_id: str) -> Inverter | None:
    """The guard topology's inverter with this id, if any."""
    return next((i for i in guard.topology.inverters if i.id == inverter_id), None)


class NativeChargeBoundary(NativeDatedChargeWrites):
    """Shared guard/bus transactions with caller-specific authority policies."""

    def __init__(self, coordinator: "SparkCoordinator") -> None:
        self.coordinator = coordinator
        self.written_a: dict[str, float] = {}
        self.written_at: dict[str, datetime] = {}
        # The connection a verified current was read back on (#769).
        self.written_connection: dict[str, int] = {}
        self.verified_windows: dict[str, tuple[int, tuple[int, ...]]] = {}
        self.verified_fallback: dict[str, tuple[int, tuple[int, ...]]] = {}
        # The last exactly read-back armed Slot 2 block, per inverter.
        self.verified_slot2: dict[str, tuple[int, tuple[int, ...]]] = {}
        self.window_writes: dict[str, int] = {}
        self.slot2_dated: frozenset[str] = frozenset()
        self.last_apply: tuple[int, datetime, bool] | None = None
        # Memory only (#1006): per inverter, the Slot 1 charge window of the latest
        # apply that carried one: (epoch, accepted_at, (start h, m, end h, m),
        # requested amps, verified). Each such apply replaces the whole map; verified
        # needs one well-formed window for that inverter, applied or unchanged, whose
        # Slot 1 block this apply itself read back (``window_writes`` advanced).
        self.plan_windows: dict[str, tuple[int, UUID, datetime, tuple[int, int, int, int],
                                           float, bool]] = {}
        # Reloaded records are live only after the startup stage re-verified them
        # against Slot 1; records saved in this session need no such re-read.
        self.reverified: set[str] = set()
        self.armed_this_session: set[str] = set()
        # The owner's own charge-current edits, per inverter: (epoch, amps) (#766).
        self.owner_currents: dict[str, tuple[int, float]] = {}
        # In memory only (#769): a restart forgets them and the hold reasserts Off.
        self.handovers: dict[str, native_handover.Handover] = {}
        self.reclaimed: dict[str, set[datetime]] = {}  # window ends never handed over again
        self.off_owed: set[str] = set()  # a failed take-back or contrary read: not live
        # Does a cell stop last on this bank? The cell safety check connects it.
        # It is asked inside the write path: it must not raise, wait or do I/O.
        self.cell_stopped: Callable[[str], bool] = lambda bank_id: False
        # Inverters whose verified 0 A a later read contradicted. ``written_a`` stays: the
        # guard compares it with polls to see an owner's change made at the inverter.
        self.zero_contradicted: set[str] = set()
        # The epoch in which a cell stop forgot an inverter's verified fallback schedule.
        self.fallback_forgotten: dict[str, int] = {}

    def cell_limited(self, bank_id: str) -> bool:
        """This bank may not charge now: the one question the guard and every write path ask.

        A bank is limited while its cell stop lasts. The only exception lives here:
        Temporary manual control started with protection off (#959 D5).
        """
        state = self.coordinator.authority.state
        manual = state.manual_session if state is not None else None
        if manual is not None and not manual.keep_protection:
            return False
        return self.cell_stopped(bank_id)

    def current_read(self, inverter: Inverter, tenths: int) -> None:
        """Every later read of the charge current, polled or not: above 0 A ends a 0 A proof.

        Only the next verified write proves 0 A again, so a failed poll can't bring the
        old proof back. The caller holds native.lock.
        """
        written = self.written_a.get(inverter.id)
        if tenths > 0 and written is not None and current_word(written) == 0:
            self.zero_contradicted.add(inverter.id)

    def zero_current_verified(self, inverter: Inverter) -> bool:
        """0 A written or found, read back on this connection, and not since read above 0."""
        written = self.written_a.get(inverter.id)
        return (written is not None and current_word(written) == 0
                and self.written_connection.get(inverter.id)
                == self.coordinator.native.transport(inverter).connection_epoch
                and inverter.id not in self.zero_contradicted)

    def start_refusal(self, inverter: Inverter) -> WriteReason | None:
        """The start check: on a limited bank only a verified 0 A inverter may be started.

        For writes that can start charging, last before the write: a switch On and a
        change to a non-zero charge half. Never for a clear, an Off or a discharge edit.
        """
        if self.cell_limited(inverter.bank_id) and not self.zero_current_verified(inverter):
            return "limits"
        return None

    def fallback_reverifying(self, inverter: Inverter, epoch: int) -> bool:
        """A cell stop made fallback verify its schedule again, and it hasn't yet."""
        state = self.coordinator.authority.state
        return (state is not None and state.fallback.active
                and self.fallback_forgotten.get(inverter.id) == epoch
                and inverter.id not in self.verified_fallback)

    def positive_current_verified(self, inverter: Inverter, state: AuthorityState) -> bool:
        """A charge current above zero, read back on this connection, not since polled 0."""
        at = self.written_at.get(inverter.id)
        poll = self.coordinator.native.reading(inverter, CHARGE_BLOCK_FRAME)
        return (at is not None and current_word(self.written_a.get(inverter.id, 0.0)) > 0
                and self.written_connection.get(inverter.id)
                == self.coordinator.native.transport(inverter).connection_epoch
                and not (poll is not None and poll.registers and poll.read_at > at
                         and poll.registers[0] == 0))

    def plan_verified(self, epoch: int, *, since: datetime) -> bool:
        """A freshly accepted plan in this epoch, judged on charge intents only."""
        last = self.last_apply
        return last is not None and last[0] == epoch and last[1] >= since and last[2]

    async def async_barrier(self) -> None:
        """Wait for complete read-back transactions, without aborting any write."""
        guard = self.coordinator.guard
        if guard is not None:
            async with guard.lock:
                async with self.coordinator.native.lock:
                    pass
        else:
            async with self.coordinator.native.lock:
                pass

    def owner_soc_override(self, inverter_id: str, current: float | None = None) -> bool:
        """Untrusted SoC may not block this write (#766).

        Only in a handed-over manual session that opted out of SoC trust: the
        owner's own window edit of this inverter (no ``current``), or a current
        no higher than the owner's own edit of this inverter in this epoch. A
        guard restore can reach that edit again; a peer's latent request cannot.
        """
        state = self.coordinator.authority.state
        manual = state.manual_session if state is not None else None
        if (state is None or manual is None or not manual.override_soc_trust
                or manual.keep_protection):
            return False
        if current is None:
            return True
        edit = self.owner_currents.get(inverter_id)
        return edit is not None and edit[0] == state.epoch and current <= edit[1]

    def _limits_consistent(self) -> bool:
        """The guard boundary is open and holds the saved topology and its limits."""
        c = self.coordinator
        guard = c.guard
        return not (guard is None or not guard.boundary_open
                    or validate_topology(c.entry.options.get("topology")) != guard.topology
                    or guard.limits != effective_limits(guard.topology))

    def write_refusal(self, inverter: Inverter, epoch: int,
                      policy: Policy = WritePolicy.PLAN) -> WriteReason | None:
        coordinator = self.coordinator
        state = coordinator.authority.state
        if state is None:
            return "authority_unknown"
        if not coordinator.control.owned():
            return "gateway_not_owned"
        if state.epoch != epoch:
            return "stale_epoch"
        if isinstance(policy, EntityPolicy):
            entity_control = policy.control
            if not coordinator.control.ready:
                return "not_available"
            if state.transition is not None:
                return "transition_in_progress"
            manual = state.manual_session
            if entity_control == "power":
                if (manual is not None and manual.keep_protection or manual is None
                        and (state.committed_mode != "observe" or state.fallback.active)):
                    return "mode"
            elif entity_control == "discharge":
                if manual is None:
                    return "mode"
            elif manual is None and (state.committed_mode == "optimise"
                                      or state.fallback.active):
                return "mode"
        elif policy is WritePolicy.GUARD:
            if (state.committed_mode not in ("protect", "optimise")
                    or state.transition is not None and state.transition.target == "observe"):
                return "mode"
        elif policy is WritePolicy.FALLBACK:
            # A fallback-schedule write is also the owner's starting schedule on
            # the way out of Optimise; manual control never programs one.
            # In Optimise it needs a live fallback; leaving Optimise it is the
            # write_fallback step of a transition to Protect or Observe.
            leaving = (state.transition is not None
                       and state.transition.target in ("protect", "observe"))
            if (state.committed_mode != "optimise" or state.manual_session is not None
                    or not leaving and not state.fallback.active
                    or state.transition is not None and not leaving
                    and state.transition.target != "optimise"):
                return "mode"
        elif policy is WritePolicy.CLEANUP:
            # A stale record is cleaned up in any owned non-Observe mode; Observe
            # is the safe exit and never writes. Only a Slot 1 discharge-half zero
            # or a Slot 2 charge-half zero (#701) is ever written on this path.
            if state.committed_mode == "observe":
                return "mode"
        elif policy is WritePolicy.TRANSITION:
            # Transition-owned discharge cleanup, including manual start/fallback entry.
            if (state.committed_mode != "optimise"
                    or state.transition is None and not state.fallback.active):
                return "mode"
        elif state.fallback.active:
            # A plan writes during fallback only while every cause has cleared.
            if (state.fallback.causes or coordinator.fallback.retrying(dt_util.utcnow())
                    or state.committed_mode != "optimise"
                    or state.manual_session is not None
                    or state.transition is not None and state.transition.target != "optimise"):
                return "mode"
        elif (state.committed_mode != "optimise" or state.manual_session is not None
              or state.transition is not None and state.transition.target != "optimise"):
            return "mode"
        if (policy is WritePolicy.PLAN
                and not coordinator.control.permits_non_protection(dt_util.utcnow())):
            # Plan writes wait out the startup grace; only protection writes run in it.
            return "not_available"
        # Unloading fences new writes the moment it starts, before native closes.
        if (not coordinator.running or not coordinator.native.polling
                or coordinator.native.closed):
            return "read_only"
        reason = coordinator.native.write_reason(inverter)
        if reason is not None:
            return reason
        if not self._limits_consistent():
            return "limits"
        return None

    async def async_entity(self, inverter_id: str, control: str, value: float | list[int],
                           *, epoch: int, offset: int | None = None) -> IntentResult:
        """Owner writes share the guard lock, clamp and verified commit path."""
        from .native_entity_write import async_entity

        return await async_entity(self, inverter_id, control, value, epoch=epoch, offset=offset)

    async def async_restoration_held(self, inverter: Inverter, *, epoch: int,
                                      handover: bool = False) -> bool:
        """Read-only hold-release seam; caller holds guard.lock then native.lock.

        Protect/manual leave the owner's charging edits untouched. Ordinary
        Optimise releases require the last fully verified window in this epoch.
        Fallback restoration remains refused until its validated schedule seam
        is supplied by the fallback controller.
        """
        c = self.coordinator
        if not self._limits_consistent():
            return False
        slot1 = await self._read_slot1(inverter)
        if slot1 is None:
            return False
        words, connection_epoch = slot1
        state = c.authority.state
        if state is None or state.epoch != epoch:
            return False
        if not handover and state.manual_session is None and state.committed_mode == "optimise":
            if state.fallback.active:
                # Fallback restoration is read-only: the resident charge-only
                # schedule must equal the last fully verified fallback apply.
                if self.verified_fallback.get(inverter.id) != (
                        epoch, (words[0], *words[2:10])):
                    return False
            elif self.verified_windows.get(inverter.id) != (epoch, tuple(words[2:10])):
                return False
            # Slot 2 may hold only this epoch's verified dated charge window.
            slot2 = tuple(words[12:20])
            if (self.written_a.get(inverter.id) != words[0] / 10 or any(words[22:30])
                    or any(slot2) and self.verified_slot2.get(inverter.id) != (epoch, slot2)):
                return False
        c.native.readings[inverter.id][CHARGE_BLOCK_FRAME] = Reading(
            dt_util.utcnow(), words, connection_epoch)
        return True

    async def _read_slot1(self, inverter: Inverter) -> tuple[tuple[int, ...], int] | None:
        """A whole, valid Slot 1 block read on one connection, with that connection's epoch.

        None on a read error, a short or invalid block, a current above the register
        limit, a reconnect during the read, or a charge window that is not a clock time.
        """
        transport = self.coordinator.native.transport(inverter)
        connection_epoch = transport.connection_epoch
        read = await transport.read_holding(
            CHARGE_CURRENT_REG, 30, device_id=inverter.gateway_unit_id)
        words = read.registers
        if (read.error is not None or len(words) != 30 or not valid_words(words)
                or connection_epoch != transport.connection_epoch):
            return None
        # Before the checks below: a current beside a bad clock face still ends a 0 A proof.
        self.current_read(inverter, words[0])
        if words[0] > MAX_CURRENT_TENTHS:
            return None
        try:
            time(words[2], words[3])
            time(words[4], words[5])
        except ValueError:
            return None
        return words, connection_epoch

    async def async_reverify_windows(self, epoch: int) -> None:
        """Adopt the resident Slot 1 windows when a manual session ends.

        Read-only: a valid zero-discharge resident block becomes this epoch's
        verified window, so an ordinary Optimise release is not delayed.
        """
        c = self.coordinator
        state = c.authority.state
        guard = c.guard
        if (guard is None or state is None or state.epoch != epoch
                or state.committed_mode != "optimise" or state.manual_session is not None
                or state.fallback.active
                or state.transition is not None and state.transition.target != "optimise"
                or not c.control.owned() or not c.running or not c.native.polling
                or c.native.closed):
            return
        async with guard.lock:
            async with c.native.lock:
                def eligible() -> bool:
                    state = c.authority.state
                    return not (
                        state is None or state.epoch != epoch
                        or state.committed_mode != "optimise"
                        or state.manual_session is not None or state.fallback.active
                        or state.transition is not None and state.transition.target != "optimise"
                        or not c.control.owned() or not c.running or not c.native.polling
                        or c.native.closed)

                for inverter in c.native.inverters.values():
                    if not eligible():
                        return
                    if c.native.write_reason(inverter) is not None:
                        continue
                    slot1 = await self._read_slot1(inverter)
                    if slot1 is None:
                        continue
                    words, _ = slot1
                    if any(words[6:10] + words[12:20] + words[22:30]):
                        continue
                    # The read awaited: unloading or a mode change may have begun.
                    if not eligible():
                        return
                    if c.native.write_reason(inverter) is not None:
                        continue
                    self.verified_windows[inverter.id] = (epoch, tuple(words[2:10]))

    async def async_apply(self, command: Command) -> CommandResult:
        """Isolate intents and aggregate the worst positional result."""
        # Freshness is judged from acceptance, not completion.
        accepted_at = dt_util.utcnow()
        raw_intents = ApplyPayload.model_validate(command.payload).intents
        window_writes = dict(self.window_writes)
        raw_windows = [raw.get("inverter_id") for raw in raw_intents
                       if raw.get("kind") == "charge_window"]
        state = self.coordinator.authority.state
        if raw_windows:
            # A newer window is in flight: the last plan stops counting until this one
            # has its own results and read-back.
            self.plan_windows = {}
        schemas: dict[str, type[ChargeCurrentLimit] | type[ChargeWindow] | type[ExportNone]
                     | type[ExportUntrusted] | type[ExportWindow]] = {
            "charge_current_limit": ChargeCurrentLimit, "charge_window": ChargeWindow,
            "export": ExportNone}
        results: list[IntentResult | None] = [None] * len(raw_intents)
        kinds: list[str | None] = []
        malformed: set[str] = set()
        malformed_events: dict[str, EventIdentity | None] = {}
        parsed: list[tuple[str, ChargeCurrentLimit | ChargeWindow | ExportNone
                           | ExportUntrusted | ExportWindow, int]] = []
        dated: list[tuple[DatedChargeNone | DatedChargeUntrusted | DatedChargeWindow, int]] = []
        for index, raw in enumerate(raw_intents):
            kind = raw.get("kind")
            kinds.append(kind if isinstance(kind, str) else None)
            if kind == "dated_charge":
                schema: type[DatedChargeNone | DatedChargeUntrusted | DatedChargeWindow] = (
                    DatedChargeNone if raw.get("request") == "none"
                    else DatedChargeUntrusted if raw.get("request") == "untrusted"
                    else DatedChargeWindow)
                try:
                    dated.append((schema.model_validate(raw), index))
                except ValidationError:
                    results[index] = IntentResult(outcome="refused", reason="invalid_intent")
                continue
            if not isinstance(kind, str) or kind not in schemas:
                results[index] = IntentResult(outcome="refused", reason="not_available")
                continue
            model = (
                ExportWindow if kind == "export" and raw.get("request") == "window"
                else ExportUntrusted if kind == "export" and raw.get("request") == "untrusted"
                else schemas[kind])
            try:
                intent = model.model_validate(raw)
            except ValidationError:
                results[index] = IntentResult(outcome="refused", reason="invalid_intent")
                inverter_id = raw.get("inverter_id")
                if (kind == "export" and isinstance(inverter_id, str)
                        and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", inverter_id)):
                    # A malformed export still clears its inverter's discharge half.
                    malformed.add(inverter_id)
                    malformed_events[inverter_id] = event_from_raw(raw.get("event"))
                    parsed.append((kind, ExportNone(kind="export", inverter_id=inverter_id,
                                                    request="none"), index))
                continue
            parsed.append((kind, intent, index))
        guard = self.coordinator.guard
        window_ids = [intent.inverter_id for kind, intent, _ in parsed
                      if kind == "export" and isinstance(intent, ExportWindow)]
        fixed: dict[str, str | None] = {}
        if guard is not None and window_ids:
            banks = {bank.id: bank for bank in guard.topology.banks}
            inverters = {inverter.id: inverter for inverter in guard.topology.inverters}
            by_bank: dict[str, list[str]] = {}
            for inverter_id in window_ids:
                inverter = inverters.get(inverter_id)
                if inverter is not None:
                    by_bank.setdefault(banks[inverter.bank_id].id, []).append(inverter_id)
            for bank_id, members in by_bank.items():
                fixed[bank_id] = fixed_export_refusal(members, guard.topology, guard.limits)
        try:
            await self.coordinator.async_supervise_export_intents(
                command, [intent for kind, intent, _ in parsed
                          if kind == "export"
                          and isinstance(intent, (ExportNone, ExportUntrusted, ExportWindow))],
                malformed=any(kind == "export" and results[index] is not None
                              for index, kind in enumerate(kinds)))
        except Exception:
            # Payloads and exception text may contain owner configuration.
            log.warning("Automatic export supervision failed; continuing apply")
        groups: dict[str, list[tuple[str, ChargeCurrentLimit | ChargeWindow | ExportNone
                                     | ExportUntrusted | ExportWindow, int]]] = {}
        for kind, intent, index in parsed:
            groups.setdefault(intent.inverter_id, []).append((kind, intent, index))
        # The Slot 1 window leaves Slot 2 to a dated intent in this command.
        self.slot2_dated = frozenset(intent.inverter_id for intent, _ in dated)
        try:
            for inverter_id, entries in groups.items():
                if any(kind == "export" for kind, _, _ in entries):
                    inverter = (inverter_by_id(guard, inverter_id)
                                if guard is not None else None)
                    reason = None if inverter is None else fixed.get(inverter.bank_id)
                    if inverter is None:
                        reason = "limits"
                    mismatches: set[str] = set()
                    try:
                        group = await self._async_export_group(
                            entries, epoch=command.epoch, mismatches=mismatches, fixed=reason,
                            malformed=inverter_id in malformed,
                            malformed_event=malformed_events.get(inverter_id))
                    except Exception:
                        self.written_a.pop(inverter_id, None)
                        group = {index: IntentResult(outcome="failed")
                                 for _, _, index in entries}
                    finally:
                        for mismatched in mismatches:
                            await self.coordinator.native.async_readback_mismatch(mismatched)
                    for index, result in group.items():
                        results[index] = result
                    continue
                for _, intent, index in entries:
                    if not isinstance(intent, (ChargeCurrentLimit, ChargeWindow)):
                        results[index] = IntentResult(
                            outcome="refused", reason="not_available")
                        continue
                    try:
                        results[index] = await self.async_current(intent, epoch=command.epoch)
                    except Exception:
                        # Fixed outcomes only; a broken device cannot skip its peers.
                        self.written_a.pop(intent.inverter_id, None)
                        results[index] = IntentResult(outcome="failed")
            # Slot 2 after the inverter's charge intents set the shared current.
            for request, index in dated:
                mismatches = set()
                try:
                    results[index] = await self.async_dated(
                        request, epoch=command.epoch, mismatches=mismatches)
                except Exception:
                    results[index] = IntentResult(outcome="failed")
                finally:
                    for mismatched in mismatches:
                        await self.coordinator.native.async_readback_mismatch(mismatched)
        finally:
            self.slot2_dated = frozenset()
        final = [result or IntentResult(outcome="failed") for result in results]
        if raw_windows and state is not None:
            # Any window in this apply, even a malformed one, replaces the last plan.
            plan: dict[str, tuple[int, UUID, datetime, tuple[int, int, int, int], float,
                                  bool]] = {}
            for _kind, intent, index in parsed:
                if not isinstance(intent, ChargeWindow):
                    continue
                (sh, sm), (eh, em) = (map(int, t.split(":")) for t in (intent.start, intent.end))
                plan[intent.inverter_id] = (
                    command.epoch, state.store_id, accepted_at, (sh, sm, eh, em),
                    intent.current_a,
                    final[index].outcome in ("applied", "unchanged")
                    # Two windows for one inverter (valid or not) are ambiguous.
                    and raw_windows.count(intent.inverter_id) == 1
                    and self.window_writes.get(intent.inverter_id, 0)
                    > window_writes.get(intent.inverter_id, 0))
            self.plan_windows = plan
        charge = [result for kind, result in zip(kinds, final, strict=False)
                  if kind in ("charge_current_limit", "charge_window")]
        if charge:
            self.last_apply = (command.epoch, accepted_at, all(
                result.outcome in ("applied", "unchanged") for result in charge))
        worst = max(final, key=lambda r: _SEVERITY.index(r.outcome)) if final else (
            IntentResult(outcome="refused", reason="invalid_intent"))
        return CommandResult(session_id=command.session_id, sequence=command.sequence,
                             outcome=worst.outcome, reason=worst.reason, intents=final)

    async def async_fallback(self, inverter_id: str, *, current_a: float, start: str,
                             end: str, epoch: int) -> IntentResult:
        """Apply the validated fallback schedule through the one charge-write path."""
        guard = self.coordinator.guard
        if guard is None:
            return IntentResult(outcome="refused", reason="limits")
        request = ChargeWindow(kind="charge_window", inverter_id=inverter_id,
                               current_a=current_a, start=start, end=end)
        mismatches: set[str] = set()
        try:
            async with guard.lock:
                async with self.coordinator.native.lock:
                    inverter = inverter_by_id(guard, inverter_id)
                    if inverter is None:
                        return IntentResult(outcome="refused", reason="limits")
                    reason = self.write_refusal(inverter, epoch, WritePolicy.FALLBACK)
                    if reason is not None:
                        return IntentResult(outcome="refused", reason=reason)
                    from .native_slots import NativeSlots

                    slots = NativeSlots(self, inverter, epoch, mismatches, fallback=True)
                    previous = guard.request_current(inverter.id, request.current_a)
                    try:
                        result, keep = await slots.window(guard, request, soc_required=False)
                    except BaseException:
                        self.restore_requested_current(guard, inverter.id, previous)
                        raise
                    if not keep:
                        self.restore_requested_current(guard, inverter.id, previous)
                    return result
        finally:
            for mismatched in mismatches:
                await self.coordinator.native.async_readback_mismatch(mismatched)

    async def async_write(self, intent: DeviceIntent) -> None:
        """Plan-only ChargeWriter seam; guard callers use the locked entry."""
        state = self.coordinator.authority.state
        if state is not None:
            await self.async_current(ChargeCurrentLimit(
                kind="charge_current_limit", inverter_id=intent.inverter_id,
                current_a=intent.charge_a), epoch=state.epoch)

    async def async_residents_locked(self) -> dict[str, float]:
        """Fresh current evidence, not restore targets; caller holds guard.lock."""
        residents: dict[str, float] = {}
        async with self.coordinator.native.lock:
            for inverter in self.coordinator.native.inverters.values():
                value = await self.read_charge_current(
                    self.coordinator.native.transport(inverter), inverter)
                if value is not None:
                    residents[inverter.id] = value / 10
        return residents

    async def async_guard_locked(self, requests: dict[str, float], *, epoch: int,
                                 lower_only: bool = False,
                                 cut_only: set[str] | None = None,
                                 require_target: bool = False) -> IntentResult:
        """Clamp all connection peers, reductions first; caller holds guard.lock.

        Replay and request-less protection can only lower the fresh resident.
        A restore requires every clamped target to verify, even during replay.
        Requests here are ephemeral and never become future restore targets.
        """
        guard = self.coordinator.guard
        if guard is None:
            return IntentResult(outcome="refused", reason="limits")
        mismatches: set[str] = set()
        results: list[IntentResult] = []
        target_missed = False
        try:
            async with self.coordinator.native.lock:
                planned: list[tuple[Inverter, float, float, float]] = []
                banks = {b.id: b for b in guard.topology.banks}
                connections = {banks[i.bank_id].connection_id for i in guard.topology.inverters
                               if i.id in requests}
                if any(i.id not in requests for i in guard.topology.inverters
                       if banks[i.bank_id].connection_id in connections):
                    # A failed resident read must not make a peer disappear
                    # from the allocation and thereby fund an increase.
                    return IntentResult(outcome="failed")
                for inverter in guard.topology.inverters:
                    if inverter.id not in requests:
                        continue
                    reason = self.write_refusal(inverter, epoch, WritePolicy.GUARD)
                    if reason is not None:
                        return IntentResult(outcome="refused", reason=reason)
                    resident = await self.read_charge_current(
                        self.coordinator.native.transport(inverter), inverter)
                    if resident is None:
                        return IntentResult(outcome="failed")
                    intent = clamp_intent(
                        DeviceIntent(inverter.id, inverter.bank_id, requests[inverter.id]),
                        allowance_kw=guard.allowance_for(inverter.bank_id),
                        last_requested_a=requests, topology=guard.topology, limits=guard.limits)
                    if intent is None:
                        return IntentResult(outcome="refused", reason="limits")
                    only_lower = lower_only or inverter.id in (cut_only or set())
                    target = min(intent.charge_a, resident / 10) if only_lower else intent.charge_a
                    planned.append((inverter, target, resident / 10, intent.charge_a))
                planned.sort(key=lambda item: item[1] >= item[2])
                for inverter, target, _, intended in planned:
                    result = await self.async_commit_current_locked(
                        inverter, target, epoch, mismatches, policy=WritePolicy.GUARD,
                        lower_only=lower_only or inverter.id in (cut_only or set()))
                    results.append(result)
                    if result.outcome not in ("applied", "unchanged"):
                        break
                    if require_target and (result.written_a is None
                            or current_word(result.written_a) != current_word(intended)):
                        target_missed = True
        finally:
            for inverter_id in mismatches:
                await self.coordinator.native.async_readback_mismatch(inverter_id)
        result = max(results, key=lambda r: _SEVERITY.index(r.outcome)) if results else (
            IntentResult(outcome="unchanged"))
        if require_target and (not results or target_missed) and result.outcome in (
            "applied", "unchanged",
        ):
            return IntentResult(outcome="unverified")
        return result

    def _cell_cut_mode(self, state: AuthorityState) -> bool:
        """A cell stop cuts only in committed Optimise, fallback included (#959 D5).

        ``WritePolicy.GUARD`` admits Protect and manual control too, so ask here.
        """
        return (state.committed_mode == "optimise" and state.manual_session is None
                and (state.transition is None or state.transition.target == "optimise"))

    async def async_cell_cut_locked(self, bank_id: str) -> dict[str, CellCut]:
        """Bring each of a stopped bank's inverters to a verified 0 A; caller holds guard.lock.

        Safe to call at every look: an inverter already at a verified 0 A is left alone.
        One inverter's failure or exception never skips the next. No SoC is asked for,
        because a cut only lowers, and nothing is saved or remembered here.
        """
        native = self.coordinator.native
        results: dict[str, CellCut] = {}
        mismatches: set[str] = set()
        try:
            async with native.lock:
                inverters = [i for i in native.inverters.values() if i.bank_id == bank_id]
                # The epoch comes with the mode it was read in: every later mode change
                # bumps it, and the commit then refuses.
                state = self.coordinator.authority.state
                if state is None or not self._cell_cut_mode(state):
                    return {inverter.id: "not_cut" for inverter in inverters}
                for inverter in inverters:
                    try:
                        results[inverter.id] = await self._async_cell_cut_one(
                            inverter, state.epoch, mismatches)
                    except Exception:
                        results[inverter.id] = "failed"
        finally:
            for inverter_id in mismatches:
                try:
                    await native.async_readback_mismatch(inverter_id)
                except Exception:
                    # Its probe was reset first, so the inverter stays read-only.
                    log.warning("Re-probe after a cell cut failed")
        return results

    async def _async_cell_cut_one(self, inverter: Inverter, epoch: int,
                                  mismatches: set[str]) -> CellCut:
        if self.zero_current_verified(inverter):
            return "zero"
        # An unvalidated or caching gateway's permission word proves nothing.
        if self.write_refusal(inverter, epoch, WritePolicy.GUARD) is not None:
            return "failed"
        # Read here first: the commit refuses alike for a permission that is off and one
        # it can't read, and only the first of them means there is nothing to cut.
        permission = await self.read_grid_charge_permission(
            self.coordinator.native.transport(inverter), inverter)
        if permission is None:
            return "failed"
        if not permission & GRID_CHARGE_PERMITTED_BIT:
            return "permission_off"
        await self.async_commit_current_locked(
            inverter, 0, epoch, mismatches, policy=WritePolicy.GUARD, lower_only=True)
        return "zero" if self.zero_current_verified(inverter) else "failed"

    async def async_current(self, request: ChargeCurrentLimit | ChargeWindow | ExportNone,
                            *, epoch: int) -> IntentResult:
        guard = self.coordinator.guard
        if guard is None:
            return IntentResult(outcome="refused", reason="limits")
        mismatches: set[str] = set()
        try:
            return await self._async_locked(guard, request, epoch, mismatches)
        finally:
            # Re-probe takes the native lock itself: never invoke it under that
            # lock. Mismatches seen before an exception still get their probe.
            for inverter_id in mismatches:
                await self.coordinator.native.async_readback_mismatch(inverter_id)

    async def _async_locked(self, guard: "SupplyGuardLoop",
                            request: ChargeCurrentLimit | ChargeWindow | ExportNone,
                            epoch: int, mismatches: set[str]) -> IntentResult:
        # Plan entry takes both locks; the guard entry already holds guard.lock.
        async with guard.lock:
            async with self.coordinator.native.lock:
                return await self._async_held(guard, request, epoch, mismatches)

    async def _async_held(self, guard: "SupplyGuardLoop",
                          request: ChargeCurrentLimit | ChargeWindow | ExportNone,
                          epoch: int, mismatches: set[str], *,
                          slots: "NativeSlots | None" = None) -> IntentResult:
        """The whole intent; the caller holds guard.lock then native.lock."""
        inverter = inverter_by_id(guard, request.inverter_id)
        if inverter is None:
            return IntentResult(outcome="refused", reason="limits")
        reason = self.write_refusal(inverter, epoch)
        if reason is not None:
            return IntentResult(outcome="refused", reason=reason)
        from .native_slots import NativeSlots

        if slots is None:
            slots = NativeSlots(self, inverter, epoch, mismatches)
        if isinstance(request, ExportNone):
            return await slots.clear_discharge()
        previous = guard.request_current(inverter.id, request.current_a)
        try:
            if isinstance(request, ChargeWindow):
                # Judged on the current alone: a later slot refusal must not
                # uncount a current already written.
                result, keep = await slots.window(
                    guard, request, leave_slot2=inverter.id in self.slot2_dated)
            else:
                result, keep = await self.async_current_transaction_locked(
                    guard, inverter, request, epoch, mismatches)
        except BaseException:
            self.restore_requested_current(guard, inverter.id, previous)
            raise
        if not keep:
            # A request refused or never attempted must not become a latent
            # peer request for a later command. Failed and unverified ones
            # stay counted: their resident current is unknown.
            self.restore_requested_current(guard, inverter.id, previous)
        return result

    @staticmethod
    def restore_requested_current(
        guard: "SupplyGuardLoop", inverter_id: str, previous: float | None,
    ) -> None:
        if previous is None:
            guard.last_requested_a.pop(inverter_id, None)
        else:
            guard.last_requested_a[inverter_id] = previous

    async def async_current_transaction_locked(
        self, guard: "SupplyGuardLoop", inverter: Inverter, request: ChargeCurrentLimit,
        epoch: int, mismatches: set[str], *,
        commit: Callable[[Inverter, float], Awaitable[IntentResult]] | None = None,
    ) -> tuple[IntentResult, bool]:
        """Report the transaction outcome and whether the requested commit was not refused."""
        banks = {b.id: b for b in guard.topology.banks}
        connection = banks[inverter.bank_id].connection_id
        peers = [i for i in guard.topology.inverters
                 if i.id in guard.last_requested_a and i.id != inverter.id
                 and banks[i.bank_id].connection_id == connection]
        planned: list[tuple[Inverter, float]] = []
        for device in (*peers, inverter):
            # Every plan, fallback and owner current passes here, so a cell stop's 0 A is
            # clamped here and nowhere else. The guard keeps its own allowance (#959 D5).
            clamped = clamp_intent(
                DeviceIntent(device.id, device.bank_id,
                             guard.last_requested_a.get(device.id, 0)),
                allowance_kw=(0 if self.cell_limited(device.bank_id)
                              else guard.allowance_for(device.bank_id)),
                last_requested_a=guard.last_requested_a,
                topology=guard.topology, limits=guard.limits,
            )
            if clamped is None:
                return IntentResult(outcome="refused", reason="limits"), False
            planned.append((device, clamped.charge_a))
        # Use live currents when shares move, including a peer whose last
        # write failed verification. Unknown residents cannot fund an increase.
        residents = dict(self.written_a)
        if peers:
            for device, _ in planned:
                resident = await self.read_charge_current(
                    self.coordinator.native.transport(device), device,
                )
                if resident is None:
                    self.written_a.pop(device.id, None)
                    return IntentResult(outcome="failed"), False
                residents[device.id] = resident / 10
        planned.sort(key=lambda item: item[1] >= residents.get(item[0].id, 0))
        requested_result: IntentResult | None = None
        for device, current in planned:
            result = (await commit(device, current) if commit is not None else
                      await self.async_commit_current_locked(device, current, epoch, mismatches))
            if device.id == request.inverter_id:
                requested_result = result
            # A failed peer reduction must never be followed by an increase.
            if result.outcome not in ("applied", "unchanged"):
                break
        if requested_result is None:
            # A failed peer stopped the transaction before this device:
            # report the peer's outcome without attributing its written current.
            return IntentResult(outcome=result.outcome, reason=result.reason), False
        keep = requested_result.outcome != "refused"
        if result.outcome in ("applied", "unchanged"):
            return requested_result, keep
        # Report the failure without attributing a failed peer's current.
        return IntentResult(outcome=result.outcome, reason=result.reason,
                            written_a=requested_result.written_a), keep

    @staticmethod
    async def read_grid_charge_permission(transport: Transport, inverter: Inverter) -> int | None:
        result = await transport.read_input(
            GRID_CHARGE_PERMITTED_REG, 1, device_id=inverter.gateway_unit_id)
        if result.error is not None or len(result.registers) != 1 or not valid_words(
                result.registers):
            return None
        return result.registers[0]

    async def read_charge_current(self, transport: Transport, inverter: Inverter) -> int | None:
        result = await transport.read_holding(
            CHARGE_CURRENT_REG, 1, device_id=inverter.gateway_unit_id)
        if result.error is not None or len(result.registers) != 1 or not valid_words(
                result.registers):
            return None
        self.current_read(inverter, result.registers[0])
        return result.registers[0]

    async def async_commit_current_locked(
        self, inverter: Inverter, current: float, epoch: int, mismatches: set[str], *,
        soc_required: bool = False, soc_exempt: bool = False, lower_only: bool = False,
        policy: Policy = WritePolicy.PLAN,
    ) -> IntentResult:
        transport = self.coordinator.native.transport(inverter)
        reason = self.write_refusal(inverter, epoch, policy)
        if reason is not None:
            return IntentResult(outcome="refused", reason=reason)
        permission = await self.read_grid_charge_permission(transport, inverter)
        # Guard cuts too: with 33132 bit 5 clear there is no grid charging to cut,
        # and the guard retries on its next evaluation.
        if permission is None or not permission & GRID_CHARGE_PERMITTED_BIT:
            return IntentResult(outcome="refused", reason="grid_charge_not_permitted")
        # The resident read is the last await before the increase decision and
        # the write, so "increase" is always judged against a fresh value.
        resident = await self.read_charge_current(transport, inverter)
        if resident is None:
            self.written_a.pop(inverter.id, None)
            return IntentResult(outcome="failed")
        if lower_only:
            current = min(current, resident / 10)
        target = current_word(current)
        def untrusted() -> bool:
            soc = getattr(self.coordinator, "soc", None)
            return (not soc_exempt and not self.owner_soc_override(inverter.id, current)
                    and (target > resident or soc_required)
                    and (soc is None or not soc.increases_allowed(inverter.bank_id)))

        if untrusted():
            return IntentResult(outcome="refused", reason="untrusted_soc")

        async def read() -> list[int] | None:
            value = await self.read_charge_current(transport, inverter)
            return [value] if value is not None else None

        def mismatch() -> None:
            mismatches.add(inverter.id)

        async def prepare() -> IntentResult | None:
            # Zero current ends a handed-over window's charging: the switch goes Off first.
            # A supply-guard cut still proceeds; a plan's zero waits for the Off.
            if (not await self.coordinator.holds.async_take_back_locked(inverter, mismatches)
                    and policy is not WritePolicy.GUARD):
                return IntentResult(outcome="failed")
            return None

        def recheck() -> WriteReason | None:
            reason = self.write_refusal(inverter, epoch, policy)
            if reason is not None:
                return reason
            if untrusted():
                return "untrusted_soc"
            self.written_a.pop(inverter.id, None)
            return None

        verified = await async_verified_write_locked(
            address=CHARGE_CURRENT_REG, unit_id=inverter.gateway_unit_id,
            get_transport=lambda: transport, resident=[resident], target=[target], read=read,
            recheck=recheck, mismatch=mismatch, sleep=verify_sleep,
            prepare=prepare if target == 0 else None,
        )
        outcome = verified.result.outcome
        if outcome in ("unchanged", "applied"):
            self.written_a[inverter.id] = current
            self.zero_contradicted.discard(inverter.id)
            self.written_at[inverter.id] = dt_util.utcnow()
            self.written_connection[inverter.id] = transport.connection_epoch
            return IntentResult(outcome=outcome, written_a=current)
        if outcome == "unverified":
            self.written_a.pop(inverter.id, None)
            mismatches.add(inverter.id)
            return IntentResult(outcome=outcome, written_a=current if verified.wrote else None)
        return verified.result
