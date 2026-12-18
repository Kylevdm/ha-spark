"""Balancing evidence is continuous within a window; only completed windows persist it."""

import json
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from ha_spark.config import Settings
from ha_spark.energy import balancing
from ha_spark.energy.balancing import (
    BALANCING_INTERVAL,
    RECORD_FILE,
    BalancingRecord,
    FullChargeEvaluator,
    balancing_due,
    load_record,
    record_full,
)
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus

START = datetime(2026, 8, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


@pytest.fixture
def settings(tmp_path):
    return Settings(db_path=str(tmp_path / "ha_spark.db"))


@pytest.fixture
def record_path(tmp_path):
    return tmp_path / RECORD_FILE


def test_balancing_charge_is_off_by_default():
    assert Settings().balancing_charge_enabled is False


def test_first_run_saves_anchor(tmp_path, record_path):
    settings = Settings(db_path=str(tmp_path / "ha_spark.db"), balancing_charge_enabled=True)
    record = load_record(settings, START)

    assert record == BalancingRecord(first_seen_at=START)
    assert not balancing_due(record, START, enabled=settings.balancing_charge_enabled)
    assert json.loads(record_path.read_text(encoding="utf-8")) == {
        "first_seen_at": "2026-08-01T00:00:00Z", "last_full_at": None, "evidence": None,
    }


def test_due_on_day_seven_across_restart(settings):
    first = load_record(settings, START)
    day_seven = START + BALANCING_INTERVAL
    reloaded = load_record(settings, day_seven - MINUTE)

    assert reloaded == first
    assert not balancing_due(reloaded, day_seven - MINUTE, enabled=True)
    assert balancing_due(reloaded, day_seven, enabled=True)


def test_off_is_not_due_and_keeps_record(settings):
    record = load_record(settings, START)
    full_at = START + timedelta(days=8)
    saved = record_full(settings, record, full_at, "soc_hold")
    disabled = Settings(db_path=settings.db_path, balancing_charge_enabled=False)
    now = full_at + BALANCING_INTERVAL

    assert load_record(disabled, now) == saved
    assert saved.last_full_at == full_at
    assert not balancing_due(saved, now, enabled=disabled.balancing_charge_enabled)


def test_corrupt_json_starts_fresh(settings, record_path, caplog):
    record_path.write_text("{corrupt-private-input", encoding="utf-8")

    assert load_record(settings, START) == BalancingRecord(first_seen_at=START)
    assert BalancingRecord.model_validate_json(record_path.read_bytes()).first_seen_at == START
    assert "starting fresh" in caplog.text
    assert "corrupt-private-input" not in caplog.text


@pytest.mark.parametrize("bad_date", ["tomorrow", "2026-08-01T00:00:00", "2026-08-02T00:00:00Z"])
def test_invalid_first_seen_starts_fresh(settings, record_path, caplog, bad_date):
    record_path.write_text(json.dumps({"first_seen_at": bad_date}), encoding="utf-8")

    record = load_record(settings, START)
    assert record == BalancingRecord(first_seen_at=START)
    assert BalancingRecord.model_validate_json(record_path.read_bytes()) == record
    assert "starting fresh" in caplog.text


@pytest.mark.parametrize("bad_date", ["tomorrow", "2026-08-01T00:00:00", "2026-08-02T00:00:00Z"])
def test_invalid_last_full_keeps_first_seen(settings, record_path, caplog, bad_date):
    first_seen = START - BALANCING_INTERVAL
    record_path.write_text(json.dumps({
        "first_seen_at": first_seen.isoformat(), "last_full_at": bad_date, "evidence": "soc_hold",
    }), encoding="utf-8")

    record = load_record(settings, START)
    assert record == BalancingRecord(first_seen_at=first_seen)
    assert balancing_due(record, START, enabled=True)
    assert "ignoring it" in caplog.text


def test_record_is_frozen_and_forbids_extra_fields():
    record = BalancingRecord(first_seen_at=START)
    with pytest.raises(ValidationError, match="frozen_instance"):
        record.first_seen_at = START + MINUTE
    with pytest.raises(ValidationError, match="extra_forbidden"):
        BalancingRecord.model_validate({"first_seen_at": START, "extra": 1})


def test_record_full_saves_utc_and_restarts_due_interval(settings, record_path):
    full_at = START + BALANCING_INTERVAL
    local = timezone(timedelta(hours=1))
    record = load_record(settings, START.astimezone(local))
    saved = record_full(settings, record, full_at.astimezone(local), "soc_hold")

    assert saved.first_seen_at.tzinfo is saved.last_full_at.tzinfo is UTC
    assert json.loads(record_path.read_text(encoding="utf-8")) == {
        "first_seen_at": "2026-08-01T00:00:00Z",
        "last_full_at": "2026-08-08T00:00:00Z",
        "evidence": "soc_hold",
    }
    assert load_record(settings, full_at) == saved
    assert not balancing_due(saved, full_at, enabled=True)
    assert balancing_due(saved, full_at + BALANCING_INTERVAL, enabled=True)


def test_failed_save_keeps_old_record_and_charge_due(settings, record_path, monkeypatch, caplog):
    def fail_replace(*_):
        raise OSError("replace failed with private path")

    old = load_record(settings, START)
    monkeypatch.setattr(balancing.os, "replace", fail_replace)
    now = START + BALANCING_INTERVAL

    assert record_full(settings, old, now, "soc_hold") is old
    assert balancing_due(old, now, enabled=True)
    assert load_record(settings, now) == old
    assert list(record_path.parent.iterdir()) == [record_path]
    assert "Saving balancing charge record failed" in caplog.text
    assert "private path" not in caplog.text


def test_failed_initial_save_returns_in_memory_anchor(tmp_path, caplog):
    not_a_directory = tmp_path / "data"
    not_a_directory.touch()
    settings = Settings(db_path=str(not_a_directory / "ha_spark.db"))

    assert load_record(settings, START) == BalancingRecord(first_seen_at=START)
    assert "Saving balancing charge record failed" in caplog.text


def observe(
    evaluator, minute, *, window=True, power=True, current=True, interrupted=False,
    status=SocStatus.OK, soc=100.0, energy_reason=None,
):
    now = START + minute * MINUTE
    measurement = (
        SocMeasurement(status, now, value=soc, energy_reason=energy_reason)
        if status is not None else None
    )
    return evaluator.observe(
        now, measurement, in_balancing_window=window, battery_power_readable=power,
        charge_current_verified=current, interrupted=interrupted,
    )


def test_one_minute_short_is_not_full():
    evaluator = FullChargeEvaluator()
    for minute in range(120):
        assert observe(evaluator, minute) is None
    assert observe(evaluator, 120, window=False) is None


def test_exactly_two_hours_is_reported_only_at_window_close():
    evaluator = FullChargeEvaluator()
    for minute in range(122):
        assert observe(evaluator, minute) is None
    assert observe(evaluator, 122, window=False) == START + 120 * MINUTE
    assert observe(evaluator, 123, window=False) is None
    assert observe(evaluator, 124) is None
    assert observe(evaluator, 125, window=False) is None


def test_restart_before_window_closes_loses_full():
    evaluator = FullChargeEvaluator()
    for minute in range(121):
        assert observe(evaluator, minute) is None
    assert observe(FullChargeEvaluator(), 121, window=False) is None


def test_gap_restarts_hold():
    evaluator = FullChargeEvaluator()
    for minute in range(122):
        if minute != 60:
            assert observe(evaluator, minute) is None
    assert observe(evaluator, 122, window=False) is None


@pytest.mark.parametrize("conditions", [
    pytest.param({"current": False}, id="zero-amps"),
    pytest.param({"power": False}, id="unreadable-power"),
    pytest.param({"status": None}, id="missing-soc"),
    pytest.param({"soc": 99.0}, id="below-full"),
    pytest.param({"status": SocStatus.IMPLAUSIBLE}, id="implausible"),
    pytest.param({"status": SocStatus.STALE}, id="stale"),
    pytest.param({"window": False}, id="outside-window"),
])
def test_nonqualifying_minutes_never_count(conditions):
    evaluator = FullChargeEvaluator()
    for minute in range(121):
        assert observe(evaluator, minute, **conditions) is None
    assert observe(evaluator, 121, window=False) is None


@pytest.mark.parametrize("conditions", [
    pytest.param({"interrupted": True}, id="interrupted"),
    pytest.param({
        "status": SocStatus.IMPLAUSIBLE, "energy_reason": "More than 2 % of capacity still flowing",
    }, id="100-percent-but-still-taking-charge"),
])
def test_nonqualifying_minute_restarts_hold(conditions):
    evaluator = FullChargeEvaluator()
    for minute in range(121):
        assert observe(evaluator, minute, **(conditions if minute == 60 else {})) is None
    assert observe(evaluator, 121, window=False) is None
