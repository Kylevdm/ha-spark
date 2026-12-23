"""The cell safety block on the site snapshot (#996 D8): what the add-on is told, and when.

The block is built by ``_ownership_snapshot`` from ``CellSafety.status``, so these tests
drive the real loop on the fake native site and read the snapshot it would send. The
provenance half of #1040 rides the same version gate.
"""

from types import SimpleNamespace
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL as YarlURL

from custom_components.ha_spark.coordinator import SparkCoordinator
from tests_ha.test_cell_charge_path import CURRENT, fault, site
from tests_ha.test_cell_loop import END, Bench, bench
from tests_ha.test_native_export import NOW, command, optimise
from tests_ha.test_native_write import hass_config_dir, hass_storage, writer
from tests_ha.test_pack_trust import BANK, PACK
from tests_ha.test_polling import URL, fixture
from tests_ha.test_soc_source import TWO_PACKS, heartbeat_reply, tick
from tests_ha.test_soc_source import site as pack_site

# The fixtures this suite runs on, re-exported for pytest's name resolution.
__all__ = ["bench", "hass_config_dir", "hass_storage", "pack_site", "site", "writer"]


def ownership_snapshot(c: SparkCoordinator, version: int) -> dict[str, Any]:
    snapshot: dict[str, Any] = {"api_version": version}
    c._ownership_snapshot(snapshot)
    return snapshot


async def test_the_block_is_absent_below_v10_and_present_from_it(bench: Bench) -> None:
    await bench.look()
    assert bench.state == "watching"
    assert "cell_safety" not in ownership_snapshot(bench.c, 9)
    assert ownership_snapshot(bench.c, 10)["cell_safety"] == {"bank": {
        "state": "watching", "reason": None, "since": None, "end": None,
        "pack_id": None, "cell_v": None}}


async def test_a_stop_reaches_the_wire_with_its_whole_shape(bench: Bench) -> None:
    bench.cell(3.7)
    await bench.look()
    status = bench.cells.status("bank")
    assert status.state == "stopped"
    assert ownership_snapshot(bench.c, 10)["cell_safety"] == {"bank": {
        "state": "stopped", "reason": "cell_high",
        "since": status.since.isoformat() if status.since is not None else None,
        "end": END.isoformat(), "pack_id": "pack_a", "cell_v": 3.7}}


async def test_not_cut_reaches_the_wire(bench: Bench) -> None:
    """Outside Optimise no cut is made, and the block says so (#995, #996 D8)."""
    await bench.site.set(committed_mode="protect")
    bench.cell(3.7)
    await bench.look()
    assert bench.state == "not_cut"
    entry = ownership_snapshot(bench.c, 10)["cell_safety"]["bank"]
    assert entry["state"] == "not_cut"
    assert (entry["reason"], entry["pack_id"], entry["cell_v"]) == ("cell_high", "pack_a", 3.7)


async def test_stopping_reaches_the_wire(bench: Bench) -> None:
    fault(bench.site.one, CURRENT, times=99)
    bench.cell(3.7)
    await bench.look()
    assert bench.state == "stopping"
    entry = ownership_snapshot(bench.c, 10)["cell_safety"]["bank"]
    assert entry["state"] == "stopping"
    assert (entry["reason"], entry["pack_id"], entry["cell_v"]) == ("cell_high", "pack_a", 3.7)


async def test_a_gate_not_yet_open_reaches_the_wire(bench: Bench) -> None:
    bench.cells.ready = False
    assert ownership_snapshot(bench.c, 10)["cell_safety"] == {"bank": {
        "state": "unavailable", "reason": "gate_closed", "since": None, "end": None,
        "pack_id": None, "cell_v": None}}


async def test_a_bank_with_no_cells_mapped_reaches_the_wire(bench: Bench) -> None:
    no_cells = BANK.model_copy(update={"packs": (PACK.model_copy(update={
        "max_cell_entity": None, "min_cell_entity": None}),)})
    await bench.start({"banks": [no_cells.model_dump(mode="json")]})
    assert ownership_snapshot(bench.c, 10)["cell_safety"] == {"bank": {
        "state": "unavailable", "reason": "no_cell_voltages", "since": None, "end": None,
        "pack_id": None, "cell_v": None}}


async def test_a_bank_with_a_stop_whose_mapping_is_gone_is_still_sent(
    bench: Bench, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bench.cell(3.7)
    await bench.look()
    status = bench.cells.status("bank")
    assert status.state == "stopped"
    monkeypatch.setattr(bench.c.packs, "mapping", None)
    snapshot = ownership_snapshot(bench.c, 10)
    assert snapshot["cell_safety"] == {"bank": {
        "state": "stopped", "reason": "cell_high",
        "since": status.since.isoformat() if status.since is not None else None,
        "end": status.end.isoformat() if status.end is not None else None,
        "pack_id": "pack_a", "cell_v": 3.7}}
    assert "pack_telemetry" not in snapshot


async def test_a_stop_on_a_bank_outside_the_topology_is_not_sent(bench: Bench) -> None:
    """The add-on refuses the whole block for a bank it doesn't know (#1060 review)."""
    bench.cell(3.7)
    await bench.look()
    bench.cells.stops["gone"] = bench.cells.stops["bank"]
    block = ownership_snapshot(bench.c, 10)["cell_safety"]
    assert set(block) == {"bank"} and block["bank"]["state"] == "stopped"


async def test_an_invalid_mapping_says_so_for_every_bank(bench: Bench) -> None:
    await bench.start({"banks": "not a list"})
    assert bench.c.packs.mapping is None
    assert ownership_snapshot(bench.c, 10)["cell_safety"] == {"bank": {
        "state": "unavailable", "reason": "mapping_invalid", "since": None, "end": None,
        "pack_id": None, "cell_v": None}}


async def test_a_site_without_packs_sends_no_block(bench: Bench) -> None:
    await bench.start(None)
    assert "cell_safety" not in ownership_snapshot(bench.c, 10)


async def test_a_failing_status_drops_only_the_block(
    bench: Bench, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await bench.look()

    def broken(bank_id: str) -> Any:
        raise RuntimeError("a private cell state")

    monkeypatch.setattr(bench.c.cells, "status", broken)
    snapshot = ownership_snapshot(bench.c, 10)
    assert "cell_safety" not in snapshot
    assert "pack_telemetry" in snapshot
    assert "export" in snapshot


async def test_export_supervision_provenance_from_v10(
    writer: SparkCoordinator, freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1040: the supervision's provenance rides the wire from v10, never below it."""
    await writer.async_stop_ticks()  # moving the clock would make the entry's own ticks due
    freezer.move_to(NOW)
    await optimise(writer)
    result = await writer._async_dispatch_command(command(writer))
    assert (result.outcome, result.reason) == ("applied", None)
    state = writer.authority.state
    assert state is not None
    [row] = state.export_supervisions
    assert row.provenance == "manual"
    assert await writer.authority.async_save(state.model_copy(update={
        "export_supervisions": (row.model_copy(update={"provenance": "automatic"}),)}))
    monkeypatch.setattr(writer, "soc", SimpleNamespace(
        snapshot=lambda api_version=8: [], observe=lambda now: None))
    older = ownership_snapshot(writer, 9)
    [entry] = older["export"]
    supervision = entry["supervision"]
    assert isinstance(supervision, dict) and "provenance" not in supervision
    current = ownership_snapshot(writer, 10)
    [entry] = current["export"]
    supervision = entry["supervision"]
    assert isinstance(supervision, dict) and supervision["provenance"] == "automatic"


@pytest.mark.parametrize("pack_site", [{"mapping": TWO_PACKS}], indirect=True)
async def test_a_v9_addon_gets_no_cell_safety_and_still_counts(
    pack_site: SparkCoordinator, freezer: FrozenDateTimeFactory,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """An older add-on: the retry at 9 carries no cell safety block, and connects."""
    now = tick(pack_site, freezer, 0)

    async def respond(_method: str, _url: Any, data: Any) -> AiohttpClientMockResponse:
        if data["api_version"] >= 10:
            return AiohttpClientMockResponse("post", YarlURL(URL), status=409,
                                            json=fixture("version_refusal_v9"))
        return AiohttpClientMockResponse("post", YarlURL(URL),
                                         json=heartbeat_reply(pack_site, now, 9))

    aioclient_mock.clear_requests()
    aioclient_mock.post(URL, side_effect=respond)
    await pack_site.async_refresh()
    v10, v9 = [call[2] for call in aioclient_mock.mock_calls if call[0] == "POST"]
    assert (v10["api_version"], v9["api_version"]) == (10, 9)
    assert v10["cell_safety"]["bank"] == {
        "state": "unavailable", "reason": "no_cell_voltages", "since": None, "end": None,
        "pack_id": None, "cell_v": None}
    assert "cell_safety" not in v9 and "pack_telemetry" in v9
    assert pack_site.connected and pack_site.counted_api_version == 9
