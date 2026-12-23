"""Tests for the health/doctor command."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from websockets.asyncio.server import ServerConnection, serve
from websockets.http11 import Request, Response

from ha_spark import health
from ha_spark.config import Settings
from ha_spark.ha.websocket import HomeAssistantAuthError, HomeAssistantWebSocket
from ha_spark.health import (
    CheckResult,
    Status,
    check_entity_config,
    check_ev_status,
    check_export_event_provider,
    check_ha_rest,
    check_ha_timezone,
    check_ha_websocket,
    check_inverter_clock,
    check_load_history,
    check_notify_service,
    check_ollama,
    check_sqlite,
    check_tariff_provider,
    exit_code,
    format_report,
)
from tests.test_planner_reserve import site


@pytest.mark.parametrize("base, warned", [(3, True), (1, False), (None, False),
                                         (float("nan"), False)])
async def test_reserve_advisory_for_tight_supply(base, warned) -> None:
    result = await health.check_effective_limits(
        Settings(ha_url="http://ha.test", ha_token="t"),
        topology=site(), overnight_base_load_kw=base,
    )
    assert (result.status == health.Status.WARN) == warned
    if warned:
        assert "Major-load reserve exceeds supply room" in result.detail


@pytest.mark.parametrize("state, text", [
    ("disabled", "disabled"), ("not_configured", "not configured"),
    ("failed", "read failed"), ("not_enrolled", "not enrolled"),
    ("no_session", "no session"), ("past_only", "no session"),
    ("sessions", "2999-11-12T11:00:00+00:00 to 2999-11-12T12:00:00+00:00"),
])
@respx.mock
async def test_free_electricity_health_states(state: str, text: str) -> None:
    from tests.octopus_helpers import token_response
    from tests.test_octopus import _free_payload

    settings = Settings(
        octopus_api_url="http://octo.test/v1", octopus_api_key="key-private",
        octopus_account_number="account-private" if state != "not_configured" else "",
        octopus_mpan="mpan-private", free_electricity_enabled=state != "disabled",
        tariff_provider="fixed",
    )
    if state not in {"disabled", "not_configured"}:
        payload = _free_payload(enrolled=state != "not_enrolled", edges=[])
        if state in {"sessions", "past_only"}:
            year = "2999" if state == "sessions" else "2025"
            payload = _free_payload(edges=[{"node": {
                "code": "event-private", "startAt": f"{year}-11-12T11:00:00Z",
                "endAt": f"{year}-11-12T12:00:00Z",
            }}])
        respx.post("http://octo.test/v1/graphql/").mock(side_effect=[
            token_response(),
            httpx.Response(503 if state == "failed" else 200, json=payload),
        ])
    row = await health.check_free_electricity(settings)
    assert row.name == "Free Electricity"
    assert text in row.detail
    assert row.status == (Status.WARN if state == "failed" else Status.OK)
    for secret in (
        "jwt-private", "key-private", "account-private", "mpan-private", "event-private",
    ):
        assert secret not in format_report([row])


HA = "http://ha.test"
OLLAMA = "http://ollama.test"


def _r(name: str, status: Status) -> CheckResult:
    return CheckResult(name, status, "")


# --- exit_code mapping (the core decision logic) ---


async def test_effective_limits_show_legacy_driver_and_site_caps() -> None:
    result = await health.check_effective_limits(Settings(
        ha_url=HA, ha_token="t", battery_voltage_v=52, max_charge_current_a=200,
        dno_export_limit_kw=7.36, supply_max_current_a=15,
    ))
    assert result.status is Status.OK
    assert result.detail == (
        "legacy: charge 3.25 kW DC; discharge 3.68 kW; import 3.60 kW; site export 3.60 kW"
    )


@pytest.mark.parametrize("changes", [
    {"supply_voltage_v": 199.123}, {"charge_efficiency": 1.1},
])
async def test_effective_limits_warn_without_rejected_values(changes: dict[str, float]) -> None:
    result = await health.check_effective_limits(Settings(ha_url=HA, ha_token="t", **changes))
    assert result.status is Status.WARN
    assert result.detail == (
        "Planning limits are unavailable: the limit settings are outside the supported range."
    )


def test_exit_code_all_ok() -> None:
    results = [_r("HA REST", Status.OK), _r("HA WS", Status.OK), _r("SQLite", Status.OK)]
    assert exit_code([*results, _r("Ollama", Status.OK)]) == 0


def test_exit_code_degraded_when_only_ollama_down() -> None:
    results = [_r("HA REST", Status.OK), _r("HA WS", Status.OK), _r("SQLite", Status.OK)]
    assert exit_code([*results, _r("Ollama", Status.WARN)]) == 2


def test_exit_code_critical_failure() -> None:
    results = [_r("HA REST", Status.FAIL), _r("HA WS", Status.OK), _r("SQLite", Status.OK)]
    assert exit_code([*results, _r("Ollama", Status.OK)]) == 1


def test_exit_code_critical_beats_degraded() -> None:
    results = [_r("SQLite", Status.FAIL), _r("Ollama", Status.WARN)]
    assert exit_code(results) == 1


def test_format_report_uses_glyphs() -> None:
    out = format_report([_r("HA REST", Status.OK), _r("Ollama", Status.WARN)])
    assert "✓ HA REST" in out
    assert "⚠ Ollama" in out


# --- HA REST check ---


@respx.mock
async def test_check_ha_rest_ok() -> None:
    respx.get(f"{HA}/api/config").mock(
        return_value=httpx.Response(200, json={"version": "2026.5.4"})
    )
    res = await check_ha_rest(Settings(ha_url=HA, ha_token="tok"))
    assert res.status is Status.OK
    assert "2026.5.4" in res.detail


@respx.mock
async def test_check_ha_rest_fail() -> None:
    respx.get(f"{HA}/api/config").mock(side_effect=httpx.ConnectError("boom"))
    res = await check_ha_rest(Settings(ha_url=HA, ha_token="tok"))
    assert res.status is Status.FAIL


@respx.mock
async def test_check_notify_service_exists() -> None:
    respx.get(f"{HA}/api/services").mock(return_value=httpx.Response(
        200, json=[{"domain": "notify", "services": {"mobile_app_x": {}}}]
    ))
    result = await check_notify_service(Settings(
        ha_url=HA, ha_token="tok", notify_service="notify.mobile_app_x"
    ))
    assert result.status is Status.OK
    assert "mobile_app_x" not in result.detail


@respx.mock
async def test_check_notify_service_missing_without_echoing_name() -> None:
    respx.get(f"{HA}/api/services").mock(return_value=httpx.Response(
        200, json=[{"domain": "notify", "services": {"other": {}}}]
    ))
    result = await check_notify_service(Settings(
        ha_url=HA, ha_token="tok", notify_service="mobile_app_x"
    ))
    assert result.status is Status.WARN
    assert "mobile_app_x" not in result.detail


@respx.mock
async def test_check_notify_service_registry_error_warns() -> None:
    respx.get(f"{HA}/api/services").mock(side_effect=httpx.ConnectError("unavailable"))
    result = await check_notify_service(Settings(
        ha_url=HA, ha_token="tok", notify_service="mobile_app_x"
    ))
    assert result.status is Status.WARN
    assert "mobile_app_x" not in result.detail


# --- Tariff provider check ---


async def test_check_tariff_provider_fixed_needs_no_live_read() -> None:
    res = await check_tariff_provider(Settings(ha_url=HA, ha_token="tok"))
    assert res.status is Status.OK
    assert "fixed" in res.detail


async def test_check_tariff_provider_dynamic_unset_warns() -> None:
    res = await check_tariff_provider(
        Settings(ha_url=HA, ha_token="tok", tariff_provider="dynamic")
    )
    assert res.status is Status.WARN


@respx.mock
async def test_check_tariff_provider_dynamic_ok() -> None:
    respx.get(f"{HA}/api/states/event.rates").mock(
        return_value=httpx.Response(
            200,
            json={
                "entity_id": "event.rates",
                "state": "2026-07-12T00:00:00+00:00",
                "attributes": {"rates": [{"start": "x", "end": "y", "value_inc_vat": 0.1}] * 48},
            },
        )
    )
    res = await check_tariff_provider(
        Settings(
            ha_url=HA, ha_token="tok", tariff_provider="dynamic",
            dynamic_rates_entity="event.rates",
        )
    )
    assert res.status is Status.OK
    assert "48" in res.detail


@respx.mock
async def test_check_tariff_provider_dynamic_missing_rates_warns() -> None:
    respx.get(f"{HA}/api/states/event.rates").mock(
        return_value=httpx.Response(
            200, json={"entity_id": "event.rates", "state": "x", "attributes": {}}
        )
    )
    res = await check_tariff_provider(
        Settings(
            ha_url=HA, ha_token="tok", tariff_provider="dynamic",
            dynamic_rates_entity="event.rates",
        )
    )
    assert res.status is Status.WARN


@respx.mock
async def test_check_tariff_provider_dynamic_unreachable_warns() -> None:
    respx.get(f"{HA}/api/states/event.rates").mock(side_effect=httpx.ConnectError("down"))
    res = await check_tariff_provider(
        Settings(
            ha_url=HA, ha_token="tok", tariff_provider="dynamic",
            dynamic_rates_entity="event.rates",
        )
    )
    assert res.status is Status.WARN


@pytest.mark.parametrize("failure", [None, "http", "errors", "shape", "three", "negative"])
@respx.mock
async def test_check_octopus_agreement_rates(failure: str | None) -> None:
    from tests.octopus_helpers import agreement_failure, agreement_payload, token_response

    respx.post("http://octo.test/v1/graphql/").mock(side_effect=[
        token_response(), httpx.Response(200, json={"data": {"plannedDispatches": []}}),
        agreement_failure(failure) if failure else httpx.Response(200, json=agreement_payload()),
    ])
    respx.get(url__startswith="http://octo.test/v1/products/").mock(
        return_value=httpx.Response(200, json={"count": 0, "next": None, "results": []})
    )
    result = await check_tariff_provider(_octopus_settings())
    if failure:
        assert result.status is Status.WARN
        assert "no live rates (" in result.detail
        assert "plans fall back to the fixed rate/window" in result.detail
    else:
        assert result.status is Status.OK
        assert result.detail == (
            "day 36.28p / night 6.60p (account agreement), 0 planned dispatch(es)"
        )
    assert "sk_test" not in result.detail
    assert "jwt-private" not in result.detail


def _octopus_settings() -> Settings:
    return Settings(
        ha_url=HA, ha_token="tok", tariff_provider="octopus_intelligent",
        octopus_api_url="http://octo.test/v1", octopus_api_key="sk_test",
        octopus_account_number="A-1234ABCD", octopus_product_code="INTELLI-VAR-22-10-14",
        octopus_tariff_code="E-1R-INTELLI-VAR-22-10-14-A",
    )


@respx.mock
async def test_tariff_health_keeps_basic_auth_off_graphql(monkeypatch: pytest.MonkeyPatch) -> None:
    from ha_spark.energy import octopus
    from tests import octopus_helpers

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime(2026, 11, 12, tzinfo=UTC).astimezone(tz or UTC)

    monkeypatch.setattr(health, "datetime", FrozenDatetime)
    monkeypatch.setattr(octopus, "datetime", FrozenDatetime)
    monkeypatch.setattr(octopus_helpers, "datetime", FrozenDatetime)
    graphql = respx.post("http://octo.test/v1/graphql/").mock(side_effect=[
        octopus_helpers.token_response(),
        httpx.Response(200, json={"data": {"plannedDispatches": []}}),
        httpx.Response(200, json=octopus_helpers.agreement_payload()),
    ])
    account = respx.get("http://octo.test/v1/accounts/A-1234ABCD/").respond(200, json={
        "properties": [{"electricity_meter_points": [{
            "mpan": "fixture-import", "is_export": False, "agreements": [{
                "tariff_code": "E-1R-FIXTURE-A", "valid_from": "2026-01-01T00:00:00Z",
                "valid_to": None,
            }],
        }]}],
    })
    rates = respx.get(url__startswith="http://octo.test/v1/products/FIXTURE/").respond(
        200, json={"next": None, "results": []},
    )
    result = await check_tariff_provider(_octopus_settings().model_copy(update={
        "octopus_product_code": "", "octopus_tariff_code": "",
    }))

    assert result.status is Status.OK
    assert "account agreement" in result.detail
    assert graphql.call_count == 3
    for call in graphql.calls:
        assert not call.request.headers.get("Authorization", "").lower().startswith("basic ")
    for route in (account, rates):
        assert route.calls.last.request.headers.get("Authorization", "").startswith("Basic ")


@respx.mock
async def test_check_tariff_provider_octopus_intelligent_ok() -> None:
    now = datetime.now(UTC)  # Rates must overlap the request window.
    respx.post("http://octo.test/v1/graphql/").mock(
        side_effect=[
            httpx.Response(200, json={"data": {"obtainKrakenToken": {"token": "jwt-abc"}}}),
            httpx.Response(200, json={"data": {"plannedDispatches": []}}),
        ]
    )
    respx.get(url__startswith="http://octo.test/v1/products/").mock(
        return_value=httpx.Response(200, json={"next": None, "results": [{
            "valid_from": (now - timedelta(hours=1)).isoformat(),
            "valid_to": (now + timedelta(hours=1)).isoformat(),
            "value_inc_vat": 12.0,
        }]})
    )
    res = await check_tariff_provider(_octopus_settings())
    assert res.status is Status.OK


@respx.mock
async def test_check_tariff_provider_octopus_intelligent_auth_failure_warns() -> None:
    respx.route(url__startswith="http://octo.test").mock(return_value=httpx.Response(401))
    res = await check_tariff_provider(_octopus_settings())
    assert res.status is Status.WARN
    assert "sk_test" not in res.detail


@respx.mock
async def test_check_tariff_provider_discovers_codes_with_account_credentials() -> None:
    now = datetime.now(UTC)
    respx.post("http://octo.test/v1/graphql/").mock(side_effect=[
        httpx.Response(200, json={"data": {"obtainKrakenToken": {"token": "jwt-abc"}}}),
        httpx.Response(200, json={"data": {"plannedDispatches": []}}),
    ])
    respx.get("http://octo.test/v1/accounts/A-1234ABCD/").mock(return_value=httpx.Response(
        200, json={"properties": [{"electricity_meter_points": [{
            "mpan": "private-id", "is_export": False, "agreements": [{
                "tariff_code": "E-1R-INTELLI-VAR-24-10-29-C",
                "valid_from": (now - timedelta(days=1)).isoformat(), "valid_to": None,
            }],
        }]}]},
    ))
    rates = respx.get(url__startswith="http://octo.test/v1/products/INTELLI-VAR-24-10-29/").mock(
        return_value=httpx.Response(200, json={"next": None, "results": [{
            "valid_from": (now - timedelta(hours=1)).isoformat(),
            "valid_to": (now + timedelta(hours=1)).isoformat(),
            "value_inc_vat": 12.0,
        }]})
    )
    res = await check_tariff_provider(_octopus_settings().model_copy(update={
        "octopus_product_code": "", "octopus_tariff_code": "",
    }))
    assert res.status is Status.OK
    assert rates.called


@respx.mock
async def test_check_tariff_provider_warns_without_exposing_account_or_mpan() -> None:
    respx.post("http://octo.test/v1/graphql/").mock(side_effect=[
        httpx.Response(200, json={"data": {"obtainKrakenToken": {"token": "jwt-abc"}}}),
        httpx.Response(200, json={"data": {"plannedDispatches": []}}),
        # The shared token (#688) is rejected, then its one refresh fails too.
        httpx.Response(401), httpx.Response(401),
    ])
    respx.get("http://octo.test/v1/accounts/A-1234ABCD/").mock(
        return_value=httpx.Response(200, json={"properties": [{"electricity_meter_points": [
            {"mpan": mpan, "is_export": False, "agreements": []}
            for mpan in ("private-one", "private-two")
        ]}]})
    )
    res = await check_tariff_provider(_octopus_settings().model_copy(update={
        "octopus_product_code": "", "octopus_tariff_code": "",
    }))
    assert res.status is Status.WARN
    assert "multiple import meter points" in res.detail
    assert "fixed rate/window" in res.detail
    assert all(value not in res.detail for value in (
        "sk_test", "A-1234ABCD", "private-one", "private-two"
    ))


@pytest.mark.parametrize("failure", ["http", "tariff"])
@respx.mock
async def test_check_tariff_provider_warns_when_discovery_fails(failure: str) -> None:
    now = datetime.now(UTC)
    respx.post("http://octo.test/v1/graphql/").mock(side_effect=[
        httpx.Response(200, json={"data": {"obtainKrakenToken": {"token": "jwt-abc"}}}),
        httpx.Response(200, json={"data": {"plannedDispatches": []}}),
        # The shared token (#688) is rejected, then its one refresh fails too.
        httpx.Response(401), httpx.Response(401),
    ])
    response = (httpx.Response(401) if failure == "http" else httpx.Response(200, json={
        "properties": [{"electricity_meter_points": [{
            "mpan": "private-id", "is_export": False, "agreements": [{
                "tariff_code": "invalid",
                "valid_from": (now - timedelta(days=1)).isoformat(), "valid_to": None,
            }],
        }]}],
    }))
    respx.get("http://octo.test/v1/accounts/A-1234ABCD/").mock(return_value=response)
    res = await check_tariff_provider(_octopus_settings().model_copy(update={
        "octopus_product_code": "", "octopus_tariff_code": "",
    }))
    assert res.status is Status.WARN
    assert "fixed rate/window" in res.detail
    assert all(value not in res.detail for value in ("sk_test", "A-1234ABCD", "private-id"))


@respx.mock
async def test_check_export_event_provider_axle_reports_event() -> None:
    now = datetime.now(UTC)
    respx.get("http://axle.test/vpp/home-assistant/event").mock(
        return_value=httpx.Response(
            200,
            json={
                "start_time": (now + timedelta(hours=1)).isoformat(),
                "end_time": (now + timedelta(hours=2)).isoformat(),
                "import_export": "export",
                "updated_at": now.isoformat(),
            },
        )
    )
    res = await check_export_event_provider(
        Settings(
            ha_url=HA,
            ha_token="tok",
            export_event_provider="axle",
            axle_api_url="http://axle.test",
            axle_api_key="secret-token",
        )
    )

    assert res.status is Status.OK
    assert "export event" in res.detail
    assert res.name == "Export event provider"


@pytest.mark.parametrize("source", ["api", "calendar"])
@respx.mock
async def test_check_export_event_provider_reports_no_event_as_ok(source: str) -> None:
    updated_at = "2026-09-12T15:55:00+00:00"
    if source == "api":
        respx.get("http://axle.test/vpp/home-assistant/event").mock(
            return_value=httpx.Response(
                200,
                json={
                    "start_time": None,
                    "end_time": None,
                    "import_export": None,
                    "opted_out": False,
                    "updated_at": updated_at,
                },
            )
        )
        settings = Settings(
            ha_url=HA,
            ha_token="tok",
            export_event_provider="axle",
            axle_api_url="http://axle.test",
            axle_api_key="secret-token",
        )
    else:
        respx.get(f"{HA}/api/states/calendar.axle_event").mock(
            return_value=httpx.Response(
                200,
                json={
                    "entity_id": "calendar.axle_event",
                    "state": "off",
                    "attributes": {
                        "friendly_name": "Example Axle event",
                        "import_export": None,
                        "updated_at": updated_at,
                    },
                },
            )
        )
        settings = Settings(
            ha_url=HA,
            ha_token="tok",
            export_event_provider="axle",
            axle_event_entity="calendar.axle_event",
        )

    result = await check_export_event_provider(settings)

    assert result.name == "Export event provider"
    assert result.status is Status.OK
    assert "no event scheduled" in result.detail


@respx.mock
async def test_check_export_event_provider_axle_failure_warns_without_secret() -> None:
    respx.get("http://axle.test/vpp/home-assistant/event").mock(
        return_value=httpx.Response(401)
    )
    res = await check_export_event_provider(
        Settings(
            ha_url=HA,
            ha_token="tok",
            export_event_provider="axle",
            axle_api_url="http://axle.test",
            axle_api_key="secret-token",
        )
    )

    assert res.status is Status.WARN
    assert "secret-token" not in res.detail


# --- Ollama check ---


@respx.mock
async def test_check_ollama_ok() -> None:
    respx.get(f"{OLLAMA}/api/tags").mock(
        return_value=httpx.Response(200, json={"models": [{"name": "qwen3:14b"}]})
    )
    res = await check_ollama(Settings(ollama_url=OLLAMA, ollama_model="qwen3:14b"))
    assert res.status is Status.OK


@respx.mock
async def test_check_ollama_model_missing_warns() -> None:
    respx.get(f"{OLLAMA}/api/tags").mock(
        return_value=httpx.Response(200, json={"models": [{"name": "llama3:8b"}]})
    )
    res = await check_ollama(Settings(ollama_url=OLLAMA, ollama_model="qwen3:14b"))
    assert res.status is Status.WARN
    assert "not pulled" in res.detail


@respx.mock
async def test_check_ollama_unreachable_warns() -> None:
    respx.get(f"{OLLAMA}/api/tags").mock(side_effect=httpx.ConnectError("down"))
    res = await check_ollama(Settings(ollama_url=OLLAMA, ollama_model="qwen3:14b"))
    assert res.status is Status.WARN
    assert "unreachable" in res.detail


# --- SQLite check ---


async def test_check_sqlite_ok(tmp_path: Path) -> None:
    db = tmp_path / "data" / "ha_spark.db"
    res = await check_sqlite(Settings(db_path=str(db)))
    assert res.status is Status.OK
    assert db.exists()


# --- Load history check ---


def _hourly_rows(days: int) -> list[dict[str, Any]]:
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return [
        {"start": (today - timedelta(days=d, hours=-h)).timestamp() * 1000, "change": 1.0}
        for d in range(days, 0, -1)
        for h in range(24)
    ]


async def test_check_load_history_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_stats(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return _hourly_rows(days=14)

    monkeypatch.setattr(health, "statistics_during_period", fake_stats)
    res = await check_load_history(Settings())
    assert res.status is Status.OK
    assert "slot profile ready" in res.detail


async def test_check_load_history_warns_when_thin(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_stats(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return _hourly_rows(days=3)

    monkeypatch.setattr(health, "statistics_during_period", fake_stats)
    res = await check_load_history(Settings())
    assert res.status is Status.WARN
    assert "backfill-load" in res.detail


async def test_check_load_history_warns_when_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_stats(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(health, "statistics_during_period", fake_stats)
    res = await check_load_history(Settings())
    assert res.status is Status.WARN
    assert "no hourly history" in res.detail


async def test_check_load_history_warns_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        raise RuntimeError("ws down")

    monkeypatch.setattr(health, "statistics_during_period", boom)
    res = await check_load_history(Settings())
    assert res.status is Status.WARN


# --- Entity config check ---


def test_check_entity_config_warns_when_unset() -> None:
    res = check_entity_config(Settings())
    assert res.status is Status.WARN
    assert "soc_entity" in res.detail


def test_check_entity_config_ok_when_set() -> None:
    res = check_entity_config(
        Settings(
            soc_entity="sensor.a",
            battery_voltage_entity="sensor.b",
            battery_power_entity="sensor.power",
            solar_tomorrow_entity="sensor.c",
            octopus_rate_entity="sensor.d",
            dispatch_entity="binary_sensor.e",
            ev_plug_entity="sensor.f",
            ev_status_entity="sensor.g",
            consumption_energy_entity="sensor.h",
            charge_current_entity="number.i",
            inverter_power_switch_entity="select.j",
            ha_template_charge_needed_entity="sensor.k",
        )
    )
    assert res.status is Status.OK


@pytest.mark.parametrize("state", ["unknown", "unavailable"])
@respx.mock
async def test_check_ev_status_warns_when_unreadable(state: str) -> None:
    respx.get(f"{HA}/api/states/sensor.ev").mock(
        return_value=httpx.Response(
            200, json={"entity_id": "sensor.ev", "state": state, "attributes": {}}
        )
    )

    result = await check_ev_status(Settings(ha_url=HA, ha_token="t", ev_status_entity="sensor.ev"))

    assert result.status is Status.WARN
    assert "unreadable" in result.detail


@respx.mock
async def test_check_ev_status_warns_when_entity_is_missing() -> None:
    respx.get(f"{HA}/api/states/sensor.ev").mock(return_value=httpx.Response(404))

    result = await check_ev_status(Settings(ha_url=HA, ha_token="t", ev_status_entity="sensor.ev"))

    assert result.status is Status.WARN
    assert "unreadable" in result.detail


# --- WebSocket probe + check ---


async def _auth_ok_handler(ws: ServerConnection) -> None:
    await ws.send(json.dumps({"type": "auth_required", "ha_version": "2026.5.4"}))
    auth = json.loads(await ws.recv())
    assert auth["type"] == "auth"
    await ws.send(json.dumps({"type": "auth_ok", "ha_version": "2026.5.4"}))


async def _auth_reject_handler(ws: ServerConnection) -> None:
    await ws.send(json.dumps({"type": "auth_required"}))
    await ws.recv()
    await ws.send(json.dumps({"type": "auth_invalid", "message": "bad token"}))


async def test_ws_probe_success() -> None:
    async with serve(_auth_ok_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        version = await HomeAssistantWebSocket.probe(
            f"ws://127.0.0.1:{port}/api/websocket", "test-token", timeout=5
        )
    assert version == "2026.5.4"


async def test_ws_probe_auth_reject() -> None:
    async with serve(_auth_reject_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        with pytest.raises(HomeAssistantAuthError):
            await HomeAssistantWebSocket.probe(
                f"ws://127.0.0.1:{port}/api/websocket", "test-token", timeout=5
            )


async def test_check_ha_websocket_unreachable_fails() -> None:
    # Nothing is listening on port 1 → probe errors → check reports FAIL.
    res = await check_ha_websocket(Settings(ha_url="http://127.0.0.1:1", ha_token="tok"))
    assert res.status is Status.FAIL
    # The class name is ours; the probe's exception text is not shown.
    assert "ConnectionRefusedError" in res.detail


async def test_check_ha_websocket_auth_rejected_is_named() -> None:
    async with serve(_auth_reject_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        res = await check_ha_websocket(
            Settings(ha_url=f"http://127.0.0.1:{port}", ha_token="tok")
        )
    assert res.status is Status.FAIL
    assert res.detail.endswith(": auth rejected: auth_invalid")
    # Home Assistant's own rejection text must not be echoed.
    assert "bad token" not in res.detail


async def test_check_ha_websocket_wrong_server_is_not_called_rejected_auth() -> None:
    async def other_server(ws: ServerConnection) -> None:
        await ws.send(json.dumps({"type": "Welcome, CANARY_TYPE"}))
        await ws.wait_closed()

    async with serve(other_server, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        res = await check_ha_websocket(
            Settings(ha_url=f"http://127.0.0.1:{port}", ha_token="tok")
        )
    assert res.status is Status.FAIL
    assert res.detail.endswith(": unexpected first message: unknown")


async def test_check_ha_websocket_hides_the_close_reason() -> None:
    canary = "CANARY_CLOSE_REASON"

    async def close_handler(ws: ServerConnection) -> None:
        await ws.send(json.dumps({"type": "auth_required"}))
        await ws.recv()
        await ws.close(1011, canary)

    async with serve(close_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        res = await check_ha_websocket(
            Settings(ha_url=f"http://127.0.0.1:{port}", ha_token="tok")
        )
    assert res.status is Status.FAIL
    # The numeric close code is kept so the failure is still specific.
    assert "code=1011" in res.detail
    assert canary not in res.detail


async def test_check_ha_websocket_dropped_connection_fails() -> None:
    async def drop(ws: ServerConnection) -> None:
        ws.transport.abort()  # No close frame, as when the network goes away.

    async with serve(drop, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        res = await check_ha_websocket(
            Settings(ha_url=f"http://127.0.0.1:{port}", ha_token="tok")
        )
    assert res.status is Status.FAIL
    assert res.detail.endswith(": ConnectionClosed (code=None)")


async def test_check_ha_websocket_names_the_http_status() -> None:
    def refuse(connection: ServerConnection, request: Request) -> Response:
        return connection.respond(HTTPStatus.NOT_FOUND, "CANARY_BODY")

    async with serve(_auth_ok_handler, "127.0.0.1", 0, process_request=refuse) as server:
        port = server.sockets[0].getsockname()[1]
        res = await check_ha_websocket(
            Settings(ha_url=f"http://127.0.0.1:{port}", ha_token="tok")
        )
    assert res.status is Status.FAIL
    assert res.detail.endswith(": InvalidStatus (status=404)")


# --- household clock and inverter clock (#161) ---

HUB = "solis_control"  # the legacy overlay hub; empty by default from 0.31
CLOCK = f"{HA}/api/states/sensor.solis_control_inverter_clock"


@respx.mock
async def test_check_ha_timezone_ok_when_it_matches_the_household_clock() -> None:
    respx.get(f"{HA}/api/config").mock(
        return_value=httpx.Response(200, json={"time_zone": "Europe/London"})
    )
    res = await check_ha_timezone(Settings(ha_url=HA, ha_token="tok"))
    assert res.status is Status.OK


@respx.mock
async def test_check_ha_timezone_warns_on_a_mismatch() -> None:
    respx.get(f"{HA}/api/config").mock(
        return_value=httpx.Response(200, json={"time_zone": "UTC"})
    )
    res = await check_ha_timezone(Settings(ha_url=HA, ha_token="tok"))
    assert res.status is Status.WARN
    assert "UTC" in res.detail and "Europe/London" in res.detail


@respx.mock
async def test_check_ha_timezone_warns_when_unreadable() -> None:
    respx.get(f"{HA}/api/config").mock(side_effect=httpx.ConnectError("boom"))
    res = await check_ha_timezone(Settings(ha_url=HA, ha_token="tok"))
    assert res.status is Status.WARN


# One whole-second instant for both the reading's face and its `last_updated`,
# as the inverter clock has no sub-second field.
_READ_AT = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=5)


@pytest.fixture(autouse=True)
def _fresh_read_at() -> None:
    # Per test, not once at import: in a long suite run the reading would
    # otherwise age past the clock check's 60 s staleness limit.
    global _READ_AT
    _READ_AT = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=5)


def _clock_state(value: str, age: timedelta = timedelta(seconds=5)) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "entity_id": "sensor.solis_control_inverter_clock",
            "state": value,
            "last_updated": (_READ_AT - age + timedelta(seconds=5)).isoformat(),
        },
    )


def _clock_face(offset: timedelta) -> str:
    from zoneinfo import ZoneInfo

    face = _READ_AT.astimezone(ZoneInfo("Europe/London")) + offset
    return f"{face.year % 100},{face.month},{face.day},{face.hour},{face.minute},{face.second}"


@respx.mock
async def test_check_inverter_clock_ok_within_tolerance() -> None:
    respx.get(CLOCK).mock(return_value=_clock_state(_clock_face(timedelta(seconds=35))))
    res = await check_inverter_clock(Settings(ha_url=HA, ha_token="tok", solis_control_hub=HUB))
    assert res.status is Status.OK
    assert "35 s ahead" in res.detail


@respx.mock
async def test_check_inverter_clock_warns_above_tolerance() -> None:
    respx.get(CLOCK).mock(return_value=_clock_state(_clock_face(timedelta(minutes=-6))))
    res = await check_inverter_clock(Settings(ha_url=HA, ha_token="tok", solis_control_hub=HUB))
    assert res.status is Status.WARN
    assert "6 min behind" in res.detail
    assert "sync-clock" in res.detail


@respx.mock
async def test_check_inverter_clock_fails_at_thirty_minutes() -> None:
    respx.get(CLOCK).mock(return_value=_clock_state(_clock_face(timedelta(hours=-1))))
    res = await check_inverter_clock(Settings(ha_url=HA, ha_token="tok", solis_control_hub=HUB))
    assert res.status is Status.FAIL
    assert "60 min behind" in res.detail


@respx.mock
async def test_check_inverter_clock_warns_when_stale() -> None:
    respx.get(CLOCK).mock(
        return_value=_clock_state(_clock_face(timedelta(0)), age=timedelta(minutes=5))
    )
    res = await check_inverter_clock(Settings(ha_url=HA, ha_token="tok", solis_control_hub=HUB))
    assert res.status is Status.WARN
    assert "s old" in res.detail


@respx.mock
async def test_check_inverter_clock_warns_when_unreadable() -> None:
    respx.get(CLOCK).mock(return_value=_clock_state("unavailable"))
    res = await check_inverter_clock(Settings(ha_url=HA, ha_token="tok", solis_control_hub=HUB))
    assert res.status is Status.WARN
    assert "unreadable" in res.detail


@respx.mock
async def test_check_inverter_clock_warns_when_the_entity_is_missing() -> None:
    respx.get(CLOCK).mock(return_value=httpx.Response(404))
    res = await check_inverter_clock(Settings(ha_url=HA, ha_token="tok", solis_control_hub=HUB))
    assert res.status is Status.WARN
    assert "overlay" in res.detail


def test_inverter_clock_failure_is_not_critical() -> None:
    assert exit_code([_r("Inverter clock", Status.FAIL)]) == 2


@respx.mock
async def test_check_inverter_clock_fails_at_thirty_minutes_whatever_the_tolerance() -> None:
    respx.get(CLOCK).mock(return_value=_clock_state(_clock_face(timedelta(minutes=30))))
    settings = Settings(
        ha_url=HA, ha_token="tok", solis_control_hub=HUB, inverter_clock_tolerance_minutes=29.9
    )
    res = await check_inverter_clock(settings)
    assert res.status is Status.FAIL


@respx.mock
async def test_health_reports_tariff_and_disabled_export_source_separately() -> None:
    settings = Settings(ha_url=HA, ha_token="tok", axle_api_key="unused")
    tariff = await check_tariff_provider(settings)
    events = await check_export_event_provider(settings)
    assert tariff.name == "Tariff provider"
    assert "fixed" in tariff.detail
    assert events.name == "Export event provider"
    assert events.status is Status.OK
    assert "disabled" in events.detail


def test_hold_release_warns_only_while_a_release_is_refused(tmp_path) -> None:
    from ha_spark.authority import HoldDevice, HoldRecord
    from ha_spark.health import check_hold_release
    from tests.authority_helpers import seed_authority

    settings = Settings(ha_url="http://ha.test", ha_token="t", db_path=str(tmp_path / "e.db"))
    store = seed_authority(settings, "protect")
    assert check_hold_release(settings) == []
    record = HoldRecord(
        cause="ev", started_at=datetime(2026, 6, 10, 20, 0, tzinfo=UTC), confirmed=True,
        device=HoldDevice(driver="solis", power_switch="select.secret_switch", hub="h", slave=1),
        release_refused_since=datetime(2026, 6, 10, 21, 0, tzinfo=UTC),
        release_refused_reason="switch_unreadable",
    )
    store.save_holds((record,))
    (result,) = check_hold_release(settings)
    assert result.status is Status.WARN
    assert "power switch unreadable" in result.detail
    assert "secret_switch" not in result.detail
    store.save_holds(())
    assert check_hold_release(settings) == []
