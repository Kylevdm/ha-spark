"""Pack telemetry is display evidence in the link view, never a planning input."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ha_spark.api.contract import IntegrationLink, link_view
from ha_spark.api.snapshot_v4 import parse_snapshot_v4
from ha_spark.energy.topology import Topology

CANARY = "stored-admin-user-id-canary"
FIXTURES = Path(__file__).parent / "fixtures" / "contract"
NOW = datetime(2026, 10, 24, 12, tzinfo=UTC)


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


def pack_view() -> dict[str, object]:
    """The expected projection: request-time ages, no report times, codes kept."""
    return {
        "bank": {
            "source": "inverter",
            "trust": "trusted",
            "reason": "ok",
            "packs": {
                "pack_a": {
                    "trust": "trusted", "reason": "ok", "age_s": 0,
                    "soc_pct": 51.0, "voltage_v": 50.0, "current_a": 3.0,
                    "max_cell_v": 3.3, "min_cell_v": 3.2, "capacity_ah": 100.0,
                },
                "pack_b": {
                    "trust": "untrusted", "reason": "stale", "age_s": 61,
                    "soc_pct": None, "voltage_v": None, "current_a": None,
                    "max_cell_v": None, "min_cell_v": None, "capacity_ah": 300.0,
                },
            },
        },
    }


def test_valid_projection_with_request_time_ages():
    raw, topology = facts()
    parsed = parse_snapshot_v4(raw, topology)
    assert parsed.pack_telemetry_reason is None
    view = link_view(IntegrationLink(None, None, False, v4=parsed), NOW)
    assert view["pack_telemetry"] == pack_view()
    text = json.dumps(view)
    assert CANARY not in text
    assert "read_at" not in text and "age_s\": 0.0" not in text
    # The age is measured at request time, never the wire's send-time age.
    later = link_view(IntegrationLink(None, None, False, v4=parsed),
                      NOW + timedelta(seconds=30))
    packs = later["pack_telemetry"]["bank"]["packs"]  # type: ignore[index]
    assert [packs["pack_a"]["age_s"], packs["pack_b"]["age_s"]] == [30, 91]  # type: ignore[index]


@pytest.mark.parametrize("owner", ["addon", "pending_integration", "pending_addon"])
def test_owner_scope_hides_the_block(owner: str):
    raw, topology = facts()
    parsed = parse_snapshot_v4(raw, topology)
    # Projection must also check the owner independently of intake.
    other = replace(parsed, owner=owner)
    assert link_view(IntegrationLink(None, None, False, v4=other), NOW)[
        "pack_telemetry"] is None


@pytest.mark.parametrize("reason", ["invalid_pack_telemetry", "pack_telemetry_out_of_scope"])
def test_a_dropped_or_out_of_scope_block_is_none(reason: str):
    raw, topology = facts()
    parsed = parse_snapshot_v4(raw, topology)
    dropped = replace(parsed, pack_telemetry=None, pack_telemetry_reason=reason)
    assert link_view(IntegrationLink(None, None, False, v4=dropped), NOW)[
        "pack_telemetry"] is None


def test_below_v9_never_carries_the_block():
    raw, topology = facts()
    without = parse_snapshot_v4(
        {k: v for k, v in raw.items() if k != "pack_telemetry"}, topology)
    assert without.pack_telemetry is None
    assert link_view(IntegrationLink(None, None, False, v4=without), NOW)[
        "pack_telemetry"] is None


def test_untrusted_pack_carries_no_reading():
    raw, topology = facts()
    parsed = parse_snapshot_v4(raw, topology)
    view = link_view(IntegrationLink(None, None, False, v4=parsed), NOW)
    pack = view["pack_telemetry"]["bank"]["packs"]["pack_b"]  # type: ignore[index]
    assert pack["trust"] == "untrusted" and pack["reason"] == "stale"  # type: ignore[index]
    readings = ("soc_pct", "voltage_v", "current_a", "max_cell_v", "min_cell_v")
    assert all(pack[key] is None for key in readings)  # type: ignore[index]
