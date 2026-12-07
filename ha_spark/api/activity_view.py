"""Read-only Activity projection from recorded plan asks, Axle and Activity events.

``slots`` includes the recorded native mode label, when available. ``soc``
compares overnight plan and trusted actual percentages from the same slot rows,
oldest first, with nulls for gaps. Learning evidence stays in storage.

``events`` contains:
- {at, kind: "mode_change", from, to, requester: cli|ingress|system|unknown, seen: bool}
  Native changes have an unknown requester and are labelled "seen at" the receipt time.

- {at, kind: "export", code: ExportTransition.kind, window: {start, end}}
  The transition's event bounds identify its export window.
- {at, kind: "command", command: code, outcome: CommandResult.outcome, reason: code|null}
  Terminal outcomes: applied, unchanged, deferred, refused, unverified, failed.
- {at, kind: "notification", code}
No session id, sequence, user id, notification title or body.
"""

from __future__ import annotations

import asyncio
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

import aiosqlite
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from ha_spark.api.snapshot_v4 import Mode, Window
from ha_spark.energy.axle_events import AxleEvent, AxleEventStore, _key
from ha_spark.energy.db_path import table_present
from ha_spark.energy.readiness_ledger import ReadinessLedger, SlotRecord
from ha_spark.logging import get_logger

log = get_logger(__name__)
_NATIVE_MODES = frozenset(("observe", "protect", "optimise", "unknown"))
_MODES = frozenset(("observe", "protect", "optimise", "authority_unknown"))


class ModeChange(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    from_mode: Mode = Field(alias="from")
    to: Mode
    requester: Literal["cli", "ingress", "system", "unknown"]
    seen: bool


ActivityCode = Annotated[str, Field(pattern=r"^[a-z0-9_]{1,64}$")]


class ExportFields(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    code: ActivityCode
    window: Window


class CommandFields(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    command: ActivityCode
    outcome: ActivityCode
    reason: ActivityCode | None


class NotificationFields(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    code: ActivityCode


_EVENT_FIELDS: dict[str, type[BaseModel]] = {
    "mode_change": ModeChange, "export": ExportFields, "command": CommandFields,
    "notification": NotificationFields,
}


def _aware(instant: datetime) -> datetime:
    if instant.utcoffset() is None:
        raise ValueError("naive record instant")
    return instant.astimezone(UTC)


def slot_payload(row: SlotRecord, tz: ZoneInfo) -> dict[str, JsonValue]:
    """Project a slot's ask: export, charge, charge_unrecorded, hold, or none.

    An in-window ask with no recorded current is charge_unrecorded, not a zero rate.
    """
    if row.export_kw > 0:
        ask = "export"
    elif row.charge_window_fraction > 0 and row.charge_current_a is None:
        ask = "charge_unrecorded"
    elif (row.charge_window_fraction > 0 and row.charge_current_a is not None
          and row.charge_current_a > 0):
        ask = "charge"
    elif row.hold_state == "held":
        ask = "hold"
    else:
        ask = "none"
    return {
        "slot_start": _aware(row.slot_start).astimezone(tz).isoformat(),
        "operating_mode": row.operating_mode if row.operating_mode in _MODES else "other",
        "native_mode": (row.native_mode if row.native_mode in _NATIVE_MODES
                        or row.native_mode is None else "unknown"),
        "ask": ask,
        "charge_window_fraction": row.charge_window_fraction,
        "charge_current_a": row.charge_current_a,
        "export_kw": row.export_kw,
        "hold_state": row.hold_state,
        "import_rate": row.import_rate,
        "export_rate": row.export_rate,
        "event_rate": row.event_rate,
    }


def axle_payload(event: AxleEvent, tz: ZoneInfo) -> dict[str, JsonValue]:
    return {
        "direction": event.direction,
        "start": event.start.astimezone(tz).isoformat(),
        "end": event.end.astimezone(tz).isoformat(),
        "accepted_at": event.accepted_at.astimezone(tz).isoformat(),
        "committed_kwh": event.committed_kwh,
        "rate_gbp_kwh": event.rate_gbp_kwh,
        "cancelled_at": (event.cancelled_at.astimezone(tz).isoformat()
                         if event.cancelled_at is not None else None),
        "stop_reason": event.stop_reason,
    }


def slot_rows(
    rows: list[SlotRecord], start: datetime, end: datetime, tz: ZoneInfo,
) -> list[JsonValue]:
    ordered = sorted(rows, key=lambda row: _aware(row.slot_start), reverse=True)
    if any(not start <= _aware(row.slot_start) < end for row in ordered):
        raise ValueError("record instant outside read bounds")
    return [slot_payload(row, tz) for row in ordered]


def soc_payload(row: SlotRecord, tz: ZoneInfo) -> dict[str, JsonValue]:
    actual = (100 * row.start_energy_kwh / row.capacity_kwh
              if row.start_energy_kwh is not None and row.capacity_kwh > 0 else None)
    return {
        "at": _aware(row.slot_start).astimezone(tz).isoformat(),
        "planned_pct": row.overnight_soc_pct,
        "actual_pct": actual if actual is not None and math.isfinite(actual) else None,
    }


def axle_rows(rows: list[AxleEvent], tz: ZoneInfo) -> list[JsonValue]:
    ordered = sorted(rows, key=lambda row: row.start.astimezone(UTC), reverse=True)
    return [axle_payload(row, tz) for row in ordered]


def activity_payload(
    day: date, start: datetime, end: datetime, now: datetime, tz: ZoneInfo,
    slots: list[JsonValue] | None, first: datetime | None, axle: list[JsonValue] | None,
    events: list[JsonValue] | None, *, soc: list[JsonValue] | None = None,
) -> dict[str, JsonValue]:
    """Assemble the day and independent source states; None means unavailable."""
    local_start, local_end = start.astimezone(tz), end.astimezone(tz)
    return {
        "day": {
            "date": day.isoformat(), "start": local_start.isoformat(), "end": local_end.isoformat(),
            "older": (day - timedelta(days=1)).isoformat()
            if slots is not None and first is not None and first < start and day > date.min
            else None,
            "newer": (day + timedelta(days=1)).isoformat() if day < now.astimezone(tz).date()
            else None,
        },
        "sources": {
            "readiness_slots": "ok" if slots is not None else "unavailable",
            "axle_events": "ok" if axle is not None else "unavailable",
            "activity": "ok" if events is not None else "unavailable",
        },
        "slots": slots or [], "axle_events": axle or [], "events": events or [],
        "soc": soc or [],
    }


async def read_slots(
    path: str, start: datetime, end: datetime, tz: ZoneInfo,
) -> tuple[list[JsonValue] | None, datetime | None, list[JsonValue]]:
    try:
        if await asyncio.to_thread(table_present, path, "readiness_slots"):
            ledger = ReadinessLedger(path)
            rows = await ledger.slots(start, end)
            first = await ledger.first_slot_start()
            return (
                slot_rows(rows, start, end, tz),
                _aware(first) if first is not None else None,
                [soc_payload(row, tz) for row in sorted(rows, key=lambda r: _aware(r.slot_start))],
            )
    except Exception:  # noqa: BLE001 - corrupt/unreadable evidence degrades this source only
        pass
    log.warning("Readiness slots read failed")
    return None, None, []


async def read_axle(
    path: str, start: datetime, end: datetime, tz: ZoneInfo,
) -> list[JsonValue] | None:
    try:
        if await asyncio.to_thread(table_present, path, "axle_events"):
            rows = await AxleEventStore(path).events(start, end)
            return axle_rows(rows, tz)
    except Exception:  # noqa: BLE001 - corrupt/unreadable evidence degrades this source only
        pass
    log.warning("Axle events read failed")
    return None


async def read_events(
    path: str, start: datetime, end: datetime, tz: ZoneInfo,
) -> list[JsonValue] | None:
    try:
        if not await asyncio.to_thread(table_present, path, "activity"):
            return None
        resolved = await asyncio.to_thread(Path(path).resolve)
        placeholders = ", ".join("?" for _ in _EVENT_FIELDS)
        async with aiosqlite.connect(resolved.as_uri() + "?mode=ro", uri=True) as db:
            async with db.execute(
                "SELECT at, kind, fields FROM activity "  # noqa: S608 - placeholders only
                f"WHERE at >= ? AND at < ? AND kind IN ({placeholders}) ORDER BY at DESC, id DESC",
                (_key(start), _key(end), *_EVENT_FIELDS),
            ) as cursor:
                rows = await cursor.fetchall()
        events: list[JsonValue] = []
        for stamp, kind, raw in rows:
            instant = _aware(datetime.fromisoformat(stamp))
            if _key(instant) != stamp:
                raise ValueError("invalid Activity timestamp")
            fields = _EVENT_FIELDS[kind].model_validate_json(raw)
            payload = fields.model_dump(mode="json", by_alias=True)
            if isinstance(fields, ExportFields):
                payload["window"] = {
                    "start": fields.window.start.astimezone(tz).isoformat(),
                    "end": fields.window.end.astimezone(tz).isoformat(),
                }
            events.append({"at": instant.astimezone(tz).isoformat(), "kind": kind, **payload})
    except Exception:  # noqa: BLE001 - only this source degrades; no row contents in logs
        log.warning("Activity read failed")
        return None
    return events


async def read_activity(
    path: str, day: date, start: datetime, end: datetime, now: datetime, tz: ZoneInfo,
) -> dict[str, JsonValue]:
    (slots, first, soc), axle, events = await asyncio.gather(
        read_slots(path, start, min(end, now), tz), read_axle(path, start, end, tz),
        read_events(path, start, end, tz),
    )
    return activity_payload(day, start, end, now, tz, slots, first, axle, events, soc=soc)
