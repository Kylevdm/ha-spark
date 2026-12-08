"""Throwaway screenshot pass for the #853 "Why this plan" prototype.

Never merged. Start it from the worktree root so this worktree's assets are
served::

    python -m ha_spark.api.static_assets
    python -m tests.proto_shots

Every shot is written to ``build/proto-853/``. Any console error, page
exception, off-origin request or failed API read fails the run.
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

from tests.ui_preview import FIXED_TIME, HOST, TIMEZONE, preview_server

SHOTS = Path(__file__).resolve().parents[1] / "build" / "proto-853"
VARIANTS = ("A", "B")
STATES = ("export", "untrusted", "preview")
SIZES = ((390, 844, 2), (1280, 900, 1))


@contextmanager
def preview(scenario: str):
    """Run one fixture preview on a kernel-selected loopback port."""
    with TemporaryDirectory(prefix="ha-spark-proto853-") as tmp:
        server = preview_server(Path(tmp), scenario, 0)
        with socket.socket() as listener:
            listener.bind((HOST, 0))
            port = listener.getsockname()[1]
            thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() >= deadline:
                        raise RuntimeError(f"preview {scenario} did not start")
                    time.sleep(0.01)
                yield f"http://{HOST}:{port}"
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                if thread.is_alive():
                    raise RuntimeError(f"preview {scenario} did not shut down")


def shoot(
    browser: Browser,
    origin: str,
    variant: str,
    width: int,
    height: int,
    scale: int,
    name: str,
    *,
    open_reasons: bool,
) -> list[str]:
    errors: list[str] = []
    context = browser.new_context(
        viewport={"width": width, "height": height},
        device_scale_factor=scale,
        timezone_id=TIMEZONE,
        locale="en-GB",
        service_workers="block",
    )

    def is_local(url: str) -> bool:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}" == origin

    def guard(route: Route) -> None:
        if is_local(route.request.url):
            route.continue_()
        else:
            route.abort()

    def check_request(request) -> None:  # noqa: ANN001 - Playwright type is runtime-only
        if not is_local(request.url):
            errors.append(f"Off-origin request: {request.method} {request.url}")

    def check_console(message) -> None:  # noqa: ANN001
        if message.type == "error":
            errors.append(f"Console error: {message.text}")

    def check_response(response) -> None:  # noqa: ANN001
        if urlsplit(response.url).path.startswith("/api/") and response.status >= 400:
            errors.append(f"API response {response.status}: {response.url}")

    try:
        context.route("**/*", guard)
        context.on("request", check_request)
        context.on("requestfailed",
                   lambda r: errors.append(f"Failed request: {r.url} {r.failure}"))
        context.on("response", check_response)
        page: Page = context.new_page()
        page.on("console", check_console)
        page.on("pageerror", lambda e: errors.append(f"Page exception: {e}"))
        page.clock.set_fixed_time(FIXED_TIME)
        page.goto(f"{origin}/?proto={variant}#/plan", wait_until="networkidle")
        page.locator(".plan-screen .why-costs-card").wait_for()
        page.get_by_text("Measured solar so far:", exact=False).wait_for()
        page.locator(".carbon-legend").wait_for()
        if open_reasons:
            page.locator(".why-disclosure > summary").click()
            page.locator(".why-disclosure[open]").wait_for()
        page.wait_for_load_state("networkidle")
        shot = SHOTS / f"{name}.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=shot, full_page=True)
        print(f"wrote {shot}")
    finally:
        context.close()
    return errors


def main() -> int:
    errors: list[str] = []
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except Exception as error:  # noqa: BLE001 - report, then fail the run
            print(f"Chromium could not launch: {error}", file=sys.stderr)
            return 1
        try:
            with preview("base") as origin:
                for variant in VARIANTS:
                    for width, height, scale in SIZES:
                        errors += shoot(browser, origin, variant, width, height, scale,
                                        f"{variant}-{width}", open_reasons=False)
                    errors += shoot(browser, origin, variant, 390, 844, 2,
                                    f"{variant}-reasons-390", open_reasons=True)
            for state in STATES:
                with preview(f"proto853-{state}") as origin:
                    for variant in VARIANTS:
                        # The preview limits only appear in the reasons list.
                        errors += shoot(browser, origin, variant, 390, 844, 2,
                                        f"{variant}-{state}-390",
                                        open_reasons=state == "preview")
        finally:
            browser.close()
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
