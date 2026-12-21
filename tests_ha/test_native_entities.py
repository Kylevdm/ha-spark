"""Native readings, entity metadata and polling against only the in-memory device."""

from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.ha_spark.const import DOMAIN
from custom_components.ha_spark.native_entities import BankSoC, NativeSensor
from custom_components.ha_spark.solis_frames import POINTS, SOC_SETTLE_FRAMES
from custom_components.ha_spark.solis_transport import ReadResult
from tests_ha.fake_solis import FakeSolisDevice
from tests_ha.test_native_device import native_entry


@pytest.fixture
def hass_storage() -> dict[str, Any]:
    return {}


@pytest.fixture
def hass_config_dir(tmp_path: Path) -> str:
    return str(tmp_path)


def settled(native: Any) -> None:
    """Skip the #765 SoC settle window on each inverter's current connection."""
    for inverter in native.inverters.values():
        native.battery_frames[inverter.id] = (
            native.transport(inverter).connection_epoch, SOC_SETTLE_FRAMES)


async def ticks(hass: HomeAssistant, freezer: FrozenDateTimeFactory, count: int) -> None:
    for _ in range(count):
        freezer.tick(timedelta(seconds=1))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()


async def test_native_energy_metadata_pacing_and_failure_isolation(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
    native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
) -> None:
    native_transport.set_read_frames()
    native_transport.set_input(33169, [1, 2])
    native_transport.set_input(33139, [73])
    entry = await native_entry(hass, aioclient_mock)
    settled(entry.runtime_data.native)
    native = entry.runtime_data.native
    inverter = native.inverters["inv1"]
    prefix = f"{native.gateway_id(inverter)}_1"
    registry = er.async_get(hass)

    def state(key: str) -> Any:
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{prefix}_{key}")
        assert entity_id is not None
        result = hass.states.get(entity_id)
        assert result is not None
        return result

    before = len(native_transport.traffic)
    assert before == 10  # First poll is timer-driven, not part of setup/probing.
    await ticks(hass, freezer, 9)
    assert len(native_transport.traffic) == before + 9
    energy = state("input_33169")
    assert energy.state == "65538.0"
    assert energy.attributes["unit_of_measurement"] == "kWh"
    assert energy.attributes["device_class"] == "energy"
    assert energy.attributes["state_class"] == "total_increasing"
    assert state("input_33139").state == "73.0"
    assert BankSoC(entry.runtime_data, inverter.bank_id).native_value == 73
    assert not BankSoC(entry.runtime_data, "absent").available
    assert native.readings["inv1"]["input_33132"].read_at <= dt_util.utcnow()
    # A failed battery frame must not invalidate lifetime energy from another frame.
    native_transport.input.pop(33139)
    await ticks(hass, freezer, 10)
    assert state("input_33139").state == "unavailable"
    assert state("input_33169").state == "65538.0"
    native_transport.connected = False
    native.recheck()
    await hass.async_block_till_done()
    assert state("input_33169").state == "unavailable"
    assert all(t.op == "read" for t in native_transport.traffic)
    assert all(t.address != 33000 for t in native_transport.traffic[before:])
    assert await hass.config_entries.async_unload(entry.entry_id)
    count = len(native_transport.traffic)
    await ticks(hass, freezer, 3)
    assert len(native_transport.traffic) == count


async def test_lifetime_totals_reject_zero_and_backward_frames(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
    native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
) -> None:
    addresses = (33029, 33126, 33161, 33165, 33169, 33173, 33177, 33186, 33188)
    assert {point.address for point in POINTS if point.lifetime} == set(addresses)
    points = {point.address: point for point in POINTS}
    native_transport.set_read_frames()
    entry = await native_entry(hass, aioclient_mock)
    coordinator = entry.runtime_data
    native = coordinator.native
    inverter = native.inverters["inv1"]
    totals = [NativeSensor(coordinator, inverter, points[address]) for address in addresses]
    period_sensors = [NativeSensor(coordinator, inverter, points[a]) for a in (33031, 33171)]
    good_values = [28_000 + i * 100 for i in range(len(totals))]
    zeros = [0] * len(totals)

    async def poll_totals(values: list[int], period_word: int, *, accepted: bool) -> None:
        for sensor, value in zip(totals, values, strict=True):
            point = sensor.point
            raw = round(value / point.scale)
            native_transport.set_input(point.address, [raw >> 16, raw & 0xFFFF])
        for sensor in period_sensors:
            point = sensor.point
            native_transport.set_input(point.address, [0] * (point.count - 1) + [period_word])
        # Make every frame due, then poll each once at the normal one-second pace.
        freezer.tick(timedelta(seconds=30))
        await ticks(hass, freezer, 9)
        for sensor, value in zip(totals, values, strict=True):
            assert native.reading(inverter, sensor.point.frame.key) is not None
            assert sensor.available == accepted, sensor.point.name
            assert sensor.native_value == (value if accepted else None), sensor.point.name
        for sensor in period_sensors:
            assert sensor.available
            assert sensor.native_value == period_word * sensor.point.scale

    # A zero first reading is unknown even without a floor.
    await poll_totals(zeros, 0, accepted=False)
    await poll_totals(good_values, 10, accepted=True)
    native_transport.connection_epoch += 1
    for sensor in totals:
        assert not sensor.available
        assert sensor.native_value is None
    # Zero words on the new connection are still valid for period resets.
    await poll_totals(zeros, 0, accepted=False)
    # A rejected zero keeps the floor: a backwards reading right after it stays unavailable.
    await poll_totals([value - 1 for value in good_values], 0, accepted=False)
    await poll_totals(good_values, 0, accepted=True)  # The next good frame can equal the floor.
    native_transport.connection_epoch += 1  # A reconnect must not erase the floor.
    await poll_totals([value - 1 for value in good_values], 0, accepted=False)
    await poll_totals([value + 1 for value in good_values], 0, accepted=True)
    await poll_totals(good_values, 0, accepted=False)


async def test_lifetime_total_recovers_after_implausibly_high_frame(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
    native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
) -> None:
    native_transport.set_read_frames()
    entry = await native_entry(hass, aioclient_mock)
    coordinator = entry.runtime_data
    point = next(p for p in POINTS if p.address == 33169)
    sensor = NativeSensor(coordinator, coordinator.native.inverters["inv1"], point)

    async def poll(words: list[int]) -> None:
        native_transport.set_input(point.address, words)
        freezer.tick(timedelta(seconds=30))
        await ticks(hass, freezer, 9)

    await poll([0, 28_000])
    assert sensor.available
    assert sensor.native_value == 28_000
    await poll([0xFFFF, 0xFFFF])
    assert not sensor.available
    assert sensor.native_value is None
    await poll([0, 28_001])
    assert sensor.available
    assert sensor.native_value == 28_001


async def test_lifetime_total_requires_a_new_frame_after_a_long_gap(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
    native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
) -> None:
    native_transport.set_read_frames()
    native_transport.set_input(33169, [0, 28_000])
    entry = await native_entry(hass, aioclient_mock)
    coordinator = entry.runtime_data
    point = next(p for p in POINTS if p.address == 33169)
    sensor = NativeSensor(coordinator, coordinator.native.inverters["inv1"], point)
    await ticks(hass, freezer, 9)
    assert sensor.native_value == 28_000

    # Re-reading the accepted frame must not restart the elapsed-time allowance.
    freezer.tick(timedelta(minutes=30))
    assert sensor.native_value == 28_000
    native_transport.set_input(point.address, [0, 28_101])
    await ticks(hass, freezer, 9)
    assert not sensor.available

    # Waiting cannot make the rejected frame available, but a new frame can now
    # report the same increase. The rejection must not have restarted the clock.
    freezer.tick(timedelta(minutes=30))
    assert sensor.native_value is None
    await ticks(hass, freezer, 9)
    assert sensor.available
    assert sensor.native_value == 28_101


async def test_enabled_previous_period_sensor_has_no_state_class(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
    native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
) -> None:
    native_transport.set_read_frames()
    entry = await native_entry(hass, aioclient_mock)
    native = entry.runtime_data.native
    prefix = f"{native.gateway_id(native.inverters['inv1'])}_1"
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{prefix}_input_33172")
    assert entity_id is not None
    registered = registry.async_get(entity_id)
    assert registered is not None
    assert registered.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(entity_id) is None
    registry.async_update_entity(entity_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await ticks(hass, freezer, 9)
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state not in ("unknown", "unavailable")
    assert state.attributes["unit_of_measurement"] == "kWh"
    assert state.attributes["device_class"] == "energy"
    assert "state_class" not in state.attributes


async def test_probe_lock_blocks_poll_reads(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
    native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
) -> None:
    entry = await native_entry(hass, aioclient_mock)
    native = entry.runtime_data.native
    before = len(native_transport.traffic)
    async with native.lock:
        await ticks(hass, freezer, 2)
        assert len(native_transport.traffic) == before
    await ticks(hass, freezer, 1)
    assert len(native_transport.traffic) == before + 1
    assert native_transport.traffic[-1].address == 33132
    assert all(t.op == "read" for t in native_transport.traffic)


async def test_register_ids_defaults_translations_and_bank_ambiguity(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
    native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
) -> None:
    native_transport.set_read_frames()
    native_transport.set_input(33139, [73])
    entry = await native_entry(hass, aioclient_mock, two_units=True)
    native = entry.runtime_data.native
    inverter = native.inverters["inv1"]
    gateway = native.gateway_id(inverter)
    registry = er.async_get(hass)
    translations = await async_get_translations(hass, "en", "entity", [DOMAIN])
    primary = {
        "input_33029", "input_33161", "input_33165", "input_33169", "input_33173",
        "input_33177", "input_33057", "input_33130", "input_33133", "input_33135",
        "input_33139", "input_33149_signed", "input_33151", "input_33132_b5",
        "input_33022", "holding_43073_b4", "holding_43074",
    }
    assert {p.key for p in POINTS if p.primary} == primary
    for point in POINTS:
        platform = "binary_sensor" if point.kind.startswith("bit") else "sensor"
        uid = f"{gateway}_1_{point.key}"
        entity_id = registry.async_get_entity_id(platform, DOMAIN, uid)
        assert entity_id is not None
        registered = registry.async_get(entity_id)
        assert registered is not None
        assert (registered.disabled_by is None) == (point.key in primary)
        if point.key not in primary or point.kind == "clock":
            assert registered.entity_category == "diagnostic"
        key = "native_register" if point.name.startswith("Register ") else point.key
        assert translations[f"component.{DOMAIN}.entity.{platform}.{key}.name"]
        assert "gateway.invalid" not in uid and "inv1" not in uid
    for reserved in (43151, 43152, *range(33181, 33186)):
        assert all(p.address != reserved for p in POINTS)
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, f"{gateway}_1"), entry.entry_id)
    assert device is not None
    assert device.model == "0026/2031"
    assert device.serial_number is None
    gateway_device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, gateway), entry.entry_id)
    assert gateway_device is not None and device.via_device_id == gateway_device.id
    await ticks(hass, freezer, 18)
    assert not BankSoC(entry.runtime_data, inverter.bank_id).available
    # A reload starts with no cached frames, even if the old readings were good.
    assert native.readings["inv1"]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not entry.runtime_data.native.readings["inv1"]
    assert all(t.op == "read" for t in native_transport.traffic)


@pytest.mark.parametrize("words", [(0,), (0,) * 22, (True,) * 21, (-1,) * 21])
async def test_invalid_frame_never_becomes_a_reading(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
    native_transport: FakeSolisDevice, monkeypatch: pytest.MonkeyPatch,
    words: tuple[int, ...],
) -> None:
    entry = await native_entry(hass, aioclient_mock)
    native = entry.runtime_data.native
    original = native_transport.read_input

    async def invalid(address: int, count: int, *, device_id: int = 1) -> ReadResult:
        if address == 33132:
            return ReadResult(registers=words)
        return await original(address, count, device_id=device_id)

    monkeypatch.setattr(native_transport, "read_input", invalid)
    await native.async_poll(dt_util.utcnow())
    assert native.readings["inv1"]["input_33132"].registers is None
    assert not BankSoC(entry.runtime_data, "bank").available


async def test_unload_cancels_an_inflight_poll_before_closing(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
    native_transport: FakeSolisDevice, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    entry = await native_entry(hass, aioclient_mock)
    native = entry.runtime_data.native
    started = asyncio.Event()
    gate = asyncio.Event()
    original = native_transport.read_input

    async def blocked(address: int, count: int, *, device_id: int = 1) -> ReadResult:
        started.set()
        await gate.wait()
        return await original(address, count, device_id=device_id)

    monkeypatch.setattr(native_transport, "read_input", blocked)
    task = hass.async_create_task(native.async_poll(dt_util.utcnow()))
    await started.wait()
    before = len(native_transport.traffic)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert task.cancelled()
    gate.set()
    await native.async_poll(dt_util.utcnow() + timedelta(seconds=1))
    assert len(native_transport.traffic) == before


async def test_readings_from_before_a_reconnect_are_not_shown(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
    native_transport: FakeSolisDevice, freezer: FrozenDateTimeFactory,
) -> None:
    native_transport.set_read_frames()
    native_transport.set_input(33139, [73])
    entry = await native_entry(hass, aioclient_mock)
    settled(entry.runtime_data.native)
    native = entry.runtime_data.native
    inverter = native.inverters["inv1"]
    await native.async_poll(dt_util.utcnow())
    assert native.reading(inverter, "input_33132") is not None
    assert BankSoC(entry.runtime_data, inverter.bank_id).native_value == 73
    native_transport.connection_epoch = 1
    assert native.reading(inverter, "input_33132") is None
    assert BankSoC(entry.runtime_data, inverter.bank_id).native_value is None


async def test_unloading_stops_polling_before_close(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
    native_transport: FakeSolisDevice,
) -> None:
    entry = await native_entry(hass, aioclient_mock)
    native = entry.runtime_data.native
    before = len(native_transport.traffic)
    entry.runtime_data.async_stop()
    assert not native.closed
    await native.async_poll(dt_util.utcnow())
    assert len(native_transport.traffic) == before
    assert await hass.config_entries.async_unload(entry.entry_id)


class _DataclassDeviceInfo(dict[str, Any]):
    """HA 2026.11's DeviceInfo is a mapping without copy(); keep the entities working."""

    def copy(self) -> Any:
        raise AttributeError("'DeviceInfo' object has no attribute 'copy'")


async def test_inverter_device_info_without_dict_copy(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
    native_transport: FakeSolisDevice, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.ha_spark.native_entities.DeviceInfo",
                        _DataclassDeviceInfo)
    native_transport.set_read_frames()
    entry = await native_entry(hass, aioclient_mock)
    native = entry.runtime_data.native
    gateway = native.gateway_id(native.inverters["inv1"])
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, f"{gateway}_1"), entry.entry_id)
    assert device is not None and device.name == "Solis inverter"
    assert er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{gateway}_1_input_33151")


class _KeywordOnlyDeviceInfo(dict[str, Any]):
    """HA 2026.12 deprecates dict-style DeviceInfo use (#966): fail on any item assignment."""

    def __setitem__(self, key: str, value: Any) -> None:
        raise AssertionError(f"DeviceInfo item assignment: {key}")


async def test_device_info_is_built_with_keywords_only(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
    native_transport: FakeSolisDevice, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for module in ("native_entities", "native_gateway"):
        monkeypatch.setattr(f"custom_components.ha_spark.{module}.DeviceInfo",
                            _KeywordOnlyDeviceInfo)
    native_transport.set_read_frames()
    entry = await native_entry(hass, aioclient_mock)
    native = entry.runtime_data.native
    inverter = native.inverters["inv1"]
    gateway = native.gateway_id(inverter)
    registry = dr.async_get(hass)
    site = registry.async_get_device_by_identifier(
        (DOMAIN, entry.data["site_id"]), entry.entry_id)
    gateway_device = registry.async_get_device_by_identifier((DOMAIN, gateway), entry.entry_id)
    device = registry.async_get_device_by_identifier((DOMAIN, f"{gateway}_1"), entry.entry_id)
    bank_key = str(uuid5(NAMESPACE_URL, f"{entry.entry_id}:bank:{inverter.bank_id}"))
    bank = registry.async_get_device_by_identifier((DOMAIN, bank_key), entry.entry_id)
    assert site is not None and gateway_device is not None
    assert device is not None and bank is not None
    assert (device.name, device.manufacturer, device.model) == (
        "Solis inverter", "Solis", "0026/2031")
    assert device.via_device_id == gateway_device.id
    assert gateway_device.name == "Solis gateway" and gateway_device.via_device_id == site.id
    assert bank.name == "Battery bank" and bank.via_device_id == site.id
