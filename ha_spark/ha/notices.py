"""Observe successful daemon notifications without passing any send content."""

from collections.abc import Callable
from typing import Literal

from ha_spark.ha.rest import HomeAssistantRest, notify
from ha_spark.logging import get_logger

log = get_logger(__name__)

NoticeKind = Literal[
    "hold_remapped", "hold_degraded", "hold_not_released", "fallback_entered", "fallback_left",
    "hold_dropped", "authority_fault", "hold_kept_on_shutdown", "optimise_readiness",
    "clock_synced", "clock_sync_failing", "v2l_needed", "v2l_request", "v2l_unplug", "v2l_plug_in",
    "export_accepted", "export_started", "export_cleanup", "export_clock", "export_aborted",
    "export_unverified", "other",
]
_observer: Callable[[NoticeKind], None] | None = None


def set_observer(observer: Callable[[NoticeKind], None] | None) -> None:
    global _observer
    _observer = observer


def notice_sent(kind: NoticeKind) -> None:
    try:
        if _observer is not None:
            _observer(kind)
    except Exception:  # noqa: BLE001 - capture must not affect the send or its deduplication
        log.warning("Activity capture failed")


async def send_notice(
    rest: HomeAssistantRest, service: str, title: str, message: str, kind: NoticeKind,
) -> None:
    await notify(rest, service, title, message)
    notice_sent(kind)
