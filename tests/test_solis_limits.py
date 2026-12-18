"""#537: the legacy Solis driver commands within the effective limits.

With legacy settings the effective per-inverter limit is min(``max_charge_current_a``,
the 62.5 A driver ceiling), and every commanded current is rounded down to whole
amps. The fixed 62.5 A export command is refused when it exceeds an effective
discharge ceiling, and the fallback and the daemon supply guard read the effective
connection import.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, time, timedelta

import pytest

from ha_spark.api.native_apply import build_intents
from ha_spark.devices.execution import ExecutionContext, execution_context
from ha_spark.devices.inverters.solis import (
    FIXED_EXPORT_REFUSAL,
    FallbackSchedule,
    SolisDevice,
    legacy_limits,
    solis_current_a,
    validate_fallback_schedule,
)
from ha_spark.energy.models import ChargeIntent
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus
from ha_spark.energy.supply_guard import SupplyGuard
from ha_spark.energy.topology_record import LoadedTopology
from tests.authority_helpers import legacy_settings as Settings
from tests.native_helpers import native_link
from tests.test_planner import cfg
from tests.test_planner_balancing import DUE, WINDOW, _compute, _idle_inputs
from tests.test_solis_export import FakeRest, _export
from tests.test_solis_export import _intent as _export_intent

pytestmark = pytest.mark.usefixtures("legacy_solis_hub")


@pytest.fixture(autouse=True)
def _skip_read_back_delays(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ha_spark.devices.inverters.solis._READ_BACK_DELAY_SECONDS", 0)


def _device(rest: FakeRest, tmp_path, **overrides: object) -> SolisDevice:
    settings = Settings(
        authority_mode="optimise",
        db_path=str(tmp_path / "events.db"),
        inverter_power_switch_entity="select.solisac_power_switch",
        timezone="Europe/London",
        **overrides,  # type: ignore[arg-type]
    )
    return SolisDevice(settings.devices[0], settings, rest)  # type: ignore[arg-type]


def _saturating_intent() -> ChargeIntent:
    """One minute of window left and 10% to add: sized far above any ceiling."""
    at = datetime(2026, 10, 4, 4, 29, tzinfo=UTC)  # 05:29 BST
    soc = SocMeasurement(
        status=SocStatus.OK,
        observed_at=at,
        value=60.0,
        raw_state="60.0",
        reported_at=at,
        age_s=0.0,
        max_age_s=600.0,
    )
    return ChargeIntent(70.0, soc, time(23, 30), time(5, 30))


def _current_writes(rest: FakeRest) -> list[object]:
    return [
        call[2]["value"]
        for call in rest.calls
        if call[:2] == ("modbus", "write_register") and call[2]["address"] == 43141
    ]


# --- normal and restore currents ---


@pytest.mark.asyncio
@pytest.mark.parametrize(("owner_max_a", "written_raw"), [(100.0, 620), (42.6, 420)])
async def test_normal_current_is_capped_at_the_effective_limit_and_rounded_down(
    tmp_path, owner_max_a: float, written_raw: int
) -> None:
    rest = FakeRest()
    device = _device(rest, tmp_path, max_charge_current_a=owner_max_a)

    lines = await device.apply(_saturating_intent())

    assert _current_writes(rest) == [written_raw]
    assert any(f"charge current to {written_raw // 10} A" in line for line in lines)


@pytest.mark.asyncio
@pytest.mark.parametrize(("owner_max_a", "written_raw"), [(100.0, 620), (42.6, 420)])
async def test_restore_current_is_capped_at_the_effective_limit_and_rounded_down(
    tmp_path, owner_max_a: float, written_raw: int
) -> None:
    rest = FakeRest()
    device = _device(rest, tmp_path, max_charge_current_a=owner_max_a, battery_voltage_v=51.0)

    await device.set_charge_rate(100.0 * 51.0)

    assert _current_writes(rest) == [written_raw]


@pytest.mark.asyncio
async def test_settings_outside_the_topology_envelope_command_no_charge(tmp_path) -> None:
    """An unusable legacy limit narrows to zero, never to a default current."""
    rest = FakeRest()
    rest.states["sensor.solis_control_timed_charge_current"] = "30"
    device = _device(rest, tmp_path)
    device._settings = device._settings.model_copy(update={"supply_max_current_a": 500.0})

    await device.set_charge_rate(30.0 * 51.0)

    assert _current_writes(rest) == [0]


@pytest.mark.parametrize("inverter_a, bank_a, expected", [(100, 100, 62.5), (40, 30, 30)])
def test_balancing_at_full_requests_the_lower_dc_limit(tmp_path, inverter_a, bank_a, expected):
    device = _device(FakeRest(), tmp_path)
    settings = device._settings
    topology = native_link(settings).topology.topology
    topology = topology.model_copy(update={
        "banks": (topology.banks[0].model_copy(update={"charge_limit_a": bank_a}),),
        "inverters": (topology.inverters[0].model_copy(update={"charge_limit_a": inverter_a}),),
    })
    context = ExecutionContext()
    context.limits_record = LoadedTopology("native", 1, topology)
    plain = _saturating_intent()
    intent = replace(plain, target_soc_pct=100, soc=replace(plain.soc, value=100),
                     balancing=True, balancing_current=True)

    assert solis_current_a(intent, settings, context) == expected
    assert solis_current_a(replace(intent, balancing_current=False), settings, context) == 0
    assert solis_current_a(replace(plain, balancing=True), settings, context) == (
        solis_current_a(plain, settings, context)
    )
    untrusted = replace(intent, target_soc_pct=0, soc=replace(intent.soc, status=SocStatus.STALE))
    assert solis_current_a(untrusted, settings, context) == 0
    context.limits_record = LoadedTopology("unavailable")
    assert solis_current_a(intent, settings, context) == 0


@pytest.mark.parametrize("mode, due", [
    ("optimise", True), ("optimise", False), ("observe", True), ("protect", True),
])
async def test_full_replan_current_agrees_across_plan_and_both_apply_paths(
    tmp_path, monkeypatch, mode, due,
):
    settings = Settings(
        authority_mode=mode, db_path=str(tmp_path / "events.db"), timezone="Europe/London",
        battery_capacity_kwh=26.88, battery_voltage_v=51, charge_efficiency=1,
        inverter_power_switch_entity="select.solisac_power_switch",
    )
    topology = native_link(settings).topology.topology
    topology = topology.model_copy(update={
        "banks": (topology.banks[0].model_copy(update={"charge_limit_a": 30}),),
    })
    context = execution_context()
    monkeypatch.setattr(context, "limits_record", LoadedTopology("native", 1, topology))
    now = WINDOW + timedelta(hours=3)
    config = cfg()
    inputs = _idle_inputs(now, config, 100)
    inputs = replace(
        inputs, soc=replace(inputs.soc, observed_at=now),
        balancing_reference_at=DUE if due else None, free_electricity_trusted=True,
        happy_hour_trusted=True, dispatches_trusted=True,
    )
    plan = _compute(inputs, config, topology=topology)
    intent = plan.charge_intent
    assert plan.required_kwh == 0
    assert intent.balancing_current is due
    assert not intent.daytime_windows

    expected = 30 if due else 0
    allocation, = plan.inverter_allocations
    assert allocation.charge_a == expected
    native = build_intents(intent, settings, context, topology, api_version=5)
    assert {item["kind"]: item["current_a"] for item in native if "current_a" in item} == {
        "charge_window": expected, "charge_current_limit": expected,
    }
    dated_calls = [item for item in native if item["kind"] == "dated_charge"]
    assert dated_calls == [{"kind": "dated_charge", "request": "none", "inverter_id": "inverter"}]

    rest = FakeRest()
    rest.states["sensor.solis_control_timed_charge_current"] = "10"
    device = SolisDevice(settings.devices[0], settings, rest)
    with context.planning():
        lines = await device.apply(intent)
    if mode == "optimise":
        assert _current_writes(rest) == [expected * 10]
        assert any(f"charge current to {expected} A" in line for line in lines)
    else:
        assert rest.calls == []
        assert any(line.startswith("[SIMULATE]") for line in lines)


# --- fallback ---


def test_fallback_within_the_effective_limit_keeps_its_current() -> None:
    result = validate_fallback_schedule(
        Settings(solis_fallback_current_a=40.0, max_charge_current_a=100.0)
    )
    assert result == FallbackSchedule(40, time(23, 30), time(5, 30))


def test_fallback_above_the_effective_limit_is_refused() -> None:
    settings = Settings(max_charge_current_a=100.0).model_copy(
        update={"solis_fallback_current_a": 63.0}
    )
    assert validate_fallback_schedule(settings) == (
        "solis_fallback_current_a (63 A) is above the inverter register limit (62.5 A)"
    )


def test_fallback_above_the_effective_site_supply_is_refused() -> None:
    # 40 A x 51 V = 2040 W against 8 A x 240 V = 1920 W of connection import.
    result = validate_fallback_schedule(
        Settings(solis_fallback_current_a=40.0, supply_max_current_a=8.0)
    )
    assert result == (
        "fallback charge power (2040 W) is above the site supply limit (1920 W)"
    )


def test_fallback_outside_the_topology_envelope_is_refused() -> None:
    settings = Settings(solis_fallback_current_a=40.0).model_copy(
        update={"supply_max_current_a": 500.0}
    )
    assert validate_fallback_schedule(settings) == (
        "the legacy limits are outside the supported topology"
    )


# --- export command ---


@pytest.mark.asyncio
async def test_export_command_above_the_effective_discharge_ceiling_is_refused(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Legacy settings never refuse, so a lower inverter discharge limit is
    # injected the way native limits (#542) will supply one.
    from ha_spark.devices.inverters import solis

    real = solis.legacy_limits

    def narrowed(settings):  # type: ignore[no-untyped-def]
        topology, limits = real(settings)
        inverter = limits.inverters[0].model_copy(update={"discharge_a": 50.0})
        return topology, limits.model_copy(update={"inverters": (inverter,)})

    monkeypatch.setattr(solis, "legacy_limits", narrowed)
    rest = FakeRest()
    device = _device(rest, tmp_path)

    lines = await device.apply(_export_intent(_export()))

    assert f"[BLOCKED] export refused: {FIXED_EXPORT_REFUSAL}" in lines
    assert not any(
        call[2].get("address") == 43142 for call in rest.calls if call[0] == "modbus"
    )
    assert rest.states["sensor.solis_control_timed_discharge_start_hours"] == "0"


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_max_a", [62.5, 40.0])
async def test_legacy_export_command_is_programmed_as_today(
    tmp_path, owner_max_a: float
) -> None:
    """Legacy settings never refuse the fixed command, whatever the charge limit."""
    rest = FakeRest()
    device = _device(rest, tmp_path, max_charge_current_a=owner_max_a)
    export = _export()

    lines = await device.apply(_export_intent(export))

    assert not any("export refused" in line for line in lines)
    assert rest.states["sensor.solis_control_timed_discharge_current"] == "62.5"
    assert rest.states["sensor.solis_control_timed_discharge_start_hours"] == str(
        export.window_start.hour
    )


def test_fixed_export_refusal_reason_is_shared_with_the_planner() -> None:
    assert FIXED_EXPORT_REFUSAL == "fixed export command exceeds the effective discharge ceiling"


# --- daemon supply guard ---


class _GuardRest(FakeRest):
    def __init__(self, supply_w: float, setpoint_a: float) -> None:
        super().__init__()
        self.states["sensor.grid_power"] = str(supply_w)
        self.states["sensor.solis_control_timed_charge_current"] = str(setpoint_a)


@pytest.mark.asyncio
@pytest.mark.parametrize("balancing", [False, True])
async def test_daemon_guard_cuts_to_the_effective_connection_import(
    tmp_path, monkeypatch: pytest.MonkeyPatch, balancing: bool,
) -> None:
    # 20 A x 240 V = 4800 W of import; 4000 W other load + 1020 W charging.
    # The battery gets 800 W: 800 / 51 = 15.7 A, rounded down to 15 A.
    settings = Settings(
        authority_mode="optimise",
        db_path=str(tmp_path / "events.db"),
        grid_power_entity="sensor.grid_power",
        supply_max_current_a=20.0,
        battery_voltage_v=51.0,
    )
    rest = _GuardRest(supply_w=5020.0, setpoint_a=20.0)

    limits = legacy_limits(settings)
    assert limits is not None
    site = limits[0]
    site = site.model_copy(update={"banks": (
        site.banks[0].model_copy(update={"one_way_charge_efficiency": 1.0}),
    )})
    context = execution_context()
    monkeypatch.setattr(context, "limits_record", LoadedTopology("native", 1, site))
    with context.planning():
        planned_w = 2000.0
        if balancing:
            config = cfg()
            inputs = _idle_inputs(WINDOW + timedelta(hours=3), config, 100)
            plan = _compute(replace(inputs, balancing_reference_at=DUE), config, topology=site)
            assert plan.charge_intent.balancing_current
            device = SolisDevice(settings.devices[0], settings, rest)  # type: ignore[arg-type]
            planned_w = device.planned_rate_w(plan.charge_intent)
            assert planned_w == settings.max_charge_current_a * settings.battery_voltage_v
        line = await SupplyGuard(settings, rest).tick(planned_w)  # type: ignore[arg-type]

    assert line is not None
    assert _current_writes(rest) == [150]


@pytest.mark.asyncio
async def test_daemon_guard_outside_the_topology_envelope_never_grants_charge(
    tmp_path,
) -> None:
    settings = Settings(
        authority_mode="optimise",
        db_path=str(tmp_path / "events.db"),
        grid_power_entity="sensor.grid_power",
        battery_voltage_v=51.0,
    ).model_copy(update={"supply_max_current_a": 500.0})
    rest = _GuardRest(supply_w=1020.0, setpoint_a=20.0)

    await SupplyGuard(settings, rest).tick(2040.0)  # type: ignore[arg-type]

    assert _current_writes(rest) == [0]

