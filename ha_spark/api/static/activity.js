import {html, useEffect, useState}
    from "./vendor/htm-3.1.1-preact-standalone.module.js";
import {formatDate} from "./dates.js";
import {modeWord} from "./header.js";
import {REQUESTERS} from "./mode.js";
import {recordedSoc} from "./plan/soc.js";

const ASKS = {charge: "Charge", charge_unrecorded: "Charge rate not recorded",
    export: "Export", hold: "Hold", none: "No change", other: "Ask not recorded"};
const HOLDS = {held: ASKS.hold, not_held: null, unknown: "Hold not recorded",
    other: "Hold not recorded"};
const STOPS = {aborted: "Stopped early", tripped: "Stopped over the site limit",
    unverified: "Stop not verified", other: "Other stop reason"};
const EXPORTS = {accepted: "Export accepted", armed: "Export armed", started: "Export started",
    cleanup_verified: "Cleanup verified", aborted: "Export aborted", clock_hold: "Export held for the clock",
    tripped: "Export stopped over the site limit", unverified: "Export not verified", other: "Other export event"};
const COMMANDS = {transition: "Mode request", manual: "Manual control", sync_clock: "Clock sync",
    reprobe: "Re-probe", apply: "Plan", supervise_export: "Supervise export",
    end_supervision: "End supervision", other: "Other command"};
const OUTCOMES = {applied: "Done", unchanged: "Done", deferred: "Deferred", refused: "Refused",
    unverified: "Not verified", failed: "Failed", other: "Outcome not recorded"};
export const NOTIFICATIONS = {
    hold_remapped: "Held control changed", hold_degraded: "Hold kept without fresh evidence",
    hold_not_released: "Hold not released", fallback_entered: "Fallback charging started",
    fallback_left: "Fallback charging ended", hold_dropped: "Hold dropped", authority_fault: "Authority fault",
    hold_kept_on_shutdown: "Hold kept on shutdown", optimise_readiness: "Optimise readiness",
    clock_synced: "Inverter clock synced", clock_sync_failing: "Inverter clock sync failing",
    v2l_needed: "V2L needed", v2l_request: "V2L request", v2l_unplug: "Unplug V2L", v2l_plug_in: "Plug in the car",
    export_accepted: "Export accepted", export_started: "Export started", export_cleanup: "Export cleanup verified",
    export_clock: "Export held for the clock", export_aborted: "Export aborted", export_unverified: "Export not verified",
    other: "Other notification",
};
const EVENT_TITLES = {export: "Export", command: "Command result", notification: "Notification"};
const DIRECTIONS = {export: ASKS.export, other: "Other"};
const ASK_TONES = {charge: "is-charge", charge_unrecorded: "is-charge-unrecorded",
    export: "is-export", hold: "is-hold", none: "is-none", other: "is-empty"};
const HALF_HOUR_MS = 30 * 60 * 1000;
// One list, newest first (#1083): the day parts run Evening, Afternoon, Morning, Night (D9),
// and each entry sits in the part where it starts, on the household clock.
const DAY_PARTS = [
    {key: "evening", title: "Evening", range: "17:00–23:59"},
    {key: "afternoon", title: "Afternoon", range: "12:00–16:59"},
    {key: "morning", title: "Morning", range: "06:00–11:59"},
    {key: "night", title: "Night", range: "00:00–05:59"},
];
const tableWords = (table, code) => Object.hasOwn(table, code) ? table[code] : table.other;

export const ACTIVITY_TEXT = {
    title: "Activity",
    lede: "What the plan asked for, and what happened.",
    askNote: "Planned is what the plan asked for at the start of each half-hour, not a record of "
        + "what was written.",
    modeNotRecorded: "mode not recorded",
    nothingWritten: "ha-spark wrote nothing by itself in Observe",
    planned: "Planned",
    recorded: "Recorded",
    nothingRecorded: "Nothing recorded this day.",
    slots: "Half-hour asks",
    axle: "Axle events",
    axleEvent: "Axle event",
    whatHappened: "What happened",
    modeChange: "Mode change",
    modeChanges: "Mode changes",
    exportWindow: "Export window",
    seenAt: "Seen at",
    requester: "Requester",
    unavailable: "unavailable",
    readFailed: "Activity unavailable.",
    loading: "Loading activity…",
    refresh: "Refresh",
    dayNav: "Activity days",
    older: "Older",
    newer: "Newer",
    side: "Counts and SoC",
    filters: "Filter activity",
    halves: "half-hours",
    midnight: "00:00",
    dayEnd: "24:00",
    overnightPlan: "Overnight plan",
    actual: "Actual",
    socLabel: "Overnight plan and actual SoC",
    socKey: "Overnight plan is dashed; Actual is solid. Gaps have no complete pair. Scale 0–100%.",
    largestGap: "Largest gap",
    window: "window",
    accepted: "Accepted",
    cancelled: "Cancelled",
    committed: "committed",
    countLabels: {
        charge: "Asked to charge", export: "Asked to export", hold: "Asked to hold",
        none: "Asked for no change",
    },
    chips: {all: "All", plan: "Plan asks", mode: "Mode", export: "Export",
        command: "Commands", notification: "Notifications", axle: "Axle"},
};
const T = ACTIVITY_TEXT;

export function modeWords(code) {
    return code === "authority_unknown" || code == null ? T.modeNotRecorded : modeWord(code);
}

export function rowMode(slot) {
    return slot?.operating_mode === "authority_unknown"
        && ["observe", "protect", "optimise"].includes(slot.native_mode)
        ? slot.native_mode : slot?.operating_mode;
}

export function requesterWords(code) {
    return REQUESTERS.get(code) ?? REQUESTERS.get("other");
}

export function clock(instant) {
    // The server has already resolved the household clock. Parse instants only for arithmetic.
    return instant.slice(11, 16);
}

export function askParts(slot) {
    const parts = [];
    if (slot.ask === "charge_unrecorded") {
        parts.push(ASKS.charge_unrecorded);
    } else if (slot.charge_window_fraction > 0 && slot.charge_current_a > 0) {
        parts.push(`${ASKS.charge} ${+slot.charge_current_a.toFixed(1)} A`);
    }
    if (slot.export_kw > 0) parts.push(`${ASKS.export} ${slot.export_kw.toFixed(1)} kW`);
    const hold = tableWords(HOLDS, slot.hold_state);
    if (slot.hold_state === "held") parts.push(hold);
    if (parts.length === 0) parts.push(tableWords(ASKS, slot.ask));
    if (hold && slot.hold_state !== "held") parts.push(hold);
    return parts;
}

function dateAndClock(instant, day, {format, now} = {}) {
    return instant.slice(0, 10) === day ? clock(instant)
        : `${formatDate(instant, format, now)} ${clock(instant)}`;
}

export function axleParts(axle, day, dates) {
    return [
        `${tableWords(DIRECTIONS, axle.direction)} ${T.window} `
            + `${dateAndClock(axle.start, day, dates)}–${dateAndClock(axle.end, day, dates)}`,
        `${T.accepted} ${dateAndClock(axle.accepted_at, day, dates)}`,
        axle.committed_kwh == null ? null : `${axle.committed_kwh.toFixed(1)} kWh ${T.committed}`,
        axle.rate_gbp_kwh == null ? null : `£${axle.rate_gbp_kwh.toFixed(2)}/kWh`,
        axle.cancelled_at == null ? null : `${T.cancelled} ${dateAndClock(axle.cancelled_at, day, dates)}`,
        axle.stop_reason == null ? null : tableWords(STOPS, axle.stop_reason),
    ].filter(part => part != null);
}

const eventsOf = ({events = []}, kind) => events.filter(event => event.kind === kind);
const modeEvents = payload => eventsOf(payload, "mode_change");
const newestFirst = (a, b) => Date.parse(b.at) - Date.parse(a.at);

export function exportWindows(payload) {
    const groups = new Map();
    for (const event of eventsOf(payload, "export")) {
        const key = `${event.window.start}/${event.window.end}`;
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(event);
    }
    return [...groups.values()].map(events => events.sort((a, b) => newestFirst(b, a)));
}

export function eventSummary(event) {
    if (event.kind === "export") return tableWords(EXPORTS, event.code);
    if (event.kind === "command") return `${tableWords(COMMANDS, event.command)} · ${tableWords(OUTCOMES, event.outcome)}`;
    if (event.kind === "notification") return tableWords(NOTIFICATIONS, event.code);
    return null;
}

export function modeChangeParts(event) {
    return [
        `${modeWord(event.from)} → ${modeWord(event.to)}`,
        `${T.requester}: ${requesterWords(event.seen ? "unknown" : event.requester)}`,
    ];
}

export function modeChangeTime(event) {
    return event.seen ? `${T.seenAt} ${clock(event.at)}` : clock(event.at);
}

export function countItems(payload) {
    const {sources, slots, axle_events} = payload;
    const asks = sources.readiness_slots === "ok"
        ? Object.entries(T.countLabels).map(([ask, label]) =>
            [label, slots.filter(slot => slot.ask === ask).length, tableWords(ASK_TONES, ask)])
        : [[T.slots, T.unavailable]];
    return [...asks, [T.axle, sources.axle_events === "ok" ? axle_events.length : T.unavailable],
        ...(sources.activity === "ok" ? [[T.modeChanges, modeEvents(payload).length],
            ["Export windows", exportWindows(payload).length],
            ["Command results", eventsOf(payload, "command").length],
            ["Notifications", eventsOf(payload, "notification").length]]
            : [[T.whatHappened, T.unavailable]])];
}

// The end of an entry is the last half-hour's end. Where the payload has that instant
// already written (the next slot, or the day end) its own household clock is used; the
// last slot's offset covers a run that ends at a gap.
function runEnd(run, byIndex, day) {
    const endEpoch = Date.parse(run.slots.at(-1).slot_start) + HALF_HOUR_MS;
    const next = byIndex.get(run.lastIndex + 1);
    if (next) return {endAt: next.slot_start, endClock: clock(next.slot_start)};
    if (endEpoch === Date.parse(day.end)) return {endAt: day.end, endClock: T.dayEnd};
    const offset = run.slots.at(-1).slot_start.match(/[+-]\d\d:\d\d$/)?.[0] ?? "+00:00";
    const [sign, hours, minutes] = offset.match(/([+-])(\d\d):(\d\d)$/).slice(1);
    const shifted = new Date(endEpoch + (Number(hours) * 60 + Number(minutes)) * 60000 * (sign === "-" ? -1 : 1))
        .toISOString();
    return {endAt: shifted.slice(0, 19) + offset, endClock: shifted.slice(11, 16)};
}

// Neighbouring half-hours with the same displayed words and the same recorded mode are
// one entry. A missing half-hour always breaks one; a recorded event never does.
export function planRuns(payload) {
    const {day, slots} = payload;
    const start = Date.parse(day.start);
    const total = Math.floor((Date.parse(day.end) - start) / HALF_HOUR_MS);
    const byIndex = new Map();
    for (const slot of slots) {
        const index = Math.floor((Date.parse(slot.slot_start) - start) / HALF_HOUR_MS);
        if (index >= 0 && index < total) byIndex.set(index, slot);
    }
    const runs = [];
    let run = null;
    for (let i = 0; i < total; i++) {
        const slot = byIndex.get(i);
        if (slot == null) {
            run = null;
            continue;
        }
        const words = askParts(slot).join(" · ");
        const mode = rowMode(slot);
        if (run && run.lastIndex === i - 1 && run.words === words && run.mode === mode) {
            run.slots.push(slot);
            run.lastIndex = i;
        } else {
            run = {kind: "plan", at: slot.slot_start, slots: [slot], words, mode, lastIndex: i};
            runs.push(run);
        }
    }
    for (const entry of runs) Object.assign(entry, runEnd(entry, byIndex, day));
    return runs;
}

export function listEntries(payload, filter) {
    const entries = [];
    if (filter === "all" || filter === "plan") entries.push(...planRuns(payload));
    if (filter === "all" || filter === "axle") {
        entries.push(...payload.axle_events.map(axle => ({kind: "axle", at: axle.start, axle})));
    }
    if (filter === "all" || filter === "mode") {
        entries.push(...modeEvents(payload).map(mode => ({kind: "mode", at: mode.at, mode})));
    }
    if (filter === "all" || filter === "export") {
        entries.push(...exportWindows(payload).map(events =>
            ({kind: "export", at: events.at(-1).at, events})));
    }
    for (const event of payload.events ?? []) {
        // Export events are already grouped into window entries; mode changes come from
        // modeEvents, and every other kind makes no entry.
        if ((event.kind === "command" || event.kind === "notification")
                && (filter === "all" || filter === event.kind)) {
            entries.push({kind: event.kind, at: event.at, event});
        }
    }
    return entries.sort(newestFirst);
}

// Evening first, then Afternoon, Morning and Night; empty parts are left out.
export function dayPartList(payload, filter) {
    const parts = DAY_PARTS.map(({key, title, range}) => ({key, title, range, entries: []}));
    for (const entry of listEntries(payload, filter)) {
        // An Axle event that began the day before opens this day.
        const hour = Date.parse(entry.at) < Date.parse(payload.day.start) ? 0
            : Number(entry.at.slice(11, 13));
        parts[hour >= 17 ? 0 : hour >= 12 ? 1 : hour >= 6 ? 2 : 3].entries.push(entry);
    }
    return parts.filter(part => part.entries.length > 0);
}

// When the clocks go back the same wall-clock hour happens twice: show the offset on
// the times in that hour, and only on those.
function repeatedHourMarks(instants) {
    const offsets = new Map();
    for (const instant of instants) {
        const label = clock(instant).slice(0, 2);
        if (!offsets.has(label)) offsets.set(label, new Set());
        offsets.get(label).add(instant.match(/[+-]\d\d:\d\d$/)?.[0] ?? "");
    }
    return instant => {
        const seen = offsets.get(clock(instant).slice(0, 2));
        return seen != null && seen.size > 1 ? ` (${instant.match(/[+-]\d\d:\d\d$/)?.[0] ?? ""})` : "";
    };
}

function listInstants(payload) {
    return [...payload.slots.map(slot => slot.slot_start),
        ...planRuns(payload).filter(run => run.endClock !== T.dayEnd).map(run => run.endAt),
        ...(payload.events ?? []).filter(event =>
            event.kind === "mode_change" || Object.hasOwn(EVENT_TITLES, event.kind)).map(event => event.at),
        ...payload.axle_events.map(axle => axle.start)];
}

export function socStrip(payload) {
    const start = Date.parse(payload.day.start);
    const end = Date.parse(payload.day.end);
    const {status, segments} = recordedSoc(payload, start, end - 1);
    const gap = p => Math.abs(p.planned_pct - p.actual_pct);
    const largest = segments.flat().reduce((max, p) => !max || gap(p) > gap(max) ? p : max, null);
    return {
        status, last: segments.at(-1)?.at(-1), largest,
        gap: largest ? gap(largest) : null,
        cells: (end - start) / HALF_HOUR_MS,
        traces: ["planned", "actual"].map(kind => ({kind, paths: segments.map(segment => {
            const points = segment.map(p => `${Math.floor((p.epoch - start) / HALF_HOUR_MS) + 0.5} `
                + `${100 - p[`${kind}_pct`]}`);
            return {epoch: segment[0].epoch, lone: points.length === 1,
                d: `M${points[0]} L${(points.length === 1 ? points : points.slice(1)).join(" L")}`};
        })})),
    };
}

function SocStrip({payload}) {
    const {status, cells, traces, last, largest, gap} = socStrip(payload);
    if (status !== "ok") return html`<p class="activity-note">${T.socLabel} ${status}.</p>`;
    const summary = `${T.overnightPlan} ${Math.round(last.planned_pct)}% · `
        + `${T.actual} ${Math.round(last.actual_pct)}% at ${clock(last.at)}`;
    return html`<figure class="activity-soc">
        <svg viewBox=${`0 0 ${cells} 100`} preserveAspectRatio="none" role="img" aria-label=${T.socLabel}>
            ${traces.map(({kind, paths}) => html`<g key=${kind} class=${`soc-${kind}`}>
                ${paths.map(({epoch, lone, d}) => html`<path key=${epoch} d=${d}
                    class=${lone ? "soc-trace is-lone" : "soc-trace"} vector-effect="non-scaling-stroke"/>`)}
            </g>`)}
        </svg>
        <div class="activity-axis" aria-hidden="true"><span>${T.midnight}</span><span>${T.dayEnd}</span></div>
        <figcaption>${summary}<br/>
            ${T.largestGap}: ${+gap.toFixed(1)} percentage points at ${clock(largest.at)}<br/>
            <span class="activity-note">${T.socKey}</span>
        </figcaption>
    </figure>`;
}

function Side({payload}) {
    const unrecorded = payload.sources.readiness_slots === "ok"
        ? payload.slots.filter(slot => slot.ask === "charge_unrecorded").length : 0;
    return html`<section class="activity-side" aria-label=${T.side}>
        <ul class="activity-counts">${countItems(payload).map(([label, value, tone]) => html`
            <li key=${label}>${tone && html`<span class=${`activity-swatch ${tone}`}
                aria-hidden="true"></span>`}${label}: <strong>${value}</strong></li>`)}
        </ul>
        ${unrecorded > 0 && html`<p>
            <span class="activity-swatch is-charge-unrecorded" aria-hidden="true"></span>
            <strong>${unrecorded}</strong> ${unrecorded === 1 ? "half-hour" : "half-hours"} with
            charge rate not recorded</p>`}
        <${SocStrip} payload=${payload}/>
    </section>`;
}

function PlanWords({slot, mode}) {
    return html`<p class="activity-words"><span class=${`activity-swatch ${
        tableWords(ASK_TONES, slot.ask)}`} aria-hidden="true"></span>${askParts(slot).join(" · ")} · ${
        modeWords(mode)}${mode === "observe" ? ` · ${T.nothingWritten}` : null}</p>`;
}

function PlanEntry({run, open, onToggle, mark}) {
    return html`<li class="activity-row activity-plan" data-kind="plan">
        <p class="activity-entry-head">
            <span><time datetime=${run.at}>${clock(run.at)}${mark(run.at)}</time>–<time
                datetime=${run.endAt}>${run.endClock}${
                    run.endClock === T.dayEnd ? "" : mark(run.endAt)}</time></span>
            <strong class="activity-tag">${T.planned}</strong>
            ${run.slots.length > 1 && html`<button class="activity-toggle" type="button"
                aria-expanded=${open ? "true" : "false"} onClick=${onToggle}>
                ${run.slots.length} ${T.halves}</button>`}
        </p>
        <${PlanWords} slot=${run.slots[0]} mode=${run.mode}/>
        ${open && run.slots.length > 1 && html`<ul class="activity-halves">
            ${run.slots.slice().reverse().map(slot => html`<li key=${slot.slot_start}>
                <time datetime=${slot.slot_start}>${clock(slot.slot_start)}${mark(slot.slot_start)}</time>
                <${PlanWords} slot=${slot} mode=${rowMode(slot)}/>
            </li>`)}
        </ul>`}
    </li>`;
}

function Entry({entry, open, onToggle, dates, day, mark}) {
    if (entry.kind === "plan") {
        return html`<${PlanEntry} run=${entry} open=${open} onToggle=${onToggle} mark=${mark}/>`;
    }
    const head = html`<p class="activity-entry-head">
        <time datetime=${entry.at}>${dateAndClock(entry.at, day, dates)}${mark(entry.at)}</time>
        <strong class="activity-tag is-recorded">${T.recorded}</strong>
    </p>`;
    if (entry.kind === "mode") {
        return html`<li class="activity-row" data-kind="mode">${head}
            <p class="activity-words">${[T.modeChange, ...modeChangeParts(entry.mode)]
                .join(" · ")}${entry.mode.seen ? ` · ${modeChangeTime(entry.mode)}` : ""}</p>
        </li>`;
    }
    if (entry.kind === "export") {
        const {start, end} = entry.events[0].window;
        return html`<li class="activity-row" data-kind="export">${head}
            <p class="activity-words">${T.exportWindow} ${dateAndClock(start, day, dates)}–${dateAndClock(end, day, dates)}</p>
            <ul class="activity-steps">${entry.events.map(event => html`<li key=${event.at}>
                <time datetime=${event.at}>${clock(event.at)}${mark(event.at)}</time> ${eventSummary(event)}</li>`)}</ul>
        </li>`;
    }
    if (entry.kind === "axle") {
        return html`<li class="activity-row" data-kind="axle">${head}
            <p class="activity-words">${[T.axleEvent, ...axleParts(entry.axle, day, dates)].join(" · ")}</p>
        </li>`;
    }
    return html`<li class="activity-row" data-kind=${entry.kind}>${head}
        <p class="activity-words">${[EVENT_TITLES[entry.kind], eventSummary(entry.event)]
            .join(" · ")}</p>
    </li>`;
}

function DayList({payload, filter, setFilter, dates, open, setOpen}) {
    const {sources, day} = payload;
    const notices = [];
    if ((filter === "all" || filter === "plan") && sources.readiness_slots !== "ok") {
        notices.push(T.slots);
    }
    if ((filter === "all" || filter === "axle") && sources.axle_events !== "ok") {
        notices.push(T.axle);
    }
    const activityFilter = !["plan", "axle"].includes(filter);
    if (activityFilter && sources.activity !== "ok") notices.push(T.whatHappened);
    const available = (filter === "all" || filter === "plan") && sources.readiness_slots === "ok"
        || (filter === "all" || filter === "axle") && sources.axle_events === "ok"
        || activityFilter && sources.activity === "ok";
    const parts = dayPartList(payload, filter);
    const mark = repeatedHourMarks(listInstants(payload));
    const toggle = id => setOpen(previous => {
        const next = new Set(previous);
        next.has(id) ? next.delete(id) : next.add(id);
        return next;
    });
    return html`<div class="activity-list">
        <p class="activity-note">${T.askNote}</p>
        <div class="activity-chips" role="group" aria-label=${T.filters}>
            ${Object.entries(T.chips).map(([key, label]) => html`<button key=${key} type="button"
                aria-pressed=${filter === key ? "true" : "false"}
                onClick=${() => setFilter(key)}>${label}</button>`)}
        </div>
        ${notices.map(label => html`<p key=${label}>${label}: ${T.unavailable}</p>`)}
        ${available && parts.length === 0 && html`<p>${T.nothingRecorded}</p>`}
        ${parts.map(({key, title, range, entries}) => html`<section key=${key} class="activity-part"
            aria-labelledby=${`activity-part-${key}`}>
            <h2 id=${`activity-part-${key}`}>${title} <span>${range}</span></h2>
            <ul class="activity-entries">${entries.map((entry, i) => html`<${Entry} key=${i}
                entry=${entry} open=${open.has(`plan/${entry.at}`)}
                onToggle=${() => toggle(`plan/${entry.at}`)}
                dates=${dates} day=${day.date} mark=${mark}/>`)}
            </ul>
        </section>`)}
    </div>`;
}

export function Activity({dates}) {
    const [requested, setRequested] = useState({day: null});
    const [payload, setPayload] = useState(null);
    const [failed, setFailed] = useState(false);
    const [filter, setFilter] = useState("all");
    const [open, setOpen] = useState(() => new Set());
    function requestDay(day) {
        setPayload(null);
        setFailed(false);
        setOpen(new Set());
        setRequested({day});
    }
    useEffect(() => {
        const controller = new AbortController();
        async function load() {
            try {
                const query = requested.day == null ? "" : `?day=${encodeURIComponent(requested.day)}`;
                const response = await fetch(`api/activity${query}`, {
                    cache: "no-store", signal: controller.signal,
                });
                if (!response.ok) throw new Error(T.readFailed);
                const result = await response.json();
                if (!controller.signal.aborted) setPayload(result);
            } catch {
                if (!controller.signal.aborted) setFailed(true);
            }
        }
        void load();
        return () => controller.abort();
    }, [requested]);

    return html`<section class="activity">
        <h1>${T.title}</h1>
        <p class="activity-note">${T.lede}</p>
        ${failed ? html`<p role="status">${T.readFailed}
            <button type="button" onClick=${() => requestDay(requested.day)}>${T.refresh}</button></p>
            <p class="activity-note">${T.socLabel} ${T.unavailable}.</p>`
        : payload == null ? html`<p role="status">${T.loading}</p>` : html`
            <div class="activity-day" role="group" aria-label=${T.dayNav}>
                <button type="button" disabled=${payload.day.older == null}
                    onClick=${() => requestDay(payload.day.older)}>${T.older}</button>
                <time datetime=${payload.day.date}>${formatDate(
                    payload.day.date, dates.format, dates.now)}</time>
                <button type="button" disabled=${payload.day.newer == null}
                    onClick=${() => requestDay(payload.day.newer)}>${T.newer}</button>
            </div>
            <div class="activity-layout">
                <${Side} payload=${payload}/>
                <${DayList} payload=${payload} filter=${filter} setFilter=${setFilter}
                    dates=${dates} open=${open} setOpen=${setOpen}/>
            </div>`}
    </section>`;
}
