"""The cell safety check's loop, record and notices (#995, #959 D2-D7) on a fake native site.

``Bench`` drives real looks against the real charge path and a real store in a temp dir.
A restart is a new ``CellSafety`` on the same store, with the 0 A proof forgotten.
"""
import asyncio
import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.ha_spark import cell_loop, owner_services
from custom_components.ha_spark.cell_loop import CellSafety
from custom_components.ha_spark.cell_safety import Stop, Trigger
from custom_components.ha_spark.cell_store import CellStore
from custom_components.ha_spark.const import DOMAIN
from custom_components.ha_spark.coordinator import SparkCoordinator
from custom_components.ha_spark.pack_options import BankPacks
from custom_components.ha_spark.pack_trust import PackView
from custom_components.ha_spark.solis_frames import FRAMES
from tests_ha.guard_open import wait_guard_open
from tests_ha.test_cell_charge_path import (
    CURRENT,
    NIGHT,
    NOW,
    OFF,
    ON,
    POWER,
    SLOT1,
    SLOT2,
    Site,
    current,
    fault,
    manual,
    site,
    two_banks,
    window,
)
from tests_ha.test_cell_start_check import hold, power
from tests_ha.test_native_fallback import frame
from tests_ha.test_native_write import hass_config_dir, hass_storage
from tests_ha.test_pack_trust import BANK, PACK

__all__ = ["hass_config_dir", "hass_storage", "site"]

HIGH, LOW, LINK = "sensor.pack_a_high", "sensor.pack_a_low", "sensor.pack_a_link"
DAY = [11, 0, 14, 0, 0, 0, 0, 0]  # running at NOW; a stop then ends at 14:05
END = datetime(2026, 11, 2, 14, 5, tzinfo=UTC)
SECRET = "eyJhbGciOiJIUzI1NiJ9.planted"


class Bench:
    def __init__(self, site: Site, freezer: FrozenDateTimeFactory) -> None:
        self.site, self.freezer, self.c = site, freezer, site.c
        self.bank: BankPacks = BANK

    @property
    def cells(self) -> CellSafety:
        return self.c.cells

    @property
    def path(self) -> Path:
        return Path(self.c.hass.config.path(".storage", self.cells.store.key))

    async def saved(self) -> dict[str, Any]:
        await self.c.hass.async_block_till_done(wait_background_tasks=True)
        data = json.loads(self.path.read_text())["data"]
        assert isinstance(data, dict)
        return data

    def write_file(self, text: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(text)

    def cell(self, high: float | str | None, low: float | None = None, *,
             link: str = "ok", bus: str = "off") -> None:
        """Report the pack's cells now; None leaves an entity as it was."""
        states = self.c.hass.states
        if high is not None:
            states.async_set(HIGH, str(high), {"unit_of_measurement": "V"}, force_update=True)
        if low is not None:
            states.async_set(LOW, str(low), {"unit_of_measurement": "V"}, force_update=True)
        states.async_set(LINK, link)
        states.async_set("binary_sensor.bus", bus)

    async def look(self, seconds: float = 5) -> None:
        self.freezer.tick(timedelta(seconds=seconds))
        await self.cells.async_tick(datetime.now(UTC))

    async def looks(self, count: int, high: float | str | None = None,
                    low: float | None = None) -> None:
        for _ in range(count):
            if high is not None:
                self.cell(high, low)
            await self.look()

    async def at(self, moment: datetime) -> None:
        """Move to a moment with fresh polls, then look."""
        self.freezer.move_to(moment - timedelta(seconds=5))
        await self.poll()
        await self.look()

    async def poll(self) -> None:
        self.c.native.readings["inv1"].pop("holding_43141", None)
        await self.site.poll()

    async def start(self, mapping: Any = "bank", *, look_lost: bool = False) -> None:
        """Load the check as setup does. Without ``look_lost`` a clean record exists."""
        c = self.c
        raw = {"banks": [self.bank.model_dump(mode="json")]} if mapping == "bank" else mapping
        c.hass.config_entries.async_update_entry(c.entry, options={
            **{k: v for k, v in c.entry.options.items() if k != "pack_telemetry"},
            **({} if raw is None else {"pack_telemetry": raw})})
        await c.cells.async_stop()
        c.packs = PackView(c)
        c.cells = CellSafety(c)
        if not look_lost and not self.path.exists():
            self.write_file(json.dumps({"version": 1, "minor_version": 1, "key": c.cells.store.key,
                                        "data": {"stops": {}, "summaries": []}}))
        await c.cells.async_start()
        c.cells._cancel()  # only the test's own looks

    async def restart(self, mapping: Any = "bank", *, resident: int | None = None) -> None:
        self.c.writes.written_a.clear()
        self.c.writes.zero_contradicted.clear()
        self.c.native.readings["inv1"].pop("holding_43141", None)
        if resident is not None:
            self.site.one.set_holding(CURRENT, [resident])
        self.site.notices.clear()
        self.site.one.traffic.clear()
        await self.start(mapping, look_lost=True)

    def issues(self) -> set[str]:
        return {str(issue.translation_key)
                for (domain, key), issue in ir.async_get(self.c.hass).issues.items()
                if domain == DOMAIN and key.startswith("cell_") and issue.active}

    @property
    def state(self) -> str:
        return self.cells.status("bank").state

    def slot_reads(self) -> int:
        return sum(t.op == "read" and t.address == CURRENT and t.payload == 30
                   for t in self.site.one.traffic)


@pytest.fixture
async def bench(
    site: Site, freezer: FrozenDateTimeFactory, monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[Bench]:
    """Optimise, a charge window running at 30 A, a good cell and a clean record."""
    site.one.set_holding(SLOT1, DAY)
    monkeypatch.setattr(site.c.soc, "disagreement", lambda bank: False, raising=False)
    # Only the test's own looks and polls run: the entry's timers would fire on a moved clock.
    await site.c.async_stop_ticks()
    monkeypatch.setattr(site.c.native, "async_poll", AsyncMock())
    made = Bench(site, freezer)
    made.cell(3.3, 3.29)
    await made.start()
    await made.poll()
    site.one.traffic.clear()
    yield made
    await made.cells.async_stop()


# --- from a reading to a verified 0 A -------------------------------------------


async def test_a_high_cell_stops_the_charge_at_a_verified_zero(bench: Bench) -> None:
    await bench.look()
    assert bench.state == "watching" and bench.site.writes() == []
    bench.cell(3.651)
    await bench.look()
    assert bench.site.writes() == [("inv1", CURRENT, (0,))]
    assert bench.site.verified() and bench.state == "stopped"
    status = bench.cells.status("bank")
    assert (status.reason, status.end, status.pack_id, status.volts) == (
        "cell_high", END, "pack_a", 3.651)
    assert bench.site.notices == [
        "A cell in pack pack_a reached 3.651 V. ha-spark is stopping the charge until 14:05."]
    assert (await bench.saved())["stops"]["bank"]["end"] == END.isoformat()
    # Every plan is clamped, a cool cell resumes nothing, and nothing is told twice.
    bench.cell(3.2)
    await bench.site.apply(current(30))
    await bench.looks(3)
    assert bench.site.writes() == [] and len(bench.site.notices) == 1
    assert bench.site.one.holding[CURRENT] == 0


async def test_3650_mv_is_not_high(bench: Bench) -> None:
    bench.cell(3.65)
    await bench.look()
    assert bench.state == "watching" and bench.site.writes() == []


async def test_a_hot_reading_that_cooled_while_the_lock_was_held_still_stops(
    bench: Bench,
) -> None:
    guard = bench.c.guard
    assert guard is not None
    async with guard.lock:
        bench.cell(3.7)
        first = asyncio.create_task(bench.look())
        await asyncio.sleep(0)
        bench.site.one.set_holding(SLOT1, NIGHT)
        bench.cell(3.5, link="down")
        await bench.look()  # returns at once: the first look still waits
        bench.site.one.set_holding(SLOT1, DAY)
        assert bench.site.writes() == []
    await first
    assert bench.state == "stopped"
    assert bench.cells.stops["bank"].trigger.volts == 3.7


async def test_a_lost_pack_near_full_stops_and_a_low_one_does_not(bench: Bench) -> None:
    bench.cell(3.449, link="down")
    await bench.look()
    assert bench.state == "watching"
    bench.cell(3.45, bus="on")
    await bench.look()
    assert bench.state == "stopped"
    assert bench.site.notices == [
        "Pack pack_a stopped reporting its cells near full; its highest cell was last at 3.45 V. "
        "ha-spark is stopping the charge until 14:05."]


async def test_a_pack_silent_since_load_stops_after_its_limit(bench: Bench) -> None:
    bench.c.hass.states.async_remove(HIGH)
    await bench.restart()
    await bench.looks(12)  # exactly the pack's 60 s
    assert bench.state == "watching"
    await bench.look()
    assert bench.cells.stops["bank"].trigger.reason == "no_reading"
    assert "has given no cell reading" in bench.site.notices[0]


async def test_a_hot_cell_stops_the_charge_when_a_window_opens(bench: Bench) -> None:
    bench.site.one.set_holding(SLOT1, [13, 0, 14, 0, 0, 0, 0, 0])
    await bench.poll()
    bench.cell(3.7)
    await bench.look()
    assert bench.state == "watching" and bench.site.writes() == []
    bench.freezer.move_to(datetime(2026, 11, 2, 12, 55, tzinfo=UTC))
    bench.cell(3.7)
    await bench.look(0)
    assert bench.state == "stopped" and bench.site.writes() == [("inv1", CURRENT, (0,))]


async def test_a_trigger_waits_for_a_gate_that_closed_while_the_look_waited(
    bench: Bench,
) -> None:
    guard = bench.c.guard
    assert guard is not None
    async with guard.lock:
        bench.cell(3.7)
        waiting = asyncio.create_task(bench.look())
        await asyncio.sleep(0)
        bench.c.ownership.verified = False
    await waiting
    assert bench.cells.stops == {} and bench.site.one.traffic == []
    bench.c.ownership.verified = True
    bench.cell(3.3)
    await bench.look()
    assert bench.state == "stopped" and bench.cells.stops["bank"].trigger.volts == 3.7


@pytest.fixture
async def twin(bench: Bench) -> Bench:
    """The same check on two banks, each with one pack."""
    packs = PACK.model_copy(update={
        "id": "pack_b", "soc_entity": "sensor.b_soc", "voltage_entity": "sensor.b_voltage",
        "current_entity": "sensor.b_current", "max_cell_entity": "sensor.b_high",
        "min_cell_entity": None, "link_entity": None, "link_good": None})
    second = BankPacks(bank_id="bank2", packs=(packs,))
    bench.site.devices["inv2"].set_holding(SLOT1, DAY)
    bench.c.hass.states.async_set("sensor.b_high", "3.3", {"unit_of_measurement": "V"})
    await bench.start({"banks": [b.model_dump(mode="json") for b in (BANK, second)]})
    bench.site.one.traffic.clear()
    return bench


@two_banks
async def test_every_stopped_bank_is_cut(twin: Bench) -> None:
    twin.cell(3.7)
    twin.c.hass.states.async_set("sensor.b_high", "3.8", {"unit_of_measurement": "V"})
    await twin.look()
    assert set(twin.site.writes()) == {("inv1", CURRENT, (0,)), ("inv2", CURRENT, (0,))}
    assert twin.cells.status("bank2").pack_id == "pack_b" and len(twin.site.notices) == 2


@two_banks
@pytest.mark.parametrize("step", ["_start", "_follow", "cut"])
async def test_one_banks_exception_skips_nothing_and_keeps_its_trigger(
    twin: Bench, monkeypatch: pytest.MonkeyPatch, step: str, caplog: pytest.LogCaptureFixture,
) -> None:
    owner: Any = twin.c.writes if step == "cut" else twin.cells
    name = "async_cell_cut_locked" if step == "cut" else step
    real, failing = getattr(owner, name), True

    async def sometimes(bank_id: str, *args: Any) -> Any:
        if failing and bank_id == "bank":
            raise RuntimeError(SECRET)
        return await real(bank_id, *args)

    monkeypatch.setattr(owner, name, sometimes)
    twin.cell(3.7)
    twin.c.hass.states.async_set("sensor.b_high", "3.8", {"unit_of_measurement": "V"})
    await twin.looks(2)
    assert twin.cells.status("bank2").state == "stopped"
    failing = False
    twin.cell(3.3)
    await twin.look()
    assert twin.state == "stopped" and twin.cells.stops["bank"].trigger.volts == 3.7
    assert SECRET not in caplog.text


@two_banks
async def test_a_trigger_judged_while_a_look_reads_the_bus_belongs_to_the_next_look(
    twin: Bench,
) -> None:
    """The first look is 2 s before the end of bank's stop, the second one 3 s after it."""
    twin.cell(3.7)
    await twin.look()
    assert set(twin.cells.stops) == {"bank"}
    twin.site.one.set_holding(SLOT1, [11, 0, 18, 0, 0, 0, 0, 0])
    read, reading, ready = twin.cells._blocks, asyncio.Event(), asyncio.Event()

    async def slow(bank_id: str, now: datetime) -> Any:
        if bank_id == "bank2":
            reading.set()
            await ready.wait()
        return await read(bank_id, now)

    twin.cells._blocks = slow  # type: ignore[method-assign]
    twin.freezer.move_to(END - timedelta(seconds=7))
    twin.cell(3.7)
    twin.cells.stops["bank2"] = Stop(Trigger("cell_high", datetime.now(UTC), "pack_b", 3.8), None)
    first = asyncio.create_task(twin.look())
    await reading.wait()
    twin.freezer.move_to(END + timedelta(seconds=3))
    twin.cell(3.7)
    second = asyncio.create_task(twin.look(0))
    for _ in range(3):
        await asyncio.sleep(0)
    ready.set()
    await first
    await second
    assert twin.cells.status("bank").end == datetime(2026, 11, 2, 18, 5, tzinfo=UTC)


async def test_a_trigger_put_back_keeps_the_newer_ones(
    bench: Bench, monkeypatch: pytest.MonkeyPatch,
) -> None:
    newer = Trigger("cell_high", datetime.now(UTC), "pack_a", 3.9)

    async def broken(bank_id: str, *args: Any) -> bool:
        bench.cells._keep(bank_id, [newer])
        raise RuntimeError(SECRET)

    monkeypatch.setattr(bench.cells, "_start", broken)
    bench.cell(3.7)
    await bench.look()
    assert [t.volts for t in bench.cells._pending["bank"]] == [3.7, 3.9]
    bench.cells._keep("bank", [newer] * 720 + bench.cells._pending["bank"])
    assert len(bench.cells._pending["bank"]) == 720
    assert [t.volts for t in bench.cells._pending["bank"][-2:]] == [3.7, 3.9]


async def test_a_cut_that_raises_leaves_no_old_result(
    bench: Bench, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bench.site.one.set_input(33132, frame(permission=0))
    bench.cell(3.7)
    await bench.look()
    assert bench.state == "stopped"

    async def broken(bank_id: str) -> Any:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(bench.c.writes, "async_cell_cut_locked", broken)
    await bench.look()
    assert bench.state == "stopping"


async def test_fallback_is_forgotten_only_when_a_stop_begins_or_ends(
    bench: Bench, monkeypatch: pytest.MonkeyPatch,
) -> None:
    forgotten: list[str] = []
    monkeypatch.setattr(bench.c.fallback, "forget_verified", forgotten.append)
    bench.cell(3.7)
    await bench.looks(5)
    assert forgotten == ["bank"]
    bench.cell(3.3)
    await bench.at(END)
    await bench.looks(3)
    assert forgotten == ["bank", "bank"]


async def test_a_bus_read_that_raises_reads_as_unreadable(
    bench: Bench, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(inverter: Any) -> Any:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(bench.c.writes, "_read_slot1", broken)
    bench.freezer.tick(timedelta(minutes=3))
    bench.cell(3.7)
    await bench.look()
    assert bench.cells.stops["bank"].known is False


# --- a condition that lasts outside a window ---------------------------------------


async def test_a_lasting_trigger_with_no_window_does_not_read_the_bus_every_look(
    bench: Bench,
) -> None:
    bench.site.one.set_holding(SLOT1, NIGHT)
    await bench.poll()
    bench.site.one.traffic.clear()
    bench.cell(3.5, link="down")
    await bench.looks(12)
    assert bench.slot_reads() == 1 and bench.state == "watching"
    # With no recent poll there is only the bus.
    bench.freezer.tick(timedelta(minutes=3))
    await bench.look()
    assert bench.slot_reads() == 2


async def test_a_window_that_ha_spark_arms_is_seen_at_the_next_look(bench: Bench) -> None:
    """The polls still show the old face; the verified one makes the check read the bus."""
    bench.site.one.set_holding(SLOT1, NIGHT)
    await bench.poll()
    bench.cell(3.5, link="down")
    await bench.looks(2)
    assert bench.state == "watching"
    await bench.site.apply({**window(30), "start": "11:00", "end": "14:00"})
    await bench.look()
    assert bench.state == "stopped" and bench.site.one.holding[CURRENT] == 0


async def test_a_face_changed_at_the_inverter_is_seen_by_the_next_poll(bench: Bench) -> None:
    bench.site.one.set_holding(SLOT1, NIGHT)
    await bench.poll()
    bench.cell(3.7)
    await bench.look()
    bench.site.one.set_holding(SLOT2, DAY)
    await bench.poll()
    bench.cell(3.7)
    await bench.look()
    assert bench.state == "stopped"


# --- the end -----------------------------------------------------------------------


async def test_a_stop_ends_and_the_next_window_stops_again(bench: Bench) -> None:
    bench.cell(3.7)
    await bench.look()
    await bench.at(END - timedelta(seconds=1))
    assert bench.state == "stopped"
    bench.cell(3.3)
    await bench.at(END)
    assert bench.state == "watching" and (await bench.saved())["stops"] == {}
    await bench.site.apply(current(30))
    assert bench.site.one.holding[CURRENT] == 300
    tomorrow = NOW + timedelta(days=1)
    bench.freezer.move_to(tomorrow)
    bench.cell(3.7)
    await bench.at(tomorrow + timedelta(seconds=5))
    assert bench.cells.status("bank").end == END + timedelta(days=1)
    assert bench.site.one.holding[CURRENT] == 0 and len(bench.site.notices) == 2


async def test_a_replan_never_moves_the_end(bench: Bench) -> None:
    bench.cell(3.7)
    await bench.look()
    await bench.site.apply({**window(30), "start": "11:00", "end": "18:00"})
    await bench.look()
    assert bench.cells.status("bank").end == END


async def test_a_cell_still_high_at_the_end_starts_a_new_stop_in_a_running_window(
    bench: Bench,
) -> None:
    bench.cell(3.7)
    await bench.look()
    bench.site.one.set_holding(SLOT1, [11, 0, 18, 0, 0, 0, 0, 0])
    bench.freezer.move_to(END - timedelta(seconds=5))
    bench.cell(3.7)
    await bench.at(END)
    assert bench.cells.status("bank").end == datetime(2026, 11, 2, 18, 5, tzinfo=UTC)
    assert len(bench.site.notices) == 2


async def test_an_unreadable_inverter_stops_with_no_end_until_it_reads(bench: Bench) -> None:
    bench.freezer.tick(timedelta(minutes=3))  # the last poll is too old to use
    slot = bench.site.one.holding.pop(SLOT1)
    bench.cell(3.7)
    await bench.look()
    stop = bench.cells.stops["bank"]
    assert (stop.end, stop.known) == (None, False)
    assert "until it can confirm that this charge window is over" in bench.site.notices[0]
    bench.site.one.set_holding(SLOT1, [slot])
    await bench.look()
    assert bench.cells.status("bank").end == END and len(bench.site.notices) == 1


async def test_a_stop_is_ended_by_the_sample_never_by_time_spent_waiting(bench: Bench) -> None:
    """Otherwise the bank is free until the next look, with its hot cell not judged again."""
    bench.cell(3.7)
    await bench.look()
    guard = bench.c.guard
    assert guard is not None
    bench.freezer.move_to(END - timedelta(seconds=6))
    async with guard.lock:
        waiting = asyncio.create_task(bench.look())  # samples 1 s before the end
        await asyncio.sleep(0)
        bench.freezer.tick(timedelta(seconds=3))
    await waiting
    assert bench.cells.stopped("bank")
    await bench.look()
    assert not bench.cells.stopped("bank")


async def test_an_unreadable_bus_uses_a_recent_poll_for_the_end(bench: Bench) -> None:
    del bench.site.one.holding[SLOT1]
    bench.cell(3.7)
    await bench.look()
    assert bench.cells.status("bank").end == END


async def test_a_bus_read_replaces_an_older_poll(bench: Bench) -> None:
    """The poll still shows a window that is gone from the inverter by now."""
    bench.site.one.set_holding(SLOT1, NIGHT)
    bench.cell(3.7)
    await bench.looks(3, 3.7)
    assert bench.state == "watching" and bench.site.writes() == []


async def test_fallback_goes_to_zero_and_back_with_the_stop(bench: Bench) -> None:
    site = bench.site
    hass, entry = bench.c.hass, bench.c.entry
    hass.config_entries.async_update_entry(entry, options={**entry.options, "fallback": {
        "window_start": "11:00", "window_end": "14:00", "currents": {"inv1": 20}}})
    await site.lose_addon()
    assert site.one.holding[CURRENT] == 200 and "inv1" in bench.c.writes.verified_fallback
    bench.cell(3.7)
    await bench.look()
    assert bench.state == "stopped" and bench.c.writes.verified_fallback == {}
    await bench.c.fallback.async_evaluate(datetime.now(UTC))
    assert site.one.holding[CURRENT] == 0 and "inv1" in bench.c.writes.verified_fallback
    bench.cell(3.3)
    await bench.at(END)
    assert bench.c.writes.verified_fallback == {}
    await bench.c.fallback.async_evaluate(datetime.now(UTC))
    assert site.one.holding[CURRENT] == 200


async def test_a_trigger_older_than_its_window_starts_nothing(bench: Bench) -> None:
    guard = bench.c.guard
    assert guard is not None
    bench.freezer.move_to(END - timedelta(seconds=6))
    async with guard.lock:
        bench.cell(3.7)
        waiting = asyncio.create_task(bench.look())
        await asyncio.sleep(0)
        bench.cell(3.3)
        await bench.look(10)
    await waiting
    assert bench.cells.stops == {} and bench.site.writes() == [] and bench.site.notices == []


async def test_an_end_not_known_waits_for_the_gate_and_is_never_shown(unread: Bench) -> None:
    bench = unread
    bench.c.ownership.verified = False
    bench.site.one.traffic.clear()
    await bench.looks(3)
    assert bench.site.one.traffic == [] and bench.cells.stopped("bank")
    status = bench.cells.status("bank")
    assert (status.state, status.end) == ("not_cut", None)


@pytest.fixture
async def unread(bench: Bench) -> Bench:
    """A stop that began with its inverter unreadable."""
    bench.freezer.tick(timedelta(minutes=3))
    slot = bench.site.one.holding.pop(SLOT1)
    fault(bench.site.one, CURRENT, times=999)
    bench.cell(3.7)
    await bench.look()
    bench.site.one.set_holding(SLOT1, [slot])
    assert bench.state == "stopping"
    return bench


async def test_fallback_verified_at_zero_before_the_first_look_is_applied_again(
    bench: Bench,
) -> None:
    c = bench.c
    c.hass.config_entries.async_update_entry(c.entry, options={**c.entry.options, "fallback": {
        "window_start": "11:00", "window_end": "14:00", "currents": {"inv1": 20}}})
    c.ownership.verified = False
    await bench.restart()
    assert not bench.cells.ready and bench.state == "unavailable"
    c.ownership.verified = True
    await bench.site.lose_addon()
    assert bench.site.one.holding[CURRENT] == 0 and "inv1" in c.writes.verified_fallback
    await bench.look()
    assert bench.state == "watching"
    await c.fallback.async_evaluate(datetime.now(UTC))
    assert bench.site.one.holding[CURRENT] == 200


# --- restarts and the record -----------------------------------------------------------


async def test_a_restart_during_a_stop_cuts_again(bench: Bench) -> None:
    bench.cell(3.7)
    await bench.look()
    bench.freezer.tick(timedelta(seconds=30))
    bench.cell(3.3)
    await bench.restart(resident=300)
    assert bench.cells.status("bank").end == END
    assert bench.site.writes() == [("inv1", CURRENT, (0,))]
    assert bench.site.notices == []  # the owner knows


FILES = {
    "missing": None,
    "corrupt": "{not json",
    "newer": json.dumps({"version": 2, "minor_version": 1, "key": "k",
                         "data": {"stops": {}, "summaries": [], "new": SECRET}}),
    "unknown field": json.dumps({"version": 1, "minor_version": 1, "key": "k",
                                 "data": {"stops": {}, "summaries": [], "new": SECRET}}),
    "naive time": json.dumps({"version": 1, "minor_version": 1, "key": "k", "data": {
        "summaries": [], "stops": {"bank": {
            "reason": "cell_high", "at": "2026-11-02T11:59:00", "pack_id": "pack_a",
            "volts": 3.7, "end": None, "known": False}}}}),
    "absurd time": json.dumps({"version": 1, "minor_version": 1, "key": "k", "data": {
        "summaries": [], "stops": {"bank": {
            "reason": "cell_high", "at": "0001-01-01T00:00:00+00:00", "pack_id": "pack_a",
            "volts": 3.7, "end": None, "known": False}}}}),
    "future time": json.dumps({"version": 1, "minor_version": 1, "key": "k", "data": {
        "summaries": [], "stops": {"bank": {
            "reason": "cell_high", "at": "2090-01-01T00:00:00+00:00", "pack_id": "pack_a",
            "volts": 3.7, "end": None, "known": False}}}}),
    "end too late": json.dumps({"version": 1, "minor_version": 1, "key": "k", "data": {
        "summaries": [], "stops": {"bank": {
            "reason": "cell_high", "at": "2026-11-02T11:59:00+00:00", "pack_id": "pack_a",
            "volts": 3.7, "end": "2027-11-02T11:59:00+00:00", "known": True}}}}),
    "stop without its pack": json.dumps({"version": 1, "minor_version": 1, "key": "k",
                                         "data": {"summaries": [], "stops": {"bank": {
            "reason": "cell_high", "at": "2026-11-02T11:59:00+00:00", "pack_id": None,
            "volts": 3.7, "end": None, "known": False}}}}),
}


@pytest.mark.parametrize("running", [True, False])
@pytest.mark.parametrize("name", list(FILES))
async def test_a_lost_record_stops_a_running_charge_once(
    bench: Bench, name: str, running: bool, caplog: pytest.LogCaptureFixture,
) -> None:
    await bench.cells.async_stop()
    bench.path.unlink(missing_ok=True)
    text = FILES[name]
    if text is not None:
        bench.write_file(text)
    if not running:
        bench.site.one.set_holding(SLOT1, NIGHT)
    await bench.restart()
    if running:
        assert bench.cells.status("bank").reason == "record_lost"
        assert bench.cells.status("bank").end == END
        assert bench.site.writes() == [("inv1", CURRENT, (0,))]
        assert len(bench.site.notices) == 1
    else:
        assert bench.state == "watching"
        assert bench.site.writes() == [] and bench.site.notices == []
    # The file is written, so the next start knows.
    assert set((await bench.saved())["stops"]) == ({"bank"} if running else set())
    assert "new" not in (await bench.saved())
    await bench.restart()
    assert bench.site.notices == [] and (bench.state == "stopped") is running
    assert SECRET not in caplog.text


async def test_a_second_restart_with_the_end_not_known(bench: Bench) -> None:
    await bench.cells.async_stop()
    bench.path.unlink()
    slot = bench.site.one.holding.pop(SLOT1)
    await bench.restart()
    assert (await bench.saved())["stops"]["bank"]["known"] is False
    at = bench.cells.stops["bank"].trigger.at
    bench.freezer.tick(timedelta(minutes=5))
    await bench.restart()
    assert bench.cells.stops["bank"].trigger.at == at and not bench.cells.stops["bank"].known
    bench.site.one.set_holding(SLOT1, [slot])
    await bench.look()
    assert bench.cells.status("bank").end == END


async def test_a_stop_that_ended_while_down_is_judged_again(bench: Bench) -> None:
    bench.cell(3.7)
    await bench.look()
    bench.freezer.move_to(END + timedelta(minutes=30))
    bench.site.one.set_holding(SLOT1, [14, 0, 18, 0, 0, 0, 0, 0])
    bench.cell(3.7)
    await bench.restart(resident=300)
    assert bench.cells.stops["bank"].trigger.at > END
    assert bench.site.one.holding[CURRENT] == 0


@pytest.mark.parametrize("failure", ["fails", "raises", "hangs"])
async def test_a_bad_save_never_prevents_the_cut(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, failure: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    never, saves = asyncio.Event(), 0
    save = bench.cells.store.async_save

    async def bad(data: dict[str, Any]) -> bool:
        nonlocal saves
        saves += 1
        if failure == "hangs":
            await never.wait()
            return await save(data)
        if failure == "raises":
            with monkeypatch.context() as patch:
                patch.setattr(bench.cells.store, "_store", broken)
                return await save(data)
        return False

    def broken() -> Any:
        raise OSError(SECRET)

    waits: list[float | None] = []
    wait = asyncio.wait

    async def no_timeout(tasks: Any, **kwargs: Any) -> Any:
        """The frozen clock never times out: end the wait for a hanging save at once."""
        if bench.cells._save_task not in tasks:
            return await wait(tasks, **kwargs)
        waits.append(kwargs["timeout"])
        for _ in range(5):
            await asyncio.sleep(0)
        return set(), tasks

    monkeypatch.setattr(asyncio, "wait", no_timeout)
    monkeypatch.setattr(bench.cells.store, "async_save", bad)
    bench.cell(3.7)
    await bench.look()
    assert bench.site.writes() == [("inv1", CURRENT, (0,))] and bench.state == "stopped"
    await bench.looks(23)
    assert "cell_stop_not_saved" not in bench.issues()
    await bench.looks(2)
    assert "cell_stop_not_saved" in bench.issues()
    assert waits == [2.0]  # only for a new stop
    assert (saves == 1) is (failure == "hangs")  # one at a time; a failed one is retried
    # The disk works again. A write that hung has ended by then, one way or the other.
    monkeypatch.setattr(asyncio, "wait", wait)
    monkeypatch.setattr(bench.cells.store, "async_save", save)
    never.set()
    for _ in range(3):
        await bench.c.hass.async_block_till_done(wait_background_tasks=True)
        await bench.look()
    assert "cell_stop_not_saved" not in bench.issues()
    assert set((await bench.saved())["stops"]) == {"bank"} and SECRET not in caplog.text


async def test_a_save_that_reads_back_differently_is_not_saved(
    bench: Bench, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = bench.cells.store
    assert await store.async_save({"stops": {}, "summaries": []})
    write = Store.async_save

    async def lossy(self: Any, data: Any) -> None:
        await write(self, {**data, "stops": {}} if self.key == store.key else data)

    monkeypatch.setattr(Store, "async_save", lossy)
    bench.cell(3.7)
    await bench.looks(27)
    assert "cell_stop_not_saved" in bench.issues()


async def test_a_stop_that_ended_while_down_is_gone_before_the_first_look(
    bench: Bench, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bench.cell(3.7)
    await bench.look()
    bench.freezer.move_to(END + timedelta(minutes=30))
    bench.cell(3.3)
    await bench.saved()
    monkeypatch.setattr(CellSafety, "_look", AsyncMock())
    await bench.restart()
    assert bench.cells.stops == {} and bench.site.notices == []


async def test_a_closed_gate_judges_and_reads_nothing(bench: Bench) -> None:
    bench.c.ownership.verified = False
    bench.cell(3.7)
    await bench.looks(3)
    assert bench.cells.stops == {} and bench.cells._pending == {}
    assert bench.state == "unavailable" and bench.site.one.traffic == []


async def test_the_save_comes_before_the_cut(
    bench: Bench, monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    save, cut = bench.cells.store.async_save, bench.c.writes.async_cell_cut_locked

    async def saving(data: dict[str, Any]) -> bool:
        result = await save(data)
        order.append("saved")
        return result

    async def cutting(bank: str) -> Any:
        order.append("cut")
        return await cut(bank)

    monkeypatch.setattr(bench.cells.store, "async_save", saving)
    monkeypatch.setattr(bench.c.writes, "async_cell_cut_locked", cutting)
    bench.cell(3.7)
    await bench.look()
    assert order == ["saved", "cut"]


async def test_nothing_may_charge_before_the_first_look(bench: Bench) -> None:
    """An owner edit and a mode change that race the start find the bank limited."""
    c = bench.c
    await c.cells.async_stop()
    c.cells = CellSafety(c)
    assert c.cells.stopped("bank") and c.writes.cell_limited("bank")
    assert not c.cells.stopped("other")
    await bench.site.set(committed_mode="observe")
    assert (await bench.site.edit(25)).written_a == 0
    bench.site.one.set_holding(POWER, [OFF])
    assert (await power(bench.site, True)).reason == "limits"
    await c.cells.async_start()
    assert not c.cells.stopped("bank")
    assert (await bench.site.edit(25)).written_a == 25


async def test_setup_looks_before_the_guard_opens(
    bench: Bench, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real reload: the record is lost, so a running charge meets a stop, never the guard."""
    c, opened = bench.c, list[bool]()
    look = CellSafety._look

    async def looked(self: CellSafety) -> None:
        guard = self.coordinator.guard
        assert guard is not None
        opened.append(guard.boundary_open)
        await look(self)

    monkeypatch.setattr(CellSafety, "_look", looked)
    path = bench.path
    await bench.cells.async_stop()
    path.unlink()
    assert await c.hass.config_entries.async_reload(c.entry.entry_id)
    await c.hass.async_block_till_done(wait_background_tasks=True)
    assert opened and opened[0] is False
    new = c.entry.runtime_data
    assert new is not c and new.cells.ready and new.guard.boundary_open
    assert new.cells.stopped("bank") and path.exists()
    assert await c.hass.config_entries.async_remove(c.entry.entry_id)
    await c.hass.async_block_till_done(wait_background_tasks=True)
    assert not path.exists()


async def test_a_failing_start_still_opens_the_guard_and_keeps_the_bank_limited(
    bench: Bench, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(self: CellSafety) -> None:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(CellSafety, "async_start", broken)
    entry = bench.c.entry
    assert await bench.c.hass.config_entries.async_reload(entry.entry_id)
    await bench.c.hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.guard.boundary_open and entry.runtime_data.cells.stopped("bank")


async def test_a_hung_load_reads_as_lost_and_still_opens_the_guard(
    bench: Bench, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def hang(self: CellStore, now: datetime) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(cell_loop, "LOAD_WAIT_S", -1)  # the frozen clock never gets to 10 s
    monkeypatch.setattr(CellStore, "async_load", hang)
    entry = bench.c.entry
    assert await bench.c.hass.config_entries.async_reload(entry.entry_id)
    for _ in range(5):  # the timeout, the cancelled load, then the look and the guard's own load
        await asyncio.sleep(0)
        await bench.c.hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.guard.boundary_open
    assert entry.runtime_data.cells.status("bank").reason == "record_lost"


async def test_nothing_is_saved_or_looked_at_after_the_stop_of_a_session(bench: Bench) -> None:
    ready, read = asyncio.Event(), bench.cells._blocks

    async def slow(bank_id: str, now: datetime) -> Any:
        await ready.wait()
        return await read(bank_id, now)

    bench.cells._blocks = slow  # type: ignore[method-assign]
    bench.cell(3.7)
    waiting = asyncio.create_task(bench.look())
    await asyncio.sleep(0)
    await bench.cells.async_stop()
    ready.set()
    await waiting
    assert bench.cells._save_task is None and (await bench.saved())["stops"] == {}
    traffic = len(bench.site.one.traffic)
    bench.cells._pending.clear()
    await bench.looks(2, 3.7)
    assert len(bench.site.one.traffic) == traffic and bench.cells._pending == {}


async def test_a_provisional_end_is_kept_but_never_shown(bench: Bench) -> None:
    """One inverter of the bank reads, the other doesn't: its end is only the earliest."""
    bench.cells.stops["bank"] = Stop(
        Trigger("cell_high", datetime.now(UTC), "pack_a", 3.7), END, known=False)
    status = bench.cells.status("bank")
    assert status.end is None and "until it can confirm" in bench.cells.until("bank")


async def test_watching_is_never_shown_before_the_first_look(bench: Bench) -> None:
    bench.cells.ready = False
    assert bench.state == "unavailable"


async def test_unloading_the_entry_stops_the_check(bench: Bench) -> None:
    cells = bench.cells
    assert await bench.c.hass.config_entries.async_unload(bench.c.entry.entry_id)
    assert cells._closed and cells._unsub is None


# --- the check's own timer (#1061) ---------------------------------------------


async def test_a_high_cell_is_stopped_by_the_registered_timer(bench: Bench) -> None:
    """The timer that ``async_start`` registers makes the look; no tick is called.

    A real reload sets the entry up with its real timers, so the check's own
    ``async_track_time_interval`` is the only thing that can look when the clock
    moves 5 s. The first look, from ``async_start`` itself, meets a good cell, so
    it is never what stops the charge.
    """
    hass, entry = bench.c.hass, bench.c.entry
    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_guard_open(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    live: SparkCoordinator = entry.runtime_data
    bench.site.one.traffic.clear()
    assert live.cells.status("bank").state == "watching"  # nothing stopped before the move
    assert bench.site.writes() == []
    bench.cell(3.651)
    bench.freezer.tick(timedelta(seconds=5))
    async_fire_time_changed(hass, datetime.now(UTC))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert bench.site.writes() == [("inv1", CURRENT, (0,))]
    assert live.writes.zero_current_verified(live.native.inverters["inv1"])
    status = live.cells.status("bank")
    assert (status.state, status.reason, status.end, status.pack_id, status.volts) == (
        "stopped", "cell_high", END, "pack_a", 3.651)
    bench.freezer.tick(timedelta(seconds=5))  # and it looks again: not a one-shot timer
    async_fire_time_changed(hass, datetime.now(UTC))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert live.cells._sampled_at == datetime.now(UTC)


async def test_stopping_the_check_cancels_its_timer(
    bench: Bench, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After ``async_stop`` the timer is really cancelled: no look runs later.

    The count watches the timer itself, not the writes: a look that ran would
    return early once ``_closed`` is set, so only a call that reaches
    ``async_tick`` proves the timer is gone. The entry is not unloaded, because
    its own unload cancels the timer too.
    """
    calls: list[datetime] = []
    real = CellSafety.async_tick

    async def counted(self: CellSafety, now: datetime) -> None:
        calls.append(now)
        await real(self, now)

    monkeypatch.setattr(CellSafety, "async_tick", counted)
    hass, entry = bench.c.hass, bench.c.entry
    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_guard_open(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    live: SparkCoordinator = entry.runtime_data
    assert calls  # the first look, made by the check's own start
    await live.cells.async_stop()
    looked = len(calls)
    bench.freezer.tick(cell_loop.LOOK_EVERY * 2)
    async_fire_time_changed(hass, datetime.now(UTC))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(calls) == looked


async def test_a_stop_that_ended_while_down_in_protect_says_0_a(bench: Bench) -> None:
    bench.cell(3.7)
    await bench.look()
    await bench.saved()
    await bench.site.set(committed_mode="protect")
    bench.freezer.move_to(END + timedelta(minutes=1))
    bench.cell(3.3)
    await bench.restart()
    assert bench.site.notices == []  # no poll yet
    await bench.poll()
    bench.cells.stops["bank"] = Stop(
        Trigger("cell_high", datetime.now(UTC), "pack_a", 3.7), END + timedelta(days=1), True)
    bench.cells._told.add("bank")
    bench.cells._tell(datetime.now(UTC))  # a new stop: nothing to say about the old one
    assert bench.site.notices == [] and bench.cells._ended_down == set()
    del bench.cells.stops["bank"]
    bench.cells._ended_down = {"bank"}
    await bench.looks(2, 3.3)
    assert len(bench.site.notices) == 1 and "is at 0 A now" in bench.site.notices[0]


# --- the gate and the mapping -------------------------------------------------------------


async def test_a_stop_outlives_a_closed_gate_and_an_invalid_mapping_but_not_a_removed_one(
    bench: Bench,
) -> None:
    c = bench.c
    bench.cell(3.7)
    await bench.look()
    bench.cell(3.3)
    c.ownership.verified = False
    await bench.looks(2)
    assert c.cells.stopped("bank")
    c.ownership.verified = True
    await bench.restart({"banks": "broken"}, resident=300)
    assert c.cells.stopped("bank") and set((await bench.saved())["stops"]) == {"bank"}
    assert bench.site.one.holding[CURRENT] == 0
    await bench.restart(None)
    assert not c.cells.stopped("bank")
    assert (await bench.saved())["stops"] == {}
    assert bench.cells.status("bank").reason == "no_cell_voltages"


async def test_an_invalid_mapping_does_not_hide_a_lost_record(bench: Bench) -> None:
    await bench.cells.async_stop()
    bench.path.unlink()
    await bench.restart({"banks": "broken"})
    await bench.look()
    assert not bench.path.exists() and not bench.cells.stopped("bank")
    assert bench.cells.status("bank").reason == "mapping_invalid"
    await bench.restart()
    assert bench.cells.status("bank").reason == "record_lost"


async def test_a_record_lost_while_the_gate_is_closed_waits_for_it(bench: Bench) -> None:
    await bench.cells.async_stop()
    bench.path.unlink()
    bench.c.ownership.verified = False
    await bench.restart()
    await bench.look()
    assert bench.cells.stopped("bank") and not bench.path.exists()
    assert bench.site.one.traffic == []
    bench.c.ownership.verified = True
    await bench.look()
    assert bench.cells.status("bank").reason == "record_lost"


async def test_a_site_without_cells_gets_no_check_and_no_file(bench: Bench) -> None:
    await bench.cells.async_stop()
    bench.path.unlink()
    bench.bank = BANK.model_copy(update={
        "packs": (PACK.model_copy(update={"max_cell_entity": None}),)})
    await bench.restart()
    await bench.look()
    assert not bench.cells.stopped("bank") and not bench.path.exists()
    assert bench.state == "unavailable" and bench.site.one.traffic == []


# --- what the owner is told ------------------------------------------------------------------


@pytest.mark.parametrize(("updates", "words"), [
    ({"committed_mode": "protect"}, "in Protect"), ({"committed_mode": "observe"}, "in Observe"),
    ({"manual_session": manual(True)}, "in Temporary manual control"),
    ({"manual_session": manual(False)}, "in Temporary manual control"),
])
async def test_no_cut_outside_optimise_only_a_notice_and_a_repair(
    bench: Bench, updates: dict[str, Any], words: str,
) -> None:
    await bench.site.set(**updates)
    for _ in range(26):
        bench.cell(3.7)
        await bench.poll()
        await bench.look()
    assert bench.site.writes() == [] and bench.state == "not_cut"
    assert len(bench.site.notices) == 1
    assert f"The charge was not cut, because ha-spark makes no cut {words}" in (
        bench.site.notices[0])
    keep = "keep_protection=False" not in repr(updates)
    assert ("won't start or raise a charge until 14:05" in bench.site.notices[0]) is keep
    assert bench.issues() == {"cell_stop_not_cut"}
    # The owner sets 0 A at the inverter: the repair clears.
    bench.site.one.set_holding(CURRENT, [0])
    await bench.poll()
    await bench.look()
    assert bench.issues() == set()
    # At the end nothing raises it here, so the owner is told once.
    bench.cell(3.3)
    await bench.at(END)
    assert not bench.cells.stopped("bank") and len(bench.site.notices) == 2
    assert "Inverter inv1 is at 0 A now" in bench.site.notices[1]


async def test_a_failing_cut_raises_a_repair_after_two_minutes(bench: Bench) -> None:
    fault(bench.site.one, CURRENT, times=99)
    bench.cell(3.7)
    await bench.looks(24)
    assert bench.state == "stopping" and bench.issues() == set()
    await bench.looks(2)
    assert bench.issues() == {"cell_stop_not_zero"}
    await bench.site.set(committed_mode="protect")
    await bench.poll()
    await bench.look()
    assert bench.issues() == {"cell_stop_not_cut"}
    bench.site.one._address_faults.clear()
    await bench.site.set(committed_mode="optimise")
    await bench.look()
    assert bench.state == "stopped" and bench.issues() == set()


async def test_a_permission_that_is_off_is_no_failure_and_an_unreadable_one_is(
    bench: Bench,
) -> None:
    bench.site.one.set_input(33132, frame(permission=0))
    bench.cell(3.7)
    await bench.looks(26)
    assert bench.state == "stopped" and bench.issues() == set()
    # A recent poll that read it as off never hides a read that fails now.
    await bench.c.native.async_refresh(
        bench.c.native.inverters["inv1"], tuple(f for f in FRAMES if f.key == "input_33132"),
        datetime.now(UTC), 0)
    word = bench.site.one.input.pop(33132)
    await bench.look()
    assert bench.state == "stopping"
    await bench.looks(26)
    assert bench.state == "stopping" and bench.issues() == {"cell_stop_not_zero"}
    bench.site.one.set_input(33132, [word])
    await bench.look()
    assert bench.issues() == set()


async def test_a_cell_that_stays_high_without_a_charge_is_told_once_and_clears(
    bench: Bench,
) -> None:
    bench.site.one.set_holding(SLOT1, NIGHT)
    for _ in range(25):
        await bench.poll()
        await bench.looks(1, 3.7)
    assert bench.issues() == {"cell_still_high"} and len(bench.site.notices) == 1
    assert "Something else may be charging it" in bench.site.notices[0]
    await bench.looks(30, 3.7)
    assert len(bench.site.notices) == 1
    await bench.looks(59, 3.449)
    await bench.looks(1, 3.45)  # not low enough: the 5 min start again
    await bench.looks(60, 3.449)
    assert bench.issues() == {"cell_still_high"}
    await bench.looks(1, 3.449)
    assert bench.issues() == set() and bench.site.writes() == []


async def test_a_cell_that_stays_high_after_a_verified_stop_is_told_too(bench: Bench) -> None:
    await bench.looks(23, 3.7)
    assert len(bench.site.notices) == 1 and bench.issues() == set()
    await bench.looks(3, 3.7)
    assert len(bench.site.notices) == 2 and bench.issues() == {"cell_still_high"}


async def test_a_charge_with_a_wide_gap_sends_and_saves_one_summary(bench: Bench) -> None:
    for _ in range(24):
        await bench.poll()
        await bench.looks(1, 3.5, 3.4)
    assert bench.site.notices == [] and bench.site.writes() == []
    bench.cell(3.3, 3.29)
    await bench.at(END)
    assert len(bench.site.notices) == 1
    assert "reached 100 mV in pack pack_a at 12:00" in bench.site.notices[0]
    await bench.looks(3, 3.3, 3.29)
    await bench.c.hass.async_block_till_done(wait_background_tasks=True)
    rows = (await bench.saved())["summaries"]
    assert [(r["bank_id"], r["pack_id"], r["gap_v"]) for r in rows] == [("bank", "pack_a", 0.1)]
    await bench.restart()
    assert bench.cells.attributes("bank")["last_gap_mv"] == 100
    gap = bench.cells.last_summary("bank")
    assert gap is not None
    for _ in range(70):
        bench.cells._summarise("bank", gap)
    await bench.look()
    assert len((await bench.saved())["summaries"]) == 60


async def test_a_stale_cell_never_counts_as_low(bench: Bench) -> None:
    bench.site.one.set_holding(SLOT1, NIGHT)
    for _ in range(25):
        await bench.poll()
        await bench.looks(1, 3.7)
    assert bench.issues() == {"cell_still_high"}
    bench.cell(3.3)
    await bench.looks(80)  # fresh and low for its first minute only
    assert bench.issues() == {"cell_still_high"}


async def test_the_still_high_notice_is_withdrawn_with_its_repair(
    bench: Bench, monkeypatch: pytest.MonkeyPatch,
) -> None:
    withdrawn: list[str] = []
    monkeypatch.setattr("custom_components.ha_spark.notify_target.async_dismiss",
                        lambda hass, notification_id: withdrawn.append(notification_id))
    bench.site.one.set_holding(SLOT1, NIGHT)
    for _ in range(25):
        await bench.poll()
        await bench.looks(1, 3.7)
    assert withdrawn == []
    await bench.looks(61, 3.3)
    assert bench.issues() == set() and withdrawn == ["ha_spark_cell_high_bank"]


async def test_repairs_end_with_a_reload_and_with_the_entry(bench: Bench) -> None:
    fault(bench.site.one, CURRENT, times=999)
    bench.cell(3.7)
    await bench.looks(26)
    assert bench.issues() == {"cell_stop_not_zero"}
    await bench.restart()
    assert bench.issues() == set() and bench.state == "stopping"
    await bench.looks(26)
    assert bench.issues() == {"cell_stop_not_zero"}
    assert await bench.c.hass.config_entries.async_remove(bench.c.entry.entry_id)
    assert bench.issues() == set()


async def test_removal_hands_over_even_when_the_record_cannot_be_deleted(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    called: list[str] = []
    handover = owner_services.async_handover

    async def recorded(*args: Any, **kwargs: Any) -> Any:
        called.append("handover")
        return await handover(*args, **kwargs)

    async def broken(self: CellStore) -> None:
        raise OSError(SECRET)

    monkeypatch.setattr("custom_components.ha_spark.async_handover", recorded)
    monkeypatch.setattr(CellStore, "async_remove", broken)
    await bench.c.hass.config_entries.async_remove(bench.c.entry.entry_id)
    assert called == ["handover"] and SECRET not in caplog.text


async def test_a_planted_token_appears_nowhere(
    bench: Bench, caplog: pytest.LogCaptureFixture,
) -> None:
    bench.cell(3.5)
    await bench.look()
    bench.cell(SECRET, link=SECRET, bus=SECRET)
    await bench.look()
    assert bench.state == "stopped"
    issues = [str(i) for i in ir.async_get(bench.c.hass).issues.values()]
    shown = [*bench.site.notices, *issues, repr(bench.cells.diagnostics()),
             bench.path.read_text(), caplog.text]
    assert bench.site.notices and not [text for text in shown if SECRET in text]


async def test_a_switch_left_off_says_until_when(bench: Bench) -> None:
    bench.site.one.input.pop(33132)
    bench.cell(3.7)
    await bench.look()
    await hold(bench.site, ended=False, committed_mode="protect")
    await bench.site.request("observe")
    assert bench.site.one.holding[POWER] == OFF
    assert "Inverter inv1 was left Off" in bench.site.notices[-1]
    assert "even if you ask, until 14:05" in bench.site.notices[-1]


async def test_the_check_only_ever_writes_the_charge_current(bench: Bench) -> None:
    for moment in (NOW + timedelta(minutes=1), END, NOW + timedelta(days=1)):
        bench.freezer.move_to(moment)
        bench.cell(3.7)
        await bench.at(moment + timedelta(seconds=5))
    written = {(t.address, t.payload) for t in bench.site.one.traffic if t.op == "write"}
    assert written == {(CURRENT, (0,))} and bench.site.one.holding[POWER] == ON


async def test_the_sensor_shows_the_state_and_its_reason(bench: Bench) -> None:
    from custom_components.ha_spark.native_entities import BankCellSafety

    sensor = BankCellSafety(bench.c, "bank")
    assert sensor.native_value == "watching" and sensor.available
    bench.cell(3.7)
    await bench.look()
    assert sensor.native_value == "stopped"
    attributes = sensor.extra_state_attributes
    assert (attributes["reason"], attributes["pack"], attributes["until"]) == (
        "cell_high", "pack_a", END.isoformat())
