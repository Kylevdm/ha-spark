"""In-process test clients for owner ingress and the published API."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from anyio.from_thread import start_blocking_portal
from fastapi.testclient import TestClient

from ha_spark.agent.api_clients import ApiClientStore
from ha_spark.api.server import AppState, build_app
from ha_spark.config import Settings
from tests.authority_helpers import seed_settings

# What HA's ingress proxy and ha-spark's own page send with an owner's config save.
OWNER_CONFIG_HEADERS = {"X-Remote-User-Id": "owner", "X-HA-Spark-Request": "config"}


def owner_client(state: AppState) -> TestClient:
    """A client on the ingress app (peer = TestClient's ``testclient``) saving as an owner."""
    return TestClient(build_app(state, ingress_peer="testclient"), headers=OWNER_CONFIG_HEADERS)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def create_api_token(store: ApiClientStore, name: str = "reader") -> str:
    with start_blocking_portal() as portal:
        return portal.call(store.create, name)


def published_client(
    state: AppState, *, credential_db: Path | None = None, **kwargs: Any,
) -> TestClient:
    db_path = str(credential_db) if credential_db is not None else state.settings.db_path
    store = ApiClientStore(db_path)
    return TestClient(build_app(state, api_clients=store),
                      headers=bearer(create_api_token(store)), **kwargs)


def outside_ingress_client(state: AppState, published: bool) -> TestClient:
    """Test absence on the standalone listener or the enabled published listener."""
    if published:
        state.settings = state.settings.model_copy(update={"agent_surface": "on"})
        return published_client(state)
    return TestClient(build_app(state))


def agent_state(tmp_path: Path, **extra: object) -> AppState:
    values: dict[str, object] = {
        "ha_url": "http://ha.test", "ha_token": "x", "db_path": str(tmp_path / "t.db"),
        "agent_surface": "on", **extra,
    }
    service = seed_settings(tmp_path, settings=Settings(**values))  # type: ignore[arg-type]
    return AppState(service.settings, tmp_path / "options.json", settings_service=service)


MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def mcp_request(client: TestClient, method: str, params: dict | None = None, **headers):
    return client.post("/mcp/", headers={**MCP_HEADERS, **headers}, json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {},
    })


def mcp_result(response) -> dict:
    assert response.status_code == 200
    return json.loads(next(line[6:] for line in response.text.splitlines()
                           if line.startswith("data: ")))["result"]


def mcp_call(client: TestClient, name: str, arguments: dict | None = None) -> dict:
    params = {"name": name, "arguments": arguments or {}}
    return mcp_result(mcp_request(client, "tools/call", params))
