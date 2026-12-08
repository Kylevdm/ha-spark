"""Throwaway screenshots for #639's typed replan outcome on the Plan control."""

from __future__ import annotations

import json
import shutil
import socket
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit

from playwright.sync_api import Browser, Route, sync_playwright

from tests.ui_preview import FIXED_TIME, HOST, TIMEZONE, preview_server

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "proto639-replan"
SHOTS = ROOT / "build" / "proto-639"
STATES = tuple(sorted(path.stem for path in FIXTURE_ROOT.glob("*.json")))
VARIANTS = ("A", "B")


def _fixture(state: str) -> dict[str, object]:
    return json.loads((FIXTURE_ROOT / f"{state}.json").read_text())


def _capture(
    browser: Browser, origin: str, variant: str, state: str, width: int,
    fixture: dict[str, object],
) -> list[str]:
    errors: list[str] = []
    height = 844 if width == 390 else 900
    context = browser.new_context(
        viewport={"width": width, "height": height},
        device_scale_factor=2 if width == 390 else 1,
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

    def check_request(request: object) -> None:
        url = request.url  # type: ignore[attr-defined]
        if not is_local(url):
            errors.append(f"Off-origin request: {request.method} {url}")  # type: ignore[attr-defined]

    def check_console(message: object) -> None:
        if message.type != "error":  # type: ignore[attr-defined]
            return
        location = message.location  # type: ignore[attr-defined]
        console_url = location.get("url", "") if isinstance(location, dict) else ""
        if (urlsplit(console_url).path == "/api/replan"
                and "Failed to load resource" in message.text):  # type: ignore[attr-defined]
            # Chromium logs the stubbed replan's own 5xx here; the scenario expects it.
            return
        errors.append(f"Console error: {message.text}")  # type: ignore[attr-defined]

    def check_response(response: object) -> None:
        parts = urlsplit(response.url)  # type: ignore[attr-defined]
        if not parts.path.startswith("/api/") or response.status < 400:  # type: ignore[attr-defined]
            return
        # The stubbed replan's own 5xx status is the scenario, not an app failure.
        if parts.path == "/api/replan" and response.request.method == "POST":  # type: ignore[attr-defined]
            return
        errors.append(
            f"API response {response.status}: {response.url}"  # type: ignore[attr-defined]
        )

    def replan(route: Route) -> None:
        if route.request.method != "POST":
            route.continue_()
            return
        route.fulfill(
            status=fixture["status"],  # type: ignore[arg-type]
            headers={"Cache-Control": "no-store", "Content-Type": "application/json"},
            body=json.dumps(fixture["body"]),
        )

    try:
        context.route("**/*", guard)
        context.on("request", check_request)
        context.on("requestfailed", lambda request: errors.append(
            f"Failed request: {request.url} {request.failure}"
        ))
        context.on("response", check_response)
        page = context.new_page()
        page.on("console", check_console)
        page.on("pageerror", lambda error: errors.append(f"Page exception: {error}"))
        page.clock.set_fixed_time(FIXED_TIME)
        page.route("**/api/replan", replan)
        page.goto(f"{origin}/?proto={variant}#/plan", wait_until="networkidle")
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
        page.locator(".plan-outcome").wait_for()
        page.wait_for_load_state("networkidle")

        shot = SHOTS / f"{variant}-{state}-{width}.png"
        page.screenshot(path=shot, full_page=True)
        print(shot.relative_to(ROOT), flush=True)
        if state == "computed_only":
            alias = SHOTS / f"{variant}-{width}.png"
            shutil.copyfile(shot, alias)
            print(alias.relative_to(ROOT), flush=True)
        if width == 390:
            page.evaluate("window.scrollTo(0, 0)")
            top = SHOTS / f"{variant}-{state}-{width}-top.png"
            page.screenshot(path=top, full_page=False)
            print(top.relative_to(ROOT), flush=True)
    finally:
        context.close()
    return errors


def main() -> int:
    if not STATES:
        raise RuntimeError(f"No replan fixtures in {FIXTURE_ROOT}")
    fixtures = {state: _fixture(state) for state in STATES}
    SHOTS.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    with TemporaryDirectory(prefix="ha-spark-proto639-") as tmp:
        server = preview_server(Path(tmp), "base", 0)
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
                origin = f"http://{HOST}:{port}"
                with sync_playwright() as playwright:
                    try:
                        browser = playwright.chromium.launch()
                    except Exception as error:  # noqa: BLE001 - fixed instruction below
                        raise RuntimeError(
                            "Chromium could not launch; run `playwright install chromium`"
                        ) from error
                    try:
                        shots = [
                            (variant, state, 390)
                            for variant in VARIANTS for state in STATES
                        ] + [
                            (variant, "computed_only", 1280) for variant in VARIANTS
                        ]
                        for variant, state, width in shots:
                            try:
                                errors.extend(_capture(
                                    browser, origin, variant, state, width, fixtures[state],
                                ))
                            except Exception as error:  # noqa: BLE001 - report every shot
                                errors.append(
                                    f"{variant}-{state}-{width}: {type(error).__name__}: {error}"
                                )
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                if thread.is_alive():
                    errors.append("Fixture preview did not shut down")
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
