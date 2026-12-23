"""Mode deck snapshots and existing owner requests against the read-only preview."""

import json
from collections.abc import Iterator

import pytest

from tests.test_ui_guard import assert_no_dumps
from tests.test_ui_preview import fixture_payload
from tests.ui_preview import FIXED_TIME, TIMEZONE

pytestmark = pytest.mark.ui
pw = pytest.importorskip("playwright.sync_api")
# Reuse the offline preview's loopback server and browser setup.
from tests.test_ui_render import SHOTS  # noqa: E402
from tests.test_ui_render import browser as browser  # noqa: E402
from tests.test_ui_render import preview_origin as preview_origin  # noqa: E402

MODE_SCENARIOS = (
    "base", "native", "mode-supervision", "mode-holds", "mode-transition",
    "mode-export", "mode-unknown", "mode-manual", "mode-manual-ready",
)


@pytest.fixture
def mode_page(browser: pw.Browser, preview_origin: tuple[str, str]) -> Iterator[pw.Page]:
    _, origin = preview_origin
    context = browser.new_context(timezone_id=TIMEZONE, locale="en-GB", service_workers="block")
    errors = []

    def guard(route):
        if route.request.url.startswith(f"{origin}/"):
            route.continue_()
        else:
            errors.append(f"Unexpected off-origin request: {route.request.url}")
            route.abort()

    context.route("**/*", guard)
    page = context.new_page()
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.clock.set_fixed_time(FIXED_TIME)
    page.add_init_script("window.prompt = () => { throw new Error('Unexpected prompt'); };")
    try:
        yield page
    finally:
        context.close()
        assert not errors, "\n".join(errors)


def open_mode(page: pw.Page, origin: str) -> pw.Locator:
    page.goto(f"{origin}/#/mode")
    main = page.get_by_role("main")
    main.get_by_role("heading", name="Battery holds", exact=True).wait_for()
    return main


@pytest.mark.parametrize("preview_origin", MODE_SCENARIOS, indirect=True)
@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_mode_deck_details(mode_page, preview_origin, width):
    scenario, origin = preview_origin
    errors = []
    mode_page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    mode_page.set_viewport_size({"width": width, "height": 844 if width == 390 else 900})
    main = open_mode(mode_page, origin)
    details = main.locator("details")
    assert not details.evaluate("node => node.open")
    assert "Authority epoch" not in main.inner_text()
    if fixture_payload(scenario, "mode").get("authority_owner") == "integration":
        assert main.get_by_text("checked by the integration when you ask", exact=True).count() == 3
        assert "not met" not in main.inner_text()
        assert "checked by the integration when requested" not in main.text_content()
        assert "Requester: unknown." in main.inner_text()
    deck = main.locator(".mode-deck").bounding_box()
    rail = main.get_by_role("region", name="Change operating mode").bounding_box()
    assert deck is not None and rail is not None
    if width > 1024:
        assert deck["x"] + deck["width"] <= rail["x"] and deck["y"] == rail["y"]
    else:
        assert deck["x"] == rail["x"] and deck["y"] + deck["height"] <= rail["y"]
    assert mode_page.locator("body").evaluate("body => body.scrollWidth") == width

    if scenario == "mode-supervision":
        assert main.get_by_role("button", name="End supervision", exact=True).count() == 2
        assert "supervision_a" not in main.inner_text()
        assert "inverter_a" in main.inner_text()
        assert "Made by hand. Someone must stay with it." in main.inner_text()
        assert "Automatic (Export during events)." in main.inner_text()
    elif scenario == "mode-holds":
        assert "Energy supplier dispatch" in main.inner_text()
        assert "Trusted end:" in main.inner_text()
        assert "Confirmed." in main.inner_text()
        assert "Fallback charging is active: SoC reading not trusted." in main.inner_text()
        assert "Some actions could not be verified." in main.inner_text()
        assert "[FAILED]" not in main.inner_text()
        assert "canary" not in main.text_content()
    elif scenario == "mode-transition":
        assert "A change to Protect is in progress." in main.inner_text()
        assert "cancel_export" not in main.inner_text()
    elif scenario == "mode-export":
        assert main.get_by_label("inverter_a rated output (W)").is_visible()
        assert main.get_by_role("button", name="Arm supervised export").is_enabled()
        assert "export|" not in main.inner_text()
    elif scenario == "mode-unknown":
        assert "Fallback state is unknown." in main.inner_text()
        assert "Fallback off" not in main.inner_text()
        assert "Hold state is unknown." in main.inner_text()
        assert "Transition state: unknown." in main.inner_text()
        assert main.get_by_role("button", name="Confirm Observe").is_enabled()
        assert not main.get_by_role("button", name="Request", exact=False).count()
    elif scenario == "mode-manual":
        assert "You have manual control" in main.inner_text()
        assert "Returns here when manual control ends." in main.inner_text()
        assert not main.get_by_role("button", name="Request Protect").count()
        assert main.get_by_role("button", name="Resume automatic control now").is_enabled()

    main.get_by_text("Details", exact=True).click()
    pw.expect(details).to_have_attribute("open", "")
    content = details.inner_text()
    assert "Authority epoch" in content
    if scenario == "mode-supervision":
        assert "supervision_a" in content and "supervision_b" in content
    if scenario == "mode-holds":
        assert "[FAILED] charging handover not verified" in content
    if scenario == "mode-transition":
        assert "cancel_export; write_fallback" in content
    if scenario == "mode-export":
        assert fixture_payload(scenario, "mode")["planned_export"]["id"] in content
    assert_no_dumps(mode_page, "mode")
    shot = SHOTS / scenario / f"mode-details-{width}.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    mode_page.screenshot(path=shot, full_page=True)
    assert not errors


def record_post(route, requests, status=200, body=None):
    request = route.request
    requests.append((request.method, request.headers["x-ha-spark-request"], request.post_data))
    assert request.headers["content-type"] == "application/json"
    route.fulfill(status=status, json={} if body is None else body)


@pytest.mark.parametrize(("preview_origin", "mode"), [
    ("base", "addon"), ("native", "observe"), ("mode-manual-ready", "optimise"),
    ("mode-manual-ready", "protect"),
], indirect=["preview_origin"])
def test_manual_entry_follows_ownership_and_mode(mode_page, preview_origin, mode):
    scenario, origin = preview_origin
    if mode == "protect":
        mode_page.route("**/api/mode", lambda route: route.fulfill(json={
            **fixture_payload(scenario, "mode"), "mode": "protect",
        }))
    main = open_mode(mode_page, origin)
    start = main.get_by_role("button", name="Take manual control…")
    observe = main.get_by_text("Manual control needs Protect or Optimise", exact=True)
    if mode in ("protect", "optimise"):
        assert start.is_enabled()
        assert observe.count() == 0
    else:
        assert start.count() == 0
        assert observe.count() == (1 if mode == "observe" else 0)
        assert main.get_by_text("You have manual control", exact=True).count() == 0


@pytest.mark.parametrize("preview_origin", ["mode-manual-ready"], indirect=True)
@pytest.mark.parametrize("width", [390, 1024, 1280])
def test_manual_sheet_previews_and_confirms_a_changed_deadline(mode_page, preview_origin, width):
    scenario, origin = preview_origin
    mode_page.set_viewport_size({"width": width, "height": 844 if width == 390 else 900})
    errors = []
    mode_page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error"
                 and "409" not in msg.text else None)
    requests = []
    previews = []
    original = fixture_payload(scenario, "manual-preview")["until_tomorrow"]
    changed = {**original, "deadline": "2026-01-17T07:15:00+00:00", "local_time": "07:15",
               "local_date": "2026-01-17", "day": "tomorrow"}

    def preview(route):
        previews.append(route.request.url.split("duration=")[1])
        if requests:
            route.fulfill(json=changed)
        else:
            route.continue_()

    def mode(route):
        if route.request.method == "GET":
            route.continue_()
        elif not requests:
            record_post(route, requests, status=409, body={"error": "deadline_changed"})
        else:
            record_post(route, requests)

    mode_page.route("**/api/mode/manual-preview?*", preview)
    mode_page.route("**/api/mode", mode)
    main = open_mode(mode_page, origin)
    main.get_by_role("button", name="Take manual control…").click()
    sheet = mode_page.get_by_role("dialog", name="Take manual control")
    old_label = "Take control until 18:45 today"
    pw.expect(sheet.get_by_role("button", name=old_label)).to_be_enabled()
    assert sheet.get_by_text("16-01-2026 · Europe/London", exact=True).is_visible()
    assert sheet.get_by_label("Keep car protection on").is_checked()
    shot = SHOTS / scenario
    shot.mkdir(parents=True, exist_ok=True)
    mode_page.screenshot(path=shot / f"manual-confirm-{width}.png")
    sheet.get_by_role("button", name="One hour", exact=True).click()
    pw.expect(sheet.get_by_role("button", name="Take control until about 13:00")).to_be_enabled()
    sheet.get_by_role("button", name="Until resumed", exact=True).click()
    pw.expect(sheet.get_by_role("button", name="Take control until I resume")).to_be_enabled()
    sheet.get_by_role("button", name="Until 18:45 today", exact=True).click()
    sheet.get_by_label("Keep car protection on").uncheck()
    sheet.get_by_role("button", name=old_label).click()
    new_button = sheet.get_by_role("button", name="Confirm new end: 07:15 tomorrow")
    pw.expect(new_button).to_be_enabled()
    pw.expect(sheet.get_by_role("button", name="Until 07:15 tomorrow", exact=True)).to_be_visible()
    notice = sheet.get_by_role("alert")
    assert "The end time changed. Manual control has not started." in notice.inner_text()
    assert "18:45 today" in notice.locator("s").inner_text()
    assert "07:15 tomorrow" in notice.inner_text()
    assert len(requests) == 1  # The conflict only re-reads; it does not repeat the POST.
    assert previews == ["until_tomorrow", "one_hour", "until_resumed", "until_tomorrow",
                        "until_tomorrow"]
    mode_page.screenshot(path=shot / f"manual-changed-{width}.png")
    new_button.click()
    pw.expect(sheet).to_have_count(0)
    assert [(verb, kind) for verb, kind, _ in requests] == [("POST", "mode")] * 2
    assert [json.loads(body) for _, _, body in requests] == [
        {"target": "manual", "expected_epoch": 11, "duration": "until_tomorrow",
         "keep_protection": False, "expected_deadline": preview["deadline"]}
        for preview in (original, changed)
    ]
    assert not errors


@pytest.mark.parametrize("preview_origin", ["mode-manual-ready"], indirect=True)
def test_manual_sheet_refuses_an_unknown_end(mode_page, preview_origin):
    _, origin = preview_origin
    mode_page.route("**/api/mode/manual-preview?*", lambda route: route.fulfill(json={
        "duration": "until_tomorrow", "deadline": None, "reason": "deadline_unknown",
    }))
    main = open_mode(mode_page, origin)
    main.get_by_role("button", name="Take manual control…").click()
    sheet = mode_page.get_by_role("dialog", name="Take manual control")
    pw.expect(sheet.get_by_text("The household clock or end time is not available.", exact=False)
              ).to_be_visible()
    assert sheet.get_by_role("button", name="Take control", exact=True).is_disabled()
    assert sheet.get_by_role("button", name="Until the morning time", exact=True).is_visible()


@pytest.mark.parametrize("preview_origin", ["mode-manual-ready"], indirect=True)
def test_morning_label_loads_while_another_duration_is_selected(mode_page, preview_origin):
    scenario, origin = preview_origin
    pending = []

    def hold_morning(route):
        if route.request.url.endswith("duration=until_tomorrow"):
            pending.append(route)
        else:
            route.continue_()

    mode_page.route("**/api/mode/manual-preview?*", hold_morning)
    main = open_mode(mode_page, origin)
    main.get_by_role("button", name="Take manual control…").click()
    sheet = mode_page.get_by_role("dialog", name="Take manual control")
    morning_button = sheet.get_by_role("button", name="Until the morning time", exact=True)
    pw.expect(morning_button).to_be_visible()
    sheet.get_by_role("button", name="One hour", exact=True).click()
    pw.expect(sheet.get_by_role("button", name="Take control until about 13:00")).to_be_enabled()
    (morning,) = pending
    morning.fulfill(json=fixture_payload(scenario, "manual-preview")["until_tomorrow"])
    pw.expect(sheet.get_by_role("button", name="Until 18:45 today", exact=True)).to_have_attribute(
        "aria-pressed", "false",
    )
    pw.expect(sheet.get_by_role("button", name="One hour", exact=True)).to_have_attribute(
        "aria-pressed", "true",
    )


@pytest.mark.parametrize("preview_origin", ["mode-manual"], indirect=True)
@pytest.mark.parametrize("timed", [False, True])
def test_manual_session_timeline_and_resume(mode_page, preview_origin, timed):
    scenario, origin = preview_origin
    view = fixture_payload(scenario, "mode")
    view["manual_session"]["deadline"] = "2026-01-16T23:30:00Z" if timed else None
    config = fixture_payload(scenario, "configuration")
    config["settings"].update(timezone="Asia/Tokyo", date_format="dmy_slash")
    mode_page.route("**/api/config", lambda route: route.fulfill(json=config))
    requests = []

    def route_mode(route):
        if route.request.method == "GET":
            route.fulfill(json=view)
        else:
            record_post(route, requests)

    mode_page.route("**/api/mode", route_mode)
    main = open_mode(mode_page, origin)
    card = main.locator(".mode-manual-active")
    assert "You took control" in card.inner_text()
    pw.expect(card.locator(".mode-timeline li").last.locator("strong")).to_have_text(
        "17/01/2026 at 08:30" if timed else "Until you resume",
    )
    assert main.get_by_role("button", name="Stop and go to Observe").is_enabled()
    assert main.get_by_role("button", name="Return to Optimise instead").is_enabled()
    assert main.get_by_text("Returns here when manual control ends.").is_visible()
    assert main.get_by_role("button", name="Take manual control…").count() == 0
    card.get_by_role("button", name="Resume automatic control now").click()
    assert requests == []
    mode_page.get_by_role("dialog").get_by_role("button", name="Confirm change").click()
    main.get_by_text("Request accepted.", exact=False).wait_for()
    assert [(verb, kind, json.loads(body)) for verb, kind, body in requests] == [
        ("POST", "mode", {"target": "resume", "expected_epoch": 7}),
    ]


@pytest.mark.parametrize("preview_origin", ["mode-supervision"], indirect=True)
def test_a_move_waiting_on_a_hold_says_so_and_takes_another_request(mode_page, preview_origin):
    scenario, origin = preview_origin
    view = fixture_payload(scenario, "mode")
    view.update(
        mode="protect", supervisions=[], failing_actions=["release_holds"],
        transition={"target": "observe", "started_at": "2026-01-16T12:00:00Z",
                    "steps": ["release_holds"], "failing_actions": ["release_holds"]},
    )
    requests = []

    def route_mode(route):
        if route.request.method == "GET":
            route.fulfill(json=view)
        else:
            record_post(route, requests)

    mode_page.route("**/api/mode", route_mode)
    main = open_mode(mode_page, origin)
    assert main.get_by_text("Waiting to release a battery hold", exact=False).is_visible()
    main.get_by_role("button", name="Request Observe").click()
    main.get_by_text("Request accepted.", exact=False).wait_for()
    assert [json.loads(body)["target"] for _, _, body in requests] == ["observe"]


@pytest.mark.parametrize("preview_origin", ["mode-supervision"], indirect=True)
def test_end_supervision_confirms_the_selected_id_without_prompt(mode_page, preview_origin):
    _, origin = preview_origin
    requests = []
    mode_page.set_viewport_size({"width": 390, "height": 844})
    mode_page.route("**/api/export/end", lambda route: record_post(route, requests))
    main = open_mode(mode_page, origin)
    end = main.get_by_role("listitem").filter(
        has=mode_page.get_by_role("heading", name="inverter_b"),
    )
    button = end.get_by_role("button", name="End supervision")
    button.click()
    dialog = main.get_by_role("dialog", name="End supervision")
    pw.expect(dialog).to_be_visible()
    assert dialog.get_by_text("End this export supervision?", exact=False).is_visible()
    assert not requests
    mode_page.keyboard.press("Escape")
    pw.expect(dialog).not_to_be_visible()
    assert not requests
    button.click()
    shot = SHOTS / "mode-supervision" / "mode-end-confirm-390.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    mode_page.screenshot(path=shot, full_page=True)
    dialog.get_by_role("button", name="Confirm end supervision").click()
    pw.expect(main.get_by_role("status")).to_have_text(
        "Supervision request accepted. Verify the record and device state below.",
    )
    assert requests == [("POST", "export", '{"supervision_id":"supervision_b"}')]
    pw.expect(button).to_be_enabled()  # The GET still reports it; acceptance doesn't imply cleanup.
    assert_no_dumps(mode_page, "mode")


@pytest.mark.parametrize("preview_origin", ["mode-export"], indirect=True)
def test_arm_supervision_keeps_the_existing_request(mode_page, preview_origin):
    scenario, origin = preview_origin
    requests = []
    mode_page.route("**/api/export/supervise", lambda route: record_post(route, requests, 400, {
        "error": "invalid_intent",
    }))
    main = open_mode(mode_page, origin)
    main.get_by_label("inverter_a rated output (W)").fill("3600")
    main.get_by_role("button", name="Arm supervised export").click()
    pw.expect(main.get_by_role("status")).to_have_text("Refused: invalid_intent")
    event = fixture_payload(scenario, "mode")["planned_export"]["id"]
    expected = f'{{"event":"{event}","ratings_w":{{"inverter_a":3600}}}}'
    assert requests == [("POST", "export", expected)]
    pw.expect(main.get_by_role("button", name="Arm supervised export")).to_be_enabled()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
@pytest.mark.parametrize("target,code,error,message", [
    ("Protect", 409, "stale_epoch", "Conflict: stale_epoch. Status reloaded. Review it and click "
                                   "again; nothing is retried automatically."),
    ("Optimise", 504, "pending", "Request queued; the outcome is not yet known. Reloading status."),
    ("Optimise", 400, "preconditions_unmet", "Refused: preconditions_unmet"),
])
def test_mode_confirm_captures_displayed_epoch_even_after_refresh(
    mode_page, preview_origin, target, code, error, message,
):
    scenario, origin = preview_origin
    requests = []
    payload = fixture_payload(scenario, "mode")
    epoch = payload["epoch"]
    detail = {"error": error, "reasons": ["First reason", "Second reason"], "detail": "More detail"}

    def route_mode(route):
        if route.request.method == "POST":
            record_post(route, requests, code, detail)
        else:
            route.fulfill(json=payload)

    mode_page.route("**/api/mode", route_mode)
    main = open_mode(mode_page, origin)
    main.get_by_text("Details", exact=True).click()
    pw.expect(main.locator(".mode-details dd").first).to_have_text(str(epoch))
    main.get_by_role("button", name=f"Request {target}").click()
    dialog = main.get_by_role("dialog", name="Confirm operating mode")
    expected = {
        "Protect": "Enable Protect? ha-spark will apply and release battery-to-car holds. Your "
                   "charging schedule remains yours; leaving Optimise first hands over the "
                   "fallback charging schedule.",
        "Optimise": "Enable Optimise? ha-spark will arm Axle export windows when configured. "
                    "Export remains supervised: a person must be present for preparation and "
                    "verified cleanup. Before enabling, disable any pre-existing automations or "
                    "manual schedules that write the same devices.",
    }
    pw.expect(dialog.locator("p")).to_have_text(expected[target])
    assert not requests
    payload["epoch"] += 1
    # Exercise a newer read while the modal is open (which blocks physical background clicks).
    with mode_page.expect_response(f"{origin}/api/mode"):
        main.get_by_role("button", name="Refresh status").dispatch_event("click")
    pw.expect(main.locator(".mode-details dd").first).to_have_text(str(epoch + 1))
    dialog.get_by_role("button", name="Confirm change").click()
    status = main.get_by_role("status")
    pw.expect(status).to_contain_text(message)
    if code == 400:
        assert status.get_by_role("listitem").all_inner_texts() == detail["reasons"]
        assert status.get_by_text(detail["detail"]).is_visible()
    else:
        pw.expect(status).to_have_text(message)
    expected_body = f'{{"target":"{target.lower()}","expected_epoch":{epoch}}}'
    assert requests == [("POST", "mode", expected_body)]
    pw.expect(main.get_by_role("button", name=f"Request {target}")).to_be_enabled()


@pytest.mark.parametrize("preview_origin", ["base"], indirect=True)
@pytest.mark.parametrize(("code", "outcome"), [
    (409, "Conflict: stale_epoch. Nothing is retried automatically."),
    (504, "Request queued; the outcome is not yet known."),
    (None, "Request outcome unknown. Reload status before deciding whether to try again."),
])
@pytest.mark.parametrize("health_fails", [False, True])
def test_post_outcome_survives_failed_status_reload(mode_page, preview_origin, code, outcome,
                                                   health_fails):
    scenario, origin = preview_origin
    requests = []
    recovered = False
    view = fixture_payload(scenario, "mode")

    def route_mode(route):
        if route.request.method == "POST":
            if code is None:
                requests.append(route.request.post_data)
                route.abort()
            else:
                record_post(route, requests, status=code, body={"error": "stale_epoch"})
        elif requests and not recovered:
            route.fulfill(status=503, json={"error": "unavailable"})
        else:
            route.fulfill(json=view)

    def route_health(route):
        if health_fails and requests and not recovered:
            route.fulfill(status=503, json={"error": "unavailable"})
        else:
            route.continue_()

    mode_page.route("**/api/mode", route_mode)
    mode_page.route("**/api/health", route_health)
    main = open_mode(mode_page, origin)
    action = main.get_by_role("button", name="Request Protect")
    action.click()
    main.get_by_role("button", name="Confirm change").click()
    notice = main.get_by_role("status")
    pw.expect(notice).to_have_text(outcome)
    failure = main.get_by_text("Status could not be reloaded", exact=True)
    pw.expect(failure).to_be_visible()
    pw.expect(action).to_have_count(0)
    refresh = main.get_by_role("button", name="Refresh status")
    with mode_page.expect_response(f"{origin}/api/health"):
        refresh.click()
    pw.expect(refresh).to_be_enabled()
    pw.expect(failure).to_be_visible()
    pw.expect(notice).to_have_text(outcome)
    pw.expect(action).to_have_count(0)
    recovered = True
    refresh.click()
    pw.expect(action).to_be_enabled()
    pw.expect(failure).to_have_count(0)
    assert len(requests) == 1


@pytest.mark.parametrize("preview_origin", ["mode-unknown"], indirect=True)
def test_confirm_observe_uses_null_epoch_without_a_dialog(mode_page, preview_origin):
    _, origin = preview_origin
    requests = []
    mode_page.route("**/api/mode", lambda route: record_post(route, requests)
                    if route.request.method == "POST" else route.continue_())
    main = open_mode(mode_page, origin)
    main.get_by_role("button", name="Confirm Observe").click()
    pw.expect(main.get_by_role("status")).to_have_text(
        "Request accepted. Hardware state is shown by the transition and failures below.",
    )
    assert requests == [("POST", "mode", '{"target":"observe","expected_epoch":null}')]
    assert not main.get_by_role("dialog").is_visible()


@pytest.mark.parametrize("preview_origin", ["mode-export"], indirect=True)
@pytest.mark.parametrize("failure", ["incomplete", "unavailable", "repair", "daemon"])
def test_unavailable_authority_never_leaves_previous_controls(mode_page, preview_origin, failure):
    scenario, origin = preview_origin
    main = open_mode(mode_page, origin)
    arm = main.get_by_role("button", name="Arm supervised export")
    pw.expect(arm).to_be_enabled()
    view = fixture_payload(scenario, "mode")
    view.pop("preconditions")
    health = fixture_payload(scenario, "health")
    if failure == "repair":
        view = {**fixture_payload("base", "mode"), "suspended": "configuration_repair"}
        view.pop("preconditions")
        health["configuration"] = {"status": "configuration_repair"}
    elif failure == "daemon":
        health["daemon"] = "unavailable"
        health["authority"] = view
    mode_page.route("**/api/health", lambda route: route.fulfill(json=health))
    mode_page.route("**/api/mode", lambda route: route.fulfill(
        status=503 if failure == "unavailable" else 200, json=view,
    ))
    main.get_by_role("button", name="Refresh status").click()
    if failure == "daemon":
        pw.expect(main.get_by_role("status")).to_have_text("daemon not running")
        pw.expect(arm).to_be_disabled()
    elif failure == "repair":
        pw.expect(main.get_by_text("Configuration needs repair:", exact=False)).to_be_visible()
        assert not arm.count()
    else:
        pw.expect(main.get_by_role("status")).to_have_text(
            "Could not load current authority. Refresh before requesting a change.",
        )
        assert not arm.count()
    assert not main.get_by_role("button", name="Request Optimise").count()
    assert_no_dumps(mode_page, "mode")
