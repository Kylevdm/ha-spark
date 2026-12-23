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
from ha_spark.api.snapshot_v4 import (
    Authority,
    BankCellSafety,
    BankPackTelemetry,
    BankSoc,
    Fallback,
    PackTelemetry,
)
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


def trusted_pack(soc: float, capacity_ah: float = 100.0) -> PackTelemetry:
    return PackTelemetry(
        trust="trusted", reason="ok", read_at=NOW.isoformat(), age_s=0.0,
        soc_pct=soc, voltage_v=51.5, current_a=3.0,
        max_cell_v=3.3, min_cell_v=3.2, capacity_ah=capacity_ah,
    )


UNTRUSTED_PACK = PackTelemetry(
    trust="untrusted", reason="stale",
    read_at=(NOW - timedelta(seconds=61)).isoformat(),
    age_s=61.0, soc_pct=None, voltage_v=None, current_a=None,
    max_cell_v=None, min_cell_v=None, capacity_ah=300.0,
)


def pack_block() -> BankPackTelemetry:
    """The inverter leads while the packs wait: one trusted, one stale pack."""
    return BankPackTelemetry(
        source="inverter", trust="trusted", reason="ok",
        packs={"pack_a": trusted_pack(31.0), "pack_b": UNTRUSTED_PACK},
    )


def pack_state(
    tmp_path: Path, *, received: datetime = NOW, block: BankPackTelemetry | None = None,
) -> AppState:
    """An integration-owned site whose v9 snapshot carries pack telemetry."""
    state = native_state(tmp_path, received=received)
    link = state.integration_link
    state.integration_link = replace(
        link, v4=replace(link.v4, pack_telemetry={"bank": block or pack_block()}),
    )
    return state


def cell_state(
    tmp_path: Path, *, received: datetime = NOW,
    block: dict[str, BankCellSafety] | None = None,
    reason: str | None = None,
) -> AppState:
    """An integration-owned site carrying v10 cell safety."""
    state = native_state(tmp_path, received=received)
    link = state.integration_link
    safety = block if block is not None else {
        "bank": BankCellSafety(
            state="stopped", reason="cell_high", since=NOW.isoformat(),
            end="2026-10-24T23:35:00+00:00", pack_id="pack_a", cell_v=3.66,
        ),
        "bank_b": BankCellSafety(state="watching"),
    }
    state.integration_link = replace(
        link, v4=replace(link.v4, cell_safety=safety, cell_safety_reason=reason),
    )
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
        "now", "next", "later", "target_pct", "applied", "fallback", "soc_trusted", "generated_at",
    }
    assert payload["plan"]["now"].keys() == {"action", "sentence"}
    assert payload["plan"]["next"].keys() == {"at", "action", "sentence"}
    assert payload["plan"]["later"].keys() == {"at", "action", "sentence"}
    assert payload["plan"]["target_pct"] == 90.0
    assert payload["plan"]["applied"] is True
    assert payload["plan"]["fallback"] is None
    assert payload["plan"]["soc_trusted"] is True
    assert payload["plan"]["generated_at"] == NOW.isoformat()
    assert payload["soc"].keys() == {"status", "pct", "age_s", "reason", "min_pct"}
    assert payload["soc"] == {
        "status": "ok", "pct": 40.0, "age_s": 0, "reason": None, "min_pct": 20.0,
    }
    assert payload["mode"].keys() == {"operating_mode", "authority"}
    # The link view and mode facts are the same ones /api/health serves.
    with owner_client(state) as client:
        health = client.get("/api/health").json()
    assert payload["link"] == health["integration_link"]
    assert payload["mode"]["operating_mode"] == health["operating_mode"]
    assert payload["mode"]["authority"] == health["authority"]


def test_status_null_plan_with_no_plan_yet(tmp_path: Path) -> None:
    state = status_state(tmp_path)
    state.settings = state.settings.model_copy(update={"min_soc": 15.0})
    payload = get_status(state)
    assert payload["plan"] is None
    # The minimum is the setting as it stands now, not a plan's figure.
    assert payload["soc"] == {
        "status": None, "pct": None, "age_s": None, "reason": None, "min_pct": 15.0,
    }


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


def test_later_stays_out_of_the_plan_summary(tmp_path: Path) -> None:
    state = charged_state(tmp_path)
    assert get_status(state)["plan"]["later"] is not None
    summary = plan_summary(
        api_version=10, session_id="test", built_at=NOW, loop_tick=None,
        plan=state.plan, plan_at=state.plan_at, soc_observation_ok=True,
        settings=state.settings, authority=AuthorityInputs(None, False, False),
    )
    plan = summary["plan"]
    assert plan.keys() == {
        "computed_at", "soc_trusted", "charge_needed_kwh", "target_soc_pct",
        "forecast_load_kwh", "solar_forecast_kwh", "deficit_kwh", "planned_cost_gbp",
        "baseline_cost_gbp", "status", "next_change",
    }
    assert plan["status"].keys() == {
        "action", "reason", "model", "strategy", "soc_status", "soc_reason",
        "export_soc_needed_pct", "export_soc_needed_at",
    }
    assert plan["next_change"].keys() == {"at", "action", "reason"}
    assert plan["status"]["reason"] == "Charging 9.6 kWh to reach 90% by 05:30."
    assert plan["next_change"]["reason"] == "Nothing to charge, export or hold right now."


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


@pytest.mark.parametrize("untrusted", ["plan", "observation"])
def test_untrusted_soc_masks_a_charge_in_later_and_the_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, untrusted: str,
) -> None:
    moment = datetime(2026, 10, 24, 12, tzinfo=UTC)
    freeze_now(monkeypatch, moment)
    state = charged_state(tmp_path)
    state.plan_at = moment
    state.soc_projection = SocProjection(SocStatus.OK, 40.0, moment)
    # Held now, idle from 13:00, then the overnight charge.
    state.plan = replace(state.plan, charge_intent=replace(
        state.plan.charge_intent, holds=((moment, moment + timedelta(hours=1)),)))
    trusted = get_status(state)["plan"]
    assert [trusted[key]["action"] for key in ("now", "next", "later")] == [
        "hold", "idle", "charge"]
    assert trusted["later"]["sentence"] == "Charging 9.6 kWh to reach 90% by 05:30."
    assert trusted["target_pct"] == 90.0
    if untrusted == "plan":
        state.plan = replace(state.plan, soc=replace(state.plan.soc, status=SocStatus.STALE))
    else:
        state.soc_observation_ok = False
        state.soc_projection = SocProjection(SocStatus.STALE, None, moment)
    payload = get_status(state)
    plan = payload["plan"]
    assert plan["target_pct"] is None
    assert plan["later"] == {
        "at": trusted["later"]["at"], "action": "charge", "sentence": MASKED,
    }
    text = json.dumps(payload)
    assert "9.6" not in text and "90" not in text


def with_reading(state: AppState, **update: object) -> None:
    """Replace the current snapshot's bank reading; the last minute's check stays."""
    link = state.integration_link
    bank = link.v4.banks[0]
    state.integration_link = replace(link, v4=replace(link.v4, banks=(
        BankSoc(id=bank.id, soc=bank.soc.model_copy(update=update)),)))


@pytest.mark.parametrize(("update", "status", "reason"), [
    ({"trust": "untrusted", "reason": "disagreement"}, "disagreement", "SoC sources disagree"),
    ({"trust": "untrusted", "reason": "stale"}, "stale", "SoC report is stale"),
    ({"trust": "recovering"}, "implausible", "SoC disagrees with battery energy flow"),
])
def test_an_untrusted_current_snapshot_hides_the_last_good_figure(
    tmp_path: Path, update: dict[str, object], status: str, reason: str,
) -> None:
    state = native_state(tmp_path)
    with_reading(state, value=37.4)
    state.soc_projection = SocProjection(SocStatus.OK, 37.4, NOW)
    charged = charged_state(tmp_path)
    state.plan, state.plan_at, state.soc_observation_ok = charged.plan, charged.plan_at, True
    before = get_status(state)
    assert before["soc"]["pct"] == 37.4
    assert before["plan"]["target_pct"] == 90.0 and "9.6 kWh" in before["plan"]["now"]["sentence"]
    with_reading(state, **update)
    payload = get_status(state)
    # The last check still says ok, so only the snapshot can hide the plan's figures.
    assert state.soc_observation_ok is True
    plan = payload["plan"]
    assert plan["soc_trusted"] is False and plan["target_pct"] is None
    assert {plan[key]["sentence"] for key in ("now", "next", "later") if plan[key]} == {MASKED}
    assert "9.6" not in json.dumps(payload) and "90%" not in json.dumps(payload)
    assert payload["soc"] == {
        "status": status, "pct": None, "age_s": 0, "reason": reason, "min_pct": 20.0,
    }
    assert payload["link"]["native_soc_pct"] is None
    assert "37.4" not in json.dumps(payload)


def test_a_trusted_current_snapshot_never_shows_a_figure_the_check_hid(tmp_path: Path) -> None:
    state = native_state(tmp_path)
    state.soc_projection = SocProjection(SocStatus.STALE, None, NOW)
    state.soc_observation_ok = False
    soc = get_status(state)["soc"]
    assert (soc["status"], soc["pct"], soc["reason"]) == ("stale", None, "SoC report is stale")


def test_a_disconnected_link_keeps_the_last_checks_status(tmp_path: Path) -> None:
    state = native_state(tmp_path, received=NOW - timedelta(seconds=200))
    state.soc_projection = SocProjection(SocStatus.OK, 30.0, NOW)
    soc = get_status(state)["soc"]
    assert (soc["status"], soc["pct"], soc["reason"]) == ("ok", None, None)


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
        "reason": "SoC disagrees with battery energy flow", "min_pct": 20.0,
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
                    link_state="connected", native_status="ok")["pct"] == 55.0
    assert soc_block(projection, now=NOW, authority_owner="integration",
                     link_state="unreachable", native_status="ok")["pct"] is None
    assert soc_block(projection, now=NOW, authority_owner="addon",
                     link_state="never_connected", native_status="unavailable")["pct"] == 55.0
    # A connected integration has no say on a site the add-on owns.
    assert soc_block(projection, now=NOW, authority_owner="addon",
                     link_state="connected", native_status="unavailable")["pct"] == 55.0


# --- pack telemetry rows (#974) -------------------------------------------------------------------


def test_pack_rows_show_the_source_and_each_packs_own_readings(tmp_path: Path) -> None:
    payload = get_status(pack_state(tmp_path))
    # The SoC row keeps the bank measurement; packs never replace it.
    assert payload["soc"]["pct"] == 30.0
    bank = payload["link"]["pack_telemetry"]["bank"]
    assert bank["source"] == "inverter"
    assert bank["reason"] is None  # Trusted: no failure sentence.
    assert bank["packs"]["pack_a"] == {
        "trust": "trusted", "reason": "ok", "age_s": 0,
        "soc_pct": 31.0, "voltage_v": 51.5, "current_a": 3.0,
        "max_cell_v": 3.3, "min_cell_v": 3.2, "capacity_ah": 100.0,
    }
    untrusted = bank["packs"]["pack_b"]
    assert (untrusted["trust"], untrusted["reason"], untrusted["age_s"]) == (
        "untrusted", "stale", 61)
    assert all(untrusted[key] is None for key in (
        "soc_pct", "voltage_v", "current_a", "max_cell_v", "min_cell_v"))
    assert "sensor." not in json.dumps(payload)


def test_payload_names_the_packs_once_they_lead(tmp_path: Path) -> None:
    block = BankPackTelemetry(
        source="packs", trust="trusted", reason="ok",
        packs={"pack_a": trusted_pack(31.0), "pack_b": trusted_pack(33.0, 300.0)},
    )
    payload = get_status(pack_state(tmp_path, block=block))
    bank = payload["link"]["pack_telemetry"]["bank"]
    assert bank["source"] == "packs"
    assert bank["reason"] is None


def test_a_recovering_bank_names_no_source_and_keeps_its_trust(tmp_path: Path) -> None:
    """Batch review of #968 (A): a recovering bank rides its trust through to Home."""
    block = pack_block().model_copy(update={"source": "packs", "trust": "recovering"})
    payload = get_status(pack_state(tmp_path, block=block))
    bank = payload["link"]["pack_telemetry"]["bank"]
    assert (bank["source"], bank["trust"], bank["reason"]) == ("packs", "recovering", None)


def test_a_trusted_pack_still_shows_while_the_bank_soc_is_untrusted(
    tmp_path: Path,
) -> None:
    state = pack_state(tmp_path, block=pack_block().model_copy(update={
        "source": None, "trust": "untrusted", "reason": "disagreement",
    }))
    link = state.integration_link
    reading = link.v4.banks[0].soc
    assert reading is not None
    state.integration_link = replace(link, v4=replace(link.v4, banks=(
        BankSoc(id=link.v4.banks[0].id, soc=reading.model_copy(update={
            "value": None, "trust": "untrusted", "reason": "disagreement"})),),
    ))
    measurement = snapshot_soc(state.integration_link, NOW, state.settings)
    state.soc_projection = SocProjection.from_measurement(measurement)
    state.soc_observation_ok = measurement.ok
    payload = get_status(state)
    assert payload["soc"]["pct"] is None
    bank = payload["link"]["pack_telemetry"]["bank"]
    assert bank["reason"] == "SoC sources disagree"
    # A trusted pack's own reading is that pack's, never a bank figure.
    assert bank["packs"]["pack_a"]["soc_pct"] == 31.0


@pytest.mark.parametrize(("reason", "sentence"), [
    ("ok", None),
    ("disagreement", "SoC sources disagree"),
    ("stale", "SoC report is stale"),
])
def test_bank_reason_becomes_the_one_source_sentence(
    tmp_path: Path, reason: str, sentence: str | None,
) -> None:
    state = pack_state(tmp_path, block=pack_block().model_copy(update={
        "source": None, "reason": reason,
    }))
    payload = get_status(state)
    assert payload["link"]["pack_telemetry"]["bank"]["reason"] == sentence


def test_pack_rows_are_null_when_the_link_is_not_connected(tmp_path: Path) -> None:
    payload = get_status(pack_state(tmp_path, received=NOW - timedelta(seconds=200)))
    assert payload["link"]["state"] == "unreachable"
    assert payload["link"]["pack_telemetry"] is None
    assert payload["soc"]["pct"] is None


# --- cell safety rows (#996 D8) ------------------------------------------------------------------


def test_cell_safety_rows_show_each_bank_sentence(tmp_path: Path) -> None:
    payload = get_status(cell_state(tmp_path))
    safety = payload["link"]["cell_safety"]
    assert safety == {
        "bank": {
            "state": "stopped",
            "sentence": "Charging stopped until 00:35: a cell in pack pack_a reached 3.66 V.",
            "warn": True,
        },
        "bank_b": {"state": "watching", "sentence": "Watching the battery cells.", "warn": False},
    }
    for bank in safety.values():
        assert set(bank) == {"state", "sentence", "warn"}
    assert "pack_id" not in json.dumps(payload) and "cell_v" not in json.dumps(payload)


def test_cell_safety_uses_the_household_clock(tmp_path: Path) -> None:
    state = cell_state(tmp_path)
    state.settings = state.settings.model_copy(update={"timezone": "Asia/Tokyo"})
    payload = get_status(state)
    assert payload["link"]["cell_safety"]["bank"]["sentence"] == (
        "Charging stopped until 08:35: a cell in pack pack_a reached 3.66 V."
    )


def test_cell_safety_is_null_when_the_link_is_not_connected(tmp_path: Path) -> None:
    payload = get_status(cell_state(tmp_path, received=NOW - timedelta(seconds=200)))
    assert payload["link"]["state"] == "unreachable"
    assert payload["link"]["cell_safety"] is None
    assert "Charging stopped" not in json.dumps(payload)
    assert "Watching the battery cells" not in json.dumps(payload)


def test_a_rejected_cell_block_hides_only_its_row(tmp_path: Path) -> None:
    state = cell_state(tmp_path, reason="invalid_cell_safety")
    link = state.integration_link
    state.integration_link = replace(
        link, v4=replace(link.v4, cell_safety=None,
                         pack_telemetry={"bank": pack_block()}),
    )
    payload = get_status(state)
    assert payload["link"]["cell_safety"] is None
    assert payload["link"]["pack_telemetry"]["bank"]["packs"]["pack_a"]["soc_pct"] == 31.0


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
    assert soc["min_pct"] == 20
    if plan is not None:
        assert (plan["target_pct"] is not None) is plan["soc_trusted"]
        if plan["later"] is not None:
            assert plan["next"] is not None and plan["later"]["at"] > plan["next"]["at"]
            assert plan["later"]["action"] != plan["next"]["action"]
    if soc["status"] != "ok":
        # An untrusted reading: no number, a one-source reason, a masked plan.
        assert soc["pct"] is None
        assert soc["reason"] is not None
        if plan is not None:
            assert plan["soc_trusted"] is False
            assert plan["now"]["sentence"] == MASKED
            assert plan["next"] is None or plan["next"]["sentence"] == MASKED
            assert plan["later"] is None or plan["later"]["sentence"] == MASKED
            assert re.search(r"\d", plan["now"]["sentence"]) is None
    if link["authority_owner"] == "integration" and link["state"] != "connected":
        # Native SoC is shown only while connected and ok, in both blocks.
        assert soc["pct"] is None
        assert link["native_soc_pct"] is None
    packs = link.get("pack_telemetry")
    if not (link["authority_owner"] == "integration" and link["state"] == "connected"):
        # Pack rows follow the native SoC figure's rule: never while out of touch.
        assert packs is None
    safety = link.get("cell_safety")
    if not (link["authority_owner"] == "integration" and link["state"] == "connected"):
        assert safety is None
    if safety is not None:
        assert set(safety) <= {"bank", "bank_b"}
        for bank in safety.values():
            assert set(bank) == {"state", "sentence", "warn"}
            assert bank["state"] in ("stopped", "not_cut", "stopping", "unavailable", "watching")
            assert isinstance(bank["sentence"], str) and bank["sentence"]
    if packs is not None:
        readings = ("soc_pct", "voltage_v", "current_a", "max_cell_v", "min_cell_v")
        for bank in packs.values():
            # The bank's reason is the server's one-source sentence, never a code;
            # a named source is a trusted one.
            assert bank["source"] is None or bank["source"] in ("packs", "inverter")
            assert (bank["reason"] is None) == (bank["source"] is not None)
            for pack in bank["packs"].values():
                if pack["trust"] == "trusted":
                    assert pack["reason"] == "ok" and pack["soc_pct"] is not None
                else:
                    assert pack["reason"] != "ok"
                    assert all(pack[key] is None for key in readings)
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
