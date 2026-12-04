// Throwaway prototype: three ways to disclose "Why this plan" on the Plan
// screen (0.48.0, #833). No fetch, no build step, no dependency.
import {html, render, useState, useEffect}
    from "../../vendor/htm-3.1.1-preact-standalone.module.js";
import {
    DEFAULT_STATE, DEFAULT_VARIANT, STATE_INFO, VARIANTS, VARIANT_ORDER, fixture,
} from "./fixtures.js";

const SLOT_MS = 30 * 60 * 1000;
const LONDON = "Europe/London";

const clockFormat = new Intl.DateTimeFormat("en-GB", {
    hour: "2-digit", minute: "2-digit", timeZone: LONDON,
});

const fmtClock = iso => (iso == null ? "" : clockFormat.format(new Date(iso)));
const fmtClockMs = ms => clockFormat.format(new Date(ms));
const pct = value => (value == null ? "—" : `${Math.round(value)} %`);
const kwh = value => (value == null ? "—" : `${Number(value).toFixed(2)} kWh`);
const kw = value => (value == null ? "—" : `${Number(value).toFixed(2)} kW`);
const gbp = value => (value == null ? "—" : `£${Number(value).toFixed(2)}`);
const amps = value => (value == null ? "no charge command" : `${Number(value)} A`);
const clockRange = (start, end) => `${fmtClock(start)}–${fmtClock(end)}`;
const lineSpan = line => (line.end ? clockRange(line.start, line.end) : `from ${fmtClock(line.start)}`);

const MODE_WORDS = {
    observe: "Observe",
    protect: "Protect",
    optimise: "Optimise",
    authority_unknown: "Authority unknown, nothing is written",
};

const FALLBACK_WORDS = {
    soc_integrity: "SoC is not trusted",
    addon_liveness: "the add-on is out of touch",
};

const SOURCE_WORDS = {
    legacy: "One inverter, legacy settings",
    native: "Your saved inverter layout",
    "native (preview only)": "Saved layout, display only",
};

const OUTCOMES = {
    applied: {
        label: "Applied and read back",
        body: "Every line was read back from the inverters and matches.",
    },
    computed_only: {
        label: "Computed only",
        body: "The run happened in Observe. Nothing was written to a device.",
    },
    not_applied: {
        label: "Not applied",
        body: "Reason: a device action was refused.",
    },
    combined: {
        label: "Combined with a queued request",
        body: "This request joined one already waiting, so it shares that reply.",
    },
    pending: {
        label: "Still pending",
        body: "The daemon has not replied yet. Check again rather than pressing Replan twice.",
    },
};

const ACTION_WORDS = {charge: "Charge", hold: "Hold", export: "Export", skip: "Skip"};

const OUTCOME_TONE = {
    applied: "applied",
    computed_only: "computed",
    not_applied: "refused",
    combined: "combined",
    pending: "pending",
};

function outcomeCopy(outcome) {
    return OUTCOMES[outcome?.outcome] ?? {
        label: "Unknown outcome",
        body: "The daemon did not say what happened.",
    };
}

function readUrl() {
    const params = new URLSearchParams(location.search);
    const variant = VARIANT_ORDER.includes(params.get("variant"))
        ? params.get("variant") : DEFAULT_VARIANT;
    const stateId = STATE_INFO.some(entry => entry.id === params.get("state"))
        ? params.get("state") : DEFAULT_STATE;
    return {variant, stateId};
}

function replaceUrl(variant, stateId) {
    const params = new URLSearchParams(location.search);
    params.set("variant", variant);
    params.set("state", stateId);
    try {
        history.replaceState(null, "", `${location.pathname}?${params.toString()}${location.hash}`);
    } catch {
        // Opening the file directly can refuse a history write; the view still works.
    }
}

function stepVariant(variant, direction) {
    const index = VARIANT_ORDER.indexOf(variant);
    return VARIANT_ORDER[(index + direction + VARIANT_ORDER.length) % VARIANT_ORDER.length];
}

// ---------------------------------------------------------------- shared bits

function Header({health}) {
    const fallback = health.fallback
        ? `active: ${FALLBACK_WORDS[health.fallback] ?? "another cause"}`
        : "not active";
    return html`<header aria-live="polite">
        <p>Operating mode: <strong>${MODE_WORDS[health.operating_mode] ?? "unknown"}</strong></p>
        <p>Authority: ${health.operating_mode === "authority_unknown" ? "unknown" : "known"}</p>
        <p>Fallback: ${fallback}</p>
        ${health.save_failed ? html`<p>Save failed; writes are blocked</p>` : null}
    </header>`;
}

const NAV = [
    ["home", "Home"],
    ["plan", "Plan"],
    ["activity", "Activity"],
    ["mode", "Mode"],
    ["statistics", "Statistics"],
    ["settings", "Settings"],
];

function Nav() {
    return html`<nav aria-label="Main navigation">
        <strong>ha-spark</strong>
        ${NAV.map(([id, label]) => html`<a key=${id} href=${`#/${id}`}
            aria-current=${id === "plan" ? "page" : null}
            onClick=${event => event.preventDefault()}>${label}</a>`)}
    </nav>`;
}

function Switcher({variant, stateId, setVariant, setStateId}) {
    return html`<div class="proto-switcher" role="group" aria-label="Prototype controls">
        <span class="proto-switcher__tag">prototype</span>
        <button type="button" class="proto-switcher__arrow" aria-label="Previous variant"
            onClick=${() => setVariant(stepVariant(variant, -1))}>←</button>
        <strong class="proto-switcher__label">${variant} — ${VARIANTS[variant].concept}</strong>
        <button type="button" class="proto-switcher__arrow" aria-label="Next variant"
            onClick=${() => setVariant(stepVariant(variant, 1))}>→</button>
        <label class="proto-switcher__state">State
            <select value=${stateId} onChange=${event => setStateId(event.currentTarget.value)}>
                ${STATE_INFO.map(entry => html`<option key=${entry.id} value=${entry.id}
                    selected=${entry.id === stateId}>${entry.label}</option>`)}
            </select>
        </label>
    </div>`;
}

function OutcomeLine({outcome}) {
    const copy = outcomeCopy(outcome);
    return html`<p class=${`why-outcome is-${OUTCOME_TONE[outcome?.outcome] ?? "pending"}`}
        role="status">
        <strong>${copy.label}</strong>
        <span>${copy.body}${outcome?.generated_at
            ? ` Reply at ${fmtClock(outcome.generated_at)}.` : ""}</span>
    </p>`;
}

function OutcomeCard({outcome}) {
    const copy = outcomeCopy(outcome);
    return html`<div class=${`why-outcome-card is-${OUTCOME_TONE[outcome?.outcome] ?? "pending"}`}>
        <strong>${copy.label}</strong>
        <span>${copy.body}</span>
        ${outcome?.generated_at
            ? html`<span class="proto-muted">Reply at ${fmtClock(outcome.generated_at)}</span>` : null}
    </div>`;
}

function LineList({lines, chips = false}) {
    if (chips) {
        return html`<ul class="why-line-chips">${lines.map((line, index) => html`<li key=${index}
            class=${line.kind === "warning" ? "is-warning" : `${line.kind}-line`}>
            ${line.start ? html`<span class="line-time">${lineSpan(line)}</span>` : null}
            <span>${line.text}</span>
        </li>`)}</ul>`;
    }
    return html`<ul class="plan-lines">${lines.map((line, index) => html`<li key=${index}
        class=${line.kind === "warning" ? "plan-warnings" : null}>
        ${line.start ? html`<span class="line-time">${lineSpan(line)} </span>` : null}${line.text}
    </li>`)}</ul>`;
}

// ---------------------------------------------------------------- chart

function SocChart({payload, height = 210, markers = []}) {
    const [box] = useState(() => ({node: null}));
    const [width, setWidth] = useState(0);
    useEffect(() => {
        const node = box.node;
        if (!node) return undefined;
        const measure = () => setWidth(node.clientWidth);
        measure();
        if (typeof ResizeObserver === "undefined") {
            addEventListener("resize", measure);
            return () => removeEventListener("resize", measure);
        }
        const observer = new ResizeObserver(measure);
        observer.observe(node);
        return () => observer.disconnect();
    }, []);

    const slots = payload.slots ?? [];
    if (!slots.length) return null;
    const untrusted = payload.why.soc_trusted === false;
    const {min_soc, target_soc} = payload.headline;
    const W = Math.max(300, width || 360);
    const hasMarkers = markers.length > 0;
    const padL = 42;
    const padR = 12;
    const padT = hasMarkers ? 36 : 18;
    const padB = 42;
    const plotW = W - padL - padR;
    const plotH = height - padT - padB;
    const start = Date.parse(slots[0].start);
    const end = Date.parse(slots[slots.length - 1].start) + SLOT_MS;
    const slotW = plotW / slots.length;
    const xMs = t => padL + ((t - start) / (end - start)) * plotW;
    const y = value => padT + (1 - Math.max(0, Math.min(100, value)) / 100) * plotH;
    const now = Date.parse(payload.now);

    const bands = (payload.lines ?? []).filter(line =>
        ["charge", "hold", "export"].includes(line.kind) && line.start && line.end)
        .map(line => {
            const lo = Math.max(start, Date.parse(line.start));
            const hi = Math.min(end, Date.parse(line.end));
            if (hi <= lo) return null;
            return {kind: line.kind, x: xMs(lo), width: xMs(hi) - xMs(lo)};
        })
        .filter(Boolean);

    const planned = (payload.soc ?? [])
        .map(point => ({t: Date.parse(point.at), pct: point.soc_pct}))
        .filter(point => point.t >= start && point.t <= end);
    const split = planned.findIndex(point => point.t >= now);
    const past = split < 0 ? planned : planned.slice(0, Math.max(split, 1));
    const future = split < 0 ? [] : planned.slice(Math.max(split - 1, 0));
    const points = list => list.map(point => `${xMs(point.t)},${y(point.pct)}`).join(" ");

    const actionRuns = [];
    slots.forEach(slot => {
        const action = slot.actions[0];
        if (!action) return;
        const startMs = Date.parse(slot.start);
        const previous = actionRuns[actionRuns.length - 1];
        if (previous && previous.action === action && previous.end === startMs) {
            previous.end = startMs + SLOT_MS;
        } else {
            actionRuns.push({action, start: startMs, end: startMs + SLOT_MS});
        }
    });
    const tickIndices = slots.map((_, index) => index).filter(index => index % 6 === 0);
    const visibleMarkers = markers
        .map((marker, index) => ({marker, index, t: Date.parse(marker.at)}))
        .filter(entry => entry.t >= start && entry.t <= end);

    return html`<div class="soc-chart" ref=${node => { box.node = node; }}>
        <svg viewBox=${`0 0 ${W} ${height}`} width=${W} height=${height} role="img"
            aria-label="Battery state of charge for today and tonight">
            <text class="chart-axis" x="4" y=${y(100) + 4}>100 %</text>
            <text class="chart-axis" x="4" y=${y(50) + 4}>50 %</text>
            <text class="chart-axis" x="4" y=${y(0) + 4}>0 %</text>
            ${tickIndices.map(index => html`<line key=${index} class="chart-grid"
                x1=${xMs(Date.parse(slots[index].start))} x2=${xMs(Date.parse(slots[index].start))}
                y1=${padT} y2=${padT + plotH}/>`)}
            <line class="chart-grid" x1=${padL} x2=${padL + plotW}
                y1=${y(0)} y2=${y(0)}/>
            ${bands.map((band, index) => html`<rect key=${index}
                class=${`chart-band ${band.kind}`} x=${band.x} y=${padT}
                width=${Math.max(0, band.width)} height=${plotH}/>`)}

            ${min_soc == null ? null : html`<g>
                <line class="soc-floor" x1=${padL} x2=${padL + plotW}
                    y1=${y(min_soc)} y2=${y(min_soc)}/>
                <text class="chart-axis" x=${padL + plotW} y=${y(min_soc) - 4}
                    text-anchor="end">floor ${pct(min_soc)}</text>
            </g>`}
            ${target_soc == null ? null : html`<g>
                <line class="soc-target" x1=${padL} x2=${padL + plotW}
                    y1=${y(target_soc)} y2=${y(target_soc)}/>
                <text class="chart-axis" x=${padL + plotW} y=${y(target_soc) - 4}
                    text-anchor="end">target ${pct(target_soc)}</text>
            </g>`}

            ${untrusted ? html`<g>
                <text class="chart-label" x=${padL + plotW / 2} y=${padT + plotH / 2 - 6}
                    text-anchor="middle">Planned and actual SoC hidden</text>
                <text class="chart-axis" x=${padL + plotW / 2} y=${padT + plotH / 2 + 12}
                    text-anchor="middle">the battery reading is not trusted</text>
            </g>` : html`<g>
                ${past.length > 1 ? html`<polyline class="soc-forecast is-past"
                    points=${points(past)}/>` : null}
                ${future.length > 1 ? html`<polyline class="soc-forecast"
                    points=${points(future)}/>` : null}
                ${(payload.actual ?? []).map(point => html`<circle key=${point.at}
                    class="soc-point" cx=${xMs(Date.parse(point.at))} cy=${y(point.soc_pct)} r="2.6">
                    <title>${fmtClock(point.at)} · ${pct(point.soc_pct)} actual</title>
                </circle>`)}
            </g>`}

            ${actionRuns.map(run => html`<rect key=${`${run.action}-${run.start}`}
                class=${`action ${run.action}`} x=${xMs(run.start)} y=${padT + plotH + 4}
                width=${Math.max(1, xMs(run.end) - xMs(run.start) - 1)} height="8">
                <title>${ACTION_WORDS[run.action] ?? "Plan action"}
                    ${fmtClockMs(run.start)}–${fmtClockMs(run.end)}</title>
            </rect>`)}

            ${visibleMarkers.map(entry => {
                const mx = xMs(entry.t);
                const badgeY = 13 + (entry.index % 2) * 15;
                return html`<g key=${entry.index}>
                    <line class="marker-line" x1=${mx} x2=${mx} y1=${padT} y2=${padT + plotH}/>
                    <circle class="marker-badge" cx=${mx} cy=${badgeY} r="7"/>
                    <text class="marker-number" x=${mx} y=${badgeY + 3.5}>${entry.index + 1}</text>
                </g>`;
            })}

            <line class="now-marker" x1=${xMs(now)} x2=${xMs(now)} y1=${padT} y2=${padT + plotH}/>
            <text class="chart-axis" x=${xMs(now)} y=${padT + plotH + 32}
                text-anchor="middle">now</text>
            ${tickIndices.map(index => {
                const t = Date.parse(slots[index].start);
                if (Math.abs(t - now) < SLOT_MS * 1.5) return null;
                return html`<text key=${`t-${index}`} class="chart-axis"
                    x=${xMs(t)} y=${padT + plotH + 30}
                    text-anchor="middle">${fmtClock(slots[index].start)}</text>`;
            })}
        </svg>
    </div>`;
}

function ChartLegend({untrusted}) {
    if (untrusted) {
        return html`<p class="why-hidden">Battery figures are hidden until a trusted reading arrives.</p>`;
    }
    return html`<ul class="chart-legend">
        <li><span class="swatch line"></span>Planned SoC</li>
        <li><span class="swatch dot"></span>Actual SoC</li>
        <li><span class="swatch floor"></span>Floor</li>
        <li><span class="swatch target"></span>Target</li>
    </ul>`;
}

// ---------------------------------------------------------------- why rows

const row = (label, value, why = null, socDerived = false) =>
    (value == null ? null : {label, value, why, socDerived});

function buildSections(why, costs) {
    const untrusted = why.soc_trusted === false;
    const clean = rows => rows.filter(Boolean);
    const section = (id, cat, title, rows, extra = {}) => {
        const all = clean(rows);
        const kept = untrusted ? all.filter(entry => !entry.socDerived) : all;
        const hiddenNote = untrusted && kept.length !== all.length
            ? "Hidden while the battery reading is not trusted." : null;
        return {id, cat, title, rows: kept, hiddenNote, note: null, ...extra};
    };

    const sections = [];

    sections.push(section("limits", "limits", "Limits in force", [
        row("Limits used", SOURCE_WORDS[why.limits_source] ?? "Limits in use", why.limits_reason),
        row("Charge", `${kw(why.effective.charge_kw)} DC`, why.hardware_limit_reason),
        row("Discharge", kw(why.effective.discharge_kw)),
        row("Import", kw(why.effective.import_kw)),
        row("Site export", kw(why.effective.site_export_kw)),
        ...why.inverters.map(inverter => row(inverter.id,
            `${amps(inverter.charge_a)} charge · ${amps(inverter.discharge_a)} discharge`)),
    ]));

    const energy = section("energy", "energy", "Energy and timing", [
        row("Charge to", why.charge.target_soc == null ? null : pct(why.charge.target_soc),
            why.reserve_reason, true),
        row("Charge needed", why.charge.required_kwh == null ? null : kwh(why.charge.required_kwh),
            null, true),
        row("Charge window", clockRange(why.charge.window_start, why.charge.window_end)),
        row("Drain before the window", kwh(why.pre_window_drain_kwh)),
        row("EV dispatch energy",
            why.dispatch_ev_kwh == null ? "None planned" : kwh(why.dispatch_ev_kwh)),
    ]);
    if (untrusted) {
        energy.hiddenNote = "The charge target and amount are hidden while the battery reading is not trusted.";
    }
    sections.push(energy);

    const risk = section("risk", "energy", "Risk and reserve", [
        why.reserve ? row(why.reserve.label, why.reserve.value, why.reserve.reason, true) : null,
        why.run_out ? row("Battery runs out",
            `${fmtClock(why.run_out.at)}, ${why.run_out.when} the cheap window`, null, true) : null,
        why.shortfall ? row("Shortfall",
            `${kwh(why.shortfall.kwh)}, ${why.shortfall.when} the cheap window`, null, true) : null,
    ]);
    if (untrusted && risk.rows.length === 0) {
        risk.hiddenNote = "Hidden while the battery reading is not trusted.";
    }
    sections.push(risk);

    if (why.export) {
        sections.push(section("export", "energy", "Paid export", [
            why.export.soc_needed_pct == null ? null : row("SoC needed at the event",
                `${pct(why.export.soc_needed_pct)} at ${fmtClock(why.export.soc_needed_at)}`,
                why.export.funding, true),
            ...why.export.skips.map(skip => row(`Skipped at ${fmtClock(skip.at)}`,
                "Yes", skip.reason, true)),
        ]));
    }

    if (why.preview) {
        const preview = why.preview;
        sections.push({
            id: "preview", cat: "limits", title: "Display-only preview",
            rows: clean([
                row("Preview limits", SOURCE_WORDS[preview.limits_source] ?? "Preview only",
                    preview.reason),
                row("Charge", `${kw(preview.charge_kw)} DC`),
                row("Discharge", kw(preview.discharge_kw)),
                row("Import", kw(preview.import_kw)),
                row("Site export", kw(preview.site_export_kw)),
                row("Preview target", pct(preview.target_soc)),
            ]),
            hiddenNote: null,
            note: "Shown for comparison. It is not sent to any inverter.",
        });
    }

    if (costs && (!untrusted || costs.planned != null)) {
        sections.push({
            id: "money", cat: "money", title: "Forecast for this plan",
            rows: clean([
                row("This plan", costs.planned == null ? null : gbp(costs.planned)),
                row("Without the battery", costs.baseline == null ? null : gbp(costs.baseline),
                    "For comparison only: the same house with no battery."),
                row("Paid export included",
                    costs.export_revenue == null ? null : gbp(costs.export_revenue)),
            ]),
            hiddenNote: null,
            note: "A forecast for this plan, not a record of past bills.",
        });
    } else if (untrusted) {
        sections.push({
            id: "money", cat: "money", title: "Forecast for this plan", rows: [],
            note: null, hiddenNote: "Hidden while the battery reading is not trusted.",
        });
    }

    return sections;
}

// ---------------------------------------------------------------- variant A

function VariantA({data}) {
    const {payload} = data;
    const {headline, costs, why, lines} = payload;
    const untrusted = why.soc_trusted === false;
    const gallery = payload.replanOutcomes;
    const sections = buildSections(why, costs).filter(entry => entry.id !== "money");
    return html`<section class="proto-screen">
        <div class="proto-plan-head">
            <div>
                <h1>Plan</h1>
                <p class="proto-muted">Computed at ${fmtClock(payload.generated_at)} ·
                    ${" "}${MODE_WORDS[data.health.operating_mode]}</p>
            </div>
            <div class="proto-replan">
                <button type="button">Replan</button>
                ${gallery ? html`<p class="proto-muted">Five possible replies are listed below.</p>`
                    : html`<${OutcomeLine} outcome=${payload.replan}/>`}
            </div>
        </div>

        ${gallery ? html`<section class="why-gallery" aria-label="The five replan outcomes">
            <p class="proto-eyebrow">What Replan can say</p>
            <div class="why-gallery__stack">
                ${gallery.map(outcome => html`<${OutcomeCard} key=${outcome.outcome}
                    outcome=${outcome}/>`)}
            </div>
        </section>` : null}

        <section class="why-hero" aria-labelledby="a-why">
            <p class="proto-eyebrow">Why this plan</p>
            <h2 id="a-why" class="why-hero__answer">${why.summary}</h2>
            <ul class="why-hero__vitals">
                <li><span>Battery now</span><strong>${untrusted ? "Not trusted" : pct(headline.soc_now)}</strong></li>
                <li><span>Charge needed</span><strong>${untrusted ? "Hidden" : kwh(headline.required_kwh)}</strong></li>
                <li><span>Forecast</span><strong>${costs?.planned == null ? "Hidden" : gbp(costs.planned)}</strong></li>
            </ul>
            <p class="why-hero__note">${untrusted
                ? `SoC-derived figures are hidden: ${why.soc_reason}.`
                : `Target ${pct(headline.target_soc)} by ${fmtClock(why.charge.window_end)}, charging from ${fmtClock(why.charge.window_start)}.
                    Floor ${pct(headline.min_soc)} · capacity ${kwh(headline.capacity_kwh)}.`}</p>
        </section>

        <section class="why-context">
            <h2>Today and tonight</h2>
            <${SocChart} payload=${payload} height=${220}/>
            <${ChartLegend} untrusted=${untrusted}/>
        </section>

        <section class="why-costs-card" aria-labelledby="a-costs">
            <h2 id="a-costs">Forecast for this plan</h2>
            ${costs?.planned == null
                ? html`<p class="why-hidden">Hidden while the battery reading is not trusted.</p>`
                : html`<p class="why-costs-card__figure">${gbp(costs.planned)}</p>
                    <p class="why-costs-card__compare">${gbp(costs.baseline)} if the house had no
                        battery — for comparison.</p>
                    ${costs.export_revenue
                        ? html`<p class="proto-note">Includes ${gbp(costs.export_revenue)} from paid export.</p>`
                        : null}
                    <p class="proto-note">A forecast for this plan, not a record of past bills.</p>`}
        </section>

        <details class="why-disclosure">
            <summary>Show the reasons behind this plan (${sections.length} parts)</summary>
            <div class="why-disclosure__body">
                ${sections.map(section => html`<section class="why-group" key=${section.id}>
                    <h3>${section.title}</h3>
                    ${section.rows.length ? html`<dl class="why-rows">
                        ${section.rows.map(entry => html`<div class="why-row" key=${entry.label}>
                            <dt>${entry.label}</dt>
                            <dd>${entry.value}${entry.why
                                ? html`<span class="why-reason">${entry.why}</span>` : null}</dd>
                        </div>`)}
                    </dl>` : null}
                    ${section.note ? html`<p class="proto-note">${section.note}</p>` : null}
                    ${section.hiddenNote ? html`<p class="why-hidden">${section.hiddenNote}</p>` : null}
                </section>`)}
            </div>
        </details>

        <section class="why-lines">
            <h2>What the plan will do</h2>
            <${LineList} lines=${lines}/>
        </section>
    </section>`;
}

// ---------------------------------------------------------------- variant B

function VariantB({data}) {
    const {payload} = data;
    const {headline, costs, why, lines} = payload;
    const untrusted = why.soc_trusted === false;
    const gallery = payload.replanOutcomes;
    const markers = why.markers ?? [];
    const [selected, setSelected] = useState(0);
    const active = markers[Math.min(selected, Math.max(markers.length - 1, 0))];
    const stripSections = buildSections(why, costs)
        .filter(entry => entry.id === "limits" || entry.id === "preview");
    return html`<section class="proto-screen">
        <div class="proto-plan-head">
            <div>
                <h1>Plan</h1>
                <p class="proto-muted">Computed at ${fmtClock(payload.generated_at)} ·
                    ${" "}${MODE_WORDS[data.health.operating_mode]}</p>
            </div>
            <div class="proto-replan">
                <button type="button">Replan</button>
                ${gallery ? null : html`<${OutcomeLine} outcome=${payload.replan}/>`}
            </div>
        </div>

        ${gallery ? html`<section class="why-outcome-strip" aria-label="The five replan outcomes">
            <p class="proto-eyebrow">Replan can say five things</p>
            <ul>${gallery.map(outcome => html`<li key=${outcome.outcome}
                class=${`why-outcome-chip is-${OUTCOME_TONE[outcome.outcome]}`}>
                <strong>${outcomeCopy(outcome).label}</strong>
                <span>${outcomeCopy(outcome).body}</span>
            </li>`)}</ul>
        </section>` : null}

        <section class="why-timeline" aria-labelledby="b-why">
            <p class="proto-eyebrow">Why this plan, on the clock</p>
            <h2 id="b-why">The plan from now to tomorrow morning</h2>
            <ul class="why-facts-inline">
                <li><span>Battery now</span><strong>${untrusted ? "Not trusted" : pct(headline.soc_now)}</strong></li>
                <li><span>Target</span><strong>${untrusted ? "Hidden" : pct(headline.target_soc)}</strong></li>
                <li><span>Charge</span><strong>${untrusted ? "Hidden" : kwh(headline.required_kwh)}</strong></li>
                <li><span>Floor</span><strong>${pct(headline.min_soc)}</strong></li>
            </ul>
            <${SocChart} payload=${payload} height=${300} markers=${markers}/>
            <${ChartLegend} untrusted=${untrusted}/>
            <ol class="why-marker-list" aria-label="Explanations on the chart">
                ${markers.map((marker, index) => html`<li key=${index}>
                    <button type="button" aria-pressed=${index === selected}
                        onClick=${() => setSelected(index)}>
                        <span class="marker-num">${index + 1}</span>${marker.short}
                    </button>
                </li>`)}
            </ol>
            ${active ? html`<div class="why-marker-detail" aria-live="polite">
                <p class="proto-muted">${fmtClock(active.at)}</p>
                <h3>${active.title}</h3>
                <p>${active.body}</p>
                ${active.facts?.length ? html`<dl class="why-rows">
                    ${active.facts.map(([label, value]) => html`<div class="why-row" key=${label}>
                        <dt>${label}</dt><dd>${value}</dd>
                    </div>`)}
                </dl>` : null}
            </div>` : null}
        </section>

        <section class="why-limits-strip" aria-label="Limits behind the plan">
            ${stripSections.map(section => html`<section key=${section.id}>
                <h3>${section.title}</h3>
                ${section.rows.length ? html`<dl class="why-rows">
                    ${section.rows.map(entry => html`<div class="why-row" key=${entry.label}>
                        <dt>${entry.label}</dt>
                        <dd>${entry.value}${entry.why
                            ? html`<span class="why-reason">${entry.why}</span>` : null}</dd>
                    </div>`)}
                </dl>` : null}
                ${section.note ? html`<p class="proto-note">${section.note}</p>` : null}
                ${section.hiddenNote ? html`<p class="why-hidden">${section.hiddenNote}</p>` : null}
            </section>`)}
        </section>

        <p class="why-cost-footer"><strong>Forecast for this plan:</strong>${" "}
            ${costs?.planned == null ? "hidden while the battery reading is not trusted"
                : `${gbp(costs.planned)} · without the battery ${gbp(costs.baseline)} for comparison`}.</p>

        <section class="why-lines">
            <h2>On the clock</h2>
            <${LineList} lines=${lines} chips=${true}/>
        </section>
    </section>`;
}

// ---------------------------------------------------------------- variant C

function VariantC({data}) {
    const {payload} = data;
    const {headline, costs, why, lines} = payload;
    const untrusted = why.soc_trusted === false;
    const gallery = payload.replanOutcomes;
    const [filter, setFilter] = useState("all");
    const sections = buildSections(why, costs);
    const shown = sections.filter(entry => filter === "all" || entry.cat === filter);
    const filters = [["all", "All"], ["limits", "Limits"], ["energy", "Energy and risk"],
        ["money", "Money"]];
    return html`<section class="proto-screen">
        <div class="proto-plan-head">
            <div>
                <h1>Plan</h1>
                <p class="proto-muted">Computed at ${fmtClock(payload.generated_at)} ·
                    ${" "}${MODE_WORDS[data.health.operating_mode]}</p>
            </div>
            <div class="ledger-statusbar">
                ${gallery
                    ? html`<p class="proto-muted">Five possible replies are in the ledger below.</p>`
                    : html`<${OutcomeLine} outcome=${payload.replan}/>`}
                <button type="button">Replan</button>
            </div>
        </div>

        <div class="ledger-layout">
            <aside class="ledger-aside">
                <h2>Today and tonight</h2>
                <${SocChart} payload=${payload} height=${180}/>
                <${ChartLegend} untrusted=${untrusted}/>
                <ul class="why-facts-inline">
                    <li><span>Battery now</span><strong>${untrusted ? "Not trusted" : pct(headline.soc_now)}</strong></li>
                    <li><span>Floor</span><strong>${pct(headline.min_soc)}</strong></li>
                    <li><span>Capacity</span><strong>${kwh(headline.capacity_kwh)}</strong></li>
                </ul>
                <h2>What the plan will do</h2>
                <ol class="ledger-lines">${lines.map((line, index) => html`<li key=${index}
                    class=${line.kind === "warning" ? "is-warning" : null}>
                    ${line.start ? html`<span class="line-time">${lineSpan(line)}</span>` : null}
                    <span>${line.text}</span>
                </li>`)}</ol>
            </aside>

            <div class="ledger-main">
                <p class="proto-eyebrow">Why this plan</p>
                <h2>Decision ledger</h2>
                ${untrusted ? html`<p class="why-banner">The battery reading is not trusted, so
                    every SoC-derived figure below is hidden.</p>` : null}
                <div class="ledger-filters" role="group" aria-label="Filter the ledger">
                    ${filters.map(([id, label]) => html`<button key=${id} type="button"
                        aria-pressed=${filter === id} onClick=${() => setFilter(id)}>${label}</button>`)}
                </div>

                ${gallery && filter === "all" ? html`<section class="ledger-group">
                    <h3>Replan outcomes</h3>
                    <dl>${gallery.map(outcome => html`<div class="ledger-row" key=${outcome.outcome}>
                        <dt>${outcomeCopy(outcome).label}</dt>
                        <dd>${outcomeCopy(outcome).body}${outcome.generated_at
                            ? html`<span class="ledger-why">Reply at ${fmtClock(outcome.generated_at)}</span>` : null}</dd>
                    </div>`)}</dl>
                </section>` : null}

                ${shown.map(section => html`<section class="ledger-group" key=${section.id}>
                    <h3>${section.title}</h3>
                    ${section.rows.length ? html`<dl>
                        ${section.rows.map(entry => html`<div class="ledger-row" key=${entry.label}>
                            <dt>${entry.label}</dt>
                            <dd>${entry.value}${entry.why
                                ? html`<span class="ledger-why"><b>Why</b> ${entry.why}</span>` : null}</dd>
                        </div>`)}
                    </dl>` : null}
                    ${section.note ? html`<p class="proto-note">${section.note}</p>` : null}
                    ${section.hiddenNote ? html`<p class="why-hidden">${section.hiddenNote}</p>` : null}
                </section>`)}
            </div>
        </div>
    </section>`;
}

// ---------------------------------------------------------------- app

const VARIANT_COMPONENTS = {A: VariantA, B: VariantB, C: VariantC};

function App() {
    const [variant, setVariant] = useState(() => readUrl().variant);
    const [stateId, setStateId] = useState(() => readUrl().stateId);
    useEffect(() => replaceUrl(variant, stateId), [variant, stateId]);
    useEffect(() => {
        const onKey = event => {
            const tag = event.target?.tagName;
            if (["INPUT", "SELECT", "TEXTAREA"].includes(tag)) return;
            if (event.key === "ArrowLeft") setVariant(current => stepVariant(current, -1));
            if (event.key === "ArrowRight") setVariant(current => stepVariant(current, 1));
        };
        addEventListener("keydown", onKey);
        return () => removeEventListener("keydown", onKey);
    }, []);
    const data = fixture(stateId);
    const Variant = VARIANT_COMPONENTS[variant];
    return html`<div class="shell">
        <${Nav}/>
        <div class="workspace">
            <${Header} health=${data.health}/>
            <main>
                <${Variant} key=${`${variant}-${stateId}`} data=${data}/>
            </main>
        </div>
        <${Switcher} variant=${variant} stateId=${stateId}
            setVariant=${setVariant} setStateId=${setStateId}/>
    </div>`;
}

render(html`<${App}/>`, document.getElementById("app"));
