// Plan's "Prices" and "Solar and house use" cards, from now to the end of the plan.
import {html} from "../vendor/htm-3.1.1-preact-standalone.module.js";
import {number} from "./axis.js";
import {
    areaPath, Card, Chart, Flags, layoutFlags, listWords, runs, spanWords, stepPath, textWidth,
} from "./chart.js";

// With more narrow blocks than this, prices in the blocks can't be read: a tariff with a
// new price each half-hour gets a column for each price instead.
const NARROW_BLOCKS = 6;

// Whole pence, unless that would give two different prices the same words. Prices that
// still read the same at two decimals count as one here; the details have them in full.
function penceWords(cells, field) {
    const prices = [...new Set(cells.map(({slot}) => slot[field]))];
    const at = digits => price => `${Number((price * 100).toFixed(digits)) + 0}p`;
    const digits = [0, 1].find(digits =>
        new Set(prices.map(at(digits))).size === prices.length) ?? 2;
    return at(digits);
}

function priceBlocks(cells, field, words) {
    return runs(cells, ({slot}) => words(slot[field])).map(block => ({...block,
        price: block.cells[0].slot[field],
        cheap: field === "import_price"
            && block.cells.every(({slot}) => slot.cheap_frac >= .5)}));
}

function priceSentence(blocks, words, range, dates) {
    // One price for each different wording, cheapest first.
    const prices = [...new Map(blocks.map(({key, price}) => [key, price])).values()]
        .sort((a, b) => a - b);
    const spans = price => blocks.filter(({key}) => key === words(price))
        .map(block => spanWords(range, block, dates));
    const [low, high] = [prices[0], prices.at(-1)];
    if (low === high) return `${words(low)} throughout.`;
    if (prices.length === 2) {
        // Name the times of whichever price has fewer of them.
        const [named, other] = spans(low).length <= spans(high).length ? [low, high] : [high, low];
        return `${words(named)} ${listWords(spans(named))}, otherwise ${words(other)}.`;
    }
    return `lowest ${words(low)} ${spans(low)[0]}, highest ${words(high)} ${spans(high)[0]}.`;
}

function priceRow({field, blocks, words, x, width, top}) {
    const sized = blocks.map(block => {
        const left = x(block.lo);
        const full = x(block.hi) - left;
        return {...block, left, full, middle: left + full / 2,
            fits: textWidth(words(block.price), 11) + 4 <= full};
    });
    const narrow = sized.filter(({fits}) => !fits);
    const kind = ({cheap}) => field === "export_price" ? "is-export"
        : cheap ? "is-cheap" : "is-other";
    if (narrow.length <= NARROW_BLOCKS) {
        const flags = layoutFlags(narrow.map(({price, middle}) =>
            ({text: words(price), at: middle})), width);
        const y = top + flags.height + 1;
        return {height: flags.height + 28, shapes: html`<g>
            ${sized.map(block => html`<g key=${block.lo}>
                <rect class=${`price-block ${kind(block)}`} x=${block.left + .5} y=${y}
                    width=${Math.max(1, block.full - 1.5)} height="25"
                    rx=${Math.min(4, block.full / 3)}/>
                ${block.fits ? html`<text x=${block.middle} y=${y + 13} text-anchor="middle"
                    class=${kind(block) === "is-other" ? "chart-value" : "chart-word is-small"}
                    dominant-baseline="central">${words(block.price)}</text>` : null}
            </g>`)}
            <${Flags} flags=${flags} top=${top}/>
        </g>`};
    }
    const prices = sized.map(({price}) => price);
    const [low, high] = [Math.min(...prices), Math.max(...prices)];
    const [least, most] = [Math.min(0, low), Math.max(0, high)];
    const flags = layoutFlags([low, high].map(price => {
        const block = sized.find(block => block.price === price);
        return {text: words(price), at: block.middle};
    }), width);
    const base = top + flags.height + 2;
    const y = price => base + (most - price) / (most - least || 1) * 66;
    return {height: flags.height + 70, shapes: html`<g>
        ${sized.map(block => html`<rect key=${block.lo} class=${`price-column ${field}`}
            x=${block.left} width=${Math.max(1, block.full - 1)}
            y=${Math.min(y(block.price), y(0)) - 1}
            height=${Math.abs(y(block.price) - y(0)) + 1}/>`)}
        <line class="lane-rule" x1="0" x2=${width} y1=${y(0)} y2=${y(0)}/>
        <${Flags} flags=${flags} top=${top} to=${at =>
            y(sized.find(({middle}) => middle === at).price) - top - 2}/>
    </g>`};
}

export function PricesCard({range, dates, selected, onSelect, children}) {
    const title = "Prices";
    const rows = ["import_price", "export_price"].map(field => {
        const words = penceWords(range.cells, field);
        return {field, words, name: field === "import_price" ? "Import" : "Export",
            blocks: priceBlocks(range.cells, field, words)};
    }).filter(({field, blocks}) => field === "import_price"
        || blocks.some(({cells}) => cells.some(({slot}) => slot[field] !== 0)));
    const sentence = `${rows.map(({name, blocks, words}) =>
        `${name}: ${priceSentence(blocks, words, range, dates)}`).join(" ")} Pence for each kWh.`;
    return html`<${Card} title=${title} sentence=${sentence}>
        <${Chart} name=${title} range=${range} selected=${selected} onSelect=${onSelect}
            draw=${({x, width}) => {
                let top = 0;
                const shapes = rows.map(({field, name, blocks, words}) => {
                    const named = rows.length > 1;
                    if (named) top += 15;
                    const row = priceRow({field, blocks, words, x, width, top});
                    const drawn = html`<g key=${field} class=${`price-row ${field}`}>
                        ${named ? html`<text class="chart-axis chart-halo" x="0" y=${top - 3}>${
                            name}</text>` : null}
                        ${row.shapes}
                    </g>`;
                    top += row.height + 4;
                    return drawn;
                });
                return {height: top, shapes};
            }}/>
        ${children}
    <//>`;
}

// A shaded solar area with lines over it, on one scale from zero.
export function drawEnergy({cells, area, lines, x, width}) {
    const height = 92;
    const values = cells.flatMap(cell => [area, ...lines].map(({value}) => value(cell)))
        .filter(value => value != null);
    const most = Math.max(0, ...values);
    const y = value => height - 1 - value / (most || 1) * (height - 20);
    return {height, shapes: html`<g>
        ${most > 0 ? html`<line class="slot-grid" x1="0" x2=${width} y1=${y(most)} y2=${y(most)}/>`
            : null}
        <line class="lane-rule" x1="0" x2=${width} y1=${height - 1} y2=${height - 1}/>
        <path class=${`series chart-area ${area.className}`}
            d=${areaPath(cells, area.value, x, y, height - 1)}/>
        ${lines.map(({className, value}) => html`<path key=${className}
            class=${`series ${className}`} d=${stepPath(cells, value, x, y)}/>`)}
        <text class="chart-axis chart-halo" x="0" y=${y(most) - 5}>${number(most)} kWh</text>
    </g>`};
}

export function SolarCard({range, selected, onSelect, children}) {
    const title = "Solar and house use";
    const unknown = range.cells.some(({slot}) => slot.solar_kwh == null);
    return html`<${Card} title=${title} sentence=${`Shaded: solar after haircut. Dashed: ${
        ""}solar forecast before it. Line: house use. kWh each half-hour.${
        unknown ? " Gaps: solar isn't known." : ""}`}>
        <${Chart} name=${title} range=${range} selected=${selected} onSelect=${onSelect}
            draw=${({x, width}) => drawEnergy({cells: range.cells, x, width,
                area: {className: "solar_kwh", value: ({slot}) => slot.solar_kwh},
                lines: [
                    {className: "solar_raw_kwh", value: ({slot}) => slot.solar_raw_kwh},
                    {className: "load_kwh", value: ({slot}) => slot.load_kwh},
                ]})}/>
        ${children}
    <//>`;
}
