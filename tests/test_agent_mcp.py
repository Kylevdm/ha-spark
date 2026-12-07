"""MCP registration, mount and transport on the published API port."""

from datetime import date
from pathlib import Path

import pytest

from ha_spark.agent.mcp_server import build_mcp
from ha_spark.energy.models import LoadForecast
from tests.api_helpers import (
    agent_state,
    mcp_call,
    mcp_request,
    mcp_result,
    published_client,
)
from tests.authority_helpers import settings_bytes
from tests.test_agent_tools_read import AT, snapshot_run
from tests.test_solar_forecasts import _frozen_clock

_INIT = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "t", "version": "1"},
}


def test_mcp_tools_list_is_exactly_the_read_set(tmp_path: Path) -> None:
    with published_client(agent_state(tmp_path)) as client:
        result = mcp_result(mcp_request(client, "tools/list"))
    assert {tool["name"] for tool in result["tools"]} == {
        "get_plan", "get_state", "get_forecast", "get_predictions", "get_statistics", "get_context",
    }


@pytest.mark.parametrize("name", ["get_health", "add_context", "run_plan", "set_config"])
def test_non_read_mcp_tools_are_unknown(tmp_path: Path, name: str) -> None:
    with published_client(agent_state(tmp_path)) as client:
        result = mcp_call(client, name)
    assert result["isError"]
    assert result["content"][0]["text"] == "Unknown tool"


def test_mcp_endpoint_initializes(tmp_path: Path) -> None:
    with published_client(agent_state(tmp_path)) as client:
        assert "serverInfo" in mcp_result(mcp_request(client, "initialize", _INIT))


def test_mcp_mount_404_when_surface_off(tmp_path: Path) -> None:
    with published_client(agent_state(tmp_path, agent_surface="off")) as client:
        assert mcp_request(client, "initialize", _INIT).status_code == 404
        assert mcp_request(client, "tools/list").status_code == 404


def test_mcp_requires_token_on_published_port(tmp_path: Path) -> None:
    with published_client(agent_state(tmp_path)) as client:
        token = client.headers.pop("Authorization").split()[1]
        no_token = mcp_request(client, "initialize", _INIT)
        assert no_token.status_code == 401
        assert token not in no_token.text
        assert mcp_request(client, "initialize", _INIT,
                           Authorization=f"Bearer {token}").status_code == 200


@pytest.mark.parametrize("origin", ["https://foreign.example", "null", ""])
@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
def test_published_mcp_rejects_origin_with_valid_token(
    tmp_path: Path, origin: str, path: str,
) -> None:
    with published_client(agent_state(tmp_path, agent_surface="off")) as client:
        response = client.post(path, headers={"Origin": origin}, follow_redirects=False)
    assert response.status_code == 403


@pytest.mark.parametrize("authorization", [None, "Bearer wrong", b"Bearer s\xe9cret"])
def test_published_mcp_requires_token_before_origin(
    tmp_path: Path, authorization: str | bytes | None,
) -> None:
    with published_client(agent_state(tmp_path, agent_surface="off")) as client:
        del client.headers["Authorization"]
        headers = {"Authorization": authorization} if authorization is not None else {}
        assert mcp_request(client, "initialize", _INIT, Origin="null", **headers).status_code == 401


def test_published_mcp_without_origin_accepts_any_host(tmp_path: Path) -> None:
    with published_client(agent_state(tmp_path)) as client:
        result = mcp_result(mcp_request(client, "initialize", _INIT, Host="foreign.example"))
    assert "serverInfo" in result


async def test_mcp_without_request_principal_denies_even_with_surface_on(tmp_path: Path) -> None:
    from mcp.server.fastmcp.exceptions import ToolError

    mcp = build_mcp(agent_state(tmp_path))
    assert await mcp.list_tools() == []
    with pytest.raises(ToolError, match="Unknown tool"):
        await mcp.call_tool("get_plan", {})


def test_get_forecast_tool_serves_the_served_day_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The MCP get_forecast tool answers with the unrotated 48-value day
    profile plus its served date (#397), like the /agent/forecast route."""
    state = agent_state(tmp_path)
    stored = snapshot_run(forecast=LoadForecast(
        12.0, tuple(float(i) for i in range(48)),
        "slot profile (14d hourly house stats)", date(2026, 1, 12),
    ))
    monkeypatch.setattr("ha_spark.api.server.datetime", _frozen_clock(AT))
    state.set_plan(stored.run.plan, stored)
    with published_client(state) as client:
        payload = mcp_call(client, "get_forecast")["structuredContent"]
    assert payload["date"] == "2026-01-12"
    assert payload["slots"] == [float(i) for i in range(48)]
    assert payload["load_kwh"] == 12.0


@pytest.mark.parametrize("updates", [
    {"min_soc": "not-a-number"}, {"db_path": "TOPSECRET/moved-db.db"},
    "TOPSECRET_ARGUMENT", ["TOPSECRET_ARGUMENT"], 7,
])
def test_unknown_set_config_does_not_validate_echo_or_save(tmp_path: Path, updates: object) -> None:
    state = agent_state(tmp_path, min_soc=20.0, octopus_api_key="SECRET_OCTO")
    seeded = settings_bytes(tmp_path)
    with published_client(state) as client:
        result = mcp_call(client, "set_config", {"updates": updates})
    assert result["isError"]
    assert result["content"][0]["text"] == "Unknown tool"
    assert settings_bytes(tmp_path) == seeded
    assert state.settings.min_soc == 20.0
    assert state.settings.db_path == str(tmp_path / "t.db")
