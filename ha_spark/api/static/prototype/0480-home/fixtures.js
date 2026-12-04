// Fake Home payloads for the 0.48.0 prototype. Their shapes follow the
// GET api/health, api/status and api/savings payloads described by the spec.
// Nothing here is fetched from a server. All names and ids are invented.

const LEDGER_STARTED_AT = "2025-03-14";
const MASKED_REASON = "SoC is not trusted, so the plan's figures are hidden.";

function moneyRange(from, to, figures) {
    const {savings, actual, noBattery, axle, free, priced, total} = figures;
    return {
        from,
        to,
        available: true,
        battery_savings_gbp: savings,
        actual_cost_gbp: actual,
        no_battery_cost_gbp: noBattery,
        axle_earnings_gbp: axle,
        free_session_value_gbp: free,
        priced_slots: priced,
        total_slots: total,
        cost_coverage: total > 0 ? priced / total : 0,
    };
}

function savingsPayload(now, week, month, all) {
    return {
        ranges: {
            week: moneyRange("2026-11-30T00:00:00+00:00", now, week),
            month: moneyRange("2026-12-01T00:00:00+00:00", now, month),
            all: moneyRange(`${LEDGER_STARTED_AT}T00:00:00+00:00`, now, all),
        },
        ledger: {available: true, started_at: LEDGER_STARTED_AT},
    };
}

function addonLink() {
    return {
        state: "never_connected",
        authority_owner: "addon",
        snapshot_age_s: null,
        api_version: null,
        native_soc_status: null,
        native_soc_pct: null,
        native_soc_age_s: null,
        devices: null,
    };
}

function planBlock({
    computedAt, socTrusted, charge, target, load, solar, deficit,
    plannedCost, baselineCost, action, reason, socStatus, nextAt, nextAction, nextReason,
}) {
    return {
        computed_at: computedAt,
        soc_trusted: socTrusted,
        charge_needed_kwh: charge,
        target_soc_pct: target,
        forecast_load_kwh: load,
        solar_forecast_kwh: solar,
        deficit_kwh: deficit,
        planned_cost_gbp: plannedCost,
        baseline_cost_gbp: baselineCost,
        status: {
            action,
            reason,
            model: "slots",
            strategy: "deficit",
            soc_status: socStatus,
            soc_reason: socStatus === "ok" ? "ok" : reason,
            export_soc_needed_pct: null,
            export_soc_needed_at: null,
        },
        next_change: nextAt === null ? null : {
            at: nextAt,
            action: nextAction,
            reason: nextReason,
        },
    };
}

function healthPayload({planAt, mode, transition = null, fallback, link}) {
    return {
        status: "ok",
        plan_at: planAt,
        daemon: "running",
        operating_mode: mode,
        authority: {
            mode,
            epoch: mode === "authority_unknown" ? null : 18,
            transition,
            transition_target: transition === null ? null : transition.target,
            transition_state: transition === null ? null : "pending",
            failing_actions: [],
            holds: [],
            fallback,
            last_changed_at: "2026-11-28T19:42:00+00:00",
            requester_kind: "ingress",
            save_failed: false,
        },
        integration_link: link,
    };
}

export const STATES = [
    {key: "normal-addon", label: "Add-on owned · Optimise · SoC trusted"},
    {key: "native-connected", label: "Integration owned · link connected"},
    {key: "link-unreachable", label: "Integration link unreachable · one read-only device"},
    {key: "soc-untrusted", label: "SoC frozen · all SoC figures hidden"},
    {key: "no-plan", label: "Daemon running · no plan yet"},
    {key: "fallback", label: "Fallback charging active"},
    {key: "version-skew", label: "Integration version mismatch"},
    {key: "switching", label: "Mode change in progress"},
];

export const FIXTURES = {
    "normal-addon": {
        key: "normal-addon",
        now: "2026-12-04T23:42:00+00:00",
        updated_s_ago: 20,
        health: healthPayload({
            planAt: "2026-12-04T23:40:00+00:00",
            mode: "optimise",
            fallback: {active: false, causes: []},
            link: addonLink(),
        }),
        status: {
            checked_at: "2026-12-04T23:42:00+00:00",
            measurement: {status: "ok", value_pct: 64, age_s: 20},
            plan: planBlock({
                computedAt: "2026-12-04T23:40:00+00:00",
                socTrusted: true,
                charge: 4.3,
                target: 85,
                load: 18.2,
                solar: 1.6,
                deficit: 0,
                plannedCost: 0.98,
                baselineCost: 2.94,
                action: "charge",
                reason: "Charging 4.3 kWh to reach 85% by 05:30.",
                socStatus: "ok",
                nextAt: "2026-12-05T05:30:00+00:00",
                nextAction: "idle",
                nextReason: "Nothing to charge, export or hold right now.",
            }),
        },
        savings: savingsPayload(
            "2026-12-04T23:42:00+00:00",
            {savings: 4.38, actual: 21.82, noBattery: 26.20, axle: 0.46, free: 0.72, priced: 239, total: 239},
            {savings: 15.42, actual: 80.86, noBattery: 96.28, axle: 2.89, free: 2.37, priced: 190, total: 191},
            {savings: 169.54, actual: 3278.96, noBattery: 3448.50, axle: 31.88, free: 15.02, priced: 29272, total: 30240},
        ),
    },

    "native-connected": {
        key: "native-connected",
        now: "2026-12-04T18:42:00+00:00",
        updated_s_ago: 12,
        health: healthPayload({
            planAt: "2026-12-04T18:40:00+00:00",
            mode: "optimise",
            fallback: {active: false, causes: []},
            link: {
                state: "connected",
                authority_owner: "integration",
                snapshot_age_s: 12,
                api_version: 6,
                native_soc_status: "ok",
                native_soc_pct: 71,
                native_soc_age_s: 17,
                devices: [
                    {id: "inverter-1", transport: "native", validation: "validated", reason: null},
                    {id: "inverter-2", transport: "native", validation: "validated", reason: null},
                ],
            },
        }),
        status: {
            checked_at: "2026-12-04T18:42:00+00:00",
            measurement: {status: "ok", value_pct: 71, age_s: 17},
            plan: planBlock({
                computedAt: "2026-12-04T18:40:00+00:00",
                socTrusted: true,
                charge: 3.2,
                target: 90,
                load: 14.8,
                solar: 3.6,
                deficit: 0,
                plannedCost: 0.92,
                baselineCost: 2.68,
                action: "idle",
                reason: "Nothing to charge, export or hold right now.",
                socStatus: "ok",
                nextAt: "2026-12-04T23:30:00+00:00",
                nextAction: "charge",
                nextReason: "Charging 3.2 kWh to reach 90% by 06:00.",
            }),
        },
        savings: savingsPayload(
            "2026-12-04T18:42:00+00:00",
            {savings: 5.12, actual: 20.04, noBattery: 25.16, axle: 0.82, free: 0.72, priced: 230, total: 230},
            {savings: 16.34, actual: 74.88, noBattery: 91.22, axle: 3.44, free: 2.31, priced: 185, total: 186},
            {savings: 191.28, actual: 3194.72, noBattery: 3386.0, axle: 38.96, free: 14.88, priced: 29424, total: 30240},
        ),
    },

    "link-unreachable": {
        key: "link-unreachable",
        now: "2026-12-04T07:26:00+00:00",
        updated_s_ago: 20,
        health: healthPayload({
            planAt: "2026-12-04T07:20:00+00:00",
            mode: "authority_unknown",
            fallback: {active: false, causes: []},
            link: {
                state: "unreachable",
                authority_owner: "integration",
                snapshot_age_s: 132,
                api_version: 6,
                native_soc_status: "ok",
                native_soc_pct: 54,
                native_soc_age_s: 128,
                devices: [
                    {id: "inverter-1", transport: "native", validation: "read_only", reason: "caching_on"},
                    {id: "inverter-2", transport: "native", validation: "validated", reason: null},
                ],
            },
        }),
        status: {
            checked_at: "2026-12-04T07:26:00+00:00",
            measurement: {status: "ok", value_pct: 54, age_s: 128},
            plan: planBlock({
                computedAt: "2026-12-04T07:20:00+00:00",
                socTrusted: true,
                charge: 5.6,
                target: 80,
                load: 21.2,
                solar: 1.4,
                deficit: 0,
                plannedCost: 1.74,
                baselineCost: 3.96,
                action: "idle",
                reason: "Nothing to charge, export or hold right now.",
                socStatus: "ok",
                nextAt: "2026-12-04T23:30:00+00:00",
                nextAction: "charge",
                nextReason: "Charging 5.6 kWh to reach 80% by 05:30.",
            }),
        },
        savings: savingsPayload(
            "2026-12-04T07:26:00+00:00",
            {savings: 3.98, actual: 18.72, noBattery: 22.70, axle: 0.38, free: 0.48, priced: 204, total: 207},
            {savings: 9.76, actual: 52.44, noBattery: 62.20, axle: 1.92, free: 1.44, priced: 183, total: 186},
            {savings: 162.14, actual: 3298.62, noBattery: 3460.76, axle: 30.14, free: 13.62, priced: 29090, total: 30240},
        ),
    },

    "soc-untrusted": {
        key: "soc-untrusted",
        now: "2026-12-04T14:08:00+00:00",
        updated_s_ago: 20,
        health: healthPayload({
            planAt: "2026-12-04T14:00:00+00:00",
            mode: "optimise",
            fallback: {active: false, causes: []},
            link: addonLink(),
        }),
        status: {
            checked_at: "2026-12-04T14:08:00+00:00",
            measurement: {status: "unchanged_too_long", value_pct: null, age_s: 5400},
            plan: planBlock({
                computedAt: "2026-12-04T14:00:00+00:00",
                socTrusted: false,
                charge: null,
                target: null,
                load: 17.8,
                solar: 3.4,
                deficit: null,
                plannedCost: null,
                baselineCost: null,
                action: "idle",
                reason: MASKED_REASON,
                socStatus: "unchanged_too_long",
                nextAt: "2026-12-04T23:30:00+00:00",
                nextAction: "charge",
                nextReason: MASKED_REASON,
            }),
        },
        savings: savingsPayload(
            "2026-12-04T14:08:00+00:00",
            {savings: 4.04, actual: 19.88, noBattery: 23.92, axle: 0.46, free: 0.72, priced: 196, total: 196},
            {savings: 11.62, actual: 66.42, noBattery: 78.04, axle: 2.31, free: 1.92, priced: 171, total: 172},
            {savings: 159.88, actual: 3298.18, noBattery: 3458.06, axle: 29.88, free: 14.04, priced: 29000, total: 30240},
        ),
    },

    "no-plan": {
        key: "no-plan",
        now: "2026-12-04T09:05:00+00:00",
        updated_s_ago: 3,
        health: healthPayload({
            planAt: null,
            mode: "optimise",
            fallback: {active: false, causes: []},
            link: addonLink(),
        }),
        status: {
            checked_at: "2026-12-04T09:05:00+00:00",
            measurement: {status: "ok", value_pct: 58, age_s: 21},
            plan: null,
        },
        savings: savingsPayload(
            "2026-12-04T09:05:00+00:00",
            {savings: 3.71, actual: 18.06, noBattery: 21.77, axle: 0.42, free: 0.64, priced: 186, total: 186},
            {savings: 10.24, actual: 58.92, noBattery: 69.16, axle: 2.18, free: 1.84, priced: 161, total: 162},
            {savings: 154.62, actual: 3312.44, noBattery: 3467.06, axle: 28.44, free: 13.92, priced: 28910, total: 30240},
        ),
    },

    "version-skew": {
        key: "version-skew",
        now: "2026-12-04T10:18:00+00:00",
        updated_s_ago: 20,
        health: healthPayload({
            planAt: "2026-12-04T10:10:00+00:00",
            mode: "authority_unknown",
            fallback: {active: false, causes: []},
            link: {
                state: "version_skew",
                authority_owner: "integration",
                snapshot_age_s: null,
                api_version: 6,
                native_soc_status: "unavailable",
                native_soc_pct: null,
                native_soc_age_s: null,
                devices: null,
            },
        }),
        status: {
            checked_at: "2026-12-04T10:18:00+00:00",
            measurement: {status: "unavailable", value_pct: null, age_s: null},
            plan: planBlock({
                computedAt: "2026-12-04T10:10:00+00:00",
                socTrusted: false,
                charge: null,
                target: null,
                load: 16.4,
                solar: 4.2,
                deficit: null,
                plannedCost: null,
                baselineCost: null,
                action: "idle",
                reason: MASKED_REASON,
                socStatus: "unavailable",
                nextAt: "2026-12-04T23:30:00+00:00",
                nextAction: "charge",
                nextReason: MASKED_REASON,
            }),
        },
        savings: savingsPayload(
            "2026-12-04T10:18:00+00:00",
            {savings: 3.86, actual: 18.44, noBattery: 22.30, axle: 0.42, free: 0.64, priced: 180, total: 180},
            {savings: 10.92, actual: 61.02, noBattery: 71.94, axle: 2.24, free: 1.88, priced: 155, total: 156},
            {savings: 155.04, actual: 3304.62, noBattery: 3459.66, axle: 28.62, free: 13.96, priced: 28944, total: 30240},
        ),
    },

    switching: {
        key: "switching",
        now: "2026-12-04T17:05:00+00:00",
        updated_s_ago: 20,
        health: healthPayload({
            planAt: "2026-12-04T17:00:00+00:00",
            mode: "optimise",
            transition: {target: "observe", state: "pending"},
            fallback: {active: false, causes: []},
            link: addonLink(),
        }),
        status: {
            checked_at: "2026-12-04T17:05:00+00:00",
            measurement: {status: "ok", value_pct: 52, age_s: 19},
            plan: planBlock({
                computedAt: "2026-12-04T17:00:00+00:00",
                socTrusted: true,
                charge: 7.2,
                target: 85,
                load: 20.1,
                solar: 1.9,
                deficit: 0,
                plannedCost: 1.62,
                baselineCost: 3.88,
                action: "idle",
                reason: "Nothing to charge, export or hold right now.",
                socStatus: "ok",
                nextAt: "2026-12-04T23:30:00+00:00",
                nextAction: "charge",
                nextReason: "Charging 7.2 kWh to reach 85% by 05:30.",
            }),
        },
        savings: savingsPayload(
            "2026-12-04T17:05:00+00:00",
            {savings: 4.18, actual: 20.88, noBattery: 25.06, axle: 0.44, free: 0.68, priced: 226, total: 226},
            {savings: 13.24, actual: 71.44, noBattery: 84.68, axle: 2.62, free: 2.12, priced: 160, total: 161},
            {savings: 166.18, actual: 3290.22, noBattery: 3456.40, axle: 31.18, free: 14.62, priced: 29206, total: 30240},
        ),
    },

    fallback: {
        key: "fallback",
        now: "2026-12-04T23:52:00+00:00",
        updated_s_ago: 14,
        health: healthPayload({
            planAt: "2026-12-04T22:10:00+00:00",
            mode: "optimise",
            fallback: {active: true, causes: ["soc_integrity"]},
            link: addonLink(),
        }),
        status: {
            checked_at: "2026-12-04T23:52:00+00:00",
            measurement: {status: "ok", value_pct: 67, age_s: 24},
            plan: planBlock({
                computedAt: "2026-12-04T22:10:00+00:00",
                socTrusted: true,
                charge: 6.1,
                target: 90,
                load: 18.6,
                solar: 1.8,
                deficit: 0,
                plannedCost: 1.42,
                baselineCost: 3.74,
                action: "idle",
                reason: "Nothing to charge, export or hold right now.",
                socStatus: "ok",
                nextAt: "2026-12-05T00:30:00+00:00",
                nextAction: "charge",
                nextReason: "Charging 6.1 kWh to reach 90% by 05:30.",
            }),
        },
        savings: savingsPayload(
            "2026-12-04T23:52:00+00:00",
            {savings: 4.41, actual: 21.94, noBattery: 26.35, axle: 0.46, free: 0.72, priced: 239, total: 239},
            {savings: 15.52, actual: 81.06, noBattery: 96.58, axle: 2.89, free: 2.37, priced: 190, total: 191},
            {savings: 169.74, actual: 3278.04, noBattery: 3447.78, axle: 31.88, free: 15.02, priced: 29272, total: 30240},
        ),
    },
};
