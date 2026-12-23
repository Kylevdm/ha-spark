"""Pure display resolution on the household clock; never device execution."""

from dataclasses import replace
from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

import pytest

from ha_spark.api.plan_status import resolve
from ha_spark.authority import HoldDevice, HoldRecord
from ha_spark.config import Settings
from ha_spark.energy.models import DaytimePurchase, ExportIntent, Reservation
from tests.test_api import _plan

TZ = ZoneInfo("Europe/London")


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 10, 24, hour, minute, tzinfo=UTC)


def record(cause: str, end: datetime | None = None) -> HoldRecord:
    return HoldRecord(cause=cause, started_at=at(0), trusted_end=end,
                      device=HoldDevice(driver="solis", power_switch="switch.CANARY",
                                        hub="CANARY", slave=1))


def scenario():
    plan = _plan()
    intent = replace(plan.charge_intent, window_start=time(10), window_end=time(17),
                     holds=((at(11), at(12)), (at(12), at(13))),
                     export=ExportIntent(window_start=at(10), window_end=at(14),
                                         event_identity=("CANARY", at(10), at(14)),
                                         planned_export_kw=1, dno_export_limit_kw=2,
                                         selected_slots=(), slot_export_kw=()))
    return replace(plan, charge_intent=intent)


@pytest.mark.parametrize("hour,action,next_at,next_action", [
    (9, "charge", at(10), "export"), (10, "export", at(11), "hold"),
    (11, "hold", at(13), "export"), (12, "hold", at(13), "export"),
    (13, "export", at(14), "charge"), (14, "charge", at(16), "idle"),
    # 10:00 London the next day, after the clocks go back: 10:00 UTC, not 09:00.
    (16, "idle", datetime(2026, 10, 25, 10, tzinfo=UTC), "charge"),
])
def test_precedence_half_open_and_skipped_boundary(hour, action, next_at, next_action):
    status = resolve(scenario(), (), at(hour), TZ)
    assert status.action == action
    assert status.next_at == next_at
    assert status.next_action == next_action
    assert "CANARY" not in status.reason + status.next_reason


@pytest.mark.parametrize("cause,end,next_at", [
    ("ev", None, None), ("dispatch", at(15), at(15)),
    ("dispatch", at(10), None),
])
def test_store_hold_without_plan_window(cause, end, next_at):
    status = resolve(_plan(), (record(cause, end),), at(12), TZ)
    assert status.action == "hold"
    assert status.next_at == next_at
    if next_at:
        assert status.next_action == "idle"


@pytest.mark.parametrize("hour,later_at,later_action", [
    (9, at(11), "hold"),
    # 12:00 starts the second dispatch window: still a hold, so it is skipped.
    (10, at(13), "export"),
    (11, at(14), "charge"),
    (14, datetime(2026, 10, 25, 10, tzinfo=UTC), "charge"),
])
def test_later_is_the_first_change_of_action_after_next(hour, later_at, later_action):
    status = resolve(scenario(), (), at(hour), TZ)
    assert (status.later_at, status.later_action) == (later_at, later_action)
    assert status.later_reason == resolve(scenario(), (), later_at, TZ).reason


def test_later_after_a_hold_that_ends_at_next():
    hold = record("dispatch", at(15))
    status = resolve(_plan(), (hold,), at(12), TZ)
    assert (status.next_at, status.next_action) == (at(15), "idle")
    assert (status.later_at, status.later_action) == (at(22, 30), "charge")
    # Why Later isn't a second call: at its own end the hold reads as open-ended.
    again = resolve(_plan(), (hold,), at(15), TZ)
    assert again.action == "hold" and again.next_at is None


@pytest.mark.parametrize("hold", [record("ev"), record("dispatch", at(10))])
def test_a_hold_with_no_known_end_has_no_later(hold):
    status = resolve(_plan(), (hold,), at(12), TZ)
    assert (status.later_at, status.later_action, status.later_reason) == (None, None, None)


def test_no_later_when_nothing_changes_after_next():
    purchase = _purchase(start=at(12), end=at(13))
    plan = replace(_plan(required_kwh=0), daytime_purchases=(purchase,))
    status = resolve(plan, (), at(12, 30), TZ)
    assert (status.next_at, status.next_action) == (at(13), "idle")
    assert status.later_at is None


def test_a_later_that_cannot_be_worded_keeps_now_and_next():
    # Tokyo is ahead of UTC, so the end of this hold has no local time.
    endless = datetime.max.replace(tzinfo=UTC)
    plan = _plan(required_kwh=0)
    plan = replace(
        plan, daytime_purchases=(_purchase(start=at(12), end=at(13)),),
        charge_intent=replace(plan.charge_intent, holds=((at(14), endless),)))
    status = resolve(plan, (), at(11), ZoneInfo("Asia/Tokyo"))
    assert (status.next_at, status.next_action) == (at(12), "charge")
    assert status.later_action == "idle"
    status = resolve(plan, (), at(12), ZoneInfo("Asia/Tokyo"))
    assert (status.next_at, status.next_action) == (at(13), "idle")
    assert status.later_at is None


def test_reserve_reason_in_charge_status_and_summary():
    from ha_spark.api.contract import plan_summary

    reason = "Charging limited by the major-load reserve."
    plan = replace(_plan(), reserve_limit_reason=reason)
    status = resolve(plan, (), at(23), TZ)
    assert status.action == "charge"
    assert status.reason.endswith(reason)
    summary = plan_summary(api_version=2, session_id="test", built_at=at(0),
                           loop_tick=at(0), plan=plan, plan_at=at(0),
                           soc_observation_ok=True)
    assert summary["plan"]["status"]["reason"].endswith(reason)
    assert reason not in resolve(plan, (), at(12), TZ).reason


def test_guard_reason_after_the_reserve_reason_and_charge_only():
    guard_text = " Charging limited by the supply guard."
    reserve = "Charging limited by the major-load reserve."
    plan = replace(_plan(), reserve_limit_reason=reserve)
    status = resolve(plan, (), at(23), TZ, guard_limited=True)
    assert status.action == "charge"
    assert status.reason.endswith(f" {reserve}{guard_text}")
    assert guard_text not in resolve(plan, (), at(23), TZ).reason
    # Never on idle or hold, and never a planning input: display only.
    idle = resolve(_plan(required_kwh=0), (), at(23), TZ, guard_limited=True)
    assert idle.action == "idle" and guard_text not in idle.reason
    hold = resolve(_plan(), (record("ev"),), at(23), TZ, guard_limited=True)
    assert hold.action == "hold" and guard_text not in hold.reason


def test_guard_reason_in_summary_carries_over_the_wire():
    from ha_spark.api.contract import plan_summary

    plan = replace(_plan(), reserve_limit_reason="Charging limited by the major-load reserve.")
    summary = plan_summary(api_version=3, session_id="test", built_at=at(0),
                           loop_tick=at(0), plan=plan, plan_at=at(0),
                           soc_observation_ok=True, guard_limited=True)
    reason = summary["plan"]["status"]["reason"]
    assert "Charging limited by the major-load reserve." in reason
    assert reason.endswith(" Charging limited by the supply guard.")
    without = plan_summary(api_version=3, session_id="test", built_at=at(0),
                           loop_tick=at(0), plan=plan, plan_at=at(0),
                           soc_observation_ok=True)
    assert "supply guard" not in without["plan"]["status"]["reason"]


def test_zero_charge_need_and_midnight_wrap():
    assert resolve(_plan(required_kwh=0), (), at(23), TZ).action == "idle"
    assert resolve(_plan(), (), at(23), TZ).action == "charge"
    assert resolve(_plan(), (), at(0), TZ).action == "charge"


@pytest.mark.parametrize("day,start,end,instant,action", [
    ("2026-03-29", time(0, 30), time(2, 30), "00:30", "charge"),
    ("2026-03-29", time(0, 30), time(2, 30), "01:30", "idle"),
    ("2026-03-29", time(1, 30), time(2), "01:00", "idle"),
    ("2026-10-25", time(0, 30), time(2, 30), "01:30", "charge"),
    ("2026-10-25", time(0, 30), time(2, 30), "02:30", "idle"),
])
def test_dst_window(day, start, end, instant, action):
    plan = _plan()
    plan = replace(plan, charge_intent=replace(plan.charge_intent,
                                              window_start=start, window_end=end))
    assert resolve(plan, (), datetime.fromisoformat(f"{day}T{instant}+00:00"), TZ).action == action


def test_funded_reason_quotes_the_planned_charge_not_the_reservation():
    # The live 0.26.0 bug: 13.09 kWh reserved vs 11.31 kWh planned charge.
    plan = _plan(required_kwh=11.31, charge_funded_reservations=(Reservation(
        name="CANARY", target_slot=1, energy_kwh=13.09,
        obligation_kind="reach-next-cheap-slot", reason="CANARY"),))
    status = resolve(plan, (), at(23), TZ)
    assert status.reason == "Charging 11.3 kWh to cover the run to the next cheap slot."


@pytest.mark.parametrize("kind,phrase", [
    ("reach-next-cheap-slot", "the run to the next cheap slot"),
    ("axle-export-event", "the flexibility export"),
    ("reach-charge-window", "the run to the charge window"),
    ("something-new", "planned demand"),
])
def test_funded_reason_phrase_per_reservation_kind(kind, phrase):
    plan = _plan(required_kwh=9.6, charge_funded_reservations=(Reservation(
        name="CANARY", target_slot=1, energy_kwh=3.25, obligation_kind=kind, reason="CANARY"),))
    assert resolve(plan, (), at(23), TZ).reason == f"Charging 9.6 kWh to cover {phrase}."


def test_funded_reason_bounded_figure_fallback_is_the_battery():
    plan = _plan(required_kwh=1e300, charge_funded_reservations=(Reservation(
        name="CANARY", target_slot=1, energy_kwh=3.25,
        obligation_kind="axle-export-event", reason="CANARY"),))
    status = resolve(plan, (), at(23), TZ)
    assert status.reason == "Charging the battery to cover the flexibility export."


def test_back_to_back_charge_windows_have_no_next_change():
    plan = _plan(required_kwh=9.6)
    plan = replace(plan, charge_intent=replace(plan.charge_intent, window_start=time(0),
                                               window_end=time(0), holds=(), export=None))
    status = resolve(plan, (), at(12), TZ)
    assert status.action == "charge"
    assert status.next_at is None


@pytest.mark.parametrize("field,value", [
    ("required_kwh", 10**400), ("required_kwh", float("inf")), ("required_kwh", 1e300),
    ("target_soc", float("nan")), ("target_soc", 1e300),
])
def test_reason_numbers_are_bounded_and_finite(field, value):
    plan = replace(_plan(), **{field: value})
    plan = replace(plan, charge_intent=replace(plan.charge_intent, window_start=time(0),
                                               window_end=time(23), holds=(), export=None))
    status = resolve(plan, (), at(12), TZ)
    for reason in (status.reason, status.next_reason or ""):
        assert len(reason) <= 120
        assert "inf" not in reason and "nan" not in reason


def _purchase(
    start: datetime, end: datetime,
    reason: str = "Buy 3.19 kWh from Free Electricity at £0/kWh.",
    **overrides: object,
) -> DaytimePurchase:
    defaults: dict[str, object] = dict(
        slot_range=(0, 2),
        overlay="free_electricity",
        evidence="listed",
        session_id="private-id",
        effective_price=0.0,
        energy_kwh=3.19,
        reason=reason,
        slot_energy_kwh=(),
    )
    defaults.update(overrides)
    return DaytimePurchase(start=start, end=end, **defaults)  # type: ignore[arg-type]


def test_purchase_inside_window_shows_charge_with_planner_reason():
    purchase = _purchase(start=at(12), end=at(13))
    plan = replace(_plan(), daytime_purchases=(purchase,))
    status = resolve(plan, (), at(12, 30), TZ)
    assert status.action == "charge"
    assert status.reason == purchase.reason
    assert status.next_at == at(13)
    assert status.next_action == "idle"


def test_before_purchase_next_change_is_at_purchase_start():
    purchase = _purchase(start=at(12), end=at(13))
    plan = replace(_plan(), daytime_purchases=(purchase,))
    status = resolve(plan, (), at(11), TZ)
    assert status.action == "idle"
    assert status.next_at == at(12)
    assert status.next_action == "charge"
    assert status.next_reason == purchase.reason


def test_hold_wins_over_daytime_purchase():
    purchase = _purchase(start=at(12), end=at(13))
    plan = replace(_plan(), daytime_purchases=(purchase,))
    status = resolve(plan, (record("ev"),), at(12, 30), TZ)
    assert status.action == "hold"
    assert status.reason != purchase.reason


def test_overnight_charge_wins_over_purchase_overlap():
    purchase = _purchase(start=at(0), end=at(1))
    plan = replace(_plan(), daytime_purchases=(purchase,))
    status = resolve(plan, (), at(0, 30), TZ)
    assert status.action == "charge"
    assert status.reason != purchase.reason
    assert "05:30" in status.reason  # overnight charge reason, not purchase reason


def test_non_printable_or_overlong_purchase_reason_degrades():
    long_reason = "x" * 256
    purchase = _purchase(start=at(12), end=at(13), reason=long_reason)
    status = resolve(replace(_plan(), daytime_purchases=(purchase,)), (), at(12, 30), TZ)
    assert status.reason == "Charging from a daytime purchase."

    bad_reason = "Buy energy\x00now."
    purchase = _purchase(start=at(12), end=at(13), reason=bad_reason)
    status = resolve(replace(_plan(), daytime_purchases=(purchase,)), (), at(12, 30), TZ)
    assert status.reason == "Charging from a daytime purchase."


def test_no_purchase_status_is_unchanged():
    baseline = resolve(_plan(), (), at(12), TZ)
    assert baseline.action == "idle"
    assert baseline.reason == "Nothing to charge, export or hold right now."
    status = resolve(replace(_plan(), daytime_purchases=()), (), at(12), TZ)
    assert status == baseline


def test_plan_summary_carries_daytime_purchase():
    from ha_spark.api.contract import plan_summary

    purchase = _purchase(start=at(12), end=at(13))
    plan = replace(_plan(), daytime_purchases=(purchase,))
    summary = plan_summary(
        api_version=4, session_id="test", built_at=at(12, 30), loop_tick=at(12, 30),
        plan=plan, plan_at=at(12, 30), soc_observation_ok=True,
        settings=Settings(timezone="Europe/London"),
    )
    assert summary["plan"]["status"]["action"] == "charge"
    assert summary["plan"]["status"]["reason"] == purchase.reason
    assert summary["plan"]["next_change"]["at"] == at(13).isoformat()
    assert summary["plan"]["next_change"]["action"] == "idle"


def test_a_refused_purchase_inside_a_hold_names_its_refusal():
    refused = _purchase(start=at(12), end=at(13), refused=True,
                        reason="Not buying 3.19 kWh in Free Electricity: the EV hold refuses it.")
    plan = replace(_plan(), daytime_purchases=(refused,))
    status = resolve(plan, (record("ev"),), at(12, 30), TZ)
    assert status.action == "hold"
    assert status.reason == ("Battery held while the EV charges. "
                             "Not buying 3.19 kWh in Free Electricity: the EV hold refuses it.")
    # Outside its span the hold reads as before, and a refusal never charges.
    assert resolve(plan, (record("ev"),), at(13, 30), TZ).reason == (
        "Battery held while the EV charges.")
    assert resolve(plan, (), at(12, 30), TZ).action == "idle"
