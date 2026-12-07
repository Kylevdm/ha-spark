"""The final plan's explanation is a masked, primitive display projection."""

import json
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from ha_spark.energy.models import ExportIntent, ExportSkip
from ha_spark.energy.plan_view import build_plan_why
from ha_spark.energy.report import format_plan
from ha_spark.energy.soc_integrity import SocStatus
from ha_spark.energy.topology import InverterAllocation, effective_limits
from tests.test_native_limits import single
from tests.test_report import _plan

AT = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
AFTER = AT + timedelta(hours=1)
LONDON = ZoneInfo("Europe/London")
MASKED = "SoC is not trusted, so the plan's figures are hidden."


def detailed_plan():
    limits = effective_limits(single())
    base = _plan()
    export = ExportIntent(
        event_identity=("private-event-id", AT, AFTER), window_start=AT, window_end=AFTER,
        planned_export_kw=3, dno_export_limit_kw=4, selected_slots=(AT,), slot_export_kw=(3,),
    )
    allocation = (InverterAllocation(inverter_id="owner-inverter", charge_a=43.21),)
    preview = replace(
        base, limits_source="native (preview only)", effective_limits=limits,
        inverter_allocations=allocation, target_soc=79.23,
        limits_reason="The accepted topology can only be previewed.",
    )
    return replace(
        base, effective_limits=limits, limits_source="native", inverter_allocations=allocation,
        limits_preview=preview, limits_reason="A fixed limits explanation.",
        hardware_limit_reason="Charging limited by hardware: owner-bank.",
        reserve_limit_reason="Charging limited by the major-load reserve.",
        reserve_advisory="Reserve canary: 124.56 kWh.",
        charge_intent=replace(base.charge_intent, export=export, window_start_at=AT),
        target_soc=81.23, required_kwh=12.34,
        planned_cost=21.43, baseline_cost=65.87, export_revenue=54.76,
        export_funding="Funded 19.87 kWh from the post-event reserve.",
        export_soc_needed_pct=97.86, export_soc_needed_at=AT,
        export_skips=(ExportSkip(AFTER, "Skipped paid slot: funding it would consume reserve."),),
        pre_window_drain_kwh=32.98, dispatch_ev_kwh=6.78,
        shortfall_before_window_kwh=14.32, shortfall_after_window_kwh=23.41,
        run_out_before_window_at=AT, run_out_after_window_at=AFTER,
    )


def test_why_explains_each_final_fact_with_household_instants():
    plan = detailed_plan()
    why = build_plan_why(plan, LONDON)
    assert why.soc_trusted and why.soc_reason is None
    assert why.limits_source == "native"
    assert why.effective_limits is not None
    assert asdict(why.effective_limits) == {
        "charge_kw": 2.08, "discharge_kw": 3.25, "import_kw": 19.2, "site_export_kw": 3.68,
    }
    assert [(a.inverter_id, a.charge_a) for a in why.inverter_allocations] == [
        ("owner-inverter", 43.21),
    ]
    assert why.limits_preview is not None
    assert why.limits_preview.target_soc == 79.23
    assert why.limits_preview.reason == plan.limits_preview.limits_reason
    assert why.limits_preview.note == "The native preview is for display only; it is not applied."
    assert why.limits_preview.effective_limits == why.effective_limits
    assert why.limits_preview.inverter_allocations == why.inverter_allocations
    assert why.pre_window_drain_kwh == 32.98
    assert why.dispatch_ev_kwh == 6.78
    assert why.shortfall_before_window_kwh == 14.32 and why.shortfall_after_window_kwh == 23.41
    assert why.run_out_before_window_at == "2026-10-25T01:30:00+01:00"
    assert why.run_out_after_window_at == "2026-10-25T01:30:00+00:00"
    assert why.export_soc_needed_pct == 97.86
    assert why.export_soc_needed_at == why.run_out_before_window_at
    assert why.export_skips[0].at == why.run_out_after_window_at
    assert why.export_skips[0].reason == plan.export_skips[0].reason
    reasons = {reason.code: reason.sentence for reason in why.reasons}
    for field in ("limits_reason", "hardware_limit_reason", "reserve_limit_reason",
                  "reserve_advisory", "export_funding"):
        assert reasons[field] == getattr(plan, field)
    assert "14.32 kWh" in reasons["shortfall_before_window"]
    assert "23.41 kWh" in reasons["shortfall_after_window"]
    assert "98% SoC at 01:30" in reasons["export_soc_needed"]
    assert "6.78 kWh" in reasons["dispatch_ev_kwh"]
    assert "32.98 kWh" in reasons["pre_window_drain_kwh"]
    assert all(annotation.sentence == reasons[annotation.code] for annotation in why.annotations)
    times = [datetime.fromisoformat(annotation.at) for annotation in why.annotations]
    assert times == sorted(times)
    assert why.summary == "This plan cannot schedule charging under the available limits."
    encoded = json.dumps(asdict(why), allow_nan=False)
    assert "private-event-id" not in encoded
    decoded = json.loads(encoded)
    assert decoded["limits_preview"].keys() == {
        "limits_source", "effective_limits", "inverter_allocations", "target_soc", "reason", "note",
    }
    assert json.loads(json.dumps(decoded, allow_nan=False)) == decoded
    safe = json.dumps(asdict(why.log_safe()), allow_nan=False)
    assert "owner-" not in safe
    assert "Charging limited by hardware." in safe
    assert "43.21 A" in safe


def test_untrusted_why_and_report_do_not_serialize_derived_canaries():
    plan = detailed_plan()
    soc = replace(plan.soc, status=SocStatus.MALFORMED, raw_state="private upstream canary",
                  observed_at=AT - timedelta(hours=4))
    plan = replace(plan, soc=soc)
    # Deliberately leave a trusted preview and nonzero derived values on the failed plan.
    why = build_plan_why(plan, LONDON)
    assert not why.soc_trusted
    assert why.summary == why.forecast_note == MASKED
    assert why.forecast_sentence is None
    assert why.soc_reason == "SoC state is not a number"
    assert why.limits_preview is not None and why.limits_preview.target_soc is None
    assert not why.inverter_allocations and not why.limits_preview.inverter_allocations
    assert why.export_skips == ()
    assert why.export_soc_needed_pct is why.export_soc_needed_at is None
    assert why.run_out_before_window_at is why.run_out_after_window_at is None
    assert why.shortfall_before_window_kwh is why.shortfall_after_window_kwh is None
    assert why.pre_window_drain_kwh is None and why.dispatch_ev_kwh == 6.78
    assert [(a.code, a.sentence) for a in why.annotations] == [("soc_masked", MASKED)]
    reasons = {reason.code: reason.sentence for reason in why.reasons}
    assert reasons["preview_target"] == reasons["soc_masked"] == MASKED
    assert "reserve_advisory" not in reasons and "export_funding" not in reasons
    raw = json.dumps(asdict(why), allow_nan=False) + format_plan(plan, "test", why=why)
    for canary in (
        "81.23", "79.23", "81%", "79%", "21.43", "65.87", "54.76", "124.56", "97.86", "98%",
        "14.32", "23.41", "12.34", "32.98", "19.87", "43.21", "01:30", soc.raw_state,
    ):
        assert canary not in raw


@pytest.mark.parametrize(("source", "code"), [
    ("legacy", "legacy"), ("native", "native"), ("native (preview only)", "preview"),
    ("unavailable", "other"), ("future-private-source", "other"),
])
def test_limits_source_is_a_closed_code_table(source, code):
    why = build_plan_why(replace(_plan(), limits_source=source))
    assert why.limits_source == code
    assert "future-private-source" not in json.dumps(asdict(why))
    assert why.inverter_allocations == ()
    assert why.shortfall_before_window_kwh is why.shortfall_after_window_kwh is None
