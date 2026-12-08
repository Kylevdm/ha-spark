"""Throwaway #861 screenshot pass over the fixture-backed ingress preview.

Renders the prototype planned-vs-actual SoC work: the overlay on the Plan chart
for today's elapsed half-hours, the planned-vs-actual strip in Activity's "Day at
a glance", and a native row's recorded mode in place of "mode not recorded".
Phone and desktop width, light and dark, both prototype variants
(A two lines, B the difference) and the synthetic proto861 states.

Writes PNGs to ``build/proto-861/``. Exits non-zero on any console error, page
exception or API response >= 400 (the stubbed 500 of the ``error`` state is
expected and not collected), on a payload that carries a raw SoC value, on an
Activity page that scrolls sideways at 390 px, and on a native row whose words
are not its recorded mode. Also prints every rendered occurrence of "applied".

Never part of a merge; scratch only.

Run from the worktree root:

    python ha_spark/api/static_assets.py
    python -m tests.proto_shots
"""

from __future__ import annotations

import json
import socket
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlsplit

from playwright.sync_api import Browser, Page, Route, sync_playwright

from tests.ui_preview import FIXED_TIME, HOST, TIMEZONE, preview_server

ROOT = Path(__file__).resolve().parents[1]
SHOTS = ROOT / "build" / "proto-861"
FIXTURES = ROOT / "tests" / "fixtures" / "ui"
VIEWPORTS = {390: (390, 844, 2), 1280: (1280, 900, 1)}
CLOCKS_TIME = datetime(2025, 10, 26, 12, tzinfo=UTC)
ERROR_BODY = json.dumps({"error": "activity unavailable in the preview"})

# Never in a payload: the raw stored SoC and the inputs behind it.
FORBIDDEN_KEYS = frozenset((
    "soc_value_pct", "soc_status", "start_energy_kwh", "capacity_kwh", "planned_soc_issued_at",
))
SOC_KEYS = ["actual_pct", "at", "planned_pct"]

# state: (scenario directory, fixed page clock, Activity day label to wait for)
STATES = {
    "full": ("proto861-full", FIXED_TIME, "2026-01-16"),
    "gaps": ("base", FIXED_TIME, "2026-01-16"),
    "untrusted": ("proto861-untrusted", FIXED_TIME, "2026-01-16"),
    "restart": ("proto861-restart", FIXED_TIME, "2026-01-16"),
    "noplanned": ("proto861-noplanned", FIXED_TIME, "2026-01-16"),
    "empty": ("activity-empty", FIXED_TIME, "2026-01-16"),
    "fresh": ("activity-fresh", FIXED_TIME, "2026-01-16"),
    "native": ("native", FIXED_TIME, "2026-01-16"),
    "previous-day": ("base", FIXED_TIME, "2026-01-15"),
    "clocks": ("proto861-clocks", CLOCKS_TIME, "2025-10-26"),
    "error": ("base", FIXED_TIME, "2026-01-16"),
}

ACTIVITY_STATES = (
    "full", "gaps", "untrusted", "restart", "noplanned",
    "empty", "fresh", "native", "previous-day", "clocks",
)
PLAN_STATES = ("full", "gaps", "untrusted", "restart", "noplanned", "clocks", "error")
MIDNIGHT_STATES = ("full", "clocks")
TEXT_STATES = ("full", "noplanned", "error")

# kind, name, state, variant, width, dark
SHOT_LIST = [
    *(
        ("activity", f"{variant}-activity-{state}-390", state, variant, 390, False)
        for state in ACTIVITY_STATES
        for variant in ("A", "B")
    ),
    *(
        ("plan", f"{variant}-plan-{state}-390", state, variant, 390, False)
        for state in PLAN_STATES
        for variant in ("A", "B")
    ),
    *(
        ("plan-midnight", f"{variant}-plan-{state}-midnight-390", state, variant, 390, False)
        for state in MIDNIGHT_STATES
        for variant in ("A", "B")
    ),
    *(
        ("plan-text", f"A-plan-text-{state}-390", state, "A", 390, False)
        for state in TEXT_STATES
    ),
    ("spine", "A-spine-native-390", "native", "A", 390, False),
    *(
        ("activity", f"{variant}-activity-full-1280", "full", variant, 1280, False)
        for variant in ("A", "B")
    ),
    *(
        ("plan", f"{variant}-plan-full-1280", "full", variant, 1280, False)
        for variant in ("A", "B")
    ),
    *(
        ("activity", f"{variant}-activity-full-390-dark", "full", variant, 390, True)
        for variant in ("A", "B")
    ),
    *(
        ("plan", f"{variant}-plan-full-390-dark", "full", variant, 390, True)
        for variant in ("A", "B")
    ),
]

MODE_WORDS = {"observe": "Observe", "protect": "Protect", "optimise": "Optimise"}


def native_expectations() -> dict[str, str]:
    """The words a native row must show, from its own recorded mode."""
    payload = json.loads((FIXTURES / "native" / "activity.json").read_text())
    expected = {}
    for slot in payload["slots"]:
        native = slot.get("native_mode")
        recorded = slot.get("operating_mode") == "authority_unknown" and native in MODE_WORDS
        expected[slot["slot_start"]] = MODE_WORDS[native] if recorded else "mode not recorded"
    return expected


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


def scan_keys(node, path="payload") -> list[str]:
    """Every forbidden key, at any depth."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key in FORBIDDEN_KEYS:
                found.append(f"{path}.{key} is in the payload")
            found.extend(scan_keys(value, f"{path}.{key}"))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found.extend(scan_keys(value, f"{path}[{index}]"))
    return found


def check_payload(payload) -> list[str]:
    """The payload carries three-key `soc` entries and no raw SoC value anywhere."""
    problems = scan_keys(payload)
    entries = payload.get("soc") if isinstance(payload, dict) else None
    for index, entry in enumerate(entries or []):
        if not isinstance(entry, dict) or sorted(entry) != SOC_KEYS:
            problems.append(f"soc[{index}] keys are {sorted(entry or [])}, not {SOC_KEYS}")
    return problems


def wait_for_activity(page: Page, state: str) -> None:
    page.get_by_role("heading", name="Activity", exact=True).wait_for()
    page.locator(".activity-counts").wait_for()
    page.wait_for_load_state("networkidle")
    if state == "previous-day":
        page.get_by_role("button", name="Older", exact=True).click()
        page.locator('.activity-day time[datetime="2026-01-15"]').wait_for()
        page.wait_for_load_state("networkidle")


def wait_for_plan(page: Page) -> None:
    page.get_by_role("heading", name="Plan", exact=True).wait_for()
    page.locator(".chart-scroll").wait_for()
    page.wait_for_load_state("networkidle")


def scroll_to_now(page: Page, at_start: bool) -> None:
    """Align "now" (or 00:00) with the right edge of the scrolling chart."""
    page.evaluate(
        """({atStart}) => {
            const scroller = document.querySelector('.chart-scroll');
            if (!scroller) return;
            const svg = scroller.querySelector('svg');
            const marker = scroller.querySelector('.now-marker');
            if (atStart || !svg || !marker) { scroller.scrollLeft = 0; return; }
            const box = svg.getBoundingClientRect();
            const units = svg.viewBox.baseVal.width || box.width;
            const scale = box.width / units;
            const now = parseFloat(marker.getAttribute('x1'));
            scroller.scrollLeft = now * scale - scroller.clientWidth + 24;
        }""",
        {"atStart": at_start},
    )


def capture(browser: Browser, origin: str, shot, applied: list[str],
            problems: list[str]) -> list[str]:
    kind, name, state, variant, width, dark = shot
    _scenario, fixed, _day = STATES[state]
    viewport_width, viewport_height, scale = VIEWPORTS[width]
    errors: list[str] = []
    context = browser.new_context(
        viewport={"width": viewport_width, "height": viewport_height},
        device_scale_factor=scale,
        timezone_id=TIMEZONE, locale="en-GB", service_workers="block",
        color_scheme="dark" if dark else "light",
    )

    def is_local(url: str) -> bool:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}" == origin

    def guard(route: Route) -> None:
        if is_local(route.request.url):
            route.continue_()
        else:
            route.abort()

    def check_activity(route: Route) -> None:
        # Read the body the page receives, then hand it on unchanged.
        response = route.fetch()
        problems.extend(f"{name}: {problem}" for problem in check_payload(response.json()))
        route.fulfill(response=response)

    def check_request(request) -> None:
        if not is_local(request.url):
            errors.append(f"Off-origin request: {request.method} {request.url}")

    def check_console(message) -> None:
        if message.type != "error":
            return
        # The stubbed 500 also logs a browser resource error; it is expected.
        if state == "error" and "500" in message.text:
            return
        errors.append(f"Console error: {message.text}")

    def check_response(response) -> None:
        if urlsplit(response.url).path.startswith("/api/") and response.status >= 400:
            if state == "error" and "/api/activity" in urlsplit(response.url).path:
                return
            errors.append(f"API response {response.status}: {response.url}")

    screen = "activity" if kind in ("activity", "spine") else "plan"
    try:
        context.route("**/*", guard)
        context.route("**/api/activity*", check_activity)
        context.on("request", check_request)
        context.on("requestfailed", lambda r: errors.append(f"Failed request: {r.url} {r.failure}"))
        context.on("response", check_response)
        page = context.new_page()
        page.on("console", check_console)
        page.on("pageerror", lambda e: errors.append(f"Page exception: {e}"))
        if state == "error":
            page.route(
                "**/api/activity*",
                lambda route: route.fulfill(
                    status=500, content_type="application/json", body=ERROR_BODY,
                ),
            )
        page.clock.set_fixed_time(fixed)
        page.goto(f"{origin}/?proto={variant}#/{screen}", wait_until="networkidle")
        if screen == "activity":
            wait_for_activity(page, state)
        else:
            wait_for_plan(page)
        if kind == "spine":
            page.get_by_role("button", name="See more", exact=True).click()
            page.locator(".activity-spine.is-open").wait_for()
            page.wait_for_load_state("networkidle")
            check_native_modes(page, name, problems)
        target = SHOTS / f"{name}.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        if kind == "plan-text":
            page.get_by_role("region", name="Today so far").screenshot(path=target)
        elif kind in ("plan", "plan-midnight") and width == 390:
            scroll_to_now(page, at_start=kind == "plan-midnight")
            page.locator(".chart-scroll").screenshot(path=target)
        elif kind in ("plan", "plan-midnight"):
            page.screenshot(path=target, full_page=True)
        else:
            page.screenshot(path=target, full_page=True)

        if screen == "activity" and width == 390:
            overflow = page.evaluate(
                """() => ({
                    scroll: document.documentElement.scrollWidth,
                    client: document.documentElement.clientWidth,
                })""",
            )
            if overflow["scroll"] > overflow["client"]:
                errors.append(
                    f"Activity scrolls sideways at 390 px: {overflow['scroll']} > "
                    f"{overflow['client']}",
                )
        if screen == "activity":
            regions = [".activity-glance"]
            if kind == "spine" or width >= 1280:
                regions.append(".activity-spine")
            for region in regions:
                locator = page.locator(region).first
                if not locator.count():
                    continue
                applied.extend(
                    f"{name}: {line.strip()}"
                    for line in locator.inner_text().splitlines() if "applied" in line
                )
    finally:
        context.close()
    return errors


def check_native_modes(page: Page, name: str, problems: list[str]) -> None:
    """A native row says its own recorded mode, never "mode not recorded" by default."""
    expected = native_expectations()
    rows = json.loads((FIXTURES / "native" / "activity.json").read_text())["slots"]
    modes = {slot["slot_start"]: slot.get("native_mode") for slot in rows}
    for row in page.locator('.activity-row[data-kind="plan"]').all():
        at = row.locator("time").first.get_attribute("datetime")
        words = expected.get(at)
        if words is None:
            problems.append(f"{name}: plan-ask row for an unknown half-hour: {at}")
            continue
        text = " ".join(row.inner_text().split())
        if words not in text:
            problems.append(f"{name}: {at} should read {words}: {text}")
        if modes.get(at) == "observe" and "Nothing was written" not in text:
            problems.append(f"{name}: {at} is an Observe row without its written note: {text}")


def main() -> int:
    failures: list[str] = []
    applied: list[str] = []
    problems: list[str] = []
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - the prototype script reports and stops
            print(f"Chromium could not launch: {exc}", file=sys.stderr)
            return 1
        try:
            for state in dict.fromkeys(shot[2] for shot in SHOT_LIST):
                scenario = STATES[state][0]
                shots = [shot for shot in SHOT_LIST if shot[2] == state]
                with TemporaryDirectory(prefix=f"proto-861-{scenario}-") as tmp:
                    with preview_origin(scenario, Path(tmp)) as origin:
                        for shot in shots:
                            try:
                                errors = capture(browser, origin, shot, applied, problems)
                            except Exception as exc:  # noqa: BLE001 - report all shots
                                failures.append(f"{shot[1]}: {exc}")
                                continue
                            failures.extend(f"{shot[1]}: {error}" for error in errors)
        finally:
            browser.close()
    print('\nRendered occurrences of "applied":')
    print("\n".join(f"  {line}" for line in applied) if applied else "  none")
    print("\nPayload and native-row checks:")
    print("\n".join(f"  {line}" for line in problems) if problems else "  clean")
    failures.extend(problems)
    if failures:
        print("\n" + "\n".join(failures), file=sys.stderr)
        return 1
    print(f"\nWrote {len(SHOT_LIST)} screenshots to {SHOTS}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
