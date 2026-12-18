"""Tests for the single plan-pipeline entry point (`current_plan`, #91)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from ha_spark.config import Settings
from ha_spark.energy import sources
from ha_spark.energy.models import LoadForecast
from ha_spark.energy.plan_run import PlanRun, current_plan
from ha_spark.energy.planner import compute_plan
from ha_spark.energy.report import format_plan
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus
from ha_spark.energy.tariff import fixed_schedule
from ha_spark.energy.topology_record import LoadedTopology
from ha_spark.ha.rest import HomeAssistantRest
from tests.solar_source_helpers import entities_source
from tests.test_native_limits import multi_bank, single
from tests.test_planner_dispatch_purchase import _freeze_sources_clock
from tests.test_planner_limits import NOW, inputs


def _settings(tmp_path: Path, **kw: object) -> Settings:
    return Settings(  # type: ignore[call-arg]
        ha_url="http://ha.test", ha_token="x", db_path=str(tmp_path / "t.db"), **kw
    )


@pytest.mark.parametrize(("inverter", "enabled", "eligible"), [
    ("solis", True, True),
    ("solis", False, False),
    ("alphaess", True, False),
])
@respx.mock
async def test_current_plan_bundles_plan_inputs_and_schedule(
    tmp_path: Path, inverter: str, enabled: bool, eligible: bool,
) -> None:
    respx.route(method="GET").mock(return_value=httpx.Response(404))
    settings = _settings(tmp_path, inverter=inverter, balancing_charge_enabled=enabled)
    reference = NOW - timedelta(days=8)
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        run = await current_plan(
            settings, rest, source=entities_source(settings), balancing_reference_at=reference,
            balancing_reference_is_full=True,
        )
    assert isinstance(run, PlanRun)
    assert run.inputs.balancing_reference_at == (reference if eligible else None)
    assert run.inputs.balancing_reference_is_full is eligible
    # The bundled schedule is the one the planner actually costed against.
    assert run.plan is not None
    assert run.load_source
    assert run.schedule is not None


@pytest.mark.parametrize(("inverter", "enabled", "eligible"), [
    ("solis", True, True),
    ("solis", False, False),
    ("alphaess", True, False),
])
@respx.mock
async def test_current_plan_balancing_current_at_full_soc(
    tmp_path: Path, inverter: str, enabled: bool, eligible: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_sources_clock(monkeypatch, NOW)
    monkeypatch.setattr(sources, "predict_home_load", AsyncMock(
        return_value=LoadForecast(total_kwh=24, slots=(0.5,) * 48, source="test"),
    ))
    respx.route(method="GET").mock(return_value=httpx.Response(404))
    settings = _settings(tmp_path, inverter=inverter, balancing_charge_enabled=enabled)
    reference = NOW - timedelta(days=8)
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        run = await current_plan(
            settings, rest, source=entities_source(settings), balancing_reference_at=reference,
            soc=SocMeasurement(SocStatus.OK, NOW, value=100),
        )
    assert run.plan.charge_intent.balancing_current is eligible


@respx.mock
async def test_current_plan_costs_against_the_configured_provider(tmp_path: Path) -> None:
    """The fixed provider reproduces a hand-built fixed schedule byte-for-byte."""
    respx.route(method="GET").mock(return_value=httpx.Response(404))
    settings = _settings(tmp_path, tariff_provider="fixed")
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        run = await current_plan(settings, rest, source=entities_source(settings))
    assert run.schedule == fixed_schedule(run.inputs, run.cfg)


@respx.mock
async def test_multi_bank_plan_keeps_supported_limits_and_reports_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_sources_clock(monkeypatch, NOW)
    monkeypatch.setattr(sources, "predict_home_load", AsyncMock(
        return_value=LoadForecast(total_kwh=24, slots=(0.5,) * 48, source="test"),
    ))
    respx.route(method="GET").mock(return_value=httpx.Response(404))
    settings = _settings(
        tmp_path, tariff_provider="fixed", timezone="UTC", inverter="solis",
        solis_control_hub="solis_control", battery_capacity_kwh=100, battery_voltage_v=52,
        charge_strategy="fill",
    )
    topology = multi_bank()
    supported = single()
    limits = LoadedTopology(
        "native", 2, topology, supported_revision=1, supported_topology=supported,
    )
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        run = await current_plan(
            settings, rest, source=entities_source(settings), soc=inputs().soc, limits=limits,
            major_loads=(), retired=False,
        )

    plan = run.plan
    assert plan.limits_source == "native"
    assert plan.topology == supported
    assert plan.effective_limits is not None
    assert plan.effective_limits.inverters[0].charge_a == 40
    preview = plan.limits_preview
    assert preview is not None
    assert preview.limits_source == "native (preview only)"
    reason = "planning across several banks or connections arrives with per-bank SoC"
    assert preview.limits_reason == reason
    assert preview.effective_limits is not None
    bank, = preview.effective_limits.banks
    assert bank.id == "bank" and bank.charge_a == 50

    assert run.why.limits_source == "native"
    assert run.why.effective_limits is not None
    assert run.why.effective_limits.charge_kw == pytest.approx(2.08)
    why_preview = run.why.limits_preview
    assert why_preview is not None
    assert why_preview.limits_source == "preview"
    assert why_preview.target_soc == preview.target_soc
    assert why_preview.reason == reason
    report = format_plan(plan, run.load_source, tz=run.tz, why=run.why)
    assert (
        "    Preview limits: Native preview; charge 2.60 kW DC; "
        "discharge 3.25 kW; import 19.20 kW; site export 3.68 kW."
    ) in report.splitlines()
    assert f"    Preview target: {preview.target_soc:.0f}% SoC." in report.splitlines()
    assert "    The native preview is for display only; it is not applied." in report.splitlines()
    assert f"    {reason}" in report.splitlines()

    # The single-bank preview is a projection, not permission to plan the whole topology.
    refused = compute_plan(run.inputs, run.cfg, run.schedule, topology=topology)
    assert refused.limits_reason == (
        "Planning limits are unavailable: the limit settings are outside the supported range."
    )
    assert refused.effective_limits is None
    assert refused.required_kwh == 0
    assert refused.charge_intent.export is None
    assert refused.charge_intent.daytime_windows == ()
