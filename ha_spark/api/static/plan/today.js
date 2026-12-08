// Text summary of recorded history; all chart geometry lives on the shared axis.
import {html} from "../vendor/htm-3.1.1-preact-standalone.module.js";
import {number} from "./axis.js";
import {recordedOverlay} from "./soc.js";

const MEASURED_UNAVAILABLE = {
    no_entity: "Measured solar is unavailable: no solar generation statistic is configured.",
    no_statistics: "Measured solar is unavailable: no five-minute statistics were found.",
    unsupported_unit: "Measured solar is unavailable: the statistic unit is unsupported.",
    read_failed: "Measured solar is unavailable: the statistics read failed.",
};

// #861: the recorded overlay's key and its two empty states.
const SOC_TEXT = {
    planned: "SoC today: planned (dashed) and actual (solid), each at the start of its half-hour.",
    difference: "SoC today: the actual line (solid), with the gap to the plan shaded.",
    unavailable: "Planned and actual SoC today: unavailable.",
    notRecorded: "Planned and actual SoC today: not recorded.",
};

function SocRecorded({recorded, proto}) {
    if (recorded.status === "recorded") {
        return html`<p class="soc-recorded-key">${proto === "B"
            ? SOC_TEXT.difference : SOC_TEXT.planned}</p>`;
    }
    if (recorded.status === "unavailable") {
        return html`<p class="soc-recorded-key" role="status">${SOC_TEXT.unavailable}</p>`;
    }
    if (recorded.status === "not-recorded") {
        return html`<p class="soc-recorded-key" role="status">${SOC_TEXT.notRecorded}</p>`;
    }
    return null;
}

export function TodaySpan({payload, failed, hasToday, activity, activityFailed, timeline, proto}) {
    const recorded = recordedOverlay({activity, failed: activityFailed, timeline});
    const soc = hasToday ? html`<${SocRecorded} recorded=${recorded} proto=${proto}/>` : null;
    if (!hasToday) return html`<section aria-label="Today so far">
        <h2>Today so far</h2><p>Today so far appears after the next plan.</p>
    </section>`;
    if (failed) return html`<section aria-label="Today so far">
        <h2>Today so far</h2><p>History unavailable. Reload to try again.</p>${soc}
    </section>`;
    if (!payload) return html`<section aria-label="Today so far">
        <h2>Today so far</h2><p>Loading history…</p>${soc}
    </section>`;
    const reason = payload.unavailable?.solar_measured;
    const note = MEASURED_UNAVAILABLE[reason] ?? "Measured solar is unavailable.";
    return html`<section aria-label="Today so far">
        <h2>Today so far</h2>${soc}
        <p>Solar forecast so far: ${number(payload.totals.solar_forecast_kwh)} kWh</p>
        ${reason ? html`<p role="status">${note}</p>` : html`<p>Measured solar so far:
            ${number(payload.totals.solar_measured_kwh)} kWh</p>`}
    </section>`;
}
