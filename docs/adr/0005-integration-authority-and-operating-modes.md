# Integration authority and operating modes

Status: accepted (2026-10-10, [#248](https://github.com/Kylevdm/ha-spark/issues/248)). Implemented as of 0.51.2 for native Solis sites and Solcast; the AlphaESS module ([#360](https://github.com/Kylevdm/ha-spark/issues/360)) and the entity-backed V2L module ([#49](https://github.com/Kylevdm/ha-spark/issues/49)) are not built. [ADR-0008](0008-operating-mode-and-authority-lifecycle.md) settles the lifecycle in detail and takes precedence. Changed by [#336](https://github.com/Kylevdm/ha-spark/issues/336) (2026-10-17: device modules), [ADR-0012](0012-native-modbus-replaces-the-overlay-hub.md) (transport), [ADR-0014](0014-manual-soc-trust-override.md) (owner charge edits while SoC is untrusted) and an audit against 0.51.2 (2026-12-22, [#1032](https://github.com/Kylevdm/ha-spark/issues/1032)).

This ADR describes an **integration-owned** site. On an add-on-owned site the add-on
writes and protects ([ADR-0008, two authority owners](0008-operating-mode-and-authority-lifecycle.md#two-authority-owners)).

On an integration-owned site the companion integration owns device I/O, entities,
command validation, device limits, write authority, and read-back verification,
and the add-on owns energy planning, learning, and the ingress UI. The integration
fetches add-on commands over the authenticated discovery channel and exposes
entities for observed results. Without the add-on,
it continues exposing entities and accepting authorised manual changes, with
an availability warning.

## Operating modes

- Observe collects data, learns from eligible history, and previews plans.
  ha-spark writes nothing by itself, but edits to the native device entities (by
  automations too) and a clock sync the owner asks for still reach the inverter
  ([ADR-0008, who may act](0008-operating-mode-and-authority-lifecycle.md#who-may-act)).
- Protect continues learning and prevents battery-to-car discharge. Ordinary
  charging schedules remain under manual control; protection owns the controls
  necessary to apply and release a hold, and the supply guard may cut and restore
  the charge current.
- Optimise continues learning and executes the full automatic energy plan.

Learning remains subject to existing evidence and calibration trust gates.

## Manual control

Direct HA edits to automatically owned controls require explicit handover.
Temporary manual control offers one hour (default), until tomorrow at a
displayed household-clock time, or until explicitly resumed. A persistent
banner displays the current handover and deadline. Deadlines survive restarts.
At expiry, return to the previous operating mode using current conditions and
a fresh plan, never replaying an old plan.

Keep battery-to-car protection is an option, enabled by default during manual
control. When enabled, its required controls remain owned by ha-spark and the
UI identifies them. Disabling protection is explicit and lasts only for that
manual session. Limits, command validation, and read-back still apply.

## Fallback during add-on unavailability

The integration persists the manual-control deadline. When it expires while
the add-on is unavailable and the previous mode was Optimise, the integration
applies and verifies an owner-configured fallback charging schedule:
conservative charging limits, known charging times, and scheduled battery
export disabled. Setup must establish those values; there is no universal
charging time or limit. Show fallback active and notify through HA. Fallback never
runs in Observe or Protect; a move out of Optimise writes the schedule once, as a
step of that move. When the add-on returns, check current conditions before
resuming the previous mode.

The integration also executes battery-to-car protection without the add-on
when enabled. This refines the original no-decisions split: device safeguards,
fixed fallback execution, and this narrow protection rule belong to the
integration; energy optimisation belongs to the add-on. On hardware where a
hold disables the whole inverter, an applicable hold outranks fallback charging.

These guarantees require HA and the integration to remain running. An HA outage
can only rely on device-resident behavior, which needs separate specification.

## Liveness and recovery

In Optimise, two minutes without an add-on heartbeat triggers fallback. In
Protect it is only a warning, because protection doesn't need the add-on. An active manual session keeps its agreed deadline,
including an explicit-until-resumed session. Observe never starts writing because
a heartbeat is missing. Recovery requires a plan from fresh inputs whose charge
writes verify before fallback active clears.

A validated fallback schedule is required before enabling Optimise.
Onboarding establishes charging times, device/bank limits, and read-back support.
Observe remains available immediately.

A move to Observe first hands the controls back, in the steps that
[ADR-0008's transition table](0008-operating-mode-and-authority-lifecycle.md#transitions)
gives for the mode being left: only a move from Optimise clears export and dated
windows and writes the fallback schedule. Show switching to Observe until the steps
succeed; failures remain visible rather than claiming completion. A missing or
refused fallback schedule doesn't block the move, because Observe is the owner's safe
exit. In Observe the inverter may run its resident charging schedule.
This is an explicitly authorised transition, not a write exception inside Observe.

## One owner per inverter bus

The companion integration is the sole Modbus client for each physical inverter
bus, with one shared connection for reads, writes, protection, fallback, and
read-back. Disconnect old integrations, overlay hubs, and direct clients at
cutover. Multi-client gateway support does not grant concurrent control authority.
The add-on has no Modbus connection of its own. It learns device state from the
integration's authenticated site snapshot and acts through the command channel,
never through Home Assistant entities, whose state any caller can overwrite.
Gateway caching must be disabled, following
[Research: the full Solis Modbus register map over a Waveshare RS485-to-TCP gateway](https://github.com/Kylevdm/ha-spark/issues/249).

## Core and device modules

The integration is a device-agnostic core plus one device module per kind of
device, all inside this one integration and released in lockstep. Separate or
third-party module integrations are not supported: every code path that can
actuate hardware stays in the reviewed repository. The core decides *when and
whether* to write (authority, mode, limits, supply guard, holds, fallback, the
verify loop); a module decides *how* (transport, register or entity map, intent
translation, read-back comparison).

A module normally owns its bus, as above. The exception is an **entity-backed**
module for a device whose firmware the owner maintains, first the V2L charger
([#49](https://github.com/Kylevdm/ha-spark/issues/49), not built):
the module reads and writes that device's own HA entities instead of owning a
bus. The HA-as-transport reversal was about third-party integration defects,
which do not apply to owner-built firmware. Because the integration cannot
refuse other callers' writes to those entities, the device's protection rests
on device-resident bounds (owner-set ceilings validated at setup, verified safe
offline values), and read-back must use a value the device itself reports, never
the commanded entity's echo. A write with no device-reported counterpart is
`unverified` and can't be used to leave fallback. This is an exception to
[ADR 0008](0008-operating-mode-and-authority-lifecycle.md)'s refusal of other
callers' writes in Optimise: for an entity-backed device, only the
device-resident bounds hold. The V2L charger's current must count against the
battery-bank current limit. Neither the planner nor the integration subtracts it yet
([#1037](https://github.com/Kylevdm/ha-spark/issues/1037)), so the owner has to leave room for it in that limit. The supply
guard ignores it, because car energy isn't grid import.

## Supersession and retained constraints

- Supersedes the transport policy in
  [Grilling: multi-inverter driver foundation architecture](https://github.com/Kylevdm/ha-spark/issues/75):
  native device I/O becomes the companion integration's responsibility, rather
  than an exception requiring a defect in a third-party integration. The
  authenticated site snapshot and command channel are the add-on-to-integration
  boundary. The shared connection
  per bus rule remains, with the companion integration as owner.
- Supersedes the narrow-overlay / do-not-rebuild-integration scope underlying
  [the native Solis charge implementation](https://github.com/Kylevdm/ha-spark/issues/84)
  and [Is solax-modbus the right integration to build the driver on?](https://github.com/Kylevdm/ha-spark/issues/87).
  The companion replaces Solis, AlphaESS local I/O, and Solcast responsibilities;
  full Solis parity remains separately scoped. Octopus remains consumed.
- Amends [ADR-0003](0003-ha-spark-owns-the-solis-inverter.md)'s permanent
  ownership model with explicit temporary handover and integration-enforced
  authority. Historical hardware evidence, coordinated cutover, exclusive
  ownership of each control, and verified writes remain requirements. Manual
  schedule editing and protection can coexist only with explicit control ownership.
- The LLM never commands hardware. SoC integrity, site/bank/device limits, secret
  handling, failure isolation, and write-if-changed requirements remain. Standalone
  manual writes require explicit authority and validation.
