"""A cell stop on the charge path (#994, #959 D5): the 0 A clamp, the guard, the cut, recovery.

``Site.stopped`` stands in for the loop that #995 adds. Every write is recorded in order,
and each one the inverter took must have been read back before the next.
"""
import asyncio
from collections.abc import Iterable
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from pydantic import JsonValue
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.ha_spark import guard_loop, native_power, native_write, supply_guard
from custom_components.ha_spark.authority_store import FallbackState, ManualSession, Transition
from custom_components.ha_spark.channel import Outcome
from custom_components.ha_spark.commands import (
    ChargeCurrentLimit,
    Command,
    CommandResult,
    IntentResult,
)
from custom_components.ha_spark.coordinator import SparkCoordinator
from custom_components.ha_spark.native_write import CellCut
from custom_components.ha_spark.solis_frames import FRAMES
from custom_components.ha_spark.solis_transport import ReadResult
from custom_components.ha_spark.transitions import TransitionRequest
from tests_ha.fake_solis import FakeSolisDevice, WriteFault
from tests_ha.test_guard_writer import cut, evaluate_once, guarded, live_addon
from tests_ha.test_native_device import native_entry
from tests_ha.test_native_fallback import frame
from tests_ha.test_native_write import hass_config_dir, hass_storage
from tests_ha.test_topology_flow import STORED_TOPOLOGY

__all__ = ["guarded", "hass_config_dir", "hass_storage", "live_addon"]

NOW = datetime(2026, 11, 2, 12, tzinfo=UTC)
ZONE = ZoneInfo("Europe/London")
CURRENT, SLOT1, SLOT2, SLOT3, POWER = 43141, 43143, 43153, 43163, 43007
ON, OFF = 190, 222
NIGHT = [23, 30, 5, 30, 0, 0, 0, 0]
CLEAR = (0,) * 8
CHARGE_FRAME = tuple(f for f in FRAMES if f.key == "holding_43141")
CLOCK_FRAME = tuple(f for f in FRAMES if f.key == "input_33022")
Write = tuple[str, int, tuple[int, ...]]


class Site:
    """An integration-owned site in Optimise, with one fake inverter per unit."""

    def __init__(self, c: SparkCoordinator, devices: dict[str, FakeSolisDevice]) -> None:
        self.c = c
        self.devices = devices
        self.stopped: set[str] = set()
        self.notices: list[str] = []
        self.trusted = True
        self.sequence = 0
        c.writes.cell_stopped = self.stopped.__contains__

    @property
    def one(self) -> FakeSolisDevice:
        return self.devices["inv1"]

    @property
    def epoch(self) -> int:
        state = self.c.authority.state
        assert state is not None
        return state.epoch

    def writes(self, *, read_back: bool = True) -> list[Write]:
        """Every write so far in order, and forget them."""
        rows, traffic = [], self.one.traffic
        for index, item in enumerate(traffic):
            if item.op != "write":
                continue
            assert isinstance(item.payload, tuple)
            rows.append((f"inv{item.device_id}", item.address, item.payload))
            following: list[Any] = []
            for later in traffic[index + 1:]:
                if later.op == "write":
                    break
                following.append(later)
            assert not read_back or any(
                r.device_id == item.device_id and r.bank == item.bank
                and r.address <= item.address < r.address + r.payload for r in following)
        traffic.clear()
        return rows

    async def set(self, **updates: Any) -> None:
        """Save an authority state with a new epoch, as every mode change does."""
        state = self.c.authority.state
        assert state is not None
        assert await self.c.authority.async_save(
            state.model_copy(update={"epoch": state.epoch + 1, **updates}))

    async def request(self, target: str, **extra: Any) -> None:
        decision = await self.c.control.async_request(
            TransitionRequest.model_validate({"target": target, **extra}),
            now=datetime.now(UTC), zone=ZONE)
        assert decision.refusal is None, decision

    async def apply(self, *intents: dict[str, Any]) -> CommandResult:
        # A dated window needs a fresh poll of the clock on this connection.
        await self.c.native.async_refresh(
            self.c.native.inverters["inv1"], CLOCK_FRAME, datetime.now(UTC), 0)
        self.sequence += 1
        return await self.c._async_dispatch_command(Command(
            session_id="test", sequence=self.sequence, epoch=self.epoch, kind="apply",
            payload={"intents": [cast(JsonValue, intent) for intent in intents]}))

    async def edit(self, value: float | list[int], *, offset: int | None = None,
                   control: str = "charge") -> IntentResult:
        return await self.c.writes.async_entity(
            "inv1", control, value, epoch=self.epoch, offset=offset)

    async def begin(self, bank: str = "bank") -> None:
        """What #995 does when a stop starts, before its first cut."""
        assert self.c.guard is not None
        async with self.c.guard.lock:
            self.stopped.add(bank)
            self.c.fallback.forget_verified(bank)

    async def end(self, bank: str = "bank") -> None:
        assert self.c.guard is not None
        async with self.c.guard.lock:
            self.stopped.discard(bank)
            self.c.fallback.forget_verified(bank)

    async def cut(self, bank: str = "bank") -> dict[str, CellCut]:
        assert self.c.guard is not None
        async with self.c.guard.lock:
            return await self.c.writes.async_cell_cut_locked(bank)

    async def poll(self, inverter_id: str = "inv1") -> None:
        """One real poll of the charge block, whatever it reads."""
        await self.c.native.async_refresh(
            self.c.native.inverters[inverter_id], CHARGE_FRAME, datetime.now(UTC), 0)

    def verified(self, inverter_id: str = "inv1") -> bool:
        return self.c.writes.zero_current_verified(self.c.native.inverters[inverter_id])

    async def reconnect(self) -> None:
        self.one.connection_epoch += 1
        await self.c.async_reprobe("inv1")
        self.one.traffic.clear()

    async def lose_addon(self) -> None:
        self.c._clear_deadline()
        self.c._expire(datetime.now(UTC))
        await self.c.fallback.async_evaluate(datetime.now(UTC))

    async def regain_addon(self, freezer: FrozenDateTimeFactory) -> None:
        self.c.connected = True
        self.c.fallback.observe_outcome(Outcome.COUNTED, datetime.now(UTC))
        freezer.tick(timedelta(minutes=5))
        await self.c.fallback.async_evaluate(datetime.now(UTC))

    @property
    def fallback(self) -> FallbackState:
        state = self.c.authority.state
        assert state is not None
        return state.fallback


@pytest.fixture
async def site(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
    native_transport: FakeSolisDevice, monkeypatch: pytest.MonkeyPatch,
    freezer: FrozenDateTimeFactory, request: pytest.FixtureRequest,
) -> Site:
    """One inverter, or a second one on the same bank, a second bank or a second connection."""
    layout = getattr(request, "param", "one")
    freezer.move_to(NOW)

    async def sleep(seconds: float) -> None:
        pass

    monkeypatch.setattr(native_write, "verify_sleep", sleep)
    monkeypatch.setattr(native_power, "verify_sleep", sleep)
    topology = deepcopy(STORED_TOPOLOGY)
    second_bank = layout in ("two_banks", "two_connections")
    if second_bank:
        topology["banks"][0]["served_load_share_pct"] = 50
        topology["banks"].append({**topology["banks"][0], "id": "bank2"})
    if layout == "two_connections":
        topology["connections"].append({**topology["connections"][0], "id": "grid2"})
        topology["banks"][1]["connection_id"] = "grid2"
        for bank in topology["banks"]:
            bank["served_load_share_pct"] = STORED_TOPOLOGY["banks"][0]["served_load_share_pct"]
    if layout != "one":
        topology["inverters"].append({
            **topology["inverters"][0], "id": "inv2", "transport": "native",
            "bank_id": "bank2" if second_bank else "bank",
            "gateway_host": "gateway.invalid", "gateway_unit_id": 2})

    def ready(device: FakeSolisDevice) -> FakeSolisDevice:
        device.set_identity()
        device.set_read_frames()
        device.set_input(33022, [26, 11, 2, 12, 0, 0])
        device.set_input(33132, frame())
        device.set_holding(POWER, [ON])
        device.set_holding(CURRENT, [300] + [0] * 29)
        device.set_holding(SLOT1, NIGHT)
        return device

    ready(native_transport)
    entry = await native_entry(hass, aioclient_mock, topology=topology)
    ids = [i["id"] for i in topology["inverters"]]
    hass.config_entries.async_update_entry(entry, options={
        **entry.options,
        "gateway_claims": [{"host": "gateway.invalid", "port": 502, "unit_id": n + 1}
                           for n in range(len(ids))],
        "evidence": {"ev_status": {"entity_id": "sensor.ev", "max_age_s": 300},
                     "live_dispatch": {"entity_id": "binary_sensor.dispatch",
                                       "max_age_s": 300}},
        "fallback": {"window_start": "23:30", "window_end": "05:30",
                     "currents": dict.fromkeys(ids, 20)},
    })
    c: SparkCoordinator = entry.runtime_data
    monkeypatch.setattr(c.native, "async_poll", AsyncMock())
    devices = {"inv1": native_transport}
    if layout != "one":
        devices["inv2"] = ready(FakeSolisDevice())
        devices["inv2"].traffic = native_transport.traffic
        monkeypatch.setattr(c.native, "transport", lambda inv: devices[inv.id])
        await c.async_reprobe("inv2")
    assert c.guard is not None and c.guard.boundary_open
    monkeypatch.setattr(c.guard, "allowance_for", lambda bank: None)
    site = Site(c, devices)
    monkeypatch.setattr(c, "soc", SimpleNamespace(
        trusted=lambda bank: site.trusted, increases_allowed=lambda bank: site.trusted,
        bank=lambda bank: SimpleNamespace(value=50.0, trust="trusted", reason="ok", read_at=NOW),
        source_in_use=lambda bank: "inverter",
        snapshot=lambda api_version=8: [], observe=lambda now: None,
        fallback_requested=False, recovery_ready=True, all_trusted=True, recovered=True))
    monkeypatch.setattr("custom_components.ha_spark.notify_target.async_notice",
                        lambda hass, entry, **kwargs: site.notices.append(kwargs["message"]))
    c.hass.states.async_set("sensor.ev", "stopped")
    c.connected = True
    c.control.ready = c.control.startup_complete = True
    c.control.grace_until = NOW - timedelta(seconds=1)
    await site.set(committed_mode="optimise")
    native_transport.traffic.clear()
    return site


two = pytest.mark.parametrize("site", ["same_bank"], indirect=True)
two_banks = pytest.mark.parametrize("site", ["two_banks"], indirect=True)
two_connections = pytest.mark.parametrize("site", ["two_connections"], indirect=True)


def current(amps: float, inverter_id: str = "inv1") -> dict[str, Any]:
    return {"kind": "charge_current_limit", "inverter_id": inverter_id, "current_a": amps}


def window(amps: float, inverter_id: str = "inv1") -> dict[str, Any]:
    return {"kind": "charge_window", "inverter_id": inverter_id, "current_a": amps,
            "start": "23:30", "end": "05:30"}


def outcomes(result: CommandResult) -> list[tuple[str, str | None, float | None]]:
    """A window reports its worst step, and ``unchanged`` counts as worse than ``applied``."""
    return [(r.outcome, r.reason, r.written_a) for r in result.intents]


def block(device: FakeSolisDevice, address: int) -> list[int]:
    return [device.holding[address + n] for n in range(8)]


def fault(device: FakeSolisDevice, address: int, kind: str = "exception",
          times: int = 1) -> None:
    device.inject_write_fault(WriteFault(kind), address=address, times=times)


# --- the default changes nothing ---------------------------------------------


async def test_no_bank_is_stopped_until_a_loop_connects(site: Site) -> None:
    fresh = native_write.NativeChargeBoundary(site.c)
    assert not fresh.cell_limited("bank")
    assert fresh.start_refusal(site.c.native.inverters["inv1"]) is None


# --- the zero, in the plan, fallback and owner clamp --------------------------


async def test_a_plan_current_becomes_a_verified_zero(site: Site) -> None:
    await site.begin()
    assert outcomes(await site.apply(current(30))) == [("applied", None, 0)]
    assert site.writes() == [("inv1", CURRENT, (0,))]
    assert site.verified()
    # The request itself is kept: it is what the guard counts and may restore to.
    assert site.c.guard is not None and site.c.guard.last_requested_a == {"inv1": 30}


async def test_a_plan_window_writes_its_face_once(site: Site) -> None:
    site.one.set_holding(SLOT1, [22, 0, 4, 0, 0, 0, 0, 0])
    await site.begin()
    assert outcomes(await site.apply(window(30))) == [("unchanged", None, 0)]
    # The live face goes first, then the current, and only then the new face.
    assert site.writes() == [("inv1", SLOT1, CLEAR), ("inv1", CURRENT, (0,)),
                             ("inv1", SLOT1, tuple(NIGHT))]
    assert outcomes(await site.apply(window(30))) == [("unchanged", None, 0)]
    assert site.writes() == []
    assert site.one.holding[CURRENT] == 0


async def test_a_plan_window_keeps_its_resident_face_after_the_cut(site: Site) -> None:
    await site.begin()
    assert await site.cut() == {"inv1": "zero"}
    assert site.writes() == [("inv1", CURRENT, (0,))]
    assert outcomes(await site.apply(window(30))) == [("unchanged", None, 0)]
    assert site.writes() == []


async def test_fallback_applies_its_schedule_at_zero(site: Site) -> None:
    await site.begin()
    await site.lose_addon()
    assert site.fallback.causes == ("addon_liveness",) and site.c.fallback.in_force()
    assert (site.one.holding[CURRENT], block(site.one, SLOT1)) == (0, NIGHT)
    assert ("inv1", CURRENT, (0,)) in site.writes()
    assert site.verified()


@pytest.mark.parametrize("target", ["protect", "observe"])
async def test_the_schedule_on_leaving_optimise_is_written_at_zero(
    site: Site, target: str,
) -> None:
    await site.begin()
    await site.request(target)
    state = site.c.authority.state
    assert state is not None and (state.committed_mode, state.transition) == (target, None)
    assert [w for w in site.writes() if w[1] == CURRENT] == [("inv1", CURRENT, (0,))]
    assert (site.one.holding[CURRENT], block(site.one, SLOT1)) == (0, NIGHT)


@pytest.mark.parametrize(("mode", "keep", "word"), [
    ("observe", None, 0), ("protect", None, 0), ("optimise", True, 0), ("optimise", False, 250),
])
async def test_an_owner_current_edit(site: Site, mode: str, keep: bool | None, word: int) -> None:
    """Zero everywhere except in Temporary manual control started with protection off."""
    await site.set(committed_mode=mode, manual_session=None if keep is None else ManualSession(
        return_to="optimise", keep_protection=keep))
    await site.begin()
    result = await site.edit(25)
    assert (result.outcome, result.written_a) == ("applied", word / 10)
    assert site.writes() == [("inv1", CURRENT, (word,))]


@two_banks
async def test_a_peer_bank_keeps_its_share(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    # 40.2 A of DC for the connection at this efficiency: half for each bank.
    monkeypatch.setattr(site.c.guard, "allowance_for", lambda bank: 2.01 / 0.949)
    await site.apply(current(40), current(40, "inv2"))
    assert [d.holding[CURRENT] for d in site.devices.values()] == [200, 200]
    site.writes()
    await site.begin()
    assert (await site.apply(current(40), current(40, "inv2"))).outcome in ("applied", "unchanged")
    assert site.writes() == [("inv1", CURRENT, (0,))]
    assert site.devices["inv2"].holding[CURRENT] == 200


# --- the supply guard keeps its own rules -------------------------------------


def guard_facts(c: SparkCoordinator) -> dict[str, Any]:
    """All that a stop must leave alone: the cut, latch, budget, save, history, snapshot."""
    guard = c.guard
    assert guard is not None
    state, saved = guard.states["grid"], guard._saved_states["grid"]
    return {
        "cut": (state.cut_kw, state.latched, state.restores_used),
        "saved": (saved.cut_kw, saved.latched, saved.restores_used),
        "history": list(guard._history), "snapshot": c._guard_snapshot(),
        "requests": dict(guard.last_requested_a),
    }


async def test_a_guard_restore_waits_for_the_stop_and_keeps_its_cut_and_budget(
    guarded: SparkCoordinator, live_addon: None, native_transport: FakeSolisDevice,
    freezer: FrozenDateTimeFactory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    c, stopped = guarded, set[str]()
    c.writes.cell_stopped = stopped.__contains__
    guard, state = c.guard, c.authority.state
    assert guard is not None and state is not None
    plan = ChargeCurrentLimit(
        kind="charge_current_limit", inverter_id="inv1", current_a=40)
    await c.writes.async_current(plan, epoch=state.epoch)
    await cut(c, freezer)
    assert native_transport.holding[CURRENT] == 189
    before = guard_facts(c)
    assert before["cut"][0] is not None and before["requests"] == {"inv1": 40}
    stopped.add("bank")
    async with guard.lock:
        assert await c.writes.async_cell_cut_locked("bank") == {"inv1": "zero"}
    native_transport.traffic.clear()
    tried: list[dict[str, float]] = []
    transaction = c.writes.async_guard_locked

    async def recorded(requests: dict[str, float], **kwargs: Any) -> IntentResult:
        tried.append(requests)
        return await transaction(requests, **kwargs)

    monkeypatch.setattr(c.writes, "async_guard_locked", recorded)
    for _ in range(22):  # 11 minutes of headroom: a restore was due after five
        freezer.tick(timedelta(seconds=30))
        await evaluate_once(c, grid_w=1000)
        assert guard_facts(c) == before
    # Not even tried: a restore that can only fail would replay and warn each time.
    assert tried == []
    assert not [t for t in native_transport.traffic if t.op == "write"]
    assert native_transport.holding[CURRENT] == 0
    stopped.clear()
    for _ in range(11):
        freezer.tick(timedelta(seconds=30))
        await evaluate_once(c, grid_w=1000)
    assert not guard.limiting and native_transport.holding[CURRENT] == 400
    after = guard_facts(c)
    assert after["cut"] == (None, False, before["cut"][2] + 1)
    assert [row["event"] for row in after["history"]] == ["cut", "restore"]


@two_banks
async def test_one_stopped_bank_defers_a_restore_for_its_whole_connection(
    site: Site, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restore moves both banks' shares, so a healthy peer doesn't get one either."""
    guard = site.c.guard
    assert guard is not None
    await site.apply(current(30), current(30, "inv2"))
    assert guard.last_requested_a == {"inv1": 30, "inv2": 30}
    asked: list[bool] = []
    step = supply_guard.step

    def recorded(state: Any, inputs: Any, now: datetime) -> Any:
        asked.append(inputs.restore_allowed)
        return step(state, inputs, now)

    monkeypatch.setattr(guard_loop, "step", recorded)
    for stopped, allowed in ((set[str](), True), ({"bank2"}, False), ({"bank"}, False)):
        site.stopped.clear()
        site.stopped.update(stopped)
        asked.clear()
        await guard.async_evaluate({})
        assert asked == [allowed]


@pytest.mark.parametrize(("mode", "resident", "expected"), [
    ("optimise", 0, 0), ("optimise", 400, 189), ("protect", 400, 189), ("protect", 0, 0),
])
async def test_a_new_guard_cut_lowers_to_its_own_value_and_never_raises(
    guarded: SparkCoordinator, native_transport: FakeSolisDevice,
    freezer: FrozenDateTimeFactory, mode: str, resident: int, expected: int,
) -> None:
    c = guarded
    c.writes.cell_stopped = lambda bank: True
    state, guard = c.authority.state, c.guard
    assert state is not None and guard is not None
    await c.authority.async_save(state.model_copy(update={"committed_mode": mode}))
    guard.request_current("inv1", 40)
    native_transport.set_holding(CURRENT, [resident])
    native_transport.traffic.clear()
    await cut(c, freezer)
    assert guard.limiting and native_transport.holding[CURRENT] == expected
    assert [t.payload for t in native_transport.traffic if t.op == "write"] == (
        [(expected,)] if resident else [])


async def test_a_change_at_the_inverter_after_a_verified_zero_still_reaches_the_guard(
    guarded: SparkCoordinator, native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
) -> None:
    """Why a contradicted 0 A leaves ``written_a`` alone: the guard compares polls with it.

    The owner sets 0 A in Home Assistant, then puts the session's first current back at
    the inverter. Without our last write the guard reads that as no change, counts a 0 A
    request, and would never cut the 40 A that is charging.
    """
    c = guarded
    guard = c.guard
    assert guard is not None
    await c.control.async_request(TransitionRequest(target="manual"),
                                  now=datetime.now(UTC), zone=ZONE)
    state = c.authority.state
    assert state is not None and guard.last_requested_a == {"inv1": 40}
    # The fake has no export registers: finish the handover in the store.
    assert await c.authority.async_save(state.model_copy(update={"transition": None}))
    assert (await c.writes.async_entity("inv1", "charge", 0, epoch=state.epoch)).written_a == 0
    inverter = c.native.inverters["inv1"]
    assert c.writes.zero_current_verified(inverter)
    native_transport.set_holding(CURRENT, [400] + [0] * 29)
    freezer.tick(timedelta(seconds=1))
    await c.native.async_refresh(inverter, CHARGE_FRAME, datetime.now(UTC), 0)
    assert not c.writes.zero_current_verified(inverter)
    await cut(c, freezer)
    assert guard.last_requested_a == {"inv1": 40}
    assert guard.limiting and native_transport.holding[CURRENT] == 189


# --- the cut -------------------------------------------------------------------


@pytest.mark.parametrize("failure", ["rejected", "ignored", "read raises", "write raises"])
@two
async def test_one_bad_inverter_never_skips_its_peer(
    site: Site, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("secret device text")

    # A verified current on this connection: a failed cut must not leave it looking like 0 A.
    await site.apply(current(30), current(30, "inv2"))
    site.writes()
    await site.begin()
    with monkeypatch.context() as patch:
        if failure in ("rejected", "ignored"):
            fault(site.one, CURRENT, "exception" if failure == "rejected" else "silent_noop")
        elif failure == "read raises":
            patch.setattr(site.one, "read_input", broken)
        else:
            patch.setattr(site.one, "write", broken)
        assert await site.cut() == {"inv1": "failed", "inv2": "zero"}
    assert ("inv2", CURRENT, (0,)) in site.writes(read_back=False)
    assert [d.holding[CURRENT] for d in site.devices.values()] == [300, 0]
    assert (site.verified("inv1"), site.verified("inv2")) == (False, True)
    # The next look tries only the one that isn't proven.
    await site.c.async_reprobe("inv1")
    assert await site.cut() == {"inv1": "zero", "inv2": "zero"}
    assert site.writes() == [("inv1", CURRENT, (0,))]


@two
async def test_a_raising_probe_after_a_mismatch_still_returns_every_result(
    site: Site, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fault(site.one, CURRENT, "silent_noop")
    probed: list[str] = []

    async def probe(inverter_id: str) -> None:
        assert not site.c.native.lock.locked()
        probed.append(inverter_id)
        raise RuntimeError("secret device text")

    monkeypatch.setattr(site.c.native, "async_readback_mismatch", probe)
    await site.begin()
    assert await site.cut() == {"inv1": "failed", "inv2": "zero"}
    assert probed == ["inv1"]


async def test_the_cut_needs_no_trusted_soc_and_runs_in_the_startup_grace(site: Site) -> None:
    site.trusted = False
    site.c.control.grace_until = NOW + timedelta(minutes=2)
    await site.begin()
    assert await site.cut() == {"inv1": "zero"}
    assert site.writes() == [("inv1", CURRENT, (0,))]


async def test_permission_off_unreadable_and_on_are_three_results(site: Site) -> None:
    await site.begin()
    site.one.set_input(33132, frame(permission=0))
    assert await site.cut() == {"inv1": "permission_off"}
    del site.one.input[33132]
    assert await site.cut() == {"inv1": "failed"}
    assert site.writes() == []
    assert not site.verified()
    site.one.set_input(33132, frame())
    assert await site.cut() == {"inv1": "zero"}
    assert site.writes() == [("inv1", CURRENT, (0,))]


async def test_an_unvalidated_gateway_never_proves_that_permission_is_off(site: Site) -> None:
    await site.begin()
    site.one.set_input(33132, frame(permission=0))
    site.one.set_identity(model=0x27)
    await site.c.async_reprobe("inv1")
    assert await site.cut() == {"inv1": "failed"}
    assert site.writes() == []


async def test_a_verified_inverter_is_left_alone(site: Site) -> None:
    await site.begin()
    await site.cut()
    site.one.traffic.clear()
    assert await site.cut() == {"inv1": "zero"}
    assert site.one.traffic == []


def manual(keep: bool) -> ManualSession:
    return ManualSession(return_to="optimise", keep_protection=keep)


def moving(target: Any) -> Transition:
    return Transition(target=target, started_at=NOW, steps=("evaluate_protection",))


@pytest.mark.parametrize("updates", [
    {"committed_mode": "protect"}, {"committed_mode": "observe"},
    {"manual_session": manual(True)}, {"manual_session": manual(False)},
    {"transition": moving("protect")}, {"transition": moving("observe")},
    {"manual_session": manual(True), "transition": moving("optimise")},
    {"committed_mode": "protect", "transition": moving("protect")},
])
async def test_no_cut_outside_committed_optimise(site: Site, updates: dict[str, Any]) -> None:
    await site.set(**updates)
    await site.begin()
    assert await site.cut() == {"inv1": "not_cut"}
    assert site.one.traffic == []


async def test_no_cut_with_unknown_authority(
    site: Site, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await site.begin()
    monkeypatch.setattr(site.c.authority, "status", "unknown")
    assert await site.cut() == {"inv1": "not_cut"}
    assert site.one.traffic == []


@pytest.mark.parametrize("updates", [
    {"transition": moving("optimise")},
    {"fallback": FallbackState(active=True, causes=("addon_liveness",))},
])
async def test_a_cut_while_optimise_starts_and_during_fallback(
    site: Site, updates: dict[str, Any],
) -> None:
    await site.set(**updates)
    await site.begin()
    assert await site.cut() == {"inv1": "zero"}
    assert site.writes() == [("inv1", CURRENT, (0,))]


async def test_a_manual_edit_without_protection_is_cut_again_on_the_return(site: Site) -> None:
    await site.begin()
    await site.cut()
    await site.set(manual_session=manual(False))
    assert (await site.edit(25)).written_a == 25
    assert await site.cut() == {"inv1": "not_cut"}
    assert site.writes() == [("inv1", CURRENT, (0,)), ("inv1", CURRENT, (250,))]
    await site.set(manual_session=None, transition=moving("optimise"))
    assert await site.cut() == {"inv1": "zero"}
    assert site.writes() == [("inv1", CURRENT, (0,))]


@pytest.mark.parametrize("locked", ["bus", "permission"])
async def test_a_mode_change_during_the_cut_stops_it(
    site: Site, monkeypatch: pytest.MonkeyPatch, locked: str,
) -> None:
    await site.begin()
    if locked == "bus":
        async with site.c.native.lock:
            task = asyncio.create_task(site.cut())
            await asyncio.sleep(0)
            await site.set(committed_mode="protect")
        assert await task == {"inv1": "not_cut"}
    else:
        read = site.one.read_input

        async def change(address: int, count: int, *, device_id: int = 1) -> ReadResult:
            await site.set(committed_mode="protect")  # GUARD writes in Protect too
            return await read(address, count, device_id=device_id)

        monkeypatch.setattr(site.one, "read_input", change)
        assert await site.cut() == {"inv1": "failed"}
    assert site.writes() == []


# --- verified 0 A ----------------------------------------------------------------


async def test_a_reconnect_ends_the_proof_until_zero_is_read_back_again(site: Site) -> None:
    await site.begin()
    await site.cut()
    await site.reconnect()
    assert not site.verified()
    assert await site.cut() == {"inv1": "zero"}
    assert site.writes() == [] and site.verified()  # it still held 0 A


async def test_a_poll_above_zero_ends_the_proof_even_after_a_failed_poll(
    site: Site, freezer: FrozenDateTimeFactory,
) -> None:
    await site.begin()
    await site.cut()
    freezer.tick(timedelta(seconds=30))
    await site.poll()
    assert site.verified()  # a poll at 0 A keeps it
    site.one.set_holding(CURRENT, [300])
    freezer.tick(timedelta(seconds=30))
    await site.poll()
    assert not site.verified()
    del site.one.holding[CURRENT]
    freezer.tick(timedelta(seconds=30))
    await site.poll()
    assert site.c.native.reading(site.c.native.inverters["inv1"], "holding_43141") is None
    assert not site.verified()
    site.one.set_holding(CURRENT, [300])
    site.writes()
    assert await site.cut() == {"inv1": "zero"}
    assert site.writes() == [("inv1", CURRENT, (0,))] and site.verified()


async def test_any_direct_read_above_zero_ends_the_proof_too(site: Site) -> None:
    """The guard reads the current at each evaluation, long before the next poll."""
    await site.begin()
    await site.cut()
    await site.c.writes.async_residents_locked()
    assert site.verified()
    site.one.set_holding(CURRENT, [300])
    await site.c.writes.async_residents_locked()
    assert not site.verified()


@pytest.mark.parametrize("op", ["read_holding", "write"])
async def test_an_exception_never_brings_an_old_proof_back(
    site: Site, monkeypatch: pytest.MonkeyPatch, op: str,
) -> None:
    await site.begin()
    assert await site.cut() == {"inv1": "zero"}
    site.one.set_holding(CURRENT, [300])
    await site.poll()
    assert not site.verified()

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("bus")

    with monkeypatch.context() as patch:
        patch.setattr(site.one, op, broken)
        assert await site.cut() == {"inv1": "failed"}
    assert not site.verified()
    site.one.traffic.clear()
    assert await site.cut() == {"inv1": "zero"} and site.verified()
    assert site.writes() == [("inv1", CURRENT, (0,))]


@pytest.mark.parametrize(("tenths", "hour"), [(300, 25), (2000, 23)])
async def test_a_current_beside_an_invalid_block_ends_the_proof(
    site: Site, tenths: int, hour: int,
) -> None:
    await site.begin()
    assert await site.cut() == {"inv1": "zero"} and site.verified()
    site.one.set_holding(CURRENT, [tenths])
    site.one.set_holding(SLOT1, [hour, *NIGHT[1:]])
    async with site.c.native.lock:
        assert await site.c.writes._read_slot1(site.c.native.inverters["inv1"]) is None
    assert not site.verified()


async def test_a_failed_cut_forgets_neither_way(site: Site) -> None:
    """An old positive current stays the last verified write, and is never taken for 0 A."""
    await site.apply(current(30))
    await site.begin()
    del site.one.input[33132]
    assert await site.cut() == {"inv1": "failed"}
    state = site.c.authority.state
    assert state is not None
    assert site.c.writes.positive_current_verified(site.c.native.inverters["inv1"], state)
    assert not site.verified()


# --- a whole plan, and recovery -------------------------------------------------


def whole_plan(amps: float = 30) -> list[dict[str, Any]]:
    return [window(amps), current(amps),
            {"kind": "export", "inverter_id": "inv1", "request": "none"},
            {"kind": "dated_charge", "inverter_id": "inv1", "request": "none"}]


async def test_a_whole_plan_before_and_after_the_cut_and_through_fallback(
    site: Site, freezer: FrozenDateTimeFactory,
) -> None:
    unchanged = ("unchanged", None, None)
    assert outcomes(await site.apply(*whole_plan())) == [
        ("unchanged", None, 30), ("unchanged", None, 30), unchanged, unchanged]
    await site.begin()
    # A plan can reach the stopped bank before the first cut does.
    assert outcomes(await site.apply(*whole_plan())) == [
        ("unchanged", None, 0), ("unchanged", None, 0), unchanged, unchanged]
    assert await site.cut() == {"inv1": "zero"}
    assert outcomes(await site.apply(*whole_plan())) == [
        ("unchanged", None, 0), ("unchanged", None, 0), unchanged, unchanged]
    assert site.c.writes.last_apply is not None and site.c.writes.last_apply[2]
    # Fallback starts and ends during the stop, on 0 A throughout.
    await site.lose_addon()
    assert site.c.fallback.in_force() and site.one.holding[CURRENT] == 0
    await site.regain_addon(freezer)
    assert site.fallback.active and not site.fallback.causes
    result = await site.apply(*whole_plan())
    assert result.outcome == "unchanged" and result.intents[0].written_a == 0
    await site.c.fallback.async_evaluate(datetime.now(UTC))
    assert not site.fallback.active
    assert site.one.holding[CURRENT] == 0
    assert {w for w in site.writes() if w[1] == CURRENT} == {("inv1", CURRENT, (0,))}


async def next_night(site: Site, freezer: FrozenDateTimeFactory) -> None:
    freezer.tick(timedelta(days=1))
    await site.poll()
    site.writes()


async def test_a_plan_is_back_at_full_current_after_the_stop_and_the_next_night(
    site: Site, freezer: FrozenDateTimeFactory,
) -> None:
    await site.begin()
    await site.apply(window(30))
    assert site.one.holding[CURRENT] == 0
    await site.end()
    assert outcomes(await site.apply(window(30))) == [("unchanged", None, 30)]
    assert (site.one.holding[CURRENT], block(site.one, SLOT1)) == (300, NIGHT)
    await next_night(site, freezer)
    assert outcomes(await site.apply(window(30))) == [("unchanged", None, 30)]
    assert site.writes() == [] and site.one.holding[CURRENT] == 300


@pytest.mark.parametrize("leaving", [False, True])
async def test_fallback_is_back_at_full_current_after_the_stop_and_the_next_night(
    site: Site, freezer: FrozenDateTimeFactory, leaving: bool,
) -> None:
    c = site.c
    await site.lose_addon()
    assert site.one.holding[CURRENT] == 200 and c.fallback.in_force()
    if leaving:
        await site.regain_addon(freezer)
        assert site.fallback.active and not site.fallback.causes
    await site.begin()
    assert not c.fallback.in_force()
    assert "inv1" not in c.writes.verified_fallback
    assert await site.cut() == {"inv1": "zero"}
    await c.fallback.async_evaluate(datetime.now(UTC))
    assert c.fallback.in_force() and site.one.holding[CURRENT] == 0
    await site.end()
    assert not c.fallback.in_force()
    for _ in range(11):  # an exit re-applies at most every five minutes
        await c.fallback.async_evaluate(datetime.now(UTC))
        freezer.tick(timedelta(seconds=30))
    assert c.fallback.in_force()
    assert (site.one.holding[CURRENT], block(site.one, SLOT1)) == (200, NIGHT)
    await next_night(site, freezer)
    await c.fallback.async_evaluate(datetime.now(UTC))
    assert site.writes() == [] and site.one.holding[CURRENT] == 200


async def test_forgetting_the_fallback_never_waits_for_its_lock(site: Site) -> None:
    """The evaluator holds the fallback lock while it waits for guard.lock."""
    await site.lose_addon()
    async with site.c.fallback.lock:
        await asyncio.wait_for(site.begin(), timeout=1)
    assert site.c.fallback.verified == {} and site.c.writes.verified_fallback == {}


@two_banks
async def test_forgetting_leaves_another_bank_verified(site: Site) -> None:
    await site.lose_addon()
    await site.begin()
    assert list(site.c.fallback.verified) == ["inv2"]
    assert list(site.c.writes.verified_fallback) == ["inv2"]


def addresses(rows: Iterable[Write]) -> list[int]:
    return [address for _, address, _ in rows]


async def test_the_cut_writes_nothing_but_the_charge_current(site: Site) -> None:
    before = dict(site.one.holding)
    await site.begin()
    await site.cut()
    assert addresses(site.writes()) == [CURRENT]
    assert {k: v for k, v in site.one.holding.items() if before[k] != v} == {CURRENT: 0}
