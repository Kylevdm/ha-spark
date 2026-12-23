"""Pack telemetry is optional v9 evidence, never a substitute for bank SoC."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from ha_spark.api.native_apply import snapshot_soc
from ha_spark.api.snapshot_v4 import parse_snapshot_v4
from ha_spark.config import Settings
from ha_spark.energy.topology import Topology
from tests.native_helpers import NOW, native_link

FIXTURES = Path(__file__).parent / "fixtures" / "contract"


@pytest.fixture
def facts():
    raw = json.loads((FIXTURES / "site_snapshot_v4_max.json").read_text())
    topology = raw["topology"]["topology"]
    old_id = topology["banks"][0]["id"]
    for device in topology["inverters"] + topology["v2l_chargers"]:
        if device["bank_id"] == old_id:
            device["bank_id"] = "bank"
    topology["banks"][0]["id"] = raw["banks"][0]["id"] = "bank"
    raw["api_version"] = 9
    raw["pack_telemetry"] = json.loads((FIXTURES / "pack_telemetry_v9.json").read_text())
    return raw, Topology.model_validate(topology)


def test_v9_accepts_pack_telemetry(facts):
    raw, topology = facts
    parsed = parse_snapshot_v4(raw, topology)
    assert parsed.pack_telemetry_reason is None
    assert parsed.pack_telemetry is not None
    bank = parsed.pack_telemetry["bank"]
    assert bank.model_dump(mode="json", round_trip=True) == json.loads(
        json.dumps(raw["pack_telemetry"]["bank"]).replace("+00:00", "Z")
    )


@pytest.mark.parametrize(("key", "value"), [
    ("reason", "unknown"), ("current_a", float("inf")), ("current_a", 1e20),
    ("voltage_v", float("nan")), ("soc_pct", 101), ("soc_pct", None),
    ("soc_pct", True), ("voltage_v", 0), ("read_at", None), ("age_s", -1),
    ("capacity_ah", 2001),
])
def test_invalid_pack_reading_drops_only_the_block(facts, key, value):
    raw, topology = facts
    raw["pack_telemetry"]["bank"]["packs"]["pack_a"][key] = value
    assert_dropped(raw, topology)


@pytest.mark.parametrize("trust", ["bogus", "Trusted", True, 1, None, "missing"])
def test_invalid_bank_trust_drops_only_the_block(facts, trust):
    """Batch review of #968 (A): the v9 bank entry must carry a usable trust."""
    raw, topology = facts
    if trust == "missing":
        del raw["pack_telemetry"]["bank"]["trust"]
    else:
        raw["pack_telemetry"]["bank"]["trust"] = trust
    assert_dropped(raw, topology)


@pytest.mark.parametrize("case", [
    "foreign_bank", "duplicate_pack", "too_many_packs", "too_many_banks", "not_dict", "null",
])
def test_invalid_pack_block_drops_only_the_block(facts, case):
    raw, topology = facts
    block = raw["pack_telemetry"]
    bank = block["bank"]
    if case == "foreign_bank":
        block["foreign"] = block.pop("bank")
    elif case == "duplicate_pack":
        block[topology.banks[1].id] = bank
    elif case == "too_many_packs":
        bank["packs"] = {f"pack_{i}": bank["packs"]["pack_a"] for i in range(17)}
    elif case == "too_many_banks":
        raw["pack_telemetry"] = {f"bank_{i}": bank for i in range(7)}
    else:
        raw["pack_telemetry"] = [] if case == "not_dict" else None
    assert_dropped(raw, topology)


def assert_dropped(raw, topology):
    without = parse_snapshot_v4({k: v for k, v in raw.items() if k != "pack_telemetry"}, topology)
    parsed = parse_snapshot_v4(raw, topology)
    assert parsed.pack_telemetry is None
    assert parsed.pack_telemetry_reason == "invalid_pack_telemetry"
    assert parsed.banks == without.banks


@pytest.mark.parametrize(("version", "owner"), [
    (8, "integration"), (9, "addon"), (9, "pending_integration"), (9, "pending_addon"),
])
def test_pack_block_version_and_owner_scope(facts, version, owner):
    raw, topology = facts
    assert "pack_telemetry" in raw
    parsed = parse_snapshot_v4(raw | {"api_version": version, "authority_owner": owner}, topology)
    assert parsed.pack_telemetry is None
    # A present block outside its scope is dropped with a reason, not mistaken for an absent one.
    assert parsed.pack_telemetry_reason == "pack_telemetry_out_of_scope"
    without = dict(raw)
    del without["pack_telemetry"]
    parsed = parse_snapshot_v4(without | {"api_version": version, "authority_owner": owner},
                               topology)
    assert parsed.pack_telemetry_reason is None


@pytest.mark.parametrize("version", [8, 9])
def test_disagreement_bank_reason_is_versioned(facts, version):
    raw, topology = facts
    raw["banks"][0]["soc"] = {
        "value": None, "read_at": None, "trust": "untrusted", "reason": "disagreement",
    }
    parsed = parse_snapshot_v4(raw | {"api_version": version}, topology)
    soc = parsed.banks[0].soc
    if version == 8:
        assert soc is None
    else:
        assert soc is not None and soc.reason == "disagreement"


@pytest.mark.parametrize("reason", ["implausible", "disagreement"])
def test_pack_telemetry_never_replaces_untrusted_bank_soc(facts, reason):
    raw, topology = facts
    block = raw["pack_telemetry"]["bank"]
    del block["packs"]["pack_b"]
    block["source"] = None
    block["reason"] = reason
    raw["banks"][0]["soc"].update(trust="untrusted", reason=reason)
    if reason == "disagreement":
        raw["banks"][0]["soc"].update(value=None, read_at=None)
    parsed = parse_snapshot_v4(raw, topology)
    assert parsed.pack_telemetry is not None
    assert parsed.pack_telemetry["bank"].packs["pack_a"].trust == "trusted"
    settings = Settings()
    measurement = snapshot_soc(replace(native_link(settings), v4=parsed), NOW, settings)
    assert measurement.status.value == reason
    assert not measurement.ok and measurement.soc_now == 0


@pytest.mark.parametrize("change", [
    {"trust": "untrusted", "reason": "stale"},
    {"trust": "trusted", "reason": "stale"},
    {"trust": "untrusted", "reason": "ok", "soc_pct": None, "voltage_v": None,
     "current_a": None, "max_cell_v": None, "min_cell_v": None},
])
def test_contradictory_pack_entry_drops_only_the_block(facts, change):
    """Review of #973: a pack's trust, reason and readings must agree."""
    raw, topology = facts
    without = dict(raw)
    del without["pack_telemetry"]
    pack = next(p for p in raw["pack_telemetry"]["bank"]["packs"].values()
                if p["trust"] == "trusted")
    pack.update(change)
    parsed = parse_snapshot_v4(raw, topology)
    assert parsed.pack_telemetry is None
    assert parsed.pack_telemetry_reason == "invalid_pack_telemetry"
    assert parsed.banks == parse_snapshot_v4(without, topology).banks


def test_trusted_disagreement_is_never_kept(facts):
    """Review of #973: a disagreement can never arrive as a trusted bank observation."""
    raw, topology = facts
    soc = raw["banks"][0]["soc"]
    assert soc["trust"] == "trusted"
    soc["reason"] = "disagreement"
    assert parse_snapshot_v4(raw, topology).banks[0].soc is None


STOP_ENTRY = {
    "state": "stopped", "reason": "cell_high", "since": "2026-10-24T11:59:00+00:00",
    "end": None, "pack_id": "pack_a", "cell_v": 3.651,
}


@pytest.fixture
def cell_facts(facts):
    raw, topology = facts
    raw["api_version"] = 10
    raw["cell_safety"] = json.loads((FIXTURES / "cell_safety_v10.json").read_text())
    return raw, topology


def assert_cell_dropped(raw, topology):
    without = {k: v for k, v in raw.items() if k != "cell_safety"}
    parsed = parse_snapshot_v4(raw, topology)
    assert parsed.cell_safety is None
    assert parsed.cell_safety_reason == "invalid_cell_safety"
    clean = parse_snapshot_v4(without, topology)
    assert parsed.banks == clean.banks
    assert parsed.pack_telemetry == clean.pack_telemetry
    assert parsed.export == clean.export


def test_v10_accepts_cell_safety(cell_facts):
    raw, topology = cell_facts
    parsed = parse_snapshot_v4(raw, topology)
    assert parsed.cell_safety_reason is None
    assert parsed.cell_safety is not None
    assert parsed.cell_safety["bank"].model_dump(mode="json", round_trip=True) == {
        "state": "watching", "reason": None, "since": None, "end": None,
        "pack_id": None, "cell_v": None,
    }


@pytest.mark.parametrize(("key", "value"), [
    ("state", "unknown"), ("state", None), ("state", "stopped"), ("state", "unavailable"),
    ("state", "charging"), ("reason", "cell_high"), ("reason", "unknown"),
    ("since", "2026-10-24T12:00:00+00:00"), ("since", "tomorrow"),
    ("end", "2026-10-24T12:00:00+00:00"), ("pack_id", "pack_a"), ("pack_id", "bad id!"),
    ("cell_v", 3.5), ("cell_v", 0), ("cell_v", 5), ("cell_v", True), ("cell_v", "3.5"),
    ("cell_v", float("inf")), ("cell_v", float("nan")),
])
def test_invalid_cell_entry_drops_only_the_block(cell_facts, key, value):
    raw, topology = cell_facts
    raw["cell_safety"]["bank"][key] = value
    assert_cell_dropped(raw, topology)


@pytest.mark.parametrize("changes", [
    {"since": None}, {"reason": None}, {"reason": "gate_closed"}, {"reason": "no_cell_voltages"},
    {"pack_id": None}, {"cell_v": None}, {"cell_v": 0}, {"cell_v": 5}, {"cell_v": True},
    {"reason": "record_lost"}, {"reason": "no_reading"}, {"end": "not a timestamp"},
    {"since": "2026-10-24T11:59:00"},
])
def test_stop_entries_must_be_consistent(cell_facts, changes):
    raw, topology = cell_facts
    raw["cell_safety"]["bank"] = STOP_ENTRY | changes
    assert_cell_dropped(raw, topology)


@pytest.mark.parametrize(("reason", "pack_id", "cell_v"), [
    ("cell_high", "pack_a", 3.651), ("pack_lost", "pack_a", 3.45),
    ("no_reading", "pack_a", None), ("record_lost", None, None),
])
@pytest.mark.parametrize("end", ["2026-10-24T14:05:00+00:00", None])
@pytest.mark.parametrize("state", ["stopped", "not_cut", "stopping"])
def test_every_stop_state_accepts_only_its_own_shape(
    cell_facts, state, reason, pack_id, cell_v, end,
):
    raw, topology = cell_facts
    raw["cell_safety"]["bank"] = {
        "state": state, "reason": reason, "since": "2026-10-24T11:59:00+00:00",
        "end": end, "pack_id": pack_id, "cell_v": cell_v,
    }
    parsed = parse_snapshot_v4(raw, topology)
    assert parsed.cell_safety_reason is None
    assert parsed.cell_safety is not None
    entry = parsed.cell_safety["bank"]
    assert (entry.state, entry.reason, entry.pack_id, entry.cell_v) == (
        state, reason, pack_id, cell_v)


@pytest.mark.parametrize("reason", ["mapping_invalid", "no_cell_voltages", "gate_closed"])
def test_unavailable_carries_only_its_reason(cell_facts, reason):
    raw, topology = cell_facts
    raw["cell_safety"]["bank"] = {
        "state": "unavailable", "reason": reason, "since": None, "end": None,
        "pack_id": None, "cell_v": None,
    }
    assert parse_snapshot_v4(raw, topology).cell_safety_reason is None


@pytest.mark.parametrize("extra", [
    {"reason": "cell_high"}, {"since": "2026-10-24T11:59:00+00:00"},
    {"end": "2026-10-24T14:05:00+00:00"}, {"pack_id": "pack_a"}, {"cell_v": 3.5},
])
def test_unavailable_with_anything_else_set_is_invalid(cell_facts, extra):
    raw, topology = cell_facts
    raw["cell_safety"]["bank"] = {
        "state": "unavailable", "reason": "gate_closed", "since": None, "end": None,
        "pack_id": None, "cell_v": None,
    } | extra
    assert_cell_dropped(raw, topology)


@pytest.mark.parametrize("case", [
    "foreign_bank", "not_dict", "null", "too_many_banks", "entry_not_dict",
])
def test_invalid_cell_block_drops_only_the_block(cell_facts, case):
    raw, topology = cell_facts
    block = raw["cell_safety"]
    if case == "foreign_bank":
        block["foreign"] = block.pop("bank")
    elif case == "too_many_banks":
        raw["cell_safety"] = {f"b{i}": block["bank"] for i in range(7)}
    elif case == "entry_not_dict":
        block["bank"] = "watching"
    else:
        raw["cell_safety"] = [] if case == "not_dict" else None
    assert_cell_dropped(raw, topology)


def test_a_block_may_cover_fewer_banks_than_the_topology(cell_facts):
    """A bank missing from the block is the proof's failure, not the parser's."""
    raw, topology = cell_facts
    parsed = parse_snapshot_v4(raw, topology)
    assert parsed.cell_safety is not None
    assert set(parsed.cell_safety) < {b.id for b in parsed.banks}


@pytest.mark.parametrize(("version", "owner"), [
    (9, "integration"), (10, "addon"), (10, "pending_integration"), (10, "pending_addon"),
])
def test_cell_block_version_and_owner_scope(cell_facts, version, owner):
    raw, topology = cell_facts
    assert "cell_safety" in raw
    parsed = parse_snapshot_v4(raw | {"api_version": version, "authority_owner": owner}, topology)
    assert parsed.cell_safety is None
    # A present block outside its scope is dropped with a reason, not mistaken for an absent one.
    assert parsed.cell_safety_reason == "cell_safety_out_of_scope"
    without = dict(raw)
    del without["cell_safety"]
    parsed = parse_snapshot_v4(without | {"api_version": version, "authority_owner": owner},
                               topology)
    assert parsed.cell_safety_reason is None


@pytest.mark.parametrize(("version", "reason"), [
    (10, None), (10, "manual"), (10, "automatic"),
])
def test_supervision_provenance_is_read_from_v10(cell_facts, version, reason):
    raw, topology = cell_facts
    supervisions = [e["supervision"] for e in raw["export"] if e["supervision"] is not None]
    assert supervisions
    for supervision in supervisions:
        if reason is None:
            supervision.pop("provenance", None)
        else:
            supervision["provenance"] = reason
    parsed = parse_snapshot_v4(raw, topology)
    assert parsed.export_reason is None
    assert all(e.supervision is not None and e.supervision.provenance == reason
               for e in parsed.export if e.supervision is not None)


def test_supervision_provenance_below_v10_refuses_only_the_export_block(cell_facts):
    raw, topology = cell_facts
    for entry in raw["export"]:
        if entry["supervision"] is not None:
            entry["supervision"]["provenance"] = "automatic"
    parsed = parse_snapshot_v4(raw | {"api_version": 9}, topology)
    assert parsed.export_reason == "invalid_export"
    assert parsed.export == ()
    # The refusal degrades alone: nothing else in the snapshot is lost.
    assert parsed.cell_safety_reason == "cell_safety_out_of_scope"
    assert parsed.pack_telemetry is not None
    assert parsed.banks
