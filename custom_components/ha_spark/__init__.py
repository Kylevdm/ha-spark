"""ha-spark companion integration.

One config entry per site (ADR-0011), paired through Supervisor discovery. The
heartbeat coordinator loads even with the add-on down and exposes site connectivity.
New discovery reloads the entry, fencing off the old session's in-flight replies.
Authority and ownership storage load read-only; confirmed ownership selects the entity source.
Authority loads before native startup reconciliation; legacy sites retain their mirror.
The optional Solcast service device is registered only while its key is configured.
A configured topology starts an independent supply guard. Native protection
reconciles durable holds independently of add-on liveness.
"""

import logging
from datetime import datetime, timedelta
from typing import TypeAlias
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .cell_loop import clear_cell_issues
from .cell_store import CellStore
from .const import DOMAIN
from .coordinator import SparkCoordinator
from .dispatch_refresh import DispatchRefresh
from .entity import async_clear_unregistered_state
from .guard_loop import SupplyGuardLoop
from .owner_services import async_handover, async_register
from .pack_health import clear_pack_issues
from .solcast_coordinator import SolcastCoordinator
from .topology import Topology, validate_topology

SparkConfigEntry: TypeAlias = ConfigEntry[SparkCoordinator]
PLATFORMS = [
    Platform.BINARY_SENSOR, Platform.SENSOR, Platform.NUMBER, Platform.TIME, Platform.SELECT,
]
_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: SparkConfigEntry) -> bool:
    """Load connectivity even when the first heartbeat cannot count."""
    integration = await async_get_integration(hass, DOMAIN)
    assert integration.version is not None
    coordinator = SparkCoordinator(hass, entry, integration.version)
    entry.runtime_data = coordinator
    coordinator.holds.evidence.check_options()
    hass.data.setdefault(f"{DOMAIN}.unloaded_authority", {}).pop(entry.entry_id, None)
    await coordinator.authority.async_load()
    await coordinator.ownership.async_load()
    # A hold whose event started while HA was down owes its abort before any prune.
    await coordinator.async_abort_held_exports(dt_util.utcnow())
    # A claim edited while the entry was unloaded still ends the affected bound.
    await coordinator.async_drop_stale_bounds()
    async_register(hass)
    await coordinator.native.async_start()
    coordinator.clock.cleanup_repairs()
    now = dt_util.utcnow()
    coordinator.packs.observe(now)
    coordinator.pack_health.check(now)
    dispatch_refresh = DispatchRefresh(coordinator)

    async def native_tick(now: datetime) -> None:
        coordinator.holds.evidence.check_options()
        coordinator.holds.evidence.check_health(now)
        dispatch_refresh.async_tick(now)
        await coordinator.native.async_check_connections()
        # Any identity change seen by a probe ends that inverter's bound.
        await coordinator.async_drop_stale_bounds(now=now)
        coordinator.soc.observe(now)
        coordinator.packs.observe(now)
        coordinator.pack_health.check(now)
        if coordinator.control.startup_complete:
            await coordinator.holds.async_reconcile(now)
            await coordinator.fallback.async_evaluate(now)
            await coordinator.async_retry_export_records(now)
            await coordinator.writes.async_retry_dated(now)
        await coordinator.writes.async_check_export_repairs(now)
        await coordinator.clock.async_tick(now)
        coordinator.async_update_listeners()

    entry.async_on_unload(async_track_time_interval(
        hass, coordinator.interval_tick(native_tick, "ha-spark native tick"),
        timedelta(seconds=30)))

    async def native_poll(now: datetime) -> None:
        await coordinator.native.async_poll(now)

    entry.async_on_unload(async_track_time_interval(hass, native_poll, timedelta(seconds=1)))

    async def authority_tick(now: datetime) -> None:
        zone = coordinator.control.household_zone() or ZoneInfo("UTC")
        await coordinator.control.async_expire(now=now, zone=zone)
        await coordinator.async_abort_held_exports(now)
        await coordinator.async_expire_supervisions(now)
        await coordinator.control.async_retry()

    entry.async_on_unload(async_track_time_interval(
        hass, coordinator.interval_tick(authority_tick, "ha-spark authority tick"),
        timedelta(seconds=30)))
    zone = coordinator.control.household_zone() or ZoneInfo("UTC")
    await coordinator.control.async_start(now=dt_util.utcnow(), zone=zone)
    if "topology_revision" in entry.options:
        topology = validate_topology(entry.options.get("topology"))
        if isinstance(topology, Topology):
            coordinator.guard = SupplyGuardLoop(hass, entry, coordinator, topology)
    if entry.data.get("solcast_api_key"):
        coordinator.solcast = SolcastCoordinator(hass, entry)

    for key in ("soc_now", "soc_integrity", "v2l_power_w", "predictions"):
        async_clear_unregistered_state(hass, f"sensor.ha_spark_{key}")
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    registry = dr.async_get(hass)
    site_id = entry.data["site_id"]
    identifier = (DOMAIN, f"{site_id}_solcast")
    if entry.data.get("solcast_api_key"):
        site = registry.async_get_device_by_identifier((DOMAIN, site_id), entry.entry_id)
        registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={identifier}, name="Solcast",
            entry_type=dr.DeviceEntryType.SERVICE, via_device_id=site.id if site else None,
        )
    elif device := registry.async_get_device_by_identifier(identifier, entry.entry_id):
        registry.async_update_device(device.id, remove_config_entry_id=entry.entry_id)
    # The first poll runs after setup: a hung add-on must not hold setup open.
    entry.async_create_task(hass, coordinator.async_refresh(), "ha-spark first heartbeat")

    async def start_solcast() -> None:
        try:
            if coordinator.solcast is not None:
                await coordinator.solcast.async_start()
            else:
                await Store[dict[str, object]](
                    hass, 1, f"{DOMAIN}.solcast_cache.{entry.entry_id}", atomic_writes=True,
                ).async_remove()
        except Exception:
            _LOGGER.warning("Solcast startup failed")

    entry.async_create_background_task(hass, start_solcast(), "Solcast startup")
    if (guard := coordinator.guard) is not None:
        async def start_guard() -> None:
            # Every charge write waits for the guard, so the cell stops are known first.
            try:
                await coordinator.cells.async_start()
            except Exception:  # noqa: BLE001 - its banks stay limited; the guard must still run
                _LOGGER.warning("Cell safety startup failed")
            await guard.async_start()

        entry.async_create_background_task(hass, start_guard(), "Supply guard startup")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SparkConfigEntry) -> bool:
    """End this session before a new discovery loads new connection data.

    Its interval ticks end first, while the session is still whole. Decided
    trips save their stop latch before the stores close, and the stores close
    before shutdown flips connectivity: nothing persists from stale memory.
    """
    await entry.runtime_data.async_stop_ticks()
    if entry.disabled_by is not None:
        await async_handover(hass, entry)
    entry.runtime_data.async_stop()
    await entry.runtime_data.cells.async_stop()
    if entry.runtime_data.guard is not None:
        await entry.runtime_data.guard.async_stop()
    await entry.runtime_data.tripwire.async_drain()
    if entry.runtime_data.solcast is not None:
        await entry.runtime_data.solcast.async_shutdown()
    if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.async_shutdown()
        # HA deletes runtime_data before invoking async_remove_entry. Retain the
        # writer seam for that one handover attempt; a reload replaces it above.
        hass.data.setdefault(f"{DOMAIN}.unloaded_authority", {})[entry.entry_id] = (
            entry.runtime_data.control
        )
        return True
    return False


async def async_remove_entry(hass: HomeAssistant, entry: SparkConfigEntry) -> None:
    """Removal can follow unloading; reload durable authority for that case."""
    clear_pack_issues(hass, entry.entry_id, set())
    clear_cell_issues(hass, entry.entry_id)
    try:
        await CellStore(hass, entry.entry_id).async_remove()
    except Exception:  # noqa: BLE001 - the Observe handover below must still run
        _LOGGER.warning("Cell safety record could not be deleted")
    control = hass.data.setdefault(f"{DOMAIN}.unloaded_authority", {}).pop(entry.entry_id, None)
    if control is None:
        coordinator = SparkCoordinator(hass, entry, "unknown")
        await coordinator.authority.async_load()
        control = coordinator.control
        await async_handover(hass, entry, control)
        return
    # The unloaded session closed its store. Removal is its one further write:
    # its ticks are gone and no later session can load this entry.
    control.store.reopen()
    try:
        await async_handover(hass, entry, control)
    finally:
        await control.store.async_close()
