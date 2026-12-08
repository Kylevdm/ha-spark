import {html} from "./vendor/htm-3.1.1-preact-standalone.module.js";

const modes = new Map([
    ["observe", "Observe"], ["protect", "Protect"], ["optimise", "Optimise"],
]);
const fallbackCauses = new Map([
    ["soc_integrity", "SoC reading not trusted"],
    ["addon_liveness", "the integration lost contact with the add-on"],
]);

export function modeWord(mode) {
    return modes.get(mode) ?? "Other mode";
}

export function fallbackCauseWord(cause) {
    return fallbackCauses.get(cause) ?? "other cause";
}

export function fallbackCauseSentence(cause) {
    if (cause === "soc_integrity") return "The battery level could not be trusted.";
    if (cause === "addon_liveness") return "The integration lost contact with ha-spark.";
    return "Fallback charging is active for another reason.";
}

export function fallbackSentence(fallback) {
    if (fallback?.active !== true) return null;
    const causes = Array.isArray(fallback.causes) ? fallback.causes : [];
    const words = [...new Set(causes.map(fallbackCauseWord))];
    return words.length ? `Fallback charging is active: ${words.join("; ")}.`
        : "Fallback charging is active, but no cause was recorded.";
}

export function transitionSentence(authority) {
    const target = authority?.transition?.target ?? authority?.transition_target;
    if (target == null && authority?.transition == null && authority?.transition_state !== "pending") {
        return null;
    }
    const mode = modes.get(target);
    return mode ? `A change to ${mode} is in progress.` : "A mode change is in progress.";
}

export function headerStatus(health) {
    const authority = health.authority;
    const mode = modes.get(health.operating_mode);
    const notices = [fallbackSentence(authority?.fallback), transitionSentence(authority)];
    if (!mode) notices.push("No changes are applied until the operating mode is known.");
    if (authority?.save_failed === true) {
        notices.push("The authority store could not be saved, so writes are blocked.");
    }
    if (health.configuration?.status === "configuration_repair") {
        notices.push("Stored authority is suspended while the configuration needs repair.");
    }
    if (health.daemon === "unavailable") notices.push("The plan daemon is not running.");
    return {
        mode: mode ?? "Unknown",
        // An unknown mode means the fallback state is unknown too (contract.py hard-codes
        // active=false then), so never call it "off".
        fallbackOff: mode != null && authority?.fallback?.active === false,
        notices: notices.filter(Boolean),
    };
}

export function HeaderStatus({health}) {
    const {mode, fallbackOff, notices} = headerStatus(health);
    return html`<p class="header-bar">Operating mode: <strong>${mode}</strong>
        ${fallbackOff ? " · Fallback off" : null}</p>
        ${notices.length ? html`<div class="header-notice">
            ${notices.map(notice => html`<p key=${notice}>${notice}</p>`)}
        </div>` : null}`;
}
