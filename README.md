<h1 align="center"><img src="ha_spark_addon/logo.png" alt="ha-spark" width="360"></h1>

Local-first energy autopilot for Home Assistant.

ha-spark plans when your home battery charges and discharges. It forecasts solar
generation and household load, works out how much to buy at the cheap overnight
rate, and programs the inverter. You don't write template sensors, automations or
YAML. A deterministic planner makes every decision and gives a reason for each
one. A language model can explain the plan but can't control hardware.

It runs as a Home Assistant add-on (HAOS or Supervised), with a companion
integration from HACS. It is for homes with a battery and solar, on fixed,
dynamic or Octopus Intelligent tariffs. Every install starts in Observe, which
shows the plan and writes nothing to your hardware.

[Install](#install-as-a-home-assistant-add-on) ·
[User manual](ha_spark_addon/DOCS.md) ·
[Architecture](docs/architecture.md) ·
[Changelog](ha_spark_addon/CHANGELOG.md)

## What it does

- **Plans every half-hour** from your load history, solar forecast, tariff and
  battery, holding energy back for what's coming.
- **Shows its reasons.** The web app's Home, Plan and Activity screens say what it
  is doing, why, and what the battery saved. `ha-spark ask` answers in plain language.
- **Keeps the battery out of the car.** It holds the battery while an EV charges
  or during an Octopus dispatch ([limits](ha_spark_addon/DOCS.md#hold-evidence)).
- **Buys cheap and free daytime energy** on native Solis sites: booked Octopus
  Happy Hours, Free Electricity Sessions and low dynamic prices
  ([details](ha_spark_addon/DOCS.md#daytime-cheap-and-free-charging)).
- **Exports for paid grid events** through [Axle](#axle-export-events), under your
  supervision.
- **Protects the supply.** It cuts charging when the house nears its supply limit,
  and stops trusting a battery reading that disagrees with measured power.

### Supported inverters

| Inverter | Control |
|---|---|
| Solis, native (recommended) | Full, over the integration's own Modbus connection ([setup](ha_spark_addon/DOCS.md#native-solis-setup-and-authority-switch)) |
| Solis, through Home Assistant's Modbus | Planning, holds, overnight charging and supervised export; no daytime purchases |
| AlphaESS | Observe only |

One inverter, one battery bank and one grid connection is the supported setup.
[Adding an inverter](docs/adding-an-inverter.md) describes the driver contract.

## Operating modes

| Mode | What ha-spark does |
|---|---|
| **Observe** | Plans and shows what it would do. Writes nothing on its own. |
| **Protect** | Stops the battery discharging into the car. You keep your own charging schedule. |
| **Optimise** | Runs the full plan. |

Only you can change the mode, from the app's Mode screen or with `ha-spark mode`.
Settings, API clients and the language model can't. The
[user manual](ha_spark_addon/DOCS.md#operating-mode) covers exactly what each
mode may write.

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

The first paid event ran end to end on real hardware on 2026-10-05, with nobody
entering the window by hand or intervening
([evidence log](https://github.com/Kylevdm/ha-spark/issues/134)).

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

Export runs only in Optimise. On native Solis sites you supervise each event, or
turn on **Export during events** to supervise them automatically
([ADR-0013](docs/adr/0013-durable-opt-in-is-owner-export-supervision.md)). On native
sites a tripwire stops the export after two grid readings in a row more than 200 W
over the site's export limit ([how it works](ha_spark_addon/DOCS.md#native-supervised-export)).

Nobody needs to be present for an export that **Export during events** supervises, but
if Home Assistant or the integration stops while an export window is set, the inverter
repeats that export every day until the window is cleared.
[Read what to check](ha_spark_addon/DOCS.md#export-during-events) before you turn it on.
Stay with every other export and follow the [runbook](docs/runbooks/supervised-axle-export.md).
That includes a legacy Solis site, which
[doesn't ask before each event](ha_spark_addon/DOCS.md#paid-export-on-legacy-solis) once you
set it to export Axle events.

## Design rules

The add-on plans and the integration connects it to Home Assistant. Each site has
exactly one of the two allowed to write hardware.
[Architecture](docs/architecture.md) has the diagrams.

- **The planner decides; a language model only explains.** The model never sets a
  battery setpoint and can't issue a hardware command. It runs on your own Ollama
  server, and a deterministic parser answers when that is unreachable.
- **A pure planner.** `compute_plan` takes inputs and config, returns a plan, and
  does no I/O. Every plan line comes from a reservation, a price or a named owner
  setting, so a test can replay any decision
  ([why not an LP solver](docs/adr/0002-auditable-over-optimal-planning.md)).
- **Gated writes.** The operating mode decides what may be written. ha-spark checks
  it again immediately before each write, then reads the value back.
- **Untrusted inputs.** Home Assistant states, supplier data and model replies are
  validated before use. ha-spark plans without a bad one.
- **Tests.** Ruff, strict mypy and over 6,000 tests must pass before every merge.
  The integration has its own suite against a real Home Assistant, plus hassfest
  and HACS validation.
- **Written decisions.** Each architecture decision has an [ADR](docs/adr/README.md), and
  [`CONTEXT.md`](CONTEXT.md) defines the domain terms.

### What it connects to

There is no ha-spark cloud service or subscription. Apart from Home Assistant, it
contacts only what you use: your Ollama server, Open-Meteo (weather for the
optional load model), NESO (grid carbon, if you pick a region), Solcast, Octopus and Axle.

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
2. Install and start **ha-spark**. Home Assistant builds the image locally, so the
   first install takes a few minutes. It starts in Observe.
3. Add the same URL to HACS as a custom repository (type **Integration**), install
   **ha-spark** and restart Home Assistant. Accept the discovered integration under
   **Settings → Devices & services**.
4. Set your entities and tariff: `ha-spark onboard` in the add-on container proposes
   them from your Home Assistant registry. Then open the web app for your first plan.

The [user manual](ha_spark_addon/DOCS.md#first-plan) has the full steps. Before you
leave Observe, turn off any automation that writes the same inverter controls.

## Road to v1.0.0

One release remains before the first release candidate: a weekly balancing charge
(0.52.0). Chat follows 1.0, in 1.1.0. 1.0.0 ships once the
[release gate](docs/releasing.md#v100-release-gate) is confirmed on real hardware.
Open work is in the [milestones](https://github.com/Kylevdm/ha-spark/milestones).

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
