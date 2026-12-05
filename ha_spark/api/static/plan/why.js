// Answer view. The plan supplies every explanatory sentence.
import {html} from "../vendor/htm-3.1.1-preact-standalone.module.js";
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

const gbp = value => `£${number(value, 2)}`;

export function WhyAnswer({headline, why}) {
    return html`<section class="why-answer" aria-labelledby="why-heading">
        <h2 id="why-heading">Why this plan</h2>
        <p class="why-answer-summary">${why.summary}</p>
        ${why.soc_reason && html`<p class="why-note">${why.soc_reason}</p>`}
        <dl class="why-vitals">
            ${why.soc_trusted && html`
                <div><dt>Battery now</dt><dd>${number(headline.soc_now, 0)} %</dd></div>
                <div><dt>Charge needed</dt><dd>${number(headline.required_kwh, 2)} kWh</dd></div>
                <div><dt>Target SoC</dt><dd>${number(headline.target_soc, 0)} %</dd></div>`}
            <div><dt>Minimum SoC</dt><dd>${number(headline.min_soc, 0)} %</dd></div>
            <div><dt>Capacity</dt><dd>${number(headline.capacity_kwh, 1)} kWh</dd></div>
        </dl>
    </section>`;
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

export function WhyReasons({why}) {
    return html`<details class="why-reasons">
        <summary>Reasons behind this plan</summary>
        <div>
            <p><strong>Limits used:</strong> ${limitsSourceWords(why.limits_source)}</p>
            ${why.reasons.length > 0 && html`<ul>
                ${why.reasons.map(reason => html`<li>${reason.sentence}</li>`)}
            </ul>`}
        </div>
    </details>`;
}
