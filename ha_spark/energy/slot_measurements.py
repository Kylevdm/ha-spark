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


# Below this solar elevation (refraction and disc radius included) the sun is down.
SUN_DOWN_DEGREES = -0.833


def _solar_elevation(instant: datetime, latitude: float, longitude: float) -> float:
    """Solar elevation in degrees at a UTC instant (NOAA general solar position)."""
    julian = instant.timestamp() / 86400 + 2440587.5
    t = (julian - 2451545) / 36525
    rad = math.radians
    mean_long = (280.46646 + t * (36000.76983 + t * 0.0003032)) % 360
    anomaly = rad(357.52911 + t * (35999.05029 - 0.0001537 * t))
    ecc = 0.016708634 - t * (0.000042037 + 0.0000001267 * t)
    centre = (math.sin(anomaly) * (1.914602 - t * (0.004817 + 0.000014 * t))
              + math.sin(2 * anomaly) * (0.019993 - 0.000101 * t)
              + math.sin(3 * anomaly) * 0.000289)
    true_long = mean_long + centre
    omega = rad(125.04 - 1934.136 * t)
    app_long = rad(true_long - 0.00569 - 0.00478 * math.sin(omega))
    mean_obliq = 23 + (26 + (21.448 - t * (46.815 + t * (0.00059 - t * 0.001813))) / 60) / 60
    obliq = rad(mean_obliq + 0.00256 * math.cos(omega))
    decl = math.asin(math.sin(obliq) * math.sin(app_long))
    y = math.tan(obliq / 2) ** 2
    mean_rad = rad(mean_long)
    eqtime = 4 * math.degrees(
        y * math.sin(2 * mean_rad) - 2 * ecc * math.sin(anomaly)
        + 4 * ecc * y * math.sin(anomaly) * math.cos(2 * mean_rad)
        - 0.5 * y * y * math.sin(4 * mean_rad) - 1.25 * ecc * ecc * math.sin(2 * anomaly)
    )
    minutes = instant.hour * 60 + instant.minute + instant.second / 60
    solar_minutes = (minutes + eqtime + 4 * longitude) % 1440
    hour_angle = rad(solar_minutes / 4 - 180)
    lat = rad(latitude)
    cos_zenith = (math.sin(lat) * math.sin(decl)
                  + math.cos(lat) * math.cos(decl) * math.cos(hour_angle))
    return math.degrees(math.asin(max(-1.0, min(1.0, cos_zenith))))


def sun_down(start: datetime, latitude: float, longitude: float) -> bool:
    """True when the sun is below the horizon at a half-hour's start, middle and end.

    Coordinates are decimal degrees (north and east positive). Non-finite or
    out-of-range coordinates are never treated as night.
    """
    if not all(math.isfinite(value) for value in (latitude, longitude)):
        return False
    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        return False
    instant = start.astimezone(UTC)
    return all(
        _solar_elevation(instant + offset, latitude, longitude) < SUN_DOWN_DEGREES
        for offset in (timedelta(0), HALF_HOUR / 2, HALF_HOUR)
    )
