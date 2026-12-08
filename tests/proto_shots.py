"""Throwaway #856 screenshot pass over the fixture-backed ingress preview.

Renders the readable Mode screen for the base, native and proto856 states at
phone width, the three desktop shots the ticket asks for, and the Details,
End supervision confirm and End supervision sent states. Writes full-page PNGs
to ``build/proto-856/`` and exits non-zero on any console error, page exception,
failed request, API response >= 400, or a rendered ``<pre>``/JSON dump on Mode.

Run from the worktree root:

    python -m ha_spark.api.static_assets
    python -m tests.proto_shots
"""

from __future__ import annotations

import socket
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit

from playwright.sync_api import Browser, Page, Route, sync_playwright

from tests.test_ui_guard import JSON_DUMP
from tests.ui_preview import FIXED_TIME, HOST, TIMEZONE, preview_server

ROOT = Path(__file__).resolve().parents[1]
SHOTS = ROOT / "build" / "proto-856"
VIEWPORTS = {390: (390, 844, 2), 1280: (1280, 900, 1)}
STATES = (
    "base",
    "native",
    "proto856-supervision",
    "proto856-holds",
    "proto856-transition",
    "proto856-export",
    "proto856-unknown",
    "proto856-manual",
)

# name, scenario, width, action
SHOT_LIST = [
    *[(f"A-{state}-390", state, 390, None) for state in STATES],
    ("A-base-1280", "base", 1280, None),
    ("A-native-1280", "native", 1280, None),
    ("A-proto856-supervision-1280", "proto856-supervision", 1280, None),
    ("A-details-proto856-holds-390", "proto856-holds", 390, "details"),
    ("A-end-confirm-390", "proto856-supervision", 390, "end-confirm"),
    ("A-end-sent-390", "proto856-supervision", 390, "end-sent"),
]


@contextmanager
def preview_origin(scenario: str, directory: Path):
    """Start one preview server on a kernel-selected loopback port."""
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
                    raise RuntimeError("Fixture preview did not start on loopback")
                time.sleep(0.01)
            yield f"http://{HOST}:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            if thread.is_alive():
                raise RuntimeError("Fixture preview did not shut down")


def check_no_mode_dump(page: Page, errors: list[str]) -> None:
    """Apply the whole-body guard without Mode's #856 exemption."""
    try:
        if page.locator("body pre").count():
            errors.append("Mode rendered a <pre>")
        text = page.locator("body").text_content() or ""
        match = JSON_DUMP.search(text)
        if match:
            errors.append(f"Mode rendered JSON: {match.group(0)!r}")
    except Exception as exc:  # noqa: BLE001 - report the guard failure as a shot failure
        errors.append(f"Could not run the Mode dump guard: {exc}")


def capture(browser: Browser, origin: str, shot) -> list[str]:
    name, _scenario, width, action = shot
    viewport_width, viewport_height, scale = VIEWPORTS[width]
    errors: list[str] = []
    context = browser.new_context(
        viewport={"width": viewport_width, "height": viewport_height},
        device_scale_factor=scale,
        timezone_id=TIMEZONE, locale="en-GB", service_workers="block",
    )

    def is_local(url: str) -> bool:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}" == origin

    def guard(route: Route) -> None:
        if is_local(route.request.url):
            route.continue_()
        else:
            route.abort()

    def check_request(request) -> None:
        if not is_local(request.url):
            errors.append(f"Off-origin request: {request.method} {request.url}")

    def check_console(message) -> None:
        if message.type == "error":
            errors.append(f"Console error: {message.text}")

    def check_response(response) -> None:
        if urlsplit(response.url).path.startswith("/api/") and response.status >= 400:
            errors.append(f"API response {response.status}: {response.url}")

    def stub_mode(route: Route) -> None:
        if route.request.method == "POST":
            route.fulfill(status=200, content_type="application/json",
                          body='{"status": "accepted"}')
        else:
            route.continue_()

    def stub_end(route: Route) -> None:
        try:
            body = route.request.post_data_json
        except Exception:  # noqa: BLE001 - a malformed body is itself a failed shot
            body = None
        if body != {"supervision_id": "supervision_a"}:
            errors.append(f"End supervision posted the wrong body: {body!r}")
        route.fulfill(status=200, content_type="application/json",
                      body='{"status": "accepted"}')

    try:
        context.route("**/*", guard)
        page = context.new_page()
        page.route("**/api/mode", stub_mode)
        page.route("**/api/export/end", stub_end)
        context.on("request", check_request)
        context.on("requestfailed", lambda r: errors.append(f"Failed request: {r.url} {r.failure}"))
        context.on("response", check_response)
        page.on("console", check_console)
        page.on("pageerror", lambda e: errors.append(f"Page exception: {e}"))
        page.clock.set_fixed_time(FIXED_TIME)
        page.goto(f"{origin}/#/mode", wait_until="networkidle")
        page.locator(".mode-deck").wait_for()
        page.wait_for_load_state("networkidle")

        if action == "details":
            page.locator(".mode-details summary").click()
            page.locator(".mode-details[open]").wait_for()
        elif action in ("end-confirm", "end-sent"):
            page.get_by_role("button", name="End supervision", exact=False).click()
            dialog = page.locator("dialog[open]")
            dialog.wait_for()
            if action == "end-sent":
                dialog.get_by_role("button", name="End supervision", exact=True).click()
                page.get_by_text("Supervision request accepted.", exact=False).wait_for()
                page.locator("dialog[open]").wait_for(state="detached")

        check_no_mode_dump(page, errors)
        target = SHOTS / f"{name}.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=target, full_page=True)
    finally:
        context.close()
    return errors


def main() -> int:
    failures: list[str] = []
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - the throwaway script reports and stops
            print(f"Chromium could not launch: {exc}", file=sys.stderr)
            return 1
        try:
            for scenario in dict.fromkeys(shot[1] for shot in SHOT_LIST):
                shots = [shot for shot in SHOT_LIST if shot[1] == scenario]
                with TemporaryDirectory(prefix=f"proto-856-{scenario}-") as tmp:
                    with preview_origin(scenario, Path(tmp)) as origin:
                        for shot in shots:
                            try:
                                errors = capture(browser, origin, shot)
                            except Exception as exc:  # noqa: BLE001 - report all shots
                                failures.append(f"{shot[0]}: {exc}")
                                continue
                            failures.extend(f"{shot[0]}: {error}" for error in errors)
        finally:
            browser.close()
    if failures:
        print("\n".join(failures), file=sys.stderr)
        return 1
    print(f"Wrote {len(SHOT_LIST)} screenshots to {SHOTS}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
