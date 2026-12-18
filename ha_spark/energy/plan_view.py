"""Pure, view-only planner output; never an input to device intent or sizing.

Builders own plan wording and hiding of untrusted SoC-derived values. The API
serialises this output, and the ingress scripts only render it.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, tzinfo
from typing import TYPE_CHECKING, Literal

from ha_spark.energy.models import align
from ha_spark.energy.soc_integrity import SocStatus

if TYPE_CHECKING:
    from ha_spark.energy.models import ChargePlan, PlannerConfig, PlannerInputs
    from ha_spark.energy.tariff import TariffSchedule
    from ha_spark.energy.topology import EffectiveLimits


@dataclass(frozen=True)
class Headline:
    soc_now: float | None
    target_soc: float | None
    required_kwh: float | None
    min_soc: float
    capacity_kwh: float


@dataclass(frozen=True)
class Costs:
    planned: float | None
    baseline: float | None
    export_revenue: float | None


@dataclass(frozen=True)
class PlanLine:
    kind: Literal["charge", "hold", "reserve", "export", "skip", "warning"]
    start: datetime | None
    end: datetime | None
    text: str
    kwh: float | None = None


Action = Literal["charge", "hold", "export", "skip"]


@dataclass(frozen=True)
class PlanSlot:
    start: datetime
    import_price: float
    export_price: float
    cheap_frac: float
    load_kwh: float
    solar_kwh: float | None
    # Solcast's estimate before the planner's haircut, on the same slot-0 basis.
    solar_raw_kwh: float | None
    actions: tuple[Action, ...]


@dataclass(frozen=True)
class SocPoint:
    at: datetime
    soc_pct: float


@dataclass(frozen=True)
class PlanView:
    headline: Headline
    costs: Costs
    lines: tuple[PlanLine, ...]
    slots: tuple[PlanSlot, ...] | None
    soc: tuple[SocPoint, ...] | None


# Fixed wording only: SocMeasurement.reason can contain raw upstream state.
_SOC_WARNINGS = {
    SocStatus.IMPLAUSIBLE: "SoC disagrees with battery energy flow",
    SocStatus.DISAGREEMENT: "SoC sources disagree",
    SocStatus.READ_FAILED: "SoC read from Home Assistant failed",
    SocStatus.UNAVAILABLE: "SoC sensor unavailable",
    SocStatus.MALFORMED: "SoC state is not a number",
    SocStatus.NOT_FINITE: "SoC state is not finite",
    SocStatus.OUT_OF_RANGE: "SoC outside 0-100%",
    SocStatus.REPORT_TIME_UNUSABLE: "SoC last_reported is missing or unusable",
    SocStatus.REPORT_TIME_FUTURE: "SoC last_reported is in the future",
    SocStatus.STALE: "SoC report is stale",
    SocStatus.UNCHANGED_TOO_LONG: "SoC unchanged beyond the maximum age despite a live source",
}


_SOC_MASKED = "SoC is not trusted, so the plan's figures are hidden."
_LIMITS_SOURCE = {
    "legacy": ("legacy", "Legacy settings"),
    "native": ("native", "Native limits"),
    "native (preview only)": ("preview", "Native preview"),
    "other": ("other", "Other limits source"),
}


def household_instant(value: datetime | None, tz: tzinfo | None) -> str | None:
    """Use the household offset (including the fold) for timeline instants."""
    return value.astimezone(UTC).astimezone(tz or UTC).isoformat() if value else None


@dataclass(frozen=True)
class WhyLimits:
    charge_kw: float
    discharge_kw: float
    import_kw: float
    site_export_kw: float


@dataclass(frozen=True)
class WhyAllocation:
    inverter_id: str | None
    charge_a: float | None


@dataclass(frozen=True)
class WhyPreview:
    limits_source: str
    effective_limits: WhyLimits | None
    inverter_allocations: tuple[WhyAllocation, ...]
    target_soc: float | None
    reason: str | None
    note: str


@dataclass(frozen=True)
class WhyExportSkip:
    at: str
    reason: str


@dataclass(frozen=True)
class WhyReason:
    # The field (or group of fields) this sentence explains. Repeatable for skips.
    code: str
    sentence: str


@dataclass(frozen=True)
class WhyAnnotation:
    at: str
    code: str
    sentence: str


@dataclass(frozen=True)
class PlanWhy:
    summary: str
    soc_trusted: bool
    soc_reason: str | None
    limits_source: str
    effective_limits: WhyLimits | None
    inverter_allocations: tuple[WhyAllocation, ...]
    limits_preview: WhyPreview | None
    export_soc_needed_pct: float | None
    export_soc_needed_at: str | None
    export_skips: tuple[WhyExportSkip, ...]
    pre_window_drain_kwh: float | None
    dispatch_ev_kwh: float | None
    shortfall_before_window_kwh: float | None
    shortfall_after_window_kwh: float | None
    run_out_before_window_at: str | None
    run_out_after_window_at: str | None
    forecast_note: str
    forecast_sentence: str | None
    reasons: tuple[WhyReason, ...]
    annotations: tuple[WhyAnnotation, ...]

    def log_safe(self) -> PlanWhy:
        allocations = tuple(replace(a, inverter_id=None) for a in self.inverter_allocations)
        preview = self.limits_preview
        if preview is not None:
            preview = replace(preview, inverter_allocations=tuple(
                replace(a, inverter_id=None) for a in preview.inverter_allocations
            ))
        sentences = {
            "hardware_limit_reason": "Charging limited by hardware.",
            "inverter_allocations": _allocation_sentence(allocations),
            "preview_allocation": _allocation_sentence(preview.inverter_allocations, preview=True)
            if preview else "",
        }
        return replace(
            self, inverter_allocations=allocations, limits_preview=preview,
            reasons=tuple(replace(r, sentence=sentences[r.code]) if r.code in sentences else r
                          for r in self.reasons),
        )


def _why_limits(limits: EffectiveLimits | None) -> WhyLimits | None:
    if limits is None or not limits.banks or not limits.connections:
        return None
    bank, connection = limits.banks[0], limits.connections[0]
    return WhyLimits(bank.charge_kw, bank.discharge_kw, connection.import_kw,
                     connection.site_export_kw)


def _limits_sentence(limits: WhyLimits, source: str, label: str) -> str:
    return (
        f"{label}: {source}; charge {limits.charge_kw:.2f} kW DC; "
        f"discharge {limits.discharge_kw:.2f} kW; import {limits.import_kw:.2f} kW; "
        f"site export {limits.site_export_kw:.2f} kW."
    )


def _why_allocations(plan: ChargePlan, trusted: bool) -> tuple[WhyAllocation, ...]:
    return tuple(WhyAllocation(a.inverter_id, a.charge_a) for a in plan.inverter_allocations
                 ) if trusted else ()


def _allocation_sentence(allocations: tuple[WhyAllocation, ...], *, preview: bool = False) -> str:
    label = "Preview charge allocation" if preview else "Charge allocation"
    shares = []
    for allocation in allocations:
        share = (f"{allocation.charge_a:g} A" if allocation.charge_a is not None
                 else "no charge command")
        shares.append(f"{allocation.inverter_id} {share}" if allocation.inverter_id else share)
    count = ""
    if allocations and allocations[0].inverter_id is None:
        noun = "inverter" if len(allocations) == 1 else "inverters"
        count = f"{len(allocations)} {noun}: "
    return f"{label}: {count}{', '.join(shares)}."


def _charge_sentence(plan: ChargePlan) -> str:
    if plan.balancing_reaches_full is False:
        # A rounded 99.96% target must not read as a promise of 100%.
        return f"Charge the house battery with {plan.required_kwh:.2f} kWh towards full."
    return (f"Charge the house battery with {plan.required_kwh:.2f} kWh "
            f"to reach {plan.target_soc:.0f}% SoC.")


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_BALANCING_CADENCE = "A balancing charge normally comes due every 8th night."


def _balancing_sentence(plan: ChargePlan, inputs: PlannerInputs | None) -> str | None:
    if not plan.balancing_due or inputs is None or inputs.balancing_reference_at is None:
        return None
    now = inputs.now
    reference = inputs.balancing_reference_at
    tz = (now.tzinfo if now is not None else None) or UTC
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=tz)
    last_full = inputs.balancing_reference_is_full
    if last_full and now is not None:
        # Correct for clock offsets without converting either date, which can overflow.
        elapsed = (now.replace(tzinfo=None) - reference.replace(tzinfo=None)
                   + (reference.utcoffset() or timedelta(0)) - (now.utcoffset() or timedelta(0)))
        days = elapsed.days
        reason = f"last full charge {days} {'day' if days == 1 else 'days'} ago"
    else:
        try:
            local = reference.astimezone(tz)
        except OverflowError:
            reason = "last full charge on record" if last_full else "no full charge on record"
        else:
            date = f"{local.day} {_MONTHS[local.month - 1]}"
            reason = (f"last full charge on {date}" if last_full
                      else f"no full charge seen since {date}")

    if plan.required_kwh > 0:
        detail = _charge_sentence(plan) + (
            " The extra energy the battery takes at the top is unknown and not costed."
        )
    elif plan.charge_intent.balancing_current:
        detail = ("No energy is needed, but the plan requests charging current until the window "
                  "ends so the battery can finish charging. The extra energy is unknown and not "
                  "costed.")
    else:
        return (f"Balancing charge due ({reason}), but this plan can't run it. "
                f"It stays due and later plans try again. {_BALANCING_CADENCE}")
    sentence = f"Balancing charge: {reason}. {detail} {_BALANCING_CADENCE}"
    if plan.balancing_reaches_full is False:
        sentence += (" This window isn't forecast to reach full; "
                     "unless a full charge is recorded, it stays due.")
    return sentence


def build_plan_why(
    plan: ChargePlan, tz: tzinfo | None = None, *, inputs: PlannerInputs | None = None,
) -> PlanWhy:
    """Explain the final plan, copying only display fields; never size a plan here."""
    trusted = plan.soc.ok
    reasons: list[WhyReason] = []
    annotations: list[WhyAnnotation] = []

    def fact(code: str, sentence: str | None, at: str | None = None) -> None:
        if sentence is not None:
            reasons.append(WhyReason(code, sentence))
            if at is not None:
                annotations.append(WhyAnnotation(at, code, sentence))

    def instant(at: datetime | None) -> str | None:
        return household_instant(at, tz)

    def clock(at: str) -> str:
        return datetime.fromisoformat(at).strftime("%H:%M")

    source, source_label = _LIMITS_SOURCE.get(plan.limits_source, _LIMITS_SOURCE["other"])
    limits = _why_limits(plan.effective_limits)
    if limits is not None:
        fact("effective_limits", _limits_sentence(limits, source_label, "Effective limits"))
    allocations = _why_allocations(plan, trusted)
    if allocations:
        fact("inverter_allocations", _allocation_sentence(allocations))
    fact("limits_reason", plan.limits_reason)
    advisory = plan.reserve_advisory if trusted else None
    if trusted:
        fact("hardware_limit_reason", plan.hardware_limit_reason)
        fact("reserve_limit_reason", plan.reserve_limit_reason)
        fact("reserve_advisory", advisory)

    preview = None
    if (alternative := plan.limits_preview) is not None:
        preview_trusted = trusted and alternative.soc.ok
        preview_source, preview_label = _LIMITS_SOURCE["native (preview only)"]
        preview = WhyPreview(
            preview_source, _why_limits(alternative.effective_limits),
            _why_allocations(alternative, preview_trusted),
            alternative.target_soc if preview_trusted else None, alternative.limits_reason,
            "The native preview is for display only; it is not applied.",
        )
        fact("limits_preview", preview.note)
        if preview.effective_limits is not None:
            fact("preview_limits", _limits_sentence(
                preview.effective_limits, preview_label, "Preview limits",
            ))
        if preview.inverter_allocations:
            fact("preview_allocation", _allocation_sentence(preview.inverter_allocations,
                                                            preview=True))
        fact("preview_target", f"Preview target: {preview.target_soc:.0f}% SoC."
             if preview.target_soc is not None else _SOC_MASKED)
        fact("preview_reason", preview.reason)

    dispatch_ev_kwh = plan.dispatch_ev_kwh
    drain = (plan.pre_window_drain_kwh or None) if trusted else None
    export_pct = plan.export_soc_needed_pct if trusted else None
    export_at = instant(plan.export_soc_needed_at) if trusted else None
    skips: tuple[WhyExportSkip, ...] = ()
    before, after, out_before, out_after = None, None, None, None
    summary = _SOC_MASKED
    forecast_note = _SOC_MASKED
    forecast_sentence = None
    if trusted:
        summary = ("This plan schedules charging in the main charge window."
                   if plan.required_kwh > 0 else "This plan needs no charge in the main window.")
        balancing = _balancing_sentence(plan, inputs)
        if balancing is not None:
            fact("balancing", balancing, instant(plan.charge_intent.window_start_at))
            if plan.required_kwh == 0 and plan.charge_intent.balancing_current:
                summary = (
                    "This plan requests charging current in the main window for a balancing charge."
                )
        elif plan.required_kwh > 0:
            # Without inputs (a published tool's own plan) there is no balancing wording.
            fact("charge_target", _charge_sentence(plan),
                 instant(plan.charge_intent.window_start_at))
        if plan.limits_reason is not None:
            summary = "This plan cannot schedule charging under the available limits."
        elif plan.charge_intent.export is not None:
            summary = "This plan schedules paid export from the house battery."
        elif plan.shortfall_before_window_kwh > 0:
            summary = "The forecast shows a shortfall before the charge window."
        elif plan.shortfall_after_window_kwh > 0:
            summary = "The forecast shows a shortfall after the charge window."
        forecast_note = (
            "These figures are forecasts for the plan horizon, not measured costs."
            if plan.planned_cost is not None else "There is no cost forecast for this plan."
        )
        if plan.planned_cost is not None and plan.baseline_cost is not None:
            forecast_sentence = (
                f"Forecast for this plan: £{plan.planned_cost:.2f} "
                f"(£{plan.baseline_cost:.2f} without battery)."
            )
            if plan.export_revenue is not None and plan.export_revenue > 0:
                forecast_sentence += f" Includes £{plan.export_revenue:.2f} export revenue."
        export = plan.charge_intent.export
        fact("export_funding", plan.export_funding,
             instant(export.window_start) if export else None)
        if export_pct is not None and export_at is not None:
            sentence = f"The export event needs {export_pct:.0f}% SoC at {clock(export_at)}"
            sentence += (" — more than a full battery can fund." if export_pct > 100 else ".")
            fact("export_soc_needed", sentence, export_at)
        skips = tuple(WhyExportSkip(at, skip.reason) for skip in plan.export_skips
                      if (at := instant(skip.start)) is not None)
        for skip in skips:
            fact("export_skips", f"{clock(skip.at)} — {skip.reason}", skip.at)
        if drain is not None:
            fact("pre_window_drain_kwh", f"Expected drain before charging: {drain:.2f} kWh; "
                 f"net usable energy at the window start: {plan.usable_now_kwh - drain:.2f} kWh.",
                 instant(plan.charge_intent.window_start_at))
        before = plan.shortfall_before_window_kwh or None
        after = plan.shortfall_after_window_kwh or None
        out_before = instant(plan.run_out_before_window_at)
        out_after = instant(plan.run_out_after_window_at)
        for side, kwh, at in (("before", before, out_before), ("after", after, out_after)):
            if kwh is not None or at is not None:
                parts = []
                if at is not None:
                    parts.append(f"The battery is forecast to reach minimum SoC at {clock(at)} "
                                 f"{side} the charge window.")
                if kwh is not None:
                    parts.append(f"Forecast shortfall {side} the charge window: {kwh:.2f} kWh.")
                fact(f"shortfall_{side}_window", " ".join(parts), at)
    else:
        # Anchor a single generic marker at the observation, never at a derived run-out.
        at = instant(plan.soc.observed_at)
        fact("soc_masked", _SOC_MASKED, at)

    if dispatch_ev_kwh is not None:
        fact("dispatch_ev_kwh",
             f"EV dispatch energy: {dispatch_ev_kwh:.2f} kWh planned by Octopus.")
    annotations.sort(key=lambda item: datetime.fromisoformat(item.at))
    return PlanWhy(
        summary=summary,
        soc_trusted=trusted,
        soc_reason=(None if trusted
                    else _SOC_WARNINGS.get(plan.soc.status, "SoC reading not trusted")),
        limits_source=source,
        effective_limits=limits,
        inverter_allocations=allocations,
        limits_preview=preview,
        export_soc_needed_pct=export_pct,
        export_soc_needed_at=export_at,
        export_skips=skips,
        pre_window_drain_kwh=drain,
        dispatch_ev_kwh=dispatch_ev_kwh,
        shortfall_before_window_kwh=before,
        shortfall_after_window_kwh=after,
        run_out_before_window_at=out_before,
        run_out_after_window_at=out_after,
        forecast_note=forecast_note,
        forecast_sentence=forecast_sentence,
        reasons=tuple(reasons),
        annotations=tuple(annotations),
    )


def _slots(
    plan: ChargePlan, cfg: PlannerConfig, inputs: PlannerInputs, schedule: TariffSchedule,
) -> tuple[PlanSlot, ...] | None:
    if inputs.load_slots is None:
        return None
    geometry = inputs.geometry_for(cfg)
    if geometry is None or geometry.horizon_start.tzinfo is None:
        return ()  # Clockless legacy inputs have no absolute instants to display.
    n = len(inputs.load_slots)
    if (
        len(geometry.slot_starts) != n or len(schedule.prices) != n
        or len(schedule.cheap_fracs) != n or len(schedule.export_prices) not in (0, n)
    ):
        return ()  # The view must never break planning on a horizon it can't align.
    # The planner zips solar against load non-strictly; a missing slot used no solar.
    solar = tuple(inputs.solar_slots or ())[:n] + (0.0,) * (n - len(inputs.solar_slots or ()))
    selected = plan.charge_intent.export.selected_slots if plan.charge_intent.export else ()
    exports = {at.astimezone(UTC) for at in selected}
    skips = {skip.start.astimezone(UTC) for skip in plan.export_skips}
    # Naive hold bounds are read on the household clock, as ChargeIntent does.
    clock = inputs.now or geometry.horizon_start
    event_rate = inputs.flexibility_event.rate_gbp_kwh if inputs.flexibility_event else 0.0
    result = []
    for i, at in enumerate(geometry.slot_starts):
        start = at.astimezone(UTC)
        end = start + timedelta(minutes=30)
        remaining = geometry.slot0_remaining_frac if i == 0 else 1.0
        lo = end - timedelta(minutes=30 * remaining)
        actions: list[Action] = []
        if plan.soc.ok:
            # A positive purchase is spread over the remaining window, not
            # over the tariff's cheap set (which can include daytime dispatch).
            if plan.required_kwh > 0 and max(
                lo, geometry.window_start.astimezone(UTC)
            ) < min(end, geometry.window_end.astimezone(UTC)):
                actions.append("charge")
        if plan.soc.ok and any(
            not p.refused and p.slot_range[0] <= i < p.slot_range[1]
            for p in plan.daytime_purchases
        ):
            if "charge" not in actions:
                actions.append("charge")
        if any(
            align(a, clock).astimezone(UTC) < end and lo < align(b, clock).astimezone(UTC)
            for a, b in plan.charge_intent.holds
        ):
            actions.append("hold")
        if plan.soc.ok:
            if start in exports:
                actions.append("export")
            if start in skips:
                actions.append("skip")
        known = inputs.solar_slots_known is None or (
            i < len(inputs.solar_slots_known) and inputs.solar_slots_known[i]
        )
        result.append(PlanSlot(
            start=start, import_price=schedule.prices[i],
            # As the planner prices paid export: the schedule overlay, else the event rate.
            export_price=(schedule.export_prices[i] if schedule.export_prices
                          else event_rate if start in exports else schedule.export_rate),
            cheap_frac=schedule.cheap_fracs[i], load_kwh=inputs.load_slots[i] * remaining,
            solar_kwh=solar[i] * cfg.solar_haircut_k * remaining if known else None,
            solar_raw_kwh=solar[i] * remaining if known else None, actions=tuple(actions),
        ))
    return tuple(result)


def ev_hold_line(now: datetime | None) -> PlanLine:
    """Describe the recorded observation, never a control input or scheduled end."""
    start = now.astimezone(UTC) if now is not None and now.tzinfo is not None else None
    return PlanLine("hold", start, None,
                    "Hold the house battery while an EV hold is active.")


def _lines(plan: ChargePlan, cfg: PlannerConfig, inputs: PlannerInputs) -> tuple[PlanLine, ...]:
    geometry = inputs.geometry_for(cfg)
    absolute = (plan.model == "slots" and geometry is not None
                and geometry.horizon_start.tzinfo is not None)
    clock = inputs.now or (geometry.horizon_start if geometry is not None else None)

    def instant(at: datetime | None) -> datetime | None:
        if at is None or clock is None or clock.tzinfo is None:
            return None
        return align(at, clock).astimezone(UTC)

    now = instant(clock)

    rows: list[PlanLine] = []
    for a, b in plan.charge_intent.holds:
        start, end = instant(a), instant(b)
        if now is not None and end is not None and end <= now:
            continue
        if start is not None and now is not None:
            start = max(start, now)
        rows.append(PlanLine("hold", start, end,
                              "Hold the house battery during a smart-charge dispatch."))
    if not plan.soc.ok:
        rows.append(PlanLine("warning", None, None,
                              _SOC_WARNINGS.get(plan.soc.status, "SoC reading not trusted")))
    else:
        balancing = _balancing_sentence(plan, inputs)
        if plan.required_kwh > 0 or balancing is not None:
            start = instant(geometry.window_start) if absolute and geometry else None
            end = instant(geometry.window_end) if absolute and geometry else None
            if start is not None and now is not None:
                start = max(start, now)
            if start is None or end is None or start < end:
                if plan.required_kwh > 0 or plan.charge_intent.balancing_current:
                    rows.append(PlanLine("charge", start, end,
                                         balancing or _charge_sentence(plan), plan.required_kwh))
                elif balancing is not None:
                    rows.append(PlanLine("skip", start, end, balancing))
        for purchase in plan.daytime_purchases:
            start = max(purchase.start, now) if now is not None else purchase.start
            if purchase.refused:
                rows.append(PlanLine("warning", start, purchase.end, purchase.reason))
            else:
                rows.append(PlanLine("charge", start, purchase.end, purchase.reason,
                                      purchase.energy_kwh))
        for reservation in plan.reservations:
            target = instant(reservation.target_time)
            if target is None and absolute and geometry is not None:
                if 0 <= reservation.target_slot < len(geometry.slot_starts):
                    target = instant(geometry.slot_starts[reservation.target_slot])
            if target is not None and now is not None and target <= now:
                continue  # its obligation has already fallen due
            rows.append(PlanLine("reserve", now if target is not None else None, target,
                                  reservation.reason, reservation.energy_kwh))
        export = plan.charge_intent.export
        if export is not None and len(export.selected_slots) == len(export.slot_export_kw):
            for at, kw in zip(export.selected_slots, export.slot_export_kw, strict=True):
                start = instant(at)
                end = start + timedelta(minutes=30) if start is not None else None
                if start is not None and now is not None:
                    start = max(start, now)
                if start is not None and end is not None and start >= end:
                    continue
                hours = (end - start).total_seconds() / 3600 if start and end else 0.5
                kwh = kw * hours
                rows.append(PlanLine("export", start, end,
                                      f"Export {kwh:.2f} kWh from the house battery.", kwh))
        for skip in plan.export_skips:
            start = instant(skip.start)
            end = start + timedelta(minutes=30) if start else None
            if start is not None and now is not None:
                start = max(start, now)
            if start is None or end is None or start < end:
                rows.append(PlanLine("skip", start, end, skip.reason))
    kinds = ("warning", "charge", "hold", "reserve", "export", "skip")
    folded: list[PlanLine] = []
    for kind in kinds:
        group = sorted((line for line in rows if line.kind == kind),
                       key=lambda line: line.start or datetime.max.replace(tzinfo=UTC))
        for line in group:
            previous = folded[-1] if folded and folded[-1].kind == kind else None
            adjacent = (previous is not None and previous.end is not None
                        and previous.end == line.start)
            merge = (kind == "export" or kind in ("skip", "hold")
                     and previous is not None and previous.text == line.text)
            if adjacent and merge and previous is not None:
                kwh = (previous.kwh or 0) + (line.kwh or 0)
                text = (f"Export {kwh:.2f} kWh from the house battery." if kind == "export"
                        else line.text)
                folded[-1] = PlanLine(line.kind, previous.start, line.end, text,
                                      kwh if line.kwh is not None else None)
            else:
                folded.append(line)
    return tuple(sorted(folded, key=lambda line: (
        line.kind != "warning", line.start or datetime.max.replace(tzinfo=UTC),
        kinds.index(line.kind),
    )))


def build_plan_view(
    plan: ChargePlan, cfg: PlannerConfig, inputs: PlannerInputs, schedule: TariffSchedule,
    soc: tuple[SocPoint, ...] = (),
) -> PlanView:
    """Describe the computed numbers without changing the control contract."""
    trusted = plan.soc.ok
    return PlanView(
        headline=Headline(
            soc_now=plan.soc_now if trusted else None,
            target_soc=plan.target_soc if trusted else None,
            required_kwh=plan.required_kwh if trusted else None,
            min_soc=cfg.min_soc,
            capacity_kwh=plan.capacity_kwh,
        ),
        costs=Costs(
            planned=plan.planned_cost if trusted else None,
            baseline=plan.baseline_cost if trusted else None,
            export_revenue=plan.export_revenue if trusted else None,
        ),
        lines=_lines(plan, cfg, inputs),
        slots=_slots(plan, cfg, inputs, schedule),
        soc=(soc if trusted else ()) if plan.model == "slots" else None,
    )
