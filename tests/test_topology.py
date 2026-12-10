"""Shared topology contract, pure maths and legacy compatibility."""

import json
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

import pytest

from ha_spark.energy.topology import (
    MajorLoad,
    Topology,
    charge_capacity_kw,
    charge_setpoint_a,
    effective_limits,
    is_running,
    load_shares_sum_to_100,
    major_load_reserve_kw,
    setpoint_a,
    split_bank_allocation,
    validate_charge_capacity,
    validate_topology,
)

FIXTURES = Path(__file__).resolve().parents[1] / "tests/fixtures/limits"


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.json")), ids=lambda p: p.stem)
def test_limits_contract(path: Path) -> None:
    case = json.loads(path.read_text())
    topology = validate_topology(case["topology"])
    if "reason" in case:
        assert topology == case["reason"]
        return
    assert isinstance(topology, Topology)
    limits = effective_limits(topology)
    assert limits.model_dump(mode="json") == case["limits"]
    for slot in case.get("slots", []):
        assert charge_capacity_kw(limits.banks[0], limits.connections[0], **slot["inputs"]) == (
            pytest.approx(slot["expected_kw"])
        )
    for command in case.get("setpoints", []):
        inverter = next(i for i in topology.inverters if i.id == command["inverter"])
        limit = next(i for i in limits.inverters if i.id == inverter.id)
        assert charge_setpoint_a(command["requested_a"], inverter, limit) == command["expected_a"]
    for reserve in case.get("reserves", []):
        excluded = set(reserve["excluded"])
        def exclude(load: MajorLoad, excluded: set[str] = excluded) -> bool:
            return load.id in excluded

        assert major_load_reserve_kw(topology.major_loads, exclude) == reserve["expected_kw"]


def test_v2l_power_entity_round_trips() -> None:
    raw = json.loads((FIXTURES / "two_inverters.json").read_text())["topology"]
    raw["v2l_chargers"] = [{"id": "car", "bank_id": "bank", "power_entity": "sensor.v2l"}]
    topology = Topology.model_validate(raw)
    assert topology.v2l_chargers[0].power_entity == "sensor.v2l"
    assert Topology.model_validate_json(topology.model_dump_json()) == topology


@pytest.mark.parametrize("owner", [0, 0.1, 42.6, 62.5, 100])
@pytest.mark.parametrize("step", [0.1, 0.5, 1, 2.5])
def test_rounding_never_exceeds_ceiling(owner: float, step: float) -> None:
    for requested in [i / 10 for i in range(1101)]:
        ceiling = min(owner, 62.5)
        actual = setpoint_a(requested, ceiling, step)
        assert 0 <= actual <= min(requested, ceiling)
        assert actual / step == pytest.approx(round(actual / step))


@pytest.mark.parametrize(
    "reading,age,expected",
    [
        (0.74, 60, True),
        (0.739, 0, False),
        (2, 61, False),
        (2, -1, False),
        (-1, 0, False),
        (float("nan"), 0, False),
        (float("inf"), 0, False),
        (None, 0, False),
        (2, None, False),
        (0, 0, False),
    ],
)
def test_running_requires_fresh_valid_evidence(
    reading: float | None,
    age: int | None,
    expected: bool,
) -> None:
    load = MajorLoad(id="ev", connection_id="grid", kind="ev_charger", demand_kw=7.4)
    now = datetime(2026, 10, 29, tzinfo=UTC)
    report = None if age is None else now - timedelta(seconds=age)
    assert is_running(load, reading, report, now) is expected
    assert not is_running(load, reading, now.replace(tzinfo=None), now)


@pytest.mark.parametrize("efficiency", [0, -1, float("nan"), float("inf"), 1.01])
def test_invalid_efficiency_refused(efficiency: float) -> None:
    case = json.loads((FIXTURES / "two_inverters.json").read_text())
    topology = validate_topology(case["topology"])
    assert isinstance(topology, Topology)
    limits = effective_limits(topology)
    with pytest.raises(ValueError, match="^invalid_capacity_input$"):
        charge_capacity_kw(limits.banks[0], limits.connections[0], charge_efficiency=efficiency)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), -1, 1001])
@pytest.mark.parametrize(
    "group,field",
    [
        ("connections", "import_limit_a"),
        ("connections", "export_limit_a"),
        ("connections", "supply_voltage_v"),
        ("connections", "dno_export_limit_kw"),
        ("banks", "charge_limit_a"),
        ("banks", "discharge_limit_a"),
        ("banks", "nominal_voltage_v"),
        ("banks", "usable_capacity_kwh"),
        ("banks", "min_soc"),
        ("banks", "target_cap"),
        ("inverters", "charge_limit_a"),
        ("inverters", "discharge_limit_a"),
    ],
)
def test_invalid_numbers_have_fixed_reason(group: str, field: str, value: float) -> None:
    raw = json.loads((FIXTURES / "two_inverters.json").read_text())["topology"]
    raw[group][0][field] = value
    assert validate_topology(raw) == "invalid_topology"


def test_heating_only_heat_pump_demand() -> None:
    load = MajorLoad(
        id="heat", connection_id="grid", kind="heat_pump",
        heating_demand_kw=4, cooling_demand_kw=0,
    )
    assert load.effective_demand_kw == 4


def test_reserve_planner_and_guard_predicates() -> None:
    now = datetime(2026, 10, 29, tzinfo=UTC)
    ev = MajorLoad(
        id="ev", connection_id="grid", kind="ev_charger", demand_kw=7.4, dispatch_driven=True
    )
    heat = MajorLoad(
        id="heat", connection_id="grid", kind="heat_pump", heating_demand_kw=4, cooling_demand_kw=6
    )
    unseen = MajorLoad(id="unseen", connection_id="grid", kind="ev_charger", demand_kw=3)
    loads = (ev, heat, unseen)

    def running(load: MajorLoad) -> bool:
        return is_running(load, 2 if load.id == "heat" else None, now, now)

    assert major_load_reserve_kw(loads, running) == 7.4
    assert major_load_reserve_kw(loads, lambda load: running(load) or load.dispatch_driven) == 3
    assert major_load_reserve_kw((), running) == 0


@pytest.mark.parametrize(
    "requested,limit,step",
    [
        (-1, 10, 1),
        (10, -1, 1),
        (10, 10, 0),
        (10, 10, -1),
        (float("nan"), 10, 1),
        (10, float("inf"), 1),
        (10, 10, float("nan")),
    ],
)
def test_invalid_setpoint_input_refused(requested: float, limit: float, step: float) -> None:
    with pytest.raises(ValueError, match="^invalid_setpoint_input$"):
        setpoint_a(requested, limit, step)


def _two_inverter_topology() -> Topology:
    case = json.loads((FIXTURES / "two_inverters.json").read_text())
    topology = validate_topology(case["topology"])
    assert isinstance(topology, Topology)
    return topology


@pytest.mark.parametrize(
    "shares,expected",
    [([], False), ([30, 70], True), ([50, 50.0000005], True), ([50, 50.000002], False)],
)
def test_load_shares_sum_to_100_uses_absolute_tolerance(
    shares: list[float], expected: bool,
) -> None:
    assert load_shares_sum_to_100(shares) is expected


def test_validate_charge_capacity_checks_effective_limits_inputs() -> None:
    limits = effective_limits(_two_inverter_topology())
    bank, connection = limits.banks[0], limits.connections[0]
    validate_charge_capacity(bank, connection, charge_efficiency=0.9)
    with pytest.raises(ValueError, match="^invalid_capacity_input$"):
        validate_charge_capacity(bank, connection, charge_efficiency=float("nan"))
    with pytest.raises(ValueError, match="^invalid_capacity_input$"):
        validate_charge_capacity(bank, connection, charge_efficiency=0.9, base_load_kw=-1)
    other_connection = connection.model_copy(update={"id": "other_grid"})
    with pytest.raises(ValueError, match="^invalid_capacity_input$"):
        validate_charge_capacity(bank, other_connection, charge_efficiency=0.9)


def test_split_is_proportional_within_each_inverters_own_limit() -> None:
    topology = _two_inverter_topology()
    limits = effective_limits(topology)
    allocations = split_bank_allocation(100, topology, limits, "bank")
    assert [allocation.inverter_id for allocation in allocations] == ["one", "two"]
    assert [allocation.charge_a for allocation in allocations] == [50, 50]
    # Above the bank's per-inverter room each share caps at its own limit.
    allocations = split_bank_allocation(130, topology, limits, "bank")
    assert [allocation.charge_a for allocation in allocations] == [62, 62]
    assert sum(allocation.charge_a or 0 for allocation in allocations) <= 130


@pytest.mark.parametrize(("bank_a", "limits_a", "expected_a"), [
    (45.14, (62.5, 62.5), [22.5, 22.5]),
    (3.9, (1.3, 2.6), [1.3, 2.6]),
])
def test_split_native_bank_rounds_to_tenths_within_budget(
    bank_a: float, limits_a: tuple[float, float], expected_a: list[float],
) -> None:
    raw = _two_inverter_topology().model_dump()
    for inverter, limit in zip(raw["inverters"], limits_a, strict=True):
        inverter.update(transport="native", gateway_host=f"{inverter['id']}.test",
                        charge_limit_a=limit)
    topology = Topology.model_validate(raw)
    allocations = split_bank_allocation(bank_a, topology, effective_limits(topology), "bank")
    assert [allocation.inverter_id for allocation in allocations] == ["one", "two"]
    assert [allocation.charge_a for allocation in allocations] == expected_a
    # Shares floor in decimal; their float sum may exceed bank_a by an ULP (3.9).
    assert sum(allocation.charge_a or 0 for allocation in allocations) <= bank_a + 1e-9


def test_split_gives_alphaess_no_charge_command() -> None:
    case = json.loads((FIXTURES / "alphaess_no_charge_command.json").read_text())
    topology = validate_topology(case["topology"])
    assert isinstance(topology, Topology)
    limits = effective_limits(topology)
    allocations = split_bank_allocation(100, topology, limits, "bank")
    assert [allocation.charge_a for allocation in allocations] == [None, 38]
    assert sum(allocation.charge_a or 0 for allocation in allocations) <= 100


def test_split_of_zero_effective_limits_is_zero() -> None:
    case = json.loads((FIXTURES / "unconfirmed_and_missing.json").read_text())
    topology = validate_topology(case["topology"])
    assert isinstance(topology, Topology)
    limits = effective_limits(topology)
    allocations = split_bank_allocation(100, topology, limits, "bank")
    assert [allocation.charge_a for allocation in allocations] == [0, 0]


@pytest.mark.parametrize("bank_a", [-1, float("nan"), float("inf")])
def test_split_refuses_invalid_bank_allocation(bank_a: float) -> None:
    topology = _two_inverter_topology()
    limits = effective_limits(topology)
    with pytest.raises(ValueError, match="^invalid_allocation_input$"):
        split_bank_allocation(bank_a, topology, limits, "bank")


def test_split_refuses_limits_missing_a_bank_inverter() -> None:
    topology = _two_inverter_topology()
    limits = effective_limits(topology)
    trimmed = limits.model_copy(update={"inverters": limits.inverters[:1]})
    with pytest.raises(ValueError, match="^invalid_inverter_limits$"):
        split_bank_allocation(100, topology, trimmed, "bank")


def test_legacy_adapter_preserves_exact_discharge_and_v2l() -> None:
    from ha_spark.energy.models import PlannerConfig
    from ha_spark.energy.topology import legacy_topology

    cfg = PlannerConfig(
        capacity_kwh=14,
        voltage_v=51,
        min_soc=10,
        target_cap=100,
        max_current_a=62.5,
        solar_haircut_k=0.8,
        window_start=time(23, 30),
        window_end=time(5, 30),
    )
    topology = legacy_topology(cfg, "solis")
    limits = effective_limits(topology)
    assert len(topology.banks) == len(topology.inverters) == len(topology.connections) == 1
    assert not topology.major_loads
    assert topology.banks[0].nominal_voltage_v == 51
    assert limits.banks[0].discharge_kw == cfg.battery_discharge_ceiling_kw
    assert limits.connections[0].site_export_kw == 3.68
    assert limits.connections[0].import_kw == 18
    assert topology.legacy_v2l is not None
    assert topology.legacy_v2l.max_rate_kw == cfg.v2l_max_rate_kw
    assert topology.legacy_v2l.round_trip_efficiency == cfg.v2l_round_trip_efficiency
    assert topology.legacy_v2l.offpeak_rate_gbp == cfg.v2l_offpeak_rate_gbp


@pytest.mark.parametrize("kind", ["solis", "alphaess"])
def test_legacy_discharge_limit_is_the_fixed_command_not_the_charge_limit(kind: str) -> None:
    """Legacy settings have no discharge amps: a 40 A charge owner keeps 62.5 A discharge."""
    from ha_spark.energy.models import PlannerConfig
    from ha_spark.energy.topology import legacy_topology

    cfg = PlannerConfig(
        capacity_kwh=14,
        voltage_v=51,
        min_soc=10,
        target_cap=100,
        max_current_a=40,
        solar_haircut_k=0.8,
        window_start=time(23, 30),
        window_end=time(5, 30),
    )
    topology = legacy_topology(cfg, kind)  # type: ignore[arg-type]
    limits = effective_limits(topology)
    assert topology.inverters[0].discharge_limit_a == 62.5
    assert topology.banks[0].discharge_limit_a == 62.5
    assert limits.inverters[0].discharge_a == 62.5
    assert limits.inverters[0].charge_a == 40
    assert limits.banks[0].discharge_kw == cfg.battery_discharge_ceiling_kw


@pytest.mark.parametrize(
    "group,field,value",
    [
        ("connections", "supply_voltage_v", 199),
        ("connections", "supply_voltage_v", 261),
        ("connections", "import_limit_a", 201),
        ("connections", "export_limit_a", 201),
        ("connections", "dno_export_limit_kw", 101),
        ("banks", "usable_capacity_kwh", 201),
        ("banks", "nominal_voltage_v", 11),
        ("banks", "charge_limit_a", 501),
        ("inverters", "discharge_limit_a", 501),
    ],
)
def test_uk_home_bounds(group: str, field: str, value: float) -> None:
    raw = json.loads((FIXTURES / "two_inverters.json").read_text())["topology"]
    raw[group][0][field] = value
    assert validate_topology(raw) == "invalid_topology"


@pytest.mark.parametrize("field", ["heating_demand_kw", "cooling_demand_kw"])
@pytest.mark.parametrize("value", [-1, 50.1, float("nan"), float("inf"), -float("inf"), True, "4"])
def test_heat_pump_refuses_invalid_demand(field: str, value: object) -> None:
    raw = json.loads((FIXTURES / "planner_and_guard_reserve.json").read_text())["topology"]
    raw["major_loads"][1][field] = value
    assert validate_topology(raw) == "invalid_topology"


@pytest.mark.parametrize("field", ["heating_demand_kw", "cooling_demand_kw"])
def test_heat_pump_requires_both_demands(field: str) -> None:
    raw = json.loads((FIXTURES / "planner_and_guard_reserve.json").read_text())["topology"]
    del raw["major_loads"][1][field]
    assert validate_topology(raw) == "invalid_topology"


@pytest.mark.parametrize("load_index,field", [(0, "demand_kw"), (1, "heating_demand_kw")])
def test_only_cooling_demand_may_be_zero(load_index: int, field: str) -> None:
    raw = json.loads((FIXTURES / "planner_and_guard_reserve.json").read_text())["topology"]
    raw["major_loads"][load_index][field] = 0
    assert validate_topology(raw) == "invalid_topology"
