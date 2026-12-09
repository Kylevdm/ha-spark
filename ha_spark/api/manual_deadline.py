"""Preview when a temporary manual control session would end (#883).

A copy of the integration's `transitions.manual_deadline`, for display only: the
integration decides the deadline. Both copies are pinned by
`tests/fixtures/contract/manual_deadlines.json`.
"""
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from ha_spark.daemon_channel import Duration


def manual_deadline(
    duration: Duration, now: datetime, zone: ZoneInfo, at: time = time(7),
) -> datetime | None:
    """Resolve once: first fold, or the first valid minute after a spring gap."""
    now = now.astimezone(UTC)
    if duration == "until_resumed":
        return None
    if duration == "one_hour":
        return now + timedelta(seconds=3600)
    day = now.astimezone(zone).date()
    for offset in (0, 1):
        wall = datetime.combine(day + timedelta(days=offset), at.replace(tzinfo=None))
        while True:
            candidate = wall.replace(tzinfo=zone, fold=0).astimezone(UTC)
            if candidate.astimezone(zone).replace(tzinfo=None) == wall:
                break
            wall = (wall + timedelta(minutes=1)).replace(second=0, microsecond=0)
        if candidate > now:
            return candidate
    raise ValueError("invalid deadline")
