"""The editable Settings contract, in the browser helpers and through ingress."""

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from ha_spark.api.server import AppState
from ha_spark.config import Settings, field_metadata
from ha_spark.devices import inverter_device
from ha_spark.devices.execution import Ownership, execution_context
from tests.api_helpers import owner_client
from tests.authority_helpers import seed_authority, seed_settings
from tests.test_solis_power_switch import FakeRest

STATIC = Path(__file__).resolve().parents[1] / "ha_spark" / "api" / "static"
CONFIG = "/api/config"


def node(script):
    binary = shutil.which("node")
    if binary is None:
        pytest.skip("Node is not installed")
    fields = json.dumps((STATIC / "settings_fields.js").as_uri())
    section = json.dumps((STATIC / "settings_section.js").as_uri())
    result = subprocess.run(
        [binary, "--input-type=module", "-e", f'''
            import assert from "node:assert/strict";
            import {{SECTIONS, NOT_SHOWN}} from {fields};
            import {{draftDiff, parseFieldValue, sectionGist, conflictRows, settingsEditable,
                saveSection}} from {section};
            {script}
        '''], capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_field_coverage_and_model_defaults():
    sections, not_shown = json.loads(node("console.log(JSON.stringify([SECTIONS, NOT_SHOWN]));"))
    expected = {
        "Planning": "min_soc target_soc_cap charge_buffer_pct buffer_mode charge_strategy "
        "balancing_charge_enabled plan_run_time",
        "Tariff": "tariff_provider rate_offpeak_gbp_kwh rate_peak_gbp_kwh rate_export_gbp_kwh "
        "dynamic_rates_entity dynamic_rates_entity_tomorrow free_electricity_enabled "
        "happy_hour_enabled happy_hour_import_entity",
        "Solar and forecast": "solar_percentile solar_haircut_k forecast_days load_model "
        "solar_today_entity solar_tomorrow_entity outdoor_weather_entity latitude longitude",
        "Household": "expected_load_kwh away_load_factor guests_load_factor person_entities "
        "heatpump_energy_entity",
        "Notifications": "notify_service v2l_notify_service",
        "Data sources": "octopus_api_key octopus_account_number octopus_mpan octopus_meter_serial "
        "octopus_product_code octopus_tariff_code export_event_provider axle_api_key "
        "axle_event_entity axle_event_rate_gbp_kwh consumption_energy_entity "
        "backfill_source_entity",
        "Display": "date_format activity_retention",
    }
    assert [section["title"] for section in sections] == list(expected)
    assert {section["title"]: [f["key"] for f in section["fields"]] for section in sections} == {
        title: names.split() for title, names in expected.items()
    }
    metadata = field_metadata()
    addon = {key for key, field in metadata.items() if field["owner"] == "addon"}
    fields = [field for section in sections for field in section["fields"]]
    keys = {field["key"] for field in fields}
    assert len(keys) == len(fields)
    assert len(set(not_shown)) == len(not_shown)
    assert keys.isdisjoint(not_shown)
    assert keys | set(not_shown) == addon
    hidden = {
        "ollama_url", "octopus_api_url", "octopus_backend_api_url", "axle_api_url", "agent_surface",
        "agent_expose_port", "hold_degraded_minutes", "carbon_region",
    } | {key for key in metadata if key.startswith(("soc_", "readiness_"))
         or key.endswith("_max_age_seconds")}
    assert keys.isdisjoint(hidden)
    model = Settings.model_json_schema()["properties"]
    for field in fields:
        key = field["key"]
        assert (field["control"] == "secret") == metadata[key]["secret"]
        if not metadata[key]["secret"]:
            assert field["default"] == model[key]["default"], key
        if field["control"] == "select":
            assert set(field["choices"]) == {str(value) for value in model[key]["enum"]}, key


def test_draft_diff_and_parsing_do_not_send_untouched_values_or_secrets():
    node('''
        const fields = SECTIONS.flatMap(s => s.fields);
        const field = key => fields.find(f => f.key === key);
        const view = {settings: {min_soc: 20, latitude: null, forecast_days: 21,
            octopus_api_key: {secret: true, set: true}, person_entities: "person.a,person.b",
            free_electricity_enabled: true, solar_percentile: 50, octopus_mpan: ""},
            inputs: ["forecast_days"]};
        assert.deepEqual(draftDiff(fields, view, {min_soc: "20", forecast_days: null,
            person_entities: "person.a, person.b", latitude: "0", free_electricity_enabled: false,
            solar_percentile: "10", octopus_mpan: "00123"}, {octopus_api_key: ""}),
            {forecast_days: null, latitude: 0, free_electricity_enabled: false,
                solar_percentile: 10, octopus_mpan: "00123"});
        assert.deepEqual(draftDiff(fields, view, {}), {});
        assert.deepEqual(draftDiff(fields, view, {min_soc: null}), {});
        assert.deepEqual(draftDiff(fields, view, {octopus_api_key: {clear: true}}),
            {octopus_api_key: {clear: true}});
        assert.deepEqual(draftDiff(fields, view, {}, {octopus_api_key: "replacement"}),
            {octopus_api_key: "replacement"});
        assert.equal(parseFieldValue(field("forecast_days"), ""), undefined);
        assert.equal(parseFieldValue(field("solar_percentile"), "10"), 10);
        assert.equal(parseFieldValue(field("solar_percentile"), 50), 50);
        for (const invalid of ["invalid", "", "11"]) {
            assert.equal(parseFieldValue(field("solar_percentile"), invalid), undefined);
        }
        assert.equal(parseFieldValue(field("person_entities"), "person.a\\n,person.b"),
            "person.a,person.b");
        assert.equal(parseFieldValue(field("min_soc"), "Infinity"), undefined);
        assert.equal(parseFieldValue(field("activity_retention"), ""), null);
        assert.equal(parseFieldValue(field("plan_run_time"), "22:30"), "22:30");
    ''')


def test_conflict_reloads_without_retry_and_keeps_draft_for_review():
    node('''
        const fields = SECTIONS.flatMap(s => s.fields);
        const draft = {min_soc: "25"};
        const config = {revision: 1, status: "live", inputs: [], metadata: {},
            settings: {min_soc: 20, target_soc_cap: 90,
                octopus_api_key: {secret: true, set: true}}};
        const latest = {...config, revision: 2, settings: {...config.settings, min_soc: 30}};
        const calls = [];
        globalThis.fetch = async (url, options) => {
            calls.push(options.method ?? "GET");
            assert.equal(url, "api/config");
            if (!options.method) return new Response(JSON.stringify(latest));
            assert.equal(options.headers["X-HA-Spark-Request"], "config");
            assert.equal(options.headers["Content-Type"], "application/json");
            assert.deepEqual(JSON.parse(options.body), {expected_revision: 1, changes: {min_soc: 25,
                octopus_api_key: "discard-this-key"}});
            return new Response('{"error":"conflict","revision":2}', {status: 409});
        };
        const changes = {min_soc: 25, octopus_api_key: "discard-this-key"};
        const result = await saveSection(config, draft, changes);
        assert.deepEqual(calls, ["POST", "GET"]);
        assert.equal(result.kind, "conflict");
        assert.equal(result.draft, draft);
        assert.deepEqual(result.config, latest);
        assert.deepEqual(conflictRows(fields, latest, draft, ["octopus_api_key"]), [
            {key: "min_soc", label: "Lowest battery level", yours: "25 %", saved: "30 %"},
            {key: "octopus_api_key", label: "Octopus API key",
                yours: "Replace key (enter it again)", saved: "Set"},
        ]);
        assert.doesNotMatch(JSON.stringify(result), /discard-this-key/);
        assert.equal(sectionGist(SECTIONS[0], latest), "Keep 30 %, charge up to 90 %");
    ''')


def test_refused_and_unknown_saves_keep_draft():
    node('''
        const config = {revision: 2, status: "live"};
        const draft = {activity_retention: "bad"};
        let posts = 0;
        globalThis.fetch = async () => {
            if (++posts === 1) {
                return new Response('{"error":"Invalid activity_retention"}', {status: 400});
            }
            throw new Error("lost reply");
        };
        const refused = await saveSection(config, draft, draft);
        assert.deepEqual(refused, {kind: "refused", draft, message: "Invalid activity_retention"});
        const unknown = await saveSection(config, draft, draft);
        assert.equal(unknown.draft, draft);
        assert.equal(unknown.kind, "unknown");
        assert.match(unknown.message, /outcome unknown.*Reload/);
        assert.equal(posts, 2);
        assert.equal(settingsEditable(config, {needsReload: true}), false);
        assert.equal(settingsEditable(config, {busy: true}), false);
        assert.equal(settingsEditable(config, {blocked: true}), false);
        assert.equal(settingsEditable({...config, save_failed: true}), false);
        assert.equal(settingsEditable({...config, save_failed: false}), true);
        assert.equal(settingsEditable(config), true);
    ''')


def test_pending_restart_locks_every_section_even_if_it_was_saved_elsewhere():
    node('''
        const config = {status: "pending_restart", settings: {min_soc: 20}};
        assert.equal(settingsEditable(config), false);
        for (const section of SECTIONS) {
            assert.equal(sectionGist(section, config), "Saved, restart needed");
        }
    ''')


@pytest.fixture
def state(tmp_path, monkeypatch):
    context = execution_context()
    monkeypatch.setattr(context, "authority", None)
    monkeypatch.setattr(context, "config_generation", context.config_generation)
    service = seed_settings(tmp_path, settings=Settings(
        ha_url="http://ha.test", ha_token="test", db_path=str(tmp_path / "energy.db"),
        solis_control_hub="solis_control", solis_fallback_current_a=20,
    ))
    service.request_replan = Mock()
    return AppState(service.settings, service.options_path, settings_service=service)


def save(client, revision, **changes):
    return client.post(CONFIG, json={"expected_revision": revision, "changes": changes})


def test_secrets_are_masked_after_save(state, caplog):
    caplog.set_level("INFO")
    key = "octopus-test-key-not-for-output"
    with owner_client(state) as client:
        revision = client.get(CONFIG).json()["revision"]
        saved = save(client, revision, octopus_api_key=key)
        assert saved.status_code == 200
        assert key not in saved.text
        view = client.get(CONFIG)
        assert key not in view.text
        assert view.json()["settings"]["octopus_api_key"] == {"secret": True, "set": True}
        cleared = save(client, view.json()["revision"], octopus_api_key={"clear": True})
        assert cleared.is_success
        assert client.get(CONFIG).json()["settings"]["octopus_api_key"] == {
            "secret": True, "set": False,
        }
    assert key not in caplog.text


def test_two_tabs_do_not_overwrite_and_observe_stays_observe(state):
    store = seed_authority(state.settings, "observe")
    original = store.state
    with owner_client(state) as tab_one, owner_client(state) as tab_two:
        first = tab_one.get(CONFIG).json()
        second = tab_two.get(CONFIG).json()
        assert first == second
        assert save(tab_one, first["revision"], min_soc=25).status_code == 200
        response = save(tab_two, second["revision"], min_soc=30, target_soc_cap=85)
        assert response.status_code == 409
        assert response.json() == {"error": "conflict", "revision": first["revision"] + 1}
        view = tab_two.get(CONFIG).json()
        assert view["settings"]["min_soc"] == 25
        assert view["settings"]["target_soc_cap"] == first["settings"]["target_soc_cap"]
        assert "operating_mode" not in view["settings"]
    assert store.state == original
    assert store.state.committed_mode == "observe"
    state.settings_service.request_replan.assert_called_once_with()


def test_external_pending_restart_leaves_running_values_and_refuses_stale_tab(state):
    with owner_client(state) as client:
        before = client.get(CONFIG).json()
        saved = state.settings_service.save(
            {"agent_surface": "on", "min_soc": 25}, before["revision"], "cli",
        )
        assert saved["status"] == "pending_restart"
        assert save(client, before["revision"], min_soc=30).status_code == 409
        after = client.get(CONFIG).json()
        assert after["revision"] == saved["revision"]
        assert after["status"] == "pending_restart"
        assert after["settings"] == before["settings"]
    state.settings_service.request_replan.assert_not_called()


async def test_min_soc_saved_after_planning_fences_the_optimise_write(state):
    seed_authority(state.settings, "optimise")
    context = execution_context()
    rest = FakeRest()
    running = state.settings
    with context.planning(), owner_client(state) as client:
        device = inverter_device(running, rest)
        assert context.gate.mode_for(Ownership.CHARGING, running.devices[0], running) == "on"
        revision = client.get(CONFIG).json()["revision"]
        assert save(client, revision, min_soc=25).status_code == 200
        assert state.settings.min_soc == 25
        assert (await device.set_charge_rate(1000)).startswith("[REFUSED] stale config")
        assert not rest.calls
