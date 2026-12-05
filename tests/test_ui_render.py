"""Capture the real ingress UI against the offline scenarios (pytest -m ui)."""

from __future__ import annotations

import socket
import time
from collections.abc import Iterator
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

import pytest

from tests.ui_preview import FIXED_TIME, HOST, PREVIOUS_WEEK, TIMEZONE, preview_server, scenarios

pytestmark = pytest.mark.ui
pw = pytest.importorskip("playwright.sync_api")
SHOTS = Path(__file__).resolve().parents[1] / "build" / "ui-shots"
LANDMARKS = {
    "mode": "Holds and causes",
    "statistics": "Hourly history",
    "statistics-week": "Daily history",
}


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


@pytest.fixture(scope="module", params=scenarios())
def preview_origin(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory, browser: pw.Browser,
) -> Iterator[tuple[str, str]]:
    # Depend on Chromium so unprovisioned hosts skip before opening a listener.
    scenario: str = request.param
    directory = tmp_path_factory.mktemp(f"ui-preview-{scenario}")
    server = preview_server(directory, scenario, 0)
    with socket.socket() as listener:
        # Reserve the kernel-selected port and hand over the same socket (no bind race).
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


@pytest.mark.parametrize("screen", ["plan", "mode", "statistics", "statistics-week", "settings"])
@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_render(
    browser: pw.Browser, preview_origin: tuple[str, str], screen: str, width: int,
) -> None:
    scenario, origin = preview_origin
    errors: list[str] = []
    context = browser.new_context(
        viewport={"width": width, "height": 844 if width == 390 else 900},
        device_scale_factor=2 if width == 390 else 1,
        timezone_id=TIMEZONE, locale="en-GB", service_workers="block",
    )

    def is_local(url: str) -> bool:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}" == origin

    def guard(route: pw.Route) -> None:
        if is_local(route.request.url):
            route.continue_()
        else:
            route.abort()

    def check_request(request: pw.Request) -> None:
        if not is_local(request.url):
            errors.append(f"Off-origin request: {request.method} {request.url}")

    def check_console(message: pw.ConsoleMessage) -> None:
        if message.type == "error":
            errors.append(f"Console error: {message.text}")

    def check_response(response: pw.Response) -> None:
        if urlsplit(response.url).path.startswith("/api/") and response.status >= 400:
            errors.append(f"API response {response.status}: {response.url}")

    try:
        context.route("**/*", guard)
        context.on("request", check_request)
        context.on("requestfailed", lambda r: errors.append(f"Failed request: {r.url} {r.failure}"))
        context.on("response", check_response)
        page = context.new_page()
        page.on("console", check_console)
        page.on("pageerror", lambda e: errors.append(f"Page exception: {e}"))
        page.clock.set_fixed_time(FIXED_TIME)
        hash_route = "statistics" if screen == "statistics-week" else screen
        page.goto(f"{origin}/#/{hash_route}", wait_until="networkidle")
        if screen == "statistics-week":
            page.get_by_role("heading", name="Hourly history", exact=True).wait_for()
            page.get_by_role("button", name="Week", exact=True).click()
            page.get_by_role("heading", name="Daily history", exact=True).wait_for()
            # The fixture clock is a weekday: Week opens a partial current week.
            # Capture the previous complete week so all seven days have data.
            with page.expect_response(f"{origin}/api/history?range=week&at={PREVIOUS_WEEK}"):
                page.get_by_role("button", name="Previous", exact=True).click()
        if screen == "plan":
            page.get_by_text("Measured solar so far:", exact=False).wait_for()
            page.locator(".carbon-legend").wait_for()
            page.get_by_role("heading", name="Why this plan", exact=True).wait_for()
            page.get_by_role("heading", name="Forecast for this plan", exact=True).wait_for()
            assert "saving" not in page.locator("main").inner_text().casefold()
            if scenario == "why-untrusted":
                assert page.locator(".why-answer-summary").inner_text() == (
                    "SoC is not trusted, so the plan's figures are hidden."
                )
                assert "Target SoC" not in page.locator(".why-answer").inner_text()
                assert "£" not in page.locator(".why-forecast").inner_text()
        elif screen == "settings":
            page.get_by_text("Last run ", exact=False).wait_for()
        else:
            page.get_by_role("heading", name=LANDMARKS[screen], exact=True).wait_for()
        page.wait_for_load_state("networkidle")
        shot = SHOTS / scenario / f"{screen}-{width}.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=shot, full_page=True)
        if screen == "plan":
            page.get_by_text("Reasons behind this plan", exact=True).click()
            reasons = page.locator(".why-reasons[open]")
            reasons.wait_for()
            if scenario == "why-export":
                assert "post-event reserve" in reasons.inner_text()
            if scenario == "native":
                assert "The native preview is for display only; it is not applied." in (
                    reasons.inner_text()
                )
            page.screenshot(path=shot.with_name(f"plan-reasons-{width}.png"), full_page=True)
    finally:
        context.close()
        assert not errors, "\n".join(errors)
