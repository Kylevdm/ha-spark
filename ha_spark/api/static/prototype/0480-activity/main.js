// Throwaway prototype for the 0.48.0 Activity screen. Three structures, one
// fixture set. No fetch, no network, no build step. Everything reads from
// fixtures.js; the switcher only changes local state and the URL.
import {html, render, useState, useEffect}
    from "../../vendor/htm-3.1.1-preact-standalone.module.js";
import {STATES, STATE_LABELS, fixture} from "./fixtures.js";

const VARIANTS = ["A", "B", "C"];
const CONCEPTS = {
    A: "Day at a glance",
    B: "Dense log with filters",
    C: "Hour-by-hour spine",
};

const MODE_WORDS = {observe: "Observe", protect: "Protect", optimise: "Optimise"};
const REQUESTER_WORDS = {
    cli: "asked from the command line",
    ingress: "asked from this app",
    system: "asked by the system",
    unknown: "requester not recorded",
};
const EXPORT_WORDS = {
    armed: "Export armed",
    started: "Export started",
    cleanup_verified: "Cleanup verified",
    aborted: "Export aborted",
    tripped: "Export stopped: over the site limit",
};
const COMMAND_WORDS = {
    replan: "Replan",
    supervise_export: "Supervise export",
    end_supervision: "End supervision",
    sync_clock: "Clock sync",
};
const OUTCOME_WORDS = {
    applied: "applied and read back",
    computed_only: "computed only (Observe)",
    not_applied: "not applied",
    pending: "still pending",
    combined: "combined with a request already queued",
};
const OUTCOME_DETAIL = {
    applied: "The change was written and read back.",
    computed_only: "Observe: the plan was computed and nothing was written.",
    not_applied: "Nothing was written.",
    pending: "No result has come back yet.",
    combined: "The request joined one already queued.",
};
const NOTICE_WORDS = {
    v2l_request: "V2L request",
    battery_forecast_short: "Battery forecast short",
    export_starting: "Export starting",
    export_cleanup: "Export cleanup",
    clock_drift: "Clock drift",
};
const AXLE_WORDS = {
    delivered: "Delivered",
    cancelled: "Cancelled",
    no_delivery: "No delivery",
};

const pad2 = value => String(value).padStart(2, "0");
const round1 = value => Number(value).toFixed(1);
const hhmm = instant => instant.slice(11, 16);
const hourOf = instant => Number(instant.slice(11, 13));
const minutesOf = instant => hourOf(instant) * 60 + Number(instant.slice(14, 16));
const slotIndexOf = instant => Math.max(0, Math.min(47, Math.floor(minutesOf(instant) / 30)));
const duration = halfHours => `${halfHours / 2} h`;

const modeWord = mode => MODE_WORDS[mode] ?? "Mode not recorded";
const slotMode = slot => (slot.native_mode != null ? slot.native_mode : slot.mode);
const outcomeWord = outcome => OUTCOME_WORDS[outcome] ?? "outcome not recorded";

function askParts(slot) {
    const parts = [];
    if (slot.charge_current_a > 0) parts.push(`Charge ${slot.charge_current_a} A`);
    if (slot.export_kw > 0) parts.push(`Export ${round1(slot.export_kw)} kW`);
    if (slot.hold) parts.push("Hold");
    return parts.length ? parts : ["No change"];
}

const askText = slot => askParts(slot).join(" · ");

function askShort(slot) {
    if (slot.export_kw > 0) return `Export ${round1(slot.export_kw)} kW`;
    if (slot.charge_current_a > 0) return `Charge ${slot.charge_current_a} A`;
    if (slot.hold) return "Hold";
    return "No change";
}

function askTone(slot) {
    if (slot.export_kw > 0) return "export";
    if (slot.charge_current_a > 0) return "charge";
    if (slot.hold) return "hold";
    return "none";
}

function barClass(slot) {
    if (slot.export_kw > 0) return "bar-100";
    if (slot.charge_current_a > 0) {
        const bucket = Math.round((slot.charge_current_a / 60) * 10) * 10;
        return `bar-${Math.max(10, Math.min(100, bucket))}`;
    }
    if (slot.hold) return "bar-100";
    return "bar-5";
}

function eventTone(event) {
    if (event.kind === "mode_change") return "mode";
    if (event.kind === "export") {
        return event.transition === "tripped" || event.transition === "aborted" ? "alert" : "export";
    }
    if (event.kind === "command") return event.outcome === "not_applied" ? "alert" : "command";
    if (event.kind === "notification") return "notice";
    return "command";
}

function eventKindWord(event) {
    if (event.kind === "mode_change") return "Mode change";
    if (event.kind === "export") return EXPORT_WORDS[event.transition] ?? "Other export event";
    if (event.kind === "command") return "Command result";
    if (event.kind === "notification") return "Notification";
    return "Other event";
}

function eventSentence(event) {
    if (event.kind === "mode_change") {
        return `${modeWord(event.from)} → ${modeWord(event.to)} · `
            + (REQUESTER_WORDS[event.requester] ?? "requester not recorded");
    }
    if (event.kind === "export") {
        const where = event.inverter ? ` · ${event.inverter}` : "";
        const energy = event.delivered_kwh != null
            ? ` · ${round1(event.delivered_kwh)} kWh delivered` : "";
        return `${EXPORT_WORDS[event.transition] ?? "Other export event"}${where}${energy}`;
    }
    if (event.kind === "command") {
        return `${COMMAND_WORDS[event.command] ?? "Other command"} · ${outcomeWord(event.outcome)}`;
    }
    if (event.kind === "notification") return NOTICE_WORDS[event.theme] ?? "Other notification";
    return "Other event";
}

function exportDetail(event) {
    if (event.transition === "cleanup_verified") {
        return "The battery stopped exporting and the export window is clean.";
    }
    if (event.transition === "tripped") {
        return "The live check stopped the export: the site went over the export limit. "
            + "Cleanup is still owed.";
    }
    if (event.transition === "aborted") return "The export ended before cleanup was verified.";
    return "";
}

function eventDetail(event) {
    if (event.kind === "export") {
        const window_ = event.window_start
            ? `window ${hhmm(event.window_start)}–${hhmm(event.window_end)}` : "";
        const energy = event.delivered_kwh != null
            ? `${round1(event.delivered_kwh)} kWh delivered` : "";
        return [event.inverter, window_, energy].filter(Boolean).join(" · ");
    }
    return eventSentence(event);
}

function axleSentence(axle) {
    const direction = axle.direction === "import" ? "Import" : "Export";
    const outcome = axle.outcome === "delivered"
        ? (axle.direction === "import" ? "Imported" : "Delivered")
        : (AXLE_WORDS[axle.outcome] ?? "Outcome not recorded");
    return `${direction} window ${hhmm(axle.start)}–${hhmm(axle.end)} · ${outcome}`;
}

function axleDetail(axle) {
    const parts = [];
    if (axle.delivered_kwh != null) parts.push(`${round1(axle.delivered_kwh)} kWh`);
    if (axle.price_gbp_per_kwh != null) {
        parts.push(`event rate £${Number(axle.price_gbp_per_kwh).toFixed(2)}/kWh`);
    }
    return parts.join(" · ");
}

function dayStats(payload) {
    return {
        charging: payload.slots.filter(slot => slot.charge_current_a > 0).length,
        exporting: payload.slots.filter(slot => slot.export_kw > 0).length,
        holding: payload.slots.filter(slot => slot.hold).length,
        events: payload.events.length + payload.axle_events.length,
    };
}

function daySentence(payload) {
    const changes = payload.events.filter(event => event.kind === "mode_change");
    let text;
    if (payload.mode === "observe" && changes.length === 0
        && payload.slots.every(slot => slotMode(slot) === "observe")) {
        text = "Observe all day: the plan was computed for every half-hour and nothing was written.";
    } else if (changes.length === 1) {
        text = `${modeWord(changes[0].from)} until ${hhmm(changes[0].at)}, then `
            + `${modeWord(changes[0].to)}.`;
    } else if (changes.length > 1) {
        text = `${modeWord(changes[0].from)} at the start, then `
            + `${changes.map(event => modeWord(event.to)).join(", then ")}.`;
    } else if (payload.slots.every(slot => slotMode(slot) === slotMode(payload.slots[0]))) {
        text = `${modeWord(slotMode(payload.slots[0]))} all day.`;
    } else {
        const known = [...new Set(payload.slots.map(slotMode))]
            .filter(mode => mode !== "unknown");
        if (known.length > 1) {
            text = `${modeWord(known[0])} for part of the day, with `
                + `${known.slice(1).map(modeWord).join(" and ")}.`;
        } else {
            text = `${modeWord(known[0] ?? "unknown")} for part of the day.`;
        }
    }
    if (payload.slots.some(slot => slotMode(slot) === "unknown")) {
        text += " The mode was not recorded for part of the day.";
    }
    if (payload.authority_owner === "integration") text += " The mode comes from the integration.";
    return text;
}

function DayBar({payload, older, newer}) {
    return html`<div class="daybar" role="group" aria-label="Day, newest first">
        <button type="button" disabled=${!payload.day.has_older} onClick=${older}>← Older</button>
        <strong>${payload.day.label}</strong>
        <button type="button" disabled=${!payload.day.has_newer} onClick=${newer}>Newer →</button>
    </div>`;
}

function UntrustedBanner() {
    return html`<p class="banner">Battery level is not trusted, so its figures are hidden.</p>`;
}

/* ------------------------------------------------------------------ */
/* Variant A: the day at a glance, with the rare events up front.      */
/* ------------------------------------------------------------------ */

function signalGroups(payload) {
    const groups = [];
    const byExport = new Map();
    for (const event of payload.events) {
        if (event.kind === "notification") continue;
        if (event.kind === "export") {
            const id = event.export_id ?? event.at;
            let group = byExport.get(id);
            if (!group) {
                group = {kind: "export", key: `export:${id}`, events: [], at: event.at};
                byExport.set(id, group);
                groups.push(group);
            }
            group.events.push(event);
            if (event.at > group.at) group.at = event.at;
            continue;
        }
        groups.push({kind: event.kind, key: `${event.kind}:${event.at}`, at: event.at, event});
    }
    const notices = payload.events.filter(event => event.kind === "notification");
    if (notices.length) {
        groups.push({
            kind: "notifications", key: "notifications",
            at: notices[notices.length - 1].at, events: notices.slice().reverse(),
        });
    }
    for (const axle of payload.axle_events) {
        groups.push({kind: "axle", key: `axle:${axle.start}`, at: axle.start, axle});
    }
    return groups.sort((a, b) => b.at.localeCompare(a.at));
}

function SignalCard({group}) {
    if (group.kind === "mode_change") {
        const event = group.event;
        return html`<li class="a-card tone-mode">
            <div class="a-card-head">
                <span class="a-card-tag">Mode change</span>
                <span class="a-card-time">${hhmm(event.at)}</span>
            </div>
            <h3>${modeWord(event.from)} → ${modeWord(event.to)}</h3>
            <p>${REQUESTER_WORDS[event.requester] ?? "requester not recorded"}</p>
        </li>`;
    }
    if (group.kind === "export") {
        const events = group.events.slice().sort((a, b) => a.at.localeCompare(b.at));
        const first = events[0];
        const last = events[events.length - 1];
        const alert = events.some(event =>
            event.transition === "tripped" || event.transition === "aborted");
        const window = first.window_start
            ? `${hhmm(first.window_start)}–${hhmm(first.window_end)}` : hhmm(first.at);
        return html`<li class=${`a-card tone-${alert ? "alert" : "export"}`}>
            <div class="a-card-head">
                <span class="a-card-tag">Export · ${window}</span>
                <span class="a-card-time">${hhmm(first.at)}</span>
            </div>
            <h3>${alert ? "Stopped" : last.transition === "cleanup_verified"
                ? "Completed" : "In progress"}</h3>
            <ul class="a-seq">
                ${events.map(event => html`<li key=${event.at}>
                    <span>${hhmm(event.at)}</span> ${EXPORT_WORDS[event.transition] ?? "Other export event"}
                </li>`)}
            </ul>
            <p>${last.inverter ? `${last.inverter} · ` : ""}${exportDetail(last)}</p>
        </li>`;
    }
    if (group.kind === "command") {
        const event = group.event;
        return html`<li class="a-card tone-command">
            <div class="a-card-head">
                <span class="a-card-tag">Command result</span>
                <span class="a-card-time">${hhmm(event.at)}</span>
            </div>
            <h3>${COMMAND_WORDS[event.command] ?? "Other command"} · ${outcomeWord(event.outcome)}</h3>
            <p>${OUTCOME_DETAIL[event.outcome] ?? "No result detail recorded."}</p>
        </li>`;
    }
    if (group.kind === "notifications") {
        return html`<li class="a-card tone-notice">
            <div class="a-card-head">
                <span class="a-card-tag">Notifications sent</span>
                <span class="a-card-time">${group.events.length} sent</span>
            </div>
            <ul class="a-notices">
                ${group.events.map(event => html`<li key=${event.at}>
                    ${NOTICE_WORDS[event.theme] ?? "Other notification"} · ${hhmm(event.at)}
                </li>`)}
            </ul>
            <p>Stored as theme and time only.</p>
        </li>`;
    }
    const axle = group.axle;
    return html`<li class="a-card tone-axle">
        <div class="a-card-head">
            <span class="a-card-tag">Axle event</span>
            <span class="a-card-time">${hhmm(axle.start)}</span>
        </div>
        <h3>${axleSentence(axle)}</h3>
        <p>${axleDetail(axle)}</p>
    </li>`;
}

function Ribbon({payload}) {
    const markers = new Set([
        ...payload.events.map(event => slotIndexOf(event.at)),
        ...payload.axle_events.map(axle => slotIndexOf(axle.start)),
    ]);
    return html`<figure class="a-ribbon-figure">
        <div class="a-marks" aria-hidden="true">
            ${payload.slots.map(slot => html`<span key=${slot.start}
                class=${markers.has(slotIndexOf(slot.start)) ? "on" : ""}></span>`)}
        </div>
        <div class="a-ribbon" aria-hidden="true">
            ${payload.slots.map(slot => html`<span key=${slot.start}
                class=${`cell ${askTone(slot)}${slotMode(slot) === "observe" ? " unwritten" : ""}`}></span>`)}
        </div>
        <div class="a-axis" aria-hidden="true">
            <span>00:00</span><span>06:00</span><span>12:00</span><span>18:00</span><span>24:00</span>
        </div>
        <figcaption>Each sliver is one half-hour: charge, export, hold, or no change.
            A dot means something happened. Faded slivers were Observe, so nothing was written.</figcaption>
    </figure>`;
}

function HalfHoursA({payload}) {
    const modeLabels = payload.slots.map((slot, index) => {
        const mode = slotMode(slot);
        return index === 0 || slotMode(payload.slots[index - 1]) !== mode;
    });
    const blocks = [];
    for (let start = 18; start >= 0; start -= 6) {
        const indices = [];
        for (let index = start * 2 + 11; index >= start * 2; index--) indices.push(index);
        blocks.push({start, indices});
    }
    return html`<div class="a-hours-body">
        ${blocks.map(block => html`<section key=${block.start} class="a-block">
            <h3>${pad2(block.start)}:00–${pad2(block.start + 6)}:00</h3>
            <ul class="a-rows">
                ${block.indices.map(index => {
                    const slot = payload.slots[index];
                    const meta = [];
                    if (slotMode(slot) === "observe") meta.push("Nothing written");
                    meta.push(modeWord(slotMode(slot)));
                    if (payload.soc_trusted && slot.planned_soc_pct != null) {
                        meta.push(`Battery ${Math.round(slot.planned_soc_pct)}% → `
                            + `${Math.round(slot.actual_soc_pct)}%`);
                    }
                    return html`<li key=${slot.start} class="a-row">
                        <span class="t">${hhmm(slot.start)}</span>
                        <span class="ask">${askText(slot)}</span>
                        <span class=${`m${modeLabels[index] ? " changed" : ""}`}>
                            ${meta.join(" · ")}</span>
                    </li>`;
                })}
            </ul>
        </section>`)}
    </div>`;
}

function VariantA({payload, older, newer}) {
    const stats = dayStats(payload);
    const groups = signalGroups(payload);
    return html`<section class="activity activity-a">
        <h1>Activity</h1>
        <${DayBar} payload=${payload} older=${older} newer=${newer}/>
        <p class="lede">What the plan asked for each half-hour, and what happened.
            Newest first, paged by day.</p>
        ${payload.soc_trusted ? null : html`<${UntrustedBanner}/>`}
        <div class="a-hero">
            <p class="a-eyebrow">The day in one line</p>
            <p class="a-sentence">${daySentence(payload)}</p>
            <ul class="a-tiles">
                <li><strong>${payload.slots.length}</strong><span>half-hours asked for</span></li>
                <li><strong>${duration(stats.charging)}</strong><span>of charging</span></li>
                <li><strong>${duration(stats.exporting)}</strong><span>of export</span></li>
                <li><strong>${stats.events}</strong><span>other
                    ${stats.events === 1 ? "event" : "events"}</span></li>
            </ul>
            <${Ribbon} payload=${payload}/>
        </div>
        <h2>Worth a look</h2>
        ${payload.unavailable.activity ? html`<p class="banner banner--alert">Unavailable: the
            activity record is missing, so mode changes, export events, command results and
            notifications can't be shown. Axle events come from a separate record.</p>` : null}
        ${groups.length ? html`<ul class="a-signals">
            ${groups.map(group => html`<${SignalCard} key=${group.key} group=${group}/>`)}
        </ul>` : html`<p class="empty">Nothing else recorded on this day.</p>`}
        <details class="a-hours">
            <summary>All ${payload.slots.length} half-hours — what the plan asked for</summary>
            <p class="note">Asked for at the start of the half-hour. This is the plan's intent,
                not a record of what was written.</p>
            ${payload.soc_trusted ? null : html`<${UntrustedBanner}/>`}
            <${HalfHoursA} payload=${payload}/>
        </details>
    </section>`;
}

/* ------------------------------------------------------------------ */
/* Variant B: a dense log, newest first, with kind filters.           */
/* ------------------------------------------------------------------ */

function dayEntries(payload) {
    const entries = [];
    for (const slot of payload.slots) {
        entries.push({type: "slot", at: slot.start, slot, key: `slot:${slot.start}`});
    }
    payload.events.forEach((event, index) => {
        entries.push({type: "event", at: event.at, event, key: `event:${index}:${event.at}`});
    });
    for (const axle of payload.axle_events) {
        entries.push({type: "axle", at: axle.start, axle, key: `axle:${axle.start}`});
    }
    const rank = entry => (entry.type === "slot" ? 2 : entry.type === "axle" ? 1 : 0);
    return entries.sort((a, b) => b.at.localeCompare(a.at) || rank(a) - rank(b));
}

function category(entry) {
    if (entry.type === "slot") return "slot";
    if (entry.type === "axle") return "axle";
    return entry.event.kind;
}

const FILTERS = [
    ["all", "All"],
    ["slot", "Half-hours"],
    ["mode_change", "Mode changes"],
    ["export", "Exports"],
    ["command", "Commands"],
    ["notification", "Notices"],
    ["axle", "Axle"],
];

function EntryRow({entry, payload}) {
    if (entry.type === "slot") {
        const slot = entry.slot;
        const observe = slotMode(slot) === "observe";
        const battery = payload.soc_trusted && slot.planned_soc_pct != null
            ? ` · Battery ${Math.round(slot.planned_soc_pct)}% → `
                + `${Math.round(slot.actual_soc_pct)}%`
            : "";
        return html`<li class="b-row b-row--slot">
            <span class="b-time">${hhmm(slot.start)}</span>
            <span class="b-kind">${observe ? "Nothing written" : "Asked for"}</span>
            <span class="b-main">${askText(slot)}
                <span class="b-mode">${modeWord(slotMode(slot))}</span>${battery}</span>
        </li>`;
    }
    if (entry.type === "axle") {
        return html`<li class="b-row b-row--event tone-axle">
            <span class="b-time">${hhmm(entry.axle.start)}</span>
            <span class="b-kind">Axle event</span>
            <span class="b-main">${axleSentence(entry.axle)} · ${axleDetail(entry.axle)}</span>
        </li>`;
    }
    const event = entry.event;
    return html`<li class=${`b-row b-row--event tone-${eventTone(event)}`}>
        <span class="b-time">${hhmm(event.at)}</span>
        <span class="b-kind">${eventKindWord(event)}</span>
        <span class="b-main">${eventDetail(event)}</span>
    </li>`;
}

function VariantB({payload, older, newer}) {
    const [filter, setFilter] = useState("all");
    const entries = dayEntries(payload);
    const counts = {all: entries.length};
    for (const entry of entries) {
        const key = category(entry);
        counts[key] = (counts[key] ?? 0) + 1;
    }
    const visible = entries.filter(entry => filter === "all" || category(entry) === filter);
    const stats = dayStats(payload);
    return html`<section class="activity activity-b">
        <h1>Activity</h1>
        <${DayBar} payload=${payload} older=${older} newer=${newer}/>
        <p class="lede">Newest first, paged by day. Half-hour rows are what the plan asked for
            at the start of the half-hour; they are not a record of what was written.
            ${payload.slots.length} half-hour asks and ${stats.events}
            other ${stats.events === 1 ? "event" : "events"}.</p>
        ${payload.soc_trusted ? null : html`<${UntrustedBanner}/>`}
        ${payload.unavailable.activity ? html`<p class="banner banner--alert">What happened is
            unavailable: the activity record is missing. Half-hours and Axle events are still
            shown from their own records.</p>` : null}
        <div class="b-filters" role="group" aria-label="Filter by kind">
            ${FILTERS.map(([key, label]) => html`<button key=${key} type="button" class="chip"
                aria-pressed=${filter === key} disabled=${(counts[key] ?? 0) === 0 && key !== "all"}
                onClick=${() => setFilter(key)}>${label}
                <span>${counts[key] ?? 0}</span></button>`)}
        </div>
        <p class="b-count">${visible.length} ${visible.length === 1 ? "entry" : "entries"}
            shown</p>
        <div class="b-head" aria-hidden="true">
            <span>Time</span><span>Kind</span><span>What</span>
        </div>
        <ol class="b-rows">
            ${payload.unavailable.activity && filter !== "slot" && filter !== "axle" ? html`
                <li class="b-row b-row--event tone-alert">
                    <span class="b-time">—</span>
                    <span class="b-kind">What happened</span>
                    <span class="b-main">unavailable</span>
                </li>` : null}
            ${visible.map(entry => html`<${EntryRow} key=${entry.key} entry=${entry}
                payload=${payload}/>`)}
        </ol>
        ${visible.length ? null : html`<p class="empty">
            ${payload.unavailable.activity && filter !== "slot" && filter !== "axle"
                ? "Unavailable on this day." : "No entries of this kind on this day."}</p>`}
    </section>`;
}

/* ------------------------------------------------------------------ */
/* Variant C: an hour-by-hour spine, newest hour first.               */
/* ------------------------------------------------------------------ */

function hourBlocks(payload) {
    const blocks = [];
    for (let hour = 23; hour >= 0; hour--) {
        blocks.push({
            hour,
            slots: payload.slots.slice(hour * 2, hour * 2 + 2),
            events: payload.events.filter(event => hourOf(event.at) === hour),
            axle: payload.axle_events.filter(axle => hourOf(axle.start) === hour),
        });
    }
    return blocks;
}

function SlotDetail({slot, payload}) {
    return html`<div class="c-detail">
        <p><strong>${hhmm(slot.start)} · ${modeWord(slotMode(slot))}</strong></p>
        <p>Asked for at the start of the half-hour: ${askText(slot)}.</p>
        ${slotMode(slot) === "observe"
            ? html`<p>Observe: nothing was written.</p>` : null}
        ${slotMode(slot) === "unknown"
            ? html`<p>The mode for this half-hour was not recorded.</p>` : null}
        ${slot.planned_soc_pct == null ? null : payload.soc_trusted
            ? html`<p>Battery planned ${Math.round(slot.planned_soc_pct)}% · actual
                ${Math.round(slot.actual_soc_pct)}%.</p>`
            : html`<p>Battery level is not trusted, so its figures are hidden.</p>`}
    </div>`;
}

function HourBlock({block, payload, open, setOpen}) {
    const openSlot = block.slots.find(slot => slot.start === open);
    return html`<li class="c-hour">
        <div class="c-hour-head"><span class="c-hour-time">${pad2(block.hour)}:00</span></div>
        <div class="c-hour-body">
            <div class="c-track">
                ${block.slots.map((slot, index) => {
                    const globalIndex = block.hour * 2 + index;
                    const previous = globalIndex > 0 ? payload.slots[globalIndex - 1] : null;
                    const changed = !previous || slotMode(previous) !== slotMode(slot);
                    return html`<button key=${slot.start} type="button"
                        class=${`c-cell tone-${askTone(slot)}`}
                        aria-expanded=${open === slot.start}
                        onClick=${() => setOpen(open === slot.start ? null : slot.start)}>
                        <span class="c-cell-head">
                            <span class="c-time">${hhmm(slot.start)}</span>
                            <span class="c-ask">${askShort(slot)}</span>
                        </span>
                        <span class="c-bar"><span class=${barClass(slot)}></span></span>
                        ${changed ? html`<span class="c-mode">${modeWord(slotMode(slot))}</span>` : null}
                        ${slotMode(slot) === "observe"
                            ? html`<span class="c-written">Nothing written</span>` : null}
                    </button>`;
                })}
            </div>
            ${openSlot ? html`<${SlotDetail} slot=${openSlot} payload=${payload}/>` : null}
            ${block.events.map(event => html`<div key=${event.at}
                class=${`c-event tone-${eventTone(event)}`}>
                <span class="c-event-time">${hhmm(event.at)}</span>
                <div>
                    <strong>${eventKindWord(event)}</strong>
                    <p>${eventDetail(event)}</p>
                </div>
            </div>`)}
            ${block.axle.map(axle => html`<div key=${axle.start} class="c-event tone-axle">
                <span class="c-event-time">${hhmm(axle.start)}</span>
                <div>
                    <strong>Axle event</strong>
                    <p>${axleSentence(axle)} · ${axleDetail(axle)}</p>
                </div>
            </div>`)}
        </div>
    </li>`;
}

function VariantC({payload, older, newer}) {
    const [open, setOpen] = useState(null);
    const blocks = hourBlocks(payload);
    return html`<section class="activity activity-c">
        <h1>Activity</h1>
        <${DayBar} payload=${payload} older=${older} newer=${newer}/>
        <p class="lede">Newest hour first. Each cell is one half-hour: the bar is the charge
            current or export the plan asked for. Open a cell for its detail.</p>
        ${payload.soc_trusted ? null : html`<${UntrustedBanner}/>`}
        ${payload.unavailable.activity ? html`<p class="banner banner--alert">What happened is
            unavailable: the activity record is missing. The half-hour asks and Axle events come
            from their own records.</p>` : null}
        <ul class="c-legend" aria-hidden="true">
            <li class="tone-charge"><span></span>Charge</li>
            <li class="tone-export"><span></span>Export</li>
            <li class="tone-hold"><span></span>Hold</li>
            <li class="tone-none"><span></span>No change</li>
        </ul>
        <ol class="c-spine">
            ${blocks.map(block => html`<${HourBlock} key=${block.hour} block=${block}
                payload=${payload} open=${open} setOpen=${setOpen}/>`)}
        </ol>
    </section>`;
}

/* ------------------------------------------------------------------ */
/* Shell, nav, header and the floating prototype switcher.            */
/* ------------------------------------------------------------------ */

const NAV = [
    ["#/home", "Home"],
    ["#/plan", "Plan"],
    ["#/activity", "Activity"],
    ["#/mode", "Mode"],
    ["#/statistics", "Statistics"],
    ["#/settings", "Settings"],
];

function Switcher({variant, stateName, setVariant, setStateName}) {
    return html`<div class="proto-switcher">
        <span class="proto-badge">prototype</span>
        <button type="button" aria-label="Previous variant"
            onClick=${() => setVariant(current => stepVariant(current, -1))}>←</button>
        <strong>${variant} — ${CONCEPTS[variant]}</strong>
        <button type="button" aria-label="Next variant"
            onClick=${() => setVariant(current => stepVariant(current, 1))}>→</button>
        <label>State
            <select aria-label="Fixture state" value=${stateName}
                onChange=${event => setStateName(event.currentTarget.value)}>
                ${STATES.map(name => html`<option key=${name} value=${name}>
                    ${STATE_LABELS[name] ?? name}</option>`)}
            </select>
        </label>
    </div>`;
}

function stepVariant(current, delta) {
    const index = VARIANTS.indexOf(current);
    return VARIANTS[(index + delta + VARIANTS.length) % VARIANTS.length];
}

function initialVariant() {
    const value = new URLSearchParams(location.search).get("variant");
    return VARIANTS.includes(value) ? value : "A";
}

function initialState() {
    const value = new URLSearchParams(location.search).get("state");
    return STATES.includes(value) ? value : STATES[0];
}

function initialDay() {
    const value = Number(new URLSearchParams(location.search).get("day"));
    return value === 1 ? 1 : 0;
}

function App() {
    const [variant, setVariant] = useState(initialVariant);
    const [stateName, setStateName] = useState(initialState);
    const [dayIndex, setDayIndex] = useState(initialDay);
    useEffect(() => {
        const params = new URLSearchParams(location.search);
        params.set("variant", variant);
        params.set("state", stateName);
        params.set("day", String(dayIndex));
        history.replaceState(null, "", `${location.pathname}?${params.toString()}`);
    }, [variant, stateName, dayIndex]);
    useEffect(() => {
        const onKey = event => {
            if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return;
            if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
            const tag = document.activeElement?.tagName;
            if (tag === "SELECT" || tag === "INPUT" || tag === "TEXTAREA") return;
            event.preventDefault();
            setVariant(current => stepVariant(current, event.key === "ArrowRight" ? 1 : -1));
        };
        addEventListener("keydown", onKey);
        return () => removeEventListener("keydown", onKey);
    }, []);
    const payload = fixture(stateName, dayIndex);
    const authority = payload.authority_owner === "integration"
        ? "the integration" : "the add-on";
    const key = `${stateName}:${dayIndex}`;
    return html`<div class="shell">
        <nav aria-label="Main navigation">
            <strong>ha-spark</strong>
            ${NAV.map(([href, label]) => html`<a key=${href} href=${href}
                aria-current=${label === "Activity" ? "page" : null}
                onClick=${label === "Activity" ? undefined : event => event.preventDefault()}
            >${label}</a>`)}
        </nav>
        <div class="workspace">
            <header aria-live="polite">
                <p>Operating mode: <strong>${modeWord(payload.mode)}</strong></p>
                <p>Authority: ${authority}</p>
                <p>Fallback: not active</p>
            </header>
            <main>
                ${variant === "A" ? html`<${VariantA} key=${key} payload=${payload}
                    older=${() => setDayIndex(dayIndex + 1)}
                    newer=${() => setDayIndex(dayIndex - 1)}/>`
                : variant === "B" ? html`<${VariantB} key=${key} payload=${payload}
                    older=${() => setDayIndex(dayIndex + 1)}
                    newer=${() => setDayIndex(dayIndex - 1)}/>`
                : html`<${VariantC} key=${key} payload=${payload}
                    older=${() => setDayIndex(dayIndex + 1)}
                    newer=${() => setDayIndex(dayIndex - 1)}/>`}
            </main>
        </div>
        <${Switcher} variant=${variant} stateName=${stateName}
            setVariant=${setVariant}
            setStateName=${name => { setStateName(name); setDayIndex(0); }}/>
    </div>`;
}

render(html`<${App} />`, document.getElementById("app"));
