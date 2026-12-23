"""The cell safety check's loop (#995, #959 D2-D7): look, stop, save, cut, tell.

Every 5 s ``_sample`` reads each mapped cell from Home Assistant and judges it at once,
before anything waits, so a reading that is gone again by the time a lock is free still
counts. ``_look`` then takes guard.lock and acts on what was judged. The rules are pure
(``cell_safety``); the zero, the start check and the cut live on the charge path
(``native_write``), which asks ``stopped`` for every bank.

Until the first look has run, every checked bank is limited: a stop from before a restart,
or a lost record, is known before any charge write is admitted. The check only lowers: it
never starts a window, raises a current or turns a switch on.

Notices, repairs and logs carry fixed text, pack and inverter ids, times and checked
numbers; never a raw state or an exception's text.
"""

import asyncio
import logging
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from . import notify_target
from .cell_safety import (
    HIGH_CELL_V,
    NEAR_FULL_V,
    BankSample,
    GapState,
    GapSummary,
    Memory,
    PackSample,
    Reading,
    Stop,
    Trigger,
    cell_volts,
    judge,
    resolve_window,
    start_stop,
    stop_over,
    update_end,
    watch_gap,
)
from .cell_store import MAX_SUMMARIES, CellStore, as_data
from .const import DOMAIN
from .native_write import CHARGE_BLOCK_FRAME, GRID_CHARGE_PERMITTED_BIT, CellCut
from .pack_options import BankPacks
from .pack_trust import effective_max_age, owned
from .solis_frames import Reading as NativeReading

if TYPE_CHECKING:
    from .coordinator import SparkCoordinator
    from .topology import Inverter

_LOGGER = logging.getLogger(__name__)

LOOK_EVERY = timedelta(seconds=5)
POLL_MAX_AGE = timedelta(minutes=2)
REPAIR_AFTER = timedelta(minutes=2)
STILL_HIGH_CLEAR = timedelta(minutes=5)
SAVE_WAIT_S = 2.0
LOAD_WAIT_S = 10.0
MAX_PENDING = 720  # an hour of looks
_KEYS = ("cell_stop_not_zero", "cell_stop_not_cut", "cell_stop_not_saved", "cell_still_high")

CheckState = Literal["stopped", "not_cut", "stopping", "unavailable", "watching"]


@dataclass(frozen=True)
class BankStatus:
    """What the sensor and the snapshot show for one bank (D8). Fixed codes only."""

    state: CheckState
    reason: str | None = None
    since: datetime | None = None
    end: datetime | None = None
    pack_id: str | None = None
    volts: float | None = None


def _volts(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".")


def clear_cell_issues(hass: HomeAssistant, entry_id: str) -> None:
    ids = tuple(f"{key}_{entry_id}" for key in _KEYS)
    for domain, issue_id in tuple(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(ids):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


class CellSafety:
    """Per entry: the stops in force, their record, and what the owner is told."""

    def __init__(self, coordinator: "SparkCoordinator") -> None:
        self.coordinator = coordinator
        self.store = CellStore(coordinator.hass, coordinator.entry.entry_id)
        mapping = coordinator.packs.mapping
        # The banks whose every pack has a highest-cell entity. An invalid mapping checks
        # nothing and drops nothing.
        self.checked: dict[str, BankPacks] = {} if mapping is None else {
            b.bank_id: b for b in mapping.banks
            if all(p.max_cell_entity is not None for p in b.packs)}
        self.stops: dict[str, Stop] = {}
        self.summaries: tuple[tuple[str, GapSummary], ...] = ()
        self.ready = False  # the first look has run, so ``stops`` is the whole truth
        self._lost = False  # the record is lost, and its stops aren't made yet
        self._saved: dict[str, Any] | None = None
        self._unsaved_since: datetime | None = None
        self._save_task: asyncio.Task[None] | None = None
        self._memory: dict[str, Memory] = {}
        self._gaps: dict[str, GapState] = {}
        self._pending: dict[str, list[Trigger]] = {}
        # Per bank, the trigger and the verified faces at the last read with no window.
        self._idle: dict[str, tuple[object, object]] = {}
        self._cuts: dict[str, dict[str, CellCut]] = {}
        self._told: set[str] = set()
        self._ended_down: set[str] = set()  # over at load; an inverter may be left at 0 A
        self._charging_since: dict[tuple[str, str], datetime] = {}
        self._high_since: dict[str, datetime] = {}
        self._still_high: dict[str, datetime | None] = {}  # raised; low since
        self._sampled_at = dt_util.utcnow()
        self._shown: object = None
        self._waiting = False
        self._closed = False
        self._unsub: Callable[[], None] | None = None
        coordinator.writes.cell_stopped = self.stopped

    # --- what others ask ------------------------------------------------------

    def stopped(self, bank_id: str) -> bool:
        """The charge path's question, asked inside a write: no await, I/O or exception."""
        return bank_id in self.stops or (not self.ready and bank_id in self.checked)

    def until(self, bank_id: str) -> str:
        """The stop's end in words, for a notice."""
        stop = self.stops.get(bank_id)
        zone = self.coordinator.control.household_zone()
        if stop is None or not stop.known or stop.end is None or zone is None:
            return "until it can confirm that this charge window is over"
        return f"until {stop.end.astimezone(zone):%H:%M}"

    def status(self, bank_id: str) -> BankStatus:
        stop = self.stops.get(bank_id)
        if stop is not None:
            cuts = self._cuts.get(bank_id, {})
            inverters = self._inverters(bank_id)
            state: CheckState = "stopping"
            if inverters and all(self._at_zero(i, cuts) for i in inverters):
                state = "stopped"
            elif not self._cutting():
                state = "not_cut"
            return BankStatus(state, stop.trigger.reason, stop.trigger.at,
                              stop.end if stop.known else None, stop.trigger.pack_id,
                              stop.trigger.volts)
        packs = self.coordinator.packs
        if packs.mapping is None:
            return BankStatus("unavailable", "mapping_invalid")
        if bank_id not in self.checked:
            return BankStatus("unavailable", "no_cell_voltages")
        if not packs.is_open() or not self.ready:
            return BankStatus("unavailable", "gate_closed")
        return BankStatus("watching")

    def last_summary(self, bank_id: str) -> GapSummary | None:
        return next((s for b, s in reversed(self.summaries) if b == bank_id), None)

    def attributes(self, bank_id: str) -> dict[str, str | float | None]:
        """The sensor's attributes, also in the diagnostics download."""
        status, gap = self.status(bank_id), self.last_summary(bank_id)
        return {
            "reason": status.reason, "pack": status.pack_id, "cell_v": status.volts,
            "since": status.since.isoformat() if status.since is not None else None,
            "until": status.end.isoformat() if status.end is not None else None,
            "last_gap_mv": round(gap.gap_v * 1000) if gap is not None else None,
            "last_gap_pack": gap.pack_id if gap is not None else None,
            "last_gap_at": gap.at.isoformat() if gap is not None else None,
            "last_gap_minutes": round(gap.minutes, 1) if gap is not None else None,
            "last_gap_highest_v": gap.highest_v if gap is not None else None,
        }

    def diagnostics(self) -> dict[str, dict[str, str | float | None]]:
        return {bank_id: {"state": self.status(bank_id).state, **self.attributes(bank_id)}
                for bank_id in sorted({*self.checked, *self.stops})}

    # --- lifetime -------------------------------------------------------------

    async def async_start(self) -> None:
        """Load the record and look once. Runs before the supply guard opens."""
        clear_cell_issues(self.coordinator.hass, self.coordinator.entry.entry_id)
        now = dt_util.utcnow()
        try:
            async with asyncio.timeout(LOAD_WAIT_S):
                saved = await self.store.async_load(now)
        except TimeoutError:
            saved = None  # a hung disk must not keep the supply guard closed
        if self._closed:
            return
        if saved is None:
            self._lost = True
        else:
            self._saved, self.summaries = saved.data, saved.summaries
            kept = (saved.stops if self.coordinator.packs.mapping is None else
                    {b: s for b, s in saved.stops.items() if b in self.checked})
            self.stops = {b: s for b, s in kept.items() if not stop_over(s, now)}
            self._told = set(self.stops)
            self._ended_down = kept.keys() - self.stops.keys()
        self._memory = {b: Memory(now, {}) for b in self.checked}
        self._unsub = async_track_time_interval(
            self.coordinator.hass,
            self.coordinator.interval_tick(self.async_tick, "ha-spark cell check"), LOOK_EVERY)
        self.coordinator.entry.async_on_unload(self._cancel)
        await self.async_tick(now)

    def _cancel(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    async def async_stop(self) -> None:
        """No look or save starts after this; a save under way gets a moment to land."""
        self._closed = True
        self._cancel()
        if self._save_task is not None and not self._save_task.done():
            await asyncio.wait({self._save_task}, timeout=SAVE_WAIT_S)
            self._save_task.cancel()

    # --- one look -------------------------------------------------------------

    async def async_tick(self, _now: datetime) -> None:
        if self._closed:
            return
        try:
            self._sampled_at = dt_util.utcnow()
            self._sample(self._sampled_at)
            # A look still waiting for the lock takes up what this one judged.
            if not self._waiting:
                await self._look()
            self._tell(dt_util.utcnow())
        except Exception:
            _LOGGER.warning("A cell safety look failed")
        shown = [(self.status(b), self.last_summary(b)) for b in {*self.checked, *self.stops}]
        if shown != self._shown:
            self._shown = shown
            self.coordinator.async_update_listeners()

    def _sample(self, now: datetime) -> None:
        """Read and judge every checked bank, with nothing awaited."""
        c = self.coordinator
        policy = c.packs.policy
        if not c.packs.is_open() or policy is None:
            self._high_since.clear()
            return
        zone = c.control.household_zone()
        for bank_id, bank in self.checked.items():
            sample = self._read_bank(bank, now)
            self._memory[bank_id], trigger = judge(
                self._memory.setdefault(bank_id, Memory(now, {})), sample)
            if trigger is not None:
                self._keep(bank_id, [*self._pending.get(bank_id, []), trigger])
            window = resolve_window(self._polled(bank_id, now), now, zone)
            self._gaps[bank_id], summary = watch_gap(
                self._gaps.get(bank_id, GapState()), sample, window.end)
            if summary is not None:
                self._summarise(bank_id, summary)
            self._watch_still_high(bank_id, sample, now,
                                   idle=window.known and not window.running)

    def _keep(self, bank_id: str, triggers: list[Trigger]) -> None:
        self._pending[bank_id] = triggers[-MAX_PENDING:]

    def _read_bank(self, bank: BankPacks, now: datetime) -> BankSample:
        states = self.coordinator.hass.states.get
        policy = self.coordinator.packs.policy
        assert policy is not None

        def reading(entity: str) -> Reading:
            state: State | None = states(entity)
            if state is None:
                return Reading(None, None, None)
            unit = state.attributes.get("unit_of_measurement")
            return Reading(state.state, unit if isinstance(unit, str) else None,
                           state.last_reported)

        def link_ok(entity: str | None, good: str | None) -> bool:
            state = states(entity) if entity is not None else None
            return entity is None or state is not None and state.state == good

        bus = states(bank.bus_problem_entity) if bank.bus_problem_entity is not None else None
        return BankSample(now, tuple(
            PackSample(p.id, reading(p.max_cell_entity),
                       reading(p.min_cell_entity) if p.min_cell_entity is not None else None,
                       effective_max_age(p, policy), link_ok(p.link_entity, p.link_good))
            for p in bank.packs if p.max_cell_entity is not None),
            bus is not None and bus.state == "on")

    async def _look(self) -> None:
        """Act on what was judged, under guard.lock and then the bus lock."""
        c = self.coordinator
        guard = c.guard
        if not self._dirty():
            self._unsaved_since = None
        if guard is None or not (self._pending or self.stops or not self.ready or self._dirty()):
            return
        self._waiting = True
        try:
            await guard.lock.acquire()
        finally:
            self._waiting = False
        try:
            if self._closed:
                return
            # The last sample's time, not the clock: a stop whose end falls between the two
            # waits for the next look, whose own sample then judges a new window.
            now, gate = self._sampled_at, owned(c)
            # Taken before anything awaits: a trigger judged from here on belongs to the next
            # look, whose time decides whether an old stop is over.
            pending: dict[str, list[Trigger]] = {}
            if gate:
                pending, self._pending = self._pending, {}
            if gate and self._lost:
                self._lost = False
                lost = Stop(Trigger("record_lost", now, None, None), None)
                self.stops.update({b: lost for b in self.checked if b not in self.stops})
            started: list[str] = []
            for bank_id in tuple(self.stops):
                with self._isolated():
                    await self._follow(bank_id, now, gate)
            # A trigger waits for the gate, and outlives an exception.
            for bank_id, triggers in pending.items():
                if bank_id in self.stops:
                    continue
                taken = False
                with self._isolated():
                    if await self._start(bank_id, triggers, now):
                        started.append(bank_id)
                    taken = True
                if not taken:
                    self._keep(bank_id, [*triggers, *self._pending.get(bank_id, [])])
            if gate and not self.ready:
                self.ready = True
                # Fallback may have verified its schedule at 0 A while every bank was limited.
                for bank_id in self.checked:
                    c.fallback.forget_verified(bank_id)
            self._save(now)
            if started and self._save_task is not None:
                await asyncio.wait({self._save_task}, timeout=SAVE_WAIT_S)
            for bank_id in started:
                c.fallback.forget_verified(bank_id)
            for bank_id in self.stops:
                self._cuts[bank_id] = {}
                with self._isolated():
                    if gate:
                        self._cuts[bank_id] = await c.writes.async_cell_cut_locked(bank_id)
        finally:
            guard.lock.release()

    @contextmanager
    def _isolated(self) -> Iterator[None]:
        """One bank's failure never skips the next bank, the save or a cut."""
        try:
            yield
        except Exception:
            _LOGGER.warning("A cell safety look failed for a battery bank")

    async def _follow(self, bank_id: str, now: datetime, gate: bool) -> None:
        """Resolve an end that is not known yet, and drop a stop that is over."""
        stop: Stop | None = self.stops[bank_id]
        assert stop is not None
        if not stop_over(stop, now):
            if stop.known or not gate:
                return
            stop = update_end(stop, await self._blocks(bank_id, now),
                              self.coordinator.control.household_zone())
            if stop is not None and not stop_over(stop, now):
                self.stops[bank_id] = stop
                return
        del self.stops[bank_id]
        self._cuts.pop(bank_id, None)
        self.coordinator.fallback.forget_verified(bank_id)
        if bank_id in self._told:
            self._told.discard(bank_id)
            self._tell_left_at_zero(bank_id, now)

    async def _start(self, bank_id: str, triggers: Sequence[Trigger], now: datetime) -> bool:
        """A stop, if a charge window was running at one of these triggers."""
        zone = self.coordinator.control.household_zone()
        last = triggers[-1]
        same = (last.reason, last.pack_id), self._faces(bank_id)
        polled = self._polled(bank_id, now)
        # A pack that is silent near full triggers at every look, all day. Once the bus has
        # said that no window runs, the polls repeat it until the cause or a verified face
        # changes. A face written outside ha-spark is then seen by the next poll.
        fresh = self._idle.get(bank_id) != same or not resolve_window(polled, now, zone).known
        blocks = await self._blocks(bank_id, now) if fresh else polled
        for trigger in triggers:
            stop = start_stop(trigger, resolve_window(blocks, trigger.at, zone))
            if stop is not None and not stop_over(stop, now):
                self._idle.pop(bank_id, None)
                self.stops[bank_id] = stop
                return True
        self._idle[bank_id] = same
        return False

    def _faces(self, bank_id: str) -> object:
        """Every charge face ha-spark has verified on this bank; it changes with each write."""
        writes = self.coordinator.writes
        return tuple((writes.verified_windows.get(i.id), writes.verified_slot2.get(i.id),
                      writes.verified_fallback.get(i.id)) for i in self._inverters(bank_id))

    def _inverters(self, bank_id: str) -> "list[Inverter]":
        return [i for i in self.coordinator.native.inverters.values() if i.bank_id == bank_id]

    def _polled_block(self, inverter: "Inverter", now: datetime) -> tuple[int, ...] | None:
        reading = self.coordinator.native.reading(inverter, CHARGE_BLOCK_FRAME)
        if (reading is None or reading.registers is None
                or not timedelta(0) <= now - reading.read_at < POLL_MAX_AGE):
            return None
        return tuple(reading.registers)

    def _polled(self, bank_id: str, now: datetime) -> list[tuple[int, ...] | None]:
        return [self._polled_block(i, now) for i in self._inverters(bank_id)]

    async def _blocks(self, bank_id: str, now: datetime) -> list[tuple[int, ...] | None]:
        """Each inverter's block from the bus, or from a recent poll if that read fails."""
        c = self.coordinator
        blocks: list[tuple[int, ...] | None] = []
        async with c.native.lock:
            for inverter in self._inverters(bank_id):
                try:
                    read = await c.writes._read_slot1(inverter)
                except Exception:
                    read = None
                if read is None:
                    blocks.append(self._polled_block(inverter, now))
                    continue
                words, connection_epoch = read
                blocks.append(words)
                # Newer than any poll, so the next look must not go by an older one.
                c.native.readings[inverter.id][CHARGE_BLOCK_FRAME] = NativeReading(
                    dt_util.utcnow(), words, connection_epoch)
        return blocks

    # --- the record -----------------------------------------------------------

    def _data(self) -> dict[str, Any]:
        return as_data(self.stops, self.summaries)

    def _dirty(self) -> bool:
        # A lost record stays lost until its stops are made: writing now would forget it.
        # A site that never had a checked bank gets no file.
        return (not self._lost and (self._saved is not None or bool(self.checked))
                and self._data() != self._saved)

    def _save(self, now: datetime) -> None:
        """Start a save if one is due. One at a time, so an old one never lands last."""
        if not self._dirty():
            self._unsaved_since = None
            return
        if self._unsaved_since is None:
            self._unsaved_since = now
        if self._closed:
            return  # a later session, or a removal, owns the file now
        if self._save_task is not None and not self._save_task.done():
            return
        data = self._data()

        async def write() -> None:
            if await self.store.async_save(data):
                self._saved = data

        # Not a task of the entry: an unload must not cut a write in half.
        self._save_task = self.coordinator.hass.async_create_background_task(
            write(), "ha-spark cell safety save")

    # --- what the owner is told -----------------------------------------------

    def _cutting(self) -> bool:
        state = self.coordinator.authority.state
        return (state is not None and owned(self.coordinator)
                and self.coordinator.writes._cell_cut_mode(state))

    def _mode_words(self) -> str:
        state = self.coordinator.authority.state
        if state is None or not owned(self.coordinator):
            return "while its authority isn't confirmed"
        if state.manual_session is not None:
            return "in Temporary manual control"
        if state.committed_mode == "optimise":
            return "while it changes mode"
        return f"in {state.committed_mode.capitalize()}"

    def _permission_off(self, inverter: "Inverter", now: datetime) -> bool:
        reading = self.coordinator.native.reading(inverter, "input_33132")
        return (reading is not None and bool(reading.registers)
                and timedelta(0) <= now - reading.read_at < POLL_MAX_AGE
                and reading.registers is not None
                and not reading.registers[0] & GRID_CHARGE_PERMITTED_BIT)

    def _at_zero(self, inverter: "Inverter", cuts: dict[str, CellCut]) -> bool:
        """A verified 0 A, or a permission read as off: nothing is left to cut."""
        if self.coordinator.writes.zero_current_verified(inverter):
            return True
        result = cuts.get(inverter.id)
        return (result == "permission_off"
                or result != "failed" and self._permission_off(inverter, dt_util.utcnow()))

    def _notice(self, key: str, title: str, message: str) -> None:
        notify_target.async_notice(
            self.coordinator.hass, self.coordinator.entry,
            notification_id=f"ha_spark_cell_{key}", title=title, message=message)

    def _issue(self, key: str, target: str, present: bool, **placeholders: str) -> None:
        issue_id = f"{key}_{self.coordinator.entry.entry_id}" + (f"_{target}" if target else "")
        if not present:
            ir.async_delete_issue(self.coordinator.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.coordinator.hass, DOMAIN, issue_id, is_fixable=False,
            severity=ir.IssueSeverity.WARNING, translation_key=key,
            translation_placeholders=placeholders)

    def _tell(self, now: datetime) -> None:
        """Notices and repairs for the stops as this look left them."""
        for bank_id, stop in self.stops.items():
            if bank_id not in self._told:
                self._told.add(bank_id)
                self._tell_stop(bank_id, stop)
        for bank_id in tuple(self._ended_down):
            if bank_id in self.stops:
                self._ended_down.discard(bank_id)
            elif (self.coordinator.authority.state is not None
                    and all(block is not None for block in self._polled(bank_id, now))):
                self._ended_down.discard(bank_id)
                self._tell_left_at_zero(bank_id, now)
        self._watch_uncut(now)
        stops = self._saved.get("stops") if self._saved is not None else {}
        unsaved = self._unsaved_since if self._data()["stops"] != stops else None
        self._issue("cell_stop_not_saved", "",
                    unsaved is not None and now - unsaved >= REPAIR_AFTER)

    def _tell_stop(self, bank_id: str, stop: Stop) -> None:
        trigger = stop.trigger
        volts = _volts(trigger.volts) if trigger.volts is not None else ""
        cause = {
            "cell_high": f"A cell in pack {trigger.pack_id} reached {volts} V.",
            "pack_lost": f"Pack {trigger.pack_id} stopped reporting its cells near full; "
                         f"its highest cell was last at {volts} V.",
            "no_reading": f"Pack {trigger.pack_id} has given no cell reading since ha-spark "
                          "started.",
            "record_lost": "ha-spark's record of earlier cell stops is missing or unreadable.",
        }[trigger.reason]
        until = self.until(bank_id)
        action = (f"ha-spark is stopping the charge {until}." if self._cutting() else
                  f"The charge was not cut, because ha-spark makes no cut {self._mode_words()}.")
        if not self._cutting() and self.coordinator.writes.cell_limited(bank_id):
            action += f" It won't start or raise a charge {until}."
        self._notice(f"stop_{bank_id}", "ha-spark stopped charging" if self._cutting()
                     else "Battery cell warning", f"{cause} {action}")

    def _tell_left_at_zero(self, bank_id: str, now: datetime) -> None:
        """Outside Optimise nothing raises the current again: tell the owner once."""
        state = self.coordinator.authority.state
        if state is None or state.committed_mode == "optimise" and state.manual_session is None:
            return
        for inverter in self._inverters(bank_id):
            block = self._polled_block(inverter, now)
            if (block[0] == 0 if block is not None
                    else self.coordinator.writes.zero_current_verified(inverter)):
                self._notice(
                    f"zero_{inverter.id}", "Charge current is at 0 A",
                    f"The cell safety stop has ended. Inverter {inverter.id} is at 0 A now, and "
                    f"nothing raises it {self._mode_words()}. Set its charge current if you "
                    "want it to charge.")

    def _watch_uncut(self, now: datetime) -> None:
        """Above 0 A for 2 min during a stop: a repair that says whether a cut is tried."""
        live: set[tuple[str, str]] = set()
        cutting = self._cutting()
        for bank_id in self.stops:
            cuts = self._cuts.get(bank_id, {})
            for inverter in self._inverters(bank_id):
                block = self._polled_block(inverter, now)
                # Where no cut is made nothing verifies a zero, so a polled one will do.
                if self._at_zero(inverter, cuts) or (
                        not cutting and block is not None and block[0] == 0):
                    continue
                live.add((bank_id, inverter.id))
        for key in tuple(self._charging_since):
            if key not in live:
                del self._charging_since[key]
                for issue in ("cell_stop_not_zero", "cell_stop_not_cut"):
                    self._issue(issue, "_".join(key), False)
        for key in live:
            if now - self._charging_since.setdefault(key, now) >= REPAIR_AFTER:
                raised, other = (("cell_stop_not_zero", "cell_stop_not_cut") if cutting else
                                 ("cell_stop_not_cut", "cell_stop_not_zero"))
                self._issue(other, "_".join(key), False)
                self._issue(raised, "_".join(key), True, inverter=key[1])

    def _watch_still_high(self, bank_id: str, sample: BankSample, now: datetime, *,
                          idle: bool) -> None:
        """High for 2 min although ha-spark isn't charging: something else may be."""
        cells = [(cell_volts(p.highest, now, p.max_age), p.pack_id) for p in sample.packs]
        high = [(v, pack) for v, pack in cells if v is not None and v > HIGH_CELL_V]
        if bank_id in self._still_high:
            low = all(v is not None and v < NEAR_FULL_V for v, _ in cells)
            since = (self._still_high[bank_id] or now) if low else None
            self._still_high[bank_id] = since
            if since is not None and now - since >= STILL_HIGH_CLEAR:
                del self._still_high[bank_id]
                self._issue("cell_still_high", bank_id, False)
                notify_target.async_dismiss(
                    self.coordinator.hass, f"ha_spark_cell_high_{bank_id}")
            return
        inverters = self._inverters(bank_id)
        cuts = self._cuts.get(bank_id, {})
        quiet = idle or bool(inverters) and all(self._at_zero(i, cuts) for i in inverters)
        if not high or not quiet:
            self._high_since.pop(bank_id, None)
            return
        if now - self._high_since.setdefault(bank_id, now) < REPAIR_AFTER:
            return
        self._high_since.pop(bank_id)
        self._still_high[bank_id] = None
        volts, pack = max(high)
        self._issue("cell_still_high", bank_id, True, pack=pack, volts=_volts(volts))
        self._notice(f"high_{bank_id}", "Battery cell still high",
                     f"A cell in pack {pack} is still at {_volts(volts)} V, and ha-spark isn't "
                     "charging this battery. Something else may be charging it.")

    def _summarise(self, bank_id: str, summary: GapSummary) -> None:
        self.summaries = (*self.summaries, (bank_id, summary))[-MAX_SUMMARIES:]
        zone = self.coordinator.control.household_zone() or UTC
        self._notice(
            f"gap_{bank_id}", "Battery cell gap",
            f"During the last charge the gap between the highest and lowest cell reached "
            f"{summary.gap_v * 1000:.0f} mV in pack {summary.pack_id} at "
            f"{summary.at.astimezone(zone):%H:%M}. It was above 50 mV for "
            f"{summary.minutes:.0f} min, and the highest cell was {_volts(summary.highest_v)} V.")
