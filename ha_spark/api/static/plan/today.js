// "Today so far": what was recorded from midnight until the plan was made.
import {html} from "../vendor/htm-3.1.1-preact-standalone.module.js";
import {number} from "./axis.js";
import {Card, Chart} from "./chart.js";
import {drawEnergy} from "./energy.js";

const MEASURED_UNAVAILABLE = {
    no_entity: "Measured solar is unavailable: no solar generation statistic is configured.",
    no_statistics: "Measured solar is unavailable: no five-minute statistics were found.",
    unsupported_unit: "Measured solar is unavailable: the statistic unit is unsupported.",
    read_failed: "Measured solar is unavailable: the statistics read failed.",
};

function drawRecorded({recorded, x, width}) {
    const height = 112;
    const y = value => height - 2 - value / 100 * (height - 18);
    return {height, shapes: html`<g class="soc-recorded">
        ${[100, 50].map(value => html`<g key=${value}>
            <line class="slot-grid" x1="0" x2=${width} y1=${y(value)} y2=${y(value)}/>
            <text class="chart-axis chart-halo" x="0" y=${y(value) - 3}>${value}%</text>
        </g>`)}
        <line class="lane-rule" x1="0" x2=${width} y1=${y(0)} y2=${y(0)}/>
        ${["planned", "actual"].map(kind => {
            const field = `${kind}_pct`;
            return html`<g key=${kind} class=${`soc-${kind}`}>
                ${recorded.segments.map(segment => html`<g key=${segment[0].epoch}>
                    ${segment.length > 1 && html`<polyline class="soc-trace"
                        points=${segment.map(p => `${x(p.epoch)},${y(p[field])}`).join(" ")}/>`}
                    ${segment.map(p => html`<circle class="soc-dot" key=${p.epoch}
                        cx=${x(p.epoch)} cy=${y(p[field])} r="1.7"/>`)}
                </g>`)}
            </g>`;
        })}
    </g>`};
}

export function RecordedBatteryCard({range, recorded, loading, selected, onSelect, children}) {
    const title = "Battery";
    if (recorded?.status !== "ok") {
        return html`<${Card} title=${title}><p class="soc-key" role="status">${loading
            ? "Loading the recorded SoC…"
            : `Overnight plan and actual SoC ${recorded?.status ?? "unavailable"}.`}</p>
            ${children}<//>`;
    }
    return html`<${Card} title=${title}>
        <p class="chart-sentence soc-key">SoC: Overnight plan (dashed) · Actual (solid).</p>
        <${Chart} name=${title} range=${range} selected=${selected} onSelect=${onSelect}
            draw=${({x, width}) => drawRecorded({recorded, x, width})}/>
        ${children}
    <//>`;
}

export function RecordedSolarCard({range, payload, failed, selected, onSelect, children}) {
    const title = "Solar";
    if (failed || !payload) {
        return html`<${Card} title=${title}><p role="status">${failed
            ? "History unavailable. Reload to try again." : "Loading history…"}</p>
            ${children}<//>`;
    }
    const reason = payload.unavailable?.solar_measured;
    const buckets = new Map(payload.buckets.map(bucket => [Date.parse(bucket.start), bucket]));
    const cells = range.cells.map(cell => ({...cell, bucket: buckets.get(cell.at)}));
    return html`<${Card} title=${title} sentence=${`${reason ? "" : "Shaded: measured solar. "}${
        ""}Dashed: solar forecast. kWh each half-hour.`}>
        <${Chart} name=${title} range=${range} selected=${selected} onSelect=${onSelect}
            draw=${({x, width}) => drawEnergy({cells, x, width,
                area: {className: "solar_measured_kwh",
                    value: ({bucket}) => reason ? null : bucket?.solar_measured_kwh},
                lines: [{className: "solar_raw_kwh",
                    value: ({bucket}) => bucket?.solar_forecast_kwh}]})}/>
        ${children}
        <p>Solar forecast so far: ${number(payload.totals.solar_forecast_kwh)} kWh</p>
        ${reason ? html`<p role="status">${MEASURED_UNAVAILABLE[reason]
            ?? "Measured solar is unavailable."}</p>`
            : html`<p>Measured solar so far: ${
                number(payload.totals.solar_measured_kwh)} kWh</p>`}
    <//>`;
}
