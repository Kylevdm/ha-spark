"""Ownership handovers change durable authority only, never hardware."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient

from ha_spark import authority
from ha_spark.api import topology_intake
from ha_spark.api.contract import AuthorityInputs
from ha_spark.api.server import AppState, build_app
from ha_spark.api.site_pairing import load_pairing
from ha_spark.authority import AuthorityStore, load_authority, retirement_status
from ha_spark.config import DeviceConfig, Settings
from ha_spark.devices.execution import ExecutionContext, Ownership, execution_context
from ha_spark.integration_discovery import IntegrationDiscovery
from tests.test_contract_v4 import fixture


def test_retirement_is_unknown_to_existing_loader(tmp_path):
    settings = Settings(ha_url="http://ha", ha_token="test", db_path=str(tmp_path / "db"))
    store = AuthorityStore(settings)
    store.initialise()
    original = store.state
    assert store.handover("pending_integration") == "retired"
    assert load_authority(settings).status == "authority_unknown"
    assert not store.known
    context = ExecutionContext()
    context.authority = store
    device = DeviceConfig(id="inv", driver="solis")
    for ownership in Ownership:
        assert context.gate.recheck(ownership, device, settings) == "refuse:authority unknown"
    restarted = AuthorityStore(settings)
    restarted.start_process()
    assert restarted.handover("pending_integration") == "retired"
    with pytest.raises(ValueError, match="ownership"):
        restarted.confirm_observe("cli")
    assert original is not None
    assert restarted.handover("pending_addon") == "active"
    assert load_authority(settings).status == "authority_unknown"
    context.authority = restarted
    for ownership in Ownership:
        assert context.gate.recheck(ownership, device, settings) == "refuse:authority unknown"
    restarted = AuthorityStore(settings)
    assert restarted.handover("pending_addon") == "active"
    assert restarted.handover("addon") == "active"
    fresh = load_authority(settings)
    assert fresh.state is not None and fresh.state.store_id != original.store_id
    assert fresh.state.committed_mode == "observe" and fresh.state.epoch == 1


@pytest.mark.parametrize("error", [PermissionError, OSError])
def test_unreadable_retirement_marker_cannot_confirm_observe(tmp_path, error):
    settings = Settings(ha_url="http://ha", ha_token="test", db_path=str(tmp_path / "db"))
    store = AuthorityStore(settings)
    store.initialise()
    assert store.handover("pending_integration") == "retired"
    before = (store.store_path.read_bytes(), store.marker_path.read_bytes())
    read = Path.read_text

    def unreadable(path, *args, **kwargs):
        if path == store.marker_path:
            raise error("unreadable")
        return read(path, *args, **kwargs)

    with patch.object(Path, "read_text", unreadable):
        with pytest.raises(ValueError, match="authority unknown"):
            store.confirm_observe("cli")
        assert not store.known
        assert store.save_failed
    assert (store.store_path.read_bytes(), store.marker_path.read_bytes()) == before
    assert load_authority(settings).status == "authority_unknown"


def test_handover_refuses_active_authority(tmp_path):
    settings = Settings(ha_url="http://ha", ha_token="test", db_path=str(tmp_path / "db"))
    store = AuthorityStore(settings)
    store.initialise()
    assert store.state is not None
    store.save(store.state.model_copy(update={"committed_mode": "protect",
                                             "last_changed_at": datetime.now(UTC)}))
    assert store.handover("pending_integration") is None
    assert store.known


@pytest.mark.parametrize("crash_write", [1, 2, 3, 4])
def test_crash_after_each_addon_handshake_write(tmp_path, crash_write):
    settings = Settings(ha_url="http://ha", ha_token="test", db_path=str(tmp_path / "db"))
    store = AuthorityStore(settings)
    store.initialise()
    write = authority._durable_write
    count = 0

    def fail_after_write(path, payload):
        nonlocal count
        write(path, payload)
        count += 1
        if count == crash_write:
            raise OSError("interrupted")

    with patch.object(authority, "_durable_write", side_effect=fail_after_write):
        for owner in ("pending_integration", "pending_addon", "addon"):
            if store.handover(owner) is None:
                break
    restarted = AuthorityStore(settings)
    if restarted.known:
        assert restarted.state.committed_mode == "observe"
    else:
        # Any unfinished rollback stays unknown, including under the legacy
        # load path, then resumes without importing the retired mode or holds.
        assert load_authority(settings).status == "authority_unknown"
        if crash_write == 1:
            assert restarted.handover("pending_integration") == "retired"
        assert restarted.handover("pending_addon") == "active"
        assert not restarted.known
        assert restarted.handover("addon") == "active"
        assert restarted.known


def test_heartbeat_handshake_and_summary(tmp_path, monkeypatch):
    settings = Settings(supervisor_token="unused", db_path=str(tmp_path / "db"))
    monkeypatch.setattr(authority, "resolve_data_dir", lambda _: tmp_path)
    store = AuthorityStore(settings)
    store.initialise()
    app_state = AppState(settings, tmp_path / "options.json")
    executor = Mock()
    executor.authority_inputs.side_effect = lambda: AuthorityInputs(
        store.state, store.known, store.save_failed,
    )
    app_state.executor = executor
    save = Mock(wraps=topology_intake.save_topology_record)
    monkeypatch.setattr(topology_intake, "save_topology_record", save)
    discovery = IntegrationDiscovery(supervisor_token="unused", host="addon", auth_token="test")
    context = execution_context()
    previous = context.authority
    previous_limits = context.limits_record
    previous_loads = context.major_loads
    context.authority = store
    body = fixture("site_snapshot_v4_max")
    body["authority_owner"] = "pending_integration"
    try:
        app = build_app(app_state, ingress_peer="proxy", integration=discovery)
        with TestClient(app) as client:
            client.headers["Authorization"] = "Bearer test"
            # A pending integration owner must not persist a legacy topology.
            assert client.post("/integration/heartbeat", json=body).status_code == 400
            save.assert_not_called()
            executor.request_replan.assert_not_called()
            for inverter in body["topology"]["topology"]["inverters"]:
                inverter.update(transport="native", gateway_host="gateway.invalid")
            response = client.post("/integration/heartbeat", json=body)
            assert response.status_code == 200
            assert response.json()["addon_authority"]["active"] == "retired"
            assert not store.known
            assert load_pairing(settings) == (body["site_id"], True)
            save.assert_called_once()
            executor.request_replan.assert_called_once_with()
            assert context.limits_record is app_state.integration_link.topology
            body["authority_owner"] = "pending_addon"
            body["topology"]["revision"] += 1
            body["topology"]["topology"]["inverters"][0]["transport"] = "legacy"
            response = client.post("/integration/heartbeat", json=body)
            assert response.status_code == 200
            assert response.json()["addon_authority"]["active"] == "active"
            assert not store.known
            assert save.call_count == executor.request_replan.call_count == 2
            body["authority_owner"] = "addon"
            assert client.post("/integration/heartbeat", json=body).status_code == 200
            assert store.known and store.state.committed_mode == "observe"
            assert save.call_count == executor.request_replan.call_count == 2
    finally:
        context.authority = previous
        context.limits_record = previous_limits
        context.major_loads = previous_loads


@pytest.mark.parametrize("owner", ["pending_integration", "addon"])
def test_heartbeat_topology_save_failure_refuses_before_handshake(
    tmp_path, monkeypatch, caplog, owner,
):
    settings = Settings(supervisor_token="unused", db_path=str(tmp_path / "db"))
    monkeypatch.setattr(authority, "resolve_data_dir", lambda _: tmp_path)
    store = AuthorityStore(settings)
    store.initialise()
    context = execution_context()
    monkeypatch.setattr(context, "authority", store)
    monkeypatch.setattr(context, "limits_record", context.limits_record)
    monkeypatch.setattr(context, "major_loads", context.major_loads)
    app_state = AppState(settings, tmp_path / "options.json")
    discovery = IntegrationDiscovery(supervisor_token="unused", host="addon", auth_token="test")
    body = fixture("site_snapshot_v4_max")
    body["authority_owner"] = owner
    if owner == "pending_integration":
        for inverter in body["topology"]["topology"]["inverters"]:
            inverter.update(transport="native", gateway_host="gateway.invalid")
    before = load_authority(settings)
    authority_paths = (store.store_path, store.marker_path)
    authority_bytes = tuple(path.read_bytes() for path in authority_paths)
    pairing_before = load_pairing(settings)
    assert pairing_before == (None, True)
    link_before = app_state.integration_link
    save = Mock(side_effect=OSError("CANARY"))
    monkeypatch.setattr(topology_intake, "save_topology_record", save)
    handover = Mock(wraps=store.handover)
    monkeypatch.setattr(store, "handover", handover)
    with TestClient(build_app(app_state, ingress_peer="proxy", integration=discovery)) as client:
        response = client.post("/integration/heartbeat", json=body,
                               headers={"Authorization": "Bearer test"})

    save.assert_called_once()
    assert response.status_code == 400
    assert response.json() == {"error": "invalid heartbeat"}
    handover.assert_not_called()
    assert store.known and retirement_status(settings) is None
    assert load_authority(settings) == before
    assert tuple(path.read_bytes() for path in authority_paths) == authority_bytes
    assert load_pairing(settings) == pairing_before
    assert app_state.integration_link is link_before
    assert caplog.messages == ["Refusing heartbeat: topology save failed"]
    assert "CANARY" not in response.text + caplog.text
