# ADR-0018: Use trusted pack telemetry for bank SoC after a continuous wait

Status: Accepted (#968, owner decisions 2026-12-13). Implemented, except the calibration
trust gate (D11). Amended by [ADR-0019](0019-cell-safety-check.md) (2026-12-23): a cell
stop may write 0 A.

## Context

The inverter's bank SoC can lose trust while the battery packs still report good
readings (#958). Pack telemetry can keep planning supplied with SoC through
those gaps, but cannot make the inverter reachable or its writes safe. The two
readings need separate checks and a rule for which one to use.

## Decision

- **Scope.** Use pack telemetry only on integration-owned sites, behind the same
  gate as inverter SoC: verified ownership, the integration as authority owner,
  and loaded authority state. Losing the gate masks pack evidence immediately.
  Without mapped packs, keep the inverter-only rules.
- **Plausibility (D5).** Give the packs their own monitor with the same limits
  as the inverter's. Judge jumps on unrounded changes in the capacity-weighted
  bank SoC and use that unrounded SoC for planning. Round down to a whole percent
  only for the frozen-SoC check: reset that baseline when the whole percent
  changes. This replaces the proposed one-point-move reset (#958) and avoids
  rounding away part of a jump. See the [replay](../research/968-pack-soc-replay.md)
  for the comparison. Integrate the magnitude of the signed sum of pack
  currents in Ah and divide by total mapped capacity in Ah. Current exchanged
  between packs does not count as bank flow. This includes V2L without a
  separate correction and needs no nominal voltage. Invalid capacity makes
  the mapping invalid rather than skipping the check. Keep the inverter's own
  monitor on inverter power.
- **Source in use (D6).** Prefer the packs once every mapped pack is trusted and
  the pack SoC passes its own monitor at every minute tick for
  `soc_recovery_minutes`. A missed or untrusted tick, a restart, or a mapping
  change restarts the wait. A tick need not advance the report time if the
  sample is still fresh. Until the packs qualify, use the inverter if trusted;
  otherwise the bank is untrusted. Each source keeps its own history, so a switch
  is never judged as a jump. An inverter read failure masks the bank's SoC only
  while the inverter is the source in use. A bank without exactly one native
  inverter stays untrusted. At a write, check the live pack sample against its
  effective freshness limit and the monitor's baseline and charge. This check
  can only withdraw pack trust and does not advance the monitor.
- **Disagreement (D7).** Compare the inverter to the packs' unrounded plain
  mean, not the capacity-weighted SoC. Compare whenever both pass their own
  checks, even during the D6 wait. More than 3 points apart for 5 consecutive
  minutes makes the bank untrusted with reason `disagreement` and raises a
  repair. Clear both only after both sources have been trusted and within 3
  points for `soc_recovery_minutes`. Losing either source does not clear it.
  Keep the disagreement in memory only.
- **Fallback (D8).** Count minutes without a trusted SoC source per bank. A
  failure in a source not in use never counts against a bank with a trusted
  source. Any bank reaching `soc_failure_threshold` requests `soc_integrity`
  fallback. Clear the cause only when every bank qualifies: its source in use
  must have been trusted for `soc_recovery_minutes`, and a change of source
  restarts that wait. With the cause active, publish a trusted bank view as
  `recovering`, not `trusted`. Clearing the cause does not leave fallback;
  that still needs a fresh, verified plan.
- **Write gates (D9).** Every SoC-gated write and the Optimise preconditions
  still read one bank view. Packs change only which source that view carries.
  The ADR-0014 override and the mode, authority, limits, guard and read-back
  rules are unchanged. A disconnected, unvalidated or fenced inverter still
  refuses its own writes. Pack telemetry causes no write by itself, except
  a cell stop's 0 A ([ADR-0019](0019-cell-safety-check.md)).
- **Calibration findings (D11).** This amends #783's decision that the phase
  spec creates the calibration trust gate. This phase is to show findings and
  raise repairs; build the gate with the first automatic calibration.

## Consequences

- On the reference bank, inverter SoC minus pack SoC ranged from −1.0 to +0.15
  percentage points (#781). Planning on pack SoC may buy up to about 0.3 kWh
  less there. A bank with unequal pack capacities can differ by more. An add-on
  below `api_version` 9 still plans on inverter SoC. For those peers, send a
  bank blocked by disagreement as untrusted with reason `implausible`.
- Trusted pack SoC can keep planning through an inverter link outage, but
  writes to that inverter still fail while its link is down.
- The pack plausibility check is less independent than the inverter's power
  measurement: a BMS with a faulty current sensor can agree with itself. The
  inverter shows the packs' mean, so agreement between SoC sources is not
  evidence of BMS measurement integrity (#781).
