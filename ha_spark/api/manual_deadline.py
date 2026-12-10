"""Preview when a temporary manual control session would end (#883).

A copy of the integration's `transitions.manual_deadline`, for display only: the
integration decides the deadline. Both copies are pinned by
`tests/fixtures/contract/manual_deadlines.json`.
"""
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from ha_spark.api.contract import IntegrationLink, manual_clock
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


def manual_preview(
    link: IntegrationLink | None, duration: Duration, now: datetime,
) -> dict[str, str | None]:
    """Preview only; the integration resolves and checks the deadline at transition time."""
    preview: dict[str, str | None] = dict(
        duration=duration, deadline=None, zone=None, local_time=None, local_date=None,
        day=None, reason=None,
    )
    if duration == "until_resumed":
        return preview
    clock = manual_clock(link, now)
    deadline: datetime | None
    if duration == "one_hour":
        deadline = now.astimezone(UTC) + timedelta(hours=1)
    elif link and link.snapshot and link.snapshot.api_version < 8:
        return {**preview, "reason": "integration_update_required"}
    elif clock is None:
        return {**preview, "reason": "deadline_unknown"}
    else:
        deadline = manual_deadline(duration, now, *clock)
        assert deadline is not None
    preview["deadline"] = deadline.isoformat()
    if clock is not None:
        zone, _ = clock
        local = deadline.astimezone(zone)
        preview.update(zone=zone.key, local_time=local.strftime("%H:%M"),
                       local_date=local.date().isoformat(),
                       day="today" if local.date() == now.astimezone(zone).date() else "tomorrow")
    return preview
