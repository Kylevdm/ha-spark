"""Tests for the NL-copilot grounding (Phase 5)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time
from typing import Any

import pytest

from ha_spark import copilot
from ha_spark.config import Settings
from ha_spark.copilot import COPILOT_SYSTEM, build_grounding, grounded_system_prompt
from ha_spark.energy.models import ChargeIntent, ChargePlan, LoadForecast
from ha_spark.energy.plan_run import PlanRun
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus


def _soc(value: float) -> SocMeasurement:
    now = datetime.now(UTC)
    return SocMeasurement(
        status=SocStatus.OK,
        observed_at=now,
        value=value,
        raw_state=str(value),
        reported_at=now,
        age_s=0.0,
        max_age_s=600.0,
    )

REST = object()  # only forwarded to current_plan (mocked)


def _plan() -> ChargePlan:
    return ChargePlan(
        soc=_soc(42), capacity_kwh=26.88, solar_kwh=8.75, effective_solar_kwh=8.75,
        load_kwh=24.2, cheap_covered_kwh=0.0, usable_now_kwh=5.9,
        deficit_kwh=12.8, buffer_pct=20.0, required_kwh=12.8,
        target_soc=77, window_hours=6.0,
        ev_charging=False, ha_template_needed=None,
        charge_intent=ChargeIntent(
            target_soc_pct=77, soc=_soc(42), window_start=time(23, 30), window_end=time(5, 30)
        ),
    )


@pytest.mark.parametrize("trusted", [True, False])
async def test_build_grounding_renders_plan(monkeypatch: pytest.MonkeyPatch, trusted: bool) -> None:
    plan = replace(_plan(), planned_cost=1.23, baseline_cost=4.56)
    if not trusted:
        plan = replace(plan, soc=replace(plan.soc, status=SocStatus.MALFORMED,
                                         raw_state="private upstream canary"))

    async def fake_current_plan(settings: Settings, rest: Any, **_kw: Any) -> PlanRun:
        return PlanRun(
            plan=plan, inputs=object(), cfg=object(), schedule=object(),  # type: ignore[arg-type]
            load_source="slot profile (14d hourly house stats)",
            forecast=LoadForecast(
                total_kwh=24.2, slots=None, source="slot profile (14d hourly house stats)",
                target_date=date(2026, 1, 12),
            ),
        )

    monkeypatch.setattr(copilot, "current_plan", fake_current_plan)

    grounding = await build_grounding(Settings(), REST)  # type: ignore[arg-type]
    assert grounding is not None
    assert "Charge plan:" in grounding
    assert "Home load forecast 24.20 kWh" in grounding
    assert "slot profile" in grounding
    assert "Why this plan:" in grounding
    if trusted:
        assert "Forecast for this plan: £1.23 (£4.56 without battery)." in grounding
    else:
        assert "SoC is not trusted, so the plan's figures are hidden." in grounding
        assert "SoC state is not a number" in grounding
        for canary in ("77%", "42%", "12.80 kWh", "£1.23", "£4.56", "private upstream canary"):
            assert canary not in grounding


async def test_build_grounding_returns_none_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(settings: Settings, rest: Any) -> PlanRun:
        raise RuntimeError("HA down")

    monkeypatch.setattr(copilot, "current_plan", boom)
    assert await build_grounding(Settings(), REST) is None  # type: ignore[arg-type]


def test_grounded_system_prompt_includes_facts() -> None:
    prompt = grounded_system_prompt("Charge plan:\n  SoC now 42%")
    assert COPILOT_SYSTEM in prompt
    assert "Current plan and live state:" in prompt
    assert "SoC now 42%" in prompt


def test_grounded_system_prompt_handles_missing_plan() -> None:
    prompt = grounded_system_prompt(None)
    assert COPILOT_SYSTEM in prompt
    assert "unavailable" in prompt
