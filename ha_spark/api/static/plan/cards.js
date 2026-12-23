// "What ha-spark plans" and "Battery". Plan and Home (#1078, D12) show the same two
// cards, so they take the timeline and a few switches, and fetch nothing.
//   timeline, dates           the plan as GET api/plan returns it, and the date settings
//   range                     optional; worked out from the timeline when left out
//   selected, onSelect        the chosen half-hour; without onSelect nothing can be chosen
//   markers, selectedLine     numbered reasons and one plan line's span, first card only
import {html} from "../vendor/htm-3.1.1-preact-standalone.module.js";
import {
    atTime, Card, Chart, Flags, layoutFlags, listWords, planRange, runs, spanWords, textWidth,
    timeWord,
} from "./chart.js";
import {actions} from "./lanes.js";

const ACTION_WORDS = {
    charge: {word: "Charge", verb: "charges"},
    hold: {word: "Hold", verb: "holds"},
    export: {word: "Export", verb: "exports"},
    skip: {word: "Skip", verb: "skips an export"},
};
const HIDDEN = "Charges, exports and skipped exports are hidden while the SoC isn't trusted.";
const STRIP = 34;
const LANE = 21;
const MARKER = 25;

export function socTrusted(timeline) {
    return timeline.why ? timeline.why.soc_trusted === true
        : timeline.headline?.soc_now != null;
}

export function noChartWords(timeline) {
    return timeline.slots?.length ? "Every half-hour of this plan has passed."
        : "This plan has no half-hours to draw.";
}

const sentenceCase = text => text.charAt(0).toUpperCase() + text.slice(1);

// One block for each unbroken run of an action. Blocks that overlap in time share the
// strip's height, so two actions in one half-hour both show.
function actionBlocks(range) {
    const blocks = actions.flatMap(action => runs(range.cells,
        cell => cell.slot?.actions.includes(action) ? action : null))
        .sort((a, b) => a.lo - b.lo);
    let group = [];
    let end = -Infinity;
    for (const block of blocks) {
        if (block.lo >= end) group = [];
        const used = new Set(group.filter(other => other.hi > block.lo).map(({lane}) => lane));
        block.lane = 0;
        while (used.has(block.lane)) block.lane += 1;
        group.push(block);
        block.group = group;
        end = Math.max(end, block.hi);
    }
    for (const block of blocks) block.lanes = Math.max(...block.group.map(({lane}) => lane + 1));
    return blocks;
}

// A dated action of the plan that its half-hours don't carry, such as an EV hold
// without an end. Without this the strip would read as "nothing planned".
function alsoPlanned(timeline, blocks, range, dates) {
    const drawn = new Set(blocks.map(({key}) => key));
    return (timeline.lines ?? []).filter(({kind}) =>
        (kind === "hold" || (socTrusted(timeline) && ["charge", "export"].includes(kind)))
        && !drawn.has(kind)).flatMap(line => {
        const lo = Math.max(Date.parse(line.start) || range.start, range.start);
        const hi = Date.parse(line.end);
        if (hi <= range.start) return [];
        return [`Also in the plan: ${line.kind} ${Number.isFinite(hi)
            ? spanWords(range, {lo, hi: Math.min(hi, range.end)}, dates)
            : `from ${timeWord(range, lo, dates)}, with no end given`}.`];
    });
}

function planSentence(timeline, blocks, range, dates) {
    const trusted = socTrusted(timeline);
    const kinds = [...new Set(blocks.map(({key}) => key))];
    const parts = kinds.map(kind => `${ACTION_WORDS[kind].verb} ${listWords(blocks
        .filter(({key}) => key === kind).map(block => spanWords(range, block, dates)))}`);
    const also = alsoPlanned(timeline, blocks, range, dates);
    const separator = blocks.length > kinds.length ? "; " : ", ";
    const main = parts.length ? `${sentenceCase(parts.join(separator))}.`
        : also.length ? "" : trusted ? "No charge, hold or export is planned."
            : "No hold is planned.";
    return [main, ...also, trusted ? "" : HIDDEN].filter(Boolean).join(" ");
}

function markerStrip({markers, range, x, width, from, top}) {
    if (!markers) return null;
    const {annotations, selectedAnnotation, selectAnnotation} = markers;
    const rowEnds = [];
    const badges = [];
    const buttons = annotations.map((annotation, i) => {
        const at = Date.parse(annotation.at);
        // A reason seen just before the plan was made stands at its start.
        if (!(at >= range.cells[0].at && at <= range.end)) return null;
        const line = x(Math.max(at, range.start));
        const cx = Math.max(12, Math.min(width - 12, line));
        // Stagger overlapping badges without moving their time anchors.
        const freeRow = rowEnds.findIndex(last => Math.abs(cx - last) >= MARKER);
        const row = freeRow < 0 ? rowEnds.length : freeRow;
        rowEnds[row] = cx;
        const cy = top + 17 + row * MARKER;
        // Stop at a badge that stands in the way, so its number stays clear.
        const above = badges.filter(badge => Math.abs(badge.cx - line) < 12 && badge.cy < cy);
        const start = Math.max(from, ...above.map(badge => badge.cy + 11));
        badges.push({cx, cy});
        const select = () => selectAnnotation(i);
        return html`<g key=${i} class="why-chart-marker" data-annotation=${i}
            role="button" tabindex="0" aria-pressed=${selectedAnnotation === i}
            aria-labelledby=${`why-annotation-${i}`} onClick=${select} onKeyDown=${event => {
                if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    select();
                }
            }}>
            <line x1=${line} x2=${line} y1=${start} y2=${cy - 11}/>
            <circle cx=${cx} cy=${cy} r="11"/>
            <text x=${cx} y=${cy} text-anchor="middle" dominant-baseline="central">${i + 1}</text>
        </g>`;
    });
    return {buttons, height: rowEnds.length ? 8 + rowEnds.length * MARKER : 0};
}

function drawStrip({blocks, range, x, width, selectedLine, markers}) {
    const sized = blocks.map(block => {
        const left = x(block.lo);
        const full = x(block.hi) - left;
        const {word} = ACTION_WORDS[block.key];
        return {...block, left, word, wide: Math.max(1.5, full - 1),
            middle: left + full / 2, fits: textWidth(word) + 6 <= full};
    });
    const flags = layoutFlags(sized.filter(({fits}) => !fits)
        .map(({word, middle}) => ({text: word, at: middle})), width);
    const top = flags.height + 2;
    const strip = Math.max(STRIP, LANE * Math.max(1, ...blocks.map(({lanes}) => lanes)));
    const height = top + strip + 2;
    const spanLo = selectedLine && Math.max(range.start, Date.parse(selectedLine.start));
    const spanHi = selectedLine && Math.min(range.end, Date.parse(selectedLine.end));
    const shapes = html`<g>
        ${[STRIP / 2, strip - STRIP / 2].map(middle => html`<line key=${middle}
            class="lane-rule chart-track" x1="1" x2=${width - 1} y1=${top + middle}
            y2=${top + middle}/>`)}
        ${sized.map(({key, left, wide, lane, lanes, middle, word, fits, lo}) => {
            const tall = strip / lanes;
            const y = top + lane * tall;
            return html`<g key=${`${key}-${lo}`}>
                <rect class=${`action ${key}`} x=${left} y=${y} width=${wide}
                    height=${tall - (lane < lanes - 1 ? 1 : 0)} rx=${Math.min(4, wide / 3)}/>
                ${fits ? html`<text class="chart-word" x=${middle} y=${y + tall / 2}
                    text-anchor="middle" dominant-baseline="central">${word}</text>` : null}
            </g>`;
        })}
        <${Flags} flags=${flags} to=${at => {
            const block = sized.find(({middle, fits}) => !fits && middle === at);
            return top + (block?.lane ?? 0) * strip / (block?.lanes ?? 1);
        }}/>
        ${spanHi > spanLo ? html`<g>
            <rect class="line-span" x=${x(spanLo)} y="0" width=${x(spanHi) - x(spanLo)}
                height=${height}/>
            <path class="line-edge" d=${`M${x(spanLo)},${height} H${x(spanHi)}`}/>
        </g>` : null}
    </g>`;
    return {height, shapes, strip: markerStrip({markers, range, x, width, from: top - 2, top: height})};
}

export function PlanCard({timeline, dates, range = planRange(timeline, dates?.timeZone),
    selected, onSelect, markers, selectedLine, children}) {
    const title = "What ha-spark plans";
    if (!range) {
        return html`<${Card} title=${title} sentence=${noChartWords(timeline)}>${children}<//>`;
    }
    // Skips and charges need a trusted SoC, whatever the payload carries.
    const blocks = actionBlocks(range).filter(({key}) => socTrusted(timeline) || key === "hold");
    return html`<${Card} title=${title}
        sentence=${planSentence(timeline, blocks, range, dates)}>
        <${Chart} name=${title} range=${range} selected=${selected} onSelect=${onSelect}
            draw=${({x, width}) =>
                drawStrip({blocks, range, x, width, selectedLine, markers})}/>
        ${children}
    <//>`;
}

// The planner's own points, for a trusted SoC only. The first is the reading the plan was made with.
function forecastPoints(timeline, range) {
    return (timeline.soc ?? []).map(({at, soc_pct}) => ({at: Date.parse(at), value: soc_pct}))
        .filter(({at, value}) => at >= range.start && at <= range.end && Number.isFinite(value));
}

function batterySentence(timeline, points, range, dates) {
    const [first] = points;
    const high = points.reduce((best, point) => point.value > best.value ? point : best);
    const low = points.reduce((best, point) => point.value < best.value ? point : best);
    const figure = ({value}) => `${value.toFixed(0)}%`;
    // Only the plan's own first point is a reading; a later one was a forecast.
    const now = first.at === Date.parse(timeline.now) ? `${figure(first)} now.`
        : `The plan expected ${figure(first)} by now.`;
    if (figure(high) !== figure(first)) {
        return `${now} Reaches ${figure(high)} ${atTime(range, high.at, dates)}.`;
    }
    return figure(low) === figure(first) ? `${now} Stays there.`
        : `${now} Down to ${figure(low)} ${atTime(range, low.at, dates)}.`;
}

function drawBattery({timeline, points, x, width}) {
    const {min_soc: least, target_soc: target} = timeline.headline;
    const height = 112;
    const values = [...points.map(({value}) => value), least ?? 0, target ?? 0];
    const top = Math.min(100, Math.max(50, Math.ceil(Math.max(...values) / 10) * 10));
    const y = value => height - 1 - value / top * (height - 24);
    const first = points[0];
    const high = points.reduce((best, point) => point.value > best.value ? point : best);
    const figure = value => `${value.toFixed(0)}%`;
    const nowEnd = textWidth(figure(first.value)) + 10;
    const showHigh = figure(high.value) !== figure(first.value);
    const highSize = textWidth(figure(high.value));
    const highX = Math.max(nowEnd, Math.min(width - highSize - 1, x(high.at) - highSize / 2));
    const line = points.map(({at, value}) => `${x(at)},${y(value)}`);
    const right = x(points.at(-1).at);
    const minWords = `minimum ${number(least)}%`;
    const targetWords = target == null ? "" : `target ${number(target)}%`;
    const targetLeft = width - textWidth(targetWords, 11) - 2;
    // Keep the target's words clear of the highest figure.
    const below = showHigh && highX + highSize > targetLeft
        && Math.abs(y(high.value) - y(target)) < 26;
    return {height, shapes: html`<g>
        ${points.length > 1 ? html`<svg x="0" y="0" width=${right} height=${height}>
            <path class="series soc-forecast chart-tint" d=${
                `M-9,${height + 9} L-9,${y(first.value)} L${line.join(" L")} L${right + 9},${
                    y(points.at(-1).value)} L${right + 9},${height + 9} Z`}/>
        </svg>` : null}
        ${least == null ? null : html`<line class="soc-min" x1="0" x2=${width}
                y1=${y(least)} y2=${y(least)}/>
            <text class="chart-axis chart-halo" x="3"
                y=${y(least) + (height - y(least) > 16 ? 13 : -5)}>${minWords}</text>`}
        ${target == null ? null : html`<line class="soc-target" x1="0" x2=${width}
                y1=${y(target)} y2=${y(target)}/>
            <text class="chart-axis chart-halo" x=${width - 2} text-anchor="end"
                y=${y(target) + (below ? 13 : -5)}>${targetWords}</text>`}
        <circle class="soc-point" cx=${Math.max(4, x(first.at))} cy=${y(first.value)} r="3.5"/>
        <text class="chart-figure chart-halo" x="1" y=${y(first.value) - 8}>${
            figure(first.value)}</text>
        ${showHigh ? html`<circle class="soc-point" cx=${x(high.at)} cy=${y(high.value)} r="3.5"/>
            <text class="chart-figure chart-halo" x=${highX} y=${y(high.value) - 8}>${
                figure(high.value)}</text>` : null}
    </g>`};
}

const number = value => Number(Number(value).toFixed(0));

export function BatteryCard({timeline, dates, range = planRange(timeline, dates?.timeZone),
    selected, onSelect, children}) {
    const title = "Battery";
    if (!socTrusted(timeline)) {
        return html`<${Card} title=${title}
            sentence="No forecast is shown while the SoC isn't trusted.">
            ${timeline.why?.soc_reason ? html`<p>${timeline.why.soc_reason}</p>` : null}
            ${children}
        <//>`;
    }
    const points = range ? forecastPoints(timeline, range) : [];
    if (!points.length) {
        return html`<${Card} title=${title} sentence=${range
            ? "This plan has no battery forecast." : noChartWords(timeline)}>${children}<//>`;
    }
    return html`<${Card} title=${title} sentence=${batterySentence(timeline, points, range, dates)}>
        <${Chart} name=${title} range=${range} selected=${selected} onSelect=${onSelect}
            draw=${({x, width}) => drawBattery({timeline, points, x, width})}/>
        ${children}
    <//>`;
}
