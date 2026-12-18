"""One place the whole plan pipeline runs: gather → schedule → compute.

The scheduler, CLI, NL copilot and offline parser share ``current_plan``
when computing a plan. Agent reads serve the daemon's stored run instead. Skipping
the tariff schedule silently reverts ``compute_plan`` to the fixed two-rate
provider, so on a ``dynamic``/``octopus_intelligent`` install a caller that
forgot it would describe a different plan than the one applied (#91). Threading
the schedule here, once, removes that whole class of drift.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, tzinfo

from ha_spark.api.snapshot_v4 import Evidence
from ha_spark.config import Settings
from ha_spark.devices.execution import execution_context
from ha_spark.energy.models import ChargePlan, LoadForecast, PlannerConfig, PlannerInputs
from ha_spark.energy.plan_view import PlanWhy, build_plan_why
from ha_spark.energy.planner import compute_plan
from ha_spark.energy.soc_integrity import SocMeasurement
from ha_spark.energy.solar_source import SolarSource
from ha_spark.energy.sources import SessionCache, build_schedule, gather_inputs
from ha_spark.energy.tariff import TariffSchedule
from ha_spark.energy.topology import MajorLoadObservation, effective_limits
from ha_spark.energy.topology_record import (
    LimitsSelection,
    LoadedTopology,
    select_limits,
)
from ha_spark.ha.rest import HomeAssistantRest


@dataclass(frozen=True)
class PlanRun:
    """A computed plan plus the inputs, config, schedule and forecast it
    came from, so callers needn't re-derive any of them."""

    plan: ChargePlan
    inputs: PlannerInputs
    cfg: PlannerConfig
    schedule: TariffSchedule
    load_source: str
    # The load forecast the plan was sized from: its unrotated 48-value
    # day profile (slot-of-day order) and its served date (#397), never the
    # horizon-order ``inputs.load_slots``.
    forecast: LoadForecast
    # The household zone the inputs were read in, for formatting plan times
    # (horizon instants are UTC).
    tz: tzinfo | None = None
    # Which accepted limits the plan was sized under (#542).
    limits: LimitsSelection = LimitsSelection("legacy")
    why: PlanWhy = field(init=False)

    def __post_init__(self) -> None:
        # current_plan constructs the run only after settling the effective limits and preview.
        object.__setattr__(self, "why", build_plan_why(self.plan, self.tz, inputs=self.inputs))


@dataclass(frozen=True)
class StoredPlanRun:
    """A plan run the daemon acted on, kept beside its plan for view-only
    readers (#496).

    ``ev_hold_active`` is what ``run_once`` observed on a local copy of the
    charge intent: it is recorded here only, never fed back into the stored
    ``ChargePlan``, the applied-plan baseline or any write.
    """

    run: PlanRun
    ev_hold_active: bool


async def current_plan(
    settings: Settings,
    rest: HomeAssistantRest,
    *,
    soc: SocMeasurement | None = None,
    source: SolarSource,
    limits: LoadedTopology | None = None,
    major_loads: tuple[MajorLoadObservation, ...] | None = None,
    session_cache: SessionCache | None = None,
    dispatch_handover: bool = False,
    balancing_reference_at: datetime | None = None,
    balancing_reference_is_full: bool = False,
    evidence_options: Evidence | None = None,
    retired: bool | None = None,
    native_soc_preview: bool = False,
) -> PlanRun:
    """Compute tonight's plan under the configured tariff provider.

    The single entry point for "what is the plan right now": reads live HA
    state, selects the tariff provider, builds its schedule, and runs the
    deterministic planner against it. The caller owns ``rest`` — the scheduler
    and CLI reuse it to apply the resulting plan afterwards. ``soc`` is the
    daemon tick's checked measurement, reused as-is so the plan carries the
    exact observation the loop made (no independent reread). ``source`` is
    the solar source context every plan must state explicitly (#519).
    ``native_soc_preview`` marks a CLI preview without access to the site snapshot.

    ``limits`` is the accepted limits record; omitted, the daemon's in-process
    record (agent previews), else the durable record (CLI). The applied plan
    is sized under the limits that drive the writer; a topology it cannot
    follow adds a display-only preview (#542). ``major_loads`` are the
    accepted snapshot's observations, by default the daemon's; without them
    every load stays in the reserve.

    ``session_cache`` is the daemon's long-lived Octopus session poller, so
    planning reads each source at most every half-hour (#692). Omitted inside
    the daemon, the process-wide cache published by its loop is used; a
    one-off command with no daemon cache reads once and applies the same
    staleness and retention rules.

    ``dispatch_handover`` is the integration's owner opt-in from its last
    snapshot (#769); without it a coarse dispatch hold refuses the purchase.
    """
    context = execution_context()
    if limits is None:
        limits = context.limits_in_force(settings)
    if major_loads is None:
        major_loads = context.major_loads
    selection = select_limits(limits, settings)
    sessions = await (session_cache or context.session_cache or SessionCache()).poll(settings)
    inputs, cfg, forecast = await gather_inputs(
        settings, rest, soc=soc, source=source, sessions=sessions,
        evidence_options=evidence_options, retired=retired, native_soc_preview=native_soc_preview,
    )
    if not settings.balancing_charge_enabled or any(
        device.type == "inverter" and device.driver == "alphaess" for device in settings.devices
    ):
        balancing_reference_at = None
        balancing_reference_is_full = False
    inputs = replace(
        inputs, dispatch_handover=dispatch_handover, balancing_reference_at=balancing_reference_at,
        balancing_reference_is_full=balancing_reference_is_full,
    )
    schedule = build_schedule(settings, inputs, cfg)
    if selection.source == "unavailable":
        plan = compute_plan(inputs, cfg, schedule, limits_unavailable=selection.reason)
    elif selection.actuation is not None:
        plan = compute_plan(
            inputs, cfg, schedule, topology=selection.actuation,
            limits=effective_limits(selection.actuation), major_loads=major_loads,
        )
    else:
        plan = compute_plan(inputs, cfg, schedule)
    plan = replace(plan, limits_source=(
        "unavailable" if selection.source == "unavailable"
        else "native" if selection.actuation is not None else "legacy"
    ))
    if selection.source == "native (preview only)":
        preview = (
            compute_plan(
                inputs, cfg, schedule, topology=selection.preview,
                limits=effective_limits(selection.preview), major_loads=major_loads,
            ) if selection.preview is not None
            else compute_plan(inputs, cfg, schedule, limits_unavailable=selection.reason)
        )
        plan = replace(plan, limits_preview=replace(
            preview, limits_source="native (preview only)", limits_reason=selection.reason,
        ))
    return PlanRun(
        plan=plan, inputs=inputs, cfg=cfg, schedule=schedule,
        load_source=forecast.source, forecast=forecast,
        tz=inputs.now.tzinfo if inputs.now is not None else None,
        limits=selection,
    )
