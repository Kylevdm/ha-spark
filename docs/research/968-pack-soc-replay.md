# Pack SoC plausibility replay: unrounded jumps and whole-percent frozen checks

Date: 2026-12-13  
Subject: [Pack telemetry as a second SoC source](https://github.com/Kylevdm/ha-spark/issues/968)

## Answer

The D5 rule flagged four frozen episodes and no jumps on the reference bank.
Rounding down for the jump check as well gave the same four episodes, but can
hide nearly a point of a jump: 50.01 to 52.99 is a 2.98-point change, not 2 points.

## Data

Read-only recorder history for the reference bank: two 280 Ah packs on one
Solis inverter. Window: 2026-11-28 15:00Z to 2026-12-13 23:34Z, one tick a minute
(22,114 ticks; 2 ticks had a pack reading missing).

## Findings

From 28 November to 13 December, #958 recorded 244 inverter SoC trust losses
lasting 9.7 hours in total. Both packs had good readings each time. Those are
drops, not the consecutive flagged-minute episodes counted below.

## D5 replay on the unrounded-jump rule

### Method

Each tick takes the latest pack SoCs, currents and full capacities. The D4 pack
SoC is their capacity-weighted mean. The replay takes the absolute value of the
signed sum of pack currents, integrates it by trapezoid between ticks, then
divides by the packs' total capacity in Ah. It uses the limits of `soc_trust.py`
at `c7d8f5c`: a change since the baseline is a jump when it exceeds the
explained flow plus 2 points; SoC is frozen when it equals the baseline after
more than 2 points of flow. A passing changed value resets the baseline. The
same rejected value seen twice is accepted as a recalibration. An episode is a
run of consecutive flagged minutes.

- **(a) Floored:** Judge both jumps and frozen SoC on the rounded-down pack SoC,
  with one baseline (the old draft).
- **(b) Unrounded (D5):** Judge jumps on the unrounded pack SoC and reset its
  baseline on any passing change. The frozen check uses the rounded-down value,
  and resets its baseline only when that whole percent changes.

### Counts

| Check | Jump episodes | Frozen episodes | Flagged minutes |
|---|---|---|---|
| Inverter, existing check (for reference) | 1 | 8 | 171 |
| Packs, (a) floored | 0 | 4 | 167 |
| Packs, (b) unrounded | 0 | 4 | 167 |

Neither pack variant flagged a jump, and both flagged the same frozen episodes.
The largest one-minute pack SoC change beyond its explained flow was 0.26 points,
within the 2-point tolerance. The rounded-down value changed 1,136 times,
resetting the frozen baseline 1,136 times.

The earlier comparison cited in #968 reported four episodes each for the
inverter check and the floored pack check. The table gives the counts from this
replay. The variant that resets only after a move of at least 1 point also gave
four episodes here, all frozen. This replay did not reproduce the 22 episodes
quoted in #968 for that variant; the earlier replay may have judged the frozen
check differently.

### Frozen episodes (both pack variants)

| Start (UTC) | Minutes | Flow while frozen (% of capacity) | Reading |
|---|---|---|---|
| 11-28 20:50 | 33 | 3.9 | Discharging at 23 % with the SoC held |
| 11-29 12:56 | 123 | 14.1 | Charging at a reported 100 %; the top-of-charge correction in #781 |
| 11-29 15:53 | 2 | 2.0 | Same charge, still at 100 % |
| 12-12 05:55 | 9 | 2.3 | Charging held at 99 % near the top |

None looks like noise: in each episode the BMS held its SoC while current flowed
at the bottom or top of the charge range.

## What this doesn't show

The identical counts do not show that flooring is safe for the jump check:
there was no pack jump beyond tolerance in this window. Pack current and pack
SoC also come from the same BMSs, so the replay does not validate either sensor
against an independent measurement (#781).
