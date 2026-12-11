"""Public daemon requests drive durable owner handovers."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import respx
from httpx import Response

from ha_spark import authority, cli
from ha_spark.authority import AuthorityStore, FallbackState, HoldDevice, HoldRecord, Transition
from ha_spark.daemon_channel import submit_socket
from ha_spark.devices import Capability
from ha_spark.devices.execution import execution_context
from ha_spark.devices.outcomes import ActionLine, ActionOutcome, legacy_action_line, unsupported
from ha_spark.energy import scheduler
from ha_spark.energy.export_store import ExportEventStore
from ha_spark.transitions import PreconditionReport
from tests.test_activity_recorder import rows
from tests.test_daemon_executor import await_result, running_daemon, settings_at, wait_for


def _hold(settings) -> HoldRecord:
    """A confirmed hold on the configured inverter, so → Observe has one to release."""
    config = settings.devices[0]
    return HoldRecord(cause="ev", started_at=datetime.now(UTC), confirmed=True, device=HoldDevice(
        driver=config.driver, power_switch=config.entities.get("power_switch", ""),
        hub=settings.solis_control_hub, slave=settings.solis_modbus_slave,
    ))


@pytest.mark.parametrize("held", ["fallback_active", "recovery_blocked"])
@respx.mock
async def test_daemon_refuses_optimise_while_live_soc_programming_held(
    tmp_path, monkeypatch, held,
):
    from unittest.mock import Mock

    from ha_spark.energy import scheduler
    from tests.authority_helpers import seed_authority
    from tests.test_mode_preconditions import HELD_REASON, ha_response, settings

    config = settings(tmp_path, agent_surface="on")
    seed_authority(config, "observe")
    respx.get(url__regex=r"http://ha.test/api/states/.*").mock(side_effect=ha_response)
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    prior = execution_context().authority
    try:
        async with running_daemon(config, tmp_path, monkeypatch) as (state, _, device, _):
            monitor = scheduler.SocMonitor.load(config)
            monitor.fallback_active = held == "fallback_active"
            monitor.recovery_blocked = held == "recovery_blocked"
            # The on-disk monitor is absent; only the daemon's live state holds programming.
            monkeypatch.setattr(scheduler.SocMonitor, "load", Mock(
                side_effect=AssertionError("mode requests must not reload the monitor"),
            ))
            before = state.executor.authority.state
            reply = await submit_socket(
                config, "mode", target="optimise", expected_epoch=before.epoch,
            )
            assert reply.error == "preconditions_unmet"
            assert reply.reasons == [HELD_REASON]
            assert state.executor.authority.state == before
            device.apply.assert_not_called()
            device.apply_fallback.assert_not_called()
            device.release_holds.assert_not_called()
            device.cancel_export.assert_not_called()
            hardware = [call for call in respx.calls if "/api/services/" in str(call.request.url)
                        and "/api/services/notify/" not in str(call.request.url)
                        and "/api/services/persistent_notification/" not in str(call.request.url)]
            assert hardware == []
    finally:
        execution_context().authority = prior


@pytest.mark.parametrize("target,error", [("optimise", "stale_epoch"),
                                         ("protect", "stale_epoch")])
@respx.mock
async def test_daemon_refuses_stale_mode(tmp_path, monkeypatch, target, error):
    settings = settings_at(tmp_path)
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    prior = execution_context().authority
    try:
        async with running_daemon(settings, tmp_path, monkeypatch):
            reply = await submit_socket(settings, "mode", target=target, expected_epoch=999)
            assert reply.error == error
    finally:
        execution_context().authority = prior


@respx.mock
async def test_daemon_protect_and_observe_handover(tmp_path: Path, monkeypatch, caplog):
    from unittest.mock import AsyncMock

    settings = settings_at(tmp_path)
    store = AuthorityStore(settings)
    store.save(store.state.model_copy(update={"committed_mode": "observe"}))
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    monkeypatch.setattr("ha_spark.energy.scheduler.check_preconditions",
                        AsyncMock(return_value=PreconditionReport()))
    prior = execution_context().authority
    caplog.set_level("INFO")
    try:
        async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, device, _):
            await wait_for(lambda: state.loop_tick is not None, "initial tick completed")
            current = state.executor.authority.state
            reply = await submit_socket(
                settings, "mode", target="protect", expected_epoch=current.epoch,
            )
            assert reply.error is None
            assert reply.authority["mode"] == "protect"
            await wait_for(lambda: state.executor.authority.state.transition is None,
                           "Protect handover completed")
            assert state.executor.authority.state.transition is None
            async def released():
                state.executor.authority.save_holds(())
                return [ActionLine("verified", ActionOutcome.VERIFIED)]

            device.release_holds.side_effect = released
            state.executor.authority.save_holds((_hold(settings),))
            current = state.executor.authority.state
            reply = await state.executor.submit_mode("observe", current.epoch, ingress_user="owner")
            assert reply.error is None
            await wait_for(lambda: state.executor.authority.state.committed_mode == "observe",
                           "Observe mode committed")
            assert state.executor.authority.state.committed_mode == "observe"
            device.release_holds.assert_awaited_once()
            audit = [r.message for r in caplog.records if "Operating mode requester=" in r.message]
            assert len(audit) == 2
            assert "requester=cli old=observe target=protect" in audit[0]
            assert "requester=owner old=protect target=observe" in audit[1]
            assert "SECRET" not in " ".join(audit)
            assert state.executor.authority.save_fallback(active=True, cause="soc_integrity")
            await asyncio.wait_for(state.activity._queue.join(), 10)
        saved = rows(settings.db_path)
        assert [json.loads(row[-1]) for row in saved] == [
            {"from": "observe", "to": "protect", "requester": "cli", "seen": False},
            {"from": "protect", "to": "observe", "requester": "ingress", "seen": False},
        ]
        assert b"owner" not in await asyncio.to_thread(Path(settings.db_path).read_bytes)
    finally:
        execution_context().authority = prior


@pytest.mark.parametrize("outcome", [ActionOutcome.FAILED, ActionOutcome.UNVERIFIED,
                                     ActionOutcome.SIMULATED])
@respx.mock
async def test_failed_release_stays_switching_and_repeated_observe_joins(
    tmp_path, monkeypatch, outcome,
):
    settings = settings_at(tmp_path)
    store = AuthorityStore(settings)
    store.save(store.state.model_copy(update={
        "committed_mode": "protect", "holds": (_hold(settings),),
    }))
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    prior = execution_context().authority
    try:
        async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, device, _):
            device.release_holds.return_value = [ActionLine("release not verified", outcome)]
            current = state.executor.authority.state
            reply = await state.executor.submit_mode("observe", current.epoch)
            epoch = reply.authority["epoch"]
            await wait_for(lambda: state.executor.authority.state.transition
                           and state.executor.authority.state.transition.failing_actions,
                           "release failure recorded")
            current = state.executor.authority.state
            assert current.committed_mode == "protect"
            assert current.transition.failing_actions[0] == "release not verified"
            blocked = await state.executor.submit_mode("protect", epoch)
            assert blocked.error == "transition_in_progress"
            joined = await state.executor.submit_mode("observe", epoch)
            assert joined.error is None
            assert joined.authority["epoch"] == epoch
            async def released():
                state.executor.authority.save_holds(())
                return [ActionLine("released", ActionOutcome.VERIFIED)]

            device.release_holds.side_effect = released
            await wait_for(lambda: state.executor.authority.state.transition is None,
                           "retried Observe handover completed")
            assert state.executor.authority.state.committed_mode == "observe"
    finally:
        execution_context().authority = prior


@pytest.mark.parametrize("status", [200, 500])
@respx.mock
async def test_observe_drops_remapped_hold_and_captures_successful_notice(tmp_path, monkeypatch,
                                                                       status):
    settings = settings_at(tmp_path)
    store = AuthorityStore(settings)
    store.save(store.state.model_copy(update={"committed_mode": "protect"}))
    hold = _hold(settings)
    store.save_holds((hold.model_copy(update={"device": hold.device.model_copy(
        update={"hub": "old_mapping"},
    )}),))
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    respx.post(url__regex=r"http://ha.test/api/states/.*").respond(200, json=[])
    dropped = []

    def delivered(request):
        if json.loads(request.content)["title"] == "ha-spark hold dropped":
            assert not AuthorityStore(settings).state.holds
            dropped.append(True)
        return Response(status, json=[])

    respx.post("http://ha.test/api/services/persistent_notification/create").mock(
        side_effect=delivered,
    )
    async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, _, _):
        store = state.executor.authority
        reply = await state.executor.submit_mode("observe", store.state.epoch)
        assert reply.error is None
        await wait_for(lambda: not store.state.holds, "Obsolete hold dropped")
    assert dropped == [True]
    assert [row[1] for row in rows(settings.db_path) if row[1] == "hold_dropped"] == (
        ["hold_dropped"] if status == 200 else []
    )


@pytest.mark.parametrize("status", [200, 500])
@respx.mock
async def test_cli_confirm_unknown_observe_has_no_device_writes(
    tmp_path, monkeypatch, capsys, status,
):
    settings = settings_at(tmp_path)
    monkeypatch.setattr(cli, "load_settings", lambda **kwargs: settings)
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    services = respx.post(url__regex=r"http://ha.test/api/services/.*").respond(status, json=[])
    respx.post(url__regex=r"http://ha.test/api/states/.*").respond(200, json=[])
    prior = execution_context().authority
    try:
        async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, device, _):
            store = state.executor.authority
            original_id = store.state.store_id
            store.store_path.unlink()
            await wait_for(lambda: services.called, "Authority fault notice sent")
            assert await asyncio.to_thread(cli.main, ["mode", "confirm-observe"]) == 0
            assert store.known
            assert store.state.store_id != original_id
            assert store.state.committed_mode == "observe"
            assert store.state.epoch == 1
            assert all("/persistent_notification/" in call.request.url.path
                       for call in services.calls)
            device.release_holds.assert_not_awaited()
            assert await asyncio.to_thread(cli.main, ["mode", "confirm-observe"]) == 1
            assert "mode set observe" in capsys.readouterr().out
        assert services.call_count == 1
        assert [row[1] for row in rows(settings.db_path)] == (
            ["authority_fault"] if status == 200 else []
        )
    finally:
        execution_context().authority = prior


@respx.mock
async def test_failed_authority_save_never_grants_protect(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    settings = settings_at(tmp_path)
    store = AuthorityStore(settings)
    store.save(store.state.model_copy(update={"committed_mode": "observe"}))
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    monkeypatch.setattr("ha_spark.energy.scheduler.check_preconditions",
                        AsyncMock(return_value=PreconditionReport()))
    prior = execution_context().authority
    try:
        async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, device, _):
            store = state.executor.authority
            epoch = store.state.epoch

            def fail(*args):
                raise OSError("not logged")

            durable_write = authority._durable_write
            monkeypatch.setattr(authority, "_durable_write", fail)
            reply = await state.executor.submit_mode("protect", epoch)
            assert reply.error == "authority persistence failed"
            assert store.state.committed_mode == "observe"
            assert store.state.epoch == epoch
            assert store.save_failed
            assert store.state.transition is None
            device.release_holds.assert_not_awaited()
            await asyncio.wait_for(state.activity._queue.join(), 10)
            assert all(row[1] == "authority_fault" for row in rows(settings.db_path))
            monkeypatch.setattr(authority, "_durable_write", durable_write)
            await wait_for(lambda: store.state.committed_mode == "protect", "mode save retry")
            await asyncio.wait_for(state.activity._queue.join(), 10)
        saved = [row for row in rows(settings.db_path) if row[1] != "authority_fault"]
        assert len(saved) == 1
        assert json.loads(saved[0][-1]) == {
            "from": "observe", "to": "protect", "requester": "cli", "seen": False,
        }
    finally:
        execution_context().authority = prior


@respx.mock
async def test_transition_waits_for_inflight_bus_action(tmp_path, monkeypatch):
    from ha_spark.devices.execution import Ownership

    settings = settings_at(tmp_path)
    store = AuthorityStore(settings)
    store.save(store.state.model_copy(update={"committed_mode": "protect"}))
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    context = execution_context()
    prior = context.authority
    try:
        async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, device, _):
            device.release_holds.return_value = []
            epoch = state.executor.authority.state.epoch
            bus = context.coordinator_for(settings.devices[0], settings)
            transition_requested = asyncio.Event()
            original_transition = bus.transition

            @asynccontextmanager
            async def tracked_transition():
                transition_requested.set()
                async with original_transition():
                    yield

            monkeypatch.setattr(bus, "transition", tracked_transition)
            async with bus.action(
                context.gate, Ownership.PROTECTION, settings.devices[0], settings,
            ):
                request = asyncio.create_task(state.executor.submit_mode("observe", epoch))
                await await_result(transition_requested.wait(), "mode request waiting for bus")
                assert not request.done()
                assert state.executor.authority.state.epoch == epoch
                device.release_holds.assert_not_awaited()
            reply = await await_result(request, "Observe request after bus action released")
            assert reply.error is None
            assert reply.authority["epoch"] == epoch + 1
    finally:
        context.authority = prior


@respx.mock
async def test_restart_resumes_stored_observe_handover(tmp_path, monkeypatch):


    settings = settings_at(tmp_path)
    store = AuthorityStore(settings)
    store.save(store.state.model_copy(update={
        "committed_mode": "protect", "holds": (_hold(settings),),
        "transition": Transition(target="observe", started_at=datetime.now(UTC),
                                 steps=("release_holds", "commit_observe")),
    }))
    epoch = store.state.epoch
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    prior = execution_context().authority
    try:
        async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, device, _):
            async def released():
                state.executor.authority.save_holds(())
                return [ActionLine("released", ActionOutcome.VERIFIED)]

            device.release_holds.side_effect = released
            await wait_for(lambda: state.executor.authority.state.transition is None,
                           "stored Observe handover resumed")
            result = state.executor.authority.state
            assert result.committed_mode == "observe"
            assert result.transition is None
            assert result.epoch >= epoch + 2
            device.release_holds.assert_awaited()
            await asyncio.wait_for(state.activity._queue.join(), 10)
        saved = rows(settings.db_path)
        assert len(saved) == 1
        assert json.loads(saved[0][-1]) == {
            "from": "protect", "to": "observe", "requester": "system", "seen": False,
        }
    finally:
        execution_context().authority = prior


@pytest.mark.parametrize("confirmed", [True, False])
@respx.mock
async def test_protect_completes_once_evaluated_and_any_hold_verified(
    tmp_path, monkeypatch, confirmed,
):
    from unittest.mock import AsyncMock

    settings = settings_at(tmp_path)
    store = AuthorityStore(settings)
    store.save(store.state.model_copy(update={"committed_mode": "observe"}))
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    monkeypatch.setattr("ha_spark.energy.scheduler.check_preconditions",
                        AsyncMock(return_value=PreconditionReport()))
    prior = execution_context().authority
    try:
        async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, device, _):
            async def evaluate(intent, now):
                # An owner-Off switch is left alone (unverified, not a failure); a hold
                # request that never read back is not a verified hold.
                if not confirmed:
                    state.executor.authority.save_holds(
                        (_hold(settings).model_copy(update={"confirmed": False}),)
                    )
                return [ActionLine("[SKIP] owner-Off switch left as-is", ActionOutcome.UNVERIFIED)]

            device.reconcile_holds.side_effect = evaluate
            current = state.executor.authority.state
            reply = await submit_socket(
                settings, "mode", target="protect", expected_epoch=current.epoch,
            )
            assert reply.error is None
            await wait_for(lambda: state.executor.authority.state.transition is None
                           or state.executor.authority.state.transition.failing_actions,
                           "Protect evaluation completed or failure recorded")
            current = state.executor.authority.state
            assert (current.transition is None) is confirmed
    finally:
        execution_context().authority = prior


@respx.mock
async def test_observe_never_commits_while_a_hold_of_ours_remains(tmp_path, monkeypatch):
    settings = settings_at(tmp_path)
    store = AuthorityStore(settings)
    store.save(store.state.model_copy(update={
        "committed_mode": "protect", "holds": (_hold(settings),),
    }))
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    prior = execution_context().authority
    try:
        async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, device, _):
            # The driven inverter holds nothing of ours (another one does): empty result.
            device.release_holds.return_value = []
            current = state.executor.authority.state
            reply = await state.executor.submit_mode("observe", current.epoch)
            assert reply.error is None
            await wait_for(lambda: state.executor.authority.state.transition
                           and state.executor.authority.state.transition.failing_actions,
                           "unreleased hold failure recorded")
            current = state.executor.authority.state
            assert current.committed_mode == "protect"
            assert "[FAILED] hold records remain unreleased" in current.transition.failing_actions
    finally:
        execution_context().authority = prior


@pytest.mark.parametrize("surface", ["ingress", "cli"])
@respx.mock
async def test_owner_happy_path_reaches_the_daemon_store(tmp_path, monkeypatch, caplog, surface):
    from unittest.mock import AsyncMock

    import httpx

    from ha_spark.api.server import build_app

    settings = settings_at(tmp_path)
    store = AuthorityStore(settings)
    store.save(store.state.model_copy(update={"committed_mode": "observe"}))
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    monkeypatch.setattr("ha_spark.energy.scheduler.check_preconditions",
                        AsyncMock(return_value=PreconditionReport()))
    monkeypatch.setattr(cli, "load_settings", lambda **kwargs: settings)
    prior = execution_context().authority
    caplog.set_level("INFO")
    try:
        async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, _, _):
            before = state.executor.authority.state.epoch
            if surface == "ingress":
                app = build_app(state, ingress_peer="proxy")
                transport = httpx.ASGITransport(app=app, client=("proxy", 1))
                async with httpx.AsyncClient(transport=transport, base_url="http://l") as client:
                    response = await client.post(
                        "/api/mode", json={"target": "protect", "expected_epoch": before},
                        headers={"X-Remote-User-Id": "owner_1", "X-HA-Spark-Request": "mode"},
                    )
                assert response.status_code == 200
                assert response.json()["mode"] == "protect"
            else:
                assert await asyncio.to_thread(cli.main, ["mode", "set", "protect"]) == 0
            stored = state.executor.authority.state
            assert stored.committed_mode == "protect"
            assert stored.epoch == before + 1
            requester = "owner_1" if surface == "ingress" else "cli"
            assert (f"requester={requester} old=observe target=protect epoch={before + 1}"
                    in caplog.text)
    finally:
        execution_context().authority = prior


@respx.mock
async def test_restart_resumes_a_stored_protect_evaluation(tmp_path, monkeypatch):
    settings = settings_at(tmp_path)
    store = AuthorityStore(settings)
    store.save(store.state.model_copy(update={
        "committed_mode": "protect",
        "transition": Transition(target="protect", started_at=datetime.now(UTC),
                                 steps=("evaluate_protection",)),
    }))
    epoch = store.state.epoch
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    prior = execution_context().authority
    try:
        async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, device, _):
            await wait_for(lambda: state.executor.authority.state.transition is None,
                           "stored Protect evaluation resumed")
            result = state.executor.authority.state
            assert result.transition is None
            assert result.committed_mode == "protect"
            assert result.epoch == epoch + 1  # the new process's bump
            device.reconcile_holds.assert_awaited()
    finally:
        execution_context().authority = prior


@pytest.mark.parametrize("with_epoch", [True, False])
@pytest.mark.parametrize("target", ["observe", "protect", "optimise"])
@respx.mock
async def test_retired_site_without_snapshot_refuses_mode_as_authority_unknown(
    tmp_path, monkeypatch, target, with_epoch,
):
    """#653 gap: with no live v4 snapshot the add-on store never takes a mode request."""
    from unittest.mock import AsyncMock

    from ha_spark.authority import resolve_data_dir, retirement_status

    settings = settings_at(tmp_path)
    store = AuthorityStore(settings)
    store.save(store.state.model_copy(update={"committed_mode": "observe"}))
    assert store.handover("pending_integration") == "retired"
    assert retirement_status(settings) == "retired"
    epoch = store.state.epoch if store.state is not None else 1
    directory = resolve_data_dir(settings)
    files = {name: (directory / name).read_bytes()
             for name in ("authority.json", "authority.marker.json")}
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    preconditions = AsyncMock(return_value=PreconditionReport())
    monkeypatch.setattr("ha_spark.energy.scheduler.check_preconditions", preconditions)
    prior = execution_context().authority
    try:
        async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, device, _):
            reply = await submit_socket(
                settings, "mode", target=target,
                expected_epoch=epoch if with_epoch else None,
            )
            assert reply.error == "authority_unknown"
            assert reply.authority is None
            preconditions.assert_not_awaited()
            device.release_holds.assert_not_called()
    finally:
        execution_context().authority = prior
    assert {name: (directory / name).read_bytes() for name in files} == files
    assert retirement_status(settings) == "retired"


_RELEASE_SKIP = "[SKIP] release holds: this inverter has no stop_discharge capability"
_HOLD_FAILURE = "[FAILED] hold records remain unreleased"


def _handover_lines(caplog, *prefixes):
    return [
        (record.getMessage(), legacy_action_line(record.msg).outcome)
        for record in caplog.records
        if record.name == scheduler.__name__ and record.getMessage().startswith(prefixes)
    ]


@pytest.mark.parametrize("record", ["absent", "former_driver", "matching"])
@respx.mock
async def test_observe_handover_checks_hold_records_and_release_capability(
    tmp_path, monkeypatch, caplog, record,
):
    settings = settings_at(tmp_path, inverter="alphaess")
    store = AuthorityStore(settings)
    hold = _hold(settings)
    if record == "former_driver":
        hold = hold.model_copy(update={
            "device": hold.device.model_copy(update={"driver": "solis"}),
        })
    holds = () if record == "absent" else (hold,)
    store.save(store.state.model_copy(update={"committed_mode": "protect", "holds": holds}))
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    notices = respx.post("http://ha.test/api/services/persistent_notification/create").respond(200)
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    caplog.set_level("INFO")

    async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, device, _):
        store = state.executor.authority
        incapable = SimpleNamespace(
            capabilities=frozenset({Capability.EXPORT_WINDOW}),
            release_holds=AsyncMock(side_effect=AssertionError("unadvertised release_holds")),
            reconcile_holds=device.reconcile_holds,
        )
        lookups = []

        def factory(*args):
            if store.state.transition is not None:
                lookups.append(store.state.transition.steps[0])
                return incapable
            return device

        monkeypatch.setattr(scheduler, "inverter_device", factory)
        epoch = store.state.epoch
        notice_count = notices.call_count
        reply = await submit_socket(settings, "mode", target="observe", expected_epoch=epoch)
        assert reply.error is None
        if record == "matching":
            await wait_for(lambda: store.state.transition
                           and store.state.transition.failing_actions, "hold release failure")
            assert store.state.committed_mode == "protect"
            assert store.state.epoch == epoch + 1
            assert store.state.transition.steps == ("release_holds", "commit_observe")
            assert store.state.transition.failing_actions == (_HOLD_FAILURE,)
            assert [h.device for h in store.state.holds] == [hold.device]
            assert lookups and set(lookups) == {"release_holds"}
            assert _handover_lines(caplog, _RELEASE_SKIP, _HOLD_FAILURE)[:2] == [
                (_RELEASE_SKIP, ActionOutcome.UNSUPPORTED), (_HOLD_FAILURE, ActionOutcome.FAILED),
            ]
        else:
            await wait_for(lambda: store.state.committed_mode == "observe", "Observe committed")
            assert store.state.epoch == epoch + 2
            assert store.state.transition is None
            assert store.state.holds == ()
            assert lookups == []
            assert _handover_lines(caplog, "[SKIP] release holds", "[FAILED]") == []
        incapable.release_holds.assert_not_called()
        titles = [json.loads(c.request.content)["title"] for c in notices.calls[notice_count:]]
        assert titles == (["ha-spark hold dropped"] if record == "former_driver" else [])


_CHARGING_FAILURE = "[FAILED] charging handover not verified"
_CANCEL_SKIP = "[SKIP] cancel automatic export: this inverter has no export_window capability"
_FALLBACK_SKIP = (
    "[SKIP] write fallback charging schedule: this inverter has no fallback_schedule capability"
)


@pytest.mark.parametrize("target", ["observe", "protect"])
@pytest.mark.parametrize("record", ["absent", "present", "unreadable"])
@pytest.mark.parametrize("resume", [False, True], ids=["request", "resume-fallback"])
@respx.mock
async def test_optimise_handover_skips_unsupported_charging_only_without_export_record(
    tmp_path, monkeypatch, caplog, target, record, resume,
):
    settings = settings_at(tmp_path, inverter="alphaess")
    export = ExportEventStore(settings.db_path)
    export_path = Path(f"{settings.db_path}.solis-export.json")
    if record == "present":
        async with export:
            await export.save("export-event", datetime.now(UTC))
    elif record == "unreadable":
        await asyncio.to_thread(export_path.write_bytes, b"not valid JSON")
    original = await asyncio.to_thread(export_path.read_bytes) if export.exists else None
    load = AsyncMock(side_effect=AssertionError("must not load the export record"))
    clear = AsyncMock(side_effect=AssertionError("must not clear the export record"))
    monkeypatch.setattr(scheduler, "ExportEventStore", lambda path: SimpleNamespace(
        exists=ExportEventStore(path).exists, load=load, clear=clear,
    ))
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    notices = respx.post("http://ha.test/api/services/persistent_notification/create").respond(200)
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    caplog.set_level("INFO")

    async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, device, _):
        store = state.executor.authority
        incapable = SimpleNamespace(
            capabilities=frozenset({Capability.STOP_DISCHARGE}),
            cancel_export=AsyncMock(side_effect=AssertionError("unadvertised cancel_export")),
            write_fallback=AsyncMock(side_effect=AssertionError("unadvertised write_fallback")),
            release_holds=device.release_holds,
            reconcile_holds=device.reconcile_holds,
        )
        monkeypatch.setattr(scheduler, "inverter_device", lambda *args: (
            incapable if store.state.transition else device
        ))
        fallback = FallbackState(active=True, causes=("soc_integrity",))
        store.save(store.state.model_copy(update={"fallback": fallback}))
        epoch = store.state.epoch
        notice_count = notices.call_count
        steps = ("write_fallback",) if resume else ("cancel_export", "write_fallback")
        if target == "observe":
            steps += ("release_holds", "commit_observe")
        if resume:
            store.save(store.state.model_copy(update={"transition": Transition(
                target=target, started_at=datetime.now(UTC), steps=steps,
            )}))
        else:
            reply = await submit_socket(settings, "mode", target=target, expected_epoch=epoch)
            assert reply.error is None
            epoch += 1  # Transition accepted before the first step runs.
        if original is None:
            await wait_for(lambda: notices.call_count > notice_count or (
                store.state.transition and store.state.transition.failing_actions
            ), "handover finished or failed")
            assert store.state.transition is None
            assert store.state.committed_mode == target
            assert store.state.epoch == epoch + 1
            assert store.state.fallback == FallbackState()
            expected = [(_FALLBACK_SKIP, ActionOutcome.UNSUPPORTED)]
            if not resume:
                expected.insert(0, (_CANCEL_SKIP, ActionOutcome.UNSUPPORTED))
            assert _handover_lines(caplog, _CANCEL_SKIP, _FALLBACK_SKIP, "[FAILED]") == expected
            assert not export.exists
            titles = [json.loads(c.request.content)["title"] for c in notices.calls[notice_count:]]
            assert titles == ["ha-spark fallback left"]
        else:
            await wait_for(lambda: store.state.transition
                           and store.state.transition.failing_actions, "charging failure recorded")
            assert store.state.transition.steps == steps
            assert store.state.transition.failing_actions == (_CHARGING_FAILURE,)
            assert store.state.committed_mode == "optimise"
            assert store.state.epoch == epoch
            assert store.state.fallback == fallback
            assert _handover_lines(caplog, _CANCEL_SKIP, _FALLBACK_SKIP, "[FAILED]")[:2] == [
                (_FALLBACK_SKIP if resume else _CANCEL_SKIP, ActionOutcome.UNSUPPORTED),
                (_CHARGING_FAILURE, ActionOutcome.FAILED),
            ]
            assert "export record" in caplog.text
            assert await asyncio.to_thread(export_path.read_bytes) == original
            assert notices.call_count == notice_count
        incapable.cancel_export.assert_not_called()
        incapable.write_fallback.assert_not_called()
        incapable.release_holds.assert_not_called()
        load.assert_not_called()
        clear.assert_not_called()


@pytest.mark.parametrize("step,capability,result", [
    (step, flag, result)
    for step, flag in (
        ("release_holds", Capability.STOP_DISCHARGE),
        ("cancel_export", Capability.EXPORT_WINDOW),
        ("write_fallback", Capability.FALLBACK_SCHEDULE),
    )
    for result in ("unsupported", "mixed", "empty")
    if step != "release_holds" or result != "empty"
])
@respx.mock
async def test_handover_requires_verification_from_called_operation(
    tmp_path, monkeypatch, caplog, step, capability, result,
):
    settings = settings_at(tmp_path)
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    caplog.set_level("INFO")
    declined = unsupported(f"test operation: no {capability.value} capability")
    verified = ActionLine("[APPLIED] test operation", ActionOutcome.VERIFIED)
    lines = {"unsupported": [declined], "mixed": [verified, declined], "empty": []}[result]
    expected_failure = str(declined) if lines else _CHARGING_FAILURE

    async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, device, _):
        store = state.executor.authority
        is_release = step == "release_holds"
        steps = (step, "commit_observe" if is_release else "write_fallback")
        if step == "write_fallback":
            steps = (step,)

        spy = SimpleNamespace(capabilities=frozenset({capability}),
                              reconcile_holds=device.reconcile_holds)
        for op in ("release_holds", "cancel_export", "write_fallback"):
            method = (AsyncMock(return_value=lines) if op == step else
                      AsyncMock(side_effect=AssertionError(f"unadvertised {op}")))
            setattr(spy, op, method)
        monkeypatch.setattr(scheduler, "inverter_device", lambda *args: (
            spy if store.state.transition else device
        ))
        epoch = store.state.epoch
        store.save(store.state.model_copy(update={
            "transition": Transition(target="observe" if is_release else "protect",
                                     started_at=datetime.now(UTC), steps=steps),
            "holds": (_hold(settings),) if is_release else (),
        }))
        await wait_for(lambda: store.state.transition and store.state.transition.failing_actions,
                       "unverified call recorded")
        assert store.state.transition.steps == steps
        failures = (expected_failure, _HOLD_FAILURE) if is_release else (expected_failure,)
        assert store.state.transition.failing_actions == failures
        assert store.state.committed_mode == "optimise"
        assert store.state.epoch == epoch
        getattr(spy, step).assert_awaited_with()
        expected = [(str(line), line.outcome) for line in lines] or [
            (_CHARGING_FAILURE, ActionOutcome.FAILED),
        ]
        if is_release:
            expected.append((_HOLD_FAILURE, ActionOutcome.FAILED))
        logged = _handover_lines(caplog, "[APPLIED] test operation", str(declined), "[FAILED]")
        assert logged[:len(expected)] == expected


@pytest.mark.usefixtures("legacy_solis_hub")
@respx.mock
async def test_solis_handover_preserves_ordered_verdicts_writes_and_notices(
    tmp_path, monkeypatch, caplog,
):
    from ha_spark.devices.inverters.solis import SolisDevice
    from tests.test_handover_release import _resident_export
    from tests.test_solis_power_switch import _SWITCH, FakeRest

    settings = settings_at(tmp_path, inverter_power_switch_entity=_SWITCH,
                           solis_fallback_current_a=20, notify_service="test")
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    notices = respx.post("http://ha.test/api/services/notify/test").respond(200, json=[])
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    monkeypatch.setattr("ha_spark.devices.inverters.solis._READ_BACK_DELAY_SECONDS", 0)
    caplog.set_level("INFO")

    async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, device, _):
        store = state.executor.authority
        store.save(store.state.model_copy(update={
            "holds": (_hold(settings),),
            "fallback": FallbackState(active=True, causes=("soc_integrity",)),
        }))
        rest = FakeRest(switch="Off")
        _resident_export(rest)
        rest.states["sensor.solis_control_timed_charge_current"] = "40"
        solis = SolisDevice(settings.devices[0], settings, rest)
        export = ExportEventStore(settings.db_path)
        async with export:
            await export.save(
                "export|2026-10-21T17:00+00:00|2026-10-21T18:00+00:00", datetime.now(UTC),
            )
        calls = []

        def track(operation):
            async def run():
                current = store.state
                calls.append((operation.__name__, current.transition.steps,
                              current.epoch, current.transition.failing_actions))
                return await operation()
            return run

        for op in ("cancel_export", "write_fallback", "release_holds"):
            monkeypatch.setattr(solis, op, track(getattr(solis, op)))
        monkeypatch.setattr(scheduler, "inverter_device", lambda *args: (
            solis if store.state.transition else device
        ))
        caplog.clear()
        epoch = store.state.epoch
        notice_count = notices.call_count
        reply = await submit_socket(settings, "mode", target="observe", expected_epoch=epoch)
        assert reply.error is None
        await wait_for(lambda: notices.call_count > notice_count or (
            store.state.transition and store.state.transition.failing_actions
        ), "Solis handover finished or failed")
        assert store.state.committed_mode == "observe"
        assert store.state.transition is None
        assert store.state.epoch == epoch + 2
        assert store.state.holds == ()
        assert store.state.fallback == FallbackState()
        steps = ("cancel_export", "write_fallback", "release_holds", "commit_observe")
        assert calls == [(step, steps[i:], epoch + 1, ()) for i, step in enumerate(steps[:-1])]
        assert not export.exists
        verified = ActionOutcome.VERIFIED
        unchanged = ActionOutcome.UNCHANGED_VERIFIED
        assert _handover_lines(caplog, "[APPLIED]", "[SKIP]", "[FAILED]") == [
            ("[APPLIED] clear timed export window (cancel automatic export)", verified),
            ("[SKIP] slot 2 already zeroed", unchanged),
            ("[SKIP] slot 3 already zeroed", unchanged),
            ("[APPLIED] deactivate timed slot 1 window", verified),
            ("[APPLIED] set timed charge current to 20 A for configured window 23:30-05:30",
             verified),
            ("[APPLIED] set charge window 23:30-05:30 for the 6.0 h window", verified),
            ("[SKIP] slot 2 already zeroed", unchanged),
            ("[SKIP] slot 3 already zeroed", unchanged),
            ("[APPLIED] Solis fallback at 20 A in 23:30-05:30 as the owner's schedule "
             "read-back verified", verified),
            ("[APPLIED] release ha-spark's hold: set inverter power switch to On", verified),
        ]
        assert [(data["address"], data["value"]) for domain, _, data in rest.calls
                if domain == "modbus"] == [
            (43143, [23, 30, 5, 30, 0, 0, 0, 0]),  # Cancel export, preserve charging.
            (43143, [0] * 8),                     # Deactivate before changing current.
            (43141, 200),                         # Explicit 20 A, in tenths of an amp.
            (43143, [23, 30, 5, 30, 0, 0, 0, 0]),  # Charge-only fallback schedule.
        ]
        assert rest.calls[-1] == ("select", "select_option", {"entity_id": _SWITCH, "option": "On"})
        assert [data["title"] for domain, _, data in rest.calls if domain == "notify"] == [
            "Axle export cleanup verified",
        ]
        titles = [json.loads(c.request.content)["title"] for c in notices.calls[notice_count:]]
        assert titles == ["ha-spark fallback left"]
