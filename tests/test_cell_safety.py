"""Cell safety rules (#992): pure triggers, window ends and gap summaries.

Loads the module by path, like test_supply_guard_efficiency does, because the
integration package's ``__init__`` imports Home Assistant, which is not
installed here. Every test asserts exact values: reasons, pack ids, volts and
UTC instants, never just "is not None".
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest


def _load() -> Any:
    path = Path(__file__).parents[1] / "custom_components" / "ha_spark" / "cell_safety.py"
    spec = importlib.util.spec_from_file_location("cell_safety_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[spec.name]
    return module


cs = _load()

LONDON = ZoneInfo("Europe/London")
UTC_ZONE = ZoneInfo("UTC")

# An ordinary winter day: London is on GMT, so local time and UTC agree.
T0 = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
LOAD = datetime(2026, 11, 10, 6, 0, tzinfo=UTC)
MAX_AGE = timedelta(minutes=2)


# --- helpers ---------------------------------------------------------------


def reading(value: str | None, at: datetime | None, unit: str = "V") -> Any:
    return cs.Reading(value, unit, at)


def pack_sample(
    pack_id: str = "p1",
    *,
    value: str = "3.400",
    reported_at: datetime | None = None,
    taken_at: datetime = T0,
    max_age: timedelta = MAX_AGE,
    link_ok: bool = True,
    lowest: Any = None,
) -> Any:
    if reported_at is None:
        reported_at = taken_at
    return cs.PackSample(pack_id, reading(value, reported_at), lowest, max_age, link_ok)


def bank(*packs: Any, taken_at: datetime = T0, bus: bool = False) -> Any:
    return cs.BankSample(taken_at, packs, bus)


def empty_bank(at: datetime) -> Any:
    return cs.BankSample(at, (), False)


def memory(last_high: dict[str, float] | None = None, loaded_at: datetime = LOAD) -> Any:
    return cs.Memory(loaded_at, last_high or {})


def block(*halves: tuple[int, int, int, int] | None, current: int = 60) -> list[int]:
    """A 30-word Slot-1 block; each half is (start h, start m, end h, end m)."""
    words = [0] * 30
    words[0] = current
    for index, half in enumerate(halves):
        if half is not None:
            words[2 + 10 * index : 6 + 10 * index] = list(half)
    return words


def gap_pack(
    pack_id: str = "p1",
    *,
    high: str = "3.500",
    low: str = "3.449",
    at: datetime,
    low_at: datetime | None = None,
) -> Any:
    return cs.PackSample(
        pack_id,
        reading(high, at),
        reading(low, low_at if low_at is not None else at),
        MAX_AGE,
        True,
    )


def seconds(n: int) -> timedelta:
    return timedelta(seconds=n)


def fold(state: Any, *samples: Any, window_end: datetime | None) -> Any:
    for sample in samples:
        state, _ = cs.watch_gap(state, sample, window_end)
    return state


# --- cell_volts: what a fresh cell is (D2) ----------------------------------


def test_fresh_cell_at_exact_age_limit_is_fresh() -> None:
    at = T0 - MAX_AGE
    assert cs.cell_volts(reading("3.400", at), T0, MAX_AGE) == 3.4


def test_cell_one_second_past_age_limit_is_not_fresh() -> None:
    at = T0 - MAX_AGE - seconds(1)
    assert cs.cell_volts(reading("3.400", at), T0, MAX_AGE) is None


def test_future_report_time_is_not_fresh() -> None:
    assert cs.cell_volts(reading("3.400", T0 + seconds(1)), T0, MAX_AGE) is None


def test_naive_report_time_is_not_fresh_never_an_error() -> None:
    assert cs.cell_volts(reading("3.400", T0.replace(tzinfo=None)), T0, MAX_AGE) is None


def test_missing_report_time_is_not_fresh() -> None:
    assert cs.cell_volts(reading("3.400", None), T0, MAX_AGE) is None


@pytest.mark.parametrize(
    "value",
    ["abc", "on", "off", "true", "false", "nan", "-nan", "inf", "-inf"],
)
def test_text_and_non_finite_values_are_never_numbers(value: str) -> None:
    assert cs.cell_volts(reading(value, T0), T0, MAX_AGE) is None


@pytest.mark.parametrize("value", ["-0.1", "0", "0.000", "5", "5.0"])
def test_out_of_range_values_are_not_fresh(value: str) -> None:
    assert cs.cell_volts(reading(value, T0), T0, MAX_AGE) is None


@pytest.mark.parametrize("unit", [None, "mV", "V "])
def test_wrong_unit_is_not_fresh(unit: str | None) -> None:
    assert cs.cell_volts(reading("3.400", T0, unit=unit), T0, MAX_AGE) is None


@pytest.mark.parametrize("value", [True, False, 3.4, None])
def test_bool_and_non_string_values_are_never_numbers(value: Any) -> None:
    assert cs.cell_volts(reading(value, T0), T0, MAX_AGE) is None


def test_bounds_are_strict_inside() -> None:
    assert cs.cell_volts(reading("0.001", T0), T0, MAX_AGE) == 0.001
    assert cs.cell_volts(reading("4.999", T0), T0, MAX_AGE) == 4.999


def test_no_reading_object_is_not_fresh() -> None:
    assert cs.cell_volts(None, T0, MAX_AGE) is None


# --- judge: high cells (D3) -------------------------------------------------


def test_cell_at_high_bound_does_not_trigger() -> None:
    result = cs.judge(memory(), bank(pack_sample(value="3.650")))
    assert result == (cs.Memory(LOAD, {"p1": 3.65}), None)


def test_cell_just_above_high_bound_triggers() -> None:
    result = cs.judge(memory(), bank(pack_sample(value="3.651")))
    assert result == (cs.Memory(LOAD, {"p1": 3.651}), cs.Trigger("cell_high", T0, "p1", 3.651))


def test_one_hot_reading_is_enough() -> None:
    result = cs.judge(memory(), bank(pack_sample(value="3.800")))
    assert result[1] == cs.Trigger("cell_high", T0, "p1", 3.8)


def test_second_look_while_still_high_triggers_again_unchanged() -> None:
    # One stop per bank is the caller's rule; judge keeps reporting while the
    # cell is high, and a second look changes nothing about the memory.
    first, _ = cs.judge(memory(), bank(pack_sample(value="3.700")))
    second, trigger = cs.judge(first, bank(pack_sample(value="3.700")))
    assert trigger == cs.Trigger("cell_high", T0, "p1", 3.7)
    assert second == first


def test_hot_cell_with_bad_link_and_bus_still_triggers() -> None:
    # The check reads cells itself: a bad SoC, link or bus never hides one.
    packs = (pack_sample(value="3.700", link_ok=False),)
    result = cs.judge(memory(), bank(*packs, bus=True))
    assert result[1] == cs.Trigger("cell_high", T0, "p1", 3.7)


def test_stale_cell_under_fresh_sibling_is_not_fresh() -> None:
    # Freshness is the cell's own report time; a fresh lowest never rescues it.
    sample = bank(
        pack_sample(
            value="3.900",
            reported_at=T0 - timedelta(minutes=10),
            lowest=reading("3.100", T0),
        )
    )
    result = cs.judge(memory({"p1": 3.45}), sample)
    assert result[1] == cs.Trigger("pack_lost", T0, "p1", 3.45)


@pytest.mark.parametrize("value", ["abc", "nan", "inf", "-0.1", "0", "5"])
def test_bad_high_reading_never_triggers_cell_high(value: str) -> None:
    sample = bank(pack_sample(value=value))
    assert cs.judge(memory({"p1": 3.4}), sample) == (memory({"p1": 3.4}), None)


def test_high_reading_without_report_time_is_not_fresh() -> None:
    sample = bank(cs.PackSample("p1", cs.Reading("3.700", "V", None), None, MAX_AGE, True))
    result = cs.judge(memory({"p1": 3.45}), sample)
    assert result[1] == cs.Trigger("pack_lost", T0, "p1", 3.45)


def test_high_reading_from_the_future_is_not_fresh() -> None:
    sample = bank(pack_sample(value="3.700", reported_at=T0 + timedelta(minutes=1)))
    result = cs.judge(memory({"p1": 3.45}), sample)
    assert result[1] == cs.Trigger("pack_lost", T0, "p1", 3.45)


# --- judge: lost packs (D3) -------------------------------------------------


def test_stale_cell_at_near_full_is_lost() -> None:
    sample = bank(pack_sample(value="3.900", reported_at=T0 - timedelta(minutes=10)))
    result = cs.judge(memory({"p1": 3.450}), sample)
    assert result[1] == cs.Trigger("pack_lost", T0, "p1", 3.45)


def test_stale_cell_below_near_full_is_not_lost() -> None:
    sample = bank(pack_sample(value="3.900", reported_at=T0 - timedelta(minutes=10)))
    assert cs.judge(memory({"p1": 3.449}), sample) == (memory({"p1": 3.449}), None)


def test_cell_stored_then_stale_is_lost() -> None:
    first, trigger = cs.judge(memory(), bank(pack_sample(value="3.650")))
    assert trigger is None
    stale = bank(pack_sample(value="3.650", reported_at=T0 - timedelta(minutes=10)))
    result = cs.judge(first, stale)
    assert result[1] == cs.Trigger("pack_lost", T0, "p1", 3.65)


def test_lost_by_link_with_fresh_reading() -> None:
    sample = bank(pack_sample(value="3.500", link_ok=False))
    result = cs.judge(memory(), sample)
    assert result[1] == cs.Trigger("pack_lost", T0, "p1", 3.5)


def test_lost_by_bus_problem_with_fresh_reading() -> None:
    sample = bank(pack_sample(value="3.500"), bus=True)
    result = cs.judge(memory(), sample)
    assert result[1] == cs.Trigger("pack_lost", T0, "p1", 3.5)


def test_fresh_near_full_with_good_link_and_bus_is_no_trigger() -> None:
    assert cs.judge(memory(), bank(pack_sample(value="3.500"))) == (
        cs.Memory(LOAD, {"p1": 3.5}),
        None,
    )


def test_fresh_below_near_full_with_link_down_is_no_trigger() -> None:
    sample = bank(pack_sample(value="3.440", link_ok=False))
    assert cs.judge(memory(), sample) == (cs.Memory(LOAD, {"p1": 3.44}), None)


# --- judge: no reading (D3) -------------------------------------------------


def test_no_reading_after_the_shorter_limit_triggers() -> None:
    # max_age 60 s < 2 min, so the wait is 60 s and it triggers strictly after.
    loaded = T0 - seconds(61)
    pack = pack_sample(value="abc", max_age=seconds(60))
    result = cs.judge(cs.Memory(loaded, {}), bank(pack))
    assert result[1] == cs.Trigger("no_reading", T0, "p1", None)


def test_no_reading_exactly_at_the_wait_does_not_trigger() -> None:
    loaded = T0 - seconds(60)
    pack = pack_sample(value="abc", max_age=seconds(60))
    assert cs.judge(cs.Memory(loaded, {}), bank(pack))[1] is None


def test_no_reading_just_under_the_wait_does_not_trigger() -> None:
    loaded = T0 - seconds(59)
    pack = pack_sample(value="abc", max_age=seconds(60))
    assert cs.judge(cs.Memory(loaded, {}), bank(pack))[1] is None


def test_no_reading_wait_capped_at_two_minutes() -> None:
    # max_age 10 min > 2 min, so the wait is 2 min however generous the limit.
    pack = pack_sample(value="abc", max_age=timedelta(minutes=10))
    at_limit = cs.Memory(T0 - cs.NO_READING_WAIT, {})
    assert cs.judge(at_limit, bank(pack))[1] is None
    just_over = cs.Memory(T0 - cs.NO_READING_WAIT - seconds(1), {})
    assert cs.judge(just_over, bank(pack))[1] == cs.Trigger("no_reading", T0, "p1", None)


def test_reading_already_fresh_at_load_never_becomes_no_reading() -> None:
    fresh, trigger = cs.judge(cs.Memory(T0, {}), bank(pack_sample(value="3.400")))
    assert trigger is None
    hours_later = bank(pack_sample(value="3.400", reported_at=T0 - timedelta(minutes=10)))
    # The pack reported well once; an hour of silence is a lost pack at worst,
    # and only if it was near full — 3.4 V is neither.
    assert cs.judge(fresh, hours_later) == (fresh, None)


def test_fresh_pack_does_not_mask_a_silent_pack() -> None:
    # Every pack is looked at, not just the first.
    loaded = T0 - timedelta(minutes=10)
    packs = (pack_sample("p1", value="3.400"), pack_sample("p2", value="abc"))
    result = cs.judge(cs.Memory(loaded, {}), bank(*packs))
    assert result[1] == cs.Trigger("no_reading", T0, "p2", None)


def test_no_reading_picks_the_first_pack_in_order() -> None:
    loaded = T0 - timedelta(minutes=10)
    packs = (pack_sample("p2", value="abc"), pack_sample("p3", value="abc"))
    result = cs.judge(cs.Memory(loaded, {}), bank(*packs))
    assert result[1] == cs.Trigger("no_reading", T0, "p2", None)


# --- judge: order across the bank -------------------------------------------


def test_highest_voltage_wins_among_high_cells() -> None:
    packs = (pack_sample("p1", value="3.700"), pack_sample("p2", value="3.800"))
    result = cs.judge(memory(), bank(*packs))
    assert result[1] == cs.Trigger("cell_high", T0, "p2", 3.8)


def test_equal_high_cells_keep_the_first_pack() -> None:
    packs = (pack_sample("p1", value="3.800"), pack_sample("p2", value="3.800"))
    result = cs.judge(memory(), bank(*packs))
    assert result[1] == cs.Trigger("cell_high", T0, "p1", 3.8)


def test_cell_high_beats_pack_lost() -> None:
    packs = (
        pack_sample("p1", value="3.500", reported_at=T0 - timedelta(minutes=10)),
        pack_sample("p2", value="3.700"),
    )
    result = cs.judge(memory({"p1": 3.5}), bank(*packs))
    assert result[1] == cs.Trigger("cell_high", T0, "p2", 3.7)


def test_pack_lost_beats_no_reading() -> None:
    loaded = T0 - timedelta(minutes=10)
    packs = (
        pack_sample("p1", value="abc"),
        pack_sample("p2", value="3.500", link_ok=False),
    )
    result = cs.judge(cs.Memory(loaded, {"p2": 3.5}), bank(*packs))
    assert result[1] == cs.Trigger("pack_lost", T0, "p2", 3.5)


def test_two_lost_packs_keep_the_first_in_order() -> None:
    packs = (
        pack_sample("p2", value="3.500", link_ok=False),
        pack_sample("p3", value="3.500", link_ok=False),
    )
    result = cs.judge(memory({"p2": 3.5, "p3": 3.5}), bank(*packs))
    assert result[1] == cs.Trigger("pack_lost", T0, "p2", 3.5)


def test_fresh_readings_are_stored_for_every_pack() -> None:
    packs = (pack_sample("p1", value="3.100"), pack_sample("p2", value="3.200"))
    result = cs.judge(memory(), bank(*packs))
    assert result == (cs.Memory(LOAD, {"p1": 3.1, "p2": 3.2}), None)


# --- charge_faces (D4) ------------------------------------------------------


def test_block_decodes_all_three_charge_halves() -> None:
    words = block((1, 0, 2, 30), (3, 15, 4, 45), (23, 30, 1, 30))
    assert cs.charge_faces(words) == (
        cs.Face(time(1, 0), time(2, 30)),
        cs.Face(time(3, 15), time(4, 45)),
        cs.Face(time(23, 30), time(1, 30)),
    )


def test_slot2_and_slot3_alone_decode() -> None:
    assert cs.charge_faces(block(None, (12, 0, 13, 30), None)) == (
        cs.Face(time(12, 0), time(13, 30)),
    )
    assert cs.charge_faces(block(None, None, (22, 0, 23, 30))) == (
        cs.Face(time(22, 0), time(23, 30)),
    )


def test_all_zeros_is_no_window() -> None:
    assert cs.charge_faces(block(None, None, None)) == ()


def test_equal_start_and_end_is_no_window() -> None:
    assert cs.charge_faces(block((5, 0, 5, 0), (0, 30, 5, 30))) == (
        cs.Face(time(0, 30), time(5, 30)),
    )


def test_window_over_midnight_is_kept() -> None:
    assert cs.charge_faces(block((23, 30, 1, 30))) == (
        cs.Face(time(23, 30), time(1, 30)),
    )


@pytest.mark.parametrize("base", [12, 22])
def test_impossible_hour_in_slot2_or_slot3_is_unreadable(base: int) -> None:
    words = block((1, 0, 2, 0), (0, 30, 5, 30), (6, 0, 7, 0))
    words[base] = 24
    assert cs.charge_faces(words) is None


@pytest.mark.parametrize("base", [2, 12, 22])
def test_impossible_minute_in_any_slot_is_unreadable(base: int) -> None:
    words = block((1, 0, 2, 0), (0, 30, 5, 30), (6, 0, 7, 0))
    words[base + 1] = 60
    assert cs.charge_faces(words) is None


@pytest.mark.parametrize("index", [2, 3, 14, 25])
def test_negative_clock_word_is_unreadable_not_an_error(index: int) -> None:
    words = block((1, 0, 2, 0), (0, 30, 5, 30), (6, 0, 7, 0))
    words[index] = -1
    assert cs.charge_faces(words) is None


@pytest.mark.parametrize("index", [0, 4, 14, 24])
def test_bool_word_is_a_non_integer(index: int) -> None:
    words = block((1, 0, 2, 0), (0, 30, 5, 30), (6, 0, 7, 0))
    words[index] = True  # type: ignore[list-item]
    assert cs.charge_faces(words) is None


def test_float_word_is_a_non_integer_even_in_the_current() -> None:
    words = block((1, 0, 2, 0), (0, 30, 5, 30), (6, 0, 7, 0))
    words[0] = 60.0  # type: ignore[list-item]
    assert cs.charge_faces(words) is None


def test_wrong_length_block_is_unreadable() -> None:
    assert cs.charge_faces([0] * 29) is None
    assert cs.charge_faces([0] * 31) is None


def test_discharge_halves_are_ignored() -> None:
    words = block((1, 0, 2, 0))
    words[6:10] = [24, 99, 24, 99]
    assert cs.charge_faces(words) == (cs.Face(time(1, 0), time(2, 0)),)


# --- running_end: an ordinary day (D4) --------------------------------------


def test_four_minutes_before_a_start_is_running() -> None:
    faces = (cs.Face(time(6, 0), time(7, 0)),)
    at = datetime(2026, 11, 10, 5, 56, tzinfo=UTC)
    assert cs.running_end(faces, at, UTC_ZONE) == datetime(2026, 11, 10, 7, 5, tzinfo=UTC)


def test_exactly_five_minutes_before_a_start_is_running() -> None:
    faces = (cs.Face(time(6, 0), time(7, 0)),)
    at = datetime(2026, 11, 10, 5, 55, tzinfo=UTC)
    assert cs.running_end(faces, at, UTC_ZONE) == datetime(2026, 11, 10, 7, 5, tzinfo=UTC)


def test_one_minute_after_the_padded_end_is_not_running_and_next_night_is_free() -> None:
    faces = (cs.Face(time(6, 0), time(7, 0)),)
    at = datetime(2026, 11, 10, 7, 6, tzinfo=UTC)  # one minute past the 07:05 stop end
    # Not tomorrow's 07:05 either: a trigger after the end never reaches forward.
    assert cs.running_end(faces, at, UTC_ZONE) is None


def test_exactly_at_the_padded_end_is_not_running() -> None:
    faces = (cs.Face(time(6, 0), time(7, 0)),)
    at = datetime(2026, 11, 10, 7, 5, tzinfo=UTC)
    assert cs.running_end(faces, at, UTC_ZONE) is None


def test_trigger_near_the_end_resolves_to_today() -> None:
    faces = (cs.Face(time(0, 30), time(5, 30)),)
    at = datetime(2026, 11, 10, 5, 32, tzinfo=UTC)
    assert cs.running_end(faces, at, UTC_ZONE) == datetime(2026, 11, 10, 5, 35, tzinfo=UTC)


def test_window_over_midnight_runs_past_it() -> None:
    faces = (cs.Face(time(23, 30), time(1, 30)),)
    at = datetime(2026, 11, 11, 0, 30, tzinfo=UTC)
    assert cs.running_end(faces, at, UTC_ZONE) == datetime(2026, 11, 11, 1, 35, tzinfo=UTC)


def test_pad_before_a_0002_start_reaches_yesterday() -> None:
    faces = (cs.Face(time(0, 2), time(2, 0)),)
    at = datetime(2026, 11, 9, 23, 57, tzinfo=UTC)
    assert cs.running_end(faces, at, UTC_ZONE) == datetime(2026, 11, 10, 2, 5, tzinfo=UTC)


def test_touching_windows_hand_over() -> None:
    faces = (cs.Face(time(0, 0), time(1, 0)), cs.Face(time(1, 0), time(2, 0)))
    at = datetime(2026, 11, 10, 1, 3, tzinfo=UTC)
    assert cs.running_end(faces, at, UTC_ZONE) == datetime(2026, 11, 10, 2, 5, tzinfo=UTC)


def test_first_window_alone_ends_at_its_padded_end() -> None:
    faces = (cs.Face(time(0, 0), time(1, 0)),)
    at = datetime(2026, 11, 10, 1, 5, tzinfo=UTC)
    assert cs.running_end(faces, at, UTC_ZONE) is None


def test_two_running_windows_give_the_later_end() -> None:
    faces = (cs.Face(time(0, 0), time(2, 0)), cs.Face(time(1, 0), time(3, 0)))
    at = datetime(2026, 11, 10, 1, 30, tzinfo=UTC)
    assert cs.running_end(faces, at, UTC_ZONE) == datetime(2026, 11, 10, 3, 5, tzinfo=UTC)


def test_equal_ends_give_that_end() -> None:
    faces = (cs.Face(time(0, 0), time(2, 0)), cs.Face(time(1, 0), time(2, 0)))
    at = datetime(2026, 11, 10, 1, 30, tzinfo=UTC)
    assert cs.running_end(faces, at, UTC_ZONE) == datetime(2026, 11, 10, 2, 5, tzinfo=UTC)


def test_zero_windows_never_run() -> None:
    assert cs.charge_faces(block(None, None, None)) == ()
    at = datetime(2026, 11, 10, 3, 0, tzinfo=UTC)
    assert cs.running_end((), at, UTC_ZONE) is None


# --- running_end: the clock-change nights (D4) -------------------------------
# 25 October 2026: local 01:00-02:00 happens twice. 28 March 2027: it is skipped.

CHANGE_NIGHT_FACES = (
    cs.Face(time(0, 30), time(5, 30)),
    cs.Face(time(23, 30), time(1, 30)),
    cs.Face(time(1, 30), time(2, 30)),
    cs.Face(time(1, 10), time(1, 50)),
)
FIRST_0140 = datetime(2026, 10, 25, 0, 40, tzinfo=UTC)   # 01:40 BST
SECOND_0140 = datetime(2026, 10, 25, 1, 40, tzinfo=UTC)  # 01:40 GMT


@pytest.mark.parametrize("at", [FIRST_0140, SECOND_0140])
def test_each_0140_of_the_repeated_hour_runs_the_0110_window(at: datetime) -> None:
    faces = (cs.Face(time(1, 10), time(1, 50)),)
    # The end is the second 01:50, so the window is still running at the second
    # 01:40; a build that ends it at the first 01:50 fails here.
    assert cs.running_end(faces, at, LONDON) == datetime(2026, 10, 25, 1, 55, tzinfo=UTC)


@pytest.mark.parametrize(
    "at", [FIRST_0140, datetime(2026, 10, 25, 1, 0, tzinfo=UTC)]
)
def test_crossing_window_lasts_an_hour_longer_on_the_fold_night(at: datetime) -> None:
    faces = (cs.Face(time(23, 30), time(1, 30)),)
    # 23:30 on the 24th to the second 01:30; the first 01:30 (00:30 UTC) would
    # leave nothing running at 00:40 UTC.
    assert cs.running_end(faces, at, LONDON) == datetime(2026, 10, 25, 1, 35, tzinfo=UTC)


def test_crossing_window_is_over_after_its_longer_end() -> None:
    faces = (cs.Face(time(23, 30), time(1, 30)),)
    at = datetime(2026, 10, 25, 1, 36, tzinfo=UTC)
    assert cs.running_end(faces, at, LONDON) is None


@pytest.mark.parametrize(
    "at",
    [datetime(2026, 10, 25, 0, 45, tzinfo=UTC), datetime(2026, 10, 25, 1, 15, tzinfo=UTC)],
)
def test_window_starting_in_the_repeated_hour_uses_the_first_start(at: datetime) -> None:
    faces = (cs.Face(time(1, 30), time(2, 30)),)
    # The start is the first 01:30 (00:30 UTC), so both instants are inside.
    assert cs.running_end(faces, at, LONDON) == datetime(2026, 10, 25, 2, 35, tzinfo=UTC)


def test_morning_window_on_the_fold_night() -> None:
    faces = (cs.Face(time(0, 30), time(5, 30)),)
    at = datetime(2026, 10, 25, 4, 0, tzinfo=UTC)
    assert cs.running_end(faces, at, LONDON) == datetime(2026, 10, 25, 5, 35, tzinfo=UTC)


@pytest.mark.parametrize("at", [FIRST_0140, SECOND_0140])
def test_all_four_faces_on_the_fold_night_give_the_latest_end(at: datetime) -> None:
    # At both 01:40s the 00:30-05:30 window is running, and it ends latest.
    assert cs.running_end(CHANGE_NIGHT_FACES, at, LONDON) == datetime(
        2026, 10, 25, 5, 35, tzinfo=UTC
    )


# 28 March 2027: local 01:00-02:00 never happens; the skip is at 01:00 UTC.


def test_skipped_end_time_is_the_moment_of_the_skip() -> None:
    faces = (cs.Face(time(23, 30), time(1, 30)),)
    at = datetime(2027, 3, 28, 0, 30, tzinfo=UTC)
    # Not 00:35 (the fold-1 instant) and not 01:35 (the fold-0 one): the skipped
    # 01:30 is the skip itself, 01:00 UTC, plus the pad.
    assert cs.running_end(faces, at, LONDON) == datetime(2027, 3, 28, 1, 5, tzinfo=UTC)


def test_skipped_end_window_is_over_after_its_padded_end() -> None:
    faces = (cs.Face(time(23, 30), time(1, 30)),)
    at = datetime(2027, 3, 28, 1, 6, tzinfo=UTC)  # past 01:05, the padded skip end
    assert cs.running_end(faces, at, LONDON) is None


def test_skipped_start_time_is_the_moment_of_the_skip() -> None:
    faces = (cs.Face(time(1, 30), time(2, 30)),)
    at = datetime(2027, 3, 28, 1, 10, tzinfo=UTC)
    assert cs.running_end(faces, at, LONDON) == datetime(2027, 3, 28, 1, 35, tzinfo=UTC)


@pytest.mark.parametrize(
    "at",
    [
        datetime(2027, 3, 28, 1, 0, tzinfo=UTC),
        datetime(2027, 3, 28, 1, 2, tzinfo=UTC),
        datetime(2027, 3, 28, 1, 40, tzinfo=UTC),
    ],
)
def test_window_wholly_inside_the_skipped_hour_never_runs(at: datetime) -> None:
    faces = (cs.Face(time(1, 10), time(1, 50)),)
    assert cs.running_end(faces, at, LONDON) is None


@pytest.mark.parametrize(
    "faces",
    [
        (cs.Face(time(1, 0), time(1, 30)),),
        (cs.Face(time(1, 10), time(1, 50)),),
    ],
)
def test_both_ends_inside_the_skipped_hour_never_run(faces: tuple[Any, ...]) -> None:
    at = datetime(2027, 3, 28, 1, 10, tzinfo=UTC)
    assert cs.running_end(faces, at, LONDON) is None


def test_morning_window_on_the_skip_night() -> None:
    faces = (cs.Face(time(0, 30), time(5, 30)),)
    at = datetime(2027, 3, 28, 1, 30, tzinfo=UTC)  # 02:30 BST
    assert cs.running_end(faces, at, LONDON) == datetime(2027, 3, 28, 4, 35, tzinfo=UTC)


def test_all_four_faces_on_the_skip_night_give_the_latest_end() -> None:
    at = datetime(2027, 3, 28, 0, 30, tzinfo=UTC)
    assert cs.running_end(CHANGE_NIGHT_FACES, at, LONDON) == datetime(
        2027, 3, 28, 4, 35, tzinfo=UTC
    )


# --- resolve_window (D4) ----------------------------------------------------


def test_all_readable_and_running() -> None:
    blocks = [block((0, 30, 5, 30)), block((1, 0, 3, 0))]
    at = datetime(2026, 11, 10, 2, 0, tzinfo=UTC)
    result = cs.resolve_window(blocks, at, UTC_ZONE)
    assert result == cs.WindowEnd(True, datetime(2026, 11, 10, 5, 35, tzinfo=UTC), True)


def test_all_readable_and_not_running() -> None:
    blocks = [block((0, 30, 1, 30))]
    at = datetime(2026, 11, 10, 3, 0, tzinfo=UTC)
    assert cs.resolve_window(blocks, at, UTC_ZONE) == cs.WindowEnd(False, None, True)


def test_one_unreadable_inverter_keeps_the_readable_end_provisional() -> None:
    blocks = [block((0, 30, 5, 30)), None]
    at = datetime(2026, 11, 10, 2, 0, tzinfo=UTC)
    result = cs.resolve_window(blocks, at, UTC_ZONE)
    assert result == cs.WindowEnd(True, datetime(2026, 11, 10, 5, 35, tzinfo=UTC), False)


def test_unreadable_inverter_with_nothing_running_is_still_running() -> None:
    blocks = [block((0, 30, 1, 30)), None]
    at = datetime(2026, 11, 10, 3, 0, tzinfo=UTC)
    assert cs.resolve_window(blocks, at, UTC_ZONE) == cs.WindowEnd(True, None, False)


def test_garbage_block_is_unreadable_not_empty() -> None:
    blocks = [block((0, 30, 5, 30)), [0] * 29]
    at = datetime(2026, 11, 10, 2, 0, tzinfo=UTC)
    result = cs.resolve_window(blocks, at, UTC_ZONE)
    assert result == cs.WindowEnd(True, datetime(2026, 11, 10, 5, 35, tzinfo=UTC), False)


def test_impossible_clock_time_makes_an_inverter_unreadable() -> None:
    blocks = [block((0, 30, 5, 30)), block((24, 0, 1, 0))]
    at = datetime(2026, 11, 10, 2, 0, tzinfo=UTC)
    result = cs.resolve_window(blocks, at, UTC_ZONE)
    assert result == cs.WindowEnd(True, datetime(2026, 11, 10, 5, 35, tzinfo=UTC), False)


def test_no_household_zone_is_running_and_unknown() -> None:
    blocks = [block((0, 30, 5, 30))]
    at = datetime(2026, 11, 10, 2, 0, tzinfo=UTC)
    assert cs.resolve_window(blocks, at, None) == cs.WindowEnd(True, None, False)


def test_no_inverters_is_running_and_unknown() -> None:
    at = datetime(2026, 11, 10, 2, 0, tzinfo=UTC)
    assert cs.resolve_window([], at, UTC_ZONE) == cs.WindowEnd(True, None, False)


def test_latest_end_across_readable_inverters() -> None:
    blocks = [block((0, 30, 2, 0)), block((1, 0, 3, 0))]
    at = datetime(2026, 11, 10, 1, 30, tzinfo=UTC)
    result = cs.resolve_window(blocks, at, UTC_ZONE)
    assert result == cs.WindowEnd(True, datetime(2026, 11, 10, 3, 5, tzinfo=UTC), True)


# --- start_stop / update_end / stop_over (D3, D4) ----------------------------

TRIGGER = cs.Trigger("cell_high", datetime(2026, 11, 10, 1, 0, tzinfo=UTC), "p1", 3.7)
AT_TRIGGER = TRIGGER.at


def test_no_running_window_gives_no_stop() -> None:
    assert cs.start_stop(TRIGGER, cs.WindowEnd(False, None, True)) is None


def test_running_known_window_gives_a_known_stop() -> None:
    end = datetime(2026, 11, 10, 5, 35, tzinfo=UTC)
    assert cs.start_stop(TRIGGER, cs.WindowEnd(True, end, True)) == cs.Stop(TRIGGER, end, True)


def test_running_window_with_unknown_end_gives_an_unknown_stop() -> None:
    assert cs.start_stop(TRIGGER, cs.WindowEnd(True, None, False)) == cs.Stop(
        TRIGGER, None, False
    )


def test_running_window_with_provisional_end_keeps_it_provisional() -> None:
    end = datetime(2026, 11, 10, 3, 5, tzinfo=UTC)
    assert cs.start_stop(TRIGGER, cs.WindowEnd(True, end, False)) == cs.Stop(
        TRIGGER, end, False
    )


def test_unknown_end_is_resolved_later_at_the_trigger_time() -> None:
    stop = cs.Stop(TRIGGER, None, False)
    resolved = cs.update_end(stop, [block((0, 30, 5, 30))], UTC_ZONE)
    assert resolved == cs.Stop(TRIGGER, datetime(2026, 11, 10, 5, 35, tzinfo=UTC), True)


def test_resolved_end_is_the_trigger_night_never_the_next() -> None:
    stop = cs.Stop(TRIGGER, None, False)
    resolved = cs.update_end(stop, [block((0, 30, 1, 30))], UTC_ZONE)
    # The faces recur nightly; the resolution is for 01:00 today, so 01:35 today.
    assert resolved == cs.Stop(TRIGGER, datetime(2026, 11, 10, 1, 35, tzinfo=UTC), True)


def test_still_unreadable_leaves_the_stop_unchanged() -> None:
    stop = cs.Stop(TRIGGER, None, False)
    # The readable inverter is not running at the trigger, so no provisional end.
    blocks = [block((6, 0, 7, 0)), None]
    assert cs.update_end(stop, blocks, UTC_ZONE) == stop


def test_still_unreadable_may_raise_a_provisional_end() -> None:
    stop = cs.Stop(TRIGGER, None, False)
    blocks = [block((0, 30, 5, 30)), None]
    resolved = cs.update_end(stop, blocks, UTC_ZONE)
    assert resolved == cs.Stop(TRIGGER, datetime(2026, 11, 10, 5, 35, tzinfo=UTC), False)


def test_provisional_end_never_moves_earlier() -> None:
    provisional = datetime(2026, 11, 10, 3, 5, tzinfo=UTC)
    stop = cs.Stop(TRIGGER, provisional, False)
    # The full read now says the window ended at 02:00 (02:05 padded).
    blocks = [block((0, 30, 1, 30)), block((1, 0, 2, 0))]
    resolved = cs.update_end(stop, blocks, UTC_ZONE)
    assert resolved == cs.Stop(TRIGGER, provisional, True)


def test_no_window_and_no_end_read_ends_the_stop() -> None:
    stop = cs.Stop(TRIGGER, None, False)
    assert cs.update_end(stop, [block((6, 0, 7, 0))], UTC_ZONE) is None


def test_no_window_but_an_end_read_keeps_that_end() -> None:
    provisional = datetime(2026, 11, 10, 3, 5, tzinfo=UTC)
    stop = cs.Stop(TRIGGER, provisional, False)
    resolved = cs.update_end(stop, [block((6, 0, 7, 0))], UTC_ZONE)
    assert resolved == cs.Stop(TRIGGER, provisional, True)


def test_known_stop_is_returned_unchanged() -> None:
    end = datetime(2026, 11, 10, 5, 35, tzinfo=UTC)
    stop = cs.Stop(TRIGGER, end, True)
    assert cs.update_end(stop, [None, [0] * 29], None) == stop


def test_stop_over_known_end_is_at_or_after() -> None:
    end = datetime(2026, 11, 10, 5, 35, tzinfo=UTC)
    stop = cs.Stop(TRIGGER, end, True)
    assert cs.stop_over(stop, end - seconds(1)) is False
    assert cs.stop_over(stop, end) is True


def test_stop_over_unknown_end_waits_24_hours() -> None:
    stop = cs.Stop(TRIGGER, None, False)
    just_under = AT_TRIGGER + cs.UNKNOWN_END_MAX - seconds(1)
    assert cs.stop_over(stop, just_under) is False
    assert cs.stop_over(stop, AT_TRIGGER + cs.UNKNOWN_END_MAX) is True


def test_stop_over_provisional_end_shorter_than_24_hours() -> None:
    provisional = AT_TRIGGER + timedelta(hours=2)
    stop = cs.Stop(TRIGGER, provisional, False)
    assert cs.stop_over(stop, provisional) is False
    assert cs.stop_over(stop, AT_TRIGGER + cs.UNKNOWN_END_MAX) is True


def test_stop_over_provisional_end_longer_than_24_hours() -> None:
    provisional = AT_TRIGGER + timedelta(hours=30)
    stop = cs.Stop(TRIGGER, provisional, False)
    assert cs.stop_over(stop, AT_TRIGGER + cs.UNKNOWN_END_MAX) is False
    assert cs.stop_over(stop, provisional) is True


# --- watch_gap (D7: gap watch) -----------------------------------------------

E1 = T0 + timedelta(hours=1)
E2 = T0 + timedelta(hours=2)


def test_gap_exactly_50mv_never_counts() -> None:
    sample = bank(gap_pack(high="3.500", low="3.450", at=T0), taken_at=T0)
    state = fold(cs.GapState(), sample, sample, window_end=E1)
    # A build counting "at or above 50 mV" would hold and summarise here.
    state, summary = cs.watch_gap(state, empty_bank(E1), E1)
    assert summary is None
    assert state == cs.GapState()


def test_gap_51mv_held_for_a_minute_summarises() -> None:
    first = bank(gap_pack(high="3.500", low="3.449", at=T0), taken_at=T0)
    second = bank(gap_pack(high="3.500", low="3.449", at=T0 + seconds(60)),
                  taken_at=T0 + seconds(60))
    state = fold(cs.GapState(), first, second, window_end=E1)
    _, summary = cs.watch_gap(state, empty_bank(E1), E1)
    assert summary == cs.GapSummary("p1", 0.051, T0, 3.5, 1.0)


def test_gap_held_59_seconds_never_summarises() -> None:
    first = bank(gap_pack(high="3.500", low="3.449", at=T0), taken_at=T0)
    second = bank(gap_pack(high="3.500", low="3.449", at=T0 + seconds(59)),
                  taken_at=T0 + seconds(59))
    state = fold(cs.GapState(), first, second, window_end=E1)
    _, summary = cs.watch_gap(state, empty_bank(E1), E1)
    assert summary is None


def test_gap_held_exactly_60_seconds_summarises() -> None:
    first = bank(gap_pack(high="3.560", low="3.500", at=T0), taken_at=T0)
    second = bank(gap_pack(high="3.560", low="3.500", at=T0 + seconds(60)),
                  taken_at=T0 + seconds(60))
    state = fold(cs.GapState(), first, second, window_end=E1)
    _, summary = cs.watch_gap(state, empty_bank(E1), E1)
    assert summary == cs.GapSummary("p1", 0.06, T0, 3.56, 1.0)


@pytest.mark.parametrize("lag,counts", [(seconds(30), True), (seconds(31), False)])
def test_pair_reported_30s_apart_counts_31s_does_not(lag: timedelta, counts: bool) -> None:
    first = bank(
        gap_pack(high="3.500", low="3.449", at=T0 - lag, low_at=T0), taken_at=T0
    )
    second_at = T0 + seconds(60)
    second = bank(
        gap_pack(high="3.500", low="3.449", at=second_at - lag, low_at=second_at),
        taken_at=second_at,
    )
    state = fold(cs.GapState(), first, second, window_end=E1)
    _, summary = cs.watch_gap(state, empty_bank(E1), E1)
    assert (summary is not None) is counts


def test_highest_below_lowest_never_counts() -> None:
    first = bank(gap_pack(high="3.400", low="3.450", at=T0), taken_at=T0)
    second_at = T0 + seconds(60)
    second = bank(gap_pack(high="3.400", low="3.450", at=second_at), taken_at=second_at)
    state = fold(cs.GapState(), first, second, window_end=E1)
    _, summary = cs.watch_gap(state, empty_bank(E1), E1)
    assert summary is None


def test_stale_lowest_breaks_the_pair() -> None:
    stale_low = reading("3.449", T0 - timedelta(minutes=10))
    first = bank(cs.PackSample("p1", reading("3.500", T0), stale_low, MAX_AGE, True),
                taken_at=T0)
    second_at = T0 + seconds(60)
    second = bank(
        cs.PackSample(
            "p1", reading("3.500", second_at), reading("3.449", second_at), MAX_AGE, True
        ),
        taken_at=second_at,
    )
    state = fold(cs.GapState(), first, second, window_end=E1)
    _, summary = cs.watch_gap(state, empty_bank(E1), E1)
    assert summary is None


def test_no_lowest_mapped_never_counts() -> None:
    first = bank(pack_sample(value="3.500"), taken_at=T0)
    second = bank(pack_sample(value="3.500"), taken_at=T0 + seconds(60))
    state = fold(cs.GapState(), first, second, window_end=E1)
    _, summary = cs.watch_gap(state, empty_bank(E1), E1)
    assert summary is None


def test_highest_below_near_full_never_counts() -> None:
    first = bank(gap_pack(high="3.449", low="3.398", at=T0), taken_at=T0)
    second_at = T0 + seconds(60)
    second = bank(gap_pack(high="3.449", low="3.398", at=second_at), taken_at=second_at)
    state = fold(cs.GapState(), first, second, window_end=E1)
    _, summary = cs.watch_gap(state, empty_bank(E1), E1)
    assert summary is None


def test_highest_at_exactly_near_full_counts() -> None:
    first = bank(gap_pack(high="3.450", low="3.399", at=T0), taken_at=T0)
    second_at = T0 + seconds(60)
    second = bank(gap_pack(high="3.450", low="3.399", at=second_at), taken_at=second_at)
    state = fold(cs.GapState(), first, second, window_end=E1)
    _, summary = cs.watch_gap(state, empty_bank(E1), E1)
    assert summary == cs.GapSummary("p1", 0.051, T0, 3.45, 1.0)


def test_pack_silent_at_the_end_still_summarises() -> None:
    first = bank(gap_pack(high="3.500", low="3.449", at=T0), taken_at=T0)
    second_at = T0 + seconds(60)
    second = bank(gap_pack(high="3.500", low="3.449", at=second_at), taken_at=second_at)
    silent_at = T0 + seconds(65)
    silent = bank(gap_pack(high="3.500", low="3.449", at=T0 - timedelta(minutes=10)),
                  taken_at=silent_at)
    state = fold(cs.GapState(), first, second, silent, window_end=E1)
    _, summary = cs.watch_gap(state, empty_bank(E1), E1)
    assert summary == cs.GapSummary("p1", 0.051, T0, 3.5, 1.0)


def test_pack_still_high_at_the_end_summarises_without_the_last_sample() -> None:
    first = bank(gap_pack(high="3.500", low="3.449", at=T0), taken_at=T0)
    second_at = T0 + seconds(60)
    second = bank(gap_pack(high="3.500", low="3.449", at=second_at), taken_at=second_at)
    third_at = T0 + seconds(120)
    third = bank(gap_pack(high="3.500", low="3.449", at=third_at), taken_at=third_at)
    state = fold(cs.GapState(), first, second, third, window_end=E1)
    # The summary fires on the first call at or after the end whatever that
    # sample says, and that sample is not counted: minutes stay at 2.0.
    at_end = bank(gap_pack(high="3.500", low="3.449", at=E1), taken_at=E1)
    _, summary = cs.watch_gap(state, at_end, E1)
    assert summary == cs.GapSummary("p1", 0.051, T0, 3.5, 2.0)


def test_nothing_counts_outside_a_window() -> None:
    first = bank(gap_pack(high="3.500", low="3.449", at=T0), taken_at=T0)
    second = bank(gap_pack(high="3.500", low="3.449", at=T0 + seconds(60)),
                  taken_at=T0 + seconds(60))
    state = fold(cs.GapState(), first, second, window_end=None)
    _, summary = cs.watch_gap(state, empty_bank(E1), None)
    assert summary is None
    assert state == cs.GapState()


def test_summary_is_sent_once_and_the_state_empties() -> None:
    first = bank(gap_pack(high="3.500", low="3.449", at=T0), taken_at=T0)
    second = bank(gap_pack(high="3.500", low="3.449", at=T0 + seconds(60)),
                  taken_at=T0 + seconds(60))
    state = fold(cs.GapState(), first, second, window_end=E1)
    state, summary = cs.watch_gap(state, empty_bank(E1), E1)
    assert summary == cs.GapSummary("p1", 0.051, T0, 3.5, 1.0)
    assert state == cs.GapState()
    # A later call, whatever end it is given, sends nothing again.
    _, again = cs.watch_gap(state, empty_bank(E1 + seconds(10)), None)
    assert again is None


def test_two_windows_give_two_summaries() -> None:
    night1 = bank(gap_pack(high="3.500", low="3.449", at=T0), taken_at=T0)
    night1b = bank(gap_pack(high="3.500", low="3.449", at=T0 + seconds(60)),
                   taken_at=T0 + seconds(60))
    state = fold(cs.GapState(), night1, night1b, window_end=E1)
    state, first_summary = cs.watch_gap(state, empty_bank(E1), E1)
    assert first_summary == cs.GapSummary("p1", 0.051, T0, 3.5, 1.0)

    t1 = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)
    e2 = t1 + timedelta(hours=1)
    night2 = bank(gap_pack(high="3.580", low="3.500", at=t1), taken_at=t1)
    night2b = bank(gap_pack(high="3.580", low="3.500", at=t1 + seconds(60)),
                   taken_at=t1 + seconds(60))
    state = fold(state, night2, night2b, window_end=e2)
    _, second_summary = cs.watch_gap(state, empty_bank(e2), e2)
    assert second_summary == cs.GapSummary("p1", 0.08, t1, 3.58, 1.0)


def test_gap_that_comes_and_goes_gives_one_summary() -> None:
    over = bank(gap_pack(high="3.560", low="3.500", at=T0), taken_at=T0)
    over_b = bank(gap_pack(high="3.560", low="3.500", at=T0 + seconds(60)),
                  taken_at=T0 + seconds(60))
    gone = bank(gap_pack(high="3.500", low="3.470", at=T0 + seconds(65)),
                taken_at=T0 + seconds(65))
    back_at = T0 + seconds(300)
    back = bank(gap_pack(high="3.580", low="3.500", at=back_at), taken_at=back_at)
    back_b = bank(gap_pack(high="3.580", low="3.500", at=back_at + seconds(60)),
                  taken_at=back_at + seconds(60))
    end = T0 + seconds(400)
    state = fold(cs.GapState(), over, over_b, gone, back, back_b, window_end=end)
    # Largest gap with its pack and time, the union of both stretches as
    # minutes, one summary for the window.
    _, summary = cs.watch_gap(state, empty_bank(end), end)
    assert summary == cs.GapSummary("p1", 0.08, back_at, 3.58, 2.0)


def test_two_packs_overlap_counted_once() -> None:
    def mixed(at: datetime, p1_counts: bool, p2_counts: bool) -> Any:
        p1 = (
            gap_pack("p1", high="3.560", low="3.500", at=at)
            if p1_counts
            else gap_pack("p1", high="3.500", low="3.470", at=at)
        )
        p2 = (
            gap_pack("p2", high="3.600", low="3.520", at=at)
            if p2_counts
            else gap_pack("p2", high="3.500", low="3.470", at=at)
        )
        return bank(p1, p2, taken_at=at)

    samples = [
        mixed(T0, p1_counts=True, p2_counts=False),      # only p1 counts
        mixed(T0 + seconds(60), p1_counts=True, p2_counts=True),   # both count
        mixed(T0 + seconds(120), p1_counts=True, p2_counts=True),   # both count
        mixed(T0 + seconds(180), p1_counts=False, p2_counts=True),  # only p2 counts
    ]
    state = fold(cs.GapState(), *samples, window_end=E1)
    _, summary = cs.watch_gap(state, empty_bank(E1), E1)
    # p1 runs T0 to T0+120, p2 T0+60 to T0+180: the union is 180 s = 3.0 min.
    assert summary == cs.GapSummary("p2", 0.08, T0 + seconds(60), 3.6, 3.0)


def test_short_stretches_count_in_minutes() -> None:
    p1_only = bank(gap_pack("p1", high="3.500", low="3.449", at=T0), taken_at=T0)
    both_at = T0 + seconds(60)
    both = bank(
        gap_pack("p1", high="3.500", low="3.449", at=both_at),
        gap_pack("p2", high="3.500", low="3.449", at=both_at),
        taken_at=both_at,
    )
    p2_at = T0 + seconds(90)
    p2_only = bank(gap_pack("p2", high="3.500", low="3.449", at=p2_at), taken_at=p2_at)
    state = fold(cs.GapState(), p1_only, both, p2_only, window_end=E1)
    _, summary = cs.watch_gap(state, empty_bank(E1), E1)
    # p1 holds the summary (60 s unbroken); p2's 30 s stretch still counts.
    assert summary == cs.GapSummary("p1", 0.051, T0, 3.5, 1.5)


def test_restart_loses_what_was_gathered_before_it() -> None:
    before = bank(gap_pack(high="3.500", low="3.449", at=T0), taken_at=T0)
    before_b = bank(gap_pack(high="3.500", low="3.449", at=T0 + seconds(60)),
                    taken_at=T0 + seconds(60))
    _ = fold(cs.GapState(), before, before_b, window_end=E1)
    after_at = T0 + seconds(300)
    after = bank(gap_pack(high="3.500", low="3.449", at=after_at), taken_at=after_at)
    after_b = bank(gap_pack(high="3.500", low="3.449", at=after_at + seconds(60)),
                   taken_at=after_at + seconds(60))
    # A restart begins from an empty state and forgets the earlier minute.
    state = fold(cs.GapState(), after, after_b, window_end=E1)
    _, summary = cs.watch_gap(state, empty_bank(E1), E1)
    assert summary == cs.GapSummary("p1", 0.051, after_at, 3.5, 1.0)


def test_the_end_is_followed_when_a_replan_moves_it_later() -> None:
    first = bank(gap_pack(high="3.500", low="3.449", at=T0), taken_at=T0)
    state = fold(cs.GapState(), first, window_end=E1)
    second_at = T0 + seconds(70)
    second = bank(gap_pack(high="3.500", low="3.449", at=second_at), taken_at=second_at)
    state = fold(state, second, window_end=E2)
    # Past the old end but before the new one: nothing is sent yet, and the
    # watch is still inside the new window, so a silent sample ends nothing.
    past_e1_at = E1 + seconds(60)
    silent = bank(gap_pack(high="3.500", low="3.449", at=T0 - timedelta(minutes=10)),
                  taken_at=past_e1_at)
    state, summary = cs.watch_gap(state, silent, None)
    assert summary is None
    state, summary = cs.watch_gap(state, empty_bank(E2), E2)
    assert summary == cs.GapSummary("p1", 0.051, T0, 3.5, 70.0 / 60.0)


def test_the_end_is_kept_when_later_calls_pass_none() -> None:
    first = bank(gap_pack(high="3.500", low="3.449", at=T0), taken_at=T0)
    state = fold(cs.GapState(), first, window_end=E1)
    second_at = T0 + seconds(60)
    second = bank(gap_pack(high="3.500", low="3.449", at=second_at), taken_at=second_at)
    state = fold(state, second, window_end=E1)
    # The window was cleared (the caller passes None): that sample doesn't count, but
    # the watch keeps the end it was given until a call reaches it.
    third_at = T0 + seconds(70)
    third = bank(gap_pack(high="3.500", low="3.449", at=third_at), taken_at=third_at)
    state, summary = cs.watch_gap(state, third, None)
    assert summary is None
    _, summary = cs.watch_gap(state, empty_bank(E1), None)
    assert summary == cs.GapSummary("p1", 0.051, T0, 3.5, 1.0)


def test_an_earlier_end_is_not_followed() -> None:
    # A replan moves ends later only; an end that shrinks is not one, so the
    # watch keeps the end it already has.
    first = bank(gap_pack(high="3.500", low="3.449", at=T0), taken_at=T0)
    state = fold(cs.GapState(), first, window_end=E2)
    second_at = T0 + seconds(60)
    second = bank(gap_pack(high="3.500", low="3.449", at=second_at), taken_at=second_at)
    state = fold(state, second, window_end=E1)
    past_e1 = E1 + seconds(60)
    silent = bank(gap_pack(high="3.500", low="3.449", at=T0 - timedelta(minutes=10)),
                  taken_at=past_e1)
    state, summary = cs.watch_gap(state, silent, None)
    assert summary is None
    state, summary = cs.watch_gap(state, empty_bank(E2), None)
    assert summary == cs.GapSummary("p1", 0.051, T0, 3.5, 1.0)


def test_largest_gap_and_highest_cell_across_packs() -> None:
    at = T0
    both = bank(
        gap_pack("p1", high="3.560", low="3.500", at=at),
        gap_pack("p2", high="3.500", low="3.449", at=at),
        taken_at=at,
    )
    state = fold(cs.GapState(), both, window_end=E1)
    at2 = T0 + seconds(60)
    both2 = bank(
        gap_pack("p1", high="3.560", low="3.500", at=at2),
        gap_pack("p2", high="3.600", low="3.520", at=at2),
        taken_at=at2,
    )
    state = fold(state, both2, window_end=E1)
    _, summary = cs.watch_gap(state, empty_bank(E1), E1)
    # p1's 60 mV beats p2's 51 mV at the first sample; p2's 80 mV at the second
    # wins with its own pack and time, and 3.6 is the highest cell seen.
    assert summary == cs.GapSummary("p2", 0.08, at2, 3.6, 1.0)


def test_memory_follows_a_climbing_cell() -> None:
    mem = memory({"p1": 3.30})
    mem, _ = cs.judge(mem, bank(pack_sample(value="3.500")))
    lost = cs.judge(mem, bank(pack_sample(value="unavailable")))
    assert lost[1] == cs.Trigger("pack_lost", T0, "p1", 3.5)


@pytest.mark.parametrize("link_ok,bus", [(False, False), (True, True)])
@pytest.mark.parametrize("value,stops", [("3.450", True), ("3.449", False)])
def test_near_full_bound_by_link_and_bus(link_ok: bool, bus: bool, value: str, stops: bool) -> None:
    _, trigger = cs.judge(memory(), bank(pack_sample(value=value, link_ok=link_ok), bus=bus))
    assert trigger == (cs.Trigger("pack_lost", T0, "p1", 3.45) if stops else None)


@pytest.mark.parametrize("index,word", [(4, 24), (5, 60), (14, 24), (15, 60), (24, 24), (25, 60)])
def test_impossible_end_time_is_unreadable(index: int, word: int) -> None:
    words = block((1, 0, 2, 0), (0, 30, 5, 30), (6, 0, 7, 0))
    words[index] = word
    assert cs.charge_faces(words) is None


def test_no_window_whose_ends_are_both_skipped_ever_runs() -> None:
    skip = datetime(2027, 3, 28, 1, 0, tzinfo=UTC)
    running = [
        (a, b) for a in range(60) for b in range(a + 1, 60)
        if cs.running_end((cs.Face(time(1, a), time(1, b)),), skip, LONDON) is not None
    ]
    assert running == []


def test_skipped_end_is_exact_for_every_minute() -> None:
    at = datetime(2027, 3, 28, 0, 30, tzinfo=UTC)
    ends = {cs.running_end((cs.Face(time(23, 0), time(1, m)),), at, LONDON) for m in range(60)}
    assert ends == {datetime(2027, 3, 28, 1, 5, tzinfo=UTC)}


def test_known_end_is_not_moved_by_a_replan() -> None:
    stop = cs.Stop(TRIGGER, datetime(2026, 11, 10, 5, 35, tzinfo=UTC), True)
    assert cs.update_end(stop, [block((0, 30, 7, 30))], UTC_ZONE) == stop
    assert cs.update_end(stop, [block((6, 0, 7, 0))], UTC_ZONE) == stop


def test_provisional_end_never_moves_earlier_while_still_unreadable() -> None:
    stop = cs.Stop(TRIGGER, datetime(2026, 11, 10, 5, 35, tzinfo=UTC), False)
    assert cs.update_end(stop, [block((0, 30, 3, 0)), None], UTC_ZONE) == stop


@pytest.mark.parametrize("high,low", [("3.500", "3.450"), ("3.500", "3.560")])
def test_50mv_and_an_inverted_pair_held_two_minutes_give_nothing(high: str, low: str) -> None:
    state = cs.GapState()
    for n in (0, 60, 120):
        at = T0 + seconds(n)
        state = fold(state, bank(gap_pack(high=high, low=low, at=at), taken_at=at), window_end=E1)
    assert cs.watch_gap(state, empty_bank(E1), E1)[1] is None


def test_the_minute_must_be_on_one_pack() -> None:
    state = cs.GapState()
    for n, who in ((0, "a"), (40, "ab"), (80, "b")):
        at = T0 + seconds(n)
        state = fold(state, bank(*[gap_pack(i, at=at) for i in who], taken_at=at), window_end=E1)
    assert cs.watch_gap(state, empty_bank(E1), E1)[1] is None


def test_a_handover_between_packs_adds_no_minutes() -> None:
    state = cs.GapState()
    for n, who in ((0, "a"), (60, "a"), (90, "b"), (100, "b")):
        at = T0 + seconds(n)
        state = fold(state, bank(*[gap_pack(i, at=at) for i in who], taken_at=at), window_end=E1)
    summary = cs.watch_gap(state, empty_bank(E1), E1)[1]
    assert summary == cs.GapSummary("a", 0.051, T0, 3.5, 70.0 / 60.0)


def test_highest_cell_is_the_highest_on_any_pack() -> None:
    state = cs.GapState()
    for n in (0, 60):
        at = T0 + seconds(n)
        packs = (gap_pack("p1", at=at), gap_pack("p2", high="3.600", low="3.580", at=at))
        state = fold(state, bank(*packs, taken_at=at), window_end=E1)
    summary = cs.watch_gap(state, empty_bank(E1), E1)[1]
    assert summary == cs.GapSummary("p1", 0.051, T0, 3.6, 1.0)


def test_a_sample_with_no_window_running_does_not_count() -> None:
    first = bank(gap_pack(at=T0), taken_at=T0)
    state = fold(cs.GapState(), first, window_end=E1)
    for n in (60, 120):
        at = T0 + seconds(n)
        state = fold(state, bank(gap_pack(at=at), taken_at=at), window_end=None)
    assert cs.watch_gap(state, empty_bank(E1), None)[1] is None


def test_a_clock_stepped_back_takes_no_minutes_away() -> None:
    state = cs.GapState()
    for n in (0, 60, 120, -3480, -3420):
        at = T0 + seconds(n)
        state = fold(state, bank(gap_pack(at=at), taken_at=at), window_end=E1)
    summary = cs.watch_gap(state, empty_bank(E1), E1)[1]
    assert summary is not None and summary.minutes == 3.0


def test_highest_cell_keeps_earlier_looks_and_ignores_looks_where_nothing_counts() -> None:
    state = cs.GapState()
    looks = ((0, "3.449", "3.600"), (60, "3.449", "3.500"), (65, "3.480", "3.700"))
    for n, p1_low, p2_cell in looks:
        at = T0 + seconds(n)
        packs = (gap_pack("p1", low=p1_low, at=at),
                 gap_pack("p2", high=p2_cell, low=p2_cell, at=at))
        state = fold(state, bank(*packs, taken_at=at), window_end=E1)
    summary = cs.watch_gap(state, empty_bank(E1), E1)[1]
    assert summary == cs.GapSummary("p1", 0.051, T0, 3.6, 1.0)
