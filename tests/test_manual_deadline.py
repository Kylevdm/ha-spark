"""Manual control across api_version 7 and 8: the clock, the preview copy, the echo (#883)."""
import json
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from ha_spark.api.commands import Command, CommandQueue, CommandResult
from ha_spark.api.contract import IntegrationLink, SiteSnapshot, manual_clock
from ha_spark.api.manual_deadline import manual_deadline
from ha_spark.api.server import AppState, build_app
from ha_spark.config import Settings
from ha_spark.daemon_channel import DaemonChannel, Request, submit_socket

FIXTURES = Path(__file__).parent / "fixtures" / "contract"
NOW = datetime(2026, 10, 24, 12, tzinfo=UTC)
DEADLINE = datetime(2026, 10, 25, 7, tzinfo=UTC)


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


@pytest.mark.parametrize("value", ["2026-10-25T07:00:00", 1793430000, "soon"])
async def test_a_malformed_deadline_is_refused_before_anything_is_sent(native, value):
    native.integration_link = link()
    response = await post_mode(native, duration="until_tomorrow", expected_deadline=value)
    assert response.status_code == 400 and sent(native) == []
