"""Strict command envelopes and the add-on's in-memory, per-session queue.

The integration's matching pure schema is pinned by shared golden fixtures.
Only the authority controller or a gated device handler may execute a command.
"""
import asyncio
import json
from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    model_validator,
)


def _instant(value: object) -> object:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    return value


# Strict: an ISO 8601 string or a datetime, never a unix number or a naive time.
AwareInstant = Annotated[AwareDatetime, Field(strict=True), BeforeValidator(_instant)]

Kind = Literal["transition", "manual", "sync_clock", "reprobe", "apply",
               "supervise_export", "end_supervision"]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Requester(Record):
    requester_kind: Literal["cli", "ingress"]
    user_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")

    @model_validator(mode="after")
    def ingress_user(self) -> "Requester":
        if self.requester_kind == "ingress" and self.user_id is None:
            raise ValueError("missing requester")
        return self


class TransitionPayload(Requester):
    target: Literal["observe", "protect", "optimise"]
    expected_epoch: int = Field(ge=1)


class ManualPayload(Requester):
    target: Literal["manual", "resume"]
    expected_epoch: int = Field(ge=1)
    duration: Literal["one_hour", "until_tomorrow", "until_resumed"] = "one_hour"
    keep_protection: bool = True
    # The deadline the owner was shown (api_version 8). A different one is refused.
    expected_deadline: AwareInstant | None = None


class ReprobePayload(Requester):
    inverter_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")


class ApplyPayload(Record):
    intents: list[dict[str, JsonValue]] = Field(max_length=64)


class SupervisionPayload(Requester):
    event: dict[str, JsonValue]
    ratings_w: dict[str, float]


class EndSupervisionPayload(Requester):
    supervision_id: str = Field(min_length=1, max_length=128)


class Command(Record):
    session_id: str = Field(min_length=1, max_length=128)
    epoch: int = Field(ge=1)
    sequence: int = Field(ge=1)
    kind: Kind
    payload: dict[str, JsonValue]

    @model_validator(mode="after")
    def validate_payload(self) -> "Command":
        schemas: dict[str, type[BaseModel]] = {
                  "transition": TransitionPayload, "manual": ManualPayload,
                  "sync_clock": Requester, "reprobe": ReprobePayload, "apply": ApplyPayload,
                  "supervise_export": SupervisionPayload,
                  "end_supervision": EndSupervisionPayload}
        schemas[self.kind].model_validate(self.payload)
        return self


IntentOutcome = Literal["applied", "unchanged", "deferred", "refused", "unverified", "failed"]
WriteReason = Literal["not_available", "invalid_intent", "limits", "mode", "stale_epoch",
                      "authority_unknown", "gateway_not_owned", "read_only", "untrusted_soc",
                      "grid_charge_not_permitted", "not_supervised", "export_bound_unverified",
                      "export_bounds_exceed_site_limit", "clock_not_trusted",
                      "hold_overlaps_export", "hold_data_untrusted", "power_switch_not_on",
                      "tripped", "export_not_available", "modbus_hub_conflict",
                      "transition_in_progress", "export_aborted", "hold_active"]


class IntentResult(Record):
    """Positionally matched to the request; no rejected values are echoed."""

    outcome: IntentOutcome
    reason: WriteReason | None = None
    written_a: float | None = Field(default=None, ge=0, le=62.5)


class CommandResult(Record):
    session_id: str = Field(min_length=1, max_length=128)
    sequence: int = Field(ge=1)
    outcome: Literal[
        "applied", "unchanged", "deferred", "refused", "unverified", "failed", "pending",
    ]
    reason: Literal["not_available", "stale_session", "stale_authority", "replayed",
                    "not_owner", "authority_unknown", "transition_in_progress", "stale_epoch",
                    "no_manual_session", "not_in_active_mode", "preconditions_unmet",
                    "invalid_household_zone", "native_device_missing", "invalid_intent", "limits",
                    "mode", "gateway_not_owned", "read_only", "untrusted_soc",
                    "grid_charge_not_permitted", "not_supervised", "export_bound_unverified",
                    "export_bounds_exceed_site_limit", "clock_not_trusted",
                    "hold_overlaps_export", "hold_data_untrusted", "power_switch_not_on",
                    "tripped", "export_not_available", "not_admin",
                    "modbus_hub_conflict", "export_aborted", "hold_active",
                    "deadline_changed"] | None = None
    intents: list[IntentResult] = Field(default_factory=list, max_length=64)
    epoch: int | None = Field(default=None, ge=1)
    reasons: list[Literal[
        "devices_validated", "evidence_configured", "limits_confirmed", "fallback_valid",
        "grid_charge_permitted", "live_session", "soc_trusted", "soc_recovered",
    ]] = Field(default_factory=list, max_length=8)


class FetchRequest(Record):
    session_id: str = Field(min_length=1, max_length=128)
    integration_session_id: str = Field(min_length=1, max_length=128)
    last_result_sequence: int = Field(ge=0)


class FetchReply(Record):
    session_id: str = Field(min_length=1, max_length=128)
    commands: list[Command] = Field(max_length=16)

    @model_validator(mode="after")
    def ordered(self) -> "FetchReply":
        last = 0
        for command in self.commands:
            if command.sequence <= last:
                raise ValueError("invalid command batch")
            last = command.sequence
        return self


class CommandQueue:
    """Per-boot pending work; a lost result post never acknowledges a command."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.integration_session_id: str | None = None
        self.sequence = 0
        self.pending: dict[int, Command] = {}
        self.results: dict[int, CommandResult] = {}
        self.offered: set[int] = set()
        self.changed = asyncio.Event()

    def enqueue(self, *, epoch: int, kind: Kind,
                payload: dict[str, JsonValue]) -> Command:
        if len(self.pending) >= 64:
            raise ValueError("command queue full")
        command = Command(session_id=self.session_id, epoch=epoch,
                          sequence=self.sequence + 1, kind=kind, payload=payload)
        if len(json.dumps(command.model_dump(), separators=(",", ":")).encode()) > 3800:
            raise ValueError("command too large")
        self.sequence = command.sequence
        self.pending[command.sequence] = command
        return command

    def fetch(self, request: FetchRequest) -> FetchReply:
        if request.session_id != self.session_id:
            raise ValueError("stale session")
        if (self.integration_session_id is not None
                and self.integration_session_id != request.integration_session_id):
            self.pending.clear()
            self.results.clear()
            self.offered.clear()
            self.changed.set()
        self.integration_session_id = request.integration_session_id
        commands = list(self.pending.values())[:16]
        self.offered.update(command.sequence for command in commands)
        reply = FetchReply(session_id=self.session_id, commands=commands)
        if len(json.dumps(reply.model_dump(), separators=(",", ":")).encode()) > 65536:
            raise ValueError("command batch too large")
        return reply

    def accept(self, result: CommandResult) -> Command | None:
        if result.session_id != self.session_id or result.sequence not in self.offered:
            raise ValueError("invalid command result")
        if result.sequence in self.results:
            return None
        if result.outcome == "pending":
            return None
        command = self.pending.pop(result.sequence, None)
        self.results[result.sequence] = result
        while len(self.results) > 64:
            oldest = next(iter(self.results))
            del self.results[oldest]
            self.offered.discard(oldest)
        self.changed.set()
        return command

    async def wait(self, sequence: int) -> CommandResult | None:
        """Wait once, never cancel or resubmit the retained work on timeout."""
        try:
            async with asyncio.timeout(10):
                while sequence in self.pending:
                    self.changed.clear()
                    await self.changed.wait()
        except TimeoutError:
            return None
        return self.results.get(sequence)
