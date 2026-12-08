# ha-spark

Local-first battery charge planner for Home Assistant. Every half-hour (local
time) it re-forecasts household load and solar generation and resizes the
overnight cheap-rate charge. The site operating mode (Observe, Protect or
Optimise) determines which automatic hardware writes are authorised. Every
fresh install starts in Observe: it previews plans without changing hardware.
Settings, presets and agent requests cannot change the operating mode.

## Installation

1. In Home Assistant go to **Settings → Add-ons → Add-on Store → ⋮ →
   Repositories** and add `https://github.com/Kylevdm/ha-spark`.
2. Install the **ha-spark** add-on. Home Assistant builds the image on your
   machine, so the first install takes a few minutes.
3. Start the add-on in Observe, then configure ha-spark's own store through
   `ha-spark config` (see below). The add-on **Configuration** tab holds only
   `log_level`; it is not an editor for runtime settings.

## Companion integration

The companion integration holds the site's topology and limits, runs the supply
guard, and gives ha-spark's entities a place in Home Assistant's entity
registry, on one **ha-spark** service device.

1. In HACS, open **Custom repositories**, add
   `https://github.com/Kylevdm/ha-spark`, and choose category **Integration**.
2. Download **ha-spark**, then restart Home Assistant.
3. With the add-on running, open **Settings → Devices & services** and accept
   the discovered **ha-spark** integration.

The add-on announces itself through Supervisor discovery. There is one entry
per site, and an add-on restart reconnects it without another confirmation.
Adding the integration manually points you to the add-on; there is no manual
host, port or token form. Standalone installs do not have an integration yet.
Describe your grid connections, battery banks, inverters, V2L charger and major
loads under **Options → Site topology and limits** (see below). Installing the
integration does not change the operating mode or any hardware control.

### Native Solis setup and authority switch

The integration connects directly to a Solis gateway and must be its only
Modbus client. Native transport supports Solis only; AlphaESS remains legacy.
Use the [migration and rollback runbook](../docs/runbooks/solis-native-migration.md)
for an existing installation. Do not connect the native client alongside the
legacy overlay or another Modbus client.

1. Finish a verified handover to Observe, with no holds or transition. Keep
   both the add-on and integration running during the authority switch.
2. Disconnect the other gateway clients, remove the legacy overlay and restart
   Home Assistant. Explicitly clear `solis_control_hub` in the add-on settings.
3. In **Options → Site topology and limits → Inverters**, choose
   `transport: native`, `driver_kind: solis`, and enter `gateway_host`,
   `gateway_port` and `gateway_unit_id`. Confirm the inverter limits. Complete
   **Connect native Solis**, then save the topology. Continuing probes identity
   and gateway caching; saving records your gateway ownership claim. This
   claim is your statement, not proof that another client is disconnected.
4. Check device validation and repairs. Unsupported identity or firmware,
   caching, an unreachable gateway or a missing claim leaves the device
   read-only: readings continue, but writes are refused. Disable gateway
   storage caching, not a safety guard, before Re-probing. The refusal reason
   `modbus_hub_conflict` means Home Assistant's own `modbus` integration has a
   hub or connection on the claimed gateway host and port, or is loaded but its
   connections cannot be read. A self-clearing repair explains which condition
   applies; reads continue and all native writes stay blocked. Matching uses the
   host as written, case-insensitively: a hostname and its IP address do not
   match. Third-party Modbus integrations are **not detected**; disconnecting
   them in step 2 remains mandatory. An owner edit to a native charge,
   discharge or power control while an authority transition is pending is
   refused as `transition_in_progress`; retry once the mode change settles.
5. Wait for the authority switch to settle in Observe. All inverters native
   means integration ownership; any legacy inverter, or no inverter, means
   add-on ownership. Both peers need API v4, Observe, no holds and no
   transition; the reverse switch also requires no manual session. The
   integration saves `pending_integration`, the add-on retires its authority
   store, and the integration initialises fresh authority in Observe. The
   reverse uses `pending_addon` and fresh add-on authority in Observe. Pending
   or unknown ownership grants no writes. Do not edit authority files to
   bypass a failed switch.
6. Configure **Native protection evidence**, **Native fallback schedule** and
   **Native SoC trust policy** in Options. Check `ha-spark health`, limits and
   repairs in Observe before explicitly choosing Protect or Optimise.

On an integration-owned site the integration's authority store is the write
gate. The add-on sends typed device intents with the authority epoch; it never
writes hardware directly. Its own supply guard, hold reconcile, SoC monitor,
and clock sync do not run for that site. The V2L tally and notifications still
run; they write no hardware. They read the power sensor of the topology's V2L
charger, not `v2l_power_entity`, and run only when exactly one V2L charger has
a power sensor. Native charge writes,
including fallback and guard changes, share the same limit checks and exact
read-back. A read-only device prevents entry to Protect or Optimise. Optimise
also needs a live add-on session, trusted and recovered SoC, and valid fallback.
Observe writes nothing; completing Setup or changing topology never escalates
it.

The native inverter's previous-period energy sensors (yesterday, last month
and last year) are disabled by default and have no state class, so they keep
no long-term statistics. The lifetime totals keep `total_increasing`; use them
for the Energy dashboard. A lifetime total that reads zero, or less than its
last value since the integration loaded (as can happen for one poll after a
reconnect), shows as unavailable while it does, instead of a false meter reset.
If you enabled a previous-period sensor before this
change, Home Assistant may show a "no longer has a state class" repair for it.
Fix it in **Developer tools → Statistics**, which offers to delete the old
long-term statistics. History and the current value are unaffected.

Disabling the integration hands over to Observe and releases any active hold.
Removing it does not: Home Assistant unloads the integration first, so the
release is refused and an active hold stays in place, with an **ha-spark
handover incomplete** notification. To stop protection, call
`ha_spark.set_observe` and wait for the handover to complete, or disable the
integration, before you remove it. If a hold was left in place, the inverter's
power switch stays Off until you turn it back On with the inverter's own
controls.

### Owner services and temporary manual control

For integration-owned sites, Home Assistant exposes these `ha_spark` services:

| Service | Purpose |
|---|---|
| `ha_spark.set_observe` | Request a verified handover to Observe |
| `ha_spark.start_manual_control` | Start temporary manual control from Protect or Optimise |
| `ha_spark.resume_control` | End manual control using current conditions, never an old plan |
| `ha_spark.reprobe` | Re-read identity and test caching for `inverter_id` |
| `ha_spark.set_export_during_events` | Turn **Export during events** on or off (`enabled`); see below |
| `ha_spark.commands_pending` | Prompt a fetch from the authenticated add-on channel; accepts no command data and grants no authority |

Except for the fetch prompt, these services require a non-system Home Assistant
administrator. There is no service to enter Protect or Optimise or to supply a
plan; use the operating-mode page for escalation. Re-probe is not permission
to write and does not clear a stop latch.

`start_manual_control` accepts `duration: one_hour` (default),
`until_tomorrow` or `until_resumed`, and `keep_protection: true` by default.
With `keep_protection: false`, `override_soc_trust: true` lets your own charge
current and charge window edits through while battery SoC is untrusted; the
battery's own BMS limits, the site and bank limits, the supply guard and
read-back still apply, and the planner, fallback and dated windows still refuse
on untrusted SoC. After a supply-guard cut, the guard restores your charge
current up to the value you set in this session; a current set from the
inverter's own app, or before a Home Assistant restart, is not restored until
you set it again. It covers only the inverters you edit. Discharge edits never
depend on SoC trust. The override ends with the session.
**Options → Manual control deadline** sets `manual_until_time` and
`household_time_zone`; it affects future handovers, not an existing deadline.
`until_tomorrow` means the next occurrence of that household-clock time.
Starting manual control cancels native export. Kept protection still owns the
power switch; the supply guard still limits charging. Resuming Optimise needs
a fresh verified plan or the fallback charging schedule; resuming Protect
leaves charging edits in place.

Native charge-current and schedule controls are owner-editable only when their
mode permits it. Discharge controls require a manual session, and editing the
power switch requires protection to have handed it over. Entity availability
is not write permission: the same authority, limits, validation and read-back
checks apply. Do not use manual control as a way to run a supervised export.

### Native fallback and protection evidence

**Options → Native fallback schedule** saves `window_start` and `window_end` as HH:MM (for example `23:30`), and an explicit `current_<inverter_id>` for every native inverter. There is no
default current. Use a cheap window on the household clock. Validation checks
each current against the inverter's effective limit and 62.5 A register
ceiling, the combined bank limit, and site import including one-way charge
efficiency; accepted currents are rounded down to whole amps. AlphaESS never
gets this fallback.

In Optimise, `addon_liveness` or `soc_integrity` starts the fallback charging
schedule. It is charge-only, does not depend on trusted SoC and remains below
holds and the supply guard. Entry ends export supervision and attempts verified
export cleanup first; failed cleanup remains an obligation and is retried even
while fallback charging proceeds. Causes clearing is not recovery by itself:
a fresh plan must apply and read back before fallback ends. Saving the SoC
policy restarts recovery progress. To clear the fallback configuration, leave
all fields empty while in Observe or Protect, with no active fallback or
transition. Protect does not run fallback automatically; leaving Optimise
writes it as the starting charging schedule before the handover completes.

**Options → Native protection evidence** requires `ev_status_entity` and
battery direction. `battery_direction_source` selects `native` successful bus
reads or an `entity` with `battery_direction_entity` and
`battery_discharge_sign`. Optional sources are `ev_plug_entity`,
`ev_power_entity`, `live_dispatch_entity`, `adjusted_rate_entity` and
`dispatch_grid_power_entity`; `dispatch_grid_invert` reverses the last source's
sign. Set each configured source's `*_max_age_s`. Continue to Site topology
and **Save topology** to apply the evidence draft. On a site the integration
controls, the add-on uses these same sources to prove a started dispatch is
charging the car before it plans a dispatch purchase; its own copies of these
settings are ignored there, and `ha-spark health` says which are in effect.
This needs API version 7 on both sides: with an older integration the add-on
proves no dispatch purchase. With dispatch handover on and no fresh draw
source (EV status, EV power or grid import), `ha-spark health` warns. A
configured source that stays unavailable or stale for 15 minutes raises a
repair naming it.

Only fresh evidence starts holds. Optional `ev_liveness_entity` (EV status,
plug and power) and `dispatch_liveness_entity` (live dispatch and adjusted rate)
have no defaults: choose one reporting sibling per group. Own fresh reports take
precedence. A stale source is rescued only when its own report is known,
non-future and no older than 12 hours, and the sibling's non-future report is
within that source's `*_max_age_s`. Unknown/unavailable states cannot be rescued
or supply liveness. Battery direction and dispatch grid power never use siblings.
A confirmed EV hold needs five distinct advancing **own** fresh not-charging
reports to clear; a sibling never advances clearance or permits removal. A
dispatch hold retains its last trusted end through an outage. A verified
charging window and fresh no-discharge evidence can prevent a new EV hold,
never clear a confirmed one. Holds beat fallback and exports. Protection can
continue without the add-on, but requires Home Assistant to remain running;
do not assume switch persistence through a whole-Home-Assistant outage.
If the Octopus dispatching entity only updates on request
(`manually_refresh_dispatches`), the integration asks for a refresh every five
minutes while the car is plugged in, and once after a plug or charging change.
The add-on also sends its Octopus (Kraken) dispatch schedule to the
integration. A Kraken window counts only while it is running and the
integration's own fresh evidence shows the car charging, at 1.4 kW or more, or
plugged in. It can start or extend a dispatch hold and support the dispatch
hold handover, never end one; a hold it backs lasts to that window's end even if
the add-on goes quiet, and a restart forgets this.

### Native notify target

In **Options → Notify target**, enter an existing bare notify service name such
as `mobile_app_<device>`, without the `notify.` prefix. Use lowercase letters,
numbers and underscores only. The entity-based `send_message` service is not
supported. Leave the field empty to clear the target. This option is available
before switching to native transport.

Hold notices (a hold could not be applied, identity or remap problems, degraded
protection evidence, or a refused release) and fallback notices (entered,
cleared, or not verified) use this target. Each notice is sent once, with one
repeat after 30 minutes while a failure persists. Unset, unknown or failing
targets fall back to a persistent notification with the same notification id.
Delivery is best effort and never gates control; a slow phone service cannot
delay protection or fallback. The removal handover result remains a persistent
notification, regardless of this setting.

### Native supervised export

Native battery export runs only in Optimise with a live export supervision for
that event, never in Observe, Protect, fallback or temporary manual control.
On the operating-mode page, **Supervise this export** shows the planned event.
Confirm each inverter's rated AC output in watts and choose **Arm supervised
export**. Every inverter on the connection needs a confirmed device export
bound; their ratings must together fit the site export limit. Native bounds
use rated output tied to validated identity and the gateway ownership claim,
not an enabled inverter export limit. ha-spark never writes that limit.

Be present throughout. Keep **End supervision** on the Mode screen ready, and
check the battery stops exporting afterwards. Supervision ends at the
event end, on trusted cancellation, leaving Optimise, fallback, manual control
or an explicit end. Changed identity or gateway claim ends the affected bound;
recovery needs fresh owner supervision, not replay of an old command. Slot 1
has a clock face, not a date, so arming is deferred until its next occurrence
falls inside the event. A live record is re-verified after restart and never
re-armed from memory. An untrusted event read preserves only a still-live
verified export, not permission for a new one.

The export tripwire watches fresh whole-site grid readings while export is
live. Two consecutive advancing fresh readings more than 200 W above the site
export limit stop every export on that connection. A missing or stale reading
never cuts or resets the count: it warns after 60 s and raises a repair after
2 minutes, while export continues on the device export bound. PV-only export
is never curtailed.

Before cleanup, the integration durably saves the stop latch and records
`stop_pending` with `stop_reason: tripped`; every bound on the connection is
invalidated until new supervision. The latch survives restarts and Re-probes,
and a new supervision does not clear it. It refuses the same event as
`tripped` until the stopped export window ends. `stop_pending` is not verified
cleanup. Every discharge-window clear needs exact read-back plus five further
matching reads a second apart. Only then can the record become `cleared` with
`cleanup_verified: true`. Failed clears remain visible and retry in non-Observe
modes; Observe writes nothing, including cleanup.

The inverter diagnostics **Export bound**, **Export supervision** and
**Export record** show the confirmed bound, supervision id and end, window,
record state, stop reason and cleanup verification. States are `armed`,
`active`, `preserved`, `stop_pending`, `cleared` and `unknown`; none is a new
write permission. Follow the
[supervised-export runbook](../docs/runbooks/supervised-axle-export.md) for
preparation, abort and verified cleanup, including lifecycle notices.

### Export during events

With **Export during events** on, the integration supervises each export
flexibility event itself, so you don't have to choose **Arm supervised export**
for every event. It is off by default and is site-wide.

1. In **Options → Flexibility events** (native topologies only), enter the
   export rating in watts for every native inverter. The ratings are checked
   as a manual supervision's are: verified identity and gateway claim, and a
   total within the site export limit. Leave every field empty to clear them.
2. Call `ha_spark.set_export_during_events` with `enabled: true`. Only a
   non-system Home Assistant administrator can, so automations and scripts
   are refused. Turning it on re-checks the ratings and records you as the
   enabling admin, with the time.

Ratings can't be changed while the switch is on; turn it off first. Turning it
off keeps the ratings and stops further automatic supervisions. An export that
is already running finishes, or you end it with **End supervision**.

Each automatic supervision passes exactly the checks a manual one does:
Optimise only, no manual control, no fallback, authority known and current,
limits and supply guard open, device export bounds verified, and not tripped.
The enabling admin is its confirming user and must still be a non-system
administrator. Automatic export never runs in Observe, Protect, manual control
or fallback. The tripwire, the stop latch and zero-confirmed clears apply
unchanged, and an event refused as `tripped` stays refused until it ends.

A refused event is retried on later plans until it ends, for example after a
late switch into Optimise or a restart. Each event sends one notice per refusal
reason (`ha-spark export`, through the notify target). Acceptances and
refusals go to the export log, marked automatic. When an event moves or is
cancelled, the automatic supervision for the old event ends with a
zero-confirmed clear; the new event isn't armed until that clear is verified.
A manual supervision is never replaced or ended by automatic export. An
untrusted event read keeps the existing rule: a still-live verified export is
preserved and nothing new is armed.

If a rated inverter's identity or gateway claim changes (a Re-probe, a
topology or claim edit, or a stored supervision that no longer matches after
a restart), the switch turns itself off and you get a notice. Check the
ratings, then turn it on again with the service.

Limits:

- An inverter swapped while Home Assistant was down, with no stored
  supervision for it, can't be detected, because the opt-in stores no device
  identity. Turn the switch off before you replace an inverter.
- The export log holds a bounded number of entries. After a trip's stop latch
  ends, a busy log can drop the `tripped` entry, after which that event is no
  longer refused as `tripped`.

`ha-spark health` and the integration's diagnostics show whether the switch is
on, since when, and the stored ratings. They never show the admin's user id.

### Re-pairing after re-adding the integration

The add-on pairs with the first site that sends it a current snapshot and
keeps that pairing on disk. Each new integration entry has a new site id, so
after you remove and re-add the integration the add-on refuses the new entry's
snapshots as `site_not_paired`, and nothing it sends is used. `ha-spark health`
shows the **Site pairing** row with the paired site id and the last refused
site id. To move the pairing to the new entry, run inside the add-on container:

```sh
ha-spark pair --replace --from <paired site id> --to <new site id>
```

The command asks you to type the new site id again and sends nothing if it
doesn't match. The daemon then replaces the pairing only when:

- the stored pairing is readable and equals `--from`;
- `--to` is a different, canonical site id;
- the site is in Observe, or authority is unknown;
- no ownership handshake and no mode transition is pending.

Otherwise it refuses with a reason code (`invalid_site_id`, `same_site`,
`pairing_untrusted`, `pairing_mismatch`, `mode_not_observe`,
`handshake_pending`, `transition_pending`) and changes nothing. On success
the old site's topology revisions no longer count, so the new entry's first
topology save (revision 1) is accepted; until then the last accepted topology
and limits stay in force, unwidened. Snapshots from the old entry are refused.
Re-pairing changes neither the authority owner nor the operating mode.

`pairing_save_failed` means the replacement could not be verified; the new
pairing may still have been saved. If the reply is lost, the outcome is
unknown. In both cases check `ha-spark health` before running the command
again. Only the daemon writes the pairing, so the command needs a running
daemon and is refused in configuration repair.

### Health checks

Run `ha-spark health` in Observe before escalation and after transport changes.
**Authority owner** reports `addon`, `integration`, `pending_integration` or
`pending_addon`, whether the handshake is settled, and snapshot freshness.
Unknown or pending ownership is a warning, not permission to control hardware.
**Operating mode** reports integration authority on integration-owned sites;
an unavailable authority or failed save fails the check.
**Site pairing** shows the paired site id, or `not paired`, and warns with the
last refused site id while snapshots from another site are refused as
`site_not_paired` (see re-pairing above). An unreadable pairing record is a
warning: it pairs nothing.
On an integration-owned site, **Native SoC** shows the integration snapshot's
SoC, its trust and its age; a missing, stale, future-dated or untrusted SoC
fails the row (SoC-derived writes are blocked), and **Entity config** no
longer asks for the SoC, battery voltage, charge current or power switch
entities. The integration checks entry preconditions when you request a mode.
Without a live integration snapshot the mode page shows SoC as unavailable,
never the configured SoC entity, and every mode request is refused as
`authority_unknown` until the snapshot returns.
On an integration-owned site, **Export during events** shows `on since <time>`
or `off`, with each inverter's stored rating in watts; without a current
integration snapshot it warns `integration state unavailable`.

Each native **Solis transport (<id>)** row reads validation through the daemon,
without probing Modbus or writing a test schedule. `validated` is OK;
`unvalidated_identity`, `identity_read_failed`, `v2_tou_firmware`, `caching_on`,
`gateway_not_owned` or `unreachable` is a warning. HA Modbus conflicts and
unreadable HA Modbus connection data appear here as `gateway_not_owned` for
compatibility; the integration's repair gives the specific cause and writes
are refused as `modbus_hub_conflict`. A missing fresh validation
is `validation unknown`, also a warning. A native inverter with a nonempty
`solis_control_hub` is `inconsistent` and fails that check. Resolve repairs and
restore the channel rather than treating unknown as validated. **Happy Hour**
reports the Weekend Happy Hour booking source: `disabled`, `not configured`
(naming the missing setting), a failed read as a warning naming the failed
step, such as `auth rejected`, `query HTTP 503` or `schema drift` (no Happy
Hour is planned), `no booking`, or each booked hour's date and start-end times on the
household clock. Each booking shows the remaining allowance when underway,
or whether and when a baseline was saved before it starts. If the counter is
unusable, the row shows `allowance unusable: <reason>` and the booking uses the
ordinary tariff. **Free Electricity** reports `disabled`, `not configured` (set the
Octopus API key and account number), `read failed (<reason>)`, `not enrolled`,
`no session`, or `listed:` with session start and end timestamps. **Meter
history** reports the newest stored Octopus interval and any background pull
failure; missing credentials are not a failure. These rows never print a token,
key, account number or MPAN. Health also reports the integration link,
topology, effective limits and provider checks.
Exit codes are `0` for all green, `1` for a failed critical check, and `2`
for other degraded results. A green report is diagnostic evidence, not an
authority grant or live export proof.

### Native Solcast

The integration can fetch Solcast itself, so the add-on no longer has to read
another integration's forecast entities. Without a saved Solcast key everything
below is off and the legacy entity path is unchanged.

- **Add or replace the key.** Open **Settings → Devices & services**, select
  **ha-spark**, then **Reconfigure**. The flow checks the key, finds your rooftop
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
  poll is reserved daily for 20 minutes before the charge window, at 20:40 local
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
is a whole number of half-hours (otherwise native solar counts as zero); and the
CLI and offline previews compute with zero solar on a native site because only
the daemon has the forecast. The API serves the daemon's plan snapshot instead
of computing a preview.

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
| V2L net saving | `sensor.ha_spark_v2l_net_saving_gbp` | Session GBP; avoided cost, refill cost and peak power attributes |
| Next planned change | `sensor.ha_spark_next_planned_change` | Timestamp; action and reason attributes |
| Add-on connected | `binary_sensor.ha_spark_add_on_connected` | Connectivity; last counted heartbeat attribute |
| Operating mode | `sensor.ha_spark_operating_mode` | Read-only mirror; `observe`, `protect`, `optimise` or `authority_unknown` |
| Fallback active | `binary_sensor.ha_spark_fallback_active` | Read-only mirror; causes attribute |
| EV hold | `binary_sensor.ha_spark_ev_hold` | Read-only mirror; cause attribute |
| Dispatch hold | `binary_sensor.ha_spark_dispatch_hold` | Read-only mirror; cause and trusted end attributes |
| Supply guard limiting | `binary_sensor.ha_spark_supply_guard_limiting` | Problem; on while the integration's supply guard holds a cut |
| Charging allowance | `sensor.ha_spark_charging_allowance` | kW; diagnostic; total of the guards in force, `unknown` when none is limiting |
| Guard restores left today | `sensor.ha_spark_guard_restores_left_today` | Diagnostic, disabled by default; fewest restores left on any connection |

Plan status describes the plan's intended action, not device read-back. Its
attributes give the reason, model, strategy, SoC status and reason, and export
SoC need with its time when present. When SoC is not trusted, **Plan status**
and **Next planned change** keep their actions and times but show a fixed
message instead of their plan reasons. The export SoC need and its time are
hidden; the SoC status and its diagnostic reason are still shown. Operating
mode has transition target, last changed time and save-failed attributes. Mode, fallback and holds belong
to the site's authority owner's store; these read-only entities cannot change
them.

The integration polls every 30 seconds. A heartbeat counts only with a
compatible API version, the accepted add-on session and a recent control-loop
tick. **Add-on connected** goes off after 120 seconds without a counted
heartbeat. A rejected token, changed session or incompatible API version ends
the session at once. Losing the connection does not transfer authority. On integration-owned
sites it can trigger the native fallback charging schedule in Optimise.

*Supply guard limiting*, *Charging allowance* and *Guard restores left today* are
created only after a topology is saved. They become available when the
integration's guard loop starts, independently of the add-on link. On
integration-owned sites, mode, manual control, authority epoch, fallback and
holds also use local authority independently of that link. The other
summary-fed entities show `unavailable` without a counted heartbeat, except
**Last run**, which keeps its last value even when no plan exists after an
add-on restart. **Add-on connected** itself is always available. SoC-derived
sensors also show `unavailable` while SoC is not trusted; the V2L sensors do so
while V2L is unconfigured or has no valid sample. A missing plan value shows
`unknown`; **Next planned change** is `unknown` when no change is scheduled.

An incompatible `api_version` raises a Home Assistant repair naming the
versions. Update the mismatched half; the repair clears after a compatible
heartbeat. The integration's diagnostics download includes the last plan
summary and connection outcome, with the token and host redacted.
`ha-spark health` and `GET /api/health` also show the integration link as
**never connected**, **connected**, **unreachable** or **version skew**. A
missing integration is a warning, not a planning failure.

## Ingress app

Open **ha-spark → Open Web UI** in Home Assistant. The app has six screens:
**Home**, **Plan**, **Activity**, **Mode**, **Statistics** and **Settings**. It
opens on Home, a reload keeps the screen you were on, and it follows your light
or dark preference. On a phone the menu runs across the top.

The app is only on ingress; it is not served on the agent port or the
standalone/dev listener.

The header on every screen shows the operating mode and says in words when a
mode change is in progress, fallback charging is active (and why), writes are
blocked, or the daemon isn't running.

### Home

**Now** and **Next** say what the plan is doing and what it does next, on the
household clock. In Observe they describe a plan that is only simulated. They
are greyed, under "The last plan is shown, but nothing is being applied right
now", when the operating mode is unknown, its record could not be saved, the
switch of authority owner isn't finished, or the integration is out of touch on
an integration-owned site. During fallback charging, Now says so and the plan's
own action is marked **Paused**.

Below them, Home shows the battery's SoC when it is trusted, or the reason it
isn't; the plan's figures are hidden while it isn't trusted. It also shows the
integration link (integration-owned sites) and any read-only device with its
reason.

**Battery savings** covers this week (from Monday), this month and since the
energy ledger began, which is not install day. Each has its coverage and any
estimated Axle earnings, which are included. The **Free sessions** line values
free import at your normal rate. It is partly counted in Battery savings, so
never add the two.

Below the savings table, Home names any configured sensor that recorded no
value for the latest complete household day whose fill has had time to run
(usually yesterday). A recorded zero counts. `ha-spark health` names the
setting and Home Assistant entity too: statistics and savings may be incomplete,
and history can be refilled for about ten days.

Status refreshes every minute while the tab is visible. If it can't be read,
Home says so instead of showing old values. **Refresh** reloads everything,
including the savings.

## Operating-mode page

The **Mode** screen is available only to Home Assistant administrators.
Standalone mode changes are CLI-only.

It shows in plain words the operating mode, any change in progress, fallback
charging, the authority owner and who asked for the last change. Cards below
list battery holds with their cause and end, the planned export and, on
integration-owned sites, active export supervisions and any manual control
session. **Details** holds the authority epoch, ids, transition steps and
failing actions. Refresh to see current progress; an accepted request is not
proof that hardware has verified it.

**Change operating mode** lists every unmet entry precondition for each mode. On
integration-owned sites the integration checks them when you ask.

To stop a supervised export, choose **End supervision** beside it and confirm.
You don't need to type its id. Check that the battery stops exporting.

Protect and Optimise require confirmation. Before enabling Optimise, disable
any pre-existing automations or manual schedules that write the same devices.
Entering Optimise also requires no SoC fallback or recovery in progress; wait
for SoC recovery before requesting the change. Entering Protect or Optimise is
also refused while any saved inverter's limits are unconfirmed, with *every
controllable inverter's limits must be confirmed*. An unusable accepted
topology record refuses both with its own reason. Leaving a mode is never
blocked, and editing limits never changes the mode or grants authority.
Axle export remains supervised. Native export also needs the owner's live
supervision for that event; a person must be present throughout, including
preparation and verified cleanup (see the
[supervised-export runbook](../docs/runbooks/supervised-axle-export.md)).
A change uses the epoch displayed on the page. A conflict reloads status and
requires a new click; it never retries the change automatically. With authority
unknown, only **Confirm Observe** is offered; that confirmation writes no
hardware. A queued request may still finish, so refresh before trying again.

CLI equivalents are `ha-spark mode show`, `ha-spark mode set protect`,
`ha-spark mode set optimise`, `ha-spark mode set observe`, and
`ha-spark mode confirm-observe`. The running daemon handles CLI requests; on
integration-owned sites it forwards them to the integration's authority store rather than changing its retired store.

## Plan view

The **Plan** screen explains the current plan. **Why this plan** has three views:

- **Answer**: a one-sentence summary with the battery's SoC now, the charge
  needed, the target SoC, the minimum SoC and the capacity.
- **Timeline**: numbered reasons in time order, matching numbered markers on
  the chart.
- **Ledger**: the limits the plan used and every reason behind it.

The reasons include the charge target, limits, reserves, export funding and
when the battery is forecast to reach minimum SoC. The CLI, chat and the
read-only API use the same wording.

**Forecast for this plan** gives the planned cost, the cost without a battery
and any export revenue. These are forecasts, not money saved.

The half-hour chart is on your household clock. It shows:

- the expected SoC for every half-hour, as a forecast, with the minimum-SoC and
  target lines;
- the raw solar forecast (dashed), the plan's after-haircut solar (dotted) and
  the forecast house load;
- for today's past half-hours, the overnight plan's SoC and the actual SoC
  (see [Today so far](#today-so-far));
- a lane each for charge, hold, export and skip;
- import and export price steps.

The reason lines below the chart are the planner's own wording. Reservations
show their kWh and reason, a hold names its cause, and back-to-back export
skips with the same reason are folded together. Select a line to
highlight its span on the chart, or select a half-hour to see that slot's
prices, solar, load, SoC and actions. The plan view displays the planner's
numbers and wording; it makes no decisions of its own.

Each daytime purchase appears in the plan summary, timeline and plan lines
with its evidence, price and reason. Refused purchases remain visible with the
reason for refusal, including the EV or dispatch hold on a coarse-hold inverter
such as Solis. They add no energy, cost or SoC benefit and do not shrink the
overnight purchase. No saving figure is shown for a daytime purchase. In Observe,
the timeline marks purchases as simulated; the plan is not proof of actuation.

When the SoC reading isn't trusted, the SoC forecast, SoC-derived numbers, costs
and the charge, export and skip actions and lines are blank, and the planner's
SoC warning is shown. This also hides a plan made before the reading failed. On the daily planning model, the headline, costs and
reasons still appear, without the per-slot chart. Before the first plan exists,
the screen says **no plan yet** rather than looking broken.

### Today so far

The span before the plan's horizon compares today's solar with what was
forecast. The forecast is the value the plan was using before each half-hour
began, not a forecast revised afterwards. Measured solar comes from the
`derive_solar_generation_entity` statistic, and appears only when Home Assistant
has five-minute statistics for that entity; otherwise the span says measured
solar isn't available and why. Half-hours without a trustworthy measurement are
left blank. A **now** marker separates today so far from the plan.

The chart also compares two SoC traces. **Overnight plan** (dashed) is what the
last plan made before midnight expected for the day; later replans don't change
it. **Actual** (solid) uses trusted readings only. Half-hours without both are
left blank. The overnight plan is first recorded at the midnight after updating
to 0.48.0, and after an add-on restart the rest of that day is blank.

### Replan

**Replan** asks the daemon for a fresh plan through the same path as
`ha-spark run`, so it plans exactly as the current operating mode allows. It
never writes more than the mode permits, and unchanged setpoints write nothing.
Several presses close together, from you or
another owner, combine into one replan. Each request is recorded under your Home
Assistant user, and the plan view refreshes with the new plan when it finishes.

When it finishes, a card says what happened:

| Card | Meaning |
|---|---|
| **Applied and read back** | Every action was confirmed on the devices |
| **Computed only** | The site was in Observe, so nothing was written |
| **Combined with a queued request** | Your request joined one already waiting; the card says whether that one was applied |
| **Not applied** | An action was refused, or not every action was confirmed. An unchanged setting that was skipped, not read back, counts as not confirmed |
| **Still pending** | No reply yet; reload the plan rather than press again |

The card stays until you dismiss it or replan again. Replan is disabled while
the daemon isn't running or the configuration needs repair.

### Grid carbon

The carbon strip is off until you pick a region. With no region set, ha-spark
makes no NESO requests. Pick a region from the link where the strip would be;
the list uses NESO's own region names (ids 1–14 are the DNO regions, and 15–17
are England, Scotland and Wales). The choice saves through the same revisioned
configuration path as the CLI and never sends a postcode or location. To find
your region, use the **Find My Region** postcode search at
<https://carbonintensity.org.uk/>; that lookup happens in your browser, not in
ha-spark.

Once a region is set, the add-on refreshes NESO's regional forecast every 30
minutes, caches it and draws the strip from midnight to the end of the plan. The strip uses
NESO's index labels (very low to very high). Past periods are labelled
**estimated**, the strip stops where NESO's forecast ends with a "carbon
forecast ends here" tick, and a note says when the last successful fetch is more
than two hours old. Gaps stay gaps. While NESO is unreachable the cached
forecast keeps showing, with that note, as long as it covers the current
half-hour; after that the strip says grid carbon is unavailable. Clearing the
region turns the strip off and stops the calls.

The strip is display only. Carbon never affects the plan, the operating mode,
Protect or Optimise, or readiness. Carbon intensity data: NESO Carbon Intensity
API, CC BY 4.0 (see <https://github.com/carbon-intensity/terms/>).

## Activity

The **Activity** screen shows one household day at a time: what the plan asked
for, and what happened. **Older** and **Newer** change the day; **Older** goes
back to the first recorded half-hour.

**Day at a glance** has a ribbon of half-hours, the overnight plan's SoC against
the actual SoC (see [Today so far](#today-so-far)), counts and a card for each
notable event. **Hour by hour** lists everything, newest first, with filters; on
a narrow screen choose **See more**.

**Asked for** is what the plan wanted at the start of that half-hour: charge,
export, hold or no change. It is not a record of what was written to a device,
and a later replan or mode change in the same half-hour doesn't change it. Rows
in Observe are marked as not written.

Activity also lists:

- Axle events;
- mode changes, with who asked (Home Assistant, the command line or ha-spark).
  On integration-owned sites it shows when the add-on saw the change, and the
  requester is unknown;
- export windows and command results, on integration-owned sites;
- notifications the add-on sent, as their type and time only. Titles and
  messages are not stored.

Mode changes, export windows, command results and notifications are recorded
from 0.48.0 on, while the add-on is running.

Half-hour asks, Axle events and the rest ("What happened") are read separately.
One that can't be read, or hasn't been recorded yet, says **unavailable** and
the others still show. After updating, What happened stays unavailable until
its first event.

Recorded events are kept indefinitely by default. To keep less, set
`activity_retention` to a number from 1 to 9999 followed by `d` (days), `m`
(calendar months) or `y` (calendar years), for example
`ha-spark config set activity_retention=90d`. Cleanup runs when the add-on
starts and then daily, using the household time zone. It deletes old mode
changes, export windows, command results and notifications, which cannot be
recovered; half-hour asks and Axle events are kept. An empty value keeps
everything from then on.

## Configuration

### ha-spark's own store

All runtime fields described below are **settings in ha-spark's own store**,
not Supervisor add-on options. Only `log_level` remains in the Supervisor form.
The one settings service validates ingress, CLI, seed and import changes.
Environment variables and `.env` are not runtime sources: they supply only
bootstrap HA credentials, the standalone data path and log level.

The data directory (`/data` in the add-on, beside the database in standalone/dev)
contains:

- `ha_spark_config.json`: the versioned **settings document**, with
  `schema_version`, a positive `revision`, and `settings` holding explicit owner
  inputs only. Defaults and derived device definitions are not copied into it.
- `ha_spark_secrets.json`: the separate **secrets file**, mode `0600`, containing
  the Octopus and Axle keys at the same revision.

Every commit increments the revision and commits the pair together; matching
`*.prev` files allow recovery from an interrupted pair replacement. The
initialisation marker prevents a lost store from being silently seeded again.
A rejected save leaves the files and running snapshot unchanged. Unknown keys
are refused, and concurrent writers must supply the revision they last read;
conflicts require a fresh read, not a blind retry. A save never changes authority,
the operating mode or hardware. The data directory cannot be moved by a save.

Safe planning, tariff and fenced entity-ID changes apply live and request a
replan under the normal operating-mode gates. Device/driver addressing (including
`inverter`, explicit `devices`, `solis_control_hub`, `solis_modbus_slave` and
`alphaess_serial`), listeners and startup-bound clients require an add-on
restart. Display-only settings (`date_format`, `carbon_region` and
`activity_retention`) apply live without a replan. The read view includes each field's `owner`, `secret` and
`reload` metadata. Integration-owned fields remain here for now, tagged
`integration`; they have not yet moved to a companion integration.

A change requiring restart is reported as `pending_restart`, including the
fields concerned. The whole candidate waits: no live part of the same save
runs ahead, and later saves remain pending while restart-field differences
remain. Restart loads and checks the committed candidate as a whole.

### Site topology and limits (companion integration)

The companion integration owns the site's topology and limits in its config
entry (ADR-0006), so they remain available while the add-on is down. Open
**Settings → Devices & services → ha-spark → Options**. The menu includes
**Solcast daily allowance**, **Site topology and limits**, **Manual control
deadline** and **Native SoC trust policy**, plus native evidence and fallback
options when a native inverter is configured. The topology menu
edits **Grid connections**, **Battery banks**, **Inverters**, **V2L charger**
and **Major loads**, then **Save topology**; each collection has Add, Edit,
Remove and Back.

Edits stay in a draft and nothing applies until **Save topology**. A save
validates the whole document and stores it with a revision that goes up by one,
and reloads the integration; a newly accepted revision triggers one replan. It
never grants authority to escalate. A transport change can request the verified
authority switch described above. A refused save shows the error
and keeps the previous topology live; the draft is lost if you close the flow.
Removing a connection still used by a bank or major load, a bank still used by
an inverter or V2L charger, or the last connection, bank or inverter is refused.
The site holds at
most 4 connections, 6 banks, 8 inverters, one V2L charger per bank and 12 major
loads. Identifiers are unique across the site and are 1–64 letters, digits, `_`
or `-`; sensors must be Home Assistant entity ids. Each inverter belongs to
exactly one bank and each bank to exactly one connection. Every number must be
finite and within its field's range.

- **Grid connection:** supply voltage 200–260 V; supply import and export
  limits 0–200 A AC (default 0); DNO export permission 0–100 kW (default 0,
  meaning no export); optional grid-power sensor.
- **Battery bank:** grid connection; usable capacity over 0 up to 200 kWh;
  nominal DC voltage 12–1000 V; minimum SoC and target cap 0–100% (minimum no
  greater than the cap); DC charge and discharge limits 0–500 A (default 0,
  where 0 disables that direction); exactly one of a served-load share or a
  load source sensor. Shares of banks without a load source on one connection
  must total 100%.
- **Inverter:** bank; driver `solis` or `alphaess`; DC charge and discharge
  limits 0–500 A (default 0); **Limits confirmed** (default off, and
  unconfirmed limits count as 0 A); optional grid-port power and battery power
  sensors, with power sign `positive_import` or `negative_import`.
- **V2L charger:** bank; maximum DC current 0–500 A; optional V2L power sensor
  (W). At most one per bank. The SoC check uses the power sensor to account
  for V2L charging (see below).
- **Major load:** kind EV charger or heat pump; grid connection; optional power
  sensor. An EV charger has demand over 0 up to 50 kW (default 7.4 kW) and can
  be marked **The one dispatches drive** (at most one site-wide). A heat pump
  needs both a heating demand over 0 up to 50 kW and a cooling demand from 0
  (0 if it doesn't cool) up to 50 kW, with no default, and counts at the larger.
  Induction hobs and electric showers are not major loads; they stay in base load.

**Effective limits.** The add-on recomputes effective limits from the validated
topology; the integration sends only owner values and never a computed limit.
Per inverter, the effective limit is the smaller of the owner-entered limit and
the driver's known ceiling, and 0 A while unconfirmed. The legacy Solis driver
declares the verified 62.5 A register limit as its charge and discharge ceiling
and a 1 A setpoint step; AlphaESS declares no settable charge rate. Per bank,
the DC limits are capped by the sum of its inverters, with the bank's nominal
voltage converting DC amps to kW. Per grid connection, the supply import budget
is the import limit times the supply voltage, and the site export limit is the
stricter of the DNO export permission and the export limit times voltage.
Charge currents are rounded down to the driver's setpoint step, so rounding
never goes over a ceiling (Solis uses whole amps).

`ha-spark health` shows the effective limits under **Effective limits**, and
`ha-spark plan` shows **Effective limits**, **Charge allocation** and, when
needed, **Limits** lines. The source is one of:

- `legacy`: no topology is saved. The flat add-on settings
  (`max_charge_current_a`, `battery_discharge_ceiling_kw`,
  `dno_export_limit_kw`, `supply_max_current_a`, `supply_voltage_v` and
  `battery_voltage_v`) act as one inverter, one bank and one connection with no
  major loads. Plans are unchanged apart from rounding down, the fixed-command
  export refusal and the 62.5 A Solis ceiling for owner limits above it; a
  configuration whose supply import genuinely limits charging now sees that
  limit too.
- `native`: the saved topology is exactly one connection, one bank and one
  inverter whose driver matches the add-on's `inverter`. It drives planning,
  the Solis charge, fallback and restore currents, fallback validation and the
  add-on's supply guard. A write planned under a superseded limits revision is
  refused as stale limits.
- `native (preview only)`: any other topology. The plan is computed for display
  with the reason *planning across several banks or connections arrives with
  per-bank SoC*, plus **Preview limits** and **Preview target … (display only,
  not applied)**. Hardware keeps the last accepted single-inverter topology,
  else the legacy settings; health adds *the writer keeps the native limits*
  or *the writer keeps the legacy limits*. Several inverters on one bank are
  planned with the bank allocation split across them; any topology that does
  not match the live writer's exact single-inverter shape is preview-only for
  hardware, including several banks or connections until per-bank SoC arrives.

Moving to a native topology replaces `battery_discharge_ceiling_kw` with the
inverter's DC discharge limit × the bank's nominal voltage. To keep a lowered
ceiling, enter the inverter's DC discharge limit as **A = kW × 1000 ÷ nominal V,
rounded down** (for example, 3.0 kW at 51.2 V → 58 A). `ha-spark health` shows a
**Discharge ceiling** WARN while a native inverter's effective limit is above the
ceiling, whether set or the 3.68 kW default (the G98 limit, 16 A at 230 V; set a
higher value only with G99 approval), using the durable accepted topology; it
never fails or blocks control.

The add-on stores the last accepted topology durably in
`ha_spark_topology.json`, with an initialisation marker, beside the database in
`/data`. Once a native topology is accepted it never returns to the legacy
fields, even across restarts or an older integration. An unreadable record
after acceptance fails closed: *Planning limits are unavailable: the accepted
topology record cannot be read.*, with no limit- or SoC-derived writes, no
normal programming and no fallback current until the next valid snapshot.
The daemon supply guard's only write there is a 0 A cut on fresh over-import
against the legacy supply limit (see *Add-on daemon guard*).
Out-of-range legacy settings similarly show *Planning limits are unavailable:
the limit settings are outside the supported range.* (zero charge, no export).
`health` **Topology** shows `legacy`, `native` or `unavailable`, with the
revision and any reason. The **Integration link** check can add
`invalid_topology`, `topology_not_configured`, `topology_save_failed`,
`topology_record_unavailable`, `invalid_major_loads` or `invalid_supply_guard`.
A new accepted revision triggers one replan.

Several banks or connections remain preview-only for the add-on planner;
re-adding the integration restarts its topology revision at 1, and the
add-on keeps the old accepted topology until a save passes that revision; V2L
refills and bank capacity, minimum SoC and target cap still come from the
add-on settings. Native device intents are written by the integration, not by
the legacy add-on writer (see **Native Solis setup and authority switch**).

### Major-load reserve

Major loads are the declared EV chargers and heat pumps on a grid connection.
In every slot, charging capacity leaves unused the larger of the biggest major
load and half of all major loads that are neither running nor expected. A
running load counts at its measured draw and leaves the reserve; one with no
power sensor, or with a missing, stale or invalid reading, stays in the reserve,
so a load ha-spark cannot see is never assumed off. Running means a reading
reported within 60 s, finite, non-negative, not in the future and at least 10%
of demand. Expected means the one EV charger marked **The one dispatches
drive**, in planned dispatch slots; an expected EV without a power sensor
counts at its demand and leaves the reserve. Each load's reserve comes out of
its own grid connection.

If the reserve stops the bank reaching its target, the plan says *Charging
limited by the major-load reserve.* A hardware limit says *Charging limited by
hardware: <id>.*, naming the binding inverter, bank or connection. Neither
reason appears when it did not cause the shortfall. When the latest recorded
load forecast's peak overnight base load plus the reserve exceeds a
connection's import limit, `health` and the plan diagnostics warn *Major-load
reserve exceeds supply room after forecast overnight base load.*; the warning
never blocks. The plan never uses an owner-entered figure for this check.

With a saved native topology, planned in-window V2L power comes out of its
bank's charge room, never site import. Two inverters on one bank share the
bank allocation in proportion to their effective limits, each within its own,
so 125 A is used only when the bank and connection allow it.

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
  Move a non-default database to that fixed path first; import cannot move it.

All CLI writes go through the owner-only daemon socket, not direct file edits,
and refuse when no daemon is running. Without a daemon, `show` and `export`
can read the files without changing them. In repair only `show` and `import`
are available; import reads and supplies the current repair token automatically.
Exports are secret-free backups, not backups of credentials.

### Configuration repair

Missing or unreadable files after initialisation, a mismatched pair with no
matching previous pair, invalid values, an unsupported schema version, a failed
seed or a failed pending-restart validation trigger **configuration repair**.
A document from a newer schema is not overwritten by import.
When a newer release recorded itself as the writer, the unknown-fields reason
names both versions (for example, "Unknown configuration fields: 1 (written by
ha-spark 0.33.0; this is 0.32.0)"), the usual sign of a downgrade.
From this release, every save records the writing version; after any save, a
downgrade below 0.32.0 triggers configuration repair ("Invalid configuration
envelope"). Releases 0.32.0 or later accept this metadata, but still refuse
unknown settings fields.

This bootstrap-only state serves diagnostics and repair through ingress and
the daemon socket. It builds no device drivers, runs no scheduler tick, computes
no plan, performs no mode transition, and makes **no hardware writes at all**,
including shutdown safe-state writes, hold maintenance, clock sync or fallback.
The published agent surface is unavailable. The authority store is read-only:
recorded holds and transitions remain recorded, not enforced or advanced.

**Protection and optimisation are suspended.** A switch already Off stays Off;
ha-spark does not release it. The EV is not protected from drawing the house
battery, any resident export window is unsupervised, and no fallback charging
schedule is applied. Take manual control of the equipment as needed until
configuration is repaired; repair itself supplies no safety net.

`ha-spark health` exits non-zero with a failing Configuration check;
`/api/health` reports failure. `ha-spark mode show` and the mode page show stored
authority, holds and transitions marked `suspended: configuration_repair`, not
active protection. Settings-dependent CLI commands refuse rather than using an
untrusted mapping. Socket work and mode changes, including Confirm Observe,
are refused during repair.

Repair ends only when a valid import commits with the current repair token:
use `ha-spark config import <file>`, or the ingress import endpoint below.
Ordinary saves are refused. Import validates the complete candidate and normal
save guards still apply; it cannot bypass fallback validation in Optimise.
Normal startup then begins in the same process, including startup hold
reconciliation and monitor restoration before the first plan. An existing
transition resumes only on that normal startup path.

### Entity IDs (required for your installation)

The defaults match the author's hardware (Solis inverter, Solcast, Octopus
Intelligent, myenergi zappi). Point these at your own entities:

| Setting | What it must be |
|---|---|
| `soc_entity` | Battery state of charge (%) |
| `soc_max_report_age_minutes` | How old Home Assistant's `last_reported` for `soc_entity` may be before ha-spark treats the SoC as stale and blocks real charge writes (default `10.0`). Some integrations never re-report an unchanged SoC, so an older SoC still counts as fresh if `battery_voltage_entity` reported within this age, which shows the integration is live. That exception lasts up to 12 hours. ha-spark does not check whether the battery is idle |
| `soc_failure_threshold` | How many consecutive failed SoC observations trigger the configured Solis fallback (default `3`). Before fallback entry, one good observation resets the count. Once fallback is requested, verified, or unconfirmed, a passing observation leaves it in place until recovery (`soc_recovery_minutes`) |
| `soc_recovery_minutes` | How many minutes of continuously passing SoC observations an active Solis fallback needs before ha-spark recovers (default `10`). Any failed observation restarts the count. The SoC may move, but its `last_reported` must never go backwards and must advance at least once; the battery-voltage liveness exception does not count. ha-spark then computes a fresh plan from the current SoC and the remaining cheap-rate window. The fallback stays in place until that plan is written and read back; a failed or mismatched read-back keeps the fallback and retries every minute. In Observe nothing is written, so recovery completes once the fresh plan is computed |
| `solis_fallback_current_a` | Optional fallback-current ceiling in amps. When set, a sustained SoC failure programs only the configured `charge_window_start`–`charge_window_end` and this current. It is checked against the effective charge limit (your setting and the 62.5 A Solis register limit, or the saved native inverter and bank limits) and the effective site supply, and refused with a named reason when above either. The setting remains bounded at 1–62.5 A. It is disabled when blank; there is no implicit current default. Only a successful Solis read-back is reported as verified |
| `battery_power_entity` | Optional battery power in W, sampled each minute to check SoC against energy flow. The Solis preset uses `sensor.solisac_battery_power`. Both power signs count. Jumps unexplained by energy flow by more than 2 percentage points fail; unchanged SoC fails after more than 2 points of energy flows. Two consecutive reads of a rejected changed value accept a possible BMS recalibration with a warning. Missing power skips that interval; without this setting these checks are off. The baseline resets on restart. With `v2l_power_entity` and `battery_power_discharge_sign` set, V2L charging is counted too (see "SoC integrity and fallback") |
| `battery_voltage_entity` | Battery voltage (V). ha-spark also uses it to tell whether the SoC's source is live, so pick the voltage sensor from the same integration as `soc_entity` |
| `solar_tomorrow_entity` | Solcast "forecast tomorrow" sensor (with `detailedForecast` attribute). Used only by sites without native Solcast; ignored once a Solcast key is configured |
| `solar_today_entity` | Optional Solcast "forecast today" sensor; recommended for accurate charge sizing on sites without native Solcast. Honours `solar_percentile` and `detailedForecast`, like the tomorrow sensor. If missing or invalid, today's solar counts as zero: this oversizes the charge, never undersizes it. Ignored once a Solcast key is configured |
| `octopus_rate_entity` | Octopus current electricity rate sensor |
| `dispatch_entity` | Octopus Intelligent dispatching binary sensor |
| `ev_plug_entity` / `ev_status_entity` | EV charger plug/status sensors; `ev_status_entity` also drives the charging hold |
| `consumption_energy_entity` | Household load energy statistic, excluding battery and EV charging |
| `grid_power_entity` | Optional whole-house supply power sensor (W); enables the add-on's daemon supply guard |
| `charge_current_entity` | Optional inverter timed-charge current `number` entity for dashboards and telemetry. ha-spark controls the Solis natively (see below) |
| `inverter_power_switch_entity` | Inverter power switch `select` entity that the per-minute dispatch-hold check writes |
| `ha_template_charge_needed_entity` | Optional HA template sensor; the plan report shows its value next to ha-spark's for comparison |
| `inverter` | Which inverter ha-spark controls: `solis` (default) or `alphaess` |
| `solis_control_hub` | Name of the HA `modbus:` overlay hub that ha-spark uses to write the Solis timed-slot registers (empty by default from 0.31, which leaves the legacy Solis with no control path; see [`docs/solis-control-modbus-overlay.yaml`](../docs/solis-control-modbus-overlay.yaml) and [Solis control](#solis-control)) |
| `solis_model_confirmed` | Boolean, default `false`. Owner confirmation that the inverter is the validated reference (33000 = `0x0026` AND 35000 = `0x2031`) when identity sensors cannot be read. Readable mismatches always override confirmation; V2 TOU (`33289 = 0xAA55`) is not validated. This setting grants no write authority |
| `solis_modbus_slave` | Modbus slave/unit id on that hub (default `1`) |
| `inverter_clock_tolerance_minutes` | How far the Solis inverter clock may drift from the household clock (`timezone`) before ha-spark refuses to arm an export window and `health` warns (default `5`). Fix drift with `python -m ha_spark solis sync-clock` |
| `inverter_clock_dst_sync` | Off by default. When on, ha-spark syncs the Solis inverter clock from the household clock after a daylight-saving change, as `sync-clock` does. It writes only when the site operating mode authorises clock changes; in Observe it logs "would sync". It can sync at any point in the six hours after the change, so a restart or an authorised mode change in that time still syncs, and it retries each minute. It notifies through `notify_service` on success, or if the sync is still failing after 30 minutes. It never corrects ordinary drift |
| `alphaess_serial` | AlphaESS system serial (only needed when `inverter: alphaess`) |
| `person_entities` | Optional comma-separated `person`/`device_tracker` entity ids for occupancy signal recording |
| `heatpump_energy_entity` | Optional dedicated heat-pump energy sensor (kWh) for signal recording |
| `outdoor_weather_entity` | Weather entity with a `temperature` attribute (default `weather.home`) for signal recording |
| `v2l_power_entity` | Optional V2L discharge-power sensor (W); enables the V2L tally (see "V2L" below) |

### Read-only inverter diagnostic

Run `python -m ha_spark inverter show` to read each configured inverter's model
identity, validation reason, declared hold contract, and resident slot-1 charge
window, charge current (43141) and configured power-switch state. Identity words
are shown as raw integers, keyed by register address; `null` means unreadable.
Resident readings show `unknown` when unreadable, never a configured substitute.
This command uses only HA REST GETs: no register writes, select/switch service
calls, clock writes, refresh service calls, or authority-store writes. It works
in Observe as well as Protect/Optimise and does not change any existing write gate.

On a legacy overlay site, add the three slow-polling input sensors from the
overlay document to enable identity reads (`model_word`,
`inverter_type_definition`, `tou_version`); native sites read identity in the
integration instead. Only
the two-word reference identity is validated, not Solis in general. If identity
cannot be read, leave `solis_model_confirmed: false` unless you have independently
confirmed that reference identity. AlphaESS declares no validated hold surface
(#196). The contract declaration is for future protection preconditions; this
diagnostic does not itself establish fresh protection evidence.

### Solis control

On a legacy, add-on-owned site ha-spark writes the Solis timed-slot charge
registers with `modbus.write_register` on the configured `<solis_control_hub>`
overlay hub, and reads them back through `sensor.<solis_control_hub>_*`.
Control does not depend on the solax integration. An add-on can't add `modbus:` entries to
your `configuration.yaml`, so you add the overlay
(`docs/solis-control-modbus-overlay.yaml`) once by hand.

From 0.31 `solis_control_hub` is empty by default. An install that already
used the old `solis_control` default keeps it: on the first 0.31 start, a
configured legacy Solis without a saved hub gets `solis_control` written
explicitly (one new revision, logged as `actor=migration`), so its control
path doesn't change. Importing a settings export from before 0.31 that omits
the hub does the same; 0.31 exports and `onboard --write` fragments always
include `solis_control_hub`, so an empty hub stays empty. A hub you clear later
stays clear.

`ha-spark health` shows one **Solis transport** row per legacy Solis inverter.
It's ok when every read-back sensor of the hub (`sensor.<hub>_timed_*` and
`sensor.<hub>_work_mode_bitfield`) is readable, with a warning that Home
Assistant 2027.10 removes YAML `modbus:` hubs. It fails with **overlay hub
missing** (naming the first unreadable sensor) when the hub is set but a
sensor is missing or unavailable, and with **no control path** when the hub
is empty; the inverter clock check is then skipped. A failing row makes
`health` exit 2 (degraded), not 1.

Within one ha-spark process, actions on the same inverter bus are serialised
from prerequisite reads through the final read-back. This includes plan and
fallback programming, supply-guard resizing, power-switch holds and clock
sync. The daemon's authority store is the sole write gate, applying the site
operating mode to each action. This coordination does not cover
other processes or external Home Assistant automations.

### Power-switch holds

The following describes the legacy, add-on-owned path; native evidence and
holds are described above. On the Solis, ha-spark re-reads the dispatch state and checks
`inverter_power_switch_entity` every minute, separately from the half-hourly
plan. It turns the switch `Off` during an active dispatch hold and back `On`
only to release a hold it recorded itself. When `ev_status_entity` is configured, a fresh
Charging, Boosting or Delivering report also holds the switch `Off`, even
without a matching dispatch. Inside the overnight charge window a new EV hold
doesn't start when fresh `battery_power_entity` evidence shows the battery
charging or idle and the inverter's resident slot-1 charge window reads back
fresh. The window's overlay sensors report only on change, so an unchanged
window counts as fresh while the hub's `sensor.<hub>_inverter_clock` reports
within `battery_power_max_age_seconds` (for up to 12 hours since the window
last reported). A window field older than that maximum with no fresh clock
report, or older than 12 hours, means the hold applies. Five advancing fresh not-charging reports release an EV hold, and
the overnight window never releases one; eco+ Diverting does not start one.
Stale or unreadable EV status neither starts nor releases a hold and appears
as a warning in `ha-spark health`. In Protect or Optimise, the next minute's
check corrects a restart, a failed write, or a switch change made outside
ha-spark. When ha-spark gives up control, including
during a clean shutdown, it writes a safe state: switch `On`, the configured
cheap charge window (default `23:30`-`05:30`), and an empty discharge window
(`00:00`-`00:00`) unless a verified export is still running. The switch is
written `On` only when it reads back `On` or `Off`; otherwise that step is
refused and logged. A clean shutdown writes only in Optimise. While an EV hold
is recorded or a known dispatch end is still ahead, it restores the charge
window, leaves the switch `Off`, and sends a notice; the next start reconciles
the hold first. If ha-spark can't trust the dispatch state, it won't open a new
export window.

Before enabling Optimise, disable any Home Assistant automation or
manual schedule that writes the same inverter or power switch, and keep them
disabled while ha-spark has control. The handover and rollback steps are in
[`docs/adr/0003-ha-spark-owns-the-solis-inverter.md`](../docs/adr/0003-ha-spark-owns-the-solis-inverter.md).

### Derived base load (ADR-0001, optional)

By default the load forecast uses one consumption sensor that you supply. On
most installs that sensor includes battery charging, so the forecast follows
the charge ha-spark itself scheduled the night before, and the sensor's history
has the same error. The derived path rebuilds base load by **energy balance**
from your HA long-term component statistics. It writes to the same external
statistic id (`ha_spark:house_load`) as the source-entity backfill below, and
the forecast keeps reading `consumption_energy_entity`, so you don't need to
repoint anything when you switch paths.

Per hour: `base = grid_import - grid_export + solar_generation + battery_discharge - battery_charge - ev_charge`.

| Setting | What it must be |
|---|---|
| `derive_grid_import_entity` | **Required** if you set any of these. Long-term statistic id for grid import (kWh or compatible). Without it, the derived path refuses to run. |
| `derive_grid_export_entity` | Optional grid-export statistic id. If unset, ha-spark treats export as zero and adds a note to the run report. |
| `derive_solar_generation_entity` | Optional solar-production statistic id. |
| `derive_battery_charge_entity` | Optional battery-charge statistic id. |
| `derive_battery_discharge_entity` | Optional battery-discharge statistic id. |
| `derive_ev_charge_entity` | Optional EV-charge statistic id. |
| `derive_invert_*` | Sign-convention flag per component (`true` flips the canonical direction after unit conversion). ha-spark never guesses the sign, because a mis-signed export or battery-charge sensor would break the balance without any error. |

Run `ha-spark backfill-load --derive` once to write the full history (lookback
`BACKFILL_LOOKBACK_DAYS`, default 730). After every plan run the daemon also
re-derives the trailing 48 hours from the component statistics. It recomputes
and upserts every derivable hour in that window, so late or corrected component
rows replace the earlier values and the forecast never trains on stale base
load. The cumulative `sum` is anchored on the latest target row before the
window. A failed re-derivation is logged and never blocks planning.
`--from` selects the source-entity path and `--derive` selects this one. You
can't use both at once, and both write to the same external id.

Each hourly component must use a supported unit: `W`/`kW` mean power, or
`kWh`/`Wh` energy change. A component with any other unit is disabled, and the
run report gives the reason.

### Multiple inverters (optional)

Single-inverter installs need no change here. ha-spark still reads the flat
`inverter` and entity-ID settings above, deriving devices in memory without
persisting that derived list in the settings document. `devices` is the structured alternative for installs
that need explicit device definitions. The site operating mode covers them all.
The companion integration's saved topology is the native source of planning
limits, while this setting still defines the devices the add-on writes. The two
drive the plan together only when the topology has exactly one connection, one
bank and one inverter whose driver matches `inverter`; any other topology is
preview-only for planning and hardware keeps the last accepted supported
limits.

```yaml
devices:
  - id: main_inverter
    type: inverter
    driver: solis          # solis | alphaess
    entities:
      charge_current: number.solisac_timed_charge_current
      window_start: time.solisac_charge_start
      window_end: time.solisac_charge_end
      power_switch: select.solisac_power_switch
```

### Planner

- `battery_capacity_kwh`, `battery_voltage_v`, `min_soc`, `target_soc_cap`,
  `max_charge_current_a`, `solis_fallback_current_a`: the battery and inverter
  model. The fallback current is optional and has no default. With a saved
  native topology, the plan and the Solis charge, fallback and restore currents
  use the effective inverter and bank charge limits, capped by the 62.5 A driver
  ceiling and rounded down to whole amps; battery capacity, voltage, minimum SoC
  and target cap still come from these add-on settings. Without a topology the
  flat settings act as one inverter, one bank and one connection (see **Site
  topology and limits**).
- `charge_strategy`: `deficit` buys only the forecast shortfall; `fill`
  charges to `target_soc_cap` every night, which pays once the export rate is
  higher than the off-peak rate.
- `charge_buffer_pct`, `charge_efficiency`, `solar_haircut_k`,
  `solar_percentile`, `expected_load_kwh`: forecast and sizing settings. You can
  usually leave them at their defaults.
- `solar_haircut_k` (default `1.0`) multiplies the solar forecast. Native
  Solcast values are raw and undampened, so this is the only correction. On the
  legacy entity path, any dampening or hard limit configured in the Solcast
  integration has already been applied, so the corrections stack. Use one
  correction there: leave Solcast dampening and hard limit off and tune
  `solar_haircut_k`, or keep them on and leave `solar_haircut_k` at `1.0`.
- `charge_window_start` / `charge_window_end`: your cheap-rate window.
- `plan_run_time`: no longer used, and kept so existing configs still load. The
  daemon recomputes the plan every half-hour slot.

### Daemon command channel

`plan --apply`, `run --once` and `solis sync-clock` submit fixed operations to
the running ha-spark daemon. Replans use the daemon's live SoC, fallback and
hold state; a one-shot request cannot overwrite an active fallback charging
schedule. The site's committed operating mode and safety checks still apply.
On an integration-owned site the daemon forwards typed commands; only the
integration writes hardware.

The CLI connects only to `ha_spark.sock` in `/data` (standalone/dev: beside the
configured database). The Unix socket is mode `0600`, not a TCP endpoint or an
ingress/agent port. An exclusive `ha_spark.lock` prevents a second daemon;
only its holder removes a stale socket, and shutdown removes the socket.
Commands are processed on the loop's next tick, normally within 60 seconds.
API clients cannot submit commands or request a replan.

Without a reachable daemon, plan/run commands still compute and return the
plan, but refuse hardware writes with a clear reason.
CLI plan/run exit successfully after printing that refusal; `sync-clock`
returns 1 because no sync was verified (2 for a non-Solis install).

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
minus measured other load (never below zero), and, on the display-only path,
clears it after 5 continuous minutes with at least 200 W of supply headroom. Native restores instead need 5 continuous
minutes with available charging power at least 200 W above the requested
charge. Clearing a displayed cut on an add-on-owned site spends no restore.
Native writes run only in Protect or Optimise, with at most 48 restores per household
day and one latched 50% cut after 2 minutes of missing readings when supply
headroom was already short. During manual control, restores are capped at the
owner's latest requested charge current. These are charging safeguards, not
the export tripwire: missing export readings never cut export.

The site device gets **Supply guard limiting** (problem), **Charging
allowance** (diagnostic, kW, `unknown` when not limiting) and **Guard restores
left today** (diagnostic, disabled by default), created only when a topology is
saved and available whenever the guard loop runs, even without the add-on link.
The diagnostics download adds each connection's cut state, the last 48 cut and
restore events and the raw readings. While limiting, the add-on's *Plan status*
adds *Charging limited by the supply guard.* for display only; the planner
never plans from the live allowance. Dormancy reasons shown in diagnostics are
`no_supply_limit`, `no_grid_source`, `no_inverter_measurement`,
`awaiting_reading` and `missing_reading`; warn reasons are
`authority_unavailable` (the authority mirror is missing or stale), `mode_observe`
(the site is in Observe, or a transition to Observe is pending),
`writes_not_permitted` (any other known state that permits no writes, such as a
failed save), `guard_save_failed` and `guard_write_failed`. On an
integration-owned site in Observe the guard shows the limit it would apply,
marked `simulated` on its entities and in the diagnostics download. It never
latches or saves that limit, and leaving Observe starts the guard with no
latched cut.

**Add-on daemon guard (add-on-owned sites only).** If an EV dispatch overlaps the battery's timed charge,
total supply draw can exceed what the main fuse should carry. Set
`grid_power_entity` to a whole-house supply power sensor (W). On every tick
inside the charge window, the daemon then lowers the timed-charge current to
keep total draw under the effective connection import limit
(`supply_max_current_a`, default 75 A, under the legacy settings), and raises
it back toward the planned current as supply headroom returns.
`supply_voltage_v` (default 240) converts the sensor's watts to amps. The
guard's writes follow the site operating mode and safety checks, as the plan's
do. Leave `grid_power_entity` empty to turn this daemon guard off. It does not run on integration-owned sites.

While the accepted topology record is unreadable, the daemon guard uses
`supply_max_current_a` at `supply_voltage_v` as its limit (both must be finite
and positive, otherwise it writes nothing). It cuts the charge current to 0 A
only while a fresh reading exceeds that limit: a finite value in W
(`unit_of_measurement` `W`) whose `last_reported` is no more than 60 s old and
no more than 5 s in the future. A missing, stale or future-dated reading, or one
under the limit, writes nothing, and it never raises the current until the
record is readable again. The cut still follows the operating mode and is read
back. **Known gap:** an accepted native connection limit lower than
`supply_max_current_a` isn't enforced while the record is unreadable; 0.30.0
cut to 0 A whenever the record was unreadable.

### SoC integrity and fallback

This section describes add-on-owned sites. Integration-owned sites use the
native SoC policy and fallback options described above, not
`solis_fallback_current_a`.

ha-spark checks `soc_entity` once a minute (see the `soc_*` settings above).

**V2L charging.** The V2L charger feeds the battery directly, so the inverter's
battery power doesn't show it. While V2L charges and the inverter discharges,
SoC can stay level for hours, which used to fail the stuck-SoC check and start
fallback. Now, when an observation has a fresh V2L reading (explicit `W`,
reported within 120 s, not negative), the check counts V2L input at face
value: it nets V2L against the signed battery power for the stuck-SoC test,
and adds V2L energy to what can explain a SoC change. On add-on-owned sites
this uses `v2l_power_entity` and needs `battery_power_discharge_sign`; on
integration-owned sites set the V2L charger's power sensor in **Site topology
and limits**. A missing, stale or invalid V2L reading leaves the check exactly
as strict as before, for that observation too.
The companion integration shows fallback state in **Fallback active** and the
plan's SoC status and reason in **Plan status** attributes. The log and action
lines give the detailed operating state and recovery progress:

- **Blocked** (`pending_failure`): from the first failed check, real SoC-based
  programming and charge-rate increases are refused with a `[BLOCKED]` line
  quoting the reason. The program already on the inverter is left as it is,
  and the supply guard can still reduce current.
- **Fallback threshold** (`fallback_threshold`): `soc_failure_threshold`
  consecutive failures without a configured `solis_fallback_current_a`, or
  without a Solis inverter. Nothing new is written. AlphaESS has no fallback
  and refuses new programming while the SoC fails.
- **Verified fallback** (`fallback_verified`, `fallback_confirmed: true`): the
  Solis fallback charging schedule (`charge_window_start`–`charge_window_end`
  at the fallback current ceiling) read back as written, logged as
  `[FALLBACK]`. The supply guard may lower it and restores no higher than the
  ceiling.
- **Failed or unconfirmed fallback** (`fallback_requested` or
  `fallback_failed`, `fallback_confirmed: false`): the write failed or did
  not read back, logged as `[FAILED]`. Increases stay blocked, reductions are
  still allowed, and ha-spark retries each minute. In Observe nothing is
  written and the state stays `fallback_requested`.
- **Recovery** (`recovery_since`, `recovery_ready`): after
  `soc_recovery_minutes` of passing checks, ha-spark applies a fresh plan. The
  fallback remains the reported state until that plan reads back clean, logged
  as `[RECOVERED]`. If it doesn't, the fallback is kept but marked unconfirmed,
  and ha-spark retries each minute.

The fallback current is checked again before every apply against the effective
inverter and bank charge limit and the effective site supply. An above-limit
value is refused with its named reason, for example *solis_fallback_current_a (X
A) is above the effective charge limit (Y A)*, and unusable limits with *the
legacy limits are outside the supported topology*; it is never silently
clamped.

A computed plan is not a confirmed program. While the SoC is untrusted, the
SoC-dependent plan sensors show `unavailable`, and only a matching read-back
counts as confirmed. The failure count and fallback status survive a restart;
recovery progress does not, so the wait starts over.

### ML load model (optional)

The add-on image includes scikit-learn. A standalone install needs the
`[habits]` extra; without scikit-learn, `load_model: ml|auto` falls back to the
slot-profile median.

The ML model is a gradient-boosted quantile model that forecasts tomorrow's
load from Open-Meteo temperatures (heating degree hours drive heat-pump
demand), day of week and season, recent load, recorded occupancy, and UK bank
holidays.

- `load_model`: `median` (profile only), `ml` (use the model whenever it can
  run), or `auto` (default), which uses ML only while ha-spark's own forecast
  evaluation shows it beating the median over the trailing 14 days, scored
  against actual consumption from HA statistics. ha-spark records both
  forecasts, so `auto` switches to ML when it wins and back to the median when
  it stops winning. `ha-spark stats` shows load accuracy for you to read.
- `buffer_mode`: `fixed` keeps `charge_buffer_pct`; `quantile` replaces it
  with the model's own uncertainty, (P90 − P50)/P50, whenever the ML forecast
  drives the plan, so days with a narrow forecast range buy less margin.
- `latitude` / `longitude`: site coordinates for Open-Meteo. Leave them unset
  to use HA's configured location. ha-spark caches fetched past temperatures
  in the signal ledger, so the model can still run from recorded data when
  Open-Meteo is unreachable.

The model only supplies load numbers to the deterministic planner. On any
failure ha-spark falls back to the median forecast.

### Context facts (away / guests)

Context facts tell the planner about days that won't look like a normal week,
and it scales the load forecast for them:

```
ha-spark context add away   --from 2026-07-01 --to 2026-07-14 --note Italy
ha-spark context add guests --from 2026-12-24 --to 2026-12-27
ha-spark context add high_usage --from 2026-08-10 --to 2026-08-10 --factor 1.5
ha-spark context list
ha-spark context remove 3
```

`away` multiplies the forecast by `away_load_factor` (default 0.4), `guests`
by `guests_load_factor` (default 1.3), and `high_usage`/`low_usage` by the
`--factor` you give. Overlapping facts multiply. The plan report's forecast
line lists every active fact, so you can see each adjustment and remove it by
id. Facts only change the forecast. They never write to hardware.

You can also set them in plain language through `ha-spark ask`, and through
any chat interface connected to it:

```
ha-spark ask "I'm on holiday for the next two weeks"
  Noted. Away Sat 13 Jun to Fri 26 Jun. The planner will assume about 40% of
  normal load on those days. Undo with `ha-spark context remove 4`.
ha-spark ask "what do you know about my holidays?"   # lists stored facts
```

When Ollama is reachable, it extracts the dates as strict JSON, which ha-spark
validates before storing anything. Offline, a deterministic parser handles ISO
dates and phrases like "next week", "this weekend", and "for a fortnight".
Either way, ha-spark repeats the fact back with an undo command. The language
model only records facts you can review; it never controls hardware.

### Learned habits

ha-spark learns from occupancy and away history as it builds up:

- It predicts tomorrow's **occupancy** from the weekday/weekend pattern of
  recorded `occupancy_home_frac` and passes it to the ML model.
- It learns the **away load factor** by comparing your use on past `away` days
  with normal days of the same type, and applies it once there is enough
  history (the plan report marks it `(learned)`). Until then it uses the
  configured `away_load_factor`.

`ha-spark learn-factors` shows the current learned away factor, tomorrow's
predicted occupancy, and any advisory habit predictions. The agent's
`get_predictions` tool also returns advisory predictions. These predictions
never write to hardware; there is no predictions sensor.

### V2L (vehicle-to-load, optional)

V2L is a manual physical adapter with no control API, so ha-spark only reads
it. When `v2l_power_entity` is set, each daemon tick reads the car's V2L
discharge power (W), adds it to the kWh delivered this session, values that
energy at the configured rates less conversion losses, and sends HA
notifications. The companion integration reads the session values in the plan
summary.

| Setting | What it must be |
|---|---|
| `v2l_power_entity` | V2L discharge-power sensor (W). Empty (the default) disables the feature. |
| `v2l_round_trip_efficiency` | Charge and discharge conversion losses combined into one efficiency (default `0.85`). ha-spark divides delivered kWh by this to get the energy needed to refill the car. |
| `v2l_peak_rate_gbp` | £/kWh import rate that V2L saves while it runs (default `0.30`). |
| `v2l_offpeak_rate_gbp` | £/kWh cheap rate used to refill the car later (default `0.07`). |
| `v2l_cutoff_time` | Local time the cheap window starts. The unplug notification fires at or after it (default `01:00`). |
| `v2l_notify_service` | Deprecated fallback Home Assistant notify service name without `notify.` (for example, `mobile_app_<device>`), scheduled for removal. `notify_service` takes precedence; this is used only when `notify_service` is blank. |
| `v2l_max_rate_kw` | Integration-owned maximum V2L rate retained in the legacy topology (default `3.0` kW); not used to schedule charging. |
| `v2l_rectifier_efficiency` | Rectifier efficiency from the car's AC output into the house battery (default `0.94`). |
| `v2l_charge_kw` | DC rate the rectifier charges the house battery at (default `2.15`, the measured rate at its 10 A AC input limit). Sets the "start V2L by" time. |
| `v2l_soc_tolerance_pct` | How many SoC points below the overnight plan's expected path, on an Axle event day, count as the plan having been wrong (default `5`). |

The companion integration provides `sensor.ha_spark_v2l_energy_kwh` (session
total) and `sensor.ha_spark_v2l_net_saving_gbp` (avoided peak import minus the
cheap-rate refill cost, which can be negative). For current discharge power,
use your V2L power source entity. Only part of the car's AC output offsets
import: it passes the rectifier into the house battery and then the battery's
discharge leg, taken as the square root of `charge_efficiency`. The session tally survives restarts and
resets at the start of a new day once the car is idle.

ha-spark sends two kinds of reminders per session, each at most once:

- an unplug reminder at the cutoff, because the cheap window is starting and
  powering the house from the car no longer saves money;
- a reminder to plug the car in to recharge when V2L stops.

**V2L needed.** When the forecast shortfall exceeds 1 kWh and `notify_service` is set, ha-spark sends
one notice in the three hours before the charge window opens and one in the
two hours after it closes. The evening notice projects the shortfall after
charging; the morning notice uses the actual battery level and doesn't count
planned daytime purchases. Each gives the estimated kWh short and, when the
forecast shows the battery reaching its floor, when to plug in. These notices
work in every operating mode without a V2L power sensor. On nights with a
forecast shortfall over 1 kWh, native charging sizes the overnight current to
deliver what is still needed within half an hour (the replan interval), up to
the bank's charge limit, instead of spreading it over the whole window. Each
replan resizes it, so it tapers to zero at the target SoC, and the usual
operating-mode and device safeguards apply.

**Top-up request for an underfunded Axle event.** ha-spark asks you to start
V2L when a paid export slot would still be skipped for funding, even after
spending the post-event reserve. It asks only when the charge window can't fix
the gap, which means one of these:

- the overnight charge was capped by the effective charge limit for the window;
- on the event day, live SoC is more than `v2l_soc_tolerance_pct` points below
  what the last overnight plan expected for that time.

It also asks only when V2L energy costs less than the event pays:
`v2l_offpeak_rate_gbp` divided by `v2l_round_trip_efficiency`, the rectifier
and the battery's discharge leg. The notification gives the shortfall, the car
energy to draw, and the time to start V2L by. It goes out whether or not the
car is plugged in. You start V2L yourself. The request repeats only when the
shortfall grows by 0.5 kWh or more.

`ha-spark v2l` prints the live tally. None of this writes to hardware. The
planner reads live SoC at plan time, so it already sees the effect of V2L.

### Forecast ledger

Every plan run records its forecast for tomorrow (model, total kWh, per-slot
breakdown), replacing the earlier record for that date and model. `ha-spark
stats` compares those recorded forecasts with the energy ledger's derived base
load and reports daily error and per-slot shape error per model. `load_model:
auto` makes its own comparison against actual consumption from HA statistics to
decide whether the ML model drives plans.

The load MAE in `stats` and the forecast MAE in readiness read different
sources: `stats` compares against base load from the energy ledger, readiness
against base load from HA's recorder statistics. Both pick the same forecast for
a day, but the measured actuals can differ slightly, so the two MAEs for the
same days can differ slightly too.

A signal sampler also runs every 30 minutes and records these household
signals: `occupancy_home_frac` (from `person_entities`), `heatpump_kwh` (from
`heatpump_energy_entity`), and `temp_out_c` (from `outdoor_weather_entity`).
Each is optional; leave its entity unset to skip it. If an entity can't be
read, ha-spark logs a warning and skips that signal only.

### Readiness recording

The daemon captures half-hour slot intent and the import, export and event rates
from the plan revision in force on the boundary tick. The ledger includes the
operating mode, forecast model and config generation, battery parameters, checked
start energy, charge-window fraction and current, export, hold intent and V2L
availability. It stores the effective limits and limits source the plan used,
and guard samples are measured against the effective connection import limit.
Untrusted hold evidence is recorded as unknown; an untrusted SoC leaves the
energy estimate missing, never zero.

Records are write-once in the existing SQLite database. Mid-slot replans do not
replace them. The first daemon tick in a slot can capture it within the five-minute
boundary tolerance (`BOUNDARY_TOLERANCE`), allowing for tick drift; a missed boundary,
absent plan or missing horizon slot stays a gap,
including after a restart. Guard samples are recorded only inside the charging
window in Observe, with invalid reads retained for coverage. Recording uses reads
only, never changes authority, and failures do not interrupt control-loop work.

`ha-spark readiness slots [--days N]` lists recorded starts and gaps by household-local
day (default: seven days including today, through the current slot). The diagnostic
is read-only and does not require a running daemon or HA connection. Readiness
recording is evidence collection, not permission to change the operating mode.

After each household-local day closes, the daemon joins that day's actual metered
evidence once and stores an immutable day snapshot in the same database: the
measured grid import and export, solar generation, battery charge and discharge
per half-hour (EV charging and V2L only when configured), the gross house load,
the day's start and end battery energy, and the next cheap slot's import rate.
Required components must be configured; an unconfigured EV or V2L counts as a true
zero, while a configured component with no measurement for a slot is recorded as
a substituted zero and excludes the day — never a real zero. An hour measured
only hourly is spread evenly across its two half-hours and flagged. Days with
slot gaps, non-Observe slots or missing boundary evidence are stored excluded
with the reason. Joins are retried while HA's five-minute statistics still exist
(about ten days); a day that could not be joined in time is stored excluded with
that reason. Recording failures are isolated and never interrupt control-loop
work or write hardware.

`ha-spark readiness coverage [--days N]` prints each stored day's provenance
counts (measured, hourly-spread, substituted, absent) and every exclusion
reason, read-only from the database; it never joins a day or creates one.

### Readiness evaluation

`ha-spark readiness show` prints the current verdict, measurements, qualifying
household-local days and excluded days with reasons. It reads existing evidence
only: no HA connection, database creation, notice or authority change.

The daemon evaluates once after the most recent closed day's snapshot is saved.
It uses the **latest qualifying days**, not a fixed calendar span. A day must
have a qualifying measured snapshot, a replayable intent history and a driving
forecast issued before the local day started. Cost replay carries its own battery
energy from the day's actual start and values the ending-energy difference at
the next cheap import rate. Any zero-filled derived-load slot excludes the day.
Forecast MAE compares the driving model with its paired median on identical days,
against measured base load (gross house load less V2L). A model change, any
median-driven day, missing paired median or zero baseline MAE is insufficient
evidence. Missing days are never treated as zero cost or zero breaches.

| Setting | Default | Validation / meaning |
| --- | --- | --- |
| `readiness_window_days` | `21` | Positive integer; latest qualifying household-local days required |
| `readiness_mae_improvement_pct` | `10` | 0–100%; minimum MAE improvement over the median |
| `readiness_max_cost_delta` | `0.0` | Finite GBP; maximum total replay minus incumbent cost |
| `readiness_min_guard_coverage_pct` | `90` | 0–100%; valid guard samples / expected in-window minute ticks |

Passing requires cost delta at or below the threshold, zero would-have-breached
guard events, sufficient guard coverage and the forecast improvement margin.
Measured failures take precedence over insufficient evidence. The first pass
persists a notice flag before sending a notice with the numbers to the configured
notify target (or an HA persistent notification). Further passes do not resend;
only a failing evaluation re-arms it, not insufficient evidence. Delivery or
recording failures are isolated. Readiness is a recommendation: it never changes
the operating mode, authority epoch, holds or hardware behaviour.

### Statistics

The `stats` command, the Statistics screen, the `get_statistics` agent tool and
`/api/history` show what happened, what it cost, and what the battery and
ha-spark saved together. All of them read the same durable energy ledger and
use the same pure statistics function, so for any range `/api/history`
accepts they compute the same figures and the same coverage. They differ in
what they show (the CLI prints daily Axle earnings and the delivery rate, not
each event's outcome) and in failure handling: when the ledger or Axle history
can't be read, `stats` exits 1 and `get_statistics` fails the request, while
`/api/history` returns 200 and marks the statistics unavailable.

#### `ha-spark stats --range day|week|month|year|all [--at YYYY-MM-DD]`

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

#### Coverage

Energy coverage is the share of half-hours with trustworthy measurements for
both house load and base load. Cost coverage is the share of all half-hours in
the range that were priced: a priced half-hour needs trustworthy measurements,
captured import and export rates and no unpriced reason. Totals sum only
covered slots. A gap, reset, non-finite or wrong-unit reading is marked and
left out, never presented as zero. Unpriced reasons include missing rates,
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

#### Axle earnings and delivery rate

Accepted export events are recorded on add-on-owned and integration-owned sites
with their window, direction, committed energy, event rate and lifecycle state.
If ha-spark first sees an acceptance more than two minutes after it happened
(for example after the add-on was down), the committed energy is recorded as
unknown rather than taken from a later plan, so that event's outcome shows
`unknown`. Recent supplier reads are stored, so a cancellation is still
recognised across a restart.
Outcome and delivered energy are worked out from the ledger each time
statistics are read, so a later fill can change them. Estimated earnings = grid export measured in the window × the event
rate ha-spark recorded. This is a credit in actual cost and battery savings;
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

#### Statistics screen

The ingress app's **Statistics** screen (`#/statistics`) shows Day/Week/Month/Year/All time with Previous/Next stepping, aligned to the
household clock. The Day view is the same half-hour grid as the plan view.
Flows, costs and Battery savings show the formula. The half-hour chart's key
explains its markers: G (gap), F (statistics fill), D (distributed), H (lower resolution,
hourly) and U (unpriced). Opening a half-hour shows captured rates, session
credit and cost inputs. Axle earnings (estimated) and event outcomes, forecast
accuracy and meter reconciliation each show "unavailable" on their own when
their evidence can't be read. Coverage follows the rule above, so every period
matches `stats` exactly.

#### Date format

In the ingress **Settings** screen (`#/settings`), **Date format** sets how
all dates are displayed. Choose `16-01-2026` (default), `16/01/2026`,
`2026-01-16`, or `Friday 16 January` (with the year shown for other years).
Saving it changes only the display; it doesn't replan.

#### Repair data

Settings → **Statistics data** (`#/settings`) holds the owner-only "Repair
data" button, and `ha-spark repair-stats` runs the same job from the CLI. One
run at a time, in the background: it re-checks every stored closed day against
the plausibility rule, turns a value that fails it into a rejected gap, and
re-fills gaps (rejected included) from Home Assistant statistics — five-minute
rows within retention, hourly rows beyond it. Values that pass the rule,
captured rates and session evidence are never touched, and the job writes only
the ledger, never hardware. The section shows the last run's time and result
("checked X days, fixed Y slots, Z still gaps"); a failed statistics read
ends the run with those gaps still counted, and a stale run older than six
hours counts as failed so a new one can start.

#### Meter history

The background Octopus pull fetches the previous day's grid-import intervals
once they are published, using the configured credentials. It resumes from
household midnight of the newest day in the last seven that is missing any
half-hour, so a partly published day is completed later; after a longer gap it
catches up from the newest stored interval. A failure shows as a `Meter history` row in `health`
and retries hourly. The store is used only for reconciliation in `stats`; it
does not feed the load forecast. `import-csv` rejects the whole file on any
invalid row. `pull-consumption` still works.

#### Agent tool

`get_statistics(range, at)` at the `read` level returns the same buckets,
totals, Axle delivery rate and event outcomes as `stats` and `/api/history`,
with the same coverage rule.

### Tariff

`rate_offpeak_gbp_kwh`, `rate_peak_gbp_kwh`, `rate_export_gbp_kwh`: the rates
for the cost projection printed with each plan. `stats` prices history with the
rates captured at slot close, never repriced later.

`tariff_provider` selects how ha-spark prices plans. `fixed` (the default) uses
the rates above and the charge window. `dynamic` prices each half-hour slot at
its live price from an HA price sensor and treats the cheapest slots as "cheap"
for costing; the charge window itself doesn't change. Set
`dynamic_rates_entity` to an entity whose `rates` attribute is a list of
`{start, end, value_inc_vat}` (e.g. the BottlecapDave Octopus Energy
integration's `event....current_day_rates`). `dynamic_rates_entity_tomorrow`
is optional and covers tomorrow's slots the same way. If a read is missing or
bad, ha-spark falls back to the fixed rates. `ha-spark health` reports the live
provider status.

`octopus_intelligent` reads prices from the Octopus standard-unit-rates REST
API and planned dispatch windows from the Octopus Kraken GraphQL API, instead
of from HA sensors. Dispatch and cheap-window handling is otherwise the same as
`fixed`. It needs `octopus_api_key` and `octopus_account_number`. It discovers
the current import tariff and product codes from the account API on each rate
fetch, so a tariff switch is picked up without a restart. Existing
`octopus_product_code`/`octopus_tariff_code` settings are optional manual
overrides; set both to skip discovery. If the account has multiple import meter
points, set `octopus_mpan` in the store to choose one. If that setting
does not match, or discovery fails, rates fall back to the fixed rate/window
and `ha-spark health` reports a warning. `octopus_meter_serial` is only needed
for consumption reads. ha-spark never logs or echoes the API key, account
number, or MPAN.

`export_event_provider` selects an independent export-event source: `none`
(the default) disables event reads, and `axle` adds supervised Axle export
events on top of any `tariff_provider` (`fixed`, `dynamic`, or
`octopus_intelligent`). Import prices and dispatch holds still come from the
selected tariff; a dispatch hold takes priority over an overlapping export
window. `ha-spark health` reports the tariff and export-event providers
separately. Set `axle_api_key` to the
static token from Axle's Home Assistant account page. `axle_event_entity` can
name the Home Assistant mirror entity, which ha-spark reads if the direct
request fails. Set `axle_event_rate_gbp_kwh` to the paid export rate, because
Axle's Home Assistant event response doesn't include one. The provider accepts
only explicit, fresh export windows. Import events and malformed or stale
responses produce no export slots. Enter the API key with
`ha-spark config set-secret axle_api_key`; it lives in the secrets file and
ha-spark never writes it to logs or reports.

**Importing an older `tariff_provider: axle` configuration:** the old `axle`
tariff value has been removed. Change it to `fixed` (or `octopus_intelligent`,
with its required credentials) and add `export_event_provider: axle` in the
saved file before importing it. Other Axle field names are unchanged.

Set `notify_service` to the bare Home Assistant notify service name, such as
`mobile_app_<device>` (without `notify.`), for all notifications, including V2L and
export lifecycle notices sent to the person supervising. The name may contain
only lowercase letters, digits and underscores; anything else is refused when
it is saved. ha-spark sends one
notice when it accepts an event, one
after a verified export start, one after verified cleanup, and one for a
terminal abort. On native sites these come from the integration's durable
transition log, including transitions made while the add-on was down. `armed`
is logged but sends no notice. `clock_hold` is retryable, and so is
`unverified`: an export window or discharge-current write that did not read
back before the event start sends **Axle export held: write not verified**
once, with its safe result, and ha-spark retries every pass. It becomes
**Axle export aborted** only if the event starts without a verified arm or a
cleanup fails, and once a held event is aborted it never arms again: later
passes, a new supervision and restarts refuse it as `export_aborted`. `not_supervised` produces a terminal abort notice. `tripped` becomes **Axle export aborted**
with reason **site export over limit**; it is not a cleanup notice. Notices are
deduplicated by event and lifecycle step. A notice is never proof that a hardware write succeeded. Leave both `notify_service` and
the deprecated `v2l_notify_service` blank to turn the notices off. The
supervised procedure is in `docs/runbooks/supervised-axle-export.md`. Native
export notices use `notify_service` only, not `v2l_notify_service`.

On a legacy Solis, an export window fires on the inverter's own clock. ha-spark
refuses to arm one unless `sensor.<solis_control_hub>_inverter_clock` (add it
from `docs/solis-control-modbus-overlay.yaml`) is under 60 s old and within
`inverter_clock_tolerance_minutes` of the household clock (`timezone`).
Otherwise it sends an "Axle export held: inverter clock" notice and retries on
each pass. `ha-spark health` reports the clock error as a warning above the
tolerance and a failure at 30 minutes or more. `ha-spark solis sync-clock` sets
the inverter clock from the household clock and reads it back. It writes only
when the site operating mode authorises clock changes. ha-spark never runs it on its own, except after
a daylight-saving change when `inverter_clock_dst_sync` is on.

For paid export, the planner uses the effective discharge each bank can give,
capped by both the bank and its inverters, as its battery output. It uses the
site export limit as your installation's grid-export limit: the stricter of your
DNO export permission and the export direction of the supply current limit.
Under the legacy settings the permission defaults to 3.68 kW (16 A
single-phase); set it to the permission in your DNO's approval. In a saved
topology the DNO field defaults to 0, meaning no export. These caps are separate
from the Solis prototype's fixed 62.5 A timed-discharge command. Under a saved
native topology that command is refused when it exceeds the effective inverter
or bank discharge ceiling; the legacy settings keep it unchanged. The planner
applies the same fixed-command check and skips such a slot with
*Skipped paid slot: fixed export command exceeds the effective discharge
ceiling.* The export path is supervised and has not been validated on hardware
for unattended use. Follow the
[`supervised Axle export runbook`](../docs/runbooks/supervised-axle-export.md)
for every live test.

### Octopus API (optional)

`octopus_api_key`, `octopus_mpan`, and `octopus_meter_serial` enable
`ha-spark pull-consumption`, which downloads grid-import meter history for
reconciliation in `stats`. The daemon also pulls the previous day's intervals
in the background once Octopus publishes them. The load forecast does **not**
use it. The same `octopus_api_key` also serves the `octopus_intelligent`
tariff provider above.

### Daytime cheap and free charging

These are runtime settings in ha-spark's own store, not the Supervisor
**Configuration** tab. They work independently of `tariff_provider`:

| Setting | Default | Meaning |
| --- | --- | --- |
| `octopus_backend_api_url` | `https://api.backend.octopus.energy/v1` | Octopus backend endpoint for Weekend Happy Hour bookings. Blank turns that source off. The endpoint is undocumented and may change without notice. |
| `happy_hour_enabled` | `true` | Read booked Weekend Happy Hours. |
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

**Native Solis actuation only.** On an integration-owned native Solis site in
Optimise, the add-on sends a dated charge device intent using API version 5.
An older integration gets no daytime window. The integration writes the charge
half of Slot 2 and verifies it by read-back. Slot 1 (overnight charging and
exports) and Slot 2's discharge half are untouched. Solis has one charge current
for all slots, so it follows whichever charge window fires next. A later-day
window is deferred until its clock time cannot fire early.

No daytime window is armed in Protect, fallback, temporary manual control or
Observe, with untrusted SoC or an untrusted inverter clock, or during a hold
on that inverter (`hold_active`). Add-on-owned, AlphaESS and legacy Solis sites
get no daytime window; the plan names the refusal.

**Dispatch purchase handover.** Off by default. Turn it on in the integration's
**Options → Dispatch purchase handover** (native topologies only). It needs
API version 6 on both sides; with an older add-on or integration the dispatch
hold keeps refusing. This add-on proves the purchase from the integration's
evidence sources, which needs API version 7 (see the evidence settings above). When it is on, the plan buys from a started dispatch with
the car drawing, as on an inverter without a coarse hold, and sends the window
with its target SoC. The integration arms Slot 2 while the hold still has the
power switch off, checks it by read-back, and only then turns the switch on. A forced charge window keeps the battery charging rather
than feeding the car (#704). The hold takes the switch back two minutes before
the window ends, once trusted SoC is within 2 % of the target, at once if SoC is
untrusted, whenever the site leaves Optimise or the dispatch ends, and before
anything changes the window. That window is never handed over again. Each
half-hour's plan buys only that half-hour, so a long dispatch turns the switch
off for a few minutes around each half-hour boundary. If arming or the
switch write fails, the hold stays on. If taking the switch back fails, ha-spark
retries every 30 seconds, sends the **A protection hold could not be applied**
notice and raises the repair **Protection hold not taken back** until the switch
reads off. A restart forgets the handover, so the hold turns the switch off on
its first check.

The window is cleared at its end, when no purchase remains and when the site
leaves Optimise. Every clear is confirmed by five further zero reads. A failed
clear is retried every 30 seconds and raises the Home Assistant repair
**Daytime charge window not cleared**. The inverter may charge daily at that
time until it is cleared. The durable record survives restarts and Re-probes,
so the integration still clears it without the add-on.

Not included: Power-ups (#684), shrinking the purchase before a session (#685)
and live trimming of the Happy Hour session allowance; live trimming is not
planned.

### Ollama (optional)

`ollama_url` / `ollama_model` point at a remote Ollama instance (e.g. over
Tailscale) for the natural-language features. The planner works without it,
and `health` reports a missing Ollama as a warning.

When Ollama is reachable, `ha-spark ask` gives it the plan ha-spark computed,
so its answers explain that plan:

```
ha-spark ask "why is it charging at 42 A tonight?"
ha-spark ask "what does tonight cost vs no battery?"
```

The model sees the same plan the `plan` command prints and only answers home
energy questions. It explains and reports, and never controls hardware. If
Ollama is down, the deterministic offline parser answers the energy questions
it recognises.

### HTTP API (for companion integrations)

The companion integration uses `POST /integration/heartbeat` directly on the
add-on's port 8099, not ingress or `/api/*`. It sends the site snapshot and
receives the plan summary, using a per-boot bearer token supplied by Supervisor
discovery. The add-on keeps that token only in memory. Requests carrying
ingress headers get `403`, missing or bad tokens get `401`, unsupported API
versions get a `409` version refusal, and authenticated requests in
configuration repair get `503`. The route is not served on the agent port or
in standalone mode. The port is not mapped to the host network.

The current API version is 7. Snapshots may carry the site topology, major-load
readings and supply guard state. Dated daytime charge intents need version 5,
dispatch purchase handover version 6 and the integration's evidence options
version 7; an older peer gets none of those. A snapshot without topology
blocks means the legacy limits, and nothing changes until you save a
topology. Both halves support versions 1–7, so either update order works.

The separate `/api/*` ingress endpoints answer only connections from Home
Assistant's ingress proxy (`172.30.32.2`); requests from any other address get
`403`. Forwarding headers such as `X-Forwarded-For` are ignored. In
standalone/dev mode (`ha_url` + `ha_token`) the listener binds only to
`http://127.0.0.1:8099`. Ingress endpoints:

- `GET /api/health`: liveness, when the latest plan was computed, and the read-only
  integration link (state, site id, integration release and API versions, snapshot time and age)
- `GET /api/plan`: the latest plan as sensor-style rows, plus the plan view's
  `timeline` on ingress
- `GET /api/history?range=day|week|month|year|all[&at=YYYY-MM-DD]` (the
  Statistics screen): ledger buckets, totals and coverage for a household
  calendar range, counted up to now as in `### Statistics`; future, malformed,
  repeated `at`, or mixing with `resolution`/`from`/`to` is a 400.
- `GET /api/history?resolution=slot|day|month&from=...[&to=...]` (`to`
  defaults to now; `slot` covers one household day and may omit `from`, giving
  today so far for the plan view; `day` ≤ 366 days; `month` unbounded): ledger
  buckets, totals and coverage; a missing `from` (except `slot`) or naive,
  inverted or future bounds are a 400; an unreadable ledger still returns 200
  with `unavailable.statistics`. Successful responses in both forms set
  `Cache-Control: no-store`.
- `GET /api/status`: Home's Now and Next, SoC, integration link and mode, with
  SoC-derived figures withheld while SoC isn't trusted
- `GET /api/savings`: Battery savings, coverage, Axle earnings and free-session
  value for this week, this month and since the energy ledger began, plus
  `missing_components` (component codes only, no entity IDs)
- `GET /api/activity[?day=YYYY-MM-DD]`: one household day's Activity (today by
  default), with each source's availability; a future or malformed day is a 400
- `GET /api/carbon`: the cached NESO regional carbon rows for the selected region
- `POST /api/replan`: ask the daemon for a fresh plan. It requires the ingress
  proxy's valid `X-Remote-User-Id`, `X-HA-Spark-Request: replan` and
  `Content-Type: application/json`. A finished replan returns an `outcome` of
  `applied`, `computed_only`, `combined` or `not_applied`; a refused device
  action is a 500 with `not_applied`, 504 means the request is still queued, and
  503 means no daemon, configuration repair or a full request queue.
- `GET /api/config`: the settings service's read view, with revision, field
  metadata, input keys and pending-restart status; secrets are set/unset only.
  In repair it returns reasons and a repair token instead.
- `POST /api/config`: merge `{"expected_revision": 1, "changes": {...}}` through
  the settings service. Returns the new revision, changed field names and
  `live` or `pending_restart`; 400 for sanitised validation reasons, 409 for
  a revision conflict, or 503 in repair.
- `POST /api/config/import`: replace inputs with
  `{"expected": 1, "document": {...}}`, or use the current repair token as
  `expected` in repair. This is the only configuration write accepted in repair.

The config POST endpoints require the ingress proxy's valid `X-Remote-User-Id`,
`X-HA-Spark-Request: config` and `Content-Type: application/json`. Failed request
checks return 403 or 415. All writes use the same validation and save guards.

The config endpoints exist only on ingress. They aren't served on the
published agent port, whatever the token, or on the standalone/dev listener.

### API clients (read-only)

The agent surface lets other programs read ha-spark's data. It is off by
default. To enable it, run `ha-spark config set agent_surface=on
agent_expose_port=true`, map `8098/tcp` to host port **8098** in the
add-on's **Network** settings, and restart the add-on. Leave the port
unmapped unless you use it. Neither Home
Assistant ingress nor the standalone/dev listener serves `/agent/*` or `/mcp`.

#### Manage clients

No clients exist until you create one. Give each program its own named client.
Run these commands as the owner from a shell in the add-on container, with the
ha-spark daemon running. The CLI uses the owner-only Unix socket, not HTTP.

```sh
ha-spark api-client create NAME
ha-spark api-client list
ha-spark api-client revoke NAME
ha-spark api-client set-level NAME read
```

Replace `NAME` with a unique name of 1–32 lowercase letters, digits, underscores
or hyphens. `create` prints the bare token once; save it securely for that program.
ha-spark stores only a hash of the token. `list` prints a JSON array with
`name`, `level`, `created_at`, `last_authenticated_at` and `revoked_at` for each
client, never its token. `revoke` permanently stops that token from working
without affecting other clients. `revoke` and `set-level` print nothing on
success. Every client is at the `read` level in 0.47.0.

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
computation. Each includes `generated_at`, the snapshot time. At boot, before
the first snapshot, all three return `status: unavailable` with
`generated_at: null`. A hot reload keeps the last snapshot and its
`generated_at` until the next daemon tick replaces it. If a plan has no stored
run (for example, a fallback plan), `get_plan` returns `status: ok`, while
`get_state` and `get_forecast` return `status: unavailable`.

`get_statistics(range, at)` accepts `day`, `week`, `month`, `year` or `all` for
`range`. Omit `at` to use today on the household clock, or pass `YYYY-MM-DD`.
The current period is counted up to now, with the same figures and coverage as
`stats` and `/api/history` (see [Statistics](#statistics)).

There is no client health endpoint. Clients cannot submit a replan, add facts,
change settings or the operating mode, or control devices. The companion
integration does not accept API client tokens.

#### Reach the port over Tailscale

- **Path A — direct over the tailnet.** Map port 8098 as above. From a device on
  your tailnet, use the Home Assistant host's tailnet IP or MagicDNS name, for
  example `http://100.x.y.z:8098`. Tailscale encrypts the tailnet leg.
- **Path B — HTTPS with Tailscale Serve (optional).** Use the Home Assistant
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

- **Verified:** No client-specific setups have a recorded successful trial yet.
- **Unverified (#280):** Claude Code and open-webui have not been tried with
  this API over Tailscale.
- **Unsupported:** Claude's hosted apps (claude.ai, Claude Desktop custom
  connectors and Claude mobile) connect from Anthropic's cloud and cannot
  reach a LAN or tailnet address. Home Assistant's MCP client accepts only
  OAuth bearers, not ha-spark's API client tokens (#281).

**Upgrading to 0.47.0:** The old shared token no longer works and its file is
removed on upgrade. Create a separate API client for each program that still
needs access.

## Onboarding

1. **Check the Log tab** after the first start. The add-on runs
   `ha-spark health` and prints one line per check: HA REST, HA WebSocket,
   Ollama, SQLite, load history, supply guard, effective limits, topology,
   tariff provider, household clock, inverter clock (Solis only), notify
   service (when configured), entity config, and integration link. The link is
   connected, never connected, unreachable after
   90 seconds, or version skew. With no daemon running (as in the startup check, which runs
   before the daemon) the link is unknown and not flagged. A missing or disconnected integration
   is a warning, never a failure, including in configuration repair.
2. **Map your entities.** From a shell in the add-on container (e.g. the SSH
   add-on with `docker exec -it addon_<slug> sh`, or the add-on's own
   terminal), run `ha-spark onboard`. It scans your HA entities and proposes
   one for each config field, with the reason it matched and whether it agrees
   with the current setting:
   - `ha-spark onboard --preset solis` fills anything it can't match from the
     reference Solis/Solcast/Octopus/zappi setup.
   - `ha-spark onboard --write` also prints an import-ready YAML settings
     fragment and `ha-spark config import onboard.yaml`. Save only the fenced
     YAML as that file. Import replaces non-secret inputs: merge with an export
     first if you need to retain other settings. The fragment contains no secrets.
   - `ha-spark onboard --json` prints the proposals as JSON for other tools.

   The proposals are advisory. Review them and save with `ha-spark config set`
   or the printed import command; discovery itself never rewrites your config.
3. The load forecast needs hourly household-load history:
   - `ha-spark backfill-load --list` lists statistics you can import. Then
     `ha-spark backfill-load --from <entity_id>` imports one as
     `ha_spark:house_load` history. `ha-spark onboard` tells you when there is
     enough history.
   - Or set the `derive_*_entity` settings (grid import is required) and run
     `ha-spark backfill-load --derive` once. See "Derived base load" above;
     each plan run then keeps the last 48 hours up to date.
4. If `notify_service` is configured, run `ha-spark notify-test` from the add-on
   shell. Confirm that the test notice arrived on the intended device. A
   successful command only confirms Home Assistant accepted the send.
5. `ha-spark plan` prints tonight's plan without applying it.
6. Leave the add-on running; it recomputes the plan every half-hour. When the
   Observe plan looks right, disable conflicting automations, confirm
   the transport and evidence reads are healthy before enabling Optimise.
   Native Solis uses the setup and authority-switch steps above, not an overlay.
   Follow the handover procedure linked above.

## Hold evidence freshness and durable ownership

The settings and sibling-liveness rules below describe add-on-owned sites.
Integration-owned sites use **Native protection evidence** above, including its
optional group liveness entities and per-source `*_max_age_s`. Health's Evidence
rows on those sites show the integration's snapshot validity, maximum age and
`sibling=yes|no`, rather than the add-on's evidence settings.

Only fresh EV/dispatch evidence can start a new hold. A confirmed EV hold
survives stale evidence and restarts, and clears after five strictly advancing
fresh not-charging reports. Stale or backwards reports reset that clearance
sequence; equal report times do not advance it. A dispatch hold ends at its
last trusted end; stale updates cannot extend it. Unreadable schedules remain
untrusted, not trusted-empty; dispatch evidence filtering still happens before pricing.

Each configured source has its own maximum age in seconds:

`hold_degraded_minutes` (default **60**, range **5–1440**) controls when a
retained owned hold without fresh evidence raises a degraded notification. It
notifies once per stale episode, including across restarts; fresh evidence
re-arms it. EV hold clearance progress and the last trusted dispatch end are
persisted, and settings reloads do not reset them. A saved request is not a
read-back confirmation. In Optimise, a settings save is refused before persistence
if it would invalidate the fallback charging schedule (including its current,
window or limits). Remapping a held switch retains the original hold and raises
a degraded notice; move to Observe before the replacement mapping can act. A
release is never redirected to the replacement entity.

Owner-Off switches without an owned hold are never
released by hold reconciliation. A release writes the switch On only once the
schedule it hands back to reads back: the resident slot-1 schedule in Protect;
in Optimise this plan applied and verified, or the verified fallback schedule
while fallback is active. Until then the hold stays and a refused line is logged.
`ha-spark health` warns while a release is refused, naming why (switch unreadable
or schedule not verified). After `hold_degraded_minutes` one notification is sent
per episode, including across restarts; a verified release re-arms it.

| Setting | Source | Default |
| --- | --- | --- |
| `ev_status_max_age_seconds` | `ev_status_entity` charging status | 300 |
| `ev_plug_max_age_seconds` | `ev_plug_entity` plug status | 300 |
| `ev_power_max_age_seconds` | `ev_power_entity` car power | 300 |
| `live_dispatch_max_age_seconds` | `dispatch_entity` live state | 300 |
| `adjusted_rate_max_age_seconds` | `octopus_rate_entity` adjusted-rate flag | 300 |
| `dispatch_grid_power_max_age_seconds` | `dispatch_grid_power_entity` grid power | 300 |
| `battery_power_max_age_seconds` | `battery_power_entity` direction evidence | 300 |
| `octopus_dispatch_max_age_seconds` | Octopus API dispatch windows | 2700 |

Settings require `0 < max_age_seconds <= 86400`.
An explicitly unset/`None` limit is **unknown**, with
`no validated max-age; set <option>`; no unmeasured source should acquire a
guessed default.

**How defaults were measured:** read-only sampling of HA `/api/states` every
10 seconds for 30 minutes on the reference household, 2026-10-19
23:00–23:30 UTC. All sampled entities advanced HA's top-level `last_reported`
only when their value changed. EV charger status, plug and charging power
(one charger integration), and supplier live-dispatch/current-rate entities
had zero reports (their previous reports were hours old): change-only sources.
Charger-integration grid power (same device as EV status) had 28 reports,
median gap 61 s, maximum 122 s. Inverter battery power had 53 reports,
median gap 15 s, maximum 165 s. The 300 s power limit is approximately twice
the largest observed gap, rounded. Change-only sources use the same 300 s
limit for sibling liveness. Octopus API windows use ha-spark's own successful
fetch time in `gather_inputs`, on each half-hourly replan; 2700 s (45 min)
is one replan interval plus margin, not a measured HA reporting cadence.

**Configure siblings for change-only sources:** `ev_liveness_entity` covers EV
status, plug and EV power; `dispatch_liveness_entity` covers live dispatch and
adjusted rate. Both default empty. Choose an entity from the **same integration
and device** that reports regularly (for example the reference charger's grid
power). Without a sibling, unchanged values such as “Paused” or dispatch “off”
go stale 300 seconds after each change. Set the sibling rather than assuming
repeated reads establish liveness.

An own report is fresh when present, timezone-aware, non-future and within its
source's limit. Otherwise a recent non-future sibling report within that same
limit proves liveness, provided the own report is known, non-future and no more
than `MAX_UNCHANGED` (12 hours) old. Fresh own reports take precedence. When
liveness comes from the sibling, the **effective report time is the sibling's
report time**; otherwise it is the own report time. Known old reports are stale,
future own reports are future, and missing/unparseable/timezone-less own times
are unknown. Only HA top-level `last_reported` counts: never polling time,
`last_updated`, `last_changed` or attribute timestamps. Re-reading a cached
state preserves its report time and only increases its age.

**Battery direction:** `battery_power_entity` must report an explicit `W` unit.
Set `battery_power_discharge_sign: positive|negative`; there is deliberately no
default. With `positive`, positive W means discharging and negative W charging;
`negative` reverses that mapping. Absolute power below 50 W is idle. Missing
sign, non-finite/malformed power or any non-W/missing unit means unknown
direction. On the reference install the inverter read **−2851 W** while the
house imported about **4.0 kW** against about **1.0 kW** consumption: negative
was charging, so this household sets **`positive`**. Do not infer the sign
from another manufacturer's convention. Direction and time validity are
reported separately; a known direction does not imply fresh evidence.

`python -m ha_spark health` includes an `Evidence <source>` row for each
configured source: fresh/stale/future/unknown, effective report time, age,
maximum age and whether liveness came from the sibling, plus battery direction.
The evidence section is read-only: no hardware or authority-store writes.
For the supplier row it makes its own read-only fetch and reports that fetch's
validity, not the age of the daemon's last plan. The daemon's planner inputs
retain their original `gather_inputs` fetch time.

## Data

The SQLite store lives at the fixed `/data/ha_spark.db` in the add-on and
survives restarts and updates. It holds history, not settings. Standalone/dev
uses bootstrap `DB_PATH` to fix the database and data directory at startup.
`db_path` is not a runtime setting: neither a save nor an import can move the
data directory or database. Settings and secrets live beside it. The add-on
also keeps the last accepted native topology in `ha_spark_topology.json`, with
an initialisation marker (`ha_spark_topology.initialised`), beside the database.
The daemon is its only writer. CLI and offline previews can read it to compute
a plan; API plan reads serve the daemon's snapshot instead.

Dispatch power evidence: `ev_power_entity` reads direct car draw (W or kW).
`dispatch_grid_power_entity` supplies an independent grid-import reading;
set `dispatch_grid_power_invert: true` for the Solis import-negative meter.
These settings do not enable the supply guard. During an active dispatch,
car draw ≥1.4 kW or grid import ≥3 kW above forecast house load confirms it.
After ten minutes, an otherwise uncorroborated dispatch is released only when
both readable power signals are below those thresholds. Missing or invalid
power evidence retains it; live dispatch, adjusted rate, charging status and
a connected plug retain their existing precedence. Planning and the minute reconcile use the daily-average house forecast
(the latter from the last plan). The Solis preset supplies both sensors and inversion.

## Older upgrade notes

### Updating to 0.26.0

Update the add-on first, then the integration through HACS, then restart Home
Assistant and accept the discovery if this is your first install. The add-on
no longer pushes any Home Assistant states, so install the integration to keep
your plan sensors. Standalone installs no longer get those states.

Either upgrade order keeps today's entity ids: before registration the
integration removes old pushed states that have no entity registry entry.
If an earlier attempt left an id ending in `_2`, open **Settings → Devices &
services → Entities**, delete or rename the old entity occupying the desired
id, then edit the new entity's id to remove `_2`. This is a one-time fix;
check dashboards and automations for references to the old id.

#### Sensor and automation cutover

| Removed entity | Replacement |
|---|---|
| `sensor.ha_spark_soc_now` | Your inverter's SoC entity |
| `sensor.ha_spark_soc_integrity` | **Fallback active** for fallback state; SoC status and reason in **Plan status** attributes |
| `sensor.ha_spark_v2l_power_w` | Your V2L power source entity |
| `sensor.ha_spark_predictions` | No replacement in this release; the ingress plan view arrives later |

Replace references to these removed ids in dashboards and automations.
`sensor.ha_spark_plan_status` now shows `hold`, `export`, `charge` or `idle`,
not the model name. Change state triggers and conditions that match old model
names to the appropriate action values; use the `model` attribute if the
model itself matters. The `operating_mode` attribute is removed: use
`sensor.ha_spark_operating_mode` instead.

**V2L net saving** no longer has a state class: Home Assistant doesn't accept
`measurement` on a monetary sensor, so it keeps no new long-term statistics.
Its history and current value are unaffected.

### Updating to 0.25.0 (cutover)

1. **Switch the operating mode to Observe before updating**, using the mode
   page or `ha-spark mode set observe`. Wait for the handover to complete.
2. **Copy your options YAML and keep it:** open the add-on **Configuration**
   tab, choose **Edit in YAML**, and save the contents somewhere safe before
   the update. This legacy copy may contain secrets; do not share it.
3. **Update.** On the first start, ha-spark seeds its store once from
   `options.json`, or from the Supervisor's stored copy of your options. On
   current Supervisors the expected source after an update is `supervisor`,
   because the Supervisor strips retired keys from `options.json` but keeps
   them in its stored copy. The log line
   `Configuration committed ... actor=seed source=options|supervisor|defaults`
   tells you which source was used. Options never saved in the form are absent
   from the Supervisor's copy; ha-spark's code defaults match the 0.24.1 defaults.

   If no saved options are found while the operating mode is Protect or
   Optimise, ha-spark enters configuration repair with:
   “No saved options found to seed from while the operating mode is not Observe; import a saved configuration”.
   Run `ha-spark config import <file>` on the saved copy. Invalid seed values
   also require repair, not an unchecked start. In Observe the same case seeds
   defaults instead (`source=defaults`), so import the saved copy then.
4. **Check `ha-spark config show`**, confirm the mappings and limits, then
   return to your previous mode through the mode page or `ha-spark mode set`.
   Importing settings never changes the operating mode.

After updating, the Supervisor logs `Option '<key>' does not exist in the schema`
for each retired key every 15 minutes. This is expected and harmless: those
stored legacy options are no longer runtime settings. Keep your saved YAML
until you have checked the new store.
