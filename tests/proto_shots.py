"""Throwaway #854 screenshot pass over the fixture-backed ingress preview.

Renders the Home status ledger at phone and desktop width for the two variants
(Mode row vs header-carried mode) and the synthetic proto854 states, plus the
Plan screen at phone width to show the nav strip with Home first. Writes
full-page PNGs to ``build/proto-854/``. Exits non-zero on any console error,
page exception or API response >= 400. Never part of a merge; scratch only.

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

from playwright.sync_api import Browser, Route, sync_playwright

from tests.ui_preview import FIXED_TIME, HOST, TIMEZONE, preview_server

ROOT = Path(__file__).resolve().parents[1]
SHOTS = ROOT / "build" / "proto-854"
VIEWPORTS = {390: (390, 844, 2), 1280: (1280, 900, 1)}

STATES = (
    "base",
    "native",
    "proto854-unreachable",
    "proto854-untrusted",
    "proto854-fallback",
    "proto854-unknown",
    "proto854-noplan",
)
WIDE_STATES = ("base", "native", "proto854-unreachable")

# name, scenario, variant, width, screen
SHOT_LIST = [
    *(
        (f"{variant}-{state}-390", state, variant, 390, "home")
        for state in STATES
        for variant in ("A", "B")
    ),
    *(
        (f"{variant}-{state}-1280", state, variant, 1280, "home")
        for state in WIDE_STATES
        for variant in ("A", "B")
    ),
    # The phone nav strip with Home first (the picked top menu bar).
    ("A-plan-base-390", "base", "A", 390, "plan"),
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


def wait_for_screen(page, screen: str) -> None:
    if screen == "home":
        page.get_by_role("heading", name="Home", exact=True).wait_for()
        page.locator(".home-plan").wait_for()
    elif screen == "plan":
        page.get_by_text("Measured solar so far:", exact=False).wait_for()
        page.locator(".carbon-legend").wait_for()
    page.wait_for_load_state("networkidle")


def capture(browser: Browser, origin: str, shot) -> list[str]:
    name, _scenario, variant, width, screen = shot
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

    try:
        context.route("**/*", guard)
        context.on("request", check_request)
        context.on("requestfailed", lambda r: errors.append(f"Failed request: {r.url} {r.failure}"))
        context.on("response", check_response)
        page = context.new_page()
        page.on("console", check_console)
        page.on("pageerror", lambda e: errors.append(f"Page exception: {e}"))
        page.clock.set_fixed_time(FIXED_TIME)
        page.goto(f"{origin}/?proto={variant}#/{screen}", wait_until="networkidle")
        wait_for_screen(page, screen)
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
        except Exception as exc:  # noqa: BLE001 - the prototype script reports and stops
            print(f"Chromium could not launch: {exc}", file=sys.stderr)
            return 1
        try:
            for scenario in dict.fromkeys(shot[1] for shot in SHOT_LIST):
                shots = [shot for shot in SHOT_LIST if shot[1] == scenario]
                with TemporaryDirectory(prefix=f"proto-854-{scenario}-") as tmp:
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
