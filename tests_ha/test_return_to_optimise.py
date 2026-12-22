"""A manual session re-enters Optimise only on the entry conditions (#1041)."""
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import Context
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.ha_spark import notify_target
from custom_components.ha_spark.authority_store import AuthorityState, FallbackState, ManualSession
from custom_components.ha_spark.channel import async_post_result
from custom_components.ha_spark.commands import CommandResult
from custom_components.ha_spark.coordinator import SparkCoordinator
from custom_components.ha_spark.native import NativeDevices
from custom_components.ha_spark.solis_frames import Reading
from custom_components.ha_spark.transitions import (
    RETURN_MAY_LACK,
    Preconditions,
    TransitionDecision,
    TransitionRequest,
    propose_transition,
    return_refused_message,
)
from tests_ha.fake_solis import FakeSolisDevice
from tests_ha.test_native_fallback import (
    fallback_site,
    frame,
    hass_config_dir,
    hass_storage,
    optimise,
)
from tests_ha.test_native_transitions import NOW, state
from tests_ha.test_polling import URL, fixture

__all__ = ["fallback_site", "hass_config_dir", "hass_storage"]

CONDITIONS = tuple(f.name for f in fields(Preconditions))
READY = Preconditions(**dict.fromkeys(CONDITIONS, True))
UTC_ZONE = ZoneInfo("UTC")


def lacking(name: str) -> Preconditions:
    return replace(READY, **{name: False})


def session(started: str, return_to: str) -> AuthorityState:
    return state(started).model_copy(update={
        "manual_session": ManualSession.model_validate({"return_to": return_to})})


# --- the proposal ------------------------------------------------------------


def test_the_return_rule() -> None:
    """The owner's rule: what the owner sets up is still needed, what comes and goes is not."""
    assert set(CONDITIONS) - RETURN_MAY_LACK == {
        "evidence_configured", "limits_confirmed", "fallback_valid"}
    assert RETURN_MAY_LACK < set(CONDITIONS)


@pytest.mark.parametrize("started", ["protect", "optimise"])
@pytest.mark.parametrize("name", CONDITIONS)
def test_choosing_optimise_asks_what_a_direct_entry_asks(started: str, name: str) -> None:
    request = TransitionRequest(target="optimise")
    direct = propose_transition(state("protect"), request, lacking(name), now=NOW)
    changed = propose_transition(session(started, "protect"), request, lacking(name), now=NOW)
    assert direct.reasons == (name,)
    assert changed == direct and changed.state is None


def test_choosing_optimise_with_every_condition_changes_only_the_return() -> None:
    before = session("protect", "protect")
    after = propose_transition(before, TransitionRequest(target="optimise"), READY, now=NOW).state
    assert after is not None and after.manual_session is not None
    assert after.manual_session.return_to == "optimise"
    assert (after.committed_mode, after.transition, after.epoch) == ("protect", None, 2)


@pytest.mark.parametrize("name", CONDITIONS)
def test_session_from_protect_ends_in_protect_without_any_one_condition(name: str) -> None:
    before = session("protect", "optimise")
    ended = propose_transition(before, TransitionRequest(target="resume"), lacking(name), now=NOW)
    assert ended.refusal is None and ended.reasons == (name,)
    assert ended.state is not None and ended.state.manual_session is None
    assert ended.state.committed_mode == "protect" and ended.state.epoch == 2
    assert ended.state.transition is not None
    assert ended.state.transition.target == "protect"
    # The steps of any return to Protect: no fallback schedule, no plan.
    assert ended.state.transition.steps == ("evaluate_protection",)


@pytest.mark.parametrize("name", CONDITIONS)
@pytest.mark.parametrize("causes", [(), ("soc_integrity",)])
def test_session_from_optimise_returns_without_what_optimise_copes_with(
    name: str, causes: tuple[str, ...],
) -> None:
    before = session("optimise", "optimise").model_copy(update={
        "fallback": FallbackState.model_validate({"active": bool(causes), "causes": causes})})
    ended = propose_transition(before, TransitionRequest(target="resume"), lacking(name), now=NOW)
    assert ended.refusal is None
    assert ended.state is not None and ended.state.manual_session is None
    assert ended.state.transition is not None
    if name in RETURN_MAY_LACK:
        assert ended.reasons == () and ended.state.committed_mode == "optimise"
        assert ended.state.transition.steps == (
            ("write_fallback",) if causes else ("verify_fresh_plan",))
    else:
        assert ended.reasons == (name,) and ended.state.committed_mode == "protect"
        assert ended.state.transition.steps == ("evaluate_protection",)


@pytest.mark.parametrize("started", ["protect", "optimise"])
@pytest.mark.parametrize("target", ["protect", "observe", "resume"])
def test_nothing_asked_of_a_way_out(started: str, target: str) -> None:
    """Toward Protect or Observe, or ending the session, no condition is looked at."""
    before = session(started, "protect" if target == "resume" else "optimise")
    request = TransitionRequest.model_validate({"target": target})
    nothing = propose_transition(before, request, Preconditions(), now=NOW)
    assert nothing.refusal is None and nothing.reasons == ()
    assert nothing == propose_transition(before, request, READY, now=NOW)


def test_the_notice_names_every_missing_condition() -> None:
    messages = {return_refused_message((name,)) for name in CONDITIONS}
    assert len(messages) == len(CONDITIONS)
    both = return_refused_message(("fallback_valid", "live_session"))
    assert ("the fallback charging schedule is missing or invalid; "
            "the add-on is not connected.") in both


# --- the controller, on the real conditions ----------------------------------


@pytest.fixture
def notices(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []

    def record(hass: Any, entry: Any, *, notification_id: str, title: str, message: str) -> None:
        if notification_id == "ha_spark_return_to_optimise":
            sent.append(message)

    monkeypatch.setattr(notify_target, "async_notice", record)
    # The one-second poll would refresh readings a test has set.
    monkeypatch.setattr(NativeDevices, "async_poll", AsyncMock())
    return sent


async def request(c: SparkCoordinator, target: str) -> Any:
    return await c.control.async_request(
        TransitionRequest.model_validate({"target": target}),
        now=datetime.now(UTC), zone=UTC_ZONE)


async def start_session(c: SparkCoordinator, started: str, return_to: str, *,
                        deadline: datetime | None = None) -> None:
    current = c.authority.state
    assert current is not None
    assert await c.authority.async_save(current.model_copy(update={
        "committed_mode": started, "transition": None, "manual_session": ManualSession(
            return_to="optimise" if return_to == "optimise" else "protect",
            deadline=deadline)}))


def drop_schedule(c: SparkCoordinator) -> dict[str, Any]:
    kept = dict(c.entry.options)
    c.hass.config_entries.async_update_entry(
        c.entry, options={k: v for k, v in kept.items() if k != "fallback"})
    return kept


def set_permission(c: SparkCoordinator, words: tuple[int, ...] | None,
                   *, age: timedelta = timedelta(0)) -> None:
    """The last poll of the frame that holds the grid-charge permission; None is a failed one."""
    c.native.readings["inv1"]["input_33132"] = Reading(datetime.now(UTC) - age, words, 0)


def writes(transport: FakeSolisDevice) -> list[Any]:
    return [t for t in transport.traffic if t.op == "write"]


async def test_refused_choice_changes_nothing(
    fallback_site: SparkCoordinator, native_transport: FakeSolisDevice,  # noqa: F811
    notices: list[str],
) -> None:
    c = fallback_site
    await start_session(c, "protect", "protect")
    drop_schedule(c)
    before = c.authority.state
    refused = await request(c, "optimise")
    assert refused.refusal == "preconditions_unmet" and refused.reasons == ("fallback_valid",)
    assert c.authority.state == before
    assert not notices and not writes(native_transport)


async def test_expiry_goes_to_protect_once_and_stays_there(
    fallback_site: SparkCoordinator, native_transport: FakeSolisDevice,  # noqa: F811
    notices: list[str], freezer: FrozenDateTimeFactory,
) -> None:
    c = fallback_site
    deadline = datetime.now(UTC) + timedelta(seconds=30)
    await start_session(c, "protect", "protect", deadline=deadline)
    assert (await request(c, "optimise")).refusal is None
    kept = drop_schedule(c)
    freezer.move_to(deadline)
    await c.control.async_expire(now=deadline, zone=UTC_ZONE)
    ended = c.authority.state
    assert ended is not None and ended.manual_session is None and ended.transition is None
    assert ended.committed_mode == "protect"
    assert len(notices) == 1 and "fallback charging schedule" in notices[0]
    # The condition comes back: nothing re-enters Optimise, and nothing is said twice.
    c.hass.config_entries.async_update_entry(c.entry, options=kept)
    for _ in range(3):
        freezer.tick(timedelta(seconds=30))
        await c.control.async_expire(now=datetime.now(UTC), zone=UTC_ZONE)
        await c.control.async_retry()
    assert c.authority.state == ended
    assert len(notices) == 1 and not writes(native_transport)


async def test_expiry_with_the_addon_gone_follows_where_the_session_started(
    fallback_site: SparkCoordinator, notices: list[str],  # noqa: F811
) -> None:
    c = fallback_site
    await optimise(c)
    for started, ends_in in (("optimise", "optimise"), ("protect", "protect")):
        now = datetime.now(UTC)
        await start_session(c, started, "optimise", deadline=now)
        c._clear_deadline()
        c._expire(now)
        await c.control.async_expire(now=now, zone=UTC_ZONE)
        ended = c.authority.state
        assert ended is not None and ended.manual_session is None
        assert ended.committed_mode == ends_in
        if ends_in == "optimise":
            assert not notices
            # What replaces the plan there is fallback, on the ordinary tick.
            await c.fallback.async_evaluate(now)
            assert c.authority.state is not None
            assert c.authority.state.fallback.causes == ("addon_liveness",)
            assert c.fallback.in_force()
    assert len(notices) == 1 and "the add-on is not connected" in notices[0]


@pytest.mark.parametrize(("started", "schedule", "ends_in"), [
    ("optimise", True, "optimise"), ("optimise", False, "protect"), ("protect", True, "protect"),
])
async def test_deadline_passed_while_home_assistant_was_down(
    fallback_site: SparkCoordinator, native_transport: FakeSolisDevice,  # noqa: F811
    aioclient_mock: AiohttpClientMocker, notices: list[str], freezer: FrozenDateTimeFactory,
    started: str, schedule: bool, ends_in: str,
) -> None:
    """A real entry reload: no add-on report has arrived, so only stored facts are known."""
    c = fallback_site
    hass, entry = c.hass, c.entry
    await start_session(c, started, "optimise", deadline=datetime.now(UTC) + timedelta(minutes=1))
    if not schedule:
        drop_schedule(c)
    assert await hass.config_entries.async_unload(entry.entry_id)
    freezer.tick(timedelta(minutes=10))
    aioclient_mock.clear_requests()
    aioclient_mock.post(URL, exc=aiohttp.ClientError())
    native_transport.traffic.clear()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    c = entry.runtime_data
    assert c.control.startup_complete
    ended = c.authority.state
    assert ended is not None and ended.manual_session is None
    assert ended.committed_mode == ends_in
    if ends_in == "optimise":
        assert not notices
    elif schedule:
        assert len(notices) == 1 and "an inverter is not validated" in notices[0]
        assert "the add-on is not connected" in notices[0]
    else:
        assert len(notices) == 1 and "fallback charging schedule" in notices[0]
        assert "the add-on is not connected" not in notices[0]
    assert not writes(native_transport)


@pytest.mark.parametrize(("words", "age"), [
    (None, 0), (frame(permission=0), 0), (frame(), 61),
])
async def test_grid_charge_permission_counts_except_when_returning_from_optimise(
    fallback_site: SparkCoordinator, notices: list[str],  # noqa: F811
    words: tuple[int, ...] | None, age: int,
) -> None:
    """A failed poll, a permission that is off, or an old read."""
    c = fallback_site
    set_permission(c, words, age=timedelta(seconds=age))
    assert "grid_charge_permitted" in c.control.preconditions().unmet(optimise=True)
    assert "fallback_valid" not in c.control.preconditions().unmet(optimise=True)
    await start_session(c, "optimise", "optimise")
    assert (await request(c, "resume")).state.committed_mode == "optimise"
    assert not notices
    await start_session(c, "protect", "optimise")
    assert (await request(c, "resume")).state.committed_mode == "protect"
    assert len(notices) == 1 and "grid-charge permission is off or couldn't be read" in notices[0]
    assert "schedule" not in notices[0]
    # A direct entry is refused for the same reason, as it was before the two were split.
    # (Ending in Protect looks at the holds, which reads the frame again.)
    set_permission(c, words, age=timedelta(seconds=age))
    direct = await request(c, "optimise")
    assert direct.refusal == "preconditions_unmet"
    assert "grid_charge_permitted" in direct.reasons


async def test_failed_save_gives_no_notice_until_the_move_is_saved(
    fallback_site: SparkCoordinator, notices: list[str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = fallback_site
    now = datetime.now(UTC)
    await start_session(c, "protect", "optimise", deadline=now)
    drop_schedule(c)
    with monkeypatch.context() as failing:
        failing.setattr(c.authority, "async_save", AsyncMock(return_value=False))
        for _ in range(2):
            await c.control.async_expire(now=now, zone=UTC_ZONE)
    assert not notices
    assert c.authority.state is not None and c.authority.state.manual_session is not None
    await c.control.async_expire(now=now, zone=UTC_ZONE)
    assert c.authority.state is not None and c.authority.state.manual_session is None
    assert len(notices) == 1


async def test_entering_optimise_withdraws_the_notice(
    fallback_site: SparkCoordinator, notices: list[str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = fallback_site
    withdrawn: list[str] = []
    monkeypatch.setattr(notify_target, "async_dismiss",
                        lambda hass, notification_id: withdrawn.append(notification_id))
    await start_session(c, "protect", "optimise")
    kept = drop_schedule(c)
    await request(c, "resume")
    assert len(notices) == 1 and "ha_spark_return_to_optimise" not in withdrawn
    c.hass.config_entries.async_update_entry(c.entry, options=kept)
    assert (await request(c, "optimise")).refusal is None
    assert withdrawn.count("ha_spark_return_to_optimise") == 1 and len(notices) == 1


async def test_resume_service_ends_the_session_even_if_the_notice_fails(
    fallback_site: SparkCoordinator, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    hass_admin_user: Any, caplog: pytest.LogCaptureFixture,
) -> None:
    c = fallback_site
    await start_session(c, "protect", "optimise")
    drop_schedule(c)
    tried: list[tuple[str, ...]] = []

    def fail(decision: TransitionDecision) -> None:
        tried.append(decision.reasons)
        raise RuntimeError("raw text")

    monkeypatch.setattr(c.control, "return_notice", fail)
    await c.hass.services.async_call("ha_spark", "resume_control", {}, blocking=True,
                                     context=Context(user_id=hass_admin_user.id))
    ended = c.authority.state
    assert ended is not None and ended.manual_session is None and ended.transition is None
    assert ended.committed_mode == "protect" and tried == [("fallback_valid",)]
    assert "Notice about returning to Optimise failed" in caplog.text
    assert "raw text" not in caplog.text


# --- the names on the wire ---------------------------------------------------


def test_every_condition_has_a_name_on_the_wire() -> None:
    assert tuple(fixture("command_result_unmet")["reasons"]) == CONDITIONS


@pytest.mark.parametrize("older_addon", [False, True])
@pytest.mark.parametrize(("reasons", "older"), [
    (["grid_charge_permitted", "live_session"], ["fallback_valid", "live_session"]),
    (["fallback_valid", "grid_charge_permitted"], ["fallback_valid"]),
])
async def test_an_older_addon_is_told_in_words_it_knows(
    fallback_site: SparkCoordinator, aioclient_mock: AiohttpClientMocker,  # noqa: F811
    older_addon: bool, reasons: list[str], older: list[str],
) -> None:
    """0.51.2 answers 400 to a reason it doesn't know, and keeps the command pending."""
    url = URL.replace("heartbeat", "commands/result")
    sent: list[list[str]] = []

    async def answer(method: str, where: Any, data: Any) -> AiohttpClientMockResponse:
        sent.append(data["reasons"])
        refused = older_addon and "grid_charge_permitted" in data["reasons"]
        return AiohttpClientMockResponse(
            "post", where, status=400 if refused else 200,
            json={"error": "invalid command request"} if refused else {"accepted": True})

    aioclient_mock.post(url, side_effect=answer)
    result = CommandResult.model_validate({
        "session_id": "addon", "sequence": 1, "outcome": "refused",
        "reason": "preconditions_unmet", "reasons": reasons})
    assert await async_post_result(
        async_get_clientsession(fallback_site.hass), url=url, token="test-token", result=result)
    assert sent == ([reasons, older] if older_addon else [reasons])


async def test_a_lost_post_is_not_repeated_for_other_results(
    fallback_site: SparkCoordinator, aioclient_mock: AiohttpClientMocker,  # noqa: F811
) -> None:
    url = URL.replace("heartbeat", "commands/result")
    aioclient_mock.post(url, status=400, json={})
    before = aioclient_mock.call_count
    result = CommandResult.model_validate({
        "session_id": "addon", "sequence": 1, "outcome": "refused",
        "reason": "preconditions_unmet", "reasons": ["fallback_valid"]})
    assert not await async_post_result(
        async_get_clientsession(fallback_site.hass), url=url, token="test-token", result=result)
    assert aioclient_mock.call_count == before + 1
