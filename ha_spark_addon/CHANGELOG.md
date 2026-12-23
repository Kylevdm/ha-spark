# Changelog

## 0.52.0

- **Overnight balancing charge for Solis (#905).** Off by default; turn on `balancing_charge_enabled` to opt in. If enabled, the charge normally comes due every 8th night and aims for 100 % in the overnight window. The plan explains why it is due, even when there is no energy to buy. On add-on-owned sites, a full charge needs 2 hours of trusted 100 % SoC during the balancing window, fresh battery power readings and a Slot 1 current read back at 1 A or more. On integration-owned sites, the same packs must qualify for 10 minutes with no gap over 90 seconds between checks: every pack trusted, each pack's highest cell at or above 3.50 V, and each bank charging at no more than 0.05 C. Without pack telemetry, an integration-owned site cannot record a full and will aim for 100 % every eligible night once due. On integration-owned sites with every pack's highest cell voltage mapped, the new cell safety check (#959) can stop the charge if a cell runs high. On any other site, only the battery's BMS and other installed protection do that.
- **Replace derived base-load history (#956).** `ha-spark backfill-load --derive --replace` clears `ha_spark:house_load` and rebuilds it from the first available grid-import hour. The daemon checks every configured component before clearing and skips rolling refreshes during the rebuild.
- **Restart the readiness window (#956).** Run `ha-spark readiness exclude-before YYYY-MM-DD` with the rebuild date. Earlier days stay visible as excluded with the reason `base-load rebuild` and no longer count towards readiness.
- **No device-info deprecation warnings on Home Assistant 2026.12 (#966).** The integration now builds the inverter and battery-bank device details in one step, so Home Assistant 2026.12 and later no longer warn that this "will stop working in Home Assistant 2027.12". Devices, their names and their links are unchanged.
- **Cell safety check (#959).** On a site whose battery packs report their highest cell, the integration now looks at every pack each 5 seconds. A cell above 3.65 V, a pack that goes silent near full, or a pack with no reading at all stops the charge at 0 A until that charge window has ended; nothing is resumed inside the window. The cut is made in Optimise only. In Protect, Observe and Temporary manual control you get a notice and a repair instead. A diagnostic sensor for each battery bank shows what the check is doing. After a charge near full with a cell gap above 50 mV you get one summary. **The first start with this check stops a charge that is running at that moment, once**, because there is no saved record yet. It needs bms-flux 0.1.5 or later.
- **Cell safety is now shown on Home and in the plan (#996).** Each battery bank's cell safety state appears as a row on Home and as a sentence near the top of the Plan screen: what stopped or is stopping a charge, which pack caused it, when the stop ends, and why a bank has no check. Nothing is shown while the integration is out of touch, so an old stop never looks current.
- **Add-on stop no longer hangs on a waiting CLI request (#1000).** When the daemon stopped while an `ha-spark` command over the local socket was waiting for queued work, shutdown waited for that command to disconnect, which could run past the Supervisor's stop timeout. The waiting command now gets `daemon stopped` straight away. A base-load rebuild that is running still finishes first.
- **Base-load refresh errors no longer echo Home Assistant's error text (#1002).** When a recorder statistics command fails, the add-on log and `ha-spark backfill-load --derive` now name the command and Home Assistant's short error code (or `unknown`), never the error message itself.
- **A solar sensor gap no longer hides grid import in Statistics (#1003).** Each energy flow now totals its own measured half-hours. Before, a half-hour with no solar reading was left out of every total. House load, base load and costs still use only half-hours where everything they need was measured.
- **Missing solar readings at night count as 0 (#1003).** This happens at day close, when the sun is down for the whole half-hour, the sensor reported at other times that day and the site location is known. After the update, ha-spark refills closed days still within the last 10 days. These zeros are left out of the solar forecast score and its coverage.
- **Base-load and WebSocket errors no longer echo Home Assistant's reply text (#1011).** Unsupported units are reported as "an unsupported unit", and auth/subscribe failures and the authenticated log line keep only a validated short token or version (or `unknown`).
- **Documentation: native export may run unattended with Export during events on (#1032).** Nothing about how ha-spark exports has changed. The documentation now states the risk: if Home Assistant or the integration stops while an export window is set, the inverter repeats that export every day until the window is cleared. **Export during events** in the manual says what to check after an outage. Stay with any export you supervise yourself, and with any export on a legacy Solis site.
- **A repair now warns when an export window isn't cleared (#1033).** The window in the inverter has a time but no date, so one left behind can export every day. Home Assistant now shows **Export window not cleared**, with the inverter and the window's times, also in Observe and while the inverter can't be reached. It closes once ha-spark has confirmed that the window is zero.
- **A move to Observe now tells you when it skipped the fallback charging schedule (#1033).** On an integration-owned site the move still completes if the schedule is missing or refused, but you now get a notice with the reason, so you know to check the inverter's own schedule.
- **End supervision now stops an export for good while Export during events is on (#1034).** The next plan used to supervise the same event again and restart the export. Now automatic supervision leaves that event alone until it ends, even after a restart. Other events are still supervised, and you can supervise the ended event again by hand. You no longer need to turn **Export during events** off first. If the event's times change, it counts as a new event.
- **An export that isn't verified by its start never runs late (#1039).** If ha-spark can't confirm an export window before the event starts, it aborts the event and doesn't arm it again. That didn't happen if an earlier abort was already logged for the event, for example because you supervised it by hand after a **not supervised** abort, and the export could still start late. Now the event is always aborted, also after a restart.
- **You can now see how an export supervision was made (#1040).** The Mode screen says whether each active supervision is automatic (Export during events) or made by hand, and the Export supervision sensor has the same `provenance` attribute. If ha-spark can't tell, stay with it as if made by hand. No user id or name is shown.
- **Returning to Optimise after manual control is now checked (#1041).** Choosing Optimise as the mode to return to needs the same conditions as entering it directly, and a refusal names what is missing. The conditions are checked again when manual control ends. If they aren't met, the site goes to Protect and you get a notice saying why; it stays there until you choose Optimise again. If you took control in Optimise, only protection evidence, confirmed inverter limits and a valid fallback charging schedule are needed to go back. A refusal now also tells an invalid fallback schedule (`fallback_valid`) apart from a grid-charge permission that is off or couldn't be read (`grid_charge_permitted`).
- **Asking for Observe again now retries a hold that couldn't be released (#1042).** On an integration-owned site, if a move to Observe is waiting on a battery hold, each new request for Observe makes one more attempt, even if the car is still charging. Before, the request did nothing and the inverter stayed Off until the car or dispatch had finished. Automatic retries, and disabling the integration, still wait for that. The **Mode** screen now says what the move is waiting for.
- **Upgrading:** update the add-on and the companion integration together; both move to API version 10. If your packs come from bms-flux, update it to 0.1.5 first. Install outside the overnight charge window, because the first start with the cell safety check stops a running charge once.

## 0.51.2

- **A successful overnight re-read now counts as fresh (#1024).** Since 0.51.1 the integration re-reads the inverter's charge window and battery power before each protection-hold decision when they are stale (#981), but it judged that fresh read against the time the check started, so it always looked out of date and the overnight exclusion still failed closed after a gateway reconnect. The decision now uses the time after the re-read.

## 0.51.1

- **A gateway reconnect no longer cuts the overnight charge (#981).** On integration-owned Solis sites, if the gateway reconnected during an Octopus dispatch inside the overnight charge window, the next protection check couldn't see the window yet. It started a dispatch and EV hold and switched the inverter Off until the dispatch ended, which stopped the overnight charge. The check now reads the charge window and battery power from the inverter first. If that read fails, the hold still starts as before.

## 0.51.0

- When a base-load hour exceeds the site's power limits or has no grid import reading, it keeps
  the previous running total instead of writing an estimate or leaving a stale value. If the
  site's limits are incomplete, the ceiling is 24 kWh per hour.
- Rolling refreshes leave existing history alone if they cannot continue its running total.
  They resume once usable history is older than the refresh window. Run a full backfill if the
  warning persists. Unsupported units stop the import, and invalid readings such as NaN count
  as missing.
- On sites that derive base load, `ha-spark health` warns when Octopus Intelligent is configured
  or an EV dispatch is detected but no EV energy sensor is set. Without that sensor, car charging
  counts as house load.
- **Battery packs as a second SoC source (#968).** On integration-owned sites, planning keeps a trusted SoC while the inverter's battery link drops, because it can lead from the battery packs. This doesn't make the inverter's link better: writes to the inverter still fail while its link is down.
- **Options → Pack telemetry (#971).** Map the battery packs in the integration options, with a bms-flux preset or by hand for any other BMS reader: each pack's readings, full capacity and freshness limit. Home Assistant raises a repair when a pack has been untrusted for 15 minutes, when bms-flux publishes an unmapped pack (its fix lists what to map in **Options → Pack telemetry**), when the mapping is invalid, and for a pack problem finding. The preset needs bms-flux's reported SoC to use `force_update` (bms-flux 0.1.3 or later); without it a resting pack goes stale and the inverter leads.
- **Disagreement between SoC sources (#972).** If the inverter and the packs' average differ by more than 3 points for 5 minutes, the bank's SoC is untrusted until both agree again for the recovery period. `soc_integrity` fallback counts minutes with no trusted source in use, so a failure in a source that isn't in use never counts.
- **API version 9 carries the SoC in use (#973).** From version 9 the integration sends the SoC source in use and each pack's telemetry; an older add-on keeps planning on the inverter's SoC. Both halves must be updated to 0.51.0 for the add-on to plan on the packs' figure, which can read up to about 1 point above the inverter's rounded-down figure.
- **Home and the SoC trust sensor show the packs (#974).** Home names the SoC source in use and lists each pack with its trust, readings and, for an untrusted pack, its reason and report age. The SoC trust sensor gains a `source` attribute; the SoC sensor keeps the inverter's own reading.

## 0.50.0

- Legacy Solis holds: after a restart, a hold whose Off write was never confirmed is no longer adopted as ha-spark's own just because the power switch reads Off, since that Off may be yours. ha-spark never turns that switch back On; it sends **ha-spark hold not confirmed** once, and you switch it On yourself.
- Refuse v4 and later site snapshots if the topology cannot be saved, leaving pairing and authority ownership unchanged.
- With no daemon running, `solis sync-clock` on an integration-owned site now says the clock is managed by the integration, instead of reporting it as unreadable.
- **Native charge current and supply guard (#896, #898).** A verified current stays counted when a later inverter refuses its share. The guard keeps a cut on disk until it verifies the restore.
- **Supply guard during manual control (#898).** If a cut is active when manual control starts, the guard won't raise the affected inverter's current on its own. Home Assistant shows a repair asking you to set the charge current to restore charging.
- **A refused native export-current write reports the refusal and its reason (#899).** It reports `unverified` only when the clean-up that follows can't be confirmed.
- **A plan that drops an export window keeps your manual supervision for that event (#901).** The inverter's export window is still cleared and checked. If the plan restores export for the same event before it ends, you don't need to supervise it again.
- **A plan that drops export on one inverter no longer ends automatic export supervision on the others (#914).** Only the inverters named in that plan have their automatic supervision ended and their export window cleared.
- **An export clear written after a restart is reported as written (#914).** If a later step in the same apply fails, the result shows the clear's own outcome, not `refused`.
- **Supply guard ownership loss (#917).** Headroom readings no longer clear a saved cut or latch while ownership is unconfirmed. The restore budget still resets each household day, and Native Observe still clears its simulated cut from readings alone.
- **Native Solis charge setpoints use 0.1 A steps (#922).** The add-on rounds down to tenths of an amp, matching the integration. Legacy writes still round down to whole amps.
- **A native export current that fails its confirm is no longer rewritten (#924).** When the export current already reads 62.5 A but the follow-up confirm fails, ha-spark reports the window as unverified and tries again on the next apply. Before, it wrote 62.5 A again without a fresh reading.
- **Clock sync on a non-Solis inverter (#934).** A `solis sync-clock` request for an inverter without the clock-sync capability now reports one `[SKIP]` line naming the missing capability, instead of refusing with `sync-clock is Solis-only`. The daylight-saving clock sync logs that same line once per clock change, with no retry or notification.

## 0.49.0

- **Take manual control from the Mode screen (#595).** Start and end temporary manual control on integration-owned sites. The screen and CLI preview the end time before confirmation, and a changed deadline requires a fresh confirmation.
- **Pull Octopus meter readings on demand (#618).** In Settings → Meter history, owners can select **Pull now** and see the stored range and latest result. Pulling runs in the background and changes no settings, operating mode or device.
- **Manage read-only API clients in Settings (#638).** Create a client and copy its token from a one-time pop-up, see when it last connected, or revoke its access.
- **Overlapping household facts can no longer multiply the load forecast without limit (#831).**
- **The ha-spark app is explicitly administrator-only (#832).** Supervisor 2026.10.2 or later enforces this; on an older one, update the Supervisor first.
- **The integration's setup text now describes Kraken dispatches correctly (#874).** With native inverter control, a Kraken dispatch from the add-on can start or extend a hold while the car is shown charging or plugged in.
- **Add household facts from Settings (#881).** Tell the plan when you're away, have guests or expect different energy use. The screen shows whether the fact was saved separately from what happened to the replan.
- **Settings is now a menu (#881).** Find the date format under Display and Repair data under Meter history.
- **Edit add-on settings from the Settings menu (#882).** Save just the fields you changed, review your draft if another tab saved first, and see when a restart is needed.
- **Replace or clear supplier keys under Data sources (#882).** Saved keys are never shown.
- **Starting until-tomorrow manual control from the add-on needs integration 0.49.0 or later (#883).** With an older one, the add-on refuses it and asks you to update the integration. Other durations work as before.
- **Settings saves (#891, #892).** If a save fails and requires a restart, reloading the page no longer unlocks the settings sections. Submitting twice in quick succession sends only one save while it’s in progress.
- **`ha-spark api-client create` no longer claims a name is taken when the credential store is broken (#902).** Such failures now report the store as unavailable instead; a genuine duplicate name is still refused, and the client token is unchanged.

## 0.48.1

- **Home Assistant hides plan figures when the battery reading can't be trusted (#850).** The current and next actions still show, but their reasons no longer quote figures from the plan.
- **Battery holds no longer carry your inverter's switch entity id to the web app (#863).** The Mode, Home and health screens still show each hold's cause, end and confirmation; the entity id now stays in the add-on's own store, where releasing the hold needs it.
- **Home warns when a sensor records nothing all day (#865).** Look below Battery savings for the sensor name, or run `ha-spark health` to find its Home Assistant entity. Missing readings can leave statistics and savings incomplete, and history can be refilled for about ten days.
- **The "Daytime charge window not cleared" repair no longer gets stuck (#866).** A brief loss of contact with the inverter no longer raises it when no daytime window was set, and a standing one goes once the slot is confirmed zero.
- **A finished export is no longer reported as aborted (#867).** A failed routine check of the inverter was logged against the last export, even one cleared days earlier, which could mark it as aborted and send a false alert.

## 0.48.0

- **Replan says what happened (#639).** The Plan screen's Replan button now shows a result card: applied and read back, computed only (in Observe, so nothing was written), combined with a request already queued, still pending (reload the plan rather than pressing again), or not applied, with the reason in words. The card stays until you dismiss it or replan again. What a replan may write hasn't changed.
- **Choose how dates are shown (#833).** A new **Date format** in Settings applies to every screen. The default is `16-01-2026`.
- **Saving a display setting keeps the current plan (#833).** Saving the carbon region used to drop the plan, which paused battery holds until the next half-hour on sites where the add-on controls the inverter. Saving the carbon region, or the new date format and activity retention, now leaves the plan and holds alone.
- **Plainer wording and a phone menu (#852).** The operating mode, mode changes and fallback charging reasons are in plain words on every screen, and phones get a menu across the top. The Plan chart drops its empty V2L lane, and the Statistics chart explains its data markers.
- **Why this plan (#853).** The Plan screen explains why the plan was chosen, including limits, reserves and when the battery is forecast to reach minimum SoC. It labels costs as a forecast, and hides SoC-derived figures while the reading isn't trusted. The CLI, chat and read-only API use the same new wording.
- **A new Home screen (#854).** The app now opens on Home: what ha-spark is doing now and next, the battery's SoC or why it isn't trusted, the integration link on integration-owned sites, and any read-only device with its reason. It refreshes every minute while the tab is visible, greys the plan when nothing is being applied, and never shows a failed status read as current.
- **Timeline and Ledger views (#855).** Under Why this plan, Timeline links numbered chart markers to their reasons, with times on the household clock. Ledger shows which limits the plan used and why; on phones its chart opens at the current half-hour.
- **A readable Mode screen (#856).** Operating mode, transitions, holds and fallback charging are explained in plain words. You can end an export supervision with a button and a confirmation, without typing its id.
- **Battery savings on Home (#857).** See Battery savings and coverage for this week, this month and since the energy ledger began, with estimated Axle earnings and what free sessions were worth. Figures update each half-hour, or sooner after a statistics repair.
- **A new Activity screen (#858).** See by day what the plan asked for each half-hour, and Axle events. Asks are the plan's intent, not proof of a device write, and any records that can't be read say so.
- **Activity lists mode changes (#859).** It shows who asked for each change; on integration-owned sites, it shows when the add-on saw it. Recorded events are kept indefinitely unless you set `activity_retention`, for example `90d`.
- **Activity lists exports, commands and notifications (#860).** It shows export windows, command results and when notifications were sent. Notification titles and messages are not stored.
- **Compare the overnight plan with what the battery did (#861).** Plan and Activity show the overnight plan's SoC against trusted readings, starting the midnight after you update. Half-hours without both are left blank. On integration-owned sites, Activity's half-hours also show the operating mode when it was recorded.
- **Upgrading:** update the add-on and the companion integration in either order. Apart from its version number, the integration hasn't changed.

## 0.47.1

- **The first settings save after upgrading no longer copies the retired agent token into the settings rollback copy (#843).** A pre-0.47 pair still holding `agent_api_token` or `agent_exposure` used to be hard-linked into `ha_spark_config.json.prev` and `ha_spark_secrets.json.prev` unchanged. The rollback copies are now written without those keys, keeping every other setting, secret and the previous revision, so crash recovery from them still works.
- **The API's state and plan report `authority_unknown` when the ownership handover record can't be verified (#844).** On an integration-owned site with a fresh heartbeat, a retirement marker that is missing, unreadable or doesn't match the add-on's store no longer lets `/agent/state`, `/agent/plan` and the matching MCP reads report the integration's operating mode; the mode page, health and CLI views are unchanged.

## 0.47.0

- **Give each API client its own read token (#636).** Use `ha-spark api-client create NAME` to show a token once, `list` to see when each client last authenticated, and `revoke NAME` to remove one client's access without affecting the others. The old shared token is ignored and its token file is removed on upgrade.
- **The published API is read-only and requires a per-client token (#637).** Port 8098 serves six read operations over REST and MCP, with failed authentication backed off and denials audited without credentials. The port answers exact paths only, without redirects, so MCP clients use `/mcp/`. The agent routes and MCP are no longer served on ingress or the standalone listener.
- **The add-on docs explain how to reach the read-only API over Tailscale (#641).** They show how to create and revoke per-client tokens, warn that the mapped port remains plain HTTP on the LAN, and distinguish unverified clients from unsupported ones (#280, #281).
- **API reads serve the daemon’s last plan snapshot (#838).** The plan, state and base-load forecast report when that snapshot was generated, or say they are unavailable before the first plan. Reading the API no longer recomputes a plan or writes planning evidence, and state reports the confirmed authority owner’s operating mode.
- **Upgrading:** the shared agent token, its token file and the `agent_exposure` setting are retired, and the add-on's ingress and standalone listeners no longer serve `/agent/*` or `/mcp`. Create an API client for each program that reads ha-spark, and reach port 8098 over Tailscale as DOCS.md describes.

## 0.46.5

- **The published API port no longer serves its schema without the token (#830).** With the agent surface published on port 8098, `GET /openapi.json` answered without the bearer token and showed the route list and the current exposure tier (no plan or household data). It now needs the token like every other route on that port, and a test checks that every route there refuses a request without it.

## 0.46.4

- **A wrong-shaped Octopus dispatch reply counts as a failed read (#827).** If Octopus returns valid JSON in an unexpected shape, ha-spark now treats planned dispatches as unreadable and plans with untrusted dispatches, as it does for any other failed read. Before, some shapes raised an error during the planning tick, and others were read as "no dispatches".

## 0.46.3

- **Integration diagnostics flag an unreadable supply guard store (#557).** If the guard's saved state is present but invalid at start, the guard still starts fresh and dormant, and the diagnostics download now shows `store_unreadable: true` instead of saying nothing. One-off `ha-spark` commands also size charge currents from the accepted topology record, as the daemon already does.
- **Internal cleanups (#556, #598, #739).** Refactors and test gaps with no behaviour change: the native charge-write path, Octopus readers sharing one HTTP client per run, and planner tidy-ups.

## 0.46.2

- **Slow native applies no longer log a false failure (#732).** The add-on reports the result as pending after ten seconds. On its next apply attempt it logs the integration’s outcome as late, or reports the result lost if it is no longer retained. It does not resend the timed-out command.
- **`ha-spark plan` explains why native SoC is unavailable in a CLI preview (#738).** On integration-owned sites, the preview says that native SoC is only available inside the daemon instead of showing an untrusted 0% and logging an integrity warning. The daemon's plan is unchanged.
- **MCP statistics reject `at="null"` (#748).** API clients get the same invalid-date error as the CLI and HTTP API instead of today's statistics. Omitting `at` still uses today on the household clock.
- **Native Solis lifetime energy totals reject implausible spikes (#814).** A single implausibly high reading shows as unavailable without blocking subsequent genuine readings until reload.
- **Axle event acceptances and stops are saved before acknowledgement (#816).** On integration-owned sites, the add-on saves the acceptances and stop reasons the integration reports before acknowledging them, so a restart before the next recording tick no longer loses them. If the save fails or the database is busy, notices still go through without waiting and the recorder retries on its next tick.
- **Octopus rate reads reject unexpected page links (#822).** Pagination refuses links that change the requested period or repeat a page, and stops at a 500-page limit.

## 0.46.1

- **The V2L tick uses the integration’s power sensor on integration-owned sites (#764).** It reads the sensor from the topology when exactly one V2L charger is present and has a power sensor. Otherwise it skips the tick without falling back to the add-on setting. Add-on-owned sites still use the add-on setting. If you set the V2L power sensor only in the add-on's settings, set it on the V2L charger in the integration's topology too.
- **Unreadable data stores report a store failure (#817).** A data store the add-on cannot read no longer looks like empty history.
- **Octopus reads respect the requested period (#818).** Consumption pagination rejects changed period bounds, and consumption and rate reads drop out-of-window data.
- **Time zone fallback no longer repeats the configured value in logs (#819).** If the configured time zone is unavailable, ha-spark still falls back to UTC and warns only once per process without logging the configured value.
- **Axle history ignores leftover legacy export records after cutover (#820).** The recorder rechecks the add-on’s retirement marker before reading or recording a legacy acceptance.

## 0.46.0

- **Late Axle acceptances no longer borrow a newer plan’s commitment (#745).** Event history shows committed energy as unknown when acceptance evidence arrives late, while still capturing the configured rate. Recent trusted supplier reads, once stored, survive add-on restarts, so they can still show that a late-reported event was cancelled.
- **Octopus meter pulls retry missing half-hours (#746).** If Octopus publishes only part of a day, the pull retries from household midnight on the newest incomplete day in the last seven days, even if that day's final reading is already stored. After a longer gap it still catches up from the newest stored reading. This lets reconciliation pick up late readings without retrying older holes indefinitely.
- **Hourly statistics follow the household clock through half-hour changes (#761).** In zones such as Australia/Lord_Howe, the short hour now counts just its own half-hour of energy, costs and coverage. The repeated part of an hour is shown separately with its own UTC offset, and hourly coverage in 45-minute-offset zones such as Pacific/Chatham adds up to the day.

## 0.45.2

- **Native Solis lifetime energy totals no longer show false resets (#792).** Zero or backwards readings now show as unavailable instead of making Home Assistant count the inverter’s lifetime energy as new usage after a reconnect. Daily, monthly and yearly totals still reset normally.

## 0.45.1

- **Debug logs no longer show database values (#743).** With `log_level: debug`, the SQLite library logged every statement with the values it read and wrote. Its logger now stays at INFO, like the other noisy libraries, so stored values never reach the add-on log.
- **Happy Hour read failures say which step failed (#807).** The warning and the **Happy Hour** health row now name the failed step, for example `auth rejected`, `query HTTP 503`, `transport error`, `reply not JSON`, `GraphQL errors (2)`, `reply shape` or `schema drift`. They still never show a token, key, account number or Octopus's reply.

## 0.45.0

- **Booked Happy Hours fill the battery to 100% and keep it full (#809).** A booked Weekend Happy Hour now charges past the target cap to 100%, and when the battery is already full it still arms the hour's charge window so the battery stops discharging and the house runs on free grid import. Once the hour's allowance is used up, the next plan stops holding. The battery can finish a Happy Hour above the target cap, so the next overnight charge shrinks and sunny afternoons have less room for solar. Native Solis sites only; see ADR-0017.

## 0.44.3

- **Booked Weekend Happy Hours get their start baseline (#809).** Plans ran just after each half-hour, so an on-the-hour Happy Hour never had a meter reading in the 10 minutes before it started and bought nothing. The daemon now reads the import meter every minute in the 10 minutes before a known booking, without polling Octopus, and a report from up to an hour before the start can serve as the baseline. Once the hour starts, the latest report must still be at most 10 minutes old.
- **A dedicated Happy Hour meter (#809).** Set `happy_hour_import_entity` to count Happy Hour import with a different cumulative meter, ideally a fine-resolution one that reports regularly even when unchanged. Blank keeps using `derive_grid_import_entity`, and base-load tracking is unchanged. Health shows each booking's baseline, remaining allowance or failure reason, and the plan log says why a booked hour bought nothing.

## 0.44.2

- **Weekend Happy Hours are read again, for real this time.** 0.44.1 fixed where the token comes from, but Octopus's backend endpoint also accepts the token only without the `JWT` prefix, so reads still failed. ha-spark now sends it the way the Octopus integration does.

## 0.44.1

- **Weekend Happy Hours are read again.** Octopus's backend endpoint stopped offering the token exchange, so every Happy Hour read failed and no booked Happy Hour was planned. ha-spark now gets its Octopus token from the public API, as the other Octopus reads do, and sends only the booking query to the backend endpoint.

## 0.44.0

- **Unavailable protection evidence raises a repair (#801).** On integration-owned sites, Home Assistant names the configured EV or dispatch evidence source and its entity when it stays unavailable or stale for 15 minutes, even when no hold exists. The repair clears when the source reports fresh evidence again or is removed from the integration options.
- **Manual-refresh Octopus dispatches now update automatically (#802).** On integration-owned sites, ha-spark requests updated dispatches every five minutes while fresh evidence shows the car is plugged in or charging. It also refreshes after a change in charger status or plug state, with at least one minute between requests.
- **Smart-charge purchases use the integration’s evidence options (#803).** On integration-owned sites, the add-on now checks the same EV and dispatch entities as the integration to verify that the car is drawing before buying battery charge. With dispatch handover enabled, `ha-spark health` warns if no fresh draw source is available. Both components move to API version 7; update them together.
- **Dispatch holds can use the add-on’s Octopus schedule (#804).** If the Octopus entity hasn’t caught up, the integration can start or extend a hold when its own fresh evidence shows the EV is plugged in or drawing power. A corroborated dispatch also supports an opted-in hold handover; losing the add-on’s schedule does not release the hold early.

## 0.43.2

- **Short smart-charge dispatches now charge the battery (#795).** With dispatch purchase handover on, a purchase needs the car drawing, but the half-hour plan ran before the charger started, so a 30-minute dispatch was never bought and longer ones lost their first half-hour. During a held dispatch the add-on now checks the charger each minute and re-plans once in that half-hour when the car starts drawing.

## 0.43.1

- **V2L needed notices and faster charging on short nights (#776).** When the battery is forecast to come up more than 1 kWh short, ha-spark notifies you (through `notify_service`) in the three hours before the overnight charge and again in the two hours after it, with the estimated shortfall and when to plug in. On those nights a native site charges at up to the bank's limit, delivering what is still needed within half an hour rather than spreading it over the window. The planner no longer plans on energy from the car: `v2l_budget_kwh` and `v2l_preferred_rate_kw` are retired (a saved value is ignored with a warning), and the Axle top-up request is no longer capped by a budget. Session tallies and the unplug and recharge reminders stay.

## 0.43.0

- Dispatch purchase handover: a new integration option, off by default. With it
  on, a native Solis dispatch hold turns the power switch back on for a daytime
  charge window bought during a started dispatch with the car drawing, so the
  battery charges instead of feeding the car. The window is armed and read back
  before the switch goes on. The hold takes the switch back two minutes before
  the window ends, once trusted SoC is within 2 % of the window's target, at
  once if SoC is untrusted, and when the site leaves Optimise or the dispatch
  ends. A failed take-back is retried every 30 seconds and raises the repair
  **Protection hold not taken back**. Each half-hour is handed over on its own,
  so a long dispatch turns the switch off briefly around each half-hour. The
  add-on and integration move to API version 6: update both together; with an
  older peer the dispatch hold keeps refusing the purchase (#769).

## 0.42.4

- Native Solis: the inverter can report a false 100 % battery SoC in the first
  frames after its connection comes back. For the first three battery frames on
  every new connection (about 30 s, start and reload included) the Battery SoC
  and Battery bank SoC sensors are unavailable and SoC trust takes no reading,
  so the false value never reaches history or the planner (#765).

## 0.42.3

- Manual SoC-trust override: it now covers only the inverters you edit, so a
  peer on the same connection is never raised back to an old plan current while
  its SoC is untrusted. After a supply-guard cut, the guard restores your charge
  current up to the value you set. The manual-session sensor shows
  `override_soc_trust` (#766).

## 0.42.2

- The energy ledger no longer loses a half-hour's live meter reading when the recorder fill reached that slot first: the live value replaces the fill, the slot takes the rates captured at that boundary so it can be priced again, and the next slot is measured normally (#757).
- The energy ledger no longer double counts a meter gap that the recorder fill partly covered before the gap closed: only the energy the fill did not account for is spread over the remaining slots, and a gap smaller than the fill is rejected (#758).
- The V2L energy and net-saving sensors and V2L notifications now work on integration-owned sites (#763).
- Fixed: on 0.42.1 the add-on refused every integration heartbeat while a
  manual-control session was open, so the integration showed the add-on as
  disconnected, no plan reached the inverter and resuming waited until the
  session ended. Update the add-on and the integration together (#768).
- For the V2L sensors, set the add-on setting `v2l_power_entity` to your V2L power sensor;
  without it they stay unavailable.

## 0.42.1

- Manual control can now override SoC trust: start it with Keep protection off
  and Override SoC trust on, and your own charge current and charge window
  edits go through while battery SoC is untrusted. Limits, the supply guard and
  read-back still apply; the planner and fallback still need trusted SoC (#766).

## 0.42.0

- **Implausible energy intervals are rejected (#750).** Every energy-ledger
  write — boundary readings, the daily statistics fill and the hourly backfill
  — rejects an interval whose energy exceeds the site's import/export limit
  (plus 25%, or a fixed 30 kW with no limit set) times the interval's length.
  A rejected interval is stored as a gap marked `rejected`, so a counter
  reset's recovery spike no longer distorts daily or weekly statistics, and a
  later fill can still recover the gap. Normal intervals are untouched.

- **Daily energy-ledger sweep (#751).** Once a day ha-spark re-checks the last
  seven stored days against the plausibility rule. Any stored interval a
  counter reset's recovery spike slipped into — including history written
  before the rule existed — becomes a gap marked `rejected`, so the daily
  statistics fill retries it and daily or weekly statistics stop reporting the
  spike. Intervals that pass are never touched, and the sweep is idempotent.

- **Statistics data repair (#752).** Settings → Statistics data adds an
  owner-only "Repair data" button, and `ha-spark repair-stats` runs the same
  job from the CLI. One run at a time (a second request is refused while one
  runs), it re-checks all stored ledger history against the plausibility
  rule, clears values that fail it as rejected gaps, and re-fills gaps from
  Home Assistant statistics — five-minute where retained, hourly otherwise —
  without touching values that pass or any captured rate. Each run reports
  "checked X days, fixed Y slots, Z still gaps", and the section shows the
  last run's time and result. The job writes only the stored statistics,
  never hardware.

- **Daily usage bars and a Day-view resolution toggle (#753).** Week, Month
  and Year statistics show one bar per day — house load with import, export,
  solar and the day's cost alongside — and the Year view switches from
  monthly to daily bars. A day with any unmeasured completed half-hour is
  marked partial, today's bar shows usage so far, and the coverage line counts
  rejected intervals in any component; a partly priced day shows its cost as a
  subtotal with its pricing coverage. The Day view gains an hourly/half-hourly
  toggle, hourly by default and remembered per device. All time keeps its
  monthly buckets.

- **Costs for fixed tariffs with the daily load model (#754).** The energy
  ledger captures peak, off-peak and export rates as slots close, so daily
  statistics can show costs and battery savings. Previously recorded slots
  are not repriced.

## 0.41.0

- **Daily energy statistics (#608).** The add-on keeps a half-hourly energy
  ledger of measured flows, derived loads, and the tariff rates and free
  session evidence captured at slot close. Run `ha-spark stats --range day`
  to see a household day's flows, totals and coverage. Missing readings are
  shown as gaps, never filled from a forecast, and missing rates stay unpriced.
- **Battery savings in `ha-spark stats --range day` (#609).** See actual cost,
  no-battery cost and battery savings from measured flows and captured rates,
  with slot inputs, formulas and separate cost coverage. Trusted Octopus Free
  Electricity and Happy Hour credits apply to both costs, even when a hold or
  Axle event prevented the plan from using the session. Missing measurements
  or rates leave a slot unpriced. Standing charges are excluded; the savings
  credit the battery and ha-spark together.
- **Energy ledger gaps can be reconciled (#610).** A counter delta across
  missed boundaries is spread across those half-hours and left unpriced.
  After the household day closes, complete five-minute Home Assistant
  statistics can fill gaps or replace those estimates without changing
  boundary measurements or captured rates. `ha-spark stats` counts filled,
  distributed and missing grid-import slots.
- **Energy history before installation (#611).** ha-spark backfills up to 400
  days from Home Assistant's hourly statistics without replacing existing
  ledger rows. `stats` marks those half-hours as lower resolution. Usable
  measurements count toward energy coverage, but the slots remain unpriced.
- **Statistics over household calendar ranges (#612).** `ha-spark stats`
  shows half-hourly, daily or monthly figures for a day, week, month, year or
  all recorded history. The ingress history endpoint uses the same ledger
  totals for energy flows, costs and battery savings, with separate energy
  and cost coverage. Clock-change days keep all 46 or 50 half-hours, and the
  plan view keeps its existing solar series.
- **Axle event history and estimated earnings (#613).** ha-spark keeps accepted
  export events and their rates on both add-on-owned and integration-owned
  sites. `ha-spark stats` reports estimated daily Axle earnings and the event
  delivery rate, and `/api/history` costs include the same credit. Earnings
  credit actual cost and battery savings without changing the no-battery cost.
  A cancelled event earns no credit; a gap in the ledger anywhere in an event's
  window leaves the event without an estimate and its slots unpriced. A day
  with an estimated event shows its earnings even at £0; a day without events
  shows none. These estimates are not Axle settlement figures.
- **Evening-plan solar accuracy (#614).** `ha-spark stats --range day` compares
  measured solar with the forecast used by the last plan before the configured
  overnight cheap window. It shows per-slot forecasts and errors, mean absolute
  error, bias and coverage. Missing readings and forecasts stay gaps. The
  evening-plan forecast is kept permanently; the plan view's solar line is
  unchanged.
- **Load forecast accuracy in `stats` (#615).** `ha-spark stats --range day`
  now reports the active load model's daily error beside the `median`
  baseline and a per-slot shape error, scored against the energy ledger's
  derived base load rather than battery-polluted consumption. Readiness
  scores the same forecasts against HA's recorder statistics instead, so its
  MAE can differ slightly.
- **`forecast-eval` retired (#615).** The command now prints a pointer to
  `ha-spark stats --range day` and does nothing else. `load_model: auto`
  still selects through the same evaluator.
- **Octopus meter history reconciles grid import (#616).** ha-spark pulls
  published half-hour readings in the background with the configured Octopus
  credentials. `ha-spark health` shows the stored range and last pull, and
  `ha-spark stats` compares ledger import with billed import only for days
  covered by both. Meter history never fills ledger gaps. `import-csv` rejects
  the whole import if any row is invalid.
- **Agent `get_statistics` tool (#617).** A read-only `get_statistics(range, at)`
  tool returns the same measured energy, cost, battery savings, Axle earnings
  and coverage as `stats` and `/api/history`, gated at the `read` level for
  both the `/agent/statistics` route and the MCP server.
- **Statistics in the add-on app (#619).** See measured energy, costs and
  Battery savings in Day, Week, Month, Year and All time views on the household
  clock. Coverage and gap markers show what's missing or unpriced. Open a
  half-hour to see its captured rates, any Free Electricity or Happy Hour
  credit, and the inputs behind its costs. The screen also shows estimated Axle
  earnings and delivery rate, forecast accuracy, and billed-meter reconciliation.
- **`backtest` retired (#620).** The command now prints a pointer to
  `ha-spark stats --range day` and does nothing else. `import-csv` and
  `pull-consumption` are documented as meter-history commands for
  reconciliation in `stats`.
- **Statistics documentation (#620).** `ha_spark_addon/DOCS.md` describes the
  `stats` command, the Statistics ingress screen, the energy ledger, coverage,
  battery savings, Axle earnings and meter history end to end. README no longer
  mentions `backtest` or `forecast-eval`.
- **One coverage rule (#620).** `stats` and `get_statistics` now count a
  period that contains the current time only up to now, whichever date in it
  is asked for, as the Statistics screen and `/api/history` already did, so
  all four give the same coverage. Past periods are unchanged.

## 0.40.0

- **Daytime purchases now reach native Solis (#687).** On an integration-owned
  native Solis site in Optimise, a daytime purchase sends a dated charge device
  intent using API version 5. An older integration gets no daytime window and
  the plan names that refusal. The integration writes and reads back the
  charge half of Slot 2, leaving Slot 1
  and Slot 2's discharge half untouched. The shared charge current follows the
  next charge window; later-day windows wait until they cannot fire early.
  Protect, fallback, manual control, Observe, untrusted SoC or inverter clock,
  and an active hold never arm one (`hold_active` names the hold refusal).
  Add-on-owned, AlphaESS and legacy Solis sites get no window and the plan
  names the refusal. At the window's end, when no purchase remains or when the
  site leaves Optimise, the integration clears it with five further zero
  reads. A failed clear retries every 30 seconds and raises **Daytime charge
  window not cleared**, warning that the inverter may charge daily at that
  time until cleared. The record survives restarts and Re-probes, so cleanup
  still runs without the add-on. The plan shows purchases and refusals with
  their reasons, without a purchase saving figure. Power-ups (#684), shrinking
  the purchase before a session (#685) and live trimming of the Happy Hour
  session allowance (#686) are not included.
- **One shared Octopus sign-in token (#688).** Every Octopus GraphQL read (planned dispatches, agreement rates) now shares one short-lived token, held in memory only, instead of requesting a new one each time. It is renewed shortly before it expires and once if Octopus rejects it.
- **Weekend Happy Hour bookings are read (#689).** ha-spark reads your booked
  Octopus Weekend Happy Hours from the Octopus backend endpoint (ADR-0004),
  read-only, with the Octopus API key and account number you already set.
  `ha-spark health` gains a **Happy Hour** row: disabled, not configured, read
  failed, no booking, or booked with its times.
  New settings: `octopus_backend_api_url` (blank turns the
  source off) and `happy_hour_enabled` (default on).
- **Free Electricity Sessions are read (#690).** ha-spark now reads the Octopus Free Electricity Sessions listed for your account from the public Octopus API, read-only, and counts them only when the account is enrolled in the campaign. `ha-spark health` gains a Free Electricity line: disabled, not configured, read failed, not enrolled, no session, or the session times. The new setting `free_electricity_enabled` (default on) switches the source off.
- **Daytime charging in a Free Electricity session (#691).** The planner can now plan a daytime charge during an Octopus Free Electricity session: the battery fills towards its target cap within the device, bank and site limits and the major-load reserve, house load in the session is still costed at the normal rate, and the next overnight charge shrinks by what the session provides. The plan lists each daytime purchase with its reason.
- **Octopus sessions now reach the plan (#692).** Each enabled session source
  is polled at most every 30 minutes, concurrently, and cached in memory, so a
  plan never calls Octopus on every tick and one slow source cannot add its
  timeout after the other's. A reading 2 hours old counts as no session, a
  session already under way keeps its last good reading until it ends only when
  that reading still covered its start, and a session whose evidence expired
  before it started never comes back merely because time passed. A failed poll
  never clears a reading still inside its 2 hours; a successful read with
  nothing booked clears the old bookings. Trusted sessions, and whether each
  source's evidence is trusted, are carried into the plan's inputs; one-off CLI
  plan commands read once and follow the same rules, while every plan surface
  in the daemon shares the same half-hourly cache.
- **Happy Hour charging (#693).** The planner can plan a daytime charge during a booked Octopus Happy Hour, sized inside what Octopus credits: at most 16 kWh per booked hour, less a 10% margin and the forecast house load for that hour. Each hour has its own allowance, never pooled with the next, and the reason line names the limit that bound the size (the headroom to the target cap, the Happy Hour allowance or the charge rate). Free Electricity wins a slot both offers cover.
- **Happy Hour allowance is counted from your meter (#694).** Each booked
  Happy Hour's remaining allowance now reflects the grid import actually
  delivered since that hour began. The start reading and latest reading are
  kept per booking in the add-on's data store, so a restart mid-hour does not
  reset the count, and adjacent hours are counted separately. If the cumulative
  import entity is unset, unreadable, stale, goes backwards or jumps by more
  than the site's supply limit allows, the booking falls back to the ordinary
  tariff instead of assuming free energy, and `health` names the reason. A
  reset or implausible jump keeps that hour on the ordinary tariff even after a
  later reading catches up, a changed meter source never reuses the old count,
  and an hour without a reading that covers its start is not granted an
  allowance; a fresh reading taken shortly before the hour starts counts as
  its start reading. Once the allowance is used up, the rest of that hour is costed at
  the ordinary tariff. Free Electricity is unaffected because it has no cap or
  counter.
- **One import-price winner per slot, with the loser named (#695).** When a
  hold, an Axle export event, a negative explicit price, Free Electricity and a
  Happy Hour overlap, the plan now uses the highest-precedence offer only:
  holds first, then Axle export events, then negative explicit prices, then Free
  Electricity, then Happy Hour (the Power-up place stays reserved for #684).
  A held or Axle-event slot carries no session overlay, so a session only buys
  in its slots outside the event or hold. A negative price beats a free session
  in the same slot and spends none of the Happy Hour allowance. Each purchase
  reason names its winning overlay and any offer set aside, and held session
  candidates are retained for the later refusal display.
- **Cheap daytime charging on a dynamic tariff (#696).** When a
  half-hour has an explicit live price below the overnight price, the planner
  now buys cheap daytime energy towards the target cap and shrinks the next
  overnight charge by what it bought. A negative price is bought and costed at
  that price. Only a real per-slot price can justify a purchase; a fallback,
  partial or projected price is ignored.
- **Daytime purchases from a started dispatch, with the hold refusal (#697).** A
  dispatch half-hour already under way with the car drawing now plans a
  daytime purchase at the off-peak rate and shrinks the next overnight charge,
  clipped to that half-hour's remaining time. A live or adjusted dispatch flag
  alone still only holds. On a coarse-hold inverter such as Solis the purchase
  is kept in the plan as a refused diagnostic that names the dispatch hold: it
  adds no energy, cost or SoC benefit, sends no dated charge window and does not
  shrink the overnight purchase. The held part of a Happy Hour, Free
  Electricity session or explicit cheap or negative dynamic slot inside an EV or
  dispatch hold is refused the same way, even when another part of the same
  session buys outside the hold, and a refused Happy Hour is sized with the same allowance,
  margin, house forecast and charge limits as an admitted one. A driver without
  coarse holds can admit the dispatch purchase. Planned or forecast dispatches
  and untrusted draw evidence never buy.
- **Daytime purchases in the plan views (#698).** The plan summary shows a daytime purchase as the current or next charge with the planner's own reason, the CLI plan report lists every daytime purchase, the ingress timeline marks purchase lines as simulated in Observe, and the offline assistant answers "why is the battery charging?" from the purchase reasons.
- **After updating:** update the add-on and the companion integration together. Either order works, but daytime windows need both at 0.40.0 (API version 5); until then the plan names the refusal and no window is written.

## 0.33.1

- **SoC check and V2L charging (#735).** V2L charging no longer makes the SoC integrity check fail and start fallback. Before, a V2L charger topping up the battery while the inverter discharged kept SoC level, the check reported "SoC disagrees with battery energy flow", and fallback cancelled export events. The check now counts fresh V2L input at face value. On integration-owned sites, set the new optional **V2L power sensor** on the V2L charger in Options → Site topology and limits; on add-on-owned sites it uses `v2l_power_entity` and `battery_power_discharge_sign`. Without a fresh V2L reading the check is as strict as before.
- **After updating:** on integration-owned sites with a V2L charger, set its **V2L power sensor** in Options → Site topology and limits. Update the add-on and the integration together: an older add-on refuses a topology with this field.

## 0.33.0

- **Export during events (#721–#724).** On native sites, the integration can now supervise every export flexibility event itself, so a paid export event no longer needs **Arm supervised export** each time. Enter each inverter's export rating in **Options → Flexibility events**, then an administrator turns it on with the new `ha_spark.set_export_during_events` service. It's off by default. Each automatic supervision passes the same checks as a manual one: Optimise only, never in Observe, Protect, manual control or fallback. The tripwire and stop latch are unchanged, and a manual supervision is never replaced. A refused event is retried until it ends and sends one notice per reason. A change to a rated inverter's identity or gateway claim switches it off. `ha-spark health` and the integration diagnostics show the switch state and ratings.

## 0.32.7

- Native protection evidence can now use an optional liveness entity per group (EV: status, plug and power; dispatch: live dispatch and adjusted rate). A change-only source whose own report is stale but no older than 12 hours counts as fresh while its group's liveness entity reported within that source's maximum age. A sibling never clears an EV hold. Diagnostics and the snapshot show `via_sibling`, and on integration-owned sites `ha-spark health` Evidence rows now show the integration's own maximum ages and sibling result (#679).

## 0.32.6

- **Settings writer version (#664).** Every settings save now records the validated running version, so downgrade repair reasons can name the release that wrote unknown fields. Releases 0.32.0 or later accept this metadata; downgrading below 0.32.0 after any save now triggers configuration repair ("Invalid configuration envelope").
- Native Solis link drops are no longer silent: each drop logs one warning with its reason (timeout, disconnected or bad response), the operation and register being read and how long the link was up, and each reconnect logs its downtime, capped at 10 lines per gateway per hour and keyed by an opaque gateway id. Integration diagnostics now show drops in the last 24 hours and the last drop's reason and time (#708).

## 0.32.5

- **Native fallback schedule form (#712).** The form now shows a charge current box (A) for every native inverter. Before, the current field never appeared, so every save failed with "expected float". Leaving every field empty now reaches the clear rule. A wrong time format says "Use HH:MM, for example 23:30", and a missing current is reported against that inverter.

## 0.32.4

- **Native Solis battery power sign (#707).** Battery power now reads correctly on firmware that reports it as a signed value. Before, it showed about 4.29 GW while charging and made the SoC check reject SoC. The inverter `power_sign` now applies only to grid-port power, so `negative_import` can be set where Grid-port power reads import negative without flipping battery-direction evidence.
- **After updating:** on firmware whose Grid-port power reads import negative, set the native inverter's `power_sign` to `negative_import` in Options → Site topology and limits, then check a cheap-window charge (runbook step 3).

## 0.32.3

- **Live Octopus Intelligent rates (#532).** When standard rate slots are unavailable, read current day/night prices from the account agreement while keeping the configured cheap window and planned dispatches. Health now warns when neither live rate source is usable and plans fall back to configured rates.
- **Health on all-native sites (#678).** Once every inverter is native,
  `ha-spark health` no longer shows a failing `Solis transport (main_inverter)`
  overlay row next to the native inverter's row.

## 0.32.2

- **Native inverter entities on Home Assistant 2026.11 (#675).** HA 2026.11
  changed how device information is stored, and every native Solis inverter
  sensor and control failed to register, leaving no "Solis inverter" device.
  They now register on both 2026.10 and 2026.11. Supply-guard, SoC and
  battery-direction checks read the inverter directly and were not affected.

## 0.32.1

- **Safety: a reload can no longer corrupt integration authority (#672).** On
  integration-owned sites, reloading the companion integration (every add-on
  restart or update, every options save, Solcast reconfigure) could let a
  30-second tick from the old session finish after the reload and save its own
  out-of-date authority record. That could put the site into fallback charging
  nobody asked for, or undo an owner's change such as a request for Observe.
  Unloading now cancels the session's ticks first, lets an export stop that
  was already decided save its stop latch, and then closes the session's
  authority and ownership stores, which then save nothing and leave the repair
  issue alone. Every authority save also checks that the stored record is
  still exactly the one this session last read or wrote, and otherwise fails
  closed as unknown. The interim advice to avoid reloads in Protect or
  Optimise no longer applies.

## 0.32.0

- **Re-pairing after re-adding the integration (#645, #646, #601).** Removing
  and re-adding the companion integration gives it a new site id. The add-on
  now refuses the new entry's snapshots as `site_not_paired`, naming the fix,
  and `ha-spark health` shows the paired and the last refused site id. Run
  `ha-spark pair --replace --from <old id> --to <new id>` and type the new id
  again to confirm. The daemon replaces the pairing only in Observe (or with
  unknown authority) and with no pending ownership handshake or transition.
  The new entry's topology revisions start again from 1, the last accepted
  topology and limits stay in force until then, and snapshots from the old
  entry are refused. The authority owner and operating mode are unchanged.

- **Integration Modbus-hub fence (#647).** The integration now checks Home
  Assistant's own `modbus` integration for a YAML hub or HA-managed connection
  on the native gateway's claimed host and port. While one exists, or while
  `modbus` is loaded but its connections can't be read, every native write
  (charge, owner entity edits, holds, clock sync, fallback, supply guard and
  export) is refused with the new reason `modbus_hub_conflict` and a repair
  names the conflict; reads continue and the repair clears once the hub is
  gone. Health reports it as `gateway_not_owned`. Third-party Modbus
  integrations are not detected, so the runbook step to disconnect them stays
  mandatory.

- **Native hardening (#648).** An owner edit to a native charge, discharge or
  power control during a pending authority transition is now refused as
  `transition_in_progress` instead of `not_available`; a controller that is not
  ready yet is still `not_available`. Clock-drift repairs for inverters no
  longer in the accepted topology are removed on setup and after a topology
  change. The add-on supply guard's read-failure log no longer includes the
  error text; it still skips that pass as before.

- Native holds now require an explicit maximum age for every entity evidence source. Invalid stored evidence remains unknown and raises a repair asking the owner to re-save protection evidence options; it cannot start or clear a hold.
- Native hold reconciliation and removal release now check evidence freshness against the time after waiting for the control lock, so a long wait cannot make stale reports look fresh.

- **Integration supply guard in Observe (#650, #560).** On an integration-owned
  site in Observe the guard now shows the limit it would apply, marked
  `simulated` on its entities and in diagnostics, clears it when the import
  drops, and never latches or saves a cut; leaving Observe starts it clean.
  The add-on's plan status doesn't report a simulated limit as charging
  limited by the supply guard. Its warn reasons are now distinct:
  `authority_unavailable` only for a missing or stale authority mirror,
  `mode_observe` in Observe or a pending transition to Observe, and
  `writes_not_permitted` for any other state that permits no writes, such as
  a failed save. Protect and Optimise are unchanged.

- The companion integration has a new **Notify target** option: a bare notify service name, checked when you save it. Native hold, degraded-evidence, refused-release and fallback notices go to it once each, with one repeat after 30 minutes while the problem persists. With no target set, or when a send fails or times out, the notice falls back to the persistent notification as before. Delivery never delays or changes a protection or fallback decision.

- **Native SoC for integration-owned sites (#653, #495).** Once the
  integration owns the site, the add-on never reads the configured SoC entity
  or checks the legacy Solis write entities for entry preconditions: the
  integration checks entry itself when you request a mode. Without a live
  integration snapshot the mode page shows SoC as unavailable and mode
  requests are refused as `authority_unknown`, never handled by the add-on's
  retired authority store. `ha-spark health` adds a **Native SoC** row (the
  snapshot's SoC, trust and age) and stops warning about the SoC, battery
  voltage, charge current and power switch entities on those sites. Add-on-owned
  sites are unchanged.

- **Native export: a write that doesn't read back is held, not aborted (#654,
  #406 native path).** On an integration-owned site, an export window or
  discharge-current write that doesn't read back before the event starts now
  sends one **Axle export held: write not verified** notice for that event,
  with its safe result, and ha-spark retries every pass. **Axle export
  aborted** is sent only when the event starts without a verified arm or a
  cleanup fails; terminal refusals (invalid export, export bound, hold
  overlap, SoC, a trip) still abort immediately. Notices still go out once per
  event and step, across restarts. Once a held event is aborted it never arms
  again: later passes, a new supervision and restarts refuse it as
  `export_aborted`. Every other export gate is unchanged.
  Install the add-on and the integration together: an older add-on refuses a
  snapshot that carries the new transition.

- **Native previous-period energy sensors have no state class (#655).** The
  native inverter's yesterday, last-month and last-year energy sensors no
  longer claim `total_increasing`, so Home Assistant keeps no long-term
  statistics for them. They stay disabled by default, and the lifetime totals
  are unchanged. If you enabled one before, clear its "no longer has a state
  class" repair in **Developer tools → Statistics**.
- **Site device lookup scoped to the config entry (#559, #634).** The
  integration no longer calls Home Assistant's deprecated
  `device_registry.async_get_device`, which logged a deprecation warning when
  Solcast was configured and stops working in Home Assistant 2027.8. The
  Solcast device now links only to this entry's own site device.

- **Heating-only heat pumps can be entered (#558).** A heat pump's cooling
  demand may now be 0 ("0 if it doesn't cool"). Heating stays required and
  above 0, both fields stay required with no default, and the load still
  counts at the larger of the two.
- **A refused remove no longer traps the topology editor (#551).** Removing a
  connection or bank that is still in use, or the last required item, shows
  why on a confirm form; submitting it returns to that list's menu with your
  unsaved changes kept.

- **Carry over a lowered discharge ceiling (#657, #561).** `ha-spark health`
  warns when a native inverter's effective DC discharge limit, converted using
  its bank's nominal voltage, exceeds `battery_discharge_ceiling_kw`, whether
  set or the default. The read-only warning uses the durable accepted topology
  and never blocks control. The topology guide explains how to carry
  the lower ceiling over as a DC current limit, rounded down.
- **Discharge ceiling default rises to 3.68 kW (#657).** The default
  `battery_discharge_ceiling_kw` is now the G98 limit (16 A at 230 V) instead
  of 3.2 kW, on every site type. Installs that never set it get the higher
  ceiling on upgrade; if you chose 3.2 kW deliberately, set it again in
  Settings. G99-approved sites can set a higher value.

- **Same-day export events reserve up to the window opening (#658, #407).**
  When a paid export event ends before tonight's charge window and the window
  opens partway through a half-hour (say 23:45), the energy reserved after the
  event now also covers the house load in that half-hour before the window
  opens, with the same strict protection as the rest of the reservation (no
  solar or cheap-rate discount). Windows that open on the half-hour are
  unchanged.

- **Downgrade reason names the writing release (#660, #517).** The stored
  settings document may now carry an optional `written_by` release version.
  When a settings document holds unknown fields and records a different
  writer, the configuration repair reason names both versions, for example
  "Unknown configuration fields: 1 (written by ha-spark 0.33.0; this is
  0.32.0)". A malformed `written_by` is ignored. This release reads the key
  but never writes it, so downgrading from it still loads cleanly; a later
  release will start writing it.

- **Upgrade together.** Update the add-on and the integration to 0.32.0 at
  the same time: a 0.31 integration fails closed on a store holding the new
  `unverified` export row, and a 0.31 add-on refuses a snapshot carrying it.

## 0.31.0

- **Add-on and integration now speak contract `api_version` 4 (#564).** Both
  accept versions 1–4, so 0.30.x peers keep working, and the heartbeat body may
  now be up to 64 KiB. Snapshots are checked more strictly: one for another
  site, one sent more than five minutes off the clock or older than the last
  accepted one, or one whose authority epoch goes backwards is rejected and
  never refreshes the connection's freshness. Nothing changes on the
  hardware.

- **The daemon supply guard no longer cuts charging just because the topology
  record is unreadable (#555, #565).** While the accepted record can't be read,
  it uses `supply_max_current_a` as its limit and cuts to 0 A only while a fresh
  grid reading (in W, reported within the last 60 s) exceeds it; a missing,
  stale or future-dated reading, or an invalid legacy setting, writes nothing.
  The cut still follows the operating mode and is read back. **Known gap:** an
  accepted native connection limit lower than `supply_max_current_a` isn't
  enforced while the record is unreadable.

- **Battery banks gain a one-way charge efficiency (#566).** The new bank
  option defaults to 0.949 and must be above 0 and at most 1; it is separate
  from the round-trip `charge_efficiency`. Both supply guards now count the
  AC a charge draws as its DC current divided by this efficiency, so a
  clamped charge never draws more from the grid than the allowance. The term
  only ever lowers a charge current. The daemon guard uses the accepted
  native bank's value, or 0.949 otherwise.

- **`solis_control_hub` is empty by default (#567).** An existing install with
  a legacy Solis and no saved hub gets `solis_control` written explicitly on its
  first 0.31 start, so its control path is unchanged; importing a pre-0.31
  settings export without the hub does the same. Exports and `onboard --write`
  fragments now always include `solis_control_hub`.
- **`ha-spark health` reports the legacy Solis transport (#567).** One row per
  legacy Solis inverter: ok while the overlay hub's read-back sensors are
  readable, with a warning that HA 2027.10 removes YAML `modbus:` hubs; fails
  with "overlay hub missing" or, for an empty hub, "no control path" (the
  inverter clock check is then skipped).

- **The integration has its own durable authority store (#568).** It is kept
  per config entry with a separate initialisation marker, and every save is
  read back. A missing or corrupt store, a marker mismatch or a failed save
  makes authority unknown: nothing writes, a repair offers only Observe, and
  confirming it writes nothing. New read-only entities show the operating mode
  (including *activating*, *switching to Observe* and *authority unknown*),
  the manual session, fallback active with its causes, holds and the
  authority epoch. On an add-on-owned site the add-on's store stays the
  authority and these entities mirror it.

- **A site's authority owner can move to the integration (#569).** Each
  topology inverter now has a transport, `legacy` (the default) or `native`.
  A site with any legacy inverter stays add-on-owned; an all-native site
  switches to integration ownership through a durable handshake. Saving the
  switch is refused, with the unmet condition named, unless the add-on is in
  Observe with no holds, no transition and a known store. The integration then
  records the switch as pending, the add-on retires its own store, and the
  integration starts its store in Observe. Nothing writes while the switch is
  pending, a crash at any step resumes or stays safe, and the reverse switch
  runs the same steps back. Both peers must be 0.31 or later; an older peer
  never completes a switch.

- **Operating-mode transitions and temporary manual control on integration-owned
  sites (#570).** The integration now runs the Observe, Protect and Optimise
  transitions itself. *Activating* lasts until the first fresh plan verifies,
  leaving Optimise for Protect writes the fallback schedule as your starting
  schedule, and going to Observe makes a verified release. Manual control
  hands the controls to you for one hour, until tomorrow (07:00 on the
  household clock by default, set under **Manual control deadline**) or until
  you resume, and keeps protection on unless you say otherwise. Its expiry
  never replays an old plan. Reloading the integration keeps authority;
  disabling or removing it in Protect or Optimise first hands over to Observe,
  with a notification if that fails.
- **Three owner services leave automatic control (#570).** `ha_spark.set_observe`,
  `ha_spark.start_manual_control` and `ha_spark.resume_control` are for
  administrators only and can't enter Protect or Optimise. A refusal names its
  reason (not owner, authority unknown, transition in progress, no manual
  session, not in an active mode). Each accepted call is written to the
  logbook and the log with the user, the change and the new epoch.

- **Owner requests reach an integration-owned site (#571).** On such a site
  the integration fetches mode changes, manual control requests, clock syncs
  and re-probes from the add-on over its authenticated channel and posts the
  results back. The channel isn't reachable through ingress, caps every body
  and never logs payloads. A command runs at most once: a repeat returns the
  stored result, a stale or replayed one is refused with its sequence named,
  and a mode change waits for in-flight writes before it takes effect. In
  ingress and the CLI a request waits up to 10 s, then shows as pending and
  reports its outcome from the next snapshot; it is never resent
  automatically. The new data-free `ha_spark.commands_pending` service prompts
  a fetch.

- **The add-on writes no hardware on an integration-owned site (#572).** Once
  its store is retired, every direct write is refused and the daemon's supply
  guard, hold reconcile, SoC monitor, clock sync and V2L stay idle. Each plan
  is sent to the integration as per-inverter charge window and charge current
  intents, stamped with the plan's epoch, and the plan output shows each
  result: applied or unchanged, refused with its reason, deferred, or failed.
  A refusal for a stale epoch replans once under the new one. The planner
  takes a native bank's SoC from the integration only, and untrusted or
  missing SoC blocks SoC-based output. `ha-spark health` gains an
  **Authority owner** row with the owner, the handshake state and the
  snapshot's freshness.

- **The integration now requires `pymodbus` 3.13.1 or later (#573), the version
  Home Assistant itself ships.** It carries the
  native Solis Modbus connection: one paced connection per gateway, with
  writes queued ahead of polling reads and never resent after a disconnect.

- **Connect a native Solis inverter (#574).** Choosing the `native` transport
  in **Site topology and limits** adds a connect step that reads the
  inverter's identity, tests the gateway for caching and records a durable
  ownership claim on the gateway's host, port and unit id. The device is
  validated only on the supported identity with caching off; anything else,
  an unreachable gateway or a lost claim leaves it read-only with a repair,
  and readings continue. Any read-only device blocks Protect and Optimise.
  The gateway appears as its own device with connectivity, ownership claim and
  caching probe entities, and the administrator-only `ha_spark.reprobe`
  service, also sent from the add-on, runs the checks again.

- **Native Solis readings in Home Assistant (#575).** A native Solis inverter
  now gets read-only entities for SoC, battery voltage, power and direction,
  grid-port power, the grid-charge permission bit, the inverter clock, its
  identity, the export limit and the Energy-dashboard counters (PV, battery,
  grid import/export, consumption), plus a battery-bank SoC when the bank has
  exactly one native inverter. Frames are read about once every two seconds
  per inverter, never more than one request per second; other registers in
  those frames are disabled-by-default diagnostic entities. A frame that fails
  to read makes only its own entities unavailable. Nothing is written to the
  inverter.

- **One verified write path for native charge currents (#576).** On an
  integration-owned site every charge current the integration writes, whether
  from a plan, the fallback, a hold restoration, the supply guard or your own
  entity edit, goes through one path. It rechecks the operating mode, epoch,
  manual session, ownership and limits at write time, applies the supply-guard
  clamp, writes reductions before increases and reads the value back. A
  current is in whole amps rounded down and at most 62.5 A, and only changed
  values are written. Raising a current needs trusted SoC. A value that
  doesn't read back is reported unverified and triggers one caching probe.
  For two minutes after the integration starts, plan writes are refused
  (`not_available`) so that only protection writes run while it settles.

- **Native charge windows follow the legacy Solis rules (#577).** A plan's
  charge window is written to Slot 1 as one whole block, and is refused with
  `grid_charge_not_permitted` while the inverter's grid-charge permission is
  off. A live charge window is switched off and checked before its current
  changes, and the new window is set only once the current reads back. Slots 2
  and 3 are kept clear, and until supervised export is in force the discharge
  half of Slot 1 is cleared and zero-confirmed. Untrusted SoC refuses every
  window write.

- **Native Solis write entities (#578).** A native inverter gets charge and
  discharge current numbers, four Slot 1 charge and discharge start and end
  times and a power switch select, all configuration entities. Every write
  goes through the verified charge path and its supply-guard clamp; a time
  edit rewrites the whole Slot 1 block and an invalid window is refused.
  Charge edits are refused while ha-spark is in Optimise or fallback, discharge
  edits work only during manual control, and the power switch belongs to
  protection: you can set it in Observe, or in manual control without kept
  protection. Nothing is writable while authority is unknown, a save failed, a
  switch is pending or the device is read-only. Each write is logged with its
  caller.

- **Native Solis SoC trust (#579).** Each battery bank on a native Solis
  inverter now has a diagnostic *SoC trust* sensor (trusted, untrusted or
  recovering, with the reason) and reports its SoC, read time and trust to the
  add-on. The checks are the add-on's own: the first failed SoC check blocks
  SoC-based work and charge-rate increases at once, fallback is requested at
  the failure threshold, and recovery needs an unbroken run of passing minutes.
  A bank shared by more than one native inverter is never trusted. The maximum
  report age, failure threshold and recovery minutes are integration options
  with the add-on's defaults. Trust only narrows what is allowed; nothing is
  written to the inverter.

- **Holds on native Solis sites (#580).** **Native protection evidence** in
  the integration options sets the EV status and battery direction sources,
  which are required (direction defaults to the inverter's own battery power),
  the optional EV plug, EV power, live dispatch and adjusted-rate sources, and
  a maximum age for each. Holds then run as they do on the add-on: a hold
  starts only on fresh evidence and is recorded before the power switch goes
  Off, an EV hold ends after five advancing clear reports and a dispatch hold
  at its last trusted end, and a release restores and verifies the schedule
  while the switch is still Off before writing `On` to a readable switch.
  Holds survive restarts, a shutdown never releases one, and a hold that can't
  be applied raises a notification. Reconcile runs in Protect and Optimise and
  in manual control with kept protection, never in Observe.

- **Fallback charging and reachable Protect and Optimise on native sites
  (#581).** **Native fallback schedule** sets a cheap window on the household
  clock and a current for each inverter, with no default. A save is refused if
  a current is over its inverter's limit, the total is over a bank or supply
  limit, the window is invalid or a control can't be read back. In Optimise,
  fallback starts when the add-on has sent no heartbeat for two minutes or SoC
  integrity fails, is checked against the live limits before each apply, and
  counts only once it reads back. It clears after five minutes of fresh
  heartbeats from a new add-on session or the SoC recovery window, followed by
  a verified fresh plan. Notifications cover fallback entered, cleared and
  unverified. With every check in place, a fully validated native site can now
  enter Protect and Optimise.

- **The integration's supply guard now writes on integration-owned sites
  (#582).** In Protect, Optimise, fallback and manual control it lowers and
  restores the charge current through the verified charge path; it never
  starts a charge window. Under manual control it only caps your latest charge
  current and restores up to it, never above. After a restart a saved cut is
  replayed only under the same epoch and connection, and only ever lowers the
  current. On add-on-owned sites it stays display only.

- **Native inverter clock sync (#583).** On an integration-owned site the
  integration sets the inverter clock automatically at a household clock
  change, such as the start or end of summer time, in Protect and Optimise
  including fallback; never in Observe or manual control. A drifted
  clock raises a repair whose fix, like `ha-spark solis sync-clock`, syncs in
  Observe, Protect, Optimise or manual control. Every sync is read back, and
  none runs while authority is unknown, a save failed, a switch is pending or
  the device is read-only.

- **Supervised native export (#584).** On an integration-owned Solis site in
  Optimise, a planned Axle export runs only after you arm it with **Arm
  supervised export** in ingress or `ha-spark export supervise`, confirming
  each inverter's rated AC output; both are administrator only. The
  supervision covers that one event and ends at its end, on a cancel, on
  leaving Optimise, or with **End supervision** or `ha-spark export end`. An
  unsupervised export is refused as not supervised, and export never runs in
  fallback, Protect, manual control or Observe. The device export bound is the
  confirmed rating, no higher than the site export limit, and is checked again
  just before each window is armed. Export follows the legacy driver's rules
  step for step; every refusal clears and zero-confirms the discharge half.
  New diagnostic entities show the export bound, the supervision and the
  export record.

- **Native export lifecycle notices (#585).** On an integration-owned Solis
  site the integration now keeps a durable, ordered log of each supervised
  export's transitions (accepted, armed, started, cleanup verified, aborted,
  clock hold), and the add-on turns it into the usual Axle export notices. A
  transition made while the add-on is down is still notified exactly once,
  after it reconnects. Start and cleanup are only ever notified after the
  inverter read back the change; an export you did not supervise is reported
  as aborted (not supervised).

- **Native export next to holds, fallback and restarts (#586).** On an
  integration-owned Solis site a hold now always beats a supervised export,
  and every way out of an export (SoC fallback, leaving Optimise, manual
  control, disabling the integration, ending supervision, a `none` request)
  clears the inverter's discharge window and confirms it stayed at zero for
  five seconds before the export counts as cleaned up; a failed clear is
  retried every tick, including during fallback. After a restart an export
  window is only kept if the inverter still holds exactly that window, and is
  never re-armed from memory. A changed inverter identity or gateway claim
  now ends export supervision for that inverter.

- **Live export tripwire (#587).** While a supervised export is live on an
  integration-owned Solis site, the integration watches the whole-site grid
  reading; two consecutive fresh readings more than 200 W over the site export
  limit stop every export on that connection for the rest of its window (a
  durable stop latch written before cleanup, honoured across restarts and
  Re-probes), end every export bound on that connection until the owner
  confirms a new supervision, and log `tripped` for the add-on's notice. A
  missing or stale grid reading never cuts: it warns after 60 s and raises a
  repair after two minutes. PV-only export is never curtailed.

- **`ha-spark health` reports native Solis transports (#588).** Each native
  inverter gets a **Solis transport** row: ok when validated, a warning with
  the reason while it is read-only, and a failure, "inconsistent", while an
  overlay hub is still configured. ADR-0012 makes the integration's own Modbus
  connection the native Solis control path in place of the overlay hub, and
  `docs/runbooks/solis-native-migration.md` gives the ordered migration and
  rollback steps.

## 0.30.0

- **The companion integration now describes your site's topology and limits (#533).**
  **Options** gains **Site topology and limits**, where you record grid
  connections, battery banks, inverters, a V2L charger and major loads with
  their limits. **Save topology** validates the whole document, stores it with a
  new revision, reloads the integration and requests a replan, without changing
  the operating mode or authority. The add-on stores the last accepted topology
  durably and keeps using it across restarts. Removing a connection or bank that
  is still in use, or the last one, is refused; a site holds at most 4
  connections, 6 banks, 8 inverters and 12 major loads.
- **Plans and charge commands now use one set of effective limits (#533).** Each
  inverter is capped by its owner setting and its driver's known ceiling (62.5 A
  for the Solis), and unconfirmed limits count as zero; each bank is capped by
  its DC limits and its inverters, and each connection by its supply import and
  site export limits. Charge currents now round down to whole amps (42.6 A gives
  42 A, not 43), so rounding never exceeds a ceiling. A topology with exactly one
  connection, bank and inverter of the add-on's `inverter` type drives the
  hardware; any other shape is a preview only, and hardware keeps the last
  accepted supported limits or the legacy settings. `ha-spark health` and
  `ha-spark plan` show the effective limits and their source.
- **Major loads are now part of the plan (#533).** Declare each EV charger (7.4
  kW preset) or heat pump (heating and cooling demand, counted at the larger),
  optionally with a power sensor. Every slot leaves the larger of the biggest
  idle major load and half of all idle major loads unused; a running load counts
  at its measured draw, and a load with no or stale reading stays in the reserve.
  The plan says when the reserve or a hardware limit capped the charge, and
  `health` warns when the reserve exceeds the supply room after the forecast
  overnight base load.
- **The integration runs its own supply guard, display only for now (#533).**
  Once a topology is saved it watches each grid connection's grid-power reports
  and shows when site import has run over the supply limit, with the charging
  allowance that would apply, through new site-device entities and diagnostics.
  In 0.30.0 it has no hardware writer: the add-on's daemon guard, now measured
  against the effective connection import limit, still lowers the charge
  current.
- **Unconfirmed limits block Protect and Optimise (#533).** Until every saved
  inverter's limits are confirmed, entering either mode is refused with the
  reason; leaving a mode is never blocked. Once a native topology is accepted
  the add-on never returns to the legacy settings. Update the add-on and
  integration together: both support `api_version` 1–3, either order is safe,
  and nothing changes until you save a topology.
- **Known limitations in 0.30.0 (#533).** Several banks or connections are
  preview-only until per-bank SoC arrives. Re-adding the integration restarts
  its topology revision at 1, and the add-on keeps the old accepted topology
  until a save passes that revision. V2L refills and bank capacity, minimum SoC
  and target cap still come from the add-on settings.

## 0.29.1

- **The native forecast can now be picked in the Energy dashboard (#529).** The
  dashboard's solar forecast list only offers service integrations, so it
  skipped ha-spark's forecast. The integration now declares itself a service.
  The Solcast device also links to the site device by its device id, ahead of
  Home Assistant 2027.8 removing the old way.
- **`ha-spark mode set` no longer prints a stray colon (#529).** A refusal
  without reasons, such as asking for the mode the site is already in, now
  reads `[REFUSED] no_change`.
- **Cutover runbook corrections (#529).** It now names the Solcast sensors'
  entity ids (`sensor.ha_spark_forecast_today`, `…_forecast_tomorrow`,
  `…_last_fetch`, `…_api_calls_used`), includes YAML-mode dashboards in the
  inventory, clears the legacy forecast settings with `ha-spark config set`
  (the Supervisor Configuration tab no longer edits them), notes that native sensors have no `estimate` attribute,
  and warns that *API calls used* counts only ha-spark's own calls.

## 0.29.0

- **Native Solcast in the companion integration (#519).** Add your Solcast API
  key in **Reconfigure** and the integration finds your rooftop sites itself.
  The **Options** flow sets a legacy account's 50-call daily limit, and a
  rejected key asks you to reauthenticate. Every call is counted before it is
  sent, the count survives restarts and resets at midnight UTC, a restart reuses
  the saved forecast, one poll is reserved for 20 minutes before the charge
  window, and the rest are spread from sunrise to sunset. The integration adds
  today's and tomorrow's P50 forecast sensors with P10/P90 attributes, diagnostic
  fetch and quota sensors, an Energy dashboard solar forecast, and redacted
  diagnostics. The key and site ids stay out of logs, errors and add-on output.
- **The add-on plans from that forecast once it is configured (#519).** It no
  longer reads `solar_today_entity` or `solar_tomorrow_entity` then, and it
  remembers the native source across its own restarts so a restart cannot fall
  back to them. `solar_percentile` still picks P10, P50 or P90 and
  `solar_haircut_k` still applies. A missing, incomplete or older-than-36-hours
  forecast counts as zero solar, which makes the charge bigger rather than
  smaller. Sites without native Solcast keep the legacy entity path unchanged.
- **Same-day daytime Axle export slots (#201).** With fresh native P90 evidence,
  a today-dated daytime slot is admitted when the fixed discharge command plus
  that slot's P90 solar stays within the DNO and supply limits. The check gives
  no credit for house load and uses P90 without the haircut. Without fresh
  evidence the existing daylight refusal remains, and today's solar still never
  funds an event slot.
- **`ha-spark health` now reports the solar source (#519).** On a native site it
  also shows the forecast status and fetch age, and no longer requires
  `solar_tomorrow_entity`. The wire contract moves to `api_version` 2, while both
  halves still speak version 1, so a version skew degrades to no native forecast
  instead of a broken link.
- **Update both halves.** Update the add-on and the companion integration to
  0.29.0 together. Either order is safe: until both speak `api_version` 2 the
  link stays up and the add-on keeps using the legacy forecast entities.

## 0.28.1

- **Refused hold releases back off (#448).** In Optimise, when the battery
  schedule a hold release needs keeps failing its read-back, ha-spark now
  retries the release at most every 10 minutes after five refusals in a row,
  instead of rewriting the schedule every minute. The battery stays held
  throughout, and starting a hold is never delayed.
- **Quieter, more private log (#493).** At the default `log_level: INFO` the add-on
  log no longer lists every HTTP request. Those lines came to about five a minute
  and some URLs carried your Octopus account number or home coordinates, which
  then ended up in any log you shared. Failed requests are still reported by
  ha-spark's own error lines.
- **Charge reason quotes the planned charge (#494).** *Next planned change* and
  *Plan status* now say how much the plan will actually charge (the same figure
  as *Charge needed*), not the size of the reservation it covers.

## 0.28.0

- **App shell and plan view (#381).** **Open Web UI** now opens an app with a
  side rail: **Plan** is the default and **Mode** is the existing operating-mode
  page. Every screen shows the site's operating mode, whether authority is known
  and the fallback state. A reload keeps the screen you were on, and the app
  follows your light or dark preference.
- **Plan screen.** The plan's headline and cost tiles sit above a half-hour
  chart on your household clock: the expected SoC against the minimum and target
  lines, the raw solar forecast dashed, the plan's after-haircut solar dotted,
  house load, one lane each for charge, hold, export, skip and V2L, and import
  and export price steps. The reason lines below are the planner's own wording;
  selecting one highlights its span, and selecting a half-hour shows that slot's
  numbers. A "today so far" span compares the forecast recorded before each
  half-hour with measured solar when `derive_solar_generation_entity` has Home
  Assistant five-minute statistics. When the SoC reading isn't trusted, the
  SoC-derived lane, numbers, costs and actions are blanked with the planner's
  warning; the daily planning model still shows the headline, costs and reasons.
- **Replan.** A **Replan** button asks for a fresh plan through the same path as
  the CLI's `run` and the agent's `run_plan`, so it plans exactly as the
  operating mode allows and unchanged setpoints write nothing. Presses close
  together combine into one replan, and each request is recorded under your Home
  Assistant user. A "still queued" reply means reload rather than press again.
- **Grid carbon strip (optional).** Off until you pick a region in the plan
  view. It then polls NESO every 30 minutes and draws NESO's own index labels,
  with passed periods marked estimated, a "carbon forecast ends here" tick and a
  note when the data is stale. Clearing the region stops the calls. Carbon never
  affects the plan, the operating mode, Protect or Optimise, or readiness.
- The app and its routes are ingress-only; the agent port and standalone listener
  do not serve the plan view, its timeline, Replan or carbon. No add-on
  configuration options changed.
- **Security (#496):** at `log_level: DEBUG`, the websockets library's frame trace
  logged Home Assistant's WebSocket authentication message, including its access
  token. That trace is now kept off at every log level. If you ran at DEBUG and
  shared or kept those logs, rotate the token they contain (standalone `ha_token`).
- Downgrading: once a carbon region has been saved in the plan view (including
  turning it off), the stored configuration carries `carbon_region`, which
  0.26.x doesn't recognise. A downgrade to 0.26.x then starts in configuration
  repair until `ha-spark config import` restores a configuration without it.

## 0.26.1

- **Security (#488):** `notify_service` and `v2l_notify_service` accept only a bare
  service name (lowercase letters, digits and underscores, with an optional
  `notify.` prefix), and every Home Assistant service call refuses any other
  domain or service name before sending a request. Before 0.26.1 a name with
  path characters could reach another Home Assistant REST endpoint. Any name
  that worked as a notify service is still valid. A stored name with other
  characters puts the add-on into configuration repair on update; check
  `ha-spark config show` first if yours has one.
- The agent port answers a bearer token with non-ASCII characters with 401
  instead of 500 (#489).
- `ha-spark health` no longer ends with a traceback when the daemon closes its
  socket first (#490).

## 0.26.0

- **Update the add-on first, then the integration through HACS, then restart Home
  Assistant (#472).** The add-on no longer pushes any Home Assistant states, so
  install the companion integration to keep the plan sensors. Either order keeps
  today's entity ids; see *Updating to 0.26.0* in the docs for a leftover `_2` id.
- **Companion integration (read-only).** Install it from HACS as a custom
  repository and accept the discovered **ha-spark** integration. The add-on
  announces itself through Supervisor discovery with a per-boot token held only
  in memory; the integration polls `POST /integration/heartbeat` on port 8099
  every 30 seconds. One entry per site; standalone installs get no integration
  yet. It shows the plan numbers, *Plan status*, *Next planned change*, *Last
  run*, the V2L session totals, *Add-on connected*, and read-only mirrors of the
  operating mode, fallback and holds on one **ha-spark** device. Nothing it shows
  can change the mode, authority or any hardware write.
- `sensor.ha_spark_plan_status` now shows the current action (`hold`, `export`,
  `charge` or `idle`) instead of the model name, and no longer carries
  `operating_mode`: change automations that matched model names, and use
  *Operating mode* for the mode.
- **Removed sensors:** `sensor.ha_spark_soc_now` (use the inverter's SoC entity),
  `sensor.ha_spark_soc_integrity` (*Fallback active*, and SoC status in *Plan
  status*), `sensor.ha_spark_v2l_power_w` (your V2L power source entity) and
  `sensor.ha_spark_predictions` (none yet).
- An incompatible add-on/integration API version raises a Home Assistant repair;
  the integration's diagnostics redact the token and host. `ha-spark health` and
  `GET /api/health` show the integration link; a missing integration is a
  warning, not a failure.

## 0.25.0

- **Before updating to 0.25.0: switch to Observe, copy your options YAML from
  the add-on Configuration tab (Edit in YAML), and keep it, then update (#456).**
  The first start seeds ha-spark's own store once from `options.json` or the
  Supervisor's stored options (the expected source on current Supervisors).
  `Configuration committed ... actor=seed source=options|supervisor|defaults`
  identifies the source. If none is found while the mode is Protect or Optimise,
  configuration repair asks you to import a saved configuration: run
  `ha-spark config import <file>` on your saved copy (in Observe it seeds
  defaults instead, so import it then too). Check
  `ha-spark config show`, then return to your previous mode. The Supervisor's
  `Option '<key>' does not exist in the schema` warnings for retired keys every
  15 minutes are expected and harmless.
- **Settings now belong to ha-spark, not the Supervisor form.** Only `log_level`
  remains there. Runtime settings live in a versioned settings document and a
  separate `0600` secrets file in the data directory, committed as one revision.
  Revision checks prevent silent overwrites; failed validation leaves the
  committed files and running settings unchanged. Unknown fields are refused,
  and runtime environment variables no longer override settings. Integration-owned
  fields remain in this store for now, tagged for their later move.
- **Owner configuration commands:** `ha-spark config show|export|set|set-secret|import`
  use the same settings service as ingress. Writes require the running daemon;
  reads can inspect the files without it. Exports contain no secrets. Enter
  secrets through `set-secret`'s no-echo prompt or stdin, never argv; `--clear`
  explicitly unsets one. Import accepts saved Supervisor JSON/YAML or an export,
  replaces non-secret inputs and preserves omitted secrets. `onboard --write`
  prints a secret-free import fragment and its import command.
- Safe planning and tariff edits apply live and request a replan. Device
  addressing, listener, token and startup-bound client changes are reported as
  **pending restart**, with the whole candidate waiting together. A save never
  moves the database, changes the operating mode or authority, or writes hardware;
  fallback-schedule validation and stale-plan fencing remain in force.
- **Configuration repair keeps a broken install reachable, not protected.**
  Missing, invalid or untrusted configuration starts only repair and diagnostics:
  no plan, drivers, scheduler tick, hardware writes or mode transitions. Health
  fails and mode status shows stored authority as suspended. While in repair,
  a switch already Off stays Off, the EV is not protected, resident export windows
  are not supervised, and ha-spark applies neither holds nor fallback charging.
  Take manual control as needed. A valid `config import` ends repair and runs
  normal startup, including hold reconciliation before the first plan. A document
  written by a newer schema is not overwritten.
- Ingress-only `GET/POST /api/config` and `POST /api/config/import` expose masked
  reads and revision-checked owner saves with ingress identity and request checks.
  They are absent from the published agent port and standalone listener. Agent
  `set_config` continues to refuse every change with `unavailable` until phase 14's
  owner-approved proposals; no agent token grants configuration access.

## 0.24.1

- **Security: agents can no longer change configuration (#457).** The config
  endpoints (`GET`/`POST /api/config`) now exist only on ingress, where an owner
  save needs the ingress proxy's user header, `X-HA-Spark-Request: config` and a
  JSON body. They are no longer served on the published agent port or the
  standalone listener. The agent's `set_config` (`POST /agent/config` and the
  MCP tool) refuses every change with `unavailable` until owner-approved config
  proposals exist. If you enabled the published agent port, review your
  options and rotate `agent_api_token`.

## 0.24.0

- **Site operating mode (#409).** One site-wide mode, Observe, Protect or
  Optimise, replaces `proactive_mode` and per-device `control`, which are
  retired and ignored with a warning. The mode lives in a durable authority
  store under `/data`, not in the add-on options, so no settings save, preset
  or agent request can change it. Only an owner changes it, from the new
  admin-only ingress page or `ha-spark mode set|confirm-observe`
  (`ha-spark mode show` reports status and unmet preconditions). Each
  change carries the epoch the owner saw, is refused with named reasons unless
  its preconditions hold, and leaving an active mode runs an ordered,
  read-back-verified handover whose failures stay visible. A missing or corrupt
  store after first use stops every hardware write until the owner confirms
  Observe.
  - **Observe** plans, learns, publishes and logs every intended write as
    `[SIMULATE]`, with no hardware-actuating call.
  - **Protect** owns only the hold that stops the house battery feeding the
    car, plus DST clock sync when enabled. It never writes your charging
    schedule.
  - **Optimise** runs the full plan: charge window and current, supply guard,
    holds, the fallback charging schedule and supervised Axle export.
- The daemon is the only actuator. `plan --apply`, `run --once`,
  `solis sync-clock`, the agent's `run_plan` and `POST /agent/run` submit work
  to it over a `0600` Unix socket and refuse hardware writes when no daemon is
  running.
- Holds start only on fresh evidence. Each evidence source has a
  `*_max_age_seconds` option, and `ev_liveness_entity` /
  `dispatch_liveness_entity` can vouch for sensors that report only on change.
  A confirmed EV hold clears after five advancing fresh not-charging reports,
  or on an explicit switch to Observe, and the count survives restarts. A
  clean shutdown never releases a hold the car still needs. `sensor.ha_spark_operating_mode`
  publishes the mode, transition, epoch, holds and fallback state read-only.
- Readiness recording and signal (#53): in Observe, ha-spark records what it
  would have done slot by slot, with rates, guard coverage and forecasts. Once
  the latest `readiness_window_days` qualifying days clear the configured bar,
  it notifies you once that Optimise makes sense. `ha-spark readiness
  show|coverage|slots` shows the evidence. It never changes the mode.
- **Stricter than 0.23.0:**
  - Upgrading to 0.24.0 starts in Observe, including an install running
    `proactive_mode: on` with `control: ha_spark`. Nothing writes until you
    choose a mode; later upgrades keep the mode you chose.
  - AlphaESS sites cannot leave Observe until a validated hold surface exists
    (#196), so they lose automatic writes.
  - Sites with more than one inverter stay in Observe.
  - Without `solis_fallback_current_a`, a Solis site can enter Protect but not
    Optimise.
  - A car charging without fresh battery-direction evidence now holds the
    battery, even inside the overnight charge window.
  - The power switch is written `On` only when it reads back, including at
    handover and shutdown; a refused or failed `On` stays visible.
- **Upgrade steps:**
  1. Remove `proactive_mode` and any device `control` from your options. They
     are ignored either way.
  2. To enable Protect, configure `inverter_power_switch_entity`,
     `ev_status_entity`, `battery_power_entity` with
     `battery_power_discharge_sign`, and the max-age options for each evidence
     source. Set `solis_model_confirmed` only if `ha-spark inverter show`
     cannot read the model.
  3. To enable Optimise, also set `solis_fallback_current_a`, and disable any
     Home Assistant automation or manual schedule that writes the same
     controls.
  4. Check `ha-spark mode show` (or the mode page) for unmet preconditions,
     then request Protect or Optimise.
- A settings save can no longer change `db_path`; set it in the options or environment and restart (#441).
- The overnight EV-hold exception counts the inverter's resident charge window only when its overlay sensors report fresh, directly or through the hub's inverter-clock sensor within `battery_power_max_age_seconds`; a cached window no longer stops a new hold (#444).
- Show a held battery whose release is refused (power switch unreadable, or the
  schedule to restore not verified) as a `ha-spark health` warning, with one
  notification per episode after `hold_degraded_minutes` (#449).
- Refuse a switch to Optimise while an SoC fallback or recovery is in progress (#452).

## 0.23.0

- Recover AlphaESS programming only after stable, advancing SoC reports and a fresh plan for the remaining cheap-rate window; never request a fallback program on AlphaESS (#116).
- Restore SoC failure and fallback state safely after restart, requiring a fresh observation and Solis hardware confirmation before charge-rate increases.
- Document SoC integrity operating states (#119): DOCS.md explains each state
  of `sensor.ha_spark_soc_integrity` (blocked, verified fallback, failed or
  unconfirmed fallback, recovery) and how a computed plan differs from a
  program confirmed on the inverter. The add-on schema now rejects a
  `soc_failure_threshold` below 1, which ha-spark already refused at startup.
- Validate configured notification services during health checks and add a
  `ha-spark notify-test` onboarding command to confirm delivery (#243).
- Send the planned stop-SoC in AlphaESS charge calls using the integration's
  `chargestopsoc` service field (#260).
- Read the Solcast day total from the configured percentile attribute (#261),
  falling back to the sensor state with a warning when that attribute is invalid.
- Clarify that `solar_haircut_k` stacks with Solcast dampening and hard limits,
  and document how to use only one correction (#262).
- Discover current Octopus import tariff and product codes from the account API; use the existing `octopus_mpan` option when an account has multiple import meter points (#273).
- Report Axle snapshots with no scheduled event as healthy, including the direct API and Home Assistant calendar mirror (#275).
- Reject MCP requests carrying an Origin header on the published agent port,
  after bearer-token authentication (#279).
- Keep newly generated agent API tokens out of logs; log the token file path
  instead (#328).
- Plan from the current half-hour, sizing the next charge from the battery level
  expected at the window start, including after-midnight replans (#200, #376).
- See the evening drain as a named `reach-charge-window` reservation, with any
  shortfall explained (#376).
- Forecast solar per calendar date; configure the recommended optional
  `solar_today_entity` to count today's solar, otherwise it safely counts as zero (#376).
- Plan flexibility events later today in the same horizon as events after the
  charge window (#376).

## 0.22.0

- Plan reservation-backed V2L house-battery refills when cheaper than the grid
  (#160), with explicit plugged-in availability and a per-plan energy budget.
  Add `v2l_max_rate_kw` (3.0) and `v2l_preferred_rate_kw` (1.5), validated at startup.
- Axle export events now use `export_event_provider: axle`, independently of
  `tariff_provider` (#177). The default `none` disables Axle reads even with
  a configured API key. Fixed, dynamic, and Octopus Intelligent tariffs keep
  their import prices and dispatch holds while Axle adds event export prices.
  Health reports the two providers separately.
- **Upgrade order:** if using `tariff_provider: axle`, switch it to `fixed`
  (or `octopus_intelligent`, with its required credentials) **before updating**.
  Then update and set `export_event_provider: axle`. `axle` is no longer a
  valid tariff value; leaving it in place makes the Supervisor refuse the
  configuration after updating. Existing Axle source and rate options remain
  unchanged.

## 0.21.4

- Persist the last observed proactive mode so switching to `on` through the
  Supervisor logs the conflicting-automation reminder after restart (#197).
  A first startup already `on` also warns; unchanged `on` restarts stay quiet.
  API hot reload shares the check, and mode-record failures never block control.

## 0.21.3

- Add direct EV power and separate grid-import evidence to dispatch ratings
  (#222), including conservative mid-slot release after ten minutes.

## 0.21.2

- SoC integrity now checks jumps and stuck readings against integrated battery
  power (#244). Configure `battery_power_entity` (W); the Solis preset supplies
  it. Implausible readings block writes and count toward fallback. Two repeated
  changed readings can establish a new baseline with a BMS recalibration warning.
  Missing evidence skips integration; health warns when protection is disabled.

## 0.21.1

- Security: the ingress HTTP API (port 8099) now answers only Home
  Assistant's ingress proxy (`172.30.32.2`) and returns `403` to every other
  peer, so other containers on the Supervisor network can no longer read the
  plan or change options through `POST /api/config`. The check uses the
  connection's address, never forwarding headers. In standalone/dev mode the
  API binds to `127.0.0.1`. The token-protected agent port (8098) is
  unchanged.

## 0.21.0

- V2L top-up request (#208): when a paid Axle slot stays unfunded after the
  post-event-reserve trade, ha-spark sends a notification through
  `notify_service`: "short by X kWh, start V2L by HH:MM". It is sent only when
  the overnight charge was capped by the current ceiling, or when on the event
  day live SoC is more than `v2l_soc_tolerance_pct` (default 5) points below
  the overnight plan's path. It is also sent only when V2L energy costs less
  than the event pays. The request is sized at `v2l_charge_kw` (default 2.15
  kW DC) through `v2l_rectifier_efficiency` (default 0.94), never above
  `v2l_budget_kwh`, and repeats only if the shortfall grows by 0.5 kWh. It
  needs `v2l_power_entity`. ha-spark never actuates V2L.
- The planner now caps the overnight charge at what the window can add at
  `max_charge_current_a`. A day-ahead Axle event is funded only from that, so
  a slot the battery can't reach is skipped the evening before instead of
  failing on the day. Plans also carry the expected SoC path from the window
  end.
- `sensor.ha_spark_v2l_net_saving_gbp` and `ha-spark v2l` now count only the
  car energy that reaches the house: rectifier and battery discharge losses
  apply, so reported savings fall.

## 0.20.0

- Solis fallback recovery (#117): an active fallback ends after
  `soc_recovery_minutes` (default 10) of continuously passing SoC observations
  whose `last_reported` never goes backwards and advances at least once. Any
  failed observation restarts the wait; SoC movement is allowed. Each minute
  after that, ha-spark computes a fresh plan from the current SoC and the
  remaining cheap-rate window and applies it. The fallback stays the reported
  state until the apply reads back clean; a `[FAILED]`, `[BLOCKED]` or
  `[WARNING]` result keeps it, marks it unconfirmed so charge-rate increases
  stay blocked, and retries next minute. The transition is logged as
  `[RECOVERED]` and published on `sensor.ha_spark_soc_integrity`
  (`recovery_since`, `recovery_ready`, `recovery_action`). Recovery progress is
  not persisted, so a restart starts the wait over.
- Verified Solis SoC fallback (#115): after `soc_failure_threshold` consecutive
  failed observations, the optional `solis_fallback_current_a` programs only the
  configured cheap-rate window through the normal gated, transition-safe Solis
  path. The fallback is reported as confirmed only after current and window
  read-backs match; failed attempts retry on the next minute. No configured
  current means no fallback write. Supply reductions remain available while
  unconfirmed, and restoration under a verified fallback stays under its current
  ceiling.
- Octopus hold re-rating (#228): the per-minute reconcile re-rates planned
  daytime dispatch holds from local HA evidence, so a plug change updates the
  inverter hold within a minute. It uses the plan's dispatch windows and never
  fetches planned dispatches from Kraken between plans.
- Octopus dispatch evidence (#221): dispatches are rated from an `on` dispatch
  entity, a true adjusted-rate marker, EV status, and plug state before they
  affect holds, cheap-slot sizing, or paid Axle slots. Only a readable
  disconnected plug with no stronger evidence drops a dispatch; unreadable or
  unrecognised evidence keeps it.
- Axle funding skips report the SoC needed at the first counted event slot
  (#214). The plan report and HA plan-status sensor include the estimate for
  event house load, skipped and selected export energy, and buffered post-event
  reserve. DNO, hold, daylight, and no-capacity refusals are excluded. Estimates
  above 100% say that more than a full battery is needed.
- Solis zero read-back confirmation (#216): zero current and zero slot targets
  now need matching reads at least five seconds apart before verification or a
  write skip succeeds. A mismatch resets confirmation; non-zero targets retain
  first-match behavior.
- Mid-event replans no longer interrupt a paid Axle export (#218): a charge
  current change used to zero the whole Slot 1 block, discharge half included,
  stopping export for 10–15 s at each replan of the 2026-10-05 event. It now
  zeroes only the charge half and writes the planned export window back in the
  same block. The export half is kept only when it reads back exactly as
  planned; otherwise the whole block is zeroed as before.
- A failed or blocked apply is now retried (#168): an apply that reported a
  `[FAILED]` or `[BLOCKED]` action still counted as applied, so the next
  half-hourly replan skipped an unchanged plan. On 2026-10-03 that left Slot 1
  zeroed with no charge window. Such an apply, or a replan that raised, now
  leaves no baseline, so the next replan applies again. Simulate mode is
  unaffected.
- An Axle event can spend the post-event reserve when that pays (#207): a slot
  the battery can't otherwise fund may use the energy reserved for house load
  after the event, when the event rate beats the worst import price where the
  shortfall would be bought back, divided by round-trip efficiency. House load
  before and during the event, `min_soc` and every actuation invariant stay
  protected. The plan reports the trade, e.g. "£1.00 event vs £0.33 buy-back".
  A same-day event prices the buy-back at the standard rate.

## 0.19.6

- Day-ahead Axle events lost funding at midnight (#206): the horizon now starts
  at the charge window already in progress, so the event remains in the next
  plan after midnight. A same-day window before opening anchors to today's
  start.
- Shared notification target (#159): V2L notices now go to `notify_service`,
  the one target for every ha-spark notification. `v2l_notify_service` remains
  as a deprecated fallback when `notify_service` is blank, and ha-spark logs a
  warning at startup when it is used. It will be removed in a later release.

## 0.19.5

- Same-day Axle export events (#198): the planning horizon starts at tonight's
  charge window, so from local midnight an evening export event earlier the
  same day fell before it. Every day-of plan skipped it ("it contains no
  complete slot in the planning horizon"), and the midnight replan cleared any
  window armed the evening before. The 2026-10-04 event was never armed for
  this reason. An event that ends before tonight's window is now planned from
  the live SoC: house load until the event ends, plus the buffered load until
  the window opens, stays in the battery. Today's solar isn't forecast, so a
  same-day slot is refused wherever tomorrow's forecast shows daylight, because
  the DNO limit can't be checked there. Evening events after sunset are
  unaffected. A replan during the event counts only what is left of the slot
  in progress and keeps the window's start, so Slot 1 isn't rewritten
  mid-event. Tonight's charge is sized after the energy the event spends.

## 0.19.4

- EV charging holds (#170): when `ev_status_entity` is configured, the
  per-minute reconcile turns the inverter `Off` while the car is Charging,
  Boosting or Delivering, even without a matching Octopus dispatch. It releases
  after five consecutive clear reads. Eco+ Diverting does not start a hold, and
  EV holds are suppressed during the configured overnight charge window.
  Unreadable EV status is reported by `health` and does not change dispatch
  hold trust. Simulate mode reports the same decision without writing.
- DNO export default (#193): `dno_export_limit_kw` now defaults to 3.68 kW, the
  G98 fit-and-inform limit (16 A single-phase), instead of 7.36 kW. A site
  without G99 approval could otherwise plan export above its legal limit.
  Existing installs keep their stored value.
- Octopus tariff fallback (#176): with dispatch credentials configured, an empty
  product or tariff code no longer prevents daemon startup; missing live rates
  fall back to the fixed schedule, matching the health warning.
- Solis simulate safety checks (#175): untrusted SoC, a disallowed or
  unreadable grid-charge work mode, and an off or unreadable power switch now
  block simulated actions just as they block real programming, instead of
  showing actions that cannot be applied safely.
- SoC trust publication (#174): SoC-dependent plan sensors become
  `unavailable` when the measurement is untrusted, while independent forecasts
  remain numeric. Restart replay also masks older cached values with an
  untrusted plan status.
- Plan input reads (#171): optional Home Assistant entities with an empty ID
  are skipped without a REST request or warning; configured entities still warn
  when their read fails.

## 0.19.3

- Solis charge current mid-window (#181): a replan inside the charge window
  now sizes the current over the time left until the window ends, not the full
  window. On 2026-10-04 the 03:30 replan programmed 14 A where ~41 A was needed
  for the 2 h left, and the battery stopped at 60% against a 70% plan. The
  apply line names the hours used (`... 41 A over 2.0 h of the window`); the
  62.5 A ceiling is unchanged.
- Charge current deadband (#173): an unchanged target no longer leaves a stale
  current programmed as SoC moves. The plan re-applies when the current it
  needs rises by 1 A or more, or falls by 5 A or more, against the last
  *applied* current, so small reductions don't rewrite the inverter every half
  hour but can't add up unseen. Amps are compared only for a trusted SoC.

## 0.19.2

- SoC freshness (#169): an unchanged SoC is no longer treated as stale while
  its source is live. Integrations (solax-modbus, HA Modbus) never re-report an
  unchanged value, so an idle or slowly discharging battery's SoC went "stale"
  after 10 minutes and blocked charge programming (6 of 15 plans on the
  2026-10-03 commissioning run). A recent report from `battery_voltage_entity`
  now proves the source live, for up to 12 hours of unchanged SoC. Without it,
  or when it is unavailable or stale itself, the 10-minute rule applies as
  before.

## 0.19.1

- Solis read-back (#164): the driver now watches the overlay for up to ~15 s
  after each write, instead of ~0.2 s. On live hardware a write that had
  landed took ~5.2 s to appear (the overlay's 5 s scan interval). Every verified
  write was therefore reported as failed, the dependent charge-current and
  window writes were blocked, and Slot 1 could be left with no charge window.
  A stale overlay still gives up within ~15 s and warns.
- Add-on stop timeout raised to 45 s, so a clean shutdown can confirm both of
  its safe-state writes (power switch `On`, Slot 1) before the Supervisor stops
  the add-on.

## 0.19.0

- Opt-in daylight-saving clock sync (#161): with the new
  `inverter_clock_dst_sync` option (default off), the first per-minute pass
  after the household zone's UTC offset changes runs the same write and
  read-back as `ha-spark solis sync-clock`, whatever the error beforehand. It
  writes only in `on` with control authority; `simulate` logs "would sync". The
  change is found from the zone rules within a six-hour lookback, not from
  memory, so a restart across the change still syncs, a `timezone` change is
  never mistaken for one, and switching to `on` within the lookback still syncs.
  A failed sync retries each minute until the lookback ends and notifies once
  after 30 minutes. Success notifies with the error before and after. Drift is
  never corrected automatically.

## 0.18.0

- Inverter-clock gate (#161): the Solis driver refuses to arm an export
  window when the inverter clock disagrees with the household clock
  (`timezone`) by more than the new `inverter_clock_tolerance_minutes` option
  (default 5), when its reading is over 60 s old, or when it is unreadable. It
  sends a deduplicated, retryable "Axle export held: inverter clock" notice.
  The check gates arming only: an export window that is already verified and
  recorded is not re-checked. `simulate` takes the same decision, so a
  rehearsal shows the refusal. The option is bounded below the 30-minute
  `health` failure threshold. The charge path is unchanged.
- Overlay (#161): add the `Solis Control Inverter Clock` sensor from
  `docs/solis-control-modbus-overlay.yaml`. It reads input registers
  33022–33027 in one transaction. Export is refused until it reads.
- `health` (#161): new `Household clock` check (warns when HA's `time_zone`
  differs from `timezone`) and `Inverter clock` check (warns above the
  tolerance, fails at 30 minutes or more).
- `ha-spark solis sync-clock` (#161): operator-run. It writes the household
  clock to holding register 43000 and confirms the read-back. It writes only
  when `proactive_mode` is `on` with control authority, and otherwise exits 1.
- Runbook: the supervised Axle export clock check now uses `health` and
  `sync-clock`, records the error before and after, and aborts if the export
  starts more than the tolerance away from the event.

## 0.17.0

- Supervised Axle lifecycle notices (#133): the generic `notify_service` option
  sends deduplicated accepted, verified-start, verified-cleanup, and terminal
  abort notices through Home Assistant, with no Telegram-specific credential or
  claim that a notice proves a hardware write. The operator runbook covers
  enablement, observation, abort, cleanup, restart recovery, and return to
  simulate.
- Per-minute hold reconcile (#140): hold reconciliation now runs through its
  own `reconcile_holds`/`reconcile_tick` seam, independently of the half-hourly
  replan. Holds that start and end between replans, failed switch writes, and
  external switch changes now converge within a minute.
- Hold trust (#140): the asymmetric pre-read may close a hold when state is
  unreadable, but never opens one. Degraded dispatch reads are ignored rather
  than believed, new export windows are refused while holds are untrusted, and
  the dispatch entity is re-read each minute on the Home Assistant entity path
  only.
- Relinquish safe state (#140): when ha-spark relinquishes control, including
  on clean shutdown, Solis is returned to `On`, the configured cheap charge
  window (default `23:30`-`05:30`), and an empty discharge window
  (`00:00`-`00:00`).
- Plan diff purity (#140): `setpoint_changed` is again a pure plan diff; hold
  edges belong to the per-minute reconcile seam.
- Power-switch write behaviour (#140): `select.solisac_power_switch` is a
  `solax_modbus` select whose Home Assistant state is set optimistically on
  write. The per-minute pre-read therefore sees a successful write at once,
  keeping steady-state register writes at zero. A rejected write is retried
  once per minute by design. Native register 43007 is #146.

- Slot energy reservations (#47): slot plans carry a buffered, capped
  reach-next-cheap-slot reservation, and the required charge and its report
  explanation trace to it. The reservation is a floor on the overnight buy, not
  the whole obligation — a short daytime dispatch cannot refill the battery for
  the evening, so the buffered horizon deficit still stands alongside it.
- Axle flexibility events as a tariff overlay (#48): a new `axle` tariff
  provider accepts only a fresh, explicit export window from Axle's documented
  Home Assistant event route or a configured Home Assistant mirror, and overlays
  the configured event rate into per-slot export prices. Planning and control
  authority are unchanged — Axle supplies event facts and prices, never
  setpoints. New `axle_api_key`, `axle_api_url`, `axle_event_entity`, and
  `axle_event_rate_gbp_kwh` options; `axle_api_key` is marked `password`.
  `updated_at` is treated as Axle's change timestamp, not a freshness
  heartbeat, so a normally-published event is not rejected on every poll.
- Supervised Axle export delivery (#51): the planner calculates the maximum
  export available under a new `dno_export_limit_kw` after protecting house
  load and the post-event reservation, selects only complete half-hour slots it
  can fund, and emits an inverter-agnostic export intent that is part of the
  scheduler's setpoint comparison. The Solis driver programs Slot 1 timed
  discharge at the measured 62.5 A ceiling, in inverter-local wall-clock time,
  and requires the power switch to be `On` — it never turns it on itself. Every
  write keeps the authority gate, fresh finite in-range SoC check, read-back
  verification, and per-action failure isolation. New
  `battery_discharge_ceiling_kw` and `dno_export_limit_kw` options.
  **Prototype status:** export has not yet been actuated on hardware; the
  supervised paid-event proof is #134.
- Full power-switch ownership (#140): ha-spark now drives both edges of the
  Solis whole-inverter enable through a declarative reconcile — `Off` while a
  dispatch hold is active, `On` otherwise — instead of only ever writing `Off`.
  Desired state is a pure function of the clock and the plan's holds, so nothing
  is remembered and a restart mid-hold converges on the next tick. This fixes
  two defects: once the incumbent Home Assistant automations are disabled at
  cutover nothing else ever sent `On`, and the old loop wrote `Off` immediately
  for a hold hours in the future. A hold boundary now counts as a changed
  command, so the reconcile is not skipped as an unchanged setpoint, and it is
  exempt from the SoC-unreadable guard because it commands no SoC-derived
  magnitude — charge programming stays blocked. It settles before anything else
  reads the switch, so a hold ending does not refuse an export event against a
  state the same tick is correcting. A hold that *overlaps* an export window
  refuses the whole event with an explicit reason; a hold elsewhere in the day
  leaves it alone.
- No day-early export (#144): the Solis Slot 1 discharge registers hold a clock
  face and no date, while the planner offers an event as soon as it enters the
  24 h horizon. Programming tomorrow's 18:30 event at noon today would have
  discharged the battery at 18:30 *today* — intentional export outside a paid
  window, costing a peak-rate refill and earning nothing. The driver now refuses
  a window whose clock face would next come round before its own event, and says
  so. It also refuses while an earlier day's window is still open on the clock:
  tomorrow's 18:30-19:30 programmed at 18:31 today would put the inverter inside
  it at once and export unpaid until 19:30. The refusal is a deferral, not an
  abort: the event is re-offered every tick and arms itself once the next time
  its window opens is the event's own, so nothing is remembered. An event already under way stays armed, so a day-of pickup still
  delivers the remainder. A pending export event now always counts as a changed
  setpoint: arming is a function of the clock, not the plan, and an event
  announced a day ahead yields an identical intent every tick — so the
  unchanged-setpoint skip would have suppressed the very tick that arms the
  window, missing the event outright. An event inside a fall-back night's
  repeated hour is refused rather than armed, because the register holds a clock
  face that comes round twice and fires on the first.
- Half-hourly replanning (#46): the daemon recomputes the current plan on each
  local half-hour slot, including after startup during the day. It skips the
  inverter call when the commanded target, window, and holds are unchanged, so
  fresh SoC observations do not cause repeated device writes.
- Proactive-mode handoff warning (#104): changing `proactive_mode` from `off` or
  `simulate` to `on` logs a reminder to disable pre-existing automations or
  manual schedules that write the same devices before proceeding.
- Checked SoC measurements (#113): the Boolean `soc_valid` contract is
  replaced by one immutable checked measurement produced from a single
  Home Assistant observation. It records the observed value or read
  failure, the integrity verdict, the observation and report times, the
  measured age, and the violated threshold. Planning and actuation
  consume the value from that exact measurement, so one read can never
  certify a different read, and a failed read degrades to a blocked
  plan instead of crashing.
- Freshness is judged solely on Home Assistant's top-level
  `last_reported` for the SoC entity — never `last_updated` or an
  attribute — so an unchanged but actively reported SoC stays usable.
  Missing, malformed, naive, and future timestamps are rejected.
- New `soc_max_report_age_minutes` option (default `10.0`) sets how
  stale that report may be. Operator-visible output now names the
  concrete integrity reason: the plan-status sensor publishes
  `soc_status`/`soc_reason` in place of `soc_valid`, and a `[BLOCKED]`
  line quotes the reason.
- SoC integrity monitoring (#114): the daemon observes the configured
  `soc_entity` once per minute in every operating state, and that one
  checked measurement is reused by planning, device application,
  publication, and supply-guard work — one observation can increment
  the failure count at most once. The first failed observation enters
  **pending failure**: the resident program is left untouched, new
  SoC-based programming and charge-rate increases are blocked for both
  supported inverter types, while valid supply-guard reductions remain
  available. Consecutive failures are counted and persisted across
  restarts; any passing observation resets the count. New
  `soc_failure_threshold` option (default `3`) sets how many consecutive
  failures reach the fallback-entry threshold (fallback programming
  itself lands with #115). Monitoring state is visible as the new
  `sensor.ha_spark_soc_integrity` (operating state, failure count,
  threshold, integrity reason and evidence), in the daemon log, and in
  the plan report's untrusted-SoC line.
- V2L observe + tally + notify (#123): when `v2l_power_entity` is set, the
  daemon reads the car's V2L discharge power (W) each tick, integrates it
  into the kWh delivered this session, values it against
  `v2l_peak_rate_gbp` less a `v2l_round_trip_efficiency`-discounted
  cheap-rate refill cost, and publishes `sensor.ha_spark_v2l_power_w` /
  `_energy_kwh` / `_net_saving_gbp`. Three fire-once notifications go through
  `v2l_notify_service` (HA `notify`): unplug at `v2l_cutoff_time` (the cheap
  window is starting), plug in to recharge when V2L stops, and a predictive
  heads-up against `v2l_budget_kwh`. The session tally is persisted across
  restarts and resets daily once the car is idle; `ha-spark v2l` prints the
  live tally. V2L is a manual physical adapter with no control API, so this
  is read/observe + notify only: the planner and the drivers are untouched.

## 0.15.0

- Derived base load (ADR-0001, #45): the load forecast can now be sourced
  from base load **derived by energy balance** over the HA long-term
  component statistics (`grid_import - grid_export + solar_generation +
  battery_discharge - battery_charge - ev_charge`) instead of a single
  user-supplied consumption sensor. Both the derived path and the
  source-entity path write the same external statistic
  (`ha_spark:house_load`), so the forecast chain is unchanged — no
  need to repoint `consumption_energy_entity` between paths. A
  one-time `ha-spark backfill-load --derive` (re)builds the history
  from the configured components.
- New `derive_*_entity` options for each of the six components (grid
  import is required; the others are optional and contribute zero with
  a degradation note when unset) plus per-component `derive_invert_*`
  flags for the explicit sign convention. The same unit handling as
  the source-entity backfill (`W`/`kW` mean-power or `kWh`/`Wh`
  energy change) — an unsupported unit disables that component with a
  clear reason, preserving old behaviour on a partial setup. The
  per-component conversion preserves sign through to the formula so
  the explicit `invert` flag actually changes the contribution (a
  positive source with `invert=true` reaches the formula as a
  non-zero negative, not silently zeroed).
- New CLI flag `ha-spark backfill-load --derive` runs the energy-balance
  backfill. `--from` (source-entity path) and `--derive` are mutually
  exclusive at dispatch; the two paths write to the same external id,
  so switching between them cannot collide on stale rows. The backfill
  report names rows written, date range, every component's coverage
  range (with omitted components stated as such), sign-convention
  warnings, and omitted-component notes. The wizard (`ha-spark onboard`)
  now surfaces candidates for every `derive_*_entity` field.
- Scheduled rolling re-derivation: after every daily plan run the daemon
  re-derives the trailing 48 h from component statistics and **upserts**
  every derivable hour in that window (late-arriving or corrected
  component rows overwrite their previous target values), with the
  cumulative `sum` anchored on the latest target row strictly *before*
  the recompute window so the running total never drops. Failures are
  logged/reported and never block planning. The shared `derive_specs_from_settings`
  helper feeds both the CLI and the scheduler so the per-component
  entity-id / invert-flag mapping cannot drift.

## 0.14.2

- Solis forced charge is implemented as a **native** timed-slot control path
  (#84). ha-spark writes the charge window and current directly to the inverter
  holding registers via the `modbus.write_register` service on the thin
  `solis_control` overlay hub, and reads them back through that hub's
  `sensor.solis_control_*` entities — no dependency on the solax integration's
  `number`/`button` entities for control. The window is a single 8-register
  block write at 43143 (which *is* the commit — there is no separate commit
  step); the charge current (43141) is written as DC amps ×10. Non-driven slots
  (charge 2/3, all discharge) are zero-guarded (written to zero only when a
  stale window is present, to spare register endurance). Forced charge is
  refused unless the work-mode bitfield permits grid charging (bit 5).
- All writes stay behind the existing actuation invariants — real writes only
  under `proactive_mode: on` + `control: ha_spark`, refusal on an invalid SoC,
  per-write read-back verification, per-action failure isolation, write-if-
  changed. No live behaviour changes until the manual cutover (ADR-0003).
- **Config:** added `solis_control_hub` (default `solis_control`) and
  `solis_modbus_slave` (default `1`); **removed** the never-wired
  `charge_window_start_entity` / `charge_window_end_entity` options (they wrote
  the wrong HA domain and only ever ran in `simulate`). The `solis_control`
  overlay is a one-time manual HA-config step — see
  `docs/solis-control-modbus-overlay.yaml`.

## 0.14.1

- Agent surface gating is now evaluated per request instead of being frozen at
  startup: lowering `agent_exposure` (in the add-on options, or via
  `POST /api/config`) immediately shrinks the `/agent/*` routes, the `/mcp`
  tools, and what `/openapi.json` advertises, where before the old surface
  stayed live until the next restart.
- `agent_surface: off` — the shipped default — is now a true master switch.
  With it off, `/agent/*` and `/mcp` return 404 behind ingress as if never
  mounted; previously it only withheld the extra published port, leaving both
  reachable. **If you were using the agent surface over ingress without setting
  `agent_surface`, set `agent_surface: on` to keep it.** (#93)

## 0.14.0

Version re-baseline. The `1.0.0-rc1`–`rc4` line is retired: after live use,
v1.0.0 is redefined as the full competitive MVP (see #94), so the pre-1.0 line
**continues the `0.x` series from its last real release, `0.13.0`** (the rc jump
was premature). The competitive-MVP phases ship as `0.15.0` (derived base load)
through `0.18.0` (V2L), then `1.0.0` once the MVP is complete and validated on
real hardware. This release is the hardened foundation those phases build on —
deterministic planner, device drivers, multi-supplier tariffs, plus the P8.1
tariff-schedule pipeline — and carries the `rc3`/`rc4` fixes, which never
reached the store (the store stayed on `rc2`); they remain documented in their
sections below. Upgrading from `rc2` is a version *decrease*, so the store won't
auto-offer it — reinstall the add-on once to move onto the `0.x` line.

## 1.0.0-rc4

- Backtest costing fix: `ha-spark backtest` now rates stored grid import against
  the current tariff schedule — its per-slot cheap pattern — instead of the two
  flat fixed rates, so on a `dynamic`/`octopus_intelligent` install the
  readiness signal is measured on the tariff the site is actually on (a `fixed`
  install is unchanged). The command reads the live schedule from Home
  Assistant to do this; an empty consumption store still reports offline. (#92)
- Plan consistency: every surface that describes "the plan" — the scheduler,
  CLI, agent tools, copilot, and the offline parser — now runs through one
  plan-pipeline seam, so on a `dynamic`/`octopus_intelligent` install they all
  report the same plan the daemon applies instead of silently reverting to the
  `fixed` two-rate provider. (#91)

## 1.0.0-rc3

- Fix add-on startup: pin `mcp<2` (v2 renamed `FastMCP` to `MCPServer`).
- Octopus options: add the missing `octopus_*` option defaults so the fields
  render in the add-on config UI.
- Health check: drop the optional `ha_template_charge_needed_entity` from the
  required-entity list, so `ha-spark health` no longer fails when it is unset.

## 1.0.0-rc2

- Multi-supplier tariffs: the planner and `ha-spark backtest` now cost every
  plan against a normalised per-slot price schedule instead of a fixed
  two-rate window. Three providers, selected with `tariff_provider`: `fixed`
  (default, reproduces the previous behaviour exactly — existing configs need
  no changes), `dynamic` (half-hourly prices from an HA price sensor via
  `dynamic_rates_entity`), and `octopus_intelligent` (Octopus API prices +
  planned dispatch windows via `octopus_api_key`/`octopus_account_number`/
  `octopus_product_code`/`octopus_tariff_code`). A misconfigured provider is
  rejected at startup with a message naming the bad field; a live price
  read that fails at runtime falls back to `fixed` rather than blocking a
  plan. See DOCS.md "Tariff" for the full option reference.
## 1.0.0-rc1

Release candidate for 1.0.0 — pre-release for testing before promotion.

- Device-driver core (Phase 7): inverter adapters now live in a `devices/`
  driver package behind a registry, each advertising a `Capability` set, and
  every controllable device carries a `control` authority
  (`observe | ha_spark | supplier`). A real write now requires BOTH
  `control: ha_spark` and `proactive_mode: on` — `observe`/`supplier` compute
  and log (`[OBSERVE]`) but never actuate. Config gains a structured `devices:`
  list; existing flat setups are migrated in memory automatically (no config
  change needed, options.json is never rewritten). The agent surface's
  `get_state` now reports each device's control authority. No behaviour change
  for the existing Solis install.
- (Back-note) The multi-inverter charge contract (`ChargeIntent`, the
  inverter selector, the AlphaESS adapter) landed in an earlier build without a
  changelog entry; it is the foundation this phase formalises.

## 0.13.0

- Agent surface: ha-spark now exposes its data and a few gated actions to an
  external model. The add-on HTTP API moved to FastAPI; in addition to the
  existing ingress API it serves OpenAPI tool routes under `/agent/*` (for
  open-webui / curl) and an MCP server at `/mcp` (for Claude). A new
  `agent_exposure` option (`read` | `read_act` | `read_write`, default
  `read_act`) controls how much is exposed; act/write still pass the existing
  PROACTIVE_MODE gate, and the LLM never reaches `call_service`. Enable with
  `agent_surface: on`; for external (non-ingress) clients set
  `agent_expose_port: true` and map port 8098 — requests then require the
  bearer token (`agent_api_token`, auto-generated and logged once if blank).

## 0.12.0

- Daemon HTTP API serving: the daemon now exposes a read-only REST API through
  add-on ingress (no open port, authenticated via HA's ingress proxy) for the
  future companion integration. Hot config reload when `/data/options.json`
  changes — the daemon detects the change and reloads without restart. API
  endpoint: `GET /api/plan` (returns the current computed plan).

## 0.11.0

- Add the proactive orchestrator: a single decision/audit path that, after each
  daily run, computes the habit API's predictions for tomorrow, honors the
  `proactive_mode` flag (`off`/`simulate`/`on`), logs each as a `Proactive
  decision`, and publishes them to Home Assistant as a new
  `sensor.ha_spark_predictions` (count + per-prediction action/confidence/
  reason/outcome). Predictions stay advisory for now — nothing is actuated yet;
  this builds the seam future proactivity hangs off. The away-period prediction
  now uses the learned away load factor when enough history exists (best-effort,
  so a history-fetch hiccup never suppresses predictions).

## 0.10.0

- ha-spark now publishes its computed charge plan back to Home Assistant as
  `sensor.ha_spark_*` entities (charge needed, target/current SoC, overnight
  current, forecast load/solar, deficit, planned/baseline cost, plan status,
  last run) after every run, so the numbers are visible in HA instead of only
  in logs/SQLite. The last-published values are cached to `/data` and
  re-pushed on daemon startup so a restarted add-on doesn't show `unknown`
  until the next scheduled run.
- The add-on's entity config options (`soc_entity`, `charge_current_entity`,
  etc.) now ship blank instead of defaulting to the original author's Solis
  setup; use `ha-spark onboard` (entity auto-discovery) or
  `ha-spark onboard --preset solis` to fill them in. `ha-spark health` now
  flags any required entity left unset.

## 0.9.1

- Fix add-on build failure on the Python 3.13 / Alpine (musllinux) base image:
  drop the explicit `scikit-learn`/`numpy` install. scikit-learn ships no
  musllinux wheel, so pip was source-compiling it and failing for lack of a C
  compiler. The optional ML load model (`load_model: ml|auto`) is import-guarded;
  the forecast degrades to the slot-profile median. No CLI/option changes.

## 0.9.0

- Onboarding wizard (Phase 4): `ha-spark onboard` now scans Home Assistant's
  entities and proposes which one maps to each ha-spark config field (battery
  SoC, battery voltage, Solcast forecast, Octopus rate/dispatch, EV sensors,
  household consumption, grid power, charge-current control, inverter switch,
  heat-pump energy, weather), ranked by device class, unit, attributes, and
  name. Each proposal shows the configured value, the best match with why it
  matched, and whether they agree.
- `--json` emits the proposals for tooling; `--write` prints a ready-to-paste
  options fragment; `--preset solis` fills fields discovery can't match from
  the reference Solis/Solcast/Octopus/zappi setup. Proposals are advisory —
  you review and set the options yourself; the wizard never rewrites config.
- `onboard` still reports load-history readiness and keeps its exit code.

## 0.8.0

- NL copilot (Phase 5): `ha-spark ask` now grounds the Ollama tier in the live
  computed plan. Before answering, it feeds the model the same plan the `plan`
  command prints (SoC, solar, load forecast + source, deficit, charge current,
  projected cost/saving, active context), so chat explains the actual decision
  — "why 42 A", "what does tonight cost" — instead of guessing. Scoped to the
  home-energy domain; the model explains and reports only, never claims to have
  changed a setting (the deterministic planner still decides and acts).
- Grounding is best-effort and the probe runs first: if Ollama is down the
  offline parser answers as before, and if the plan can't be computed the model
  is told so rather than inventing figures.

## 0.7.0

- Occupancy habits + learned factors (Phase 6E):
  - Tomorrow's occupancy is predicted from the day-type pattern of recorded
    `occupancy_home_frac` samples and fed to the ML model as a real feature
    for the target day (previously the history mean).
  - The `away` load factor is learned from past away periods (actual load on
    those days vs same-day-type normal days) and applied automatically once
    enough away history exists, falling back to `away_load_factor` otherwise.
    The plan report marks a learned factor with `(learned)`.
  - `ha-spark learn-factors` reports the learned away factor, tomorrow's
    predicted occupancy, and the advisory habit predictions.
  - The daemon logs `predict_actions` advisories each run (gated by, and
    labelled with, `PROACTIVE_MODE`) — the seam later proactivity builds on.
    Nothing is executed yet; the model still only ever records reviewable
    facts and the deterministic planner still decides.

## 0.6.0

- Natural-language context (Phase 6D): `ha-spark ask "I'm on holiday for the
  next two weeks"` now records a context fact and replies with its planner
  effect and an undo command. When the Ollama tier is reachable it extracts
  the dates as strict JSON (validated before anything is stored); offline, a
  deterministic parser handles ISO dates and phrases like "next week", "this
  weekend", and "for a fortnight".
- `ha-spark ask "what do you know about my holidays?"` lists stored facts,
  answered directly from the context store.
- The router runs this extraction/query pass before plain chat. The language
  model only ever records reviewable facts — it never actuates hardware, and
  every recorded fact is echoed back and removable via `ha-spark context`.

## 0.5.0

- Context store (Phase 6C): record date-ranged household facts the planner
  consumes as a deterministic load multiplier. `ha-spark context add away
  --from 2026-07-01 --to 2026-07-14` lightens the overnight charge for a
  holiday; `guests` heightens it; `high_usage`/`low_usage --factor X` apply a
  custom multiplier. `context list` / `context remove <id>` round-trip.
- Active facts scale tomorrow's load forecast (both the median and ML
  candidates by the same factor, so accuracy scoring and the quantile buffer
  are unaffected) and are named in the plan report's forecast line.
- `away_load_factor` (default 0.4) and `guests_load_factor` (default 1.3)
  options set the multipliers; Phase 6E will learn them from history.

## 0.4.0

- Weather-aware ML load model (Phase 6B, optional): gradient-boosted quantile
  regression (P50/P90) over the hourly load history plus Open-Meteo
  temperatures, occupancy signals, and UK bank holidays. Needs the `[habits]`
  Python extra; without it everything falls back to the median profile.
- `load_model` option: `median` (previous behaviour), `ml` (always prefer the
  model), or `auto` (default — use ML only once `forecast-eval` shows it
  beating the median over the trailing 14 days; both forecasts are
  shadow-recorded nightly so the comparison accumulates automatically).
- `buffer_mode: quantile` replaces the fixed `charge_buffer_pct` with the
  model's own uncertainty, (P90 − P50)/P50, whenever the ML forecast drives
  the plan.
- `latitude`/`longitude` options for Open-Meteo (default: read from HA's own
  configured location). Fetched past temperatures are cached into the signal
  ledger so the model still runs from recorded data when Open-Meteo is down.

## 0.3.0

- Forecast ledger (Phase 6A): the daemon now records each night's load
  forecast (model, total kWh, per-slot breakdown) alongside the date it
  predicted, so accuracy can be scored later.
- `ha-spark forecast-eval [--days N]` joins recorded forecasts against actual
  consumption and reports MAE/MAPE per model — the baseline a future ML model
  (Phase 6B) must beat before it can drive plans.
- New signal sampler records `occupancy_home_frac` (from `person_entities`),
  `heatpump_kwh` (from `heatpump_energy_entity`), and `temp_out_c` (from
  `outdoor_weather_entity`) every 30 minutes, building training data for later
  phases. All three are optional and degrade silently if unconfigured or
  unreadable.

## 0.2.0

- Live supply guard (Phase 3, EV-aware): when `grid_power_entity` is set, the
  daemon throttles the battery's timed-charge current whenever whole-house AC
  draw exceeds `supply_max_current_a` (default 75 A) — e.g. an EV dispatch
  landing mid-window — and restores it as headroom returns. Gated by
  `proactive_mode` like all writes; disabled until the sensor is configured.
- Plan report now shows the EV energy Octopus plans to deliver across the
  upcoming dispatches.
- `ha-spark health` gains a supply-guard sensor check.

## 0.1.0

- Initial add-on release: daily charge-plan daemon (`ha-spark run`) with
  startup health report, full options schema (planner knobs, tariff, entity
  IDs, Octopus API, Ollama), persistent SQLite store under `/data`.
