"""Home screen logic, run under Node: wording tables and the visible-refresh loop."""

import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

SCREEN = Path(__file__).resolve().parents[1] / "ha_spark" / "api" / "static" / "home.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node is not installed")


def run_module(script: str) -> object:
    result = subprocess.run(
        [NODE, "--input-type=module", "-e", script],
        capture_output=True, text=True, check=True, timeout=30,
    )
    return json.loads(result.stdout)


DEVICE_WORDS = [
    ("unvalidated_identity", "the inverter's identity has not been validated"),
    ("identity_read_failed", "the inverter's identity could not be read"),
    ("v2_tou_firmware", "the firmware has a known time-of-use fault"),
    ("caching_on", "gateway caching is on"),
    ("gateway_not_owned", "ha-spark does not own the gateway"),
    ("unreachable", "the device could not be reached"),
    ("held_identity_remapped", "the held identity was remapped"),
]


@pytest.mark.parametrize("code,words", [*DEVICE_WORDS, *[
    ("reason_canary", "an unlisted reason"),
    ("__proto__", "an unlisted reason"),
    ("constructor", "an unlisted reason"),
    (None, "an unlisted reason"),
]])
def test_device_reason_words(code: str | None, words: str) -> None:
    script = (
        f"const {{deviceReasonWords}} = await import({json.dumps(SCREEN.as_uri())});"
        f"console.log(JSON.stringify(deviceReasonWords({json.dumps(code)})));"
    )
    assert run_module(script) == words


@pytest.mark.parametrize("code,words", [
    ("connected", "Connected"),
    ("unreachable", "Unreachable"),
    ("never_connected", "Never connected"),
    ("version_skew", "Version mismatch"),
    ("link_canary", "Unknown"),
    ("__proto__", "Unknown"),
])
def test_link_words(code: str, words: str) -> None:
    script = (
        f"const {{linkWords}} = await import({json.dumps(SCREEN.as_uri())});"
        f"console.log(JSON.stringify(linkWords({json.dumps(code)})));"
    )
    assert run_module(script) == words


@pytest.mark.parametrize("code,words", [
    ("packs", "the battery packs"),
    ("inverter", "the inverter"),
    ("source_canary", "another source"),
    ("__proto__", "another source"),
    ("constructor", "another source"),
    (None, "another source"),
])
def test_source_words(code: str | None, words: str) -> None:
    script = (
        f"const {{sourceWords}} = await import({json.dumps(SCREEN.as_uri())});"
        f"console.log(JSON.stringify(sourceWords({json.dumps(code)})));"
    )
    assert run_module(script) == words


PACK_WORDS = [
    ("no_reading", "no reading yet"),
    ("bad_value", "a reading is not valid"),
    ("link_down", "the pack's link is down"),
    ("bus_problem", "the bank's bus reported a problem"),
    ("report_time_future", "the pack's report time is in the future"),
    ("stale", "the pack's report is stale"),
]


@pytest.mark.parametrize("code,words", [*PACK_WORDS, *[
    ("ok", "an unlisted problem"),
    ("reason_canary", "an unlisted problem"),
    ("__proto__", "an unlisted problem"),
    ("constructor", "an unlisted problem"),
    (None, "an unlisted problem"),
]])
def test_pack_reason_words(code: str | None, words: str) -> None:
    script = (
        f"const {{packReasonWords}} = await import({json.dumps(SCREEN.as_uri())});"
        f"console.log(JSON.stringify(packReasonWords({json.dumps(code)})));"
    )
    assert run_module(script) == words


def test_pack_figure_rounds_and_never_shows_a_bad_value() -> None:
    script = (
        f"const {{packFigure}} = await import({json.dumps(SCREEN.as_uri())});"
        "console.log(JSON.stringify(["
        "packFigure(51.06), packFigure(3.3125, 2), packFigure(null),"
        "packFigure(undefined), packFigure(NaN), packFigure(Infinity),"
        "packFigure('51'), packFigure(true)]));"
    )
    assert run_module(script) == [
        "51.1", "3.31", "unavailable", "unavailable", "unavailable", "unavailable",
        "unavailable", "unavailable",
    ]


# --- the 60 s refresh loop, with fake timers and a stubbed visibilityState ------------------------
#
# Each case is a list of steps ("advance" runs the due repeating timers):
#   {advance: ms} | hide | show | stop
# The harness reports the tick count, whether the visibilitychange listener is
# attached, and whether a repeating timer is still scheduled.

CASES = {
    "visible_ticks_every_60_s": [
        {"advance": 60000}, {"advance": 60000}, {"advance": 60000}, {"advance": 30000},
    ],
    "hidden_never_ticks": [
        "hide", {"advance": 60000}, {"advance": 60000},
    ],
    "one_fetch_on_becoming_visible_then_periodic": [
        {"advance": 60000}, "hide", {"advance": 120000}, "show", {"advance": 60000},
    ],
    "stops_after_leaving_home": [
        "stop", {"advance": 60000}, {"advance": 60000},
    ],
    "a_spurious_show_while_visible_does_not_extra_tick": [
        "show", {"advance": 0},
    ],
}

HARNESS = """
const {startVisibleRefresh} = await import(MODULE);
const cases = CASES;
const out = {};
for (const [name, steps] of Object.entries(cases)) {
    let now = 0, ticks = 0, visible = true;
    const timers = new Map();
    let nextHandle = 1;
    const listeners = new Map();
    const stop = startVisibleRefresh({
        isVisible: () => visible,
        onTick: () => ticks++,
        intervalMs: 60000,
        addEventListener: (type, listener) => listeners.set(type, listener),
        removeEventListener: (type) => listeners.delete(type),
        startTimer: (callback) => {
            const handle = nextHandle++;
            timers.set(handle, {next: now + 60000, callback});
            return handle;
        },
        stopTimer: (handle) => timers.delete(handle),
    });
    for (const step of steps) {
        if (step === "hide" || step === "show") {
            visible = step === "show";
            listeners.get("visibilitychange")();
        } else if (step === "stop") {
            stop();
        } else {
            now += step.advance;
            for (const timer of [...timers.values()]) {
                while (timer.next <= now) {
                    timer.next += 60000;
                    timer.callback();
                }
            }
        }
    }
    out[name] = {ticks, listening: listeners.has("visibilitychange"),
                 scheduled: timers.size};
}
console.log(JSON.stringify(out));
"""


@pytest.mark.parametrize("case,expected", [
    ("visible_ticks_every_60_s", {"ticks": 3, "listening": True, "scheduled": 1}),
    ("hidden_never_ticks", {"ticks": 0, "listening": True, "scheduled": 0}),
    ("one_fetch_on_becoming_visible_then_periodic",
     {"ticks": 3, "listening": True, "scheduled": 1}),
    ("stops_after_leaving_home", {"ticks": 0, "listening": False, "scheduled": 0}),
    ("a_spurious_show_while_visible_does_not_extra_tick",
     {"ticks": 0, "listening": True, "scheduled": 1}),
])
def test_visible_refresh(case: str, expected: dict) -> None:
    script = (
        f"const MODULE = {json.dumps(SCREEN.as_uri())};\n"
        f"const CASES = {json.dumps({case: CASES[case]})};\n{HARNESS}"
    )
    assert run_module(script)[case] == expected


# --- the energy timeline's blocks (#1081) --------------------------------------------------------

TIMELINE = SCREEN.with_name("home_timeline.js")


def rest_of_day(slots: list[tuple[str, list[str]]], now: str) -> dict | None:
    timeline = {"slot_minutes": 30, "slots": [
        {"start": start, "actions": actions} for start, actions in slots]}
    return run_module(
        f"const {{restOfDay}} = await import({json.dumps(TIMELINE.as_uri())});"
        f"console.log(JSON.stringify(restOfDay({json.dumps(timeline)}, Date.parse("
        f"{json.dumps(now)}))));"
    )


def half_hours(start: str, count: int, zone: str = "Europe/London") -> list[str]:
    first = datetime.fromisoformat(start).astimezone(UTC)
    return [(first + timedelta(minutes=30 * i)).astimezone(ZoneInfo(zone)).isoformat()
            for i in range(count)]


def words(day: dict, action: str) -> list[str]:
    return [block["words"] for block in day["blocks"][action]]


def test_timeline_has_the_plans_own_half_hours() -> None:
    plan = json.loads((Path(__file__).parent / "fixtures/ui/base/plan.json").read_text())
    slots = plan["timeline"]["slots"]
    day = rest_of_day([(s["start"], s["actions"]) for s in slots], plan["timeline"]["now"])
    assert day is not None
    for action in ("charge", "hold", "export"):
        expected = [datetime.fromisoformat(s["start"]).timestamp() * 1000 for s in slots
                    if action in s["actions"] and s["start"].startswith("2026-01-16")]
        covered = [at for block in day["blocks"][action]
                   for at in range(block["from"], block["until"], 30 * 60000)]
        assert covered == expected


def test_timeline_starts_at_now_and_names_the_end() -> None:
    starts = half_hours("2026-07-01T20:00:00+01:00", 20)
    slots = [(s, ["charge"] if i < 2 or i > 5 else ["skip"]) for i, s in enumerate(starts)]
    day = rest_of_day(slots, "2026-07-01T19:10:00Z")  # 20:10 on the household clock
    assert day is not None
    assert day["nowLabel"] == "20:10" and day["endsAt"] is None
    assert words(day, "charge") == ["now to 21:00", "23:00 to midnight"]
    assert day["blocks"]["charge"][0]["from"] == day["from"]


def test_timeline_of_an_old_plan_says_where_it_ends() -> None:
    slots = [(s, ["hold"]) for s in half_hours("2026-01-15T22:00:00+00:00", 32)]
    day = rest_of_day(slots, "2026-01-16T09:00:00Z")
    assert day is not None
    assert day["endsAt"] == "14:00" and words(day, "hold") == ["now to 14:00"]
    assert rest_of_day(slots, "2026-01-16T14:00:00Z") is None
    assert rest_of_day([], "2026-01-16T14:00:00Z") is None


@pytest.mark.parametrize("start,hours", [
    ("2026-03-29T00:00:00+00:00", 23), ("2026-10-25T00:00:00+01:00", 25),
])
def test_timeline_reaches_midnight_when_the_clocks_change(start: str, hours: int) -> None:
    slots = [(s, ["hold"]) for s in half_hours(start, 60)]
    day = rest_of_day(slots, start)
    assert day is not None
    assert day["midnight"] - day["from"] == hours * 3600000
    assert words(day, "hold") == ["now to midnight"]
