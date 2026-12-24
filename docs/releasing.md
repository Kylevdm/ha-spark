# Releasing

The add-on build fails unless two things agree. The add-on Dockerfile installs
`git+…@v${BUILD_VERSION}`, where `BUILD_VERSION` is the `version` in
`ha_spark_addon/config.yaml`. A release needs both:

1. `version` bumped in `config.yaml` **on `master`**. The store advertises the
   default branch's version, and a tag alone won't show users an update.
2. A matching annotated `vX.Y.Z` git **tag pushed**. Without it the build fails
   with `pathspec 'vX.Y.Z' did not match`.

The add-on and the companion integration release in lockstep: the bump commit
sets the same version in `ha_spark_addon/config.yaml`,
`custom_components/ha_spark/manifest.json`, `pyproject.toml` and
`ha_spark/__init__.py` (`__version__`). `tests/test_packaging.py` fails if they
differ. The pinned copies in `tests/test_packaging.py`, `tests_ha/test_versions.py`
and the contract fixtures' `release_version` move with them.

The order is:

1. Run `scripts/bump-version.sh X.Y.Z`. It bumps every copy, refuses if any
   file still holds the old version, and runs the packaging test. Fold the
   changelog fragments (below), run the full quality gates, then commit the
   bump and the folded changelog together.
2. Tag it `vX.Y.Z`.
3. Push the branch and the tag.
4. Merge to `master`. The CI job `release-tag` (`scripts/check-release-tag.sh`)
   fails a PR that changes the `config.yaml` `version` until `vX.Y.Z` is pushed
   at a commit in the PR whose `config.yaml` has that version. Re-run it once the
   tag is pushed. PRs that leave the version alone pass it.
5. Publish the GitHub Release for `vX.Y.Z` (a pre-release for release
   candidates). HACS reads Releases, not tags, and publishing last keeps HACS
   from offering an integration before its add-on is in the store.

`config.yaml` holds only `log_level`: new settings are `Settings` fields
annotated with `_metadata(...)`, never `_OPTION_KEYS` (the frozen 0.24 legacy
seed list). A user-visible change adds a changelog fragment and updates
`DOCS.md`; the version bumps only in the release commit.

## Changelog fragments

PRs never edit `ha_spark_addon/CHANGELOG.md`; parallel PRs would all insert at
the same line and conflict. Instead, each user-visible change adds
`ha_spark_addon/changelog.d/<issue>.md` (use a short slug when there is no
issue). It holds the final Markdown bullet(s), written as they will appear in
the changelog.

To fold them at release, in the version-bump commit:

1. Add `## X.Y.Z` directly under `# Changelog`.
2. Under it, paste the contents of every `changelog.d/*.md` in ascending issue
   order, adding any release-wide notes (such as upgrade order) at the end.
3. Delete the folded fragment files, keeping `changelog.d/.gitkeep`.

## Add-on base image

Supervisor 2026.04.0+ ignores `build.yaml` and `BUILD_FROM`, so set the base
with `FROM` in the Dockerfile. The `[habits]` ML extra (scikit-learn, numpy)
has no musllinux wheel, so the base is glibc (`python:3.13-slim-bookworm`).
There is no s6 or bashio, so `run.sh` is plain shell and `config.yaml` sets
`init: true`.

## v1.0.0 release gate

The v1 programme is now [#247](https://github.com/Kylevdm/ha-spark/issues/247):
an ingress app, companion HACS integration and UI-owned configuration for new
households. Compatible #94 requirements remain below. See the individual
[carry-over dispositions](https://github.com/Kylevdm/ha-spark/blob/25d9c8dbb4be2fe3b56ef57edb4e44f456260315/docs/258-v1-gate-carryover.md). The owner dropped the
phone digest from the gate on 2026-12-03.

The pre-1.0 line continues `0.x`; the misused `v1.0.0-rc1`–`rc4` tags were
deleted on 2026-10-18, so those names are free for the real release
candidates. No unchecked item is claimed as validated.

The release sequence decided on 2026-12-03 replaces #366 for unshipped work.
On 2026-12-10 the owner moved Chat after 1.0 (to 1.1.0) and put actuation
hardening, pack telemetry and the balancing charge before rc1.
The MCP SDK v2 maintenance release (#642) is not an rc1 prerequisite.

| Release | Scope |
|---|---|
| `0.46.5` (shipped 2026-12-03) | `/openapi.json` authentication fix (#830) |
| `0.47.0` (shipped 2026-12-03) | Read-only API: per-client tokens, snapshot reads and Tailscale transport docs (#635) |
| `0.48.0` (shipped 2026-12-07) | UI information: what it is doing, why and what it saved (#833) |
| `0.49.0` (shipped 2026-12-11) | Settings and manual control (#880) |
| `0.50.0` (shipped 2026-12-13) | Actuation hardening: fixes to holds, the supply guard, native export and native writes |
| `0.51.0` (shipped 2026-12-14) | Pack telemetry from bms-flux (#779) |
| `0.52.0` (shipped 2026-12-23) | Weekly balancing charge (#905) and the cell safety check (#959) |
| Unnumbered, merged | Redesign of the ingress app (#1078) |
| Unnumbered | Overnight charge from the window start (#1006) and the dispatch hold gap (#1029) |
| Unnumbered, several releases | Removal of the add-on-owned control path (#1043) |

Work gets its version number when it ships, not when it is planned: the next
release takes the next free number.

Chat (Ollama and offline, default `read`, gated replan requests, #621) ships
in `1.1.0`, after `1.0.0`.

- **`1.0.0-rc1`** (tag `v1.0.0-rc1`): every release in the table shipped;
  ruff, mypy strict and pytest green; reference household cut over (completed
  2026-11-17); and a **24 h supervised Protect run on the native site**
  after Observe. Feature-complete; no new features after rc1.
- **`1.0.0-rcN`**: fixes found while confirming the items below on hardware.
- **`1.0.0`**: the owner confirms the applicable gate items; 1.0.x items are excluded.

Before tagging `v1.0.0`, record the evidence separately:

- **Automated and authentication evidence:** ruff, mypy strict and pytest
  green; record the passing authentication and route-isolation checks.
- **Hardware or live-supplier evidence:** the owner confirms the applicable
  checks on real hardware or with live suppliers, including the #705 checks
  below where applicable.
- **Release mechanics:** record the version, tag, release, handshake and clean
  Supervisor build checks under Release mechanics.

### Safety (automatic control; must never regress)

These gates cover automatic control and its UI/CLI actions under the site's
authority owner. On an add-on-owned site only the daemon actuates, through the
site operating mode and write-time gate. On an integration-owned site (phase 8)
the add-on writes no hardware; the integration's authority store and its one
charge-write path hold the same gates, and temporary manual control is
available there. No bypass is granted either way.

- [ ] Observe (the new-install and legacy-upgrade default) computes a plan, logs `[SIMULATE]`
      action lines, and makes **zero** hardware-actuating calls, including on shutdown,
      with one exception: on an integration-owned site an explicit owner clock sync
      (the `sync_clock` command or the clock-drift repair's fix flow) may write in
      Observe or a manual session, but never with unknown authority, a stale epoch
      or a transition in progress.
- [ ] Protect writes only the hold and its release, read-back verified, plus
      clock sync when authorised and enabled. On an integration-owned site it
      also permits supply-guard cuts and restores and the fallback schedule
      written as the owner's starting schedule when leaving Optimise. It never
      writes the owner's charging schedule except for that transition.
- [ ] A real plan write happens **only** in Optimise, is verified by read-back,
      and a failed action is isolated.
- [ ] AlphaESS sites cannot leave Observe (no validated hold surface, #196;
      1.0.x #374). 1.0 is claimed for **single-inverter sites only**:
      one inverter, one battery bank, one grid connection. Add-on-owned sites
      need exactly one inverter to leave Observe. Native multi-inverter sites
      are untested. Multi-bank or multi-connection topologies are refused
      (`unsupported_planning_topology`) and authorise no writes.
- [ ] Authority unknown or a failed authority save permits no hardware writes,
      releases included. Settings and agent requests never change the operating mode.
- [ ] Invalid SoC blocks every SoC-derived write (except, in a manual session
      started with protection off and `override_soc_trust`, the owner's own charge
      edits and guard restores up to the owner's edited current on that inverter,
      ADR-0014). The fixed, configured Solis fallback charging schedule remains
      guarded, read-back verified, charge-only and Optimise-only under #112/#119.
      On a native site it starts on `soc_integrity` or `addon_liveness` and uses
      the owner's per-inverter currents from the integration options. Neither
      fallback has a default current, and AlphaESS never receives either.
- [ ] No secret (`SUPERVISOR_TOKEN`, `HA_TOKEN`, supplier API keys, Axle API
      key) appears in logs, plan output, or the agent surface.

### Foundation

- [ ] UI-owned configuration and bootstrap-only Supervisor options follow
      #253. Validate the reference-household cutover and supported config;
      general legacy flat-config migration is not required.
- [ ] A misconfigured `tariff_provider` is rejected **at startup**, naming the
      bad field.
- [ ] The `fixed`, `dynamic`, and `octopus_intelligent` providers read live
      prices; a runtime price-read failure falls back to `fixed` and still
      produces a plan.
- [ ] Native Solis verifies firmware, gateway caching and register semantics
      (#249/#259).
      The integration is the sole Modbus client; #248 owns its service contract.
- [ ] Agent surface: the published port is read-only. It serves only read
      operations and the schema; every request without a valid client token
      gets 401 (#830, #637). A read token reaches no `/api/*` UI route, owner
      route or `/integration/*`. A read serves the daemon's last plan snapshot,
      changes no fact, config, authority, credential or planning evidence, and
      submits no replan. `get_state` reports the confirmed authority's mode.
      The LLM cannot reach `call_service`. `/agent/*` and `/mcp` are not
      served on the ingress or standalone listeners (#635). UI mutations use
      ingress and the same functions and gates as CLI actions. The separate discovery/API channel
      (#252) stays authenticated and version-checked; no unauthenticated port
      access is allowed.

### MVP

- [ ] Derived base load repairs the battery-polluted history, and forecast
      error materially improves on the clean series (see
      `tests/test_load_gate.py`).
- [ ] Half-hourly replanning absorbs a same-day event or plug-in with no new
      trigger logic; unchanged setpoints produce zero writes.
- [ ] Reservations trace every plan line to a one-sentence reason.
- [ ] **Axle event delivery proven end to end on the real Solis:** a real (or
      replayed) event leads to held energy, then to a commanded export within
      the inverter's export and discharge limits, and the house is not left
      short before the next cheap slot. Malformed or absent Axle payloads fall
      back to the base schedule.
- [ ] V2L planning was retired in 0.43.1 (#776). Neither planning nor the
      V2L-needed notice assumes energy from the car or commands a refill. With
      notifications configured, trusted SoC and usable limits, a notice is sent
      at most once per stage per day: in the 3 h before the charge window when
      the battery is forecast more than 1 kWh short after it, and in the 2 h
      after the window when it is forecast more than 1 kWh short before the next
      one. Actuation is 1.0.x (below).
- [ ] The readiness signal evaluates Observe history against the measured bar
      and never changes the operating mode or hardware behaviour.

### New programme validation

- [ ] Install and discovery (integration config flow), ownership handshake,
      validated topology and limits, and evidence entities (options flow) are
      confirmed on the reference site, and the site starts in Observe. The
      ingress stepper and #257's multi-device onboarding criteria are 1.0.x (#385).
- [ ] In the supported single-inverter topology, planner and drivers share
      #241's per-inverter and site limits and missing-reading behavior. The
      full spec defines concrete headroom allowances and near-limit criteria.
      Per-bank planning and shared-bank allocation are 1.0.x (#593).
- [ ] The ingress app, integration and UI-owned config satisfy the completed
      #247 specification, including entity/history cutover. UI/CLI parity
      follows #364's named list and exemptions for the 0.48–0.50 slices, not
      every CLI command. Full Solis parity is 1.0.x.
- [ ] #165 validates timely supply-guard reductions without racing apply writes.
      Native export: the 2026-12-02 owner opt-in run proves arm, export and a
      zero-confirmed clear on a real event, within the device export bound and
      with no shortfall. Supervised export, malformed or absent Axle input and
      the tripwire's two-reading stop and latch keep their own evidence (tests
      or a separate check); a run with no trip is not a tripwire test. Supervised
      success alone does not establish unattended readiness.

### Owner hardware and live-supplier checks

- [ ] Confirm the phase 17 residuals in #705: Optimise Slot 2 arm, read-back
      and zero-clear with Slot 1 and Slot 2's discharge half untouched;
      allowance against the meter; no next-day recurrence; bill credit (#237);
      a Free Electricity check if one occurs; and the 2 % handover edge.

### 1.0.x (not required for 1.0.0)

Deferred by the 2026-12-03 release sequence and the
[v1.0.x map](https://github.com/Kylevdm/ha-spark/issues/374).

- [ ] Native AlphaESS local Modbus control is verified on supported hardware
      against #250, including read-back and failure handling.
- [ ] V2L refill actuation through the rectifier driver (#49) passes the
      same gates and read-back as the inverter.

### Release mechanics (do last)

- [ ] `ha_spark_addon/config.yaml` set to `1.0.0` **on `master`**, with a
      `CHANGELOG.md` `1.0.0` entry and `DOCS.md` and the schema updated.
- [ ] Matching `v1.0.0` tag pushed (see the top of this file), with a GitHub
      Release for HACS, lockstep add-on/integration versions and a runtime
      `api_version` handshake per #252.
- [ ] Supervisor build (`pip install ...@v1.0.0`) succeeds from a clean pull.
