"""Axle history is independent of mode and of the notice queue's lifetime."""

import asyncio
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import respx

from ha_spark.api import server
from ha_spark.api.snapshot_v4 import Authority
from ha_spark.authority import AuthorityStore
from ha_spark.energy import scheduler
from ha_spark.energy.axle_events import AxleEventRecorder, AxleEventStore
from tests.authority_helpers import run_daemon
from tests.native_helpers import native_link
from tests.test_authority_gate import daemon_ticks
from tests.test_axle_events import ACCEPTED, END, START, plan_revision, snapshot
from tests.test_energy_ledger import settings_for


@respx.mock
@pytest.mark.parametrize("mode", ["observe", "protect", "optimise"])
@pytest.mark.parametrize("arrives_mid_tick", [False, True])
async def test_daemon_keeps_acceptance_when_notice_ack_removes_it(
    tmp_path, monkeypatch, mode, arrives_mid_tick,
):
    settings = settings_for(tmp_path).model_copy(update={"axle_event_rate_gbp_kwh": 1.75})
    authority = AuthorityStore(settings)
    authority.initialise()
    assert authority.handover("pending_integration") == "retired"
    v4 = replace(snapshot("accepted"), authority=Authority.model_validate({
        "mode": mode, "epoch": 7, "store_identity": "store", "transition": None,
        "manual_session": None, "store_state": "ok",
        "fallback": {"active": False, "causes": []},
    }))
    app_states = []

    def app(state):
        app_states.append(state)
        first = replace(v4, export=()) if arrives_mid_tick else v4
        state.integration_link = replace(native_link(settings), v4=first)
        return object()

    async def snapshot_arrives(*_args, **_kwargs):
        # A heartbeat lands during the awaits between the tick's top and the notice pass.
        [state] = app_states
        state.integration_link = replace(state.integration_link, v4=v4)

    notify = scheduler.notify_export_transitions

    async def ack_and_replace(*args, **kwargs):
        await notify(*args, **kwargs)
        [state] = app_states
        assert "row-0" in state.acknowledged_exports
        state.integration_link = replace(state.integration_link, v4=replace(v4, export=()))

    monkeypatch.setattr(scheduler, "build_app", app)
    monkeypatch.setattr(scheduler, "notify_export_transitions", ack_and_replace)
    if arrives_mid_tick:
        monkeypatch.setattr(scheduler, "notify_remapped_holds", snapshot_arrives)
    monkeypatch.setattr(scheduler, "snapshot_soc", lambda *_: None)
    monkeypatch.setattr(scheduler, "run_once", AsyncMock(return_value=SimpleNamespace(
        plan=plan_revision().run.plan, applied_plan=None, plan_run=None, revision=None,
    )))
    monkeypatch.setattr(scheduler, "_planned_rate_w", AsyncMock())
    for name in ("sample_signals", "record_slot", "record_closed_days", "readiness_tick",
                 "backfill_energy_ledger", "fill_closed_days"):
        monkeypatch.setattr(scheduler, name, AsyncMock(return_value=True))
    monkeypatch.setattr(server, "pull_meter_history", AsyncMock())
    stop = daemon_ticks(monkeypatch, [ACCEPTED])
    original_sleep = asyncio.sleep
    store = AxleEventStore(settings.db_path)

    async def sleep(seconds):
        if seconds == 123:
            async with asyncio.timeout(0.5):
                while not await store.events(START, END):
                    await original_sleep(0.001)
        await original_sleep(seconds)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return ACCEPTED.astimezone(tz)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(scheduler, "utc_datetime", Clock)
    with pytest.raises(stop):
        await run_daemon(settings, poll_seconds=123)
    [event] = await store.events(START, END)
    assert event.accepted_at == ACCEPTED
    assert event.rate_gbp_kwh == 1.75
    assert event.committed_kwh is None
    assert not respx.calls


@respx.mock
@pytest.mark.parametrize("commit_fails", [False, True], ids=["commit", "retry"])
async def test_daemon_flushes_axle_lifecycle_before_ack_or_retries(
    tmp_path, monkeypatch, caplog, commit_fails,
):
    settings = settings_for(tmp_path)
    authority = AuthorityStore(settings)
    authority.initialise()
    assert authority.handover("pending_integration") == "retired"
    db_path = Path(settings.db_path)
    if commit_fails:
        await asyncio.to_thread(db_path.mkdir)  # SQLite cannot open a directory as a database.
    store = AxleEventStore(settings.db_path)
    app_states = []
    pre_ack_events = []
    pre_ack_logs = []

    def app(state):
        app_states.append(state)
        state.integration_link = replace(native_link(settings), v4=snapshot("accepted", "aborted"))
        return object()

    async def remapped_holds(*_args):
        [state] = app_states
        # The integration publishes a newer snapshot while the flush yields to SQLite.
        asyncio.get_running_loop().call_soon(setattr, state, "integration_link", replace(
            state.integration_link, v4=snapshot(),
        ))

    notify = scheduler.notify_export_transitions

    async def check_durability_and_ack(*args, **kwargs):
        if commit_fails:
            pre_ack_logs.extend((rec.levelname, rec.message) for rec in caplog.records
                                if rec.name == "ha_spark.energy.axle_events")
        else:
            pre_ack_events.extend(await store.events(START, END))
        await notify(*args, **kwargs)
        if commit_fails:
            await asyncio.to_thread(db_path.rmdir)

    tick_done = asyncio.Event()
    record_tick = AxleEventRecorder.record_tick

    async def signal_tick_done(self, *args, **kwargs):
        await record_tick(self, *args, **kwargs)
        tick_done.set()

    monkeypatch.setattr(scheduler, "build_app", app)
    monkeypatch.setattr(scheduler, "notify_remapped_holds", remapped_holds)
    monkeypatch.setattr(scheduler, "notify_export_transitions", check_durability_and_ack)
    monkeypatch.setattr(AxleEventRecorder, "record_tick", signal_tick_done)
    monkeypatch.setattr(scheduler, "run_once", AsyncMock(return_value=SimpleNamespace(
        plan=plan_revision().run.plan, applied_plan=None, plan_run=None, revision=None,
    )))
    monkeypatch.setattr(scheduler, "_planned_rate_w", AsyncMock())
    for name in ("sample_signals", "record_slot", "record_closed_days", "readiness_tick",
                 "backfill_energy_ledger", "fill_closed_days"):
        monkeypatch.setattr(scheduler, name, AsyncMock(return_value=True))
    monkeypatch.setattr(server, "pull_meter_history", AsyncMock())
    stop = daemon_ticks(monkeypatch, [START])
    advance = asyncio.sleep

    async def sleep(seconds):
        if seconds == 123:
            async with asyncio.timeout(0.5):
                await tick_done.wait()
        await advance(seconds)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return START.astimezone(tz)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(scheduler, "utc_datetime", Clock)
    with pytest.raises(stop):
        await run_daemon(settings, poll_seconds=123)
    [state] = app_states
    assert state.acknowledged_exports == {"row-0", "row-1"}
    [event] = await store.events(START, END)
    assert event.accepted_at == ACCEPTED
    assert event.stop_reason == "aborted"
    if commit_fails:
        assert pre_ack_logs == [("WARNING", "Axle event recording failed")]
    else:
        assert pre_ack_events == [event]
    assert not respx.calls
