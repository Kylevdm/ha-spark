"""Pure ingress timeline serialisation of the daemon's stored plan run.

No planning, clock reads or input gathering belongs here. All displayed plan
numbers and wording come from the planner view; only timestamps are formatted.
"""

from dataclasses import asdict, replace
from datetime import UTC, datetime
from typing import Any

from ha_spark.energy.plan_run import StoredPlanRun
from ha_spark.energy.plan_view import (
    build_plan_view,
    ev_hold_line,
    household_instant,
)
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus


def household_midnight(now: datetime) -> datetime:
    """Return the first midnight of this day on the household clock."""
    return now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)


def untrusted_record(
    record: StoredPlanRun, observed: SocMeasurement,
) -> StoredPlanRun:
    """A display-only copy of the run, serialised as made with an untrusted SoC.

    The stored plan and run are never changed: the copy swaps in the current
    untrusted observation and lets the planner's own view and why builders mask
    every SoC-derived figure and sentence, so the hiding has one source. The
    recorded inputs, config and schedule are reused as stored.
    """
    run = record.run
    plan = run.plan
    series = plan.view.soc if plan.view is not None else None
    untrusted = replace(plan, soc=observed)
    untrusted = replace(
        untrusted,
        view=build_plan_view(untrusted, run.cfg, run.inputs, run.schedule, series or ()),
    )
    # PlanRun rebuilds ``why`` from the plan it is given, so the copy carries
    # the masked explanation the planner would have stored.
    return replace(record, run=replace(run, plan=untrusted))


def timeline_payload(
    record: StoredPlanRun | None, operating_mode: str, now: datetime,
    *, soc_observation_ok: bool = True, observed: SocMeasurement | None = None,
) -> dict[str, Any] | None:
    """Return no timeline when a legacy/bare plan has no planner view.

    ``now`` is the request's clock, not the plan's: a plan computed yesterday
    still gets today's ``today_start``. ``soc_observation_ok`` is the daemon's
    current observation verdict, the same flag ``plan_block`` gates on: a plan
    computed from a trusted reading is serialised masked exactly as a plan made
    with an untrusted SoC while the observation is bad — never by changing the
    stored plan or run — and an observation that is ok again unmasks it.
    ``observed`` is the current measurement behind the flag; without one the
    fixed unavailable wording stands in.
    """
    if record is None or record.run.plan.view is None:
        return None
    if not soc_observation_ok and record.run.plan.soc.ok:
        record = untrusted_record(
            record,
            observed if observed is not None else SocMeasurement(SocStatus.UNAVAILABLE, now),
        )
    run = record.run
    view = run.plan.view
    assert view is not None

    def instant(value: datetime | None) -> str | None:
        return household_instant(value, run.tz)

    lines = view.lines + ((ev_hold_line(run.inputs.now),) if record.ev_hold_active else ())
    purchase_reasons = {
        p.reason for p in run.plan.daytime_purchases if not p.refused
    }
    observe_suffix = " Simulated in Observe: nothing is written."
    geometry = run.inputs.geometry
    horizon_start = geometry.horizon_start if geometry is not None else run.inputs.horizon_start
    today_start = household_midnight(now.astimezone(run.tz or UTC))
    return {
        "model": run.plan.model,
        "operating_mode": operating_mode,
        "strategy": run.plan.strategy,
        "headline": asdict(view.headline),
        "costs": asdict(view.costs),
        "why": asdict(run.why),
        "lines": [
            dict(
                asdict(line), start=instant(line.start), end=instant(line.end),
                text=(line.text + observe_suffix
                      if operating_mode == "observe" and line.kind == "charge"
                      and line.text in purchase_reasons else line.text),
            )
            for line in lines
        ],
        "horizon_start": instant(horizon_start),
        "today_start": instant(today_start),
        "slot_minutes": 30,
        "now": instant(run.inputs.now),
        "slots": [dict(asdict(slot), start=instant(slot.start)) for slot in view.slots]
                 if view.slots is not None else None,
        "soc": [{"at": instant(point.at), "soc_pct": point.soc_pct} for point in view.soc]
               if view.soc is not None else None,
    }
