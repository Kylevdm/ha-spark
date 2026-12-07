"""Home screen logic, run under Node: wording tables and the visible-refresh loop."""

import json
import shutil
import subprocess
from pathlib import Path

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
