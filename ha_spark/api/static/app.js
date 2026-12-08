import {html, render, useState, useEffect, useRef, useCallback}
    from "./vendor/htm-3.1.1-preact-standalone.module.js";
import {mountMode} from "./mode.js";
import {Controls} from "./plan/controls.js";
import {PlanParts} from "./plan/registry.js";
import {number} from "./plan/axis.js";
import {SettingsScreen} from "./settings.js";
import {Statistics} from "./statistics.js";

const screens = ["plan", "mode", "statistics", "settings"];

// Throwaway prototype switch for #852: A (default) or B from ?proto=.
const PROTO = (() => {
    try {
        return new URLSearchParams(location.search).get("proto") === "B" ? "B" : "A";
    } catch {
        return "A";
    }
})();

// Fixed code-to-word tables. An unknown code gets the fixed other entry and is
// never echoed; nothing here is built from payload text.
export const MODES = {
    observe: {word: "Observe", detail: "plans are shown but nothing is written"},
    protect: {word: "Protect", detail: "the battery is kept from feeding the car"},
    optimise: {word: "Optimise", detail: "the full plan runs"},
    authority_unknown: {word: "Authority unknown", detail: "nothing is written"},
};
const UNKNOWN_MODE = {word: "Authority unknown", detail: "nothing is written"};

export const FALLBACK_CAUSES = {
    soc_integrity: "the battery level could not be trusted when fallback started",
    addon_liveness: "the add-on lost contact with the integration",
};
export const FALLBACK_OTHER = "fallback active (other cause)";

const SAVE_FAILED = "The authority store failed to save — writes are blocked.";
const REPAIR = "Configuration repair — protection and optimisation are suspended.";
const DAEMON_STOPPED = "The plan daemon is not running.";

export function modeWord(code) {
    return (MODES[code] ?? UNKNOWN_MODE).word;
}

function modeSentence(code) {
    const mode = MODES[code] ?? UNKNOWN_MODE;
    return `Operating mode: ${mode.word} — ${mode.detail}.`;
}

export function fallbackCauseWords(cause) {
    return FALLBACK_CAUSES[cause] ?? FALLBACK_OTHER;
}

export function fallbackSentence(fallback) {
    if (fallback?.active !== true) return "Fallback charging is not active.";
    const causes = (Array.isArray(fallback.causes) ? fallback.causes : []).map(fallbackCauseWords);
    if (causes.length === 0) return "Fallback charging is active, but no cause was recorded.";
    return `Fallback charging is active — ${causes.join("; ")}.`;
}

function transitionSentence(health) {
    const authority = health.authority ?? {};
    const target = authority.transition?.target ?? authority.transition_target;
    if (target == null) return null;
    return `Changing to ${modeWord(target)} — in progress; the mode stays `
        + `${modeWord(health.operating_mode)} until it finishes.`;
}

function repairActive(health) {
    return health.configuration?.status === "configuration_repair";
}

function fallbackActive(health) {
    return health.authority?.fallback?.active === true;
}

function SentenceHeader({health}) {
    const authority = health.authority ?? {};
    const transition = transitionSentence(health);
    return html`<div class="header-lines">
        <p>${modeSentence(health.operating_mode)}</p>
        ${transition == null ? null : html`<p>${transition}</p>`}
        <p>${fallbackSentence(authority.fallback)}</p>
        ${authority.save_failed ? html`<p>${SAVE_FAILED}</p>` : null}
        ${repairActive(health) ? html`<p>${REPAIR}</p>` : null}
        ${health.daemon === "unavailable" ? html`<p>${DAEMON_STOPPED}</p>` : null}
    </div>`;
}

function QuietHeader({health}) {
    const authority = health.authority ?? {};
    const notices = [];
    if (fallbackActive(health)) notices.push(fallbackSentence(authority.fallback));
    const transition = transitionSentence(health);
    if (transition != null) notices.push(transition);
    if (authority.save_failed) notices.push(SAVE_FAILED);
    if (repairActive(health)) notices.push(REPAIR);
    if (health.daemon === "unavailable") notices.push(DAEMON_STOPPED);
    if (health.operating_mode === "authority_unknown") {
        notices.push("Authority unknown — nothing is written.");
    }
    return html`<div class="header-quiet">
        <p class="header-bar"><strong>${modeWord(health.operating_mode)}</strong>
            · ${fallbackActive(health) ? "fallback on" : "fallback off"}</p>
        ${notices.length === 0 ? null : html`<div class="header-notice">
            ${notices.map((notice, i) => html`<p key=${i}>${notice}</p>`)}
        </div>`}
    </div>`;
}

function HeaderBody({health}) {
    return PROTO === "B" ? html`<${QuietHeader} health=${health}/>`
        : html`<${SentenceHeader} health=${health}/>`;
}

function screenFromHash() {
    const screen = location.hash.slice(2);
    return location.hash === `#/${screen}` && screens.includes(screen) ? screen : "plan";
}

function Mode({health, refresh}) {
    const root = useRef(null);
    const repair = health.configuration?.status;
    useEffect(() => mountMode(root.current, health, refresh), [health.daemon, repair]);
    return html`<div ref=${root}></div>`;
}

function Plan({health}) {
    const [payload, setPayload] = useState(null);
    const [failed, setFailed] = useState(false);
    const [reloadCount, setReloadCount] = useState(0);
    const repair = health.configuration?.status === "configuration_repair";
    useEffect(() => {
        if (repair || health.daemon !== "running") return;
        let active = true;
        setPayload(null);
        setFailed(false);
        async function load() {
            try {
                const response = await fetch("api/plan", {cache: "no-store"});
                if (!response.ok) throw new Error("plan unavailable");
                const result = await response.json();
                if (active) setPayload(result);
            } catch {
                if (active) setFailed(true);
            }
        }
        void load();
        return () => { active = false; };
    }, [repair, health.daemon, health.plan_at, reloadCount]);
    if (repair) {
        return html`<section><h1>Plan</h1><p>Configuration needs repair. Import a valid
            configuration with the CLI: <code>ha-spark config import FILE</code>.</p></section>`;
    }
    if (health.daemon !== "running") {
        return html`<section><h1>Plan</h1><p>daemon not running</p>
            <${Controls} health=${health} reload=${() => setReloadCount(reloadCount + 1)}/>
        </section>`;
    }
    if (failed) return html`<section><h1>Plan</h1><p>Plan unavailable. Reload to try again.</p></section>`;
    if (!payload) return html`<section><h1>Plan</h1><p>Loading plan…</p></section>`;
    const timeline = payload.timeline;
    if (!timeline) return html`<section><h1>Plan</h1><p>no plan yet</p>
        <${Controls} health=${health} reload=${() => setReloadCount(reloadCount + 1)}/>
        <${PlanParts} health=${health} timeline=${null}/></section>`;
    const {headline, costs} = timeline;
    return html`<section>
        <h1>Plan</h1>
        <${Controls} health=${health} reload=${() => setReloadCount(reloadCount + 1)}/>
        <p>Computed at <time datetime=${payload.generated_at}>${payload.generated_at}</time></p>
        <dl class="plan-headline">
            <div><dt>Battery SoC</dt><dd>${number(headline.soc_now, 0)} %</dd></div>
            <div><dt>Target SoC</dt><dd>${number(headline.target_soc, 0)} %</dd></div>
            <div><dt>Charge needed</dt><dd>${number(headline.required_kwh, 2)} kWh</dd></div>
            <div><dt>Minimum SoC</dt><dd>${number(headline.min_soc, 0)} %</dd></div>
            <div><dt>Battery capacity</dt><dd>${number(headline.capacity_kwh, 1)} kWh</dd></div>
        </dl>
        <dl class="plan-costs">
            <div><dt>Planned cost</dt><dd>£ ${number(costs.planned, 2)}</dd></div>
            <div><dt>Without battery</dt><dd>£ ${number(costs.baseline, 2)}</dd></div>
            ${costs.export_revenue != null && costs.export_revenue !== 0 ? html`
                <div><dt>Export revenue</dt><dd>£ ${number(costs.export_revenue, 2)}</dd></div>` : null}
        </dl>
        <${PlanParts} health=${health} timeline=${timeline}/>
    </section>`;
}

function App() {
    const [screen, setScreen] = useState(screenFromHash);
    const [health, setHealth] = useState(null);
    const [failed, setFailed] = useState(false);
    const refresh = useCallback(async () => {
        try {
            const response = await fetch("api/health", {cache: "no-store"});
            if (!response.ok) throw new Error("health unavailable");
            setHealth(await response.json());
            setFailed(false);
        } catch {
            // Never leave stale authority controls available after a failed status read.
            setFailed(true);
        }
    }, []);
    useEffect(() => {
        if (!screens.some(screen => location.hash === `#/${screen}`)) {
            location.replace("#/plan");
        }
        const navigate = () => { setScreen(screenFromHash()); void refresh(); };
        addEventListener("hashchange", navigate);
        void refresh();
        return () => removeEventListener("hashchange", navigate);
    }, []);
    return html`<div class="shell">
        <nav aria-label="Main navigation">
            <strong>ha-spark</strong>
            <a href="#/plan" aria-current=${screen === "plan" ? "page" : null}>Plan</a>
            <a href="#/mode" aria-current=${screen === "mode" ? "page" : null}>Mode</a>
            <a href="#/statistics" aria-current=${screen === "statistics" ? "page" : null}>Statistics</a>
            <a href="#/settings" aria-current=${screen === "settings" ? "page" : null}>Settings</a>
        </nav>
        <div class="workspace">
            <header aria-live="polite">
                ${failed ? html`<p>Could not load current authority. Refresh before requesting a change.
                    <button onClick=${refresh}>Refresh status</button></p>`
                    : health ? html`<${HeaderBody} health=${health}/>`
                        : html`<p>Loading status…</p>`}
            </header>
            <main>${!failed && health ? screen === "mode"
                ? html`<${Mode} health=${health} refresh=${refresh}/>`
                : screen === "statistics" ? html`<${Statistics}
                    repair=${health.configuration?.status === "configuration_repair"}/>`
                : screen === "settings" ? html`<${SettingsScreen}
                    repair=${health.configuration?.status === "configuration_repair"}/>`
                    : html`<${Plan} health=${health}/>` : null}</main>
        </div>
    </div>`;
}

render(html`<${App}/>`, document.getElementById("app"));
