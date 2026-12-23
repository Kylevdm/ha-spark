# ADR-0019: Stop charging when a battery cell runs high

Status: Accepted (#959, owner decisions 2026-12-13, 2026-12-19 and 2026-12-22). Implemented.
It makes one exception to [ADR-0018](0018-pack-telemetry-as-a-soc-source.md): pack telemetry
may cause this one write, 0 A. It also limits hold releases
([ADR-0007](0007-protection-evidence-and-outage-boundary.md)), owner edits and the move to
Observe ([ADR-0008](0008-operating-mode-and-authority-lifecycle.md)), and the handover's On
([ADR-0015](0015-dispatch-hold-handover.md)).

## Context

Near full, one cell can climb much faster than the rest, and the bank's SoC doesn't show it. The
battery management system (BMS) protects the cells, but ha-spark reacted to nothing before that
point. Between 7 and 22 December 2026 the reference bank's highest cell reached 3.548 V, and the
gap between a pack's highest and lowest cell reached 126 mV (#991).

A check in the planner would not be enough. An inverter repeats its charge window every day
without a new plan, and fallback charges without one too.

An earlier design also slowed a charge down when the gap grew. The owner dropped it on
2026-12-22 after the replay in #991. It may come back once the reference bank has a balance
board and there are readings from after it.

## Decision

The integration checks each bank whose valid pack mapping gives **every** pack a highest-cell
entity, on an integration-owned site only. It backs up the BMS and never replaces it. The limits
are constants, not settings (`cell_safety.py`). A bank without the entities has no check, and may
still run a balancing charge.

### What starts a stop

Every 5 seconds the check reads the cell, link and bus problem entities itself, so a pack with a
bad SoC never hides a cell. While a charge window is running on the bank, whoever wrote it, any
of these on any pack starts a stop:

- **High cell:** a fresh highest cell above 3.650 V. One reading is enough.
- **Lost pack:** the last fresh highest cell was 3.450 V or more, and now the reading is stale or
  invalid, the link is not good or the bus reports a problem.
- **No reading:** the pack has given no fresh highest cell since the check loaded, for its
  freshness limit or 2 minutes, whichever is shorter.
- **Lost record:** the saved stops are missing, unreadable, invalid or from a newer version, or
  take more than 10 seconds to load. This counts for every checked bank.

A trigger that lasts outside a charge window reads the inverter once. After that the check uses
the 30-second polls, until the cause or a schedule that ha-spark verified changes.

### How long it lasts

A stop lasts until 5 minutes after the end of the charge window that was running at the trigger.
A new plan, a new epoch or fallback never moves that end, and ha-spark never resumes inside the
window. If the inverter can't be read, the end is not known: the check keeps trying, for 24
hours at most. At the end the stop is dropped whatever the readings say, and the triggers are
judged again at once. Only the owner can end a stop early, by removing the bank's highest-cell
entities from the mapping. A mapping that isn't valid ends nothing.

Stops are saved in their own store, and the first look runs before the supply guard opens. Until
that look every checked bank counts as stopped. If the check can't start, its banks stay
limited to 0 A for every new write, but no cut is made, and the supply guard still starts.

### What a stop does

- **Every charge current is 0 A.** One clamp on the charge-write path covers plans, fallback, the
  schedule written on leaving Optimise, and current edits by the owner or an automation.
  Supply-guard cuts still work; its restores wait until the stop has ended.
- **The cut.** The check writes 0 A to each of the bank's inverters and retries every 5 seconds
  until it is verified. This is its only write, apart from the Off that comes before any zero on a
  handed-over inverter ([ADR-0015](0015-dispatch-hold-handover.md)). It passes the charge-write path's usual gates,
  needs no trusted SoC because it only lowers, and is made only in Optimise, fallback included.
  In Protect, Observe and Temporary manual control the owner gets a notice and a repair instead.
- **The start check.** Until an inverter's 0 A is verified, these are refused (a dated window or
  time edit reports `limits`): an On from a hold release or a handover, a dated charge window, and an owner's time edit that sets
  a new charge window.
- **The power select** refuses On in Observe until the stop has ended, verified or not, because
  nothing makes a cut there.
- **Never refused:** Off, clears, discharge edits and a charge window written back unchanged.

A refused hold release waits and doesn't count as a failure. A move to Observe doesn't wait: if
the switch is Off for the hold, the hold is dropped, the switch stays Off and the owner is told.
Nor does it wait for a fallback schedule write that fails while 0 A isn't verified.

A stop doesn't limit a bank in Temporary manual control that was started with protection off.

The check never raises the current. After a stop the next plan or fallback does, through its
usual gates, and a supply-guard restore that was waiting can. In other modes, if an inverter is at
0 A when the stop ends, a notice says so.

### What the owner sees

[Cell safety check](../../ha_spark_addon/DOCS.md#cell-safety-check) in DOCS.md describes the
notices, repairs, sensor and screens. The add-on gets the state in the site snapshot from
`api_version` 10. That block covers every mapped bank and every bank with a stop, or every bank
when the mapping isn't valid. It leaves out a bank that is no longer in the topology, because the
add-on refuses the whole block for a bank it doesn't know. From version 10 a sample counts
towards a [full charge](../../ha_spark_addon/DOCS.md#balancing-charge) only while every bank is
watched, or has no cell voltages mapped.

## Rejected

- **A setting to bypass the limit.** Temporary manual control with protection off already gives
  the owner that.
- **Resuming inside the window** once the cells cool. The charge could then climb and stop again.
- **Dropping only the bad part of a damaged record.** A real stop could be lost with it.

## Accepted risks

- There is no slow-down, so a steep climb runs on until the stop, or until the BMS acts.
- The cut waits for the write that is running, which can take tens of seconds after the look.
- A window that opens while a cell is already high, or that a clock sync moves the inverter
  into, charges until the next look and cut. While a cut fails, charging goes on.
- Protect, Observe and Temporary manual control make no cut. With protection off, an
  automation's edit passes the stop too.
- If the supply guard can't save its own state, every native charge write is refused, this cut
  included.
- A failed save followed by a crash can lose a stop. Live readings must then start it again.
- A window extended past the saved end may charge again once the cells have cooled.
- In the first 2 minutes after load, an owner's edit can start or raise a charge before every
  pack has reported.
- With an inverter clock more than 5 minutes out, its window can outlast the stop. Clock drift
  has its own repair.
- While Home Assistant is down nothing is checked, and the last windows repeat.
- The first start with this check has no record, so it stops a charge that is running, once.
