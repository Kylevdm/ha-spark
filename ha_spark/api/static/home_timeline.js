// Home's energy timeline (#1081): the plan's charge, hold and export blocks from now to
// midnight. Read-only, from the slots of GET api/plan, and only on a wide screen.
import {html, useEffect, useState}
    from "./vendor/htm-3.1.1-preact-standalone.module.js";

const WIDE = "(width >= 900px)";
const HOUR = 3600000;
const LANES = [["charge", "Charge"], ["hold", "Hold"], ["export", "Export"]];

export const TIMELINE_TEXT = {
    heading: "Energy timeline",
    loading: "Loading timeline…",
    unavailable: "Timeline unavailable",
    none: "No charge, hold or export from now to midnight.",
    holdsOnly: "Only holds are shown while SoC is not trusted.",
    ends: time => `The plan ends at ${time}.`,
    link: "See the whole day",
};

const offset = start => /(?:Z|[+-]\d\d:\d\d)$/.exec(start)?.[0] ?? "Z";

// The wall clock of `start`'s own offset at another instant.
function wallTime(ms, start) {
    const shift = Date.parse(`1970-01-01T00:00:00${offset(start)}`);
    return new Date(ms - shift).toISOString().slice(11, 16);
}

// The API has resolved each slot's start on the household clock, so its calendar day and
// offset are the household's: no other time zone is needed, and a clock change is right.
// Null when the plan has nothing to say about now.
export function restOfDay(timeline, now) {
    const length = timeline.slot_minutes * 60000;
    const slots = timeline.slots.map(slot => {
        const at = Date.parse(slot.start);
        return {at, end: at + length, start: slot.start, actions: slot.actions};
    });
    const first = Math.max(0, slots.findLastIndex(slot => slot.at <= now));
    if (!slots.length || now >= slots.at(-1).end) return null;
    const from = Math.max(now, slots[first].at);
    const day = slots[first].start.slice(0, 10);
    const rest = slots.slice(first).filter(slot => slot.start.startsWith(day));
    const last = rest.at(-1);
    const midnight = Date.parse(`${day}T00:00:00${offset(last.start)}`) + 24 * HOUR;
    const end = Math.min(last.end, midnight);
    const label = ms => ms === midnight ? "midnight"
        : slots.find(slot => slot.at === ms)?.start.slice(11, 16) ?? wallTime(ms, last.start);
    const blocks = {};
    for (const [action] of LANES) {
        blocks[action] = [];
        for (const slot of rest) {
            if (!slot.actions.includes(action)) continue;
            const until = Math.min(slot.end, midnight);
            const open = blocks[action].at(-1);
            if (open?.until === slot.at) open.until = until;
            else blocks[action].push({from: Math.max(slot.at, from), until});
        }
        for (const block of blocks[action]) {
            block.words = `${block.from === from ? "now" : label(block.from)} to ${
                label(block.until)}`;
        }
    }
    const hours = rest.filter(slot => slot.at > from && slot.start.slice(14, 16) === "00")
        .map(slot => ({at: slot.at, label: slot.start.slice(11, 16)}));
    return {from, midnight, blocks, hours, nowLabel: wallTime(from, slots[first].start),
            endsAt: end < midnight ? label(end) : null, end};
}

function Chart({day, lanes}) {
    const span = day.midnight - day.from;
    const share = ms => (ms - day.from) / span * 100;
    const left = span / HOUR;
    const step = left > 12 ? 6 : left > 6 ? 3 : left > 3 ? 2 : 1;
    // Leave room for the words at both ends.
    const ticks = day.hours.filter(({at, label}) => Number(label.slice(0, 2)) % step === 0
        && share(at) > 24 && share(at) < 84);
    const bottom = lanes.length * 44 + 22;
    // Percentages, not a viewBox: the words keep their size at every width.
    return html`<svg class="home-timeline-chart" width="100%" height=${bottom + 18} aria-hidden="true">
        ${ticks.map(({at, label}) => html`<g key=${at}>
            <line class="slot-grid" x1=${`${share(at)}%`} x2=${`${share(at)}%`} y1="18" y2=${bottom}/>
            <text class="axis-label" x=${`${share(at)}%`} y=${bottom + 14} text-anchor="middle">${label}</text>
        </g>`)}
        <line class="slot-grid" x1="100%" x2="100%" y1="18" y2=${bottom}/>
        <text class="axis-label" x="100%" y=${bottom + 14} text-anchor="end">midnight</text>
        ${lanes.map(([action, word], row) => html`<g key=${action}>
            <text class="lane-label" x="8" y=${34 + row * 44}>${word}</text>
            <line class="lane-rule" x1="0" x2=${`${share(day.end)}%`}
                y1=${58 + row * 44} y2=${58 + row * 44}/>
            ${day.blocks[action].map(block => html`<rect key=${block.from}
                class=${`action ${action}`} x=${`${share(block.from)}%`} y=${40 + row * 44}
                width=${`${share(block.until) - share(block.from)}%`} height="18"/>`)}
        </g>`)}
        <line class="now-marker" x1="1" x2="1" y1="18" y2=${bottom}/>
        <text class="now-label" x="0" y="12">Now ${day.nowLabel}</text>
    </svg>`;
}

// `state` is the word for a plan that isn't running: "Not applied" or "Paused".
export function EnergyTimeline({generatedAt, trusted, now, state, greyed, reloadCount}) {
    const [wide, setWide] = useState(() => matchMedia(WIDE).matches);
    const [read, setRead] = useState(null);
    // The server masks a plan by the SoC's trust, so a change of trust is another reading.
    const key = `${generatedAt} ${trusted} ${reloadCount}`;

    useEffect(() => {
        const media = matchMedia(WIDE);
        const update = () => setWide(media.matches);
        media.addEventListener("change", update);
        return () => media.removeEventListener("change", update);
    }, []);

    useEffect(() => {
        if (!wide || read?.key === key) return;
        let active = true;
        async function load() {
            let timeline = null;
            let ok = false;
            try {
                const response = await fetch("api/plan", {cache: "no-store"});
                if (!response.ok) throw new Error("plan unavailable");
                const result = await response.json();
                // Another plan's blocks would contradict the rows beside them.
                ok = Date.parse(result.generated_at) === Date.parse(generatedAt);
                timeline = result.timeline;
            } catch {
                ok = false;
            }
            if (active) setRead({key, ok, timeline});
        }
        void load();
        return () => { active = false; };
    }, [wide, key]);

    if (!wide) return null;
    const current = read?.key === key ? read : null;
    const day = current?.ok && current.timeline?.slots?.length
        ? restOfDay(current.timeline, now.getTime()) : null;
    if (current?.ok && day == null) return null;
    // Without a trusted SoC the server leaves out charge and export: an empty lane for them
    // would say that none is planned.
    const lanes = trusted ? LANES : LANES.filter(([action]) => action === "hold");
    const blocks = day == null ? [] : lanes.flatMap(([action, word]) =>
        day.blocks[action].map(block => ({...block, action, word})))
        .sort((one, other) => one.from - other.from);
    return html`<section class=${greyed ? "home-timeline is-greyed" : "home-timeline"}
            aria-labelledby="home-timeline-heading">
        <h2 id="home-timeline-heading">${TIMELINE_TEXT.heading}
            ${state == null ? null : html` <span class="home-chip">${state}</span>`}</h2>
        ${current == null ? html`<p>${TIMELINE_TEXT.loading}</p>`
            : day == null ? html`<p>${TIMELINE_TEXT.unavailable}</p>` : html`
                <${Chart} day=${day} lanes=${lanes}/>
                ${blocks.length > 0 ? html`<ul class="home-blocks">${blocks.map(block => html`<li
                    key=${`${block.action} ${block.from}`}>${block.word}: ${block.words}</li>`)}</ul>`
                    : trusted ? html`<p>${TIMELINE_TEXT.none}</p>` : null}
                ${trusted ? null : html`<p>${TIMELINE_TEXT.holdsOnly}</p>`}
                ${day.endsAt == null ? null : html`<p>${TIMELINE_TEXT.ends(day.endsAt)}</p>`}`}
        <a href="#/plan">${TIMELINE_TEXT.link}</a>
    </section>`;
}
