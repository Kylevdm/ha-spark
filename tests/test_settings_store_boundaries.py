"""Seed compatibility, restart recovery and sanitised service/API boundaries."""

from __future__ import annotations

import asyncio
import json
import os
import traceback
from pathlib import Path

import pytest
import respx
import yaml
from fastapi.testclient import TestClient

from ha_spark import cli, settings_service
from ha_spark.api.server import AppState, build_app
from ha_spark.config import _SECRET_OPTION_KEYS, ConfigError, Settings
from ha_spark.daemon_channel import DaemonChannel
from ha_spark.energy import scheduler
from ha_spark.settings_service import ConfigurationRepair, RevisionConflict, SettingsService
from tests.api_helpers import OWNER_CONFIG_HEADERS
from tests.test_settings_store import preserve_fence as preserve_fence
from tests.test_settings_store import store

CANARY = "CANARY-5f3a"
FIXTURE = Path(__file__).parent / "fixtures" / "addon-config-0.24.yaml"


@pytest.mark.parametrize("edited", [False, True])
def test_legacy_fixture_seeds_equivalent_effective_settings(tmp_path, edited, caplog):
    options = yaml.load(FIXTURE.read_text(), Loader=yaml.BaseLoader)["options"]
    options["db_path"] = str(tmp_path / "ha_spark.db")
    if edited:
        options.update(
            {
                "min_soc": 25,
                "inverter_power_switch_entity": "select.owner",
                "octopus_api_key": CANARY,
                "axle_api_key": CANARY,
                "agent_api_token": CANARY,
                "proactive_mode": "on",
            }
        )
    (tmp_path / "options.json").write_text(json.dumps(options))
    service = store(tmp_path)
    actual = service.load(writable=True)
    expected = Settings(**(options | {"ha_url": "http://ha.test", "ha_token": "test"}))
    assert actual.model_dump() == expected.model_dump()
    document = json.loads((tmp_path / "ha_spark_config.json").read_text())
    # The 0.24 options carry the hub; with the empty 0.31 default it is now an input.
    # Their 3.2 kW ceiling is no longer the default (3.68 kW), so it is kept too.
    assert document["settings"] == {
        "solis_control_hub": "solis_control", "battery_discharge_ceiling_kw": "3.2",
    } | (
        {"min_soc": 25, "inverter_power_switch_entity": "select.owner"} if edited else {}
    )
    assert CANARY not in json.dumps(document)
    saved_secrets = json.loads((tmp_path / "ha_spark_secrets.json").read_text())["secrets"]
    assert "agent_api_token" not in document["settings"] and "agent_api_token" not in saved_secrets
    assert "agent_exposure" not in document["settings"] and "agent_exposure" not in saved_secrets
    assert "Ignoring deprecated agent settings" in caplog.text
    assert CANARY not in caplog.text
    assert "v2l_budget_kwh, v2l_preferred_rate_kw" in caplog.text


def test_saved_pair_drops_retired_v2l_options(tmp_path, caplog):
    service = store(tmp_path)
    service.load(writable=True)
    path = tmp_path / "ha_spark_config.json"
    document = json.loads(path.read_text())
    document["settings"].update(v2l_budget_kwh=CANARY, v2l_preferred_rate_kw=1.5,
                                v2l_max_rate_kw=1.0)
    path.write_text(json.dumps(document))
    service = store(tmp_path)
    assert service.load(writable=True).v2l_max_rate_kw == 1.0
    warning = "Ignoring deprecated options: v2l_budget_kwh, v2l_preferred_rate_kw"
    assert warning in caplog.text
    assert CANARY not in caplog.text
    assert service.revision == 1
    # Loading never writes; the retired keys go with the next save.
    assert json.loads(path.read_text()) == document

    caplog.clear()
    service.import_document(document["settings"], 1, "import")
    assert warning in caplog.text
    assert json.loads(path.read_text())["settings"] == {
        "v2l_max_rate_kw": 1.0, "solis_control_hub": "solis_control",
    }


def test_saved_pair_drops_the_shared_token_from_both_documents(tmp_path, caplog):
    service = store(tmp_path)
    service.load(writable=True)
    ordinary = tmp_path / "ha_spark_config.json"
    secret = tmp_path / "ha_spark_secrets.json"
    config = json.loads(ordinary.read_text())
    secrets = json.loads(secret.read_text())
    config["settings"].update(agent_api_token="old-ordinary-token", agent_exposure="read_write")
    secrets["secrets"].update(agent_api_token="old-secret-token", agent_exposure="read_act",
                              octopus_api_key=CANARY)
    ordinary.write_text(json.dumps(config))
    secret.write_text(json.dumps(secrets))
    service = store(tmp_path)
    assert service.load(writable=True).octopus_api_key == CANARY
    assert service.revision == 1
    assert json.loads(ordinary.read_text()) == config
    assert json.loads(secret.read_text()) == secrets
    assert "Ignoring deprecated agent settings" in caplog.text
    view = json.dumps(service.read_view()) + json.dumps(service.export())
    assert "agent_api_token" not in view and "agent_exposure" not in view
    for canary in ("old-ordinary-token", "old-secret-token", CANARY):
        assert canary not in view + caplog.text

    service.import_document({
        "agent_api_token": "old-import-token", "agent_exposure": CANARY, "min_soc": 25,
    }, 1, "import")
    assert store(tmp_path).load().min_soc == 25
    saved = ordinary.read_text() + secret.read_text()
    assert "agent_api_token" not in saved and "agent_exposure" not in saved
    assert json.loads(secret.read_text())["secrets"] == {"octopus_api_key": CANARY}
    assert "old-import-token" not in caplog.text
    # The first save after upgrading copies the pre-0.47 pair into the
    # rollback documents; those hold no retired key either.
    rollback = json.loads((tmp_path / "ha_spark_config.json.prev").read_text())
    rollback_secrets = json.loads((tmp_path / "ha_spark_secrets.json.prev").read_text())
    stored = json.dumps(rollback) + json.dumps(rollback_secrets)
    for token in ("agent_api_token", "agent_exposure", "old-ordinary-token",
                  "old-secret-token", "old-import-token"):
        assert token not in stored
    assert rollback_secrets["secrets"] == {"octopus_api_key": CANARY}
    assert rollback["revision"] == 1 and rollback_secrets["revision"] == 1


@pytest.mark.parametrize("failed_member", ["ha_spark_config.json", "ha_spark_secrets.json"])
def test_backup_inspection_failure_aborts_save(tmp_path, monkeypatch, caplog, failed_member):
    service = store(tmp_path)
    service.load(writable=True)
    current = {}
    for name, member in (("ha_spark_config.json", "settings"),
                         ("ha_spark_secrets.json", "secrets")):
        path = tmp_path / name
        document = json.loads(path.read_text())
        document[member]["agent_api_token"] = CANARY
        current[path] = json.dumps(document)
        path.write_text(current[path])
    service = store(tmp_path)
    service.load(writable=True)

    read_json = settings_service._read_json

    def fail_inspection(path):
        if path == tmp_path / failed_member:
            raise ConfigError(CANARY)
        return read_json(path)

    monkeypatch.setattr(settings_service, "_read_json", fail_inspection)
    with pytest.raises(ConfigError, match="^Configuration file unreadable$") as error:
        service.save({"min_soc": 25}, 1, "cli")

    assert service.revision == 1
    for path, content in current.items():
        assert path.read_text() == content
    assert all(CANARY not in path.read_text() for path in tmp_path.glob("*.prev"))
    assert CANARY not in caplog.text + "".join(traceback.format_exception(error.value))


def test_commit_cleanup_continues_after_unlink_failure(tmp_path, monkeypatch):
    service = store(tmp_path)
    service.load(writable=True)
    original_unlink = Path.unlink
    attempted = []

    def fail_first_unlink(path, *, missing_ok=False):
        if path.parent == tmp_path and path.name.startswith(".ha_spark_config.json."):
            attempted.append(path)
            raise OSError
        original_unlink(path, missing_ok=missing_ok)

    def fail_backup_sync():
        raise OSError

    monkeypatch.setattr(Path, "unlink", fail_first_unlink)
    monkeypatch.setattr(service, "_sync_directory", fail_backup_sync)
    with pytest.raises(ConfigError, match="^Configuration save failed; restart required$"):
        service.save({"min_soc": 25}, 1, "cli")

    assert len(attempted) == 1 and attempted[0].exists()
    assert not list(tmp_path.glob(".ha_spark_secrets.json.*"))


def test_sanitised_previous_pair_still_recovers(tmp_path):
    service = store(tmp_path)
    service.load(writable=True)
    ordinary = tmp_path / "ha_spark_config.json"
    secret = tmp_path / "ha_spark_secrets.json"
    config = json.loads(ordinary.read_text())
    secrets = json.loads(secret.read_text())
    config["settings"].update(agent_api_token="old-ordinary-token",
                              agent_exposure="read_write")
    secrets["secrets"].update(agent_api_token="old-secret-token", octopus_api_key=CANARY)
    ordinary.write_text(json.dumps(config))
    secret.write_text(json.dumps(secrets))
    service = store(tmp_path)
    assert service.load(writable=True).octopus_api_key == CANARY
    service.import_document({"min_soc": 25}, 1, "import")
    # A current pair with mismatched revisions recovers from the sanitised
    # rollback copy: revision 1, the other secrets kept, no retired key.
    damaged = json.loads(secret.read_text())
    damaged["revision"] = 3
    secret.write_text(json.dumps(damaged))
    service = store(tmp_path)
    assert service.load(writable=True).octopus_api_key == CANARY
    assert service.revision == 1
    for name in ("ha_spark_config.json", "ha_spark_secrets.json",
                 "ha_spark_config.json.prev", "ha_spark_secrets.json.prev"):
        stored = (tmp_path / name).read_text()
        for token in ("agent_api_token", "agent_exposure",
                      "old-ordinary-token", "old-secret-token"):
            assert token not in stored


def test_clean_previous_pair_is_still_hard_linked(tmp_path):
    service = store(tmp_path)
    service.load(writable=True)
    before = {
        name: (tmp_path / name).read_bytes()
        for name in ("ha_spark_config.json", "ha_spark_secrets.json")
    }
    service.import_document({"min_soc": 25}, service.revision, "import")
    # A pair without retired keys keeps the hard-linked, byte-identical rollback copy.
    for name, content in before.items():
        assert (tmp_path / (name + ".prev")).read_bytes() == content


def test_repair_import_drops_shared_token_without_losing_other_secrets(tmp_path, caplog):
    service = store(tmp_path)
    service.load(writable=True)
    ordinary = tmp_path / "ha_spark_config.json"
    secret = tmp_path / "ha_spark_secrets.json"
    config = json.loads(ordinary.read_text())
    config["settings"].update(agent_api_token="old-ordinary-token", agent_exposure="read_write",
                              unrelated=CANARY)
    ordinary.write_text(json.dumps(config))
    secret.write_text(json.dumps({"revision": 1, "secrets": {
        "agent_api_token": "old-secret-token", "agent_exposure": "old-exposure-canary",
        "axle_api_key": "supplier-secret",
    }}))

    service = store(tmp_path)
    with pytest.raises(ConfigurationRepair, match="Unknown configuration fields: 1"):
        service.load(writable=True)
    service.import_document({"agent_api_token": "old-import-token", "agent_exposure": "read_act"},
                            service.repair_token(), "import")
    assert service.repair is None
    assert service.settings.axle_api_key == "supplier-secret"
    saved = ordinary.read_text() + secret.read_text()
    assert "agent_api_token" not in saved and "agent_exposure" not in saved
    assert "Ignoring deprecated agent settings" in caplog.text
    for canary in ("old-ordinary-token", "old-secret-token", "old-import-token", CANARY,
                   "supplier-secret", "old-exposure-canary"):
        assert canary not in caplog.text + json.dumps(service.read_view())


def test_tariff_refusal_carries_no_input_in_its_exception_chain(tmp_path):
    service = store(tmp_path)
    service.load(writable=True)
    with pytest.raises(ConfigError) as excinfo:
        service.save({"charge_window_start": CANARY}, 1, "seed")
    chain = "".join(traceback.format_exception(excinfo.value))
    assert "charge_window_start" in chain
    assert CANARY not in chain


@pytest.mark.parametrize("field", sorted(_SECRET_OPTION_KEYS))
def test_secret_wire_forms_and_clear_survive_restart(tmp_path, field, caplog):
    service = store(tmp_path)
    service.load(writable=True)
    result = service.save({field: CANARY}, 1, "seed")
    assert result["revision"] == 2
    service.save({field: "***", "min_soc": 22}, 2, "seed")
    service.save({"min_soc": None}, 3, "seed")
    assert getattr(store(tmp_path).load(), field) == CANARY
    assert service.read_view()["settings"][field] == {"secret": True, "set": True}
    service.save({field: {"clear": True}}, 4, "seed")
    fresh = store(tmp_path)
    assert getattr(fresh.load(), field) == ""
    assert fresh.read_view()["settings"][field] == {"secret": True, "set": False}
    assert CANARY not in json.dumps(result) + json.dumps(fresh.read_view()) + caplog.text


def test_stale_revision_conflict_changes_nothing(tmp_path):
    service = store(tmp_path)
    service.load(writable=True)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    snapshot = service.settings
    with pytest.raises(RevisionConflict) as error:
        service.save({"min_soc": 22}, 0, "seed")
    assert error.value.revision == 1
    assert service.settings is snapshot
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}


@pytest.mark.parametrize(
    "payload",
    [
        '{"expected_revision": 1, "changes": {"' + CANARY + '": "x"}}',
        '{"expected_revision": true, "changes": {}}',
        '{"expected_revision": "1", "changes": {}}',
        '{"expected_revision": 1, "changes": {}, "' + CANARY + '": 1}',
        '{"expected_revision": 1, "changes": {"tariff_provider": "' + CANARY + '"}}',
        '{"' + CANARY + '": invalid JSON}',
    ],
)
def test_ingress_bad_bodies_never_echo_input_or_change_pair(tmp_path, payload, caplog):
    service = store(tmp_path)
    service.load(writable=True)
    state = AppState(service.settings, service.options_path, settings_service=service)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    with TestClient(build_app(state, ingress_peer="testclient")) as client:
        response = client.post(
            "/api/config",
            content=payload,
            headers=OWNER_CONFIG_HEADERS | {"Content-Type": "application/json"},
        )
    assert response.status_code == 400
    assert CANARY not in response.text + caplog.text
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}


def test_ingress_stale_revision_returns_current_revision(tmp_path):
    service = store(tmp_path)
    service.load(writable=True)
    state = AppState(service.settings, service.options_path, settings_service=service)
    with TestClient(
        build_app(state, ingress_peer="testclient"), headers=OWNER_CONFIG_HEADERS
    ) as client:
        body = {"expected_revision": 1, "changes": {"min_soc": 22}}
        assert client.post("/api/config", json=body).json()["status"] == "live"
        response = client.post("/api/config", json=body)
    assert response.status_code == 409
    assert response.json() == {"error": "conflict", "revision": 2}


@pytest.mark.parametrize("operation,steps", [("replace", 3), ("fsync", 5)])
def test_seed_crash_before_or_after_marker_restarts_safely(tmp_path, monkeypatch, operation, steps):
    for step in range(1, steps + 1):
        directory = tmp_path / str(step)
        directory.mkdir()
        legacy = directory / "options.json"
        legacy.write_text(json.dumps({"min_soc": 23, "octopus_api_key": CANARY}))
        service = store(directory)
        original = getattr(os, operation)
        calls = 0

        def fault(*args, _step=step, _original=original, **kwargs):
            nonlocal calls
            calls += 1
            if calls == _step:
                raise OSError(CANARY)
            return _original(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(os, operation, fault)
            with pytest.raises(ConfigError) as error:
                service.load(writable=True)
            assert CANARY not in str(error.value)
        restarted = store(directory)
        settings = restarted.load(writable=True)
        assert (settings.min_soc, settings.octopus_api_key) == (23, CANARY)
        assert restarted.revision == 1
        assert (directory / "ha_spark_config.initialised").is_file()


def test_read_only_mismatch_recovery_does_not_write(tmp_path):
    service = store(tmp_path)
    service.load(writable=True)
    service.save({"min_soc": 22, "octopus_api_key": "old"}, 1, "seed")
    path = tmp_path / "ha_spark_secrets.json"
    document = json.loads(path.read_text())
    document["revision"] = 3
    document["secrets"]["octopus_api_key"] = "new"
    path.write_text(json.dumps(document))
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    # The previous pair is revision 1 (defaults), never the mixed current pair.
    fresh = store(tmp_path)
    assert fresh.load().min_soc == 20
    assert fresh.settings.octopus_api_key == ""
    assert fresh.revision == 1
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    fresh.load(writable=True)
    assert json.loads(path.read_text())["revision"] == 1


@pytest.mark.parametrize(
    "content,reason",
    [
        ('{"' + CANARY + '": invalid}', "JSON"),
        (json.dumps({"schema_version": 2, "revision": 1, "settings": {}}), "schema_version"),
        (
            json.dumps(
                {"schema_version": 1, "revision": 1, "settings": {"tariff_provider": CANARY}}
            ),
            "tariff_provider",
        ),
    ],
)
def test_invalid_marked_document_fails_cleanly(tmp_path, content, reason, caplog):
    service = store(tmp_path)
    service.load(writable=True)
    (tmp_path / "ha_spark_config.json").write_text(content)
    with pytest.raises(ConfigError, match=reason) as error:
        store(tmp_path).load()
    assert CANARY not in str(error.value) + caplog.text


def test_unreadable_store_fails_cleanly_without_reseed(tmp_path, monkeypatch, caplog):
    store(tmp_path).load(writable=True)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    original = Path.read_text

    def unreadable(path, *args, **kwargs):
        if path.name == "ha_spark_secrets.json":
            raise OSError(CANARY)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    with pytest.raises(ConfigError, match="unreadable") as error:
        store(tmp_path).load(writable=True)
    assert CANARY not in str(error.value) + caplog.text
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}


def test_secrets_temporary_is_private_before_first_write(tmp_path, monkeypatch):
    original = os.fdopen
    checked = []

    def check(fd, *args, **kwargs):
        assert os.fstat(fd).st_mode & 0o777 == 0o600
        assert os.fstat(fd).st_size == 0
        checked.append(fd)
        return original(fd, *args, **kwargs)

    (tmp_path / "options.json").write_text(json.dumps({"octopus_api_key": CANARY}))
    with monkeypatch.context() as patch:
        patch.setattr(os, "fdopen", check)
        store(tmp_path).load(writable=True)
    assert len(checked) == 3  # document, secrets and marker; all private from creation


def test_read_only_save_refused_without_creating_files(tmp_path):
    service = store(tmp_path)
    service.load()
    with pytest.raises(ConfigError, match="running daemon"):
        service.save({"min_soc": 22}, 0, "seed")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("db_path", [None, CANARY])
def test_nondefault_legacy_db_path_refused_before_any_write(tmp_path, db_path):
    (tmp_path / "options.json").write_text(json.dumps({"db_path": db_path, "min_soc": 23}))
    with pytest.raises(ConfigError, match="move the database first") as error:
        store(tmp_path).load(writable=True)
    assert CANARY not in str(error.value)
    assert [p.name for p in tmp_path.iterdir()] == ["options.json"]


@pytest.mark.parametrize(
    "changes",
    [
        {"devices": ""},
        {"devices": False},
        {"octopus_api_key": False},
        {"axle_api_key": []},
    ],
)
def test_invalid_falsy_legacy_values_are_not_silently_dropped(tmp_path, changes):
    (tmp_path / "options.json").write_text(json.dumps(changes))
    with pytest.raises(ConfigError):
        store(tmp_path).load(writable=True)
    assert [p.name for p in tmp_path.iterdir()] == ["options.json"]


def test_writable_load_never_skips_whole_candidate_validation(tmp_path):
    (tmp_path / "options.json").write_text('{"charge_window_start": "invalid"}')
    with pytest.raises(ConfigError, match="window_start"):
        store(tmp_path).load(validate=False, writable=True)
    assert [p.name for p in tmp_path.iterdir()] == ["options.json"]


def test_unmarked_pair_and_temporary_files_are_not_trusted(tmp_path):
    service = store(tmp_path)
    service.load(writable=True)
    service.save({"min_soc": 40}, 1, "seed")
    (tmp_path / "ha_spark_config.initialised").unlink()
    (tmp_path / ".ha_spark_secrets.json.crashed").write_text(CANARY)
    (tmp_path / "options.json").write_text('{"min_soc": 23}')
    fresh = store(tmp_path)
    assert fresh.load().min_soc == 23
    assert (tmp_path / ".ha_spark_secrets.json.crashed").exists()
    assert fresh.load(writable=True).min_soc == 23
    assert fresh.revision == 1
    assert not (tmp_path / ".ha_spark_secrets.json.crashed").exists()
    assert not (tmp_path / "ha_spark_config.json.prev").exists()


def test_mismatched_pair_without_previous_fails_cleanly(tmp_path):
    service = store(tmp_path)
    service.load(writable=True)
    (tmp_path / "ha_spark_secrets.json").write_text('{"revision": 2, "secrets": {}}')
    with pytest.raises(ConfigError, match="revision mismatch"):
        store(tmp_path).load(writable=True)


def test_invalid_previous_pair_is_not_restored_before_validation(tmp_path):
    service = store(tmp_path)
    service.load(writable=True)
    service.save({"min_soc": 22}, 1, "seed")
    (tmp_path / "ha_spark_secrets.json").write_text('{"revision": 3, "secrets": {}}')
    previous = tmp_path / "ha_spark_config.json.prev"
    document = json.loads(previous.read_text())
    document["settings"]["tariff_provider"] = CANARY
    previous.write_text(json.dumps(document))
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    with pytest.raises(ConfigError, match="tariff_provider"):
        store(tmp_path).load(writable=True)
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}


@pytest.mark.parametrize("missing_secret", [False, True])
def test_newer_schema_is_never_overwritten_from_previous_pair(tmp_path, missing_secret):
    service = store(tmp_path)
    service.load(writable=True)
    service.save({"min_soc": 22}, 1, "seed")
    path = tmp_path / "ha_spark_config.json"
    document = json.loads(path.read_text())
    document["schema_version"] = 2
    path.write_text(json.dumps(document))
    if missing_secret:
        (tmp_path / "ha_spark_secrets.json").unlink()
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    with pytest.raises(ConfigError, match="schema_version"):
        store(tmp_path).load(writable=True)
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}


def test_seed_unknown_keys_are_counted_without_echo(tmp_path, caplog):
    (tmp_path / "options.json").write_text(json.dumps({CANARY: "value", "min_soc": 23}))
    assert store(tmp_path).load(writable=True).min_soc == 23
    assert "Ignoring 1 unknown legacy options" in caplog.text
    assert CANARY not in caplog.text


@pytest.mark.parametrize("initialised", [False, True])
def test_invalid_bootstrap_log_level_is_secret_safe(tmp_path, initialised):
    if initialised:
        store(tmp_path).load(writable=True)
    (tmp_path / "options.json").write_text(json.dumps({"log_level": CANARY}))
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    with pytest.raises(ConfigError, match="log_level") as error:
        store(tmp_path).load(writable=True)
    assert CANARY not in str(error.value)
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}


@respx.mock
@pytest.mark.parametrize("commit_failure", [False, True])
def test_run_config_failure_exits_two_without_echo_or_hardware(
    tmp_path,
    monkeypatch,
    capsys,
    commit_failure,
):
    service = store(tmp_path)
    repairs = []
    if commit_failure:

        def fail(*args, **kwargs):
            raise OSError(CANARY)

        monkeypatch.setattr(os, "replace", fail)
    else:
        (tmp_path / "options.json").write_text(json.dumps({"tariff_provider": CANARY}))

        async def repair(daemon_service, channel):
            repairs.append(daemon_service.read_view())
            raise asyncio.CancelledError

        monkeypatch.setattr(scheduler, "_serve_repair", repair)
    monkeypatch.setattr(cli, "load_settings", lambda: service.load())
    monkeypatch.setattr(cli, "setup_logging", lambda level: None)
    monkeypatch.setattr(scheduler, "OPTIONS_PATH", tmp_path / "options.json")
    code = cli.main(["run"])
    output = capsys.readouterr()
    if commit_failure:
        assert code == 2
        assert "Configuration error:" in output.err
    else:
        # #463: a seed whose legacy values fail validation starts configuration
        # repair instead of exiting.
        assert code == 0
        assert [view["status"] for view in repairs] == ["configuration_repair"]
    assert CANARY not in output.err + output.out + json.dumps(repairs)
    assert not (tmp_path / "ha_spark_config.initialised").exists()


def test_only_log_level_remains_a_supervisor_bootstrap_option(tmp_path):
    service = store(tmp_path)
    service.load(writable=True)
    (tmp_path / "options.json").write_text('{"log_level": "DEBUG", "min_soc": 40}')
    settings = store(tmp_path).load()
    assert settings.min_soc == 20
    assert settings.log_level == "DEBUG"


def test_unknown_device_fields_never_reach_the_settings_document(tmp_path):
    service = store(tmp_path)
    service.load(writable=True)
    device = {"id": "main", "type": "inverter", "driver": "solis", "octopus_api_key": CANARY}
    service.save({"devices": [device]}, 1, "seed")
    assert CANARY not in (tmp_path / "ha_spark_config.json").read_text()
    assert store(tmp_path).load().devices[0].id == "main"


def test_unknown_seeded_device_fields_never_reach_the_settings_document(tmp_path):
    device = {"id": "main", "type": "inverter", "driver": "solis", "octopus_api_key": CANARY}
    (tmp_path / "options.json").write_text(json.dumps({"devices": [device]}))
    store(tmp_path).load(writable=True)
    assert CANARY not in (tmp_path / "ha_spark_config.json").read_text()


@pytest.mark.parametrize("marked", [False, True])
def test_present_malformed_supervisor_log_level_is_refused(tmp_path, monkeypatch, marked):
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    if marked:
        store(tmp_path).load(writable=True)
    (tmp_path / "options.json").write_text(json.dumps({"log_level": 123}))
    with pytest.raises(ConfigError, match="log_level"):
        store(tmp_path).load(writable=not marked)


@pytest.mark.parametrize("corruption", ["unknown", "json", "envelope", "revision", "unreadable"])
def test_invalid_current_pair_never_restores_previous(tmp_path, corruption, monkeypatch):
    service = store(tmp_path)
    service.load(writable=True)
    service.save({"min_soc": 22}, 1, "seed")
    path = tmp_path / "ha_spark_config.json"
    document = json.loads(path.read_text())
    if corruption == "unknown":
        document["settings"].update({CANARY: "value", "v2l_budget_kwh": 5.0})
    elif corruption == "envelope":
        document[CANARY] = "value"
    elif corruption == "revision":
        document["revision"] = 0
    path.write_text("{" + CANARY if corruption == "json" else json.dumps(document))
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    if corruption == "unreadable":
        original = Path.read_text

        def unreadable(current, *args, **kwargs):
            if current == path:
                raise OSError(CANARY)
            return original(current, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", unreadable)
    with pytest.raises(ConfigurationRepair) as error:
        store(tmp_path).load(writable=True)
    assert CANARY not in str(error.value)
    if corruption == "unknown":
        assert error.value.reasons == ["Unknown configuration fields: 1"]
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}


@pytest.mark.parametrize("matching_path", [False, True])
def test_addon_seed_uses_fixed_database_path(tmp_path, matching_path):
    path = tmp_path / "options.json"
    fixed_path = str(tmp_path / "ha_spark.db")
    path.write_text(json.dumps({
        "db_path": fixed_path if matching_path else "data/ha_spark.db",
        "min_soc": 23,
        "rate_peak_gbp_kwh": 0.42,
        "inverter_power_switch_entity": "select.owner",
    }))
    service = SettingsService(path, settings=Settings(supervisor_token="t"), data_dir=tmp_path)
    if not matching_path:
        with pytest.raises(ConfigError, match="move the database first"):
            service.load(writable=True)
        assert list(tmp_path.iterdir()) == [path]
        return
    assert service.load(writable=True).db_path == fixed_path
    assert service.settings.min_soc == 23
    assert service.settings.rate_peak_gbp_kwh == 0.42
    assert service.settings.devices[0].entities["power_switch"] == "select.owner"
    assert service.revision == 1
    assert (tmp_path / "ha_spark_config.initialised").is_file()
    assert "devices" not in json.loads((tmp_path / "ha_spark_config.json").read_text())["settings"]


def test_seed_and_ingress_save_audit_is_secret_safe(tmp_path, caplog):
    (tmp_path / "options.json").write_text(json.dumps({"min_soc": 23}))
    service = store(tmp_path)
    with caplog.at_level("INFO"):
        service.load(writable=True)
        state = AppState(service.settings, service.options_path, settings_service=service)
        with TestClient(build_app(state, ingress_peer="testclient")) as client:
            response = client.post(
                "/api/config",
                headers=OWNER_CONFIG_HEADERS,
                json={
                    "expected_revision": 1,
                    "changes": {"min_soc": 24, "octopus_api_key": CANARY},
                },
            )
            assert response.status_code == 200
        service.save({"axle_api_key": CANARY}, 2, "ingress:malformed\nuser")
    messages = [record.getMessage() for record in caplog.records]
    assert "Configuration committed revision=1 fields=min_soc actor=seed source=options" in messages
    assert (
        "Configuration committed revision=2 fields=min_soc,octopus_api_key actor=ingress:owner"
    ) in messages
    assert "Configuration committed revision=3 fields=axle_api_key actor=ingress" in messages
    assert all(CANARY not in message for message in messages)
    assert all("malformed" not in message for message in messages)


@respx.mock
async def test_executor_lock_refusal_never_seeds_clean_directory(tmp_path, monkeypatch, capsys):
    settings = Settings(
        ha_url="http://ha.test", ha_token="test", db_path=str(tmp_path / "ha_spark.db")
    )
    monkeypatch.setattr(scheduler, "OPTIONS_PATH", tmp_path / "options.json")
    async with DaemonChannel(settings):
        assert await cli._cmd_run(settings, once=False) == 1
    assert "already running" in capsys.readouterr().err
    for name in ("ha_spark_config.json", "ha_spark_secrets.json", "ha_spark_config.initialised"):
        assert not (tmp_path / name).exists()


def test_read_view_inputs_are_sorted_owner_inputs_including_secrets(tmp_path):
    (tmp_path / "options.json").write_text(json.dumps({
        "min_soc": 23, "octopus_api_key": CANARY,
    }))
    service = store(tmp_path)
    service.load(writable=True)
    assert service.read_view()["inputs"] == ["min_soc", "octopus_api_key"]
    service.save({"rate_peak_gbp_kwh": 0.42, "axle_api_key": CANARY}, 1, "seed")
    assert service.read_view()["inputs"] == [
        "axle_api_key", "min_soc", "octopus_api_key", "rate_peak_gbp_kwh",
    ]


@pytest.mark.parametrize("content", ['{"' + CANARY + '": invalid}', '["' + CANARY + '"]'])
def test_corrupt_legacy_options_never_default_or_write(tmp_path, content, caplog):
    path = tmp_path / "options.json"
    path.write_text(content)
    with pytest.raises(ConfigError) as error:
        store(tmp_path).load(writable=True)
    assert CANARY not in str(error.value) + caplog.text
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_text() == content


def test_seed_trims_default_but_preserves_nondefault_input(tmp_path):
    (tmp_path / "options.json").write_text(json.dumps({
        "min_soc": Settings().min_soc, "rate_peak_gbp_kwh": 0.42,
    }))
    store(tmp_path).load(writable=True)
    document = json.loads((tmp_path / "ha_spark_config.json").read_text())
    assert document["settings"] == {"rate_peak_gbp_kwh": 0.42}
