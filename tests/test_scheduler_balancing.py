"""The daemon supplies live, hold-aware evidence to the balancing evaluator."""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import httpx
import pytest

from ha_spark.api.contract import IntegrationLink
from ha_spark.api.snapshot_v4 import Authority, Fallback, Hold, SnapshotV4
from ha_spark.authority import FALLBACK_CAUSE_SOC_INTEGRITY, FallbackState, HoldDevice, HoldRecord
from ha_spark.config import Settings
from ha_spark.devices.execution import ExecutionContext
from ha_spark.energy import scheduler
from ha_spark.energy.balancing import BalancingRecord, FullChargeEvaluator
from ha_spark.energy.models import LoadForecast
from ha_spark.energy.plan_run import PlanRun, StoredPlanRun
from ha_spark.energy.scheduler import EvHoldState
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus
from ha_spark.energy.soc_monitor import SocMonitor
from ha_spark.energy.tariff import fixed_schedule
from tests.authority_helpers import seed_authority
from tests.test_planner import cfg
from tests.test_planner_balancing import DUE, WINDOW, _compute, _idle_inputs

MINUTE = timedelta(minutes=1)


@pytest.fixture
def site(tmp_path, monkeypatch):
    settings = Settings(ha_url="http://ha.test", ha_token="test", inverter="solis",
                        battery_power_entity="sensor.battery_power", balancing_charge_enabled=True,
                        db_path=str(tmp_path / "events.db"))
    config = cfg()
    inputs = replace(_idle_inputs(WINDOW, config, 100), balancing_reference_at=DUE)
    plan = _compute(inputs, config)
    run = PlanRun(plan, inputs, config, fixed_schedule(inputs, config), "test",
                  LoadForecast(0, None, "test"))
    stored = StoredPlanRun(run, ev_hold_active=False)
    context = ExecutionContext()
    store = seed_authority(settings, "optimise", context=context)
    monkeypatch.setattr(scheduler, "execution_context", lambda: context)
    return settings, stored, context, store


@pytest.mark.parametrize("interruption, samples, full", [
    (None, 121, True),
    ("balancing_current_suppressed", 121, False),
    ("ev", 121, False),
    ("plan", 121, False),
    ("untrusted_plan_hold", 121, False),
    ("store", 121, False),
    ("no_store", 121, False),
    ("no_state", 121, False),
    ("missing_marker", 121, False),
    ("no_plan_at_close", 121, False),
    ("zero", 121, False),
    ("power", 121, False),
    ("power_stale", 121, False),
    ("power_future", 121, False),
    ("power_missing_report", 121, False),
    ("power_http_error", 121, False),
    ("durable_fallback", 121, False),
    ("raises", 121, False),
    ("zero", 182, True),  # Minute 61 starts a new two-hour streak.
])
async def test_balancing_tick_needs_continuous_live_evidence(
    site, monkeypatch, respx_mock, interruption, samples, full,
):
    settings, stored, context, store = site
    suppressed = interruption == "balancing_current_suppressed"
    if suppressed:
        run = stored.run
        assert run.plan.balancing_due and run.plan.charge_intent.balancing
        intent = replace(run.plan.charge_intent, balancing_current=False)
        stored = replace(stored, run=replace(run, plan=replace(run.plan, charge_intent=intent)))
    monitor = SocMonitor()
    evaluator = FullChargeEvaluator()
    observe = Mock(wraps=evaluator.observe)
    monkeypatch.setattr(evaluator, "observe", observe)
    record = BalancingRecord(first_seen_at=DUE)
    link = IntegrationLink(None, None, False)
    record_full = Mock(wraps=scheduler.record_full)
    monkeypatch.setattr(scheduler, "record_full", record_full)

    reads = []
    fault_at = WINDOW + 60 * MINUTE

    def power_response(_request):
        if fault == "power_http_error":
            return httpx.Response(503)
        report_at = now
        if fault == "power_stale":
            report_at -= 6 * MINUTE
        if fault == "power_future":
            report_at += timedelta(seconds=1)
        payload = {
            "entity_id": settings.battery_power_entity, "state": "0",
            "last_updated": now.isoformat(),
        }
        if fault != "power_missing_report":
            payload["last_reported"] = report_at.isoformat()
        return httpx.Response(200, json=payload)

    power_get = respx_mock.get(f"{settings.ha_rest_url}/states/{settings.battery_power_entity}")
    power_get.mock(side_effect=power_response)

    class Device:
        async def verified_charge_current_a(self, now):
            reads.append(now)
            if now == fault_at:
                if interruption == "raises":
                    raise RuntimeError("read failed")
                if interruption == "zero":
                    return 0.0
            return 20.0

    monkeypatch.setattr(scheduler, "inverter_device", lambda *_: Device())
    previous_state = store.state
    marker = store.marker_path.read_bytes()
    for minute in range(samples):
        now = WINDOW + minute * MINUTE
        fault = interruption if now == fault_at else None
        current_plan = stored
        if fault in ("plan", "untrusted_plan_hold"):
            run = stored.run
            intent = replace(run.plan.charge_intent, holds=((now, now + MINUTE),)
                             if fault == "plan" else (), hold_trusted=fault == "plan")
            plan = replace(run.plan, charge_intent=intent)
            current_plan = replace(stored, run=replace(run, plan=plan))
        if fault == "store":
            hold = HoldRecord(cause="ev", started_at=now,
                              device=HoldDevice(driver="solis", power_switch="select.power",
                                                hub="solis_control", slave=1))
            store.save(previous_state.model_copy(update={"holds": (hold,)}))
        elif fault == "durable_fallback":
            fallback = FallbackState(active=True, causes=(FALLBACK_CAUSE_SOC_INTEGRITY,))
            store.save(previous_state.model_copy(update={"fallback": fallback}))
        elif minute == 61 and interruption in ("store", "durable_fallback"):
            store.save(previous_state)
        context.authority = None if fault == "no_store" else store
        if fault == "no_state":
            context.authority = Mock(state=None)
        if fault == "missing_marker":
            store.marker_path.unlink()
        elif minute == 61 and interruption == "missing_marker":
            store.marker_path.write_bytes(marker)
        monitor.check_observation(
            None, observed_at=now, max_age=5 * MINUTE,
            power_w=None if fault == "power" else 0.0, battery_capacity_kwh=10,
        )
        measurement = SocMeasurement(SocStatus.OK, now, value=100)
        result = await scheduler._balancing_tick(
            settings, evaluator, record, now, measurement, monitor, current_plan,
            False, link, EvHoldState(active=fault == "ev"),
        )
        assert result is record
        if fault in ("power_stale", "power_future", "power_missing_report", "power_http_error"):
            assert observe.call_args.args[0] == now
            assert observe.call_args.kwargs["battery_power_readable"] is False
        if fault == "durable_fallback":
            assert not monitor.fallback_active
            assert observe.call_args.args[0] == now
            assert observe.call_args.kwargs["interrupted"] is True
    assert record_full.call_args_list == []

    close = stored.run.inputs.geometry.window_end
    closing_plan = None if interruption == "no_plan_at_close" else stored
    result = await scheduler._balancing_tick(
        settings, evaluator, record, close, None, monitor, closing_plan, False, link, EvHoldState(),
    )
    if full:
        record_full.assert_called_once_with(settings, record, close, "soc_hold")
        assert result.last_full_at == close
    else:
        assert record_full.call_args_list == []
        assert result is record
    if suppressed:
        assert observe.call_count == samples + 1
        assert all(call.kwargs["in_balancing_window"] is False for call in observe.call_args_list)
        assert reads == []
        assert power_get.call_count == 0
    else:
        assert reads == [WINDOW + minute * MINUTE for minute in range(samples)]
        assert power_get.call_count == samples - (interruption == "power")
    assert list(respx_mock.calls) == list(power_get.calls)


@pytest.mark.parametrize("hold", [False, True])
async def test_native_balancing_tick_cannot_record_full(site, monkeypatch, hold):
    settings, stored, _, _ = site
    authority = Authority(
        mode="optimise", epoch=1, store_identity="store", transition=None, manual_session=None,
        fallback=Fallback(active=False, causes=()), store_state="ok",
    )
    holds = (
        (Hold(cause="ev", device_id="inverter", confirmed=True, trusted_end=None),) if hold else ()
    )
    link = IntegrationLink(None, None, False, v4=SnapshotV4(
        owner="integration", authority=authority, holds=holds,
    ))
    monitor = Mock(fallback_active=False, power_readable=True)
    evaluator = FullChargeEvaluator()
    observe = Mock(wraps=evaluator.observe)
    monkeypatch.setattr(evaluator, "observe", observe)
    record = BalancingRecord(first_seen_at=DUE)
    device = Mock()
    save = Mock()
    monkeypatch.setattr(scheduler, "inverter_device", device)
    monkeypatch.setattr(scheduler, "record_full", save)
    for minute in range(122):
        now = WINDOW + minute * MINUTE if minute < 121 else stored.run.inputs.geometry.window_end
        measurement = SocMeasurement(SocStatus.OK, now, value=100)
        result = await scheduler._balancing_tick(
            settings, evaluator, record, now, measurement, monitor, stored,
            True, link, EvHoldState(),
        )
        assert result is record
    assert observe.call_count == 122
    for call in observe.call_args_list[:-1]:
        assert call.kwargs == dict(in_balancing_window=True, battery_power_readable=False,
                                   charge_current_verified=False, interrupted=hold)
    assert device.call_args_list == save.call_args_list == []
