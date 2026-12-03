<h1 align="center"><img src="ha_spark_addon/logo.png" alt="ha-spark" width="360"></h1>

Local-first energy autopilot for Home Assistant.

ha-spark plans your home's energy use. It forecasts solar generation and
household load, works out how much charge the battery needs from the cheap
overnight rate, and programs the inverter itself. You don't write template
sensors, automations, or YAML. A deterministic planner makes every decision,
and a natural-language layer answers questions about the plan without changing
it.

ha-spark ships as a Home Assistant add-on and talks to Home Assistant (HAOS or
Supervised) over the REST and WebSocket APIs. A companion integration,
installed from HACS, shows the plan in Home Assistant as entities and, on
native Solis sites, controls the inverter. The
natural-language features use one remote Ollama instance and fall back to a
deterministic parser when Ollama is unreachable. There is no ha-spark cloud service or subscription. Apart from
Home Assistant, ha-spark contacts only your Ollama server, Open-Meteo (weather
for the ML load model), NESO carbon intensity if you pick a region, Solcast if
you give the integration a key, and the Octopus and Axle APIs if you configure
them.

## Engineering highlights

- **A pure planner.** `compute_plan` takes inputs and config, returns a plan,
  and does no I/O. Every plan line comes from a reservation or a price, so a
  test can replay any decision and the copilot can explain it
  ([why not an LP solver](docs/adr/0002-auditable-over-optimal-planning.md)).
- **Gated actuation.** All hardware writes go through one decision path.
  The daemon writes only as the owner's site operating mode permits, and
  reads back every write to confirm it. Invalid SoC blocks SoC-derived writes,
  not the fixed fallback charging schedule or discharge-only holds. A failed
  action doesn't stop the others. Observe previews the plan without writes.
- **Untrusted inputs.** ha-spark treats Home Assistant states, tariff and Axle
  payloads, and LLM replies as untrusted. It coerces or validates each one
  before use. If a payload is bad, ha-spark plans without it. A bad payload
  never crashes ha-spark or triggers a write. The LLM can't reach a hardware
  command.
- **One driver interface.** The add-on's Solis and AlphaESS drivers share one
  driver interface, and native Solis control lives in the companion
  integration; the planner handles neither vendor's charge mechanics.
  [`docs/adding-an-inverter.md`](docs/adding-an-inverter.md) describes it.
- **Quality gates.** ha-spark is Python 3.11+ on asyncio. Ruff, strict mypy,
  and over 5,000 tests must pass before every merge. The tests use respx for
  HTTP and fake servers for WebSocket. The companion integration has its own
  tests against a real Home Assistant, and passes hassfest and HACS validation.
  The add-on is a Docker image that Home Assistant builds from a pinned release
  tag.
- **Written decisions.** Each architecture decision has an
  [ADR](docs/adr/), and [`CONTEXT.md`](CONTEXT.md) defines the domain terms.

> Status: the add-on includes:
>
> - a deterministic planner that replans every half hour, holds battery energy
>   back with reservations, and can derive base load from component statistics
> - one site operating mode: Observe, Protect or Optimise
> - fixed, dynamic, and Octopus Intelligent tariffs, plus Axle export events
>   as a separate provider that works with any of them
> - daytime cheap and free charging: a booked Octopus Weekend Happy Hour, an
>   enrolled Free Electricity Session, or a cheap explicit dynamic price can
>   buy a daytime charge (0.40.0)
> - native Solis timed-slot control. A per-minute reconcile turns the power
>   switch off during Octopus dispatches and EV charging, and ha-spark checks
>   the inverter clock before any export.
> - native Solis control in the companion integration (0.31.0): an
>   all-native site is integration-owned, and the integration writes through
>   its own durable authority store, with holds, supply guard, fallback and
>   supervised export. The durable **Export during events** opt-in (0.33.0)
>   supervises every event automatically.
> - SoC checks against integrated battery power. When readings keep failing,
>   ha-spark can program a fallback charge. Once readings have passed for
>   `soc_recovery_minutes` (default 10), it applies a fresh plan and returns to
>   normal planning when that plan reads back clean.
> - V2L. ha-spark notifies you when the battery is forecast more than 1 kWh
>   short so you can plug in, tallies sessions, asks you to start V2L when an
>   Axle export slot would otherwise go unfunded, and never switches V2L
>   itself or plans on the car's energy.
> - Observe plan previews, readiness evidence, measured battery savings and
>   the statistics ledger (0.41.0)
> - onboarding, the NL copilot, and a read-only API on port 8098 (REST and
>   MCP) with a separate token per client, reached over Tailscale (0.47.0)
> - the companion integration (0.26.0): plan sensors and mode/fallback/hold
>   entities, found through Supervisor discovery. Native Solis control with
>   its own authority store followed in 0.31.0; on an all-native site the
>   integration is the only writer. The integration makes no planning
>   decisions ([ADR 0005](docs/adr/0005-integration-authority-and-operating-modes.md)).
> - native Solcast in the companion integration (0.29.0). Enter the key through
>   **Reconfigure**, set a legacy account's 50-call limit in **Options**, and
>   the add-on plans from the integration's P10/P50/P90 forecast. Sites without
>   native Solcast keep the legacy `solar_today_entity` and
>   `solar_tomorrow_entity` settings.
> - site topology and shared limits (0.30.0). The integration's **Options**
>   records grid connections, battery banks, inverters, a V2L charger and
>   major loads; plans and charge commands use one set of effective limits,
>   and major loads reserve supply room in every slot.
>
> [`ha_spark_addon/CHANGELOG.md`](ha_spark_addon/CHANGELOG.md) lists what each
> release shipped. Open work is tracked in the GitHub
> [milestones](https://github.com/Kylevdm/ha-spark/milestones) (0.48.0,
> 0.49.0, 0.50.0, then the
> [v1.0.0 release gate](docs/releasing.md#v100-release-gate)). The phase 8/9
> hands-on steps in [`docs/human-next-steps.md`](docs/human-next-steps.md) are
> complete; current owner steps live in the GitHub issues and milestones.
>
> Axle export has run end to end on real hardware under supervision: first per
> event on 2026-10-05
> ([#134](https://github.com/Kylevdm/ha-spark/issues/134)), and with the
> durable opt-in on 2026-12-02. Native export is supervised only — Optimise
> with live owner supervision, tripwire and stop latch — so follow the
> [supervised export runbook](docs/runbooks/supervised-axle-export.md) and
> don't run it unattended.
>
> [`CONTEXT.md`](CONTEXT.md) defines the project's terms.

## Free and cheap daytime charging

Alongside the overnight charge, ha-spark plans a **daytime purchase** towards
the target cap from a booked Octopus Weekend Happy Hour, an enrolled Free
Electricity Session, or an explicit dynamic price below the overnight price.
A started dispatch half-hour can also buy at the off-peak rate. Each free
session uses the import-price overlay; Happy Hour has a per-booking session
allowance, while Free Electricity has no cap. The next overnight purchase
shrinks by what was bought, not in anticipation of a session.

Actuation is native Solis only, on integration-owned sites in Optimise. A hold
refuses the daytime window. Other sites still show the plan and its refusal.
Session reads never book or cancel anything or change the account, and no
third-party session feeds are used. Power-ups (#684), shrinking the purchase
before a session (#685) and live trimming of the Happy Hour session allowance
are not included; live trimming is not planned. See the [option reference](ha_spark_addon/DOCS.md#daytime-cheap-and-free-charging).

## Axle export events

ha-spark can take part in [Axle](https://axle.energy) flexibility events. It
exports battery energy to the grid during the paid slots. Axle is a separate
event provider, so it works with any supported tariff.

1. **Event intake.** ha-spark reads the event from the Axle API and falls back
   to a Home Assistant entity if the API read fails. It rejects an event with
   a missing or timezone-less timestamp, an end before its start, a
   future-dated update, or an unknown direction. The planner never schedules
   from a rejected event.
2. **Planning.** The planner picks complete half-hour slots inside the event
   and caps export at the configured DNO export limit. It uses reservations to
   charge and hold back enough energy to fund those slots, and keeps the
   household's own post-event reservation.
3. **Actuation.** The inverter driver checks the power switch, Optimise
   authority, and SoC freshness, then writes the discharge window and reads it
   back. ha-spark checks the inverter clock first, because the inverter fires
   the window on its own clock.
4. **Cleanup.** After the event ends, ha-spark clears the window and reads it
   back to confirm, so the schedule can't repeat the next day.

The first paid event ran end to end on real hardware on 2026-10-05. Nobody
entered the event window by hand or intervened during the event
([evidence log](https://github.com/Kylevdm/ha-spark/issues/134)). The run
found two gaps. Export paused for 10 to 15 seconds at each mid-event replan,
and 0.20.0 fixed that ([#218](https://github.com/Kylevdm/ha-spark/issues/218)).
ha-spark sent no lifecycle notices because no notify service was configured;
native export lifecycle notices shipped in 0.31.0. Run exports under the
[supervised export runbook](docs/runbooks/supervised-axle-export.md).

### When an export pays

The planner funds export slots by charging beforehand and holding energy
back. If that isn't enough, it may spend the post-event reservation, which is
the energy set aside to run the house from the end of the event to the next
cheap slot. It does that only when the event pays more than buying the energy
back costs
([#207](https://github.com/Kylevdm/ha-spark/issues/207)):

```text
fund the slot if  event rate > worst import price where the shortfall lands / round-trip efficiency
```

The rule includes no margin and no battery-wear cost. The planner never spends
the energy reserved for house load before or during the event, and never takes
the battery below `min_soc`.

As an illustration (these aren't measured figures), take an event that pays
£0.80/kWh and a battery with 90% round-trip efficiency. If the shortfall lands
in slots priced at £0.30/kWh, buying it back costs £0.33/kWh, so the planner
funds the slot. Its plan reason reads "Funded 1.20 kWh from the post-event
reserve: £0.80 event vs £0.33 buy-back." If those slots cost £0.75/kWh, buying
back costs £0.83/kWh and the planner skips the slot. The plan then reports
the SoC the event would need at its start to fund every slot
([#214](https://github.com/Kylevdm/ha-spark/issues/214)).

ha-spark records each accepted Axle event and estimates its earnings from its
own measurements, as the grid export measured during the event times the event
rate. The estimate counts as a credit in the day's cost and in battery savings
([#373](https://github.com/Kylevdm/ha-spark/issues/373)); it is not Axle's own
settlement figure.

### Supervised export

On native Solis sites the integration writes, reads back and clears the export
window under the owner's supervision, either per event (**Arm supervised
export** on the mode page, or `ha-spark export supervise`) or with the durable
opt-in **Export during events** (0.33.0,
[ADR-0013](docs/adr/0013-durable-opt-in-is-owner-export-supervision.md)),
which supervises every event automatically; a manual supervision is never
replaced. Export runs only in Optimise, never in fallback, Protect, manual
control or Observe. The tripwire and stop latch behave as
[DOCS.md](ha_spark_addon/DOCS.md#native-supervised-export) describes. Legacy
add-on-owned sites follow the runbook's legacy path.

## Road to v1.0.0

1.0.0 completes the ingress UI: what ha-spark is doing and why (0.48.0),
settings and manual control (0.49.0), and chat over Ollama with the offline
fallback (0.50.0). It ships once the
[release gate](docs/releasing.md#v100-release-gate) is confirmed on real
hardware; the release sequence and the gate live in
[docs/releasing.md](docs/releasing.md). Readiness evidence only tells you
when Optimise is supported; it never changes the mode.

## Design rules

1. **A deterministic planner decides; an LLM only explains.** Battery
   setpoints come from an energy-balance model in which every plan line traces
   to a reservation or a price
   ([why not an LP solver](docs/adr/0002-auditable-over-optimal-planning.md)).
   A language model never sets them. The natural-language layer answers
   questions such as "what's the plan for tonight?", "why are you charging to
   80%?", and "what did you save this week?". It runs against your own Ollama
   instance (on your LAN or over Tailscale) and falls back to a deterministic
   parser, so it needs no cloud service and cannot issue a hardware command.
2. **You choose the operating mode when you're ready.** ha-spark starts in
   Observe, which plans and logs `[SIMULATE]` writes without touching hardware.
   `ha-spark stats --range day` shows measured costs and battery savings from
   the energy ledger, and the plan report can show your existing charge-needed
   template sensor next to ha-spark's figure. Protect owns only battery-to-car
   holds and optional clock-change sync — plus, on integration-owned sites,
   supply-guard cuts and restores and the fallback schedule written when
   leaving Optimise; Optimise runs the full plan,
   including the supply guard, fallback charging schedule and supervised Axle
   export. Only an owner can change modes, from the ingress mode page or with
   `ha-spark mode set protect` or `ha-spark mode set optimise`, with the daemon
   running. Settings and agents cannot change it; standalone/dev mode changes
   are CLI-only.

## How it compares

[EMHASS](https://github.com/davidusb-geek/emhass) and
[Predbat](https://github.com/springfall2008/batpred) are mature projects and the
right choice for many households. ha-spark is for people with a battery and
solar panels who want to install an autopilot in an evening and read why it
made each decision, without configuring an optimization framework.

| | EMHASS | Predbat | ha-spark |
|---|---|---|---|
| Optimizes a plan | ✅ LP solver | ✅ | ✅ energy-balance planner ([why not LP](docs/adr/0002-auditable-over-optimal-planning.md)) |
| Actuates hardware itself | ❌ user wires automations | ✅ | ✅ with guard rails (SoC validity, read-back, failure isolation) |
| Setup effort | YAML + sensor templates + REST commands | YAML; docs assume HA/file-editing fluency | add-on + `ha-spark onboard` proposes entity mappings |
| Explains decisions in plain language | ❌ | ❌ | ✅ local LLM over the deterministic plan |
| Try-before-trust mode | ❌ | partial (read-only mode) | ✅ Observe mode + measured battery savings |
| Cloud dependence | none | none (paid cloud version exists) | none, by design |

## Non-goals

- **No cloud service.** ha-spark runs on your Home Assistant host, and no
  hosted version is planned.
- **No LLM-decided setpoints.** The language model explains and reports. It
  does not control hardware.
- **No fuzzy entity-name matching.** All control paths use exact `entity_id`s.

## Install as a Home Assistant add-on

1. In Home Assistant, go to **Settings → Add-ons → Add-on Store → ⋮ →
   Repositories** and add `https://github.com/Kylevdm/ha-spark`.
2. Install **ha-spark**. Home Assistant builds the image locally, so the first
   install takes a few minutes.
3. Start the add-on, which begins in Observe. Set your entity IDs and tariff
   with `ha-spark config` inside the add-on container; the **Configuration**
   tab holds only `log_level`.
4. For the plan sensors, add `https://github.com/Kylevdm/ha-spark` to HACS as a
   custom repository (type **Integration**), install **ha-spark**, and restart
   Home Assistant. Accept the discovered **ha-spark** integration under
   **Settings → Devices & services**.

The aim is a first Observe plan within 15 minutes of installing.
`ha-spark onboard` proposes entity mappings from your HA registry,
`ha-spark health` checks each connection, and Observe shows the first
overnight plan the same evening.

[`ha_spark_addon/DOCS.md`](ha_spark_addon/DOCS.md) has the full option
reference, the companion integration's entities, and the onboarding steps:
health check, load-history backfill, first plan, then an owner-requested mode
change. Upgrading to 0.47.0? The read-only API retired the shared agent
token: create an API client for each program that read it
([DOCS.md, API clients](ha_spark_addon/DOCS.md#api-clients-read-only)).

On a legacy, add-on-owned site a per-inverter driver controls battery
charging; set the `inverter` setting to `solis` (the default) or `alphaess`.
On a native Solis site the integration controls the inverter instead
([DOCS.md, Native Solis setup and authority
switch](ha_spark_addon/DOCS.md#native-solis-setup-and-authority-switch)).
On Solis, ha-spark also checks the configured power switch every minute. It
turns the switch off during an
Octopus dispatch or EV charging hold and back on only to release its own
verified hold. A car charging without fresh battery-direction evidence can
start a hold even inside the charge window. Clean shutdown in Optimise restores
the charge window but retains active holds; Protect and Observe write nothing
on shutdown. AlphaESS and multi-inverter sites stay in Observe, and a Solis
without a configured fallback current can enter Protect but not Optimise.
Disable any existing automations that write the same controls before entering
Protect or Optimise.
[`docs/adding-an-inverter.md`](docs/adding-an-inverter.md) describes the driver
contract and how to add another inverter, and
[`docs/adr/0003-ha-spark-owns-the-solis-inverter.md`](docs/adr/0003-ha-spark-owns-the-solis-inverter.md)
has the Solis handover procedure.

## Development

Requires Python 3.11+.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"           # add ",habits" for the ML load model

cp .env.example .env              # then set HA_URL and HA_TOKEN

# Quality gates: all three green before merge
ruff check . && mypy ha_spark && pytest -q
```

### Try it

```bash
python -m ha_spark health                # end-to-end doctor (exit 0/1/2)
python -m ha_spark states                # list entity states (via REST)
python -m ha_spark states --domain light # filter by domain
python -m ha_spark states --watch        # stream live changes over WebSocket
python -m ha_spark plan                  # print tonight's plan without applying it
python -m ha_spark ask "why is it charging to 80% tonight?"
```

Other commands: `onboard` (propose entity mappings), `generate-dashboard`,
`backfill-load` (import or derive load history), `import-csv` and
`pull-consumption` (load grid-import meter history for reconciliation in
`stats`), `stats`, `context`, `learn-factors`, `v2l`, `solis sync-clock`, `run`
(the daemon), `config`, `mode`, `readiness`, `inverter`, `pair`,
`export supervise`, `api-client`, `notify-test` and `repair-stats`;
`python -m ha_spark --help` lists every command. Environment variables and
`.env` (see `.env.example`) supply only bootstrap credentials
(`SUPERVISOR_TOKEN` in the add-on, or `HA_URL`/`HA_TOKEN` standalone),
`DB_PATH` and `LOG_LEVEL`; runtime settings live in
ha-spark's own store and are edited with `ha-spark config`.
