"""Throwaway #855 screenshot pass over the fixture-backed ingress preview.

Opens the Plan screen at ``/?proto=<variant>#/plan``, switches the Why view,
and writes full-page PNGs to ``build/proto-855/``. It also checks that the
Timeline and Ledger views render only payload sentences outside their labelled
table text. Exits non-zero on a console error, page exception, failed request,
API response >= 400, a plan refetch on toggle, or an unlabelled non-payload
text node. Never part of the merge; scratch only.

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
SHOTS = ROOT / "build" / "proto-855"
VIEWPORTS = {390: (390, 844, 2), 1280: (1280, 900, 1)}
SCENARIOS = ("why-normal", "why-export", "why-untrusted", "proto855-native-preview")
VIEWS = ("timeline", "ledger")

# name, variant, view, scenario, width
SHOT_LIST = [
    (f"{variant}-{view}-{scenario}-390", variant, view, scenario, 390)
    for variant in ("A", "B")
    for view in VIEWS
    for scenario in SCENARIOS
] + [
    (f"{variant}-{view}-why-export-1280", variant, view, "why-export", 1280)
    for variant in ("A", "B")
    for view in VIEWS
] + [
    ("A-answer-why-export-390", "A", "answer", "why-export", 390),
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


def plan_fixture(scenario: str) -> dict:
    path = FIXTURE_ROOT / scenario / "plan.json"
    if not path.exists():
        path = FIXTURE_ROOT / "base" / "plan.json"
    return json.loads(path.read_bytes())


def payload_sentences(payload: dict) -> set[str]:
    why = payload["timeline"]["why"]
    values = [why.get("summary"), why.get("soc_reason"), why.get("forecast_note"),
              why.get("forecast_sentence")]
    values += [reason.get("sentence") for reason in why.get("reasons", [])]
    values += [annotation.get("sentence") for annotation in why.get("annotations", [])]
    return {" ".join(value.split()) for value in values if value}


def unlabelled_text_nodes(page) -> list[str]:
    return page.evaluate("""() => {
        const root = document.querySelector('.why-view');
        if (!root) return [];
        const labels = '[data-why-label],[data-why-time],[data-why-number],[data-why-value]';
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
        const found = [];
        while (walker.nextNode()) {
            const node = walker.currentNode;
            const text = node.textContent.replace(/\\s+/g, ' ').trim();
            if (!text) continue;
            if (node.parentElement?.closest(labels)) continue;
            found.push(text);
        }
        return found;
    }""")


def capture(browser: Browser, origin: str, shot, payload: dict) -> list[str]:
    name, variant, view, _scenario, width = shot
    viewport_width, viewport_height, scale = VIEWPORTS[width]
    errors: list[str] = []
    plan_reads: list[str] = []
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
        path = urlsplit(request.url).path
        if not is_local(request.url):
            errors.append(f"Off-origin request: {request.method} {request.url}")
        elif path == "/api/plan":
            plan_reads.append(request.url)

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
        page.goto(f"{origin}/?proto={variant}#/plan", wait_until="networkidle")
        page.get_by_role("heading", name="Why this plan", exact=True).wait_for()
        page.locator(".why-toggle").wait_for()
        reads_before_toggle = len(plan_reads)
        if view != "answer":
            page.get_by_role("button", name=view.title(), exact=True).click()
            page.locator(f".why-{view}").wait_for()
            page.wait_for_timeout(100)
            if len(plan_reads) != reads_before_toggle:
                errors.append(f"Toggle refetched the plan: {plan_reads[reads_before_toggle:]}")
            sentences = payload_sentences(payload)
            for text in unlabelled_text_nodes(page):
                if " ".join(text.split()) not in sentences:
                    message = f"Text absent from payload: {text!r}"
                    print(f"{name}: {message}", file=sys.stderr)
                    errors.append(message)
        page.wait_for_load_state("networkidle")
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
            for scenario in dict.fromkeys(shot[3] for shot in SHOT_LIST):
                shots = [shot for shot in SHOT_LIST if shot[3] == scenario]
                payload = plan_fixture(scenario)
                with TemporaryDirectory(prefix=f"proto-855-{scenario}-") as tmp:
                    with preview_origin(scenario, Path(tmp)) as origin:
                        for shot in shots:
                            try:
                                errors = capture(browser, origin, shot, payload)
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
