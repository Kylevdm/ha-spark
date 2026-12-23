"""Async Home Assistant WebSocket client.

Handles the auth handshake, subscribes to ``state_changed`` events, dispatches
them to registered listeners, and reconnects with exponential backoff.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import itertools
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

import websockets
from websockets.asyncio.client import ClientConnection, connect

from ha_spark.ha.models import StateChangedEvent
from ha_spark.logging import get_logger

log = get_logger(__name__)

StateListener = Callable[[StateChangedEvent], Awaitable[None]]

# Reconnect backoff schedule (seconds), mirroring the project's retry guidance.
_BACKOFF_SCHEDULE = (2, 4, 8, 16)

_REPLY_TOKEN = re.compile(r"[a-z0-9_]{1,40}")
_HA_VERSION = re.compile(r"[A-Za-z0-9.]{1,20}")


def _safe_token(value: object, *, secret: str) -> str:
    """Return an HA reply token only when short and safe, never the access token."""
    if (
        isinstance(value, str)
        and value != secret
        and _REPLY_TOKEN.fullmatch(value)
    ):
        return value
    return "unknown"


def _failure_code(msg: dict[str, Any], *, secret: str) -> str:
    """Return HA's error code only when it is a short safe token, else ``unknown``."""
    error = msg.get("error")
    if isinstance(error, dict):
        return _safe_token(error.get("code"), secret=secret)
    return "unknown"


def _safe_ha_version(value: object, *, secret: str) -> str:
    """Return an HA version only when it looks like one, never the access token."""
    if isinstance(value, str) and value != secret and _HA_VERSION.fullmatch(value):
        return value
    return "unknown"


def _ws_failure(exc: BaseException) -> str:
    """Describe a connection failure with our own words, never HA's close reason.

    A ``ConnectionClosed`` carries the server's close reason in its text, so only
    the exception class and a numeric code or errno name are reported.
    """
    if isinstance(exc, websockets.ConnectionClosed):
        close = exc.rcvd if exc.rcvd is not None else exc.sent
        code = close.code if close is not None else None
        return f"ConnectionClosed (code={code})"
    if isinstance(exc, websockets.InvalidStatus):
        return f"InvalidStatus (status={exc.response.status_code})"
    if isinstance(exc, OSError) and exc.errno is not None and exc.errno in errno.errorcode:
        return f"{type(exc).__name__} ({errno.errorcode[exc.errno]})"
    return type(exc).__name__


class HomeAssistantAuthError(RuntimeError):
    """Raised when the WebSocket auth handshake is rejected."""


async def _authenticate(ws: ClientConnection, token: str) -> str:
    """Perform the HA WebSocket auth handshake; return the HA version string.

    Raises :class:`HomeAssistantAuthError` if the handshake is rejected.
    """
    msg = json.loads(await ws.recv())
    if msg.get("type") != "auth_required":
        raise HomeAssistantAuthError(
            # After a reconnect the server may already know the token.
            f"unexpected first message: {_safe_token(msg.get('type'), secret=token)}"
        )
    await ws.send(json.dumps({"type": "auth", "access_token": token}))
    result = json.loads(await ws.recv())
    if result.get("type") != "auth_ok":
        raise HomeAssistantAuthError(
            f"auth rejected: {_safe_token(result.get('type'), secret=token)}"
        )
    return _safe_ha_version(result.get("ha_version"), secret=token)


class HomeAssistantWebSocket:
    """Maintains a WebSocket connection to Home Assistant and streams events."""

    def __init__(self, ws_url: str, token: str) -> None:
        self._ws_url = ws_url
        self._token = token
        self._listeners: list[StateListener] = []
        self._ids = itertools.count(1)
        self._task: asyncio.Task[None] | None = None
        self._connected = asyncio.Event()

    def add_listener(self, listener: StateListener) -> None:
        """Register a coroutine called for every ``state_changed`` event."""
        self._listeners.append(listener)

    def start(self) -> None:
        """Start the background connection loop."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="ha-websocket")

    async def stop(self) -> None:
        """Stop the background connection loop."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._connected.clear()

    async def wait_connected(self, timeout: float | None = None) -> None:  # noqa: ASYNC109
        """Block until the initial subscription is established."""
        await asyncio.wait_for(self._connected.wait(), timeout=timeout)

    async def _run(self) -> None:
        attempt = 0
        while True:
            try:
                async with connect(self._ws_url, max_size=None) as ws:
                    ha_version = await _authenticate(ws, self._token)
                    log.info("WebSocket authenticated (HA %s)", ha_version)
                    await self._subscribe(ws)
                    attempt = 0  # reset backoff after a clean connect
                    self._connected.set()
                    await self._consume(ws)
            except asyncio.CancelledError:
                raise
            except HomeAssistantAuthError:
                log.error("WebSocket authentication failed; not retrying")
                raise
            except (OSError, websockets.WebSocketException) as exc:
                self._connected.clear()
                delay = _BACKOFF_SCHEDULE[min(attempt, len(_BACKOFF_SCHEDULE) - 1)]
                attempt += 1
                log.warning(
                    "WebSocket disconnected (%s); reconnecting in %ss",
                    _ws_failure(exc),
                    delay,
                )
                await asyncio.sleep(delay)

    @staticmethod
    async def probe(ws_url: str, token: str, *, timeout: float = 10.0) -> str:  # noqa: ASYNC109
        """One-shot connect + auth handshake (no reconnect loop); return HA version.

        Used by the ``health`` command so a rejected auth surfaces as a clear
        :class:`HomeAssistantAuthError` rather than a generic timeout.
        """
        async with asyncio.timeout(timeout), connect(ws_url, max_size=None) as ws:
            return await _authenticate(ws, token)

    async def _subscribe(self, ws: ClientConnection) -> None:
        sub_id = next(self._ids)
        await ws.send(
            json.dumps(
                {"id": sub_id, "type": "subscribe_events", "event_type": "state_changed"}
            )
        )
        result = json.loads(await ws.recv())
        if not (result.get("type") == "result" and result.get("success")):
            raise HomeAssistantAuthError(
                f"subscribe failed (code={_failure_code(result, secret=self._token)})"
            )
        log.info("Subscribed to state_changed events")

    async def _consume(self, ws: ClientConnection) -> None:
        async for raw in ws:
            msg = json.loads(raw)
            if msg.get("type") != "event":
                continue
            event = msg.get("event", {})
            if event.get("event_type") != "state_changed":
                continue
            await self._dispatch(event.get("data", {}))

    async def _dispatch(self, data: dict[str, Any]) -> None:
        try:
            parsed = StateChangedEvent.model_validate(data)
        except Exception as exc:  # noqa: BLE001 - never let a bad payload kill the loop
            # No traceback: a pydantic ValidationError echoes the payload's
            # input values, which are Home Assistant's, not ours.
            log.error(
                "Failed to parse state_changed payload (%s)", type(exc).__name__
            )
            return
        for listener in self._listeners:
            try:
                await listener(parsed)
            except Exception:  # noqa: BLE001 - isolate listener failures
                log.exception("State listener raised")
