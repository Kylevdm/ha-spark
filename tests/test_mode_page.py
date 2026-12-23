"""Ingress mode diagnostics, assets and mutation hardening."""
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from importlib.resources import files
from unittest.mock import AsyncMock

import pytest
import respx
from fastapi.testclient import TestClient
from httpx import Response

from ha_spark import cli
from ha_spark.api.contract import AuthorityInputs
from ha_spark.api.server import AppState, build_app
from ha_spark.api.snapshot_v4 import Authority, Export
from ha_spark.api.static_assets import MANIFEST, asset_names, manifest_text
from ha_spark.authority import HoldDevice, HoldRecord, authority_view
from ha_spark.daemon_channel import DaemonChannel, Reply
from ha_spark.devices.execution import execution_context
from ha_spark.transitions import PreconditionReport
from tests.api_helpers import outside_ingress_client, owner_client
from tests.authority_helpers import seed_authority, seed_settings
from tests.native_helpers import NOW, native_link
from tests.test_daemon_executor import running_daemon
from tests.test_owner_mode import settings_at

PLANTED_SWITCH = "switch.planted_hold_canary"
INGRESS_HOLD = {"cause": "dispatch", "trusted_end": "2026-01-16T13:00:00Z",
                "confirmed": False, "device_id": None}


def planted_hold(*, cause: str = "dispatch") -> HoldRecord:
    """A stored hold whose device carries a planted entity id (#863)."""
    started = datetime(2026, 1, 16, 12, tzinfo=UTC)
    trusted_end = started + timedelta(hours=1) if cause == "dispatch" else None
    return HoldRecord(cause=cause, started_at=started, trusted_end=trusted_end,
                      device=HoldDevice(driver="solis", power_switch=PLANTED_SWITCH,
                                        hub="hub_planted_canary", slave=247))

ASSET_PATHS = [
    "/", "/static/index.html", "/static/app.js", "/static/mode.js", "/static/app.css",
    "/static/home.css", "/static/plan.css", "/static/activity.css", "/static/mode.css",
    "/static/statistics.css", "/static/settings.css", "/static/nav.js",
    "/static/header.js", "/static/home.js", "/static/home_timeline.js",
    "/static/activity.js", "/static/dates.js",
    "/static/plan/controls.js",
    "/static/vendor/htm-3.1.1-preact-standalone.module.js",
    "/static/VENDOR.txt", "/static/MANIFEST.sha256",
    "/static/plan/axis.js", "/static/plan/lanes.js", "/static/plan/soc.js",
    "/static/plan/today.js", "/static/plan/lines.js", "/static/plan/registry.js",
    "/static/plan/chart.js", "/static/plan/cards.js", "/static/plan/energy.js",
    "/static/plan/details.js",
    "/static/plan/carbon.js", "/static/plan/why.js", "/static/settings.js",
    "/static/settings_fields.js", "/static/settings_section.js",
    "/static/facts.js", "/static/statistics.js", "/static/api_clients.js",
]


@pytest.mark.parametrize(
    "path", [*ASSET_PATHS, "/api/mode", "/api/status", "/api/activity", "/api/savings"],
)
@pytest.mark.parametrize("published", [False, True])
def test_page_routes_absent_outside_ingress(tmp_path, path, published):
    state = AppState(settings_at(tmp_path), tmp_path / "options.json")
    with outside_ingress_client(state, published) as client:
        response = client.get(path, headers={"X-Remote-User-Id": "owner"})
    assert response.status_code == 404


@pytest.mark.parametrize("path", ASSET_PATHS)
def test_page_assets_security(tmp_path, path):
    app = build_app(AppState(settings_at(tmp_path), tmp_path / "options.json"),
                    ingress_peer="testclient")
    with TestClient(app) as client:
        response = client.get(path)
    assert response.status_code == 200
    assert response.headers["Content-Security-Policy"] == (
        "default-src 'self'; script-src 'self'; connect-src 'self'; "
        "frame-ancestors 'self'; object-src 'none'; base-uri 'none'; form-action 'none'"
    )
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Cache-Control"] == "no-store"
    if path.endswith(".js"):
        assert response.headers["Content-Type"].startswith("text/javascript")
    elif path.endswith(".css"):
        assert response.headers["Content-Type"].startswith("text/css")
    elif path == "/" or path.endswith(".html"):
        assert response.headers["Content-Type"].startswith("text/html")
        assert 'src="static/app.js"' in response.text
        assert 'href="static/app.css"' in response.text
    with TestClient(build_app(AppState(settings_at(tmp_path), tmp_path / "options.json"),
                              ingress_peer="other")) as client:
        assert client.get(path, headers={
            "X-Forwarded-For": "testclient", "X-Remote-User-Id": "owner",
            "X-Ingress-Path": "/spoofed",
        }).status_code == 403


@pytest.mark.parametrize("path", [
    "/static/", "/static/vendor/", "/static/../server.py", "/static/%2e%2e/server.py",
    "/api/server.py", "/mode.js", "/mode.html", "/missing", "/static/missing.js",
    "/static/app.js/", "/static/plan/axis.js/", "/api/plan/",
])
def test_shell_has_no_fallback_or_directory_routes(tmp_path, path):
    app = build_app(AppState(settings_at(tmp_path), tmp_path / "options.json"),
                    ingress_peer="testclient")
    with TestClient(app) as client:
        assert client.get(path, follow_redirects=False).status_code == 404


def test_packaged_asset_manifest():
    root = files("ha_spark.api").joinpath("static")
    assert root.joinpath(MANIFEST).read_text() == manifest_text(root)
    assert {"/static/" + name for name in asset_names(root)} == set(ASSET_PATHS) - {"/"}
    vendor = root.joinpath("vendor/htm-3.1.1-preact-standalone.module.js").read_bytes()
    assert sha256(vendor).hexdigest() == (
        "72284e8e9079c87817145df1110f74e8a2aa040b2fc384922e18dfcb46fc1fd7"
    )


@pytest.mark.parametrize("mutation", ["added", "changed", "removed"])
def test_manifest_detects_asset_mutations(tmp_path, mutation):
    source = files("ha_spark.api").joinpath("static")
    for name in asset_names(source):
        destination = tmp_path / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(source.joinpath(name).read_bytes())
    assert tmp_path.joinpath(MANIFEST).read_text() == manifest_text(tmp_path)
    if mutation == "added":
        (tmp_path / "extra.js").write_text("extra")
    elif mutation == "changed":
        (tmp_path / "app.css").write_text("changed")
    else:
        (tmp_path / "index.html").unlink()
    assert tmp_path.joinpath(MANIFEST).read_text() != manifest_text(tmp_path)


@pytest.mark.parametrize("running", [False, True])
def test_health_reports_daemon_availability(tmp_path, running):
    settings = settings_at(tmp_path)
    store = seed_authority(settings, "observe")
    view = authority_view(store.state, known=True)
    executor = AsyncMock(spec=DaemonChannel) if running else None
    if executor is not None:
        executor.authority_status.return_value = view
    app = build_app(AppState(settings, tmp_path / "options.json", executor=executor),
                    ingress_peer="testclient")
    with TestClient(app) as client:
        data = client.get("/api/health").json()
    assert data["daemon"] == ("running" if running else "unavailable")
    assert data["authority"] == view
    assert data["plan_at"] is None


def test_repair_serves_shell_and_only_repair_apis(tmp_path):
    settings = settings_at(tmp_path)
    executor = DaemonChannel(settings)
    service = seed_settings(tmp_path, {}, settings=settings)
    state = AppState(settings, tmp_path / "options.json", executor=executor,
                     settings_service=service)
    state.settings_service.repair = ["invalid configuration"]
    executor.settings_service = state.settings_service
    app = build_app(state, ingress_peer="testclient")
    with TestClient(app) as client:
        for path in ASSET_PATHS:
            assert client.get(path).status_code == 200
        assert client.get("/api/health").json()["configuration"]["status"] == (
            "configuration_repair"
        )
        assert client.get("/api/config").status_code == 200
        assert client.get("/api/mode").json()["suspended"] == "configuration_repair"
        # The import route is reachable, but still requires owner headers.
        assert client.post("/api/config/import", json={}).status_code == 403
        for method, path in [
            ("POST", "/api/mode"), ("POST", "/api/config"), ("GET", "/api/plan"),
            ("GET", "/api/history"), ("GET", "/api/carbon"), ("POST", "/api/replan"),
            ("POST", "/agent/run"), ("GET", "/openapi.json"), ("GET", "/mode.js"),
        ]:
            response = client.request(method, path, json={}, headers={
                "X-Remote-User-Id": "owner", "X-HA-Spark-Request": "mode",
            })
            assert response.status_code == 503
            assert response.json() == {"error": "configuration_repair"}


@pytest.mark.parametrize("mode", ["observe", "protect", "optimise", "authority_unknown"])
@pytest.mark.parametrize("target", [None, "observe", "protect", "optimise"])
@respx.mock
def test_mode_status_includes_authority_and_preconditions(tmp_path, mode, target):
    settings = settings_at(tmp_path)
    store = seed_authority(settings, "observe" if mode == "authority_unknown" else mode)
    view = authority_view(store.state, known=mode != "authority_unknown")
    view.update(transition={"target": target, "failing_actions": ["action failed"]}
                if target else None,
                failing_actions=["action failed"] if target else [],
                holds=[planted_hold().model_dump(mode="json")],
                fallback={"active": True, "causes": ["soc_integrity"]})
    executor = AsyncMock()
    executor.authority_status = lambda: view.copy()
    respx.get(url__regex=r"http://ha.test/.*").mock(return_value=Response(404))
    before = store.store_path.read_bytes()
    app = build_app(AppState(settings, tmp_path / "options.json", executor=executor),
                    ingress_peer="testclient")
    with TestClient(app) as client:
        response = client.get("/api/mode")
    assert response.status_code == 200
    data = response.json()
    for key, value in view.items():
        if key == "holds":
            # Ingress payloads carry the hold facts only, never the entity id (#863).
            assert data["holds"] == [INGRESS_HOLD]
            assert PLANTED_SWITCH not in response.text
        else:
            assert data[key] == value
    assert "supervisions" not in data
    assert data["preconditions"]["observe"] == {"passed": True, "reasons": []}
    assert not data["preconditions"]["protect"]["passed"]
    assert len(data["preconditions"]["optimise"]["reasons"]) >= 2
    assert store.store_path.read_bytes() == before


@respx.mock
def test_ingress_authority_routes_never_serve_a_hold_entity_id(tmp_path):
    """A planted stored-hold switch id never reaches an ingress payload (#863).

    The daemon-supplied view carries the full ``HoldRecord``; the mode, health
    and status routes must all project it the same way.
    """
    settings = settings_at(tmp_path)
    store = seed_authority(settings, "optimise")
    assert store.state is not None
    view = authority_view(store.state, known=True)
    view["holds"] = [planted_hold().model_dump(mode="json")]
    executor = AsyncMock(spec=DaemonChannel)
    executor.authority_status = lambda: dict(view)
    executor.authority_inputs = lambda: AuthorityInputs(store.state, True, False)
    state = AppState(settings, tmp_path / "options.json", executor=executor)
    respx.get(url__regex=r"http://ha.test/.*").mock(return_value=Response(404))
    with owner_client(state) as client:
        mode = client.get("/api/mode")
        health = client.get("/api/health")
        status = client.get("/api/status")
    assert mode.status_code == health.status_code == status.status_code == 200
    for response in (mode, health, status):
        assert PLANTED_SWITCH not in response.text
        assert "hub_planted_canary" not in response.text
    holds = [INGRESS_HOLD]
    # The three routes serve the same hold fields, cause, end and confirmation intact.
    assert mode.json()["holds"] == holds
    assert health.json()["authority"]["holds"] == holds
    assert status.json()["mode"]["authority"]["holds"] == holds


def test_ingress_mode_post_replies_never_serve_a_hold_entity_id(tmp_path):
    """Owner request replies carry the same projected holds (#863)."""
    settings = settings_at(tmp_path)
    store = seed_authority(settings, "optimise")
    assert store.state is not None
    view = authority_view(store.state, known=True)
    view["holds"] = [planted_hold(cause="ev").model_dump(mode="json")]
    executor = AsyncMock(spec=DaemonChannel)
    executor.submit_mode.return_value = Reply(authority=dict(view))
    executor.submit_end_supervision.return_value = Reply(authority=dict(view))
    state = AppState(settings, tmp_path / "options.json", executor=executor)
    with owner_client(state) as client:
        mode = client.post("/api/mode", json={"target": "observe", "expected_epoch": 1},
                           headers={"X-HA-Spark-Request": "mode"})
        export = client.post("/api/export/end", json={"supervision_id": "supervision_a"},
                             headers={"X-HA-Spark-Request": "export"})
    assert mode.status_code == export.status_code == 200
    for response in (mode, export):
        assert PLANTED_SWITCH not in response.text
        assert response.json()["holds"] == [
            {**INGRESS_HOLD, "cause": "ev", "trusted_end": None}]


def test_ingress_stored_holds_serve_no_entity_id_without_a_daemon(tmp_path):
    """The stored-file fallback serves the same projection (#863)."""
    settings = settings_at(tmp_path)
    store = seed_authority(settings, "protect")
    store.save_holds((planted_hold(),))
    assert len(store.state.holds) == 1
    state = AppState(settings, tmp_path / "options.json")
    with owner_client(state) as client:
        health = client.get("/api/health")
        status = client.get("/api/status")
    assert health.status_code == status.status_code == 200
    for response in (health, status):
        assert PLANTED_SWITCH not in response.text
    assert health.json()["authority"]["holds"] == [INGRESS_HOLD]
    assert status.json()["mode"]["authority"]["holds"] == [INGRESS_HOLD]


def test_ingress_mode_repair_view_serves_stored_holds_without_entity_ids(tmp_path):
    """The mode route's stored-file fallback (repair) projects holds too (#863)."""
    settings = settings_at(tmp_path)
    store = seed_authority(settings, "optimise")
    store.save_holds((planted_hold(),))
    service = seed_settings(tmp_path, settings=settings)
    state = AppState(settings, tmp_path / "options.json", executor=DaemonChannel(settings),
                     settings_service=service)
    state.settings_service.repair = ["invalid configuration"]
    state.executor.settings_service = service
    with owner_client(state) as client:
        response = client.get("/api/mode")
    assert response.status_code == 200
    assert PLANTED_SWITCH not in response.text
    data = response.json()
    assert data["suspended"] == "configuration_repair"
    assert data["holds"] == [INGRESS_HOLD]


@pytest.mark.parametrize(
    "authority_state", ["ok", "unknown", "save_failed", "stale", "missing", "skew"],
)
def test_mode_status_only_exposes_current_native_supervisions(
    tmp_path, monkeypatch, authority_state,
):
    settings = settings_at(tmp_path)
    state = AppState(settings, tmp_path / "options.json", executor=DaemonChannel(settings))
    link = native_link(settings)
    assert link.v4 is not None
    monkeypatch.setattr("ha_spark.api.server._heartbeat_now", lambda: NOW)
    authority = Authority.model_validate({
        "mode": "optimise", "epoch": 7, "store_identity": "example_store", "transition": None,
        "manual_session": None, "fallback": {"active": False, "causes": []},
        "store_state": authority_state if authority_state in ("unknown", "save_failed") else "ok",
    })
    start = NOW.isoformat()
    end = (NOW + timedelta(hours=1)).isoformat()
    event = {"direction": "export", "start": start, "end": end}
    exports = tuple(Export.model_validate({
        "inverter_id": f"inverter_{label}", "bound": None, "record": None, "stop_latch": None,
        "transitions": [], "supervision": {"id": f"supervision_{label}", "event": event,
            "user_id": "private_user_canary", "epoch": 987654321, "ends_at": end,
        } if label != "b" else None,
    }) for label in ("a", "b", "c"))
    state.integration_link = replace(
        link, v4=replace(link.v4, authority=authority if authority_state != "missing" else None,
                         export=exports),
        received_at=NOW - timedelta(seconds=91) if authority_state == "stale" else NOW,
        skew=authority_state == "skew",
    )
    with TestClient(build_app(state, ingress_peer="testclient")) as client:
        response = client.get("/api/mode")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert '"user_id"' not in response.text and "private_user_canary" not in response.text
    assert "987654321" not in response.text
    data = response.json()
    assert data["authority_owner"] == "integration"
    if authority_state == "ok":
        assert data["mode"] == "optimise" and data["epoch"] == 7
        assert data["supervisions"] == [
            {"inverter_id": f"inverter_{label}", "id": f"supervision_{label}",
             "event": {"direction": "export", "start": start.replace("+00:00", "Z"),
                       "end": end.replace("+00:00", "Z")}, "ends_at": end,
             "provenance": None}
            for label in ("a", "c")
        ]
    else:
        assert data["mode"] == "authority_unknown"
        assert data["supervisions"] == []


@pytest.mark.parametrize("provenance", ["manual", "automatic", None])
def test_mode_status_carries_supervision_provenance(tmp_path, monkeypatch, provenance):
    settings = settings_at(tmp_path)
    state = AppState(settings, tmp_path / "options.json", executor=DaemonChannel(settings))
    link = native_link(settings)
    assert link.v4 is not None
    monkeypatch.setattr("ha_spark.api.server._heartbeat_now", lambda: NOW)
    authority = Authority.model_validate({
        "mode": "optimise", "epoch": 7, "store_identity": "example_store", "transition": None,
        "manual_session": None, "fallback": {"active": False, "causes": []},
        "store_state": "ok",
    })
    start = NOW.isoformat()
    end = (NOW + timedelta(hours=1)).isoformat()
    supervision = {
        "id": "supervision_a", "event": {"direction": "export", "start": start, "end": end},
        "user_id": "private_user_canary", "epoch": 7, "ends_at": end,
    }
    if provenance is not None:
        supervision["provenance"] = provenance
    export = Export.model_validate({
        "inverter_id": "inverter", "bound": None, "record": None, "stop_latch": None,
        "transitions": [], "supervision": supervision,
    })
    state.integration_link = replace(
        link, v4=replace(link.v4, authority=authority, export=(export,)),
        received_at=NOW,
    )
    with TestClient(build_app(state, ingress_peer="testclient")) as client:
        response = client.get("/api/mode")
    assert response.status_code == 200
    assert "private_user_canary" not in response.text and '"user_id"' not in response.text
    assert response.json()["supervisions"] == [{
        "inverter_id": "inverter", "id": "supervision_a",
        "event": {"direction": "export", "start": start.replace("+00:00", "Z"),
                  "end": end.replace("+00:00", "Z")},
        "ends_at": end, "provenance": provenance,
    }]


@pytest.mark.parametrize("provenance", ["manual", "automatic", None])
def test_mode_show_prints_supervision_provenance(
    tmp_path, monkeypatch, capsys, provenance,
):
    settings = settings_at(tmp_path)
    monkeypatch.setattr("ha_spark.cli.load_settings", lambda **kwargs: settings)
    view = {"authority_owner": "integration", "mode": "optimise", "epoch": 7,
            "supervisions": [{"inverter_id": "inverter", "id": "supervision_a",
                              "event": {"direction": "export", "start": "start",
                                        "end": "end"},
                              "ends_at": "end", "provenance": provenance}]}

    async def submit(settings, op, **kwargs):
        assert op == "authority_status"
        return Reply(authority=view)

    monkeypatch.setattr("ha_spark.cli.submit_socket", submit)
    assert cli.main(["mode", "show"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["supervisions"][0]["provenance"] == provenance
    assert "private_user" not in json.dumps(output)


@pytest.mark.parametrize("headers,body,status", [
    ({"Content-Type": "application/json"}, '{}', 403),
    ({"X-HA-Spark-Request": "mode"}, '{}', 415),
    ({"X-HA-Spark-Request": "mode", "Content-Type": "text/plain"}, '{}', 415),
])
def test_mode_post_requires_csrf_headers(tmp_path, headers, body, status):
    executor = AsyncMock(spec=DaemonChannel)
    app = build_app(AppState(settings_at(tmp_path), tmp_path / "options.json", executor=executor),
                    ingress_peer="testclient")
    with TestClient(app) as client:
        response = client.post("/api/mode", content=body,
                               headers={"X-Remote-User-Id": "owner", **headers})
    assert response.status_code == status
    executor.submit_mode.assert_not_called()


@pytest.mark.parametrize("error,status", [("preconditions_unmet", 400), ("stale_epoch", 409)])
def test_mode_post_returns_all_reasons(tmp_path, error, status):
    executor = AsyncMock(spec=DaemonChannel)
    executor.submit_mode.return_value = Reply(error=error, text="first; second",
                                             reasons=["first", "second"])
    app = build_app(AppState(settings_at(tmp_path), tmp_path / "options.json", executor=executor),
                    ingress_peer="testclient")
    with TestClient(app) as client:
        response = client.post("/api/mode", json={"target": "optimise", "expected_epoch": 7},
                               headers={"X-Remote-User-Id": "owner", "X-HA-Spark-Request": "mode"})
    assert response.status_code == status
    assert response.json() == {"error": error, "detail": "first; second",
                               "reasons": ["first", "second"]}
    assert executor.submit_mode.call_count == 1


@respx.mock
async def test_daemon_refusal_preserves_every_precondition(tmp_path, monkeypatch):
    settings = settings_at(tmp_path)
    seed_authority(settings, "observe")
    reasons = ("model is not validated", "evidence age is missing")
    monkeypatch.setattr("ha_spark.energy.scheduler.check_preconditions",
                        AsyncMock(return_value=PreconditionReport(protect=reasons,
                                                                  optimise=reasons)))
    respx.get(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    respx.post(url__regex=r"http://ha.test/api/.*").respond(200, json=[])
    prior = execution_context().authority
    try:
        async with running_daemon(settings, tmp_path, monkeypatch) as (state, _, device, _):
            epoch = state.executor.authority_status()["epoch"]
            reply = await state.executor.submit_mode("protect", epoch, ingress_user="owner")
            assert reply.error == "preconditions_unmet"
            assert reply.reasons == list(reasons)
            assert reply.text == "; ".join(reasons)
            assert state.executor.authority_status()["epoch"] == epoch
            device.release_holds.assert_not_awaited()
    finally:
        execution_context().authority = prior
