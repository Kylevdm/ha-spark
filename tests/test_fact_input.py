"""Strict household fact input against the real context store."""

from collections import UserDict
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from ha_spark.agent import tools
from ha_spark.config import Settings
from ha_spark.energy.context import ContextStore, combined_factor
from ha_spark.energy.fact_input import FactInputError, save_fact

TODAY = date(2026, 7, 1)
RAW = {"kind": "away", "start_date": TODAY.isoformat(), "end_date": TODAY.isoformat()}


@pytest.mark.parametrize("existing_db", [False, True], ids=["new-db", "existing-db"])
@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"kind": "private-vacation"}, id="unknown-kind"),
        pytest.param({"kind": b"away"}, id="non-string-kind"),
        pytest.param({"start_date": "2026-02-30"}, id="impossible-date"),
        pytest.param({"start_date": "20260701"}, id="compact-date"),
        pytest.param({"start_date": "2026-W27-3"}, id="week-date"),
        pytest.param({"start_date": "2026-7-1"}, id="unpadded-date"),
        pytest.param({"start_date": " 2026-07-01"}, id="padded-date"),
        pytest.param({"end_date": b"2026-07-01"}, id="bytes-date"),
        pytest.param({"end_date": datetime(2026, 7, 1)}, id="datetime"),
        pytest.param({"end_date": "2026-07-01T00:00:00Z"}, id="timestamp-string"),
        pytest.param({"end_date": 1782864000}, id="integer-timestamp"),
        pytest.param({"end_date": 1782864000.0}, id="float-timestamp"),
        pytest.param({"end_date": None}, id="null-date"),
        pytest.param({"end_date": TODAY - timedelta(days=1)}, id="reversed-range"),
        pytest.param({"end_date": TODAY + timedelta(days=90)}, id="91-day-span"),
        pytest.param(
            {"start_date": TODAY + timedelta(days=366), "end_date": TODAY + timedelta(days=367)},
            id="end-too-far-ahead",
        ),
        pytest.param(
            {"start_date": TODAY - timedelta(days=367), "end_date": TODAY - timedelta(days=366)},
            id="start-too-far-back",
        ),
        pytest.param({"note": " " + "é" * 201 + " "}, id="note-too-long"),
        pytest.param({"note": b"private note"}, id="non-string-note"),
        pytest.param({"note": "private\x00note"}, id="control-character"),
        pytest.param({"note": "private note\t"}, id="trailing-tab"),
        pytest.param({"note": "private note\n"}, id="trailing-newline"),
        pytest.param({"note": "private\u200bnote"}, id="format-character"),
        pytest.param({"note": "private note\u2028"}, id="line-separator"),
        pytest.param({"note": "private note\u2029"}, id="paragraph-separator"),
        pytest.param({"note": "private\ud800note"}, id="unpaired-surrogate"),
        pytest.param({"factor": 1.0}, id="away-with-factor"),
        pytest.param({"kind": "guests", "factor": 1.0}, id="guests-with-factor"),
        pytest.param({"kind": "high_usage", "factor": True}, id="boolean-factor"),
        pytest.param({"kind": "high_usage", "factor": "1.3"}, id="string-factor"),
        pytest.param({"kind": "high_usage", "factor": float("nan")}, id="nan-factor"),
        pytest.param({"kind": "high_usage", "factor": float("inf")}, id="infinite-factor"),
        pytest.param({"kind": "low_usage", "factor": float("-inf")}, id="negative-infinity"),
        pytest.param({"kind": "low_usage", "factor": 0.09}, id="below-factor-minimum"),
        pytest.param({"kind": "high_usage", "factor": 3.01}, id="above-factor-maximum"),
        pytest.param({"kind": "high_usage", "factor": 0.99}, id="high-usage-reduces-load"),
        pytest.param({"kind": "low_usage", "factor": 1.01}, id="low-usage-increases-load"),
        pytest.param({"extra": "private value"}, id="extra-field"),
        pytest.param({"source": "private source"}, id="source-override"),
    ],
)
async def test_bad_fact_does_not_write_or_echo_input(
    tmp_path: Path, changes: dict[str, object], existing_db: bool
) -> None:
    db = tmp_path / "facts.db"
    settings = Settings(db_path=str(db))
    if existing_db:
        async with ContextStore(settings.db_path) as store:
            await store.add("guests", TODAY, TODAY)
            before = await store.list_all()

    with pytest.raises(FactInputError) as error:
        await save_fact(settings, RAW | changes, today=TODAY, source="agent")

    assert str(error.value) == "invalid household context fact"
    assert error.value.__suppress_context__
    if existing_db:
        async with ContextStore(settings.db_path) as store:
            assert await store.list_all() == before
    else:
        assert not db.exists()


@pytest.mark.parametrize("raw", [None, 5, "private", [], list(RAW.items())])
async def test_a_body_that_is_not_an_object_is_refused(tmp_path: Path, raw: object) -> None:
    db = tmp_path / "facts.db"
    with pytest.raises(FactInputError, match="^invalid household context fact$"):
        await save_fact(Settings(db_path=str(db)), raw, today=TODAY, source="ingress")
    assert not db.exists()


@pytest.mark.parametrize(
    ("start_offset", "end_offset"),
    [(0, 0), (0, 89), (-366, -366), (366, 366)],
    ids=["one-day", "90-days", "past-horizon", "future-horizon"],
)
async def test_date_limits_and_trimmed_note_are_accepted(
    tmp_path: Path, start_offset: int, end_offset: int
) -> None:
    settings = Settings(db_path=str(tmp_path / "facts.db"))
    start = TODAY + timedelta(days=start_offset)
    end = TODAY + timedelta(days=end_offset)
    note = "é" * 200
    raw = UserDict(RAW | {"start_date": start.isoformat(), "end_date": end, "note": f" {note} "})
    await save_fact(settings, raw, today=TODAY, source="caller")
    async with ContextStore(settings.db_path) as store:
        (fact,) = await store.list_all()
    assert (fact.start_date, fact.end_date) == (start, end)
    assert fact.note == note
    assert fact.source == "caller"


@pytest.mark.parametrize(
    ("kind", "fields", "expected"),
    [
        ("high_usage", {}, 1.3),
        ("low_usage", {}, 0.6),
        ("high_usage", {"factor": 1.0}, 1.0),
        ("high_usage", {"factor": 3.0}, 3.0),
        ("low_usage", {"factor": 0.1}, 0.1),
        ("low_usage", {"factor": 1.0}, 1.0),
        ("guests", {}, None),
    ],
)
async def test_factor_limits_and_defaults_are_stored(
    tmp_path: Path, kind: str, fields: dict[str, object], expected: float | None
) -> None:
    settings = Settings(db_path=str(tmp_path / "facts.db"))
    await save_fact(settings, RAW | {"kind": kind} | fields, today=TODAY, source="agent")
    async with ContextStore(settings.db_path) as store:
        (fact,) = await store.list_all()
    assert fact.kind == kind
    assert fact.note == ""
    assert fact.payload == ({} if expected is None else {"factor": expected})


async def test_insert_results_identify_exact_rows_among_other_facts(tmp_path: Path) -> None:
    settings = Settings(db_path=str(tmp_path / "facts.db"))
    later = TODAY + timedelta(days=1)
    async with ContextStore(settings.db_path) as store:
        await store.add("guests", later, later)
        removed = await store.add("away", TODAY, TODAY)
        assert await store.remove(removed)

    fact_id = await save_fact(settings, RAW | {"note": "saved"}, today=TODAY, source="caller")
    result = await tools.add_context(settings, "away", TODAY, TODAY, "tool", today=TODAY)

    async with ContextStore(settings.db_path) as store:
        saved, added, other = await store.list_all()
    assert saved.note == "saved"
    assert saved.id == fact_id == removed + 1
    assert added.note == "tool"
    assert added.id == result.id == fact_id + 1
    assert added.source == "agent"
    assert [fact["id"] for fact in result.facts] == [saved.id, added.id, other.id]
    assert (await tools.get_context(settings)).model_dump() == {"facts": result.facts}


async def test_add_context_enforces_horizon(tmp_path: Path) -> None:
    db = tmp_path / "facts.db"
    settings = Settings(db_path=str(db))
    too_late = TODAY + timedelta(days=367)
    with pytest.raises(FactInputError, match="^invalid household context fact$"):
        await tools.add_context(settings, "away", too_late, too_late, today=TODAY)
    assert not db.exists()


@pytest.mark.parametrize(
    ("kind", "individual", "expected", "report"),
    [
        ("high_usage", 2.0, 3.0, "Combined context factor clamped from ×4.00 to ×3.00"),
        ("low_usage", 0.2, 0.1, "Combined context factor clamped from ×0.04 to ×0.10"),
    ],
)
async def test_two_active_facts_clamp_the_product(
    tmp_path: Path, kind: str, individual: float, expected: float, report: str
) -> None:
    settings = Settings(db_path=str(tmp_path / "facts.db"))
    async with ContextStore(settings.db_path) as store:
        for _ in range(2):
            await store.add(kind, TODAY, TODAY, factor=individual)
        active = await store.active_on(TODAY)
    factor, lines = combined_factor(active, settings)
    assert factor == expected
    assert len(lines) == 3
    assert lines[-1] == report


async def test_one_active_legacy_fact_is_not_clamped(tmp_path: Path) -> None:
    settings = Settings(db_path=str(tmp_path / "facts.db"))
    async with ContextStore(settings.db_path) as store:
        fact_id = await store.add("high_usage", TODAY, TODAY, factor=4.0)
        active = await store.active_on(TODAY)
        inactive = await store.active_on(TODAY + timedelta(days=1))
    assert combined_factor(active, settings) == (4.0, [f"[{fact_id}] high_usage 2026-07-01 ×4.00"])
    assert combined_factor(inactive, settings) == (1.0, [])


async def test_three_active_facts_clamp_the_product(tmp_path: Path) -> None:
    settings = Settings(db_path=str(tmp_path / "facts.db"))
    async with ContextStore(settings.db_path) as store:
        for _ in range(3):
            await store.add("high_usage", TODAY, TODAY, factor=2.0)
        active = await store.active_on(TODAY)
    assert combined_factor(active, settings)[0] == 3.0


async def test_overlapping_undefined_legacy_factor_makes_no_adjustment(tmp_path: Path) -> None:
    settings = Settings(db_path=str(tmp_path / "facts.db"))
    async with ContextStore(settings.db_path) as store:
        await store.add("high_usage", TODAY, TODAY, factor=float("nan"))
        await store.add("high_usage", TODAY, TODAY, factor=2.0)
        active = await store.active_on(TODAY)
    assert combined_factor(active, settings)[0] == 1.0
