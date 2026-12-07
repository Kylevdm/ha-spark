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
        recorded = slot["operating_mode"]
        if recorded == "authority_unknown" and slot["native_mode"] in {
            "observe", "protect", "optimise",
        }:
            recorded = slot["native_mode"]
        mode = {"authority_unknown": "mode not recorded"}.get(recorded, recorded.capitalize())
        assert mode in words
        # The mode is known only at the half-hour's start, so the row claims
        # only that start, never the whole half-hour.
        assert ("Nothing was written while in Observe" in words) == (mode == "Observe")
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
        soc_status = "unavailable" if scenario == "activity-fresh" else "not recorded"
        assert f"Overnight plan and actual SoC {soc_status}." in summary
        assert glance.locator(".activity-soc svg").count() == 0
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


@pytest.mark.parametrize("preview_origin", ["activity-mode", "activity-mode-seen"], indirect=True)
@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_activity_mode_cards_rows_and_filters(browser, preview_origin, width):
    scenario, origin = preview_origin
    payload = fixture_payload(scenario, "activity")
    events = payload["events"]
    page = browser.new_page(viewport={"width": width, "height": 860}, service_workers="block")
    errors = []
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", lambda route: (
        route.continue_() if route.request.url.startswith(f"{origin}/") else route.abort()
    ))
    url = f"{origin}/api/activity"
    page.route(url, lambda route: route.fulfill(json=payload | {"events": [
        {"kind": "activity_canary", "at": events[0]["at"]},
        *[event | {"code": "activity_canary"} for event in events],
    ]}))
    try:
        page.goto(f"{origin}/#/activity")
        glance = page.get_by_role("region", name="Day at a glance")
        glance.wait_for()
        assert f"Mode changes: {len(events)}" in glance.inner_text()
        for label in ("Export windows", "Command results", "Notifications"):
            assert f"{label}: 0" in glance.inner_text()
        assert "What happened: unavailable" not in glance.inner_text()
        assert "marks a mode change" in glance.inner_text()
        assert glance.locator(".activity-ribbon > :nth-child(19).is-marked").count() == 1
        cards = glance.locator(".activity-card").all()
        assert len(cards) == len(events) + len(payload["axle_events"])
        assert [card.get_attribute("data-kind") for card in cards] == (
            ["mode", None] + ["mode"] * (len(events) - 1)
        )

        if width <= 1024:
            page.get_by_role("button", name="See more", exact=True).click()
        spine = page.locator("#activity-spine")
        spine.wait_for()
        assert page.evaluate("document.documentElement.scrollWidth") == width
        mode_rows = spine.locator('.activity-row[data-kind="mode"]')
        assert mode_rows.count() == len(events)
        mode_cards = glance.locator('.activity-card[data-kind="mode"]')
        requesters = {"cli": "command line", "ingress": "Home Assistant", "system": "ha-spark",
                      "unknown": "unknown"}
        for event, card, row in zip(events, mode_cards.all(), mode_rows.all(), strict=True):
            at = event["at"][11:16]
            for item in (card, row):
                words = item.inner_text()
                assert "Mode change" in words
                assert f"{event['from'].capitalize()} → {event['to'].capitalize()}" in words
                assert f"Requester: {requesters[event['requester']]}" in words
                assert (f"Seen at {at}" in words) == event["seen"]
                assert "applied" not in words.casefold()
            assert row.locator("time").inner_text() == at
        assert "activity_canary" not in page.locator("main").inner_text()
        assert_no_dumps(page, "activity")
        shot = render.SHOTS / scenario / f"activity-mode-rows-{width}.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=shot, full_page=True)

        chips = spine.get_by_role("group", name="Filter activity")
        chips.get_by_role("button", name="Mode", exact=True).click()
        assert spine.locator(".activity-row").count() == mode_rows.count() == len(events)
        for label in ("Export", "Commands", "Notifications"):
            chips.get_by_role("button", name=label, exact=True).click()
            assert "unavailable" not in spine.inner_text()
            assert not spine.locator(".activity-row").count()
            assert "Nothing recorded this day." in spine.inner_text()

        page.unroute(url)
        page.route(url, lambda route: route.fulfill(json=payload | {"events": []}))
        page.reload()
        if width <= 1024:
            page.get_by_role("button", name="See more", exact=True).click()
        chips.get_by_role("button", name="Mode", exact=True).click()
        assert "Nothing recorded this day." in spine.inner_text()
        assert not errors, "\n".join(errors)
    finally:
        page.close()


@pytest.mark.parametrize("preview_origin", ["activity-events", "activity-events-native"],
                         indirect=True)
@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_activity_export_command_and_notification_cards(browser, preview_origin, width):
    scenario, origin = preview_origin
    payload = fixture_payload(scenario, "activity")
    native = scenario == "activity-events-native"
    page = browser.new_page(viewport={"width": width, "height": 860}, service_workers="block")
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
        text = glance.inner_text()
        assert f"Export windows: {2 if native else 1}" in text
        assert f"Command results: {0 if native else 3}" in text
        assert f"Notifications: {0 if native else 2}" in text
        exports = glance.locator('.activity-card[data-kind="export"]').all()
        assert "Export window 10:00–11:00" in exports[-1].inner_text()
        assert exports[-1].locator("p").all_inner_texts()[:2] == [
            "09:56 Export armed", "10:00 Export started",
        ]
        if native:
            assert "10:23 Export stopped over the site limit" in exports[-1].inner_text()
            assert "18:15 Export accepted" in exports[0].inner_text()
            assert "23:45" in exports[0].inner_text() and "00:15" in exports[0].inner_text()
        else:
            assert "11:01 Cleanup verified" in exports[0].inner_text()
            commands = glance.locator('.activity-card[data-kind="command"]')
            assert commands.count() == 1
            assert commands.locator("strong").inner_text() == "Command result · 09:14"
            assert commands.locator("p").inner_text() == "Clock sync · Refused"
            notices = glance.locator('.activity-card[data-kind="notification"]')
            assert notices.count() == 1
            assert notices.locator("strong").inner_text() == "Notifications"
            assert notices.locator("p").all_inner_texts() == [
                "V2L request, 20:00", "Other notification, 19:42",
            ]
        if width <= 1024:
            page.get_by_role("button", name="See more", exact=True).click()
        spine = page.locator("#activity-spine")
        spine.wait_for()
        assert page.evaluate("document.documentElement.scrollWidth") == width
        assert "applied" not in page.locator("main").inner_text().casefold()
        assert "future_notice" not in page.locator("main").inner_text()
        assert_no_dumps(page, "activity")
        shot = render.SHOTS / scenario / f"activity-events-{width}.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=shot, full_page=True)
        for label, kind in (("Export", "export"), ("Commands", "command"),
                            ("Notifications", "notification")):
            spine.get_by_role("button", name=label, exact=True).click()
            expected = [event["at"][11:16] for event in payload["events"] if event["kind"] == kind]
            activity_rows = spine.locator(".activity-row")
            assert activity_rows.evaluate_all("rows => rows.map(r => r.dataset.kind)") == (
                [kind] * len(expected)
            )
            assert activity_rows.locator("time").all_inner_texts() == expected
            assert ("Nothing recorded this day." in spine.inner_text()) == (not expected)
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
