// Why views. The plan supplies every explanatory sentence.
import {html} from "../vendor/htm-3.1.1-preact-standalone.module.js";
import {number, relativeClock} from "./axis.js";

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

const REASON_WORDS = {
    effective_limits: "Effective limits",
    inverter_allocations: "Charging allocation",
    limits_reason: "Charging limit",
    hardware_limit_reason: "Hardware limit",
    reserve_limit_reason: "Reserve limit",
    reserve_advisory: "Reserve advisory",
    limits_preview: "Native preview",
    preview_limits: "Preview limits",
    preview_allocation: "Preview allocation",
    preview_target: "Preview target",
    preview_reason: "Preview reason",
    charge_target: "Charge target",
    balancing: "Balancing charge",
    export_funding: "Export funding",
    export_soc_needed: "Export SoC needed",
    export_skips: "Skipped export",
    pre_window_drain_kwh: "Drain before charging",
    shortfall_before_window: "Shortfall before charging",
    shortfall_after_window: "Shortfall after charging",
    soc_masked: "SoC not trusted",
    dispatch_ev_kwh: "EV dispatch energy",
    other: "Other reason",
};

export function reasonWords(code) {
    return Object.hasOwn(REASON_WORDS, code) ? REASON_WORDS[code] : REASON_WORDS.other;
}

export function WhyToggle({view, selectView}) {
    return html`<div class="why-toggle" role="group" aria-label="Why this plan views">
        ${["Answer", "Timeline", "Ledger"].map(label => html`<button type="button" key=${label}
            aria-pressed=${view === label} onClick=${() => selectView(label)}>${label}</button>`)}
    </div>`;
}

const gbp = value => `£${number(value, 2)}`;

export function WhyAnswer({headline, why}) {
    return html`
        <p class="why-answer-summary">${why.summary}</p>
        ${why.soc_reason && html`<p class="why-note">${why.soc_reason}</p>`}
        <dl class="why-vitals">
            ${why.soc_trusted && html`
                <div><dt>Battery now</dt><dd>${number(headline.soc_now, 0)} %</dd></div>
                <div><dt>Charge needed</dt><dd>${number(headline.required_kwh, 2)} kWh</dd></div>
                <div><dt>Target SoC</dt><dd>${number(headline.target_soc, 0)} %</dd></div>`}
            <div><dt>Minimum SoC</dt><dd>${number(headline.min_soc, 0)} %</dd></div>
            <div><dt>Capacity</dt><dd>${number(headline.capacity_kwh, 1)} kWh</dd></div>
        </dl>`;
}

export function PlanForecast({costs, why}) {
    return html`<section class="why-forecast" aria-labelledby="why-forecast-heading">
        <h2 id="why-forecast-heading">Forecast for this plan</h2>
        ${costs.planned != null && html`<p class="why-forecast-amount">${gbp(costs.planned)}</p>`}
        ${costs.baseline != null && html`<p>Without battery: ${gbp(costs.baseline)}</p>`}
        ${!!costs.export_revenue && html`<p>Export revenue: ${gbp(costs.export_revenue)}</p>`}
        <p class="why-note">${why.forecast_note}</p>
    </section>`;
}

export function WhyTimeline({annotations, now, selected, select, dates}) {
    return html`<section class="why-timeline" aria-label="Timeline annotations">
        <ol class="why-annotations" role="list">
            ${annotations.map((annotation, i) => html`<li key=${i}>
                <button id=${`why-annotation-${i}`} type="button"
                        aria-pressed=${selected === i} onClick=${() => select(i)}>
                    <span class="why-badge">${i + 1}</span>
                    <strong>${reasonWords(annotation.code)}</strong>
                    <time datetime=${annotation.at}>${relativeClock(
                        annotation.at, now, dates.format, dates.now)}</time>
                    <span class="why-annotation-sentence">${annotation.sentence}</span>
                </button>
            </li>`)}
        </ol>
    </section>`;
}

export function WhyLedger({why}) {
    return html`<section class="why-ledger" aria-labelledby="why-ledger-heading">
        <h2 id="why-ledger-heading">Decision ledger</h2>
        <p><strong>Limits used:</strong> ${limitsSourceWords(why?.limits_source)}</p>
        ${why?.limits_preview && html`<p><strong>Limits preview:</strong> ${
            limitsSourceWords(why.limits_preview.limits_source)}</p>`}
        <ul>${(why?.reasons ?? []).map((reason, i) => html`<li key=${i}>
            <strong>${reasonWords(reason.code)}</strong><p>${reason.sentence}</p>
        </li>`)}</ul>
    </section>`;
}
