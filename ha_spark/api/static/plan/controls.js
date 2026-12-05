import {html, useState} from "../vendor/htm-3.1.1-preact-standalone.module.js";

// The typed replan outcome (#639): fixed code→word tables only. An unknown
// code is never echoed; it falls to the fixed "other" entry. The precedence
// lives on the route; these tables only name the body it returned.

const OUTCOME_WORDS = {
    applied: {
        tone: "applied",
        label: "Applied and read back",
        body: "Every plan line was read back from the devices and matches. The plan is in force.",
    },
    computed_only: {
        tone: "computed",
        label: "Computed only",
        body: "The run happened in Observe, so nothing was written to a device.",
    },
    combined: {
        tone: "combined",
        label: "Combined with a queued request",
        body: "This request joined one already waiting, so both share that reply.",
    },
    not_applied: {tone: "refused", label: "Not applied"},
    pending: {
        tone: "pending",
        label: "Still pending",
        body: "The daemon has not replied yet. Reload the plan rather than pressing Replan again.",
    },
    no_reply: {
        tone: "pending",
        label: "Outcome unknown",
        body: "The request got no reply. Reload the plan before deciding whether to try again.",
    },
};

// Bodies without an `outcome` are named by their known `error` code instead.
const ERROR_WORDS = {
    "no daemon executor": {
        tone: "unavailable",
        label: "Daemon not running",
        body: "No replan happened because the daemon is not running. Nothing was written.",
    },
    "daemon stopped": {
        tone: "unavailable",
        label: "Daemon not running",
        body: "No replan happened because the daemon is not running. Nothing was written.",
    },
    "daemon request queue full": {
        tone: "pending",
        label: "Daemon busy",
        body: "The daemon's request queue is full. Wait a moment, then try again.",
    },
    configuration_repair: {
        tone: "unavailable",
        label: "Configuration needs repair",
        body: "No replan happened while the configuration needs repair. Nothing was written.",
    },
    "replan failed": {
        tone: "refused",
        label: "Not applied",
        body: "The daemon could not finish the replan. Nothing is counted as applied; reload before trying again.",
    },
    pending: OUTCOME_WORDS.pending,
};

// The route's fixed reason constants, in this page's own words.
const REASON_WORDS = {
    "a device action was refused":
        "A device action was refused, so the plan is not counted as applied.",
    "the run executed in observe": "The run happened in Observe, so nothing was written.",
    "not every plan line was read back as applied":
        "Not every plan line was read back as applied, so the plan is not counted as applied. "
        + "Check the plan and the device state before trying again.",
};

// A joined request carries the shared reply's verdict as its reason.
const COMBINED_DETAIL = {
    applied: "That reply was applied and read back.",
    not_applied: "That reply was not counted as applied.",
};

const OTHER_WORDS = {
    tone: "muted",
    label: "Outcome not named",
    body: "The daemon replied, but this page cannot name the outcome. Reload the plan to see whether it changed.",
};

const clock = new Intl.DateTimeFormat("en-GB", {hour: "2-digit", minute: "2-digit"});

function known(table, key) {
    return typeof key === "string" && Object.prototype.hasOwnProperty.call(table, key)
        ? table[key] : null;
}

function replyTime(value) {
    if (typeof value !== "string" || value === "") return "";
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? "" : clock.format(date);
}

// Map a replan response to a fixed code: the body's `outcome` when it is one
// of ours, else its known `error` code, else the fixed "other" entry.
export function describeReply(status, body) {
    const outcome = typeof body?.outcome === "string" && known(OUTCOME_WORDS, body.outcome)
        ? body.outcome : null;
    if (outcome !== null) {
        return {code: outcome, reason: body.reason ?? null, generated_at: body.generated_at ?? null};
    }
    const error = typeof body?.error === "string" && known(ERROR_WORDS, body.error)
        ? body.error : null;
    if (error !== null) return {code: "error", error, generated_at: body.generated_at ?? null};
    if (status === 504) return {code: "pending", reason: null, generated_at: null};
    return {code: "other", reason: null, generated_at: body?.generated_at ?? null};
}

// The words shown for a replan result: label, sentence(s) and reply time.
export function outcomeCopy(outcome) {
    if (outcome?.code === "error") {
        const copy = ERROR_WORDS[outcome.error];
        return {
            tone: copy.tone, label: copy.label, body: copy.body,
            time: replyTime(outcome.generated_at),
        };
    }
    const code = outcome?.code ?? "no_reply";
    const copy = known(OUTCOME_WORDS, code) ?? OTHER_WORDS;
    let body = copy.body ?? "";
    if (code === "not_applied") {
        body = known(REASON_WORDS, outcome?.reason)
            ?? "The plan is not counted as applied; check the plan and the device state.";
    } else if (code === "combined") {
        const shared = known(COMBINED_DETAIL, outcome?.reason);
        body = copy.body + " " + (shared ?? "The outcome of that reply is not known here.");
    }
    return {tone: copy.tone, label: copy.label, body, time: replyTime(outcome?.generated_at)};
}

// The result card under the Plan heading: one border tone per outcome, a
// label, one or two plain sentences and the reply time when the body has one.
export function OutcomeCard({outcome, dismiss}) {
    const copy = outcomeCopy(outcome);
    return html`<div class=${`plan-outcome-card is-${copy.tone}`} role="status">
        <div class="plan-outcome-head">
            <strong>${copy.label}</strong>
            ${dismiss ? html`<button type="button" class="plan-outcome-dismiss"
                aria-label="Dismiss replan outcome" onClick=${dismiss}>Dismiss</button>` : null}
        </div>
        <span>${copy.body}</span>
        ${copy.time ? html`<span class="plan-outcome-time">Reply at ${copy.time}</span>` : null}
    </div>`;
}

function Waiting() {
    return html`<div class="plan-outcome-card is-pending" role="status">
        <div class="plan-outcome-head"><strong>Waiting for the daemon</strong></div>
        <span>The request is queued; this page is waiting for a reply.</span>
    </div>`;
}

// The Replan control: asks for a fresh plan through the CLI's replan path.
// The daemon alone decides and writes; nothing here plans anything.
export function Controls({health, reload, outcome, onOutcome}) {
    const [busy, setBusy] = useState(false);
    const repair = health.configuration?.status === "configuration_repair";
    const disabled = busy || health.daemon !== "running" || repair;
    async function replan() {
        if (disabled) return;
        setBusy(true);
        try {
            const response = await fetch("api/replan", {
                cache: "no-store",
                method: "POST",
                headers: {"Content-Type": "application/json", "X-HA-Spark-Request": "replan"},
                body: JSON.stringify({})
            });
            let body = null;
            try {
                body = await response.json();
            } catch {
                // A fixed sentence below; never the response's own text.
            }
            onOutcome(describeReply(response.status, body));
            if (response.ok) await reload();
        } catch {
            onOutcome({code: "no_reply"});
        } finally {
            setBusy(false);
        }
    }
    return html`<div class="plan-controls">
        <button type="button" onClick=${replan} disabled=${disabled}>Replan</button>
        ${busy ? html`<${Waiting}/>` : null}
        ${!busy && outcome ? html`<${OutcomeCard} outcome=${outcome}
            dismiss=${() => onOutcome(null)}/>` : null}
    </div>`;
}
