"""Pack telemetry options, including the registry-based bms-flux preset."""

from copy import deepcopy
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.translation import async_get_translations
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ha_spark.const import DOMAIN
from tests_ha.test_pack_trust import PACK
from tests_ha.test_topology_flow import STORED_TOPOLOGY, choose, entry_for


def native_topology() -> dict[str, Any]:
    topology = deepcopy(STORED_TOPOLOGY)
    topology["inverters"][0].update(transport="native", gateway_host="gateway.invalid")
    return topology


async def test_manual_mapping_validates_caps_edits_and_clears_without_topology_change(
    hass: HomeAssistant,
) -> None:
    topology = native_topology()
    entry = entry_for(hass, topology=topology, topology_revision=7, soc_max_report_age_minutes=2)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    flow_id = result["flow_id"]
    assert "pack_telemetry" in result["menu_options"]
    await choose(hass, flow_id, "pack_telemetry")
    await choose(hass, flow_id, "pack_manual")
    configure = hass.config_entries.options.async_configure
    await configure(flow_id, {"bank_id": "bank"})
    pack = PACK.model_dump(mode="json", exclude_none=True)
    result = await configure(flow_id, {**pack, "capacity_ah": 0})
    assert result["errors"] == {"base": "invalid_pack_mapping"}
    assert "pack_telemetry" not in entry.options
    result = await configure(flow_id, {**pack, "max_age_s": 300})
    assert result["step_id"] == "pack_bank"
    result = await configure(flow_id, {"bus_problem_entity": PACK.soc_entity})
    assert result["errors"] == {"base": "invalid_pack_mapping"}
    assert "pack_telemetry" not in entry.options
    result = await configure(flow_id, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["pack_telemetry"]["banks"][0]["packs"][0]["max_age_s"] == 120
    assert (entry.options["topology"], entry.options["topology_revision"]) == (topology, 7)

    flow_id = (await hass.config_entries.options.async_init(entry.entry_id))["flow_id"]
    await choose(hass, flow_id, "pack_telemetry")
    await choose(hass, flow_id, "pack_manual")
    await configure(flow_id, {"bank_id": "bank", "existing_pack": PACK.id})
    await configure(flow_id, {**pack, "id": "renamed", "max_age_s": 42})
    await configure(flow_id, {})
    saved = entry.options["pack_telemetry"]["banks"][0]["packs"]
    assert [(p["id"], p["max_age_s"]) for p in saved] == [("renamed", 42)]

    flow_id = (await hass.config_entries.options.async_init(entry.entry_id))["flow_id"]
    await choose(hass, flow_id, "pack_telemetry")
    await choose(hass, flow_id, "pack_clear")
    result = await configure(flow_id, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "pack_telemetry" not in entry.options
    assert (entry.options["topology"], entry.options["topology_revision"]) == (topology, 7)


def bms_device(hass: HomeAssistant, serial: str) -> tuple[MockConfigEntry, dr.DeviceEntry]:
    mqtt = MockConfigEntry(domain="mqtt")
    mqtt.add_to_hass(hass)
    return mqtt, dr.async_get(hass).async_get_or_create(
        config_entry_id=mqtt.entry_id, identifiers={("mqtt", f"bms_flux_{serial}")},
    )


async def test_preset_prefills_renamed_entities_but_owner_confirms_capacity(
    hass: HomeAssistant,
) -> None:
    mqtt, device = bms_device(hass, "SampleA")
    bms_device(hass, "OtherPack")
    devices = dr.async_get(hass)
    bridge = devices.async_get_or_create(
        config_entry_id=mqtt.entry_id, identifiers={("mqtt", "bms_flux_bridge")},
    )
    registry = er.async_get(hass)
    mapped: dict[str, Any] = {"link_good": "ok", "max_age_s": 60,
                              "current_sign": "charge_positive"}
    fields = {"reported_soc": "soc_entity", "voltage": "voltage_entity",
              "current": "current_entity", "max_cell_voltage": "max_cell_entity",
              "min_cell_voltage": "min_cell_entity", "link": "link_entity"}
    for name, field in fields.items():
        mapped[field] = registry.async_get_or_create(
            "sensor", "mqtt", f"bms_flux_SampleA_{name}", suggested_object_id=f"renamed_{name}",
            device_id=device.id, config_entry=mqtt,
        ).entity_id
    finding = registry.async_get_or_create(
        "binary_sensor", "mqtt", "bms_flux_SampleA_drift_full_charge",
        device_id=device.id, config_entry=mqtt,
    ).entity_id
    registry.async_get_or_create("binary_sensor", "mqtt", "bms_flux_SampleA_alarm",
                                 device_id=device.id, config_entry=mqtt)
    bus = registry.async_get_or_create("binary_sensor", "mqtt", "bms_flux_bus_problem",
                                       device_id=bridge.id, config_entry=mqtt).entity_id
    divergence = registry.async_get_or_create(
        "binary_sensor", "mqtt", "bms_flux_drift_divergence", device_id=bridge.id,
        config_entry=mqtt,
    ).entity_id
    mapped["problem_entities"] = [finding]
    entry = entry_for(hass, topology=native_topology())
    flow_id = (await hass.config_entries.options.async_init(entry.entry_id))["flow_id"]
    await choose(hass, flow_id, "pack_telemetry")
    result = await choose(hass, flow_id, "pack_preset")
    assert result["description_placeholders"] == {"packs": "`OtherPack`, `SampleA`"}
    configure = hass.config_entries.options.async_configure
    result = await configure(flow_id, {"bank_id": "bank", "packs": ["SampleA"]})
    # The serial never becomes the pack's id or display name (#968 batch review B).
    assert result["description_placeholders"] == {"pack": "`pack_1`"}
    schema = result["data_schema"]
    assert schema is not None
    suggested = {field.schema: field.description["suggested_value"]
                 for field in schema.schema if field.description}
    assert suggested == mapped
    result = await configure(flow_id, {**mapped, "capacity_ah": 110})
    schema = result["data_schema"]
    assert schema is not None
    suggested = {field.schema: field.description["suggested_value"]
                 for field in schema.schema if field.description}
    assert suggested == {"bus_problem_entity": bus, "problem_entities": [divergence]}
    assert (await configure(flow_id, suggested))["type"] is FlowResultType.CREATE_ENTRY
    bank = entry.options["pack_telemetry"]["banks"][0]
    assert bank == {"bank_id": "bank", **suggested,
                    "packs": [{**mapped, "id": "pack_1", "capacity_ah": 110}]}
    assert "SampleA" not in str(entry.options["pack_telemetry"])


async def test_preset_defaults_to_stable_pack_ids_not_the_serial(
    hass: HomeAssistant,
) -> None:
    """Batch review of #968 (B): preset ids run pack_1, pack_2… in the checklist's order."""
    bms_device(hass, "SerialZ")
    bms_device(hass, "SerialA")
    entry = entry_for(hass, topology=native_topology())
    flow_id = (await hass.config_entries.options.async_init(entry.entry_id))["flow_id"]
    await choose(hass, flow_id, "pack_telemetry")
    result = await choose(hass, flow_id, "pack_preset")
    assert result["description_placeholders"] == {"packs": "`SerialA`, `SerialZ`"}
    configure = hass.config_entries.options.async_configure
    # The selection order never decides the ids; the checklist's stable order does.
    result = await configure(flow_id, {"bank_id": "bank", "packs": ["SerialZ", "SerialA"]})
    assert result["description_placeholders"] == {"pack": "`pack_1`"}
    for index in (1, 2):
        assert result["step_id"] == "pack_item"
        result = await configure(flow_id, {
            "soc_entity": f"sensor.example_pack{index}_soc",
            "voltage_entity": f"sensor.example_pack{index}_voltage",
            "current_entity": f"sensor.example_pack{index}_current",
            "current_sign": "charge_positive",
            "capacity_ah": 100,
            "max_age_s": 300,
        })
    assert result["step_id"] == "pack_bank"
    result = await configure(flow_id, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    saved = entry.options["pack_telemetry"]["banks"][0]
    assert [pack["id"] for pack in saved["packs"]] == ["pack_1", "pack_2"]
    assert "SerialA" not in str(entry.options["pack_telemetry"])
    assert "SerialZ" not in str(entry.options["pack_telemetry"])


async def test_manual_pack_form_leaves_freshness_at_its_300_second_default(
    hass: HomeAssistant,
) -> None:
    """Batch review of #968 (D4): a hand-mapped pack starts at the 300 s freshness default."""
    entry = entry_for(hass, topology=native_topology())
    flow_id = (await hass.config_entries.options.async_init(entry.entry_id))["flow_id"]
    await choose(hass, flow_id, "pack_telemetry")
    await choose(hass, flow_id, "pack_manual")
    configure = hass.config_entries.options.async_configure
    result = await configure(flow_id, {"bank_id": "bank"})
    schema = result["data_schema"]
    assert schema is not None
    suggested = {field.schema: field.description["suggested_value"]
                 for field in schema.schema if field.description}
    assert suggested["max_age_s"] == 300
    # The owner leaves the limit as shown; the saved mapping keeps the 300 s default.
    pack = PACK.model_dump(mode="json", exclude_none=True)
    result = await configure(flow_id, {**pack, "max_age_s": 300})
    assert result["step_id"] == "pack_bank"
    result = await configure(flow_id, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    saved = entry.options["pack_telemetry"]["banks"][0]["packs"][0]
    assert saved["max_age_s"] == 300


async def test_pack_options_translations(hass: HomeAssistant) -> None:
    translations = await async_get_translations(hass, "en", "options", integrations={DOMAIN})
    for path in ("step.init.menu_options.pack_telemetry", "step.pack_preset.data.bank_id",
                 "step.pack_item.data.capacity_ah", "step.pack_bank.data.problem_entities",
                 "error.invalid_pack_mapping", "step.pack_clear.description"):
        assert translations[f"component.{DOMAIN}.options.{path}"]


async def test_save_refused_when_policy_cap_leaves_no_legal_freshness_limit(
    hass: HomeAssistant,
) -> None:
    """A policy under 10 s would cap the limit below the model's minimum: refuse, change nothing."""
    entry = entry_for(hass, topology=native_topology(), topology_revision=7,
                      soc_max_report_age_minutes=0.1)
    flow_id = (await hass.config_entries.options.async_init(entry.entry_id))["flow_id"]
    await choose(hass, flow_id, "pack_telemetry")
    await choose(hass, flow_id, "pack_manual")
    configure = hass.config_entries.options.async_configure
    await configure(flow_id, {"bank_id": "bank"})
    await configure(flow_id, {**PACK.model_dump(mode="json", exclude_none=True), "max_age_s": 60})
    result = await configure(flow_id, {})
    assert result["errors"] == {"base": "invalid_pack_mapping"}
    assert "pack_telemetry" not in entry.options
