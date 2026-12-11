"""Declared capabilities describe the surfaces implemented by each inverter."""

from ha_spark.devices.base import Capability
from ha_spark.devices.inverters.alphaess import AlphaESSDevice
from ha_spark.devices.inverters.solis import SolisDevice


def test_solis_capabilities() -> None:
    assert SolisDevice.capabilities == {
        Capability.CHARGE_WINDOW,
        Capability.CHARGE_RATE,
        Capability.STOP_DISCHARGE,
        Capability.FALLBACK_SCHEDULE,
        Capability.EXPORT_WINDOW,
        Capability.CLOCK_SYNC,
    }


def test_alphaess_capabilities() -> None:
    assert AlphaESSDevice.capabilities == {Capability.CHARGE_WINDOW}
