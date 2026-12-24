"""Colours live only in the token block, and each token has its contrast (no browser, #1079)."""

import re
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "ha_spark" / "api" / "static"
SCREEN_CSS = ("home", "plan", "activity", "mode", "statistics", "settings")
CARBON = tuple(f"carbon-{band}" for band in ("very-low", "low", "moderate", "high", "very-high"))
# CSS colour keywords (the greys in both spellings) and the system colours.
NAMED = set("""
aliceblue antiquewhite aqua aquamarine azure beige bisque black blanchedalmond blue blueviolet
brown burlywood cadetblue chartreuse chocolate coral cornflowerblue cornsilk crimson cyan darkblue
darkcyan darkgoldenrod darkgray darkgreen darkgrey darkkhaki darkmagenta darkolivegreen darkorange
darkorchid darkred darksalmon darkseagreen darkslateblue darkslategray darkslategrey darkturquoise
darkviolet deeppink deepskyblue dimgray dimgrey dodgerblue firebrick floralwhite forestgreen fuchsia
gainsboro ghostwhite gold goldenrod gray green greenyellow grey honeydew hotpink indianred indigo
ivory khaki lavender lavenderblush lawngreen lemonchiffon lightblue lightcoral lightcyan
lightgoldenrodyellow lightgray lightgreen lightgrey lightpink lightsalmon lightseagreen lightskyblue
lightslategray lightslategrey lightsteelblue lightyellow lime limegreen linen magenta maroon
mediumaquamarine mediumblue mediumorchid mediumpurple mediumseagreen mediumslateblue
mediumspringgreen mediumturquoise mediumvioletred midnightblue mintcream mistyrose moccasin
navajowhite navy oldlace olive olivedrab orange orangered orchid palegoldenrod palegreen
paleturquoise palevioletred papayawhip peachpuff peru pink plum powderblue purple rebeccapurple red
rosybrown royalblue saddlebrown salmon sandybrown seagreen seashell sienna silver skyblue slateblue
slategray slategrey snow springgreen steelblue tan teal thistle tomato turquoise violet wheat white
whitesmoke yellow yellowgreen canvas canvastext linktext visitedtext activetext buttonface
buttontext buttonborder field fieldtext highlight highlighttext selecteditem selecteditemtext mark
marktext graytext accentcolor accentcolortext
""".split())
LITERAL = re.compile(
    r"#[0-9a-f]{3,8}\b|\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color|light-dark)\(", re.I)
# A colour given to an element from a script: fill="...", stroke: "...", style="color: ...".
SCRIPT_COLOUR = re.compile(
    r"""(?:fill|stroke|color|background(?:-?color)?)\s*[=:]\s*["'`]?\s*([#\w-]+\(?)""", re.I)


def css_colours(css: str) -> list[str]:
    """Every literal colour in the declarations of a stylesheet."""
    found = []
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    for value in re.findall(r"[\w-]+\s*:\s*([^;{}]+)[;}]", css):
        value = re.sub(r"--[\w-]+", "", value)
        found += LITERAL.findall(value)
        found += [word for word in re.findall(r"[a-z]+", value.lower()) if word in NAMED]
    return found


def script_colours(script: str) -> list[str]:
    return [value for value in SCRIPT_COLOUR.findall(script)
            if LITERAL.match(value) or value.lower() in NAMED]


def split_tokens() -> tuple[dict[str, dict[str, str]], str]:
    """The dark and light tokens, and the rest of app.css."""
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    block = re.search(
        r":root \{(.*?)\}\n@media \(prefers-color-scheme: light\) \{\s*:root \{(.*?)\}\s*\}",
        css, re.S)
    assert block, "app.css must hold the token block"
    schemes = {
        scheme: dict(re.findall(r"--([\w-]+):\s*(#[0-9a-f]{6});", part))
        for scheme, part in zip(("dark", "light"), block.groups(), strict=True)
    }
    return schemes, css[:block.start()] + css[block.end():]


TOKENS, REST = split_tokens()


def contrast(first: str, second: str) -> float:
    def luminance(colour: str) -> float:
        parts = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [p / 12.92 if p <= .04045 else ((p + .055) / 1.055) ** 2.4 for p in parts]
        return .2126 * linear[0] + .7152 * linear[1] + .0722 * linear[2]

    high, low = sorted((luminance(first), luminance(second)), reverse=True)
    return (high + .05) / (low + .05)


def test_colours_only_in_the_token_block() -> None:
    assert css_colours(REST) == []
    for path in sorted(STATIC.rglob("*.css")):
        if path.name != "app.css":
            assert css_colours(path.read_text(encoding="utf-8")) == [], path.name
    for path in sorted(STATIC.rglob("*.js")):
        if path.parent.name != "vendor":
            assert script_colours(path.read_text(encoding="utf-8")) == [], path.name


@pytest.mark.parametrize("css", [
    "a { color: #fff; }", "a { border: 1px solid RED }", "a { fill: rgb(1 2 3); }",
    "@media (width > 1px) { a { background: var(--x, #123456); } }", "a { color: ButtonText; }",
])
def test_css_guard_catches_a_literal_colour(css: str) -> None:
    assert css_colours(css)


def test_css_guard_allows_tokens() -> None:
    assert not css_colours(
        "/* #852 red */ a { color: var(--red); background: transparent; fill: currentColor; "
        "border: 1px solid color-mix(in srgb, var(--text) 13%, transparent); }")


@pytest.mark.parametrize("script", [
    '<rect fill="#fff"/>', "el.style.color = 'red'", '<p style="background: rgb(1, 2, 3)">',
])
def test_script_guard_catches_a_literal_colour(script: str) -> None:
    assert script_colours(script)


def test_both_schemes_define_every_token_that_is_used() -> None:
    assert TOKENS["dark"].keys() == TOKENS["light"].keys()
    sheets = "".join(p.read_text(encoding="utf-8") for p in STATIC.glob("*.css"))
    defined = set(re.findall(r"(--[\w-]+)\s*:", sheets))
    assert set(re.findall(r"var\((--[\w-]+)", sheets)) <= defined


@pytest.mark.parametrize("scheme", ["dark", "light"])
def test_token_contrast(scheme: str) -> None:
    token = TOKENS[scheme]
    for name in ("text", "muted", "accent", "warning", "error"):
        for behind in ("background", "surface"):
            assert contrast(token[name], token[behind]) >= 4.5, (name, behind)
    assert contrast(token["warning"], token["warning-background"]) >= 4.5
    for name in ("nav-text", "nav-muted", "nav-mark"):
        assert contrast(token[name], token["nav"]) >= 4.5, name
    for name in ("solar", "hold", "export", "rate-unrecorded", *CARBON):
        assert contrast(token[name], token["surface"]) >= 3, name


def test_each_screen_has_its_stylesheet_after_the_shared_one() -> None:
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    assert re.findall(r'href="static/([\w-]+)\.css"', page) == ["app", *SCREEN_CSS]
    assert {path.stem for path in STATIC.rglob("*.css")} == {"app", *SCREEN_CSS}


def test_no_style_is_left_without_a_use() -> None:
    script = "\n".join(path.read_text() for path in STATIC.rglob("*.js")
                       if "vendor" not in path.parts)
    # Classes a script builds from a value: `is-${copy.tone}`, `soc-${kind}`, carbon bands.
    built = {f"is-{tone}" for tone in re.findall(r'tone: "(\w+)"', script)}
    built |= {"soc-planned", "soc-actual", *CARBON}
    unused = []
    for path in sorted(STATIC.rglob("*.css")):
        css = re.sub(r"/\*.*?\*/", "", path.read_text(), flags=re.S)
        selectors = " ".join(re.findall(r"([^{};]+)\{", css))
        unused += [f"{path.name}: .{name}"
                   for name in sorted(set(re.findall(r"\.([a-zA-Z][\w-]*)", selectors)) - built)
                   if not re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", script)]
    assert unused == []
