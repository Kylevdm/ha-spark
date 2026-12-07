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
const tableWords = (table, code) => Object.hasOwn(table, code) ? table[code] : table.other;

export const ACTIVITY_TEXT = {
    title: "Activity",
    lede: "What the plan asked for, and what happened.",
    askLabel: "Asked for at the start of the half-hour",
    askNote: "These are the plan’s asks, not a record of what was written.",
    modeNotRecorded: "mode not recorded",
    nothingWritten: "Nothing was written while in Observe",
    nothingRecorded: "Nothing recorded this day.",
    slots: "Half-hour asks",
    axle: "Axle events",
    whatHappened: "What happened",
    modeChange: "Mode change",
    modeChanges: "Mode changes",
    seenAt: "Seen at",
    requester: "Requester",
    unavailable: "unavailable",
    readFailed: "Activity unavailable.",
    loading: "Loading activity…",
    refresh: "Refresh",
    dayNav: "Activity days",
    older: "Older",
    newer: "Newer",
    glance: "Day at a glance",
    spine: "Hour by hour",
    filters: "Filter activity",
    seeMore: "See more",
    seeLess: "See less",
    ribbon: "Each sliver is one half-hour. Colours show the plan’s ask; gaps have no record. "
        + "Faded slivers were in Observe. A dot marks a mode change, an Axle event’s start, "
        + "an export transition, a refused, unverified or failed command result, or a notification.",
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
const commandGlance = event => ["refused", "unverified", "failed"].includes(event.outcome);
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

export function dayCells(payload) {
    const {day, slots, axle_events} = payload;
    const start = Date.parse(day.start);
    const index = instant => Math.floor((Date.parse(instant) - start) / HALF_HOUR_MS);
    const byIndex = new Map(slots.map(slot => [index(slot.slot_start), slot]));
    const markers = new Set([...axle_events.map(event => index(event.start)),
        ...(payload.events ?? []).filter(event =>
            ["mode_change", "export", "notification"].includes(event.kind)
            || event.kind === "command" && commandGlance(event)).map(event => index(event.at))]);
    return Array.from({length: (Date.parse(day.end) - start) / HALF_HOUR_MS}, (_, i) => {
        const slot = byIndex.get(i);
        return {tone: tableWords(ASK_TONES, slot?.ask), marker: markers.has(i),
            observe: rowMode(slot) === "observe"};
    });
}

function Ribbon({payload}) {
    return html`<figure class="activity-ribbon-figure" aria-labelledby="activity-ribbon-caption">
        <div class="activity-ribbon" aria-hidden="true">
            ${dayCells(payload).map(({tone, marker, observe}, index) => html`<span key=${index}
                class=${`${tone}${observe ? " is-unwritten" : ""}${marker ? " is-marked" : ""}`}
                role="presentation"></span>`)}
        </div>
        <div class="activity-axis" aria-hidden="true"><span>${T.midnight}</span>
            <span>${T.dayEnd}</span></div>
        <figcaption id="activity-ribbon-caption">${T.ribbon}</figcaption>
    </figure>`;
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

function Glance({payload, dates}) {
    const notifications = eventsOf(payload, "notification").sort(newestFirst);
    const cards = [...payload.axle_events.map(axle => ({at: axle.start, axle})),
        ...modeEvents(payload).map(mode => ({at: mode.at, mode})),
        ...exportWindows(payload).map(transitions => ({at: transitions.at(-1).at, transitions})),
        ...eventsOf(payload, "command").filter(commandGlance).map(command => ({at: command.at, command}))];
    if (notifications.length) cards.push({at: notifications[0].at, notifications});
    cards.sort(newestFirst);
    const unrecorded = payload.sources.readiness_slots === "ok"
        ? payload.slots.filter(slot => slot.ask === "charge_unrecorded").length : 0;
    return html`<section class="activity-glance" aria-labelledby="activity-glance">
        <h2 id="activity-glance">${T.glance}</h2>
        <${Ribbon} payload=${payload}/>
        <${SocStrip} payload=${payload}/>
        <ul class="activity-counts">${countItems(payload).map(([label, value, tone]) => html`
            <li key=${label}>${tone && html`<span class=${`activity-swatch ${tone}`}
                aria-hidden="true"></span>`}${label}: <strong>${value}</strong></li>`)}
            ${unrecorded > 0 && html`<li>
                <span class="activity-swatch is-charge-unrecorded" aria-hidden="true"></span>
                <strong>${unrecorded}</strong> ${unrecorded === 1 ? "half-hour" : "half-hours"} with
                charge rate not recorded</li>`}
        </ul>
        ${payload.slots.length + payload.axle_events.length + modeEvents(payload).length === 0
            && !(payload.events ?? []).some(event => Object.hasOwn(EVENT_TITLES, event.kind))
            && Object.values(payload.sources).includes("ok") && html`<p>${T.nothingRecorded}</p>`}
        ${cards.length > 0 && html`<ul class="activity-cards">
            ${cards.map(({at, axle, mode, transitions, command, notifications}, i) => {
                if (mode) return html`<li key=${i} class="activity-card" data-kind="mode">
                    <strong>${T.modeChange} · <time datetime=${at}>${modeChangeTime(mode)}</time></strong>
                    <p>${modeChangeParts(mode).join(" · ")}</p>
                </li>`;
                if (transitions) {
                    const {start, end} = transitions[0].window;
                    return html`<li key=${i} class="activity-card" data-kind="export">
                        <strong>Export window ${dateAndClock(start, payload.day.date, dates)}–${dateAndClock(end, payload.day.date, dates)}</strong>
                        ${transitions.map(event => html`<p><time datetime=${event.at}>${clock(event.at)}</time> ${eventSummary(event)}</p>`)}
                    </li>`;
                }
                if (command) return html`<li key=${i} class="activity-card" data-kind="command">
                    <strong>${EVENT_TITLES.command} · <time datetime=${at}>${clock(at)}</time></strong>
                    <p>${eventSummary(command)}</p>
                </li>`;
                if (notifications) return html`<li key=${i} class="activity-card" data-kind="notification">
                    <strong>Notifications</strong>
                    ${notifications.map(event => html`<p>${eventSummary(event)}, <time datetime=${event.at}>${clock(event.at)}</time></p>`)}
                </li>`;
                const [window, ...details] = axleParts(axle, payload.day.date, dates);
                return html`<li key=${i} class="activity-card">
                    <strong>${T.axle} · ${window}</strong>
                    <p>${details.join(" · ")}</p>
                </li>`;
            })}</ul>`}
    </section>`;
}

function PlanAsk({slot}) {
    const mode = rowMode(slot);
    return html`<li class="activity-row" data-kind="plan">
        <time datetime=${slot.slot_start}>${clock(slot.slot_start)}</time>
        <div><strong>${T.askLabel}</strong>
            <div>${askParts(slot).join(" · ")}</div>
            <div>${modeWords(mode)}${mode === "observe"
                ? ` · ${T.nothingWritten}` : null}</div>
        </div>
    </li>`;
}

function groupHours(payload, filter, dates) {
    const rows = [];
    if (filter === "all" || filter === "plan") {
        rows.push(...payload.slots.map(slot => ({at: slot.slot_start, slot})));
    }
    if (filter === "all" || filter === "axle") {
        rows.push(...payload.axle_events.map(axle => ({at: axle.start, axle})));
    }
    if (filter === "all" || filter === "mode") {
        rows.push(...modeEvents(payload).map(mode => ({at: mode.at, mode})));
    }
    for (const event of payload.events ?? []) {
        if (Object.hasOwn(EVENT_TITLES, event.kind) && (filter === "all" || filter === event.kind)) {
            rows.push({at: event.at, event});
        }
    }
    const hours = new Map();
    for (const row of rows.sort(newestFirst)) {
        // The offset is part of the key so the repeated autumn hour gets two groups.
        const offset = row.at.match(/[+-]\d\d:\d\d$/)?.[0] ?? "";
        const label = `${dateAndClock(row.at, payload.day.date, dates).slice(0, -2)}00`;
        const key = `${label} ${offset}`;
        if (!hours.has(key)) hours.set(key, {label, offset, rows: []});
        hours.get(key).rows.push(row);
    }
    return [...hours.values()];
}

function Spine({payload, open, filter, setFilter, dates}) {
    const hours = groupHours(payload, filter, dates);
    const {sources} = payload;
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
    return html`<section class=${`activity-spine${open ? " is-open" : ""}`}
        id="activity-spine" aria-labelledby="activity-spine-heading">
        <h2 id="activity-spine-heading">${T.spine}</h2>
        <p class="activity-note">${T.askNote}</p>
        <div class="activity-chips" role="group" aria-label=${T.filters}>
            ${Object.entries(T.chips).map(([key, label]) => html`<button key=${key} type="button"
                aria-pressed=${filter === key ? "true" : "false"}
                onClick=${() => setFilter(key)}>${label}</button>`)}
        </div>
        ${notices.map(label => html`<p key=${label}>${label}: ${T.unavailable}</p>`)}
        ${available && hours.length === 0 && html`<p>${T.nothingRecorded}</p>`}
        ${hours.map(({label, offset, rows}) => html`<div key=${label + offset} class="activity-hour">
            <h3>${label}${hours.some(hour => hour.label === label && hour.offset !== offset)
                ? ` (${offset})` : null}</h3>
            <ul>${rows.map(({at, slot, axle, mode, event}, i) => slot ? html`<${PlanAsk} key=${i} slot=${slot}/>`
                : event ? html`<li key=${i} class="activity-row" data-kind=${event.kind}>
                    <time datetime=${at}>${clock(at)}</time>
                    <div><strong>${EVENT_TITLES[event.kind]}</strong><div>${eventSummary(event)}</div></div>
                </li>`
                : html`<li key=${i} class="activity-row" data-kind=${mode ? "mode" : "axle"}>
                    <time datetime=${at}>${clock(at)}</time>
                    <div><strong>${mode ? T.modeChange : T.axle}</strong>
                        ${mode?.seen && html`<div>${modeChangeTime(mode)}</div>`}
                        <div>${(mode ? modeChangeParts(mode)
                            : axleParts(axle, payload.day.date, dates)).join(" · ")}</div></div>
                </li>`)}</ul>
        </div>`)}
    </section>`;
}

export function Activity({dates}) {
    const [requested, setRequested] = useState({day: null});
    const [payload, setPayload] = useState(null);
    const [failed, setFailed] = useState(false);
    const [open, setOpen] = useState(false);
    const [filter, setFilter] = useState("all");
    function requestDay(day) {
        setPayload(null);
        setFailed(false);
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
                <${Glance} payload=${payload} dates=${dates}/>
                <button class="activity-toggle" type="button" aria-controls="activity-spine"
                    aria-expanded=${open ? "true" : "false"} onClick=${() => setOpen(!open)}>
                    ${open ? T.seeLess : T.seeMore}
                </button>
                <${Spine} payload=${payload} open=${open} filter=${filter} setFilter=${setFilter} dates=${dates}/>
            </div>`}
    </section>`;
}
