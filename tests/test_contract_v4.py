"""Contract v4 intake is display-only and rejected snapshots have no side effects."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from ha_spark.api import server, site_pairing
from ha_spark.api.commands import Command, CommandResult, FetchReply, FetchRequest
from ha_spark.api.contract import (
    API_VERSION,
    SUPPORTED_API_VERSIONS,
    AuthorityInputs,
    IntegrationLink,
    SiteSnapshot,
    dispatch_handover,
    link_view,
    plan_summary,
    snapshot_acceptable,
    version_refusal,
)
from ha_spark.api.server import AppState, build_app
from ha_spark.authority import AuthorityStore, load_authority
from ha_spark.config import Settings
from ha_spark.devices.execution import execution_context
from ha_spark.energy.activity import ActivityRecorder
from ha_spark.energy.native_export_notices import notify_export_transitions
from ha_spark.energy.topology import Topology
from ha_spark.energy.topology_record import LoadedTopology
from ha_spark.integration_discovery import IntegrationDiscovery
from tests.test_activity_recorder import event, rows
from tests.test_export_notices_native import FakeRest

FIXTURES = Path(__file__).parent / "fixtures" / "contract"
NOW = datetime(2026, 10, 24, 12, tzinfo=UTC)
OTHER_SITE = "00000000-0000-0000-0000-000000000001"


def fixture(name="site_snapshot_v4"):
    return json.loads((FIXTURES / f"{name}.json").read_text())


@pytest.fixture
def state(tmp_path):
    return AppState(Settings(supervisor_token="unused", db_path=str(tmp_path / "spark.db")),
                    tmp_path / "options.json")


@pytest.fixture
def client(state):
    discovery = IntegrationDiscovery(supervisor_token="unused", host="addon", auth_token="test")
    with TestClient(build_app(state, ingress_peer="proxy", integration=discovery)) as client:
        client.headers["Authorization"] = "Bearer test"
        yield client


@pytest.fixture
def retired_addon(state, tmp_path, monkeypatch):
    """Integration-owned intake requires the completed add-on retirement step."""
    monkeypatch.setattr("ha_spark.authority.resolve_data_dir", lambda _: tmp_path)
    store = AuthorityStore(state.settings)
    store.initialise()
    assert store.handover("pending_integration") == "retired"
    context = execution_context()
    previous = context.authority
    context.authority = store
    try:
        yield store
    finally:
        context.authority = previous


def post(client, body):
    return client.post("/integration/heartbeat", json=body)


@pytest.mark.parametrize("kind", ["transition", "manual", "sync_clock", "reprobe", "apply",
                                  "supervise_export", "end_supervision"])
def test_command_golden(kind):
    body = fixture(f"command_{kind}")
    command = Command.model_validate(body)
    assert command.model_dump() == body
    reply = FetchReply(session_id=command.session_id, commands=[command])
    assert len(reply.model_dump_json().encode()) < 65536


@pytest.mark.parametrize("name", [
    "command_result", "command_result_apply", "command_result_unmet"])
def test_command_result_and_fetch_golden(name):
    result = fixture(name)
    assert CommandResult.model_validate(result).model_dump() == result
    request = fixture("command_fetch")
    assert FetchRequest.model_validate(request).model_dump() == request


@pytest.mark.usefixtures("retired_addon")
def test_evidence_link_projection(client, state):
    assert link_view(state.integration_link, NOW)["evidence"] is None
    body = fixture("site_snapshot_v4_max")
    assert post(client, body).status_code == 200
    view = link_view(state.integration_link, NOW)["evidence"]
    assert view["ev_status"] == {"validity": "fresh", "age_s": 10.0,
                                 "max_age_s": 60.0, "via_sibling": True}
    assert "entity_id" not in str(view)


@pytest.mark.usefixtures("retired_addon")
@pytest.mark.parametrize("change", [
    {"validity": "SECRET"}, {"age_s": -1}, {"age_s": "inf"},
    {"age_s": True}, {"via_sibling": 1}, {"unexpected": True},
    {"validity": "fresh", "age_s": 3600, "via_sibling": False},
    {"validity": "stale", "via_sibling": True},
])
def test_invalid_evidence_freshness_is_field_local(client, state, change):
    body = fixture("site_snapshot_v4_max")
    body["evidence"]["ev_status"].update(change)
    assert post(client, body).status_code == 200
    assert state.integration_link.v4.evidence_reason == "invalid_evidence"
    assert link_view(state.integration_link, NOW)["evidence"] is None


@pytest.mark.usefixtures("retired_addon")
@pytest.mark.parametrize("change", [
    None, {"export_enabled_by": "stored-admin-user-id-canary"},
    {"export_enabled_at": None}, {"export_ratings_w": {"unknown": 5000}},
])
def test_flexibility_events_never_changes_snapshot_acceptance(client, state, change):
    body = fixture("site_snapshot_v4_max")
    assert post(client, body).status_code == 200
    before = state.integration_link.v4
    if change is None:
        body.pop("flexibility_events")
    else:
        body["flexibility_events"].update(change)
    assert post(client, body).status_code == 200
    after = state.integration_link.v4
    for field in ("owner", "authority", "holds", "devices", "banks", "evidence",
                  "export", "writers"):
        assert getattr(after, field) == getattr(before, field)
    assert after.flexibility_events is None
    assert after.flexibility_events_reason == (
        None if change is None else "invalid_flexibility_events")
    view = link_view(state.integration_link, NOW)
    assert view["flexibility_events"] is None
    assert "stored-admin-user-id-canary" not in json.dumps(view)


def test_shared_versions():
    contract = fixture("contract")
    assert API_VERSION == contract["api_version"] == 10
    assert sorted(SUPPORTED_API_VERSIONS) == contract["supported_api_versions"] == [
        1, 2, 3, 4, 5, 6, 7, 8, 9, 10]


def test_v3_refusal_envelope_is_backward_compatible() -> None:
    # The add-on emits a refusal at its own API version; it does not read refusals.
    legacy = fixture("version_refusal_v3")
    current = version_refusal()
    assert current.keys() == legacy.keys()
    assert legacy["api_version"] == 3
    assert current["release_version"] == legacy["release_version"]
    assert legacy["supported_api_versions"] == sorted(
        version for version in SUPPORTED_API_VERSIONS if version <= legacy["api_version"]
    )


@pytest.mark.usefixtures("retired_addon")
@pytest.mark.parametrize("version", [6, 7])
def test_v7_evidence_options_round_trip(client, state, version):
    body = fixture("site_snapshot_v4_max")
    raw = fixture("site_snapshot_v7")["evidence"]
    body.update(api_version=version, evidence=raw)
    assert post(client, body).status_code == 200
    v4 = state.integration_link.v4
    if version == 7:
        assert v4.evidence.model_dump(exclude_unset=True) == raw
        view = link_view(state.integration_link, NOW)["evidence"]
        assert set(view) == {
            "ev_status", "ev_plug", "ev_power", "dispatch_grid_power", "live_dispatch",
            "adjusted_rate",
        }
        assert "entity_id" not in str(view)
    else:
        assert v4.evidence is None and v4.evidence_reason == "invalid_evidence"


@pytest.mark.parametrize(("version", "value", "expected"), [
    (6, True, True), (6, False, False), (6, "true", False), (6, None, False),
    (5, True, False),
])
def test_dispatch_handover_needs_api_version_6_and_a_true_flag(version, value, expected):
    """#769: the integration golden's flag, read only from a v6 peer; anything else refuses."""
    golden = fixture("site_snapshot_v6")
    assert golden["dispatch_handover"] is False
    raw = golden | {"api_version": version, "dispatch_handover": value}
    if value is None:
        del raw["dispatch_handover"]
    snapshot = SiteSnapshot.model_validate(raw)
    link = IntegrationLink(snapshot, NOW, False)
    assert dispatch_handover(link) is expected
    assert dispatch_handover(None) is False


@pytest.mark.parametrize("version", [1, 2, 3, 4, 5, 6])
@pytest.mark.parametrize("seconds,accepted", [
    (-301, False), (-300, True), (300, True), (301, False),
])
def test_snapshot_clock_boundary(version, seconds, accepted):
    raw = fixture() | {"api_version": version,
                       "sent_at": (NOW + timedelta(seconds=seconds)).isoformat()}
    snapshot = SiteSnapshot.model_validate(raw)
    assert snapshot_acceptable(IntegrationLink(None, None, False), snapshot, NOW) == accepted


@pytest.mark.parametrize("version", [1, 2, 3, 4, 5, 6])
@pytest.mark.parametrize("change", ["older", "other_site", "future", "past"])
def test_rejected_snapshot_changes_nothing(client, state, monkeypatch, version, change):
    body = fixture() | {"api_version": version}
    assert post(client, body).status_code == 200
    before = state.integration_link
    limits = execution_context().limits_record
    changed = dict(body)
    if change == "other_site":
        changed["site_id"] = OTHER_SITE
    else:
        changed["sent_at"] = {
            "older": "2026-10-24T11:59:57Z", "future": "2026-10-24T12:10:00Z",
            "past": "2026-10-24T11:50:00Z",
        }[change]
    # No fresh receipt, no resurrected solar/topology, and the old link ages out normally.
    monkeypatch.setattr(server, "_heartbeat_now", lambda: NOW + timedelta(seconds=91))
    response = post(client, changed)
    assert response.status_code == 400
    if change == "other_site" and version >= 4:
        assert response.json() == {
            "error": "site_not_paired", "detail": site_pairing.SITE_NOT_PAIRED_TEXT,
        }
    else:
        assert response.json() == {"error": "invalid heartbeat"}
    assert state.integration_link is before
    assert execution_context().limits_record is limits
    assert link_view(before, NOW + timedelta(seconds=91))["state"] == "unreachable"


@pytest.mark.usefixtures("retired_addon")
def test_activity_only_captures_mode_differences_at_accepted_receipt(
    client, state, monkeypatch,
):
    received_at = NOW + timedelta(seconds=3)
    monkeypatch.setattr(server, "_heartbeat_now", lambda: received_at)
    capture = ActivityRecorder(state.settings.db_path, lambda: state.settings)
    state.activity = capture
    body = fixture("site_snapshot_v4_max") | {"export": []}  # Exercise mode capture alone.
    authority = body["authority"] | {"mode": "observe", "manual_session": None}
    epoch = authority["epoch"]

    def snapshot(**updates):
        return body | {"authority": authority | updates}

    assert post(client, snapshot()).status_code == 200
    non_change = snapshot(epoch=epoch + 1, manual_session={
        "deadline": None, "return_to": "observe", "keep_protection": False,
    })
    assert post(client, non_change).status_code == 200
    for store_state in ("unknown", "save_failed"):
        assert post(client, snapshot(epoch=epoch + 1, mode="protect",
                                     store_state=store_state)).status_code == 200
    assert post(client, snapshot(mode="optimise") | {"authority_owner": "addon"}).status_code == 200
    assert post(client, snapshot(mode="optimise")).status_code == 400  # epoch went back
    candidate = snapshot(epoch=epoch + 2, mode="optimise")
    assert post(client, candidate | {"sent_at": (NOW - timedelta(seconds=20)).isoformat()}
                ).status_code == 400
    assert post(client, candidate | {"site_id": OTHER_SITE}).status_code == 400
    assert post(client, candidate | {"api_version": 99}).status_code == 409
    assert capture._queue.empty()

    state.activity = None
    without = post(client, candidate)
    assert without.status_code == 200
    state.activity = capture
    with_capture = post(client, candidate)
    assert with_capture.status_code == 200 and with_capture.json() == without.json()
    assert post(client, candidate).status_code == 200
    assert post(client, snapshot(mode="protect", store_identity="new_store")).status_code == 200

    client.portal.call(capture.start)
    client.portal.call(capture.stop)
    [(stamp, code, _, text, fields)] = rows(state.settings.db_path)
    assert datetime.fromisoformat(stamp) == received_at
    assert (code, text) == ("optimise", "Mode change")
    assert json.loads(fields) == {"from": "observe", "to": "optimise",
                                  "requester": "unknown", "seen": True}


@pytest.mark.usefixtures("retired_addon")
def test_activity_capture_failure_leaves_heartbeat_reply_unchanged(
    client, state, monkeypatch, caplog,
):
    body = fixture("site_snapshot_v4_max")
    capture = ActivityRecorder(state.settings.db_path, lambda: state.settings)
    state.activity = capture
    assert post(client, body).status_code == 200
    authority = body["authority"]
    changed = body | {"authority": authority | {"mode": "protect", "epoch": authority["epoch"] + 1}}
    monkeypatch.setattr(capture, "put", Mock(side_effect=RuntimeError("activity_failure_canary")))
    with_failure = post(client, changed)
    state.activity = None
    without = post(client, changed)
    assert with_failure.status_code == without.status_code == 200
    assert with_failure.json() == without.json()
    assert "Activity capture failed" in caplog.messages
    assert "activity_failure_canary" not in caplog.text


@pytest.mark.usefixtures("retired_addon")
def test_export_capture_precedes_notice_and_deduplicates_receipts(client, state, monkeypatch):
    state.settings = state.settings.model_copy(update={"notify_service": "test_service"})
    body = fixture("site_snapshot_v4_max")
    body["authority"]["store_state"] = "save_failed"
    transitions = [row for entry in body["export"] for row in entry["transitions"]]
    transitions[7]["kind"] = "unverified"
    for i, row in enumerate(transitions):
        row["at"] = (NOW - timedelta(seconds=2) + timedelta(microseconds=i)).isoformat()
    expected = {f"export:{row['id']}": row for row in transitions}
    capture = ActivityRecorder(state.settings.db_path, lambda: state.settings)
    state.activity = capture
    put = Mock(wraps=capture.put)
    monkeypatch.setattr(capture, "put", put)
    rejected = post(client, body | {"api_version": 99})
    assert rejected.status_code == 409
    assert post(client, body | {"authority_owner": "addon"}).status_code == 200
    put.assert_not_called()
    assert post(client, body).status_code == 200
    assert put.call_count == len(expected)
    assert state.acknowledged_exports == set()
    rest = FakeRest(failures=1)
    notice_pass = partial(notify_export_transitions, state.settings, rest, state.integration_link,
                          acknowledged=state.acknowledged_exports,
                          planned_for=lambda _: (None, None))
    client.portal.call(notice_pass)
    assert not state.acknowledged_exports and rest.failures == 0
    assert post(client, body).status_code == 200
    assert put.call_count == len(expected)
    client.portal.call(capture.start)
    client.portal.call(capture.stop)
    recorded = rows(state.settings.db_path)
    assert len(recorded) == len(expected)
    for at, code, source, text, fields in recorded:
        row = expected[source]
        assert datetime.fromisoformat(at) == datetime.fromisoformat(row["at"])
        assert (code, text) == (row["kind"], "Export")
        assert json.loads(fields) == {"code": code, "window": {
            key: row["event"][key] for key in ("start", "end")
        }}
    restarted = ActivityRecorder(state.settings.db_path, lambda: state.settings)
    state.activity = restarted
    assert post(client, body).status_code == 200
    client.portal.call(restarted.start)
    client.portal.call(restarted.stop)
    assert rows(state.settings.db_path) == recorded
    client.portal.call(notice_pass)
    assert state.acknowledged_exports == {row["id"] for row in transitions}


@pytest.mark.usefixtures("retired_addon")
@pytest.mark.parametrize("failure", ["raises", "full", "blocked", "directory"])
def test_export_capture_cannot_change_heartbeat_or_acknowledgements(
    client, state, tmp_path, monkeypatch, failure,
):
    body = fixture("site_snapshot_v4_max")
    transition = body["export"][0]["transitions"][0]
    # An already acknowledged transition stays acknowledged, even on the recorder's first receipt.
    state.acknowledged_exports.add(transition["id"])
    before = post(client, body)
    assert before.status_code == 200
    assert before.json()["export_acks"] == [transition["id"]]
    path = tmp_path if failure == "directory" else tmp_path / "activity.db"
    capture = ActivityRecorder(str(path), lambda: state.settings)
    state.activity = capture
    entered, release = asyncio.Event(), asyncio.Event()

    async def blocked(_):
        entered.set()
        await release.wait()

    if failure == "raises":
        monkeypatch.setattr(capture, "put", Mock(side_effect=RuntimeError("capture_canary")))
    elif failure == "blocked":
        monkeypatch.setattr(capture, "_write", blocked)
        capture.put(event("blocked"))
        client.portal.call(capture.start)
        client.portal.call(partial(asyncio.wait_for, entered.wait(), timeout=2))
    elif failure == "full":
        for i in range(capture._queue.maxsize):
            capture.put(event(f"full:{i}"))
        assert capture._queue.full()
    else:
        client.portal.call(capture.start)
    try:
        after = post(client, body)
        assert (after.status_code, after.json()) == (before.status_code, before.json())
        assert state.acknowledged_exports == {transition["id"]}
        if failure == "blocked":
            assert not release.is_set() and capture._queue.qsize() == 64
    finally:
        client.portal.call(release.set)
        client.portal.call(capture.stop)


def test_equal_timestamp_is_accepted(client):
    assert post(client, fixture()).status_code == 200
    assert post(client, fixture()).status_code == 200


def test_pairing_survives_restart(client, state):
    assert post(client, fixture()).status_code == 200
    path = Path(state.settings.db_path).parent / site_pairing.PAIRING_FILE
    assert path.stat().st_mode & 0o777 == 0o600
    state.integration_link = IntegrationLink(None, None, False)
    assert post(client, fixture() | {"site_id": OTHER_SITE}).status_code == 400
    assert state.integration_link.snapshot is None
    assert post(client, fixture()).status_code == 200


@pytest.mark.parametrize("contents", [b"broken", b"{}", b"[]", b"x" * 1025])
def test_corrupt_pairing_never_repairs_itself(client, state, contents):
    path = Path(state.settings.db_path).parent / site_pairing.PAIRING_FILE
    path.write_bytes(contents)
    assert post(client, fixture()).status_code == 400
    assert path.read_bytes() == contents
    assert state.integration_link.snapshot is None


@pytest.mark.parametrize("failure", ["save", "reload", "read"])
def test_pairing_failure_is_closed(client, state, monkeypatch, failure):
    if failure == "save":
        def fail(*args):
            raise OSError("PAIRING-SECRET")
        monkeypatch.setattr(site_pairing.os, "replace", fail)
    elif failure == "reload":
        original = site_pairing.load_pairing
        monkeypatch.setattr(site_pairing, "load_pairing", lambda settings: (None, False))
        # The server imported its read function separately; only the verification fails.
        assert original(state.settings) == (None, True)
    else:
        path = Path(state.settings.db_path).parent / site_pairing.PAIRING_FILE
        path.mkdir()
    response = post(client, fixture())
    assert response.status_code == 400
    assert response.json() == {"error": "invalid heartbeat"}
    assert state.integration_link.snapshot is None
    if failure != "read":
        assert not (Path(state.settings.db_path).parent / site_pairing.PAIRING_FILE).exists()


@pytest.mark.parametrize("key,value", [
    ("authority_owner", None), ("authority_owner", "invalid"),
    ("authority", None), ("holds", None), ("devices", None), ("devices", []),
])
def test_invalid_required_v4_blocks_reject_whole(client, state, key, value):
    body = fixture("site_snapshot_v4_max")
    body[key] = value
    assert post(client, body).status_code == 400
    assert state.integration_link.snapshot is None
    assert site_pairing.load_pairing(state.settings) == (None, True)


def test_absent_owner_rejects(client):
    body = fixture()
    del body["authority_owner"]
    assert post(client, body).status_code == 400


@pytest.mark.parametrize("mutation", ["duplicate", "foreign", "reason"])
def test_device_identity_set_is_exact(client, mutation):
    body = fixture("site_snapshot_v4_max")
    if mutation == "duplicate":
        body["devices"][1] = body["devices"][0]
    elif mutation == "foreign":
        body["devices"][0]["id"] = "foreign"
    else:
        body["devices"][0]["validation"] = "read_only"
    assert post(client, body).status_code == 400


def test_v4_summary_carries_acknowledged_export_ids():
    acks = fixture("plan_summary_v4_export_acks")["export_acks"]
    assert acks == ["transition_0", "transition_1", "transition_2"]
    summary = plan_summary(api_version=4, session_id="session", built_at=NOW, loop_tick=NOW,
                           export_acks=acks)
    assert summary["export_acks"] == acks


@pytest.mark.parametrize("known,save_failed,expected", [
    (True, False, "ok"), (True, True, "save_failed"), (False, False, "unknown"),
])
def test_v4_summary_addon_facts(state, monkeypatch, tmp_path, known, save_failed, expected):
    monkeypatch.setattr("ha_spark.authority.resolve_data_dir", lambda settings: tmp_path)
    store = AuthorityStore(state.settings)
    store.initialise()
    topology = Topology.model_validate(fixture("site_snapshot_v4_max")["topology"]["topology"])
    settings = state.settings.model_copy(update={"solis_control_hub": "configured"})
    summary = plan_summary(
        api_version=4, session_id="session", built_at=NOW, loop_tick=NOW, settings=settings,
        authority=AuthorityInputs(store.state, known, save_failed),
        topology=LoadedTopology("native", 1, topology),
    )
    assert summary["addon_authority"] == {
        "active": "active", "mode": "observe" if known else "authority_unknown",
        "holds_present": False, "store_state": expected,
    }
    assert summary["legacy_overlay"] == {
        inverter.id: inverter.driver_kind == "solis" for inverter in topology.inverters
    }
    assert summary["export_acks"] == []
    legacy = plan_summary(api_version=3, session_id="session", built_at=NOW, loop_tick=NOW,
                          authority=AuthorityInputs(store.state, known, save_failed))
    assert summary["authority"] == legacy["authority"]
    assert "addon_authority" not in legacy


@pytest.mark.usefixtures("retired_addon")
def test_epoch_monotonic_within_store_identity(client, state):
    body = fixture("site_snapshot_v4_max")
    assert post(client, body).status_code == 200
    before = state.integration_link
    body["authority"]["epoch"] -= 1
    assert post(client, body).status_code == 400
    assert state.integration_link is before
    body["authority"]["store_identity"] = "new_store"
    assert post(client, body).status_code == 200
    assert state.integration_link.authority_epoch == 41


@pytest.mark.usefixtures("retired_addon")
def test_field_local_v4_failures(client, state):
    body = fixture("site_snapshot_v4_max")
    body["evidence"] = {"ev_status": "SECRET"}
    body["export"] = "SECRET"
    body["supply_guard"]["connections"][0]["writer"] = "SECRET"
    del body["banks"][0]["soc"]
    body["banks"][1]["soc"]["value"] = 101
    assert post(client, body).status_code == 200
    v4 = state.integration_link.v4
    assert v4.evidence is None and v4.evidence_reason == "invalid_evidence"
    assert v4.export == () and v4.export_reason == "invalid_export"
    assert v4.writers == () and v4.writers_reason == "invalid_writer"
    assert v4.banks[0].soc is None and v4.banks[1].soc is None
    assert state.integration_link.supply_guard is not None


def test_addon_owner_ignores_remote_authority_holds_export(client, state):
    body = fixture() | {"authority": "bad", "holds": "bad", "export": "bad"}
    assert post(client, body).status_code == 200
    v4 = state.integration_link.v4
    assert v4.authority is None and v4.holds == () and v4.export == ()


@pytest.mark.usefixtures("retired_addon")
def test_max_v4_fits_and_is_accepted(client, state):
    body = fixture("site_snapshot_v4_max")
    compact = json.dumps(body, separators=(",", ":")).encode()
    assert len(compact) < 60 * 1024
    assert client.post("/integration/heartbeat", content=compact).status_code == 200
    v4 = state.integration_link.v4
    assert len(v4.devices) == 8 and len(v4.banks) == 6
    assert len(v4.writers) == 4 and len(v4.export) == 8
    assert client.post("/integration/heartbeat", content=b" " * (128 * 1024 + 1)).status_code == 400


@pytest.mark.usefixtures("retired_addon")
def test_max_v9_pack_snapshot_and_heartbeat_body_limit(client, state):
    body = fixture("site_snapshot_v4_max") | {"api_version": 9}
    template = fixture("pack_telemetry_v9")["bank"]["packs"]["pack_a"]
    body["pack_telemetry"] = {
        bank["id"]: {"source": "packs", "trust": "trusted", "reason": "ok", "packs": {
            f"p{i:02d}_{j:02d}_".ljust(64, "x"): template for j in range(16)
        }} for i, bank in enumerate(body["banks"])
    }
    encoded = json.dumps(body).encode()  # aiohttp json= uses default separators
    limit = 128 * 1024
    assert 64 * 1024 < len(encoded) < limit
    assert client.post("/integration/heartbeat", content=encoded.ljust(limit)).status_code == 200
    accepted = state.integration_link
    assert accepted.snapshot.api_version == 9
    block = accepted.v4.pack_telemetry
    assert block is not None and [len(bank.packs) for bank in block.values()] == [16] * 6
    refused = client.post("/integration/heartbeat", content=encoded.ljust(limit + 1))
    assert refused.status_code == 400
    assert refused.json() == {"error": "invalid heartbeat"}
    assert state.integration_link is accepted


@pytest.mark.usefixtures("retired_addon")
def test_v10_cell_safety_block_is_accepted(client, state):
    body = fixture("site_snapshot_v4_max") | {"api_version": 10}
    entry = fixture("cell_safety_v10")["bank"]
    body["cell_safety"] = {bank["id"]: entry for bank in body["banks"]}
    assert post(client, body).status_code == 200
    accepted = state.integration_link
    assert accepted.snapshot.api_version == 10
    assert accepted.v4.cell_safety is not None and accepted.v4.cell_safety_reason is None
    assert len(accepted.v4.cell_safety) == 6


@pytest.mark.usefixtures("retired_addon")
def test_a_bad_cell_safety_block_never_rejects_the_heartbeat(client, state):
    body = fixture("site_snapshot_v4_max") | {"api_version": 10}
    body["cell_safety"] = {
        bank["id"]: {"state": "stopped", "reason": "gate_closed"} for bank in body["banks"]
    }
    assert post(client, body).status_code == 200
    v4 = state.integration_link.v4
    assert v4.cell_safety is None
    assert v4.cell_safety_reason == "invalid_cell_safety"
    # The bad block degrades alone: banks, pack telemetry and export are untouched.
    assert len(v4.banks) == 6
    assert v4.export and v4.export_reason is None
    assert v4.authority is not None


@pytest.mark.usefixtures("retired_addon")
@pytest.mark.parametrize("override", [False, True])
def test_manual_session_soc_override_is_accepted(client, state, override):
    # #768: the integration sends the #766 field in every manual session;
    # refusing it lost the link for the whole session.
    body = fixture("site_snapshot_v4_max")
    body["authority"]["manual_session"].update(keep_protection=False,
                                               override_soc_trust=override)
    assert post(client, body).status_code == 200
    manual = state.integration_link.v4.authority.manual_session
    assert manual.override_soc_trust is override


def test_manual_session_override_is_strict(client):
    body = fixture("site_snapshot_v4_max")
    body["authority"]["manual_session"]["override_soc_trust"] = "true"
    assert post(client, body).status_code == 400


@pytest.mark.parametrize("bad_time", [0, True, "2026-10-24T12:00:00",
                                      "0001-01-01T00:00:00+14:00"])
def test_invalid_native_timestamp_rejects(client, bad_time):
    body = fixture("site_snapshot_v4_max")
    body["authority"]["manual_session"]["deadline"] = bad_time
    assert post(client, body).status_code == 400


@pytest.mark.usefixtures("retired_addon")
def test_incomplete_trusted_soc_is_untrusted(client, state):
    body = fixture("site_snapshot_v4_max")
    body["banks"][0]["soc"]["value"] = None
    assert post(client, body).status_code == 200
    assert state.integration_link.v4.banks[0].soc is None


@pytest.mark.parametrize("version", [1, 2, 3, 4, 5, 6])
def test_durable_pairing_applies_to_legacy_snapshots(client, state, version):
    assert post(client, fixture()).status_code == 200
    state.integration_link = IntegrationLink(None, None, False)
    body = fixture() | {"api_version": version, "site_id": OTHER_SITE}
    assert post(client, body).status_code == 400


@pytest.mark.parametrize("devices", ["bad", [{"id": "foreign"}], [{
    "id": "foreign", "transport": "native", "validation": "validated", "capabilities": [],
}]])
def test_addon_owner_invalid_devices_drop_only_the_block(client, state, devices):
    assert post(client, fixture() | {"devices": devices}).status_code == 200
    v4 = state.integration_link.v4
    assert v4.devices == () and v4.devices_reason == "invalid_devices"


def test_integration_snapshot_without_retirement_rejects_without_mutation(
    client, state, tmp_path, monkeypatch,
):
    monkeypatch.setattr("ha_spark.authority.resolve_data_dir", lambda _: tmp_path)
    store = AuthorityStore(state.settings)
    store.initialise()
    context = execution_context()
    previous = context.authority
    context.authority = store
    try:
        before = state.integration_link
        limits = context.limits_record
        stored = load_authority(state.settings)
        files = {path: path.read_bytes() for path in tmp_path.iterdir() if path.is_file()}
        response = post(client, fixture("site_snapshot_v4_max"))
        assert response.status_code == 400
        assert response.json() == {"error": "invalid heartbeat"}
        assert state.integration_link is before
        assert context.limits_record is limits
        assert context.authority is store and store.known
        assert load_authority(state.settings) == stored
        assert site_pairing.load_pairing(state.settings) == (None, True)
        assert {path: path.read_bytes() for path in tmp_path.iterdir() if path.is_file()} == files
    finally:
        context.authority = previous


@pytest.mark.usefixtures("retired_addon")
def test_integration_owned_snapshot_grants_nothing(client, state):
    mirror = post(client, fixture()).json()["authority"]
    authority = execution_context().authority
    stored = load_authority(state.settings)
    response = post(client, fixture("site_snapshot_v4_max"))
    assert response.status_code == 200
    assert execution_context().authority is authority
    assert load_authority(state.settings) == stored
    assert response.json()["authority"] == mirror
