"""Five-minute battery and meter physics, independent of the planner.

Put the entire round-trip loss in grid charging, to match the planner's
purchase estimate. Discharge is lossless; solar has its own efficiency (1 by default).
"""

from dataclasses import dataclass

from tests.sim.scenario import Battery

STEP_MINUTES = 5
STEP_HOURS = STEP_MINUTES / 60


@dataclass(frozen=True)
class SelfUse:
    pass


@dataclass(frozen=True)
class Hold:
    pass


@dataclass(frozen=True)
class Charge:
    limit_kw: float  # Stored power, shared with solar.
    target_soc_pct: float


@dataclass(frozen=True)
class Export:
    export_kw: float  # Battery contribution beyond local load.


Action = SelfUse | Hold | Charge | Export


@dataclass(frozen=True)
class Flows:
    import_kwh: float
    export_kwh: float
    load_kwh: float
    solar_kwh: float
    curtailed_kwh: float
    loss_kwh: float
    stored_change_kwh: float


class HouseInvariantError(RuntimeError):
    """The simulation violated the battery or meter rules."""


def step(
    battery: Battery, stored_kwh: float, action: Action, load_kwh: float, solar_kwh: float, *,
    min_soc: float, supply_limit_kw: float, export_limit_kw: float,
) -> tuple[float, Flows]:
    """Apply one action; the floor and target are percentages of true capacity."""
    capacity = battery.true_capacity_kwh
    if not 0 <= stored_kwh <= capacity:
        raise HouseInvariantError("starting battery energy outside true capacity")

    deficit = max(0.0, load_kwh - solar_kwh)
    surplus = max(0.0, solar_kwh - load_kwh)
    export_limit = export_limit_kw * STEP_HOURS
    grid_charge = solar_charge = stored_grid = stored_solar = discharged = battery_export = 0.0

    charge_limit = battery.charge_limit_kw
    if isinstance(action, Charge):
        charge_limit = min(charge_limit, action.limit_kw)
    room = min(charge_limit * STEP_HOURS, capacity - stored_kwh)
    spare_solar = surplus
    if isinstance(action, Export):
        # Solar takes the export headroom first. The battery stores only what is left over,
        # which exists only when the battery exports nothing.
        battery_export = min(action.export_kw * STEP_HOURS, max(0.0, export_limit - surplus))
        spare_solar = max(0.0, surplus - export_limit)
    solar_charge = min(spare_solar, room / battery.solar_efficiency)
    stored_solar = solar_charge * battery.solar_efficiency
    if isinstance(action, Charge) and solar_charge == surplus:
        target = capacity * action.target_soc_pct / 100
        wanted = min(room, target - stored_kwh) - stored_solar
        supply_room = supply_limit_kw * STEP_HOURS - deficit
        grid_charge = max(0.0, min(supply_room, wanted / battery.charge_efficiency))
        stored_grid = grid_charge * battery.charge_efficiency

    if isinstance(action, (SelfUse, Export)):
        available = max(0.0, stored_kwh - capacity * min_soc / 100)
        discharged = min(
            deficit + battery_export, available, battery.discharge_limit_kw * STEP_HOURS
        )

    new_stored = min(stored_kwh + stored_solar + stored_grid - discharged, capacity)
    imported = max(0.0, deficit - discharged) + grid_charge
    to_export = surplus - solar_charge + max(0.0, discharged - deficit)
    exported = min(to_export, export_limit)
    curtailed = to_export - exported
    loss = (solar_charge - stored_solar) + (grid_charge - stored_grid)
    change = new_stored - stored_kwh
    imbalance = imported + solar_kwh - (load_kwh + exported + curtailed + loss + change)
    if not abs(imbalance) <= 1e-6:
        raise HouseInvariantError("energy does not balance")
    if not 0 <= new_stored <= capacity or (imported > 0 and exported > 0):
        raise HouseInvariantError("invalid battery or meter flow")
    return new_stored, Flows(imported, exported, load_kwh, solar_kwh, curtailed, loss, change)
