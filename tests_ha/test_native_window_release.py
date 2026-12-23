"""A needed charge runs from the overnight window start, even under a hold (#1006, ADR-0020)."""
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from freezegun.api import FrozenDateTimeFactory

from custom_components.ha_spark import native_power, notify_target
from custom_components.ha_spark.authority_store import (
    FallbackState,
    HoldRecord,
    ManualSession,
    Transition,
)
from custom_components.ha_spark.cell_safety import Stop, Trigger
from custom_components.ha_spark.coordinator import SparkCoordinator
from custom_components.ha_spark.native_evidence import EvidenceRead
from custom_components.ha_spark.native_hold import DispatchWindow, hold_device
from custom_components.ha_spark.native_holds import EXCLUSION_FRAMES, WINDOW_RELEASE_MESSAGE
from custom_components.ha_spark.solis_frames import Reading
from tests_ha.fake_solis import FakeSolisDevice
from tests_ha.test_native_export import apply_command, charge_intents
from tests_ha.test_native_write import hass_config_dir, hass_storage, writer

__all__ = ["hass_config_dir", "hass_storage", "writer"]

OFF, ON = 222, 190
# The evidence night (Europe/London is UTC in December).
HOLD_AT = datetime(2026, 12, 20, 22, 30, tzinfo=UTC)
PLAN_AT = datetime(2026, 12, 20, 23, 0, tzinfo=UTC)
WINDOW_AT = datetime(2026, 12, 20, 23, 30, 30, tzinfo=UTC)
AMPS = 20.0


@pytest.fixture(autouse=True)
def night_clock(freezer: FrozenDateTimeFactory) -> None:
    """Set up the entry that evening, so its startup grace is long over by 22:30."""
    freezer.move_to(HOLD_AT - timedelta(hours=2))


def battery(transport: FakeSolisDevice, watts: int) -> None:
    """33132 frame: grid charge permitted, native battery power (direction word 33135)."""
    words = [0] * 21
    words[0] = 32
    words[3] = 1 if watts < 0 else 0
    words[17:19] = [0, abs(watts)]
    transport.set_input(33132, words)


def switch_writes(transport: FakeSolisDevice) -> list[int]:
    return [t.payload[0] for t in transport.traffic  # type: ignore[index]
            if t.op == "write" and t.address == 43007]


def causes(c: SparkCoordinator) -> set[str]:
    state = c.authority.state
    assert state is not None
    return {h.cause for h in state.holds}


async def tick(c: SparkCoordinator) -> None:
    await c.holds.async_reconcile(datetime.now(UTC))


def dispatch(c: SparkCoordinator, start: datetime, end: datetime) -> None:
    c.hass.states.async_set("binary_sensor.dispatch", "on", {"planned_dispatches": [{
        "start": start.isoformat(), "end": end.isoformat()}]})


async def night(c: SparkCoordinator, monkeypatch: pytest.MonkeyPatch,
                transport: FakeSolisDevice, freezer: FrozenDateTimeFactory, *,
                cause: str = "ev", amps: float = AMPS) -> Mock:
    """22:30: hold under a charging car; 23:00: the plan applies its window under the hold."""
    async def sleep(seconds: float) -> None:
        pass
    monkeypatch.setattr(native_power, "verify_sleep", sleep)
    monkeypatch.setattr(c, "soc", SimpleNamespace(
        trusted=lambda bank: True, increases_allowed=lambda bank: True,
        bank=lambda bank: SimpleNamespace(trust="trusted", reason=None, value=28.0),
        snapshot=lambda api_version=8: [], observe=lambda now: None,
        source_in_use=lambda bank: "inverter",
        fallback_requested=False, recovery_ready=False))
    notice = Mock()
    monkeypatch.setattr(notify_target, "async_notice", notice)
    # The add-on's heartbeat is live that night: no addon_liveness fallback from the timer tick,
    # and only this test's own ticks reconcile holds.
    monkeypatch.setattr(c.fallback, "async_evaluate", AsyncMock())
    monkeypatch.setattr(c.control, "startup_complete", False)
    freezer.move_to(HOLD_AT)
    c.hass.config_entries.async_update_entry(c.entry, options={
        **c.entry.options, "evidence": {
            "ev_status": {"entity_id": "sensor.ev", "max_age_s": 300},
            "live_dispatch": {"entity_id": "binary_sensor.dispatch", "max_age_s": 300},
        }})
    c.hass.states.async_set("sensor.ev", "charging" if cause == "ev" else "stopped")
    if cause == "dispatch":
        dispatch(c, HOLD_AT, HOLD_AT + timedelta(hours=4))
    else:
        c.hass.states.async_set("binary_sensor.dispatch", "on", {"planned_dispatches": []})
    transport.set_holding(43007, [ON])
    transport.set_holding(43141, [0, 0, 23, 30, 5, 30] + [0] * 24)
    battery(transport, 0)
    transport.traffic.clear()
    await tick(c)
    assert transport.holding[43007] == OFF and causes(c) == {cause}
    freezer.move_to(PLAN_AT)
    refresh(c, cause)
    # The plan applies and verifies its Slot 1 window while the hold keeps the switch Off.
    result = await c._async_dispatch_command(apply_command(c, charge_intents(amps)))
    assert all(r.outcome in ("applied", "unchanged") for r in result.intents), result.intents
    state = c.authority.state
    assert state is not None
    assert c.writes.plan_verified(state.epoch, since=PLAN_AT)
    assert transport.holding[43141] == round(amps * 10)
    await tick(c)
    assert transport.holding[43007] == OFF and causes(c) == {cause}
    transport.traffic.clear()
    return notice


async def replan(c: SparkCoordinator, amps: float = AMPS) -> None:
    result = await c._async_dispatch_command(apply_command(
        c, charge_intents(amps), sequence=2))
    assert all(r.outcome in ("applied", "unchanged") for r in result.intents), result.intents


def refresh(c: SparkCoordinator, cause: str = "ev") -> None:
    """Fresh reports: the car still charging (or the dispatch still live)."""
    c.hass.states.async_set("sensor.ev", "charging" if cause == "ev" else "stopped",
                            force_update=True)
    if cause == "dispatch":
        dispatch(c, HOLD_AT, HOLD_AT + timedelta(hours=4))


def stale_frames(c: SparkCoordinator) -> None:
    for key in ("holding_43141", "input_33132"):
        c.native.readings["inv1"].pop(key, None)


async def at(c: SparkCoordinator, freezer: FrozenDateTimeFactory, moment: datetime,
             cause: str = "ev") -> None:
    freezer.move_to(moment)
    refresh(c, cause)
    stale_frames(c)
    await tick(c)


def planted_at_the_second_switch_read(
    c: SparkCoordinator, transport: FakeSolisDevice, monkeypatch: pytest.MonkeyPatch,
    plant: Callable[[], Awaitable[None]],
) -> list[bool]:
    """Run ``plant`` inside ``async_write_power_locked``, at its pre-write switch read.

    The release's own switch read is the first one under both locks, so this is the
    second: after the pending save, before the write-time recheck and the On. The
    returned list records that the save had been reached when ``plant`` ran.
    """
    guard = c.guard
    assert guard is not None
    original = transport.read_holding
    reads = 0
    saved: list[bool] = []

    async def read_holding(address: int, count: int, *, device_id: int = 1) -> Any:
        nonlocal reads
        if address == 43007 and guard.lock.locked() and c.native.lock.locked():
            reads += 1
            if reads == 2:
                state = c.authority.state
                assert state is not None
                saved.append(all(h.pending_release for h in state.holds))
                await plant()
        return await original(address, count, device_id=device_id)

    monkeypatch.setattr(transport, "read_holding", read_holding)
    return saved


@pytest.mark.parametrize("cause", ["ev", "dispatch"])
async def test_the_evidence_night_releases_at_the_first_tick_inside_the_window(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory, cause: str,
) -> None:
    c = writer
    notice = await night(c, monkeypatch, native_transport, freezer, cause=cause)
    # Before the window opens the hold behaves as today.
    await at(c, freezer, datetime(2026, 12, 20, 23, 29, 30, tzinfo=UTC), cause)
    assert native_transport.holding[43007] == OFF and switch_writes(native_transport) == []
    assert c.guard is not None
    original = native_transport.write
    async def write(address: int, values: list[int], *, device_id: int = 1) -> Any:
        if address == 43007:
            # The ordinary release: guard.lock then native.lock, pending before On.
            assert c.guard is not None and c.guard.lock.locked() and c.native.lock.locked()
            state = c.authority.state
            assert state is not None and all(h.pending_release for h in state.holds)
        return await original(address, values, device_id=device_id)
    monkeypatch.setattr(native_transport, "write", write)
    await at(c, freezer, WINDOW_AT, cause)
    assert switch_writes(native_transport) == [ON]
    assert native_transport.holding[43007] == ON and causes(c) == set()
    # Read back after the On, and Slot 1 re-read before it.
    reads = [t.address for t in native_transport.traffic if t.op == "read"]
    assert reads[-1] == 43007 and 43141 in reads
    # The restoration read of 43141 happens before the On write (after the switch
    # read), and the read-back of 43007 only after it.
    traffic = native_transport.traffic
    on = next(i for i, t in enumerate(traffic) if t.op == "write" and t.address == 43007)
    before_on = [t.address for t in traffic[:on] if t.op == "read"]
    after_on = [t.address for t in traffic[on:] if t.op == "read"]
    assert before_on[-2:] == [43141, 43007]
    assert after_on and after_on[-1] == 43007
    assert [call.kwargs["message"] for call in notice.call_args_list] == [WINDOW_RELEASE_MESSAGE]
    # The car (or dispatch) still live: no re-hold while the battery isn't discharging.
    for minutes in (1, 2, 30):
        battery(native_transport, 3000)
        if minutes == 30:
            # The add-on's next half-hourly apply, as on the night.
            freezer.move_to(WINDOW_AT + timedelta(minutes=minutes))
            await replan(c)
        await at(c, freezer, WINDOW_AT + timedelta(minutes=minutes), cause)
    assert switch_writes(native_transport) == [ON] and causes(c) == set()
    assert notice.call_count == 1


async def test_a_dispatch_held_to_its_trusted_end_on_stale_evidence_is_released(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer, cause="dispatch")
    freezer.move_to(WINDOW_AT)
    c.hass.states.async_set("sensor.ev", "stopped", force_update=True)
    # The dispatch entity's last report is now 30 minutes old: the record's trusted end holds.
    stale_frames(c)
    await tick(c)
    assert native_transport.holding[43007] == ON and causes(c) == set()


async def test_no_fresh_window_read_releases_nothing(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    native_transport.holding.pop(43141)
    await at(c, freezer, WINDOW_AT)
    assert switch_writes(native_transport) == [] and causes(c) == {"ev"}
    assert native_transport.holding[43007] == OFF


@pytest.mark.parametrize("stale_during", [False, True])
async def test_an_ordinary_clearance_inside_the_window_is_an_ordinary_release(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory, stale_during: bool,
) -> None:
    """The fifth fresh not-charging report releases as on any other night.

    No window recheck runs for it, so no marker and no window notice, and a plan
    going stale mid-release doesn't keep the hold.
    """
    c = writer
    notice = await night(c, monkeypatch, native_transport, freezer)

    async def plant() -> None:
        # The plan goes stale between the pending save and the On.
        plan = c.writes.plan_windows["inv1"]
        c.writes.plan_windows["inv1"] = (
            plan[0], plan[1], plan[2] - timedelta(minutes=41), *plan[3:])

    if stale_during:
        planted_at_the_second_switch_read(c, native_transport, monkeypatch, plant)
    # Four fresh not-charging reports before the window, the fifth on the first
    # tick inside it.
    for minute in (26, 27, 28, 29):
        freezer.move_to(datetime(2026, 12, 20, 23, minute, tzinfo=UTC))
        c.hass.states.async_set("sensor.ev", "stopped", force_update=True)
        stale_frames(c)
        await tick(c)
    freezer.move_to(WINDOW_AT)
    c.hass.states.async_set("sensor.ev", "stopped", force_update=True)
    stale_frames(c)
    await tick(c)
    assert switch_writes(native_transport) == [ON]
    assert native_transport.holding[43007] == ON and causes(c) == set()
    assert "inv1" not in c.holds.window_released
    assert notice.call_count == 0


@pytest.mark.parametrize("case", ["zero_current", "stale_plan", "other_window", "failed_apply"])
async def test_without_a_charge_in_the_current_plan_the_hold_stays(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory, case: str,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer,
                amps=0.0 if case == "zero_current" else AMPS)
    moment = WINDOW_AT
    if case == "stale_plan":
        moment = PLAN_AT + timedelta(minutes=41)
    elif case == "other_window":
        # The resident window is no longer the plan's verified window.
        native_transport.set_holding(43143, [23, 45, 5, 30])
        moment = WINDOW_AT + timedelta(minutes=20)
    elif case == "failed_apply":
        # Grid charge not permitted: the next apply is refused, so no verified plan.
        native_transport.set_input(33132, [0] * 21)
        result = await c._async_dispatch_command(apply_command(c, charge_intents(AMPS),
                                                              sequence=2))
        assert any(r.outcome == "refused" for r in result.intents)
        battery(native_transport, 0)
    native_transport.traffic.clear()
    await at(c, freezer, moment)
    assert switch_writes(native_transport) == [] and causes(c) == {"ev"}
    assert native_transport.holding[43007] == OFF


@pytest.mark.parametrize("case", ["protect", "observe", "fallback", "manual", "transition",
                                  "stale_epoch", "not_owned", "read_only", "handover",
                                  "off_owed"])
async def test_no_release_through_this_path_outside_plain_optimise(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory, case: str,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    state = c.authority.state
    assert state is not None
    now = WINDOW_AT
    if case in ("protect", "observe"):
        await c.authority.async_save(state.model_copy(update={"committed_mode": case}))
    elif case == "fallback":
        await c.authority.async_save(state.model_copy(update={"fallback": FallbackState(
            active=True, causes=("addon_liveness",), entered_at=now)}))
    elif case == "manual":
        await c.authority.async_save(state.model_copy(update={
            "manual_session": ManualSession(return_to="optimise")}))
    elif case == "transition":
        await c.authority.async_save(state.model_copy(update={"transition": Transition(
            target="protect", started_at=now, steps=("evaluate_protection",))}))
    elif case == "stale_epoch":
        # A new epoch: the plan applied in the old one is not the current plan.
        await c.authority.async_save(state.model_copy(update={"epoch": state.epoch + 1}))
    elif case == "not_owned":
        monkeypatch.setattr(c.control, "owned", lambda: False)
    elif case == "read_only":
        monkeypatch.setattr(c.native, "write_reason", lambda inverter: "read_only")
    elif case == "off_owed":
        c.writes.off_owed.add("inv1")
    else:
        c.writes.handovers["inv1"] = SimpleNamespace(  # type: ignore[assignment]
            start=now, end=now + timedelta(minutes=30), target_soc_pct=80.0,
            authority_epoch=state.epoch, connection_epoch=-1, verified_at=now)
    native_transport.traffic.clear()
    await at(c, freezer, now)
    assert ON not in switch_writes(native_transport)
    assert native_transport.holding[43007] == OFF
    if case not in ("observe", "manual", "not_owned"):
        # Where the hold loop still runs, the hold stands as today.
        assert causes(c) == {"ev"}


async def test_discharge_after_the_release_holds_again_without_flapping(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    c = writer
    notice = await night(c, monkeypatch, native_transport, freezer)
    await at(c, freezer, WINDOW_AT)
    assert native_transport.holding[43007] == ON and causes(c) == set()
    battery(native_transport, -2000)
    await at(c, freezer, WINDOW_AT + timedelta(minutes=1))
    assert native_transport.holding[43007] == OFF and causes(c) == {"ev"}
    # Held Off the battery reads 0 W again; the hold stays for the rest of the window.
    battery(native_transport, 0)
    for minutes in (2, 3, 60):
        await at(c, freezer, WINDOW_AT + timedelta(minutes=minutes))
    assert switch_writes(native_transport) == [ON, OFF]
    assert causes(c) == {"ev"} and notice.call_count == 1


async def test_a_gateway_blip_with_a_good_reread_does_not_hold_again(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    await at(c, freezer, WINDOW_AT)
    battery(native_transport, 3000)
    # The cached frames are lost (as after a reconnect); the tick re-reads them first.
    await at(c, freezer, WINDOW_AT + timedelta(minutes=1))
    reads = {t.address for t in native_transport.traffic if t.op == "read"}
    assert {43141, 33132} <= reads
    assert switch_writes(native_transport) == [ON] and causes(c) == set()


async def test_a_failed_reread_after_the_release_holds_again(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    """Unknown never removes protection: a re-read that fails re-holds."""
    c = writer
    notice = await night(c, monkeypatch, native_transport, freezer)
    await at(c, freezer, WINDOW_AT)
    saved = [native_transport.holding.pop(43141 + n) for n in range(30)]
    await at(c, freezer, WINDOW_AT + timedelta(minutes=1))
    assert native_transport.holding[43007] == OFF and causes(c) == {"ev"}
    # A good read again releases once more: no discharge was seen.
    native_transport.set_holding(43141, saved)
    await at(c, freezer, WINDOW_AT + timedelta(minutes=2))
    assert switch_writes(native_transport) == [ON, OFF, ON] and causes(c) == set()
    assert notice.call_count == 1


@pytest.mark.parametrize("case", ["cell_stop", "stale_plan", "grid_refused", "soc",
                                  "guard_cut", "still_good"])
async def test_a_hold_that_came_back_needs_every_first_release_condition(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory, case: str,
) -> None:
    """The occurrence marker only suppresses new holds; it never retires one.

    A hold that came back on a failed window read is released again only with the
    plan, the grid permission, the SoC and the guard all still good, and no cell
    stop on the bank, verified 0 A or not.
    """
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    await at(c, freezer, WINDOW_AT)
    assert native_transport.holding[43007] == ON and causes(c) == set()
    # A failed window read re-reads unknown, so the hold comes back (#981).
    saved = [native_transport.holding.pop(43141 + n) for n in range(30)]
    await at(c, freezer, WINDOW_AT + timedelta(minutes=1))
    assert native_transport.holding[43007] == OFF and causes(c) == {"ev"}
    # The read is good again; only the release's own conditions differ.
    native_transport.set_holding(43141, saved)
    moment = WINDOW_AT + timedelta(minutes=2)
    if case == "cell_stop":
        # A cell stop with a verified 0 A: the stop itself bars the release.
        bank = await cell_stop(c)
        assert c.guard is not None
        async with c.guard.lock:
            assert await c.writes.async_cell_cut_locked(bank) == {"inv1": "zero"}
    elif case == "stale_plan":
        # No apply since 23:00: by 00:20 that plan is past its 40 minutes.
        moment = WINDOW_AT + timedelta(minutes=50)
    elif case == "grid_refused":
        # A fresh read shows grid charging not permitted.
        native_transport.set_input(33132, [0] * 21)
    elif case == "soc":
        monkeypatch.setattr(c.soc, "increases_allowed", lambda bank: False)
    elif case == "guard_cut":
        # The guard's cut has landed: the resident current is 0 A.
        native_transport.set_holding(43141, [0])
    await at(c, freezer, moment)
    if case == "still_good":
        # With everything still good the hold is released again.
        assert switch_writes(native_transport) == [ON, OFF, ON]
        assert native_transport.holding[43007] == ON and causes(c) == set()
    else:
        assert switch_writes(native_transport) == [ON, OFF]
        assert native_transport.holding[43007] == OFF and causes(c) == {"ev"}


async def test_an_unreadable_switch_is_never_written_on(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    native_transport.holding.pop(43007)
    await at(c, freezer, WINDOW_AT)
    assert switch_writes(native_transport) == []
    state = c.authority.state
    assert state is not None and state.holds
    assert state.holds[0].release_refused_reason == "switch_unreadable"


async def test_the_write_time_recheck_refuses_a_window_that_closed_meanwhile(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer)

    async def plant() -> None:
        # The plan's current reads zero between the pending save and the On.
        reading = c.native.readings["inv1"]["holding_43141"]
        assert reading.registers is not None
        c.native.readings["inv1"]["holding_43141"] = type(reading)(
            reading.read_at, (0, *reading.registers[1:]), reading.epoch)

    saved = planted_at_the_second_switch_read(c, native_transport, monkeypatch, plant)
    await at(c, freezer, WINDOW_AT)
    assert saved == [True]
    assert switch_writes(native_transport) == []
    assert native_transport.holding[43007] == OFF and causes(c) == {"ev"}
    # A refused window release never counts as ordinary clearance (one stopped report).
    state = c.authority.state
    assert state is not None and not any(h.pending_release for h in state.holds)


async def test_a_hold_started_while_the_window_read_was_unknown_is_released(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    """#982: an EV hold formed inside the window on a failed read ends once a read shows it."""
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    state = c.authority.state
    assert state is not None and c.guard is not None
    device = hold_device(c.guard.topology.inverters[0])
    await c.authority.async_save(state.model_copy(update={"holds": (HoldRecord(
        cause="ev", started_at=WINDOW_AT, confirmed=True, device=device),)}))
    await at(c, freezer, WINDOW_AT + timedelta(minutes=5))
    assert native_transport.holding[43007] == ON and causes(c) == set()


async def test_an_addon_backed_dispatch_hold_is_kept_before_and_released_inside(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    """ADR-0016 backing still keeps the hold outside the window; the window release ends it."""
    c = writer
    await night(c, monkeypatch, native_transport, freezer, cause="dispatch")
    kraken = DispatchWindow(start=HOLD_AT, end=HOLD_AT + timedelta(hours=4))
    original = c.holds.evidence.read

    def read(now: datetime) -> EvidenceRead:
        evidence = original(now)
        return replace(evidence, dispatches=(*evidence.dispatches, kraken),
                       corroborated=(kraken,))
    monkeypatch.setattr(c.holds.evidence, "read", read)
    # The entity's list empties: before the window the add-on window still backs the hold.
    c.hass.states.async_set("binary_sensor.dispatch", "on", {"planned_dispatches": []})
    freezer.move_to(datetime(2026, 12, 20, 23, 15, tzinfo=UTC))
    stale_frames(c)
    await tick(c)
    assert native_transport.holding[43007] == OFF and causes(c) == {"dispatch"}
    assert c.holds.addon_backed["inv1"] == kraken.end
    freezer.move_to(WINDOW_AT)
    c.hass.states.async_set("binary_sensor.dispatch", "on", {"planned_dispatches": []},
                            force_update=True)
    stale_frames(c)
    await tick(c)
    assert native_transport.holding[43007] == ON and causes(c) == set()
    # The corroborated window is still live: no new dispatch hold while charging.
    battery(native_transport, 3000)
    freezer.move_to(WINDOW_AT + timedelta(minutes=1))
    stale_frames(c)
    await tick(c)
    assert switch_writes(native_transport) == [ON] and causes(c) == set()
    # With no dispatch hold left, the next evaluation forgets the backing.
    assert "inv1" not in c.holds.addon_backed


@pytest.mark.parametrize("cause", ["ev", "dispatch"])
async def test_a_guard_cut_to_zero_after_the_release_does_not_hold_again(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory, cause: str,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer, cause=cause)
    await at(c, freezer, WINDOW_AT, cause)
    assert native_transport.holding[43007] == ON
    # The supply guard cuts the resident current to 0 A: no flapping Off.
    native_transport.set_holding(43141, [0])
    for minutes in (1, 2, 3):
        await at(c, freezer, WINDOW_AT + timedelta(minutes=minutes), cause)
    native_transport.set_holding(43141, [200])
    await at(c, freezer, WINDOW_AT + timedelta(minutes=4), cause)
    assert switch_writes(native_transport) == [ON] and causes(c) == set()
    # Discharge seen still holds again.
    battery(native_transport, -2000)
    await at(c, freezer, WINDOW_AT + timedelta(minutes=5), cause)
    assert switch_writes(native_transport) == [ON, OFF] and causes(c) == {cause}


@pytest.mark.parametrize("cause", ["ev", "dispatch"])
async def test_a_plan_going_stale_after_the_release_does_not_hold_again(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory, cause: str,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer, cause=cause)
    await at(c, freezer, WINDOW_AT, cause)
    # No apply since 23:00: by 00:20 that plan is past its 40 minutes.
    await at(c, freezer, WINDOW_AT + timedelta(minutes=50), cause)
    assert switch_writes(native_transport) == [ON] and causes(c) == set()


async def test_the_window_ending_returns_to_the_normal_rules(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    await at(c, freezer, WINDOW_AT)
    assert c.holds.window_released["inv1"][0] == datetime(2026, 12, 21, 5, 30, tzinfo=UTC)
    # 05:31 with the car still charging: outside the window, the EV hold starts as today.
    await at(c, freezer, datetime(2026, 12, 21, 5, 31, tzinfo=UTC))
    assert switch_writes(native_transport) == [ON, OFF] and causes(c) == {"ev"}
    assert "inv1" not in c.holds.window_released


async def test_a_reread_on_a_moving_clock_releases_and_keeps_the_release(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    """#1024 under #1006: a re-read stamped after the tick began still counts as fresh."""
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    original = native_transport.read_holding

    async def slow(address: int, count: int, *, device_id: int = 1) -> Any:
        if address == 43141:
            freezer.tick(timedelta(seconds=2))
        return await original(address, count, device_id=device_id)
    monkeypatch.setattr(native_transport, "read_holding", slow)
    await at(c, freezer, WINDOW_AT)
    assert native_transport.holding[43007] == ON and causes(c) == set()
    battery(native_transport, 3000)
    await at(c, freezer, WINDOW_AT + timedelta(minutes=1))
    assert switch_writes(native_transport) == [ON] and causes(c) == set()


async def test_each_plan_gate_alone_refuses_the_first_release(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    """Every D1 condition is needed on its own, judged on the predicate itself."""
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    freezer.move_to(WINDOW_AT)
    stale_frames(c)
    inverter = c.native.inverters["inv1"]
    await c.native.async_refresh(inverter, EXCLUSION_FRAMES, WINDOW_AT, 60)
    state = c.authority.state
    assert state is not None
    assert c.holds._plan_charge(inverter, state, WINDOW_AT)
    plan = c.writes.plan_windows["inv1"]
    epoch, store, accepted, face, amps, verified = plan
    for bad in (
        (epoch, store, accepted, face, 0.0, verified),        # a 0 A request
        (epoch, store, accepted, face, amps, False),          # not verified
        (epoch, store, accepted, (23, 30, 5, 0), amps, verified),  # another face
        (epoch - 1, store, accepted, face, amps, verified),   # another epoch
        (epoch, uuid4(), accepted, face, amps, verified),     # another authority store
        (epoch, store, WINDOW_AT - timedelta(minutes=41), face, amps, verified),
        (epoch, store, WINDOW_AT + timedelta(seconds=1), face, amps, verified),
    ):
        c.writes.plan_windows["inv1"] = bad
        assert not c.holds._plan_charge(inverter, state, WINDOW_AT), bad
    c.writes.plan_windows["inv1"] = plan
    assert c.holds._plan_charge(inverter, state, WINDOW_AT)
    # The guard's last verified current write was 0 A, though the cached frame is older.
    c.writes.written_a["inv1"] = 0.0
    assert not c.holds._plan_charge(inverter, state, WINDOW_AT)
    c.writes.written_a["inv1"] = AMPS
    # Grid charging not permitted on a fresh read.
    battery_reading = c.native.readings["inv1"]["input_33132"]
    assert battery_reading.registers is not None
    c.native.readings["inv1"]["input_33132"] = Reading(
        battery_reading.read_at, (0, *battery_reading.registers[1:]), battery_reading.epoch)
    assert not c.holds._plan_charge(inverter, state, WINDOW_AT)
    c.native.readings["inv1"]["input_33132"] = battery_reading
    # A resident current of 0 A (the guard's cut).
    native_transport.set_holding(43141, [0])
    stale_frames(c)
    await c.native.async_refresh(inverter, EXCLUSION_FRAMES, WINDOW_AT, 60)
    assert not c.holds._plan_charge(inverter, state, WINDOW_AT)
    # No record at all.
    c.writes.plan_windows.clear()
    assert not c.holds._plan_charge(inverter, state, WINDOW_AT)


@pytest.mark.parametrize("case", ["malformed_replacement", "duplicate", "untrusted_export"])
async def test_an_apply_that_does_not_verify_its_window_is_no_plan(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory, case: str,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    window = charge_intents(AMPS)[0]
    if case == "malformed_replacement":
        intents = [window | {"start": "24:00"}]
    elif case == "duplicate":
        intents = [window, window | {"start": "99:99"}]
    else:
        # Skipped without reading Slot 1 (a live export with an untrusted read).
        live = c.writes.live_export_record
        monkeypatch.setattr(c.writes, "live_export_record", lambda inverter_id, now: object())
        intents = [*charge_intents(AMPS),
                   {"kind": "export", "inverter_id": "inv1", "request": "untrusted"}]
    await c._async_dispatch_command(apply_command(c, intents, sequence=2))
    if case == "untrusted_export":
        monkeypatch.setattr(c.writes, "live_export_record", live)
    assert "inv1" not in c.writes.plan_windows or not c.writes.plan_windows["inv1"][5]
    await at(c, freezer, WINDOW_AT)
    assert switch_writes(native_transport) == [] and causes(c) == {"ev"}


async def test_no_marker_without_a_release_and_none_across_epochs(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer, cause="dispatch")
    state = c.authority.state
    assert state is not None
    # No hold at the window start: nothing was released, so no marker.
    await c.authority.async_save(state.model_copy(update={"holds": ()}))
    native_transport.set_holding(43007, [ON])
    c.hass.states.async_set("binary_sensor.dispatch", "on", {"planned_dispatches": []})
    await at(c, freezer, WINDOW_AT, "ev")
    assert "inv1" not in c.holds.window_released
    # The plan goes stale and a pre-window dispatch shows up: it holds as today.
    freezer.move_to(WINDOW_AT + timedelta(minutes=50))
    stale_frames(c)
    dispatch(c, HOLD_AT, HOLD_AT + timedelta(hours=4))
    await tick(c)
    assert causes(c) == {"dispatch"} and native_transport.holding[43007] == OFF


async def test_a_new_epoch_needs_its_own_plan_before_suppressing(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer, cause="dispatch")
    await at(c, freezer, WINDOW_AT, "dispatch")
    assert native_transport.holding[43007] == ON and causes(c) == set()
    state = c.authority.state
    assert state is not None
    await c.authority.async_save(state.model_copy(update={"epoch": state.epoch + 1}))
    await at(c, freezer, WINDOW_AT + timedelta(minutes=1), "dispatch")
    assert switch_writes(native_transport) == [ON, OFF] and causes(c) == {"dispatch"}


async def test_leaving_optimise_after_the_release_returns_to_the_normal_rules(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer, cause="dispatch")
    await at(c, freezer, WINDOW_AT, "dispatch")
    state = c.authority.state
    assert state is not None
    await c.authority.async_save(state.model_copy(update={"committed_mode": "protect"}))
    await at(c, freezer, WINDOW_AT + timedelta(minutes=1), "dispatch")
    assert switch_writes(native_transport) == [ON, OFF] and causes(c) == {"dispatch"}


async def test_discharge_first_seen_at_the_write_is_latched(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    await at(c, freezer, WINDOW_AT)
    saved = [native_transport.holding.pop(43141 + n) for n in range(30)]
    await at(c, freezer, WINDOW_AT + timedelta(minutes=1))
    assert causes(c) == {"ev"}
    native_transport.set_holding(43141, saved)
    original = c.writes.async_restoration_held

    async def restoration(inverter: Any, *, epoch: int, handover: bool = False) -> bool:
        ok = await original(inverter, epoch=epoch, handover=handover)
        # The battery is seen discharging between the decision and the On.
        battery(native_transport, -2000)
        words = tuple(native_transport.input[33132 + n] for n in range(21))
        c.native.readings["inv1"]["input_33132"] = Reading(
            datetime.now(UTC), words, c.native.transport(inverter).connection_epoch)
        return ok
    monkeypatch.setattr(c.writes, "async_restoration_held", restoration)
    await at(c, freezer, WINDOW_AT + timedelta(minutes=2))
    assert switch_writes(native_transport) == [ON, OFF] and causes(c) == {"ev"}
    assert c.holds.window_released["inv1"][3]
    monkeypatch.setattr(c.writes, "async_restoration_held", original)
    battery(native_transport, 0)
    await at(c, freezer, WINDOW_AT + timedelta(minutes=3))
    assert switch_writes(native_transport) == [ON, OFF] and causes(c) == {"ev"}


def test_the_occurrence_end_is_resolved_in_a_repeated_hour(
    writer: SparkCoordinator, freezer: FrozenDateTimeFactory,
) -> None:
    """Europe/London falls back at 02:00 BST on 25 Oct 2026; 01:10 occurs twice."""
    c = writer
    inverter = c.native.inverters["inv1"]
    state = c.authority.state
    assert state is not None
    epoch = c.native.transport(inverter).connection_epoch
    cases = (
        # Falling back on 25 Oct: 01:10 BST, then 01:10 GMT.
        (datetime(2026, 10, 25, 0, 10, tzinfo=UTC), datetime(2026, 10, 25, 0, 30, tzinfo=UTC)),
        (datetime(2026, 10, 25, 1, 10, tzinfo=UTC), datetime(2026, 10, 25, 1, 30, tzinfo=UTC)),
        # Springing forward on 29 Mar: 01:30 never happens, the window closes at the jump,
        # and every tick of that occurrence names the same end.
        (datetime(2026, 3, 29, 0, 10, tzinfo=UTC), datetime(2026, 3, 29, 1, 0, tzinfo=UTC)),
        (datetime(2026, 3, 29, 0, 45, tzinfo=UTC), datetime(2026, 3, 29, 1, 0, tzinfo=UTC)),
        # An ordinary night.
        (WINDOW_AT, datetime(2026, 12, 21, 5, 30, tzinfo=UTC)),
    )
    for now, end in cases:
        freezer.move_to(now)
        words = (200, 0, 23, 30, 5, 30) if now == WINDOW_AT else (200, 0, 23, 30, 1, 30)
        c.native.readings["inv1"]["holding_43141"] = Reading(now, words + (0,) * 24, epoch)
        assert c.holds._window_end(inverter, state, now) == end, now


async def test_an_apply_carrying_a_window_withdraws_the_last_plan_while_in_flight(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    seen: list[bool] = []
    original = c.writes.async_current

    async def current(request: Any, *, epoch: int) -> Any:
        seen.append("inv1" in c.writes.plan_windows)
        return await original(request, epoch=epoch)
    monkeypatch.setattr(c.writes, "async_current", current)
    await replan(c)
    assert seen and not any(seen)
    assert c.writes.plan_windows["inv1"][5]


async def test_a_window_lapsing_at_the_write_keeps_the_release_budget(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    """A window refusal is not a hardware failure: no backoff, no refusal fields."""
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    original = c.writes.async_restoration_held

    async def restoration(inverter: Any, *, epoch: int, handover: bool = False) -> bool:
        ok = await original(inverter, epoch=epoch, handover=handover)
        c.writes.written_a["inv1"] = 0.0  # a guard cut lands before the On
        return ok
    monkeypatch.setattr(c.writes, "async_restoration_held", restoration)
    await at(c, freezer, WINDOW_AT)
    assert switch_writes(native_transport) == [] and causes(c) == {"ev"}
    assert "inv1" not in c.holds.backoff
    state = c.authority.state
    assert state is not None
    assert all(h.release_refused_reason is None and not h.pending_release for h in state.holds)


async def test_any_refusal_at_the_on_write_spends_no_failure_budget(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    """Whatever refused the On, a window release counts no failure for it."""
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    original_reason = c.native.write_reason
    planted = [False]

    async def plant() -> None:
        planted[0] = True  # the gateway turns read-only between the save and the On

    monkeypatch.setattr(c.native, "write_reason", lambda inverter: "read_only" if planted[0]
                         else original_reason(inverter))
    saved = planted_at_the_second_switch_read(c, native_transport, monkeypatch, plant)
    await at(c, freezer, WINDOW_AT)
    assert saved == [True]
    assert switch_writes(native_transport) == []
    assert native_transport.holding[43007] == OFF and causes(c) == {"ev"}
    assert "inv1" not in c.holds.backoff
    state = c.authority.state
    assert state is not None
    assert all(h.release_refused_since is None and h.release_refused_reason is None
               and not h.pending_release for h in state.holds)


@pytest.mark.parametrize("refusal", ["read_only", "limits"])
async def test_a_refusal_at_the_restoration_step_spends_no_failure_budget(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory, refusal: str,
) -> None:
    """Only a schedule that doesn't match is a failure there, not a gate that closed."""
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    original, reached = c.writes.async_restoration_held, []

    async def restoration(inverter: Any, *, epoch: int, handover: bool = False) -> bool:
        if refusal == "limits":
            monkeypatch.setattr(c.writes, "_limits_consistent", lambda: False)
        ok = await original(inverter, epoch=epoch, handover=handover)
        if refusal == "read_only":
            monkeypatch.setattr(c.native, "write_reason", lambda inverter: "read_only")
        reached.append(ok)
        return ok

    monkeypatch.setattr(c.writes, "async_restoration_held", restoration)
    await at(c, freezer, WINDOW_AT)
    assert reached == [refusal == "read_only"]
    assert switch_writes(native_transport) == [] and causes(c) == {"ev"}
    assert "inv1" not in c.holds.backoff
    state = c.authority.state
    assert state is not None
    assert all(h.release_refused_since is None and h.release_refused_reason is None
               and not h.pending_release for h in state.holds)


def switch_fails(transport: FakeSolisDevice, patch: pytest.MonkeyPatch) -> None:
    """Every write to the power switch raises, as a dead gateway does."""
    original = transport.write

    async def write(address: int, *args: Any, **kwargs: Any) -> Any:
        if address == 43007:
            raise OSError("no answer")
        return await original(address, *args, **kwargs)

    patch.setattr(transport, "write", write)


async def test_a_hardware_failure_of_a_window_release_is_counted(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    switch_fails(native_transport, monkeypatch)
    await at(c, freezer, WINDOW_AT)
    assert c.holds.backoff["inv1"][0] == 1
    state = c.authority.state
    assert state is not None
    hold, = state.holds
    assert hold.release_refused_reason == "switch_unreadable" and not hold.pending_release


async def test_a_hold_whose_off_failed_still_counts_as_held(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    """The marker must not drop an unconfirmed hold: with a stale plan its Off is retried."""
    c = writer
    await night(c, monkeypatch, native_transport, freezer, cause="dispatch")
    await at(c, freezer, WINDOW_AT, "dispatch")
    assert causes(c) == set()
    saved = [native_transport.holding.pop(43141 + n) for n in range(30)]
    with monkeypatch.context() as patch:
        switch_fails(native_transport, patch)
        await at(c, freezer, WINDOW_AT + timedelta(minutes=1), "dispatch")
    state = c.authority.state
    assert state is not None and causes(c) == {"dispatch"}
    assert not any(h.confirmed for h in state.holds)
    native_transport.set_holding(43141, saved)
    await at(c, freezer, WINDOW_AT + timedelta(minutes=50), "dispatch")
    assert native_transport.holding[43007] == OFF and causes(c) == {"dispatch"}


@pytest.mark.parametrize("gate", ["guard_cut_pending", "soc_untrusted"])
async def test_the_first_release_waits_for_the_guard_and_soc(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory, gate: str,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    if gate == "guard_cut_pending":
        # The guard holds a 0 kW ceiling whose cut has not landed: the resident
        # current and the last verified write are still the plan's.
        guard = c.guard
        assert guard is not None
        monkeypatch.setattr(guard, "allowance_for", lambda bank_id: 0.0)
    else:
        monkeypatch.setattr(c.soc, "increases_allowed", lambda bank: False)
    await at(c, freezer, WINDOW_AT)
    assert switch_writes(native_transport) == [] and causes(c) == {"ev"}


@pytest.mark.parametrize("path", ["already_on", "unchanged"])
async def test_a_switch_found_on_still_needs_the_window_at_that_moment(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory, path: str,
) -> None:
    """Both retirements without an On write re-judge the window first."""
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    guard = c.guard
    assert guard is not None
    original = native_transport.read_holding
    locked_reads: list[int] = []

    async def read_holding(address: int, count: int, *, device_id: int = 1) -> Any:
        if address == 43007 and guard.lock.locked() and c.native.lock.locked():
            locked_reads.append(address)
            if path == "already_on" or len(locked_reads) == 2:
                native_transport.set_holding(43007, [ON])  # someone turned it On
                c.writes.written_a["inv1"] = 0.0           # and the plan lapsed
        return await original(address, count, device_id=device_id)
    monkeypatch.setattr(native_transport, "read_holding", read_holding)
    await at(c, freezer, WINDOW_AT)
    assert locked_reads
    assert switch_writes(native_transport) == []
    assert causes(c) == {"ev"} and "inv1" not in c.holds.window_released
    assert "inv1" not in c.holds.backoff


async def test_discharge_with_a_failed_window_read_still_latches(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    await at(c, freezer, WINDOW_AT)
    assert switch_writes(native_transport) == [ON]
    saved = [native_transport.holding.pop(43141 + n) for n in range(30)]
    battery(native_transport, -2000)
    await at(c, freezer, WINDOW_AT + timedelta(minutes=1))
    assert switch_writes(native_transport) == [ON, OFF] and causes(c) == {"ev"}
    assert c.holds.window_released["inv1"][3]
    native_transport.set_holding(43141, saved)
    battery(native_transport, 0)
    await replan(c)
    await at(c, freezer, WINDOW_AT + timedelta(minutes=2))
    assert switch_writes(native_transport) == [ON, OFF] and causes(c) == {"ev"}


async def test_a_latched_occurrence_outlives_a_changed_window(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    """Discharge latched for a 05:30 end still bars a release after the window moves."""
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    state = c.authority.state
    assert state is not None
    c.holds.window_released["inv1"] = (
        WINDOW_AT + timedelta(hours=7), state.epoch, state.store_id, True)
    await at(c, freezer, WINDOW_AT)
    assert switch_writes(native_transport) == [] and causes(c) == {"ev"}


# --- the cell safety check under the window release (#959, ADR-0019) ----------


STOP_END = datetime(2026, 12, 21, 5, 35, tzinfo=UTC)  # 5 minutes after the window


async def cell_stop(c: SparkCoordinator) -> str:
    """A real stop in the check's own record, as the loop records one; its bank id.

    The loop's own looks are closed first, as an unload does: their timer fires
    on the frozen clock's moves and would race this test's own ticks and cuts.
    The check's own question and its cut stay real.
    """
    await c.cells.async_stop()
    inverter = c.native.inverters["inv1"]
    c.cells.stops[inverter.bank_id] = Stop(
        Trigger("cell_high", datetime.now(UTC), "pack_a", 3.7), STOP_END, True)
    return inverter.bank_id


@pytest.mark.parametrize("cause", ["ev", "dispatch"])
async def test_a_cell_stop_before_the_window_keeps_the_hold_for_the_cut(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory, cause: str,
) -> None:
    """No window On while the stop's 0 A isn't verified; nothing is spent or marked."""
    c = writer
    await night(c, monkeypatch, native_transport, freezer, cause=cause)
    # 23:10: a cell runs high and the loop's cut hasn't verified its 0 A yet.
    freezer.move_to(datetime(2026, 12, 20, 23, 10, tzinfo=UTC))
    bank = await cell_stop(c)
    inverter = c.native.inverters["inv1"]
    assert bank == inverter.bank_id and c.writes.start_refusal(inverter) == "limits"
    await at(c, freezer, WINDOW_AT, cause)
    assert switch_writes(native_transport) == []
    assert native_transport.holding[43007] == OFF and causes(c) == {cause}
    state = c.authority.state
    assert state is not None
    # Asked before the schedule is read or anything is saved: no mark of it anywhere.
    assert all(h.release_refused_since is None and h.release_refused_reason is None
               and not h.pending_release for h in state.holds)
    assert "inv1" not in c.holds.backoff
    reads = [t.address for t in native_transport.traffic if t.op == "read"]
    assert 43141 not in reads[reads.index(43007):]


async def test_a_cell_stop_at_a_verified_zero_never_runs_the_window_release(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    """ADR-0020 needs a resident current above zero, so a verified stop bars the release."""
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    freezer.move_to(datetime(2026, 12, 20, 23, 10, tzinfo=UTC))
    bank = await cell_stop(c)
    assert c.guard is not None
    async with c.guard.lock:
        assert await c.writes.async_cell_cut_locked(bank) == {"inv1": "zero"}
    inverter = c.native.inverters["inv1"]
    assert c.writes.zero_current_verified(inverter)
    assert native_transport.holding[43141] == 0
    native_transport.traffic.clear()
    await at(c, freezer, WINDOW_AT)
    state = c.authority.state
    assert state is not None and not c.holds._plan_charge(inverter, state, WINDOW_AT)
    assert switch_writes(native_transport) == [] and causes(c) == {"ev"}
    assert native_transport.holding[43007] == OFF
    assert "inv1" not in c.holds.window_released


async def test_no_window_release_during_a_stop_with_the_switch_already_on(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    """A stop whose cut hasn't landed: a switch already On retires no hold.

    The hold that came back leaves the switch On, as one formed on a failed window
    read does (#982); the start check isn't asked at that retirement point, so the
    stop itself must bar the window release, verified 0 A or not.
    """
    c = writer
    await night(c, monkeypatch, native_transport, freezer)
    await at(c, freezer, WINDOW_AT)
    assert native_transport.holding[43007] == ON and causes(c) == set()
    saved = [native_transport.holding.pop(43141 + n) for n in range(30)]
    await at(c, freezer, WINDOW_AT + timedelta(minutes=1))
    assert native_transport.holding[43007] == OFF and causes(c) == {"ev"}
    native_transport.set_holding(43141, saved)
    # A cell runs high; the loop's cut hasn't verified its 0 A yet, and the resident
    # current is still the plan's.
    await cell_stop(c)
    # The switch is On again, as when a hold forms while the window read is unknown.
    native_transport.set_holding(43007, [ON])
    await at(c, freezer, WINDOW_AT + timedelta(minutes=2))
    # No retirement without an On write: the hold stands and takes the switch back.
    assert switch_writes(native_transport) == [ON, OFF, OFF]
    assert native_transport.holding[43007] == OFF and causes(c) == {"ev"}
    await at(c, freezer, WINDOW_AT + timedelta(minutes=3))
    assert native_transport.holding[43007] == OFF and causes(c) == {"ev"}


async def test_a_stop_first_seen_at_the_on_write_leaves_no_pending_mark(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory,
) -> None:
    """The limits refusal after the save: the earlier pending_release is restored."""
    c = writer
    await night(c, monkeypatch, native_transport, freezer)

    async def plant() -> None:
        await cell_stop(c)  # a cell runs high between the pending save and the On

    saved = planted_at_the_second_switch_read(c, native_transport, monkeypatch, plant)
    await at(c, freezer, WINDOW_AT)
    assert saved == [True]
    assert switch_writes(native_transport) == []
    assert native_transport.holding[43007] == OFF and causes(c) == {"ev"}
    state = c.authority.state
    assert state is not None
    assert all(h.release_refused_since is None and h.release_refused_reason is None
               and not h.pending_release for h in state.holds)
    assert "inv1" not in c.holds.backoff
    assert "inv1" not in c.holds.window_released


@pytest.mark.parametrize("cause", ["ev", "dispatch"])
async def test_a_cell_stop_after_the_release_keeps_the_switch_on_until_discharge(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, freezer: FrozenDateTimeFactory, cause: str,
) -> None:
    """The occurrence marker outranks the stop's cut; discharge still holds again."""
    c = writer
    notice = await night(c, monkeypatch, native_transport, freezer, cause=cause)
    await at(c, freezer, WINDOW_AT, cause)
    assert native_transport.holding[43007] == ON and causes(c) == set()
    bank = await cell_stop(c)
    assert c.guard is not None
    async with c.guard.lock:
        assert await c.writes.async_cell_cut_locked(bank) == {"inv1": "zero"}
    # The cut is the check's only write: the switch stays On for the occurrence.
    assert native_transport.holding[43141] == 0 and native_transport.holding[43007] == ON
    for minutes in (1, 2, 3):
        await at(c, freezer, WINDOW_AT + timedelta(minutes=minutes), cause)
    assert switch_writes(native_transport) == [ON] and causes(c) == set()
    # Discharge seen after the cut starts a hold again, as after a supply-guard cut.
    battery(native_transport, -2000)
    await at(c, freezer, WINDOW_AT + timedelta(minutes=4), cause)
    assert switch_writes(native_transport) == [ON, OFF] and causes(c) == {cause}
    assert c.holds.window_released["inv1"][3] and notice.call_count == 1
