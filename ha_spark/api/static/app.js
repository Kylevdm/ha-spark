import {html, render, useState, useEffect, useRef, useCallback}
    from "./vendor/htm-3.1.1-preact-standalone.module.js";
import {mountMode} from "./mode.js";
import {Controls, OutcomeCard} from "./plan/controls.js";
import {PlanParts} from "./plan/registry.js";
import {number} from "./plan/axis.js";
import {SettingsScreen} from "./settings.js";
import {Statistics} from "./statistics.js";

const screens = ["plan", "mode", "statistics", "settings"];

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
    // #639: the replan outcome lives here, not in Controls, so the plan
    // reload after a replan (which unmounts Controls) never loses it.
    const [outcome, setOutcome] = useState(null);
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
            <${Controls} health=${health} reload=${() => setReloadCount(reloadCount + 1)}
                outcome=${outcome} onOutcome=${setOutcome}/>
        </section>`;
    }
    // The card stays visible while the plan reloads and in the failed branch:
    // it is the only record of what the last replan did.
    const outcomeCard = outcome ? html`<${OutcomeCard} outcome=${outcome}
        dismiss=${() => setOutcome(null)}/>` : null;
    if (failed) return html`<section><h1>Plan</h1>${outcomeCard}
        <p>Plan unavailable. Reload to try again.</p></section>`;
    if (!payload) return html`<section><h1>Plan</h1>${outcomeCard}<p>Loading plan…</p></section>`;
    const timeline = payload.timeline;
    if (!timeline) return html`<section><h1>Plan</h1><p>no plan yet</p>
        <${Controls} health=${health} reload=${() => setReloadCount(reloadCount + 1)}
            outcome=${outcome} onOutcome=${setOutcome}/>
        <${PlanParts} health=${health} timeline=${null}/></section>`;
    const {headline, costs} = timeline;
    return html`<section>
        <h1>Plan</h1>
        <${Controls} health=${health} reload=${() => setReloadCount(reloadCount + 1)}
            outcome=${outcome} onOutcome=${setOutcome}/>
        <p>Computed at <time datetime=${payload.generated_at}>${payload.generated_at}</time></p>
        <p>Model: ${timeline.model} · Strategy: ${timeline.strategy}</p>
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
    const authority = health?.authority;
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
                    <button onClick=${refresh}>Refresh status</button></p>` : health ? html`
                    <p>Operating mode: <strong>${health.operating_mode}</strong></p>
                    <p>Authority: ${health.operating_mode === "authority_unknown" ? "unknown" : "known"}
                        ${authority.save_failed ? " — save_failed; writes are blocked" : ""}</p>
                    <p>Fallback: ${JSON.stringify(authority.fallback)}</p>
                    ${health.configuration?.status === "configuration_repair"
                        ? html`<p>Stored authority suspended — configuration repair</p>` : null}
                    ${health.daemon === "unavailable" ? html`<p>daemon not running</p>` : null}
                ` : html`<p>Loading status…</p>`}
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
