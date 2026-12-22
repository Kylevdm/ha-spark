# ADR-0013: The owner's durable opt-in counts as owner export supervision

Status: Accepted (#720 / #722). Amended on 2026-12-22 (unattended export; import
switch not built).

## Context

A native export runs only under a live owner export supervision for that event
(#563). The owner had to send `supervise_export` by hand for every event. On
2026-11-17 a paid Axle export event exported nothing on a site in Optimise,
because no supervision had been sent.

Home Assistant's options flow does not tell the flow handler which user
submitted it. Its HTTP views check for an admin, but the handler only sees the
flow's source, and any code can start an options flow with no user at all.

## Decision

**Export during events** is a durable, site-wide owner opt-in. While it is on,
the integration supervises each export flexibility event itself, through the
same checks as a manual `supervise_export`: Optimise only, no manual session,
no fallback, authority known and current, limits and guard open, bounds
verified, and not tripped. It uses the per-inverter export ratings the owner
stored once; the confirmed rating is the device's export bound. The admin who
turned the opt-in on is the confirming user of every automatic supervision,
and each row records that its provenance is automatic.

The opt-in is turned on only by the owner service `set_export_during_events`.
Home Assistant stamps that call with the caller's user id, and the call must
resolve to a non-system admin, as the other owner services do. Calls with no
user, such as automations and scripts, are refused. Turning it on re-checks the
stored ratings against the manual supervision checks. The options step holds
only the ratings, and they can't be changed while the opt-in is on.

**Import during events** is a planner gate only. Import writes keep today's
gates: the operating mode, the charge boundary and the grid-charge permission.
No supervision is added for import.

## Amendment (2026-12-22): unattended export is allowed

[ADR-0007](0007-protection-evidence-and-outage-boundary.md) bans unattended
export where the inverter's window repeats daily and nothing in the device ends
it. This ADR didn't mention that ban. The owner ruled on 2026-12-22 that the
opt-in is a deliberate exception to it: nobody needs to be present for an export
that **Export during events** supervises.

**The remaining risk.** The export window in the inverter has a time of day and
no date. It can be set up to a day before the event, and is cleared afterwards. If
Home Assistant or the integration stops in between, the export still runs at its
set time without the tripwire, and repeats at that time every day until the window
is cleared.

- After a restart during a supervised event, the window is kept or set again. Once the
  event has ended the integration clears it, but only outside Observe, from its own
  record, and once the inverter can be reached. A re-added integration has no such record.
- If only the add-on stops, the integration enters fallback, ends supervision and cancels
  the export itself. The tripwire stops watching when supervision ends, so if that cancel
  fails the window can run and repeat without it.
- An uncleared window raises no repair yet
  ([#1033](https://github.com/Kylevdm/ha-spark/issues/1033)).

[Export during events](../../ha_spark_addon/DOCS.md#export-during-events) in the
add-on documentation says what to check after an outage.

The exception covers only native sites with the opt-in on. An export the owner
supervises by hand, even with the opt-in on, and any export on an add-on-owned
site, still needs someone present.

**Import during events is not built** ([#726](https://github.com/Kylevdm/ha-spark/issues/726),
Post-1.0). The paragraph above describes the intended switch.

## Consequences

- The "Native export is supervised only" rule now reads "a live owner
  supervision, sent by the owner or by the owner's durable export opt-in".
  Every other export safeguard is unchanged: the tripwire, the stop latch, the
  zero-confirmed clears, and never exporting in Observe, Protect, manual
  control or fallback.
- Turning the opt-in off stops further automatic supervisions. It does not
  end one that is already running.
- Alternatives rejected: an owner automation that sends `supervise_export`
  for each event (consent would live outside the authority owner, and a
  missed send is a silent missed event, as on 2026-11-17); the switch in the
  options flow (no trusted user id, so it could never be turned on);
  recording a generic "options flow admin" (no accountable user, and an
  options flow started from code bypasses the admin check).
