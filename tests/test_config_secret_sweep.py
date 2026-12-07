"""Phase-wide canaries stay inside secret storage, never owner-facing diagnostics."""

import asyncio
import io
import json
from dataclasses import replace
from datetime import datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from ha_spark import cli
from ha_spark.api.server import AppState, build_app
from ha_spark.api.static_assets import packaged_assets
from ha_spark.config import _SECRET_OPTION_KEYS, ConfigError, Settings
from ha_spark.daemon_channel import DaemonChannel, Reply, submit_socket
from ha_spark.devices.execution import execution_context
from ha_spark.energy.solar_measured import MeasuredSolar
from ha_spark.energy.supply_guard import SupplyGuard
from ha_spark.ha.rest import HomeAssistantRest
from ha_spark.settings_service import ConfigurationRepair, SettingsService
from tests.api_helpers import owner_client
from tests.authority_helpers import legacy_settings, seed_authority, seed_settings
from tests.test_plan_timeline import stored_run
from tests.test_settings_store import store

CANARY = "SECRET-SWEEP-466-DO-NOT-ECHO"


async def test_config_secret_canary_sweep(tmp_path, monkeypatch, capsys, caplog):
    caplog.set_level("INFO")
    context = execution_context()
    monkeypatch.setattr(context, "authority", None)
    monkeypatch.setattr(context, "config_generation", context.config_generation)
    bootstrap = Settings(
        ha_url="http://ha.test", ha_token=CANARY, supervisor_token=CANARY,
        db_path=str(tmp_path / "ha_spark.db"),
    )
    secrets = dict.fromkeys(_SECRET_OPTION_KEYS, CANARY)
    service = seed_settings(tmp_path, secrets, settings=bootstrap)
    seed_authority(bootstrap, "observe")
    surfaces = [service.read_view(), service.export()]
    for changes in ({CANARY: CANARY}, {"tariff_provider": CANARY},
                    {key: {CANARY: CANARY} for key in secrets}):
        for operation in (service.save, service.import_document):
            with pytest.raises(ConfigError) as caught:
                operation(changes, service.revision, "cli")
            surfaces.append(str(caught.value))
    surfaces.append(service.save(secrets, service.revision, "cli"))
    surfaces.append(service.import_document(secrets, service.revision, "import"))
    monkeypatch.setattr(cli, "Settings", lambda: bootstrap)
    async with DaemonChannel(bootstrap) as channel:
        channel.settings_service = service
        for op, kwargs in (
            ("config_show", {}), ("config_export", {}),
            ("config_save", {"expected_revision": service.revision,
                             "changes": {CANARY: CANARY}}),
            ("config_import", {"expected_revision": service.revision,
                               "document": {"tariff_provider": CANARY}}),
        ):
            reply = await submit_socket(bootstrap, op, **kwargs)
            assert reply is not None
            surfaces.append(reply.model_dump())
        for key in secrets:
            reply = await submit_socket(
                bootstrap, "config_set_secret", expected_revision=service.revision,
                field=key, value=CANARY,
            )
            assert reply is not None and reply.error is None
            surfaces.append(reply.model_dump())
        state = AppState(bootstrap, tmp_path / "options.json", settings_service=service)
        with owner_client(state) as client:
            record = replace(stored_run(), ev_hold_active=True)
            state.set_plan(record.run.plan, record)
            # The daemon publishes the tick's observation verdict with the plan.
            state.soc_observation_ok = True
            plan_response = client.get("/api/plan")
            assert plan_response.status_code == 200
            timeline = plan_response.json()["timeline"]
            assert timeline is not None
            assert len(timeline["slots"]) == 48
            assert timeline["slots"][0]["load_kwh"] == 0.25
            assert timeline["soc"][0] == {"at": timeline["now"], "soc_pct": 40}
            assert all(set(point) == {"at", "soc_pct"} for point in timeline["soc"])
            assert {line["kind"] for line in timeline["lines"]} >= {"charge", "hold", "reserve"}
            # Include the populated SoC forecast, slots and every new chart asset in
            # the same response/log canary sweep as the configuration surfaces.
            surfaces.append(plan_response.text)
            # The replan route: no executor on this state, and an invalid user id
            # is refused (and never logged) before anything else.
            replan = client.post("/api/replan", json={}, headers={
                "X-Remote-User-Id": "owner", "X-HA-Spark-Request": "replan"})
            assert replan.status_code == 503
            surfaces.append(replan.text)
            forged = client.post("/api/replan", json={}, headers={
                "X-Remote-User-Id": CANARY + "!", "X-HA-Spark-Request": "replan"})
            assert forged.status_code == 403
            surfaces.append(forged.text)
            for path in ["/", "/api/health", "/api/carbon",
                         *(f"/static/{name}" for name in packaged_assets())]:
                response = client.get(path)
                assert response.status_code == 200
                surfaces.append(response.text)
            # The history response joins the sweep: a valid range today, and a
            # malformed one whose reply is pinned to fixed text (never the input).
            now = datetime.now(ZoneInfo(bootstrap.timezone))
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            history = client.get("/api/history", params={
                "resolution": "slot", "from": midnight.isoformat(), "to": now.isoformat(),
            })
            assert history.status_code == 200
            surfaces.append(history.text)
            refused = client.get("/api/history", params={
                "resolution": "slot", "from": "not-a-time", "to": "not-a-time",
            })
            assert refused.status_code == 400
            assert refused.json() == {"error": "invalid history range"}
            surfaces.append(refused.text)
            for region in (1, CANARY, {"untrusted": CANARY}, None):
                response = client.post("/api/config", json={
                    "expected_revision": service.revision,
                    "changes": {"carbon_region": region},
                })
                assert response.status_code == (200 if region in (1, None) else 400)
                surfaces.append(response.text)
                surfaces.append(client.get("/api/carbon").text)
            surfaces.extend([client.get("/api/config").text, service.export()])
            for response in (
                client.get("/api/config"),
                client.post("/api/config", json={"expected_revision": service.revision,
                                                "changes": secrets}),
                client.post("/api/config", json={"expected_revision": service.revision,
                                                "changes": {CANARY: CANARY}}),
                client.post("/api/config/import", json={"expected": service.revision,
                                                       "document": secrets}),
            ):
                surfaces.append(response.text)
            malformed = client.post("/api/config/import", content='{"document": "' + CANARY,
                                    headers={"Content-Type": "application/json"})
            assert malformed.status_code == 400
            surfaces.append(malformed.text)
        executor = AsyncMock(spec=DaemonChannel)
        executor.submit = AsyncMock(return_value=Reply(
            error="daemon plan request failed", text=CANARY, reasons=[CANARY]))
        replan_state = AppState(bootstrap, tmp_path / "options.json", settings_service=service,
                                executor=executor)
        with owner_client(replan_state) as client:
            failed = client.post("/api/replan", json={}, headers={
                "X-Remote-User-Id": "owner", "X-HA-Spark-Request": "replan"})
            assert failed.status_code == 500
            surfaces.append(failed.text)
        document = tmp_path / "import.yaml"
        document.write_text(json.dumps(secrets))
        commands = [(["config", "show"], 0), (["config", "export"], 0),
                    (["config", "set", "target_soc_cap=85"], 0),
                    (["config", "set", f"{CANARY}={CANARY}"], 1),
                    (["config", "import", str(document)], 0)]
        for key in secrets:
            commands.append((["config", "set-secret", key], 0))
        for command, expected in commands:
            # Reset stdin for each secret, including after the preceding secret consumed it.
            monkeypatch.setattr(cli.sys, "stdin", io.StringIO(CANARY + "\n"))
            assert await asyncio.to_thread(cli.main, command) == expected
            captured = capsys.readouterr()
            surfaces.append(captured.out + captured.err)
        for malformed in ('{"octopus_api_key": "' + CANARY,
                          'axle_api_key: ["' + CANARY + '"'):
            document.write_text(malformed)
            assert await asyncio.to_thread(cli.main, ["config", "import", str(document)]) == 2
            captured = capsys.readouterr()
            surfaces.append(captured.out + captured.err)
        path = tmp_path / "ha_spark_config.json"
        invalid = json.loads(path.read_text())
        invalid["settings"]["tariff_provider"] = CANARY
        path.write_text(json.dumps(invalid))
        repairing = SettingsService(tmp_path / "options.json", settings=bootstrap,
                                    data_dir=tmp_path)
        with pytest.raises(ConfigurationRepair) as caught:
            repairing.load(writable=True)
        surfaces.extend([str(caught.value), repairing.read_view()])
        channel.settings_service = repairing
        reply = await submit_socket(bootstrap, "config_show")
        assert reply is not None
        surfaces.append(reply.model_dump())
        state = AppState(bootstrap, tmp_path / "options.json", settings_service=repairing)
        with owner_client(state) as client:
            for path in ["/", *(f"/static/{name}" for name in packaged_assets())]:
                response = client.get(path)
                assert response.status_code == 200
                surfaces.append(response.text)
            surfaces.append(client.get("/api/config").text)
            health = client.get("/api/health")
            assert health.json()["status"] == "fail"
            surfaces.append(health.text)
            refused = client.post("/api/config/import", json={
                "expected": repairing.repair_token(), "document": {CANARY: CANARY},
            })
            assert refused.status_code == 400
            surfaces.append(refused.text)
        reply = await submit_socket(
            bootstrap, "config_import", repair_token=repairing.repair_token(),
            document={"tariff_provider": CANARY},
        )
        assert reply is not None and reply.error == "invalid configuration"
        surfaces.append(reply.model_dump())
        assert await asyncio.to_thread(cli.main, ["health"]) == 1
        captured = capsys.readouterr()
        surfaces.append(captured.out + captured.err)
        for command in (["config", "show"], ["config", "export"],
                        ["config", "set", "target_soc_cap=85"],
                        ["config", "set-secret", "axle_api_key"]):
            await asyncio.to_thread(cli.main, command)
            captured = capsys.readouterr()
            surfaces.append(captured.out + captured.err)
        document.write_text(json.dumps(secrets))
        assert await asyncio.to_thread(cli.main, ["config", "import", str(document)]) == 0
        assert repairing.repair is None
        captured = capsys.readouterr()
        surfaces.append(captured.out + captured.err)
    assert CANARY not in json.dumps(surfaces)
    assert CANARY not in caplog.text


@pytest.mark.parametrize("writer", ["0.32.0-" + CANARY, "9.9.9"])
def test_written_by_reason_secret_sweep(tmp_path, monkeypatch, caplog, writer):
    from ha_spark import settings_service

    context = execution_context()
    monkeypatch.setattr(context, "config_generation", context.config_generation)
    monkeypatch.setattr(settings_service, "__version__", "0.32.0")
    service = store(tmp_path)
    service.load(writable=True)
    service.save({"min_soc": 22}, 1, "seed")
    path = tmp_path / "ha_spark_config.json"
    document = json.loads(path.read_text())
    document["written_by"] = writer
    document["settings"][CANARY] = CANARY
    path.write_text(json.dumps(document))
    repairing = store(tmp_path)
    with pytest.raises(ConfigurationRepair) as caught:
        repairing.load(writable=True)
    expected = "Unknown configuration fields: 1"
    if writer == "9.9.9":
        expected += " (written by ha-spark 9.9.9; this is 0.32.0)"
    assert str(caught.value) == expected
    assert repairing.repair == [expected]
    assert repairing.read_view()["reasons"] == [expected]
    assert "Configuration repair: " + expected in caplog.text
    surfaces = [str(caught.value), repairing.repair, repairing.read_view(), caplog.text]
    assert CANARY not in json.dumps(surfaces)


def test_measured_history_secret_sweep(tmp_path, caplog):
    settings = Settings(ha_url="http://ha.test", ha_token=CANARY,
                        derive_solar_generation_entity="sensor.solar",
                        db_path=str(tmp_path / "solar.db"))
    service = seed_settings(tmp_path, settings=settings)
    state = AppState(service.settings, tmp_path / "options.json", settings_service=service)
    calls = 0

    async def hostile_reader(settings, start):
        nonlocal calls
        calls += 1
        raise RuntimeError({"error": CANARY, "body": CANARY})

    app = build_app(state, ingress_peer="testclient",
                    measured_solar=MeasuredSolar(reader=hostile_reader))
    with TestClient(app) as client:
        for _ in range(2):
            response = client.get("/api/history?resolution=slot")
            assert response.status_code == 200
            assert response.json()["unavailable"] == {"solar_measured": "read_failed"}
            assert CANARY not in response.text
    assert calls == 2
    assert "Measured solar statistics read failed" in caplog.text
    assert CANARY not in caplog.text


@respx.mock
@pytest.mark.usefixtures("legacy_solis_hub")
async def test_supply_guard_read_failure_secret_sweep(caplog):
    """A failed guard read logs fixed text and still skips the tick unchanged (#648)."""
    settings = legacy_settings(
        authority_mode="optimise", ha_url="http://ha.test", ha_token=CANARY,
        grid_power_entity="sensor.house_supply_power", battery_voltage_v=51.0,
        supply_voltage_v=240.0, supply_max_current_a=75.0,
    )
    posts = respx.route(method="POST").mock(return_value=httpx.Response(200, json=[]))
    supply = respx.get(f"http://ha.test/api/states/{settings.grid_power_entity}")
    respx.get("http://ha.test/api/states/sensor.solis_control_timed_charge_current").mock(
        return_value=httpx.Response(200, json={"entity_id": "x", "state": "40",
                                               "attributes": {}}))
    failures = (
        httpx.Response(200, json={"entity_id": "x", "state": CANARY, "attributes": {}}),
        httpx.Response(500, text=CANARY),
        httpx.ConnectError(CANARY),
    )
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        for failure in failures:
            caplog.clear()
            if isinstance(failure, Exception):
                supply.mock(side_effect=failure)
            else:
                supply.mock(return_value=failure)
            assert await SupplyGuard(settings, rest).tick(target_w=2040.0) is None
            assert "Supply guard: read failed; skipping" in caplog.text
            assert CANARY not in caplog.text
            assert "http" not in caplog.text
    assert posts.call_count == 0
