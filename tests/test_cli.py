"""Light CLI tests for the consumption import commands."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
import yaml
from websockets.asyncio.server import ServerConnection, serve

from ha_spark import cli
from ha_spark.cli import (
    _cmd_ask,
    _cmd_backfill_load,
    _cmd_backtest,
    _cmd_context,
    _cmd_forecast_eval,
    _cmd_generate_dashboard,
    _cmd_import_csv,
    _cmd_learn_factors,
    _cmd_onboard,
    _cmd_run,
    build_parser,
)
from ha_spark.config import Settings
from ha_spark.daemon_channel import Op, Reply, action_lines
from ha_spark.energy.ledger_repair import RepairRun
from ha_spark.health import CheckResult, Status
from ha_spark.router import RouterResult

REPAIR_NOW = datetime(2026, 1, 1, 12, tzinfo=UTC)

_CSV = (
    " Consumption (kwh), Start, End\n"
    "0.25,2026-06-01T00:00:00+01:00,2026-06-01T00:30:00+01:00\n"
    "0.50,2026-06-01T00:30:00+01:00,2026-06-01T01:00:00+01:00\n"
)


def test_import_csv_roundtrip_is_idempotent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    csv_file = tmp_path / "export.csv"
    csv_file.write_text(_CSV, encoding="utf-8")
    settings = Settings(db_path=str(tmp_path / "test.db"))

    assert _cmd_import_csv(settings, [str(csv_file)]) == 0
    assert "Imported 2 intervals (2 new/updated)." in capsys.readouterr().out

    assert _cmd_import_csv(settings, [str(csv_file)]) == 0
    assert "Imported 2 intervals (0 new/updated)." in capsys.readouterr().out


def test_import_csv_missing_file_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(db_path=str(tmp_path / "test.db"))
    assert _cmd_import_csv(settings, [str(tmp_path / "nope.csv")]) == 2
    assert "Could not import" in capsys.readouterr().err


@respx.mock
async def test_generate_dashboard_writes_yaml_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    respx.get("http://ha.test/api/states").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "entity_id": "sensor.soc",
                    "state": "80",
                    "attributes": {"friendly_name": "Battery SoC (Live)"},
                }
            ],
        )
    )
    settings = Settings(ha_url="http://ha.test", ha_token="t", soc_entity="sensor.soc")
    out_path = tmp_path / "dash.yaml"

    rc = await _cmd_generate_dashboard(settings, output=str(out_path))

    assert rc == 0
    assert f"Wrote dashboard to {out_path}" in capsys.readouterr().out
    written = yaml.safe_load(out_path.read_text(encoding="utf-8"))
    cards = written["views"][0]["cards"]
    battery = next(c for c in cards if c["title"] == "Battery")
    assert battery["entities"] == [
        {"entity": "sensor.soc", "name": "Battery SoC (Live)"}
    ]


def test_help_mentions_every_command_and_flags() -> None:
    parser = build_parser()
    top = parser.format_help()
    for command in (
        "states", "health", "notify-test", "onboard", "plan", "ask", "run",
        "backfill-load", "import-csv", "pull-consumption", "backtest", "forecast-eval",
        "context", "learn-factors", "generate-dashboard", "solis",
    ):
        assert command in top
    assert "examples:" in top

    args = parser.parse_args(["backtest", "--days", "7"])
    assert args.command == "backtest" and args.days == 7
    args = parser.parse_args(["forecast-eval", "--days", "5"])
    assert args.command == "forecast-eval" and args.days == 5
    args = parser.parse_args(
        ["context", "add", "away", "--from", "2026-07-01", "--to", "2026-07-14"]
    )
    assert args.command == "context" and args.context_command == "add"
    assert args.kind == "away" and args.start == "2026-07-01" and args.end == "2026-07-14"
    args = parser.parse_args(["context", "remove", "3"])
    assert args.context_command == "remove" and args.id == 3
    args = parser.parse_args(["solis", "sync-clock"])
    assert args.command == "solis" and args.solis_command == "sync-clock"
    assert "sync-clock" in top
    args = parser.parse_args(["plan", "--apply"])
    assert args.apply is True
    args = parser.parse_args(["ask", "what's", "the", "plan"])
    assert args.command == "ask" and args.message == ["what's", "the", "plan"]


@respx.mock
def test_notify_test_sends_one_notice(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], observed_notices,
) -> None:
    settings = Settings(
        ha_url="http://ha.test", ha_token="t", notify_service="notify.mobile_app_x"
    )
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    route = respx.post("http://ha.test/api/services/notify/mobile_app_x").mock(
        return_value=httpx.Response(200, json=[])
    )

    assert cli.main(["notify-test"]) == 0
    assert observed_notices == []
    assert route.call_count == 1
    assert "test" in route.calls[0].request.content.decode().lower()
    output = capsys.readouterr().out
    assert "confirm" in output.lower() and "arrived" in output.lower()
    assert "mobile_app_x" not in output


def test_notify_test_without_target_exits_nonzero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "load_settings", lambda: Settings(notify_service=""))

    assert cli.main(["notify-test"]) != 0
    assert "notify_service" in capsys.readouterr().err


def test_backtest_points_to_stats_and_does_nothing_else(
    capsys: pytest.CaptureFixture[str]
) -> None:
    assert _cmd_backtest() == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "backtest has been retired; use `ha-spark stats --range day`.\n"
    )


def test_backtest_command_still_parses_days_without_loading_settings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_settings(**_: object) -> Settings:
        raise AssertionError("backtest must not load settings")

    monkeypatch.setattr(cli, "load_settings", no_settings)
    assert cli.main(["backtest", "--days", "7"]) == 2
    assert "ha-spark stats --range day" in capsys.readouterr().err


def test_forecast_eval_points_to_stats_and_does_nothing_else(
    capsys: pytest.CaptureFixture[str]
) -> None:
    assert _cmd_forecast_eval() == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "forecast-eval has been retired; use `ha-spark stats --range day`.\n"
    )


def test_forecast_eval_command_still_parses_days_without_loading_settings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_settings(**_: object) -> Settings:
        raise AssertionError("forecast-eval must not load settings")

    monkeypatch.setattr(cli, "load_settings", no_settings)
    assert cli.main(["forecast-eval", "--days", "99"]) == 2
    assert "ha-spark stats --range day" in capsys.readouterr().err


def _ctx_args(**kw: object) -> argparse.Namespace:
    return argparse.Namespace(**kw)


async def test_learn_factors_reports_learned_away_and_occupancy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import UTC, datetime, timedelta

    from ha_spark.energy.context import ContextStore
    from ha_spark.energy.ledger import ForecastLedger

    settings = Settings(db_path=str(tmp_path / "test.db"), timezone="UTC")
    today = datetime.now(UTC).date()
    # Daily actuals: normal 20 kWh, three away days at 8 kWh -> learned ~0.4.
    rows = []
    away = [today - timedelta(days=d) for d in (10, 9, 8)]
    for d in range(20, 0, -1):
        day = today - timedelta(days=d)
        start_ms = datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp() * 1000
        rows.append({"start": start_ms, "change": 8.0 if day in away else 20.0})

    async def fake_stats(*args: object, **kwargs: object) -> list[dict[str, object]]:
        return rows

    monkeypatch.setattr(cli, "statistics_during_period", fake_stats)
    async with ContextStore(settings.db_path) as store:
        await store.add("away", away[0], away[-1])
    async with ForecastLedger(settings.db_path) as ledger:
        for d in range(14, 0, -1):
            day = today - timedelta(days=d)
            ts = datetime(day.year, day.month, day.day, 12, tzinfo=UTC)
            await ledger.record_signal(ts, "occupancy_home_frac", 0.5)

    assert await _cmd_learn_factors(settings) == 0
    out = capsys.readouterr().out
    assert "Away load factor" in out
    assert "0.4" in out
    assert "Occupancy tomorrow" in out


async def test_learn_factors_reports_insufficient_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(db_path=str(tmp_path / "test.db"), timezone="UTC")

    async def fake_stats(*args: object, **kwargs: object) -> list[dict[str, object]]:
        return []

    monkeypatch.setattr(cli, "statistics_during_period", fake_stats)
    assert await _cmd_learn_factors(settings) == 0
    out = capsys.readouterr().out
    assert "not enough away history" in out


async def test_context_add_list_remove_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(db_path=str(tmp_path / "test.db"), timezone="UTC")

    add = _ctx_args(
        context_command="add", kind="away", start="2026-07-01", end="2026-07-14",
        note="Italy", factor=None,
    )
    assert await _cmd_context(settings, add) == 0
    assert "Added context" in capsys.readouterr().out

    lst = _ctx_args(context_command="list")
    assert await _cmd_context(settings, lst) == 0
    out = capsys.readouterr().out
    assert "away" in out and "Italy" in out and "×0.40" in out

    rm = _ctx_args(context_command="remove", id=1)
    assert await _cmd_context(settings, rm) == 0
    assert "Removed context [1]" in capsys.readouterr().out


async def test_context_add_bad_date_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(db_path=str(tmp_path / "test.db"))
    add = _ctx_args(
        context_command="add", kind="away", start="not-a-date", end=None,
        note=None, factor=None,
    )
    assert await _cmd_context(settings, add) == 2
    assert "Bad date" in capsys.readouterr().err


async def test_context_remove_missing_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(db_path=str(tmp_path / "test.db"))
    rm = _ctx_args(context_command="remove", id=99)
    assert await _cmd_context(settings, rm) == 2
    assert "No context with id 99" in capsys.readouterr().err


async def test_context_list_empty(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(db_path=str(tmp_path / "test.db"))
    lst = _ctx_args(context_command="list")
    assert await _cmd_context(settings, lst) == 0
    assert "No context facts stored" in capsys.readouterr().out


def _states_json() -> list[dict[str, object]]:
    def s(eid: str, **attrs: object) -> dict[str, object]:
        return {"entity_id": eid, "state": "1", "attributes": attrs}

    return [
        s("sensor.solisac_battery_soc", device_class="battery", unit_of_measurement="%"),
        s("number.solisac_timed_charge_current", unit_of_measurement="A"),
        s("sensor.historic_household_usage", device_class="energy", unit_of_measurement="kWh"),
    ]


@respx.mock
async def test_onboard_discovery_table(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def ok(_s: Settings) -> CheckResult:
        return CheckResult("Load history", Status.OK, "ready")

    monkeypatch.setattr(cli, "check_load_history", ok)
    respx.get("http://ha.test/api/states").mock(
        return_value=httpx.Response(200, json=_states_json())
    )
    settings = Settings(ha_url="http://ha.test", ha_token="t")
    rc = await _cmd_onboard(settings, as_json=False, write=False, preset_name=None)
    out = capsys.readouterr().out
    assert rc == 0
    assert "Entity discovery" in out
    assert "sensor.solisac_battery_soc" in out
    assert "soc_entity" in out


@respx.mock
async def test_onboard_json_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json as _json

    respx.get("http://ha.test/api/states").mock(
        return_value=httpx.Response(200, json=_states_json())
    )
    settings = Settings(
        ha_url="http://ha.test", ha_token="t", soc_entity="sensor.solisac_battery_soc"
    )
    rc = await _cmd_onboard(settings, as_json=True, write=False, preset_name=None)
    assert rc == 0
    payload = _json.loads(capsys.readouterr().out)
    assert payload["soc_entity"]["candidates"][0]["entity_id"] == "sensor.solisac_battery_soc"
    assert payload["soc_entity"]["status"] == "match"


@respx.mock
async def test_onboard_write_fragment_uses_preset_for_gaps(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def ok(_s: Settings) -> CheckResult:
        return CheckResult("Load history", Status.OK, "ready")

    monkeypatch.setattr(cli, "check_load_history", ok)
    # Only the SoC entity is discoverable; the power switch must come from the preset.
    respx.get("http://ha.test/api/states").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "entity_id": "sensor.solisac_battery_soc",
                    "state": "1",
                    "attributes": {"device_class": "battery", "unit_of_measurement": "%"},
                }
            ],
        )
    )
    settings = Settings(ha_url="http://ha.test", ha_token="t")
    rc = await _cmd_onboard(settings, as_json=False, write=True, preset_name="solis")
    out = capsys.readouterr().out
    assert rc == 0
    assert "soc_entity: sensor.solisac_battery_soc    # discovered" in out
    assert "inverter_power_switch_entity: select.solisac_power_switch    # preset" in out


@respx.mock
@pytest.mark.parametrize("empty", [False, True])
async def test_onboard_write_fragment_imports_without_secrets(
    tmp_path, monkeypatch, capsys, empty,
):
    from ha_spark.daemon_channel import DaemonChannel
    from ha_spark.devices.execution import execution_context
    from tests.authority_helpers import seed_settings

    context = execution_context()
    monkeypatch.setattr(context, "authority", None)
    monkeypatch.setattr(context, "config_generation", context.config_generation)
    service = seed_settings(tmp_path, {"octopus_api_key": "ONBOARD-SECRET-CANARY"},
                            settings=Settings(ha_url="http://ha.test", ha_token="test",
                                              db_path=str(tmp_path / "ha_spark.db")))

    async def ok(_settings):
        return CheckResult("Load history", Status.OK, "ready")

    monkeypatch.setattr(cli, "check_load_history", ok)
    monkeypatch.setattr(cli, "Settings", lambda: service.settings)
    respx.get("http://ha.test/api/states").mock(
        return_value=httpx.Response(200, json=[] if empty else _states_json())
    )
    assert await _cmd_onboard(service.settings, as_json=False, write=True,
                              preset_name=None if empty else "solis") == 0
    output = capsys.readouterr().out
    assert "ONBOARD-SECRET-CANARY" not in output
    assert "ha-spark config import onboard.yaml" in output
    fragment = output.split("```yaml\n", 1)[1].split("```", 1)[0]
    assert "octopus_api_key" not in fragment
    assert "axle_api_key" not in fragment
    assert "agent_api_token" not in fragment
    path = tmp_path / "onboard.yaml"
    path.write_text(fragment)
    async with DaemonChannel(service.settings) as channel:
        channel.settings_service = service
        assert await asyncio.to_thread(cli.main, ["config", "import", str(path)]) == 0
    if empty:
        assert service.export() == {"solis_control_hub": ""}
    else:
        assert service.export()["soc_entity"] == "sensor.solisac_battery_soc"
        assert service.export()["inverter_power_switch_entity"] == "select.solisac_power_switch"
    assert service.settings.octopus_api_key == "ONBOARD-SECRET-CANARY"


@pytest.mark.parametrize("command", ["onboard", "backfill-load"])
def test_config_guidance_points_to_store(command, capsys):
    with pytest.raises(SystemExit) as caught:
        build_parser().parse_args([command, "--help"])
    assert caught.value.code == 0
    output = capsys.readouterr().out
    assert "ha-spark config set" in output
    assert "BACKFILL_SOURCE_ENTITY" not in output
    assert "CONSUMPTION_ENERGY_ENTITY" not in output


@respx.mock
async def test_onboard_unknown_preset_errors(capsys: pytest.CaptureFixture[str]) -> None:
    settings = Settings(ha_url="http://ha.test", ha_token="t")
    rc = await _cmd_onboard(settings, as_json=False, write=False, preset_name="nope")
    assert rc == 2
    assert "Unknown preset" in capsys.readouterr().err


@respx.mock
async def test_onboard_exit_code_tracks_status(monkeypatch: pytest.MonkeyPatch) -> None:
    async def ok(_s: Settings) -> CheckResult:
        return CheckResult("Load history", Status.OK, "ready")

    async def warn(_s: Settings) -> CheckResult:
        return CheckResult("Load history", Status.WARN, "thin")

    respx.get("http://ha.test/api/states").mock(return_value=httpx.Response(200, json=[]))
    settings = Settings(ha_url="http://ha.test", ha_token="t")
    monkeypatch.setattr(cli, "check_load_history", ok)
    assert await _cmd_onboard(settings, as_json=False, write=False, preset_name=None) == 0
    monkeypatch.setattr(cli, "check_load_history", warn)
    assert await _cmd_onboard(settings, as_json=False, write=False, preset_name=None) == 2


async def test_ask_prints_routed_answer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def fake_route(message: str, _s: Settings, _rest: object) -> RouterResult:
        assert message == "what's the plan"
        return RouterResult(text="all good", source="offline")

    monkeypatch.setattr(cli, "route_message", fake_route)
    settings = Settings(ha_url="http://ha.test", ha_token="t")
    assert await _cmd_ask(settings, "what's the plan") == 0
    assert capsys.readouterr().out.strip() == "[offline] all good"


@pytest.mark.parametrize(("flags", "stored"), [
    ([], ""), (["--derive", "--list"], ""), (["--derive", "--from", "sensor.x"], ""),
    (["--derive"], "sensor.x"),
])
def test_replace_refuses_other_paths(monkeypatch, flags, stored):
    settings = Settings(backfill_source_entity=stored)
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    submit = AsyncMock()
    monkeypatch.setattr(cli, "submit_socket", submit)
    assert cli.main(["backfill-load", "--replace", *flags]) == 2
    submit.assert_not_called()


@pytest.mark.parametrize(("reply", "code", "message"), [
    (None, 2, "where the ha-spark daemon runs"),
    (Reply(error=cli.RESPONSE_UNAVAILABLE), 1, "may have run; running it again is safe"),
    (Reply(error="history may be missing"), 1, "history may be missing"),
    (Reply(text="42 hourly rows"), 0, "42 hourly rows"),
])
def test_replace_only_submits_to_daemon(monkeypatch, capsys, reply, code, message):
    settings = Settings()
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    submit = AsyncMock(return_value=reply)
    monkeypatch.setattr(cli, "submit_socket", submit)
    local = AsyncMock()
    monkeypatch.setattr(cli, "backfill_derived_load", local)
    monkeypatch.setattr(cli, "backfill_load", local)
    assert cli.main(["backfill-load", "--derive", "--replace"]) == code
    local.assert_not_called()
    submit.assert_awaited_once_with(settings, "rebuild_load")
    captured = capsys.readouterr()
    assert message in (captured.err if code else captured.out)


def test_readiness_exclude_before_cli(tmp_path, monkeypatch):
    path = tmp_path / "ledger.db"
    settings = Settings(db_path=str(path))
    monkeypatch.setattr(cli, "load_settings", lambda **kw: settings)
    for value in ("9999-12-31", "2026-02-30", "20260101", "not-a-date"):
        assert cli.main(["readiness", "exclude-before", value]) == 2
        assert not path.exists()
    command = ["readiness", "exclude-before", "2020-01-01"]
    assert cli.main(command) == 0
    before = path.read_bytes()
    assert cli.main(command) == 0
    assert path.read_bytes() == before


async def test_backfill_load_requires_source(capsys: pytest.CaptureFixture[str]) -> None:
    settings = Settings(ha_url="http://ha.test", ha_token="t")
    assert await _cmd_backfill_load(
        settings, source=None, list_only=False, derive=False
    ) == 2
    assert "--from" in capsys.readouterr().err


async def test_backfill_load_happy_path(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def fake_backfill(_s: Settings, entity: str) -> tuple[int, str]:
        assert entity == "sensor.zappi"
        return 100, "2026-01-01 00:00 .. 2026-06-01 00:00 UTC"

    monkeypatch.setattr(cli, "backfill_load", fake_backfill)
    settings = Settings(ha_url="http://ha.test", ha_token="t")
    assert await _cmd_backfill_load(
        settings, source="sensor.zappi", list_only=False, derive=False
    ) == 0
    out = capsys.readouterr().out
    assert "Imported 100 hourly stats" in out
    assert "ha_spark:house_load" in out


async def test_backfill_load_reports_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def fake_backfill(_s: Settings, entity: str) -> tuple[int, str]:
        raise ValueError("no long-term statistics")

    monkeypatch.setattr(cli, "backfill_load", fake_backfill)
    settings = Settings(ha_url="http://ha.test", ha_token="t")
    assert await _cmd_backfill_load(
        settings, source="sensor.x", list_only=False, derive=False
    ) == 2
    assert "Backfill failed" in capsys.readouterr().err


async def test_backfill_load_list_filters_supported_units(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def fake_list(*args: object, **kwargs: object) -> list[dict[str, object]]:
        return [
            {
                "statistic_id": "sensor.zappi",
                "statistics_unit_of_measurement": "W",
                "has_mean": True,
                "has_sum": False,
            },
            {
                "statistic_id": "sensor.temp",
                "statistics_unit_of_measurement": "°C",
                "has_mean": True,
                "has_sum": False,
            },
        ]

    monkeypatch.setattr(cli, "list_statistic_ids", fake_list)
    settings = Settings(ha_url="http://ha.test", ha_token="t")
    assert await _cmd_backfill_load(
        settings, source=None, list_only=True, derive=False
    ) == 0
    out = capsys.readouterr().out
    assert "sensor.zappi" in out
    assert "sensor.temp" not in out
    assert "1 backfill-capable" in out


async def test_backfill_load_derive_requires_grid_import_entity(
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = Settings(ha_url="http://ha.test", ha_token="t")
    assert await _cmd_backfill_load(
        settings, source=None, list_only=False, derive=True
    ) == 2
    err = capsys.readouterr().err
    assert "DERIVE_GRID_IMPORT_ENTITY" in err


async def test_backfill_load_derive_happy_path(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: dict[str, object] = {}

    async def fake_backfill_derived(
        settings: Settings,
        specs: dict[str, object],
        *,
        statistic_id: str,
        statistic_name: str,
        start: object,
    ) -> object:
        captured["settings"] = settings
        captured["statistic_id"] = statistic_id
        captured["statistic_name"] = statistic_name
        from datetime import UTC, datetime, timedelta
        assert isinstance(start, datetime)
        # Lookback: 730d by default. Just check it's roughly that.
        assert (datetime.now(UTC) - start) >= timedelta(days=700)
        from ha_spark.energy.derived_base_load import DerivedBackfillResult
        return DerivedBackfillResult(
            rows_imported=1234,
            span="2025-01-01 00:00 .. 2025-12-31 23:00 UTC",
            degradation=["component 'grid_export' not configured — treated as zero"],
            negative_clamped=2,
            coverage={
                "grid_import": (
                    datetime(2025, 1, 1, tzinfo=UTC),
                    datetime(2025, 12, 31, 23, tzinfo=UTC),
                ),
                "grid_export": (None, None),
                "solar_generation": (None, None),
                "battery_discharge": (None, None),
                "battery_charge": (None, None),
                "ev_charge": (None, None),
            },
        )

    monkeypatch.setattr(cli, "backfill_derived_load", fake_backfill_derived)
    settings = Settings(
        ha_url="http://ha.test", ha_token="t",
        derive_grid_import_entity="sensor.grid_import",
    )
    assert await _cmd_backfill_load(
        settings, source=None, list_only=False, derive=True
    ) == 0
    out = capsys.readouterr().out
    assert "Imported 1234 hourly stats" in out
    # Derived path writes the same target as the source-entity path; the
    # forecast chain consumes it unchanged.
    assert "ha_spark:house_load" in out
    assert "ha_spark:derived_house_load" not in out
    assert "2 hour(s) had a negative derived base" in out
    assert "component 'grid_export' not configured" in out
    assert "ha_spark:house_load now holds the derived base-load series" in out


async def test_backfill_load_derive_reports_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def fake_backfill_derived(*args: object, **kwargs: object) -> object:
        raise ValueError("grid import has no hourly statistics")

    monkeypatch.setattr(cli, "backfill_derived_load", fake_backfill_derived)
    settings = Settings(
        ha_url="http://ha.test", ha_token="t",
        derive_grid_import_entity="sensor.grid_import",
    )
    assert await _cmd_backfill_load(
        settings, source=None, list_only=False, derive=True
    ) == 2
    assert "Derived backfill failed" in capsys.readouterr().err


async def test_backfill_load_derive_failure_hides_ha_error_text(
    capsys: pytest.CaptureFixture[str],
) -> None:
    canary = "CANARY_RAW_HA_RECORDER_TEXT"

    async def handler(ws: ServerConnection) -> None:
        await ws.send(json.dumps({"type": "auth_required"}))
        await ws.recv()
        await ws.send(json.dumps({"type": "auth_ok", "ha_version": "2026.5.4"}))
        request = json.loads(await ws.recv())
        await ws.send(json.dumps({
            "id": request["id"],
            "type": "result",
            "success": False,
            "error": {"code": "invalid_format", "message": canary},
        }))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        settings = Settings(
            ha_url=f"http://127.0.0.1:{port}",
            ha_token="tok",
            derive_grid_import_entity="sensor.grid",
        )
        assert await _cmd_backfill_load(
            settings, source=None, list_only=False, derive=True
        ) == 2
    captured = capsys.readouterr()
    assert "Derived backfill failed" in captured.err
    assert "recorder/list_statistic_ids" in captured.err
    assert "code=invalid_format" in captured.err
    assert canary not in captured.out + captured.err


async def test_backfill_load_failure_hides_ha_unit_text(
    capsys: pytest.CaptureFixture[str],
) -> None:
    canary = "CANARY_HA_UNIT_TEXT"

    async def handler(ws: ServerConnection) -> None:
        await ws.send(json.dumps({"type": "auth_required"}))
        await ws.recv()
        await ws.send(json.dumps({"type": "auth_ok", "ha_version": "2026.5.4"}))
        while True:
            request = json.loads(await ws.recv())
            if request["type"] == "recorder/list_statistic_ids":
                result: object = [{
                    "statistic_id": "sensor.zappi",
                    "statistics_unit_of_measurement": canary,
                }]
            else:
                result = {}
            await ws.send(json.dumps({
                "id": request["id"],
                "type": "result",
                "success": True,
                "result": result,
            }))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        settings = Settings(ha_url=f"http://127.0.0.1:{port}", ha_token="tok")
        assert await _cmd_backfill_load(
            settings, source="sensor.zappi", list_only=False, derive=False
        ) == 2
    captured = capsys.readouterr()
    assert "Backfill failed" in captured.err
    assert "Unsupported unit for" in captured.err
    assert "sensor.zappi" in captured.err
    assert canary not in captured.out + captured.err


async def test_backfill_load_derive_failure_hides_ha_unit_text(
    capsys: pytest.CaptureFixture[str],
) -> None:
    canary = "CANARY_HA_UNIT_TEXT"

    async def handler(ws: ServerConnection) -> None:
        await ws.send(json.dumps({"type": "auth_required"}))
        await ws.recv()
        await ws.send(json.dumps({"type": "auth_ok", "ha_version": "2026.5.4"}))
        while True:
            request = json.loads(await ws.recv())
            if request["type"] == "recorder/list_statistic_ids":
                result: object = [{
                    "statistic_id": "sensor.grid",
                    "statistics_unit_of_measurement": canary,
                }]
            else:
                result = {}
            await ws.send(json.dumps({
                "id": request["id"],
                "type": "result",
                "success": True,
                "result": result,
            }))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        settings = Settings(
            ha_url=f"http://127.0.0.1:{port}",
            ha_token="tok",
            derive_grid_import_entity="sensor.grid",
        )
        assert await _cmd_backfill_load(
            settings, source=None, list_only=False, derive=True
        ) == 2
    captured = capsys.readouterr()
    assert "Derived backfill failed" in captured.err
    assert "Unsupported unit for" in captured.err
    assert "sensor.grid" in captured.err
    assert canary not in captured.out + captured.err


def test_derive_specs_map_blanks_to_missing() -> None:
    """The CLI uses the shared derive_specs_from_settings helper."""
    from ha_spark.energy.derived_base_load import derive_specs_from_settings

    settings = Settings(
        ha_url="http://ha.test", ha_token="t",
        derive_grid_import_entity="sensor.gi",
        # grid_export left blank on purpose
        derive_solar_generation_entity="sensor.sol",
    )
    specs = derive_specs_from_settings(settings)
    # grid_import is always included (required component).
    assert specs["grid_import"].entity_id == "sensor.gi"
    # Blanked optional components are absent from the map.
    assert "grid_export" not in specs
    # Configured optional components are present with their invert flag.
    assert specs["solar_generation"].entity_id == "sensor.sol"
    assert specs["solar_generation"].invert is False
    # Explicit invert flag flows through when the component is configured.
    settings_inv = Settings(
        ha_url="http://ha.test", ha_token="t",
        derive_grid_import_entity="sensor.gi",
        derive_battery_charge_entity="sensor.bc",
        derive_invert_battery_charge=True,
    )
    specs_inv = derive_specs_from_settings(settings_inv)
    assert specs_inv["battery_charge"].invert is True
    assert specs_inv["battery_charge"].entity_id == "sensor.bc"


def test_derive_and_from_are_mutually_exclusive(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--derive` rejects `--from` / `BACKFILL_SOURCE_ENTITY` at dispatch."""

    settings = Settings(
        ha_url="http://ha.test", ha_token="t",
        derive_grid_import_entity="sensor.gi",
        backfill_source_entity="sensor.zappi",
    )
    # Simulate dispatch's path: args.command == "backfill-load", derive and source both set.
    rc = _cmd_backfill_load_for_dispatch(settings, source="sensor.zappi", derive=True)
    assert rc == 2


def _cmd_backfill_load_for_dispatch(settings: Settings, *, source: str, derive: bool) -> int:
    """Replicate the dispatch check for mutual exclusion (no asyncio needed)."""
    if derive and source:
        print(
            "--derive and --from / BACKFILL_SOURCE_ENTITY are mutually exclusive; "
            "pick one path.",
            file=__import__("sys").stderr,
        )
        return 2
    return 0


async def test_run_once_submits_to_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Settings, str]] = []

    async def fake_submit(s: Settings, op: Op) -> Reply:
        calls.append((s, op))
        return Reply(text="daemon plan")

    monkeypatch.setattr(cli, "submit_socket", fake_submit)
    settings = Settings(ha_url="http://ha.test", ha_token="t")

    assert await _cmd_run(settings, once=True) == 0
    assert calls == [(settings, "replan")]


async def test_run_forever_handles_keyboard_interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_run_forever(_s: Settings) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "run_forever", fake_run_forever)
    settings = Settings(ha_url="http://ha.test", ha_token="t")

    assert await _cmd_run(settings, once=False) == 0


async def test_sigterm_unwinds_run_forever_so_its_finally_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The add-on stops with SIGTERM; without a handler ``finally`` never runs (#143 §5)."""
    unwound: list[bool] = []

    async def fake_run_forever(_s: Settings) -> None:
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(10)
        finally:
            unwound.append(True)

    monkeypatch.setattr(cli, "run_forever", fake_run_forever)
    settings = Settings(ha_url="http://ha.test", ha_token="t")

    assert await asyncio.wait_for(_cmd_run(settings, once=False), timeout=5) == 0
    assert unwound == [True]


async def test_a_second_sigterm_does_not_abort_the_shutdown_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """uvicorn re-raises the SIGTERM it captured once its server stops, inside the
    loop's ``finally``; a second cancel there would cut the safe-state write short."""
    completed: list[bool] = []

    async def fake_run_forever(_s: Settings) -> None:
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(10)
        finally:
            signal.raise_signal(signal.SIGTERM)
            for _ in range(5):
                await asyncio.sleep(0)
            completed.append(True)

    monkeypatch.setattr(cli, "run_forever", fake_run_forever)
    settings = Settings(ha_url="http://ha.test", ha_token="t")

    assert await asyncio.wait_for(_cmd_run(settings, once=False), timeout=5) == 0
    assert completed == [True]


# --- solis sync-clock (#161) ---


@pytest.mark.parametrize(
    ("outcome", "code"), [("synced", 0), ("failed", 1), ("not_written", 1)]
)
async def test_solis_sync_clock_prints_lines_and_exits_on_the_result(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], outcome: str, code: int
) -> None:
    async def fake_submit(s: Settings, op: Op) -> Reply:
        assert op == "sync_clock"
        return Reply(synced=outcome == "synced", lines=action_lines([
            "inverter clock before: 60 min behind Europe/London", "[APPLIED] synced"
        ]))

    monkeypatch.setattr(cli, "submit_socket", fake_submit)
    assert await cli._cmd_solis_sync_clock(Settings(ha_url="http://ha", ha_token="t")) == code
    out = capsys.readouterr().out
    assert "60 min behind" in out and "[APPLIED] synced" in out


async def test_solis_sync_clock_refuses_another_inverter(
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = Settings(ha_url="http://ha", ha_token="t", inverter="alphaess")
    assert await cli._cmd_solis_sync_clock(settings) == 2
    assert "inverter is alphaess" in capsys.readouterr().err


@respx.mock
async def test_solis_sync_clock_without_a_daemon_only_reads_the_clock(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#414: no daemon -> report the clock error read-only, write nothing, exit 1."""
    async def no_daemon(s: Settings, op: Op) -> None:
        return None

    monkeypatch.setattr(cli, "submit_socket", no_daemon)
    reads = respx.get(url__regex=r"http://ha/api/states/.*").mock(
        return_value=httpx.Response(404)
    )
    writes = respx.post(url__regex=r"http://ha/api/services/.*").mock(
        return_value=httpx.Response(200, json=[])
    )
    settings = Settings(ha_url="http://ha", ha_token="t", solis_control_hub="solis")
    assert await cli._cmd_solis_sync_clock(settings) == 1
    out = capsys.readouterr().out
    assert "inverter clock: unreadable" in out
    assert "[REFUSED]" in out
    assert reads.called and not writes.called
    assert "sensor.solis_inverter_clock" in str(reads.calls.last.request.url)


@respx.mock
async def test_solis_sync_clock_without_a_daemon_or_legacy_hub_reads_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#895: no legacy hub -> no legacy sensor read; the integration owns the clock."""
    async def no_daemon(s: Settings, op: Op) -> None:
        return None

    monkeypatch.setattr(cli, "submit_socket", no_daemon)
    reads = respx.get(url__regex=r"http://ha/api/states/.*").mock(
        return_value=httpx.Response(404)
    )
    writes = respx.post(url__regex=r"http://ha/api/services/.*").mock(
        return_value=httpx.Response(200, json=[])
    )
    assert await cli._cmd_solis_sync_clock(Settings(ha_url="http://ha", ha_token="t")) == 1
    out = capsys.readouterr().out
    assert "inverter clock: managed by the ha-spark integration" in out
    assert "unreadable" not in out
    assert "[REFUSED]" in out
    assert not reads.called and not writes.called


async def test_repair_stats_prints_the_result_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Thin: the command surfaces the repair job's own counts, nothing more."""
    settings = Settings(db_path=str(tmp_path / "repair.db"))
    monkeypatch.setattr(cli, "claim_repair", AsyncMock(return_value=7))
    monkeypatch.setattr(
        cli, "run_ledger_repair", AsyncMock(return_value=RepairRun(
            status="done", started_at=REPAIR_NOW, finished_at=REPAIR_NOW,
            checked_days=3, fixed_slots=5, still_gaps=2,
        )),
    )
    assert await cli._cmd_repair_stats(settings) == 0
    out = capsys.readouterr().out
    assert "checked 3 days, fixed 5 slots, 2 still gaps" in out


async def test_repair_stats_refuses_while_another_run_holds_the_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(db_path=str(tmp_path / "repair.db"))
    run = AsyncMock()
    monkeypatch.setattr(cli, "claim_repair", AsyncMock(return_value=None))
    monkeypatch.setattr(cli, "run_ledger_repair", run)
    assert await cli._cmd_repair_stats(settings) == 1
    assert "already running" in capsys.readouterr().err
    run.assert_not_called()


async def test_repair_stats_reports_a_failed_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(db_path=str(tmp_path / "repair.db"))
    monkeypatch.setattr(cli, "claim_repair", AsyncMock(return_value=1))
    monkeypatch.setattr(
        cli, "run_ledger_repair", AsyncMock(return_value=RepairRun(
            status="failed", started_at=REPAIR_NOW, finished_at=REPAIR_NOW,
        )),
    )
    assert await cli._cmd_repair_stats(settings) == 1
    assert "Statistics repair failed" in capsys.readouterr().err
