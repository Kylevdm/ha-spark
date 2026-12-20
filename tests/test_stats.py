"""Pure statistics on half-hour rows; absent measurements never count as zero."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from ha_spark.energy.energy_ledger import ComponentFlow, LedgerSlot
from ha_spark.energy.readiness_measurements import day_bounds
from ha_spark.energy.stats import compute_stats

TZ = ZoneInfo("Europe/London")
START = datetime(2026, 11, 1, tzinfo=UTC)
HALF_HOUR = timedelta(minutes=30)


@pytest.mark.parametrize(("day", "count"), [
    (date(2026, 2, 1), 48),
    (date(2026, 3, 29), 46),
    (date(2026, 10, 25), 50),
])
def test_household_day_has_real_half_hours(day, count):
    start, end = day_bounds(day, TZ.key)
    result = compute_stats([], start, end, TZ)
    assert len(result.buckets) == count
    assert all(bucket.start.date() == day for bucket in result.buckets)
    assert [b.start.astimezone(UTC) for b in result.buckets] == [
        start + i * HALF_HOUR for i in range(count)
    ]
    assert result.energy_coverage == 0
    assert result.totals.house_load_kwh is None


@pytest.mark.parametrize(("values", "expected"), [((0.0, 2.0), 2.0), ((1e308, 1e308), None)])
def test_load_totals_use_covered_slots_and_flows_use_all_measured(values, expected):
    rows = [LedgerSlot(
        slot_start=START + i * HALF_HOUR,
        components={"grid_import": ComponentFlow(kwh=kwh, provenance="boundary")},
        house_load_kwh=kwh, base_load_kwh=kwh, import_rate=0.2, export_rate=0.05,
    ) for i, kwh in enumerate(values)]
    rows.append(LedgerSlot(
        slot_start=START + 2 * HALF_HOUR,
        components={"grid_import": ComponentFlow(kwh=4, provenance="boundary")},
    ))
    result = compute_stats(rows, START, START + 4 * HALF_HOUR, TZ)
    assert result.energy_coverage == 0.5
    assert result.covered_slots == 2
    assert result.buckets[0].slot == rows[0]
    assert result.buckets[2].slot == rows[2]
    assert result.buckets[3].slot is None
    assert result.totals.house_load_kwh == expected
    assert result.totals.base_load_kwh == expected
    # Uncovered slot 2 has no load, but its measured grid import still counts.
    assert result.totals.components_kwh["grid_import"] == (None if expected is None else 6)
    assert result.totals.components_kwh["grid_export"] is None


def test_v2l_total_is_unknown_when_a_covered_slot_lacks_it():
    def slot(i, v2l):
        return LedgerSlot(
            slot_start=START + i * HALF_HOUR,
            components={"grid_import": ComponentFlow(kwh=1, provenance="boundary"), "v2l": v2l},
            house_load_kwh=1, base_load_kwh=1,
        )

    rows = [slot(0, ComponentFlow(kwh=2, provenance="boundary")),
            slot(1, ComponentFlow(reason="unavailable"))]
    result = compute_stats(rows, START, START + 2 * HALF_HOUR, TZ)
    assert result.energy_coverage == 1
    assert result.totals.components_kwh["grid_import"] == 2
    assert result.totals.components_kwh["v2l"] is None


def test_flows_total_every_measured_slot_while_load_uses_covered_only():
    covered = LedgerSlot(
        slot_start=START,
        components={
            "grid_import": ComponentFlow(kwh=1, provenance="boundary"),
            "battery_charge": ComponentFlow(kwh=1, provenance="boundary"),
            "solar_generation": ComponentFlow(kwh=3, provenance="boundary"),
        },
        house_load_kwh=1, base_load_kwh=1,
    )
    # Overnight: solar unknown to HA (missed boundary), import and charge still measured.
    uncovered = LedgerSlot(
        slot_start=START + HALF_HOUR,
        components={
            "grid_import": ComponentFlow(kwh=2, provenance="boundary"),
            "battery_charge": ComponentFlow(kwh=2, provenance="boundary"),
            "solar_generation": ComponentFlow(reason="missed_boundary"),
        },
    )
    result = compute_stats([covered, uncovered], START, START + 2 * HALF_HOUR, TZ)
    assert result.covered_slots == 1
    assert result.totals.house_load_kwh == 1
    assert result.totals.base_load_kwh == 1
    assert result.totals.components_kwh["grid_import"] == 3
    assert result.totals.components_kwh["battery_charge"] == 3
    assert result.totals.components_kwh["solar_generation"] == 3
