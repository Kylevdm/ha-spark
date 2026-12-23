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
assert.equal(T.nothingWritten, 'ha-spark wrote nothing by itself in Observe');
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


def test_counts_ignore_other_event_kinds():
    payload = json.dumps(fixture_payload("activity-mode", "activity"))
    run_node(f"const payload = {payload};" + """
payload.events.push({kind: 'private_canary', at: '2026-01-16T12:12:00+00:00'});
assert.deepEqual(activity.countItems(payload).slice(-4), [
    ['Mode changes', 3], ['Export windows', 0], ['Command results', 0], ['Notifications', 0],
]);
// An unknown kind makes no entry: the list holds the day's asks, Axle and mode changes.
const entries = activity.listEntries(payload, 'all');
assert.equal(entries.length, activity.planRuns(payload).length + 4);
assert.equal(entries.filter(entry => entry.kind === 'mode').length, 3);
assert.equal(entries.filter(entry => entry.kind === 'axle').length, 1);
assert.ok(entries.some(entry => entry.kind === 'mode' && entry.at === '2026-01-16T09:12:00+00:00'));
assert.ok(!entries.some(entry => entry.kind === 'private_canary'));
""")


@pytest.mark.parametrize(("scenario", "values"), [
    ("base", [5, 2, 1, 2, 1, "unavailable"]),
    ("activity-noaxle", [5, 2, 1, 2, "unavailable", "unavailable"]),
    ("activity-empty", [0, 0, 0, 0, 0, "unavailable"]),
    ("activity-fresh", ["unavailable", "unavailable", "unavailable"]),
])
def test_counts(scenario, values):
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


def test_event_grouping_counts_and_export_windows():
    payload = json.dumps(fixture_payload("activity-events", "activity"))
    run_node(f"const payload = {payload};" + """
const {countItems, exportWindows} = activity;
assert.deepEqual(countItems(payload).slice(-4), [
    ['Mode changes', 3], ['Export windows', 1], ['Command results', 3], ['Notifications', 2],
]);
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
// Each window is one entry, placed by its newest event.
const exports = activity.listEntries(payload, 'export');
assert.deepEqual(exports.map(entry => entry.at), ['2026-01-16T11:01:00+00:00']);
assert.deepEqual(exports[0].events.map(event => event.code),
    ['armed', 'started', 'cleanup_verified']);
""")


def test_six_equal_half_hours_make_one_entry_and_each_split_breaks_it():
    run_node("""
const {planRuns, countItems} = activity;
const start = Date.parse('2026-01-16T05:00:00+00:00');
const at = i => new Date(start + i * 1800000).toISOString().slice(0, 19) + '+00:00';
const base = {day: {start: '2026-01-16T00:00:00+00:00', end: '2026-01-17T00:00:00+00:00'},
              sources: {readiness_slots: 'ok', axle_events: 'ok', activity: 'ok'},
              axle_events: [], events: []};
const slot = (i, extra = {}) => ({slot_start: at(i), ask: 'charge',
    charge_window_fraction: 1, charge_current_a: 24, export_kw: 0, hold_state: 'not_held',
    operating_mode: 'optimise', native_mode: null, ...extra});
const payload = changes => ({...base,
    slots: [10, 11, 12, 13, 14, 15].map(i => slot(i, changes[i]))});
// Six equal half-hours are one entry that opens to six.
assert.deepEqual(planRuns(payload({})).map(run => run.slots.length), [6]);
const [run] = planRuns(payload({}));
assert.equal(run.at, '2026-01-16T10:00:00+00:00');
assert.equal(run.endAt, '2026-01-16T13:00:00+00:00');
assert.equal(run.endClock, '13:00');
// The counts stay in half-hours, whatever the grouping.
assert.equal(countItems(payload({})).find(([label]) => label === 'Asked to charge')[1], 6);
// A changed current, mode, hold or export splits it; so does a missing half-hour.
const splits = {
    current: {12: {charge_current_a: 12}},
    mode: {12: {operating_mode: 'observe'}},
    hold: {12: {hold_state: 'held'}},
    export: {12: {export_kw: 2.5}},
    missing: null,
};
for (const [name, change] of Object.entries(splits)) {
    const slots = payload(change ?? {}).slots;
    const day = {...base, slots: name === 'missing'
        ? slots.filter(slot => slot.slot_start !== at(12)) : slots};
    const runs = planRuns(day);
    assert.deepEqual(runs.map(entry => entry.slots.length),
        name === 'missing' ? [2, 3] : [2, 1, 3], name);
    for (const entry of runs) {
        assert.equal(new Set(entry.slots.map(slot => slot.slot_start)).size, entry.slots.length);
    }
}
// A recorded event between equal half-hours breaks nothing.
const withEvent = {...payload({}), events: [
    {kind: 'mode_change', at: at(13), from: 'optimise', to: 'optimise', seen: false,
     requester: 'cli'}]};
assert.deepEqual(planRuns(withEvent).map(run => run.slots.length), [6]);
""")


def test_grouping_uses_instant_arithmetic_at_clock_changes():
    run_node("""
const {planRuns, listEntries} = activity;
const empty = {sources: {}, axle_events: [], events: []};
const day = (start, end, data = empty) => ({day: {start, end}, ...data});
// A plain day, a short day and a long day all keep every half-hour.
const plain = day('2026-01-16T00:00:00+00:00', '2026-01-17T00:00:00+00:00', {
    slots: [{slot_start: '2026-01-16T01:00:00+00:00', ask: 'charge', operating_mode: 'observe',
             charge_window_fraction: 1, charge_current_a: 24, export_kw: 0,
             hold_state: 'not_held'}]});
assert.deepEqual(planRuns(plain).map(run => [run.at, run.endClock]),
    [['2026-01-16T01:00:00+00:00', '01:30']]);
const spring = day('2026-03-29T00:00:00+00:00', '2026-03-30T00:00:00+01:00', {
    slots: [{slot_start: '2026-03-29T00:30:00+00:00', ask: 'charge', operating_mode: 'optimise',
             charge_window_fraction: 1, charge_current_a: 24, export_kw: 0, hold_state: 'not_held'},
            {slot_start: '2026-03-29T02:00:00+01:00', ask: 'charge', operating_mode: 'optimise',
             charge_window_fraction: 1, charge_current_a: 24, export_kw: 0,
             hold_state: 'not_held'}]});
// 46 half-hours: the 00:30 and 02:00 cells are 30 minutes apart as instants, so they are
// one entry, never compared as wall-clock text. The end lands on the 02:30 household clock.
assert.deepEqual(planRuns(spring).map(run => [run.slots.length, run.endClock]), [[2, '02:30']]);
const autumn = day('2026-10-25T00:00:00+01:00', '2026-10-26T00:00:00+00:00', {
    slots: [{slot_start: '2026-10-25T01:00:00+01:00', ask: 'charge', operating_mode: 'observe',
             charge_window_fraction: 1, charge_current_a: 24, export_kw: 0, hold_state: 'not_held'},
            {slot_start: '2026-10-25T01:00:00+00:00', ask: 'hold', operating_mode: 'optimise',
             charge_window_fraction: 0, charge_current_a: null, export_kw: 0, hold_state: 'held'},
            {slot_start: '2026-10-25T01:30:00+00:00', ask: 'canary', operating_mode: 'optimise',
             charge_window_fraction: 0, charge_current_a: null, export_kw: 0,
             hold_state: 'not_held'}],
    axle_events: [{direction: 'export', start: '2026-10-25T01:05:00+00:00',
                   end: '2026-10-25T01:35:00+00:00', accepted_at: '2026-10-25T00:40:00+01:00',
                   committed_kwh: null, rate_gbp_kwh: null, cancelled_at: null,
                   stop_reason: null}],
});
// 50 half-hours: the repeated hour is two entries, sorted by instant.
const runs = planRuns(autumn);
assert.equal(runs.length, 3);
assert.deepEqual(runs.map(run => run.at),
    ['2026-10-25T01:00:00+01:00', '2026-10-25T01:00:00+00:00', '2026-10-25T01:30:00+00:00']);
assert.deepEqual(runs.map(run => run.words), ['Charge 24 A', 'Hold', 'Ask not recorded']);
const entries = listEntries({...autumn, slots: []}, 'all');
assert.deepEqual(entries.map(entry => [entry.kind, entry.at]),
    [['axle', '2026-10-25T01:05:00+00:00']]);
// A run that reaches the day end takes the day's own clock, not a computed one.
const fullDay = {...autumn, slots: [
    {...autumn.slots[0], slot_start: '2026-10-25T23:30:00+00:00'}], axle_events: []};
assert.deepEqual(planRuns(fullDay).map(run => [run.at, run.endAt, run.endClock]),
    [['2026-10-25T23:30:00+00:00', '2026-10-26T00:00:00+00:00', '24:00']]);
""")


def test_parts_run_newest_first_and_hold_every_entry():
    run_node("""
const {dayPartList} = activity;
const slot = at => ({slot_start: at, ask: 'none', operating_mode: 'optimise',
    charge_window_fraction: 0, charge_current_a: null, export_kw: 0, hold_state: 'not_held'});
const payload = {day: {start: '2026-01-16T00:00:00+00:00', end: '2026-01-17T00:00:00+00:00',
                      date: '2026-01-16'}, sources: {}, axle_events: [], events: [
    {kind: 'notification', at: '2026-01-16T21:00:00+00:00', code: 'v2l_request'},
    {kind: 'mode_change', at: '2026-01-16T13:10:00+00:00', from: 'observe', to: 'optimise',
     seen: false, requester: 'cli'},
    {kind: 'command', at: '2026-01-16T06:40:00+00:00', command: 'reprobe', outcome: 'applied'},
], slots: [slot('2026-01-16T23:00:00+00:00'), slot('2026-01-16T22:00:00+00:00'),
           slot('2026-01-16T09:30:00+00:00'), slot('2026-01-16T03:00:00+00:00')]};
const parts = activity.dayPartList(payload, 'all');
assert.deepEqual(parts.map(part => part.title), ['Evening', 'Afternoon', 'Morning', 'Night']);
// The newest entry leads the page, and each day part leads with its own newest.
const flat = parts.flatMap(part => part.entries);
assert.equal(flat[0].at, '2026-01-16T23:00:00+00:00');
assert.equal(Math.max(...flat.map(entry => Date.parse(entry.at))), Date.parse(flat[0].at));
for (const part of parts) {
    const times = part.entries.map(entry => Date.parse(entry.at));
    assert.deepEqual([...times].sort((a, b) => b - a), times, part.title);
}
// Empty parts are left out, and an entry sits where it starts.
const evening = parts[0].entries.map(entry => entry.at);
assert.deepEqual(evening, ['2026-01-16T23:00:00+00:00', '2026-01-16T22:00:00+00:00',
                          '2026-01-16T21:00:00+00:00']);
const afternoon = parts.find(part => part.title === 'Afternoon');
assert.deepEqual(afternoon.entries.map(entry => entry.at), ['2026-01-16T13:10:00+00:00']);
const filtered = activity.dayPartList(payload, 'notification');
assert.deepEqual(filtered.map(part => [part.title, part.entries.map(entry => entry.at)]),
    [['Evening', ['2026-01-16T21:00:00+00:00']]]);
assert.deepEqual(activity.dayPartList({...payload, slots: [], events: []}, 'all'), []);
// Each part starts exactly on its hour.
const edges = ['05:59', '06:00', '11:59', '12:00', '16:59', '17:00'].map(time =>
    ({kind: 'notification', at: `2026-01-16T${time}:00+00:00`, code: 'v2l_request'}));
assert.deepEqual(activity.dayPartList({...payload, slots: [], events: edges}, 'all')
    .map(part => [part.title, part.entries.map(entry => entry.at.slice(11, 16))]),
    [['Evening', ['17:00']], ['Afternoon', ['16:59', '12:00']], ['Morning', ['11:59', '06:00']],
     ['Night', ['05:59']]]);
""")


def test_row_mode_is_recorded_only_and_fades_native_observe():
    payload = json.dumps(fixture_payload("native", "activity"))
    run_node(f"const payload = {payload};" + """
const {rowMode, planRuns, modeWords} = activity;
for (const mode of ['observe', 'protect', 'optimise']) {
    assert.equal(rowMode({operating_mode: 'authority_unknown', native_mode: mode}), mode);
    assert.equal(rowMode({operating_mode: 'protect', native_mode: mode}), 'protect');
}
for (const mode of ['unknown', null, 'other']) {
    assert.equal(modeWords(rowMode({operating_mode: 'authority_unknown', native_mode: mode})),
                 'mode not recorded');
}
// Every native Observe half-hour carries the Observe note, grouped or not: a run only
// joins slots with the same recorded mode, so counting the runs' slots counts the slots.
assert.equal(planRuns(payload).flatMap(run => run.mode === 'observe' ? run.slots : []).length,
             payload.slots.filter(slot => slot.native_mode === 'observe').length);
// Equal asks with different recorded modes never join.
for (const run of planRuns(payload)) {
    assert.ok(run.slots.every(slot => activity.rowMode(slot) === run.mode));
}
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
// The 50 cells of the repeated-hour day are one entry that loses nothing.
const runs = activity.planRuns(payload);
assert.deepEqual(runs.flatMap(run => run.slots).length, payload.slots.length);
assert.deepEqual(runs.map(run => run.slots.length), [payload.slots.length]);
assert.equal(runs[0].endClock, '12:00');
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
