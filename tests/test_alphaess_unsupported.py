"""Protocol conformance and side-effect-free AlphaESS safety nets (#932)."""

from datetime import UTC, datetime
from typing import Literal, get_args

import pytest

from ha_spark.config import Settings
from ha_spark.devices.base import Capability, ClockSyncOutcome, Device
from ha_spark.devices.execution import ExecutionContext
from ha_spark.devices.inverters import solis
from ha_spark.devices.inverters.alphaess import AlphaESSDevice
from ha_spark.devices.inverters.solis import SolisDevice
from ha_spark.devices.outcomes import ActionLine, ActionOutcome, is_verified
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus


class _ForbiddenAccess:
    def __getattribute__(self, name: str) -> object:
        pytest.fail(f"Unexpected side-effect dependency access: {name}")


@pytest.mark.parametrize(("kind", "driver"), [("alphaess", AlphaESSDevice), ("solis", SolisDevice)])
def test_driver_implements_device(
    kind: Literal["alphaess", "solis"], driver: type[AlphaESSDevice] | type[SolisDevice],
) -> None:
    settings = Settings(inverter=kind)
    device = driver(settings.devices[0], settings, _ForbiddenAccess(), execution=ExecutionContext())

    assert isinstance(device, Device)
    for name in (
        "apply_fallback", "release_holds", "cancel_export", "write_fallback", "sync_clock",
    ):
        assert callable(getattr(Device, name))
        assert callable(getattr(driver, name))


def test_clock_sync_outcome_keeps_its_values() -> None:
    assert solis.ClockSyncOutcome is ClockSyncOutcome
    assert set(get_args(ClockSyncOutcome)) == {"synced", "failed", "not_written"}


@pytest.mark.parametrize(("name", "capability"), [
    ("apply_fallback", Capability.FALLBACK_SCHEDULE),
    ("release_holds", Capability.STOP_DISCHARGE),
    ("cancel_export", Capability.EXPORT_WINDOW),
    ("write_fallback", Capability.FALLBACK_SCHEDULE),
    ("sync_clock", Capability.CLOCK_SYNC),
])
async def test_alphaess_safety_net_does_not_touch_hardware(
    monkeypatch: pytest.MonkeyPatch, name: str, capability: Capability,
) -> None:
    settings = Settings(inverter="alphaess")
    forbidden = _ForbiddenAccess()
    device = AlphaESSDevice(
        settings.devices[0], settings, forbidden, execution=ExecutionContext(),
    )
    monkeypatch.setattr(device, "_coordinator", forbidden)
    monkeypatch.setattr(device, "_execution", forbidden)

    method = getattr(device, name)
    assert not hasattr(method, "ownership")  # no @device_action
    if name == "apply_fallback":
        soc = SocMeasurement(SocStatus.READ_FAILED, datetime(2026, 1, 1, tzinfo=UTC))
        lines = await method(soc=soc)
    elif name == "sync_clock":
        status, lines = await method()
        assert status == "not_written"
    else:
        lines = await method()

    assert isinstance(lines, list)
    (line,) = lines
    assert isinstance(line, ActionLine)
    assert line.outcome is ActionOutcome.UNSUPPORTED
    assert line == f"[SKIP] {name.replace('_', ' ')}: AlphaESS has no {capability} capability"
    assert not is_verified(line)
