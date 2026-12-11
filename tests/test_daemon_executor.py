"""Caller-to-loop tests: live fallback context, not independent one-shot drivers."""
from __future__ import annotations

import asyncio
import socket
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TypeVar
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from ha_spark import cli
from ha_spark.agent import tools
from ha_spark.api.server import AppState
from ha_spark.config import DeviceConfig, Settings
from ha_spark.daemon_channel import DaemonChannel, submit_socket
from ha_spark.devices import Capability
from ha_spark.devices.inverters.solis import SolisDevice
from ha_spark.devices.outcomes import ActionLine, ActionOutcome
from ha_spark.energy import scheduler
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus
from tests.authority_helpers import seed_authority, seed_settings

T = TypeVar("T")
WAIT_TIMEOUT = 30.0


async def wait_for(predicate: Callable[[], object], what: str) -> None:
    """Wait for a condition; the deadline is only a diagnostic hang guard."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + WAIT_TIMEOUT
    while not predicate():
        if loop.time() >= deadline:
            pytest.fail(f"Timed out waiting for {what}")
        await asyncio.sleep(0.001)


async def await_result(awaitable: Awaitable[T], what: str) -> T:
    try:
        return await asyncio.wait_for(awaitable, WAIT_TIMEOUT)
    except TimeoutError:
        pytest.fail(f"Timed out waiting for {what}")


def stub_statistics(monkeypatch: pytest.MonkeyPatch) -> None:
    # Patch imported names: planning and background readiness/solar recording
    # all use HA's separate WebSocket statistics API.
    for module in ("forecast", "orchestrator", "readiness_measurements", "solar_measured",
                   "onboarding", "derived_base_load"):
        monkeypatch.setattr(
            f"ha_spark.energy.{module}.statistics_during_period", AsyncMock(return_value=[]),
        )
    for module in ("readiness_measurements", "solar_measured", "onboarding", "derived_base_load"):
        monkeypatch.setattr(
            f"ha_spark.energy.{module}.list_statistic_ids", AsyncMock(return_value=[]),
        )


def settings_at(path: Path, **kwargs: object) -> Settings:
    settings = Settings(  # type: ignore[arg-type]
        ha_url="http://ha.test", ha_token="SECRET", db_path=str(path / "t.db"),
        agent_surface="on", **kwargs,
    )
    seed_settings(path, settings=settings)
    seed_authority(settings, "optimise")
    return settings


async def invoke(caller: str, settings: Settings, state: AppState) -> object:
    if caller == "apply":
        return await cli._cmd_plan(settings, apply=True)
    if caller == "once":
        return await cli._cmd_run(settings, once=True)
    if caller == "clock":
        return await cli._cmd_solis_sync_clock(settings)
    return await tools.run_plan(settings, executor=state.executor)


CALLERS = ["apply", "once", "clock", "tool"]


@pytest.mark.parametrize("caller", CALLERS)
@respx.mock
async def test_without_daemon_computes_but_never_actuates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], caller: str
) -> None:
    settings = settings_at(tmp_path)
    stub_statistics(monkeypatch)
    respx.get(url__regex=r"http://ha.test/api/.*").mock(
        return_value=httpx.Response(200, json=[])
    )
    services = respx.post(url__regex=r"http://ha.test/api/services/.*").mock(
        return_value=httpx.Response(200, json=[])
    )
    device = AsyncMock()
    factory = AsyncMock(return_value=device)
    monkeypatch.setattr(scheduler, "inverter_device", factory)
    state = AppState(settings, tmp_path / "options.json")
    result = await invoke(caller, settings, state)
    output = capsys.readouterr().out
    assert not services.called
    factory.assert_not_called()
    assert "SECRET" not in output + str(result)
    if caller in ("apply", "once", "clock"):
        assert result == (1 if caller == "clock" else 0)
        assert "[REFUSED] no ha-spark daemon" in output
        if caller != "clock":
            assert "plan" in output.lower()
    else:
        data = result.model_dump() if isinstance(result, tools.PlanResult) else result
        assert data["plan"]
        assert "[REFUSED] no ha-spark daemon" in data["refusal"]


@asynccontextmanager
async def running_daemon(
    settings: Settings,
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    device: AsyncMock | None = None,
):
    seed_settings(path, settings=settings)
    stub_statistics(monkeypatch)
    network_attempts = []

    def deny_dns(*args, **kwargs):
        network_attempts.append(f"DNS lookup: {args!r}")
        raise AssertionError(network_attempts[-1])

    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def guarded_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            network_attempts.append(f"Internet socket connect: {address!r}")
            raise AssertionError(network_attempts[-1])
        return original_connect(sock, address)

    def guarded_connect_ex(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            network_attempts.append(f"Internet socket connect_ex: {address!r}")
            raise AssertionError(network_attempts[-1])
        return original_connect_ex(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", deny_dns)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    captured = {}
    ready = asyncio.Event()
    planned = asyncio.Event()
    calls = []
    if device is None:
        device = AsyncMock(spec=SolisDevice)
        # A spec mock does not inherit class attributes; declare them like a fake.
        device.capabilities = SolisDevice.capabilities
    device.reconcile_holds.return_value = []
    device.apply.return_value = [ActionLine("[APPLIED] unexpected", ActionOutcome.VERIFIED)]
    device.sync_clock.return_value = (
        "synced", [ActionLine("[APPLIED] daemon clock", ActionOutcome.VERIFIED)]
    )
    device.write_safe_state.return_value = []
    device.planned_rate_w = lambda intent: None
    monitor = SimpleNamespace(
        fallback_active=True, fallback_confirmed=True, recovery_ready=False,
        recovery_blocked=True, awaiting_fresh_observation=False,
    )
    measurement = SocMeasurement(
        status=SocStatus.OK, observed_at=datetime.now(UTC), reported_at=datetime.now(UTC),
        value=50, raw_state="50", age_s=0, max_age_s=600,
    )
    original_run = scheduler.run_once

    async def record_run(s, **kwargs):
        calls.append(kwargs)
        result = await original_run(s, **kwargs)
        planned.set()
        return result

    def capture_app(state, **kwargs):
        captured["state"] = state
        return object()

    async def serve(server):
        ready.set()
        return asyncio.create_task(asyncio.sleep(0))

    async def stop(server, task):
        await task

    monkeypatch.setattr(scheduler, "OPTIONS_PATH", path / "options.json")
    monkeypatch.setattr(scheduler, "build_app", capture_app)
    monkeypatch.setattr(scheduler, "make_server", lambda *args: object())
    monkeypatch.setattr(scheduler, "serve_in_background", serve)
    monkeypatch.setattr(scheduler, "stop_server", stop)
    monkeypatch.setattr(scheduler, "inverter_device", lambda *args: device)
    monkeypatch.setattr(scheduler.SocMonitor, "load", lambda s: monitor)
    monkeypatch.setattr(scheduler, "soc_monitor_tick", AsyncMock(return_value=measurement))
    for name in ("sample_signals", "_record_forecast", "_run_derived_rerive"):
        monkeypatch.setattr(scheduler, name, AsyncMock())
    monkeypatch.setattr(scheduler, "run_once", record_run)
    task = asyncio.create_task(scheduler.run_forever(settings, poll_seconds=0))
    try:
        await await_result(ready.wait(), "daemon server ready event")
        await await_result(planned.wait(), "daemon first plan completed event")
        yield captured["state"], calls, device, measurement
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        assert not network_attempts, f"Unstubbed network calls: {network_attempts}"


@pytest.mark.parametrize("caller", CALLERS)
@respx.mock
async def test_with_daemon_uses_live_fallback_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], caller: str
) -> None:
    settings = settings_at(tmp_path)
    respx.get(url__regex=r"http://ha.test/api/.*").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.post(url__regex=r"http://ha.test/api/.*").mock(
        return_value=httpx.Response(200, json=[])
    )
    async with running_daemon(settings, tmp_path, monkeypatch) as (state, calls, device, soc):
        result = await await_result(invoke(caller, settings, state), f"{caller} daemon reply")
        device.apply.assert_not_called()
        if caller == "clock":
            assert result == 0
            device.sync_clock.assert_awaited_once()
        else:
            assert len(calls) >= 2  # startup tick plus this caller's queued run
            assert all(call["soc"] is soc and call["fallback_active"] for call in calls)
            assert all(call["ev_hold_state"] is calls[0]["ev_hold_state"] for call in calls)
            output = capsys.readouterr().out
            if caller in ("apply", "once"):
                assert result == 0
                assert "[SKIP] normal programming held" in output
            else:
                data = result.model_dump() if isinstance(result, tools.PlanResult) else result
                assert data["plan"]
                assert any("normal programming held" in line["text"] for line in data["actions"])
                assert any(line["outcome"] == "blocked" for line in data["actions"])


def _no_clock_sync_spy() -> AsyncMock:
    """A Solis-shaped device with every flag but CLOCK_SYNC; sync_clock must never run.

    Only CLOCK_SYNC is missing, so swapping that flag for another one at the call site
    changes the answer.
    """
    device = AsyncMock(spec=SolisDevice)
    device.capabilities = SolisDevice.capabilities - {Capability.CLOCK_SYNC}
    return device


@respx.mock
async def test_sync_clock_without_the_capability_answers_one_unsupported_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#934: the caller builds the [SKIP] line; the safety net is never reached."""
    settings = settings_at(tmp_path)
    respx.get(url__regex=r"http://ha.test/api/.*").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.post(url__regex=r"http://ha.test/api/.*").mock(
        return_value=httpx.Response(200, json=[])
    )
    device = _no_clock_sync_spy()
    async with running_daemon(settings, tmp_path, monkeypatch, device=device) as (
        state, calls, dev, soc,
    ):
        device.sync_clock.side_effect = AssertionError(
            "sync_clock called without the clock_sync capability"
        )
        reply = await await_result(
            submit_socket(settings, "sync_clock"), "unsupported clock reply"
        )

        assert reply.synced is False
        assert reply.error is None
        assert [(line.text, line.outcome) for line in reply.lines] == [
            (
                "[SKIP] sync inverter clock: this inverter has no clock_sync capability",
                "unsupported",
            )
        ]
        device.sync_clock.assert_not_awaited()


@respx.mock
async def test_integration_owned_sync_clock_is_refused_by_the_scheduler_backstop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#934: on a retired (integration-owned) site the scheduler backstop answers the
    request itself, and no device is looked up for it."""
    settings = settings_at(tmp_path)
    monkeypatch.setattr(scheduler, "retirement_status", lambda _settings: "retired")
    respx.get(url__regex=r"http://ha.test/api/.*").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.post(url__regex=r"http://ha.test/api/.*").mock(
        return_value=httpx.Response(200, json=[])
    )
    device = _no_clock_sync_spy()
    async with running_daemon(settings, tmp_path, monkeypatch, device=device) as (
        state, calls, dev, soc,
    ):
        lookups: list[tuple[object, ...]] = []

        def record_lookup(*args: object) -> AsyncMock:
            lookups.append(args)
            return device

        monkeypatch.setattr(scheduler, "inverter_device", record_lookup)
        reply = await await_result(
            submit_socket(settings, "sync_clock"), "integration backstop reply"
        )

        assert reply.error == "sync-clock is handled by the integration"
        assert lookups == []
        device.sync_clock.assert_not_awaited()


@respx.mock
async def test_cli_sync_clock_with_a_mismatched_driver_prints_the_skip_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """#934: settings.inverter says solis, the device has no clock_sync: [SKIP], exit 1."""
    settings = settings_at(
        tmp_path,
        inverter="solis",
        devices=[DeviceConfig(id="main_inverter", driver="alphaess")],
    )
    respx.get(url__regex=r"http://ha.test/api/.*").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.post(url__regex=r"http://ha.test/api/.*").mock(
        return_value=httpx.Response(200, json=[])
    )
    device = _no_clock_sync_spy()
    async with running_daemon(settings, tmp_path, monkeypatch, device=device) as (
        state, calls, dev, soc,
    ):
        device.sync_clock.side_effect = AssertionError(
            "sync_clock called without the clock_sync capability"
        )
        result = await await_result(
            cli._cmd_solis_sync_clock(settings), "mismatched clock reply"
        )
        output = capsys.readouterr().out
        device.sync_clock.assert_not_awaited()

    assert result == 1
    assert "[SKIP] sync inverter clock: this inverter has no clock_sync capability" in output
    assert "[REFUSED]" not in output


@respx.mock
async def test_request_failure_does_not_break_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    settings = settings_at(tmp_path)
    respx.get(url__regex=r"http://ha.test/api/.*").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.post(url__regex=r"http://ha.test/api/.*").mock(
        return_value=httpx.Response(200, json=[])
    )
    async with running_daemon(settings, tmp_path, monkeypatch) as (state, calls, device, soc):
        original = scheduler.run_once
        monkeypatch.setattr(scheduler, "run_once", AsyncMock(side_effect=RuntimeError("SECRET")))
        reply = await await_result(submit_socket(settings, "apply"), "failed apply reply")
        assert reply.error == "daemon plan request failed"
        assert "SECRET" not in reply.model_dump_json()
        monkeypatch.setattr(scheduler, "run_once", original)
        result = await await_result(
            tools.run_plan(settings, executor=state.executor), "plan reply after failed apply",
        )
        assert result.plan and result.refusal is None
        assert calls[-1]["previous_plan"] is None
        device.sync_clock.side_effect = RuntimeError("SECRET")
        reply = await await_result(submit_socket(settings, "sync_clock"), "failed clock reply")
        assert reply.error == "daemon clock request failed"
        assert "SECRET" not in reply.model_dump_json()
        assert "SECRET" not in caplog.text
        result = await await_result(
            tools.run_plan(settings, executor=state.executor), "plan reply after failed clock sync",
        )
        assert result.plan and result.refusal is None


@respx.mock
async def test_second_daemon_cli_refused_before_hardware(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = settings_at(tmp_path)
    factory = AsyncMock()
    monkeypatch.setattr(scheduler, "inverter_device", factory)
    monkeypatch.setattr(scheduler, "OPTIONS_PATH", tmp_path / "options.json")
    services = respx.post(url__regex=r"http://ha.test/api/services/.*").mock(
        return_value=httpx.Response(200, json=[])
    )
    async with DaemonChannel(settings):
        assert await cli._cmd_run(settings, once=False) == 1
    assert "already running" in capsys.readouterr().err
    factory.assert_not_called()
    assert not services.called
