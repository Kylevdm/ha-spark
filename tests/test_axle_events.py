"""Axle lifecycle facts through the recorder and its read-only history."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from threading import get_ident

import aiosqlite
import pytest
import respx

from ha_spark.api.snapshot_v4 import Event, Export, ExportTransition, SnapshotV4
from ha_spark.energy.axle_events import AxleEvent, AxleEventRecorder, AxleEventStore
from ha_spark.energy.energy_ledger import EnergyLedger, RateEvidence
from ha_spark.energy.export_store import ExportEventStore
from ha_spark.energy.models import ExportIntent, FlexibilityEvent
from ha_spark.energy.readiness_measurements import HALF_HOUR
from ha_spark.energy.stats import axle_outcomes
from tests.test_energy_ledger import counter, settings_for
from tests.test_readiness_ledger import START, revision

END = START + 2 * HALF_HOUR
IDENTITY = f"export|{START.isoformat()}|{END.isoformat()}"
ACCEPTED = START - HALF_HOUR


def plan_revision(*, trusted=True, returned=None, issued=ACCEPTED, kw=(2, 4), matching=True):
    rev = revision(issued.isoformat())
    export = ExportIntent(
        ("export", START, END if matching else END + HALF_HOUR), START, END,
        2, 4, (START, START + HALF_HOUR), kw,
    )
    plan = replace(rev.run.plan, charge_intent=replace(rev.run.plan.charge_intent, export=export))
    inputs = replace(rev.run.inputs, flexibility_event=returned, flexibility_event_trusted=trusted)
    return replace(rev, issued_at=issued, run=replace(rev.run, plan=plan, inputs=inputs))


def snapshot(*kinds):
    rows = tuple(ExportTransition(
        id=f"row-{i}", kind=kind,
        event=Event(direction="export", start=START.isoformat(), end=END.isoformat()),
        at=(ACCEPTED if kind == "accepted" else START).isoformat(), reason=None,
    ) for i, kind in enumerate(kinds))
    return SnapshotV4(owner="integration", export=(Export(
        inverter_id="inverter", bound=None, supervision=None, record=None, stop_latch=None,
        transitions=rows,
    ),))


async def test_sources_record_the_same_acceptance_and_freeze_rate_and_commitment(tmp_path):
    records = []
    for native in (False, True):
        settings = settings_for(tmp_path).model_copy(update={
            "db_path": str(tmp_path / f"{native}.db"), "axle_event_rate_gbp_kwh": 1.75,
        })
        recorder = AxleEventRecorder(read_retirement=lambda _: None)
        if not native:
            # A sidecar that appears after startup still has contemporaneous plan evidence.
            await recorder.record_tick(settings, ACCEPTED - HALF_HOUR, None, False)
            await ExportEventStore(settings.db_path).save(IDENTITY, END)
        for rate, rev in [(1.75, plan_revision()), (5.0, plan_revision(kw=(7, 8)))]:
            settings = settings.model_copy(update={"axle_event_rate_gbp_kwh": rate})
            recorder.capture_native(
                snapshot("accepted") if native else None, settings, rev, now=ACCEPTED,
            )
            await recorder.record_tick(settings, ACCEPTED, rev, native)
        [event] = await AxleEventStore(settings.db_path).events(START, END)
        assert (event.rate_gbp_kwh, event.committed_kwh, event.accepted_at) == (1.75, 3, ACCEPTED)
        records.append(event)
    assert records[0] == records[1]


async def test_tripped_is_preserved_and_only_a_later_trusted_read_cancels(tmp_path):
    settings = settings_for(tmp_path).model_copy(update={"export_event_provider": "axle"})
    recorder = AxleEventRecorder(read_retirement=lambda _: None)
    rev = plan_revision(matching=False)
    recorder.capture_native(snapshot("accepted", "tripped", "aborted"), settings, rev, now=START)
    store = AxleEventStore(settings.db_path)
    recorder.capture_read(settings, plan_revision(issued=ACCEPTED))
    recorder.capture_read(settings, plan_revision(issued=START, trusted=False))
    await recorder.record_tick(settings, START, rev, True)
    [event] = await store.events(START, END)
    assert event.committed_kwh is None
    assert event.stop_reason == "tripped"
    assert event.cancelled_at is None

    still_active = FlexibilityEvent(START, END, "export", ACCEPTED, 1)
    recorder.capture_read(settings, plan_revision(issued=START, returned=still_active))
    recorder.capture_read(settings, plan_revision(issued=END))
    await recorder.record_tick(settings, END, rev, True)
    [event] = await store.events(START, END)
    assert event.cancelled_at is None

    recorder.capture_read(settings, plan_revision(issued=START + HALF_HOUR))
    await recorder.record_tick(settings, END, rev, True)
    [event] = await store.events(START, END)
    assert event.cancelled_at == START + HALF_HOUR
    assert await store.events(END, END + HALF_HOUR) == []


async def test_retries_failed_write_without_resampling_acceptance(tmp_path, caplog):
    settings = settings_for(tmp_path)
    db_path = Path(settings.db_path)
    await asyncio.to_thread(db_path.mkdir)  # The next tick can open SQLite again.
    recorder = AxleEventRecorder(read_retirement=lambda _: None)
    rev = plan_revision()
    recorder.capture_native(snapshot("accepted", "tripped"), settings, rev, now=ACCEPTED)
    await recorder.record_tick(settings, START, rev, True)
    assert [rec.message for rec in caplog.records] == ["Axle event recording failed"]
    await asyncio.to_thread(db_path.rmdir)

    reloaded = settings.model_copy(update={"axle_event_rate_gbp_kwh": 5.0})
    rev = plan_revision(kw=(7, 8))
    recorder.capture_native(snapshot(), reloaded, rev, now=START)  # Notices acked the rows.
    await recorder.record_tick(reloaded, START, rev, True)
    [event] = await AxleEventStore(settings.db_path).events(START, END)
    assert (event.rate_gbp_kwh, event.committed_kwh, event.stop_reason) == (1, 3, "tripped")


async def test_trusted_read_can_cancel_before_the_native_notice_arrives(tmp_path):
    settings = settings_for(tmp_path).model_copy(update={"export_event_provider": "axle"})
    recorder = AxleEventRecorder(read_retirement=lambda _: None)
    rev = plan_revision(issued=START)
    recorder.capture_read(settings, rev)
    await recorder.record_tick(settings, START, rev, True)
    recorder.capture_native(snapshot("accepted"), settings, rev, now=START + HALF_HOUR)
    await recorder.record_tick(settings, START + HALF_HOUR, rev, True)
    [event] = await AxleEventStore(settings.db_path).events(START, END)
    assert event.cancelled_at == START


@respx.mock
async def test_tripped_record_uses_measured_delivery_and_needs_the_whole_window(tmp_path):
    settings = settings_for(tmp_path, derive_grid_export_entity="sensor.grid_export")
    recorder = AxleEventRecorder(read_retirement=lambda _: None)
    rev = plan_revision()
    recorder.capture_native(snapshot("accepted", "tripped"), settings, rev, now=ACCEPTED)
    await recorder.record_tick(settings, START, rev, True)
    events = await AxleEventStore(settings.db_path).events(START, END)

    middle = START + HALF_HOUR
    counter("sensor.grid_import", ("10", START), ("11", middle), ("12", END))
    counter("sensor.grid_export", ("10", START), ("11", middle), ("11", END))
    ledger = EnergyLedger(settings.db_path)
    for tick in (START, middle):
        await ledger.record_boundary(settings, tick, RateEvidence())
    [gap] = axle_outcomes(events, await ledger.slots(START, END)).events
    assert gap.outcome == "unknown"
    assert gap.earnings_gbp is None

    await ledger.record_boundary(settings, END, RateEvidence())
    [scored] = axle_outcomes(events, await ledger.slots(START, END)).events
    assert scored.event.stop_reason == "tripped"
    assert (scored.outcome, scored.delivered_kwh, scored.earnings_gbp) == ("partial", 1, 1)


async def test_events_decode_rows_off_the_event_loop(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    recorder = AxleEventRecorder(read_retirement=lambda _: None)
    rev = plan_revision()
    recorder.capture_native(snapshot("accepted"), settings, rev, now=ACCEPTED)
    await recorder.record_tick(settings, START, rev, True)

    loop_thread = get_ident()
    validation_threads = []
    validate = AxleEvent.model_validate

    def track_validation(row):
        validation_threads.append(get_ident())
        return validate(row)

    monkeypatch.setattr(AxleEvent, "model_validate", staticmethod(track_validation))
    [event] = await AxleEventStore(settings.db_path).events(START, END)
    assert validation_threads and loop_thread not in validation_threads
    assert (event.start, event.end, event.accepted_at) == (START, END, ACCEPTED)


async def test_missing_store_is_not_created(tmp_path):
    path = tmp_path / "missing.db"
    assert await AxleEventStore(str(path)).events(START, END) == []
    assert not path.exists()


async def test_stored_acceptance_is_not_rewritten_each_tick(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    await ExportEventStore(settings.db_path).save(IDENTITY, END)
    recorder = AxleEventRecorder(read_retirement=lambda _: None)
    rev = plan_revision()
    await recorder.record_tick(settings, ACCEPTED, rev, False)
    writes = []
    original = AxleEventStore._record

    async def counted(self, facts, reads):
        writes.append(facts)
        await original(self, facts, reads)

    monkeypatch.setattr(AxleEventStore, "_record", counted)
    await recorder.record_tick(settings, START, rev, False)
    recorder.capture_native(snapshot("accepted"), settings, rev, now=START)
    await recorder.record_tick(settings, START, rev, True)
    assert writes == []
    [event] = await AxleEventStore(settings.db_path).events(START, END)
    assert event.accepted_at == ACCEPTED


def test_malformed_snapshot_never_raises_into_the_control_loop():
    class Broken:
        owner = "integration"

        @property
        def export(self):
            raise RuntimeError("boom")

    recorder = AxleEventRecorder(read_retirement=lambda _: None)
    recorder.capture_native(Broken(), None, None, now=ACCEPTED)


async def test_retired_site_and_ended_sidecar_never_record_a_legacy_acceptance(tmp_path):
    settings = settings_for(tmp_path)
    await ExportEventStore(settings.db_path).save(IDENTITY, END)
    recorder = AxleEventRecorder(read_retirement=lambda _: None)
    await recorder.record_tick(settings, ACCEPTED, plan_revision(), True)  # Retired add-on.
    await recorder.record_tick(settings, END, plan_revision(), False)  # Window already over.
    assert await AxleEventStore(settings.db_path).events(START, END) == []


async def test_retirement_after_scheduler_sample_skips_sidecar(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    await ExportEventStore(settings.db_path).save(IDENTITY, END)
    sidecar_read = False
    load = ExportEventStore.load

    async def track_read(self):
        nonlocal sidecar_read
        sidecar_read = True
        return await load(self)

    monkeypatch.setattr(ExportEventStore, "load", track_read)
    recorder = AxleEventRecorder(read_retirement=lambda _: "retired")
    await recorder.record_tick(settings, ACCEPTED, plan_revision(), False)

    assert await AxleEventStore(settings.db_path).events(START, END) == []
    assert not sidecar_read


@pytest.mark.parametrize("retires", [False, True], ids=["still-addon-owned", "retires"])
async def test_legacy_acceptance_depends_on_retirement_during_sidecar_read(
    tmp_path, monkeypatch, retires,
):
    settings = settings_for(tmp_path)
    await ExportEventStore(settings.db_path).save(IDENTITY, END)
    retired = False
    load = ExportEventStore.load

    async def read_during_cutover(self):
        nonlocal retired
        verified = await load(self)
        retired = retires
        return verified

    monkeypatch.setattr(ExportEventStore, "load", read_during_cutover)
    recorder = AxleEventRecorder(read_retirement=lambda _: "retired" if retired else None)
    await recorder.record_tick(settings, ACCEPTED, plan_revision(), False)

    events = await AxleEventStore(settings.db_path).events(START, END)
    if retires:
        assert events == []
    else:
        [event] = events
        assert (event.accepted_at, event.rate_gbp_kwh, event.committed_kwh) == (ACCEPTED, 1, None)


@pytest.mark.parametrize("fail_after_read", [False, True], ids=["before-sidecar", "after-sidecar"])
async def test_retirement_check_failure_skips_legacy_acceptance(
    tmp_path, monkeypatch, caplog, fail_after_read,
):
    settings = settings_for(tmp_path)
    await ExportEventStore(settings.db_path).save(IDENTITY, END)
    sidecar_read = False
    load = ExportEventStore.load

    async def track_read(self):
        nonlocal sidecar_read
        sidecar_read = True
        return await load(self)

    def status(_):
        if sidecar_read == fail_after_read:
            raise OSError("unreadable marker")
        return None

    monkeypatch.setattr(ExportEventStore, "load", track_read)
    recorder = AxleEventRecorder(read_retirement=status)
    await recorder.record_tick(settings, ACCEPTED, plan_revision(), False)

    assert await AxleEventStore(settings.db_path).events(START, END) == []
    assert sidecar_read == fail_after_read
    assert [rec.message for rec in caplog.records] == ["Axle event recording failed"]


async def test_unusable_commitment_keeps_the_acceptance(tmp_path):
    settings = settings_for(tmp_path)
    rev = plan_revision()
    export = rev.run.plan.charge_intent.export
    broken = replace(export, slot_export_kw=(2,))
    plan = replace(rev.run.plan, charge_intent=replace(rev.run.plan.charge_intent, export=broken))
    rev = replace(rev, run=replace(rev.run, plan=plan))
    recorder = AxleEventRecorder(read_retirement=lambda _: None)
    recorder.capture_native(snapshot("accepted"), settings, rev, now=ACCEPTED)
    await recorder.record_tick(settings, ACCEPTED, rev, True)
    [event] = await AxleEventStore(settings.db_path).events(START, END)
    assert (event.committed_kwh, event.rate_gbp_kwh) == (None, 1)


@pytest.mark.parametrize(("seen_after", "issued_after", "committed"), [
    (120, 60, 3),  # A promptly seen acceptance with a plan revised just after acceptance.
    (1800, 1740, None),  # First seen after downtime, with a newer plan.
    (121, 0, None),  # Even a matching older revision cannot prove what was in force.
    (120, 121, None),  # Clock skew must not let a too-new revision supply a commitment.
])
async def test_native_commitment_requires_prompt_evidence(
    tmp_path, seen_after, issued_after, committed,
):
    settings = settings_for(tmp_path).model_copy(update={"axle_event_rate_gbp_kwh": 1.75})
    now = ACCEPTED + timedelta(seconds=seen_after)
    rev = plan_revision(issued=ACCEPTED + timedelta(seconds=issued_after))
    recorder = AxleEventRecorder(read_retirement=lambda _: None)
    recorder.capture_native(snapshot("accepted"), settings, rev, now=now)
    await recorder.record_tick(settings, now, rev, True)
    [event] = await AxleEventStore(settings.db_path).events(START, END)
    assert event.accepted_at == ACCEPTED
    assert (event.rate_gbp_kwh, event.committed_kwh) == (1.75, committed)


async def test_legacy_sidecar_seen_at_startup_has_unknown_commitment(tmp_path):
    settings = settings_for(tmp_path)
    await ExportEventStore(settings.db_path).save(IDENTITY, END)
    recorder = AxleEventRecorder(read_retirement=lambda _: None)
    await recorder.record_tick(settings, ACCEPTED, plan_revision(), False)
    [event] = await AxleEventStore(settings.db_path).events(START, END)
    assert (event.accepted_at, event.rate_gbp_kwh, event.committed_kwh) == (ACCEPTED, 1, None)


@pytest.mark.parametrize(("later_reads", "cancelled_at"), [(63, START), (64, None)])
async def test_restarted_recorder_uses_only_the_newest_64_trusted_reads(
    tmp_path, later_reads, cancelled_at,
):
    settings = settings_for(tmp_path).model_copy(update={"export_event_provider": "axle"})
    recorder = AxleEventRecorder(read_retirement=lambda _: None)
    recorder.capture_read(settings, plan_revision(issued=START))
    await recorder.record_tick(settings, START, None, True)
    assert await AxleEventStore(settings.db_path).events(START, END) == []

    # These reads are too late to cancel the acceptance, but can age out the first read.
    recorder = AxleEventRecorder(read_retirement=lambda _: None)
    for i in range(later_reads):
        now = END + i * HALF_HOUR
        recorder.capture_read(settings, plan_revision(issued=now))
        await recorder.record_tick(settings, now, None, True)

    recorder = AxleEventRecorder(read_retirement=lambda _: None)
    recorder.capture_native(snapshot("accepted"), settings, None, now=now)
    await recorder.record_tick(settings, now, None, True)
    [event] = await AxleEventStore(settings.db_path).events(START, END)
    assert event.cancelled_at == cancelled_at
    async with aiosqlite.connect(settings.db_path) as db:
        async with db.execute("SELECT COUNT(*) FROM axle_event_reads") as cursor:
            assert await cursor.fetchone() == (min(64, later_reads + 1),)


async def test_pre_notice_commit_gives_up_fast_on_a_locked_store(tmp_path, caplog):
    settings = settings_for(tmp_path)
    recorder = AxleEventRecorder(read_retirement=lambda _: None)
    rev = plan_revision()
    recorder.capture_native(snapshot("accepted", "tripped"), settings, rev, now=ACCEPTED)
    async with aiosqlite.connect(settings.db_path) as other:
        await other.execute("BEGIN IMMEDIATE")  # Another writer holds the lock.
        # Well inside SQLite's default 5 s busy wait: the notice pass is not held up.
        async with asyncio.timeout(2):
            await recorder.commit_lifecycle(settings)
        await other.rollback()
    assert [rec.message for rec in caplog.records] == ["Axle event recording failed"]

    await recorder.record_tick(settings, START, rev, True)  # The kept facts are retried.
    [event] = await AxleEventStore(settings.db_path).events(START, END)
    assert event.stop_reason == "tripped"
