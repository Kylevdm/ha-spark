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
