"""Keep the weekly balancing interval across restarts without persisting partial evidence.

A full seen during a balancing window is published only at its close, so it
cannot cancel its own charge. Pack evidence can also see a full outside a window.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from math import isfinite
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

from ha_spark.api.snapshot_v4 import BankCellSafety, BankPackTelemetry, PackTelemetry
from ha_spark.config import Settings
from ha_spark.energy.soc_integrity import SocMeasurement
from ha_spark.energy.topology import Topology
from ha_spark.logging import get_logger

log = get_logger(__name__)

BALANCING_INTERVAL = timedelta(days=7)
FULL_HOLD = timedelta(hours=2)
PACK_FULL_HOLD = timedelta(minutes=10)
MAX_SAMPLE_GAP = timedelta(seconds=90)
FULL_CELL_V = 3.50
TAPER_C = 0.05
RECORD_FILE = "ha_spark_balancing.json"

FullEvidence = Literal["soc_hold", "pack_telemetry"]
PackMembership = frozenset[tuple[str, str]]


class BalancingRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    first_seen_at: datetime
    last_full_at: datetime | None = None
    evidence: FullEvidence | None = None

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


def pack_sample_full(
    pack_telemetry: Mapping[str, BankPackTelemetry] | None,
    topology: Topology | None,
    now: datetime,
    max_age_s: float,
) -> bool:
    """Require fresh high cells and a positive net taper in every accepted bank."""
    try:
        if (not isinstance(pack_telemetry, Mapping) or not isinstance(topology, Topology)
                or not topology.banks or now.utcoffset() is None or not isfinite(max_age_s)):
            return False
        for bank in topology.banks:
            block = pack_telemetry.get(bank.id)
            if not isinstance(block, BankPackTelemetry) or not block.packs:
                return False
            capacity, voltage = bank.usable_capacity_kwh, bank.nominal_voltage_v
            if not (isfinite(capacity) and capacity > 0 and isfinite(voltage) and voltage > 0):
                return False
            c_ah = capacity * 1000 / voltage
            net = 0.0
            for pack in block.packs.values():
                if not isinstance(pack, PackTelemetry) or pack.trust != "trusted":
                    return False
                current, highest, read_at = pack.current_a, pack.max_cell_v, pack.read_at
                if (current is None or isinstance(current, bool) or not isfinite(current)
                        or highest is None or not isfinite(highest) or highest < FULL_CELL_V
                        or read_at is None
                        or not 0 <= (now - read_at).total_seconds() <= max_age_s):
                    return False
                lowest = pack.min_cell_v
                if lowest is not None and (not isfinite(lowest) or lowest > highest):
                    return False
                net += current
            # Ignore floating-point residue when signed currents cancel.
            if not (isfinite(c_ah) and isfinite(net) and round(net, 6) > 0
                    and net <= TAPER_C * c_ah):
                return False
    except Exception:
        return False
    return True


def cells_watched(
    cell_safety: Mapping[str, BankCellSafety] | None,
    telemetry: Mapping[str, BankPackTelemetry] | None,
) -> bool:
    """The v10 cell safety proof (#996 D8), for a snapshot already within 300 s.

    A sample counts as full only when the block covers every bank whose telemetry the
    sample uses, each watching, or unavailable only because no cell voltages are mapped.
    No block (absent, invalid and dropped, or empty), a missing bank, a stop, a closed
    gate or an invalid mapping fails the proof; it never falls back to an older rule.
    """
    if cell_safety is None or not telemetry:
        return False
    for bank_id in telemetry:
        status = cell_safety.get(bank_id)
        if status is None:
            return False
        if status.state == "watching":
            continue
        if status.state == "unavailable" and status.reason == "no_cell_voltages":
            continue
        return False
    return True


class FullChargeEvaluator:
    """Accumulate uninterrupted holds; downtime and unreadable evidence cannot count."""

    def __init__(self) -> None:
        self._streak_start: datetime | None = None
        self._previous_sample: datetime | None = None
        self._window_full: tuple[datetime, FullEvidence] | None = None
        self._window_end: datetime | None = None
        self._pack_start: datetime | None = None
        self._previous_pack: datetime | None = None
        self._pack_membership: PackMembership | None = None
        self._pack_reported = False

    def observe(
        self,
        now: datetime,
        measurement: SocMeasurement | None,
        *,
        in_balancing_window: bool,
        battery_power_readable: bool,
        charge_current_verified: bool,
        interrupted: bool,
        window_end: datetime | None = None,
    ) -> tuple[datetime, FullEvidence] | None:
        if not in_balancing_window:
            self._streak_start = self._previous_sample = None
            # A suppressed current is not a window close.
            if self._window_end is None or now < self._window_end:
                return None
            full = self._window_full
            self._window_full = self._window_end = None
            return full

        if window_end is not None and (self._window_full is None or self._window_end is None):
            self._window_end = window_end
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
        if self._window_full is None and now - self._streak_start >= FULL_HOLD:
            self._window_full = (now, "soc_hold")
        return None

    def reset_pack_streak(self) -> None:
        self._pack_start = self._previous_pack = None
        self._pack_membership = None
        self._pack_reported = False

    def observe_packs(
        self, now: datetime, qualifies: bool, *, membership: PackMembership,
        in_balancing_window: bool,
    ) -> datetime | None:
        if not qualifies or not membership:
            self.reset_pack_streak()
            return None

        now = now.astimezone(UTC)
        if (self._pack_start is None or self._previous_pack is None
                or membership != self._pack_membership
                or not timedelta(0) <= now - self._previous_pack <= MAX_SAMPLE_GAP):
            self._pack_start = now
            self._pack_reported = False
        self._previous_pack = now
        self._pack_membership = membership
        if self._pack_reported or now - self._pack_start < PACK_FULL_HOLD:
            return None

        self._pack_reported = True
        if not in_balancing_window and self._window_full is None and self._window_end is None:
            return now
        if self._window_full is None:
            self._window_full = (now, "pack_telemetry")
        return None


def record_full(
    settings: Settings, record: BalancingRecord, full_at: datetime, evidence: FullEvidence,
) -> BalancingRecord:
    updated = BalancingRecord(
        first_seen_at=record.first_seen_at, last_full_at=full_at, evidence=evidence,
    )
    if save_record(settings, updated):
        return updated
    log.warning("Full charge not recorded; keeping the previous balancing interval")
    return record
