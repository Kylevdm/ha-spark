"""Ingress configuration and browser-independent date labels."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from ha_spark.api.server import AppState
from tests.api_helpers import owner_client
from tests.authority_helpers import seed_settings

DATES = Path(__file__).resolve().parents[1] / "ha_spark" / "api" / "static" / "dates.js"
NODE = shutil.which("node")


def test_api_date_format_uses_the_revisioned_write_path(tmp_path, monkeypatch):
    from ha_spark.devices.execution import execution_context

    context = execution_context()
    monkeypatch.setattr(context, "config_generation", context.config_generation)
    service = seed_settings(tmp_path, {})
    replans: list[bool] = []
    service.request_replan = lambda: replans.append(True)
    generation = context.config_generation
    state = AppState(service.settings, service.options_path, settings_service=service)
    with owner_client(state) as client:
        before = client.get("/api/config").json()
        revision = before["revision"]
        assert before["settings"]["date_format"] == "dmy_dash"
        unknown = "unrecognised-format"
        rejected = client.post("/api/config", json={
            "changes": {"date_format": unknown}, "expected_revision": revision,
        })
        assert rejected.status_code == 400
        assert "date_format" in rejected.json()["error"]
        assert unknown not in rejected.text
        assert client.get("/api/config").json() == before
        saved = client.post("/api/config", json={
            "changes": {"date_format": "dmy_slash"}, "expected_revision": revision,
        })
        assert saved.status_code == 200
        assert saved.json() == {
            "status": "live", "changed": ["date_format"], "revision": revision + 1,
        }
        after = client.get("/api/config").json()
        assert after["settings"]["date_format"] == "dmy_slash"
        assert after["revision"] == revision + 1
        assert state.settings.date_format == "dmy_slash"
        assert replans == [] and context.config_generation == generation


@pytest.mark.skipif(NODE is None, reason="Node is not installed")
@pytest.mark.parametrize("zone", ["America/Los_Angeles", "Pacific/Kiritimati"])
def test_dates_use_the_written_calendar_or_an_explicit_household_zone(zone):
    script = f"""
import assert from 'node:assert/strict';
import {{formatDate, formatDateTime, utcToHousehold}} from {json.dumps(DATES.as_uri())};
const at = '2026-01-16T00:15:00+14:00';
const now = '2026-12-05T08:00:00+14:00';
assert.equal(formatDate(at, 'dmy_dash', now), '16-01-2026');
assert.equal(formatDate(at, 'dmy_slash', now), '16/01/2026');
assert.equal(formatDate(at, 'iso', now), '2026-01-16');
assert.equal(formatDate(at, 'long', now), 'Friday 16 January');
assert.equal(formatDate('2025-01-16', 'long', now), 'Thursday 16 January 2025');
for (const unknown of ['a private invalid value', 'constructor', null, undefined]) {{
    assert.equal(formatDate(at, unknown, now), '16-01-2026');
}}
assert.equal(formatDate('2026-02-30', 'iso', now), '');
const utc = '2025-12-31T23:30:00Z';
assert.equal(utcToHousehold(utc), utc);
assert.equal(utcToHousehold(utc, 'invalid zone'), utc);
assert.equal(formatDateTime(utc, 'iso', now), '2025-12-31 at 23:30');
const converted = utcToHousehold(utc, 'Europe/Paris');
assert.equal(formatDateTime(converted, 'long', converted), 'Thursday 1 January at 00:30');
"""
    subprocess.run([NODE, "--input-type=module", "-e", script], check=True, timeout=30,
                   env={**os.environ, "TZ": zone})
