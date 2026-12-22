"""Native authority proposals use current evidence and never replay a saved plan."""
import json
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from custom_components.ha_spark.authority_store import AuthorityState, Transition
from custom_components.ha_spark.transitions import (
    Preconditions,
    TransitionRequest,
    manual_deadline,
    propose_transition,
)

NOW = datetime(2026, 10, 30, 12, tzinfo=UTC)


def state(mode: str = "observe") -> AuthorityState:
    return AuthorityState.model_validate(dict(store_id=uuid4(), committed_mode=mode,
                                             epoch=1, last_changed_at=NOW))


def test_missing_native_sources_name_all_conditions() -> None:
    decision = propose_transition(state(), TransitionRequest(target="optimise"),
                                  Preconditions(), now=NOW)
    assert decision.state is None
    assert decision.reasons == ("devices_validated", "evidence_configured", "limits_confirmed",
                                "fallback_valid", "grid_charge_permitted", "live_session",
                                "soc_trusted", "soc_recovered")


def test_activation_grants_and_observe_supersedes() -> None:
    ready = Preconditions(*[True] * 8)
    decision = propose_transition(state(), TransitionRequest(target="optimise"), ready, now=NOW)
    assert decision.state is not None
    assert decision.state.committed_mode == "optimise"
    assert decision.state.transition is not None
    assert decision.state.transition.steps == ("verify_fresh_plan",)
    assert decision.state.epoch == 2
    observe = propose_transition(decision.state, TransitionRequest(target="observe"),
                                 Preconditions(), now=NOW)
    assert observe.state is not None and observe.state.committed_mode == "optimise"
    assert observe.state.transition is not None
    assert observe.state.transition.steps == ("cancel_export", "write_fallback", "release_holds")


def test_manual_supersedes_activation_and_mode_only_changes_return_to() -> None:
    activating = state("optimise").model_copy(update={"transition": Transition(
        target="optimise", started_at=NOW, steps=("verify_fresh_plan",))})
    manual = propose_transition(activating, TransitionRequest(target="manual"),
                                Preconditions(), now=NOW).state
    assert manual is not None and manual.manual_session is not None
    assert manual.manual_session.keep_protection
    assert manual.manual_session.deadline == NOW + timedelta(hours=1)
    changed = propose_transition(manual, TransitionRequest(target="protect"),
                                 Preconditions(), now=NOW).state
    assert changed is not None and changed.manual_session is not None
    assert changed.manual_session.return_to == "protect"
    assert changed.manual_session.deadline == manual.manual_session.deadline
    assert changed.transition == manual.transition


def test_deadlines_elapsed_time_gap_fold_and_same_morning() -> None:
    zone = ZoneInfo("Europe/London")
    assert manual_deadline("one_hour", NOW, zone) == NOW + timedelta(seconds=3600)
    assert manual_deadline("until_resumed", NOW, zone) is None
    morning = datetime(2026, 10, 30, 0, 30, tzinfo=UTC)
    assert manual_deadline("until_tomorrow", morning, zone) == morning.replace(hour=7, minute=0)
    spring = datetime(2026, 3, 29, 0, tzinfo=UTC)
    assert manual_deadline("until_tomorrow", spring, zone, time(1, 30)) == spring.replace(hour=1)
    autumn = datetime(2026, 10, 25, 0, tzinfo=UTC)
    assert manual_deadline("until_tomorrow", autumn, zone, time(1, 30)) == autumn.replace(minute=30)


def test_manual_observe_preserves_owner_edits_and_resume_needs_current_work() -> None:
    manual = propose_transition(state("optimise"), TransitionRequest(target="manual"),
                                Preconditions(), now=NOW).state
    assert manual is not None
    # Export cancellation must complete before normal resume.
    manual = manual.model_copy(update={"transition": None})
    observe = propose_transition(manual, TransitionRequest(target="observe"),
                                 Preconditions(), now=NOW).state
    assert observe is not None and observe.manual_session is None
    assert observe.transition is not None
    assert observe.transition.steps == ("release_holds",)
    resume = propose_transition(manual, TransitionRequest(target="resume"),
                                Preconditions(True, True, True, True), now=NOW).state
    assert resume is not None and resume.manual_session is None
    assert resume.transition is not None
    assert resume.transition.steps == ("verify_fresh_plan",)
    assert resume.epoch == manual.epoch + 1


def test_in_progress_only_observe_or_manual_may_supersede() -> None:
    active = state("optimise").model_copy(update={"transition": Transition(
        target="optimise", started_at=NOW, steps=("verify_fresh_plan",))})
    decision = propose_transition(active, TransitionRequest(target="protect"),
                                  Preconditions(), now=NOW)
    assert decision.state is None and decision.refusal == "transition_in_progress"
    stale = propose_transition(active, TransitionRequest(target="observe", expected_epoch=2),
                               Preconditions(), now=NOW)
    assert stale.state is None and stale.refusal == "stale_epoch"


def test_soc_override_needs_protection_handed_over() -> None:
    refused = propose_transition(state("optimise"), TransitionRequest(
        target="manual", override_soc_trust=True), Preconditions(), now=NOW)
    assert refused.refusal == "soc_override_needs_handover"
    granted = propose_transition(state("optimise"), TransitionRequest(
        target="manual", keep_protection=False, override_soc_trust=True),
        Preconditions(), now=NOW).state
    assert granted is not None and granted.manual_session is not None
    assert granted.manual_session.override_soc_trust


DEADLINES = json.loads((Path(__file__).parents[1] / "tests" / "fixtures" / "contract"
                        / "manual_deadlines.json").read_text())


@pytest.mark.parametrize("row", DEADLINES, ids=lambda row: row["case"])
def test_shared_deadlines(row: dict[str, Any]) -> None:
    deadline = manual_deadline(row["duration"], datetime.fromisoformat(row["now"]),
                               ZoneInfo(row["zone"]), time.fromisoformat(row["at"]))
    assert (deadline.isoformat() if deadline else None) == row["deadline"]


def test_expected_deadline_must_match_the_one_about_to_be_stored() -> None:
    zone = ZoneInfo("Europe/London")
    agreed = datetime(2026, 10, 31, 7, tzinfo=UTC)

    def propose(expected: datetime | None, at: time = time(7), duration: str = "until_tomorrow",
                mode: str = "protect") -> Any:
        return propose_transition(state(mode), TransitionRequest.model_validate({
            "target": "manual", "duration": duration, "expected_deadline": expected,
        }), Preconditions(), now=NOW, zone=zone, at=at)

    for expected in (agreed, agreed.astimezone(ZoneInfo("America/New_York")), None):
        granted = propose(expected).state
        assert granted is not None and granted.manual_session.deadline == agreed
    for stale in (propose(agreed, time(6, 30)), propose(agreed - timedelta(days=1)),
                  propose(agreed, duration="until_resumed")):
        assert stale.state is None and stale.refusal == "deadline_changed"
    # An existing refusal is unchanged by the check.
    assert propose(agreed, mode="observe").refusal == "not_in_active_mode"
    with pytest.raises(ValueError):
        propose(agreed.replace(tzinfo=None))
