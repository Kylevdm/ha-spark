"""The replan outcome word tables, run under Node when it is installed."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

CONTROLS = Path(__file__).parents[1] / "ha_spark" / "api" / "static" / "plan" / "controls.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node is not installed")


def _run(function: str, *args: object) -> object:
    script = (
        f"const m = await import({json.dumps(CONTROLS.as_uri())});"
        f"console.log(JSON.stringify(m.{function}(...{json.dumps(list(args))})));"
    )
    done = subprocess.run(  # Fixed arguments, no shell.
        [NODE, "--input-type=module", "-e", script],
        capture_output=True, text=True, check=True, timeout=30,
        env={**os.environ, "TZ": "UTC"},  # reply times are formatted in local time
    )
    return json.loads(done.stdout)


def _words(status, body):
    return _run("outcomeCopy", _run("describeReply", status, body))


def test_every_outcome_code_has_words():
    applied = _words(200, {"outcome": "applied", "reason": None,
                           "generated_at": "2026-01-16T12:00:00+00:00"})
    assert applied == {
        "tone": "applied", "label": "Applied and read back",
        "body": "Every plan line was read back from the devices and matches. The plan is in force.",
        "time": "12:00",
    }
    assert _words(200, {"outcome": "computed_only"})["label"] == "Computed only"
    assert _words(200, {"outcome": "pending"})["label"] == "Still pending"


def test_a_body_without_outcome_is_named_by_its_known_error_code():
    assert _words(503, {"error": "daemon stopped"})["label"] == "Daemon not running"
    assert _words(503, {"error": "no daemon executor"})["label"] == "Daemon not running"
    assert _words(503, {"error": "daemon request queue full"})["label"] == "Daemon busy"
    assert _words(503, {"error": "configuration_repair"})["label"] == "Configuration needs repair"
    assert _words(500, {"error": "replan failed"})["label"] == "Not applied"
    assert _words(504, {"error": "pending",
                        "detail": "request queued; reload the plan"})["label"] == "Still pending"


def test_a_refused_reason_has_its_own_sentence_and_a_generic_one_covers_the_rest():
    refused = _words(500, {"outcome": "not_applied", "reason": "a device action was refused"})
    assert "refused" in refused["body"]
    generic = _words(200, {"outcome": "not_applied",
                           "reason": "not every plan line was read back as applied"})
    assert "not counted as applied" in generic["body"]
    assert "nothing was written" not in generic["body"]


def test_a_combined_reply_carries_the_shared_verdict_in_words():
    joined = _words(200, {"outcome": "combined", "reason": "applied"})
    assert "That reply was applied and read back." in joined["body"]
    joined = _words(200, {"outcome": "combined", "reason": "not_applied"})
    assert "That reply was not counted as applied." in joined["body"]


def test_an_unknown_code_or_reason_is_never_echoed():
    words = _words(200, {"outcome": "SECRET-CODE", "reason": "SECRET-REASON",
                         "error": "SECRET-ERROR"})
    assert words["label"] == "Outcome not named"
    assert "SECRET" not in json.dumps(words)
    words = _words(500, {"error": "SECRET-ERROR"})
    assert words["label"] == "Outcome not named"
    assert "SECRET" not in json.dumps(words)
    joined = _words(200, {"outcome": "combined", "reason": "SECRET-SHARED"})
    assert "not known here" in joined["body"]
    assert "SECRET" not in json.dumps(joined)
    not_applied = _words(200, {"outcome": "not_applied", "reason": "SECRET-REASON"})
    assert "SECRET" not in json.dumps(not_applied)


def test_the_reply_time_shows_only_when_the_body_carries_one():
    assert _words(200, {"outcome": "applied", "generated_at": "2026-01-16T12:00:00+00:00"}
                 )["time"] == "12:00"
    assert _words(200, {"outcome": "applied"})["time"] == ""
    assert _words(500, {"error": "replan failed"})["time"] == ""
