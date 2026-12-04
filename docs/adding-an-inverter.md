# Adding an inverter driver

`ha-spark` drives any inverter through one small driver contract
(`ha_spark/devices/base.py`). The planner never talks to the device
directly. It builds an inverter-agnostic `ChargeIntent` and hands it to
whichever driver the device config selects. The driver turns the intent into
real (or simulated and logged) HA service calls and entity writes.

(`ha_spark/energy/chargers.py` is a deprecated re-export shim from before the
device refactor, kept for old importers until it is deleted. Write new
drivers against `ha_spark/devices/`, using `ha_spark.devices.get_device` /
`inverter_device`.)

This doc covers the contract, how to register a new driver, the preset
pattern for onboarding, and the capability rule that decides whether an
inverter gets the live supply guard. It ends with two sketches, Sunsynk/Deye
and Victron, that are **not shipped**. They are a starting point for a
contributor with that hardware to build and test against, not code you can
turn on today.

## The `Device` contract

```python
class Device(Protocol):
    capabilities: frozenset[Capability]

    async def hold_validation(self) -> HoldValidation: ...
    async def resident_diagnostic(self) -> dict[str, object]: ...
    async def apply(self, intent: ChargeIntent) -> list[ActionLine]: ...
    async def reconcile_holds(self, intent: ChargeIntent, now: datetime) -> list[ActionLine]: ...
    async def write_safe_state(self) -> list[ActionLine]: ...
    async def write_safe_window(self) -> list[ActionLine]: ...
    async def set_charge_rate(self, watts: float) -> ActionLine: ...
    async def read_charge_rate(self) -> float: ...
    def planned_rate_w(self, intent: ChargeIntent) -> float: ...
```

The action lines are typed `ActionLine` values, string-compatible for display:
ha-spark logs and shows them, and callers use each line's outcome for
verification, never inferring hardware success from its text.

- **`apply(intent)`**: carry out the intent. Write the charge window, then size
  and set the charge rate (or stop-SOC for floor drivers). It returns a list
  of action lines (`"[APPLIED] ..."`, `"[SIMULATE] would ..."`,
  `"[OBSERVE] ..."`, `"[FAILED] ...: ..."`, `"[BLOCKED] ..."`). ha-spark logs
  these lines and shows them to the user; they are not debug output.
- **`hold_validation()`**: the driver's declared hold, release, read-back and
  evidence-freshness contract. `mode_preconditions.check_preconditions`
  checks it before a driver may leave Observe (see below), and `ha-spark
  inverter show` prints it.
- **`resident_diagnostic()`**: a read-only diagnostic of the device's resident
  state (windows, switch), shown by `ha-spark inverter show`.
- **`reconcile_holds(intent, now)`**: bring the inverter's hold control (on
  Solis, the power switch) to the state the intent's holds require at `now`.
  Callers run it before every `apply`, and the daemon repeats it every minute,
  because whether a dispatch hold is active depends on the clock, not on a
  plan change. A driver with no hold control returns `[]`, as AlphaESS does.
- **`write_safe_state()`**: leave the inverter managing itself when ha-spark
  stops controlling it, either past every known hold end with no trusted
  dispatch data or on a clean shutdown. A driver with no hold control returns
  `[]`.
- **`write_safe_window()`**: the charge window alone of that safe state, for a
  shutdown that keeps a hold (#426). A driver with no hold control returns
  `[]`.
- **`capabilities`**: what this driver can do, as a frozenset of
  `Capability` values: `CHARGE_WINDOW` (write window and target SOC, floor
  tier), `CHARGE_RATE` (settable live charge power in W, rate tier), and
  `STOP_DISCHARGE` (hold or stop discharge during a dispatch). The scheduler
  gates features on this set; see "Rate tier" below.
- **`set_charge_rate(watts)`**: set the live charge rate in **watts**, and
  convert to the driver's native unit (e.g. DC amps) internally. The supply
  guard uses it to throttle mid-window. Drivers without `CHARGE_RATE` should
  return a `"[SKIP] ..."` line and do nothing.
- **`read_charge_rate()`**: read back the current charge rate in **watts**.
  It doesn't catch exceptions itself. Callers (the supply guard) isolate read
  failures and skip that tick rather than crash the loop.
- **`planned_rate_w(intent)`**: the rate (W) the driver *intends* to charge
  at for this intent, before any live throttling. Floor drivers that don't
  control rate return `0.0`, because the inverter regulates itself to the SOC
  target.

All rates that cross the `Device` boundary are in **watts**, even though a
driver's native control might be DC amps (Solis) or a power switch (no rate
at all). Converting at the driver boundary means the supply guard and planner
never deal with units. See `ha_spark/config.py` (`battery_voltage_v`) for the
DC-amps-to-watts conversion Solis uses. Don't compare a battery's DC current
directly with an AC supply limit without converting through voltage.

`ChargeIntent` is the inverter-agnostic command the planner emits: "reach
`target_soc_pct` by `window_end`", starting from the checked SoC measurement
`soc`. It is defined in `ha_spark/energy/models.py`:

```python
ChargeIntent(target_soc_pct, soc, window_start, window_end, holds=(), export=None,
             hold_trusted=True, export_trusted=True)
```

`holds` is a tuple of `(start, end)` dispatch windows during which the driver
should stop discharge (e.g. Octopus Intelligent dispatch slots).
`hold_trusted` is `False` when the dispatch read failed. The holds are then
degraded, never evidence that no hold is active: the reconcile uses the last
trusted set, and no new export window is programmed. Drivers carry out the
intent however their hardware or integration needs; the planner never reaches
past the `Device` interface into entity IDs or services.

When `export` is present, it is an accepted Axle paid-export command. An
adapter that supports export must carry out the whole window with the same
authority, simulation, finite-SoC, write-if-changed, and read-back safeguards
as charging. An adapter without export support must refuse it explicitly and
leave the resident export schedule unchanged. It must not silently treat the
command as an ordinary charge-only intent. `export_trusted` is `False` when the
Axle read failed, so an empty `export` then means "unknown", not "cancelled"
(#148).

## Operating mode and the actuation gate

The daemon owns one site operating mode and the shared execution context in
`ha_spark/devices/execution.py`. Each complete device action (prerequisite
reads, writes and read-backs) runs under its bus coordinator's action lock.
`WriteGate.mode_for(ownership, config, settings)` supplies the coordinator
mode: `"on"` permits writes, `"simulate"` logs `[SIMULATE]` without writing,
and `"refuse:..."` reports why the action cannot run. Drivers use the
coordinator mode rather than deciding permission from settings.

Ownership is `Ownership.PROTECTION`, `CHARGING` or `CLOCK`. Observe simulates
all three; Protect permits protection and clock actions but simulates charging;
Optimise permits all three, subject to every existing device safeguard.
Unknown authority, failed persistence and stale planned epochs or config
generations refuse writes. During handover only the running stored step's
ownership classes can actuate.

Immediately before **every** actuating service call, use the coordinator's
`confirm_write()`: it calls `WriteGate.recheck` under the held lock and raises
if permission no longer holds. A cached action mode is not a write-time grant.
Keep read-back verification, write-if-changed and per-action failure isolation.
Only the daemon actuates; CLI and agent callers submit work to it.

A new driver stays Observe-only until its model has a validated hold, release,
read-back and evidence-freshness contract declared by `hold_validation()`.
`mode_preconditions.check_preconditions` checks that contract, required evidence
and the single-inverter restriction. Optimise also requires a validated fallback
charging schedule and trusted SoC. AlphaESS has no validated hold surface (#196).
Add-on drivers serve legacy, add-on-owned sites. Native control lives in the
integration (`custom_components/ha_spark/native_*.py`,
[ADR 0012](adr/0012-native-modbus-replaces-the-overlay-hub.md)); a new native
module needs its own identity, a write path through `NativeChargeBoundary`, and
read-back. The mode lifecycle is
[ADR 0008](adr/0008-operating-mode-and-authority-lifecycle.md).

## Registering a new driver

1. Implement the `Device` protocol as a class in
   `ha_spark/devices/inverters/`, with a constructor taking
   `(config: DeviceConfig, settings: Settings, rest: HomeAssistantRest)`,
   like `SolisDevice` and `AlphaESSDevice`.
2. Decorate it with `@register("your_inverter")` from
   `ha_spark/devices/registry.py`, and import the module in
   `ha_spark/devices/__init__.py` so the registration runs on import.
   `lookup(driver)` raises with the registered names if the driver is
   unknown.
3. Add a new `Literal` value to `Settings.inverter` in `ha_spark/config.py`
   (currently `Literal["solis", "alphaess"]`).
4. Add any new config fields the driver needs (entity IDs, service params,
   serials), with blank-string defaults and a comment each, following
   `charge_current_entity`, `solis_control_hub`, and `alphaess_serial`.
5. Add a preset (next section) so onboarding can offer a complete entity map
   for your hardware.
6. Write a characterization test that runs `apply()` against a faked
   `HomeAssistantRest` (mock the service calls and state reads), as the Solis
   driver's tests do. Cover the applied happy path, a read-back mismatch
   warning, a write failure, the SoC-unreadable guard, and the
   Observe simulation, Protect ownership restrictions, unknown authority and
   stale-epoch refusals through the public device methods.

## The preset pattern

`ha_spark/presets.py` holds one `config_field -> entity_id` dict per known
hardware combination (`SOLIS`, `ALPHAESS`). The onboarding wizard
(`ha-spark onboard`) uses presets to fill fields its keyword-based
auto-discovery can't confidently match, so a user on a supported setup gets a
complete proposal even when entity names don't contain an obvious keyword.

The existing presets come in two shapes:

- **Entity-controlled** (Solis): the preset maps straight to entity IDs,
  such as `number.solisac_timed_charge_current` and
  `select.solisac_power_switch`, that the driver reads and writes directly via
  `rest.call_service` / `rest.get_state`.
- **Service-controlled** (AlphaESS): control is a single service call
  (`alphaess.setbatterycharge`) that carries the window and stop-SOC as
  parameters, not entities. The preset still needs to map the *sensor*
  entities (SoC, battery voltage) the planner reads, but the *write* path is
  a service call with a config field (`alphaess_serial`) rather than an
  entity ID.

Add a new `dict[str, str]` constant for your inverter, register it in
`PRESETS`, and note in a comment where its sensors come from (the
integration name) and whether control is entity- or service-based.

## Rate tier: who gets the live supply guard

The supply guard throttles battery charging in real time when whole-house AC
draw approaches the supply limit. The scheduler runs it only for drivers
whose capabilities include `Capability.CHARGE_RATE`
(`ha_spark/energy/scheduler.py`), meaning the inverter has a charge rate the
driver can read back and re-set mid-window via `set_charge_rate` /
`read_charge_rate`, both in watts.

- **`SolisDevice`** (`CHARGE_RATE` in capabilities): the charge rate is a
  settable DC current register, converted to and from watts via
  `battery_voltage_v`. The supply guard can read the current rate, compare
  whole-house draw against `supply_max_current_a`, and throttle by calling
  `set_charge_rate` with a lower wattage.
- **`AlphaESSDevice`** (`CHARGE_WINDOW` only): control is a window and
  stop-SOC only (`alphaess.setbatterycharge`), and the inverter's own firmware
  decides the rate. There is nothing to throttle, so `set_charge_rate` does
  nothing (`"[SKIP] AlphaESS has no settable charge rate"`) and
  `planned_rate_w` returns `0.0`. The supply guard doesn't run for this
  inverter.

(The legacy `supports_live_rate` class attribute still exists on the two
shipped drivers for the old `chargers.py` shim. Don't add it to new drivers;
declare `Capability.CHARGE_RATE` instead.)

When adding a driver, ask: **can a user set a numeric charge rate (current
or power) on this inverter from Home Assistant, and read it back?** If yes,
it's a rate-tier driver like Solis. Implement `set_charge_rate` and
`read_charge_rate` for real and include `Capability.CHARGE_RATE`. If the
inverter only takes a window and target SOC and regulates itself, it's a floor
driver like AlphaESS. Don't claim to support a rate you can't set.

## Sketches (NOT shipped; stubs only)

These two drivers are **not implemented**. They sketch what a rate-tier driver
might look like for two inverter families that take a current or power setting
like Solis, to save the next contributor some research. Each needs a real
device to test against (entity names, service schemas, and unit conversions
vary by integration version) before it ships. Treat every entity ID and
service name below as a placeholder to verify, not a confirmed mapping.

### Sunsynk / Deye (current-based, rate tier)

Sunsynk and Deye inverters usually reach Home Assistant through the
[`kellerza/sunsynk`](https://github.com/kellerza/sunsynk) integration (MQTT or
the official cloud API), or through the
[Solar Assistant](https://solar-assistant.io/) integration, which covers a
wider range of Deye/Sunsynk/Growatt hybrids. Both expose battery charge
current as a settable `number` entity, similar in shape to Solis:

- Likely fields: a SoC sensor, a battery-voltage sensor, a settable
  **max battery charge current** `number` entity (A, DC, with the same
  voltage-conversion concern as Solis), and a grid-charge enable or time-window
  control (entities or a service, depending on integration version).
- Driver shape: `SunsynkDevice` with `Capability.CHARGE_RATE`, mirroring
  `SolisDevice`'s current and window writes. Convert watts to DC amps using
  the adapter's own `battery_voltage_v` read (or sensor), write the current
  `number`, write the window entities or service, and read back to confirm.
- Config additions to sketch: `inverter: Literal[..., "sunsynk"]`,
  `sunsynk_charge_current_entity`, plus whatever window control the chosen
  integration exposes.
- A `SUNSYNK` preset in `presets.py` mapping the integration's real entity
  IDs once confirmed against a real install.

### Victron (power/DVCC, rate tier)

Victron systems reach Home Assistant through **Venus OS**: either the native
[`victron`](https://github.com/home-assistant/core) or community Victron MQTT
integrations (Venus OS publishes over MQTT, and an MQTT-based HA integration
consumes it), or the BLE-only
[`victron_ble`](https://www.home-assistant.io/integrations/victron_ble/)
integration for systems without a GX device. DVCC (Distributed Voltage and
Current Control) is Victron's mechanism for capping charge current or power
across the whole system:

- Likely fields: a SoC sensor, a battery-voltage sensor, and a **DVCC max
  charge current** (A) or **max charge power** (W) control. Victron's native
  unit varies by entity. Some integrations expose power directly in W, which
  would skip the voltage conversion Solis and Sunsynk need.
- Driver shape: `VictronDevice` with `Capability.CHARGE_RATE`. If the
  exposed entity is already in watts, `set_charge_rate`/`read_charge_rate`
  pass the value through almost unchanged instead of converting amps. Check
  the integration's entity carefully before assuming amps.
- Config additions to sketch: `inverter: Literal[..., "victron"]`,
  `victron_max_charge_current_entity` (or `_power_entity`), and window
  control (Venus OS scheduled charging, if used, or an always-on DVCC cap).
- A `VICTRON` preset in `presets.py` once the real entity IDs are confirmed.

## Clean-room note

Derive every entity and service mapping for a new driver **from that
inverter's own Home Assistant integration** (its `services.yaml`, entity
registry, or integration source and docs), never from Predbat. Predbat ships
under a proprietary, non-commercial licence. Do not copy its code, its
`apps.yaml` templates, or its inverter-specific config snippets when building
an ha-spark driver, even as a reference for field names. If you've used
Predbat with a given inverter, treat that experience only as a hint about
which HA integration to look up, then read that integration's own
documentation or source for the mapping.
