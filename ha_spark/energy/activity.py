"""Best-effort Activity capture; never an input to operating mode or planning."""

from __future__ import annotations

import asyncio
import json
from calendar import monthrange
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import aiosqlite
from pydantic import JsonValue

from ha_spark.config import Settings, parse_activity_retention
from ha_spark.energy.axle_events import _key
from ha_spark.energy.db_path import table_present
from ha_spark.energy.forecast import load_timezone
from ha_spark.logging import get_logger

if TYPE_CHECKING:
    from ha_spark.api.commands import CommandResult, Kind
    from ha_spark.api.snapshot_v4 import Authority, Mode, SnapshotV4
    from ha_spark.authority import AuthorityState, RequesterKind
    from ha_spark.ha.notices import NoticeKind

log = get_logger(__name__)
_PRUNE_INTERVAL = 24 * 60 * 60
_SCHEMA = """
CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL, code TEXT NOT NULL,
    source_id TEXT NOT NULL UNIQUE, text TEXT NOT NULL, fields TEXT)
"""


@dataclass(frozen=True)
class ActivityEvent:
    at: datetime
    kind: str
    code: str
    source_id: str
    text: str
    fields: dict[str, JsonValue] | None


def retention_cutoff(value: str, now: datetime, timezone: ZoneInfo) -> datetime | None:
    count, unit = parse_activity_retention(value)
    try:
        local = now.astimezone(timezone)
        if unit == "d":
            local -= timedelta(days=count)
        else:
            months = count * 12 if unit == "y" else count
            year, month = divmod(local.year * 12 + local.month - 1 - months, 12)
            if year < 1:
                return None
            local = local.replace(year=year, month=month + 1,
                                  day=min(local.day, monthrange(year, month + 1)[1]))
        return local.astimezone(UTC)
    except OverflowError:
        return None


class ActivityRecorder:
    def __init__(self, path: str, settings: Callable[[], Settings]) -> None:
        self._path = path
        self._settings = settings
        self._queue: asyncio.Queue[ActivityEvent] = asyncio.Queue(maxsize=256)
        self._overflow = False
        self._addon: AuthorityState | None = None
        self._native: Authority | None = None
        self._export_ids: set[str] = set()
        self._task: asyncio.Task[None] | None = None

    def put(self, event: ActivityEvent) -> None:
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            if not self._overflow:
                self._overflow = True
                log.warning("Activity queue full; events dropped")
        else:
            self._overflow = False

    def _mode_change(
        self, at: datetime, store_id: UUID | str, epoch: int, before: Mode, after: Mode,
        requester: RequesterKind | Literal["unknown"], *, seen: bool,
    ) -> None:
        self.put(ActivityEvent(
            at, "mode_change", after, f"mode:{store_id}:{epoch}:{before}:{after}",
            "Mode change", {"from": before, "to": after, "requester": requester, "seen": seen},
        ))

    def addon_state(self, state: AuthorityState | None) -> None:
        try:
            if state is None:
                return
            store_id, mode = state.store_id, state.committed_mode
            previous = self._addon
            self._addon = state
            if (previous is not None and store_id == previous.store_id
                    and mode != previous.committed_mode):
                self._mode_change(datetime.now(UTC), store_id, state.epoch,
                                  previous.committed_mode, mode, state.requester_kind, seen=False)
        except Exception:  # noqa: BLE001 - capture must not change the mode reply or handover
            log.warning("Activity capture failed")

    def native_snapshot(self, v4: SnapshotV4 | None, received_at: datetime) -> None:
        try:
            if v4 is None or v4.owner != "integration":
                return
            authority = v4.authority
            if authority is None or authority.store_state != "ok":
                return
            previous = self._native
            self._native = authority
            if (previous is not None and authority.store_identity == previous.store_identity
                    and authority.mode != previous.mode):
                self._mode_change(received_at, authority.store_identity, authority.epoch,
                                  previous.mode, authority.mode, "unknown", seen=True)
        except Exception:  # noqa: BLE001 - capture must not change the heartbeat reply
            log.warning("Activity capture failed")

    def native_export(self, v4: SnapshotV4 | None) -> None:
        try:
            if v4 is None or v4.owner != "integration":
                return
            ids: set[str] = set()
            for entry in v4.export:
                for row in entry.transitions:
                    if row.id not in ids and row.id not in self._export_ids:
                        self.put(ActivityEvent(
                            row.at, "export", row.kind, f"export:{row.id}", "Export",
                            {"code": row.kind, "window": {
                                "start": row.event.start.isoformat(),
                                "end": row.event.end.isoformat(),
                            }},
                        ))
                    ids.add(row.id)
            self._export_ids = ids
        except Exception:  # noqa: BLE001 - capture must not change the heartbeat reply
            log.warning("Activity capture failed")

    def command_result(self, kind: Kind, result: CommandResult) -> None:
        try:
            self.put(ActivityEvent(
                datetime.now(UTC), "command", result.outcome,
                f"command:{result.session_id}:{result.sequence}", "Command result",
                {"command": kind, "outcome": result.outcome, "reason": result.reason},
            ))
        except Exception:  # noqa: BLE001 - capture must not change command acceptance
            log.warning("Activity capture failed")

    def notification(self, kind: NoticeKind) -> None:
        try:
            self.put(ActivityEvent(
                datetime.now(UTC), "notification", kind, f"notification:{uuid4()}",
                "Notification", {"code": kind},
            ))
        except Exception:  # noqa: BLE001 - capture must not affect the send
            log.warning("Activity capture failed")

    async def _write(self, event: ActivityEvent) -> None:
        async with aiosqlite.connect(self._path) as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(_SCHEMA)
            await db.execute("CREATE INDEX IF NOT EXISTS activity_at ON activity (at)")
            await db.execute(
                "INSERT INTO activity (at, kind, code, source_id, text, fields) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(source_id) DO NOTHING",
                (_key(event.at), event.kind, event.code, event.source_id, event.text,
                 json.dumps(event.fields) if event.fields is not None else None),
            )
            await db.commit()

    async def _prune(self) -> None:
        settings = self._settings()
        value = settings.activity_retention
        if value is None:
            return
        cutoff = retention_cutoff(value, datetime.now(UTC), load_timezone(settings.timezone))
        if cutoff is None or not await asyncio.to_thread(table_present, self._path, "activity"):
            return
        path = await asyncio.to_thread(Path(self._path).resolve)
        async with aiosqlite.connect(path.as_uri() + "?mode=rw", uri=True) as db:
            while True:
                async with db.execute(
                    "DELETE FROM activity WHERE id IN "
                    "(SELECT id FROM activity WHERE at < ? LIMIT 500)",
                    (_key(cutoff),),
                ) as cursor:
                    deleted = cursor.rowcount
                await db.commit()
                if not deleted:
                    return

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        next_prune = loop.time()
        while True:
            if loop.time() >= next_prune:
                next_prune = loop.time() + _PRUNE_INTERVAL
                try:
                    await self._prune()
                except Exception:  # noqa: BLE001 - do not log SQLite errors or row contents
                    log.warning("Activity prune failed")
            try:
                event = await asyncio.wait_for(self._queue.get(), next_prune - loop.time())
            except TimeoutError:
                continue
            try:
                await self._write(event)
            except Exception:  # noqa: BLE001 - drop this event and keep the writer alive
                log.warning("Activity write failed")
            finally:
                self._queue.task_done()

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._queue.join(), timeout=1)
        except TimeoutError:
            pass
        finally:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
