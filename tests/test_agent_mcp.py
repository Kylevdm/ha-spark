"""MCP surface at /mcp: tool registration gated by exposure + a live initialize.

The registration tests pin which tools each exposure tier exposes (mirroring the
/agent/* route gating). The live initialize test pins that the mount path,
lifespan wiring, and transport settings are all correct -- a registration test
alone would pass even with a broken mount.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from mcp.server.fastmcp.exceptions import ToolError

from ha_spark.agent.mcp_server import build_mcp
from ha_spark.api.server import INGRESS_PROXY_IP, AppState, build_app
from ha_spark.config import Settings
from ha_spark.energy.models import LoadForecast
from tests.authority_helpers import seed_settings, settings_bytes
from tests.test_agent_tools_read import AT, snapshot_run
from tests.test_solar_forecasts import _frozen_clock

_INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    },
}
_MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _state(tmp_path: Path, exposure: str, surface: str = "on") -> AppState:
    options_path = tmp_path / "options.json"
    settings_kw: dict[str, object] = {
        "ha_url": "http://ha.test",
        "ha_token": "x",
        "db_path": str(tmp_path / "t.db"),
        "agent_surface": surface,
        "agent_exposure": exposure,
    }
    service = seed_settings(tmp_path, settings=Settings(**settings_kw))  # type: ignore[arg-type]
    return AppState(service.settings, options_path, settings_service=service)


async def test_read_mode_excludes_act_tools(tmp_path: Path) -> None:
    mcp = build_mcp(_state(tmp_path, "read"))
    names = {t.name for t in await mcp.list_tools()}
    assert "get_plan" in names
    assert "run_plan" not in names and "add_context" not in names
    assert "set_config" not in names


async def test_read_act_includes_act_excludes_set_config(tmp_path: Path) -> None:
    mcp = build_mcp(_state(tmp_path, "read_act"))
    names = {t.name for t in await mcp.list_tools()}
    assert {"add_context", "run_plan"} <= names
    assert "set_config" not in names


async def test_read_write_includes_set_config(tmp_path: Path) -> None:
    mcp = build_mcp(_state(tmp_path, "read_write"))
    names = {t.name for t in await mcp.list_tools()}
    assert {"run_plan", "set_config"} <= names


def test_mcp_endpoint_initializes(tmp_path: Path) -> None:
    """The mounted /mcp endpoint completes a real MCP initialize handshake.

    POST to /mcp/ WITH the trailing slash (the endpoint lives at /mcp/; bare
    /mcp 307-redirects). This pins mount path + lifespan + transport settings.
    """
    with TestClient(build_app(_state(tmp_path, "read_act"))) as client:
        r = client.post(
            "/mcp/",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            },
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
        )
    assert r.status_code == 200
    assert "serverInfo" in r.text


def test_mcp_mount_404_when_surface_off(tmp_path: Path) -> None:
    """agent_surface="off" must 404 the whole /mcp mount, as if never mounted."""
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "1"},
        },
    }
    hdr = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    with TestClient(build_app(_state(tmp_path, "read_write", surface="off"))) as client:
        r = client.post("/mcp/", json=init, headers=hdr)
    assert r.status_code == 404


def test_mcp_requires_token_on_published_port(tmp_path: Path) -> None:
    """On the published port (require_token), /mcp must reject a token-less request.

    FastAPI router dependencies don't reach mounted sub-apps, so without an
    explicit gate /mcp would be the one unauthenticated hole on the published
    port. This pins that it 401s like /api/* and /agent/* do.
    """
    app = build_app(_state(tmp_path, "read_act"), require_token=True, token="sekret")
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "1"},
        },
    }
    hdr = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    with TestClient(app) as client:
        no_token = client.post("/mcp/", json=init, headers=hdr)
        assert no_token.status_code == 401
        assert "sekret" not in no_token.text
        ok = client.post("/mcp/", json=init, headers={**hdr, "Authorization": "Bearer sekret"})
        assert ok.status_code == 200


@pytest.mark.parametrize("origin", ["https://evil.example", "null", ""])
async def test_published_mcp_rejects_origin_with_valid_token(
    tmp_path: Path, origin: str
) -> None:
    app = build_app(_state(tmp_path, "read_act"), require_token=True, token="sekret")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            response = await client.post(
                "/mcp/",
                json=_INIT,
                headers={**_MCP_HEADERS, "Authorization": "Bearer sekret", "Origin": origin},
            )
    assert response.status_code == 403


@pytest.mark.parametrize("authorization", [None, "Bearer wrong"])
@pytest.mark.parametrize("origin", [None, "https://evil.example"])
async def test_published_mcp_requires_token_before_origin(
    tmp_path: Path, authorization: str | None, origin: str | None
) -> None:
    app = build_app(_state(tmp_path, "read_act", surface="off"), require_token=True, token="sekret")
    headers = dict(_MCP_HEADERS)
    if authorization is not None:
        headers["Authorization"] = authorization
    if origin is not None:
        headers["Origin"] = origin
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.post("/mcp/", json=_INIT, headers=headers)
    assert response.status_code == 401


async def test_published_mcp_non_ascii_token_is_a_plain_401(tmp_path: Path) -> None:
    app = build_app(_state(tmp_path, "read_act", surface="off"), require_token=True, token="sekret")
    headers: dict[str, str | bytes] = dict(_MCP_HEADERS)
    headers["Authorization"] = "Bearer sékret".encode("latin-1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.post("/mcp/", json=_INIT, headers=headers)
    assert response.status_code == 401


async def test_published_mcp_keeps_surface_404_after_valid_token(tmp_path: Path) -> None:
    app = build_app(_state(tmp_path, "read_act", surface="off"), require_token=True, token="sekret")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.post(
            "/mcp/", json=_INIT, headers={**_MCP_HEADERS, "Authorization": "Bearer sekret"}
        )
    assert response.status_code == 404


async def test_published_mcp_without_origin_accepts_any_host(tmp_path: Path) -> None:
    app = build_app(_state(tmp_path, "read_act"), require_token=True, token="sekret")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            response = await client.post(
                "/mcp/",
                json=_INIT,
                headers={
                    **_MCP_HEADERS,
                    "Authorization": "Bearer sekret",
                    "Host": "foreign.example",
                },
            )
    assert response.status_code == 200
    assert "serverInfo" in response.text


async def test_ingress_mcp_accepts_origin_and_any_host_from_proxy(tmp_path: Path) -> None:
    app = build_app(_state(tmp_path, "read_act"), ingress_peer=INGRESS_PROXY_IP)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=app, client=(INGRESS_PROXY_IP, 50000)
            ),
            base_url="http://testserver",
        ) as client:
            response = await client.post(
                "/mcp/",
                json=_INIT,
                headers={**_MCP_HEADERS, "Origin": "https://ha.example", "Host": "foreign.example"},
            )
    assert response.status_code == 200
    assert "serverInfo" in response.text


async def test_mcp_tools_follow_runtime_exposure_change(tmp_path: Path) -> None:
    """Demoting exposure at runtime (AppState.apply_options, which POST /api/config
    drives) shrinks list_tools and rejects calls on the same server -- the MCP
    gate is evaluated per call, never captured at build_mcp time (#93)."""
    state = _state(tmp_path, "read_write")
    mcp = build_mcp(state)
    assert "set_config" in {t.name for t in await mcp.list_tools()}

    state.apply_options({"agent_exposure": "read"}, state.settings_service.revision, "seed")
    names = {t.name for t in await mcp.list_tools()}
    assert "set_config" not in names and "run_plan" not in names
    assert "get_plan" in names
    with pytest.raises(ToolError):
        await mcp.call_tool("set_config", {"updates": {}})


async def test_mcp_denies_every_tool_when_surface_off(tmp_path: Path) -> None:
    """agent_surface="off" is deny-all inside the MCP gate too: no tools are
    listed and any call is rejected as an unknown tool (#93)."""
    mcp = build_mcp(_state(tmp_path, "read_write", surface="off"))
    assert await mcp.list_tools() == []
    with pytest.raises(ToolError):
        await mcp.call_tool("get_plan", {})


async def test_get_forecast_tool_serves_the_served_day_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The MCP get_forecast tool answers with the unrotated 48-value day
    profile plus its served date (#397), like the /agent/forecast route."""
    state = _state(tmp_path, "read")
    stored = snapshot_run(forecast=LoadForecast(
        12.0, tuple(float(i) for i in range(48)),
        "slot profile (14d hourly house stats)", date(2026, 1, 12),
    ))
    monkeypatch.setattr("ha_spark.api.server.datetime", _frozen_clock(AT))
    state.set_plan(stored.run.plan, stored)
    mcp = build_mcp(state)
    _content, payload = await mcp.call_tool("get_forecast", {})
    assert payload["date"] == "2026-01-12"
    assert payload["slots"] == [float(i) for i in range(48)]
    assert payload["load_kwh"] == 12.0


async def test_set_config_refuses_an_invalid_document_without_saving(tmp_path: Path) -> None:
    """#457: the set_config tool refuses every change before reading it.

    The options file stays byte-identical and the running settings untouched,
    and the tool error is the fixed refusal, never echoing the submitted value
    or the secret sitting next to it in the document.
    """
    options = tmp_path / "options.json"
    settings_kw: dict[str, object] = {
        "ha_url": "http://ha.test",
        "ha_token": "x",
        "db_path": str(tmp_path / "t.db"),
        "agent_surface": "on",
        "agent_exposure": "read_write",
        "min_soc": 20.0,
        "octopus_api_key": "SECRET_OCTO",
    }
    service = seed_settings(tmp_path, settings=Settings(**settings_kw))  # type: ignore[arg-type]
    state = AppState(service.settings, options, settings_service=service)
    seeded = settings_bytes(tmp_path)
    mcp = build_mcp(state)
    with pytest.raises(ToolError) as excinfo:
        await mcp.call_tool("set_config", {"updates": {"min_soc": "not-a-number"}})
    assert "unavailable: agent config changes need owner approval" in str(excinfo.value)
    assert "not-a-number" not in str(excinfo.value)
    assert "SECRET_OCTO" not in str(excinfo.value)
    assert settings_bytes(tmp_path) == seeded
    assert state.settings.min_soc == 20.0


async def test_set_config_refuses_a_changed_db_path(tmp_path: Path) -> None:
    """#441/#457: the set_config tool cannot move ``db_path``. The tool error is
    the fixed refusal without the submitted value, and the options file stays
    byte-identical with the running settings untouched.
    """
    state = _state(tmp_path, "read_write")
    seeded = settings_bytes(tmp_path)
    mcp = build_mcp(state)
    with pytest.raises(ToolError) as excinfo:
        await mcp.call_tool("set_config", {"updates": {"db_path": "TOPSECRET/moved-db.db"}})
    assert "unavailable: agent config changes need owner approval" in str(excinfo.value)
    assert "TOPSECRET/moved-db.db" not in str(excinfo.value)
    assert settings_bytes(tmp_path) == seeded
    assert state.settings.db_path == str(tmp_path / "t.db")


@pytest.mark.parametrize("updates", ["TOPSECRET_ARGUMENT", ["TOPSECRET_ARGUMENT"], 7])
async def test_set_config_refusal_runs_before_argument_validation(
    tmp_path: Path, updates: object
) -> None:
    """#457 review: an argument of the wrong type gets the fixed refusal, not a
    validation error echoing the submitted value."""
    mcp = build_mcp(_state(tmp_path, "read_write"))
    with pytest.raises(ToolError) as excinfo:
        await mcp.call_tool("set_config", {"updates": updates})
    assert "unavailable: agent config changes need owner approval" in str(excinfo.value)
    assert "TOPSECRET" not in str(excinfo.value)
    assert "input_value" not in str(excinfo.value)
