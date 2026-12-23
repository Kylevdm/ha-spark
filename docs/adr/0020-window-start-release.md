# ADR-0020: A needed overnight charge releases an EV or dispatch hold at the window start

Status: Proposed ([#1006](https://github.com/Kylevdm/ha-spark/issues/1006), owner rule
2026-12-21). Built on this branch; it waits for the owner's live overnight check. Changes
how a hold starts and ends in
[ADR-0007](0007-protection-evidence-and-outage-boundary.md) and how long a backed hold
lasts in [ADR-0016](0016-corroborated-addon-dispatch-windows.md).

## Context

A hold turns the Solis power switch Off so the house battery never feeds the car.
Without this decision a hold ends only on fresh clear evidence, a dispatch's last trusted
end or an explicit owner handover. The overnight exception stops an EV hold *starting*
inside the resident Slot 1 charge window while the battery isn't discharging, and a
dispatch that starts there starts no hold at all
([#1029](https://github.com/Kylevdm/ha-spark/issues/1029)). A hold that started
before the window stays in force through it.

On 2026-12-20/21 an EV hold began at 22:30 with the car charging. The overnight
window opened at 23:30 and the plan asked for a charge, but the switch stayed Off
until the car stopped at 02:00, so the battery missed 2½ hours of the window. Inside
the resident window with grid charging permitted the battery charges, not
discharges, so the hold protected nothing there.

Owner rule (2026-12-21): if the plan needs a charge, the battery always charges from
the start of the overnight window. An EV or dispatch hold that started earlier must
not block it.

## Decision

On an integration-owned site a hold can also end by the **window-start release**.

- **When.** On a hold tick in plain Optimise (no manual session, fallback or
  transition), in the expected authority, with a writable gateway and no recorded
  ADR-0015 handover or owed take-back on that inverter, when every inverter has a
  fresh (60 s) resident Slot 1 read covering now and no battery is seen discharging
  (the existing `overnight` evidence).
- **The plan's charge.** The first release in a window occurrence also needs this
  inverter's Slot 1 window from the latest apply that carried one: in this epoch and
  authority store, accepted within 40 minutes (the add-on applies every half-hour
  slot), applied or unchanged with that apply's own Slot 1 read-back (a skipped
  pass, a malformed or duplicate window doesn't count; an apply still running
  withdraws the last one), asking for more than 0 A, and equal to the fresh
  resident charge window. The resident current must be above zero and within the
  guard's present allowance, the last verified current write above zero, a fresh
  read must show grid charging permitted, and SoC must allow an increase. Every
  later release in that occurrence needs all of this again: the marker never retires
  a hold, so a hold that came back (a failed re-read, discharge seen) is released
  only under the same conditions as the first one. This record is kept in memory
  only. The add-on's summary `plan` block is display-only and is not used.
- **How.** No EV or dispatch hold is wanted on that inverter, so the ordinary
  release runs: guard lock, then bus lock, the write-time refusal check, the Slot 1
  restoration read-back, `pending_release` saved, On only to a readable switch with
  read-back. The window condition is re-judged (with a fresh evidence read) before
  each point that would retire the hold: a switch already On and the final write.
  The records are removed as in any release, and the owner gets one fixed-text
  notice per window occurrence for the site. A refused window release — whatever
  refused the On — restores the records' earlier `pending_release` and spends none
  of the failure budget, so it never stands in for ordinary clearance.
  `HoldRecord` is unchanged.
- **For the rest of that occurrence.** Once a hold has actually been released, in
  the same authority epoch and store, no new EV or dispatch hold
  starts on that inverter while the window, mode and `overnight` conditions hold,
  even if the plan's apply goes stale or the guard cuts the current to 0 A. The
  marker only suppresses new holds; it never releases one. A failed fresh re-read
  (#981, #1024), leaving Optimise or the window ending makes the normal start rules
  apply again. Seeing the battery discharge inside the window does too, and then no
  further window release runs in that occurrence, including discharge first seen at
  the write-time recheck. The occurrence marker is memory only, keyed by the
  window's dated end (resolved to the right fold in a repeated hour), so a restart
  forgets it. A new epoch needs its own plan before the release runs again.

## Relation to other decisions

- ADR-0015: a recorded handover (live, or with a take-back owed) is left alone. The
  window release doesn't run on that inverter.
- ADR-0016: this changes it. Inside the window the release also ends a dispatch hold
  that an add-on window backs, before that window's end, and for the rest of that
  occurrence a corroborated window doesn't start a new one. It never reads the add-on
  list, so the add-on still can't end a hold. Outside the window a backed hold behaves
  as ADR-0016 says.
- Cell safety check ([ADR-0019](0019-cell-safety-check.md)): no window release runs
  while a stop lasts on the inverter's bank, verified 0 A or not. Once an occurrence
  is marked released, the stop's cut to 0 A doesn't by itself turn the switch Off,
  though discharge seen after it starts a hold again.

## Consequences

- `CLAUDE.md`'s sentence on how a hold ends must name this release.
- Known limits: a released dispatch hold that lived only on its stored trusted end,
  with stale entity evidence, isn't recreated by a later failed re-read. EV evidence,
  live entity dispatches and corroborated windows still start a hold. An owner's own
  Off (an unconfirmed record) is never released, as before. An EV hold ended by this
  release can't start again while the car's status is unknown, so the battery could
  feed the car during the window if it stops charging, or after the window ends
  (accepted by the owner, 2026-12-23: in 16 days of history the status never dropped
  out during a charge). A battery reading up to 60 seconds old counts, so discharge
  after a cut can go unseen that long. When a daytime dated
  purchase comes before the window, the add-on puts that purchase's current in Slot 1
  too (existing behaviour), so a positive resident current doesn't always mean an
  overnight need. The grid-charge permission check uses the polled 33132 frame (at
  most 60 seconds old), not a newer direct read by another write. Discharge first
  seen while a switch already reads On keeps the hold, and the Off follows on the
  next hold tick. A restart in the moment between saving a release's pending mark
  and the On finishing keeps that mark, as an ordinary release's does (a cancelled
  task restores it; if the cancellation hits the save itself, the store writes
  nothing until it is reloaded).
- The release assumes the inverter keeps reporting grid charging permitted
  (33132 bit 5) while it's switched Off. If it doesn't, the plan's apply is refused
  under a hold and the release never fires. The live overnight check confirms this.
