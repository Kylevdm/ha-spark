import {html, useEffect, useState}
    from "./vendor/htm-3.1.1-preact-standalone.module.js";
import {formatDate} from "./dates.js";
import {modeWord} from "./header.js";
import {REQUESTERS} from "./mode.js";

const ASKS = {charge: "Charge", charge_unrecorded: "Charge rate not recorded",
    export: "Export", hold: "Hold", none: "No change", other: "Ask not recorded"};
const HOLDS = {held: ASKS.hold, not_held: null, unknown: "Hold not recorded",
    other: "Hold not recorded"};
const STOPS = {aborted: "Stopped early", tripped: "Stopped over the site limit",
    unverified: "Stop not verified", other: "Other stop reason"};
const DIRECTIONS = {export: ASKS.export, other: "Other"};
const ASK_TONES = {charge: "is-charge", charge_unrecorded: "is-charge-unrecorded",
    export: "is-export", hold: "is-hold", none: "is-none", other: "is-empty"};
const HALF_HOUR_MS = 30 * 60 * 1000;
const tableWords = (table, code) => Object.hasOwn(table, code) ? table[code] : table.other;
const finite = value => typeof value === "number" && Number.isFinite(value);
const format = value => Math.round(value * 100) / 100;

// Throwaway #861 prototype switch: A draws the two lines, B draws the difference.
const PROTOTYPE = new URLSearchParams(location.search).get("proto") === "B" ? "B" : "A";

export const ACTIVITY_TEXT = {
    title: "Activity",
    lede: "What the plan asked for, and what happened.",
    askLabel: "Asked for at the start of the half-hour",
    askNote: "These are the plan’s asks, not a record of what was written.",
    modeNotRecorded: "mode not recorded",
    nothingWritten: "Nothing was written",
    nothingRecorded: "Nothing recorded this day.",
    slots: "Half-hour asks",
    axle: "Axle events",
    whatHappened: "What happened",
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
        + "Faded slivers were in Observe. A dot marks an Axle event’s start.",
    midnight: "00:00",
    dayEnd: "24:00",
    socLabel: "Planned and actual SoC for each half-hour",
    socUnavailable: "Planned and actual SoC: unavailable.",
    socNotRecorded: "Planned and actual SoC: not recorded.",
    socLineKey: "Planned is dashed, actual is solid. A half-hour with either value missing "
        + "has no mark.",
    socBarKey: "Each bar is actual minus planned, up or down from the zero line. A half-hour "
        + "with either value missing has no bar; a true zero is a hairline mark.",
    planned: "Planned",
    actual: "Actual",
    at: "at",
    largestGap: "largest gap",
    points: "points",
    scale: "Scale",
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
    return ["observe", "protect", "optimise"].includes(code)
        ? modeWord(code) : T.modeNotRecorded;
}

// A native row records no operating mode, so its own recorded mode stands in for it.
// Never today's mode: a past row is only what was written down for it.
export function rowMode(slot) {
    const native = slot?.native_mode;
    return slot?.operating_mode === "authority_unknown"
        && ["observe", "protect", "optimise"].includes(native)
        ? native : slot?.operating_mode;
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

export function countItems({sources, slots, axle_events}) {
    const asks = sources.readiness_slots === "ok"
        ? Object.entries(T.countLabels).map(([ask, label]) =>
            [label, slots.filter(slot => slot.ask === ask).length, tableWords(ASK_TONES, ask)])
        : [[T.slots, T.unavailable]];
    return [...asks, [T.axle, sources.axle_events === "ok" ? axle_events.length : T.unavailable],
        [T.whatHappened, T.unavailable]];
}

export function dayCells({day, slots, axle_events}) {
    const start = Date.parse(day.start);
    const index = instant => Math.floor((Date.parse(instant) - start) / HALF_HOUR_MS);
    const byIndex = new Map(slots.map(slot => [index(slot.slot_start), slot]));
    const markers = new Set(axle_events.map(event => index(event.start)));
    return Array.from({length: (Date.parse(day.end) - start) / HALF_HOUR_MS}, (_, i) => {
        const slot = byIndex.get(i);
        return {tone: tableWords(ASK_TONES, slot?.ask), marker: markers.has(i),
            observe: rowMode(slot) === "observe"};
    });
}

// #861: one entry per half-hour of the day, indexed by epoch so a 25-hour day gets
// its own two 01:00 half-hours and the strip lines up with the ribbon above it.
function socStripCells({day, soc}) {
    const start = Date.parse(day.start);
    const cells = Math.max(1, Math.round((Date.parse(day.end) - start) / HALF_HOUR_MS));
    const byIndex = new Map();
    for (const row of soc ?? []) {
        const index = Math.round((Date.parse(row?.at) - start) / HALF_HOUR_MS);
        if (!Number.isFinite(index) || index < 0 || index >= cells) continue;
        const planned = finite(row?.planned_pct) ? row.planned_pct : null;
        const actual = finite(row?.actual_pct) ? row.actual_pct : null;
        byIndex.set(index, {index, at: row.at, planned, actual,
            paired: planned != null && actual != null});
    }
    const rows = [...byIndex.values()].sort((left, right) => left.index - right.index);
    return {cells, paired: rows.filter(row => row.paired)};
}

// Join only rows of exactly adjacent half-hours; a repeated local hour is two epochs.
function socRuns(paired) {
    const runs = [];
    for (const row of paired) {
        const last = runs.at(-1)?.at(-1);
        if (last && Date.parse(row.at) - Date.parse(last.at) === HALF_HOUR_MS) runs.at(-1).push(row);
        else runs.push([row]);
    }
    return runs;
}

function socState({sources, soc}) {
    if (sources?.readiness_slots !== "ok") return "unavailable";
    return (soc ?? []).some(row => finite(row?.planned_pct) && finite(row?.actual_pct))
        ? "recorded" : "not-recorded";
}

const stripX = index => index + 0.5;
const stripY = value => 90 - value * 0.8;
const ZERO_Y = 50;
const DIFF_HALF = 40;

function stripTitle(row) {
    return `${clock(row.at)} · ${T.planned} ${row.planned.toFixed(1)}% · ${T.actual} `
        + `${row.actual.toFixed(1)}%`;
}

function stripPoint(row, series) {
    const value = series === "planned" ? row.planned : row.actual;
    return html`<path key=${`${series}${row.index}`}
        class=${`soc-strip-point ${series}`}
        d=${`M${format(stripX(row.index))},${format(stripY(value))} l0.01,0`}
        vector-effect="non-scaling-stroke"><title>${stripTitle(row)}</title></path>`;
}

function socScale(paired) {
    const largest = paired.reduce((best, row) =>
        Math.max(best, Math.abs(row.actual - row.planned)), 0);
    return Math.max(10, Math.ceil(largest));
}

// One row of numbers: the latest pair, and the day's largest difference.
function socLatest(last) {
    return `${T.planned} ${last.planned.toFixed(0)}% · ${T.actual} ${last.actual.toFixed(0)}% `
        + `${T.at} ${clock(last.at)}`;
}

function socWorst(worst) {
    return `${T.largestGap} ${Math.abs(worst.actual - worst.planned).toFixed(1)} `
        + `${T.at} ${clock(worst.at)}`;
}

function SocStrip({payload}) {
    const state = socState(payload);
    if (state !== "recorded") {
        return html`<div class="activity-soc">
            <p class="activity-soc-numbers" role="status">${state === "unavailable"
                ? T.socUnavailable : T.socNotRecorded}</p>
        </div>`;
    }
    const {cells, paired} = socStripCells(payload);
    const runs = socRuns(paired);
    const last = paired.at(-1);
    const worst = paired.reduce((best, row) =>
        (Math.abs(row.actual - row.planned) > Math.abs(best.actual - best.planned)
            ? row : best));
    const scale = socScale(paired);
    const label = PROTOTYPE === "B"
        ? `${T.socLabel}, actual above or below the plan` : T.socLabel;
    return html`<figure class="activity-soc">
        <svg class="activity-soc-chart" viewBox=${`0 0 ${cells} 100`}
            preserveAspectRatio="none" role="img" aria-label=${label}>
            ${PROTOTYPE === "B" ? html`
                <line class="soc-strip-zero" x1="0" x2=${cells} y1=${ZERO_Y} y2=${ZERO_Y}
                    vector-effect="non-scaling-stroke"/>
                ${paired.map(row => {
                    const difference = row.actual - row.planned;
                    if (difference === 0) {
                        return html`<rect key=${row.index} class="soc-strip-zero-mark"
                            x=${format(row.index + 0.15)} y=${ZERO_Y - 1}
                            width="0.7" height="2"><title>${stripTitle(row)}</title></rect>`;
                    }
                    const height = Math.abs(difference) / scale * DIFF_HALF;
                    return html`<rect key=${row.index} class="soc-strip-bar"
                        x=${format(row.index + 0.1)}
                        y=${format(difference > 0 ? ZERO_Y - height : ZERO_Y)}
                        width="0.8" height=${format(height)}>
                        <title>${stripTitle(row)}</title></rect>`;
                })}` : html`
                <line class="soc-strip-rule" x1="0" x2=${cells} y1="10" y2="10"
                    vector-effect="non-scaling-stroke"/>
                <line class="soc-strip-rule" x1="0" x2=${cells} y1="90" y2="90"
                    vector-effect="non-scaling-stroke"/>
                ${["planned", "actual"].map(series => runs
                    .filter(run => run.length > 1)
                    .map((run, index) => html`<path key=${`${series}${index}`}
                        class=${`soc-strip-line ${series}`}
                        vector-effect="non-scaling-stroke"
                        d=${run.map((row, i) => `${i === 0 ? "M" : "L"}`
                            + `${format(stripX(row.index))},${format(stripY(row[series]))}`)
                            .join(" ")}/>`))}
                ${paired.map(row => stripPoint(row, "planned"))}`}
            ${PROTOTYPE === "B" ? null : paired.map(row => stripPoint(row, "actual"))}
        </svg>
        <div class="activity-soc-axis" aria-hidden="true"><span>${T.midnight}</span>
            <span>${T.dayEnd}</span></div>
        <figcaption class="activity-soc-numbers">
            <span class="activity-soc-latest">${socLatest(last)}</span>
            <span class="activity-soc-worst">${socWorst(worst)}</span>
            <span class="activity-soc-key">${PROTOTYPE === "B" ? T.socBarKey : T.socLineKey}</span>
            <span class="activity-soc-scale">${T.scale} ${PROTOTYPE === "B"
                ? `±${scale} ${T.points}` : "0–100%"}.</span>
        </figcaption>
    </figure>`;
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

function Glance({payload, dates}) {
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
        ${payload.slots.length + payload.axle_events.length === 0
            && Object.values(payload.sources).includes("ok") && html`<p>${T.nothingRecorded}</p>`}
        ${payload.axle_events.length > 0 && html`<ul class="activity-cards">
            ${payload.axle_events.map((axle, i) => {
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
    const hours = new Map();
    for (const row of rows.sort((a, b) => Date.parse(b.at) - Date.parse(a.at))) {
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
    if (!["plan", "axle"].includes(filter)) notices.push(T.whatHappened);
    const available = (filter === "all" || filter === "plan") && sources.readiness_slots === "ok"
        || (filter === "all" || filter === "axle") && sources.axle_events === "ok";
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
            <ul>${rows.map(({at, slot, axle}, i) => slot ? html`<${PlanAsk} key=${i} slot=${slot}/>`
                : html`<li key=${i} class="activity-row" data-kind="axle">
                    <time datetime=${at}>${clock(at)}</time>
                    <div><strong>${T.axle}</strong>
                        <div>${axleParts(axle, payload.day.date, dates).join(" · ")}</div></div>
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
            <button type="button" onClick=${() => requestDay(requested.day)}>${T.refresh}</button></p>`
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
