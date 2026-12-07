"""GET api/status at the route seam: shape, masking, applied and wording invariants.

Every request goes through ``build_app`` in its ingress configuration with a
stub ``AppState``; the route is information only, so no test here may reach a
device, the authority store's writers, settings or facts.
"""

import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from ha_spark.api.contract import AuthorityInputs, plan_summary
from ha_spark.api.native_apply import snapshot_soc
from ha_spark.api.server import AppState
from ha_spark.api.snapshot_v4 import Authority, BankSoc, Fallback
from ha_spark.api.status_view import SocProjection, soc_block, soc_reason
from ha_spark.authority import authority_view
from ha_spark.daemon_channel import DaemonChannel
from ha_spark.energy.plan_view import _SOC_MASKED
from ha_spark.energy.soc_integrity import SocStatus
from tests.api_helpers import owner_client
from tests.authority_helpers import seed_settings
from tests.native_helpers import native_link
from tests.test_api import _plan, _soc
from tests.test_owner_mode import settings_at
from tests.test_plan_timeline import stored_run
from tests.test_ui_preview import fixture_payload
from tests.test_ui_preview import scenarios as fixture_scenarios

NOW = datetime(2026, 10, 24, 23, 0, tzinfo=UTC)
MASKED = _SOC_MASKED


def freeze_now(monkeypatch: pytest.MonkeyPatch, moment: datetime = NOW) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)

    monkeypatch.setattr("ha_spark.api.server.datetime", Clock)


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    freeze_now(monkeypatch)


def status_state(tmp_path: Path, **extra: object) -> AppState:
    settings = settings_at(tmp_path)
    service = seed_settings(tmp_path, settings=settings)
    state = AppState(service.settings, tmp_path / "options.json", settings_service=service)
    for name, value in extra.items():
        setattr(state, name, value)
    return state


def authority_executor(view: dict) -> AsyncMock:
    executor = AsyncMock(spec=DaemonChannel)
    executor.authority_status = lambda: dict(view)
    executor.authority_inputs = lambda: AuthorityInputs(None, False, False)
    return executor


OBSERVE_VIEW = {**authority_view(None, known=False), "mode": "observe", "epoch": 1}


def charged_state(tmp_path: Path, **extra: object) -> AppState:
    """A trusted plan charging inside its window, as the daemon would store it."""
    state = status_state(tmp_path, **extra)
    state.executor = authority_executor(OBSERVE_VIEW)
    state.plan = _plan()
    state.plan_at = NOW
    state.soc_observation_ok = True
    state.soc_projection = SocProjection(SocStatus.OK, 40.0, NOW)
    return state


def native_state(tmp_path: Path, *, received: datetime = NOW) -> AppState:
    """An integration-owned site with a live trusted snapshot."""
    settings = settings_at(tmp_path)
    service = seed_settings(tmp_path, settings=settings)
    # A real channel wires native_status, so the mode comes from the snapshot.
    executor = DaemonChannel(settings)
    executor.authority = None
    state = AppState(service.settings, tmp_path / "options.json", executor=executor,
                     settings_service=service)
    link = native_link(state.settings)
    reading = link.v4.banks[0].soc
    assert reading is not None
    state.integration_link = replace(
        link, received_at=received,
        snapshot=link.snapshot.model_copy(update={"sent_at": received}),
        v4=replace(
            link.v4,
            banks=(BankSoc(id=link.v4.banks[0].id, soc=reading.model_copy(update={
                "value": 30.0, "read_at": received,
            })),),
            authority=Authority(
                mode="observe", epoch=7, store_identity="example_store", transition=None,
                manual_session=None, fallback=Fallback(active=False, causes=()),
                store_state="ok",
            ),
        ),
    )
    measurement = snapshot_soc(state.integration_link, NOW, state.settings)
    state.soc_projection = SocProjection.from_measurement(measurement)
    state.soc_observation_ok = measurement.ok
    state.plan = _plan()
    state.plan_at = NOW
    return state


def get_status(state: AppState) -> dict:
    with owner_client(state) as client:
        response = client.get("/api/status")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()


# --- shape --------------------------------------------------------------------------------------


def test_status_shape_and_field_names(tmp_path: Path) -> None:
    state = charged_state(tmp_path)
    payload = get_status(state)
    assert payload.keys() == {"plan", "soc", "link", "mode"}
    assert payload["plan"].keys() == {
        "now", "next", "applied", "fallback", "soc_trusted", "generated_at",
    }
    assert payload["plan"]["now"].keys() == {"action", "sentence"}
    assert payload["plan"]["next"].keys() == {"at", "action", "sentence"}
    assert payload["plan"]["applied"] is True
    assert payload["plan"]["fallback"] is None
    assert payload["plan"]["soc_trusted"] is True
    assert payload["plan"]["generated_at"] == NOW.isoformat()
    assert payload["soc"].keys() == {"status", "pct", "age_s", "reason"}
    assert payload["soc"] == {"status": "ok", "pct": 40.0, "age_s": 0, "reason": None}
    assert payload["mode"].keys() == {"operating_mode", "authority"}
    # The link view and mode facts are the same ones /api/health serves.
    with owner_client(state) as client:
        health = client.get("/api/health").json()
    assert payload["link"] == health["integration_link"]
    assert payload["mode"]["operating_mode"] == health["operating_mode"]
    assert payload["mode"]["authority"] == health["authority"]


def test_status_null_plan_with_no_plan_yet(tmp_path: Path) -> None:
    payload = get_status(status_state(tmp_path))
    assert payload["plan"] is None
    assert payload["soc"] == {"status": None, "pct": None, "age_s": None, "reason": None}


def test_status_reads_in_memory_state_only(tmp_path: Path) -> None:
    state = charged_state(tmp_path)
    before = (state.plan, state.plan_at, state.soc_observation_ok, state.soc_projection,
              state.guard_limited)
    get_status(state)
    assert (state.plan, state.plan_at, state.soc_observation_ok, state.soc_projection,
            state.guard_limited) == before


def test_status_is_503_in_configuration_repair(tmp_path: Path) -> None:
    state = charged_state(tmp_path)
    state.settings_service.repair = ["invalid configuration"]
    with owner_client(state) as client:
        response = client.get("/api/status")
    assert response.status_code == 503
    assert response.json() == {"error": "configuration_repair"}


# --- wording: one source -------------------------------------------------------------------------


def test_trusted_now_next_is_byte_identical_to_plan_summary(tmp_path: Path) -> None:
    state = charged_state(tmp_path, guard_limited=True)
    payload = get_status(state)
    # The same inputs the heartbeat's plan_summary uses for the sentences:
    # the plan, its store time, the observation verdict, the store's holds and
    # the guard verdict. An unknown store has no holds, like the stub state.
    summary = plan_summary(
        api_version=5, session_id="test", built_at=NOW, loop_tick=None,
        plan=state.plan, plan_at=state.plan_at, soc_observation_ok=True,
        settings=state.settings, authority=AuthorityInputs(None, False, False),
        guard_limited=True,
    )
    plan = summary["plan"]
    assert payload["plan"]["now"]["sentence"] == plan["status"]["reason"]
    assert payload["plan"]["next"]["sentence"] == plan["next_change"]["reason"]
    assert payload["plan"]["next"]["at"] == plan["next_change"]["at"]
    # A guard-limited charge names the guard in the shared sentence.
    assert payload["plan"]["now"]["sentence"].endswith("Charging limited by the supply guard.")


def test_guard_limited_sentence_never_appears_without_the_guard(tmp_path: Path) -> None:
    payload = get_status(charged_state(tmp_path))
    assert "supply guard" not in json.dumps(payload)


def test_trusted_now_next_matches_plan_summary_for_the_stored_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    moment = datetime(2026, 10, 25, 1, 10, tzinfo=UTC)
    freeze_now(monkeypatch, moment)
    state = status_state(tmp_path)
    run = stored_run()
    state.set_plan(run.run.plan, run)
    state.soc_observation_ok = True
    state.soc_projection = SocProjection(SocStatus.OK, 40.0, moment)
    payload = get_status(state)
    summary = plan_summary(
        api_version=5, session_id="test", built_at=moment, loop_tick=None,
        plan=state.plan, plan_at=state.plan_at, soc_observation_ok=True,
        settings=state.settings, authority=AuthorityInputs(None, False, False),
    )
    plan = summary["plan"]
    assert payload["plan"]["now"]["sentence"] == plan["status"]["reason"]
    if plan["next_change"] is None:
        assert payload["plan"]["next"] is None
    else:
        assert payload["plan"]["next"]["sentence"] == plan["next_change"]["reason"]


# --- masking: untrusted SoC hides figures in the payload -----------------------------------------


def test_failed_observation_masks_the_trusted_plan_figures(tmp_path: Path) -> None:
    # The plan was computed while trusted, then the next observation failed.
    state = charged_state(tmp_path)
    state.soc_observation_ok = False
    state.soc_projection = SocProjection(SocStatus.STALE, None, NOW)
    payload = get_status(state)
    assert payload["plan"]["soc_trusted"] is False
    assert payload["plan"]["now"]["sentence"] == MASKED
    assert payload["plan"]["next"]["sentence"] == MASKED
    assert payload["soc"]["pct"] is None
    assert payload["soc"]["reason"] == "SoC report is stale"
    text = json.dumps(payload)
    assert "Charging 9.6 kWh to reach 90% by 05:30." not in text
    assert "9.6" not in text
    assert "90%" not in text


def test_native_untrusted_reading_with_a_value_is_never_shown(tmp_path: Path) -> None:
    state = native_state(tmp_path)
    reading = state.integration_link.v4.banks[0].soc
    assert reading is not None
    untrusted = reading.model_copy(update={"value": 61.5, "trust": "untrusted", "reason": "ok"})
    state.integration_link = replace(
        state.integration_link,
        v4=replace(state.integration_link.v4, banks=(
            BankSoc(id=state.integration_link.v4.banks[0].id, soc=untrusted),)),
    )
    # The daemon's projection, as the scheduler stores it from the same check.
    measurement = snapshot_soc(state.integration_link, NOW, state.settings)
    assert measurement.status == SocStatus.IMPLAUSIBLE and measurement.value == 61.5
    state.soc_projection = SocProjection.from_measurement(measurement)
    state.soc_observation_ok = measurement.ok
    payload = get_status(state)
    assert payload["soc"] == {
        "status": "implausible", "pct": None, "age_s": 0,
        "reason": "SoC disagrees with battery energy flow",
    }
    assert payload["plan"]["soc_trusted"] is False
    assert payload["plan"]["now"]["sentence"] == MASKED
    assert payload["link"]["native_soc_pct"] is None
    assert "61.5" not in json.dumps(payload)


def test_masked_sentences_come_from_one_fixed_line() -> None:
    assert MASKED == "SoC is not trusted, so the plan's figures are hidden."


# --- the SoC projection and its invariants -------------------------------------------------------


def test_trusted_plan_implies_an_ok_soc_reading(tmp_path: Path) -> None:
    payload = get_status(charged_state(tmp_path))
    assert payload["plan"]["soc_trusted"] is True
    assert payload["soc"]["status"] == "ok"
    assert payload["soc"]["pct"] is not None


def test_soc_age_is_the_request_time_age_of_the_check(tmp_path: Path) -> None:
    state = charged_state(tmp_path)
    state.soc_projection = SocProjection(SocStatus.OK, 40.0, NOW - timedelta(seconds=90))
    assert get_status(state)["soc"]["age_s"] == 90


def test_soc_pct_is_withheld_when_the_native_link_is_not_connected(tmp_path: Path) -> None:
    connected = get_status(native_state(tmp_path))
    assert connected["soc"]["pct"] == 30.0
    assert connected["plan"]["applied"] is True
    stale = get_status(native_state(tmp_path, received=NOW - timedelta(seconds=200)))
    assert stale["soc"]["pct"] is None
    assert stale["soc"]["status"] == "unavailable"
    assert stale["plan"]["applied"] is False


def test_add_on_owned_never_connected_is_not_greyed(tmp_path: Path) -> None:
    payload = get_status(charged_state(tmp_path))
    assert payload["link"]["authority_owner"] == "addon"
    assert payload["link"]["state"] == "never_connected"
    assert payload["plan"]["applied"] is True


@pytest.mark.parametrize("status,reason", [
    ("stale", "SoC report is stale"),
    ("implausible", "SoC disagrees with battery energy flow"),
    ("unavailable", "SoC sensor unavailable"),
])
def test_soc_reason_uses_the_one_source_table(status: str, reason: str) -> None:
    assert soc_reason(status) == reason
    assert soc_reason("ok") is None
    assert soc_reason(None) is None


def test_unknown_soc_status_gets_one_fixed_sentence() -> None:
    assert soc_reason("future_status_code") == "The battery reading could not be trusted."


def test_soc_block_gates_the_native_percentage_in_python() -> None:
    projection = SocProjection(SocStatus.OK, 55.0, NOW)
    assert soc_block(projection, now=NOW, authority_owner="integration",
                    link_state="connected")["pct"] == 55.0
    assert soc_block(projection, now=NOW, authority_owner="integration",
                     link_state="unreachable")["pct"] is None
    assert soc_block(projection, now=NOW, authority_owner="addon",
                     link_state="never_connected")["pct"] == 55.0


# --- applied and fallback -------------------------------------------------------------------------


def test_applied_is_false_when_authority_is_unknown(tmp_path: Path) -> None:
    state = charged_state(tmp_path)
    state.executor = authority_executor(authority_view(None, known=False))
    payload = get_status(state)
    assert payload["mode"]["operating_mode"] == "authority_unknown"
    assert payload["plan"]["applied"] is False


def test_applied_is_false_when_the_authority_save_failed(tmp_path: Path) -> None:
    # The mode is still the one on disk, but a failed save means the gate
    # refuses every write: never shown as applied (AppState.agent_mode treats
    # a failed save as unknown authority).
    state = charged_state(tmp_path)
    state.executor = authority_executor({**OBSERVE_VIEW, "mode": "optimise",
                                       "save_failed": True})
    payload = get_status(state)
    assert payload["mode"]["operating_mode"] == "optimise"
    assert payload["mode"]["authority"]["save_failed"] is True
    assert payload["plan"]["applied"] is False


@pytest.mark.parametrize("owner", ["pending_integration", "pending_addon"])
def test_applied_is_false_while_the_ownership_handshake_is_pending(
    tmp_path: Path, owner: str,
) -> None:
    # The handshake is not settled, so nothing can be applied whatever the
    # stored mode says; the same predicate agent_mode uses.
    state = charged_state(tmp_path)
    link = native_link(state.settings)
    state.integration_link = replace(link, v4=replace(link.v4, owner=owner))
    payload = get_status(state)
    assert payload["link"]["authority_owner"] == owner
    assert payload["plan"]["applied"] is False


def test_applied_is_false_for_an_unknown_link_owner(tmp_path: Path) -> None:
    # An owner word outside the settled pair is never read as applied.
    state = charged_state(tmp_path)
    link = native_link(state.settings)
    state.integration_link = replace(link, v4=replace(link.v4, owner="unknown"))
    payload = get_status(state)
    assert payload["link"]["authority_owner"] == "unknown"
    assert payload["plan"]["applied"] is False


def test_fallback_causes_are_copied_as_codes(tmp_path: Path) -> None:
    state = charged_state(tmp_path)
    view = {**authority_view(None, known=False), "mode": "optimise",
            "fallback": {"active": True, "causes": ["soc_integrity"]}}
    state.executor = authority_executor(view)
    payload = get_status(state)
    assert payload["plan"]["fallback"] == {"causes": ["soc_integrity"]}
    assert payload["plan"]["applied"] is True


def test_no_raw_state_or_entity_text_reaches_the_payload(tmp_path: Path) -> None:
    state = charged_state(tmp_path)
    canary = replace(_soc(40.0), raw_state="PRIVATE-RAW-STATE",
                     energy_reason="PRIVATE-ENERGY-REASON")
    state.plan = replace(state.plan, soc=canary)
    payload = get_status(state)
    text = json.dumps(payload)
    assert "PRIVATE-RAW-STATE" not in text
    assert "PRIVATE-ENERGY-REASON" not in text
    assert "sensor." not in text


# --- render fixtures stay self-consistent ---------------------------------------------------------


@pytest.mark.parametrize("scenario", fixture_scenarios())
def test_status_fixtures_are_self_consistent(scenario: str) -> None:
    status = fixture_payload(scenario, "status")
    soc, plan, link = status["soc"], status["plan"], status["link"]
    if soc["status"] != "ok":
        # An untrusted reading: no number, a one-source reason, a masked plan.
        assert soc["pct"] is None
        assert soc["reason"] is not None
        if plan is not None:
            assert plan["soc_trusted"] is False
            assert plan["now"]["sentence"] == MASKED
            assert plan["next"] is None or plan["next"]["sentence"] == MASKED
            assert re.search(r"\d", plan["now"]["sentence"]) is None
    if link["authority_owner"] == "integration" and link["state"] != "connected":
        # Native SoC is shown only while connected and ok, in both blocks.
        assert soc["pct"] is None
        assert link["native_soc_pct"] is None
    if plan is not None:
        # Nothing is applied under unknown authority, a failed authority save, an
        # unsettled ownership handshake or a link out of touch; the payload rule.
        authority = status["mode"]["authority"]
        expected_applied = (
            status["mode"]["operating_mode"] in ("observe", "protect", "optimise")
            and authority.get("save_failed") is not True
            and link["authority_owner"] in ("addon", "integration")
            and not (link["authority_owner"] == "integration"
                     and link["state"] != "connected")
        )
        assert plan["applied"] is expected_applied
        if plan["fallback"] is not None and "soc_integrity" in plan["fallback"]["causes"]:
            # A SoC-integrity fallback goes with an untrusted reading.
            assert soc["status"] != "ok"
            assert plan["soc_trusted"] is False
