"""Direct plan previews explain inputs available only inside the daemon."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from ha_spark import authority, cli
from ha_spark.agent.tools import get_plan, get_state
from ha_spark.authority import AuthorityStore
from ha_spark.config import Settings
from ha_spark.copilot import build_grounding
from ha_spark.energy import soc_monitor, solar_source, sources
from ha_spark.energy.models import LoadForecast
from ha_spark.energy.solar_source import NATIVE_PREVIEW_NOTE, save_solar_source_kind
from ha_spark.ha.rest import HomeAssistantRest
from ha_spark.intent_parser import parse_offline
from tests.test_agent_tools_read import AT, snapshot_run
from tests.test_solar_forecasts import _frozen_clock


@respx.mock
async def test_native_previews_explain_zero_solar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    settings = Settings(
        ha_url="http://ha.test", ha_token="t", db_path=str(tmp_path / "spark.db"),
        latitude=51, longitude=0, solar_tomorrow_entity="sensor.forbidden",
    )
    save_solar_source_kind(settings, "native")
    monkeypatch.setattr(sources, "datetime", _frozen_clock(datetime(2026, 6, 8, 12, tzinfo=UTC)))
    monkeypatch.setattr(sources, "predict_home_load", AsyncMock(return_value=LoadForecast(
        24, None, "test",
    )))
    respx.get(url__regex=r"http://ha.test/api/states/.*").mock(return_value=httpx.Response(404))
    assert await cli._cmd_plan(settings, apply=False) == 0
    assert NATIVE_PREVIEW_NOTE in capsys.readouterr().out
    stored = snapshot_run()
    result = get_plan(settings, stored.run.plan, stored, AT, "authority_unknown")
    assert result.text is not None and NATIVE_PREVIEW_NOTE not in result.text
    assert all("forbidden" not in str(call.request.url) for call in respx.calls)


@pytest.mark.parametrize("kind", ["native", "entities"])
@respx.mock
async def test_cli_native_preview_explains_daemon_only_soc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture, kind: str,
) -> None:
    settings = Settings(
        ha_url="http://ha.test", ha_token="t", db_path=str(tmp_path / "spark.db"),
        soc_entity="sensor.battery_soc", latitude=51, longitude=0,
    )
    clock = _frozen_clock(datetime(2026, 6, 8, 12, tzinfo=UTC))
    monkeypatch.setattr(authority, "datetime", clock)
    monkeypatch.setattr(sources, "datetime", clock)
    monkeypatch.setattr(solar_source, "datetime", clock)
    store = AuthorityStore(settings)
    store.initialise()
    assert store.handover("pending_integration") == "retired"
    save_solar_source_kind(settings, kind)
    monkeypatch.setattr(sources, "predict_home_load", AsyncMock(return_value=LoadForecast(
        24, None, "test",
    )))
    states = respx.get(url__regex=r"http://ha.test/api/states/.*").mock(
        return_value=httpx.Response(404),
    )

    assert await cli._cmd_plan(settings, apply=False) == 0

    output = capsys.readouterr().out
    assert "native SoC is only available inside the daemon" in output
    assert "SoC now            unavailable in this preview" in output
    assert "Why this plan:" in output
    assert "SoC is not trusted, so the plan's figures are hidden." in output
    assert "SoC measurement failed integrity check" not in caplog.text
    assert all(call.request.url.path != "/api/states/sensor.battery_soc" for call in states.calls)
    if kind == "native":
        assert f"{NATIVE_PREVIEW_NOTE}\nsoc: native SoC" in output


@pytest.mark.parametrize("state", ["42", "unavailable"])
@respx.mock
async def test_cli_addon_owned_preview_checks_rest_soc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture, state: str,
) -> None:
    settings = Settings(
        ha_url="http://ha.test", ha_token="t", db_path=str(tmp_path / "spark.db"),
        soc_entity="sensor.battery_soc", latitude=51, longitude=0,
    )
    now = datetime(2026, 6, 8, 12, tzinfo=UTC)
    clock = _frozen_clock(now)
    monkeypatch.setattr(sources, "datetime", clock)
    monkeypatch.setattr(solar_source, "datetime", clock)
    monkeypatch.setattr(soc_monitor, "datetime", clock)
    monkeypatch.setattr(sources, "predict_home_load", AsyncMock(return_value=LoadForecast(
        24, None, "test",
    )))
    # The solar source doesn't decide where SoC comes from.
    save_solar_source_kind(settings, "native")
    respx.get("http://ha.test/api/states/sensor.battery_soc").mock(return_value=httpx.Response(
        200, json={"entity_id": "sensor.battery_soc", "state": state,
                   "last_reported": now.isoformat()},
    ))

    assert await cli._cmd_plan(settings, apply=False) == 0

    output = capsys.readouterr().out
    assert "native SoC is only available inside the daemon" not in output
    if state == "unavailable":
        assert "SoC now            SoC sensor unavailable" in output
        assert "SoC now            0%" not in output
        assert "SoC is not trusted, so the plan's figures are hidden." in output
        assert "SoC measurement failed integrity check" in caplog.text
    else:
        assert "SoC now            42%\n" in output
        assert "SoC measurement failed integrity check" not in caplog.text


@pytest.mark.parametrize("kind", ["native", "entities"])
@respx.mock
async def test_offline_surfaces_explain_native_zero_solar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind,
) -> None:
    settings = Settings(
        ha_url="http://ha.test", ha_token="t", db_path=str(tmp_path / "spark.db"),
        latitude=51, longitude=0,
    )
    save_solar_source_kind(settings, kind)
    monkeypatch.setattr(sources, "datetime", _frozen_clock(datetime(2026, 6, 8, 12, tzinfo=UTC)))
    monkeypatch.setattr(sources, "predict_home_load", AsyncMock(return_value=LoadForecast(
        24, None, "test",
    )))
    respx.get(url__regex=r"http://ha.test/api/states/.*").mock(return_value=httpx.Response(404))
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        for query in ("plan tonight", "solar forecast"):
            answer = await parse_offline(query, settings, rest)
            assert answer.matched
            assert (NATIVE_PREVIEW_NOTE in answer.text) == (kind == "native")
        grounding = await build_grounding(settings, rest)
    assert grounding is not None
    assert (NATIVE_PREVIEW_NOTE in grounding) == (kind == "native")
    state = get_state(settings, snapshot_run(), AT, "authority_unknown")
    assert state.inputs is not None and "solar_note" not in state.inputs
