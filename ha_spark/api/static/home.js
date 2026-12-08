// Read-only Home screen (#854 prototype): the status ledger. The payload owns every
// fact and sentence; this module holds only fixed code→word tables (each with an
// "other" entry that never echoes the code) and the owner-picked empty-state copy.
import {html, useEffect, useState} from "./vendor/htm-3.1.1-preact-standalone.module.js";
import {fallbackSentence, headerStatus, transitionSentence} from "./header.js";

const LONDON = "Europe/London";

const clockFormat = new Intl.DateTimeFormat("en-GB", {
    timeZone: LONDON, hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const dayFormat = new Intl.DateTimeFormat("en-GB", {
    timeZone: LONDON, year: "numeric", month: "2-digit", day: "2-digit",
});
const weekdayFormat = new Intl.DateTimeFormat("en-GB", {
    timeZone: LONDON, weekday: "short", day: "numeric", month: "short",
});
const longDateFormat = new Intl.DateTimeFormat("en-GB", {
    timeZone: LONDON, day: "numeric", month: "long", year: "numeric",
});
const moneyFormat = new Intl.NumberFormat("en-GB", {style: "currency", currency: "GBP"});

// plan_view._SOC_WARNINGS, verbatim: the one source for SoC failure wording.
const SOC_REASONS = {
    implausible: "SoC disagrees with battery energy flow",
    read_failed: "SoC read from Home Assistant failed",
    unavailable: "SoC sensor unavailable",
    malformed: "SoC state is not a number",
    not_finite: "SoC state is not finite",
    out_of_range: "SoC outside 0-100%",
    report_time_unusable: "SoC last_reported is missing or unusable",
    report_time_future: "SoC last_reported is in the future",
    stale: "SoC report is stale",
    unchanged_too_long: "SoC unchanged beyond the maximum age despite a live source",
    other: "the battery reading could not be trusted",
};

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

const LINK_WORDS = {
    connected: "Connected",
    unreachable: "Unreachable",
    never_connected: "Never connected",
    version_skew: "Version mismatch",
    other: "Unknown",
};

const RANGE_LABELS = {
    week: "This week",
    month: "This month",
    all: "Since the ledger began",
    other: "Another period",
};

const RANGE_IN_SENTENCE = {
    week: "this week",
    month: "this month",
    all: "since the ledger began",
    other: "for another period",
};

function tableWords(table, code, fallbackKey = "other") {
    return Object.hasOwn(table, code) ? table[code] : table[fallbackKey];
}

export function socReasonWords(status) {
    return tableWords(SOC_REASONS, status);
}

export function deviceReasonWords(reason) {
    return tableWords(DEVICE_REASONS, reason);
}

export function linkWords(state) {
    return tableWords(LINK_WORDS, state);
}

export function rangeLabel(code) {
    return tableWords(RANGE_LABELS, code);
}

export function protoVariant() {
    return new URLSearchParams(location.search).get("proto") === "B" ? "B" : "A";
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

export function clock(instant) {
    return instant == null ? "—" : clockFormat.format(new Date(instant));
}

function dayKey(value) {
    const parts = dayFormat.formatToParts(new Date(value));
    const part = type => parts.find(entry => entry.type === type)?.value;
    return `${part("year")}-${part("month")}-${part("day")}`;
}

export function whenLabel(instant, now) {
    if (instant == null) return "—";
    const day = dayKey(instant);
    const today = dayKey(now);
    if (day === today) return `${clock(instant)} today`;
    const tomorrow = new Date(Date.parse(`${today}T00:00:00Z`) + 86_400_000)
        .toISOString().slice(0, 10);
    if (day === tomorrow) return `${clock(instant)} tomorrow`;
    return `${weekdayFormat.format(new Date(instant))} at ${clock(instant)}`;
}

function money(value) {
    return value == null ? "—" : moneyFormat.format(value);
}

function coverageWords(value) {
    if (value == null) return "Coverage unavailable";
    const shown = Math.round(value * 10) / 10;
    return `${Number.isInteger(shown) ? shown : shown.toFixed(1)}% covered`;
}

function axleSentence(range) {
    if (range.axle_earnings == null) return "Axle earnings unavailable.";
    return range.axle_earnings > 0
        ? `Including ${money(range.axle_earnings)} estimated Axle earnings.`
        : "No Axle earnings.";
}

function freeSessionLine(ranges) {
    const parts = ranges
        .filter(range => range.free_session_value != null)
        .map(range => `${money(range.free_session_value)} `
            + tableWords(RANGE_IN_SENTENCE, range.range));
    const worth = parts.length === 0
        ? "Free sessions: value unavailable."
        : `Free sessions: worth ${parts.length === 1 ? parts[0]
            : `${parts.slice(0, -1).join(", ")} and ${parts.at(-1)}`}, at your normal rate.`;
    return `${worth} Partly counted in Battery savings; never added to them.`;
}

function ledgerNote(ranges) {
    const all = ranges.find(range => range.range === "all");
    if (all?.start == null) {
        return "Since the ledger began starts when the energy ledger began, not on install day.";
    }
    return `Since the ledger began starts on ${longDateFormat.format(new Date(all.start))}, `
        + "when the energy ledger began — not install day.";
}

// The latest SoC projection: an integration-owned site reads the link's native
// SoC, only while the link is connected and the integration reports it ok.
function socFacts(status) {
    const link = status.link ?? {};
    if (link.authority_owner === "integration") {
        if (link.state !== "connected") {
            return {
                trusted: false,
                detail: "Not trusted — the integration link is not connected.",
            };
        }
        const nativeStatus = link.native_soc_status;
        if (nativeStatus === "ok" && link.native_soc_pct != null) {
            return {
                trusted: true,
                value: link.native_soc_pct,
                detail: `Trusted; reading from the integration ${ageWords(link.native_soc_age_s)} old.`,
            };
        }
        return {trusted: false, detail: `Not trusted — ${socReasonWords(nativeStatus)}.`};
    }
    const measurement = status.soc ?? {};
    if (measurement.status === "ok" && measurement.pct != null) {
        return {
            trusted: true,
            value: measurement.pct,
            detail: `Trusted; checked ${ageWords(measurement.age_s)} ago.`,
        };
    }
    if (measurement.status == null) {
        return {trusted: false, detail: "Not known — no battery reading yet."};
    }
    return {trusted: false, detail: `Not trusted — ${socReasonWords(measurement.status)}.`};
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

function readOnlyDevices(link) {
    return (link.devices ?? []).filter(device => device.validation === "read_only");
}

function Row({label, children, warn = false}) {
    return html`<div class=${warn ? "home-row home-row-warn" : "home-row"}>
        <dt>${label}</dt>
        <dd>${children}</dd>
    </div>`;
}

function PlanRows({plan, now, greyed}) {
    const masked = plan.soc_trusted === false;
    const fallback = plan.fallback == null ? null
        : fallbackSentence({active: true, causes: plan.fallback.causes ?? []});
    const rows = [];
    if (fallback !== null) {
        const paused = plan.now?.sentence == null ? null : html`<span class="home-paused">
            <span class="home-chip">Paused</span> ${plan.now.sentence}</span>`;
        rows.push(html`<${Row} label="Now">${fallback}${paused}<//>`);
    } else if (masked) {
        // One masked sentence for both facts, shown once.
        rows.push(html`<${Row} label="Now and Next">${plan.now?.sentence ?? "—"}<//>`);
    } else {
        rows.push(html`<${Row} label="Now">${plan.now?.sentence ?? "—"}<//>`);
        if (plan.next != null) {
            rows.push(html`<${Row} label="Next">
                <time class="home-muted" datetime=${plan.next.at}>${whenLabel(plan.next.at, now)}</time> — ${plan.next.sentence}
            <//>`);
        } else {
            rows.push(html`<${Row} label="Next">No further change is scheduled.<//>`);
        }
    }
    return html`<dl class=${greyed ? "home-ledger home-plan is-greyed" : "home-ledger home-plan"}
        aria-label="Now and next">${rows}</dl>`;
}

function ModeRow({status, health}) {
    const modeFacts = status.mode ?? {
        operating_mode: health.operating_mode,
        authority: health.authority,
    };
    const state = headerStatus({...modeFacts, daemon: health.daemon});
    const transition = transitionSentence(modeFacts.authority);
    const fallback = state.fallbackOff ? "Fallback off"
        : state.mode === "Unknown" ? "Fallback unknown" : "Fallback active";
    return html`<${Row} label="Mode">
        <strong>${state.mode}</strong>${transition == null ? null : ` ${transition}`}
        <span class="home-muted"> · ${fallback}</span>
    <//>`;
}

function SiteRows({status, health, variant}) {
    const link = status.link ?? {};
    const soc = socFacts(status);
    const notices = [];
    if (variant === "A") notices.push(html`<${ModeRow} status=${status} health=${health}/>`);
    notices.push(html`<${Row} label="SoC" warn=${!soc.trusted}>
        ${soc.value == null ? null : html`<strong>${Math.round(soc.value)}%</strong> — `}
        ${soc.detail}
    <//>`);
    if (link.authority_owner === "integration") {
        notices.push(html`<${Row} label="Integration link">
            <strong>${linkWords(link.state)}</strong>
            <span class="home-muted"> ${linkDetail(link)}</span>
        <//>`);
    }
    const devices = readOnlyDevices(link);
    if (devices.length > 0) {
        notices.push(html`<${Row} label="Devices">
            <ul class="home-devices">${devices.map(device => html`<li key=${device.id}>
                <strong>${device.id}</strong> is read-only: ${deviceReasonWords(device.reason)}.
            </li>`)}</ul>
        <//>`);
    }
    return html`<dl class="home-ledger home-site" aria-label="This site">${notices}</dl>`;
}

function Savings({savings}) {
    if (savings == null || savings.ledger !== "ok") {
        return html`<section class="home-savings" aria-labelledby="home-savings-heading">
            <h2 id="home-savings-heading">Battery savings</h2>
            <p>Battery savings unavailable.</p>
        </section>`;
    }
    const ranges = savings.ranges ?? [];
    return html`<section class="home-savings" aria-labelledby="home-savings-heading">
        <h2 id="home-savings-heading">Battery savings</h2>
        <p class="home-note">Credit the battery and ha-spark together.</p>
        <table class="home-savings-table">
            <caption class="home-visually-hidden">Battery savings by period</caption>
            <thead><tr>
                <th scope="col">Period</th>
                <th scope="col">Battery savings</th>
                <th scope="col">Coverage</th>
            </tr></thead>
            <tbody>${ranges.map(range => html`<tr key=${range.range}>
                <th scope="row">${rangeLabel(range.range)}</th>
                <td class="home-money">${money(range.battery_savings)}</td>
                <td>${coverageWords(range.coverage_pct)}</td>
            </tr>`)}</tbody>
        </table>
        <ul class="home-axle">${ranges.map(range => html`<li key=${range.range}>
            ${rangeLabel(range.range)}: ${axleSentence(range)}
        </li>`)}</ul>
        <p class="home-free">${freeSessionLine(ranges)}</p>
        <p class="home-note">${ledgerNote(ranges)}</p>
    </section>`;
}

export function Home({health, refresh, variant = "A"}) {
    const repair = health.configuration?.status === "configuration_repair";
    const [status, setStatus] = useState(null);
    const [savings, setSavings] = useState(null);
    const [failed, setFailed] = useState(false);
    const [reloadCount, setReloadCount] = useState(0);

    useEffect(() => {
        if (repair || health.daemon !== "running") return;
        let active = true;
        async function load() {
            try {
                const [statusResponse, savingsResponse] = await Promise.all([
                    fetch("api/status", {cache: "no-store"}),
                    fetch("api/savings", {cache: "no-store"}),
                ]);
                if (!statusResponse.ok) throw new Error("status unavailable");
                const statusPayload = await statusResponse.json();
                const savingsPayload = savingsResponse.ok
                    ? await savingsResponse.json() : null;
                if (!active) return;
                setStatus(statusPayload);
                setSavings(savingsPayload);
                setFailed(false);
            } catch {
                if (active) setFailed(true);
            }
        }
        void load();
        return () => { active = false; };
    }, [repair, health.daemon, health.plan_at, reloadCount]);

    const reload = () => {
        setReloadCount(count => count + 1);
        void refresh();
    };

    if (repair) {
        return html`<section class="home" aria-label="Home"><h1>Home</h1>
            <p>Configuration needs repair. Import a valid configuration with the CLI:
                <code>ha-spark config import FILE</code>.</p>
        </section>`;
    }
    if (health.daemon !== "running") {
        return html`<section class="home" aria-label="Home"><h1>Home</h1>
            <p>The plan daemon is not running.</p>
        </section>`;
    }
    if (failed && status == null) {
        return html`<section class="home" aria-label="Home"><h1>Home</h1>
            <p>Status unavailable. Reload to try again.</p>
            <button type="button" onClick=${reload}>Refresh</button>
        </section>`;
    }
    if (status == null) {
        return html`<section class="home" aria-label="Home"><h1>Home</h1>
            <p>Loading status…</p></section>`;
    }

    const plan = status.plan;
    const now = new Date().toISOString();
    const greyed = plan != null && plan.applied === false;
    return html`<section class="home" aria-label="Home">
        <h1>Home</h1>
        <div class="home-columns">
            <div class="home-status">
                ${greyed ? html`<p class="home-notice" role="status">
                    The last plan is shown, but nothing is being applied right now.</p>` : null}
                ${plan == null
                    ? html`<dl class="home-ledger home-plan" aria-label="Now and next">
                        <${Row} label="Now">No plan yet.<//>
                        <${Row} label="Next">The next plan will appear here.<//>
                    </dl>`
                    : html`<${PlanRows} plan=${plan} now=${now} greyed=${greyed}/>`}
                <${SiteRows} status=${status} health=${health} variant=${variant}/>
                <p class="home-update"><span>Updated at ${clock(now)}.</span>
                    <button type="button" onClick=${reload}>Refresh</button></p>
            </div>
            <${Savings} savings=${savings}/>
        </div>
    </section>`;
}
