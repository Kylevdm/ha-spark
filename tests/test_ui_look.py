"""Navigation, status line and the shared look check in a browser (pytest -m ui, #1079)."""

from __future__ import annotations

import pytest

from tests.test_ui_guard import assert_look, assert_no_dumps, shoot
from tests.test_ui_preview import fixture_payload
from tests.ui_preview import FIXED_TIME, TIMEZONE

pytestmark = pytest.mark.ui
pw = pytest.importorskip("playwright.sync_api")

from tests.test_ui_render import (  # noqa: E402
    SCREENS,
    SHOTS,
    assert_navigation,
    browser,
    preview_origin,
)

__all__ = ["browser", "preview_origin"]
BASE = pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
CHART = '<main><svg width="99" height="99"><rect {} width="50" height="50"/></svg></main>'


def open_page(browser: pw.Browser, width: int = 390) -> pw.Page:
    page = browser.new_page(viewport={"width": width, "height": 900}, timezone_id=TIMEZONE,
                            locale="en-GB", service_workers="block")
    page.clock.set_fixed_time(FIXED_TIME)
    return page


@pytest.mark.parametrize("body", [
    '<p style="color: #888">pale</p>',
    '<div style="opacity: .5"><p>faded by its parent</p></div>',
    '<svg><rect width="99" height="40" fill="#333"/><text x="9" y="20">on a shape</text></svg>',
    '<input value="pale" style="color: #aaa">',
    '<button style="color: #999">Pale</button>',
    CHART.format('fill="#ccc"'),
    CHART.format('fill="#000" fill-opacity=".2"'),
    CHART.format('fill="#ccc" stroke="#000" stroke-width="0"'),
    '<main><svg><line x2="50" y1="9" y2="9" stroke="#ccc"/></svg></main>',
    '<span class="activity-swatch" style="background: #ddd">&nbsp;</span>',
    '<div style="width: 200vw">wide</div>',
])
def test_look_check_catches(browser, body):
    page = open_page(browser)
    try:
        page.set_content(f'<body style="background: #fff; color: #000"><p>Text</p>{body}</body>')
        with pytest.raises(AssertionError, match=r"\d:1|sideways"):
            assert_look(page, "light")
    finally:
        page.close()


@pytest.mark.parametrize("body", [
    '<button disabled style="color: #ccc">Disabled</button>',
    '<p style="color: #ccc; display: none">hidden</p>',
    # A faded fill passes with a full-strength outline (an estimated carbon cell).
    CHART.format('fill="#000" fill-opacity=".2" stroke="#000"'),
])
def test_look_check_allows(browser, body):
    page = open_page(browser)
    try:
        page.set_content(f'<body style="background: #fff; color: #000"><p>Text</p>{body}</body>')
        assert_look(page, "light")
    finally:
        page.close()


@BASE
def test_rail_starts_at_900_px_and_stays_in_view(browser, preview_origin):
    _, origin = preview_origin
    page = open_page(browser, 899)
    try:
        page.goto(f"{origin}/#/plan", wait_until="networkidle")
        for width in (899, 900):
            page.set_viewport_size({"width": width, "height": 600})
            assert_navigation(page, width)
            bar = page.get_by_role("banner").locator(".header-bar")
            assert "Operating mode: Observe" in bar.inner_text()
            assert "Fallback off" in bar.inner_text()
        # On a long page the links and the mode stay where they are.
        page.evaluate("window.scrollTo(0, 500)")
        pw.expect(page.get_by_role("link", name="Home")).to_be_in_viewport(ratio=1)
        pw.expect(bar).to_be_in_viewport(ratio=1)
    finally:
        page.close()


@BASE
def test_loading_status_shows_no_mode(browser, preview_origin):
    _, origin = preview_origin
    page = open_page(browser)
    held = []
    try:
        page.route("**/api/health", lambda route: held.append(route))
        page.goto(f"{origin}/#/home")
        pw.expect(page.locator(".notices")).to_have_text("Loading status…")
        assert not page.locator(".header-bar").count()
        assert not page.locator("main").text_content().strip()
        held.pop().continue_()
        pw.expect(page.locator(".header-bar strong")).to_have_text("Observe")
        pw.expect(page.locator(".notices")).to_have_text("")
    finally:
        page.close()


@BASE
@pytest.mark.parametrize("width", [390, 1280])
def test_several_warnings_show_above_the_content(browser, preview_origin, width):
    _, origin = preview_origin
    health = fixture_payload("base", "health")
    health.update(operating_mode="authority_unknown", daemon="unavailable",
                  configuration={"status": "configuration_repair"})
    health["authority"].update(save_failed=True, transition={"target": "optimise"},
                               fallback={"active": True, "causes": ["soc_integrity"]})
    page = open_page(browser, width)
    try:
        page.route("**/api/health", lambda route: route.fulfill(json=health))
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        assert page.locator(".notices .header-notice p").all_inner_texts() == [
            "Fallback charging is active: SoC reading not trusted.",
            "A change to Optimise is in progress.",
            "No changes are applied until the operating mode is known.",
            "The authority store could not be saved, so writes are blocked.",
            "Stored authority is suspended while the configuration needs repair.",
            "The plan daemon is not running.",
        ]
        assert not page.get_by_role("banner").locator(".header-notice").count()
        notice = page.locator(".header-notice").bounding_box()
        main = page.locator("main").bounding_box()
        assert notice["y"] + notice["height"] <= main["y"]
        shoot(page, SHOTS / "states" / f"warnings-{width}.png")
    finally:
        page.close()


@BASE
@pytest.mark.parametrize("active,words", [(False, "Fallback unknown"), (True, "Fallback active")])
def test_unknown_mode_never_says_fallback_off(browser, preview_origin, active, words):
    _, origin = preview_origin
    health = fixture_payload("base", "health")
    health["operating_mode"] = "authority_unknown"
    health["authority"]["fallback"]["active"] = active
    page = open_page(browser)
    try:
        page.route("**/api/health", lambda route: route.fulfill(json=health))
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        bar = page.locator(".header-bar").inner_text()
        assert "Unknown" in bar and words in bar and "Fallback off" not in bar
    finally:
        page.close()


@BASE
@pytest.mark.parametrize("screen", SCREENS)
@pytest.mark.parametrize("state", ["repair", "daemon", "failed"])
def test_unavailable_states(browser, preview_origin, screen, state):
    _, origin = preview_origin
    health = fixture_payload("base", "health")
    if state == "repair":
        health["configuration"] = {"status": "configuration_repair"}
    elif state == "daemon":
        health["daemon"] = "unavailable"
    page = open_page(browser)
    try:
        page.route("**/api/health", lambda route: route.fulfill(
            status=503 if state == "failed" else 200, json=health,
        ))
        page.goto(f"{origin}/#/{screen}", wait_until="networkidle")
        # A mocked reply can arrive after the network looks idle.
        pw.expect(page.locator(".notices")).not_to_contain_text("Loading status")
        notices = page.locator(".notices").inner_text()
        if state == "failed":
            assert "Could not load current authority" in notices
            assert page.locator(".notices").get_by_role("button", name="Refresh status").count()
            assert not page.locator(".header-bar").count()
            assert not page.locator("main > *").count()
        else:
            assert ("needs repair" if state == "repair" else "daemon is not running") in notices
            assert page.locator(".header-bar").count()
        assert_no_dumps(page, screen)
        for width in (390, 1280):
            page.set_viewport_size({"width": width, "height": 900})
            shoot(page, SHOTS / "states" / f"{screen}-{state}-{width}.png")
    finally:
        page.close()


@BASE
def test_failed_read_hides_the_mode_on_the_mode_screen(browser, preview_origin):
    _, origin = preview_origin
    page = open_page(browser)
    try:
        page.goto(f"{origin}/#/mode", wait_until="networkidle")
        pw.expect(page.get_by_role("heading", name="Operating mode: Observe")).to_be_visible()
        page.route("**/api/health", lambda route: route.fulfill(status=503))
        page.get_by_role("button", name="Refresh status").click()
        pw.expect(page.locator(".notices")).to_contain_text("Could not load current authority")
        shown = page.locator("body").text_content()
        assert "Observe" not in shown and "Fallback" not in shown
    finally:
        page.close()


@BASE
def test_a_short_rail_scrolls_to_its_last_link(browser, preview_origin):
    _, origin = preview_origin
    page = open_page(browser, 1280)
    try:
        page.set_viewport_size({"width": 1280, "height": 260})
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        link = page.get_by_role("navigation").get_by_role("link", name="Settings")
        pw.expect(link).not_to_be_in_viewport()
        link.focus()
        pw.expect(link).to_be_in_viewport(ratio=1)
        # The rail scrolled, not the page.
        assert page.evaluate("window.scrollY") == 0
    finally:
        page.close()


def test_look_check_refuses_a_colour_it_cannot_measure(browser):
    page = open_page(browser)
    try:
        page.set_content('<p style="background: color-mix(in oklab, red, blue)">Text</p>')
        with pytest.raises(pw.Error, match="Can't measure the colour"):
            assert_look(page, "light")
    finally:
        page.close()
