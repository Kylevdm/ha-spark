"""Owner credential management is separate from the published read surface."""

import logging
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, call

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from ha_spark.agent.api_clients import ApiClientStore, ApiClientStoreError
from ha_spark.api import server
from ha_spark.daemon_channel import DaemonChannel
from tests.api_helpers import agent_state, bearer, outside_ingress_client, owner_client

PATH = "/api/api-clients"
REVOKE = f"{PATH}/revoke"
POSTS = (PATH, REVOKE)
ROUTES = (("GET", PATH), ("POST", PATH), ("POST", REVOKE))
HEADERS = {"X-HA-Spark-Request": "api_clients"}
NAME = {"name": "jarvis"}
UNAVAILABLE = {"error": "API clients unavailable"}
DUPLICATE = {"error": "client name already exists"}
UNKNOWN = {"error": "unknown API client"}


@pytest.fixture
def state(tmp_path):
    st = agent_state(tmp_path, agent_surface="off")
    st.executor = AsyncMock(spec=DaemonChannel)
    st.executor.authority_status.return_value = {}
    yield st
    assert st.executor.mock_calls == []


def check(response, status):
    assert response.status_code == status
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()


def assert_secret_absent(token, *texts):
    selector = token.split(".")[0]
    if any(token in text or selector in text for text in texts):
        pytest.fail("The API client credential escaped the create response", pytrace=False)


def test_manage_clients_with_surface_off(state, caplog):
    caplog.set_level(logging.DEBUG)
    db = Path(state.settings.db_path)
    with owner_client(state) as client:
        assert check(client.get(PATH), 200) == {
            "agent_surface": "off", "agent_expose_port": False, "clients": [],
        }
        assert check(client.post(REVOKE, headers=HEADERS, json=NAME), 404) == UNKNOWN
        assert not db.exists()
        # The household database may exist before the API clients table does.
        db.touch()
        assert check(client.post(REVOKE, headers=HEADERS, json=NAME), 404) == UNKNOWN
        created = check(client.post(PATH, headers=HEADERS, json=NAME), 200)
        assert set(created) == {"name", "token"}
        assert created["name"] == "jarvis"
        token = created["token"]
        assert isinstance(token, str) and len(token) == 66
        assert check(client.post(PATH, headers=HEADERS, json=NAME), 409) == DUPLICATE
        listing = client.get(PATH)
        (summary,) = check(listing, 200)["clients"]
        assert set(summary) == {
            "name", "level", "created_at", "last_authenticated_at", "revoked_at",
        }
        assert summary["name"] == "jarvis" and summary["level"] == "read"
        assert summary["created_at"] and summary["last_authenticated_at"] is None
        assert summary["revoked_at"] is None
        assert check(client.post(REVOKE, headers=HEADERS, json={"name": "unknown"}), 404) == UNKNOWN
        assert check(client.post(REVOKE, headers=HEADERS, json=NAME), 200) == {"revoked": "jarvis"}
        revoked_listing = client.get(PATH)
        (revoked,) = check(revoked_listing, 200)["clients"]
        assert revoked["revoked_at"]
        assert check(client.post(REVOKE, headers=HEADERS, json=NAME), 200) == {"revoked": "jarvis"}
        assert check(client.get(PATH), 200)["clients"] == [revoked]
        assert check(client.post(PATH, headers=HEADERS, json=NAME), 409) == DUPLICATE
        reads = [client.get(path) for path in ("/api/config", "/", "/static/api_clients.js")]
        assert all(response.status_code == 200 for response in reads)
    assert_secret_absent(token, caplog.text, listing.text, revoked_listing.text,
                         *(response.text for response in reads))


def test_ingress_token_reads_until_revoked(state, caplog):
    caplog.set_level(logging.DEBUG)
    state.settings = state.settings.model_copy(update={
        "agent_surface": "on", "agent_expose_port": True,
    })
    with owner_client(state) as ingress:
        assert check(ingress.get(PATH), 200) == {
            "agent_surface": "on", "agent_expose_port": True, "clients": [],
        }
        token = check(ingress.post(PATH, headers=HEADERS, json=NAME), 200)["token"]
        published = server.build_app(state, api_clients=ApiClientStore(state.settings.db_path))
        with TestClient(published, headers=bearer(token)) as client:
            assert state.executor.mock_calls == []
            assert client.get("/agent/plan").status_code == 200
            assert state.executor.mock_calls == [call.authority_status()]
            state.executor.reset_mock()
            assert check(ingress.get(PATH), 200)["clients"][0]["last_authenticated_at"]
            response = ingress.post(REVOKE, headers=HEADERS, json=NAME)
            assert check(response, 200) == {"revoked": "jarvis"}
            assert client.get("/agent/plan").status_code == 401
    assert_secret_absent(token, caplog.text)


@pytest.mark.parametrize("path", POSTS)
@pytest.mark.parametrize("raw,canary", [
    ("not JSON canary", "canary"),
    ('["canary"]', "canary"),
    ('{"name":"valid","canary":true}', "canary"),
    ('{"name":"canary","name":"valid"}', "canary"),
    ('{"name":{"canary":true}}', "canary"),
    ('{"name":"Canary!"}', "Canary!"),
    ('{"name":"canary\\n"}', "canary"),
    ('{"name":"' + 'z' * 33 + '"}', 'z' * 33),
])
def test_bad_input_is_not_echoed_and_creates_no_db(state, caplog, path, raw, canary):
    caplog.set_level(logging.DEBUG)
    with owner_client(state) as client:
        response = client.post(path, headers={**HEADERS, "Content-Type": "application/json"},
                               content=raw)
    assert check(response, 400) == {"error": "invalid client name"}
    assert canary not in response.text
    assert canary not in caplog.text
    assert not Path(state.settings.db_path).exists()


@pytest.mark.parametrize("method,path", ROUTES)
@pytest.mark.parametrize("published", [False, True])
def test_routes_are_ingress_only(state, method, path, published):
    with outside_ingress_client(state, published) as client:
        if published:
            assert client.get("/agent/context").status_code == 200  # Valid API client token.
        response = client.request(method, path, headers=HEADERS, json=NAME)
        assert response.status_code == 404
        assert response.json() == {"detail": "Not Found"}


def forbid_store(*args, **kwargs):
    pytest.fail("API client store accessed before the request was checked")


@pytest.mark.parametrize("method,path", ROUTES)
@pytest.mark.parametrize("repair,status,error", [
    (True, 503, "configuration_repair"), (False, 403, "forbidden"),
])
def test_repair_and_wrong_peer_never_open_store(
    state, monkeypatch, method, path, repair, status, error,
):
    if repair:
        state.settings_service.repair = ["invalid configuration"]
    monkeypatch.setattr(server, "ApiClientStore", forbid_store)
    monkeypatch.setattr(server, "table_present", forbid_store)
    peer = "testclient" if repair else "supervisor"
    with TestClient(server.build_app(state, ingress_peer=peer)) as client:
        assert check(client.request(method, path, headers={
            **HEADERS, "X-Remote-User-Id": "owner",
        }, json=NAME), status) == {"error": error}
    assert not Path(state.settings.db_path).exists()


@pytest.mark.parametrize("path", POSTS)
@pytest.mark.parametrize("headers,status,error", [
    ({}, 403, "forbidden"),
    ({"X-Remote-User-Id": "owner", "X-HA-Spark-Request": "facts"}, 403, "forbidden"),
    ({"X-Remote-User-Id": "owner", **HEADERS}, 415, "application/json required"),
])
def test_owner_check_precedes_body_read(state, monkeypatch, path, headers, status, error):
    async def forbid_body(*args, **kwargs):
        pytest.fail("Request body read before the owner check")

    monkeypatch.setattr(Request, "stream", forbid_body)
    monkeypatch.setattr(server, "ApiClientStore", forbid_store)
    monkeypatch.setattr(server, "table_present", forbid_store)
    with owner_client(state) as client:
        client.headers.clear()
        response = client.post(path, headers=headers, content="not JSON")
        assert check(response, status) == {"error": error}
    assert not Path(state.settings.db_path).exists()


def test_broken_client_table_answers_unavailable_not_duplicate(state, caplog):
    # A real table with an extra NOT NULL column without a default: only a
    # name conflict is a duplicate, so the route must not answer 409 (#902).
    caplog.set_level(logging.DEBUG)
    db = Path(state.settings.db_path)
    with sqlite3.connect(db) as con:
        con.execute(
            "CREATE TABLE api_clients ("
            "id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, selector TEXT NOT NULL UNIQUE,"
            " salt BLOB NOT NULL, token_hash BLOB NOT NULL, level TEXT NOT NULL,"
            " created_at INTEGER NOT NULL, last_authenticated_at INTEGER, revoked_at INTEGER,"
            " extra BLOB NOT NULL)"
        )
    with owner_client(state) as client:
        response = client.post(PATH, headers=HEADERS, json=NAME)
    assert check(response, 503) == UNAVAILABLE
    with sqlite3.connect(db) as con:
        assert con.execute("SELECT 1 FROM api_clients").fetchone() is None
    assert "NOT NULL" not in response.text + caplog.text


def test_revoke_on_unusable_db_path_is_unavailable(state, tmp_path, caplog):
    # A parent that is a regular file is an unusable store, not an unknown client (#903).
    caplog.set_level(logging.DEBUG)
    blocker = tmp_path / "blocker.db"
    blocker.touch()
    state.settings = state.settings.model_copy(update={"db_path": str(blocker / "ha.db")})
    before = {entry.name for entry in tmp_path.iterdir()}
    with owner_client(state) as client:
        response = client.post(REVOKE, headers=HEADERS, json=NAME)
    assert check(response, 503) == UNAVAILABLE
    assert {entry.name for entry in tmp_path.iterdir()} == before
    assert blocker.read_bytes() == b""
    assert "NotADirectory" not in response.text + caplog.text


@pytest.mark.parametrize("method,path,operation", [
    ("GET", PATH, "list"), ("POST", PATH, "create"), ("POST", REVOKE, "revoke"),
])
@pytest.mark.parametrize("failure", [OSError("canary"), ApiClientStoreError("canary")])
def test_store_failure_is_not_echoed(state, monkeypatch, caplog, method, path, operation, failure):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(server, "table_present", lambda *args: True)
    monkeypatch.setattr(ApiClientStore, operation, AsyncMock(side_effect=failure))
    with owner_client(state) as client:
        response = client.request(method, path, headers=HEADERS, json=NAME)
        assert check(response, 503) == UNAVAILABLE
    assert "canary" not in response.text
    assert "canary" not in caplog.text
    assert not Path(state.settings.db_path).exists()
