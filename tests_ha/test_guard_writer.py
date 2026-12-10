"""Native guard ceilings use local authority and verified current writes, never slots."""
import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.ha_spark import native_write
from custom_components.ha_spark.commands import ChargeCurrentLimit, IntentResult
from custom_components.ha_spark.coordinator import SparkCoordinator
from custom_components.ha_spark.guard_loop import SupplyGuardLoop
from custom_components.ha_spark.solis_frames import Reading
from custom_components.ha_spark.transitions import TransitionRequest
from tests_ha import test_native_device
from tests_ha.fake_solis import FakeSolisDevice, WriteFault
from tests_ha.test_native_write import hass_config_dir, hass_storage  # noqa: F401
from tests_ha.test_native_write import writer as writer_fixture
from tests_ha.test_ownership import peer_body
from tests_ha.test_polling import URL
from tests_ha.test_topology_flow import STORED_TOPOLOGY

writer = writer_fixture


@pytest.fixture
async def guarded(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
    native_transport: FakeSolisDevice, monkeypatch: pytest.MonkeyPatch,
    freezer: FrozenDateTimeFactory, request: pytest.FixtureRequest,
) -> SparkCoordinator:
    freezer.move_to("2026-10-29T12:00:00Z")
    topology = deepcopy(STORED_TOPOLOGY)
    topology["connections"][0]["grid_power_entity"] = "sensor.grid"
    param = getattr(request, "param", 0.949)
    two_connections = param == "two_connections"
    topology["banks"][0]["one_way_charge_efficiency"] = 0.949 if two_connections else param
    if two_connections:
        topology["connections"].append({
            **topology["connections"][0], "id": "grid2", "grid_power_entity": "sensor.grid2",
        })
        topology["banks"].append({**topology["banks"][0], "id": "bank2", "connection_id": "grid2"})
        topology["inverters"].append({
            **topology["inverters"][0], "id": "inv2", "bank_id": "bank2",
            "transport": "native", "gateway_host": "gateway.invalid", "gateway_unit_id": 2,
        })
    monkeypatch.setattr(test_native_device, "STORED_TOPOLOGY", topology)

    async def sleep(seconds: float) -> None:
        pass

    monkeypatch.setattr(native_write, "verify_sleep", sleep)
    entry_factory = MockConfigEntry

    def with_second_claim(**kwargs: Any) -> MockConfigEntry:
        claims = kwargs["options"]["gateway_claims"]
        claims.append({**claims[0], "unit_id": 2})
        return entry_factory(**kwargs)

    with monkeypatch.context() as setup:
        if two_connections:
            setup.setattr(test_native_device, "MockConfigEntry", with_second_claim)
        entry = await test_native_device.native_entry(hass, aioclient_mock)
    coordinator: SparkCoordinator = entry.runtime_data
    state = coordinator.authority.state
    assert state is not None
    assert await coordinator.authority.async_save(state.model_copy(update={
        "committed_mode": "optimise",
    }))
    monkeypatch.setattr(coordinator.soc, "increases_allowed", lambda bank: True)
    native_transport.set_input(33132, [32])
    native_transport.set_holding(43141, [400])
    native_transport.traffic.clear()
    return coordinator


async def report(coordinator: SparkCoordinator, *, grid_w: float, inverter_w: int = 2000) -> None:
    """Feed successfully read native power and one fresh whole-site report."""
    guard = coordinator.guard
    assert guard is not None
    now = datetime.now(UTC)
    words = [0] * 21
    words[19:21] = [inverter_w >> 16, inverter_w & 0xFFFF]
    coordinator.native.readings["inv1"]["input_33132"] = Reading(now, tuple(words), 0)
    coordinator.hass.states.async_set("sensor.grid", str(grid_w), {"unit_of_measurement": "W"})
    await guard.async_evaluate({"sensor.grid": (grid_w, now)})
    # Finish the change-triggered heartbeat before advancing the frozen clock;
    # otherwise a counted reply's verified authority save can overlap the next read.
    await coordinator.hass.async_block_till_done(wait_background_tasks=True)


async def cut(coordinator: SparkCoordinator, freezer: FrozenDateTimeFactory) -> None:
    guard = coordinator.guard
    assert guard is not None
    limit_w = guard.limits.connections[0].import_kw * 1000
    for _ in range(2):
        freezer.tick(timedelta(seconds=1))
        await report(coordinator, grid_w=limit_w + 1000)


@pytest.mark.parametrize("mode", ["protect", "optimise", "manual", "fallback"])
async def test_guard_current_only(
    guarded: SparkCoordinator, native_transport: FakeSolisDevice,
    freezer: FrozenDateTimeFactory, mode: str,
) -> None:
    state = guarded.authority.state
    guard = guarded.guard
    assert state is not None and guard is not None
    if mode == "manual":
        result = await guarded.control.async_request(TransitionRequest(target="manual"),
            now=datetime.now(UTC), zone=ZoneInfo("Europe/London"))
        assert result.refusal is None
    else:
        assert await guarded.authority.async_save(state.model_copy(update={
            "committed_mode": "protect" if mode == "protect" else "optimise",
            "fallback": state.fallback.model_copy(update={"active": mode == "fallback"}),
        }))
    await cut(guarded, freezer)
    assert native_transport.holding[43141] == 189  # 1 kW AC * .949 / 50 V, floored to tenths
    assert all(t.address == 43141 for t in native_transport.traffic if t.op == "write")
    assert guard.last_requested_a == ({"inv1": 40} if mode == "manual" else {})


async def test_guard_survives_addon_loss(
    guarded: SparkCoordinator, native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
) -> None:
    state = guarded.authority.state
    assert state is not None
    await guarded.authority.async_save(state.model_copy(update={"committed_mode": "protect"}))
    guarded.connected = False
    await cut(guarded, freezer)
    assert native_transport.holding[43141] == 189


@pytest.mark.parametrize("guarded", [1.0, 0.949, 0.8], indirect=True)
async def test_native_efficiency_units(
    guarded: SparkCoordinator, native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
) -> None:
    guard = guarded.guard
    assert guard is not None
    await cut(guarded, freezer)
    eta = guard.topology.banks[0].one_way_charge_efficiency
    amps = native_transport.holding[43141] / 10
    assert amps == int(1000 * eta / 50 * 10) / 10
    assert amps * 50 / eta <= 1000


@pytest.mark.parametrize("resident", [10, 40])
@pytest.mark.parametrize("manual", [False, True])
async def test_same_epoch_replay_only_lowers_without_restore_target(
    guarded: SparkCoordinator, native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
    resident: int, manual: bool,
) -> None:
    if manual:
        await guarded.control.async_request(TransitionRequest(target="manual"),
            now=datetime.now(UTC), zone=ZoneInfo("Europe/London"))
    await cut(guarded, freezer)
    previous = guarded.guard
    assert previous is not None and previous.limiting
    await previous.async_stop()
    native_transport.set_holding(43141, [resident * 10])
    native_transport.traffic.clear()
    guard = SupplyGuardLoop(guarded.hass, guarded.entry, guarded, previous.topology)
    guarded.guard = guard
    await guard.async_start()
    await report(guarded, grid_w=1000)
    # The replayed ceiling lands at 18.8 or 18.9 A depending on heartbeat timing;
    # the property is that the replay only lowers.
    if resident == 10:
        assert native_transport.holding[43141] == 100
    else:
        assert native_transport.holding[43141] in (188, 189)
    assert not guard.last_requested_a
    # Five minutes of fresh headroom cannot restore without a NEW request.
    for _ in range(11):
        freezer.tick(timedelta(seconds=30))
        await report(guarded, grid_w=1000)
    assert guard.limiting and not guard.last_requested_a
    assert all(t.address == 43141 for t in native_transport.traffic if t.op == "write")


@pytest.mark.parametrize("change", ["epoch", "connection", "limit", "membership"])
async def test_restart_drops_changed_cut(
    guarded: SparkCoordinator, native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
    change: str,
) -> None:
    await cut(guarded, freezer)
    previous = guarded.guard
    state = guarded.authority.state
    assert previous is not None and previous.limiting and state is not None
    await previous.async_stop()
    topology = previous.topology
    if change == "epoch":
        await guarded.authority.async_save(state.model_copy(update={"epoch": state.epoch + 1}))
    elif change == "membership":
        topology = topology.model_copy(update={"inverters": ()})
    else:
        connection = topology.connections[0].model_copy(update={
            "grid_power_entity": "sensor.other"} if change == "connection" else {
                "import_limit_a": 10})
        topology = topology.model_copy(update={"connections": (connection,)})
    native_transport.traffic.clear()
    guard = SupplyGuardLoop(guarded.hass, guarded.entry, guarded, topology)
    guarded.guard = guard
    await guard.async_start()
    assert not guard.limiting
    assert not [t for t in native_transport.traffic if t.op == "write"]


async def test_epoch_bump_keeps_live_ceiling(
    guarded: SparkCoordinator, native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
) -> None:
    """Only a restart drops an old-epoch cut; a live mode change keeps the ceiling."""
    guard = guarded.guard
    assert guard is not None
    await cut(guarded, freezer)
    state = guarded.authority.state
    assert state is not None
    assert await guarded.authority.async_save(state.model_copy(update={
        "committed_mode": "protect", "epoch": state.epoch + 1}))
    result = await guarded.writes.async_current(ChargeCurrentLimit(
        kind="charge_current_limit", inverter_id="inv1", current_a=40), epoch=state.epoch + 1)
    assert result.outcome == "refused"
    freezer.tick(timedelta(seconds=1))
    await report(guarded, grid_w=1000)
    assert guard.limiting
    assert native_transport.holding[43141] == 189


@pytest.mark.parametrize("owner_a", [12, 30])
async def test_manual_ceiling_tracks_owner_not_guard(
    guarded: SparkCoordinator, native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
    owner_a: int,
) -> None:
    guard = guarded.guard
    assert guard is not None
    await guarded.control.async_request(TransitionRequest(target="manual"),
        now=datetime.now(UTC), zone=ZoneInfo("Europe/London"))
    assert guard.last_requested_a == {"inv1": 40}
    await cut(guarded, freezer)
    assert guard.last_requested_a == {"inv1": 40}
    # A later native poll differing from our verified cut is an owner's latest edit.
    freezer.tick(timedelta(seconds=1))
    now = datetime.now(UTC)
    native_transport.set_holding(43141, [owner_a * 10])
    guarded.native.readings["inv1"]["holding_43141"] = Reading(
        now, (owner_a * 10,) + (0,) * 29, 0)
    await report(guarded, grid_w=1000)
    assert guard.last_requested_a == {"inv1": owner_a}
    assert native_transport.holding[43141] <= int(min(owner_a, 18.9) * 10)
    for _ in range(11):
        freezer.tick(timedelta(seconds=30))
        await report(guarded, grid_w=1000)
    assert native_transport.holding[43141] == owner_a * 10
    assert guard.last_requested_a == {"inv1": owner_a}


async def test_manual_ceiling_follows_fresh_resident_before_poll(
    guarded: SparkCoordinator, native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
) -> None:
    """An owner edit the poll cache hasn't seen yet still caps the restore."""
    guard = guarded.guard
    assert guard is not None
    await guarded.control.async_request(TransitionRequest(target="manual"),
        now=datetime.now(UTC), zone=ZoneInfo("Europe/London"))
    await cut(guarded, freezer)
    assert native_transport.holding[43141] == 189
    native_transport.set_holding(43141, [120])
    for _ in range(11):
        freezer.tick(timedelta(seconds=30))
        await report(guarded, grid_w=1000)
    assert guard.last_requested_a == {"inv1": 12}
    assert native_transport.holding[43141] == 120


async def test_manual_start_does_not_seed_a_cut_inverter(
    guarded: SparkCoordinator, native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
) -> None:
    guard = guarded.guard
    state = guarded.authority.state
    assert guard is not None and state is not None
    result = await guarded.writes.async_current(ChargeCurrentLimit(
        kind="charge_current_limit", inverter_id="inv1", current_a=40), epoch=state.epoch)
    assert result.outcome == "unchanged"
    assert guard.last_requested_a == {"inv1": 40}
    await cut(guarded, freezer)
    assert guard.limiting and native_transport.holding[43141] == 189

    decision = await guarded.control.async_request(TransitionRequest(target="manual"),
        now=datetime.now(UTC), zone=ZoneInfo("Europe/London"))
    assert decision.refusal is None
    assert not guard.last_requested_a
    for _ in range(11):
        freezer.tick(timedelta(seconds=30))
        await report(guarded, grid_w=1000)
    assert guard.limiting and native_transport.holding[43141] == 189


@pytest.mark.parametrize("session_stays_live", [False, True])
async def test_epoch_changes_while_manual_start_reads_residents(
    guarded: SparkCoordinator, native_transport: FakeSolisDevice, monkeypatch: pytest.MonkeyPatch,
    session_stays_live: bool,
) -> None:
    guard = guarded.guard
    state = guarded.authority.state
    assert guard is not None and state is not None
    result = await guarded.writes.async_current(ChargeCurrentLimit(
        kind="charge_current_limit", inverter_id="inv1", current_a=30), epoch=state.epoch)
    assert result.outcome == "applied"
    assert guard.last_requested_a == {"inv1": 30}
    native_transport.set_holding(43141, [250])
    read = guarded.writes.async_residents_locked

    async def read_with_epoch_change() -> dict[str, float]:
        residents = await read()
        current = guarded.authority.state
        assert current is not None and current.manual_session is not None
        assert await guarded.authority.async_save(current.model_copy(update={
            "epoch": current.epoch + 1,
            "manual_session": current.manual_session if session_stays_live else None,
        }))
        return residents

    monkeypatch.setattr(guarded.writes, "async_residents_locked", read_with_epoch_change)
    decision = await guarded.control.async_request(TransitionRequest(target="manual"),
        now=datetime.now(UTC), zone=ZoneInfo("Europe/London"))
    assert decision.refusal is None
    current = guarded.authority.state
    assert current is not None
    if session_stays_live:
        assert (guard._request_epoch, guard._manual_epoch) == (current.epoch, current.epoch)
        assert guard.last_requested_a == {"inv1": 25}
    else:
        assert guard._manual_epoch is None
        assert guard.last_requested_a == {"inv1": 30}


@pytest.fixture
def live_addon(guarded: SparkCoordinator, aioclient_mock: AiohttpClientMocker) -> None:
    """Answer each heartbeat with a current loop tick, so a long run keeps the add-on live."""
    guard = guarded.guard
    assert guard is not None
    body = peer_body(active="retired")
    body["legacy_overlay"] = {i.id: False for i in guard.topology.inverters}

    async def reply(method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        return AiohttpClientMockResponse(
            method, url, json=body | {"loop_tick": dt_util.utcnow().isoformat()})

    aioclient_mock.clear_requests()
    aioclient_mock.post(URL, side_effect=reply)


async def evaluate_once(
    coordinator: SparkCoordinator, *, grid_w: float, second_grid_w: float | None = None,
) -> None:
    """Drive one fresh report, mirrored into HA state so timer evaluations agree."""
    guard = coordinator.guard
    assert guard is not None
    now = datetime.now(UTC)
    readings: dict[str, tuple[float | None, datetime | None]] = {"sensor.grid": (grid_w, now)}
    if second_grid_w is not None:
        readings["sensor.grid2"] = (second_grid_w, now)
    for inv in guard.topology.inverters:
        # Keep the device's status word and give a poll the same 2 kW frame.
        transport = coordinator.native.transport(inv)
        assert isinstance(transport, FakeSolisDevice)
        words = (transport.input.get(33132, 0),) + (0,) * 19 + (2000,)
        transport.set_input(33132, words)
        coordinator.native.readings[inv.id]["input_33132"] = Reading(
            now, words, transport.connection_epoch)
    await guard.async_evaluate(readings)
    # Publish afterwards, so this call (not a listener's) makes the tick's decision.
    for entity_id, (value, _) in readings.items():
        coordinator.hass.states.async_set(entity_id, str(value), {"unit_of_measurement": "W"})
    await coordinator.hass.async_block_till_done(wait_background_tasks=True)


async def test_refused_new_epoch_request_cannot_restore_old_target(
    guarded: SparkCoordinator, monkeypatch: pytest.MonkeyPatch,
) -> None:
    guard = guarded.guard
    state = guarded.authority.state
    assert guard is not None and state is not None
    result = await guarded.writes.async_current(ChargeCurrentLimit(
        kind="charge_current_limit", inverter_id="inv1", current_a=40), epoch=state.epoch)
    assert result.outcome == "unchanged"
    assert guard.last_requested_a == {"inv1": 40}
    await guarded.authority.async_save(state.model_copy(update={"epoch": state.epoch + 1}))
    monkeypatch.setattr(guarded.soc, "increases_allowed", lambda bank: False)
    result = await guarded.writes.async_current(ChargeCurrentLimit(
        kind="charge_current_limit", inverter_id="inv1", current_a=50), epoch=state.epoch + 1)
    assert result.outcome == "refused" and result.reason == "untrusted_soc"
    assert not guard.last_requested_a


async def test_refused_restore_retains_ceiling(
    guarded: SparkCoordinator, native_transport: FakeSolisDevice,
    freezer: FrozenDateTimeFactory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    guard = guarded.guard
    state = guarded.authority.state
    assert guard is not None and state is not None
    await cut(guarded, freezer)
    result = await guarded.writes.async_current(ChargeCurrentLimit(
        kind="charge_current_limit", inverter_id="inv1", current_a=40), epoch=state.epoch)
    assert result.outcome in ("applied", "unchanged")
    monkeypatch.setattr(guarded.soc, "increases_allowed", lambda bank: False)
    for _ in range(11):
        freezer.tick(timedelta(seconds=30))
        await report(guarded, grid_w=1000)
    assert guard.limiting
    ceiling = native_transport.holding[43141]
    assert ceiling in (188, 189)  # tenths; the exact cut depends on heartbeat timing
    monkeypatch.setattr(guarded.soc, "increases_allowed", lambda bank: True)
    freezer.tick(timedelta(seconds=1))
    limit_w = guard.limits.connections[0].import_kw * 1000
    await report(guarded, grid_w=limit_w - 100, inverter_w=900)
    assert guard.limiting
    assert native_transport.holding[43141] == ceiling


@pytest.mark.parametrize("already_at_target", [False, True])
async def test_lower_only_replay_must_verify_restore_target(
    guarded: SparkCoordinator, live_addon: None, native_transport: FakeSolisDevice,
    freezer: FrozenDateTimeFactory, monkeypatch: pytest.MonkeyPatch, already_at_target: bool,
) -> None:
    guard = guarded.guard
    state = guarded.authority.state
    assert guard is not None and state is not None
    connection = guard.topology.connections[0].id
    result = await guarded.writes.async_current(ChargeCurrentLimit(
        kind="charge_current_limit", inverter_id="inv1", current_a=40), epoch=state.epoch)
    assert result.outcome == "unchanged"
    await cut(guarded, freezer)
    old_cut = guard.states[connection].cut_kw
    assert old_cut is not None and native_transport.holding[43141] == 189
    async with guard.lock:
        guard.states[connection] = replace(guard.states[connection], latched=True)
        await guard._save()

    # Refuse the first restore, then refuse each cut replay as headroom builds again.
    native_transport.set_input(33132, [0])
    for _ in range(40):
        freezer.tick(timedelta(seconds=30))
        await evaluate_once(guarded, grid_w=1000)
        held = guard.states[connection]
        # Stop one tick before the second restore is due.
        if (held.restored and held.headroom_since is not None
                and datetime.now(UTC) - held.headroom_since >= timedelta(seconds=270)):
            break
    else:
        pytest.fail("headroom never built again after the refused restore")
    assert guard.states[connection].restored and guard.states[connection].latched
    assert guard.states[connection].restores_used == 0
    assert guard.states[connection].cut_kw == old_cut

    write = guarded.writes.async_guard_locked
    replays: list[dict[str, Any]] = []

    async def observe_replay(requests: dict[str, float], **kwargs: Any) -> IntentResult:
        replays.append(kwargs)
        return await write(requests, **kwargs)

    monkeypatch.setattr(guarded.writes, "async_guard_locked", observe_replay)
    if already_at_target:
        native_transport.set_holding(43141, [400])
    native_transport.set_input(33132, [32])
    freezer.tick(timedelta(seconds=30))
    await evaluate_once(guarded, grid_w=1000)
    # The restore is lower-only and verified; later calls only replay the retained cut.
    assert replays[0]["lower_only"] and replays[0]["require_target"]
    assert all(r["lower_only"] and not r["require_target"] for r in replays[1:])
    assert native_transport.holding[43141] == (400 if already_at_target else 189)
    expected_cut = None if already_at_target else old_cut
    assert guard.states[connection].cut_kw == expected_cut
    assert guard.states[connection].latched is not already_at_target
    assert guard.states[connection].restores_used == int(already_at_target)
    saved = await Store[dict[str, dict[str, object]]](
        guarded.hass, 1, guard.store.key,
    ).async_load()
    assert saved is not None
    assert saved[connection]["cut_kw"] == expected_cut
    assert saved[connection]["latched"] is not already_at_target
    assert saved[connection]["restores_used"] == int(already_at_target)


@pytest.mark.parametrize("guarded", ["two_connections"], indirect=True)
@pytest.mark.parametrize("write_outcome", ["failed", "cancelled", "raises", "applied"])
async def test_restore_persists_cut_until_verified(
    guarded: SparkCoordinator, live_addon: None, native_transport: FakeSolisDevice,
    freezer: FrozenDateTimeFactory, monkeypatch: pytest.MonkeyPatch, write_outcome: str,
) -> None:
    guard = guarded.guard
    state = guarded.authority.state
    assert guard is not None and state is not None
    connection = guard.topology.connections[0].id
    second = FakeSolisDevice()
    second.set_input(33132, [32])
    second.set_holding(43141, [400])
    monkeypatch.setattr(guarded.native, "transport", lambda inv: (
        native_transport if inv.gateway_unit_id == 1 else second))
    await guarded.async_reprobe("inv2")
    result = await guarded.writes.async_current(ChargeCurrentLimit(
        kind="charge_current_limit", inverter_id="inv1", current_a=40), epoch=state.epoch)
    assert result.outcome == "unchanged"
    await cut(guarded, freezer)
    old_cut = guard.states[connection].cut_kw
    assert old_cut is not None and native_transport.holding[43141] == 189
    async with guard.lock:
        guard.states[connection] = replace(guard.states[connection], latched=True)
        await guard._save()
    write = guarded.writes.async_guard_locked
    checked = False

    async def assert_cut_saved(expected_cut: float | None, restores_used: int) -> None:
        saved = await Store[dict[str, dict[str, object]]](
            guarded.hass, 1, guard.store.key,
        ).async_load()
        assert saved is not None
        assert saved[connection]["cut_kw"] == expected_cut
        assert saved[connection]["latched"] == (expected_cut is not None)
        assert saved[connection]["restores_used"] == restores_used

    async def restore(requests: dict[str, float], **kwargs: Any) -> IntentResult:
        nonlocal checked
        if "inv1" not in requests:
            return await write(requests, **kwargs)
        await assert_cut_saved(old_cut, 0)
        checked = True
        if write_outcome == "cancelled":
            raise asyncio.CancelledError
        if write_outcome == "raises":
            raise RuntimeError("restore interrupted")
        if write_outcome == "failed":
            return IntentResult(outcome="failed")
        return await write(requests, **kwargs)

    async def headroom(*, overload_second: bool = False) -> None:
        freezer.tick(timedelta(seconds=30))
        limit_w = guard.limits.connections[1].import_kw * 1000
        await evaluate_once(guarded, grid_w=1000,
                            second_grid_w=limit_w + 1000 if overload_second else 1000)

    monkeypatch.setattr(guarded.writes, "async_guard_locked", restore)
    for _ in range(9):
        await headroom()
    await headroom(overload_second=True)
    assert not checked
    assert second.holding[43141] == 400
    if write_outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await headroom(overload_second=True)
    else:
        await headroom(overload_second=True)
        assert second.holding[43141] == 189
    assert checked
    if write_outcome in ("raises", "failed"):
        assert guard.decisions[connection].warn_reason == "guard_write_failed"
    verified = write_outcome == "applied"
    expected_cut = None if verified else old_cut
    assert guard.states[connection].cut_kw == expected_cut
    assert guard.states[connection].latched is not verified
    assert guard.states[connection].restores_used == int(verified)
    assert native_transport.holding[43141] == (400 if verified else 189)
    await assert_cut_saved(expected_cut, int(verified))
    await guard.async_stop()
    await assert_cut_saved(expected_cut, int(verified))


@pytest.mark.parametrize("fail_reduction", [False, True])
@pytest.mark.parametrize("writer", [True], indirect=True)
async def test_guard_reclamps_peers_reductions_first(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, fail_reduction: bool,
) -> None:
    guard = writer.guard
    state = writer.authority.state
    assert guard is not None and state is not None
    second = FakeSolisDevice()
    second.set_input(33132, [32])
    second.set_holding(43141, [0])
    second.traffic = native_transport.traffic
    native_transport.set_holding(43141, [400])
    monkeypatch.setattr(writer.native, "transport", lambda inv: (
        native_transport if inv.gateway_unit_id == 1 else second))
    await writer.async_reprobe("inv2")
    monkeypatch.setattr(guard, "allowance_for", lambda bank: 2.01 / 0.949)
    native_transport.traffic.clear()
    if fail_reduction:
        native_transport.inject_write_fault(WriteFault("silent_noop"), address=43141)
    async with guard.lock:
        result = await writer.writes.async_guard_locked(
            {"inv1": 40, "inv2": 40}, epoch=state.epoch)
    writes = [t for t in native_transport.traffic if t.op == "write"]
    assert [(t.device_id, t.payload) for t in writes] == (
        [(1, (200,))] if fail_reduction else [(1, (200,)), (2, (200,))])
    assert result.outcome == ("unverified" if fail_reduction else "applied")
    assert not guard.last_requested_a


@pytest.mark.parametrize("fence", ["observe", "unknown", "save_failed", "pending", "addon"])
async def test_guard_fences_never_write(
    guarded: SparkCoordinator, native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch, fence: str,
) -> None:
    state = guarded.authority.state
    assert state is not None
    if fence == "observe":
        await guarded.authority.async_save(state.model_copy(update={"committed_mode": "observe"}))
    elif fence in ("unknown", "save_failed"):
        monkeypatch.setattr(guarded.authority, "status", fence)
    else:
        monkeypatch.setattr(guarded.control, "owned", lambda: False)
        assert guarded.summary is not None
        guarded.summary = replace(guarded.summary, authority=replace(
            guarded.summary.authority, mode="optimise", save_failed=False,
            transition_target=None))
        guarded.connected = True
    await cut(guarded, freezer)
    assert not [t for t in native_transport.traffic if t.op == "write"]


async def test_snapshot_writer_v4_only(
    guarded: SparkCoordinator, aioclient_mock: AiohttpClientMocker,
) -> None:
    await guarded.async_refresh()
    assert aioclient_mock.mock_calls[-1][2]["supply_guard"]["connections"][0]["writer"] is True
    guarded.api_version = 3
    await guarded.async_refresh()
    assert "writer" not in aioclient_mock.mock_calls[-1][2]["supply_guard"]["connections"][0]


async def test_guard_lock_serialises_apply(
    guarded: SparkCoordinator, native_transport: FakeSolisDevice,
) -> None:
    guard = guarded.guard
    state = guarded.authority.state
    assert guard is not None and state is not None
    async with guard.lock:
        apply = asyncio.create_task(guarded.writes.async_current(ChargeCurrentLimit(
            kind="charge_current_limit", inverter_id="inv1", current_a=30), epoch=state.epoch))
        await asyncio.sleep(0)
        assert not [t for t in native_transport.traffic if t.op == "write"]
    result = await apply
    assert result.outcome == "applied"
