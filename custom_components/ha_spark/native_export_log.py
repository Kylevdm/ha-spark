"""Pure append-once, acknowledgement and trim rules for export transitions.

The log is durable evidence of verified export lifecycle steps, never a write
permission. Trimming runs before every append so a save can never fail on the
store's caps; an append failure can never block a write.
"""

import logging
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from .authority_store import AuthorityState, EventIdentity, ExportTransition
from .native_export import latest_record

log = logging.getLogger(__name__)

MAX_TOTAL = 1024
MAX_PER_INVERTER = 64
# Rows offered per inverter per snapshot: 8 inverters x 8 rows keeps the worst-case
# heartbeat inside its 64 KiB cap, and oldest-first means acks always make progress.
SNAPSHOT_PER_INVERTER = 8
TransitionKind = Literal[
    "accepted", "armed", "started", "cleanup_verified", "aborted", "clock_hold", "tripped",
    "unverified", "refused",
]
# The ``refused`` reason that marks an event whose supervision the owner ended (#1034).
# A kind and a reason text every release since 0.33 can load, so a downgrade keeps the
# store readable; it only forgets the mark.
OWNER_ENDED = "owner_ended"


def same_event(first: EventIdentity, second: EventIdentity) -> bool:
    return (first.direction == second.direction and first.start == second.start
            and first.end == second.end)


def open_hold(
    rows: Sequence[ExportTransition], inverter_id: str, event: EventIdentity,
) -> bool:
    """The event's last arm did not verify, and nothing logged since has settled it.

    Only a later row settles a hold: a verified ``armed`` or ``started``, or a terminal
    ``aborted`` or ``tripped``. What was logged before the hold never does (#1039).
    """
    held = False
    for row in rows:
        if row.inverter_id != inverter_id or not same_event(row.event, event):
            continue
        if row.kind == "unverified":
            held = True
        elif row.kind in ("armed", "started", "aborted", "tripped"):
            held = False
    return held


def held_at_start(
    rows: Sequence[ExportTransition], now: datetime,
) -> tuple[tuple[str, EventIdentity], ...]:
    """Each (inverter, event) with an open hold whose event has started."""
    held = dict.fromkeys((row.inverter_id, row.event) for row in rows
                         if row.kind == "unverified" and row.event.start <= now)
    return tuple(pair for pair in held if open_hold(rows, *pair))


def verified_record(state: AuthorityState, inverter_id: str, event: EventIdentity) -> bool:
    """The inverter's record is a verified window for this event.

    A log written before #1039 can lack the ``armed`` row of a repeated arm; the
    record then settles the hold.
    """
    record = latest_record(state.export_records, inverter_id)
    return (record is not None and same_event(record.event, event)
            and record.state in ("armed", "active", "preserved"))


def never_arms(
    state: AuthorityState, inverter_id: str, event: EventIdentity, now: datetime,
) -> bool:
    """A held event that was aborted, or that has started while still held (#406, #1039).

    The second case holds from the start itself, so a pass or a restart that comes
    before the sweep logs the abort can't arm the event either.
    """
    rows = state.export_transitions
    return held_aborted(rows, inverter_id, event) or (
        event.start <= now and open_hold(rows, inverter_id, event)
        and not verified_record(state, inverter_id, event))


def held_aborted(
    rows: Sequence[ExportTransition], inverter_id: str, event: EventIdentity,
) -> bool:
    """A held (``unverified``) event that was then logged ``aborted`` (#406, review M2).

    The held notice promised an abort if the arm did not verify; once that abort
    is logged the event never arms again, under any supervision and across
    restarts (the log is durable; acknowledged rows outlive the event's start).
    """
    held = False
    for row in rows:
        if row.inverter_id != inverter_id or not same_event(row.event, event):
            continue
        if row.kind == "unverified":
            held = True
        elif row.kind == "aborted" and held:
            # Only an abort after the hold latches: an earlier, unheld abort
            # never gains durable blocking semantics retroactively.
            return True
    return False


def owner_ended(rows: Sequence[ExportTransition], event: EventIdentity) -> bool:
    """The owner ended this event's supervision, so the opt-in never takes it up again.

    Not a trip: it refuses automatic supervision only. The owner may still supervise
    the event by hand, which leaves this mark in place until the event ends.
    """
    return any(row.kind == "refused" and row.reason == OWNER_ENDED
               and same_event(row.event, event) for row in rows)


def _latch_evidence(rows: Sequence[ExportTransition], now: datetime) -> set[UUID]:
    """Row ids of holds, held aborts and owner ends whose event has not ended; trim keeps them."""
    held: set[tuple[str, datetime, datetime, str]] = set()
    pinned: set[UUID] = set()
    for row in rows:
        if row.event.end <= now:
            continue
        key = (row.inverter_id, row.event.start, row.event.end, row.event.direction)
        if row.kind == "unverified":
            held.add(key)
            pinned.add(row.id)
        elif row.kind == "aborted" and key in held:
            pinned.add(row.id)
        elif row.kind == "refused" and row.reason == OWNER_ENDED:
            pinned.add(row.id)
    return pinned


def visible(rows: Sequence[ExportTransition], inverter_id: str) -> tuple[ExportTransition, ...]:
    """The snapshot's oldest unacknowledged rows, in order, bounded per snapshot."""
    return tuple(row for row in rows if row.inverter_id == inverter_id
                 and row.kind != "refused" and not row.acked)[:SNAPSHOT_PER_INVERTER]


def _within(
    rows: Sequence[ExportTransition], *, reserve: int, reserve_inverter: str | None,
) -> tuple[bool, str | None]:
    if len(rows) + reserve > MAX_TOTAL:
        return False, None
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.inverter_id] = counts.get(row.inverter_id, 0) + 1
    if reserve_inverter is not None:
        counts[reserve_inverter] = counts.get(reserve_inverter, 0) + reserve
    for inverter_id, count in counts.items():
        if count > MAX_PER_INVERTER:
            return False, inverter_id
    return True, None


def trim(
    rows: Sequence[ExportTransition], now: datetime, *,
    reserve: int = 0, reserve_inverter: str | None = None,
) -> tuple[tuple[ExportTransition, ...], int]:
    """Prune ended refusals/acked rows, then evict refusals before lifecycle evidence.

    Returns the kept rows and how many unacknowledged rows were dropped.
    """
    kept = [row for row in rows
            if not ((row.acked or row.kind == "refused") and row.event.end <= now)]
    # A hold, its abort (review M2) and an owner end are safety evidence until their
    # event ends: evict them only when nothing else is left to drop (at most three
    # rows per live event; the per-inverter cap would need 21 such events at once).
    pinned = _latch_evidence(kept, now)
    dropped_unacked = 0
    while True:
        within, over = _within(kept, reserve=reserve, reserve_inverter=reserve_inverter)
        if within:
            break
        index = next((i for i, row in enumerate(kept)
                      if row.kind == "refused" and row.id not in pinned
                      and (over is None or row.inverter_id == over)), None)
        if index is None:
            index = next((i for i, row in enumerate(kept)
                          if row.acked and row.id not in pinned), None)
        if index is None:
            index = next((i for i, row in enumerate(kept)
                          if row.id not in pinned
                          and (over is None or row.inverter_id == over)), None)
            if index is None:
                index = (next((i for i, row in enumerate(kept)
                               if row.inverter_id == over), 0) if over is not None else 0)
            if not kept[index].acked:
                dropped_unacked += 1
        del kept[index]
    return tuple(kept), dropped_unacked


def with_append(
    state: AuthorityState, *, inverter_id: str, event: EventIdentity,
    kind: TransitionKind, at: datetime, reason: str | None = None,
    cleared: bool | None = None, transition_id: UUID | None = None,
    source: Literal["manual", "automatic"] = "manual",
) -> AuthorityState:
    """Append once per kind, acceptance source or refusal reason, trimming first.

    Two exceptions keep the order true, since the last of a hold and a verified arm
    decides (#1039). An abort that settles an open hold is always logged, even after an
    earlier abort. A repeated ``unverified`` or ``armed`` that changes the outcome moves
    its row to the end, keeping its id and acknowledgement, so it sends no new notice.
    """
    logged = next((row for row in state.export_transitions
                   if row.inverter_id == inverter_id and row.kind == kind
                   and same_event(row.event, event)
                   and (kind != "refused" or row.reason == reason)
                   and (kind != "accepted" or row.source == source)), None)
    if logged is not None:
        held = open_hold(state.export_transitions, inverter_id, event)
        if (kind == "armed" and held or kind == "unverified" and not held
                and not held_aborted(state.export_transitions, inverter_id, event)):
            return state.model_copy(update={"export_transitions": (
                *(row for row in state.export_transitions if row is not logged),
                logged.model_copy(update={"at": at})), "last_changed_at": at})
        if not (kind == "aborted" and held):
            return state
    rows, dropped = trim(state.export_transitions, at, reserve=1,
                         reserve_inverter=inverter_id)
    if kind == "refused" and reason != OWNER_ENDED:
        kept_ids = {row.id for row in rows}
        if any(row.kind != "refused" and row.id not in kept_ids
               for row in with_pruned(state, at).export_transitions):
            return state  # A refusal must never displace lifecycle evidence.
    if dropped:
        log.warning("Dropped unacknowledged export transitions at the log cap")
    row = ExportTransition(
        inverter_id=inverter_id, id=transition_id or uuid4(), event=event, at=at,
        kind=kind, reason=reason, cleared=cleared, source=source,
    )
    return state.model_copy(update={
        "export_transitions": rows + (row,), "last_changed_at": at,
    })


def with_acks(
    state: AuthorityState, ids: Iterable[str], now: datetime,
) -> AuthorityState:
    """Mark only matching rows acked; delete acked rows whose event has ended."""
    known = set(ids)
    changed = False
    kept: list[ExportTransition] = []
    for row in state.export_transitions:
        if str(row.id) in known and not row.acked:
            row = row.model_copy(update={"acked": True})
            changed = True
        if (row.acked or row.kind == "refused") and row.event.end <= now:
            changed = True
            continue
        kept.append(row)
    if not changed:
        return state
    return state.model_copy(update={
        "export_transitions": tuple(kept), "last_changed_at": now,
    })


def with_pruned(state: AuthorityState, now: datetime) -> AuthorityState:
    """Delete ended refusals and acknowledged lifecycle rows."""
    kept = tuple(row for row in state.export_transitions
                 if not ((row.acked or row.kind == "refused") and row.event.end <= now))
    if len(kept) == len(state.export_transitions):
        return state
    return state.model_copy(update={
        "export_transitions": kept, "last_changed_at": now,
    })
