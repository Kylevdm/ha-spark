import json
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from tests.sim.scenario import (
    TAIL_SLOTS,
    DynamicTariff,
    IntelligentTariff,
    Scenario,
    Window,
    generate,
    half_hour_starts,
)


def test_seed_and_forecast() -> None:
    case = generate(1)
    assert generate(1) == case
    assert generate(2) != case
    assert case.load.forecast != case.load.truth
    assert case.solar.forecast != case.solar.truth
    assert generate(1, perfect_forecast=True).load.forecast is None
    assert generate(1, perfect_forecast=True).solar.forecast is None
    assert sum(
        c.battery.true_capacity_kwh != c.battery.configured_capacity_kwh
        for c in (generate(seed) for seed in range(1, 201))
    ) > 50


@pytest.mark.parametrize(("seed", "perfect", "digest"), [
    (0, False, "ffd31ad888534a3d602879bf99a37eb3c85d7533516cf3dc920873475bf4a1bf"),
    (1, False, "d7ca6b9d5e43705aa72736b229528f07fe1498ad237a4dc425f9085d19690d5e"),
    (5, False, "b7102371b4fa78d5001d3808ac8c98c6338c2f12094ce5a5e74102f36f4fef04"),
    (33, True, "b0dd42b16637db43da498167b88bf200b9fe10df9b1087facada0a6f6ab935f9"),
])
def test_easy_seed_json_unchanged(seed: int, perfect: bool, digest: str) -> None:
    encoded = generate(seed, perfect_forecast=perfect).model_dump_json().encode()
    assert sha256(encoded).hexdigest() == digest


def test_hard_seeds_cover_faults_and_events() -> None:
    cases = [generate(seed, hard=True) for seed in range(60)]
    errors: list[float] = []
    for case in cases:
        assert generate(case.seed, hard=True) == case
        assert Scenario.model_validate_json(case.model_dump_json()) == case
        zone = ZoneInfo(case.time_zone)
        start = case.start.astimezone(zone)
        end = start + timedelta(days=case.days)
        assert all(at.utcoffset() == at.replace(fold=1).utcoffset() for at in (start, end))
        slots = half_hour_starts(case.start, case.days, case.time_zone)
        truth: defaultdict[date, float] = defaultdict(float)
        forecast: defaultdict[date, float] = defaultdict(float)
        assert case.load.forecast is not None
        for i, at in enumerate(slots):
            day = at.astimezone(zone).date()
            truth[day] += case.load.truth[i]
            forecast[day] += case.load.forecast[i]
        errors.extend(abs(forecast[day] / demand - 1) for day, demand in truth.items())
    assert sum(error > .1 for error in errors) > len(errors) / 2
    assert {c.days for c in cases} == {1, 2, 3}
    assert len({c.start.astimezone(ZoneInfo(c.time_zone)).time() for c in cases}) >= 24
    assert 30 < sum(c.start.month in (3, 10) for c in cases) < 50
    assert {c.tariff.kind for c in cases} == {"fixed", "dynamic", "intelligent"}
    assert {c.tariff.import_prices is None for c in cases
            if isinstance(c.tariff, IntelligentTariff)} == {True, False}
    assert any(min(c.tariff.import_prices) < 0 for c in cases
               if isinstance(c.tariff, DynamicTariff))
    assert {len(c.dispatches) for c in cases} == {0, 1, 2}
    assert any(c.dispatch_handover and c.ev for c in cases)
    assert any(c.axle_event and any(d.start < c.axle_event.end and c.axle_event.start < d.end
                                  for d in c.dispatches) for c in cases)
    assert any(not c.axle_event and not c.free_sessions and not c.dispatches for c in cases)
    assert any(c.export_p90_kw for c in cases)
    assert {(s.kind, s.remaining_kwh is None) for c in cases for s in c.free_sessions} == {
        ("free_electricity", True), ("happy_hour", True), ("happy_hour", False),
    }
    assert {len(c.faults) for c in cases} == {0, 1, 2}
    assert {f.kind for c in cases for f in c.faults} == {
        "soc_unreadable", "soc_stuck", "soc_offset", "solar_forecast_missing",
        "solar_forecast_wrong", "load_forecast_wrong", "dispatch_unreadable",
        "event_unreadable", "replan_missed",
        "true_capacity_below_configured",
    }
    perfect = generate(1, hard=True, perfect_forecast=True)
    assert perfect.solar.forecast is perfect.load.forecast is None


def test_hard_seeds_put_things_where_they_matter() -> None:
    cases = [generate(seed, hard=True) for seed in range(200)]
    lost: defaultdict[str, list[bool]] = defaultdict(list)
    hours: list[float] = []
    evenings: list[bool] = []
    covered: list[bool] = []
    spreads: list[float] = []
    edges = 0
    inside_dispatch = 0
    for case in cases:
        zone, planner = ZoneInfo(case.time_zone), case.planner
        axle = (case.axle_event,) if case.axle_event else ()
        start = case.start.astimezone(zone)
        for at in (start, start + timedelta(days=case.days)):  # Seed 122 redraws a repeated hour.
            assert at.utcoffset() == at.replace(fold=1).utcoffset()
        for fault in case.faults:
            hours.append((fault.end - fault.start) / timedelta(hours=1))
            hidden: dict[str, tuple[Window, ...]] = {
                "dispatch_unreadable": case.dispatches, "event_unreadable": axle,
            }
            if fault.kind in hidden:
                lost[fault.kind].append(any(fault.start < e.end and e.start < fault.end
                                            for e in hidden[fault.kind]))
            if fault.kind == "dispatch_unreadable":
                inside_dispatch += any(d.start < fault.start < d.end for d in case.dispatches)
            assert axle or fault.kind != "event_unreadable"
        evenings.extend(17 <= e.start.astimezone(zone).hour < 21 for e in axle)
        edges += any(at.astimezone(zone).time() in (planner.window_start, planner.window_end)
                     for d in case.dispatches for at in (d.start, d.end))
        if case.ev and case.dispatches:
            covered.append((case.ev.start, case.ev.end) in {
                (d.start, d.end) for d in case.dispatches})
        clocks = [at.astimezone(zone) for at in half_hour_starts(case.start, case.days,
                                                                case.time_zone)]
        if isinstance(case.tariff, IntelligentTariff) and case.tariff.import_prices:
            cheap = {at.time() for at, price in zip(clocks, case.tariff.import_prices, strict=False)
                     if price == .07}
            # Every window covers 04:00; its opening may fall in the skipped hour.
            assert time(4) in cheap and not {planner.window_end, time(12)} & cheap
        assert case.load.forecast is not None and case.solar.forecast is not None
        assert case.solar.forecast != case.solar.truth or not any(case.solar.truth)
        ratios = []
        for day in {at.date() for at in clocks}:
            slots = [i for i, at in enumerate(clocks) if at.date() == day]
            if len(slots) >= 46:
                ratios.append(sum(case.load.forecast[i] for i in slots)
                              / sum(case.load.truth[i] for i in slots))
        if len(ratios) > 1:
            spreads.append(max(ratios) - min(ratios))
    assert all(sum(seen) >= .3 * len(seen) > 1 for seen in lost.values()) and len(lost) == 2
    assert inside_dispatch >= .2 * len(lost["dispatch_unreadable"]) > 1
    assert min(hours) == 1 and max(hours) == 6
    assert sum(evenings) >= .9 * len(evenings)
    assert edges >= 40
    assert sum(covered) > .6 * len(covered)
    # Whole days are wrong by different amounts, not only single half-hours.
    assert sum(s > .2 for s in spreads) > len(spreads) / 3


def test_generated_replan_offsets_vary() -> None:
    offsets = {generate(seed).replan_offset_min for seed in range(30)}
    assert 0 in offsets and len(offsets) > 1


@pytest.mark.parametrize(("month", "day", "hours"), [(3, 28, 23), (10, 24, 25)])
def test_local_wall_time_and_real_slots(month: int, day: int, hours: int) -> None:
    zone = ZoneInfo("Europe/London")
    start = datetime(2026, month, day, 12, 30, tzinfo=zone)
    slots = half_hour_starts(start, 1, zone.key, include_tail=True)
    assert slots[0] == start.astimezone(UTC)
    assert len(slots) == hours * 2 + TAIL_SLOTS
    assert slots[hours * 2].astimezone(zone) == start + timedelta(days=1)
    assert all(b - a == timedelta(minutes=30) for a, b in zip(slots, slots[1:], strict=False))
    assert all(s.tzinfo is UTC for s in slots)


def test_generated_houses_need_different_charges() -> None:
    """If every house needed a full battery, the target cap would hide sizing bugs."""
    shares = []
    for seed in range(1, 201):
        case = generate(seed)
        slots = len(half_hour_starts(case.start, case.days, case.time_zone))
        net = sum(case.load.truth[:slots]) - sum(case.solar.truth[:slots])
        usable = (case.planner.target_cap - case.planner.min_soc) / 100
        shares.append(net / (case.battery.configured_capacity_kwh * usable))
    assert sum(s <= 0 for s in shares) >= 20
    assert sum(0 < s < 1 for s in shares) >= 50
    assert sum(s >= 1 for s in shares) >= 20


def test_json_round_trip() -> None:
    case = generate(33, perfect_forecast=True)
    assert Scenario.model_validate_json(case.model_dump_json()) == case
    data = case.model_dump(mode="json")
    window = {"start": "2026-10-25T01:30:00+01:00", "end": "2026-10-25T01:00:00+00:00"}
    prices = [-0.01] * len(case.load.truth)
    data.update(
        tariff={
            "kind": "dynamic", "import_prices": prices,
            "rate_peak": .3, "rate_offpeak": .1, "rate_export": 0,
        },
        export_p90_kw=[None, 1.5] * (len(prices) // 2),
        dispatch_handover=True,
        dispatches=[dict(window, charge_in_kwh=1, source="invented")],
        free_sessions=[dict(window, kind="happy_hour", session_id="invented", remaining_kwh=0)],
        axle_event=dict(window, direction="export", updated_at=window["start"], rate_gbp_kwh=.5),
        ev=dict(window, charge_kw=2),
        faults=[
            dict(window, kind="soc_stuck"),
            dict(window, kind="soc_offset", offset_pct=-3),
            dict(window, kind="load_forecast_wrong", multiplier=1.2),
            dict(window, kind="true_capacity_below_configured", true_capacity_kwh=2),
        ],
    )
    replay = Scenario.model_validate_json(json.dumps(data))
    assert isinstance(replay.tariff, DynamicTariff)
    assert replay.tariff.import_prices[0] == -.01
    assert Scenario.model_validate_json(replay.model_dump_json()) == replay
    with pytest.raises(ValidationError, match="frozen_instance"):
        replay.battery.true_capacity_kwh = 20  # type: ignore[misc]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("days", "1"), ("days", 0), ("days", 8), ("extra", True),
        ("replan_offset_min", -5), ("replan_offset_min", 3), ("replan_offset_min", 30),
        ("start", "2026-10-25T00:00:00"), ("start", "2026-10-25T00:01:00Z"),
        ("time_zone", "not/a/zone"), ("load.truth", []), ("solar.forecast", []),
        ("battery.charge_efficiency", 0), ("battery.true_capacity_kwh", float("inf")),
        ("planner.min_soc", 100), ("planner.window_start", "23:30:00+01:00"),
        ("tariff", {"kind": "dynamic", "import_prices": [],
                    "rate_peak": .3, "rate_offpeak": .1, "rate_export": 0}),
        ("export_p90_kw", [1.0]),
        ("faults", [{"kind": "soc_stuck", "offset_pct": 3,
                     "start": "2026-10-25T00:00:00Z", "end": "2026-10-25T01:00:00Z"}]),
        # Above the largest generated battery, so it isn't a reduction.
        ("faults", [{"kind": "true_capacity_below_configured", "true_capacity_kwh": 900,
                     "start": "2026-10-25T00:00:00Z", "end": "2026-10-25T01:00:00Z"}]),
    ],
)
def test_invalid_scenarios(key: str, value: object) -> None:
    data = generate(1).model_dump(mode="json")
    parent, dot, field = key.partition(".")
    if dot:
        data[parent][field] = value
    else:
        data[key] = value
    with pytest.raises(ValidationError):
        Scenario.model_validate_json(json.dumps(data))


def test_scenario_cannot_end_in_a_clock_gap() -> None:
    # 01:30 doesn't exist in London on 29 March 2026.
    start = datetime(2026, 3, 28, 1, 30, tzinfo=ZoneInfo("Europe/London"))
    with pytest.raises(ValueError, match="clock gap"):
        half_hour_starts(start, 1, "Europe/London")


def test_dated_windows_compare_instants() -> None:
    zone = ZoneInfo("Europe/London")
    first = datetime(2026, 10, 25, 1, 30, tzinfo=zone, fold=0)
    second = datetime(2026, 10, 25, 1, 0, tzinfo=zone, fold=1)
    window = Window(start=first, end=second)
    assert window.end - window.start == timedelta(minutes=30)
    assert Window.model_validate_json(window.model_dump_json()) == window
    with pytest.raises(ValidationError, match="end must be after start"):
        Window(start=second, end=first)
    with pytest.raises(ValidationError, match="timezone_aware"):
        Window(start=first.replace(tzinfo=None), end=second)
