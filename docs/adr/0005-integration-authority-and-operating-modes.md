# Integration authority and operating modes

Status: accepted (2026-10-10), confirmed by the owner during the live discussion of
[ADR: the integration/add-on split and the reversal of the HA-as-transport decision](https://github.com/Kylevdm/ha-spark/issues/248).
Amended by [ADR-0008](0008-operating-mode-and-authority-lifecycle.md): fallback
applies only in Optimise, and Protect does not depend on the add-on. Add-on
commands are fetched by the integration over the authenticated discovery
channel, not sent as HA services ([ADR-0008, amended by #291](0008-operating-mode-and-authority-lifecycle.md)).
Amended on 2026-10-17 by
[Integration architecture: a universal core with per-device modules](https://github.com/Kylevdm/ha-spark/issues/336):
device modules are in-tree only, and an owner-built device may be entity-backed.
Also amended by [ADR-0012](0012-native-modbus-replaces-the-overlay-hub.md) (transport)
and [ADR-0014](0014-manual-soc-trust-override.md) (owner charge edits
while SoC is untrusted).

**State (2026-12-22, 0.51.2): implemented for native Solis sites and Solcast.**
The AlphaESS module ([#360](https://github.com/Kylevdm/ha-spark/issues/360)) and the
entity-backed V2L module ([#49](https://github.com/Kylevdm/ha-spark/issues/49)) are not
built. The follow-up decisions at the end are all settled, by ADR-0006, ADR-0007,
ADR-0008 and [ADR-0009](0009-planner-mediated-overrides.md).

Two points differ from the text below:

- **Add-on-owned sites.** "The integration owns writes, protection and fallback"
  is true only of an integration-owned site
  ([ADR-0008, two authority owners](0008-operating-mode-and-authority-lifecycle.md#amendment-2026-12-22-two-authority-owners)).
- **Moving to Observe.** On an integration-owned site, if restoring the fallback
  schedule is refused, or no valid schedule is saved, the move to Observe still
  completes, with no notice about the schedule. A write that fails or can't be
  verified still blocks it. On an add-on-owned site all of these block it.

The companion integration owns device I/O, entities, command validation,
device limits, write authority, and read-back verification. The add-on owns
energy planning, learning, and the ingress UI. The integration fetches add-on
commands over the authenticated discovery channel and exposes entities for
observed results. Without the add-on,
it continues exposing entities and accepting authorised manual changes, with
an availability warning.

## Operating modes

- Observe collects data, learns from eligible history, and previews plans
  without hardware writes.
- Protect continues learning and prevents battery-to-car discharge. Ordinary
  charging schedules remain under manual control; protection owns the controls
  necessary to apply and release a hold.
- Optimise continues learning and executes the full automatic energy plan.

Learning remains subject to existing evidence and calibration trust gates.
These are proposed product modes; their mapping to existing proactive-mode
and device-authority gates remains to be specified, without silently enabling
writes for existing observe or simulate configurations.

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
the add-on is unavailable and the previous mode was Protect or Optimise, the
integration applies and verifies an owner-configured fallback charging schedule:
conservative charging limits, known charging times, and scheduled battery
export disabled. Setup must establish those values; there is no universal
charging time or limit. Show fallback active and notify through HA. Returning
to Observe does not authorise fallback writes. When the add-on returns, check
current conditions before resuming the previous mode.

The integration also executes battery-to-car protection without the add-on
when enabled. This refines the original no-decisions split: device safeguards,
fixed fallback execution, and this narrow protection rule belong to the
integration; energy optimisation belongs to the add-on. On hardware where a
hold disables the whole inverter, an applicable hold outranks fallback charging.

These guarantees require HA and the integration to remain running. An HA outage
can only rely on device-resident behavior, which needs separate specification.

## Liveness and recovery

During ordinary Protect or Optimise operation, two minutes without an add-on
heartbeat triggers fallback. An active manual session keeps its agreed deadline,
including an explicit-until-resumed session. Observe never starts writing because
a heartbeat is missing. Recovery requires fresh inputs and verified application
before fallback active clears.

A validated fallback schedule is required before enabling Protect or Optimise.
Onboarding establishes charging times, device/bank limits, and read-back support.
Observe remains available immediately.

Switching from active control to Observe first performs a verified handover:
cancel automatic export, release protection holds, and restore the configured
fallback charging schedule. Show switching to Observe until this succeeds;
failures remain visible rather than claiming completion. Once in Observe,
ha-spark makes no writes; the inverter may run its resident charging schedule.
This is an explicitly authorised transition, not a write exception inside Observe.

## One owner per inverter bus

The companion integration is the sole Modbus client for each physical inverter
bus, with one shared connection for reads, writes, protection, fallback, and
read-back. Disconnect old integrations, overlay hubs, and direct clients at
cutover. Multi-client gateway support does not grant concurrent control authority.
The add-on uses the integration's command channel and entities, not a direct
Modbus connection.
Gateway caching must be disabled, following
[Research: the full Solis Modbus register map over a Waveshare RS485-to-TCP gateway](https://github.com/Kylevdm/ha-spark/issues/249).

## Core and device modules (amended by #336, 2026-10-17)

The integration is a device-agnostic core plus one device module per kind of
device, all inside this one integration and released in lockstep. Separate or
third-party module integrations are not supported: every code path that can
actuate hardware stays in the reviewed repository. The core decides *when and
whether* to write (authority, mode, limits, supply guard, holds, fallback, the
verify loop); a module decides *how* (transport, register or entity map, intent
translation, read-back comparison).

A module normally owns its bus, as above. The exception is an **entity-backed**
module for a device whose firmware the owner maintains, first the V2L charger:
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
device-resident bounds hold. The V2L charger's current counts against the
battery-bank current limit; the supply guard ignores it, because car energy
isn't grid import.

## Supersession and retained constraints

- Supersedes the transport policy in
  [Grilling: multi-inverter driver foundation architecture](https://github.com/Kylevdm/ha-spark/issues/75):
  native device I/O becomes the companion integration's responsibility, rather
  than an exception requiring a defect in a third-party integration. The
  integration's command channel and HA entities are the add-on-to-integration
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
  manual writes require explicit authority and validation. Detailed gate mapping
  remains to be specified; this planning decision changes no runtime gates.

## Follow-up decisions

The following questions remain required for the complete build-ready spec:

- **Operating-mode and authority lifecycle:** transition table, restart order,
  persistent deadlines/ownership, authenticated and fresh heartbeats, concurrent
  commands, partial apply failures, exact until-tomorrow time, and mapping from
  existing proactive-mode/authority settings. Include fallback validation and
  shared site/bank limits. The agreed modes and two-minute timeout are inputs.
- **Protection evidence and whole-HA outage behavior:** fresh/stale EV and
  dispatch evidence, hold entry/release and overnight exceptions, hybrid-inverter
  side effects, fallback and invalid-SoC interactions, and device-resident
  guarantees when HA cannot run. Hardware claims require validation.
- [Manual override: force charge or stop charging by hand](https://github.com/Kylevdm/ha-spark/issues/255)
  retains command parameters and precedence, using this authority/expiry
  contract. Temporary manual ownership differs from an individual override command.
- [Config store: what leaves the Supervisor options, where it lives, and who edits it](https://github.com/Kylevdm/ha-spark/issues/253)
  must cover authoritative fallback settings, the integration's durable offline
  copy, and deadline persistence. It owns storage/synchronisation details.
