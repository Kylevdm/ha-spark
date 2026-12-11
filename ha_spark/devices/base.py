"""Device-driver core: capabilities and the device protocol."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from enum import StrEnum
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from ha_spark.devices.outcomes import ActionLine

if TYPE_CHECKING:  # avoid import cycles with the drivers
    from ha_spark.devices.inverters.alphaess import AlphaESSDevice
    from ha_spark.devices.inverters.solis import SolisDevice
    from ha_spark.energy.models import ChargeIntent
    from ha_spark.energy.soc_integrity import SocMeasurement

ClockSyncOutcome = Literal["synced", "failed", "not_written"]


def fmt_hhmm(t: time) -> str:
    return f"{t.hour:02d}:{t.minute:02d}"


class Capability(StrEnum):
    CHARGE_WINDOW = "charge_window"   # write window + target SOC (floor)
    CHARGE_RATE = "charge_rate"       # settable live charge power (W) — rate tier
    STOP_DISCHARGE = "stop_discharge" # hold during a dispatch and release in a handover
    FALLBACK_SCHEDULE = "fallback_schedule"
    EXPORT_WINDOW = "export_window"
    CLOCK_SYNC = "clock_sync"


@dataclass(frozen=True)
class HoldContract:
    """Model-qualified hold semantics; evidence policy is implemented by later tickets."""

    hold: str
    release: str
    read_back: str
    evidence_freshness: str


@dataclass(frozen=True)
class HoldValidation:
    identity: dict[str, int | None]
    identity_source: str
    contract: HoldContract | None
    reason: str

    @property
    def validated(self) -> bool:
        return self.contract is not None


@runtime_checkable
class Device(Protocol):
    """Realizes a ChargeIntent; returns string-compatible, typed action verdicts.

    Human prefixes are presentation only. Callers use each line's outcome for
    verification, never infer hardware success from its text.

    ``apply`` is the plan seam: driven by a plan diff, on the half-hourly replan
    cadence. ``reconcile_holds`` is the *clock* seam (#143): a cheap read-first
    pass every caller makes before it applies, and the daemon repeats every
    minute, because whether a dispatch hold is active right now is a function of
    the clock and cannot wait for a plan field to change. ``write_safe_state``
    is written once when ha-spark stops steering (#143 §5): past every known
    hold end with no trusted picture, or on a clean shutdown;
    ``write_safe_window`` is its charge window alone, for a shutdown that keeps
    a hold (#426). Inverters with no hold surface answer all three with an
    empty list.

    Callers check ``capabilities`` before invoking ``apply_fallback``,
    ``release_holds``, ``cancel_export``, ``write_fallback`` or ``sync_clock``.
    Capability describes support, not write authority.
    """

    capabilities: frozenset[Capability]

    async def hold_validation(self) -> HoldValidation: ...
    async def resident_diagnostic(self) -> dict[str, object]: ...
    async def apply(self, intent: ChargeIntent) -> list[ActionLine]: ...
    async def reconcile_holds(self, intent: ChargeIntent, now: datetime) -> list[ActionLine]: ...
    async def write_safe_state(self) -> list[ActionLine]: ...
    async def write_safe_window(self) -> list[ActionLine]: ...
    async def set_charge_rate(self, watts: float) -> ActionLine: ...
    async def read_charge_rate(self) -> float: ...
    def planned_rate_w(self, intent: ChargeIntent) -> float: ...
    async def apply_fallback(self, soc: SocMeasurement) -> list[ActionLine]: ...
    async def release_holds(self) -> list[ActionLine]: ...
    async def cancel_export(self) -> list[ActionLine]: ...
    async def write_fallback(self) -> list[ActionLine]: ...
    async def sync_clock(self) -> tuple[ClockSyncOutcome, list[ActionLine]]: ...


if TYPE_CHECKING:
    # The registry factory casts its result; check both drivers structurally here.
    def _check_device_conformance(
        solis: SolisDevice, alphaess: AlphaESSDevice,
    ) -> tuple[Device, Device]:
        solis_device: Device = solis
        alphaess_device: Device = alphaess
        return solis_device, alphaess_device
