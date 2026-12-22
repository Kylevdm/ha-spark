# ADR-0013: The owner's durable opt-in counts as owner export supervision

Status: Accepted (#720 / #722). The export half is implemented; the import switch is not
built ([#726](https://github.com/Kylevdm/ha-spark/issues/726), Post-1.0). Changed on
2026-12-22 by the owner ([#1032](https://github.com/Kylevdm/ha-spark/issues/1032)):
unattended export is allowed. Changed on 2026-12-22: the opt-in stays off an event whose
supervision the owner ended, because the next plan used to start it again
([#1034](https://github.com/Kylevdm/ha-spark/issues/1034)), and an uncleared export window
raises a repair ([#1033](https://github.com/Kylevdm/ha-spark/issues/1033)).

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
the integration supervises each trusted export flexibility event itself, unless a
supervision made by hand is still active, for that event or another. It uses the
same checks as a manual `supervise_export`: Optimise only, no manual session,
no fallback, authority known and current, limits and guard open, bounds
verified, and not tripped. It uses the per-inverter export ratings the owner
stored once; the confirmed rating is the device's export bound. The admin who
turned the opt-in on is the confirming user of every automatic supervision and
must still be an admin when it is made. Each row records that its provenance is
automatic.

The opt-in is turned on only by the owner service `set_export_during_events`.
Home Assistant stamps that call with the caller's user id, and the call must
resolve to a non-system admin, as the other owner services do. Calls with no
user, such as automations and scripts, are refused. Turning it on re-checks the
stored ratings against the manual supervision checks. The options step holds
only the ratings, and they can't be changed while the opt-in is on.

**Ending a supervision** lasts to that event's end. When the owner ends a supervision,
made by hand or automatically, the opt-in never supervises that event again, across
restarts too. The mark is saved with the dropped supervision, before the window is
cleared. If that save fails, the opt-in stays off the event until Home Assistant or the
integration restarts. The mark covers one event: other events are still supervised, and an
event whose times change is a new event, so automatic supervision can take it up again after
the owner ended it. It refuses the opt-in only. The owner can supervise
the event by hand, which leaves the mark in place, so if that supervision ends too, the
opt-in doesn't take over. The exception: if the event was ever held, even if a verified arm
settled the hold, the next plan after the owner ends it logs an abort, and every later pass
is refused (`export_aborted`), supervised by hand or not. A trip is stricter: its stop latch
refuses even a supervision made by hand.

**Import during events** (not built) is a planner gate only. Import writes keep today's
gates: the operating mode, the charge boundary and the grid-charge permission.
No supervision is added for import.

**Unattended export is allowed** for exports that the opt-in supervises. This is a
deliberate exception to [ADR-0007](0007-protection-evidence-and-outage-boundary.md), which
bans it where the inverter's window repeats daily and nothing in the device ends it.
An export the owner supervises by hand, even with the opt-in on, and any export on an
add-on-owned site still need someone present.

**The risk the owner accepted.** The export window in the inverter has a time of day and
no date. It can be set up to a day before the event, and is cleared afterwards. If Home
Assistant or the integration stops in between, the export still runs at its set time
without the tripwire, and repeats at that time every day until the window is cleared. If
only the add-on stops, fallback ends supervision and cancels the export; the tripwire
stops watching at that point, so a cancel that fails leaves the same risk.
Once Home Assistant runs again, a window still owed a clear raises a repair, one per
inverter ([#1033](https://github.com/Kylevdm/ha-spark/issues/1033)). It follows the saved
export record, so it shows in Observe and while the inverter is unreachable, and it writes
nothing. Only a zero-confirmed clear closes it, or a new export window verified in its place.
In Observe ha-spark never retries the clear, so there the repair stays.
[Export during events](../../ha_spark_addon/DOCS.md#export-during-events) says what
clears a leftover window and what to check after an outage.

## Consequences

- The "Native export is supervised only" rule now reads "a live owner
  supervision, sent by the owner or by the owner's durable export opt-in".
  Every other export safeguard is unchanged: the tripwire, the stop latch, the
  zero-confirmed clears, and no authority to export in Observe, Protect, manual
  control or fallback, although a window whose clear failed can still run there.
- Turning the opt-in off stops further automatic supervisions. It does not
  end one that is already running; ending the supervision does.
- The mark is a `refused` row with the reason `owner_ended` in the export log, so an older
  version still loads the authority store. It ignores the mark, and can supervise the
  event again.
- Alternatives rejected: an owner automation that sends `supervise_export`
  for each event (consent would live outside the authority owner, and a
  missed send is a silent missed event, as on 2026-11-17); the switch in the
  options flow (no trusted user id, so it could never be turned on);
  recording a generic "options flow admin" (no accountable user, and an
  options flow started from code bypasses the admin check).
