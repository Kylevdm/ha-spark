"""The uncleared export window repair and the skipped fallback schedule notice (#1033)."""

from collections.abc import Mapping
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.ha_spark.authority_store import ExportRecord
from custom_components.ha_spark.commands import IntentResult
from custom_components.ha_spark.coordinator import SparkCoordinator
from custom_components.ha_spark.topology import Inverter
from custom_components.ha_spark.transitions import TransitionRequest
from tests_ha.fake_solis import FakeSolisDevice, WriteFault
from tests_ha.test_native_export import (
    allow_export,
    apply_command,
    block_writes,
    command,
    window_intent,
)
from tests_ha.test_native_export_interplay import (
    FALLBACK,
    NOW,
    ZONE,
    armed_window,
    full_soc,
    ready,
    restart,
)
from tests_ha.test_native_write import hass_config_dir, hass_storage  # noqa: F401
from tests_ha.test_native_write import writer as current_writer

writer = current_writer
END = NOW + timedelta(hours=3)
ARMED = [0, 0, 0, 0, 14, 0, 15, 0]


@pytest.fixture(autouse=True)
def export_clock(freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to(NOW)


def export_issues(c: SparkCoordinator) -> list[ir.IssueEntry]:
    return [issue for (domain, issue_id), issue in ir.async_get(c.hass).issues.items()
            if domain == "ha_spark" and issue_id.startswith("export_not_cleared_")
            and issue.active]


async def observe_with_record(c: SparkCoordinator) -> None:
    """Committed Observe with an armed record left behind; nothing there retries it."""
    state = c.authority.state
    assert state is not None
    assert await c.authority.async_save(state.model_copy(update={
        "committed_mode": "observe", "export_supervisions": ()}))


@pytest.mark.parametrize("started", [True, False])
async def test_the_tick_raises_the_repair_in_observe_and_writes_nothing(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory, started: bool,
) -> None:
    await armed_window(writer, native_transport, monkeypatch)
    await observe_with_record(writer)
    restored = await restart(writer)
    assert export_issues(restored) == []
    restored.control.startup_complete = started  # an unfinished startup must not hide it
    native_transport.traffic.clear()
    for _ in range(2):
        freezer.tick(timedelta(seconds=31))
        async_fire_time_changed(restored.hass)
        await restored.hass.async_block_till_done(wait_background_tasks=True)
        [issue] = export_issues(restored)
    assert issue.translation_key == "export_not_cleared" and not issue.is_fixable
    assert issue.translation_placeholders == {
        "inverter": "inv1", "start": "14:00", "end": "15:00", "date": "2026-11-02"}
    assert [t for t in native_transport.traffic if t.op == "write"] == []
    state = restored.authority.state
    assert state is not None and state.export_records[-1].state != "cleared"


async def test_the_repair_shows_while_the_inverter_is_unreachable_and_closes_on_a_verified_clear(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await armed_window(writer, native_transport, monkeypatch)
    ready(writer)
    # A live record is not a clear owed.
    await writer.writes.async_check_export_repairs(NOW)
    assert export_issues(writer) == []
    native_transport.connected = False
    native_transport.traffic.clear()
    await writer.async_retry_export_records(END)
    await writer.writes.async_check_export_repairs(END)
    assert len(export_issues(writer)) == 1
    assert [t for t in native_transport.traffic if t.op == "write"] == []
    # Reachable again, but the clear doesn't read back: the repair stays.
    native_transport.connected = True
    await writer.native.async_check_connections()
    native_transport.inject_write_fault(WriteFault("silent_noop"), address=43143)
    await writer.async_retry_export_records(END)
    # Straight after the failed clear: nothing here raises the repair again.
    assert len(export_issues(writer)) == 1
    native_transport.advance(1)
    await writer.async_retry_export_records(END)
    state = writer.authority.state
    assert state is not None and state.export_records[-1].cleanup_verified
    assert export_issues(writer) == []
    await writer.writes.async_check_export_repairs(END)
    assert export_issues(writer) == []


async def test_a_zero_that_does_not_last_keeps_the_repair(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the existing five-read zero confirmation counts as cleared."""
    await armed_window(writer, native_transport, monkeypatch)
    ready(writer)
    await writer.writes.async_check_export_repairs(END)
    assert len(export_issues(writer)) == 1
    native_transport.set_holding(43143, [0] * 8)
    read = native_transport.read_holding
    reads = 0

    async def flicker(address: int, *args: Any, **kwargs: Any) -> Any:
        nonlocal reads
        reads += address == 43143
        # The window comes back during the repeated zero reads and stays.
        if reads == 4:
            native_transport.set_holding(43143, ARMED)
            native_transport.inject_write_fault(WriteFault("silent_noop"), address=43143)
        return await read(address, *args, **kwargs)

    monkeypatch.setattr(native_transport, "read_holding", AsyncMock(side_effect=flicker))
    await writer.async_retry_export_records(END)
    await writer.writes.async_check_export_repairs(END)
    state = writer.authority.state
    assert state is not None and state.export_records[-1].state != "cleared"
    assert len(export_issues(writer)) == 1


async def test_a_routine_cleanup_raises_no_repair(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await armed_window(writer, native_transport, monkeypatch)
    ready(writer)
    with patch.object(ir, "async_create_issue") as created:
        await writer.async_retry_export_records(END)
        await writer.writes.async_check_export_repairs(END)
    assert [call for call in created.call_args_list
            if call.kwargs.get("translation_key") == "export_not_cleared"] == []


async def test_a_new_verified_window_replaces_the_uncleared_one(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await armed_window(writer, native_transport, monkeypatch)
    ready(writer)
    state = writer.authority.state
    assert state is not None
    supervisions = state.export_supervisions
    # Stale (its supervision is gone), then armed again with an exact read-back.
    assert await writer.authority.async_save(state.model_copy(update={"export_supervisions": ()}))
    await writer.writes.async_check_export_repairs(NOW)
    assert len(export_issues(writer)) == 1
    state = writer.authority.state
    assert state is not None
    assert await writer.authority.async_save(state.model_copy(
        update={"export_supervisions": supervisions}))
    result = await writer._async_dispatch_command(apply_command(
        writer, [window_intent()], sequence=2))
    assert result.outcome in ("applied", "unchanged")
    await writer.writes.async_check_export_repairs(NOW)
    assert export_issues(writer) == []


@pytest.mark.parametrize("writer", [True], indirect=True)
async def test_one_repair_per_inverter(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allow_export(writer, monkeypatch, native_transport)
    ready(writer)
    assert (await writer._async_dispatch_command(
        command(writer, {"inv1": 1500.0, "inv2": 1500.0}))).outcome == "applied"
    await writer._async_dispatch_command(apply_command(writer, [window_intent()], sequence=2))
    state = writer.authority.state
    assert state is not None
    [record] = state.export_records
    other = ExportRecord.model_validate({**record.model_dump(), "inverter_id": "inv2"})
    assert await writer.authority.async_save(state.model_copy(
        update={"export_records": (record, other)}))
    for _ in range(2):
        await writer.writes.async_check_export_repairs(END)
        placeholders = [issue.translation_placeholders or {} for issue in export_issues(writer)]
        assert sorted(item["inverter"] for item in placeholders) == ["inv1", "inv2"]
    state = writer.authority.state
    assert state is not None
    assert await writer.authority.async_save(state.model_copy(update={"export_records": (
        record.model_copy(update={"state": "cleared", "cleanup_verified": True}), other)}))
    await writer.writes.async_check_export_repairs(END)
    [issue] = export_issues(writer)
    assert (issue.translation_placeholders or {})["inverter"] == "inv2"


async def test_an_authority_reset_keeps_the_repair_until_a_zero_is_confirmed(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reset store has forgotten the record, but the window may still be in the inverter."""
    await armed_window(writer, native_transport, monkeypatch)
    ready(writer)
    await writer.writes.async_check_export_repairs(END)
    writer.authority.publish_save_failed()
    assert writer.authority.state is None
    await writer.writes.async_check_export_repairs(END)
    assert len(export_issues(writer)) == 1
    assert await writer.authority.async_confirm_observe()
    state = writer.authority.state
    assert state is not None and not state.export_records
    await writer.writes.async_check_export_repairs(END)
    assert len(export_issues(writer)) == 1
    assert await writer.authority.async_save(state.model_copy(
        update={"committed_mode": "optimise"}))
    none = {"kind": "export", "inverter_id": "inv1", "request": "none"}
    # A failed clear with no record to judge: the repair must stay open, with no tick to raise it.
    native_transport.inject_write_fault(WriteFault("silent_noop"), address=43143)
    result = await writer._async_dispatch_command(apply_command(writer, [none], sequence=2))
    assert result.intents[0].outcome != "applied"
    assert len(export_issues(writer)) == 1
    native_transport.advance(1)
    native_transport.traffic.clear()
    result = await writer._async_dispatch_command(apply_command(writer, [none], sequence=3))
    assert result.intents[0].outcome == "applied"
    assert block_writes(native_transport) == [(0,) * 8]
    assert export_issues(writer) == []


# --- a move to Observe that skips the fallback schedule ----------------------

async def leave_optimise(c: SparkCoordinator, target: str) -> list[Mapping[str, Any]]:
    with patch("custom_components.ha_spark.notify_target.async_notice") as notice:
        await c.control.async_request(
            TransitionRequest(target=target), now=NOW, zone=ZONE)  # type: ignore[arg-type]
    return [call.kwargs for call in notice.call_args_list
            if call.kwargs["notification_id"] == "ha_spark_fallback_skipped"]


async def test_observe_without_a_schedule_completes_and_says_why(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await armed_window(writer, native_transport, monkeypatch)
    full_soc(writer, monkeypatch)
    ready(writer)
    [notice] = await leave_optimise(writer, "observe")
    assert "fallback_not_configured" in notice["message"]
    state = writer.authority.state
    assert state is not None
    assert state.committed_mode == "observe" and state.transition is None


async def test_observe_with_a_refused_schedule_completes_and_names_the_refusal(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await armed_window(writer, native_transport, monkeypatch)
    full_soc(writer, monkeypatch)
    ready(writer)
    writer.hass.config_entries.async_update_entry(writer.entry, options={
        **writer.entry.options, "fallback": FALLBACK})
    native_transport.set_input(33132, [0])  # the inverter doesn't permit grid charging
    [notice] = await leave_optimise(writer, "observe")
    assert "inv1: grid_charge_not_permitted" in notice["message"]
    state = writer.authority.state
    assert state is not None
    assert state.committed_mode == "observe" and state.transition is None


@pytest.mark.parametrize(("target", "outcome"), [
    ("observe", "applied"), ("observe", "failed"), ("protect", "refused"),
])
async def test_only_a_skip_into_observe_sends_the_notice(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, target: str, outcome: str,
) -> None:
    await armed_window(writer, native_transport, monkeypatch)
    full_soc(writer, monkeypatch)
    ready(writer)
    writer.hass.config_entries.async_update_entry(writer.entry, options={
        **writer.entry.options, "fallback": FALLBACK})

    async def apply_one(inverter: Inverter, schedule: object, epoch: int) -> IntentResult:
        return IntentResult(outcome=outcome)  # type: ignore[arg-type]

    monkeypatch.setattr(writer.fallback, "_apply_one", apply_one)
    assert await leave_optimise(writer, target) == []
    state = writer.authority.state
    assert state is not None
    # A failed write still blocks the move, and so does any refusal into Protect.
    assert (state.transition is None) is (outcome == "applied")
