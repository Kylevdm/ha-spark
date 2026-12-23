"""Wait for the supply guard to open after a setup or reload (#1058).

``async_setup_entry`` starts the guard in a background task that
``async_block_till_done`` does not wait for. A write made straight after a
setup or reload can meet a closed guard and be refused with ``limits``, which is
correct behaviour. Tests that write after a setup or reload call this first.

The test clock is frozen, so the wait is bounded by a count of short real sleeps
rather than by a timeout.
"""

import time

from homeassistant.core import HomeAssistant

from custom_components.ha_spark import SparkConfigEntry

_POLLS = 500
_INTERVAL_S = 0.01


def _open(entry: SparkConfigEntry) -> bool:
    # Read fresh each time: a reload replaces runtime_data.
    guard = entry.runtime_data.guard
    return guard is None or guard.boundary_open


async def wait_guard_open(hass: HomeAssistant, entry: SparkConfigEntry) -> None:
    """Return once the entry's supply guard is open, or it has no guard."""
    for _ in range(_POLLS):
        if _open(entry):
            return
        await hass.async_add_executor_job(time.sleep, _INTERVAL_S)
    if not _open(entry):
        raise AssertionError(f"supply guard did not open after {_POLLS} polls")
