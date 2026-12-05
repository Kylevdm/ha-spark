"""Why view labels and chart slot anchoring, checked against the JS modules."""

import ast
import json
import subprocess

import pytest

from tests.test_why_screen import NODE, SCREEN

pytestmark = pytest.mark.skipif(NODE is None, reason="Node is not installed")


def run_node(module, function, expression):
    script = (
        f"const {{{function}}} = await import({json.dumps(module.as_uri())});"
        f"console.log(JSON.stringify({expression}));"
    )
    result = subprocess.run(
        [NODE, "--input-type=module", "-e", script], capture_output=True, text=True, check=True,
        timeout=30,
    )
    return json.loads(result.stdout)


def test_every_builder_code_has_a_label_and_unknown_codes_are_not_echoed():
    source = SCREEN.parents[3] / "energy" / "plan_view.py"
    builder = next(node for node in ast.parse(source.read_text()).body
                   if isinstance(node, ast.FunctionDef) and node.name == "build_plan_why")
    codes = set()
    for node in ast.walk(builder):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "fact"):
            continue
        arg = node.args[0]
        if isinstance(arg, ast.Constant):
            codes.add(arg.value)
        else:
            assert ast.unparse(arg) == "f'shortfall_{side}_window'"
            codes.update(("shortfall_before_window", "shortfall_after_window"))

    unknown = ["future-private-code", "__proto__", "constructor", None]
    samples = json.dumps(sorted(codes) + unknown)
    labels = run_node(SCREEN, "reasonWords", f"{samples}.map(reasonWords)")
    assert len(set(labels[:-len(unknown)])) == len(codes)
    assert all(label and label not in codes and label != "Other reason"
               for label in labels[:-len(unknown)])
    assert labels[-len(unknown):] == ["Other reason"] * len(unknown)


def test_relative_clock_uses_the_written_household_date_and_time(monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    cases = [
        ("2026-01-16T18:00:00+00:00", "2026-01-16T12:00:00+00:00", "18:00 today"),
        ("2026-01-16T23:30:00+14:00", "2026-01-16T00:15:00+14:00", "23:30 today"),
        ("2026-01-17T12:00:00+14:00", "2026-01-16T23:30:00+14:00", "12:00 tomorrow"),
        ("2026-04-18T12:00:00+14:00", "2026-04-16T12:00:00+14:00", "Sat 18 Apr at 12:00"),
        ("2027-01-01T00:30:00+05:45", "2026-12-31T23:30:00+05:45", "00:30 tomorrow"),
        ("2026-10-25T01:30:00+01:00", "2026-10-25T01:00:00+01:00", "01:30 today"),
        ("2026-10-25T01:30:00+00:00", "2026-10-25T01:00:00+01:00", "01:30 today"),
        ("2026-10-25T23:30:00+00:00", "2026-10-24T23:30:00+01:00", "23:30 tomorrow"),
        ("2026-01-15T23:30:00Z", "2026-01-16T12:00:00Z", "Thu 15 Jan at 23:30"),
    ]
    instants = [case[:2] for case in cases]
    labels = run_node(
        SCREEN.with_name("axis.js"), "relativeClock",
        f"{json.dumps(instants)}.map(([at, now]) => relativeClock(at, now))",
    )
    assert labels == [case[2] for case in cases]


def test_slot_floor_including_repeated_household_hours():
    cases = [
        ["2026-01-16T12:00:00+00:00", "2026-01-16T00:00:00+00:00", "2026-01-16T12:00:00.000Z"],
        ["2026-01-16T12:29:59+00:00", "2026-01-16T00:00:00+00:00", "2026-01-16T12:00:00.000Z"],
        ["2026-10-25T01:47:00+01:00", "2026-10-25T00:00:00+01:00", "2026-10-25T00:30:00.000Z"],
        ["2026-10-25T01:47:00+00:00", "2026-10-25T00:00:00+01:00", "2026-10-25T01:30:00.000Z"],
        ["2026-01-16T12:40:00+05:45", "2026-01-16T00:00:00+05:45", "2026-01-16T06:45:00.000Z"],
    ]
    instants = [case[:2] for case in cases]
    floors = run_node(
        SCREEN.with_name("axis.js"), "floorSlot",
        f"{json.dumps(instants)}.map(([now, start]) => "
        "new Date(floorSlot(Date.parse(now), Date.parse(start), 1800000)).toISOString())",
    )
    assert floors == [case[2] for case in cases]
