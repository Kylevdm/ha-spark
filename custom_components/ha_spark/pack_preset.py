"""Discover bms-flux packs by MQTT identity, never by the entity's display name."""

import re
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .pack_options import PackTelemetry

_PREFIX = "bms_flux_"
_PACK_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def unmapped_packs(hass: HomeAssistant, mapping: PackTelemetry | None) -> list[str]:
    """The preset checklist excludes packs already mapped and the bridge device.

    A pack is mapped when its own SoC entity is mapped: pack ids never carry the serial.
    """
    mapped = {p.soc_entity for b in mapping.banks for p in b.packs} if mapping else set()
    entities = er.async_get(hass)
    registry = dr.async_get(hass)
    return sorted({
        serial for entry in hass.config_entries.async_entries("mqtt")
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
        for domain, identifier in device.identifiers
        if domain == "mqtt" and identifier.startswith(_PREFIX)
        and (serial := identifier.removeprefix(_PREFIX)) != "bridge"
        and _PACK_ID.fullmatch(serial)
        and entities.async_get_entity_id(
            "sensor", "mqtt", f"{_PREFIX}{serial}_reported_soc") not in mapped
    })


def free_pack_ids(mapping: PackTelemetry | None, count: int) -> list[str]:
    """The first `count` ids `pack_1`, `pack_2`, ... that no mapped pack uses."""
    used = {p.id for b in mapping.banks for p in b.packs} if mapping else set()
    ids: list[str] = []
    index = 1
    while len(ids) < count:
        if (candidate := f"pack_{index}") not in used:
            ids.append(candidate)
        index += 1
    return ids


def checklist(packs: list[str]) -> dict[str, str]:
    return {"packs": ", ".join(f"`{pack}`" for pack in packs)}


def pack_suggestions(hass: HomeAssistant, serial: str, pack_id: str) -> dict[str, Any]:
    """One pack's suggested mapping. The serial only finds entities; it is never the id."""
    registry = er.async_get(hass)
    prefix = f"{_PREFIX}{serial}_"
    suggested: dict[str, Any] = {"id": pack_id, "max_age_s": 60, "current_sign": "charge_positive"}
    for field, name in (
        ("soc_entity", "reported_soc"), ("voltage_entity", "voltage"),
        ("current_entity", "current"), ("max_cell_entity", "max_cell_voltage"),
        ("min_cell_entity", "min_cell_voltage"), ("link_entity", "link"),
    ):
        if entity := registry.async_get_entity_id("sensor", "mqtt", prefix + name):
            suggested[field] = entity
    if "link_entity" in suggested:
        suggested["link_good"] = "ok"
    findings = [entity for name in ("drift_rested_ocv", "drift_full_charge")
                if (entity := registry.async_get_entity_id("binary_sensor", "mqtt", prefix + name))]
    if findings:
        suggested["problem_entities"] = findings
    return suggested


def bank_suggestions(hass: HomeAssistant) -> dict[str, Any]:
    registry = er.async_get(hass)
    suggested: dict[str, Any] = {}
    if bus := registry.async_get_entity_id("binary_sensor", "mqtt", "bms_flux_bus_problem"):
        suggested["bus_problem_entity"] = bus
    if finding := registry.async_get_entity_id(
        "binary_sensor", "mqtt", "bms_flux_drift_divergence",
    ):
        suggested["problem_entities"] = [finding]
    return suggested
