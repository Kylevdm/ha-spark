"""Solis Slot 1 commit semantics inside the shared charge-write transaction.

The caller holds guard.lock then native.lock throughout. Slot blocks are always
fresh-read and written whole. Export arming is not enabled here; planned_discharge
is the parity seam for keeping an exact resident export during a current change.
"""
from collections.abc import Callable
from typing import TYPE_CHECKING

from . import native_write
from .commands import ChargeCurrentLimit, ChargeWindow, IntentResult, WriteReason
from .native_export_write import SLOT1_REG, SLOT2_REG, SLOT3_REG
from .native_verify import async_verified_write_locked, confirm
from .solis_transport import valid_words
from .topology import Inverter

if TYPE_CHECKING:
    from .guard_loop import SupplyGuardLoop
    from .native_export_write import NativeExportWrites


def worst(results: list[IntentResult], *, written_a: float | None = None) -> IntentResult:
    result = max(results, key=lambda r: native_write._SEVERITY.index(r.outcome))
    return result.model_copy(update={"written_a": written_a})


class NativeSlots:
    """Register operations requiring the boundary's two locks, never a new writer."""

    def __init__(self, boundary: "NativeExportWrites", inverter: Inverter,
                 epoch: int, mismatches: set[str], *,
                 planned_discharge: list[int] | None = None,
                 fallback: bool = False, transition: bool = False,
                 cleanup: bool = False) -> None:
        self.boundary = boundary
        self.inverter = inverter
        self.epoch = epoch
        self.mismatches = mismatches
        self.planned_discharge = planned_discharge or [0] * 4
        self.fallback = fallback
        self.transition = transition
        self.cleanup = cleanup
        self.block_result: IntentResult | None = None
        # Set once a Slot 1 block whose discharge half is zero carries the five
        # further matching reads, so a later retire never confirms it twice.
        self.zero_half_confirmed = False
        # Set once a block gets past its reads and refusals to change the device, so a
        # failure that only lost a read can be told from a write that may have landed.
        self.write_attempted = False
        # Export permission, rechecked before any write carrying a discharge half;
        # without one such a write is refused.
        self.discharge_check: Callable[[], WriteReason | None] | None = None
        # A charge window needs trusted SoC for every write, whatever its direction.
        self.soc_required = False
        # Dated charge permission, rechecked before any write carrying a Slot 2
        # charge half; without one such a write is refused.
        self.charge_check: Callable[[], WriteReason | None] | None = None

    def policy(self) -> "native_write.WritePolicy":
        """The boundary policy these slots' flags select."""
        return native_write.slot_policy(
            fallback=self.fallback, transition=self.transition, cleanup=self.cleanup)

    def soc_untrusted(self) -> bool:
        soc = getattr(self.boundary.coordinator, "soc", None)
        return soc is None or not soc.increases_allowed(self.inverter.bank_id)

    def mismatch(self) -> None:
        self.mismatches.add(self.inverter.id)

    async def read(self, address: int) -> list[int] | None:
        result = await self.boundary.coordinator.native.transport(self.inverter).read_holding(
            address, 8, device_id=self.inverter.gateway_unit_id)
        if result.error is not None or len(result.registers) != 8 or not valid_words(
                result.registers):
            return None
        return list(result.registers)

    async def block(self, address: int, target: list[int]) -> IntentResult:
        """Write-if-changed; a transient all-zero pre-read never skips a write."""
        resident = await self.read(address)
        if resident is None:
            return IntentResult(outcome="failed")

        # Every discharge-half clear carries the shipped sustained-zero rule.
        sustained = address == SLOT1_REG and not any(target[4:])

        async def read() -> list[int] | None:
            return await self.read(address)

        def boundary_refusal() -> WriteReason | None:
            return self.boundary.write_refusal(self.inverter, self.epoch, self.policy())

        def slot2_refusal() -> WriteReason | None:
            # Last before the write, after any take-back. Slot 1 needs no start check: a new
            # face there follows a verified current, and an export clear keeps the resident one.
            reason = boundary_refusal()
            if reason is None and any(target[:4]) and target[:4] != resident[:4]:
                reason = self.boundary.start_refusal(self.inverter)
            return reason

        def gate() -> WriteReason | None:
            if self.soc_required and self.soc_untrusted():
                return "untrusted_soc"
            reason = boundary_refusal()
            if reason is None and address == SLOT1_REG and any(target[4:]):
                reason = self.discharge_check() if self.discharge_check is not None else "mode"
            if reason is None and address == SLOT2_REG and any(target[:4]):
                reason = self.charge_check() if self.charge_check is not None else "mode"
            if reason is None:
                self.write_attempted = True
            return reason

        async def prepare() -> IntentResult | None:
            reason = gate()
            if reason is not None:
                return IntentResult(outcome="refused", reason=reason)
            # A handed-over switch goes Off before the window standing in for it changes;
            # while that Off fails and a hold is wanted, the window stays.
            if not await self.boundary.coordinator.holds.async_take_back_locked(
                    self.inverter, self.mismatches):
                return IntentResult(outcome="failed")
            return None

        slot2 = address == SLOT2_REG
        verified = await async_verified_write_locked(
            address=address, unit_id=self.inverter.gateway_unit_id,
            get_transport=lambda: self.boundary.coordinator.native.transport(self.inverter),
            resident=resident, target=target, read=read,
            recheck=slot2_refusal if slot2 else gate, prepare=prepare if slot2 else None,
            mismatch=self.mismatch, sleep=native_write.verify_sleep, sustained=sustained,
        )
        outcome = verified.result.outcome
        if address == SLOT1_REG:
            if outcome in ("unchanged", "applied"):
                self.zero_half_confirmed = sustained
            elif outcome == "unverified" and verified.wrote:
                self.zero_half_confirmed = False
        return verified.result

    async def clear_discharge(self) -> IntentResult:
        """Zero the discharge half, keeping the charge half from a trusted read."""
        resident = await self.read(SLOT1_REG)
        if resident is None:
            return IntentResult(outcome="failed")
        if not any(resident):
            # A transient zero must not become the charge half written back.
            async def read() -> list[int] | None:
                return await self.read(SLOT1_REG)
            if await confirm([0] * 8, read, native_write.verify_sleep,
                             changed=False, mismatch=self.mismatch):
                self.zero_half_confirmed = True
                return IntentResult(outcome="unchanged")
            resident = await self.read(SLOT1_REG)
            if resident is None:
                return IntentResult(outcome="failed")
        return await self.block(SLOT1_REG, resident[:4] + [0] * 4)

    async def arm(self, discharge: list[int], *, zero_charge: bool = False) -> IntentResult:
        """Replace Slot 1's discharge half, keeping the resident charge half."""
        resident = await self.read(SLOT1_REG)
        if resident is None:
            return IntentResult(outcome="failed")
        if zero_charge:
            return await self.block(SLOT1_REG, [0] * 4 + discharge)
        if not any(resident):
            async def read() -> list[int] | None:
                return await self.read(SLOT1_REG)
            if not await confirm([0] * 8, read, native_write.verify_sleep,
                                 changed=False, mismatch=self.mismatch):
                resident = await self.read(SLOT1_REG)
                if resident is None:
                    return IntentResult(outcome="failed")
        return await self.block(SLOT1_REG, resident[:4] + discharge)

    async def prepare(self, current: float) -> IntentResult:
        resident = await self.read(SLOT1_REG)
        if resident is None:
            return IntentResult(outcome="failed")
        active = any(resident)
        if not active:
            async def read() -> list[int] | None:
                return await self.read(SLOT1_REG)
            active = not await confirm([0] * 8, read, native_write.verify_sleep,
                                       changed=False, mismatch=self.mismatch)
        if active:
            transport = self.boundary.coordinator.native.transport(self.inverter)
            amps = await self.boundary.read_charge_current(transport, self.inverter)
            if amps is None or abs(amps / 10 - current) > 0.05:
                keep = (self.planned_discharge if any(self.planned_discharge)
                        and resident[4:] == self.planned_discharge else [0] * 4)
                return await self.block(SLOT1_REG, [0] * 4 + keep)
        return IntentResult(outcome="unchanged")

    async def window(self, guard: "SupplyGuardLoop", request: ChargeWindow,
                     *, soc_required: bool = True, leave_slot2: bool = False
                     ) -> tuple[IntentResult, bool]:
        """Write a charge window; ``leave_slot2`` when this apply carries a dated intent."""
        if request.start == request.end:
            return IntentResult(outcome="refused", reason="invalid_intent"), False
        self.soc_required = soc_required
        if soc_required and self.soc_untrusted():
            return IntentResult(outcome="refused", reason="untrusted_soc"), False
        transport = self.boundary.coordinator.native.transport(self.inverter)
        permission = await self.boundary.read_grid_charge_permission(transport, self.inverter)
        results: list[IntentResult] = []
        current_result = IntentResult(outcome="refused", reason="grid_charge_not_permitted")
        attempted = keep = False
        if permission is not None and permission & native_write.GRID_CHARGE_PERMITTED_BIT:
            async def commit(device: Inverter, current: float) -> IntentResult:
                nonlocal attempted
                if device.id != self.inverter.id:
                    # A peer rebalance is a plain current change (#576): its own
                    # Slot 1 schedule is never zeroed by another inverter's window.
                    return await self.boundary.async_commit_current_locked(
                        device, current, self.epoch, self.mismatches,
                        policy=native_write.slot_policy(
                            fallback=self.fallback, transition=self.transition, cleanup=False))
                device_transport = self.boundary.coordinator.native.transport(device)
                allowed = await self.boundary.read_grid_charge_permission(device_transport, device)
                if allowed is None or not allowed & native_write.GRID_CHARGE_PERMITTED_BIT:
                    return IntentResult(outcome="refused", reason="grid_charge_not_permitted")
                preparation = await self.prepare(current)
                results.append(preparation)
                if preparation.outcome not in ("applied", "unchanged"):
                    return preparation
                attempted = True
                return await self.boundary.async_commit_current_locked(
                    device, current, self.epoch, self.mismatches,
                    soc_required=self.soc_required, soc_exempt=self.fallback,
                    policy=native_write.slot_policy(
                        fallback=self.fallback, transition=self.transition, cleanup=False))

            current_result, keep = await self.boundary.async_current_transaction_locked(
                guard, self.inverter, ChargeCurrentLimit(kind="charge_current_limit",
                    inverter_id=request.inverter_id, current_a=request.current_a),
                self.epoch, self.mismatches, commit=commit)
        results.append(current_result)
        if current_result.outcome in ("applied", "unchanged"):
            charge = [int(part) for time in (request.start, request.end)
                      for part in time.split(":")]
            self.block_result = await self.block(SLOT1_REG, charge + self.planned_discharge)
            results.append(self.block_result)
        elif any(self.planned_discharge):
            # Permission gates charging only: a ready export still replaces the
            # discharge half, keeping the resident charge half (or zeroing it
            # when the requested charge is zero).
            self.block_result = await self.arm(
                self.planned_discharge, zero_charge=request.current_a <= 0)
            results.append(self.block_result)
        else:
            self.block_result = await self.clear_discharge()
            results.append(self.block_result)
        # A plan carrying a dated charge intent leaves Slot 2 to that intent.
        dated = not self.fallback and not self.transition and leave_slot2
        for address in (SLOT3_REG,) if dated else (SLOT2_REG, SLOT3_REG):
            results.append(await self.block(address, [0] * 8))
        if all(r.outcome in ("applied", "unchanged") for r in results):
            block = tuple(charge + self.planned_discharge)
            if self.fallback:
                # The verified fallback current is part of the schedule restored to.
                written = current_result.written_a
                if written is not None:
                    self.boundary.verified_fallback[self.inverter.id] = (
                        self.epoch, (round(written * 10), *block))
            else:
                self.boundary.verified_windows[self.inverter.id] = (self.epoch, block)
                # Counts this pass's own verified window for the apply's plan record (#1006).
                self.boundary.window_writes[self.inverter.id] = (
                    self.boundary.window_writes.get(self.inverter.id, 0) + 1)
        # Whether the current stays counted is judged on the current alone.
        return worst(results, written_a=current_result.written_a), attempted and keep
