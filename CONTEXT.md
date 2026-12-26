# CONTEXT

The ubiquitous language for ha-spark. This file defines terms only, with no
implementation detail.

## Terms

**The plan**:
The *current* plan, recomputed every half-hourly tariff slot, not "tonight's
plan" computed once a day. Observe logs, the energy ledger's captured rates,
and copilot explanations all refer to the latest revision. Drivers write only
when a recomputation changes a setpoint.
(Decision: Q7, 2026-07-12.)

**Competitive MVP**:
The point at which ha-spark runs Kyle's own household better than a configured
Predbat could: a zero-export site with heavy load, solar, V2L charging, and
flexibility payments. It is not the shipped v0.9.0 "MVP" roadmap milestone
(planner, Solis actuation, and plan previews).

**Zero-export site**:
A household where export is *permitted* (G98) but *unpaid* (no MCS, so no
export tariff). Exported energy earns nothing outside flexibility events. The
tariff schedule expresses this as an export price of £0, so flexibility events
are the only slots with a nonzero export price.

**Base load**:
What the house consumes once every *plannable* source and sink is removed: no
battery charging, no EV charging, no V2L input, no heat-pump flex. The load
forecast predicts base load only, and the planner adds plannable loads back
itself because it knows its own plan. Occupancy moves it a lot (about 300 W
away against 900 to 1000 W at home). ha-spark *derives* base load from
component energy statistics (grid ± battery ± solar ± EV) and never takes it
from a single user-supplied sensor. (Decision: Q4, 2026-07-12.)

**Base-load forecast**:
The predicted base load for the plan horizon, which the planner uses to size
battery charge. It is learned from derived base load and household signals in
Home Assistant, such as who is home and the outdoor temperature. It is
distinct from **Battery calibration**, which learns battery properties rather
than household consumption.

**Away day**:
A local day on which the house stood empty for most of the day (at least 16
of its 24 hours), or one an owner's dated away fact covers. Short outings
don't make one: the house still heats and runs as if occupied. Away days are
forecast as an occupied day scaled by the away factor learned from past away
days, and never shape the occupied-house forecast. When occupancy is unknown
the house counts as occupied. _Avoid_: empty day, holiday.

**Implausible base-load hour**:
An hour whose derived base load is more than the site could physically have
drawn: the sum of the grid import and battery discharge limits, or 24 kWh per
hour if any connection or bank lacks a positive effective limit or any inverter
is unconfirmed. It is almost always a meter reset or a bad reading, not real
use. It counts as zero base load, never as the ceiling and never as an estimate,
and is reported as a degradation. _Avoid_: spike, glitch hour.

**Plan shortfall**:
A cheap-window cycle in which the battery ran down to its minimum SoC and the
house then imported from the grid in expensive slots before the next cheap
window opened, the cycle's actual base load beat its forecast, and no other
cause was in play (a failed or cut charge, a fallback, a manual session, a
hold, an undelivered V2L top-up, a plan already charging to the cap, or a
mode that doesn't run the plan). It is evidence that the base-load forecast
was too low. A run-down with another cause in play, or one the owner
dismisses, is recorded but is not forecast error. _Avoid_: miss, run out.

**Shortfall floor**:
After a plan shortfall, the base-load forecast's daily total is held at
least at the actual base load of that cycle (the 24 hours before the next
cheap window opened), then eased back to the model over the following days.
_Avoid_: override, boost.

**Forecast trust bar**:
The measured standard the base-load forecast must meet before the owner can
rely on deficit sizing instead of charging to the cap every night. Over the
trailing 28 days of one evidence epoch there are at least ten occupied
differing cycles, no shadow shortfall and no real plan shortfall among the
differing cycles, and no unexplained step change in the forecast. A known
failure outranks too little evidence. Symmetric error is reported, split
between occupied and away days, but does not decide. Like the **Readiness
signal**, it is a recommendation to the owner, never a switch. (Decision:
2026-11-28, #791.)

**Differing cycle**:
A cheap-window cycle (one opening of the fixed cheap window to the next) in
which fill and deficit, decided from the same frozen inputs just before the
window opens, would buy more than 1 kWh apart. Only differing cycles test
the trust bar; on the others the two strategies plan alike. A cycle the
replay can't model (an export event, a planned V2L top-up, a daytime
purchase) is *unsupported*, not differing. _Avoid_: test day.

**Shadow shortfall**:
A simulated miss: replaying a cycle half-hour by half-hour on measured base
load and solar, the deficit decision imports more than 0.2 kWh more in
expensive slots than the fill decision would have. It blocks the trust bar
but is not a **Plan shortfall**: it never creates a shortfall floor, and it
can't be dismissed. The shadow decision is evidence only and never reaches
hardware. _Avoid_: shadow miss, virtual shortfall.

**Evidence epoch**:
The stretch of history the trust bar may judge. It starts when a base-load
history rebuild is verified, and a new one starts on any material change to
capacity, charge buffer, limits, min SoC or cap, or the forecast pipeline. A
cycle counts only when its decision and its whole measurement interval fall
inside one epoch.

**Car battery (V2L)**:
A slow refill *source for the house battery*, not a parallel battery. Energy
flows from the car through the **V2L charger** into the house battery only,
never directly to house loads or the grid. The V2L charge rate is a
calibration setting because rectifier temperature limits it. The car's
delivered energy is valued against the configured tariff less conversion
losses. Its role is peak-shaving: it covers heavy periods the house
battery can't. ha-spark never
switches V2L itself. It is unavailable when unplugged, and the planner may
*ask* for it by notification but never assumes it. The car has no HA
integration, so ha-spark does *not* read its SoC. Since #776 (0.43.1) the
planner does not plan on the car's energy: ha-spark tallies each session and
notifies the owner when the battery is forecast more than 1 kWh short, so
whether the car is used stays the owner's decision.
(Decisions: Q6+Q9+Q11, 2026-07-12; amended by #776, 2026-11-25.)

**V2L charger**:
The rectifier that carries the car's V2L energy into the house battery bank on
its DC side. ha-spark reads its power today; switching it and setting its rate
are not built yet (#49). Its current shares the battery-bank current limit with
the inverters' charging, but ha-spark doesn't subtract it yet. Its output voltage
is an owner-set ceiling that the plan never changes.
(Decision: #336, 2026-10-17.)
_Avoid_: PSU, rectifier (when meaning the role)

**Phone surface**:
How ha-spark reaches the household's phone: Home Assistant's Telegram bot
through HA `notify`. Inbound chat is not built: nothing reads HA telegram events yet, and
Telegram is out of scope for 1.1.0 chat (#621). HA holds the Telegram
credentials; ha-spark holds none.

**Readiness signal**:
A recommendation, never a gate. When Observe history clears a measured
bar (a clean multi-week backtest beating the incumbent setup, no simulated
guard breaches, improved forecast error), ha-spark *tells* the owner it makes
sense to enter Optimise. Changing the operating mode is always the owner's own
decision. (Decision: Q11, 2026-07-12.)

**Reservation**:
A named battery-energy target at a specific time, computed *backwards* from an
obligation (a flexibility event, or reaching the next cheap slot), with a
one-sentence reason. Reservations are how the merit-order planner looks ahead,
and every plan line must trace to one, to a price or to a named owner setting
(ADR-0002).
(Decision: Q8, 2026-07-12.)

**Flexibility event**:
A time-bound import or export event with a source: a window from an aggregator
(Axle) or a supplier session during which imported or exported energy earns an
event rate (about £1/kWh) or is free. It is modelled as price slots laid over
the tariff schedule, not as a separate planner concept or a control authority.
The planner responds to the prices, and ha-spark's own drivers write to the
hardware. (Decision: Q2 of the 2026-07-12 grilling session; direction and
source #720, 2026-11-18.)

**Export during events**:
The owner's durable, site-wide opt-in for every export flexibility event to
get an export supervision automatically, with the export ratings the owner
stored once. The admin who turned it on confirms each of those supervisions.
It is off by default and native-only. It adds no new way to export: each
automatic supervision passes the same checks as a manual one. Nobody needs to
be present for an export it supervises. It never takes up again an event whose
supervision the owner ended.
(Decision: #720, ADR-0013.)
_Avoid_: auto-export, export automation

**Import during events**:
The owner's site-wide switch for whether the planner turns import flexibility
events, from any source, into charge windows. It is on by default. It is a
planner gate only, so import adds no new write path or supervision.
Not built yet (#726).
(Decision: #720, ADR-0013.)

**SoC freshness**:
Whether a reported SoC can be believed *now*. An unchanged SoC is fresh while
its source is shown to be live (a sibling reading from the same source
reported recently) and the value has not stayed unchanged past a hard
ceiling. A frozen value from a live source is normal; a frozen source is not.
"Stale" means there is no evidence the source is live.
For pack SoC (see [SoC source](#soc-source)), freshness is judged only by the
SoC entity's own report time, never by a sibling reading (#968, D3).

**Battery calibration**:
Revising planner input estimates, such as effective capacity and charge
efficiency, from evidence in a household's own history. It is repeatable
rather than a one-time commissioning result: ha-spark may relearn an estimate
as the battery or its configuration changes.

**BMS measurement integrity**:
A reported SoC is believed only when the energy that flowed through the battery
since the last believed SoC can explain it. More broadly, whether the
battery-management system's reported SoC agrees with independent
evidence such as pack voltage and observed energy flow. A discrepancy is not,
by itself, evidence of battery degradation or capacity change. It can be a BMS
setting or calibration problem, as with nominally identical packs that are
configured differently.

**Calibration trust gate**:
The safeguard that stops ha-spark from automatically replacing capacity or
efficiency estimates while BMS measurement integrity is in doubt. It keeps the
last trusted estimate and shows the conflict to the owner instead of reading it
as degradation.

**Calibration lifecycle**:
Continuous relearning from qualifying local history once the calibration trust
gate is clear. ha-spark publishes the current estimate with its confidence and
evidence, and the owner may reset it to the prior taken from the spec sheet.
ha-spark never writes BMS settings.

**Learning authority**:
ha-spark may automatically feed a learned estimate that meets its confidence
bar into its own planner, which changes future plans. Learning never
reconfigures a BMS, inverter, or any other system ha-spark does not own. Those
systems' measurements are evidence, not configuration targets.

**Supply current limit**:
The site's maximum AC current in either the import or export direction. It is
distinct from the inverter's DC battery-current ceiling and from any stricter
DNO export limit.

**Inverter current limit**:
The maximum DC battery current an individual inverter can charge or discharge,
with a separate limit for each direction.

**Battery bank**:
A group of batteries operated as one energy store, with shared state of charge
and charge/discharge limits. Multiple inverters may connect to the same bank.

**Battery pack**:
One battery with its own battery-management system. A battery bank is one or
more packs operated as one store, such as packs wired in parallel.

**Pack telemetry**:
Readings of one battery pack, such as its reported SoC, voltage, current and
health, taken from Home Assistant entities the owner maps to that pack. Its
source is any BMS reader that publishes to Home Assistant; ha-spark never reads
a pack bus itself.

**Balancing charge**:
An opt-in overnight charge that aims for 100 % SoC and keeps charging current
available in the window for the BMS to finish its taper. The interval is based
on the last recorded full charge, or the first-seen date if none is on record.
(Decision: #905, 2026-12-13.)
_Avoid_: equalisation charge

**Full charge**:
A charge confirmed by sustained evidence that the battery bank has reached the
top of its charge. A single 100 % SoC reading is not enough. See
[how a full charge is recorded](ha_spark_addon/DOCS.md#balancing-charge).
(Decision: #905, 2026-12-13.)
_Avoid_: 100 % SoC as proof of a full charge

**Trusted pack**:
A battery pack whose pack telemetry is current, real data: its source reported
recently, its link and bus health are good where the owner maps them, and every
reading is a plain number within sane bounds. Trust covers the whole pack, never
single readings. It says nothing about whether the readings agree with the
inverter's bank SoC; that is BMS measurement integrity. Bank-level pack evidence
exists only while every pack in the bank is trusted, and a pack that is not
trusted does not by itself close the calibration trust gate.

**Cell safety check**:
The integration's watch on the highest cell of every mapped battery pack while a
bank charges. It backs up the battery's own management system and never replaces
it. It can only stop a charge, never start or raise one.
(Decision: #959, 2026-12-22; ADR-0019.)
_Avoid_: cell guard, cell limit, BMS protection

**Cell stop**:
What the **Cell safety check** does when a cell runs high or a pack goes silent:
the bank's charge current is held at 0 A until 5 minutes after that charge window
ends. Outside Optimise the check makes no cut itself.
(Decision: #959, 2026-12-22; ADR-0019.)
_Avoid_: cell cut-off, pause (nothing resumes inside the window)

<a name="soc-source"></a>

**SoC source**:
One of two separately reported readings for a battery bank: the inverter's
bank SoC, or the capacity-weighted SoC of its mapped packs when all are trusted.
Each source is judged by its own checks. A **Trusted pack** describes whether one
pack's data is current and sane; a SoC source is a reading for the bank.
Agreement is not evidence of BMS measurement integrity: the inverter shows
the packs' mean (#781).
(Decision: #968, 2026-12-13.)
_Avoid_: primary/backup SoC, pack SoC override

**Source in use**:
The one source that supplies the battery bank's SoC. Use the packs once they
have met the trust wait in ADR-0018; otherwise use the trusted inverter. If
neither qualifies, or disagreement blocks trust, the bank's SoC is untrusted.
(Decision: #968, 2026-12-13.)

**Battery-bank current limit**:
The maximum combined DC charge or discharge current a bank can accept or
supply across its connected inverters and any V2L charger, with a separate
limit for each direction.

**One-way charge efficiency**:
The share of the AC power drawn from the grid that reaches a bank as DC
charge, set per bank by the owner. Supply-guard and charge-command maths use
it to convert between AC and DC, so a clamped charge never draws more AC than
the charging allowance. It is distinct from the round-trip `charge_efficiency`
the planner uses for costs, and is never derived from it.
(Decision: #563, 2026-10-29.)
_Avoid_: charge efficiency (unqualified), round-trip efficiency (when meaning
this)

**Site export limit**:
The maximum combined grid-export power permitted at the household's grid
connection, including battery and solar output after house consumption. It is
the stricter of the DNO export permission and the export direction of the
supply current limit, and every consumer (planner, device bound, live checks)
uses this one value.
(Decision: #283, 2026-10-12.)

**Effective limit**:
The limit a device actually gets after every narrowing: each inverter's
owner-entered DC charge or discharge current capped by its driver's known
ceiling, and zero until its limits are confirmed; each bank's DC limits capped
by its inverters; and each grid connection's supply current and site export
limits. The add-on computes it from the validated site topology and never
trusts a computed limit from the integration.
(Decision: #533, 2026-10-29.)

**Limits source**:
Which limits a plan and its write path use: `legacy` (the flat settings read as
one inverter, one bank and one connection with no major loads), `native` (a
saved topology the live writer can follow), or `native (preview only)` (a saved
topology the live writer cannot follow, so it is displayed but drives no
hardware).
(Decision: #533, 2026-10-29.)

<a name="device-export-bound"></a>
**Device export bound**:
An export ceiling held and enforced by the inverter itself, covering its solar
and battery output together. It is either an export limit the owner or
installer has enabled, or the inverter's rated AC output when that is already
within the site export limit. ha-spark verifies it from the device and never
writes it. Scheduled battery export needs a verified bound on every
export-capable inverter, and those bounds must together stay within the site
export limit. On a natively connected inverter the bound is the owner-confirmed
rated output alone: it counts only for a validated device, stays tied to that
device's identity and gateway ownership claim, and is checked again just before
each export window is armed. An enabled export limit doesn't count there.
(Decision: #283, 2026-10-12; rated output added by #316, 2026-10-15; native
bound #563, 2026-10-29.)
_Avoid_: EPM (vendor term), export guard

**Export supervision**:
An owner's arming of one planned flexibility-event export on a natively
connected inverter, with each inverter's rated output confirmed. It is sent by
hand (`supervise_export`) or made automatically under **Export during events**. It covers that
event only and ends at the event's end, on a cancel, when the site leaves
Optimise or enters fallback or temporary manual control, on a trip or a lost device
export bound, or when the owner ends it. Without a live supervision a native
export is refused, and it never runs outside Optimise. It is not a hold, an
override or manual control.
(Decision: #563, 2026-10-29.)
_Avoid_: export approval, armed export (when meaning the owner's act)

**Export tripwire**:
The live check on a supervised export: two consecutive fresh whole-site grid
readings more than 200 W over the site export limit stop every export on that
connection. A missing or stale reading never cuts; it only warns and raises a
repair. PV-only export is never curtailed.

**Stop latch**:
The durable record, saved before any cleanup write, that an export event was
stopped by the tripwire. It lasts to the stopped export window's end, survives
restarts and Re-probes, and refuses that event as `tripped` even if the owner
confirms a new supervision. The `tripped` lifecycle transition produces an
abort notice about the stop, not verified cleanup.

**Stop pending**:
The export-record state `stop_pending`: the tripwire's stop is recorded, but
verified cleanup is still owed. It is not a live export permission or proof
that the inverter's export window is clear.

**Charging allocation**:
The charging power assigned to a bank and divided across its connected
inverters within device, bank and shared site limits. A V2L charger's current
comes out of the same bank allowance.

**Charging allowance**:
The supply guard's current AC ceiling for controlled charging at one grid
connection, after subtracting measured other load from the supply limit. It can
only lower the requested charge and never starts one.
(Decision: #533, 2026-10-29.)

**Supply guard**:
The safeguard that cuts controlled grid charging quickly when measured site
import exceeds the supply current limit, and restores it slowly once headroom
has held. It never raises charging above the requested target, and it applies
whenever charging is controlled, including temporary manual control. It runs
per grid connection in the companion integration on its own report-driven
loop. On an integration-owned site it takes the operating mode from the
integration's own authority store and lowers and restores charging itself,
capping only the owner's latest charge current during manual control; on an
add-on-owned
site it takes the mode from the add-on's authority mirror and only displays,
while the add-on's daemon guard does the writing. Both count losses with the
bank's one-way charge efficiency, and the daily budget of restores resets at
household-clock midnight.
(Decision: #165, 2026-10-11; integration guard #533, 2026-10-29; native writer
#563, 2026-10-29.)
_Avoid_: fuse guard, throttle

**Major load**:
A long-running household load of a kind notified to the DNO: an EV charger or
a heat pump (air conditioning counts as a heat pump, with heating and cooling
demands). Each device is declared separately with its demand. Short spikes
such as an induction hob or electric shower are not major loads; they stay in
base load.
(Decision: #365, 2026-10-18; the hob was dropped from #241.)
_Avoid_: big load, heavy appliance

**Major-load reserve**:
The site import the plan leaves unused in a slot: the larger of the biggest
major load and half of all major loads, counting only those neither running
nor expected to run. A plan that keeps its reserve is never near the supply
limit.
(Decision: #365, 2026-10-18.)
_Avoid_: comfortable headroom, headroom allowance

**Export ceiling**:
The maximum grid-export power for a slot, after applying the relevant site or
DNO limit and the power the battery and solar can supply once house load is
served.

**Export priority**:
During a paid flexibility event, export revenue ranks above discretionary
battery charging. It does not rank above house supply before or during the event.
It may spend the reservation that protects the household afterwards only when the
event pays more than buying that energy back.

**Household clock**:
The one wall-clock time zone that every local time in ha-spark refers to:
tariff slots, the local day, and every time written to an inverter. It is the
zone the owner configures. ha-spark *checks* Home Assistant's zone and the
inverter clock against it and never substitutes either for it.
(Decision: #155, 2026-09-28.)
_Avoid_: system time, HA time, local time (unqualified)

**Inverter clock**:
The inverter's own real-time clock, a bare wall-clock reading with no zone.
Inverter-resident windows fire on it, so it must agree with the household
clock before ha-spark trusts one. It drifts, and it can't be relied on to
change hour when the clocks change.
(Decision: #155, 2026-09-28.)
_Avoid_: RTC (in prose), inverter time

**Transport**:
How ha-spark reaches an inverter's controls: `legacy`, through the add-on and
a Home Assistant Modbus hub, or `native`, through the integration's own
connection to the inverter's gateway, as the only client on that gateway. Each
inverter has one, and the site's transports decide its authority owner.
(Decision: #563, 2026-10-29.)
_Avoid_: overlay (when meaning the transport choice), driver

**Gateway ownership claim**:
The owner's durable record that ha-spark's integration is the only client of
one inverter gateway, made when they connect a native inverter. While it isn't
held, the inverter is read-only: readings continue and writes are refused. It
is the owner's statement, not proof that no other client is connected.
(Decision: #563, 2026-10-29.)
_Avoid_: lock, lease

**Device validation**:
Whether a natively connected inverter may be written to: *validated* when its
identity is a supported model and firmware, its gateway doesn't cache, and its
gateway ownership claim is held; otherwise *read-only*, with the reason. A
read-only device still reports readings, and any read-only device keeps the
site out of Protect and Optimise.
(Decision: #563, 2026-10-29.)
_Avoid_: verified device (verification is a write's read-back)

**Stale schedule**:
An inverter-resident window that keeps firing after ha-spark has stopped
supervising it because ha-spark crashed, was powered off, or was uninstalled.
A restart doesn't count. A stale *charge* window is a harmless fallback,
because the house keeps charging cheaply. A stale *export* window is the costly
case: it repeats every day and, on a zero-export site, gives energy away
unpaid.
(Decision: #110, 2026-10-01.)
_Avoid_: orphaned force (that is the in-memory RC keep-alive's failure, not a
resident window's)

**Hold** — a period during which
ha-spark stops the house battery discharging so it never feeds the car. A
hold is caused by an Octopus dispatch, or by the car actively charging
(charging, boosting or delivering; *not* eco+ solar diversion) whether or not
a dispatch explains it. Unknown evidence cannot start a hold; a confirmed EV
hold needs five distinct, advancing fresh not-charging reports or explicit
handover to end. A dispatch hold ends on fresh evidence that no dispatch is
running (unless an add-on window still backs it, ADR-0016), at its last trusted
end time, or on explicit handover.
A verified charge window with fresh battery-direction evidence showing no
discharge can prevent a new EV hold, but cannot clear a confirmed one, except
through the window-start release. A dispatch
that starts inside that window starts no hold yet (#1029, a known gap). On an
integration-owned site in Optimise, the **window-start release** also ends an EV
or dispatch hold once the resident charge window opens and the plan needs a
charge in it (ADR-0020). A hold
outranks fallback charging and a flexibility-event export.
(Decisions: #170, 2026-10-04; #267, 2026-10-12; #1006, 2026-12-21.)
_Avoid_: dispatch hold (when meaning either cause), pause, block

**Fresh protection evidence**:
An EV, dispatch, or battery-direction observation whose source has reported
within its validated age limit. An unchanged cached Home Assistant state alone
does not establish freshness. An EV or dispatch report up to 12 hours old also
counts while a second entity the owner named for that source keeps reporting. On an
integration-owned site it never counts towards ending an EV hold; on an add-on-owned
site it does (ADR-0007).
(Decision: #267, 2026-10-12.)

**Operating mode**:
The scope of automatic hardware control authorised by the owner: Observe,
Protect, or Optimise. There is one operating mode for the whole site, covering
every inverter and battery bank. Data collection and eligible learning can
continue in all three modes and during manual control.
(Decision: #266, 2026-10-12.)

**Observe**:
An operating mode that gathers data, learns from eligible history, and previews
plans. ha-spark writes nothing by itself; on an integration-owned site, edits to the
native entities and a clock sync the owner asks for still reach the inverter.

**Protect**:
An operating mode that prevents the house battery feeding the car while
ordinary charging schedules remain under manual control. It owns the controls
needed to apply and release that protection, with optional clock-change sync.
It never starts fallback charging; the move from Optimise to Protect writes the
fallback charging schedule once, as the owner's starting schedule. The site's
authority owner provides it: the add-on daemon on an add-on-owned site, the integration on an
integration-owned site, where protection no longer depends on the add-on
running.

**Optimise**:
An operating mode that authorises the full automatic energy plan, subject to
safety checks. Settings and device definitions cannot grant this authority.

**Authority store**:
The durable record of the site's operating mode, authority epoch, transition,
manual control, holds and fallback state, and on an integration-owned site its
export supervisions too. It never belongs to Settings. It is kept by the site's
authority owner: the add-on's on an add-on-owned site, the integration's on an
integration-owned site, where the add-on's own store is retired. Only that
owner changes authority, on an owner's request. A missing or invalid
previously initialised store, or one that failed to save, means authority
unknown, with no hardware writes, until the owner confirms Observe. Every
install starts in Observe, and so does a store newly taken over in an
authority switch.
(Decision: #266, 2026-10-12; per-site authority owner #563, 2026-10-29.)

**Authority owner**:
The one process that holds a site's authority store and alone may write to
its hardware: the add-on or the integration. It follows from the site's
inverter transports. A site with any legacy inverter, or none, is add-on-owned;
a site whose every inverter is native is integration-owned. The change takes
effect only once both sides have completed the authority switch from Observe
with no holds. Until then the switch is pending and nothing writes. The other
side never writes, whatever it is told.
(Decision: #563, 2026-10-29.)
_Avoid_: owner (unqualified; that is the person), controller, master

**Settings document**:
The versioned record of the owner's non-secret configuration inputs. It belongs
to ha-spark, not the Supervisor, and each accepted change creates a new revision
shared with the secrets file. Defaults and derived values are not owner inputs.
A settings change never grants authority or changes the operating mode.
(Decision: #456, 2026-10-21.)

**Secrets file**:
The separate, access-restricted record of configuration credentials, committed
with the settings document as one revision. Readers learn only whether each
secret is set, never its value; leaving a secret out of a change preserves it.
(Decision: #456, 2026-10-21.)

**Configuration repair**:
The bootstrap-only state in which ha-spark cannot trust its saved configuration
and accepts only a valid configuration import to resume normal startup.
Protection and optimisation are suspended: no plan, hardware write, hold,
fallback charging schedule or operating-mode transition runs. Stored authority
is reported without changing it; it is not evidence of active protection.
(Decision: #456, 2026-10-21.)

**Temporary manual control**:
An explicit handover of the site's controls to the owner. It expires by
default and returns to the previous operating mode after current conditions
have been checked. A return to Optimise needs a fresh plan, or uses the
fallback charging schedule when the planner is unavailable; if its conditions
aren't met the site goes to Protect and the owner is told why. A return to
Protect leaves the owner's charging edits in place. The owner may instead
choose to resume explicitly. Battery-to-car protection may remain enabled,
retaining ownership of the controls it needs, and does so by default. Learning
may continue during the handover. The owner chooses its length: an hour, until
a set time on the household clock tomorrow, or until they resume. Its end never
replays an old plan. On an integration-owned site the
integration runs it, and the owner can also start and end it from Home
Assistant.
(Decision: #266, 2026-10-12; integration-owned sites #563, 2026-10-29.)

**Override**:
An owner instruction that the plan must obey until it ends: **Charge now**
(to a target battery level or until a set time, whichever comes first),
**Don't charge**, or **Keep battery** (no discharge). It exists only in
Optimise, where ha-spark keeps the controls and plans around it; it is not a
handover. Every override ends by itself, there is one at a time for the whole
site, and limits, the supply guard and an applicable hold all outrank it. While
the battery level is untrusted or the fallback charging schedule is in force,
it is suspended and its end time keeps running.
Not built yet (#1031).
(Decision: #255, 2026-10-12.)
_Avoid_: hold, pause, force, boost; manual control (that is the whole-site
handover)

**Fallback charging schedule**:
An owner-configured charging window and conservative limits that keep charging
in Optimise when automatic planning is unavailable or the reported SoC cannot
be trusted. None of its values depend on SoC, so an untrusted SoC does not
block it. It does not authorise scheduled battery export and remains
subordinate to applicable protection. A request is not proof that the inverter
accepted it; the schedule is in force only once read-back matches. It stays in
force until every cause has cleared and a fresh plan has been applied and read
back; recovery being *ready* does not end it. On an integration-owned site its
causes are lost contact with the add-on and untrusted SoC, its window is on the
household clock, and the owner sets a current per inverter with no default.
(Decision: #266, 2026-10-12; integration-owned sites #563, 2026-10-29.)
_Avoid_: Solis fallback

**Owner**:
A Home Assistant administrator acting for the household through ha-spark's
own page or its command line. A household can have several owners, and each
has the same standing. Only an owner can approve a config proposal, change the
operating mode or start an override.
(Decision: #278, 2026-10-12.)
_Avoid_: HA owner, admin user, the user

**Config proposal**:
A change to agent-editable settings that the agent has asked for and that
has not yet been applied. It is fixed once made. Only an owner's approval on
ha-spark's own page applies it, and approving it applies it at once. It expires
unapproved after 15 minutes or when the add-on restarts, and a newer proposal
from the same agent replaces it.
Not built; Post-1.0, #640.
(Decision: #278, 2026-10-12.)
_Avoid_: pending change, approval token

**Agent-editable setting**:
A household setting the owner has allowed the product agent to request
changing. That permission does not itself approve a particular change.
Not built; Post-1.0, #640.

**Replan request**:
A request for ha-spark to plan now instead of waiting for the next regular
planning time. It carries no authority: planning and any resulting change
happen exactly as the operating mode allows, and the regular schedule
continues. Requests come from the owner, from the agent, or from saving a
dated household fact. Requests that arrive close together are combined, and the agent's
requests are spaced out; the owner's are not. A request counts as the agent's
whenever the assistant chose to make it, wherever it was asked from.
(Decision: #269, 2026-10-12.)
_Avoid_: run plan, force replan, apply now

**Add-on session**:
The per-boot session of the add-on that its integration bearer token belongs to.
Both rotate when the add-on process restarts; configuration repair ending within
the same process does not start a new session.
(Decision: #472, 2026-10-24.)

**Control-loop tick**:
The time the add-on's scheduler loop last completed an iteration. It is absent
until the first iteration completes; a responsive HTTP listener alone is not
evidence that the control loop is alive.
(Decision: #472, 2026-10-24.)

**Add-on command**:
A request that ha-spark's add-on makes of the integration with the add-on's
authority, such as applying the plan or carrying an owner's request from
ha-spark's own page. The integration acts on it only when the integration
collected it from the add-on itself, during the current add-on session and
authority epoch. A Home Assistant service call never counts as one, whoever
makes it.
(Decision: #291, 2026-10-13.)
_Avoid_: add-on service call, Supervisor call

**Site snapshot**:
Everything the integration owns or measures that the add-on needs to plan and
to show the owner, handed over in one piece at one moment: the operating mode,
any manual control, holds, the supply guard's state, the battery's charge and
whether it is trusted, the limits, the major loads and the solar forecast. The
add-on believes only this, never Home Assistant's copy of the same values,
which anyone with access could overwrite. An old snapshot means the
integration is out of reach.
(Decision: #322, 2026-10-24.)
_Avoid_: integration entities (when meaning what the add-on reads), state sync

**Plan summary**:
What the add-on hands back for Home Assistant to show: the plan's headline
numbers, what it is doing now and what it does next, and any override. The
integration shows it as ha-spark's plan sensors; without the add-on they show
nothing rather than an old plan.
(Decision: #322, 2026-10-24.)
_Avoid_: published plan, plan push

**Device intent**:
What an add-on command asks one device to do, in device terms rather than
register values: an overnight charge window, a current limit, a dated export
window or a dated charge window for a daytime purchase. The integration decides
how to carry it out on that device, and reports back whether it landed: applied,
unchanged, deferred, refused, unverified or failed. A dated intent names a date
as well as a time. The integration programs it only when the device's clock-only
window will next fire inside the dated window; otherwise it is deferred.
(Decision: #323, 2026-10-15.)
_Avoid_: setpoint, register write (when meaning the request)

**API client**:
Another program, such as an AI agent or an automation, that an owner has
given its own named access to ha-spark. Each one has its own permission
level, the owner can take its access away by itself, and its requests are
recorded under its name. It asks ha-spark, never the devices: its requests
are never add-on commands and carry no authority of their own.
(Decision: #314, 2026-10-15.)
_Avoid_: integration, other add-on, API key

**Grid carbon intensity**:
The estimated or forecast carbon emitted per unit of grid electricity for the
owner's chosen region and half-hour. Picking a region only displays it; the
plan considers it only under **Charge when clean**, and it plays no part in
readiness. Past values are regional estimates, not metered actuals.
(Decisions: #305, 2026-10-14; #329, 2026-10-16.)

**Charge when clean**:
The owner's opt-in for carbon as a secondary planning objective, available
once a region is picked. Cost, including flexibility events, always comes
first: carbon only chooses between equal-price options, never costs a paid
export, event or cheaper charge, and never touches export, event or discharge
timing. Under it, an overnight charge that fits in less than the whole window
is placed in its cleanest stretch, and a **clean dispatch** may charge beyond
the plan. Without fresh carbon data the plan is exactly the cost-only plan.
(Decision: #329, 2026-10-16.)
_Avoid_: green mode, carbon optimisation, eco charging

**Free session**:
An Octopus period of free grid import: a booked Weekend Happy Hour or a Free
Electricity Session for an enrolled account. Reading a free session never books
it or changes the account. Free Electricity has no cap; a Happy Hour has its
own session allowance.

**Session allowance**:
The energy a booked Happy Hour can still provide: up to 16 kWh per booking,
less a fixed 10% margin, the forecast house load for that hour and grid import
already counted against it. Bookings never share their allowance. An unusable
cumulative import reading means ordinary tariff prices, not assumed free
energy. When the allowance runs out, the Happy Hour no longer fills or keeps
the battery full (ADR-0017). This is distinct from the supply guard's charging
allowance.

**Import-price overlay**:
The choice of one import-price offer for each slot, over the ordinary tariff.
Precedence is holds, Axle export events, negative explicit prices, Free
Electricity, then Happy Hour. A hold or Axle export event prevents a free
session overlay in that slot. A purchase names the winning offer and any offer
set aside.

**Daytime purchase**:
A named charge outside the overnight window, with its evidence, price and
reason. It can use a free session, an explicit dynamic price below the overnight
price, or a started dispatch half-hour at the off-peak rate. It charges towards
the target cap, except that a booked Happy Hour can fill to 100% and keep the
battery full on free grid import, even with no energy to buy (ADR-0017). The
next overnight purchase shrinks by the energy the battery gains or keeps, not
by an anticipated session. A purchase inside an EV or dispatch hold on a coarse-hold
inverter such as Solis remains a refused diagnostic naming the hold. It adds
no energy or cost benefit and sends no dated charge window. The one exception
is a started dispatch purchase under the owner's **hold handover** opt-in. A
purchase has no saving figure.

**Dispatch top-up**:
Charging the house battery during a daytime Octopus dispatch, at the off-peak
rate, with the energy it would otherwise need before the next overnight
window. It is a cost decision, independent of Charge when clean. The overnight
charge is never reduced in anticipation of a dispatch; only a dispatch that
happens tops up, and replanning shrinks the next overnight charge. On a
coarse-hold inverter such as Solis, an EV or dispatch hold refuses the daytime
purchase. The plan names the hold and leaves the overnight purchase unchanged,
unless the owner has opted in to the **hold handover**.
(Decision: #329, 2026-10-16; hold refusal #697; handover #769.)

**Hold handover**:
The owner's opt-in, off by default, letting a dispatch hold on a native Solis
inverter turn its power switch back on for a dispatch purchase's dated charge
window. The forced window keeps the battery charging while the car draws. The
switch goes on only after the window is armed and read back, and only in
Optimise. The hold **reclaims** the switch (turns it off again) two minutes
before the window ends, once trusted SoC is within 2 % of the window's target,
at once if SoC is untrusted, or when any condition goes, and before anything
changes the window. A reclaimed window is never handed over again. The
handover lives in memory only: a restart forgets it and the hold turns the
switch off. A failed reclaim is retried every check and raises a repair.
(Decision: #769, 2026-11-23; ADR-0015.)
_Avoid_: hold release (a handover keeps the hold), override

**Clean dispatch**:
A daytime dispatch whose forecast grid carbon intensity is lower than that of
the overnight slots tonight's charge would otherwise use. Under Charge when
clean it charges beyond the plan, up to the target cap less the day's
remaining forecast solar surplus. Missing or stale carbon data means not
clean.
(Decision: #329, 2026-10-16.)

**Setup**:
The guided process that takes a new household from install to a saved
configuration, ending in Observe. It is a process, not a place: once finished
it is gone, except to resume a half-saved run. The owner may choose to run it
again from Settings.
(Decision: #306, 2026-10-14.)
_Avoid_: onboarding screen, setup screen (for post-setup editing)

**Settings**:
Where the owner changes configuration after Setup. Changing a setting never
changes the operating mode.
(Decision: #306, 2026-10-14.)

**Battery savings**:
What the household's bills would have cost over a span with the same measured
house load and solar but no battery, minus what they did cost. Each half-hour
is priced at the import and export rates in force at the time; standing
charges are excluded. Estimated Axle earnings count as a credit in what the
bills did cost, and never in the no-battery cost. It credits the battery and
ha-spark's use of it together, not ha-spark alone.
(Decision: #309, 2026-10-14; amended 2026-10-18 to include Axle earnings.)
_Avoid_: ha-spark savings, money saved (unqualified)

**Free-session value**:
Energy imported in Happy Hour and Free Electricity sessions in the period,
multiplied by the import rate that would otherwise have applied to those slots.
In code, it is the sum of `free_import_kwh × import_rate` over priced slots.
Only the battery's extra free import,
`(free_import_kwh − no_battery_free_import_kwh) × import_rate`, is counted in
Battery savings, because both costs price free import at zero. Free import the
house would have drawn anyway contributes to neither cost. Free-session value
is shown beside Battery savings, never added to them.
(Decision: #833, 2026-12-03/04.)
_Avoid_: free savings, extra savings

**Coverage**:
The share of a span's half-hours that have trustworthy measurements (and, for
cost figures, captured rates). Statistics always state their coverage; load and
cost totals leave out missing half-hours, each flow totals its own measured
ones, and nothing is filled from a forecast.
(Decision: #309, 2026-10-14.)

**Energy ledger**:
The permanent half-hour record of measured household energy flows, derived
house load and base load, and the rates and import-session evidence captured
at slot close. Measurements carry their provenance; missing measurements
stay gaps, and historical rates are never repriced.
(Decision: #607, 2026-11-04.)

**Evening-plan forecast**:
The per-slot solar forecast (P10, P50 and P90 where available) for the next
household day used by the last plan issued before the overnight cheap window
started. It is kept for accuracy scoring, not as a replacement for measured
solar or the plan view's in-force forecast.
(Decision: #607, 2026-11-04.)

**Assistant**:
ha-spark's own chat on its page: an agent that reads the plan and the
household's state through the same tools as outside agents, and may record
household facts, ask for a replan or propose a settings change, as far as the
owner allows. It never changes a device. Each conversation belongs to one Home
Assistant user. Not built yet: it ships in 1.1.0 scoped by #621 — Ollama plus
the offline answer, default `read`, gated replan requests, no proposals, no
Telegram.
(Decision: #310, 2026-10-14; 0.50.0 scope: #621, 2026-12-03.)
_Avoid_: copilot, bot, chat agent

**Chat provider**:
The language model service the assistant uses. As shipped, one remote Ollama
instance with the deterministic parser as fallback; only one provider is used
at a time. Chat (1.1.0, #621) keeps that scope. An opt-in OpenAI-compatible
third-party provider is Post-1.0 (#630); choosing it would send the
conversation and its context out of the house.
(Decision: #310, 2026-10-14; 0.50.0 scope: #621, 2026-12-03.)
_Avoid_: LLM tier, cloud tier

**Offline answer**:
A reply from ha-spark's built-in parser when the chat provider can't answer.
It is always marked as such, and it never mixes with a part-finished assistant
reply.
(Decision: #310, 2026-10-14.)
_Avoid_: fallback reply
