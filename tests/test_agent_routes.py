"""REST reads and the schema on the published API port."""

from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from ha_spark.agent.api_clients import ApiClientStore
from ha_spark.api.server import build_app
from ha_spark.config import Settings
from ha_spark.energy import sources
from ha_spark.energy.models import SLOTS_PER_DAY, LoadForecast
from ha_spark.energy.plan_run import StoredPlanRun, current_plan
from ha_spark.ha.rest import HomeAssistantRest
from tests.api_helpers import (
    OWNER_CONFIG_HEADERS,
    bearer,
    create_api_token,
    published_client,
)
from tests.api_helpers import agent_state as _state
from tests.authority_helpers import settings_bytes
from tests.solar_source_helpers import entities_source


def test_read_route_available(tmp_path: Path) -> None:
    with published_client(_state(tmp_path)) as client:
        assert client.get("/agent/plan").status_code == 200


def test_published_schema_is_exactly_six_get_routes(tmp_path: Path) -> None:
    with published_client(_state(tmp_path)) as client:
        paths = client.get("/openapi.json").json()["paths"]
    assert {path: set(methods) for path, methods in paths.items()} == {
        f"/agent/{name}": {"get"}
        for name in ("plan", "state", "forecast", "predictions", "statistics", "context")
    }


@pytest.mark.parametrize(("method", "path"), [
    ("GET", "/agent/health"), ("POST", "/agent/context"), ("POST", "/agent/run"),
    ("POST", "/agent/config"), ("GET", "/api/health"), ("GET", "/api/plan"),
    ("POST", "/api/config"), ("POST", "/api/mode"), ("POST", "/integration/heartbeat"),
])
@pytest.mark.parametrize("repair", [False, True])
def test_non_read_routes_are_absent_even_with_spoofed_ingress_headers(
    tmp_path: Path, method: str, path: str, repair: bool,
) -> None:
    state = _state(tmp_path)
    if repair:
        state.settings_service.repair = ["configuration unavailable"]
    forged = {**OWNER_CONFIG_HEADERS, "X-Forwarded-For": "proxy"}
    with published_client(state) as client:
        authorization = client.headers.pop("Authorization")
        assert client.request(method, path, headers=forged).status_code == 401
        response = client.request(method, path, headers={**forged, "Authorization": authorization},
                                  content=b"{")
    assert response.status_code == 404


def test_agent_surface_off_denies_agent_routes_and_schema(tmp_path: Path) -> None:
    with published_client(_state(tmp_path, agent_surface="off")) as client:
        for path in ("/agent/plan", "/agent/health", "/agent/context", "/openapi.json"):
            assert client.get(path).status_code == 404
        for path in ("/agent/context", "/agent/run", "/agent/config"):
            assert client.post(path, json={}).status_code == 404


@respx.mock
async def test_forecast_route_serves_the_served_day_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /agent/forecast serves the served day's forecast end to end (#397):
    48 slot-of-day values plus the served day's ISO date -- a 01:00 replan
    inside Sunday night's window answers with Monday's profile, not
    Tuesday's (#200), and never the horizon-order ``load_slots``."""
    frozen = datetime(2026, 1, 12, 1, 0, tzinfo=ZoneInfo("Europe/London"))

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz: object = None) -> "FixedDatetime":
            return cls.fromtimestamp(frozen.timestamp(), tz or UTC)

    async def fake_load(
        _s: Settings, *, lat: float | None = None, lon: float | None = None,
        target: date | None = None,
    ) -> LoadForecast:
        return LoadForecast(
            total_kwh=12.0,
            slots=tuple(float(i) for i in range(SLOTS_PER_DAY)),
            source="slot profile (14d hourly house stats)",
            target_date=target,
        )

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    monkeypatch.setattr(sources, "datetime", FixedDatetime)
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    state = _state(
        tmp_path,
        charge_window_start="23:30",
        charge_window_end="05:30",
        timezone="Europe/London",
    )
    async with HomeAssistantRest(state.settings.ha_rest_url, state.settings.auth_token) as rest:
        run = await current_plan(state.settings, rest, source=entities_source(state.settings))
    monkeypatch.setattr("ha_spark.api.server.datetime", FixedDatetime)
    state.set_plan(run.plan, StoredPlanRun(run, False))
    with published_client(state) as client:
        body = client.get("/agent/forecast").json()

    assert body["date"] == "2026-01-12"  # Monday, the served day
    assert body["slots"] == [float(i) for i in range(SLOTS_PER_DAY)]
    assert body["load_kwh"] == 12.0
    assert body["source"] == "slot profile (14d hourly house stats)"


@pytest.mark.parametrize(
    "updates", [{"min_soc": "not-a-number"}, {"db_path": "TOPSECRET/moved-db.db"}]
)
def test_agent_config_refusal_leaves_options_and_settings_untouched(
    tmp_path: Path, updates: dict[str, object],
) -> None:
    state = _state(tmp_path, min_soc=20.0, octopus_api_key="SECRET_OCTO")
    seeded = settings_bytes(tmp_path)
    with published_client(state) as client:
        resp = client.post("/agent/config", json=updates)
    assert resp.status_code == 404
    assert "not-a-number" not in resp.text
    assert "TOPSECRET" not in resp.text
    assert "SECRET_OCTO" not in resp.text
    assert settings_bytes(tmp_path) == seeded
    assert not (tmp_path / "options.json").exists()
    assert state.settings.min_soc == 20.0
    assert state.settings.db_path == str(tmp_path / "t.db")


def test_every_published_route_requires_the_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing on the published port answers without the bearer, the schema included."""
    from fastapi.routing import APIRoute
    from starlette.routing import Mount

    state = _state(tmp_path)
    store = ApiClientStore(state.settings.db_path)
    token = create_api_token(store)
    now = 1000.0
    monkeypatch.setattr("ha_spark.agent.api_gate.monotonic", lambda: now)
    app = build_app(state, api_clients=store)
    requests: list[tuple[str, str]] = [("GET", "/openapi.json"), ("POST", "/mcp/")]
    for route in app.routes:
        if isinstance(route, APIRoute):
            path = route.path.replace("{", "").replace("}", "")
            requests.extend((method, path) for method in route.methods or ())
        elif isinstance(route, Mount):
            requests.append(("POST", f"{route.path}/"))
    requests.extend([("GET", "/unknown"), ("GET", "/agent/plan/"), ("POST", "/mcp")])
    # Independent peers test pre-routing authentication without tripping backoff.
    for repair in (None, ["configuration unavailable"]):
        now += 300
        monkeypatch.setattr(state.settings_service, "repair", repair)
        for index, (method, path) in enumerate(requests):
            client = TestClient(app, client=(f"peer-{index}-{repair is None}", 50000))
            try:
                response = client.request(method, path, json={}, follow_redirects=False)
                assert response.status_code == 401, (method, path, response.status_code)
                assert response.json() == {"detail": "unauthorized"}
                malformed = client.request(method, path, content=b"{", follow_redirects=False)
                assert malformed.status_code == 401
                assert malformed.json() == response.json()
            finally:
                client.close()
    monkeypatch.setattr(state.settings_service, "repair", None)
    with TestClient(app) as client:
        schema = client.get("/openapi.json", headers=bearer(token))
        assert schema.status_code == 200
        assert "/agent/plan" in schema.json()["paths"]
