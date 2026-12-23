"""Home screen rendering against the offline scenarios (pytest -m ui, #854)."""

from __future__ import annotations

import socket
import time
from collections.abc import Iterator
from threading import Thread

import pytest

from tests.test_ui_guard import assert_no_dumps
from tests.ui_preview import FIXED_TIME, HOST, TIMEZONE, preview_server

pytestmark = pytest.mark.ui
pw = pytest.importorskip("playwright.sync_api")

MASKED = "SoC is not trusted, so the plan's figures are hidden."
NOTHING_APPLIED = "The last plan is shown, but nothing is being applied right now."
MISSING_SENSOR_NAMES = {
    "home-missing-one": "Solar",
    "home-missing-several": "Grid import, Solar and Vehicle-to-load",
}
SAVINGS_SCENARIOS = (
    "savings-partial", "savings-negative", "savings-new", "savings-unavailable",
    *MISSING_SENSOR_NAMES,
)
HOME_SCENARIOS = (
    "base", "native", "home-packs", "home-packs-recovering", "home-unreachable",
    "home-untrusted", "home-fallback", "home-unknown", "home-noplan", *SAVINGS_SCENARIOS,
)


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


@pytest.fixture(scope="module", params=HOME_SCENARIOS)
def preview_origin(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory, browser: pw.Browser,
) -> Iterator[tuple[str, str]]:
    scenario: str = request.param
    directory = tmp_path_factory.mktemp(f"ui-home-{scenario}")
    server = preview_server(directory, scenario, 0)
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
            yield scenario, f"http://{HOST}:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive(), "Fixture preview did not shut down"


def open_home(browser: pw.Browser, origin: str, width: int) -> pw.Page:
    context = browser.new_context(
        viewport={"width": width, "height": 844 if width == 390 else 900},
        device_scale_factor=2 if width == 390 else 1,
        timezone_id=TIMEZONE, locale="en-GB", service_workers="block",
    )
    page = context.new_page()
    page.clock.set_fixed_time(FIXED_TIME)
    page.goto(f"{origin}/#/home", wait_until="networkidle")
    page.get_by_role("heading", name="Home", exact=True).wait_for()
    # The update line renders only once the status payload has landed.
    page.locator(".home-update").wait_for()
    return page


@pytest.mark.parametrize("width", [390, 1280])
def test_home_renders_each_scenario(
    browser: pw.Browser, preview_origin: tuple[str, str], width: int,
) -> None:
    scenario, origin = preview_origin
    page = open_home(browser, origin, width)
    try:
        main = page.locator("main")
        ledger = page.locator(".home-plan")
        soc = page.locator(".home-site").inner_text()
        assert_no_dumps(page, "home")
        # The Refresh button shows on a healthy Home.
        assert page.get_by_role("button", name="Refresh", exact=True).is_visible()
        # Unknown authority or a link out of touch greys the plan rows (#854).
        greyed = scenario in ("home-unreachable", "home-unknown")
        assert page.locator(".home-plan.is-greyed").count() == (1 if greyed else 0)
        if scenario == "base":
            assert NOTHING_APPLIED not in main.inner_text()
            rows = ledger.inner_text()
            assert "Now\nNothing to charge, export or hold right now." in rows
            assert "Battery held for a smart-charge dispatch until 17:30." in rows
            assert "16:00 today" in rows
            assert "30% — Trusted; checked 20 s ago." in soc
            assert "Integration link" not in soc and "Devices" not in soc
        elif scenario == "native":
            assert NOTHING_APPLIED not in main.inner_text()
            assert "Connected" in soc and "Last snapshot 12 s old." in soc
            assert "30% — Trusted; checked 12 s ago." in soc
        elif scenario == "home-packs":
            assert NOTHING_APPLIED not in main.inner_text()
            # The SoC row keeps the bank measurement; the pack rows are per pack.
            assert "30% — Trusted; checked 12 s ago." in soc
            assert "Planning uses the inverter." in soc
            assert "pack_a — Trusted: 31%, 3 A, cells 3.2–3.3 V." in soc
            assert ("pack_b — Untrusted: the pack's report is stale, "
                    "last report 1 min ago.") in soc
            # Pack reason codes never render raw.
            assert "report_time_future" not in soc and "no_reading" not in soc
            # One cell safety row per bank after the pack rows; only the stop warns.
            assert "Cell safety (bank)" in soc and "Cell safety (bank_b)" in soc
            assert "Charging stopped until 05:35: a cell in pack pack_a reached 3.66 V." in soc
            assert "No cell safety check: no cell voltages mapped." in soc
            warnings = page.locator(".home-row-warn").all_inner_texts()
            assert any("Cell safety (bank)" in row for row in warnings)
            assert not any("Cell safety (bank_b)" in row for row in warnings)
        elif scenario == "home-packs-recovering":
            assert NOTHING_APPLIED not in main.inner_text()
            # A recovering bank never says planning uses a source; it waits.
            assert "Planning uses" not in soc
            assert "Recovering — planning waits for the SoC to stay trusted." in soc
            assert ("pack_a — Trusted: 31%, 3 A, cells 3.2–3.3 V." in soc
                    and "pack_b — Untrusted: the pack's report is stale" in soc)
            assert "Cell safety" in soc and "Watching the battery cells." in soc
            assert not page.locator(".home-row-warn").filter(
                has_text="Cell safety").count()
        elif scenario == "home-unreachable":
            assert NOTHING_APPLIED in main.inner_text()
            assert main.inner_text().count(MASKED) == 1
            assert "Not trusted — SoC sensor unavailable." in soc
            assert "Unreachable" in soc and "Last snapshot 2 min old." in soc
            assert "inverter_a is read-only: gateway caching is on." in soc
            assert "caching_on" not in soc
            assert "Unknown" in page.locator(".header-bar").inner_text()
        elif scenario == "home-untrusted":
            assert NOTHING_APPLIED not in main.inner_text()
            assert main.inner_text().count(MASKED) == 1
            assert "Now and next" in ledger.inner_text()
            assert "Not trusted — SoC report is stale." in soc
        elif scenario == "home-fallback":
            assert NOTHING_APPLIED not in main.inner_text()
            assert "Fallback charging is active: SoC reading not trusted." in ledger.inner_text()
            assert main.inner_text().count(MASKED) == 1
            assert "Not trusted — SoC report is stale." in soc
        elif scenario == "home-unknown":
            assert NOTHING_APPLIED in main.inner_text()
            rows = ledger.inner_text()
            assert "Now\nNothing to charge, export or hold right now." in rows
            assert "Charging 3.5 kWh to reach 33% by 05:30." in rows
            assert MASKED not in main.inner_text()
            assert "64% — Trusted; checked 20 s ago." in soc
        elif scenario == "home-noplan":
            rows = ledger.inner_text()
            assert "No plan yet." in rows and "The next plan will appear here." in rows
            assert "58% — Trusted; checked 21 s ago." in soc
        page.wait_for_load_state("networkidle")
    finally:
        page.close()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_unknown_hash_lands_on_home(
    browser: pw.Browser, preview_origin: tuple[str, str],
) -> None:
    _, origin = preview_origin
    # A fresh load with an unknown hash is replaced with the Home route.
    page = browser.new_context(
        viewport={"width": 390, "height": 844}, timezone_id=TIMEZONE, locale="en-GB",
        service_workers="block",
    ).new_page()
    try:
        page.goto(f"{origin}/#/not-a-screen", wait_until="networkidle")
        page.get_by_role("heading", name="Home", exact=True).wait_for()
        assert page.url.endswith("#/home")
        nav = page.get_by_role("navigation", name="Main navigation")
        assert nav.get_by_role("link", name="Home").get_attribute("aria-current") == "page"
        # Home is first in the navigation.
        assert nav.get_by_role("link").first.get_attribute("href") == "#/home"
    finally:
        page.close()
        page.context.close()

    # A hash switch after mount renders Home without a reload, as today.
    page = open_home(browser, origin, 390)
    try:
        page.goto(f"{origin}/#/not-a-screen", wait_until="networkidle")
        page.get_by_role("heading", name="Home", exact=True).wait_for()
    finally:
        page.close()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_savings_fetches_on_mount_and_refresh_but_not_on_status_timer(
    browser: pw.Browser, preview_origin: tuple[str, str],
) -> None:
    _, origin = preview_origin
    context = browser.new_context(timezone_id=TIMEZONE, locale="en-GB", service_workers="block")
    page = context.new_page()
    savings_requests = []
    savings_url = f"{origin}/api/savings"
    page.on("request", lambda request: savings_requests.append(request) if
            request.url == savings_url else None)
    try:
        page.clock.install(time=FIXED_TIME)
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        page.get_by_role("table", name="Battery savings by period").wait_for()
        assert len(savings_requests) == 1
        with page.expect_response(f"{origin}/api/status"), page.expect_response(
            f"{origin}/api/health"
        ):
            page.clock.fast_forward(61_000)
        page.wait_for_load_state("networkidle")
        assert len(savings_requests) == 1
        with (
            page.expect_response(f"{origin}/api/status"),
            page.expect_response(f"{origin}/api/health"),
            page.expect_response(savings_url),
        ):
            page.get_by_role("button", name="Refresh", exact=True).click()
        page.wait_for_load_state("networkidle")
        assert len(savings_requests) == 2
    finally:
        context.close()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_failed_status_read_shows_a_fixed_line_not_the_last_payload(
    browser: pw.Browser, preview_origin: tuple[str, str],
) -> None:
    _, origin = preview_origin
    page = open_home(browser, origin, 390)
    try:
        main = page.locator("main")
        assert "Nothing to charge, export or hold right now." in main.inner_text()
        status = f"{origin}/api/status"
        page.route(status, lambda route: route.fulfill(status=503, json={"error": "unavailable"}))
        page.get_by_role("button", name="Refresh", exact=True).click()
        page.get_by_text("Status unavailable. Reload to try again.").wait_for()
        assert "Nothing to charge, export or hold right now." not in main.inner_text()

        page.unroute(status)
        page.get_by_role("button", name="Refresh", exact=True).click()
        page.get_by_text("Nothing to charge, export or hold right now.").wait_for()
    finally:
        page.close()


@pytest.mark.parametrize("preview_origin", ["base", "native", "home-unreachable",
                                            *SAVINGS_SCENARIOS], indirect=True)
@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_savings_table_and_layout(browser, preview_origin, width):
    scenario, origin = preview_origin
    page = open_home(browser, origin, width)
    try:
        savings = page.get_by_role("region", name="Battery savings")
        status_box = page.locator(".home-status").bounding_box()
        savings_box = savings.bounding_box()
        assert status_box is not None and savings_box is not None
        if width > 1024:
            assert status_box["x"] + status_box["width"] < savings_box["x"]
            assert status_box["y"] == savings_box["y"]
        else:
            assert status_box["x"] == savings_box["x"]
            assert status_box["y"] + status_box["height"] < savings_box["y"]
        text = savings.inner_text()
        assert "money saved" not in text.lower() and "ha-spark savings" not in text.lower()
        if scenario == "savings-unavailable":
            assert text.split() == "Battery savings Battery savings unavailable.".split()
            return
        table = savings.get_by_role("table", name="Battery savings by period")
        assert table.get_by_role("rowheader").all_inner_texts() == [
            "This week", "This month", "Since the ledger began",
        ]
        assert "Battery savings credit the battery and ha-spark together." in text
        assert "This week: No Axle earnings." in text
        assert text.count("Partly counted in Battery savings; never added to them.") == 1
        assert "not install day." in text
        missing_line = savings.locator("table + .home-savings-note")
        if scenario in MISSING_SENSOR_NAMES:
            assert missing_line.is_visible()
            assert missing_line.inner_text().strip() == (
                f"{MISSING_SENSOR_NAMES[scenario]} recorded nothing all day, "
                "so Battery savings may be incomplete."
            )
            home_text = page.locator("main").inner_text()
            assert "sensor." not in home_text
            assert "derive_" not in home_text and "v2l_power_entity" not in home_text
        else:
            assert "recorded nothing all day" not in text
        if scenario == "savings-partial":
            assert "62.5% covered" in text
            assert "This month: Axle earnings unavailable." in text
            assert "This month: value unavailable." in text
            assert "£0.00" not in text
        elif scenario == "savings-negative":
            assert "-£2.20" in text
        elif scenario == "savings-new":
            assert "from 14-01-2026" in text
            assert table.locator(".home-coverage").all_inner_texts() == [
                "39.4% covered", "11.4% covered", "100% covered",
            ]
        else:
            assert "Including £2.89 estimated Axle earnings." in text
            assert "from 14-03-2025" in text
    finally:
        page.context.close()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_failed_savings_read_leaves_status_working(browser, preview_origin):
    _, origin = preview_origin
    page = open_home(browser, origin, 390)
    try:
        url = f"{origin}/api/savings"
        page.route(url, lambda route: route.fulfill(status=500, json={"error": "unavailable"}))
        page.get_by_role("button", name="Refresh", exact=True).click()
        page.get_by_text("Battery savings unavailable.", exact=True).wait_for()
        assert "£0.00" not in page.get_by_role("region", name="Battery savings").inner_text()
        assert "Nothing to charge, export or hold right now." in page.locator(
            ".home-status"
        ).inner_text()
        assert_no_dumps(page, "home")
    finally:
        page.context.close()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_empty_ledger_does_not_display_null_money_as_zero(browser, preview_origin):
    _, origin = preview_origin
    page = open_home(browser, origin, 390)
    try:
        url = f"{origin}/api/savings"
        empty = {"battery_savings": None, "free_session_value": None}
        payload = {"ledger": "ok", "ranges": [
            dict(empty, range="week", coverage_pct=0.0, axle_earnings=0.0),
            dict(empty, range="month", coverage_pct=0.0, axle_earnings=0.0),
            dict(empty, range="all", coverage_pct=None, axle_earnings=None, start=None),
        ]}
        page.route(url, lambda route: route.fulfill(json=payload))
        page.get_by_role("button", name="Refresh", exact=True).click()
        savings = page.get_by_role("region", name="Battery savings")
        savings.get_by_text("Coverage unavailable", exact=True).wait_for()
        assert savings.locator(".home-money").all_inner_texts() == ["unavailable"] * 3
        assert "Free sessions: value unavailable." in savings.inner_text()
        assert "£0.00" not in savings.inner_text()
    finally:
        page.context.close()
