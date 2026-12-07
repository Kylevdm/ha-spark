"""Happy Hour allowance sizing at the pure schedule and planner seams."""
from dataclasses import replace
from datetime import datetime, time, timedelta

import pytest

from ha_spark.energy.models import DispatchSlot, FlexibilityEvent, FreeSession
from ha_spark.energy.planner import compute_plan
from ha_spark.energy.tariff import apply_import_overlay, fixed_schedule
from tests.test_planner import _soc, _soc_unavailable, cfg
from tests.test_planner_daytime import planned
from tests.test_planner_limits import native
from tests.test_planner_slots_view import LONDON, slot_inputs


def hour_inputs(config, *, load=0.0, hours=1, now=None):
    now = now or datetime(2026, 1, 12, 12, tzinfo=LONDON)
    inputs = slot_inputs(now, config)
    n = len(inputs.load_slots)
    return replace(inputs, load_slots=(load,) * (2 * hours) + (0.0,) * (n - 2 * hours),
                   solar_slots=(0.0,) * n, free_sessions=(
                       FreeSession("happy_hour", "private-id", now,
                                   now + timedelta(hours=hours)),),
                   # #694: absent allowance now fails closed, so fixtures that
                   # relied on the old implicit 16 kWh state it explicitly.
                   happy_hour_remaining_kwh={"private-id": 16.0})


@pytest.mark.parametrize("start_soc", [30, 90, 97])
def test_happy_hour_fills_to_100_and_shrinks_next_overnight(start_soc):
    config = cfg(strategy="fill", buffer_pct=0, capacity_kwh=4)
    inputs = replace(hour_inputs(config), soc=_soc(start_soc))
    ordinary = planned(replace(inputs, free_sessions=()), config)
    plan = planned(inputs, config)
    purchase, = plan.daytime_purchases
    assert purchase.energy_kwh == pytest.approx(config.capacity_kwh * (100 - start_soc) / 100)
    assert purchase.energy_kwh > ordinary.required_kwh
    assert plan.required_kwh == pytest.approx(0)
    assert plan.target_soc == plan.charge_intent.target_soc_pct == config.target_cap
    assert plan.charge_intent.expected_window_start_soc == pytest.approx(100)
    assert plan.charge_intent.daytime_windows[0].target_soc_pct == pytest.approx(100)
    assert plan.soc_path[0][1] == pytest.approx(100)
    assert next(p.soc_pct for p in plan.view.soc if p.at == purchase.end) == pytest.approx(100)
    assert purchase.evidence == "booked hour 12:00–13:00"
    assert "private-id" not in purchase.reason
    assert "Happy Hour" in purchase.reason
    assert "headroom to 100%" in purchase.reason


def test_high_gross_house_load_limits_purchase_even_with_solar():
    config = cfg(capacity_kwh=100, charge_efficiency=0.8)
    inputs = hour_inputs(config, load=6)
    inputs = replace(inputs, solar_slots=(4.0,) * len(inputs.load_slots))
    plan = planned(inputs, config)
    purchase, = plan.daytime_purchases
    window, = plan.charge_intent.daytime_windows
    assert purchase.energy_kwh == pytest.approx(2.4 * config.charge_efficiency)
    assert window.target_soc_pct == pytest.approx(
        inputs.soc_now + purchase.energy_kwh / config.capacity_kwh * 100)
    assert 12 + purchase.energy_kwh / config.charge_efficiency <= 14.4 + 1e-9
    assert "the Happy Hour allowance" in purchase.reason


def test_adjacent_hours_never_pool_unused_allowance():
    config = cfg(capacity_kwh=100, max_current_a=50)
    inputs = hour_inputs(config, hours=2)
    first = replace(inputs.free_sessions[0], end=inputs.now + timedelta(hours=1))
    second = replace(first, session_id="second", start=first.end,
                     end=first.end + timedelta(hours=1))
    inputs = replace(inputs, free_sessions=(first, second),
                     happy_hour_remaining_kwh={"private-id": 16.0, "second": 3.6})
    purchases = planned(inputs, config).daytime_purchases
    assert len(purchases) == 2
    assert purchases[0].energy_kwh == pytest.approx(config.voltage_v * 50 / 1000)
    assert purchases[1].energy_kwh == pytest.approx(2 * config.charge_efficiency)
    assert "the charge rate" in purchases[0].reason
    assert "13:00–14:00" in purchases[1].reason


@pytest.mark.parametrize("remaining", [0, -1, float("nan"), float("inf"), True, "4", None])
def test_invalid_or_zero_remaining_leaves_ordinary_schedule_and_plan(remaining):
    config = cfg()
    inputs = replace(hour_inputs(config), soc=_soc(100),
                     happy_hour_remaining_kwh={"private-id": remaining})
    schedule = fixed_schedule(inputs, config)
    assert apply_import_overlay(schedule, inputs, config) is schedule
    assert planned(inputs, config) == planned(replace(inputs, free_sessions=()), config)


def test_remaining_above_sixteen_clamps_and_long_session_has_one_allowance():
    config = cfg(capacity_kwh=100, charge_efficiency=0.8)
    inputs = replace(hour_inputs(config, hours=6),
                     happy_hour_remaining_kwh={"private-id": 40})
    purchase, = planned(inputs, config).daytime_purchases
    assert purchase.energy_kwh == pytest.approx(14.4 * config.charge_efficiency)


@pytest.mark.parametrize("failed_soc", [False, True])
@pytest.mark.parametrize("start_soc", [30, 100])
def test_untrusted_soc_or_limits_never_buys(failed_soc, start_soc):
    config = cfg()
    inputs = replace(hour_inputs(config), soc=_soc(start_soc))
    if failed_soc:
        inputs = replace(inputs, soc=replace(_soc_unavailable(), value=start_soc))
    plan = planned(inputs, config, **({} if failed_soc else {"limits_unavailable": "unavailable"}))
    assert plan.daytime_purchases == ()
    assert plan.charge_intent.daytime_windows == ()


def test_post_window_hour_leaves_overnight_sizing_and_reservations_identical():
    config = cfg()
    inputs = slot_inputs(datetime(2026, 1, 12, 20, tzinfo=LONDON), config)
    ordinary = planned(inputs, config, topology=native(config))
    start = datetime(2026, 1, 13, 12, tzinfo=LONDON)
    inputs = replace(inputs, free_sessions=(
        FreeSession("happy_hour", "x", start, start + timedelta(hours=1)),),
        happy_hour_remaining_kwh={"x": 16.0})
    plan = planned(inputs, config, topology=native(config))
    assert plan.daytime_purchases
    for name in ("required_kwh", "target_soc", "inverter_allocations", "reservations",
                 "pre_window_drain_kwh", "charge_funded_reservations"):
        assert getattr(plan, name) == getattr(ordinary, name)
    assert replace(plan.charge_intent, daytime_windows=()) == ordinary.charge_intent


def test_house_load_is_free_when_happy_hour_buys():
    config = cfg(strategy="fill", buffer_pct=0)
    inputs = hour_inputs(config, load=0.5)
    plan = planned(inputs, config)
    assert plan.planned_cost == pytest.approx(
        plan.required_kwh / config.charge_efficiency * config.rate_offpeak)


@pytest.mark.parametrize("strategy", ["fill", "deficit"])
def test_full_battery_holds_on_free_grid_without_buying(strategy):
    config = cfg(strategy=strategy, capacity_kwh=4)
    inputs = replace(hour_inputs(config, load=0.5), soc=_soc(100))
    plan = planned(inputs, config)
    ordinary = planned(replace(inputs, free_sessions=()), config)
    purchase, = plan.daytime_purchases
    window, = plan.charge_intent.daytime_windows
    assert not purchase.refused
    assert purchase.energy_kwh == window.energy_kwh == 0
    assert purchase.slot_energy_kwh == (0, 0)
    assert purchase.effective_price == 0
    assert window.target_soc_pct == 100
    assert (window.start, window.end) == (inputs.now, inputs.free_sessions[0].end)
    assert purchase.reason == (
        "Hold the battery full through the Happy Hour 12:00–13:00 (booked hour): "
        "the house runs on free import."
    )
    assert plan.pre_window_drain_kwh == 0 < ordinary.pre_window_drain_kwh
    assert plan.required_kwh == 0 <= ordinary.required_kwh
    if strategy == "fill":
        assert ordinary.required_kwh > 0
    assert plan.target_soc == plan.charge_intent.target_soc_pct == config.target_cap
    assert plan.planned_cost == pytest.approx(0)
    assert plan.baseline_cost == pytest.approx(config.rate_peak)
    assert all(p.soc_pct == pytest.approx(100) for p in plan.view.soc if p.at <= window.end)


def test_partial_hold_only_drains_outside_the_session():
    config = cfg(capacity_kwh=4)
    inputs = replace(hour_inputs(config, load=0.5), soc=_soc(100))
    end = inputs.now + timedelta(minutes=15)
    inputs = replace(inputs, free_sessions=(replace(inputs.free_sessions[0], end=end),))
    plan = planned(inputs, config)
    window, = plan.charge_intent.daytime_windows
    assert (window.end, window.energy_kwh) == (end, 0)
    points = {p.at: p.soc_pct for p in plan.view.soc}
    assert points[end] == pytest.approx(100)
    assert points[inputs.now + timedelta(minutes=30)] == pytest.approx(93.75)


def test_post_window_fill_and_hold_keep_above_cap_energy_in_the_view_and_cost_walk():
    config = cfg(strategy="fill", capacity_kwh=4)
    inputs = hour_inputs(config, now=datetime(2026, 1, 12, 0, tzinfo=LONDON))
    first = replace(inputs.free_sessions[0], start=inputs.now.replace(hour=12),
                    end=inputs.now.replace(hour=13))
    second = replace(first, session_id="second", start=first.end,
                     end=first.end + timedelta(minutes=45))
    load = tuple(0.25 if first.start <= at < second.end else 3.0
                 if at == second.end + timedelta(minutes=15) else 0.0
                 for at in inputs.geometry.slot_starts)
    inputs = replace(inputs, free_sessions=(first, second), load_slots=load,
                     happy_hour_remaining_kwh={"private-id": 16.0, "second": 16.0})
    plan = planned(inputs, config)
    ordinary = planned(replace(inputs, free_sessions=()), config)
    fill, hold = plan.daytime_purchases
    assert fill.energy_kwh == pytest.approx(0.4)
    assert hold.energy_kwh == plan.charge_intent.daytime_windows[1].energy_kwh == 0
    assert not hold.refused
    assert plan.required_kwh == ordinary.required_kwh
    assert plan.target_soc == ordinary.target_soc == config.target_cap
    assert plan.planned_cost == pytest.approx(
        plan.required_kwh / config.charge_efficiency * config.rate_offpeak)
    assert dict(plan.soc_path)[first.end] == pytest.approx(100)
    # The final quarter-hour is outside the hold and drains half a slot of load.
    assert dict(plan.soc_path)[second.end + timedelta(minutes=15)] == pytest.approx(96.875)
    assert next(p.soc_pct for p in plan.view.soc if p.at == second.end) == pytest.approx(100)


def test_no_hold_without_charge_capacity():
    config = cfg()
    inputs = replace(hour_inputs(config, load=4), soc=_soc(100))
    topology = native(config, import_a=10)
    plan = planned(inputs, config, topology=topology)
    assert plan == planned(replace(inputs, free_sessions=()), config, topology=topology)


@pytest.mark.parametrize("allowance", [None, 0.0])
def test_planner_does_not_hold_without_allowance_even_with_a_session_overlay(allowance):
    config = cfg()
    inputs = replace(hour_inputs(config, load=0.5), soc=_soc(100))
    base = fixed_schedule(inputs, config)
    overlaid = apply_import_overlay(base, inputs, config)
    plan = compute_plan(inputs, config, replace(overlaid, import_allowances=(allowance,)
                                               * len(inputs.load_slots)))
    assert plan == compute_plan(inputs, config, base)


@pytest.mark.parametrize("blocker", ["dispatch hold", "Axle export", "overnight", "negative"])
def test_full_battery_cannot_hold_in_a_blocked_slot(blocker):
    config = cfg()
    if blocker == "overnight":
        config = replace(config, window_start=time(12), window_end=time(13))
    inputs = replace(hour_inputs(config), soc=_soc(100))
    start, end = inputs.free_sessions[0].start, inputs.free_sessions[0].end
    if blocker == "dispatch hold":
        inputs = replace(inputs, dispatches=(DispatchSlot(start, end, -5),))
    if blocker == "Axle export":
        inputs = replace(inputs, flexibility_event=FlexibilityEvent(start, end, "export", start, 1))
    base = fixed_schedule(inputs, config)
    if blocker == "negative":
        base = replace(base, explicit_import_prices=(-0.1, -0.1)
                       + (None,) * (len(inputs.load_slots) - 2))
    plan = compute_plan(inputs, config, apply_import_overlay(base, inputs, config))
    assert plan.daytime_purchases == ()
    assert plan.charge_intent.daytime_windows == ()


def test_free_electricity_beside_happy_hour_is_unchanged():
    config = cfg(capacity_kwh=100)
    inputs = hour_inputs(config)
    happy = inputs.free_sessions[0]
    free = replace(happy, kind="free_electricity", session_id="free", start=happy.end,
                   end=happy.end + timedelta(hours=1))
    ordinary = planned(replace(inputs, free_sessions=(free,)), config)
    mixed = planned(replace(inputs, free_sessions=(happy, free)), config)
    assert mixed.daytime_purchases[1] == ordinary.daytime_purchases[0]


def test_split_runs_of_one_hour_share_one_allowance():
    config = cfg(capacity_kwh=100, charge_efficiency=0.8)
    inputs = hour_inputs(config, hours=2)
    happy = inputs.free_sessions[0]
    free = replace(happy, kind="free_electricity", session_id="free",
                   start=happy.start + timedelta(minutes=30),
                   end=happy.start + timedelta(hours=1))
    inputs = replace(inputs, free_sessions=(free, happy),
                     happy_hour_remaining_kwh={"private-id": 4.6})
    plan = planned(inputs, config)
    purchases = [p for p in plan.daytime_purchases if p.overlay == "happy_hour"]
    assert len(purchases) == 2
    assert sum(p.energy_kwh for p in purchases) == pytest.approx(3 * config.charge_efficiency)
    assert all("the Happy Hour allowance" in p.reason or "the charge rate" in p.reason
               for p in purchases)


def test_second_run_cannot_hold_after_the_first_exhausts_the_allowance():
    config = cfg(capacity_kwh=4)
    inputs = replace(hour_inputs(config, hours=2), soc=_soc(90),
                     happy_hour_remaining_kwh={"private-id": 2.0})
    happy = inputs.free_sessions[0]
    free = replace(happy, kind="free_electricity", session_id="free",
                   start=happy.start + timedelta(minutes=30),
                   end=happy.start + timedelta(hours=1))
    plan = planned(replace(inputs, free_sessions=(free, happy)), config)
    purchase, = plan.daytime_purchases
    window, = plan.charge_intent.daytime_windows
    assert purchase.energy_kwh == pytest.approx(0.4)
    assert window.end == free.start
    assert window.target_soc_pct == pytest.approx(100)


def test_hour_straddling_overnight_buys_only_before_window():
    config = cfg(capacity_kwh=100, window_start=time(12, 30), window_end=time(13))
    inputs = hour_inputs(config, hours=2)
    plan = planned(inputs, config)
    purchase, = plan.daytime_purchases
    assert purchase.start == inputs.now
    assert purchase.end == inputs.now + timedelta(minutes=30)


def test_exhausted_hour_changes_nothing_beside_another_purchase():
    config = cfg()
    inputs = hour_inputs(config, load=2)
    happy = inputs.free_sessions[0]
    free = replace(happy, kind="free_electricity", session_id="free",
                   start=happy.end + timedelta(hours=2),
                   end=happy.end + timedelta(hours=3))
    inputs = replace(inputs, soc=_soc(100), happy_hour_remaining_kwh={"private-id": 0})
    ordinary = planned(replace(inputs, free_sessions=(free,)), config)
    mixed = planned(replace(inputs, free_sessions=(happy, free)), config)
    assert ordinary.daytime_purchases
    assert mixed == ordinary


def test_above_cap_battery_in_the_window_holds_and_the_path_agrees():
    # astra #12: a battery already above the cap inside the overnight window
    # reaches a noon Happy Hour full, so the hold and the SoC path must agree.
    config = cfg(capacity_kwh=4)
    inputs = replace(hour_inputs(config, now=datetime(2026, 1, 12, 2, tzinfo=LONDON)),
                     soc=_soc(100))
    n = len(inputs.load_slots)
    noon = inputs.now.replace(hour=12)
    inputs = replace(inputs, load_slots=(0.0,) * n, free_sessions=(
        replace(inputs.free_sessions[0], start=noon, end=noon + timedelta(hours=1)),))
    plan = planned(inputs, config)
    hold, = plan.daytime_purchases
    assert hold.energy_kwh == 0 and not hold.refused
    assert plan.charge_intent.daytime_windows[0].target_soc_pct == 100
    assert plan.target_soc == plan.charge_intent.target_soc_pct == config.target_cap
    assert dict(plan.soc_path)[noon] == pytest.approx(100)
    assert dict(plan.soc_path)[noon + timedelta(hours=1)] == pytest.approx(100)


def test_short_allowance_tuple_ends_the_run_without_crashing():
    # astra #2: with a complete live-price vector the daytime pass runs even
    # when the session vectors are short; a missing slot allowance ends the run.
    config = cfg(capacity_kwh=4)
    inputs = replace(hour_inputs(config), soc=_soc(50))
    schedule = apply_import_overlay(fixed_schedule(inputs, config), inputs, config)
    schedule = replace(schedule, import_allowances=schedule.import_allowances[:1],
                       explicit_import_prices=tuple(schedule.prices))
    purchase, = compute_plan(inputs, config, schedule).daytime_purchases
    assert purchase.slot_range == (0, 1)
