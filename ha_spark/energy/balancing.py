"""Keep the weekly balancing interval across restarts without persisting partial evidence.

Only the window's close can publish a full charge, so a full cannot cancel its own
window. Taper evidence belongs to the existing SoC trust check, not to this evaluator.
"""

from __future__ import annotations

import json
import os
import tempfile
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

from ha_spark.config import Settings
from ha_spark.energy.soc_integrity import SocMeasurement
from ha_spark.logging import get_logger

log = get_logger(__name__)

BALANCING_INTERVAL = timedelta(days=7)
FULL_HOLD = timedelta(hours=2)
MAX_SAMPLE_GAP = timedelta(seconds=90)
RECORD_FILE = "ha_spark_balancing.json"


class BalancingRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    first_seen_at: datetime
    last_full_at: datetime | None = None
    evidence: Literal["soc_hold"] | None = None

    @field_validator("first_seen_at", "last_full_at", mode="before")
    @classmethod
    def _utc_date(cls, value: object) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise ValueError("Expected an aware ISO 8601 timestamp")
        try:
            return value.astimezone(UTC)
        except OverflowError as exc:
            raise ValueError("Timestamp is out of range in UTC") from exc


def _record_path(settings: Settings) -> Path:
    return Path(settings.db_path).parent / RECORD_FILE


def load_record(settings: Settings, now: datetime) -> BalancingRecord:
    """Keep the first-seen anchor even if only the last-full evidence is unusable."""
    try:
        data = json.loads(_record_path(settings).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Record is not an object")
        first_seen = BalancingRecord.model_validate({
            **data, "last_full_at": None, "evidence": None,
        })
        if first_seen.first_seen_at > now:
            raise ValueError("First-seen timestamp is in the future")
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RecursionError):
        log.warning("Balancing charge record unreadable or invalid; starting fresh")
    else:
        try:
            record = BalancingRecord.model_validate(data)
            if record.last_full_at is not None and record.last_full_at > now:
                raise ValueError("Last-full timestamp is in the future")
            if record.last_full_at is None and record.evidence is not None:
                raise ValueError("Evidence has no last-full timestamp")
            return record
        except ValueError:
            log.warning("Balancing charge record has invalid last-full evidence; ignoring it")
            return first_seen

    record = BalancingRecord(first_seen_at=now)
    save_record(settings, record)
    return record


def save_record(settings: Settings, record: BalancingRecord) -> bool:
    """Replace the previous record only after writing the complete new one."""
    path = _record_path(settings)
    temporary: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False,
        ) as stream:
            temporary = stream.name
            stream.write(record.model_dump_json())
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        return True
    except (OSError, ValueError):
        log.warning("Saving balancing charge record failed")
        return False
    finally:
        if temporary is not None:
            with suppress(OSError):
                Path(temporary).unlink(missing_ok=True)


def balancing_due(record: BalancingRecord, now: datetime, *, enabled: bool) -> bool:
    return enabled and now - (record.last_full_at or record.first_seen_at) >= BALANCING_INTERVAL


class FullChargeEvaluator:
    """Accumulate one uninterrupted hold; downtime and unreadable evidence cannot count."""

    def __init__(self) -> None:
        self._in_window = False
        self._streak_start: datetime | None = None
        self._previous_sample: datetime | None = None
        self._full_seen_at: datetime | None = None

    def observe(
        self,
        now: datetime,
        measurement: SocMeasurement | None,
        *,
        in_balancing_window: bool,
        battery_power_readable: bool,
        charge_current_verified: bool,
        interrupted: bool,
    ) -> datetime | None:
        if not in_balancing_window:
            full_at = self._full_seen_at if self._in_window else None
            self._in_window = False
            self._streak_start = self._previous_sample = self._full_seen_at = None
            return full_at

        self._in_window = True
        if not (
            measurement is not None and measurement.ok and measurement.soc_now >= 100.0
            and battery_power_readable and charge_current_verified and not interrupted
        ):
            self._streak_start = self._previous_sample = None
            return None

        now = now.astimezone(UTC)
        if (
            self._streak_start is None or self._previous_sample is None
            or not timedelta(0) <= now - self._previous_sample <= MAX_SAMPLE_GAP
        ):
            self._streak_start = now
        self._previous_sample = now
        if self._full_seen_at is None and now - self._streak_start >= FULL_HOLD:
            self._full_seen_at = now
        return None


def record_full(
    settings: Settings, record: BalancingRecord, full_at: datetime, evidence: Literal["soc_hold"],
) -> BalancingRecord:
    updated = BalancingRecord(
        first_seen_at=record.first_seen_at, last_full_at=full_at, evidence=evidence,
    )
    if save_record(settings, updated):
        return updated
    log.warning("Full charge not recorded; keeping the previous balancing interval")
    return record
