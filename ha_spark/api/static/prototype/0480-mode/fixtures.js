// Fixture payloads for the 0.48.0 Mode screen prototype.
//
// Shaped like the two reads the real screen makes: `/api/health` (header) and
// `/api/mode` (the screen). Times are UTC instants for the household clock
// (Europe/London, GMT in December). Nothing here is fetched or stored.
//
// Sanitised: no household, person, brand or entity ids; inverter ids are
// `inverter-1`; supervision and export ids are fake SafeIds.

const UNCHECKED = "checked by the integration when requested";

function nativePreconditions() {
    const unchecked = {passed: false, reasons: [UNCHECKED]};
    return {
        observe: {...unchecked},
        protect: {...unchecked},
        optimise: {...unchecked},
    };
}

const ADDON_LINK = {
    state: "never_connected",
    authority_owner: "addon",
    snapshot_age_s: null,
    api_version: null,
    devices: null,
};

const NATIVE_LINK = {
    state: "connected",
    authority_owner: "integration",
    snapshot_age_s: 12,
    api_version: 8,
    devices: [{id: "inverter-1", transport: "native", validation: "validated", reason: null}],
};

function state({name, now, link, mode}) {
    const authority = {
        mode: mode.mode,
        epoch: mode.epoch,
        transition: mode.transition,
        failing_actions: mode.failing_actions,
        holds: mode.holds,
        fallback: mode.fallback,
        last_changed_at: mode.last_changed_at,
        requester_kind: mode.requester_kind,
        save_failed: mode.save_failed,
    };
    return {
        name,
        now,
        health: {
            status: "ok",
            daemon: "running",
            configuration: {status: "ok"},
            plan_at: null,
            integration_link: link,
            operating_mode: mode.mode,
            authority,
        },
        mode: {authority_owner: link.authority_owner, ...mode},
    };
}

const addonOptimise = state({
    name: "addon-optimise",
    now: "2026-12-04T14:32:00+00:00",
    link: ADDON_LINK,
    mode: {
        mode: "optimise",
        epoch: 41,
        transition: null,
        failing_actions: [],
        holds: [],
        fallback: {active: false, causes: []},
        last_changed_at: "2026-12-03T21:40:00+00:00",
        requester_kind: "ingress",
        save_failed: false,
        planned_export: null,
        manual_session: null,
        supervisions: [],
        preconditions: {
            observe: {passed: true, reasons: []},
            protect: {passed: true, reasons: []},
            optimise: {passed: true, reasons: []},
        },
    },
});

const nativeSupervision = state({
    name: "native-supervision",
    now: "2026-12-04T15:10:00+00:00",
    link: NATIVE_LINK,
    mode: {
        mode: "optimise",
        epoch: 128,
        transition: null,
        failing_actions: [],
        holds: [],
        fallback: {active: false, causes: []},
        last_changed_at: null,
        requester_kind: "unknown",
        save_failed: false,
        planned_export: {
            id: "export|2026-12-04T16:00:00+00:00|2026-12-04T17:00:00+00:00",
            start: "2026-12-04T16:00:00+00:00",
            end: "2026-12-04T17:00:00+00:00",
            inverters: ["inverter-1"],
        },
        manual_session: null,
        supervisions: [{
            inverter_id: "inverter-1",
            id: "sup-7c41d2",
            event: {
                direction: "export",
                start: "2026-12-04T16:00:00+00:00",
                end: "2026-12-04T17:00:00+00:00",
            },
            ends_at: "2026-12-04T17:00:00+00:00",
        }],
        preconditions: nativePreconditions(),
    },
});

const fallbackHold = state({
    name: "fallback-hold",
    now: "2026-12-04T09:20:00+00:00",
    link: ADDON_LINK,
    mode: {
        mode: "optimise",
        epoch: 57,
        transition: {
            target: "protect",
            started_at: "2026-12-04T09:12:00+00:00",
            steps: ["cancel_export", "write_fallback"],
            failing_actions: ["cancel_export"],
        },
        failing_actions: ["cancel_export"],
        holds: [{
            cause: "dispatch",
            device_id: "inverter-1",
            confirmed: true,
            trusted_end: "2026-12-04T18:30:00+00:00",
        }],
        fallback: {active: true, causes: ["soc_integrity"]},
        last_changed_at: "2026-12-04T05:10:00+00:00",
        requester_kind: "system",
        save_failed: false,
        planned_export: null,
        manual_session: null,
        supervisions: [],
        preconditions: {
            observe: {passed: true, reasons: []},
            protect: {passed: false, reasons: ["A change to Protect is already in progress"]},
            optimise: {
                passed: false,
                reasons: [
                    "The battery level must be trusted and fresh",
                    "Fallback charging is in progress; wait for the battery level to recover",
                ],
            },
        },
    },
});

const authorityUnknown = state({
    name: "authority-unknown",
    now: "2026-12-04T11:05:00+00:00",
    link: ADDON_LINK,
    mode: {
        mode: "authority_unknown",
        epoch: null,
        transition: null,
        failing_actions: [],
        holds: [],
        fallback: {active: false, causes: []},
        last_changed_at: null,
        requester_kind: "unknown",
        save_failed: false,
        planned_export: null,
        manual_session: null,
        supervisions: [],
        preconditions: {
            observe: {passed: true, reasons: []},
            protect: {passed: false, reasons: ["The site's operating mode is not known"]},
            optimise: {
                passed: false,
                reasons: [
                    "The site's operating mode is not known",
                    "The battery level must be trusted and fresh",
                ],
            },
        },
    },
});

const manualSession = state({
    name: "manual-session",
    now: "2026-12-04T20:10:00+00:00",
    link: NATIVE_LINK,
    mode: {
        mode: "optimise",
        epoch: 129,
        transition: null,
        failing_actions: [],
        holds: [],
        fallback: {active: false, causes: []},
        last_changed_at: null,
        requester_kind: "unknown",
        save_failed: false,
        planned_export: null,
        manual_session: {
            deadline: "2026-12-04T22:00:00+00:00",
            return_to: "optimise",
            keep_protection: true,
            override_soc_trust: false,
        },
        supervisions: [],
        preconditions: nativePreconditions(),
    },
});

export const STATES = {
    "addon-optimise": addonOptimise,
    "native-supervision": nativeSupervision,
    "fallback-hold": fallbackHold,
    "authority-unknown": authorityUnknown,
    "manual-session": manualSession,
};

export const STATE_ORDER = [
    {id: "addon-optimise", label: "Add-on owned · Optimise (default)"},
    {id: "native-supervision", label: "Integration owned · supervised export"},
    {id: "fallback-hold", label: "Fallback charging + a dispatch hold"},
    {id: "authority-unknown", label: "Authority unknown · nothing written"},
    {id: "manual-session", label: "Manual session · read-only"},
];
