// Home's two chart cards (#1081): Plan's own cards, from GET api/plan. The status decides
// whether the SoC is trusted and which plan is current; the plan only fills the charts.
import {html, useEffect, useState}
    from "./vendor/htm-3.1.1-preact-standalone.module.js";
import {BatteryCard, PlanCard, socTrusted} from "./plan/cards.js";

export const CHARTS_TEXT = {
    loading: "Loading charts…",
    unavailable: "Charts unavailable",
    link: "See the whole day",
};

// The plan without anything that rests on the SoC, whatever api/plan still carries: only
// what is copied here reaches the cards. Holds don't depend on the SoC.
export function maskTimeline(timeline, reason) {
    return {
        now: timeline.now,
        slot_minutes: timeline.slot_minutes,
        slots: timeline.slots.map(({start, actions}) =>
            ({start, actions: actions.filter(action => action === "hold")})),
        lines: (timeline.lines ?? []).filter(({kind}) => kind === "hold")
            .map(({kind, start, end}) => ({kind, start, end})),
        headline: {},
        why: {soc_trusted: false, soc_reason: reason},
    };
}

// The cards start at now, so a screen left open moves on each minute, and at once when it
// is looked at again.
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

//   trusted   the status's word on the plan's SoC
//   hidden    why the battery's own reading isn't shown, or null when it is
//   state     the word for a plan that isn't running: "Not applied" or "Paused"
export function HomeCharts({generatedAt, trusted, hidden, state, dates, reloadCount}) {
    const now = useNow();
    const [read, setRead] = useState(null);
    // One read for each plan, change of trust and Refresh. A failed one waits for the next.
    const key = `${generatedAt} ${trusted} ${reloadCount}`;

    useEffect(() => {
        let active = true;
        async function load() {
            let result = null;
            try {
                const response = await fetch("api/plan", {cache: "no-store"});
                if (response.ok) result = await response.json();
            } catch {
                result = null;
            }
            if (active) setRead({key, result});
        }
        void load();
        return () => { active = false; };
    }, [key]);

    if (read?.key !== key) return html`<p class="home-charts-line">${CHARTS_TEXT.loading}</p>`;
    const {result} = read;
    // Another plan's charts would contradict the rows above them.
    const same = result != null && Date.parse(result.generated_at) === Date.parse(generatedAt);
    const timeline = same ? result.timeline : null;
    if (same && !timeline?.slots?.length) return null;
    // A masked plan looks like an empty one, so it never stands in for a trusted one.
    if (!same || (trusted && !socTrusted(timeline))) {
        return html`<p class="home-charts-line">${CHARTS_TEXT.unavailable}</p>`;
    }
    const reason = (!socTrusted(timeline) && timeline.why?.soc_reason) || hidden;
    const masked = maskTimeline(timeline, reason);
    return html`<div class=${state == null ? "home-charts" : "home-charts is-greyed"}>
        ${state == null ? null : html`<p class="home-charts-state"><span class="home-chip">${
            state}</span></p>`}
        <${PlanCard} timeline=${trusted ? timeline : masked} dates=${dates} now=${now}/>
        <${BatteryCard} timeline=${trusted && hidden == null ? timeline : masked}
            dates=${dates} now=${now}/>
        <p class="home-charts-link"><a href="#/plan">${CHARTS_TEXT.link}</a></p>
    </div>`;
}
