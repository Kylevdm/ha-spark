"""Household facts through the real listener, store and owner-request gate."""

import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, call

import pytest
from starlette.requests import Request

from ha_spark.api import server
from ha_spark.daemon_channel import Reply
from ha_spark.energy import forecast
from ha_spark.energy.context import ContextStore
from tests.api_helpers import agent_state, outside_ingress_client, owner_client

HEADERS = {"X-HA-Spark-Request": "facts"}
PATH = "/api/facts"
REMOVE = "/api/facts/remove"
ROUTES = [("GET", PATH), ("POST", PATH), ("POST", REMOVE)]
NOTE = "fact-note-canary <b>not markup</b>"
NOW = datetime(2026, 1, 15, 23, 30, tzinfo=UTC)
TODAY = "2026-01-16"  # Already tomorrow on the household clock in Berlin.
FACT = {"kind": "low_usage", "start_date": TODAY, "end_date": TODAY, "note": NOTE}


@pytest.fixture
def state(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(server, "datetime", Clock)
    monkeypatch.setattr(forecast, "datetime", Clock)
    state = agent_state(tmp_path, timezone="Europe/Berlin", away_load_factor=0.7,
                        load_model="median")
    state.executor = AsyncMock()
    state.executor.submit.return_value = Reply(operating_mode="observe")
    return state


@pytest.fixture(autouse=True)
def stats(monkeypatch):
    mock = AsyncMock(return_value=[])
    monkeypatch.setattr(forecast, "statistics_during_period", mock)
    return mock


def check(response, status):
    assert response.status_code == status, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()


def add(client, **overrides):
    return check(client.post(PATH, headers=HEADERS, json=FACT | overrides), 200)


def test_add_list_and_remove_without_pruning_other_facts(state, stats, caplog):
    caplog.set_level("INFO")
    with owner_client(state) as client:
        added = add(client)
        assert added["replan"]["outcome"] == "computed_only"
        state.executor.submit.assert_awaited_once_with("replan", ingress_user="owner")
        past = add(client, start_date="2026-01-14", end_date="2026-01-15")
        next_fact = add(client, kind="guests", start_date="2026-01-17", end_date="2026-01-18")
        data = check(client.get(PATH), 200)
        assert data["today"] == TODAY
        assert data["guests_factor"] == 1.3
        assert not data["away_learned"]
        assert [fact["when"] for fact in data["facts"]] == ["past", "current", "upcoming"]
        assert data["facts"][1] == FACT | {
            "id": added["id"], "source": "ingress", "factor": 0.6, "when": "current",
        }
        removed = check(client.post(REMOVE, headers=HEADERS, json={"id": added["id"]}), 200)
        assert removed == {"removed": added["id"], "replan": added["replan"]}
        assert [fact["id"] for fact in check(client.get(PATH), 200)["facts"]] == [
            past["id"], next_fact["id"],
        ]
        assert check(client.post(REMOVE, headers=HEADERS, json={"id": added["id"]}), 404) == {
            "error": "no such fact",
        }
        assert check(client.post(REMOVE, headers=HEADERS, json={"id": past["id"]}), 200)[
            "removed"
        ] == past["id"]
        assert [fact["id"] for fact in check(client.get(PATH), 200)["facts"]] == [next_fact["id"]]
    assert state.executor.submit.await_args_list == [call("replan", ingress_user="owner")] * 5
    stats.assert_not_called()
    assert NOTE not in caplog.text


@pytest.mark.parametrize("path,content,error", [
    (PATH, "{", "invalid fact"),
    (PATH, "[]", "invalid fact"),
    (PATH, '{"kind":"canary_value","start_date":"2026-01-16","end_date":"2026-01-16"}',
     "invalid fact"),
    (PATH, '{"kind":"away","start_date":"2026-01-16","end_date":"2026-05-16"}',
     "invalid fact"),
    (PATH, '{"kind":"low_usage","start_date":"2026-01-16","end_date":"2026-01-16",'
           '"factor":NaN}', "invalid fact"),
    (PATH, '{"kind":"away","start_date":"2026-01-16","end_date":"2026-01-16",'
           '"extra":"canary_value"}', "invalid fact"),
    (REMOVE, "{", "invalid fact id"),
    (REMOVE, "[]", "invalid fact id"),
    (REMOVE, '{"id":1,"extra":"canary_value"}', "invalid fact id"),
    (REMOVE, '{"id":1,"id":2}', "invalid fact id"),
    (REMOVE, '{"id":true}', "invalid fact id"),
    (REMOVE, '{"id":9223372036854775808}', "invalid fact id"),
    (REMOVE, '{"id":0}', "invalid fact id"),
    (REMOVE, '{"id":1.0}', "invalid fact id"),
    (REMOVE, '{"id":"1"}', "invalid fact id"),
])
def test_invalid_input_never_creates_a_database_or_submits(state, path, content, error, caplog):
    with owner_client(state) as client:
        response = client.post(path, content=content, headers={
            **HEADERS, "Content-Type": "application/json",
        })
        assert check(response, 400) == {"error": error}
    assert "canary_value" not in caplog.text
    assert not Path(state.settings.db_path).exists()
    state.executor.submit.assert_not_called()


@pytest.mark.parametrize("has_db", [False, True])
def test_missing_store_or_table_is_empty_and_stays_that_way(state, has_db, stats):
    path = Path(state.settings.db_path)
    if has_db:
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE unrelated (id INTEGER)")
    before = path.read_bytes() if has_db else None
    with owner_client(state) as client:
        assert check(client.get(PATH), 200) == {
            "today": TODAY, "away_factor": 0.7, "away_learned": False,
            "guests_factor": 1.3, "facts": [],
        }
        assert check(client.post(REMOVE, headers=HEADERS, json={"id": 1}), 404) == {
            "error": "no such fact",
        }
    assert path.exists() == has_db
    if has_db:
        assert path.read_bytes() == before
    state.executor.submit.assert_not_called()
    stats.assert_not_called()


def test_unreadable_store_is_not_empty_and_changes_fail(state, stats, caplog):
    path = Path(state.settings.db_path)
    path.write_bytes(b"not a DB, store-canary")
    with owner_client(state) as client:
        for response in (client.get(PATH), client.post(PATH, headers=HEADERS, json=FACT),
                         client.post(REMOVE, headers=HEADERS, json={"id": 1})):
            assert check(response, 503) == {"error": "facts unavailable"}
    assert "store-canary" not in caplog.text
    assert NOTE not in caplog.text
    assert path.read_bytes() == b"not a DB, store-canary"
    state.executor.submit.assert_not_called()
    stats.assert_not_called()


def test_remove_on_unusable_db_path_is_unavailable(state, tmp_path, caplog):
    # A parent that is a regular file is an unusable store, not a missing fact (#903).
    blocker = tmp_path / "blocker.db"
    blocker.touch()
    state.settings = state.settings.model_copy(update={"db_path": str(blocker / "ha.db")})
    before = {entry.name for entry in tmp_path.iterdir()}
    with owner_client(state) as client:
        response = client.post(REMOVE, headers=HEADERS, json={"id": 1})
    assert check(response, 503) == {"error": "facts unavailable"}
    assert {entry.name for entry in tmp_path.iterdir()} == before
    assert blocker.read_bytes() == b""
    assert "NotADirectory" not in response.text + caplog.text
    state.executor.submit.assert_not_called()


@pytest.mark.parametrize("history", ["learned", "failure", "too thin"])
def test_away_effect_matches_forecast_learning_or_fallback(state, stats, history, caplog):
    if history == "learned":
        start = datetime(2025, 12, 28, 23, tzinfo=UTC)
        stats.return_value = [
            {"start": (start + timedelta(days=day, hours=hour)).timestamp() * 1000,
             "change": 0.4 if 7 <= day <= 9 else 1.0}
            for day in range(17) for hour in range(24)
        ]
    elif history == "failure":
        stats.side_effect = RuntimeError("statistics-error-canary")
    with owner_client(state) as client:
        add(client, kind="away", start_date="2026-01-05", end_date="2026-01-07")
        add(client, kind="away")
        data = check(client.get(PATH), 200)
    expected = 0.4 if history == "learned" else 0.7
    assert data["away_learned"] == (history == "learned")
    assert data["away_factor"] == pytest.approx(expected)
    assert [fact["factor"] for fact in data["facts"]] == pytest.approx([expected, expected])
    stats.assert_awaited_once()
    assert stats.call_args.kwargs["period"] == "hour"
    assert "statistics-error-canary" not in caplog.text
    if history == "learned":
        stats.reset_mock()
        load = asyncio.run(
            forecast.predict_home_load(state.settings, target=date.fromisoformat(TODAY))
        )
        assert load.total_kwh == pytest.approx(24 * data["away_factor"])
        stats.assert_awaited_once()
        assert stats.call_args.kwargs["period"] == "hour"


def test_non_finite_legacy_factors_become_null(state):
    async def seed():
        async with ContextStore(state.settings.db_path) as store:
            for factor in (float("inf"), float("-inf"), float("nan")):
                await store.add("low_usage", NOW.date(), NOW.date(), factor=factor)

    asyncio.run(seed())
    with owner_client(state) as client:
        data = check(client.get(PATH), 200)
    assert [fact["factor"] for fact in data["facts"]] == [None, None, None]


@pytest.mark.parametrize("removing", [False, True])
@pytest.mark.parametrize("problem,expected", [
    ("error", {"error": "replan failed"}),
    ("timeout", {"error": "pending", "detail": "request queued; reload the plan",
                 "outcome": "pending"}),
    ("exception", {"error": "replan failed"}),
    ("no executor", {"error": "no daemon executor"}),
])
def test_change_survives_replan_failure(state, monkeypatch, caplog, removing, problem, expected):
    async def slow(*args, **kwargs):
        await asyncio.sleep(10)
        pytest.fail("Expected request to time out")

    with owner_client(state) as client:
        if removing:
            fact_id = add(client)["id"]
        submit = state.executor.submit
        submit.reset_mock()
        if problem == "no executor":
            state.executor = None
        elif problem == "error":
            submit.return_value = Reply(error=NOTE)
        elif problem == "timeout":
            monkeypatch.setattr(server, "_MODE_REPLY_TIMEOUT_S", 0.01)
            submit.side_effect = slow
        else:
            submit.side_effect = RuntimeError(NOTE)
        if removing:
            response = client.post(REMOVE, headers=HEADERS, json={"id": fact_id})
            assert check(response, 200) == {"removed": fact_id, "replan": expected}
            assert check(client.get(PATH), 200)["facts"] == []
        else:
            response = client.post(PATH, headers=HEADERS, json=FACT)
            result = check(response, 200)
            assert result["replan"] == expected
            assert [fact["id"] for fact in check(client.get(PATH), 200)["facts"]] == [result["id"]]
        assert NOTE not in response.text
    if problem == "no executor":
        submit.assert_not_called()
    else:
        submit.assert_awaited_once_with("replan", ingress_user="owner")
    assert NOTE not in caplog.text


@pytest.mark.parametrize("method,path", ROUTES)
@pytest.mark.parametrize("published", [False, True])
def test_facts_are_ingress_only(state, method, path, published):
    with outside_ingress_client(state, published) as client:
        if published:
            assert client.get("/agent/context").status_code == 200  # The token works.
        assert client.request(method, path, headers=HEADERS, json=FACT).status_code == 404
    state.executor.submit.assert_not_called()


@pytest.mark.parametrize("method,path", ROUTES)
def test_configuration_repair_does_not_read_or_write(state, monkeypatch, method, path):
    state.settings_service.repair = ["invalid configuration"]
    for name in ("read_context", "save_fact", "table_present"):
        def forbidden(*args, **kwargs):
            pytest.fail("Fact storage accessed during repair")

        monkeypatch.setattr(server, name, forbidden)
    with owner_client(state) as client:
        response = client.request(method, path, headers=HEADERS,
                                  json=FACT if path == PATH else {"id": 1})
        assert check(response, 503) == {"error": "configuration_repair"}
    assert not Path(state.settings.db_path).exists()
    state.executor.submit.assert_not_called()


@pytest.mark.parametrize("path", [PATH, REMOVE])
@pytest.mark.parametrize("headers,status", [({}, 403), (HEADERS, 415)])
def test_owner_check_precedes_body_read(state, monkeypatch, path, headers, status):
    async def forbidden(*args, **kwargs):
        pytest.fail("Request body read before the owner check")

    monkeypatch.setattr(Request, "stream", forbidden)
    with owner_client(state) as client:
        check(client.post(path, headers=headers, content="not JSON"), status)
    assert not Path(state.settings.db_path).exists()
    state.executor.submit.assert_not_called()
