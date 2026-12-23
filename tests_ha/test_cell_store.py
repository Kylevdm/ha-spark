"""A saved stop's fields must fit its reason, by the add-on's own rule (#1062).

``CellStore.async_load`` reads the file straight from disk here. A stop whose
pack or voltage doesn't fit its reason is refused by the add-on, and with it
the whole cell safety status of every bank, so such a file is a lost record
like any other: the load returns None and every checked bank is stopped.
"""
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.ha_spark.cell_safety import Stop, Trigger
from custom_components.ha_spark.cell_store import CellStore

NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
AT = datetime(2026, 11, 2, 11, 59, tzinfo=UTC)

# Each reason in the shape the check itself produces, and the Stop it loads as.
VALID: dict[str, dict[str, Any]] = {
    "cell_high": {"reason": "cell_high", "at": "2026-11-02T11:59:00+00:00",
                  "pack_id": "pack_a", "volts": 3.7, "end": None, "known": False},
    "pack_lost": {"reason": "pack_lost", "at": "2026-11-02T11:59:00+00:00",
                  "pack_id": "pack_a", "volts": 3.45, "end": None, "known": False},
    "no_reading": {"reason": "no_reading", "at": "2026-11-02T11:59:00+00:00",
                   "pack_id": "pack_a", "volts": None, "end": None, "known": False},
    "record_lost": {"reason": "record_lost", "at": "2026-11-02T11:59:00+00:00",
                    "pack_id": None, "volts": None, "end": None, "known": False},
}
LOADS_AS = {
    "cell_high": Stop(Trigger("cell_high", AT, "pack_a", 3.7), None),
    "pack_lost": Stop(Trigger("pack_lost", AT, "pack_a", 3.45), None),
    "no_reading": Stop(Trigger("no_reading", AT, "pack_a", None), None),
    "record_lost": Stop(Trigger("record_lost", AT, None, None), None),
}

# Each reason with one field wrong at a time: a pack missing where the reason
# needs one, a voltage missing where it needs one, and either present where the
# reason has none.
WRONG = [
    ("cell_high", "pack_id", None),
    ("cell_high", "volts", None),
    ("pack_lost", "pack_id", None),
    ("pack_lost", "volts", None),
    ("no_reading", "pack_id", None),
    ("no_reading", "volts", 3.7),
    ("record_lost", "pack_id", "pack_a"),
    ("record_lost", "volts", 3.7),
]


@pytest.fixture
def hass_storage() -> dict[str, Any]:
    return {}


@pytest.fixture
def hass_config_dir(tmp_path: Path) -> str:
    return str(tmp_path)


@pytest.fixture
def store(hass: HomeAssistant) -> CellStore:
    return CellStore(hass, "test")


def write(hass: HomeAssistant, store: CellStore, stops: dict[str, dict[str, Any]]) -> None:
    """The entry's file, as a hand edit would leave it."""
    path = Path(hass.config.path(".storage", store.key))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "minor_version": 1, "key": store.key,
                                "data": {"stops": stops, "summaries": []}}))


@pytest.mark.parametrize("reason", list(VALID))
async def test_each_reason_in_its_valid_shape_loads_as_the_same_stop(
    hass: HomeAssistant, store: CellStore, reason: str,
) -> None:
    write(hass, store, {"bank": VALID[reason]})
    saved = await store.async_load(NOW)
    assert saved is not None
    assert saved.stops == {"bank": LOADS_AS[reason]}
    assert saved.summaries == ()


@pytest.mark.parametrize(("reason", "field", "value"), WRONG)
async def test_a_stop_whose_field_does_not_fit_its_reason_loses_the_record(
    hass: HomeAssistant, store: CellStore, reason: str, field: str, value: Any,
) -> None:
    write(hass, store, {"bank": {**VALID[reason], field: value}})
    assert await store.async_load(NOW) is None


async def test_one_stop_that_breaks_the_rule_loses_the_whole_record(
    hass: HomeAssistant, store: CellStore,
) -> None:
    write(hass, store, {
        "bank": VALID["cell_high"],
        "bank2": {**VALID["cell_high"], "pack_id": None},
    })
    assert await store.async_load(NOW) is None
