# Configuration ownership and agent edits

**Superseded in part, 2026-12-03 (0.47.0, #635):** The shared `agent_api_token`,
`/data/agent_token` and the `agent_exposure` ladder are retired in favour of
per-client API credentials at the `read` level.

**State (2026-12-22, 0.51.2): implemented in part.** The settings document, secrets
file, owner editing, integration options and per-client credentials are built.
Agent proposals and their approval are not
([#640](https://github.com/Kylevdm/ha-spark/issues/640), Post-1.0), and nor is ingress
onboarding ([#385](https://github.com/Kylevdm/ha-spark/issues/385)). Three points
differ from the text below:

- **Freshness limits are the owner's to set.** Each protection source has its own
  maximum age, up to 24 hours. The default is 300 seconds for entity sources and 45
  minutes for the add-on's Octopus dispatch fetch
  ([#419](https://github.com/Kylevdm/ha-spark/issues/419),
  [#679](https://github.com/Kylevdm/ha-spark/issues/679)). The integration's 45-minute
  limit on the add-on's dispatch windows is fixed
  ([ADR-0016](0016-corroborated-addon-dispatch-windows.md)).
- **Protect needs no fallback schedule.** Only Optimise does
  ([ADR-0008](0008-operating-mode-and-authority-lifecycle.md)).
- **Integration-owned fields are edited only in the integration's options in Home
  Assistant.** Ingress points there; it has no command to change them.

Status: accepted (2026-10-10), confirmed by the owner in [Config store: what leaves the Supervisor options, where it lives, and who edits it](https://github.com/Kylevdm/ha-spark/issues/253). Amended on 2026-10-12 by [#278](https://github.com/Kylevdm/ha-spark/issues/278) (approval on ingress, owner = any HA admin), and on 2026-10-15 by [#325](https://github.com/Kylevdm/ha-spark/issues/325) (protection evidence entities are integration-owned) and by [#314](https://github.com/Kylevdm/ha-spark/issues/314) (API clients with their own credentials). Implemented in part, see the state note above.

The companion integration must execute protection and fallback while the add-on is unavailable. It therefore owns its device connections, validated device, bank, and site limits, fixed fallback charging schedule, and durable manual-control state. The add-on owns planning, tariff, UI, and agent settings. The ingress UI is the primary editor for both, but each field has one authoritative owner. This differs from a [Zigbee2MQTT-style add-on-owned device bridge](https://www.zigbee2mqtt.io/guide/usage/integrations/home_assistant.html) because the agreed fallback requirement survives an add-on outage.

## Phase 3 amendment (#456, 2026-10-22)

The UI-owned config store ships before the companion integration. This amendment
supersedes the conflicting cutover, secret-editor and agent-edit statements below
for phase 3; the eventual ownership table remains the v1 destination.

- **Cutover amends “no importer”.** On first start only, seed the settings document
  and secrets file from legacy `options.json`, or from the Supervisor's stored
  options when the file no longer has legacy settings. A persistent initialisation
  marker prevents later reseeding. Owners can also use `ha-spark config import FILE`
  with saved legacy JSON/YAML or a secret-free export. Invalid or lost configuration
  enters bootstrap-only configuration repair, where only a valid import with the
  current repair token ends repair. Repair performs no hardware writes, holds,
  fallback or transitions and never changes authority.
- **CLI secret entry is an owner channel.** Alongside ingress secret controls,
  `ha-spark config set-secret KEY` accepts a no-echo prompt or stdin, never a value
  on argv; `--clear` explicitly unsets it. Ordinary CLI `config set` refuses secret
  fields. All CLI writes use the daemon socket and the single settings service.
- **Activation.** Device/driver addressing changes require restart, including
  `inverter`, explicit `devices`, `solis_control_hub`, `solis_modbus_slave` and
  `alphaess_serial`; fenced entity-ID remaps remain live. Listener, agent-token
  and other startup-bound client changes also require restart. A candidate with
  any restart-field difference is committed as `pending_restart` as a whole;
  no live subset runs ahead of it. Later saves remain pending while those
  differences remain. Saves never change the operating mode or authority.
- **Interim ownership.** Integration-owned fields stay in the add-on store with
  `integration` metadata until later phases move them. Only `log_level` remains
  in the Supervisor form; old options and runtime environment variables are not
  ongoing settings sources.
- **Agents wait for phase 14.** `set_config` and `POST /agent/config` refuse every
  call with `unavailable`; proposals and owner approval are not implemented in
  this release. Config routes exist only on ingress, never the published agent
  port or standalone listener. The existing `read_write`, `agent_api_token` and
  generated token fallback remain until phase 14; per-client credentials and
  the proposal ladder below are still future work.

## Stores and editors

| Data | Authority | Editors |
| --- | --- | --- |
| Device connection credentials and endpoints | Integration config entry data | HA config/reconfigure flow; ingress through a validated integration command |
| Device, bank, and site limits and owner-configured fallback schedule | Integration config entry options | HA options flow; ingress through the same validated integration command |
| Manual-control ownership and deadline | Integration durable runtime store | Integration authority commands only; not generic config |
| Protection evidence sources: EV, Octopus dispatch, and battery-direction entity ids (**#325**) | Integration config entry options | Ingress *EV & evidence* section and onboarding step through the validated integration command; the add-on reads them over the authenticated channel. Freshness limits are fixed per source adapter, not config |
| Planning, tariffs, UI, and agent settings | Versioned `/data/ha_spark_config.json` | Ingress, CLI, and approved agent changes through one validation/mutation service |
| Add-on credentials | Separate `/data/ha_spark_secrets.json`, mode `0600` | Owner-facing ingress secret controls only |
| Add-on startup diagnostics | Supervisor `log_level` option | Supervisor UI |

The integration never depends on a copied add-on configuration to run protection or fallback. When the add-on returns, it reads the integration's current revision; it does not overwrite HA-side edits made during the outage. The integration's connection data and options follow Home Assistant's [config-entry separation](https://developers.home-assistant.io/docs/core/integration-quality-scale/rules/config-flow/). Runtime deadlines are durable integration state rather than options.

The add-on settings file has a schema version and is validated as a whole with Pydantic before a write. Integration config edits use equivalent whole-document validation. Add-on writes use a lock and atomic replacement so an invalid or interrupted update leaves the last valid document active. Production settings do not take precedence from environment variables or the old Supervisor options; injected HA credentials and local-development overrides are separate bootstrap paths. The existing SQLite database remains for history, not settings. Secrets never appear in config GET responses, logs, errors, plan output, agent tool output, or config exports: readers receive set/unset status, and a masked value submitted back means unchanged. Secret rotation uses the same validated write path and protected file permissions. Integration secrets stay in its HA config entry and are never mirrored into the add-on.

`config.yaml` retains only the `log_level` option and its schema. Its fixed ingress and published-port metadata remains packaging configuration; the published agent port is still enabled in Supervisor Network settings. Every former `_OPTION_KEYS` field is classified by owner and moved to the appropriate store or retired. `_OPTION_KEYS` no longer defines the Supervisor schema. Replace the exact-parity test with checks that only bootstrap keys remain there, each runtime field has one owner, and secret and reload metadata are complete. The old `options.json` is not a write target or a runtime source after cutover. The one existing household cuts over through fresh-install onboarding; no importer or general migration framework is required.

## Activation and failure behavior

Ingress and HA flows call the same integration-side validation/update command for integration-owned fields. Ingress, CLI, and the agent path call the same add-on validation/mutation service for add-on-owned fields. A writer supplies the expected revision; concurrent edits cannot silently overwrite each other. Unknown or retired keys fail with a field error rather than being ignored. A failed validation, persistence, or integration command leaves the previous active configuration in force and reports the failure without echoing secrets.

Onboarding validates both components, persists the integration's connection and fallback first, then the add-on's planning settings, and shows a partial-setup repair state if the second step fails. It remains in Observe until the owner explicitly enters Protect or Optimise. A validated fallback schedule and required device read-back capability are prerequisites for those modes. A config save never constitutes an operating-mode or authority transition; [Operating modes and authority: transitions, persistence, and recovery](https://github.com/Kylevdm/ha-spark/issues/266) owns that lifecycle.

Safe planning and tariff edits take effect without an add-on restart: replace the live validated snapshot, invalidate affected plans, and replan under the existing authority gates. Connection, listener, or hardware changes declare a restart/reconnection requirement and do not claim to be active until verified. Integration fallback changes remain locally durable and validated before use. No edit weakens SoC, capacity, authority, read-back, or failure-isolation gates.

## Product-agent permission

The owner manages an agent-edit allowlist in ingress settings. It defaults to empty and can allow individual fields or groups, including device and fallback settings if the owner chooses. Credentials, the allowlist and agent access controls, and operating-mode/authority transitions are never agent-editable. The agent cannot change its own permissions. Existing read-only tools and validated context-fact entry retain their separate exposure policy.

Agents **propose**; owners **approve on ingress**. A `set_config` call validates the change against the allowlist and creates a config proposal: an immutable server-side record holding the exact effective before/after diff, a digest, the base revision of the owning store, an expiry and its state. The tool result returns that server-written diff and its likely plan/control consequence, so the conversation shows the request, and a later `get_config_proposal` reports the outcome. The commit happens only when an owner approves that proposal on the ingress listener, identified by the Supervisor ingress proxy's `X-Remote-User-Id` and an HA admin check. **Approve = commit**: the server rechecks the digest, revision, allowlist and validation, and moves `pending → committed` under the same write lock. The agent never receives a redeemable approval token. ha-spark's own ingress chat may show the approve control inline, because that click is still an authenticated ingress request. Client-side confirmations (MCP tool or elicitation prompts, vendor approval dialogs) are UX only and never the gate, because no agent client delivers an approval the server can verify ([research](https://github.com/Kylevdm/ha-spark/issues/268#issuecomment-6111196558)). A free-form agent claim that the user said yes is insufficient. Approval routes do not exist on the published port, and without an ingress admin identity (standalone/dev) agent config edits are unavailable. `agent_exposure` alone does not confer approval. A proposal expires after a fixed 15 minutes, or immediately on add-on restart (proposals are kept in memory). Each agent principal has at most one pending proposal, and a new one supersedes the old. A still-pending retry gets one more input-required round, then a plain `approval_required` result. Every proposal and outcome is audited without secrets, including which owner approved. Direct hardware commands remain outside this config permission ([Agent run_plan and the device-write boundary](https://github.com/Kylevdm/ha-spark/issues/269)).

**Owner** means any HA administrator acting through ingress or the CLI, not one recorded user and not HA's `is_owner`. This matches who may change operating modes and start overrides; a narrower approver for config edits would make a config tweak harder to approve than entering Optimise. (Amended by [Agent config approval: who counts as the owner, and where the approval happens](https://github.com/Kylevdm/ha-spark/issues/278), 2026-10-12; this replaces the original requirement for a trusted approval inside the agent conversation, which no external client can provide.)

This amends the v1 map's former exclusion of all LLM-proposed or LLM-applied configuration changes. An owner-approved, allowlisted configuration edit is in scope; direct LLM device writes and LLM-controlled operating-mode transitions remain out of scope.

## API clients (amended by #314, 2026-10-15)

Other programs, whether AI agents or automations, reach ha-spark as **API clients** on the existing agent surface: the published port's `/agent/*` routes and `/mcp`, sharing one operation table and the `read` < `read_act` < `read_propose` ladder. There is no second app API and no Home Assistant service for app requests. The surface stays off by default and has no clients until an owner creates one.

- **Credentials.** An owner creates one named credential per client on ingress. It is shown once, stored only as a hash, carries its own ladder level (default `read`), and is revoked on its own. The shared `agent_api_token` option and `/data/agent_token` are retired without migration. These credentials are unrelated to the add-on's per-boot discovery token, and the integration never accepts them.
- **Operations.** `read`: plan, state, forecast, predictions, health, context, statistics. `read_act`: `add_context` and a replan request. `read_propose`: `set_config`, which creates a config proposal approved by an owner on ingress as above. Never, at any level: overrides, operating-mode or authority transitions, approving proposals, device writes, credentials, or any client's permissions.
- **Gating.** Each client is its own agent principal: one pending proposal, and replan requests at least 5 minutes apart (close requests still combine). Act and propose calls are audited under the client's name. The port backs off after failed authentication; there is no general request-rate limit.
- **The ingress chat assistant** is an in-process principal, not an API client: it holds no credential and never uses the published port, but uses the same operation table and ladder.

One surface was chosen over a separate app API so the permission table is written once (the drift #93 fixed), and per-client credentials are what make per-principal limits, proposals, audit and revocation real.
