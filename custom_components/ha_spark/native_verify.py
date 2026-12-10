"""Exact native read-back, including the shipped sustained-zero confirmation rule."""
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .commands import IntentResult, WriteReason

if TYPE_CHECKING:
    from .solis_transport import Transport

ReadWords = Callable[[], Awaitable[list[int] | None]]
Recheck = Callable[[], WriteReason | None]
Prepare = Callable[[], Awaitable[IntentResult | None]]


@dataclass(frozen=True)
class VerifiedWrite:
    result: IntentResult
    wrote: bool  # The final recheck passed and the transport write was submitted.


async def confirm(
    target: list[int], read: ReadWords,
    sleep: Callable[[float], Awaitable[None]], *, changed: bool,
    mismatch: Callable[[], None], sustained: bool = False,
) -> bool:
    """Exact match within three tries; a sustained target adds five further reads.

    ``sustained`` lets a block whose discharge half is zero carry the all-zero
    rule without making the whole eight-word target zero.
    """
    for attempt in range(3):
        if changed or attempt:
            await sleep(1)
        if await read() == target:
            break
        mismatch()
    else:
        return False
    if not any(target) or sustained:
        for _ in range(5):
            await sleep(1)
            if await read() != target:
                mismatch()
                return False
    return True


async def async_verified_write_locked(
    *, address: int, unit_id: int, get_transport: Callable[[], "Transport"],
    resident: list[int], target: list[int], read: ReadWords, recheck: Recheck,
    mismatch: Callable[[], None], sleep: Callable[[float], Awaitable[None]],
    sustained: bool = False, prepare: Prepare | None = None,
) -> VerifiedWrite:
    """Verify a fresh resident or submit one gated write under the caller's locks.

    Resolve the transport synchronously at submission, after the final recheck.
    """
    if resident == target:
        if await confirm(target, read, sleep, changed=False, mismatch=mismatch,
                         sustained=sustained):
            return VerifiedWrite(IntentResult(outcome="unchanged"), wrote=False)
        # Only a transient all-zero reading warrants a correcting write.
        if any(target):
            return VerifiedWrite(IntentResult(outcome="unverified"), wrote=False)
    if prepare is not None:
        stop = await prepare()
        if stop is not None:
            return VerifiedWrite(stop, wrote=False)
    reason = recheck()
    if reason is not None:
        return VerifiedWrite(IntentResult(outcome="refused", reason=reason), wrote=False)
    result = await get_transport().write(address, target, device_id=unit_id)
    if not result.ok:
        return VerifiedWrite(IntentResult(outcome="failed"), wrote=True)
    verified = await confirm(target, read, sleep, changed=True, mismatch=mismatch,
                             sustained=sustained)
    return VerifiedWrite(IntentResult(outcome="applied" if verified else "unverified"), wrote=True)
