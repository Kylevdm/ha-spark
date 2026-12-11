"""Device-driver core (Phase 7)."""
from __future__ import annotations

from typing import TYPE_CHECKING, cast

from ha_spark.devices.base import Capability, Device
from ha_spark.devices.execution import ExecutionContext

# Import driver modules so their @register side effects run.
from ha_spark.devices.inverters import alphaess as _alphaess  # noqa: F401
from ha_spark.devices.inverters import solis as _solis  # noqa: F401
from ha_spark.devices.registry import lookup

if TYPE_CHECKING:
    from ha_spark.config import DeviceConfig, Settings
    from ha_spark.ha.rest import HomeAssistantRest

__all__ = [
    "Capability", "Device",
    "capabilities_for", "get_device", "inverter_device",
]


def get_device(
    config: DeviceConfig, settings: Settings, rest: HomeAssistantRest,
    *, execution: ExecutionContext | None = None,
) -> Device:
    if execution is None:
        return cast(Device, lookup(config.driver)(config, settings, rest))
    return cast(Device, lookup(config.driver)(config, settings, rest, execution=execution))


def capabilities_for(config: DeviceConfig) -> frozenset[Capability]:
    """The registered class's capabilities for ``config``, with no REST client.

    Class-level, not instance-level, because some callers need the answer
    before the device is built: the fallback path saves the authority store
    before the fallback write is requested (#422). An unknown driver has no
    capabilities.
    """
    try:
        driver = lookup(config.driver)
    except ValueError:
        return frozenset()
    capabilities = getattr(driver, "capabilities", None)
    if not isinstance(capabilities, frozenset):
        return frozenset()
    return cast(frozenset[Capability], capabilities)


def inverter_device(
    settings: Settings, rest: HomeAssistantRest, *, execution: ExecutionContext | None = None,
) -> Device:
    config = next(d for d in settings.devices if d.type == "inverter")
    if execution is None:
        return get_device(config, settings, rest)
    return get_device(config, settings, rest, execution=execution)
