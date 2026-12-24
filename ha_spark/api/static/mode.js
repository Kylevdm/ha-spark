import {html, useEffect, useRef, useState} from "./vendor/htm-3.1.1-preact-standalone.module.js";
import {formatDate, formatDateTime, utcToHousehold} from "./dates.js";
import {fallbackSentence, headerStatus, modeWord, transitionSentence} from "./header.js";

const TARGETS = ["observe", "protect", "optimise"];
const MODE_DESCRIPTION = {
    observe: "Previews plans without making automatic changes to hardware.",
    protect: "Keeps the house battery from feeding the car while you control the charging schedule.",
    optimise: "Runs the automatic energy plan within the safety checks and confirmed limits.",
};
const CONFIRM_MODE = {
    protect: "Enable Protect? ha-spark will apply and release battery-to-car holds. Your charging "
        + "schedule remains yours; leaving Optimise first hands over the fallback charging schedule.",
    optimise: "Enable Optimise? ha-spark will arm Axle export windows when configured. Export remains "
        + "supervised: a person must be present for preparation and verified cleanup. "
        + "Before enabling, disable any pre-existing automations or manual schedules that write "
        + "the same devices.",
};
const MORNING = "until_tomorrow";
const MANUAL_DURATIONS = {
    one_hour: "One hour", [MORNING]: "Until the morning time", until_resumed: "Until resumed",
};
const MANUAL_REASONS = {
    integration_update_required: "Update the Home Assistant integration to preview this end time.",
    deadline_unknown: "The household clock or end time is not available. Choose another duration or try again later.",
};
const CONFIRM_END = "End this export supervision? Check that the battery stops exporting afterwards.";
const READ_FAILED = "Could not load current authority. Refresh before requesting a change.";
const REPAIR = "configuration_repair";

const HOLD_CAUSES = new Map([
    ["ev", "Car charging"], ["dispatch", "Energy supplier dispatch"], ["other", "Other cause"],
]);
export function supervisionProvenanceWords(provenance) {
    if (provenance === "manual") return "Made by hand. Someone must stay with it.";
    if (provenance === "automatic") return "Automatic (Export during events).";
    return "ha-spark can't tell how this was made. Stay with it as if made by hand.";
}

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

const WAITS_ON_HOLD = "Waiting to release a battery hold: the last attempt didn't work. ha-spark"
    + " keeps trying, but only once the car has stopped charging or the dispatch has ended. To try once"
    + " now, request Observe again. The battery can then feed the car.";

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
    // Only the integration retries a failed release under a stricter rule than the owner's (#1042).
    const waitsOnHold = !unknown && native && view.transition?.target === "observe"
        && steps[0] === "release_holds" && failures.includes("release_holds");
    return {
        mode,
        waiting: waitsOnHold ? WAITS_ON_HOLD : null,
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
    return html`<div class="mode-export-form">
        <h3>Supervise this export</h3>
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
    </div>`;
}

function StatusDeck({view, deck, supervisions, readOnly, disabled, arm, end, dates, startManual, choose}) {
    const native = view.authority_owner === "integration";
    const manual = native && view.manual_session;
    const planned = view.planned_export;
    const {notices} = headerStatus({authority: {save_failed: view.save_failed}, operating_mode: view.mode});
    return html`<div class="mode-deck">
        <section class="mode-current">
            <h2><span class="mode-note">Operating mode:</span> ${deck.mode}</h2>
            <p>${deck.transition ?? (manual ? "Paused while you have manual control."
                : deck.transitionState === "None" ? "No change in progress."
                : `Transition state: ${deck.transitionState.toLowerCase()}.`)}</p>
            ${deck.waiting ? html`<p>${deck.waiting}</p>` : null}
            <p>${deck.fallback}</p>
            ${notices.map(note => html`<p key=${note}>${note}</p>`)}
            ${deck.failures.length ? html`<p>Some actions could not be verified. See Details.</p>` : null}
            <p class="mode-note">Authority owner: ${native ? "Home Assistant integration" : "ha-spark add-on"}.</p>
            <p class="mode-note">${view.last_changed_at && !native
                ? `Last change: ${when(view.last_changed_at, dates)} · Requester: ${deck.requester}.`
                : `Requester: ${deck.requester}.`}</p>
            ${native && !manual && !readOnly && (view.mode === "protect" || view.mode === "optimise")
                ? html`<button type="button" class="mode-wide" disabled=${disabled} onClick=${startManual}>
                    Take manual control…</button>` : null}
            ${native && !manual && view.mode === "observe"
                ? html`<p>Manual control needs Protect or Optimise</p>` : null}
        </section>
        ${manual ? html`<section class="mode-card mode-manual-active">
            <h2>You have manual control</h2>
            <ol class="mode-timeline">
                <li class="mode-timeline-current"><strong>You took control</strong></li>
                <li class="mode-timeline-current"><strong>Now</strong><span>The inverter is yours.
                    Battery-to-car protection ${manual.keep_protection ? "stays on" : "is off"} during the session.</span></li>
                <li><strong>${manual.deadline
                    ? when(utcToHousehold(manual.deadline, dates?.timeZone), dates)
                    : "Until you resume"}</strong>
                    <span>Returns to ${modeWord(manual.return_to)}</span></li>
            </ol>
            ${manual.override_soc_trust ? html`<p>Charge edits are allowed while SoC is untrusted.</p>` : null}
            <button type="button" class="mode-wide mode-primary" disabled=${disabled} onClick=${() => choose("resume")}>
                Resume automatic control now</button>
        </section>` : null}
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
            ${planned && view.mode === "optimise" && !readOnly ? html`<${ArmExport}
                event=${planned} disabled=${disabled} onArm=${arm}/>` : null}
        </section>
        ${native ? html`<section class="mode-card">
            <h2>Active supervisions</h2>
            ${supervisions.length ? html`<ul role="list" class="mode-supervisions">${supervisions.map(item => html`
                <li key=${item.inverter_id}>
                    <h3>${item.inverter_id}</h3>
                    <p>Export event: ${windowWords(item.event?.start, item.event?.end, dates)}.</p>
                    <p>Supervision ends at ${when(item.ends_at, dates)}.</p>
                    <p>${supervisionProvenanceWords(item.provenance)}</p>
                    <button type="button" disabled=${disabled} onClick=${() => end(item)}>
                        End supervision</button>
                </li>`)}</ul>` : html`<p>${deck.mode === "Unknown"
                    ? "Supervision state is unknown." : "No active supervisions."}</p>`}
        </section>` : null}
    </div>`;
}

function EntryChecks({view, checks, disabled, choose}) {
    const unknown = view.mode === "authority_unknown";
    const manual = view.authority_owner === "integration" && view.manual_session;
    return html`<section class="mode-card mode-rail" aria-labelledby="mode-change">
        <h2 id="mode-change">Change operating mode</h2>
        <p class="mode-note">Entry preconditions (checked again when requested)</p>
        ${checks.map(({target, result, reasons}) => html`<div class="mode-check" key=${target}>
            <h3>${modeWord(target)}${!manual && view.mode === target
                ? html` <span class="mode-in-force">In force</span>` : null}</h3>
            <p>${MODE_DESCRIPTION[target]}</p>
            <p class="mode-note">${result}</p>
            ${reasons.length ? html`<ul>${reasons.map((reason, index) => html`<li key=${index}>${reason}</li>`)}</ul>` : null}
            ${manual && manual.return_to === target ? html`<p>Returns here when manual control ends.</p>`
                : !unknown || target === "observe" ? html`<button type="button" disabled=${disabled}
                    onClick=${() => choose(target)}>${unknown ? "Confirm Observe" : manual
                        ? target === "observe" ? "Stop and go to Observe" : `Return to ${modeWord(target)} instead`
                        : `Request ${modeWord(target)}`}</button>` : null}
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

function manualEnd(preview) {
    if (preview.duration === "until_resumed") return "I resume";
    if (preview.duration === "one_hour") return preview.local_time ? `about ${preview.local_time}` : null;
    return `${preview.local_time} ${preview.day}`;
}

function useManualPreview(choice) {
    const [result, setResult] = useState(null);
    useEffect(() => {
        if (!choice) return;
        const controller = new AbortController();
        async function load() {
            try {
                const response = await fetch(`api/mode/manual-preview?duration=${choice.duration}`,
                    {cache: "no-store", signal: controller.signal});
                if (!response.ok) throw new Error("preview unavailable");
                const preview = await response.json();
                if (preview.duration !== choice.duration || (choice.duration === MORNING
                    && !preview.reason && (!preview.local_time || !preview.day
                        || !Number.isFinite(Date.parse(preview.deadline))))) throw new Error("invalid preview");
                if (!controller.signal.aborted) setResult({choice, preview});
            } catch {
                if (!controller.signal.aborted) setResult({choice, failed: true});
            }
        }
        void load();
        return () => controller.abort();
    }, [choice]);

    return result?.choice === choice ? result : null;
}

function ManualSheet({draft, dates, disabled, submit, cancel}) {
    const dialog = useRef(null);
    const [choice, setChoice] = useState({duration: MORNING});
    const [morningChoice, setMorningChoice] = useState(choice);
    const [keepProtection, setKeepProtection] = useState(true);
    useEffect(() => {
        const modal = dialog.current;
        modal.showModal();
        return () => modal.close();
    }, []);
    // The morning label needs its own read, even when the owner chooses another duration.
    const morning = useManualPreview(morningChoice);
    const other = useManualPreview(choice.duration === MORNING ? null : choice);
    const current = choice.duration === MORNING ? morning : other;
    const morningEnd = morning?.preview && !morning.preview.reason ? manualEnd(morning.preview) : null;
    const preview = current?.preview;
    const ready = preview && !preview.reason;
    const end = ready ? manualEnd(preview) : null;
    const localDate = value => formatDate(value?.local_date, dates?.format, dates?.now);
    const date = ready ? localDate(preview) : null;
    const label = !ready ? "Take control" : choice.old ? `Confirm new end: ${end}`
        : end ? `Take control until ${end}` : "Take control for one hour";

    function select(next) {
        setChoice(next);
        if (next.duration === MORNING) setMorningChoice(next);
    }

    async function confirm() {
        if (disabled || !ready) return;
        const body = {...draft.body, duration: preview.duration, keep_protection: keepProtection};
        if (preview.duration === MORNING) body.expected_deadline = preview.deadline;
        const changed = await submit({...draft, body});
        if (changed) select({...choice, old: preview});
        else if (changed === false) cancel();
    }

    return html`<dialog class="mode-dialog mode-manual-sheet" ref=${dialog} aria-labelledby="manual-title"
        onCancel=${event => { event.preventDefault(); if (!disabled) cancel(); }}>
        <h2 id="manual-title">Take manual control</h2>
        ${choice.old ? html`<div class="header-notice" role="alert">
            <strong>The end time changed. Manual control has not started.</strong>
            <p>You were shown <s>${manualEnd(choice.old)}, ${localDate(choice.old)}</s>.
                ${ready ? html` It is now <strong>${end}, ${date}</strong>.` : null}</p>
        </div>` : null}
        <div class="mode-duration" role="group" aria-label="Duration">
            ${Object.entries(MANUAL_DURATIONS).map(([duration, name]) => html`<button key=${duration}
                type="button" aria-pressed=${choice.duration === duration} disabled=${disabled}
                onClick=${() => select({duration, old: duration === choice.duration ? choice.old : null})}>
                ${duration === MORNING && morningEnd ? `Until ${morningEnd}` : name}
            </button>`)}
        </div>
        <ol class="mode-timeline">
            <li class="mode-timeline-current"><strong>Now</strong>
                <span>The plan stops. You set the inverter yourself.</span></li>
            <li aria-live="polite"><strong>${ready ? (preview.duration === "until_resumed"
                ? "When you press Resume" : end ?? "In one hour")
                : current ? "End time unavailable" : "Loading preview…"}</strong>
                ${date ? html`<span>${date} · ${preview.zone}</span>` : null}
                ${current && !ready ? html`<span>${Object.hasOwn(MANUAL_REASONS, preview?.reason)
                    ? MANUAL_REASONS[preview.reason] : "Could not load the preview. Choose a duration to try again."}</span>` : null}
            </li>
            <li><strong>Then</strong><span>ha-spark checks conditions and returns to ${draft.returnTo}.</span></li>
        </ol>
        <label><input type="checkbox" checked=${keepProtection} disabled=${disabled}
            onChange=${event => setKeepProtection(event.currentTarget.checked)}/> Keep car protection on</label>
        <button type="button" class="mode-wide mode-primary" disabled=${disabled || !ready} onClick=${confirm}>
            ${disabled ? "Waiting for the daemon…" : label}</button>
        <button type="button" class="mode-wide" disabled=${disabled} autoFocus onClick=${cancel}>Cancel</button>
    </dialog>`;
}

function modeReply(response, body) {
    if (response.status === 409) return {
        text: `Conflict: ${body.error}. Nothing is retried automatically.`,
        reloadedText: `Conflict: ${body.error}. Status reloaded. Review it and click again; nothing is retried automatically.`,
    };
    if (response.status === 504) return {
        text: "Request queued; the outcome is not yet known.",
        reloadedText: "Request queued; the outcome is not yet known. Reloading status.",
    };
    if (!response.ok) return {text: "Refused: " + body.error, reasons: list(body.reasons), detail: body.detail};
    return {text: "Request accepted. Hardware state is shown by the transition and failures below."};
}

export function Mode({health, healthFailed, refresh, dates}) {
    const daemonRunning = health.daemon === "running";
    const repair = health.configuration?.status === REPAIR;
    // Keep the POST outcome even when a health change drops the old read and confirmations.
    const [outcome, setOutcome] = useState(null);
    const [reloaded, setReloaded] = useState(null);
    return html`<${ModePanel} key=${`${daemonRunning}:${repair}`} ...${{
        health, healthFailed, refresh, daemonRunning, repair, dates, outcome, setOutcome, reloaded, setReloaded,
    }}/>`;
}

function ModePanel({health, healthFailed, refresh, daemonRunning, repair, dates,
    outcome, setOutcome, reloaded, setReloaded}) {
    const [view, setView] = useState(null);
    const [busy, setBusy] = useState(false);
    const [pending, setPending] = useState(null);
    const [manualDraft, setManualDraft] = useState(null);
    const [message, setMessage] = useState({text: "Loading…"});
    // The ref takes the lock before a rerender and invalidates old handlers as
    // soon as a read starts. Only the displayed view can originate a request.
    const state = useRef({active: true, locked: false, view: null}).current;
    const readOnly = repair || view?.suspended === REPAIR;
    const displayed = healthFailed ? null : daemonRunning ? view : health.authority;
    const disabled = busy || healthFailed || reloaded === false || !daemonRunning || !view || readOnly;
    const notice = outcome ?? message;

    async function read({afterRequest = false} = {}) {
        state.view = null;
        setView(null);
        if (!daemonRunning) return false;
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
                return true;
            }
        } catch {
            if (state.active) {
                setPending(null);
                if (!afterRequest) setMessage({text: READ_FAILED});
            }
        }
        return false;
    }

    async function reload(updateHealth = false) {
        if (!state.active || state.locked) return;
        state.locked = true;
        setBusy(true);
        setMessage({text: "Loading…"});
        if (outcome && updateHealth) setReloaded(null);
        const loaded = await read();
        if (state.active && updateHealth) {
            const healthy = await refresh();
            if (outcome) setReloaded(loaded && healthy);
        } else if (state.active && outcome && loaded && !healthFailed) {
            // A health gate change replaces the panel and requires a fresh mode read.
            setReloaded(true);
        }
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
        return state.active && !state.locked && !healthFailed && reloaded !== false
            && daemonRunning && !repair && current
            && current.suspended !== REPAIR && (current.mode !== "authority_unknown"
                || (request.kind === "mode" && request.body.target === "observe"));
    }

    async function submit(request) {
        if (!allowed(request)) return;
        state.locked = true;
        setBusy(true);
        setOutcome({text: "Waiting for the daemon…"});
        setReloaded(null);
        let deadlineChanged = false;
        let refreshed = false;
        try {
            const response = await fetch(request.path, {
                method: "POST",
                headers: {"Content-Type": "application/json", "X-HA-Spark-Request": request.kind},
                body: JSON.stringify(request.body),
            });
            const body = await response.json();
            deadlineChanged = request.body.target === "manual" && response.status === 409
                && body.error === "deadline_changed";
            if (state.active) setOutcome(request.kind === "mode" ? modeReply(response, body) : {
                text: response.ok
                    ? "Supervision request accepted. Verify the record and device state below."
                    : "Refused: " + body.error,
            });
        } catch {
            if (state.active) setOutcome({text: request.kind === "mode"
                ? "Request outcome unknown. Reload status before deciding whether to try again."
                : "Request outcome unknown. Reload status before trying again."});
        } finally {
            if (state.active) {
                const loaded = await read({afterRequest: true});
                const healthy = state.active && await refresh();
                refreshed = loaded && healthy;
                setReloaded(refreshed);
                if (state.active) {
                    state.locked = false;
                    setBusy(false);
                }
            }
        }
        return deadlineChanged && refreshed && state.active && canStartManual(state.view);
    }

    function canStartManual(current) {
        return current?.authority_owner === "integration" && !current.manual_session
            && (current.mode === "protect" || current.mode === "optimise");
    }

    function startManual() {
        if (view !== state.view || pending || !canStartManual(view)) return;
        const request = {kind: "mode", path: "api/mode",
            body: {target: "manual", expected_epoch: view.epoch}, returnTo: modeWord(view.mode)};
        if (allowed(request)) setManualDraft(request);
    }

    function choose(target) {
        if (!view || view !== state.view || pending) return;
        // Keep the epoch from the view the owner clicked, even if a new read
        // completes before the owner confirms. Never rewrite or retry this body.
        const request = {kind: "mode", path: "api/mode", body: {target,
            expected_epoch: view.mode === "authority_unknown" ? null : view.epoch}};
        if (!allowed(request)) return;
        if (target === "observe") void submit(request);
        else setPending({...request, text: target === "resume"
            ? "Resume automatic control now? ha-spark checks current conditions first."
            : view.authority_owner === "integration" && view.manual_session
                ? `Return to ${modeWord(target)} instead when manual control ends?`
                : CONFIRM_MODE[target]});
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

    const deck = displayed ? modeDeck(displayed, dates) : null;
    const supervisions = list(displayed?.supervisions);
    return html`<section class="mode-screen">
        <h1>Mode</h1>
        <p class="mode-note">Home Assistant administrators only. Settings and agents cannot change authority.</p>
        <div class="mode-feedback">
            <div>
                <div class="mode-status" role="status" aria-live="polite">
                    ${outcome || daemonRunning ? (reloaded && notice.reloadedText) || notice.text : "daemon not running"}
                    ${notice.reasons?.length ? html`<ul>${notice.reasons.map((reason, index) =>
                        html`<li key=${index}>${reason}</li>`)}</ul>` : null}
                    ${notice.detail ? html`<p>${notice.detail}</p>` : null}
                </div>
                <div aria-live="polite">${reloaded === false ? html`
                    <p class="header-notice">Status could not be reloaded</p>` : null}</div>
                ${outcome && !daemonRunning ? html`<p class="header-notice">daemon not running</p>` : null}
                ${readOnly ? html`<p class="header-notice">Configuration needs repair: protection and optimisation are
                    suspended until a valid configuration is imported.</p>` : null}
            </div>
            <button type="button" disabled=${busy} onClick=${() => reload(true)}>Refresh status</button>
        </div>
        <div class="mode-content">
            ${displayed ? html`<div class="mode-layout">
                <${StatusDeck} view=${displayed} deck=${deck} supervisions=${supervisions}
                    readOnly=${readOnly} disabled=${disabled} arm=${arm}
                    end=${end} dates=${dates} startManual=${startManual} choose=${choose}/>
                ${!readOnly && displayed.preconditions ? html`<${EntryChecks}
                    view=${displayed} checks=${deck.checks} disabled=${disabled} choose=${choose}/>` : null}
            </div>
            <${Details} view=${displayed} deck=${deck} supervisions=${supervisions}/>` : null}
        </div>
        ${manualDraft ? html`<${ManualSheet} draft=${manualDraft} dates=${dates} disabled=${disabled}
            submit=${submit} cancel=${() => setManualDraft(null)}/>` : null}
        <${Confirmation} pending=${pending} disabled=${disabled || !view} confirm=${confirm}
            cancel=${() => setPending(null)}/>
    </section>`;
}
