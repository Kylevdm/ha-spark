"""API client management through the owner-only Unix socket."""

import asyncio
import json
import os
from pathlib import Path

import pytest

from ha_spark import cli, daemon_channel
from ha_spark.agent import api_clients
from ha_spark.agent.api_clients import ApiClientStore
from ha_spark.daemon_channel import DaemonChannel
from tests.test_settings_store import store


@pytest.fixture
def service(tmp_path, monkeypatch):
    service = store(tmp_path)
    service.load(writable=True)
    monkeypatch.setenv("HA_URL", "http://ha.test")
    monkeypatch.setenv("HA_TOKEN", "test")
    monkeypatch.setenv("DB_PATH", service.settings.db_path)
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    monkeypatch.setattr(api_clients, "time_ns", lambda: 1_800_000_000_000_000_000)
    return service


async def test_api_client_cli_over_owner_socket(service, capsys, caplog):
    settings = service.settings
    async with DaemonChannel(settings) as channel:
        channel.settings_service = service
        assert channel.path.stat().st_mode & 0o777 == 0o600
        assert await asyncio.to_thread(cli.main, ["api-client", "list"]) == 0
        assert json.loads(capsys.readouterr().out) == []
        assert not await asyncio.to_thread(Path(settings.db_path).exists)
        assert await asyncio.to_thread(cli.main, ["api-client", "create", "dashboard"]) == 0
        token = capsys.readouterr().out.strip()
        credentials = ApiClientStore(settings.db_path)
        assert await credentials.authenticate(token) is not None
        assert await asyncio.to_thread(cli.main, ["api-client", "list"]) == 0
        output = capsys.readouterr().out
        assert json.loads(output) == [{
            "name": "dashboard", "level": "read", "created_at": "2027-01-15T08:00:00+00:00",
            "last_authenticated_at": "2027-01-15T08:00:00+00:00", "revoked_at": None,
        }]
        assert await asyncio.to_thread(
            cli.main, ["api-client", "set-level", "dashboard", "read"],
        ) == 0
        assert await asyncio.to_thread(cli.main, ["api-client", "revoke", "dashboard"]) == 0
        assert await credentials.authenticate(token) is None
        assert await asyncio.to_thread(cli.main, ["api-client", "list"]) == 0
        revoked = capsys.readouterr().out
        assert json.loads(revoked)[0]["revoked_at"] == "2027-01-15T08:00:00+00:00"
        assert channel.next_request() is None
    assert token not in output + revoked + caplog.text
    assert token.split(".")[0] not in output + revoked + caplog.text


async def test_api_client_socket_refuses_invalid_level_and_wrong_peer(service, monkeypatch):
    async with DaemonChannel(service.settings) as channel:
        channel.settings_service = service

        async def send(request):
            reader, writer = await asyncio.open_unix_connection(channel.path)
            try:
                writer.write(json.dumps(request).encode() + b"\n")
                await writer.drain()
                return json.loads(await reader.readline())
            finally:
                writer.close()
                await writer.wait_closed()

        reply = await send({"op": "api_client_set_level", "client_name": "dashboard",
                            "client_level": "CANARY-LEVEL"})
        assert reply["error"] == "invalid daemon request"
        assert "CANARY-LEVEL" not in json.dumps(reply)
        monkeypatch.setattr(daemon_channel, "_peer_uid", lambda _: os.getuid() + 1)
        reply = await send({"op": "api_client_create", "client_name": "dashboard"})
        assert reply["error"] == "daemon request refused"
        assert not await asyncio.to_thread(Path(service.settings.db_path).exists)


def test_api_client_cli_does_not_echo_invalid_arguments(capsys):
    assert cli.main(["api-client", "set-level", "dashboard", "CANARY-LEVEL"]) == 2
    output = capsys.readouterr()
    assert "CANARY-LEVEL" not in output.out + output.err
