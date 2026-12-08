"""Throwaway #857 screenshot pass over the fixture-backed ingress preview.

Renders Home's savings section at phone and desktop width for the two variants
(A compact table, B one cost block per range) and the synthetic proto857
states, including an injected 500 on ``api/savings`` and the two wave B layouts
with a greyed status column. Writes full-page PNGs to ``build/proto-857/``.
Exits non-zero on any console error, page exception or unexpected API response
>= 400. Never part of a merge; scratch only.

Run from the worktree root:

    python -m ha_spark.api.static_assets
    python -m tests.proto_shots
"""

from __future__ import annotations

import json
import socket
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit

from playwright.sync_api import Browser, Route, sync_playwright

from tests.ui_preview import FIXED_TIME, FIXTURE_ROOT, HOST, TIMEZONE, preview_server

ROOT = Path(__file__).resolve().parents[1]
SHOTS = ROOT / "build" / "proto-857"
VIEWPORTS = {390: (390, 844, 2), 1024: (1024, 768, 1), 1280: (1280, 900, 1)}

PHONE_STATES = (
    "base",
    "proto857-partial",
    "proto857-negative",
    "proto857-new",
    "proto857-unavailable",
    "error",
)
WIDE_STATES = ("base",)
NATIVE_STATES = ("native", "home-unreachable")

# name, scenario, state, variant, width
SHOT_LIST = [
    *(
        (f"{variant}-{state}-390", "base" if state == "error" else state, state, variant, 390)
        for state in PHONE_STATES
        for variant in ("A", "B")
    ),
    *(
        (f"{variant}-base-{width}", "base", "base", variant, width)
        for width in (1024, 1280)
        for variant in ("A", "B")
    ),
    *(
        (f"{variant}-{state}-1280", state, state, variant, 1280)
        for state in NATIVE_STATES
        for variant in ("A", "B")
    ),
]

BANNED = ("money saved", "ha-spark savings")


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


def savings_fixture(scenario: str) -> dict:
    path = FIXTURE_ROOT / scenario / "savings.json"
    if not path.exists():
        path = FIXTURE_ROOT / "base" / "savings.json"
    return json.loads(path.read_text(encoding="utf-8"))


def null_fields(payload: dict) -> list[str]:
    """Names of money/coverage fields the payload leaves null."""
    names = ("battery_savings", "actual_cost", "no_battery_cost", "axle_earnings",
             "free_session_value", "coverage_pct")
    return [f"{entry['range']}.{name}" for entry in payload.get("ranges", [])
            for name in names if entry.get(name) is None]


def wait_for_home(page) -> None:
    page.get_by_role("heading", name="Home", exact=True).wait_for()
    page.get_by_role("heading", name="Battery savings", exact=True).wait_for()
    page.locator(".home-savings").wait_for()
    page.wait_for_load_state("networkidle")


def capture(browser: Browser, origin: str, shot) -> tuple[list[str], list[str]]:
    name, _scenario, state, variant, width = shot
    viewport_width, viewport_height, scale = VIEWPORTS[width]
    errors: list[str] = []
    notes: list[str] = []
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
        if message.type != "error":
            return
        # The stubbed 500 is the point of the error state; the browser logs one
        # resource-load console line for it, which is expected, not collected.
        if state == "error" and "Failed to load resource" in message.text \
                and "status of 500" in message.text:
            return
        errors.append(f"Console error: {message.text}")

    def check_response(response) -> None:
        path = urlsplit(response.url).path
        if not path.startswith("/api/") or response.status < 400:
            return
        # The stubbed failure is the point of the error state; it is expected.
        if state == "error" and path == "/api/savings" and response.status == 500:
            return
        errors.append(f"API response {response.status}: {response.url}")

    try:
        context.route("**/*", guard)
        context.on("request", check_request)
        context.on("requestfailed", lambda r: errors.append(f"Failed request: {r.url} {r.failure}"))
        context.on("response", check_response)
        page = context.new_page()
        page.on("console", check_console)
        page.on("pageerror", lambda e: errors.append(f"Page exception: {e}"))
        if state == "error":
            page.route(
                f"{origin}/api/savings",
                lambda route: route.fulfill(
                    status=500,
                    content_type="application/json",
                    body=json.dumps({"error": "preview failure"}),
                ),
            )
        page.clock.set_fixed_time(FIXED_TIME)
        page.goto(f"{origin}/?proto={variant}#/home", wait_until="networkidle")
        wait_for_home(page)
        savings_text = page.locator(".home-savings").inner_text()
        main_text = page.locator("main").inner_text().casefold()
        payload = savings_fixture("base" if state == "error" else state)
        missing = null_fields(payload)
        if missing and "£0.00" in savings_text:
            notes.append(
                f"£0.00 rendered where the payload is null ({', '.join(missing)}): "
                f"{savings_text!r}",
            )
        for phrase in BANNED:
            if phrase in main_text:
                notes.append(f"Banned wording {phrase!r} rendered: {main_text!r}")
        target = SHOTS / f"{name}.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=target, full_page=True)
    finally:
        context.close()
    return errors, notes


def main() -> int:
    failures: list[str] = []
    findings: list[str] = []
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - the prototype script reports and stops
            print(f"Chromium could not launch: {exc}", file=sys.stderr)
            return 1
        try:
            for scenario in dict.fromkeys(shot[1] for shot in SHOT_LIST):
                shots = [shot for shot in SHOT_LIST if shot[1] == scenario]
                with TemporaryDirectory(prefix=f"proto-857-{scenario}-") as tmp:
                    with preview_origin(scenario, Path(tmp)) as origin:
                        for shot in shots:
                            try:
                                errors, notes = capture(browser, origin, shot)
                            except Exception as exc:  # noqa: BLE001 - report all shots
                                failures.append(f"{shot[0]}: {exc}")
                                continue
                            failures.extend(f"{shot[0]}: {error}" for error in errors)
                            findings.extend(f"{shot[0]}: {note}" for note in notes)
        finally:
            browser.close()
    if findings:
        print("Rendered savings wording findings:", file=sys.stderr)
        print("\n".join(findings), file=sys.stderr)
    if failures or findings:
        if failures:
            print("\n".join(failures), file=sys.stderr)
        return 1
    print(f"Wrote {len(SHOT_LIST)} screenshots to {SHOTS}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
