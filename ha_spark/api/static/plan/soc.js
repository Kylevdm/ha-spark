import {html} from "../vendor/htm-3.1.1-preact-standalone.module.js";

// Join only the planner's points. No additional forecast values are created here.
import {formatDateTime} from "../dates.js";

const HALF_HOUR_MS = 30 * 60 * 1000;

const finite = value => typeof value === "number" && Number.isFinite(value);
const round = value => Math.round(value * 100) / 100;

// #861: the recorded overlay. A half-hour is drawn only when both values are finite
// numbers, and two points join only when their epochs are exactly 30 minutes apart:
// on the autumn change 01:00+01:00 and 01:00+00:00 are two points, never one.
export function recordedOverlay({activity, failed, timeline}) {
    if (failed || (activity != null && activity.sources?.readiness_slots !== "ok")) {
        return {status: "unavailable", points: [], runs: []};
    }
    if (activity == null) return {status: "pending", points: [], runs: []};
    const start = Date.parse(timeline?.today_start);
    const now = Date.parse(timeline?.now);
    // A plan from before midnight has no overlay for today.
    const sameDay = Date.parse(activity.day?.start) === start;
    const points = !sameDay ? [] : (activity.soc ?? [])
        .map(row => ({
            at: row?.at, epoch: Date.parse(row?.at),
            planned: finite(row?.planned_pct) ? row.planned_pct : null,
            actual: finite(row?.actual_pct) ? row.actual_pct : null,
        }))
        .filter(row => row.planned != null && row.actual != null)
        .filter(row => Number.isFinite(row.epoch) && row.epoch >= start && row.epoch <= now)
        .sort((left, right) => left.epoch - right.epoch)
        .filter((row, index, rows) => index === 0 || row.epoch !== rows[index - 1].epoch);
    const runs = [];
    for (const point of points) {
        const last = runs.at(-1)?.at(-1);
        if (last && point.epoch - last.epoch === HALF_HOUR_MS) runs.at(-1).push(point);
        else runs.push([point]);
    }
    return {status: points.length ? "recorded" : "not-recorded", points, runs};
}

// The one line of numbers: the latest pair, and the largest difference of the day.
export function recordedSummary({points}) {
    const last = points.at(-1);
    if (!last) return null;
    const worst = points.reduce((best, point) =>
        (Math.abs(point.actual - point.planned) > Math.abs(best.actual - best.planned)
            ? point : best));
    return {last, worst, difference: Math.abs(worst.actual - worst.planned)};
}

export function SocLane({timeline, x, left, right, dates, recorded, proto, clockAt}) {
    const points = timeline.soc;
    const {min_soc, target_soc} = timeline.headline;
    const y = value => 120 - value * 0.8;
    const runs = recorded?.runs ?? [];
    const markers = recorded?.points ?? [];
    const line = (run, key) => run.map((point, index) =>
        `${index === 0 ? "M" : "L"}${round(x(point.at))},${round(y(point[key]))}`).join(" ");
    const band = run => [
        ...run.map((point, index) =>
            `${index === 0 ? "M" : "L"}${round(x(point.at))},${round(y(point.planned))}`),
        ...[...run].reverse().map(point => `L${round(x(point.at))},${round(y(point.actual))}`),
        "Z",
    ].join(" ");
    return html`<g aria-label="Battery SoC forecast">
        <text class="lane-label" x="4" y="49">SoC forecast %</text>
        <text class="axis-label" x="4" y="70">100</text>
        <text class="axis-label" x="4" y="120">0</text>
        <line class="lane-rule" x1=${left} x2=${right} y1="120" y2="120"/>
        <line class="soc-min" x1=${left} x2=${right} y1=${y(min_soc)} y2=${y(min_soc)}>
            <title>Minimum SoC ${min_soc}%</title>
        </line>
        <text class="axis-label" x=${right} y=${y(min_soc) - 3} text-anchor="end">
            Minimum ${min_soc}%
        </text>
        ${target_soc == null ? null : html`<g>
            <line class="soc-target" x1=${left} x2=${right}
                y1=${y(target_soc)} y2=${y(target_soc)}/>
            <text class="axis-label" x=${right} y=${y(target_soc) - 3} text-anchor="end">
                Target ${target_soc.toFixed(1)}%
            </text>
        </g>`}
        <g class="soc-recorded" aria-label="Planned and actual SoC today">
            ${proto === "B"
                ? runs.filter(run => run.length > 1).map((run, index) => html`<path key=${index}
                    class="soc-recorded-band" d=${band(run)}/>`) : null}
            ${proto === "B"
                ? runs.map((run, index) => html`<path key=${index}
                    class="series soc-recorded-actual" d=${line(run, "actual")}/>`)
                : [["planned", "soc-recorded-planned"], ["actual", "soc-recorded-actual"]]
                    .map(([key, className]) => runs.map((run, index) => html`<path key=${key + index}
                        class=${`series ${className}`} d=${line(run, key)}/>`))}
            ${markers.map((point, index) => html`<g key=${point.at}>
                ${proto === "B" ? null : html`<circle class="soc-recorded-point planned"
                    cx=${round(x(point.at))} cy=${round(y(point.planned))} r="1.5"/>`}
                <circle class="soc-recorded-point actual" cx=${round(x(point.at))}
                    cy=${round(y(point.actual))} r="1.5">
                    <title>${clockAt(point.at, dates)} · planned
                        ${point.planned.toFixed(1)}% · actual ${point.actual.toFixed(1)}%</title>
                </circle>
            </g>`)}
        </g>
        ${points?.length ? html`<polyline class="series soc-forecast"
            points=${points.map(point => `${x(point.at)},${y(point.soc_pct)}`).join(" ")}/>` : null}
        ${points?.map(point => html`<circle class="soc-point" key=${point.at}
            cx=${x(point.at)} cy=${y(point.soc_pct)} r="2">
            <title>${formatDateTime(point.at, dates.format, dates.now)} · ${point.soc_pct.toFixed(1)}% · forecast</title>
        </circle>`)}
    </g>`;
}
