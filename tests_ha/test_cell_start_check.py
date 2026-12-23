"""During a cell stop only an inverter at a verified 0 A may be started (#994, #959 D5).

Each place that can start charging, the writes that are never refused, the hold release
that waits, and the move to Observe that leaves the switch Off.
"""
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory

from custom_components.ha_spark.authority_store import HoldRecord, ManualSession
from custom_components.ha_spark.commands import IntentResult
from custom_components.ha_spark.coordinator import SparkCoordinator
from custom_components.ha_spark.native_handover import Handover
from custom_components.ha_spark.native_hold import hold_device
from custom_components.ha_spark.native_power_seam import async_set_power_switch
from custom_components.ha_spark.solis_transport import ReadResult
from custom_components.ha_spark.transitions import TransitionRequest
from tests_ha.fake_solis import FakeSolisDevice, WriteFault
from tests_ha.test_cell_charge_path import (
    CLEAR,
    CURRENT,
    NIGHT,
    NOW,
    OFF,
    ON,
    POWER,
    SLOT1,
    SLOT2,
    ZONE,
    Site,
    block,
    current,
    fault,
    manual,
    outcomes,
    site,
    two_banks,
    two_connections,
    window,
)
from tests_ha.test_native_dated_charge import dated, records
from tests_ha.test_native_export import apply_command, export_clock
from tests_ha.test_native_hold_handover import handed, held
from tests_ha.test_native_hold_handover import window as handover_window
from tests_ha.test_native_write import hass_config_dir, hass_storage, writer

__all__ = ["export_clock", "hass_config_dir", "hass_storage", "site", "writer"]

PROOFS = [("verified", True), ("failed cut", False), ("reconnect", False), ("polled", False)]
proofs = pytest.mark.parametrize(("proof", "allowed"), PROOFS)


async def stop(site: Site, proof: str) -> None:
    """A stop whose inverter is at a verified 0 A, or looks close to it but isn't."""
    await site.begin()
    if proof == "failed cut":
        permission = site.one.input.pop(33132)
        assert await site.cut() == {"inv1": "failed"}
        site.one.set_input(33132, [permission])
    else:
        assert await site.cut() == {"inv1": "zero"}
    if proof == "reconnect":
        await site.reconnect()
    elif proof == "polled":
        site.one.set_holding(CURRENT, [300])
        await site.poll()
    assert site.verified() is (proof == "verified")
    site.one.traffic.clear()


async def hold(site: Site, *, ended: bool = True, **updates: Any) -> None:
    """A confirmed dispatch hold of ours, with the switch Off."""
    now = datetime.now(UTC)
    device = hold_device(site.c.native.inverters["inv1"])
    end = now - timedelta(minutes=1) if ended else now + timedelta(hours=3)
    site.one.set_holding(POWER, [OFF])
    await site.set(holds=(HoldRecord(cause="dispatch", started_at=now - timedelta(hours=1),
                                     confirmed=True, device=device, trusted_end=end),), **updates)


def holds(site: Site) -> tuple[HoldRecord, ...]:
    state = site.c.authority.state
    assert state is not None
    return state.holds


async def tick(site: Site) -> None:
    await site.c.holds.async_reconcile(datetime.now(UTC))


async def power(site: Site, on: bool) -> IntentResult:
    return await async_set_power_switch(site.c, "inv1", on, epoch=site.epoch)


# --- On from a hold release ----------------------------------------------------


@pytest.mark.parametrize("mode", ["optimise", "protect"])
@proofs
async def test_a_hold_release_needs_a_verified_zero(
    site: Site, mode: str, proof: str, allowed: bool,
) -> None:
    """In Protect nothing compares the current on a release, so only this check does."""
    await site.set(committed_mode="optimise")
    await stop(site, proof)
    await hold(site, committed_mode=mode)
    if mode == "optimise" and allowed:
        await site.apply(window(30))
        site.writes()
    before = holds(site)
    for _ in range(4):
        await tick(site)
    if allowed:
        assert site.writes() == [("inv1", POWER, (ON,))]
        assert holds(site) == ()
    else:
        assert site.writes() == []
        assert [h.model_copy(update={"pending_release": False}) for h in holds(site)] == [
            h.model_copy(update={"evidence_stale_since": holds(site)[0].evidence_stale_since})
            for h in before]
    assert site.c.holds.backoff == {}


async def test_a_refused_release_reads_no_schedule_and_saves_nothing(
    site: Site, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await stop(site, "failed cut")
    await hold(site)
    await tick(site)
    saves: list[Any] = []
    save = site.c.authority.async_save

    async def recorded(state: Any) -> bool:
        saves.append(state)
        return await save(state)

    monkeypatch.setattr(site.c.authority, "async_save", recorded)
    site.one.traffic.clear()
    await tick(site)
    assert saves == []
    assert [t.address for t in site.one.traffic if t.address in (CURRENT, POWER)] == [POWER]


async def test_the_proof_is_asked_again_at_the_on_write(
    site: Site, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await stop(site, "verified")
    await hold(site, committed_mode="protect")
    restoration = site.c.holds._restoration

    async def lost(*args: Any, **kwargs: Any) -> bool:
        ready = await restoration(*args, **kwargs)
        site.c.writes.zero_contradicted.add("inv1")
        return ready

    monkeypatch.setattr(site.c.holds, "_restoration", lost)
    await tick(site)
    assert site.writes() == [] and len(holds(site)) == 1
    assert site.c.holds.backoff == {}


async def test_a_release_sees_a_current_raised_at_the_inverter_since_the_last_poll(
    site: Site,
) -> None:
    """In Protect the schedule read accepts any current; the 0 A proof does not."""
    await stop(site, "verified")
    await hold(site, committed_mode="protect")
    await site.poll()  # fresh, so the tick below doesn't poll again before the release
    site.one.set_holding(CURRENT, [300])
    await tick(site)
    assert site.writes() == [] and len(holds(site)) == 1
    assert not site.verified() and site.c.holds.backoff == {}


async def test_a_waiting_release_goes_on_after_the_stop(site: Site) -> None:
    await site.apply(window(30))
    await stop(site, "failed cut")
    await hold(site)
    await site.apply(window(30))  # this epoch's plan, which reaches 0 A by itself
    site.one.connection_epoch += 1
    await site.c.async_reprobe("inv1")
    site.one.traffic.clear()
    for _ in range(4):
        await tick(site)
    assert site.writes() == [] and site.c.holds.backoff == {}
    await site.end()
    await tick(site)
    assert site.writes() == [("inv1", POWER, (ON,))] and holds(site) == ()


@pytest.mark.parametrize("during", [True, False])
async def test_a_release_in_fallback_waits_for_the_schedule_without_a_backoff(
    site: Site, during: bool,
) -> None:
    c = site.c
    await site.lose_addon()
    state = c.authority.state
    assert state is not None and c.fallback.in_force()
    device = hold_device(c.native.inverters["inv1"])
    site.one.set_holding(POWER, [OFF])
    assert await c.authority.async_save(state.model_copy(update={"holds": (HoldRecord(
        cause="dispatch", started_at=NOW, confirmed=True, device=device,
        trusted_end=NOW - timedelta(minutes=1)),)}))
    await site.begin()
    assert await site.cut() == {"inv1": "zero"}
    if not during:
        await c.fallback.async_evaluate(datetime.now(UTC))
        await site.end()
    site.writes()
    for _ in range(4):
        await tick(site)
    assert site.writes() == [] and len(holds(site)) == 1
    assert c.holds.backoff == {} and holds(site)[0].release_refused_since is None
    await c.fallback.async_evaluate(datetime.now(UTC))
    site.writes()
    await tick(site)
    assert site.writes() == [("inv1", POWER, (ON,))] and holds(site) == ()
    assert site.one.holding[CURRENT] == (0 if during else 200)


@pytest.mark.parametrize("case", ["never verified", "slot 1 unreadable"])
async def test_other_failed_releases_still_count(site: Site, case: str) -> None:
    """Only the cell stop's own refusals are free: today's failures keep their backoff."""
    c = site.c
    if case == "never verified":
        await site.lose_addon()
        c.writes.verified_fallback.clear()
        state = c.authority.state
        assert state is not None
        site.one.set_holding(POWER, [OFF])
        assert await c.authority.async_save(state.model_copy(update={"holds": (HoldRecord(
            cause="dispatch", started_at=NOW, confirmed=True, trusted_end=NOW,
            device=hold_device(c.native.inverters["inv1"])),)}))
    else:
        await stop(site, "verified")
        await hold(site, committed_mode="protect")
        del site.one.holding[43170]
    await tick(site)
    assert c.holds.backoff["inv1"][0] == 1
    assert holds(site)[0].release_refused_reason == "schedule_unverified"


# --- a dated arm, and its handover ------------------------------------------------


@proofs
async def test_a_dated_arm_needs_a_verified_zero_and_a_refusal_keeps_the_old_record(
    site: Site, monkeypatch: pytest.MonkeyPatch, proof: str, allowed: bool,
) -> None:
    assert outcomes(await site.apply(current(30), dated())) == [
        ("unchanged", None, 30), ("applied", None, None)]
    old = records(site.c)
    face = block(site.one, SLOT2)
    assert face[:4] == [13, 0, 14, 0] and old[0][3] == "armed"
    await stop(site, proof)
    saves: list[Any] = []
    save = site.c.authority.async_save

    async def recorded(state: Any) -> bool:
        saves.append(state)
        return await save(state)

    monkeypatch.setattr(site.c.authority, "async_save", recorded)
    later = dated(NOW + timedelta(hours=3), NOW + timedelta(hours=4))
    result = (await site.apply(later)).intents[0]
    assert bool(saves) is allowed  # a refusal here never touches the record
    if allowed:
        assert result.outcome == "applied"
        assert site.writes() == [("inv1", SLOT2, (15, 0, 16, 0, 0, 0, 0, 0))]
        assert records(site.c)[0][1] == NOW + timedelta(hours=3)
    else:
        assert (result.outcome, result.reason) == ("refused", "limits")
        assert site.writes() == []
        assert records(site.c) == old and block(site.one, SLOT2) == face
    assert site.c.writes.last_apply is not None and site.c.writes.last_apply[2]


@pytest.mark.parametrize("armed", [False, True])
@pytest.mark.parametrize("lost", ["reconnect", "contradicted"])
async def test_a_dated_arm_is_checked_after_the_take_back(
    site: Site, monkeypatch: pytest.MonkeyPatch, lost: str, armed: bool,
) -> None:
    if armed:
        await site.apply(current(30), dated())
    await stop(site, "verified")
    old, face = records(site.c), block(site.one, SLOT2)
    assert len(old) == armed

    async def take_back(*args: Any, **kwargs: Any) -> bool:
        if lost == "reconnect":
            site.one.connection_epoch += 1
            site.c.native.epochs["inv1"] = site.one.connection_epoch  # validated again
        else:
            site.c.writes.zero_contradicted.add("inv1")
        return True

    monkeypatch.setattr(site.c.holds, "async_take_back_locked", take_back)
    later = dated(NOW + timedelta(hours=3), NOW + timedelta(hours=4))
    result = (await site.apply(later)).intents[0]
    assert (result.outcome, result.reason) == ("refused", "limits")
    assert site.writes() == []
    # The record goes back too: the resident window still ends when it did.
    assert records(site.c) == old and block(site.one, SLOT2) == face


async def test_a_dated_window_with_an_all_zero_face_is_not_a_start(site: Site) -> None:
    """Midnight to midnight is all zeros in Slot 2, which is a clear."""
    site.one.set_holding(SLOT2, [13, 0, 14, 0, 0, 0, 0, 0])
    await stop(site, "failed cut")
    midnight = datetime(2026, 11, 3, tzinfo=UTC)
    result = (await site.apply(dated(midnight, midnight + timedelta(days=1)))).intents[0]
    assert result.reason != "limits"


async def test_an_unchanged_dated_window_and_its_clear_need_no_proof(site: Site) -> None:
    await site.apply(current(30), dated())
    await stop(site, "failed cut")
    await site.set()  # a new epoch replaces the record; the resident face is the same
    assert (await site.apply(dated())).intents[0].outcome == "unchanged"
    assert records(site.c)[0][3] == "armed" and site.writes() == []
    none = {"kind": "dated_charge", "inverter_id": "inv1", "request": "none"}
    assert (await site.apply(none)).intents[0].outcome == "applied"
    assert site.writes() == [("inv1", SLOT2, CLEAR)] and records(site.c) == []


async def test_a_handover_on_needs_a_verified_zero(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The locks keep a stop from starting mid-arm; the check is still last before the On."""
    await held(writer, monkeypatch, native_transport)
    stopped: set[str] = set()
    writer.writes.cell_stopped = stopped.__contains__
    write = native_transport.write

    async def stop_after_arm(address: int, values: Any, *, device_id: int = 1) -> Any:
        if address == SLOT2:
            stopped.add("bank")
        return await write(address, values, device_id=device_id)

    asked: list[str | None] = []
    check = writer.writes.start_refusal

    def recorded(inverter: Any) -> Any:
        asked.append(check(inverter))
        return asked[-1]

    monkeypatch.setattr(native_transport, "write", stop_after_arm)
    monkeypatch.setattr(writer.writes, "start_refusal", recorded)
    result = await writer._async_dispatch_command(apply_command(writer, [handover_window()]))
    assert (result.intents[0].outcome, result.intents[0].reason) == ("refused", "hold_active")
    assert [t.address for t in native_transport.traffic if t.op == "write"] == [SLOT2]
    assert native_transport.holding[POWER] == OFF and handed(writer) is None
    assert asked[-1] == "limits"


@pytest.mark.parametrize("off", ["applied", "failed"])
async def test_the_cut_takes_a_handed_over_switch_back_first(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, off: str,
) -> None:
    await held(writer, monkeypatch, native_transport)
    applied = await writer._async_dispatch_command(apply_command(writer, [handover_window()]))
    assert applied.intents[0].outcome == "applied" and native_transport.holding[POWER] == ON
    writer.writes.cell_stopped = lambda bank: True
    native_transport.traffic.clear()
    if off == "failed":
        native_transport.inject_write_fault(WriteFault("silent_noop"), address=POWER)
    assert writer.guard is not None
    async with writer.guard.lock:
        assert await writer.writes.async_cell_cut_locked("bank") == {"inv1": "zero"}
    assert [(t.address, t.payload) for t in native_transport.traffic if t.op == "write"] == [
        (POWER, (OFF,)), (CURRENT, (0,))]
    assert native_transport.holding[POWER] == (OFF if off == "applied" else ON)
    assert (handed(writer) is None) is (off == "applied")
    # A failed Off stays owed: the hold's own tick writes it, never an On.
    native_transport.traffic.clear()
    await writer.holds.async_reconcile(datetime.now(UTC))
    assert native_transport.holding[POWER] == OFF and handed(writer) is None


# --- owner time edits, and what is never refused ------------------------------------


@pytest.mark.parametrize(("mode", "session"), [
    ("observe", None), ("protect", None), ("optimise", manual(True)),
])
@proofs
async def test_an_owner_time_edit_needs_a_verified_zero(
    site: Site, mode: str, session: ManualSession | None, proof: str, allowed: bool,
) -> None:
    await stop(site, proof)
    await site.set(committed_mode=mode, manual_session=session)
    result = await site.edit([22, 0], offset=0)
    if allowed:
        assert result.outcome == "applied"
        assert site.writes() == [("inv1", SLOT1, (22, 0, 5, 30, 0, 0, 0, 0))]
    else:
        assert (result.outcome, result.reason) == ("refused", "limits")
        assert site.writes() == []
    # The same time again changes nothing, so it is never refused.
    same = await site.edit(block(site.one, SLOT1)[:2], offset=0)
    assert same.outcome == "unchanged"


async def test_a_time_edit_is_checked_after_its_last_read(
    site: Site, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await stop(site, "verified")
    await site.set(committed_mode="protect")
    permission, read = site.c.writes.read_grid_charge_permission, site.one.read_holding
    permitted = False

    async def permit(*args: Any) -> int | None:
        nonlocal permitted
        permitted = True
        return await permission(*args)

    async def lose(address: int, count: int, *, device_id: int = 1) -> ReadResult:
        if address == SLOT1 and permitted:
            site.c.writes.zero_contradicted.add("inv1")
        return await read(address, count, device_id=device_id)

    monkeypatch.setattr(site.c.writes, "read_grid_charge_permission", permit)
    monkeypatch.setattr(site.one, "read_holding", lose)
    result = await site.edit([22, 0], offset=0)
    assert (result.outcome, result.reason) == ("refused", "limits")
    assert permitted and not site.verified() and site.writes() == []


async def test_manual_control_without_protection_is_not_checked(site: Site) -> None:
    await stop(site, "failed cut")
    await site.set(manual_session=manual(False))
    assert (await site.edit([22, 0], offset=0)).outcome == "applied"
    site.one.set_holding(POWER, [OFF])
    assert (await power(site, True)).outcome == "applied"
    assert site.writes() == [("inv1", SLOT1, (22, 0, 5, 30, 0, 0, 0, 0)), ("inv1", POWER, (ON,))]


async def test_clears_discharge_edits_and_off_are_never_refused(site: Site) -> None:
    site.one.set_holding(SLOT1, [0, 0, 5, 30, 1, 0, 2, 0])
    site.one.set_holding(43142, [100])
    await stop(site, "failed cut")
    await site.set(manual_session=manual(True))
    # A discharge edit rewrites the whole block with the charge half it found.
    assert (await site.edit([1, 30], offset=4, control="discharge")).outcome == "applied"
    assert (await site.edit(5, control="discharge")).outcome == "applied"
    # The last non-zero time of a charge half going to zero is a clear.
    assert (await site.edit([0, 0], offset=2)).outcome == "applied"
    await site.set(committed_mode="observe", manual_session=None)
    assert (await power(site, False)).outcome == "applied"
    assert site.writes() == [
        ("inv1", SLOT1, (0, 0, 5, 30, 1, 30, 2, 0)), ("inv1", 43142, (50,)),
        ("inv1", SLOT1, (0, 0, 0, 0, 1, 30, 2, 0)), ("inv1", POWER, (OFF,))]


@pytest.mark.parametrize("transient", [False, True])
async def test_an_export_clear_keeps_the_charge_half_and_is_never_refused(
    site: Site, monkeypatch: pytest.MonkeyPatch, transient: bool,
) -> None:
    """A glitch that reads the block as zeros must not make the clear look like a new face."""
    site.one.set_holding(SLOT1, [*NIGHT[:4], 1, 0, 2, 0])
    await stop(site, "failed cut")
    read, blocks = site.one.read_holding, 0

    async def glitch(address: int, count: int, *, device_id: int = 1) -> ReadResult:
        nonlocal blocks
        result = await read(address, count, device_id=device_id)
        blocks += address == SLOT1
        return ReadResult(0.04, CLEAR) if transient and address == SLOT1 and blocks == 2 else (
            result)

    monkeypatch.setattr(site.one, "read_holding", glitch)
    none = {"kind": "export", "inverter_id": "inv1", "request": "none"}
    assert (await site.apply(none)).intents[0].outcome == "applied"
    assert site.writes() == [("inv1", SLOT1, tuple(NIGHT))]


# --- the power select ---------------------------------------------------------------


async def test_the_power_select_refuses_on_in_observe_for_the_whole_stop(site: Site) -> None:
    site.one.set_holding(POWER, [OFF])
    await site.set(committed_mode="observe")
    await site.begin()
    assert (await power(site, True)).reason == "limits"
    assert (await site.edit(25)).written_a == 0
    assert site.verified()
    refused = await power(site, True)  # verified or not: nothing cuts in Observe
    assert (refused.outcome, refused.reason) == ("refused", "limits")
    assert site.writes() == [("inv1", CURRENT, (0,))]
    await site.end()
    assert (await power(site, True)).outcome == "applied"
    assert site.writes() == [("inv1", POWER, (ON,))]


async def test_the_power_select_sees_a_stop_that_begins_during_its_read(
    site: Site, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The select holds the bus lock only, so a stop can begin while it reads the switch."""
    site.one.set_holding(POWER, [OFF])
    await site.set(committed_mode="observe")
    read = site.one.read_holding

    async def begin(address: int, count: int, *, device_id: int = 1) -> ReadResult:
        site.stopped.add("bank")
        return await read(address, count, device_id=device_id)

    monkeypatch.setattr(site.one, "read_holding", begin)
    result = await power(site, True)
    assert (result.outcome, result.reason) == ("refused", "limits")
    assert site.stopped and site.writes() == []


# --- the move to Observe ----------------------------------------------------------------


def mode(site: Site) -> tuple[str, bool]:
    state = site.c.authority.state
    assert state is not None
    return state.committed_mode, state.transition is not None


@pytest.mark.parametrize("slot1", ["readable", "unreadable"])
async def test_a_move_to_observe_leaves_an_unproven_inverter_off(
    site: Site, slot1: str,
) -> None:
    c = site.c
    await stop(site, "failed cut")
    await hold(site, ended=False, committed_mode="protect")
    c.writes.handovers["inv1"] = Handover(NOW, NOW + timedelta(minutes=30), 80.0, site.epoch, 0,
                                          NOW)
    c.writes.off_owed.add("inv1")
    if slot1 == "unreadable":
        del site.one.holding[SLOT1]
    await site.request("observe")
    assert mode(site) == ("observe", False)
    assert site.writes() == [] and site.one.holding[POWER] == OFF
    assert holds(site) == () and c.writes.handovers == {} and c.writes.off_owed == set()
    assert len(site.notices) == 1
    assert "inv1 was left Off" in site.notices[0]
    assert "You can turn it on after that" in site.notices[0]
    assert (await power(site, True)).reason == "limits"
    await site.end()
    assert (await power(site, True)).outcome == "applied"
    # A later stop and move tells the owner again.
    await site.set(committed_mode="protect")
    await site.begin()
    await hold(site, ended=False)
    await site.request("observe")
    assert len(site.notices) == 2


async def test_a_move_from_optimise_with_a_failing_cut_leaves_the_switch_off(site: Site) -> None:
    await stop(site, "failed cut")
    await hold(site, ended=False)
    del site.one.input[33132]
    await site.request("observe")
    assert mode(site) == ("observe", False)
    assert site.writes() == [] and site.one.holding[POWER] == OFF
    # The other notice is the schedule that the missing permission refused.
    assert ["was left Off" in notice for notice in site.notices] == [False, True]


@pytest.mark.parametrize("stopped", [False, True])
@pytest.mark.parametrize("kind", ["exception", "silent_noop"])
async def test_a_move_from_optimise_completes_when_the_zero_write_fails(
    site: Site, kind: str, stopped: bool,
) -> None:
    """Only a stop makes the starting schedule write a current that is already resident."""
    site.one.set_holding(CURRENT, [200])
    await hold(site, ended=False)
    if stopped:
        await site.begin()
    fault(site.one, CURRENT, kind, times=99)
    if stopped:
        assert await site.cut() == {"inv1": "failed"}
    await site.request("observe")
    assert mode(site) == ("observe", False) and holds(site) == ()
    assert site.one.holding[POWER] == (OFF if stopped else ON)
    assert ["was left Off" in notice for notice in site.notices] == [False, True] * stopped
    if stopped:
        assert "did not write the fallback charging schedule: inv1: " in site.notices[0]


@two_banks
@pytest.mark.parametrize("requested", [False, True])
async def test_one_failed_zero_does_not_hold_up_its_peers_move(
    site: Site, requested: bool,
) -> None:
    for device in site.devices.values():
        device.set_holding(CURRENT, [200])
    if requested:
        await site.apply(current(20), current(20, "inv2"))
    await site.begin()
    fault(site.one, CURRENT, times=99)
    await site.request("observe")
    assert mode(site) == ("observe", False)
    assert "inv1: " in site.notices[0]


@two_banks
async def test_a_peer_with_no_stop_still_waits_for_its_own_failed_write(site: Site) -> None:
    site.devices["inv2"].set_holding(CURRENT, [300])
    await site.begin()
    fault(site.devices["inv2"], CURRENT, times=99)
    await site.request("observe")
    assert site.verified() and mode(site) == ("optimise", True)


@two_connections
async def test_a_failed_zero_excuses_nothing_on_another_connection(site: Site) -> None:
    site.devices["inv2"].set_holding(CURRENT, [300])
    await site.begin()
    for device in site.devices.values():
        fault(device, CURRENT, times=99)
    await site.request("observe")
    assert not site.verified() and mode(site) == ("optimise", True)


async def test_any_other_failed_schedule_write_still_waits(site: Site) -> None:
    """No stop: the resident 30 A must become the schedule's 20 A, and that write fails."""
    fault(site.one, CURRENT, times=99)
    await site.request("observe")
    assert mode(site) == ("optimise", True)


async def test_a_failed_schedule_time_at_a_verified_zero_still_waits(site: Site) -> None:
    site.one.set_holding(SLOT1, [1, 0, 2, 0, 0, 0, 0, 0])
    await stop(site, "verified")
    fault(site.one, SLOT1, times=99)
    await site.request("observe")
    assert site.verified() and mode(site) == ("optimise", True)


async def test_a_move_to_protect_still_waits_for_a_failed_zero(site: Site) -> None:
    site.one.set_holding(CURRENT, [200])
    await site.begin()
    fault(site.one, CURRENT, times=99)
    await site.request("protect")
    assert mode(site) == ("optimise", True)


async def test_a_move_to_observe_does_not_wait_for_an_old_backoff(site: Site) -> None:
    await stop(site, "failed cut")
    await hold(site, ended=False, committed_mode="protect")
    site.c.holds.backoff["inv1"] = 5, datetime.now(UTC)
    await site.request("observe")
    assert mode(site) == ("observe", False) and holds(site) == ()
    assert site.writes() == [] and site.one.holding[POWER] == OFF
    assert len(site.notices) == 1 and site.c.holds.backoff == {}


async def test_asking_for_observe_again_during_a_cell_stop_leaves_the_switch_off(
    site: Site,
) -> None:
    """The owner's second request (#1042) meets the same start check as the first."""
    await stop(site, "verified")
    await hold(site, ended=False, committed_mode="protect")
    word = site.one.holding.pop(POWER)
    await site.request("observe")
    assert mode(site) == ("protect", True)
    site.one.set_holding(POWER, [word])
    site.c.writes.zero_contradicted.add("inv1")
    await site.request("observe")
    assert mode(site) == ("observe", False) and holds(site) == ()
    assert site.writes() == [] and site.one.holding[POWER] == OFF


async def test_an_old_backoff_still_holds_every_other_release(site: Site) -> None:
    await stop(site, "verified")
    await hold(site, ended=False, committed_mode="protect")
    site.c.holds.backoff["inv1"] = 5, datetime.now(UTC)
    await site.request("observe")
    assert mode(site) == ("protect", True) and len(holds(site)) == 1
    assert site.writes() == [] and site.notices == []


@pytest.mark.parametrize("stopped", [False, True])
async def test_a_failing_off_on_a_handed_over_inverter_never_stalls_the_move(
    writer: SparkCoordinator, native_transport: FakeSolisDevice,
    monkeypatch: pytest.MonkeyPatch, stopped: bool,
) -> None:
    """Toward Observe the take-back is refused, not failed, so no write waits for that Off."""
    await held(writer, monkeypatch, native_transport)
    await writer._async_dispatch_command(apply_command(writer, [handover_window()]))
    assert native_transport.holding[POWER] == ON
    writer.writes.cell_stopped = lambda bank: stopped
    native_transport.inject_write_fault(WriteFault("silent_noop"), address=POWER, times=99)
    # The stop has not cut yet, so the starting schedule is what takes the current to 0 A.
    writer.hass.config_entries.async_update_entry(writer.entry, options={
        **writer.entry.options, "fallback": {
            "window_start": "23:30", "window_end": "05:30", "currents": {"inv1": 20}}})
    native_transport.traffic.clear()
    monkeypatch.setattr(writer.soc, "all_trusted", True, raising=False)
    monkeypatch.setattr(writer.soc, "recovered", True, raising=False)
    monkeypatch.setattr(writer.soc, "source_in_use", lambda bank: "inverter", raising=False)
    decision = await writer.control.async_request(
        TransitionRequest(target="observe"), now=datetime.now(UTC), zone=ZONE)
    assert decision.refusal is None
    state = writer.authority.state
    assert state is not None and (state.committed_mode, state.transition) == ("observe", None)
    assert state.holds == () and state.dated_charges == ()
    written = [(t.address, t.payload) for t in native_transport.traffic if t.op == "write"]
    assert native_transport.holding[CURRENT] == (0 if stopped else 200)
    assert (SLOT2, CLEAR) in written and POWER not in [address for address, _ in written]


async def test_a_move_to_observe_at_a_verified_zero_turns_on_as_today(site: Site) -> None:
    await stop(site, "verified")
    await hold(site, ended=False, committed_mode="protect")
    await site.request("observe")
    assert mode(site) == ("observe", False) and holds(site) == ()
    assert site.writes() == [("inv1", POWER, (ON,))] and site.notices == []


async def test_a_move_to_observe_with_the_switch_already_on(site: Site) -> None:
    await stop(site, "failed cut")
    await hold(site, ended=False, committed_mode="protect")
    site.one.set_holding(POWER, [ON])
    await site.request("observe")
    assert mode(site) == ("observe", False) and holds(site) == ()
    assert site.writes() == [] and site.notices == []


async def test_a_move_to_observe_with_an_unreadable_switch_still_waits(site: Site) -> None:
    await stop(site, "failed cut")
    await hold(site, ended=False, committed_mode="protect")
    del site.one.holding[POWER]
    await site.request("observe")
    assert mode(site) == ("protect", True) and len(holds(site)) == 1
    assert site.writes() == [] and site.notices == []
    assert site.c.holds.backoff["inv1"][0] == 1
    assert holds(site)[0].release_refused_reason == "switch_unreadable"


async def test_a_failed_save_leaves_the_move_unfinished_and_says_nothing(
    site: Site, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await stop(site, "failed cut")
    await hold(site, ended=False, committed_mode="protect")
    handover = Handover(NOW, NOW + timedelta(minutes=30), 80.0, site.epoch, 0, NOW)
    site.c.writes.handovers["inv1"] = handover
    replace = site.c.holds._replace

    async def refuse(inverter: Any, rows: Any, expected: Any) -> bool:
        return False if not rows else await replace(inverter, rows, expected)

    monkeypatch.setattr(site.c.holds, "_replace", refuse)
    await site.request("observe")
    assert mode(site) == ("protect", True) and len(holds(site)) == 1
    assert site.c.writes.handovers == {"inv1": handover}
    assert site.writes() == [] and site.notices == []


async def test_manual_control_without_protection_releases_the_hold_as_today(
    site: Site,
) -> None:
    await stop(site, "failed cut")
    await hold(site, ended=False, committed_mode="protect")
    await site.request("manual", keep_protection=False)
    assert holds(site) == () and site.writes() == [("inv1", POWER, (ON,))]


async def test_a_hold_still_turns_off_during_a_stop(
    site: Site, freezer: FrozenDateTimeFactory,
) -> None:
    await stop(site, "failed cut")
    freezer.tick(timedelta(seconds=1))
    site.c.hass.states.async_set("sensor.ev", "charging")
    await tick(site)
    assert site.writes() == [("inv1", POWER, (OFF,))]
    assert [h.confirmed for h in holds(site)] == [True]
