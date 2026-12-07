import {html} from "../vendor/htm-3.1.1-preact-standalone.module.js";

// Join only the planner's points. No additional forecast values are created here.
import {formatDateTime} from "../dates.js";

export function recordedSoc(payload, start, end) {
    if (payload?.sources?.readiness_slots !== "ok") {
        return {status: "unavailable", segments: []};
    }
    const points = new Map();
    for (const row of payload.soc ?? []) {
        const epoch = Date.parse(row.at);
        if (epoch >= start && epoch <= end
            && Number.isFinite(row.planned_pct) && Number.isFinite(row.actual_pct)) {
            points.set(epoch, {...row, epoch});
        }
    }
    const segments = [];
    for (const point of [...points.values()].sort((a, b) => a.epoch - b.epoch)) {
        const last = segments.at(-1);
        if (last && point.epoch - last.at(-1).epoch === 30 * 60 * 1000) last.push(point);
        else segments.push([point]);
    }
    return {status: segments.length ? "ok" : "not recorded", segments};
}

export function todaySoc(payload, failed, timeline) {
    if (!timeline || (!payload && !failed)) return null;
    const start = Date.parse(timeline.today_start);
    if (payload && Date.parse(payload.day?.start) !== start) return null;
    return recordedSoc(payload, start,
        Math.min(Date.parse(timeline.now), Date.parse(timeline.horizon_start) - 1));
}

export function SocLane({timeline, x, left, right, dates, recorded, clock}) {
    const points = timeline.soc;
    const {min_soc, target_soc} = timeline.headline;
    const y = value => 120 - value * 0.8;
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
        ${recorded?.status === "ok" && html`<g class="soc-recorded"
            aria-label="Overnight plan and actual SoC today">
            ${["planned", "actual"].map(kind => {
                const field = `${kind}_pct`;
                const label = kind === "planned" ? "Overnight plan" : "Actual";
                return html`<g key=${kind} class=${`soc-${kind}`}>
                    ${recorded.segments.map(segment => html`<g key=${segment[0].epoch}>
                        ${segment.length > 1 && html`<polyline class="soc-trace"
                            points=${segment.map(p => `${x(p.at)},${y(p[field])}`).join(" ")}/>`}
                        ${segment.map(p => html`<circle class="soc-dot" key=${p.epoch}
                            cx=${x(p.at)} cy=${y(p[field])} r="1.7">
                            <title>${clock(p.at, dates)} · ${label} ${p[field].toFixed(1)}%</title>
                        </circle>`)}
                    </g>`)}
                </g>`;
            })}
        </g>`}
        ${points?.length ? html`<polyline class="series soc-forecast"
            points=${points.map(point => `${x(point.at)},${y(point.soc_pct)}`).join(" ")}/>` : null}
        ${points?.map(point => html`<circle class="soc-point" key=${point.at}
            cx=${x(point.at)} cy=${y(point.soc_pct)} r="2">
            <title>${formatDateTime(point.at, dates.format, dates.now)} · ${point.soc_pct.toFixed(1)}% · forecast</title>
        </circle>`)}
    </g>`;
}
