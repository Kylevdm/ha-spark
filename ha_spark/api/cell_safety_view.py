"""Display sentences for one bank's cell safety state (#996 D8).

Pure wording: fixed codes, ids, times and checked numbers become plain English.
The browser shows these sentences verbatim and never builds one itself.
"""

from __future__ import annotations

from ha_spark.api.snapshot_v4 import BankCellSafety
from ha_spark.energy.forecast import load_timezone

_UNAVAILABLE = {
    "no_cell_voltages": "No cell safety check: no cell voltages mapped.",
    "mapping_invalid": "No cell safety check: the battery pack mapping isn't valid.",
    "gate_closed": "No cell safety check: the battery packs can't be used right now.",
}
_MODE_WORDS = {
    "observe": "Observe",
    "protect": "Protect",
    "optimise": "Optimise",
}


def _volts(value: float) -> str:
    """Volts up to 3 decimals, without trailing zeros."""
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return text or "0"


def _cause(bank: BankCellSafety) -> str:
    reason = bank.reason
    if reason == "cell_high":
        assert bank.pack_id is not None and bank.cell_v is not None
        return f"a cell in pack {bank.pack_id} reached {_volts(bank.cell_v)} V"
    if reason == "pack_lost":
        assert bank.pack_id is not None and bank.cell_v is not None
        return (f"pack {bank.pack_id} stopped reporting its cells near full, "
                f"last at {_volts(bank.cell_v)} V")
    if reason == "no_reading":
        assert bank.pack_id is not None
        return f"pack {bank.pack_id} has given no cell reading"
    if reason == "record_lost":
        return "the record of earlier cell stops is missing or unreadable"
    raise ValueError("invalid stop reason")


def cell_safety_sentence(
    bank: BankCellSafety,
    household_time_zone: str,
    mode: str | None,
    manual_session: bool,
) -> str:
    """One bank's cell safety state as one sentence for Home and the plan."""
    if bank.state == "watching":
        return "Watching the battery cells."
    if bank.state == "unavailable":
        reason = bank.reason
        assert reason in _UNAVAILABLE
        return _UNAVAILABLE[reason]
    cause = _cause(bank)
    if bank.state == "stopped":
        until = _until(bank, household_time_zone)
        return f"Charging stopped {until}: {cause}."
    if bank.state == "stopping":
        until = _until(bank, household_time_zone)
        return f"Stopping the charge {until}: {cause}."
    where = "Temporary manual control" if manual_session else _MODE_WORDS.get(mode or "")
    if where is None:
        return f"Not cut: {cause}."
    return f"Not cut in {where}: {cause}."


def _until(bank: BankCellSafety, household_time_zone: str) -> str:
    if bank.end is None:
        return "until ha-spark can confirm that this charge window is over"
    return f"until {bank.end.astimezone(load_timezone(household_time_zone)):%H:%M}"
