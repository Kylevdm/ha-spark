"""Free Electricity purchases through the pure planner and its owner-facing view."""
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta

import pytest

from ha_spark.energy.models import FreeSession, PlannerInputs, PricePoint
from ha_spark.energy.planner import compute_plan
from ha_spark.energy.tariff import (
    DynamicTariffProvider,
    FixedTariffProvider,
    apply_import_overlay,
    fixed_schedule,
)
from tests.test_planner import _pre_window_inputs, _soc, _soc_unavailable, cfg
from tests.test_planner_limits import config as limits_config
from tests.test_planner_limits import native
from tests.test_planner_reserve import site
from tests.test_planner_slots_view import LONDON, slot_inputs


def planned(inputs, config, **kwargs):
    schedule = apply_import_overlay(fixed_schedule(inputs, config), inputs, config)
    return compute_plan(inputs, config, schedule, **kwargs)


def test_free_session_fills_cap_and_shrinks_next_overnight():
    config = cfg(strategy="fill", buffer_pct=0)
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    inputs = slot_inputs(now, config)
    inputs = replace(inputs, load_slots=(0.0,) * len(inputs.load_slots),
                     solar_slots=(0.0,) * len(inputs.load_slots))
    ordinary = planned(inputs, config)
    session = FreeSession("free_electricity", "private-id", now, now + timedelta(hours=6))
    plan = planned(replace(inputs, free_sessions=(session,)), config)
    purchase, = plan.daytime_purchases
    assert purchase.energy_kwh == pytest.approx(ordinary.required_kwh)
    assert plan.required_kwh == pytest.approx(0)
    assert plan.target_soc == config.target_cap
    assert plan.charge_intent.daytime_windows[0].target_soc_pct == config.target_cap
    assert "Free Electricity" in purchase.reason
    assert "listed session" in purchase.reason
    assert "£0" in purchase.reason
    assert "private-id" not in purchase.reason
    assert any(line.text == purchase.reason for line in plan.view.lines)
    assert "charge" in plan.view.slots[0].actions
    assert max(point.soc_pct for point in plan.view.soc) == pytest.approx(config.target_cap)


@pytest.mark.parametrize("start_soc", [90, 97, 100])
def test_free_electricity_does_not_fill_above_cap_or_send_a_hold(start_soc):
    config = cfg(strategy="fill")
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    inputs = slot_inputs(now, config, free_sessions=(
        FreeSession("free_electricity", "x", now, now + timedelta(hours=1)),
    ))
    plan = planned(replace(inputs, soc=_soc(start_soc)), config)
    assert plan.daytime_purchases == ()
    assert plan.charge_intent.daytime_windows == ()


def test_morning_shortfall_uses_live_soc_not_a_planned_purchase():
    config = cfg(capacity_kwh=20, buffer_pct=0)
    now = datetime(2026, 1, 12, 5, 40, tzinfo=LONDON)
    inputs = slot_inputs(now, config)
    inputs = replace(inputs, soc=_soc(25), pre_window_drain_kwh=0.25,
                     load_slots=(0.5,) * len(inputs.load_slots),
                     solar_slots=(0.0,) * len(inputs.load_slots))
    ordinary = planned(inputs, config)
    session = FreeSession("free_electricity", "x", now, now + timedelta(hours=6))
    with_purchase = replace(inputs, free_sessions=(session,))
    plan = planned(with_purchase, config)
    assert plan.charge_intent.daytime_windows
    assert plan.pre_window_drain_kwh < ordinary.pre_window_drain_kwh
    assert plan.shortfall_before_window_kwh == ordinary.shortfall_before_window_kwh
    assert plan.shortfall_before_window_kwh == pytest.approx(17 + 5 / 6 - 0.75)
    assert plan.run_out_before_window_at == ordinary.run_out_before_window_at
    assert plan.run_out_before_window_at == now + timedelta(minutes=45)
    # Once the purchase has happened, its stored energy is in the live reading.
    later = planned(replace(with_purchase, soc=_soc(50)), config)
    assert later.shortfall_before_window_kwh == pytest.approx(plan.shortfall_before_window_kwh - 5)
    assert later.run_out_before_window_at == now + timedelta(hours=5, minutes=45)


@pytest.mark.parametrize(("fe", "hh", "dispatch", "trusted"), [
    (True, True, True, True),
    (False, True, True, False),
    (True, False, True, False),
    (True, True, False, False),
])
def test_dated_window_carries_its_energy_and_the_evidence_trust(fe, hh, dispatch, trusted):
    config = cfg(strategy="fill", buffer_pct=0)
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    inputs = slot_inputs(now, config)
    inputs = replace(inputs, load_slots=(0.0,) * len(inputs.load_slots),
                     solar_slots=(0.0,) * len(inputs.load_slots),
                     free_electricity_trusted=fe, happy_hour_trusted=hh,
                     dispatches_trusted=dispatch)
    session = FreeSession("free_electricity", "private-id", now, now + timedelta(hours=6))
    plan = planned(replace(inputs, free_sessions=(session,)), config)
    purchase, = plan.daytime_purchases
    window, = plan.charge_intent.daytime_windows
    assert window.energy_kwh == purchase.energy_kwh > 0
    assert plan.charge_intent.daytime_trusted is trusted
    # Tonight's window opens after the purchase, so the purchase fires first.
    assert config.window_start > time(18)
    assert plan.charge_intent.window_start_at == datetime.combine(
        now.date(), config.window_start, LONDON)
    assert window.start < plan.charge_intent.window_start_at


def test_post_window_session_does_not_reduce_prior_purchase():
    config = cfg()
    now = datetime(2026, 1, 12, 0, tzinfo=LONDON)
    inputs = slot_inputs(now, config)
    topology = native(config)
    ordinary = planned(inputs, config, topology=topology)
    assert ordinary.inverter_allocations
    start = now.replace(hour=12)
    plan = planned(replace(inputs, free_sessions=(
        FreeSession("free_electricity", "x", start, start + timedelta(hours=1)),
    )), config, topology=topology)
    assert plan.daytime_purchases
    for name in ("required_kwh", "target_soc", "inverter_allocations"):
        assert getattr(plan, name) == getattr(ordinary, name)
    assert plan.charge_intent.target_soc_pct == ordinary.charge_intent.target_soc_pct
    assert (plan.charge_intent.expected_window_start_soc
            == ordinary.charge_intent.expected_window_start_soc)


@pytest.mark.parametrize("now,start,end,hours", [
    (datetime(2026, 1, 12, 12, 17, tzinfo=LONDON),
     datetime(2026, 1, 12, 12, tzinfo=LONDON),
     datetime(2026, 1, 12, 13, tzinfo=LONDON), 43 / 60),
    (datetime(2026, 1, 12, 22, tzinfo=LONDON),
     datetime(2026, 1, 12, 23, 30, tzinfo=LONDON),
     datetime(2026, 1, 13, 0, 30, tzinfo=LONDON), 1),
    (datetime(2026, 3, 29, 0, tzinfo=LONDON),
     datetime(2026, 3, 29, 0, 30, tzinfo=LONDON),
     datetime(2026, 3, 29, 2, 30, tzinfo=LONDON), 1),
    (datetime(2026, 10, 25, 0, tzinfo=LONDON),
     datetime(2026, 10, 25, 0, 30, tzinfo=LONDON),
     datetime(2026, 10, 25, 2, 30, tzinfo=LONDON), 3),
])
def test_remaining_real_time_across_midnight_and_clock_changes(now, start, end, hours):
    # Place the overnight window after all these sessions.
    config = cfg(window_start=time(4), window_end=time(5), capacity_kwh=100)
    inputs = slot_inputs(now, config, free_sessions=(
        FreeSession("free_electricity", "x", start, end),
    ))
    inputs = replace(inputs, load_slots=(0.0,) * len(inputs.load_slots),
                     solar_slots=(0.0,) * len(inputs.load_slots))
    plan = planned(inputs, config)
    purchase, = plan.daytime_purchases
    assert purchase.start == max(now.astimezone(UTC), start.astimezone(UTC))
    assert purchase.end == end.astimezone(UTC)
    assert purchase.energy_kwh == pytest.approx(config.voltage_v * config.max_current_a / 1000
                                               * hours)
    window, = plan.charge_intent.daytime_windows
    assert (window.start, window.end) == (purchase.start, purchase.end)


@pytest.mark.parametrize("kind,expected", [("device", 3.25), ("bank", 0.52),
                                           ("connection", 1.12), ("reserve", 0.96)])
def test_daytime_shares_binding_overnight_limits(kind, expected):
    config = limits_config()
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    inputs = slot_inputs(now, config, free_sessions=(
        FreeSession("free_electricity", "x", now, now + timedelta(hours=1)),
    ))
    inputs = replace(inputs, load_slots=(0.5,) * len(inputs.load_slots),
                     solar_slots=(0.0,) * len(inputs.load_slots))
    topology = (site() if kind == "reserve" else native(
        config, bank_a=10 if kind == "bank" else 100,
        import_a=10 if kind == "connection" else 75,
    ))
    plan = planned(inputs, config, topology=topology)
    assert plan.daytime_purchases[0].energy_kwh == pytest.approx(expected)


def test_house_costs_base_price_while_battery_import_is_free():
    config = cfg(strategy="fill", buffer_pct=0)
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    inputs = slot_inputs(now, config, free_sessions=(
        FreeSession("free_electricity", "x", now, now + timedelta(hours=1)),
    ))
    n = len(inputs.load_slots)
    inputs = replace(inputs, load_slots=(0.5, 0.5) + (0.0,) * (n - 2),
                     solar_slots=(0.0,) * n)
    plan = planned(inputs, config)
    assert plan.baseline_cost == pytest.approx(config.rate_peak)
    assert plan.planned_cost == pytest.approx(
        config.rate_peak + plan.required_kwh / config.charge_efficiency * config.rate_offpeak)
    # House load did not drain the battery during the session.
    at_end = next(p for p in plan.view.soc if p.at == now + timedelta(hours=1))
    assert at_end.soc_pct == pytest.approx(inputs.soc_now +
                                         plan.daytime_purchases[0].energy_kwh
                                         / config.capacity_kwh * 100)


def test_daytime_energy_is_counted_once_at_the_next_window():
    config = cfg(buffer_pct=0)
    now = datetime(2026, 1, 12, 20, tzinfo=LONDON)
    inputs = replace(slot_inputs(now, config), soc=_soc(50))
    ordinary = planned(inputs, config)
    session = FreeSession("free_electricity", "x", now, now + timedelta(hours=1))
    plan = planned(replace(inputs, free_sessions=(session,)), config)
    bought = plan.daytime_purchases[0].energy_kwh
    # Besides the stored purchase, the battery kept the session's house load.
    kept = 2 * (0.6 - 0.2 * config.solar_haircut_k)
    assert ordinary.required_kwh - plan.required_kwh == pytest.approx(bought + kept)
    assert (plan.charge_intent.expected_window_start_soc
            - ordinary.charge_intent.expected_window_start_soc) == pytest.approx(
                (bought + kept) / config.capacity_kwh * 100)


def test_adjacent_sessions_have_separate_purchases_and_share_headroom():
    config = cfg()
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    inputs = slot_inputs(now, config, free_sessions=(
        FreeSession("free_electricity", "first", now, now + timedelta(hours=1)),
        FreeSession("free_electricity", "second", now + timedelta(hours=1),
                    now + timedelta(hours=2)),
    ))
    inputs = replace(inputs, soc=_soc(75), load_slots=(0.0,) * len(inputs.load_slots),
                     solar_slots=(0.0,) * len(inputs.load_slots))
    plan = planned(inputs, config)
    assert [p.session_id for p in plan.daytime_purchases] == ["first", "second"]
    assert sum(p.energy_kwh for p in plan.daytime_purchases) == pytest.approx(
        config.capacity_kwh * (config.target_cap - inputs.soc_now) / 100)
    assert plan.charge_intent.daytime_windows[-1].target_soc_pct == config.target_cap


def test_legacy_horizon_supports_only_post_window_sessions_and_daily_has_none():
    config = cfg()
    now = datetime(2026, 1, 12, 23, 30, tzinfo=LONDON)
    inputs = slot_inputs(now, config, free_sessions=(
        FreeSession("free_electricity", "x", now + timedelta(hours=12),
                    now + timedelta(hours=13)),
    ))
    inputs = replace(inputs, geometry=None)
    assert planned(inputs, config).daytime_purchases
    inputs = replace(inputs, load_slots=None, solar_slots=None)
    assert planned(inputs, config).daytime_purchases == ()


def test_charge_window_slots_are_not_daytime_purchases():
    config = cfg()
    now = datetime(2026, 1, 12, 0, tzinfo=LONDON)
    inputs = slot_inputs(now, config, free_sessions=(
        FreeSession("free_electricity", "x", now, now + timedelta(hours=1)),
    ))
    assert planned(inputs, config).daytime_purchases == ()


def test_session_sized_from_schedule_not_raw_eligibility():
    config = cfg()
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    inputs = slot_inputs(now, config, free_sessions=(
        FreeSession("free_electricity", "x", now, now + timedelta(hours=1)),
    ))
    assert compute_plan(inputs, config, fixed_schedule(inputs, config)).daytime_purchases == ()


def test_partial_session_soc_rises_at_its_actual_end():
    config = cfg(strategy="fill")
    now = datetime(2026, 1, 12, 0, tzinfo=LONDON)
    start, end = now + timedelta(hours=12, minutes=10), now + timedelta(hours=12, minutes=20)
    inputs = slot_inputs(now, config, free_sessions=(
        FreeSession("free_electricity", "x", start, end),
    ))
    plan = planned(inputs, config)
    points = {p.at: p.soc_pct for p in plan.view.soc}
    assert points[end] > points[start]
    assert max(points.values()) <= config.target_cap


def test_outside_horizon_is_ignored_by_plan():
    config = cfg()
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    inputs = slot_inputs(now, config)
    ordinary = planned(inputs, config)
    assert planned(replace(inputs, free_sessions=(FreeSession(
        "free_electricity", "x", now + timedelta(days=4), now + timedelta(days=5),
    ),)), config) == ordinary


@pytest.mark.parametrize("failed_soc", [False, True])
def test_untrusted_inputs_never_purchase(failed_soc):
    config = cfg()
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    inputs = slot_inputs(now, config, free_sessions=(
        FreeSession("free_electricity", "x", now, now + timedelta(hours=1)),
    ))
    if failed_soc:
        inputs = replace(inputs, soc=_soc_unavailable())
    plan = planned(inputs, config, **({} if failed_soc else {"limits_unavailable": "unavailable"}))
    assert plan.daytime_purchases == ()
    assert plan.charge_intent.daytime_windows == ()


def test_pre_window_export_is_spent_once_beside_a_session():
    from tests.test_planner import _current_event_inputs, _same_day_cfg, _same_day_inputs

    config = replace(_same_day_cfg(), buffer_pct=0)
    now = datetime(2026, 6, 8, 16, 0, tzinfo=UTC)
    inputs = _current_event_inputs(_same_day_inputs(soc_now=60.0, now=now), config)
    ordinary = planned(inputs, config)
    assert ordinary.charge_intent.export is not None
    for start in (now, now + timedelta(hours=5)):  # before and after the export event
        plan = planned(replace(inputs, free_sessions=(
            FreeSession("free_electricity", "x", start, start + timedelta(minutes=30)),
        )), config)
        assert plan.charge_intent.export == ordinary.charge_intent.export
        bought = plan.daytime_purchases[0].energy_kwh
        # The session adds what it bought and keeps its own half-hour of house load.
        assert ordinary.required_kwh - plan.required_kwh == pytest.approx(
            bought + 0.25)


def test_post_window_session_leaves_reservations_and_drain_alone():
    config = cfg()
    now = datetime(2026, 1, 12, 20, tzinfo=LONDON)
    inputs = slot_inputs(now, config)
    ordinary = planned(inputs, config)
    start = datetime(2026, 1, 13, 12, tzinfo=LONDON)
    plan = planned(replace(inputs, free_sessions=(
        FreeSession("free_electricity", "x", start, start + timedelta(hours=1)),
    )), config)
    assert plan.daytime_purchases
    for name in ("required_kwh", "target_soc", "reservations", "pre_window_drain_kwh",
                 "charge_funded_reservations"):
        assert getattr(plan, name) == getattr(ordinary, name)
    assert replace(plan.charge_intent, daytime_windows=()) == ordinary.charge_intent


def test_short_overlay_arrays_and_unpriced_schedules_never_purchase():
    config = cfg()
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    inputs = slot_inputs(now, config, free_sessions=(
        FreeSession("free_electricity", "x", now, now + timedelta(hours=1)),
    ))
    schedule = apply_import_overlay(fixed_schedule(inputs, config), inputs, config)
    short = replace(schedule, import_sessions=schedule.import_sessions[:1])
    assert compute_plan(inputs, config, short).daytime_purchases == ()
    unpriced = replace(fixed_schedule(inputs, config), prices=())
    assert apply_import_overlay(unpriced, inputs, config) is unpriced


# --- dynamic live prices as purchase evidence (#696) ---


def _price_points(start: datetime, prices: list[float]) -> tuple[PricePoint, ...]:
    """One half-hourly PricePoint per slot from ``start``, in order."""
    start = start.astimezone(UTC)
    return tuple(
        PricePoint(start + timedelta(minutes=30 * i),
                   start + timedelta(minutes=30 * (i + 1)), price)
        for i, price in enumerate(prices)
    )


def _dynamic_schedule(inputs, config):
    return DynamicTariffProvider(FixedTariffProvider(
        config.rate_offpeak, config.rate_peak, config.rate_export,
    )).schedule(inputs, config)


def _dynamic_inputs(now, config, prices: list[float]):
    """Zero-load inputs whose horizon carries one explicit live price per slot."""
    inputs = slot_inputs(now, config)
    n = len(inputs.geometry.slot_starts)
    return replace(
        inputs,
        load_slots=(0.0,) * n,
        solar_slots=(0.0,) * n,
        dynamic_prices=_price_points(inputs.geometry.horizon_start, prices),
    )


def test_dynamic_buy_below_overnight_shrinks_the_next_purchase():
    config = cfg(strategy="fill", buffer_pct=0)
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    inputs = _dynamic_inputs(now, config, [0.05] + [0.30] * 70)
    schedule = _dynamic_schedule(inputs, config)
    assert schedule.overnight_average_price == pytest.approx(0.30)
    ordinary = compute_plan(
        inputs, config, replace(schedule, explicit_import_prices=(None,) * len(schedule.prices)))
    plan = compute_plan(inputs, config, schedule)
    purchase, = plan.daytime_purchases
    assert purchase.effective_price == pytest.approx(0.05)
    assert purchase.overlay == "dynamic_price"
    assert purchase.start == now.astimezone(UTC)
    assert purchase.end == now.astimezone(UTC) + timedelta(minutes=30)
    assert "£0.05/kWh" in purchase.reason
    assert "£0.3/kWh average overnight price" in purchase.reason
    assert ordinary.required_kwh - plan.required_kwh == pytest.approx(purchase.energy_kwh)


@pytest.mark.parametrize("price", [0.30, 0.31])
def test_dynamic_slot_at_or_above_the_overnight_price_is_not_bought(price):
    config = cfg(strategy="fill", buffer_pct=0)
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    inputs = _dynamic_inputs(now, config, [price] + [0.30] * 70)
    schedule = _dynamic_schedule(inputs, config)
    assert schedule.overnight_average_price == pytest.approx(0.30)
    assert compute_plan(inputs, config, schedule).daytime_purchases == ()


def test_dynamic_comparison_uses_the_selected_overnight_average():
    config = cfg(strategy="fill", buffer_pct=0)
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    # Six selected overnight slots at £0.05 and six at £0.25 average £0.15,
    # well above the £0.069 fixed fallback. A £0.10 daytime slot is above the
    # fallback but below that selected average, so it is still bought.
    prices = [0.10] + [0.20] * 22 + [0.05] * 6 + [0.25] * 42
    inputs = _dynamic_inputs(now, config, prices)
    schedule = _dynamic_schedule(inputs, config)
    assert schedule.overnight_average_price == pytest.approx(0.15)
    purchase, = compute_plan(inputs, config, schedule).daytime_purchases
    assert purchase.effective_price == pytest.approx(0.10)
    assert "£0.15/kWh average overnight price" in purchase.reason
    assert "£0.069/kWh" not in purchase.reason


def test_dynamic_slot_at_the_selected_average_is_not_bought():
    config = cfg(strategy="fill", buffer_pct=0)
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    prices = [0.15] + [0.20] * 22 + [0.05] * 6 + [0.25] * 42
    inputs = _dynamic_inputs(now, config, prices)
    schedule = _dynamic_schedule(inputs, config)
    assert schedule.overnight_average_price == pytest.approx(0.15)
    assert compute_plan(inputs, config, schedule).daytime_purchases == ()


def test_dynamic_average_below_fallback_blocks_a_slot_above_it():
    config = cfg(strategy="fill", buffer_pct=0)
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    # Six selected overnight slots at £0.03 and six at £0.05 average £0.04,
    # below the £0.069 fixed fallback. A £0.05 daytime slot beats the fallback
    # but not the selected average, so it must not be bought.
    prices = [0.05] * 23 + [0.03] * 6 + [0.05] * 6 + [0.20] * 36
    inputs = _dynamic_inputs(now, config, prices)
    schedule = _dynamic_schedule(inputs, config)
    assert schedule.overnight_average_price == pytest.approx(0.04)
    assert compute_plan(inputs, config, schedule).daytime_purchases == ()


def test_fallback_filled_price_is_never_purchase_evidence():
    config = cfg(strategy="fill", buffer_pct=0)
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    # Only slot 0 has a live read; every other slot's cost is the fallback
    # standard rate, which must never count as an explicit price.
    inputs = slot_inputs(now, config, dynamic_prices=(
        PricePoint(now, now + timedelta(minutes=30), 0.05),
    ))
    n = len(inputs.geometry.slot_starts)
    inputs = replace(inputs, load_slots=(0.0,) * n, solar_slots=(0.0,) * n)
    schedule = _dynamic_schedule(inputs, config)
    assert schedule.prices[1] == pytest.approx(config.rate_peak)
    assert schedule.explicit_import_prices[1] is None
    assert compute_plan(inputs, config, schedule).daytime_purchases
    no_evidence = replace(schedule, explicit_import_prices=(None,) * len(schedule.prices))
    assert compute_plan(inputs, config, no_evidence).daytime_purchases == ()


def test_negative_dynamic_price_is_bought_and_costed_negative():
    config = cfg(strategy="fill", buffer_pct=0)
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    inputs = _dynamic_inputs(now, config, [-0.05] + [0.30] * 70)
    schedule = _dynamic_schedule(inputs, config)
    ordinary = compute_plan(
        inputs, config, replace(schedule, explicit_import_prices=(None,) * len(schedule.prices)))
    plan = compute_plan(inputs, config, schedule)
    purchase, = plan.daytime_purchases
    assert purchase.effective_price == pytest.approx(-0.05)
    assert purchase.energy_kwh > 0
    assert "£0.3/kWh average overnight price" in purchase.reason
    # The purchase displaces the overnight buy at ``cheap_rate`` and is itself
    # costed at its negative price.
    assert ordinary.planned_cost - plan.planned_cost == pytest.approx(
        purchase.energy_kwh / config.charge_efficiency
        * (schedule.cheap_rate - purchase.effective_price))


def test_fixed_schedule_carries_no_explicit_dynamic_prices():
    config = cfg()
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    assert fixed_schedule(slot_inputs(now, config), config).explicit_import_prices == ()


def test_expired_price_interval_is_not_purchase_evidence():
    """An expired read overlapping slot 0 must not price the rest of the slot."""
    config = cfg(strategy="fill", buffer_pct=0)
    now = datetime(2026, 1, 12, 12, 17, tzinfo=LONDON)
    inputs = slot_inputs(now, config)
    n = len(inputs.geometry.slot_starts)
    next_slot = now.replace(minute=30, second=0, microsecond=0)
    inputs = replace(
        inputs,
        load_slots=(0.0,) * n,
        solar_slots=(0.0,) * n,
        dynamic_prices=(
            PricePoint(now.replace(minute=0), now.replace(minute=10), 0.05),
            PricePoint(next_slot, next_slot + timedelta(minutes=30), 0.05),
        ),
    )
    schedule = _dynamic_schedule(inputs, config)
    # Costing still projects the overlapping read onto slot 0; evidence does not.
    assert schedule.prices[0] == pytest.approx(0.05)
    assert schedule.explicit_import_prices[0] is None
    purchase, = compute_plan(inputs, config, schedule).daytime_purchases
    assert purchase.start == next_slot.astimezone(UTC)
    assert purchase.effective_price == pytest.approx(0.05)


def test_partially_covered_future_slot_is_not_purchase_evidence():
    """A read covering only part of a future slot must not price the whole slot."""
    config = cfg(strategy="fill", buffer_pct=0)
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    inputs = slot_inputs(now, config)
    n = len(inputs.geometry.slot_starts)
    partial = now.replace(minute=30, second=0, microsecond=0)
    inputs = replace(
        inputs,
        load_slots=(0.0,) * n,
        solar_slots=(0.0,) * n,
        dynamic_prices=(
            PricePoint(now, now + timedelta(minutes=30), 0.30),
            PricePoint(partial, partial + timedelta(minutes=10), 0.05),
        ),
    )
    schedule = _dynamic_schedule(inputs, config)
    # Costing keeps its overlap projection, but a partial read is not evidence.
    assert schedule.prices[1] == pytest.approx(0.05)
    assert schedule.explicit_import_prices[1] is None
    assert compute_plan(inputs, config, schedule).daytime_purchases == ()


def test_partial_current_slot_buys_remaining_time_and_projects_soc():
    config = cfg(strategy="fill", buffer_pct=0)
    now = datetime(2026, 1, 12, 12, 17, tzinfo=LONDON)
    inputs = _dynamic_inputs(now, config, [0.05] + [0.30] * 70)
    schedule = _dynamic_schedule(inputs, config)
    ordinary = compute_plan(
        inputs, config, replace(schedule, explicit_import_prices=(None,) * len(schedule.prices)))
    plan = compute_plan(inputs, config, schedule)
    purchase, = plan.daytime_purchases
    slot_end = now.replace(minute=30, second=0, microsecond=0)
    hours = (slot_end - now).total_seconds() / 3600
    expected = config.voltage_v * config.max_current_a / 1000 * hours
    assert purchase.start == now.astimezone(UTC)
    assert purchase.end == slot_end.astimezone(UTC)
    assert purchase.energy_kwh == pytest.approx(expected)
    assert ordinary.required_kwh - plan.required_kwh == pytest.approx(expected)
    at_end = next(p for p in plan.view.soc if p.at == slot_end.astimezone(UTC))
    assert at_end.soc_pct == pytest.approx(
        inputs.soc_now + expected / config.capacity_kwh * 100)
    assert ordinary.planned_cost - plan.planned_cost == pytest.approx(
        expected / config.charge_efficiency * (schedule.cheap_rate - purchase.effective_price))


def test_repeated_cheap_slots_never_buy_beyond_the_target_cap():
    config = cfg(strategy="fill", buffer_pct=0)
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    # Every pre-window slot is £0.05; all selected overnight slots are £0.10.
    inputs = _dynamic_inputs(now, config, [0.05] * 23 + [0.10] * 48)
    schedule = _dynamic_schedule(inputs, config)
    assert schedule.overnight_average_price == pytest.approx(0.10)
    plan = compute_plan(inputs, config, schedule)
    usable_cap = config.capacity_kwh * (config.target_cap - config.min_soc) / 100
    assert len(plan.daytime_purchases) > 1
    assert sum(p.energy_kwh for p in plan.daytime_purchases) == pytest.approx(
        usable_cap - (inputs.soc_now - config.min_soc) / 100 * config.capacity_kwh)
    assert max(point.soc_pct for point in plan.view.soc) <= config.target_cap + 1e-9
    assert plan.required_kwh == pytest.approx(0)


def test_below_reserve_session_before_window_fills_the_gap_first():
    # 26.88 kWh, reserve 20 %, SoC 10 %: the pre-window walk starts at the held
    # -2.688 kWh, so the session's headroom is the cap room plus the gap,
    # 18.816 + 2.688 = 21.504 kWh, and charging fills the gap first (#1113).
    config = cfg()
    now = datetime(2026, 1, 12, 12, tzinfo=LONDON)
    inputs = slot_inputs(now, config)
    inputs = replace(inputs, soc=_soc(10), load_slots=(0.0,) * len(inputs.load_slots),
                     solar_slots=(0.0,) * len(inputs.load_slots))
    session = FreeSession("free_electricity", "before", now + timedelta(hours=1),
                          now + timedelta(hours=11))
    plan = planned(replace(inputs, free_sessions=(session,)), config)

    purchase, = plan.daytime_purchases
    assert not purchase.refused
    assert purchase.energy_kwh == pytest.approx(21.504)
    assert plan.required_kwh == 0
    window, = plan.charge_intent.daytime_windows
    assert window.target_soc_pct <= config.target_cap


def test_below_reserve_session_after_window_sizes_from_the_window_balance():
    # 20 kWh, reserve 20 %, SoC 10 %, window limit 2.04 kW x 6 h = 12.24 kWh.
    # The window leaves -2 + 12.24 = 10.24 kWh, so the session after it sees a
    # headroom of 14 - 10.24 = 3.76 kWh, not 14 - 12.24 = 1.76 kWh (#1113).
    config = cfg(capacity_kwh=20, max_current_a=40)
    now = datetime(2026, 1, 5, 22, 30, tzinfo=UTC)
    inputs = _pre_window_inputs(now, 10, config, post=0.5)
    end = inputs.geometry.window_end
    session = FreeSession("free_electricity", "after", end, end + timedelta(hours=2))
    plan = planned(replace(inputs, free_sessions=(session,)), config)

    assert plan.required_kwh == pytest.approx(12.24)
    purchase, = plan.daytime_purchases
    assert not purchase.refused
    assert purchase.energy_kwh == pytest.approx(3.76)
    window, = plan.charge_intent.daytime_windows
    assert window.target_soc_pct <= config.target_cap


def test_above_cap_session_after_window_keeps_the_stored_energy():
    # 20 kWh, cap 90 %, SoC 97 %: the window leaves 15 kWh (95 %), above the
    # 14 kWh cap room. The first session buys nothing; by the second, real
    # drains have left 0.2 kWh of headroom, not the 0.8 kWh a clamp to the cap
    # would invent (#1112). No purchase or window target exceeds the cap.
    config = cfg(capacity_kwh=20)
    now = datetime(2026, 1, 12, 23, tzinfo=LONDON)
    inputs = slot_inputs(now, config)
    end = inputs.geometry.window_end.astimezone(LONDON)
    sessions = (
        FreeSession("free_electricity", "s1", end + timedelta(minutes=30),
                    end + timedelta(hours=1, minutes=30)),
        FreeSession("free_electricity", "s2", end + timedelta(hours=2, minutes=30),
                    end + timedelta(hours=3, minutes=30)),
    )
    plan = planned(replace(inputs, soc=_soc(97), free_sessions=sessions), config)

    assert plan.required_kwh == 0
    assert plan.target_soc <= config.target_cap
    assert plan.soc_path[0][1] == pytest.approx(95)
    purchase, = plan.daytime_purchases
    assert purchase.session_id == "s2"
    assert purchase.energy_kwh == pytest.approx(0.2)
    window, = plan.charge_intent.daytime_windows
    assert window.target_soc_pct <= config.target_cap


def _session_inputs(now, config, soc, loads):
    """UTC slot inputs with explicit per-slot loads and a trusted SoC.

    ``loads`` is indexed by slot; it is padded or truncated to the geometry.
    """
    from zoneinfo import ZoneInfo

    from ha_spark.energy.horizon import compute_horizon_geometry
    from ha_spark.energy.models import PlannerInputs

    geometry = compute_horizon_geometry(now, config.window_start, config.window_end,
                                        ZoneInfo("UTC"))
    n = len(geometry.slot_starts)
    padded = (list(loads) + [0.0] * n)[:n]
    return PlannerInputs(
        soc=_soc(soc), solar_tomorrow_kwh=0, predicted_home_load_kwh=sum(padded),
        now=now, horizon_start=geometry.horizon_start, geometry=geometry,
        load_slots=tuple(padded),
    )


def test_below_reserve_session_run_keeps_the_gap_against_uncovered_load():
    # 20 kWh, reserve 20 %, SoC 10 %: the walk starts at the held -2 kWh.
    # A 15-minute session covers half of slot 0 (load 1.0 kWh), leaving 0.5 kWh
    # uncovered. The rate binds the buy at 3.1875 kW x 0.25 h = 0.796875 kWh.
    # The uncovered drain must not lift the gap: energy stays at
    # -2 + 0.796875 = -1.203125 kWh, so the window opens at
    # 20 + (-1.203125) / 20 x 100 = 13.984375 % (#1113).
    config = cfg(capacity_kwh=20)
    now = datetime(2026, 1, 5, 22, 30, tzinfo=UTC)
    n = 50
    loads = [0.0] * n
    loads[0] = 1.0
    loads[14:] = [0.25] * (n - 14)
    inputs = _session_inputs(now, config, 10, loads)
    session = FreeSession("free_electricity", "x", now, now + timedelta(minutes=15))
    plan = planned(replace(inputs, free_sessions=(session,)), config)

    purchase, = plan.daytime_purchases
    assert not purchase.refused
    assert purchase.energy_kwh == pytest.approx(0.796875)
    assert plan.charge_intent.expected_window_start_soc == pytest.approx(13.984375)
    assert plan.required_kwh == pytest.approx(10.203125)


def test_session_run_drain_stops_at_the_reserve_from_above():
    # 20 kWh, reserve 20 %, SoC 22 %: the walk starts at the held 0.4 kWh.
    # The same 15-minute session leaves 0.5 kWh of slot 0's 1.0 kWh load
    # uncovered, more than the 0.4 kWh held. The drain stops at the reserve
    # (0 kWh usable), then the 0.796875 kWh buy lands: energy = 0.796875 kWh,
    # not 0.4 - 0.5 + 0.796875 = 0.696875 kWh (#1113).
    config = cfg(capacity_kwh=20)
    now = datetime(2026, 1, 5, 22, 30, tzinfo=UTC)
    n = 50
    loads = [0.0] * n
    loads[0] = 1.0
    loads[14:] = [0.25] * (n - 14)
    inputs = _session_inputs(now, config, 22, loads)
    session = FreeSession("free_electricity", "x", now, now + timedelta(minutes=15))
    plan = planned(replace(inputs, free_sessions=(session,)), config)

    purchase, = plan.daytime_purchases
    assert not purchase.refused
    assert purchase.energy_kwh == pytest.approx(0.796875)
    # Window opens at 20 + 0.796875 / 20 x 100 = 23.984375 %.
    assert plan.charge_intent.expected_window_start_soc == pytest.approx(23.984375)


def test_walk_start_floored_at_what_the_battery_holds():
    # 20 kWh, reserve 20 %, SoC 30 %: usable 2 kWh. A legacy pre-window drain
    # of 5 kWh exceeds it; below the reserve the battery does not discharge,
    # so the walk starts floored at min(0, 2) = 0 kWh, not at 2 - 5 = -3 kWh.
    # The 1-hour session then buys at the 3.1875 kW rate: 3.1875 kWh, and the
    # window opens at 20 + 3.1875 / 20 x 100 = 35.9375 % (#1113).
    config = cfg(capacity_kwh=20)
    now = datetime(2026, 1, 5, 22, 30, tzinfo=UTC)
    inputs = _pre_window_inputs(now, 30, config)
    inputs = replace(inputs, pre_window_drain_kwh=5.0)
    session = FreeSession("free_electricity", "x", now, now + timedelta(hours=1))
    plan = planned(replace(inputs, free_sessions=(session,)), config)

    purchase, = plan.daytime_purchases
    assert not purchase.refused
    assert purchase.energy_kwh == pytest.approx(3.1875)
    assert plan.charge_intent.expected_window_start_soc == pytest.approx(35.9375)
    assert plan.required_kwh == pytest.approx(5.8125)


def test_window_balance_below_reserve_keeps_the_gap_through_the_straddle():
    # 20 kWh, reserve 20 %, SoC 10 %, window opens at 23:45 inside slot 2.
    # A 30-minute session buys 1.59375 kWh against the held -2 kWh, leaving
    # the walk balance at -0.40625 kWh. The straddle (half of slot 2's 1.0 kWh
    # load before the window) must not erase the gap: the balance stays at
    # -0.40625 kWh, so the window opens at 20 - 0.40625 / 20 x 100 = 17.96875 %
    # (#1113).
    config = cfg(capacity_kwh=20, window_start=time(23, 45), window_end=time(5, 45))
    now = datetime(2026, 1, 5, 22, 30, tzinfo=UTC)
    loads = [0.0] * 51
    loads[2] = 1.0  # the straddle slot: window opens half-way through it
    loads[15:] = [0.25] * 36
    inputs = _session_inputs(now, config, 10, loads)
    session = FreeSession("free_electricity", "x", now, now + timedelta(minutes=30))
    plan = planned(replace(inputs, free_sessions=(session,)), config)

    purchase, = plan.daytime_purchases
    assert not purchase.refused
    assert purchase.energy_kwh == pytest.approx(1.59375)
    assert plan.charge_intent.expected_window_start_soc == pytest.approx(17.96875)


def test_window_balance_draining_from_above_stops_at_the_reserve():
    # 20 kWh, reserve 20 %, SoC 10 % (held -2 kWh), window opens at 23:45
    # inside slot 2. A 1-hour session buys 3.1875 kWh, lifting the walk balance
    # to 1.1875 kWh — above the reserve. The straddle (half of slot 2's 3.0 kWh
    # load = 1.5 kWh) would drain it to -0.3125 kWh; the reserve floor holds it
    # at 0 kWh, so the window opens at the reserve itself: 20 % (#1113).
    config = cfg(capacity_kwh=20, window_start=time(23, 45), window_end=time(5, 45))
    now = datetime(2026, 1, 5, 22, 30, tzinfo=UTC)
    loads = [0.0] * 51
    loads[2] = 3.0  # the straddle slot: half its load falls before the window
    loads[15:] = [0.25] * 36
    inputs = _session_inputs(now, config, 10, loads)
    session = FreeSession("free_electricity", "x", now, now + timedelta(hours=1))
    plan = planned(replace(inputs, free_sessions=(session,)), config)

    purchase, = plan.daytime_purchases
    assert not purchase.refused
    assert purchase.energy_kwh == pytest.approx(3.1875)
    assert plan.charge_intent.expected_window_start_soc == pytest.approx(20.0)


def test_below_reserve_cost_counts_the_gap_as_held_not_imported():
    # 20 kWh, reserve 20 %, SoC 10 % (held -2 kWh). Slot 0 has 1.0 kWh of load
    # covered by a free 30-minute session (buys 1.59375 kWh at £0); slot 1 has
    # 1.0 kWh uncovered at £0.30. No post-window load.
    #
    # Cost loop, slot 0: net is zeroed by the session, so drain = 0. The held
    # -2 kWh is not an import: missing = max(0, 0 - max(0, -2)) = 0, and
    # house_import = original 1.0 - 0 + 0 + 0 = 1.0 kWh at £0.30 = £0.30.
    # The session adds 1.59375 kWh: energy = -2 + 1.59375 = -0.40625 kWh.
    # Slot 1: drain = 1.0. missing = max(0, 1.0 - max(0, -0.40625)) = 1.0
    # (the gap below the reserve is not an import). house_import = 1.0 -
    # 1.0 + 0 + 1.0 = 1.0 kWh at £0.30 = £0.30. House cost = £0.60.
    # The window buys required = 0.40625 kWh at £0.069 = £0.02803125.
    # The free session costs £0. planned_cost = 0.60 + 0.02803125 = £0.62803125.
    config = cfg(capacity_kwh=20)
    now = datetime(2026, 1, 5, 22, 30, tzinfo=UTC)
    loads = [0.0] * 50
    loads[0] = 1.0
    loads[1] = 1.0
    inputs = _session_inputs(now, config, 10, loads)
    session = FreeSession("free_electricity", "x", now, now + timedelta(minutes=30))
    plan = planned(replace(inputs, free_sessions=(session,)), config)

    purchase, = plan.daytime_purchases
    assert not purchase.refused
    assert purchase.energy_kwh == pytest.approx(1.59375)
    assert plan.required_kwh == pytest.approx(0.40625)
    # 2 slots x 1.0 kWh at £0.30 + 0.40625 kWh at £0.069 + free session at £0.
    assert plan.planned_cost == pytest.approx(0.6 + 0.40625 * 0.069)


def test_cost_keeps_stored_energy_above_the_cap_before_a_purchase():
    # 5 kWh, reserve 20 %, cap 90 %, SoC 97 %: 3.85 kWh held, 0.35 kWh more
    # than the 3.5 kWh the cap allows. Slot 0 has no load, slot 1 uses 1 kWh
    # (2.85 left), and the free session in slot 2 fills to the cap: 0.65 kWh.
    # Slot 3 needs 4 kWh from the 3.5 held, so 0.5 kWh is imported at £0.30.
    # Clamping slot 0 to the cap would lose 0.35 kWh and import 0.85 (#1112).
    config = cfg(capacity_kwh=5)
    now = datetime(2026, 1, 5, 21, 30, tzinfo=UTC)
    inputs = _session_inputs(now, config, 97, [0.0, 1.0, 0.0, 4.0])
    session = FreeSession("free_electricity", "x", now + timedelta(hours=1),
                          now + timedelta(hours=1, minutes=30))
    plan = planned(replace(inputs, free_sessions=(session,)), config)

    purchase, = plan.daytime_purchases
    assert not purchase.refused
    assert purchase.energy_kwh == pytest.approx(0.65)
    assert plan.required_kwh == pytest.approx(0)
    assert plan.planned_cost == pytest.approx(0.5 * 0.30)


def test_below_reserve_after_window_session_buys_the_gap_plus_cap_room() -> None:
    # 20 kWh, reserve 20 %, SoC 2 % (held -3.6 kWh), planned at 05:00 inside the
    # window (ends 05:30), no load. The remaining half hour at 62.5 A adds
    # 3.1875 kW x 0.5 h = 1.59375 kWh, leaving -2.00625 kWh. The free session
    # after the window sees the 14 kWh cap room plus the 2.00625 kWh gap:
    # 16.00625 kWh (the 3.1875 kW rate over 8 h allows 25.5 kWh) (#1113).
    config = cfg(capacity_kwh=20)
    now = datetime(2026, 1, 5, 5, 0, tzinfo=UTC)
    inputs = _session_inputs(now, config, 2, [0.0])
    end = inputs.geometry.window_end
    session = FreeSession("free_electricity", "x", end, end + timedelta(hours=8))
    plan = planned(replace(inputs, free_sessions=(session,)), config)

    assert plan.required_kwh == pytest.approx(1.59375)
    purchase, = plan.daytime_purchases
    assert not purchase.refused
    assert purchase.energy_kwh == pytest.approx(16.00625)


def _legacy_inputs(horizon_start, config, soc, loads, **kw):
    """Old-caller inputs: no geometry, horizon_start at the window start."""
    return PlannerInputs(
        soc=_soc(soc), solar_tomorrow_kwh=0.0, predicted_home_load_kwh=sum(loads),
        horizon_start=horizon_start, load_slots=tuple(loads),
        solar_slots=(0.0,) * len(loads), **kw,
    )


def test_legacy_after_window_walk_starts_at_the_reserve_floor() -> None:
    # Old caller, 20 kWh, reserve 50 %, cap 90 %, SoC 0 % (held -10 kWh), 20 A
    # window (6.12 kWh), no load. The window leaves -10 + 6.12 = -3.88 kWh.
    # Legacy callers floor the after-window walk at the reserve (0 kWh), so the
    # free session sees the full cap room 20 x (90-50)/100 = 8 kWh; the 1.02 kW
    # rate over 10 h allows 10.2 kWh, so the cap room binds: 8 kWh (#1113).
    config = cfg(capacity_kwh=20, min_soc=50, max_current_a=20)
    horizon_start = datetime(2026, 1, 5, 23, 30, tzinfo=UTC)
    inputs = _legacy_inputs(horizon_start, config, 0, [0.0] * 48)
    end = horizon_start + timedelta(hours=config.window_hours)
    session = FreeSession("free_electricity", "x", end, end + timedelta(hours=10))
    plan = planned(replace(inputs, free_sessions=(session,)), config)

    assert plan.required_kwh == pytest.approx(6.12)
    purchase, = plan.daytime_purchases
    assert not purchase.refused
    assert purchase.energy_kwh == pytest.approx(8.0)


def test_legacy_cost_starts_at_the_reserve_floor_below_it() -> None:
    # Old caller, 20 kWh, reserve 20 %, SoC 10 % (raw -2 kWh), 20 A window
    # (6.12 kWh), 5 kWh in the first post-window slot, a free session later.
    # The window buys 6.12 kWh at £0.069 = £0.42228. Legacy callers start the
    # cost ledger at the reserve (0 kWh, not -2); the window charge lifts it to
    # 6.12 kWh, which covers the 5 kWh load, so no peak import is counted and
    # the free session costs £0 (#1113).
    config = cfg(capacity_kwh=20, max_current_a=20)
    horizon_start = datetime(2026, 1, 5, 23, 30, tzinfo=UTC)
    loads = [0.0] * 48
    loads[12] = 5.0
    inputs = _legacy_inputs(horizon_start, config, 10, loads)
    slot20 = horizon_start + timedelta(minutes=30 * 20)
    session = FreeSession("free_electricity", "x", slot20, slot20 + timedelta(minutes=30))
    plan = planned(replace(inputs, free_sessions=(session,)), config)

    purchase, = plan.daytime_purchases
    assert not purchase.refused
    assert plan.required_kwh == pytest.approx(6.12)
    assert plan.planned_cost == pytest.approx(6.12 * 0.069)


def test_legacy_session_cuts_stored_energy_above_the_cap_to_the_cap() -> None:
    # Old caller, 20 kWh, reserve 20 %, cap 90 % (room 14 kWh), SoC 97 % (15.4
    # kWh held). The first free session (06:00-07:00) buys nothing (no
    # headroom) but cuts the stored energy to the 14 kWh cap; the 2 x 0.5 kWh
    # load between the sessions drains it to 13 kWh, leaving 1 kWh of headroom
    # that the second session (08:00-09:00) buys (#1112).
    config = cfg(capacity_kwh=20)
    horizon_start = datetime(2026, 1, 5, 23, 30, tzinfo=UTC)
    loads = [0.0] * 48
    loads[15] = 0.5
    loads[16] = 0.5
    inputs = _legacy_inputs(horizon_start, config, 97, loads)

    def at(hours: float) -> datetime:
        return horizon_start + timedelta(hours=hours)

    sessions = (
        FreeSession("free_electricity", "s1", at(6.5), at(7.5)),
        FreeSession("free_electricity", "s2", at(8.5), at(9.5)),
    )
    plan = planned(replace(inputs, free_sessions=sessions), config)

    purchase, = plan.daytime_purchases
    assert purchase.session_id == "s2"
    assert not purchase.refused
    assert purchase.energy_kwh == pytest.approx(1.0)


def test_legacy_cost_ceiling_cuts_stored_energy_to_the_cap() -> None:
    # Old caller, 5 kWh, reserve 20 %, cap 90 % (room 3.5 kWh), SoC 97 % (3.85
    # kWh held), 2 kWh in each of the first two post-window slots, a free
    # session later. Legacy callers cut the cost ledger to the cap room:
    # 3.85 -> 3.5 kWh at the first slot. The first 2 kWh load leaves 1.5 kWh,
    # so the second imports 2 - 1.5 = 0.5 kWh at £0.30 = £0.15; the window buys
    # nothing (no room above the cap) and the session is free (#1112).
    config = cfg(capacity_kwh=5)
    horizon_start = datetime(2026, 1, 5, 23, 30, tzinfo=UTC)
    loads = [0.0] * 48
    loads[12] = 2.0
    loads[13] = 2.0
    inputs = _legacy_inputs(horizon_start, config, 97, loads)
    slot20 = horizon_start + timedelta(minutes=30 * 20)
    session = FreeSession("free_electricity", "x", slot20, slot20 + timedelta(minutes=30))
    plan = planned(replace(inputs, free_sessions=(session,)), config)

    purchase, = plan.daytime_purchases
    assert not purchase.refused
    assert plan.required_kwh == 0.0
    assert plan.planned_cost == pytest.approx(0.5 * 0.30)
