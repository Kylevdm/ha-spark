"""Owner-only operating-mode requests and durable handovers."""
import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from ha_spark import cli
from ha_spark.api.server import AppState, build_app
from ha_spark.authority import AuthorityStore
from ha_spark.config import Settings
from ha_spark.daemon_channel import Reply
from tests.api_helpers import outside_ingress_client


def settings_at(path: Path) -> Settings:
    return Settings(ha_url="http://ha.test", ha_token="SECRET", db_path=str(path / "t.db"))


def test_confirm_observe_recovers_unknown_without_hardware(tmp_path: Path) -> None:
    settings = settings_at(tmp_path)
    store = AuthorityStore(settings)
    store.start_process()
    store.store_path.unlink()
    store.confirm_observe("cli")
    assert store.known
    assert store.state.committed_mode == "observe"
    assert store.state.epoch == 1
    assert store.state.holds == ()


@pytest.mark.parametrize("published", [False, True])
def test_mode_route_absent_outside_ingress(tmp_path: Path, published: bool) -> None:
    state = AppState(settings_at(tmp_path), tmp_path / "options.json")
    with outside_ingress_client(state, published) as client:
        response = client.post("/api/mode", json={"target": "protect", "expected_epoch": 1},
                               headers={"X-Remote-User-Id": "owner"})
    assert response.status_code == 404


@pytest.mark.parametrize("user", [None, "", "name with spaces", "a\nforged", "a" * 65])
def test_mode_ingress_requires_valid_user(tmp_path: Path, user: str | None) -> None:
    app = build_app(AppState(settings_at(tmp_path), tmp_path / "options.json"),
                    ingress_peer="testclient")
    headers = {} if user is None else {"X-Remote-User-Id": user}
    with TestClient(app) as client:
        assert client.post("/api/mode", json={"target": "protect", "expected_epoch": 1},
                           headers=headers).status_code == 403


async def test_mode_ingress_queues_owner_and_epoch(tmp_path: Path) -> None:
    class Executor:
        async def submit_mode(self, target, expected_epoch, *, ingress_user=None):
            assert (target, expected_epoch, ingress_user) == ("protect", 7, "owner_1")
            return Reply(authority={"mode": "protect", "epoch": 8})

    state = AppState(settings_at(tmp_path), tmp_path / "options.json", executor=Executor())
    app = build_app(state, ingress_peer="proxy")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("proxy", 1)),
                                base_url="http://local") as client:
        response = await client.post("/api/mode", json={"target": "protect", "expected_epoch": 7},
                                     headers={"X-Remote-User-Id": "owner_1",
                                              "X-HA-Spark-Request": "mode"})
    assert response.status_code == 200
    assert response.json()["epoch"] == 8


def test_mode_cli_parser() -> None:
    assert cli.build_parser().parse_args(["mode", "set", "protect"]).target == "protect"
    args = cli.build_parser().parse_args(["mode", "confirm-observe"])
    assert args.mode_command == "confirm-observe"
    parser = cli.build_parser()
    assert not parser.parse_args(["mode", "manual"]).yes
    assert parser.parse_args(["mode", "manual", "--yes"]).yes


@pytest.mark.parametrize("flag", ["--y", "--ye"])
def test_manual_yes_abbreviations_are_rejected(flag, capsys) -> None:
    with pytest.raises(SystemExit) as error:
        cli.build_parser().parse_args(["mode", "manual", flag])
    assert error.value.code == 2
    assert f"unrecognized arguments: {flag}" in capsys.readouterr().err


def test_manual_preserves_existing_option_abbreviations() -> None:
    args = cli.build_parser().parse_args(["mode", "manual", "--du", "until_resumed", "--no-keep"])
    assert (args.duration, args.no_keep_protection, args.yes) == ("until_resumed", True, False)


def test_ingress_panel_stays_admin_only() -> None:
    import yaml

    config = yaml.safe_load(Path("ha_spark_addon/config.yaml").read_text())
    assert config.get("panel_admin", True) is True


async def test_mode_ingress_reply_is_bounded(tmp_path: Path, monkeypatch) -> None:
    from ha_spark.api import server

    class Executor:
        async def submit_mode(self, target, expected_epoch, *, ingress_user=None):
            await asyncio.sleep(10)

    monkeypatch.setattr(server, "_MODE_REPLY_TIMEOUT_S", 0.01)
    state = AppState(settings_at(tmp_path), tmp_path / "options.json", executor=Executor())
    app = build_app(state, ingress_peer="proxy")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("proxy", 1)),
                                base_url="http://local") as client:
        response = await client.post("/api/mode", json={"target": "protect", "expected_epoch": 7},
                                     headers={"X-Remote-User-Id": "owner_1",
                                              "X-HA-Spark-Request": "mode"})
    assert response.status_code == 504


async def test_mode_set_refusal_without_reasons_has_no_dangling_colon(
    tmp_path: Path, monkeypatch, capsys,
) -> None:
    async def submit(settings, op, **kwargs):
        if op == "authority_status":
            return Reply(authority={"epoch": 7})
        return Reply(error="no_change")

    monkeypatch.setattr(cli, "submit_socket", submit)
    assert await cli._cmd_mode_set(settings_at(tmp_path), "observe") == 1
    assert capsys.readouterr().out == "[REFUSED] no_change\n"


async def test_export_ingress_routes_queue_the_owner_and_ratings(tmp_path: Path) -> None:
    class Executor:
        async def submit_export(self, event, ratings_w, *, ingress_user=None):
            assert (event, ratings_w, ingress_user) == (
                "event-id", {"inv1": 3000.0}, "owner_1")
            return Reply(authority={"mode": "optimise"})

        async def submit_end_supervision(self, supervision_id, *, ingress_user=None):
            assert (supervision_id, ingress_user) == ("supervision-id", "owner_1")
            return Reply(authority={"mode": "optimise"})

    state = AppState(settings_at(tmp_path), tmp_path / "options.json", executor=Executor())
    app = build_app(state, ingress_peer="proxy")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("proxy", 1)),
                                base_url="http://local") as client:
        response = await client.post(
            "/api/export/supervise", json={"event": "event-id",
                                           "ratings_w": {"inv1": 3000.0}},
            headers={"X-Remote-User-Id": "owner_1", "X-HA-Spark-Request": "export"},
        )
        assert response.status_code == 200
        ended = await client.post(
            "/api/export/end", json={"supervision_id": "supervision-id"},
            headers={"X-Remote-User-Id": "owner_1", "X-HA-Spark-Request": "export"},
        )
        assert ended.status_code == 200


def test_export_cli_parser() -> None:
    args = cli.build_parser().parse_args([
        "export", "supervise", "--event", "event-id", "--rating", "inv1=3000",
    ])
    assert (args.export_command, args.event, args.rating) == (
        "supervise", "event-id", ["inv1=3000"])
    assert cli.build_parser().parse_args(
        ["export", "end", "supervision-id"]).supervision_id == "supervision-id"
