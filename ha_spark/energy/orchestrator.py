"""The proactive orchestrator: the single chokepoint between the habit API and
acting on its predictions.

The standing design decision is one decision path that always computes
``predict_actions(context)`` and logs the predictions. The site operating mode
sets its advisory decision mode; any future hardware action must go through the
daemon's write gate, not actuate here.

This is the decision/audit *skeleton*. The current predicted actions
(``suggest_away_context``, ``reduce_overnight_charge``) are advisory strings
with no HA service mapping, so every decision is ``advisory`` for now. The seam
where actuation hangs off is :func:`decide_outcome` — see its docstring.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from ha_spark.config import Settings
from ha_spark.energy import habits
from ha_spark.energy.context import ContextStore, read_context
from ha_spark.energy.eval import actual_kwh_by_date
from ha_spark.energy.forecast import load_timezone
from ha_spark.energy.ledger import ForecastLedger, read_signal_history
from ha_spark.ha.statistics import statistics_during_period
from ha_spark.logging import get_logger

log = get_logger(__name__)


@dataclass(frozen=True)
class Decision:
    """One audited decision: the prediction plus what the orchestrator did with it."""

    action: str
    confidence: float
    reason: str
    mode: str  # off | simulate | on
    outcome: str  # advisory | simulated | executed


def decide_outcome(action: str, mode: str) -> str:
    """Outcome for one predicted action under the proactive ``mode``.

    ponytail: no predicted action actuates an HA service yet, so the outcome is
    always ``advisory`` regardless of mode. When an action becomes actuating,
    gate it here — return ``executed`` when ``mode == "on"`` else ``simulated``
    — and have :func:`orchestrate` perform the ``call_service`` only for
    ``executed``. Same decision path; flipping the flag is the only change.
    Upgrade path: a config field naming the entity/service to actuate.
    """
    return "advisory"


def decisions_for(ctx: habits.HabitContext, mode: str) -> list[Decision]:
    """Pure: map the habit API's predictions to audited decisions (no IO)."""
    return [
        Decision(p.action, p.confidence, p.reason, mode, decide_outcome(p.action, mode))
        for p in habits.predict_actions(ctx)
    ]


async def _gather_context(settings: Settings, *, read_only: bool) -> habits.HabitContext:
    """Assemble tomorrow's HabitContext from recorded history (occupancy, away
    facts, learned away factor) — the same inputs ``ha-spark learn-factors`` reports.
    """
    tz = load_timezone(settings.timezone)
    tomorrow = (datetime.now(tz) + timedelta(days=1)).date()
    since = datetime.now(UTC) - timedelta(days=settings.profile_history_days)

    if read_only:
        samples = await read_signal_history(settings.db_path, "occupancy_home_frac", since)
        occ_samples = [(ts, value) for ts, value in samples if 0.0 <= value <= 1.0]
        facts = await read_context(settings.db_path)
        active = [e for e in facts if e.start_date <= tomorrow <= e.end_date]
    else:
        async with ForecastLedger(settings.db_path) as ledger:
            occ_samples = await ledger.signal_history("occupancy_home_frac", since)
        async with ContextStore(settings.db_path) as store:
            active = await store.active_on(tomorrow)
            facts = await store.list_all()

    away_dates: set[date] = set()
    for e in facts:
        if e.kind != "away":
            continue
        d, end = e.start_date, e.end_date
        if read_only:  # Only days in the requested statistics can inform the away factor.
            d = max(d, since.date())
            end = min(end, tomorrow)
        while d <= end:
            away_dates.add(d)
            d += timedelta(days=1)

    # The learned away factor only sharpens an away prediction; if the history
    # fetch fails, fall back to None so predictions still fire (old behavior).
    factor: float | None = None
    if away_dates or not read_only:
        try:
            rows = await statistics_during_period(
                settings.ha_websocket_url,
                settings.auth_token,
                settings.consumption_energy_entity,
                since,
                period="day",
                timeout=settings.ha_timeout,
            )
            factor, _ = habits.learn_away_factor(actual_kwh_by_date(rows), away_dates)
        except Exception:
            if read_only:
                log.warning("Learned away-factor read failed")
            else:
                log.warning("Learned away-factor fetch failed; using configured default",
                            exc_info=True)

    return habits.HabitContext(
        target_date=tomorrow,
        predicted_occupancy=habits.predict_occupancy(occ_samples, tomorrow, tz),
        away_active=any(e.kind == "away" for e in active),
        learned_away_factor=factor,
    )


async def orchestrate(settings: Settings, *, read_only: bool = False) -> list[Decision]:
    """Request the habit API's predictions for tomorrow, decide + log each, return them.

    Nothing is executed yet (every outcome is ``advisory``); this is the seam
    later proactivity hangs off. Observe and unhealthy authority are simulated.
    """
    from ha_spark.devices.execution import Ownership, execution_context

    context = execution_context()
    # This is independently planned advisory work, including on read-only API requests.
    with context.planning():
        ctx = await _gather_context(settings, read_only=read_only)
        actuates = any(
            device.type == "inverter"
            and context.gate.mode_for(Ownership.CHARGING, device, settings) == "on"
            for device in settings.devices
        )
    decisions = decisions_for(ctx, "on" if actuates else "simulate")
    if read_only:
        if decisions:
            log.info("Proactive decisions available")
        return decisions
    for d in decisions:
        log.info(
            "Proactive decision [mode=%s -> %s] %s (%.0f%% confidence): %s",
            d.mode,
            d.outcome,
            d.action,
            d.confidence * 100,
            d.reason,
        )
    return decisions
