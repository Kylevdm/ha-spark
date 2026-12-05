"""Tests for the plan report annotations."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time

from ha_spark.energy.models import (
    ChargeIntent,
    ChargePlan,
    DaytimePurchase,
    ExportIntent,
    ExportSkip,
    Reservation,
)
from ha_spark.energy.plan_view import WhyReason, build_plan_why
from ha_spark.energy.report import format_plan
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus
from ha_spark.energy.topology import InverterAllocation


def _soc(value: float) -> SocMeasurement:
    now = datetime.now(UTC)
    return SocMeasurement(
        status=SocStatus.OK,
        observed_at=now,
        value=value,
        raw_state=str(value),
        reported_at=now,
        age_s=0.0,
        max_age_s=600.0,
    )


def _plan(**kw: object) -> ChargePlan:
    base: dict[str, object] = dict(
        soc=_soc(69), capacity_kwh=26.88, solar_kwh=3.4, effective_solar_kwh=3.4,
        load_kwh=17.7, cheap_covered_kwh=0.0, usable_now_kwh=13.17,
        deficit_kwh=9.23, buffer_pct=20.0, required_kwh=0.0,
        target_soc=69, window_hours=6.0, ev_charging=False,
        ha_template_needed=None,
        charge_intent=ChargeIntent(
            target_soc_pct=69, soc=_soc(69), window_start=time(23, 30), window_end=time(5, 30)
        ),
    )
    base.update(kw)
    return ChargePlan(**base)  # type: ignore[arg-type]


def test_reserve_reason_and_advisory_in_report() -> None:
    reason = "Charging limited by the major-load reserve."
    advisory = "Major-load reserve exceeds supply room after forecast overnight base load."
    plan = _plan(reserve_limit_reason=reason, reserve_advisory=advisory)
    for logging in (False, True):
        report = format_plan(plan, "test", for_logging=logging)
        assert reason in report
        assert advisory in report


def test_hardware_limit_id_is_visible_but_never_in_log_rendering() -> None:
    plan = _plan(hardware_limit_reason="Charging limited by hardware: owner_bank.")
    assert "owner_bank" in format_plan(plan, "test")
    logged = format_plan(plan, "test", for_logging=True)
    assert "owner_bank" not in logged
    assert "Charging limited by hardware." in logged


def test_inverter_allocation_line_visible_but_ids_masked_in_log_rendering() -> None:
    plan = _plan(inverter_allocations=(
        InverterAllocation(inverter_id="owner_inverter", charge_a=44),
        InverterAllocation(inverter_id="annex_inverter", charge_a=None),
    ))
    out = format_plan(plan, "test")
    assert "Charge allocation: owner_inverter 44 A, annex_inverter no charge command." in out
    logged = format_plan(plan, "test", for_logging=True)
    assert "owner_inverter" not in logged
    assert "annex_inverter" not in logged
    assert "Charge allocation: 2 inverters: 44 A, no charge command." in logged


def test_no_charge_allocation_line_without_allocations() -> None:
    assert "Charge allocation" not in format_plan(_plan(), "test")


def test_fill_strategy_annotates_required_line() -> None:
    out = format_plan(_plan(strategy="fill", required_kwh=5.64, target_soc=90), "test")
    assert "5.64 kWh  (fill to 90%)" in out


def test_pre_window_drain_annotates_usable_line() -> None:
    out = format_plan(_plan(pre_window_drain_kwh=0.42), "test")
    assert "Usable now         13.17 kWh" in out
    assert "Expected drain before charging: 0.42 kWh" in out
    assert "net usable energy at the window start: 12.75 kWh" in out


def test_no_annotations_by_default() -> None:
    out = format_plan(_plan(), "test")
    assert "fill to" not in out
    assert "window start" not in out


def test_dispatch_ev_kwh_renders_when_present() -> None:
    out = format_plan(_plan(dispatch_ev_kwh=4.0), "test")
    assert "EV dispatch energy: 4.00 kWh planned by Octopus." in out


def test_dispatch_ev_kwh_omitted_when_none() -> None:
    assert "EV dispatch energy" not in format_plan(_plan(), "test")


def test_report_shows_target_and_window() -> None:
    out = format_plan(_plan(), "median")
    assert "Charge to" in out and "%" in out
    assert "Charge current" not in out


def test_report_names_the_concrete_integrity_reason() -> None:
    stale = SocMeasurement(
        status=SocStatus.STALE,
        observed_at=datetime.now(UTC),
        value=42.0,
        raw_state="42.0",
        reported_at=datetime.now(UTC),
        age_s=900.0,
        max_age_s=600.0,
    )
    out = format_plan(_plan(soc=stale), "test")

    assert "SoC is not trusted, so the plan's figures are hidden." in out
    assert "SoC report is stale" in out
    assert stale.reason not in out
    assert "900s" not in out and "600s" not in out
    assert "42%" not in out


def test_report_does_not_flag_a_trusted_soc() -> None:
    assert "untrusted" not in format_plan(_plan(), "test")


def test_report_renders_reservation_reason() -> None:
    reservation = Reservation(
        name="reach-next-cheap-slot",
        target_slot=48,
        energy_kwh=8.64,
        obligation_kind="reach-next-cheap-slot",
        reason="Reserving 8.64 kWh through the planning horizon because no cheap slot appears.",
    )
    out = format_plan(_plan(reservations=(reservation,)), "slot profile")

    assert "Reservations:" in out
    assert reservation.reason in out


def test_charge_funds_only_post_window_reservations() -> None:
    evening = Reservation(
        name="reach-charge-window", target_slot=2, energy_kwh=1,
        obligation_kind="reach-charge-window",
        reason="Reserving 1.00 kWh to cover forecast house load until the 23:30 charge window.",
    )
    daytime = Reservation(
        name="reach-next-cheap-slot", target_slot=50, energy_kwh=9,
        obligation_kind="reach-next-cheap-slot", reason="Reserving daytime energy.",
    )
    out = format_plan(
        _plan(
            reservations=(evening, daytime), charge_funded_reservations=(daytime,),
            pre_window_drain_kwh=1,
        ),
        "test",
    )

    assert evening.reason in out
    assert "Expected drain before charging: 1.00 kWh" in out
    assert "net usable energy at the window start: 12.17 kWh" in out
    assert "(funds reach-next-cheap-slot)" in out
    assert "(funds reach-charge-window" not in out


def test_charge_does_not_claim_to_fund_an_evening_only_reservation() -> None:
    evening = Reservation(
        name="reach-charge-window", target_slot=2, energy_kwh=1,
        obligation_kind="reach-charge-window", reason="Reserving evening energy.",
    )
    out = format_plan(_plan(reservations=(evening,)), "test")
    assert evening.reason in out
    assert "(funds" not in out


def test_report_explains_selected_and_skipped_paid_export_slots() -> None:
    start = datetime(2026, 6, 9, 17, 0, tzinfo=UTC)
    export = ExportIntent(
        event_identity=("export", start, start.replace(hour=18)),
        window_start=start,
        window_end=start.replace(hour=18),
        planned_export_kw=3.2,
        dno_export_limit_kw=7.36,
        selected_slots=(start, start.replace(minute=30)),
        slot_export_kw=(3.2, 3.2),
    )
    intent = ChargeIntent(
        target_soc_pct=69, soc=_soc(69), window_start=time(23, 30), window_end=time(5, 30),
        export=export,
    )

    out = format_plan(
        _plan(
            charge_intent=intent,
            export_skips=(
                ExportSkip(
                    start.replace(hour=16, minute=30),
                    "Skipped paid slot: it overlaps an Octopus dispatch hold.",
                ),
            ),
            export_funding="Funded 0.60 kWh from the post-event reserve: "
            "£1.00 event vs £0.33 buy-back.",
        ),
        "test",
    )

    assert "Paid export" in out
    assert "17:00-18:00" in out
    assert "3.20 kW" in out
    assert "Skipped paid slot" in out
    assert "£1.00 event vs £0.33 buy-back" in out


def test_report_shows_soc_needed_at_the_start_of_a_funding_skip() -> None:
    start = datetime(2026, 6, 9, 20, 0, tzinfo=UTC)
    out = format_plan(
        _plan(
            soc=_soc(56),
            export_skips=(
                ExportSkip(start, "Skipped paid slot: funding it would consume reserve."),
            ),
            export_soc_needed_pct=61.2,
            export_soc_needed_at=start,
        ),
        "test",
    )

    assert "The export event needs 61% SoC at 20:00." in out
    assert "SoC now            56%" in out


def test_report_explains_when_a_full_battery_cannot_fund_the_event() -> None:
    start = datetime(2026, 6, 9, 20, 0, tzinfo=UTC)
    out = format_plan(
        _plan(
            soc=_soc(56),
            export_skips=(
                ExportSkip(start, "Skipped paid slot: funding it would consume reserve."),
            ),
            export_soc_needed_pct=111.6,
            export_soc_needed_at=start,
        ),
        "test",
    )

    assert (
        "The export event needs 112% SoC at 20:00 — more than a full battery can fund."
        in out
    )


def test_load_forecast_line_names_the_served_day() -> None:
    """The report names the day the load forecast serves, not "tomorrow" (#397)."""
    out = format_plan(_plan(), "test", forecast_date=date(2026, 1, 12))
    assert "Home load forecast 17.70 kWh for Mon 12 Jan  (test)" in out


def test_daytime_purchases_block_shows_reasons_in_time_order() -> None:
    p1 = DaytimePurchase(
        slot_range=(0, 2), start=datetime(2026, 1, 12, 12, tzinfo=UTC),
        end=datetime(2026, 1, 12, 13, tzinfo=UTC), overlay="free_electricity",
        evidence="listed", session_id="private-id", effective_price=0.0,
        energy_kwh=3.19,
        reason="Buy 3.19 kWh from Free Electricity at £0/kWh using the listed session 12:00–13:00.",
    )
    p2 = DaytimePurchase(
        slot_range=(2, 4), start=datetime(2026, 1, 12, 14, tzinfo=UTC),
        end=datetime(2026, 1, 12, 15, tzinfo=UTC), overlay="happy_hour",
        evidence="joined", session_id="private-id-2", effective_price=0.0,
        energy_kwh=2.0, reason="Happy Hour buy 2.00 kWh 14:00–15:00.",
    )
    out = format_plan(_plan(daytime_purchases=(p2, p1)), "test")
    assert "Daytime purchases:" in out
    assert out.index("Daytime purchases:") < out.index(p1.reason) < out.index(p2.reason)
    assert "private-id" not in out


def test_no_daytime_purchases_block_when_empty() -> None:
    out = format_plan(_plan(), "test")
    assert "Daytime purchases" not in out
    out_with_empty = format_plan(_plan(daytime_purchases=()), "test")
    assert out == out_with_empty


def test_load_forecast_line_without_a_date_keeps_todays_wording() -> None:
    """A forecast built without a served date renders exactly as before."""
    out = format_plan(_plan(), "test")
    assert "Home load forecast 17.70 kWh  (test)" in out


def test_report_renders_the_final_block_and_forecast() -> None:
    plan = _plan(planned_cost=1.21, baseline_cost=2.32, export_revenue=0.43)
    why = build_plan_why(plan)
    assert why.forecast_sentence == (
        "Forecast for this plan: £1.21 (£2.32 without battery). Includes £0.43 export revenue."
    )
    why = replace(why, reasons=(WhyReason("reserve_advisory", "Block wording canary."),))
    text = format_plan(plan, "test", why=why)
    assert why.summary in text
    assert why.forecast_sentence in text
    assert "Block wording canary." in text
    assert "saving" not in text.casefold()


def test_solar_report_names_served_day() -> None:
    from datetime import date

    out = format_plan(_plan(), "test", forecast_date=date(2026, 1, 5))
    assert "Solar forecast     3.40 kWh for Mon 05 Jan" in out
    assert "Solar tomorrow" not in out
