export const DEFAULT_DATE_FORMAT = "dmy_dash";
export const DATE_FORMATS = Object.freeze({
    dmy_dash: "16-01-2026",
    dmy_slash: "16/01/2026",
    iso: "2026-01-16",
    long: "Friday 16 January",
});

export function dateFormat(value) {
    return typeof value === "string" && Object.hasOwn(DATE_FORMATS, value)
        ? value : DEFAULT_DATE_FORMAT;
}

// Apply only to instants known to be UTC, and only with an explicit household
// zone from the API. Missing/invalid zones leave the UTC calendar and clock as
// written. Never use this on timestamps already resolved to household time.
export function utcToHousehold(instant, timeZone) {
    if (!timeZone || !instant || !Number.isFinite(Date.parse(instant))) return instant;
    try {
        const parts = new Intl.DateTimeFormat("en-GB", {
            timeZone, year: "numeric", month: "2-digit", day: "2-digit",
            hour: "2-digit", minute: "2-digit", hourCycle: "h23",
        }).formatToParts(new Date(instant));
        const {year, month, day, hour, minute} = Object.fromEntries(
            parts.map(({type, value}) => [type, value]));
        return `${year.padStart(4, "0")}-${month}-${day}T${hour}:${minute}`;
    } catch (error) {
        if (!(error instanceof RangeError)) throw error;
        return instant;
    }
}

const longDate = new Intl.DateTimeFormat("en-GB", {
    weekday: "long", day: "numeric", month: "long", timeZone: "UTC",
});

// `now` is the current household calendar date or wall-clock instant, not a
// browser-local Date. Use UTC midnight only to compute the written weekday.
export function formatDate(instant, format, now) {
    if (typeof instant !== "string" || !/^\d{4}-\d\d-\d\d(?:T|$)/.test(instant)) return "";
    const date = instant.slice(0, 10);
    const calendar = new Date(`${date}T00:00:00Z`);
    if (!Number.isFinite(+calendar) || calendar.toISOString().slice(0, 10) !== date) return "";
    const [year, month, day] = date.split("-");
    switch (dateFormat(format)) {
        case "iso": return date;
        case "dmy_slash": return `${day}/${month}/${year}`;
        case "long": return `${longDate.format(calendar)}${year === now?.slice(0, 4) ? "" : ` ${year}`}`;
        default: return `${day}-${month}-${year}`;
    }
}

export function formatDateTime(instant, format, now) {
    const date = formatDate(instant, format, now);
    const time = instant?.slice(11, 16);
    return date && /^\d\d:\d\d$/.test(time) ? `${date} at ${time}` : "";
}

export function relativeDateTime(instant, now, format, current = now) {
    if (!instant) return "—";
    const day = Date.parse(instant.slice(0, 10));
    const today = Date.parse(now.slice(0, 10));
    const time = instant.slice(11, 16);
    if (day === today) return `${time} today`;
    if (day === today + 86400000) return `${time} tomorrow`;
    return formatDateTime(instant, format, current) || "—";
}
