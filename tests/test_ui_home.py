"""Home screen rendering against the offline scenarios (pytest -m ui, #854)."""

from __future__ import annotations

import socket
import time
from collections.abc import Iterator
from threading import Thread

import pytest

from tests.test_ui_guard import assert_no_dumps, shoot
from tests.test_ui_preview import fixture_payload
from tests.ui_preview import FIXED_TIME, HOST, TIMEZONE, preview_server

pytestmark = pytest.mark.ui
pw = pytest.importorskip("playwright.sync_api")

from tests.test_ui_render import SHOTS  # noqa: E402

MASKED = "SoC is not trusted, so the plan's figures are hidden."
NOTHING_APPLIED = "The last plan is shown, but nothing is being applied right now."
MISSING_SENSOR_NAMES = {
    "home-missing-one": "Solar",
    "home-missing-several": "Grid import, Solar and Vehicle-to-load",
}
SAVINGS_SCENARIOS = (
    "savings-partial", "savings-negative", "savings-new", "savings-unavailable",
    *MISSING_SENSOR_NAMES,
)
HOME_SCENARIOS = (
    "base", "native", "home-packs", "home-packs-recovering", "home-unreachable",
    "home-untrusted", "home-fallback", "home-unknown", "home-noplan", "home-nolater",
    *SAVINGS_SCENARIOS,
)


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


@pytest.fixture(scope="module", params=HOME_SCENARIOS)
def preview_origin(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory, browser: pw.Browser,
) -> Iterator[tuple[str, str]]:
    scenario: str = request.param
    directory = tmp_path_factory.mktemp(f"ui-home-{scenario}")
    server = preview_server(directory, scenario, 0)
    with socket.socket() as listener:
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


def open_home(browser: pw.Browser, origin: str, width: int) -> pw.Page:
    context = browser.new_context(
        viewport={"width": width, "height": 844 if width == 390 else 900},
        device_scale_factor=2 if width == 390 else 1,
        timezone_id=TIMEZONE, locale="en-GB", service_workers="block",
    )
    page = context.new_page()
    page.clock.set_fixed_time(FIXED_TIME)
    page.goto(f"{origin}/#/home", wait_until="networkidle")
    page.get_by_role("heading", name="Home", exact=True).wait_for()
    # The update line renders only once the status payload has landed.
    page.locator(".home-update").wait_for()
    return page


@pytest.mark.parametrize("width", [390, 1280])
def test_home_renders_each_scenario(
    browser: pw.Browser, preview_origin: tuple[str, str], width: int,
) -> None:
    scenario, origin = preview_origin
    page = open_home(browser, origin, width)
    try:
        main = page.locator("main")
        ledger = page.locator(".home-plan")
        # The charge has its own place at the top; the site rows stay together below.
        charge = page.get_by_role("region", name="Battery charge").inner_text()
        soc = page.locator(".home-site").inner_text()
        assert_no_dumps(page, "home")
        # The Refresh button shows on a healthy Home.
        assert page.get_by_role("button", name="Refresh", exact=True).is_visible()
        # Unknown authority or a link out of touch greys the plan rows (#854).
        greyed = scenario in ("home-unreachable", "home-unknown")
        assert page.locator(".home-plan.is-greyed").count() == (1 if greyed else 0)
        if scenario == "base":
            assert NOTHING_APPLIED not in main.inner_text()
            rows = ledger.inner_text()
            assert "Now\nNothing to charge, export or hold right now." in rows
            assert "Battery held for a smart-charge dispatch until 17:30." in rows
            assert "16:00 today" in rows
            assert "17:30 today" in rows
            assert "30%" in charge and "Trusted; checked 20 s ago." in charge
            assert "Minimum SoC 20%" in charge and "Target 33%" in charge
            assert "Integration link" not in soc and "Devices" not in soc
        elif scenario == "native":
            assert NOTHING_APPLIED not in main.inner_text()
            assert "Connected" in soc and "Last snapshot 12 s old." in soc
            assert "30%" in charge and "Trusted; checked 12 s ago." in charge
        elif scenario == "home-packs":
            assert NOTHING_APPLIED not in main.inner_text()
            # The charge keeps the bank measurement; the pack rows are per pack.
            assert "30%" in charge and "Trusted; checked 12 s ago." in charge
            assert "Planning uses the inverter." in soc
            assert "pack_a — Trusted: 31%, 3 A, cells 3.2–3.3 V." in soc
            assert ("pack_b — Untrusted: the pack's report is stale, "
                    "last report 1 min ago.") in soc
            # Pack reason codes never render raw.
            assert "report_time_future" not in soc and "no_reading" not in soc
            # One cell safety row per bank; only the stop warns, directly under the charge.
            stopped = page.locator(".home-hero + .home-cells").inner_text()
            assert "Cell safety (bank)" in stopped
            assert ("Charging stopped until 05:35: a cell in pack pack_a reached 3.66 V."
                    in stopped)
            unmapped = page.locator(".home-day + .home-cells").inner_text()
            assert "Cell safety (bank_b)" in unmapped
            assert "No cell safety check: no cell voltages mapped." in unmapped
            warnings = page.locator(".home-row-warn").all_inner_texts()
            assert any("Cell safety (bank)" in row for row in warnings)
            assert not any("Cell safety (bank_b)" in row for row in warnings)
        elif scenario == "home-packs-recovering":
            assert NOTHING_APPLIED not in main.inner_text()
            # A recovering bank never says planning uses a source; it waits.
            assert "Planning uses" not in soc
            assert "Recovering — planning waits for the SoC to stay trusted." in soc
            assert ("pack_a — Trusted: 31%, 3 A, cells 3.2–3.3 V." in soc
                    and "pack_b — Untrusted: the pack's report is stale" in soc)
            cells = page.locator(".home-day + .home-cells").inner_text()
            assert "Cell safety" in cells and "Watching the battery cells." in cells
            assert not page.locator(".home-row-warn").filter(
                has_text="Cell safety").count()
        elif scenario == "home-unreachable":
            assert NOTHING_APPLIED in main.inner_text()
            assert main.inner_text().count(MASKED) == 1
            assert "Not trusted — SoC sensor unavailable." in charge
            assert not page.locator(".home-cells").count()
            assert "Unreachable" in soc and "Last snapshot 2 min old." in soc
            assert "inverter_a is read-only: gateway caching is on." in soc
            assert "caching_on" not in soc
            assert "Unknown" in page.locator(".header-bar").inner_text()
        elif scenario == "home-untrusted":
            assert NOTHING_APPLIED not in main.inner_text()
            assert main.inner_text().count(MASKED) == 1
            assert "Now and next" in ledger.inner_text()
            assert "Not trusted — SoC report is stale." in charge
        elif scenario == "home-fallback":
            assert NOTHING_APPLIED not in main.inner_text()
            assert "Fallback charging is active: SoC reading not trusted." in ledger.inner_text()
            assert main.inner_text().count(MASKED) == 1
            assert "Not trusted — SoC report is stale." in charge
        elif scenario == "home-unknown":
            assert NOTHING_APPLIED in main.inner_text()
            rows = ledger.inner_text()
            assert "Now\nNothing to charge, export or hold right now." in rows
            assert "Charging 3.5 kWh to reach 33% by 05:30." in rows
            assert MASKED not in main.inner_text()
            assert "64%" in charge and "Trusted; checked 20 s ago." in charge
        elif scenario == "home-noplan":
            rows = ledger.inner_text()
            assert "No plan yet." in rows and "The next plan will appear here." in rows
            assert "58%" in charge and "Trusted; checked 21 s ago." in charge
            assert "Minimum SoC 20%" in charge and "Target" not in charge
            assert "Later" not in rows and not page.locator(".chart-card").count()
        elif scenario == "home-nolater":
            rows = ledger.inner_text()
            assert "Next" in rows and "Later" not in rows
        # An untrusted reading leaves no figure anywhere, the drawing included (#1081).
        if scenario in ("home-untrusted", "home-fallback", "home-unreachable"):
            status = page.locator(".home-status")
            assert "%" not in status.text_content()
            assert not status.locator(".home-ring, .home-ring-arc, .home-ring-target").count()
            hero = page.locator(".home-hero")
            assert not hero.locator("svg").count()
            assert "%" not in hero.evaluate("el => el.outerHTML")
            assert_nothing_of_the_charge(page)
        page.wait_for_load_state("networkidle")
    finally:
        page.close()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_unknown_hash_lands_on_home(
    browser: pw.Browser, preview_origin: tuple[str, str],
) -> None:
    _, origin = preview_origin
    # A fresh load with an unknown hash is replaced with the Home route.
    page = browser.new_context(
        viewport={"width": 390, "height": 844}, timezone_id=TIMEZONE, locale="en-GB",
        service_workers="block",
    ).new_page()
    try:
        page.goto(f"{origin}/#/not-a-screen", wait_until="networkidle")
        page.get_by_role("heading", name="Home", exact=True).wait_for()
        assert page.url.endswith("#/home")
        nav = page.get_by_role("navigation", name="Main navigation")
        assert nav.get_by_role("link", name="Home").get_attribute("aria-current") == "page"
        # Home is first in the navigation.
        assert nav.get_by_role("link").first.get_attribute("href") == "#/home"
    finally:
        page.close()
        page.context.close()

    # A hash switch after mount renders Home without a reload, as today.
    page = open_home(browser, origin, 390)
    try:
        page.goto(f"{origin}/#/not-a-screen", wait_until="networkidle")
        page.get_by_role("heading", name="Home", exact=True).wait_for()
    finally:
        page.close()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_savings_fetches_on_mount_and_refresh_but_not_on_status_timer(
    browser: pw.Browser, preview_origin: tuple[str, str],
) -> None:
    _, origin = preview_origin
    context = browser.new_context(timezone_id=TIMEZONE, locale="en-GB", service_workers="block")
    page = context.new_page()
    savings_requests = []
    savings_url = f"{origin}/api/savings"
    page.on("request", lambda request: savings_requests.append(request) if
            request.url == savings_url else None)
    try:
        page.clock.install(time=FIXED_TIME)
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        page.get_by_role("table", name="Battery savings by period").wait_for()
        assert len(savings_requests) == 1
        with page.expect_response(f"{origin}/api/status"), page.expect_response(
            f"{origin}/api/health"
        ):
            page.clock.fast_forward(61_000)
        page.wait_for_load_state("networkidle")
        assert len(savings_requests) == 1
        with (
            page.expect_response(f"{origin}/api/status"),
            page.expect_response(f"{origin}/api/health"),
            page.expect_response(savings_url),
        ):
            page.get_by_role("button", name="Refresh", exact=True).click()
        page.wait_for_load_state("networkidle")
        assert len(savings_requests) == 2
    finally:
        context.close()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_failed_status_read_shows_a_fixed_line_not_the_last_payload(
    browser: pw.Browser, preview_origin: tuple[str, str],
) -> None:
    _, origin = preview_origin
    page = open_home(browser, origin, 390)
    try:
        main = page.locator("main")
        assert "Nothing to charge, export or hold right now." in main.inner_text()
        status = f"{origin}/api/status"
        page.route(status, lambda route: route.fulfill(status=503, json={"error": "unavailable"}))
        page.get_by_role("button", name="Refresh", exact=True).click()
        page.get_by_text("Status unavailable. Reload to try again.").wait_for()
        assert "Nothing to charge, export or hold right now." not in main.inner_text()

        page.unroute(status)
        page.get_by_role("button", name="Refresh", exact=True).click()
        page.get_by_text("Nothing to charge, export or hold right now.").first.wait_for()
    finally:
        page.close()


@pytest.mark.parametrize("preview_origin", ["base", "native", "home-unreachable",
                                            *SAVINGS_SCENARIOS], indirect=True)
@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_savings_table_and_layout(browser, preview_origin, width):
    scenario, origin = preview_origin
    page = open_home(browser, origin, width)
    try:
        savings = page.get_by_role("region", name="Battery savings")
        status_box = page.locator(".home-status").bounding_box()
        savings_box = savings.bounding_box()
        assert status_box is not None and savings_box is not None
        if width > 1024:
            assert status_box["x"] + status_box["width"] < savings_box["x"]
            assert status_box["y"] == savings_box["y"]
        else:
            assert status_box["x"] == savings_box["x"]
            assert status_box["y"] + status_box["height"] < savings_box["y"]
        text = savings.inner_text()
        assert "money saved" not in text.lower() and "ha-spark savings" not in text.lower()
        if scenario == "savings-unavailable":
            assert text.split() == "Battery savings Battery savings unavailable.".split()
            return
        table = savings.get_by_role("table", name="Battery savings by period")
        assert table.get_by_role("rowheader").all_inner_texts() == [
            "This week", "This month", "Since the ledger began",
        ]
        assert "Battery savings credit the battery and ha-spark together." in text
        assert "This week: No Axle earnings." in text
        assert text.count("Partly counted in Battery savings; never added to them.") == 1
        assert "not install day." in text
        missing_line = savings.locator("table + .home-savings-note")
        if scenario in MISSING_SENSOR_NAMES:
            assert missing_line.is_visible()
            assert missing_line.inner_text().strip() == (
                f"{MISSING_SENSOR_NAMES[scenario]} recorded nothing all day, "
                "so Battery savings may be incomplete."
            )
            home_text = page.locator("main").inner_text()
            assert "sensor." not in home_text
            assert "derive_" not in home_text and "v2l_power_entity" not in home_text
        else:
            assert "recorded nothing all day" not in text
        if scenario == "savings-partial":
            assert "62.5% covered" in text
            assert "This month: Axle earnings unavailable." in text
            assert "This month: value unavailable." in text
            assert "£0.00" not in text
        elif scenario == "savings-negative":
            assert "-£2.20" in text
        elif scenario == "savings-new":
            assert "from 14-01-2026" in text
            assert table.locator(".home-coverage").all_inner_texts() == [
                "39.4% covered", "11.4% covered", "100% covered",
            ]
        else:
            assert "Including £2.89 estimated Axle earnings." in text
            assert "from 14-03-2025" in text
    finally:
        page.context.close()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_failed_savings_read_leaves_status_working(browser, preview_origin):
    _, origin = preview_origin
    page = open_home(browser, origin, 390)
    try:
        url = f"{origin}/api/savings"
        page.route(url, lambda route: route.fulfill(status=500, json={"error": "unavailable"}))
        page.get_by_role("button", name="Refresh", exact=True).click()
        page.get_by_text("Battery savings unavailable.", exact=True).wait_for()
        assert "£0.00" not in page.get_by_role("region", name="Battery savings").inner_text()
        assert "Nothing to charge, export or hold right now." in page.locator(
            ".home-status"
        ).inner_text()
        assert_no_dumps(page, "home")

        # Refresh shows loading, not the old failure, until the reply (#1081).
        held = []
        page.unroute(url)
        page.route(url, lambda route: held.append(route))
        page.get_by_role("button", name="Refresh", exact=True).click()
        page.get_by_text("Loading Battery savings…").wait_for()
        assert not page.get_by_text("Battery savings unavailable.", exact=True).count()
        take(page, held).continue_()
        page.get_by_text("£4.38").wait_for()
    finally:
        page.context.close()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
def test_empty_ledger_does_not_display_null_money_as_zero(browser, preview_origin):
    _, origin = preview_origin
    page = open_home(browser, origin, 390)
    try:
        url = f"{origin}/api/savings"
        empty = {"battery_savings": None, "free_session_value": None}
        payload = {"ledger": "ok", "ranges": [
            dict(empty, range="week", coverage_pct=0.0, axle_earnings=0.0),
            dict(empty, range="month", coverage_pct=0.0, axle_earnings=0.0),
            dict(empty, range="all", coverage_pct=None, axle_earnings=None, start=None),
        ]}
        page.route(url, lambda route: route.fulfill(json=payload))
        page.get_by_role("button", name="Refresh", exact=True).click()
        savings = page.get_by_role("region", name="Battery savings")
        savings.get_by_text("Coverage unavailable", exact=True).wait_for()
        assert savings.locator(".home-money").all_inner_texts() == ["unavailable"] * 3
        assert "Free sessions: value unavailable." in savings.inner_text()
        assert "£0.00" not in savings.inner_text()
    finally:
        page.context.close()


def route_status(page, change) -> None:
    """Serve the base status with `change` applied; the plan it names stays the fixture's."""
    status = fixture_payload("base", "status")
    change(status)
    page.route("**/api/status", lambda route: route.fulfill(json=status))


def new_page(browser, width: int = 1280):
    context = browser.new_context(
        viewport={"width": width, "height": 900}, timezone_id=TIMEZONE, locale="en-GB",
        service_workers="block",
    )
    page = context.new_page()
    page.clock.set_fixed_time(FIXED_TIME)
    return page


def take(page, held):
    """The request a route is holding; it can arrive a little after the page shows loading."""
    for _ in range(100):
        if held:
            return held.pop()
        page.wait_for_timeout(50)
    pytest.fail("the request never came")


BASE = pytest.mark.parametrize("preview_origin", ["base"], indirect=True)


@BASE
@pytest.mark.parametrize("width", [390, 1280])
@pytest.mark.parametrize("state", ["fallback", "not-applied"])
def test_a_plan_that_is_not_running_says_so(browser, preview_origin, state, width):
    _, origin = preview_origin

    def change(status):
        if state == "fallback":
            status["plan"]["fallback"] = {"causes": ["addon_liveness"]}
        else:
            status["plan"]["applied"] = False

    page = new_page(browser, width)
    try:
        route_status(page, change)
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        page.locator(".home-update").wait_for()
        rows = page.locator(".home-plan").inner_text()
        assert "16:00 today" in rows and "17:30 today" in rows
        if state == "fallback":
            assert rows.index("Fallback charging is active") < rows.index("Nothing to charge")
            assert page.locator(".home-plan .home-chip").inner_text().lower() == "paused"
        else:
            assert page.get_by_text(NOTHING_APPLIED).is_visible()
            assert page.locator(".home-plan.is-greyed").count() == 1
        # The charge is trusted; the target belongs to a plan that isn't running.
        assert page.locator(".home-ring-arc").count() == 1
        assert not page.locator(".home-ring-target").count()
        assert "Target" not in page.locator(".home-hero").inner_text()
        word = page.locator(".home-charts-state")
        pw.expect(word).to_have_text("Paused" if state == "fallback" else "Not applied")
        # Every block and the forecast have the muted colour.
        colours = page.locator(".home-charts").evaluate("""el => {
            const probe = document.createElement("i");
            probe.style.color = "var(--muted)";
            document.body.append(probe);
            const muted = getComputedStyle(probe).color;
            probe.remove();
            return [muted, ...[...el.querySelectorAll(".action")].map(mark =>
                getComputedStyle(mark).fill), getComputedStyle(
                el.querySelector(".soc-forecast")).stroke];
        }""")
        assert len(colours) == 4 and len(set(colours)) == 1
        shoot(page, SHOTS / "states" / f"home-{state}-{width}.png")
    finally:
        page.context.close()


@BASE
def test_ring_draws_the_charge_and_both_marks(browser, preview_origin):
    _, origin = preview_origin
    page = open_home(browser, origin, 390)
    try:
        ring = page.locator(".home-ring")
        assert ring.locator(".home-ring-arc").get_attribute("stroke-dasharray") == "30 100"
        assert ring.locator(".home-ring-min").get_attribute("transform") == "rotate(72 60 60)"
        turn = ring.locator(".home-ring-target").get_attribute("transform")
        assert float(turn[len("rotate("):].split()[0]) == pytest.approx(33 * 3.6)
    finally:
        page.context.close()


@BASE
def test_slow_refresh_after_a_failed_read_shows_loading(browser, preview_origin):
    _, origin = preview_origin
    page = open_home(browser, origin, 390)
    try:
        main = page.locator("main")
        assert "30%" in main.inner_text() and "£4.38" in main.inner_text()
        page.route("**/api/status", lambda route: route.fulfill(status=503))
        page.get_by_role("button", name="Refresh", exact=True).click()
        page.get_by_text("Status unavailable. Reload to try again.").wait_for()
        for width in (390, 1280):
            page.set_viewport_size({"width": width, "height": 900})
            shoot(page, SHOTS / "states" / f"home-status-failed-{width}.png")

        held, held_savings = [], []
        page.unroute("**/api/status")
        page.route("**/api/status", lambda route: held.append(route))
        page.route("**/api/savings", lambda route: held_savings.append(route))
        page.get_by_role("button", name="Refresh", exact=True).click()
        pw.expect(main).to_have_text("HomeLoading status…")
        page.wait_for_timeout(100)
        take(page, held).continue_()
        page.locator(".home-update").wait_for()
        # Old savings don't come back either while theirs are still on the way.
        assert "Loading Battery savings…" in main.inner_text()
        assert "£4.38" not in main.inner_text()
        take(page, held_savings).continue_()
        page.get_by_text("£4.38").wait_for()
    finally:
        page.context.close()


@BASE
def test_a_late_reply_never_replaces_a_later_failure(browser, preview_origin):
    _, origin = preview_origin
    page = new_page(browser, 390)
    try:
        page.clock.install(time=FIXED_TIME)
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        page.locator(".home-update").wait_for()
        held = []
        page.route("**/api/status", lambda route: route.fulfill(status=503) if held
                   else held.append(route))
        with page.expect_request("**/api/status"):
            page.clock.fast_forward(60_000)
        page.clock.fast_forward(60_000)
        failed = page.get_by_text("Status unavailable. Reload to try again.")
        failed.wait_for()
        take(page, held).fulfill(json=fixture_payload("base", "status"))
        page.wait_for_timeout(200)
        assert failed.is_visible() and "30%" not in page.locator("main").inner_text()
    finally:
        page.context.close()


@BASE
def test_what_was_read_before_the_daemon_stopped_does_not_come_back(browser, preview_origin):
    _, origin = preview_origin
    page = new_page(browser, 390)
    try:
        page.clock.install(time=FIXED_TIME)
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        page.locator(".home-update").wait_for()
        stopped = {**fixture_payload("base", "health"), "daemon": "unavailable"}
        page.route("**/api/health", lambda route: route.fulfill(json=stopped))
        page.clock.fast_forward(60_000)
        page.get_by_text("daemon not running", exact=True).wait_for()
        page.unroute("**/api/health")
        held = []
        page.route("**/api/status", lambda route: held.append(route))
        page.evaluate("dispatchEvent(new HashChangeEvent('hashchange'))")
        pw.expect(page.locator("main")).to_have_text("HomeLoading status…")
    finally:
        page.context.close()


@BASE
def test_refresh_of_an_old_plan_keeps_its_computed_time(browser, preview_origin):
    _, origin = preview_origin
    page = open_home(browser, origin, 390)
    try:
        computed = page.locator(".home-computed")
        assert computed.inner_text() == "Computed at 16-01-2026 at 12:00"
        page.clock.set_fixed_time(FIXED_TIME.replace(hour=15))
        page.get_by_role("button", name="Refresh", exact=True).click()
        page.get_by_text("Updated at 15:00.").wait_for()
        assert computed.inner_text() == "Computed at 16-01-2026 at 12:00"
    finally:
        page.context.close()


PLAN, BATTERY = "What ha-spark plans", "Battery"


def card(page, title):
    return page.get_by_role("region", name=title, exact=True)


def plan_reads(page) -> list[str]:
    reads: list[str] = []
    page.on("request", lambda request: reads.append(request.url)
            if request.url.endswith("/api/plan") else None)
    return reads


def drawn(page) -> list[list[str]]:
    """The sentence and every word of the two cards, and the number of blocks of each action."""
    for title in (PLAN, BATTERY):
        card(page, title).locator("svg").first.wait_for()
    cards = [[card(page, title).locator(".chart-sentence").inner_text(),
              *card(page, title).locator("svg text").all_text_contents()]
             for title in (PLAN, BATTERY)]
    blocks = card(page, PLAN).locator(".action").evaluate_all(
        "marks => marks.map(mark => mark.getAttribute('class'))")
    return [*cards, blocks]


@BASE
@pytest.mark.parametrize("width", [390, 1280])
def test_cards_show_what_plan_shows(browser, preview_origin, width):
    _, origin = preview_origin
    page = open_home(browser, origin, width)
    try:
        home = drawn(page)
        assert "Holds 16:00–17:30, charges 23:30–05:30." in home[0][0] and "30% now." in home[1][0]
        assert home[2] == ["action hold", "action charge"]
        # No half-hour can be chosen here, and there are no numbered reasons.
        assert not page.locator(".home-charts").locator("[tabindex], [role=button]").count()
        rows = page.locator(".home-plan").bounding_box()
        for title in (PLAN, BATTERY):
            assert card(page, title).bounding_box()["y"] >= rows["y"] + rows["height"]
        side_by_side = (card(page, PLAN).bounding_box()["y"]
                        == card(page, BATTERY).bounding_box()["y"])
        assert side_by_side == (width == 1280)
        page.get_by_role("link", name="See the whole day").click()
        page.get_by_role("heading", name="Plan", exact=True).wait_for()
        page.locator(".plan-cards").wait_for()
        plan = drawn(page)
        # Plan draws the cards wider at 1280 px, so only the hour marks can differ.
        assert [plan[0][0], plan[1][0], plan[2]] == [home[0][0], home[1][0], home[2]]
    finally:
        page.context.close()


@BASE
def test_cards_read_the_plan_once_for_each_plan(browser, preview_origin):
    _, origin = preview_origin
    page = new_page(browser, 390)
    reads = plan_reads(page)
    try:
        page.clock.install(time=FIXED_TIME)
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        drawn(page)
        for _ in range(3):
            with page.expect_response("**/api/status"):
                page.clock.fast_forward(60_000)
        page.wait_for_load_state("networkidle")
        assert len(reads) == 1

        later = "2026-01-16T12:03:00+00:00"
        plan = {**fixture_payload("base", "plan"), "generated_at": later}
        page.route("**/api/plan", lambda route: route.fulfill(json=plan))
        route_status(page, lambda status: status["plan"].update(generated_at=later))
        page.clock.fast_forward(60_000)
        pw.expect(page.locator(".home-computed time")).to_have_attribute("datetime", later)
        drawn(page)
        assert len(reads) == 2
    finally:
        page.context.close()


@BASE
def test_a_home_left_open_never_calls_an_old_reading_now(browser, preview_origin):
    _, origin = preview_origin
    page = new_page(browser, 390)
    try:
        page.clock.install(time=FIXED_TIME)
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        sentence = card(page, BATTERY).locator(".chart-sentence")
        pw.expect(sentence).to_contain_text("30% now.")
        # Even while no status reply arrives.
        page.route("**/api/status", lambda route: None)
        page.clock.fast_forward(6 * 60_000)
        pw.expect(sentence).to_contain_text("30% at 12:00.")
    finally:
        page.context.close()


@BASE
@pytest.mark.parametrize("problem", ["failed", "mismatched", "masked"])
def test_charts_unavailable_is_one_line_and_the_rows_stay(browser, preview_origin, problem):
    _, origin = preview_origin
    # Masked: api/plan stopped trusting the SoC before the status did. Not an empty plan.
    other = fixture_payload("observation-untrusted" if problem == "masked" else "base", "plan")
    if problem == "mismatched":
        other["generated_at"] = "2026-01-16T11:30:00+00:00"
    page = new_page(browser)
    reads = plan_reads(page)
    try:
        page.clock.install(time=FIXED_TIME)
        page.route("**/api/plan", lambda route: route.fulfill(
            status=503 if problem == "failed" else 200, json=other))
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        line = page.locator(".home-charts-line")
        pw.expect(line).to_have_text("Charts unavailable")
        assert not page.locator(".chart-card, .home-charts").count()
        assert "16:00 today" in page.locator(".home-plan").inner_text()
        assert "30%" in page.locator(".home-hero").inner_text()
        shoot(page, SHOTS / "states" / f"home-charts-{problem}-1280.png")
        # No retry by itself; Refresh reads again.
        for _ in range(3):
            with page.expect_response("**/api/status"):
                page.clock.fast_forward(60_000)
        page.wait_for_load_state("networkidle")
        assert len(reads) == 1
        page.unroute("**/api/plan")
        page.get_by_role("button", name="Refresh", exact=True).click()
        drawn(page)
        assert len(reads) == 2
    finally:
        page.context.close()


@BASE
@pytest.mark.parametrize("empty", ["slots", "timeline"])
def test_no_cards_without_slots(browser, preview_origin, empty):
    _, origin = preview_origin
    plan = fixture_payload("base", "plan")
    if empty == "slots":
        plan["timeline"]["slots"] = []
    else:
        plan["timeline"] = None
    page = new_page(browser)
    try:
        page.route("**/api/plan", lambda route: route.fulfill(json=plan))
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        page.locator(".home-update").wait_for()
        pw.expect(page.locator(".home-charts-line")).to_have_count(0)
        assert not page.locator(".chart-card, .home-charts").count()
    finally:
        page.context.close()


def assert_nothing_of_the_charge(page) -> None:
    """Neither the words, the drawing nor any attribute of the cards tells the charge."""
    charts = page.locator(".home-charts")
    assert not charts.locator(
        ".action:not(.hold), .soc-forecast, .soc-point, .soc-min, .soc-target").count()
    assert not card(page, BATTERY).locator("svg").count()
    markup = charts.evaluate("el => el.outerHTML")
    # The plan says 30 % now, 33 % as target, 23:30 as start and 3.5 kWh.
    assert "%" not in markup and "23:30" not in markup and "kWh" not in markup
    text = charts.inner_text()
    assert "are hidden while the SoC isn't trusted." in text
    assert "No forecast is shown while the SoC isn't trusted." in text


@BASE
def test_status_that_stops_trusting_hides_the_charge_in_the_cards(browser, preview_origin):
    """api/plan still carries every figure: the status alone decides."""
    _, origin = preview_origin
    page = new_page(browser)
    reads = plan_reads(page)
    try:
        page.clock.install(time=FIXED_TIME)
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        drawn(page)
        untrusted = fixture_payload("home-untrusted", "status")
        held = []
        page.route("**/api/plan", lambda route: held.append(route))
        page.route("**/api/status", lambda route: route.fulfill(json=untrusted))
        page.clock.fast_forward(60_000)
        # The charts read while it was trusted go at once, before the new reply.
        pw.expect(page.locator(".home-charts-line")).to_have_text("Loading charts…")
        assert not page.locator(".chart-card").count()
        take(page, held).fulfill(json=fixture_payload("base", "plan"))
        pw.expect(card(page, PLAN).locator(".action.hold")).to_have_count(1)
        assert_nothing_of_the_charge(page)
        assert "Not trusted — SoC report is stale." in card(page, BATTERY).inner_text()
        assert len(reads) == 2
        # Trusted again: another read, and the figures are back.
        page.unroute("**/api/plan")
        page.unroute("**/api/status")
        page.clock.fast_forward(60_000)
        pw.expect(card(page, BATTERY)).to_contain_text("30%")
        assert len(reads) == 3
    finally:
        page.context.close()


@BASE
def test_battery_card_hides_a_reading_the_charge_hides(browser, preview_origin):
    """Link down with a trusted plan: the charge has no figure, so the forecast has none."""
    _, origin = preview_origin
    page = new_page(browser)
    try:
        route_status(page, lambda status: status["soc"].update(pct=None))
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        battery = card(page, BATTERY)
        battery.wait_for()
        assert "only while the integration link is connected" in battery.inner_text()
        assert not battery.locator("svg").count() and "%" not in battery.inner_text()
        # The plan itself is trusted, as in the rows.
        assert card(page, PLAN).locator(".action.charge").count() == 1
    finally:
        page.context.close()


@BASE
def test_warning_banks_move_up_with_their_names(browser, preview_origin):
    _, origin = preview_origin

    def serve(banks):
        def change(status):
            status["link"].update(authority_owner="integration", state="connected",
                                  cell_safety=banks)
        return change

    stop = {"state": "stopped", "sentence": "Charging stopped.", "warn": True}
    watching = {"state": "watching", "sentence": "Watching the battery cells.", "warn": False}
    page = new_page(browser, 390)
    try:
        route_status(page, serve({"bank": stop}))
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        moved = page.locator(".home-hero + .home-cells dt")
        stay = page.locator(".home-day + .home-cells dt")
        assert moved.all_inner_texts() == ["Cell safety (bank)"] and not stay.count()

        route_status(page, serve({"bank": stop, "bank_b": watching, "bank_c": None,
                                  "bank_d": stop, "bank_e": watching}))
        page.get_by_role("button", name="Refresh", exact=True).click()
        pw.expect(moved).to_have_text(["Cell safety (bank)", "Cell safety (bank_d)"])
        pw.expect(stay).to_have_text(["Cell safety (bank_b)", "Cell safety (bank_e)"])
    finally:
        page.context.close()


@BASE
@pytest.mark.parametrize("change,words", [
    ({"configuration": {"status": "configuration_repair"}}, "Configuration needs repair."),
    ({"daemon": "unavailable"}, "daemon not running"),
])
def test_home_says_why_it_is_empty(browser, preview_origin, change, words):
    _, origin = preview_origin
    page = new_page(browser, 390)
    try:
        health = {**fixture_payload("base", "health"), **change}
        page.route("**/api/health", lambda route: route.fulfill(json=health))
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        pw.expect(page.locator("main")).to_contain_text(words)
        assert not page.locator(".home-hero, .home-plan, .home-charts").count()
    finally:
        page.context.close()


@BASE
def test_a_late_plan_reply_never_replaces_a_newer_plan(browser, preview_origin):
    _, origin = preview_origin
    page = new_page(browser, 390)
    held: list[pw.Route] = []
    try:
        page.clock.install(time=FIXED_TIME)
        page.route("**/api/plan", lambda route: held.append(route))
        page.goto(f"{origin}/#/home")
        first = take(page, held)

        later = "2026-01-16T12:01:00+00:00"
        idle = {**fixture_payload("base", "plan"), "generated_at": later}
        for slot in idle["timeline"]["slots"]:
            slot["actions"] = []
        idle["timeline"]["lines"] = []
        route_status(page, lambda status: status["plan"].update(generated_at=later))
        page.clock.fast_forward(60_000)
        take(page, held).fulfill(json=idle)
        nothing = "No charge, hold or export is planned."
        pw.expect(card(page, PLAN)).to_contain_text(nothing)

        first.fulfill(json=fixture_payload("base", "plan"))
        page.wait_for_timeout(300)
        pw.expect(card(page, PLAN)).to_contain_text(nothing)
    finally:
        page.context.close()


@BASE
def test_the_cards_clock_updates_on_return_and_stops_on_leaving(browser, preview_origin):
    _, origin = preview_origin
    page = new_page(browser, 390)
    try:
        page.add_init_script("""(() => {
            const live = new Set(), set = window.setInterval, clear = window.clearInterval;
            window.setInterval = (...args) => { const id = set(...args); live.add(id); return id; };
            window.clearInterval = id => { live.delete(id); clear(id); };
            let watching = 0;
            const add = document.addEventListener, remove = document.removeEventListener;
            document.addEventListener = function (type, ...rest) {
                if (type === "visibilitychange") watching += 1;
                return add.call(this, type, ...rest);
            };
            document.removeEventListener = function (type, ...rest) {
                if (type === "visibilitychange") watching -= 1;
                return remove.call(this, type, ...rest);
            };
            window.leftRunning = () => [live.size, watching];
        })()""")
        page.goto(f"{origin}/#/settings", wait_until="networkidle")
        before = page.evaluate("leftRunning()")
        page.evaluate("location.hash = '#/home'")
        drawn(page)
        pw.expect(card(page, BATTERY)).to_contain_text("30% now.")
        assert page.evaluate("leftRunning()") != before

        # The tab slept for ten minutes: its timers didn't run, and it is looked at again.
        page.clock.set_fixed_time("2026-01-16T12:10:00Z")
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        pw.expect(card(page, BATTERY)).to_contain_text("30% at 12:00.", timeout=3000)

        page.evaluate("location.hash = '#/settings'")
        page.locator(".home").wait_for(state="detached")
        page.wait_for_function("before => String(leftRunning()) === String(before)", arg=before,
                               timeout=3000)
    finally:
        page.context.close()


@BASE
def test_battery_card_needs_the_plans_trust_as_well(browser, preview_origin):
    _, origin = preview_origin
    page = new_page(browser, 390)
    try:
        # The charge itself is still shown; only the plan isn't trusted.
        route_status(page, lambda status: status["plan"].update(soc_trusted=False))
        page.goto(f"{origin}/#/home", wait_until="networkidle")
        pw.expect(page.locator(".home-hero")).to_contain_text("30")
        pw.expect(card(page, BATTERY)).to_contain_text("No forecast is shown")
        assert "%" not in card(page, BATTERY).inner_text()
    finally:
        page.context.close()
