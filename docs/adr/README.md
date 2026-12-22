# Architecture decisions

Each record says what was decided and why. Find the rows that match your change, then read those records whole: a
search can land on one sentence and miss its exception. A record's status line says whether it is built.

| ADR | What was decided | Read it before you change |
|---|---|---|
| [0001](0001-derived-base-load-by-energy-balance.md) | House load is worked out from grid, solar, battery and car energy, not read from one sensor. | the load forecast's input, backfill, sign conventions |
| [0002](0002-auditable-over-optimal-planning.md) | The planner uses named reservations and prices, not a solver, so that every plan line has a reason. | the planner, plan reasons, any optimisation or lookahead |
| [0003](0003-ha-spark-owns-the-solis-inverter.md) | ha-spark is the inverter's only controller, drives its timed slots, and owns both edges of the power switch. | the add-on's Solis driver, the safe state, slot use, holds on another inverter model |
| [0004](0004-read-octopus-backend-endpoint-for-happy-hours.md) | Happy Hour bookings come from an undocumented Octopus endpoint, read-only, and a failed read means no booking. | Octopus calls, new third-party endpoints |
| [0005](0005-integration-authority-and-operating-modes.md) | The integration talks to devices and the add-on plans. A site is in Observe, Protect or Optimise. | the split between the two, device modules, bus ownership |
| [0006](0006-configuration-ownership-and-agent-edits.md) | Every setting has one owner and one store. API clients get their own credentials, and agents may only propose edits. | settings, secrets, config import, API clients, agent permissions |
| [0007](0007-protection-evidence-and-outage-boundary.md) | What counts as evidence that the car is charging, when a hold starts and ends, and what is not promised if Home Assistant stops. | holds, evidence freshness, overnight behaviour, shutdown, unattended export |
| [0008](0008-operating-mode-and-authority-lifecycle.md) | How modes change, who may write, how the add-on's commands are checked, and how fallback starts and ends. | transitions, write gates, the command channel, epochs, fallback, owner services, removal |
| [0009](0009-planner-mediated-overrides.md) | "Charge now", "Don't charge" and "Keep battery" would be instructions to the planner, not device commands. | manual overrides |
| [0010](0010-in-app-assistant-and-chat-providers.md) | In-app chat would be a tool-using assistant on one provider that the owner picks, with an offline fallback. | chat, chat providers |
| [0011](0011-integration-identity-is-a-generated-site-id.md) | The integration's identity is a generated site id, so that uninstalling the add-on can't delete it. | unique ids, config entries, discovery, replacing an inverter |
| [0012](0012-native-modbus-replaces-the-overlay-hub.md) | The integration's own Modbus connection replaces the YAML overlay on native sites. | Solis transport, gateway clients, migration and rollback |
| [0013](0013-durable-opt-in-is-owner-export-supervision.md) | One owner switch supervises every export event, and such exports may run with nobody present. | native export, supervision, the tripwire |
| [0014](0014-manual-soc-trust-override.md) | In a manual session the owner may charge by hand although the battery reading isn't trusted. | SoC gating, manual control, supply-guard restores |
| [0015](0015-dispatch-hold-handover.md) | A dispatch hold may let the inverter charge during a cheap dispatch, under strict live checks. | holds, dispatch purchases, Slot 2 writes |
| [0016](0016-corroborated-addon-dispatch-windows.md) | The integration may act on a dispatch window the add-on found, if its own car evidence agrees. | dispatch evidence, how a dispatch hold starts or ends |
| [0017](0017-happy-hour-fills-to-full-and-holds.md) | A booked Happy Hour charges towards 100 %, then holds the battery there. | Happy Hours, the target cap, dated windows |
| [0018](0018-pack-telemetry-as-a-soc-source.md) | Battery packs may supply the SoC, once they have been trusted for long enough. | SoC sources, SoC trust and recovery |
