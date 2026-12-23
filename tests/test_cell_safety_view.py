"""Cell safety sentences and their allowlisted link projection (#996 D8)."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ha_spark.api.cell_safety_view import cell_safety_sentence
from ha_spark.api.contract import IntegrationLink, SiteSnapshot, link_view
from ha_spark.api.snapshot_v4 import (
    BankCellSafety,
    BankPackTelemetry,
    parse_snapshot_v4,
)
from ha_spark.energy.topology import Topology

FIXTURES = Path(__file__).parent / "fixtures" / "contract"
NOW = datetime(2026, 10, 24, 12, tzinfo=UTC)
TOKYO = "Asia/Tokyo"
BANK = "b0_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
BANK_TWO = "b1_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"


def stopped(reason: str = "cell_high", *, end: str | None = "2026-10-24T20:35:00+00:00",
            state: str = "stopped") -> BankCellSafety:
    entry: dict[str, object] = {
        "state": state, "reason": reason,
        "since": "2026-10-24T11:59:00+00:00", "end": end,
    }
    if reason == "cell_high":
        entry.update(pack_id="pack_a", cell_v=3.66)
    elif reason == "pack_lost":
        entry.update(pack_id="pack_a", cell_v=3.5)
    elif reason == "no_reading":
        entry.update(pack_id="pack_b", cell_v=None)
    else:
        entry.update(pack_id=None, cell_v=None)
    return BankCellSafety.model_validate(entry)


def cause(reason: str) -> str:
    return {
        "cell_high": "a cell in pack pack_a reached 3.66 V",
        "pack_lost": "pack pack_a stopped reporting its cells near full, last at 3.5 V",
        "no_reading": "pack pack_b has given no cell reading",
        "record_lost": "the record of earlier cell stops is missing or unreadable",
    }[reason]


@pytest.mark.parametrize(("state", "prefix"), [
    ("stopped", "Charging stopped until 05:35"),
    ("stopping", "Stopping the charge until 05:35"),
    ("not_cut", "Not cut in Protect"),
])
@pytest.mark.parametrize("reason", ["cell_high", "pack_lost", "no_reading", "record_lost"])
def test_every_stop_state_and_reason_has_its_sentence(state, prefix, reason):
    bank = stopped(reason, state=state)
    assert cell_safety_sentence(bank, TOKYO, "protect", False) == (
        f"{prefix}: {cause(reason)}."
    )


def test_watching_sentence():
    assert cell_safety_sentence(BankCellSafety(state="watching"), TOKYO, "observe", False) == (
        "Watching the battery cells."
    )


@pytest.mark.parametrize(("reason", "sentence"), [
    ("no_cell_voltages", "No cell safety check: no cell voltages mapped."),
    ("mapping_invalid", "No cell safety check: the battery pack mapping isn't valid."),
    ("gate_closed", "No cell safety check: the battery packs can't be used right now."),
])
def test_unavailable_reasons_map_to_fixed_sentences(reason, sentence):
    bank = BankCellSafety(state="unavailable", reason=reason)
    assert cell_safety_sentence(bank, TOKYO, "protect", False) == sentence


@pytest.mark.parametrize(("state", "prefix"), [
    ("stopped", "Charging stopped"), ("stopping", "Stopping the charge"),
])
@pytest.mark.parametrize("reason", ["cell_high", "pack_lost", "no_reading", "record_lost"])
def test_a_null_end_says_the_window_ending_is_unconfirmed(state, prefix, reason):
    bank = stopped(reason, end=None, state=state)
    assert cell_safety_sentence(bank, TOKYO, "protect", False) == (
        f"{prefix} until ha-spark can confirm that this charge window is over: "
        f"{cause(reason)}."
    )
    assert cell_safety_sentence(bank, TOKYO, "protect", False).count("until ") == 1


def test_not_cut_names_the_mode_or_temporary_manual_control():
    bank = stopped(state="not_cut")
    assert cell_safety_sentence(bank, TOKYO, "observe", False) == (
        f"Not cut in Observe: {cause('cell_high')}."
    )
    assert cell_safety_sentence(bank, TOKYO, "protect", False) == (
        f"Not cut in Protect: {cause('cell_high')}."
    )
    assert cell_safety_sentence(bank, TOKYO, "protect", True) == (
        f"Not cut in Temporary manual control: {cause('cell_high')}."
    )
    assert cell_safety_sentence(bank, TOKYO, "optimise", True) == (
        f"Not cut in Temporary manual control: {cause('cell_high')}."
    )
    assert cell_safety_sentence(bank, TOKYO, "optimise", False) == (
        f"Not cut while the mode changes: {cause('cell_high')}."
    )
    assert cell_safety_sentence(bank, TOKYO, None, False) == (
        f"Not cut: {cause('cell_high')}."
    )
    assert cell_safety_sentence(bank, TOKYO, "unknown", False) == (
        f"Not cut: {cause('cell_high')}."
    )


@pytest.mark.parametrize(("volts", "words"), [
    (3.660, "3.66"), (3.5, "3.5"), (3.651, "3.651"), (3.600, "3.6"), (3.0, "3"),
])
def test_volts_are_without_trailing_zeros(volts, words):
    bank = BankCellSafety.model_validate({
        "state": "stopped", "reason": "cell_high",
        "since": "2026-10-24T11:59:00+00:00", "end": "2026-10-24T20:35:00+00:00",
        "pack_id": "pack_a", "cell_v": volts,
    })
    assert cell_safety_sentence(bank, TOKYO, "optimise", False).startswith(
        f"Charging stopped until 05:35: a cell in pack pack_a reached {words} V."
    )


def test_household_time_zone_converts_the_end_time():
    bank = stopped()
    bank_utc = BankCellSafety.model_validate({
        **bank.model_dump(mode="json"), "end": "2026-10-24T05:35:00+00:00",
    })
    assert cell_safety_sentence(bank, "UTC", "protect", False).startswith(
        "Charging stopped until 20:35:"
    )
    assert cell_safety_sentence(bank_utc, "Asia/Tokyo", "protect", False).startswith(
        "Charging stopped until 14:35:"
    )
    london_summer = BankCellSafety.model_validate({
        **bank.model_dump(mode="json"), "end": "2026-10-24T04:35:00+00:00",
    })
    assert cell_safety_sentence(london_summer, "Europe/London", "protect", False).startswith(
        "Charging stopped until 05:35:"
    )


@pytest.mark.parametrize(("end", "zone"), [
    ("9999-12-31T23:59:59+00:00", TOKYO), ("0001-01-01T00:00:00+00:00", "America/New_York"),
])
def test_an_end_no_clock_can_show_never_raises(end, zone):
    assert cell_safety_sentence(stopped(end=end), zone, "optimise", False).startswith(
        "Charging stopped until ha-spark can confirm that this charge window is over:"
    )


def facts(version: int = 10):
    raw = json.loads((FIXTURES / "site_snapshot_v4_max.json").read_text())
    topology = Topology.model_validate(raw["topology"]["topology"])
    raw["api_version"] = version
    raw["authority"]["mode"] = "protect"
    raw["authority"]["manual_session"] = None
    raw["cell_safety"] = {
        BANK: {
            "state": "stopped", "reason": "cell_high",
            "since": "2026-10-24T11:59:00+00:00", "end": "2026-10-24T20:35:00+00:00",
            "pack_id": "pack_a", "cell_v": 3.66,
        },
        BANK_TWO: {"state": "watching", "reason": None, "since": None, "end": None,
                   "pack_id": None, "cell_v": None},
    }
    return raw, topology


def snapshot(zone: str | None = "Asia/Tokyo") -> SiteSnapshot:
    raw = {
        "api_version": 10, "release_version": "0.52.0",
        "site_id": "6f1c2b3a-9d84-4e57-a1c0-2f3e4d5c6b7a", "sent_at": NOW.isoformat(),
    }
    if zone is not None:
        raw["household_time_zone"] = zone
    return SiteSnapshot.model_validate(raw)


def test_link_view_projects_two_banks_with_sentences_only():
    raw, topology = facts()
    parsed = parse_snapshot_v4(raw, topology)
    link = IntegrationLink(snapshot(), NOW, False, v4=parsed)
    view = link_view(link, NOW, timezone="Asia/Tokyo")
    assert view["cell_safety"] == {
        BANK: {
            "state": "stopped",
            "sentence": "Charging stopped until 05:35: a cell in pack pack_a reached 3.66 V.",
            "warn": True,
        },
        BANK_TWO: {"state": "watching", "sentence": "Watching the battery cells.", "warn": False},
    }
    for entry in view["cell_safety"].values():  # type: ignore[union-attr]
        assert set(entry) == {"state", "sentence", "warn"}
    text = json.dumps(view)
    assert "since" not in text and "pack_id" not in text and "cell_v" not in text


def test_link_view_uses_the_request_household_time_zone_when_given():
    raw, topology = facts()
    link = IntegrationLink(snapshot(None), NOW, False,
                           v4=parse_snapshot_v4(raw, topology))
    assert link_view(link, NOW, timezone="America/New_York")["cell_safety"][BANK][  # type: ignore[index]
        "sentence"
    ].startswith("Charging stopped until 16:35:")


@pytest.mark.parametrize("owner", ["addon", "pending_integration", "pending_addon"])
def test_link_view_hides_cell_safety_outside_integration_ownership(owner):
    raw, topology = facts()
    parsed = replace(parse_snapshot_v4(raw, topology), owner=owner)
    assert link_view(IntegrationLink(snapshot(), NOW, False, v4=parsed), NOW)[
        "cell_safety"] is None


@pytest.mark.parametrize("reason", ["invalid_cell_safety", "cell_safety_out_of_scope"])
def test_link_view_hides_a_rejected_block_only(reason):
    raw, topology = facts()
    parsed = replace(
        parse_snapshot_v4(raw, topology), cell_safety_reason=reason,
        pack_telemetry={"bank": BankPackTelemetry(
            source=None, trust="untrusted", reason="ok", packs={},
        )},
    )
    # Even if the kept model held an entry, a rejected block is never projected.
    assert parsed.cell_safety is not None
    view = link_view(IntegrationLink(snapshot(), NOW, False, v4=parsed), NOW)
    assert view["cell_safety"] is None
    assert view["pack_telemetry"] is not None


def test_integration_at_version_9_never_carries_cell_safety():
    raw, topology = facts(version=9)
    parsed = parse_snapshot_v4(raw, topology)
    assert parsed.cell_safety is None
    assert parsed.cell_safety_reason == "cell_safety_out_of_scope"
    assert link_view(IntegrationLink(snapshot(), NOW, False, v4=parsed), NOW)[
        "cell_safety"] is None


def test_a_rejected_block_reaches_the_link_only_as_no_row():
    raw, topology = facts()
    raw["cell_safety"][BANK] = {"state": "stopped", "reason": "gate_closed"}
    parsed = parse_snapshot_v4(raw, topology)
    assert parsed.cell_safety is None and parsed.cell_safety_reason == "invalid_cell_safety"
    parsed = replace(parsed, pack_telemetry={"bank": BankPackTelemetry(
        source=None, trust="untrusted", reason="ok", packs={},
    )})
    view = link_view(IntegrationLink(snapshot(), NOW, False, v4=parsed), NOW)
    assert view["cell_safety"] is None
    assert view["pack_telemetry"] is not None
    assert view["authority_owner"] == "integration"


@pytest.mark.parametrize(("state", "reason", "warn"), [
    ("watching", None, False),
    ("unavailable", "no_cell_voltages", False),
    ("unavailable", "mapping_invalid", True),
    ("unavailable", "gate_closed", True),
    ("stopped", "record_lost", True),
    ("stopping", "record_lost", True),
    ("not_cut", "record_lost", True),
])
def test_every_state_but_watching_or_unmapped_warns(state, reason, warn):
    raw, topology = facts()
    raw["cell_safety"] = {BANK: {
        "state": state, "reason": reason, "end": None, "pack_id": None, "cell_v": None,
        "since": NOW.isoformat() if reason == "record_lost" else None}}
    parsed = parse_snapshot_v4(raw, topology)
    view = link_view(IntegrationLink(snapshot(), NOW, False, v4=parsed), NOW)
    assert view["cell_safety"][BANK]["warn"] is warn  # type: ignore[index]


@pytest.mark.parametrize(("age_s", "skew", "shown"), [
    (90, False, True), (91, False, False), (0, True, False),
])
def test_cell_safety_is_shown_only_while_connected(age_s, skew, shown):
    raw, topology = facts()
    link = IntegrationLink(snapshot(), NOW - timedelta(seconds=age_s), skew,
                           v4=parse_snapshot_v4(raw, topology))
    assert (link_view(link, NOW)["cell_safety"] is not None) is shown


@pytest.mark.parametrize(("mode", "manual", "where"), [
    ("protect", False, "Protect"), ("protect", True, "Temporary manual control"),
])
def test_the_mode_and_the_manual_session_reach_the_sentence(mode, manual, where):
    raw, topology = facts()
    raw["authority"]["mode"] = mode
    raw["cell_safety"][BANK]["state"] = "not_cut"
    if manual:
        original = json.loads((FIXTURES / "site_snapshot_v4_max.json").read_text())
        raw["authority"]["manual_session"] = original["authority"]["manual_session"]
        assert raw["authority"]["manual_session"] is not None
    parsed = parse_snapshot_v4(raw, topology)
    view = link_view(IntegrationLink(snapshot(), NOW, False, v4=parsed), NOW)
    assert view["cell_safety"][BANK]["sentence"].startswith(  # type: ignore[index]
        f"Not cut in {where}:")
