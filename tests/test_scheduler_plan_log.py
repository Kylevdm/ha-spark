"""The daemon logs a redacted explanation but returns the owner projection."""

import logging
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from ha_spark.config import Settings
from ha_spark.energy import scheduler
from ha_spark.energy.topology import InverterAllocation
from tests.solar_source_helpers import entities_source
from tests.test_plan_timeline import stored_run
from tests.test_scheduler import _AmpsDevice, _patch_run_once_io


async def test_run_once_plan_log_omits_owner_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    settings = Settings(ha_url="http://ha.test", ha_token="x", db_path=str(tmp_path / "test.db"))
    run = stored_run().run
    preview = replace(run.plan, limits_source="native (preview only)", inverter_allocations=(
        InverterAllocation(inverter_id="owner-preview-canary", charge_a=22),
    ))
    plan = replace(run.plan, limits_preview=preview,
                   hardware_limit_reason="Charging limited by hardware: owner-bank-canary.",
                   inverter_allocations=(
                       InverterAllocation(inverter_id="owner-inverter-canary", charge_a=35),
                   ))
    run = replace(run, plan=plan)
    _patch_run_once_io(monkeypatch, plan, _AmpsDevice({plan.soc_now: 35}, 50))
    monkeypatch.setattr(scheduler, "current_plan", AsyncMock(return_value=run))

    with caplog.at_level(logging.INFO, logger=scheduler.__name__):
        result = await scheduler.run_once(settings, source=entities_source(settings))
    assert "Why this plan:" in caplog.text
    assert "Charging limited by hardware." in caplog.text
    assert "Charge allocation: 1 inverter: 35 A." in caplog.text
    for canary in ("owner-bank-canary", "owner-inverter-canary", "owner-preview-canary"):
        assert canary not in caplog.text
        assert canary in result.text
