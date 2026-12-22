"""Tests for the derived base-load pipeline (ADR-0001).

The pure ``derive_base_load`` is exercised here without HA mocks (per spec).
The IO helpers in the same module (``backfill_derived_load``,
``rerive_trailing_window``, ``build_component_series``) lean on the same
fake-server / monkeypatch pattern as ``tests/test_onboarding.py`` and
``tests/test_statistics.py``.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from websockets.asyncio.server import ServerConnection, serve

from ha_spark.config import Settings
from ha_spark.energy import derived_base_load
from ha_spark.energy.derived_base_load import (
    BACKFILL_NAME,
    BACKFILL_STATISTIC_ID,
    DEFAULT_BASE_LOAD_CEILING_KW,
    ComponentSeries,
    ComponentSpec,
    DeriveResult,
    RebuildError,
    backfill_derived_load,
    base_load_ceiling_kw,
    build_component_series,
    derive_base_load,
    derive_specs_from_settings,
    import_rows_for,
    last_imported_sum,
    latest_target_before,
    rebuild_derived_load,
    rerive_trailing_window,
    site_base_load_ceiling_kw,
)
from ha_spark.ha import statistics

_T0_MS = 1780304400000  # an hour boundary, epoch ms
_T0 = datetime.fromtimestamp(_T0_MS / 1000, UTC)


def _hour_series(values: list[float]) -> dict[datetime, float]:
    """Build a dict[hour_start_utc -> kWh] for an ascending list."""
    return {_T0 + timedelta(hours=i): v for i, v in enumerate(values)}


def _series(entity: str, values: list[float]) -> ComponentSeries:
    return ComponentSeries(entity_id=entity, hourly=_hour_series(values))


class _FrozenDatetime:
    """A drop-in ``datetime`` module stand-in that returns a fixed ``now``.

    Lets tests pin the rerive's window_start to a value aligned with the
    test's pre-built hourly rows without monkeypatching every call site.
    """

    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self, tz: object = None) -> datetime:
        if tz is None:
            return self._now
        return self._now.astimezone(tz)  # type: ignore[union-attr]

    def __getattr__(self, name: str) -> object:
        # Anything we don't override (timedelta, datetime class itself,
        # timezone etc.) falls through to the real module.
        return getattr(__import__("datetime").datetime, name)


# --- pure derivation ---


def test_derive_full_formula() -> None:
    """base = grid_import - grid_export + solar + battery_discharge - battery_charge - ev_charge."""
    gi = _series("sensor.grid_import", [10.0, 8.0, 12.0])
    ge = _series("sensor.grid_export", [2.0, 1.0, 0.0])
    sol = _series("sensor.solar", [5.0, 6.0, 0.0])
    bd = _series("sensor.battery_d", [1.0, 0.0, 3.0])
    bc = _series("sensor.battery_c", [4.0, 2.0, 0.0])
    ev = _series("sensor.ev", [3.0, 0.0, 1.0])

    result = derive_base_load(gi, grid_export=ge, solar_generation=sol,
                              battery_discharge=bd, battery_charge=bc, ev_charge=ev)
    # Hour 0: 10 - 2 + 5 + 1 - 4 - 3 = 7
    # Hour 1:  8 - 1 + 6 + 0 - 2 - 0 = 11
    # Hour 2: 12 - 0 + 0 + 3 - 0 - 1 = 14
    assert [round(v, 4) for _, v in result.hourly] == [7.0, 11.0, 14.0]
    assert result.negative_clamped == 0
    assert result.degradation == []


def test_derive_each_invert_behavior() -> None:
    """The pure function ignores build-time invert; it consumes canonical magnitudes."""
    gi = _series("sensor.grid_import", [10.0])
    base = derive_base_load(gi)
    assert [round(v, 4) for _, v in base.hourly] == [10.0]

    # Export inverted: invert is applied at build_component_series time, not
    # here. The pure function just plugs values into the formula.
    ge_inverted = ComponentSeries(
        entity_id="sensor.grid_export",
        hourly={_T0: 5.0},  # already inverted by build_component_series
    )
    ge_canonical = ComponentSeries(
        entity_id="sensor.grid_export",
        hourly={_T0: 5.0},
    )
    base2 = derive_base_load(gi, grid_export=ge_inverted)
    # base = 10 - 5 = 5 (invert only affects how the caller builds the series)
    assert [round(v, 4) for _, v in base2.hourly] == [5.0]

    base3 = derive_base_load(gi, grid_export=ge_canonical)
    assert [round(v, 4) for _, v in base3.hourly] == [5.0]


def test_build_component_series_applies_invert() -> None:
    """Invert flips the sign of the canonical contribution.

    Previously the helper clamped the inverted value to zero, which
    silently erased every positive source once invert was set; the
    formula's ``negative_clamped`` counter then never fired because
    there was nothing to warn about.
    """
    rows = [{"start": _T0_MS, "change": 4.0}]
    spec = ComponentSpec(entity_id="sensor.x", invert=True)
    series = build_component_series(spec, rows, "kWh")
    # invert=True flips the sign: a +4.0 raw reading becomes -4.0 (not 0).
    assert series.hourly[_T0] == -4.0

    spec_canonical = ComponentSpec(entity_id="sensor.x", invert=False)
    series_canonical = build_component_series(spec_canonical, rows, "kWh")
    assert series_canonical.hourly[_T0] == 4.0

    rows_w = [{"start": _T0_MS, "mean": 1000.0}]
    series_w = build_component_series(spec_canonical, rows_w, "W")
    assert series_w.hourly[_T0] == 1.0


def test_build_component_series_preserves_signed_readings() -> None:
    """Signed inputs (net sensors) flow through with their sign intact.

    The legacy ``hourly_kwh_from_stats`` clamps negatives to zero for the
    source-entity backfill (a negative reading there is genuinely a sensor
    error); the derived path needs the sign preserved so an explicit
    ``invert=True`` flips a signed reading into the opposite canonical
    direction. This test pins that behaviour.
    """
    rows = [
        {"start": _T0_MS, "change": -3.0},                  # net: discharging
        {"start": _T0_MS + 3600000, "change": 2.0},        # net: charging
    ]
    spec = ComponentSpec(entity_id="sensor.x", invert=False)
    series = build_component_series(spec, rows, "kWh")
    # Sign is preserved through conversion (no clamping).
    assert series.hourly[_T0] == -3.0
    assert series.hourly[_T0 + timedelta(hours=1)] == 2.0

    spec_inv = ComponentSpec(entity_id="sensor.x", invert=True)
    series_inv = build_component_series(spec_inv, rows, "kWh")
    # Invert flips every reading's sign — useful when reusing a net
    # sensor as the "discharge" component.
    assert series_inv.hourly[_T0] == 3.0
    assert series_inv.hourly[_T0 + timedelta(hours=1)] == -2.0


def test_inverted_contribution_is_not_erased_in_formula() -> None:
    """An inverted component reaches the formula as a real signed value.

    Regression for the clamp-before-invert bug: a positive source with
    ``invert=True`` must reach the formula as a non-zero contribution
    (otherwise the operator's intent is silently lost).
    """
    rows = [{"start": _T0_MS, "change": 4.0}]
    inverted = build_component_series(
        ComponentSpec(entity_id="sensor.ev_charge", invert=True), rows, "kWh"
    )
    # -4.0 — not zero.
    assert inverted.hourly[_T0] == -4.0

    gi = _series("sensor.grid_import", [10.0])
    # Use the inverted sensor as ev_charge (subtractive component):
    # base = 10 - (-4) = 14. The contribution is preserved.
    result = derive_base_load(gi, ev_charge=inverted)
    assert [round(v, 4) for _, v in result.hourly] == [14.0]


def test_derive_with_omitted_components_reports_degradation() -> None:
    """An omitted component contributes zero and the report names it."""
    gi = _series("sensor.grid_import", [1.0, 2.0])
    result = derive_base_load(gi)
    assert [round(v, 4) for _, v in result.hourly] == [1.0, 2.0]
    assert len(result.degradation) == 5
    for name in ("grid_export", "solar_generation", "battery_discharge",
                 "battery_charge", "ev_charge"):
        assert any(name in note for note in result.degradation)


def test_derive_reports_coverage_for_every_component() -> None:
    """Coverage covers *every* component, not just grid_import and omissions.

    A configured component with data must report its real
    ``(earliest, latest)`` range; an omitted or empty component reports
    ``(None, None)``. The coverage map drives the operator-visible
    per-component summary so it must always be complete.
    """
    gi = _series("sensor.grid_import", [1.0, 2.0, 3.0])
    sol = _series("sensor.solar", [0.5, 0.6, 0.7])
    empty_bd = ComponentSeries(entity_id="sensor.battery_d", hourly={})
    result = derive_base_load(gi, solar_generation=sol, battery_discharge=empty_bd)

    # Every component is in the coverage map.
    assert set(result.coverage) == {
        "grid_import", "grid_export", "solar_generation",
        "battery_discharge", "battery_charge", "ev_charge",
    }
    # Configured with data: real range.
    assert result.coverage["grid_import"] == (_T0, _T0 + timedelta(hours=2))
    assert result.coverage["solar_generation"] == (_T0, _T0 + timedelta(hours=2))
    # Configured but empty: (None, None) — still in the map.
    assert result.coverage["battery_discharge"] == (None, None)
    # Omitted: (None, None).
    assert result.coverage["grid_export"] == (None, None)
    assert result.coverage["battery_charge"] == (None, None)
    assert result.coverage["ev_charge"] == (None, None)


def test_derive_coverage_for_fully_configured_components() -> None:
    """Every component configured: coverage reports a real range for each."""
    gi = _series("sensor.grid_import", [5.0, 6.0])
    ge = _series("sensor.grid_export", [1.0, 2.0])
    sol = _series("sensor.solar", [0.5, 0.7])
    bd = _series("sensor.battery_d", [1.0, 0.0])
    bc = _series("sensor.battery_c", [2.0, 1.0])
    ev = _series("sensor.ev", [1.5, 0.5])
    result = derive_base_load(
        gi, grid_export=ge, solar_generation=sol,
        battery_discharge=bd, battery_charge=bc, ev_charge=ev,
    )
    # Every component is present with a real range (no omissions).
    for name in (
        "grid_import", "grid_export", "solar_generation",
        "battery_discharge", "battery_charge", "ev_charge",
    ):
        assert result.coverage[name] == (_T0, _T0 + timedelta(hours=1))
    assert result.degradation == []


def test_derive_optional_missing_hour_treated_as_zero() -> None:
    """Hours present in grid_import but missing from optional components contribute zero."""
    gi = _series("sensor.grid_import", [3.0, 2.0, 4.0])
    sol = ComponentSeries(
        entity_id="sensor.solar",
        hourly={_T0: 1.0, _T0 + timedelta(hours=2): 2.0},  # missing hour 1
    )
    result = derive_base_load(gi, solar_generation=sol)
    # Hour 0: 3 + 1 = 4; Hour 1: 2 + 0 = 2 (sol missing); Hour 2: 4 + 2 = 6
    assert [round(v, 4) for _, v in result.hourly] == [4.0, 2.0, 6.0]
    assert result.negative_clamped == 0


def test_derive_negative_clamped_and_counted() -> None:
    """Negative per-hour base is clamped to zero and counted for reporting."""
    gi = _series("sensor.grid_import", [5.0, 10.0, 1.0])
    ge = _series("sensor.grid_export", [10.0, 1.0, 0.0])
    result = derive_base_load(gi, grid_export=ge)
    # Hour 0: 5 - 10 = -5 -> clamped to 0; Hour 1: 10 - 1 = 9; Hour 2: 1 - 0 = 1
    assert [round(v, 4) for _, v in result.hourly] == [0.0, 9.0, 1.0]
    assert result.negative_clamped == 1


def test_derive_requires_grid_import_with_rows() -> None:
    with pytest.raises(ValueError, match="Grid import component"):
        derive_base_load(ComponentSeries(entity_id="sensor.x", hourly={}))


def test_derive_skipped_hour_preserves_prior_cumulative_via_to_import() -> None:
    """Skip-without-grid-import semantics: prior cumulative sum is preserved.

    The pure function only sees grid-import hours; the cumulative ``sum``
    column is built by :func:`import_rows_for` (``to_import_stats``), which
    is time-ordered and never re-anchored. A gap in grid import therefore
    leaves the prior cumulative sum untouched in the consumer — the gap
    shows up as missing rows in the recorder, not as a downward step.
    """
    gi = _series("sensor.grid_import", [1.0, 2.0, 3.0])
    result = derive_base_load(gi)
    rows = import_rows_for(result.hourly)
    # Hourly is contiguous (grid_import drives it); cumulative sums grow.
    assert [r["sum"] for r in rows] == [1.0, 3.0, 6.0]
    # Re-deriving the same input must yield identical rows.
    again = derive_base_load(gi)
    assert import_rows_for(again.hourly) == rows


def test_import_rows_for_continues_cumulative_sum_from_anchor() -> None:
    """Rolling rerive anchor: start_sum extends the cumulative column."""
    hourly = [
        (_T0, 1.0),
        (_T0 + timedelta(hours=1), 2.0),
    ]
    rows = import_rows_for(hourly, start_sum=10.0)
    # Cumulative sums: 10 + 1 = 11, 10 + 1 + 2 = 13.
    assert [r["sum"] for r in rows] == [11.0, 13.0]


def test_import_rows_for_preserves_precise_anchor_on_leading_carry() -> None:
    assert import_rows_for([(_T0, 0.0)], start_sum=100.12345)[0]["sum"] == 100.12345


def test_last_imported_sum_picks_max_start() -> None:
    rows = [
        {"start": _T0_MS, "sum": 1.0},
        {"start": _T0_MS + 3600000, "sum": 5.0},
        {"start": _T0_MS + 7200000, "sum": 3.0},
    ]
    anchor = last_imported_sum(rows)
    assert anchor == (
        datetime.fromtimestamp((_T0_MS + 7200000) / 1000, UTC),
        3.0,
    )


def test_last_imported_sum_returns_none_for_empty_or_partial() -> None:
    assert last_imported_sum([]) is None
    assert last_imported_sum([{"start": _T0_MS, "sum": None}]) is None
    assert last_imported_sum([{"start": None, "sum": 1.0}]) is None


def test_latest_target_before_filters_out_rows_at_or_after_cutoff() -> None:
    """The rerive anchor must be strictly *before* the recompute window."""
    rows = [
        {"start": _T0_MS - 7200000, "sum": 80.0},  # before
        {"start": _T0_MS - 3600000, "sum": 90.0},  # before (latest)
        {"start": _T0_MS, "sum": 100.0},  # at cutoff: excluded
        {"start": _T0_MS + 3600000, "sum": 110.0},  # after: excluded
    ]
    anchor = latest_target_before(rows, datetime.fromtimestamp(_T0_MS / 1000, UTC))
    assert anchor == (
        datetime.fromtimestamp((_T0_MS - 3600000) / 1000, UTC),
        90.0,
    )


def test_latest_target_before_returns_none_when_no_row_before() -> None:
    """Rows in the window cannot anchor a rerive."""
    rows = [
        {"start": _T0_MS, "sum": 100.0},
        {"start": _T0_MS + 3600000, "sum": 110.0},
    ]
    assert latest_target_before(
        rows, datetime.fromtimestamp(_T0_MS / 1000, UTC)
    ) is None
    # Empty / partial rows still return None.
    assert latest_target_before([], _T0) is None
    assert latest_target_before(
        [{"start": _T0_MS, "sum": None}], _T0,
    ) is None


def test_derive_specs_from_settings_is_shared_helper() -> None:
    """The shared spec mapper behaves the same as the prior per-caller copies."""
    settings = Settings(
        ha_url="http://ha.test", ha_token="t",
        derive_grid_import_entity="sensor.gi",
        derive_solar_generation_entity="sensor.sol",
        derive_invert_battery_charge=True,
    )
    specs = derive_specs_from_settings(settings)
    # Required component is always present (even with a blank entity id).
    assert "grid_import" in specs
    assert specs["grid_import"].entity_id == "sensor.gi"
    assert "grid_export" not in specs  # blanked optionals are absent.
    assert specs["solar_generation"].entity_id == "sensor.sol"
    assert specs["solar_generation"].invert is False
    # Invert flag flows through when the component is configured.
    settings_inv = Settings(
        ha_url="http://ha.test", ha_token="t",
        derive_grid_import_entity="sensor.gi",
        derive_battery_charge_entity="sensor.bc",
        derive_invert_battery_charge=True,
    )
    specs_inv = derive_specs_from_settings(settings_inv)
    assert specs_inv["battery_charge"].invert is True
    assert specs_inv["battery_charge"].entity_id == "sensor.bc"


# --- IO integration (monkeypatch + fake HA) ---


def _settings() -> Settings:
    return Settings(ha_url="http://ha.test", ha_token="t")


def _hourly_ms(start: datetime, *, hours: int) -> list[dict[str, Any]]:
    """Hourly rows with a constant ``change`` of 1.0 starting at ``start``."""
    return [
        {"start": int((start + timedelta(hours=h)).timestamp() * 1000), "change": 1.0}
        for h in range(hours)
    ]


class Recorder:
    def __init__(self):
        self.commands = []
        self.components = {
            "sensor.grid": _hourly_ms(_T0, hours=2),
            "sensor.pv": _hourly_ms(_T0 + timedelta(hours=1), hours=1),
        }
        self.target = {"2000-01-01T00:00:00+00:00": {"sum": 500, "state": 2}}
        self.unit = "kWh"
        self.fail = None
        self.late = False  # the failed command still takes effect, as a lost reply would
        self.pause = None
        self.paused = asyncio.Event()
        self.resume = asyncio.Event()

    @property
    def ops(self):
        return [cmd["type"] for cmd in self.commands]

    async def command(self, url, token, payload, _timeout):
        self.commands.append(payload)
        op = payload["type"]
        if op == self.fail:
            if self.late and op == "recorder/clear_statistics":
                self.target.clear()
            raise TimeoutError("http://user:secret@ha.test")
        if op == self.pause:
            self.paused.set()
            await self.resume.wait()
        if op == "recorder/list_statistic_ids":
            return [{"statistic_id": key, "unit_of_measurement": self.unit}
                    for key in self.components]
        if op == "recorder/statistics_during_period":
            key, = payload["statistic_ids"]
            if key == BACKFILL_STATISTIC_ID:
                return {key: [{**row, "start": datetime.fromisoformat(t).timestamp() * 1000}
                              for t, row in self.target.items()]}
            return {key: self.components[key]}
        if op == "recorder/clear_statistics":
            self.target.clear()
        if op == "recorder/import_statistics":
            self.target.update({r["start"]: r for r in payload["stats"]})


@pytest.fixture
def recorder(monkeypatch):
    fake = Recorder()
    monkeypatch.setattr(statistics, "_command", fake.command)
    return fake


def rebuild_settings():
    return _settings().model_copy(update={
        "derive_grid_import_entity": "sensor.grid", "derive_solar_generation_entity": "sensor.pv",
    })


async def test_rebuild_only_replaces_house_load(recorder):
    with pytest.raises(ValueError, match=BACKFILL_STATISTIC_ID):
        await rebuild_derived_load(rebuild_settings(), statistic_id="sensor.grid")
    assert recorder.commands == []
    reads = ["recorder/list_statistic_ids", "recorder/statistics_during_period"] * 2
    for run in (1, 2):
        result = await rebuild_derived_load(rebuild_settings())
        assert result.rows_imported == 2
        assert recorder.ops == (reads + ["recorder/clear_statistics",
                                         "recorder/import_statistics"]) * run
        assert recorder.commands[1]["start_time"] == "1970-01-01T00:00:00+00:00"
        assert recorder.commands[-2]["statistic_ids"] == [BACKFILL_STATISTIC_ID]
        assert recorder.commands[-1]["metadata"]["statistic_id"] == BACKFILL_STATISTIC_ID
        starts = [_T0.isoformat(), (_T0 + timedelta(hours=1)).isoformat()]
        assert recorder.target == {
            starts[0]: {"start": starts[0], "sum": 1, "state": 1},
            starts[1]: {"start": starts[1], "sum": 3, "state": 2},
        }
    assert [op for op in recorder.ops if op == "call_service"] == []


@pytest.mark.parametrize("problem", [
    "missing", "empty", "nonfinite", "timeout", "grid", "derive", "unit", "stopped", "after",
])
async def test_rebuild_preflight_never_clears(recorder, monkeypatch, problem):
    if problem == "missing":
        del recorder.components["sensor.pv"]
    elif problem == "empty":
        recorder.components["sensor.pv"] = []
    elif problem == "nonfinite":
        recorder.components["sensor.pv"][0]["change"] = float("nan")
    elif problem == "timeout":
        recorder.fail = "recorder/statistics_during_period"
    elif problem == "unit":
        recorder.unit = "V"
    elif problem == "grid":
        recorder.components["sensor.grid"] = []
    elif problem == "stopped":
        recorder.components["sensor.grid"] = _hourly_ms(_T0, hours=51)
    elif problem == "after":
        recorder.components["sensor.pv"] = _hourly_ms(_T0 + timedelta(hours=2), hours=1)
    else:
        monkeypatch.setattr(derived_base_load, "derive_base_load",
                            lambda *a, **kw: DeriveResult([]))
    with pytest.raises(RebuildError, match="Nothing cleared") as error:
        await rebuild_derived_load(rebuild_settings())
    assert "secret" not in str(error.value)
    assert recorder.ops
    assert set(recorder.ops) <= {"recorder/list_statistic_ids", "recorder/statistics_during_period"}


async def test_rebuild_refuses_its_own_target_as_input(recorder):
    settings = rebuild_settings().model_copy(update={
        "derive_solar_generation_entity": BACKFILL_STATISTIC_ID,
    })
    with pytest.raises(RebuildError, match="Nothing cleared.*own components"):
        await rebuild_derived_load(settings)
    assert recorder.commands == []


async def test_rebuild_allows_a_short_lag_and_reports_gaps(recorder):
    recorder.components["sensor.grid"] = _hourly_ms(_T0, hours=50)  # sensor.pv ends 48 h earlier
    result = await rebuild_derived_load(rebuild_settings())
    assert result.rows_imported == 50
    assert any("'solar_generation' has no row for 48 hour(s)" in n for n in result.degradation)


@pytest.mark.parametrize("late", [True, False])
@pytest.mark.parametrize("fail", ["recorder/clear_statistics", "recorder/import_statistics"])
async def test_rebuild_write_failure_no_retry(recorder, fail, late):
    recorder.fail, recorder.late = fail, late
    with pytest.raises(RebuildError, match="not confirmed.*same command") as error:
        await rebuild_derived_load(rebuild_settings())
    assert "secret" not in str(error.value)
    assert recorder.ops.count("recorder/clear_statistics") == 1
    assert recorder.ops.count("recorder/import_statistics") == 1
    if fail == "recorder/clear_statistics":
        # The rows land whether or not the unconfirmed clear ran.
        assert {"2000-01-01T00:00:00+00:00"} - set(recorder.target) == (
            {"2000-01-01T00:00:00+00:00"} if late else set())
        assert recorder.target[_T0.isoformat()]["sum"] == 1


async def test_rebuild_excludes_rolling_plan_and_second_rebuild(recorder, caplog):
    from ha_spark.energy.scheduler import _run_derived_rerive

    settings = rebuild_settings()
    recorder.pause = "recorder/import_statistics"
    rebuild = asyncio.create_task(rebuild_derived_load(settings))
    await asyncio.wait_for(recorder.paused.wait(), 2)
    before = recorder.ops
    assert not recorder.target
    with caplog.at_level("INFO"):
        await asyncio.wait_for(_run_derived_rerive(settings), 1)
    assert "next plan run" in caplog.text
    with pytest.raises(RebuildError, match="already running"):
        await asyncio.wait_for(rebuild_derived_load(settings), 1)
    assert recorder.ops == before
    recorder.resume.set()
    await rebuild
    assert len(recorder.target) == 2


async def test_rebuild_waits_for_rolling_writer(recorder):
    settings = rebuild_settings()
    recorder.pause = "recorder/statistics_during_period"
    recorder.components["sensor.grid"] = _hourly_ms(
        datetime.now(UTC).replace(minute=0, second=0, microsecond=0), hours=1,
    )
    recorder.components["sensor.pv"] = recorder.components["sensor.grid"]
    rolling = asyncio.create_task(rerive_trailing_window(
        settings, derive_specs_from_settings(settings), statistic_id=BACKFILL_STATISTIC_ID,
        statistic_name=BACKFILL_NAME,
    ))
    await asyncio.wait_for(recorder.paused.wait(), 2)
    rebuild = asyncio.create_task(rebuild_derived_load(settings))
    await asyncio.sleep(0)
    assert recorder.ops == ["recorder/statistics_during_period"]
    recorder.resume.set()
    await asyncio.gather(rolling, rebuild)
    assert recorder.ops.index("recorder/import_statistics") < recorder.ops.index(
        "recorder/clear_statistics"
    )


async def test_backfill_derived_load_imports_cumulative_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def fake_list(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [
            {"statistic_id": "sensor.grid_import",
             "statistics_unit_of_measurement": "kWh"},
            {"statistic_id": "sensor.grid_export",
             "statistics_unit_of_measurement": "kWh"},
            {"statistic_id": "sensor.solar",
             "statistics_unit_of_measurement": "kWh"},
            {"statistic_id": "sensor.battery_charge",
             "statistics_unit_of_measurement": "kWh"},
        ]

    hourly_by_stat: dict[str, list[dict[str, Any]]] = {
        "sensor.battery_charge": [],
        "sensor.grid_import": _hourly_ms(_T0, hours=3),
        "sensor.grid_export": [
            {"start": int((_T0 + timedelta(hours=h)).timestamp() * 1000), "change": 0.5}
            for h in range(3)
        ],
        "sensor.solar": [
            {"start": int((_T0 + timedelta(hours=h)).timestamp() * 1000), "change": 0.25}
            for h in range(3)
        ],
    }

    async def fake_stats(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return hourly_by_stat[kwargs.get("statistic_id") or args[2]]  # type: ignore[index]

    async def fake_import(*args: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(derived_base_load, "list_statistic_ids", fake_list)
    monkeypatch.setattr(derived_base_load, "statistics_during_period", fake_stats)
    monkeypatch.setattr(derived_base_load, "import_statistics", fake_import)

    specs = {
        "grid_import": ComponentSpec(entity_id="sensor.grid_import"),
        "grid_export": ComponentSpec(entity_id="sensor.grid_export"),
        "solar_generation": ComponentSpec(entity_id="sensor.solar"),
        "battery_charge": ComponentSpec(entity_id="sensor.battery_charge"),
    }
    result = await backfill_derived_load(
        _settings(),
        specs,
        statistic_id=BACKFILL_STATISTIC_ID,
        statistic_name=BACKFILL_NAME,
        start=_T0,
    )
    assert result.rows_imported == 3
    # base = 1 - 0.5 + 0.25 = 0.75 each hour -> cumulative sums 0.75, 1.5, 2.25
    assert captured["statistic_id"] == BACKFILL_STATISTIC_ID
    assert captured["stats"] == [
        {"start": (_T0).isoformat(), "state": 0.75, "sum": 0.75},
        {"start": (_T0 + timedelta(hours=1)).isoformat(), "state": 0.75, "sum": 1.5},
        {"start": (_T0 + timedelta(hours=2)).isoformat(), "state": 0.75, "sum": 2.25},
    ]
    assert any("grid_export" in n for n in result.degradation)
    assert any("solar_generation" in n for n in result.degradation)
    assert any("battery_charge" in n and "no long-term statistics" in n
               and "treated as zero" in n for n in result.degradation)
    # Configured components with data have a real range; others don't.
    assert set(result.coverage) == {
        "grid_import", "grid_export", "solar_generation",
        "battery_discharge", "battery_charge", "ev_charge",
    }
    assert result.coverage["grid_import"] == (_T0, _T0 + timedelta(hours=2))
    assert result.coverage["grid_export"] == (_T0, _T0 + timedelta(hours=2))
    assert result.coverage["solar_generation"] == (_T0, _T0 + timedelta(hours=2))
    assert result.coverage["battery_discharge"] == (None, None)
    assert result.coverage["battery_charge"] == (None, None)
    assert result.coverage["ev_charge"] == (None, None)


async def test_backfill_derived_load_requires_grid_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_list(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(derived_base_load, "list_statistic_ids", fake_list)

    with pytest.raises(ValueError, match="Grid import component"):
        await backfill_derived_load(
            _settings(),
            {"grid_import": ComponentSpec(entity_id="")},
            statistic_id=BACKFILL_STATISTIC_ID,
            statistic_name=BACKFILL_NAME,
            start=_T0,
        )


async def test_backfill_derived_load_errors_on_unsupported_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unsupported unit on a configured component refuses the whole derive.

    The unit is a fact about the data, not a component to silently count as
    zero: the CLI backfill raises with the reason instead of importing a
    materially wrong history.
    """
    async def fake_list(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [
            {"statistic_id": "sensor.grid_import",
             "statistics_unit_of_measurement": "°C"},
        ]

    async def fake_stats(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(derived_base_load, "list_statistic_ids", fake_list)
    monkeypatch.setattr(derived_base_load, "statistics_during_period", fake_stats)

    specs = {
        "grid_import": ComponentSpec(entity_id="sensor.grid_import"),
        "grid_export": ComponentSpec(entity_id="sensor.grid_export"),
    }
    with pytest.raises(ValueError, match="Unsupported unit"):
        await backfill_derived_load(
            _settings(),
            specs,
            statistic_id=BACKFILL_STATISTIC_ID,
            statistic_name=BACKFILL_NAME,
            start=_T0,
        )


async def test_backfill_derived_load_errors_on_unsupported_optional_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bad unit on a non-grid component also stops the derive (#955)."""
    async def fake_list(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [
            {"statistic_id": "sensor.grid_import",
             "statistics_unit_of_measurement": "kWh"},
            {"statistic_id": "sensor.solar",
             "statistics_unit_of_measurement": "bar"},
        ]

    async def fake_stats(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        statistic_id = kwargs.get("statistic_id") or args[2]
        if statistic_id == "sensor.grid_import":
            return _hourly_ms(_T0, hours=1)
        return []

    imported: list[dict[str, Any]] = []

    async def fake_import(*args: Any, **kwargs: Any) -> None:
        imported.append(kwargs)

    monkeypatch.setattr(derived_base_load, "list_statistic_ids", fake_list)
    monkeypatch.setattr(derived_base_load, "statistics_during_period", fake_stats)
    monkeypatch.setattr(derived_base_load, "import_statistics", fake_import)

    specs = {
        "grid_import": ComponentSpec(entity_id="sensor.grid_import"),
        "solar_generation": ComponentSpec(entity_id="sensor.solar"),
    }
    with pytest.raises(ValueError, match="Unsupported unit.*sensor.solar"):
        await backfill_derived_load(
            _settings(),
            specs,
            statistic_id=BACKFILL_STATISTIC_ID,
            statistic_name=BACKFILL_NAME,
            start=_T0,
        )
    assert imported == []


async def test_backfill_derived_load_no_rows_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_list(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"statistic_id": "sensor.grid_import",
                 "statistics_unit_of_measurement": "kWh"}]

    async def fake_stats(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(derived_base_load, "list_statistic_ids", fake_list)
    monkeypatch.setattr(derived_base_load, "statistics_during_period", fake_stats)
    monkeypatch.setattr(derived_base_load, "import_statistics",
                        lambda *a, **kw: None)

    specs = {"grid_import": ComponentSpec(entity_id="sensor.grid_import")}
    with pytest.raises(ValueError, match="no hourly rows"):
        await backfill_derived_load(
            _settings(),
            specs,
            statistic_id=BACKFILL_STATISTIC_ID,
            statistic_name=BACKFILL_NAME,
            start=_T0,
        )


async def test_rerive_trailing_window_recomputes_full_window_and_upserts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rolling rerive recomputes *every* hour in the trailing window.

    Late-arriving component rows must overwrite existing target rows in
    the window so the consumer never trains on stale base load. The span
    starts at the first whole hour of the window — here ``_T0 - 1h``, which
    has no grid-import row, so it is carried (change 0, anchor sum kept)
    rather than left stale. The cumulative ``sum`` anchors on the latest
    target row strictly *before* the span; every hour in the span is
    recomputed or carried and upserted (recorder upserts by start).
    """
    captured: dict[str, Any] = {}

    # Pin ``now`` so window_start = _T0 - 1h (a fixed-relative offset the
    # test data aligns with).
    fake_now = _T0 + timedelta(hours=2)
    monkeypatch.setattr(derived_base_load, "datetime", _FrozenDatetime(fake_now))

    async def fake_list(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [
            {"statistic_id": "sensor.grid_import",
             "statistics_unit_of_measurement": "kWh"},
        ]

    # Prior target rows (anchor + already-present window rows): the row at
    # hour -2 is the anchor (strictly before span start = _T0 - 1h); the
    # rows at hours -1 and 0 are inside the window and must be
    # *replaced*, not preserved.
    async def fake_stats(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        statistic_id = kwargs.get("statistic_id") or args[2]
        if statistic_id == BACKFILL_STATISTIC_ID:
            return [
                {"start": _T0_MS - 7200000, "sum": 100.0},  # anchor (hour -2)
                {"start": _T0_MS - 3600000, "sum": 102.0},  # inside window: replaced
                {"start": _T0_MS, "sum": 105.0},  # inside window: replaced
            ]
        # Component data covers the window (hours 0..2); hour -1 has no row.
        return [
            {"start": _T0_MS, "change": 2.0},
            {"start": _T0_MS + 3600000, "change": 3.0},
            {"start": _T0_MS + 7200000, "change": 5.0},
        ]

    async def fake_import(*args: Any, **kwargs: Any) -> None:
        captured["stats"] = kwargs["stats"]

    monkeypatch.setattr(derived_base_load, "list_statistic_ids", fake_list)
    monkeypatch.setattr(derived_base_load, "statistics_during_period", fake_stats)
    monkeypatch.setattr(derived_base_load, "import_statistics", fake_import)

    specs = {"grid_import": ComponentSpec(entity_id="sensor.grid_import")}
    result = await rerive_trailing_window(
        _settings(),
        specs,
        statistic_id=BACKFILL_STATISTIC_ID,
        statistic_name=BACKFILL_NAME,
        window_hours=3,
    )
    assert result is not None
    # Four window hours are written: the missing hour -1 is carried
    # (state 0, sum unchanged at the anchor's 100), then hours 0..2 are
    # recomputed so the running total never drops: 100+2=102, 105, 110.
    assert captured["stats"] == [
        {
            "start": (_T0 - timedelta(hours=1)).isoformat(),
            "state": 0.0,
            "sum": 100.0,
        },
        {
            "start": (_T0).isoformat(),
            "state": 2.0,
            "sum": 102.0,
        },
        {
            "start": (_T0 + timedelta(hours=1)).isoformat(),
            "state": 3.0,
            "sum": 105.0,
        },
        {
            "start": (_T0 + timedelta(hours=2)).isoformat(),
            "state": 5.0,
            "sum": 110.0,
        },
    ]
    assert result.rows_imported == 4


@pytest.mark.parametrize("target_reply", [{}, None, [], {"sensor.other": []}])
async def test_rerive_starts_from_zero_only_for_a_valid_empty_target_reply(
    monkeypatch: pytest.MonkeyPatch, target_reply: object,
) -> None:
    imported: list[list[dict[str, Any]]] = []
    monkeypatch.setattr(derived_base_load, "datetime", _FrozenDatetime(_T0 + timedelta(hours=1)))

    async def fake_command(
        url: str, token: str, payload: dict[str, Any], _timeout: float,
    ) -> object:
        match payload["type"]:
            case "recorder/list_statistic_ids":
                return [{"statistic_id": "sensor.grid_import",
                         "statistics_unit_of_measurement": "kWh"}]
            case "recorder/statistics_during_period":
                statistic_id, = payload["statistic_ids"]
                if statistic_id == BACKFILL_STATISTIC_ID:
                    return {} if "end_time" in payload else target_reply
                assert statistic_id == "sensor.grid_import"
                return {statistic_id: [
                    {"start": _T0_MS, "change": 1.5},
                    {"start": _T0_MS + 3600000, "change": 2.5},
                ]}
            case _:
                pytest.fail(f"Unexpected command: {payload['type']}")

    async def fake_import(*args: Any, **kwargs: Any) -> None:
        imported.append(kwargs["stats"])

    monkeypatch.setattr(statistics, "_command", fake_command)
    monkeypatch.setattr(derived_base_load, "import_statistics", fake_import)

    async def rerive() -> derived_base_load.DerivedBackfillResult | None:
        return await rerive_trailing_window(
            _settings(),
            {"grid_import": ComponentSpec(entity_id="sensor.grid_import")},
            statistic_id=BACKFILL_STATISTIC_ID,
            statistic_name=BACKFILL_NAME,
            window_hours=3,
        )

    if target_reply != {}:
        with pytest.raises(RuntimeError, match="returned a malformed result"):
            await rerive()
        assert imported == []
        return

    result = await rerive()
    assert result is not None
    rows, = imported
    # The target has no rows at all (a fresh install), so starting the
    # cumulative sum at 0 is right. The span still starts at the first
    # whole hour of the window: the two hours without grid-import rows are
    # carried as zero-change rows, then 0 + 1.5 = 1.5, 1.5 + 2.5 = 4.0.
    assert rows == [
        {
            "start": (_T0 - timedelta(hours=2)).isoformat(),
            "state": 0.0,
            "sum": 0.0,
        },
        {
            "start": (_T0 - timedelta(hours=1)).isoformat(),
            "state": 0.0,
            "sum": 0.0,
        },
        {
            "start": (_T0).isoformat(),
            "state": 1.5,
            "sum": 1.5,
        },
        {
            "start": (_T0 + timedelta(hours=1)).isoformat(),
            "state": 2.5,
            "sum": 4.0,
        },
    ]
    assert result.rows_imported == 4


async def test_rerive_trailing_window_returns_none_without_grid_import() -> None:
    specs = {"grid_import": ComponentSpec(entity_id="")}
    assert await rerive_trailing_window(
        _settings(),
        specs,
        statistic_id=BACKFILL_STATISTIC_ID,
        statistic_name=BACKFILL_NAME,
    ) is None


async def test_rerive_trailing_window_failure_does_not_propagate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom_list(*a: Any, **kw: Any) -> list[dict[str, Any]]:
        raise RuntimeError("ws down")

    async def boom_stats(*a: Any, **kw: Any) -> list[dict[str, Any]]:
        raise RuntimeError("ws down")

    monkeypatch.setattr(derived_base_load, "list_statistic_ids", boom_list)
    monkeypatch.setattr(derived_base_load, "statistics_during_period", boom_stats)
    specs = {"grid_import": ComponentSpec(entity_id="sensor.grid_import")}
    # The scheduler catches this — but the helper itself raises so the
    # scheduler can log it. Confirm the bare helper propagates.
    with pytest.raises(RuntimeError, match="ws down"):
        await rerive_trailing_window(
            _settings(),
            specs,
            statistic_id=BACKFILL_STATISTIC_ID,
            statistic_name=BACKFILL_NAME,
        )


async def test_rolling_refresh_logs_command_and_code_without_ha_error_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from ha_spark.energy.scheduler import _run_derived_rerive

    canary = "CANARY_RAW_HA_RECORDER_TEXT"
    seen: list[dict[str, Any]] = []

    async def handler(ws: ServerConnection) -> None:
        await ws.send(json.dumps({"type": "auth_required"}))
        await ws.recv()
        await ws.send(json.dumps({"type": "auth_ok", "ha_version": "2026.5.4"}))
        request = json.loads(await ws.recv())
        seen.append(request)
        await ws.send(json.dumps({
            "id": request["id"],
            "type": "result",
            "success": False,
            "error": {"code": "invalid_format", "message": canary},
        }))

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        settings = Settings(
            ha_url=f"http://127.0.0.1:{port}",
            ha_token="tok",
            derive_grid_import_entity="sensor.grid",
        )
        with caplog.at_level("ERROR"):
            assert await asyncio.wait_for(_run_derived_rerive(settings), 2) is None
    assert seen  # the failure came from the recorder reply, not a local setup error
    assert "recorder/statistics_during_period" in caplog.text
    assert "code=invalid_format" in caplog.text
    assert canary not in caplog.text


# --- DeriveResult shape (helps catch accidental field renames) ---


def test_derive_result_fields_are_stable() -> None:
    gi = _series("sensor.grid_import", [1.0])
    result = derive_base_load(gi)
    assert isinstance(result, DeriveResult)
    assert set(vars(result)) == {
        "hourly", "degradation", "negative_clamped", "skipped_hours",
        "implausible_hours", "coverage",
    }


# --- implausible base-load ceiling (#955) ---


def test_derive_carries_hour_over_default_ceiling() -> None:
    """An hour above the site ceiling is carried, never clamped to the ceiling."""
    gi = _series("sensor.grid_import", [4.0, 27794.0, 3.0])
    result = derive_base_load(gi)
    # Hour 1 is an implausible base-load hour: change 0, counted, named.
    assert [round(v, 4) for _, v in result.hourly] == [4.0, 0.0, 3.0]
    assert result.implausible_hours == 1
    assert any(
        "implausible base-load hour" in note and "24" in note
        for note in result.degradation
    )


def test_derive_hour_exactly_at_ceiling_is_valid() -> None:
    """Only an hour *above* the ceiling is carried; exactly at it is real use."""
    gi = _series("sensor.grid_import", [DEFAULT_BASE_LOAD_CEILING_KW])
    result = derive_base_load(gi)
    assert [round(v, 4) for _, v in result.hourly] == [24.0]
    assert result.implausible_hours == 0


def test_derive_accepts_a_decimal_balance_exactly_at_the_ceiling() -> None:
    result = derive_base_load(
        _series("sensor.import", [25.6891]),
        grid_export=_series("sensor.export", [3.1972]),
        solar_generation=_series("sensor.solar", [0.3715]),
        battery_discharge=_series("sensor.discharge", [2.5546]),
        battery_charge=_series("sensor.charge", [1.418]),
    )
    assert result.hourly == [(_T0, 24.0)]
    assert result.implausible_hours == 0


def test_derive_carries_an_hour_just_over_the_ceiling() -> None:
    """The float tolerance is tiny: 1 Wh over the ceiling is still carried."""
    result = derive_base_load(
        _series("sensor.grid_import", [DEFAULT_BASE_LOAD_CEILING_KW + 0.001])
    )
    assert result.hourly == [(_T0, 0.0)]
    assert result.implausible_hours == 1


def test_derive_half_hour_slot_over_half_the_ceiling() -> None:
    """The ceiling is kW: a half-hour slot may hold at most half as much."""
    slot = _T0.replace(minute=30)  # a half-hour boundary
    gi = ComponentSeries(entity_id="sensor.grid_import", hourly={slot: 12.5})
    over = derive_base_load(gi, interval_hours=0.5)
    assert [round(v, 4) for _, v in over.hourly] == [0.0]
    assert over.implausible_hours == 1
    at = ComponentSeries(entity_id="sensor.grid_import", hourly={slot: 12.0})
    exact = derive_base_load(at, interval_hours=0.5)
    assert [round(v, 4) for _, v in exact.hourly] == [12.0]
    assert exact.implausible_hours == 0


@pytest.mark.parametrize("interval", [0.0, 1e-12])
def test_derive_rejects_bad_interval(interval: float) -> None:
    gi = _series("sensor.grid_import", [1.0])
    with pytest.raises(ValueError, match="interval_hours"):
        derive_base_load(gi, interval_hours=interval)


@pytest.mark.parametrize("component", [
    "grid_import", "grid_export", "solar_generation",
    "battery_discharge", "battery_charge", "ev_charge",
])
def test_derive_reset_shaped_spike_in_each_component(component: str) -> None:
    """A meter-reset spike in any component never reaches the imported rows.

    A huge reading in an additive component (import, solar, discharge)
    puts the hour over the ceiling; in a subtractive one (export, charge,
    EV) it drives the balance negative. Either way the hour's change is 0
    and the cumulative sum is preserved across it.
    """
    values = {name: [0.0, 0.0] for name in derived_base_load.COMPONENTS}
    values["grid_import"] = [4.0, 1.0]
    values["grid_export"][1] = 0.5
    values[component][0] = 27794.0
    result = derive_base_load(**{name: _series(name, hourly) for name, hourly in values.items()})
    additive = component in {"grid_import", "solar_generation", "battery_discharge"}
    assert result.implausible_hours == int(additive)
    assert result.negative_clamped == int(not additive)
    assert result.hourly[0][1] == 0.0
    rows = import_rows_for(result.hourly, start_sum=100.0)
    assert rows[0]["state"] == 0.0
    assert rows[0]["sum"] == 100.0
    assert rows[1]["sum"] == 100.5


def test_derive_internal_gap_hour_becomes_carried_row() -> None:
    """An internal grid-import gap is carried, so no stale row survives a rewrite."""
    gi = ComponentSeries(
        entity_id="sensor.grid_import",
        hourly={_T0: 2.0, _T0 + timedelta(hours=2): 3.0},  # hour 1 missing
    )
    result = derive_base_load(gi)
    assert [(_, v) for _, v in result.hourly] == [(_T0, 2.0),
                                                 (_T0 + timedelta(hours=1), 0.0),
                                                 (_T0 + timedelta(hours=2), 3.0)]
    assert result.skipped_hours == 1
    rows = import_rows_for(result.hourly, start_sum=10.0)
    assert [r["sum"] for r in rows] == [12.0, 12.0, 15.0]


def test_derive_span_start_carries_missing_window_head() -> None:
    """A rolling rewrite starts at the first whole hour of its window."""
    gi = ComponentSeries(
        entity_id="sensor.grid_import",
        hourly={_T0 + timedelta(hours=2): 1.0},
    )
    result = derive_base_load(gi, span_start=_T0)
    assert result.skipped_hours == 2  # hours 0 and 1 have no grid-import row
    assert [v for _, v in result.hourly] == [0.0, 0.0, 1.0]


@pytest.fixture
def two_inverter_topology() -> dict[str, Any]:
    import json
    from pathlib import Path

    return json.loads(
        (Path(__file__).parent / "fixtures" / "limits" / "two_inverters.json").read_text()
    )["topology"]


def test_base_load_ceiling_kw_from_topology(two_inverter_topology) -> None:
    """The ceiling is the import budget plus the discharge budget, else 24 kW."""
    from ha_spark.energy.topology import Topology

    raw = two_inverter_topology
    topology = Topology.model_validate(raw)
    # import_kw 18 + discharge_kw 6.25 from the fixture's effective limits.
    assert base_load_ceiling_kw(topology) == 24.25
    # Unset (zero) limits are not trusted: the single-supply default stands in.
    zero_import = Topology.model_validate(
        {**raw, "connections": [{**raw["connections"][0], "import_limit_a": 0}]}
    )
    assert base_load_ceiling_kw(zero_import) == DEFAULT_BASE_LOAD_CEILING_KW
    zero_discharge = Topology.model_validate({
        **raw, "banks": [{**bank, "discharge_limit_a": 0} for bank in raw["banks"]],
    })
    assert base_load_ceiling_kw(zero_discharge) == DEFAULT_BASE_LOAD_CEILING_KW
    assert base_load_ceiling_kw(None) == DEFAULT_BASE_LOAD_CEILING_KW


@pytest.mark.parametrize("missing_limit", ["bank", "connection", "confirmation"])
def test_base_load_ceiling_never_uses_partial_limits(two_inverter_topology, missing_limit) -> None:
    from ha_spark.energy.topology import Topology

    raw = two_inverter_topology
    if missing_limit == "bank":
        raw["banks"].append({
            **raw["banks"][0], "id": "second_bank", "discharge_limit_a": 0,
            "served_load_share_pct": None, "load_source_entity": "sensor.second_bank_load",
        })
        raw["inverters"][1]["bank_id"] = "second_bank"
    elif missing_limit == "connection":
        raw["connections"].append({
            **raw["connections"][0], "id": "second_grid", "import_limit_a": 0,
        })
    else:
        raw["inverters"][1]["confirmed"] = False

    assert base_load_ceiling_kw(Topology.model_validate(raw)) == DEFAULT_BASE_LOAD_CEILING_KW


@pytest.mark.parametrize("use_site_limits", [True, False])
async def test_backfill_and_rerive_use_the_site_ceiling(
    monkeypatch, tmp_path, two_inverter_topology, use_site_limits,
) -> None:
    from ha_spark.devices.execution import execution_context
    from ha_spark.energy.topology import Topology
    from ha_spark.energy.topology_record import LoadedTopology

    raw = two_inverter_topology
    raw["connections"][0]["import_limit_a"] = 50
    record = LoadedTopology("native", 1, Topology.model_validate(raw)) if use_site_limits else None
    monkeypatch.setattr(execution_context(), "limits_record", record)
    monkeypatch.setattr(derived_base_load, "datetime", _FrozenDatetime(_T0 + timedelta(hours=1)))
    settings = Settings(ha_url="http://ha.test", ha_token="t", db_path=str(tmp_path / "db"))
    assert site_base_load_ceiling_kw(settings) == (18.25 if use_site_limits else 24.0)

    async def fake_list(*args, **kwargs):
        return [{"statistic_id": "sensor.grid_import", "statistics_unit_of_measurement": "kWh"}]

    async def fake_stats(url, token, statistic_id, start, **kwargs):
        if statistic_id == BACKFILL_STATISTIC_ID:
            return [{"start": _T0_MS - 3600000, "sum": 50.0}]
        return [{"start": _T0_MS, "change": 20.0}]

    imported = []

    async def fake_import(*args, **kwargs):
        imported.append(kwargs["stats"])

    monkeypatch.setattr(derived_base_load, "list_statistic_ids", fake_list)
    monkeypatch.setattr(derived_base_load, "statistics_during_period", fake_stats)
    monkeypatch.setattr(derived_base_load, "import_statistics", fake_import)
    specs = {"grid_import": ComponentSpec(entity_id="sensor.grid_import")}
    target = {"statistic_id": BACKFILL_STATISTIC_ID, "statistic_name": BACKFILL_NAME}
    backfill = await backfill_derived_load(settings, specs, start=_T0, **target)
    rolling = await rerive_trailing_window(settings, specs, window_hours=1, **target)
    assert rolling is not None
    assert rolling.rows_imported == backfill.rows_imported == 1
    change = 0.0 if use_site_limits else 20.0
    assert imported == [
        [{"start": _T0.isoformat(), "state": change, "sum": change}],
        [{"start": _T0.isoformat(), "state": change, "sum": 50.0 + change}],
    ]
    for result in (backfill, rolling):
        assert any("18.25 kWh/1h ceiling" in note for note in result.degradation) == use_site_limits


def test_site_ceiling_defaults_without_topology_record(tmp_path) -> None:
    """A site with no topology record (legacy settings) gets the default ceiling."""
    settings = Settings(ha_url="http://ha.test", ha_token="t",
                        db_path=str(tmp_path / "ledger.db"))
    assert site_base_load_ceiling_kw(settings) == DEFAULT_BASE_LOAD_CEILING_KW


# --- non-finite component values (#955) ---


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_build_component_series_rejects_non_finite_values(bad: float) -> None:
    rows = [{"start": _T0_MS, "change": bad},
            {"start": _T0_MS + 3600000, "change": 2.0}]
    series = build_component_series(ComponentSpec(entity_id="sensor.x"), rows, "kWh")
    assert series.hourly == {_T0 + timedelta(hours=1): 2.0}
    assert series.rejected_rows == 1


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_build_component_series_rejects_non_finite_timestamps(bad: float) -> None:
    rows = [{"start": bad, "change": 1.0},
            {"start": _T0_MS, "change": 2.0}]
    series = build_component_series(ComponentSpec(entity_id="sensor.x"), rows, "kWh")
    assert series.hourly == {_T0: 2.0}
    assert series.rejected_rows == 1


async def test_non_finite_optional_value_counts_as_missing_with_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected optional row is reported; a rejected grid-import hour is carried."""

    async def fake_list(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [
            {"statistic_id": "sensor.grid_import",
             "statistics_unit_of_measurement": "kWh"},
            {"statistic_id": "sensor.solar",
             "statistics_unit_of_measurement": "kWh"},
        ]

    async def fake_stats(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        statistic_id = kwargs.get("statistic_id") or args[2]
        if statistic_id == "sensor.grid_import":
            return [
                {"start": _T0_MS, "change": 2.0},
                {"start": _T0_MS + 3600000, "change": float("nan")},
                {"start": _T0_MS + 7200000, "change": 3.0},
            ]
        return [{"start": _T0_MS, "change": float("nan")},
                {"start": _T0_MS + 7200000, "change": 1.0}]

    captured: dict[str, Any] = {}

    async def fake_import(*args: Any, **kwargs: Any) -> None:
        captured["stats"] = kwargs["stats"]

    monkeypatch.setattr(derived_base_load, "list_statistic_ids", fake_list)
    monkeypatch.setattr(derived_base_load, "statistics_during_period", fake_stats)
    monkeypatch.setattr(derived_base_load, "import_statistics", fake_import)

    specs = {
        "grid_import": ComponentSpec(entity_id="sensor.grid_import"),
        "solar_generation": ComponentSpec(entity_id="sensor.solar"),
    }
    result = await backfill_derived_load(
        _settings(),
        specs,
        statistic_id=BACKFILL_STATISTIC_ID,
        statistic_name=BACKFILL_NAME,
        start=_T0,
    )
    # The rejected grid-import hour has no row, so it is carried (change 0).
    assert captured["stats"] == [
        {"start": _T0.isoformat(), "state": 2.0, "sum": 2.0},
        {"start": (_T0 + timedelta(hours=1)).isoformat(), "state": 0.0, "sum": 2.0},
        {"start": (_T0 + timedelta(hours=2)).isoformat(), "state": 4.0, "sum": 6.0},
    ]
    assert any("non-finite" in note and "solar_generation" in note
               for note in result.degradation)


# --- rolling rewrite anchor rules (#955) ---


@pytest.mark.parametrize("bad_sum", [None, float("nan"), float("inf")])
async def test_rerive_writes_nothing_without_an_anchor(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    bad_sum: float | None,
) -> None:
    """Target rows exist but none before the window: nothing is written.

    Proved with a recorder: every ``import_statistics`` call is recorded and
    the record must stay empty.
    """
    fake_now = _T0 + timedelta(hours=2)
    monkeypatch.setattr(derived_base_load, "datetime", _FrozenDatetime(fake_now))

    async def fake_list(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"statistic_id": "sensor.grid_import",
                 "statistics_unit_of_measurement": "kWh"}]

    async def fake_stats(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        statistic_id = kwargs.get("statistic_id") or args[2]
        if statistic_id == BACKFILL_STATISTIC_ID:
            rows = [
                {"start": _T0_MS, "sum": 105.0},
                {"start": _T0_MS + 3600000, "sum": 110.0},
            ]
            if bad_sum is not None:
                rows.append({"start": _T0_MS - 3600000, "sum": bad_sum})
            end = kwargs.get("end_time")
            return [row for row in rows if end is None or row["start"] < end.timestamp() * 1000]
        return [{"start": _T0_MS, "change": 2.0}]

    imported: list[dict[str, Any]] = []

    async def fake_import(*args: Any, **kwargs: Any) -> None:
        imported.append(kwargs)

    monkeypatch.setattr(derived_base_load, "list_statistic_ids", fake_list)
    monkeypatch.setattr(derived_base_load, "statistics_during_period", fake_stats)
    monkeypatch.setattr(derived_base_load, "import_statistics", fake_import)

    specs = {"grid_import": ComponentSpec(entity_id="sensor.grid_import")}
    with caplog.at_level("WARNING"):
        result = await rerive_trailing_window(
            _settings(),
            specs,
            statistic_id=BACKFILL_STATISTIC_ID,
            statistic_name=BACKFILL_NAME,
            window_hours=2,
        )
    assert result is not None
    assert result.rows_imported == 0
    assert imported == []  # nothing was written
    assert any("not rewriting without an anchor" in n for n in result.degradation)
    assert "not rewriting without an anchor" in caplog.text
    for message in ("history is older than the window", "run a full backfill if this persists"):
        assert any(message in note for note in result.degradation)
        assert message in caplog.text


@pytest.mark.parametrize("age_days", [8, 731])
async def test_rerive_uses_an_anchor_older_than_seven_days(
    monkeypatch: pytest.MonkeyPatch,
    age_days: int,
) -> None:
    fake_now = _T0 + timedelta(hours=2)
    monkeypatch.setattr(derived_base_load, "datetime", _FrozenDatetime(fake_now))
    old_anchor_ms = int((_T0 - timedelta(days=age_days)).timestamp() * 1000)
    target_starts: list[datetime] = []

    async def fake_list(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"statistic_id": "sensor.grid_import",
                 "statistics_unit_of_measurement": "kWh"}]

    async def fake_stats(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        statistic_id = kwargs.get("statistic_id") or args[2]
        if statistic_id == BACKFILL_STATISTIC_ID:
            queried = args[3]
            target_starts.append(queried)
            if queried <= datetime.fromtimestamp(old_anchor_ms / 1000, UTC):
                return [{"start": old_anchor_ms, "sum": 50.0}]
            return []  # the narrow 7-day lookup sees nothing
        return [{"start": _T0_MS, "change": 2.0},
                {"start": _T0_MS + 3600000, "change": 3.0}]

    captured: dict[str, Any] = {}

    async def fake_import(*args: Any, **kwargs: Any) -> None:
        captured["stats"] = kwargs["stats"]

    monkeypatch.setattr(derived_base_load, "list_statistic_ids", fake_list)
    monkeypatch.setattr(derived_base_load, "statistics_during_period", fake_stats)
    monkeypatch.setattr(derived_base_load, "import_statistics", fake_import)

    specs = {"grid_import": ComponentSpec(entity_id="sensor.grid_import")}
    result = await rerive_trailing_window(
        _settings(),
        specs,
        statistic_id=BACKFILL_STATISTIC_ID,
        statistic_name=BACKFILL_NAME,
        window_hours=2,
    )
    assert result is not None
    assert len(target_starts) == 2
    assert target_starts[0] == _T0 - timedelta(days=7)
    assert captured["stats"][0]["sum"] == 52.0
    assert captured["stats"][-1]["sum"] == 55.0


@pytest.mark.parametrize("solar_unit", ["bar", "kWh"])
async def test_rerive_refuses_bad_unit_or_unreadable_grid_import(
    monkeypatch: pytest.MonkeyPatch, solar_unit: str,
) -> None:
    """The rolling rewrite reports the reason as a note and writes nothing."""
    fake_now = _T0 + timedelta(hours=1)
    monkeypatch.setattr(derived_base_load, "datetime", _FrozenDatetime(fake_now))

    async def fake_list(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"statistic_id": "sensor.grid_import",
                 "statistics_unit_of_measurement": "kWh"},
                {"statistic_id": "sensor.solar",
                 "statistics_unit_of_measurement": solar_unit}]

    async def fake_stats(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        statistic_id = kwargs.get("statistic_id") or args[2]
        if statistic_id == BACKFILL_STATISTIC_ID:
            return [{"start": _T0_MS - 7200000, "sum": 100.0}]
        value = float("nan") if statistic_id == "sensor.grid_import" and solar_unit == "kWh" else 2
        return [{"start": _T0_MS, "change": value}]

    imported: list[dict[str, Any]] = []

    async def fake_import(*args: Any, **kwargs: Any) -> None:
        imported.append(kwargs)

    monkeypatch.setattr(derived_base_load, "list_statistic_ids", fake_list)
    monkeypatch.setattr(derived_base_load, "statistics_during_period", fake_stats)
    monkeypatch.setattr(derived_base_load, "import_statistics", fake_import)

    specs = {
        "grid_import": ComponentSpec(entity_id="sensor.grid_import"),
        "solar_generation": ComponentSpec(entity_id="sensor.solar"),
    }
    result = await rerive_trailing_window(
        _settings(),
        specs,
        statistic_id=BACKFILL_STATISTIC_ID,
        statistic_name=BACKFILL_NAME,
        window_hours=2,
    )
    assert result is not None
    assert result.rows_imported == 0
    assert imported == []
    if solar_unit == "bar":
        assert any("refused" in note and "Unsupported unit" in note
                   for note in result.degradation)
    else:
        assert any("grid import" in note and "unreadable" in note for note in result.degradation)
        assert any("1 non-finite row(s) rejected" in note for note in result.degradation)


async def test_rerive_repeat_run_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rewrite an internal gap, then repeat against the updated recorder."""
    monkeypatch.setattr(
        derived_base_load, "datetime", _FrozenDatetime(_T0 + timedelta(hours=4, minutes=30)),
    )
    target = {
        _T0: {"sum": 100.0, "state": 1.0},
        _T0 + timedelta(hours=2): {"sum": 120.0, "state": 20.0},
        _T0 + timedelta(hours=4): {"sum": 121.0, "state": 1.0},
    }
    component_starts: list[datetime] = []
    target_reads: list[datetime] = []

    async def fake_list(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"statistic_id": "sensor.grid_import",
                 "statistics_unit_of_measurement": "kWh"}]

    async def fake_stats(
        url: str, token: str, statistic_id: str, start: datetime, **kwargs: Any,
    ) -> list[dict[str, Any]]:
        if statistic_id == BACKFILL_STATISTIC_ID:
            target_reads.append(start)
            return [
                {"start": int(hour.timestamp() * 1000), **row}
                for hour, row in target.items()
                if hour >= start and (not kwargs.get("end_time") or hour < kwargs["end_time"])
            ]
        component_starts.append(start)
        return [
            {"start": _T0_MS + offset * 3600000, "change": change}
            for offset, change in [(0, 9.0), (1, 2.0), (3, 3.0)]
            if _T0 + timedelta(hours=offset) >= start
        ]

    imported: list[list[dict[str, Any]]] = []

    async def fake_import(*args: Any, **kwargs: Any) -> None:
        imported.append(kwargs["stats"])
        for row in kwargs["stats"]:
            target[datetime.fromisoformat(row["start"])] = {
                "sum": row["sum"], "state": row["state"],
            }

    monkeypatch.setattr(derived_base_load, "list_statistic_ids", fake_list)
    monkeypatch.setattr(derived_base_load, "statistics_during_period", fake_stats)
    monkeypatch.setattr(derived_base_load, "import_statistics", fake_import)

    specs = {"grid_import": ComponentSpec(entity_id="sensor.grid_import")}
    for _ in range(2):
        result = await rerive_trailing_window(
            _settings(), specs, statistic_id=BACKFILL_STATISTIC_ID,
            statistic_name=BACKFILL_NAME, window_hours=4, dispatch_seen=True,
        )
        assert result is not None
        assert result.rows_imported == 3
        assert any("EV dispatch was seen" in note for note in result.degradation)
    assert target_reads == [_T0 + timedelta(hours=1, days=-7)] * 2
    assert component_starts == [_T0 + timedelta(hours=1)] * 2
    assert len(imported) == 2
    assert imported[0] == imported[1]
    assert target == {
        _T0: {"sum": 100.0, "state": 1.0},
        _T0 + timedelta(hours=1): {"sum": 102.0, "state": 2.0},
        _T0 + timedelta(hours=2): {"sum": 102.0, "state": 0.0},
        _T0 + timedelta(hours=3): {"sum": 105.0, "state": 3.0},
        _T0 + timedelta(hours=4): {"sum": 121.0, "state": 1.0},
    }


# --- EV component note (#955) ---


async def test_octopus_provider_without_ev_component_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_list(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"statistic_id": "sensor.grid_import",
                 "statistics_unit_of_measurement": "kWh"}]

    async def fake_stats(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return _hourly_ms(_T0, hours=2)

    async def fake_import(*args: Any, **kwargs: Any) -> None:
        pass

    monkeypatch.setattr(derived_base_load, "list_statistic_ids", fake_list)
    monkeypatch.setattr(derived_base_load, "statistics_during_period", fake_stats)
    monkeypatch.setattr(derived_base_load, "import_statistics", fake_import)

    settings = Settings(ha_url="http://ha.test", ha_token="t",
                        tariff_provider="octopus_intelligent")
    result = await backfill_derived_load(
        settings,
        {"grid_import": ComponentSpec(entity_id="sensor.grid_import")},
        statistic_id=BACKFILL_STATISTIC_ID,
        statistic_name=BACKFILL_NAME,
        start=_T0,
    )
    assert any("derive_ev_charge_entity" in note and "octopus_intelligent" in note
               for note in result.degradation)
    # It never refuses to derive.
    assert result.rows_imported == 2


# --- replay of a jittered real week with meter resets (#786 / #955) ---


def test_replay_of_november_resets_keeps_every_hour_under_the_ceiling() -> None:
    """A jittered copy of a real week replays within the ceiling and totals."""
    import json
    from collections import defaultdict
    from pathlib import Path

    raw = json.loads(
        (Path(__file__).parent / "fixtures" / "base_load_resets_nov19_25.json").read_text()
    )
    series: dict[str, ComponentSeries] = {}
    for name in ("grid_import", "grid_export", "solar_generation",
                 "battery_charge", "battery_discharge", "ev_charge"):
        hourly: dict[datetime, float] = {}
        for row in raw["hours"]:
            value = row[name]
            if value is not None:
                hourly[datetime.fromisoformat(row["start"])] = value
        series[name] = ComponentSeries(entity_id=f"sensor.{name}", hourly=hourly)

    result = derive_base_load(series["grid_import"],
                              grid_export=series["grid_export"],
                              solar_generation=series["solar_generation"],
                              battery_charge=series["battery_charge"],
                              battery_discharge=series["battery_discharge"],
                              ev_charge=series["ev_charge"])

    # Every hour is at or under the 24 kWh/h ceiling (or carried at zero).
    assert all(v <= DEFAULT_BASE_LOAD_CEILING_KW for _, v in result.hourly)

    # Daily totals match the totals recomputed for the jittered fixture, to 0.1 kWh.
    daily: dict[str, float] = defaultdict(float)
    for start, kwh in result.hourly:
        daily[start.strftime("%Y-%m-%d")] += kwh
    expected = {
        "2026-11-19": 37.59, "2026-11-20": 41.83, "2026-11-21": 38.93,
        "2026-11-22": 40.66, "2026-11-23": 39.59, "2026-11-24": 33.03,
        "2026-11-25": 41.17,
    }
    assert set(daily) == set(expected)
    for day, total in expected.items():
        assert abs(daily[day] - total) <= 0.1

    assert result.implausible_hours == 3
    assert result.skipped_hours == 9
    reset_hours = {datetime(2026, 11, day, hour, tzinfo=UTC)
                   for day, hour in [(19, 4), (19, 9), (25, 8)]}
    gap_hours = {datetime(2026, 11, 20, hour, tzinfo=UTC) for hour in range(14, 23)}
    carried = reset_hours | gap_hours
    rows = import_rows_for(result.hourly)
    assert [start for start, _ in result.hourly] == [
        datetime(2026, 11, 19, tzinfo=UTC) + timedelta(hours=i) for i in range(7 * 24)
    ]
    for i, (start, change) in enumerate(result.hourly):
        if start in carried:
            assert change == 0.0
            assert rows[i]["sum"] == rows[i - 1]["sum"]
        else:
            # A genuine zero is still derived, not counted as a carried hour.
            row = raw["hours"][i]
            assert change == pytest.approx(
                row["grid_import"] - row["grid_export"] + row["solar_generation"]
                + row["battery_discharge"] - row["battery_charge"] - row["ev_charge"],
                abs=0.0001,
            )


@pytest.mark.parametrize(
    "raw_unit", ["CANARY_HA_UNIT_TEXT", {"text": "CANARY_HA_UNIT_TEXT"}]
)
async def test_backfill_derived_load_does_not_echo_unsupported_unit(
    monkeypatch: pytest.MonkeyPatch, raw_unit: object,
) -> None:
    async def fake_list(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [
            {"statistic_id": "sensor.grid_import",
             "statistics_unit_of_measurement": raw_unit},
        ]

    async def fake_stats(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(derived_base_load, "list_statistic_ids", fake_list)
    monkeypatch.setattr(derived_base_load, "statistics_during_period", fake_stats)
    specs = {"grid_import": ComponentSpec(entity_id="sensor.grid_import")}
    with pytest.raises(ValueError) as excinfo:
        await backfill_derived_load(
            _settings(),
            specs,
            statistic_id=BACKFILL_STATISTIC_ID,
            statistic_name=BACKFILL_NAME,
            start=_T0,
        )
    message = str(excinfo.value)
    assert "Unsupported unit for" in message
    assert "sensor.grid_import" in message
    assert "kWh" in message
    assert "CANARY_HA_UNIT_TEXT" not in message


def test_build_component_series_does_not_echo_unsupported_unit() -> None:
    canary = "CANARY_HA_UNIT_TEXT"
    with pytest.raises(ValueError) as excinfo:
        build_component_series(ComponentSpec(entity_id="sensor.solar"), [], canary)
    message = str(excinfo.value)
    assert "Unsupported unit for" in message
    assert "sensor.solar" in message
    assert canary not in message


async def test_rolling_refresh_does_not_log_unsupported_unit_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    canary = "CANARY_HA_UNIT_TEXT"

    async def fake_list(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [
            {"statistic_id": "sensor.grid_import",
             "statistics_unit_of_measurement": canary},
        ]

    async def fake_stats(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(derived_base_load, "list_statistic_ids", fake_list)
    monkeypatch.setattr(derived_base_load, "statistics_during_period", fake_stats)
    specs = {"grid_import": ComponentSpec(entity_id="sensor.grid_import")}
    with caplog.at_level("WARNING"):
        result = await rerive_trailing_window(
            _settings(),
            specs,
            statistic_id=BACKFILL_STATISTIC_ID,
            statistic_name=BACKFILL_NAME,
            window_hours=2,
        )
    assert result is not None
    assert result.rows_imported == 0
    assert any("Unsupported unit for" in note for note in result.degradation)
    assert "sensor.grid_import" in caplog.text
    assert canary not in caplog.text
