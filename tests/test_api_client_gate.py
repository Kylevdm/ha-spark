"""Published-port credential and request isolation at the build_app seam."""

import ast
import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from ha_spark.agent import api_audit, api_clients, api_gate, exposure
from ha_spark.agent.api_clients import ApiClientStore
from ha_spark.api.server import build_app
from tests.api_helpers import (
    MCP_HEADERS,
    agent_state,
    bearer,
    create_api_token,
    mcp_request,
    mcp_result,
)


def test_published_auth_precedes_routing(tmp_path: Path) -> None:
    state = agent_state(tmp_path)
    with TestClient(build_app(state, api_clients=ApiClientStore(state.settings.db_path))) as client:
        for path in ("/openapi.json", "/agent/plan/", "/unknown", "/mcp", "/mcp/"):
            reply = client.post(path, content=b"{", follow_redirects=False)
            assert reply.status_code == 401
            assert reply.json() == {"detail": "unauthorized"}
            assert reply.headers["WWW-Authenticate"] == "Bearer"
    assert not Path(state.settings.db_path).exists()


async def test_published_port_refuses_unknown_scope(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    state = agent_state(tmp_path)
    app = build_app(state, api_clients=ApiClientStore(state.settings.db_path))
    receive, send = AsyncMock(), AsyncMock()
    await app({"type": "unknown"}, receive, send)
    receive.assert_not_awaited()
    send.assert_not_awaited()
    assert caplog.record_tuples == [(
        api_audit.__name__, logging.WARNING,
        "API client denied: client=unknown reason=request_refused",
    )]


@pytest.mark.parametrize(("method", "path"), [
    ("PUT", "/mcp"), ("GET", "/mcp?x=1"), ("GET", "/agent/plan/"),
])
def test_published_path_variants_are_refused_without_redirects(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
    method: str, path: str,
) -> None:
    monkeypatch.setattr(api_clients, "time_ns", lambda: 1_000_000_000)
    monkeypatch.setattr(api_gate, "monotonic", lambda: 1000.0)
    state = agent_state(tmp_path)
    store = ApiClientStore(state.settings.db_path)
    token = create_api_token(store)
    with TestClient(build_app(state, api_clients=store)) as client:
        unauthenticated = client.request(method, path, follow_redirects=False)
        assert unauthenticated.status_code == 401
        reply = client.request(method, path, headers=bearer(token), follow_redirects=False)
        assert reply.status_code == 404
        assert reply.json() == {"detail": "Not Found"}
        assert "Location" not in reply.headers
    assert (api_audit.__name__, logging.WARNING,
            "API client denied: client=reader reason=request_refused") in caplog.record_tuples


@pytest.mark.parametrize("peer", [None, "testclient"])
def test_agent_is_unmounted_off_published_port(tmp_path: Path, peer: str | None) -> None:
    with TestClient(build_app(agent_state(tmp_path), ingress_peer=peer)) as client:
        assert client.get("/agent/plan").status_code == 404
        for path in ("/mcp", "/mcp/"):
            assert client.post(path, follow_redirects=False).status_code == 404


def test_bearer_rejections_are_uniform(tmp_path: Path) -> None:
    state = agent_state(tmp_path)
    store = ApiClientStore(state.settings.db_path)
    token = create_api_token(store)
    selector, secret = token.split(".")
    near_miss = selector + "." + ("A" if secret[0] != "A" else "B") + secret[1:]
    with TestClient(build_app(state, api_clients=store)) as client:
        assert client.get("/agent/plan", headers=bearer(token)).status_code == 200
        bad_headers = (
            bearer(near_miss), bearer(""), bearer("invalid"),
            {"Authorization": b"Bearer \xff"},
            [("Authorization", f"Bearer {token}"), ("Authorization", "Bearer wrong")],
        )
        for headers in bad_headers:
            denied = client.get("/agent/plan", headers=headers)
            assert denied.status_code == 401
            assert denied.json() == {"detail": "unauthorized"}
            assert denied.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize("corruption", ["level", "unreadable", "missing"])
def test_bad_credential_store_denies_even_the_created_token(
    tmp_path: Path, corruption: str,
) -> None:
    state = agent_state(tmp_path)
    store = ApiClientStore(state.settings.db_path)
    token = create_api_token(store)
    with TestClient(build_app(state, api_clients=store)) as client:
        assert client.get("/openapi.json", headers=bearer(token)).status_code == 200
        if corruption == "level":
            with closing(sqlite3.connect(store.path)) as conn, conn:
                conn.execute("UPDATE api_clients SET level = ?", ("unknown",))
        elif corruption == "unreadable":
            store.path.write_bytes(b"not a database")
        else:
            store.path.unlink()
        denied = client.get("/openapi.json", headers=bearer(token))
    assert denied.status_code == 401
    assert denied.json() == {"detail": "unauthorized"}


def test_interleaved_rest_mcp_principals_revocation_and_canaries(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level("DEBUG")
    upstream = ("octopus-secret-canary", "axle-secret-canary", "ha-secret-canary")
    retired = "retired-token-canary"
    state = agent_state(tmp_path, octopus_api_key=upstream[0], axle_api_key=upstream[1],
                        ha_token=upstream[2])
    store = ApiClientStore(state.settings.db_path)
    tokens = [create_api_token(store, name) for name in ("dashboard", "script")]
    auth_a, auth_b = map(bearer, tokens)
    app = build_app(state, api_clients=store)
    with TestClient(app) as client:
        responses = [
            client.get("/agent/plan", headers=auth_a),
            mcp_request(client, "tools/list", **auth_b),
            client.get("/agent/health", headers=auth_a),
            mcp_request(client, "tools/call", {"name": tokens[0]}, **auth_b),
            client.get("/agent/health", headers=auth_b),
            mcp_request(client, "tools/call", {"name": "get_health"}, **auth_a),
        ]
        assert [reply.status_code for reply in responses] == [200, 200, 404, 200, 404, 200]
        assert mcp_result(responses[1])["tools"]
        for index in (3, 5):
            assert mcp_result(responses[index])["content"][0]["text"] == "Unknown tool"

        assert client.portal is not None
        client.portal.call(store.revoke, "dashboard")
        responses += [
            client.get("/agent/plan", headers=auth_a),
            mcp_request(client, "tools/list", **auth_a),
            mcp_request(client, "tools/list", **auth_b),
            client.get("/openapi.json", headers=bearer(retired)),
        ]
        assert [reply.status_code for reply in responses[6:]] == [401, 401, 200, 401]
        invalid_message = client.post(
            "/mcp/", headers={**MCP_HEADERS, **auth_b}, json={"jsonrpc": tokens[0]},
        )
        assert invalid_message.status_code == 400
        assert invalid_message.json()["error"]["message"] == "Invalid request"
        responses.append(invalid_message)
        unsupported = mcp_request(client, "resources/read", {"uri": f"urn:{tokens[0]}"}, **auth_b)
        assert unsupported.status_code == 200
        assert "Unknown resource" in unsupported.text
        responses.append(unsupported)

        async def store_failure(_token: str):
            raise OSError(upstream[0])

        monkeypatch.setattr(store, "authenticate", store_failure)
        responses.append(client.get("/agent/plan", headers=auth_b))
        assert responses[-1].status_code == 401

    audit = [r.getMessage() for r in caplog.records if r.name == api_audit.__name__]
    assert audit[:4] == ["API client denied: client=" + pair for pair in (
        "dashboard reason=request_refused", "script reason=tool_not_allowed",
        "script reason=request_refused", "dashboard reason=tool_not_allowed",
    )]
    assert "API client denied: client=unknown reason=store_unavailable" in audit
    exposed = caplog.text + "".join(response.text for response in responses)
    for secret in (*tokens, *(token.split(".")[0] for token in tokens), *upstream, retired):
        assert secret not in exposed


def test_surface_switch_is_evaluated_per_request(tmp_path: Path) -> None:
    state = agent_state(tmp_path)
    store = ApiClientStore(state.settings.db_path)
    token = create_api_token(store)
    with TestClient(build_app(state, api_clients=store), headers=bearer(token)) as client:
        assert client.get("/openapi.json").status_code == 200
        assert mcp_request(client, "tools/list").status_code == 200
        state.settings = state.settings.model_copy(update={"agent_surface": "off"})
        assert client.get("/openapi.json").status_code == 404
        assert mcp_request(client, "tools/list").status_code == 404


async def test_peer_backoff_ignores_forwarded_headers_and_source_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1000.0
    monkeypatch.setattr(api_gate, "monotonic", lambda: now)
    state = agent_state(tmp_path)
    store = ApiClientStore(state.settings.db_path)
    token = await store.create("reader")
    app = build_app(state, api_clients=store)

    async def request(host: str, port: int, auth: dict[str, str] | None = None):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(host, port)),
                                     base_url="http://ha.test") as client:
            return await client.get("/openapi.json", headers={
                "X-Forwarded-For": f"spoofed-{port}", **(auth or {}),
            })

    for port in range(5):
        assert (await request("peer", port)).status_code == 401
    blocked = await request("peer", 50000)
    assert blocked.status_code == 429
    assert blocked.json() == {"detail": "too many failed attempts"}
    assert blocked.headers["Retry-After"] == "300"
    assert (await request("other-peer", 50000)).status_code == 401
    assert (await request("other-peer", 50000, bearer(token))).status_code == 200
    assert (await request("peer", 50000)).status_code == 429
    assert (await request("peer", 50000, bearer(token))).status_code == 200
    for port in range(5):
        assert (await request("peer", port)).status_code == 401
    assert (await request("peer", 50000)).status_code == 429
    now += 300
    assert (await request("peer", 50000)).status_code == 401


async def test_global_backoff_survives_success_and_expires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1000.0
    monkeypatch.setattr(api_gate, "monotonic", lambda: now)
    state = agent_state(tmp_path)
    store = ApiClientStore(state.settings.db_path)
    token = await store.create("reader")
    app = build_app(state, api_clients=store)

    async def request(peer: int, auth: dict[str, str] | None = None):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=(f"peer-{peer}", 50000)),
            base_url="http://ha.test",
        ) as client:
            return await client.get("/openapi.json", headers=auth)

    for peer in range(50):
        assert (await request(peer)).status_code == 401
    blocked = await request(50)
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"] == "60"
    assert (await request(0, bearer(token))).status_code == 200
    assert (await request(51)).status_code == 429
    now += 60
    assert (await request(51)).status_code == 401


def test_api_credential_gate_and_audit_have_no_path_to_device_writes() -> None:
    boundaries = (api_clients, api_gate, api_audit, exposure)
    safe_modules = {module.__name__ for module in boundaries} | {"ha_spark.logging"}
    for module in boundaries:
        tree = ast.parse(Path(module.__file__).read_text())
        # The type-only AppState import is not a runtime edge back into the server.
        type_only = {child for node in tree.body if isinstance(node, ast.If)
                     and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING"
                     for child in node.body}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(not alias.name.startswith("ha_spark") or alias.name in safe_modules
                           for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node not in type_only:
                name = node.module or ""
                assert node.level == 0 and (not name.startswith("ha_spark") or name in safe_modules)
            elif isinstance(node, ast.Attribute):
                assert node.attr != "call_service"


def test_published_port_rejects_ingress_peer_combination(tmp_path: Path) -> None:
    state = agent_state(tmp_path)
    with pytest.raises(ValueError):
        build_app(state, api_clients=ApiClientStore(state.settings.db_path),
                  ingress_peer="testclient")


def test_published_routes_are_the_explicit_read_allowlist(tmp_path: Path) -> None:
    assert exposure.PUBLISHED_ROUTES == frozenset({
        ("GET", f"/agent/{name}")
        for name in ("plan", "state", "forecast", "predictions", "context", "statistics")
    } | {("GET", "/openapi.json")})
    state = agent_state(tmp_path)
    store = ApiClientStore(state.settings.db_path)
    token = create_api_token(store)
    with TestClient(build_app(state, api_clients=store), headers=bearer(token)) as client:
        paths = client.get("/openapi.json").json()["paths"]
    assert {(m.upper(), p) for p, ops in paths.items() for m in ops} == (
        exposure.PUBLISHED_ROUTES - {("GET", "/openapi.json")}
    )


def test_mcp_log_filter_preserves_root_records_from_other_mcp_directories(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    state = agent_state(tmp_path)
    build_app(state, api_clients=ApiClientStore(state.settings.db_path))
    root = logging.getLogger()
    message = "Unrelated root log record"
    record = root.makeRecord(root.name, logging.WARNING, str(tmp_path / "mcp" / "worker.py"),
                             1, message, (), None)
    root.handle(record)
    assert (root.name, logging.WARNING, message) in caplog.record_tuples


def test_mcp_sdk_root_logging_never_reaches_the_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    canary = "canary-7f3e-client-text"
    state = agent_state(tmp_path)
    store = ApiClientStore(state.settings.db_path)
    token = create_api_token(store)
    with caplog.at_level("DEBUG"), TestClient(
        build_app(state, api_clients=store), headers=bearer(token),
    ) as client:
        mcp_request(client, "notifications/progress", {"progressToken": {"x": canary}})
        mcp_request(client, "tools/call", {"name": canary, "arguments": canary})
    logged = caplog.text + "".join(str(r.args) for r in caplog.records)
    assert canary not in logged
    assert token not in logged
