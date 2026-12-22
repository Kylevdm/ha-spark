# Protection evidence and the Home Assistant outage boundary

Status: accepted (2026-10-12), confirmed by the owner in [Battery-to-car protection: stale evidence and whole-HA outage behavior](https://github.com/Kylevdm/ha-spark/issues/267). Implemented for Solis as of 0.51.2; AlphaESS stays in Observe (#196). Changed by later ADRs, see [the 2026-12-22 amendment](#amendment-2026-12-22-later-changes). Amended by [ADR-0008](0008-operating-mode-and-authority-lifecycle.md): invalid SoC blocks SoC-derived writes, not the fixed fallback schedule. It refines the protection and fallback policy in [ADR-0005](0005-integration-authority-and-operating-modes.md) and the earlier unreadable-EV rule from [Battery feeds the car when the EV charges without a matching Octopus dispatch](https://github.com/Kylevdm/ha-spark/issues/170).

The integration owns protection while Home Assistant runs, including when the add-on is unavailable. Evidence must be fresh under a validated, source-specific maximum age; an unchanged cached HA state is not proof of a new report. Unknown EV or dispatch evidence starts no new hold. An already confirmed EV hold survives unreadable or stale evidence, add-on restarts, and integration restarts until five fresh consecutive not-charging reports or an explicit owner handover that disables protection. A known dispatch hold lasts only until its last trusted end time; stale updates cannot extend it. Fresh EV evidence or a retained EV hold may continue protection after that deadline. A retained hold that cannot clear raises a degraded alert and requires explicit owner action to release without clear evidence.

During an add-on outage, an applicable hold outranks the integration's fixed fallback charging. The overnight exception applies only inside a verified battery charge window **and** when fresh battery-direction evidence shows no discharge into the car. Missing or discharging power evidence applies protection. Invalid SoC blocks charging, export, and any SoC-dependent protection command; a separately validated, read-back-verified discharge-only hold may continue if its command needs no SoC value. Neither the integration nor the add-on invents a substitute SoC.

At hold release, the integration checks current authority, fresh evidence, and the intended schedule and limits, then verifies restoration before removing the hold. Optimise uses a fresh plan; Protect restores the manual charging schedule. During temporary manual control, only protection-owned controls may be restored: the integration must not overwrite the owner's other edits. A failed restoration or read-back leaves the hold in place and reports the fault. On startup, the integration reads durable ownership and last confirmed hold state, current EV and dispatch evidence, and device state before releasing a hold or applying fallback or plan writes. It renews an expiring device hold only after validating its command and authority. A deliberate HA shutdown preserves a verified active hold unless the owner explicitly takes control; shutdown is not evidence that the EV stopped.

These rules promise protection only while HA and the integration run. Graceful shutdown can leave a device control in place, but an abrupt HA outage cannot execute cleanup or renewal. No Solis switch persistence, AlphaESS dead-man behavior, or gateway watchdog is assumed without a model-specific test. The setup UI must disclose the remaining whole-HA outage risk. Protect and Optimise are unavailable for a model until a hold command, its read-back, release, side effects, and freshness-capable evidence have been validated; Observe remains available. A hybrid model whose coarse switch stops solar requires a validated discharge-only control. Unattended battery export is prohibited where a resident export window repeats daily unless a validated device-resident expiry or equivalent bound prevents export after HA stops. A repeating charge window may serve as the agreed fallback.

## Amendment (2026-12-22): later changes

**Unattended export (owner ruling, 2026-12-22).** The owner allows unattended export
on a native site through the durable opt-in, as an exception to the ban above.
There is still no device-resident expiry.
[ADR-0013](0013-durable-opt-in-is-owner-export-supervision.md) states the
remaining risk. The ban stands everywhere else.

**Holds:**

- A corroborated add-on dispatch window can start or extend a dispatch hold
  ([ADR-0016](0016-corroborated-addon-dispatch-windows.md)).
- During a live handover the switch is `On` while the dispatch hold stands
  ([ADR-0015](0015-dispatch-hold-handover.md)).
- **Known gap:** the overnight exception's battery-direction check applies only to
  EV holds. A dispatch that starts inside the charge window starts no dispatch
  hold, even while the battery discharges or after the window ends
  ([#1029](https://github.com/Kylevdm/ha-spark/issues/1029)). Until that ships, only an EV
  hold, which needs fresh EV evidence, protects the battery during that dispatch.
- A dispatch hold also ends early, on an explicit owner handover or on a fresh trusted
  report that no dispatch is running, unless an add-on window still backs it (ADR-0016).
- A native release writes no schedule. An ordinary release in Optimise reads the
  inverter's schedule back and compares it with the last one verified: the plan's, or
  the fallback schedule while fallback is active. In Protect, in a manual session, and
  in an owner handover to Observe or to manual control without protection, it accepts
  any schedule it can read.

**Evidence.** An owner can name a second entity that vouches for a source which
reports only when it changes. An unchanged report up to 12 hours old then counts as
fresh while that entity keeps reporting
([#679](https://github.com/Kylevdm/ha-spark/issues/679)). It never clears an EV hold.

**SoC.** [ADR-0014](0014-manual-soc-trust-override.md) lets the owner's own
charge edits through while SoC is untrusted, in a manual session started for that.
[ADR-0018](0018-pack-telemetry-as-a-soc-source.md) adds battery packs as a
second measured source. Neither invents a value.

**Add-on-owned sites.** There the add-on runs the holds. While it is stopped no hold
starts or is released; a switch already `Off` for a running hold stays `Off`
([ADR-0008, two authority owners](0008-operating-mode-and-authority-lifecycle.md#amendment-2026-12-22-two-authority-owners)).

## Required validation before implementation

State on 2026-12-22, for the reference Solis:

- **Done:** report cadence and maximum ages
  ([#419](https://github.com/Kylevdm/ha-spark/issues/419),
  [#679](https://github.com/Kylevdm/ha-spark/issues/679)), and the clean-shutdown policy
  (#195). [#704](https://github.com/Kylevdm/ha-spark/issues/704) also showed that the battery
  doesn't feed the car during a forced charge window, but does as soon as it ends.
- **No recorded test:** whether the switch survives an inverter restart or a Home
  Assistant outage, and how an export window behaves without Home Assistant
  ([#1036](https://github.com/Kylevdm/ha-spark/issues/1036)). Keep
  assuming that the switch doesn't persist and that the window repeats.

The AlphaESS item is open in #196.

- Establish the actual report cadence and trustworthy freshness signal for each supported EV, dispatch, and battery-direction source, then set and test its maximum age. Test stale positive, stale negative, unavailable, and recovery states separately.
- On each supported Solis model, verify hold and release read-back, whether the switch survives HA stop, HA restart and device restart, and whether it also stops PV. Verify how timed export windows behave without HA and whether any device-resident expiry can bound them. Do not generalise the battery-only AC-coupled result to a hybrid model.
- On each supported AlphaESS model, test the local dispatch hold under real house load, its PV and charging side effects, duration units and expiry without renewal, restart behavior, read-back, SoC field requirements, and precedence against resident charge or discharge schedules. [AlphaESS can't enforce holds: no hold surface](https://github.com/Kylevdm/ha-spark/issues/196) tracks the reference-hardware test.
- Test a graceful stop, abrupt HA loss, add-on loss, and restart while an EV hold is active. Confirm that no startup or shutdown path enables battery discharge into a still-charging car; the policy for [Clean shutdown releases a live EV charging hold](https://github.com/Kylevdm/ha-spark/issues/195) is settled here, while its implementation remains separate.
