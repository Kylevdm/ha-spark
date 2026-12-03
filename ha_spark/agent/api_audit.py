"""Fixed denial messages; names come only from a validated API client principal."""

from typing import Literal

from ha_spark.agent.api_clients import ApiClientPrincipal
from ha_spark.logging import get_logger

log = get_logger(__name__)


def denied(
    principal: ApiClientPrincipal | None,
    reason: Literal[
        "missing", "malformed", "invalid_credential", "store_unavailable", "backoff",
        "origin", "surface_off", "request_refused", "tool_not_allowed", "invalid_arguments",
    ],
) -> None:
    log.warning("API client denied: client=%s reason=%s",
                principal.name if principal is not None else "unknown", reason)
