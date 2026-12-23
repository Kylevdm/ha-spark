import {html, useState, useEffect} from "../vendor/htm-3.1.1-preact-standalone.module.js";
import {utcToHousehold} from "../dates.js";
import {CarbonCard, carbonRows} from "./carbon.js";
import {BatteryCard, PlanCard} from "./cards.js";
import {planRange, todayRange} from "./chart.js";
import {Details, planFacts, todayFacts} from "./details.js";
import {PricesCard, SolarCard} from "./energy.js";
import {LinesList} from "./lines.js";
import {todaySoc} from "./soc.js";
import {RecordedBatteryCard, RecordedSolarCard} from "./today.js";

const VIEWS = [["now", "From now"], ["today", "Today so far"]];

// The moment the cards start at. A screen left open moves on each minute, and at once
// when it is looked at again.
function useNow() {
    const [now, setNow] = useState(() => Date.now());
    useEffect(() => {
        const update = () => setNow(Date.now());
        const timer = setInterval(update, 60000);
        document.addEventListener("visibilitychange", update);
        return () => {
            clearInterval(timer);
            document.removeEventListener("visibilitychange", update);
        };
    }, []);
    return now;
}

// Fetch display data once, then share it between the cards.
export function PlanParts({health, timeline, markers, config, onConfig, configFailed,
    dates: loaded}) {
    const now = useNow();
    const dates = loaded && {...loaded,
        now: utcToHousehold(new Date(now).toISOString(), loaded.timeZone)};
    const [view, setView] = useState("now");
    // One half-hour for every card, and the card it was chosen on.
    const [chosen, choose] = useState(null);
    const [selectedLine, selectLine] = useState(null);
    const [history, setHistory] = useState(null);
    const [historyFailed, setHistoryFailed] = useState(false);
    const [carbon, setCarbon] = useState(null);
    const [activity, setActivity] = useState(null);
    const [activityFailed, setActivityFailed] = useState(false);
    const available = health.daemon === "running"
        && health.configuration?.status !== "configuration_repair";
    const hasToday = !timeline
        || Date.parse(timeline.horizon_start) > Date.parse(timeline.today_start);
    const to = timeline?.horizon_start;
    useEffect(() => {
        selectLine(null);
        choose(null);
    }, [timeline]);
    useEffect(() => {
        setHistory(null);
        setHistoryFailed(false);
        if (!available || !hasToday) return;
        let active = true;
        async function load() {
            try {
                const range = to ? `&to=${encodeURIComponent(to)}` : "";
                const response = await fetch(`api/history?resolution=slot${range}`, {cache: "no-store"});
                if (!response.ok) throw new Error();
                const value = await response.json();
                if (active) setHistory(value);
            } catch {
                if (active) setHistoryFailed(true);
            }
        }
        void load();
        return () => { active = false; };
    }, [available, hasToday, to, timeline?.now]);
    useEffect(() => {
        setCarbon(null);
        if (!available || !config || !timeline) return;
        let active = true;
        async function load() {
            try {
                const response = await fetch("api/carbon", {cache: "no-store"});
                if (!response.ok) throw new Error();
                const value = await response.json();
                if (active) setCarbon(value);
            } catch {
                if (active) setCarbon({status: "unavailable", rows: [], attribution: ""});
            }
        }
        void load();
        return () => { active = false; };
    }, [available, config?.settings.carbon_region, config?.revision, timeline?.now]);
    useEffect(() => {
        setActivity(null);
        setActivityFailed(false);
        if (!available || !hasToday || !timeline) return;
        let active = true;
        async function load() {
            try {
                const response = await fetch("api/activity", {cache: "no-store"});
                if (!response.ok) throw new Error();
                const value = await response.json();
                if (active) setActivity(value);
            } catch {
                if (active) setActivityFailed(true);
            }
        }
        void load();
        return () => { active = false; };
    }, [available, hasToday, to, timeline?.now]);
    const recorded = available && hasToday ? todaySoc(activity, activityFailed, timeline) : null;
    const carbonProps = {health, carbon, config, onConfig, configFailed};
    if (!timeline) return html`<${CarbonCard} ...${carbonProps}/>`;
    const today = view === "today";
    const rows = carbonRows(carbon);
    const range = today ? todayRange(timeline, (history?.buckets ?? []).map(({start}) => start),
        dates.timeZone, now) : planRange(timeline, dates.timeZone, now);
    // A half-hour that has passed is no longer in the range, so its choice ends here.
    const cell = range?.cells.find(({at}) => at === chosen?.at);
    function card(name) {
        const facts = cell && chosen.card === name ? today
            ? todayFacts({cell, history, recorded, carbon: rows})
            : planFacts({timeline, range, cell, carbon: rows}) : null;
        return {range, dates, selected: cell?.at, onSelect: at => choose({at, card: name}),
            children: facts && html`<${Details} range=${range} cell=${cell} facts=${facts}
                dates=${dates}/>`};
    }
    function show(next) {
        if (next === view) return;
        setView(next);
        choose(null);
    }
    const plan = card("plan");
    const lines = html`<${LinesList} timeline=${timeline}
        selectedLine=${selectedLine} selectLine=${selectLine}/>`;
    // The carbon card keeps its place in both views, so a locked region save stays locked.
    return html`<div class="plan-cards">
        <div class="plan-period" role="group" aria-label="Chart period">
            ${VIEWS.map(([key, label]) => html`<button type="button" key=${key}
                aria-pressed=${view === key} onClick=${() => show(key)}>${label}</button>`)}
        </div>
        ${!today ? html`<div class="plan-view" key="now">
            <${PlanCard} timeline=${timeline} ...${plan} markers=${markers}
                selectedLine=${selectedLine}>${plan.children}${lines}<//>
            ${range ? html`
                <${BatteryCard} timeline=${timeline} ...${card("battery")}/>
                <${PricesCard} ...${card("prices")}/>
                <${SolarCard} ...${card("solar")}/>` : null}
        </div>` : !hasToday || !range ? html`<p key="none">${hasToday
            ? "Nothing is recorded for today yet." : "Today so far appears after the next plan."}</p>`
            : html`<div class="plan-view" key="today">
            <${RecordedBatteryCard} ...${card("battery")} recorded=${recorded}
                loading=${!activity && !activityFailed}/>
            <${RecordedSolarCard} ...${card("solar")} payload=${history}
                failed=${historyFailed}/>
        </div>`}
        <${CarbonCard} ...${{...card("carbon"), range: today && !hasToday ? null : range}}
            ...${carbonProps}/>
    </div>`;
}
