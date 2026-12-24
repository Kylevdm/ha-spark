// Owner-only Settings screen. The server owns configuration revisions and repair results.
import {html, useEffect, useState} from "./vendor/htm-3.1.1-preact-standalone.module.js";
import {ApiClientsPage, apiClientsGist, useApiClients} from "./api_clients.js";
import {formatDate, formatDateTime, utcToHousehold} from "./dates.js";
import {FactsPage, factsGist, useFacts} from "./facts.js";
import {SECTIONS} from "./settings_fields.js";
import {SettingsSection, sectionGist} from "./settings_section.js";

// The last run as one sentence; tolerant of a missing or malformed timestamp.
export function repairSummary(run, {format, now} = {}) {
    if (run == null) return "Never run.";
    if (run.status === "running") return "Running.";
    const at = formatDateTime(run.started_at, format, now) || "unknown time";
    if (run.status === "failed") return `Last run ${at}: failed.`;
    return `Last run ${at}: checked ${run.checked_days ?? 0} days, ` +
        `fixed ${run.fixed_slots ?? 0} slots, ${run.still_gaps ?? 0} still gaps.`;
}

const POLL_MS = 10000;

const PULL_RESULTS = {
    up_to_date: ["Up to date", "Stored readings are already up to date."],
    not_due: ["Not due", "Pulled less than a minute ago."],
    awaiting_publication: ["Waiting", "Octopus has not published yesterday’s readings yet."],
    request_failed: ["Failed", "Octopus did not answer. Stored readings are unchanged."],
    invalid_payload: ["Failed", "Octopus sent invalid readings. Stored readings are unchanged."],
    offsite_next_url: ["Failed", "Octopus returned an unexpected link. Stored readings are unchanged."],
    store_unavailable: ["Failed", "Could not save or read meter history."],
};
const METER_UNAVAILABLE = "Meter history unavailable";
const PULL_UNKNOWN = "Outcome unknown, reload before trying again";
// Keep an unconfirmed press blocked even when the owner leaves Settings and returns.
let pullUnknown = "";
let pendingPull = null;

function pullSummary(history, at) {
    if (history.running) {
        const start = history.outcome === "started" && at(history.last_attempt);
        return ["Running", `${start ? `Started ${start}. ` : ""}You can leave this page.`];
    }
    if (!history.configured) {
        return ["Not configured", "Fill in your meter details in Settings → Data sources."];
    }
    const press = history.last_press;
    const latestPress = press && (!history.last_attempt || Date.parse(press.at) >= Date.parse(history.last_attempt));
    const outcome = latestPress ? press.outcome : history.outcome;
    if (history.interrupted) {
        const when = at(history.last_attempt);
        const result = latestPress && Object.hasOwn(PULL_RESULTS, outcome) ? ` ${PULL_RESULTS[outcome][1]}` : "";
        return ["Interrupted", `${when ? `${when}: ` : ""}The pull did not finish.${result}`];
    }
    if (outcome === "ok") {
        const success = at(history.last_success);
        return ["Up to date", success ? `Last pull worked, ${success}.` : "Last pull worked."];
    }
    if (Object.hasOwn(PULL_RESULTS, outcome)) {
        const [status, note] = PULL_RESULTS[outcome];
        const when = at(latestPress ? press.at : history.last_attempt);
        return [status, when ? `${when}: ${note}` : note];
    }
    return ["Not yet pulled", "No pull result yet."];
}

function MeterPull({dates}) {
    const [history, setHistory] = useState(null);
    const [unavailable, setUnavailable] = useState(false);
    const [message, setMessage] = useState("");
    const [busy, setBusy] = useState(false);
    const [refresh, setRefresh] = useState(0);

    useEffect(() => {
        const controller = new AbortController();
        let timer;
        async function load() {
            try {
                if (pendingPull) await pendingPull;
                if (controller.signal.aborted) return;
                const response = await fetch("api/meter-history", {
                    cache: "no-store", signal: controller.signal,
                });
                if (!response.ok) throw new Error(METER_UNAVAILABLE);
                const payload = await response.json();
                if (controller.signal.aborted) return;
                setHistory(payload);
                setUnavailable(false);
                if (payload.running) timer = setTimeout(() => {
                    setMessage("");
                    setRefresh(n => n + 1);
                }, POLL_MS);
            } catch {
                if (!controller.signal.aborted) setUnavailable(true);
            } finally {
                if (!controller.signal.aborted) setBusy(false);
            }
        }
        void load();
        return () => {
            controller.abort();
            clearTimeout(timer);
        };
    }, [refresh]);

    async function startPull() {
        if (busy || pendingPull || pullUnknown || unavailable || !history?.configured || history.running) return;
        setBusy(true);
        setMessage("");
        pendingPull = (async () => {
            const deadline = AbortSignal.timeout(15000);
            let timedOut = false;
            try {
                const response = await fetch("api/meter-history/pull", {
                    method: "POST", redirect: "error", signal: deadline,
                    headers: {"Content-Type": "application/json", "X-HA-Spark-Request": "meter_pull"},
                    body: "{}",
                });
                if (response.status === 409) setMessage("A pull is already running");
                else if (response.status === 503) {
                    setUnavailable(true);
                    setBusy(false);
                    return;
                } else if (response.status !== 202) {
                    timedOut = response.status === 408 || response.status === 504;
                    throw new Error(PULL_UNKNOWN);
                }
                setRefresh(n => n + 1);
            } catch {
                pullUnknown = `${timedOut || deadline.aborted ? "The request timed out. " : ""}${PULL_UNKNOWN}`;
                setBusy(false);
            } finally {
                pendingPull = null;
            }
        })();
        await pendingPull;
    }

    const local = instant => utcToHousehold(instant, dates.timeZone);
    const at = instant => formatDateTime(local(instant), dates.format, dates.now);
    const date = instant => formatDate(local(instant), dates.format, dates.now);
    const [status, note] = pullUnknown ? ["Unknown", pullUnknown]
        : unavailable ? ["Unavailable", METER_UNAVAILABLE]
        : history ? pullSummary(history, at) : ["Loading", "Checking meter history…"];
    const first = date(history?.first_start), last = date(history?.latest_start);
    const running = !unavailable && history?.running;
    return html`<section class="mode-card meter-pull">
        <div role="status">
            <div class="meter-pull-heading"><h3>Octopus readings</h3>
                <span class="meter-pull-chip" data-status=${status}>${status}</span></div>
            ${message ? html`<p>${message}</p>` : null}
            <p>${note}</p>
        </div>
        ${history && !unavailable ? html`<p class="mode-note">${first && last
            ? `Stored: ${first} to ${last}` : "No readings stored yet"}</p>` : null}
        <button type="button" disabled=${busy || running || unavailable || !!pullUnknown || !history?.configured}
            onClick=${startPull}>${running ? "Pulling…" : busy ? "Checking…" : "Pull now"}</button>
        <p class="mode-note">ha-spark also pulls by itself when new readings are due.</p>
    </section>`;
}

function MeterHistory({dates}) {
    const [run, setRun] = useState(null);
    const [failed, setFailed] = useState(false);
    const [message, setMessage] = useState("");
    const [busy, setBusy] = useState(false);
    const [retry, setRetry] = useState(0);

    useEffect(() => {
        const controller = new AbortController();
        let timer = null;
        async function load() {
            try {
                const response = await fetch("api/statistics/repair", {
                    cache: "no-store", signal: controller.signal,
                });
                if (!response.ok) throw new Error("repair status unavailable");
                const payload = await response.json();
                if (controller.signal.aborted) return;
                setRun(payload.last_run);
                setFailed(false);
                if (payload.last_run?.status === "running") {
                    timer = setTimeout(() => setRetry(retry + 1), POLL_MS);
                }
            } catch {
                if (!controller.signal.aborted) setFailed(true);
            }
        }
        void load();
        return () => {
            controller.abort();
            if (timer) clearTimeout(timer);
        };
    }, [retry]);

    async function startRepair() {
        if (busy || run?.status === "running") return;
        setBusy(true);
        setMessage("Starting…");
        try {
            const response = await fetch("api/statistics/repair", {
                method: "POST",
                headers: {"Content-Type": "application/json", "X-HA-Spark-Request": "repair_stats"},
            });
            if (response.status === 409) {
                setMessage("A repair is already running; this page follows its progress.");
            } else if (response.status === 202) {
                setMessage("Repair started. It runs in the background; this section updates as it goes.");
            } else {
                setMessage("Repair request refused. Reload and try again.");
            }
        } catch {
            setMessage("Repair request outcome unknown. Reload before deciding whether to try again.");
        } finally {
            setBusy(false);
            setRetry(retry + 1);
        }
    }

    return html`<section class="mode-card">
        <h3>Statistics data</h3>
        <p role="status" aria-live="polite">${message}</p>
        <p>${failed ? "Last repair: unavailable." : repairSummary(run, dates)}</p>
        <button type="button" disabled=${busy || run?.status === "running"}
            onClick=${startRepair}>Repair data</button>
        <p>Re-checks all stored energy-ledger history against the plausibility rule, clears
            rejected slots and gaps, and re-fills them from Home Assistant statistics
            (five-minute where retained, hourly otherwise). Values that pass are never touched;
            one run at a time; it writes only the stored statistics, never hardware. The CLI
            equivalent is <code>ha-spark repair-stats</code>.</p>
    </section>`;
}

function SettingsMenu({dates, config, onConfig}) {
    const [page, setPage] = useState(null);
    const [saving, setSaving] = useState(false);
    const facts = useFacts();
    const apiClients = useApiClients();
    const section = SECTIONS.find(({id}) => id === page);
    const busy = facts.busy || saving;
    // Until a section is chosen, the open section is Household facts (#1086): its facts
    // are already loaded for the list, and settings.css hides it below 48rem. Resizing
    // changes only CSS, so a mounted section is never remounted.
    const open = page ?? "facts";
    const rows = {
        facts: ["Household facts", factsGist(facts.data, dates.format)],
        ...Object.fromEntries(SECTIONS.map(section => [section.id, [section.title, sectionGist(section, config)]])),
        apiClients: ["API clients", apiClientsGist(apiClients.data, apiClients.loading)],
        meter: ["Meter history", "Repair data"],
    };
    return html`<section><h1>Settings</h1>
        <div class=${page ? "settings-split has-page" : "settings-split"}>
            <div class="settings-menu" role="group" aria-label="All settings">
                ${Object.entries(rows).map(([key, [title, gist]]) => html`<button key=${key}
                    type="button" aria-current=${open === key ? "page" : null}
                    disabled=${busy} onClick=${() => setPage(key)}>
                    <span><strong>${title}</strong><small>${gist}</small></span>
                </button>`)}
            </div>
            <div class="settings-detail">
                ${page ? html`<button class="settings-back" type="button" disabled=${busy}
                    onClick=${() => setPage(null)}>‹ All settings</button>` : null}
                <h2>${rows[open][0]}</h2>
                ${open === "facts" ? html`<${FactsPage} facts=${facts} format=${dates.format}/>` : null}
                ${section ? html`<${SettingsSection} key=${page} section=${section}
                    config=${config} onConfig=${onConfig} onBusy=${setSaving}/>` : null}
                ${open === "apiClients" ? html`<${ApiClientsPage} list=${apiClients}
                    dates=${dates} onBusy=${setSaving}/>` : null}
                ${open === "meter" ? html`<${MeterPull} dates=${dates}/><${MeterHistory} dates=${dates}/>` : null}
            </div>
        </div>
    </section>`;
}

export function SettingsScreen({repair, dates, config, onConfig}) {
    if (repair) return html`<section><h1>Settings</h1><p>Configuration needs repair. Import a valid
        configuration with the CLI: <code>ha-spark config import FILE</code>.</p></section>`;
    return html`<${SettingsMenu} dates=${dates} config=${config} onConfig=${onConfig}/>`;
}
