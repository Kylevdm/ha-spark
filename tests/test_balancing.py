"""Balancing evidence must be continuous and cannot close its own window."""

import json
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from ha_spark.api.snapshot_v4 import BankCellSafety, parse_snapshot_v4
from ha_spark.config import Settings
from ha_spark.energy import balancing
from ha_spark.energy.balancing import (
    BALANCING_INTERVAL,
    RECORD_FILE,
    BalancingRecord,
    FullChargeEvaluator,
    balancing_due,
    cells_watched,
    load_record,
    pack_sample_full,
    record_full,
)
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus
from ha_spark.energy.topology import Topology
from tests.test_pack_telemetry_view import facts

START = datetime(2026, 8, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
PACK_MEMBERSHIP = frozenset({("bank", "pack_a")})


@pytest.fixture
def settings(tmp_path):
    return Settings(db_path=str(tmp_path / "ha_spark.db"))


@pytest.fixture
def record_path(tmp_path):
    return tmp_path / RECORD_FILE


def test_balancing_charge_is_off_by_default():
    assert Settings().balancing_charge_enabled is False


def test_first_run_saves_anchor(tmp_path, record_path):
    settings = Settings(db_path=str(tmp_path / "ha_spark.db"), balancing_charge_enabled=True)
    record = load_record(settings, START)

    assert record == BalancingRecord(first_seen_at=START)
    assert not balancing_due(record, START, enabled=settings.balancing_charge_enabled)
    assert json.loads(record_path.read_text(encoding="utf-8")) == {
        "first_seen_at": "2026-08-01T00:00:00Z", "last_full_at": None, "evidence": None,
    }


def test_due_on_day_seven_across_restart(settings):
    first = load_record(settings, START)
    day_seven = START + BALANCING_INTERVAL
    reloaded = load_record(settings, day_seven - MINUTE)

    assert reloaded == first
    assert not balancing_due(reloaded, day_seven - MINUTE, enabled=True)
    assert balancing_due(reloaded, day_seven, enabled=True)


def test_off_is_not_due_and_keeps_record(settings):
    record = load_record(settings, START)
    full_at = START + timedelta(days=8)
    saved = record_full(settings, record, full_at, "soc_hold")
    disabled = Settings(db_path=settings.db_path, balancing_charge_enabled=False)
    now = full_at + BALANCING_INTERVAL

    assert load_record(disabled, now) == saved
    assert saved.last_full_at == full_at
    assert not balancing_due(saved, now, enabled=disabled.balancing_charge_enabled)


def test_corrupt_json_starts_fresh(settings, record_path, caplog):
    record_path.write_text("{corrupt-private-input", encoding="utf-8")

    assert load_record(settings, START) == BalancingRecord(first_seen_at=START)
    assert BalancingRecord.model_validate_json(record_path.read_bytes()).first_seen_at == START
    assert "starting fresh" in caplog.text
    assert "corrupt-private-input" not in caplog.text


@pytest.mark.parametrize("bad_date", ["tomorrow", "2026-08-01T00:00:00", "2026-08-02T00:00:00Z"])
def test_invalid_first_seen_starts_fresh(settings, record_path, caplog, bad_date):
    record_path.write_text(json.dumps({"first_seen_at": bad_date}), encoding="utf-8")

    record = load_record(settings, START)
    assert record == BalancingRecord(first_seen_at=START)
    assert BalancingRecord.model_validate_json(record_path.read_bytes()) == record
    assert "starting fresh" in caplog.text


@pytest.mark.parametrize("bad_date", ["tomorrow", "2026-08-01T00:00:00", "2026-08-02T00:00:00Z"])
def test_invalid_last_full_keeps_first_seen(settings, record_path, caplog, bad_date):
    first_seen = START - BALANCING_INTERVAL
    record_path.write_text(json.dumps({
        "first_seen_at": first_seen.isoformat(), "last_full_at": bad_date, "evidence": "soc_hold",
    }), encoding="utf-8")

    record = load_record(settings, START)
    assert record == BalancingRecord(first_seen_at=first_seen)
    assert balancing_due(record, START, enabled=True)
    assert "ignoring it" in caplog.text


def test_record_is_frozen_and_forbids_extra_fields():
    record = BalancingRecord(first_seen_at=START)
    with pytest.raises(ValidationError, match="frozen_instance"):
        record.first_seen_at = START + MINUTE
    with pytest.raises(ValidationError, match="extra_forbidden"):
        BalancingRecord.model_validate({"first_seen_at": START, "extra": 1})


def test_record_full_saves_utc_and_restarts_due_interval(settings, record_path):
    full_at = START + BALANCING_INTERVAL
    local = timezone(timedelta(hours=1))
    record = load_record(settings, START.astimezone(local))
    saved = record_full(settings, record, full_at.astimezone(local), "soc_hold")

    assert saved.first_seen_at.tzinfo is saved.last_full_at.tzinfo is UTC
    assert json.loads(record_path.read_text(encoding="utf-8")) == {
        "first_seen_at": "2026-08-01T00:00:00Z",
        "last_full_at": "2026-08-08T00:00:00Z",
        "evidence": "soc_hold",
    }
    assert load_record(settings, full_at) == saved
    assert not balancing_due(saved, full_at, enabled=True)
    assert balancing_due(saved, full_at + BALANCING_INTERVAL, enabled=True)


def test_failed_save_keeps_old_record_and_charge_due(settings, record_path, monkeypatch, caplog):
    def fail_replace(*_):
        raise OSError("replace failed with private path")

    old = load_record(settings, START)
    monkeypatch.setattr(balancing.os, "replace", fail_replace)
    now = START + BALANCING_INTERVAL

    assert record_full(settings, old, now, "soc_hold") is old
    assert balancing_due(old, now, enabled=True)
    assert load_record(settings, now) == old
    assert list(record_path.parent.iterdir()) == [record_path]
    assert "Saving balancing charge record failed" in caplog.text
    assert "private path" not in caplog.text


def test_failed_initial_save_returns_in_memory_anchor(tmp_path, caplog):
    not_a_directory = tmp_path / "data"
    not_a_directory.touch()
    settings = Settings(db_path=str(not_a_directory / "ha_spark.db"))

    assert load_record(settings, START) == BalancingRecord(first_seen_at=START)
    assert "Saving balancing charge record failed" in caplog.text


def observe(
    evaluator, minute, *, window=True, power=True, current=True, interrupted=False,
    status=SocStatus.OK, soc=100.0, energy_reason=None, end_minute=122,
):
    now = START + minute * MINUTE
    measurement = (
        SocMeasurement(status, now, value=soc, energy_reason=energy_reason)
        if status is not None else None
    )
    return evaluator.observe(
        now, measurement, in_balancing_window=window, battery_power_readable=power,
        charge_current_verified=current, interrupted=interrupted,
        window_end=START + end_minute * MINUTE if window else None,
    )


def test_one_minute_short_is_not_full():
    evaluator = FullChargeEvaluator()
    for minute in range(120):
        assert observe(evaluator, minute, end_minute=120) is None
    assert observe(evaluator, 120, window=False) is None


def test_exactly_two_hours_is_reported_only_at_window_close():
    evaluator = FullChargeEvaluator()
    for minute in range(122):
        assert observe(evaluator, minute) is None
    assert observe(evaluator, 122, window=False) == (START + 120 * MINUTE, "soc_hold")
    assert observe(evaluator, 123, window=False) is None
    assert observe(evaluator, 124) is None
    assert observe(evaluator, 125, window=False) is None


def test_restart_before_window_closes_loses_full():
    evaluator = FullChargeEvaluator()
    for minute in range(121):
        assert observe(evaluator, minute, end_minute=121) is None
    assert observe(FullChargeEvaluator(), 121, window=False) is None


def test_gap_restarts_hold():
    evaluator = FullChargeEvaluator()
    for minute in range(122):
        if minute != 60:
            assert observe(evaluator, minute) is None
    assert observe(evaluator, 122, window=False) is None


@pytest.mark.parametrize("conditions", [
    pytest.param({"current": False}, id="zero-amps"),
    pytest.param({"power": False}, id="unreadable-power"),
    pytest.param({"status": None}, id="missing-soc"),
    pytest.param({"soc": 99.0}, id="below-full"),
    pytest.param({"status": SocStatus.IMPLAUSIBLE}, id="implausible"),
    pytest.param({"status": SocStatus.STALE}, id="stale"),
    pytest.param({"window": False}, id="outside-window"),
])
def test_nonqualifying_minutes_never_count(conditions):
    evaluator = FullChargeEvaluator()
    for minute in range(121):
        assert observe(evaluator, minute, end_minute=121, **conditions) is None
    assert observe(evaluator, 121, window=False) is None


@pytest.mark.parametrize("conditions", [
    pytest.param({"interrupted": True}, id="interrupted"),
    pytest.param({
        "status": SocStatus.IMPLAUSIBLE, "energy_reason": "More than 2 % of capacity still flowing",
    }, id="100-percent-but-still-taking-charge"),
])
def test_nonqualifying_minute_restarts_hold(conditions):
    evaluator = FullChargeEvaluator()
    for minute in range(121):
        assert observe(
            evaluator, minute, end_minute=121, **(conditions if minute == 60 else {}),
        ) is None
    assert observe(evaluator, 121, window=False) is None


def test_pack_evidence_round_trips(settings):
    record = load_record(settings, START)
    saved = record_full(settings, record, START + MINUTE, "pack_telemetry")
    assert saved.last_full_at == START + MINUTE
    assert saved.evidence == "pack_telemetry"
    assert load_record(settings, START + MINUTE) == saved


def pack_snapshot_facts():
    raw, topology = facts()
    inverters = tuple(i for i in topology.inverters if i.bank_id == "bank")
    ids = {i.id for i in inverters}
    raw["devices"] = [d for d in raw["devices"] if d["id"] in ids]
    raw["holds"] = []
    raw["banks"] = [b for b in raw["banks"] if b["id"] == "bank"]
    return raw, Topology(
        connections=topology.connections, banks=topology.banks[:1], inverters=inverters,
    )


@pytest.fixture
def pack_bank():
    raw, topology = pack_snapshot_facts()
    raw["pack_telemetry"]["bank"]["packs"]["pack_a"].update(
        read_at=START.isoformat(), max_cell_v=3.50, min_cell_v=3.40,
    )
    block = parse_snapshot_v4(raw, topology).pack_telemetry["bank"]
    return block, topology


@pytest.mark.parametrize("updates, expected", [
    ({}, True),
    ({"max_cell_v": 3.49}, False),
    ({"max_cell_v": None}, False),
    ({"current_a": None}, False),
    ({"read_at": None}, False),
    ({"read_at": START - 5 * MINUTE}, True),
    ({"read_at": START - 5 * MINUTE - timedelta(seconds=1)}, False),
    ({"read_at": START + MINUTE}, False),
    ({"current_a": float("nan")}, False),
    ({"max_cell_v": float("inf")}, False),
    ({"current_a": "3"}, False),
    ({"min_cell_v": float("inf")}, False),
    pytest.param({"min_cell_v": 3.51}, False, id="contradictory-extrema"),
    # No lowest cell mapped: the 3.40 V rule is gone from v10 (#996 D8), and a
    # watching block is the proof instead.
    ({"min_cell_v": None}, True),
])
def test_each_pack_must_qualify(pack_bank, updates, expected):
    block, topology = pack_bank
    good = block.packs["pack_a"]
    block = block.model_copy(update={"packs": {
        "pack_a": good, "pack_b": good.model_copy(update=updates),
    }})
    assert pack_sample_full({"bank": block}, topology, START, 300) is expected


def test_one_untrusted_pack_disqualifies_bank(pack_bank):
    block, topology = pack_bank  # The fixture's second pack is untrusted, with null readings.
    assert not pack_sample_full({"bank": block}, topology, START, 300)


def test_pack_trust_is_required_even_with_qualifying_readings(pack_bank):
    block, topology = pack_bank
    good = block.packs["pack_a"]
    # model_copy bypasses wire validation so only trust, not the readings, changes.
    block = block.model_copy(update={"packs": {"pack_a": good}})
    untrusted = block.model_copy(update={"packs": {
        "pack_a": good.model_copy(update={"trust": "untrusted"}),
    }})
    assert pack_sample_full({"bank": block}, topology, START, 300)
    assert not pack_sample_full({"bank": untrusted}, topology, START, 300)


@pytest.mark.parametrize("currents, expected", [
    ((3, -3), False), ((25, -24), True), ((1, -2), False), ((0, 0), False),
    pytest.param((0.1, 0.2, -0.3), False, id="floating-point-cancellation"),
])
def test_net_current_is_signed_and_must_be_charging(pack_bank, currents, expected):
    block, topology = pack_bank
    good = block.packs["pack_a"]
    block = block.model_copy(update={"packs": {
        f"pack_{i}": good.model_copy(update={"current_a": current})
        for i, current in enumerate(currents)
    }})
    assert pack_sample_full({"bank": block}, topology, START, 300) is expected


@pytest.mark.parametrize("other_a, expected", [(10.0, True), (10.01, False), (0.0, False)])
def test_taper_is_derived_per_bank(pack_bank, other_a, expected):
    block, topology = pack_bank
    first = topology.banks[0].model_copy(update={
        "usable_capacity_kwh": 10.0, "nominal_voltage_v": 50.0,  # 0.05 C = 10 A
    })
    second = first.model_copy(update={
        "id": "second", "usable_capacity_kwh": 20.0, "nominal_voltage_v": 40.0,  # 25 A
    })
    topology = Topology(connections=topology.connections, banks=(first, second),
                        inverters=topology.inverters)
    good = block.packs["pack_a"]
    packs = {
        bank: block.model_copy(update={"packs": {
            name: good.model_copy(update={"current_a": amps}),
        }})
        for bank, name, amps in [("bank", "pack_a", other_a), ("second", "pack_b", 25.0)]
    }
    assert pack_sample_full(packs, topology, START, 300) is expected
    assert not pack_sample_full({"bank": packs["bank"]}, topology, START, 300)
    assert not pack_sample_full({**packs, "second": block.model_copy(update={"packs": {}})},
                                topology, START, 300)


def test_missing_or_invalid_pack_inputs(pack_bank):
    block, topology = pack_bank
    good = block.model_copy(update={"packs": {"pack_a": block.packs["pack_a"]}})
    packets = {"bank": good}
    bad_bank = topology.banks[0].model_copy(update={"nominal_voltage_v": float("inf")})
    for telemetry, accepted in [
        (None, topology), (packets, None), ({"bank": {}}, topology),
        (packets, topology.model_copy(update={"banks": ()})),
        (packets, topology.model_copy(update={"banks": (bad_bank,)})),
    ]:
        assert not pack_sample_full(telemetry, accepted, START, 300)


def cell_block(state: str, reason: str | None) -> BankCellSafety:
    """A wire-valid entry for one bank, in the given state."""
    stop = state in ("stopped", "not_cut", "stopping")
    return BankCellSafety.model_validate({
        "state": state, "reason": reason,
        "since": START.isoformat() if stop else None,
        "end": None,
        "pack_id": "pack_a" if stop and reason != "record_lost" else None,
        "cell_v": 3.5 if stop and reason in ("cell_high", "pack_lost") else None,
    })


@pytest.mark.parametrize(("state", "reason", "expected"), [
    ("watching", None, True),
    ("unavailable", "no_cell_voltages", True),
    ("unavailable", "gate_closed", False),
    ("unavailable", "mapping_invalid", False),
    ("stopped", "cell_high", False),
    ("stopped", "record_lost", False),
    ("not_cut", "pack_lost", False),
    ("stopping", "no_reading", False),
])
def test_the_cell_proof_by_state(pack_bank, state, reason, expected):
    block, _ = pack_bank
    assert cells_watched({"bank": cell_block(state, reason)}, {"bank": block}) is expected


@pytest.mark.parametrize("order", [("bank", "second"), ("second", "bank")])
@pytest.mark.parametrize("good", [("watching", None), ("unavailable", "no_cell_voltages")])
def test_the_cell_proof_needs_every_bank(pack_bank, order, good):
    block, _ = pack_bank
    telemetry = {bank_id: block for bank_id in order}
    first, last = order
    passing, stop = cell_block(*good), cell_block("stopped", "cell_high")
    assert cells_watched({first: passing, last: passing}, telemetry)
    assert not cells_watched({first: passing, last: stop}, telemetry)
    assert not cells_watched({first: stop, last: passing}, telemetry)
    assert not cells_watched({first: passing}, telemetry)


def test_the_cell_proof_fails_closed(pack_bank):
    """No block, an empty one, or one missing the sample's bank is never a proof."""
    block, _ = pack_bank
    watching = cell_block("watching", None)
    assert not cells_watched(None, {"bank": block})
    assert not cells_watched({}, {"bank": block})
    assert not cells_watched({"other": watching}, {"bank": block})
    assert not cells_watched({"bank": watching}, None)
    assert not cells_watched({"bank": watching}, {})


def test_pack_streak_reports_at_ten_minutes_and_only_once_until_it_breaks():
    evaluator = FullChargeEvaluator()
    for minute in range(25):
        now = START + minute * MINUTE
        result = evaluator.observe_packs(
            now, minute != 12, membership=PACK_MEMBERSHIP, in_balancing_window=False,
        )
        assert result == (now if minute in (10, 23) else None)


@pytest.mark.parametrize("skip", [True, False], ids=["gap-over-90s", "nonqualifying"])
def test_pack_streak_restarts_before_ten_minutes(skip):
    evaluator = FullChargeEvaluator()
    for minute in range(17):
        if minute == 5 and skip:
            continue
        now = START + minute * MINUTE
        result = evaluator.observe_packs(
            now, minute != 5, membership=PACK_MEMBERSHIP, in_balancing_window=False,
        )
        assert result == (now if minute == 16 else None)


@pytest.mark.parametrize("restart", [False, True])
def test_pack_streak_inside_window_is_published_only_at_close(restart):
    evaluator = FullChargeEvaluator()
    for minute in range(11):
        assert observe(evaluator, minute, power=False, end_minute=11) is None
        assert evaluator.observe_packs(
            START + minute * MINUTE, True, membership=PACK_MEMBERSHIP, in_balancing_window=True,
        ) is None
    if restart:
        evaluator = FullChargeEvaluator()
    assert observe(evaluator, 11, window=False) == (
        None if restart else (START + 10 * MINUTE, "pack_telemetry")
    )
    assert evaluator.observe_packs(
        START + 11 * MINUTE, True, membership=PACK_MEMBERSHIP, in_balancing_window=False,
    ) is None


def test_pack_streak_started_after_window_suppression_waits_until_close():
    evaluator = FullChargeEvaluator()
    assert observe(evaluator, 0, power=False, end_minute=14) is None
    assert observe(evaluator, 1, window=False) is None

    for minute in range(2, 14):
        assert observe(evaluator, minute, window=False) is None
        assert evaluator.observe_packs(
            START + minute * MINUTE, True, membership=PACK_MEMBERSHIP, in_balancing_window=False,
        ) is None

    assert observe(evaluator, 14, window=False) == (START + 12 * MINUTE, "pack_telemetry")
    assert observe(evaluator, 15, window=False) is None


@pytest.mark.parametrize("pack_start, full_minute, evidence", [(0, 10, "pack_telemetry"),
                                                               (111, 120, "soc_hold")])
def test_first_window_full_wins(pack_start, full_minute, evidence):
    evaluator = FullChargeEvaluator()
    for minute in range(122):
        assert observe(evaluator, minute) is None
        assert evaluator.observe_packs(
            START + minute * MINUTE, minute >= pack_start, membership=PACK_MEMBERSHIP,
            in_balancing_window=True,
        ) is None
    assert observe(evaluator, 122, window=False) == (START + full_minute * MINUTE, evidence)
