// The chosen half-hour's numbers, shown under the card that was used.
import {html} from "../vendor/htm-3.1.1-preact-standalone.module.js";
import {relativeClock, number} from "./axis.js";
import {socTrusted} from "./cards.js";
import {wall} from "./chart.js";

const pct = value => value == null ? "—" : `${number(value, 1)}%`;
const kwh = value => value == null ? "—" : `${number(value)} kWh`;

function carbonWords(row) {
    return row ? `${number(row.gco2, 0)} gCO2/kWh · ${row.index}${
        row.estimated ? " · estimated" : ""}` : "—";
}

function actionWords(slot, trusted) {
    const shown = slot.actions.filter(action => trusted || action === "hold").join(", ");
    return trusted ? shown || "—"
        : `${shown || "no hold"}; charge, export and skip hidden`;
}

export function planFacts({timeline, range, cell, carbon}) {
    const {slot, at} = cell;
    const trusted = socTrusted(timeline);
    // The planner's first point is at the moment of the plan, inside its first half-hour.
    const point = trusted ? timeline.soc?.find(point => {
        const time = Date.parse(point.at);
        return time >= cell.lo && time < cell.hi;
    }) : null;
    return {
        partial: range.start > at,
        rows: [
            ["Import price", `£ ${number(slot.import_price, 4)}/kWh`],
            ["Export price", `£ ${number(slot.export_price, 4)}/kWh`],
            ["Cheap fraction", number(slot.cheap_frac, 3)],
            ["Solar forecast", kwh(slot.solar_raw_kwh)],
            ["Solar after haircut", kwh(slot.solar_kwh)],
            ["SoC forecast", pct(point?.soc_pct)],
            ["Load forecast", kwh(slot.load_kwh)],
            ["Actions", actionWords(slot, trusted)],
            ...carbon.size ? [["Grid carbon", carbonWords(carbon.get(at))]] : [],
        ],
    };
}

export function todayFacts({cell, history, recorded, carbon}) {
    const bucket = history?.buckets.find(({start}) => Date.parse(start) === cell.at);
    const soc = recorded?.segments.flat().find(({epoch}) => epoch === cell.at);
    return {partial: false, rows: [
        ["Overnight plan", pct(soc?.planned_pct)],
        ["Actual SoC", pct(soc?.actual_pct)],
        ["Solar forecast", kwh(bucket?.solar_forecast_kwh)],
        ["Measured solar", kwh(bucket?.solar_measured_kwh)],
        ...carbon.size ? [["Grid carbon", carbonWords(carbon.get(cell.at))]] : [],
    ]};
}

export function Details({range, cell, facts, dates}) {
    const label = relativeClock(range.instant(cell.at), dates.now, dates.format);
    // Only a repeated hour needs its offset; `wall` adds it.
    return html`<section class="slot-details" aria-live="polite">
        <h3><time datetime=${range.instant(cell.at)}>${
            label.replace(/\d\d:\d\d/, wall(range, cell.at))}</time></h3>
        ${facts.partial ? html`<p>Slot totals cover only the time still to come.</p>` : null}
        <dl>${facts.rows.map(([name, value]) =>
            html`<div key=${name}><dt>${name}</dt><dd>${value}</dd></div>`)}</dl>
    </section>`;
}
