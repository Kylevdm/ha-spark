"""Activity's wording and household-clock drawing under Node."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import get_args

import pytest

from ha_spark.ha.notices import NoticeKind
from tests.test_ui_preview import fixture_payload

NODE = shutil.which("node")
MODULE = Path(__file__).resolve().parents[1] / "ha_spark/api/static/activity.js"
pytestmark = pytest.mark.skipif(NODE is None, reason="Node is not installed")


def run_node(script):
    prelude = (
        "import assert from 'node:assert/strict';\n"
        f"const activity = await import({json.dumps(MODULE.as_uri())});\n"
        f"const soc = await import({json.dumps((MODULE.parent / 'plan/soc.js').as_uri())});\n"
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
assert.equal(T.nothingWritten, 'Nothing was written while in Observe');
""")


def test_mode_change_words_and_receipt_time():
    run_node("""
const {modeChangeParts, modeChangeTime} = activity;
const event = {kind: 'mode_change', from: 'optimise', to: 'observe',
               at: '2026-01-16T09:12:00+00:00', code: 'private_canary', seen: false};
for (const [requester, words] of [['cli', 'command line'], ['ingress', 'Home Assistant'],
                                   ['system', 'ha-spark'], ['unknown', 'unknown']]) {
    const change = {...event, requester};
    assert.deepEqual(modeChangeParts(change), ['Optimise → Observe', `Requester: ${words}`]);
    assert.equal(modeChangeTime(change), '09:12');
}
const seen = {...event, seen: true, requester: 'private_canary', to: 'private_canary'};
assert.deepEqual(modeChangeParts(seen), ['Optimise → Unknown', 'Requester: unknown']);
assert.equal(modeChangeTime(seen), 'Seen at 09:12');
""")


def test_mode_count_and_ribbon_ignore_other_kinds():
    payload = json.dumps(fixture_payload("activity-mode", "activity"))
    run_node(f"const payload = {payload};" + """
payload.events.push({kind: 'private_canary', at: '2026-01-16T12:12:00+00:00'});
assert.deepEqual(activity.countItems(payload).slice(-4), [
    ['Mode changes', 3], ['Export windows', 0], ['Command results', 0], ['Notifications', 0],
]);
const cells = activity.dayCells(payload);
assert.ok(cells[18].marker);  // 09:12 mode change
assert.ok(cells[17].marker);  // 08:30 Axle event
assert.ok(!cells[24].marker);  // unsupported event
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


def test_event_words_use_closed_tables_and_never_echo_codes():
    run_node(f"const kinds = {json.dumps(get_args(NoticeKind))};" + """
const {eventSummary, NOTIFICATIONS} = activity;
assert.deepEqual(Object.keys(NOTIFICATIONS).sort(), kinds.sort());
const noticeWords = ['Held control changed', 'Hold kept without fresh evidence',
    'Hold not released', 'Fallback charging started', 'Fallback charging ended', 'Hold dropped',
    'Authority fault', 'Hold kept on shutdown', 'Optimise readiness', 'Inverter clock synced',
    'Inverter clock sync failing', 'V2L needed', 'V2L request', 'Unplug V2L', 'Plug in the car',
    'Export accepted', 'Export started', 'Export cleanup verified', 'Export held for the clock',
    'Export aborted', 'Export not verified', 'Other notification'];
assert.deepEqual(Object.keys(NOTIFICATIONS).map(code => eventSummary({kind: 'notification', code})),
    noticeWords);
for (const [code, words] of Object.entries({accepted: 'Export accepted', armed: 'Export armed',
    started: 'Export started', cleanup_verified: 'Cleanup verified', aborted: 'Export aborted',
    clock_hold: 'Export held for the clock', tripped: 'Export stopped over the site limit',
    unverified: 'Export not verified', other: 'Other export event'})) {
    assert.equal(eventSummary({kind: 'export', code}), words);
}
for (const [command, name] of Object.entries({transition: 'Mode request', manual: 'Manual control',
    sync_clock: 'Clock sync', reprobe: 'Re-probe', apply: 'Plan',
    supervise_export: 'Supervise export', end_supervision: 'End supervision',
    other: 'Other command'})) {
    for (const [outcome, words] of Object.entries({applied: 'Done', unchanged: 'Done',
        deferred: 'Deferred', refused: 'Refused', unverified: 'Not verified', failed: 'Failed',
        other: 'Outcome not recorded'})) {
        const summary = eventSummary({kind: 'command', command, outcome, reason: 'private_canary'});
        assert.equal(summary, `${name} · ${words}`);
        assert.ok(!summary.toLowerCase().includes('applied'));
    }
}
for (const code of ['private_canary', 'constructor', '__proto__']) {
    assert.equal(eventSummary({kind: 'export', code}), 'Other export event');
    assert.equal(eventSummary({kind: 'notification', code}), 'Other notification');
    assert.equal(eventSummary({kind: 'command', command: code, outcome: code}),
        'Other command · Outcome not recorded');
    assert.equal(eventSummary({kind: code}), null);
}
""")


def test_event_grouping_counts_and_dots():
    payload = json.dumps(fixture_payload("activity-events", "activity"))
    run_node(f"const payload = {payload};" + """
const {countItems, dayCells, exportWindows} = activity;
assert.deepEqual(countItems(payload).slice(-4), [
    ['Mode changes', 3], ['Export windows', 1], ['Command results', 3], ['Notifications', 2],
]);
const markers = dayCells(payload);
for (const index of [18, 19, 20, 22, 39, 40]) assert.ok(markers[index].marker);
assert.ok(!markers[16].marker);  // ordinary command result, no card
const [first] = exportWindows(payload);
assert.deepEqual(first.map(e => e.code), ['armed', 'started', 'cleanup_verified']);
const second = {...first[0], code: 'accepted', window: {
    start: '2026-01-16T23:30:00+00:00', end: '2026-01-17T00:30:00+00:00',
}};
const groups = exportWindows({events: [first[2], second, first[0], {...first[0]}]});
assert.deepEqual(groups.map(group => group.map(e => e.code)),
    [['armed', 'armed', 'cleanup_verified'], ['accepted']]);
assert.deepEqual(exportWindows({events: [{...second, code: 'tripped',
    at: '2026-01-17T00:05:00+00:00'}]}).map(group => group.map(e => e.code)), [['tripped']]);
""")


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


def test_row_mode_is_recorded_only_and_fades_native_observe():
    payload = json.dumps(fixture_payload("native", "activity"))
    run_node(f"const payload = {payload};" + """
const {rowMode, dayCells, modeWords} = activity;
for (const mode of ['observe', 'protect', 'optimise']) {
    assert.equal(rowMode({operating_mode: 'authority_unknown', native_mode: mode}), mode);
    assert.equal(rowMode({operating_mode: 'protect', native_mode: mode}), 'protect');
}
for (const mode of ['unknown', null, 'other']) {
    assert.equal(modeWords(rowMode({operating_mode: 'authority_unknown', native_mode: mode})),
                 'mode not recorded');
}
assert.equal(dayCells(payload).filter(cell => cell.observe).length,
             payload.slots.filter(slot => slot.native_mode === 'observe').length);
""")


def test_soc_pairing_repeated_hour_and_lone_dot():
    payload = json.loads((Path(__file__).parent / "fixtures/soc-clocks/activity.json").read_text())
    run_node(f"const payload = {json.dumps(payload)};" + """
const {recordedSoc} = soc;
const start = Date.parse(payload.day.start);
const end = Date.parse(payload.day.end);
const fallback = recordedSoc(payload, start, end);
assert.equal(fallback.status, 'ok');
assert.equal(fallback.segments.length, 2);
assert.equal(fallback.segments[0][2].at, '2025-10-26T01:00:00+01:00');
assert.equal(fallback.segments[1][0].at, '2025-10-26T01:30:00+00:00');
assert.equal(activity.socStrip(payload).cells, 50);
assert.equal(activity.socStrip({...payload, day: {
    start: '2026-03-29T00:00:00+00:00', end: '2026-03-30T00:00:00+01:00',
}}).cells, 46);
const lone = {...payload, soc: [
    {...payload.soc[0], actual_pct: '30'}, {...payload.soc[1], planned_pct: Infinity},
    payload.soc[2], {...payload.soc[3], actual_pct: NaN}, payload.soc[4],
]};
const strip = activity.socStrip(lone);
assert.equal(strip.last.at, '2025-10-26T01:00:00+01:00');
assert.deepEqual(strip.traces.map(t => t.paths.map(p => p.lone)), [[true], [true]]);
assert.match(strip.traces[0].paths[0].d, /^M2.5 (.*) L2.5 \\1$/);
const complete = {...payload, soc: [...payload.soc].reverse().map(p => ({...p, actual_pct: 30}))};
const joined = recordedSoc(complete, start, end);
assert.equal(joined.segments.length, 1);
assert.equal(joined.segments[0][4].epoch - joined.segments[0][2].epoch, 3600000);
""")


def test_today_soc_day_sources_and_loading_are_independent():
    payload = json.dumps(fixture_payload("soc-full", "activity"))
    run_node(f"const payload = {payload};" + """
const {todaySoc} = soc;
const timeline = {today_start: '2026-01-16T01:00:00+01:00',
                  horizon_start: '2026-01-16T12:00:00+00:00', now: '2026-01-16T11:00:00+00:00'};
assert.equal(todaySoc(null, false, timeline), null);
assert.equal(todaySoc(null, true, timeline).status, 'unavailable');
assert.equal(todaySoc(payload, false, {...timeline, today_start: timeline.now}), null);
assert.equal(todaySoc({...payload, sources: {}}, false, timeline).status, 'unavailable');
assert.equal(todaySoc({...payload, soc: []}, false, timeline).status, 'not recorded');
const recorded = todaySoc(payload, false, timeline);
assert.equal(recorded.status, 'ok');
assert.equal(recorded.segments.length, 1);
assert.equal(recorded.segments[0].length, 23);
assert.equal(recorded.segments[0].at(-1).at, timeline.now);
assert.equal(activity.socStrip(payload).last.at, '2026-01-16T11:30:00+00:00');
assert.equal(activity.socStrip(payload).gap, 10);
""")
