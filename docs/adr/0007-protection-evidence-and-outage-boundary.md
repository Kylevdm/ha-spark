# Protection evidence and the Home Assistant outage boundary

Status: accepted (2026-10-12, [#267](https://github.com/Kylevdm/ha-spark/issues/267)). Implemented for Solis as of 0.51.2; AlphaESS stays in Observe ([#196](https://github.com/Kylevdm/ha-spark/issues/196)). It refines the protection and fallback policy in [ADR-0005](0005-integration-authority-and-operating-modes.md). Changed by [ADR-0008](0008-operating-mode-and-authority-lifecycle.md) (the fixed fallback schedule doesn't need SoC), [ADR-0013](0013-durable-opt-in-is-owner-export-supervision.md), [ADR-0014](0014-manual-soc-trust-override.md), [ADR-0015](0015-dispatch-hold-handover.md), [ADR-0016](0016-corroborated-addon-dispatch-windows.md), [ADR-0018](0018-pack-telemetry-as-a-soc-source.md), [#679](https://github.com/Kylevdm/ha-spark/issues/679) and an audit against 0.51.2 (2026-12-22, [#1032](https://github.com/Kylevdm/ha-spark/issues/1032)).

On an integration-owned site the integration owns protection while Home Assistant runs, including when the add-on is unavailable. On an add-on-owned site the add-on runs the holds: while it is stopped no hold starts or is released, and a switch already `Off` for a running hold stays `Off` ([ADR-0008, two authority owners](0008-operating-mode-and-authority-lifecycle.md#two-authority-owners)). During an add-on outage, an applicable hold outranks the integration's fixed fallback charging.

**Evidence.** Evidence must be fresh under a validated, source-specific maximum age; an unchanged cached HA state is not proof of a new report. The owner can name a second entity that vouches for an EV or dispatch source which reports only on change: an unchanged report up to 12 hours old then counts as fresh while that entity keeps reporting. Neither the integration nor the add-on invents a substitute SoC; battery packs are a second measured source ([ADR-0018](0018-pack-telemetry-as-a-soc-source.md)).

## How a hold starts

- **Fresh evidence only.** Unknown EV or dispatch evidence starts no new hold. On an integration-owned site a corroborated add-on window can also start a dispatch hold ([ADR-0016](0016-corroborated-addon-dispatch-windows.md)).
- **Overnight, EV.** The overnight exception stops a new EV hold only inside a verified battery charge window **and** when fresh battery-direction evidence shows no discharge into the car. Missing or discharging power evidence applies protection.
- **Overnight, dispatch: known gap ([#1029](https://github.com/Kylevdm/ha-spark/issues/1029)).** A dispatch that starts inside the charge window starts no dispatch hold, whatever the battery does and even after the window ends, so only an EV hold protects the battery during it. An add-on-owned site compares the start with its configured overnight window. An integration-owned site compares it with the window freshly read from every inverter's Slot 1, and starts the hold if any of them can't be read or doesn't cover it.

## How a hold ends

- **EV hold.** A confirmed EV hold survives unreadable or stale evidence, add-on restarts and integration restarts until five consecutive fresh not-charging reports, each newer than the last, or an explicit owner handover that disables protection. On an integration-owned site only the EV source's own reports count ([#679](https://github.com/Kylevdm/ha-spark/issues/679)). On an add-on-owned site the reports of the entity that vouches for it count too, because a source that reports only on change could otherwise never end the hold ([#419](https://github.com/Kylevdm/ha-spark/issues/419)).
- **Dispatch hold.** It lasts until its last trusted end time, and ends earlier on a fresh trusted report that no dispatch is running or on an explicit owner handover. Stale updates cannot extend it. A corroborated add-on window can extend it and keeps it to that window's end (ADR-0016). Fresh EV evidence or a retained EV hold may continue protection after that. During a live handover the switch is `On` while the hold stands ([ADR-0015](0015-dispatch-hold-handover.md)).
- **Owner handover.** A move to Observe, or to manual control without protection, releases a hold without clear evidence. On an integration-owned site only the first attempt does ([#1042](https://github.com/Kylevdm/ha-spark/issues/1042)). A retry, or disabling the integration, needs one fresh not-charging report from the EV source itself, or a dispatch that has ended with no add-on window behind it.
- **A retained hold that cannot clear** raises a degraded alert and requires explicit owner action to release without clear evidence.

## Releasing the switch

Before it writes `On`, the integration checks current authority and limits, and reads the switch and the schedule. If the switch already reads `On`, it drops the hold and writes nothing. A native release writes no schedule. An ordinary release in Optimise compares the inverter's schedule with the last one verified: the plan's, or the fallback schedule while fallback is active. Protect, a manual session and an explicit owner handover accept any schedule that can be read. During temporary manual control, only protection-owned controls may be restored: the integration must not overwrite the owner's other edits. A failed restoration or read-back leaves the hold in place and reports the fault. [ADR-0003](0003-ha-spark-owns-the-solis-inverter.md) covers the add-on's release and its safe state.

On startup, the integration reads durable ownership and last confirmed hold state, current EV and dispatch evidence, and device state before releasing a hold or applying fallback or plan writes. It renews an expiring device hold only after validating its command and authority. A deliberate HA shutdown preserves a verified active hold unless the owner explicitly takes control; shutdown is not evidence that the EV stopped.

## What an invalid SoC blocks

Invalid SoC blocks charge-window writes, charge-current increases, export, and any SoC-dependent protection command. Three things still pass, each under its other checks:

- the fixed fallback schedule, which uses no SoC ([ADR-0008](0008-operating-mode-and-authority-lifecycle.md));
- a separately validated, read-back-verified discharge-only hold whose command needs no SoC value;
- in a manual session started with protection off and `override_soc_trust`, charge edits to the native entities, and supply-guard restores up to the last such current edit on that inverter ([ADR-0014](0014-manual-soc-trust-override.md)).

## The Home Assistant outage boundary

These rules promise protection only while HA and the integration run. Graceful shutdown can leave a device control in place, but an abrupt HA outage cannot execute cleanup or renewal. No Solis switch persistence, AlphaESS dead-man behavior, or gateway watchdog is assumed without a model-specific test. The setup UI must disclose the remaining whole-HA outage risk. Protect and Optimise are unavailable for a model until a hold command, its read-back, release, side effects, and freshness-capable evidence have been validated; Observe remains available. A hybrid model whose coarse switch stops solar requires a validated discharge-only control. Unattended battery export is prohibited where a resident export window repeats daily unless a validated device-resident expiry or equivalent bound prevents export after HA stops. The one exception is native export under the owner's durable opt-in, which has no such bound; [ADR-0013](0013-durable-opt-in-is-owner-export-supervision.md) states the risk the owner accepted. A repeating charge window may serve as the agreed fallback.

## Validation still required

Done for the reference Solis: report cadence and maximum ages ([#419](https://github.com/Kylevdm/ha-spark/issues/419), [#679](https://github.com/Kylevdm/ha-spark/issues/679)), and the clean-shutdown policy ([#195](https://github.com/Kylevdm/ha-spark/issues/195)). [#704](https://github.com/Kylevdm/ha-spark/issues/704) showed that the battery doesn't feed the car during a forced charge window, but does as soon as it ends.

- **Solis, no recorded test ([#1036](https://github.com/Kylevdm/ha-spark/issues/1036)):** whether the switch survives an inverter restart or a Home Assistant outage, and how an export window behaves without Home Assistant. Assume that the switch doesn't persist and that the window repeats.
- **Any new EV, dispatch or battery-direction source:** establish its report cadence and maximum age, then test stale positive, stale negative, unavailable and recovery states separately.
- **Any other Solis model:** verify hold and release read-back, whether the switch also stops PV and survives a Home Assistant stop and a device restart, how a timed export window behaves without Home Assistant, and whether anything in the device can end that window. The battery-only AC-coupled result says nothing about a hybrid model.
- **Every supported inverter, with an EV hold active:** test a graceful stop, an abrupt Home Assistant loss, an add-on loss and a restart. No startup or shutdown path may let the battery discharge into a car that is still charging.
- **Each supported AlphaESS model ([#196](https://github.com/Kylevdm/ha-spark/issues/196)):** test the local dispatch hold under real house load, its PV and charging side effects, duration units and expiry without renewal, restart behavior, read-back, SoC field requirements, and precedence against resident charge or discharge schedules.
