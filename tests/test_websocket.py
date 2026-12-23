"""Integration test: run the WS client against a fake HA WebSocket server."""

from __future__ import annotations

import asyncio
import errno
import json

import pytest
import websockets
from websockets.asyncio.client import connect
from websockets.asyncio.server import ServerConnection, serve
from websockets.frames import Close

from ha_spark.ha.models import StateChangedEvent
from ha_spark.ha.websocket import (
    HomeAssistantAuthError,
    HomeAssistantWebSocket,
    _authenticate,
    _ws_failure,
)


async def _fake_ha_handler(ws: ServerConnection) -> None:
    # Auth handshake.
    await ws.send(json.dumps({"type": "auth_required", "ha_version": "2026.6.0"}))
    auth = json.loads(await ws.recv())
    assert auth["type"] == "auth"
    assert auth["access_token"] == "test-token"
    await ws.send(json.dumps({"type": "auth_ok", "ha_version": "2026.6.0"}))

    # Subscription.
    sub = json.loads(await ws.recv())
    assert sub["type"] == "subscribe_events"
    await ws.send(json.dumps({"id": sub["id"], "type": "result", "success": True}))

    # Push one state_changed event.
    await ws.send(
        json.dumps(
            {
                "id": sub["id"],
                "type": "event",
                "event": {
                    "event_type": "state_changed",
                    "data": {
                        "entity_id": "light.kitchen",
                        "old_state": {"entity_id": "light.kitchen", "state": "off",
                                      "attributes": {}},
                        "new_state": {"entity_id": "light.kitchen", "state": "on",
                                      "attributes": {}},
                    },
                },
            }
        )
    )
    # Keep the connection open so the client doesn't treat it as a disconnect.
    await asyncio.sleep(1.0)


async def test_auth_subscribe_and_dispatch() -> None:
    async with serve(_fake_ha_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        url = f"ws://127.0.0.1:{port}/api/websocket"

        received: list[StateChangedEvent] = []
        done = asyncio.Event()

        async def listener(event: StateChangedEvent) -> None:
            received.append(event)
            done.set()

        client = HomeAssistantWebSocket(url, "test-token")
        client.add_listener(listener)
        client.start()
        try:
            await client.wait_connected(timeout=5)
            await asyncio.wait_for(done.wait(), timeout=5)
        finally:
            await client.stop()

        assert len(received) == 1
        assert received[0].entity_id == "light.kitchen"
        assert received[0].new_state is not None
        assert received[0].new_state.state == "on"


@pytest.mark.parametrize(("reply_type", "expected"), [
    ("CANARY_HA_AUTH_TYPE", "unknown"),
    ("auth_invalid", "auth_invalid"),
    ("a" * 40, "a" * 40),
    ("a" * 41, "unknown"),
    (7, "unknown"),
    (None, "unknown"),
])
async def test_auth_reject_does_not_echo_ha_type(
    reply_type: object, expected: str,
) -> None:
    async def handler(ws: ServerConnection) -> None:
        await ws.send(json.dumps({"type": "auth_required"}))
        await ws.recv()
        reply: dict[str, object] = {
            "ha_version": "CANARY_HA_VERSION",
            "message": "CANARY_HA_MESSAGE",
        }
        if reply_type is not None:
            reply["type"] = reply_type
        await ws.send(json.dumps(reply))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        with pytest.raises(HomeAssistantAuthError) as excinfo:
            await HomeAssistantWebSocket.probe(
                f"ws://127.0.0.1:{port}", "test-token", timeout=5
            )
    message = str(excinfo.value)
    assert message == f"auth rejected: {expected}"
    assert "CANARY" not in message


async def test_unexpected_first_message_does_not_echo_ha_type() -> None:
    canary = "CANARY_HA_AUTH_TYPE"

    async def handler(ws: ServerConnection) -> None:
        await ws.send(json.dumps({
            "type": canary,
            "ha_version": canary,
            "message": canary,
        }))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        with pytest.raises(HomeAssistantAuthError) as excinfo:
            await HomeAssistantWebSocket.probe(
                f"ws://127.0.0.1:{port}", "test-token", timeout=5
            )
    message = str(excinfo.value)
    assert message == "unexpected first message: unknown"
    assert canary not in message


@pytest.mark.parametrize(("raw_version", "expected"), [
    ("2026.6.0", "2026.6.0"),
    ("a" * 20, "a" * 20),
    ("a" * 21, "unknown"),
    ("CANARY_HA_VERSION", "unknown"),
    ("2026.6.0\nX", "unknown"),
    (123, "unknown"),
])
async def test_auth_version_only_kept_when_it_looks_like_one(
    raw_version: object, expected: str,
) -> None:
    async def handler(ws: ServerConnection) -> None:
        await ws.send(json.dumps({"type": "auth_required"}))
        await ws.recv()
        await ws.send(json.dumps({"type": "auth_ok", "ha_version": raw_version}))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        version = await HomeAssistantWebSocket.probe(
            f"ws://127.0.0.1:{port}", "test-token", timeout=5
        )
    assert version == expected


async def test_authenticated_log_hides_ha_version_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    canary = "CANARY_HA_VERSION"

    async def handler(ws: ServerConnection) -> None:
        await ws.send(json.dumps({"type": "auth_required"}))
        await ws.recv()
        await ws.send(json.dumps({"type": "auth_ok", "ha_version": canary}))
        sub = json.loads(await ws.recv())
        await ws.send(json.dumps({"id": sub["id"], "type": "result", "success": True}))
        await asyncio.sleep(0.5)

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = HomeAssistantWebSocket(f"ws://127.0.0.1:{port}", "test-token")
        client.start()
        try:
            with caplog.at_level("INFO"):
                await client.wait_connected(timeout=5)
        finally:
            await client.stop()
    assert "WebSocket authenticated (HA unknown)" in caplog.text
    assert canary not in caplog.text


_MISSING = object()


@pytest.mark.parametrize(("error", "expected"), [
    ({"code": "invalid_format", "message": "CANARY_HA_MESSAGE"}, "invalid_format"),
    ({"code": "a" * 40, "message": "CANARY_HA_MESSAGE"}, "a" * 40),
    ({"code": "a" * 41, "message": "CANARY_HA_MESSAGE"}, "unknown"),
    ({"code": "CANARY_HA_CODE", "message": "CANARY_HA_MESSAGE"}, "unknown"),
    ({"code": 7, "message": "CANARY_HA_MESSAGE"}, "unknown"),
    ({"message": "CANARY_HA_MESSAGE"}, "unknown"),
    ("CANARY_HA_MESSAGE", "unknown"),
    (None, "unknown"),
    (_MISSING, "unknown"),
])
async def test_subscribe_failure_uses_only_a_short_code(
    error: object, expected: str,
) -> None:
    async def handler(ws: ServerConnection) -> None:
        await ws.send(json.dumps({"type": "auth_required"}))
        await ws.recv()
        await ws.send(json.dumps({"type": "auth_ok", "ha_version": "2026.6.0"}))
        sub = json.loads(await ws.recv())
        reply: dict[str, object] = {
            "id": sub["id"],
            "type": "result",
            "success": False,
            "result": "CANARY_HA_RESULT",
        }
        if error is not _MISSING:
            reply["error"] = error
        await ws.send(json.dumps(reply))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = HomeAssistantWebSocket(f"ws://127.0.0.1:{port}", "test-token")
        async with connect(f"ws://127.0.0.1:{port}", max_size=None) as ws:
            await _authenticate(ws, "test-token")
            with pytest.raises(HomeAssistantAuthError) as excinfo:
                await client._subscribe(ws)
    message = str(excinfo.value)
    assert message == f"subscribe failed (code={expected})"
    assert "CANARY" not in message


async def test_access_token_never_appears_in_auth_error() -> None:
    token = "secret_token_marker"

    async def handler(ws: ServerConnection) -> None:
        await ws.send(json.dumps({
            "type": "auth_required",
            "ha_version": token,
            "message": token,
        }))
        auth = json.loads(await ws.recv())
        assert auth["access_token"] == token
        await ws.send(json.dumps({
            "type": token,
            "ha_version": token,
            "message": token,
            "error": {"code": token, "message": token},
            "result": token,
        }))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        with pytest.raises(HomeAssistantAuthError) as excinfo:
            await HomeAssistantWebSocket.probe(
                f"ws://127.0.0.1:{port}", token, timeout=5
            )
    assert token not in str(excinfo.value)


async def test_access_token_never_appears_in_version_or_subscribe_error() -> None:
    token = "secret_token_marker"

    async def handler(ws: ServerConnection) -> None:
        await ws.send(json.dumps({
            "type": "auth_required",
            "ha_version": token,
            "message": token,
        }))
        auth = json.loads(await ws.recv())
        assert auth["access_token"] == token
        await ws.send(json.dumps({
            "type": "auth_ok",
            "ha_version": token,
            "message": token,
            "error": {"code": token, "message": token},
            "result": token,
        }))
        sub = json.loads(await ws.recv())
        await ws.send(json.dumps({
            "id": sub["id"],
            "type": "result",
            "success": False,
            "ha_version": token,
            "message": token,
            "error": {"code": token, "message": token},
            "result": token,
        }))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = HomeAssistantWebSocket(f"ws://127.0.0.1:{port}", token)
        async with connect(f"ws://127.0.0.1:{port}", max_size=None) as ws:
            version = await _authenticate(ws, token)
            assert version == "unknown"
            assert token not in version
            with pytest.raises(HomeAssistantAuthError) as excinfo:
                await client._subscribe(ws)
    assert token not in str(excinfo.value)


async def test_access_token_that_looks_like_a_version_is_not_returned() -> None:
    token = "secret123"

    async def handler(ws: ServerConnection) -> None:
        await ws.send(json.dumps({"type": "auth_required"}))
        await ws.recv()
        await ws.send(json.dumps({"type": "auth_ok", "ha_version": token}))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with connect(f"ws://127.0.0.1:{port}", max_size=None) as ws:
            assert await _authenticate(ws, token) == "unknown"


async def test_access_token_never_appears_in_authenticated_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    token = "secret_token_marker"

    async def handler(ws: ServerConnection) -> None:
        await ws.send(json.dumps({
            "type": "auth_required",
            "ha_version": token,
            "message": token,
        }))
        auth = json.loads(await ws.recv())
        assert auth["access_token"] == token
        await ws.send(json.dumps({
            "type": "auth_ok",
            "ha_version": token,
            "message": token,
            "error": {"code": token, "message": token},
            "result": token,
        }))
        sub = json.loads(await ws.recv())
        await ws.send(json.dumps({
            "id": sub["id"],
            "type": "result",
            "success": True,
            "ha_version": token,
            "message": token,
            "error": {"code": token, "message": token},
            "result": token,
        }))
        await asyncio.sleep(0.5)

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = HomeAssistantWebSocket(f"ws://127.0.0.1:{port}", token)
        client.start()
        try:
            with caplog.at_level("INFO"):
                await client.wait_connected(timeout=5)
        finally:
            await client.stop()
    assert "WebSocket authenticated (HA unknown)" in caplog.text
    assert token not in caplog.text


async def test_access_token_never_appears_in_the_first_message_error() -> None:
    # A server that ha-spark reconnects to has seen the token before.
    token = "secret_token_marker"

    async def handler(ws: ServerConnection) -> None:
        await ws.send(json.dumps({"type": token}))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        with pytest.raises(HomeAssistantAuthError) as excinfo:
            await HomeAssistantWebSocket.probe(f"ws://127.0.0.1:{port}", token, timeout=5)
    assert str(excinfo.value) == "unexpected first message: unknown"


async def _wait_for_log(caplog: pytest.LogCaptureFixture, needle: str) -> None:
    """Block until ``needle`` reaches the captured log (or fail the test)."""
    for _ in range(100):  # 100 x 0.05s = 5s
        if needle in caplog.text:
            return
        await asyncio.sleep(0.05)


async def _auth_then_subscribe(ws: ServerConnection) -> int:
    """Run the auth handshake and subscription; return the subscription id."""
    await ws.send(json.dumps({"type": "auth_required", "ha_version": "2026.6.0"}))
    await ws.recv()
    await ws.send(json.dumps({"type": "auth_ok", "ha_version": "2026.6.0"}))
    sub = json.loads(await ws.recv())
    await ws.send(json.dumps({"id": sub["id"], "type": "result", "success": True}))
    return sub["id"]


def _event(sub_id: int, data: dict[str, object]) -> str:
    return json.dumps({
        "id": sub_id, "type": "event",
        "event": {"event_type": "state_changed", "data": data},
    })


async def test_parse_failure_log_carries_no_payload_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    canary = "CANARY_PAYLOAD_VALUE"

    async def handler(ws: ServerConnection) -> None:
        sub_id = await _auth_then_subscribe(ws)
        # A state_changed payload that fails validation, with a marker in a value.
        await ws.send(_event(sub_id, {
            "entity_id": "light.kitchen",
            "old_state": None,
            "new_state": {"entity_id": "light.kitchen", "state": {"leak": canary}},
        }))
        # A good event after it, proving the bad payload did not kill the loop.
        await ws.send(_event(sub_id, {
            "entity_id": "light.kitchen",
            "old_state": None,
            "new_state": {"entity_id": "light.kitchen", "state": "on"},
        }))
        await asyncio.sleep(1.0)

    received: list[StateChangedEvent] = []
    done = asyncio.Event()

    async def listener(event: StateChangedEvent) -> None:
        received.append(event)
        done.set()

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = HomeAssistantWebSocket(f"ws://127.0.0.1:{port}", "test-token")
        client.add_listener(listener)
        client.start()
        try:
            with caplog.at_level("INFO"):
                await client.wait_connected(timeout=5)
                await asyncio.wait_for(done.wait(), timeout=5)
        finally:
            await client.stop()

    assert len(received) == 1
    assert received[0].new_state is not None
    assert received[0].new_state.state == "on"
    assert "Failed to parse state_changed payload" in caplog.text
    assert canary not in caplog.text


async def test_reconnect_log_carries_no_close_reason(
    caplog: pytest.LogCaptureFixture,
) -> None:
    canary = "CANARY_CLOSE_REASON"

    async def handler(ws: ServerConnection) -> None:
        sub_id = await _auth_then_subscribe(ws)
        await ws.send(_event(sub_id, {
            "entity_id": "light.kitchen",
            "old_state": None,
            "new_state": {"entity_id": "light.kitchen", "state": "on"},
        }))
        # The server hangs up, putting its close reason on the wire.
        await ws.close(1011, canary)

    received: list[StateChangedEvent] = []
    done = asyncio.Event()

    async def listener(event: StateChangedEvent) -> None:
        received.append(event)
        done.set()

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = HomeAssistantWebSocket(f"ws://127.0.0.1:{port}", "test-token")
        client.add_listener(listener)
        client.start()
        try:
            with caplog.at_level("INFO"):
                await client.wait_connected(timeout=5)
                await asyncio.wait_for(done.wait(), timeout=5)
                await _wait_for_log(caplog, "WebSocket disconnected")
        finally:
            await client.stop()

    assert len(received) == 1
    assert "WebSocket disconnected" in caplog.text
    assert "code=1011" in caplog.text
    assert canary not in caplog.text
    assert "WebSocket authenticated (HA 2026.6.0)" in caplog.text


@pytest.mark.parametrize("exc, expected", [
    # The server's code wins; ours is used when it never sent one.
    (websockets.ConnectionClosedError(Close(1011, "CANARY"), Close(1000, "CANARY"), True),
     "ConnectionClosed (code=1011)"),
    (websockets.ConnectionClosedError(None, Close(1009, "CANARY")),
     "ConnectionClosed (code=1009)"),
    (websockets.ConnectionClosedError(None, None), "ConnectionClosed (code=None)"),
    (OSError(errno.EHOSTUNREACH, "CANARY"), "OSError (EHOSTUNREACH)"),
    (OSError("CANARY"), "OSError"),
])
def test_ws_failure_names_a_code_but_no_text(exc: Exception, expected: str) -> None:
    assert _ws_failure(exc) == expected


async def test_rejected_auth_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ha_spark.ha.websocket._BACKOFF_SCHEDULE", (0,))
    connections: list[ServerConnection] = []

    async def handler(ws: ServerConnection) -> None:
        connections.append(ws)
        await ws.send(json.dumps({"type": "auth_required"}))
        await ws.recv()
        await ws.send(json.dumps({"type": "auth_invalid"}))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = HomeAssistantWebSocket(f"ws://127.0.0.1:{port}", "test-token")
        client.start()
        assert client._task is not None
        done, _ = await asyncio.wait({client._task}, timeout=2)
        if not done:
            await client.stop()
    assert done, "the client kept running after a rejected auth"
    assert isinstance(client._task.exception(), HomeAssistantAuthError)
    assert len(connections) == 1
