# Operating-mode and authority lifecycle

Status: accepted (2026-10-12, [#266](https://github.com/Kylevdm/ha-spark/issues/266)). Implemented as of 0.51.2, except everything about overrides ([ADR-0009](0009-planner-mediated-overrides.md)). It completes the lifecycle left open by [ADR-0005](0005-integration-authority-and-operating-modes.md), takes precedence over it and [ADR-0007](0007-protection-evidence-and-outage-boundary.md) where they differ, and uses the stores fixed by [ADR-0006](0006-configuration-ownership-and-agent-edits.md).

Changed by [#291](https://github.com/Kylevdm/ha-spark/issues/291) (2026-10-13: commands are fetched, not sent as services), [#324](https://github.com/Kylevdm/ha-spark/issues/324) (2026-10-15: owner services, clock sync, notices, version skew, unknown authority), [#322](https://github.com/Kylevdm/ha-spark/issues/322) (2026-10-24: site snapshot and plan summary), [#563](https://github.com/Kylevdm/ha-spark/issues/563) (2026-10-29: two authority owners), an audit against 0.51.2 (2026-12-22, [#1032](https://github.com/Kylevdm/ha-spark/issues/1032)), [#1033](https://github.com/Kylevdm/ha-spark/issues/1033) (2026-12-22: a notice when a move to Observe skips the fallback schedule, a repair for an uncleared export window), [#1041](https://github.com/Kylevdm/ha-spark/issues/1041) (2026-12-22: returning to Optimise from a manual session is checked, because the site could sit there with no valid fallback schedule) and [ADR-0019](0019-cell-safety-check.md) (2026-12-23: a cell stop limits owner edits, and a move to Observe can leave the switch `Off`).

## Two authority owners

Each site has exactly one **authority owner**, the add-on or the integration. The
inverter transports in the site topology decide which: all `native` means the integration, and any `legacy`
inverter, or none, means the add-on. A change of owner takes effect only after a
durable handshake, and nothing writes while it is pending.

The rest of this ADR describes an **integration-owned** site. An **add-on-owned** site differs:

- The add-on's own durable store holds the mode, holds and epoch. The add-on writes
  the hardware and runs protection.
- There is no temporary manual control.
- While the add-on is stopped, no hold starts or is released. A switch already `Off`
  for a running hold stays `Off`.
- The supply guard writes only in Optimise.
- A move from Optimise to Observe stays pending until the fallback schedule is written
  and verified.
- An active mode needs exactly one inverter.

## Scope and source of truth

There is one operating mode for the whole site, and temporary manual control hands over the whole site's controls. Every device must be validated for the selected mode; one unvalidated device blocks that mode for the site. Per-bank modes and owner-declared unmanaged devices are out of scope for v1, because a bank shared between a controlled and an uncontrolled inverter puts the planner against flows it cannot command.

On an integration-owned site the integration's durable runtime store is the only source of truth for the operating mode, the manual session (deadline, return-to mode, protection kept or not), fallback active and its causes, any transition in progress, and the authority epoch. The add-on keeps no copy: it reads this state from the integration and requests every change through one integration authority command. A config save never changes it.

## Legacy gates are retired, not mapped

`proactive_mode` (`off`/`simulate`/`on`) and per-device `ControlAuthority` (`observe`/`ha_spark`/`supplier`) are retired. Nothing is mapped from them. Every install starts in Observe; no legacy value, including `on` with `ha_spark`, carries into Protect or Optimise. `supplier` is dropped.

## Transitions

| From → To | Refused unless | Steps |
|---|---|---|
| Observe → Protect | every device has a validated hold, release, read-back and freshness contract (ADR-0007), protection evidence is configured, and every inverter's limits are confirmed | protection starts evaluating evidence; the only charging writes are the supply guard's cuts and restores |
| Observe or Protect → Optimise | the above, a valid fallback schedule, a grid-charge permission that every inverter's last poll read as on, a live add-on session, and a trusted SoC with no recovery still running | *activating* until the charge writes of the first fresh plan verify; a failed export or dated charge window doesn't delay it |
| Optimise → Protect | — | clear the export window and Slots 2 and 3, dated charge windows included, then write the fallback schedule as the owner's starting schedule. Every write must verify, so a missing schedule blocks the move. Protection continues |
| Optimise → Observe | — | the same clears and schedule write, then release holds. A write that fails or can't be verified blocks the move. The fallback schedule is the exception: if it is missing or refused, or fails during a cell stop while 0 A isn't verified ([ADR-0019](0019-cell-safety-check.md)), the move goes on and a notice gives the reason |
| Protect → Observe | — | release holds only; no fallback schedule is written and the owner's charging is never touched |
| Protect or Optimise → manual | — | from Optimise, clear the export window and Slots 2 and 3; then hand over every control except those kept protection owns. Without protection, release holds |
| Manual → Protect or Optimise | choosing Optimise needs every Optimise entry condition above; choosing Protect needs nothing | only the return-to mode changes and the deadline stays |
| Manual → its return-to mode (expiry or resume) | never refused for its conditions; without the conditions it needs for Optimise it ends in Protect ([below](#returning-to-optimise)) | Optimise waits for a fresh plan, or re-applies fallback if a cause remains. Protect evaluates evidence again, and the owner's charging edits stay |
| Manual → Observe | — | end the session, finish any clear still owed and release holds; no fallback schedule is written and the owner's edits stay |
| Observe → manual | not offered | ha-spark owns nothing in Observe |

Every change in the table increments the epoch. [ADR-0007](0007-protection-evidence-and-outage-boundary.md) says what evidence a hold release needs. During a cell stop, a move to Observe can end with the switch left `Off` ([ADR-0019](0019-cell-safety-check.md)). A refused transition writes nothing. A transition into an active mode keeps its grant when its first apply partly fails: the UI shows *activating* with the failing actions, failures stay isolated and retry on the normal cycle, and nothing rolls back automatically, because a rollback would be a transition the owner did not request. While a transition is in progress, only → Observe, a manual handover or, during a manual session, a new return-to mode is accepted; any other request is refused as *transition in progress*.

Manual control may start while fallback is active. Protect does not depend on the add-on, so losing the add-on there is a warning only: protection and the supply guard continue. That is why only Optimise needs a fallback schedule.

### Returning to Optimise

The conditions are checked when the session ends, by the same function as a direct entry, because they can change during it. If any needed one is missing the site goes to Protect in one step, as if Protect had been the return-to mode: no fallback schedule is written and the inverter keeps the charge settings it has. One notice names what is missing. Nothing re-enters Optimise later; the owner chooses it again.

What is needed depends on the mode the session started in:

- **Protect:** every Optimise entry condition. The grid-charge permission is one of them, so a single failed poll as the session ends is enough to send it to Protect.
- **Optimise:** only what the owner sets up and Optimise can't replace: protection evidence, confirmed limits and a valid fallback schedule (owner, 2026-12-22). Validated devices, the grid-charge permission, a live add-on session and a trusted, recovered SoC come and go, and a running Optimise already copes without them: an unvalidated device refuses every write, each charge write reads the permission itself, and the other two start fallback. The cost: a site whose grid charging was switched off during the session returns to Optimise, and its charge writes, fallback included, are refused. A SoC cause of fallback also can't clear during a manual session, so requiring SoC would send every session that began in that fallback to Protect, even after SoC recovered. `RETURN_MAY_LACK` in `transitions.py` holds this list.

A deadline that passed while Home Assistant was down follows the same rule at startup. The add-on hasn't answered by then, so its session, the devices and SoC all count as missing: a session that started in Protect ends in Protect.

## Deadlines and the household clock

"One hour" is 3600 seconds of elapsed time. "Until tomorrow" is the next occurrence of a configurable household-clock time, default 07:00, shown with its date before the owner confirms (at 00:30 that is the same morning). It is resolved once, at handover, to a UTC instant: a nonexistent local time in a spring-forward gap moves to the first valid instant after the gap, and an ambiguous fall-back time takes the first occurrence. The stored instant is never re-resolved, so a later household-zone edit cannot move an agreed deadline. The integration enforces deadlines on Home Assistant's UTC clock, never the inverter clock.

## Liveness

The integration polls the add-on's direct API every 30 seconds with the bearer token from Supervisor discovery. A heartbeat counts only when it carries the add-on session the integration has accepted and a control-loop tick inside the two-minute window. It shows that the add-on's control loop is running, not that the plan is good. Pull was chosen over a push service, which any admin, automation, Assist or other add-on could fake.

### State across the boundary

The heartbeat is a bearer-authenticated `POST` from the integration, sent at each poll and at once after a supply-guard change; an authority or hold change waits for the next poll. Its request body is the versioned **site snapshot**: the operating mode, manual session, epoch, fallback causes, holds, supply-guard state, SoC with its trust, device capabilities and limits, major loads, evidence entity ids and the Solcast forecast. Its response is the add-on's **plan summary** (the values behind the plan sensors) plus a commands-pending flag. Both schemas are versioned under `api_version`.

The add-on learns integration-owned or integration-measured state only from the site snapshot, never by reading the integration's entities over REST. Every such value is still a Home Assistant entity for dashboards and automations; the rule binds only the add-on's own reads. Any caller with a Supervisor or long-lived token can overwrite an entity's state with `POST /api/states`. Actuation would stay safe regardless, because the integration re-checks epoch, mode, limits and its own SoC trust on every command, but a forged state could still mislead the planner (a skipped charge), show the owner a false mode, or deny control through a forged epoch. The snapshot is also typed and taken at one instant. The cost is a second representation of each value, built from the same internal state, and a schema that changes on both sides together.

A snapshot older than 90 seconds makes the integration *unreachable* on the add-on side only: ingress shows the mode as unknown and refuses mode changes, and the planner has no SoC to charge on but may still compute for display. The integration keeps acting on its own: holds, the supply guard and cleanup continue, and in Optimise fallback starts after two minutes without a counted heartbeat.

States of consumed integrations (Octopus rates and dispatch slots, load history) are still read over REST and can be forged the same way. v1 accepts this residual: the harm is economic, and limits, the supply guard and holds bound it. The integration does not relay them.

The add-on never pushes a plan state over REST, because it would overwrite the integration's registered entity. The integration creates the plan sensors on the site device from the plan summary. They are `unavailable` without an accepted add-on session, including on version skew, except *last run*, which keeps its last value. SoC-derived plan sensors are also `unavailable` while SoC is untrusted. The planner does not plan with the supply guard's live allowance; the snapshot carries it only so the plan can name a guard-limited shortfall.

### Add-on commands

An add-on command is never accepted as a Home Assistant service call. Every add-on reaches Home Assistant as the shared Supervisor user, so that caller context identifies the proxy, not ha-spark's add-on. Other add-ons that call Home Assistant through the proxy, and scripts they start, carry the same context ([research](https://github.com/Kylevdm/ha-spark/issues/290#issuecomment-6125975356)). A secret in the service data would not help either, because Home Assistant publishes every call's `service_data` on its event bus. v1 defends add-on authority against other add-ons.

- **Delivery.** The integration fetches commands from the add-on's direct API, on the same bearer-authenticated channel as the heartbeat, and posts each command's result back on it. To avoid waiting for the next poll, the add-on calls a data-free `commands pending` service that anyone may call; it only prompts a fetch. Fetches are coalesced (one in flight, one queued), so a faked nudge costs at most an extra fetch. Every counted heartbeat also collects pending commands.
- **Endpoint trust.** The integration accepts a Supervisor discovery only when its add-on slug is exactly ha-spark's, repository prefix included, and connects only to that discovery's host and port. The config flow has no manual host, port and token entry, so setup needs the add-on. Supervisor's internal DNS is trusted; the add-on does not prove itself with a second credential.
- **Credential.** The add-on generates a random 256-bit bearer token at every boot, keeps it in memory only (never `/data` or the options), and posts it to discovery with its new session id. Supervisor replays stored discoveries to Core at startup, so a Home Assistant restart keeps the current token and session; an add-on restart rotates both, and the new session increments the epoch. The integration keeps the token in its config entry, sends it with every request, and redacts it from logs and diagnostics; the add-on compares it in constant time. Stopping or removing the add-on withdraws the discovery; liveness is then lost (fallback in Optimise).
- **Freshness.** Each command carries the session id, the authority epoch, and a sequence number that increases within the session. The integration rejects an unknown session (*stale session*), an epoch mismatch (*stale authority*), and a sequence at or below the last one it applied (*replayed*).
- **The add-on's port.** One port serves two auth regimes: ingress routes accept only the ingress proxy's address and require `X-Remote-User-Id` for mutations; integration routes (heartbeat, command fetch, results) require the bearer token and are not reachable through ingress. Everything else is refused.
- **Transport.** Add-on authority no longer depends on the Home Assistant caller context, so the Supervisor's Unix-socket path and its older TCP fallback need no separate proof.

Requests from API clients ([ADR-0006](0006-configuration-ownership-and-agent-edits.md)) are never add-on commands. A client asks the add-on, the add-on decides under its own gates, and only the add-on's own fetched commands reach the integration.

## Stale and racing commands

The authority epoch is a durable counter incremented on every mode change, manual start or end, fallback entry or exit, and new add-on session. An add-on whose command is refused as *stale authority* replans. Writes are serialised on one queue per bus. A transition waits for an in-flight bus write to finish, never aborting mid-write, then increments the epoch before its own writes, so queued add-on writes behind it are rejected. Owner requests carry the expected epoch too, so two open UIs conflict instead of silently overwriting each other.

## Who may act

Mode transitions and manual handover or resume come from ingress (admin-only), the CLI, or integration services called by a Home Assistant administrator. Ingress and CLI requests reach the integration as add-on commands. An ingress request names the Home Assistant user from `X-Remote-User-Id`, a CLI request needs no user, and the integration trusts both claims from the authenticated add-on. On integration services, only an administrator who is not a system-generated user counts as the owner; the Supervisor user never does, even in the admin group. Calls without a user (automations, scripts) and non-admin calls are refused for owner actions in v1; they may still write device entities where the rules below allow. The operating mode and manual session are read-only sensors, never `select` or `switch` entities, so dashboards and Assist cannot change them. The integration's own Home Assistant UI can always reach → Observe and manual handover without the add-on; entering Optimise needs the add-on.

Every device-entity write is read back and logged with its caller context, and refused during a transition. A charge current is clamped to the device, bank and site limits. A discharge current is capped only by that inverter's own limit and 62.5 A, and a time edit is checked only for a valid slot, so a manual discharge can exceed the bank or export limit. That is deliberate (owner, 2026-12-22): manual discharge relies on the hardware's own limits and protections. Manual charging keeps ha-spark's limits and the supply guard, because the inverter doesn't know the main fuse. In Observe any Home Assistant caller, including an automation, may write the charge current, the charge schedule and the power switch; in Protect, the charge current and schedule only. Discharge current and times always need a manual session. In Optimise or fallback, ha-spark-owned controls are refused until the owner takes manual control. In a manual session everything except kept-protection controls is open, to automations as well as the owner. A refusal is a clear service error naming the current owner and how to take control. During a cell stop a charge current edit writes 0 A, a new charge window needs a verified 0 A, and the power switch can't be turned `On` in Observe; a manual session started with protection off has none of these limits ([ADR-0019](0019-cell-safety-check.md)).

Device write entities are `entity_category: config`, so none is exposed to Assist by default. If the owner deliberately exposes one, Home Assistant's own conversation agent writes as any Home Assistant caller would, under the same rules. "The LLM never controls hardware" binds ha-spark's own LLM, which can never reach add-on commands. ([#323](https://github.com/Kylevdm/ha-spark/issues/323#issuecomment-6194844529))

### Owner services and clock sync

The mode services only de-escalate: `ha_spark.set_observe`, `ha_spark.start_manual_control` (`duration`: `one_hour`, `until_tomorrow` or `until_resumed`; `keep_protection`, default true; `override_soc_trust`, default false, which needs `keep_protection: false`, see ADR-0014) and `ha_spark.resume_control`, which ends the session through the same path as expiry. There is no service into Protect or Optimise; escalation goes through ingress or the CLI, where readiness is shown and activation is confirmed. One owner service does grant authority: `ha_spark.set_export_during_events` turns on standing export supervision ([ADR-0013](0013-durable-opt-in-is-owner-export-supervision.md)). The services take no expected epoch, because a Home Assistant caller cannot know it; they act on the current state. Refusals raise `ServiceValidationError` with translated reasons (`not_owner`, `authority_unknown`, `transition_in_progress`, `no_manual_session`, `not_in_active_mode`, `soc_override_needs_handover`). Each accepted mode call writes a logbook entry and a log line with the Home Assistant user id, the requested mode and the epoch; the export opt-in logs the user id and on or off. Neither logs a name or token.

Inverter clock sync is integration I/O. The integration syncs automatically at a household-zone clock change in Protect and Optimise, including fallback, with no setting; it never syncs in Observe or a manual session. Clock drift raises a repair whose admin-only fix flow offers a sync in any mode. The CLI's `sync-clock` is an add-on command. Like the fix flow, that command may sync in any mode, Observe and a manual session included, because it is an explicit owner request and never depends on SoC; it is still refused with unknown authority, a stale epoch or a transition in progress (#583).

## Fallback

The SoC-integrity fallback and the add-on-unavailable fallback are one fallback charging schedule with two causes: add-on liveness lost, and sustained SoC-integrity failure detected by the integration's own SoC monitor. It applies only in Optimise, never in a manual session. Fallback active records the set of causes, and every cause must clear.

The fixed, owner-configured fallback schedule does not derive from SoC, so it is allowed with an untrusted SoC; the BMS still ends charging at full. [ADR-0007](0007-protection-evidence-and-outage-boundary.md) lists what an invalid SoC blocks and every other exception.

At save, the integration's whole-document options validation rejects a fallback schedule whose per-inverter current exceeds that inverter's limit, whose sum exceeds a bank limit, whose site AC total exceeds the supply current limit, whose window is invalid on the household clock, which enables export, or which uses a control without read-back. A limits edit that would invalidate the saved fallback is rejected too. Fallback plus the largest major load above the supply limit is a warning only, because the supply guard runs live during fallback. Before each apply the schedule is re-checked against current limits; an inverter clock that disagrees with the household clock raises a repair but does not stop the apply, since charging at the wrong time beats not charging.

To leave fallback, add-on liveness needs five minutes of continuous counted heartbeats, in the same session or a new one. SoC integrity needs `soc_recovery_minutes` (default 10) of passing inverter reads, each newer than the last; a missed minute or a read that isn't newer restarts the wait. Mapped battery packs count differently ([ADR-0018](0018-pack-telemetry-as-a-soc-source.md)). Once every cause has cleared, the add-on plans from current inputs in the same epoch. Fallback ends, with a new epoch, only when that plan's charge writes verify. If one fails, the integration re-applies and verifies the fallback schedule, stays in fallback, and retries after five minutes.

## Restart, unknown authority, and removal

On startup the integration loads the authority store, connects the bus and reads device state, reads EV, dispatch and direction evidence with freshness, reconciles holds per ADR-0007, and treats any deadline that expired while Home Assistant was down as expiring now under current conditions. It then allows a two-minute startup grace for the add-on session, because Home Assistant boots the add-on in parallel; during the grace neither the plan nor fallback writes, but holds, the supply guard, cleanup and permitted device-entity edits do. A new add-on session increments the epoch, so the add-on must plan afresh before writing. A missing or corrupt store enters *authority unknown*: no writes of any kind, including releases, a Home Assistant repair, and no change until the owner confirms a mode. It never quietly becomes Observe. The device entities stay present and keep reading; every write raises `authority_unknown` pointing at the repair. The only mode the owner can confirm, from the repair or from ingress or the CLI, is Observe, and confirming it writes nothing, because the prior state is unknown.

**Version skew.** An add-on whose `api_version` the integration does not support is treated as unavailable: its session is not accepted, so the loss rules apply (fallback in Optimise, a warning in Protect), and a repair names the mismatch. Device-entity writes follow the normal mode rules, so the owner keeps manual control. This replaces #252's recommendation to make entities read-only on skew.

**Notifications.** There are two notify targets: the integration's, in its config-entry options, and the add-on's `notify_service` for its own notices. Repairs carry conditions that need owner action and last until fixed: authority unknown, version skew, gateway caching, clock drift, re-probe gaps and an export window not cleared. The notify target carries time-sensitive events: fallback entered and cleared, a fallback apply that does not verify, a move to Observe that skipped the fallback schedule, a manual session that ended in Protect instead of Optimise, and a hold that cannot be applied. Each is sent once; a fallback apply or a hold that keeps failing is sent once more after 30 minutes. The removal handover result is a persistent notification, and so is any phone notice when no target is set.

**Disabling** the integration's config entry while in Protect or Optimise makes one attempt at the → Observe steps above. It releases a hold only on fresh evidence that the car, or the dispatch, has finished (ADR-0007); otherwise the hold stays, because disabling is not evidence that the EV stopped.

**Removing** it writes nothing to the inverter. Home Assistant closes the connections first, so whatever is set stays: an armed export window or Slot 2 charge window repeats daily, and the switch stays `Off` under a hold or `On` during a dispatch handover ([ADR-0015](0015-dispatch-hold-handover.md)). Choose Observe before removing it.

In both cases an incomplete handover is reported in a persistent notification, never as a clean one.
