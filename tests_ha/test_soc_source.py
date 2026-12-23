"""SoC source selection at the bank, snapshot and native write seams (#972)."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL as YarlURL

from custom_components.ha_spark import native_power, native_write
from custom_components.ha_spark.authority_store import FallbackState, HoldRecord
from custom_components.ha_spark.commands import IntentResult
from custom_components.ha_spark.const import DOMAIN
from custom_components.ha_spark.coordinator import SparkCoordinator
from custom_components.ha_spark.native_entities import BankSoC, BankSocTrust
from custom_components.ha_spark.native_hold import hold_device
from custom_components.ha_spark.pack_options import BankPacks
from custom_components.ha_spark.soc_trust import BankTrust
from custom_components.ha_spark.solis_frames import Reading
from tests_ha.fake_solis import FakeSolisDevice
from tests_ha.guard_open import wait_guard_open
from tests_ha.test_modbus_fence import install
from tests_ha.test_modbus_fence import modbus as modbus_fixture
from tests_ha.test_native_dated_charge import dated
from tests_ha.test_native_device import hass_config_dir, hass_storage, native_entry  # noqa: F401
from tests_ha.test_native_entities import settled
from tests_ha.test_native_export import (
    NOW,
    apply_command,
    arm,
    charge_intents,
    optimise,
    trusted_evidence,
    window_intent,
)
from tests_ha.test_native_fallback import connect_soc, frame
from tests_ha.test_native_hold_handover import report_dispatch, set_clock
from tests_ha.test_native_slots import writes
from tests_ha.test_native_soc_override import guard, owner_current
from tests_ha.test_native_write import command
from tests_ha.test_ownership import peer_body
from tests_ha.test_pack_health import report_pack, set_mapping
from tests_ha.test_pack_trust import BANK, PACK
from tests_ha.test_polling import URL, fixture

modbus = modbus_fixture

PACK_B = PACK.model_copy(update={
    "id": "pack_b", "soc_entity": "sensor.pack_b_soc", "current_entity": "sensor.pack_b_current",
    "voltage_entity": "sensor.pack_b_voltage", "capacity_ah": 300,
    "link_entity": None, "link_good": None, "max_cell_entity": None, "min_cell_entity": None,
})
TWO_PACKS = BANK.model_copy(update={"packs": (PACK, PACK_B)})


@pytest.fixture
async def site(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory,
    native_transport: FakeSolisDevice, monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> SparkCoordinator:
    freezer.move_to(NOW - timedelta(minutes=2))
    native_transport.set_read_frames()
    native_transport.set_input(33132, frame())
    native_transport.set_holding(43007, [190])
    native_transport.set_holding(43141, [100])
    for address in (43142, 43143, 43153, 43163):
        native_transport.set_holding(address, [0] * (1 if address == 43142 else 8))
    options: dict[str, Any] = getattr(request, "param", {})
    split = options.get("split_banks", False)
    entry = await native_entry(
        hass, aioclient_mock, two_units=split or options.get("two_units", False),
    )
    updated = {**entry.options, **options.get("policy", {})}
    if split:
        topology = entry.options["topology"]
        bank = {**topology["banks"][0], "served_load_share_pct": 50}
        updated["topology"] = {
            **topology, "banks": [bank, {**bank, "id": "bank_b"}],
            "inverters": [topology["inverters"][0],
                          {**topology["inverters"][1], "bank_id": "bank_b"}],
        }
    hass.config_entries.async_update_entry(entry, options=updated)
    mapping: BankPacks | None = options.get("mapping", BANK)
    if mapping is not None:
        await set_mapping(hass, entry, mapping)
    await wait_guard_open(hass, entry)
    c: SparkCoordinator = entry.runtime_data
    settled(c.native)
    c.control.ready = c.control.startup_complete = True
    c.control.grace_until = NOW - timedelta(seconds=1)
    c.connected = True
    assert c.guard is not None
    monkeypatch.setattr(c.guard, "allowance_for", lambda bank: None)

    async def sleep(seconds: float) -> None:
        pass

    monkeypatch.setattr(native_write, "verify_sleep", sleep)
    monkeypatch.setattr(native_power, "verify_sleep", sleep)
    native_transport.traffic.clear()
    return c


def battery(c: SparkCoordinator, now: datetime, value: int | None, inv_id: str = "inv1") -> None:
    inverter = c.native.inverters[inv_id]
    epoch = c.native.transport(inverter).connection_epoch
    # An invalid SoC word leaves the separate grid-charge permission bit readable.
    c.native.readings[inv_id]["input_33132"] = Reading(
        now, frame(soc=value if value is not None else 101), epoch)


def packs(hass: HomeAssistant, value: float | None, *, other: float | None = None,
          current: float = 0) -> None:
    report_pack(hass, soc=False)
    hass.states.async_set(PACK.soc_entity, str(value) if value is not None else "unavailable",
                          {"unit_of_measurement": "%"})
    hass.states.async_set(PACK.current_entity, str(current), {"unit_of_measurement": "A"})
    if other is not None:
        hass.states.async_set(PACK_B.soc_entity, str(other), {"unit_of_measurement": "%"})
        hass.states.async_set(PACK_B.voltage_entity, "50", {"unit_of_measurement": "V"})
        hass.states.async_set(PACK_B.current_entity, str(-current), {"unit_of_measurement": "A"})


def tick(c: SparkCoordinator, freezer: FrozenDateTimeFactory, minute: int, *,
         inv: int | None = 50, pack: float | None = 51, other: float | None = None,
         current: float = 0, report: bool = True, inv_b: int | None = None) -> datetime:
    now = NOW + timedelta(minutes=minute)
    freezer.move_to(now)
    battery(c, now, inv)
    if "inv2" in c.native.inverters:
        battery(c, now, inv_b, "inv2")
    if report:
        packs(c.hass, pack, other=other, current=current)
    c.soc.observe(now)
    return now


@pytest.mark.parametrize("site", [{"mapping": None},
                                 {"mapping": BANK.model_copy(update={"bank_id": "gone"})}],
                         indirect=True, ids=["no-mapping", "invalid-mapping"])
async def test_no_valid_mapping_keeps_inverter_only_trust(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    freezer.move_to(NOW)
    await connect_soc(site, NOW)
    for minute in range(1, 12):
        now = tick(site, freezer, minute, pack=80)
        assert site.soc.bank("bank") == BankTrust(50, now, "trusted", "ok")
    for minute in range(12, 15):
        tick(site, freezer, minute, inv=None, pack=80)
        assert not site.soc.increases_allowed("bank")
        assert site.soc.fallback_requested == (minute == 14)
    assert writes(native_transport) == []


@pytest.mark.parametrize("drop", ["missed", "untrusted"])
async def test_pack_streak_restarts_and_needs_ten_ticks(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
    drop: str,
) -> None:
    for minute in range(9):
        tick(site, freezer, minute)
        assert site.soc.bank("bank").value == 50
    if drop == "untrusted":
        tick(site, freezer, 9, pack=None)
        assert site.soc.bank("bank").value == 50
    for minute in range(10, 19):
        tick(site, freezer, minute)
        assert site.soc.bank("bank").value == 50
    now = tick(site, freezer, 19)
    assert site.soc.bank("bank") == BankTrust(51, now, "trusted", "ok")
    assert site.soc.source_in_use("bank") == "packs"
    tick(site, freezer, 20, pack=None)
    assert site.soc.source_in_use("bank") == "inverter"
    for minute in range(21, 30):
        tick(site, freezer, minute)
        assert site.soc.bank("bank").value == 50
    tick(site, freezer, 30)
    assert site.soc.bank("bank").value == 51
    assert writes(native_transport) == []


@pytest.mark.parametrize("site", [{"mapping": BANK.model_copy(update={
    "packs": (PACK.model_copy(update={"max_age_s": 300}),),
}), "policy": {"soc_recovery_minutes": 3}}], indirect=True)
async def test_pack_streak_counts_ticks_not_new_reports(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    tick(site, freezer, 0)
    tick(site, freezer, 1, report=False)
    freezer.tick(timedelta(seconds=30))
    site.soc.observe(datetime.now(UTC))
    assert site.soc.bank("bank").value == 50
    tick(site, freezer, 2, report=False)
    assert site.soc.bank("bank") == BankTrust(51, NOW, "trusted", "ok")
    assert writes(native_transport) == []


async def test_a_flapping_pack_never_leads_or_latches(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    """Batch review of #968 (D1): alternating trust can never build the lead streak."""
    for minute in range(20):
        now = tick(site, freezer, minute, pack=51 if minute % 2 == 0 else None)
        assert site.soc.source_in_use("bank") == "inverter"
        assert site.soc.bank("bank") == BankTrust(50, now, "trusted", "ok")
        assert not site.soc.disagreement("bank")
        assert not site.soc.fallback_requested
    assert writes(native_transport) == []


@pytest.mark.parametrize("site", [{"mapping": TWO_PACKS,
                                  "policy": {"soc_failure_threshold": 100}}], indirect=True)
async def test_disagreement_uses_plain_mean_and_latches_until_both_recover(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    issue = f"pack_disagreement_{site.entry.entry_id}_bank"
    registry = ir.async_get(site.hass)
    for minute in range(10):
        now = tick(site, freezer, minute, pack=44, other=62, current=600)
        site.pack_health.check(now)
        assert site.soc.trusted("bank")  # plain mean 53; weighted 57.5
    assert site.soc.bank("bank") == BankTrust(57.5, now, "trusted", "ok")
    assert site.soc.inverter_view("bank") == BankTrust(50, now, "trusted", "ok")
    assert site.soc.snapshot() == [{"id": "bank", "soc": {
        "value": 50, "read_at": now.isoformat(), "trust": "trusted", "reason": "ok",
    }}]
    with patch.object(ir, "async_create_issue", wraps=ir.async_create_issue) as create:
        for minute in range(10, 14):
            now = tick(site, freezer, minute, pack=44.2, other=62)
            site.pack_health.check(now)
            assert site.soc.trusted("bank")
    assert create.call_args_list == []
    now = tick(site, freezer, 14, pack=44.2, other=62)
    site.pack_health.check(now)
    blocked = site.soc.bank("bank")
    assert (blocked.value, blocked.trust, blocked.reason) == (None, "untrusted", "disagreement")
    assert not site.soc.increases_allowed("bank")
    assert site.soc.disagreement("bank")
    assert site.soc.source_in_use("bank") is None
    assert registry.async_get_issue(DOMAIN, issue) is not None
    result = await owner_current(site, "inv1", 20)
    assert writes(native_transport) == []
    assert (result.outcome, result.reason) == ("refused", "untrusted_soc")
    snapshot: dict[str, Any] = {"api_version": 8}
    site._ownership_snapshot(snapshot)
    assert snapshot["banks"][0]["soc"]["trust"] == "untrusted"
    assert snapshot["banks"][0]["soc"]["reason"] == "implausible"
    assert "pack_telemetry" not in snapshot
    # Losing either source for longer than the recovery period cannot clear it.
    for minute in range(15, 26):
        now = tick(site, freezer, minute, inv=None, pack=44, other=62)
        site.pack_health.check(now)
        assert site.soc.bank("bank").reason == "disagreement"
        assert registry.async_get_issue(DOMAIN, issue) is not None
    for minute in range(26, 35):
        tick(site, freezer, minute, pack=44, other=62)
        assert site.soc.bank("bank").reason == "disagreement"
    tick(site, freezer, 35, inv=None, pack=44, other=62)
    assert site.soc.bank("bank").reason == "disagreement"
    for minute in range(36, 45):
        tick(site, freezer, minute, pack=44, other=62)
        assert site.soc.bank("bank").reason == "disagreement"
    now = tick(site, freezer, 45, pack=44, other=62)
    site.pack_health.check(now)
    assert site.soc.bank("bank") == BankTrust(57.5, now, "trusted", "ok")
    assert not site.soc.disagreement("bank")
    assert registry.async_get_issue(DOMAIN, issue) is None
    assert writes(native_transport) == []


@pytest.mark.parametrize("break_", ["within", "missing", "missed"])
async def test_disagreement_requires_consecutive_minutes(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
    break_: str,
) -> None:
    for minute in range(4):
        tick(site, freezer, minute, pack=53.1)
    if break_ != "missed":
        tick(site, freezer, 4, pack=53 if break_ == "within" else None)
    for minute in range(5, 9):
        tick(site, freezer, minute, pack=53.1)
        assert site.soc.trusted("bank")
    tick(site, freezer, 9, pack=53.1)
    assert site.soc.bank("bank").reason == "disagreement"
    assert writes(native_transport) == []


async def test_inverter_failure_does_not_mask_packs_or_request_fallback(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    for minute in range(10):
        tick(site, freezer, minute)
    for minute in range(10, 15):
        now = tick(site, freezer, minute, inv=None)
        assert site.soc.bank("bank") == BankTrust(51, now, "trusted", "ok")
        assert site.soc.inverter_view("bank").trust == "untrusted"
        assert not site.soc.fallback_requested
    preconditions = site.control.preconditions()
    assert preconditions.soc_trusted and preconditions.soc_recovered
    snapshot: dict[str, Any] = {"api_version": 8}
    site._ownership_snapshot(snapshot)
    assert snapshot["banks"][0]["soc"]["trust"] == "untrusted"
    assert snapshot["banks"][0]["soc"]["value"] is None
    assert "pack_telemetry" not in snapshot
    assert writes(native_transport) == []


@pytest.mark.parametrize("site", [{"policy": {"soc_failure_threshold": 20}}], indirect=True)
async def test_switching_source_does_not_compare_against_the_other_sources_baseline(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    for minute in range(6):
        tick(site, freezer, minute, inv=None, pack=70)
        assert not site.soc.trusted("bank")
    # Only three minutes of overlap: neither source's own history has a jump.
    for minute in range(6, 9):
        now = tick(site, freezer, minute, pack=70)
        assert site.soc.bank("bank") == BankTrust(50, now, "trusted", "ok")
    now = tick(site, freezer, 9, inv=None, pack=70)
    assert site.soc.bank("bank") == BankTrust(70, now, "trusted", "ok")
    now = tick(site, freezer, 10, pack=None)
    assert site.soc.bank("bank") == BankTrust(50, now, "trusted", "ok")
    assert writes(native_transport) == []


@pytest.mark.parametrize("site", [{"policy": {"soc_failure_threshold": 2,
                                              "soc_recovery_minutes": 4}}], indirect=True)
async def test_fallback_counts_bank_failures_and_restarts_recovery_on_source_change(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    await optimise(site)
    for minute, inv in enumerate((50, None, 50, None)):
        now = tick(site, freezer, minute, inv=inv, pack=None)
        site.soc.observe(now)  # A second observation in the minute cannot count twice.
        await site.fallback.async_evaluate(now)
        assert not site.soc.fallback_requested
        assert site.authority.state is not None and not site.authority.state.fallback.active
    now = tick(site, freezer, 4, inv=None, pack=None)
    assert site.soc.fallback_requested
    await site.fallback.async_evaluate(now)
    state = site.authority.state
    assert state is not None and state.fallback.causes == ("soc_integrity",)
    for minute in range(5, 12):
        now = tick(site, freezer, minute)
        # 3 trusted minutes on the inverter, then 4 on packs.
        assert site.soc.source_in_use("bank") == ("inverter" if minute < 8 else "packs")
        assert site.soc.bank("bank").trust == "recovering"
        assert not site.soc.trusted("bank")
        assert site.soc.recovery_ready == (minute == 11)
        await site.fallback.async_evaluate(now)
        state = site.authority.state
        assert state is not None and state.fallback.active
        # The test clock outruns the add-on heartbeat, so only the SoC cause is pinned here.
        assert ("soc_integrity" in state.fallback.causes) == (minute != 11)
    # No fallback schedule or fresh plan was offered, so no device write was due.
    assert writes(native_transport) == []


@pytest.mark.parametrize("site", [{"split_banks": True, "policy": {
    "soc_failure_threshold": 1, "soc_recovery_minutes": 2,
}}], indirect=True)
async def test_one_bank_requests_fallback_but_every_bank_must_recover(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    for minute in range(3):
        tick(site, freezer, minute, inv_b=50, pack=None)
    assert site.soc.trusted("bank_b")
    assert not site.soc.fallback_requested
    tick(site, freezer, 3, inv=None, inv_b=50, pack=None)
    assert site.soc.trusted("bank_b")
    assert site.soc.fallback_requested
    state = site.authority.state
    assert state is not None
    assert await site.authority.async_save(state.model_copy(update={"fallback": FallbackState(
        active=True, causes=("soc_integrity",), entered_at=datetime.now(UTC),
    )}))
    for minute in (4, 5):
        tick(site, freezer, minute, inv_b=None, pack=None)
        assert not site.soc.recovery_ready
    tick(site, freezer, 6, inv_b=50, pack=None)
    assert not site.soc.recovery_ready
    tick(site, freezer, 7, inv_b=50, pack=None)
    assert not site.soc.recovery_ready
    # The unmapped bank still uses the inverter monitor's elapsed recovery rule.
    tick(site, freezer, 8, inv_b=50, pack=None)
    assert site.soc.recovery_ready
    assert writes(native_transport) == []


async def test_disagreement_counts_before_packs_are_eligible_to_lead(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    for minute in range(4):
        tick(site, freezer, minute, pack=53.1)
        assert site.soc.bank("bank").value == 50
        assert site.soc.trusted("bank")
    tick(site, freezer, 4, pack=53.1)
    assert site.soc.bank("bank").reason == "disagreement"
    assert writes(native_transport) == []


@pytest.mark.parametrize("site", [{"policy": {"soc_failure_threshold": 2}}], indirect=True)
async def test_disagreement_counts_as_no_trusted_source_for_fallback(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    for minute in range(5):
        tick(site, freezer, minute, pack=53.1)
        assert not site.soc.fallback_requested
    assert site.soc.disagreement("bank")
    tick(site, freezer, 5, pack=53.1)
    assert site.soc.fallback_requested
    assert writes(native_transport) == []


@pytest.mark.parametrize("prior", ["warming", "leading", "disagreement", "recovering"])
async def test_reload_discards_pack_history_but_not_durable_fallback(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
    prior: str, aioclient_mock: AiohttpClientMocker,
) -> None:
    if prior == "recovering":
        state = site.authority.state
        assert state is not None
        assert await site.authority.async_save(state.model_copy(update={"fallback": FallbackState(
            active=True, causes=("soc_integrity",), entered_at=NOW,
        )}))
    for minute in range({"leading": 10, "disagreement": 5}.get(prior, 9)):
        tick(site, freezer, minute, pack=53.1 if prior == "disagreement" else 51)
    if prior == "disagreement":
        assert site.soc.bank("bank").reason == "disagreement"
    elif prior == "recovering":
        assert site.soc.bank("bank").trust == "recovering"
        assert not site.soc.recovery_ready
    else:
        assert site.soc.bank("bank").value == (51 if prior == "leading" else 50)
    freezer.move_to(NOW + timedelta(minutes=11))
    aioclient_mock.clear_requests()
    peer = peer_body(active="retired")
    peer["legacy_overlay"] = {"inv1": False}
    aioclient_mock.post(URL, json=peer)
    assert await site.hass.config_entries.async_reload(site.entry.entry_id)
    await site.hass.async_block_till_done()
    reloaded: SparkCoordinator = site.entry.runtime_data
    assert reloaded is not site
    settled(reloaded.native)
    tick(reloaded, freezer, 12, pack=53.1 if prior == "disagreement" else 51)
    assert reloaded.soc.bank("bank").value == 50
    if prior == "disagreement":
        assert not reloaded.soc.disagreement("bank")
    if prior == "recovering":
        assert reloaded.soc.bank("bank").trust == "recovering"
        assert not reloaded.soc.recovery_ready
    else:
        assert reloaded.soc.trusted("bank")
    assert writes(native_transport) == []


async def test_changing_the_pack_mapping_restarts_the_lead_wait(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, aioclient_mock: AiohttpClientMocker,
    native_transport: FakeSolisDevice,
) -> None:
    """Batch review of #968 (D5): any mapping change makes the inverter lead until a new streak."""
    for minute in range(10):
        tick(site, freezer, minute)
    assert site.soc.source_in_use("bank") == "packs"
    now = datetime.now(UTC)
    aioclient_mock.clear_requests()
    peer = peer_body(active="retired")
    peer["legacy_overlay"] = {"inv1": False}
    aioclient_mock.post(URL, json={**peer, "session_id": site.entry.data["session_id"],
                                  "loop_tick": now.isoformat()})
    await set_mapping(site.hass, site.entry, BANK.model_copy(update={"packs": (
        PACK.model_copy(update={"max_age_s": 90}),
    )}))
    reloaded: SparkCoordinator = site.entry.runtime_data
    assert reloaded is not site
    settled(reloaded.native)
    # The reload's own observation at the reload minute is the new streak's first
    # tick, so the inverter leads for the remaining nine ticks of the wait.
    for minute in range(10, 18):
        now = tick(reloaded, freezer, minute)
        assert reloaded.soc.source_in_use("bank") == "inverter"
        assert reloaded.soc.bank("bank") == BankTrust(50, now, "trusted", "ok")
    now = tick(reloaded, freezer, 18)
    assert reloaded.soc.source_in_use("bank") == "packs"
    assert reloaded.soc.bank("bank") == BankTrust(51, now, "trusted", "ok")
    assert writes(native_transport) == []


async def attempt(c: SparkCoordinator, path: str, *, addon_ok: bool = True,
                  target: float = 80, sequence: int = 3) -> IntentResult:
    state = c.authority.state
    assert state is not None
    if path == "entity-current":
        return await owner_current(c, "inv1", 20)
    if path == "entity-time":
        return await c.writes.async_entity("inv1", "charge", [23, 30], epoch=state.epoch, offset=0)
    if path == "guard":
        return await guard(c, {"inv1": 20})
    now = datetime.now(UTC)
    if path == "export":
        intents = [*charge_intents(), window_intent(soc={
            "ok": addon_ok, "soc_pct": 60.0, "observed_at": now.isoformat(),
        })]
    elif path == "dated":
        intents = [dated(NOW + timedelta(hours=1), NOW + timedelta(hours=2))]
    elif path == "handover":
        start = now.replace(second=0, microsecond=0)
        intents = [dated(start, start + timedelta(minutes=30), target_soc_pct=target)]
    elif path == "slot":
        intents = [charge_intents(current=10)[0]]
    else:
        plan = command(c, current=20).model_copy(update={"sequence": sequence})
        return (await c._async_dispatch_command(plan)).intents[0]
    result = await c._async_dispatch_command(apply_command(c, intents, sequence=sequence))
    return result.intents[-1]


async def prepare_window(c: SparkCoordinator, transport: FakeSolisDevice,
                         monkeypatch: pytest.MonkeyPatch, path: str, now: datetime) -> None:
    if path in ("dated", "export", "handover"):
        trusted_evidence(c)
        set_clock(c, now)
    if path == "export":
        await arm(c)
        # The requested charge half is resident; the export SoC refusal need not change it.
        transport.set_holding(43141, [200])
        transport.set_holding(43143, [23, 30, 5, 30, 0, 0, 0, 0])
    if path == "handover":
        monkeypatch.setattr(c, "counted_api_version", 6)
        c.hass.config_entries.async_update_entry(c.entry, options={
            **c.entry.options, "dispatch_handover": True,
        })
        report_dispatch(c)
        transport.set_holding(43007, [222])
        state = c.authority.state
        assert state is not None
        inverter = c.native.inverters["inv1"]
        assert await c.authority.async_save(state.model_copy(update={"holds": (HoldRecord(
            cause="dispatch", started_at=now, confirmed=True, device=hold_device(inverter),
            trusted_end=NOW + timedelta(hours=3),
        ),)}))
        result = await c._async_dispatch_command(command(c, current=10))
        assert result.intents[0].outcome == "unchanged"


@pytest.mark.parametrize(("path", "address", "refusal"), [
    ("plan", 43141, "untrusted_soc"), ("guard", 43141, "untrusted_soc"),
    ("slot", 43143, "untrusted_soc"), ("entity-current", 43141, "untrusted_soc"),
    ("entity-time", 43143, "untrusted_soc"), ("dated", 43153, "untrusted_soc"),
    ("export", 43143, "untrusted_soc"), ("handover", 43007, "hold_active"),
])
@pytest.mark.parametrize("source", ["inverter", "packs", "neither"])
async def test_every_soc_write_gate_uses_the_same_bank_view(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
    path: str, address: int, refusal: str, source: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for minute in range(10):
        tick(site, freezer, minute, pack=51 if source == "packs" else None)
    if not path.startswith("entity-"):
        await optimise(site)
    now = datetime.now(UTC)
    await prepare_window(site, native_transport, monkeypatch, path, now)
    if source != "inverter":
        battery(site, now, None)  # live invalid SoC, gateway and other registers still readable
        # The device itself reports the invalid SoC too, so a scheduled poll that lands before
        # the write reads the same (CI once polled the fake's default 0 % here).
        native_transport.input[33139] = 101
    native_transport.traffic.clear()
    result = await attempt(site, path)
    if source == "neither":
        assert writes(native_transport) == []
        assert (result.outcome, result.reason) == ("refused", refusal)
    else:
        # The grouped slot apply also verifies the already-zero unused slots.
        expected = "unchanged" if path == "slot" else "applied"
        assert (result.outcome, result.reason) == (expected, None)
        assert address in {register for register, _ in writes(native_transport)}
        if path == "handover":
            assert native_transport.holding[43007] == 190


@pytest.mark.parametrize(("fault", "reason"), [
    ("disconnected", "read_only"), ("unvalidated", "read_only"),
    ("hub-conflict", "modbus_hub_conflict"),
])
async def test_device_refusals_outrank_trusted_packs(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
    fault: str, reason: str, modbus: Any,
) -> None:
    await optimise(site)
    for minute in range(10):
        tick(site, freezer, minute)
    if fault == "disconnected":
        native_transport.connected = False
    elif fault == "unvalidated":
        native_transport.set_identity(model=0x27)
        await site.async_reprobe("inv1")
    else:
        install(site, modbus, "yaml")
    native_transport.traffic.clear()
    result = await attempt(site, "plan")
    assert writes(native_transport) == []
    assert (result.outcome, result.reason) == ("refused", reason)
    assert site.soc.trusted("bank")


@pytest.mark.parametrize("site", [{}, {"mapping": BANK.model_copy(update={
    "packs": (PACK.model_copy(update={"max_age_s": 300}),),
}), "policy": {"soc_max_report_age_minutes": 1}}], indirect=True,
                         ids=["pack-limit", "policy-limit"])
@pytest.mark.parametrize("age", [59, 61])
async def test_write_between_ticks_checks_pack_report_age_without_switching_source(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
    age: int,
) -> None:
    await optimise(site)
    for minute in range(9):
        tick(site, freezer, minute)
    # Keep the inverter younger than either age limit, even after the pack expires.
    reported = NOW + timedelta(minutes=8, seconds=55)
    freezer.move_to(reported)
    packs(site.hass, 51)
    tick(site, freezer, 9, report=False)
    assert site.soc.bank("bank") == BankTrust(51, reported, "trusted", "ok")
    freezer.move_to(reported + timedelta(seconds=age))
    result = await attempt(site, "plan")
    if age == 59:
        assert (result.outcome, result.reason) == ("applied", None)
        assert writes(native_transport) == [(43141, (200,))]
    else:
        assert writes(native_transport) == []
        assert (result.outcome, result.reason) == ("refused", "untrusted_soc")
        assert site.soc.bank("bank").reason == "stale"
    assert site.soc.inverter_view("bank").trust == "trusted"


async def test_live_pack_report_cannot_promote_packs_before_the_next_tick(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    await optimise(site)
    for minute in range(9):
        tick(site, freezer, minute)
    freezer.tick(timedelta(seconds=30))
    packs(site.hass, 51)
    battery(site, datetime.now(UTC), None)
    result = await attempt(site, "plan")
    assert writes(native_transport) == []
    assert (result.outcome, result.reason) == ("refused", "untrusted_soc")
    tick(site, freezer, 9, inv=None)
    result = await attempt(site, "plan", sequence=4)
    assert (result.outcome, result.reason) == ("applied", None)
    assert writes(native_transport) == [(43141, (200,))]


@pytest.mark.parametrize(("path", "reason"), [("export", "untrusted_soc"),
                                              ("handover", "hold_active")])
async def test_pack_trust_does_not_replace_export_plan_soc_or_handover_target(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
    path: str, reason: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for minute in range(10):
        now = tick(site, freezer, minute)
    await optimise(site)
    await prepare_window(site, native_transport, monkeypatch, path, now)
    native_transport.traffic.clear()
    # 51% is exactly at target minus margin; the inverter's 50% would pass.
    result = await attempt(site, path, addon_ok=False, target=53)
    assert writes(native_transport) == []
    assert (result.outcome, result.reason) == ("refused", reason)
    assert site.soc.bank("bank") == BankTrust(51, now, "trusted", "ok")


async def test_live_rejected_jump_does_not_seed_recalibration(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    await optimise(site)
    for minute in range(10):
        tick(site, freezer, minute, pack=50.01)
    freezer.tick(timedelta(seconds=30))
    packs(site.hass, 52.99)
    for _ in range(2):
        result = await attempt(site, "plan")
        assert writes(native_transport) == []
        assert (result.outcome, result.reason) == ("refused", "untrusted_soc")
    assert site.soc.bank("bank").reason == "implausible"
    tick(site, freezer, 10, inv=None, pack=52.99)
    # The first counted read of the jump is still rejected. It cannot keep packs leading.
    assert not site.soc.trusted("bank")
    assert writes(native_transport) == []


@pytest.mark.parametrize("site", [{"two_units": True}], indirect=True)
async def test_mapped_packs_do_not_open_multi_inverter_bank(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    for minute in range(12):
        tick(site, freezer, minute)
    result = await owner_current(site, "inv1", 20)
    assert writes(native_transport) == []
    assert (result.outcome, result.reason) == ("refused", "untrusted_soc")
    assert site.soc.bank("bank") == BankTrust()
    assert not site.soc.fallback_requested


@pytest.mark.parametrize("gate", ["pending", "unverified", "addon", "no-authority"])
async def test_losing_soc_gate_masks_packs_without_reading_ha_states(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
    gate: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for minute in range(10):
        now = tick(site, freezer, minute)
    assert site.soc.bank("bank") == BankTrust(51, now, "trusted", "ok")
    if gate == "pending":
        site.ownership.owner = "pending_integration"
    elif gate == "unverified":
        site.ownership.verified = False
    elif gate == "addon":
        site.ownership.owner = "addon"
    else:
        monkeypatch.setattr(type(site.authority), "state", property(lambda self: None))
    states_type = type(site.hass.states)
    with patch.object(states_type, "get", autospec=True, side_effect=states_type.get) as get:
        site.soc.observe(now + timedelta(minutes=1))
        assert site.soc.bank("bank") == BankTrust()
        assert site.soc.source_in_use("bank") is None
        assert not site.soc.disagreement("bank")
        assert not site.soc.fallback_requested
        assert not site.soc.recovery_ready
    assert get.call_args_list == []
    assert writes(native_transport) == []


@pytest.mark.parametrize("site", [{"mapping": TWO_PACKS}], indirect=True)
async def test_pack_led_bank_uses_oldest_live_soc_report(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    for minute in range(10):
        now = tick(site, freezer, minute, pack=50, other=52)
    freezer.tick(timedelta(seconds=5))
    site.hass.states.async_set(PACK.soc_entity, "51", {"unit_of_measurement": "%"})
    assert site.soc.bank("bank") == BankTrust(51.75, now, "trusted", "ok")
    assert writes(native_transport) == []


def heartbeat_reply(site: SparkCoordinator, now: datetime, version: int) -> dict[str, Any]:
    return {
        **peer_body(active="retired", version=version), "session_id": site.entry.data["session_id"],
        "loop_tick": now.isoformat(),
    }


@pytest.mark.parametrize("site", [{"mapping": TWO_PACKS}], indirect=True)
async def test_v10_pack_soc_and_v8_downgrade(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, aioclient_mock: AiohttpClientMocker,
) -> None:
    """A v8 add-on: the v10 features degrade, and an older peer gets neither block."""
    for minute in range(10):
        tick(site, freezer, minute, pack=50, other=52)
    oldest = tick(site, freezer, 10, inv=None, pack=50, other=52)
    now = oldest + timedelta(seconds=5)
    freezer.move_to(now)
    site.hass.states.async_set(PACK.soc_entity, "51", {"unit_of_measurement": "%"})

    async def respond(_method: str, _url: Any, data: Any) -> AiohttpClientMockResponse:
        if data["api_version"] >= 9:
            return AiohttpClientMockResponse("post", YarlURL(URL), status=409,
                                            json=fixture("version_refusal_v8"))
        return AiohttpClientMockResponse("post", YarlURL(URL), json=heartbeat_reply(site, now, 8))

    aioclient_mock.clear_requests()
    aioclient_mock.post(URL, side_effect=respond)
    await site.async_refresh()
    v10, v8 = [call[2] for call in aioclient_mock.mock_calls if call[0] == "POST"]
    assert (v10["api_version"], v8["api_version"]) == (10, 8)
    assert v10["banks"][0]["soc"] == {
        "value": 51.75, "read_at": oldest.isoformat(), "trust": "trusted", "reason": "ok",
    }
    assert v10["pack_telemetry"]["bank"]["source"] == "packs"
    assert v10["cell_safety"]["bank"]["state"] == "unavailable"
    assert v8["banks"][0]["soc"]["trust"] == "untrusted"
    assert v8["banks"][0]["soc"]["value"] is None
    assert "pack_telemetry" not in v8 and "cell_safety" not in v8
    assert site.connected and site.counted_api_version == 8


async def test_v9_snapshot_sends_disagreement(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, aioclient_mock: AiohttpClientMocker,
) -> None:
    for minute in range(5):
        now = tick(site, freezer, minute, pack=53.1)
    aioclient_mock.clear_requests()
    aioclient_mock.post(URL, json=heartbeat_reply(site, now, 9))
    await site.async_refresh()
    [body] = [call[2] for call in aioclient_mock.mock_calls if call[0] == "POST"]
    assert body["banks"][0]["soc"] == {
        "value": None, "read_at": None, "trust": "untrusted", "reason": "disagreement",
    }
    block = body["pack_telemetry"]["bank"]
    assert block["source"] is None and block["reason"] == "disagreement"


async def test_v9_pack_block_carries_the_recovering_bank_trust(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, aioclient_mock: AiohttpClientMocker,
    native_transport: FakeSolisDevice,
) -> None:
    """Batch review of #968 (A): a pack-led bank in soc_integrity recovery says so on the wire."""
    state = site.authority.state
    assert state is not None
    assert await site.authority.async_save(state.model_copy(update={"fallback": FallbackState(
        active=True, causes=("soc_integrity",), entered_at=NOW,
    )}))
    for minute in range(10):
        now = tick(site, freezer, minute)
    assert site.soc.source_in_use("bank") == "packs"
    assert site.soc.bank("bank").trust == "recovering"
    aioclient_mock.clear_requests()
    aioclient_mock.post(URL, json=heartbeat_reply(site, now, 9))
    await site.async_refresh()
    [body] = [call[2] for call in aioclient_mock.mock_calls if call[0] == "POST"]
    block = body["pack_telemetry"]["bank"]
    assert (block["source"], block["trust"], block["reason"]) == ("packs", "recovering", "ok")
    assert body["banks"][0]["soc"]["trust"] == "recovering"
    assert writes(native_transport) == []


async def test_v8_snapshot_keeps_the_inverter_while_packs_lead_and_it_is_healthy(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    """Batch review of #968 (D3): below v9 a healthy inverter stays the peer's own trusted value."""
    for minute in range(11):
        now = tick(site, freezer, minute)
    assert site.soc.source_in_use("bank") == "packs"
    assert site.soc.bank("bank").value == 51
    v8 = site.soc.snapshot(8)[0]["soc"]
    assert v8 == {"value": 50, "read_at": now.isoformat(), "trust": "trusted", "reason": "ok"}
    v9 = site.soc.snapshot(9)[0]["soc"]
    assert isinstance(v9, dict)
    assert (v9["value"], v9["trust"], v9["reason"]) == (51, "trusted", "ok")
    assert writes(native_transport) == []


@pytest.mark.parametrize("site", [{"mapping": TWO_PACKS}], indirect=True)
async def test_v9_snapshot_projects_live_pack_readings(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, aioclient_mock: AiohttpClientMocker,
) -> None:
    tick(site, freezer, 0, other=52)
    now = NOW + timedelta(seconds=61)
    freezer.move_to(now)
    battery(site, now, 50)
    packs(site.hass, 51, current=3)
    aioclient_mock.clear_requests()
    aioclient_mock.post(URL, json=heartbeat_reply(site, now, 9))
    await site.async_refresh()
    [body] = [call[2] for call in aioclient_mock.mock_calls if call[0] == "POST"]
    golden = fixture("pack_telemetry_v9")
    golden["bank"]["packs"]["pack_a"]["read_at"] = now.isoformat()
    golden["bank"]["packs"]["pack_b"]["read_at"] = NOW.isoformat()
    assert body["pack_telemetry"] == golden
    assert site.counted_api_version == 9


@pytest.mark.parametrize("gate", ["pending", "addon", "no-authority", "unverified"])
async def test_v9_snapshot_masks_pack_block_outside_ownership_gate(
    site: SparkCoordinator, gate: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if gate == "pending":
        site.ownership.owner = "pending_integration"
    elif gate == "addon":
        site.ownership.owner = "addon"
    elif gate == "unverified":
        site.ownership.verified = False
    else:
        monkeypatch.setattr(type(site.authority), "state", property(lambda self: None))
    snapshot: dict[str, Any] = {"api_version": 9}
    with patch.object(site.packs, "banks", wraps=site.packs.banks) as read:
        site._ownership_snapshot(snapshot)
    assert read.call_args_list == []
    assert "pack_telemetry" not in snapshot


@pytest.mark.parametrize(("site", "broken"), [
    ({"mapping": None}, False), ({}, True),
], indirect=["site"])
async def test_v9_heartbeat_counts_with_no_pack_block(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, aioclient_mock: AiohttpClientMocker,
    broken: bool,
) -> None:
    now = tick(site, freezer, 0)
    aioclient_mock.clear_requests()
    aioclient_mock.post(URL, json=heartbeat_reply(site, now, 9))
    if broken:
        with patch.object(site, "_pack_telemetry_snapshot", side_effect=ValueError) as build:
            await site.async_refresh()
        assert build.called
    else:
        await site.async_refresh()
    [body] = [call[2] for call in aioclient_mock.mock_calls if call[0] == "POST"]
    assert "pack_telemetry" not in body
    assert body["banks"][0]["soc"]["trust"] == "trusted"
    assert site.counted_api_version == 9


async def test_missed_minute_tick_ends_the_pack_lead(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    """Review of #972: fresh pack reports never stand in for a missed minute tick."""
    await optimise(site)
    for minute in range(10):
        tick(site, freezer, minute)
    assert site.soc.source_in_use("bank") == "packs"
    assert site.soc.trusted("bank")
    # Two minutes later, with fresh pack reports but no observation in between.
    freezer.move_to(NOW + timedelta(minutes=11))
    packs(site.hass, 51)
    view = site.soc.bank("bank")
    assert (view.trust, view.reason) == ("untrusted", "stale")
    result = await attempt(site, "plan")
    assert (result.outcome, result.reason) == ("refused", "untrusted_soc")
    assert writes(native_transport) == []


@pytest.mark.parametrize("site", [{"policy": {"soc_failure_threshold": 2,
                                              "soc_recovery_minutes": 4}}], indirect=True)
async def test_inverter_monitor_clock_never_vetoes_bank_recovery(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory,
) -> None:
    """Review of #972: a bank with packs recovers by its own count, not the inverter monitor's."""
    await optimise(site)
    for minute in range(2):
        now = tick(site, freezer, minute, inv=None, pack=None)
        await site.fallback.async_evaluate(now)
    state = site.authority.state
    assert state is not None and "soc_integrity" in state.fallback.causes
    now = tick(site, freezer, 2, pack=None)
    # The fallback cause is active, but it never blocks the inverter monitor of a bank with packs.
    assert site.soc.monitors["bank"].view.trust == "trusted"
    assert not site.soc.monitors["bank"].fallback_requested
    assert site.soc.bank("bank").trust == "recovering"


# --- display (#974): the bank sensors stay the inverter.s and name the source in use ----------


async def test_bank_soc_sensor_keeps_the_inverter_figure_while_packs_lead(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    soc_sensor = BankSoC(site, "bank")
    trust_sensor = BankSocTrust(site, "bank")
    for minute in range(10):
        now = tick(site, freezer, minute)
        # The sensor decodes the inverter's register; only the bank view carries the packs.
        assert soc_sensor.native_value == 50
        assert trust_sensor.extra_state_attributes == (
            {"reason": "ok", "source": "packs"} if minute == 9
            else {"reason": "ok", "source": "inverter"})
    now = tick(site, freezer, 10)
    assert site.soc.bank("bank") == BankTrust(51, now, "trusted", "ok")
    assert soc_sensor.native_value == 50
    assert trust_sensor.native_value == "trusted"
    assert trust_sensor.extra_state_attributes == {"reason": "ok", "source": "packs"}
    assert writes(native_transport) == []


async def test_trust_sensor_names_no_source_while_disagreement_latches(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
) -> None:
    trust_sensor = BankSocTrust(site, "bank")
    for minute in range(5):
        tick(site, freezer, minute, pack=53.1)
    tick(site, freezer, 5, pack=53.1)
    assert site.soc.bank("bank").reason == "disagreement"
    assert trust_sensor.native_value == "untrusted"
    assert trust_sensor.extra_state_attributes == {"reason": "disagreement", "source": None}
    assert writes(native_transport) == []


@pytest.mark.parametrize("gate", ["unverified", "no-authority"])
async def test_trust_sensor_source_is_masked_when_the_soc_gate_closes(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory, native_transport: FakeSolisDevice,
    gate: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for minute in range(10):
        tick(site, freezer, minute)
    sensor = BankSocTrust(site, "bank")
    assert sensor.extra_state_attributes == {"reason": "ok", "source": "packs"}
    if gate == "unverified":
        site.ownership.verified = False
    else:
        monkeypatch.setattr(type(site.authority), "state", property(lambda self: None))
    assert sensor.extra_state_attributes == {"reason": "unavailable", "source": None}
    assert writes(native_transport) == []


@pytest.mark.parametrize("site", [{"policy": {"soc_failure_threshold": 2,
                                              "soc_recovery_minutes": 4}}], indirect=True)
async def test_v8_snapshot_keeps_the_inverter_monitors_old_recovery(
    site: SparkCoordinator, freezer: FrozenDateTimeFactory,
) -> None:
    """Batch review of #968: below v9 a peer sees the inverter exactly as before packs existed."""
    await optimise(site)
    for minute in range(2):
        tick(site, freezer, minute, inv=None, pack=None)
    tick(site, freezer, 2, pack=None)
    # Before #968 the inverter monitor held recovery after its own failures.
    soc = site.soc.snapshot(8)[0]["soc"]
    assert isinstance(soc, dict) and soc["trust"] == "recovering"
    assert not site.soc.trusted("bank")
