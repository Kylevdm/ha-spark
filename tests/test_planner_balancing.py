"""Balancing changes the overnight booking, not the cap used by other purchases."""

from dataclasses import replace
from datetime import UTC, datetime, time, timedelta

import pytest

from ha_spark.api.contract import IntegrationLink
from ha_spark.config import Settings
from ha_spark.devices.execution import ExecutionContext
from ha_spark.devices.inverters.solis import solis_current_a
from ha_spark.energy.balancing import BalancingRecord, FullChargeEvaluator, load_record
from ha_spark.energy.models import FreeSession, LoadForecast, PlannerInputs
from ha_spark.energy.plan_run import PlanRun, StoredPlanRun
from ha_spark.energy.planner import _soc_series, compute_plan
from ha_spark.energy.readiness_ledger import PlanRevision, ReadinessLedger, record_slot
from ha_spark.energy.scheduler import EvHoldState, _balancing_tick
from ha_spark.energy.soc_monitor import SocMonitor
from ha_spark.energy.tariff import apply_import_overlay, fixed_schedule
from ha_spark.energy.topology_record import LoadedTopology
from tests.test_planner import (
    _SAME_DAY_EVENT,
    _current_event_inputs,
    _pre_window_inputs,
    _same_day_cfg,
    _same_day_inputs,
    _soc,
    _soc_unavailable,
    cfg,
)
from tests.test_planner_limits import native
from tests.test_planner_slots_view import slot_inputs

WINDOW = datetime(2026, 1, 12, 23, 30, tzinfo=UTC)
DUE = WINDOW - timedelta(days=8)


def _compute(inputs, config, **kwargs):
    schedule = apply_import_overlay(fixed_schedule(inputs, config), inputs, config)
    return compute_plan(inputs, config, schedule, **kwargs)


def _idle_inputs(now, config, soc=60):
    inputs = slot_inputs(now, config)
    zeros = (0.0,) * len(inputs.load_slots)
    return replace(inputs, soc=_soc(soc), load_slots=zeros, solar_slots=zeros)


@pytest.mark.parametrize("strategy", ["deficit", "fill"])
def test_due_fills_to_100_regardless_of_strategy(strategy):
    config = cfg(strategy=strategy)
    now = WINDOW - timedelta(hours=1)
    inputs = _idle_inputs(now, config)
    # Size from the predicted balance at the window, after 1 kWh of drain.
    inputs = replace(inputs, pre_window_drain_kwh=1.0, balancing_reference_at=DUE)
    plan = _compute(inputs, config)

    assert plan.balancing_due and plan.charge_intent.balancing
    assert plan.balancing_reaches_full is True
    assert plan.required_kwh == pytest.approx(config.capacity_kwh * 0.4 + 1.0)
    assert plan.target_soc == plan.charge_intent.target_soc_pct == 100.0
    assert plan.soc_path[0] == (inputs.geometry.window_end, 100.0)
    inside = WINDOW + timedelta(hours=5)
    assert config.target_cap < next(p.soc_pct for p in plan.view.soc if p.at == inside) < 100


def test_not_due_and_setting_off_give_identical_plans():
    config = cfg()
    inputs = slot_inputs(WINDOW, config)
    ordinary = _compute(inputs, config)
    off = _compute(replace(inputs, balancing_reference_at=None), config)
    not_due = _compute(replace(inputs, balancing_reference_at=WINDOW - timedelta(days=6)), config)

    assert not_due == off == ordinary
    assert not ordinary.balancing_due and not ordinary.charge_intent.balancing
    assert ordinary.balancing_reaches_full is None


def test_reference_without_geometry_does_not_enable_balancing():
    config = cfg()
    inputs = replace(slot_inputs(WINDOW, config), geometry=None, horizon_start=None,
                     load_slots=None, solar_slots=None)
    assert _compute(replace(inputs, balancing_reference_at=DUE), config) == _compute(inputs, config)


@pytest.mark.parametrize("minutes_after_start", [0, 1])
def test_interval_is_checked_at_the_window_start(minutes_after_start):
    config = cfg()
    now = WINDOW + timedelta(hours=3)
    reference = WINDOW - timedelta(days=7) + timedelta(minutes=minutes_after_start)
    plan = _compute(slot_inputs(now, config, balancing_reference_at=reference), config)
    assert plan.balancing_due is (minutes_after_start == 0)


async def test_replan_at_full_keeps_balancing_until_the_window_ends(tmp_path):
    config = cfg()
    settings = Settings(db_path=str(tmp_path / "battery.db"))
    monitor = SocMonitor.load(settings)
    record = BalancingRecord(first_seen_at=DUE)
    evaluator = FullChargeEvaluator()

    def replan(now, soc):
        inputs = replace(_idle_inputs(now, config, soc),
                         balancing_reference_at=record.last_full_at or record.first_seen_at)
        schedule = fixed_schedule(inputs, config)
        plan = compute_plan(inputs, config, schedule)
        return PlanRun(plan, inputs, config, schedule, "test", LoadForecast(0, None, "test"))

    def observe(now, *, in_window):
        return evaluator.observe(
            now, _soc(100), in_balancing_window=in_window, battery_power_readable=True,
            charge_current_verified=True, interrupted=False,
        )

    assert replan(WINDOW, 60).plan.balancing_due
    for minute in range(121):
        assert observe(WINDOW + timedelta(minutes=minute), in_window=True) is None
    # The evaluator saw a full mid-window but hasn't published it to the record.
    assert record.last_full_at is None
    mid_window = WINDOW + timedelta(hours=3)
    stored = StoredPlanRun(replan(mid_window, 100), ev_hold_active=False)
    later = stored.run.plan
    assert later.balancing_due and later.charge_intent.balancing
    assert later.charge_intent.balancing_current
    assert later.required_kwh == 0
    assert later.target_soc == 100
    assert later.balancing_reaches_full is True

    link = IntegrationLink(None, None, False)
    ev_hold = EvHoldState()
    record = await _balancing_tick(settings, evaluator, record, mid_window, _soc(100), monitor,
                                   stored, False, link, ev_hold)
    assert record.last_full_at is None
    close = stored.run.inputs.geometry.window_end
    record = await _balancing_tick(settings, evaluator, record, close, _soc(100), monitor,
                                   stored, False, link, ev_hold)
    assert record.last_full_at == close
    assert load_record(settings, close) == record
    next_night = replan(WINDOW + timedelta(days=1), 60).plan
    assert not next_night.balancing_due and not next_night.charge_intent.balancing


def test_short_window_fills_only_to_its_current_ceiling():
    config = cfg()
    now = WINDOW + timedelta(hours=5, minutes=45)
    inputs = replace(_idle_inputs(now, config), balancing_reference_at=DUE)
    plan = _compute(inputs, config)
    ceiling_kwh = config.max_current_a * config.voltage_v / 1000 * 0.25

    assert plan.balancing_due
    assert plan.required_kwh == pytest.approx(ceiling_kwh)
    assert plan.target_soc == pytest.approx(60 + ceiling_kwh / config.capacity_kwh * 100)
    assert plan.balancing_reaches_full is False


def test_balancing_counts_room_below_the_discharge_floor():
    config = cfg(capacity_kwh=10)
    inputs = replace(_idle_inputs(WINDOW, config, soc=10), balancing_reference_at=DUE)
    plan = _compute(inputs, config)
    assert plan.required_kwh == 9
    assert plan.target_soc == 100
    assert plan.balancing_reaches_full is True


def test_balancing_shortfall_excludes_energy_spent_reaching_the_discharge_floor():
    config = cfg(capacity_kwh=10)
    inputs = _idle_inputs(WINDOW, config, soc=10)
    first_peak = inputs.geometry.window_slot_range[1]
    # 8.5 kWh of peak load; only 8 kWh of a full battery is usable above 20%.
    load = list(inputs.load_slots)
    load[first_peak:first_peak + 6] = [1.5] * 5 + [1]
    plan = _compute(replace(inputs, load_slots=tuple(load), balancing_reference_at=DUE), config)

    assert plan.balancing_due
    assert plan.required_kwh == pytest.approx(9)
    assert plan.shortfall_after_window_kwh == pytest.approx(0.5)


@pytest.mark.parametrize("soc, reaches_full", [(60, False), (95, True)])
def test_deficit_strategy_reports_if_balancing_hits_the_charge_limit(soc, reaches_full):
    config = cfg(capacity_kwh=10, strategy="deficit")
    now = WINDOW + timedelta(hours=5, minutes=45)
    inputs = replace(_idle_inputs(now, config, soc=soc), balancing_reference_at=DUE)
    plan = _compute(inputs, config)

    assert plan.balancing_due and plan.deficit_kwh == 0
    assert plan.balancing_reaches_full is reaches_full
    if reaches_full:
        assert plan.hardware_limit_reason is None
        assert plan.target_soc == 100
    else:
        assert plan.hardware_limit_reason == "Charging limited by hardware: legacy_inverter."
        assert plan.target_soc < 100


def test_balancing_uses_checked_soc_and_stays_bounded_by_unavailable_limits():
    config = cfg()
    inputs = replace(_idle_inputs(WINDOW, config), balancing_reference_at=DUE,
                     soc=replace(_soc_unavailable(), value=100))
    plan = _compute(inputs, config, limits_unavailable="No accepted limits")
    assert plan.balancing_due
    assert plan.soc_now == 0
    assert plan.target_soc == plan.required_kwh == 0
    assert plan.balancing_reaches_full is False
    assert not plan.charge_intent.balancing_current
    untrusted = _compute(inputs, config)
    assert untrusted.balancing_due and not untrusted.charge_intent.balancing_current
    trusted = _compute(replace(inputs, soc=_soc(100)), config, limits_unavailable="No limits")
    assert trusted.balancing_due and not trusted.charge_intent.balancing_current


def test_balancing_due_without_connection_import_headroom_requests_no_current():
    config = cfg()
    topology = native(config, import_a=10)
    inputs = _idle_inputs(WINDOW, config)
    # 1.2 kWh per half-hour uses the full 10 A × 240 V connection limit.
    inputs = replace(inputs, load_slots=(1.2,) * len(inputs.load_slots), balancing_reference_at=DUE)
    plan = _compute(inputs, config, topology=topology)
    settings = Settings(inverter="solis", timezone="UTC", balancing_charge_enabled=True)
    context = ExecutionContext()
    context.limits_record = LoadedTopology("native", 1, topology)

    assert plan.balancing_due
    assert plan.limits_reason is None
    assert plan.charge_intent.soc.ok and plan.charge_intent.export is None
    assert plan.required_kwh == 0
    assert not plan.charge_intent.balancing_current
    assert solis_current_a(plan.charge_intent, settings, context) == 0
    assert plan.inverter_allocations
    assert all(allocation.charge_a == 0 for allocation in plan.inverter_allocations)


def test_export_overlap_wins_until_the_export_ends():
    config = _same_day_cfg()
    event = replace(
        _SAME_DAY_EVENT, start=datetime(2026, 6, 8, 23, tzinfo=UTC),
        end=datetime(2026, 6, 9, 0, tzinfo=UTC),
    )
    now = event.start - timedelta(minutes=30)
    inputs = _current_event_inputs(_same_day_inputs(soc_now=60, now=now, event=event), config)
    reference = inputs.geometry.window_start - timedelta(days=8)
    plan = _compute(replace(inputs, balancing_reference_at=reference), config)

    assert plan.charge_intent.export is not None
    assert plan.balancing_due and plan.charge_intent.balancing
    assert plan.required_kwh == 0
    assert plan.balancing_reaches_full is False
    assert plan.target_soc == plan.charge_intent.expected_window_start_soc
    assert not plan.charge_intent.balancing_current
    settings = Settings(timezone="Europe/London")
    intent = replace(plan.charge_intent, soc=replace(plan.soc, observed_at=now))
    assert solis_current_a(intent, settings) == 0

    later = _compute(slot_inputs(event.end, config, balancing_reference_at=reference), config)
    assert later.charge_intent.export is None
    assert later.balancing_due and later.required_kwh > 0


def test_daytime_purchases_and_reservations_keep_the_normal_cap():
    config = cfg(capacity_kwh=10, strategy="fill")
    now = WINDOW - timedelta(hours=10)
    inputs = _idle_inputs(now, config, soc=30)
    before = FreeSession("free_electricity", "before", now, now + timedelta(hours=3))
    after_start = inputs.geometry.window_end
    after = FreeSession("free_electricity", "after", after_start, after_start + timedelta(hours=2))
    inputs = replace(inputs, free_sessions=(before, after))
    ordinary = _compute(inputs, config)
    balanced = _compute(replace(inputs, balancing_reference_at=DUE), config)

    purchase, = balanced.daytime_purchases
    assert purchase.session_id == before.session_id
    assert purchase.energy_kwh == pytest.approx(config.capacity_kwh * 0.6)
    assert balanced.daytime_purchases == ordinary.daytime_purchases
    assert balanced.reservations == ordinary.reservations
    assert balanced.charge_intent.daytime_windows == ordinary.charge_intent.daytime_windows
    assert balanced.charge_intent.daytime_windows[0].target_soc_pct == config.target_cap
    assert balanced.required_kwh == pytest.approx(config.capacity_kwh * 0.1)
    assert balanced.target_soc == 100


def test_first_daytime_session_preserves_balancing_energy_for_later_purchase():
    config = cfg(capacity_kwh=10)
    inputs = _idle_inputs(WINDOW, config)
    close = inputs.geometry.window_end
    early = FreeSession("free_electricity", "early", close, close + timedelta(minutes=30))
    late = FreeSession("free_electricity", "late", early.end + timedelta(minutes=30),
                       early.end + timedelta(hours=1))
    load = list(inputs.load_slots)
    load[inputs.geometry.slot_starts.index(early.end)] = 1.5
    plan = _compute(replace(inputs, load_slots=tuple(load), free_sessions=(early, late),
                            balancing_reference_at=DUE), config)

    assert plan.target_soc == 100
    purchase, = plan.daytime_purchases
    assert purchase.session_id == late.session_id
    # 100% minus 1.5 kWh leaves 85%, so the later session buys only up to 90%.
    assert purchase.energy_kwh == pytest.approx(0.5)


def test_cost_carries_balancing_energy_above_cap_after_a_daytime_purchase():
    config = cfg(capacity_kwh=10)
    now = WINDOW - timedelta(hours=3)
    inputs = _idle_inputs(now, config, soc=30)
    session = FreeSession("free_electricity", "before", now, WINDOW)
    load = list(inputs.load_slots)
    first_peak = inputs.geometry.window_slot_range[1]
    load[first_peak:first_peak + 5] = [1.5] * 5
    inputs = replace(inputs, load_slots=tuple(load), free_sessions=(session,),
                     balancing_reference_at=DUE)
    schedule = apply_import_overlay(fixed_schedule(inputs, config), inputs, config)
    plan = compute_plan(inputs, config, schedule)

    purchase, = plan.daytime_purchases
    assert purchase.energy_kwh == pytest.approx(6)
    assert purchase.effective_price == 0
    assert plan.required_kwh == pytest.approx(1)
    # The full battery covers all 7.5 kWh of peak load, so only the top-up costs money.
    assert plan.planned_cost == pytest.approx(schedule.cheap_rate)


def test_balancing_view_interpolates_above_cap_after_window():
    config = cfg(capacity_kwh=10)
    now = WINDOW - timedelta(hours=3)
    inputs = _idle_inputs(now, config, soc=30)
    session = FreeSession("free_electricity", "before", now, WINDOW)
    close = inputs.geometry.window_end
    after = close + timedelta(minutes=30)
    load = list(inputs.load_slots)
    load[inputs.geometry.slot_starts.index(close)] = 0.25
    inputs = replace(inputs, load_slots=tuple(load), free_sessions=(session,),
                     balancing_reference_at=DUE)
    schedule = apply_import_overlay(fixed_schedule(inputs, config), inputs, config)
    plan = compute_plan(inputs, config, schedule)
    assert len(plan.daytime_purchases) == 1
    view_at_after = next(point.soc_pct for point in plan.view.soc if point.at == after)
    assert view_at_after == pytest.approx(97.5)

    # Omit this ledger point so the view has to integrate the first half-hour of load.
    sparse_path = tuple(point for point in plan.soc_path if point[0] != after)
    series = _soc_series(replace(plan, soc_path=sparse_path), inputs, config, schedule, load)
    assert next(point.soc_pct for point in series if point.at == after) == pytest.approx(97.5)


def test_post_window_export_funding_does_not_count_the_balancing_top_up():
    config = _same_day_cfg()
    event = replace(_SAME_DAY_EVENT, start=WINDOW + timedelta(hours=9),
                    end=WINDOW + timedelta(hours=10), updated_at=WINDOW)
    inputs = replace(slot_inputs(WINDOW, config), soc=_soc(80), flexibility_event=event)
    ordinary = _compute(inputs, config)
    balanced = _compute(replace(inputs, balancing_reference_at=DUE), config)

    assert ordinary.charge_intent.export is not None
    assert balanced.target_soc > ordinary.target_soc
    assert balanced.charge_intent.export == ordinary.charge_intent.export
    assert balanced.export_funding == ordinary.export_funding
    assert balanced.export_skips == ordinary.export_skips
    assert balanced.reservations == ordinary.reservations
    assert balanced.charge_funded_reservations == ordinary.charge_funded_reservations


async def test_readiness_uses_100_only_in_the_plans_balancing_window(tmp_path):
    config = cfg(window_start=time(23, 45))
    inputs = slot_inputs(WINDOW, config, balancing_reference_at=DUE)
    schedule = fixed_schedule(inputs, config)
    plan = compute_plan(inputs, config, schedule)
    run = PlanRun(plan, inputs, config, schedule, "test", LoadForecast(10, None, "test"))
    revision = PlanRevision("balance", WINDOW, run, 1000, 1)
    path = str(tmp_path / "ledger.db")
    # The first and last slots both overlap the recurring cheap window, but
    # only the first belongs to the overnight window that this plan balances.
    for at in (WINDOW, inputs.geometry.window_end, WINDOW + timedelta(days=1)):
        await record_slot(path, at, revision, "observe", inputs.soc)
    rows = await ReadinessLedger(path).slots(WINDOW, WINDOW + timedelta(days=2))
    assert [row.charge_window_fraction for row in rows] == [0.5, 0, 0.5]
    assert [row.target_cap for row in rows] == [100, config.target_cap, config.target_cap]


def test_balancing_target_counts_the_gap_below_the_reserve() -> None:
    # 20 kWh, reserve 20 %, SoC 10 % (held -2 kWh), 20 A window (6.12 kWh),
    # 22:30, balancing due, no load. The target is built from the window-start
    # balance: 20 + (-2 + 6.12) / 20 x 100 = 40.6 %, not from the reserve floor
    # (which would give 20 + 6.12 / 20 x 100 = 50.6 %) (#1113).
    config = cfg(capacity_kwh=20, max_current_a=20)
    now = datetime(2026, 1, 5, 22, 30, tzinfo=UTC)
    inputs = _pre_window_inputs(now, 10, config, pre=0.0, post=0.0)
    assert inputs.geometry is not None
    reference = inputs.geometry.window_start - timedelta(days=8)
    plan = _compute(replace(inputs, balancing_reference_at=reference), config)

    assert plan.balancing_due
    assert plan.required_kwh == pytest.approx(6.12)
    assert plan.target_soc == pytest.approx(40.6)


def test_legacy_balancing_floors_the_after_charge_energy_at_the_reserve() -> None:
    # Old caller (no geometry), 20 kWh, reserve 20 %, SoC 10 % (raw -2 kWh),
    # 2 A window (0.612 kWh), balancing due, 0.5 kWh in each of the 36
    # post-window slots (deficit 18 kWh). The window leaves -2 + 0.612 =
    # -1.388 kWh; legacy callers floor the after-charge energy at the reserve
    # (0 kWh), so all 18 kWh is uncovered: shortfall 18 kWh and cost
    # 0.612 x £0.069 + 18 x £0.30 = £5.442228 (#1113).
    config = cfg(capacity_kwh=20, max_current_a=2)
    horizon_start = datetime(2026, 1, 5, 23, 30, tzinfo=UTC)
    loads = [0.0] * 12 + [0.5] * 36
    inputs = PlannerInputs(
        soc=_soc(10), solar_tomorrow_kwh=0.0, predicted_home_load_kwh=18.0,
        horizon_start=horizon_start, load_slots=tuple(loads),
        solar_slots=(0.0,) * 48,
        balancing_reference_at=horizon_start - timedelta(days=8),
    )
    plan = _compute(inputs, config)

    assert plan.balancing_due
    assert plan.required_kwh == pytest.approx(0.612)
    assert plan.shortfall_after_window_kwh == pytest.approx(18.0)
    assert plan.planned_cost == pytest.approx(0.612 * 0.069 + 18.0 * 0.30)
