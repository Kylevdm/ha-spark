"""Settings wording and grouping, run under Node when it is installed."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCREEN = Path(__file__).parents[1] / "ha_spark" / "api" / "static" / "settings.js"
FACTS = SCREEN.with_name("facts.js")
FIXTURE = Path(__file__).parent / "fixtures" / "ui" / "base" / "facts.json"
NODE = shutil.which("node")


def _summary(run):
    script = (
        f"const {{repairSummary}} = await import({json.dumps(SCREEN.as_uri())});"
        f"console.log(repairSummary({json.dumps(run)}));"
    )
    done = subprocess.run(  # Fixed arguments, no shell.
        [NODE, "--input-type=module", "-e", script],
        capture_output=True, text=True, check=True, timeout=30,
    )
    return done.stdout.strip()


def _run(status, **extra):
    return {"status": status, "started_at": "2026-11-22T14:30:00+00:00",
            "finished_at": None, "checked_days": 3, "fixed_slots": 5, "still_gaps": 2, **extra}


pytestmark = pytest.mark.skipif(NODE is None, reason="Node is not installed")


def test_no_run_yet_says_never():
    assert _summary(None) == "Never run."


def test_a_running_run_says_running():
    assert _summary(_run("running")) == "Running."


def test_a_done_run_reports_the_counts():
    summary = _summary(_run("done"))
    assert "checked 3 days, fixed 5 slots, 2 still gaps" in summary
    assert "failed" not in summary


def test_a_failed_run_reports_failure_without_counts():
    assert _summary(_run("failed")).endswith("failed.")


def test_missing_counts_report_as_zero_and_a_bad_timestamp_degrades():
    run = {"status": "done", "started_at": "not a date"}
    assert _summary(run) == "Last run unknown time: checked 0 days, fixed 0 slots, 0 still gaps."


def _facts_assertions(assertions):
    script = (
        'import assert from "node:assert/strict";'
        f"const {{groupFacts, factsGist, factTiming, factEffect}} = "
        f"await import({json.dumps(FACTS.as_uri())});"
        f"const data = {FIXTURE.read_text()};"
        f"{assertions}"
    )
    done = subprocess.run(  # Local fixture and fixed assertions; no shell.
        [NODE, "--input-type=module", "-e", script],
        capture_output=True, text=True, timeout=30,
    )
    assert done.returncode == 0, done.stderr


def test_facts_keep_past_entries_separate_and_show_calendar_timing():
    _facts_assertions('''
        const {past, current, upcoming} = groupFacts(data.facts);
        assert.deepEqual(past.map(f => f.id), [1]);
        assert.deepEqual(current.map(f => f.id), [2]);
        assert.deepEqual(upcoming.map(f => f.id), [3]);
        assert.equal(factTiming(past[0], data.today), "");
        assert.equal(factTiming(current[0], data.today), "Now");
        assert.equal(factTiming(upcoming[0], data.today), "In 8 days");
        assert.equal(factTiming(upcoming[0], "2026-01-23"), "In 1 day");
        assert.equal(factTiming(upcoming[0], data.today, 3), "Just added");
    ''')


def test_facts_gist_uses_owner_date_format_and_distinguishes_empty_from_unavailable():
    _facts_assertions('''
        assert.equal(factsGist(data, "dmy_slash"), "Low usage now, guests from 24/01/2026");
        assert.equal(factsGist(data, "long"), "Low usage now, guests from Saturday 24 January");
        assert.equal(factsGist({...data, facts: [data.facts[0]]}), "No current or upcoming facts.");
        assert.equal(factsGist(null), "Tell the plan when your use will be different.");
    ''')


def test_fact_effects_name_increases_decreases_and_missing_values():
    _facts_assertions('''
        assert.equal(factEffect(data.away_factor), "60 % less than normal");
        assert.equal(factEffect(data.guests_factor), "30 % more than normal");
        assert.equal(factEffect(1), "Same as normal");
        assert.equal(factEffect(null), "Effect unavailable");
        assert.equal(factEffect(Infinity), "Effect unavailable");
    ''')


def _api_clients_assertions(assertions):
    module = SCREEN.with_name("api_clients.js")
    data = FIXTURE.with_name("api-clients.json").read_text()
    script = (
        'import assert from "node:assert/strict";'
        'const {apiClientsGist, clientRowText, clientReply} = '
        f'await import({json.dumps(module.as_uri())});'
        f'const data = {data};'
        f'{assertions}'
    )
    done = subprocess.run(
        [NODE, "--input-type=module", "-e", script],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert done.returncode == 0, done.stderr


def test_api_clients_gist_counts_only_active_clients_and_distinguishes_unavailable():
    _api_clients_assertions('''
        assert.equal(apiClientsGist(null, true), "Loading…");
        assert.equal(apiClientsGist(null), "Unavailable");
        assert.equal(apiClientsGist({clients: []}), "No clients");
        assert.equal(apiClientsGist({clients: [data.clients[0]]}), "1 client");
        assert.equal(apiClientsGist(data), "2 clients, 1 revoked");
    ''')


def test_api_client_row_uses_owner_dates_and_distinguishes_never_used_and_revoked():
    _api_clients_assertions('''
        const dates = {format: "dmy_slash", timeZone: "Pacific/Kiritimati"};
        assert.deepEqual(clientRowText(data.clients[1], dates), {
            created: "Created 21/01/2026 at 00:20", lastUsed: "Last used never", revoked: "",
        });
        assert.deepEqual(clientRowText(data.clients[2], dates), {
            created: "Created 08/01/2026 at 00:00", lastUsed: "Last used 15/01/2026 at 00:00",
            revoked: "Revoked 22/01/2026 at 01:00",
        });
    ''')


def test_api_client_reply_uses_fixed_wording_and_distinguishes_unknown_from_success():
    _api_clients_assertions('''
        const name = "reader";
        const token = "x".repeat(22) + "." + "y".repeat(43);
        assert.deepEqual(clientReply(false, name, 200, {name, token}), {kind: "success"});
        assert.deepEqual(clientReply(false, name, 409, {error: "client name already exists"}),
            {kind: "field", text: "That name is already used."});
        assert.equal(clientReply(false, name, 400, {error: "invalid client name"}).kind, "field");
        assert.deepEqual(clientReply(false, name, 200, {name, token: "canary"}), {
            kind: "error",
            text: "Outcome unknown. If reader now appears in the list, revoke it and " +
                "create a client with a new name.",
        });
        assert.deepEqual(clientReply(true, name, 200, {revoked: name}),
            {kind: "success", text: "reader revoked."});
        assert.deepEqual(clientReply(true, name, 404, {error: "unknown API client"}),
            {kind: "error", text: "That client is already gone."});
        assert.match(clientReply(true, name, 504).text, /timed out. Outcome unknown/);
    ''')
