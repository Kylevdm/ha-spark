"""The settings service preserves fallback refusal, fencing and secret safety."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from ha_spark import authority as authority_module
from ha_spark.api.server import AppState, build_app
from ha_spark.authority import AuthorityStore, Transition, retirement_status
from ha_spark.config import ConfigError, Settings, field_metadata
from ha_spark.devices.execution import execution_context
from ha_spark.settings_service import SettingsService
from tests.authority_helpers import seed_authority, seed_settings


@pytest.fixture
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[SettingsService]:
    monkeypatch.chdir(tmp_path)
    for name in ("HA_URL", "HA_TOKEN", "SUPERVISOR_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SUPERVISOR_TOKEN", "test")
    context = execution_context()
    authority, generation = context.authority, context.config_generation
    result = seed_settings(
        tmp_path,
        {
            "solis_fallback_current_a": 20,
            "inverter_power_switch_entity": "select.old",
            "octopus_api_key": "secret-canary",
        },
    )
    try:
        yield result
    finally:
        context.authority = authority
        context.config_generation = generation


def pair(service):
    return {
        name: (service.data_dir / name).read_bytes()
        for name in ("ha_spark_config.json", "ha_spark_secrets.json")
    }


def save(service, changes):
    return service.save(changes, service.revision, "seed")


def test_load_overlays_options_and_can_skip_validation(service, monkeypatch):
    monkeypatch.delenv("SUPERVISOR_TOKEN")
    fresh = SettingsService(service.options_path, data_dir=service.data_dir)
    with pytest.raises(ConfigError, match="No Home Assistant credentials"):
        fresh.load()
    settings = fresh.load(validate=False)
    assert settings.inverter_power_switch_entity == "select.old"
    assert fresh.settings is settings


def test_date_format_save_and_reload(service):
    assert service.settings.date_format == "dmy_dash"
    revision = service.revision + 1
    result = save(service, {"date_format": "long"})
    assert result == {"revision": revision, "changed": ["date_format"], "status": "live"}
    assert service.settings.date_format == "long"
    fresh = SettingsService(service.options_path, data_dir=service.data_dir)
    assert fresh.load().date_format == "long"
    assert fresh.read_view()["settings"]["date_format"] == "long"


def test_activity_retention_ingress_save_and_export_import(service, caplog):
    replans = []
    service.request_replan = lambda: replans.append(service.settings)
    generation = execution_context().config_generation
    state = AppState(service.settings, service.options_path, settings_service=service)
    app = build_app(state, ingress_peer="testclient")
    with TestClient(app, headers={"X-Remote-User-Id": "owner",
                                  "X-HA-Spark-Request": "config"}) as client:
        def post(value):
            return client.post("/api/config", json={"expected_revision": service.revision,
                                                    "changes": {"activity_retention": value}})

        bad = post("retention_value_canary")
        assert bad.status_code == 400
        assert "activity_retention" in bad.text
        assert "retention_value_canary" not in bad.text + caplog.text
        response = post("6m")
        assert response.status_code == 200
        assert response.json()["changed"] == ["activity_retention"]
        assert state.settings.activity_retention == "6m"
        exported = service.export()
        assert exported["activity_retention"] == "6m"
        assert post("").status_code == 200
        assert state.settings.activity_retention is None
    assert not replans
    assert execution_context().config_generation == generation
    service.import_document(exported, service.revision, "import")
    assert state.settings.activity_retention == "6m"


@pytest.mark.parametrize("region", [*range(1, 18), None])
def test_carbon_region_save_and_export_import(service, region):
    save(service, {"carbon_region": region})
    assert service.settings.carbon_region == region
    document = service.export()
    save(service, {"carbon_region": 2 if region != 2 else 3})
    service.import_document(document, service.revision, "import")
    assert service.settings.carbon_region == region
    assert service.read_view()["metadata"]["carbon_region"] == {
        "owner": "addon", "secret": False, "reload": "live", "display_only": True,
    }


@pytest.mark.parametrize("region", [0, 18, True, False, "1", 1.0, 1.5])
def test_carbon_region_refuses_non_region_values_atomically(service, region):
    before = pair(service)
    snapshot, revision = service.settings, service.revision
    with pytest.raises(ConfigError, match="carbon_region"):
        save(service, {"carbon_region": region})
    assert pair(service) == before
    assert service.settings is snapshot
    assert service.revision == revision


def test_carbon_region_only_save_does_not_replan_or_fence(service):
    snapshots = []
    service.request_replan = lambda: snapshots.append(service.settings)
    generation = execution_context().config_generation
    revision = service.revision
    authority = seed_authority(service.settings, "observe")
    before = authority.store_path.read_bytes()
    for region in (1, 17, None):
        result = save(service, {"carbon_region": region})
        revision += 1
        assert result == {"revision": revision, "changed": ["carbon_region"], "status": "live"}
        assert service.settings.carbon_region == region
        assert execution_context().config_generation == generation
        assert snapshots == []
        assert authority.store_path.read_bytes() == before
    save(service, {"carbon_region": 3, "min_soc": 25})
    assert snapshots == [service.settings]
    assert execution_context().config_generation == generation + 1


@pytest.mark.parametrize("other_field", ["min_soc", "notify_service"])
def test_carbon_region_mixed_save_requests_replan(service, other_field):
    snapshots = []
    service.request_replan = lambda: snapshots.append(service.settings)
    value = 25 if other_field == "min_soc" else "phone"
    result = save(service, {"carbon_region": 3, other_field: value})
    assert result["changed"] == sorted(["carbon_region", other_field])
    assert snapshots == [service.settings]
    assert service.settings.carbon_region == 3
    assert getattr(service.settings, other_field) == value


@pytest.mark.parametrize("changes", [{}, {"carbon_region": 3}])
def test_unchanged_save_still_requests_replan(service, changes):
    save(service, {"carbon_region": 3})
    snapshots = []
    service.request_replan = lambda: snapshots.append(service.settings)
    result = save(service, changes)
    assert result["changed"] == []
    assert snapshots == [service.settings]


def test_read_view_masks_only_set_secrets(service):
    view = service.read_view()["settings"]
    assert view["octopus_api_key"] == {"secret": True, "set": True}
    assert view["axle_api_key"] == {"secret": True, "set": False}
    assert "secret-canary" not in json.dumps(view)
    assert isinstance(view["devices"][0], dict)


def test_save_merges_and_preserves_masked_secret(service):
    save(service, {"notify_service": "notify.phone", "octopus_api_key": "***"})
    document = json.loads((service.data_dir / "ha_spark_config.json").read_text())
    secrets = json.loads((service.data_dir / "ha_spark_secrets.json").read_text())
    assert secrets["secrets"]["octopus_api_key"] == "secret-canary"
    assert document["settings"]["inverter_power_switch_entity"] == "select.old"
    assert service.settings.notify_service == "phone"


@pytest.mark.parametrize("authority", ["optimise", "transition", "unknown", "failed"])
@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"solis_fallback_current_a": None}, "solis_fallback_current_a"),
        ({"max_charge_current_a": 10}, "max_charge_current_a"),
        ({"inverter": "alphaess"}, "inverter configuration"),
    ],
)
def test_fallback_refusal_preserves_file_and_snapshot(service, authority, changes, reason):
    store = seed_authority(service.settings, "optimise" if authority == "optimise" else "observe")
    if authority == "transition":
        store.save(
            store.state.model_copy(
                update={
                    "transition": Transition(
                        target="optimise",
                        started_at=datetime.now(UTC),
                    )
                }
            )
        )
    elif authority == "unknown":
        store.store_path.unlink()
    elif authority == "failed":
        store.save_failed = True
    before = pair(service)
    settings = service.settings
    authority_bytes = store.store_path.read_bytes() if store.store_path.exists() else None
    with pytest.raises(ConfigError, match=reason):
        save(service, changes)
    assert pair(service) == before
    assert service.settings is settings
    assert (store.store_path.read_bytes() if store.store_path.exists() else None) == authority_bytes


@pytest.fixture
def retired_authority(service):
    # Use the same directory resolution as a running standalone daemon.
    settings = Settings(
        ha_url="http://ha.test", ha_token="test",
        db_path=str(service.data_dir / "ha_spark.db"),
    )
    service = seed_settings(service.data_dir, {"solis_fallback_current_a": 20}, settings=settings)
    store = seed_authority(service.settings, "observe")
    assert store.handover("pending_integration") == "retired"
    assert retirement_status(service.settings) == "retired"
    assert not store.known
    return service, store


@pytest.mark.parametrize("field,value", [
    ("solis_fallback_current_a", None),
    ("max_charge_current_a", 10),
    ("charge_window_start", "05:30"),  # Equal to the end: no fallback window.
])
def test_retired_authority_allows_fallback_edits(retired_authority, monkeypatch, field, value):
    service, store = retired_authority
    writes = []
    monkeypatch.setattr(authority_module, "_durable_write", lambda *args: writes.append(args))
    before = store.store_path.read_bytes(), store.marker_path.read_bytes()
    assert save(service, {field: value})["status"] == "live"
    assert getattr(service.settings, field) == value
    fresh = SettingsService(
        service.options_path, settings=service.settings, data_dir=service.data_dir,
    )
    assert getattr(fresh.load(), field) == value
    assert (store.store_path.read_bytes(), store.marker_path.read_bytes()) == before
    assert writes == []


@pytest.mark.parametrize("evidence", [
    "missing_store", "missing_marker", "corrupt_store", "corrupt_marker", "unreadable_store",
    "unreadable_marker", "other_store_id", "rollback", "failed", "different_directory",
])
def test_invalid_retirement_evidence_preserves_fallback(retired_authority, monkeypatch, evidence):
    service, store = retired_authority
    if evidence == "missing_store":
        store.store_path.unlink()
    elif evidence == "missing_marker":
        store.marker_path.unlink()
    elif evidence == "corrupt_store":
        store.store_path.write_text("{invalid", encoding="utf-8")
    elif evidence == "corrupt_marker":
        store.marker_path.write_text("{invalid", encoding="utf-8")
    elif evidence.startswith("unreadable_"):
        unreadable = store.store_path if evidence == "unreadable_store" else store.marker_path
        read_text = Path.read_text

        def refuse_read(path, *args, **kwargs):
            if path == unreadable:
                raise PermissionError
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", refuse_read)
    elif evidence == "other_store_id":
        marker = json.loads(store.marker_path.read_text())
        marker["store_id"] = str(uuid4())
        store.marker_path.write_text(json.dumps(marker), encoding="utf-8")
    elif evidence == "rollback":
        assert store.handover("pending_addon") == "active"
        assert retirement_status(service.settings) == "active"
    elif evidence == "failed":
        # A failed rollback write can leave the retired marker intact.
        def fail_write(*args):
            raise OSError

        with monkeypatch.context() as patch:
            patch.setattr(authority_module, "_durable_write", fail_write)
            assert store.handover("pending_addon") is None
        assert store.save_failed
        assert retirement_status(service.settings) == "retired"
    elif evidence == "different_directory":
        execution_context().authority = AuthorityStore(service.settings.model_copy(update={
            "db_path": str(service.data_dir / "other" / "ha_spark.db"),
        }))
    before, settings = pair(service), service.settings
    with pytest.raises(ConfigError, match="solis_fallback_current_a"):
        save(service, {"solis_fallback_current_a": None})
    assert pair(service) == before
    assert service.settings is settings


def test_fallback_guard_ignores_retirement_in_candidate_directory(retired_authority, tmp_path):
    service, store = retired_authority
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    candidate = service.settings.model_copy(update={
        "db_path": str(other_dir / "ha_spark.db"), "solis_fallback_current_a": None,
    })
    assert retirement_status(candidate) is None
    service._guard(candidate)
    for path in (store.store_path, store.marker_path):
        (other_dir / path.name).write_bytes(path.read_bytes())
    store.marker_path.unlink()
    assert retirement_status(candidate) == "retired"
    with pytest.raises(ConfigError, match="solis_fallback_current_a"):
        service._guard(candidate)


@pytest.mark.parametrize("mode", ["observe", "protect"])
def test_fallback_edit_is_allowed_without_optimise_authority(service, mode):
    seed_authority(service.settings, mode)
    save(service, {"solis_fallback_current_a": None})
    assert service.settings.solis_fallback_current_a is None


def test_unknown_authority_allows_install_without_valid_fallback(service):
    seed_authority(service.settings, "observe")
    save(service, {"solis_fallback_current_a": None})
    store = seed_authority(service.settings, "observe")
    store.store_path.unlink()
    save(service, {"notify_service": "notify.phone"})
    assert service.settings.notify_service == "phone"


@pytest.mark.parametrize("value", [None, "secret-canary"])
def test_db_path_refused_before_validation_without_echo(service, value):
    before = pair(service)
    settings = service.settings
    with pytest.raises(ConfigError, match="db_path cannot be changed") as error:
        save(service, {"db_path": value, "tariff_provider": "secret-canary"})
    assert "secret-canary" not in str(error.value)
    assert pair(service) == before
    assert service.settings is settings


def test_invalid_candidate_is_secret_safe_and_changes_nothing(service):
    before = pair(service)
    settings = service.settings
    with pytest.raises(ConfigError, match="tariff_provider") as error:
        save(service, {"tariff_provider": "secret-canary"})
    assert "secret-canary" not in str(error.value)
    assert pair(service) == before
    assert service.settings is settings


def test_restart_save_is_all_or_nothing_and_applies_after_restart(service):
    snapshot = service.settings
    generation = execution_context().config_generation
    result = save(service, {
        "axle_api_key": "replacement-secret",
        "agent_expose_port": True,
        "solis_modbus_slave": 2,
        "inverter_power_switch_entity": "select.new",
    })
    assert result["status"] == "pending_restart"
    assert service.settings is snapshot
    assert execution_context().config_generation == generation
    view = service.read_view()
    assert view["status"] == "pending_restart"
    assert view["pending_restart_fields"] == ["agent_expose_port", "solis_modbus_slave"]
    assert view["settings"]["axle_api_key"] == {"secret": True, "set": False}
    assert "agent_api_token" not in view["settings"]
    assert "replacement-secret" not in json.dumps(view)

    assert save(service, {"min_soc": 25})["status"] == "pending_restart"
    assert service.settings is snapshot
    assert execution_context().config_generation == generation
    fresh = SettingsService(service.options_path, data_dir=service.data_dir)
    fresh.load(writable=True)
    assert fresh.settings.axle_api_key == "replacement-secret"
    assert "agent_api_token" not in fresh.read_view()["settings"]
    assert fresh.settings.agent_expose_port is True
    assert fresh.settings.solis_modbus_slave == 2
    assert fresh.settings.inverter_power_switch_entity == "select.new"
    assert fresh.settings.min_soc == 25
    assert fresh.read_view()["status"] == "live"
    assert fresh.read_view()["pending_restart_fields"] == []


def test_live_save_requests_replan_but_pending_save_does_not(service):
    snapshots = []
    service.request_replan = lambda: snapshots.append(service.settings)
    result = save(service, {"inverter_power_switch_entity": "select.new"})
    assert result["status"] == "live"
    assert snapshots == [service.settings]
    save(service, {"solis_modbus_slave": 2})
    save(service, {"min_soc": 25})
    assert len(snapshots) == 1


@pytest.mark.parametrize("transition", [False, True])
def test_startup_rechecks_fallback_against_current_authority(service, transition):
    service = seed_settings(service.data_dir, settings=Settings(
        ha_url="http://ha.test", ha_token="test",
        db_path=str(service.data_dir / "ha_spark.db"),
    ))
    seed_authority(service.settings, "observe")
    save(service, {"solis_modbus_slave": 2, "solis_fallback_current_a": None})
    store = seed_authority(service.settings, "observe" if transition else "optimise")
    if transition:
        store.save(store.state.model_copy(update={"transition": Transition(
            target="optimise", started_at=datetime.now(UTC),
        )}))
    before = {p.name: p.read_bytes() for p in service.data_dir.iterdir() if p.is_file()}
    execution_context().authority = None
    fresh = SettingsService(
        service.options_path, settings=service.settings, data_dir=service.data_dir,
    )
    with pytest.raises(ConfigError, match="solis_fallback_current_a"):
        fresh.load(writable=True)
    assert {p.name: p.read_bytes() for p in service.data_dir.iterdir() if p.is_file()} == before
    assert store.store_path.read_bytes() == before[store.store_path.name]


@pytest.mark.parametrize("writable", [False, True])
def test_startup_without_pending_marker_does_not_recheck_fallback(service, writable):
    service = seed_settings(service.data_dir, settings=Settings(
        ha_url="http://ha.test", ha_token="test",
        db_path=str(service.data_dir / "ha_spark.db"),
    ))
    seed_authority(service.settings, "observe")
    save(service, {"solis_fallback_current_a": None})
    seed_authority(service.settings, "optimise")
    execution_context().authority = None
    fresh = SettingsService(
        service.options_path, settings=service.settings, data_dir=service.data_dir,
    )
    assert fresh.load(writable=writable).solis_fallback_current_a is None


def test_read_only_load_leaves_pending_marker_and_skips_guard(service):
    seed_authority(service.settings, "observe")
    save(service, {"solis_modbus_slave": 2, "solis_fallback_current_a": None})
    seed_authority(service.settings, "optimise")
    marker = service.data_dir / "ha_spark_config.pending"
    assert marker.exists()
    before = {p.name: p.read_bytes() for p in service.data_dir.iterdir() if p.is_file()}
    fresh = SettingsService(service.options_path, data_dir=service.data_dir)
    assert fresh.load().solis_modbus_slave == 2
    assert {p.name: p.read_bytes() for p in service.data_dir.iterdir() if p.is_file()} == before


def test_unknown_startup_authority_accepts_pending_and_removes_marker(service):
    seed_authority(service.settings, "observe")
    save(service, {"solis_modbus_slave": 2, "solis_fallback_current_a": None})
    execution_context().authority = None
    fresh = SettingsService(service.options_path, data_dir=service.data_dir)
    assert fresh.load(writable=True).solis_modbus_slave == 2
    assert not (service.data_dir / "ha_spark_config.pending").exists()


def test_pending_marker_write_failure_refuses_save(service, monkeypatch):
    import os

    original = os.replace

    def fail_marker(source, destination):
        if Path(destination).name == "ha_spark_config.pending":
            raise OSError("secret-canary")
        original(source, destination)

    before = pair(service)
    snapshot = service.settings
    assert service.read_view()["save_failed"] is False
    monkeypatch.setattr(os, "replace", fail_marker)
    with pytest.raises(ConfigError, match="Configuration save failed; restart required") as error:
        save(service, {"solis_modbus_slave": 2})
    assert "secret-canary" not in str(error.value)
    assert service.save_failed
    view = service.read_view()
    assert view["save_failed"] is True
    assert view["status"] == "live"
    assert pair(service) == before
    assert service.settings is snapshot
    assert not (service.data_dir / "ha_spark_config.pending").exists()


@pytest.mark.parametrize("field,value", [
    ("agent_expose_port", True),
    ("agent_surface", "on"),
    ("alphaess_serial", "replacement-serial"),
    ("devices", [{"id": "new", "driver": "solis"}]),
    ("inverter", "alphaess"),
    ("solis_control_hub", "replacement-hub"),
    ("solis_modbus_slave", 2),
])
def test_each_restart_field_defers_complete_snapshot(service, field, value):
    assert field_metadata()[field]["reload"] == "restart"
    seed_authority(service.settings, "observe")
    snapshot = service.settings
    generation = execution_context().config_generation
    result = save(service, {field: value, "min_soc": 25})
    assert result["status"] == "pending_restart"
    assert service.settings is snapshot
    assert execution_context().config_generation == generation
    assert field in service.read_view()["pending_restart_fields"]
    assert (service.data_dir / "ha_spark_config.pending").exists()
    fresh = SettingsService(service.options_path, data_dir=service.data_dir)
    fresh.load(writable=True)
    assert getattr(fresh.settings, field) != getattr(snapshot, field)
    assert fresh.settings.min_soc == 25
    assert fresh.read_view()["status"] == "live"
    assert not (service.data_dir / "ha_spark_config.pending").exists()


def test_save_fences_actuation_but_not_notification_changes(service):
    context = execution_context()
    generation = context.config_generation
    save(service, {"notify_service": "notify.phone"})
    assert context.config_generation == generation
    save(service, {"inverter_power_switch_entity": "select.new"})
    assert context.config_generation == generation + 1
    assert service.settings.inverter_power_switch_entity == "select.new"


def test_reverting_the_pending_restart_change_goes_live_again(service):
    running = service.settings.solis_modbus_slave
    assert save(service, {"solis_modbus_slave": running + 1})["status"] == "pending_restart"
    result = save(service, {"solis_modbus_slave": running, "min_soc": 25})
    assert result["status"] == "live"
    assert service.settings.min_soc == 25
    assert service.read_view()["pending_restart_fields"] == []


def test_removing_a_running_restart_input_stays_pending(service):
    assert save(service, {"solis_modbus_slave": 2})["status"] == "pending_restart"
    restarted = SettingsService(service.options_path, data_dir=service.data_dir)
    restarted.load(writable=True)
    snapshot = restarted.settings
    # Dropping the input reverts to the default: a restart change even though
    # neither the old nor the new committed inputs hold the key afterwards.
    assert save(restarted, {"solis_modbus_slave": None})["status"] == "pending_restart"
    assert save(restarted, {"min_soc": 25})["status"] == "pending_restart"
    assert restarted.settings is snapshot


def test_read_view_carries_field_metadata(service):
    metadata = service.read_view()["metadata"]
    assert metadata["solis_modbus_slave"] == {"owner": "integration", "secret": False,
                                              "reload": "restart", "display_only": False}
    assert metadata["octopus_api_key"]["secret"] is True
