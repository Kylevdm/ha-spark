"""Balancing wording describes the overnight plan without changing its intent."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from ha_spark.energy.plan_view import PlanLine, WhyAnnotation, WhyReason, build_plan_why
from tests.test_planner import (
    _SAME_DAY_EVENT,
    _current_event_inputs,
    _same_day_cfg,
    _same_day_inputs,
    _soc_unavailable,
    cfg,
)
from tests.test_planner_balancing import DUE, WINDOW, _compute, _idle_inputs


def _assert_explanation(plan, inputs, line):
    why = build_plan_why(plan, inputs.now.tzinfo, inputs=inputs)
    assert not any(r.code == "charge_target" for r in why.reasons)
    assert [r for r in why.reasons if r.code == "balancing"] == [
        WhyReason("balancing", line.text),
    ]
    assert [a for a in why.annotations if a.code == "balancing"] == [
        WhyAnnotation(inputs.geometry.window_start.astimezone(inputs.now.tzinfo).isoformat(),
                      "balancing", line.text),
    ]
    return why


@pytest.mark.parametrize("last_full, reason", [
    (True, "last full charge 8 days ago"),
    (False, "no full charge seen since 3 Dec"),
])
def test_balancing_charge_line_uses_elapsed_days_or_household_date(last_full, reason):
    config = cfg()
    now = (WINDOW + timedelta(minutes=17)).astimezone(timezone(timedelta(hours=2)))
    reference = (DUE - timedelta(minutes=30) if last_full else
                 datetime(2025, 12, 2, 23, tzinfo=UTC))
    inputs = replace(_idle_inputs(now, config), balancing_reference_at=reference,
                     balancing_reference_is_full=last_full)
    plan = _compute(inputs, config)
    charge, = [line for line in plan.view.lines if line.kind == "charge"]
    assert charge == PlanLine(
        "charge", now.astimezone(UTC), inputs.geometry.window_end,
        f"Balancing charge: {reason}. Charge the house battery with "
        f"{plan.required_kwh:.2f} kWh to reach 100% SoC. The extra energy the battery takes "
        "at the top is unknown and not costed. A balancing charge normally comes due "
        "every 8th night.",
        plan.required_kwh,
    )
    _assert_explanation(plan, inputs, charge)
    other = _compute(replace(inputs, balancing_reference_is_full=not last_full), config)
    assert replace(other, view=plan.view) == plan


@pytest.mark.parametrize("last_full", [False, True], ids=["first-seen", "last-full"])
def test_extreme_balancing_reference_does_not_break_the_plan(last_full):
    config = cfg()
    now = WINDOW.astimezone(timezone(timedelta(hours=-5)))
    reference = datetime.min.replace(tzinfo=UTC)
    inputs = replace(_idle_inputs(now, config), balancing_reference_at=reference,
                     balancing_reference_is_full=last_full)
    plan = _compute(inputs, config)
    charge, = [line for line in plan.view.lines if line.kind == "charge"]
    reason = (f"last full charge {(WINDOW - reference).days} days ago" if last_full
              else "no full charge on record")
    assert charge.text.startswith(f"Balancing charge: {reason}.")
    _assert_explanation(plan, inputs, charge)


def test_balancing_at_full_still_has_a_zero_kwh_charge_line():
    config = cfg()
    now = WINDOW + timedelta(minutes=17)
    inputs = replace(_idle_inputs(now, config, 100), balancing_reference_at=DUE,
                     balancing_reference_is_full=True)
    plan = _compute(inputs, config)
    charge, = [line for line in plan.view.lines if line.kind == "charge"]
    assert charge == PlanLine(
        "charge", now, inputs.geometry.window_end,
        "Balancing charge: last full charge 8 days ago. No energy is needed, but the plan "
        "requests charging current until the window ends so the battery can finish charging. "
        "The extra energy is unknown and not costed. A balancing charge normally comes due "
        "every 8th night.", 0.0,
    )
    assert _assert_explanation(plan, inputs, charge).summary == (
        "This plan requests charging current in the main window for a balancing charge."
    )
    short = replace(plan, shortfall_after_window_kwh=1.0)
    assert build_plan_why(short, inputs=inputs).summary == (
        "The forecast shows a shortfall after the charge window."
    )


def test_balancing_charge_line_explains_short_window_without_promising_full():
    config = cfg(capacity_kwh=10, voltage_v=50, max_current_a=40)
    now = WINDOW + timedelta(hours=5, minutes=45)
    inputs = replace(_idle_inputs(now, config, soc=94.96), balancing_reference_at=DUE)
    plan = _compute(inputs, config)
    assert plan.target_soc == pytest.approx(99.96)
    assert plan.balancing_reaches_full is False
    charge, = [line for line in plan.view.lines if line.kind == "charge"]
    assert f"Charge the house battery with {plan.required_kwh:.2f} kWh towards full." in charge.text
    assert "100%" not in charge.text
    # A published tool's plan has no inputs: the plain charge target still avoids 100%.
    target, = [r for r in build_plan_why(plan).reasons if r.code == "charge_target"]
    assert target.sentence.endswith("kWh towards full.")
    assert charge.text.endswith(
        "This window isn't forecast to reach full; unless a full charge is recorded, it stays due."
    )
    _assert_explanation(plan, inputs, charge)


def test_export_overlap_has_a_balancing_skip_line():
    config = _same_day_cfg()
    event = replace(_SAME_DAY_EVENT, start=datetime(2026, 6, 8, 23, tzinfo=UTC),
                    end=datetime(2026, 6, 9, 0, tzinfo=UTC))
    inputs = _current_event_inputs(
        _same_day_inputs(soc_now=60, now=event.start - timedelta(minutes=30), event=event), config,
    )
    reference = inputs.geometry.window_start - timedelta(days=8)
    inputs = replace(inputs, balancing_reference_at=reference, balancing_reference_is_full=True)
    plan = _compute(inputs, config)
    assert plan.charge_intent.export is not None
    assert not any(line.kind == "charge" for line in plan.view.lines)
    skip, = [line for line in plan.view.lines if line.text.startswith("Balancing charge due")]
    assert skip == PlanLine(
        "skip", inputs.geometry.window_start, inputs.geometry.window_end,
        "Balancing charge due (last full charge 7 days ago), but this plan can't run it. "
        "It stays due and later plans try again. A balancing charge normally comes due "
        "every 8th night.",
    )
    assert _assert_explanation(plan, inputs, skip).summary == (
        "This plan schedules paid export from the house battery."
    )


def test_untrusted_soc_masks_balancing():
    config = cfg()
    ordinary = replace(_idle_inputs(WINDOW, config), soc=_soc_unavailable())
    inputs = replace(ordinary, balancing_reference_at=DUE, balancing_reference_is_full=True)
    plan = _compute(inputs, config)
    baseline = _compute(ordinary, config)
    assert plan.balancing_due
    assert plan.view == baseline.view
    assert plan.view.headline.target_soc is plan.view.headline.required_kwh is None
    assert build_plan_why(plan, inputs=inputs) == build_plan_why(baseline, inputs=ordinary)


def test_not_due_leaves_lines_and_why_unchanged():
    config = cfg(strategy="fill")
    ordinary = _idle_inputs(WINDOW, config)
    inputs = replace(ordinary, balancing_reference_at=WINDOW - timedelta(days=6),
                     balancing_reference_is_full=True)
    plan = _compute(inputs, config)
    baseline = _compute(ordinary, config)
    assert not plan.balancing_due
    assert plan.view == baseline.view
    assert build_plan_why(plan, inputs=inputs) == build_plan_why(baseline, inputs=ordinary)
