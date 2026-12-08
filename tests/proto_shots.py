"""Throwaway #858 screenshot pass over the fixture-backed ingress preview.

Renders the prototype Activity screen (day at a glance, and the hour-by-hour
spine behind "See more") at phone and desktop width for the two glance variants
(A counts, B counts with the day's ribbon) and the synthetic proto858 states.
Writes full-page PNGs to ``build/proto-858/``. Exits non-zero on any console
error, page exception or API response >= 400 (the stubbed 500 of the ``error``
state is expected and not collected). Also prints every rendered occurrence of
"applied" and every plan-ask row that lacks its mode words. Never part of a
merge; scratch only.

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

from playwright.sync_api import Browser, Page, Route, sync_playwright

from tests.ui_preview import FIXED_TIME, HOST, TIMEZONE, preview_server

ROOT = Path(__file__).resolve().parents[1]
SHOTS = ROOT / "build" / "proto-858"
VIEWPORTS = {390: (390, 844, 2), 1024: (1024, 768, 1), 1280: (1280, 900, 1)}

GLANCE_STATES = (
    "base",
    "native",
    "proto858-ticket8",
    "proto858-noaxle",
    "proto858-empty",
    "proto858-fresh",
)
# A plan-ask row must say the mode it ran in, or that the mode was not recorded.
MODE_WORDS = ("Observe", "Protect", "Optimise", "mode not recorded")
ERROR_BODY = json.dumps({"error": "activity unavailable in the preview"})

# name, scenario, variant, width, See more open, click Older, stubbed 500
SHOT_LIST = [
    *(
        (f"{variant}-{state}-390", state, variant, 390, False, False, False)
        for state in GLANCE_STATES
        for variant in ("A", "B")
    ),
    *(
        (f"{variant}-error-390", "base", variant, 390, False, False, True)
        for variant in ("A", "B")
    ),
    # The spine is shared by both variants, so it is captured once.
    ("A-spine-base-390", "base", "A", 390, True, False, False),
    ("A-spine-axle-base-390", "base", "A", 390, True, False, False),
    ("A-spine-native-390", "native", "A", 390, True, False, False),
    ("A-spine-previous-day-390", "base", "A", 390, True, True, False),
    *(
        (f"{variant}-base-{width}", "base", variant, width, False, False, False)
        for width in (1024, 1280)
        for variant in ("A", "B")
    ),
    *(
        (f"{variant}-native-1280", "native", variant, 1280, False, False, False)
        for variant in ("A", "B")
    ),
    # The phone nav strip with six items.
    ("A-nav-base-390", "base", "A", 390, False, False, False),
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


def wait_for_activity(page: Page, stub_error: bool) -> None:
    page.get_by_role("heading", name="Activity", exact=True).wait_for()
    if stub_error:
        page.get_by_text("Activity unavailable. Reload to try again.", exact=True).wait_for()
    else:
        page.locator(".activity-counts").wait_for()
        page.locator(".activity-cards, .activity-empty, .activity-unavailable").first.wait_for()
    page.wait_for_load_state("networkidle")


def report_fit(page: Page, name: str) -> None:
    nav = page.get_by_role("navigation", name="Main navigation")
    links = nav.get_by_role("link")
    if links.count() != 6:
        raise AssertionError(f"{name}: expected six nav links, got {links.count()}")
    sizes = nav.evaluate(
        """nav => ({
            scroll: nav.scrollWidth,
            client: nav.clientWidth,
            labels: [...nav.querySelectorAll('a')].map(link => {
                const box = link.getBoundingClientRect();
                return {label: link.textContent, right: Math.round(box.right)};
            }),
        })""",
    )
    labels = ", ".join(entry["label"] for entry in sizes["labels"])
    widest = max(entry["right"] for entry in sizes["labels"])
    fits = sizes["scroll"] <= sizes["client"] and widest <= VIEWPORTS[390][0]
    print(
        f"{name}: nav strip at 390 px {'fits' if fits else 'overflows'} "
        f"(scroll {sizes['scroll']} px, client {sizes['client']} px, "
        f"rightmost link {widest} px; six items: {labels})"
    )


def capture(browser: Browser, origin: str, shot, applied: list[str],
            ask_problems: list[str]) -> list[str]:
    name, _scenario, variant, width, spine, older, stub_error = shot
    viewport_width, viewport_height, scale = VIEWPORTS[width]
    # Above 64rem the CSS shows the spine beside the glance; at 1024 it is still
    # behind "See more".
    spine_rendered = spine or width >= 1280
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
        if message.type != "error":
            return
        # The stubbed 500 also logs a browser resource error; it is expected.
        if stub_error and "500" in message.text:
            return
        errors.append(f"Console error: {message.text}")

    def check_response(response) -> None:
        if urlsplit(response.url).path.startswith("/api/") and response.status >= 400:
            # The stubbed failure is deliberate; every other failed read is not.
            if stub_error and "/api/activity" in urlsplit(response.url).path:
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
        if stub_error:
            page.route(
                "**/api/activity*",
                lambda route: route.fulfill(
                    status=500, content_type="application/json", body=ERROR_BODY,
                ),
            )
        page.clock.set_fixed_time(FIXED_TIME)
        page.goto(f"{origin}/?proto={variant}#/activity", wait_until="networkidle")
        wait_for_activity(page, stub_error)
        if spine:
            page.get_by_role("button", name="See more", exact=True).click()
        if name == "A-spine-axle-base-390":
            page.get_by_role("button", name="Axle").click()
            page.wait_for_load_state("networkidle")
        if older:
            page.get_by_role("button", name="← Older").click()
            page.get_by_text("Thursday 15 January", exact=True).wait_for()
            page.wait_for_load_state("networkidle")
        if name == "A-nav-base-390":
            report_fit(page, name)
        target = SHOTS / f"{name}.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=target, full_page=True)

        if stub_error:
            return errors
        # Report, per state, the rendered occurrences of "applied".
        regions = [".activity-glance"]
        if spine_rendered:
            regions.append(".activity-spine")
        for region in regions:
            text = page.locator(region).first.inner_text()
            applied.extend(
                f"{name}: {line.strip()}"
                for line in text.splitlines() if "applied" in line
            )
        if spine_rendered:
            for text in page.locator(".activity-ask").all_inner_texts():
                squeezed = " ".join(text.split())
                if not any(word in squeezed for word in MODE_WORDS):
                    ask_problems.append(f"{name}: plan-ask row without mode words: {squeezed}")
    finally:
        context.close()
    return errors


def main() -> int:
    failures: list[str] = []
    applied: list[str] = []
    ask_problems: list[str] = []
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - the prototype script reports and stops
            print(f"Chromium could not launch: {exc}", file=sys.stderr)
            return 1
        try:
            for scenario in dict.fromkeys(shot[1] for shot in SHOT_LIST):
                shots = [shot for shot in SHOT_LIST if shot[1] == scenario]
                with TemporaryDirectory(prefix=f"proto-858-{scenario}-") as tmp:
                    with preview_origin(scenario, Path(tmp)) as origin:
                        for shot in shots:
                            try:
                                errors = capture(browser, origin, shot, applied, ask_problems)
                            except Exception as exc:  # noqa: BLE001 - report all shots
                                failures.append(f"{shot[0]}: {exc}")
                                continue
                            failures.extend(f"{shot[0]}: {error}" for error in errors)
        finally:
            browser.close()
    print("\nRendered occurrences of \"applied\":")
    print("\n".join(f"  {line}" for line in applied) if applied else "  none")
    print("\nPlan-ask rows without mode words:")
    print("\n".join(f"  {line}" for line in ask_problems) if ask_problems else "  none")
    failures.extend(ask_problems)
    if failures:
        print("\n" + "\n".join(failures), file=sys.stderr)
        return 1
    print(f"\nWrote {len(SHOT_LIST)} screenshots to {SHOTS}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
