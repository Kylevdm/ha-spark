import {html, render, useState, useEffect, useCallback, useRef}
    from "./vendor/htm-3.1.1-preact-standalone.module.js";
import {Activity} from "./activity.js";
import {apiClientNavigationLocked} from "./api_clients.js";
import {dateFormat, formatDateTime, utcToHousehold} from "./dates.js";
import {headerStatus, StatusLine, StatusNotices} from "./header.js";
import {Home} from "./home.js";
import {Mode} from "./mode.js";
import {Navigation, screens} from "./nav.js";
import {Controls, OutcomeCard} from "./plan/controls.js";
import {PlanParts} from "./plan/registry.js";
import {PlanForecast, WhyAnswer, WhyLedger, WhyTimeline, WhyToggle} from "./plan/why.js";
import {SettingsScreen} from "./settings.js";
import {Statistics} from "./statistics.js";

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

// The replan outcome stands at the top of Plan and brings itself into view: the button
// that asked for it is at the foot of the screen.
function TopOutcome({outcome, dismiss}) {
    const ref = useRef(null);
    useEffect(() => ref.current?.scrollIntoView({block: "start"}), [outcome]);
    return html`<div class="plan-top-outcome" ref=${ref}>
        <${OutcomeCard} outcome=${outcome} dismiss=${dismiss}/></div>`;
}

function PlanFacts({health, computed}) {
    const {mode, fallbackOff} = headerStatus(health);
    const fallback = health.authority?.fallback?.active === true ? "Fallback active"
        : fallbackOff ? "Fallback off" : "Fallback unknown";
    return html`<p class="plan-facts"><span>Mode: ${mode}</span><span>${fallback}</span>
        ${computed}</p>`;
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
    // The card stays visible while the plan reloads and in the failed branch:
    // it is the only record of what the last replan did.
    const outcomeCard = outcome ? html`<${TopOutcome} outcome=${outcome}
        dismiss=${() => setOutcome(null)}/>` : null;
    const controls = html`<${Controls} health=${health}
        reload=${() => setReloadCount(reloadCount + 1)} onOutcome=${setOutcome}/>`;
    if (health.daemon !== "running") {
        return html`<section><h1>Plan</h1>${outcomeCard}<p>daemon not running</p>
            ${controls}</section>`;
    }
    if (failed) return html`<section><h1>Plan</h1>${outcomeCard}
        <p>Plan unavailable. Reload to try again.</p></section>`;
    if (!payload) return html`<section><h1>Plan</h1>${outcomeCard}<p>Loading plan…</p></section>`;
    const timeline = payload.timeline;
    if (!timeline) return html`<section><h1>Plan</h1>${outcomeCard}
        <p>no plan yet</p>
        <${PlanFacts} health=${health}/>
        <${CellSafety} banks=${payload.cell_safety}/>
        <${PlanParts} health=${health} timeline=${null} config=${config} onConfig=${onConfig}
            configFailed=${configFailed}/>
        ${controls}</section>`;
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
    return html`<section>
        <h1>Plan</h1>
        ${outcomeCard}
        ${why ? html`<p class="why-answer-summary">${why.summary}</p>` : null}
        <${PlanFacts} health=${health} computed=${html`<span>Computed at <time
            datetime=${payload.generated_at}>${formatDateTime(
                utcToHousehold(payload.generated_at, dates.timeZone),
                dates.format, dates.now) || "—"}</time></span>`}/>
        <${CellSafety} banks=${payload.cell_safety}/>
        <section class=${whyView === "Answer" ? "why-answer" : "why-view"}
                 aria-labelledby="why-heading">
            <h2 id="why-heading">Why this plan</h2>
            <${WhyToggle} view=${whyView} selectView=${selectView}/>
            ${whyView === "Answer" && why && html`<${WhyAnswer} headline=${headline} why=${why}/>`}
            ${annotated && html`<${WhyTimeline} annotations=${annotations} now=${timeline.now}
                selected=${selectedAnnotation} select=${selectAnnotation} dates=${dates}/>`}
        </section>
        <div class=${ledger ? "plan-columns is-ledger" : "plan-columns"}>
            ${ledger ? html`<${WhyLedger} why=${why}/>` : null}
            <${PlanParts} health=${health} timeline=${timeline} markers=${markers}
                config=${config} onConfig=${onConfig} configFailed=${configFailed}
                dates=${dates}/>
        </div>
        ${why && html`<${PlanForecast} costs=${costs} why=${why}/>`}
        ${controls}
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
        <header class="rail"><div class="rail-inner">
            <${Navigation} screen=${screen}/>
            <div class="rail-status" aria-live="polite">
                ${!failed && health ? html`<${StatusLine} health=${health}/>` : null}
            </div>
        </div></header>
        <div class="workspace">
            <div class="notices" aria-live="polite">
                ${failed ? html`<div class="header-notice">
                    <p>Could not load current authority. Refresh before requesting a change.</p>
                    <button onClick=${refresh}>Refresh status</button></div>`
                    : health ? html`<${StatusNotices} health=${health}/>`
                        : html`<p>Loading status…</p>`}
            </div>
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
