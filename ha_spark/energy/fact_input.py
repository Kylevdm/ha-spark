"""Validate household facts at the agent write boundary, before opening SQLite."""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from datetime import date
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from ha_spark.energy.context import (
    DEFAULT_USAGE_FACTOR,
    KINDS,
    MAX_FACTOR,
    MIN_FACTOR,
    ContextStore,
)

if TYPE_CHECKING:
    from ha_spark.config import Settings

MAX_SPAN_DAYS = 90
MAX_HORIZON_DAYS = 366
MAX_NOTE_LENGTH = 200
NEUTRAL_FACTOR = 1.0
INVALID_FACT = "invalid household context fact"


class FactInputError(ValueError):
    """Invalid fact input; the message never contains any submitted values."""


class FactInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    kind: str
    start_date: date
    end_date: date
    note: str = ""
    factor: float | None = Field(default=None, ge=MIN_FACTOR, le=MAX_FACTOR, allow_inf_nan=False)

    @field_validator("kind")
    @classmethod
    def _check_kind(cls, value: str) -> str:
        if value not in KINDS:
            raise ValueError("unknown fact kind")
        return value

    @field_validator("start_date", "end_date", mode="before")
    @classmethod
    def _parse_date(cls, value: object) -> object:
        if isinstance(value, str):
            day = date.fromisoformat(value)
            if day.isoformat() != value:
                raise ValueError("expected YYYY-MM-DD")
            return day
        return value  # strict date validation rejects datetimes and numeric timestamps

    @field_validator("note")
    @classmethod
    def _check_note(cls, value: str) -> str:
        # Check before stripping so trailing line breaks are rejected too.
        # Surrogates also cannot be stored as SQLite text.
        if any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in value):
            raise ValueError("invalid character in note")
        note = value.strip()
        if len(note) > MAX_NOTE_LENGTH:
            raise ValueError("note is too long")
        return note

    @model_validator(mode="after")
    def _check_span_and_factor(self) -> FactInput:
        span = (self.end_date - self.start_date).days + 1
        if not 1 <= span <= MAX_SPAN_DAYS:
            raise ValueError("invalid fact span")
        if self.factor is not None:
            if self.kind not in DEFAULT_USAGE_FACTOR:
                raise ValueError("this fact kind does not take a factor")
            if self.kind == "high_usage" and self.factor < NEUTRAL_FACTOR:
                raise ValueError("high usage cannot reduce load")
            if self.kind == "low_usage" and self.factor > NEUTRAL_FACTOR:
                raise ValueError("low usage cannot increase load")
        return self


def _check_horizon(fact: FactInput, today: date) -> None:
    if (
        (fact.end_date - today).days > MAX_HORIZON_DAYS
        or (today - fact.start_date).days > MAX_HORIZON_DAYS
    ):
        raise FactInputError(INVALID_FACT) from None


async def save_fact(
    settings: Settings, raw: object, *, today: date, source: str
) -> int:
    """Validate fully, then store the fact with caller-owned provenance and return its id."""
    if not isinstance(raw, Mapping):
        raise FactInputError(INVALID_FACT)
    try:
        fact = FactInput.model_validate(dict(raw))
    except ValidationError:
        raise FactInputError(INVALID_FACT) from None
    _check_horizon(fact, today)

    factor = fact.factor if fact.factor is not None else DEFAULT_USAGE_FACTOR.get(fact.kind)
    async with ContextStore(settings.db_path) as store:
        return await store.add(
            fact.kind, fact.start_date, fact.end_date, note=fact.note, source=source, factor=factor
        )
