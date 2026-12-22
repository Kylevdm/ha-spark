"""Pure native authority proposals and household-clock manual deadlines.

Proposals are not write permission. The controller persists and verifies a proposal
before executing its steps. Missing native precondition sources always fail closed.
"""
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, Field

from .authority_store import AuthorityState, ManualSession, OperatingMode, Record, Transition

_DEFAULT_ZONE = ZoneInfo("Europe/London")

Duration = Literal["one_hour", "until_tomorrow", "until_resumed"]

# The return rule (#1041): what a manual session that started in Optimise may lack when it goes
# back there. These come and go, and a running Optimise already copes: an unproven device refuses
# every write, a charge write reads the grid-charge permission itself, and a lost add-on or an
# untrusted SoC starts fallback. What is left is what the owner sets up, which nothing replaces.
# Empty this set to ask such a session for every entry condition.
RETURN_MAY_LACK = frozenset({
    "devices_validated", "grid_charge_permitted", "live_session", "soc_trusted", "soc_recovered",
})

_CONDITION_WORDS = {
    "devices_validated": "an inverter is not validated",
    "evidence_configured": "protection evidence is not configured",
    "limits_confirmed": "inverter limits are not confirmed",
    "fallback_valid": "the fallback charging schedule is missing or invalid",
    "grid_charge_permitted": "the inverter's grid-charge permission is off or couldn't be read",
    "live_session": "the add-on is not connected",
    "soc_trusted": "battery SoC is not trusted",
    "soc_recovered": "battery SoC has not recovered",
}


def return_refused_message(reasons: tuple[str, ...]) -> str:
    """The owner's notice when a manual session ends in Protect instead of Optimise."""
    return ("Manual control ended. ha-spark went to Protect, not Optimise: "
            + "; ".join(_CONDITION_WORDS[reason] for reason in reasons)
            + ". It stays in Protect until you choose Optimise again.")


@dataclass(frozen=True)
class Preconditions:
    devices_validated: bool = False
    evidence_configured: bool = False
    limits_confirmed: bool = False
    fallback_valid: bool = False
    grid_charge_permitted: bool = False
    live_session: bool = False
    soc_trusted: bool = False
    soc_recovered: bool = False

    def unmet(self, *, optimise: bool, returning: bool = False) -> tuple[str, ...]:
        """Entry conditions not met; ``returning`` is a session that started in Optimise."""
        names: tuple[str, ...] = ("devices_validated", "evidence_configured", "limits_confirmed")
        if optimise:
            names += ("fallback_valid", "grid_charge_permitted", "live_session", "soc_trusted",
                      "soc_recovered")
        return tuple(name for name in names if not getattr(self, name)
                     and not (returning and name in RETURN_MAY_LACK))


class TransitionRequest(Record):
    target: Literal["observe", "protect", "optimise", "manual", "resume"]
    expected_epoch: int | None = Field(default=None, strict=True, ge=1)
    requester_kind: Literal["cli", "ingress", "service", "system"] = "system"
    user_id: str | None = Field(default=None, strict=True, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    duration: Duration = "one_hour"
    keep_protection: bool = Field(default=True, strict=True)
    override_soc_trust: bool = Field(default=False, strict=True)
    # The deadline the owner confirmed; the proposal refuses any other. None skips the check.
    expected_deadline: AwareDatetime | None = None


@dataclass(frozen=True)
class TransitionDecision:
    """``reasons`` beside a state: what sent an ending manual session to Protect."""

    state: AuthorityState | None = None
    refusal: str | None = None
    reasons: tuple[str, ...] = ()


def manual_deadline(
    duration: Duration, now: datetime, zone: ZoneInfo, at: time = time(7),
) -> datetime | None:
    """Resolve once: first fold, or the first valid minute after a spring gap."""
    now = now.astimezone(UTC)
    if duration == "until_resumed":
        return None
    if duration == "one_hour":
        return now + timedelta(seconds=3600)
    day = now.astimezone(zone).date()
    for offset in (0, 1):
        wall = datetime.combine(day + timedelta(days=offset), at.replace(tzinfo=None))
        while True:
            candidate = wall.replace(tzinfo=zone, fold=0).astimezone(UTC)
            if candidate.astimezone(zone).replace(tzinfo=None) == wall:
                break
            wall = (wall + timedelta(minutes=1)).replace(second=0, microsecond=0)
        if candidate > now:
            return candidate
    raise ValueError("invalid deadline")


def propose_transition(
    state: AuthorityState | None, request: TransitionRequest, report: Preconditions,
    *, now: datetime, zone: ZoneInfo = _DEFAULT_ZONE, at: time = time(7),
) -> TransitionDecision:
    """Return a detached grant or handover; refusals have no candidate to save."""
    if state is None:
        return TransitionDecision(refusal="authority_unknown")
    if ((request.expected_epoch is not None or request.requester_kind in ("cli", "ingress"))
            and request.expected_epoch != state.epoch):
        return TransitionDecision(refusal="stale_epoch")
    target = request.target
    manual = state.manual_session
    # Changing the return-to mode is not a new charging grant or a handover.
    if manual is not None and target in ("protect", "optimise"):
        if target == manual.return_to:
            return TransitionDecision(state=state)
        failures = report.unmet(optimise=True) if target == "optimise" else ()
        if failures:
            return TransitionDecision(refusal="preconditions_unmet", reasons=failures)
        return TransitionDecision(state=state.model_copy(update={
            "manual_session": manual.model_copy(update={"return_to": target}),
            "epoch": state.epoch + 1, "last_changed_at": now,
            "requester_kind": request.requester_kind,
        }))
    if state.transition is not None and target not in ("observe", "manual"):
        return TransitionDecision(refusal="transition_in_progress")
    steps: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    mode = state.committed_mode
    transition_target: OperatingMode
    if target == "manual":
        if mode == "observe" or manual is not None:
            return TransitionDecision(refusal="not_in_active_mode")
        if request.override_soc_trust and request.keep_protection:
            return TransitionDecision(refusal="soc_override_needs_handover")
        deadline = manual_deadline(request.duration, now, zone, at)
        if request.expected_deadline is not None and deadline != request.expected_deadline:
            return TransitionDecision(refusal="deadline_changed")
        manual = ManualSession(return_to=mode, keep_protection=request.keep_protection,
                               override_soc_trust=request.override_soc_trust,
                               deadline=deadline)
        steps = ("cancel_export",) if mode == "optimise" else ()
        if not manual.keep_protection:
            steps += ("release_holds",)
        transition_target = mode
    elif target == "resume":
        if manual is None:
            return TransitionDecision(refusal="no_manual_session")
        # The committed mode stays the one the session started in.
        if manual.return_to == "optimise":
            reasons = report.unmet(optimise=True, returning=mode == "optimise")
        # A session always ends: without the conditions it ends in Protect, never still manual.
        mode = "protect" if reasons else manual.return_to
        manual = None
        # Never replay an earlier plan, even when resuming without a live session.
        steps = (("write_fallback",) if state.fallback.causes else ("verify_fresh_plan",)) \
            if mode == "optimise" else ("evaluate_protection",)
        transition_target = mode
    elif target == "observe":
        if ((mode == "observe" and state.transition is None)
                or (state.transition is not None and state.transition.target == "observe")):
            return TransitionDecision(state=state)
        if manual is None and mode == "optimise":
            steps = ("cancel_export", "write_fallback")
        elif state.transition is not None and "cancel_export" in state.transition.steps:
            # Manual handover is not complete until export cancellation verifies.
            # Retain that obligation, but never restore charging over manual edits.
            steps = ("cancel_export",)
        steps += ("release_holds",)
        manual = None
        transition_target = "observe"
    else:
        if target == mode and state.transition is None:
            return TransitionDecision(state=state)
        failures = report.unmet(optimise=target == "optimise") \
            if target == "optimise" or mode == "observe" else ()
        if failures:
            return TransitionDecision(refusal="preconditions_unmet", reasons=failures)
        transition_target = target
        if target == "optimise":
            mode = "optimise"
            steps = ("verify_fresh_plan",)
        elif mode == "optimise":
            steps = ("cancel_export", "write_fallback")
        else:
            mode = "protect"
            steps = ("evaluate_protection",)
    # Authority to export ends with the transition save, before any cleanup runs.
    leaves_optimise = "cancel_export" in steps or mode != "optimise"
    return TransitionDecision(reasons=reasons, state=state.model_copy(update={
        "committed_mode": mode, "manual_session": manual,
        "transition": (Transition(target=transition_target, started_at=now, steps=steps)
                       if steps else None),
        "epoch": state.epoch + 1, "last_changed_at": now,
        "requester_kind": request.requester_kind,
        "export_supervisions": () if leaves_optimise else state.export_supervisions,
    }))
