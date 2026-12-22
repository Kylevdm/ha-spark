"""Strict command envelopes; fetched requests are never hardware permissions.

This pure module mirrors the add-on schema, pinned by shared golden fixtures.
Only the authority controller or a gated device handler may execute a command.
"""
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


Instant = Annotated[datetime, BeforeValidator(_instant)]
AwareInstant = Annotated[AwareDatetime, BeforeValidator(_instant)]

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


class ChargeCurrentLimit(Record):
    kind: Literal["charge_current_limit"]
    inverter_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    current_a: float = Field(ge=0, le=62.5)


class ChargeWindow(Record):
    kind: Literal["charge_window"]
    inverter_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    current_a: float = Field(ge=0, le=62.5)
    start: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    end: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")


class ExportEvent(Record):
    direction: Literal["export"]
    start: Instant
    end: Instant

    @model_validator(mode="after")
    def validate_window(self) -> "ExportEvent":
        if self.start.utcoffset() is None or self.end.utcoffset() is None:
            raise ValueError("invalid event window")
        if self.end <= self.start:
            raise ValueError("invalid event window")
        return self


class ExportInterval(Record):
    start: Instant
    end: Instant

    @model_validator(mode="after")
    def validate_window(self) -> "ExportInterval":
        if self.start.utcoffset() is None or self.end.utcoffset() is None:
            raise ValueError("invalid export window")
        if self.end <= self.start:
            raise ValueError("invalid export window")
        return self


class ExportSoc(Record):
    ok: bool = Field(strict=True)
    soc_pct: float = Field(ge=0, le=100, allow_inf_nan=False)
    observed_at: Instant

    @model_validator(mode="after")
    def validate_aware(self) -> "ExportSoc":
        if self.observed_at.utcoffset() is None:
            raise ValueError("invalid SoC time")
        return self


class ExportNone(Record):
    kind: Literal["export"]
    inverter_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    request: Literal["none"]


class ExportUntrusted(Record):
    kind: Literal["export"]
    inverter_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    request: Literal["untrusted"]


class ExportWindow(Record):
    kind: Literal["export"]
    inverter_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    request: Literal["window"]
    event: ExportEvent
    window: ExportInterval
    planned_export_kw: float = Field(gt=0, allow_inf_nan=False)
    dno_export_limit_kw: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    soc: ExportSoc


class DatedChargeNone(Record):
    kind: Literal["dated_charge"]
    inverter_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    request: Literal["none"]


class DatedChargeUntrusted(Record):
    kind: Literal["dated_charge"]
    inverter_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    request: Literal["untrusted"]


class DatedChargeWindow(Record):
    kind: Literal["dated_charge"]
    inverter_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    request: Literal["window"]
    current_a: float = Field(ge=0, le=62.5)
    start: Instant
    end: Instant
    # api_version 6: the window's target, so a hold handover can reclaim near it (#769).
    target_soc_pct: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_window(self) -> "DatedChargeWindow":
        if self.start.utcoffset() is None or self.end.utcoffset() is None:
            raise ValueError("invalid charge window")
        if self.end <= self.start:
            raise ValueError("invalid charge window")
        return self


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

    def for_older_addon(self) -> "CommandResult":
        """The same result in the reasons add-ons up to 0.51.2 know.

        Such an add-on refuses a result with any other reason and keeps its command pending.
        It knows the grid-charge permission only as part of ``fallback_valid`` (#1041).
        """
        return self.model_copy(update={"reasons": list(dict.fromkeys(
            "fallback_valid" if reason == "grid_charge_permitted" else reason
            for reason in self.reasons))})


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
