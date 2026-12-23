"""Activity-specific behavior using the real ingress assets and offline preview."""

import pytest

from tests import test_ui_render as render
from tests.test_ui_guard import assert_no_dumps, shoot
from tests.test_ui_preview import fixture_payload
from tests.ui_preview import PREVIOUS_DAY

pw = pytest.importorskip("playwright.sync_api")
pytestmark = pytest.mark.ui
browser = render.browser
preview_origin = render.preview_origin


def part_titles(page):
    return page.locator(".activity-part h2").evaluate_all(
        "headings => headings.map(heading => heading.firstChild.textContent.trim())")


def row_starts(scope):
    """The head time of every entry in scope, newest first as drawn."""
    return scope.locator(".activity-row").evaluate_all(
        "rows => rows.map(row => row.querySelector('.activity-entry-head time').textContent)")


def open_plan_entries(scope):
    for button in scope.locator(".activity-plan .activity-toggle").all():
        button.click()


def assert_plan_asks(scope, payload):
    # Equal half-hours are one entry that opens to its half-hours: every slot keeps
    # its own row, with its own time, request and mode.
    open_plan_entries(scope)
    # An entry of one half-hour is its own row.
    rows = scope.locator(
        ".activity-halves li, .activity-plan:not(:has(.activity-toggle))").all()
    assert len(rows) == len(payload["slots"])
    by_start = {row.locator("time").first.get_attribute("datetime"): row for row in rows}
    assert len(by_start) == len(payload["slots"])
    for slot in payload["slots"]:
        row = by_start[slot["slot_start"]]
        words = row.inner_text()
        assert "applied" not in words.casefold()
        assert slot["slot_start"][11:16] in words
        recorded = slot["operating_mode"]
        if recorded == "authority_unknown" and slot["native_mode"] in {
            "observe", "protect", "optimise",
        }:
            recorded = slot["native_mode"]
        mode = {"authority_unknown": "mode not recorded"}.get(recorded, recorded.capitalize())
        assert mode in words
        assert ("ha-spark wrote nothing by itself in Observe" in words) == (mode == "Observe")
        assert ("Hold not recorded" in words) == (slot["hold_state"] == "unknown")
        assert ("Charge rate not recorded" in words) == (slot["ask"] == "charge_unrecorded")
        if slot["ask"] == "charge_unrecorded":
            assert " A" not in words and "No change" not in words


def assert_newest_first(page):
    """The newest entry leads the page, and each day part leads with its own newest."""
    starts = row_starts(page)
    parts = page.locator(".activity-part").all()
    assert [start for part in parts for start in row_starts(part)] == starts
    for part in parts:
        times = row_starts(part)
        assert times == sorted(times, reverse=True), times
    assert starts[0] == max(starts)


@pytest.mark.parametrize("preview_origin", [
    "base", "native", "activity-noaxle", "activity-empty", "activity-fresh",
], indirect=True)
@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_activity_counts_list_and_filters(browser, preview_origin, width):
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
        side = page.get_by_role("region", name="Counts and SoC")
        side.wait_for()
        day = page.locator(".activity-day")
        assert day.bounding_box()["y"] < side.bounding_box()["y"], "the day steps above the counts"
        render.assert_navigation(page, width)
        nav = page.get_by_role("navigation", name="Main navigation")
        assert nav.evaluate("nav => nav.scrollWidth <= nav.clientWidth"), nav.evaluate(
            "nav => [nav.scrollWidth, nav.clientWidth]",
        )
        assert page.evaluate("document.documentElement.scrollWidth") == width
        summary = side.inner_text()
        day_list = page.locator(".activity-list")
        list_text = day_list.inner_text()
        assert "What happened: unavailable" in summary
        assert ("Half-hour asks: unavailable" in summary) == (scenario == "activity-fresh")
        soc_status = "unavailable" if scenario == "activity-fresh" else "not recorded"
        assert f"Overnight plan and actual SoC {soc_status}." in summary
        assert side.locator(".activity-soc svg").count() == 0
        assert ("Axle events: unavailable" in summary) == (
            scenario in {"activity-noaxle", "activity-fresh"}
        )
        assert ("Nothing recorded this day." in list_text) == (
            scenario == "activity-empty"
        )
        unrecorded = int(scenario == "base")
        assert ("1 half-hour with charge rate not recorded" in summary) == bool(unrecorded)
        assert "0 half-hours with charge rate not recorded" not in summary
        swatch = side.locator(".activity-swatch.is-charge-unrecorded")
        assert swatch.count() == unrecorded
        if unrecorded:
            background = "cell => getComputedStyle(cell).backgroundColor"
            tone = swatch.evaluate(background)
            assert tone != side.locator(".activity-swatch.is-charge").first.evaluate(background)
            assert tone != side.locator(".activity-swatch.is-none").first.evaluate(background)
        assert_no_dumps(page, "activity")
        # The mode and the ask are known only at each half-hour's start: the list says so once.
        assert "Planned is what the plan asked for at the start of each half-hour" in list_text

        if payload["slots"]:
            # The parts run newest first, and the newest entry leads the page.
            assert part_titles(page) == ["Morning", "Night"]
            assert_newest_first(page)
            # The day's asks are entries, labelled Planned, with their half-hours inside.
            entries = page.locator('.activity-row[data-kind="plan"]')
            assert entries.count() > 0
            for entry in entries.all():
                head = entry.locator(".activity-entry-head").inner_text().casefold()
                assert "planned" in head and "recorded" not in head
                assert "applied" not in entry.inner_text().casefold()
            assert_plan_asks(page, payload)

        chips = page.get_by_role("group", name="Filter activity")
        counts = side.inner_text()
        for label, kind in (("Plan asks", "plan"), ("Axle", "axle"), ("Mode", None),
                            ("Export", None), ("Commands", None), ("Notifications", None)):
            chip = chips.get_by_role("button", name=label, exact=True)
            chip.click()
            assert chip.get_attribute("aria-pressed") == "true"
            # Grouping and filters never move or change the counts.
            assert side.inner_text() == counts
            kinds = page.locator(".activity-row").evaluate_all(
                "rows => rows.map(r => r.dataset.kind)",
            )
            inventory = payload["slots"] if kind == "plan" else payload["axle_events"]
            if kind == "plan":
                assert set(kinds) <= {"plan"}
                assert bool(kinds) == bool(payload["slots"])
                assert ("Half-hour asks: unavailable" in day_list.inner_text()) == (
                    scenario == "activity-fresh"
                )
            elif kind:
                assert kinds == [kind] * len(inventory)
            else:
                assert kinds == []
            assert ("What happened: unavailable" in day_list.inner_text()) == (kind is None)
            assert ("Axle events: unavailable" in day_list.inner_text()) == (
                kind == "axle" and scenario in {"activity-noaxle", "activity-fresh"}
            )
        chips.get_by_role("button", name="Plan asks").click()
        if width > 1024:
            side_box, list_box = side.bounding_box(), page.locator(".activity-list").bounding_box()
            assert side_box and list_box and side_box["y"] == list_box["y"]
            assert side_box["x"] + side_box["width"] < list_box["x"]
        shot = render.SHOTS / scenario / f"activity-plan-asks-{width}.png"
        shoot(page, shot)
        if scenario in {"base", "native"}:
            assert page.get_by_role("button", name="Newer").is_disabled()
            with page.expect_response(f"{origin}/api/activity?day={PREVIOUS_DAY}"):
                page.get_by_role("button", name="Older").click()
            page.locator(f'.activity-day time[datetime="{PREVIOUS_DAY}"]').wait_for()
            assert page.get_by_role("button", name="Older").is_disabled()
            assert page.get_by_role("button", name="Newer").is_enabled()
            previous = fixture_payload(scenario, "activity-previous-day")
            assert part_titles(page) == ["Evening"]
            assert row_starts(page) == ["23:30"]
            assert_plan_asks(page, previous)
        assert not errors, "\n".join(errors)
    finally:
        page.close()


@pytest.mark.parametrize("preview_origin", ["activity-mode", "activity-mode-seen"], indirect=True)
@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_activity_mode_entries_and_filters(browser, preview_origin, width):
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
        side = page.get_by_role("region", name="Counts and SoC")
        side.wait_for()
        assert f"Mode changes: {len(events)}" in side.inner_text()
        for label in ("Export windows", "Command results", "Notifications"):
            assert f"{label}: 0" in side.inner_text()
        assert "What happened: unavailable" not in side.inner_text()
        assert page.evaluate("document.documentElement.scrollWidth") == width

        chips = page.get_by_role("group", name="Filter activity")
        chips.get_by_role("button", name="Mode", exact=True).click()
        mode_rows = page.locator('.activity-row[data-kind="mode"]')
        assert page.locator(".activity-row").count() == mode_rows.count() == len(events)
        requesters = {"cli": "command line", "ingress": "Home Assistant", "system": "ha-spark",
                      "unknown": "unknown"}
        for event, row in zip(events, mode_rows.all(), strict=True):
            at = event["at"][11:16]
            words = row.inner_text()
            assert "Mode change" in words
            assert "recorded" in row.locator(".activity-entry-head").inner_text().casefold()
            assert "Planned" not in words
            assert f"{event['from'].capitalize()} → {event['to'].capitalize()}" in words
            assert f"Requester: {requesters[event['requester']]}" in words
            assert (f"Seen at {at}" in words) == event["seen"]
            assert "applied" not in words.casefold()
            assert row.locator(".activity-entry-head time").inner_text() == at
        assert_newest_first(page)
        assert "activity_canary" not in page.locator("main").inner_text()
        assert_no_dumps(page, "activity")
        shot = render.SHOTS / scenario / f"activity-mode-rows-{width}.png"
        shoot(page, shot)

        for label in ("Export", "Commands", "Notifications"):
            chips.get_by_role("button", name=label, exact=True).click()
            assert "unavailable" not in page.locator(".activity-list").inner_text()
            assert not page.locator(".activity-row").count()
            assert "Nothing recorded this day." in page.locator(".activity-list").inner_text()

        page.unroute(url)
        page.route(url, lambda route: route.fulfill(json=payload | {"events": []}))
        page.reload()
        chips.get_by_role("button", name="Mode", exact=True).click()
        assert "Nothing recorded this day." in page.locator(".activity-list").inner_text()
        assert not errors, "\n".join(errors)
    finally:
        page.close()


@pytest.mark.parametrize("preview_origin", ["activity-events", "activity-events-native"],
                         indirect=True)
@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_activity_export_command_and_notification_entries(browser, preview_origin, width):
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
        side = page.get_by_role("region", name="Counts and SoC")
        side.wait_for()
        text = side.inner_text()
        assert f"Export windows: {2 if native else 1}" in text
        assert f"Command results: {0 if native else 3}" in text
        assert f"Notifications: {0 if native else 2}" in text
        exports = page.locator('.activity-row[data-kind="export"]').all()
        assert len(exports) == (2 if native else 1)
        assert "Export window 10:00–11:00" in exports[-1].inner_text()
        assert exports[-1].locator(".activity-steps li").all_inner_texts() == (
            ["09:56 Export armed", "10:00 Export started",
             "10:23 Export stopped over the site limit"]
            if native else
            ["09:56 Export armed", "10:00 Export started", "11:01 Cleanup verified"]
        )
        if native:
            assert "10:23 Export stopped over the site limit" in exports[-1].inner_text()
            assert "18:15 Export accepted" in exports[0].inner_text()
            assert "23:45" in exports[0].inner_text() and "00:15" in exports[0].inner_text()
            assert "recorded" in exports[0].locator(".activity-entry-head").inner_text().casefold()
        else:
            assert "11:01 Cleanup verified" in exports[-1].inner_text()
            commands = page.locator('.activity-row[data-kind="command"]')
            assert commands.count() == 3
            refused = commands.filter(has_text="Clock sync · Refused")
            assert refused.locator(".activity-entry-head time").inner_text() == "09:14"
            assert "Command result" in refused.inner_text()
            notices = page.locator('.activity-row[data-kind="notification"]')
            assert notices.count() == 2
            assert notices.first.locator(".activity-entry-head time").inner_text() == "20:00"
            assert "Notification · V2L request" in notices.first.inner_text()
            assert "Notification · Other notification" in notices.last.inner_text()
        # The newest entry leads the page: the Evening part, notifications first.
        assert part_titles(page)[0] == "Evening"
        assert_newest_first(page)
        assert page.evaluate("document.documentElement.scrollWidth") == width
        assert "applied" not in page.locator("main").inner_text().casefold()
        assert "future_notice" not in page.locator("main").inner_text()
        assert_no_dumps(page, "activity")
        shot = render.SHOTS / scenario / f"activity-events-{width}.png"
        shoot(page, shot)
        chips = page.get_by_role("group", name="Filter activity")
        chips.get_by_role("button", name="Export", exact=True).click()
        assert page.locator(".activity-row").count() == (2 if native else 1)
        for label, kind in (("Commands", "command"), ("Notifications", "notification")):
            chips.get_by_role("button", name=label, exact=True).click()
            expected = [event["at"][11:16] for event in payload["events"] if event["kind"] == kind]
            rows = page.locator(".activity-row")
            assert rows.evaluate_all("rows => rows.map(r => r.dataset.kind)") == (
                [kind] * len(expected)
            )
            assert rows.evaluate_all(
                "rows => rows.map(r => r.querySelector('.activity-entry-head time').textContent)",
            ) == expected
            empty = "Nothing recorded this day." not in page.locator(".activity-list").inner_text()
            assert empty == bool(expected)
        assert not errors, "\n".join(errors)
    finally:
        page.close()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
@pytest.mark.parametrize("width", [390, 1280])
def test_activity_equal_half_hours_make_one_entry_that_opens(browser, preview_origin, width):
    _, origin = preview_origin
    slot = {"ask": "charge", "charge_window_fraction": 1.0, "charge_current_a": 24.0,
            "export_kw": 0.0, "hold_state": "not_held", "operating_mode": "optimise",
            "native_mode": None, "import_rate": 0.075, "export_rate": 0.15, "event_rate": None}
    slots = [dict(slot, slot_start=f"2026-01-16T{h:02d}:{m:02d}:00+00:00")
             for h, m in ((10, 0), (10, 30), (11, 0), (11, 30), (12, 0), (12, 30))]
    payload = fixture_payload("base", "activity") | {"slots": slots}
    page = browser.new_page(viewport={"width": width, "height": 860}, service_workers="block")
    errors = []
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", lambda route: (
        route.continue_() if route.request.url.startswith(f"{origin}/") else route.abort()
    ))
    page.route(f"{origin}/api/activity", lambda route: route.fulfill(json=payload))
    try:
        page.goto(f"{origin}/#/activity")
        page.locator(".activity-day").wait_for()
        entry = page.locator('.activity-row[data-kind="plan"]')
        assert entry.count() == 1
        head = entry.locator(".activity-entry-head").inner_text()
        assert "10:00" in head and "13:00" in head and "planned" in head.casefold()
        assert "Charge 24 A · Optimise" in entry.locator(".activity-words").inner_text()
        toggle = entry.get_by_role("button", name="6 half-hours")
        assert toggle.get_attribute("aria-expanded") == "false"
        assert page.locator(".activity-halves li").count() == 0
        toggle.click()
        halves = page.locator(".activity-halves li")
        assert toggle.get_attribute("aria-expanded") == "true"
        # The half-hours open newest first, each with its own time, request and mode.
        assert halves.count() == 6
        assert halves.evaluate_all(
            "rows => rows.map(r => r.querySelector('time').textContent)",
        ) == ["12:30", "12:00", "11:30", "11:00", "10:30", "10:00"]
        assert "Charge 24 A" in halves.first.inner_text()
        assert "Optimise" in halves.first.inner_text()
        toggle.click()
        assert page.locator(".activity-halves li").count() == 0
        assert_no_dumps(page, "activity")
        shoot(page, render.SHOTS / "activity-six" / f"activity-six-{width}.png")

        # A changed current in the middle splits the entry in two places.
        page.route(f"{origin}/api/activity", lambda route: route.fulfill(
            json=payload | {"slots": [dict(s, charge_current_a=12.0) if s["slot_start"]
                                      == "2026-01-16T11:00:00+00:00" else s for s in slots]},
        ))
        page.reload()
        page.locator(".activity-day").wait_for()
        entries = page.locator('.activity-row[data-kind="plan"]')
        assert entries.count() == 3
        heads = [entry.locator(".activity-entry-head").inner_text() for entry in entries.all()]
        assert heads[0].startswith("11:30") and "3 half-hours" in heads[0]
        assert heads[1].startswith("11:00")
        assert "Charge 12 A" in entries.nth(1).inner_text()
        assert heads[2].startswith("10:00") and "2 half-hours" in heads[2]
        assert "Charge 24 A" in entries.nth(0).inner_text()
        # Opening one entry leaves the others closed.
        entries.nth(0).get_by_role("button").click()
        assert page.locator(".activity-halves li").count() == 3
        shoot(page, render.SHOTS / "activity-six" / f"activity-six-split-{width}.png")
        assert page.evaluate("document.documentElement.scrollWidth") == width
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


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_events_in_the_same_second_and_the_repeated_hour(browser, preview_origin):
    _, origin = preview_origin
    slot = fixture_payload("base", "activity")["slots"][0] | {
        "ask": "charge", "charge_window_fraction": 1.0, "operating_mode": "optimise"}
    # Clocks go back at 02:00 BST: 01:00 to 01:59 happens twice.
    starts = ["2026-10-25T00:30:00+01:00", "2026-10-25T01:00:00+01:00",
              "2026-10-25T01:30:00+01:00", "2026-10-25T01:00:00+00:00"]
    same = {"at": "2026-10-25T09:00:00+00:00", "kind": "notification", "code": "x"}
    odd = {"at": "2026-10-25T01:12:00+01:00", "kind": "command", "code": "x", "outcome": "done"}
    began = fixture_payload("base", "activity")["axle_events"][0] | {
        "start": "2026-10-24T23:45:00+01:00", "end": "2026-10-25T00:15:00+01:00"}
    payload = fixture_payload("base", "activity") | {
        "day": {"date": "2026-10-25", "start": "2026-10-25T00:00:00+01:00",
                "end": "2026-10-26T00:00:00+00:00", "older": None, "newer": None},
        "slots": [slot | {"slot_start": at, "charge_current_a": amps}
                  for at, amps in zip(starts, (24.0, 24.0, 12.0, 24.0), strict=True)],
        "axle_events": [began], "events": [same, same, same, odd],
    }
    page = browser.new_page(service_workers="block")
    page.route(f"{origin}/api/activity", lambda route: route.fulfill(json=payload))
    try:
        page.goto(f"{origin}/#/activity")
        chips = page.get_by_role("group", name="Filter activity")
        rows = page.locator(".activity-row")
        for _ in range(2):
            chips.get_by_role("button", name="Notifications").click()
            pw.expect(rows).to_have_count(3)
            chips.get_by_role("button", name="Plan asks").click()
            pw.expect(rows).to_have_count(3)
        spans = page.locator(".activity-entry-head > span").all_inner_texts()
        assert spans == ["01:00 (+00:00)–01:30 (+00:00)", "01:30 (+01:00)–01:00 (+00:00)",
                         "00:30–01:30 (+01:00)"]
        chips.get_by_role("button", name="Commands").click()
        pw.expect(page.locator(".activity-entry-head time")).to_have_text("01:12 (+01:00)")
        # An event that began the day before comes last and says its date.
        chips.get_by_role("button", name="All").click()
        assert part_titles(page) == ["Morning", "Night"]
        assert row_starts(page)[-1] == "24-10-2026 23:45"
    finally:
        page.close()
