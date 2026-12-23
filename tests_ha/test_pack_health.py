"""Pack collection and repairs through a loaded, fake native site."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.ha_spark.const import DOMAIN
from custom_components.ha_spark.pack_options import BankPacks, PackTelemetry
from custom_components.ha_spark.pack_preset import free_pack_ids
from custom_components.ha_spark.repairs import async_create_fix_flow
from tests_ha.fake_solis import FakeSolisDevice
from tests_ha.guard_open import wait_guard_open
from tests_ha.test_native_device import hass_config_dir, hass_storage, native_entry  # noqa: F401
from tests_ha.test_native_entities import settled, ticks
from tests_ha.test_pack_flow import bms_device
from tests_ha.test_pack_trust import BANK, PACK


def report_pack(hass: HomeAssistant, *, soc: bool = True) -> None:
    if soc:
        hass.states.async_set(PACK.soc_entity, "40", {"unit_of_measurement": "%"})
    for entity, value, unit in ((PACK.voltage_entity, "50", "V"),
                                (PACK.current_entity, "5", "A"),
                                ("sensor.pack_a_high", "3.3", "V"),
                                ("sensor.pack_a_low", "3.2", "V")):
        hass.states.async_set(entity, value, {"unit_of_measurement": unit})
    hass.states.async_set("sensor.pack_a_link", "ok")


async def set_mapping(hass: HomeAssistant, entry: MockConfigEntry, bank: BankPacks = BANK) -> None:
    if bank.bus_problem_entity is not None:
        hass.states.async_set(bank.bus_problem_entity, "off")
    hass.config_entries.async_update_entry(entry, options={
        **entry.options, "pack_telemetry": {"banks": [bank.model_dump(mode="json")]},
    })
    assert await hass.config_entries.async_reload(entry.entry_id)
    await wait_guard_open(hass, entry)
    await hass.async_block_till_done()


def pack_issues(hass: HomeAssistant) -> set[str | None]:
    return {issue.translation_key for (domain, key), issue in ir.async_get(hass).issues.items()
            if domain == DOMAIN and key.startswith("pack_")}


async def test_pack_reports_age_on_their_own_and_repeated_soc_is_fresh(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory,
    native_transport: FakeSolisDevice,
) -> None:
    native_transport.set_read_frames()
    native_transport.set_input(33139, [73])
    entry = await native_entry(hass, aioclient_mock)
    c = entry.runtime_data
    settled(c.native)
    await c.native.async_poll(dt_util.utcnow())
    freezer.tick(timedelta(minutes=1))
    c.soc.observe(dt_util.utcnow())
    before = (c.soc.bank("bank"), c.soc.trusted("bank"), c.soc.snapshot())
    assert before[1]
    states_type = type(hass.states)
    with (patch.object(states_type, "get", autospec=True, side_effect=states_type.get) as get,
          patch.object(ir, "async_create_issue", wraps=ir.async_create_issue) as create):
        assert c.packs.banks(dt_util.utcnow()) == {}
        c.packs.observe(dt_util.utcnow())
        c.pack_health.check(dt_util.utcnow())
    assert get.call_args_list == []
    assert create.call_args_list == []
    assert (c.soc.bank("bank"), c.soc.trusted("bank"), c.soc.snapshot()) == before

    report_pack(hass)
    await set_mapping(hass, entry)
    c = entry.runtime_data
    settled(c.native)
    await c.native.async_poll(dt_util.utcnow())
    freezer.tick(timedelta(minutes=1))
    c.soc.observe(dt_util.utcnow())
    assert c.soc.bank("bank").value == 73
    assert c.soc.trusted("bank")
    old = c.packs.bank("bank", dt_util.utcnow())
    assert old.weighted_soc == 40
    freezer.tick(timedelta(seconds=50))
    report_pack(hass)
    assert c.packs.bank("bank", dt_util.utcnow()).read_at > old.read_at
    freezer.tick(timedelta(seconds=11))
    assert c.packs.bank("bank", dt_util.utcnow()).trusted
    freezer.tick(timedelta(seconds=50))
    report_pack(hass, soc=False)
    assert c.packs.bank("bank", dt_util.utcnow()).packs[0].reason == "stale"
    hass.states.async_remove(PACK.soc_entity)
    assert c.packs.bank("bank", dt_util.utcnow()).packs[0].reason == "no_reading"
    assert c.soc.trusted("bank")
    assert [t for t in native_transport.traffic if t.op != "read"] == []


@pytest.mark.parametrize("gate", ["pending", "unverified", "addon", "no_authority"])
async def test_closed_gate_reads_nothing_and_creates_no_pack_repairs(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, monkeypatch: pytest.MonkeyPatch,
    gate: str,
) -> None:
    entry = await native_entry(hass, aioclient_mock)
    report_pack(hass)
    await set_mapping(hass, entry)
    bms_device(hass, "extra")
    c = entry.runtime_data
    assert c.packs.bank("bank", dt_util.utcnow()).trusted
    if gate == "pending":
        c.ownership.owner = "pending_integration"
    elif gate == "unverified":
        c.ownership.verified = False
    elif gate == "addon":
        c.ownership.owner = "addon"
    else:
        monkeypatch.setattr(type(c.authority), "state", property(lambda self: None))
    states_type = type(hass.states)
    with (patch.object(states_type, "get", autospec=True, side_effect=states_type.get) as get,
          patch.object(dr, "async_entries_for_config_entry",
                       wraps=dr.async_entries_for_config_entry) as discover,
          patch.object(ir, "async_create_issue", wraps=ir.async_create_issue) as create):
        c.packs.observe(dt_util.utcnow())
        assert c.packs.banks(dt_util.utcnow()) == {}
        c.pack_health.check(dt_util.utcnow())
        assert c.pack_health.findings == frozenset()
    assert get.call_args_list == []
    assert discover.call_args_list == []
    assert create.call_args_list == []


async def test_untrusted_pack_repair_starts_at_fifteen_minutes_and_clears(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory,
) -> None:
    entry = await native_entry(hass, aioclient_mock)
    await set_mapping(hass, entry)
    health = entry.runtime_data.pack_health
    with patch.object(ir, "async_create_issue", wraps=ir.async_create_issue) as create:
        freezer.tick(timedelta(minutes=14))
        health.check(dt_util.utcnow())
    assert create.call_args_list == []
    freezer.tick(timedelta(minutes=1))
    health.check(dt_util.utcnow())
    assert pack_issues(hass) == {"pack_untrusted"}
    report_pack(hass)
    await ticks(hass, freezer, 1)
    assert pack_issues(hass) == set()


async def test_pack_and_bank_findings_hold_until_fresh_off_without_affecting_trust(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory,
) -> None:
    entry = await native_entry(hass, aioclient_mock)
    pack_finding = "binary_sensor.pack_finding"
    bank_finding = "binary_sensor.bank_finding"
    report_pack(hass)
    hass.states.async_set(pack_finding, "on")
    hass.states.async_set(bank_finding, "unavailable")
    pack = PACK.model_copy(update={"problem_entities": (pack_finding,)})
    bank = BANK.model_copy(update={"packs": (pack,), "problem_entities": (bank_finding,)})
    await set_mapping(hass, entry, bank)
    c = entry.runtime_data
    assert c.pack_health.findings == {pack_finding}
    assert pack_issues(hass) == {"pack_finding", "pack_problem_unavailable"}
    hass.states.async_set("binary_sensor.bus", "unavailable")
    c.pack_health.check(dt_util.utcnow())
    assert c.packs.bank("bank", dt_util.utcnow()).trusted
    hass.states.async_set("binary_sensor.bus", "off")
    hass.states.async_set(pack_finding, "off")
    freezer.tick(timedelta(seconds=61))
    c.pack_health.check(dt_util.utcnow())
    assert c.pack_health.findings == {pack_finding}
    hass.states.async_set(pack_finding, "unavailable")
    hass.states.async_set(bank_finding, "on")
    c.pack_health.check(dt_util.utcnow())
    assert c.pack_health.findings == {pack_finding, bank_finding}
    c.ownership.verified = False
    c.pack_health.check(dt_util.utcnow())
    assert c.pack_health.findings == frozenset()
    c.ownership.verified = True
    c.pack_health.check(dt_util.utcnow())
    assert c.pack_health.findings == {pack_finding, bank_finding}
    hass.states.async_set(pack_finding, "off")
    hass.states.async_set(bank_finding, "off")
    c.pack_health.check(dt_util.utcnow())
    assert c.pack_health.findings == frozenset()
    assert pack_issues(hass) == set()


async def test_invalid_bank_repair_clears_and_unmapped_fix_opens_preset_checklist(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
) -> None:
    entry = await native_entry(hass, aioclient_mock)
    _, extra = bms_device(hass, "extra")
    await set_mapping(hass, entry, BANK.model_copy(update={"bank_id": "gone"}))
    issue_id = f"pack_unmapped_{entry.entry_id}_extra"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.is_fixable
    assert pack_issues(hass) == {"pack_mapping_invalid", "pack_unmapped"}
    assert entry.runtime_data.packs.banks(dt_util.utcnow()) == {}
    flow = await async_create_fix_flow(hass, issue_id, issue.data)
    flow.hass = hass
    result = await flow.async_step_init()
    assert result["type"] is FlowResultType.FORM
    assert result["description_placeholders"] == {"packs": "`extra`"}

    # The preset maps it as pack_1: a pack is mapped by its own SoC entity, never by its serial.
    soc = er.async_get(hass).async_get_or_create(
        "sensor", "mqtt", "bms_flux_extra_reported_soc", device_id=extra.id,
        suggested_object_id=PACK.soc_entity.removeprefix("sensor."))
    assert soc.entity_id == PACK.soc_entity
    await set_mapping(hass, entry, BANK.model_copy(update={"packs": (
        PACK.model_copy(update={"id": "pack_1"}),
    )}))
    assert pack_issues(hass) == set()
    _, removed = bms_device(hass, "removed")
    health = entry.runtime_data.pack_health
    health.check(dt_util.utcnow())
    assert pack_issues(hass) == {"pack_unmapped"}
    dr.async_get(hass).async_remove_device(removed.id)
    health.check(dt_util.utcnow())
    assert pack_issues(hass) == set()
    assert dr.async_get(hass).async_get(extra.id) is not None


async def test_restored_inactive_pack_issue_is_reactivated(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
) -> None:
    """HA restores issues after a restart as inactive; the next check makes them active again."""
    from dataclasses import replace

    entry = await native_entry(hass, aioclient_mock)
    await set_mapping(hass, entry, BANK.model_copy(update={"bank_id": "gone"}))
    registry = ir.async_get(hass)
    key = (DOMAIN, f"pack_mapping_invalid_{entry.entry_id}_mapping")
    registry.issues[key] = replace(registry.issues[key], active=False)
    entry.runtime_data.pack_health.check(dt_util.utcnow())
    assert registry.issues[key].active


def test_preset_ids_skip_every_mapped_pack_id() -> None:
    """Batch review of #968: a second preset run never reuses a mapped pack's id."""
    # Only the ids matter here, so skip validation (two copies share their entities).
    mapping = PackTelemetry.model_construct(banks=(BankPacks.model_construct(
        bank_id="bank", packs=(PACK.model_copy(update={"id": "pack_1"}),
                               PACK.model_copy(update={"id": "pack_3"}))),))
    assert free_pack_ids(mapping, 3) == ["pack_2", "pack_4", "pack_5"]
    assert free_pack_ids(None, 2) == ["pack_1", "pack_2"]
