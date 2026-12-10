"""A slow meter-history request never holds up the daemon's protection ticks."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from ha_spark.energy import scheduler
from ha_spark.energy.meter_pull import MeterPullOutcome
from tests.authority_helpers import run_daemon, seed_authority
from tests.test_authority_gate import daemon_ticks
from tests.test_energy_ledger import CLOSE, settings_for
from tests.test_energy_ledger_scheduler import stub_control, wait_at_tick_end
from tests.test_meter_pull import API, URL
from tests.test_readiness_ledger import START

pytestmark = pytest.mark.usefixtures("legacy_solis_hub")


@respx.mock
async def test_shutdown_closes_ingress_before_cancelling_the_shared_pull(
    tmp_path, monkeypatch,
):
    # A press that races shutdown must find the slot held or ingress already closed;
    # the shared task is cancelled and gathered only once no request can claim another.
    settings = settings_for(
        tmp_path, timezone="Europe/London", grid_power_entity="sensor.grid",
        octopus_api_url=API, octopus_api_key="sk_test",
        octopus_mpan="test-point", octopus_meter_serial="test-meter",
    )
    seed_authority(settings, "observe")
    stub_control(monkeypatch)
    started = asyncio.Event()
    states = []
    start_pull = scheduler.AppState.start_meter_pull

    def capture_state(state, *args, **kwargs):
        states.append(state)
        return start_pull(state, *args, **kwargs)

    monkeypatch.setattr(scheduler.AppState, "start_meter_pull", capture_state)

    async def blocked(request):
        started.set()
        await asyncio.Event().wait()
        return httpx.Response(503)

    respx.get(URL).mock(side_effect=blocked)
    monkeypatch.setattr(scheduler, "guard_tick", AsyncMock(return_value=None))
    monkeypatch.setattr(scheduler, "_charger_supports_live_rate", AsyncMock(return_value=True))
    monkeypatch.setattr(scheduler, "_planned_rate_w", AsyncMock())

    async def stop_ingress_first(server, task):
        state = states[-1]
        # The timed pull still holds the slot while ingress closes: a late press
        # starts nothing, so nothing new can escape the gather below it.
        assert not state.start_meter_pull(state.settings, state.loop_tick, pressed=True)
        assert not state.meter_pull_task.cancelled()
        await task

    monkeypatch.setattr(scheduler, "stop_server", stop_ingress_first)
    tz = ZoneInfo(settings.timezone)
    ticks = (START, START + timedelta(minutes=1), CLOSE)
    stop = daemon_ticks(monkeypatch, [tick.astimezone(tz) for tick in ticks])
    wait_at_tick_end(monkeypatch, started)
    with pytest.raises(stop):
        await asyncio.wait_for(run_daemon(settings, poll_seconds=123), timeout=3)
    assert started.is_set()
    assert states[-1].meter_pull_task.cancelled()


@pytest.mark.parametrize("finish_with_failure", [False, True])
@respx.mock
async def test_slow_meter_pull_does_not_delay_guard_or_queue_another_pull(
    tmp_path, monkeypatch, finish_with_failure,
):
    settings = settings_for(
        tmp_path, timezone="Europe/London", grid_power_entity="sensor.grid",
        octopus_api_url=API, octopus_api_key="sk_test",
        octopus_mpan="test-point", octopus_meter_serial="test-meter",
    )
    seed_authority(settings, "observe")
    stub_control(monkeypatch)
    started, exited, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    requests, loop_ticks = [], []
    states = []
    start_pull = scheduler.AppState.start_meter_pull

    def capture_state(state, *args, **kwargs):
        states.append(state)
        return start_pull(state, *args, **kwargs)

    monkeypatch.setattr(scheduler.AppState, "start_meter_pull", capture_state)

    async def blocked(request):
        requests.append(request)
        started.set()
        try:
            await release.wait()
        finally:
            exited.set()
        return httpx.Response(503)

    respx.get(URL).mock(side_effect=blocked)
    guard = AsyncMock(return_value=None)
    monkeypatch.setattr(scheduler, "guard_tick", guard)
    monkeypatch.setattr(scheduler, "_charger_supports_live_rate", AsyncMock(return_value=True))
    tz = ZoneInfo(settings.timezone)
    ticks = (START, START + timedelta(minutes=1), CLOSE)
    stop = daemon_ticks(monkeypatch, [tick.astimezone(tz) for tick in ticks])
    wait_at_tick_end(monkeypatch, started)
    advance = asyncio.sleep

    async def tick_end(seconds):
        if seconds == 123:
            state = states[-1]
            loop_ticks.append(state.loop_tick)
            if len(loop_ticks) == 2:
                assert not state.meter_pull_task.done()
                if finish_with_failure:
                    release.set()
                    assert await state.meter_pull_task == MeterPullOutcome.REQUEST_FAILED
        await advance(seconds)

    monkeypatch.setattr(asyncio, "sleep", tick_end)
    with pytest.raises(stop):
        await asyncio.wait_for(run_daemon(settings, poll_seconds=123), timeout=3)
    assert guard.await_count == 3
    assert loop_ticks[0] < loop_ticks[1] < loop_ticks[2]
    assert exited.is_set()
    if not finish_with_failure:
        assert states[-1].meter_pull_task.cancelled()
    assert len(requests) == 1
