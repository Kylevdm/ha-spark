"""Render the Plan control's typed replan outcome card against stubbed replies (pytest -m ui).

The fixture preview is read-only (every POST is 405), so each state's replan
reply is stubbed with Playwright ``page.route`` from ``tests/fixtures/replan``.
"""

from __future__ import annotations

import json
import socket
import time
from collections.abc import Iterator
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

import pytest

from tests.ui_preview import FIXED_TIME, HOST, TIMEZONE, preview_server

pytestmark = pytest.mark.ui
pw = pytest.importorskip("playwright.sync_api")
ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "replan"
SHOTS = ROOT / "build" / "ui-shots" / "replan"
WIDTHS = (390, 1024, 1280)


def states() -> tuple[str, ...]:
    return tuple(sorted(path.stem for path in FIXTURES.glob("*.json")))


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
def preview_origin(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory, browser: pw.Browser,
) -> Iterator[str]:
    # Depend on Chromium so unprovisioned hosts skip before opening a listener.
    directory = tmp_path_factory.mktemp("ui-preview-replan")
    server = preview_server(directory, "base", 0)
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
            yield f"http://{HOST}:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive(), "Fixture preview did not shut down"


@pytest.mark.parametrize("state", states())
@pytest.mark.parametrize("width", WIDTHS)
def test_replan_outcome_card(
    browser: pw.Browser, preview_origin: str, state: str, width: int,
) -> None:
    fixture = json.loads((FIXTURES / f"{state}.json").read_text())
    errors: list[str] = []
    context = browser.new_context(
        viewport={"width": width, "height": 844 if width == 390 else 900},
        device_scale_factor=2 if width == 390 else 1,
        timezone_id=TIMEZONE, locale="en-GB", service_workers="block",
    )

    def is_local(url: str) -> bool:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}" == preview_origin

    def guard(route: pw.Route) -> None:
        if is_local(route.request.url):
            route.continue_()
        else:
            route.abort()

    def check_request(request: pw.Request) -> None:
        if not is_local(request.url):
            errors.append(f"Off-origin request: {request.method} {request.url}")

    def check_console(message: pw.ConsoleMessage) -> None:
        if message.type != "error":
            return
        location = message.location
        console_url = location.get("url", "") if isinstance(location, dict) else ""
        if (urlsplit(console_url).path == "/api/replan"
                and "Failed to load resource" in message.text):
            # Chromium logs the stubbed replan's own 5xx here; the state expects it.
            return
        errors.append(f"Console error: {message.text}")

    def check_response(response: pw.Response) -> None:
        parts = urlsplit(response.url)
        if not parts.path.startswith("/api/") or response.status < 400:
            return
        # The stubbed replan's own 5xx status is the scenario, not an app failure.
        if parts.path == "/api/replan" and response.request.method == "POST":
            return
        errors.append(f"API response {response.status}: {response.url}")

    def stub_replan(route: pw.Route) -> None:
        if route.request.method != "POST":
            route.continue_()
            return
        route.fulfill(
            status=fixture["status"],
            headers={"Cache-Control": "no-store", "Content-Type": "application/json"},
            body=json.dumps(fixture["body"]),
        )

    try:
        context.route("**/*", guard)
        context.on("request", check_request)
        context.on("requestfailed", lambda r: errors.append(f"Failed request: {r.url} {r.failure}"))
        context.on("response", check_response)
        page = context.new_page()
        page.on("console", check_console)
        page.on("pageerror", lambda e: errors.append(f"Page exception: {e}"))
        page.clock.set_fixed_time(FIXED_TIME)
        page.route("**/api/replan", stub_replan)
        page.goto(f"{preview_origin}/#/plan", wait_until="networkidle")
        page.get_by_text("Measured solar so far:", exact=False).wait_for()
        page.locator(".carbon-legend").wait_for()
        if fixture["status"] == 200:
            with page.expect_response(lambda response: (
                urlsplit(response.url).path == "/api/plan"
                and response.request.method == "GET"
            )):
                page.get_by_role("button", name="Replan", exact=True).click()
        else:
            page.get_by_role("button", name="Replan", exact=True).click()
        page.locator(".plan-outcome-card").wait_for()
        page.wait_for_load_state("networkidle")
        shot = SHOTS / f"{state}-{width}.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=shot, full_page=True)
    finally:
        context.close()
        assert not errors, "\n".join(errors)
