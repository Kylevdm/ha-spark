"""FastMCP server exposing the agent tool core, gated per request.

Mounts at ``/mcp`` from :func:`ha_spark.api.server.build_app`. The tools are the
same protocol-agnostic core the ``/agent/*`` routes use (:mod:`ha_spark.agent.tools`);
this module only adapts them to MCP and applies the same exposure gating, so an
LLM client sees exactly the tools the configured tier permits. The act/write
tools route through the same operating-mode-gated paths as the routes -- the
model never reaches ``call_service`` directly -- and ``set_config`` refuses every
change until owner-approved config proposals exist (#457).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ContentBlock
from mcp.types import Tool as MCPTool

from ha_spark.agent import tools
from ha_spark.agent.exposure import OPERATION_TIERS, Tier, allowed
from ha_spark.api.server import AGENT_CONFIG_REFUSAL, AppState


class _Gated(FastMCP):
    """FastMCP with every tool registered once, gated per request by :func:`allowed`.

    ``list_tools`` hides and ``call_tool`` rejects (as ``Unknown tool``, so a
    denied tool reads the same as one absent below the tier) anything denied at
    the live tier. ``state.settings`` is read per call -- never captured at
    ``build_mcp`` time -- so a runtime exposure change applies without a
    rebuild, and ``agent_surface == "off"`` denies every tool (#93).
    """

    def __init__(self, state: AppState, **settings: Any) -> None:
        super().__init__("ha-spark", **settings)
        self._state = state

    def _permitted(self, name: str) -> bool:
        tier: Tier | None = OPERATION_TIERS.get(name)
        return tier is not None and allowed(self._state, tier)

    async def list_tools(self) -> list[MCPTool]:
        return [t for t in await super().list_tools() if self._permitted(t.name)]

    async def call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        if not self._permitted(name):
            raise ToolError(f"Unknown tool: {name}")
        if name == "get_statistics":
            # FastMCP JSON-decodes this string to None, which means today to the tool.
            at = arguments.get("at")
            if isinstance(at, str) and at.strip() == "null":
                raise ToolError(tools.INVALID_AT)
        return await super().call_tool(name, arguments)


def build_mcp(state: AppState) -> FastMCP:
    """Build the FastMCP server: every tool registered once, gated at call time.

    The gate is :func:`~ha_spark.agent.exposure.allowed` evaluated per request
    against the live ``state.settings``, so an owner's ``POST /api/config`` on
    ingress applies without a restart; the ``agent_surface`` master switch denies the surface.
    """
    mcp = _Gated(
        state,
        # Mounting the streamable-HTTP app at /mcp with the default path ("/mcp")
        # would serve the endpoint at /mcp/mcp; "/" makes it /mcp/.
        streamable_http_path="/",
        # Tool server: no per-client session state, so skip session-id round-trips.
        stateless_http=True,
        # Keep the Host allow-list off (2026-06-25): hosts vary behind ingress
        # and Nabu Casa, where a fixed list would reject legitimate clients.
        # build_app rejects every present Origin on the token-gated published
        # port; ingress accepts HA's varying browser Origin after its peer gate.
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
    async def get_health() -> dict[str, object]:
        """Doctor checks (HA/Ollama/DB/history)."""
        return (await tools.get_health(state.settings)).model_dump()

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

    @mcp.tool()
    async def add_context(
        kind: str, start_date: str, end_date: str, note: str = ""
    ) -> dict[str, object]:
        """Add a household context fact (e.g. away/guests). Dates are ISO YYYY-MM-DD."""
        return (
            await tools.add_context(
                state.settings,
                kind,
                date.fromisoformat(start_date),
                date.fromisoformat(end_date),
                note=note,
            )
        ).model_dump()

    @mcp.tool()
    async def run_plan() -> dict[str, object]:
        """Recompute and apply the plan now (apply gated by the site operating mode)."""
        return (await tools.run_plan(state.settings, executor=state.executor)).model_dump()

    @mcp.tool()
    async def set_config(updates: Any = None) -> dict[str, object]:
        """Unavailable: agent config changes need owner approval (not in this version)."""
        # Untyped so FastMCP's argument validation can't fail first and echo
        # the submitted value in its error; the argument is never read (#457).
        raise ToolError(f"{AGENT_CONFIG_REFUSAL['error']}: {AGENT_CONFIG_REFUSAL['detail']}")

    return mcp
