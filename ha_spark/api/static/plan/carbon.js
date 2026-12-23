// Display-only NESO carbon strip and region picker. The UI only renders; all
// banding and wording come from /api/carbon.
import {html, useState} from "../vendor/htm-3.1.1-preact-standalone.module.js";
import {number} from "./axis.js";
import {atTime, Card, Chart, Flags, layoutFlags, runs, textWidth} from "./chart.js";

const REGIONS = [
    "North Scotland", "South Scotland", "North West England", "North East England",
    "Yorkshire", "North Wales & Merseyside", "South Wales", "West Midlands",
    "East Midlands", "East England", "South West England", "South England", "London",
    "South East England", "England", "Scotland", "Wales",
];
const LABELS = ["very low", "low", "moderate", "high", "very high"];

export function bandClass(index) {
    return `carbon-${index.replace(/ /g, "-")}`;
}

const known = carbon => ["ok", "stale"].includes(carbon?.status);

export function carbonRows(carbon) {
    return new Map((known(carbon) ? carbon.rows ?? [] : [])
        .map(row => [Date.parse(row.start), row]));
}

function drawCarbon({blocks, endsAt, range, x, width}) {
    const sized = blocks.map(block => {
        const left = x(block.lo);
        const full = x(block.hi) - left;
        const [{at}] = block.cells;
        return {...block, left, full, row: block.rows.get(at),
            fits: textWidth(block.rows.get(at).index, 11) + 6 <= full};
    });
    const ends = endsAt >= range.start && endsAt < range.end;
    const flags = layoutFlags([
        ...sized.filter(({fits}) => !fits)
            .map(({left, full, row}) => ({text: row.index, at: left + full / 2})),
        ...ends ? [{text: "forecast ends here", at: x(endsAt)}] : [],
    ], width);
    const top = flags.height + 2;
    return {height: top + 28, shapes: html`<g>
        ${sized.map(({left, full, row, fits}) => html`<g key=${left}>
            <rect class=${`carbon-cell ${bandClass(row.index)} ${
                row.estimated ? "carbon-estimated" : ""}`} x=${left + .75} y=${top + .75}
                width=${Math.max(1, full - 1.5)} height="24.5" rx=${Math.min(4, full / 3)}/>
            ${fits ? html`<text class="chart-value" x=${left + full / 2} y=${top + 13}
                text-anchor="middle" dominant-baseline="central">${row.index}</text>` : null}
        </g>`)}
        ${ends ? html`<line class="carbon-end" x1=${x(endsAt)} x2=${x(endsAt)}
            y1=${top - 2} y2=${top + 28}/>` : null}
        <${Flags} flags=${flags}/>
    </g>`};
}

function carbonSentence(cells, rows, endsAt, range, dates) {
    const seen = cells.map(cell => ({...cell, ...rows.get(cell.at)}));
    const pick = better => seen.reduce((best, row) => better(row.gco2, best.gco2) ? row : best);
    const [low, high] = [pick((a, b) => a < b), pick((a, b) => a > b)];
    const figure = row => `${number(row.gco2, 0)} g`;
    const when = row => atTime(range, row.lo, dates);
    return [
        low.gco2 === high.gco2 ? `${figure(low)} of CO2 for each kWh throughout.`
            : `CO2 for each kWh: lowest ${figure(low)} ${when(low)}, highest ${
                figure(high)} ${when(high)}.`,
        endsAt > range.start && endsAt < range.end
            ? `The forecast ends ${atTime(range, endsAt, dates)}.` : "",
    ].filter(Boolean).join(" ");
}

export function CarbonCard({carbon, range, dates, selected, onSelect, children, ...settings}) {
    const title = "Grid carbon";
    const rows = carbonRows(carbon);
    const cells = range?.cells.filter(cell => rows.has(cell.at)) ?? [];
    const endsAt = Date.parse(carbon?.ends_at);
    const blocks = runs(cells, ({at}) => {
        const {index, estimated} = rows.get(at);
        return `${index} ${estimated}`;
    }).map(block => ({...block, rows}));
    const sentence = cells.length ? carbonSentence(cells, rows, endsAt, range, dates)
        : range && known(carbon) ? "There is no carbon data for these hours." : null;
    return html`<${Card} title=${title} sentence=${sentence}>
        ${cells.length ? html`<${Chart} name=${title} range=${range} selected=${selected}
            onSelect=${onSelect} draw=${({x, width}) =>
                drawCarbon({blocks, endsAt, range, x, width})}/>` : null}
        ${children}
        <${CarbonStrip} carbon=${carbon} ...${settings}/>
    <//>`;
}

function CarbonStrip({health, carbon, config, onConfig, configFailed}) {
    const [open, setOpen] = useState(false);
    const [choice, setChoice] = useState("");
    const [busy, setBusy] = useState(false);
    const [conflict, setConflict] = useState(false);
    const [saveMessage, setMessage] = useState("");
    const message = configFailed ? "Carbon settings unavailable. Reload to try again." : saveMessage;
    const available = health.daemon === "running"
        && health.configuration?.status !== "configuration_repair";
    async function save() {
        if (!config || busy || conflict || !available) return;
        setBusy(true);
        setMessage("");
        try {
            const region = choice === "" ? null : Number(choice);
            const response = await fetch("api/config", {
                cache: "no-store",
                method: "POST",
                headers: {"X-HA-Spark-Request": "config", "Content-Type": "application/json"},
                body: JSON.stringify({
                    changes: {carbon_region: region}, expected_revision: config.revision,
                }),
            });
            if (response.status === 409) {
                setConflict(true);
                setMessage("Carbon region changed elsewhere; reload before saving again.");
                return;
            }
            if (!response.ok) throw new Error();
            const result = await response.json();
            if (result.status === "pending_restart") {
                setConflict(true);
                setMessage("Configuration saved; restart required before it becomes live.");
                return;
            }
            onConfig({...config, revision: result.revision,
                settings: {...config.settings, carbon_region: region}});
            setOpen(false);
            setMessage("Carbon region saved.");
        } catch {
            setConflict(true);
            setMessage("Could not confirm the save. Reload before trying again.");
        } finally {
            setBusy(false);
        }
    }
    if (!available) return null;
    const region = config?.settings.carbon_region;
    const picker = html`${config ? html`<a href="#carbon-region" onClick=${event => {
            event.preventDefault();
            setChoice(region ?? "");
            setOpen(true);
        }}>${region == null ? "Pick a region to show grid carbon"
            : `Grid carbon region: ${REGIONS[region - 1]} — change region`}</a>` : null}
        ${open ? html`<div id="carbon-region">
            <label>Grid carbon region
                <select value=${choice} disabled=${busy || conflict}
                    onChange=${event => setChoice(event.currentTarget.value)}>
                    <option value="">Turn off grid carbon</option>
                    ${REGIONS.map((name, index) => html`
                        <option value=${index + 1}>${name}</option>`)}
                </select>
            </label>
            <button onClick=${save} disabled=${busy || conflict}>Save region</button>
            <button onClick=${() => setOpen(false)} disabled=${busy}>Cancel</button>
        </div>` : null}`;
    if (carbon?.status === "off" || carbon == null) {
        return html`<div class="carbon-settings">${picker}
            <p role="status">${message}</p>
        </div>`;
    }
    if (carbon.status === "unavailable") {
        return html`<div class="carbon-settings">${picker}
            <p role="status">Grid carbon unavailable.</p>
            <p role="status">${message}</p>
        </div>`;
    }
    const note = carbon.status === "stale"
        ? html`<p role="status">Carbon data may be out of date.</p>` : null;
    const legend = html`<div class="carbon-legend">
        ${LABELS.map(label => html`<span key=${label} class="carbon-swatch ${bandClass(label)}">
            ${label}</span>`)}
        <span class="carbon-swatch carbon-estimated">Faded: estimated (passed periods)</span>
        <span class="carbon-attribution">${carbon.attribution}</span>
    </div>`;
    return html`<div class="carbon-settings">${note}${legend}${picker}
        <p role="status">${message}</p>
    </div>`;
}
