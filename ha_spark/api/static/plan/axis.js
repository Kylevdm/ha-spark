import {html} from "../vendor/htm-3.1.1-preact-standalone.module.js";
import {formatDate, relativeDateTime} from "../dates.js";

// The API has already resolved the household clock, including repeated hours.
const timeLabel = instant => `${instant.slice(11, 16)} ${instant.slice(19)}`;

export function clock(instant, {format, now}) {
    return `${formatDate(instant, format, now)} ${timeLabel(instant)}`;
}

export const relativeClock = relativeDateTime;

export function number(value, digits = 2) {
    return value == null ? "—" : Number(value).toFixed(digits);
}

export function slotGrid(start, end, duration) {
    const width = Math.max(960, (end - start) / duration * 24 + 140);
    const left = 130;
    const right = width - 20;
    const xMs = ms => left + (ms - start) / (end - start) * (right - left);
    const x = at => xMs(Date.parse(at));
    const slotWidth = duration / (end - start) * (right - left);
    const cells = [];
    for (let at = start; at < end; at += duration) cells.push(at);
    return {width, left, right, xMs, x, slotWidth, cells};
}

export function SlotGridLines({grid, labels, top, bottom, labelY, dates}) {
    const interval = dates.format === "long" ? 12 : 6;
    return grid.cells.map((at, i) => {
        const label = labels.get(at);
        const x = grid.xMs(at);
        return html`<g key=${at}>
            <line class="slot-grid" x1=${x} x2=${x} y1=${top} y2=${bottom}/>
            ${i % interval === 0 && label ? html`<text class="axis-label" x=${x} y=${labelY}>
                <tspan x=${x}>${timeLabel(label)}</tspan>
                <tspan x=${x} dy="16">${formatDate(label, dates.format, dates.now)}</tspan>
            </text>` : null}
        </g>`;
    });
}

// Floor on the chart's household slot grid, not on the browser's wall clock.
export function floorSlot(now, start, duration) {
    return start + Math.floor((now - start) / duration) * duration;
}
