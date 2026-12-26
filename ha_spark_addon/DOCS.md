# ha-spark

ha-spark plans battery charging for Home Assistant using your tariff, expected household load
and solar forecast. It runs locally and revises the plan each half-hour. Use this guide to
set up the site, check what the plan asked for and find out what the equipment did.

- [Installation and first plan](#installation)
- [Operating mode](#operating-mode)
- [Screens](#ingress-app)
- [Companion integration and native Solis](#companion-integration)
- [Settings and configuration](#settings-and-configuration)
- [Operations, data and API clients](#operations)

## Installation

1. In Home Assistant, open **Settings → Add-ons → Add-on Store → ⋮ → Repositories** and add
   `https://github.com/Kylevdm/ha-spark`.
2. Install **ha-spark**. Home Assistant builds the image locally, so allow a few minutes.
3. Start the add-on. The Supervisor **Configuration** tab holds only `log_level`.
   Use [Settings and configuration](#settings-and-configuration) for runtime settings.

## First plan

1. **Check the Log tab.** The startup `ha-spark health` report runs before the daemon, so it
   doesn't yet know the integration link. See [Health checks](#health-checks) for failures.
2. **Map your entities.** Run `ha-spark onboard` from a shell inside the add-on container
   (for example, `docker exec -it addon_<slug> sh` from the SSH add-on).
   It proposes mappings from Home Assistant and checks load history. Review each proposal;
   none is applied automatically. See [Entity mappings](#entity-mappings). Install the
   [companion integration](#companion-integration) if you want its entities, site topology,
   native Solis or native Solcast.

   | Option | Result |
   |---|---|
   | `--preset solis` | Fills unmatched fields from a reference Solis setup. Check them against your own entities. |
   | `--write` | Prints a secret-free YAML fragment and an import command. Save only the fenced YAML. Import replaces non-secret inputs, so merge with an export first to retain other settings. |
   | `--json` | Prints proposals as JSON without the load-history check output. |

3. **Build load history.** Set `consumption_energy_entity` to the statistic the forecast
   should read. If you need to rebuild history, `ha-spark backfill-load --list` lists candidates.
   `ha-spark backfill-load --from <entity_id>` copies one source to `ha_spark:house_load`.
   Or use [derived base load](#derived-base-load). To use the rebuilt history, point the
   forecast at `ha_spark:house_load` if it does not already read it.
4. **Test notifications.** After setting `notify_service`, run `ha-spark notify-test`. Check
   that the notice arrives; a successful command only confirms Home Assistant accepted it.
5. **Check the plan.** Open **ha-spark → Open Web UI → Plan** for the daemon's current plan,
   or use `ha-spark plan` for a read-only preview. On an integration-owned site the CLI preview
   has no native SoC; it also has no native Solcast forecast when native Solcast is configured.
   Use the app for the plan based on the integration's readings. See
   [Operating mode](#operating-mode) before requesting hardware control.

## Operating mode

The operating mode covers the whole site. **Only an owner changes it.** Use the admin-only
**Mode** screen or the owner CLI. Settings, presets, agents and API clients cannot change it.
The authority owner alone stores the mode and writes to hardware. Any legacy inverter, or no
inverter, means add-on ownership; all native inverters mean integration ownership, but only
after the [authority switch](#native-solis-setup-and-authority-switch) is verified by both sides.
**Unknown or pending authority, or a failed authority save, permits no writes.**

| Mode | What it authorises |
|---|---|
| **Observe** | Every install starts here. ha-spark collects data, learns and previews plans, and its automatic control writes nothing to hardware. On integration-owned sites you can still act yourself; see [Your own changes in Observe](#your-own-changes-in-observe). |
| **Protect** | On add-on-owned sites, only protection holds and enabled clock sync. On integration-owned sites, also supply-guard cuts and restores. Protect does not start automatic fallback or apply the plan. Leaving Optimise for Protect or Observe clears the export window and writes your fallback schedule to the inverter before the mode changes; it doesn't restore an earlier schedule. On an integration-owned site a move to Observe still completes, with no notice, if the fallback schedule is missing or refused. |
| **Optimise** | Runs the plan within the confirmed limits and write checks. Holds and the supply guard outrank the plan. Neither an invalid SoC nor the loss of the planner grants permission to export. See [fallback charging](#soc-integrity-and-fallback) and [native supervised export](#native-supervised-export). |

An invalid SoC blocks every SoC-derived write, not holds, authorised clock sync or eligible
fallback charging. The sole charge-edit exception is the owner's
[manual override of SoC trust](#owner-services-and-temporary-manual-control). Writes need
read-back; a settings or accepted-limits change between planning and writing blocks that tick's
writes, including holds and clock sync. The next tick replans. On an integration-owned site,
the add-on only sends device intents using current authority; it never writes directly.

### Your own changes in Observe

Observe stops ha-spark acting by itself. It doesn't lock the inverter. On an integration-owned
site two kinds of change that you ask for still reach it:

- **Edits to the native charge current, charge schedule and power switch entities.** These are
  real writes, whoever makes them, including an automation. Don't edit them to test Observe.
- **A clock sync** from `ha-spark solis sync-clock` or the clock-drift repair. This also works
  during manual control, but never with unknown authority, a stale authority epoch, a pending
  switch or a transition.

In Protect you can still edit the charge current and schedule, but not the power switch.

### Before enabling control

**Disable competing Home Assistant automations and other apps' schedules first.** Keep them disabled
while ha-spark owns those controls. Check `ha-spark health`, accepted limits, device validation
and protection evidence. Both active modes need confirmed inverter limits and usable topology.
On add-on-owned sites, they need exactly one supported inverter with validated protection,
a readable power switch, and EV status and battery direction configured. AlphaESS, unsupported
Solis models or firmware, and multi-inverter legacy configurations cannot leave Observe.
A topology shown as preview-only is not authority to control that topology. Do not enable
control for it; see [Site topology and limits](#site-topology-and-limits) for what the writer
actually uses. Native sites require validated devices, readable power switches and configured
protection evidence. Optimise also needs valid fallback and trusted SoC with no recovery in
progress. On native sites that means a live add-on session and one native SoC source per bank.
A bank shared by multiple native inverters cannot supply trusted SoC for Optimise.

**On a legacy Solis, write down the inverter's settings first:** the timed charge and discharge
currents, all three timed slots, work mode, power switch, and which automations were on. Optimise
overwrites the slots and currents, and ha-spark never restores your old values. Leave the inverter's
own timed charging on: it does the charging until Optimise replaces it. Compare the plan with what
your automations do while still in Observe. Then stay with the first Optimise plan: check that the
charge current and Slot 1 read back, and that charging starts and stops on your meter.

### Change or check the mode

**Mode → Change operating mode** explains each choice. On add-on-owned sites it lists unmet
conditions. On integration-owned sites the integration checks conditions when you ask. Protect
and Optimise require confirmation. With unknown authority use **Confirm Observe**; it writes
no hardware. A conflict reloads status but never retries your change. Refresh before retrying a
queued request. Check that the handover completes; acceptance is not confirmation that the
hardware changed.

**Moving to Observe releases a hold even if the car is still charging**, and the battery can then
feed the car. Stop the car charging first, unless you need Observe to stop an export. On an
integration-owned site, if that release fails, automatic retries wait until the car or dispatch has
finished. To try once more without waiting, request Observe again.

On an integration-owned site, a move from Optimise to Observe goes ahead even if the
[fallback charging](#soc-integrity-and-fallback) schedule is missing, its write is refused, or its
write fails during a [cell stop](#cell-safety-check). You get a notice with the reason. Check the inverter's own charging schedule then: ha-spark hasn't
restored it.

**Mode** shows the mode in force and its authority owner first. Below are any manual session,
battery holds, planned export and active supervisions. **Details** at the foot shows the progress
and failing steps of a mode change. Use [Native supervised export](#native-supervised-export) to
arm or stop an export.

From the add-on shell or standalone CLI, use `ha-spark mode show`,
`ha-spark mode set observe|protect|optimise` (choose one), or `ha-spark mode confirm-observe`.
The running daemon handles requests, forwarding them to the integration on native sites.

On integration-owned sites in Protect or Optimise, choose **Take manual control…** on the
**Mode** screen. Review the end time before confirming. The morning option uses the next
configured end time on the household clock, which can be today. If it changes before you confirm,
manual control does not start; review the new end time and confirm again. Car protection stays on
unless you turn it off for the session. To end early, choose **Resume automatic control now**.

At the shell, `ha-spark mode manual --duration one_hour|until_tomorrow|until_resumed` (choose one)
shows the preview and asks for confirmation. Use `--yes` to skip the prompt, not the preview.
Use `ha-spark mode resume` to end the session early. See [Owner services and temporary manual
control](#owner-services-and-temporary-manual-control) for the integration settings and safeguards.

## Ingress app

Open **ha-spark → Open Web UI** in Home Assistant. The app has six screens:
**Home**, **Plan**, **Activity**, **Mode**, **Statistics** and **Settings**. It
opens on Home, a reload keeps the screen you were on, and it follows your
device's light or dark setting. The menu is at the side in a wide window, and in
two rows across the top below 900 pixels.

The app is available only through Home Assistant ingress, and only to administrators. **This needs
Supervisor 2026.10.2 or later:** an older Supervisor hides the app from other users but doesn't stop
them opening it. After an administrator loses that role, a session they already have open can keep
its access until it expires.

The menu shows the operating mode and fallback state on every screen. A warning
above the content says in words when a mode change is in progress, fallback
charging is active (and why), writes are blocked, or the daemon isn't running.
If the status can't be read, the mode and fallback state are hidden until
**Refresh status** works.

### Home

The battery's charge is at the top when it is trusted, with a ring that marks the
minimum SoC and the plan's target. Otherwise Home shows only the reason it isn't
trusted, and hides the plan's figures. The target is left out while the plan isn't
applied or fallback charging is active.

**Now**, **Next** and **Later** say what the plan is doing and the two changes after
it, on the household clock; Later is left out when no second change is known. In
Observe they describe a plan that is only simulated. They are greyed, under "The last
plan is shown, but nothing is being applied right now", when the operating mode is
unknown, its record could not be saved, the switch of authority owner isn't finished,
or the integration is out of touch on an integration-owned site. During fallback
charging, Now says so and the plan's own action is marked **Paused**. **Computed at**
is when the plan was made.

Under them are two charts from the Plan screen, from now to the end of the plan:
**What ha-spark plans** and **Battery**, its SoC forecast. They are muted and marked
**Not applied** or **Paused** when the plan isn't running. While SoC isn't trusted the
first shows only holds and the second only the reason. "Charts unavailable" means that
the plan couldn't be read, or didn't match the rows above; the rest of Home still works,
and **Refresh** reads it again.

Each mapped bank has a line for its [cell safety check](#cell-safety-check). A bank
that needs attention, such as one whose charging is stopped, shows as a warning
directly under the charge.

Below them, Home shows the integration link (integration-owned sites) and any
read-only device with its reason. On integration-owned sites with
[pack telemetry](#pack-telemetry) mapped, it names the SoC source in use and lists
each battery pack with its trust, SoC, current and cell voltages; an untrusted pack
shows its reason and how old its last report is. Pack rows appear only while the
integration link is connected, like the native SoC figure.

**Battery savings** shows this week (from Monday), this month and since the ledger began,
with coverage and any estimated Axle earnings. Do not add the Free sessions figure to it.
See [Battery savings](#battery-savings).

Below the savings table, Home names any configured sensor that recorded no
value for the latest complete household day whose fill has had time to run
(usually yesterday). A recorded zero counts. `ha-spark health` names the
setting and Home Assistant entity too: statistics and savings may be incomplete,
and history can be refilled for about ten days.

Status refreshes every minute while the tab is visible. If it can't be read,
Home says so instead of showing old values. **Refresh** reloads everything,
including the savings.

### Plan view

**Plan** opens with the plan in one sentence, then the mode, the fallback state and when the plan
was computed. In **Why this plan**, read **Answer** for the charge target, **Timeline** for
reasons in order, or **Ledger** for the limits and full explanation. **Forecast for this plan**
compares the plan's cost with no-battery cost and shows any export revenue. These aren't measured
savings.

Five cards show the plan on the household clock, from now to its end:

| Card | Shows |
|---|---|
| **What ha-spark plans** | Each charge, hold, export and skipped export as a block with its word |
| **Battery** | The SoC forecast, with the figure now and the highest one, the minimum and the target |
| **Prices** | The import price, and the export price when there is one. A tariff with many prices gets a column for each half-hour |
| **Solar and house use** | Solar after adjustment (shaded) and before it (dashed), and house use |
| **Grid carbon** | The NESO forecast for your region |

Tap a card, or use the arrow keys on it, to choose a half-hour: a line marks it on every card and
its numbers appear under the card you used. Select a plan line under the first card to mark its
span. Daytime purchases appear with evidence, price and
reason, including refusals. See [Daytime cheap and free charging](#daytime-cheap-and-free-charging)
for when the plan can act on one. The [balancing charge](#balancing-charge) line explains why
it's due, even when there's no energy to buy.

Untrusted SoC hides SoC-dependent figures, costs and charge, export and skip actions, even for an
older plan; the first card then shows only holds and says so. A daily model has no half-hour cards. Before the first plan, it says **no plan yet**.

#### Today so far

**Today so far**, beside **From now**, shows what was recorded from midnight until the plan was
made. It compares today's solar with what was forecast. The forecast is the value the plan was using before each half-hour
began, not a forecast revised afterwards. Measured solar comes from the
`derive_solar_generation_entity` statistic, and appears only when Home Assistant
has five-minute statistics for that entity; otherwise the card says measured
solar isn't available and why. Half-hours without a trustworthy measurement are
left blank.

The Battery card compares two SoC traces. **Overnight plan** (dashed) is what the
last plan made before midnight expected for the day; later replans don't change
it. **Actual** (solid) uses trusted readings only. Half-hours without both are
left blank. After an add-on restart, the overnight trace
for the rest of that day is blank.

#### Replan

**Replan** asks for a fresh plan, like `ha-spark run --once`. The mode still gates writes.
Requests close together can combine. Each is recorded under your Home Assistant user. The
plan view refreshes when the request finishes.

The button is at the foot of the screen. When the request finishes, a card at the top says what
happened:

| Card | Meaning |
|---|---|
| **Applied and read back** | Every action was confirmed on the devices |
| **Computed only** | The site was in Observe, so nothing was written |
| **Combined with a queued request** | Your request joined one already waiting; the card says whether that one was applied |
| **Not applied** | An action was refused, or not every action was confirmed. An unchanged setting that was skipped, not read back, counts as not confirmed |
| **Still pending** | No reply yet; reload the plan rather than press again |

The card stays until you dismiss it or replan again. Replan is disabled while
the daemon isn't running or the configuration needs repair.

#### Grid carbon

Set `carbon_region` (unset by default, IDs 1 to 17) from the link on **Plan** to display the
NESO forecast. Find your region at
<https://carbonintensity.org.uk/>. ha-spark sends no postcode or location. With no region
selected, it makes no requests. Clearing the region turns the strip off.

It refreshes every 30 minutes, marks past periods **estimated** (in **Today so far**), and warns when the cache is
more than two hours old. Gaps remain blank. If the cached forecast no longer covers the current
half-hour, the strip shows unavailable. Carbon is display only; it changes neither the plan
nor readiness. Data: [NESO Carbon Intensity API, CC BY 4.0](https://github.com/carbon-intensity/terms/).

### Activity

**Older** and **Newer** step by household day. The counts and the
[overnight and actual SoC](#today-so-far) strip stay at the top, beside the list in a wide
window. The list runs newest first under **Evening**, **Afternoon**, **Morning** and **Night**,
with the filters always visible; each entry sits in the part of the day where it starts, and an
export window sits at its latest step.

Neighbouring half-hours with the same ask are one **Planned** entry with a start and an end that
opens to its half-hours; a changed current, mode, hold or export, or a missing half-hour, splits
it. **Planned** is the plan's ask at the half-hour start, not a device result, and replanning
doesn't rewrite it. In Observe a planned entry says ha-spark wrote nothing by itself; the
owner's own edits still reach the inverter. **Recorded** entries are what happened: mode
changes, native export windows and command results, and add-on notification types and times
(not messages). An Axle event is recorded when it is accepted, so it can be listed before it
starts. Native mode changes show when the add-on saw them, not who asked. Half-hour
asks, Axle events and other activity can be unavailable independently.

`activity_retention` defaults to blank (keep everything). Set 1 to 9999 followed by `d`, `m`
or `y` for days, calendar months or years, e.g. `ha-spark config set activity_retention=90d`.
Cleanup at startup and daily uses the household clock. It permanently deletes older mode changes,
export windows, command results and notices, not half-hour asks or Axle events.

### Statistics screen

Choose **Day**, **Week**, **Month**, **Year** or **All time**. **Previous** and **Next** step
by that period on the household clock. In Day, choose **Hourly** or **Half-hourly**. The
largest figure is **Battery savings** for the period with its **cost** coverage; a missing
figure reads **unavailable**, and a dash means unavailable, not zero. The other totals follow
as rows, then the chart. **Show** picks the chart's series. Select a bar for its numbers, and
**Open this period** moves to that day or month. In Half-hourly, **Half-hour audit** holds the
captured rates, session credit and cost inputs for each bucket; with daily bars, **Daily usage**
lists each day's figures. **Grid import provenance**, **Forecast accuracy**,
**Meter reconciliation** and **Axle** disclose their details; each can be unavailable on its own.
Markers show gaps (G), statistics fill (F), distributed (D), lower-resolution (H) and
unpriced (U) data. See [Statistics](#statistics) for what the figures count.

### Settings screen

Open a section in **Settings** to edit Planning, Tariff, Solar and forecast, Household,
Notifications, Data sources or Display. In a wide window the section list sits beside the open
section, with **Household facts** open from the start; on a phone you pick a section from the list
and go back with **‹ All settings**. Device settings belong in the companion integration’s
options. Carbon region is on **Plan**. Use the [owner CLI](#owner-cli) for settings that aren’t
shown, including service addresses and safety thresholds.

**Save** changes only the fields you edited. If settings changed elsewhere first, review your
edits against the saved values before choosing whether to save again. Key fields show only
whether a key is set: leave the box blank to keep it, or confirm **Clear…** and then save. If a
save needs a restart, the sections show the running values and disable editing until you restart
the add-on in Home Assistant.

- **Household facts** lets you add or undo [context facts](#context-facts) and remove past ones.
- **Display → Date format** (`date_format`) changes only how dates are shown: `16-01-2026`
  (`dmy_dash`, default), `16/01/2026` (`dmy_slash`), `2026-01-16` (`iso`) or `Friday 16 January`
  (`long`, adds a year for other years).
- **Meter history** shows the stored Octopus reading range and lets an owner [pull now](#meter-history) or [repair data](#repair-data).

## Companion integration

Install the integration for topology, supply-guard monitoring, native Solis, native Solcast
or ha-spark entities in Home Assistant. It is not needed for a read-only standalone preview.

1. In HACS → **Custom repositories**, add `https://github.com/Kylevdm/ha-spark` as an **Integration**.
2. Download **ha-spark** and restart Home Assistant.
3. With the add-on running, open **Settings → Devices & services** and accept the discovered
   **ha-spark** integration. There is no manual host, port or token form. Standalone installs
   do not announce an integration. An add-on restart reconnects without another confirmation.
4. Open **Options → Site topology and limits** to describe the site. Installing the integration
   does not change the operating mode. If Home Assistant added a numeric suffix to an entity ID,
   free the desired ID in **Settings → Devices & services → Entities** and rename the new entity.
   Check dashboards and automations after renaming.

### Entities

These are the initial entity ids; you can rename them in Home Assistant.

| Entity | Entity id | Notes |
|---|---|---|
| Charge needed | `sensor.ha_spark_charge_needed_kwh` | kWh; SoC-derived |
| Target SoC | `sensor.ha_spark_target_soc` | %; SoC-derived |
| Forecast load | `sensor.ha_spark_forecast_load_kwh` | kWh |
| Solar forecast | `sensor.ha_spark_solar_forecast_kwh` | kWh; the plan's effective solar |
| Deficit | `sensor.ha_spark_deficit_kwh` | kWh; SoC-derived |
| Plan status | `sensor.ha_spark_plan_status` | Current action: `hold`, `export`, `charge` or `idle` |
| Last run | `sensor.ha_spark_last_run` | Last plan time; retained across disconnection and Home Assistant restarts |
| Planned cost | `sensor.ha_spark_planned_cost` | GBP; SoC-derived |
| Baseline cost | `sensor.ha_spark_baseline_cost` | GBP; SoC-derived |
| V2L energy | `sensor.ha_spark_v2l_energy_kwh` | Session kWh; total increasing |
| V2L net saving | `sensor.ha_spark_v2l_net_saving_gbp` | Session GBP; no long-term statistics; avoided cost, refill cost and peak power attributes |
| Next planned change | `sensor.ha_spark_next_planned_change` | Timestamp; action and reason attributes |
| Add-on connected | `binary_sensor.ha_spark_add_on_connected` | Connectivity; last counted heartbeat attribute |
| Operating mode | `sensor.ha_spark_operating_mode` | Read-only mirror; Observe, Protect, Optimise, Activating, Switching to Observe or Authority unknown |
| Fallback active | `binary_sensor.ha_spark_fallback_active` | Read-only mirror; causes attribute |
| EV hold | `binary_sensor.ha_spark_ev_hold` | Read-only mirror; cause attribute |
| Dispatch hold | `binary_sensor.ha_spark_dispatch_hold` | Read-only mirror; cause and trusted end attributes |
| Supply guard limiting | `binary_sensor.ha_spark_supply_guard_limiting` | Problem; on while the integration's supply guard holds a cut |
| Charging allowance | `sensor.ha_spark_charging_allowance` | kW; diagnostic; total of the guards in force, `unknown` when none is limiting |
| Guard restores left today | `sensor.ha_spark_guard_restores_left_today` | Diagnostic, disabled by default; fewest restores left on any connection |

**Plan status** shows intent, not read-back. Its attributes include reason, model, strategy,
SoC trust and any export SoC need and time. Untrusted SoC hides plan reasons and export SoC need
but leaves actions, times and the trust warning. SoC-derived sensors become unavailable; V2L
sensors are unavailable without a valid tally. **Next planned change** is unknown if none is due.

The integration polls every 30 seconds. **Add-on connected** goes off after 120 seconds without
a counted heartbeat (compatible version, accepted session and recent control-loop tick). A
rejected token, session change or version skew ends it immediately, without transferring
authority. Plan sensors become unavailable, except **Last run** retains the last plan time.
Guard sensors need a saved topology but not the add-on link. Native authority entities also
use local state without the add-on. Losing contact in Optimise can trigger native fallback.
See [Integration and ingress connections](#integration-and-ingress-connections) for version skew.

Native inverter devices also expose PV, meter, consumption and battery telemetry, inverter
clock and grid-charge permission. The gateway exposes connectivity, ownership claim and caching.
A bank with one native SoC source exposes **SoC** and **SoC trust**: Trusted, Untrusted or
Recovering. **SoC** always shows the inverter's own reading, so its history keeps its meaning;
with [pack telemetry](#pack-telemetry) mapped, **SoC trust** gains a `source` attribute
(`packs` or `inverter`, empty while no source is trusted) and its reason can be `disagreement`.
**Charge current**, **Discharge current**, **Slot 1 charge start/end**, **Slot 1
discharge start/end** and **Power switch** follow the
[owner edit rules](#owner-services-and-temporary-manual-control).
Use matching start and end times of `00:00` to disable a schedule half; otherwise use different
whole-minute times. ha-spark does not turn on the inverter's grid-charge permission.

Use native lifetime totals for the Energy dashboard. Zero, falling or implausibly rising totals
show as unavailable. Previous-period sensors are disabled by default and have no long-term
statistics. If Home Assistant reports an old state-class repair for one, use **Developer tools →
Statistics** to remove its obsolete long-term data.

### Native Solcast

The integration can fetch Solcast itself, so the add-on no longer has to read
another integration's forecast entities. Without a saved Solcast key everything
below is off and the legacy entity path is unchanged.

- **Add or replace the key.** Open **Settings → Devices & services**, select
  **ha-spark**, then **Reconfigure**. Turn off other Solcast pollers before saving. The flow
  checks the key, finds your rooftop
  sites (up to two) and saves their resource ids. Entering an empty key asks for
  confirmation before removing native Solcast. A key Solcast rejects raises
  Home Assistant's reauthentication prompt.
- **Daily call limit.** **Options → Solcast daily allowance** sets the account
  allowance: 10 calls per UTC day by default, or 50 for a legacy account. The
  key itself stays in the config entry and is never copied to the add-on. The
  same **Options** menu also opens **Site topology and limits**.
- **Quota and polling.** Every Solcast request, including key checks and retries,
  is counted and persisted before it is sent. The count survives restarts and
  resets at 00:00 UTC. A restart reuses the saved forecast and makes no call. One
  poll is reserved daily for 20 minutes before the charge window, at 20:40 on the household clock
  until the add-on has reported a window start. The remaining polls are spread
  from sunrise to sunset. A busy reply is retried a bounded number of times
  within the quota; a rejected key is not retried. Once Solcast reports the daily
  quota spent, polling stops until 00:00 UTC. The last good forecast is kept
  across restarts.
- **What you see.** The **Solcast** device has *Forecast today* and *Forecast
  tomorrow* in kWh at P50, with the P10 and P90 day totals as attributes, plus
  diagnostic *Last fetch* and *API calls used* sensors
  (`sensor.ha_spark_forecast_today`, `sensor.ha_spark_forecast_tomorrow`,
  `sensor.ha_spark_last_fetch`, `sensor.ha_spark_api_calls_used`). The P50 is
  the state; there is no `estimate` attribute. *API calls used* counts only
  ha-spark's own calls, not another Solcast client on the same account. Select
  ha-spark's forecast in the Energy dashboard's solar forecast setting. The
  diagnostics download shows Solcast status, quota and fetch age with the key
  and resource ids redacted.
- **What the add-on does.** Once the integration reports Solcast as configured,
  the add-on plans from the snapshot's forecast and never reads
  `solar_today_entity` or `solar_tomorrow_entity`. `solar_percentile` picks P10,
  P50 or P90 from the raw, undampened values, and `solar_haircut_k` still
  applies. A missing, incomplete or older-than-36-hours forecast counts as zero
  solar, which oversizes the charge rather than undersizing it. `ha-spark health`
  reports the solar source and the native forecast's status and age.
- **Same-day Axle export.** A today-dated daytime slot is admitted only when
  fresh native P90 evidence shows that the fixed discharge command plus that
  slot's P90 solar stays within the DNO and supply limits. The check gives no
  credit for house load and uses P90 without the haircut. Without fresh evidence
  the existing daylight refusal applies. Today's solar never funds an event slot.

Known limitations: native Solcast needs a household time zone whose UTC offset
is a whole number of half-hours (otherwise native solar counts as zero).

### Native Solis setup and authority switch

Follow the [migration and rollback runbook](../docs/runbooks/solis-native-migration.md) if
moving an existing site. **Stop at any failed verification**, in Observe or the visible pending
state. Never edit authority files or restore a retired authority file, even during rollback.

1. Finish a verified handover to Observe with no holds, manual session or transition. Keep both
   the add-on and the integration running. Both need API version 4 or later for the switch.
2. Disconnect every other gateway client. Remove the legacy overlay, restart Home Assistant,
   and explicitly clear `solis_control_hub` in the add-on settings. Never connect the native
   client alongside the overlay or any other Modbus client.
3. In **Options → Site topology and limits → Inverters**, choose native transport and Solis.
   Enter `gateway_host`, `gateway_port` (default 502, 1 to 65535) and `gateway_unit_id` (default 1,
   1 to 247). Confirm the inverter limits, complete **Connect native Solis**, and save the
   topology. The probe checks identity and caching; the save records your gateway ownership
   claim. The claim is your statement, not proof that no other client is connected.
4. Check device validation and repairs. Unknown identity, unsupported firmware, caching,
   an unreachable gateway or a missing claim makes the device read-only. Disable gateway
   storage caching before Re-probing. The `modbus_hub_conflict` reason means Home Assistant's
   Modbus integration has a connection on the same host and port, or its connections cannot
   be read. Matching is case-insensitive, not a hostname lookup. Third-party clients are
   **not detected**; disconnecting them remains mandatory.
5. Wait for the authority switch to settle in Observe. See [Health checks](#health-checks).
   A refused or unfinished switch is not a handover. Do not attempt to use device controls
   while a transition is pending; retry only once it settles.
6. Configure [native protection evidence](#native-protection-evidence), the
   [fallback schedule](#native-fallback-schedule) and the native SoC trust
   policy. Check health, limits and repairs in Observe before requesting an active mode.

**Before removing the integration**, while the car isn't charging:

1. Call `ha_spark.set_observe` and check that the **Mode** screen shows Observe with nothing pending.
   Disabling the integration tries the same handover only once, and leaves a hold in place unless
   the car or dispatch has clearly finished.
2. Check the power switch and every timed window at the inverter. Observe keeps a discharge window
   that you set during manual control.

Removal itself can't write to the inverter, so whatever is set stays. A hold can leave the power
switch Off, and the inverter then stays idle until you turn it On. A
[dispatch purchase handover](#daytime-cheap-and-free-charging) can leave it On, and the battery can
then feed the car. A timed charge or discharge window repeats every day until you clear it. After any
export the timed discharge current stays at 62.5 A, so check it before you set a discharge window. If you
see **ha-spark handover incomplete**, put these right with the inverter's own controls. Seeing no
notice doesn't prove that the handover worked.

#### Owner services and temporary manual control

| Home Assistant action (`ha_spark` domain) | Purpose |
|---|---|
| `set_observe` | Request verified handover to Observe. |
| `start_manual_control` | Take temporary control from Protect or Optimise. |
| `resume_control` | End manual control using current conditions, never an old plan. |
| `reprobe` | Re-probe identity and caching for `inverter_id`. Does not clear a stop latch. |
| `set_export_during_events` | Set `enabled`; see [Export during events](#export-during-events). |
| `commands_pending` | Prompt an authenticated fetch from the add-on. Accepts no command data and grants no authority. |

Use a non-system Home Assistant administrator for owner actions. These controls apply on
integration-owned sites; no Home Assistant action enters Protect or Optimise or supplies a plan.

Start with `duration: one_hour` (default), `until_tomorrow` or `until_resumed`. The protection
hold keeps the power switch by default (`keep_protection: true`). **Options → Manual control
deadline** sets `manual_until_time` (default `07:00`) and `household_time_zone` (default
`Europe/London`). `until_tomorrow`
means the next occurrence of that household-clock time, not an edit to an existing deadline.
Starting `until_tomorrow` from the add-on needs integration 0.49.0 or later; with an older one the
add-on refuses it.
Starting manual control cancels native export. Resuming Optimise needs a fresh verified plan
or fallback; resuming Protect leaves charging edits in place.

**Returning to Optimise.** ha-spark checks the conditions when the session ends. If they aren't
met, the site goes to Protect, your charge settings stay as they are, and one notice says what is
missing. It stays in Protect until you choose Optimise again.

- If you took control in Protect and chose to return to Optimise, everything a direct change to
  Optimise needs is checked, both when you choose it and when the session ends. One failed inverter
  reading at that moment, or restarting Home Assistant across the end time, leaves you in Protect.
- If you took control in Optimise, it needs only protection evidence, confirmed inverter limits and
  a valid fallback charging schedule. If the add-on is stopped or SoC is untrusted, the site still
  returns to Optimise, which starts fallback charging as usual. If you switched the inverter's grid
  charging off during the session, switch it back on: Optimise can't charge from the grid without it.

**Manual override of SoC trust.** Start with `keep_protection: false` and
`override_soc_trust: true` to make your own charge current and window edits when SoC is
untrusted. BMS, device, site and bank limits, the supply guard and read-back still apply.
The guard restores at most your latest current, only on inverters you edited in this session.
It cannot restore a current set elsewhere or before a Home Assistant restart until you set it
again. Discharge edits are not
SoC-gated. The exception ends with the manual session and does not grant the planner permission
or enable fallback charging or dated windows in manual control.

Charge controls are editable only when the mode allows it. Discharge controls need a manual
session, and the power switch must be handed over by protection. Available entities are not
permission to write. Do not use manual control to run a supervised export.

CLI: `ha-spark mode manual` accepts `--duration one_hour|until_tomorrow|until_resumed` and
`--no-keep-protection`. End with `ha-spark mode resume`. To set `override_soc_trust`, use the
Home Assistant action.

#### Native fallback schedule

**Options → Native fallback schedule** asks for a cheap household-clock window (`window_start`,
`window_end`, HH:MM) and `current_<inverter_id>` for each native inverter. There is no default
current. The effective inverter, bank and site limits, one-way charge efficiency and 62.5 A
register ceiling all apply. Accepted currents round down to whole amps. Clear all fields only
in Observe or Protect with no active fallback or transition. Use different start and end times
and a current of at least 1 A.
Optimise also needs fresh evidence that the inverter permits grid charging. On Home Assistant
restart, normal native planning and automatic fallback wait for a two-minute grace after hold
reconciliation.

**Options → Native SoC trust policy** applies to successful inverter reads, not the add-on's HA
entity mappings. Saving restarts recovery progress. `soc_max_report_age_minutes` also caps the
freshness limit of every mapped [pack telemetry](#pack-telemetry) pack, on save and at read
time, so a pack is never trusted on an older report than the inverter would be.

| Setting | Default | What it does |
|---|---|---|
| `soc_max_report_age_minutes` | 10 | Maximum age of a native SoC read, over 0 and at most 1440 minutes. |
| `soc_failure_threshold` | 3 | Failed observations needed for fallback, counted at most once a minute; integer 1 to 1440. |
| `soc_recovery_minutes` | 10 | Continuous passing, advancing observations before recovery is ready; integer 1 to 1440 minutes. |

Native SoC is checked against battery energy flow with a two-percentage-point margin. A bad read
may retain the last good value until it ages out; lost device validation fails immediately.
See [SoC integrity and fallback](#soc-integrity-and-fallback) for triggers and recovery.

#### Pack telemetry

**Options → Pack telemetry** maps the battery's packs as a second SoC source, on
integration-owned sites only. It is offered when the topology has a native inverter and saves
on its own, without changing the site topology or its revision. Add-on-owned sites and banks
with no mapped packs behave exactly as before.

- **bms-flux preset** lists the bms-flux packs Home Assistant reports but ha-spark hasn't
  mapped. Select the packs that belong to each battery bank, review the suggested entities and
  enter each pack's full capacity. The preset needs bms-flux's reported SoC sensor to have
  `force_update` on (bms-flux 0.1.3 or later; the [cell safety check](#cell-safety-check) needs 0.1.5): without it a resting pack's report time stops
  advancing, the pack goes stale and the inverter leads, as before.
- **Add or edit a pack manually** maps any BMS reader: an id, SoC (%), voltage (V) and current
  (A) entities, the current's sign convention, full capacity in Ah (over 0 and at most 2000),
  a per-pack SoC freshness limit (10 to 86400 seconds; the preset proposes 60) and, optionally,
  highest and lowest cell voltage entities, a link entity with its good value, and problem
  entities. Map every pack's highest cell voltage to get the
  [cell safety check](#cell-safety-check); the lowest is only for its gap summary. An entity
  mapped twice, or a pack in two banks, fails validation. At the bank level, an optional bus
  problem entity and finding entities can be mapped.
- **Clear the mapping** removes every pack. Any change to the mapping restarts the packs'
  recovery wait below.

A pack is trusted when its SoC report is fresh within the lesser of its own limit and
`soc_max_report_age_minutes`, its link (when mapped) is good, the bank's bus reports no problem,
and every mapped reading is numeric and sane. A pack whose mapped entity disappears from Home
Assistant is untrusted as no reading, not a bad value. The bank uses the packs' capacity-weighted
mean
SoC once every mapped pack has been trusted at each minute tick for `soc_recovery_minutes`
without a gap; until then it uses the trusted inverter, and if neither qualifies the bank's SoC
is untrusted and today's rules apply. If both sources are trusted and the inverter differs from
the packs' plain mean by more than 3 points for 5 minutes, the bank is untrusted with reason
`disagreement` until both agree again for `soc_recovery_minutes`. See
[ADR-0018](../docs/adr/0018-pack-telemetry-as-a-soc-source.md) for the plausibility check,
source choice and fallback counting.

Pack telemetry doesn't make the inverter's link better: while that link is down, writes to the
inverter still fail. Once both halves run 0.51.0 (API version 9), the add-on plans on the SoC
source in use, which can read up to about 1 point above the inverter's rounded-down figure, so
plans may buy slightly less; an older add-on keeps planning on the inverter's SoC.

Home Assistant raises a repair when a mapped pack has been untrusted for 15 minutes, when the
sources disagree (cleared with the disagreement), when bms-flux publishes a pack that isn't
mapped (its fix lists the packs to map in **Options → Pack telemetry**; it doesn't open the
options flow), when the mapping is invalid or names a bank that no
longer exists (cleared when it validates), and when a mapped problem entity reports a finding
(held until a fresh `off`; it doesn't block pack trust) or is unavailable.

#### Cell safety check

On an integration-owned site, the integration watches the highest cell of every pack in a bank
and stops the charge if one runs high. It backs up the battery's BMS and doesn't replace it. It has
no setting: it runs for each bank whose packs **all** have a highest cell voltage mapped in
[Pack telemetry](#pack-telemetry).

**Before you update, install bms-flux 0.1.5 or later.** Older versions report bus problems that
aren't real, and each of those near full would stop a charge. Any other source must report unchanged
values too (`force_update`), and its bus problem entity must mean that readings are missing.

**The first start with this check stops a charge that is running at that moment, once**, because
there is no saved record yet. Update outside the cheap window. If you map the cell voltages
later, the same happens then, so do that outside the cheap window too.

While a charge window is running, any of these stops the charge at 0 A:

- a cell above 3.65 V;
- a pack whose highest cell was last at 3.45 V or more and that stops reporting, loses its link or
  has a bus problem;
- a pack with no cell reading for 2 minutes after a start, or for its freshness limit if that is
  shorter;
- a missing or damaged record of earlier stops, or one that takes over 10 seconds to load.

The stop lasts until 5 minutes after the charge window ends, across restarts, and nothing resumes
inside the window. The next plan or fallback then raises the current as usual. To end a stop early,
remove the bank's cell voltages from the mapping. That also ends the check for that bank until you
map them again.

| Mode | During a stop |
|---|---|
| Optimise, fallback included | ha-spark cuts the charge to 0 A and retries every 5 seconds until that is confirmed |
| Protect, Observe, Temporary manual control | ha-spark makes no cut. You get a notice, and a repair if the inverter stays above 0 A for 2 minutes |

Your own edits are limited too. A charge current you set is written as 0 A, a new charge time is
refused until 0 A is confirmed, and in Observe the power switch can't be turned on. A stop never
blocks turning something off. In Temporary manual control started with protection off, none of these limits
apply, to automations either.

If you choose Observe while a hold has the inverter switched off and 0 A isn't confirmed, the
inverter stays off. A notice says when you can turn it on; ha-spark won't.

**What you see:**

- **Notices:** at once for a stop. After a charge in which the gap between a pack's highest and
  lowest cell was above 50 mV for a minute near full, one summary when the window ends. If an
  inverter is left at 0 A in a mode where nothing raises it, a notice says so.
- **Repairs:** when an inverter isn't at 0 A 2 minutes into a stop, when a stop can't be saved, and
  when a cell stays high although ha-spark isn't charging.
- **Home and Plan:** a sentence for each mapped bank. Both show nothing while the integration is out of
  touch, so that an old stop never looks current. This needs API version 10 in both halves.
- **Cell safety check sensor:** one diagnostic sensor for each bank on a site with a native inverter.
  Its attributes give the reason, the pack, the end of the stop and the last gap summary.

| Sensor state | Meaning |
|---|---|
| Watching | No stop |
| Stopping | A stop, and 0 A isn't confirmed yet |
| Stopped | A stop, with every inverter confirmed at 0 A or its grid charging off |
| Not cut | A stop in a mode where ha-spark makes no cut |
| No check | The cell voltages aren't mapped, the mapping isn't valid or the packs can't be used right now |

The check looks every 5 seconds, but a cut waits for a write that is already running. Nothing is
checked while Home Assistant is down. [ADR-0019](../docs/adr/0019-cell-safety-check.md) lists the
risks that remain.

#### Native protection evidence

In **Options → Native protection evidence**, configure the sources below and their source-specific
`*_max_age_s` in seconds. Continue to **Site topology and limits → Save topology** to apply.
The form proposes 300 seconds. Set an age over 0 and at most 86400 seconds for each source.

| Source | What it does |
|---|---|
| `ev_status_entity` | Required EV charging status. |
| `battery_direction_source` | Required direction evidence: `native` bus reads or `entity` with `battery_direction_entity` and `battery_discharge_sign`. |
| `ev_plug_entity`, `ev_power_entity` | Optional plug and car-draw evidence. |
| `live_dispatch_entity`, `adjusted_rate_entity` | Optional supplier dispatch and adjusted-rate evidence. |
| `dispatch_grid_power_entity`, `dispatch_grid_invert` | Optional whole-site draw evidence and sign reversal (off by default). |
| `ev_liveness_entity`, `dispatch_liveness_entity` | Optional reporting siblings with no defaults; see [Hold evidence](#hold-evidence). |

An invalid saved configuration needs saving again; no new hold starts until it is fixed. A
configured source stale or unavailable for 15 minutes raises a repair that clears with fresh
reports or removal. Protection can continue without the add-on, but requires Home Assistant
running. Do not assume switch persistence through a whole Home Assistant outage. A native hold
release needs a readable switch and verified charging controls; a refusal leaves the hold in place.

For an Octopus entity set to `manually_refresh_dispatches`, the integration requests a refresh
once after a plug or charging change and every five minutes while plugged in. An add-on Kraken
window needs a counted API version 7 heartbeat, a fetch within 45 minutes and a running window
with the integration's own fresh positive car evidence:
charging status, at least 1.4 kW draw, or plugged in. It can add or extend a dispatch hold, never
end one. The hold keeps the trusted end even if the add-on goes quiet; the received window is
cached only in memory. This can support a handover, but buying a dispatch slot still needs
trusted evidence of actual draw, not just a plug.

On integration-owned sites the add-on uses the integration's sources to prove car draw for a
started dispatch purchase. Its own copies of those settings are ignored. This requires API
version 7 on both sides. `ha-spark health` reports the sources and warns when handover is enabled
but no fresh draw source (status, EV power or grid import) is available.

#### Native notify target

In **Options → Notify target**, enter a bare notify service name such as `mobile_app_<device>`.
Use lowercase letters, digits and underscores, with no `notify.` prefix. Entity-based
`send_message` is not supported. Leave it empty to clear. This can be set before switching.

Hold and fallback notices use this service, as do automatic export refusal notices. A persistent
failure gets one repeat after 30 minutes for hold and fallback notices. An unset or failed target
falls back to a persistent notification. Delivery does not gate control. Removal handover notices
are always persistent.

### Native supervised export

**When you supervise an export yourself, be present throughout preparation, export and verified
cleanup.** Follow the [supervised export runbook](../docs/runbooks/supervised-axle-export.md). Only
[Export during events](#export-during-events) may run unattended; read its risk first. Native export
runs only in Optimise with live owner supervision for that event, never in Protect, Observe,
fallback or manual control.

1. In **Mode → Planned export → Supervise this export**, confirm the rated AC output in watts for each inverter
   and choose **Arm supervised export**. Native device export bounds use those ratings, verified
   against device identity and the gateway ownership claim. The sum on each connection must fit
   the site export limit. An enabled inverter export limit doesn't count; ha-spark never writes it.
2. Keep **End supervision** ready. To abort, select **End supervision** and confirm, then check the
   battery stops exporting. Supervision also ends at the event's end, on loss of the bound, when
   leaving Optimise or when entering fallback or manual control. A planner `none` clears the
   inverter's export window but keeps your manual supervision until the event ends or you end it.
   An untrusted event read preserves only a live verified export. After restart the export
   must be re-verified, not replayed. Slot 1 arming waits until the clock-only window would
   next fire inside the dated event.

CLI: `ha-spark export supervise --rating <inverter>=<watts>` (repeat `--rating` for each inverter;
optional `--event <id>` selects the planned event) and `ha-spark export end <supervision_id>`.
Find the supervision ID with `ha-spark mode show`.

**Tripwire and stop latch.** Two consecutive advancing fresh whole-site grid readings more than
200 W above the site export limit stop every export on that connection. Missing or stale readings
neither cut nor reset the count: they warn after 60 seconds and raise a repair after two minutes.
Export then continues on the device export bound. PV-only export is not curtailed.

The integration saves the stop latch before cleanup and invalidates the bounds on that connection.
The same event is refused as `tripped` until the window ends, even after a restart, Re-probe or
new supervision. A trip notice is **not** confirmation of cleanup. Every discharge-window clear
needs exact read-back and five further matching zero reads a second apart. Failed clears are
retried outside Observe; verify cleanup before walking away. **Export bound**, **Export
supervision** and **Export record** show the rating, event, cleanup status and how the
supervision was made. **Stop pending** means cleanup is still owed.

#### Export during events

This site-wide opt-in is off by default. It grants the same supervision as the manual procedure
for each export flexibility event. The [supervision checks](#native-supervised-export) still apply.
Nobody needs to be present for an export it supervises. Stay with any export that you or another
administrator armed by hand, even while the opt-in is on. The Mode screen's **Active
supervisions** says whether each supervision is automatic or made by hand, the **Export
supervision** sensor has the same as an attribute, and `ha-spark mode show` lists it. If
ha-spark can't tell how a supervision was made, stay with it as if made by hand.

**Risk: an export can repeat every day.** The export window in the inverter has a time but no date.
ha-spark can set it up to a day before the event and clears it afterwards. If Home Assistant or the
integration stops in between, the export still runs at its set time, without the tripwire, and
repeats at that time every day until the window is cleared.

If only the add-on stops, the integration normally starts fallback within three minutes, ends
supervision and clears the window. The tripwire stops watching when supervision ends, so if that
clear fails, the window can still run and repeat without it.

**If Home Assistant, the integration or the add-on stopped or restarted while a window was set**,
check **Export record**. Its `window_start` attribute says which window it is about. Only **cleared**,
with `cleanup_verified` true, means that window is gone. **Preserved** only means that the window
matched when last checked.

While a window should be gone but isn't confirmed clear, Home Assistant shows the repair **Export
window not cleared**, with the inverter and the window's times. It also shows in Observe and while
the inverter can't be reached. It closes once ha-spark has confirmed that the window is zero.
In Observe ha-spark doesn't check, so the repair stays until you choose Protect or Optimise, even if
you cleared the window yourself. While Home Assistant is down nothing can warn you.

- **Until the event ends**, ha-spark can keep the window or set it again, even if you clear it at
  the inverter. To stop the export, use **End supervision**.
- **After the event ends**, ha-spark clears the window, but only outside Observe and once it can
  reach the inverter. A re-added integration doesn't know about the old window.
- **If it still isn't cleared, you can't tell, or Home Assistant is down**, clear the timed
  discharge window at the inverter and check that it reads `00:00` to `00:00`. If you can't, stay
  and follow the [abort steps](../docs/runbooks/supervised-axle-export.md#abort).

To turn it on:

1. In native **Options → Flexibility events**, enter every inverter's rated output in watts.
   With the opt-in off, leave all fields empty to clear the ratings.
2. As a non-system administrator, call `ha_spark.set_export_during_events` with `enabled: true`.
   Scripts and automations cannot enable it. You are recorded as confirming each supervision
   and must still be an administrator when it runs.

Turn it off before changing ratings. Turning it off keeps the ratings, prevents new automatic
supervisions and leaves a live export running until you use **End supervision**.

**End supervision** stops the export for that event, and you can leave the opt-in on. ha-spark
doesn't supervise that event automatically again, even after a restart, but still supervises
other events. If the event's times change, it counts as a new event, so automatic supervision
can take it up again after you ended it. To export in the event after all, supervise it by
hand and stay with it. That doesn't work if ha-spark ever sent **Axle export held: write not
verified** for the event: it then refuses every pass.

Refusals are retried on later plans until the event ends, with one notice per reason per event.
Automatic acceptances and refusals appear in the export log. A moved or cancelled event needs
zero-confirmed cleanup before the next is armed. A planner `none` ends automatic supervision for
that inverter, never a manual one. The opt-in creates no automatic supervisions while any manual
supervision remains.
After a stop latch expires, a busy log can eventually drop the `tripped` entry.

A detected identity or gateway claim change turns the opt-in off and sends a notice, but ha-spark
can miss a replacement inverter ([#1030](https://github.com/Kylevdm/ha-spark/issues/1030)). **Before
replacing an inverter**, turn the opt-in off, move to Observe while the car isn't charging, and wait
for the handover to finish. Stop automations that edit the inverter's entities and don't sync its
clock, because both still write in Observe. Before leaving Observe, call `ha_spark.reprobe`, then
check repairs and the new inverter's limits, ratings and timed windows.
Health and diagnostics show the state, date and ratings, not the confirming user's ID.

### Re-pairing after re-adding the integration

A new integration entry has a different site ID. If the add-on refuses its snapshots as
`site_not_paired`, look up both IDs under **Site pairing** in `ha-spark health`.
From the add-on shell with the daemon running:

```sh
ha-spark pair --replace --from <paired site id> --to <new site id>
```

Type the new ID again to confirm. The stored ID must be readable and match `--from`, the new ID
must be valid and different, and the site must be in Observe or have unknown authority. A
pending switch, mode transition or configuration repair blocks re-pairing. It changes neither
authority nor mode. The old entry's snapshots are refused; the new entry can save topology from
revision 1. Until that save is accepted, the previous limits stay in force.

`pairing_save_failed` blocks writes; the replacement may still have reached disk. A lost reply
also leaves the outcome unknown. **Check health before retrying.**

## Settings and configuration

Save runtime settings from the [Settings screen](#settings-screen) or the [owner CLI](#owner-cli).
The companion integration has its own [site topology and limits](#site-topology-and-limits).

| Reload | When it takes effect |
|---|---|
| Live (most settings) | The save takes effect and requests a replan, subject to the operating mode and safety checks. |
| Display only | `date_format`, `carbon_region` and `activity_retention` apply live without a replan. |
| Restart | `inverter`, `devices`, `solis_control_hub`, `solis_modbus_slave`, `alphaess_serial`, `agent_surface` and `agent_expose_port`. The whole candidate waits as `pending_restart`, including any live changes in the same save. |

Unknown keys and invalid candidates are refused. A save cannot invalidate a required fallback
while in Optimise. A successful save is not hardware read-back.

The settings document `ha_spark_config.json` stores explicit inputs. The access-restricted
`ha_spark_secrets.json` holds credentials at the same revision. Keep any old Supervisor YAML
with credentials private. Environment variables and `.env` are only for bootstrap.

### Owner CLI

Run these inside the add-on container, or in your standalone environment:

```sh
ha-spark config show
ha-spark config export > settings.json
ha-spark config set target_soc_cap=85 notify_service=mobile_app_phone
ha-spark config set-secret octopus_api_key
ha-spark config set-secret axle_api_key --clear
ha-spark config import settings.json
```

- `show` returns effective values, revision, input keys, field metadata and
  live/pending-restart status. Each secret is only `{"secret": true, "set": true|false}`.
- `export` returns only non-secret inputs, not defaults or secret values.
- `set KEY=VALUE…` merges non-secret changes. Values are parsed as JSON when
  possible, otherwise as strings. It reads the revision before saving; a race
  reports a conflict. Use `set-secret`, not `set`, for secret fields.
- `set-secret KEY` reads a no-echo prompt on a terminal, or one line from stdin.
  **Never put a secret value on argv** (including shell arguments); use the
  prompt or secure stdin. `--clear` explicitly unsets the named secret.
- `import FILE` accepts size-limited JSON or safe YAML: either an export or a
  saved legacy Supervisor options file. It **replaces non-secret inputs**, not
  merges them; omitted fields return to defaults. Omitted secrets and legacy
  `***` masks preserve existing secrets; clearing is explicit. A legacy file
  can carry old secrets into the separate secrets file, but new CLI secret
  entry uses `set-secret`, never command-line values. Legacy `log_level` is
  ignored, retired `proactive_mode` and device `control` are dropped with a
  warning, and `db_path` is accepted only if it matches the fixed database path.
  Import cannot move the database. See [Data](#data).

Settings writes go through the owner-only daemon socket, not direct file edits,
and refuse when no daemon is running. Without a daemon, `show` and `export`
can read the files without changing them. In repair only `show` and `import`
are available; import reads and supplies the current repair token automatically.
Exports are secret-free backups, not backups of credentials.

### Entity mappings

Entity mappings below default to blank unless shown. The Solis preset proposes reference
mappings; it does not set defaults. Use your own entity IDs. See
[Native protection evidence](#native-protection-evidence) and
[Native Solcast](#native-solcast) for which sources the add-on stops using on native sites.

| Setting | What it reads |
|---|---|
| `soc_entity`, `battery_voltage_entity` | Battery SoC (%) and voltage (V) from the same source on add-on-owned sites. Voltage reports help prove SoC freshness. |
| `battery_power_entity`, `battery_power_discharge_sign` | Signed battery power (W) for SoC consistency and hold evidence; see [Hold evidence](#hold-evidence). |
| `solar_tomorrow_entity`, `solar_today_entity` | Forecast sensors with `detailedForecast`; missing or invalid today's forecast counts as zero. Neither is used with native Solcast. |
| `octopus_rate_entity`, `dispatch_entity` | Current electricity rate and live Intelligent dispatch sensor. |
| `ev_plug_entity`, `ev_status_entity`, `ev_power_entity` | Car plug status, charging status and direct power (W or kW). |
| `dispatch_grid_power_entity`, `dispatch_grid_power_invert` | Independent grid draw for dispatch evidence, not the guard. Invert defaults to `false`. |
| `consumption_energy_entity` | History for the load forecast. Prefer derived base load, excluding battery and EV charging. |
| `grid_power_entity` | Whole-site supply power (W) for the add-on daemon guard. |
| `charge_current_entity` | Optional timed-charge current for dashboards and telemetry, not the legacy Solis write path. |
| `inverter_power_switch_entity` | Power switch `select` for legacy holds. |
| `ha_template_charge_needed_entity` | Optional comparison sensor in the plan report. |
| `person_entities`, `heatpump_energy_entity` | Optional comma-separated `person` or `device_tracker` IDs and dedicated heat-pump energy (kWh) for learning. |
| `outdoor_weather_entity` | Outdoor temperature attribute; defaults to `weather.home`. |

`ha-spark states [--domain DOMAIN] [--watch]` lists IDs, states and names. With `--watch` it
streams changes until Ctrl-C. `ha-spark generate-dashboard --output PATH` writes dashboard YAML
from configured mappings; regenerate after changing them.

### Planner

Set the capacity and limits to match the equipment, and the window and time zone to match the
household tariff. With a supported saved topology the plan uses its effective limits for the
current and site budget. Match the add-on battery capacity, minimum SoC and target cap to the site.

| Setting | Default | What it does |
|---|---|---|
| `battery_capacity_kwh` | 26.88 | Battery capacity in kWh. |
| `battery_voltage_v` | 51 | Fallback battery voltage in V when the measured value is unavailable. |
| `min_soc`, `target_soc_cap` | 20, 90 | SoC floor and normal charging cap, in percent. |
| `max_charge_current_a` | 62.5 | Legacy DC charge limit in amps. |
| `battery_discharge_ceiling_kw` | 3.68 | Legacy battery discharge ceiling in kW, separate from grid export permission. Raise it only to a G99-approved figure. |
| `dno_export_limit_kw` | 3.68 | Legacy DNO grid export permission in kW (default is the G98 single-phase limit at 230 V). Use your approval. |
| `supply_max_current_a`, `supply_voltage_v` | 75, 240 | Legacy supply current in AC amps and supply voltage in V. |
| `charge_window_start`, `charge_window_end` | `23:30`, `05:30` | Cheap window, HH:MM on the household clock. |
| `timezone` | `Europe/London` | Household clock; match your tariff and check Home Assistant and the inverter agree. |
| `charge_strategy` | `deficit` | `deficit` buys the forecast shortfall; `fill` aims for the target cap, within the window and limits. |
| `charge_buffer_pct` | 20 | Extra margin on the forecast deficit, in percent. |
| `charge_efficiency` | 0.90 | Round-trip fraction used for planning costs. Not the bank's one-way charge efficiency. |
| `solar_haircut_k` | 1.0 | Multiplier on the solar forecast. With legacy forecast entities, use this or the Solcast integration's dampening, not both. |
| `solar_percentile` | 50 | Pick P10, P50 or P90. |
| `forecast_days` | 14 | Load forecast history lookback in days. |
| `expected_load_kwh` | 24 | Daily fallback load estimate in kWh. |
| `profile_min_days`, `profile_history_days` | 7, 60 | Minimum days for the slot profile and its history lookback. |

`plan_run_time` is accepted for old settings but does not change the half-hour schedule.

### Balancing charge

`balancing_charge_enabled` is off by default on all sites. Owners can opt in without a restart.
On an integration-owned site, map every pack's highest cell voltage first, so that the
[cell safety check](#cell-safety-check) can stop the charge if a cell runs high. Without it, only
the battery's BMS and other installed protection do that.

The charge comes due at the start of an overnight window if at least 7 days have passed since
the last recorded full. With no full on record, the clock starts when the daemon first runs with
this feature, even if it is off. This avoids a charge on the first night after an upgrade.
A full detected during balancing is saved at the first check after the window closes. The
add-on dates its 2-hour evidence at that check; pack evidence keeps its detection time. The
reference is normally after the start of the earlier window, so seven full days haven't passed
at the start of the 7th night and the charge comes due on the 8th.
The record is `ha_spark_balancing.json` beside the database. An unreadable record or an invalid
or future first-seen date starts a new interval. An invalid or future last-full date falls back
to a valid first-seen date.

Balancing and pack evidence need a half-hour plan with window geometry, not the daily fallback
model. The overnight plan aims for 100 % regardless of `charge_strategy` or `target_soc_cap`.
Balancing does not raise the cap for daytime purchases, reservations or export sizing.
Extra energy during taper is unknown and not costed. There is no retry limit: later plans can
try again in the same window, and the charge stays due until a full is recorded.

Only Solis in Optimise can run a balancing charge. It needs trusted SoC and usable limits.
Observe shows the plan without writing to the inverter. Protect, fallback and temporary manual
control don't start one, but the verified normal-plan apply that recovers from fallback can
carry a due charge. A hold takes priority, as does a paid export that overlaps the window.
AlphaESS sites do not get a balancing charge.

When sizing the booking, the planner checks connection headroom after forecast base load,
active or expected major loads and the major-load reserve. The Solis current request itself,
like Happy Hour, does not subtract those loads or reserve or enforce the connection import
limit. It uses the lower of the effective inverter limit and the bank's DC limit, even at
100 %, so the BMS can finish its taper. The supply guard can still cut the current. Balancing
uses Slot 1, not a dated Slot 2 window, and does not hand over a hold.

**How a full charge is recorded:**

- **Add-on-owned:** During a balancing window, the add-on needs 2 hours of trusted SoC at 100 %,
  with no gap longer than 90 seconds between checks. Each check needs a fresh reading from the
  configured battery power entity and a Slot 1 charge current read back at 1 A or more. A hold,
  fallback, unknown authority, an untrusted hold picture (such as an unavailable dispatch feed)
  or a restart resets the 2-hour count. This rule cannot see a full charge outside the balancing
  window, such as from solar, or use V2L charging as evidence.
- **Integration-owned:** Pack telemetry needs API version 9 or later and each pack's highest
  cell voltage mapped. The same packs must qualify for 10 minutes with no gap over 90 seconds
  between checks. Every pack must be trusted, each pack's highest cell must be at or above 3.50 V,
  and each bank's net current must be charging at no more than 0.05 C. From API version 10
  nothing counts during a [cell stop](#cell-safety-check). This can record a full
  outside the balancing window and with the setting off. During the overnight window the plan
  must request positive current. Each pack's report time comes from its SoC entity's last
  report. The age limit is 90 seconds, or the configured SoC report age limit if shorter.
  If the BMS stops reporting at a steady 100 %, the pack report goes stale, no full is recorded
  and the charge stays due. Without pack telemetry, an integration-owned site cannot record a
  full; if opted in, it will aim for 100 % every eligible night once due.

If a daytime purchase comes first, the plan can show the balancing current while Slot 1 carries
the daytime current. The `ha-spark plan` CLI and agent or chat tools that compute their own
preview do not use the balancing record. Use the daemon's plan to see balancing.

### Site topology and limits

Open **Settings → Devices & services → ha-spark → Options → Site topology and limits**.
Edit the draft using Add, Edit, Remove and Back, then **Save topology**. A valid save applies the
whole draft, reloads the integration and requests a replan when the add-on accepts it. An invalid
save keeps the last topology; closing the flow discards the draft. Transport changes may require
an [authority switch](#native-solis-setup-and-authority-switch).

IDs are unique across the site (1 to 64 letters, digits, underscores or hyphens). Use Home
Assistant entity IDs for sensors. A bank belongs to one grid connection; an inverter belongs to
one bank. Do not remove a referenced item or the last connection, bank or inverter.

| Item | Options and limits |
|---|---|
| Grid connections (up to 4) | 200 to 260 V. Import and export supply current limits: 0 to 200 A AC, default 0. DNO export permission: 0 to 100 kW, default 0 (no export). Optional grid-power sensor. |
| Battery banks (up to 6) | Usable capacity over 0 to 200 kWh; 12 to 1000 V DC. Minimum SoC and target cap: 0 to 100%, minimum no higher than cap. DC charge and discharge: 0 to 500 A, default 0 (disabled). One-way charge efficiency: over 0 to 1, default 0.949. This is separate from the planner's round-trip efficiency. |
| Load served by a bank | Set a served-load share or a load-source sensor, not both. Shares of banks without a sensor on one connection must total 100%. |
| Inverters (up to 8) | Driver `solis` or `alphaess`, transport `legacy` (default) or `native` (Solis only). Charge and discharge limits: 0 to 500 A DC, default 0. **Limits confirmed** defaults off; unconfirmed limits count as zero. Optional grid-port and battery power sensors; sign `positive_import` (default) or `negative_import`. |
| V2L charger (one per bank) | 0 to 500 A DC, default 0, and optional power sensor (W). |
| Major loads (up to 12) | Connected EV charger or heat pump, optional power sensor. EV demand over 0 to 50 kW (form default 7.4 kW); at most one **The one dispatches drive**. Heat pumps need heating demand over 0 to 50 kW and cooling demand 0 to 50 kW, with no default. Set 0 if it doesn't cool. The larger demand is used. |

The **effective limit** is the confirmed owner limit narrowed by the device ceiling. For Solis
this is at most 62.5 A; charge setpoints round down to 0.1 A on native transport and to whole
amps on legacy transport. AlphaESS declares no settable charge rate. A bank's DC limits cannot
exceed its inverters' combined limits. Site import power is supply voltage times import current;
the site export limit is the smaller of DNO permission and supply voltage times export current.

| Limits source in `ha-spark health` and `ha-spark plan` | Meaning |
|---|---|
| `legacy` | No accepted topology. Flat settings stand for one connection, bank and inverter without major loads. |
| `native` | The add-on planner uses a supported topology: one connection, one bank, one inverter with a driver matching the single configured add-on device. This describes the limits source, not the inverter transport. |
| `native (preview only)` | Other topologies add a display-only plan. The add-on writer retains its last supported limits, or legacy limits if none were accepted. This does not authorise the preview plan; on an integration-owned site native devices still use the integration's own write checks. |

With supported topology limits, the discharge ceiling comes from effective DC amps and
bank voltage, not `battery_discharge_ceiling_kw`. To retain a lower ceiling enter
`A = kW × 1000 ÷ nominal V`, rounded down (for example, 3 kW at 51.2 V is 58 A).
**Discharge ceiling** warns when the native limit exceeds the configured legacy ceiling; this
warning does not block writes. Set a higher DNO limit only with the relevant approval.

A previously accepted but unreadable topology fails closed: no normal programming or fallback
current until a valid snapshot is accepted. See the [daemon supply guard](#supply-guard) for the
zero-current cut exception. Out-of-range flat settings also give zero charge and no export.
Re-adding the integration requires [re-pairing](#re-pairing-after-re-adding-the-integration) before
its new topology can be accepted. Until then the last accepted limits stay in force.

#### Major-load reserve

The plan keeps room on each grid connection for declared EV chargers and heat pumps. Hobs and
showers remain in base load. From the major loads neither running nor expected, the reserve is
the larger of the biggest demand and half their total. A running load reported within 60 seconds
at 10% of demand or more counts at its measured draw. Invalid, missing or stale readings leave
the load in the reserve. A marked dispatch-driven EV is expected in planned dispatch slots;
without a sensor it counts at its demand.

The plan names the major-load reserve or the binding hardware limit if either prevents reaching
the target. Health warns if forecast peak overnight base load plus the reserve exceeds supply
room. The warning does not block control. Where several inverters share a bank in a preview,
the plan splits the bank's allocation in proportion to their effective limits.

### Solis control

For a legacy Solis, install the
[Home Assistant Modbus overlay](../docs/solis-control-modbus-overlay.yaml) yourself. It adds
the hub and read-back sensors; the add-on cannot install it. Do not use it with native transport.

| Setting | Default | What it does |
|---|---|---|
| `inverter` | `solis` | Choose `solis` or `alphaess` for the legacy device. Restart required. |
| `solis_control_hub` | blank | Name of the legacy overlay hub. Blank leaves no control path. Restart required. Some older imports with the field omitted retain `solis_control`; specify blank explicitly if you intend no hub. |
| `solis_modbus_slave` | 1 | Modbus unit ID on the overlay. Restart required. |
| `solis_model_confirmed` | `false` | Confirm only the reference identity (`0x0026`, `0x2031`) when the identity is unreadable. Readable mismatches and V2 TOU (`0xAA55`) are refused. Confirmation never grants authority. |
| `alphaess_serial` | blank | AlphaESS system serial, only for that inverter. Restart required. |
| `inverter_clock_tolerance_minutes` | 5 | Legacy export tolerance, at least 0.1 and less than 30 minutes. A legacy export also needs a clock reading less than 60 seconds old. |
| `inverter_clock_dst_sync` | `false` | Legacy automatic sync after a clock change, only if the mode permits it. Retries each minute within six hours of the change; notifies on success or after 30 minutes of failure. No ordinary drift correction. |

**Solis transport** in health reports a missing hub sensor or no control path (exit 2).
A readable legacy overlay still carries the warning that Home Assistant 2027.10 removes YAML
Modbus hubs. The inverter clock check is skipped without a working hub. In health, drift above
tolerance warns, and 30 minutes or more fails. Native clock repairs instead use a fixed
five-minute tolerance and the same 30-minute failure threshold. In **Manual control deadline**,
the household time zone also feeds the native clock. Native automatic sync handles clock changes
in Protect and Optimise only, outside manual control, within six hours of the change.

`ha-spark inverter show` reads identity, validation, protection capability, resident Slot 1
charge window, charge current and switch state, without any hardware or authority write. On a
legacy site add the overlay's `model_word`, `inverter_type_definition` and `tou_version` sensors
for identity checks. Native device validation is in the integration, not this CLI diagnostic.

### Explicit device definitions

Most sites use the flat entity settings. `devices` is the alternative list of explicit device
mappings (restart required), not a way to make an unsupported topology controllable. An omitted
or empty list uses the flat settings. For example:

```yaml
devices:
  - id: main_inverter
    type: inverter
    driver: solis
    entities:
      charge_current: number.example_charge_current
      power_switch: select.example_power_switch
```

### Tariff

| Setting | Default | What it does |
|---|---|---|
| `rate_offpeak_gbp_kwh`, `rate_peak_gbp_kwh`, `rate_export_gbp_kwh` | 0.069, 0.30, 0 | Rates in GBP/kWh. Past ledger rates are not repriced. |
| `tariff_provider` | `fixed` | `fixed` uses those rates and the charge window; `dynamic` reads half-hour prices; `octopus_intelligent` reads Octopus rates and dispatches. |
| `dynamic_rates_entity`, `dynamic_rates_entity_tomorrow` | blank | Read a `rates` list of `{start, end, value_inc_vat}`. Tomorrow is optional. Missing or bad reads fall back to fixed prices; the overnight window itself does not change. |
| `octopus_api_key`, `octopus_account_number` | blank | Needed for Intelligent tariff discovery and dispatches and to read free sessions. Enter the key with `ha-spark config set-secret octopus_api_key`. |
| `octopus_product_code`, `octopus_tariff_code` | blank | Set both to skip account tariff discovery. Otherwise tariff changes are picked up on the next rate fetch. |
| `octopus_mpan`, `octopus_meter_serial` | blank | Import meter point and serial for meter history; choose an MPAN for tariff discovery if the account has multiple import points. |
| `octopus_api_url` | `https://api.octopus.energy/v1` | Public Octopus API base URL. |
| `export_event_provider` | `none` | Choose `axle` to add export events over any tariff provider. Holds outrank export. |
| `axle_api_key`, `axle_event_entity` | blank | Axle Home Assistant account token and optional HA mirror to read when the direct request fails. Enter the key with `ha-spark config set-secret axle_api_key`. |
| `axle_api_url` | `https://api.axle.energy` | Axle API base URL. |
| `axle_event_rate_gbp_kwh` | 1.0 | Export event rate in GBP/kWh, not supplied by the Axle event response. |
| `notify_service` | blank | Add-on notify service, for example `mobile_app_<device>`. Lowercase letters, digits and underscores. An optional `notify.` prefix is stripped when saved. |

Intelligent tariff discovery failure or a bad MPAN falls back to fixed rates and warns in health.
The Axle provider uses only fresh, explicit export windows; malformed or import events don't
produce export slots. To import a file with `tariff_provider: axle`, change it to `fixed` (or
`octopus_intelligent` with credentials) and set `export_event_provider: axle` in the file.

#### Paid export on legacy Solis

The Solis fixed export command is 62.5 A. Under supported topology limits, the planner skips
it if it exceeds the effective inverter or bank discharge ceiling. The flat legacy settings do
not resize that command. The battery discharge ceiling and the grid export limit are separate;
check both and the inverter's device export bound before testing. A running hold outranks export.
The inverter clock must be fresh and within tolerance; see [Solis control](#solis-control).
**Do not leave export unattended.** A legacy site has no approval for each event: with
`export_event_provider` set to `axle`, Optimise exports every event that passes its checks. Keep it
at `none` unless you can be there. Before you leave, set it back to `none` and check that Slot 1's
discharge window reads `00:00` to `00:00`. If it doesn't, or you can't read it, stay and move to
Observe, which clears it. If that fails, clear it at the inverter. Setting `none` doesn't clear a
window while SoC is untrusted or fallback is active
([#1038](https://github.com/Kylevdm/ha-spark/issues/1038)), and stopping the add-on keeps a verified window
for an event that hasn't ended. Follow the
[supervised export runbook](../docs/runbooks/supervised-axle-export.md) for every live test.

#### Daytime cheap and free charging

| Setting | Default | Meaning |
| --- | --- | --- |
| `octopus_backend_api_url` | `https://api.backend.octopus.energy/v1` | Octopus backend endpoint for Weekend Happy Hour bookings. Blank turns that source off. The endpoint is undocumented and may change without notice. |
| `happy_hour_enabled` | `true` | Read booked Weekend Happy Hours. |
| `balancing_charge_enabled` | `false` | Opt in to [overnight balancing charges](#balancing-charge). |
| `happy_hour_import_entity` | blank | Cumulative grid-import meter for Happy Hours. Blank uses `derive_grid_import_entity`; base-load derivation is unchanged. |
| `free_electricity_enabled` | `true` | Read Free Electricity Sessions for an enrolled account. |

Both sources are read-only and use the existing `octopus_api_key` and
`octopus_account_number`. Happy Hour needs an existing booking and a usable
cumulative grid-import meter. Prefer a fine-resolution energy sensor that
reports regularly even when unchanged. Free Electricity
uses the public Octopus API and counts a listed session only when the account
is enrolled. It needs no import counter because it has no cap. ha-spark never
books, cancels or changes an account, and uses no third-party session feed.
Each source is polled at most every 30 minutes. A reading older than two hours
counts as no free session; a failed read does not invent one.

**Session allowance.** Each booked Happy Hour allows up to 16 kWh, less a fixed
10% margin and the forecast house load for that hour. Grid import already
counted against the booking reduces what remains. The counter is kept per
booking in the add-on's SQLite store and survives restarts; adjacent bookings
never pool their allowance. The daemon samples the meter every minute in the
10 minutes before a known booking, without polling Octopus. A report from up to
60 minutes before the start can serve as the baseline; once the hour starts,
the latest report must be at most 10 minutes old. An unset, unreadable, stale,
backwards or implausible reading falls back to the ordinary tariff. Changing
meters invalidates saved baselines. The **Happy Hour** health row shows each
booking's baseline status, remaining allowance or failure reason. The plan log
reports when a booking neither charges nor keeps the battery full. Free
Electricity has no session allowance.

**Import-price overlay.** Each slot has one winner: holds, then Axle export
events, then negative explicit prices, then Free Electricity, then Happy Hour.
A held or Axle-event slot has no free session overlay. A negative price spends
none of the Happy Hour session allowance. The plan names the winning offer and
any offer set aside. Explicit dynamic prices below the overnight price can
also buy; fallback, partial or projected prices cannot justify a purchase.
A started dispatch half-hour with trusted evidence of car draw can buy at the
off-peak rate for its remaining time. A planned dispatch or a live dispatch
flag alone does not buy.

**Daytime purchase.** The planner charges towards the target cap within the
device, bank and site limits and the major-load reserve. A booked Happy Hour
can fill to 100%, above the target cap. If the battery is already full and
allowance and charging capacity remain, the dated window keeps it from
discharging so the house runs on free grid import. Once a plan tick sees the
allowance is exhausted, it stops requesting that window. The next overnight
purchase shrinks by the energy the battery gains or keeps, not by an anticipated
free session. On a coarse-hold inverter such as Solis, a purchase inside an EV
or dispatch hold is kept as a refused diagnostic naming the hold. It sends no
dated charge window and leaves the overnight purchase unchanged. The one exception is a started
dispatch purchase under the dispatch purchase handover below.

**Native Solis actuation only.** A dated device intent needs API version 5 or later, Optimise,
current authority, trusted SoC and clock, and no hold on that inverter except the handover below.
No daytime window is armed in Protect, fallback, manual control or Observe, or on add-on-owned,
legacy Solis or AlphaESS sites. The charge half of Slot 2 is verified by exact read-back. Slot 1
and Slot 2 discharge are not changed. The shared charge current follows the next window to fire.
A later-day window waits until it cannot fire early.

**Dispatch purchase handover.** In **Options → Dispatch purchase handover** (off by default),
allow a started dispatch with proven car draw to buy during a confirmed, owned dispatch hold.
The handover needs a counted API version 6 or later heartbeat; proving draw from integration
sources needs version 7. First the integration arms and reads back Slot 2 with the switch Off.
Only then can it turn On while the dated charge window keeps the battery charging.

The hold takes the switch back if the dispatch, authority or trusted evidence fails, before any
Slot 2 change or zero charge-current write, two minutes before the window ends, or when SoC is
within two percentage points of target. It needs verified positive current and an inverter clock
within 60 seconds and inside the window. A conflicting poll, fallback, transition, leaving Optimise
or manual control ends the handover. Once Off is verified or observed, that window is never handed
over again. A restart forgets the handover and the hold turns Off on the next check.

If the switch may have turned On, ha-spark still owes an Off. While that fails the window stays
in place and the integration retries every 30 seconds, sends a notice and raises **Protection
hold not taken back**. **Stop it at the inverter** by turning the power switch Off if needed.
Turning off the option takes back control at the next check.

The integration clears the window at its end, on a trusted no-purchase request and on leaving
Optimise. An untrusted request keeps only a verified resident window. Clears require exact
read-back and five further zero reads. Failed clears are retried every 30 seconds outside Observe
and raise **Daytime charge window not cleared**. The inverter can charge daily until cleared;
clear Slot 2 charge at the inverter to stop it now. The cleanup obligation survives restart and
Re-probe, even without the add-on.

### Derived base load

Use hourly component statistics if a single load source includes charging. The forecast then
learns base load instead of treating the battery's previous charging as house demand. Run
`ha-spark backfill-load --derive`. It rebuilds up to 730 days in `ha_spark:house_load`, the same
statistic as `--from` (the two flags are mutually exclusive). Set `consumption_energy_entity` to
that statistic to use it. The daemon refreshes the trailing 48 hours after a plan run, so late
measurements can fill in. Configure `backfill_source_entity` (default blank) to save a default for
`backfill-load` when copying a single source instead. Leave it blank for `--derive`.

To **replace all history**, run `ha-spark backfill-load --derive --replace` where the daemon
runs. The daemon prepares the full series from the first available grid-import hour, without
the 730-day limit. It refuses to clear anything if a configured component has no readable
statistics or stops more than 48 hours before grid import does, or if there are no rows to
import. Components can start at different times. Hours missing from a component count as zero,
and the result lists how many.

The daemon clears **only** `ha_spark:house_load` and imports the new rows with the running
total starting at zero. Old rows outside the new span are lost. A plan run skips its rolling
refresh during the rebuild. If the reply is lost or the command says the rebuild
was not confirmed, history may be missing or partial. Run the same command again. This writes statistics, not device
settings. [Exclude earlier readiness days](#readiness-evaluation) separately.

| Setting (default blank) | Component |
|---|---|
| `derive_grid_import_entity` | Required grid import. |
| `derive_grid_export_entity` | Grid export; unset means zero export in the balance. |
| `derive_solar_generation_entity` | Solar production. |
| `derive_battery_charge_entity`, `derive_battery_discharge_entity` | Battery flows, in each direction. |
| `derive_ev_charge_entity` | Energy used to charge the car. |

Use `W` or `kW` for power, `Wh` or `kWh` for energy. An unsupported unit on any configured
component stops the import; check the run report for the reason. For each direction
`derive_invert_<component>` defaults to `false`; set it to `true` only if the source reverses sign.
Per hour, add grid import, solar and battery discharge, then subtract grid export, battery charge
and EV charge. If you derive base load, Octopus Intelligent or a detected dispatch triggers a
health warning when `derive_ev_charge_entity` is unset. This does not stop the import, but without
that component EV charging counts as house base load.

Meter resets can make a single hour look like days of consumption. The hourly ceiling is the
sum of the site's grid import and battery discharge limits. If any connection or battery bank
has no positive effective limit, or any inverter is unconfirmed, the ceiling is 24 kWh per hour.
Readiness uses half that energy limit for each half-hour. Hours above the ceiling and
missing grid-import hours within the rewritten span are carried: the change is zero, the running
total stays the same, and nothing is estimated. Invalid timestamps and values such as NaN and
infinity are treated as missing. Grid import still needs at least one usable row in the span.

A rolling refresh starts at the first whole hour in the window and ends at the last grid-import
hour. If the target already has rows but no usable running total before that span, the refresh
warns and leaves the statistic untouched. It resumes once usable history is older than the window;
if the warning persists, run a full backfill. Only a full backfill or an empty target starts from zero.

### Load model

The add-on includes the optional ML load model. A standalone install needs the `[habits]` extra.
The model uses weather, calendar, recent load and occupancy; if it cannot run, the plan uses
the median slot profile. `ha-spark stats` displays measured forecast accuracy.

| Setting | Default | What it does |
|---|---|---|
| `load_model` | `auto` | `median` always uses the profile, `ml` prefers ML when available, `auto` uses ML only while it beats the median over the trailing 14 days. |
| `buffer_mode` | `fixed` | `quantile` uses the ML forecast spread `(P90 - P50) / P50` instead of `charge_buffer_pct` when ML drives the plan. |
| `latitude`, `longitude` | unset | Open-Meteo coordinates; unset uses Home Assistant's location. Recorded temperatures can cover a provider outage. |

### Context facts

Context facts tell the planner about days when the household will use more or less energy than usual.
From **Settings → Household facts**, pick a kind and enter the first and last day (both count on the
household clock). Keep notes non-private: API clients can read them, and they appear in the plan and
log. Adding or removing a fact requests a replan, but the fact change stays saved even if the replan
fails or is still pending.

You can also use the owner CLI:

```
ha-spark context add away   --from 2026-07-01 --to 2026-07-14 --note Italy
ha-spark context add guests --from 2026-12-24 --to 2026-12-27
ha-spark context add high_usage --from 2026-08-10 --to 2026-08-10 --factor 1.5
ha-spark context list
ha-spark context remove 3
```

`away` uses the factor learned from past away days when there is enough history, or
`away_load_factor` (default 0.4) otherwise. `guests` uses `guests_load_factor` (default 1.3),
and `high_usage`/`low_usage` use the factor you give. Overlapping facts multiply; the forecast
bounds the combined factor to 0.1–3.0. The plan report's forecast line lists every active fact.
Facts change the forecast, not what the operating mode allows the plan to do.

When Ollama is reachable, it extracts the dates as strict JSON, which ha-spark
validates before storing anything. Offline, a deterministic parser handles ISO
dates and phrases like "next week", "this weekend", and "for a fortnight".
Either way, ha-spark repeats the fact back with an undo command. The language
model never controls hardware. Try `ha-spark ask "I am away next week"` and check the dates
it repeats back.

#### Learned habits

ha-spark predicts occupancy from recorded weekday/weekend patterns and learns an away load
factor from past away periods. Until enough history exists it uses `away_load_factor`. The plan
marks the factor when learned. `ha-spark learn-factors` shows the factor, predicted occupancy and
advisory predictions. `get_predictions` reads those predictions; there is no predictions sensor.

### V2L

ha-spark reads V2L but never switches it or assumes you will plug in. On a native site the tally
needs exactly one V2L charger in topology with a power sensor, not `v2l_power_entity`.

**Leave room for V2L in the battery bank's charge limit.** ha-spark doesn't subtract V2L current when
it sets the inverter's charge current
([#1037](https://github.com/Kylevdm/ha-spark/issues/1037)). If both can run at once, set the bank limit so that the two
together stay within what the battery allows.

| Setting | What it must be |
|---|---|
| `v2l_power_entity` | V2L discharge-power sensor (W). Empty (the default) disables the feature. |
| `v2l_round_trip_efficiency` | Charge and discharge conversion losses combined into one efficiency (default `0.85`). ha-spark divides delivered kWh by this to get the energy needed to refill the car. |
| `v2l_peak_rate_gbp` | £/kWh import rate that V2L saves while it runs (default `0.30`). |
| `v2l_offpeak_rate_gbp` | £/kWh cheap rate used to refill the car later (default `0.07`). |
| `v2l_cutoff_time` | Local time the cheap window starts. The unplug notification fires at or after it (default `01:00`). |
| `v2l_notify_service` | Deprecated fallback Home Assistant notify service name without `notify.` (for example, `mobile_app_<device>`), scheduled for removal. `notify_service` takes precedence; this is used only when `notify_service` is blank. |
| `v2l_max_rate_kw` | Integration-owned maximum V2L rate retained in the legacy topology (default `3.0` kW, finite and positive); not used to schedule charging. |
| `v2l_rectifier_efficiency` | Rectifier efficiency from the car's AC output into the house battery (default `0.94`, over 0 to 1). |
| `v2l_charge_kw` | DC rate the rectifier charges the house battery at (default `2.15` kW, must be positive). Sets the "start V2L by" time. |
| `v2l_soc_tolerance_pct` | How many SoC points below the overnight plan's expected path, on an Axle event day, count as the plan having been wrong (default `5`, minimum 0). |

Use the [V2L entities](#entities) for session energy and net saving, which can be negative.
The tally survives restarts and resets on a new day once the car is idle. Only the rectifier
and battery discharge fraction of the car output offsets import. The latter is the square root
of `charge_efficiency`. For live power use the mapped power sensor.

ha-spark sends two kinds of reminders per session, each at most once:

- an unplug reminder at the cutoff, because the cheap window is starting and
  powering the house from the car no longer saves money;
- a reminder to plug the car in to recharge when V2L stops.

**V2L needed.** For a forecast shortfall over 1 kWh, `notify_service` can send one notice in
the three hours before the cheap window and one in the two hours after. The morning check uses
actual SoC without planned daytime purchases. It gives the gap and, if forecast, when the battery
reaches its floor. This works in any mode without a V2L power sensor. With that overnight
shortfall, native charging aims to deliver the remaining need in one half-hour, within the limits,
and tapers to zero at target instead of spreading the charge across the window.

**Axle top-up.** ha-spark may request V2L when an export would still be skipped for lack of energy
after spending the post-event reserve, and overnight charging was capped or event-day SoC is
more than `v2l_soc_tolerance_pct` below the overnight plan. V2L must cost less than the event pays
after refill and conversion losses. The notice gives the gap, car energy and latest start time.
It works whether plugged in or not and repeats only if the gap grows by at least 0.5 kWh.

`ha-spark v2l` prints the tally and reads live power from the add-on's `v2l_power_entity`.
On a native site using only a topology sensor, use the integration's entities and the source
sensor instead. The planner sees the effect of V2L through live SoC.

### Ollama

`ha-spark ask "what does the current plan cost?"` explains computed plans. With a reachable
Ollama provider it uses that model; otherwise it marks the answer `[offline]` and uses the
built-in parser for the questions it recognises. The planner works without Ollama. The model
never controls hardware.

| Setting | Default | What it does |
|---|---|---|
| `ollama_url` | `http://127.0.0.1:11434` | Address of the chosen Ollama server (for example on your tailnet). |
| `ollama_model` | `qwen3:14b` | Model name on that server. |
| `ollama_num_ctx` | 32768 | Context size in tokens. |
| `ollama_timeout`, `ollama_health_timeout` | 120, 2 | Request and availability-check timeouts in seconds. |
| `ha_timeout` | 10 | Home Assistant request timeout in seconds. |

## Operations

Use these checks and procedures to diagnose the plan, device control or stored evidence.

### Health checks

Run `ha-spark health` before enabling control and after transport changes. Exit `0` means all
green, `1` a critical failure, and `2` degraded. Green means the checks passed, not permission to
write or proof that a live export is safe.

| Check | What to look for |
|---|---|
| **Authority owner**, **Operating mode** | Check the switch is settled and the mode is current. Unknown or pending is a warning; unknown mode authority or a failed authority save fails the mode check. If the native snapshot is missing, SoC is unavailable and mode requests are refused until contact returns. |
| **Site pairing** | Check the paired and last refused site IDs. An unreadable record pairs nothing. See [Re-pairing](#re-pairing-after-re-adding-the-integration). |
| **Native SoC**, **Entity config** | A stale, missing, future-dated or untrusted native read fails **Native SoC**. On a native site the add-on's SoC, voltage, charge current and power-switch mappings are not required. |
| **Solis transport** | Native: check for `validated`. Missing validation, a read-only device or unreachable gateway warns. Modbus conflicts show as `gateway_not_owned`; see the integration repair for `modbus_hub_conflict`. A nonempty `solis_control_hub` with a native inverter fails as `inconsistent`. Legacy: see [Solis control](#solis-control). Neither check writes a test schedule. |
| **Export during events** | Native opt-in state, time and stored ratings. Warns if the snapshot is unavailable. |
| **Happy Hour**, **Free Electricity** | Check disabled/not configured, read failures, no booking/session, or current times. Happy Hour also reports the baseline and remaining allowance, or why the allowance is unusable. Free Electricity distinguishes an unenrolled account. |
| **Meter history** | Newest stored Octopus interval and background pull failures. Missing credentials are not a failure. |

The checks also cover Home Assistant, the household clock, load history, storage, Ollama, tariff,
limits, topology, protection evidence and the integration link. Provider summaries don't print
credentials. See Home Assistant **Repairs** for device validation, clock drift, incompatible
versions, authority changes and missing protection evidence.

### Configuration repair

**Protection and optimisation are suspended.** Unreadable, missing or mismatched settings files
without a recoverable previous pair, an unsupported schema, invalid saved inputs or failed seed
can put the add-on in configuration repair. There is no planning, hardware write, hold maintenance,
fallback, clock sync or mode change by the add-on, including on shutdown. Stored holds are not
proof of protection. An Off switch can stay Off; a resident export may be unsupervised. Take
manual control of the equipment as needed. The integration remains a separate authority on
native sites; do not take the add-on's repair status as proof of the inverter's state.

**Recovery:** `ha-spark config import <file>` sends a valid replacement with the current repair
token automatically. Ordinary saves and mode changes are refused. Import cannot bypass fallback
validation or overwrite a newer schema. A message naming a newer writer may indicate a downgrade.
Successful import resumes normal startup; verify protection and the plan before relying on them.

`ha-spark health` reports a failed Configuration check. `ha-spark mode show` and **Mode** show
stored authority as suspended, not enforced by the add-on. `config show` gives the repair reason.
The published read API is unavailable. If seeding found no saved options while the add-on was in
Protect or Optimise, import your saved options through the same repair command. In Observe,
verify any seeded defaults before requesting control.

### SoC integrity and fallback

**Fallback is charge-only, Optimise only, and never available for AlphaESS.** It has no default
current. It doesn't depend on SoC, but holds and the supply guard still take precedence.
On add-on-owned sites, sustained failed SoC checks start the configured Solis fallback below.
On integration-owned sites, `soc_integrity` (untrusted SoC) or `addon_liveness` (lost add-on
contact) starts the [native fallback schedule](#native-fallback-schedule). With
[pack telemetry](#pack-telemetry) mapped, `soc_integrity` counts minutes in which a bank has no
trusted SoC source in use, so a failure in a source that isn't in use never counts, and a change
of source restarts the recovery wait.
Native entry cancels supervision and tries verified export cleanup first; a failed clear still
needs retrying. Contact must hold for five minutes to clear the liveness cause. Native fallback
writes back off for five minutes after three failures.

| Add-on-owned setting | Default | What it does |
|---|---|---|
| `soc_max_report_age_minutes` | 10 | Positive minutes for fresh SoC. An unchanged SoC can remain usable for up to 12 hours if voltage from the same source reports within the age limit. |
| `soc_failure_threshold` | 3 | Consecutive failed observations before requesting fallback; integer at least 1. A good check resets the count before entry. |
| `soc_recovery_minutes` | 10 | Continuous passing observations to start recovery; integer at least 1 minute. SoC report times must not go backwards and must advance at least once; voltage liveness alone is not recovery. |
| `solis_fallback_current_a` | blank | Explicit current, 1 to 62.5 A. Programs only the configured cheap window. Refused if above effective inverter, bank or supply limits, not silently clamped. |

From the first failed observation, SoC-derived programming is blocked. Without a valid fallback,
no fallback charge is programmed. Reports distinguish requested, verified and failed fallback;
only read-back verifies it. Clearing the causes is not enough: a fresh plan must apply and read
back. The add-on retries failed fallback and recovery writes each minute. Its failure count
and fallback status survive restart, but recovery progress does not. In Observe, recovery by
computation alone does not program charging.

On add-on-owned sites `battery_power_entity` adds a consistency check each minute. An unexplained
jump over two percentage points, or unchanged SoC after two points of energy flow, fails. Two
confirming reads of a rejected changed value can indicate BMS recalibration. Missing power skips
that interval. The energy comparison starts over on restart.

V2L feeds the battery directly, so the inverter alone does not see it. A non-negative V2L power
report in W within 120 seconds counts towards explaining an SoC change and offsets signed battery
power in the stuck-SoC check. On add-on-owned sites set `v2l_power_entity` and
`battery_power_discharge_sign`; on integration-owned sites set the topology's V2L power sensor.
Missing or invalid V2L readings do not relax the check.

### Export notices

For add-on notices configure `notify_service`; legacy V2L can fall back to `v2l_notify_service`.
Native export lifecycle notices from the add-on use `notify_service` only. Keep this separate
from the integration's [Notify target](#native-notify-target).

Expect one notice for event acceptance, verified start, verified cleanup or abort.
Native notices can include transitions while the add-on was down. Arming alone sends none. A
clock hold is retried until the event ends. **Axle export held: write not verified** is retried until
the event starts. An event that starts while still held is always aborted. An abort after that notice
blocks the event on that inverter for good, even if you supervise it again. You get one abort notice
per event, so if one was already sent, none follows the held notice. **After any other abort, a later
plan or supervision can still arm the event.** An abort notice or a missed
start doesn't mean the export is over: end supervision and check the window. A trip reports
**site export over limit**, not verified cleanup, and sets the
[stop latch](#native-supervised-export). A notice is never proof of successful hardware writes.

### Supply guard

The site's authority owner determines which supply guard writes. The integration
writes on integration-owned sites; the daemon writes on add-on-owned sites.
Neither guard ever starts a charge.

**Companion integration guard.** Saving a topology starts the integration's own
guard loop for each grid connection. It reacts to grid-power reports rather
than a fixed tick and keeps running while the add-on is down. It needs a supply
import limit above 0, a grid-power sensor (W or kW, positive import) and an
inverter grid-port or battery power sensor on that connection; other load is
site import minus the inverters' measured import. A reading counts as missing
when it is unavailable, non-numeric or older than 60 s. The V2L charger is
ignored, because car energy is not grid import.

On add-on-owned sites this guard only displays; on integration-owned sites it
cuts and restores charging through the native write boundary, using its own
authority store. It marks a cut after 2 consecutive readings with site import
more than 200 W above the supply limit, showing an allowance of the supply limit
minus measured other load (never below zero). When the add-on is the confirmed owner,
the integration clears a display-only cut after 5 continuous minutes with at least 200 W
of supply headroom, without spending a restore. Native restores need 5 continuous minutes
with available charging power at least 200 W above the requested charge. Unconfirmed
ownership cannot clear a saved cut or spend the restore budget. The budget still resets at
the start of the next household day.
Native writes run only in Protect or Optimise, with at most 48 restores per household
day and one latched 50% cut after 2 minutes of missing readings when supply
headroom was already short. These are charging safeguards, not the export tripwire:
missing export readings never cut export.

During manual control, restores are capped at the owner's latest requested charge current.
If a cut is active when you start manual control, the guard won't raise that inverter's
current on its own. Home Assistant shows a repair on the affected connection. Set the
charge current yourself to restore charging.

Guard entities are listed under [Entities](#entities). The diagnostics show cuts, restores and
readings. In native Observe the guard displays a simulated limit without saving a cut, and
clears that display after 5 continuous minutes with at least 200 W of supply headroom. A new
active mode starts without that simulated cut. The plan never uses the live allowance.

**Add-on daemon guard.** If an EV dispatch overlaps timed charging on an add-on-owned site,
total draw can exceed what the main fuse should carry. Set
`grid_power_entity` to a whole-house supply power sensor (W). On every tick
inside the charge window, the daemon then lowers the timed-charge current to
keep total draw under the effective connection import limit
and raises it toward the planned current as supply room returns. With legacy limits, it uses
`supply_max_current_a` and `supply_voltage_v`. Leave `grid_power_entity` blank to disable it.

While the accepted topology record is unreadable, the daemon guard uses
`supply_max_current_a` at `supply_voltage_v` as its limit (both must be finite
and positive, otherwise it writes nothing). It cuts the charge current to 0 A
only while a fresh reading exceeds that limit: a finite value in W
(`unit_of_measurement` `W`) whose `last_reported` is no more than 60 s old and
no more than 5 s in the future. A missing, stale or future-dated reading, or one
under the limit, writes nothing, and it never raises the current until the
record is readable again. The cut still follows the operating mode and is read
back. **Known gap:** an accepted native connection limit lower than
`supply_max_current_a` isn't enforced while the record is unreadable.

### Hold evidence

Only fresh EV or dispatch evidence can start a hold. Charging, Boosting or Delivering can start
an EV hold even without a dispatch; eco+ Diverting does not. A verified charge window with fresh
battery evidence showing no discharge can prevent a new EV hold, but cannot clear a confirmed
one, except through the window-start release. A hold outranks fallback and export.

**A needed overnight charge runs from the start of the window**, on an integration-owned site in
Optimise. An EV or dispatch hold that started earlier is released once the inverter's charge window
opens, if the plan's latest verified window for that inverter asks for a charge (an apply in the last
40 minutes) and no battery is seen discharging. The integration sends **ha-spark protection** once.
For the rest of that window no new hold starts unless the battery is seen discharging, a fresh read of
the window fails, the site leaves Optimise or the authority epoch changes. Once discharge is seen,
holds work as usual until the window ends. A live dispatch handover is left alone.

**Known gap:** a dispatch that starts inside the overnight charge window starts no dispatch hold, not
even for the part after the window ends
([#1029](https://github.com/Kylevdm/ha-spark/issues/1029)). Only an EV hold protects the battery then,
and it needs a fresh EV charging status.

An EV hold survives stale evidence and restart. It needs five distinct, strictly advancing fresh
reports of not charging to clear, or an explicit owner handover. Stale or backwards reports reset
clearance, and equal times cannot advance it. On integration-owned sites only the EV source's
**own** reports count. On add-on-owned sites the reports of its liveness sibling count too, so a
status that stays at not charging can clear the hold. A dispatch hold
can end on fresh trusted clear evidence, at its last trusted end or on explicit owner handover.
During an outage it retains its last trusted end. An unreadable schedule is not an empty one.
Native Kraken evidence has [additional requirements](#native-protection-evidence).

Choose an `ev_liveness_entity` for EV status, plug and EV power and a `dispatch_liveness_entity`
for live dispatch and adjusted rate if those sources report only when they change. Pick a sibling
from the same integration and device that reports regularly. Own fresh reports take precedence.
A sibling can rescue a known own report at most 12 hours old if the sibling itself is within the
source's age limit. Neither report may be future-dated. Unknown or unavailable states cannot be
rescued or supply liveness. Battery direction and grid power do not use siblings. Only HA
`last_reported` counts for entity sources; rereading a cached value does not make it fresh.

| Add-on-owned setting | Default (seconds) | Source |
|---|---|---|
| `ev_status_max_age_seconds` | 300 | Charging status |
| `ev_plug_max_age_seconds` | 300 | Plug status |
| `ev_power_max_age_seconds` | 300 | Car power |
| `live_dispatch_max_age_seconds` | 300 | `dispatch_entity` |
| `adjusted_rate_max_age_seconds` | 300 | `octopus_rate_entity` |
| `dispatch_grid_power_max_age_seconds` | 300 | Dispatch grid draw |
| `battery_power_max_age_seconds` | 300 | Battery direction |
| `octopus_dispatch_max_age_seconds` | 2700 | Last successful Octopus API dispatch fetch |

For these settings the age must be over 0 and at most 86400 seconds. An explicitly unset age
means unknown, not unlimited. On native sites use the integration evidence options instead.
Health's **Evidence** rows show freshness, age, limit, whether a sibling was used and battery
direction. For a supplier read the CLI reports its own read, not the daemon's last fetch.

For legacy battery direction set `battery_power_discharge_sign` to `positive` or `negative`
(no default) based on your own sensor. With `positive`, positive W is discharge; `negative`
reverses it. Less than 50 W in either direction is idle. A missing sign, invalid value or unit
other than explicit W means unknown direction. Freshness and direction are checked separately.

On add-on-owned sites `ev_power_entity` measures direct car draw and `dispatch_grid_power_entity`
measures independent grid import. Set `dispatch_grid_power_invert: true` for an import-negative
meter. In a dispatch, car draw of at least 1.4 kW or grid import at least 3 kW above the daily
average forecast house load confirms draw. After ten minutes an otherwise uncorroborated dispatch
is released only if both readings fall below those thresholds. Missing evidence retains it;
fresh dispatch, adjusted rate, charging status and plug evidence can still retain it.

#### Legacy hold release and shutdown

On add-on-owned Solis sites the daemon reconciles the power switch each minute. It turns Off
for a hold, and releases only a hold it recorded. It never releases an owner-Off switch as a
hold. If ha-spark restarts after saving a hold but before confirming its Off write, and then finds
the switch already Off, it can't tell its own Off from yours. It keeps the hold, never turns that
switch back On, and sends **ha-spark hold not confirmed** once. Turn the power switch On yourself
when the battery may discharge again. For a new EV hold inside the overnight window, the resident Slot 1 window must read back
fresh for the no-discharge exception. Unchanged window readings can use the overlay clock for
liveness within `battery_power_max_age_seconds`, for up to 12 hours from their own report.

A release writes On only if the switch reads On or Off and the receiving schedule is verified:
the resident Slot 1 schedule in Protect, a fresh applied plan in Optimise, or the verified
fallback while active. If release is refused, the hold remains and health reports why. A remap
keeps the original hold and never redirects release to the replacement entity. Move to Observe
before using the new mapping. `hold_degraded_minutes` (default 60, range 5 to 1440) controls
notice timing for a retained hold with stale evidence or a refused release. Notices are sent once
per episode across restarts. Fresh evidence or a verified release re-arms the respective notice.

After running a plan, a clean **add-on** shutdown attempts a safe state only on an add-on-owned
site in Optimise and only when the write gate permits. It restores the cheap charge window,
empties the discharge window (`00:00` to `00:00`) unless a verified export's event hasn't ended, and
turns the switch On if it can read it. With a recorded EV hold or a dispatch end still ahead, it
restores only the charge window, leaves the switch as it is, sends a notice and reconciles the hold
on restart. The running daemon also turns the switch On, in Protect or Optimise, if dispatch data is
still untrusted after the last known dispatch ends and no EV hold applies. **With no hold recorded,
both can turn On a switch you turned Off yourself**
([#1035](https://github.com/Kylevdm/ha-spark/issues/1035)). To keep it Off, choose Observe first.
On an integration-owned site the add-on does not write a safe state; the integration can keep
protection while Home Assistant runs. A forced stop or outage isn't a verified handover.
To hand a legacy inverter back to other automations, choose Observe while the car isn't charging and
wait for the verified handover. Leaving Optimise writes your fallback schedule, not the one you had
before ha-spark. Restore the settings you [wrote down](#before-enabling-control), with the discharge
current before any discharge window. Check that they read back, and only then enable the automations.

### Add-on commands

`ha-spark plan --apply` and `ha-spark run --once` ask the running daemon to plan and act only as
allowed by the current mode, hold and fallback. They are not overrides. `ha-spark run` starts the
long-running daemon; don't start a second one inside a running add-on. Requests normally run on
its next tick, within 60 seconds. The owner socket (`ha_spark.sock`, mode `0600`) is local to the
data directory, not an HTTP endpoint.

Without a reachable daemon the one-shot commands can print a preview and refuse to write with
exit 0. Don't infer a write from exit status. `ha-spark solis sync-clock` sets and verifies the
household clock on authorised Solis devices; it exits 0 when verified, 1 if not written or
verified, and 2 on a non-Solis legacy install.

### Integration and ingress connections

The companion integration uses Supervisor discovery and a per-boot credential on internal port
8099, not the owner's read API. Do not publish it. The two halves support API versions 1 through 10;
newer features need the versions stated with their setup steps. If a repair reports version
skew, update the mismatched half and restart it. A compatible heartbeat clears the repair.
The add-on reports the link unreachable after 90 seconds without a snapshot; this is separate
from the integration's **Add-on connected** timeout.

Home Assistant ingress serves the app and its own `/api/*` routes, not the API client tools.
Standalone binds its diagnostic listener to loopback (`127.0.0.1:8099`), without ingress settings
or mode controls. For remote reads use [API clients](#api-clients-read-only), not the app's
internal endpoints.

### API clients (read-only)

The agent surface lets other programs read ha-spark's data. It is off by
default. To enable it, run `ha-spark config set agent_surface=on
agent_expose_port=true`, map `8098/tcp` to host port **8098** in the
add-on's **Network** settings, and restart the add-on. Leave the port
unmapped unless you use it. Neither Home
Assistant ingress nor the standalone/dev listener serves `/agent/*` or `/mcp`.

#### Manage clients

Give each program its own named client. Create and revoke clients in
**Settings → API clients**, even while the published API is off. The token
appears once in a pop-up. If you lose it, revoke the client and create one
with a new name: a revoked name stays taken.

You can also run these commands as the owner from a shell in the add-on
container, with the ha-spark daemon running. The CLI uses the owner-only Unix
socket, not HTTP.

```sh
ha-spark api-client create NAME
ha-spark api-client list
ha-spark api-client revoke NAME
ha-spark api-client set-level NAME read
```

Replace `NAME` with a unique name of 1 to 32 lowercase letters, digits, underscores
or hyphens. `create` prints the bare token once; save it securely for that program.
ha-spark stores only a hash of the token. `list` prints a JSON array with
`name`, `level`, `created_at`, `last_authenticated_at` and `revoked_at` for each
client, never its token. `revoke` permanently stops that token from working
without affecting other clients. `revoke` and `set-level` print nothing on
success. If the credential store can't be read or written, commands report it as
unavailable rather than as a name conflict. All clients are `read`. Replace obsolete shared credentials with named clients.

#### What clients can read

| MCP tool | REST endpoint | Result |
|---|---|---|
| `get_plan` | `GET /agent/plan` | The last plan as sensor-style entities plus a text explanation; `actions` is always empty |
| `get_state` | `GET /agent/state` | Snapshot inputs, devices and the confirmed operating mode (`authority_unknown` if unconfirmed) |
| `get_forecast` | `GET /agent/forecast` | The base-load forecast used for that plan |
| `get_predictions` | `GET /agent/predictions` | Advisory predictions |
| `get_context` | `GET /agent/context` | Recorded household facts |
| `get_statistics` | `GET /agent/statistics` | Measured energy, cost, battery savings, Axle earnings, delivery rate and event outcomes |

Plan, state and forecast reads use the daemon's last plan snapshot, not a fresh
computation. `generated_at` is the snapshot time, or null before the first plan. State and
forecast may be unavailable with no stored plan run.

`get_statistics(range, at)` accepts `day`, `week`, `month`, `year` or `all` for
`range`. Omit `at` to use today on the household clock, or pass `YYYY-MM-DD`.
The current period is counted up to now, with the same figures and coverage as
`stats` and `/api/history` (see [Statistics](#statistics)).

There is no client health endpoint. Clients cannot submit a replan, add facts,
change settings or the operating mode, or control devices. The companion
integration does not accept API client tokens.

#### Reach the port over Tailscale

- **Path A: Direct over the tailnet.** Map port 8098 as above. From a device on
  your tailnet, use the Home Assistant host's tailnet IP or MagicDNS name, for
  example `http://100.x.y.z:8098`. Tailscale encrypts the tailnet leg.
- **Path B: HTTPS with Tailscale Serve (optional).** Use the Home Assistant
  [Tailscale app's documentation](https://github.com/hassio-addons/addon-tailscale/blob/main/tailscale/DOCS.md)
  to configure its `services` option to serve HTTPS on the tailnet and forward
  to `http://127.0.0.1:8098`. This needs `advertise_tags` and tailnet admin
  approval. Use the app's `https://homeassistant.tailnet-name.ts.net` address
  with the same API paths.

**Warning: mapping port 8098 exposes plain HTTP on the LAN on every host
interface, even with Path B.** A client using the mapped port over the LAN
sends its bearer token in clear text. Restrict access to the mapped port.
ha-spark provides no TLS or tailnet detection. Do not publish this port through
Tailscale Funnel, Nabu Casa or a public reverse proxy.

Tailscale is only a transport: it does not bypass authentication. Every
request requires `Authorization: Bearer <token>`, including `/openapi.json`
and requests to unknown paths. An invalid or missing token gets `401` with
`{"detail": "unauthorized"}` and `WWW-Authenticate: Bearer`, or `429` with
`{"detail": "too many failed attempts"}` and `Retry-After` during backoff.
After authentication, MCP requests with an `Origin` header get `403` before
the agent surface is checked. If the surface is off, requests get `404`,
including the schema. Otherwise only the exact REST paths and methods listed
above, `GET /openapi.json` and the exact MCP path `/mcp/` are admitted. The MCP
SDK handles methods on `/mcp/`; other paths, methods or slash variants get
`404`, with no redirects. An MCP tool outside the read set returns `Unknown tool`.

Use `http://<host-tailnet-ip>:8098/agent/...` for REST and
`http://<host-tailnet-ip>:8098/mcp/` for MCP (Streamable HTTP). For example,
with the token loaded securely into `HA_SPARK_API_TOKEN` on the client:

```sh
curl --fail --header "Authorization: Bearer ${HA_SPARK_API_TOKEN}" \
  'http://100.x.y.z:8098/agent/plan'
```

#### Client compatibility

Claude's hosted connectors need a reachable server, not a LAN-only or tailnet-only address.
Home Assistant's MCP client expects OAuth and does not accept these bearer tokens. Do not expose
this listener publicly to work around client limitations.

### Data

The add-on keeps history in `/data/ha_spark.db` across restarts and updates. Standalone chooses
the path at startup with `DB_PATH`; neither settings nor import can move the database or data
directory. If importing a legacy file with a non-default database path into the add-on, move
the database to the fixed location first. Settings, secrets and the last accepted topology
(`ha_spark_topology.json`) live beside it. Use supported import and pairing commands rather
than hand-editing saved records. See the
[authority switch warnings](#native-solis-setup-and-authority-switch) before any restoration.

#### Energy ledger

The ledger stores one row per half-hour slot, forever. Each row holds measured
grid import, grid export, solar generation, battery charge, battery discharge,
EV charge and V2L, plus derived house load and derived base load. It also holds
the import and export rates captured at slot close, the Free Electricity or
Happy Hour session evidence from that revision, and a provenance label per
component. Rows are never repriced and never pruned.

The boundary tick is the source of record: the daemon reads each component's
cumulative counter and stores the delta from the previous boundary. A reset or
untrusted reading excludes that component for the slot. Slots the boundary tick
missed are filled after day close from HA's five-minute statistics (about ten
days of retention) and marked `statistics_fill`; boundary values are never
overwritten. Pre-install history is backfilled once from hourly HA long-term
statistics, up to 400 days back, split across each hour's two slots and marked
`hourly_backfill`. It runs when the daemon starts, is retried until it
completes, and never overwrites a slot the ledger already holds;
those rows count toward energy totals but have no captured rates and so are
unpriced. Missed boundaries with valid readings on both sides are distributed
across the gap and marked `distributed`; distributed slots are left unpriced.
A slot never fills from a forecast.

#### Repair data

Use **Settings → Meter history → Repair data** or `ha-spark repair-stats`, one run at a time.
The button runs in the background; the CLI waits for the result. It
re-checks closed days, rejects implausible values and refills gaps from five-minute Home
Assistant statistics where available, otherwise hourly history beyond retention. Passing
values, captured rates and session evidence stay untouched. Only the ledger changes. The
result shows days checked, slots fixed and gaps left. A failed read leaves those gaps. A run
stale for six hours counts as failed so you can start another.

#### Meter history

With `octopus_api_key`, `octopus_mpan` and `octopus_meter_serial`, the add-on fetches published
grid-import intervals. It fills incomplete days in the last seven days, or catches up from the
newest stored interval after a longer gap. Failure appears in **Meter history** in health and
retries hourly. The meter store reconciles `stats`; it never feeds the load forecast.

In the Home Assistant add-on page, **Settings → Meter history → Pull now** lets an owner
check for new readings without waiting for the next hourly retry. The button won't contact
Octopus if readings are up to date, meter details are missing, or the last attempt was less
than a minute ago. Only one add-on pull can run at a time. You can leave the page while it
runs; return to see the stored range and pull result. If the request outcome is unknown,
reload the page before trying again. Pulling changes no settings, operating mode or device.

`ha-spark pull-consumption [--days N]` fetches from the newest stored interval, or N days back
when empty (default 30). `ha-spark import-csv PATH [PATH ...]` imports Octopus half-hour CSV
exports into the same store. One invalid file rejects the batch.

### Statistics

Statistics compares measured flows, cost, forecast accuracy and Battery savings. The screen,
`ha-spark stats` and the read API use the same ledger and coverage rules. Read failures are
reported as unavailable; the CLI exits 1 if the ledger or Axle history can't be read.

#### Statistics from the CLI

Use `ha-spark stats --range day|week|month|year|all [--at YYYY-MM-DD]` (choose one range).
Read-only. `day` shows half-hour slots; `week` and `month` show days;
`year` and `all` show months. Weeks start on Monday. `all` runs from the first
ledger month through now. `--at` defaults to today on the household clock.

The output lists flows with provenance, totals, energy coverage, grid-import
fill counts, load accuracy (vs derived base load, beside `median`), evening-plan
solar accuracy (per-slot P10/P50/P90 for `day`, totals otherwise), slot costs
(day only), the cost formulas,
cost totals and coverage, estimated Axle earnings per day, the event delivery
rate and meter reconciliation. Bad `--at` exits 2; an unreadable ledger or
Axle history exits 1.

#### Coverage

Energy coverage is the share of half-hours with trustworthy measurements for
both house load and base load. Cost coverage is the share of all half-hours in
the range that were priced: a priced half-hour needs trustworthy measurements,
captured import and export rates and no unpriced reason. Each energy flow
totals its own measured half-hours. House load, base load and costs use only
half-hours where everything they need was measured, so on a partly covered day
the flows may not add up to house load. A gap, reset, non-finite or wrong-unit
reading is marked and left out, never presented as zero. The one exception is
solar at day close: a missing solar reading counts as 0 when the sun is down
for the whole half-hour, if the sensor reported at other times that day and the
site location is known. Unpriced reasons include missing rates,
missing slots, distributed energy and Axle events whose window contains a gap.

Rates are captured from the plan's half-hour tariff layout. When the load
forecast is a daily total with no half-hour shape (the daily load model), a plan
has no such layout, so no rates are captured and every slot stays unpriced as
`no_tariff_geometry`, even on a fixed tariff. Energy totals and coverage are not
affected; only cost and Battery savings are left out.

Every surface counts a period only up to now: a day, week, month or year that
contains the current time ends at the current time, whichever date in it you
ask for, so its coverage is "so far". A past period is counted whole. `all`
always runs to now. A future period is a 400 from `/api/history`; `stats` and
`get_statistics` count it whole, as gaps.

#### Battery savings

For each priced half-hour:

```text
Actual cost = (import - free import) × import rate
              - export × export rate
              - Axle earnings (estimated)

No-battery cost = (max(0, house - solar) - no-battery free import) × import rate
                  - max(0, solar - house) × export rate

Battery savings = no-battery cost - actual cost
```

Battery savings credits the battery and ha-spark together. Standing charges are
excluded. Free Electricity covers all import in the session; Happy Hour covers
up to 16 kWh per booked hour, tracked separately for actual and no-battery
import. A hold or Axle event that stopped the plan using the session does not
remove the credit.

**Free-session value** prices free import at the normal rate for those slots. Only the extra
free import enabled by the battery contributes to Battery savings. Do not add the two figures.

#### Axle earnings and delivery rate

Accepted export events are recorded on add-on-owned and integration-owned sites
with their window, direction, committed energy, event rate and lifecycle state.
If ha-spark first sees an acceptance more than two minutes after it happened
(for example after the add-on was down), the committed energy is recorded as
unknown rather than taken from a later plan, so that event's outcome shows
`unknown`. Recent supplier reads are stored, so a cancellation is still
recognised across a restart.
Outcome and delivered energy are worked out from the ledger each time
statistics are read, so a later fill can change them. Estimated earnings multiply grid export
measured in the window by the recorded event rate. This credits actual cost and Battery savings;
it is not Axle's settlement figure. A day with at least one event that has an
estimate shows its earnings, £0 included; a day with no events shows no
earnings line, and a day whose event has no estimate shows `unknown`, never £0.

Outcome is `delivered` at 90% or more of committed energy, `partial` at 10% or
more, `missed` below 10%, `cancelled` if the event was cancelled, and `unknown`
when no committed energy was recorded or the window's evidence is incomplete.
A gap in any cost component anywhere in the event's window leaves the event
`unknown`, without an estimate, and its slots unpriced.
Delivery rate = delivered / (delivered + partial + missed); it is `unknown` if
none of those outcomes occurred.

#### Forecast ledger

`ha-spark stats` compares stored forecasts with measured base load, showing daily error and
per-slot shape error. Readiness compares against Home Assistant recorder evidence, so its mean
absolute error can differ slightly. Both use the same forecast for a day. `load_model: auto`
uses its own check against Home Assistant load statistics. Occupancy, heat-pump energy and
outdoor temperature are sampled every 30 minutes from the optional entity mappings.

### Readiness recording

In Observe the daemon records evidence for the readiness recommendation. It captures the plan
in force at each half-hour start (within five minutes) and samples the supply guard inside the
charge window. Missed slots, unknown holds and untrusted SoC are not replaced with forecasts.
Mid-slot replans don't rewrite the record.

After day close it joins measured energy and battery evidence. A missing configured measurement
excludes the day; unconfigured EV or V2L counts as zero. Hourly measurements can be split across
two half-hours and are marked. Non-Observe slots, gaps or missing boundary evidence also exclude
the day. Joins retry while Home Assistant's five-minute statistics remain (about ten days).

`ha-spark readiness slots [--days N]` lists starts and gaps, default seven household days through
the current slot. `ha-spark readiness coverage [--days N]` lists measured, hourly-spread, missing
and substituted evidence plus exclusions (default 21 days). Both read stored evidence only.

### Readiness evaluation

`ha-spark readiness show` prints the current verdict, measurements, qualifying
household-local days and excluded days with reasons. It reads existing evidence
only: no HA connection, database creation, notice or authority change.

After replacing base-load history, run `ha-spark readiness exclude-before YYYY-MM-DD` once
with the rebuild date in the household time zone (today or earlier). This records a local
cutoff. Days before it stay stored with the exclusion reason `base-load rebuild`, even if
recorded later. They contribute nothing to the window, scores, breaches or guard coverage.
The date itself remains eligible. The latest cutoff applies; repeating the same date or
rerunning the rebuild does not advance it.

The daemon uses the latest qualifying days, not a calendar span. Each needs an eligible
measured day, replayable intents and a driving forecast issued before the day started. Cost
replay adjusts for ending battery energy at the next cheap rate. Forecast mean absolute error
compares the driving model with the paired median on the same days. Zero-filled load excludes
the day. Median-driven days, model changes, missing paired forecasts or zero median error give
insufficient evidence. Missing days do not count as successes.

| Setting | Default | Validation / meaning |
| --- | --- | --- |
| `readiness_window_days` | `21` | Positive integer; latest qualifying household-local days required |
| `readiness_mae_improvement_pct` | `10` | 0 to 100%; minimum MAE improvement over the median |
| `readiness_max_cost_delta` | `0.0` | Finite GBP; maximum total replay minus incumbent cost |
| `readiness_min_guard_coverage_pct` | `90` | 0 to 100%; valid guard samples / expected in-window minute ticks |

Passing requires cost delta at or below the threshold, zero would-have-breached
guard events, sufficient guard coverage and the forecast improvement margin.
Measured failures take precedence over insufficient evidence. The first pass
persists a notice flag before sending a notice with the numbers to the configured
notify target (or an HA persistent notification). Further passes do not resend;
only a failing evaluation re-arms it, not insufficient evidence. Delivery or
recording failures are isolated. Readiness is a recommendation: it never changes
the operating mode, authority epoch, holds or hardware behaviour.
