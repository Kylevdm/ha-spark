"""The three Why views on the real, read-only ingress preview.

"observation-untrusted" is the render check for a plan computed from a
trusted reading whose current observation has since failed: Plan shows the
masked state exactly as a plan made with an untrusted SoC.
"""

import re
from collections import Counter
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import pytest

from tests.test_ui_guard import assert_no_dumps
from tests.test_ui_preview import fixture_payload
from tests.test_ui_render import SHOTS
from tests.test_ui_render import browser as browser
from tests.test_ui_render import preview_origin as preview_origin
from tests.ui_preview import FIXED_TIME, TIMEZONE

pytestmark = pytest.mark.ui
SCENARIOS = ("why-normal", "why-export", "why-untrusted", "why-preview",
             "observation-untrusted")


def text_nodes(locator):
    return set(locator.evaluate_all("""roots => roots.flatMap(root => {
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
        const text = [];
        while (walker.nextNode()) {
            const value = walker.currentNode.textContent.trim();
            if (value) text.push(value);
        }
        return text;
    })"""))


def assert_payload_text(page, selector, why, facts, *, static=(), annotation_times=()):
    labels = page.evaluate("""async codes => {
        const {reasonWords} = await import('/static/plan/why.js');
        return codes.map(reasonWords);
    }""", [fact["code"] for fact in facts])
    allowed = {"Why this plan", "Answer", "Timeline", "Ledger", *static, *labels}
    allowed.update(fact["sentence"] for fact in facts)
    if annotation_times:
        allowed.update(annotation_times)
        allowed.update(str(i) for i in range(1, len(facts) + 1))
    shown = text_nodes(page.locator(selector))
    assert shown <= allowed
    assert_no_dumps(page, "plan")
    if not why["soc_trusted"]:
        main = page.locator("main").inner_text()
        assert why["summary"] in main
        assert not page.locator(".soc-forecast, .soc-target, .soc-point").count()
        assert "£" not in page.locator(".why-forecast").inner_text()
        trusted = fixture_payload("why-export", "plan")["timeline"]
        derived_codes = {"charge_target", "export_funding", "export_soc_needed",
                         "pre_window_drain_kwh"}
        derived = " ".join(reason["sentence"] for reason in trusted["why"]["reasons"]
                           if reason["code"] in derived_codes)
        for figure in re.findall(r"\d+(?:\.\d+)?(?:\s*%| kWh)", derived):
            assert not any(figure in text for text in shown)
        assert f"{trusted['headline']['soc_now']} %" not in main


@pytest.mark.parametrize("preview_origin", SCENARIOS, indirect=True)
@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_why_views(browser, preview_origin, width):
    scenario, origin = preview_origin
    timeline = fixture_payload(scenario, "plan")["timeline"]
    why = timeline["why"]
    page = browser.new_page(viewport={"width": width, "height": 900}, timezone_id=TIMEZONE,
                            locale="en-GB", service_workers="block")
    requests = Counter()
    errors = []

    def local_get(route):
        request = route.request
        path = urlsplit(request.url).path
        if not request.url.startswith(f"{origin}/") or request.method != "GET":
            errors.append("Unexpected off-origin or non-GET request")
            route.abort()
        else:
            if path.startswith("/api/"):
                requests[path] += 1
            route.continue_()

    try:
        page.route("**/*", local_get)
        page.on("pageerror", lambda error: errors.append(error))
        page.on("console", lambda message: errors.append(message.text) if message.type == "error"
                else None)
        page.on("response", lambda response: errors.append(response.status)
                if response.status >= 400 else None)
        page.clock.set_fixed_time(FIXED_TIME)
        page.goto(f"{origin}/#/plan", wait_until="networkidle")
        page.locator(".carbon-legend").wait_for()
        baseline = requests.copy()
        assert all(baseline[path] for path in ("/api/plan", "/api/history", "/api/carbon"))
        answer = page.locator(".why-answer")
        assert answer.locator(".why-answer-summary").inner_text() == why["summary"]
        toggle = page.get_by_role("group", name="Why this plan views")
        assert toggle.get_by_role("button", name="Answer").get_attribute("aria-pressed") == "true"
        chart = page.locator(".chart-scroll")
        assert chart.count() == 1 and chart.evaluate("el => el.scrollLeft") == 0
        original_chart = chart.inner_html()
        original_scroll = chart.evaluate("el => (el.scrollLeft = 137, el.scrollLeft)")
        assert original_scroll > 0
        if not why["soc_trusted"]:
            assert not answer.get_by_text("Battery now", exact=True).count()
            assert not answer.get_by_text("Target SoC", exact=True).count()
            assert not answer.get_by_text("Charge needed", exact=True).count()

        toggle.get_by_role("button", name="Timeline").click()
        rows = page.locator(".why-annotations button")
        assert rows.locator(".why-annotation-sentence").all_text_contents() == [
            fact["sentence"] for fact in why["annotations"]
        ]
        instants = [fact["at"] for fact in why["annotations"]]
        times = page.evaluate("""async ([instants, now]) => {
            const {relativeClock} = await import('/static/plan/axis.js');
            return instants.map(at => relativeClock(at, now));
        }""", [instants, timeline["now"]])
        assert rows.locator("time").all_text_contents() == times
        assert rows.locator("time").evaluate_all("els => els.map(el => el.dateTime)") == instants
        assert_payload_text(page, ".why-view, .why-chart-marker", why, why["annotations"],
                            annotation_times=times)
        # The chart itself has not moved relative to midnight on desktop. On a phone
        # the fixed clock's 12:00 grid line is the first visible time coordinate.
        current_x = float(chart.locator(".slot-grid").nth(24).get_attribute("x1"))
        assert float(chart.locator(".now-marker").get_attribute("x1")) == current_x
        assert chart.evaluate("el => el.scrollLeft") == pytest.approx(
            current_x if width == 390 else original_scroll, abs=1,
        )
        shot = SHOTS / scenario / f"plan-timeline-{width}.png"
        shot.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=shot, full_page=True)

        start = datetime.fromisoformat(timeline["today_start"])
        end = datetime.fromisoformat(timeline["slots"][-1]["start"]) + timedelta(minutes=30)
        present = [i for i, fact in enumerate(why["annotations"])
                   if start <= datetime.fromisoformat(fact["at"]) <= end]
        markers = chart.locator(".why-chart-marker")
        marker_indices = markers.evaluate_all("els => els.map(el => Number(el.dataset.annotation))")
        assert marker_indices == present
        first = present[0]
        rows.nth(first).click()
        assert markers.first.get_attribute("aria-pressed") == "true"
        last = present[-1]
        markers.last.locator("circle").click()
        assert rows.nth(last).get_attribute("aria-pressed") == "true"
        if last != first:
            assert rows.nth(first).get_attribute("aria-pressed") == "false"
        markers.first.press("Enter")
        assert rows.nth(first).get_attribute("aria-pressed") == "true"
        markers.last.press("Space")
        assert rows.nth(last).get_attribute("aria-pressed") == "true"
        if scenario == "why-export":
            assert markers.nth(0).locator("line").get_attribute("x1") == (
                markers.nth(1).locator("line").get_attribute("x1")
            )
            assert markers.nth(0).locator("circle").get_attribute("cy") != (
                markers.nth(1).locator("circle").get_attribute("cy")
            )
        if width != 390:
            chart.evaluate("(el, pos) => el.scrollLeft = pos", original_scroll)

        toggle.get_by_role("button", name="Ledger").click()
        ledger = page.locator(".why-ledger")
        assert ledger.locator("li p").all_text_contents() == [
            reason["sentence"] for reason in why["reasons"]
        ]
        assert_payload_text(page, ".why-view, .why-ledger", why, why["reasons"], static=(
            "Decision ledger", "Limits used:", "Legacy settings", "Limits preview:",
            "Native preview",
        ))
        if scenario == "why-preview":
            assert ledger.get_by_text("Limits used:").locator("..").inner_text().split() == (
                "Limits used: Legacy settings".split()
            )
            preview = ledger.get_by_text("Limits preview:").locator("..")
            assert preview.inner_text().split() == "Limits preview: Native preview".split()
            assert ledger.get_by_text(why["limits_preview"]["note"], exact=True).count() == 1
        assert not page.get_by_text("Reasons behind this plan", exact=True).count()
        assert chart.count() == 1 and chart.inner_html() == original_chart
        if width == 390:
            assert chart.evaluate("el => el.scrollLeft") == pytest.approx(current_x, abs=1)
            page.screenshot(path=SHOTS / scenario / "plan-ledger-390.png", full_page=True)
        else:
            assert chart.evaluate("el => el.scrollLeft") == original_scroll
        chart_box = chart.bounding_box()
        ledger_box = ledger.bounding_box()
        assert chart_box and ledger_box
        if width > 1024:
            assert ledger_box["x"] >= chart_box["x"] + chart_box["width"]
            assert ledger_box["y"] < chart_box["y"] + chart_box["height"]
        else:
            assert ledger_box["x"] == chart_box["x"]
            # Narrow screens show the Ledger next to its toggle, above the tall chart.
            assert ledger_box["y"] + ledger_box["height"] <= chart_box["y"]
        toggle.get_by_role("button", name="Answer").click()
        assert answer.is_visible() and chart.inner_html() == original_chart
        assert chart.evaluate("el => el.scrollLeft") == original_scroll
        page.wait_for_load_state("networkidle")
        assert requests == baseline
        assert not errors, errors
    finally:
        page.close()


@pytest.mark.parametrize("preview_origin", ["why-normal"], indirect=True)
@pytest.mark.parametrize("shape", ["missing-why", "missing-lists", "out-of-range"])
def test_why_views_with_missing_or_out_of_range_facts(browser, preview_origin, shape):
    scenario, origin = preview_origin
    payload = fixture_payload(scenario, "plan")
    why = payload["timeline"].pop("why")
    if shape != "missing-why":
        why["limits_source"] = "future-private-code"
        why.pop("reasons")
        annotations = why.pop("annotations")
        if shape == "out-of-range":
            why["annotations"] = [{**annotations[0], "at": "2026-01-15T23:30:00+00:00",
                                   "code": "future-private-code"}]
        payload["timeline"]["why"] = why
    page = browser.new_page(service_workers="block")
    try:
        page.route("**/*", lambda route: route.continue_()
                   if route.request.url.startswith(f"{origin}/") else route.abort())
        page.route(f"{origin}/api/plan", lambda route: route.fulfill(json=payload))
        page.clock.set_fixed_time(FIXED_TIME)
        page.goto(f"{origin}/#/plan", wait_until="networkidle")
        page.get_by_role("button", name="Timeline", exact=True).click()
        assert not page.locator(".why-chart-marker").count()
        expected = [annotations[0]["sentence"]] if shape == "out-of-range" else []
        assert page.locator(".why-annotation-sentence").all_text_contents() == expected
        if shape == "out-of-range":
            assert page.locator(".why-annotations strong").inner_text() == "Other reason"
        page.get_by_role("button", name="Ledger", exact=True).click()
        ledger = page.locator(".why-ledger")
        assert "Other limits source" in ledger.inner_text()
        assert not ledger.locator("li").count()
        assert "future-private-code" not in page.locator("main").inner_text()
    finally:
        page.close()
