"""Capture the real ingress UI against the offline scenarios (pytest -m ui)."""

from __future__ import annotations

import socket
import time
from collections.abc import Iterator
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

import pytest

from tests.test_ui_guard import assert_no_dumps, shoot
from tests.test_ui_preview import fixture_payload
from tests.ui_preview import FIXED_TIME, HOST, PREVIOUS_WEEK, TIMEZONE, preview_server, scenarios

pytestmark = pytest.mark.ui
pw = pytest.importorskip("playwright.sync_api")
SHOTS = Path(__file__).resolve().parents[1] / "build" / "ui-shots"
LANDMARKS = {
    "home": "Home",
    "activity": "Activity",
    "mode": "Battery holds",
    "statistics": "Hourly history",
    "statistics-week": "Daily history",
    "statistics-half-hour": "Half-hour history",
}
SCREENS = ("home", "plan", "activity", "mode", "statistics", "settings")


def assert_navigation(page: pw.Page, width: int) -> None:
    nav = page.get_by_role("navigation", name="Main navigation")
    links = nav.get_by_role("link")
    # Any new screen must also get a render case (and thus go through the guard).
    assert links.evaluate_all("links => links.map(link => link.hash)") == [
        f"#/{screen}" for screen in SCREENS
    ]
    # The banner holds the brand, the links and the status line (#1079).
    box = page.get_by_role("banner").bounding_box()
    workspace = page.locator(".workspace").bounding_box()
    assert box is not None and workspace is not None
    tops = links.evaluate_all("links => links.map(link => link.getBoundingClientRect().top)")
    heights = links.evaluate_all("links => links.map(link => link.offsetHeight)")
    assert min(heights) >= 44
    if width < 900:
        # Two rows of three.
        assert len(set(tops[:3])) == len(set(tops[3:])) == 1 and tops[0] < tops[3]
        assert box["x"] == workspace["x"] == 0 and box["width"] == width
        assert workspace["y"] == box["y"] + box["height"]
        assert links.evaluate_all("""links => links.every(link => {
            const range = document.createRange();
            range.selectNodeContents(link.lastChild);  // The name, after its icon.
            return range.getClientRects().length === 1;
        })""")
    else:
        assert len(set(tops)) == 6
        assert box["y"] == workspace["y"] == 0 and box["width"] == 224
        assert workspace["x"] == box["x"] + box["width"]


def assert_header(page: pw.Page, scenario: str) -> None:
    header = page.get_by_role("banner")
    mode = {"header-fallback": "Optimise", "header-unknown": "Unknown"}.get(scenario, "Observe")
    assert header.locator(".header-bar strong").inner_text() == mode
    # Warnings are above the content, never in the rail.
    assert not header.locator(".header-notice").count()
    notice = page.locator(".notices .header-notice p").all_inner_texts()
    assert ("Fallback active" in header.inner_text()) == (scenario == "header-fallback")
    if scenario in {"header-fallback", "header-unknown"}:
        assert "Fallback off" not in header.inner_text()
    else:
        assert "Fallback off" in header.inner_text()
    if scenario == "header-fallback":
        assert notice == ["Fallback charging is active: SoC reading not trusted; other cause."]
    else:
        assert notice == {
            "header-transition": ["A change to Optimise is in progress."],
            "header-unknown": ["No changes are applied until the operating mode is known.",
                               "The authority store could not be saved, so writes are blocked."],
        }.get(scenario, [])
    assert "canary" not in header.text_content() + page.locator(".notices").text_content()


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


@pytest.mark.parametrize("screen", [*SCREENS, "statistics-week", "statistics-half-hour"])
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
        hash_route = "statistics" if screen.startswith("statistics-") else screen
        page.goto(f"{origin}/#/{hash_route}", wait_until="networkidle")
        if screen == "statistics-week":
            page.get_by_role("heading", name="Hourly history", exact=True).wait_for()
            page.get_by_role("button", name="Week", exact=True).click()
            page.get_by_role("heading", name="Daily history", exact=True).wait_for()
            # The fixture clock is a weekday: Week opens a partial current week.
            # Capture the previous complete week so all seven days have data.
            with page.expect_response(f"{origin}/api/history?range=week&at={PREVIOUS_WEEK}"):
                page.get_by_role("button", name="Previous", exact=True).click()
        if screen == "statistics-half-hour":
            page.get_by_role("heading", name="Hourly history", exact=True).wait_for()
            page.get_by_role("button", name="Half-hourly", exact=True).click()
        if screen == "plan":
            page.locator(".chart-frame svg").first.wait_for()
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
            page.get_by_role("group", name="All settings").wait_for()
        else:
            page.get_by_role("heading", name=LANDMARKS[screen], exact=True).wait_for()
        page.wait_for_load_state("networkidle")
        assert_no_dumps(page, hash_route)
        assert_navigation(page, width)
        if scenario in {"base", "native", "header-fallback", "header-transition", "header-unknown"}:
            assert_header(page, scenario)
        if screen == "plan":
            slots = fixture_payload(scenario, "plan")["timeline"]["slots"]
            strip = page.get_by_role("region", name="What ha-spark plans", exact=True)
            words = strip.locator(".chart-word, .chart-flag").all_text_contents()
            assert {word.strip().lower() for word in words} == {
                action for slot in slots for action in slot["actions"]}
            assert "v2l" not in strip.inner_text().lower()
            if scenario == "home-packs":
                safety = page.locator(".plan-cell-safety").inner_text()
                assert "Charging stopped until 05:35: a cell in pack pack_a reached 3.66 V." in (
                    safety
                )
                assert "No cell safety check: no cell voltages mapped." in safety
        if screen == "statistics-half-hour":
            key = page.locator(".stats-chart-key")
            assert key.is_visible()
            assert all(words in key.inner_text() for words in (
                "G = Gap", "F = Statistics fill", "D = Distributed across missed boundaries",
                "H = Lower resolution (hourly)", "U = Unpriced half-hour",
            ))
        if screen == "plan":
            # The recorded half of the old chart has its own view.
            shoot(page, SHOTS / scenario / f"plan-{width}.png")
            page.get_by_role("button", name="Today so far").click()
            page.get_by_text("Measured solar so far:", exact=False).wait_for()
        if scenario in {"soc-full", "soc-untrusted"} and screen in {"plan", "activity"}:
            chart = page.locator(".soc-recorded" if screen == "plan" else ".activity-soc svg")
            expected_runs = 1 if scenario == "soc-full" else 3
            planned = chart.locator(".soc-planned .soc-trace")
            actual = chart.locator(".soc-actual .soc-trace")
            assert planned.count() == actual.count() == expected_runs
            dash = "line => getComputedStyle(line).strokeDasharray"
            assert planned.first.evaluate(dash) != "none"
            assert actual.first.evaluate(dash) == "none"
            key = page.locator(".soc-key" if screen == "plan" else ".activity-soc figcaption")
            assert all(label in key.inner_text() for label in ("Overnight plan", "Actual"))
            assert page.evaluate("document.documentElement.scrollWidth") == width
        shot = SHOTS / scenario / f"{'plan-today' if screen == 'plan' else screen}-{width}.png"
        shoot(page, shot)
        if screen == "plan":
            page.get_by_role("button", name="From now").click()
            page.get_by_role("button", name="Ledger", exact=True).click()
            ledger = page.locator(".why-ledger")
            ledger.wait_for()
            if scenario == "why-export":
                assert "post-event reserve" in ledger.inner_text()
            if scenario in {"native", "why-preview"}:
                assert "The native preview is for display only; it is not applied." in (
                    ledger.inner_text()
                )
            shoot(page, shot.with_name(f"plan-ledger-{width}.png"))
        if (scenario, screen, width) == ("base", "plan", 1024):
            # Switching views can scroll the page; the layout check measures from the top.
            page.evaluate("window.scrollTo(0, 0)")
            for boundary in (899, 900):
                page.set_viewport_size({"width": boundary, "height": 900})
                assert_navigation(page, boundary)
    finally:
        context.close()
        assert not errors, "\n".join(errors)


@pytest.mark.parametrize("preview_origin", ["soc-full"], indirect=True)
@pytest.mark.parametrize("failure", ["activity", "history"])
def test_plan_recorded_soc_and_other_sources_fail_independently(browser, preview_origin, failure):
    _, origin = preview_origin
    page = browser.new_page(viewport={"width": 390, "height": 844}, service_workers="block")
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda msg: errors.append(msg.text)
            if msg.type == "error" and not msg.text.startswith(
                "Failed to load resource: the server responded with a status of 500",
            ) else None)
    requests = []

    def stub(route):
        if not route.request.url.startswith(f"{origin}/"):
            route.abort()
            return
        path = urlsplit(route.request.url).path
        if path == f"/api/{failure}":
            requests.append(path)
            route.fulfill(status=500, json={"error": "unavailable"})
        else:
            route.continue_()

    try:
        page.route("**/*", stub)
        page.clock.set_fixed_time(FIXED_TIME)
        page.goto(f"{origin}/#/plan", wait_until="networkidle")
        assert requests == [f"/api/{failure}"]
        page.get_by_role("button", name="Today so far").click()
        assert page.locator(".carbon-legend").is_visible()
        if failure == "activity":
            assert page.get_by_text("Measured solar so far:", exact=False).is_visible()
            assert page.get_by_text("Overnight plan and actual SoC unavailable.").is_visible()
            assert page.locator(".soc-recorded").count() == 0
        else:
            assert page.get_by_text("History unavailable. Reload to try again.").is_visible()
            assert page.locator(".soc-key").is_visible()
            assert page.locator(".soc-recorded .soc-trace").count() == 2
    finally:
        page.close()
    assert not errors, errors


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_date_format_save_updates_activity_and_computed_at_without_reloading(
    browser: pw.Browser, preview_origin: tuple[str, str],
) -> None:
    _, origin = preview_origin
    page = browser.new_page(timezone_id="Pacific/Kiritimati", service_workers="block")
    reads = []
    writes = []

    def config(route: pw.Route) -> None:
        if route.request.method == "GET":
            reads.append(route.request.url)
            response = route.fetch()
            payload = response.json()
            if writes:
                payload["revision"] = 1
                payload["settings"]["date_format"] = "long"
            route.fulfill(response=response, json=payload)
        else:
            writes.append((route.request.post_data_json,
                           route.request.headers.get("x-ha-spark-request")))
            route.fulfill(json={"status": "live", "revision": 1, "changed": ["date_format"]})

    try:
        page.route("**/*", lambda route: route.continue_()
                   if route.request.url.startswith(f"{origin}/") else route.abort())
        page.route(f"{origin}/api/config", config)
        page.clock.set_fixed_time(FIXED_TIME)
        page.goto(f"{origin}/#/activity")
        day = page.locator('.activity-day time[datetime="2026-01-16"]')
        pw.expect(day).to_have_text("16-01-2026")
        page.get_by_role("link", name="Plan").click()
        computed = page.get_by_text("Computed at", exact=False)
        pw.expect(computed).to_have_text("Computed at 16-01-2026 at 12:00")
        page.get_by_role("link", name="Settings").click()
        page.get_by_role("button", name="Display Dates as").click()
        picker = page.get_by_role("combobox", name="Date format", exact=True)
        pw.expect(picker).to_have_value("dmy_dash")
        assert picker.locator("option").all_text_contents() == [
            "16-01-2026", "16/01/2026", "2026-01-16", "Friday 16 January",
        ]
        picker.select_option("long")
        page.get_by_role("button", name="Save", exact=True).click()
        page.get_by_text("Saved: Date format. Display only.", exact=True).wait_for()
        assert writes == [({"changes": {"date_format": "long"}, "expected_revision": 0}, "config")]
        page.get_by_role("link", name="Activity").click()
        pw.expect(day).to_have_text("Friday 16 January")
        page.get_by_role("link", name="Plan").click()
        pw.expect(computed).to_have_text("Computed at Friday 16 January at 12:00")
        assert computed.locator("time").get_attribute("datetime") == FIXED_TIME.isoformat()
        assert reads == [f"{origin}/api/config"] * 3
    finally:
        page.close()


@pytest.fixture
def settings_page(browser, preview_origin):
    _, origin = preview_origin
    page = browser.new_page(service_workers="block")
    try:
        page.route("**/*", lambda route: route.continue_()
                   if route.request.url.startswith(f"{origin}/") else route.abort())
        yield page, origin
    finally:
        page.close()


def open_settings_section(page, origin, title):
    page.goto(f"{origin}/#/settings", wait_until="networkidle")
    page.get_by_role("button", name=title).click()
    return page.locator("#settings-form fieldset")


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_section_save_failure_stays_locked_across_page_reload(settings_page):
    page, origin = settings_page
    save_failed = False
    refusal = "Configuration save failed; restart required"

    def config(route):
        nonlocal save_failed
        if route.request.method == "POST":
            save_failed = True
            route.fulfill(status=400, json={"error": refusal})
            return
        response = route.fetch()
        payload = response.json()
        payload["save_failed"] = save_failed
        route.fulfill(response=response, json=payload)

    page.route(f"{origin}/api/config", config)
    fields = open_settings_section(page, origin, "Planning")
    page.locator("#setting-min_soc").fill("25")
    save = page.get_by_role("button", name="Save", exact=True)
    warning = page.get_by_role("heading", name=refusal)
    save.click()
    pw.expect(warning).to_be_visible()
    pw.expect(fields).to_have_js_property("disabled", True)

    page.reload()
    menu = page.get_by_role("group", name="All settings")
    for title in ("Planning", "Tariff", "Solar and forecast", "Household", "Notifications",
                  "Data sources", "Display"):
        menu.get_by_text(title, exact=True).click()
        pw.expect(warning).to_be_visible()
        pw.expect(fields).to_have_attribute("aria-label", title)
        pw.expect(fields).to_have_js_property("disabled", True)
        pw.expect(save).to_be_disabled()

    save_failed = False  # Simulate an add-on restart.
    page.reload()
    menu.get_by_text("Planning", exact=True).click()
    pw.expect(fields).to_have_js_property("disabled", False)
    pw.expect(warning).to_have_count(0)


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_section_sends_only_one_save_for_same_frame_submits(settings_page):
    page, origin = settings_page
    writes = []

    def config(route):
        if route.request.method == "POST":
            writes.append(route.request.post_data_json)
            if len(writes) == 1:
                route.fulfill(json={"revision": 1, "status": "live", "changed": ["min_soc"]})
            else:
                route.fulfill(status=409, json={"error": "conflict", "revision": 1})
            return
        response = route.fetch()
        payload = response.json()
        if writes:
            payload["revision"] = 1
            payload["settings"]["min_soc"] = 25
        route.fulfill(response=response, json=payload)

    page.route(f"{origin}/api/config", config)
    fields = open_settings_section(page, origin, "Planning")
    page.locator("#setting-min_soc").fill("25")
    pw.expect(page.get_by_role("button", name="Save", exact=True)).to_be_enabled()
    page.locator("#settings-form").evaluate("""form => {
        form.requestSubmit();
        form.requestSubmit();
    }""")
    page.wait_for_load_state("networkidle")
    assert writes == [{"expected_revision": 0, "changes": {"min_soc": 25}}]
    pw.expect(page.get_by_text("Saved: Lowest battery level. Replan requested (best effort).",
                               exact=True)).to_be_visible()
    pw.expect(fields).to_have_js_property("disabled", False)


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
@pytest.mark.parametrize("outcome", ["saved", "refused", "conflict", "autofill"])
def test_section_secret_box_after_save(settings_page, outcome):
    page, origin = settings_page
    canary = "synthetic-password-box-canary"
    writes = []

    def config(route):
        if route.request.method == "GET":
            response = route.fetch()
            payload = response.json()
            if writes and outcome != "refused":
                payload["revision"] = 1
                payload["settings"]["octopus_account_number"] = (
                    "A-OTHER" if outcome == "conflict" else "A-EDITED"
                )
            route.fulfill(response=response, json=payload)
            return
        writes.append(route.request.post_data_json)
        if outcome == "refused":
            route.fulfill(status=400, json={"error": "Invalid octopus_account_number"})
        elif outcome == "conflict":
            route.fulfill(status=409, json={"error": "conflict", "revision": 1})
        else:
            # An unchanged key can legitimately be absent from changed.
            route.fulfill(json={"revision": 1, "status": "live",
                                "changed": ["octopus_account_number"]})

    page.route(f"{origin}/api/config", config)
    fields = open_settings_section(page, origin, "Data sources")
    key = page.get_by_label("Octopus API key", exact=True)
    account = page.get_by_label("Octopus account number", exact=True)
    if outcome == "autofill":
        key.evaluate("(box, value) => { box.value = value; }", canary)
    else:
        key.fill(canary)
    account.fill("A-EDITED")
    pw.expect(key).to_have_value(canary)
    page.get_by_role("button", name="Save", exact=True).click()
    conflict = "Your save was stopped because settings changed elsewhere. Nothing was saved."
    saved = "Saved: Octopus account number. Replan requested (best effort)."
    message = {"refused": "Invalid octopus_account_number", "conflict": conflict}
    pw.expect(page.get_by_text(message.get(outcome, saved), exact=True)).to_be_visible()
    pw.expect(key).to_have_value("")
    pw.expect(account).to_have_value("A-EDITED")
    pw.expect(fields).to_have_js_property("disabled", False)
    if outcome == "conflict":
        pw.expect(page.get_by_role("heading", name="Review before saving")).to_be_visible()
        pw.expect(page.get_by_text("A-OTHER", exact=True)).to_be_visible()
        pw.expect(page.get_by_text("Replace key (enter it again)", exact=True)).to_be_visible()
    assert canary not in page.content()
    changes = {"octopus_account_number": "A-EDITED"}
    if outcome != "autofill":
        changes["octopus_api_key"] = canary
    assert writes == [{"expected_revision": 0, "changes": changes}]


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
@pytest.mark.parametrize("outcome", [
    "lost", "unrelated", "pending", "conflict-pending", "conflict-unavailable",
])
def test_section_save_outcome(settings_page, outcome):
    page, origin = settings_page
    writes = []

    def config(route):
        if route.request.method == "GET":
            if writes and outcome == "conflict-unavailable":
                route.fulfill(status=503)
            elif writes and outcome in {"pending", "conflict-pending", "unrelated"}:
                response = route.fetch()
                payload = response.json()
                payload["revision"] = 1
                if outcome == "unrelated":
                    payload["settings"]["target_soc_cap"] = 85
                else:
                    payload["status"] = "pending_restart"
                route.fulfill(response=response, json=payload)
            else:
                route.continue_()
            return
        writes.append(route.request.post_data_json)
        if outcome == "lost":
            route.abort()
        elif outcome.startswith("conflict"):
            route.fulfill(status=409, json={"error": "conflict", "revision": 1})
        else:
            pending = outcome == "pending"
            route.fulfill(json={"revision": 1, "status": "pending_restart" if pending else "live",
                                "changed": ["min_soc" if pending else "target_soc_cap"]})

    page.route(f"{origin}/api/config", config)
    fields = open_settings_section(page, origin, "Planning")
    edited = page.locator("#setting-min_soc")
    edited.fill("25")
    page.get_by_role("button", name="Save", exact=True).click()
    if outcome in {"lost", "unrelated"}:
        pw.expect(page.get_by_text("Save outcome unknown. Reload settings before editing again.",
                                   exact=True)).to_be_visible()
    if outcome.startswith("conflict"):
        message = "Your save was stopped because settings changed elsewhere. Nothing was saved."
        pw.expect(page.get_by_text(message, exact=True)).to_be_visible()
    if outcome in {"pending", "conflict-pending"}:
        pw.expect(page.get_by_role("heading", name="Saved, restart needed")).to_be_visible()
        running = fields.locator(".setting-field").filter(has_text="Lowest battery level")
        pw.expect(running.get_by_text("20 %", exact=True)).to_be_visible()
        assert edited.count() == 0  # Pending shows the running values, not editable controls.
    else:
        pw.expect(page.get_by_role("button", name="Reload settings")).to_be_visible()
        pw.expect(edited).to_have_value("25")
    pw.expect(fields).to_have_js_property("disabled", True)
    assert writes == [{"expected_revision": 0, "changes": {"min_soc": 25}}]


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
@pytest.mark.parametrize("masked", ["unmasked", None, {"secret": True, "set": "yes"},
                                    {"secret": True, "set": True, "extra": "unmasked"},
                                    {"secret": False, "set": True}])
def test_section_rejects_malformed_secret_in_config(settings_page, masked):
    page, origin = settings_page

    def config(route):
        response = route.fetch()
        payload = response.json()
        # Validate secrets even when they belong to a different section.
        if masked is None:
            del payload["settings"]["axle_api_key"]
        else:
            payload["settings"]["axle_api_key"] = masked
        route.fulfill(response=response, json=payload)

    page.route(f"{origin}/api/config", config)
    fields = open_settings_section(page, origin, "Planning")
    pw.expect(page.get_by_text("Settings unavailable. Reload to try again.")).to_be_visible()
    pw.expect(page.get_by_role("button", name="Reload settings")).to_be_visible()
    assert fields.count() == 0
    assert "unmasked" not in page.content()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_invalid_numeric_select_blocks_save_of_other_edits(settings_page):
    page, origin = settings_page
    writes = []
    page.on("request", lambda r: writes.append(r.url) if r.method == "POST" else None)
    open_settings_section(page, origin, "Solar and forecast")
    page.locator("#setting-latitude").fill("51")
    save = page.get_by_role("button", name="Save", exact=True)
    pw.expect(save).to_be_enabled()
    page.locator("#setting-solar_percentile").evaluate("""select => {
        select.add(new Option('Invalid', 'invalid'));
        select.value = 'invalid';
        select.dispatchEvent(new Event('change', {bubbles: true}));
    }""")
    error = page.get_by_text("Choose a valid option for Solar forecast percentile.")
    pw.expect(error).to_be_visible()
    pw.expect(save).to_be_disabled()
    page.locator("#settings-form").evaluate("form => form.requestSubmit()")
    assert not writes


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_section_polls_for_pending_restart_without_rebasing_and_stops_on_unmount(settings_page):
    page, origin = settings_page
    status = "live"
    reads = []
    writes = []
    mounted_reads = [10**6]  # set after mount: every later read changes the payload

    def config(route):
        if route.request.method == "POST":
            writes.append(route.request.post_data_json)
            route.abort()
            return
        reads.append(status)
        response = route.fetch()
        payload = response.json()
        changed = len(reads) > mounted_reads[0]
        payload.update(revision=1 if changed else 0, status=status)
        payload["settings"]["target_soc_cap"] = 85 if changed and status == "live" else 90
        route.fulfill(response=response, json=payload)

    config_url = f"{origin}/api/config"
    page.route(config_url, config)
    page.clock.install(time=FIXED_TIME)
    fields = open_settings_section(page, origin, "Planning")
    page.wait_for_load_state("networkidle")
    pw.expect(fields).to_have_js_property("disabled", False)
    mounted_reads[0] = len(reads)
    edited = page.locator("#setting-min_soc")
    edited.fill("25")
    with page.expect_response(config_url):
        page.clock.fast_forward(10000)
    page.wait_for_load_state("networkidle")
    pw.expect(edited).to_have_value("25")
    pw.expect(page.locator("#setting-target_soc_cap")).to_have_value("90")
    pw.expect(fields).to_have_js_property("disabled", False)

    page.get_by_role("button", name="Household facts").click()
    pw.expect(fields).to_have_count(0)
    read_count = len(reads)
    page.clock.fast_forward(20000)
    page.wait_for_load_state("networkidle")
    assert len(reads) == read_count

    page.get_by_role("button", name="Planning").click()
    edited.fill("25")
    page.get_by_role("button", name="Save", exact=True).click()
    reload = page.get_by_role("button", name="Reload settings")
    pw.expect(reload).to_be_visible()
    status = "pending_restart"
    with page.expect_response(config_url):
        page.clock.fast_forward(10000)
    pw.expect(page.get_by_role("heading", name="Saved, restart needed")).to_be_visible()
    pw.expect(fields).to_have_js_property("disabled", True)
    running = fields.locator(".setting-field").filter(has_text="Lowest battery level")
    pw.expect(running.get_by_text("20 %", exact=True)).to_be_visible()

    # Only an explicit reload after the restart restores editing and reveals the kept draft.
    status = "live"
    reload.click()
    pw.expect(fields).to_have_js_property("disabled", False)
    pw.expect(edited).to_have_value("25")
    assert writes == [{"expected_revision": 1, "changes": {"min_soc": 25}}]


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
@pytest.mark.parametrize("width", [1280, 390])
def test_settings_opens_on_household_facts_without_an_extra_request(settings_page, width):
    page, origin = settings_page
    page.set_viewport_size({"width": width, "height": 844 if width == 390 else 900})
    reads = []
    page.on("request", lambda request: reads.append(urlsplit(request.url).path)
            if request.url.startswith(f"{origin}/") else None)
    page.goto(f"{origin}/#/settings", wait_until="networkidle")
    menu = page.get_by_role("group", name="All settings")
    heading = page.get_by_role("heading", name="Household facts")
    facts = menu.get_by_role("button", name="Household facts")
    pw.expect(menu).to_be_visible()
    pw.expect(facts).to_have_attribute("aria-current", "page")
    if width == 1280:
        # Household facts is open from the start; its facts load once for the list.
        pw.expect(page.get_by_text("Tell the plan when your use will be different.",
                                   exact=True)).to_be_visible()
    else:
        # Below 48rem the list shows and the rendered Household facts is hidden.
        assert not heading.is_visible()
        # Nothing is open here, so no row carries the open section's mark.
        edge = "el => getComputedStyle(el).borderInlineStart"
        planning = menu.get_by_role("button", name="Planning")
        assert facts.evaluate(edge) == planning.evaluate(edge)
    assert reads.count("/api/facts") == 1
    assert reads.count("/api/api-clients") == 1

    # Resizing moves only CSS: the section never remounts and nothing is read again.
    page.set_viewport_size({"width": 390 if width == 1280 else 1280,
                            "height": 844 if width == 1280 else 900})
    if width == 1280:
        assert not heading.is_visible()
    else:
        pw.expect(heading).to_be_visible()
    assert reads.count("/api/facts") == 1
    assert reads.count("/api/config") == 1


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_choosing_household_facts_again_keeps_a_half_filled_fact(settings_page):
    page, origin = settings_page
    writes = []
    page.on("request", lambda request: writes.append(request.url)
            if request.method != "GET" else None)
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(f"{origin}/#/settings", wait_until="networkidle")
    page.get_by_role("button", name="Add a fact", exact=True).click()
    end = page.locator(".fact-form input[type=date]").last
    end.fill("2026-02-20")
    page.get_by_role("group", name="All settings").get_by_role(
        "button", name="Household facts").click()
    page.set_viewport_size({"width": 390, "height": 844})
    pw.expect(end).to_be_visible()
    pw.expect(end).to_have_value("2026-02-20")
    assert writes == []


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_settings_resize_never_remounts_the_open_section(settings_page):
    page, origin = settings_page
    reads = []
    page.on("request", lambda request: reads.append(urlsplit(request.url).path)
            if request.url.startswith(f"{origin}/") else None)
    page.set_viewport_size({"width": 1280, "height": 900})
    open_settings_section(page, origin, "Planning")
    edited = page.locator("#setting-min_soc")
    edited.fill("25")
    config_reads = reads.count("/api/config")
    for width, height in ((390, 844), (1280, 900)):
        page.set_viewport_size({"width": width, "height": height})
        pw.expect(edited).to_have_value("25")
    assert reads.count("/api/config") == config_reads


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
@pytest.mark.parametrize("zone,next_label,computed_label", [
    ("Asia/Kolkata", "21:30 today", "Computed at 16-01-2026 at 17:30"),
    ("Pacific/Kiritimati", "06:00 today", "Computed at 17-01-2026 at 02:00"),
])
def test_home_and_plan_use_config_household_timezone(
    browser: pw.Browser, preview_origin: tuple[str, str], zone: str,
    next_label: str, computed_label: str,
) -> None:
    _, origin = preview_origin
    page = browser.new_page(timezone_id=TIMEZONE, locale="en-GB", service_workers="block")

    def household_config(route: pw.Route) -> None:
        # Change only the real preview route's payload; the app still loads config normally.
        response = route.fetch()
        payload = response.json()
        payload["settings"]["timezone"] = zone
        route.fulfill(response=response, json=payload)

    try:
        page.route("**/*", lambda route: route.continue_()
                   if route.request.url.startswith(f"{origin}/") else route.abort())
        page.route(f"{origin}/api/config", household_config)
        page.clock.set_fixed_time(FIXED_TIME)
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        next_time = page.locator(".home-plan time").first
        next_time.wait_for()
        actual_next = next_time.inner_text()
        page.get_by_role("link", name="Plan").click()
        computed = page.get_by_text("Computed at", exact=False)
        computed.wait_for()
        assert (actual_next, computed.inner_text()) == (next_label, computed_label)
    finally:
        page.close()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_failed_health_read_hides_previous_authority(
    browser: pw.Browser, preview_origin: tuple[str, str],
) -> None:
    _, origin = preview_origin
    page = browser.new_page(service_workers="block")
    try:
        page.route("**/*", lambda route: (
            route.continue_() if route.request.url.startswith(f"{origin}/") else route.abort()
        ))
        page.clock.set_fixed_time(FIXED_TIME)
        page.goto(f"{origin}/#/plan")
        page.locator(".chart-frame svg").first.wait_for()
        header = page.get_by_role("banner")
        assert header.locator(".header-bar strong").inner_text() == "Observe"

        health = f"{origin}/api/health"
        page.route(health, lambda route: route.fulfill(status=503, json={"error": "unavailable"}))
        page.get_by_role("link", name="Settings").click()
        notices = page.locator(".notices")
        refresh = notices.get_by_role("button", name="Refresh status")
        refresh.wait_for()
        assert "Could not load current authority" in notices.inner_text()
        assert not header.locator(".header-bar").count()
        # No old mode or fallback anywhere on the page, not only in the header.
        shown = page.locator("body").text_content()
        assert "Observe" not in shown and "Fallback" not in shown
        assert not page.locator("main").text_content().strip()
        assert page.locator("main > *").count() == 0
        assert_no_dumps(page, "settings")

        page.unroute(health)
        refresh.click()
        page.get_by_role("group", name="All settings").wait_for()
        assert header.locator(".header-bar strong").inner_text() == "Observe"
        assert not refresh.count()
    finally:
        page.close()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
@pytest.mark.parametrize("width,scheme", [(390, "light"), (1280, "dark")])
def test_api_clients_show_token_once_and_confirm_revoke(settings_page, width, scheme):
    page, origin = settings_page
    page.set_viewport_size({"width": width, "height": 850})
    page.emulate_media(color_scheme=scheme)
    # A synthetic response, never a credential from the store.
    token = "a" * 22 + "." + "b" * 43
    errors = []
    writes = []
    reads = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.add_init_script('''
        Object.defineProperty(navigator, "clipboard", {value: {
            writeText: () => Promise.reject(new Error("clipboard denied"))
        }});
    ''')

    def route_clients(route):
        request = route.request
        if request.method == "GET":
            reads.append(request.url)
            response = route.fetch()
            data = response.json()
            if writes:
                data["clients"].append({
                    "name": "jarvis-test", "level": "read", "last_authenticated_at": None,
                    "created_at": "2026-01-23T08:15:00+00:00",
                    "revoked_at": "2026-01-23T09:15:00+00:00" if len(writes) == 2 else None,
                })
            route.fulfill(response=response, json=data)
        else:
            writes.append((request.url, request.post_data_json,
                           request.headers.get("x-ha-spark-request")))
            reply = {"revoked": "jarvis-test"} if request.url.endswith("/revoke") else {
                "name": "jarvis-test", "token": token,
            }
            route.fulfill(json=reply, headers={"Cache-Control": "no-store"})

    path = f"{origin}/api/api-clients"
    page.route(path, route_clients)
    page.route(f"{path}/revoke", route_clients)
    open_settings_section(page, origin, "API clients 2 clients, 1 revoked")
    new_client = page.get_by_role("button", name="New client")
    info = page.get_by_text("A token won't work until the published API is on.", exact=False)
    pw.expect(info).to_contain_text("map port 8098")
    assert info.evaluate("el => el.nextElementSibling.textContent") == "New client"
    pw.expect(page.get_by_text("Last used never", exact=False)).to_be_visible()
    revoked = page.get_by_role("listitem").filter(has_text="weekly-report")
    pw.expect(revoked).to_contain_text("Revoked")
    pw.expect(revoked.get_by_role("button", name="Revoke")).to_have_count(0)
    new_client.click()
    form = page.get_by_role("dialog", name="New API client")
    field = form.get_by_label("Name", exact=True)
    field.fill("Jarvis!")
    assert not field.evaluate("el => el.checkValidity()")
    field.fill("jarvis-test")
    form.get_by_role("button", name="Create and show token").click()
    popup = page.get_by_role("dialog", name="Save this token now")
    pw.expect(popup.locator("code")).to_have_text(token)
    assert popup.evaluate("el => el.scrollWidth <= el.clientWidth")
    popup.get_by_role("button", name="Copy token").click()
    pw.expect(popup.get_by_role("status")).to_have_text(
        "Copy failed. Select the token and copy it."
    )
    close = popup.get_by_role("button", name="Close")
    pw.expect(close).to_be_disabled()
    page.keyboard.press("Escape")
    page.keyboard.press("Escape")
    pw.expect(popup).to_be_visible()
    pw.expect(close).to_be_disabled()
    assert len(reads) == 1
    popup.get_by_role("checkbox", name="I have saved the token").check()
    pw.expect(close).to_be_enabled()
    close.click()
    row = page.get_by_role("listitem").filter(has_text="jarvis-test")
    pw.expect(row).to_be_visible()
    assert token not in page.content()
    row.get_by_role("button", name="Revoke").click()
    confirm = page.get_by_role("dialog", name="Revoke jarvis-test?")
    pw.expect(confirm).to_contain_text("stop working at once")
    assert len(writes) == 1
    confirm.get_by_role("button", name="Cancel").click()
    pw.expect(confirm).to_have_count(0)
    row.get_by_role("button", name="Revoke").click()
    confirm.get_by_role("button", name="Confirm revoke").click()
    pw.expect(row).to_contain_text("Revoked")
    pw.expect(row.get_by_role("button", name="Revoke")).to_have_count(0)
    pw.expect(page.get_by_text("jarvis-test revoked.", exact=True)).to_be_visible()
    assert token not in page.content()
    assert writes == [
        (path, {"name": "jarvis-test"}, "api_clients"),
        (f"{path}/revoke", {"name": "jarvis-test"}, "api_clients"),
    ]
    assert len(reads) == 3
    assert not errors


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_api_client_create_locks_browser_back_until_token_is_acknowledged(settings_page):
    page, origin = settings_page
    posts = []
    token = "a" * 22 + "." + "b" * 43  # Synthetic; not a store credential.

    def hold_create(route):
        if route.request.method == "POST":
            posts.append(route)
        else:
            route.continue_()

    page.route(f"{origin}/api/api-clients", hold_create)
    home = f"{origin}/#/home"
    settings = f"{origin}/#/settings"
    page.goto(home)
    page.get_by_role("link", name="Settings").click()
    page.get_by_role("button", name="API clients").click()
    page.get_by_role("button", name="New client").click()
    form = page.get_by_role("dialog", name="New API client")
    form.get_by_label("Name", exact=True).fill("study-assistant")
    with page.expect_request(lambda request: request.method == "POST"):
        form.get_by_role("button", name="Create and show token").click()
    pw.expect(form.get_by_role("status")).to_have_text("Creating…")

    page.go_back()
    pw.expect(page).to_have_url(settings)
    pw.expect(form).to_be_visible()
    pw.expect(form.get_by_role("status")).to_have_text("Creating…")
    assert len(posts) == 1
    posts[0].fulfill(json={"name": "study-assistant", "token": token})

    popup = page.get_by_role("dialog", name="Save this token now")
    pw.expect(popup.locator("code")).to_have_text(token)
    saved = popup.get_by_role("checkbox", name="I have saved the token")
    pw.expect(saved).not_to_be_checked()
    page.go_back()
    pw.expect(page).to_have_url(settings)
    pw.expect(popup).to_be_visible()
    pw.expect(popup.locator("code")).to_have_text(token)
    pw.expect(saved).not_to_be_checked()

    saved.check()
    page.go_back()
    pw.expect(page).to_have_url(home)
    pw.expect(page.get_by_role("heading", name="Home", exact=True)).to_be_visible()
    pw.expect(popup).to_have_count(0)
    assert token not in page.content()
    assert [post.request.post_data_json for post in posts] == [{"name": "study-assistant"}]


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_settings_resize_keeps_an_unsaved_client_token_and_locks_back(settings_page):
    page, origin = settings_page
    page.set_viewport_size({"width": 1280, "height": 900})
    token = "a" * 22 + "." + "b" * 43  # Synthetic; not a store credential.
    posts = []
    reads = []

    def hold_create(route):
        if route.request.method == "POST":
            posts.append(route)
        else:
            reads.append(route.request.url)
            route.continue_()

    page.route(f"{origin}/api/api-clients", hold_create)
    page.goto(f"{origin}/#/settings", wait_until="networkidle")
    page.get_by_role("button", name="API clients").click()
    back = page.get_by_role("button", name="‹ All settings")
    menu = page.get_by_role("group", name="All settings")
    page.get_by_role("button", name="New client").click()
    form = page.get_by_role("dialog", name="New API client")
    form.get_by_label("Name", exact=True).fill("study-assistant")
    with page.expect_request(lambda request: request.method == "POST"):
        form.get_by_role("button", name="Create and show token").click()

    # The list stays locked while the request runs; resizing sends nothing more.
    pw.expect(menu.get_by_role("button", name="Household facts")).to_be_disabled()
    for width, height in ((390, 844), (1280, 900)):
        page.set_viewport_size({"width": width, "height": height})
        pw.expect(form.get_by_role("status")).to_have_text("Creating…")
    page.set_viewport_size({"width": 390, "height": 844})
    pw.expect(back).to_be_visible()
    pw.expect(back).to_be_disabled()
    posts[0].fulfill(json={"name": "study-assistant", "token": token})

    # An unsaved token keeps the list and Back locked, at any width.
    popup = page.get_by_role("dialog", name="Save this token now")
    pw.expect(popup.locator("code")).to_have_text(token)
    page.set_viewport_size({"width": 1280, "height": 900})
    for title in ("Household facts", "Planning", "Meter history"):
        pw.expect(menu.get_by_role("button", name=title)).to_be_disabled()
    page.set_viewport_size({"width": 390, "height": 844})
    pw.expect(popup.locator("code")).to_have_text(token)
    pw.expect(back).to_be_disabled()
    assert len(posts) == 1
    assert len(reads) == 1

    saved = popup.get_by_role("checkbox", name="I have saved the token")
    box, line = saved.bounding_box(), saved.locator("..").bounding_box()
    assert line["height"] < 2 * box["height"], "the tick box stands beside its words"
    saved.check()
    pw.expect(back).to_be_enabled()
    saved.uncheck()
    pw.expect(back).to_be_disabled()
    saved.check()
    popup.get_by_role("button", name="Close").click()
    page.set_viewport_size({"width": 1280, "height": 900})
    row = page.get_by_role("listitem").filter(has_text="study-assistant")
    pw.expect(row).to_be_visible()
    assert token not in page.content()
    assert len(posts) == 1
    assert len(reads) == 2


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
@pytest.mark.parametrize(
    "outcome", ["invalid", "duplicate", "refused", "lost", 408, 504, "deadline"],
)
def test_api_client_create_errors_are_not_retried(settings_page, outcome):
    page, origin = settings_page
    reads = []
    writes = []

    def create(route):
        if route.request.method == "GET":
            reads.append(route.request.url)
            route.continue_()
            return
        writes.append(route.request.post_data_json)
        if outcome == "invalid":
            route.fulfill(status=400, json={"error": "invalid client name"})
        elif outcome == "duplicate":
            route.fulfill(status=409, body="Conflict")
        elif outcome == "refused":
            route.fulfill(status=403, body="Forbidden")
        elif outcome in (408, 504):
            route.fulfill(status=outcome, body="Timeout")
        elif outcome != "deadline":
            route.abort()
        # Leave the deadline case pending; only the browser's abort can settle it.

    if outcome == "deadline":
        page.clock.install()
    page.route(f"{origin}/api/api-clients", create)
    open_settings_section(page, origin, "API clients")
    new = page.get_by_role("button", name="New client")
    new.click()
    form = page.get_by_role("dialog", name="New API client")
    field = form.get_by_label("Name", exact=True)
    field.fill("study-assistant")
    with page.expect_request(lambda request: request.method == "POST"):
        form.get_by_role("button", name="Create and show token").click()
    if outcome == "deadline":
        pw.expect(form.get_by_role("status")).to_have_text("Creating…")
        page.clock.fast_forward(16000)  # Advance past the native 15-second deadline.
    if outcome in {"invalid", "duplicate"}:
        pw.expect(form.get_by_role("alert")).to_have_text(
            "That name is already used." if outcome == "duplicate" else "Check the client name."
        )
        pw.expect(field).to_have_value("study-assistant")
        pw.expect(field).to_have_attribute("aria-invalid", "true")
        assert len(reads) == 1
    else:
        alert = page.get_by_role("alert")
        if outcome == "refused":
            pw.expect(alert).to_have_text("API client change refused.")
        else:
            timeout = "The request timed out. " if outcome in {408, 504, "deadline"} else ""
            pw.expect(alert).to_have_text(
                f"{timeout}Outcome unknown. If study-assistant now appears in the list, "
                "revoke it and create a client with a new name."
            )
        pw.expect(new).to_be_enabled()
        assert len(reads) == 2
    assert writes == [{"name": "study-assistant"}]


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_meter_pull_runs_and_polls_until_failed(settings_page, width):
    page, origin = settings_page
    page.set_viewport_size({"width": width, "height": 844 if width == 390 else 900})
    page.clock.install()
    writes = []
    reads = []
    history = {
        "configured": True, "running": False, "outcome": "ok", "interrupted": False,
        "first_start": "2026-01-06T00:00:00+00:00", "latest_start": "2026-01-14T23:30:00+00:00",
        "last_attempt": "2026-01-15T09:30:00+00:00", "last_success": "2026-01-15T09:30:00+00:00",
        "last_press": None,
    }

    def read(route):
        reads.append(route.request.url)
        route.fulfill(json=history)

    def pull(route):
        request = route.request
        writes.append((
            request.method, request.headers["x-ha-spark-request"], request.post_data_json,
        ))
        history.update(running=True, outcome="started", last_attempt=FIXED_TIME.isoformat())
        route.fulfill(status=202, json={"status": "running"})

    page.route(f"{origin}/api/meter-history", read)
    page.route(f"{origin}/api/meter-history/pull", pull)
    open_settings_section(page, origin, "Meter history")
    card = page.locator(".meter-pull")
    pull_button = card.get_by_role("button", name="Pull now")
    pw.expect(pull_button).to_be_enabled()
    pw.expect(card.get_by_text("Stored: 06-01-2026 to 14-01-2026")).to_be_visible()
    pull_button.click()
    pw.expect(card.get_by_text("Running", exact=True)).to_be_visible()
    pw.expect(card.get_by_role("button", name="Pulling…")).to_be_disabled()
    pw.expect(card.get_by_text("You can leave this page.", exact=False)).to_be_visible()
    pw.expect(page.get_by_role("button", name="Repair data", exact=True)).to_be_visible()
    shoot(page, SHOTS / f"meter-history-running-{width}.png")

    history.update(
        running=False, outcome="request_failed",
        last_press={"at": FIXED_TIME.isoformat(), "outcome": "request_failed"},
        error="supplier-key-canary",
    )
    page.clock.fast_forward(10001)
    pw.expect(card.get_by_text("Failed", exact=True)).to_be_visible()
    pw.expect(card.get_by_text(
        "Octopus did not answer. Stored readings are unchanged.", exact=False,
    )).to_be_visible()
    pw.expect(pull_button).to_be_enabled()
    assert "supplier-key-canary" not in page.locator("main").inner_text()
    shoot(page, SHOTS / f"meter-history-failed-{width}.png")
    page.clock.fast_forward(10001)
    assert len(reads) == 3
    assert writes == [("POST", "meter_pull", {})]


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
@pytest.mark.parametrize("outcome", ["lost", "deadline", 200, 409, 503, 504])
def test_meter_pull_refusals_and_unknown_outcomes_are_never_retried(settings_page, outcome):
    page, origin = settings_page
    page.clock.install()
    writes = []
    reads = []

    def read(route):
        reads.append(route.request.url)
        route.continue_()

    def pull(route):
        writes.append(route.request.post_data_json)
        if outcome == "lost":
            route.abort()
        elif outcome != "deadline":
            route.fulfill(status=outcome, json={"error": "supplier-key-canary"})

    page.route(f"{origin}/api/meter-history", read)
    page.route(f"{origin}/api/meter-history/pull", pull)
    open_settings_section(page, origin, "Meter history")
    card = page.locator(".meter-pull")
    button = card.get_by_role("button", name="Pull now")
    with page.expect_request(lambda request: request.method == "POST"):
        button.click()
    if outcome == "deadline":
        page.clock.fast_forward(16000)
    if outcome == 409:
        pw.expect(card.get_by_text("A pull is already running")).to_be_visible()
        pw.expect(button).to_be_enabled()
        assert len(reads) == 2
    else:
        expected = "Meter history unavailable" if outcome == 503 else (
            ("The request timed out. " if outcome in {504, "deadline"} else "")
            + "Outcome unknown, reload before trying again"
        )
        pw.expect(card.get_by_text(expected, exact=True)).to_be_visible()
        pw.expect(button).to_be_disabled()
        assert len(reads) == 1
        if outcome != 503:
            page.get_by_role("button", name="Household facts").click()
            page.get_by_role("button", name="Meter history").click()
            pw.expect(card.get_by_text(expected, exact=True)).to_be_visible()
            pw.expect(button).to_be_disabled()
    page.clock.fast_forward(20000)
    assert "supplier-key-canary" not in page.locator("main").inner_text()
    assert writes == [{}]


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_meter_history_shows_cooldown_after_interruption(settings_page):
    page, origin = settings_page
    page.route(f"{origin}/api/meter-history", lambda route: route.fulfill(json={
        "configured": True, "running": False, "outcome": "started", "interrupted": True,
        "last_attempt": "2026-01-16T11:59:40+00:00",
        "last_press": {"at": FIXED_TIME.isoformat(), "outcome": "not_due"},
    }))
    open_settings_section(page, origin, "Meter history")
    card = page.locator(".meter-pull")
    pw.expect(card.get_by_text("Interrupted", exact=True)).to_be_visible()
    pw.expect(card.get_by_text("Pulled less than a minute ago.", exact=False)).to_be_visible()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_unreadable_meter_history_is_not_shown_as_empty(settings_page):
    page, origin = settings_page
    page.route(f"{origin}/api/meter-history", lambda route: route.fulfill(status=503))
    open_settings_section(page, origin, "Meter history")
    card = page.locator(".meter-pull")
    pw.expect(card.get_by_text("Meter history unavailable", exact=True)).to_be_visible()
    pw.expect(card.get_by_text("No readings stored yet")).to_have_count(0)
    pw.expect(card.get_by_role("button", name="Pull now")).to_be_disabled()
