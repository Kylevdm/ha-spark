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
    savingsUnavailable: "Battery savings unavailable.",
    noAxle: "No Axle earnings.",
    axleUnavailable: "Axle earnings unavailable.",
    coverageUnavailable: "Coverage unavailable",
    freePartlyCounted: "Partly counted in Battery savings; never added to them.",
};

// api/savings range codes.
const SAVINGS_RANGES = {
    week: "This week",
    month: "This month",
    all: "Since the ledger began",
    other: "Another period",
};

const SAVINGS_RANGES_IN_SENTENCE = {
    week: "this week",
    month: "this month",
    all: "since the ledger began",
    other: "for another period",
};

export function savingsRangeWords(code) {
    return tableWords(SAVINGS_RANGES, code);
}

export function savingsRangeInSentence(code) {
    return tableWords(SAVINGS_RANGES_IN_SENTENCE, code);
}

// Throwaway #857 variant switch: A (compact table, default) or B (one cost
// block per range). Never merged.
export function protoVariant() {
    return new URLSearchParams(location.search).get("proto") === "B" ? "B" : "A";
}

const moneyFormat = new Intl.NumberFormat("en-GB", {
    style: "currency", currency: "GBP",
});
const ledgerDateFormat = new Intl.DateTimeFormat("en-GB", {
    day: "numeric", month: "long", year: "numeric",
});

function money(value) {
    return value == null ? "unavailable" : moneyFormat.format(value);
}

function coverageWords(value) {
    if (value == null) return HOME_TEXT.coverageUnavailable;
    const shown = Math.round(value * 10) / 10;
    return `${Number.isInteger(shown) ? shown : shown.toFixed(1)}% covered`;
}

function axleSentence(range) {
    if (range.axle_earnings == null) return HOME_TEXT.axleUnavailable;
    return range.axle_earnings > 0
        ? `Including ${money(range.axle_earnings)} estimated Axle earnings.`
        : HOME_TEXT.noAxle;
}

function freeSessionLine(ranges) {
    const known = ranges.filter(range => range.free_session_value != null);
    const parts = known.map(range => `${money(range.free_session_value)} `
        + savingsRangeInSentence(range.range));
    const worth = parts.length === 0
        ? "Free sessions: value unavailable."
        : `Free sessions: worth ${parts.length === 1 ? parts[0]
            : `${parts.slice(0, -1).join(", ")} and ${parts.at(-1)}`}, at your normal rate.`;
    const missing = ranges
        .filter(range => range.free_session_value == null)
        .map(range => `${savingsRangeWords(range.range)}: value unavailable.`);
    return `${worth}${missing.length === 0 ? "" : ` ${missing.join(" ")}`}`
        + ` ${HOME_TEXT.freePartlyCounted}`;
}

function costLine(range) {
    return `Paid ${money(range.actual_cost)}; without the battery `
        + `${money(range.no_battery_cost)}.`;
}

function ledgerNote(ranges) {
    const all = ranges.find(range => range.range === "all");
    if (all?.start == null) {
        return "Since the ledger began starts when the energy ledger began, not on install day.";
    }
    return `Since the ledger began starts on ${ledgerDateFormat.format(new Date(all.start))}, `
        + "when the energy ledger began — not install day.";
}

function SavingsRangeTable({ranges}) {
    return html`<table class="home-savings-table">
        <caption class="home-visually-hidden">Battery savings by period</caption>
        <thead><tr>
            <th scope="col">Period</th>
            <th scope="col">Battery savings</th>
            <th scope="col">Coverage</th>
        </tr></thead>
        <tbody>${ranges.map(range => html`<tr key=${range.range}>
            <th scope="row">${savingsRangeWords(range.range)}</th>
            <td class="home-money">${money(range.battery_savings)}</td>
            <td class="home-coverage">${coverageWords(range.coverage_pct)}</td>
        </tr>`)}</tbody>
    </table>`;
}

function SavingsRangeBlocks({ranges}) {
    return html`<div class="home-savings-blocks">${ranges.map(range => html`
        <article class="home-range" key=${range.range}>
            <h3>${savingsRangeWords(range.range)}</h3>
            <p class="home-range-headline">
                <span class="home-money">${money(range.battery_savings)}</span>
                <span class="home-coverage">${coverageWords(range.coverage_pct)}</span>
            </p>
            <p class="home-range-cost">${costLine(range)}</p>
            <p class="home-range-axle">${axleSentence(range)}</p>
        </article>`)}</div>`;
}

function Savings({savings, variant = "A"}) {
    if (savings == null || savings.ledger !== "ok") {
        return html`<section class="home-savings" aria-labelledby="home-savings-heading">
            <h2 id="home-savings-heading">Battery savings</h2>
            <p>${HOME_TEXT.savingsUnavailable}</p>
        </section>`;
    }
    const ranges = savings.ranges ?? [];
    return html`<section class="home-savings" aria-labelledby="home-savings-heading">
        <h2 id="home-savings-heading">Battery savings</h2>
        <p class="home-note">Credit the battery and ha-spark together.</p>
        ${variant === "B"
            ? html`<${SavingsRangeBlocks} ranges=${ranges}/>`
            : html`<${SavingsRangeTable} ranges=${ranges}/>`}
        ${variant === "B" ? null : html`<ul class="home-axle">${ranges.map(range => html`
            <li key=${range.range}>${savingsRangeWords(range.range)}: ${axleSentence(range)}</li>`)}
        </ul>`}
        <p class="home-free">${freeSessionLine(ranges)}</p>
        <p class="home-note">${ledgerNote(ranges)}</p>
    </section>`;
}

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

export function Home({health, refresh, variant = protoVariant()}) {
    const repair = health.configuration?.status === "configuration_repair";
    const [status, setStatus] = useState(null);
    const [savings, setSavings] = useState(null);
    const [loadedAt, setLoadedAt] = useState(null);
    const [failed, setFailed] = useState(false);
    const [reloadCount, setReloadCount] = useState(0);

    useEffect(() => {
        if (repair || health.daemon !== "running") return;
        let active = true;
        setFailed(false);
        async function loadStatus() {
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
        // Savings are fetched on mounting Home and by the Refresh button (this
        // effect reruns), never by the 60 s timer. A failed savings read only
        // makes the savings section unavailable; the status column still works.
        async function loadSavings() {
            try {
                const response = await fetch("api/savings", {cache: "no-store"});
                if (!response.ok) throw new Error("savings unavailable");
                const result = await response.json();
                if (active) setSavings(result);
            } catch {
                if (active) setSavings({ledger: "unavailable"});
            }
        }
        void loadStatus();
        void loadSavings();
        const stopRefresh = startVisibleRefresh({
            onTick: () => {
                void loadStatus();
                void refresh();
            },
        });
        return () => {
            active = false;
            stopRefresh();
        };
    }, [repair, health.daemon, health.plan_at, reloadCount]);

    // Refresh reloads status (through reloadCount), health and savings; the
    // 60 s timer above reloads only status and health.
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
    // #857: status | savings. Above 64rem the two columns sit side by side (CSS
    // only, same markup order); below that they stack.
    return html`<section class="home" aria-label="Home status">
        <h1>Home</h1>
        <div class="home-columns">
            <div class="home-status">
                ${greyed ? html`<p class="home-notice" role="status">
                    ${HOME_TEXT.nothingApplied}</p>` : null}
                ${plan == null ? html`<dl class="home-ledger home-plan"
                    aria-label="Now and next">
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
            </div>
            <${Savings} savings=${savings} variant=${variant}/>
        </div>
    </section>`;
}
