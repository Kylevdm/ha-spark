"""The shared write transaction, with scripted read-backs and no real bus."""
import asyncio
from collections.abc import Sequence

import pytest

from custom_components.ha_spark.commands import IntentOutcome, IntentResult, WriteReason
from custom_components.ha_spark.native_verify import VerifiedWrite, async_verified_write_locked
from custom_components.ha_spark.solis_transport import WriteResult
from tests_ha.fake_solis import FakeSolisDevice

ADDRESS = 43141
UNIT = 2


@pytest.mark.parametrize(
    ("resident", "target", "reads", "sustained", "expected", "wrote", "trace"),
    [
        pytest.param([1], [1], [[1]], False, "unchanged", False, "r", id="equal"),
        pytest.param([2], [1], [None, [1]], False, "applied", True, "pgwsrmsr", id="changed"),
        pytest.param([1], [1], [None, [0], [2]], False, "unverified", False,
                     "rmsrmsrm", id="equal-nonzero-misses"),
        pytest.param([0], [0], [[0], [1]] + [[0]] * 6, False, "applied", True,
                     "rsrmpgw" + "sr" * 6, id="transient-zero-rewritten"),
        pytest.param([2], [1], [None, [0], [2]], False, "unverified", True,
                     "pgw" + "srm" * 3, id="changed-confirm-fails"),
        pytest.param([1], [1], [[1]] * 6, True, "unchanged", False,
                     "r" + "sr" * 5, id="sustained-equal"),
        pytest.param([2], [1], [[1]] * 5 + [[2]], True, "unverified", True,
                     "pgw" + "sr" * 6 + "m", id="sustained-changed-last-read-misses"),
    ],
)
async def test_read_back(
    resident: list[int], target: list[int], reads: list[list[int] | None], sustained: bool,
    expected: IntentOutcome, wrote: bool, trace: str,
) -> None:
    events: list[str] = []
    scripted = iter(reads)
    class Bus(FakeSolisDevice):
        async def write(
            self, address: int, values: Sequence[int], *, device_id: int = 1,
        ) -> WriteResult:
            events.append("w")
            return await super().write(address, values, device_id=device_id)

    bus = Bus()

    async def read() -> list[int] | None:
        events.append("r")
        return next(scripted)

    async def sleep(seconds: float) -> None:
        assert seconds == 1
        events.append("s")

    async def prepare() -> None:
        events.append("p")

    def recheck() -> None:
        events.append("g")

    result = await async_verified_write_locked(
        address=ADDRESS, unit_id=UNIT, get_transport=lambda: bus,
        resident=resident, target=target, read=read, recheck=recheck,
        mismatch=lambda: events.append("m"), sleep=sleep, sustained=sustained, prepare=prepare,
    )
    assert result == VerifiedWrite(IntentResult(outcome=expected), wrote=wrote)
    assert "".join(events) == trace
    assert [(t.op, t.address, t.payload, t.device_id) for t in bus.traffic] == (
        [("write", ADDRESS, tuple(target), UNIT)] if wrote else []
    )


@pytest.mark.parametrize("stop_at", ["prepare", "recheck", "write"])
async def test_stops_before_confirmation(stop_at: str) -> None:
    events: list[str] = []
    stopped = IntentResult(outcome="refused", reason="hold_active")

    async def prepare() -> IntentResult | None:
        events.append("prepare")
        return stopped if stop_at == "prepare" else None

    def recheck() -> WriteReason | None:
        events.append("recheck")
        return "stale_epoch" if stop_at == "recheck" else None

    class Bus(FakeSolisDevice):
        async def write(
            self, address: int, values: Sequence[int], *, device_id: int = 1,
        ) -> WriteResult:
            events.append("write")
            return WriteResult(ok=False)

    async def read() -> list[int] | None:
        pytest.fail("no read-back on this path")

    async def sleep(seconds: float) -> None:
        pytest.fail("no confirmation sleep on this path")

    result = await async_verified_write_locked(
        address=ADDRESS, unit_id=UNIT, get_transport=Bus,
        resident=[0], target=[1], read=read, recheck=recheck, prepare=prepare,
        mismatch=lambda: pytest.fail("no mismatch on this path"), sleep=sleep,
    )
    if stop_at == "prepare":
        assert result.result is stopped
        assert not result.wrote
        assert events == ["prepare"]
    elif stop_at == "recheck":
        assert result == VerifiedWrite(IntentResult(outcome="refused", reason="stale_epoch"),
                                       wrote=False)
        assert events == ["prepare", "recheck"]
    else:
        assert result == VerifiedWrite(IntentResult(outcome="failed"), wrote=True)
        assert events == ["prepare", "recheck", "write"]


async def test_no_yield_between_recheck_and_write() -> None:
    loop = asyncio.get_running_loop()
    callback_ran: asyncio.Future[None] = loop.create_future()

    def recheck() -> None:
        loop.call_soon(callback_ran.set_result, None)

    class Bus(FakeSolisDevice):
        async def write(
            self, address: int, values: Sequence[int], *, device_id: int = 1,
        ) -> WriteResult:
            assert not callback_ran.done()
            return await super().write(address, values, device_id=device_id)

    async def read() -> list[int] | None:
        return [1]

    async def sleep(seconds: float) -> None:
        await asyncio.sleep(0)

    result = await async_verified_write_locked(
        address=ADDRESS, unit_id=UNIT, get_transport=Bus,
        resident=[0], target=[1], read=read, recheck=recheck,
        mismatch=lambda: pytest.fail("confirmation should match"), sleep=sleep,
    )
    assert result == VerifiedWrite(IntentResult(outcome="applied"), wrote=True)
    assert callback_ran.done()
