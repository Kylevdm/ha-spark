"""Activity's wording and household-clock drawing under Node."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_ui_preview import fixture_payload

NODE = shutil.which("node")
MODULE = Path(__file__).resolve().parents[1] / "ha_spark/api/static/activity.js"
pytestmark = pytest.mark.skipif(NODE is None, reason="Node is not installed")


def run_node(script):
    prelude = (
        "import assert from 'node:assert/strict';\n"
        f"const activity = await import({json.dumps(MODULE.as_uri())});\n"
    )
    subprocess.run([NODE, "--input-type=module", "-e", prelude + script], check=True, timeout=30,
                   env={**os.environ, "TZ": "America/New_York"})


def test_fixed_words_and_ask_parts():
    run_node("""
const {askParts, axleParts, clock, modeWords, requesterWords, ACTIVITY_TEXT: T} = activity;
assert.equal(clock('2026-07-18T14:05:00+01:00'), '14:05');
assert.equal(modeWords('observe'), 'Observe');
assert.equal(modeWords('protect'), 'Protect');
assert.equal(modeWords('optimise'), 'Optimise');
assert.equal(modeWords('authority_unknown'), 'mode not recorded');
assert.equal(requesterWords('cli'), 'command line');
assert.equal(requesterWords('ingress'), 'Home Assistant');
assert.equal(requesterWords('system'), 'ha-spark');
assert.equal(requesterWords('unknown'), 'unknown');
const slot = {charge_current_a: 24.5, charge_window_fraction: 0.5, export_kw: 2.5,
              hold_state: 'held', ask: 'export'};
assert.deepEqual(askParts(slot), ['Charge 24.5 A', 'Export 2.5 kW', 'Hold']);
assert.deepEqual(askParts({...slot, charge_window_fraction: 0, export_kw: 0}), ['Hold']);
assert.deepEqual(askParts({...slot, charge_current_a: null, export_kw: 0,
                          hold_state: 'unknown', ask: 'none'}), ['No change', 'Hold not recorded']);
const unrecorded = {...slot, charge_current_a: null, export_kw: 0, ask: 'charge_unrecorded'};
assert.deepEqual(askParts(unrecorded), ['Charge rate not recorded', 'Hold']);
assert.deepEqual(askParts({...unrecorded, hold_state: 'not_held'}), ['Charge rate not recorded']);
const noAsk = {...slot, export_kw: 0, charge_window_fraction: 0,
               hold_state: 'not_held', ask: 'none'};
assert.deepEqual(askParts(noAsk), ['No change']);
const axle = {direction: 'export', start: '2026-07-18T23:45:00+01:00',
              end: '2026-07-19T00:15:00+01:00', accepted_at: '2026-07-18T22:00:00+01:00',
              stop_reason: null, committed_kwh: null, rate_gbp_kwh: 0.4, cancelled_at: null};
assert.deepEqual(axleParts(axle, '2026-07-18'),
                 ['Export window 23:45–19-07-2026 00:15', 'Accepted 22:00', '£0.40/kWh']);
for (const [stop_reason, text] of [['aborted', 'Stopped early'],
    ['tripped', 'Stopped over the site limit'], ['unverified', 'Stop not verified']]) {
    assert.equal(axleParts({...axle, stop_reason}, '2026-07-18').at(-1), text);
}
for (const canary of ['private_canary', 'constructor', '__proto__']) {
    assert.equal(modeWords(canary), 'Unknown');
    assert.equal(requesterWords(canary), 'other');
    assert.deepEqual(askParts({...noAsk, ask: canary}), ['Ask not recorded']);
    assert.deepEqual(askParts({...noAsk, hold_state: canary}), ['No change', 'Hold not recorded']);
    assert.deepEqual(axleParts({...axle, direction: canary, stop_reason: canary}, '2026-07-18'),
        ['Other window 23:45–19-07-2026 00:15', 'Accepted 22:00', '£0.40/kWh',
         'Other stop reason']);
}
assert.equal(T.nothingWritten, 'Nothing was written');
""")


@pytest.mark.parametrize(("scenario", "values"), [
    ("base", [5, 2, 1, 2, 1, "unavailable"]),
    ("activity-noaxle", [5, 2, 1, 2, "unavailable", "unavailable"]),
    ("activity-empty", [0, 0, 0, 0, 0, "unavailable"]),
    ("activity-fresh", ["unavailable", "unavailable", "unavailable"]),
])
def test_glance_counts(scenario, values):
    payload = json.dumps(fixture_payload(scenario, "activity"))
    run_node(f"assert.deepEqual(activity.countItems({payload}).map(([, value]) => value), "
             f"{json.dumps(values)});")


def test_ribbon_uses_instant_arithmetic_at_clock_changes():
    run_node("""
const {dayCells} = activity;
const empty = {slots: [], axle_events: []};
const cells = (start, end, data = empty) => dayCells({day: {start, end}, ...data});
assert.equal(cells('2026-01-16T00:00:00+00:00', '2026-01-17T00:00:00+00:00').length, 48);
assert.equal(cells('2026-03-29T00:00:00+00:00', '2026-03-30T00:00:00+01:00').length, 46);
const autumn = cells('2026-10-25T00:00:00+01:00', '2026-10-26T00:00:00+00:00', {
    slots: [{slot_start: '2026-10-25T01:00:00+01:00', ask: 'charge', operating_mode: 'observe'},
            {slot_start: '2026-10-25T01:00:00+00:00', ask: 'hold'},
            {slot_start: '2026-10-25T01:30:00+00:00', ask: 'canary'}],
    axle_events: [{start: '2026-10-25T01:05:00+00:00'}],
});
assert.equal(autumn.length, 50);
assert.deepEqual(autumn[2], {tone: 'is-charge', observe: true, marker: false});
assert.deepEqual(autumn[4], {tone: 'is-hold', observe: false, marker: true});
assert.deepEqual(autumn[5], {tone: 'is-empty', observe: false, marker: false});
""")
