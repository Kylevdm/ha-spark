from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from ha_spark.agent import tools
from ha_spark.config import Settings
from ha_spark.energy.models import FreeSession, LoadForecast
from ha_spark.energy.plan_run import StoredPlanRun
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus
from tests.test_plan_timeline import stored_run
from tests.test_solar_forecasts import _frozen_clock

AT = datetime(2026, 1, 12, 1, tzinfo=UTC)


def snapshot_run(
    *, at: datetime = AT, forecast: LoadForecast | None = None,
    free_sessions: tuple[FreeSession, ...] = (),
) -> StoredPlanRun:
    measurement = SocMeasurement(
        status=SocStatus.OK, observed_at=at, reported_at=at,
        value=40.0, raw_state="40", age_s=0.0, max_age_s=600.0,
    )
    stored = stored_run(measurement=measurement, free_sessions=free_sessions)
    if forecast is None:
        return stored
    run = stored.run
    return replace(stored, run=replace(
        run, plan=replace(run.plan, load_kwh=forecast.total_kwh),
        load_source=forecast.source, forecast=forecast,
    ))


def _settings(tmp_path: Path) -> Settings:
    return Settings(  # type: ignore[call-arg]
        ha_url="http://ha.test", ha_token="x", db_path=str(tmp_path / "t.db")
    )


def test_get_plan_returns_entities(tmp_path: Path) -> None:
    stored = snapshot_run()
    result = tools.get_plan(_settings(tmp_path), stored.run.plan, stored, AT, "authority_unknown")
    assert result.generated_at is not None
    assert isinstance(result.plan, list)


@pytest.mark.parametrize("mode", ["observe", "protect", "optimise"])
def test_get_state_reports_operating_mode(tmp_path: Path, mode) -> None:
    s = Settings(  # type: ignore[call-arg]
        ha_url="http://ha.test", ha_token="x", db_path=str(tmp_path / "t.db"), inverter="solis"
    )
    result = tools.get_state(s, snapshot_run(), AT, mode)
    assert result.operating_mode == mode
    assert result.devices == [
        {"id": "main_inverter", "type": "inverter", "driver": "solis"}
    ]


async def test_get_context_lists_added_facts(tmp_path: Path, monkeypatch) -> None:
    s = _settings(tmp_path)
    from ha_spark.energy import context

    monkeypatch.setattr(context, "datetime", _frozen_clock(AT))
    async with context.ContextStore(s.db_path) as store:
        await store.add("away", date(2026, 7, 1), date(2026, 7, 5), note="holiday")
    result = await tools.get_context(s)
    assert result.facts[0]["kind"] == "away"
    assert result.facts[0]["note"] == "holiday"


def test_get_forecast_returns_day_order_slots_and_served_date() -> None:
    """The forecast response carries the unrotated 48-value day profile and its
    served date (#397) — never the horizon-order ``inputs.load_slots``."""
    slots = [float(i) for i in range(48)]
    stored = snapshot_run(forecast=LoadForecast(
        total_kwh=12.0,
        slots=tuple(slots),
        source="slot profile (14d hourly house stats)",
        target_date=date(2026, 1, 12),
    ))
    result = tools.get_forecast(stored, AT)
    assert result.load_kwh == 12.0
    assert result.slots == slots
    assert result.date == "2026-01-12"
    assert result.source == "slot profile (14d hourly house stats)"
