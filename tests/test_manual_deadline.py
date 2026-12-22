"""Manual control across api_version 7 and 8: the clock, the preview copy, the echo (#883)."""
import json
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from ha_spark import cli
from ha_spark.api.commands import Command, CommandQueue, CommandResult
from ha_spark.api.contract import IntegrationLink, SiteSnapshot, manual_clock
from ha_spark.api.manual_deadline import manual_deadline, manual_preview
from ha_spark.api.server import AppState, build_app
from ha_spark.config import Settings
from ha_spark.daemon_channel import (
    RESPONSE_UNAVAILABLE,
    DaemonChannel,
    Reply,
    Request,
    submit_socket,
)
from tests.api_helpers import outside_ingress_client

FIXTURES = Path(__file__).parent / "fixtures" / "contract"
NOW = datetime(2026, 10, 24, 12, tzinfo=UTC)
DEADLINE = datetime(2026, 10, 25, 7, tzinfo=UTC)
PREVIEW = "/api/mode/manual-preview"


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


@pytest.mark.parametrize("row", fixture("manual_deadlines"), ids=lambda row: row["case"])
def test_shared_deadlines(row):
    deadline = manual_deadline(row["duration"], datetime.fromisoformat(row["now"]),
                               ZoneInfo(row["zone"]), time.fromisoformat(row["at"]))
    assert (deadline.isoformat() if deadline else None) == row["deadline"]


def link(version=8, owner="integration", **updates):
    snapshot = SiteSnapshot.model_validate(
        fixture("site_snapshot_v8") | {"api_version": version} | updates)
    return IntegrationLink(snapshot, NOW, False, v4=SimpleNamespace(owner=owner))


@pytest.mark.parametrize("row", fixture("manual_deadlines"), ids=lambda row: row["case"])
def test_manual_preview_shared_deadlines(row):
    now = datetime.fromisoformat(row["now"])
    source = replace(link(household_time_zone=row["zone"], manual_until_time=row["at"]),
                     received_at=now)
    preview = manual_preview(source, row["duration"], now)
    assert preview["deadline"] == row["deadline"]
    assert preview["reason"] is None
    if row["deadline"]:
        zone = ZoneInfo(row["zone"])
        local = datetime.fromisoformat(row["deadline"]).astimezone(zone)
        assert preview["zone"] == row["zone"]
        assert preview["local_time"] == local.strftime("%H:%M")
        assert preview["local_date"] == local.date().isoformat()
        assert preview["day"] == ("today" if local.date() == now.astimezone(zone).date()
                                  else "tomorrow")
    else:
        assert all(preview[key] is None for key in ("zone", "local_time", "local_date", "day"))


def test_manual_clock_reads_the_golden():
    assert manual_clock(link(), NOW) == (ZoneInfo("Europe/London"), time(7))


@pytest.mark.parametrize("bad", [
    None, link(version=7), link(owner="addon"), link(owner="pending_addon"),
    replace(link(), skew=True), replace(link(), v4=None), replace(link(), snapshot=None),
    replace(link(), received_at=NOW - timedelta(seconds=91)),
    *(link(household_time_zone=zone) for zone in (
        None, 1, "", "Not/AZone", "Europe", "../etc/passwd", "/etc/passwd", "a\0b", "x" * 65)),
    *(link(manual_until_time=at) for at in (
        None, 7, "", "7:00", "24:00", "07:60", "07:00:00", "07:00\n", "07:00+01:00")),
])
def test_manual_clock_never_guesses(bad):
    assert manual_clock(bad, NOW) is None
    assert manual_preview(bad, "until_tomorrow", NOW)["deadline"] is None
    assert manual_preview(bad, "one_hour", NOW) == {
        "duration": "one_hour", "deadline": (NOW + timedelta(hours=1)).isoformat(),
        "zone": None, "local_time": None, "local_date": None, "day": None, "reason": None,
    }


@pytest.mark.parametrize(("value", "valid"), [
    ("2026-10-31T07:00:00+00:00", True), ("2026-10-31T07:00:00Z", True), (None, True),
    ("2026-10-31T07:00:00", False), (1793430000, False), ("tomorrow", False),
])
def test_manual_payload_expected_deadline(value, valid):
    body = fixture("command_manual")
    body["payload"]["expected_deadline"] = value
    if valid:
        Command.model_validate(body)
    else:
        with pytest.raises(ValueError):
            Command.model_validate(body)
        for op in ({"op": "mode", "target": "manual", "expected_deadline": value},):
            with pytest.raises(ValueError):
                Request.model_validate_json(json.dumps(op))


@pytest.fixture
async def native(tmp_path, monkeypatch):
    """An integration-owned site whose commands get one canned result."""
    monkeypatch.setattr("ha_spark.daemon_channel.resolve_data_dir", lambda _: tmp_path)
    monkeypatch.setattr("ha_spark.api.server._heartbeat_now", lambda: NOW)
    settings = Settings(supervisor_token="unused", db_path=str(tmp_path / "db"))
    async with DaemonChannel(settings) as executor:
        state = AppState(settings, tmp_path / "options.json", executor=executor)
        monkeypatch.setattr(state, "native_status", lambda: {"mode": "protect", "epoch": 4})
        state.commands = CommandQueue("addon")
        state.outcome = {"outcome": "applied"}

        async def result(sequence):
            return CommandResult(session_id="addon", sequence=sequence, **state.outcome)

        monkeypatch.setattr(state.commands, "wait", result)
        executor.native_request = state.native_request
        executor.native_status = state.native_status
        executor.manual_preview = state.manual_preview
        with respx.mock(assert_all_called=False) as mock:
            mock.post(settings.ha_rest_url + "/services/ha_spark/commands_pending").mock(
                return_value=httpx.Response(200, json=[]))
            yield state


def sent(state):
    return [command.payload for command in state.commands.pending.values()]


async def post_mode(state, **body):
    app = build_app(state, ingress_peer="proxy")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app, client=("proxy", 1)),
                                 base_url="http://addon") as client:
        return await client.post("/api/mode", json={
            "target": "manual", "expected_epoch": 4, **body,
        }, headers={"X-Remote-User-Id": "owner-id", "X-HA-Spark-Request": "mode"})


@pytest.mark.parametrize("duration", ["one_hour", "until_tomorrow", "until_resumed"])
async def test_manual_preview_ingress_and_socket_match(native, duration):
    native.integration_link = link()
    with TestClient(build_app(native, ingress_peer="testclient")) as client:
        response = client.get(PREVIEW, params={"duration": duration})
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    reply = await submit_socket(native.settings, "manual_preview", duration=duration)
    assert reply is not None and reply.error is None
    assert reply.manual_preview == response.json() == manual_preview(link(), duration, NOW)
    assert sent(native) == []
    assert native.executor.queue.empty() and native.executor.mode_queue.empty()


@pytest.mark.parametrize(("source", "reason"), [
    (link(version=7), "integration_update_required"),
    (replace(link(), received_at=NOW - timedelta(seconds=91)), "deadline_unknown"),
])
async def test_manual_preview_requires_a_current_v8_clock(native, source, reason):
    native.integration_link = source
    with TestClient(build_app(native, ingress_peer="testclient")) as client:
        response = client.get(PREVIEW, params={"duration": "until_tomorrow"})
    assert response.status_code == 200
    assert response.json()["reason"] == reason
    assert response.json()["deadline"] is None
    assert sent(native) == []


@pytest.mark.parametrize("query", ["", "?duration=private-canary", "?duration=one_hour&duration="])
async def test_manual_preview_invalid_duration_is_not_echoed(native, query):
    native.integration_link = link()
    with TestClient(build_app(native, ingress_peer="testclient")) as client:
        response = client.get(PREVIEW + query)
    assert response.status_code == 400
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == {"error": "invalid duration"}
    assert sent(native) == []


@pytest.mark.parametrize(("peer", "repair", "status", "error"), [
    ("testclient", True, 503, "configuration_repair"),
    ("other", False, 403, "forbidden"),
])
async def test_manual_preview_gates_do_not_read_or_write(native, monkeypatch, peer, repair,
                                                        status, error):
    def forbid_preview(_):
        pytest.fail("preview before ingress gates")

    monkeypatch.setattr(native, "manual_preview", forbid_preview)
    if repair:
        native.settings_service.repair = ["invalid configuration"]
    with TestClient(build_app(native, ingress_peer=peer)) as client:
        response = client.get(PREVIEW, params={"duration": "one_hour"})
    assert response.status_code == status
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == {"error": error}
    assert sent(native) == []


async def test_manual_preview_addon_owned_or_no_executor(native, tmp_path):
    # Use the real ownership check, not the native fixture's status stub.
    state = AppState(native.settings, tmp_path / "options.json", executor=native.executor)
    state.integration_link = link(owner="addon")
    native.executor.manual_preview = state.manual_preview
    with TestClient(build_app(state, ingress_peer="testclient")) as client:
        response = client.get(PREVIEW, params={"duration": "one_hour"})
        assert response.status_code == 400
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json() == {
            "error": "manual control is only available when the integration owns the site",
        }
        reply = await submit_socket(native.settings, "manual_preview", duration="one_hour")
        assert reply is not None and reply.error == "not_available"
        state.executor = None
        response = client.get(PREVIEW, params={"duration": "one_hour"})
        assert response.status_code == 503
        assert response.headers["Cache-Control"] == "no-store"
    assert sent(native) == []


@pytest.mark.parametrize("published", [False, True])
def test_manual_preview_not_served_outside_ingress(tmp_path, published):
    settings = Settings(ha_url="http://ha.test", ha_token="unused", db_path=str(tmp_path / "db"))
    state = AppState(settings, tmp_path / "options.json")
    with outside_ingress_client(state, published) as client:
        if published:
            assert client.get("/agent/context").status_code == 200
        assert client.get(PREVIEW, params={"duration": "one_hour"}).status_code == 404


@pytest.mark.parametrize("fields", [
    {}, {"duration": "private-canary"}, {"duration": "one_hour", "keep_protection": True},
    {"duration": "one_hour", "target": "manual"},
    {"duration": "one_hour", "expected_deadline": None},
    {"duration": "one_hour", "changes": {}},
])
def test_manual_preview_socket_accepts_only_duration(fields):
    with pytest.raises(ValueError):
        Request.model_validate({"op": "manual_preview", **fields})


@pytest.mark.parametrize("route", ["ingress", "socket"])
async def test_expected_deadline_reaches_a_v8_integration(native, route):
    native.integration_link = link()
    if route == "ingress":
        response = await post_mode(native, duration="until_tomorrow",
                                   expected_deadline=DEADLINE.isoformat())
        assert response.status_code == 200
    else:
        reply = await submit_socket(native.settings, "mode", target="manual", expected_epoch=4,
                                    duration="until_tomorrow", expected_deadline=DEADLINE)
        assert reply is not None and reply.error is None
    (payload,) = sent(native)
    assert datetime.fromisoformat(payload["expected_deadline"]) == DEADLINE
    assert payload["duration"] == "until_tomorrow"


async def test_a_missing_expected_deadline_is_not_sent(native):
    native.integration_link = link()
    assert (await post_mode(native, duration="until_tomorrow")).status_code == 200
    assert "expected_deadline" not in sent(native)[0]


@pytest.mark.parametrize("version", [4, 7])
async def test_an_older_integration_is_never_sent_until_tomorrow(native, version):
    native.integration_link = link(version=version)
    for extra in ({}, {"expected_deadline": DEADLINE.isoformat()}):
        response = await post_mode(native, duration="until_tomorrow", **extra)
        assert response.status_code == 400
        assert response.json()["error"] == "integration_update_required"
        assert "update" in response.json()["detail"]
    assert sent(native) == []


@pytest.mark.parametrize("body", [
    {"duration": "one_hour"}, {"duration": "until_resumed"}, {"target": "resume"},
    {"target": "resume", "duration": "until_tomorrow"},
])
async def test_an_older_integration_keeps_every_other_request(native, body):
    native.integration_link = link(version=7)
    response = await post_mode(native, expected_deadline=DEADLINE.isoformat(), **body)
    assert response.status_code == 200
    assert "expected_deadline" not in sent(native)[0]


async def test_a_changed_deadline_is_a_conflict(native):
    native.integration_link = link()
    native.outcome = {"outcome": "refused", "reason": "deadline_changed"}
    response = await post_mode(native, duration="until_tomorrow",
                               expected_deadline=DEADLINE.isoformat())
    assert response.status_code == 409
    assert response.json()["error"] == "deadline_changed"


@pytest.mark.parametrize("answer", ["no", "", None])
async def test_cli_manual_declined_sends_no_command(native, monkeypatch, capsys, answer):
    native.integration_link = link()

    def confirm(prompt):
        assert prompt == "Start manual control? [y/N] "
        assert "until 07:00 tomorrow (2026-10-25, Europe/London)" in capsys.readouterr().out
        if answer is None:
            raise EOFError
        return answer

    monkeypatch.setattr("builtins.input", confirm)
    assert await cli._cmd_mode_set(native.settings, "manual", duration="until_tomorrow") == 2
    assert capsys.readouterr().out == "[REFUSED] not confirmed; nothing was sent\n"
    assert sent(native) == []


@pytest.mark.parametrize(("duration", "label"), [
    ("until_tomorrow", "until 07:00 tomorrow (2026-10-25, Europe/London)"),
    ("one_hour", "for 1 hour (until about 14:00)"), ("until_resumed", "until you resume"),
])
async def test_cli_manual_yes_sends_previewed_deadline_only_for_tomorrow(
    native, monkeypatch, capsys, duration, label,
):
    native.integration_link = link()

    def no_prompt(_):
        pytest.fail("--yes must not prompt")

    monkeypatch.setattr("builtins.input", no_prompt)
    assert await cli._cmd_mode_set(native.settings, "manual", duration=duration, yes=True) == 0
    assert (f"Manual control {label}. Then ha-spark returns to Protect. Car protection stays on."
            in capsys.readouterr().out)
    (payload,) = sent(native)
    assert payload["duration"] == duration
    if duration == "until_tomorrow":
        assert payload["expected_deadline"] == manual_preview(link(), duration, NOW)["deadline"]
    else:
        assert "expected_deadline" not in payload


async def test_cli_manual_no_keep_protection_is_previewed(native, monkeypatch, capsys):
    native.integration_link = link()
    args = cli.build_parser().parse_args(["mode", "manual", "--no-keep-protection"])

    def confirm(_):
        assert "Car protection is off." in capsys.readouterr().out
        return "y"

    monkeypatch.setattr("builtins.input", confirm)
    assert await cli._cmd_mode_set(native.settings, "manual",
                                   keep_protection=not args.no_keep_protection) == 0
    (payload,) = sent(native)
    assert payload["keep_protection"] is False


async def test_cli_manual_in_observe_does_not_preview_or_prompt(native, monkeypatch, capsys):
    submit = AsyncMock(return_value=Reply(authority={"mode": "observe", "epoch": 4}))
    monkeypatch.setattr(cli, "submit_socket", submit)
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("unexpected confirmation"))
    assert await cli._cmd_mode_set(native.settings, "manual") == 2
    assert capsys.readouterr().out == (
        "[REFUSED] manual control needs Protect or Optimise; nothing was sent\n"
    )
    submit.assert_awaited_once_with(native.settings, "authority_status")
    assert sent(native) == []


@pytest.mark.parametrize("bad", [
    {}, {"duration": "until_tomorrow", "deadline": "soon", "reason": None, "local_time": "07:00"},
    {"duration": "until_tomorrow", "deadline": "2026-10-25T07:00:00", "reason": None,
     "local_time": "07:00", "day": "tomorrow", "local_date": "2026-10-25", "zone": "Europe/London"},
    {**manual_preview(link(), "until_tomorrow", NOW), "duration": "one_hour"},
    {**manual_preview(link(), "until_tomorrow", NOW), "local_time": ""},
])
async def test_cli_manual_malformed_preview_sends_no_command(native, monkeypatch, capsys, bad):
    monkeypatch.setattr(native.executor, "manual_preview", lambda _: bad)
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("unexpected confirmation"))
    assert await cli._cmd_mode_set(native.settings, "manual", duration="until_tomorrow") == 2
    assert capsys.readouterr().out == "[REFUSED] preview unavailable; nothing was sent\n"
    assert sent(native) == []


@pytest.mark.parametrize("lost", [None, Reply(error=RESPONSE_UNAVAILABLE)])
async def test_cli_manual_lost_preview_is_read_only(native, monkeypatch, capsys, lost):
    submit = AsyncMock(side_effect=[Reply(authority={"mode": "protect", "epoch": 4}), lost])
    monkeypatch.setattr(cli, "submit_socket", submit)
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("unexpected confirmation"))
    assert await cli._cmd_mode_set(native.settings, "manual") == 2
    assert capsys.readouterr().out == "[REFUSED] preview unavailable; nothing was sent\n"
    assert [call.args[1] for call in submit.await_args_list] == [
        "authority_status", "manual_preview",
    ]


async def test_cli_manual_end_changed_does_not_retry(native, monkeypatch, capsys):
    native.integration_link = link()
    native.outcome = {"outcome": "refused", "reason": "deadline_changed"}
    monkeypatch.setattr("builtins.input", lambda _: " YES ")
    assert await cli._cmd_mode_set(native.settings, "manual", duration="until_tomorrow") == 1
    assert "[REFUSED] deadline_changed" in capsys.readouterr().out
    (payload,) = sent(native)
    assert payload["expected_deadline"] == DEADLINE.isoformat()


async def test_cli_manual_yes_cannot_skip_a_preview_refusal(native, capsys):
    native.integration_link = link(version=7)
    assert await cli._cmd_mode_set(native.settings, "manual", duration="until_tomorrow",
                                   yes=True) == 2
    assert capsys.readouterr().out == "[REFUSED] integration_update_required; nothing was sent\n"
    assert sent(native) == []


@pytest.mark.parametrize("value", ["2026-10-25T07:00:00", 1793430000, "soon"])
async def test_a_malformed_deadline_is_refused_before_anything_is_sent(native, value):
    native.integration_link = link()
    response = await post_mode(native, duration="until_tomorrow", expected_deadline=value)
    assert response.status_code == 400 and sent(native) == []


async def test_cli_mode_refusal_names_what_the_integration_found_missing(
    native, monkeypatch, capsys,
):
    submit = AsyncMock(side_effect=[
        Reply(authority={"mode": "protect", "epoch": 4}),
        Reply(error="preconditions_unmet", reasons=["fallback_valid", "live_session"]),
    ])
    monkeypatch.setattr(cli, "submit_socket", submit)
    assert await cli._cmd_mode_set(native.settings, "optimise") == 1
    assert capsys.readouterr().out == (
        "[REFUSED] preconditions_unmet: fallback_valid; live_session\n")
