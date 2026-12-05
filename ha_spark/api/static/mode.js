import {html, useEffect, useRef, useState} from "./vendor/htm-3.1.1-preact-standalone.module.js";
import {formatDateTime} from "./dates.js";
import {fallbackSentence, headerStatus, modeWord, transitionSentence} from "./header.js";

const TARGETS = ["observe", "protect", "optimise"];
const CONFIRM_MODE = {
    protect: "Enable Protect? ha-spark will apply and release battery-to-car holds. Your charging "
        + "schedule remains yours; leaving Optimise first hands over the fallback charging schedule.",
    optimise: "Enable Optimise? ha-spark will arm Axle export windows when configured. Export remains "
        + "supervised: a person must be present for preparation and verified cleanup. "
        + "Before enabling, disable any pre-existing automations or manual schedules that write "
        + "the same devices.",
};
const CONFIRM_END = "End this export supervision? Check that the battery stops exporting afterwards.";
const READ_FAILED = "Could not load current authority. Refresh before requesting a change.";
const REPAIR = "configuration_repair";

const HOLD_CAUSES = new Map([
    ["ev", "Car charging"], ["dispatch", "Energy supplier dispatch"], ["other", "Other cause"],
]);
export const REQUESTERS = new Map([
    ["cli", "command line"], ["ingress", "Home Assistant"], ["system", "ha-spark"], ["other", "other"],
    ["unknown", "unknown"],
]);
const TRANSITION_STATES = new Map([
    ["pending", "In progress"], [null, "None"], ["other", "Other state"],
]);
const word = (table, code) => table.get(code) ?? table.get("other");
const list = value => Array.isArray(value) ? value : [];
function when(instant, {format, now} = {}) {
    const label = formatDateTime(instant, format, now);
    if (!label || !Number.isFinite(Date.parse(instant))) return "time not recorded";
    const offset = instant.match(/(?:Z|[+-]\d\d:\d\d)$/)?.[0];
    return `${label}${offset === "Z" || offset === "+00:00" ? " UTC" : offset ? ` ${offset}` : ""}`;
}

function windowWords(start, end, dates) {
    return Date.parse(start) <= Date.parse(end) ? `${when(start, dates)} – ${when(end, dates)}`
        : "window not recorded";
}

// Legacy failures are action lines, not validated codes. Don't echo an unfamiliar
// line (it may contain a device reference). Keep known codes and fixed lines in Details.
const STEPS = new Set([
    "cancel_export", "write_fallback", "release_holds", "commit_observe",
    "verify_fresh_plan", "evaluate_protection",
]);
const FIXED_FAILURES = new Set([
    "[FAILED] hold request not confirmed by read-back", "[FAILED] hold records remain unreleased",
    "[FAILED] no validated charging handover", "[FAILED] unsupported handover step",
    "[FAILED] charging handover not verified", "[FAILED] handover step failed",
    "[FAILED] fresh plan apply not verified", "[FAILED] fresh plan run failed",
]);

export function modeDeck(view, dates) {
    const mode = modeWord(view.mode);
    const unknown = mode === "Unknown";
    const native = view.authority_owner === "integration";
    const pending = view.transition != null || view.transition_state === "pending";
    const state = view.transition_state === undefined && pending ? "pending" : view.transition_state;
    const transitionKnown = !unknown && (view.transition !== undefined || state != null
        || view.transition_target != null);
    const steps = list(view.transition?.steps).map(code => STEPS.has(code) ? code : "Other step");
    const failures = list(view.failing_actions ?? view.transition?.failing_actions).map(code =>
        STEPS.has(code) || (!native && FIXED_FAILURES.has(code)) ? code : "Other action not verified");
    const holds = list(view.holds);
    return {
        mode,
        transition: transitionKnown ? transitionSentence(view) : null,
        transitionState: transitionKnown ? word(TRANSITION_STATES, state ?? null) : "Unknown",
        fallback: unknown || typeof view.fallback?.active !== "boolean"
            ? "Fallback state is unknown." : fallbackSentence(view.fallback) ?? "Fallback off",
        holds: unknown || !Array.isArray(view.holds) ? null : holds.map(hold => ({
            cause: word(HOLD_CAUSES, hold.cause),
            end: hold.trusted_end ? `Trusted end: ${when(hold.trusted_end, dates)}.` : "No timed end recorded.",
            confirmation: hold.confirmed === true ? "Confirmed." : "Not confirmed.",
        })),
        requester: view.requester_kind == null ? "unknown" : word(REQUESTERS, view.requester_kind),
        checks: TARGETS.map(target => {
            if (native) return {target, result: "checked by the integration when you ask", reasons: []};
            const report = view.preconditions?.[target];
            return {target, result: report?.passed ? "passed" : "not met", reasons: list(report?.reasons)};
        }),
        steps, failures,
        holdDevices: holds.map(hold => hold.device_id).filter(Boolean),
    };
}

function Details({view, deck, supervisions}) {
    return html`<details class="mode-card mode-details">
        <summary>Details</summary>
        <dl>
            <dt>Authority epoch</dt><dd>${view.epoch ?? "Unknown"}</dd>
            ${view.store_identity ? html`<dt>Store identity</dt><dd>${view.store_identity}</dd>` : null}
            <dt>Transition state</dt><dd>${deck.transitionState}</dd>
            ${deck.steps.length ? html`<dt>Transition steps</dt><dd>${deck.steps.join("; ")}</dd>` : null}
            ${deck.failures.length ? html`<dt>Failing actions</dt><dd>${deck.failures.join("; ")}</dd>` : null}
            ${deck.holdDevices.length ? html`<dt>Hold device IDs</dt><dd>${deck.holdDevices.join(", ")}</dd>` : null}
            ${view.planned_export ? html`<dt>Planned export ID</dt><dd>${view.planned_export.id}</dd>` : null}
            ${supervisions.length ? html`<dt>Supervision IDs</dt><dd><ul>${supervisions.map(item =>
                html`<li key=${item.inverter_id}>${item.inverter_id}: ${item.id}</li>`)}</ul></dd>` : null}
        </dl>
    </details>`;
}

function ArmExport({event, disabled, onArm}) {
    const form = useRef(null);
    return html`<section class="mode-card">
        <h2>Supervise this export</h2>
        <p>Export is supervised only. Be present for preparation and verified cleanup; keep an
            abort path (End supervision) ready and check the battery stops exporting afterwards.
            Confirm each inverter's rated AC output.</p>
        <form ref=${form} onSubmit=${e => e.preventDefault()}>
            ${list(event.inverters).map(inverter => html`<label key=${inverter}>
                ${inverter} rated output (W)
                <input name=${inverter} type="number" min="1" step="1" disabled=${disabled}/>
            </label>`)}
            <button type="button" disabled=${disabled} onClick=${() => onArm({event: event.id,
                ratings_w: Object.fromEntries([...new FormData(form.current)].map(
                    ([inverter, value]) => [inverter, Number(value)])),
            })}>Arm supervised export</button>
        </form>
    </section>`;
}

function StatusDeck({view, readOnly, disabled, arm, end, dates}) {
    const deck = modeDeck(view, dates);
    const native = view.authority_owner === "integration";
    const manual = view.manual_session;
    const planned = view.planned_export;
    const supervisions = list(view.supervisions);
    const {notices} = headerStatus({authority: {save_failed: view.save_failed}, operating_mode: view.mode});
    return html`<div class="mode-deck">
        <section class="mode-card mode-current">
            <h2>Operating mode: ${deck.mode}</h2>
            <p>${deck.transition ?? (deck.transitionState === "None" ? "No change in progress."
                : `Transition state: ${deck.transitionState.toLowerCase()}.`)}</p>
            <p>${deck.fallback}</p>
            ${notices.map(note => html`<p key=${note}>${note}</p>`)}
            ${deck.failures.length ? html`<p>Some actions could not be verified. See Details.</p>` : null}
            <p class="mode-note">Authority owner: ${native ? "Home Assistant integration" : "ha-spark add-on"}.</p>
            <p class="mode-note">${view.last_changed_at && !native
                ? `Last change: ${when(view.last_changed_at, dates)} · Requester: ${deck.requester}.`
                : `Requester: ${deck.requester}.`}</p>
        </section>
        <section class="mode-card">
            <h2>Battery holds</h2>
            ${deck.holds === null ? html`<p>Hold state is unknown.</p>` : deck.holds.length
                ? html`<ul>${deck.holds.map((hold, index) => html`<li key=${index}>
                    <strong>${hold.cause}.</strong> ${hold.end} ${hold.confirmation}
                </li>`)}</ul>` : html`<p>No active holds.</p>`}
        </section>
        <section class="mode-card">
            <h2>Planned export</h2>
            ${planned ? html`<p>${windowWords(planned.start, planned.end, dates)}${
                list(planned.inverters).length ? ` · ${planned.inverters.join(", ")}` : ""}</p>`
                : html`<p>No export event is planned.</p>`}
        </section>
        ${native ? html`<section class="mode-card">
            <h2>Active supervisions</h2>
            ${supervisions.length ? html`<ul role="list" class="mode-supervisions">${supervisions.map(item => html`
                <li key=${item.inverter_id}>
                    <h3>${item.inverter_id}</h3>
                    <p>Export event: ${windowWords(item.event?.start, item.event?.end, dates)}.</p>
                    <p>Supervision ends at ${when(item.ends_at, dates)}.</p>
                    <button type="button" disabled=${disabled} onClick=${() => end(item)}>
                        End supervision</button>
                </li>`)}</ul>` : html`<p>${deck.mode === "Unknown"
                    ? "Supervision state is unknown." : "No active supervisions."}</p>`}
        </section>` : null}
        ${manual ? html`<section class="mode-card">
            <h2>Manual control</h2>
            <p>Manual control is active ${manual.deadline ? `until ${when(manual.deadline, dates)}`
                : "until you resume automatic control"}. Return mode: ${modeWord(manual.return_to)}.</p>
            <p>Battery-to-car protection ${manual.keep_protection ? "stays on" : "is off"} during the session.</p>
            ${manual.override_soc_trust ? html`<p>Charge edits are allowed while SoC is untrusted.</p>` : null}
        </section>` : null}
        ${planned && view.mode === "optimise" && !readOnly ? html`<${ArmExport}
            event=${planned} disabled=${disabled} onArm=${arm}/>` : null}
        <${Details} view=${view} deck=${deck} supervisions=${supervisions}/>
    </div>`;
}

function EntryChecks({view, disabled, choose}) {
    const {checks} = modeDeck(view);
    const unknown = view.mode === "authority_unknown";
    return html`<section class="mode-card mode-rail" aria-labelledby="mode-change">
        <h2 id="mode-change">Change operating mode</h2>
        <p class="mode-note">Entry preconditions (checked again when requested)</p>
        ${checks.map(({target, result, reasons}) => html`<div class="mode-check" key=${target}>
            <h3>${modeWord(target)}</h3>
            <p>${result}</p>
            ${reasons.length ? html`<ul>${reasons.map((reason, index) => html`<li key=${index}>${reason}</li>`)}</ul>` : null}
            ${!unknown || target === "observe" ? html`<button type="button" disabled=${disabled}
                onClick=${() => choose(target)}>${unknown ? "Confirm Observe" : `Request ${modeWord(target)}`}</button>` : null}
        </div>`)}
    </section>`;
}

function Confirmation({pending, disabled, confirm, cancel}) {
    const dialog = useRef(null);
    useEffect(() => {
        if (!pending) return;
        const modal = dialog.current;
        modal.showModal();
        return () => modal.close();
    }, [pending]);
    const end = pending?.kind === "export";
    return html`<dialog class="mode-dialog" ref=${dialog} aria-labelledby="confirm-title"
        onCancel=${event => { event.preventDefault(); cancel(); }}>
        <h2 id="confirm-title">${end ? "End supervision" : "Confirm operating mode"}</h2>
        <p>${pending?.text}</p>
        <button type="button" disabled=${disabled} onClick=${confirm}>
            ${end ? "Confirm end supervision" : "Confirm change"}</button>
        <button type="button" autoFocus onClick=${cancel}>Cancel</button>
    </dialog>`;
}

function modeReply(response, body) {
    if (response.status === 409) return {text: "Conflict: " + body.error
        + ". Status reloaded. Review it and click again; nothing is retried automatically."};
    if (response.status === 504) return {text: "Request queued; the outcome is not yet known. Reloading status."};
    if (!response.ok) return {text: "Refused: " + body.error, reasons: list(body.reasons), detail: body.detail};
    return {text: "Request accepted. Hardware state is shown by the transition and failures below."};
}

export function Mode({health, refresh, dates}) {
    const daemonRunning = health.daemon === "running";
    const repair = health.configuration?.status === REPAIR;
    // Drop the old read and any pending confirmation when these gates change.
    return html`<${ModePanel} key=${`${daemonRunning}:${repair}`} ...${{health, refresh, daemonRunning, repair, dates}}/>`;
}

function ModePanel({health, refresh, daemonRunning, repair, dates}) {
    const [view, setView] = useState(null);
    const [busy, setBusy] = useState(false);
    const [pending, setPending] = useState(null);
    const [message, setMessage] = useState({text: "Loading…"});
    // The ref takes the lock before a rerender and invalidates old handlers as
    // soon as a read starts. Only the displayed view can originate a request.
    const state = useRef({active: true, locked: false, view: null}).current;
    const readOnly = repair || view?.suspended === REPAIR;
    const displayed = daemonRunning ? view : health.authority;
    const disabled = busy || !daemonRunning || readOnly;

    async function read() {
        state.view = null;
        setView(null);
        if (!daemonRunning) return;
        try {
            const response = await fetch("api/mode", {cache: "no-store"});
            if (!response.ok) throw new Error("status unavailable");
            const body = await response.json();
            if (!body.preconditions && !repair && body.suspended !== REPAIR) {
                throw new Error("status incomplete");
            }
            if (state.active) {
                if (body.suspended === REPAIR || body.mode === "authority_unknown") setPending(null);
                state.view = body;
                setView(body);
            }
        } catch {
            if (state.active) {
                setPending(null);
                setMessage({text: READ_FAILED});
            }
        }
    }

    async function reload(updateHealth = false) {
        if (!state.active || state.locked) return;
        state.locked = true;
        setBusy(true);
        setMessage({text: "Loading…"});
        await read();
        if (state.active && updateHealth) await refresh();
        if (state.active) {
            if (state.view) setMessage({text: "Review status before requesting a change."});
            state.locked = false;
            setBusy(false);
        }
    }

    useEffect(() => {
        state.active = true;
        void reload();
        return () => { state.active = false; };
    }, []);

    function allowed(request) {
        const current = state.view;
        return state.active && !state.locked && daemonRunning && !repair && current
            && current.suspended !== REPAIR && (current.mode !== "authority_unknown"
                || (request.kind === "mode" && request.body.target === "observe"));
    }

    async function submit(request) {
        if (!allowed(request)) return;
        state.locked = true;
        setBusy(true);
        setMessage({text: "Waiting for the daemon…"});
        try {
            const response = await fetch(request.path, {
                method: "POST",
                headers: {"Content-Type": "application/json", "X-HA-Spark-Request": request.kind},
                body: JSON.stringify(request.body),
            });
            const body = await response.json();
            if (state.active) setMessage(request.kind === "mode" ? modeReply(response, body) : {
                text: response.ok
                    ? "Supervision request accepted. Verify the record and device state below."
                    : "Refused: " + body.error,
            });
        } catch {
            if (state.active) setMessage({text: request.kind === "mode"
                ? "Request outcome unknown. Reload status before deciding whether to try again."
                : "Request outcome unknown. Reload status before trying again."});
        } finally {
            if (state.active) {
                await read();
                if (state.active) await refresh();
                if (state.active) {
                    state.locked = false;
                    setBusy(false);
                }
            }
        }
    }

    function choose(target) {
        if (!view || view !== state.view || pending) return;
        // Keep the epoch from the view the owner clicked, even if a new read
        // completes before the owner confirms. Never rewrite or retry this body.
        const request = {kind: "mode", path: "api/mode", body: {target,
            expected_epoch: view.mode === "authority_unknown" ? null : view.epoch}};
        if (!allowed(request)) return;
        if (target === "observe") void submit(request);
        else setPending({...request, text: CONFIRM_MODE[target]});
    }

    function arm(body) {
        if (view === state.view && !pending) void submit({kind: "export", path: "api/export/supervise", body});
    }

    function end(item) {
        const request = {kind: "export", path: "api/export/end", body: {supervision_id: item.id}};
        if (view === state.view && !pending && allowed(request)) setPending({...request, text: CONFIRM_END});
    }

    function confirm() {
        if (!pending || !allowed(pending)) return;
        setPending(null);
        void submit(pending);
    }

    return html`<section class="mode-screen">
        <h1>Site operating mode</h1>
        <p class="mode-note">Home Assistant administrators only. Settings and agents cannot change authority.</p>
        <div class="mode-status" role="status" aria-live="polite">
            ${daemonRunning ? message.text : "daemon not running"}
            ${message.reasons?.length ? html`<ul>${message.reasons.map((reason, index) =>
                html`<li key=${index}>${reason}</li>`)}</ul>` : null}
            ${message.detail ? html`<p>${message.detail}</p>` : null}
        </div>
        <button type="button" disabled=${busy} onClick=${() => reload(true)}>Refresh status</button>
        ${readOnly ? html`<p>Configuration needs repair: protection and optimisation are
            suspended until a valid configuration is imported.</p>` : null}
        ${displayed ? html`<div class="mode-layout">
            <${StatusDeck} view=${displayed} readOnly=${readOnly} disabled=${disabled} arm=${arm} end=${end} dates=${dates}/>
            ${!readOnly && displayed.preconditions ? html`<${EntryChecks}
                view=${displayed} disabled=${disabled} choose=${choose}/>` : null}
        </div>` : null}
        <${Confirmation} pending=${pending} disabled=${disabled || !view} confirm=${confirm}
            cancel=${() => setPending(null)}/>
    </section>`;
}
