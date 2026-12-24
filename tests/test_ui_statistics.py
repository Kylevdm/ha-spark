"""Statistics screen layout, figures, keyboard and disclosures (pytest -m ui, #1085)."""

from __future__ import annotations

import socket
import time
from collections.abc import Iterator
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

import pytest

from tests.test_ui_guard import assert_no_dumps, shoot
from tests.test_ui_preview import fixture_payload
from tests.ui_preview import FIXED_TIME, HOST, TIMEZONE, preview_server

pytestmark = pytest.mark.ui
pw = pytest.importorskip("playwright.sync_api")
SHOTS = Path(__file__).resolve().parents[1] / "build" / "ui-shots"


@pytest.fixture(scope="module")
def browser() -> Iterator[pw.Browser]:
    with pw.sync_playwright() as playwright:
        try:
            chromium = playwright.chromium.launch()
        except pw.Error:
            pytest.skip("Chromium could not launch; run `playwright install chromium`")
        try:
            yield chromium
        finally:
            chromium.close()


@pytest.fixture(scope="module")
def origin(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    directory = tmp_path_factory.mktemp("ui-statistics")
    server = preview_server(directory, "base", 0)
    with socket.socket() as listener:
        listener.bind((HOST, 0))
        port = listener.getsockname()[1]
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    pytest.fail("Fixture preview did not start on loopback")
                time.sleep(0.01)
            yield f"http://{HOST}:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive(), "Fixture preview did not shut down"


def open_page(
    browser: pw.Browser, origin: str, width: int = 390,
) -> tuple[pw.BrowserContext, pw.Page]:
    context = browser.new_context(
        viewport={"width": width, "height": 844 if width == 390 else 900},
        device_scale_factor=2 if width == 390 else 1,
        timezone_id=TIMEZONE, locale="en-GB", service_workers="block",
    )
    page = context.new_page()
    page.clock.set_fixed_time(FIXED_TIME)
    page.route("**/*", lambda route: route.continue_()
               if route.request.url.startswith(f"{origin}/") else route.abort())
    return context, page


def history_query(url: str) -> str:
    return urlsplit(url).query


def reply_with(payload: dict) -> object:
    def fulfill(route: pw.Route) -> None:
        route.fulfill(json=payload)
    return fulfill


def test_large_figure_for_negative_zero_missing_and_partly_covered(browser, origin):
    cases = [
        pytest.param(
            -2.5, 24, 24, 1.0, 24, 1.0, False, "-£2.50",
            "Cost: 24/24 slots (100.0%)", id="negative",
        ),
        pytest.param(
            0.0, 24, 24, 1.0, 24, 1.0, False, "£0.00",
            "Cost: 24/24 slots (100.0%)", id="zero",
        ),
        pytest.param(
            -0.001, 24, 24, 1.0, 24, 1.0, False, "£0.00",
            "Cost: 24/24 slots (100.0%)", id="rounds-to-zero",
        ),
        pytest.param(
            None, 0, 24, 0.0, 0, 0.0, False, "unavailable",
            "Cost: 0/24 slots (0.0%)", id="missing",
        ),
        pytest.param(
            1.5, 12, 24, 0.5, 18, 0.75, True, "£1.50",
            "Cost: 12/24 slots (50.0%)", id="partly-covered",
        ),
    ]
    for index, case in enumerate(cases):
        values = case.values
        savings, priced, total, cost_cov, covered, energy_cov, lower_res, expected, cost_text = (
            values
        )
        payload = fixture_payload("base", "history-day")
        totals = payload["range_totals"]
        totals.update(
            battery_savings=savings, priced_slots=priced, total_slots=total,
            cost_coverage=cost_cov, covered_slots=covered, energy_coverage=energy_cov,
            lower_resolution=lower_res,
        )
        if savings is None:
            totals.update(actual_cost=None, no_battery_cost=None)
            totals["components_kwh"]["grid_import"] = None
        context, page = open_page(browser, origin)
        try:
            page.route(f"{origin}/api/history*", reply_with(payload))
            page.goto(f"{origin}/#/statistics", wait_until="networkidle")
            page.get_by_role("heading", name="Hourly history", exact=True).wait_for()
            hero = page.get_by_role("region", name="Battery savings")
            assert hero.locator(".stats-figure").inner_text() == expected, index
            coverage = hero.locator(".stats-coverage").inner_text()
            assert cost_text in coverage, index
            if savings is None:
                assert "£0.00" not in page.locator("main").inner_text()
                actual = page.locator(".stats-totals dl > div").filter(has_text="Actual cost")
                assert actual.locator("dd").inner_text() == "—"
            if lower_res:  # partly covered
                assert "18/24" not in coverage and "75.0%" not in coverage
                totals_text = page.locator(".stats-totals").inner_text()
                assert "Energy coverage" in totals_text
                assert "18/24 slots (75.0%)" in totals_text
                assert "Lower resolution (hourly)" in totals_text
        finally:
            context.close()


def test_resolution_previous_and_next_send_the_same_queries(browser, origin):
    context, page = open_page(browser, origin)
    try:
        seen: list[str] = []

        def history(route: pw.Route) -> None:
            query = history_query(route.request.url)
            seen.append(query)
            if query in {"range=week&at=2026-01-12", "range=month", "range=year",
                         "range=all"}:
                route.fulfill(json=fixture_payload("base", "history-week"))
            else:
                route.continue_()

        page.route(f"{origin}/api/history*", history)
        page.goto(f"{origin}/#/statistics", wait_until="networkidle")
        page.get_by_role("heading", name="Hourly history", exact=True).wait_for()
        assert seen == ["range=day&resolution=hour"]

        page.get_by_role("button", name="Half-hourly", exact=True).click()
        page.get_by_role("heading", name="Half-hour history", exact=True).wait_for()
        assert seen[-1] == "range=day&resolution=slot"

        # The Day resolution choice is remembered on the device.
        page.reload(wait_until="networkidle")
        page.get_by_role("heading", name="Half-hour history", exact=True).wait_for()
        assert seen[-1] == "range=day&resolution=slot"
        assert page.get_by_role("button", name="Half-hourly", exact=True).get_attribute(
            "aria-pressed",
        ) == "true"

        page.get_by_role("button", name="Hourly", exact=True).click()
        page.get_by_role("heading", name="Hourly history", exact=True).wait_for()
        assert seen[-1] == "range=day&resolution=hour"

        page.get_by_role("button", name="Week", exact=True).click()
        page.get_by_role("heading", name="Daily history", exact=True).wait_for()
        assert seen[-1] == "range=week"

        with page.expect_response(f"{origin}/api/history?range=week&at=2026-01-05"):
            page.get_by_role("button", name="Previous", exact=True).click()
        page.get_by_role("heading", name="Daily history", exact=True).wait_for()
        assert seen[-1] == "range=week&at=2026-01-05"

        with page.expect_response(f"{origin}/api/history?range=week&at=2026-01-12"):
            page.get_by_role("button", name="Next", exact=True).click()
        assert seen[-1] == "range=week&at=2026-01-12"

        for label, query in [("Month", "range=month"), ("Year", "range=year"),
                             ("All time", "range=all")]:
            with page.expect_response(f"{origin}/api/history?{query}"):
                page.get_by_role("button", name=label, exact=True).click()
            assert seen[-1] == query
    finally:
        context.close()


def test_chart_works_by_keyboard_and_open_this_period(browser, origin):
    context, page = open_page(browser, origin)
    try:
        seen: list[str] = []

        def history(route: pw.Route) -> None:
            query = history_query(route.request.url)
            seen.append(query)
            if query == "range=day&at=2026-01-13&resolution=slot":
                route.fulfill(json=fixture_payload("base", "history-day-slot"))
            else:
                route.continue_()

        page.route(f"{origin}/api/history*", history)
        page.goto(f"{origin}/#/statistics", wait_until="networkidle")
        page.get_by_role("heading", name="Hourly history", exact=True).wait_for()

        # Half-hour bars select their numbers with the keyboard.
        page.get_by_role("button", name="Half-hourly", exact=True).click()
        page.get_by_role("heading", name="Half-hour history", exact=True).wait_for()
        half_hours = page.locator(".slot-hit")
        assert half_hours.count() == 24
        half_hours.first.focus()
        page.keyboard.press("Enter")
        selection = page.locator(".stats-selection")
        selection.wait_for()
        assert half_hours.first.get_attribute("aria-pressed") == "true"
        assert "Coverage" in selection.inner_text()
        assert "Free session:" in selection.inner_text()

        # Daily bars work with Enter and Space, and Open this period takes Enter too.
        page.get_by_role("button", name="Week", exact=True).click()
        page.get_by_role("heading", name="Daily history", exact=True).wait_for()
        bars = page.locator(".slot-hit")
        assert bars.count() == 5
        bars.nth(0).focus()
        page.keyboard.press("Enter")
        selection.wait_for()
        assert bars.nth(0).get_attribute("aria-pressed") == "true"
        assert selection.locator("h3").inner_text() == "12-01-2026"
        assert "Open this period" in selection.inner_text()
        bars.nth(1).focus()
        page.keyboard.press(" ")
        assert selection.locator("h3").inner_text() == "13-01-2026"
        assert bars.nth(1).get_attribute("aria-pressed") == "true"

        open_button = selection.get_by_role("button", name="Open this period")
        open_button.focus()
        with page.expect_response(
            f"{origin}/api/history?range=day&at=2026-01-13&resolution=slot",
        ):
            page.keyboard.press("Enter")
        page.get_by_role("heading", name="Half-hour history", exact=True).wait_for()
        assert seen[-1] == "range=day&at=2026-01-13&resolution=slot"
    finally:
        context.close()


def test_every_total_and_disclosure_is_present(browser, origin):
    context, page = open_page(browser, origin)
    try:
        page.goto(f"{origin}/#/statistics", wait_until="networkidle")
        page.get_by_role("heading", name="Hourly history", exact=True).wait_for()
        main = page.locator("main")
        assert_no_dumps(page, "statistics")
        for label in ("Day", "Week", "Month", "Year", "All time", "Hourly", "Half-hourly",
                      "Previous", "Next"):
            assert page.get_by_role("button", name=label, exact=True).is_visible()
        text = main.inner_text()
        assert "Household clock" in text and "Coverage so far" in text
        hero = page.get_by_role("region", name="Battery savings")
        assert hero.locator(".stats-figure").inner_text() == "-£0.30"
        assert "Cost: 24/24 slots (100.0%)" in hero.inner_text()
        assert "Battery savings credit the battery and ha-spark together." in hero.inner_text()

        totals_text = page.locator(".stats-totals").inner_text()
        for label in (
            "Energy flows", "Grid import", "Grid export", "Solar generation", "Battery charge",
            "Battery discharge", "EV charge", "V2L", "House load", "Base load", "Costs",
            "Actual cost", "No-battery cost", "Coverage", "Energy coverage",
        ):
            assert label in totals_text, label
        # The large figure is the one place for it.
        assert "Battery savings" not in totals_text

        select = page.get_by_role("combobox")
        assert select.locator("option").all_text_contents() == [
            "Grid import", "Grid export", "Solar generation", "Battery charge",
            "Battery discharge", "EV charge", "V2L", "House load", "Base load",
            "Actual cost", "No-battery cost", "Battery savings",
        ]
        assert "A dash means unavailable, not zero." in text
        page.locator(".slot-hit").first.click()
        selection = page.locator(".stats-selection")
        selection.wait_for()
        assert "Coverage" in selection.inner_text()
        assert "Actual cost" in selection.inner_text()

        page.get_by_role("button", name="Half-hourly", exact=True).click()
        page.get_by_role("heading", name="Half-hour history", exact=True).wait_for()
        assert page.locator(".stats-chart-key").is_visible()
        assert "G = Gap" in page.locator(".stats-chart-key").inner_text()

        def open_disclosure(words: str) -> pw.Locator:
            summary = page.locator("main summary").filter(has_text=words).first
            details = summary.locator("xpath=..")
            summary.click()
            assert details.evaluate("element => element.open")
            return details

        costs = open_disclosure("How costs and Battery savings are calculated")
        costs_text = costs.inner_text()
        for words in ("Actual cost =", "No-battery cost =", "Battery savings =",
                      "Standing charges excluded"):
            assert words in costs_text, words
        provenance = open_disclosure("Grid import provenance")
        provenance_text = provenance.inner_text()
        for words in ("Statistics fill:", "Distributed:", "Lower resolution (hourly):",
                      "Gaps:", "Rejected intervals:",
                      "any component, each half-hour counted once"):
            assert words in provenance_text, words
        audit = open_disclosure("Half-hour audit: flows, pricing and forecast inputs")
        audit.locator("details summary").first.click()
        assert "Coverage" in audit.inner_text() and "Free session:" in audit.inner_text()
        accuracy = open_disclosure("Forecast accuracy")
        accuracy_text = accuracy.inner_text()
        assert "Evening-plan solar accuracy" in accuracy_text and "MAE:" in accuracy_text
        assert "Load accuracy (vs derived base load)" in accuracy_text
        assert "No recorded forecasts." in accuracy_text
        meter = open_disclosure("Meter reconciliation")
        assert "Ledger import vs billed import:" in meter.inner_text()
        assert "Daily reconciliation" in meter.inner_text()
        axle = open_disclosure("Axle")
        axle_text = axle.inner_text()
        assert "Axle delivery rate:" in axle_text
        assert "Axle earnings (estimated)" in axle_text
        assert "No recorded earnings in this range." in axle_text

        page.get_by_role("button", name="Week", exact=True).click()
        page.get_by_role("heading", name="Daily history", exact=True).wait_for()
        page.locator(".slot-hit").first.click()
        selection = page.locator(".stats-selection")
        selection.wait_for()
        assert "Open this period" in selection.inner_text()
        daily = open_disclosure("Daily usage: house load with import, export, solar and cost")
        daily_text = daily.inner_text()
        assert "House " in daily_text and "Import " in daily_text
        assert "Export " in daily_text and "Solar " in daily_text and "Cost " in daily_text
        assert "Usage so far" in daily_text
        assert page.locator(".stats-chart-key").is_visible()
        assert "P = Partial day" in page.locator(".stats-chart-key").inner_text()
    finally:
        context.close()


def test_loading_unavailable_try_again_and_repair(browser, origin):
    context, page = open_page(browser, origin)
    try:
        calls: list[str] = []
        held: list[pw.Route] = []

        def history(route: pw.Route) -> None:
            calls.append(history_query(route.request.url))
            if len(calls) == 1:
                held.append(route)
            elif len(calls) == 2:
                route.fulfill(status=500, json={"error": "unavailable"})
            else:
                route.fulfill(json=fixture_payload("base", "history-week"))

        page.route(f"{origin}/api/history*", history)
        page.goto(f"{origin}/#/statistics")
        page.get_by_text("Loading statistics…", exact=True).wait_for()
        assert not page.get_by_role("region", name="Battery savings").count()
        # "Loading" is drawn before the request leaves.
        for _ in range(500):
            if held:
                break
            page.wait_for_timeout(10)
        held.pop().fulfill(json=fixture_payload("base", "history-day"))
        page.get_by_role("region", name="Battery savings").wait_for()
        assert calls == ["range=day&resolution=hour"]

        page.get_by_role("button", name="Week", exact=True).click()
        page.get_by_text("Statistics unavailable.", exact=False).wait_for()
        assert page.get_by_role("region", name="Battery savings").count() == 0
        assert "£" not in page.locator("main").inner_text()
        assert calls == ["range=day&resolution=hour", "range=week"]

        page.get_by_role("button", name="Try again", exact=True).click()
        page.get_by_role("heading", name="Daily history", exact=True).wait_for()
        page.get_by_role("region", name="Battery savings").wait_for()
        assert calls == ["range=day&resolution=hour", "range=week", "range=week"]

        health = fixture_payload("base", "health")
        health["configuration"] = {"status": "configuration_repair"}
        page.route(f"{origin}/api/health", lambda route: route.fulfill(json=health))
        before = len(calls)
        page.reload(wait_until="networkidle")
        repaired = page.locator("main")
        repaired.get_by_text("Configuration needs repair.", exact=False).wait_for()
        assert "ha-spark config import FILE" in repaired.inner_text()
        assert len(calls) == before
    finally:
        context.close()


@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_shared_look_check_with_disclosures_open(browser, origin, width):
    context, page = open_page(browser, origin, width)
    try:
        page.goto(f"{origin}/#/statistics", wait_until="networkidle")
        page.get_by_role("heading", name="Hourly history", exact=True).wait_for()
        page.get_by_role("button", name="Half-hourly", exact=True).click()
        page.get_by_role("heading", name="Half-hour history", exact=True).wait_for()
        page.locator(".slot-hit").first.focus()
        page.keyboard.press("Enter")
        page.locator(".stats-selection").wait_for()
        page.locator("main details.stats-disclosure").evaluate_all(
            "elements => elements.forEach(element => { element.open = true; })",
        )
        shoot(page, SHOTS / f"statistics-open-day-{width}.png")

        page.get_by_role("button", name="Week", exact=True).click()
        page.get_by_role("heading", name="Daily history", exact=True).wait_for()
        page.locator(".slot-hit").first.focus()
        page.keyboard.press("Enter")
        page.locator(".stats-selection").wait_for()
        page.locator("main details.stats-disclosure").evaluate_all(
            "elements => elements.forEach(element => { element.open = true; })",
        )
        shoot(page, SHOTS / f"statistics-open-week-{width}.png")
    finally:
        context.close()


@pytest.mark.parametrize("date_format", ["dmy_dash", "long"])
@pytest.mark.parametrize("width", [360, 390, 1280])
def test_bars_fit_the_screen_and_their_labels_stand_clear(browser, origin, width, date_format):
    # A whole month of partly covered, unpriced days: the most bars and the most marks.
    month = fixture_payload("base", "history-week")
    month["range"] |= {"kind": "month", "from": "2025-10-01T00:00:00+00:00"}
    month["buckets"] = [month["buckets"][0] | {
        "start": f"2025-10-{day:02d}T00:00:00+00:00", "covered_slots": 40, "priced_slots": 30,
        "partial": True, "cost_coverage": 0.62,
    } for day in range(1, 32)]
    context, page = open_page(browser, origin, width)
    try:
        page.route(f"{origin}/api/history?range=month*", reply_with(month))
        config = page.request.get(f"{origin}/api/config").json()
        config["settings"]["date_format"] = date_format
        page.route(f"{origin}/api/config", reply_with(config))
        page.goto(f"{origin}/#/statistics")
        chart = page.locator(".chart-scroll")
        for period in ("Day", "Week", "Month"):
            page.get_by_role("button", name=period, exact=True).click()
            page.locator(".stats-bar").first.wait_for()
            for bar, hit in zip(chart.locator(".stats-bar").all(),
                                chart.locator(".slot-hit").all(), strict=True):
                inner, outer = bar.bounding_box(), hit.bounding_box()
                assert outer["x"] <= inner["x"]
                assert inner["x"] + inner["width"] <= outer["x"] + outer["width"]
            if period == "Month":
                pw.expect(page.locator(".stats-bar")).to_have_count(31)
                marks = chart.locator('text[text-anchor="middle"]').all()
                assert [mark.inner_html() for mark in marks[:2]] == ["P", "U"]
                spans = [mark.bounding_box() for mark in marks[::2]]
                for one, other in zip(spans, spans[1:], strict=False):
                    assert one["x"] + one["width"] <= other["x"] + 0.5
                shoot(page, SHOTS / f"statistics-month-{date_format}-{width}.png")
            assert chart.evaluate("el => el.scrollWidth <= el.clientWidth"), period
            boxes = [text.bounding_box() for text in chart.locator('text[y="196"]').all()]
            assert boxes, period
            for one, other in zip(boxes, boxes[1:], strict=False):
                assert one["x"] + one["width"] < other["x"], period
            frame = chart.bounding_box()
            assert boxes[-1]["x"] + boxes[-1]["width"] <= frame["x"] + frame["width"], period
        # The bars follow a window that gets narrower.
        page.set_viewport_size({"width": width - 40, "height": 844})
        page.wait_for_function(
            "() => { const el = document.querySelector('.chart-scroll');"
            " return el.scrollWidth <= el.clientWidth; }")
    finally:
        context.close()


def test_a_closed_section_says_when_its_source_is_unavailable(browser, origin):
    payload = fixture_payload("base", "history-day") | {
        "axle": None, "meter_reconciliation": None, "provenance_counts": None,
        "solar_accuracy": None,
    }
    context, page = open_page(browser, origin)
    try:
        page.route(f"{origin}/api/history*", reply_with(payload))
        page.goto(f"{origin}/#/statistics")
        summaries = page.locator(".stats-disclosures > details > summary")
        pw.expect(summaries).to_have_text([
            "Grid import provenance · unavailable", "Forecast accuracy · partly unavailable",
            "Meter reconciliation · unavailable", "Axle · unavailable",
        ])
    finally:
        context.close()


def test_rows_periods_and_sections_match_the_payload(browser, origin):
    week = fixture_payload("base", "history-week")
    week["unavailable"] |= {"statistics": True}
    week["provenance_counts"] = {"gap": 1, "absent": 2, "rejected": 4, "statistics_fill": 8}
    year = week | {"resolution": "month", "range": week["range"] | {"kind": "year"}}
    year["buckets"] = [week["buckets"][0] | {"start": "2026-01-01T00:00:00+00:00"}]
    seen: list[str] = []
    context, page = open_page(browser, origin)
    try:
        def history(route: pw.Route) -> None:
            query = history_query(route.request.url)
            seen.append(query)
            if query == "range=week":
                route.fulfill(json=week)
            elif query == "range=year":
                route.fulfill(json=year)
            else:
                route.continue_()

        page.route(f"{origin}/api/history*", history)
        page.goto(f"{origin}/#/statistics")
        page.get_by_role("button", name="Week", exact=True).click()
        page.get_by_role("heading", name="Daily history", exact=True).wait_for()
        totals = week["range_totals"]
        rows = dict(page.locator(".stats-totals dl > div").evaluate_all(
            "rows => rows.map(row => [row.children[0].textContent, row.children[1].textContent])"))
        for label, field in (
            ("Grid import", "grid_import"), ("Grid export", "grid_export"),
            ("Solar generation", "solar_generation"), ("Battery charge", "battery_charge"),
            ("Battery discharge", "battery_discharge"),
        ):
            assert rows[label] == f"{totals['components_kwh'][field]:.3f} kWh", label
        assert rows["Actual cost"] == f"£{totals['actual_cost']:.2f}"
        assert rows["No-battery cost"] == f"£{totals['no_battery_cost']:.2f}"
        pw.expect(page.get_by_text("Energy ledger statistics unavailable.")).to_be_visible()

        # Choosing a bar leaves an open section open.
        section = page.locator(".stats-disclosure", has_text="Grid import provenance")
        section.locator("summary").click()
        pw.expect(section).to_contain_text("Statistics fill: 8 ·")
        pw.expect(section).to_contain_text("Gaps: 7")
        page.locator(".slot-hit").first.click()
        page.locator(".stats-selection").wait_for()
        assert section.evaluate("el => el.open")

        page.get_by_role("button", name="Year", exact=True).click()
        page.get_by_role("heading", name="Monthly history", exact=True).wait_for()
        page.locator(".slot-hit").first.click()
        with page.expect_request(f"{origin}/api/history?range=month&at=2026-01-01"):
            page.get_by_role("button", name="Open this period").click()

        # A finished period isn't "so far".
        page.unroute(f"{origin}/api/history*")
        page.get_by_role("button", name="Week", exact=True).click()
        pw.expect(page.locator(".stats-coverage")).to_contain_text("Coverage so far")
        page.get_by_role("button", name="Previous", exact=True).click()
        pw.expect(page.locator(".stats-coverage")).to_contain_text("336/336")
        assert "so far" not in page.locator(".stats-coverage").inner_text()
    finally:
        context.close()
