"""Activity stays off the daemon's tick, heartbeat and authority reply paths."""

import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import respx

from ha_spark import authority
from ha_spark.api import server
from ha_spark.authority import AuthorityStore
from ha_spark.config import Settings
from ha_spark.daemon_channel import submit_socket
from ha_spark.energy import scheduler
from ha_spark.energy.activity import ActivityRecorder
from ha_spark.ha import notices
from ha_spark.integration_discovery import IntegrationDiscovery
from ha_spark.transitions import PreconditionReport
from tests.authority_helpers import seed_authority, seed_settings
from tests.test_activity_recorder import event, rows
from tests.test_authority_gate import daemon_ticks
from tests.test_contract_v4 import NOW, fixture
from tests.test_daemon_executor import running_daemon, wait_for
from tests.test_readiness_ledger import START, revision


@respx.mock
async def test_failed_capture_and_unusable_database_leave_mode_lifecycle_unchanged(
    tmp_path, monkeypatch, caplog,
):
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    outcomes = []
    for scenario in ("no_capture", "broken_capture", "blocked_database"):
        path = tmp_path / scenario
        path.mkdir()
        settings = Settings(ha_url="http://ha.test", ha_token="t", db_path=str(path / "spark.db"))
        initial = seed_authority(settings, "observe").state
        with monkeypatch.context() as mp:
            mp.setattr(scheduler, "datetime", Mock(now=lambda tz: START.astimezone(tz)))
            mp.setattr(scheduler, "check_preconditions",
                       AsyncMock(return_value=PreconditionReport()))
            async with running_daemon(settings, path, mp) as (state, _, _, _):
                store = state.executor.authority
                await wait_for(lambda: state.loop_tick is not None, "plain restart completed")
                assert store.state.epoch == initial.epoch + 1
                assert state.activity._queue.empty() and rows(settings.db_path) == []
                if scenario == "no_capture":
                    state.executor.authority_observer = None
                elif scenario == "broken_capture":
                    mp.setattr(state.activity, "put", Mock(side_effect=OSError("capture_canary")))
                else:
                    unreadable = path / "unavailable"
                    unreadable.mkdir()
                    state.activity._path = str(unreadable)
                protect = await submit_socket(
                    settings, "mode", target="protect", expected_epoch=store.state.epoch,
                )
                assert protect.error is None
                await wait_for(lambda store=store: store.state.transition is None,
                               "Protect evaluation")
                observe = await state.executor.submit_mode("observe", store.state.epoch)
                assert observe.error is None
                await wait_for(lambda store=store: store.state.committed_mode == "observe",
                               "Observe handover")
                outcomes.append((protect, observe, store.state.committed_mode, store.state.epoch))
            assert rows(settings.db_path) == []
    assert outcomes[0] == outcomes[1] == outcomes[2]
    assert caplog.messages.count("Activity capture failed") == 2
    assert caplog.messages.count("Activity write failed") == 2
    assert "capture_canary" not in caplog.text


@respx.mock
async def test_full_queue_and_blocked_writer_do_not_delay_ticks_or_heartbeat(
    tmp_path, monkeypatch, caplog,
):
    settings = Settings(supervisor_token="test", timezone="Europe/London",
                        db_path=str(tmp_path / "ledger.db"))
    for module in ("authority", "daemon_channel", "settings_service"):
        monkeypatch.setattr(f"ha_spark.{module}.resolve_data_dir", lambda _: tmp_path)
    monkeypatch.setattr(scheduler, "OPTIONS_PATH", tmp_path / "options.json")
    AuthorityStore(settings).initialise()
    seed_settings(tmp_path, settings=settings)
    discovery = IntegrationDiscovery(supervisor_token="unused", host="addon", auth_token="test")
    monkeypatch.setattr(discovery, "start", Mock())
    monkeypatch.setattr(scheduler, "IntegrationDiscovery", lambda **kwargs: discovery)
    run = revision().run
    monkeypatch.setattr(scheduler, "current_plan", AsyncMock(return_value=run))
    for name in ("_run_derived_rerive", "record_closed_days", "readiness_tick"):
        monkeypatch.setattr(scheduler, name, AsyncMock())
    respx.get(url__regex=r"http://supervisor/core/api/states/.*").respond(404)
    respx.post(url__regex=r"http://supervisor/core/api/states/.*").respond(200, json={})
    ticks = [START + timedelta(minutes=m) for m in (0, 1, 2)]
    stop = daemon_ticks(monkeypatch, ticks)
    started, barrier, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    received = []
    capture = None
    app = None

    async def blocked(self, value):
        started.set()
        try:
            await barrier.wait()
        finally:
            cancelled.set()

    def build(state, **kwargs):
        nonlocal app, capture
        app = server.build_app(state, **kwargs)
        capture = state.activity
        capture.put(event("first"))
        return app

    async def soc(*args, **kwargs):
        await started.wait()
        if not received:
            for i in range(258):
                capture.put(event(str(i)))
            assert capture._queue.full()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://addon.test") as client:
                response = await client.post("/integration/heartbeat", json=fixture(),
                                             headers={"Authorization": "Bearer test"})
            assert response.status_code == 200
        received.append(True)
        return run.inputs.soc

    monkeypatch.setattr(ActivityRecorder, "_write", blocked)
    monkeypatch.setattr(scheduler, "build_app", build)
    monkeypatch.setattr(scheduler, "soc_monitor_tick", soc)
    monkeypatch.setattr(server, "_heartbeat_now", lambda: NOW)
    with pytest.raises(stop):
        await asyncio.wait_for(scheduler.run_forever(settings, poll_seconds=123), timeout=4)
    assert len(received) == len(ticks)
    assert cancelled.is_set() and not barrier.is_set()
    assert caplog.messages.count("Activity queue full; events dropped") == 1
    assert rows(settings.db_path) == []


@pytest.mark.parametrize("save_fails", [False, True])
@respx.mock
async def test_optimise_entry_is_recorded_at_its_own_save(tmp_path, monkeypatch, save_fails):
    # No later handover save observes an Optimise entry, so this pins the accept and retry sites.
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    settings = Settings(ha_url="http://ha.test", ha_token="t", db_path=str(tmp_path / "spark.db"))
    seed_authority(settings, "observe")
    monkeypatch.setattr(scheduler, "check_preconditions",
                        AsyncMock(return_value=PreconditionReport()))
    durable_write = authority._durable_write
    async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, _, _):
        store = state.executor.authority
        if save_fails:
            monkeypatch.setattr(authority, "_durable_write", Mock(side_effect=OSError))
        reply = await state.executor.submit_mode("optimise", store.state.epoch)
        assert reply.error == ("authority persistence failed" if save_fails else None)
        monkeypatch.setattr(authority, "_durable_write", durable_write)
        await wait_for(lambda: store.state.committed_mode == "optimise", "Optimise committed")
        assert notices._observer == state.activity.notification
        await wait_for(lambda: any(row[1] == "optimise" for row in rows(settings.db_path)),
                       "Optimise entry recorded")
    assert notices._observer is None
    mode_rows = [row for row in rows(settings.db_path) if row[1] != "authority_fault"]
    assert [json.loads(row[-1]) for row in mode_rows] == [
        {"from": "observe", "to": "optimise", "requester": "cli", "seen": False},
    ]
