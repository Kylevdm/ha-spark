// Plain-word formatting shared by the three Home variants. Fixed tables only:
// an unknown code always gets a generic phrase and is never echoed.

const LONDON = "Europe/London";

const clockFormat = new Intl.DateTimeFormat("en-GB", {
    timeZone: LONDON, hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const dayFormat = new Intl.DateTimeFormat("en-GB", {
    timeZone: LONDON, year: "numeric", month: "2-digit", day: "2-digit",
});
const longDateFormat = new Intl.DateTimeFormat("en-GB", {
    timeZone: LONDON, day: "numeric", month: "long", year: "numeric",
});
const weekdayFormat = new Intl.DateTimeFormat("en-GB", {
    timeZone: LONDON, weekday: "short", day: "numeric", month: "short",
});
const moneyFormat = new Intl.NumberFormat("en-GB", {
    style: "currency", currency: "GBP",
});
const countFormat = new Intl.NumberFormat("en-GB");

export const MODES = {
    observe: {word: "Observe", detail: "plans are shown but nothing is written"},
    protect: {word: "Protect", detail: "the battery is kept from feeding the car"},
    optimise: {word: "Optimise", detail: "the full plan runs"},
    authority_unknown: {word: "Authority unknown", detail: "nothing is written"},
};

const FALLBACK_CAUSES = {
    soc_integrity: "the battery level could not be trusted when fallback started",
    addon_liveness: "the add-on lost contact with the integration",
    other: "another cause",
};

const SOC_REASONS = {
    implausible: "SoC disagrees with battery energy flow",
    read_failed: "SoC read from Home Assistant failed",
    unavailable: "SoC sensor unavailable",
    malformed: "SoC state is not a number",
    not_finite: "SoC state is not finite",
    out_of_range: "SoC outside 0–100%",
    report_time_unusable: "SoC last_reported is missing or unusable",
    report_time_future: "SoC last_reported is in the future",
    stale: "SoC report is stale",
    unchanged_too_long:
        "SoC unchanged beyond the maximum age despite a live source",
};

const LINK_WORDS = {
    connected: "Connected",
    unreachable: "Unreachable",
    never_connected: "Never connected",
    version_skew: "Version mismatch",
};

const DEVICE_REASONS = {
    unvalidated_identity: "the inverter's identity has not been validated",
    identity_read_failed: "the inverter's identity could not be read",
    v2_tou_firmware: "the firmware has a known time-of-use fault",
    caching_on: "gateway caching is on",
    gateway_not_owned: "ha-spark does not own the gateway",
    unreachable: "the device could not be reached",
    held_identity_remapped: "the held identity was remapped",
};

const RANGE_LABELS = {
    week: "This week",
    month: "This month",
    all: "Since the ledger began",
};

export function modeWord(code) {
    return (MODES[code] ?? MODES.authority_unknown).word;
}

export function modeDetail(code) {
    return (MODES[code] ?? MODES.authority_unknown).detail;
}

export function fallbackSentence(fallback) {
    if (!fallback?.active) return "Fallback charging is not active.";
    const causes = (fallback.causes ?? [])
        .map(cause => FALLBACK_CAUSES[cause] ?? FALLBACK_CAUSES.other);
    const why = causes.length > 0 ? ` — ${causes.join(" and ")}` : "";
    return `Fallback charging is active${why}.`;
}

export function clock(instant) {
    return instant == null ? "—" : clockFormat.format(new Date(instant));
}

export function longDate(value) {
    return value == null ? "—" : longDateFormat.format(new Date(value));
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
    const tomorrow = new Date(
        Date.parse(`${today}T00:00:00Z`) + 86_400_000,
    ).toISOString().slice(0, 10);
    if (day === tomorrow) return `${clock(instant)} tomorrow`;
    return `${weekdayFormat.format(new Date(instant))} at ${clock(instant)}`;
}

export function ageWords(seconds) {
    if (seconds == null) return "unknown";
    const total = Math.max(0, Math.round(seconds));
    if (total < 60) return `${total} s`;
    const minutes = Math.floor(total / 60);
    const rest = total % 60;
    if (minutes < 60) return rest > 0 ? `${minutes} min ${rest} s` : `${minutes} min`;
    const hours = Math.floor(minutes / 60);
    const restMinutes = minutes % 60;
    return restMinutes > 0 ? `${hours} h ${restMinutes} min` : `${hours} h`;
}

export function money(value) {
    return value == null ? "—" : moneyFormat.format(value);
}

export function count(value) {
    return value == null ? "—" : countFormat.format(value);
}

export function percent(value) {
    if (value == null) return "—";
    const shown = value * 100;
    return `${shown >= 99.95 ? "100" : shown.toFixed(1)}%`;
}

export function socInfo(measurement) {
    const status = measurement?.status;
    if (status == null) {
        return {
            trusted: false,
            heading: "Not known",
            detail: "No battery reading yet.",
        };
    }
    if (status === "ok" && measurement.value_pct != null) {
        const checked = measurement.age_s == null
            ? "" : `, checked ${ageWords(measurement.age_s)} ago`;
        return {
            trusted: true,
            heading: `${Math.round(measurement.value_pct)}%`,
            detail: `Trusted${checked}.`,
        };
    }
    return {
        trusted: false,
        heading: "Not trusted",
        detail: `${SOC_REASONS[status] ?? "The battery reading could not be trusted"}.`,
    };
}

export function linkInfo(link) {
    const state = link?.state ?? "never_connected";
    const word = LINK_WORDS[state] ?? "Unknown";
    const owner = link?.authority_owner === "integration"
        ? "The integration owns this site."
        : "The add-on owns this site.";
    let detail;
    if (state === "connected") {
        detail = link?.snapshot_age_s == null
            ? "No snapshot received yet."
            : `Last snapshot ${ageWords(link.snapshot_age_s)} old.`;
    } else if (state === "unreachable") {
        detail = link?.snapshot_age_s == null
            ? "No snapshot received yet."
            : `Last snapshot ${ageWords(link.snapshot_age_s)} old.`;
    } else if (state === "version_skew") {
        detail = "The integration and the add-on are not on the same version.";
    } else if (link?.authority_owner === "addon") {
        detail = "The integration is not in use; the add-on runs this site.";
    } else {
        detail = "The integration has not connected to this site.";
    }
    let nativeSoc = null;
    if (link?.native_soc_status === "ok" && link?.native_soc_age_s != null) {
        nativeSoc = `Battery reading from the integration ${ageWords(link.native_soc_age_s)} old.`;
    } else if (link?.native_soc_status != null) {
        nativeSoc = "Battery reading from the integration is unavailable.";
    }
    return {word, detail, owner, nativeSoc};
}

export function readOnlyRows(link) {
    return (link?.devices ?? [])
        .filter(device => device.validation === "read_only")
        .map(device => ({
            id: device.id,
            reason: DEVICE_REASONS[device.reason] ?? "an unlisted reason",
        }));
}

export function readOnlyText(link) {
    const rows = readOnlyRows(link);
    if (rows.length === 0) return "No read-only devices.";
    return rows.map(row => `${row.id} is read-only: ${row.reason}.`).join(" ");
}

export function savingsRanges(savings) {
    const ranges = savings?.ranges ?? {};
    return ["week", "month", "all"]
        .filter(key => ranges[key] != null)
        .map(key => ({key, label: RANGE_LABELS[key], ...ranges[key]}));
}

export function coverageText(range) {
    if (!range || range.unavailable) return "Coverage unavailable";
    return `${percent(range.cost_coverage)} covered · `
        + `${countFormat.format(range.priced_slots)} of `
        + `${countFormat.format(range.total_slots)} half-hours priced`;
}

export function coverageShort(range) {
    if (!range || range.unavailable) return "Unavailable";
    return `${percent(range.cost_coverage)} `
        + `(${countFormat.format(range.priced_slots)}/${countFormat.format(range.total_slots)})`;
}

export function axleLine(range) {
    if (!range || range.unavailable) return "Axle earnings unavailable.";
    return range.axle_earnings_gbp > 0
        ? `Including ${money(range.axle_earnings_gbp)} estimated Axle earnings.`
        : "No Axle earnings.";
}

export function axleShort(range) {
    if (!range || range.unavailable) return "Unavailable";
    return range.axle_earnings_gbp > 0
        ? `${money(range.axle_earnings_gbp)} estimated`
        : "None";
}

export function freeLine(range) {
    if (!range || range.unavailable) return "Free-session value unavailable.";
    return `Free sessions: worth ${money(range.free_session_value_gbp)} at your normal rate. `
        + "Partly counted in Battery savings; never added to them.";
}

const ACTION_WORDS = {
    charge: "Charging",
    export: "Exporting",
    hold: "Holding",
    idle: "Idle",
};

export function actionWord(plan) {
    const action = plan?.status?.action;
    return action == null ? null : ACTION_WORDS[action] ?? "Working";
}

export function nowText(plan) {
    if (plan == null) return "No plan yet.";
    return plan.status?.reason || "The plan is being computed.";
}

export function nextText(plan, now) {
    if (plan == null) return {when: null, text: "The next plan will appear here."};
    const next = plan.next_change;
    if (next == null) return {when: null, text: "Nothing changes in the next day."};
    return {when: whenLabel(next.at, now), text: next.reason};
}
