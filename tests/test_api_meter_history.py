"""The ingress meter-history contract, with the real pull and local SQLite store."""

import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx
from fastapi import Request
from fastapi.testclient import TestClient

from ha_spark.api import server
from ha_spark.energy.meter_pull import MeterPullOutcome
from tests.api_helpers import agent_state, outside_ingress_client
from tests.test_meter_pull import API, SECRET, URL, page, reading

PATH = "/api/meter-history"
PULL = f"{PATH}/pull"
ROUTES = (("GET", PATH), ("POST", PULL))
OWNER = {"X-Remote-User-Id": "owner", "X-HA-Spark-Request": "meter_pull"}
SECRETS = (SECRET, "test-point", "test-meter", API)


@pytest.fixture
def state(tmp_path):
    return agent_state(
        tmp_path, octopus_api_url=API, octopus_api_key=SECRET,
        octopus_mpan="test-point", octopus_meter_serial="test-meter",
    )


def check(response, status):
    assert all(secret not in response.text for secret in SECRETS)
    assert response.status_code == status
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()


def ingress(state):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=server.build_app(state, ingress_peer="testclient"), client=("testclient", 1),
        ),
        base_url="http://ingress.test",
    )


@pytest.mark.parametrize("method,path", ROUTES)
@pytest.mark.parametrize("published", [False, True])
def test_only_ingress_serves_meter_history(state, method, path, published):
    with outside_ingress_client(state, published) as client:
        if published:
            assert client.get("/agent/context").status_code == 200
        response = client.request(method, path, headers=OWNER, json={})
    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}
    assert state.meter_pull_task is None


@pytest.mark.parametrize("method,path", ROUTES)
@pytest.mark.parametrize("repair,status,error", [
    (True, 503, "configuration_repair"), (False, 403, "forbidden"),
])
def test_repair_and_wrong_peer_do_not_read_or_start(state, monkeypatch, method, path,
                                                  repair, status, error):
    async def forbid_read(*args, **kwargs):
        pytest.fail("meter store read before the ingress gates")

    monkeypatch.setattr(server, "read_meter_history", forbid_read)
    if repair:
        state.settings_service.repair = ["invalid configuration"]
    app = server.build_app(state, ingress_peer="testclient" if repair else "supervisor")
    with TestClient(app) as client:
        assert check(client.request(method, path, headers=OWNER, json={}), status) == {
            "error": error,
        }
    assert state.meter_pull_task is None
    assert not Path(state.settings.db_path).exists()


@pytest.mark.parametrize("headers,status,error", [
    ({"X-HA-Spark-Request": "meter_pull", "Content-Type": "application/json"}, 403, "forbidden"),
    ({**OWNER, "X-Remote-User-Id": "invalid id"}, 403, "forbidden"),
    ({**OWNER, "X-HA-Spark-Request": "repair_stats"}, 403, "forbidden"),
    (OWNER, 415, "application/json required"),
])
def test_owner_kind_and_media_type_checked_without_body(state, monkeypatch, headers, status, error):
    async def forbid_body(*args, **kwargs):
        pytest.fail("meter pull read the request body")

    monkeypatch.setattr(Request, "stream", forbid_body)
    with TestClient(server.build_app(state, ingress_peer="testclient")) as client:
        assert check(client.post(PULL, headers=headers, content=SECRET), status) == {"error": error}
    assert state.meter_pull_task is None
    assert not Path(state.settings.db_path).exists()


@pytest.mark.parametrize("pressed_first", [True, False])
@respx.mock
async def test_timed_and_pressed_pulls_share_one_slot(state, monkeypatch, pressed_first):
    requested, release = asyncio.Event(), asyncio.Event()
    # The POST uses the real clock; use the requested period rather than inventing a date.
    first = None

    async def blocked(request):
        nonlocal first
        first = datetime.fromisoformat(request.url.params["period_from"])
        requested.set()
        await release.wait()
        return page(reading(first))

    route = respx.get(URL).mock(side_effect=blocked)
    async with ingress(state) as client:
        empty = check(await client.get(PATH), 200)
        assert empty == {
            "configured": True, "running": False, "first_start": None, "latest_start": None,
            "last_attempt": None, "last_success": None, "outcome": None, "interrupted": False,
            "last_press": None,
        }
        assert not await asyncio.to_thread(Path(state.settings.db_path).exists)
        now = datetime.now(UTC)
        if pressed_first:
            assert check(await client.post(PULL, headers=OWNER, json={}), 202) == {
                "status": "running",
            }
            assert not state.start_meter_pull(state.settings, now, pressed=False)
        else:
            assert state.start_meter_pull(state.settings, now, pressed=False)
        task = state.meter_pull_task
        assert task is not None
        try:
            await asyncio.wait_for(requested.wait(), timeout=3)
            running = check(await client.get(PATH), 200)
            assert running["running"] and running["outcome"] == "started"
            assert not running["interrupted"] and running["last_press"] is None
            assert check(await client.post(PULL, headers=OWNER, json={}), 409) == {
                "error": "pull already running",
            }
            assert state.meter_pull_task is task

            read = server.read_meter_history

            async def finish_during_read(db_path):
                history = await read(db_path)
                release.set()
                await asyncio.wait_for(task, timeout=3)
                return history

            monkeypatch.setattr(server, "read_meter_history", finish_during_read)
            done = check(await client.get(PATH), 200)
        finally:
            release.set()
            assert await asyncio.wait_for(task, timeout=3) == MeterPullOutcome.OK
        assert not done["running"] and not done["interrupted"] and done["outcome"] == "ok"
        assert done["first_start"] == first.isoformat()
        assert done["latest_start"] == first.isoformat()
        assert done["last_success"] == done["last_attempt"]
        assert done["last_press"] == (
            {"at": done["last_attempt"], "outcome": "ok"} if pressed_first else None
        )
        assert route.call_count == 1


@respx.mock
async def test_cancelled_press_is_interrupted_and_retry_does_not_fetch(state):
    requested = asyncio.Event()
    requests = []

    async def blocked(request):
        requests.append(request)
        requested.set()
        await asyncio.Event().wait()

    respx.get(URL).mock(side_effect=blocked)
    async with ingress(state) as client:
        check(await client.post(PULL, headers=OWNER, json={}), 202)
        task = state.meter_pull_task
        await asyncio.wait_for(requested.wait(), timeout=3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        interrupted = check(await client.get(PATH), 200)
        assert interrupted["interrupted"] and not interrupted["running"]
        assert interrupted["outcome"] == "started" and interrupted["last_press"] is None
        check(await client.post(PULL, headers=OWNER, json={}), 202)
        assert await state.meter_pull_task == MeterPullOutcome.NOT_DUE
        retry = check(await client.get(PATH), 200)
        assert retry["last_press"]["outcome"] == "not_due"
        assert retry["last_attempt"] == interrupted["last_attempt"]
        assert len(requests) == 1


@respx.mock
async def test_failed_press_only_reports_the_code(state, caplog):
    respx.get(URL).mock(side_effect=httpx.ReadError(SECRET))
    async with ingress(state) as client, asyncio.timeout(3):
        with caplog.at_level(logging.WARNING):
            check(await client.post(PULL, headers=OWNER, json={}), 202)
            assert await state.meter_pull_task == MeterPullOutcome.REQUEST_FAILED
            result = check(await client.get(PATH), 200)
    assert result["last_press"] == {"at": result["last_attempt"], "outcome": "request_failed"}
    assert result["outcome"] == "request_failed"
    assert not result["running"]
    assert all(secret not in caplog.text for secret in SECRETS)


async def test_unreadable_store_is_not_empty_history(state):
    await asyncio.to_thread(Path(state.settings.db_path).write_text, SECRET)
    async with ingress(state) as client:
        assert check(await client.get(PATH), 503) == {"error": "meter history unavailable"}


async def test_unconfigured_press_result_is_reported_without_writing(state):
    state.settings = state.settings.model_copy(update={"octopus_api_key": ""})
    async with ingress(state) as client:
        check(await client.post(PULL, headers=OWNER, json={}), 202)
        assert await state.meter_pull_task == MeterPullOutcome.NOT_CONFIGURED
        result = check(await client.get(PATH), 200)
        assert not result["configured"] and result["outcome"] is None
        assert result["last_press"]["outcome"] == "not_configured"
    assert not await asyncio.to_thread(Path(state.settings.db_path).exists)
