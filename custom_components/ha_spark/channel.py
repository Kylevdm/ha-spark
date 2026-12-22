"""Bounded heartbeat and command clients; only fixed outcomes cross the boundary.

No request, response, credential or exception text is logged or retained. Redirects
are disabled so the discovery endpoint cannot forward the bearer credential.
"""

import asyncio
import json
import logging
from dataclasses import dataclass
from enum import StrEnum

import aiohttp

from . import wire
from .commands import CommandResult, FetchReply, FetchRequest
from .wire import Summary, VersionEnvelope

_LOGGER = logging.getLogger(__name__)


class Outcome(StrEnum):
    """Allowlisted channel and liveness outcomes."""

    COUNTED = "counted"
    UNREACHABLE = "unreachable"
    TIMEOUT = "timeout"
    SERVER_ERROR = "server_error"
    MALFORMED = "malformed"
    STALE_TICK = "stale_tick"
    FUTURE_TICK = "future_tick"
    NULL_TICK = "null_tick"
    UNAUTHORIZED = "unauthorized"
    SESSION_MISMATCH = "session_mismatch"
    VERSION_REFUSED = "version_refused"
    VERSION_SKEW = "version_skew"
    INCOMPATIBLE = "incompatible"


@dataclass(frozen=True)
class PollResult:
    """A validated envelope or a fixed failure code, never raw HTTP data."""

    outcome: Outcome
    summary: Summary | None = None
    envelope: VersionEnvelope | None = None


async def _async_command_post(
    session: aiohttp.ClientSession, *, url: str, token: str, body: dict[str, object],
    reply_cap: int,
) -> object:
    """Stream an authenticated response; failures carry no untrusted text."""
    try:
        async with asyncio.timeout(10), session.post(
            url, json=body, headers={"Authorization": f"Bearer {token}"}, allow_redirects=False,
        ) as response:
            if response.status != 200:
                raise ValueError
            raw = bytearray()
            stream = response.content
            while chunk := await stream.read(reply_cap + 1 - len(raw)):
                raw.extend(chunk)
                if len(raw) > reply_cap:
                    raise ValueError
            return json.loads(raw)
    except Exception:
        raise ValueError("command channel unavailable") from None


async def async_fetch_commands(
    session: aiohttp.ClientSession, *, url: str, token: str, request: FetchRequest,
) -> FetchReply | None:
    try:
        raw = await _async_command_post(session, url=url, token=token,
                                       body=request.model_dump(), reply_cap=65536)
        return FetchReply.model_validate(raw)
    except (ValueError, RecursionError):
        return None


async def async_post_result(
    session: aiohttp.ClientSession, *, url: str, token: str, result: CommandResult,
) -> bool:
    """True once the add-on accepts it; one more try in the words an older add-on knows."""
    if await _async_post_result(session, url=url, token=token, result=result):
        return True
    older = result.for_older_addon()
    return older != result and await _async_post_result(
        session, url=url, token=token, result=older)


async def _async_post_result(
    session: aiohttp.ClientSession, *, url: str, token: str, result: CommandResult,
) -> bool:
    if len(result.model_dump_json().encode()) > 16384:
        return False
    try:
        reply = await _async_command_post(session, url=url, token=token,
                                         body=result.model_dump(), reply_cap=16384)
        return reply == {"accepted": True}
    except (ValueError, RecursionError):
        return False


async def async_poll(
    session: aiohttp.ClientSession, *, url: str, token: str, snapshot: dict[str, object],
) -> PollResult:
    """Post one snapshot using the shared session, bounded in time and size."""
    try:
        async with asyncio.timeout(10), session.post(
            url, json=snapshot, headers={"Authorization": f"Bearer {token}"},
            allow_redirects=False,
        ) as response:
            if response.status == 401:
                return PollResult(Outcome.UNAUTHORIZED)
            if 500 <= response.status < 600:
                return PollResult(Outcome.SERVER_ERROR)
            if response.status not in {200, 409}:
                return PollResult(Outcome.MALFORMED)
            # read(n) returns what has arrived so far, so collect chunks up to the cap.
            stream = response.content
            raw = b""
            while chunk := await stream.read(65537 - len(raw)):
                raw += chunk
                if len(raw) > 65536:
                    return PollResult(Outcome.MALFORMED)
            body = json.loads(raw)
            if response.status == 409:
                return PollResult(Outcome.VERSION_REFUSED, envelope=wire.parse_refusal(body))
            envelope = wire.parse_version_envelope(body)
            if envelope.api_version not in wire.SUPPORTED_API_VERSIONS:
                return PollResult(Outcome.INCOMPATIBLE, envelope=envelope)
            return PollResult(Outcome.COUNTED, wire.parse_summary(body), envelope)
    except TimeoutError:
        return PollResult(Outcome.TIMEOUT)
    except aiohttp.ClientError:
        return PollResult(Outcome.UNREACHABLE)
    except (ValueError, UnicodeError):
        return PollResult(Outcome.MALFORMED)
    except Exception as exc:  # noqa: BLE001 - only the type may be logged, never its text
        _LOGGER.debug("Heartbeat failed: %s", type(exc).__name__)
        return PollResult(Outcome.UNREACHABLE)
