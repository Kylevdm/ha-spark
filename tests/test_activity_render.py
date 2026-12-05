"""Activity-specific behavior using the real ingress assets and offline preview."""

import pytest

from tests import test_ui_render as render
from tests.test_ui_guard import assert_no_dumps
from tests.test_ui_preview import fixture_payload
from tests.ui_preview import PREVIOUS_DAY

pw = pytest.importorskip("playwright.sync_api")
pytestmark = pytest.mark.ui
browser = render.browser
preview_origin = render.preview_origin


def assert_plan_asks(scope, payload):
    asks = scope.locator('[data-kind="plan"]').all()
    assert len(asks) == len(payload["slots"])
    for row, slot in zip(asks, payload["slots"], strict=True):
        words = row.inner_text()
        assert "applied" not in words.casefold()
        assert "Asked for at the start of the half-hour" in words
        assert slot["slot_start"][11:16] in words
        mode = {"authority_unknown": "mode not recorded"}.get(
            slot["operating_mode"], slot["operating_mode"].capitalize(),
        )
        assert mode in words
        assert ("Nothing was written" in words) == (mode == "Observe")
        assert ("Hold not recorded" in words) == (slot["hold_state"] == "unknown")
        assert ("Charge rate not recorded" in words) == (slot["ask"] == "charge_unrecorded")
        if slot["ask"] == "charge_unrecorded":
            assert " A" not in words and "No change" not in words


@pytest.mark.parametrize("preview_origin", [
    "base", "native", "activity-noaxle", "activity-empty", "activity-fresh",
], indirect=True)
@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_activity_glance_spine_and_filters(browser, preview_origin, width):
    scenario, origin = preview_origin
    payload = fixture_payload(scenario, "activity")
    page = browser.new_page(
        viewport={"width": width, "height": 860}, timezone_id="America/New_York",
        service_workers="block",
    )
    errors = []
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", lambda route: (
        route.continue_() if route.request.url.startswith(f"{origin}/") else route.abort()
    ))
    try:
        page.goto(f"{origin}/#/activity")
        glance = page.get_by_role("region", name="Day at a glance")
        glance.wait_for()
        spine = page.locator("#activity-spine")
        toggle = page.get_by_role("button", name="See more", exact=True)
        render.assert_navigation(page, width)
        nav = page.get_by_role("navigation", name="Main navigation")
        assert nav.evaluate("nav => nav.scrollWidth <= nav.clientWidth"), nav.evaluate(
            "nav => [nav.scrollWidth, nav.clientWidth]",
        )
        assert page.evaluate("document.documentElement.scrollWidth") == width
        assert glance.locator('[role="presentation"]').count() == 48
        assert "What happened: unavailable" in glance.inner_text()
        summary = glance.inner_text()
        assert ("Half-hour asks: unavailable" in summary) == (scenario == "activity-fresh")
        assert ("Axle events: unavailable" in summary) == (
            scenario in {"activity-noaxle", "activity-fresh"}
        )
        assert ("Nothing recorded this day." in summary) == (scenario == "activity-empty")
        unrecorded = int(scenario == "base")
        assert ("1 half-hour with charge rate not recorded" in summary) == bool(unrecorded)
        assert "0 half-hours with charge rate not recorded" not in summary
        ribbon = glance.locator(".activity-ribbon")
        assert ribbon.locator(".is-charge-unrecorded").count() == unrecorded
        if unrecorded:
            background = "cell => getComputedStyle(cell).backgroundColor"
            tone = ribbon.locator(".is-charge-unrecorded").evaluate(background)
            assert tone != ribbon.locator(".is-charge").first.evaluate(background)
            assert tone != ribbon.locator(".is-none").first.evaluate(background)
        assert glance.locator('[data-kind="plan"]').count() == 0
        if width > 1024:
            assert spine.is_visible() and not toggle.is_visible()
            left, right = glance.bounding_box(), spine.bounding_box()
            assert left and right and left["y"] == right["y"]
            assert left["x"] + left["width"] < right["x"]
        else:
            assert not spine.is_visible() and toggle.is_visible()
            toggle.click()
            spine.wait_for()
            assert page.get_by_role("button", name="See less").get_attribute(
                "aria-expanded",
            ) == "true"
        assert_plan_asks(spine, payload)

        chips = spine.get_by_role("group", name="Filter activity")
        for label, kind in (("Plan asks", "plan"), ("Axle", "axle"), ("Mode", None),
                            ("Export", None), ("Commands", None), ("Notifications", None)):
            chip = chips.get_by_role("button", name=label, exact=True)
            chip.click()
            assert chip.get_attribute("aria-pressed") == "true"
            kinds = spine.locator(".activity-row").evaluate_all(
                "rows => rows.map(r => r.dataset.kind)",
            )
            inventory = payload["slots"] if kind == "plan" else payload["axle_events"]
            count = len(inventory) if kind else 0
            assert kinds == [kind] * count
            assert ("What happened: unavailable" in spine.inner_text()) == (kind is None)
            assert ("Axle events: unavailable" in spine.inner_text()) == (
                kind == "axle" and scenario in {"activity-noaxle", "activity-fresh"}
            )
            assert ("Half-hour asks: unavailable" in spine.inner_text()) == (
                kind == "plan" and scenario == "activity-fresh"
            )
        chips.get_by_role("button", name="Plan asks").click()
        assert_no_dumps(page, "activity")
        shot = render.SHOTS / scenario / f"activity-plan-asks-{width}.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=shot, full_page=True)
        if scenario in {"base", "native"}:
            assert page.get_by_role("button", name="Newer").is_disabled()
            with page.expect_response(f"{origin}/api/activity?day={PREVIOUS_DAY}"):
                page.get_by_role("button", name="Older").click()
            page.locator(f'.activity-day time[datetime="{PREVIOUS_DAY}"]').wait_for()
            assert page.get_by_role("button", name="Older").is_disabled()
            assert page.get_by_role("button", name="Newer").is_enabled()
            assert_plan_asks(spine, fixture_payload(scenario, "activity-previous-day"))
        assert not errors, "\n".join(errors)
    finally:
        page.close()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_failed_page_read_removes_old_day_and_refresh_retries(browser, preview_origin):
    _, origin = preview_origin
    page = browser.new_page(service_workers="block")
    try:
        page.route("**/*", lambda route: (
            route.continue_() if route.request.url.startswith(f"{origin}/") else route.abort()
        ))
        page.goto(f"{origin}/#/activity")
        older = page.get_by_role("button", name="Older")
        older.wait_for()
        url = f"{origin}/api/activity?day={PREVIOUS_DAY}"
        page.route(url, lambda route: route.fulfill(status=500, json={"error": "private_canary"}))
        older.click()
        refresh = page.get_by_role("button", name="Refresh", exact=True)
        refresh.wait_for()
        assert "Activity unavailable." in page.locator("main").inner_text()
        assert page.locator(".activity-layout, .activity-day").count() == 0
        assert "private_canary" not in page.locator("main").inner_text()
        page.unroute(url)
        with page.expect_response(url):
            refresh.click()
        page.locator(f'.activity-day time[datetime="{PREVIOUS_DAY}"]').wait_for()
        assert not refresh.count()
    finally:
        page.close()
