// #858 prototype: Activity, drawn from preview fixtures only. Throwaway: the
// real `api/activity` route does not exist yet, so this module is never wired
// to a backend here. Ticket 8 ships the two existing sources (plan asks from
// readiness_slots, Axle events from axle_events); ticket 9's four kinds arrive
// as a synthetic `events` list so the whole screen can be seen once.
//
// The module holds only code→word tables for fixed enums (each with a fixed
// "other" entry that never echoes the code), the owner-fixed UI-state strings,
// and the payload's numbers and times formatted for reading. No fact sentence
// is built here.
import {html, useEffect, useState}
    from "./vendor/htm-3.1.1-preact-standalone.module.js";
import {modeWord} from "./header.js";
import {REQUESTERS} from "./mode.js";

// snapshot_v4.ExportTransition.kind.
const EXPORT_WORDS = {
    accepted: "Export accepted",
    armed: "Export armed",
    started: "Export started",
    cleanup_verified: "Cleanup verified",
    aborted: "Export aborted",
    clock_hold: "Export held for the clock",
    tripped: "Export stopped over the site limit",
    unverified: "Export not verified",
    other: "Other export event",
};

// #639's typed replan outcomes, as a command result carries them.
const OUTCOME_WORDS = {
    applied: "applied and read back",
    computed_only: "computed only (Observe)",
    not_applied: "not applied",
    pending: "still pending",
    combined: "combined with a request already queued",
    other: "outcome not recorded",
};

// The command queue's codes (ticket 9 records them).
const COMMAND_WORDS = {
    replan: "Replan",
    supervise_export: "Supervise export",
    end_supervision: "End supervision",
    sync_clock: "Clock sync",
    other: "Other command",
};

// The closed notification-kind table of ticket 9: kind and time only.
const NOTICE_WORDS = {
    v2l_request: "V2L request",
    battery_forecast_short: "Battery forecast short",
    export_starting: "Export starting",
    export_cleanup: "Export cleanup",
    clock_drift: "Clock drift",
    other: "Other notification",
};

// axle_events.StopReason.
const STOP_WORDS = {
    aborted: "stopped early",
    tripped: "stopped over the site limit",
    unverified: "stopped without verification",
    other: "stopped for an unlisted reason",
};

const DIRECTION_WORDS = {
    export: "Export",
    import: "Import",
    other: "Other",
};

const MODE_NOT_RECORDED = "mode not recorded";
const HOLD_NOT_RECORDED = "Hold not recorded";

const tableWords = (table, code) => Object.hasOwn(table, code) ? table[code] : table.other;

export const ACTIVITY_TEXT = {
    lede: "What the plan asked for at the start of each half-hour, and what happened.",
    askNote: "Asked for at the start of the half-hour. This is the plan's intent, "
        + "not a record of what was written.",
    nothingRecorded: "Nothing recorded this day.",
    nothingOfKind: "No entries of this kind on this day.",
    noAxle: "No Axle events on this day.",
    slotsUnavailable: "Half-hour asks are unavailable: the readiness record is missing.",
    activityUnavailable: "What happened is unavailable: the activity record is missing.",
    axleUnavailable: "Axle events are unavailable.",
    countsUnavailable: "unavailable",
    readFailed: "Activity unavailable. Reload to try again.",
};

// A slot row's mode is the add-on authority store's. On an integration-owned
// site that store is retired, so the row says authority_unknown; the native
// mode is never inferred from today's mode.
export function modeWords(code) {
    if (code == null || code === "authority_unknown" || code === "unknown") {
        return MODE_NOT_RECORDED;
    }
    return modeWord(code);
}

export function requesterWords(code) {
    return REQUESTERS.get(code) ?? REQUESTERS.get("other");
}

export function exportWords(code) {
    return tableWords(EXPORT_WORDS, code);
}

export function outcomeWords(code) {
    return tableWords(OUTCOME_WORDS, code);
}

export function noticeWords(code) {
    return tableWords(NOTICE_WORDS, code);
}

export function stopWords(code) {
    return tableWords(STOP_WORDS, code);
}

const clockFormat = new Intl.DateTimeFormat(undefined, {
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const dayFormat = new Intl.DateTimeFormat(undefined, {
    weekday: "long", day: "numeric", month: "long",
});

export function clock(instant) {
    const date = new Date(instant);
    return Number.isFinite(date.getTime()) ? clockFormat.format(date) : "—";
}

function hourOf(instant) {
    return new Date(instant).getHours();
}

function slotIndex(instant) {
    const date = new Date(instant);
    return Math.floor((date.getHours() * 60 + date.getMinutes()) / 30);
}

function dayLabel(date) {
    const value = new Date(`${date}T12:00:00`);
    return Number.isFinite(value.getTime()) ? dayFormat.format(value) : String(date);
}

function number(value) {
    if (value == null) return null;
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
}

function amps(value) {
    const parsed = number(value);
    if (parsed == null) return "—";
    return Number.isInteger(parsed) ? String(parsed) : parsed.toFixed(1);
}

function kw(value) {
    const parsed = number(value);
    return parsed == null ? null : parsed.toFixed(1);
}

function kwh(value) {
    const parsed = number(value);
    return parsed == null ? null : parsed.toFixed(1);
}

function rate(value) {
    const parsed = number(value);
    return parsed == null ? null : `£${parsed.toFixed(2)}/kWh`;
}

const asTime = instant => String(instant ?? "");

// event.kind → the spine's chip key.
function kindOf(event) {
    return event.kind === "mode_change" ? "mode" : event.kind;
}

function askParts(slot) {
    const parts = [];
    const charge = number(slot.charge_current_a);
    if (charge != null && charge > 0) parts.push(`Charge ${amps(charge)} A`);
    const exported = number(slot.export_kw);
    if (exported != null && exported > 0) parts.push(`Export ${kw(exported)} kW`);
    if (slot.hold_state === "held") parts.push("Hold");
    if (slot.hold_state === "unknown") parts.push(HOLD_NOT_RECORDED);
    return parts.length ? parts : ["No change"];
}

const askText = slot => askParts(slot).join(" · ");

function axleWindow(axle) {
    return `${DIRECTION_WORDS[axle.direction] ?? DIRECTION_WORDS.other} window `
        + `${clock(axle.start)}–${clock(axle.end)}`;
}

function axleOutcome(axle) {
    if (axle.cancelled_at != null) return `Cancelled: ${stopWords(axle.stop_reason)}`;
    return "Delivered";
}

function axleDetail(axle) {
    const parts = [];
    const committed = kwh(axle.committed_kwh);
    if (committed != null) parts.push(`${committed} kWh committed`);
    const price = rate(axle.rate_gbp_kwh);
    if (price != null) parts.push(price);
    return parts.join(" · ");
}

function eventTimeWords(event) {
    // A native mode change is labelled "seen at": the time is when the add-on
    // saw it and who changed it is unknown.
    return event.kind === "mode_change" && event.requester === "unknown"
        ? `seen at ${clock(event.at)}`
        : clock(event.at);
}

function eventSummary(event) {
    if (event.kind === "mode_change") {
        return `${modeWord(event.from)} → ${modeWord(event.to)}`;
    }
    if (event.kind === "export") return exportWords(event.code);
    if (event.kind === "command") {
        return `${tableWords(COMMAND_WORDS, event.code)} · ${outcomeWords(event.outcome)}`;
    }
    if (event.kind === "notification") return noticeWords(event.code);
    return "Other event";
}

function eventKindWords(event) {
    if (event.kind === "mode_change") return "Mode change";
    if (event.kind === "export") return "Export";
    if (event.kind === "command") return "Command result";
    if (event.kind === "notification") return "Notification";
    return "Other event";
}

// ---------------------------------------------------------------------------
// The day's counts, grouped by the source that holds them.
// ---------------------------------------------------------------------------

function countItems(payload) {
    const sources = payload.sources ?? {};
    const slots = payload.slots ?? [];
    const events = payload.events ?? [];
    const windows = new Set();
    events.forEach((event, index) => {
        if (event.kind === "export") windows.add(event.group ?? `standalone:${index}`);
    });
    const noChange = slot => askParts(slot).length === 1 && askParts(slot)[0] === "No change";
    const items = [];
    // Short fixed labels, with a singular form so "1 mode change" reads.
    const item = (one, many, count) => ({label: count === 1 ? one : many, count});
    if (sources.readiness_slots === "ok") {
        items.push(item("half-hour asked to charge", "half-hours asked to charge",
            slots.filter(slot => (number(slot.charge_current_a) ?? 0) > 0).length));
        items.push(item("half-hour asked to export", "half-hours asked to export",
            slots.filter(slot => (number(slot.export_kw) ?? 0) > 0).length));
        items.push(item("half-hour asked to hold", "half-hours asked to hold",
            slots.filter(slot => slot.hold_state === "held").length));
        items.push(item("half-hour asked for no change", "half-hours asked for no change",
            slots.filter(noChange).length));
    } else {
        items.push({label: "half-hour asks", unavailable: true});
    }
    if (sources.activity === "ok") {
        items.push(item("mode change", "mode changes",
            events.filter(event => event.kind === "mode_change").length));
        items.push(item("export window", "export windows", windows.size));
        items.push(item("command result", "command results",
            events.filter(event => event.kind === "command").length));
        items.push(item("notification", "notifications",
            events.filter(event => event.kind === "notification").length));
    } else {
        items.push({label: "what happened", unavailable: true});
    }
    if (sources.axle_events === "ok") {
        items.push(item("Axle event", "Axle events", (payload.axle_events ?? []).length));
    } else {
        items.push({label: "Axle events", unavailable: true});
    }
    return items;
}

// ---------------------------------------------------------------------------
// Variant B: the day's asks as one sliver per half-hour.
// ---------------------------------------------------------------------------

function dayCells(daySlots) {
    const cells = Array.from({length: 48}, (_, index) => ({index, slot: null}));
    for (const slot of daySlots) {
        const index = slotIndex(slot.slot_start);
        if (index >= 0 && index < 48) cells[index].slot = slot;
    }
    return cells;
}

function askTone(slot) {
    if ((number(slot.export_kw) ?? 0) > 0) return "is-export";
    if ((number(slot.charge_current_a) ?? 0) > 0) return "is-charge";
    if (slot.hold_state === "held") return "is-hold";
    return "is-none";
}

function Ribbon({payload}) {
    const cells = dayCells(payload.slots ?? []);
    const markers = new Set([
        ...(payload.events ?? []).map(event => slotIndex(event.at)),
        ...(payload.axle_events ?? []).map(axle => slotIndex(axle.start)),
    ]);
    return html`<figure class="activity-ribbon-figure">
        <div class="activity-marks" aria-hidden="true">
            ${cells.map(cell => html`<span key=${cell.index}
                class=${markers.has(cell.index) ? "is-on" : null}></span>`)}
        </div>
        <div class="activity-ribbon" aria-hidden="true">
            ${cells.map(cell => {
                if (cell.slot == null) {
                    return html`<span key=${cell.index} class="is-empty"></span>`;
                }
                const classes = [askTone(cell.slot)];
                if (cell.slot.operating_mode === "observe") classes.push("is-unwritten");
                return html`<span key=${cell.index} class=${classes.join(" ")}></span>`;
            })}
        </div>
        <div class="activity-axis" aria-hidden="true">
            <span>00:00</span><span>06:00</span><span>12:00</span><span>18:00</span><span>24:00</span>
        </div>
        <figcaption class="activity-note">Each sliver is one half-hour: charge, export, hold,
            or no change. A dot means something happened. Faded slivers were Observe, so nothing
            was written.</figcaption>
    </figure>`;
}

// ---------------------------------------------------------------------------
// The glance: counts per kind, then the rare events in full, newest first.
// ---------------------------------------------------------------------------

function signalGroups(payload) {
    const groups = [];
    const byExport = new Map();
    for (const event of payload.events ?? []) {
        if (event.kind === "notification") continue;
        if (event.kind === "export") {
            const key = event.group ?? `standalone:${event.at}`;
            let group = byExport.get(key);
            if (!group) {
                group = {kind: "export", source: "activity", key: `export:${key}`,
                    at: event.at, events: []};
                byExport.set(key, group);
                groups.push(group);
            }
            group.events.push(event);
            if (asTime(event.at) > asTime(group.at)) group.at = event.at;
            continue;
        }
        // The glance carries the failed or refused command results only.
        if (event.kind === "command" && event.outcome !== "not_applied") continue;
        groups.push({kind: event.kind, source: "activity", key: `${event.kind}:${event.at}`,
            at: event.at, event});
    }
    const notices = (payload.events ?? []).filter(event => event.kind === "notification")
        .sort((left, right) => asTime(right.at).localeCompare(asTime(left.at)));
    if (notices.length) {
        groups.push({kind: "notifications", source: "activity", key: "notifications",
            at: notices[0].at, events: notices});
    }
    for (const axle of payload.axle_events ?? []) {
        groups.push({kind: "axle", source: "axle_events", key: `axle:${axle.start}`,
            at: axle.start, axle});
    }
    return groups.sort((left, right) => asTime(right.at).localeCompare(asTime(left.at)));
}

function SignalCard({group}) {
    if (group.kind === "mode_change") {
        const event = group.event;
        return html`<li class="activity-card is-mode">
            <div class="activity-card-head">
                <span class="activity-card-tag">Mode change</span>
                <span class="activity-card-time">${eventTimeWords(event)}</span>
            </div>
            <h3>${modeWord(event.from)} → ${modeWord(event.to)}</h3>
            <p>Requester: ${requesterWords(event.requester)}</p>
        </li>`;
    }
    if (group.kind === "export") {
        const events = group.events.slice().sort((left, right) =>
            asTime(left.at).localeCompare(asTime(right.at)));
        const first = events[0];
        const last = events[events.length - 1];
        const alert = events.some(event => event.code === "tripped" || event.code === "aborted");
        return html`<li class=${`activity-card ${alert ? "is-alert" : "is-export"}`}>
            <div class="activity-card-head">
                <span class="activity-card-tag">Export window</span>
                <span class="activity-card-time">${clock(first.at)}–${clock(last.at)}</span>
            </div>
            <ul class="activity-sequence">
                ${events.map(event => html`<li key=${event.at}>
                    <span>${clock(event.at)}</span> ${exportWords(event.code)}
                </li>`)}
            </ul>
        </li>`;
    }
    if (group.kind === "command") {
        const event = group.event;
        return html`<li class="activity-card is-command">
            <div class="activity-card-head">
                <span class="activity-card-tag">Command result</span>
                <span class="activity-card-time">${clock(event.at)}</span>
            </div>
            <h3>${tableWords(COMMAND_WORDS, event.code)} · ${outcomeWords(event.outcome)}</h3>
        </li>`;
    }
    if (group.kind === "notifications") {
        return html`<li class="activity-card is-notice">
            <div class="activity-card-head">
                <span class="activity-card-tag">Notifications sent</span>
                <span class="activity-card-time">${group.events.length}</span>
            </div>
            <ul class="activity-sequence">
                ${group.events.map(event => html`<li key=${event.at}>
                    ${noticeWords(event.code)}, ${clock(event.at)}
                </li>`)}
            </ul>
            <p class="activity-note">Stored as kind and time only.</p>
        </li>`;
    }
    const axle = group.axle;
    const detail = axleDetail(axle);
    return html`<li class="activity-card is-axle">
        <div class="activity-card-head">
            <span class="activity-card-tag">Axle event</span>
            <span class="activity-card-time">${clock(axle.start)}</span>
        </div>
        <h3>${axleWindow(axle)} · ${axleOutcome(axle)}</h3>
        ${detail ? html`<p>${detail}</p>` : null}
    </li>`;
}

function Glance({payload, variant, spineOpen, toggleSpine}) {
    const sources = payload.sources ?? {};
    const activityOk = sources.activity === "ok";
    const axleOk = sources.axle_events === "ok";
    const groups = signalGroups(payload);
    const cards = groups.length
        ? html`<ul class="activity-cards">
            ${groups.map(group => html`<${SignalCard} key=${group.key} group=${group}/>`)}
        </ul>`
        : null;
    // Missing is not empty: "unavailable" only for the source that is missing,
    // and "nothing recorded" only when every source answered.
    const empty = groups.length === 0 && activityOk && axleOk;
    return html`<section class="activity-glance" aria-label="Day at a glance">
        ${variant === "B" ? html`<${Ribbon} payload=${payload}/>` : null}
        <ul class="activity-counts" aria-label="Counts for this day">
            ${countItems(payload).map(item => html`<li key=${item.label}
                class=${item.unavailable ? "is-unavailable" : null}>${item.unavailable
                    ? `${item.label}: ${ACTIVITY_TEXT.countsUnavailable}`
                    : html`<strong>${item.count}</strong> ${item.label}`}</li>`)}
        </ul>
        <h2>Worth a look</h2>
        ${cards}
        ${empty ? html`<p class="activity-empty">${ACTIVITY_TEXT.nothingRecorded}</p>` : null}
        ${activityOk ? null : html`<p class="activity-unavailable">
            ${ACTIVITY_TEXT.activityUnavailable}</p>`}
        ${axleOk ? null : html`<p class="activity-unavailable">
            ${ACTIVITY_TEXT.axleUnavailable}</p>`}
        <button type="button" class="activity-more" aria-expanded=${spineOpen}
            onClick=${toggleSpine}>${spineOpen ? "See less" : "See more"}</button>
    </section>`;
}

// ---------------------------------------------------------------------------
// The hour-by-hour spine of every row, behind "See more" (and beside the
// glance above 64rem, CSS only, same markup order).
// ---------------------------------------------------------------------------

const KINDS = [
    ["all", "All"],
    ["ask", "Plan asks"],
    ["mode", "Mode"],
    ["export", "Export"],
    ["command", "Commands"],
    ["notification", "Notifications"],
    ["axle", "Axle"],
];

function spineCounts(payload) {
    const events = payload.events ?? [];
    const by = kind => events.filter(event => kindOf(event) === kind).length;
    return {
        all: (payload.slots ?? []).length + events.length + (payload.axle_events ?? []).length,
        ask: (payload.slots ?? []).length,
        mode: by("mode"),
        export: by("export"),
        command: by("command"),
        notification: by("notification"),
        axle: (payload.axle_events ?? []).length,
    };
}

function spineHours(payload) {
    const hours = new Map();
    const push = (instant, entry) => {
        const hour = hourOf(instant);
        if (!hours.has(hour)) hours.set(hour, []);
        hours.get(hour).push(entry);
    };
    for (const slot of payload.slots ?? []) {
        push(slot.slot_start, {kind: "ask", at: slot.slot_start, slot});
    }
    for (const event of payload.events ?? []) {
        push(event.at, {kind: kindOf(event), at: event.at, event});
    }
    for (const axle of payload.axle_events ?? []) {
        push(axle.start, {kind: "axle", at: axle.start, axle});
    }
    return [...hours.entries()]
        .sort((left, right) => right[0] - left[0])
        .map(([hour, entries]) => ({
            hour,
            entries: entries.sort((left, right) =>
                asTime(right.at).localeCompare(asTime(left.at))),
        }));
}

function Row({entry}) {
    if (entry.kind === "ask") {
        const slot = entry.slot;
        return html`<li class="activity-row activity-ask">
            <span class="activity-time">${clock(slot.slot_start)}</span>
            <span class="activity-main"><span class="activity-kind">Asked for</span> ${askText(slot)}
                <span class="activity-meta">${modeWords(slot.operating_mode)}</span>
                ${slot.operating_mode === "observe"
                    ? html`<span class="activity-written">Nothing was written</span>` : null}
            </span>
        </li>`;
    }
    if (entry.kind === "axle") {
        const axle = entry.axle;
        const detail = axleDetail(axle);
        return html`<li class="activity-row activity-axle">
            <span class="activity-time">${clock(axle.start)}</span>
            <span class="activity-main"><span class="activity-kind">Axle event</span> ${axleWindow(axle)} · ${axleOutcome(axle)}
                ${detail ? html`<span class="activity-meta">${detail}</span>` : null}
            </span>
        </li>`;
    }
    const event = entry.event;
    return html`<li class=${`activity-row activity-${kindOf(event)}`}>
        <span class="activity-time">${eventTimeWords(event)}</span>
        <span class="activity-main"><span class="activity-kind">${eventKindWords(event)}</span> ${eventSummary(event)}
            ${event.kind === "mode_change"
                ? html`<span class="activity-meta">Requester:
                    ${requesterWords(event.requester)}</span>` : null}
        </span>
    </li>`;
}

function Spine({payload, filter, setFilter, hidden}) {
    const sources = payload.sources ?? {};
    const counts = spineCounts(payload);
    const hours = spineHours(payload)
        .map(hour => ({...hour, entries: filter === "all"
            ? hour.entries : hour.entries.filter(entry => entry.kind === filter)}))
        .filter(hour => hour.entries.length);
    const unavailable = [];
    const show = kinds => filter === "all" || kinds.includes(filter);
    if (sources.readiness_slots !== "ok" && show(["ask"])) {
        unavailable.push(ACTIVITY_TEXT.slotsUnavailable);
    }
    if (sources.activity !== "ok" && show(["mode", "export", "command", "notification"])) {
        unavailable.push(ACTIVITY_TEXT.activityUnavailable);
    }
    if (sources.axle_events !== "ok" && show(["axle"])) {
        unavailable.push(ACTIVITY_TEXT.axleUnavailable);
    }
    const emptyText = unavailable.length === 0
        ? (filter === "all" ? ACTIVITY_TEXT.nothingRecorded : ACTIVITY_TEXT.nothingOfKind)
        : null;
    return html`<section class="activity-spine" hidden=${hidden} aria-label="Hour by hour">
        <h2>Hour by hour</h2>
        <p class="activity-note">${ACTIVITY_TEXT.askNote}</p>
        <div class="activity-chips" role="group" aria-label="Filter by kind">
            ${KINDS.map(([key, label]) => html`<button key=${key} type="button"
                aria-pressed=${filter === key} onClick=${() => setFilter(key)}>${label}
                <span>${counts[key]}</span></button>`)}
        </div>
        ${unavailable.map(text => html`<p key=${text} class="activity-unavailable">${text}</p>`)}
        ${hours.length
            ? html`<ol class="activity-hours">
                ${hours.map(hour => html`<li key=${hour.hour} class="activity-hour">
                    <h3>${String(hour.hour).padStart(2, "0")}:00–${String((hour.hour + 1) % 24)
                        .padStart(2, "0")}:00</h3>
                    <ol class="activity-rows">
                        ${hour.entries.map(entry =>
                            html`<${Row} key=${`${entry.kind}:${entry.at}`} entry=${entry}/>`)}
                    </ol>
                </li>`)}
            </ol>`
            : emptyText == null ? null : html`<p class="activity-empty">${emptyText}</p>`}
    </section>`;
}

// ---------------------------------------------------------------------------
// The screen.
// ---------------------------------------------------------------------------

// Throwaway variant switch: /?proto=B#/activity (A is the default).
function initialVariant() {
    return new URLSearchParams(location.search).get("proto") === "B" ? "B" : "A";
}

function DayBar({payload, older, newer, canNewer}) {
    return html`<div class="activity-day" role="group" aria-label="Day, newest first">
        <button type="button" disabled=${payload.day?.older == null} onClick=${older}>← Older</button>
        <strong>${dayLabel(payload.day?.date)}</strong>
        <button type="button" disabled=${!canNewer} onClick=${newer}>Newer →</button>
    </div>`;
}

export function Activity({health}) {
    const repair = health.configuration?.status === "configuration_repair";
    const [variant] = useState(initialVariant);
    // null means "the default day": no `day` query, which is today's day.
    const [dayParam, setDayParam] = useState(null);
    const [trail, setTrail] = useState([]);
    const [payload, setPayload] = useState(null);
    const [failed, setFailed] = useState(false);
    const [reloadCount, setReloadCount] = useState(0);
    const [spineOpen, setSpineOpen] = useState(false);
    const [filter, setFilter] = useState("all");

    useEffect(() => {
        if (repair) return;
        let active = true;
        setPayload(null);
        setFailed(false);
        async function load() {
            try {
                const query = dayParam == null ? "" : `?day=${encodeURIComponent(dayParam)}`;
                const response = await fetch(`api/activity${query}`, {cache: "no-store"});
                if (!response.ok) throw new Error("activity unavailable");
                const result = await response.json();
                if (active) setPayload(result);
            } catch {
                // Never show the last day's payload as the current day's.
                if (active) {
                    setPayload(null);
                    setFailed(true);
                }
            }
        }
        void load();
        return () => { active = false; };
    }, [repair, dayParam, reloadCount]);

    const older = () => {
        if (payload?.day?.older == null) return;
        setTrail(history => [...history, dayParam]);
        setDayParam(payload.day.older);
    };
    const newer = () => {
        if (trail.length === 0) return;
        setDayParam(trail[trail.length - 1]);
        setTrail(history => history.slice(0, -1));
    };
    const reload = () => setReloadCount(count => count + 1);

    if (repair) {
        return html`<section class="activity" aria-label="Activity"><h1>Activity</h1>
            <p>Configuration needs repair. Import a valid configuration with the CLI:
                <code>ha-spark config import FILE</code>.</p></section>`;
    }
    if (failed) {
        return html`<section class="activity" aria-label="Activity"><h1>Activity</h1>
            <p>${ACTIVITY_TEXT.readFailed}</p>
            <button type="button" onClick=${reload}>Refresh</button></section>`;
    }
    if (payload == null) {
        return html`<section class="activity" aria-label="Activity"><h1>Activity</h1>
            <p>Loading activity…</p></section>`;
    }
    return html`<section class="activity" aria-label="Activity">
        <h1>Activity</h1>
        <${DayBar} payload=${payload} older=${older} newer=${newer}
            canNewer=${trail.length > 0}/>
        <p class="activity-lede">${ACTIVITY_TEXT.lede}</p>
        <${Glance} payload=${payload} variant=${variant} spineOpen=${spineOpen}
            toggleSpine=${() => setSpineOpen(open => !open)}/>
        <${Spine} payload=${payload} filter=${filter} setFilter=${setFilter}
            hidden=${!spineOpen}/>
    </section>`;
}
