// Home (#1081): the charge, Now, Next and Later with the energy timeline, cell safety, the
// rest of the site, and Battery savings. Everything here is read-only. The status line
// carries the mode, so there is no Mode row.
import {html, useEffect, useState}
    from "./vendor/htm-3.1.1-preact-standalone.module.js";
import {formatDate, formatDateTime, relativeDateTime, utcToHousehold} from "./dates.js";
import {fallbackSentence} from "./header.js";
import {EnergyTimeline} from "./home_timeline.js";
import {BATTERY_SAVINGS_GLOSSARY} from "./statistics.js";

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

// link.pack_telemetry bank sources (native_soc.source_in_use).
const SOURCE_WORDS = {
    packs: "the battery packs",
    inverter: "the inverter",
    other: "another source",
};

// link.pack_telemetry pack reason codes; the bank's own reason arrives as a
// server-side sentence, so only pack codes need words here.
const PACK_REASON_WORDS = {
    no_reading: "no reading yet",
    bad_value: "a reading is not valid",
    link_down: "the pack's link is down",
    bus_problem: "the bank's bus reported a problem",
    report_time_future: "the pack's report time is in the future",
    stale: "the pack's report is stale",
    other: "an unlisted problem",
};

// plan_status.Action.
const ACTION_WORDS = {
    charge: "Charge", hold: "Hold", export: "Export", idle: "Idle", other: "Unknown",
};

function tableWords(table, code) {
    return Object.hasOwn(table, code) ? table[code] : table.other;
}

// The owner-fixed UI-state labels: no fact sentence is built in JavaScript.
export const HOME_TEXT = {
    noPlan: "No plan yet.",
    nextWillAppear: "The next plan will appear here.",
    noNext: "No further change is scheduled.",
    notApplied: "Not applied",
    paused: "Paused",
    nothingApplied: "The last plan is shown, but nothing is being applied right now.",
    noSocYet: "No battery reading yet.",
    socHiddenUntilConnected:
        "The battery reading is shown only while the integration link is connected.",
    socNoSource: "Not trusted — no trusted SoC source is in use.",
    socRecovering: "Recovering — planning waits for the SoC to stay trusted.",
    statusUnavailable: "Status unavailable. Reload to try again.",
};

export const SAVINGS_TEXT = {
    heading: "Battery savings",
    caption: "Battery savings by period",
    period: "Period",
    coverage: "Coverage",
    loading: "Loading Battery savings…",
    unavailable: "Battery savings unavailable.",
    figureUnavailable: "unavailable",
    coverageUnavailable: "Coverage unavailable",
    covered: pct => `${pct}% covered`,
    missingLine: names => `${names} recorded nothing all day, so Battery savings may be incomplete.`,
    components: {
        grid_import: "Grid import",
        grid_export: "Grid export",
        solar_generation: "Solar",
        battery_charge: "Battery charging",
        battery_discharge: "Battery discharging",
        ev_charge: "EV charging",
        v2l: "Vehicle-to-load",
        other: "Another sensor",
    },
    noAxle: "No Axle earnings.",
    axleUnavailable: "Axle earnings unavailable.",
    axleIncluded: value => `Including ${value} estimated Axle earnings.`,
    axleLine: (period, sentence) => `${period}: ${sentence}`,
    freeUnavailable: "Free sessions: value unavailable.",
    freeRangeUnavailable: period => `${period}: value unavailable.`,
    freeWorth: values => `Free sessions: worth ${values}, at your normal rate.`,
    freePartlyCounted: "Partly counted in Battery savings; never added to them.",
    ledgerFrom: date => `Since the ledger began: from ${date}, when the energy ledger began, not install day.`,
    ledgerNoDate: "Since the ledger began counts from when the energy ledger began, not install day.",
    ranges: {
        week: ["This week", "this week"],
        month: ["This month", "this month"],
        all: ["Since the ledger began", "since the ledger began"],
        other: ["Another period", "for another period"],
    },
};

const moneyFormat = new Intl.NumberFormat("en-GB", {style: "currency", currency: "GBP"});
const periodList = new Intl.ListFormat("en-GB");

export function savingsRangeWords(code) {
    return tableWords(SAVINGS_TEXT.ranges, code)[0];
}

function money(value) {
    return value == null ? SAVINGS_TEXT.figureUnavailable : moneyFormat.format(value);
}

export function coverageWords(value) {
    return value == null ? SAVINGS_TEXT.coverageUnavailable
        : SAVINGS_TEXT.covered(Math.round(value * 10) / 10);
}

export function axleSentence(range) {
    if (range.axle_earnings == null) return SAVINGS_TEXT.axleUnavailable;
    return range.axle_earnings === 0 ? SAVINGS_TEXT.noAxle
        : SAVINGS_TEXT.axleIncluded(money(range.axle_earnings));
}

export function freeSessionLine(ranges) {
    const known = [];
    const missing = [];
    for (const range of ranges) {
        const [label, inSentence] = tableWords(SAVINGS_TEXT.ranges, range.range);
        if (range.free_session_value == null) missing.push(SAVINGS_TEXT.freeRangeUnavailable(label));
        else known.push(`${money(range.free_session_value)} ${inSentence}`);
    }
    const details = known.length ? [SAVINGS_TEXT.freeWorth(periodList.format(known)), ...missing]
        : [SAVINGS_TEXT.freeUnavailable];
    return [...details, SAVINGS_TEXT.freePartlyCounted].join(" ");
}

export function ledgerNote(ranges, {format, now} = {}) {
    const start = ranges.find(range => range.range === "all")?.start;
    const date = formatDate(start, format, now);
    return date ? SAVINGS_TEXT.ledgerFrom(date) : SAVINGS_TEXT.ledgerNoDate;
}

function Savings({savings, dates}) {
    const ranges = savings?.ledger === "ok" ? savings.ranges : null;
    const missing = (savings?.missing_components ?? []).map(
        code => tableWords(SAVINGS_TEXT.components, code),
    );
    return html`<section class="home-savings" aria-labelledby="home-savings-heading">
        <h2 id="home-savings-heading">${SAVINGS_TEXT.heading}</h2>
        ${ranges == null ? html`<p>${savings == null ? SAVINGS_TEXT.loading
            : SAVINGS_TEXT.unavailable}</p>` : html`
            <p class="home-savings-note">${BATTERY_SAVINGS_GLOSSARY}</p>
            <table class="home-savings-table">
                <caption class="home-savings-caption">${SAVINGS_TEXT.caption}</caption>
                <thead><tr>
                    <th scope="col">${SAVINGS_TEXT.period}</th>
                    <th scope="col">${SAVINGS_TEXT.heading}</th>
                    <th scope="col">${SAVINGS_TEXT.coverage}</th>
                </tr></thead>
                <tbody>${ranges.map(range => html`<tr key=${range.range}>
                    <th scope="row">${savingsRangeWords(range.range)}</th>
                    <td class="home-money">${money(range.battery_savings)}</td>
                    <td class="home-coverage">${coverageWords(range.coverage_pct)}</td>
                </tr>`)}</tbody>
            </table>
            ${missing.length > 0 && html`<p class="home-savings-note">
                ${SAVINGS_TEXT.missingLine(periodList.format(missing))}
            </p>`}
            <ul class="home-axle">${ranges.map(range => html`<li key=${range.range}>
                ${SAVINGS_TEXT.axleLine(savingsRangeWords(range.range), axleSentence(range))}
            </li>`)}</ul>
            <p class="home-free">${freeSessionLine(ranges)}</p>
            <p class="home-savings-note">${ledgerNote(ranges, dates)}</p>
        `}
    </section>`;
}

export function deviceReasonWords(reason) {
    return tableWords(DEVICE_REASONS, reason);
}

export function sourceWords(source) {
    return tableWords(SOURCE_WORDS, source);
}

export function packReasonWords(reason) {
    return tableWords(PACK_REASON_WORDS, reason);
}

export function packFigure(value, digits = 1) {
    if (value == null || !Number.isFinite(value)) return "unavailable";
    const factor = 10 ** digits;
    return `${Math.round(value * factor) / factor}`;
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

export function clock(instant) {
    return instant == null ? "—" : timeFormat.format(new Date(instant));
}

export function whenLabel(instant, now, {format, now: householdNow} = {}, timeZone) {
    // Status sends UTC; compare calendar days in the same zone as the label.
    const at = utcToHousehold(instant, timeZone);
    const current = utcToHousehold(now.toISOString(), timeZone);
    return relativeDateTime(at, current, format, householdNow ?? current);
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

// The charge reads only the payload's `soc` block: the percentage appears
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

const share = pct => pct == null ? null : Math.min(100, Math.max(0, pct));

// The arc is the charge; the minimum's mark is inside the ring and the target's outside, so
// they never cover each other. The words beside it say the same, so it has no label.
function Ring({pct, min, target}) {
    return html`<svg class="home-ring" viewBox="0 0 120 120" aria-hidden="true">
        <circle class="lane-rule home-ring-track" cx="60" cy="60" r="46"/>
        ${pct > 0 && html`<circle class="home-ring-arc" cx="60" cy="60" r="46" pathLength="100"
            stroke-dasharray=${`${pct} 100`} transform="rotate(-90 60 60)"/>`}
        ${min != null && html`<path class="home-ring-min" d="M60 22V32"
            transform=${`rotate(${min * 3.6} 60 60)`}/>`}
        ${target != null && html`<path class="home-ring-target" d="M53 0H67L60 10Z"
            transform=${`rotate(${target * 3.6} 60 60)`}/>`}
    </svg>`;
}

// Without a trusted reading there is only the reason: no ring, mark or percentage.
function Charge({soc, target}) {
    const {value, warn, detail} = socText(soc);
    if (value == null) {
        return html`<section class=${warn ? "home-hero is-untrusted" : "home-hero is-empty"}
                aria-label="Battery charge">
            <h2>Battery charge</h2><p>${detail}</p>
        </section>`;
    }
    const min = soc.min_pct;
    return html`<section class="home-hero" aria-label="Battery charge">
        <div class="home-charge">
            <p class="home-figure">${value}<span>%</span></p>
            <p class="home-trust">${detail}</p>
            <ul class="home-ring-key">
                ${min == null ? null : html`<li>
                    <svg viewBox="0 0 12 12" width="12" height="12" aria-hidden="true"><path
                        class="home-ring-min" d="M6 1V11"/></svg>
                    Minimum SoC ${Math.round(min)}%</li>`}
                ${target == null ? null : html`<li>
                    <svg viewBox="0 0 12 12" width="12" height="12" aria-hidden="true"><path
                        class="home-ring-target" d="M0 1H12L6 11Z"/></svg>
                    Target ${Math.round(target)}%</li>`}
            </ul>
        </div>
        <${Ring} pct=${share(value)} min=${share(min)} target=${share(target)}/>
    </section>`;
}

function Change({label, change, now, dates, timeZone}) {
    return html`<${Row} label=${label}>
        <span class="home-when"><time datetime=${change.at}>${
            whenLabel(change.at, now, dates, timeZone)}</time>
            <strong>${tableWords(ACTION_WORDS, change.action)}</strong></span>
        ${change.sentence}
    <//>`;
}

function PlanRows({plan, now, greyed, dates, timeZone}) {
    const ledger = greyed ? "home-ledger home-plan is-greyed" : "home-ledger home-plan";
    const fallback = plan.fallback == null ? null
        : fallbackSentence({active: true, causes: plan.fallback.causes ?? []});
    // Untrusted SoC: one masked sentence for all three facts, shown once. A
    // fallback in charge keeps its sentence as Now and carries the masked
    // line beneath it; the plan's own changes are not repeated.
    if (plan.soc_trusted !== true) {
        const masked = plan.now?.sentence ?? "—";
        return html`<dl class=${ledger} aria-label="Now, Next and Later">
            ${fallback == null ? html`<${Row} label="Now and next">${masked}<//>`
                : html`<${Row} label="Now">${fallback}
                    <span class="home-paused">${masked}</span><//>`}
        </dl>`;
    }
    const change = {now, dates, timeZone};
    return html`<dl class=${ledger} aria-label="Now, Next and Later">
        ${fallback == null ? html`<${Row} label="Now">${plan.now?.sentence ?? "—"}<//>`
            : html`<${Row} label="Now">${fallback}${plan.now?.sentence == null ? null : html`<span
                class="home-paused"><span class="home-chip">${HOME_TEXT.paused}</span>
                ${plan.now.sentence}</span>`}<//>`}
        ${plan.next == null ? html`<${Row} label="Next">${HOME_TEXT.noNext}<//>`
            : html`<${Change} label="Next" change=${plan.next} ...${change}/>`}
        ${plan.later == null ? null
            : html`<${Change} label="Later" change=${plan.later} ...${change}/>`}
    </dl>`;
}

function packLine(id, pack) {
    // The server already withholds every figure for an untrusted pack.
    if (pack.trust !== "trusted") {
        const last = pack.age_s == null ? "unknown" : `${ageWords(pack.age_s)} ago`;
        return html`<strong>${id}</strong> — Untrusted: ${packReasonWords(pack.reason)},
            last report ${last}.`;
    }
    const cells = pack.max_cell_v != null && pack.min_cell_v != null
        ? `, cells ${packFigure(pack.min_cell_v, 2)}–${packFigure(pack.max_cell_v, 2)} V` : "";
    return html`<strong>${id}</strong> — Trusted: ${packFigure(pack.soc_pct)}%, ${
        packFigure(pack.current_a)} A${cells}.`;
}

// One row per bank, in the server's words. A bank that warns moves up, under the charge.
function CellSafety({safety, warn}) {
    const banks = Object.entries(safety ?? {}).filter(([, bank]) => bank != null);
    const rows = banks.filter(([, bank]) => (bank.warn === true) === warn);
    if (rows.length === 0) return null;
    return html`<dl class=${warn ? "home-ledger home-cells is-warning" : "home-ledger home-cells"}
            aria-label=${warn ? "Cell safety warning" : "Cell safety check"}>
        ${rows.map(([bankId, bank]) => html`<${Row} key=${bankId} warn=${warn}
            label=${`Cell safety${warn || banks.length > 1 ? ` (${bankId})` : ""}`}>
            ${bank.sentence}
        <//>`)}
    </dl>`;
}

function packRows(rows, packs) {
    // One row per bank: the source in use and each pack's own readings, never
    // a bank figure from packs (the ring keeps the bank's measurement).
    const bankIds = Object.keys(packs ?? {});
    for (const bankId of bankIds) {
        const bank = packs[bankId];
        if (bank == null) continue;
        // The bank's own trust decides the line: only a trusted bank ever says
        // planning uses a source; recovering is a wait, never a lead.
        const line = bank.trust === "trusted"
            ? `Planning uses ${sourceWords(bank.source)}.`
            : bank.trust === "recovering" ? HOME_TEXT.socRecovering
            : bank.reason == null ? HOME_TEXT.socNoSource
            : `Not trusted — ${bank.reason}.`;
        const entries = Object.entries(bank.packs ?? {});
        rows.push(html`<${Row} label=${`SoC source${bankIds.length > 1 ? ` (${bankId})` : ""}`}
            warn=${bank.trust !== "trusted"}>
            ${line}
            ${entries.length > 0 && html`<ul class="home-devices">${entries.map(
                ([id, pack]) => html`<li key=${id}>${packLine(id, pack)}</li>`)}</ul>`}
        <//>`);
    }
}

function SiteRows({status}) {
    const link = status.link ?? {};
    const rows = [];
    if (link.authority_owner === "integration") {
        // Pack rows follow the native SoC figure's rule: the payload carries
        // the block only while the link is connected.
        packRows(rows, link.pack_telemetry);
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
    return rows.length === 0 ? null
        : html`<dl class="home-ledger" aria-label="This site">${rows}</dl>`;
}

export function Home({health, refresh, dates}) {
    const repair = health.configuration?.status === "configuration_repair";
    const [status, setStatus] = useState(null);
    const [savings, setSavings] = useState(null);
    const [loadedAt, setLoadedAt] = useState(null);
    const [failed, setFailed] = useState(false);
    const [reloadCount, setReloadCount] = useState(0);

    useEffect(() => {
        if (repair || health.daemon !== "running") {
            // What was read before must not come back as current when the daemon does.
            setStatus(null);
            setSavings(null);
            return;
        }
        let active = true;
        let started = 0;
        let settled = 0;
        setFailed(false);
        async function load() {
            const turn = ++started;
            // A slow reply never overwrites the outcome of a read that started after it.
            const isLate = () => {
                if (!active || turn < settled) return true;
                settled = turn;
                return false;
            };
            try {
                const response = await fetch("api/status", {cache: "no-store"});
                if (!response.ok) throw new Error("status unavailable");
                const result = await response.json();
                if (isLate()) return;
                setStatus(result);
                setLoadedAt(new Date());
                setFailed(false);
            } catch {
                // Never show the last payload as current after a failed read, nor while
                // the next one is on its way.
                if (isLate()) return;
                setStatus(null);
                setFailed(true);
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

    // Keep savings separate: neither the timer nor a new plan triggers this read.
    useEffect(() => {
        if (repair || health.daemon !== "running") return;
        let active = true;
        async function loadSavings() {
            try {
                const response = await fetch("api/savings", {cache: "no-store"});
                const result = response.ok ? await response.json() : {ledger: "unavailable"};
                if (active) setSavings(result ?? {ledger: "unavailable"});
            } catch {
                if (active) setSavings({ledger: "unavailable"});
            }
        }
        void loadSavings();
        return () => { active = false; };
    }, [repair, health.daemon, reloadCount]);

    // The button reloads status and savings through reloadCount, and health directly.
    const reload = () => {
        // After a failed read the old savings would look current until the reply.
        if (failed || savings?.ledger !== "ok") setSavings(null);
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
    const link = status.link ?? {};
    const safety = link.authority_owner === "integration" ? link.cell_safety : null;
    // Missing or non-boolean `applied` is never read as applied.
    const greyed = plan != null && plan.applied !== true;
    const fallback = plan?.fallback != null;
    const running = plan != null && !greyed && !fallback;
    const now = loadedAt ?? new Date();
    return html`<section class="home" aria-label="Home status">
        <h1>Home</h1>
        <div class="home-columns">
            <div class="home-status">
                <${Charge} soc=${status.soc ?? {}}
                    target=${running && plan.soc_trusted === true ? plan.target_pct : null}/>
                <${CellSafety} safety=${safety} warn=${true}/>
                ${greyed ? html`<p class="home-notice" role="status">
                    ${HOME_TEXT.nothingApplied}</p>` : null}
                <div class="home-day">
                    <div>
                        ${plan == null ? html`<dl class="home-ledger home-plan"
                                aria-label="Now, Next and Later">
                            <${Row} label="Now">${HOME_TEXT.noPlan}<//>
                            <${Row} label="Next">${HOME_TEXT.nextWillAppear}<//>
                        </dl>` : html`<${PlanRows} plan=${plan} now=${now}
                            greyed=${greyed} dates=${dates} timeZone=${dates.timeZone}/>
                        <p class="home-computed">Computed at <time datetime=${plan.generated_at}>${
                            formatDateTime(utcToHousehold(plan.generated_at, dates.timeZone),
                                dates.format, dates.now) || "—"}</time></p>`}
                    </div>
                    ${plan == null ? null : html`<${EnergyTimeline}
                        generatedAt=${plan.generated_at} trusted=${plan.soc_trusted === true}
                        now=${now} greyed=${greyed} reloadCount=${reloadCount}
                        state=${greyed ? HOME_TEXT.notApplied : fallback ? HOME_TEXT.paused : null}/>`}
                </div>
                <${CellSafety} safety=${safety} warn=${false}/>
                <div class="home-site">
                    <${SiteRows} status=${status}/>
                    <p class="home-update">
                        ${loadedAt == null ? null
                            : html`<span>Updated at ${clock(loadedAt.toISOString())}.</span>`}
                        <button type="button" onClick=${reload}>Refresh</button>
                    </p>
                </div>
            </div>
            <${Savings} savings=${savings} dates=${dates}/>
        </div>
    </section>`;
}
