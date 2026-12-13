"""Health on native sites reports the integration's hold gates, not add-on options."""
from inspect import iscoroutinefunction
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ha_spark import health
from ha_spark.config import Settings
from ha_spark.energy.evidence_freshness import check_report_time
from ha_spark.health import Status

ADDON_EXTRA: dict = {}


class FakeRest:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def addon_evidence(monkeypatch):
    """The add-on's own read: every source it knows, of which only some survive."""
    ADDON_EXTRA.clear()

    async def read(settings, rest, dispatches, *, report_times, **kwargs):
        now = health.datetime.now(health.UTC)
        freshness = {"ev_status": check_report_time(
            None, now=now, max_age_s=300, option="ev_status_max_age_seconds"), **ADDON_EXTRA}
        if "octopus_dispatch" in report_times:
            freshness["octopus_dispatch"] = check_report_time(
                report_times["octopus_dispatch"], now=now,
                max_age_s=settings.octopus_dispatch_max_age_seconds,
                option="octopus_dispatch_max_age_seconds")
        return SimpleNamespace(freshness=freshness, battery_direction="charging")

    monkeypatch.setattr(health, "HomeAssistantRest", FakeRest)
    monkeypatch.setattr(health, "read_dispatches_and_live",
                        AsyncMock(return_value=((), None, None)))
    monkeypatch.setattr(health, "read_dispatch_evidence", read)


@pytest.mark.parametrize("ev_entity", ["", "sensor.ev_energy"])
async def test_health_warns_when_a_dispatch_is_seen_without_ev_energy(monkeypatch, ev_entity):
    monkeypatch.setattr(health, "submit_socket", AsyncMock(return_value=None))
    monkeypatch.setattr(health, "read_dispatches_and_live",
                        AsyncMock(return_value=((), True, True)))
    rows = await health.check_evidence_freshness(Settings(
        supervisor_token="unused", derive_grid_import_entity="sensor.grid_import",
        derive_ev_charge_entity=ev_entity,
    ))
    warnings = [row for row in rows if row.name == "Derived EV component"]
    if ev_entity:
        assert warnings == []
    else:
        assert len(warnings) == 1
        assert warnings[0].status is Status.WARN
        assert "EV dispatch" in warnings[0].detail
        assert "derive_ev_charge_entity" in warnings[0].detail


@pytest.mark.parametrize("grid_entity", ["sensor.grid_import", ""])
async def test_health_octopus_ev_warning_requires_derived_base_load(
    monkeypatch, tmp_path, grid_entity,
):
    for name in dir(health):
        if name.startswith("check_") and iscoroutinefunction(getattr(health, name)):
            monkeypatch.setattr(health, name, AsyncMock(return_value=health.CheckResult(
                name, Status.OK, "",
            )))
    monkeypatch.setattr(health, "check_evidence_freshness", AsyncMock(side_effect=OSError))
    rows = await health.run_health(Settings(
        supervisor_token="unused", tariff_provider="octopus_intelligent",
        derive_grid_import_entity=grid_entity, db_path=str(tmp_path / "db"),
    ))
    warnings = [row for row in rows if row.name == "Derived EV component"]
    if not grid_entity:
        assert warnings == []
        return
    warning, = warnings
    assert warning.status is Status.WARN
    assert "octopus_intelligent" in warning.detail
    assert "derive_ev_charge_entity" in warning.detail


def view(evidence):
    return SimpleNamespace(error=None, integration_link={
        "authority_owner": "integration", "state": "connected", "evidence": evidence})


async def test_integration_evidence_uses_snapshot_and_keeps_supplier(monkeypatch):
    monkeypatch.setattr(health, "submit_socket", AsyncMock(return_value=view({
        "ev_status": {"validity": "fresh", "age_s": 12.0, "max_age_s": 123.0,
                      "via_sibling": True},
        "live_dispatch": {"validity": "stale", "age_s": 124.0, "max_age_s": 123.0,
                          "via_sibling": False}})))
    supplier = AsyncMock()
    monkeypatch.setattr(health, "fetch_planned_dispatches", supplier)
    rows = await health.check_evidence_freshness(Settings(
        supervisor_token="unused", tariff_provider="octopus_intelligent",
        octopus_dispatch_max_age_seconds=60))
    assert [r.name for r in rows] == ["Evidence ev_status", "Evidence live_dispatch",
                                     "Evidence octopus_dispatch"]
    assert rows[0].status == Status.OK
    assert rows[0].detail == "integration; fresh; age=12.0s; max-age=123.0s; sibling=yes"
    assert rows[1].status == Status.WARN
    assert rows[2].status == Status.OK and "max-age=60.0s; sibling=no" in rows[2].detail
    supplier.assert_awaited_once()


@pytest.mark.parametrize("change", [
    {"validity": "SECRET"}, {"age_s": True}, {"age_s": float("nan")},
    {"age_s": float("inf")}, {"age_s": 10 ** 1000}, {"age_s": -1}, {"age_s": None},
    {"max_age_s": True}, {"max_age_s": float("inf")}, {"max_age_s": 0},
    {"max_age_s": "SECRET"}, {"via_sibling": "SECRET"},
    {"age_s": 301.0}, {"validity": "stale", "via_sibling": True},
])
async def test_invalid_projection_never_prints_raw_values(monkeypatch, change):
    item = {"validity": "fresh", "age_s": 0.0, "max_age_s": 300.0,
            "via_sibling": False, **change}
    monkeypatch.setattr(health, "submit_socket", AsyncMock(return_value=view({"ev_status": item})))
    rows = await health.check_evidence_freshness(Settings(supervisor_token="unused"))
    assert len(rows) == 1
    assert rows[0].name == "Evidence" and rows[0].status == Status.WARN
    assert rows[0].detail == "integration evidence unavailable"


@pytest.mark.parametrize("raw", [None, {}, "SECRET", {"SECRET": {}}])
async def test_missing_or_unknown_sources_warn(monkeypatch, raw):
    monkeypatch.setattr(health, "submit_socket", AsyncMock(return_value=view(raw)))
    rows = await health.check_evidence_freshness(Settings(supervisor_token="unused"))
    assert len(rows) == 1 and rows[0].detail == "integration evidence unavailable"


@pytest.mark.parametrize("validity", ["unknown", "future"])
def test_missing_age_is_valid_for_unknown_or_future(validity):
    rows = health._integration_evidence_rows({"ev_status": {
        "validity": validity, "age_s": None, "max_age_s": 300, "via_sibling": False}})
    assert rows[0].status == Status.WARN
    assert f"integration; {validity}; age=Nones" in rows[0].detail


async def test_unreachable_link_hides_old_integration_evidence(monkeypatch):
    stale = view({"ev_status": {"validity": "fresh", "age_s": 1.0, "max_age_s": 300.0,
                                "via_sibling": False}})
    stale.integration_link["state"] = "unreachable"
    monkeypatch.setattr(health, "submit_socket", AsyncMock(return_value=stale))
    rows = await health.check_evidence_freshness(Settings(supervisor_token="unused"))
    assert [(r.name, r.status, r.detail) for r in rows] == [
        ("Evidence", Status.WARN, "integration evidence unavailable")]


async def test_sibling_never_claimed_for_ungrouped_sources(monkeypatch):
    item = {"validity": "fresh", "age_s": 1.0, "max_age_s": 300.0, "via_sibling": True}
    monkeypatch.setattr(health, "submit_socket", AsyncMock(
        return_value=view({"dispatch_grid_power": item})))
    rows = await health.check_evidence_freshness(Settings(supervisor_token="unused"))
    assert rows[0].detail == "integration evidence unavailable"


async def test_integration_site_keeps_addon_battery_power_row(monkeypatch):
    now = health.datetime.now(health.UTC)
    ADDON_EXTRA["battery_power"] = check_report_time(
        now, now=now, max_age_s=300, option="battery_power_max_age_seconds")
    monkeypatch.setattr(health, "submit_socket", AsyncMock(return_value=view({
        "ev_status": {"validity": "fresh", "age_s": 1.0, "max_age_s": 300.0,
                      "via_sibling": False}})))
    rows = await health.check_evidence_freshness(Settings(supervisor_token="unused"))
    assert [r.name for r in rows] == ["Evidence ev_status", "Evidence battery_power"]
    assert rows[0].detail.startswith("integration; ")
    assert rows[1].status == Status.OK and "direction=charging" in rows[1].detail
