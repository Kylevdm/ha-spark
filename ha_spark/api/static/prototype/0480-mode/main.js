// Throwaway prototype for the 0.48.0 Mode screen (readable rewrite + End
// supervision). Three structural variants share one fixture set and one set of
// wording rules. No fetch, no writes, no storage: every action is a stub.

import {html, render, useState, useEffect}
    from "../../vendor/htm-3.1.1-preact-standalone.module.js";
import {STATES, STATE_ORDER} from "./fixtures.js";

const VARIANTS = {
    A: {name: "One-glance status deck"},
    B: {name: "Status report with a control rail"},
    C: {name: "Mode as a timetable"},
};

// ---------------------------------------------------------------------------
// Wording tables. Every code has a fixed sentence and an "other" entry, so an
// unknown code never renders blank and is never echoed.

const MODE = {
    observe: {
        title: "Observe",
        line: "Watches and plans, but writes nothing to hardware.",
    },
    protect: {
        title: "Protect",
        line: "Stops the house battery feeding the car. Your charging schedules stay yours.",
    },
    optimise: {
        title: "Optimise",
        line: "Runs the full automatic plan, within every safety check.",
    },
};

const CONFIRM = {
    protect: "Enable Protect? ha-spark will apply and release battery-to-car holds. "
        + "Your charging schedule remains yours; leaving Optimise first hands over the "
        + "fallback charging schedule.",
    optimise: "Enable Optimise? ha-spark will arm export windows when configured. "
        + "Export remains supervised: a person must be present for preparation and verified "
        + "cleanup. Before enabling, disable any pre-existing automations or manual schedules "
        + "that write the same devices.",
};

function modeTitle(mode) {
    return MODE[mode]?.title ?? "Not known";
}

function modeSummary(mode) {
    if (mode === "authority_unknown") {
        return "ha-spark does not know the site's operating mode, so it writes nothing to any device.";
    }
    return MODE[mode]?.line ?? "The mode is not recognised, so ha-spark writes nothing.";
}

function requesterWords(kind) {
    if (kind === "cli") return "from the command line";
    if (kind === "ingress") return "from this page";
    if (kind === "system") return "by ha-spark itself";
    return "by an unrecorded requester";
}

function fallbackCause(cause) {
    if (cause === "soc_integrity") return "The battery level could not be trusted.";
    if (cause === "addon_liveness") return "The integration lost contact with ha-spark.";
    return "Fallback charging is active for another reason.";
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
    if (text.includes("evaluate_protection")) return "Checking battery-to-car protection did not finish.";
    return "A step in the change failed.";
}

// ---------------------------------------------------------------------------
// Household clock. Fixtures are UTC instants; everything shown is Europe/London.

const ZONE = "Europe/London";
const TIME = new Intl.DateTimeFormat("en-GB", {
    timeZone: ZONE, hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const DAY_KEY = new Intl.DateTimeFormat("en-CA", {
    timeZone: ZONE, year: "numeric", month: "2-digit", day: "2-digit",
});
const DAY_WORDS = new Intl.DateTimeFormat("en-GB", {
    timeZone: ZONE, day: "numeric", month: "short",
});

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

function deviceList(ids) {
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

// ---------------------------------------------------------------------------
// Sentences about the mode view.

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

function transitionSentence(transition) {
    return "A change to " + modeTitle(transition.target) + " is in progress.";
}

function stepsLeft(transition) {
    const steps = transition.steps?.length ?? 0;
    if (steps === 0) return "The last step is being checked.";
    if (steps === 1) return "One step is still to be verified.";
    return steps + " steps are still to be verified.";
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
        + windowWords(supervision.event.start, supervision.event.end, now)
        + ". It ends at " + when(supervision.ends_at, now) + ".";
}

function plannedExportLines(view, now) {
    const planned = view.planned_export;
    if (!planned) return ["No export event is planned right now."];
    const lines = ["An export window is planned " + windowWords(planned.start, planned.end, now)
        + " on " + deviceList(planned.inverters) + "."];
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

function checkedWhenAsked(view) {
    const reports = Object.values(view.preconditions ?? {});
    return reports.length > 0 && reports.every(report =>
        (report.reasons ?? []).length === 1
        && report.reasons[0] === "checked by the integration when requested");
}

function preconditionLines(view, target) {
    if (checkedWhenAsked(view)) {
        return {state: "asked", lines: ["The integration checks this when you ask."]};
    }
    const report = view.preconditions?.[target];
    if (!report) return {state: "unknown", lines: ["No check result is available."]};
    if (target === "observe") {
        return {state: "pass", lines: ["Observe always starts, and it writes nothing."]};
    }
    if (report.passed) return {state: "pass", lines: ["Checked and ready."]};
    return {
        state: "fail",
        lines: report.reasons?.length ? report.reasons : ["The check did not pass."],
    };
}

function requestStatus(view, target) {
    const current = view.mode === target;
    const unknown = view.mode === "authority_unknown";
    const busy = Boolean(view.transition);
    const blocked = current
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

// ---------------------------------------------------------------------------
// "Needs you" items shared by variant A.

const TONE_TAG = {
    stop: "Action needed",
    busy: "In progress",
    warn: "Worth knowing",
    info: "For information",
};

function attentionItems(state) {
    const view = state.mode;
    const now = state.now;
    const items = [];
    if (view.mode === "authority_unknown") {
        items.push({
            key: "unknown", tone: "stop",
            title: "Nothing is being written",
            lines: [modeSummary("authority_unknown"), "Only Observe can be confirmed."],
        });
    }
    if (view.save_failed) {
        items.push({
            key: "save", tone: "stop",
            title: "The mode record did not save",
            lines: ["Writes are blocked until the record saves."],
        });
    }
    const failing = failingActions(view);
    if (view.transition) {
        items.push({
            key: "transition", tone: "busy",
            title: "Changing to " + modeTitle(view.transition.target),
            lines: [stepsLeft(view.transition), ...failing.map(actionWords)],
        });
    } else if (failing.length) {
        items.push({
            key: "failed", tone: "stop",
            title: "A step failed",
            lines: failing.map(actionWords),
        });
    }
    if (view.fallback?.active) {
        items.push({
            key: "fallback", tone: "warn",
            title: "Fallback charging is in force",
            lines: [
                ...(view.fallback.causes ?? []).map(fallbackCause),
                "It stays in force until every cause has cleared and a fresh plan has "
                    + "been applied and read back.",
            ],
        });
    }
    for (const hold of view.holds ?? []) {
        items.push({
            key: "hold-" + hold.device_id + "-" + hold.cause, tone: "warn",
            title: "Battery held on " + hold.device_id,
            lines: [holdCause(hold.cause), holdEnd(hold, now), holdReadBack(hold)],
        });
    }
    if (view.manual_session) {
        items.push({
            key: "manual", tone: "info",
            title: "Manual control",
            lines: [
                ...manualLines(view.manual_session, now),
                "Starting or ending manual control from this page comes in a later version.",
            ],
        });
    }
    for (const supervision of view.supervisions ?? []) {
        items.push({
            key: "supervision-" + supervision.id, tone: "info",
            title: "Export supervised on " + supervision.inverter_id,
            lines: [supervisionSentence(supervision, now)],
            supervision,
        });
    }
    if (view.authority_owner === "integration"
        && view.planned_export && !(view.supervisions ?? []).length) {
        items.push({
            key: "unwatched", tone: "warn",
            title: "The planned export has no supervision",
            lines: ["Nothing exports unless an owner supervises the window."],
        });
    }
    return items;
}

// ---------------------------------------------------------------------------
// Small shared pieces.

function Notice({notice}) {
    return html`<p class="proto-notice" role="status" aria-live="polite">${notice}</p>`;
}

function EndButton({supervision, onEnd}) {
    return html`<button type="button" class="proto-danger"
        onClick=${() => onEnd(supervision)}>End supervision…</button>`;
}

function AttentionItem({item, onEnd}) {
    return html`<article class="proto-alert" data-tone=${item.tone}>
        <p class="proto-alert-tag">${TONE_TAG[item.tone]}</p>
        <h3>${item.title}</h3>
        <ul class="proto-lines">
            ${item.lines.map((line, index) => html`<li key=${index}>${line}</li>`)}
        </ul>
        ${item.supervision
            ? html`<${EndButton} supervision=${item.supervision} onEnd=${onEnd}/>`
            : null}
    </article>`;
}

function Row({label, children}) {
    return html`<div class="vb-row"><dt>${label}</dt><dd>${children}</dd></div>`;
}

function Details({view}) {
    const supervisions = view.supervisions ?? [];
    const planned = view.planned_export;
    const exact = [];
    for (const hold of view.holds ?? []) {
        if (hold.trusted_end) {
            exact.push("Hold on " + hold.device_id + " ends " + hold.trusted_end);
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
    return html`<details class="proto-details">
        <summary>Details</summary>
        <dl>
            <div><dt>Authority epoch</dt><dd>${view.epoch ?? "Not known"}</dd></div>
            <div><dt>Mode held by</dt><dd>${view.authority_owner === "integration"
                ? "The Home Assistant integration" : "The ha-spark add-on"}</dd></div>
            <div><dt>Supervision id</dt><dd>${supervisions.length
                ? supervisions.map(s => s.id + " on " + s.inverter_id).join("; ")
                : "None"}</dd></div>
            ${planned ? html`<div><dt>Planned export id</dt><dd>${planned.id}</dd></div>` : null}
            <div><dt>Last change, exact time</dt><dd>${view.last_changed_at
                ?? "Not recorded"}</dd></div>
            <div><dt>Exact times</dt><dd>${exact.length
                ? exact.join("; ") : "No other exact times."}</dd></div>
        </dl>
    </details>`;
}

// ---------------------------------------------------------------------------
// Variant A: one-glance status deck. Hero first, then the "Needs you" queue,
// then the mode choice as three large tiles.

function VariantA({state, notice, onRequest, onEnd, onRefresh}) {
    const view = state.mode;
    const now = state.now;
    const items = attentionItems(state);
    const busy = Boolean(view.transition);
    return html`<section class="va" aria-labelledby="va-mode">
        <div class="va-hero">
            <p class="va-kicker">Site operating mode</p>
            <h1 class="va-mode" id="va-mode">${modeTitle(view.mode)}</h1>
            <p class="va-lede">${modeSummary(view.mode)}</p>
            <p class="va-meta">${ownerSentence(view)} ${lastChange(view, now)}</p>
        </div>
        <${Notice} notice=${notice}/>
        <section class="va-block" aria-labelledby="va-needs">
            <h2 id="va-needs">Needs you</h2>
            ${items.length
                ? html`<div class="va-alerts">${items.map(item => html`
                    <${AttentionItem} key=${item.key} item=${item} onEnd=${onEnd}/>`)}</div>`
                : html`<p class="va-clear">Nothing needs you. The plan is running, no hold is
                    in place and no export is planned.</p>`}
        </section>
        <section class="va-block" aria-labelledby="va-export">
            <h2 id="va-export">Export</h2>
            <ul class="proto-lines">
                ${plannedExportLines(view, now).map((line, index) => html`
                    <li key=${index}>${line}</li>`)}
            </ul>
        </section>
        <section class="va-block" aria-labelledby="va-checks">
            <h2 id="va-checks">Before a mode starts</h2>
            <p class="va-note">Checked again when you ask.</p>
            <ul class="proto-lines">
                ${["observe", "protect", "optimise"].map(target => {
                    const check = preconditionLines(view, target);
                    return html`<li key=${target}><strong>${modeTitle(target)}:</strong>
                        ${check.state === "pass" ? " ready"
                            : check.state === "asked" ? " checked when you ask"
                            : " not ready"}${check.state === "fail"
                            ? " — " + sentences(check.lines) : ""}</li>`;
                })}
            </ul>
        </section>
        <section class="va-block" aria-labelledby="va-choose">
            <h2 id="va-choose">Change mode</h2>
            ${busy ? html`<p class="va-note">A change is already in progress. Wait for it to
                finish before asking for another.</p>` : null}
            <div class="va-tiles">
                ${["observe", "protect", "optimise"].map(target => {
                    const request = requestStatus(view, target);
                    return html`<article class="va-tile" key=${target}
                            data-current=${request.current ? "true" : null}>
                        <h3>${modeTitle(target)}</h3>
                        <p>${MODE[target].line}</p>
                        ${request.note ? html`<p class="va-note">${request.note}</p>` : null}
                        <button type="button" disabled=${request.blocked}
                            onClick=${() => onRequest(target)}>${request.label}</button>
                    </article>`;
                })}
            </div>
            <div class="va-actions">
                <button type="button" class="proto-quiet"
                    onClick=${onRefresh}>Refresh status</button>
            </div>
        </section>
        <${Details} view=${view}/>
    </section>`;
}

// ---------------------------------------------------------------------------
// Variant B: a status report with a compact control rail. On a phone the rail
// comes first; at desktop width it sits alongside the report.

function VariantB({state, notice, onRequest, onEnd, onRefresh}) {
    const view = state.mode;
    const now = state.now;
    const holds = view.holds ?? [];
    const supervisions = view.supervisions ?? [];
    const fallback = view.fallback ?? {active: false, causes: []};
    const failing = failingActions(view);
    const busy = Boolean(view.transition);
    return html`<section class="vb">
        <div class="vb-columns">
            <div class="vb-report">
                <section>
                    <h1>Site operating mode</h1>
                    <p class="vb-lede">${modeSummary(view.mode)}</p>
                </section>
                <section>
                    <h2>Now</h2>
                    <dl class="vb-rows">
                        <${Row} label="Mode"><strong>${modeTitle(view.mode)}</strong><//>
                        <${Row} label="Mode held by">${ownerSentence(view)}<//>
                        <${Row} label="Change in progress">${view.transition
                            ? transitionSentence(view.transition) + " " + stepsLeft(view.transition)
                            : "No change is in progress."}<//>
                        <${Row} label="Failed steps">${failing.length
                            ? sentences(failing.map(actionWords))
                            : "No step has failed."}<//>
                        <${Row} label="Fallback charging">${fallback.active
                            ? "In force. " + sentences(fallback.causes.map(fallbackCause))
                            : "Not active."}<//>
                        <${Row} label="Manual control">${view.manual_session
                            ? sentences(manualLines(view.manual_session, now))
                            : "No manual session."}<//>
                        <${Row} label="Last change">${lastChange(view, now)}<//>
                    </dl>
                </section>
                <section>
                    <h2>Battery holds</h2>
                    ${holds.length ? html`<dl class="vb-rows">${holds.map((hold, index) => html`
                        <${Row} key=${index} label=${"Hold on " + hold.device_id}>
                            ${holdCause(hold.cause)} ${holdEnd(hold, now)} ${holdReadBack(hold)}
                        <//>`)}</dl>`
                        : html`<p class="vb-muted">No battery hold is in place.</p>`}
                </section>
                <section>
                    <h2>Export</h2>
                    <dl class="vb-rows">
                        <${Row} label="Planned window">${view.planned_export
                            ? windowWords(view.planned_export.start, view.planned_export.end, now)
                                + " on " + deviceList(view.planned_export.inverters)
                            : "No export event is planned."}<//>
                        <${Row} label="Supervision">${supervisions.length
                            ? supervisions.length === 1 ? "Active on one inverter."
                                : "Active on " + supervisions.length + " inverters."
                            : view.authority_owner === "integration"
                                ? "None active. Nothing exports without one."
                                : "Not used on an add-on-owned site."}<//>
                    </dl>
                    ${supervisions.map(supervision => html`<div class="vb-super"
                            key=${supervision.id}>
                        <p>${supervisionSentence(supervision, now)}</p>
                        <${EndButton} supervision=${supervision} onEnd=${onEnd}/>
                    </div>`)}
                </section>
                <section>
                    <h2>Entry checks</h2>
                    ${checkedWhenAsked(view) ? html`<p class="vb-muted">The Home Assistant
                        integration checks these when you ask.</p>` : null}
                    <dl class="vb-rows">
                        ${["observe", "protect", "optimise"].map(target => {
                            const check = preconditionLines(view, target);
                            return html`<${Row} key=${target} label=${modeTitle(target)}>
                                ${check.state === "pass" ? "Ready."
                                    : check.state === "asked"
                                        ? "Checked when you ask."
                                        : sentences(check.lines)}<//>`;
                        })}
                    </dl>
                </section>
            </div>
            <aside class="vb-rail" aria-label="Change the operating mode">
                <h2>Change mode</h2>
                <p class="vb-rail-mode">${modeTitle(view.mode)}</p>
                <p class="vb-muted">${busy ? transitionSentence(view.transition)
                    : "No change is in progress."}</p>
                <div class="vb-requests">
                    ${["observe", "protect", "optimise"].map(target => {
                        const request = requestStatus(view, target);
                        return html`<div class="vb-request" key=${target}>
                            <button type="button" disabled=${request.blocked}
                                onClick=${() => onRequest(target)}>${request.label}</button>
                            ${request.note ? html`<small>${request.note}</small>` : null}
                        </div>`;
                    })}
                </div>
                <${Notice} notice=${notice}/>
                <button type="button" class="proto-quiet"
                    onClick=${onRefresh}>Refresh status</button>
            </aside>
        </div>
        <${Details} view=${view}/>
    </section>`;
}

// ---------------------------------------------------------------------------
// Variant C: the Mode screen as a timetable. Now, then the times things end or
// open, then what changed last. Choices sit at the end of the timeline.

function timelineTimes(state) {
    const view = state.mode;
    const now = Date.parse(state.now);
    const future = [];
    if (view.planned_export && Date.parse(view.planned_export.start) > now) {
        future.push({
            key: "export-start",
            at: view.planned_export.start,
            title: "Export window opens",
            body: "The window runs "
                + windowWords(view.planned_export.start, view.planned_export.end, state.now)
                + " on " + deviceList(view.planned_export.inverters) + ".",
        });
    }
    for (const supervision of view.supervisions ?? []) {
        if (Date.parse(supervision.ends_at) > now) {
            future.push({
                key: "supervision-end-" + supervision.id,
                at: supervision.ends_at,
                title: "Supervision on " + supervision.inverter_id + " ends",
                body: "The export stops and ha-spark verifies the battery stops exporting.",
            });
        }
    }
    for (const hold of view.holds ?? []) {
        if (hold.trusted_end && Date.parse(hold.trusted_end) > now) {
            future.push({
                key: "hold-end-" + hold.device_id,
                at: hold.trusted_end,
                title: "Battery hold on " + hold.device_id + " ends",
                body: holdCause(hold.cause),
            });
        }
    }
    if (view.manual_session?.deadline && Date.parse(view.manual_session.deadline) > now) {
        future.push({
            key: "manual-end",
            at: view.manual_session.deadline,
            title: "Manual control ends",
            body: "Returns to " + modeTitle(view.manual_session.return_to) + ".",
        });
    }
    future.sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
    return future;
}

function VariantC({state, notice, onRequest, onEnd, onRefresh}) {
    const view = state.mode;
    const now = state.now;
    const future = timelineTimes(state);
    const fallback = view.fallback ?? {active: false, causes: []};
    const failing = failingActions(view);
    const supervisions = view.supervisions ?? [];
    const holds = view.holds ?? [];
    const hasPast = Boolean(view.last_changed_at);
    return html`<section class="vc">
        <header class="vc-head">
            <h1>Site operating mode</h1>
            <p class="vc-sub">What is true now, and when it changes.</p>
        </header>
        <ol class="vc-timeline">
            <li class="vc-entry vc-now">
                <p class="vc-time">Now</p>
                <div class="vc-card">
                    <h2>${modeTitle(view.mode)}</h2>
                    <p>${modeSummary(view.mode)}</p>
                    <p class="vc-muted">${ownerSentence(view)}</p>
                    ${view.mode === "authority_unknown" ? html`<p class="vc-fact">
                        <strong>Nothing is being written.</strong> Only Observe can be
                        confirmed.</p>` : null}
                    ${view.transition ? html`<div class="vc-fact">
                        <p><strong>${transitionSentence(view.transition)}</strong>
                            ${stepsLeft(view.transition)}</p>
                        ${failing.length ? html`<ul class="proto-lines">
                            ${failing.map((code, index) => html`
                                <li key=${index}>${actionWords(code)}</li>`)}
                        </ul>` : null}
                    </div>` : failing.length ? html`<div class="vc-fact">
                        <p><strong>A step failed.</strong></p>
                        <ul class="proto-lines">
                            ${failing.map((code, index) => html`
                                <li key=${index}>${actionWords(code)}</li>`)}
                        </ul>
                    </div>` : null}
                    ${view.save_failed ? html`<p class="vc-fact"><strong>The mode record did
                        not save.</strong> Writes are blocked until it saves.</p>` : null}
                    ${fallback.active ? html`<div class="vc-fact">
                        <p><strong>Fallback charging is in force.</strong></p>
                        <ul class="proto-lines">
                            ${fallback.causes.map((cause, index) => html`
                                <li key=${index}>${fallbackCause(cause)}</li>`)}
                            <li>It ends when every cause has cleared and a fresh plan has been
                                applied and read back.</li>
                        </ul>
                    </div>` : null}
                    ${holds.map(hold => html`<p class="vc-fact" key=${"hold-" + hold.device_id}>
                        <strong>Battery held on ${hold.device_id}.</strong>
                        ${holdCause(hold.cause)} ${holdReadBack(hold)}
                    </p>`)}
                    ${view.manual_session ? html`<div class="vc-fact">
                        <p><strong>Manual control.</strong></p>
                        <ul class="proto-lines">
                            ${manualLines(view.manual_session, now).map((line, index) => html`
                                <li key=${index}>${line}</li>`)}
                            <li>Starting or ending manual control from this page comes in a
                                later version.</li>
                        </ul>
                    </div>` : null}
                    ${supervisions.map(supervision => html`<div class="vc-fact"
                            key=${"supervision-" + supervision.id}>
                        <p><strong>Export supervised on ${supervision.inverter_id}.</strong>
                            ${supervisionSentence(supervision, now)}</p>
                        <${EndButton} supervision=${supervision} onEnd=${onEnd}/>
                    </div>`)}
                    ${view.authority_owner === "integration" && view.planned_export
                        && !supervisions.length ? html`<p class="vc-fact">
                        <strong>The planned export has no supervision.</strong>
                        Nothing exports unless an owner supervises the window.</p>` : null}
                    ${view.mode !== "authority_unknown" && !view.transition
                        && !failing.length && !fallback.active && !holds.length
                        && !view.manual_session && !supervisions.length
                        ? html`<p class="vc-muted">Nothing needs you right now.</p>` : null}
                </div>
            </li>
            <li class="vc-entry vc-next">
                <p class="vc-time">Next</p>
                <div class="vc-card">
                    <h2>Choose what happens next</h2>
                    <ul class="vc-switch">
                        ${["observe", "protect", "optimise"].map(target => {
                            const request = requestStatus(view, target);
                            const check = preconditionLines(view, target);
                            return html`<li key=${target}
                                    data-current=${request.current ? "true" : null}>
                                <button type="button" disabled=${request.blocked}
                                    onClick=${() => onRequest(target)}>${request.label}</button>
                                <span class="vc-check">${check.state === "pass" ? "Ready."
                                    : check.state === "asked" ? "Checked when you ask."
                                    : sentences(check.lines)}</span>
                                ${request.note ? html`<span class="vc-note">${request.note}</span>`
                                    : null}
                            </li>`;
                        })}
                    </ul>
                    <p class="vc-muted">These are checked again when you ask.</p>
                    <button type="button" class="proto-quiet"
                        onClick=${onRefresh}>Refresh status</button>
                </div>
            </li>
            ${future.length ? html`<li class="vc-group"><h2>Later</h2></li>` : null}
            ${future.map(entry => html`<li class="vc-entry" key=${entry.key}>
                <p class="vc-time">${clock(entry.at)}
                    <span class="vc-day">${dayWord(entry.at, now)}</span></p>
                <div class="vc-card">
                    <h3>${entry.title}</h3>
                    <p>${entry.body}</p>
                </div>
            </li>`)}
            ${!future.length ? html`<li class="vc-entry vc-quiet">
                <p class="vc-time">Later</p>
                <div class="vc-card"><p>Nothing is scheduled to change.</p></div>
            </li>` : null}
            ${hasPast ? html`<li class="vc-group"><h2>Earlier</h2></li>
            <li class="vc-entry">
                <p class="vc-time">${clock(view.last_changed_at)}
                    <span class="vc-day">${dayWord(view.last_changed_at, now)}</span></p>
                <div class="vc-card">
                    <h3>Last change</h3>
                    <p>${lastChange(view, now)}</p>
                </div>
            </li>` : null}
        </ol>
        <${Notice} notice=${notice}/>
        <${Details} view=${view}/>
    </section>`;
}

// ---------------------------------------------------------------------------
// Chrome: the app's real header and nav look, with Home and Activity added.

function Nav() {
    const items = [
        ["home", "Home"], ["plan", "Plan"], ["mode", "Mode"],
        ["activity", "Activity"], ["statistics", "Statistics"], ["settings", "Settings"],
    ];
    return html`<nav aria-label="Main navigation">
        <strong>ha-spark</strong>
        ${items.map(([id, label]) => html`<a key=${id} href=${"#/" + id}
            aria-current=${id === "mode" ? "page" : null}
            title=${id === "mode" ? null : "Not part of this prototype"}
            onClick=${id === "mode" ? null : event => event.preventDefault()}>${label}</a>`)}
    </nav>`;
}

function Header({state}) {
    const authority = state.health.authority;
    const transition = authority.transition;
    const fallback = authority.fallback ?? {active: false, causes: []};
    const modeText = authority.mode === "authority_unknown"
        ? "not known — nothing is written"
        : modeTitle(authority.mode);
    return html`<header aria-live="polite">
        <p>Operating mode: <strong>${modeText}</strong>${transition
            ? " — changing to " + modeTitle(transition.target)
            : ""}</p>
        <p>${fallback.active
            ? "Fallback charging is active. " + fallback.causes.map(fallbackCause).join(" ")
            : "Fallback charging is not active."}</p>
        ${state.health.configuration?.status === "configuration_repair"
            ? html`<p>Protection and optimisation are suspended — the configuration needs
                repair.</p>` : null}
        ${state.health.daemon === "unavailable"
            ? html`<p>daemon not running</p>` : null}
    </header>`;
}

function ConfirmDialog({dialog, onClose, onConfirm}) {
    if (!dialog) return null;
    return html`<div class="proto-modal" role="dialog" aria-modal="true"
            aria-labelledby="proto-modal-title">
        <div class="proto-modal-card">
            <h2 id="proto-modal-title">${dialog.title}</h2>
            <p>${dialog.text}</p>
            <div class="proto-modal-actions">
                <button type="button" class="proto-primary"
                    onClick=${onConfirm}>${dialog.confirmLabel}</button>
                <button type="button" class="proto-quiet" onClick=${onClose}>Cancel</button>
            </div>
        </div>
    </div>`;
}

function Switcher({variant, stateName, setVariant, setStateName}) {
    const ids = Object.keys(VARIANTS);
    function step(delta) {
        const index = (ids.indexOf(variant) + delta + ids.length) % ids.length;
        setVariant(ids[index]);
    }
    return html`<div class="proto-switcher" role="group"
            aria-label="Prototype switcher, not part of the design">
        <button type="button" class="proto-step" aria-label="Previous variant"
            onClick=${() => step(-1)}>←</button>
        <button type="button" class="proto-step" aria-label="Next variant"
            onClick=${() => step(1)}>→</button>
        <span class="proto-switcher-label">${variant} — ${VARIANTS[variant].name}</span>
        <label class="proto-state"><span>State </span>
            <select value=${stateName}
                onChange=${event => setStateName(event.currentTarget.value)}>
                ${STATE_ORDER.map(entry => html`<option key=${entry.id}
                    value=${entry.id}>${entry.label}</option>`)}
            </select>
        </label>
        <span class="proto-tag">prototype only</span>
    </div>`;
}

// ---------------------------------------------------------------------------
// App.

function initialVariant() {
    const value = (new URLSearchParams(location.search).get("variant") || "A").toUpperCase();
    return VARIANTS[value] ? value : "A";
}

function initialStateName() {
    const value = new URLSearchParams(location.search).get("state") || STATE_ORDER[0].id;
    return STATES[value] ? value : STATE_ORDER[0].id;
}

function App() {
    const [variant, setVariant] = useState(initialVariant);
    const [stateName, setStateName] = useState(initialStateName);
    const [dialog, setDialog] = useState(null);
    const [notice, setNotice] = useState("");
    const state = STATES[stateName] ?? STATES[STATE_ORDER[0].id];

    useEffect(() => {
        try {
            history.replaceState(null, "", location.pathname
                + "?variant=" + variant + "&state=" + encodeURIComponent(stateName));
        } catch {
            // A file:// or sandboxed preview cannot rewrite the URL; the view still works.
        }
    }, [variant, stateName]);

    useEffect(() => {
        function onKey(event) {
            if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
            if (event.key === "Escape" && document.querySelector(".proto-modal")) {
                event.preventDefault();
                setDialog(null);
                return;
            }
            if (event.target?.closest?.("select, input, textarea, [contenteditable='true']")) {
                return;
            }
            if (document.querySelector(".proto-modal")) return;
            if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
            event.preventDefault();
            setVariant(current => {
                const ids = Object.keys(VARIANTS);
                const index = (ids.indexOf(current)
                    + (event.key === "ArrowRight" ? 1 : -1) + ids.length) % ids.length;
                return ids[index];
            });
        }
        window.addEventListener("keydown", onKey);
        return () => window.removeEventListener("keydown", onKey);
    }, []);

    function askMode(target) {
        if (target === "observe") {
            setNotice("Not sent: this is a preview. The real page would confirm Observe. "
                + "Observe writes nothing to any device.");
            return;
        }
        setDialog({
            kind: "mode",
            target,
            title: "Switch to " + modeTitle(target) + "?",
            text: CONFIRM[target],
            confirmLabel: "Request " + modeTitle(target),
        });
    }

    function askEnd(supervision) {
        setDialog({
            kind: "end",
            supervision,
            title: "End supervision?",
            text: "End the supervision on " + supervision.inverter_id + "? ha-spark will "
                + "stop the export and check the battery stops exporting. The export window "
                + "ends at " + clock(supervision.ends_at) + " "
                + dayWord(supervision.ends_at, state.now) + "; ending now does not wait for it. "
                + "Nothing is shown as done until a read-back confirms it.",
            confirmLabel: "End supervision",
        });
    }

    function confirmDialog() {
        const pending = dialog;
        setDialog(null);
        if (!pending) return;
        if (pending.kind === "mode") {
            setNotice("Not sent: this is a preview. The real page would ask the daemon to "
                + "switch to " + modeTitle(pending.target) + ". Its result is shown only "
                + "after a read-back.");
        } else {
            setNotice("Not sent: this is a preview. The real page would ask to end the "
                + "supervision on " + pending.supervision.inverter_id
                + " and would show the cleanup result after a read-back.");
        }
    }

    function refresh() {
        setNotice("This preview reads its fixtures again. The real page would reload the "
            + "current status from the add-on.");
    }

    const shared = {
        state,
        notice,
        onRequest: askMode,
        onEnd: askEnd,
        onRefresh: refresh,
    };

    return html`<div class="shell">
        <${Nav}/>
        <div class="workspace">
            <${Header} state=${state}/>
            <main>
                ${variant === "A" ? html`<${VariantA} ...${shared}/>`
                    : variant === "B" ? html`<${VariantB} ...${shared}/>`
                    : html`<${VariantC} ...${shared}/>`}
            </main>
        </div>
        <${ConfirmDialog} dialog=${dialog} onClose=${() => setDialog(null)}
            onConfirm=${confirmDialog}/>
        <${Switcher} variant=${variant} stateName=${stateName}
            setVariant=${setVariant} setStateName=${setStateName}/>
    </div>`;
}

render(html`<${App}/>`, document.getElementById("app"));
