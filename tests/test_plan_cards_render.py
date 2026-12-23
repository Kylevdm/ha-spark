"""Plan's chart cards (#1082): they fit a phone, start at now and lose no fact (pytest -m ui)."""

import json
import re
from datetime import UTC, datetime, timedelta
from itertools import groupby
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import pytest

from tests.test_ui_guard import shoot
from tests.test_ui_preview import fixture_payload
from tests.test_ui_render import SHOTS
from tests.test_ui_render import browser as browser
from tests.test_ui_render import preview_origin as preview_origin
from tests.ui_preview import FIXED_TIME, TIMEZONE

pytestmark = [pytest.mark.ui, pytest.mark.parametrize("preview_origin", ["base"], indirect=True)]
pw = pytest.importorskip("playwright.sync_api")
LONDON = ZoneInfo(TIMEZONE)
NOW_CARDS = ["What ha-spark plans", "Battery", "Prices", "Solar and house use", "Grid carbon"]
WORDS = {"charge": "Charge", "hold": "Hold", "export": "Export", "skip": "Skip"}


def plan_payload():
    return fixture_payload("base", "plan")


def moved(start, count):
    """The base plan on another household day, with the server's own local offsets."""
    payload = plan_payload()
    timeline = payload["timeline"]
    base = timeline["slots"]
    at = start.astimezone(UTC)

    def local(value):
        return value.astimezone(LONDON).isoformat()

    timeline["slots"] = [{**base[i % len(base)], "start": local(at + i * timedelta(minutes=30))}
                         for i in range(count)]
    timeline["soc"] = [{"at": slot["start"], "soc_pct": 40.0} for slot in timeline["slots"]]
    timeline["now"] = timeline["horizon_start"] = local(at)
    timeline["today_start"] = start.replace(hour=0, minute=0).isoformat()
    timeline["lines"] = []
    timeline["why"]["annotations"] = []
    payload["generated_at"] = local(at)
    return payload


def both_actions():
    payload = plan_payload()
    slots = payload["timeline"]["slots"]
    slots[24]["actions"] = ["charge", "hold"]
    slots[40]["actions"] = ["charge", "hold"]
    slots[47]["actions"] = ["export"]
    return payload


def half_hourly():
    payload = plan_payload()
    for i, slot in enumerate(payload["timeline"]["slots"]):
        slot["import_price"] = round(-0.03 + ((i * 7) % 48) / 100, 4)
        slot["export_price"] = round(0.05 + ((i * 5) % 48) / 1000, 4)
        slot["actions"] = [[], ["charge"], ["hold"], ["export"], ["skip"]][i % 5]
    return payload


SHAPES = {
    "base": (plan_payload, FIXED_TIME),
    "both-actions": (both_actions, FIXED_TIME),
    "half-hourly": (half_hourly, FIXED_TIME),
    "long": (lambda: fixture_payload("why-preview", "plan"), FIXED_TIME),
    "spring": (lambda: moved(datetime(2026, 3, 29, tzinfo=LONDON), 46),
               datetime(2026, 3, 29, tzinfo=LONDON)),
    "autumn": (lambda: moved(datetime(2026, 10, 25, tzinfo=LONDON), 50),
               datetime(2026, 10, 25, tzinfo=LONDON)),
}


@pytest.fixture
def plan_page(browser, preview_origin):
    _, origin = preview_origin
    pages = []

    def show(payload=None, *, width=390, now=FIXED_TIME, routes=None, clock="fixed"):
        page = browser.new_page(viewport={"width": width, "height": 844}, timezone_id=TIMEZONE,
                                locale="en-GB", service_workers="block")
        pages.append(page)
        page.route("**/*", lambda route: route.continue_()
                   if route.request.url.startswith(f"{origin}/") else route.abort())
        page.route(f"{origin}/api/plan",
                   lambda route: route.fulfill(json=payload or plan_payload()))
        for path, handler in (routes or {}).items():
            page.route(lambda url, path=path: urlsplit(url).path == path, handler)
        if clock == "install":
            page.clock.install(time=now)
        else:
            page.clock.set_fixed_time(now)
        page.goto(f"{origin}/#/plan", wait_until="networkidle")
        page.locator(".chart-card").first.wait_for()
        return page

    yield show
    for page in pages:
        page.close()


def card(page, title):
    return page.get_by_role("region", name=title, exact=True)


def sentence(page, title):
    return card(page, title).locator(".chart-sentence").inner_text()


# Every word is inside its chart, at least 11 px and clear of the other words.
CROWDING = """() => [...document.querySelectorAll('.chart-frame > svg')].flatMap(svg => {
    const frame = svg.parentElement.getBoundingClientRect();
    const name = svg.getAttribute('aria-label');
    const problems = [];
    if (svg.getBoundingClientRect().width > frame.width + .5) problems.push(`${name}: too wide`);
    const texts = [...svg.querySelectorAll('text')].map(el => ({el, box: el.getBoundingClientRect(),
        words: el.textContent.trim()}));
    for (const [i, {el, box, words}] of texts.entries()) {
        if (parseFloat(getComputedStyle(el).fontSize) < 11) problems.push(`small ${words}`);
        if (box.left < frame.left - 1 || box.right > frame.right + 1 || box.top < frame.top - 1
            || box.bottom > frame.bottom + 1) {
            problems.push(`${name}: ${words} is cut off`);
        }
        for (const other of texts.slice(i + 1)) {
            const x = Math.min(box.right, other.box.right) - Math.max(box.left, other.box.left);
            const y = Math.min(box.bottom, other.box.bottom) - Math.max(box.top, other.box.top);
            if (x > 1 && y > 4) problems.push(`${name}: ${words} over ${other.words}`);
        }
    }
    return problems;
})"""


@pytest.mark.parametrize("width", [360, 390, 1280])
@pytest.mark.parametrize("shape", SHAPES)
def test_cards_fit_start_at_now_and_name_every_action(plan_page, shape, width):
    make, now = SHAPES[shape]
    payload = make()
    page = plan_page(payload, width=width, now=now)
    assert page.locator(".chart-card h2").all_text_contents() == NOW_CARDS
    assert page.evaluate("document.documentElement.scrollWidth") == width
    assert page.evaluate(CROWDING) == []
    for title in ("What ha-spark plans", "Battery", "Prices", "Solar and house use"):
        assert card(page, title).locator(".chart-axis").filter(has_text="now").count() == 1

    slots = payload["timeline"]["slots"]
    strip = card(page, "What ha-spark plans")
    boxes = strip.locator("rect.action").evaluate_all(
        "els => els.map(el => { const b = el.getBoundingClientRect();"
        " return [b.left, b.right, b.top, b.bottom]; })")
    expected = {}
    for action in WORDS:
        flags = [action in slot["actions"] for slot in slots]
        expected[action] = sum(on for on, _ in groupby(flags))
        assert strip.locator(f"rect.action.{action}").count() == expected[action]
        words = strip.locator(".chart-word, .chart-flag").filter(has_text=WORDS[action])
        assert words.count() == expected[action]
    for i, a in enumerate(boxes):
        for b in boxes[i + 1:]:
            across = min(a[1], b[1]) - max(a[0], b[0])
            down = min(a[3], b[3]) - max(a[2], b[2])
            assert across <= 0.6 or down <= 0, "two actions cover each other"
    shoot(page, SHOTS / "plan-cards" / f"{shape}-{width}.png")


def test_clock_change_hours_are_told_apart(plan_page):
    make, now = SHAPES["autumn"]
    page = plan_page(make(), now=now)
    plan = card(page, "What ha-spark plans")
    selector = plan.get_by_role("slider")
    assert selector.get_attribute("aria-valuemax") == "49"
    selector.press("Home")
    seen = []
    for _ in range(5):
        seen.append(plan.locator(".slot-details h3").inner_text())
        selector.press("ArrowRight")
    assert seen == ["00:00 today", "00:30 today", "01:00 +01:00 today", "01:30 +01:00 today",
                    "01:00 +00:00 today"]


def test_every_number_of_a_half_hour_after_a_tap_and_an_arrow_key(plan_page):
    payload = plan_payload()
    slots = payload["timeline"]["slots"]
    slots[24].update(import_price=.0691, export_price=.1234, cheap_frac=.625, solar_raw_kwh=.52,
                     solar_kwh=.44, load_kwh=.31, actions=["charge", "hold"])
    page = plan_page(payload)
    row = next(row for row in fixture_payload("base", "carbon")["rows"]
               if row["start"] == slots[24]["start"])
    soc = next(p["soc_pct"] for p in payload["timeline"]["soc"] if p["at"] == slots[24]["start"])
    expected = {
        "Import price": "£ 0.0691/kWh", "Export price": "£ 0.1234/kWh", "Cheap fraction": "0.625",
        "Solar forecast": "0.52 kWh", "Solar after haircut": "0.44 kWh",
        "SoC forecast": f"{soc:.1f}%", "Load forecast": "0.31 kWh", "Actions": "charge, hold",
        "Grid carbon": f"{row['gco2']:.0f} gCO2/kWh · {row['index']}",
    }

    def shown(title):
        details = card(page, title).locator(".slot-details")
        assert page.locator(".slot-details").count() == details.count() == 1
        assert details.locator("time").get_attribute("datetime") == slots[24]["start"]
        return dict(zip(details.locator("dt").all_text_contents(),
                        details.locator("dd").all_text_contents(), strict=True))

    hits = page.locator(".chart-card [tabindex='0']")
    assert hits.count() == len(NOW_CARDS), "one tab stop for each card"
    for title in NOW_CARDS:
        hit = card(page, title).get_by_role("slider")
        box = hit.bounding_box()
        hit.click(position={"x": box["width"] * 24.5 / 48, "y": box["height"] / 2})
        assert shown(title) == expected
        assert page.locator(".chart-cursor").count() == len(NOW_CARDS)
    prices = card(page, "Prices").get_by_role("slider")
    prices.press("ArrowLeft")
    assert prices.get_attribute("aria-valuetext") == "23:30"
    prices.press("ArrowRight")
    assert shown("Prices") == expected


def test_an_untrusted_soc_leaves_no_battery_figure(plan_page):
    payload = fixture_payload("why-untrusted", "plan")
    # Even a payload that wrongly kept its figures shows none of them.
    payload["timeline"]["soc"] = [{"at": slot["start"], "soc_pct": 87.4}
                                  for slot in payload["timeline"]["slots"]]
    payload["timeline"]["slots"][24]["actions"] = ["charge"]
    page = plan_page(payload)
    plan = card(page, "What ha-spark plans")
    sentence = plan.locator(".chart-sentence")
    hidden = "Charges, exports and skipped exports are hidden while the SoC isn't trusted."
    assert sentence.inner_text() == f"Holds 16:00–17:30. {hidden}"
    assert plan.locator("rect.action").count() == plan.locator("rect.action.hold").count() == 1
    battery = card(page, "Battery")
    assert payload["timeline"]["why"]["soc_reason"] in battery.inner_text()
    assert not battery.locator("svg").count()
    hit = plan.get_by_role("slider")
    box = hit.bounding_box()
    hit.click(position={"x": box["width"] * 24.5 / 48, "y": box["height"] / 2})
    details = page.locator(".slot-details").inner_text()
    assert "no hold; charge, export and skip hidden" in details
    everything = page.locator("main").inner_html()
    assert not re.search(r"87\.4|\b87 ?%", everything)
    assert not page.locator(".soc-forecast, .soc-point, .chart-figure").count()
    assert "%" not in "".join(page.locator(".plan-cards").all_inner_texts())
    assert "%" not in page.locator(".plan-cards").inner_html()

    for slot in payload["timeline"]["slots"]:
        slot["actions"] = []
    payload["timeline"]["lines"] = []
    page = plan_page(payload)
    assert card(page, "What ha-spark plans").locator(".chart-sentence").inner_text() == (
        f"No hold is planned. {hidden}")


def test_a_plan_line_the_half_hours_leave_out_is_named(plan_page):
    payload = plan_payload()
    timeline = payload["timeline"]
    for slot in timeline["slots"]:
        slot["actions"] = []
    timeline["lines"] = [{"kind": "hold", "start": timeline["now"], "end": None, "kwh": None,
                          "text": "Hold the house battery while an EV hold is active."}]
    page = plan_page(payload)
    assert sentence(page, "What ha-spark plans") == (
        "Also in the plan: hold from now, with no end given.")


def line(kind, start, end):
    return {"kind": kind, "start": start, "end": end, "kwh": None, "text": f"A {kind}."}


NOW, NOON = "2026-01-16T12:00:00+00:00", "2026-01-17T12:00:00+00:00"
NIGHT = ("2026-01-16T23:30:00+00:00", "2026-01-17T05:30:00+00:00")


@pytest.mark.parametrize("drawn,lines,words", [
    # A daytime purchase is a block; the night's balancing charge is only a line.
    ({2: "charge"}, [line("charge", "2026-01-16T13:00:00+00:00", "2026-01-16T13:30:00+00:00"),
                     line("charge", *NIGHT)],
     "Charges 13:00–13:30. Also in the plan: charge 23:30–05:30."),
    # An EV hold with no end, and a later hold that doesn't cover it.
    ({22: "hold", 23: "hold"}, [line("hold", NOW, None),
                                line("hold", "2026-01-16T23:00:00+00:00",
                                     "2026-01-17T00:00:00+00:00")],
     "Holds 23:00–00:00. Also in the plan: hold from now, with no end given."),
    (dict.fromkeys(range(48), "hold"), [line("hold", NOW, None)], "Holds now–12:00."),
    # Only the part that no block covers.
    ({4: "hold", 5: "hold"}, [line("hold", "2026-01-16T13:00:00+00:00",
                                   "2026-01-16T16:00:00+00:00")],
     "Holds 14:00–15:00. Also in the plan: hold 13:00–14:00. "
     "Also in the plan: hold 15:00–16:00."),
    # Past the last half-hour, wholly and partly.
    ({}, [line("hold", "2026-01-17T12:30:00+00:00", "2026-01-17T13:00:00+00:00")],
     "Also in the plan: hold 12:30 tomorrow–13:00 tomorrow, after these half-hours."),
    ({46: "hold", 47: "hold"}, [line("hold", "2026-01-17T11:00:00+00:00",
                                     "2026-01-17T13:00:00+00:00")],
     "Holds 11:00–12:00. Also in the plan: hold 12:00–13:00 tomorrow, after these half-hours."),
    # One that has ended is no longer planned.
    ({}, [line("hold", "2026-01-16T11:00:00+00:00", NOW)],
     "No charge, hold or export is planned."),
    ({}, [line("charge", None, None)], "Also in the plan: charge, with no times given."),
])
def test_every_part_of_a_plan_line_is_drawn_or_named(plan_page, drawn, lines, words):
    payload = plan_payload()
    timeline = payload["timeline"]
    for i, slot in enumerate(timeline["slots"]):
        slot["actions"] = [drawn[i]] if i in drawn else []
    timeline["lines"] = lines
    assert sentence(plan_page(payload), "What ha-spark plans") == words


def set_prices(payload, field, prices):
    for slot, price in zip(payload["timeline"]["slots"], prices, strict=True):
        slot[field] = price


@pytest.mark.parametrize("imports,exports,words,blocks", [
    ([.30] * 8 + [.07] * 3 + [.30] * 37, [0] * 48,
     "Import: 7p 16:00–17:30, otherwise 30p.", ["30p", "7p", "30p"]),
    # The dear price has fewer times to name.
    ([.07] * 8 + [.30] * 3 + [.07] * 37, [0] * 48,
     "Import: 30p 16:00–17:30, otherwise 7p.", ["7p", "30p", "7p"]),
    ([.20] * 12 + [-.03] * 12 + [.35] * 24, [0] * 48,
     "Import: lowest -3p 18:00–00:00, highest 35p 00:00–12:00.", ["20p", "-3p", "35p"]),
    ([.25] * 48, [0] * 24 + [.15] * 24,
     "Import: 25p throughout. Export: 0p now–00:00, otherwise 15p.", ["25p", "0p", "15p"]),
    ([.071] * 24 + [.069] * 24, [0] * 48,
     "Import: 6.9p 00:00–12:00, otherwise 7.1p.", ["7.1p", "6.9p"]),
    # Two prices that read the same are one price.
    ([.07001] * 24 + [.07002] * 24, [0] * 48, "Import: 7p throughout.", ["7p"]),
])
def test_the_prices_card_says_what_it_draws(plan_page, imports, exports, words, blocks):
    payload = plan_payload()
    set_prices(payload, "import_price", imports)
    set_prices(payload, "export_price", exports)
    page = plan_page(payload, width=1280)
    assert sentence(page, "Prices") == f"{words} Pence for each kWh."
    shown = card(page, "Prices").locator(".chart-value, .chart-word, .chart-flag")
    assert shown.evaluate_all("""els => els.map(el => [el.closest('.price-row').matches(
        '.export_price'), el.getBoundingClientRect().left, el.textContent.trim()])
        .sort((a, b) => a[0] - b[0] || a[1] - b[1]).map(item => item[2])""") == blocks


def test_a_price_for_every_half_hour_names_the_lowest_and_highest(plan_page):
    prices = [round(.10 + ((i * 7) % 48) / 100, 4) for i in range(48)]
    payload = plan_payload()
    set_prices(payload, "import_price", prices)
    page = plan_page(payload)
    prices_card = card(page, "Prices")
    assert sentence(page, "Prices") == (
        "Import: lowest 10p now–12:30, highest 57p 08:30–09:00. Pence for each kWh.")
    flags = prices_card.locator(".chart-flag").all_text_contents()
    assert sorted(flag.strip() for flag in flags) == ["10p", "57p"]
    heights = prices_card.locator(".price-column").evaluate_all(
        "els => els.map(el => el.height.baseVal.value)")
    assert len(heights) == 48
    assert [heights.index(min(heights)), heights.index(max(heights))] == [0, 41]


def test_solar_is_drawn_after_the_haircut_and_before_it(plan_page):
    payload = plan_payload()
    for slot in payload["timeline"]["slots"]:
        slot.update(solar_raw_kwh=.8, solar_kwh=.4, load_kwh=.2)
    page = plan_page(payload)
    tops = [card(page, "Solar and house use").locator(name).evaluate(
        "el => el.getBBox().y") for name in (".chart-area", ".solar_raw_kwh", ".load_kwh")]
    base = card(page, "Solar and house use").locator(".lane-rule").evaluate("el => el.getBBox().y")
    heights = [base - top for top in tops]
    assert heights[1] == pytest.approx(2 * heights[0], abs=.5)
    assert heights[2] == pytest.approx(heights[0] / 2, abs=.5)


def test_a_plan_longer_than_a_day_says_tomorrow(plan_page):
    page = plan_page(fixture_payload("why-preview", "plan"))
    assert sentence(page, "What ha-spark plans") == "Charges 23:30–05:30 tomorrow."
    assert sentence(page, "Battery") == "30% now. Reaches 38% at 05:30 tomorrow."


def test_battery_settings_keep_their_decimal(plan_page):
    payload = plan_payload()
    payload["timeline"]["headline"].update(min_soc=12.5, target_soc=67.4)
    battery = card(plan_page(payload), "Battery")
    assert battery.get_by_text("minimum 12.5%", exact=True).count() == 1
    assert battery.get_by_text("target 67.4%", exact=True).count() == 1


def test_a_plan_that_ends_in_the_repeated_hour_tells_the_two_apart(plan_page):
    payload = moved(datetime(2026, 10, 24, 12, tzinfo=LONDON), 28)
    slots = payload["timeline"]["slots"]
    for i, slot in enumerate(slots):
        slot["actions"] = ["hold"] if i >= 25 else []
    assert slots[-1]["start"] == "2026-10-25T01:30:00+01:00"
    page = plan_page(payload, now=datetime(2026, 10, 24, 12, tzinfo=LONDON), routes={
        "/api/history": lambda route: route.fulfill(status=500, json={})})
    assert sentence(page, "What ha-spark plans") == "Holds 00:30–01:00 +00:00."


def test_today_so_far_tells_the_repeated_hour_apart_without_history(plan_page):
    now = datetime(2026, 10, 25, 12, tzinfo=LONDON)
    payload = moved(now, 24)
    page = plan_page(payload, now=now, routes={
        "/api/history": lambda route: route.fulfill(status=500, json={}),
        "/api/activity": lambda route: route.fulfill(json={
            "day": {"start": payload["timeline"]["today_start"]},
            "sources": {"readiness_slots": "ok"},
            "soc": [{"at": "2026-10-25T00:00:00+00:00", "planned_pct": 40, "actual_pct": 41}],
        })})
    page.get_by_role("button", name="Today so far").click()
    selector = card(page, "Battery").get_by_role("slider")
    selector.press("Home")
    seen = []
    for _ in range(4):
        selector.press("ArrowRight")
        seen.append(selector.get_attribute("aria-valuetext"))
    assert seen == ["00:30", "01:00 +01:00", "01:30 +01:00", "01:00 +00:00"]


def test_the_reason_that_hides_the_figures_always_has_its_marker(plan_page):
    payload = fixture_payload("why-untrusted", "plan")
    [reason] = payload["timeline"]["why"]["annotations"]
    assert reason["code"] == "soc_masked"
    reason["at"] = "2026-01-15T22:10:00+00:00"
    for now in (FIXED_TIME, FIXED_TIME + timedelta(hours=2)):
        page = plan_page(payload, now=now)
        page.get_by_role("button", name="Timeline", exact=True).click()
        marker = page.locator(".why-chart-marker")
        assert marker.count() == 1
        assert marker.locator("line").get_attribute("x1") == "1"


def test_an_earlier_reason_marks_the_start_of_a_new_plan_only(plan_page):
    payload = plan_payload()
    payload["timeline"]["why"]["annotations"][0]["at"] = "2026-01-16T11:10:00+00:00"
    for now, markers in ((FIXED_TIME, "0123"), (FIXED_TIME + timedelta(hours=2), "123")):
        page = plan_page(payload, now=now)
        page.get_by_role("button", name="Timeline", exact=True).click()
        assert page.locator(".why-chart-marker").evaluate_all(
            "els => els.map(el => el.dataset.annotation).join('')") == markers


@pytest.mark.parametrize("wake", ["timer", "visible"])
def test_a_screen_left_open_moves_on(plan_page, wake):
    page = plan_page(clock="install" if wake == "timer" else "fixed")

    def later(**time):
        nonlocal at
        at += timedelta(**time)
        if wake == "timer":
            page.clock.fast_forward(timedelta(**time) // timedelta(milliseconds=1))
        else:
            page.clock.set_fixed_time(at)
            page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")

    at = FIXED_TIME
    battery = card(page, "Battery")
    said = battery.locator(".chart-sentence")
    assert said.inner_text() == "30% now. Reaches 33% at 05:30."
    selector = battery.get_by_role("slider")
    selector.press("Home")
    for _ in range(12):
        selector.press("ArrowRight")
    chosen = page.locator(".slot-details time")
    assert chosen.get_attribute("datetime") == "2026-01-16T18:00:00+00:00"
    later(minutes=10)
    pw.expect(said).to_have_text("30% at 12:00. Reaches 33% at 05:30.")
    assert selector.get_attribute("aria-valuemax") == "47"
    later(hours=5)
    pw.expect(said).to_have_text(re.compile(r"^The plan expected \d+% by now\."))
    assert selector.get_attribute("aria-valuemax") == "37"
    assert chosen.get_attribute("datetime") == "2026-01-16T18:00:00+00:00"
    # A tap lands on the half-hour that is drawn there.
    box = selector.bounding_box()
    selector.click(position={"x": box["width"] * 3.5 / 38, "y": box["height"] / 2})
    assert chosen.get_attribute("datetime") == "2026-01-16T18:30:00+00:00"
    later(hours=3)
    pw.expect(chosen).to_have_count(0)
    assert not page.locator(".chart-cursor").count()
    later(hours=5)
    selector.press("Home")
    assert page.locator(".slot-details h3").inner_text() == "01:00 today"


def test_a_selected_plan_line_marks_its_span(plan_page):
    page = plan_page()
    plan = card(page, "What ha-spark plans")
    line = plan.get_by_role("button", name="Charge the house battery")
    assert not page.locator(".line-span").count()
    line.click()
    span, block = (plan.locator(name).bounding_box() for name in (".line-span", ".action.charge"))
    assert span["x"] == pytest.approx(block["x"], abs=1)
    assert span["width"] == pytest.approx(block["width"], abs=1.5)
    line.click()
    assert not page.locator(".line-span").count()


def test_today_so_far_shows_recorded_data_only(plan_page):
    page = plan_page(routes={"/api/activity": lambda route: route.fulfill(
        json=fixture_payload("soc-full", "activity"))})
    page.get_by_role("button", name="Today so far").click()
    assert page.locator(".chart-card h2").all_text_contents() == ["Battery", "Solar", "Grid carbon"]
    assert not page.locator(".soc-forecast, .action, .price-block, .load_kwh").count()
    assert page.locator(".soc-recorded .soc-trace").count() == 2
    assert page.get_by_text("Solar forecast so far: 1.82 kWh").is_visible()
    assert page.get_by_text("Measured solar so far: 1.62 kWh").is_visible()
    assert page.locator(".carbon-cell.carbon-estimated").count()
    for title in ("Battery", "Solar", "Grid carbon"):
        assert card(page, title).locator(".chart-axis").filter(has_text="now").count() == 1
    card(page, "Solar").get_by_role("slider").press("End")
    facts = page.locator(".slot-details dl > div").all_inner_texts()
    names = [fact.split("\n")[0] for fact in facts]
    assert names == ["Overnight plan", "Actual SoC", "Solar forecast", "Measured solar",
                     "Grid carbon"]
    assert "0.41 kWh" in facts[3] and "estimated" in facts[4]
    last = next(row for row in fixture_payload("soc-full", "activity")["soc"]
                if row["at"] == "2026-01-16T11:30:00+00:00")
    assert last["planned_pct"] != last["actual_pct"]
    assert facts[:2] == [f"Overnight plan\n{last['planned_pct']:.1f}%",
                         f"Actual SoC\n{last['actual_pct']:.1f}%"]
    assert page.evaluate(CROWDING) == []


def test_today_so_far_names_each_unavailable_source(plan_page):
    failed = {path: lambda route: route.fulfill(status=500, json={"error": "unavailable"})
              for path in ("/api/activity", "/api/history", "/api/carbon")}
    page = plan_page(routes=failed)
    page.get_by_role("button", name="Today so far").click()
    assert "Overnight plan and actual SoC unavailable." in card(page, "Battery").inner_text()
    assert "History unavailable. Reload to try again." in card(page, "Solar").inner_text()
    assert "Grid carbon unavailable." in card(page, "Grid carbon").inner_text()
    assert not page.locator(".chart-frame").count()

    history = fixture_payload("base", "history-slot")
    history["unavailable"] = {"solar_measured": "no_entity"}
    page = plan_page(routes={"/api/history": lambda route: route.fulfill(json=history)})
    page.get_by_role("button", name="Today so far").click()
    solar = card(page, "Solar")
    assert "no solar generation statistic is configured" in solar.inner_text()
    assert "Measured solar so far" not in solar.inner_text()
    assert not solar.locator(".chart-area[d]:not([d=''])").count()


def test_an_older_plan_starts_at_the_current_half_hour(plan_page):
    payload = moved(datetime(2026, 1, 15, 20, tzinfo=LONDON), 48)
    payload["timeline"]["today_start"] = "2026-01-16T00:00:00+00:00"
    for i, point in enumerate(payload["timeline"]["soc"]):
        point["soc_pct"] = 70.0 - i
    page = plan_page(payload, now=FIXED_TIME + timedelta(minutes=10))
    assert card(page, "Battery").locator(".chart-sentence").inner_text().startswith(
        "The plan expected 38% by now.")
    selector = card(page, "Prices").get_by_role("slider")
    assert selector.get_attribute("aria-valuemax") == "15"
    selector.press("Home")
    assert page.locator(".slot-details time").get_attribute("datetime") == (
        payload["timeline"]["slots"][32]["start"])
    assert "15-01-2026 at 20:00" in page.locator(".plan-facts").inner_text()
    page.get_by_role("button", name="Today so far").click()
    assert page.get_by_text("Today so far appears after the next plan.").is_visible()


def test_a_plan_made_inside_a_half_hour_starts_there(plan_page):
    payload = plan_payload()
    made = "2026-01-16T12:10:00+00:00"
    payload["timeline"]["now"] = payload["timeline"]["soc"][0]["at"] = made
    page = plan_page(payload, now=FIXED_TIME + timedelta(minutes=20))
    battery = card(page, "Battery")
    assert battery.locator(".chart-sentence").inner_text() == "30% at 12:10. Reaches 33% at 05:30."
    battery.get_by_role("slider").press("Home")
    details = battery.locator(".slot-details").inner_text()
    assert "Slot totals cover only the time still to come." in details and "30.0%" in details
    battery.get_by_role("slider").press("ArrowRight")
    assert "Slot totals" not in battery.locator(".slot-details").inner_text()


@pytest.mark.parametrize("slots,words", [
    (None, "This plan has no half-hours to draw."), ([], "This plan has no half-hours to draw."),
    ("passed", "Every half-hour of this plan has passed."),
])
def test_a_plan_with_nothing_left_to_draw(plan_page, slots, words):
    payload = plan_payload()
    now = FIXED_TIME
    if slots == "passed":
        now += timedelta(days=2)
    else:
        payload["timeline"].update(slots=slots, soc=slots)
    page = plan_page(payload, now=now)
    assert page.locator(".chart-card h2").all_text_contents() == [
        "What ha-spark plans", "Grid carbon"]
    plan = card(page, "What ha-spark plans")
    assert words in plan.inner_text()
    assert plan.locator(".plan-lines li").count() == len(payload["timeline"]["lines"])
    assert not page.locator(".chart-frame").count()


def test_carbon_forecast_end_is_marked(plan_page):
    carbon = fixture_payload("base", "carbon")
    carbon["rows"] = [row for row in carbon["rows"] if row["start"] < "2026-01-17T06"]
    carbon["ends_at"] = "2026-01-17T06:00:00+00:00"
    page = plan_page(routes={"/api/carbon": lambda route: route.fulfill(json=carbon)})
    strip = card(page, "Grid carbon")
    assert strip.locator(".carbon-end").count() == 1
    assert strip.locator(".chart-flag").filter(has_text="forecast ends here").count() == 1
    assert sentence(page, "Grid carbon") == (
        "CO2 for each kWh: lowest 85 g now, highest 215 g at 19:00. The forecast ends at 06:00.")
    assert page.evaluate(CROWDING) == []


@pytest.mark.parametrize("outcome", ["live", "conflict", "unconfirmed", "restart"])
def test_carbon_region_saves_once_and_stays_locked(plan_page, outcome):
    writes = []

    def config(route):
        if route.request.method == "GET":
            # Not zero, the revision of a new installation.
            route.fulfill(json={**fixture_payload("base", "configuration"), "revision": 7})
            return
        writes.append((json.loads(route.request.post_data),
                       route.request.headers.get("x-ha-spark-request")))
        if outcome == "conflict":
            route.fulfill(status=409, json={"error": "conflict"})
        elif outcome == "unconfirmed":
            route.abort()
        else:
            route.fulfill(json={"status": "live" if outcome == "live" else "pending_restart",
                                "revision": 8})

    page = plan_page(routes={"/api/config": config})
    carbon = card(page, "Grid carbon")
    carbon.get_by_role("link").click()
    carbon.get_by_role("combobox").select_option(label="London")
    carbon.get_by_role("button", name="Save region").click()
    message = {
        "live": "Carbon region saved.",
        "conflict": "Carbon region changed elsewhere; reload before saving again.",
        "unconfirmed": "Could not confirm the save. Reload before trying again.",
        "restart": "Configuration saved; restart required before it becomes live.",
    }[outcome]
    carbon.get_by_text(message).wait_for()
    # Changing the view must not hand out a fresh, unlocked picker.
    page.get_by_role("button", name="Today so far").click()
    page.get_by_role("button", name="Ledger", exact=True).click()
    page.get_by_role("button", name="From now").click()
    assert carbon.get_by_text(message).is_visible()
    if outcome == "live":
        assert "London" in carbon.get_by_role("link").inner_text()
    else:
        assert carbon.get_by_role("button", name="Save region").is_disabled()
    page.wait_for_load_state("networkidle")
    assert writes == [({"changes": {"carbon_region": 13}, "expected_revision": 7}, "config")]


def test_no_plan_still_shows_cell_safety_carbon_and_replan(plan_page):
    payload = {**fixture_payload("home-packs", "plan"), "timeline": None}
    page = plan_page(payload)
    main = page.locator("main").inner_text()
    assert "no plan yet" in main
    assert "Charging stopped until 05:35: a cell in pack pack_a reached 3.66 V." in main
    assert "No cell safety check: no cell voltages mapped." in main
    assert page.get_by_role("button", name="Replan", exact=True).is_enabled()
    assert card(page, "Grid carbon").get_by_role("link").is_visible()
    shoot(page, SHOTS / "plan-cards" / "no-plan-390.png")
