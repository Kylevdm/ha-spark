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
HOME_SCENARIOS = (
    "base", "native", "home-unreachable", "home-untrusted", "home-fallback",
    "home-unknown", "home-noplan",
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
def test_refresh_button_reloads_status_and_health(
    browser: pw.Browser, preview_origin: tuple[str, str],
) -> None:
    _, origin = preview_origin
    page = open_home(browser, origin, 390)
    try:
        with page.expect_response(f"{origin}/api/status"), page.expect_response(
            f"{origin}/api/health"
        ):
            page.get_by_role("button", name="Refresh", exact=True).click()
        page.wait_for_load_state("networkidle")
    finally:
        page.close()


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
