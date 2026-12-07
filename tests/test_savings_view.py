"""Pure #857 coverage, pricing context and free-session valuation."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import ha_spark.api.savings_view as view
from ha_spark.energy.axle_events import AxleEvent
from ha_spark.energy.readiness_measurements import HALF_HOUR
from ha_spark.energy.stats import summarise
from tests.test_stats_cost import happy_hour, row

TZ = ZoneInfo("Europe/London")
START = datetime(2026, 3, 30, tzinfo=UTC) - timedelta(hours=1)


@pytest.fixture
def priced_passes(monkeypatch):
    counts = []

    def track(rows, start, end, tz, resolution, events, *, event_rows):
        result = summarise(rows, start, end, tz, resolution, events, event_rows=event_rows)
        counts.append((resolution, result.totals.priced_slots))
        return result

    monkeypatch.setattr(view, "summarise", track)
    return counts


def session_rows(start):
    # 12 + 6 kWh in the booking hour: only 4 kWh is free in the second half.
    session = happy_hour(start)
    return [
        row(start, imported=12, house=12, solar=0, exported=0, **session),
        row(start + HALF_HOUR, imported=6, house=6, solar=0, exported=0, **session),
        row(start + 2 * HALF_HOUR, imported=2, house=2, solar=0, exported=0,
            import_session="free_electricity", import_rate=0.5),
        row(start + 3 * HALF_HOUR, import_rate=None, import_session="free_electricity",
            exclusions=("partial_session_slot",)),
    ]


@pytest.mark.parametrize("period,headline", [("week", "day"), ("month", "day"), ("all", "month")])
@pytest.mark.parametrize("lead", [False, True])
def test_free_sessions_are_separate_from_battery_savings(period, headline, lead, priced_passes):
    booking = START - HALF_HOUR
    start = START if lead else booking
    result = view.savings_range(period, session_rows(booking), start, booking + 4 * HALF_HOUR,
                                TZ, [], [])
    assert result["free_session_value"] == (4 if lead else 16) * 0.25 + 2 * 0.5
    assert result["battery_savings"] == 0  # Same import with and without the battery.
    assert result["actual_cost"] == result["no_battery_cost"] == 0.5
    assert result["coverage_pct"] == (100 * (2 / 3) if lead else 75)
    assert priced_passes == [(headline, 2 if lead else 3), ("slot", 2 if lead else 3)]


@pytest.mark.parametrize("rate", [None, 1e308])
def test_free_session_value_null_when_unpriced_or_overflowed(rate, priced_passes):
    rows = [row(START, imported=2, house=2, solar=0, exported=0,
                import_session="free_electricity", import_rate=rate)]
    result = view.savings_range("week", rows, START, START + HALF_HOUR, TZ, [], [])
    assert result["free_session_value"] is None
    count = int(rate is not None)
    assert priced_passes == [("day", count), ("slot", count)]


def test_unknown_axle_day_makes_range_earnings_unknown(priced_passes):
    end = START + 2 * HALF_HOUR
    event = AxleEvent(start=START, end=end, accepted_at=START, rate_gbp_kwh=1, committed_kwh=2)
    # The second half-hour is missing, so this window has no estimate.
    result = view.savings_range("month", [row(START)], START, end, TZ, [event], [])
    assert result["axle_earnings"] is None
    assert result["coverage_pct"] == 0
    assert priced_passes == [("day", 0), ("slot", 0)]
