# Inverter SoC, bms-flux SoC and energy-integrated SoC

Date: 2026-12-13  
Subject: [Compare inverter bank SoC, bms-flux SoC and energy-integrated SoC](https://github.com/Kylevdm/ha-spark/issues/781)

## Answer

On the reference bank, the inverter SoC and the bms-flux bank SoC are **the same
measurement**. The inverter shows the mean of the two packs' SoC, rounded down to
a whole percent. Over 15 days the two never differed by more than 1.0 point.

So pack telemetry can't act as a second opinion on the inverter's SoC: when the
battery-management systems (BMSs) drift, both readings drift together. It does
add three things the inverter SoC lacks: finer resolution, far fewer dropouts and
a view of each pack.

Both readings can be badly wrong at the top. On 29 November both read 100 % while
the packs went on to accept about another 17 % of rated capacity.

## Data

Read-only recorder history from one bank of two 280 Ah packs on one Solis
inverter. The main window is 2026-11-28 15:00Z to 2026-12-13 04:45Z. Before it,
bms-flux reported `fingerprint_mismatch` or no data for about a day.

The window includes three charges to a reported 100 % or just under (29 November,
10 and 12 December) and one discharge to 23 % (28 November). The next-lowest point
was about 38 %, so the low end rests on a single discharge.

The energy-integrated SoC is the bms-flux bank current summed over time and
divided by 560 Ah, starting from the bms-flux SoC. That current comes from the
same BMSs, so it checks their SoC arithmetic, not their current sensors.

## Findings

| | Inverter SoC | bms-flux bank SoC |
|---|---|---|
| Resolution | 1 % | 0.05 % |
| Median time between changes | about 6 min | about 30 s |
| Unavailable in the main window | 442 min (longest 197 min) | under 1 min |

**Offset between the two.** Inverter minus bms-flux averaged -0.43 points (range
-1.0 to +0.15), as rounding down predicts. The daily average stayed between -0.38
and -0.46, so the offset doesn't drift. Rounding down matches 95 % of minutes; in
the rest, one sensor had updated slightly before the other.

**Packs.** The bank SoC is the plain mean of the pack SoCs, which equals a
capacity-weighted mean here because both packs are 280 Ah. The packs differed by
up to 13 points, and which one read higher swapped between low and high charge.
The inverter SoC hides this.

**Against integrated energy.** Away from the top, both track the integrated
current almost exactly (hourly ratio 1.00), with no unexplained jumps. The
difference grew almost only while a charge was finishing:

| Charge | Extra charge accepted near a reported 100 %, as a share of 560 Ah |
|---|---|
| 29 November | about 17 % (roughly 95 Ah, over about 4 h) |
| 10 December | about 2 % |
| 12 December | about 0.2 % |

On 29 November the current tapered from about 42 A to 12 A and pack voltage peaked
at 56.3 V, which fits a battery that really was still filling. The likeliest
reading is that the reported SoC was too high before that charge and that the full
charge corrected it. The smaller figures after it fit that, but three charges
don't prove it.

**Energy counted at the inverter is not enough.** During that same period the
inverter reported discharging while the packs reported charging, so another DC
source was charging the bank. Integrating the inverter's battery power would miss
that energy. Its lifetime counters also step in whole kWh, about 4 % of the bank.

**Drift findings.** The bms-flux drift sensors stayed `off` throughout, including
on 29 November.

## What this doesn't show

- What each reading does when the inverter loses its BMS link
  ([#774](https://github.com/Kylevdm/ha-spark/issues/774)). The inverter reported a
  false 0 % 65 times on 27–28 November, but bms-flux had no data for 62 of them.
- Behaviour below 23 %.
- Whether other inverters or BMSs round or average the same way.

## What it means for the planning SoC

Evidence for [#782](https://github.com/Kylevdm/ha-spark/issues/782), not a decision:

- Switching planning to pack SoC would give finer steps and fewer gaps, not a more
  correct SoC.
- Pack SoC is a plausible backup when the inverter SoC drops out. The #774 failure
  needs to be captured with both running before relying on that.
- Agreement between the two must not count as evidence of BMS measurement
  integrity. Voltage and current at the top of charge are the useful check.
- The 29 November result supports a regular full charge
  ([#905](https://github.com/Kylevdm/ha-spark/issues/905)), and supports holding at
  the top until the current tapers instead of stopping at a reported 100 %.
