"""Whole-app guards used by each screenshot render: wording, page width and contrast."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from playwright.sync_api import Page


JSON_DUMP = re.compile(
    r'\{\s*(?:"[^"\n]*"\s*:|\})|'
    r'\[\s*(?:[\[{\]]|"|(?:null|true|false|-?\d+(?:\.\d+)?(?:e[+-]?\d+)?)\s*[,\]])', re.I,
)


def assert_no_dumps(page: Page, screen: str) -> None:
    scope = page.locator("body")
    assert not scope.locator("pre").count()
    text = scope.text_content()
    assert not JSON_DUMP.search(text), f"{screen} renders JSON"
    assert "Model:" not in text and "Strategy:" not in text


SCHEMES = ("dark", "light")

# Contrast as drawn (#1079): colours are composited through every ancestor's background and
# opacity. Text needs 4.5:1 and a chart mark 3:1 in its fill or its outline.
# Every shape in a chart is a mark, except the grid, the invisible half-hour buttons and the
# tint behind a selected plan line. A new chart drawn in HTML adds its marks to HTML_MARKS.
# Not measured: gradients, CSS filters, and text in ::before or ::after. Don't use them for
# anything that must be readable without extending this check.
CONTRAST = r"""() => {
    const NOT_MARKS = ".slot-grid, .lane-rule, .slot-hit, .line-span";
    const HTML_MARKS = [
        [".activity-ribbon > :is([class*=is-charge], .is-export, .is-hold, .is-none)", null],
        [".activity-swatch", null],
        [".carbon-swatch", "::before"],
    ];
    const CLEAR = [0, 0, 0, 0];
    function parse(text) {
        const srgb = text.startsWith("color(srgb");
        if (text === "none") return CLEAR;
        if (!srgb && !text.startsWith("rgb")) throw new Error(`Can't measure the colour ${text}`);
        const [r, g, b, a = 1] = text.match(/-?[\d.]+(?:e-?\d+)?/g).map(Number);
        return srgb ? [r * 255, g * 255, b * 255, a] : [r, g, b, a];
    }
    const mix = (top, under, share) => top.map((value, i) =>
        i === 3 ? 1 : value * share + under[i] * (1 - share));
    const over = (top, under) => mix(top, under, top[3]);
    const fade = (color, share) => [color[0], color[1], color[2], color[3] * share];
    const isSvg = el => el instanceof SVGElement && el.localName !== "svg";
    const paint = (style, name) => fade(parse(style[name]), Number(style[`${name}Opacity`]));

    // Filled shapes drawn earlier in the same chart that surround this one.
    function shapesUnder(el) {
        const svg = isSvg(el) ? el.ownerSVGElement : null;
        if (!svg) return [];
        const box = el.getBoundingClientRect();
        return [...svg.querySelectorAll("rect, circle")].filter(shape => {
            const own = shape.getBoundingClientRect();
            return shape !== el
                && shape.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING
                && own.left < box.left && own.right > box.right
                && own.top <= box.top + 2 && own.bottom >= box.bottom - 2;
        }).map(shape => {
            const style = getComputedStyle(shape);
            return fade(paint(style, "fill"), Number(style.opacity));
        });
    }
    function drawn(el, color) {
        const chain = [];
        for (let node = el; node; node = node.parentElement) chain.unshift(node);
        const under = shapesUnder(el);
        function draw(i, behind) {
            const style = getComputedStyle(chain[i]);
            let inner = isSvg(chain[i]) ? behind : over(parse(style.backgroundColor), behind);
            if (i === chain.length - 1) {
                inner = over(color, under.reduce((below, shape) => over(shape, below), inner));
            } else {
                inner = draw(i + 1, inner);
            }
            return mix(inner, behind, Number(style.opacity));
        }
        return draw(0, [255, 255, 255, 1]);
    }
    function luminance(color) {
        const [r, g, b] = color.map(value => {
            const part = value / 255;
            return part <= .04045 ? part / 12.92 : ((part + .055) / 1.055) ** 2.4;
        });
        return .2126 * r + .7152 * g + .0722 * b;
    }
    function ratio(first, second) {
        const [a, b] = [luminance(first), luminance(second)];
        return (Math.max(a, b) + .05) / (Math.min(a, b) + .05);
    }
    const contrast = (el, color) => ratio(drawn(el, color), drawn(el, CLEAR));
    const visible = el => el.checkVisibility({visibilityProperty: true});
    const failures = new Set();
    const counts = {texts: 0, marks: 0};
    function report(kind, el, words, value, least) {
        counts[kind] += 1;
        if (value < least) {
            const name = `${el.localName}.${el.getAttribute("class") ?? ""}`;
            failures.add(`${name} ${words.trim().slice(0, 40)}: ${value.toFixed(2)}:1`);
        }
    }

    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
        const node = walker.currentNode;
        const el = node.parentElement;
        if (!node.data.trim() || el.closest("title, option, textarea, script, style")
            || el.closest(":disabled, [aria-disabled=true]") || !visible(el)) continue;
        const range = document.createRange();
        range.selectNodeContents(node);
        if (!range.getClientRects().length) continue;
        const style = getComputedStyle(el);
        report("texts", el, node.data,
            contrast(el, isSvg(el) ? paint(style, "fill") : parse(style.color)), 4.5);
    }
    for (const el of document.querySelectorAll("input, select, textarea")) {
        if (el.disabled || !visible(el) || ["checkbox", "radio"].includes(el.type)) continue;
        // drawn() composites the control's own background too.
        report("texts", el, "value", contrast(el, parse(getComputedStyle(el).color)), 4.5);
        if (el.placeholder) {
            const style = getComputedStyle(el, "::placeholder");
            report("texts", el, "placeholder",
                contrast(el, fade(parse(style.color), Number(style.opacity))), 4.5);
        }
    }
    for (const el of document.querySelectorAll(
        "main svg :is(path, polyline, polygon, rect, circle, ellipse, line)")) {
        if (el.matches(NOT_MARKS) || !visible(el)) continue;
        const box = el.getBoundingClientRect();
        if (!box.width && !box.height) continue;
        const style = getComputedStyle(el);
        // A line paints no fill, though its computed fill is black.
        const names = [el.localName !== "line" && "fill",
            parseFloat(style.strokeWidth) && "stroke"].filter(Boolean);
        const best = Math.max(0, ...names.map(name => contrast(el, paint(style, name))));
        report("marks", el, el.textContent, best, 3);
    }
    for (const [selector, pseudo] of HTML_MARKS) {
        for (const el of document.querySelectorAll(selector)) {
            if (!visible(el)) continue;
            const style = getComputedStyle(el, pseudo);
            const share = Number(style.opacity);
            const colors = [style.backgroundColor,
                parseFloat(style.borderTopWidth) ? style.borderTopColor : "none",
                style.boxShadow.match(/^(?:rgb|color)[^)]*\)/)?.[0] ?? "none"];
            // A swatch is measured against what its parent draws, not its own fill.
            const behind = pseudo ? el : el.parentElement;
            const best = Math.max(...colors.map(color =>
                contrast(behind, fade(parse(color), share))));
            report("marks", el, el.textContent, best, 3);
        }
    }
    return {failures: [...failures], ...counts};
}"""


def assert_look(page: Page, scheme: str) -> None:
    """No sideways page scroll, and every text and chart mark has its contrast as drawn."""
    widths = page.evaluate(
        "[document.documentElement.scrollWidth, document.documentElement.clientWidth]")
    assert widths[0] <= widths[1], f"{scheme}: the page scrolls sideways, {widths}"
    result = page.evaluate(CONTRAST)
    assert result["texts"], "nothing was measured"
    assert not result["failures"], f"{scheme}: " + "\n".join(result["failures"])


def shoot(page: Page, path: Path, *, full_page: bool = True) -> None:
    """Check and capture the page in both schemes; each file name carries its scheme."""
    path.parent.mkdir(parents=True, exist_ok=True)
    was_dark = page.evaluate("matchMedia('(prefers-color-scheme: dark)').matches")
    for scheme in SCHEMES:
        page.emulate_media(color_scheme=scheme)
        assert_look(page, scheme)
        page.screenshot(path=path.with_name(f"{path.stem}-{scheme}.png"), full_page=full_page)
    page.emulate_media(color_scheme="dark" if was_dark else "light")


@pytest.mark.parametrize("text", [
    'Fallback: {"active":true}', '{\n "nested": {}}', '["observe","protect"]',
    "[12,34]", "{}", "[]",
])
def test_dump_pattern_catches_structured_json(text: str) -> None:
    assert JSON_DUMP.search(text)
