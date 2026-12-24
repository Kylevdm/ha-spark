// The frame every Plan chart card shares: one time range, one time line and one
// selection. It draws what it is given and fetches nothing.
import {html, useLayoutEffect, useRef, useState}
    from "../vendor/htm-3.1.1-preact-standalone.module.js";
import {formatDate, utcToHousehold} from "../dates.js";
import {floorSlot} from "./axis.js";

const TICK_ROOM = 38;
const FLAG_ROW = 15;

const shift = (instant, ms) => new Date(Date.parse(`${instant.slice(0, 16)}Z`) + ms)
    .toISOString().slice(0, 16);

function withOffset(at, timeZone) {
    const wall = utcToHousehold(new Date(at).toISOString(), timeZone).slice(0, 16);
    const minutes = Math.round(Date.parse(`${wall}Z`) / 60000) - Math.floor(at / 60000);
    const part = value => String(value).padStart(2, "0");
    return `${wall}:00${minutes < 0 ? "-" : "+"}${part(Math.floor(Math.abs(minutes) / 60))}:${
        part(Math.abs(minutes) % 60)}`;
}

// The household clock comes from the server's own strings, which carry the offset
// that tells a repeated hour apart. Only an instant no row names is worked out here.
function makeRange({start, end, first, current, duration, rows, reference, timeZone, slots,
    fromNow, toNow}) {
    const strings = new Map(rows.map(row => [Date.parse(row), row]));
    const instant = at => strings.get(at) ?? (timeZone ? withOffset(at, timeZone)
        : `${shift(reference, at - Date.parse(reference))}:00${reference.slice(19)}`);
    const cells = [];
    for (let at = first; at < end; at += duration) {
        cells.push({at, start: instant(at), lo: Math.max(at, start),
            hi: Math.min(at + duration, end), slot: slots?.get(at) ?? null});
    }
    const seen = new Set();
    const repeated = new Set();
    for (const wall of [...cells.map(cell => cell.start), instant(end)]) {
        if (seen.has(wall.slice(0, 16))) repeated.add(wall.slice(0, 13));
        seen.add(wall.slice(0, 16));
    }
    return {current, start, end, duration, cells, fromNow, toNow, instant, repeated};
}

// From the current half-hour to the end of the plan. A plan that is no longer new
// loses the half-hours that have passed; null means there is nothing to draw.
export function planRange(timeline, timeZone, current = Date.now()) {
    const slots = timeline.slots;
    if (!slots?.length) return null;
    const duration = timeline.slot_minutes * 60000;
    const origin = Date.parse(slots[0].start);
    const made = Date.parse(timeline.now) || origin;
    const end = Date.parse(slots.at(-1).start) + duration;
    const first = Math.max(origin, floorSlot(Math.max(made, current), origin, duration));
    if (first >= end) return null;
    return makeRange({
        start: Math.max(first, made), end, first, current, duration, timeZone,
        rows: slots.map(slot => slot.start), reference: slots.at(-1).start,
        slots: new Map(slots.map(slot => [Date.parse(slot.start), slot])),
        fromNow: true, toNow: false,
    });
}

// From midnight to the moment the plan was made, which is where its own part starts.
export function todayRange(timeline, rows, timeZone, current = Date.now()) {
    const start = Date.parse(timeline.today_start);
    const end = Date.parse(timeline.now);
    const duration = timeline.slot_minutes * 60000;
    if (!(end > start)) return null;
    return makeRange({
        start, end, first: start, current, duration, rows: [timeline.today_start, ...rows],
        reference: timeline.today_start, timeZone, fromNow: false,
        toNow: current < floorSlot(end, start, duration) + duration,
    });
}

// "16:00", with the offset only for an hour the clock shows twice.
export function wall(range, at) {
    const instant = range.instant(at);
    const offset = instant.length > 16 ? instant.slice(19) : "";
    return range.repeated.has(instant.slice(0, 13)) && offset
        ? `${instant.slice(11, 16)} ${offset}` : instant.slice(11, 16);
}

// The time alone says which day it is within one day from the range's start.
export function timeWord(range, at, dates) {
    if (range.fromNow && at <= range.start) return "now";
    const time = wall(range, at);
    if (Math.max(range.end, at) - range.start <= 24 * 3600000) return time;
    const day = at => Date.parse(range.instant(at).slice(0, 10));
    const days = (day(at) - day(range.start)) / 86400000;
    return days === 0 ? time : days === 1 ? `${time} tomorrow`
        : `${time} on ${formatDate(range.instant(at), dates?.format, dates?.now)}`;
}

export function atTime(range, at, dates) {
    const word = timeWord(range, at, dates);
    return word === "now" ? word : `at ${word}`;
}

export const spanWords = (range, {lo, hi}, dates) =>
    `${timeWord(range, lo, dates)}–${timeWord(range, hi, dates)}`;

export function listWords(words) {
    return words.length < 2 ? words.join("")
        : `${words.slice(0, -1).join(", ")} and ${words.at(-1)}`;
}

// Neighbouring half-hours with the same key become one block. A null key is a gap.
export function runs(cells, key) {
    const out = [];
    for (const cell of cells) {
        const value = key(cell);
        const last = out.at(-1);
        if (value == null) continue;
        if (last && last.key === value && last.hi === cell.lo) {
            last.hi = cell.hi;
            last.cells.push(cell);
        } else {
            out.push({key: value, lo: cell.lo, hi: cell.hi, cells: [cell]});
        }
    }
    return out;
}

let context;
export function textWidth(text, size = 12) {
    context ??= document.createElement("canvas").getContext("2d");
    context.font = `700 ${size}px system-ui, sans-serif`;
    return context.measureText(text).width;
}

// Words for blocks too narrow to hold them: each stands on its own line above its
// block. Placed from the right, so no line from a block runs through another word.
export function layoutFlags(items, width) {
    const placed = [];
    for (const {text, at} of [...items].sort((a, b) => b.at - a.at)) {
        const size = textWidth(text, 11) + 7;
        const x = Math.max(0, Math.min(at, width - size));
        const clear = row => placed.every(flag => (flag.row < row
            ? !(at >= flag.x && at <= flag.x + flag.size)
            : flag.row === row ? x + size <= flag.x || x >= flag.x + flag.size
                : !(flag.at >= x && flag.at <= x + size)));
        const free = row => placed.every(flag => flag.row !== row
            || x + size <= flag.x || x >= flag.x + flag.size);
        let row = 0;
        while (row <= placed.length && !clear(row)) row += 1;
        if (row > placed.length) {
            row = 0;
            while (!free(row)) row += 1;
        }
        placed.push({text, at, x, size, row});
    }
    const rows = Math.max(0, ...placed.map(flag => flag.row + 1));
    return {placed, rows, height: rows * FLAG_ROW + (rows ? 3 : 0)};
}

export function Flags({flags, top = 0, to}) {
    return flags.placed.map(({text, at, x, row}) => {
        const y = top + (flags.rows - row) * FLAG_ROW;
        return html`<g key=${`${at}-${text}`}>
            <line class="chart-leader" x1=${at} x2=${at} y1=${y - 11} y2=${top + (to?.(at) ?? flags.height)}/>
            <text class="chart-flag" x=${x + 4} y=${y - 2}>${text}</text>
        </g>`;
    });
}

function useWidth() {
    const ref = useRef(null);
    const [width, setWidth] = useState(0);
    useLayoutEffect(() => {
        const measure = () => setWidth(ref.current?.clientWidth ?? 0);
        measure();
        const observer = new ResizeObserver(measure);
        observer.observe(ref.current);
        return () => observer.disconnect();
    }, []);
    return [ref, width];
}

function ticks(range, x, width) {
    return range.cells.flatMap(({at, start, lo}) => {
        const [hour, minute] = [Number(start.slice(11, 13)), start.slice(14, 16)];
        return minute === "00" && hour % 6 === 0 && lo === at
            && x(at) >= TICK_ROOM && x(at) <= width - TICK_ROOM ? [at] : [];
    });
}

function Selector({name, range, x, width, height, selected, onSelect}) {
    const {cells} = range;
    const index = cells.findIndex(cell => cell.at === selected);
    const choose = i => onSelect(cells[Math.max(0, Math.min(cells.length - 1, i))].at);
    const moves = {ArrowRight: index + 1, ArrowUp: index + 1, Home: 0, End: cells.length - 1,
        ArrowLeft: index - 1, ArrowDown: index - 1};
    return html`<rect class="slot-hit chart-hit" x="0" y="0" width=${width} height=${height}
        tabindex="0" role="slider" aria-label=${`${name}: choose a half-hour`}
        aria-valuemin="0" aria-valuemax=${cells.length - 1} aria-valuenow=${Math.max(0, index)}
        aria-valuetext=${index < 0 ? "No half-hour chosen" : wall(range, cells[index].at)}
        onClick=${event => {
            const at = event.clientX - event.currentTarget.getBoundingClientRect().left;
            const hit = cells.findIndex(cell => at < x(cell.hi));
            choose(hit < 0 ? cells.length - 1 : hit);
        }}
        onKeyDown=${event => {
            if (!Object.hasOwn(moves, event.key)) return;
            event.preventDefault();
            choose(moves[event.key]);
        }}/>`;
}

// `draw({x, width})` returns the height it needs, its shapes and, below them, an
// optional strip for buttons. The drawing repeats the card's sentence, so only the
// selector and those buttons are named for screen readers.
export function Chart({name, range, draw, selected, onSelect}) {
    const [ref, width] = useWidth();
    const x = at => 1 + (at - range.start) / (range.end - range.start) * (width - 2);
    let body = null;
    if (width > 0) {
        const {height, shapes, strip} = draw({x, width});
        const bottom = height + (strip?.height ?? 0);
        const cell = range.cells.find(cell => cell.at === selected);
        const marks = ticks(range, x, width);
        const middle = cell && (x(cell.lo) + x(cell.hi)) / 2;
        body = html`<svg viewBox=${`0 0 ${width} ${bottom + 19}`} width=${width}
            height=${bottom + 19} role="group" aria-label=${name}>
            <g aria-hidden="true">
                ${[range.start, ...marks, range.end].map(at => html`<line key=${at}
                    class="slot-grid" x1=${x(at)} x2=${x(at)} y1="0" y2=${bottom + 3}/>`)}
                ${shapes}
                ${cell ? html`<line class="chart-cursor" x1=${middle} x2=${middle}
                    y1="0" y2=${bottom + 3}/>` : null}
                <text class="chart-axis" x="0" y=${bottom + 16}>
                    ${range.fromNow ? "now" : wall(range, range.start)}</text>
                ${marks.map(at => html`<text key=${at} class="chart-axis" x=${x(at)}
                    y=${bottom + 16} text-anchor="middle">${wall(range, at)}</text>`)}
                <text class="chart-axis" x=${width} y=${bottom + 16} text-anchor="end">
                    ${range.toNow ? "now" : wall(range, range.end)}</text>
            </g>
            ${onSelect ? html`<${Selector} name=${name} range=${range} x=${x} width=${width}
                height=${height} selected=${selected} onSelect=${onSelect}/>` : null}
            ${strip?.buttons}
        </svg>`;
    }
    return html`<div class="chart-frame" ref=${ref}>${body}</div>`;
}

export function Card({title, sentence, className, children}) {
    return html`<section class=${`chart-card ${className ?? ""}`} aria-label=${title}>
        <h2>${title}</h2>
        ${sentence ? html`<p class="chart-sentence">${sentence}</p>` : null}
        ${children}
    </section>`;
}

// Contiguous known values as one stepped outline standing on `base`.
export function areaPath(cells, value, x, y, base) {
    const known = runs(cells, cell => value(cell) == null ? null : "known");
    return known.map(run => `M${x(run.lo)},${base} ${run.cells.map(cell =>
        `L${x(cell.lo)},${y(value(cell))} L${x(cell.hi)},${y(value(cell))}`).join(" ")
    } L${x(run.hi)},${base} Z`).join(" ");
}

export function stepPath(cells, value, x, y) {
    const known = runs(cells, cell => value(cell) == null ? null : "known");
    return known.map(run => run.cells.map((cell, i) =>
        `${i ? "L" : "M"}${x(cell.lo)},${y(value(cell))} L${x(cell.hi)},${y(value(cell))}`)
        .join(" ")).join(" ");
}
