import {html, useState, useRef, useLayoutEffect}
    from "../vendor/htm-3.1.1-preact-standalone.module.js";
import {ActionLanes, SolarLane} from "./lanes.js";
import {bandClass} from "./carbon.js";
import {SocLane} from "./soc.js";

// The API has already resolved the household clock, including repeated hours.
export function clock(instant) {
    return instant.slice(0, 10) + " " + instant.slice(11, 16) + " " + instant.slice(19);
}

export function relativeClock(instant, now) {
    const time = instant.slice(11, 16);
    // Use UTC midnights only for calendar arithmetic on the written dates.
    const day = Date.parse(instant.slice(0, 10));
    const today = Date.parse(now.slice(0, 10));
    if (day === today) return `${time} today`;
    if (day === today + 86400000) return `${time} tomorrow`;
    const date = new Date(day);
    const weekday = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"][date.getUTCDay()];
    const month = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
        "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"][date.getUTCMonth()];
    return `${weekday} ${date.getUTCDate()} ${month} at ${time}`;
}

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

export function SlotGridLines({grid, labels, top, bottom, labelY}) {
    return grid.cells.map((at, i) => {
        const label = labels.get(at);
        const x = grid.xMs(at);
        return html`<g key=${at}>
            <line class="slot-grid" x1=${x} x2=${x} y1=${top} y2=${bottom}/>
            ${i % 6 === 0 && label ? html`<text class="axis-label" x=${x} y=${labelY}>
                <tspan x=${x}>${label.slice(11, 16)} ${label.slice(19)}</tspan>
                <tspan x=${x} dy="16">${label.slice(0, 10)}</tspan>
            </text>` : null}
        </g>`;
    });
}

// Floor on the chart's household slot grid, not on the browser's wall clock.
export function floorSlot(now, start, duration) {
    return start + Math.floor((now - start) / duration) * duration;
}

function WhyMarkers({markers, grid, start, end}) {
    const {annotations, selectedAnnotation, selectAnnotation} = markers;
    const rowEnds = [];
    return annotations.map((annotation, i) => {
        const at = Date.parse(annotation.at);
        if (!(at >= start && at <= end)) return null;
        const x = grid.xMs(at);
        // Stagger overlapping badges without moving their time anchors.
        const freeRow = rowEnds.findIndex(last => x - last >= 22);
        const row = freeRow < 0 ? rowEnds.length : freeRow;
        rowEnds[row] = x;
        const y = 36 + row * 24;
        const select = () => selectAnnotation(i);
        return html`<g key=${i} class="why-chart-marker" data-annotation=${i}
            role="button" tabindex="0" aria-pressed=${selectedAnnotation === i}
            aria-labelledby=${`why-annotation-${i}`} onClick=${select} onKeyDown=${event => {
                if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    select();
                }
            }}>
            <line x1=${x} x2=${x} y1=${y} y2="675"/>
            <circle cx=${x + 10} cy=${y} r="10"/>
            <text x=${x + 10} y=${y} text-anchor="middle" dominant-baseline="central">${i + 1}</text>
        </g>`;
    });
}

export function Axis({timeline, selectedLine, history, carbon, markers, anchorView}) {
    const [selected, setSelected] = useState(null);
    const scroll = useRef(null);
    const slots = timeline.slots;
    const horizon = Date.parse(timeline.horizon_start);
    const today = Date.parse(timeline.today_start);
    const start = today < horizon ? today : horizon;
    const duration = timeline.slot_minutes * 60000;
    const end = Date.parse(slots?.at(-1)?.start) + duration;
    const anchor = anchorView ? floorSlot(Date.parse(timeline.now), start, duration) : null;
    useLayoutEffect(() => {
        const scroller = scroll.current;
        if (!scroller || anchor == null || !(anchor >= start && anchor < end)) return;
        const phone = window.matchMedia("(width < 48rem)");
        let previous = null;
        function updatePosition() {
            if (phone.matches) {
                previous = scroller.scrollLeft;
                scroller.scrollLeft = slotGrid(start, end, duration).xMs(anchor);
            } else if (previous != null) {
                scroller.scrollLeft = previous;
                previous = null;
            }
        }
        updatePosition();
        phone.addEventListener("change", updatePosition);
        return () => {
            phone.removeEventListener("change", updatePosition);
            if (previous != null) scroller.scrollLeft = previous;
        };
    }, [anchorView, anchor, start, end, duration]);
    if (!slots?.length) return null;
    const grid = slotGrid(start, end, duration);
    const {width, left, right, xMs, x, slotWidth, cells} = grid;
    const labels = new Map([...(history?.buckets ?? []), ...slots]
        .map(slot => [Date.parse(slot.start), slot.start]));
    const rows = new Map((carbon?.rows ?? []).map(row => [Date.parse(row.start), row]));
    const endsAt = carbon?.ends_at ? Date.parse(carbon.ends_at) : null;
    const detail = selected == null ? null : slots[selected];
    const soc = detail ? timeline.soc?.find(point =>
        Date.parse(point.at) === Date.parse(detail.start))?.soc_pct : null;
    return html`<section aria-label="Plan timeline">
        <p>Household clock · select a half-hour for its numbers</p>
        <div ref=${scroll} class="chart-scroll" tabindex="0" aria-label="Scrollable plan chart">
            <svg viewBox=${`0 0 ${width} 730`} width=${width} height="730"
                 role="group" aria-label="Half-hour plan forecast">
                <${SlotGridLines} grid=${grid} labels=${labels} top=${35} bottom=${675} labelY=${695}/>
                ${selectedLine ? html`<rect class="line-span"
                    x=${Math.max(xMs(horizon), x(selectedLine.start))} y="35"
                    width=${Math.max(0, Math.min(right, x(selectedLine.end))
                        - Math.max(xMs(horizon), x(selectedLine.start)))} height="640"/>` : null}
                <${SocLane} timeline=${timeline} x=${x} left=${xMs(horizon)} right=${right}/>
                <${SolarLane} timeline=${timeline} history=${history} x=${x}
                    slotWidth=${slotWidth} left=${left} right=${right}/>
                <g aria-label="Grid carbon intensity by half-hour">
                    <text class="lane-label" x="4" y="285">Carbon</text>
                    ${cells.map(at => {
                        const row = rows.get(at);
                        if (!row) return null;
                        return html`<rect key=${at}
                            class=${`carbon-cell ${bandClass(row.index)} ${row.estimated ? "carbon-estimated" : ""}`}
                            x=${xMs(at)} y="270" width=${slotWidth} height="40">
                            <title>${clock(row.start)}–${clock(row.end)} ·
                                ${number(row.gco2, 0)} gCO2/kWh · ${row.index}
                                ${row.estimated ? " · estimated" : ""}</title>
                        </rect>`;
                    })}
                    ${endsAt != null && endsAt >= start && endsAt < end ? html`<g>
                        <line class="carbon-end" x1=${xMs(endsAt)} x2=${xMs(endsAt)} y1="264" y2="316"/>
                        <text class="carbon-end-label" x=${xMs(endsAt)} y="258">
                            carbon forecast ends here</text>
                    </g>` : null}
                </g>
                <${ActionLanes} timeline=${timeline} x=${x} slotWidth=${slotWidth}
                    left=${left} right=${right}/>
                <line class="now-marker" x1=${x(timeline.now)} x2=${x(timeline.now)} y1="24" y2="675"/>
                <text class="now-label" x=${x(timeline.now)} y="18">now</text>
                ${slots.map((slot, i) => html`<rect key=${slot.start}
                    class=${selected === i ? "slot-hit selected" : "slot-hit"}
                    x=${x(slot.start)} y="35" width=${slotWidth} height="640"
                    tabindex="0" role="button" aria-label=${clock(slot.start)}
                    aria-pressed=${selected === i}
                    onClick=${() => setSelected(i)}
                    onKeyDown=${event => {
                        if (event.key === "Enter" || event.key === " ") {
                            event.preventDefault();
                            setSelected(i);
                        }
                    }}><title>${clock(slot.start)}</title></rect>`)}
                ${markers && html`<${WhyMarkers} markers=${markers} grid=${grid}
                    start=${start} end=${end}/>`}
            </svg>
        </div>
        ${detail ? html`<section class="slot-details" aria-live="polite">
            <h2><time datetime=${detail.start}>${clock(detail.start)}</time></h2>
            <p>Slot totals cover only the time still to come.</p>
            <dl>
                <div><dt>Import price</dt><dd>£ ${number(detail.import_price, 4)}/kWh</dd></div>
                <div><dt>Export price</dt><dd>£ ${number(detail.export_price, 4)}/kWh</dd></div>
                <div><dt>Cheap fraction</dt><dd>${number(detail.cheap_frac, 3)}</dd></div>
                <div><dt>Solar forecast</dt><dd>${number(detail.solar_raw_kwh)} kWh</dd></div>
                <div><dt>Solar after haircut</dt><dd>${number(detail.solar_kwh)} kWh</dd></div>
                <div><dt>SoC forecast</dt><dd>${soc == null ? "—" : `${number(soc, 1)}%`}</dd></div>
                <div><dt>Load forecast</dt><dd>${number(detail.load_kwh)} kWh</dd></div>
                <div><dt>Actions</dt><dd>${detail.actions.join(", ") || "—"}</dd></div>
            </dl>
        </section>` : null}
    </section>`;
}
