"""Contract, isolation and fixture checks that do not require a browser."""

import json
import re
from dataclasses import replace
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode

import pytest
import respx
from fastapi.testclient import TestClient

from ha_spark.api.native_apply import snapshot_soc
from ha_spark.api.server import _PAGE_HEADERS, AppState
from ha_spark.api.snapshot_v4 import (
    Authority,
    BankCellSafety,
    BankPackTelemetry,
    BankSoc,
    Device,
    Fallback,
    PackTelemetry,
)
from ha_spark.api.static_assets import packaged_assets
from ha_spark.api.status_view import SocProjection
from ha_spark.authority import AuthorityStore
from ha_spark.daemon_channel import DaemonChannel
from ha_spark.energy.soc_integrity import SocStatus
from tests.api_helpers import owner_client
from tests.native_helpers import native_link
from tests.test_plan_timeline import stored_run
from tests.ui_preview import (
    FIXED_TIME,
    FIXTURE_ROOT,
    HOST,
    PREVIOUS_DAY,
    PREVIOUS_WEEK,
    build_preview,
    preview_server,
    preview_settings,
    scenarios,
)

ROOT = FIXTURE_ROOT.parents[2]
ROUTES = {
    "/api/health": "health",
    "/api/status": "status",
    "/api/activity": "activity",
    "/api/savings": "savings",
    "/api/plan": "plan",
    "/api/mode": "mode",
    "/api/carbon": "carbon",
    "/api/config": "configuration",
    "/api/facts": "facts",
    "/api/api-clients": "api-clients",
    "/api/meter-history": "meter-history",
    "/api/statistics/repair": "statistics-repair",
    "/api/history?" + urlencode({"resolution": "slot", "to": FIXED_TIME.isoformat()}):
        "history-slot",
    "/api/history?range=day&resolution=hour": "history-day",
    "/api/history?range=day&resolution=slot": "history-day-slot",
    "/api/history?range=week": "history-week",
    f"/api/history?range=week&at={PREVIOUS_WEEK}": "history-previous-week",
}


def fixture_payload(scenario: str, name: str) -> dict[str, Any]:
    file = FIXTURE_ROOT / scenario / f"{name}.json"
    if not file.exists():
        file = FIXTURE_ROOT / "base" / file.name
        if name == "history-day-slot" and not file.exists():
            return {**fixture_payload(scenario, "history-day"),
                    **fixture_payload(scenario, "history-slot")}
    return json.loads(file.read_text(encoding="utf-8"))


@pytest.mark.parametrize("scenario", scenarios())
def test_preview_gets(tmp_path: Path, scenario: str) -> None:
    with TestClient(build_preview(tmp_path, scenario), client=(HOST, 50000)) as client:
        for route, name in ROUTES.items():
            response = client.get(route)
            assert response.status_code == 200, route
            assert response.headers["Cache-Control"] == "no-store"
            assert response.json() == fixture_payload(scenario, name), route
        assert client.get("/api/history?resolution=slot").json() == fixture_payload(
            scenario, "history-slot",
        )
        for query in ("", "?range=month", "?range=week&at=2020-01-01", "?resolution=slot&to=no",
                      "?range=week&range=week"):
            response = client.get(f"/api/history{query}")
            assert response.status_code == 404
            assert response.json() == {"error": "preview fixture not found"}
            assert response.headers["Cache-Control"] == "no-store"


def test_preview_activity_day_query(tmp_path: Path) -> None:
    with TestClient(build_preview(tmp_path), client=(HOST, 50000)) as client:
        response = client.get(f"/api/activity?day={PREVIOUS_DAY}")
        assert response.status_code == 200
        assert response.json() == fixture_payload("base", "activity-previous-day")
        for query in ("day=2020-01-01", f"day={PREVIOUS_DAY}&other=1",
                      f"day={PREVIOUS_DAY}&day={PREVIOUS_DAY}"):
            response = client.get(f"/api/activity?{query}")
            assert response.status_code == 404
            assert response.json() == {"error": "preview fixture not found"}


def test_preview_manual_durations(tmp_path: Path) -> None:
    scenario = "mode-manual-ready"
    with TestClient(build_preview(tmp_path, scenario), client=(HOST, 50000)) as client:
        for duration, preview in fixture_payload(scenario, "manual-preview").items():
            response = client.get(f"/api/mode/manual-preview?duration={duration}")
            assert response.status_code == 200
            assert response.headers["Cache-Control"] == "no-store"
            assert response.json() == preview
        assert client.get("/api/mode/manual-preview?duration=unknown").status_code == 404


def test_base_plan_and_history_use_the_same_clock() -> None:
    plan = fixture_payload("base", "plan")
    timeline = plan["timeline"]
    assert plan["generated_at"] == timeline["now"] == FIXED_TIME.isoformat()
    assert len(timeline["slots"]) == 48
    assert {"charge", "hold"} <= {line["kind"] for line in timeline["lines"]}
    assert fixture_payload("base", "history-slot")["resolution"] == "slot"
    assert fixture_payload("base", "history-day")["resolution"] == "hour"
    week = fixture_payload("base", "history-previous-week")
    assert week["resolution"] == "day"
    assert week["range"]["at"] == PREVIOUS_WEEK
    assert len(week["buckets"]) == 7
    assert all(bucket["components_kwh"]["grid_import"] > 0 for bucket in week["buckets"])
    assert all(bucket["components_kwh"]["solar_generation"] > 0 for bucket in week["buckets"])


def test_preview_refuses_without_touching_disk(tmp_path: Path) -> None:
    paths = ["mode", "export/supervise", "export/end", "replan", "statistics/repair",
             "meter-history/pull", "config", "config/import", "unknown"]
    # Sentinels catch both mutation and replacement. Construction should not create files either.
    expected = {"options.json": b"{}\n", "preview.db": b"test database sentinel"}
    for name, contents in expected.items():
        (tmp_path / name).write_bytes(contents)
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
    with TestClient(build_preview(tmp_path), client=(HOST, 50000)) as client:
        requests = [("POST", f"/api/{path}") for path in paths]
        requests += [(verb, "/api/config") for verb in
                     ("PUT", "PATCH", "DELETE", "OPTIONS", "HEAD", "TRACE")]
        for verb, path in requests:
            response = client.request(verb, path, json={})
            assert response.status_code == 405, (verb, path)
            assert response.headers["Cache-Control"] == "no-store"
            if verb != "HEAD":  # HTTP suppresses the response body for HEAD.
                assert response.json() == {"error": "preview is read-only"}
        response = client.get("/api/unknown")
        assert response.status_code == 404
        assert response.json() == {"error": "preview fixture not found"}
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()} == before


def test_preview_assets_and_openapi(tmp_path: Path) -> None:
    assets = packaged_assets()
    with TestClient(build_preview(tmp_path), client=(HOST, 50000)) as client:
        paths = {"/": assets["index.html"], **{f"/static/{n}": b for n, b in assets.items()}}
        for path, content in paths.items():
            response = client.get(path)
            assert response.status_code == 200, path
            assert response.content == content, path
            for header, value in _PAGE_HEADERS.items():
                assert response.headers[header] == value
        spec = client.get("/openapi.json")
        assert spec.status_code == 200
        assert spec.json()["info"]["title"] == "ha-spark"
        assert not any(p.startswith("/integration/") for p in spec.json()["paths"])


def test_preview_gate_checks_socket_peer(tmp_path: Path) -> None:
    with TestClient(build_preview(tmp_path), client=("192.0.2.1", 50000)) as client:
        for path in ("/", "/api/health"):
            response = client.get(path, headers={"X-Forwarded-For": HOST})
            assert response.status_code == 403
            assert response.json() == {"error": "forbidden"}


def test_preview_bind_and_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("HA_TOKEN=dotenv-canary\nSUPERVISOR_TOKEN=dotenv-canary\n")
    monkeypatch.setenv("HA_TOKEN", "environment-canary")
    monkeypatch.setenv("SUPERVISOR_TOKEN", "environment-canary")
    monkeypatch.setenv("DB_PATH", "/data/ignored.db")
    settings = preview_settings(tmp_path)
    assert settings.ha_token == "preview-dummy"
    assert settings.supervisor_token == ""
    assert Path(settings.db_path).parent == tmp_path
    server = preview_server(tmp_path, "base", 0)
    assert server.config.host == "127.0.0.1"
    assert not server.config.proxy_headers
    assert {p.name for p in tmp_path.iterdir()} == {".env"}
    with pytest.raises(ValueError, match="unknown preview scenario"):
        build_preview(tmp_path, "../ui/base")


def test_preview_is_not_in_production_package() -> None:
    for path in (ROOT / "ha_spark").rglob("*"):
        if path.is_file() and "__pycache__" not in path.parts:
            content = path.read_bytes()
            assert b"playwright" not in content and b"ui_preview" not in content, path
    dockerfile = (ROOT / "ha_spark_addon" / "Dockerfile").read_text(encoding="utf-8")
    requirements = re.findall(r"ha-spark\[([^\]]+)\]", dockerfile)
    assert requirements and all("ui" not in extras.replace(" ", "").split(",")
                                for extras in requirements)
    assert not re.search(r"\bplaywright\b", dockerfile, re.I)


@pytest.mark.parametrize(
    "file", sorted(FIXTURE_ROOT.rglob("*.json")), ids=lambda p: str(p.relative_to(FIXTURE_ROOT)),
)
def test_fixtures_are_sanitised(file: Path) -> None:
    text = file.read_text(encoding="utf-8")
    for entity in re.finditer(r"\b[a-z_][a-z0-9_]*\.([a-z0-9_]+)\b", text):
        assert entity[1].startswith("example_"), (file, entity[0])
    without_timestamps = re.sub(
        r"\b\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)\b", "", text,
    )
    forbidden = (
        r"\b(?:\d{1,3}\.){3}\d{1,3}\b",  # IPv4
        r"\b(?:(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}|(?:[0-9a-f]{4}\.){2}[0-9a-f]{4})\b",  # MAC
        r"[\w.+-]+@[\w.-]+\.[a-z]{2,}\b",  # email
        r"\b(?:GIR\s*0AA|[a-z]{1,2}\d[a-z\d]?\s*\d[a-z]{2})\b",  # UK postcode
        r"\d{8,}",
    )
    for pattern in forbidden:
        assert not re.search(pattern, without_timestamps, re.I), (file, pattern)


def freeze_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return FIXED_TIME.astimezone(tz) if tz else FIXED_TIME.replace(tzinfo=None)

    for module in ("api.server", "energy.publish", "energy.soc_monitor", "authority"):
        monkeypatch.setattr(f"ha_spark.{module}.datetime", Clock)
    monkeypatch.setattr("ha_spark.api.server._heartbeat_now", lambda: FIXED_TIME)


def mock_ha(router: respx.MockRouter) -> None:
    router.get("http://ha.test/api/states/sensor.example_soc").respond(
        json={"entity_id": "sensor.example_soc", "state": "30",
              "last_reported": FIXED_TIME.isoformat()},
    )


NATIVE_MODE_SCENARIOS = {
    "native", "mode-supervision", "mode-export", "mode-manual", "mode-manual-ready",
}


def pack_telemetry_block(
    *, source: Literal["packs", "inverter"] = "inverter",
    trust: Literal["trusted", "untrusted", "recovering"] = "trusted",
) -> dict[str, BankPackTelemetry]:
    """The home-packs fixture's wire block: the inverter leads, one pack is stale."""
    reported = FIXED_TIME - timedelta(seconds=12)
    return {"bank": BankPackTelemetry(
        source=source, trust=trust, reason="ok",
        packs={
            "pack_a": PackTelemetry(
                trust="trusted", reason="ok", read_at=reported.isoformat(), age_s=12.0,
                soc_pct=31.0, voltage_v=51.5, current_a=3.0,
                max_cell_v=3.3, min_cell_v=3.2, capacity_ah=100.0,
            ),
            "pack_b": PackTelemetry(
                trust="untrusted", reason="stale",
                read_at=(FIXED_TIME - timedelta(seconds=61)).isoformat(),
                age_s=61.0, soc_pct=None, voltage_v=None, current_a=None,
                max_cell_v=None, min_cell_v=None, capacity_ah=300.0,
            ),
        },
    )}


def cell_safety_block(scenario: str) -> dict[str, BankCellSafety]:
    if scenario == "home-packs-recovering":
        return {"bank": BankCellSafety(state="watching")}
    return {
        "bank": BankCellSafety(
            state="stopped", reason="cell_high", since=FIXED_TIME.isoformat(),
            end="2026-01-17T05:35:00+00:00", pack_id="pack_a", cell_v=3.66,
        ),
        "bank_b": BankCellSafety(state="unavailable", reason="no_cell_voltages"),
    }


def contract_state(directory: Path, scenario: str) -> AppState:
    settings = preview_settings(directory).model_copy(update={
        "carbon_region": 10, "soc_entity": "sensor.example_soc",
    })
    executor = DaemonChannel(settings)  # Not started: no daemon socket or device I/O.
    store = AuthorityStore(settings)
    store.initialise()
    executor.authority = store
    state = AppState(settings, directory / "options.json", executor=executor)
    if scenario in NATIVE_MODE_SCENARIOS or scenario in (
        "home-unreachable", "home-packs", "home-packs-recovering",
    ):
        link = native_link(settings)
        assert link.snapshot is not None and link.v4 is not None
        reading = link.v4.banks[0].soc
        assert reading is not None
        received = FIXED_TIME - timedelta(
            seconds=132 if scenario == "home-unreachable" else 12,
        )
        devices = (Device(id="inverter_a", transport="native", validation="validated",
                           capabilities=()),)
        if scenario == "home-unreachable":
            # A read-only device with its reason code, beside a validated one.
            devices = (
                Device(id="inverter_a", transport="native", validation="read_only",
                       reason="caching_on", capabilities=()),
                Device(id="inverter_b", transport="native", validation="validated",
                       capabilities=()),
            )
        state.integration_link = replace(
            link, received_at=received,
            snapshot=link.snapshot.model_copy(update={
                "sent_at": received, "site_id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            }),
            v4=replace(
                link.v4,
                banks=(BankSoc(id=link.v4.banks[0].id, soc=reading.model_copy(update={
                    "value": 30.0, "read_at": received,
                })),),
                devices=devices,
                authority=Authority(
                    mode="observe", epoch=7, store_identity="example_store", transition=None,
                    manual_session=None, fallback=Fallback(active=False, causes=()),
                    store_state="ok",
                ),
                **({"pack_telemetry": pack_telemetry_block(
                    source="packs" if scenario == "home-packs-recovering" else "inverter",
                    trust="recovering" if scenario == "home-packs-recovering" else "trusted",
                )} if scenario in ("home-packs", "home-packs-recovering") else {}),
                **({"cell_safety": cell_safety_block(scenario)}
                   if scenario in ("home-packs", "home-packs-recovering") else {}),
            ),
        )
        # The daemon's SoC projection as the scheduler would store it (#854):
        # the same measurement the trust boolean comes from.
        measurement = snapshot_soc(state.integration_link, FIXED_TIME, settings)
        state.soc_projection = SocProjection.from_measurement(measurement)
        state.soc_observation_ok = measurement.ok
    else:
        # The per-minute checked observation, as the scheduler stores it.
        state.soc_projection = SocProjection(SocStatus.OK, 55.0, FIXED_TIME)
        state.soc_observation_ok = True
    return state


@pytest.mark.parametrize("scenario", scenarios())
@pytest.mark.respx(assert_all_called=False)
def test_fixture_keys_match_real_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, respx_mock: respx.MockRouter,
) -> None:
    freeze_clock(monkeypatch)
    state = contract_state(tmp_path, scenario)
    run = stored_run()
    state.set_plan(run.run.plan, run)
    # Run the real add-on precondition builder; no request can reach a live HA endpoint.
    mock_ha(respx_mock)
    with owner_client(state) as client:
        for route, name in ROUTES.items():
            response = client.get(route)
            assert response.status_code == 200, route
            real = response.json()
            fixture = fixture_payload(scenario, name)
            assert fixture.keys() == real.keys(), route
            if name == "activity":
                for key in ("day", "sources"):
                    assert fixture[key].keys() == real[key].keys(), route
                for key in ("slots", "axle_events", "soc"):
                    if fixture[key] and real[key]:
                        assert fixture[key][0].keys() == real[key][0].keys(), route
                for point in fixture["soc"]:
                    assert point.keys() == {"at", "planned_pct", "actual_pct"}, route
            if name == "plan":
                assert fixture["timeline"].keys() == real["timeline"].keys()
                assert fixture["timeline"]["why"].keys() == real["timeline"]["why"].keys()
            if name == "health":
                for key in ("authority", "integration_link"):
                    assert fixture[key].keys() == real[key].keys()
            if name == "savings":
                for payload in (fixture, real):
                    codes = [entry["range"] for entry in payload["ranges"]]
                    assert codes == ["week", "month", "all"]
                for sample, actual in zip(fixture["ranges"], real["ranges"], strict=True):
                    assert sample.keys() == actual.keys(), route
            if name == "status":
                for key in ("soc", "link", "mode"):
                    assert fixture[key].keys() == real[key].keys(), route
                assert fixture["mode"]["authority"].keys() == real["mode"]["authority"].keys()
                # A null plan fixture only needs the shared top-level shape.
                if fixture["plan"] is not None and real["plan"] is not None:
                    assert fixture["plan"].keys() == real["plan"].keys(), route
                    assert fixture["plan"]["now"].keys() == real["plan"]["now"].keys(), route
                    for key in ("next", "later"):
                        if fixture["plan"][key] is not None and real["plan"][key] is not None:
                            assert fixture["plan"][key].keys() == real["plan"][key].keys(), route
    native_shaped = (scenario in NATIVE_MODE_SCENARIOS
                     or scenario in ("home-unreachable", "home-packs", "home-packs-recovering"))
    assert respx_mock.calls.call_count == (0 if native_shaped else 1)
