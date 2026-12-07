"""Tests for gathering planner inputs from HA."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from ha_spark.config import Settings
from ha_spark.energy import sources
from ha_spark.energy.models import DispatchSlot, FlexibilityEvent, LoadForecast
from ha_spark.energy.planner import compute_plan
from ha_spark.energy.soc_integrity import SocMeasurement, SocStatus
from ha_spark.energy.sources import build_config, build_schedule, gather_inputs, pre_window_drain
from ha_spark.energy.tariff import fixed_schedule
from ha_spark.ha.rest import HomeAssistantRest
from tests.octopus_helpers import agreement_failure, agreement_payload, token_response
from tests.solar_source_helpers import entities_source

BASE = "http://ha.test/api"
_HOUSEHOLD_TZ = ZoneInfo("Europe/London")
# A daytime replan (12:00 BST): the served day of the default 23:30-05:30
# window is tomorrow, so the tomorrow solar entity is the served-day source.
_DAYTIME_NOW = datetime(2026, 6, 8, 12, 0, tzinfo=_HOUSEHOLD_TZ)


def _state(
    eid: str,
    state: str,
    attrs: dict[str, Any] | None = None,
    *,
    last_reported: str | None = "now",
) -> httpx.Response:
    """A state payload. ``last_reported`` defaults to a just-now timestamp."""
    body: dict[str, Any] = {"entity_id": eid, "state": state, "attributes": attrs or {}}
    if last_reported == "now":
        body["last_reported"] = datetime.now(UTC).isoformat()
    elif last_reported is not None:
        body["last_reported"] = last_reported
    return httpx.Response(200, json=body)


def _settings() -> Settings:
    return Settings(
        ha_url="http://ha.test",
        ha_token="t",
        soc_entity="sensor.soc",
        battery_voltage_entity="sensor.volt",
        solar_tomorrow_entity="sensor.solar",
        dispatch_entity="binary_sensor.dispatch",
        ev_status_entity="sensor.ev",
        ha_template_charge_needed_entity="sensor.tmpl",
    )


def test_build_config_threads_export_limits_to_the_pure_planner() -> None:
    cfg = build_config(
        Settings(
            battery_discharge_ceiling_kw=3.2,
            dno_export_limit_kw=7.36,
            supply_max_current_a=60.0,
            supply_voltage_v=230.0,
        ),
        voltage_v=51.0,
    )

    assert cfg.battery_discharge_ceiling_kw == 3.2
    assert cfg.dno_export_limit_kw == 7.36
    assert cfg.supply_max_current_a == 60.0
    assert cfg.supply_voltage_v == 230.0


@pytest.mark.parametrize(
    ("now", "window_start", "window_end", "expected_start", "expected_first_slot"),
    [
        pytest.param(
            datetime(2026, 10, 4, 23, 45, tzinfo=_HOUSEHOLD_TZ),
            time(23, 30),
            time(5, 30),
            datetime(2026, 10, 4, 23, 30, tzinfo=_HOUSEHOLD_TZ),
            47.0,
            id="overnight-before-midnight-inside-window",
        ),
        pytest.param(
            datetime(2026, 10, 5, 0, 30, tzinfo=_HOUSEHOLD_TZ),
            time(23, 30),
            time(5, 30),
            datetime(2026, 10, 4, 23, 30, tzinfo=_HOUSEHOLD_TZ),
            47.0,
            id="overnight-after-midnight-inside-window",
        ),
        pytest.param(
            datetime(2026, 10, 5, 12, 0, tzinfo=_HOUSEHOLD_TZ),
            time(23, 30),
            time(5, 30),
            datetime(2026, 10, 5, 23, 30, tzinfo=_HOUSEHOLD_TZ),
            47.0,
            id="overnight-during-day",
        ),
        pytest.param(
            datetime(2026, 10, 5, 1, 0, tzinfo=_HOUSEHOLD_TZ),
            time(0, 30),
            time(4, 30),
            datetime(2026, 10, 5, 0, 30, tzinfo=_HOUSEHOLD_TZ),
            1.0,
            id="same-day-window-inside-window",
        ),
        pytest.param(
            datetime(2026, 10, 5, 6, 0, tzinfo=_HOUSEHOLD_TZ),
            time(0, 30),
            time(4, 30),
            datetime(2026, 10, 6, 0, 30, tzinfo=_HOUSEHOLD_TZ),
            1.0,
            id="same-day-window-after-window",
        ),
        pytest.param(
            datetime(2026, 10, 5, 5, 30, tzinfo=_HOUSEHOLD_TZ),
            time(23, 30),
            time(5, 30),
            datetime(2026, 10, 5, 23, 30, tzinfo=_HOUSEHOLD_TZ),
            47.0,
            id="overnight-window-end-is-exclusive",
        ),
        pytest.param(
            datetime(2026, 10, 5, 4, 30, tzinfo=_HOUSEHOLD_TZ),
            time(0, 30),
            time(4, 30),
            datetime(2026, 10, 6, 0, 30, tzinfo=_HOUSEHOLD_TZ),
            1.0,
            id="same-day-window-end-is-exclusive",
        ),
        pytest.param(
            datetime(2026, 10, 5, 23, 30, tzinfo=_HOUSEHOLD_TZ),
            time(23, 30),
            time(5, 30),
            datetime(2026, 10, 5, 23, 30, tzinfo=_HOUSEHOLD_TZ),
            47.0,
            id="overnight-window-start-is-inclusive",
        ),
        pytest.param(
            datetime(2026, 10, 5, 0, 30, tzinfo=_HOUSEHOLD_TZ),
            time(0, 30),
            time(4, 30),
            datetime(2026, 10, 5, 0, 30, tzinfo=_HOUSEHOLD_TZ),
            1.0,
            id="same-day-window-start-is-inclusive",
        ),
        pytest.param(
            datetime(2026, 10, 5, 0, 10, tzinfo=_HOUSEHOLD_TZ),
            time(0, 30),
            time(4, 30),
            datetime(2026, 10, 5, 0, 30, tzinfo=_HOUSEHOLD_TZ),
            1.0,
            id="same-day-window-before-opening-today",
        ),
    ],
)
@respx.mock
async def test_gather_inputs_starts_now_and_locates_the_running_or_next_window(
    monkeypatch: pytest.MonkeyPatch,
    now: datetime,
    window_start: time,
    window_end: time,
    expected_start: datetime,
    expected_first_slot: float,
) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(
            total_kwh=1128.0, slots=tuple(float(i) for i in range(48)), source="test"
        )

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    monkeypatch.setattr(sources, "datetime", _frozen_clock(now))
    respx.route(method="GET").mock(return_value=httpx.Response(404))
    settings = _settings().model_copy(update={
        "charge_window_start": window_start.strftime("%H:%M"),
        "charge_window_end": window_end.strftime("%H:%M"),
    })
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        inputs, _, _ = await gather_inputs(settings, rest, source=entities_source(settings))
    assert inputs.geometry is not None
    assert inputs.geometry.window_start == expected_start
    assert expected_start.hour * 2 + expected_start.minute // 30 == expected_first_slot
    assert inputs.horizon_start == now.replace(
        minute=now.minute // 30 * 30, second=0, microsecond=0
    )
    assert inputs.load_slots is not None
    assert inputs.load_slots[0] == now.hour * 2 + now.minute // 30


@respx.mock
async def test_gather_inputs_parses_live_state(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    # Frozen at a daytime replan (12:00 BST, before the 13:00 dispatch below):
    # the served day is tomorrow, so the tomorrow entity is the served-day
    # source (#398).
    monkeypatch.setattr(sources, "datetime", _frozen_clock(_DAYTIME_NOW))
    monkeypatch.setattr(sources, "predict_home_load", fake_load)

    respx.get(f"{BASE}/states/sensor.soc").mock(return_value=_state("sensor.soc", "30"))
    respx.get(f"{BASE}/states/sensor.volt").mock(return_value=_state("sensor.volt", "51"))
    respx.get(f"{BASE}/states/sensor.solar").mock(return_value=_state("sensor.solar", "8.75"))
    respx.get(f"{BASE}/states/sensor.ev").mock(return_value=_state("sensor.ev", "Charging"))
    respx.get(f"{BASE}/states/sensor.tmpl").mock(return_value=_state("sensor.tmpl", "19.0"))
    respx.get(f"{BASE}/states/binary_sensor.dispatch").mock(
        return_value=_state(
            "binary_sensor.dispatch",
            "off",
            {
                "planned_dispatches": [
                    {"start": "2026-06-08T13:00:00+01:00", "end": "2026-06-08T13:30:00+01:00",
                     "charge_in_kwh": -2.0, "source": "SMART"}
                ]
            },
        )
    )

    s = _settings()
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, cfg, forecast = await gather_inputs(s, rest, source=entities_source(s))

    assert inputs.soc_now == 30.0
    assert inputs.soc.ok is True
    assert inputs.soc.value == 30.0
    assert inputs.soc.status is SocStatus.OK
    assert cfg.voltage_v == 51.0
    assert inputs.solar_tomorrow_kwh == 8.75
    assert inputs.predicted_home_load_kwh == 24.0
    assert inputs.ev_charging is True
    assert inputs.ev_hold_charging is True
    assert inputs.ha_template_needed == 19.0
    assert len(inputs.dispatches) == 1
    assert inputs.dispatches[0].source == "SMART"
    assert forecast.source == "test"


@respx.mock
async def test_disconnected_ev_evidence_drops_dispatch_from_every_planner_use(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    now = datetime.now(UTC)
    horizon = now.replace(hour=23, minute=30, second=0, microsecond=0)
    if horizon <= now:
        horizon += timedelta(days=1)
    paid_start = horizon + timedelta(hours=17)
    paid_end = paid_start + timedelta(minutes=30)
    dispatch = {
        "start": paid_start.isoformat(),
        "end": paid_end.isoformat(),
        "charge_in_kwh": -2.0,
        "source": "SMART",
    }
    respx.get(f"{BASE}/states/sensor.soc").mock(
        return_value=_state("sensor.soc", "80")
    )
    respx.get(f"{BASE}/states/binary_sensor.dispatch").mock(
        return_value=_state(
            "binary_sensor.dispatch", "off", {"planned_dispatches": [dispatch]}
        )
    )
    respx.get(f"{BASE}/states/sensor.ev_plug").mock(
        return_value=_state("sensor.ev_plug", " EV Disconnected ")
    )
    respx.get(f"{BASE}/states/sensor.ev").mock(return_value=_state("sensor.ev", "Paused"))
    respx.get(f"{BASE}/states/sensor.rate").mock(
        return_value=_state("sensor.rate", "0.20", {"is_intelligent_adjusted": False})
    )
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    settings = _settings().model_copy(
        update={
            "export_event_provider": "axle",
            "ev_plug_entity": "sensor.ev_plug",
            "octopus_rate_entity": "sensor.rate",
        }
    )
    caplog.set_level("INFO", logger="ha_spark.energy.sources")
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        inputs, cfg, _src = await gather_inputs(settings, rest, source=entities_source(settings))

    assert inputs.dispatches == ()
    assert len(inputs.unrated_dispatches) == 1
    assert inputs.unrated_dispatches[0].start == paid_start
    assert inputs.unrated_dispatches[0].end == paid_end
    dropped = [
        record.getMessage()
        for record in caplog.records
        if record.name == "ha_spark.energy.sources"
        and "Dropped contradicted dispatch" in record.getMessage()
    ]
    assert len(dropped) == 1
    assert paid_start.isoformat() in dropped[0]
    assert paid_end.isoformat() in dropped[0]
    assert "EV plug: EV Disconnected" in dropped[0]
    event = FlexibilityEvent(
        start=paid_start,
        end=paid_end,
        direction="export",
        updated_at=now,
        rate_gbp_kwh=1.0,
    )
    planning_inputs = replace(
        inputs,
        load_slots=(0.0,) * 48,
        solar_slots=(0.0,) * 48,
        horizon_start=horizon,
        flexibility_event=event,
    )
    schedule = build_schedule(settings, planning_inputs, cfg)
    paid_slot_index = int((paid_start - horizon).total_seconds() // 1800)
    assert schedule.controlled_windows == ()
    assert schedule.cheap_fracs[paid_slot_index] == 0.0

    plan = compute_plan(planning_inputs, cfg, schedule)
    assert plan.charge_intent is not None
    assert plan.charge_intent.holds == ()
    assert plan.charge_intent.unrated_holds == ((paid_start, paid_end),)
    assert plan.charge_intent.export is not None
    assert paid_start in plan.charge_intent.export.selected_slots
    assert all("Octopus dispatch hold" not in skip.reason for skip in plan.export_skips)


@pytest.mark.parametrize(
    ("dispatch_state", "extra_attributes", "expected_count"),
    [("on", {}, 1), ("off", {"current_start": "2026-10-03T14:00:00"}, 0)],
    ids=["entity-on", "off-with-leftover-current-start"],
)
@respx.mock
async def test_live_dispatch_beats_disconnected_plug_in_gather_inputs(
    monkeypatch: pytest.MonkeyPatch,
    dispatch_state: str,
    extra_attributes: dict[str, str],
    expected_count: int,
) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    now = datetime.now(UTC)
    slot = {
        "start": (now + timedelta(hours=1)).isoformat(),
        "end": (now + timedelta(hours=2)).isoformat(),
    }
    respx.get(f"{BASE}/states/binary_sensor.dispatch").mock(
        return_value=_state(
            "binary_sensor.dispatch",
            dispatch_state,
            {"planned_dispatches": [slot], **extra_attributes},
        )
    )
    respx.get(f"{BASE}/states/sensor.ev_plug").mock(
        return_value=_state("sensor.ev_plug", "EV Disconnected")
    )
    respx.get(f"{BASE}/states/sensor.ev").mock(return_value=_state("sensor.ev", "Paused"))
    respx.get(f"{BASE}/states/sensor.rate").mock(
        return_value=_state("sensor.rate", "0.20", {"is_intelligent_adjusted": False})
    )
    respx.route(method="GET").mock(return_value=httpx.Response(404))
    settings = _settings().model_copy(
        update={"ev_plug_entity": "sensor.ev_plug", "octopus_rate_entity": "sensor.rate"}
    )

    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        inputs, _cfg, _src = await gather_inputs(settings, rest, source=entities_source(settings))

    assert len(inputs.dispatches) == expected_count
    dispatch_reads = [
        call
        for call in respx.calls
        if str(call.request.url).endswith("/states/binary_sensor.dispatch")
    ]
    assert len(dispatch_reads) == 1


@pytest.mark.parametrize(
    ("adjusted_value", "expected_count"),
    [(True, 1), (" TRUE ", 1), (False, 0), ("yes", 0), (1, 0)],
    ids=["bool-true", "string-true", "bool-false", "other-string", "integer"],
)
@respx.mock
async def test_adjusted_rate_evidence_is_strictly_coerced(
    monkeypatch: pytest.MonkeyPatch, adjusted_value: object, expected_count: int
) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    now = datetime.now(UTC)
    slot = {
        "start": (now + timedelta(hours=1)).isoformat(),
        "end": (now + timedelta(hours=2)).isoformat(),
    }
    respx.get(f"{BASE}/states/binary_sensor.dispatch").mock(
        return_value=_state(
            "binary_sensor.dispatch", "off", {"planned_dispatches": [slot]}
        )
    )
    respx.get(f"{BASE}/states/sensor.ev_plug").mock(
        return_value=_state("sensor.ev_plug", "EV Disconnected")
    )
    respx.get(f"{BASE}/states/sensor.ev").mock(return_value=_state("sensor.ev", "Paused"))
    respx.get(f"{BASE}/states/sensor.rate").mock(
        return_value=_state(
            "sensor.rate", "0.20", {"is_intelligent_adjusted": adjusted_value}
        )
    )
    respx.route(method="GET").mock(return_value=httpx.Response(404))
    settings = _settings().model_copy(
        update={"ev_plug_entity": "sensor.ev_plug", "octopus_rate_entity": "sensor.rate"}
    )

    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        inputs, _cfg, _src = await gather_inputs(settings, rest, source=entities_source(settings))

    assert len(inputs.dispatches) == expected_count


@pytest.mark.parametrize(
    ("adjusted_value", "expected"),
    [(True, True), (" true ", True), (False, False), ("yes", False), (1, False), (None, None)],
    ids=["bool-true", "string-true", "bool-false", "other-string", "integer", "unset"],
)
@respx.mock
async def test_dispatch_evidence_reader_coerces_adjusted_rate(
    adjusted_value: object, expected: bool | None
) -> None:
    respx.get(f"{BASE}/states/sensor.rate").mock(
        return_value=_state(
            "sensor.rate", "0.20", {"is_intelligent_adjusted": adjusted_value}
        )
    )
    settings = _settings().model_copy(
        update={
            "ev_plug_entity": "",
            "ev_status_entity": "",
            "octopus_rate_entity": "sensor.rate",
        }
    )
    slot = DispatchSlot(datetime(2026, 10, 3, 14, 0), datetime(2026, 10, 3, 15, 0))
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        reading = await sources.read_dispatch_evidence(
            settings, rest, planned_dispatches=(slot,), live_dispatch=False
        )

    assert reading.evidence.rate_adjusted is expected


@respx.mock
async def test_gather_inputs_skips_plug_and_rate_reads_without_dispatches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    plug = respx.get(f"{BASE}/states/sensor.ev_plug").mock(
        return_value=_state("sensor.ev_plug", "EV Connected")
    )
    rate = respx.get(f"{BASE}/states/sensor.rate").mock(
        return_value=_state("sensor.rate", "0.20", {"is_intelligent_adjusted": False})
    )
    ev_status = respx.get(f"{BASE}/states/sensor.ev").mock(
        return_value=_state("sensor.ev", "Paused")
    )
    respx.get(f"{BASE}/states/binary_sensor.dispatch").mock(
        return_value=_state("binary_sensor.dispatch", "off", {"planned_dispatches": []})
    )
    respx.route(method="GET").mock(return_value=httpx.Response(404))
    settings = _settings().model_copy(
        update={"ev_plug_entity": "sensor.ev_plug", "octopus_rate_entity": "sensor.rate"}
    )

    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        inputs, _cfg, _src = await gather_inputs(settings, rest, source=entities_source(settings))

    assert inputs.dispatches == ()
    assert ev_status.call_count == 1
    assert plug.called is False
    assert rate.called is False


@respx.mock
async def test_gather_inputs_tolerates_missing_entities(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    s = _settings()
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, cfg, _ = await gather_inputs(s, rest, source=entities_source(s))

    assert inputs.soc_now == 0.0
    assert inputs.soc.ok is False
    assert inputs.soc.status is SocStatus.READ_FAILED
    assert cfg.voltage_v == s.battery_voltage_v  # fell back to config default
    assert inputs.dispatches == ()
    assert any("Could not read sensor.volt" in record.getMessage() for record in caplog.records)


@respx.mock
async def test_gather_inputs_skips_unset_optional_entities(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    blank_entity = respx.get(f"{BASE}/states/").mock(return_value=httpx.Response(404))
    respx.get(f"{BASE}/states/sensor.soc").mock(return_value=httpx.Response(404))

    s = _settings().model_copy(
        update={
            "battery_voltage_entity": "",
            "solar_tomorrow_entity": "",
            "ev_status_entity": "",
            "ha_template_charge_needed_entity": "",
            "dispatch_entity": "",
            "latitude": 51.5,
            "longitude": -0.1,
        }
    )
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, cfg, _ = await gather_inputs(s, rest, source=entities_source(s))

    assert blank_entity.called is False
    assert not any("Could not read  (" in record.getMessage() for record in caplog.records)
    assert cfg.voltage_v == s.battery_voltage_v
    assert inputs.solar_tomorrow_kwh == 0.0
    assert inputs.ev_charging is False
    assert inputs.ha_template_needed is None


@respx.mock
async def test_gather_inputs_reads_axle_event_source(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    now = datetime.now(UTC)
    event = {
        "start_time": (now + timedelta(hours=1)).isoformat(),
        "end_time": (now + timedelta(hours=2)).isoformat(),
        "import_export": "export",
        "updated_at": datetime.now(UTC).isoformat(),
    }
    respx.get("http://axle.test/vpp/home-assistant/event").mock(
        return_value=httpx.Response(200, json=event)
    )
    respx.route(method="GET", url__startswith=BASE).mock(return_value=httpx.Response(404))

    s = Settings(
        ha_url="http://ha.test",
        ha_token="t",
        export_event_provider="axle",
        axle_api_url="http://axle.test",
        axle_api_key="secret-token",
    )
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, _, _ = await gather_inputs(s, rest, source=entities_source(s))

    assert inputs.flexibility_event is not None
    assert inputs.flexibility_event.direction == "export"
    assert inputs.flexibility_event_trusted is True


@respx.mock
async def test_gather_inputs_degrades_on_malformed_axle_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.get("http://axle.test/vpp/home-assistant/event").mock(
        return_value=httpx.Response(200, json={"start_time": "not-a-timestamp"})
    )
    respx.route(method="GET", url__startswith=BASE).mock(return_value=httpx.Response(404))

    s = Settings(
        ha_url="http://ha.test",
        ha_token="t",
        export_event_provider="axle",
        axle_api_url="http://axle.test",
        axle_api_key="secret-token",
    )
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, cfg, _ = await gather_inputs(s, rest, source=entities_source(s))

    assert inputs.flexibility_event is None
    assert inputs.flexibility_event_trusted is False
    assert build_schedule(s, inputs, cfg).export_prices == ()


def test_pre_window_drain_daily_fallback() -> None:
    fc = LoadForecast(total_kwh=24.0, slots=None, source="t")
    now = datetime(2026, 6, 10, 22, 0)
    # 1.5 h until 23:30 at 1 kW average.
    assert pre_window_drain(fc, now, time(23, 30), time(5, 30)) == pytest.approx(1.5)


def test_pre_window_drain_sums_slots_with_proration() -> None:
    fc = LoadForecast(total_kwh=24.0, slots=(0.5,) * 48, source="t")
    now = datetime(2026, 6, 10, 22, 45)
    # Half of the 22:30 slot (0.25) plus the full 23:00 slot (0.5).
    assert pre_window_drain(fc, now, time(23, 30), time(5, 30)) == pytest.approx(0.75)


def test_pre_window_drain_zero_inside_window_or_far_away() -> None:
    fc = LoadForecast(total_kwh=24.0, slots=None, source="t")
    inside = datetime(2026, 6, 11, 0, 30)  # window wraps midnight
    assert pre_window_drain(fc, inside, time(23, 30), time(5, 30)) == 0.0
    far = datetime(2026, 6, 10, 9, 0)  # 14.5 h before the window opens
    assert pre_window_drain(fc, far, time(23, 30), time(5, 30)) == 0.0


@pytest.mark.parametrize(
    ("percentile", "expected"),
    [(50, 8.75), (10, 5.5), (90, 12.0)],
)
@respx.mock
async def test_solar_percentile_prefers_estimate_attributes(
    monkeypatch: pytest.MonkeyPatch, percentile: int, expected: float,
) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    # Frozen at a daytime replan: the served day is tomorrow, so the tomorrow
    # entity is the served-day source (#398). Unfrozen, the night window would
    # flip the served day to today and read the (unconfigured) today entity.
    monkeypatch.setattr(sources, "datetime", _frozen_clock(_DAYTIME_NOW))
    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.get(f"{BASE}/states/sensor.solar").mock(
        return_value=_state(
            "sensor.solar", "4.0", {"estimate": 8.75, "estimate10": 5.5, "estimate90": 12.0}
        )
    )
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    s = Settings(**{**_settings().model_dump(), "solar_percentile": percentile})
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, _, _ = await gather_inputs(s, rest, source=entities_source(s))
    assert inputs.solar_tomorrow_kwh == expected


@pytest.mark.parametrize(
    ("percentile", "attributes"),
    [(10, {}), (50, {"estimate": "unavailable"})],
)
@respx.mock
async def test_solar_percentile_falls_back_to_state(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    percentile: int,
    attributes: dict[str, Any],
) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    # Frozen at a daytime replan: the served day is tomorrow (#398).
    monkeypatch.setattr(sources, "datetime", _frozen_clock(_DAYTIME_NOW))
    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.get(f"{BASE}/states/sensor.solar").mock(
        return_value=_state("sensor.solar", "8.75", attributes)
    )
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    s = Settings(**{**_settings().model_dump(), "solar_percentile": percentile})
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, _, _ = await gather_inputs(s, rest, source=entities_source(s))
    assert inputs.solar_tomorrow_kwh == 8.75
    assert "using sensor state with unknown percentile" in caplog.text


# Invalid solar payloads: every one must degrade to zero solar for that date,
# never raise. The percentile-attribute cases pin the #398 rule that the total
# is the attribute "if valid", then checked as a day total: a negative
# attribute is a valid number but a negative total, so the date counts as zero.
_INVALID_SOLAR = [
    pytest.param("not-a-number", {}, id="non-numeric-state"),
    pytest.param("nan", {}, id="nan-state"),
    pytest.param("inf", {}, id="infinite-state"),
    pytest.param("-3.5", {}, id="negative-state"),
    pytest.param("5.0", {"estimate": "-3.5"}, id="negative-attribute-total"),
    pytest.param(
        "5.0",
        {"detailedForecast": [{"period_start": "not-a-timestamp", "pv_estimate": 1.0}]},
        id="malformed-timestamp",
    ),
    pytest.param(
        "5.0",
        {
            "detailedForecast": [
                {"period_start": "2026-06-09T17:00:00+01:00", "pv_estimate": 1.0},
                {"period_start": "2026-06-09T17:30:00+01:00", "pv_estimate": "nan"},
            ]
        },
        id="mixed-validity-detailed",
    ),
    pytest.param(
        "5.0",
        {
            "detailedForecast": [
                {"period_start": "2026-06-09T17:00:00+01:00", "pv_estimate": 1.0},
                {"period_start": "2026-06-09T17:30:00+01:00", "pv_estimate": -2.0},
            ]
        },
        id="negative-detailed-value",
    ),
]


@pytest.mark.parametrize(("state_value", "attributes"), _INVALID_SOLAR)
@respx.mock
async def test_invalid_today_solar_counts_today_as_zero(
    monkeypatch: pytest.MonkeyPatch, state_value: str, attributes: dict[str, Any],
) -> None:
    """An invalid today's-solar payload degrades to zero solar for today (#398).

    Frozen at 01:00 inside the running window, the served day is today, so the
    day-total input is zero and no slot carries solar — the valid tomorrow
    entity cannot fill in for it (its date is not in this horizon).
    """
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=12.0, slots=(0.25,) * 48, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    monkeypatch.setattr(
        sources, "datetime", _frozen_clock(datetime(2026, 6, 8, 1, 0, tzinfo=_HOUSEHOLD_TZ))
    )
    respx.get(f"{BASE}/states/sensor.soc").mock(return_value=_state("sensor.soc", "50"))
    respx.get(f"{BASE}/states/sensor.solar_today").mock(
        return_value=_state("sensor.solar_today", state_value, attributes)
    )
    respx.get(f"{BASE}/states/sensor.solar").mock(return_value=_state("sensor.solar", "8.0"))
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    s = _settings().model_copy(update={"solar_today_entity": "sensor.solar_today"})
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, _, _ = await gather_inputs(s, rest, source=entities_source(s))

    assert inputs.geometry is not None
    assert inputs.horizon_start == datetime(2026, 6, 8, 1, 0, tzinfo=_HOUSEHOLD_TZ)
    assert len(inputs.geometry.slot_starts) == 45
    assert inputs.solar_slots == (0.0,) * len(inputs.geometry.slot_starts)
    assert inputs.solar_tomorrow_kwh == 0.0


@pytest.mark.parametrize(("state_value", "attributes"), _INVALID_SOLAR)
@respx.mock
async def test_invalid_tomorrow_solar_counts_only_that_date_as_zero(
    monkeypatch: pytest.MonkeyPatch, state_value: str, attributes: dict[str, Any],
) -> None:
    """An invalid tomorrow payload zeroes tomorrow's date, not today's (#398).

    Frozen at a daytime replan, the served day is tomorrow, so the day-total
    input is zero and tomorrow's slots carry no solar — while today's valid
    reading still lands on today's own slots.
    """
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=12.0, slots=(0.25,) * 48, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    monkeypatch.setattr(sources, "datetime", _frozen_clock(_DAYTIME_NOW))
    respx.get(f"{BASE}/states/sensor.soc").mock(return_value=_state("sensor.soc", "50"))
    # Today's entity forecasts 3 kWh after this daytime replan.
    respx.get(f"{BASE}/states/sensor.solar_today").mock(
        return_value=_state(
            "sensor.solar_today",
            "3.0",
            {"detailedForecast": [
                {"period_start": "2026-06-08T17:00:00+01:00", "pv_estimate": 1.0}
            ]},
        )
    )
    respx.get(f"{BASE}/states/sensor.solar").mock(
        return_value=_state("sensor.solar", state_value, attributes)
    )
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    s = _settings().model_copy(update={"solar_today_entity": "sensor.solar_today"})
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, _, _ = await gather_inputs(s, rest, source=entities_source(s))

    assert inputs.geometry is not None
    assert inputs.horizon_start == _DAYTIME_NOW.replace(minute=0, second=0, microsecond=0)
    assert inputs.solar_slots is not None
    assert len(inputs.solar_slots) == len(inputs.geometry.slot_starts)
    for start, solar in zip(inputs.geometry.slot_starts, inputs.solar_slots, strict=True):
        local = start.astimezone(_HOUSEHOLD_TZ)
        expected = 3.0 if local == datetime(2026, 6, 8, 17, 0, tzinfo=_HOUSEHOLD_TZ) else 0.0
        assert solar == expected
    assert inputs.solar_tomorrow_kwh == 0.0


@respx.mock
async def test_solar_slot_provenance_separates_missing_from_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provenance beside the numbers: a covered date's zeros are real, gaps stay gaps.

    Frozen at a daytime replan, the horizon spans three dates: today (a valid
    today's-solar reading, including a genuine 0.0 slot), tomorrow (an invalid
    payload, which the planner zeroes) and the day after (no entity covers it).
    ``solar_slots`` stays exactly the zero-laid values the planner reads; the
    parallel ``solar_slots_known`` records which slots actually carried a
    forecast (#496).
    """
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=12.0, slots=(0.25,) * 48, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    monkeypatch.setattr(sources, "datetime", _frozen_clock(_DAYTIME_NOW))
    respx.get(f"{BASE}/states/sensor.soc").mock(return_value=_state("sensor.soc", "50"))
    respx.get(f"{BASE}/states/sensor.solar_today").mock(
        return_value=_state(
            "sensor.solar_today",
            "3.0",
            {"detailedForecast": [
                {"period_start": "2026-06-08T17:00:00+01:00", "pv_estimate": 1.0},
                {"period_start": "2026-06-08T17:30:00+01:00", "pv_estimate": 0.0},
            ]},
        )
    )
    # Tomorrow's payload is malformed, so that date's slots have no forecast.
    respx.get(f"{BASE}/states/sensor.solar").mock(
        return_value=_state(
            "sensor.solar", "8.0", {"detailedForecast": ["not-a-list"]}
        )
    )
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    s = _settings().model_copy(update={"solar_today_entity": "sensor.solar_today"})
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, _, _ = await gather_inputs(s, rest, source=entities_source(s))

    assert inputs.geometry is not None
    known = inputs.solar_slots_known
    assert known is not None
    assert len(known) == len(inputs.geometry.slot_starts) == len(inputs.solar_slots)
    for start, solar, exists in zip(
        inputs.geometry.slot_starts, inputs.solar_slots, known, strict=True
    ):
        local = start.astimezone(_HOUSEHOLD_TZ)
        if local.date() == date(2026, 6, 8):  # today: a valid reading
            # Only the slots the detailed forecast listed existed, its 0.0 included.
            assert exists is (local.hour == 17)
            expected = 3.0 if local == datetime(2026, 6, 8, 17, 0, tzinfo=_HOUSEHOLD_TZ) else 0.0
            assert solar == expected
        else:  # tomorrow's invalid payload, and the uncovered day after
            assert exists is False
            assert solar == 0.0
    assert inputs.solar_tomorrow_kwh == 0.0


@respx.mock
async def test_daily_path_carries_no_solar_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without slot data there is nothing to record: both solar fields stay None."""
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    monkeypatch.setattr(sources, "datetime", _frozen_clock(_DAYTIME_NOW))
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    async with HomeAssistantRest(_settings().ha_rest_url, _settings().auth_token) as rest:
        inputs, _, _ = await gather_inputs(_settings(), rest, source=entities_source(_settings()))

    assert inputs.solar_slots is None
    assert inputs.solar_slots_known is None


def test_parse_detailed_forecast_percentile_key() -> None:
    raw = [
        {"period_start": "2026-06-11T12:00:00+01:00", "pv_estimate": 2.0, "pv_estimate10": 1.0}
    ]
    assert sources._parse_detailed_forecast(raw, 50) == [
        (sources.datetime.fromisoformat("2026-06-11T12:00:00+01:00"), 2.0)
    ]
    assert sources._parse_detailed_forecast(raw, 10) == [
        (sources.datetime.fromisoformat("2026-06-11T12:00:00+01:00"), 1.0)
    ]
    # Missing percentile key falls back to the median estimate.
    bare = [{"period_start": "2026-06-11T12:00:00+01:00", "pv_estimate": 2.0}]
    parsed = sources._parse_detailed_forecast(bare, 10)
    assert parsed is not None and parsed[0][1] == 2.0


@respx.mock
async def test_gather_inputs_flags_unavailable_soc(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.get(f"{BASE}/states/sensor.soc").mock(
        return_value=_state("sensor.soc", "unavailable")
    )
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    s = _settings()
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, _, _ = await gather_inputs(s, rest, source=entities_source(s))

    assert inputs.soc_now == 0.0
    assert inputs.soc.ok is False
    assert inputs.soc.status is SocStatus.UNAVAILABLE


@respx.mock
async def test_quantile_buffer_derived_from_ml_p90(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(
            total_kwh=20.0, slots=None, source="ml quantile gbr", p90_total_kwh=23.0
        )

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    s = Settings(ha_url="http://ha.test", ha_token="t", buffer_mode="quantile")
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        _, cfg, _ = await gather_inputs(s, rest, source=entities_source(s))
    assert cfg.buffer_pct == pytest.approx(15.0)  # (23/20 - 1) * 100


@respx.mock
async def test_fixed_buffer_ignores_p90(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(
            total_kwh=20.0, slots=None, source="ml quantile gbr", p90_total_kwh=23.0
        )

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    s = Settings(ha_url="http://ha.test", ha_token="t", charge_buffer_pct=20.0)
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        _, cfg, _ = await gather_inputs(s, rest, source=entities_source(s))
    assert cfg.buffer_pct == 20.0


@respx.mock
async def test_gather_inputs_reads_location_from_ha_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    async def fake_load(_s: Settings, **kw: object) -> LoadForecast:
        seen.update(kw)
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.get(f"{BASE}/config").mock(
        return_value=httpx.Response(200, json={"latitude": 51.5, "longitude": -0.1})
    )
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    s = Settings(ha_url="http://ha.test", ha_token="t")
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        await gather_inputs(s, rest, source=entities_source(s))
    assert (seen["lat"], seen["lon"]) == (51.5, -0.1)
    assert isinstance(seen["target"], date)  # the served day (#397)


@respx.mock
async def test_explicit_coordinates_override_ha_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}

    async def fake_load(_s: Settings, **kw: object) -> LoadForecast:
        seen.update(kw)
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    s = Settings(ha_url="http://ha.test", ha_token="t", latitude=55.9, longitude=-3.2)
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        await gather_inputs(s, rest, source=entities_source(s))
    assert (seen["lat"], seen["lon"]) == (55.9, -3.2)
    assert isinstance(seen["target"], date)  # the served day (#397)


# --- dynamic-tariff price sensor reads (P8.4, #38) ---


def _dynamic_settings(**kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        ha_url="http://ha.test", ha_token="t",
        tariff_provider="dynamic", dynamic_rates_entity="event.rates_today",
    )
    base.update(kw)
    return Settings(**base)


@respx.mock
async def test_gather_inputs_parses_dynamic_rates(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.get(f"{BASE}/states/event.rates_today").mock(
        return_value=_state(
            "event.rates_today",
            "2026-06-08T00:00:00+00:00",
            {
                "rates": [
                    {"start": "2026-06-08T00:00:00+00:00", "end": "2026-06-08T00:30:00+00:00",
                     "value_inc_vat": 0.12},
                    {"start": "2026-06-08T00:30:00+00:00", "end": "2026-06-08T01:00:00+00:00",
                     "value_inc_vat": 0.09},
                ]
            },
        )
    )
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    s = _dynamic_settings()
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, _cfg, _src = await gather_inputs(s, rest, source=entities_source(s))
    assert [p.price for p in inputs.dynamic_prices] == [0.12, 0.09]


@respx.mock
async def test_gather_inputs_merges_today_and_tomorrow_rates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.get(f"{BASE}/states/event.rates_today").mock(
        return_value=_state(
            "event.rates_today", "x",
            {"rates": [{"start": "2026-06-08T00:00:00+00:00", "end": "2026-06-08T00:30:00+00:00",
                        "value_inc_vat": 0.20}]},
        )
    )
    respx.get(f"{BASE}/states/event.rates_tomorrow").mock(
        return_value=_state(
            "event.rates_tomorrow", "x",
            {"rates": [{"start": "2026-06-09T00:00:00+00:00", "end": "2026-06-09T00:30:00+00:00",
                        "value_inc_vat": 0.05}]},
        )
    )
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    s = _dynamic_settings(dynamic_rates_entity_tomorrow="event.rates_tomorrow")
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, _cfg, _src = await gather_inputs(s, rest, source=entities_source(s))
    # Sorted by start: today's slot, then tomorrow's.
    assert [p.price for p in inputs.dynamic_prices] == [0.20, 0.05]


@respx.mock
async def test_gather_inputs_tolerates_malformed_rates(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.get(f"{BASE}/states/event.rates_today").mock(
        return_value=_state(
            "event.rates_today", "x",
            {"rates": [
                "not-a-dict",
                {"start": "bad-timestamp", "end": "also-bad", "value_inc_vat": 0.1},
                {"start": "2026-06-08T00:00:00+00:00", "end": "2026-06-08T00:30:00+00:00"},
            ]},
        )
    )
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    s = _dynamic_settings()
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, _cfg, _src = await gather_inputs(s, rest, source=entities_source(s))
    assert inputs.dynamic_prices == ()


@respx.mock
async def test_gather_inputs_dynamic_unavailable_sensor_degrades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    s = _dynamic_settings()
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, cfg, _src = await gather_inputs(s, rest, source=entities_source(s))
    assert inputs.dynamic_prices == ()
    # Never blocks a plan: the schedule falls back to fixed.
    assert build_schedule(s, inputs, cfg) == fixed_schedule(inputs, cfg)


async def test_gather_inputs_skips_dynamic_fetch_when_fixed_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No dynamic_rates_entity fetch at all when tariff_provider isn't "dynamic"."""

    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    with respx.mock:
        respx.route(method="GET").mock(return_value=httpx.Response(404))
        s = Settings(
            ha_url="http://ha.test", ha_token="t", dynamic_rates_entity="event.rates_today"
        )
        async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
            inputs, _cfg, _src = await gather_inputs(s, rest, source=entities_source(s))
        assert inputs.dynamic_prices == ()


@pytest.mark.parametrize("failure", [None, "http", "errors", "shape", "three", "negative"])
@pytest.mark.parametrize("rest_fails", [False, True])
@respx.mock
async def test_octopus_agreement_fallback_prices_and_degrades(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    failure: str | None, rest_fails: bool,
) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=(0.5,) * 48, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.route(method="GET", url__startswith="http://ha.test").mock(
        return_value=httpx.Response(404)
    )
    respx.post("http://octo.test/v1/graphql/").mock(side_effect=[
        token_response(), httpx.Response(200, json={"data": {"plannedDispatches": []}}),
        agreement_failure(failure) if failure else httpx.Response(200, json=agreement_payload()),
    ])
    respx.get(url__startswith="http://octo.test/v1/products/").mock(
        return_value=(httpx.Response(500) if rest_fails else
                      httpx.Response(200, json={"count": 0, "next": None, "results": []}))
    )
    settings = _octopus_settings()
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        inputs, cfg, _ = await gather_inputs(settings, rest, source=entities_source(settings))
    assert inputs.dynamic_prices == ()
    assert cfg == build_config(settings, voltage_v=settings.battery_voltage_v)
    schedule = build_schedule(settings, inputs, cfg)
    if failure:
        assert inputs.live_rates is None
        assert schedule == fixed_schedule(inputs, cfg)
        assert compute_plan(inputs, cfg, schedule) == compute_plan(
            inputs, cfg, fixed_schedule(inputs, cfg)
        )
        assert "Could not read Octopus agreement rates" in caplog.text
        assert "fixed rate/window" in caplog.text
    else:
        assert inputs.live_rates is not None
        for price, cheap in zip(schedule.prices, schedule.cheap_fracs, strict=True):
            assert price == pytest.approx(0.066 * cheap + 0.362828 * (1 - cheap))
        assert min(schedule.prices) == pytest.approx(0.066)
        assert max(schedule.prices) == pytest.approx(0.362828)
        assert schedule.cheap_fracs == fixed_schedule(inputs, cfg).cheap_fracs
        compute_plan(inputs, cfg, schedule)
    assert "sk_test" not in caplog.text
    assert "jwt-private" not in caplog.text


# --- octopus_intelligent: dispatches + prices from the Octopus API (P8.5, #39) ---


def _octopus_settings(**kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        ha_url="http://ha.test", ha_token="t",
        tariff_provider="octopus_intelligent",
        octopus_api_url="http://octo.test/v1",
        octopus_api_key="sk_test",
        octopus_account_number="A-1234ABCD",
        octopus_product_code="INTELLI-VAR-22-10-14",
        octopus_tariff_code="E-1R-INTELLI-VAR-22-10-14-A",
    )
    base.update(kw)
    return Settings(**base)


@respx.mock
async def test_gather_inputs_shares_and_closes_one_octopus_client(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from ha_spark.energy import octopus
    from tests import octopus_helpers

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return _DAYTIME_NOW.astimezone(tz or UTC)

    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "datetime", FrozenDatetime)
    monkeypatch.setattr(octopus, "datetime", FrozenDatetime)
    monkeypatch.setattr(octopus_helpers, "datetime", FrozenDatetime)
    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.route(method="GET", url__startswith=BASE).respond(404)
    graphql = respx.post("http://octo.test/v1/graphql/").mock(side_effect=[
        token_response(), httpx.Response(200, json={"data": {"plannedDispatches": []}}),
        httpx.Response(200, json=agreement_payload()),
    ])
    rates = respx.get(url__startswith="http://octo.test/v1/products/").respond(
        200, json={"next": None, "results": []},
    )
    clients: list[httpx.AsyncClient] = []

    class TrackingClient(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            clients.append(self)

    settings = _octopus_settings(db_path=str(tmp_path / "energy.db"))
    soc = SocMeasurement(SocStatus.OK, _DAYTIME_NOW, value=50.0)
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        monkeypatch.setattr(httpx, "AsyncClient", TrackingClient)
        inputs, _, _ = await gather_inputs(
            settings, rest, source=entities_source(settings), soc=soc,
        )
    assert inputs.dispatches_trusted
    assert inputs.live_rates is not None
    assert graphql.call_count == 3
    assert rates.called
    assert len(clients) == 1
    assert clients[0].is_closed
    assert clients[0].timeout == httpx.Timeout(settings.ha_timeout)


@respx.mock
async def test_gather_inputs_octopus_intelligent_fetches_dispatches_and_prices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)  # Rates must overlap the request window.

    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.route(method="GET", url__startswith="http://ha.test").mock(
        return_value=httpx.Response(404)
    )
    respx.post("http://octo.test/v1/graphql/").mock(
        side_effect=[
            httpx.Response(200, json={"data": {"obtainKrakenToken": {"token": "jwt-abc"}}}),
            httpx.Response(
                200,
                json={
                    "data": {
                        "plannedDispatches": [
                            {"startDt": "2026-06-01T13:00:00Z", "endDt": "2026-06-01T13:30:00Z",
                             "delta": -2.0, "meta": {"source": "smart-charge"}}
                        ]
                    }
                },
            ),
        ]
    )
    respx.get(url__startswith="http://octo.test/v1/products/").mock(
        return_value=httpx.Response(
            200,
            json={
                "next": None,
                "results": [
                    {"valid_from": (now - timedelta(hours=1)).isoformat(),
                     "valid_to": (now + timedelta(hours=1)).isoformat(),
                     "value_inc_vat": 0.12}
                ],
            },
        )
    )

    s = _octopus_settings()
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, _cfg, _src = await gather_inputs(s, rest, source=entities_source(s))
    assert len(inputs.dispatches) == 1
    assert inputs.dispatches[0].source == "smart-charge"
    assert [p.price for p in inputs.dynamic_prices] == [0.12]


@pytest.mark.parametrize(
    ("live_state", "expected_count"), [("off", 0), ("on", 1)],
    ids=["disconnected-without-live-dispatch", "live-dispatch-beats-disconnection"],
)
@respx.mock
async def test_octopus_dispatches_use_configured_ha_live_evidence(
    monkeypatch: pytest.MonkeyPatch, live_state: str, expected_count: int
) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    now = datetime.now(UTC)
    start = now + timedelta(hours=1)
    end = start + timedelta(minutes=30)
    respx.post("http://octo.test/v1/graphql/").mock(
        side_effect=[
            httpx.Response(200, json={"data": {"obtainKrakenToken": {"token": "jwt-test"}}}),
            httpx.Response(
                200,
                json={
                    "data": {
                        "plannedDispatches": [
                            {
                                "startDt": start.isoformat(),
                                "endDt": end.isoformat(),
                                "delta": -2.0,
                                "meta": {"source": "smart-charge"},
                            }
                        ]
                    }
                },
            ),
            # The shared token (#688) is rejected, then its one refresh fails too.
            httpx.Response(401), httpx.Response(401),
        ]
    )
    respx.get(url__startswith="http://octo.test/v1/products/").mock(
        return_value=httpx.Response(200, json={"next": None, "results": []})
    )
    respx.get(f"{BASE}/states/binary_sensor.dispatch").mock(
        return_value=_state(
            "binary_sensor.dispatch", live_state, {"planned_dispatches": "malformed"}
        )
    )
    respx.get(f"{BASE}/states/sensor.ev_plug").mock(
        return_value=_state("sensor.ev_plug", "EV Disconnected")
    )
    respx.get(f"{BASE}/states/sensor.ev").mock(return_value=_state("sensor.ev", "Paused"))
    respx.get(f"{BASE}/states/sensor.rate").mock(
        return_value=_state("sensor.rate", "0.20", {"is_intelligent_adjusted": False})
    )
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    settings = _octopus_settings(
        dispatch_entity="binary_sensor.dispatch",
        ev_plug_entity="sensor.ev_plug",
        ev_status_entity="sensor.ev",
        octopus_rate_entity="sensor.rate",
    )
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        inputs, _cfg, _src = await gather_inputs(settings, rest, source=entities_source(settings))

    assert len(inputs.dispatches) == expected_count


@respx.mock
async def test_gather_inputs_octopus_intelligent_degrades_on_api_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.route(method="GET", url__startswith="http://ha.test").mock(
        return_value=httpx.Response(404)
    )
    respx.route(url__startswith="http://octo.test").mock(return_value=httpx.Response(401))

    s = _octopus_settings()
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, cfg, _src = await gather_inputs(s, rest, source=entities_source(s))
    # Never crashes or blocks the plan: dispatches/prices degrade to empty,
    # and the schedule falls back to fixed.
    assert inputs.dispatches == ()
    assert inputs.dynamic_prices == ()
    assert build_schedule(s, inputs, cfg) == fixed_schedule(inputs, cfg)


async def test_gather_inputs_reads_configured_live_dispatch_for_octopus_intelligent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kraken supplies plans, while a configured HA entity can confirm live state."""

    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    with respx.mock:
        respx.route(method="GET", url__startswith="http://ha.test").mock(
            return_value=httpx.Response(404)
        )
        respx.route(url__startswith="http://octo.test").mock(return_value=httpx.Response(401))
        s = _octopus_settings(dispatch_entity="binary_sensor.dispatch")
        async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
            await gather_inputs(s, rest, source=entities_source(s))
        assert any(
            str(c.request.url).endswith("/states/binary_sensor.dispatch")
            for c in respx.calls
        )


async def _gather_with_soc(
    monkeypatch: pytest.MonkeyPatch, soc_response: httpx.Response, **overrides: object
) -> Any:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.get(f"{BASE}/states/sensor.soc").mock(return_value=soc_response)
    respx.route(method="GET").mock(return_value=httpx.Response(404))

    s = _settings().model_copy(update=overrides)
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, _, _ = await gather_inputs(s, rest, source=entities_source(s))
    return inputs


@respx.mock
async def test_gather_inputs_rejects_stale_soc_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale = (datetime.now(UTC) - timedelta(minutes=11)).isoformat()
    inputs = await _gather_with_soc(
        monkeypatch, _state("sensor.soc", "30", last_reported=stale)
    )

    assert inputs.soc.status is SocStatus.STALE
    assert inputs.soc_now == 0.0  # the stale 30% must not reach the planner
    assert inputs.soc.value == 30.0  # ...but it is kept as evidence


@respx.mock
async def test_gather_inputs_honours_configured_max_report_age(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reported = (datetime.now(UTC) - timedelta(minutes=11)).isoformat()
    inputs = await _gather_with_soc(
        monkeypatch,
        _state("sensor.soc", "30", last_reported=reported),
        soc_max_report_age_minutes=30.0,
    )

    assert inputs.soc.ok is True
    assert inputs.soc_now == 30.0


@respx.mock
async def test_gather_inputs_rejects_soc_without_last_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = await _gather_with_soc(
        monkeypatch, _state("sensor.soc", "30", last_reported=None)
    )

    assert inputs.soc.status is SocStatus.REPORT_TIME_UNUSABLE
    assert inputs.soc_now == 0.0


# --- #140/#143 §3: hold trust — `()` must stop meaning both "none" and "unreadable" ---


async def _gather_with_dispatch(
    monkeypatch: pytest.MonkeyPatch, dispatch: httpx.Response, **kw: Any
) -> Any:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    with respx.mock:
        respx.get(f"{BASE}/states/binary_sensor.dispatch").mock(return_value=dispatch)
        respx.route(method="GET").mock(return_value=httpx.Response(404))
        s = _settings().model_copy(update=kw)
        async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
            inputs, _cfg, _src = await gather_inputs(s, rest, source=entities_source(s))
    return inputs


async def test_a_readable_dispatch_entity_with_no_dispatches_is_trusted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = await _gather_with_dispatch(
        monkeypatch,
        _state("binary_sensor.dispatch", "off", {"planned_dispatches": []}),
    )

    assert inputs.dispatches == ()
    assert inputs.dispatches_trusted is True


async def test_a_stale_dispatch_entity_is_untrusted_in_gather(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#420: a cached HA state is not a live picture; its holds never act."""
    stale = (datetime.now(UTC) - timedelta(seconds=301)).isoformat()
    inputs = await _gather_with_dispatch(
        monkeypatch,
        _state(
            "binary_sensor.dispatch",
            "on",
            {"planned_dispatches": [{"start": "2026-06-10T22:00:00+01:00",
                                     "end": "2026-06-10T23:00:00+01:00"}]},
            last_reported=stale,
        ),
    )

    assert len(inputs.dispatches) == 1  # reported data, kept
    assert inputs.dispatches_trusted is False  # ...but never trusted hold evidence


async def test_a_missing_dispatch_entity_is_untrusted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = await _gather_with_dispatch(monkeypatch, httpx.Response(404))

    assert inputs.dispatches == ()
    assert inputs.dispatches_trusted is False


@pytest.mark.parametrize("unreadable", ["unavailable", "unknown"])
async def test_an_unavailable_dispatch_entity_is_untrusted(
    monkeypatch: pytest.MonkeyPatch, unreadable: str
) -> None:
    inputs = await _gather_with_dispatch(
        monkeypatch, _state("binary_sensor.dispatch", unreadable)
    )

    assert inputs.dispatches_trusted is False


async def test_no_dispatch_entity_configured_is_trusted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A household with no dispatch source has no holds, not unreadable ones.

    Every tariff provider folds dispatches into holds, so treating the unset
    entity as untrusted would refuse every Axle export for ever.
    """
    inputs = await _gather_with_dispatch(monkeypatch, httpx.Response(404), dispatch_entity="")

    assert inputs.dispatches_trusted is True


@respx.mock
async def test_a_failed_octopus_dispatch_fetch_is_untrusted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=24.0, slots=None, source="test")

    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    respx.route(method="GET", url__startswith="http://ha.test").mock(
        return_value=httpx.Response(404)
    )
    respx.route(url__startswith="http://octo.test").mock(return_value=httpx.Response(401))

    s = _octopus_settings()
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, _cfg, _src = await gather_inputs(s, rest, source=entities_source(s))

    assert inputs.dispatches == ()
    assert inputs.dispatches_trusted is False


@respx.mock
async def test_read_dispatches_parses_a_readable_entity_as_trusted() -> None:
    """The one definition of trust `gather_inputs` and the per-minute reconcile share."""
    respx.get(f"{BASE}/states/binary_sensor.dispatch").mock(
        return_value=_state(
            "binary_sensor.dispatch",
            "on",
            {"planned_dispatches": [{"start": "2026-06-10T22:00:00+01:00",
                                     "end": "2026-06-10T23:00:00+01:00"}]},
        )
    )
    s = _settings()
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        dispatches, trusted = await sources.read_dispatches(s, rest)

    assert [d.start.hour for d in dispatches] == [22]
    assert trusted is True


@respx.mock
async def test_read_dispatches_makes_no_read_for_an_unset_entity() -> None:
    any_get = respx.route(method="GET").mock(return_value=httpx.Response(404))
    s = _settings().model_copy(update={"dispatch_entity": ""})
    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        assert await sources.read_dispatches(s, rest) == ((), True)

    assert not any_get.called


@pytest.mark.parametrize(
    "state", ["Charging", "cHaRgInG", "Boosting", "bOoStInG", "Delivering", "DELIVERING"]
)
@respx.mock
async def test_read_ev_hold_status_recognizes_charging_states(state: str) -> None:
    respx.get(f"{BASE}/states/sensor.ev").mock(return_value=_state("sensor.ev", state))
    settings = _settings()
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        assert await sources.read_ev_hold_status(settings, rest) is True


@pytest.mark.parametrize("state", ["Diverting", "Idle", "Paused", "off"])
@respx.mock
async def test_read_ev_hold_status_ignores_non_charging_states(state: str) -> None:
    respx.get(f"{BASE}/states/sensor.ev").mock(return_value=_state("sensor.ev", state))
    settings = _settings()
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        assert await sources.read_ev_hold_status(settings, rest) is False


@pytest.mark.parametrize(
    "response",
    [httpx.Response(404), _state("sensor.ev", "unavailable"), _state("sensor.ev", "unknown")],
    ids=["missing", "unavailable", "unknown"],
)
@respx.mock
async def test_read_ev_hold_status_treats_unreadable_state_as_no_evidence(
    response: httpx.Response,
) -> None:
    respx.get(f"{BASE}/states/sensor.ev").mock(return_value=response)
    settings = _settings()
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        assert await sources.read_ev_hold_status(settings, rest) is None


@respx.mock
async def test_read_ev_hold_status_makes_no_read_when_entity_is_unset() -> None:
    any_get = respx.route(method="GET").mock(return_value=httpx.Response(404))
    settings = _settings().model_copy(update={"ev_status_entity": ""})
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        assert await sources.read_ev_hold_status(settings, rest) is None

    assert not any_get.called


@respx.mock
async def test_read_ev_hold_status_treats_a_connection_error_as_no_evidence() -> None:
    respx.get(f"{BASE}/states/sensor.ev").mock(
        side_effect=httpx.ConnectError("Home Assistant is unreachable")
    )
    settings = _settings()
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        assert await sources.read_ev_hold_status(settings, rest) is None


def _frozen_clock(frozen: datetime) -> type[datetime]:
    class _Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> _Clock:
            at = frozen.astimezone(tz) if tz is not None else frozen.replace(tzinfo=None)
            return cls.fromtimestamp(at.timestamp(), at.tzinfo)

    return _Clock


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 10, 4, 21, 0, tzinfo=UTC),  # the evening before, 22:00 BST
        datetime(2026, 10, 5, 16, 0, tzinfo=UTC),  # the event day, 17:00 BST
    ],
    ids=["evening-before", "event-day"],
)
@respx.mock
async def test_an_evening_axle_event_is_planned_on_its_own_day(
    monkeypatch: pytest.MonkeyPatch, now: datetime
) -> None:
    """From local midnight the horizon starts at tonight's window, after the event (#198)."""
    event = FlexibilityEvent(
        start=datetime(2026, 10, 5, 19, 0, tzinfo=UTC),  # 20:00-21:00 BST
        end=datetime(2026, 10, 5, 20, 0, tzinfo=UTC),
        direction="export",
        updated_at=now,
        rate_gbp_kwh=1.0,
    )

    async def fake_load(_s: Settings, **_kw: object) -> LoadForecast:
        return LoadForecast(total_kwh=12.0, slots=(0.25,) * 48, source="test")

    async def fake_event(_s: Settings, _rest: HomeAssistantRest) -> FlexibilityEvent:
        return event

    monkeypatch.setattr(sources, "datetime", _frozen_clock(now))
    monkeypatch.setattr(sources, "predict_home_load", fake_load)
    monkeypatch.setattr(sources, "read_axle_event", fake_event)
    respx.route(method="GET", url__startswith=BASE).mock(return_value=httpx.Response(404))
    s = Settings(
        ha_url="http://ha.test",
        ha_token="t",
        export_event_provider="axle",
        axle_api_url="http://axle.test",
        axle_api_key="k",
        latitude=51.5,
        longitude=-0.1,
    )
    soc = SocMeasurement(
        status=SocStatus.OK,
        observed_at=now,
        value=90.0,
        raw_state="90",
        reported_at=now,
        age_s=0.0,
        max_age_s=600.0,
    )

    async with HomeAssistantRest(s.ha_rest_url, s.auth_token) as rest:
        inputs, cfg, _ = await gather_inputs(s, rest, soc=soc, source=entities_source(s))
    plan = compute_plan(inputs, cfg, build_schedule(s, inputs, cfg))

    export = plan.charge_intent.export
    assert export is not None, [skip.reason for skip in plan.export_skips]
    assert (export.window_start, export.window_end) == (event.start, event.end)


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        ("-4000", "W", 4.0),
        ("-4", "kW", 4.0),
        ("nan", "W", None),
        ("inf", "W", None),
        ("bad", "W", None),
        ("4000", "VA", None),
        ("unavailable", "W", None),
    ],
)
@respx.mock
async def test_dispatch_grid_evidence_sign_units_and_invalid_values(
    value: str,
    unit: str,
    expected: float | None,
) -> None:
    settings = _settings().model_copy(
        update={
            "ev_status_entity": "",
            "ev_plug_entity": "",
            "octopus_rate_entity": "",
            "ev_power_entity": "sensor.car",
            "dispatch_grid_power_entity": "sensor.grid",
            "dispatch_grid_power_invert": True,
        }
    )
    respx.get(f"{BASE}/states/sensor.grid").mock(
        return_value=_state("sensor.grid", value, {"unit_of_measurement": unit})
    )
    respx.get(f"{BASE}/states/sensor.car").mock(
        return_value=_state("sensor.car", "1400", {"unit_of_measurement": "W"})
    )
    slot = DispatchSlot(datetime(2026, 10, 3, 14), datetime(2026, 10, 3, 15))
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        reading = await sources.read_dispatch_evidence(settings, rest, (slot,))
    assert reading.evidence.grid_import_kw == expected
    assert reading.evidence.car_power_kw == 1.4
    assert settings.grid_power_entity == ""


@pytest.mark.parametrize("tariff", ["fixed", "dynamic", "octopus_intelligent"])
@respx.mock
async def test_axle_overlay_preserves_tariff_and_plans_export(
    tariff: str, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    async def empty_statistics(*args: object, **kwargs: object) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr("ha_spark.energy.forecast.statistics_during_period", empty_statistics)
    start = (datetime.now(UTC) + timedelta(days=1)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    dispatch_start = start + timedelta(hours=1)
    event_start = start + timedelta(hours=2)
    event_end = start + timedelta(hours=3)
    rates = [{"start": start.isoformat(), "end": (start + timedelta(hours=4)).isoformat(),
              "value_inc_vat": 0.22}]
    respx.get(f"{BASE}/states/sensor.soc").mock(return_value=_state("sensor.soc", "90"))
    respx.get(f"{BASE}/states/event.rates").mock(
        return_value=_state("event.rates", "on", {"rates": rates})
    )
    respx.route(method="GET", url__startswith=BASE).mock(return_value=httpx.Response(404))
    respx.get("http://axle.test/vpp/home-assistant/event").mock(
        return_value=httpx.Response(200, json={
            "start_time": event_start.isoformat(), "end_time": event_end.isoformat(),
            "import_export": "export", "updated_at": datetime.now(UTC).isoformat(),
        })
    )
    if tariff == "octopus_intelligent":
        respx.post("http://octo.test/v1/graphql/").mock(side_effect=[
            httpx.Response(200, json={"data": {"obtainKrakenToken": {"token": "jwt-test"}}}),
            httpx.Response(200, json={"data": {"plannedDispatches": [{
                "startDt": dispatch_start.isoformat(),
                "endDt": (dispatch_start + timedelta(minutes=30)).isoformat(),
                "delta": -2.0, "meta": {"source": "smart-charge"},
            }]}}),
        ])
        respx.get(url__startswith="http://octo.test/v1/products/").mock(
            return_value=httpx.Response(200, json={"next": None, "results": [{
                "valid_from": start.isoformat(),
                "valid_to": (start + timedelta(hours=4)).isoformat(), "value_inc_vat": 0.22,
            }]})
        )
    settings = _octopus_settings(
        tariff_provider=tariff, export_event_provider="axle", dynamic_rates_entity="event.rates",
        axle_api_url="http://axle.test", axle_api_key="test-key", axle_event_rate_gbp_kwh=1.25,
        soc_entity="sensor.soc", rate_export_gbp_kwh=0.05, db_path=str(tmp_path / "test.db"),
        load_model="median",
    )
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        inputs, cfg, _ = await gather_inputs(settings, rest, source=entities_source(settings))
    inputs = replace(inputs, horizon_start=start, load_slots=(0.0,) * 8, solar_slots=(0.0,) * 8)
    schedule = build_schedule(settings, inputs, cfg)
    assert schedule.export_prices == (0.05, 0.05, 0.05, 0.05, 1.25, 1.25, 0.05, 0.05)
    if tariff != "fixed":
        assert schedule.prices[4] == 0.22
    if tariff == "octopus_intelligent":
        assert schedule.cheap_fracs[2] == 1.0
        assert len(inputs.dispatches) == 1
    plan = compute_plan(inputs, cfg, schedule)
    assert plan.charge_intent is not None
    assert plan.charge_intent.export is not None
    assert event_start in plan.charge_intent.export.selected_slots
    if tariff == "octopus_intelligent":
        assert plan.charge_intent.hold_overlaps(
            dispatch_start, dispatch_start + timedelta(minutes=30)
        )


@pytest.mark.parametrize("tariff", ["fixed", "dynamic", "octopus_intelligent"])
@respx.mock
async def test_disabled_export_provider_never_reads_axle(
    tariff: str, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    async def empty_statistics(*args: object, **kwargs: object) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr("ha_spark.energy.forecast.statistics_during_period", empty_statistics)
    axle = respx.get("http://axle.test/vpp/home-assistant/event").mock(
        return_value=httpx.Response(500)
    )
    mirror = respx.get(f"{BASE}/states/sensor.axle").mock(return_value=httpx.Response(500))
    respx.route(method="GET", url__startswith=BASE).mock(return_value=httpx.Response(404))
    if tariff == "octopus_intelligent":
        respx.post("http://octo.test/v1/graphql/").mock(return_value=httpx.Response(401))
        respx.get(url__startswith="http://octo.test/v1/products/").mock(
            return_value=httpx.Response(401)
        )
    settings = _octopus_settings(
        tariff_provider=tariff, axle_api_key="unused", axle_api_url="http://axle.test",
        axle_event_entity="sensor.axle", db_path=str(tmp_path / "test.db"),
        load_model="median",
    )
    async with HomeAssistantRest(settings.ha_rest_url, settings.auth_token) as rest:
        inputs, cfg, _ = await gather_inputs(settings, rest, source=entities_source(settings))
    assert not axle.called
    assert not mirror.called
    assert inputs.flexibility_event is None
    assert inputs.flexibility_event_trusted
    assert build_schedule(settings, inputs, cfg).export_prices == ()


@pytest.mark.parametrize("state", ["unavailable", "unknown", "not-a-number"])
def test_non_numeric_solar_state_is_not_a_known_zero(state: str) -> None:
    """The planner still counts 0.0, but no forecast existed for that date."""
    from ha_spark.ha.rest import EntityState

    def entity(value: str) -> EntityState:
        return EntityState(entity_id="sensor.solar", state=value, attributes={})

    reading = sources._solar_reading(entity(state), 50)
    assert reading is not None and reading.total_kwh == 0.0
    starts = tuple(datetime(2026, 6, 8, 12, tzinfo=UTC) + timedelta(minutes=30 * i)
                   for i in range(4))
    readings = {date(2026, 6, 8): reading}
    assert sources._solar_slots(readings, starts, _HOUSEHOLD_TZ) == (0.0,) * 4
    assert sources._solar_slots_known(readings, starts, _HOUSEHOLD_TZ) == (False,) * 4
    numeric = sources._solar_reading(entity("0.0"), 50)
    assert sources._solar_slots_known({date(2026, 6, 8): numeric}, starts,
                                      _HOUSEHOLD_TZ) == (True,) * 4
