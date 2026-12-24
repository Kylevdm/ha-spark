from random import Random

import pytest

from tests.sim.house import (
    STEP_MINUTES,
    Action,
    Charge,
    Export,
    Hold,
    HouseInvariantError,
    SelfUse,
    step,
)
from tests.sim.scenario import Battery, generate, half_hour_starts

BATTERY = Battery(
    true_capacity_kwh=12, configured_capacity_kwh=15, starting_soc_pct=50,
    charge_limit_kw=6, discharge_limit_kw=6, charge_efficiency=0.8,
)


@pytest.mark.parametrize(
    ("action", "stored", "load", "solar", "expected"),
    [
        # 4.8 kW stores .4; buying .5 loses .1, on top of .2 for load.
        (Charge(4.8, 100), 6, .2, 0, (6.4, .7, 0, 0, .1)),
        # The 6 kW battery limit caps a 9 kW request: storing .5 costs .625.
        (Charge(9, 100), 6, 0, 0, (6.5, .625, 0, 0, .125)),
        # Solar supplies .2 of the .3 to the target; the last .1 costs .125.
        (Charge(6, 50), 5.7, 0, .2, (6, .125, 0, 0, .025)),
        # 1 kWh supply less .75 load buys .25, storing .2 and losing .05.
        (Charge(6, 100), 6, .75, 0, (6.2, 1, 0, 0, .05)),
        # Load alone exceeds 1 kWh supply; it is still served.
        (Charge(6, 100), 6, 1.2, 0, (6, 1.2, 0, 0, 0)),
        # 50% of true capacity is 6; the last .1 costs .125 and loses .025.
        (Charge(6, 50), 5.9, .1, 0, (6, .225, 0, 0, .025)),
        # Solar serves .1 load then stores .3, even above the 6 kWh target.
        (Charge(6, 50), 6, .1, .4, (6.3, 0, 0, 0, 0)),
        # Hold imports the .3 deficit without draining the battery.
        (Hold(), 6, .4, .1, (6, .3, 0, 0, 0)),
        # Hold still stores the .3 solar surplus after .1 load.
        (Hold(), 6, .1, .4, (6.3, 0, 0, 0, 0)),
        # Of .7 surplus, the 6 kW charge limit stores .5; export .2.
        (Hold(), 6, .1, .8, (6.5, 0, .2, 0, 0)),
        # Site exports .25 (3 kW); battery also covers the .15 deficit.
        (Export(6), 6, .2, .05, (5.6, 0, .25, 0, 0)),
        # The floor is 3; .15 is available, .1 for load and .05 to export.
        (Export(6), 3.15, .1, 0, (3, 0, .05, 0, 0)),
        # .1 solar surplus leaves .15 of export headroom for the battery.
        (Export(6), 6, .1, .2, (5.85, 0, .25, 0, 0)),
        # Solar fills the .25 export cap; the battery stores the other .15.
        (Export(6), 6, .1, .5, (6.15, 0, .25, 0, 0)),
        # Of the .65 left over, the 6 kW charge limit stores .5; curtail .15.
        (Export(6), 6, .1, 1.0, (6.5, 0, .25, .15, 0)),
        # Solar above the requested .1 is still exported, up to the site's .25.
        (Export(1.2), 6, .1, .3, (5.95, 0, .25, 0, 0)),
        # The battery exports the requested .1 on top of .1 load, not the site's .25.
        (Export(1.2), 6, .1, 0, (5.8, 0, .1, 0, 0)),
        # With room for only .1 of it, curtail .05.
        (Export(6), 11.9, .1, .5, (12, 0, .25, .05, 0)),
        # The 6 kW discharge limit covers load and export together.
        (Export(6), 6, .4, 0, (5.5, 0, .1, 0, 0)),
        # After .1 load and .1 stored, .6 remains: export .25 and curtail .35.
        (SelfUse(), 11.9, .1, .8, (12, 0, .25, .35, 0)),
        # The 3 kWh floor prevents discharge but does not add energy.
        (SelfUse(), 2, .4, .1, (2, .3, 0, 0, 0)),
        # A 6 kW discharge covers .5; import the remaining .2.
        (SelfUse(), 6, .7, 0, (5.5, .2, 0, 0, 0)),
    ],
)
def test_hand_worked_step(
    action: Action, stored: float, load: float, solar: float,
    expected: tuple[float, float, float, float, float],
) -> None:
    new, flows = step(
        BATTERY, stored, action, load, solar, min_soc=25, supply_limit_kw=12, export_limit_kw=3,
    )
    assert (new, flows.import_kwh, flows.export_kwh, flows.curtailed_kwh, flows.loss_kwh) == (
        pytest.approx(expected)
    )
    assert flows.load_kwh == load
    assert flows.solar_kwh == solar
    assert flows.stored_change_kwh == pytest.approx(expected[0] - stored)


def test_full_battery_starts_at_capacity() -> None:
    # Rounding makes 1.289 * 100 / 100 slightly more than 1.289.
    battery = BATTERY.model_copy(update={"true_capacity_kwh": 1.289, "starting_soc_pct": 100.0})
    new, _ = step(
        battery, battery.starting_kwh, Hold(), 0, 0,
        min_soc=25, supply_limit_kw=12, export_limit_kw=3,
    )
    assert new == 1.289


def test_starting_energy_must_fit_the_battery() -> None:
    with pytest.raises(HouseInvariantError, match="starting battery energy"):
        step(BATTERY, 12.1, Hold(), 0, 0, min_soc=25, supply_limit_kw=12, export_limit_kw=3)


def test_solar_and_grid_share_charge_limit() -> None:
    battery = BATTERY.model_copy(update={"solar_efficiency": .5})
    new, flows = step(
        battery, 6, Charge(3, 100), 0, .2, min_soc=25, supply_limit_kw=12, export_limit_kw=3,
    )
    # .2 solar stores .1. Of the .25 stored limit, .15 remains: buy .1875.
    # Lose .1 on solar and .0375 on grid charge. No export.
    assert (new, flows.import_kwh, flows.loss_kwh, flows.export_kwh) == pytest.approx(
        (6.25, .1875, .1375, 0)
    )


def test_stored_export_surplus_has_solar_losses() -> None:
    battery = BATTERY.model_copy(update={"solar_efficiency": .5})
    new, flows = step(
        battery, 6, Export(6), .1, .5, min_soc=25, supply_limit_kw=12, export_limit_kw=3,
    )
    # .25 is exported; the other .15 stores .075 and loses .075.
    assert (new, flows.export_kwh, flows.curtailed_kwh, flows.loss_kwh) == pytest.approx(
        (6.075, .25, 0, .075)
    )


def test_balance_over_200_seeded_days() -> None:
    rng = Random(2103)
    actions: tuple[Action, ...] = (SelfUse(), Hold(), Charge(4, 82), Export(4))
    lengths: set[int] = set()
    for seed in range(1, 201):
        case = generate(seed)
        battery, cfg = case.battery, case.planner
        initial = battery.starting_kwh
        stored = initial
        slots = half_hour_starts(case.start, case.days, case.time_zone)
        lengths.add(len(slots))
        net = 0.0
        steps_per_slot = 30 // STEP_MINUTES
        for slot, at in enumerate(slots):
            for _ in range(steps_per_slot):
                before = stored
                stored, f = step(
                    battery, stored, rng.choice(actions), case.load.truth[slot] / steps_per_slot,
                    case.solar.truth[slot] / steps_per_slot, min_soc=cfg.min_soc,
                    supply_limit_kw=cfg.supply_max_current_a * cfg.supply_voltage_v / 1000,
                    export_limit_kw=cfg.dno_export_limit_kw,
                )
                margin = (
                    f.import_kwh + f.solar_kwh - f.load_kwh - f.export_kwh
                    - f.curtailed_kwh - f.loss_kwh
                )
                assert abs(margin - (stored - before)) <= 1e-6, (seed, at)
                assert 0 <= stored <= battery.true_capacity_kwh
                assert min(f.import_kwh, f.export_kwh) == 0
                net += margin
        assert abs(net - (stored - initial)) <= 1e-6, seed
    assert lengths == {46, 48, 50}
