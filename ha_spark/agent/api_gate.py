"""Authenticate before the published port routes or reads any body.

Failures back off after PEER_FAILURE_LIMIT per PEER_WINDOW_S, or after
GLOBAL_FAILURE_LIMIT per GLOBAL_WINDOW_S. Track at most MAX_PEERS, evicting
oldest first. Windows start at the first failure and are never extended by
throttled traffic. A valid token bypasses both limits and clears its peer only.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from time import monotonic
from typing import TYPE_CHECKING, Literal

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ha_spark.agent.api_audit import denied
from ha_spark.agent.api_clients import ApiClientPrincipal, ApiClientStore
from ha_spark.agent.exposure import PRINCIPAL_KEY, surface_on

if TYPE_CHECKING:
    from ha_spark.api.server import AppState

PEER_FAILURE_LIMIT = 5
PEER_WINDOW_S = 300
MAX_PEERS = 1024
GLOBAL_FAILURE_LIMIT = 50
GLOBAL_WINDOW_S = 60


class ApiClientGate:
    def __init__(
        self, app: ASGIApp, state: AppState, store: ApiClientStore,
        routes: frozenset[tuple[str, str]], clock: Callable[[], float] | None = None,
    ) -> None:
        self.app = app
        self.state = state
        self.store = store
        self.routes = routes
        self.clock = clock if clock is not None else monotonic
        self.peers: OrderedDict[str | None, tuple[float, int]] = OrderedDict()
        self.global_window = (0.0, 0)

    def _failed(self, peer: str | None) -> int | None:
        now = self.clock()
        while self.peers and next(iter(self.peers.values()))[0] <= now:
            self.peers.popitem(last=False)
        if peer not in self.peers and len(self.peers) >= MAX_PEERS:
            self.peers.popitem(last=False)
        expires, count = self.peers.get(peer, (now + PEER_WINDOW_S, 0))
        self.peers[peer] = (expires, min(count + 1, PEER_FAILURE_LIMIT))
        global_expires, global_count = self.global_window
        if global_expires <= now:
            global_expires, global_count = now + GLOBAL_WINDOW_S, 0
        self.global_window = (global_expires, min(global_count + 1, GLOBAL_FAILURE_LIMIT))
        if count >= PEER_FAILURE_LIMIT:
            return PEER_WINDOW_S
        if global_count >= GLOBAL_FAILURE_LIMIT:
            return GLOBAL_WINDOW_S
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            denied(None, "request_refused")
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = scope.get("headers", [])
        authorization = [value for name, value in headers if name.lower() == b"authorization"]
        client = scope.get("client")
        peer = client[0] if client else None
        principal = None
        reason: Literal["missing", "malformed", "invalid_credential", "store_unavailable"]
        if not authorization:
            reason = "missing"
        elif (
            len(authorization) != 1 or not authorization[0].isascii()
            or not authorization[0].lower().startswith(b"bearer ")
        ):
            reason = "malformed"
        else:
            reason = "invalid_credential"
            try:
                principal = await self.store.authenticate(authorization[0][7:].decode("ascii"))
            except Exception:
                reason = "store_unavailable"

        if not isinstance(principal, ApiClientPrincipal) or principal.level != "read":
            retry_after = self._failed(peer)
            if retry_after is not None:
                denied(None, "backoff")
                reply = JSONResponse({"detail": "too many failed attempts"}, status_code=429,
                                     headers={"Retry-After": str(retry_after)})
            else:
                denied(None, reason)
                reply = JSONResponse({"detail": "unauthorized"}, status_code=401,
                                     headers={"WWW-Authenticate": "Bearer"})
            await reply(scope, receive, send)
            return

        self.peers.pop(peer, None)
        scope[PRINCIPAL_KEY] = principal
        path = scope["path"].removeprefix(scope.get("root_path", ""))
        if (path == "/mcp" or path.startswith("/mcp/")) and any(
            name.lower() == b"origin" for name, _ in headers
        ):
            denied(principal, "origin")
            await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)
            return
        if not surface_on(self.state):
            denied(principal, "surface_off")
            await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
            return
        # Unregistered paths and methods stay absent even during configuration
        # repair. Let the router handle redirects only for registered paths.
        if path not in ("/mcp", "/mcp/") and (
            scope["method"], path.removesuffix("/")
        ) not in self.routes:
            denied(principal, "request_refused")
            await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
            return

        replace_body = False

        async def audit_response(message: Message) -> None:
            nonlocal replace_body
            if message["type"] == "http.response.start" and message["status"] >= 400:
                denied(principal, "request_refused")
                if path == "/mcp/" and message["status"] == 400:
                    # The SDK's transport validation errors can include rejected
                    # header or body values. Keep the JSON-RPC error value-free.
                    replace_body = True
                    reply = JSONResponse({
                        "jsonrpc": "2.0", "id": "server-error",
                        "error": {"code": -32600, "message": "Invalid request"},
                    }, status_code=400)
                    await reply(scope, receive, send)
            if not replace_body:
                await send(message)

        await self.app(scope, receive, audit_response)
