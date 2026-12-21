"""The local execution channel grants no authority and owns no device work."""
import asyncio
import os
import socket
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from ha_spark import daemon_channel
from ha_spark.config import Settings
from ha_spark.daemon_channel import (
    RESPONSE_UNAVAILABLE,
    DaemonChannel,
    Pending,
    Reply,
    Request,
    submit_socket,
)


def settings_at(path: Path) -> Settings:
    return Settings(ha_url="http://ha.test", ha_token="secret", db_path=str(path / "t.db"))


async def test_settings_replan_is_best_effort_normal_queued_work(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO"):
        channel = DaemonChannel(settings_at(tmp_path))
        channel.request_replan()
        assert channel.next_request() is None
        async with channel:
            channel.request_replan()
            pending = channel.next_request()
            assert pending is not None
            assert pending.request == Request(op="replan")
            assert "requester=settings" in caplog.text
            pending.future.set_result(Reply())
            for _ in range(channel.queue.maxsize + 1):
                channel.request_replan()
            # Close-together replans join the queued one instead of filling the queue.
            assert channel.queue.qsize() == 1
            joined = channel.next_request()
            assert joined is not None and joined.request == Request(op="replan")
            joined.future.set_result(Reply())
            assert channel.next_request() is None


async def test_replan_burst_combines_into_one_run_and_shared_reply(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO"):
        async with DaemonChannel(settings_at(tmp_path)) as channel:
            callers = [asyncio.create_task(channel.submit("replan", ingress_user=user))
                       for user in ("owner-a", "owner-b", "owner-c")]
            await asyncio.sleep(0)
            assert channel.queue.qsize() == 1
            pending = channel.next_request()
            assert pending is not None and pending.request == Request(op="replan")
            pending.future.set_result(Reply(text="replanned"))
            replies = await asyncio.gather(*callers)
    assert [reply.text for reply in replies] == ["replanned"] * 3
    # #639: only the joining callers' copies say they joined; the shared
    # reply object, and so the first caller, never does. No resubmit: one run.
    assert replies[0].joined is False
    assert [reply.joined for reply in replies[1:]] == [True, True]
    assert pending is not None and pending.future.result().joined is False
    assert replies[0] is not replies[1]
    assert caplog.text.count("Replan requested") == 3
    for user in ("owner-a", "owner-b", "owner-c"):
        assert f"requester={user}" in caplog.text


async def test_timed_out_replan_caller_neither_cancels_work_nor_other_replies(
    tmp_path: Path,
) -> None:
    async with DaemonChannel(settings_at(tmp_path)) as channel:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                channel.submit("replan", ingress_user="owner-a"), timeout=0.01
            )
        later = asyncio.create_task(channel.submit("replan", ingress_user="owner-b"))
        await asyncio.sleep(0)
        # The still-queued replan was not cancelled by the first caller's timeout.
        assert channel.queue.qsize() == 1
        pending = channel.next_request()
        assert pending is not None
        pending.future.set_result(Reply(text="shared"))
        assert (await later).text == "shared"


async def test_replan_shutdown_resolves_every_waiter(tmp_path: Path) -> None:
    channel = DaemonChannel(settings_at(tmp_path))
    async with channel:
        channel.request_replan()  # settings-triggered: nobody awaits its future
        settings_work = channel._pending_replan
        assert settings_work is not None
        waiters = [asyncio.create_task(channel.submit("replan", ingress_user=f"user-{i}"))
                   for i in range(3)]
        await asyncio.sleep(0)
        assert channel.queue.qsize() == 1
    replies = await asyncio.gather(*waiters)
    assert [reply.error for reply in replies] == ["daemon stopped"] * 3
    assert settings_work.future.result().error == "daemon stopped"
    assert channel._pending_replan is None


async def test_full_queue_neither_joins_nor_points_at_unqueued_replan(tmp_path: Path) -> None:
    async with DaemonChannel(settings_at(tmp_path)) as channel:
        loop = asyncio.get_running_loop()
        for _ in range(channel.queue.maxsize):
            channel.queue.put_nowait(Pending(Request(op="apply"), loop.create_future()))
        channel.request_replan()
        assert channel._pending_replan is None
        assert (await channel.submit("replan")).error == "daemon request queue full"
        assert channel._pending_replan is None
        while channel.next_request() is not None:
            pass
        later = asyncio.create_task(channel.submit("replan"))
        await asyncio.sleep(0)
        pending = channel.next_request()
        assert pending is not None and pending.request == Request(op="replan")
        pending.future.set_result(Reply(text="ran"))
        assert (await later).text == "ran"


async def test_settings_replan_is_refused_in_repair(tmp_path: Path) -> None:
    async with DaemonChannel(settings_at(tmp_path)) as channel:
        channel.settings_service = type("Repairing", (), {"repair": ["broken"]})()
        channel.request_replan()
        assert channel.next_request() is None
        assert channel._pending_replan is None


async def test_replan_after_work_started_creates_new_work(tmp_path: Path) -> None:
    async with DaemonChannel(settings_at(tmp_path)) as channel:
        first = asyncio.create_task(channel.submit("replan", ingress_user="owner-a"))
        await asyncio.sleep(0)
        taken = channel.next_request()
        assert taken is not None
        later = asyncio.create_task(channel.submit("replan", ingress_user="owner-b"))
        await asyncio.sleep(0)
        assert channel.queue.qsize() == 1
        fresh = channel.next_request()
        assert fresh is not None and fresh is not taken
        taken.future.set_result(Reply(text="first"))
        fresh.future.set_result(Reply(text="second"))
        assert (await first).text == "first"
        assert (await later).text == "second"


async def test_mode_request_keeps_priority_over_combined_replans(tmp_path: Path) -> None:
    async with DaemonChannel(settings_at(tmp_path)) as channel:
        replans = [asyncio.create_task(channel.submit("replan", ingress_user=f"user-{i}"))
                   for i in range(3)]
        mode = asyncio.create_task(channel.submit_mode("observe", 4))
        await asyncio.sleep(0)
        assert channel.queue.qsize() == 1
        first = channel.next_request()
        assert first is not None and first.request.op == "mode"
        combined = channel.next_request()
        assert combined is not None and combined.request.op == "replan"
        first.future.set_result(Reply())
        combined.future.set_result(Reply())
        await asyncio.gather(mode, *replans)


async def test_private_socket_and_exclusive_daemon(tmp_path: Path) -> None:
    settings = settings_at(tmp_path)
    async with DaemonChannel(settings) as channel:
        assert stat.S_IMODE(channel.path.stat().st_mode) == 0o600
        with pytest.raises(RuntimeError, match="already running"):
            async with DaemonChannel(settings):
                pytest.fail("second daemon started")
        task = asyncio.create_task(submit_socket(settings, "apply"))
        pending = await asyncio.wait_for(channel.queue.get(), 1)
        assert pending.request == Request(op="apply")
        pending.future.set_result(Reply(text="daemon plan"))
        assert (await task).text == "daemon plan"
    assert not channel.path.exists()


@pytest.mark.parametrize("payload", [
    b'{"op":"mode"}\n',
    b'{"op":"apply","identity":"cli"}\n',
    b'{"op":"replan","target":null}\n',
    b'{"op":"replan","expected_epoch":null}\n',
    b'not json\n',
    b'x' * 4097 + b'\n',
])
async def test_bad_requests_never_enqueued(tmp_path: Path, payload: bytes) -> None:
    async with DaemonChannel(settings_at(tmp_path)) as channel:
        reader, writer = await asyncio.open_unix_connection(str(channel.path))
        writer.write(payload)
        await writer.drain()
        try:
            reply = Reply.model_validate_json(await asyncio.wait_for(reader.readline(), 1))
            assert reply.error == "invalid daemon request"
            assert channel.next_request() is None
        finally:
            writer.close()
            await writer.wait_closed()


async def test_mode_with_null_epoch_dispatches(tmp_path: Path) -> None:
    async with DaemonChannel(settings_at(tmp_path)) as channel:
        reader, writer = await asyncio.open_unix_connection(str(channel.path))
        try:
            writer.write(b'{"op":"mode","target":"observe","expected_epoch":null}\n')
            await writer.drain()
            pending = await asyncio.wait_for(channel.mode_queue.get(), 1)
            assert pending.request == Request(op="mode", target="observe", expected_epoch=None)
            pending.future.set_result(Reply(text="accepted"))
            reply = Reply.model_validate_json(await asyncio.wait_for(reader.readline(), 1))
            assert reply.text == "accepted"
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.mark.parametrize("payload", [
    '{"op":"supervise_export","ratings_w":{"inv":3000.0},"from_site":"old"}',
    '{"op":"supervise_export","ratings_w":{"inv":3000.0},"client_name":"dashboard"}',
    '{"op":"supervise_export"}',
    '{"op":"supervise_export","event":"e"}',
    '{"op":"supervise_export","ratings_w":null}',
    '{"op":"replan","from_site":null}',
    '{"op":"authority_status","client_name":null}',
    '{"op":"pair_replace","from_site":"a","to_site":"b","event":null}',
    '{"op":"config_save","expected_revision":1,"changes":{},"document":null}',
    '{"op":"config_import","expected_revision":1,"document":{},"repair_token":null}',
    '{"op":"config_import","repair_token":"x","document":{},"expected_revision":null}',
    '{"op":"config_save","expected_revision":null,"changes":{}}',
    '{"op":"config_save","changes":{}}',
])
def test_request_rejects_fields_the_op_does_not_take(payload: str) -> None:
    with pytest.raises(ValidationError, match="invalid config operation fields"):
        Request.model_validate_json(payload)


@pytest.mark.parametrize("payload", [
    '{"op":"supervise_export","ratings_w":{"inv":3000.0}}',
    '{"op":"supervise_export","ratings_w":{"inv":3000.0},"event":null}',
    '{"op":"supervise_export","ratings_w":{"inv":3000.0},"event":"export|example"}',
    '{"op":"config_import","repair_token":"x","document":{}}',
    '{"op":"replan"}',
    '{"op":"pair_replace","from_site":"a","to_site":"b"}',
])
def test_request_accepts_what_the_op_takes(payload: str) -> None:
    Request.model_validate_json(payload)


async def test_invalid_supervise_export_never_dispatches(tmp_path: Path) -> None:
    callback = AsyncMock(return_value=Reply())
    async with DaemonChannel(settings_at(tmp_path)) as channel:
        channel.native_request = callback
        reader, writer = await asyncio.open_unix_connection(str(channel.path))
        try:
            writer.write(
                b'{"op":"supervise_export","ratings_w":{"inv":3000.0},"client_name":"dashboard"}\n'
            )
            await writer.drain()
            reply = Reply.model_validate_json(await asyncio.wait_for(reader.readline(), 1))
            assert reply.error == "invalid daemon request"
            callback.assert_not_awaited()
            assert channel.next_request() is None
        finally:
            writer.close()
            await writer.wait_closed()


async def test_submit_socket_omits_unset_fields(tmp_path: Path) -> None:
    settings = settings_at(tmp_path)
    expected = Reply(text="supervised")
    callback = AsyncMock(return_value=expected)
    async with DaemonChannel(settings) as channel:
        channel.native_request = callback
        reply = await submit_socket(settings, "supervise_export", ratings_w={"inv": 3000.0})
        assert reply == expected
        callback.assert_awaited_once_with(
            Request(op="supervise_export", ratings_w={"inv": 3000.0}), None
        )


async def test_shutdown_releases_socket_caller_waiting_on_queued_request(tmp_path: Path) -> None:
    # #1000: a caller blocked on a queued request must not pin wait_closed(),
    # so shutdown has to settle the queue before awaiting the connections.
    settings = settings_at(tmp_path)
    channel = DaemonChannel(settings)
    await channel.__aenter__()
    try:
        caller = asyncio.create_task(submit_socket(settings, "apply"))
        pending = await asyncio.wait_for(channel.queue.get(), 1)
        assert pending.request == Request(op="apply")
        channel.queue.put_nowait(pending)  # nothing consumes it; it stays queued
    finally:
        await asyncio.wait_for(channel.__aexit__(None, None, None), 5)
    reply = await asyncio.wait_for(caller, 5)
    assert reply is not None and reply.error == "daemon stopped"
    assert not channel.path.exists()


async def test_stale_socket_replaced_and_shutdown_drains_queue(tmp_path: Path) -> None:
    settings = settings_at(tmp_path)
    channel = DaemonChannel(settings)
    channel.path.write_text("stale")
    async with channel:
        task = asyncio.create_task(channel.submit("replan"))
        await asyncio.sleep(0)
        assert not channel.queue.empty()
    assert (await task).error == "daemon stopped"
    assert (await channel.submit("apply")).error == "daemon stopped"
    async with DaemonChannel(settings) as restarted:
        assert restarted.path.is_socket()


async def test_request_read_timeout_rejects_without_execution(tmp_path: Path) -> None:
    async with DaemonChannel(settings_at(tmp_path)) as channel:
        reader, writer = await asyncio.open_unix_connection(str(channel.path))
        writer.write(b'{"op":')
        await writer.drain()
        assert b'invalid daemon request' in await asyncio.wait_for(reader.readline(), 6)
        assert channel.queue.empty()
        writer.close()
        await writer.wait_closed()


def test_peer_uid_is_kernel_reported_uid() -> None:
    left, right = socket.socketpair(socket.AF_UNIX)
    with left, right:
        writer = SimpleNamespace(get_extra_info=lambda name: left)
        assert daemon_channel._peer_uid(writer) == os.getuid()  # type: ignore[arg-type]
    assert daemon_channel._peer_uid(SimpleNamespace(get_extra_info=lambda name: None)) is None  # type: ignore[arg-type]


async def test_reset_on_close_still_returns_the_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def reset(self: asyncio.StreamWriter) -> None:
        raise ConnectionResetError

    settings = settings_at(tmp_path)
    async with DaemonChannel(settings):
        monkeypatch.setattr(asyncio.StreamWriter, "wait_closed", reset)
        reply = await submit_socket(settings, "authority_status")
    assert reply is not None and reply.authority is not None


@pytest.mark.parametrize("uid", [None, os.getuid() + 1])
async def test_foreign_or_unknown_peer_refused_before_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uid: int | None
) -> None:
    monkeypatch.setattr(daemon_channel, "_peer_uid", lambda writer: uid)
    settings = settings_at(tmp_path)
    async with DaemonChannel(settings) as channel:
        reply = await submit_socket(settings, "apply")
        assert reply is not None and reply.error == "daemon request refused"
        assert channel.queue.empty()


async def test_owner_mode_request_is_served_before_queued_work(tmp_path: Path) -> None:
    async with DaemonChannel(settings_at(tmp_path)) as channel:
        work = [asyncio.create_task(channel.submit("apply")) for _ in range(3)]
        mode = asyncio.create_task(channel.submit_mode("observe", 4))
        await asyncio.sleep(0)
        first = channel.next_request()
        assert first is not None and first.request.op == "mode"
        assert channel.next_request().request.op == "apply"  # type: ignore[union-attr]
        for task in (*work, mode):
            task.cancel()


@pytest.mark.parametrize("payload", [
    b'{"op":"pair_replace"}',
    b'{"op":"pair_replace","from_site":"old"}',
    b'{"op":"pair_replace","to_site":"new"}',
    b'{"op":"pair_replace","from_site":"old","to_site":"new","event":"extra"}',
    b'{"op":"pair_replace","from_site":"old","to_site":"new","unexpected":true}',
    b'{"op":"pair_replace","from_site":"' + b'x' * 37 + b'","to_site":"new"}',
    b'{"op":"pair_replace","from_site":"old","to_site":"' + b'x' * 37 + b'"}',
    b'{"op":"integration_link","from_site":"old"}',
    b'{"op":"pair_replace","from_site":123,"to_site":"new"}',
    # Valid fields, over the line cap only through JSON whitespace.
    b'{"op":"pair_replace","from_site":"old","to_site":"new"'
    + b' ' * daemon_channel.MAX_CONFIG_BYTES + b'}',
])
async def test_pair_request_validation_never_dispatches(tmp_path, payload):
    callback = AsyncMock()
    async with DaemonChannel(settings_at(tmp_path)) as channel:
        channel.pair_replace = callback
        reader, writer = await asyncio.open_unix_connection(str(channel.path))
        writer.write(payload + b'\n')
        await writer.drain()
        reply = Reply.model_validate_json(await reader.readline())
        assert reply.error == "invalid daemon request"
        callback.assert_not_awaited()
        assert channel.next_request() is None
        writer.close()
        await writer.wait_closed()


@pytest.mark.parametrize("field", ["duration", "keep_protection", "target", "entity", "date"])
def test_rebuild_accepts_only_op(field):
    with pytest.raises(ValidationError):
        Request.model_validate({"op": "rebuild_load", field: {
            "duration": "one_hour", "keep_protection": True, "target": "observe",
        }.get(field, "2026-01-01")})


async def test_rebuild_refused_in_repair(tmp_path):
    settings = settings_at(tmp_path)
    async with DaemonChannel(settings) as channel:
        channel.settings_service = SimpleNamespace(repair=["broken"])
        reply = await submit_socket(settings, "rebuild_load")
        assert reply.error == "configuration_repair"
        assert channel.next_request() is None


@pytest.mark.parametrize("disconnect", ["client", "handler", None])
async def test_inline_rebuild_finishes_even_on_disconnect_and_shutdown(
    tmp_path, monkeypatch, disconnect,
):
    from ha_spark.ha import statistics

    settings = settings_at(tmp_path)
    cleared = asyncio.Event()
    resume = asyncio.Event()
    commands = []

    async def command(url, token, payload, _timeout):
        commands.append(payload["type"])
        if payload["type"] == "recorder/list_statistic_ids":
            return [{"statistic_id": "sensor.grid", "unit_of_measurement": "kWh"}]
        if payload["type"] == "recorder/statistics_during_period":
            return {"sensor.grid": [{"start": 3600000, "change": 2}]}
        if payload["type"] == "recorder/clear_statistics":
            cleared.set()
            await resume.wait()

    monkeypatch.setattr(statistics, "_command", command)
    async with DaemonChannel(settings) as channel:
        channel.settings_service = SimpleNamespace(
            repair=None, settings=settings.model_copy(update={
                "derive_grid_import_entity": "sensor.grid",
            }),
        )
        caller = asyncio.create_task(submit_socket(settings, "rebuild_load"))
        await asyncio.wait_for(cleared.wait(), 2)
        other = await asyncio.wait_for(submit_socket(settings, "rebuild_load"), 1)
        assert "already running" in other.error
        assert channel.next_request() is None
        if disconnect:
            if disconnect == "client":
                caller.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await caller
            else:
                handler, = channel._handlers
                handler.cancel()
                assert (await caller).error == RESPONSE_UNAVAILABLE
                assert not channel._rebuild.done()
            # Shutdown cancels open handlers, but must drain the independent rebuild.
            asyncio.get_running_loop().call_later(0.05, resume.set)
        else:
            resume.set()
            reply = await caller
            assert reply.error is None
            assert "1 hourly" in reply.text and "1970-01-01" in reply.text
            assert "coverage:" in reply.text
    assert commands == ["recorder/list_statistic_ids", "recorder/statistics_during_period",
                        "recorder/clear_statistics", "recorder/import_statistics"]


async def test_pair_unbound_and_repair_refusals_and_shutdown(tmp_path):
    settings = settings_at(tmp_path)
    channel = DaemonChannel(settings)
    async with channel:
        reply = await submit_socket(settings, "pair_replace", from_site="old", to_site="new")
        assert reply.error == "not_available"
        callback = AsyncMock()
        channel.pair_replace = callback
        channel.settings_service = type("Repairing", (), {"repair": ["broken"]})()
        reply = await submit_socket(settings, "pair_replace", from_site="old", to_site="new")
        assert reply.error == "configuration_repair"
        callback.assert_not_awaited()
        assert channel.next_request() is None
    assert channel.pair_replace is None
