"""Pack telemetry at the validated mapping and live evidence seams."""

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.core import State

from custom_components.ha_spark.pack_options import BankPacks, PackMap, validate_pack_telemetry
from custom_components.ha_spark.pack_trust import (
    BankPackEvidence,
    PackJudgement,
    bank_evidence,
    judge_pack,
)
from custom_components.ha_spark.soc_trust import PackSocMonitor, Policy
from custom_components.ha_spark.topology import Topology
from tests_ha.test_topology_flow import STORED_TOPOLOGY

NOW = datetime(2026, 1, 1, tzinfo=UTC)
PACK = PackMap(
    id="pack_a", soc_entity="sensor.pack_a_soc", voltage_entity="sensor.pack_a_voltage",
    current_entity="sensor.pack_a_current", max_cell_entity="sensor.pack_a_high",
    min_cell_entity="sensor.pack_a_low", link_entity="sensor.pack_a_link", link_good="ok",
    capacity_ah=100, max_age_s=60,
)
BANK = BankPacks(bank_id="bank", packs=(PACK,), bus_problem_entity="binary_sensor.bus")


def sample(entity: str, value: str, unit: str = "", *, age: int = 0) -> State:
    return State(entity, value, {"unit_of_measurement": unit},
                 last_reported=NOW - timedelta(seconds=age))


def reports(pack: PackMap, *, soc: str = "40", age: int = 0) -> dict[str, State]:
    result = {
        pack.soc_entity: sample(pack.soc_entity, soc, "%", age=age),
        pack.voltage_entity: sample(pack.voltage_entity, "50", "V"),
        pack.current_entity: sample(pack.current_entity, "5", "A"),
    }
    for entity in (pack.max_cell_entity, pack.min_cell_entity):
        if entity is not None:
            result[entity] = sample(entity, "3.3", "V")
    if pack.link_entity is not None:
        result[pack.link_entity] = sample(pack.link_entity, "ok")
    return result


@pytest.mark.parametrize(("field", "value", "unit"), [
    ("soc_entity", "40", "V"), ("soc_entity", "true", "%"), ("soc_entity", "nan", "%"),
    ("soc_entity", "101", "%"), ("soc_entity", "-1", "%"),
    ("voltage_entity", "0", "V"), ("voltage_entity", "unknown", "V"),
    ("current_entity", "inf", "A"), ("current_entity", "5", "W"),
    ("max_cell_entity", "3300", "mV"), ("min_cell_entity", "-1", "V"),
])
def test_bad_readings_withhold_the_whole_pack(field: str, value: str, unit: str) -> None:
    states = reports(PACK)
    entity = getattr(PACK, field)
    states[entity] = sample(entity, value, unit)
    view = judge_pack(PACK, BANK, states.get, NOW, Policy(), seen=True)
    assert (view.trusted, view.reason, view.reading) == (False, "bad_value", None)


@pytest.mark.parametrize("field", ["voltage_entity", "current_entity", "max_cell_entity",
                                   "min_cell_entity"])
def test_a_disappeared_mapped_entity_is_no_reading(field: str) -> None:
    """Batch review of #968 (D2): an entity gone from Home Assistant is no reading."""
    states = reports(PACK)
    entity = getattr(PACK, field)
    assert entity is not None
    del states[entity]
    view = judge_pack(PACK, BANK, states.get, NOW, Policy(), seen=True)
    assert (view.trusted, view.reason, view.reading) == (False, "no_reading", None)


def test_first_failing_pack_rule_wins() -> None:
    states = reports(PACK, soc="unavailable", age=-1)
    states.pop("sensor.pack_a_link")
    states["binary_sensor.bus"] = sample("binary_sensor.bus", "on")
    assert judge_pack(PACK, BANK, states.get, NOW, Policy(), seen=False).reason == "no_reading"
    assert judge_pack(PACK, BANK, states.get, NOW, Policy(), seen=True).reason == "link_down"
    states["sensor.pack_a_link"] = sample("sensor.pack_a_link", "unavailable")
    assert judge_pack(PACK, BANK, states.get, NOW, Policy(), seen=True).reason == "link_down"
    states["sensor.pack_a_link"] = sample("sensor.pack_a_link", "ok")
    assert judge_pack(PACK, BANK, states.get, NOW, Policy(), seen=True).reason == "bus_problem"
    states["binary_sensor.bus"] = sample("binary_sensor.bus", "unavailable")
    assert judge_pack(PACK, BANK, states.get, NOW, Policy(), seen=True).reason == "bad_value"
    states[PACK.soc_entity] = sample(PACK.soc_entity, "40", "%", age=-1)
    view = judge_pack(PACK, BANK, states.get, NOW, Policy(), seen=True)
    assert view.reason == "report_time_future"
    states[PACK.soc_entity] = sample(PACK.soc_entity, "40", "%", age=61)
    assert judge_pack(PACK, BANK, states.get, NOW, Policy(), seen=True).reason == "stale"
    states[PACK.soc_entity] = sample(PACK.soc_entity, "40", "%", age=60)
    assert judge_pack(PACK, BANK, states.get, NOW, Policy(), seen=True).reason == "ok"
    del states[PACK.soc_entity]
    assert judge_pack(PACK, BANK, states.get, NOW, Policy(), seen=True).reason == "no_reading"


def test_bank_requires_every_pack_and_uses_weighted_soc_and_signed_current() -> None:
    other = PackMap(id="pack_b", soc_entity="sensor.b_soc", voltage_entity="sensor.b_voltage",
                    current_entity="sensor.b_current", current_sign="discharge_positive",
                    capacity_ah=200, max_age_s=300)
    bank = BankPacks(bank_id="bank", packs=(PACK, other))
    states = reports(PACK, age=20) | reports(other, soc="70", age=10)

    def read() -> list[PackJudgement]:
        return [judge_pack(p, bank, states.get, NOW, Policy(), seen=True) for p in bank.packs]

    view = bank_evidence(bank, read())
    assert (view.capacity_ah, view.weighted_soc, view.mean_soc, view.current_a) == (300, 60, 55, 0)
    assert view.read_at == NOW - timedelta(seconds=20)
    states[other.soc_entity] = sample(other.soc_entity, "70", "%", age=-1)
    view = bank_evidence(bank, read())
    assert view.packs[0].trusted
    assert view.packs[1].reason == "report_time_future"
    assert not view.trusted
    assert (view.weighted_soc, view.mean_soc, view.current_a, view.read_at) == (None,) * 4


def test_opposing_pack_currents_leave_no_bank_flow_for_the_jump_check() -> None:
    """Batch review of #968 (D2): packs charging each other are no bank flow, so a jump fails.

    Two packs at +50 A and -50 A give a bank current of zero: the D5 check moves no Ah,
    and a 2.99-point jump is implausible. The same jump on one pack really charging at
    50 A into 50 Ah is explained by its flow, so the check still works when it is real.
    """
    charging = PackMap(id="pack_a", soc_entity="sensor.a_soc", voltage_entity="sensor.a_voltage",
                       current_entity="sensor.a_current", capacity_ah=50, max_age_s=60)
    discharging = PackMap(id="pack_b", soc_entity="sensor.b_soc",
                           voltage_entity="sensor.b_voltage", current_entity="sensor.b_current",
                           current_sign="discharge_positive", capacity_ah=50, max_age_s=60)
    bank = BankPacks(bank_id="bank", packs=(charging, discharging))
    states = reports(charging) | reports(discharging)
    states[charging.current_entity] = sample(charging.current_entity, "50", "A")
    states[discharging.current_entity] = sample(discharging.current_entity, "50", "A")

    def evidence(now: datetime, soc: str, *, age: int = 0) -> BankPackEvidence:
        moved = {
            pack.soc_entity: sample(pack.soc_entity, soc, "%", age=age)
            for pack in bank.packs
        }
        judged = [judge_pack(p, bank, (states | moved).get, now, Policy(), seen=True)
                  for p in bank.packs]
        return bank_evidence(bank, judged)

    first = evidence(NOW, "50")
    assert first.current_a == 0.0 and first.weighted_soc == 50
    monitor = PackSocMonitor(Policy())
    assert monitor.observe(first, NOW).reason == "ok"
    later = NOW + timedelta(minutes=1)
    jump = evidence(later, "52.99", age=-60)
    verdict = monitor.observe(jump, later)
    assert (verdict.trust, verdict.reason, verdict.value) == (
        "untrusted", "implausible", 52.99)

    solo = BankPacks(bank_id="bank", packs=(charging,))
    solo_states = reports(charging)
    solo_states[charging.current_entity] = sample(charging.current_entity, "50", "A")

    def solo_evidence(now: datetime, soc: str, *, age: int = 0) -> BankPackEvidence:
        moved = {charging.soc_entity: sample(charging.soc_entity, soc, "%", age=age)}
        judged = [judge_pack(charging, solo, (solo_states | moved).get, now, Policy(), seen=True)]
        return bank_evidence(solo, judged)

    solo_monitor = PackSocMonitor(Policy())
    assert solo_monitor.observe(solo_evidence(NOW, "50"), NOW).reason == "ok"
    charged = solo_monitor.observe(solo_evidence(later, "52.99", age=-60), later)
    assert (charged.trust, charged.value) == ("trusted", 52.99)


@pytest.mark.parametrize("report_at", [None, NOW.replace(tzinfo=None)])
def test_missing_or_naive_pack_report_time_is_stale(report_at: datetime | None) -> None:
    states = reports(PACK)
    # HA normally supplies a timestamp. Exercise the degraded input at the state seam.
    states[PACK.soc_entity].last_reported = report_at  # type: ignore[assignment]
    view = judge_pack(PACK, BANK, states.get, NOW, Policy(), seen=True)
    assert (view.reason, view.reading, view.read_at) == ("stale", None, None)


def test_nonfinite_bank_current_withholds_evidence() -> None:
    other = PackMap(id="pack_b", soc_entity="sensor.b_soc", voltage_entity="sensor.b_voltage",
                    current_entity="sensor.b_current", capacity_ah=200, max_age_s=300)
    bank = BankPacks(bank_id="bank", packs=(PACK, other))
    states = reports(PACK) | reports(other)
    for pack in bank.packs:
        states[pack.current_entity] = sample(pack.current_entity, "1e308", "A")
    views = [judge_pack(p, bank, states.get, NOW, Policy(), seen=True) for p in bank.packs]
    assert all(view.trusted for view in views)
    assert not bank_evidence(bank, views).trusted


def test_lowered_policy_wins_over_saved_limit_on_read() -> None:
    pack = PACK.model_copy(update={"max_age_s": 300})
    states = reports(pack, age=121)
    assert judge_pack(pack, BANK, states.get, NOW, Policy(), seen=True).trusted
    assert judge_pack(pack, BANK, states.get, NOW, Policy(soc_max_report_age_minutes=2),
                      seen=True).reason == "stale"


@pytest.mark.parametrize("capacity", [None, 0, float("inf"), True, 2001])
def test_invalid_or_missing_capacity_invalidates_mapping(capacity: object) -> None:
    pack = PACK.model_dump(exclude={"capacity_ah"})
    if capacity is not None:
        pack["capacity_ah"] = capacity
    topology = Topology.model_validate(STORED_TOPOLOGY)
    assert validate_pack_telemetry({"banks": [{"bank_id": "bank", "packs": [pack]}]},
                                  topology) is None


@pytest.mark.parametrize("change", ["pack_entity", "bank_entity", "pack_id", "stale_bank"])
def test_mapping_rejects_duplicate_entities_and_pack_ids_or_unknown_bank(change: str) -> None:
    bank = BANK.model_dump(mode="json")
    other = {"id": "bank2", "connection_id": "grid", "usable_capacity_kwh": 10,
             "nominal_voltage_v": 50, "min_soc": 10, "target_cap": 100,
             "charge_limit_a": 100, "discharge_limit_a": 100, "served_load_share_pct": 0}
    topology = Topology.model_validate({**STORED_TOPOLOGY,
                                        "banks": [*STORED_TOPOLOGY["banks"], other]})
    banks = [bank]
    if change == "pack_entity":
        bank["packs"][0]["current_entity"] = PACK.soc_entity
    elif change == "bank_entity":
        bank["problem_entities"] = [bank["bus_problem_entity"]]
    elif change == "pack_id":
        banks.append({"bank_id": "bank2", "packs": [{
            "id": PACK.id, "soc_entity": "sensor.b_soc", "voltage_entity": "sensor.b_voltage",
            "current_entity": "sensor.b_current", "capacity_ah": 100, "max_age_s": 60,
        }]})
    else:
        bank["bank_id"] = "gone"
    assert validate_pack_telemetry({"banks": banks}, topology) is None
