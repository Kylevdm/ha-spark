"""Native command application never delegates to a legacy hardware writer."""

import asyncio

import pytest

from ha_spark.api.commands import CommandQueue, CommandResult
from ha_spark.api.native_apply import NativeApply, result_lines
from ha_spark.devices.outcomes import ActionOutcome
from ha_spark.energy.plan_view import build_plan_why


@pytest.mark.parametrize(("outcome", "expected"), [
    ("applied", ActionOutcome.VERIFIED),
    ("unchanged", ActionOutcome.UNCHANGED_VERIFIED),
    ("deferred", ActionOutcome.BLOCKED),
    ("refused", ActionOutcome.REFUSED),
    ("unverified", ActionOutcome.UNVERIFIED),
    ("failed", ActionOutcome.FAILED),
])
def test_sequence_result_maps_to_every_action(outcome, expected):
    result = CommandResult(session_id="session", sequence=1, outcome=outcome,
                           reason="not_available" if outcome == "refused" else None)
    lines = result_lines(result, 3)
    assert len(lines) == 3
    assert all(line.outcome == expected for line in lines)
    if outcome == "refused":
        assert all("not_available" in line for line in lines)


async def test_timeout_does_not_stack_apply(monkeypatch):
    queue = CommandQueue("session")
    async def no_result(sequence):
        return None
    monkeypatch.setattr(queue, "wait", no_result)
    apply = NativeApply(queue)
    lines = await apply.send([
        {"kind": "export", "inverter_id": "inverter", "request": "none"},
    ], epoch=2)
    assert all(line.outcome == ActionOutcome.BLOCKED for line in lines)
    assert lines == ["[PENDING] native action: result pending"]
    assert len(queue.pending) == 1
    lines = await apply.send([], epoch=3)
    assert all("apply pending" in line for line in lines)
    assert len(queue.pending) == 1
    from ha_spark.api.commands import FetchRequest

    queue.fetch(FetchRequest(session_id="session", integration_session_id="receiver",
                             last_result_sequence=0))
    queue.accept(CommandResult(session_id="session", sequence=1, outcome="refused",
                               reason="stale_authority", epoch=3))
    assert not apply.consume_stale_refusal(2)  # no new epoch known yet: no replan
    assert not apply.consume_stale_refusal(None)
    assert apply.consume_stale_refusal(3)
    assert not apply.consume_stale_refusal(3)
    await apply.send([{"kind": "export", "inverter_id": "inverter", "request": "none"}],
                     epoch=3)
    assert queue.pending[2].epoch == 3
    assert len(queue.pending) == 1


def test_per_intent_results_map_independently():
    import json
    from pathlib import Path

    result = CommandResult.model_validate(json.loads((
        Path(__file__).parent / "fixtures/contract/command_result_apply.json"
    ).read_text()))
    lines = result_lines(result, 3)
    assert [line.outcome for line in lines] == [
        ActionOutcome.VERIFIED, ActionOutcome.UNCHANGED_VERIFIED, ActionOutcome.REFUSED,
    ]
    assert "not_available" in lines[-1]


async def test_per_intent_stale_refusal_replans_once(monkeypatch):
    from ha_spark.api.commands import IntentResult

    queue = CommandQueue("session")
    apply = NativeApply(queue)
    result = CommandResult(session_id="session", sequence=1, outcome="refused",
                           reason="not_available", intents=[
                               IntentResult(outcome="refused", reason="not_available"),
                               IntentResult(outcome="refused", reason="stale_epoch"),
                           ])

    async def wait(sequence):
        queue.results[sequence] = result
        return result

    monkeypatch.setattr(queue, "wait", wait)
    await apply.send([{"kind": "charge_current_limit"}], epoch=1)
    assert apply.stale_authority
    assert not apply.consume_stale_refusal(1)
    assert apply.consume_stale_refusal(2)
    assert not apply.consume_stale_refusal(2)


def test_per_intent_length_mismatch_is_failure():
    from ha_spark.api.commands import IntentResult

    result = CommandResult(session_id="s", sequence=1, outcome="applied",
                           intents=[IntentResult(outcome="applied", written_a=10.0)])
    for count in (2, 0):
        assert all(line.outcome == ActionOutcome.FAILED for line in result_lines(result, count))
    assert len(result_lines(result, 2)) == 2


@pytest.mark.parametrize("result", [
    None, CommandResult(session_id="session", sequence=1, outcome="pending"),
])
def test_no_result_is_pending(result):
    [line] = result_lines(result, 1)
    assert line == "[PENDING] native action: result pending"
    assert line.outcome == ActionOutcome.BLOCKED


async def test_result_within_wait_is_not_logged_as_late(monkeypatch, caplog):
    from ha_spark.api.commands import FetchRequest

    queue = CommandQueue("session")
    apply = NativeApply(queue)

    async def wait(sequence):
        queue.fetch(FetchRequest(session_id="session", integration_session_id="receiver",
                                 last_result_sequence=0))
        result = CommandResult(session_id="session", sequence=sequence, outcome="applied")
        queue.accept(result)
        return result

    monkeypatch.setattr(queue, "wait", wait)
    caplog.set_level("INFO", logger="ha_spark.api.native_apply")
    [line] = await apply.send([{"kind": "charge_current_limit"}], epoch=2)
    assert line == "[VERIFIED] native action: applied"
    assert line.outcome == ActionOutcome.VERIFIED
    await apply.send([{"kind": "charge_current_limit"}], epoch=2)
    assert "(late)" not in caplog.text


async def test_late_result_is_logged_once_on_next_send(monkeypatch, caplog):
    from ha_spark.api.commands import FetchRequest, IntentResult

    queue = CommandQueue("session")
    apply = NativeApply(queue)
    fetch = FetchRequest(session_id="session", integration_session_id="receiver",
                         last_result_sequence=0)
    intents = [{"kind": kind} for kind in ("charge_window", "export", "charge_current_limit")]

    async def wait(sequence):
        queue.fetch(fetch)
        if sequence == 1:
            return None
        result = CommandResult(session_id="session", sequence=sequence, outcome="applied")
        queue.accept(result)
        return result

    monkeypatch.setattr(queue, "wait", wait)
    caplog.set_level("INFO", logger="ha_spark.api.native_apply")
    await apply.send(intents, epoch=2)
    await apply.send(intents, epoch=2)  # still unresolved, not lost
    assert not caplog.messages
    queue.accept(CommandResult(
        session_id="session", sequence=1, outcome="refused", intents=[
            IntentResult(outcome="applied", written_a=10.0),
            IntentResult(outcome="refused", reason="not_supervised"),
            IntentResult(outcome="unverified"),
        ],
    ))
    [line] = await apply.send(intents[:1], epoch=2)
    assert line.outcome == ActionOutcome.VERIFIED  # only the new apply affects its verdict
    assert caplog.messages == [
        "[VERIFIED] native action result (late): applied",
        "[REFUSED] native action result (late): not_supervised",
        "[UNVERIFIED] native action result (late): unverified",
    ]
    caplog.clear()
    await apply.send(intents[:1], epoch=2)
    assert not caplog.messages


async def test_evicted_result_is_logged_lost_once(monkeypatch, caplog):
    from ha_spark.api.commands import FetchRequest

    queue = CommandQueue("session")
    apply = NativeApply(queue)
    fetch = FetchRequest(session_id="session", integration_session_id="receiver",
                         last_result_sequence=0)
    intents = [{"kind": "charge_current_limit"}]

    async def wait(sequence):
        queue.fetch(fetch)
        return CommandResult(session_id="session", sequence=sequence, outcome="pending")

    monkeypatch.setattr(queue, "wait", wait)
    caplog.set_level("INFO", logger="ha_spark.api.native_apply")
    await apply.send(intents, epoch=2)
    queue.accept(CommandResult(session_id="session", sequence=1, outcome="applied"))
    for _ in range(64):
        command = queue.enqueue(epoch=2, kind="sync_clock", payload={"requester_kind": "cli"})
        queue.fetch(fetch)
        queue.accept(CommandResult(session_id="session", sequence=command.sequence,
                                   outcome="applied"))
    await apply.send(intents, epoch=2)
    assert caplog.messages == ["native action result lost"]
    caplog.clear()
    await apply.send(intents, epoch=2)
    assert not caplog.messages


@pytest.mark.parametrize("outcome,reason,accepted", [
    ("applied", None, True), ("unchanged", None, True),
    ("refused", "not_available", False), ("refused", "stale_authority", False),
    ("deferred", None, False), ("failed", None, False), ("unverified", None, False),
])
async def test_run_once_uses_command_not_driver(tmp_path, monkeypatch, outcome, reason, accepted):
    from datetime import datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ha_spark.api.commands import FetchRequest
    from ha_spark.authority import AuthorityStore
    from ha_spark.config import Settings
    from ha_spark.devices.execution import ExecutionContext
    from ha_spark.devices.inverters.solis import SolisDevice
    from ha_spark.energy import scheduler
    from ha_spark.energy.models import LoadForecast
    from ha_spark.energy.solar_source import SolarSource
    from tests.native_helpers import NOW, native_link
    from tests.test_scheduler import _plan_at

    settings = Settings(ha_url="http://ha.test", ha_token="test", db_path=str(tmp_path / "db"))
    store = AuthorityStore(settings)
    store.initialise()
    assert store.handover("pending_integration") == "retired"
    link = native_link(settings)
    context = ExecutionContext()
    context.limits_record = link.topology
    queue = CommandQueue("session")
    apply = NativeApply(queue)
    plan = _plan_at(42.0)
    seen = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    async def current_plan(*args, **kwargs):
        seen.append(kwargs["soc"])
        return SimpleNamespace(
            plan=plan, why=build_plan_why(plan), inputs=SimpleNamespace(ev_hold_charging=None),
            load_source="test", forecast=LoadForecast(total_kwh=24, slots=None, source="test"),
            tz=None,
        )

    async def wait(sequence):
        queue.fetch(FetchRequest(session_id="session", integration_session_id="receiver",
                                 last_result_sequence=0))
        queue.accept(CommandResult(session_id="session", sequence=sequence,
                                   outcome=outcome, reason=reason, epoch=8))
        return queue.results[sequence]

    monkeypatch.setattr(queue, "wait", wait)
    monkeypatch.setattr(scheduler, "datetime", Clock)
    monkeypatch.setattr(scheduler, "current_plan", current_plan)
    for name in ("apply", "reconcile_holds"):
        monkeypatch.setattr(SolisDevice, name, AsyncMock(side_effect=AssertionError("legacy I/O")))
    for name in ("_record_forecast", "_record_solar_forecasts", "_run_derived_rerive"):
        monkeypatch.setattr(scheduler, name, AsyncMock())
    needed = AsyncMock(side_effect=RuntimeError("notify failed"))
    monkeypatch.setattr(scheduler, "run_v2l_needed", needed)
    result = await scheduler.run_once(
        settings, execution=context, source=SolarSource("entities", None, None, NOW),
        native_apply=apply,
        native_link=link, native_epoch=7,
    )
    needed.assert_awaited_once_with(settings, needed.call_args.args[1], plan, NOW)
    assert not settings.v2l_power_entity
    assert seen[0].soc_now == 42.0
    assert (result.applied_plan is plan) is accepted
    assert len(result.apply_lines) == 4
    assert queue.sequence == 1
    assert apply.stale_authority is (reason == "stale_authority")
    assert not queue.pending
    assert all(line.outcome == result_lines(queue.results[1], 1)[0].outcome
               for line in result.apply_lines)


def test_charge_intent_golden():
    import json
    from datetime import time
    from pathlib import Path

    from ha_spark.api.commands import Command
    from ha_spark.api.native_apply import (
        ChargeCurrentLimit,
        ChargeWindow,
        DatedChargeNone,
        ExportNone,
        build_intents,
    )
    from ha_spark.config import Settings
    from ha_spark.devices.execution import ExecutionContext
    from ha_spark.energy.models import ChargeIntent
    from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus
    from tests.native_helpers import NOW, native_link

    settings = Settings(battery_capacity_kwh=10, battery_voltage_v=50, charge_efficiency=1)
    link = native_link(settings)
    context = ExecutionContext()
    context.limits_record = link.topology
    intent = ChargeIntent(60, SocMeasurement(SocStatus.OK, NOW, value=0),
                          time(23, 30), time(5, 30))
    intents = build_intents(intent, settings, context, link.topology.topology,
                            api_version=5)
    command = Command(session_id="addon-session", epoch=7, sequence=1, kind="apply",
                      payload={"intents": intents})
    golden = json.loads((Path(__file__).parent / "fixtures/contract/command_apply_intents.json")
                        .read_text())
    assert command.model_dump() == golden
    for model, raw in zip((ChargeWindow, ChargeCurrentLimit, ExportNone, DatedChargeNone),
                          intents, strict=True):
        assert model.model_validate(raw).model_dump() == raw


@pytest.mark.parametrize(("full_speed", "soc_pct", "trusted", "expected"), [
    (True, 0, True, {"inverter": 54, "second": 36}),
    (True, 60, True, {"inverter": 0, "second": 0}),
    # 0.1 kWh short: 4 A delivers it within one replan interval, not the 90 A bank
    # limit; the split rounds each inverter down to whole amps.
    (True, 59, True, {"inverter": 2, "second": 1}),
    (False, 0, True, {"inverter": 12, "second": 8}),
    (True, 0, False, {}),
])
def test_build_intents_full_speed(full_speed, soc_pct, trusted, expected):
    from datetime import time

    from ha_spark.api.native_apply import build_intents
    from ha_spark.config import Settings
    from ha_spark.devices.execution import ExecutionContext
    from ha_spark.energy.models import ChargeIntent
    from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus
    from ha_spark.energy.topology import Topology
    from ha_spark.energy.topology_record import LoadedTopology
    from tests.native_helpers import NOW, native_link

    settings = Settings(battery_capacity_kwh=10, battery_voltage_v=50, charge_efficiency=1)
    raw = native_link(settings).topology.topology.model_dump()
    raw["banks"][0]["charge_limit_a"] = 90
    first = {**raw["inverters"][0], "charge_limit_a": 60}
    raw["inverters"] = (
        first, {**first, "id": "second", "gateway_host": "second.test", "charge_limit_a": 40},
    )
    topology = Topology.model_validate(raw)
    context = ExecutionContext()
    context.limits_record = LoadedTopology("native", 1, topology)
    status = SocStatus.OK if trusted else SocStatus.UNAVAILABLE
    intent = ChargeIntent(60, SocMeasurement(status, NOW, value=soc_pct),
                          time(23, 30), time(5, 30), full_speed=full_speed)
    intents = build_intents(intent, settings, context, topology, api_version=5)
    if not trusted:
        assert intents == []
    for kind in ("charge_window", "charge_current_limit"):
        assert {raw["inverter_id"]: raw["current_a"] for raw in intents
                if raw["kind"] == kind} == pytest.approx(expected)


async def test_retired_gate_and_guard_ignore_snapshot_owner(tmp_path, monkeypatch):
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from ha_spark.authority import AuthorityStore
    from ha_spark.config import DeviceConfig, Settings
    from ha_spark.devices.execution import ExecutionContext, Ownership
    from ha_spark.energy.scheduler import guard_tick
    from ha_spark.ha.rest import HomeAssistantRest
    from tests.native_helpers import native_link

    settings = Settings(ha_url="http://ha.test", ha_token="test", db_path=str(tmp_path / "db"))
    store = AuthorityStore(settings)
    store.initialise()
    assert store.handover("pending_integration") == "retired"
    context = ExecutionContext()
    context.authority = store
    link = native_link(settings)
    # Even a later, accepted-looking addon snapshot cannot undo the durable retirement.
    link = replace(link, v4=replace(link.v4, owner="addon"))
    assert link.v4.owner == "addon"
    config = DeviceConfig(id="inverter", driver="solis")
    for ownership in Ownership:
        assert context.gate.mode_for(ownership, config, settings).startswith("refuse:")
        assert context.gate.recheck(ownership, config, settings).startswith("refuse:")
    read = AsyncMock(side_effect=AssertionError("guard must not read"))
    write = AsyncMock(side_effect=AssertionError("guard must not write"))
    monkeypatch.setattr(HomeAssistantRest, "get_state", read)
    monkeypatch.setattr(HomeAssistantRest, "call_service", write)
    assert await guard_tick(settings, 2000) == 2000
    read.assert_not_awaited()
    write.assert_not_awaited()


async def test_daemon_replans_stale_authority_once_on_next_tick(tmp_path, monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ha_spark.api.commands import FetchRequest
    from ha_spark.authority import AuthorityStore
    from ha_spark.config import Settings
    from ha_spark.devices.execution import execution_context
    from ha_spark.energy import scheduler
    from ha_spark.energy.models import LoadForecast
    from ha_spark.energy.topology import V2LCharger
    from tests.authority_helpers import run_daemon
    from tests.native_helpers import NOW, native_link
    from tests.test_scheduler import _patch_loop, _plan_at

    settings = Settings(ha_url="http://ha.test", ha_token="test", db_path=str(tmp_path / "db"),
                        grid_power_entity="sensor.grid", inverter_clock_dst_sync=True,
                        v2l_power_entity="sensor.v2l")
    store = AuthorityStore(settings)
    store.initialise()
    assert store.handover("pending_integration") == "retired"
    stop = _patch_loop(monkeypatch, [NOW] * 6)
    captured = []
    epochs = []
    plan = _plan_at(42.0)

    def app(state):
        state.commands = CommandQueue("session")
        link = native_link(settings)
        topology = link.topology.topology
        charger = V2LCharger(id="charger", bank_id="bank", power_entity="sensor.v2l_power")
        topology = topology.model_copy(update={"v2l_chargers": (charger,)})
        state.integration_link = replace(link, topology=replace(link.topology, topology=topology))
        captured.append(state)
        return object()

    async def wait(queue, sequence):
        command = queue.pending[sequence]
        epochs.append(command.epoch)
        queue.fetch(FetchRequest(session_id=queue.session_id, integration_session_id="receiver",
                                 last_result_sequence=0))
        result = CommandResult(session_id=queue.session_id, sequence=sequence,
                               outcome="refused" if len(epochs) == 1 else "applied",
                               reason="stale_authority" if len(epochs) == 1 else None, epoch=8)
        queue.accept(result)
        captured[0].integration_link = replace(captured[0].integration_link, authority_epoch=8)
        return result

    async def current_plan(*args, **kwargs):
        assert kwargs["soc"].soc_now == 42.0
        return SimpleNamespace(
            plan=plan, why=build_plan_why(plan),
            inputs=SimpleNamespace(ev_hold_charging=None, geometry=None),
            load_source="test", forecast=LoadForecast(total_kwh=24, slots=None, source="test"),
            tz=None,
        )

    monkeypatch.setattr(scheduler, "build_app", app)
    monkeypatch.setattr(CommandQueue, "wait", wait)
    monkeypatch.setattr(scheduler, "current_plan", current_plan)
    for name in ("_record_forecast", "_record_solar_forecasts", "_run_derived_rerive",
                 "sample_signals", "record_slot", "readiness_tick"):
        monkeypatch.setattr(scheduler, name, AsyncMock())
    v2l_tick = AsyncMock()  # read, tally and notify only: runs on native sites too (#763)
    monkeypatch.setattr(scheduler, "run_v2l_tick", v2l_tick)
    forbidden = {}
    for name in ("soc_monitor_tick", "guard_tick", "reconcile_tick"):
        forbidden[name] = AsyncMock(side_effect=AssertionError("legacy I/O"))
        monkeypatch.setattr(scheduler, name, forbidden[name])
    previous = execution_context().authority
    try:
        with pytest.raises(stop):
            await run_daemon(settings, poll_seconds=0)
    finally:
        execution_context().authority = previous
        execution_context().planned_epoch.set(None)
        execution_context().planned_generation.set(None)
    assert epochs == [7, 8]
    v2l_tick.assert_awaited()
    for method in forbidden.values():
        method.assert_not_awaited()


@pytest.mark.parametrize("owner", ["integration", "pending_integration", "pending_addon"])
async def test_snapshot_owner_alone_never_selects_native_path(tmp_path, monkeypatch, owner):
    """Without a durable retirement marker a snapshot's owner changes nothing (0.30.0 path)."""
    from dataclasses import replace

    from ha_spark.config import Settings
    from ha_spark.devices.execution import ExecutionContext
    from ha_spark.energy import scheduler
    from ha_spark.energy.solar_source import SolarSource
    from tests.native_helpers import NOW, native_link

    settings = Settings(ha_url="http://ha.test", ha_token="test", db_path=str(tmp_path / "db"))
    link = native_link(settings)
    link = replace(link, v4=replace(link.v4, owner=owner))
    queue = CommandQueue("session")
    sentinel = object()
    seen = []

    async def current_plan(*args, **kwargs):
        seen.append(kwargs["soc"])
        raise RuntimeError("stop after planning input")

    monkeypatch.setattr(scheduler, "current_plan", current_plan)
    with pytest.raises(RuntimeError, match="stop after planning input"):
        await scheduler.run_once(
            settings, soc=sentinel, execution=ExecutionContext(),
            source=SolarSource("entities", None, None, NOW),
            native_apply=NativeApply(queue), native_link=link, native_epoch=7,
        )
    assert seen == [sentinel]  # the caller's (REST-path) measurement, not snapshot SoC
    assert not queue.pending


@pytest.mark.parametrize(("first_target", "second_kwh", "expected_a"),
                         [(100, 0, 62), (100, 2, 62), (90, 2, 20)])
def test_merged_happy_hour_window_current(first_target, second_kwh, expected_a):
    # A window targeting 100 % (a Happy Hour filling to full or holding) takes
    # the bank limit for the whole merged Slot 2, so its hold never sizes ~0 A.
    from dataclasses import replace
    from datetime import timedelta

    from tests.test_native_dated_charge import START, _build, _dated, _intent, _window

    hold = replace(_window(0, 1, 0), target_soc_pct=first_target)
    next_window = _window(1, 2, second_kwh)
    [dated] = _dated(_build(_intent(hold, next_window), api_version=6))
    assert dated["request"] == "window"
    assert dated["current_a"] == expected_a  # allocation rounds down to whole amps
    assert dated["target_soc_pct"] == max(first_target, next_window.target_soc_pct)
    assert dated["start"] == START.isoformat().replace("+00:00", "Z")
    assert dated["end"] == (START + timedelta(hours=2)).isoformat().replace("+00:00", "Z")


@pytest.mark.parametrize(("hours", "voltage_v"), [(0, 50), (-1, 50), (1, 0), (1, -1)])
def test_hold_current_is_zero_without_positive_duration_and_voltage(hours, voltage_v):
    from datetime import timedelta

    from ha_spark.api.native_apply import _daytime_bank_a
    from tests.test_native_dated_charge import SETTINGS, START

    assert _daytime_bank_a((START, START + timedelta(hours=hours), 0, 100),
                           SETTINGS, voltage_v, 62.5) == 0


@pytest.mark.parametrize(("energy_kwh", "target", "expected_a"),
                         [(0, 100, 62.5), (0.001, 100, 62.5), (100, 100, 62.5),
                          (100, 90, 62.5), (0, 90, 0.0), (-1, 100, 0.0), (-1, 90, 0.0)])
def test_daytime_bank_current_stays_within_bank_limit(energy_kwh, target, expected_a):
    from datetime import timedelta

    from ha_spark.api.native_apply import _daytime_bank_a
    from tests.test_native_dated_charge import SETTINGS, START

    # Target 100 % takes the bank limit, even for a near-full battery; negative
    # energy fails closed at 0 A; nothing exceeds the limit.
    assert _daytime_bank_a((START, START + timedelta(hours=1), energy_kwh, target),
                           SETTINGS, 50, 62.5) == expected_a


def test_export_intent_golden():
    import json
    from pathlib import Path

    from ha_spark.api.commands import Command
    from ha_spark.api.native_apply import ExportNone, ExportUntrusted, ExportWindow

    body = json.loads((Path(__file__).parent / "fixtures/contract/"
                       "command_apply_export_intents.json").read_text())
    command = Command.model_validate(body)
    assert command.model_dump(mode="json") == body
    intents = body["payload"]["intents"]
    for model, raw in zip((ExportNone, ExportUntrusted, ExportWindow), intents, strict=True):
        assert model.model_validate(raw).model_dump(mode="json") == raw


def test_build_intents_selects_the_typed_export_request():
    from datetime import time

    from ha_spark.api.native_apply import build_intents
    from ha_spark.config import Settings
    from ha_spark.devices.execution import ExecutionContext
    from ha_spark.energy.models import ChargeIntent, ExportIntent
    from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus
    from tests.native_helpers import NOW, native_link

    settings = Settings(battery_capacity_kwh=10, battery_voltage_v=50, charge_efficiency=1)
    link = native_link(settings)
    context = ExecutionContext()
    context.limits_record = link.topology
    event_start = NOW.replace(hour=17, minute=0, second=0, microsecond=0)
    event_end = event_start.replace(hour=18)
    export = ExportIntent(
        event_identity=("export", event_start, event_end),
        window_start=event_start, window_end=event_end, planned_export_kw=3.0,
        dno_export_limit_kw=3.68, selected_slots=(event_start,), slot_export_kw=(3.0,),
    )
    soc = SocMeasurement(SocStatus.OK, NOW, value=42)
    window = build_intents(ChargeIntent(60, soc, time(23, 30), time(5, 30), export=export),
                           settings, context, link.topology.topology, api_version=5)
    window = [raw for raw in window if raw["kind"] == "export"]
    assert window[-1]["request"] == "window"
    assert window[-1]["event"]["start"].startswith(event_start.isoformat()[:19])
    assert window[-1]["soc"] == {"ok": True, "soc_pct": 42.0,
                                   "observed_at": NOW.isoformat().replace("+00:00", "Z")}
    untrusted = build_intents(ChargeIntent(60, soc, time(23, 30), time(5, 30),
                                          export_trusted=False),
                              settings, context, link.topology.topology, api_version=5)
    assert untrusted[-2] == {"kind": "export", "inverter_id": "inverter",
                             "request": "untrusted"}
    empty = build_intents(ChargeIntent(60, soc, time(23, 30), time(5, 30)),
                          settings, context, link.topology.topology, api_version=5)
    assert empty[-2] == {"kind": "export", "inverter_id": "inverter", "request": "none"}


async def test_command_dropped_by_session_change_fails_without_late_log(caplog, monkeypatch):
    from ha_spark.api.commands import FetchRequest

    queue = CommandQueue("session")
    queue.fetch(FetchRequest(session_id="session", integration_session_id="first",
                             last_result_sequence=0))
    apply = NativeApply(queue)
    intent = {"kind": "export", "inverter_id": "inverter", "request": "none"}
    send = asyncio.create_task(apply.send([intent], epoch=2))
    await asyncio.sleep(0)
    # The integration restarts: its new session clears the queue and wakes the waiter.
    queue.fetch(FetchRequest(session_id="session", integration_session_id="second",
                             last_result_sequence=0))
    lines = await send
    assert lines == ["[FAILED] native action: no result"]
    assert all(line.outcome == ActionOutcome.FAILED for line in lines)
    caplog.set_level("INFO", logger="ha_spark.api.native_apply")

    async def no_result(sequence):
        return None

    monkeypatch.setattr(queue, "wait", no_result)
    await apply.send([intent], epoch=2)
    assert not [rec for rec in caplog.records if "result" in rec.getMessage()
                and rec.name == "ha_spark.api.native_apply"]
