# ADR-0017: A booked Happy Hour fills the battery to 100 % and then holds it

Status: Accepted (#809 item 4, owner decisions 2026-11-29). Corrected on
2026-12-22: native holds also start from EV charging, not only dispatches, and a
hold stops solar only where the inverter's switch also cuts its solar, as on a
hybrid ([ADR-0003](0003-ha-spark-owns-the-solis-inverter.md)). Neither gives the owner
a hold to use for a Happy Hour, so the decision is unchanged.

## Context

A daytime purchase charges towards the target cap. When a booked Happy Hour
found the battery at or above that cap, the planner skipped it: no dated
window, no tariff change. The battery then kept discharging into the house
through an hour of free grid import, which is the most expensive way to run the
house in that hour.

Two facts about this firmware make a fix possible without a new device intent:

- A forced Slot 2 charge window stops the battery discharging while it is
  active (#704, ADR-0015).
- Once SoC is at or above what the window can add, the battery holds inside the
  window rather than discharging (owner, 2026-11-29).

The other control available, a hold (power switch Off), would also stop solar
for the hour and is limited to dispatches on a native site (ADR-0016).

## Decision

- **Fill to 100 %.** A Happy Hour run's headroom is measured to 100 %, not to
  the target cap. A run that the headroom limits (it fills to full) carries
  target 100 %; one that the allowance or the charge rate limits carries its
  projected SoC. Other daytime purchases (Free Electricity, dynamic prices,
  dispatch top-ups) keep the target cap.
- **Hold when full.** A Happy Hour run with no headroom, but with session
  allowance left and charge capacity, still yields an admitted zero-kWh
  purchase that names the hold, and a dated window over the run. The plan
  models the battery as not draining in those slots: the house is on free
  import.
- **Current.** A merged dated window whose target is 100 % (a fill to full or
  a hold) is sent at the bank's charge limit, so the inverter stays in charge
  mode. A near-full battery's few Wh never size it to about 0 A, and a full
  battery draws nothing extra. A headroom-limited fill uses no more than the
  allowance, which already excludes the forecast house load, so charging at the
  limit stays within it. Other windows keep even sizing; negative energy sizes
  0 A.
- **End on exhaustion.** No remaining allowance, or an untrusted counter, means
  no run, so no window, and the next plan's `none` request clears it. This
  works at plan-tick granularity. Using 16 kWh within one hour would take more
  than 16 kW of import, so no mid-hour trigger is added.
- **Where.** It is expressed in the inverter-agnostic `ChargeIntent` as a
  dated window, so every driver that actuates dated windows gets it. Today
  that is the native Solis integration. Every existing gate on the dated
  window still applies unchanged: Optimise only, current epoch, trusted SoC,
  trusted clock, no hold, write-ahead record and exact read-back.

## Consequences

- SoC can end a Happy Hour above the target cap. The next overnight purchase
  shrinks accordingly, and an afternoon with strong sun has less room to absorb
  solar, which is then exported.
- The zero-energy hold window's behaviour rests on an owner-observed firmware
  fact. If a firmware update changes it, the battery discharges as before,
  which is the pre-ADR behaviour and not a safety failure.
