import {html, useState, useEffect, useRef, useCallback}
    from "./vendor/htm-3.1.1-preact-standalone.module.js";
import {fallbackCauseSentence, modeWord, transitionSentence} from "./header.js";

// The Mode screen is a one-glance status deck: what is true now, what needs the
// owner, and the few requests this page may carry. Exact identifiers and codes
// live under Details. Nothing here writes except the existing POST requests.

const MODE_LINES = {
    observe: "Watches and plans, but writes nothing to hardware.",
    protect: "Stops the house battery feeding the car. Your charging schedules stay yours.",
    optimise: "Runs the full automatic plan, within every safety check.",
};

const CONFIRM = {
    protect: "Enable Protect? ha-spark will apply and release battery-to-car holds. "
        + "Your charging schedule remains yours; leaving Optimise first hands over the "
        + "fallback charging schedule.",
    optimise: "Enable Optimise? ha-spark will arm Axle export windows when configured. "
        + "Export remains supervised: a person must be present for preparation and verified "
        + "cleanup. Before enabling, disable any pre-existing automations or manual schedules "
        + "that write the same devices.",
};

const NATIVE_CHECK = "checked by the integration when requested";

function modeTitle(mode) {
    return mode === "authority_unknown" ? "Not known" : modeWord(mode);
}

function modeSummary(mode) {
    if (mode === "authority_unknown") {
        return "ha-spark does not know the site's operating mode, so it writes nothing to any device.";
    }
    return MODE_LINES[mode] ?? "The mode is not recognised, so ha-spark writes nothing.";
}

function requesterWords(kind) {
    if (kind === "cli") return "from the command line";
    if (kind === "ingress") return "from this page";
    if (kind === "system") return "by ha-spark itself";
    return "by an unrecorded requester";
}

function holdCause(cause) {
    if (cause === "ev") {
        return "The car is charging, so the battery is held to stop it feeding the car.";
    }
    if (cause === "dispatch") {
        return "An energy-supplier dispatch is running, so the battery is held to stop it "
            + "feeding the car.";
    }
    return "The battery is held for another reason.";
}

function transitionStateWords(state) {
    if (state === "pending") return "in progress";
    return "in an unrecognised state";
}

function actionWords(code) {
    const text = String(code).toLowerCase();
    if (text.includes("cancel_export")) return "Stopping the scheduled export did not finish.";
    if (text.includes("write_fallback")) return "The fallback charging schedule was not confirmed.";
    if (text.includes("release") && text.includes("hold")) return "A battery hold was not released.";
    if (text.includes("read-back") || text.includes("readback")) {
        return "A device did not confirm the change when read back.";
    }
    if (text.includes("fresh plan")) return "A fresh plan was not confirmed.";
    if (text.includes("hold")) return "A battery hold is still in place.";
    if (text.includes("evaluate_protection")) {
        return "Checking battery-to-car protection did not finish.";
    }
    return "A step in the change failed.";
}

const TIME = new Intl.DateTimeFormat("en-GB", {
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const DAY_KEY = new Intl.DateTimeFormat("en-CA", {
    year: "numeric", month: "2-digit", day: "2-digit",
});
const DAY_WORDS = new Intl.DateTimeFormat("en-GB", {day: "numeric", month: "short"});

function clock(iso) {
    if (!iso) return "";
    const value = new Date(iso);
    return Number.isNaN(value.getTime()) ? "" : TIME.format(value);
}

function dayKey(iso) {
    const parts = DAY_KEY.formatToParts(new Date(iso));
    const part = type => parts.find(entry => entry.type === type)?.value ?? "";
    return part("year") + "-" + part("month") + "-" + part("day");
}

function dayWord(iso, now) {
    const a = Date.parse(dayKey(iso) + "T12:00:00Z");
    const b = Date.parse(dayKey(now) + "T12:00:00Z");
    const days = Math.round((a - b) / 86400000);
    if (days === 0) return "today";
    if (days === -1) return "yesterday";
    if (days === 1) return "tomorrow";
    return "on " + DAY_WORDS.format(new Date(iso));
}

function when(iso, now) {
    if (!iso) return "a time that is not recorded";
    return clock(iso) + " " + dayWord(iso, now);
}

function atWords(iso, now) {
    if (!iso) return "at a time that is not recorded";
    return dayWord(iso, now) + " at " + clock(iso);
}

function windowWords(start, end, now) {
    if (!start || !end) return "a window that is not recorded";
    const tail = dayKey(start) === dayKey(end)
        ? clock(end)
        : clock(end) + " " + dayWord(end, now);
    return dayWord(start, now) + " from " + clock(start) + " to " + tail;
}

function deviceWords(ids) {
    const list = ids ?? [];
    if (!list.length) return "no inverter";
    if (list.length === 1) return list[0];
    return list.slice(0, -1).join(", ") + " and " + list[list.length - 1];
}

function sentences(lines) {
    return (lines ?? []).map(line => {
        const text = String(line).trim();
        return /[.!?…]$/.test(text) ? text : text + ".";
    }).join(" ");
}

function ownerSentence(view) {
    const owner = view.authority_owner === "integration"
        ? "The Home Assistant integration"
        : "The ha-spark add-on";
    if (view.mode === "authority_unknown") {
        return owner + "'s mode record cannot be read, so ha-spark writes nothing.";
    }
    return owner + " holds the mode and writes to the devices.";
}

function lastChange(view, now) {
    if (view.last_changed_at) {
        return "Last changed " + atWords(view.last_changed_at, now)
            + ", asked for " + requesterWords(view.requester_kind) + ".";
    }
    if (view.authority_owner === "integration") {
        return "When the mode last changed and who asked are not recorded on an "
            + "integration-owned site.";
    }
    return "The last change is not recorded.";
}

function stepsLeft(transition) {
    const steps = transition.steps?.length ?? 0;
    if (steps === 0) return "The last step is being checked.";
    if (steps === 1) return "One step is still to be verified.";
    return steps + " steps are still to be verified.";
}

function holdDevice(hold) {
    if (hold.device_id) return hold.device_id;
    return "the inverter";
}

function holdEnd(hold, now) {
    if (hold.trusted_end) {
        return "The hold ends at " + when(hold.trusted_end, now) + ", its last trusted end.";
    }
    if (hold.cause === "ev") {
        return "The hold ends after five fresh reports show the car is no longer charging.";
    }
    return "The hold has no trusted end, so fresh evidence has to clear it.";
}

function holdReadBack(hold) {
    return hold.confirmed
        ? "The inverter's power switch was read back Off."
        : "The switch has not confirmed Off yet.";
}

function manualLines(session, now) {
    const end = session.deadline
        ? "until " + when(session.deadline, now)
        : "until you resume it";
    const lines = ["Manual control is running " + end + ", then returns to "
        + modeTitle(session.return_to) + "."];
    lines.push(session.keep_protection
        ? "Battery-to-car protection stays on during the session."
        : "Battery-to-car protection is off during the session.");
    if (session.override_soc_trust) {
        lines.push("You allowed charge changes while the battery level is untrusted.");
    }
    return lines;
}

function supervisionSentence(supervision, now) {
    return "Export is supervised on " + supervision.inverter_id + " for the window "
        + windowWords(supervision.event?.start, supervision.event?.end, now)
        + ". It ends at " + when(supervision.ends_at, now) + ".";
}

function plannedExportLines(view, now) {
    const planned = view.planned_export;
    if (!planned) return ["No export event is planned right now."];
    const lines = ["An export window is planned " + windowWords(planned.start, planned.end, now)
        + " on " + deviceWords(planned.inverters) + "."];
    const supervisions = view.supervisions ?? [];
    if (view.authority_owner === "integration" && !supervisions.length) {
        lines.push("No supervision is active, so nothing exports unless an owner supervises it.");
    }
    return lines;
}

function failingActions(view) {
    return view.transition?.failing_actions?.length
        ? view.transition.failing_actions
        : (view.failing_actions ?? []);
}

function isUncheckedReport(report) {
    const reasons = report?.reasons ?? [];
    return report?.passed === false && reasons.length === 1
        && String(reasons[0]).toLowerCase() === NATIVE_CHECK;
}

function checkedWhenAsked(view) {
    const reports = Object.values(view.preconditions ?? {});
    return reports.length > 0 && reports.every(isUncheckedReport);
}

function checkLines(view, target) {
    if (checkedWhenAsked(view)) {
        return {state: "asked", lines: ["Checked by the integration when you ask."]};
    }
    const report = view.preconditions?.[target];
    if (!report) return {state: "unknown", lines: ["No check result is available."]};
    if (target === "observe" && report.passed) {
        return {state: "pass", lines: ["Observe always starts, and it writes nothing."]};
    }
    if (report.passed) return {state: "pass", lines: ["Checked and ready."]};
    return {
        state: "fail",
        lines: report.reasons?.length ? report.reasons : ["The check did not pass."],
    };
}

function requestStatus(view, target, daemonRunning, readOnly) {
    const current = view.mode === target;
    const unknown = view.mode === "authority_unknown";
    const busy = Boolean(view.transition);
    const blocked = current || !daemonRunning || readOnly
        || (target !== "observe" && (unknown || busy));
    let label = current ? "Current mode" : "Request " + modeTitle(target);
    if (unknown && target === "observe") label = "Confirm Observe";
    let note = "";
    if (current) {
        note = "This is the mode in force now.";
    } else if (busy && target !== "observe") {
        note = "A change is already in progress. Wait for it to finish.";
    } else if (unknown && target === "observe") {
        note = "Nothing is written until an owner confirms Observe.";
    } else if (unknown) {
        note = "Confirm Observe first.";
    }
    return {current, blocked, label, note};
}

function StatusAlert({tone, title, lines, children}) {
    return html`<article class="mode-alert" data-tone=${tone}>
        <p class="mode-alert-tag">${tone === "stop" ? "Action needed"
            : tone === "busy" ? "In progress"
                : tone === "warn" ? "Worth knowing" : "For information"}</p>
        <h3>${title}</h3>
        <ul class="mode-lines">
            ${lines.map((line, index) => html`<li key=${index}>${line}</li>`)}
        </ul>
        ${children}
    </article>`;
}

function Details({view, now}) {
    const supervisions = view.supervisions ?? [];
    const planned = view.planned_export;
    const exact = [];
    for (const hold of view.holds ?? []) {
        if (hold.trusted_end) {
            exact.push("Hold on " + holdDevice(hold) + " ends " + hold.trusted_end);
        }
    }
    if (view.manual_session?.deadline) {
        exact.push("Manual control ends " + view.manual_session.deadline);
    }
    for (const supervision of supervisions) {
        exact.push("Supervision " + supervision.id + " ends " + supervision.ends_at);
    }
    if (planned) {
        exact.push("Export window " + planned.start + " to " + planned.end);
    }
    const steps = view.transition?.steps ?? [];
    const failing = failingActions(view);
    return html`<details class="mode-details">
        <summary>Details</summary>
        <dl>
            <div><dt>Authority epoch</dt><dd>${view.epoch ?? "Not known"}</dd></div>
            <div><dt>Mode held by</dt><dd>${view.authority_owner === "integration"
                ? "The Home Assistant integration" : "The ha-spark add-on"}</dd></div>
            <div><dt>Store identity</dt><dd>${view.store_identity ?? "Not recorded"}</dd></div>
            <div><dt>Transition state</dt><dd>${view.transition
                ? transitionStateWords(view.transition_state ?? "pending")
                : "No change in progress"}</dd></div>
            <div><dt>Transition steps</dt><dd>${steps.length
                ? steps.join("; ") : "None"}</dd></div>
            <div><dt>Failing actions</dt><dd>${failing.length
                ? failing.join("; ") : "None"}</dd></div>
            <div><dt>Supervision id</dt><dd>${supervisions.length
                ? supervisions.map(item => item.id + " on " + item.inverter_id).join("; ")
                : "None"}</dd></div>
            ${planned ? html`<div><dt>Planned export id</dt><dd>${planned.id}</dd></div>` : null}
            <div><dt>Last change, exact time</dt><dd>${view.last_changed_at
                ?? "Not recorded"}</dd></div>
            <div><dt>Exact times</dt><dd>${exact.length
                ? exact.join("; ") : "No other exact times."}</dd></div>
            <div><dt>Requester</dt><dd>${requesterWords(view.requester_kind)}</dd></div>
        </dl>
    </details>`;
}

function EndButton({supervision, onEnd, disabled}) {
    return html`<button type="button" class="mode-danger" disabled=${disabled}
        onClick=${() => onEnd(supervision)}>End supervision…</button>`;
}

export function ModeScreen({health, refresh}) {
    const readOnly = health.configuration?.status === "configuration_repair";
    const daemonRunning = health.daemon === "running";
    const [view, setView] = useState(null);
    const [message, setMessage] = useState("Loading…");
    const [busy, setBusy] = useState(false);
    const [pending, setPending] = useState(null);
    const [reloadCount, setReloadCount] = useState(0);
    const [ratings, setRatings] = useState({});
    const dialog = useRef(null);
    const alive = useRef(true);

    useEffect(() => {
        alive.current = true;
        return () => { alive.current = false; };
    }, []);

    const readMode = useCallback(async () => {
        if (!daemonRunning) return health.authority ?? null;
        const response = await fetch("api/mode", {cache: "no-store"});
        if (!response.ok) throw new Error("status unavailable");
        const body = await response.json();
        // A status without preconditions can't back a request; treat it as a failed read.
        if (!body.preconditions && !readOnly && body.suspended !== "configuration_repair") {
            throw new Error("status incomplete");
        }
        return body;
    }, [daemonRunning, readOnly, health.authority]);

    useEffect(() => {
        let active = true;
        async function load() {
            if (!daemonRunning) {
                if (active) {
                    setView(health.authority ?? null);
                    setMessage("daemon not running");
                }
                return;
            }
            setView(null);
            setMessage("Loading…");
            try {
                const body = await readMode();
                if (active) {
                    setView(body);
                    setMessage("Review status before requesting a change.");
                }
            } catch {
                if (active) setMessage(
                    "Could not load current authority. Refresh before requesting a change.",
                );
            }
        }
        void load();
        return () => { active = false; };
        // health.authority is read for the daemon-not-running case only; a health
        // refresh must not remount or reload this screen.
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [daemonRunning, readOnly, reloadCount]);

    useEffect(() => {
        const node = dialog.current;
        if (!node) return;
        if (pending && !node.open) node.showModal();
        if (!pending && node.open) node.close();
    }, [pending]);

    useEffect(() => {
        const node = dialog.current;
        if (!node) return;
        const cancel = () => setPending(null);
        node.addEventListener("cancel", cancel);
        return () => node.removeEventListener("cancel", cancel);
    }, []);

    async function refreshView() {
        try {
            const body = await readMode();
            if (alive.current) setView(body);
        } catch {
            if (alive.current) setMessage(
                "Could not load current authority. Refresh before requesting a change.",
            );
        }
    }

    async function submit(request) {
        setBusy(true);
        setMessage("Waiting for the daemon…");
        try {
            const response = await fetch("api/mode", {
                method: "POST",
                headers: {"Content-Type": "application/json", "X-HA-Spark-Request": "mode"},
                body: JSON.stringify(request),
            });
            const body = await response.json();
            if (!alive.current) return;
            if (response.status === 409) {
                setMessage("Conflict: " + body.error
                    + ". Status reloaded. Review it and click again; nothing is retried automatically.");
            } else if (response.status === 504) {
                setMessage("Request queued; the outcome is not yet known. Reloading status.");
            } else if (!response.ok) {
                const lines = ["Refused: " + body.error];
                for (const reason of body.reasons || []) lines.push(reason);
                if (body.detail) lines.push(body.detail);
                setMessage(lines);
            } else {
                setMessage("Request accepted. Hardware state is shown by the transition and "
                    + "failures below.");
            }
        } catch {
            if (alive.current) setMessage(
                "Request outcome unknown. Reload status before deciding whether to try again.",
            );
        } finally {
            setBusy(false);
            if (alive.current) {
                await refreshView();
                void refresh();
            }
        }
    }

    async function submitExport(body, end = false) {
        setBusy(true);
        setMessage("Waiting for the daemon…");
        try {
            const response = await fetch(end ? "api/export/end" : "api/export/supervise", {
                method: "POST",
                headers: {"Content-Type": "application/json", "X-HA-Spark-Request": "export"},
                body: JSON.stringify(body),
            });
            const reply = await response.json();
            if (!alive.current) return;
            setMessage(response.ok
                ? "Supervision request accepted. Verify the record and device state below."
                : "Refused: " + reply.error);
        } catch {
            if (alive.current) setMessage(
                "Request outcome unknown. Reload status before trying again.",
            );
        } finally {
            setBusy(false);
            if (alive.current) {
                await refreshView();
                void refresh();
            }
        }
    }

    function choose(target) {
        if (!alive.current || busy || !view || !daemonRunning || readOnly) return;
        // Capture the epoch the owner saw, not a later refreshed value.
        const request = {
            target,
            expected_epoch: view.mode === "authority_unknown" ? null : view.epoch,
        };
        if (target === "observe") {
            void submit(request);
            return;
        }
        setPending({
            kind: "mode",
            request,
            title: "Switch to " + modeTitle(target) + "?",
            text: CONFIRM[target],
            confirmLabel: "Request " + modeTitle(target),
        });
    }

    function askEnd(supervision) {
        if (!alive.current || busy || !daemonRunning || readOnly) return;
        setPending({
            kind: "end",
            supervision,
            title: "End supervision?",
            text: "End the supervision on " + supervision.inverter_id + "? ha-spark will "
                + "stop the export and check the battery stops exporting. The export window "
                + "ends at " + clock(supervision.ends_at) + " "
                + dayWord(supervision.ends_at, new Date().toISOString())
                + "; ending now does not wait for it. Nothing is shown as done until a "
                + "read-back confirms it.",
            confirmLabel: "End supervision",
        });
    }

    function confirmDialog() {
        const choice = pending;
        setPending(null);
        if (!choice) return;
        if (choice.kind === "mode") {
            void submit(choice.request);
        } else {
            void submitExport({supervision_id: choice.supervision.id}, true);
        }
    }

    function armExport(planned) {
        if (busy || !daemonRunning || readOnly) return;
        const values = {};
        for (const inverter of planned.inverters || []) {
            values[inverter] = Number(ratings[inverter] ?? "");
        }
        void submitExport({event: planned.id, ratings_w: values});
    }

    function reloadStatus() {
        setReloadCount(count => count + 1);
        void refresh();
    }

    const now = new Date().toISOString();
    if (!view) {
        return html`<section class="mode-screen" aria-label="Site operating mode">
            <p class="mode-kicker">Site operating mode</p>
            <h1>Mode</h1>
            <p>Home Assistant administrators only. Settings and agents cannot change authority.</p>
            <p class="mode-notice" role="status" aria-live="polite">${message}</p>
            <button type="button" onClick=${reloadStatus} disabled=${busy}>Refresh status</button>
        </section>`;
    }

    const fallback = view.fallback ?? {active: false, causes: []};
    const holds = view.holds ?? [];
    const supervisions = view.supervisions ?? [];
    const planned = view.planned_export;
    const failing = failingActions(view);
    const showRequests = !readOnly;
    const requestTargets = view.mode === "authority_unknown"
        ? ["observe"] : ["observe", "protect", "optimise"];

    return html`<section class="mode-screen" aria-label="Site operating mode">
        <div class="mode-deck">
            <div class="mode-main">
                <header class="mode-hero">
                    <p class="mode-kicker">Site operating mode</p>
                    <h1 class="mode-title" id="mode-title">${modeTitle(view.mode)}</h1>
                    <p class="mode-lede">${modeSummary(view.mode)}</p>
                    <p class="mode-meta">${ownerSentence(view)} ${lastChange(view, now)}</p>
                    <p class="mode-note">Home Assistant administrators only. Settings and agents
                        cannot change authority.</p>
                </header>

                <p class="mode-notice" role="status" aria-live="polite">
                    ${Array.isArray(message)
                        ? html`<span>${message[0]}</span>
                            <ul class="mode-lines">${message.slice(1).map((line, index) => html`
                                <li key=${index}>${line}</li>`)}</ul>`
                        : message}
                </p>

                <div class="mode-alerts">
                    ${view.mode === "authority_unknown" ? html`<${StatusAlert}
                        tone="stop" title="Nothing is being written"
                        lines=${[modeSummary("authority_unknown"),
                            "Only Observe can be confirmed."]}/>` : null}
                    ${view.save_failed ? html`<${StatusAlert}
                        tone="stop" title="The mode record did not save"
                        lines=${["Writes are blocked until the record saves."]}/>` : null}
                    ${view.transition ? html`<${StatusAlert}
                        tone="busy" title=${transitionSentence(view)}
                        lines=${[stepsLeft(view.transition), ...failing.map(actionWords)]}/>`
                        : failing.length ? html`<${StatusAlert}
                            tone="stop" title="A step failed"
                            lines=${failing.map(actionWords)}/>` : null}
                    ${fallback.active ? html`<${StatusAlert}
                        tone="warn" title="Fallback charging is in force"
                        lines=${[
                            ...(fallback.causes ?? []).map(fallbackCauseSentence),
                            "It stays in force until every cause has cleared and a fresh plan "
                                + "has been applied and read back.",
                        ]}/>` : null}
                    ${view.manual_session ? html`<${StatusAlert}
                        tone="info" title="Manual control"
                        lines=${[
                            ...manualLines(view.manual_session, now),
                            "Starting or ending manual control from this page comes in a later version.",
                        ]}/>` : null}
                </div>

                <section class="mode-section" aria-labelledby="mode-holds">
                    <h2 id="mode-holds">Holds and causes</h2>
                    ${holds.length ? html`<div class="mode-alerts">${holds.map((hold, index) => html`
                        <article class="mode-alert" data-tone="warn" key=${index}>
                            <p class="mode-alert-tag">Worth knowing</p>
                            <h3>Battery held on ${holdDevice(hold)}</h3>
                            <ul class="mode-lines">
                                <li>${holdCause(hold.cause)}</li>
                                <li>${holdEnd(hold, now)}</li>
                                <li>${holdReadBack(hold)}</li>
                            </ul>
                        </article>`)}</div>`
                        : html`<p>No battery hold is in place.</p>`}
                </section>

                <section class="mode-section" aria-labelledby="mode-export">
                    <h2 id="mode-export">Planned export</h2>
                    <ul class="mode-lines">
                        ${plannedExportLines(view, now).map((line, index) => html`
                            <li key=${index}>${line}</li>`)}
                    </ul>
                    ${planned && view.mode === "optimise" ? html`<form class="mode-arm"
                            onSubmit=${event => { event.preventDefault(); armExport(planned); }}>
                        <p>Export is supervised only. Be present for preparation and verified
                            cleanup; keep an abort path ready and check the battery stops
                            exporting afterwards. Confirm each inverter's rated AC output.</p>
                        ${(planned.inverters || []).map(inverter => html`<label key=${inverter}>
                            <span>${inverter} rated output (W)</span>
                            <input type="number" min="1" step="1" value=${ratings[inverter] ?? ""}
                                onInput=${event => setRatings(current => ({
                                    ...current, [inverter]: event.currentTarget.value,
                                }))}/>
                        </label>`)}
                        <button type="submit" disabled=${busy || !daemonRunning || readOnly}>Arm
                            supervised export</button>
                    </form>` : null}
                </section>

                <section class="mode-section" aria-labelledby="mode-supervisions">
                    <h2 id="mode-supervisions">Active supervisions</h2>
                    ${supervisions.length ? html`<div class="mode-supervisions">
                        ${supervisions.map(supervision => html`<article class="mode-supervision"
                                key=${supervision.id}>
                            <p>${supervisionSentence(supervision, now)}</p>
                            <${EndButton} supervision=${supervision} onEnd=${askEnd}
                                disabled=${busy || !daemonRunning || readOnly}/>
                        </article>`)}
                    </div>` : html`<p>${view.authority_owner === "integration"
                        ? "None active. Nothing exports while no supervision exists."
                        : "Supervisions apply to integration-owned sites only."}</p>`}
                </section>

                <${Details} view=${view} now=${now}/>
            </div>

            ${showRequests ? html`<aside class="mode-rail" aria-label="Change the operating mode">
                <h2>Change mode</h2>
                <p class="mode-rail-mode">${modeTitle(view.mode)}</p>
                <p class="mode-note">${view.transition
                    ? transitionSentence(view) : "No change is in progress."}</p>
                <div class="mode-requests">
                    ${requestTargets.map(target => {
                        const request = requestStatus(view, target, daemonRunning, readOnly);
                        const check = checkLines(view, target);
                        return html`<div class="mode-request" key=${target}>
                            <button type="button" disabled=${request.blocked || busy}
                                onClick=${() => choose(target)}>${request.label}</button>
                            ${request.note ? html`<small>${request.note}</small>` : null}
                            ${check.state === "fail" ? html`<ul class="mode-lines mode-check">
                                ${check.lines.map((line, index) => html`<li key=${index}>${line}</li>`)}
                            </ul>` : html`<small class="mode-check">${sentences(check.lines)}</small>`}
                        </div>`;
                    })}
                </div>
                <p class="mode-note">These are checked again when you ask.</p>
                <button type="button" class="mode-quiet" onClick=${reloadStatus}
                    disabled=${busy}>Refresh status</button>
                ${checkedWhenAsked(view) ? html`<p class="mode-note">The integration checks
                    entry when you ask; a failed check is reported after the request.</p>` : null}
            </aside>` : null}
        </div>

        <dialog ref=${dialog} aria-labelledby="confirm-title">
            <h2 id="confirm-title">${pending?.title ?? "Confirm change"}</h2>
            <p>${pending?.text ?? ""}</p>
            <div class="mode-dialog-actions">
                <button type="button" class="mode-primary" onClick=${confirmDialog}
                    disabled=${busy}>${pending?.confirmLabel ?? "Confirm"}</button>
                <button type="button" class="mode-quiet"
                    onClick=${() => setPending(null)}>Cancel</button>
            </div>
        </dialog>
    </section>`;
}
