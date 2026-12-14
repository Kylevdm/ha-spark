"""Native integrity policy at its observation/result seam; no HA or I/O."""
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.ha_spark import soc_trust
from custom_components.ha_spark.pack_trust import BankPackEvidence
from custom_components.ha_spark.soc_trust import BankTrust, Policy, SocMonitor, check_soc
from custom_components.ha_spark.wire import SOC_STATUSES

NOW = datetime(2026, 10, 31, tzinfo=UTC)


def observe(monitor: SocMonitor, minute: int, value: object = 50, **kwargs: bool) -> BankTrust:
    at = NOW + timedelta(minutes=minute)
    return monitor.observe(value, read_at=at, now=at, power_w=0, capacity_kwh=26.88, **kwargs)


def test_first_failure_threshold_and_deduplication() -> None:
    monitor = SocMonitor()
    assert observe(monitor, 0).trust == "trusted"
    assert observe(monitor, 1, None).trust == "untrusted"
    assert not monitor.increases_allowed
    observe(monitor, 1, None)
    observe(monitor, 2, None)
    assert not monitor.fallback_requested
    observe(monitor, 3, None)
    assert monitor.fallback_requested


def test_pass_resets_pending_failure() -> None:
    monitor = SocMonitor()
    observe(monitor, 0, None)
    assert observe(monitor, 1).trust == "trusted"
    observe(monitor, 2, None)
    observe(monitor, 3, None)
    assert not monitor.fallback_requested


def test_continuous_recovery_and_restart() -> None:
    monitor = SocMonitor(Policy(soc_failure_threshold=1, soc_recovery_minutes=2))
    observe(monitor, 0, None)
    assert observe(monitor, 1).trust == "recovering"
    observe(monitor, 3)  # missed minute restarts the window
    observe(monitor, 4)
    assert not monitor.recovery_ready
    observe(monitor, 5, fallback_active=True)
    assert monitor.recovery_ready
    assert not monitor.increases_allowed
    assert observe(monitor, 6).trust == "trusted"
    restarted = SocMonitor(monitor.policy)
    assert observe(restarted, 7, fallback_active=True).trust == "recovering"
    assert not restarted.recovery_ready


@pytest.mark.parametrize("value,reason", [(None, "unavailable"), ("bad", "malformed"),
    (float("inf"), "not_finite"), (101, "out_of_range"), (-1, "out_of_range")])
def test_invalid_values_never_substituted(value: object, reason: str) -> None:
    result = observe(SocMonitor(), 0, value)
    assert result.trust == "untrusted"
    assert result.reason == reason
    assert result.value is None


def test_energy_jump_two_read_recalibration() -> None:
    monitor = SocMonitor()
    observe(monitor, 0, 57)
    assert observe(monitor, 1, 100).reason == "implausible"
    assert observe(monitor, 2, 100).trust == "trusted"


def test_same_read_cannot_recalibrate_or_advance_recovery() -> None:
    monitor = SocMonitor()
    observe(monitor, 0, 57)
    observe(monitor, 1, 100)
    at = NOW + timedelta(minutes=1)
    result = monitor.observe(100, read_at=at, now=at + timedelta(minutes=1),
                             power_w=0, capacity_kwh=26.88)
    assert result.reason == "implausible"


@pytest.mark.parametrize("v2l_power_w", [None, 0.0])
def test_stuck_energy_without_v2l(v2l_power_w: float | None) -> None:
    monitor = SocMonitor()
    for minute in range(36):
        at = NOW + timedelta(minutes=minute)
        result = monitor.observe(50, read_at=at, now=at, power_w=1000, capacity_kwh=26.88,
                                 v2l_power_w=v2l_power_w)
    assert result.reason == "implausible"
    assert monitor.fallback_requested


def test_stuck_energy_and_missing_power() -> None:
    monitor = SocMonitor()
    for minute, power in [(0, 1000), (60, None), (120, 1000)]:
        at = NOW + timedelta(minutes=minute)
        result = monitor.observe(50, read_at=at, now=at, power_w=power, capacity_kwh=26.88)
    assert result.trust == "trusted"


@pytest.mark.parametrize("missing_at", [None, 25])
def test_v2l_offsets_discharge_only_with_current_evidence(missing_at: int | None) -> None:
    monitor = SocMonitor()
    for minute in range(36):
        at = NOW + timedelta(minutes=minute)
        result = monitor.observe(50, read_at=at, now=at, power_w=-1300, capacity_kwh=26.88,
                                 v2l_power_w=None if minute == missing_at else 1740)
        if minute == missing_at:
            assert result.reason == "implausible"
            assert result.trust == "untrusted"
        else:
            assert result.reason == "ok"
            assert result.trust == "trusted"
        assert not monitor.fallback_requested


@pytest.mark.parametrize("value,v2l_power_w,reason", [
    (56, 2000, "ok"), (70, 2000, "implausible"), (55, None, "implausible"),
])
def test_v2l_jump_requires_enough_energy_and_current_evidence(
    value: int, v2l_power_w: float | None, reason: str,
) -> None:
    monitor = SocMonitor()
    for minute in range(10):
        at = NOW + timedelta(minutes=minute)
        assert monitor.observe(50, read_at=at, now=at, power_w=-1000, capacity_kwh=10,
                               v2l_power_w=2000).reason == "ok"
    at = NOW + timedelta(minutes=10)
    assert monitor.observe(value, read_at=at, now=at, power_w=-1000, capacity_kwh=10,
                           v2l_power_w=v2l_power_w).reason == reason
    if reason == "ok":
        at += timedelta(minutes=1)
        assert monitor.observe(value, read_at=at, now=at, power_w=0, capacity_kwh=10,
                               v2l_power_w=None).trust == "trusted"


def test_stuck_soc_fails_when_v2l_drives_significant_net_charge() -> None:
    monitor = SocMonitor()
    monitor.observe(50, read_at=NOW, now=NOW, power_w=-1000, capacity_kwh=10, v2l_power_w=3000)
    at = NOW + timedelta(minutes=10)
    result = monitor.observe(50, read_at=at, now=at, power_w=-1000, capacity_kwh=10,
                             v2l_power_w=3000)
    assert result.reason == "implausible"


def test_overflowing_v2l_energy_does_not_bypass_integrity_check() -> None:
    monitor = SocMonitor()
    monitor.observe(50, read_at=NOW, now=NOW, power_w=0, capacity_kwh=10, v2l_power_w=1e308)
    at = NOW + timedelta(minutes=1)
    result = monitor.observe(70, read_at=at, now=at, power_w=0, capacity_kwh=10, v2l_power_w=1e308)
    assert result.reason == "implausible"


@pytest.mark.parametrize("seconds,reason", [(-1, "report_time_future"), (0, "ok"),
                                           (600, "ok"), (601, "stale")])
def test_freshness_boundaries(seconds: int, reason: str) -> None:
    result = check_soc(73, NOW - timedelta(seconds=seconds), now=NOW,
                       max_age=timedelta(minutes=10))
    assert result.reason == reason
    assert (result.trust == "trusted") == (reason == "ok")


@pytest.mark.parametrize("stamp", [None, NOW.replace(tzinfo=None)])
def test_no_substitute_report_time(stamp: datetime | None) -> None:
    result = check_soc(73, stamp, now=NOW, max_age=timedelta(minutes=10))
    assert result.reason == "report_time_unusable"
    assert result.trust == "untrusted"


@pytest.mark.parametrize("value,energy,expected", [(55, 1, True), (50, 0.54, False),
    (100, None, True), (52, 0, True)])
def test_energy_boundaries(value: float, energy: float | None, expected: bool) -> None:
    result = check_soc(value, NOW, now=NOW, max_age=timedelta(minutes=10),
                       baseline_soc=50, energy_kwh=energy, capacity_kwh=26.88)
    assert (result.trust == "trusted") is expected


def test_absolute_power_both_directions() -> None:
    monitor = SocMonitor()
    for minute, power in [(0, -1000), (34, 1000)]:
        at = NOW + timedelta(minutes=minute)
        result = monitor.observe(50, read_at=at, now=at, power_w=power, capacity_kwh=26.88)
    assert result.reason == "implausible"


def test_recovery_failure_and_backwards_read_restart_window() -> None:
    monitor = SocMonitor(Policy(soc_failure_threshold=1, soc_recovery_minutes=2))
    observe(monitor, 0, None)
    observe(monitor, 1)
    observe(monitor, 2, None)
    observe(monitor, 3)
    monitor.observe(50, read_at=NOW + timedelta(minutes=2),
                    now=NOW + timedelta(minutes=4), power_w=0, capacity_kwh=26.88)
    observe(monitor, 5)
    observe(monitor, 6)
    assert not monitor.recovery_ready
    assert observe(monitor, 7).trust == "trusted"


def test_failure_count_only_for_current_owner() -> None:
    monitor = SocMonitor(Policy(soc_failure_threshold=1))
    assert observe(monitor, 0, None, count=False).trust == "untrusted"
    assert not monitor.fallback_requested
    assert observe(monitor, 1, None).trust == "untrusted"
    assert monitor.fallback_requested


def test_cached_read_expires_without_advancing_or_recalibrating() -> None:
    monitor = SocMonitor()
    observe(monitor, 0)
    for minute in range(1, 11):
        result = monitor.observe(100, read_at=NOW, now=NOW + timedelta(minutes=minute),
                                 power_w=0, capacity_kwh=26.88)
        assert result.value == 50
        assert result.trust == "trusted"
    result = monitor.observe(100, read_at=NOW, now=NOW + timedelta(minutes=11),
                             power_w=0, capacity_kwh=26.88)
    assert result.reason == "stale"


def test_recalibration_never_overrides_age_check() -> None:
    monitor = SocMonitor()
    observe(monitor, 0, 57)
    observe(monitor, 1, 100)
    result = monitor.observe(100, read_at=NOW + timedelta(minutes=2),
                             now=NOW + timedelta(hours=1), power_w=0, capacity_kwh=26.88)
    assert result.reason == "stale"


def test_same_minute_lost_validation_counts_once_and_restarts_recovery() -> None:
    monitor = SocMonitor(Policy(soc_failure_threshold=1, soc_recovery_minutes=2))
    observe(monitor, 0, None)
    observe(monitor, 1)
    before = monitor.failures
    at = NOW + timedelta(minutes=1, seconds=30)
    for _ in range(2):
        monitor.observe(None, read_at=None, now=at, power_w=None, capacity_kwh=26.88, valid=False)
    assert monitor.failures == before + 1
    assert observe(monitor, 2).trust == "recovering"
    assert observe(monitor, 3).trust == "recovering"
    assert observe(monitor, 4).trust == "trusted"


def test_same_minute_lost_validation_requests_fallback_at_threshold() -> None:
    monitor = SocMonitor(Policy(soc_failure_threshold=1))
    observe(monitor, 0)
    at = NOW + timedelta(seconds=30)
    monitor.observe(None, read_at=None, now=at, power_w=None, capacity_kwh=26.88, valid=False)
    assert monitor.fallback_requested


def test_failed_minute_discards_recalibration_candidate() -> None:
    monitor = SocMonitor()
    observe(monitor, 0, 57)
    assert observe(monitor, 1, 100).reason == "implausible"
    at = NOW + timedelta(minutes=2)
    monitor.observe(None, read_at=None, now=at, power_w=None, capacity_kwh=26.88, valid=False)
    assert observe(monitor, 3, 100).reason == "implausible"
    assert observe(monitor, 4, 100).reason == "ok"  # third failure blocked: recovering


@pytest.mark.parametrize("key,value", [("soc_max_report_age_minutes", 1e308),
    ("soc_recovery_minutes", 10**12), ("soc_failure_threshold", 0)])
def test_policy_rejects_unrepresentable_bounds(key: str, value: float) -> None:
    with pytest.raises(ValueError):
        Policy.model_validate({key: value})


@pytest.mark.parametrize("baseline,power,seconds", [(50, 3170, 12), (73, 0, 60)])
def test_commissioning_glitches_rejected(baseline: float, power: float, seconds: int) -> None:
    result = check_soc(100, NOW, now=NOW, max_age=timedelta(minutes=10), baseline_soc=baseline,
                       energy_kwh=power * seconds / 3_600_000, capacity_kwh=26.88)
    assert result.reason == "implausible"
    assert result.trust == "untrusted"


def test_missing_power_discards_interval_and_breaks_rejected_sequence() -> None:
    monitor = SocMonitor()

    def at(value: float, minute: int, power: float | None = 1000) -> BankTrust:
        stamp = NOW + timedelta(minutes=minute)
        return monitor.observe(value, read_at=stamp, now=stamp, power_w=power,
                               capacity_kwh=26.88)

    at(50, 0)
    assert at(50, 60, None).trust == "trusted"
    assert at(50, 120).trust == "trusted"
    assert at(100, 121).trust == "untrusted"
    at(50, 122)
    assert at(100, 123).trust == "untrusted"


def pack_evidence(minute: int, value: float, current: float = 0) -> BankPackEvidence:
    return BankPackEvidence("bank", (), 100, weighted_soc=value, mean_soc=value, current_a=current,
                            read_at=NOW + timedelta(minutes=minute))


def test_pack_jump_is_unrounded_and_recalibration_requires_a_later_report() -> None:
    monitor = soc_trust.PackSocMonitor(Policy())
    assert monitor.observe(pack_evidence(0, 50.01), NOW) == BankTrust(50.01, NOW, "trusted", "ok")
    jump = pack_evidence(1, 52.99)
    at = NOW + timedelta(minutes=1)
    assert monitor.observe(jump, at).reason == "implausible"
    assert monitor.observe(jump, at + timedelta(seconds=30)).reason == "implausible"
    assert monitor.observe(jump, at + timedelta(minutes=1)).reason == "implausible"
    later = at + timedelta(minutes=2)
    assert monitor.observe(pack_evidence(3, 52.99), later) == BankTrust(
        52.99, later, "trusted", "ok",
    )


@pytest.mark.parametrize(("value", "reason"), [(52.9, "ok"), (53.1, "implausible")])
def test_pack_jump_budget_integrates_absolute_net_current_in_ah(value: float, reason: str) -> None:
    monitor = soc_trust.PackSocMonitor(Policy())
    monitor.observe(pack_evidence(0, 50, -120), NOW)
    # The trapezoid is 1 Ah in one minute, giving a 3-point jump budget, not 2 or 4.
    assert monitor.observe(pack_evidence(1, value), NOW + timedelta(minutes=1)).reason == reason


def test_pack_jump_budget_integrates_magnitudes_when_net_current_reverses() -> None:
    monitor = soc_trust.PackSocMonitor(Policy())
    monitor.observe(pack_evidence(0, 50, -30), NOW)
    # Magnitudes average to 60 A, not the 30 A magnitude of the signed average.
    assert monitor.observe(pack_evidence(1, 52.75, 90), NOW + timedelta(minutes=1)).trust == (
        "trusted"
    )


def test_changed_pack_soc_rebaselines_jump_and_consumes_its_flow_budget() -> None:
    monitor = soc_trust.PackSocMonitor(Policy())
    for minute, value in enumerate((50, 51.5, 53)):
        assert monitor.observe(
            pack_evidence(minute, value), NOW + timedelta(minutes=minute),
        ).trust == "trusted"
    assert monitor.observe(
        pack_evidence(3, 55.9, 120), NOW + timedelta(minutes=3),
    ).trust == "trusted"  # One Ah moved since 53%.
    assert monitor.observe(
        pack_evidence(4, 59.2, 0), NOW + timedelta(minutes=4),
    ).reason == "implausible"  # Only one Ah moved since 55.9%.


def test_pack_frozen_check_floors_soc_and_resets_on_whole_point_change() -> None:
    def sample(minute: int, value: float) -> tuple[BankPackEvidence, datetime]:
        return pack_evidence(minute, value, 90), NOW + timedelta(minutes=minute)

    frozen = soc_trust.PackSocMonitor(Policy())
    assert frozen.observe(*sample(0, 50.01)).trust == "trusted"
    assert frozen.observe(*sample(1, 50.5)).trust == "trusted"
    assert frozen.observe(*sample(2, 50.99)).reason == "implausible"

    moving = soc_trust.PackSocMonitor(Policy())
    for minute, value in enumerate((50.01, 50.5, 51.01, 51.5)):
        assert moving.observe(*sample(minute, value)).trust == "trusted"
    assert moving.observe(*sample(4, 51.99)).reason == "implausible"


@pytest.mark.parametrize("missing", [None, BankPackEvidence("bank", (), 100)])
def test_untrusted_pack_evidence_breaks_flow_integration(missing: BankPackEvidence | None) -> None:
    monitor = soc_trust.PackSocMonitor(Policy())
    monitor.observe(pack_evidence(0, 50, 60), NOW)
    result = monitor.observe(missing, NOW + timedelta(minutes=5))
    assert (result.trust, result.reason) == ("untrusted", "unavailable")
    resumed = monitor.observe(pack_evidence(10, 50, 60), NOW + timedelta(minutes=10))
    assert resumed.trust == "trusted"


def test_pack_observation_deduplicates_minutes_and_ages_cached_report() -> None:
    monitor = soc_trust.PackSocMonitor(Policy(soc_max_report_age_minutes=2))
    first = monitor.observe(pack_evidence(0, 50.01), NOW)
    assert monitor.observe(None, NOW + timedelta(seconds=30)) == first
    # Without a new report each counted minute still judges the current sample: an unexplained
    # change is refused, never ignored for the cached value (review of #972).
    for minute in (1, 2):
        result = monitor.observe(pack_evidence(0, 90), NOW + timedelta(minutes=minute))
        assert (result.trust, result.reason) == ("untrusted", "implausible")
    assert monitor.observe(pack_evidence(0, 90), NOW + timedelta(minutes=3)).reason == "stale"


def test_pack_live_check_rejects_aged_and_missing_evidence_without_changing_view() -> None:
    monitor = soc_trust.PackSocMonitor(Policy(soc_max_report_age_minutes=2))
    evidence = pack_evidence(0, 50)
    before = monitor.observe(evidence, NOW)
    assert monitor.check(evidence, NOW + timedelta(minutes=2)) == before
    at = NOW + timedelta(minutes=2, seconds=1)
    assert monitor.check(evidence, at).reason == "stale"
    assert monitor.check(None, at).reason == "unavailable"
    assert monitor.view == before


@pytest.mark.parametrize(("live", "reason"), [(51.8, "ok"), (53.7, "implausible")])
def test_pack_live_check_neither_rebaselines_nor_advances_recalibration(
    live: float, reason: str,
) -> None:
    monitor = soc_trust.PackSocMonitor(Policy())
    before = monitor.observe(pack_evidence(0, 50), NOW)
    at = NOW + timedelta(minutes=1)
    for _ in range(2):
        assert monitor.check(pack_evidence(1, live), at).reason == reason
        assert monitor.view == before
    at = NOW + timedelta(minutes=2)
    assert monitor.observe(pack_evidence(2, 53.7), at).reason == "implausible"
    at = NOW + timedelta(minutes=3)
    assert monitor.observe(pack_evidence(3, 53.7), at).trust == "trusted"


def test_disagreement_is_a_recognised_soc_status() -> None:
    # The integration knows it; the wire (SOC_STATUSES) gains it at api_version 9 (#973).
    from typing import get_args

    from custom_components.ha_spark.soc_trust import SocStatus

    assert "disagreement" in get_args(SocStatus)
    assert "disagreement" not in SOC_STATUSES


def test_pack_frozen_check_runs_without_a_new_report() -> None:
    """Review of #972: an unchanged report time never skips the counted frozen check."""
    monitor = soc_trust.PackSocMonitor(Policy())
    assert monitor.observe(pack_evidence(0, 50.0, 90), NOW).reason == "ok"
    # 90 A on 100 Ah is 1.5 % a minute; the same report stays fresh under the 10-minute policy.
    assert monitor.observe(pack_evidence(0, 50.0, 90), NOW + timedelta(minutes=1)).reason == "ok"
    assert monitor.observe(
        pack_evidence(0, 50.0, 90), NOW + timedelta(minutes=2)).reason == "implausible"


def test_pack_recalibration_never_excuses_a_frozen_reading() -> None:
    """Review of #972: a repeated value confirms only an unexplained jump."""
    monitor = soc_trust.PackSocMonitor(Policy())
    assert monitor.observe(pack_evidence(0, 50.1, 180), NOW).reason == "ok"
    for minute in (1, 2):
        result = monitor.observe(pack_evidence(minute, 50.2, 180),
                                 NOW + timedelta(minutes=minute))
        assert (result.trust, result.reason) == ("untrusted", "implausible")


def test_pack_live_check_refuses_non_finite_current() -> None:
    """Review of #972: the live check rejects a non-finite current on its own."""
    monitor = soc_trust.PackSocMonitor(Policy())
    assert monitor.observe(pack_evidence(0, 50), NOW).reason == "ok"
    result = monitor.check(pack_evidence(0, 50, float("nan")), NOW + timedelta(seconds=30))
    assert result.trust == "untrusted"
