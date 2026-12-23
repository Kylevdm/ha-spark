"""The durable record of the cell safety check (#995, #959 D6). Strict, and read back.

Each stopped bank's trigger and end, and the last gap summaries. A file that is missing,
can't be read, isn't valid or is from a newer version is a lost record: ``async_load``
returns None and the caller stops every checked bank. It is never read as "no stops".

Nothing here logs or publishes a stored value or an exception's text.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from .cell_safety import UNKNOWN_END_MAX, GapSummary, Stop, StopReason, Trigger
from .const import DOMAIN
from .topology import SafeId

MAX_SUMMARIES = 60
VERSION = 1
# A window's end is at most a day, a pad and a repeated hour after its trigger.
_MAX_END = UNKNOWN_END_MAX + timedelta(hours=2)
# A trigger later than this is not a clock that was stepped back a little: it is not valid.
_MAX_FUTURE = timedelta(hours=1)
_EARLIEST = datetime(2020, 1, 1, tzinfo=UTC)

CellVolts = Annotated[float, Field(strict=True, gt=0, lt=5, allow_inf_nan=False)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class StoredStop(_Record):
    reason: StopReason
    at: AwareDatetime
    pack_id: SafeId | None
    volts: CellVolts | None
    end: AwareDatetime | None
    known: Annotated[bool, Field(strict=True)]


class StoredSummary(_Record):
    bank_id: SafeId
    pack_id: SafeId
    gap_v: CellVolts
    at: AwareDatetime
    highest_v: CellVolts
    minutes: Annotated[float, Field(strict=True, ge=0, le=3000, allow_inf_nan=False)]


class StoredCells(_Record):
    stops: dict[SafeId, StoredStop]
    summaries: Annotated[list[StoredSummary], Field(max_length=MAX_SUMMARIES)]


@dataclass(frozen=True)
class Saved:
    """What one file holds, and the exact data it was read from or written as."""

    stops: dict[str, Stop]
    summaries: tuple[tuple[str, GapSummary], ...]
    data: dict[str, Any]


def as_data(stops: dict[str, Stop], summaries: tuple[tuple[str, GapSummary], ...]
            ) -> dict[str, Any]:
    """The file's contents, as JSON reads them back."""
    return {
        "stops": {bank: {
            "reason": s.trigger.reason, "at": s.trigger.at.isoformat(),
            "pack_id": s.trigger.pack_id, "volts": s.trigger.volts,
            "end": s.end.isoformat() if s.end is not None else None, "known": s.known,
        } for bank, s in stops.items()},
        "summaries": [{
            "bank_id": bank, "pack_id": g.pack_id, "gap_v": g.gap_v, "at": g.at.isoformat(),
            "highest_v": g.highest_v, "minutes": g.minutes,
        } for bank, g in summaries],
    }


def _moment(at: datetime, now: datetime) -> datetime:
    """An absurd time would raise later, where the window rules take it apart."""
    if not _EARLIEST <= at <= now + _MAX_FUTURE:
        raise ValueError("invalid_cell_store")
    return at.astimezone(UTC)


def _stop(record: StoredStop, now: datetime) -> Stop:
    end = record.end
    if (record.known and end is None
            or end is not None and not record.at < end <= record.at + _MAX_END):
        raise ValueError("invalid_cell_store")
    # The reason decides whether a pack and a voltage belong to the stop, by the
    # add-on's own rule; one that doesn't fit is a lost record like any other.
    if ((record.pack_id is None) != (record.reason == "record_lost")
            or (record.volts is None) != (record.reason in ("no_reading", "record_lost"))):
        raise ValueError("invalid_cell_store")
    return Stop(Trigger(record.reason, _moment(record.at, now), record.pack_id, record.volts), end,
                record.known)


class CellStore:
    """One entry's file. The caller runs one save at a time."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self.hass = hass
        self.key = f"{DOMAIN}.cell_safety.{entry_id}"

    def _store(self) -> Store[dict[str, Any]]:
        return Store(self.hass, VERSION, self.key, atomic_writes=True)

    async def async_load(self, now: datetime) -> Saved | None:
        """The saved record, or None when it is lost, whatever the cause."""
        try:
            raw = await self._store().async_load()
            if not isinstance(raw, dict):
                return None
            record = StoredCells.model_validate(raw)
            return Saved(
                {bank: _stop(stop, now) for bank, stop in record.stops.items()},
                tuple((s.bank_id, GapSummary(
                    s.pack_id, s.gap_v, _moment(s.at, now), s.highest_v, s.minutes))
                      for s in record.summaries),
                raw)
        except Exception:
            return None

    async def async_save(self, data: dict[str, Any]) -> bool:
        """Write, then read back and compare, as the supply guard does."""
        try:
            await self._store().async_save(data)
            return await self._store().async_load() == data
        except Exception:
            return False

    async def async_remove(self) -> None:
        await self._store().async_remove()
