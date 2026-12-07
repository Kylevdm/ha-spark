"""Header wording and Plan actions, checked without a browser."""

import json
import shutil
import subprocess
from pathlib import Path
from typing import get_args

import pytest

from ha_spark.api.snapshot_v4 import Fallback
from ha_spark.authority import OperatingMode
from ha_spark.energy.plan_view import Action

STATIC = Path(__file__).resolve().parents[1] / "ha_spark" / "api" / "static"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node is not installed")


def evaluate(module, export, *args, call=True):
    expression = f"{export}(...{json.dumps(args)})" if call else export
    script = (
        f"const {{{export}}} = await import({json.dumps((STATIC / module).as_uri())});"
        f"console.log(JSON.stringify({expression}));"
    )
    done = subprocess.run(
        [NODE, "--input-type=module", "-e", script],
        capture_output=True, text=True, check=True, timeout=30,
    )
    return json.loads(done.stdout)


@pytest.mark.parametrize("code,word", [
    *((code, code.title()) for code in get_args(OperatingMode)),
    ("authority_unknown", "Unknown"), ("mode_canary", "Unknown"), ("constructor", "Unknown"),
])
def test_mode_and_transition(code, word):
    assert evaluate("header.js", "headerStatus", {
        "operating_mode": code, "authority": {"fallback": {"active": False}},
    }) == {
        "mode": word, "fallbackOff": word != "Unknown",
        "notices": ["No changes are applied until the operating mode is known."]
        if word == "Unknown" else [],
    }
    expected = "A mode change is in progress." if word == "Unknown" else (
        f"A change to {word} is in progress."
    )
    for authority in (
        {"transition": {"target": code, "steps": ["step_canary"]}},
        {"transition": None, "transition_target": code, "transition_state": "pending"},
    ):
        assert evaluate("header.js", "transitionSentence", authority) == expected


@pytest.mark.parametrize("authority,expected", [
    ({"transition": None, "transition_state": None}, None),
    ({"transition_state": "pending"}, "A mode change is in progress."),
    ({"transition": {"target": {"code": "nested_canary"}}}, "A mode change is in progress."),
])
def test_transition_without_a_known_target(authority, expected):
    assert evaluate("header.js", "transitionSentence", authority) == expected


KNOWN_CAUSES = {
    "soc_integrity": "SoC reading not trusted",
    "addon_liveness": "the integration lost contact with the add-on",
}


@pytest.mark.parametrize("causes,words", [
    *(([code], words) for code, words in KNOWN_CAUSES.items()),
    (["fallback_canary"], "other cause"),
    (["constructor", "__proto__"], "other cause"),
    (["soc_integrity", "fallback_canary", "soc_integrity", "second_canary", "addon_liveness"],
     "SoC reading not trusted; other cause; the integration lost contact with the add-on"),
    ([], None), ("invalid_list_canary", None),
])
def test_active_fallback_sentence(causes, words):
    assert evaluate("header.js", "fallbackSentence", {"active": True, "causes": causes}) == (
        f"Fallback charging is active: {words}." if words else
        "Fallback charging is active, but no cause was recorded."
    )


def test_fallback_cause_cases_cover_the_snapshot_enum():
    cause_enum, _ = get_args(Fallback.model_fields["causes"].annotation)
    assert set(KNOWN_CAUSES) == set(get_args(cause_enum))


def test_header_notices_have_fixed_words():
    assert evaluate("header.js", "headerStatus", {
        "operating_mode": "protect", "daemon": "unavailable",
        "authority": {"save_failed": True, "fallback": {"active": False, "causes": ["canary"]}},
        "configuration": {"status": "configuration_repair", "reasons": ["repair_canary"]},
    }) == {"mode": "Protect", "fallbackOff": True, "notices": [
        "The authority store could not be saved, so writes are blocked.",
        "Stored authority is suspended while the configuration needs repair.",
        "The plan daemon is not running.",
    ]}


def test_missing_fallback_does_not_say_fallback_off():
    assert evaluate("header.js", "headerStatus", {"operating_mode": "observe"}) == {
        "mode": "Observe", "fallbackOff": False, "notices": [],
    }


def test_plan_lanes_match_the_backend_actions():
    assert evaluate("plan/lanes.js", "actions", call=False) == list(get_args(Action))
