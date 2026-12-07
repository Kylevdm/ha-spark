"""The `health` Happy Hour row: five states, household-clock times, no secrets."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from ha_spark import health
from ha_spark.config import Settings
from ha_spark.energy import octopus
from ha_spark.energy.models import FreeSession
from ha_spark.energy.session_allowance import GridImport, SessionAllowanceCounter
from ha_spark.health import Status, check_happy_hour
from tests.octopus_helpers import token_response

API = "http://backend.test/v1"
GRAPHQL = f"{API}/graphql/"
# The backend endpoint has no token mutation: the token is minted at the public one.
PUBLIC = "http://octo.test/v1"
ECHO = "sk_test jwt-private A-1234ABCD"


def _settings(**kw: Any) -> Settings:
    base = dict(
        octopus_backend_api_url=API,
        octopus_api_url=PUBLIC,
        octopus_api_key="sk_test",
        octopus_account_number="A-1234ABCD",
        timezone="Europe/London",
    )
    base.update(kw)
    return Settings(**base)  # type: ignore[arg-type]


def _mock(side_effect: list[Any]) -> None:
    """Mint the token at the public endpoint, then answer the backend queries."""
    mint, *replies = side_effect
    respx.post(f"{PUBLIC}/graphql/").mock(side_effect=[mint])
    respx.post(GRAPHQL).mock(side_effect=replies)


def _future_hour(hour: int) -> tuple[datetime, datetime]:
    day = (datetime.now(UTC) + timedelta(days=7)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )
    return day, day + timedelta(hours=1)


def _event(event_id: Any, start: datetime, end: datetime) -> dict[str, Any]:
    return {
        "eventId": event_id,
        "eventType": "WEEKEND_HAPPY_HOUR",
        "startAt": start.isoformat(),
        "endAt": end.isoformat(),
    }


def _reply(events: list[dict[str, Any]]) -> httpx.Response:
    return httpx.Response(200, json={"data": {"savingSessions": {"account": {
        "joinedEvents": events,
    }}}})


@respx.mock
async def test_disabled_is_ok_and_sends_nothing() -> None:
    row = await check_happy_hour(_settings(happy_hour_enabled=False))
    assert (row.name, row.status, row.detail) == ("Happy Hour", Status.OK, "disabled")
    assert not respx.calls


async def test_not_configured_names_the_missing_setting_kind() -> None:
    # Default settings: no Octopus credentials (the backend URL has its default).
    row = await check_happy_hour(Settings())
    assert row.status is Status.OK
    assert "not configured" in row.detail
    for kind in ("Octopus API key", "Octopus account number"):
        assert kind in row.detail


@pytest.mark.parametrize("kw, kind", [
    ({"octopus_backend_api_url": ""}, "Octopus backend endpoint"),
    ({"octopus_api_key": ""}, "Octopus API key"),
    ({"octopus_account_number": ""}, "Octopus account number"),
])
@respx.mock
async def test_not_configured_names_only_what_is_missing(kw: dict[str, Any], kind: str) -> None:
    row = await check_happy_hour(_settings(**kw))
    assert row.status is Status.OK
    assert "not configured" in row.detail
    assert kind in row.detail
    assert not respx.calls


@respx.mock
async def test_read_failed_warns_and_leaks_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    _mock([
        token_response(), httpx.Response(500, text=ECHO + " http://backend.test"),
    ])
    row = await check_happy_hour(_settings())
    assert row.name == "Happy Hour"
    assert row.status is Status.WARN
    assert row.detail.endswith("no Happy Hour is planned")
    assert row.detail == "Happy Hour read failed (query HTTP 500); no Happy Hour is planned"
    # The detail holds no secret and no endpoint; httpx itself logs request
    # URLs at INFO, so the log is swept for credentials only.
    secrets = ("sk_test", "jwt-private", "A-1234ABCD")
    for secret in secrets:
        assert secret not in row.detail
        assert secret not in caplog.text
    assert "backend.test" not in row.detail


@respx.mock
async def test_no_booking_is_ok() -> None:
    _mock([token_response(), _reply([])])
    row = await check_happy_hour(_settings())
    assert row.status is Status.OK
    assert "no booking" in row.detail
    assert "8066" not in row.detail


@respx.mock
async def test_booked_lists_times_on_the_household_clock() -> None:
    first_start, first_end = _future_hour(11)
    second_start, second_end = _future_hour(12)
    _mock([token_response(), _reply([
        _event(8066, first_start, first_end),
        _event(8067, second_start, second_end),
    ])])
    row = await check_happy_hour(_settings())
    assert row.status is Status.OK
    tz = ZoneInfo("Europe/London")
    expected = (
        f"{first_start.astimezone(tz):%Y-%m-%d %H:%M}-{first_end.astimezone(tz):%H:%M}",
        f"{second_start.astimezone(tz):%Y-%m-%d %H:%M}-{second_end.astimezone(tz):%H:%M}",
    )
    for when in expected:
        assert when in row.detail
    assert "8066" not in row.detail  # event ids stay out of the detail


@pytest.mark.parametrize("seed_underway", [True, False])
@respx.mock
async def test_health_names_the_status_of_each_booking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed_underway: bool,
) -> None:
    start = datetime(2026, 6, 13, 10, tzinfo=UTC)
    now = start + timedelta(minutes=40)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return now.astimezone(tz)

    monkeypatch.setattr(health, "datetime", Clock)
    # Keep the supplier parser's clock aligned with the fixed health time.
    monkeypatch.setattr(octopus, "datetime", Clock)
    settings = _settings(
        ha_url="http://ha.test", ha_token="private", db_path=str(tmp_path / "db"),
        happy_hour_import_entity="sensor.smart_import",
    )
    hours = [start + timedelta(hours=i) for i in range(4)]
    _mock([token_response(), _reply([
        _event(8066 + i, hours[i], hours[i + 1]) for i in range(3)
    ])])
    meter = respx.get("http://ha.test/api/states/sensor.smart_import")
    meter.respond(200, json={
        "entity_id": "sensor.smart_import", "state": "104", "last_reported": now.isoformat(),
        "attributes": {"unit_of_measurement": "kWh"},
    })
    counter = SessionAllowanceCounter.from_settings(settings)
    if seed_underway:
        await counter.update(
            [FreeSession("happy_hour", "8066", hours[0], hours[1])],
            reading=GridImport(100, start), reason=None, now=start,
        )
    saved = start + timedelta(minutes=30)
    await counter.update(
        [FreeSession("happy_hour", "8067", hours[1], hours[2])],
        reading=GridImport(103, saved), reason=None, now=saved,
    )
    row = await check_happy_hour(settings)
    status = ("underway: 12.00 kWh remaining" if seed_underway
              else "allowance unusable: no trustworthy start baseline")
    assert f"2026-06-13 11:00: {status}" in row.detail
    assert "2026-06-13 12:00: baseline saved at 2026-06-13 11:30" in row.detail
    assert "2026-06-13 13:00: no baseline yet" in row.detail
    assert "sensor.smart_import" not in row.detail
    assert "8066" not in row.detail


@respx.mock
async def test_run_health_runs_the_happy_hour_check(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Isolate the new row from every other probe, as the other run_health tests do.
    from ha_spark import health

    for name in dir(health):
        if name.startswith("check_") and name != "check_happy_hour":
            stub = health.CheckResult(name, health.Status.OK, "")
            monkeypatch.setattr(health, name, AsyncMock(return_value=stub))
    monkeypatch.setattr(health, "check_entity_config", lambda _: health.CheckResult(
        "Stub", health.Status.OK, ""
    ))
    monkeypatch.setattr(health, "check_hold_release", lambda _: [])
    monkeypatch.setattr(health, "check_discharge_ceiling", lambda *_: [])
    monkeypatch.setattr(health, "check_evidence_freshness", AsyncMock(return_value=[]))
    start, end = _future_hour(11)
    _mock([token_response(), _reply([_event(8066, start, end)])])
    rows = await health.run_health(_settings(db_path=str(tmp_path / "db")))
    row = next(r for r in rows if r.name == "Happy Hour")
    assert row.status is Status.OK
    tz = ZoneInfo("Europe/London")
    assert f"{start.astimezone(tz):%Y-%m-%d %H:%M}-{end.astimezone(tz):%H:%M}" in row.detail
