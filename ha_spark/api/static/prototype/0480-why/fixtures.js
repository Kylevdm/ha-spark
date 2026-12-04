// Fake data for the throwaway "Why this plan" prototype (0.48.0, #833).
//
// Shaped like GET api/plan's timeline payload plus the new `why` block the
// spec describes. Sanitised: no person, household, device or brand names, no
// HA entity ids, no secrets. Inverter ids are `inverter-1`/`inverter-2`.
// Dates are December 2026, so Europe/London is UTC+00:00 throughout and the
// literal times below are London wall-clock times.

const D1 = "2026-12-04";
const D2 = "2026-12-05";
const SLOT_MS = 30 * 60 * 1000;

export const VARIANT_ORDER = ["A", "B", "C"];
export const DEFAULT_VARIANT = "A";

export const VARIANTS = {
    A: {concept: "one-glance answer"},
    B: {concept: "annotated timeline"},
    C: {concept: "decision ledger"},
};

export const STATE_INFO = [
    {id: "normal", label: "Normal — overnight charge to 80 %"},
    {id: "export-day", label: "Export day — 16:00 event needs 65 %"},
    {id: "shortfall", label: "Shortfall — runs out 18:30, 2.1 kWh short"},
    {id: "soc-untrusted", label: "SoC untrusted — SoC figures hidden"},
    {id: "replan-states", label: "Replan outcomes — all five"},
];
export const DEFAULT_STATE = STATE_INFO[0].id;

const at = (day, hhmm) => `${day}T${hhmm}:00+00:00`;
const plus = (iso, minutes) =>
    new Date(Date.parse(iso) + minutes * 60000).toISOString().replace(".000Z", "+00:00");

const CHART_START = at(D1, "12:00");
const CHART_END = at(D2, "06:00");

const slotStarts = [];
for (let t = Date.parse(CHART_START); t < Date.parse(CHART_END); t += SLOT_MS) {
    slotStarts.push(new Date(t).toISOString().replace(".000Z", "+00:00"));
}

const within = (iso, window) =>
    window != null && Date.parse(iso) >= Date.parse(window[0]) && Date.parse(iso) < Date.parse(window[1]);
const hourOf = iso => Number(iso.slice(11, 13)) + Number(iso.slice(14, 16)) / 60;
const round1 = value => Math.round(value * 10) / 10;

function loadAt(hour) {
    if (hour < 6) return 0.32;
    if (hour < 9) return 0.68;
    if (hour < 16) return 0.45;
    if (hour < 20) return 0.95;
    return 0.55;
}

function solarAt(hour) {
    if (hour < 8 || hour >= 16) return 0;
    return Math.max(0, 0.35 - Math.abs(hour - 12) * 0.08);
}

function buildSlots({cheap, event, hold, skip}) {
    return slotStarts.map(start => {
        const hour = hourOf(start);
        const peak = hour >= 16 && hour < 19;
        const inCheap = within(start, cheap);
        const inEvent = within(start, event);
        const actions = [];
        if (inCheap) actions.push("charge");
        if (within(start, hold)) actions.push("hold");
        if (inEvent) actions.push("export");
        if (within(start, skip)) actions.push("skip");
        return {
            start,
            import_price: Number((inCheap ? 0.075 : peak ? 0.345 : 0.245).toFixed(3)),
            export_price: Number((inEvent ? 1.05 : 0.15).toFixed(2)),
            cheap_frac: inCheap ? 1 : 0,
            load_kwh: Number(loadAt(hour).toFixed(3)),
            solar_kwh: Number(solarAt(hour).toFixed(3)),
            actions,
        };
    });
}

function anchors(entries) {
    return entries.map(([day, time, pct]) => ({t: Date.parse(at(day, time)), pct}));
}

function socAt(list, t) {
    if (t <= list[0].t) return list[0].pct;
    for (let i = 1; i < list.length; i += 1) {
        if (t <= list[i].t) {
            const a = list[i - 1];
            const b = list[i];
            return a.pct + (b.pct - a.pct) * ((t - a.t) / (b.t - a.t));
        }
    }
    return list[list.length - 1].pct;
}

function plannedSeries(list) {
    return slotStarts.map(start => ({at: start, soc_pct: round1(socAt(list, Date.parse(start)))}));
}

function actualSeries(list, now) {
    return slotStarts
        .filter(start => Date.parse(start) < Date.parse(now))
        .map(start => ({at: start, soc_pct: round1(socAt(list, Date.parse(start)))}));
}

const CHEAP_NORMAL = [at(D2, "00:30"), at(D2, "04:30")];
const CHEAP_EXPORT = [at(D2, "01:00"), at(D2, "04:00")];
const HOLD_NORMAL = [at(D1, "23:00"), at(D2, "00:30")];
const EVENT_EXPORT = [at(D1, "16:00"), at(D1, "17:00")];
const SKIP_EXPORT = [at(D1, "17:00"), at(D1, "17:30")];

function make({state, now, soc, actual, headline, costs, lines, why, replan, replanOutcomes = null, slots}) {
    return {
        state,
        label: STATE_INFO.find(entry => entry.id === state)?.label ?? state,
        health: {
            operating_mode: "optimise",
            fallback: null,
            save_failed: false,
            daemon: "running",
        },
        payload: {
            generated_at: plus(now, -3),
            now,
            today_start: at(D1, "00:00"),
            horizon_start: now,
            slot_minutes: 30,
            headline,
            costs,
            lines,
            slots: slots ?? buildSlots({}),
            soc: soc == null ? [] : plannedSeries(soc),
            actual: actual == null ? [] : actualSeries(actual, now),
            why,
            replan,
            replanOutcomes,
        },
    };
}

const NORMAL_WHY = {
    soc_trusted: true,
    soc_reason: null,
    summary: "Charge to 80 % overnight, because that covers tomorrow at the cheap rate.",
    limits_source: "native",
    effective: {charge_kw: 5.2, discharge_kw: 5.0, import_kw: 13.8, site_export_kw: 3.68},
    inverters: [
        {id: "inverter-1", charge_a: 12, discharge_a: 12},
        {id: "inverter-2", charge_a: 8, discharge_a: 8},
    ],
    limits_reason: "Charging is capped at 20 A in total by the two inverters' confirmed limits.",
    hardware_limit_reason: "inverter-2 accepts 8 A from its driver, less than the 10 A stored for it.",
    reserve_reason: "The plan keeps a 10 % floor, which leaves 1.35 kWh in the battery.",
    charge: {
        target_soc: 80,
        required_kwh: 6.7,
        window_start: at(D2, "00:30"),
        window_end: at(D2, "04:30"),
    },
    pre_window_drain_kwh: 1.4,
    dispatch_ev_kwh: 9.6,
    reserve: {
        label: "Reserve at 17:00 tomorrow",
        value: "4.1 kWh",
        reason: "Above the 2.1 kWh major-load reserve, so the plan is never near the supply limit in the evening.",
    },
    run_out: null,
    shortfall: null,
    export: null,
    preview: null,
    markers: [
        {
            at: at(D1, "21:40"),
            short: "Now",
            title: "Battery at 41 %",
            body: "The plan starts here. It expects 1.40 kWh of house load before the cheap window opens at 00:30.",
            facts: [["Battery now", "41 %"], ["Floor", "10 %"], ["Capacity", "13.50 kWh"]],
        },
        {
            at: at(D1, "23:00"),
            short: "EV hold",
            title: "EV dispatch 23:00–00:30",
            body: "The energy supplier plans to deliver 9.60 kWh to the car. The house battery is held while that happens.",
            facts: [["EV dispatch energy", "9.60 kWh"], ["House battery", "Held"]],
        },
        {
            at: at(D2, "00:30"),
            short: "Cheap window",
            title: "Cheap window opens at 00:30",
            body: "Charging starts at the cheap rate. The 6.70 kWh needed is split between the two inverters.",
            facts: [["inverter-1", "12 A"], ["inverter-2", "8 A"], ["Charge needed", "6.70 kWh"]],
        },
        {
            at: at(D2, "02:00"),
            short: "Target 80 %",
            title: "Target 80 % reached by 02:00",
            body: "Charging runs at 5.20 kW DC. The 10 % floor stays in the battery, and 4.1 kWh is expected to remain at 17:00 tomorrow.",
            facts: [["Target", "80 %"], ["Window ends", "04:30"]],
        },
    ],
};

function normal() {
    return make({
        state: "normal",
        now: at(D1, "21:40"),
        soc: anchors([
            [D1, "12:00", 62],
            [D1, "17:00", 49],
            [D1, "21:40", 41],
            [D1, "23:00", 39],
            [D2, "00:30", 31],
            [D2, "02:00", 80],
            [D2, "04:30", 80],
            [D2, "06:00", 78],
        ]),
        actual: anchors([
            [D1, "12:00", 60],
            [D1, "15:00", 55],
            [D1, "18:00", 50],
            [D1, "21:40", 41],
        ]),
        headline: {soc_now: 41, target_soc: 80, required_kwh: 6.7, min_soc: 10, capacity_kwh: 13.5},
        costs: {planned: 2.06, baseline: 4.37, export_revenue: null},
        lines: [
            {kind: "hold", start: at(D1, "23:00"), end: at(D2, "00:30"),
             text: "Hold the house battery while an EV dispatch is active."},
            {kind: "charge", start: at(D2, "00:30"), end: at(D2, "04:30"),
             text: "Charge the house battery with 6.70 kWh to reach 80 % SoC."},
            {kind: "reserve", start: at(D2, "17:00"), end: at(D2, "19:30"),
             text: "Keep 4.1 kWh in reserve through tomorrow evening."},
        ],
        why: NORMAL_WHY,
        replan: {outcome: "applied", reason: null, generated_at: at(D1, "21:52")},
        slots: buildSlots({cheap: CHEAP_NORMAL, hold: HOLD_NORMAL}),
    });
}

function exportDay() {
    return make({
        state: "export-day",
        now: at(D1, "13:20"),
        soc: anchors([
            [D1, "12:00", 74],
            [D1, "13:20", 72],
            [D1, "15:00", 76],
            [D1, "16:00", 78],
            [D1, "17:00", 56],
            [D1, "18:30", 50],
            [D2, "00:00", 36],
            [D2, "01:00", 34],
            [D2, "02:30", 85],
            [D2, "06:00", 85],
        ]),
        actual: anchors([
            [D1, "12:00", 73],
            [D1, "13:20", 71],
        ]),
        headline: {soc_now: 72, target_soc: 85, required_kwh: 1.8, min_soc: 10, capacity_kwh: 13.5},
        costs: {planned: 0.84, baseline: 4.12, export_revenue: 3.05},
        lines: [
            {kind: "export", start: at(D1, "16:00"), end: at(D1, "17:00"),
             text: "Export 2.90 kW from the house battery during the paid event."},
            {kind: "skip", start: at(D1, "17:00"), end: at(D1, "17:30"),
             text: "Skip the last export half-hour to keep the evening reserve."},
            {kind: "charge", start: at(D2, "01:00"), end: at(D2, "04:00"),
             text: "Top up 1.80 kWh to 85 % at the cheap rate."},
            {kind: "reserve", start: at(D1, "17:00"), end: at(D1, "20:00"),
             text: "Keep 56 % SoC after the event for the evening."},
        ],
        why: {
            soc_trusted: true,
            soc_reason: null,
            summary: "Hold charge for the paid export at 16:00, which needs 65 % battery by then.",
            limits_source: "native",
            effective: {charge_kw: 5.2, discharge_kw: 5.0, import_kw: 13.8, site_export_kw: 3.68},
            inverters: [
                {id: "inverter-1", charge_a: 10, discharge_a: 10},
                {id: "inverter-2", charge_a: 10, discharge_a: 10},
            ],
            limits_reason: "Export is capped at 3.68 kW by the site export limit, below what the battery and solar could supply.",
            hardware_limit_reason: null,
            reserve_reason: null,
            charge: {
                target_soc: 85,
                required_kwh: 1.8,
                window_start: at(D2, "01:00"),
                window_end: at(D2, "04:00"),
            },
            pre_window_drain_kwh: 0.9,
            dispatch_ev_kwh: 6.4,
            reserve: {
                label: "Reserve after the event",
                value: "56 %",
                reason: "Keeps the evening covered once the paid export stops at 17:00.",
            },
            run_out: null,
            shortfall: null,
            export: {
                funding: "Solar this afternoon tops the battery up before 16:00, so the export needs no extra charging.",
                soc_needed_pct: 65,
                soc_needed_at: at(D1, "16:00"),
                skips: [
                    {at: at(D1, "17:00"),
                     reason: "Skipped: exporting more would break the reserve for after the event."},
                ],
            },
            preview: null,
            markers: [
                {
                    at: at(D1, "13:20"),
                    short: "Now",
                    title: "Battery at 72 %",
                    body: "The paid export is nearly three hours away. The plan holds charge for it and expects 78 % by 16:00.",
                    facts: [["Battery now", "72 %"], ["Needed at 16:00", "65 %"]],
                },
                {
                    at: at(D1, "16:00"),
                    short: "Paid export",
                    title: "Paid export starts at 16:00",
                    body: "The event pays £1.05/kWh. The plan expects 78 % battery, above the 65 % the event needs.",
                    facts: [["Event rate", "£1.05/kWh"], ["Planned export", "2.90 kW"]],
                },
                {
                    at: at(D1, "17:00"),
                    short: "56 % left",
                    title: "Export stops at 17:00 with 56 % left",
                    body: "Exporting more would break the reserve and leave the evening short, so the last half-hour is skipped.",
                    facts: [["Reserve", "56 %"], ["Site export limit", "3.68 kW"]],
                },
                {
                    at: at(D2, "01:00"),
                    short: "Cheap top-up",
                    title: "Top up to 85 % at 01:00",
                    body: "1.80 kWh at the cheap rate, split evenly across the two inverters.",
                    facts: [["Charge needed", "1.80 kWh"], ["inverter-1", "10 A"], ["inverter-2", "10 A"]],
                },
            ],
        },
        replan: {outcome: "combined", reason: null, generated_at: at(D1, "13:34")},
        slots: buildSlots({cheap: CHEAP_EXPORT, event: EVENT_EXPORT, skip: SKIP_EXPORT}),
    });
}

function shortfall() {
    return make({
        state: "shortfall",
        now: at(D1, "17:45"),
        soc: anchors([
            [D1, "12:00", 64],
            [D1, "15:00", 44],
            [D1, "17:45", 19],
            [D1, "18:30", 10],
            [D2, "00:30", 10],
            [D2, "03:00", 80],
            [D2, "06:00", 78],
        ]),
        actual: anchors([
            [D1, "12:00", 66],
            [D1, "15:00", 45],
            [D1, "17:45", 19],
        ]),
        headline: {soc_now: 19, target_soc: 80, required_kwh: 8.2, min_soc: 10, capacity_kwh: 13.5},
        costs: {planned: 3.18, baseline: 4.37, export_revenue: null},
        lines: [
            {kind: "warning", start: null, end: null,
             text: "The battery is forecast to run out at 18:30, 2.1 kWh before the cheap window."},
            {kind: "charge", start: at(D2, "00:30"), end: at(D2, "04:30"),
             text: "Charge the house battery with 8.20 kWh to reach 80 % SoC."},
        ],
        why: {
            soc_trusted: true,
            soc_reason: null,
            summary: "Charging overnight cannot cover this evening: the battery is forecast to run out at 18:30, 2.1 kWh short.",
            limits_source: "legacy",
            effective: {charge_kw: 3.6, discharge_kw: 3.6, import_kw: 13.8, site_export_kw: 0},
            inverters: [],
            limits_reason: "The legacy settings describe one inverter, so charging is capped at 3.60 kW.",
            hardware_limit_reason: null,
            reserve_reason: null,
            charge: {
                target_soc: 80,
                required_kwh: 8.2,
                window_start: at(D2, "00:30"),
                window_end: at(D2, "04:30"),
            },
            pre_window_drain_kwh: 2.4,
            dispatch_ev_kwh: null,
            reserve: null,
            run_out: {at: at(D1, "18:30"), when: "before"},
            shortfall: {kwh: 2.1, when: "before"},
            export: null,
            preview: {
                limits_source: "native (preview only)",
                charge_kw: 5.2,
                discharge_kw: 5.0,
                import_kw: 13.8,
                site_export_kw: 3.68,
                target_soc: 80,
                reason: "A saved two-inverter layout is displayed, but the live writer cannot follow it yet, so it is not applied.",
            },
            markers: [
                {
                    at: at(D1, "17:45"),
                    short: "Now",
                    title: "Battery at 19 %",
                    body: "The plan is already 2.1 kWh short of the cheap window, and the battery is falling fast.",
                    facts: [["Battery now", "19 %"], ["Floor", "10 %"]],
                },
                {
                    at: at(D1, "18:30"),
                    short: "Runs out",
                    title: "Battery reaches its floor at 18:30",
                    body: "The house imports at the peak rate for the rest of the evening: 2.10 kWh more than the plan can cover.",
                    facts: [["Run-out", "18:30"], ["Shortfall", "2.10 kWh"], ["Peak rate", "£0.345/kWh"]],
                },
                {
                    at: at(D2, "00:30"),
                    short: "Cheap window",
                    title: "Charge starts at 00:30",
                    body: "8.20 kWh to reach 80 %, at 3.60 kW from the one legacy inverter.",
                    facts: [["Charge needed", "8.20 kWh"], ["Charge rate", "3.60 kW"]],
                },
                {
                    at: at(D2, "01:30"),
                    short: "Preview",
                    title: "A larger bank could be used",
                    body: "The saved two-inverter layout would charge at 5.20 kW, but it is display only and is not sent to any inverter.",
                    facts: [["Preview charge", "5.20 kW"], ["Applied limits", "3.60 kW"]],
                },
            ],
        },
        replan: {
            outcome: "not_applied",
            reason: "a device action was refused",
            generated_at: at(D1, "17:51"),
        },
        slots: buildSlots({cheap: CHEAP_NORMAL}),
    });
}

function socUntrusted() {
    return make({
        state: "soc-untrusted",
        now: at(D1, "21:40"),
        soc: null,
        actual: null,
        headline: {soc_now: null, target_soc: null, required_kwh: null, min_soc: 10, capacity_kwh: 13.5},
        costs: {planned: null, baseline: null, export_revenue: null},
        lines: [
            {kind: "warning", start: null, end: null, text: "SoC report is stale"},
            {kind: "hold", start: at(D1, "23:00"), end: at(D2, "00:30"),
             text: "Hold the house battery while an EV dispatch is active."},
        ],
        why: {
            soc_trusted: false,
            soc_reason: "SoC report is stale",
            summary: "The plan's battery figures are hidden because the battery reading is not trusted.",
            limits_source: "native",
            effective: {charge_kw: 5.2, discharge_kw: 5.0, import_kw: 13.8, site_export_kw: 3.68},
            inverters: [
                {id: "inverter-1", charge_a: 12, discharge_a: 12},
                {id: "inverter-2", charge_a: 8, discharge_a: 8},
            ],
            limits_reason: "Charging is capped at 20 A in total by the two inverters' confirmed limits.",
            hardware_limit_reason: "inverter-2 accepts 8 A from its driver, less than the 10 A stored for it.",
            reserve_reason: null,
            charge: {
                target_soc: null,
                required_kwh: null,
                window_start: at(D2, "00:30"),
                window_end: at(D2, "04:30"),
            },
            pre_window_drain_kwh: 1.4,
            dispatch_ev_kwh: 9.6,
            reserve: null,
            run_out: null,
            shortfall: null,
            export: null,
            preview: null,
            markers: [
                {
                    at: at(D1, "21:40"),
                    short: "Not trusted",
                    title: "Battery reading not trusted",
                    body: "The SoC report is stale. Every figure that depends on it is hidden until a fresh reading arrives.",
                    facts: [["Battery", "Hidden"], ["Target", "Hidden"], ["Charge needed", "Hidden"]],
                },
                {
                    at: at(D2, "00:30"),
                    short: "Cheap window",
                    title: "Cheap window 00:30–04:30",
                    body: "The limits and the charge split are still known, but the charge amount cannot be worked out without a trusted reading.",
                    facts: [["inverter-1", "12 A"], ["inverter-2", "8 A"], ["Charge", "Hidden"]],
                },
            ],
        },
        replan: {outcome: "pending", reason: null, generated_at: null},
        slots: buildSlots({hold: HOLD_NORMAL}),
    });
}

const REPLAN_GALLERY = [
    {outcome: "applied", reason: null, generated_at: at(D1, "21:52")},
    {outcome: "computed_only", reason: null, generated_at: at(D1, "21:53")},
    {outcome: "not_applied", reason: "a device action was refused", generated_at: at(D1, "21:54")},
    {outcome: "combined", reason: null, generated_at: at(D1, "21:55")},
    {outcome: "pending", reason: null, generated_at: null},
];

function replanStates() {
    const base = normal();
    return {
        ...base,
        state: "replan-states",
        label: STATE_INFO.find(entry => entry.id === "replan-states").label,
        payload: {
            ...base.payload,
            replan: REPLAN_GALLERY[0],
            replanOutcomes: REPLAN_GALLERY,
        },
    };
}

const BUILDS = {
    normal,
    "export-day": exportDay,
    shortfall,
    "soc-untrusted": socUntrusted,
    "replan-states": replanStates,
};

export function fixture(stateId) {
    const build = Object.hasOwn(BUILDS, stateId) ? BUILDS[stateId] : normal;
    return build();
}
