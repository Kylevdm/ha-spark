"""Human-readable rendering of a ChargePlan."""

from __future__ import annotations

from datetime import date, datetime, time, tzinfo

from ha_spark.energy.models import ChargePlan
from ha_spark.energy.topology import InverterAllocation


def _fmt(t: time) -> str:
    return f"{t.hour:02d}:{t.minute:02d}"


def _allocation_share(allocation: InverterAllocation) -> str:
    if allocation.charge_a is None:
        return "no charge command"
    return f"{allocation.charge_a:g} A"


def format_plan(
    plan: ChargePlan,
    load_source: str,
    forecast_date: date | None = None,
    tz: tzinfo | None = None,
    *, for_logging: bool = False, native_soc_preview: bool = False,
) -> str:
    """Render the plan as an aligned, scannable block.

    ``forecast_date`` is the served day the load forecast targets (#397):
    naming it keeps a plan made at 01:00 from being read as "tomorrow's".
    ``tz`` is the household zone: horizon instants are UTC, so their clock
    times are shown in it. ``for_logging`` removes owner-entered limit ids.
    ``native_soc_preview`` hides the numeric fallback when the CLI has no snapshot.
    """

    def clock(t: datetime) -> time:
        return (t.astimezone(tz) if tz is not None else t).time()

    solar = f"{plan.solar_kwh:.2f} kWh"
    if abs(plan.effective_solar_kwh - plan.solar_kwh) > 1e-9:
        solar += f" (haircut -> {plan.effective_solar_kwh:.2f})"

    current_soc = "unavailable in this preview" if native_soc_preview else f"{plan.soc_now:.0f}%"
    soc = current_soc
    if not native_soc_preview and not plan.soc.ok:
        soc += f"  (untrusted: {plan.soc.reason})"

    served = f" for {forecast_date:%a %d %b}" if forecast_date is not None else ""
    solar_label = "Solar forecast" if forecast_date is not None else "Solar tomorrow"
    lines = [
        "Charge plan:",
        f"  SoC now            {soc}",
        f"  {solar_label}     {solar}{served}",
        f"  Home load forecast {plan.load_kwh:.2f} kWh{served}  ({load_source})",
    ]
    if plan.effective_limits is not None:
        bank = plan.effective_limits.banks[0]
        connection = plan.effective_limits.connections[0]
        lines.append(
            f"  Effective limits   {plan.limits_source}: charge {bank.charge_kw:.2f} kW DC; "
            f"discharge {bank.discharge_kw:.2f} kW; import {connection.import_kw:.2f} kW; "
            f"site export {connection.site_export_kw:.2f} kW"
        )
    if plan.inverter_allocations:
        shares = ", ".join(_allocation_share(a) for a in plan.inverter_allocations)
        if for_logging:  # owner-entered inverter ids never reach logs
            lines.append(
                f"  Charge allocation  {len(plan.inverter_allocations)} inverters: {shares}"
            )
        else:
            named = ", ".join(
                f"{a.inverter_id} {_allocation_share(a)}" for a in plan.inverter_allocations
            )
            lines.append(f"  Charge allocation  {named}")
    hardware_reason = plan.hardware_limit_reason
    if for_logging and hardware_reason is not None:
        hardware_reason = "Charging limited by hardware."
    for reason in (plan.limits_reason, hardware_reason,
                   plan.reserve_limit_reason, plan.reserve_advisory):
        if reason is not None:
            lines.append(f"  Limits             {reason}")
    preview = plan.limits_preview
    if preview is not None:
        if preview.effective_limits is not None:
            bank = preview.effective_limits.banks[0]
            connection = preview.effective_limits.connections[0]
            lines.append(
                f"  Preview limits     {preview.limits_source}: charge {bank.charge_kw:.2f} kW "
                f"DC; discharge {bank.discharge_kw:.2f} kW; import {connection.import_kw:.2f} kW; "
                f"site export {connection.site_export_kw:.2f} kW"
            )
        lines.append(
            f"  Preview target     {preview.target_soc:.0f}% (display only, not applied)"
        )
        if preview.limits_reason is not None:
            lines.append(f"  Limits             {preview.limits_reason}")
    if plan.cheap_covered_kwh > 0:
        lines.append(f"  Cheap-covered load {plan.cheap_covered_kwh:.2f} kWh (daytime dispatch)")
    if plan.expensive_load_kwh is not None:
        lines.append(
            f"  Peak-slot load     {plan.expensive_load_kwh:.2f} kWh (after solar)"
        )
    if plan.slot_prices:
        lo, hi = min(plan.slot_prices), max(plan.slot_prices)
        cheap = sum(1 for p in plan.slot_prices if p <= lo + 1e-9)
        lines.append(
            f"  Slot import price  £{lo:.3f}–£{hi:.3f}/kWh  "
            f"({cheap}/{len(plan.slot_prices)} slots cheap)"
        )
    if plan.reservations:
        lines.append("  Reservations:")
        for reservation in plan.reservations:
            lines.append(
                f"    {reservation.name}  {reservation.energy_kwh:.2f} kWh  "
                f"— {reservation.reason}"
            )
    if plan.charge_intent.export is not None:
        export = plan.charge_intent.export
        window = f"{_fmt(clock(export.window_start))}-{_fmt(clock(export.window_end))}"
        lines.append(
            f"  Paid export       {window}  "
            f"{export.planned_export_kw:.2f} kW planned "
            f"(DNO limit {export.dno_export_limit_kw:.2f} kW; "
            f"{len(export.selected_slots)} complete slots)"
        )
        if plan.export_funding is not None:
            lines.append(f"    {plan.export_funding}")
    if plan.export_skips:
        lines.append("  Skipped paid export slots:")
        if plan.export_soc_needed_pct is not None and plan.export_soc_needed_at is not None:
            suffix = (
                " — more than a full battery can fund"
                if plan.export_soc_needed_pct > 100.0
                else ""
            )
            lines.append(
                f"    Event needs {plan.export_soc_needed_pct:.0f}% SoC at "
                f"{_fmt(clock(plan.export_soc_needed_at))} (now {current_soc}){suffix}"
            )
        for skip in plan.export_skips:
            lines.append(f"    {_fmt(clock(skip.start))}  — {skip.reason}")
    deficit = f"{plan.deficit_kwh:.2f} kWh"
    if plan.buffer_pct > 0 and plan.deficit_kwh > 0:
        buffered = plan.deficit_kwh * (1.0 + plan.buffer_pct / 100.0)
        deficit += f"  (+{plan.buffer_pct:.0f}% buffer -> {buffered:.2f})"

    required = f"{plan.required_kwh:.2f} kWh"
    if plan.charge_funded_reservations and plan.strategy != "fill":
        names = ", ".join(reservation.name for reservation in plan.charge_funded_reservations)
        required += f"  (funds {names})"
    if plan.strategy == "fill":
        required += f"  (fill to {plan.target_soc:.0f}%)"
    if plan.charge_efficiency < 1 and plan.required_kwh > 0:
        buy = plan.required_kwh / plan.charge_efficiency
        required += f"  (buy {buy:.2f} @ {plan.charge_efficiency:.0%} eff)"

    usable = f"{plan.usable_now_kwh:.2f} kWh"
    if plan.pre_window_drain_kwh > 0:
        at_window = plan.usable_now_kwh - plan.pre_window_drain_kwh
        usable += (
            f"  (-{plan.pre_window_drain_kwh:.2f} by window start -> {at_window:.2f})"
        )

    lines += [
        f"  Usable now         {usable}",
        f"  Energy deficit     {deficit}",
        f"  Required charge    {required}",
    ]
    if plan.daytime_purchases:
        lines.append("  Daytime purchases:")
        for purchase in sorted(plan.daytime_purchases, key=lambda p: p.start):
            lines.append(f"    {purchase.reason}")
    lines += [
        f"  Charge to          {plan.target_soc:.0f}%  over the {plan.window_hours:.1f} h window "
        f"({_fmt(plan.charge_intent.window_start)}-{_fmt(plan.charge_intent.window_end)})",
        f"  EV                 {'charging' if plan.ev_charging else 'not charging'}",
    ]
    if plan.dispatch_ev_kwh is not None:
        lines.append(
            f"  EV dispatch energy {plan.dispatch_ev_kwh:.2f} kWh planned by Octopus"
        )
    if plan.baseline_cost is not None and plan.planned_cost is not None:
        saving = plan.baseline_cost - plan.planned_cost
        cost = (
            f"  Projected cost     £{plan.planned_cost:.2f}  "
            f"(vs £{plan.baseline_cost:.2f} without battery — saving £{saving:.2f})"
        )
        if plan.export_revenue is not None and plan.export_revenue > 0:
            cost += f"  (incl. export -£{plan.export_revenue:.2f})"
        lines.append(cost)
    if plan.ha_template_needed is not None:
        lines.append(f"  HA template needs  {plan.ha_template_needed:.2f} kWh  (for comparison)")
    return "\n".join(lines)
