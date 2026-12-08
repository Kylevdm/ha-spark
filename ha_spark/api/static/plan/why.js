// Throwaway #853 prototype: the Answer view of the plan's `why` block.
//
// Every sentence shown here comes from the payload's `why` block. This module
// only formats numbers, and maps the fixed `limits_source` codes to words.
import {html} from "../vendor/htm-3.1.1-preact-standalone.module.js";

const LIMITS_SOURCE_WORDS = {
    legacy: "Legacy settings",
    native: "Saved inverter layout",
    "native (preview only)": "Saved layout, display only",
    preview: "Preview only",
    unavailable: "Unavailable",
};

export function limitsSourceWords(code) {
    return LIMITS_SOURCE_WORDS[code] ?? "Other source";
}

const hhmm = iso => (iso == null ? "" : iso.slice(11, 16));
const pct = value => (value == null ? "—" : `${Math.round(value)} %`);
const kwh = value => (value == null ? "—" : `${Number(value).toFixed(2)} kWh`);
const kw = value => (value == null ? "—" : `${Number(value).toFixed(2)} kW`);
const gbp = value => (value == null ? "—" : `£${Number(value).toFixed(2)}`);
const amps = value => (value == null ? "no charge command" : `${Number(value)} A`);
const clockRange = (start, end) =>
    (start == null || end == null ? "—" : `${hhmm(start)}–${hhmm(end)}`);

const fact = (label, value, reason = null, socDerived = false) =>
    (value == null ? null : {label, value, reason, socDerived});

// One list for the disclosure; the Ledger view (ticket 4b) can reuse it.
export function whySections(why) {
    if (!why) return [];
    const reasons = new Map((why.reasons ?? []).map(entry => [entry.code, entry.sentence]));
    const reason = code => reasons.get(code) ?? null;
    const untrusted = why.soc_trusted === false;
    const limits = why.limits ?? {};
    const sections = [];

    const push = (id, title, facts, extra = {}) => {
        const all = facts.filter(Boolean);
        const kept = untrusted ? all.filter(entry => !entry.socDerived) : all;
        const masked = untrusted && kept.length !== all.length;
        if (!kept.length && !masked && !extra.note) return;
        sections.push({
            id,
            title,
            rows: kept,
            maskedNote: masked ? why.masked_note ?? null : null,
            ...extra,
        });
    };

    push("limits", "Limits in force", [
        fact("Limits used", limitsSourceWords(why.limits_source), reason("limits")),
        fact("Charge", `${kw(limits.charge_kw)} DC`),
        fact("Discharge", kw(limits.discharge_kw)),
        fact("Import", kw(limits.import_kw)),
        fact("Site export", kw(limits.site_export_kw)),
        ...(why.allocation ?? []).map((entry, index) => fact(
            entry.id,
            `${amps(entry.charge_a)} charge · ${amps(entry.discharge_a)} discharge`,
            index === 0 ? reason("allocation") : null,
        )),
    ]);

    push("energy", "Energy and timing", [
        fact("Charge to", pct(why.target_soc), reason("target"), true),
        fact("Charge needed", kwh(why.required_kwh), null, true),
        fact("Charge window", clockRange(why.window_start, why.window_end)),
        fact("Drain before the window", kwh(why.pre_window_drain_kwh), reason("drain")),
        fact("EV dispatch energy",
            why.dispatch_ev_kwh == null ? "None planned" : kwh(why.dispatch_ev_kwh),
            reason("dispatch")),
    ]);

    push("risk", "Risk and reserve", [
        fact("Reserve advisory", why.reserve_advisory, reason("reserve_advisory"), true),
        fact("Reaches minimum SoC",
            why.run_out_at == null ? null
                : `${hhmm(why.run_out_at)}, ${why.run_out_before_window
                    ? "before" : "after"} the cheap window`,
            reason("run_out"), true),
        fact("Forecast shortfall",
            why.shortfall_kwh == null ? null
                : `${kwh(why.shortfall_kwh)}, ${why.shortfall_before_window
                    ? "before" : "after"} the cheap window`,
            reason("shortfall"), true),
    ]);

    const exportFunding = why.export_funding ?? reason("export");
    if (why.export_soc_needed_pct != null || (why.export_skips ?? []).length) {
        push("export", "Paid export", [
            fact("SoC needed at the event",
                why.export_soc_needed_pct == null ? null
                    : `${pct(why.export_soc_needed_pct)} at ${hhmm(why.export_soc_needed_at)}`,
                exportFunding, true),
            ...(why.export_skips ?? []).map(skip => fact(
                `Skipped at ${hhmm(skip.at)}`, skip.reason, reason("skip"),
            )),
        ]);
    }

    const preview = why.limits_preview;
    if (preview) {
        const previewLimits = preview.limits ?? {};
        push("preview", "Display-only preview", [
            fact("Preview limits", limitsSourceWords(preview.limits_source),
                preview.reason ?? reason("preview")),
            fact("Charge", `${kw(previewLimits.charge_kw)} DC`),
            fact("Discharge", kw(previewLimits.discharge_kw)),
            fact("Import", kw(previewLimits.import_kw)),
            fact("Site export", kw(previewLimits.site_export_kw)),
            fact("Preview target", pct(preview.target_soc), null, true),
            ...(preview.allocation ?? []).map(entry => fact(
                entry.id,
                `${amps(entry.charge_a)} charge · ${amps(entry.discharge_a)} discharge`,
            )),
        ], {note: preview.note ?? null});
    }

    return sections;
}

// Variant A: the answer absorbs the headline tiles.
export function WhyAnswerHero({timeline, headingId = "why-answer"}) {
    const why = timeline.why;
    if (!why) return null;
    const {headline, costs} = timeline;
    const trusted = why.soc_trusted !== false && headline.soc_now != null;
    return html`<section class="why-hero" aria-labelledby=${headingId}>
        <p class="why-eyebrow">Why this plan</p>
        <h2 id=${headingId} class="why-hero__answer">${why.summary}</h2>
        ${trusted ? html`<ul class="why-hero__vitals">
            <li><span>Battery now</span><strong>${pct(headline.soc_now)}</strong></li>
            <li><span>Charge needed</span><strong>${kwh(headline.required_kwh)}</strong></li>
            <li><span>Forecast</span><strong>${gbp(costs?.planned)}</strong></li>
        </ul>
        <dl class="why-hero__facts">
            <div><dt>Target</dt><dd>${pct(headline.target_soc)}</dd></div>
            <div><dt>Charge window</dt><dd>${clockRange(why.window_start, why.window_end)}</dd></div>
            <div><dt>Minimum SoC</dt><dd>${pct(headline.min_soc)}</dd></div>
            <div><dt>Capacity</dt><dd>${kwh(headline.capacity_kwh)}</dd></div>
        </dl>` : null}
    </section>`;
}

// Variant B: the answer closes the screen, after the chart.
export function WhySummary({why, headingId = "why-answer"}) {
    if (!why) return null;
    return html`<section class="why-answer" aria-labelledby=${headingId}>
        <p class="why-eyebrow">Why this plan</p>
        <h2 id=${headingId} class="why-answer__sentence">${why.summary}</h2>
    </section>`;
}

export function WhyCostsCard({timeline}) {
    const {costs, why} = timeline;
    if (!costs) return null;
    return html`<section class="why-costs-card" aria-labelledby="why-costs">
        <h2 id="why-costs">Forecast for this plan</h2>
        ${costs.planned == null ? html`<p class="why-hidden">
            ${why?.masked_note ?? "Hidden."}
        </p>` : html`<p class="why-costs-card__figure">${gbp(costs.planned)}</p>
            <p class="why-costs-card__compare">Without the battery: ${gbp(costs.baseline)}
                — for comparison.</p>
            ${costs.export_revenue ? html`<p class="why-costs-card__row">
                Paid export included: ${gbp(costs.export_revenue)}</p>` : null}
            ${why?.cost_note ? html`<p class="why-costs-card__note">${why.cost_note}</p>` : null}`}
    </section>`;
}

export function WhyReasons({why}) {
    const sections = whySections(why);
    if (!sections.length) return null;
    return html`<details class="why-disclosure">
        <summary>Reasons behind this plan</summary>
        <div class="why-disclosure__body">
            ${sections.map(section => html`<section class="why-group" key=${section.id}>
                <h3>${section.title}</h3>
                ${section.rows.length ? html`<dl class="why-rows">
                    ${section.rows.map(entry => html`<div class="why-row" key=${entry.label}>
                        <dt>${entry.label}</dt>
                        <dd>${entry.value}${entry.reason
                            ? html`<span class="why-reason">${entry.reason}</span>` : null}</dd>
                    </div>`)}
                </dl>` : null}
                ${section.note ? html`<p class="why-note">${section.note}</p>` : null}
                ${section.maskedNote
                    ? html`<p class="why-hidden">${section.maskedNote}</p>` : null}
            </section>`)}
        </div>
    </details>`;
}
