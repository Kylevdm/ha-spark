"""Mode deck projection without a browser."""

import json

import pytest

from tests.test_header_wording import NODE, evaluate

pytestmark = pytest.mark.skipif(NODE is None, reason="Node is not installed")


def deck(view):
    return evaluate("mode.js", "modeDeck", view)


def test_unknown_codes_and_private_hold_fields_do_not_reach_the_deck():
    result = deck({
        "mode": "optimise", "requester_kind": "requester_canary", "transition": None,
        "transition_state": "transition_canary", "failing_actions": ["error switch.private_canary"],
        "fallback": {"active": True, "causes": ["soc_integrity", "fallback_canary"]},
        "holds": [{"cause": "hold_canary", "confirmed": False,
                   "device": {"power_switch": "switch.private_canary", "hub": "hub_canary",
                              "slave": "slave_canary"}}],
    })
    assert result["transitionState"] == "Other state"
    assert result["requester"] == "other"
    assert result["holds"] == [{"cause": "Other cause", "end": "No timed end recorded.",
                                 "confirmation": "Not confirmed."}]
    assert result["fallback"] == (
        "Fallback charging is active: SoC reading not trusted; other cause."
    )
    assert result["failures"] == ["Other action not verified"]
    assert "canary" not in json.dumps(result)


@pytest.mark.parametrize("mode,fallback", [
    ("authority_unknown", {"active": False}), ("optimise", None),
    ("optimise", {}), ("optimise", {"active": 0}),
])
def test_unknown_does_not_mean_fallback_off_or_no_holds(mode, fallback):
    result = deck({"mode": mode, "fallback": fallback})
    assert result["fallback"] == "Fallback state is unknown."
    assert result["holds"] is None
    assert result["transitionState"] == "Unknown"


def test_known_inactive_states_are_not_unknown():
    result = deck({
        "mode": "observe", "transition": None, "holds": [], "fallback": {"active": False},
    })
    assert result["fallback"] == "Fallback off"
    assert result["holds"] == []
    assert result["transitionState"] == "None"


def test_native_checks_ignore_reports_but_addon_checks_preserve_them():
    reports = {
        "observe": {"passed": True, "reasons": []},
        "protect": {"passed": True, "reasons": ["Add-on advisory"]},
        "optimise": {"passed": False, "reasons": ["First reason", "Second reason"]},
    }
    addon = deck({"mode": "observe", "preconditions": reports})
    assert [(row["result"], row["reasons"]) for row in addon["checks"]] == [
        ("passed", []), ("passed", ["Add-on advisory"]),
        ("not met", ["First reason", "Second reason"]),
    ]
    native = deck({"mode": "observe", "preconditions": reports, "authority_owner": "integration"})
    assert native["checks"] == [
        {"target": target, "result": "checked by the integration when you ask", "reasons": []}
        for target in reports
    ]


def waiting_on_hold(**changes):
    return {
        "mode": "protect", "authority_owner": "integration", "holds": [],
        "fallback": {"active": False}, "transition_state": "pending",
        "transition": {"target": "observe", "steps": ["release_holds"],
                       "failing_actions": ["release_holds"]},
        "failing_actions": ["release_holds"], **changes,
    }


def test_a_move_to_observe_says_it_waits_on_a_hold():
    words = deck(waiting_on_hold())["waiting"]
    assert "Waiting to release a battery hold" in words
    assert "request Observe again" in words
    assert "The battery can then feed the car." in words


@pytest.mark.parametrize("changes", [
    {"authority_owner": "addon"},
    {"mode": "authority_unknown"},
    {"failing_actions": []},
    {"transition": None},
    {"transition": {"target": "protect", "steps": ["release_holds"]}},
    {"transition": {"target": "observe", "steps": ["cancel_export", "release_holds"]},
     "failing_actions": ["cancel_export"]},
])
def test_other_moves_do_not_claim_to_wait_on_a_hold(changes):
    assert deck(waiting_on_hold(**changes))["waiting"] is None


@pytest.mark.parametrize(("provenance", "words"), [
    ("manual", "Made by hand. Someone must stay with it."),
    ("automatic", "Automatic (Export during events)."),
    (None, "ha-spark can't tell how this was made. Stay with it as if made by hand."),
    ("unknown_canary", "ha-spark can't tell how this was made. Stay with it as if made by hand."),
    ("__proto__", "ha-spark can't tell how this was made. Stay with it as if made by hand."),
])
def test_supervision_provenance_words(provenance, words):
    assert evaluate("mode.js", "supervisionProvenanceWords", provenance) == words
