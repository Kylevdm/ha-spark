"""The Happy Hour booking reader: settings, request shape, reply validation, result states."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx

from ha_spark.config import Settings, field_metadata
from ha_spark.energy.octopus import (
    HappyHourBooking,
    fetch_happy_hours,
    happy_hour_source,
)
from ha_spark.health import Status, check_happy_hour
from tests.octopus_helpers import token_response

API = "http://backend.test/v1"
GRAPHQL = f"{API}/graphql/"
# The backend endpoint has no token mutation: the token is minted at the public one.
PUBLIC = "http://octo.test/v1"
MINT = f"{PUBLIC}/graphql/"
# The one read-only query the reader may send; anything else is a bug.
QUERY = """
query HappyHours($account: String!) {
  savingSessions { account(accountNumber: $account) {
    joinedEvents { eventId eventType startAt endAt } } }
}
"""
NOW = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)


def _settings(**kw: Any) -> Settings:
    base = dict(
        octopus_backend_api_url=API,
        octopus_api_url=PUBLIC,
        octopus_api_key="sk_test",
        octopus_account_number="A-1234ABCD",
    )
    base.update(kw)
    return Settings(**base)  # type: ignore[arg-type]


def _mock(side_effect: list[Any]) -> respx.Route:
    """Mint the token at the public endpoint, then answer the backend queries."""
    mint, *replies = side_effect
    respx.post(MINT).mock(side_effect=[mint])
    return respx.post(GRAPHQL).mock(side_effect=replies)


def _event(
    event_id: Any, start: Any, end: Any, kind: str = "WEEKEND_HAPPY_HOUR"
) -> dict[str, Any]:
    return {"eventId": event_id, "eventType": kind, "startAt": start, "endAt": end}


def _reply(events: list[Any]) -> httpx.Response:
    return httpx.Response(200, json={"data": {"savingSessions": {"account": {
        "joinedEvents": events,
    }}}})


def _booking(event_id: str, start: str, end: str) -> HappyHourBooking:
    return HappyHourBooking(
        event_id,
        datetime.fromisoformat(start).astimezone(UTC),
        datetime.fromisoformat(end).astimezone(UTC),
    )


BOOKED = ("2026-11-08T11:00:00+00:00", "2026-11-08T12:00:00+00:00")


@respx.mock
async def test_one_booked_hour_is_read(
    octopus_client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="ha_spark.energy.octopus")
    route = _mock([
        token_response(),
        _reply([
            _event(8066, *BOOKED),
            # Other event types are ignored whatever else they hold.
            _event("junk", "not-a-time", "either", kind="TURN_DOWN"),
        ]),
    ])
    reading = await fetch_happy_hours(_settings(), octopus_client, now=NOW)
    assert reading.bookings == (_booking("8066", *BOOKED),)
    assert reading.read_at == NOW
    assert reading.failure is None
    assert not [record for record in caplog.records if record.name == "ha_spark.energy.octopus"]
    # One mint at the public endpoint, then exactly the one read query, with only
    # the account number as a variable, at the backend.
    assert [str(call.request.url) for call in respx.calls] == [MINT, GRAPHQL]
    mint = json.loads(respx.calls[0].request.content)
    assert "obtainKrakenToken" in mint["query"]  # the shared helper's token exchange
    assert set(mint["variables"]) == {"apiKey"}
    assert route.call_count == 1
    body = json.loads(route.calls[0].request.content)
    assert body == {"query": QUERY, "variables": {"account": "A-1234ABCD"}}
    assert "mutation" not in body["query"]
    assert "A-1234ABCD" not in body["query"]
    assert route.calls[0].request.headers["Authorization"] == "jwt-private"


@respx.mock
async def test_adjacent_booked_hours_stay_separate_bookings(
    octopus_client: httpx.AsyncClient,
) -> None:
    _mock([
        token_response(),
        _reply([
            _event(8067, "2026-11-08T12:00:00+00:00", "2026-11-08T13:00:00+00:00"),
            _event(8066, *BOOKED),
        ]),
    ])
    reading = await fetch_happy_hours(_settings(), octopus_client, now=NOW)
    assert reading.bookings == (
        _booking("8066", *BOOKED),
        _booking("8067", "2026-11-08T12:00:00+00:00", "2026-11-08T13:00:00+00:00"),
    )


@respx.mock
async def test_other_event_types_mean_no_booking(octopus_client: httpx.AsyncClient) -> None:
    _mock([
        token_response(),
        _reply([_event("t", *BOOKED, kind="TURN_DOWN")]),
    ])
    reading = await fetch_happy_hours(_settings(), octopus_client, now=NOW)
    assert reading.bookings == ()


@respx.mock
async def test_offered_slots_are_never_returned_as_bookings(
    octopus_client: httpx.AsyncClient,
) -> None:
    # Offered (`events`) slots must never become bookings, even if echoed back.
    offered = {"data": {"savingSessions": {
        "events": [_event(9999, "2026-11-08T14:00:00+00:00", "2026-11-08T15:00:00+00:00")],
        "account": {"joinedEvents": [_event("t", *BOOKED, kind="TURN_DOWN")]},
    }}}
    _mock([token_response(), httpx.Response(200, json=offered)])
    reading = await fetch_happy_hours(_settings(), octopus_client, now=NOW)
    assert reading.bookings == ()


@respx.mock
async def test_a_booking_under_way_is_kept(octopus_client: httpx.AsyncClient) -> None:
    _mock([
        token_response(),
        _reply([_event(8068, "2026-11-01T09:30:00+00:00", "2026-11-01T11:00:00+00:00")]),
    ])
    reading = await fetch_happy_hours(_settings(), octopus_client, now=NOW)
    assert reading.bookings == (
        _booking("8068", "2026-11-01T09:30:00+00:00", "2026-11-01T11:00:00+00:00"),
    )


@respx.mock
async def test_past_booking_is_history_not_a_booking(octopus_client: httpx.AsyncClient) -> None:
    _mock([
        token_response(),
        _reply([
            _event(7001, "2026-10-04T11:00:00+00:00", "2026-10-04T12:00:00+00:00"),
            _event(8066, *BOOKED),
        ]),
    ])
    reading = await fetch_happy_hours(_settings(), octopus_client, now=NOW)
    assert reading.bookings == (_booking("8066", *BOOKED),)


@respx.mock
async def test_one_entry_per_event_id(octopus_client: httpx.AsyncClient) -> None:
    _mock([
        token_response(),
        _reply([
            _event(8066, *BOOKED),
            _event("8066", "2026-11-15T11:00:00+00:00", "2026-11-15T12:00:00+00:00"),
        ]),
    ])
    reading = await fetch_happy_hours(_settings(), octopus_client, now=NOW)
    assert reading.bookings == (_booking("8066", *BOOKED),)


def _booked_payload() -> dict[str, Any]:
    return {"data": {"savingSessions": {"account": {"joinedEvents": [
        _event(8066, *BOOKED),
    ]}}}}


# Marks a field removed from a reply event, for the schema-drift failures.
MISSING = object()


BODY_SENTINEL = "private-response-body"
ERROR_SENTINEL = "private-error-message"


def _failures() -> dict[str, list[Any]]:
    echo = f"sk_test jwt-private A-1234ABCD {BODY_SENTINEL}"
    error = f"{echo} {ERROR_SENTINEL}"
    payload = _booked_payload()
    graphql_errors = httpx.Response(200, json={
        "errors": [{"message": error}], "data": payload["data"],
    })

    def whh(**changes: Any) -> dict[str, Any]:
        """A booked event with fields overridden (``MISSING`` removes a field)."""
        event: dict[str, Any] = {
            "eventId": 8066,
            "eventType": "WEEKEND_HAPPY_HOUR",
            "startAt": BOOKED[0],
            "endAt": BOOKED[1],
        }
        for key, value in changes.items():
            if value is MISSING:
                del event[key]
            else:
                event[key] = value
        return event

    bad_events: dict[str, Any] = {
        "event_not_object": [echo],
        "event_type_missing": [{"eventId": 8066, "startAt": BOOKED[0], "endAt": BOOKED[1]}],
        "event_type_not_string": [whh(eventType=7)],
        "whh_id_missing": [whh(eventId=MISSING)],
        "whh_id_bool": [whh(eventId=True)],
        "whh_id_empty": [whh(eventId="")],
        "whh_id_echo": [whh(eventId="sk_test jwt-private A-1234ABCD")],
        "whh_id_wrong_type": [whh(eventId=80.5)],
        "whh_start_missing": [whh(startAt=MISSING)],
        "whh_end_missing": [whh(endAt=MISSING)],
    }
    responses: dict[str, list[Any]] = {
        "http": [token_response(), httpx.Response(500, text=echo)],
        "auth_401": [token_response(), httpx.Response(401, text=echo)],
        "transport": [token_response(), httpx.ConnectError(error)],
        "not_json": [token_response(), httpx.Response(200, text=echo)],
        "non_dict_reply": [token_response(), httpx.Response(200, json=[echo])],
        "graphql_errors": [token_response(), graphql_errors],
        "graphql_errors_no_data": [token_response(), httpx.Response(200, json={
            "errors": [{"message": error}, {"message": error}],
        })],
        "graphql_errors_not_list": [token_response(), httpx.Response(200, json={
            "errors": error, "data": payload["data"],
        })],
        "data_missing": [token_response(), httpx.Response(200, json={"nope": echo})],
        "data_null": [token_response(), httpx.Response(200, json={"data": None, "errors": None})],
        "saving_sessions_missing": [token_response(), httpx.Response(200, json={"data": {}})],
        "saving_sessions_null": [
            token_response(), httpx.Response(200, json={"data": {"savingSessions": None}}),
        ],
        "account_missing": [
            token_response(), httpx.Response(200, json={"data": {"savingSessions": {}}}),
        ],
        "joined_events_missing": [
            token_response(),
            httpx.Response(200, json={"data": {"savingSessions": {"account": {}}}}),
        ],
        "joined_events_not_list": [
            token_response(),
            httpx.Response(200, json={"data": {"savingSessions": {"account": {
                "joinedEvents": echo,
            }}}}),
        ],
    }
    for name, events in bad_events.items():
        body = _booked_payload()
        body["data"]["savingSessions"]["account"]["joinedEvents"] = events
        responses[name] = [token_response(), httpx.Response(200, json=body)]
    return responses


def _expected_kind(failure: str) -> str:
    if failure.startswith("whh_"):
        return "schema drift"
    return {
        "http": "query HTTP 500",
        "auth_401": "query HTTP 401",
        "transport": "transport error",
        "not_json": "reply not JSON",
        "graphql_errors": "GraphQL errors (1)",
        "graphql_errors_no_data": "GraphQL errors (2)",
    }.get(failure, "reply shape")


def _assert_failed_warning(caplog: pytest.LogCaptureFixture, kind: str) -> None:
    records = [r for r in caplog.records if r.name == "ha_spark.energy.octopus"]
    assert [(r.levelno, r.getMessage()) for r in records] == [
        (logging.WARNING, f"Happy Hour read failed ({kind}); no Happy Hour is planned"),
    ]
    assert records[0].exc_info is None


@pytest.mark.parametrize("failure", sorted(_failures()))
@respx.mock
async def test_bad_replies_fail_the_read_never_raise_never_book(
    octopus_client: httpx.AsyncClient,
    failure: str, caplog: pytest.LogCaptureFixture,
) -> None:
    _mock(_failures()[failure])
    reading = await fetch_happy_hours(_settings(), octopus_client, now=NOW)
    assert reading.bookings is None
    assert reading.read_at == NOW
    kind = _expected_kind(failure)
    assert reading.failure == kind
    _assert_failed_warning(caplog, kind)


@pytest.mark.parametrize("reply, kind", [
    (httpx.Response(503, text=BODY_SENTINEL), "auth request failed"),
    (httpx.ConnectError(ERROR_SENTINEL), "auth request failed"),
    (httpx.Response(200, text=BODY_SENTINEL), "auth request failed"),
    (RecursionError(ERROR_SENTINEL), "auth request failed"),
    (httpx.Response(200, json=[BODY_SENTINEL]), "auth request failed"),
    (httpx.Response(200, json={"data": {}}), "auth request failed"),
    (httpx.Response(200, json={"errors": [{"message": ERROR_SENTINEL}]}), "auth rejected"),
], ids=["http", "transport", "not-json", "too-deep", "shape", "no-token", "rejected"])
@respx.mock
async def test_mint_failure_never_queries_or_books(
    octopus_client: httpx.AsyncClient,
    reply: httpx.Response | Exception, kind: str, caplog: pytest.LogCaptureFixture,
) -> None:
    mint = respx.post(MINT).mock(side_effect=[reply])
    reading = await fetch_happy_hours(_settings(), octopus_client, now=NOW)
    assert mint.call_count == len(respx.calls) == 1
    assert reading.bookings is None
    assert reading.failure == kind
    _assert_failed_warning(caplog, kind)


@pytest.mark.parametrize("start, end", [
    ("2026-11-08T11:00:00", "2026-11-08T12:00:00+00:00"),  # naive: zone never guessed
    (1731050400, "2026-11-08T12:00:00+00:00"),  # numeric: never accepted as a time
    ("Sunday 11am", "2026-11-08T12:00:00+00:00"),
    ("2026-11-08T12:00:00+00:00", "2026-11-08T11:00:00+00:00"),  # end before start
    ("2026-11-08T11:00:00+00:00", "2026-11-08T11:00:00+00:00"),  # end equals start
    ({"iso": "2026-11-08T11:00:00+00:00"}, "2026-11-08T12:00:00+00:00"),
    ("0001-01-01T00:00:00+14:00", "2026-11-08T12:00:00+00:00"),  # before the calendar in UTC
    ("0001-01-01T00:00:00+00:00", "2026-11-08T12:00:00+00:00"),  # unshowable on a local clock
    ("2026-11-08T11:00:00+00:00", "9999-12-31T23:59:59-14:00"),  # past the calendar in UTC
])
@respx.mock
async def test_unusable_times_drop_only_that_booking(
    octopus_client: httpx.AsyncClient, start: Any, end: Any,
) -> None:
    _mock([
        token_response(),
        _reply([
            _event(8066, start, end),
            _event(8067, "2026-11-08T13:00:00+00:00", "2026-11-08T14:00:00+00:00"),
        ]),
    ])
    reading = await fetch_happy_hours(_settings(), octopus_client, now=NOW)
    assert reading.bookings == (
        _booking("8067", "2026-11-08T13:00:00+00:00", "2026-11-08T14:00:00+00:00"),
    )


def test_source_never_depends_on_tariff_provider() -> None:
    assert happy_hour_source(_settings(tariff_provider="fixed")) == "active"
    assert happy_hour_source(_settings(happy_hour_enabled=False)) == "disabled"
    assert happy_hour_source(_settings(octopus_api_key="")) == "not_configured"
    assert happy_hour_source(_settings(octopus_account_number="")) == "not_configured"
    assert happy_hour_source(_settings(octopus_backend_api_url="  ")) == "not_configured"


@pytest.mark.parametrize("kw", [
    {"happy_hour_enabled": False},
    {"octopus_api_key": ""},
    {"octopus_account_number": ""},
    {"octopus_backend_api_url": ""},
])
@respx.mock
async def test_inactive_source_sends_nothing_and_fails_quietly(
    octopus_client: httpx.AsyncClient,
    kw: dict[str, Any], caplog: pytest.LogCaptureFixture,
) -> None:
    reading = await fetch_happy_hours(_settings(**kw), octopus_client, now=NOW)
    assert reading.bookings is None
    assert not respx.calls
    assert reading.failure is None
    assert not [record for record in caplog.records if record.name == "ha_spark.energy.octopus"]


@respx.mock
async def test_the_token_is_minted_at_the_public_endpoint_and_used_at_the_backend(
    octopus_client: httpx.AsyncClient,
) -> None:
    # The backend endpoint dropped `obtainKrakenToken` (live, 2026-11-29): a mint
    # sent there fails every read, so only the query may go to the backend.
    public = respx.post(MINT).mock(side_effect=[token_response()])
    backend = respx.post(GRAPHQL).mock(side_effect=[_reply([_event(8066, *BOOKED)])])
    reading = await fetch_happy_hours(_settings(), octopus_client, now=NOW)
    assert public.call_count == 1
    assert "obtainKrakenToken" in json.loads(public.calls[0].request.content)["query"]
    assert backend.call_count == 1
    assert "obtainKrakenToken" not in json.loads(backend.calls[0].request.content)["query"]
    assert backend.calls[0].request.headers["Authorization"] == "jwt-private"
    assert reading.bookings == (_booking("8066", *BOOKED),)


@respx.mock
async def test_one_shared_token_serves_repeated_reads(octopus_client: httpx.AsyncClient) -> None:
    _mock([
        token_response(), _reply([_event(8066, *BOOKED)]), _reply([_event(8066, *BOOKED)]),
    ])
    await fetch_happy_hours(_settings(), octopus_client, now=NOW)
    await fetch_happy_hours(_settings(), octopus_client, now=NOW)
    assert len(respx.calls) == 3  # one mint, two queries


@respx.mock
async def test_read_time_defaults_to_the_clock(octopus_client: httpx.AsyncClient) -> None:
    _mock([token_response(), _reply([])])
    before = datetime.now(UTC)
    reading = await fetch_happy_hours(_settings(), octopus_client)
    assert before <= reading.read_at <= datetime.now(UTC)


@respx.mock
async def test_a_read_time_with_no_offset_is_replaced_by_the_clock(
    octopus_client: httpx.AsyncClient,
) -> None:
    _mock([token_response(), _reply([_event(8066, *BOOKED)])])
    reading = await fetch_happy_hours(_settings(), octopus_client, now=datetime(2020, 1, 1))
    assert reading.read_at.tzinfo is not None
    assert reading.bookings is not None


@respx.mock
async def test_a_failed_read_logs_one_safe_warning(
    octopus_client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="ha_spark.energy.octopus")
    _mock([token_response(), httpx.Response(500, text="sk_test")])
    await fetch_happy_hours(_settings(), octopus_client, now=NOW)
    _assert_failed_warning(caplog, "query HTTP 500")


@pytest.mark.parametrize(
    "failure",
    ["http", "transport", "not_json", "graphql_errors", "event_not_object", "whh_id_echo"],
)
@respx.mock
async def test_secrets_never_appear_anywhere(
    octopus_client: httpx.AsyncClient,
    failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    replies = _failures()[failure]
    _, second_reply = _failures()[failure]
    _mock([*replies, second_reply])  # the health check reuses the cached token
    settings = _settings()
    reading = await fetch_happy_hours(settings, octopus_client, now=NOW)
    row = await check_happy_hour(settings)
    assert row.status is Status.WARN
    assert row.detail == (
        f"Happy Hour read failed ({_expected_kind(failure)}); no Happy Hour is planned"
    )
    record_args = repr([record.args for record in caplog.records])
    exposed = caplog.text + record_args + repr(reading) + str(reading) + row.detail
    assert "sk_test" not in exposed
    assert "jwt-private" not in exposed
    assert "A-1234ABCD" not in exposed
    assert BODY_SENTINEL not in exposed
    assert ERROR_SENTINEL not in exposed


def test_new_settings_are_addon_owned_and_not_secret() -> None:
    metadata = field_metadata()
    assert metadata["octopus_backend_api_url"] == {
        "owner": "addon", "secret": False, "reload": "live", "display_only": False,
    }
    assert metadata["happy_hour_enabled"] == {
        "owner": "addon", "secret": False, "reload": "live", "display_only": False,
    }
    defaults = Settings()
    assert defaults.octopus_backend_api_url == "https://api.backend.octopus.energy/v1"
    assert defaults.happy_hour_enabled is True


@respx.mock
async def test_offered_slots_are_not_a_fallback_for_no_bookings(
    octopus_client: httpx.AsyncClient,
) -> None:
    offered = {"data": {"savingSessions": {
        "events": [_event(9999, "2026-11-08T14:00:00+00:00", "2026-11-08T15:00:00+00:00")],
        "account": {"joinedEvents": []},
    }}}
    _mock([token_response(), httpx.Response(200, json=offered)])
    reading = await fetch_happy_hours(_settings(), octopus_client, now=NOW)
    assert reading.bookings == ()


@respx.mock
async def test_a_text_id_is_kept_only_when_it_is_digits(octopus_client: httpx.AsyncClient) -> None:
    _mock([token_response(), _reply([_event("8066", *BOOKED)])])
    reading = await fetch_happy_hours(_settings(), octopus_client, now=NOW)
    assert reading.bookings == (_booking("8066", *BOOKED),)


@respx.mock
async def test_a_reply_nested_too_deeply_to_decode_fails_the_read(
    octopus_client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _mock([token_response(), RecursionError(ERROR_SENTINEL)])
    reading = await fetch_happy_hours(_settings(), octopus_client, now=NOW)
    assert reading.bookings is None
    assert reading.failure == "reply not JSON"
    _assert_failed_warning(caplog, "reply not JSON")
