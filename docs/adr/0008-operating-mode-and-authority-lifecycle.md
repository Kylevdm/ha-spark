# Operating-mode and authority lifecycle

Status: accepted (2026-10-12), confirmed by the owner in [Operating modes and authority: transitions, persistence, and recovery](https://github.com/Kylevdm/ha-spark/issues/266). Amended on 2026-10-13 by [Authenticate add-on commands across the HA service boundary](https://github.com/Kylevdm/ha-spark/issues/291) (add-on commands are fetched by the integration, not sent as services). Amended on 2026-10-15 by [Integration owner services, notifications, and behaviour on skew or unknown authority](https://github.com/Kylevdm/ha-spark/issues/324) (exit-only owner services, inverter clock sync, notification channels, version skew, and writes under unknown authority). Amended on 2026-10-24 by [Integration plan sensors, safeguard entities, and how state crosses the boundary](https://github.com/Kylevdm/ha-spark/issues/322) (the heartbeat carries the site snapshot and the plan summary). Implemented as of 0.51.2, except everything about overrides, which is not built ([ADR-0009](0009-planner-mediated-overrides.md)). Amended on 2026-12-22, see [two authority owners](#amendment-2026-12-22-two-authority-owners) and [other changes](#amendment-2026-12-22-other-changes). It completes the lifecycle left open by [ADR-0005](0005-integration-authority-and-operating-modes.md), amends ADR-0005 and [ADR-0007](0007-protection-evidence-and-outage-boundary.md) where noted, and uses the stores fixed by [ADR-0006](0006-configuration-ownership-and-agent-edits.md).

## Amendment (2026-12-22): two authority owners

This ADR was written for sites where the integration is the only writer. Since
0.31.0 ([#563](https://github.com/Kylevdm/ha-spark/issues/563)) each site has exactly one
**authority owner**, the add-on or the integration. The inverter transports in the
site topology decide which: all `native` means the integration, and any `legacy`
inverter, or none, means the add-on. A change of owner takes effect only after a
durable handshake, and nothing writes while it is pending.

On an **add-on-owned** site, read the rest of this ADR with these differences:

- The add-on's own durable store holds the mode, holds and epoch. The add-on writes
  the hardware and runs protection.
- There is no temporary manual control.
- While the add-on is stopped, no hold starts or is released. A switch already `Off`
  for a running hold stays `Off`.
- The supply guard writes only in Optimise.
- A move from Optimise to Observe stays pending until the fallback schedule is written
  and verified.
- An active mode needs exactly one inverter.

## Amendment (2026-12-22): other changes

- **Owner services.** `set_export_during_events` is not a de-escalation: it lets an
  admin turn on standing export supervision
  ([ADR-0013](0013-durable-opt-in-is-owner-export-supervision.md)). No service can
  still move the site to Protect or Optimise.
- **Protect writes charge current for the supply guard** on an integration-owned site.
  The guard cuts and restores it in Protect as well as in Optimise.
- **Removing the integration writes nothing to the inverter.** Home Assistant closes its
  connections first, so whatever is set stays. An armed export window or Slot 2 charge
  window repeats daily. The switch stays `Off` under a hold, or `On` during a dispatch
  handover ([ADR-0015](0015-dispatch-hold-handover.md)). From Protect or Optimise the
  attempt is recorded, and the owner is told if it is incomplete. Disabling the integration
  makes the handover attempt described below, once. Choose Observe before removing it.
- **Discharge edits need a manual session.** Home Assistant callers can't change
  discharge current or times in plain Observe or Protect.
- **There are two notify targets:** the integration's, and the add-on's
  `notify_service`.
- **Leaving fallback needs no new add-on session.** Five minutes of continuous counted
  heartbeats clear the add-on cause, in the same session or a new one.
- **Setup needs the add-on.** The config flow has no manual host, port and token entry
  ([ADR-0011](0011-integration-identity-is-a-generated-site-id.md)).
- **SoC.** [ADR-0014](0014-manual-soc-trust-override.md) is an exception to
  "invalid SoC blocks any write". The recovery time is the owner's setting,
  `soc_recovery_minutes`, and
  [ADR-0018](0018-pack-telemetry-as-a-soc-source.md) changes how it is
  counted when battery packs are mapped.

## Scope and source of truth

There is one operating mode for the whole site, and temporary manual control hands over the whole site's controls. Every device must be validated for the selected mode; one unvalidated device blocks that mode for the site. Per-bank modes and owner-declared unmanaged devices are out of scope for v1, because a bank shared between a controlled and an uncontrolled inverter puts the planner against flows it cannot command.

The integration's durable runtime store is the only source of truth for the operating mode, the manual session (deadline, return-to mode, protection kept or not), fallback active and its causes, any transition in progress, and the authority epoch. The add-on keeps no copy: it reads this state from the integration and requests every change through one integration authority command. A config save never changes it.

## Legacy gates are retired, not mapped

`proactive_mode` (`off`/`simulate`/`on`) and per-device `ControlAuthority` (`observe`/`ha_spark`/`supplier`) are retired. The household cuts over as a fresh install (ADR-0006), and in v1 the add-on has no write path of its own, so nothing is left to map. Every install starts in Observe; no legacy value, including `on` with `ha_spark`, carries into Protect or Optimise. Today's `off` and `simulate` become Observe, and `supplier` is dropped. The CLAUDE.md actuation invariant is reworded to these modes when this is implemented.

## Transitions

| From → To | Refused unless | Steps |
|---|---|---|
| Observe → Protect | every device has a validated hold, release, read-back and freshness contract (ADR-0007) | epoch +1; protection starts evaluating evidence; no charging writes |
| Observe or Protect → Optimise | the above, a validated fallback schedule, a live add-on session, and a trusted SoC | epoch +1; *activating* until the first fresh plan is fully applied and verified |
| Optimise → Protect | — | verified handover of charging controls: cancel automatic export, write the fallback schedule as the owner's starting schedule; protection continues |
| Protect or Optimise → Observe | — | the verified handover agreed in ADR-0005; from Protect it releases only protection-owned controls and never touches the owner's charging |
| Protect or Optimise → manual | — | hand over every control except protection-owned controls when protection is kept |
| Observe → manual | not offered | ha-spark owns nothing in Observe |

A refused transition writes nothing. A transition into an active mode keeps its grant when its first apply partly fails: the UI shows *activating* with the failing actions, failures stay isolated and retry on the normal cycle, and nothing rolls back automatically, because a rollback would be a transition the owner did not request. While a transition is in progress, only → Observe or a manual handover may supersede it; any other request is refused as *transition in progress*.

During a manual session, Protect ↔ Optimise changes only the return-to mode and keeps the deadline. → Observe ends the session at once, releasing kept protection through a verified release and leaving the owner's edits alone. Manual control may start while fallback is active; at expiry, the return to Optimise re-applies fallback if any cause remains.

**Amends ADR-0005.** Protect does not depend on the add-on, so losing the add-on in Protect is a warning only: protection continues and nothing new is written. The fallback charging schedule applies only when the current or return-to mode is Optimise. A manual session expiring into Protect returns directly to Protect, the integration resumes protection-owned controls, and the owner's charging edits stay. A validated fallback schedule is therefore required to enter Optimise, not Protect.

## Deadlines and the household clock

"One hour" is 3600 seconds of elapsed time. "Until tomorrow" is the next occurrence of a configurable household-clock time, default 07:00, shown with its date before the owner confirms (at 00:30 that is the same morning). It is resolved once, at handover, to a UTC instant: a nonexistent local time in a spring-forward gap moves to the first valid instant after the gap, and an ambiguous fall-back time takes the first occurrence. The stored instant is never re-resolved, so a later household-zone edit cannot move an agreed deadline. The integration enforces deadlines on Home Assistant's UTC clock, never the inverter clock.

## Liveness

The integration polls the add-on's direct API every 30 seconds with the bearer token from Supervisor discovery. A heartbeat counts only when it carries the add-on session the integration has accepted and a control-loop tick inside the two-minute window. It asserts that the add-on's control loop is running and can reach the integration, not that the plan is good; plan-quality failures use the explicit fallback causes below. Pull was chosen over a push service because every add-on reaches Home Assistant as the same Supervisor user, so a heartbeat service could be faked by any admin, automation, Assist, or other add-on.

### State across the boundary (amended by #322, 2026-10-24)

The heartbeat is a bearer-authenticated `POST` from the integration, every 30 seconds and immediately after any authority, hold or supply-guard change. Its request body is the versioned **site snapshot**: the operating mode, manual session, epoch, fallback causes, holds, supply-guard state, SoC with its trust, device capabilities and limits, major loads, evidence entity ids, the notify target and the Solcast forecast. Its response is the add-on's **plan summary** (the values behind the plan sensors and the override) plus a commands-pending flag. Both schemas are versioned under `api_version`.

The add-on learns integration-owned or integration-measured state only from the site snapshot, never by reading the integration's entities over REST. Every such value is still a Home Assistant entity for dashboards and automations; the rule binds only the add-on's own reads. Any caller with a Supervisor or long-lived token can overwrite an entity's state with `POST /api/states`. Actuation would stay safe regardless, because the integration re-checks epoch, mode, limits and its own SoC trust on every command, but a forged state could still mislead the planner (a skipped charge), show the owner a false mode, or deny control through a forged epoch. The snapshot is also typed and taken at one instant. The cost is a second representation of each value, built from the same internal state, and a schema that changes on both sides together; the add-on keeps the last received snapshot in its diagnostics so what it saw stays inspectable.

A snapshot older than 90 seconds makes the integration *unreachable* on the add-on side: ingress shows the mode as unknown and the planner may still compute for display. Nothing actuates either way, because commands are only ever fetched by the integration.

States of consumed integrations (Octopus rates and dispatch slots, load history) are still read over REST and can be forged the same way. v1 accepts this residual: the harm is economic, and limits, the supply guard and holds bound it. The integration does not relay them.

The add-on stops REST `set_state` entirely in the phase that adds the integration's plan sensors, with no period of publishing both, because a pushed state would overwrite the registered entity. The integration creates the plan sensors on the site device from the plan summary. They are `unavailable` without an accepted add-on session, including on version skew, except *last run*, which keeps its last value. SoC-derived plan sensors are also `unavailable` while SoC is untrusted. The override sensor is `unavailable` without a session too: the override is not in effect then, and the mode sensor says why. The planner does not plan with the supply guard's live allowance; the snapshot carries it only so the plan can name a guard-limited shortfall.

### Add-on commands (amended by #291, 2026-10-13)

An add-on command is never accepted as a Home Assistant service call. Every add-on reaches Home Assistant as the shared Supervisor user, so that caller context identifies the proxy, not ha-spark's add-on. Other add-ons that call Home Assistant through the proxy (likely including automation add-ons such as Node-RED) and scripts they start carry the same context ([research](https://github.com/Kylevdm/ha-spark/issues/290#issuecomment-6125975356)). A secret in the service data would not help either, because Home Assistant publishes every call's `service_data` on its event bus. v1 defends add-on authority against other add-ons; this replaces the original "Supervisor user plus session and epoch" acceptance and its "other add-ons are trusted" stance.

- **Delivery.** The integration fetches commands from the add-on's direct API, on the same bearer-authenticated channel as the heartbeat, and posts each command's result back on it. To avoid waiting for the next poll, the add-on calls a data-free `commands pending` service that anyone may call; it only prompts a fetch. Fetches are coalesced (one in flight, one queued), so a faked nudge costs at most an extra fetch. Every heartbeat poll also collects pending commands.
- **Endpoint trust.** The integration accepts a Supervisor discovery only when its add-on slug is ha-spark's (exact, or with the repository prefix), and connects only to that discovery's host and port. Without Supervisor, an administrator enters host, port and token in the config flow, and that entry is the trust. Supervisor's internal DNS is trusted; the add-on does not prove itself with a second credential.
- **Credential.** The add-on generates a random 256-bit bearer token at every boot, keeps it in memory only (never `/data` or the options), and posts it to discovery with its new session id. Supervisor replays stored discoveries to Core at startup, so a Home Assistant restart keeps the current token and session; an add-on restart rotates both, and the new session increments the epoch. The integration keeps the token in its config entry, compares it in constant time, and redacts it from logs and diagnostics. Stopping or removing the add-on withdraws the discovery; liveness is then lost (fallback in Optimise). Restarting the add-on is the owner's rotation.
- **Freshness.** Each command carries the session id, the authority epoch, and a sequence number that increases within the session. The integration rejects an unknown session (*stale session*), an epoch mismatch (*stale authority*), and a sequence at or below the last one it applied (*replayed*). Results name the sequence.
- **The add-on's port.** One port serves two auth regimes: ingress routes accept only the ingress proxy's address and require `X-Remote-User-Id` for mutations; integration routes (heartbeat, command fetch, results) require the bearer token and are not reachable through ingress. Everything else is refused, replacing today's unauthenticated `0.0.0.0` bind.
- **Transport.** Add-on authority no longer depends on the Home Assistant caller context, so the Supervisor's Unix-socket path and its older TCP fallback need no separate proof.

Requests from API clients ([ADR-0006](0006-configuration-ownership-and-agent-edits.md), amended by [#314](https://github.com/Kylevdm/ha-spark/issues/314)) are never add-on commands. A client asks the add-on, the add-on decides under its own gates, and only the add-on's own fetched commands reach the integration.

## Stale and racing commands

The authority epoch is a durable counter incremented on every mode change, manual start or end, fallback entry or exit, and new add-on session. Each add-on command carries the epoch it was planned under; a mismatch is rejected as *stale authority* and the add-on replans. Writes are serialised on one queue per bus. A transition waits for an in-flight bus write to finish, never aborting mid-write, then increments the epoch before its own writes, so queued add-on writes behind it are rejected. Owner requests carry the expected epoch too, so two open UIs conflict instead of silently overwriting each other.

## Who may act

Mode transitions and manual handover or resume come from ingress (admin-only), the CLI, or integration services called by a Home Assistant administrator. Ingress and CLI requests reach the integration as add-on commands naming the Home Assistant user from `X-Remote-User-Id`, and the integration trusts that claim from the authenticated add-on. On integration services, only an administrator who is not a system-generated user counts as the owner: the Supervisor user, and any other system user, never counts as the owner or as the add-on, even when it is in the admin group. Calls without a user (automations, scripts) and non-admin calls are refused for owner actions in v1; they may still write device entities where the rules below allow. If [Agent config approval: who counts as the owner, and where the approval happens](https://github.com/Kylevdm/ha-spark/issues/278) narrows "owner" below any administrator, transitions follow it. The operating mode and manual session are read-only sensors, never `select` or `switch` entities, so dashboards and Assist cannot change them. The integration's own Home Assistant UI can always reach → Observe and manual handover without the add-on; entering Optimise needs the add-on.

Every device-entity write is validated against device, bank and site limits, read back, and logged with its caller context. In Observe any Home Assistant caller, including an automation, may write. In Protect the same applies except protection-owned controls. In Optimise or fallback, ha-spark-owned controls are refused until the owner takes manual control. In a manual session everything except kept-protection controls is open. A refusal is a clear service error naming the current owner and how to take control.

Device write entities are `entity_category: config`, so none is exposed to Assist by default. If the owner deliberately exposes one, Home Assistant's own conversation agent writes as any Home Assistant caller would, under the same rules. "The LLM never controls hardware" binds ha-spark's own LLM, which can never reach add-on commands. This rule came from [#323](https://github.com/Kylevdm/ha-spark/issues/323#issuecomment-6194844529); the settled mode text did not already cover it.

### Owner services and clock sync (amended by #324, 2026-10-15)

The integration's owner services only de-escalate: `ha_spark.set_observe`, `ha_spark.start_manual_control` (`duration`: `one_hour`, `until_tomorrow` or `until_resumed`; `keep_protection`, default true; `override_soc_trust`, default false, which needs `keep_protection: false`, see ADR-0014) and `ha_spark.resume_control`, which ends the session through the same path as expiry. There is no service into Protect or Optimise; escalation goes through ingress or the CLI, where readiness is shown and activation is confirmed. The services take no expected epoch, because a Home Assistant caller cannot know it; they act on the current state. Refusals raise `ServiceValidationError` with translated reasons (`not_owner`, `authority_unknown`, `transition_in_progress`, `no_manual_session`, `not_in_active_mode`, `soc_override_needs_handover`). Each accepted call writes a logbook entry and a log line with the Home Assistant user id, the mode change and the new epoch, never a name or token.

Inverter clock sync is integration I/O. The integration syncs automatically at a household-zone clock change in Protect and Optimise, including fallback, with no setting; it never syncs in Observe or a manual session. Clock drift raises a repair whose admin-only fix flow offers a sync in any mode. There is no clock `button` entity. The CLI and ingress `sync-clock` become an add-on command. Like the fix flow, that command may sync in any mode, Observe and a manual session included, because it is an explicit owner request and never depends on SoC; it is still refused with unknown authority, a stale epoch or a transition in progress (#583, confirmed in the #591 batch review).

## Fallback

The SoC-integrity fallback and the add-on-unavailable fallback are one fallback charging schedule with two causes: add-on liveness lost, and sustained SoC-integrity failure reported by whichever side detects it. It applies only in Optimise. Fallback active records the set of causes, and every cause must clear.

**Amends ADR-0007.** Invalid SoC blocks any write whose value derives from SoC: plan targets, export, and SoC-dependent holds. The fixed, owner-configured fallback schedule does not derive from SoC, so it remains allowed with an untrusted SoC; the BMS still ends charging at full.

At save, the integration's whole-document options validation rejects a fallback schedule whose per-inverter current exceeds that inverter's limit, whose sum exceeds a bank limit, whose site AC total exceeds the supply current limit, whose window is invalid on the household clock, which enables export, or which uses a control without read-back. A limits edit that would invalidate the saved fallback is rejected too. Fallback plus the largest major load above the supply limit is a warning only, because the supply guard runs live during fallback. Before each apply the schedule is re-checked against current limits; an inverter clock that disagrees with the household clock raises a repair but does not stop the apply, since charging at the wrong time beats not charging.

To leave fallback, add-on liveness needs a new session with five minutes of continuous fresh heartbeats, and SoC integrity needs the existing ten minutes of continuously passing observations with an advancing report time. The add-on then receives the new epoch, plans from current inputs, and sends its commands; fallback clears only when every action verifies. On partial failure the integration re-applies and verifies the fallback schedule, stays in fallback, and retries after five minutes.

## Restart, unknown authority, and removal

On startup the integration loads the authority store, connects the bus and reads device state, reads EV, dispatch and direction evidence with freshness, reconciles holds per ADR-0007, and treats any deadline that expired while Home Assistant was down as expiring now under current conditions. It then allows a two-minute startup grace for the add-on session, because Home Assistant boots the add-on in parallel; during the grace only protection writes. A new add-on session increments the epoch, so the add-on must plan afresh before writing. A missing or corrupt store enters *authority unknown*: no writes of any kind, including releases, a Home Assistant repair, and no change until the owner confirms a mode. It never quietly becomes Observe. **Amended by #324:** under authority unknown the device entities stay present and keep reading; every write raises `authority_unknown` pointing at the repair. The only mode the owner can confirm, from the repair or from ingress or the CLI, is Observe, and confirming it writes nothing, because the prior state is unknown. The owner escalates from Observe as usual.

**Version skew (amended by #324).** An add-on whose `api_version` the integration does not support is treated as unavailable: its session is not accepted, so the loss rules apply (fallback in Optimise, a warning in Protect), and a repair names the mismatch. Device-entity writes follow the normal mode rules, so the owner keeps manual control. This replaces #252's recommendation to make entities read-only on skew.

**Notifications (amended by #324).** The integration owns the one notify target, in its config-entry options, edited from Settings; the add-on reads it for override and digest notices. Repairs carry conditions that need owner action and last until fixed: authority unknown, version skew, gateway caching, clock drift and re-probe gaps. The notify target carries time-sensitive events: fallback entered and cleared, a fallback apply that does not verify, and a hold that cannot be applied, each sent once, with a persisting failure sent once after 30 minutes. The removal handover result is a persistent notification, and so is any phone notice when no target is set.

Removing or disabling the integration's config entry while in Protect or Optimise makes one attempt at the → Observe handover: cancel automatic export first, then restore the fallback schedule. It releases holds only when fresh evidence shows the car is not charging; otherwise the hold stays and the removal notice says so, because removal is not evidence that the EV stopped. Any failed step is reported in a persistent notification, never as a clean handover.
