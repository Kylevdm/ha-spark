"""The old shared-token port is no longer opened by the daemon."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from ha_spark.agent.api_clients import ApiClientStore
from ha_spark.api.server import AppState, build_app
from ha_spark.config import Settings
from ha_spark.devices.execution import ExecutionContext
from ha_spark.energy import scheduler


async def test_published_port_requires_token(tmp_path: Path) -> None:
    settings = Settings(  # type: ignore[call-arg]
        ha_url="http://ha.test", ha_token="x",
        db_path=str(tmp_path / "t.db"), agent_surface="on",
    )
    state = AppState(settings=settings, options_path=tmp_path / "options.json")
    app = build_app(state, require_token=True, token="sekret")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://ha.test") as client:
        assert (await client.get("/agent/health")).status_code == 401
        ok = await client.get("/agent/health", headers={"Authorization": "Bearer sekret"})
        assert ok.status_code == 200


@respx.mock
async def test_daemon_removes_old_token_file_without_opening_shared_token_port(
    tmp_path, monkeypatch, caplog,
):
    token_path = tmp_path / "agent_token"
    token_path.write_bytes(b"old-file-token\xff")
    options = tmp_path / "options.json"
    options.write_text(json.dumps({
        "agent_surface": "on", "agent_expose_port": True, "agent_api_token": "old-config-token",
        "grid_power_entity": "sensor.grid_power",
    }))
    settings = Settings(ha_url="http://ha.test", ha_token="test",
                        db_path=str(tmp_path / "ha_spark.db"))
    ports = []

    class EndStartup(Exception):
        pass

    monkeypatch.setattr(scheduler, "OPTIONS_PATH", options)
    monkeypatch.setattr(scheduler, "_RETIRED_AGENT_TOKEN_PATH", token_path)
    context = ExecutionContext()
    monkeypatch.setattr(scheduler, "execution_context", lambda: context)
    monkeypatch.setattr(scheduler.AuthorityStore, "start_process", lambda _: None)
    monkeypatch.setattr(scheduler, "make_server", lambda app, host, port: ports.append(port))
    monkeypatch.setattr(scheduler, "serve_in_background", AsyncMock(return_value=None))
    monkeypatch.setattr(scheduler, "_charger_supports_live_rate", AsyncMock(side_effect=EndStartup))
    with caplog.at_level("INFO"), pytest.raises(EndStartup):
        await scheduler.run_forever(settings)
    assert ports == [scheduler.INGRESS_PORT]
    assert not token_path.exists()
    assert "published API port waits for the API client gate" in caplog.text
    assert "old-file-token" not in caplog.text and "old-config-token" not in caplog.text
    credentials = ApiClientStore(settings.db_path)
    assert await credentials.authenticate("old-file-token") is None
    assert await credentials.authenticate("old-config-token") is None
    assert not respx.calls
