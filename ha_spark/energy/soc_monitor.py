"""Per-minute SoC integrity monitoring and inverter recovery policy (#114/#116).

The daemon's one-minute loop is the sole SoC observation cadence: each tick
makes exactly one checked measurement (:func:`observe_soc`) and reuses it for
planning, device application, publication, and guard work, so one observation
can increment the failure count at most once (:class:`SocMonitor` dedupes by
observation identity on top of the loop calling ``record`` once per tick).

Operating state built from those measurements lives here, outside the pure
planner: the first failed observation enters **pending failure** — new
SoC-based programming and charge-rate increases are blocked (the chargers
refuse writes on a failed intent measurement; the supply guard caps its target
at the live setpoint until fallback is verified) while valid supply-guard
reductions remain available. Consecutive failures are counted and persisted in local durable
storage; any passing observation before fallback entry resets the count. The
configured threshold (default three) requests fallback only when a current is
configured. A successful Solis read-back confirms it; a failed or unconfirmed
attempt stays retryable on the next observation. Once requested, verified, or
failed, a passing observation leaves the fallback state in place for recovery.
Persisted confirmation is not hardware truth after restart (#118): restored
trouble waits for this process's first checked observation, and Solis must
reconcile the resident fallback program before normal rate increases.

Recovery from an active Solis fallback or an AlphaESS threshold crossing needs
``soc_recovery_minutes`` of
continuously passing observations whose report timestamps never go backwards,
with at least one report newer than the one seen when recovery began; any
failure resets progress, while SoC movement is allowed. Recovery progress is
never persisted: downtime is not healthy evidence. Qualifying only makes
recovery *ready* — the fallback or AlphaESS block stays effective until the
control loop applies a fresh normal plan (:meth:`SocMonitor.complete_recovery`).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from ha_spark.config import Settings
from ha_spark.devices.outcomes import ActionLine, ActionOutcome, legacy_action_line
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus, check_soc
from ha_spark.ha.models import EntityState
from ha_spark.ha.rest import HomeAssistantRest
from ha_spark.logging import get_logger

log = get_logger(__name__)

# Durable state lives next to the ledger DB (same convention as the published-
# states cache). JSON, not SQLite: the count and fallback status are tiny.
MONITOR_FILE = "ha_spark_soc_monitor.json"
# V2L evidence older than this says nothing about the current interval (#735).
V2L_MAX_AGE_S = 120.0


class SocOperatingState(StrEnum):
    """The monitoring and recovery state for consecutive SoC failures."""

    NORMAL = "normal"
    PENDING_FAILURE = "pending_failure"
    FALLBACK_THRESHOLD = "fallback_threshold"
    FALLBACK_REQUESTED = "fallback_requested"
    FALLBACK_VERIFIED = "fallback_verified"
    FALLBACK_FAILED = "fallback_failed"


@dataclass(frozen=True)
class SocMonitorSnapshot:
    """One tick's monitoring verdict: the observation plus its running state."""

    measurement: SocMeasurement
    consecutive_failures: int
    failure_threshold: int
    state: SocOperatingState
    restored_state: bool = False
    fresh_observation: bool = False
    fallback_confirmed: bool = False
    fallback_action: str | None = None
    recovery_since: datetime | None = None
    recovery_ready: bool = False
    recovery_action: str | None = None


def monitor_path(settings: Settings) -> Path:
    return Path(settings.db_path).parent / MONITOR_FILE


async def observe_soc(
    settings: Settings, rest: HomeAssistantRest, *, monitor: SocMonitor | None = None
) -> SocMeasurement:
    """Make exactly one checked SoC observation from Home Assistant.

    A failed read (HTTP error, missing entity) is a failed measurement, never
    an exception into the caller. The single observation path shared by the
    daemon loop and ``gather_inputs``, so both judge freshness identically.

    The battery-voltage entity, when configured, is read alongside as the SoC
    source's liveness signal (#169); a failed read simply provides none.
    """
    state: EntityState | None = None
    try:
        state = await rest.get_state(settings.soc_entity)
    except Exception as exc:  # noqa: BLE001 - a dead sensor is evidence, not a crash
        log.warning("SoC monitor: reading %s failed (%s)", settings.soc_entity, exc)
    source: EntityState | None = None
    if settings.battery_voltage_entity:
        try:
            source = await rest.get_state(settings.battery_voltage_entity)
        except Exception as exc:  # noqa: BLE001 - no liveness evidence, not a crash
            log.debug("SoC monitor: reading %s failed (%s)", settings.battery_voltage_entity, exc)
    observed_at = datetime.now(UTC)
    power: float | None = None
    if monitor is not None and settings.battery_power_entity:
        try:
            power_state = await rest.get_state(settings.battery_power_entity)
            power = float(power_state.state)
            if not math.isfinite(power):
                power = None
        except Exception:  # noqa: BLE001 - missing evidence skips this interval
            log.debug("SoC monitor: battery power unreadable", exc_info=True)
    v2l: float | None = None
    if monitor is not None and settings.battery_power_entity and settings.v2l_power_entity:
        try:
            v2l = _v2l_input_w(await rest.get_state(settings.v2l_power_entity), observed_at)
        except Exception:  # noqa: BLE001 - no V2L evidence keeps today's strict check
            log.debug("SoC monitor: V2L power unreadable", exc_info=True)
    sign = settings.battery_power_discharge_sign
    if monitor is not None and settings.battery_power_entity:
        return monitor.check_observation(
            state,
            observed_at=observed_at,
            source=source,
            power_w=power,
            charge_w=(None if power is None or sign is None
                      else -power if sign == "positive" else power),
            v2l_power_w=v2l,
            max_age=timedelta(minutes=settings.soc_max_report_age_minutes),
            battery_capacity_kwh=settings.battery_capacity_kwh,
        )
    return check_soc(
        state,
        observed_at=observed_at,
        max_age=timedelta(minutes=settings.soc_max_report_age_minutes),
        source=source,
    )


def _v2l_input_w(state: EntityState, observed_at: datetime) -> float | None:
    """A fresh, explicit-W, finite, non-negative V2L reading; anything else is no evidence."""
    reported = state.last_reported
    if (state.attributes.get("unit_of_measurement") != "W" or reported is None
            or reported.tzinfo is None
            or not 0 <= (observed_at - reported).total_seconds() <= V2L_MAX_AGE_S):
        return None
    try:
        watts = float(state.state)
    except (TypeError, ValueError):
        return None
    return watts if math.isfinite(watts) and watts >= 0 else None


class SocMonitor:
    """Tracks SoC failures and fallback confirmation across daemon ticks.

    ``record`` is called exactly once per one-minute observation by the
    control loop; recording the *same* measurement object again (a consumer
    reusing the tick's observation) returns the prior snapshot unchanged, so
    internal call structure can never accelerate failure counting.
    """

    def __init__(
        self,
        *,
        consecutive_failures: int = 0,
        fallback_status: SocOperatingState = SocOperatingState.NORMAL,
        path: Path | None = None,
        restored_state: bool = False,
    ) -> None:
        self._consecutive_failures = consecutive_failures
        self._fallback_status = fallback_status
        # A read-back from an earlier process is history, not proof of the
        # current resident program. Only complete_fallback can set this true.
        self._fallback_confirmed = False
        self._path = path
        self._restored_state = restored_state
        self._fresh_observation = False
        self._last: SocMeasurement | None = None
        self._last_snapshot: SocMonitorSnapshot | None = None
        self._fallback_attempt_measurement: SocMeasurement | None = None
        # Recovery progress (#117), in memory only: a restart starts it over.
        self._recovery_since: datetime | None = None
        self._recovery_baseline: datetime | None = None
        self._recovery_last_report: datetime | None = None
        self._recovery_last_observed: datetime | None = None
        self._recovery_advanced = False
        self._recovery_ready = False
        self._energy_baseline: float | None = None
        self._energy_kwh = 0.0
        self._v2l_jump_kwh = 0.0
        self._v2l_stuck_kwh = 0.0
        self._power_at: datetime | None = None
        self._power_w: float | None = None
        self._charge_w: float | None = None
        self._v2l_w: float | None = None
        self._rejected_value: float | None = None

    def check_observation(
        self,
        state: EntityState | None,
        *,
        observed_at: datetime,
        max_age: timedelta,
        source: EntityState | None = None,
        power_w: float | None,
        battery_capacity_kwh: float,
        charge_w: float | None = None,
        v2l_power_w: float | None = None,
    ) -> SocMeasurement:
        """Integrate absolute power between readable observations; check without persistence.

        V2L input reaches the battery without passing the inverter (#735), so
        V2L-adjusted sums run beside the absolute-power sum: the jump sum adds
        V2L energy, and the stuck sum uses net flow over intervals with V2L input
        and signed (charging-positive) battery power at both ends. They judge
        only an observation that has its own fresh V2L reading; any other is
        judged on the absolute-power sum alone, exactly as without V2L.
        """
        if power_w is not None and not math.isfinite(power_w):
            power_w = None
        if power_w is None or charge_w is None or not math.isfinite(charge_w):
            charge_w = None
        if v2l_power_w is not None and not (math.isfinite(v2l_power_w) and v2l_power_w >= 0):
            v2l_power_w = None
        if self._power_at is not None and self._power_w is not None and power_w is not None:
            elapsed = max(0.0, (observed_at - self._power_at).total_seconds())
            gross = (abs(self._power_w) + abs(power_w)) / 2 * elapsed / 3_600_000
            self._energy_kwh += gross
            jump = stuck = gross
            if self._v2l_w is not None and v2l_power_w is not None:
                v2l = (self._v2l_w + v2l_power_w) / 2
                jump += v2l * elapsed / 3_600_000
                if (self._v2l_w > 0 and v2l_power_w > 0
                        and self._charge_w is not None and charge_w is not None):
                    net = (self._charge_w + charge_w) / 2 + v2l
                    stuck = abs(net) * elapsed / 3_600_000
            self._v2l_jump_kwh += jump
            self._v2l_stuck_kwh += stuck
        self._power_at = observed_at
        self._power_w = power_w
        self._charge_w = charge_w
        self._v2l_w = v2l_power_w
        measurement = check_soc(
            state,
            observed_at=observed_at,
            max_age=max_age,
            source=source,
            baseline_soc=self._energy_baseline,
            energy_kwh=(None if power_w is None else self._energy_kwh if v2l_power_w is None
                        else self._v2l_jump_kwh),
            battery_capacity_kwh=battery_capacity_kwh,
            stuck_energy_kwh=(self._v2l_stuck_kwh
                              if power_w is not None and v2l_power_w is not None else None),
        )
        if (
            measurement.status is SocStatus.IMPLAUSIBLE
            and measurement.value != self._energy_baseline
        ):
            if measurement.value == self._rejected_value:
                # Recalibration must still pass every non-energy integrity check.
                measurement = check_soc(
                    state, observed_at=observed_at, max_age=max_age, source=source
                )
                if measurement.ok:
                    log.warning(
                        "SoC integrity: possible BMS recalibration to %s%%", measurement.value
                    )
            self._rejected_value = measurement.value if not measurement.ok else None
        else:
            self._rejected_value = None
        if measurement.ok and measurement.value != self._energy_baseline:
            self._energy_baseline = measurement.value
            self._energy_kwh = 0.0
            self._v2l_jump_kwh = 0.0
            self._v2l_stuck_kwh = 0.0
        return measurement

    @classmethod
    def load(cls, settings: Settings) -> SocMonitor:
        """Restore the count and fallback status, not hardware truth."""
        path = monitor_path(settings)
        count = 0
        fallback_status = SocOperatingState.NORMAL
        try:
            raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
            count = int(raw["consecutive_failures"])
            fallback_status = SocOperatingState(raw.get("fallback_status", "normal"))
        except (OSError, ValueError, KeyError, TypeError):
            count = 0
            fallback_status = SocOperatingState.NORMAL
        if count < 0:
            log.warning("SoC monitor: persisted failure count %d invalid; starting at 0", count)
            count = 0
        restored = count > 0 or fallback_status is not SocOperatingState.NORMAL
        if restored:
            log.warning(
                "SoC monitor: restored software state %s with %d failure(s); "
                "awaiting fresh checked observation; hardware unconfirmed",
                fallback_status.value,
                count,
            )
        return cls(
            consecutive_failures=count,
            fallback_status=fallback_status,
            path=path,
            restored_state=restored,
        )

    def record(
        self,
        measurement: SocMeasurement,
        *,
        failure_threshold: int,
        recovery_duration: timedelta = timedelta(minutes=10),
        recover_without_fallback: bool = False,
    ) -> SocMonitorSnapshot:
        """Fold one observation into the running state; counts it exactly once."""
        if measurement is self._last and self._last_snapshot is not None:
            return self._last_snapshot
        if self.awaiting_fresh_observation:
            log.info(
                "SoC monitor: fresh checked observation %s after restored software state; "
                "hardware %s",
                measurement.status.value,
                "unconfirmed" if self.fallback_active else "not applicable",
            )
        self._fresh_observation = True
        if measurement.ok:
            snapshot = self._record_pass(
                measurement, failure_threshold, recovery_duration, recover_without_fallback
            )
        else:
            snapshot = self._record_failure(measurement, failure_threshold)
        self._last = measurement
        self._last_snapshot = snapshot
        return snapshot

    @property
    def power_readable(self) -> bool:
        """Whether the last checked observation had finite battery power."""
        return self._power_w is not None

    @property
    def fallback_active(self) -> bool:
        """Whether fallback entry has begun and normal programming must wait."""
        return self._fallback_status in {
            SocOperatingState.FALLBACK_REQUESTED,
            SocOperatingState.FALLBACK_VERIFIED,
            SocOperatingState.FALLBACK_FAILED,
        }

    @property
    def awaiting_fresh_observation(self) -> bool:
        """Restored integrity trouble cannot authorize normal programming yet."""
        return self._restored_state and not self._fresh_observation

    @property
    def fallback_confirmed(self) -> bool:
        """Whether this process verified the currently reported fallback."""
        return self._fallback_status is SocOperatingState.FALLBACK_VERIFIED and (
            self._fallback_confirmed
        )

    @property
    def recovery_blocked(self) -> bool:
        """A threshold-crossed device without fallback must await stable recovery."""
        return self._fallback_status is SocOperatingState.FALLBACK_THRESHOLD

    @property
    def recovery_ready(self) -> bool:
        """Whether a fallback or threshold block met the recovery stability policy."""
        return self._recovery_ready and (
            self.fallback_active or self._fallback_status is SocOperatingState.FALLBACK_THRESHOLD
        )

    def request_fallback(self) -> SocMonitorSnapshot | None:
        """Mark one eligible, configured fallback attempt as requested."""
        if self.recovery_ready:
            # The control loop is replacing the fallback with a fresh normal
            # plan; re-programming the fallback the same minute is only churn.
            return None
        retryable = self._fallback_status in {
            SocOperatingState.FALLBACK_THRESHOLD,
            SocOperatingState.FALLBACK_REQUESTED,
            SocOperatingState.FALLBACK_FAILED,
        } or (
            self._fallback_status is SocOperatingState.FALLBACK_VERIFIED
            and not self._fallback_confirmed
        )
        if (
            not retryable
            or self._last_snapshot is None
            or self._fallback_attempt_measurement is self._last
        ):
            return None
        self._fallback_attempt_measurement = self._last
        self._fallback_status = SocOperatingState.FALLBACK_REQUESTED
        self._fallback_confirmed = False
        self._save()
        return self._refresh_last_snapshot(fallback_confirmed=False)

    def complete_fallback(self, *, action_line: str) -> SocMonitorSnapshot:
        """Record the latest Solis read-back verdict and persist its status."""
        # Plain strings survive only at this legacy public boundary. Production
        # callers supply typed verdicts, which always override presentation.
        verdict = legacy_action_line(action_line).outcome
        confirmed = verdict is ActionOutcome.VERIFIED and (
            isinstance(action_line, ActionLine) or action_line.startswith("[FALLBACK]")
        )
        non_actuation = verdict in (
            ActionOutcome.SIMULATED,
            ActionOutcome.UNCHANGED_VERIFIED,
        )
        failed = verdict is ActionOutcome.FAILED
        if not confirmed and not failed and not non_actuation:
            action_line = f"[FAILED] Solis fallback unconfirmed: {action_line}"
            failed = True
        self._fallback_status = (
            SocOperatingState.FALLBACK_VERIFIED
            if confirmed
            else SocOperatingState.FALLBACK_FAILED
            if failed
            else SocOperatingState.FALLBACK_REQUESTED
        )
        self._fallback_confirmed = confirmed
        snapshot = self._refresh_last_snapshot(
            fallback_confirmed=confirmed,
            fallback_action=action_line,
        )
        self._save()
        return snapshot

    def invalidate_fallback_confirmation(self) -> None:
        """Forget confirmation after a change to the programmed fallback request."""
        if self._fallback_status is not SocOperatingState.FALLBACK_VERIFIED:
            return
        self._fallback_confirmed = False
        self._save()

    def complete_recovery(self, *, action_line: str) -> SocMonitorSnapshot:
        """Leave the fallback or threshold block after recovered programming."""
        log.info(
            "SoC integrity: recovered from %s after %d consecutive failure(s); "
            "normal operation",
            self._fallback_status.value,
            self._consecutive_failures,
        )
        self._consecutive_failures = 0
        self._fallback_status = SocOperatingState.NORMAL
        self._fallback_confirmed = False
        self._restored_state = False
        self._reset_recovery()
        self._save()
        return self._refresh_last_snapshot(
            fallback_confirmed=False, recovery_action=action_line
        )

    # --- internals ---

    def _reset_recovery(self) -> None:
        self._recovery_since = None
        self._recovery_baseline = None
        self._recovery_last_report = None
        self._recovery_last_observed = None
        self._recovery_advanced = False
        self._recovery_ready = False

    def _advance_recovery(
        self, measurement: SocMeasurement, recovery_duration: timedelta,
        *, require_minute_cadence: bool = False,
    ) -> None:
        """Fold one passing observation into recovery progress (#117)."""
        reported_at = measurement.reported_at
        if reported_at is None:  # unreachable for a passing measurement
            self._reset_recovery()
            return
        if (
            require_minute_cadence
            and self._recovery_last_observed is not None
            and measurement.observed_at - self._recovery_last_observed > timedelta(seconds=90)
        ):
            log.warning("SoC integrity: missed recovery observation; recovery restarts")
            self._reset_recovery()
        if (
            self._recovery_last_report is not None
            and reported_at < self._recovery_last_report
        ):
            log.warning(
                "SoC integrity: report time went backwards (%s < %s); recovery restarts",
                reported_at.isoformat(),
                self._recovery_last_report.isoformat(),
            )
            self._reset_recovery()
        if self._recovery_since is None or self._recovery_baseline is None:
            self._recovery_since = measurement.observed_at
            self._recovery_baseline = reported_at
            log.info(
                "SoC integrity: passing observation; recovery from %s needs %s of "
                "stable reports",
                self._fallback_status.value,
                recovery_duration,
            )
        self._recovery_last_report = reported_at
        self._recovery_last_observed = measurement.observed_at
        if reported_at > self._recovery_baseline:
            self._recovery_advanced = True
        ready = (
            self._recovery_advanced
            and measurement.observed_at - self._recovery_since >= recovery_duration
        )
        if ready and not self._recovery_ready:
            log.info(
                "SoC integrity: stable since %s; recovery ready, computing a fresh plan",
                self._recovery_since.isoformat(),
            )
        self._recovery_ready = ready

    def _record_pass(
        self,
        measurement: SocMeasurement,
        failure_threshold: int,
        recovery_duration: timedelta,
        recover_without_fallback: bool,
    ) -> SocMonitorSnapshot:
        if self.fallback_active or (
            recover_without_fallback
            and self._fallback_status is SocOperatingState.FALLBACK_THRESHOLD
        ):
            self._advance_recovery(
                measurement, recovery_duration,
                require_minute_cadence=recover_without_fallback,
            )
            return self._snapshot(measurement, failure_threshold, self._fallback_status)
        if self._consecutive_failures:
            log.info(
                "SoC integrity: recovered after %d consecutive failure(s); normal operation",
                self._consecutive_failures,
            )
            self._consecutive_failures = 0
            self._fallback_status = SocOperatingState.NORMAL
            self._fallback_confirmed = False
            self._restored_state = False
            self._save()
        return self._snapshot(measurement, failure_threshold, SocOperatingState.NORMAL)

    def _record_failure(
        self, measurement: SocMeasurement, failure_threshold: int
    ) -> SocMonitorSnapshot:
        self._consecutive_failures += 1
        if self._recovery_since is not None:
            log.warning("SoC integrity: failure during recovery; recovery progress reset")
        self._reset_recovery()
        if self.fallback_active:
            state = self._fallback_status
        else:
            state = (
                SocOperatingState.FALLBACK_THRESHOLD
                if self._consecutive_failures >= failure_threshold
                else SocOperatingState.PENDING_FAILURE
            )
            self._fallback_status = state
        self._save()
        if state is SocOperatingState.FALLBACK_THRESHOLD:
            log.warning(
                "SoC integrity: failure %d/%d — %s; fallback-entry threshold reached",
                self._consecutive_failures,
                failure_threshold,
                measurement.reason,
            )
        else:
            log.warning(
                "SoC integrity: failure %d/%d — %s; new programming and "
                "charge-rate increases blocked",
                self._consecutive_failures,
                failure_threshold,
                measurement.reason,
            )
        return self._snapshot(measurement, failure_threshold, state)

    def _snapshot(
        self,
        measurement: SocMeasurement,
        failure_threshold: int,
        state: SocOperatingState,
    ) -> SocMonitorSnapshot:
        return SocMonitorSnapshot(
            measurement=measurement,
            consecutive_failures=self._consecutive_failures,
            failure_threshold=failure_threshold,
            state=state,
            restored_state=self._restored_state,
            fresh_observation=self._fresh_observation,
            fallback_confirmed=self.fallback_confirmed,
            recovery_since=self._recovery_since,
            recovery_ready=self.recovery_ready,
        )

    def _refresh_last_snapshot(
        self,
        *,
        fallback_confirmed: bool,
        fallback_action: str | None = None,
        recovery_action: str | None = None,
    ) -> SocMonitorSnapshot:
        if self._last_snapshot is None:
            raise RuntimeError("fallback state has no SoC observation")
        snapshot = SocMonitorSnapshot(
            measurement=self._last_snapshot.measurement,
            consecutive_failures=self._consecutive_failures,
            failure_threshold=self._last_snapshot.failure_threshold,
            state=self._fallback_status,
            restored_state=self._restored_state,
            fresh_observation=self._fresh_observation,
            fallback_confirmed=fallback_confirmed,
            fallback_action=fallback_action,
            recovery_since=self._recovery_since,
            recovery_ready=self.recovery_ready,
            recovery_action=recovery_action,
        )
        self._last_snapshot = snapshot
        return snapshot

    def _save(self) -> None:
        """Persist the failure count and fallback status; never raises into the loop."""
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(
                json.dumps(
                    {
                        "consecutive_failures": self._consecutive_failures,
                        "fallback_status": self._fallback_status.value,
                    }
                ),
                encoding="utf-8",
            )
        except OSError:
            log.warning("SoC monitor: persisting failure count failed", exc_info=True)
