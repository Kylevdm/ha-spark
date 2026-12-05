// #854: Home, the status ledger. Every fact and sentence comes from the
// /api/status payload or the one-source helpers in header.js; this module
// holds only short code→word tables (each with a fixed "other" entry that
// never echoes the code), the owner-fixed UI-state strings, and the
// visible-refresh helper. Variant B: the header bar carries the mode, so
// there is no Mode row here.
import {html, useEffect, useState}
    from "./vendor/htm-3.1.1-preact-standalone.module.js";
import {fallbackSentence} from "./header.js";

// snapshot_v4.Device.reason codes.
const DEVICE_REASONS = {
    unvalidated_identity: "the inverter's identity has not been validated",
    identity_read_failed: "the inverter's identity could not be read",
    v2_tou_firmware: "the firmware has a known time-of-use fault",
    caching_on: "gateway caching is on",
    gateway_not_owned: "ha-spark does not own the gateway",
    unreachable: "the device could not be reached",
    held_identity_remapped: "the held identity was remapped",
    other: "an unlisted reason",
};

// contract.link_view states.
const LINK_WORDS = {
    connected: "Connected",
    unreachable: "Unreachable",
    never_connected: "Never connected",
    version_skew: "Version mismatch",
    other: "Unknown",
};

function tableWords(table, code) {
    return Object.hasOwn(table, code) ? table[code] : table.other;
}

// The owner-fixed UI-state labels: no fact sentence is built in JavaScript.
export const HOME_TEXT = {
    noPlan: "No plan yet.",
    nextWillAppear: "The next plan will appear here.",
    noNext: "No further change is scheduled.",
    nothingApplied: "The last plan is shown, but nothing is being applied right now.",
    noSocYet: "No battery reading yet.",
    socHiddenUntilConnected:
        "The battery reading is shown only while the integration link is connected.",
    statusUnavailable: "Status unavailable. Reload to try again.",
};

export function deviceReasonWords(reason) {
    return tableWords(DEVICE_REASONS, reason);
}

export function linkWords(state) {
    return tableWords(LINK_WORDS, state);
}

export function ageWords(seconds) {
    if (seconds == null) return "unknown";
    const total = Math.max(0, Math.round(seconds));
    if (total < 60) return `${total} s`;
    const minutes = Math.floor(total / 60);
    if (minutes < 60) return `${minutes} min`;
    const hours = Math.floor(minutes / 60);
    const rest = minutes % 60;
    return rest > 0 ? `${hours} h ${rest} min` : `${hours} h`;
}

const timeFormat = new Intl.DateTimeFormat(undefined, {
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const weekdayFormat = new Intl.DateTimeFormat(undefined, {
    weekday: "short", day: "numeric", month: "short",
});

export function clock(instant) {
    return instant == null ? "—" : timeFormat.format(new Date(instant));
}

function dayKey(value) {
    const date = new Date(value);
    return `${date.getFullYear()}-${date.getMonth()}-${date.getDate()}`;
}

export function whenLabel(instant, now) {
    if (instant == null) return "—";
    const day = dayKey(instant);
    if (day === dayKey(now)) return `${clock(instant)} today`;
    const tomorrow = new Date(now);
    tomorrow.setDate(tomorrow.getDate() + 1);
    if (day === dayKey(tomorrow)) return `${clock(instant)} tomorrow`;
    return `${weekdayFormat.format(new Date(instant))} at ${clock(instant)}`;
}

// One refresh loop for Home: status and health re-fetch every 60 s while the
// tab is visible, not while hidden, once immediately on becoming visible
// again, and never after stop() (leaving Home). Pure injections so the logic
// runs under node with fake timers and a stubbed visibilityState.
export function startVisibleRefresh({
    isVisible = () => document.visibilityState === "visible",
    onTick,
    intervalMs = 60_000,
    addEventListener = (type, listener) => document.addEventListener(type, listener),
    removeEventListener = (type, listener) => document.removeEventListener(type, listener),
    startTimer = (callback) => setInterval(callback, intervalMs),
    stopTimer = (handle) => clearInterval(handle),
} = {}) {
    if (typeof onTick !== "function") throw new TypeError("onTick is required");
    let handle = null;
    const clear = () => {
        if (handle != null) {
            stopTimer(handle);
            handle = null;
        }
    };
    const schedule = () => {
        if (handle == null) handle = startTimer(onTick);
    };
    const onVisibilityChange = () => {
        if (isVisible()) {
            // One fetch on becoming visible, then the 60 s cadence resumes.
            if (handle == null) onTick();
            schedule();
        } else {
            clear();
        }
    };
    if (isVisible()) schedule();
    addEventListener("visibilitychange", onVisibilityChange);
    return () => {
        removeEventListener("visibilitychange", onVisibilityChange);
        clear();
    };
}

// The SoC row reads only the payload's `soc` block: the percentage appears
// only for a trusted reading (the server already withholds it otherwise).
function socText(soc) {
    if (soc.pct != null) {
        return {value: Math.round(soc.pct), warn: false,
                detail: `Trusted; checked ${ageWords(soc.age_s)} ago.`};
    }
    if (soc.reason != null) {
        return {value: null, warn: true, detail: `Not trusted — ${soc.reason}.`};
    }
    if (soc.status == null) return {value: null, warn: false, detail: HOME_TEXT.noSocYet};
    // A trusted reading whose value the server withheld: the integration link
    // is not connected, so the native reading is not shown.
    return {value: null, warn: true, detail: HOME_TEXT.socHiddenUntilConnected};
}

function linkDetail(link) {
    switch (link.state) {
        case "connected":
        case "unreachable":
            return link.snapshot_age_s == null
                ? "No snapshot received yet."
                : `Last snapshot ${ageWords(link.snapshot_age_s)} old.`;
        case "version_skew":
            return "The integration and the add-on are not on the same version.";
        case "never_connected":
            return "The integration has not connected to this site.";
        default:
            return "No link information is available.";
    }
}

function Row({label, children, warn = false}) {
    return html`<div class=${warn ? "home-row home-row-warn" : "home-row"}>
        <dt>${label}</dt>
        <dd>${children}</dd>
    </div>`;
}

function PlanRows({plan, now, greyed}) {
    const ledger = greyed ? "home-ledger home-plan is-greyed" : "home-ledger home-plan";
    // Untrusted SoC: one masked sentence for both facts, shown once. A
    // fallback in charge keeps its sentence as Now and carries the masked
    // line beneath it; the plan's own Now and Next are not repeated.
    if (plan.soc_trusted !== true) {
        const masked = plan.now?.sentence ?? "—";
        const fallback = plan.fallback == null ? null
            : fallbackSentence({active: true, causes: plan.fallback.causes ?? []});
        return html`<dl class=${ledger} aria-label="Now and next">
                        ${fallback == null ? html`<${Row} label="Now and next">${masked}<//>`
                : html`<${Row} label="Now">${fallback}
                    <span class="home-paused">${masked}</span><//>`}
        </dl>`;
    }
    const fallback = plan.fallback == null ? null
        : fallbackSentence({active: true, causes: plan.fallback.causes ?? []});
    const nowRow = fallback == null
        ? html`<${Row} label="Now">${plan.now?.sentence ?? "—"}<//>`
        : html`<${Row} label="Now">${fallback}${plan.now?.sentence == null ? null : html`<span
                class="home-paused"><span class="home-chip">Paused</span>
                ${plan.now.sentence}</span>`}<//>`;
    const nextRow = plan.next == null
        ? html`<${Row} label="Next">${HOME_TEXT.noNext}<//>`
        : html`<${Row} label="Next">
            <time class="home-muted" datetime=${plan.next.at}>
                ${whenLabel(plan.next.at, now)}</time> — ${plan.next.sentence}
        <//>`;
    return html`<dl class=${ledger} aria-label="Now and next">
        ${nowRow}${nextRow}
    </dl>`;
}

function SiteRows({status}) {
    const link = status.link ?? {};
    const soc = socText(status.soc ?? {});
    const rows = [html`<${Row} label="SoC" warn=${soc.warn}>
        ${soc.value == null ? null : html`<strong>${soc.value}%</strong> — `}
        ${soc.detail}
    <//>`];
    if (link.authority_owner === "integration") {
        rows.push(html`<${Row} label="Integration link">
            <strong>${linkWords(link.state)}</strong>
            <span class="home-muted"> ${linkDetail(link)}</span>
        <//>`);
    }
    const devices = (link.devices ?? []).filter(device => device.validation === "read_only");
    if (devices.length > 0) {
        rows.push(html`<${Row} label="Devices">
            <ul class="home-devices">${devices.map(device => html`<li key=${device.id}>
                <strong>${device.id}</strong> is read-only: ${deviceReasonWords(device.reason)}.
            </li>`)}</ul>
        <//>`);
    }
    return html`<dl class="home-ledger home-site" aria-label="This site">${rows}</dl>`;
}

export function Home({health, refresh}) {
    const repair = health.configuration?.status === "configuration_repair";
    const [status, setStatus] = useState(null);
    const [loadedAt, setLoadedAt] = useState(null);
    const [failed, setFailed] = useState(false);
    const [reloadCount, setReloadCount] = useState(0);

    useEffect(() => {
        if (repair || health.daemon !== "running") return;
        let active = true;
        setFailed(false);
        async function load() {
            try {
                const response = await fetch("api/status", {cache: "no-store"});
                if (!response.ok) throw new Error("status unavailable");
                const result = await response.json();
                if (!active) return;
                setStatus(result);
                setLoadedAt(new Date());
                setFailed(false);
            } catch {
                // Never show the last payload as current after a failed read.
                if (active) setFailed(true);
            }
        }
        void load();
        const stopRefresh = startVisibleRefresh({
            onTick: () => {
                void load();
                void refresh();
            },
        });
        return () => {
            active = false;
            stopRefresh();
        };
    }, [repair, health.daemon, health.plan_at, reloadCount]);

    // One reload action for the Refresh button; #857 extends it with the
    // savings fetch.
    const reload = () => {
        setReloadCount(count => count + 1);
        void refresh();
    };

    if (repair) {
        return html`<section class="home"><h1>Home</h1><p>Configuration needs repair. Import a
            valid configuration with the CLI: <code>ha-spark config import FILE</code>.</p>
        </section>`;
    }
    if (health.daemon !== "running") {
        return html`<section class="home"><h1>Home</h1><p>daemon not running</p></section>`;
    }
    if (failed) {
        return html`<section class="home"><h1>Home</h1>
            <p>${HOME_TEXT.statusUnavailable}</p>
            <button type="button" onClick=${reload}>Refresh</button>
        </section>`;
    }
    if (status == null) {
        return html`<section class="home"><h1>Home</h1><p>Loading status…</p></section>`;
    }

    const plan = status.plan;
    // Missing or non-boolean `applied` is never read as applied.
    const greyed = plan != null && plan.applied !== true;
    // #857 adds the savings section here; until then Home is the status
    // column alone at every width.
    return html`<section class="home" aria-label="Home status">
        <h1>Home</h1>
        ${greyed ? html`<p class="home-notice" role="status">${HOME_TEXT.nothingApplied}</p>`
            : null}
        ${plan == null ? html`<dl class="home-ledger home-plan" aria-label="Now and next">
            <${Row} label="Now">${HOME_TEXT.noPlan}<//>
            <${Row} label="Next">${HOME_TEXT.nextWillAppear}<//>
        </dl>` : html`<${PlanRows} plan=${plan} now=${loadedAt ?? new Date()}
            greyed=${greyed}/>`}
        <${SiteRows} status=${status}/>
        <p class="home-update">
            ${loadedAt == null ? null
                : html`<span>Updated at ${clock(loadedAt.toISOString())}.</span>`}
            <button type="button" onClick=${reload}>Refresh</button>
        </p>
    </section>`;
}
