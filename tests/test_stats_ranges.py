"""Calendar statistics on constructed ledger rows."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from ha_spark.energy.energy_ledger import ComponentFlow, LedgerSlot
from ha_spark.energy.readiness_measurements import COMPONENTS
from ha_spark.energy.stats import clamp_end, range_bounds, summarise

LONDON = ZoneInfo("Europe/London")


@pytest.mark.parametrize(("kind", "first", "stop"), [
    ("week", date(2026, 8, 31), date(2026, 9, 7)),
    ("month", date(2026, 9, 1), date(2026, 10, 1)),
    ("year", date(2026, 1, 1), date(2027, 1, 1)),
])
def test_range_bounds_follow_household_calendar(kind, first, stop):
    start, end = range_bounds(kind, date(2026, 9, 1), LONDON)
    assert start == datetime.combine(first, datetime.min.time(), LONDON).astimezone(UTC)
    assert end == datetime.combine(stop, datetime.min.time(), LONDON).astimezone(UTC)


def test_all_starts_in_earliest_slots_household_month():
    earliest = datetime(2026, 8, 31, 23, 30, tzinfo=UTC)  # September on the household clock
    start, end = range_bounds("all", date(2026, 10, 3), LONDON, first_slot=earliest)
    assert start == datetime(2026, 8, 31, 23, tzinfo=UTC)
    assert end == datetime(2026, 10, 3, 23, tzinfo=UTC)


@pytest.mark.parametrize(("day", "count"), [(date(2026, 3, 29), 46), (date(2026, 10, 25), 50)])
def test_range_buckets_keep_real_dst_slots(day, count):
    start, end = range_bounds("day", day, LONDON)
    slots = summarise([], start, end, LONDON, "slot")
    assert len(slots.buckets) == count
    assert len({b.start.astimezone(UTC) for b in slots.buckets}) == count
    assert summarise([], start, end, LONDON, "day").totals.total_slots == count
    assert summarise([], start, end, LONDON, "month").totals.total_slots == count


@pytest.mark.parametrize(("day", "count", "slots"), [
    (date(2026, 3, 29), 23, 46), (date(2026, 10, 25), 25, 50),
])
def test_hour_buckets_follow_the_household_clock(day, count, slots):
    start, end = range_bounds("day", day, LONDON)
    hours = summarise([], start, end, LONDON, "hour")
    assert len(hours.buckets) == count
    assert hours.totals.total_slots == slots
    labels = [bucket.start.isoformat() for bucket in hours.buckets]
    assert len(set(labels)) == count  # the repeated hour labels twice, distinctly
    if day == date(2026, 10, 25):  # the repeated hour appears with both offsets
        assert "2026-10-25T01:00:00+01:00" in labels
        assert "2026-10-25T01:00:00+00:00" in labels
    else:  # the skipped hour never appears
        assert "2026-03-29T01:00:00+00:00" not in labels


@pytest.mark.parametrize(("zone", "day", "before", "change", "after"), [
    pytest.param("Australia/Lord_Howe", date(2026, 10, 4), "+10:30",
                 [(2, "+11:00", 0, 30)], "+11:00", id="lord-howe-spring"),
    pytest.param("Australia/Lord_Howe", date(2026, 4, 5), "+11:00",
                 [(1, "+10:30", 1, 30)], "+10:30", id="lord-howe-autumn"),
    pytest.param("Europe/London", date(2026, 10, 25), "+01:00",
                 [(1, "+00:00", 1, 60)], "+00:00", id="london-autumn"),
])
def test_hour_buckets_split_at_wall_hours_and_offset_changes(zone, day, before, change, after):
    tz = ZoneInfo(zone)
    start, end = range_bounds("day", day, tz)
    step = timedelta(minutes=30)
    count = (end - start) // step
    # Distinct readings expose slots assigned to the wrong hour.
    imported = list(range(1, count + 1))
    rows = [priced_row(start + i * step, kwh) for i, kwh in enumerate(imported)]

    hours = summarise(rows, start, end, tz, "hour")
    labels = [(h, before, 0, 60) for h in range(2)] + change
    labels += [(h, after, 0, 60) for h in range(change[-1][0] + 1, 24)]
    cursor = start
    for bucket, (hour, offset, fold, minutes) in zip(hours.buckets, labels, strict=True):
        stop = cursor + timedelta(minutes=minutes)
        assert bucket.start.isoformat() == f"{day}T{hour:02d}:00:00{offset}"
        assert bucket.start.fold == fold
        assert bucket.totals.total_slots == bucket.totals.covered_slots == minutes // 30
        assert bucket.totals.energy.components_kwh["grid_import"] == sum(
            imported[(cursor - start) // step:(stop - start) // step]
        )
        cursor = stop
    assert cursor == end
    assert hours.totals.energy.components_kwh["grid_import"] == sum(imported)
    assert hours.totals == summarise(rows, start, end, tz, "slot").totals


def test_hour_bucket_ends_at_offset_change_before_next_whole_hour():
    # Pyongyang jumped from 23:30 to midnight; the range continues past the transition.
    tz = ZoneInfo("Asia/Pyongyang")
    start = datetime(2018, 5, 4, 14, 30, tzinfo=UTC)
    change = start + timedelta(minutes=30)
    end = change + timedelta(hours=1)
    hours = summarise([priced_row(start, 2), priced_row(change, 3)], start, end, tz, "hour")
    assert [b.start.isoformat() for b in hours.buckets] == [
        "2018-05-04T23:00:00+08:30", "2018-05-05T00:00:00+09:00",
    ]
    assert [b.totals.total_slots for b in hours.buckets] == [1, 2]
    assert [b.totals.energy.components_kwh["grid_import"] for b in hours.buckets] == [2, 3]


def test_hour_buckets_price_and_total_like_slot_resolution():
    start = datetime(2026, 3, 30, 23, tzinfo=UTC)  # March 31 on the household clock
    end = start + timedelta(hours=1)
    rows = [priced_row(start, 2), priced_row(start + timedelta(minutes=30), 3)]
    hours = summarise(rows, start, end, LONDON, "hour")
    assert hours.totals == summarise(rows, start, end, LONDON, "slot").totals
    assert len(hours.buckets) == 1
    hour = hours.buckets[0]
    assert hour.start == datetime(2026, 3, 31, 0, tzinfo=LONDON)
    assert hour.totals.energy.components_kwh["grid_import"] == 5
    assert hour.totals.covered_slots == 2
    assert hour.totals.actual_cost == 1.25
    assert not hour.totals.partial


def test_day_and_hour_buckets_mark_partial_coverage():
    start = datetime(2026, 3, 30, 23, tzinfo=UTC)
    end = start + timedelta(hours=1)
    rows = [priced_row(start, 2)]  # one of the range's two half-hours
    for resolution in ("hour", "day"):
        stats = summarise(rows, start, end, LONDON, resolution)
        assert stats.buckets[0].totals.covered_slots == 1
        assert stats.buckets[0].totals.total_slots == 2
        assert stats.buckets[0].totals.partial


def test_an_open_half_hour_is_not_a_missing_measurement():
    # At 12:10 with all 24 closed slots covered, today's bar is usage so far:
    # neither its day bucket nor its open hour bucket is partial (#753 review).
    midnight = datetime(2026, 9, 1, tzinfo=LONDON).astimezone(UTC)
    now = midnight + timedelta(hours=12, minutes=10)
    step = timedelta(minutes=30)
    rows = [priced_row(midnight + i * step, 2) for i in range(24)]
    day = summarise(rows, midnight, now, LONDON, "day")
    assert [bucket.totals.total_slots for bucket in day.buckets] == [24]
    assert day.buckets[0].totals.covered_slots == 24
    assert not day.buckets[0].totals.partial
    assert day.buckets[0].totals.cost_coverage == 1  # today is priced so far, no U
    # The range still spans up to now, open half-hour included.
    assert day.totals.total_slots == 25
    hours = summarise(rows, midnight, now, LONDON, "hour")
    assert hours.buckets[-1].totals.total_slots == 0  # the open hour is no gap
    assert not hours.buckets[-1].totals.partial
    # A genuinely missing closed slot still marks the day partial.
    gap = summarise(rows[:23], midnight, now, LONDON, "day")
    assert gap.buckets[0].totals.covered_slots == 23
    assert gap.buckets[0].totals.partial


def priced_row(start, imported, provenance="boundary"):
    return LedgerSlot(
        slot_start=start, house_load_kwh=1, base_load_kwh=1, import_rate=.25, export_rate=.125,
        components={name: ComponentFlow(
            kwh=imported if name == "grid_import" else 0, provenance=provenance,
        ) for name in COMPONENTS},
    )


def test_long_month_range_keeps_rows_after_household_offset_changes():
    start, _ = range_bounds("year", date(1847, 1, 1), LONDON)  # Started on local mean time.
    end, _ = range_bounds("year", date(1849, 1, 1), LONDON)
    when = datetime(1848, 1, 1, tzinfo=UTC)
    stats = summarise([priced_row(when, 2)], start, end, LONDON, "month")
    assert stats.totals.energy.components_kwh["grid_import"] == 2
    assert stats.totals.actual_cost == .5


@pytest.mark.parametrize("resolution", ["day", "month"])
def test_bucket_and_range_totals_sum_covered_slots(resolution):
    start = datetime(2026, 3, 30, 23, tzinfo=UTC)  # March 31 on the household clock
    next_day = start + timedelta(days=1)
    end = next_day + timedelta(hours=1)
    rows = [priced_row(start, 2), priced_row(next_day, 3, "hourly_backfill"),
            priced_row(next_day + timedelta(minutes=30), 4)]
    slots = summarise(rows, start, end, LONDON, "slot")
    aggregate = summarise(rows, start, end, LONDON, resolution)
    assert aggregate.totals == slots.totals
    assert [bucket.start.day for bucket in aggregate.buckets] == (
        [31, 1] if resolution == "day" else [1, 1]
    )
    assert [b.totals.energy.components_kwh["grid_import"] for b in aggregate.buckets] == [2, 7]
    assert [b.totals.actual_cost for b in aggregate.buckets] == [.5, 1]
    assert [b.totals.no_battery_cost for b in aggregate.buckets] == [.25, .25]
    assert [b.totals.battery_savings for b in aggregate.buckets] == [-.25, -.75]
    assert aggregate.totals.energy_coverage == 3 / 50
    assert aggregate.totals.cost_coverage == 2 / 50
    assert aggregate.buckets[1].totals.lower_resolution


def test_hour_totals_count_uncovered_flows_but_not_uncovered_load():
    start = datetime(2026, 12, 18, 0, tzinfo=UTC)
    measured = ComponentFlow(kwh=2, provenance="boundary")
    overnight = LedgerSlot(
        slot_start=start, components={
            "grid_import": measured, "battery_charge": measured,
            "solar_generation": ComponentFlow(reason="missed_boundary"),
        },
    )
    daytime = LedgerSlot(
        slot_start=start + timedelta(minutes=30), house_load_kwh=1, base_load_kwh=1,
        import_rate=.25, export_rate=.125,
        components={
            "grid_import": measured, "battery_charge": measured,
            "solar_generation": ComponentFlow(kwh=3, provenance="boundary"),
        },
    )
    hour = summarise([overnight, daytime], start, start + timedelta(hours=1), LONDON, "hour")
    totals = hour.buckets[0].totals.energy
    assert totals.components_kwh["grid_import"] == 4
    assert totals.components_kwh["battery_charge"] == 4
    assert totals.components_kwh["solar_generation"] == 3
    assert totals.house_load_kwh == 1
    assert hour.buckets[0].totals.covered_slots == 1


def test_happy_hour_before_the_range_prices_its_second_half_hour_alike():
    # A booking 23:30-00:30 (winter, so household time is UTC): a request starting at
    # midnight prices 00:00 as the wider request does, without counting 23:30.
    session = datetime(2026, 1, 11, 23, 30, tzinfo=UTC)
    rows = [priced_row(session + i * timedelta(minutes=30), 10).model_copy(update={
        "import_session": "happy_hour", "session_id": "hh", "session_start": session,
        "session_end": session + timedelta(hours=1),
    }) for i in range(2)]
    midnight = session + timedelta(minutes=30)
    end = midnight + timedelta(minutes=30)
    wide = summarise(rows, session, end, LONDON, "slot")
    for resolution in ("slot", "day", "month"):
        narrow = summarise(rows, midnight, end, LONDON, resolution)
        assert narrow.totals.total_slots == 1
        assert narrow.totals.priced_slots == 1
        assert narrow.totals.energy.components_kwh["grid_import"] == 10
        assert narrow.totals.actual_cost == wide.buckets[1].totals.actual_cost


def test_rollback_across_midnight_never_gives_a_negative_bucket():
    # Newfoundland's 1988 double-daylight rollback at 00:01 repeated part of 29 October.
    tz = ZoneInfo("America/St_Johns")
    start = datetime(1988, 10, 30, 2, tzinfo=UTC)
    stats = summarise([], start, start + timedelta(minutes=30), tz, "day")
    assert [b.totals.total_slots for b in stats.buckets] == [1]
    assert stats.buckets[0].start.date() == date(1988, 10, 29)


def test_clamp_end_matches_history_at_every_edge() -> None:
    """``min(stop, now)`` as ``/api/history`` does, once the period has started (#620)."""
    start = datetime(2026, 9, 1, tzinfo=LONDON)
    end = datetime(2026, 9, 2, tzinfo=LONDON)
    noon = datetime(2026, 9, 1, 12, tzinfo=LONDON)
    assert clamp_end(start, end, noon) == noon.astimezone(UTC)
    assert clamp_end(start, end, start) == start.astimezone(UTC)  # starts now: empty
    assert clamp_end(start, end, end + timedelta(days=3)) == end.astimezone(UTC)  # past
    assert clamp_end(start, end, start - timedelta(hours=1)) == end.astimezone(UTC)  # future


def test_hour_coverage_sums_to_the_day_across_a_45_minute_zone_rollback():
    # Chatham falls back 03:45 +13:45 -> 02:45 +12:45: a 45-minute bucket and a
    # 15-minute repeat must not lose the slot that straddles the change.
    tz = ZoneInfo("Pacific/Chatham")
    start, end = range_bounds("day", date(2026, 4, 5), tz)
    count = (end - start) // timedelta(minutes=30)
    rows = [priced_row(start + i * timedelta(minutes=30), 1) for i in range(count)]
    hours = summarise(rows, start, end, tz, "hour")
    day = summarise(rows, start, end, tz, "day")
    assert sum(b.totals.total_slots for b in hours.buckets) == count == 50
    assert day.buckets[0].totals.total_slots == count
    assert all(b.totals.covered_slots == b.totals.total_slots for b in hours.buckets)
