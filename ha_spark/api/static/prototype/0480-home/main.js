import {html, render, useState, useEffect}
    from "../../vendor/htm-3.1.1-preact-standalone.module.js";
import {FIXTURES, STATES} from "./fixtures.js";
import {fallbackSentence, modeDetail, modeWord} from "./format.js";
import {VariantA, VariantB, VariantC} from "./variants.js";

const VARIANTS = {
    A: {concept: "One-glance hero", component: VariantA},
    B: {concept: "Status ledger", component: VariantB},
    C: {concept: "Timeline cards", component: VariantC},
};
const VARIANT_ORDER = ["A", "B", "C"];
const DEFAULT_STATE = STATES[0].key;

function readQuery() {
    const params = new URLSearchParams(location.search);
    const variant = VARIANT_ORDER.includes(params.get("variant"))
        ? params.get("variant") : VARIANT_ORDER[0];
    const state = STATES.some(entry => entry.key === params.get("state"))
        ? params.get("state") : DEFAULT_STATE;
    return {variant, state};
}

function Header({health}) {
    const authority = health.authority ?? {};
    const transition = authority.transition;
    const repair = health.configuration?.status === "configuration_repair";
    return html`<header aria-live="polite">
        <p>Operating mode: <strong>${modeWord(health.operating_mode)}</strong>
            — ${modeDetail(health.operating_mode)}.</p>
        ${transition == null ? null : html`<p>Changing to ${modeWord(transition.target)}
            — in progress; the mode stays ${modeWord(health.operating_mode)}
            until it finishes.</p>`}
        <p>${fallbackSentence(authority.fallback)}</p>
        ${authority.save_failed
            ? html`<p>The authority store failed to save — writes are blocked.</p>` : null}
        ${repair
            ? html`<p>Configuration repair — protection and optimisation are suspended.</p>` : null}
        ${health.daemon === "running"
            ? null : html`<p>The plan daemon is not running.</p>`}
    </header>`;
}

function Switcher({variant, state, setState, cycle}) {
    return html`<div class="proto-switcher" role="group" aria-label="Prototype controls">
        <button type="button" class="proto-prev" aria-label="Previous variant"
            onClick=${() => cycle(-1)}>←</button>
        <span class="proto-switcher-label">${variant} — ${VARIANTS[variant].concept}</span>
        <button type="button" class="proto-next" aria-label="Next variant"
            onClick=${() => cycle(1)}>→</button>
        <label class="proto-switcher-state">
            <span>State</span>
            <select value=${state} onChange=${event => setState(event.currentTarget.value)}>
                ${STATES.map(entry => html`<option key=${entry.key} value=${entry.key}>
                    ${entry.label}</option>`)}
            </select>
        </label>
    </div>`;
}

function App() {
    const initial = readQuery();
    const [variant, setVariant] = useState(initial.variant);
    const [state, setState] = useState(initial.state);
    const fixture = FIXTURES[state];
    const [age, setAge] = useState(fixture.updated_s_ago);

    const cycle = direction => {
        const index = VARIANT_ORDER.indexOf(variant);
        const next = (index + direction + VARIANT_ORDER.length) % VARIANT_ORDER.length;
        setVariant(VARIANT_ORDER[next]);
    };

    useEffect(() => {
        setAge(FIXTURES[state].updated_s_ago);
    }, [state]);

    useEffect(() => {
        const timer = setInterval(() => {
            if (document.visibilityState === "hidden") return;
            // The real Home refreshes every 60 s while the tab is visible.
            setAge(current => (current >= 60 ? 0 : current + 1));
        }, 1000);
        return () => clearInterval(timer);
    }, []);

    useEffect(() => {
        const params = new URLSearchParams(location.search);
        params.set("variant", variant);
        params.set("state", state);
        try {
            history.replaceState(
                null, "", `${location.pathname}?${params.toString()}${location.hash}`,
            );
        } catch {
            // A page opened straight from disk may refuse a URL rewrite; the view still works.
        }
    }, [variant, state]);

    useEffect(() => {
        const onKey = event => {
            if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
            const tag = event.target?.tagName;
            if (tag === "SELECT" || tag === "INPUT" || tag === "TEXTAREA") return;
            if (event.key === "ArrowLeft") {
                event.preventDefault();
                cycle(-1);
            } else if (event.key === "ArrowRight") {
                event.preventDefault();
                cycle(1);
            }
        };
        addEventListener("keydown", onKey);
        return () => removeEventListener("keydown", onKey);
    }, [variant]);

    const Screen = VARIANTS[variant].component;
    return html`<div class="proto-page">
        <div class="shell">
            <nav aria-label="Main navigation">
                <strong>ha-spark</strong>
                <a href="#/home" aria-current="page">Home</a>
                <a href="#/activity">Activity</a>
                <a href="#/plan">Plan</a>
                <a href="#/mode">Mode</a>
                <a href="#/statistics">Statistics</a>
                <a href="#/settings">Settings</a>
            </nav>
            <div class="workspace">
                <${Header} health=${fixture.health}/>
                <main class="proto-main">
                    <${Screen} fixture=${fixture} age=${age}
                        refresh=${() => setAge(0)}/>
                </main>
            </div>
        </div>
        <${Switcher} variant=${variant} state=${state}
            setState=${setState} cycle=${cycle}/>
    </div>`;
}

render(html`<${App}/>`, document.getElementById("app"));
