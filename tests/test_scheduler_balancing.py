"""The daemon supplies live, hold-aware evidence to the balancing evaluator."""

from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from ha_spark.api.commands import CommandQueue, CommandResult, FetchRequest
from ha_spark.api.contract import IntegrationLink, SiteSnapshot
from ha_spark.api.native_apply import NativeApply
from ha_spark.api.snapshot_v4 import Authority, Fallback, Hold, SnapshotV4, parse_snapshot_v4
from ha_spark.authority import FALLBACK_CAUSE_SOC_INTEGRITY, FallbackState, HoldDevice, HoldRecord
from ha_spark.config import Settings
from ha_spark.devices.execution import ExecutionContext
from ha_spark.energy import plan_run, scheduler
from ha_spark.energy.balancing import BalancingRecord, FullChargeEvaluator, load_record
from ha_spark.energy.models import LoadForecast
from ha_spark.energy.plan_run import PlanRun, StoredPlanRun
from ha_spark.energy.scheduler import EvHoldState
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus
from ha_spark.energy.soc_monitor import SocMonitor
from ha_spark.energy.tariff import fixed_schedule
from ha_spark.energy.topology import InverterAllocation
from ha_spark.energy.topology_record import LoadedTopology
from tests.authority_helpers import seed_authority
from tests.native_helpers import native_link
from tests.solar_source_helpers import entities_source
from tests.test_balancing import pack_snapshot_facts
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


@pytest.mark.parametrize("native", [False, True], ids=["addon-owned", "integration-owned"])
async def test_run_once_shows_balancing_without_device_writes_in_observe(
    site, monkeypatch, respx_mock, native,
):
    settings, stored, context, store = site
    run = stored.run
    store.save(store.state.model_copy(update={"committed_mode": "observe"}))
    assert store.state.committed_mode == "observe"
    soc = SocMeasurement(SocStatus.OK, WINDOW, value=100)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return WINDOW.astimezone(tz) if tz is not None else WINDOW

    async def gather(*args, soc, **kwargs):
        return replace(run.inputs, soc=soc, balancing_reference_at=None), run.cfg, run.forecast

    monkeypatch.setattr(scheduler, "datetime", Clock)
    monkeypatch.setattr(plan_run, "gather_inputs", gather)
    for name in ("_record_forecast", "_record_solar_forecasts", "_record_evening_forecast"):
        monkeypatch.setattr(scheduler, name, AsyncMock())
    respx_mock.route(method="GET").mock(return_value=httpx.Response(404))
    writes = respx_mock.route(method="POST").mock(return_value=httpx.Response(200, json=[]))
    native_args = {}
    if native:
        assert store.handover("pending_integration") == "retired"
        link = native_link(settings)
        bank, = link.v4.banks
        snapshot_soc = bank.soc.model_copy(update={"value": 100.0, "read_at": WINDOW})
        bank = bank.model_copy(update={"soc": snapshot_soc})
        authority = Authority(
            mode="observe", epoch=link.authority_epoch, store_identity="store", transition=None,
            manual_session=None, fallback=Fallback(active=False, causes=()), store_state="ok",
        )
        link = replace(link, received_at=WINDOW,
                       snapshot=link.snapshot.model_copy(update={"sent_at": WINDOW}),
                       v4=replace(link.v4, authority=authority, banks=(bank,)))
        context.limits_record = link.topology
        queue = CommandQueue("session")

        async def wait(sequence):
            # Stand in for the integration's Observe refusal on the command channel.
            queue.fetch(FetchRequest(session_id="session", integration_session_id="receiver",
                                     last_result_sequence=0))
            queue.accept(CommandResult(session_id="session", sequence=sequence,
                                       outcome="refused", reason="mode"))
            return queue.results[sequence]

        monkeypatch.setattr(queue, "wait", wait)
        native_args = dict(native_apply=NativeApply(queue), native_link=link,
                           native_epoch=link.authority_epoch)
    result = await scheduler.run_once(
        settings, execution=context, source=entities_source(settings), soc=soc,
        balancing_reference_at=DUE, balancing_reference_is_full=True, **native_args,
    )
    plan = result.plan_run.run.plan
    assert plan.balancing_due and plan.charge_intent.balancing_current
    charge, = [line for line in plan.view.lines if line.kind == "charge"]
    assert charge.kwh == 0
    assert charge.text.startswith("Balancing charge: last full charge 8 days ago.")
    assert "the plan requests charging current until the window ends" in charge.text
    assert result.apply_lines
    if native:
        assert queue.sequence == 1
        assert all(line.startswith("[REFUSED] native action: mode") for line in result.apply_lines)
    else:
        assert any(line.startswith("[SIMULATE]") for line in result.apply_lines)
    assert list(writes.calls) == []


@pytest.mark.parametrize("interruption, samples, full", [
    (None, 121, True),
    ("suppressed_after_full", 121, True),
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
    if interruption == "suppressed_after_full":
        closing_plan = with_charge(stored, amps=0, balancing=True, balancing_current=False)
        result = await scheduler._balancing_tick(
            settings, evaluator, record, close - MINUTE, None, monitor, closing_plan,
            False, link, EvHoldState(),
        )
        assert result is record
        assert record_full.call_args_list == []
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
                                   charge_current_verified=False, interrupted=hold,
                                   window_end=stored.run.inputs.geometry.window_end)
    assert device.call_args_list == save.call_args_list == []


@pytest.fixture
def pack_link():
    raw, topology = pack_snapshot_facts()
    block = raw["pack_telemetry"]["bank"]
    pack = dict(block["packs"]["pack_a"], current_a=1.0, max_cell_v=3.50)
    raw["authority"].update(transition=None, manual_session=None)
    raw["authority"]["fallback"] = {"active": False, "causes": []}

    def cell_entry(kind, now):
        if kind == "stop":
            return {"state": "stopped", "reason": "cell_high",
                    "since": (now - MINUTE).isoformat(), "end": None,
                    "pack_id": "pack_a", "cell_v": 3.651}
        reason = None if kind == "watching" else (
            "no_cell_voltages" if kind == "no_cells" else kind)
        return {"state": "unavailable" if reason else "watching", "reason": reason,
                "since": None, "end": None, "pack_id": None, "cell_v": None}

    def link_at(now, *, mode="observe", fault=None, pack_id="pack_a", read_at=None,
                version=None, cells="watching", pack_updates=None):
        raw["sent_at"] = (
            now - 6 * MINUTE if fault == "stale-sent" else
            now + MINUTE if fault == "future-sent" else now
        ).isoformat()
        raw["api_version"] = 8 if fault == "v8" else (version or 9)
        raw["authority"]["mode"] = mode
        if read_at is None:
            read_at = now - MINUTE if fault == "stale-pack" else now
        block["packs"] = {pack_id: dict(pack, read_at=read_at.isoformat(),
                                        **(pack_updates or {}))}
        if raw["api_version"] >= 10:
            if cells is None:
                raw.pop("cell_safety", None)
            elif cells == "missing":
                raw["cell_safety"] = {}
            elif cells == "malformed":
                raw["cell_safety"] = {"bank": {"state": "watching", "reason": "cell_high",
                                               "since": None, "end": None,
                                               "pack_id": None, "cell_v": None}}
            else:
                raw["cell_safety"] = {"bank": cell_entry(cells, now)}
        v4 = parse_snapshot_v4(raw, topology)
        if fault == "v8":
            assert v4.pack_telemetry is None
            assert v4.pack_telemetry_reason == "pack_telemetry_out_of_scope"
        if fault == "v8-envelope":
            assert v4.pack_telemetry is not None
            assert v4.pack_telemetry_reason is None
        if cells == "malformed" and raw["api_version"] >= 10:
            assert v4.cell_safety is None
            assert v4.cell_safety_reason == "invalid_cell_safety"
        elif raw["api_version"] >= 10 and cells is not None:
            assert v4.cell_safety is not None and v4.cell_safety_reason is None
        if fault == "reason":
            v4 = replace(v4, pack_telemetry_reason="invalid_pack_telemetry")
        if fault == "owner":
            v4 = replace(v4, owner="addon")
        received = (
            now - 2 * MINUTE if fault == "stale-link" else
            now + MINUTE if fault == "future-link" else now
        )
        snapshot_raw = dict(raw, api_version=8) if fault == "v8-envelope" else raw
        return IntegrationLink(
            SiteSnapshot.model_validate(snapshot_raw), received, fault == "skew", v4=v4,
            topology=LoadedTopology(
                kind="native", topology=None if fault == "topology" else topology,
            ),
        )

    return link_at


def with_charge(stored, *, amps, balancing, balancing_current=None):
    run = stored.run
    intent = replace(
        run.plan.charge_intent, balancing=balancing,
        balancing_current=balancing if balancing_current is None else balancing_current,
    )
    plan = replace(run.plan, charge_intent=intent, inverter_allocations=(
        InverterAllocation(inverter_id="a", charge_a=None),
        InverterAllocation(inverter_id="b", charge_a=amps),
    ))
    return replace(stored, run=replace(run, plan=plan))


@pytest.mark.parametrize("mode", ["observe", "protect", "optimise"])
async def test_pack_full_outside_window_is_recorded_even_with_setting_off(
    site, monkeypatch, pack_link, mode,
):
    settings, stored, _, _ = site
    settings = settings.model_copy(update={"balancing_charge_enabled": False})
    stored = with_charge(stored, amps=0, balancing=False)
    evaluator, monitor = FullChargeEvaluator(), SocMonitor()
    record = BalancingRecord(first_seen_at=DUE)
    save = Mock(wraps=scheduler.record_full)
    rest = Mock()
    device = Mock()
    monkeypatch.setattr(scheduler, "record_full", save)
    monkeypatch.setattr(scheduler, "HomeAssistantRest", rest)
    monkeypatch.setattr(scheduler, "inverter_device", device)

    start = WINDOW - 30 * MINUTE
    for minute in range(11):
        now = start + minute * MINUTE
        # Pack evidence must not depend on the inverter's SoC measurement.
        result = await scheduler._balancing_tick(
            settings, evaluator, record, now, None, monitor, stored,
            True, pack_link(now, mode=mode), EvHoldState(),
        )
        if minute < 10:
            assert result is record
            assert save.call_args_list == []
    save.assert_called_once_with(settings, record, now, "pack_telemetry")
    assert result.last_full_at == now
    assert result.evidence == "pack_telemetry"
    assert load_record(settings, now) == result
    assert rest.call_args_list == device.call_args_list == []


@pytest.mark.parametrize("frozen", [True, False], ids=["frozen", "advancing"])
async def test_pack_full_requires_advancing_readings(site, monkeypatch, pack_link, frozen):
    settings, stored, _, _ = site
    settings = settings.model_copy(update={"soc_max_report_age_minutes": 10})
    stored = with_charge(stored, amps=30, balancing=False)
    evaluator, monitor = FullChargeEvaluator(), SocMonitor()
    record = BalancingRecord(first_seen_at=DUE)
    save = Mock(wraps=scheduler.record_full)
    monkeypatch.setattr(scheduler, "record_full", save)

    full_at = WINDOW + 10 * MINUTE
    initial_record = record
    for minute in range(12):
        now = WINDOW + minute * MINUTE
        result = await scheduler._balancing_tick(
            settings, evaluator, record, now, None, monitor, stored, True,
            pack_link(now, read_at=WINDOW if frozen else now), EvHoldState(),
        )
        if frozen or minute < 10:
            assert save.call_args_list == []
            assert result is record
        elif minute == 10:
            assert result.last_full_at == full_at
            assert result.evidence == "pack_telemetry"
            record = result
        else:
            assert result is record
    if not frozen:
        save.assert_called_once_with(settings, initial_record, full_at, "pack_telemetry")


@pytest.mark.parametrize("fault", [
    "v8", "v8-envelope", "stale-link", "future-link", "stale-sent", "future-sent", "stale-pack",
    "skew", "reason",
    "owner", "topology", "addon", "zero", "no-plan", "no-window-start", "no-geometry",
])
async def test_pack_full_fails_closed(site, monkeypatch, pack_link, fault):
    settings, stored, _, _ = site
    settings = settings.model_copy(update={"soc_max_report_age_minutes": 0.5})
    amps = 0 if fault in ("zero", "no-window-start") else 30
    stored = with_charge(stored, amps=amps, balancing=False)
    run = stored.run
    if fault == "no-window-start":
        intent = replace(run.plan.charge_intent, window_start_at=None)
        stored = replace(stored, run=replace(run, plan=replace(run.plan, charge_intent=intent)))
    elif fault == "no-geometry":
        inputs = replace(run.inputs, geometry=None, horizon_start=None)
        stored = replace(stored, run=replace(run, inputs=inputs))
    evaluator, monitor = FullChargeEvaluator(), SocMonitor()
    record = BalancingRecord(first_seen_at=DUE)
    save = Mock()
    monkeypatch.setattr(scheduler, "record_full", save)

    for minute in range(11):
        now = WINDOW + minute * MINUTE
        assert await scheduler._balancing_tick(
            settings, evaluator, record, now, None, monitor,
            None if fault == "no-plan" else stored, fault != "addon", pack_link(now, fault=fault),
            EvHoldState(),
        ) is record
    assert save.call_args_list == []


async def test_pack_membership_change_restarts_hold(site, monkeypatch, pack_link):
    settings, stored, _, _ = site
    stored = with_charge(stored, amps=30, balancing=False)
    evaluator, monitor = FullChargeEvaluator(), SocMonitor()
    record = BalancingRecord(first_seen_at=DUE)
    save = Mock(wraps=scheduler.record_full)
    monkeypatch.setattr(scheduler, "record_full", save)

    for minute in range(21):
        now = WINDOW + minute * MINUTE
        pack_id = "pack_a" if minute < 10 else "pack_b"
        result = await scheduler._balancing_tick(
            settings, evaluator, record, now, None, monitor, stored, True,
            pack_link(now, pack_id=pack_id), EvHoldState(),
        )
        if minute < 20:
            assert result is record
            assert save.call_args_list == []
    save.assert_called_once_with(settings, record, WINDOW + 20 * MINUTE, "pack_telemetry")
    assert result.last_full_at == WINDOW + 20 * MINUTE


async def test_pack_full_in_balancing_window_is_saved_only_at_close(site, monkeypatch, pack_link):
    settings, stored, _, _ = site
    stored = with_charge(stored, amps=30, balancing=True)
    evaluator, monitor = FullChargeEvaluator(), SocMonitor()
    record = BalancingRecord(first_seen_at=DUE)
    save = Mock(wraps=scheduler.record_full)
    monkeypatch.setattr(scheduler, "record_full", save)

    for minute in range(11):
        now = WINDOW + minute * MINUTE
        assert await scheduler._balancing_tick(
            settings, evaluator, record, now, None, monitor, stored, True, pack_link(now),
            EvHoldState(),
        ) is record
    assert save.call_args_list == []

    close = stored.run.inputs.geometry.window_end
    suppressed = with_charge(stored, amps=0, balancing=True, balancing_current=False)
    for now in (WINDOW + 11 * MINUTE, close - MINUTE):
        assert await scheduler._balancing_tick(
            settings, evaluator, record, now, None, monitor, suppressed, True, pack_link(now),
            EvHoldState(),
        ) is record
        assert save.call_args_list == []
    result = await scheduler._balancing_tick(
        settings, evaluator, record, close, None, monitor, suppressed, True, pack_link(close),
        EvHoldState(),
    )
    save.assert_called_once_with(settings, record, WINDOW + 10 * MINUTE, "pack_telemetry")
    assert result.last_full_at == WINDOW + 10 * MINUTE
    assert result.evidence == "pack_telemetry"


async def test_pack_exception_records_nothing_and_breaks_streak(
    site, monkeypatch, pack_link, caplog,
):
    settings, stored, _, _ = site
    start = WINDOW - 30 * MINUTE
    fault_at = start + 10 * MINUTE
    evaluator, monitor = FullChargeEvaluator(), SocMonitor()
    record = BalancingRecord(first_seen_at=DUE)
    save = Mock()
    sample_full = scheduler.pack_sample_full
    monkeypatch.setattr(scheduler, "record_full", save)
    error = RuntimeError("private pack data")

    def sample(telemetry, topology, now, max_age_s, **kwargs):
        if now == fault_at:
            raise error
        return sample_full(telemetry, topology, now, max_age_s, **kwargs)

    monkeypatch.setattr(scheduler, "pack_sample_full", sample)
    ticks = [start + minute * MINUTE for minute in range(11)]
    ticks.append(fault_at + timedelta(seconds=15))  # Still within 90 s of the last good tick.
    for now in ticks:
        assert await scheduler._balancing_tick(
            settings, evaluator, record, now, None, monitor, stored, True, pack_link(now),
            EvHoldState(),
        ) is record
    assert save.call_args_list == []
    assert "Balancing charge observation failed" in caplog.text
    assert "private pack data" not in caplog.text


# --- the v10 cell safety proof (#996 D8) -----------------------------------------


@pytest.mark.parametrize("cells", ["watching", "no_cells"], ids=["watching", "no-cells-mapped"])
async def test_v10_pack_full_needs_the_cell_safety_proof(
    site, monkeypatch, pack_link, cells,
):
    """End to end, from a posted snapshot to the saved balancing record."""
    settings, stored, _, _ = site
    stored = with_charge(stored, amps=30, balancing=False)
    evaluator, monitor = FullChargeEvaluator(), SocMonitor()
    record = BalancingRecord(first_seen_at=DUE)
    save = Mock(wraps=scheduler.record_full)
    monkeypatch.setattr(scheduler, "record_full", save)

    for minute in range(11):
        now = WINDOW + minute * MINUTE
        result = await scheduler._balancing_tick(
            settings, evaluator, record, now, None, monitor, stored, True,
            pack_link(now, version=10, cells=cells), EvHoldState(),
        )
        if minute < 10:
            assert result is record
            assert save.call_args_list == []
    full_at = WINDOW + 10 * MINUTE
    save.assert_called_once_with(settings, record, full_at, "pack_telemetry")
    assert result.last_full_at == full_at
    assert result.evidence == "pack_telemetry"
    assert load_record(settings, full_at) == result


@pytest.mark.parametrize(("cells", "why"), [
    ("stop", "a stop, with a positive pack current from another source"),
    ("gate_closed", "the gate closed"),
    ("missing", "the sample's bank missing from the block"),
    ("malformed", "a malformed block, dropped at parse"),
    (None, "no block at all"),
], ids=["stop", "gate-closed", "bank-missing", "malformed", "no-block"])
async def test_v10_the_proof_fails_closed(site, monkeypatch, pack_link, cells, why):
    settings, stored, _, _ = site
    stored = with_charge(stored, amps=30, balancing=False)
    evaluator, monitor = FullChargeEvaluator(), SocMonitor()
    record = BalancingRecord(first_seen_at=DUE)
    save = Mock()
    monkeypatch.setattr(scheduler, "record_full", save)

    for minute in range(11):
        now = WINDOW + minute * MINUTE
        assert await scheduler._balancing_tick(
            settings, evaluator, record, now, None, monitor, stored, True,
            pack_link(now, version=10, cells=cells), EvHoldState(),
        ) is record
    assert save.call_args_list == []


async def test_v10_a_stale_block_fails_closed(site, monkeypatch, pack_link):
    """The 300 s send-time window is the proof's, kept from the v9 conditions."""
    settings, stored, _, _ = site
    stored = with_charge(stored, amps=30, balancing=False)
    evaluator, monitor = FullChargeEvaluator(), SocMonitor()
    record = BalancingRecord(first_seen_at=DUE)
    save = Mock()
    monkeypatch.setattr(scheduler, "record_full", save)

    for minute in range(11):
        now = WINDOW + minute * MINUTE
        assert await scheduler._balancing_tick(
            settings, evaluator, record, now, None, monitor, stored, True,
            pack_link(now, version=10, fault="stale-sent"), EvHoldState(),
        ) is record
    assert save.call_args_list == []


async def test_v10_a_stop_during_a_streak_resets_it(site, monkeypatch, pack_link):
    settings, stored, _, _ = site
    stored = with_charge(stored, amps=30, balancing=False)
    evaluator, monitor = FullChargeEvaluator(), SocMonitor()
    record = BalancingRecord(first_seen_at=DUE)
    save = Mock(wraps=scheduler.record_full)
    monkeypatch.setattr(scheduler, "record_full", save)

    for minute in range(25):
        now = WINDOW + minute * MINUTE
        cells = "stop" if minute in (5, 6) else "watching"
        record = await scheduler._balancing_tick(
            settings, evaluator, record, now, None, monitor, stored, True,
            pack_link(now, version=10, cells=cells), EvHoldState(),
        )
    # Without the stops at minutes 5 and 6 the streak completes at minute 10; the
    # reset makes it start again at minute 7, so the full lands seven minutes later.
    save.assert_called_once_with(settings, BalancingRecord(first_seen_at=DUE),
                                  WINDOW + 17 * MINUTE, "pack_telemetry")
    assert record.last_full_at == WINDOW + 17 * MINUTE


async def test_v10_a_proof_complete_before_a_stop_stays(site, monkeypatch, pack_link):
    settings, stored, _, _ = site
    stored = with_charge(stored, amps=30, balancing=False)
    evaluator, monitor = FullChargeEvaluator(), SocMonitor()
    record = BalancingRecord(first_seen_at=DUE)
    save = Mock(wraps=scheduler.record_full)
    monkeypatch.setattr(scheduler, "record_full", save)

    for minute in range(16):
        now = WINDOW + minute * MINUTE
        cells = "stop" if minute > 10 else "watching"
        record = await scheduler._balancing_tick(
            settings, evaluator, record, now, None, monitor, stored, True,
            pack_link(now, version=10, cells=cells), EvHoldState(),
        )
    full_at = WINDOW + 10 * MINUTE
    save.assert_called_once_with(settings, BalancingRecord(first_seen_at=DUE),
                                  full_at, "pack_telemetry")
    # The proof was already complete: the stop after it changes nothing, and the
    # record already saved stays.
    assert record.last_full_at == full_at
    assert load_record(settings, now) == record


async def test_v10_a_pack_with_no_lowest_cell_can_still_be_full(site, monkeypatch, pack_link):
    """The 3.40 V lowest-cell rule is gone from v10; a watching block is the proof."""
    settings, stored, _, _ = site
    stored = with_charge(stored, amps=30, balancing=False)
    evaluator, monitor = FullChargeEvaluator(), SocMonitor()
    record = BalancingRecord(first_seen_at=DUE)
    save = Mock(wraps=scheduler.record_full)
    monkeypatch.setattr(scheduler, "record_full", save)

    for minute in range(11):
        now = WINDOW + minute * MINUTE
        result = await scheduler._balancing_tick(
            settings, evaluator, record, now, None, monitor, stored, True,
            pack_link(now, version=10, pack_updates={"min_cell_v": None}), EvHoldState(),
        )
        if minute < 10:
            assert result is record
    save.assert_called_once_with(settings, record, WINDOW + 10 * MINUTE, "pack_telemetry")


@pytest.mark.parametrize(("version", "full_minute"), [
    (9, 10),   # An older add-on: the block is out of scope, and v9 behaves exactly as today.
    (10, None),  # From v10 a stop never reads as full, whatever the pack current says.
])
async def test_v9_behaves_as_today_and_v10_never_falls_back(
    site, monkeypatch, pack_link, version, full_minute,
):
    settings, stored, _, _ = site
    stored = with_charge(stored, amps=30, balancing=False)
    evaluator, monitor = FullChargeEvaluator(), SocMonitor()
    record = BalancingRecord(first_seen_at=DUE)
    save = Mock(wraps=scheduler.record_full)
    monkeypatch.setattr(scheduler, "record_full", save)

    for minute in range(11):
        now = WINDOW + minute * MINUTE
        record = await scheduler._balancing_tick(
            settings, evaluator, record, now, None, monitor, stored, True,
            pack_link(now, version=version, cells="stop"), EvHoldState(),
        )
    if full_minute is None:
        assert save.call_args_list == []
        assert record.last_full_at is None
    else:
        save.assert_called_once_with(settings, BalancingRecord(first_seen_at=DUE),
                                      WINDOW + full_minute * MINUTE, "pack_telemetry")
        assert record.last_full_at == WINDOW + full_minute * MINUTE
