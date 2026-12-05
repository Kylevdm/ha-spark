"""Human-readable rendering of a ChargePlan and its shared explanation."""

from __future__ import annotations

from datetime import date, time, tzinfo

from ha_spark.energy.models import ChargePlan
from ha_spark.energy.plan_view import PlanWhy, build_plan_why


def _fmt(t: time) -> str:
    return f"{t.hour:02d}:{t.minute:02d}"


def format_plan(
    plan: ChargePlan,
    load_source: str,
    forecast_date: date | None = None,
    tz: tzinfo | None = None,
    *, why: PlanWhy | None = None, for_logging: bool = False, native_soc_preview: bool = False,
    for_published_tool: bool = False,
) -> str:
    """Render a run's explanation alongside the existing forecast and charge details.

    ``forecast_date`` names the served day (#397); ``tz`` is the household zone.
    ``for_logging`` removes owner-entered limit ids. ``native_soc_preview`` hides
    the numeric fallback when the CLI has no snapshot. Published tools keep
    their existing fact scope; they do not gain preview allocations or run-out details.
    """
    why = why if why is not None else build_plan_why(plan, tz)
    if for_logging:
        why = why.log_safe()

    solar = f"{plan.solar_kwh:.2f} kWh"
    if abs(plan.effective_solar_kwh - plan.solar_kwh) > 1e-9:
        solar += f" (haircut -> {plan.effective_solar_kwh:.2f})"

    soc = ("unavailable in this preview" if native_soc_preview else
           why.soc_reason or (f"{plan.soc_now:.0f}%" if why.soc_trusted else "—"))
    served = f" for {forecast_date:%a %d %b}" if forecast_date is not None else ""
    solar_label = "Solar forecast" if forecast_date is not None else "Solar tomorrow"
    lines = [
        "Charge plan:",
        f"  SoC now            {soc}",
        f"  {solar_label}     {solar}{served}",
        f"  Home load forecast {plan.load_kwh:.2f} kWh{served}  ({load_source})",
    ]
    if plan.cheap_covered_kwh > 0:
        lines.append(f"  Cheap-covered load {plan.cheap_covered_kwh:.2f} kWh (daytime dispatch)")
    if plan.expensive_load_kwh is not None:
        lines.append(f"  Peak-slot load     {plan.expensive_load_kwh:.2f} kWh (after solar)")
    if plan.slot_prices:
        lo, hi = min(plan.slot_prices), max(plan.slot_prices)
        cheap = sum(1 for p in plan.slot_prices if p <= lo + 1e-9)
        lines.append(
            f"  Slot import price  £{lo:.3f}–£{hi:.3f}/kWh  "
            f"({cheap}/{len(plan.slot_prices)} slots cheap)"
        )
    if why.soc_trusted:
        if plan.reservations:
            lines.append("  Reservations:")
            for reservation in plan.reservations:
                lines.append(
                    f"    {reservation.name}  {reservation.energy_kwh:.2f} kWh  "
                    f"— {reservation.reason}"
                )
        if (export := plan.charge_intent.export) is not None:
            start, end = export.window_start, export.window_end
            if tz is not None:
                start, end = start.astimezone(tz), end.astimezone(tz)
            lines.append(
                f"  Paid export       {_fmt(start.time())}-{_fmt(end.time())}  "
                f"{export.planned_export_kw:.2f} kW planned "
                f"(DNO limit {export.dno_export_limit_kw:.2f} kW; "
                f"{len(export.selected_slots)} complete slots)"
            )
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
        lines += [
            f"  Usable now         {plan.usable_now_kwh:.2f} kWh",
            f"  Energy deficit     {deficit}",
            f"  Required charge    {required}",
        ]
        if plan.daytime_purchases:
            lines.append("  Daytime purchases:")
            for purchase in sorted(plan.daytime_purchases, key=lambda p: p.start):
                lines.append(f"    {purchase.reason}")
        lines.append(
            f"  Charge to          {plan.target_soc:.0f}%  over the "
            f"{plan.window_hours:.1f} h window "
            f"({_fmt(plan.charge_intent.window_start)}-{_fmt(plan.charge_intent.window_end)})"
        )
    lines.append(f"  EV                 {'charging' if plan.ev_charging else 'not charging'}")
    if why.forecast_sentence is not None:
        lines.append(f"  {why.forecast_sentence}")
    if why.soc_trusted and plan.ha_template_needed is not None:
        lines.append(f"  HA template needs  {plan.ha_template_needed:.2f} kWh  (for comparison)")
    lines.extend(("  Why this plan:", f"    {why.summary}"))
    omitted = {"soc_masked", "charge_target"}  # already covered above
    if for_published_tool:
        omitted.update({"preview_allocation", "shortfall_before_window", "shortfall_after_window"})
    lines.extend(f"    {reason.sentence}" for reason in why.reasons if reason.code not in omitted)
    return "\n".join(lines)
