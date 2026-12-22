"""Cell safety rules for a bank's charge guard (#992, part of #959 D2-D4, D7). Pure.

``judge`` turns one look's cell readings into at most one trigger, keeping each
pack's last fresh highest cell in memory. ``charge_faces`` decodes an inverter's
charge halves from the 30-word Slot-1 block, and ``running_end`` /
``resolve_window`` time a stop's end on the household clock, DST folds and
skipped hours included. ``watch_gap`` gathers the cell-gap summary of one
charge window. A later ticket does the reading, saving and notices.

Nothing here reads Home Assistant, writes, stores or logs. Every value from
outside is refused rather than trusted: a bad reading is not fresh, an
unreadable inverter or a missing zone is a running window whose end is not
known (doubt never reads as safe), and no bad input raises.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from math import isfinite
from typing import Literal

HIGH_CELL_V = 3.650          # a stop starts strictly above
NEAR_FULL_V = 3.450          # "near full" is at or above
GAP_V = 0.050                # the gap watch counts strictly above
WINDOW_PAD = timedelta(minutes=5)
NO_READING_WAIT = timedelta(minutes=2)
UNKNOWN_END_MAX = timedelta(hours=24)
PAIR_MAX = timedelta(seconds=30)
GAP_HOLD = timedelta(minutes=1)

StopReason = Literal["cell_high", "pack_lost", "no_reading", "record_lost"]

# The largest float noise two mV-scale cells can leave in a gap; rounding to it
# keeps "exactly 50 mV" below the threshold instead of a hair above it.
_GAP_DECIMALS = 9

_ONE_SECOND = timedelta(seconds=1)


@dataclass(frozen=True)
class Reading:
    """One entity as Home Assistant holds it."""

    value: str | None
    unit: str | None
    reported_at: datetime | None


@dataclass(frozen=True)
class PackSample:
    """One pack's cell entities at a look. ``link_ok`` is True when no link is mapped."""

    pack_id: str
    highest: Reading
    lowest: Reading | None
    max_age: timedelta
    link_ok: bool


@dataclass(frozen=True)
class BankSample:
    """Everything one look read: the packs of one bank and its bus problem entity."""

    taken_at: datetime
    packs: tuple[PackSample, ...]
    bus_problem: bool


@dataclass(frozen=True)
class Memory:
    """Per bank, in memory only: when the check loaded and each pack's last fresh
    highest cell. A pack missing from ``last_high_v`` has not reported well since
    load."""

    loaded_at: datetime
    last_high_v: Mapping[str, float]


@dataclass(frozen=True)
class Trigger:
    """What started (or would start) a stop, at the look that judged it."""

    reason: StopReason
    at: datetime
    pack_id: str | None
    volts: float | None


@dataclass(frozen=True)
class Face:
    """One charge half on the household wall clock."""

    start: time
    end: time


@dataclass(frozen=True)
class WindowEnd:
    """What the bank's inverters say about a charge window at one moment.

    ``running`` with ``end`` None is a running window whose end is not known;
    ``known`` is False until every inverter of the bank has read.
    """

    running: bool
    end: datetime | None
    known: bool = False


@dataclass(frozen=True)
class Stop:
    """What a later ticket saves: the trigger, the stop's end and whether it is known."""

    trigger: Trigger
    end: datetime | None
    known: bool = False


@dataclass(frozen=True)
class GapSummary:
    """One charge window's cell-gap verdict: the largest gap and its pack and
    moment, the highest cell on any pack, and the minutes any pack was over."""

    pack_id: str
    gap_v: float
    at: datetime
    highest_v: float
    minutes: float


@dataclass(frozen=True)
class GapState:
    """What one charge window's gap watch has gathered; ``GapState()`` is empty.

    ``end`` is the padded end being watched, followed while a replan moves it
    later and held once the window is over until the summary is sent. ``runs``
    holds, per pack counting at the last sample, the first and last taken-at of
    its unbroken run. A restart begins from ``GapState()`` and so loses
    everything gathered before it.
    """

    end: datetime | None = None
    last_at: datetime | None = None
    minutes_s: float = 0.0
    held: bool = False
    runs: Mapping[str, tuple[datetime, datetime]] = field(default_factory=dict)
    best_pack: str | None = None
    best_gap_v: float | None = None
    best_at: datetime | None = None
    highest_v: float | None = None


def _number(value: str | None) -> float | None:
    """A finite number, or None. Booleans, text, NaN and infinity are refused.

    Only a string is a number here: the field's type is the contract, and a
    ``bool`` sneaked in as ``int`` must never read as volts.
    """
    if not isinstance(value, str):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if isfinite(number) else None


def cell_volts(reading: Reading | None, now: datetime, max_age: timedelta) -> float | None:
    """A fresh cell voltage in V, or None (D2).

    Fresh uses that entity's own report time, never a sibling's: present,
    timezone-aware, no older than ``max_age`` and not in the future, with a
    value in V above 0 and below 5. A naive report time is simply not fresh.
    """
    if reading is None or reading.unit != "V":
        return None
    volts = _number(reading.value)
    if volts is None or not 0 < volts < 5:
        return None
    reported = reading.reported_at
    if reported is None or reported.tzinfo is None or now.tzinfo is None:
        return None
    age = now - reported
    if age < timedelta(0) or age > max_age:
        return None
    return volts


def judge(memory: Memory, sample: BankSample) -> tuple[Memory, Trigger | None]:
    """One look at the bank: at most one trigger, and the memory it leaves (D3).

    Every pack is judged, whatever its SoC or trust: a bad SoC never hides a
    cell. Priority across the bank is a high cell (highest voltage first), then
    a lost pack, then a pack that never reported; ties within a reason go to
    the first pack in the sample. A fresh reading is stored even when it
    triggers nothing, and a loss is judged against the last fresh value, from
    before this sample or in it. This function knows nothing of windows or of a
    stop already running: the caller drops triggers while one stop holds, one
    stop per bank at a time.
    """
    now = sample.taken_at
    stored: dict[str, float] = {}
    high: tuple[float, str] | None = None
    lost: tuple[float, str] | None = None
    silent: str | None = None
    for pack in sample.packs:
        pack_id = pack.pack_id
        volts = cell_volts(pack.highest, now, pack.max_age)
        if volts is not None:
            stored[pack_id] = volts
            if volts > HIGH_CELL_V:
                if high is None or volts > high[0]:
                    high = (volts, pack_id)
            elif volts >= NEAR_FULL_V and (not pack.link_ok or sample.bus_problem):
                if lost is None:
                    lost = (volts, pack_id)
            continue
        last = memory.last_high_v.get(pack_id)
        if last is not None:
            # Not fresh now: the last fresh value decides whether this pack is
            # worth stopping for, and staleness alone is the loss.
            if last >= NEAR_FULL_V and lost is None:
                lost = (last, pack_id)
        elif now - memory.loaded_at > min(pack.max_age, NO_READING_WAIT):
            if silent is None:
                silent = pack_id
    trigger: Trigger | None = None
    if high is not None:
        trigger = Trigger("cell_high", now, high[1], high[0])
    elif lost is not None:
        trigger = Trigger("pack_lost", now, lost[1], lost[0])
    elif silent is not None:
        trigger = Trigger("no_reading", now, silent, None)
    books = dict(memory.last_high_v)
    books.update(stored)
    return Memory(memory.loaded_at, books), trigger


def charge_faces(words: Sequence[int]) -> tuple[Face, ...] | None:
    """The charge halves of one 30-word Slot-1 block (D4), or None when unreadable.

    Word 0 is the shared current; the charge halves (start hour, start minute,
    end hour, end minute) are words 2-5, 12-15 and 22-25. A block that isn't 30
    words, or holds a non-integer anywhere (``bool`` included), or an impossible
    clock time in any charge half is unreadable, never "no window". All zeros
    and an equal start and end are simply no window. The discharge halves are
    ignored.
    """
    if len(words) != 30 or any(type(word) is not int for word in words):
        return None
    faces: list[Face] = []
    for base in (2, 12, 22):
        start_h, start_m, end_h, end_m = (
            words[base], words[base + 1], words[base + 2], words[base + 3],
        )
        if not (0 <= start_h <= 23 and 0 <= start_m <= 59
                and 0 <= end_h <= 23 and 0 <= end_m <= 59):
            return None
        if (start_h, start_m) == (end_h, end_m):
            continue
        faces.append(Face(time(start_h, start_m), time(end_h, end_m)))
    return tuple(faces)


def _instant(day: date, wall: time, zone: tzinfo, fold: int) -> datetime:
    """The UTC instant a household wall time lands on ``day``, or the skip moment.

    In the repeated autumn hour ``fold`` 0 picks the first occurrence and 1 the
    second, so a window that night may last an hour longer. A wall time the
    spring clock skips is the moment of the skip itself, found by bisecting the
    offset change between the two instants the naive time straddles — never
    half an hour to either side of it.
    """
    naive = datetime.combine(day, wall.replace(fold=0))
    utc = naive.replace(tzinfo=zone, fold=fold).astimezone(UTC)
    if utc.astimezone(zone).replace(tzinfo=None) == naive:
        return utc
    after = naive.replace(tzinfo=zone, fold=0).astimezone(UTC)
    before = naive.replace(tzinfo=zone, fold=1).astimezone(UTC)
    new_offset = after.astimezone(zone).utcoffset()
    while after - before > _ONE_SECOND:
        middle = before + (after - before) / 2
        if middle.astimezone(zone).utcoffset() == new_offset:
            after = middle
        else:
            before = middle
    # The bisection stops within a second above the skip, which falls on a whole second.
    return after.replace(microsecond=0)


def running_end(faces: Iterable[Face], at: datetime, zone: tzinfo) -> datetime | None:
    """The padded end, in UTC, of the occurrence running at ``at`` (D4).

    An occurrence runs from 5 min before its start to 5 min after its end, both
    edges as UTC instants, and the end returned is that padded end — the latest
    one if several run. Occurrences beginning yesterday, today and tomorrow
    (household dates) cover midnight, the pad before a 00:02 start and windows
    over midnight. An occurrence whose end is not after its start in UTC does
    not exist.
    """
    moment = at.astimezone(UTC)
    today = at.astimezone(zone).date()
    best: datetime | None = None
    for face in faces:
        if face.start == face.end:
            continue
        for day in (today - timedelta(days=1), today, today + timedelta(days=1)):
            start = _instant(day, face.start, zone, 0)
            end_day = day if face.end > face.start else day + timedelta(days=1)
            end = _instant(end_day, face.end, zone, 1)
            if end <= start or start - WINDOW_PAD > moment or moment >= end + WINDOW_PAD:
                continue
            padded = end + WINDOW_PAD
            if best is None or padded > best:
                best = padded
    return best


def resolve_window(
    blocks: Sequence[Sequence[int] | None], at: datetime, zone: tzinfo | None
) -> WindowEnd:
    """Every inverter of the bank's Slot-1 blocks, judged together (D4).

    All readable: the window runs or it doesn't, and the end is known. Any
    unreadable block, no zone or no inverter is doubt, and doubt is a running
    window whose end is not known — with the latest end of whatever did read
    as a provisional one.
    """
    if zone is None or not blocks:
        return WindowEnd(True, None, False)
    readable: list[tuple[Face, ...]] = []
    clean = True
    for block in blocks:
        faces = charge_faces(block) if block is not None else None
        if faces is None:
            clean = False
        else:
            readable.append(faces)
    latest: datetime | None = None
    for faces in readable:
        end = running_end(faces, at, zone)
        if end is not None and (latest is None or end > latest):
            latest = end
    if not clean:
        return WindowEnd(True, latest, False)
    return WindowEnd(latest is not None, latest, True)


def start_stop(trigger: Trigger, window: WindowEnd) -> Stop | None:
    """A stop only inside a running window, its end as resolved at the trigger."""
    if not window.running:
        return None
    return Stop(trigger, window.end, window.known)


def update_end(
    stop: Stop, blocks: Sequence[Sequence[int] | None], zone: tzinfo | None
) -> Stop | None:
    """Re-resolve a stop's end, always for the moment of the trigger (D4).

    A known end is returned unchanged. While anything is unreadable the stop
    keeps its end, provisional at best and only ever later. Once everything
    reads, the end is saved — never earlier than one already read — or the stop
    is over (None) when no window was running at the trigger and no end had
    been read before.
    """
    if stop.known:
        return stop
    resolved = resolve_window(blocks, stop.trigger.at, zone)
    if not resolved.known:
        if resolved.end is not None and (stop.end is None or resolved.end > stop.end):
            return Stop(stop.trigger, resolved.end, False)
        return stop
    if not resolved.running:
        if stop.end is None:
            return None
        return Stop(stop.trigger, stop.end, True)
    end = resolved.end
    if end is None:
        # resolve_window's running always carries an end; if it ever didn't,
        # the unknown-end cap is the safe answer, not a stop that just ends.
        return stop
    if stop.end is not None and stop.end > end:
        end = stop.end
    return Stop(stop.trigger, end, True)


def stop_over(stop: Stop, now: datetime) -> bool:
    """The stop is over at or after its end (D4).

    An end not known lasts at most 24 h from the trigger; a provisional end
    read meanwhile never shortens that, so the deadline is the later of the two.
    """
    if stop.known and stop.end is not None:
        return now >= stop.end
    deadline = stop.trigger.at + UNKNOWN_END_MAX
    if stop.end is not None and stop.end > deadline:
        deadline = stop.end
    return now >= deadline


def watch_gap(
    state: GapState, sample: BankSample, window_end: datetime | None
) -> tuple[GapState, GapSummary | None]:
    """Fold one look into the gap watch (D4: gap watch).

    ``window_end`` is ``running_end`` for this sample on polled faces, or None
    when no window runs, so the watch adds no bus reads of its own. Samples
    count only while ``window_end`` says a window runs. One summary per window:
    sent on the first call at or after the end being watched, whatever that
    sample's readings say,
    then the state is empty for the next window. A sample counts only when both
    cells are fresh, reported within 30 s of each other, the highest is not
    below the lowest, it is at or above NEAR_FULL_V and the gap is above
    GAP_V; one pack holding that for 60 s unbroken makes the summary exist.
    """
    taken_at = sample.taken_at
    if state.end is not None and taken_at >= state.end:
        if (
            state.held
            and state.best_pack is not None
            and state.best_gap_v is not None
            and state.best_at is not None
            and state.highest_v is not None
        ):
            summary = GapSummary(
                state.best_pack, state.best_gap_v, state.best_at,
                state.highest_v, state.minutes_s / 60.0,
            )
        else:
            summary = None
        return GapState(), summary

    end = state.end
    if end is None:
        if window_end is None:
            # Nothing counts outside a window, and an empty state stays empty.
            return state, None
        end = window_end
    elif window_end is not None and window_end > end:
        # A replan may move the end later; follow it while the window runs. An
        # earlier end is not something a replan does, so the watch keeps its own.
        end = window_end

    counting: dict[str, tuple[float, float]] = {}
    seen: list[float] = []
    for pack in sample.packs:
        highest = cell_volts(pack.highest, taken_at, pack.max_age)
        if highest is not None:
            seen.append(highest)
        if window_end is None or pack.lowest is None:
            continue
        lowest = cell_volts(pack.lowest, taken_at, pack.max_age)
        if highest is None or lowest is None:
            continue
        reported_high = pack.highest.reported_at
        reported_low = pack.lowest.reported_at
        # Both fresh, so both carry report times; the None check only narrows.
        if reported_high is None or reported_low is None:
            continue
        if abs(reported_high - reported_low) > PAIR_MAX or highest < lowest:
            continue
        gap = round(highest - lowest, _GAP_DECIMALS)
        if highest < NEAR_FULL_V or gap <= GAP_V:
            continue
        counting[pack.pack_id] = (highest, gap)

    minutes_s = state.minutes_s
    # An interval counts once when a pack counted at the previous sample and
    # counts again now; that is the union of the packs' unbroken stretches.
    if state.last_at is not None and any(pack_id in state.runs for pack_id in counting):
        # A clock stepped back must not take minutes away.
        minutes_s += max(0.0, (taken_at - state.last_at).total_seconds())
    runs = {
        pack_id: run for pack_id, run in state.runs.items() if pack_id in counting
    }
    held = state.held
    for pack_id in counting:
        first = runs[pack_id][0] if pack_id in runs else taken_at
        runs[pack_id] = (first, taken_at)
        if taken_at - first >= GAP_HOLD:
            held = True

    best_pack, best_gap_v, best_at = state.best_pack, state.best_gap_v, state.best_at
    highest_v = state.highest_v
    if counting:
        highest_v = max(seen if highest_v is None else [*seen, highest_v])
    for pack_id, (_, gap) in counting.items():
        if best_gap_v is None or gap > best_gap_v:
            best_pack, best_gap_v, best_at = pack_id, gap, taken_at

    return (
        GapState(
            end=end,
            last_at=taken_at,
            minutes_s=minutes_s,
            held=held,
            runs=runs,
            best_pack=best_pack,
            best_gap_v=best_gap_v,
            best_at=best_at,
            highest_v=highest_v,
        ),
        None,
    )
