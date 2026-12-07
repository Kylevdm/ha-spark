"""Per-request permission for the published API's six read operations."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from starlette.types import Scope

from ha_spark.agent.api_clients import ApiClientPrincipal

if TYPE_CHECKING:
    from ha_spark.api.server import AppState

PRINCIPAL_KEY = "ha_spark.api_client"
READ_OPERATIONS = frozenset({
    "get_plan", "get_state", "get_forecast", "get_predictions", "get_context", "get_statistics",
})
# The published port's whole HTTP surface besides the ``/mcp`` mount (method, path).
# ``_published_app`` refuses to build if its registered routes differ from this.
PUBLISHED_ROUTES = frozenset({
    ("GET", "/agent/plan"), ("GET", "/agent/state"), ("GET", "/agent/forecast"),
    ("GET", "/agent/predictions"), ("GET", "/agent/context"), ("GET", "/agent/statistics"),
    ("GET", "/openapi.json"),
})
Tier = Literal["read", "act", "write"]


def principal_from(scope: Scope) -> ApiClientPrincipal | None:
    principal = scope.get(PRINCIPAL_KEY)
    return principal if isinstance(principal, ApiClientPrincipal) else None


def surface_on(state: AppState) -> bool:
    try:
        return state.settings.agent_surface == "on"
    except RuntimeError:
        # Initial configuration repair has no trusted settings snapshot.
        return False


def allowed(state: AppState, principal: ApiClientPrincipal | None, tier: Tier) -> bool:
    """Deny by default; only registered read operations have a tier on this surface."""
    return (principal is not None and principal.level == "read" and tier == "read"
            and surface_on(state))
