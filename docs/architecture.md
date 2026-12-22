# Architecture

ha-spark is two programs. The **add-on** plans: it reads Home Assistant, computes a charge plan every
half-hour and runs the web app. The **companion integration** runs inside Home Assistant: it holds the
site's topology and limits, shows the plan as entities and, on native Solis sites, writes the inverter.
On any one site, only one of the two may write hardware.

This page covers how the parts fit together. [`CONTEXT.md`](../CONTEXT.md) defines the terms, the
[ADRs](adr/) record why it is built this way, and module docstrings hold the detail.

## The parts

```mermaid
flowchart TB
    owner([Owner])
    clients([API clients])

    subgraph ha[Home Assistant]
        core[HA states, services<br/>and statistics]
        integration[Companion integration]
    end

    subgraph addon[ha-spark add-on]
        app[Web app]
        cli[CLI]
        daemon[Daemon: gather, plan, apply]
        nl[Plain-language answers]
        store[(Settings, authority<br/>and ledgers)]
    end

    suppliers[Octopus, Axle,<br/>Open-Meteo, NESO]
    ollama[Ollama]
    solcast[Solcast]
    native[Native Solis]
    legacy[Legacy Solis or AlphaESS]

    owner --> app
    owner --> cli
    owner --> integration
    app --> daemon
    cli --> daemon
    cli --> nl
    clients -- "read only, one token each" --> addon
    daemon <--> store
    daemon -- "REST and WebSocket" --> core
    daemon --> suppliers
    nl --> ollama
    integration -- "polls: reports state,<br/>fetches commands" --> daemon
    integration --> solcast
    integration -- "Modbus, integration-owned sites" --> native
    core -- "service calls, add-on-owned sites" --> legacy
```

The integration always opens the connection, polling the add-on about every 30 seconds over an
authenticated channel with a versioned contract. The add-on queues commands and the integration
fetches them, so the add-on never calls into the integration.

| Part | Code |
|---|---|
| Planner and everything on a timer | [`ha_spark/energy/`](../ha_spark/energy/) |
| Add-on hardware writes | [`ha_spark/devices/`](../ha_spark/devices/) |
| Web app, integration channel | [`ha_spark/api/`](../ha_spark/api/) |
| Read-only API and MCP server | [`ha_spark/agent/`](../ha_spark/agent/) |
| Plain-language answers | `ha_spark/copilot.py`, `router.py`, `intent_parser.py` |
| Companion integration | [`custom_components/ha_spark/`](../custom_components/ha_spark/) |
| Add-on packaging, user manual | [`ha_spark_addon/`](../ha_spark_addon/) |

## From readings to a write

The daemon wakes every minute and replans once per half-hour. Between replans, an add-on-owned site
still checks holds and the supply guard each minute. On an integration-owned site the integration runs
its own holds and guard, so they don't depend on the add-on being up.

```mermaid
sequenceDiagram
    participant S as Home Assistant and suppliers
    participant D as Add-on daemon
    participant P as Planner (no I/O)
    participant I as Integration
    participant H as Inverter

    D->>S: read SoC, load, solar, prices, events
    S-->>D: untrusted values, validated
    D->>P: inputs and config
    P-->>D: plan, with a reason for every line
    alt add-on-owned site
        D->>D: write gate: does the operating mode allow it?
        D->>H: write through Home Assistant
        H-->>D: read back
    else integration-owned site
        I->>D: fetch commands
        D-->>I: what the plan wants, stamped with its epoch
        I->>I: check mode, epoch, SoC trust and limits
        I->>H: write over Modbus
        H-->>I: read back
        I->>D: result
    end
```

The planner is a pure function, [`compute_plan`](../ha_spark/energy/planner.py), so any decision can be
replayed in a test. The scheduler, CLI and plain-language answers share one pipeline,
[`current_plan`](../ha_spark/energy/plan_run.py), so they can't describe a different plan from the one
applied. The read-only API serves the daemon's last plan and never computes one.

## Who may write

Two questions decide every hardware write.

**Which program owns the site?** The inverter transports in the site topology decide. If every inverter
is native, the integration owns it. Otherwise the add-on does. A change of owner takes effect only after
a durable handshake between the two, and nothing writes while it is pending
([ADR-0008](adr/0008-operating-mode-and-authority-lifecycle.md#amendment-2026-12-22-two-authority-owners)).

**What does the operating mode allow?** Observe previews the plan and writes nothing. Protect stops the
battery discharging into a car. Optimise runs the plan. The mode lives in the owning program's authority
store rather than in settings, and only the owner can change it
([ADR-0008](adr/0008-operating-mode-and-authority-lifecycle.md)). The exact permissions and exceptions
for each mode are in the [user manual](../ha_spark_addon/DOCS.md).

Each owner has one gate, checked when the write is decided and again immediately before it happens:

| | Add-on-owned site | Integration-owned site |
|---|---|---|
| Inverter | Legacy Solis, AlphaESS (Observe only) | Native Solis |
| Reaches it by | Home Assistant service calls | Its own Modbus connection |
| Gate | `WriteGate` in [`execution.py`](../ha_spark/devices/execution.py) | `NativeChargeBoundary` in [`native_write.py`](../custom_components/ha_spark/native_write.py) for charging; separate checked paths for the power switch and clock |

If authority is unknown or could not be saved, neither gate lets a plan write through. Losing a reading
makes ha-spark do less: an untrusted SoC, for example, blocks writes that depend on it.

## Where the language model sits

The language model explains a plan that already exists. It can also propose a household fact, such as
"we're away next week", which is validated before it is stored. It has no path to a hardware command, and
without Ollama a deterministic parser answers instead.
