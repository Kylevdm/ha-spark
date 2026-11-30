"""Shared half-hour boundaries and recorder measurements for both ledgers."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict

from ha_spark.energy.forecast import load_timezone
from ha_spark.energy.onboarding import ENERGY_FACTORS, POWER_FACTORS, SUPPORTED_UNITS

HALF_HOUR = timedelta(minutes=30)
REQUIRED = ("grid_import", "grid_export", "solar_generation", "battery_charge", "battery_discharge")
COMPONENTS = (*REQUIRED, "ev_charge", "v2l")
# How late the first tick of a slot may land and still capture that slot.
BOUNDARY_TOLERANCE = timedelta(minutes=5)
# How long an unsaved day waits before the next join attempt (in memory only;
# a restart may retry at once).
RETRY_DELAY = timedelta(hours=1)
# Beyond HA's short-term statistics retention a day can no longer be joined.
STATS_RETENTION = timedelta(days=10)
# HA compiles statistics a few minutes after each period (hourly ones after
# the hour), so a day is first joined only this long after it closes: an
# earlier join would read the last slots as substituted and exclude the day.
SETTLE_DELAY = timedelta(hours=1)


class Measurement(BaseModel):
    """A true zero retains its evidence; a missing measurement never becomes one."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)
    kwh: float
    provenance: Literal["measured", "hourly_spread", "substituted", "absent"]


def slot_start(now: datetime) -> datetime:
    """Half-hour boundary as an unambiguous UTC instant (also on DST days)."""
    return now.replace(minute=now.minute // 30 * 30, second=0, microsecond=0).astimezone(UTC)


def day_bounds(day: date, timezone: str) -> tuple[datetime, datetime]:
    """UTC boundaries preserve 46/50-slot household-clock DST days."""
    tz = load_timezone(timezone)
    return (datetime.combine(day, time.min, tz).astimezone(UTC),
            datetime.combine(day + timedelta(days=1), time.min, tz).astimezone(UTC))


def measurement_series(
    five_minute: list[dict[str, object]], hourly: list[dict[str, object]],
    unit: str, invert: bool = False, timezone: str = "UTC",
) -> dict[datetime, Measurement]:
    """Convert recorder rows to half-hours, without scaling partial coverage."""
    if unit not in POWER_FACTORS and unit not in ENERGY_FACTORS:
        raise ValueError(
            f"Unsupported unit {unit!r}; need one of {sorted(SUPPORTED_UNITS)}"
        )
    power = unit in POWER_FACTORS
    factor = (POWER_FACTORS if power else ENERGY_FACTORS)[unit] * (-1 if invert else 1)

    def converted(rows: list[dict[str, object]], duration: float) -> dict[datetime, float]:
        result = {}
        for row in rows:
            try:
                start = datetime.fromtimestamp(float(row["start"]) / 1000, UTC)  # type: ignore[arg-type]
                value = float(row["mean" if power else "change"]) * factor  # type: ignore[arg-type]
                if math.isfinite(value):
                    result[start] = value * duration if power else value
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                continue
        return result

    fine = converted(five_minute, 1 / 12)
    coarse = converted(hourly, 1)
    # Spread only whole hourly-only hours, then join on the household slot grid.
    # A :15/:45-offset household slot may span two recorder hours.
    coarse_ticks = {
        hour + timedelta(minutes=5 * i): value / 12
        for hour, value in coarse.items()
        if not any(hour <= t < hour + timedelta(hours=1) for t in fine)
        for i in range(12)
    }
    tz = load_timezone(timezone)
    starts = {slot_start(t.astimezone(tz)) for t in fine.keys() | coarse_ticks.keys()}
    result = {}
    for start in sorted(starts):
        ticks = [start + timedelta(minutes=5 * i) for i in range(6)]
        if all(t in fine for t in ticks):
            result[start] = Measurement(kwh=sum(fine[t] for t in ticks), provenance="measured")
        elif all(t in coarse_ticks for t in ticks):
            result[start] = Measurement(kwh=sum(coarse_ticks[t] for t in ticks),
                                        provenance="hourly_spread")
    return result
