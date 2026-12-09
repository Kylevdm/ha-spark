"""Readiness capture through the daemon, including failed and mid-slot replans."""
import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest
import respx

from ha_spark.api import server
from ha_spark.api.snapshot_v4 import Authority, Fallback
from ha_spark.authority import AuthorityStore
from ha_spark.config import Settings
from ha_spark.daemon_channel import DaemonChannel, Pending, Request
from ha_spark.energy import scheduler
from ha_spark.energy.horizon import compute_horizon_geometry
from ha_spark.energy.planner import compute_plan
from ha_spark.energy.readiness_ledger import PlanRevision, ReadinessLedger
from ha_spark.energy.slot_measurements import day_bounds
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus
from ha_spark.energy.tariff import FixedTariffProvider
from tests.authority_helpers import run_daemon, seed_authority
from tests.native_helpers import native_link
from tests.test_authority_gate import daemon_ticks
from tests.test_readiness_ledger import START, revision

pytestmark = pytest.mark.usefixtures("legacy_solis_hub")


@respx.mock
async def test_blocked_readiness_does_not_delay_next_guard_or_reconcile(tmp_path, monkeypatch):
    settings = Settings(ha_url="http://ha.test", ha_token="t", timezone="Europe/London",
                        db_path=str(tmp_path / "ledger.db"), grid_power_entity="sensor.grid")
    seed_authority(settings, "observe")
    a = revision()
    monkeypatch.setattr(scheduler, "current_plan", AsyncMock(return_value=a.run))
    monkeypatch.setattr(scheduler, "soc_monitor_tick", AsyncMock(return_value=a.run.inputs.soc))
    monkeypatch.setattr(scheduler, "_run_derived_rerive", AsyncMock())
    started, cancelled = asyncio.Event(), asyncio.Event()
    calls = []

    async def blocked(*args):
        calls.append("recorder")
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def guard(*args, **kwargs):
        calls.append("guard")
        return 1000

    async def recorded(*args, **kwargs):
        calls.append("record_guard")

    original = scheduler.reconcile_tick

    async def reconcile(*args, **kwargs):
        calls.append("reconcile")
        return await original(*args, **kwargs)

    monkeypatch.setattr(scheduler, "record_closed_days", blocked)
    monkeypatch.setattr(scheduler, "readiness_tick", AsyncMock())
    monkeypatch.setattr(scheduler, "guard_tick", guard)
    monkeypatch.setattr(scheduler, "record_guard", recorded)
    monkeypatch.setattr(scheduler, "reconcile_tick", reconcile)
    respx.get(url__regex=r"http://ha.test/api/states/.*").respond(404)
    respx.post(url__regex=r"http://ha.test/api/states/.*").respond(200, json={})
    stop = daemon_ticks(monkeypatch, [START + timedelta(minutes=m) for m in (0, 1, 2)])
    with pytest.raises(stop):
        await asyncio.wait_for(run_daemon(settings, poll_seconds=123), timeout=2)
    assert started.is_set()
    assert cancelled.is_set()
    assert calls.count("recorder") == 1
    assert calls.count("guard") == 3
    assert calls.count("reconcile") >= 2
    assert calls.index("guard") < calls.index("record_guard")
    assert calls.index("recorder") < len(calls) - 2
    assert scheduler.readiness_tick.await_count == 0


@respx.mock
async def test_background_readiness_failure_is_logged_and_isolated(tmp_path, monkeypatch, caplog):
    settings = Settings(ha_url="http://ha.test", ha_token="t", timezone="Europe/London",
                        db_path=str(tmp_path / "ledger.db"))
    seed_authority(settings, "observe")
    a = revision()
    monkeypatch.setattr(scheduler, "current_plan", AsyncMock(return_value=a.run))
    monkeypatch.setattr(scheduler, "soc_monitor_tick", AsyncMock(return_value=a.run.inputs.soc))
    monkeypatch.setattr(scheduler, "_run_derived_rerive", AsyncMock())
    calls = []

    async def record(*args):
        calls.append(("record", asyncio.current_task()))

    async def evaluate(*args):
        calls.append(("evaluate", asyncio.current_task()))
        raise RuntimeError("secret-from-transport")

    monkeypatch.setattr(scheduler, "record_closed_days", record)
    monkeypatch.setattr(scheduler, "readiness_tick", evaluate)
    respx.get(url__regex=r"http://ha.test/api/states/.*").respond(404)
    respx.post(url__regex=r"http://ha.test/api/states/.*").respond(200, json={})
    stop = daemon_ticks(monkeypatch, [START + timedelta(minutes=m) for m in (0, 1, 2)])
    with pytest.raises(stop):
        await run_daemon(settings, poll_seconds=123)
    assert len(calls) >= 4  # a failed evaluation does not stop later background attempts
    for i in range(0, len(calls), 2):
        assert calls[i][0] == "record"
        assert calls[i + 1][0] == "evaluate"
        assert calls[i][1] is calls[i + 1][1]
    assert "Readiness background recording failed" in caplog.text
    assert "secret-from-transport" not in caplog.text


@respx.mock
async def test_daemon_records_in_force_revision_after_mid_slot_request_and_failed_replan(
    tmp_path, monkeypatch,
):
    settings = Settings(ha_url="http://ha.test", ha_token="t", timezone="Europe/London",
                        db_path=str(tmp_path / "ledger.db"), grid_power_entity="sensor.grid")
    seed_authority(settings, "observe")
    a, b = revision(), revision("B", 0.2)
    b = replace(b, run=replace(b.run, schedule=replace(
        b.run.schedule, prices=(0.2, 0.25) + (0.3,) * 46,
    )))
    computations = 0

    async def compute(*args, **kwargs):
        nonlocal computations
        computations += 1
        if computations == 3:
            raise RuntimeError("planner unavailable at boundary")
        return a.run if computations == 1 else b.run

    monkeypatch.setattr(scheduler, "current_plan", compute)
    monkeypatch.setattr(scheduler, "soc_monitor_tick", AsyncMock(return_value=a.run.inputs.soc))
    monkeypatch.setattr(scheduler, "_run_derived_rerive", AsyncMock())
    # A daemon request arrives on the second tick, mid-slot.
    polls = 0

    def next_request(self):
        nonlocal polls
        polls += 1
        if polls == 2:
            return Pending(Request(op="replan"), asyncio.get_running_loop().create_future())
        return None

    monkeypatch.setattr(DaemonChannel, "next_request", next_request)
    respx.get("http://ha.test/api/states/sensor.grid").respond(
        200, json={"entity_id": "sensor.grid", "state": "20000", "attributes": {}},
    )
    respx.get("http://ha.test/api/states/sensor.solis_control_timed_charge_current").respond(
        200, json={"entity_id": "sensor.solis_control_timed_charge_current",
                   "state": "20", "attributes": {}},
    )
    respx.get(url__regex=r"http://ha.test/api/states/.*").respond(404)
    respx.post(url__regex=r"http://ha.test/api/states/.*").respond(200, json={})
    ticks = [START + timedelta(minutes=m) for m in (0, 10, 30, 60)]
    stop = daemon_ticks(monkeypatch, [t.astimezone(ZoneInfo(settings.timezone)) for t in ticks])
    with pytest.raises(stop):
        await run_daemon(settings, poll_seconds=123)
    rows = await ReadinessLedger(settings.db_path).slots(START, START + timedelta(hours=2))
    assert len(rows) == 3
    assert rows[0].issued_at == START
    assert rows[0].import_rate == 0.1
    assert rows[1].issued_at == START + timedelta(minutes=10)
    assert rows[1].revision_id != rows[0].revision_id
    assert rows[1].import_rate == 0.25  # previous revision's index 1, NOT index 0
    assert rows[2].issued_at == START + timedelta(hours=1)
    assert computations == 4
    guards = await ReadinessLedger(settings.db_path).guards()
    assert len(guards) == 4
    assert all(g.sample_valid and g.breach for g in guards)
    assert not any("/api/services/" in str(c.request.url) for c in respx.calls)


LONDON = ZoneInfo("Europe/London")
HALF_HOUR = timedelta(minutes=30)


def london_revision(now, measurement):
    run = revision().run
    cfg = replace(run.cfg, window_start=time(23, 30), window_end=time(5, 30))
    geometry = compute_horizon_geometry(now, cfg.window_start, cfg.window_end, LONDON)
    n = len(geometry.slot_starts)
    inputs = replace(run.inputs, now=now, soc=measurement, geometry=geometry,
                     horizon_start=geometry.horizon_start, load_slots=(0.2,) * n,
                     solar_slots=(0.,) * n)
    schedule = FixedTariffProvider(0.1, 0.3, 0.05).schedule(inputs, cfg)
    plan = compute_plan(inputs, cfg, schedule)
    return PlanRevision(now.isoformat(), now, replace(run, plan=plan, inputs=inputs, cfg=cfg,
                                                     schedule=schedule, tz=LONDON), 1000, 1)


def value_at(rev, at):
    return next((p.soc_pct for p in rev.run.plan.view.soc if p.at.astimezone(UTC) == at), None)


@pytest.fixture
def capture_daemon(tmp_path, monkeypatch):
    settings = Settings(ha_url="http://ha.test", ha_token="t", timezone=LONDON.key,
                        db_path=str(tmp_path / "ledger.db"), grid_power_entity="sensor.grid")
    seed_authority(settings, "observe")
    for name in ("record_closed_days", "readiness_tick", "record_guard", "sample_signals",
                 "fill_closed_days", "notify_export_transitions",
                 "notify_remapped_holds", "backfill_energy_ledger"):
        monkeypatch.setattr(scheduler, name, AsyncMock())
    monkeypatch.setattr(server, "pull_meter_history", AsyncMock())
    monkeypatch.setattr(scheduler, "_charger_supports_live_rate", AsyncMock(return_value=True))
    monkeypatch.setattr(scheduler, "_planned_rate_w", AsyncMock(return_value=1000))
    monkeypatch.setattr(scheduler, "guard_tick", AsyncMock(return_value=1000))
    reconciled = scheduler.ReconcileResult([], None)
    monkeypatch.setattr(scheduler, "reconcile_tick", AsyncMock(return_value=reconciled))
    monkeypatch.setattr(scheduler.SessionCache, "poll", AsyncMock())
    state = None
    now = None

    async def run(ticks, *, fail=None, untrusted=None, save=(), configure=None, poison_view=False):
        nonlocal state, now
        ticks = [at.astimezone(LONDON) for at in ticks]
        computed = {}
        now = ticks[0]

        def ingress(app, discovery=None):
            nonlocal state
            state = app
            if configure:
                configure(app)
            return object()

        def measurement(*args):
            return SocMeasurement(SocStatus.READ_FAILED if now == untrusted else SocStatus.OK,
                                  now, value=30 + index / 3)

        class BrokenView:
            def __init__(self, plan):
                self.plan = plan

            @property
            def view(self):
                raise RuntimeError("private recorder error")

            def __getattr__(self, name):
                return getattr(self.plan, name)

        async def compute(*args, **kwargs):
            if now == fail:
                raise RuntimeError("synthetic replan failure")
            rev = london_revision(now, kwargs["soc"])
            computed[now.astimezone(UTC)] = rev
            if poison_view:
                rev = replace(rev, run=replace(rev.run, plan=BrokenView(rev.run.plan)))
            plan = computed[now.astimezone(UTC)].run.plan
            return scheduler.RunResult(plan, plan, revision=rev)

        monkeypatch.setattr(scheduler, "_ingress_server", ingress)
        monkeypatch.setattr(scheduler, "soc_monitor_tick", AsyncMock(side_effect=measurement))
        monkeypatch.setattr(scheduler, "snapshot_soc", measurement)
        mocked = AsyncMock(side_effect=compute)
        monkeypatch.setattr(scheduler, "run_once", mocked)
        index = 0

        async def sleep(seconds):
            nonlocal index, now
            if seconds == 123 and index + 1 < len(ticks):
                index += 1
                now = ticks[index]
                if now in save:
                    service = state.settings_service
                    changes = (save[now] if isinstance(save, dict)
                               else [{"carbon_region": 1 if index == 1 else 2}])
                    for change in changes:
                        service.save(change, service.revision, "test")
            await advance(seconds)

        with monkeypatch.context() as script:
            stop = daemon_ticks(script, ticks)
            advance = asyncio.sleep
            script.setattr(asyncio, "sleep", sleep)
            with pytest.raises(stop):
                await run_daemon(settings, poll_seconds=123)
        return computed, mocked.await_args_list

    return settings, run


@respx.mock
@pytest.mark.parametrize(("changes", "keeps_plan"), [
    ([{"carbon_region": 1}], True),
    ([{"activity_retention": "90d"}], True),
    ([{"date_format": "iso"}], True),
    ([{"min_soc": 35.0}], False),
    ([{"date_format": "iso", "min_soc": 35.0}], False),
    # Saved and reverted between two ticks: the values match, the fence moved.
    ([{"min_soc": 35.0}, {"min_soc": None}, {"date_format": "iso"}], False),
])
async def test_only_a_display_save_keeps_the_loops_plan(capture_daemon, changes, keeps_plan):
    settings, run = capture_daemon
    changes = [{k: settings.min_soc if v is None else v for k, v in c.items()} for c in changes]
    first = datetime(2026, 1, 16, 10, 2, tzinfo=LONDON)
    saved = first + timedelta(minutes=2)
    computed, runs = await run([first, saved, saved + timedelta(minutes=2)],
                               save={saved: changes})
    # A planning tick applies its own plan; the others reconcile holds against it.
    plans = [call.args[1] for call in scheduler.reconcile_tick.await_args_list]
    planned = [computed[at.astimezone(UTC)].run.plan
               for at in ((first,) if keeps_plan else (first, saved))]
    assert len(runs) == len(planned)  # a display-only save never replans or applies
    assert [id(plan) for plan in plans] == [id(planned[-1])] * (2 if keeps_plan else 1)
    if not keeps_plan:  # nothing is reused across the reload
        assert runs[-1].kwargs["previous_plan"] is None


@respx.mock
@pytest.mark.parametrize(("day", "variant"), [
    (date(2026, 1, 16), "normal"), (date(2026, 1, 16), "missed"),
    (date(2026, 1, 16), "failed"), (date(2026, 1, 16), "untrusted"),
    (date(2026, 1, 16), "reload"), (date(2025, 10, 26), "autumn"),
    (date(2026, 3, 29), "spring"),
])
async def test_overnight_baseline_is_latched_before_boundary_replan(capture_daemon, day, variant):
    settings, run = capture_daemon
    start, end = day_bounds(day, LONDON.key)
    n = (end - start) // HALF_HOUR
    drift = timedelta(seconds=3)
    before = start - HALF_HOUR + drift
    boundaries = [start + i * HALF_HOUR + drift for i in range(n)]
    if variant not in {"spring", "autumn"}:
        boundaries = [boundaries[i] for i in (0, 1, 24, 25, 47)]
    if variant == "missed":
        boundaries[0] = start + timedelta(minutes=20)
    saves = [before + timedelta(minutes=10), start + timedelta(hours=12, minutes=10)]
    ticks = sorted([before, *boundaries, *(saves if variant == "reload" else [])])
    computed, _ = await run(ticks, fail=start + drift if variant == "failed" else None,
                            untrusted=before if variant == "untrusted" else None,
                            save=saves if variant == "reload" else ())
    rows = await ReadinessLedger(settings.db_path).slots(start - HALF_HOUR, end)
    assert len(rows) == 1 + len(boundaries) - (variant == "missed")
    if variant == "failed":
        assert start + drift not in computed
        assert rows[1].slot_start == start and rows[1].issued_at == before
    assert rows[0].planned_soc_pct is rows[0].overnight_soc_pct is None
    assert rows[-1].slot_start == end - HALF_HOUR and rows[-1].overnight_soc_pct is None
    baseline = computed[before]
    expected = [value_at(baseline, row.slot_start) for row in rows[1:]]
    assert [row.overnight_soc_pct for row in rows[1:]] == expected
    if variant in {"autumn", "spring"}:
        assert sum(p is not None for p in expected) == n - 1
    for row in rows[1:]:
        before_boundary = max(at for at in computed if at < row.slot_start)
        previous = computed[before_boundary]
        expected_pct = value_at(previous, row.slot_start)
        assert row.planned_soc_pct == expected_pct
        if expected_pct is None:
            assert row.planned_soc_issued_at is None
        else:
            assert row.planned_soc_issued_at.astimezone(UTC) == before_boundary
        assert row.native_mode is None and row.operating_mode == "observe"
    assert "observe" == rows[0].operating_mode
    if variant == "untrusted":
        assert all(v is None for v in expected)
        assert rows[0].soc_status == "read_failed" and rows[0].soc_value_pct == 30
        assert rows[1].planned_soc_pct is None and rows[2].planned_soc_pct is not None
    else:
        assert rows[1].charge_window_fraction == 1 and rows[1].overnight_soc_pct is not None
        assert rows[1].planned_soc_pct is not None
        if variant not in {"missed", "failed"}:
            assert rows[2].planned_soc_pct != rows[2].overnight_soc_pct
    if variant == "reload":
        assert all(at not in computed for at in saves)


@respx.mock
async def test_restart_does_not_restore_yesterdays_recorded_revision(capture_daemon):
    settings, run = capture_daemon
    noon = datetime(2026, 1, 16, 12, 0, 3, tzinfo=UTC)
    await run([noon - timedelta(hours=12, minutes=30), noon - timedelta(hours=12)])
    before = noon + timedelta(hours=11, minutes=30)
    await run([noon, noon + HALF_HOUR, before, before + HALF_HOUR])
    rows = await ReadinessLedger(settings.db_path).slots(noon - timedelta(seconds=3),
                                                       before + timedelta(hours=1))
    assert len(rows) == 4
    assert rows[0].planned_soc_pct is rows[0].planned_soc_issued_at is None
    assert rows[1].planned_soc_pct is not None
    assert all(row.overnight_soc_pct is None for row in rows[:3])
    assert rows[3].overnight_soc_pct is not None


@respx.mock
@pytest.mark.parametrize(("condition", "expected"), [
    ("observe", "observe"), ("protect", "protect"), ("optimise", "optimise"),
    ("missing", "unknown"), ("stale", "unknown"), ("skew", "unknown"), ("store", "unknown"),
    ("raises", "unknown"),
])
async def test_native_capture_uses_real_authority_projection(capture_daemon, monkeypatch, caplog,
                                                            condition, expected):
    settings, run = capture_daemon
    store = AuthorityStore(settings)
    store.initialise()
    assert store.handover("pending_integration") == "retired"
    tick = datetime(2026, 1, 16, 0, 0, 3, tzinfo=UTC)
    monkeypatch.setattr(server, "_heartbeat_now", lambda: tick)
    from_reader = None

    def configure(state):
        nonlocal from_reader
        link = native_link(settings)
        mode = condition if condition in ("observe", "protect", "optimise") else "optimise"
        authority = Authority(mode=mode, epoch=7, store_identity="synthetic", transition=None,
                              manual_session=None, fallback=Fallback(active=False, causes=()),
                              store_state="save_failed" if condition == "store" else "ok")
        state.integration_link = replace(
            link, v4=None if condition == "missing" else replace(link.v4, authority=authority),
            skew=condition == "skew",
            received_at=tick - timedelta(seconds=91 if condition == "stale" else 90),
        )
        from_reader = Mock(side_effect=(RuntimeError("private native error")
                                       if condition == "raises" else state.native_status))
        state.executor.native_status = from_reader

    await run([tick, tick + HALF_HOUR], configure=configure, poison_view=condition == "raises")
    rows = await ReadinessLedger(settings.db_path).slots(tick - timedelta(seconds=3),
                                                       tick + timedelta(hours=1))
    assert [(r.operating_mode, r.native_mode) for r in rows] == [
        ("authority_unknown", expected), ("authority_unknown", expected),
    ]
    assert from_reader.call_count == 2
    scheduler.guard_tick.assert_not_awaited()
    assert "private native error" not in caplog.text
    if condition == "raises":
        assert all(row.planned_soc_pct is None for row in rows)


@respx.mock
async def test_capture_failure_does_not_change_planning_arguments_or_guard(capture_daemon, caplog):
    settings, run = capture_daemon
    tick = datetime(2026, 1, 15, 23, 30, 3, tzinfo=UTC)
    ticks = [tick, tick + HALF_HOUR, tick + 2 * HALF_HOUR]
    ignored = Mock(side_effect=RuntimeError("private native error"))

    def configure(state):
        state.executor.native_status = ignored

    _, bad_calls = await run(ticks, configure=configure, poison_view=True)
    rows = await ReadinessLedger(settings.db_path).slots(tick - timedelta(seconds=3),
                                                       tick + timedelta(hours=2))
    assert len(rows) == 3
    assert all(row.planned_soc_pct is row.overnight_soc_pct is None for row in rows)
    assert scheduler.guard_tick.await_count == 3
    _, clean_calls = await run(ticks)
    assert bad_calls == clean_calls
    assert scheduler.guard_tick.await_count == 6
    ignored.assert_not_called()
    assert "private recorder error" not in caplog.text
