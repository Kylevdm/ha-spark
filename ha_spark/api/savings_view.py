"""Pure Home savings projection from measured Energy ledger rows."""

import math
from collections.abc import Sequence
from datetime import datetime
from typing import Literal, TypedDict
from zoneinfo import ZoneInfo

from ha_spark.energy.axle_events import AxleEvent
from ha_spark.energy.energy_ledger import LedgerSlot
from ha_spark.energy.stats import RangeStats, summarise

SavingsPeriod = Literal["week", "month", "all"]
PERIODS: tuple[SavingsPeriod, ...] = ("week", "month", "all")


class SavingsRange(TypedDict):
    range: SavingsPeriod
    start: str | None
    end: str | None
    battery_savings: float | None
    actual_cost: float | None
    no_battery_cost: float | None
    axle_earnings: float | None
    free_session_value: float | None
    coverage_pct: float | None


def empty_range(period: SavingsPeriod) -> SavingsRange:
    return {
        "range": period, "start": None, "end": None, "battery_savings": None,
        "actual_cost": None, "no_battery_cost": None, "axle_earnings": None,
        "free_session_value": None, "coverage_pct": None,
    }


def free_session_value(slots: RangeStats) -> float | None:
    """Value priced free import at the base tariff, without changing either cost."""
    if not slots.totals.priced_slots:
        return None
    total = sum(
        inputs.free_import_kwh * inputs.rates.import_rate
        for bucket in slots.buckets
        if ((cost := bucket.cost) is not None and (inputs := cost.inputs) is not None
            and inputs.rates.import_rate is not None)
    )
    return total if math.isfinite(total) else None


def savings_range(
    period: SavingsPeriod, rows: Sequence[LedgerSlot], start: datetime, end: datetime,
    tz: ZoneInfo, events: Sequence[AxleEvent], event_rows: Sequence[LedgerSlot],
) -> SavingsRange:
    """Match Statistics' headline costs, then use slot costs for free-session value."""
    stats = summarise(rows, start, end, tz, "month" if period == "all" else "day",
                      events, event_rows=event_rows)
    slots = summarise(rows, start, end, tz, "slot", events, event_rows=event_rows)
    credits = [credit for _, credit in stats.axle_earnings_by_day]
    earnings = (math.nan if None in credits else
                sum((credit for credit in credits if credit is not None), 0.0))
    return {
        "range": period, "start": start.astimezone(tz).isoformat(),
        "end": end.astimezone(tz).isoformat(),
        "battery_savings": stats.totals.battery_savings,
        "actual_cost": stats.totals.actual_cost,
        "no_battery_cost": stats.totals.no_battery_cost,
        "axle_earnings": earnings if math.isfinite(earnings) else None,
        "free_session_value": free_session_value(slots),
        "coverage_pct": 100 * stats.totals.cost_coverage,
    }
