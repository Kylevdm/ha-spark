import {html, render, useState, useEffect, useCallback}
    from "./vendor/htm-3.1.1-preact-standalone.module.js";
import {Activity} from "./activity.js";
import {apiClientNavigationLocked} from "./api_clients.js";
import {dateFormat, formatDateTime, utcToHousehold} from "./dates.js";
import {HeaderStatus} from "./header.js";
import {Home} from "./home.js";
import {Mode} from "./mode.js";
import {Controls, OutcomeCard} from "./plan/controls.js";
import {PlanParts} from "./plan/registry.js";
import {PlanForecast, WhyAnswer, WhyLedger, WhyTimeline, WhyToggle} from "./plan/why.js";
import {SettingsScreen} from "./settings.js";
import {Statistics} from "./statistics.js";

const screens = ["home", "plan", "activity", "mode", "statistics", "settings"];

function screenFromHash() {
    const screen = location.hash.slice(2);
    return location.hash === `#/${screen}` && screens.includes(screen) ? screen : "home";
}

function CellSafety({banks}) {
    const entries = Object.entries(banks ?? {}).filter(([, bank]) => bank != null);
    if (entries.length === 0) return null;
    return html`<section class="plan-cell-safety" aria-label="Cell safety">
        <h2>Cell safety</h2>
        <ul>${entries.map(([bankId, bank]) => html`<li key=${bankId}>
            ${entries.length > 1 ? html`<strong>${bankId}</strong> ` : null}${bank.sentence}
        </li>`)}</ul>
    </section>`;
}

function Plan({health, config, onConfig, configFailed, dates}) {
    const [payload, setPayload] = useState(null);
    const [failed, setFailed] = useState(false);
    const [reloadCount, setReloadCount] = useState(0);
    const [whyView, setWhyView] = useState("Answer");
    const [selectedAnnotation, selectAnnotation] = useState(null);
    // #639: the replan outcome lives here, not in Controls, so the plan
    // reload after a replan (which unmounts Controls) never loses it.
    const [outcome, setOutcome] = useState(null);
    const repair = health.configuration?.status === "configuration_repair";
    useEffect(() => {
        if (repair || health.daemon !== "running") return;
        let active = true;
        setPayload(null);
        setFailed(false);
        selectAnnotation(null);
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
    if (!timeline) return html`<section><h1>Plan</h1>
        <${CellSafety} banks=${payload.cell_safety}/>
        <p>no plan yet</p>
        <${Controls} health=${health} reload=${() => setReloadCount(reloadCount + 1)}
            outcome=${outcome} onOutcome=${setOutcome}/>
        <${PlanParts} health=${health} timeline=${null} config=${config} onConfig=${onConfig}
            configFailed=${configFailed}/></section>`;
    const {headline, costs, why} = timeline;
    const annotations = why?.annotations ?? [];
    const annotated = whyView === "Timeline";
    const ledger = whyView === "Ledger";
    const markers = annotated ? {annotations, selectedAnnotation, selectAnnotation} : null;
    function selectView(view) {
        if (view === whyView) return;
        setWhyView(view);
        selectAnnotation(null);
    }
    return html`<section class=${ledger ? "plan-with-ledger" : null}>
        <h1>Plan</h1>
        <${CellSafety} banks=${payload.cell_safety}/>
        <${Controls} health=${health} reload=${() => setReloadCount(reloadCount + 1)}
            outcome=${outcome} onOutcome=${setOutcome}/>
        <section class=${whyView === "Answer" ? "why-answer" : "why-view"}
                 aria-labelledby="why-heading">
            <h2 id="why-heading">Why this plan</h2>
            <${WhyToggle} view=${whyView} selectView=${selectView}/>
            ${whyView === "Answer" && why && html`<${WhyAnswer} headline=${headline} why=${why}/>`}
            ${annotated && html`<${WhyTimeline} annotations=${annotations} now=${timeline.now}
                selected=${selectedAnnotation} select=${selectAnnotation} dates=${dates}/>`}
        </section>
        <p>Computed at <time datetime=${payload.generated_at}>${formatDateTime(
            utcToHousehold(payload.generated_at, dates.timeZone),
            dates.format, dates.now) || "—"}</time></p>
        <${PlanParts} health=${health} timeline=${timeline} markers=${markers}
            config=${config} onConfig=${onConfig} configFailed=${configFailed} dates=${dates}
            anchorView=${annotated || ledger ? whyView : null} chartAside=${ledger ? html`<${WhyLedger} why=${why}/>` : null}/>
        ${why && html`<${PlanForecast} costs=${costs} why=${why}/>`}
    </section>`;
}

function App() {
    const [screen, setScreen] = useState(screenFromHash);
    const [health, setHealth] = useState(null);
    const [failed, setFailed] = useState(false);
    const [config, setConfig] = useState(null);
    const [configFailed, setConfigFailed] = useState(false);
    useEffect(() => {
        async function loadConfig() {
            try {
                const response = await fetch("api/config", {cache: "no-store"});
                if (!response.ok) throw new Error();
                const value = await response.json();
                if (!value?.settings) throw new Error();
                setConfig(value);
            } catch {
                setConfigFailed(true);
            }
        }
        void loadConfig();
    }, []);
    const dates = {
        format: dateFormat(config?.settings.date_format),
        now: utcToHousehold(new Date().toISOString(), config?.settings.timezone),
        timeZone: config?.settings.timezone,
    };
    const refresh = useCallback(async () => {
        try {
            const response = await fetch("api/health", {cache: "no-store"});
            if (!response.ok) throw new Error("health unavailable");
            setHealth(await response.json());
            setFailed(false);
            return true;
        } catch {
            // Never leave stale authority controls available after a failed status read.
            setFailed(true);
            return false;
        }
    }, []);
    useEffect(() => {
        if (!screens.some(screen => location.hash === `#/${screen}`)) {
            location.replace("#/home");
        }
        const navigate = () => {
            if (apiClientNavigationLocked) {
                // Restore Settings without consuming the destination of Back.
                if (location.hash !== "#/settings") history.pushState(null, "", "#/settings");
                return;
            }
            setScreen(screenFromHash());
            void refresh();
        };
        addEventListener("hashchange", navigate);
        void refresh();
        return () => removeEventListener("hashchange", navigate);
    }, []);
    return html`<div class="shell">
        <nav aria-label="Main navigation">
            <strong>ha-spark</strong>
            <a href="#/home" aria-current=${screen === "home" ? "page" : null}>Home</a>
            <a href="#/plan" aria-current=${screen === "plan" ? "page" : null}>Plan</a>
            <a href="#/activity" aria-current=${screen === "activity" ? "page" : null}>Activity</a>
            <a href="#/mode" aria-current=${screen === "mode" ? "page" : null}>Mode</a>
            <a href="#/statistics" aria-current=${screen === "statistics" ? "page" : null}>Statistics</a>
            <a href="#/settings" aria-current=${screen === "settings" ? "page" : null}>Settings</a>
        </nav>
        <div class="workspace">
            <header aria-live="polite">
                ${failed ? html`<p>Could not load current authority. Refresh before requesting a change.
                    <button onClick=${refresh}>Refresh status</button></p>`
                    : health ? html`<${HeaderStatus} health=${health}/>`
                        : html`<p>Loading status…</p>`}
            </header>
            <main>${screen === "mode" && health
                ? html`<${Mode} health=${health} healthFailed=${failed} refresh=${refresh} dates=${dates}/>`
                : !failed && health ? screen === "home"
                ? html`<${Home} health=${health} refresh=${refresh} dates=${dates}/>`
                : screen === "activity"
                ? html`<${Activity} dates=${dates}/>`
                : screen === "statistics" ? html`<${Statistics} dates=${dates}
                    repair=${health.configuration?.status === "configuration_repair"}/>`
                : screen === "settings" ? html`<${SettingsScreen} dates=${dates}
                    config=${config} onConfig=${setConfig} configFailed=${configFailed}
                    repair=${health.configuration?.status === "configuration_repair"}/>`
                    : html`<${Plan} health=${health} config=${config} onConfig=${setConfig}
                        configFailed=${configFailed} dates=${dates}/>` : null}</main>
        </div>
    </div>`;
}

render(html`<${App}/>`, document.getElementById("app"));
