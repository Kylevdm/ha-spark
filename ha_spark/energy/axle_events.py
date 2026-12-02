"""Record accepted Axle lifecycle facts, without supervising or issuing exports.

The store freezes acceptance evidence. Delivery and earnings are read-time
statistics so later ledger fills can complete an event without repricing it.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple, Self

import aiosqlite
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from ha_spark.energy.db_path import db_exists
from ha_spark.energy.energy_ledger import EnergyLedger, LedgerSlot
from ha_spark.energy.export_store import ExportEventStore
from ha_spark.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from ha_spark.api.snapshot_v4 import SnapshotV4
    from ha_spark.config import Settings
    from ha_spark.energy.readiness_ledger import PlanRevision

log = get_logger(__name__)
StopReason = Literal["aborted", "tripped", "unverified"]
Identity = tuple[str, datetime, datetime]
# Allow two normal minute ticks for a native acceptance and its corresponding replan.
ACCEPTANCE_MAX_DELAY = timedelta(minutes=2)
_RECENT_READ_LIMIT = 64
_SCHEMA = """
CREATE TABLE IF NOT EXISTS axle_events (
    event_id TEXT PRIMARY KEY,
    direction TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    accepted_at TEXT NOT NULL,
    committed_kwh REAL,
    rate_gbp_kwh REAL NOT NULL,
    cancelled_at TEXT,
    stop_reason TEXT
)
"""
_READS_SCHEMA = """
CREATE TABLE IF NOT EXISTS axle_event_reads (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    event_id TEXT
)
"""


def _key(instant: datetime) -> str:
    return instant.astimezone(UTC).isoformat(timespec="microseconds")


def _event_id(identity: Identity) -> str:
    direction, start, end = identity
    return f"{direction}|{start.astimezone(UTC).isoformat()}|{end.astimezone(UTC).isoformat()}"


class AxleEvent(BaseModel):
    """An accepted window and its immutable commitment and rate evidence."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)
    direction: Literal["export"] = "export"
    start: AwareDatetime
    end: AwareDatetime
    accepted_at: AwareDatetime
    committed_kwh: float | None = Field(default=None, ge=0)
    rate_gbp_kwh: float = Field(ge=0)
    cancelled_at: AwareDatetime | None = None
    stop_reason: StopReason | None = None

    @model_validator(mode="after")
    def _valid_window(self) -> Self:
        if self.end.astimezone(UTC) <= self.start.astimezone(UTC):
            raise ValueError("Invalid Axle event window")
        return self


class _Stop(NamedTuple):
    event_id: str
    reason: StopReason


class _Read(NamedTuple):
    at: datetime
    event_id: str | None


_Fact = AxleEvent | _Stop | _Read

# The pre-notice commit gives up quickly on a locked database; record_tick retries.
_PRE_NOTICE_BUSY_TIMEOUT_S = 0.1


class AxleEventStore:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path

    async def _record(
        self, facts: tuple[AxleEvent | _Stop, ...], reads: tuple[_Read, ...],
        *, busy_timeout: float = 5.0,
    ) -> None:
        async with aiosqlite.connect(self.db_path, timeout=busy_timeout) as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(_SCHEMA)
            await db.execute(_READS_SCHEMA)
            if reads:
                await db.executemany(
                    "INSERT INTO axle_event_reads (at, event_id) VALUES (?, ?)",
                    [(_key(read.at), read.event_id) for read in reads],
                )
                await db.execute(
                    "DELETE FROM axle_event_reads WHERE id NOT IN ("
                    "SELECT id FROM axle_event_reads ORDER BY at DESC, id DESC LIMIT ?)",
                    (_RECENT_READ_LIMIT,),
                )
            for event in (fact for fact in facts if isinstance(fact, AxleEvent)):
                event_id = _event_id((event.direction, event.start, event.end))
                accepted, end = _key(event.accepted_at), _key(event.end)
                # A native acceptance can arrive after the subsequent supplier read.
                async with db.execute(
                    "SELECT MIN(at) FROM axle_event_reads "
                    "WHERE at > ? AND at < ? AND event_id IS NOT ?", (accepted, end, event_id),
                ) as cursor:
                    row = await cursor.fetchone()
                cancelled = row[0] if row is not None else None
                await db.execute(
                    "INSERT INTO axle_events (event_id, direction, start, end, accepted_at, "
                    "committed_kwh, rate_gbp_kwh, cancelled_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(event_id) DO NOTHING",
                    (event_id, event.direction, _key(event.start), end, accepted,
                     event.committed_kwh, event.rate_gbp_kwh, cancelled),
                )
            for fact in facts:
                if isinstance(fact, _Stop):
                    await db.execute(
                        "UPDATE axle_events SET stop_reason = ? "
                        "WHERE event_id = ? AND stop_reason IS NULL", (fact.reason, fact.event_id),
                    )
            for read in reads:
                stamp = _key(read.at)
                await db.execute(
                    "UPDATE axle_events SET cancelled_at = ? WHERE cancelled_at IS NULL "
                    "AND accepted_at < ? AND end > ? AND event_id IS NOT ?",
                    (stamp, stamp, stamp, read.event_id),
                )
            await db.commit()

    async def events(self, start: datetime, end: datetime) -> list[AxleEvent]:
        """Read windows overlapping [start, end), without creating a store."""
        if _key(end) <= _key(start) or not await asyncio.to_thread(db_exists, self.db_path):
            return []
        path = await asyncio.to_thread(Path(self.db_path).resolve)
        async with aiosqlite.connect(path.as_uri() + "?mode=ro", uri=True) as db:
            db.row_factory = sqlite3.Row
            async with db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = ? AND name = ?", ("table", "axle_events"),
            ) as cursor:
                if await cursor.fetchone() is None:
                    return []
            async with db.execute(
                "SELECT direction, start, end, accepted_at, committed_kwh, rate_gbp_kwh, "
                "cancelled_at, stop_reason FROM axle_events WHERE start < ? AND end > ? "
                "ORDER BY start, end", (_key(end), _key(start)),
            ) as cursor:
                rows = await cursor.fetchall()
        return await asyncio.to_thread(
            lambda: [AxleEvent.model_validate(dict(row)) for row in rows],
        )


async def window_evidence(
    db_path: str, start: datetime, end: datetime,
) -> tuple[list[AxleEvent], list[LedgerSlot]]:
    """Events overlapping [start, end) plus the ledger rows their windows need outside it.

    Read-only. Raises when either store is unreadable, so callers fail closed.
    """
    events = await AxleEventStore(db_path).events(start, end)
    active = [event for event in events if event.cancelled_at is None]
    first = min((event.start for event in active), default=start)
    last = max((event.end for event in active), default=end)
    ledger = EnergyLedger(db_path)
    earlier = await ledger.slots(first, start) if first < start else []
    later = await ledger.slots(end, last) if last > end else []
    return events, [*earlier, *later]


def _accept(
    identity: Identity, at: datetime, rate: float, revision: PlanRevision | None,
) -> AxleEvent:
    intent = revision.run.plan.charge_intent if revision is not None else None
    export = intent.export if intent is not None else None
    direction, start, end = identity
    committed = None
    try:
        if export is not None and _event_id(export.event_identity) == _event_id(identity):
            committed = sum(kw * 0.5 for _, kw in zip(
                export.selected_slots, export.slot_export_kw, strict=True,
            ))
    except (TypeError, ValueError):  # Unusable commitment evidence; keep the acceptance.
        committed = None
    return AxleEvent.model_validate({
        "direction": direction, "start": start, "end": end, "accepted_at": at,
        "committed_kwh": committed, "rate_gbp_kwh": rate,
    })


class AxleEventRecorder:
    """Hold lifecycle facts across snapshot acks and transient SQLite failures."""

    def __init__(self, *, read_retirement: Callable[[Settings], str | None]) -> None:
        self._read_retirement = read_retirement
        self._pending: dict[tuple[str, str], _Fact] = {}
        self._first_tick = True
        # Acceptances already stored, so a lingering sidecar or re-offered row costs no write.
        self._stored: deque[str] = deque(maxlen=256)

    def _keep(self, kind: str, key: str, fact: _Fact) -> None:
        if kind == "accepted" and key in self._stored:
            return
        self._pending.setdefault((kind, key), fact)
        if len(self._pending) > 1024:  # Two full native snapshots' worth of retry evidence.
            self._pending.pop(next(iter(self._pending)))

    def capture_native(
        self, snapshot: SnapshotV4 | None, settings: Settings, revision: PlanRevision | None,
        *, now: datetime,
    ) -> None:
        """Copy inert lifecycle facts before the existing notice pass can ack them."""
        if snapshot is None or snapshot.owner != "integration":
            return
        try:
            rows = sorted((row for entry in snapshot.export for row in entry.transitions),
                          key=lambda row: row.at)
        except Exception:  # Never raise into the control loop.
            log.warning("Axle event recording failed")
            return
        for row in rows:
            if row.event.direction != "export":
                continue
            try:
                identity = ("export", row.event.start, row.event.end)
                event_id = _event_id(identity)
                if row.kind == "accepted":
                    contemporaneous = revision
                    if revision is not None and (
                        max(now.astimezone(UTC), revision.issued_at.astimezone(UTC))
                        - row.at.astimezone(UTC) > ACCEPTANCE_MAX_DELAY
                    ):
                        contemporaneous = None
                    self._keep("accepted", event_id, _accept(
                        identity, row.at, settings.axle_event_rate_gbp_kwh, contemporaneous,
                    ))
                elif row.kind in ("aborted", "tripped", "unverified"):
                    self._keep("stop", event_id, _Stop(event_id, row.kind))
            except Exception:
                log.warning("Axle event recording failed")

    def capture_read(self, settings: Settings, revision: PlanRevision | None) -> None:
        """Keep only actual, trusted Axle reads, never a disabled source's None."""
        if settings.export_event_provider != "axle" or revision is None:
            return
        try:
            inputs = revision.run.inputs
            if inputs.flexibility_event_trusted:
                event = inputs.flexibility_event
                read = _Read(
                    revision.issued_at, _event_id(event.identity) if event is not None else None,
                )
                self._keep("read", revision.revision_id, read)
        except Exception:
            log.warning("Axle event recording failed")

    async def commit_lifecycle(self, settings: Settings) -> None:
        """Best-effort commit of captured lifecycle facts before the notice pass."""
        try:
            # Fail fast on a locked database: the notice pass must not wait on recording.
            await self._commit_pending(
                settings, lifecycle_only=True, busy_timeout=_PRE_NOTICE_BUSY_TIMEOUT_S,
            )
        except Exception:
            log.warning("Axle event recording failed")

    async def record_tick(
        self, settings: Settings, now: datetime, revision: PlanRevision | None, integration: bool,
    ) -> None:
        """Read the legacy sidecar off-loop and persist queued facts in one transaction.

        ``integration`` is the scheduler's initial retirement check. Its marker
        reader rechecks before opening the sidecar and before queueing evidence.
        """
        first_tick = self._first_tick
        self._first_tick = False
        try:
            if not integration:
                await self._capture_legacy(settings, now, revision, stale=first_tick)
            await self._commit_pending(settings)
        except Exception:
            log.warning("Axle event recording failed")

    async def _commit_pending(
        self, settings: Settings, *, lifecycle_only: bool = False, busy_timeout: float = 5.0,
    ) -> None:
        batch = tuple((key, fact) for key, fact in self._pending.items()
                      if not lifecycle_only or not isinstance(fact, _Read))
        if not batch:
            return
        # A background tick can overlap the flush; lifecycle writes are idempotent.
        await AxleEventStore(settings.db_path)._record(
            tuple(fact for _, fact in batch if not isinstance(fact, _Read)),
            tuple(fact for _, fact in batch if isinstance(fact, _Read)),
            busy_timeout=busy_timeout,
        )
        for key, fact in batch:
            if self._pending.get(key) is fact:
                self._pending.pop(key)
            if key[0] == "accepted" and key[1] not in self._stored:
                self._stored.append(key[1])

    def _is_retired(self, settings: Settings) -> bool:
        return self._read_retirement(settings) is not None

    def _load_verified_export(self, settings: Settings) -> tuple[str, datetime] | None:
        # Check in the worker, not before it is scheduled: the site may have retired.
        if self._is_retired(settings):
            return None
        # The async-shaped sidecar reader performs synchronous file I/O.
        return asyncio.run(ExportEventStore(settings.db_path).load())

    async def _capture_legacy(
        self, settings: Settings, now: datetime, revision: PlanRevision | None, *, stale: bool,
    ) -> None:
        try:
            verified = await asyncio.to_thread(self._load_verified_export, settings)
            if verified is None or await asyncio.to_thread(self._is_retired, settings):
                return
            raw_id, _ = verified
            direction, raw_start, raw_end = raw_id.split("|", 2)
            identity = (
                direction, datetime.fromisoformat(raw_start), datetime.fromisoformat(raw_end),
            )
            if now >= identity[2]:  # A leftover sidecar after its window is not an acceptance.
                return
            # A sidecar already present at startup has no timestamp or prior plan evidence.
            accepted_at = max(now, revision.issued_at) if revision is not None else now
            self._keep("accepted", _event_id(identity), _accept(
                identity, accepted_at, settings.axle_event_rate_gbp_kwh,
                None if stale else revision,
            ))
        except Exception:
            log.warning("Axle event recording failed")
