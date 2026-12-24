import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from tests.sim.scenario import (
    TAIL_SLOTS,
    DynamicTariff,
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
