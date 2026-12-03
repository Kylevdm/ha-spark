"""The published MCP adapter for the same six reads as the REST API."""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from typing import Any, Never

import mcp
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ContentBlock
from mcp.types import Tool as MCPTool
from starlette.requests import Request

from ha_spark.agent import tools
from ha_spark.agent.api_audit import denied
from ha_spark.agent.api_clients import ApiClientPrincipal
from ha_spark.agent.exposure import READ_OPERATIONS, allowed, principal_from
from ha_spark.api.server import AppState


class _Gated(FastMCP):
    def __init__(self, state: AppState, **settings: Any) -> None:
        super().__init__("ha-spark", **settings)
        self._state = state

    def _principal(self) -> ApiClientPrincipal | None:
        try:
            request = self._mcp_server.request_context.request
        except LookupError:
            return None
        return principal_from(request.scope) if isinstance(request, Request) else None

    async def list_tools(self) -> list[MCPTool]:
        principal = self._principal()
        if not allowed(self._state, principal, "read"):
            denied(principal, "tool_not_allowed")
            return []
        return [t for t in await super().list_tools() if t.name in READ_OPERATIONS]

    async def call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        principal = self._principal()
        if name not in READ_OPERATIONS or not allowed(self._state, principal, "read"):
            denied(principal, "tool_not_allowed")
            raise ToolError("Unknown tool")
        if name == "get_statistics":
            # FastMCP JSON-decodes this string to None, which means today to the tool.
            at = arguments.get("at")
            if isinstance(at, str) and at.strip() == "null":
                denied(principal, "invalid_arguments")
                raise ToolError(tools.INVALID_AT)
        try:
            return await super().call_tool(name, arguments)
        except ToolError as exc:
            # FastMCP wraps tool failures with exception text. Preserve only
            # the public statistics errors, never an unexpected failure's text.
            detail = str(exc).removeprefix("Error executing tool get_statistics: ")
            denied(principal, "request_refused")
            if name == "get_statistics" and detail in (
                tools.INVALID_RANGE, tools.INVALID_AT, "statistics unavailable",
            ):
                raise ToolError(f"Error executing tool get_statistics: {detail}") from None
            raise ToolError("Tool unavailable") from None

    async def read_resource(self, uri: Any) -> Never:
        denied(self._principal(), "request_refused")
        raise ToolError("Unknown resource")

    async def get_prompt(self, name: str, arguments: dict[str, Any] | None = None) -> Never:
        denied(self._principal(), "request_refused")
        raise ToolError("Unknown prompt")


class _DropMcpSdkRootRecords(logging.Filter):
    """Drop root-logger records emitted from inside the MCP SDK package."""

    _SDK_DIR = os.path.dirname(os.path.realpath(mcp.__file__)) + os.sep

    def filter(self, record: logging.LogRecord) -> bool:
        return not (
            record.name == "root" and os.path.realpath(record.pathname).startswith(self._SDK_DIR)
        )


def build_mcp(state: AppState) -> FastMCP:
    """Bind the read tools; resolve their principal from the current HTTP request."""
    # The SDK logs raw messages and unknown tool names. Use only our fixed audit
    # messages, even when the add-on's log level is DEBUG.
    logging.getLogger("mcp").setLevel(logging.CRITICAL + 1)
    # It also logs rejected messages through the root logger (module-level
    # ``logging.warning``), which the line above does not reach.
    root = logging.getLogger()
    if not any(isinstance(f, _DropMcpSdkRootRecords) for f in root.filters):
        root.addFilter(_DropMcpSdkRootRecords())
    # The SSE transport logs complete response chunks at DEBUG.
    logging.getLogger("sse_starlette").setLevel(logging.INFO)
    mcp = _Gated(
        state,
        # Mounting the streamable-HTTP app at /mcp with the default path ("/mcp")
        # would serve the endpoint at /mcp/mcp; "/" makes it /mcp/.
        streamable_http_path="/",
        # Tool server: no per-client session state, so skip session-id round-trips.
        stateless_http=True,
        # Hosts vary by transport; the published gate refuses every Origin.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @mcp.tool()
    async def get_plan() -> dict[str, object]:
        """The daemon's last charge plan as HA sensor entities."""
        return tools.get_plan(
            state.settings, state.plan, state.plan_run, state.plan_at, state.agent_mode(),
        ).model_dump(mode="json")

    @mcp.tool()
    async def get_state() -> dict[str, object]:
        """Energy inputs from the daemon's last plan (SoC, solar, EV, rates)."""
        return tools.get_state(
            state.settings, state.plan_run, state.plan_at, state.agent_mode(),
        ).model_dump(mode="json")

    @mcp.tool()
    async def get_forecast() -> dict[str, object]:
        """The last plan's load forecast: 48 day-order slots, its date, source."""
        return tools.get_forecast(state.plan_run, state.plan_at).model_dump(mode="json")

    @mcp.tool()
    async def get_predictions() -> dict[str, object]:
        """Proactive decisions/predictions for tomorrow."""
        return (await tools.get_predictions(state.settings)).model_dump()

    @mcp.tool()
    async def get_statistics(range: Any = None, at: Any = None) -> dict[str, object]:
        """Measured energy, cost, battery savings, Axle earnings and coverage
        for a household calendar range (day|week|month|year|all; at = YYYY-MM-DD, default today)."""
        # Untyped so FastMCP's argument validation can't fail first and echo the value.
        if not isinstance(range, str):
            raise ToolError(tools.INVALID_RANGE)
        if at is not None and not isinstance(at, str):
            raise ToolError(tools.INVALID_AT)
        try:
            result = await tools.get_statistics(state.settings, range, at)
        except tools.StatisticsInputError as exc:
            raise ToolError(str(exc)) from None
        except tools.StatisticsUnavailable:
            raise ToolError("statistics unavailable") from None
        return result.model_dump()

    @mcp.tool()
    async def get_context() -> dict[str, object]:
        """Stored household context facts."""
        return (await tools.get_context(state.settings)).model_dump()

    return mcp
