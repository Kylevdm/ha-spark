// Sanitised fake payloads for the 0.48.0 Activity screen tripod.
// Shaped like a plausible GET api/activity day payload: the day's half-hour
// asks, the captured activity rows (mode changes, export events, command
// results, notifications) and the Axle events, with per-source availability.
// No household, person, device-brand or HA entity names. Times are
// Europe/London in December (GMT, +00:00). Inverter ids like inverter-1.

export const STATES = ["busy-day", "observe-day", "native-day", "unavailable", "soc-untrusted"];

export const STATE_LABELS = {
    "busy-day": "Busy day (Optimise)",
    "observe-day": "Observe day",
    "native-day": "Native day (integration-owned)",
    "unavailable": "Unavailable (activity record missing)",
    "soc-untrusted": "Battery level not trusted",
};

const DAYS = [
    {date: "2026-12-04", label: "Thursday 4 December"},
    {date: "2026-12-03", label: "Wednesday 3 December"},
];

const pad = value => String(value).padStart(2, "0");
const minutes = value => Number(value.slice(0, 2)) * 60 + Number(value.slice(3, 5));

function instant(date, at) {
    return `${date}T${pad(Math.floor(at / 60))}:${pad(at % 60)}:00+00:00`;
}

function nextDate(date) {
    const day = new Date(`${date}T00:00:00Z`);
    day.setUTCDate(day.getUTCDate() + 1);
    return day.toISOString().slice(0, 10);
}

// Half-hour asks as [fromMinute, toMinute, ask] ranges.
function profile(ranges) {
    return at => {
        for (const [from, to, ask] of ranges) if (at >= from && at < to) return ask;
        return {};
    };
}

const BUSY = profile([
    [0, 180, {hold: true}],          // 00:00-03:00 hold for the morning
    [180, 300, {charge: 45}],        // 03:00-05:00 cheap charge
    [300, 420, {hold: true}],        // 05:00-07:00 hold through the peak
    [720, 810, {charge: 18}],        // 12:00-13:30 daytime top-up
    [930, 1020, {hold: true}],       // 15:30-17:00 hold before the export
    [1020, 1110, {export: 3.6}],     // 17:00-18:30 export window
    [1320, 1410, {charge: 30}],      // 22:00-23:30 overnight charge
    [1410, 1440, {hold: true}],      // 23:30-24:00 hold
]);

const QUIET = profile([
    [0, 180, {hold: true}],
    [180, 300, {charge: 40}],
    [960, 1080, {hold: true}],
    [1380, 1440, {charge: 32}],
]);

const OBSERVE = profile([
    [0, 180, {hold: true}],
    [180, 300, {charge: 48}],
    [300, 420, {hold: true}],
    [720, 810, {charge: 20}],
    [960, 1080, {hold: true}],
    [1320, 1440, {charge: 36}],
]);

const NATIVE = profile([
    [0, 180, {hold: true}],
    [180, 300, {charge: 45}],
    [960, 1020, {hold: true}],
    [1020, 1110, {export: 3.6}],
    [1320, 1410, {charge: 30}],
]);

// A plausible battery-level curve, so a half-hour's detail can show the
// captured planned and actual figures (ticket 10). The screen hides these
// whenever soc_trusted is false.
function socSeries(slots) {
    let level = 52;
    return slots.map(slot => {
        const planned = Math.round(level * 10) / 10;
        if (slot.charge_current_a > 0) level += slot.charge_current_a * 0.11;
        else if (slot.export_kw > 0) level -= slot.export_kw * 1.6;
        else if (!slot.hold) level -= 0.5;
        level = Math.max(14, Math.min(96, level));
        const actual = planned + (slot.export_kw > 0 ? 0.4 : -0.3);
        return {planned, actual: Math.round(actual * 10) / 10};
    });
}

function buildSlots(date, spec, newest) {
    const ask = newest ? spec.today : spec.older;
    const slots = [];
    for (let i = 0; i < 48; i++) {
        const at = i * 30;
        const wanted = ask(at) ?? {};
        slots.push({
            start: instant(date, at),
            mode: spec.modeAt ? spec.modeAt(at) : spec.mode,
            native_mode: spec.nativeAt ? spec.nativeAt(at) : null,
            charge_current_a: wanted.charge ?? 0,
            export_kw: wanted.export ?? 0,
            hold: Boolean(wanted.hold),
        });
    }
    const soc = socSeries(slots);
    const showSoc = spec.socTrusted === true || spec.forceSoc === true;
    return slots.map((slot, i) => ({
        ...slot,
        planned_soc_pct: showSoc ? soc[i].planned : null,
        actual_soc_pct: showSoc ? soc[i].actual : null,
    }));
}

function event(date, at, fields) {
    return {at: instant(date, at), ...fields};
}

function exportSequence(date, options = {}) {
    const {inverter = "inverter-1", start = "17:00", end = "18:30", kw = 3.6,
        delivered = 5.1, outcome = "cleanup_verified"} = options;
    const shared = {
        export_id: `export-${date}-${start}`,
        inverter,
        window_start: instant(date, minutes(start)),
        window_end: instant(date, minutes(end)),
        export_kw: kw,
    };
    const rows = [
        event(date, minutes(start) - 2, {kind: "export", transition: "armed", ...shared}),
        event(date, minutes(start), {kind: "export", transition: "started", ...shared}),
    ];
    if (outcome === "cleanup_verified") {
        rows.push(event(date, minutes(end) + 2, {
            kind: "export", transition: "cleanup_verified", ...shared, delivered_kwh: delivered,
        }));
    }
    if (outcome === "tripped") {
        rows.push(event(date, minutes(start) + 12, {kind: "export", transition: "tripped", ...shared}));
    }
    return rows;
}

function axleEvent(date, start, end, fields) {
    return {
        start: instant(date, minutes(start)),
        end: instant(date, minutes(end)),
        ...fields,
    };
}

const busyToday = date => [
    event(date, minutes("05:58"), {
        kind: "mode_change", from: "observe", to: "optimise", requester: "ingress",
    }),
    event(date, minutes("06:02"), {kind: "command", command: "replan", outcome: "applied"}),
    ...exportSequence(date),
    event(date, minutes("19:30"), {kind: "notification", theme: "battery_forecast_short"}),
    event(date, minutes("20:00"), {kind: "notification", theme: "v2l_request"}),
];

const busyOlder = date => [
    event(date, minutes("20:00"), {kind: "notification", theme: "v2l_request"}),
];

const observeToday = date => [
    event(date, minutes("09:15"), {kind: "command", command: "replan", outcome: "computed_only"}),
    event(date, minutes("20:00"), {kind: "notification", theme: "v2l_request"}),
];

const nativeToday = date => [
    event(date, minutes("02:00"), {kind: "command", command: "sync_clock", outcome: "applied"}),
    event(date, minutes("14:00"), {
        kind: "mode_change", from: "optimise", to: "protect", requester: "unknown",
    }),
    event(date, minutes("14:30"), {
        kind: "mode_change", from: "protect", to: "optimise", requester: "unknown",
    }),
    ...exportSequence(date),
    event(date, minutes("19:30"), {kind: "notification", theme: "battery_forecast_short"}),
];

const nativeOlder = date => exportSequence(date, {outcome: "tripped"});

const noEvents = () => [];
const noAxle = () => [];
const oneExportAxle = date => [axleEvent(date, "17:00", "18:30", {
    direction: "export",
    price_gbp_per_kwh: 1.05,
    delivered_kwh: 5.1,
    outcome: "delivered",
})];

const SPECS = {
    "busy-day": {
        mode: "optimise",
        owner: "addon",
        socTrusted: true,
        modeAt: at => (at < 360 ? "observe" : "optimise"),
        today: BUSY,
        older: QUIET,
        eventsToday: busyToday,
        eventsOlder: busyOlder,
        axleToday: oneExportAxle,
        axleOlder: noAxle,
        unavailable: {},
    },
    "observe-day": {
        mode: "observe",
        owner: "addon",
        socTrusted: true,
        today: OBSERVE,
        older: QUIET,
        eventsToday: observeToday,
        eventsOlder: noEvents,
        axleToday: date => [axleEvent(date, "13:00", "14:00", {
            direction: "import",
            price_gbp_per_kwh: 1,
            delivered_kwh: 3.2,
            outcome: "delivered",
        })],
        axleOlder: noAxle,
        unavailable: {},
    },
    "native-day": {
        mode: "optimise",
        owner: "integration",
        socTrusted: true,
        modeAt: () => "authority_unknown",
        nativeAt: at => {
            if (at >= 540 && at < 600) return "unknown";   // snapshot stale 09:00-10:00
            if (at >= 840 && at < 870) return "protect";   // 14:00-14:30
            return "optimise";
        },
        today: NATIVE,
        older: NATIVE,
        eventsToday: nativeToday,
        eventsOlder: nativeOlder,
        axleToday: oneExportAxle,
        axleOlder: noAxle,
        unavailable: {},
    },
    unavailable: {
        mode: "optimise",
        owner: "addon",
        socTrusted: true,
        today: BUSY,
        older: QUIET,
        eventsToday: noEvents,
        eventsOlder: noEvents,
        axleToday: oneExportAxle,
        axleOlder: noAxle,
        unavailable: {activity: true},
    },
    "soc-untrusted": {
        mode: "optimise",
        owner: "addon",
        socTrusted: false,
        // Present in the payload so the screen can be checked for hiding them.
        forceSoc: true,
        modeAt: at => (at < 360 ? "observe" : "optimise"),
        today: BUSY,
        older: QUIET,
        eventsToday: busyToday,
        eventsOlder: busyOlder,
        axleToday: oneExportAxle,
        axleOlder: noAxle,
        unavailable: {},
    },
};

export function fixture(name, dayIndex = 0) {
    const spec = SPECS[name] ?? SPECS["busy-day"];
    const index = Math.max(0, Math.min(dayIndex, DAYS.length - 1));
    const day = DAYS[index];
    const newest = index === 0;
    const slots = buildSlots(day.date, spec, newest);
    return {
        day: {
            date: day.date,
            label: day.label,
            from: instant(day.date, 0),
            to: `${nextDate(day.date)}T00:00:00+00:00`,
            has_older: index < DAYS.length - 1,
            has_newer: index > 0,
        },
        mode: spec.mode,
        authority_owner: spec.owner,
        soc_trusted: spec.socTrusted,
        unavailable: {slots: false, activity: false, axle: false, ...spec.unavailable},
        slots,
        events: newest ? spec.eventsToday(day.date) : spec.eventsOlder(day.date),
        axle_events: newest ? spec.axleToday(day.date) : spec.axleOlder(day.date),
    };
}
