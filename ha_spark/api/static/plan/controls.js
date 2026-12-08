import {html, useState} from "../vendor/htm-3.1.1-preact-standalone.module.js";

// Throwaway #639 prototype: the route's typed outcome rendered in words.
// A is one inline line; B is a result card under the Plan heading.
const VARIANT = new URLSearchParams(location.search).get("proto") === "B" ? "B" : "A";

const OUTCOMES = {
    applied: {
        tone: "applied",
        label: "Applied and read back",
        body: "Every line was read back from the inverters and matches. The plan is in force.",
    },
    computed_only: {
        tone: "computed",
        label: "Computed only",
        body: "The run happened in Observe, so nothing was written to a device.",
    },
    combined: {
        tone: "combined",
        label: "Combined with a queued request",
        body: "This request joined one already waiting, so it shares that reply.",
    },
    not_applied: {
        tone: "refused",
        label: "Not applied",
    },
    pending: {
        tone: "pending",
        label: "Still pending",
        body: "The daemon has not replied yet. Reload the plan rather than pressing Replan again.",
    },
    unavailable: {
        tone: "unavailable",
        label: "Daemon not running",
        body: "No replan happened because the daemon is not running. Nothing was written.",
    },
    failed: {
        tone: "refused",
        label: "Not applied",
        body: "The daemon could not finish the replan. Nothing is counted as applied; reload before trying again.",
    },
    no_reply: {
        tone: "pending",
        label: "Outcome unknown",
        body: "The request got no reply. Reload the plan before deciding whether to try again.",
    },
    other: {
        tone: "muted",
        label: "Outcome not named",
        body: "The daemon replied, but this page cannot name the outcome. Reload the plan to see whether it changed.",
    },
};

// Fixed wording per known reason. An unknown reason is never echoed.
const NOT_APPLIED_REASONS = {
    "a device action was refused": "A device action was refused, so the plan is not counted as applied.",
    "no lines to apply": "There were no lines to apply, so nothing was written.",
    "no lines were applied": "There were no lines to apply, so nothing was written.",
    "an unverified line": "A line could not be read back, so the plan is not counted as applied.",
};

const COMBINED_RESULTS = {
    applied: "combined, then applied",
    computed_only: "combined, then computed only",
    not_applied: "combined, then not applied",
    pending: "combined, then still pending",
};

const clock = new Intl.DateTimeFormat("en-GB", {hour: "2-digit", minute: "2-digit"});

function replyTime(value) {
    if (typeof value !== "string" || value === "") return "";
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? "" : clock.format(date);
}

function known(table, key) {
    return typeof key === "string" && Object.prototype.hasOwnProperty.call(table, key)
        ? table[key] : null;
}

function describeReply(status, body) {
    const code = known(OUTCOMES, body?.outcome) ? body.outcome : null;
    if (code) return {code, reason: body.reason, generated_at: body.generated_at};
    // The precedence lives on the route; these fallbacks only name its existing bodies.
    if (status === 504) return {code: "pending"};
    if (status === 503) return {code: "unavailable"};
    if (status >= 500) return {code: "failed"};
    return {code: "other", generated_at: body?.generated_at};
}

function outcomeCopy(outcome) {
    const code = outcome?.code ?? "other";
    const copy = known(OUTCOMES, code) ?? OUTCOMES.other;
    let body = copy.body ?? "";
    if (code === "not_applied") {
        body = known(NOT_APPLIED_REASONS, outcome?.reason)
            ?? "Not every line was read back, so the plan is not counted as applied.";
    } else if (code === "combined") {
        const shared = known(COMBINED_RESULTS, outcome?.reason);
        body = OUTCOMES.combined.body + (shared
            ? ` That reply ended: ${shared}.`
            : " The outcome of that reply is not known here.");
    }
    const at = replyTime(outcome?.generated_at);
    return {tone: copy.tone, label: copy.label, body, time: at ? `Reply at ${at}` : ""};
}

function OutcomeLine({outcome}) {
    const copy = outcomeCopy(outcome);
    return html`<p class=${`plan-outcome plan-outcome-line is-${copy.tone}`} role="status">
        <strong>${copy.label}:</strong> ${copy.body}
        ${copy.time ? html`<span class="plan-outcome-time">${copy.time}</span>` : null}
    </p>`;
}

function OutcomeCard({outcome, dismiss}) {
    const copy = outcomeCopy(outcome);
    return html`<div class=${`plan-outcome plan-outcome-card is-${copy.tone}`} role="status">
        <div class="plan-outcome-head">
            <strong>${copy.label}</strong>
            <button type="button" class="plan-outcome-dismiss" aria-label="Dismiss replan outcome"
                onClick=${dismiss}>Dismiss</button>
        </div>
        <span>${copy.body}</span>
        ${copy.time ? html`<span class="plan-outcome-time">${copy.time}</span>` : null}
    </div>`;
}

function Waiting({variant}) {
    if (variant === "B") {
        return html`<div class="plan-outcome plan-outcome-card is-pending" role="status">
            <strong>Waiting for the daemon</strong>
            <span>The request is queued; this page is waiting for a reply.</span>
        </div>`;
    }
    return html`<p class="plan-outcome plan-outcome-line is-pending" role="status">
        <strong>Waiting for the daemon…</strong>
    </p>`;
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
                // A fixed sentence below, never the response's own text.
            }
            onOutcome(describeReply(response.status, body));
            if (response.ok) await reload();
        } catch {
            onOutcome({code: "no_reply"});
        } finally {
            setBusy(false);
        }
    }
    const shown = busy ? html`<${Waiting} variant=${VARIANT}/>`
        : outcome ? (VARIANT === "B"
            ? html`<${OutcomeCard} outcome=${outcome} dismiss=${() => onOutcome(null)}/>`
            : html`<${OutcomeLine} outcome=${outcome}/>`)
        : null;
    return html`<div class="plan-controls">
        <button type="button" onClick=${replan} disabled=${disabled}>Replan</button>
        ${shown}
    </div>`;
}
