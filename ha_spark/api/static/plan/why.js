// "Why this plan": one payload, three views. The plan supplies every
// explanatory sentence; this module only holds short labels and chart geometry.
import {html, useEffect, useRef, useState}
    from "../vendor/htm-3.1.1-preact-standalone.module.js";
import {number} from "./axis.js";

const LIMITS_SOURCE_WORDS = {
    legacy: "Legacy settings",
    native: "Native limits",
    preview: "Native preview",
    other: "Other limits source",
};

export function limitsSourceWords(code) {
    return Object.hasOwn(LIMITS_SOURCE_WORDS, code)
        ? LIMITS_SOURCE_WORDS[code] : LIMITS_SOURCE_WORDS.other;
}

// Short row and marker labels. A code is never echoed; unknown codes use "other".
export const REASON_LABELS = {
    effective_limits: "Limits in force",
    inverter_allocations: "Charge allocation",
    limits_reason: "Charging limit",
    hardware_limit_reason: "Hardware limit",
    reserve_limit_reason: "Reserve limit",
    reserve_advisory: "Reserve",
    limits_preview: "Native preview",
    preview_limits: "Preview limits",
    preview_allocation: "Preview allocation",
    preview_target: "Preview target",
    preview_reason: "Preview note",
    charge_target: "Charge target",
    export_funding: "Export funding",
    export_soc_needed: "Export SoC needed",
    export_skips: "Paid slot skipped",
    pre_window_drain_kwh: "Drain before charging",
    shortfall_before_window: "Shortfall before window",
    shortfall_after_window: "Shortfall after window",
    dispatch_ev_kwh: "EV dispatch energy",
    soc_masked: "SoC not trusted",
    other: "Other reason",
};

export function reasonLabel(code) {
    return Object.hasOwn(REASON_LABELS, code) ? REASON_LABELS[code] : REASON_LABELS.other;
}

export const WHY_VIEWS = ["answer", "timeline", "ledger"];
export const VIEW_LABELS = {answer: "Answer", timeline: "Timeline", ledger: "Ledger"};
export const ACTION_LABELS = {charge: "Charge", hold: "Hold", export: "Export", skip: "Skip"};

const ACTION_ORDER = ["charge", "hold", "export", "skip"];
const SLOT_MINUTES = 30;

const gbp = value => `£${number(value, 2)}`;

function clockLabel(instant) {
    if (instant == null) return "";
    const date = new Date(instant);
    return new Intl.DateTimeFormat("en-GB", {
        hour: "2-digit", minute: "2-digit", timeZoneName: "short",
    }).format(date);
}

function usePhone() {
    const query = "(width < 48rem)";
    const read = () => typeof window !== "undefined" && window.matchMedia(query).matches;
    const [phone, setPhone] = useState(read);
    useEffect(() => {
        const media = window.matchMedia(query);
        const update = () => setPhone(media.matches);
        update();
        media.addEventListener("change", update);
        return () => media.removeEventListener("change", update);
    }, []);
    return phone;
}

function useMeasuredWidth(ref) {
    const [width, setWidth] = useState(0);
    useEffect(() => {
        const node = ref.current;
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
    return width;
}

function WhyChart({timeline, annotations = [], selected = null, select = null, startAtNow = false}) {
    const box = useRef(null);
    const measured = useMeasuredWidth(box);
    const phone = usePhone();
    const slots = timeline.slots ?? [];
    if (!slots.length) return null;
    const slotMs = (timeline.slot_minutes ?? SLOT_MINUTES) * 60000;
    const horizon = Date.parse(timeline.horizon_start);
    const now = Date.parse(timeline.now);
    const currentHalfHour = Math.floor(now / slotMs) * slotMs;
    const first = startAtNow && phone ? Math.max(horizon, currentHalfHour) : horizon;
    const end = Date.parse(slots[slots.length - 1].start) + slotMs;
    const width = Math.max(phone ? 300 : 560, measured || (phone ? 320 : 760));
    const height = 238;
    const left = 42;
    const right = width - 8;
    const top = 24;
    const plotBottom = 154;
    const xMs = ms => left + (ms - first) / (end - first) * (right - left);
    const x = at => xMs(Date.parse(at));
    const y = value => top + (1 - Math.max(0, Math.min(100, value)) / 100) * (plotBottom - top);
    const {min_soc, target_soc} = timeline.headline;
    const trusted = timeline.why?.soc_trusted !== false;
    const points = (timeline.soc ?? [])
        .map(point => ({at: Date.parse(point.at), pct: point.soc_pct}))
        .filter(point => point.at >= first && point.at <= end);
    const ticks = slots.map(slot => Date.parse(slot.start))
        .filter(at => at >= first && at < end);
    const runs = [];
    for (const slot of slots) {
        const start = Date.parse(slot.start);
        const lo = Math.max(start, first);
        const hi = start + slotMs;
        if (hi <= lo || hi > end) continue;
        for (const action of slot.actions ?? []) {
            const previous = runs[runs.length - 1];
            if (previous && previous.action === action && previous.end === start) {
                previous.end = hi;
            } else {
                runs.push({action, start: lo, end: hi});
            }
        }
    }
    const rowY = action => 168 + ACTION_ORDER.indexOf(action) * 14;
    return html`<div class="why-chart" ref=${box}>
        <svg viewBox=${`0 0 ${width} ${height}`} width=${width} height=${height}
             role="img" aria-label="Battery charge plan on the household clock">
            ${[0, 50, 100].map(value => html`<g key=${value}>
                <text class="chart-axis" data-why-label x="4" y=${y(value) + 4}>${value}%</text>
                <line class="chart-grid" x1=${left} x2=${right} y1=${y(value)} y2=${y(value)}/>
            </g>`)}
            ${ticks.map(at => html`<line key=${at} class="chart-grid"
                x1=${xMs(at)} x2=${xMs(at)} y1=${top} y2=${plotBottom}/>`)}
            ${min_soc == null ? null : html`<g>
                <line class="soc-floor" x1=${left} x2=${right}
                    y1=${y(min_soc)} y2=${y(min_soc)}/>
                <text class="chart-axis" data-why-label x=${right} y=${y(min_soc) - 4}
                    text-anchor="end">Floor ${number(min_soc, 0)}%</text>
            </g>`}
            ${trusted && target_soc != null ? html`<g>
                <line class="soc-target" x1=${left} x2=${right}
                    y1=${y(target_soc)} y2=${y(target_soc)}/>
                <text class="chart-axis" data-why-label x=${right} y=${y(target_soc) - 4}
                    text-anchor="end">Target ${number(target_soc, 0)}%</text>
            </g>` : null}
            ${trusted && points.length > 1 ? html`<polyline class="soc-forecast"
                points=${points.map(point => `${xMs(point.at)},${y(point.pct)}`).join(" ")}/>`
                : null}
            ${trusted ? null : html`<text class="chart-label" data-why-label
                x=${(left + right) / 2} y=${(top + plotBottom) / 2}
                text-anchor="middle">Planned SoC hidden</text>`}
            ${ACTION_ORDER.map(action => html`<text key=${action} class="chart-axis"
                data-why-label x="4" y=${rowY(action) + 9}>${ACTION_LABELS[action]}</text>`)}
            ${ACTION_ORDER.map(action => html`<line key=${`rule-${action}`} class="chart-grid"
                x1=${left} x2=${right} y1=${rowY(action) + 5} y2=${rowY(action) + 5}/>`)}
            ${runs.map(run => html`<rect key=${`${run.action}-${run.start}`}
                class=${`action ${run.action}`} x=${xMs(run.start)} y=${rowY(run.action)}
                width=${Math.max(1, xMs(run.end) - xMs(run.start) - 1)} height="10"/>`)}
            ${annotations.map((annotation, index) => {
                const at = Date.parse(annotation.at);
                if (at < first || at > end) return null;
                const mx = xMs(at);
                return html`<g key=${`${annotation.at}-${index}`}
                    class=${`why-chart-marker${selected === index ? " is-selected" : ""}`}
                    onClick=${select ? () => select(index) : null}>
                    <line class="why-marker-line" x1=${mx} x2=${mx} y1=${top} y2=${plotBottom}/>
                    <circle class="why-marker-badge" cx=${mx} cy=${top} r="8"/>
                    <text class="why-marker-number" data-why-number x=${mx} y=${top + 3}
                        text-anchor="middle">${index + 1}</text>
                </g>`;
            })}
            ${ticks.filter((at, index) => index % 6 === 0).map(at => html`<text key=${`t-${at}`}
                class="chart-axis" data-why-time x=${xMs(at)} y=${height - 6}
                text-anchor="middle">${clockLabel(new Date(at).toISOString())}</text>`)}
        </svg>
    </div>`;
}

function AnnotationList({annotations, selected, select}) {
    return html`<ol class="why-marker-list" aria-label="Explanations in time order">
        ${annotations.map((annotation, index) => html`<li key=${`${annotation.at}-${index}`}>
            <button type="button" aria-pressed=${selected === index}
                onClick=${() => select(index)}>
                <span class="why-marker-num" data-why-number>${index + 1}</span>
                <span class="why-marker-label" data-why-label>${reasonLabel(annotation.code)}</span>
                <time class="why-marker-time" data-why-time datetime=${annotation.at}>
                    ${clockLabel(annotation.at)}</time>
                <span class="why-marker-sentence">${annotation.sentence}</span>
            </button>
        </li>`)}
    </ol>`;
}

function WhyAnswerBody({headline, why}) {
    return html`<div class="why-view why-answer-body">
        <p class="why-answer-summary">${why.summary}</p>
        ${why.soc_reason && html`<p class="why-note">${why.soc_reason}</p>`}
        <dl class="why-vitals">
            ${why.soc_trusted && html`
                <div><dt data-why-label>Battery now</dt>
                    <dd data-why-value>${number(headline.soc_now, 0)} %</dd></div>
                <div><dt data-why-label>Charge needed</dt>
                    <dd data-why-value>${number(headline.required_kwh, 2)} kWh</dd></div>
                <div><dt data-why-label>Target SoC</dt>
                    <dd data-why-value>${number(headline.target_soc, 0)} %</dd></div>`}
            <div><dt data-why-label>Minimum SoC</dt>
                <dd data-why-value>${number(headline.min_soc, 0)} %</dd></div>
            <div><dt data-why-label>Capacity</dt>
                <dd data-why-value>${number(headline.capacity_kwh, 1)} kWh</dd></div>
        </dl>
    </div>`;
}

function WhyTimeline({timeline, why, variant, selected, select}) {
    const annotations = why.annotations ?? [];
    return html`<div class="why-view why-timeline">
        ${variant === "A" ? html`<${WhyChart} timeline=${timeline}
            annotations=${annotations} selected=${selected} select=${select}
            startAtNow=${true}/>` : html`<p class="why-note" data-why-label>
            Markers on the plan chart</p>`}
        ${annotations.length ? html`<${AnnotationList} annotations=${annotations}
            selected=${selected} select=${select}/>` : null}
    </div>`;
}

function WhyLedger({timeline, why}) {
    return html`<div class="why-view why-ledger">
        <div class="why-ledger-chart">
            <${WhyChart} timeline=${timeline}/>
        </div>
        <dl class="why-ledger-rows">
            <div class="why-ledger-row">
                <dt data-why-label>Limits source</dt>
                <dd data-why-value>${limitsSourceWords(why.limits_source)}</dd>
            </div>
            ${(why.reasons ?? []).map((reason, index) => html`
                <div class="why-ledger-row" key=${`${reason.code}-${index}`}>
                    <dt data-why-label>${reasonLabel(reason.code)}</dt>
                    <dd>${reason.sentence}</dd>
                </div>`)}
        </dl>
    </div>`;
}

export function WhyViews({headline, why, timeline, view, setView, selected, select, variant}) {
    return html`<section class="why-answer why-views" aria-labelledby="why-heading">
        <div class="why-heading-row">
            <h2 id="why-heading" data-why-label>Why this plan</h2>
            <div class="why-toggle" role="group" aria-label="Why this plan view">
                ${WHY_VIEWS.map(name => html`<button key=${name} type="button"
                    aria-pressed=${view === name} onClick=${() => setView(name)}>
                    <span data-why-label>${VIEW_LABELS[name]}</span>
                </button>`)}
            </div>
        </div>
        ${view === "answer" ? html`<${WhyAnswerBody} headline=${headline} why=${why}/>`
            : view === "timeline" ? html`<${WhyTimeline} timeline=${timeline} why=${why}
                variant=${variant} selected=${selected} select=${select}/>`
                : html`<${WhyLedger} timeline=${timeline} why=${why}/>`}
    </section>`;
}

export function PlanForecast({costs, why}) {
    return html`<section class="why-forecast" aria-labelledby="why-forecast-heading">
        <h2 id="why-forecast-heading" data-why-label>Forecast for this plan</h2>
        ${costs.planned != null && html`<p class="why-forecast-amount">${gbp(costs.planned)}</p>`}
        ${costs.baseline != null && html`<p><span data-why-label>Without battery:</span>
            ${gbp(costs.baseline)}</p>`}
        ${!!costs.export_revenue && html`<p><span data-why-label>Export revenue:</span>
            ${gbp(costs.export_revenue)}</p>`}
        <p class="why-note">${why.forecast_note}</p>
    </section>`;
}
