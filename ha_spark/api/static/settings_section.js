import {html, useEffect, useRef, useState} from "./vendor/htm-3.1.1-preact-standalone.module.js";

const RESTART_REQUIRED = "Configuration save failed; restart required";
const UNKNOWN = "Save outcome unknown. Reload settings before editing again.";
const CONFLICT = "Your save was stopped because settings changed elsewhere. Nothing was saved.";
const RESTART_POLL_MS = 10000;
const CLEAR = {clear: true};
// The service latches this refusal for the rest of its run; keep it across page changes too.
let restartRequired = false;

function isNumericSelect(field) {
    return field.control === "select" && typeof field.default === "number";
}

export function parseFieldValue(field, value) {
    if (field.control === "number") {
        if (value == null || value === "") return field.default === null ? null : undefined;
        const number = Number(value);
        return Number.isFinite(number) ? number : undefined;
    }
    if (isNumericSelect(field)) {
        return Object.hasOwn(field.choices, value) ? Number(value) : undefined;
    }
    if (field.control === "list") return value.split(/[\n,]/).map(item => item.trim()).filter(Boolean).join(",");
    if (value === "" && field.default === null) return null;
    return value;
}

export function draftDiff(fields, config, draft, secrets = {}) {
    const changes = {};
    for (const field of fields) {
        const {key} = field;
        if (field.control === "secret") {
            if (draft[key]?.clear === true && config.settings[key]?.set) changes[key] = CLEAR;
            else if (typeof secrets[key] === "string" && secrets[key] !== "") changes[key] = secrets[key];
        } else if (Object.hasOwn(draft, key)) {
            const value = draft[key] === null ? null : parseFieldValue(field, draft[key]);
            if (value === null ? config.inputs.includes(key)
                : value !== undefined && value !== parseFieldValue(field, config.settings[key])) {
                changes[key] = value;
            }
        }
    }
    return changes;
}

function displayValue(field, value) {
    if (field.control === "secret") return value?.set ? "Set" : "Not set";
    if (value == null || value === "") return "Not set";
    if (field.control === "toggle") return value ? "On" : "Off";
    return field.choices?.[value] ?? `${value}${field.unit ? ` ${field.unit}` : ""}`;
}

export function sectionGist(section, config) {
    if (config?.status === "pending_restart") return "Saved, restart needed";
    if (!config?.settings) return `${section.fields.length} settings`;
    if (section.id === "display") {
        return `Dates as ${displayValue(section.fields[0], config.settings.date_format)}`;
    }
    if (section.id === "planning") {
        return `Keep ${config.settings.min_soc} %, charge up to ${config.settings.target_soc_cap} %`;
    }
    return `${section.fields.length} settings`;
}

export function conflictRows(fields, config, draft, reenter = []) {
    return fields.filter(({key}) => Object.hasOwn(draft, key) || reenter.includes(key)).map(field => {
        const {key, label} = field;
        const value = draft[key];
        return {key, label, saved: displayValue(field, config.settings[key]),
            yours: field.control === "secret" ? (value?.clear ? "Clear key" : "Replace key (enter it again)")
                : value === null ? "Use default" : displayValue(field, value)};
    });
}

export function settingsEditable(config, {busy = false, needsReload = false, blocked = false} = {}) {
    return config?.status === "live" && config.save_failed !== true && !busy && !needsReload && !blocked;
}

async function readConfig() {
    const response = await fetch("api/config", {cache: "no-store", signal: AbortSignal.timeout(15000)});
    if (!response.ok) throw new Error();
    const value = await response.json();
    if (!Number.isSafeInteger(value?.revision) || !value.settings || !value.metadata
        || !Array.isArray(value.inputs) || !["live", "pending_restart"].includes(value.status)) throw new Error();
    for (const [key, metadata] of Object.entries(value.metadata)) {
        if (metadata?.secret !== true) continue;
        const masked = value.settings[key];
        if (!masked || typeof masked !== "object" || Array.isArray(masked)
            || Object.keys(masked).length !== 2 || !Object.hasOwn(masked, "secret")
            || !Object.hasOwn(masked, "set") || masked.secret !== true || typeof masked.set !== "boolean") {
            throw new Error();
        }
    }
    return value;
}

export async function saveSection(config, draft, changes) {
    try {
        const submitted = Object.keys(changes).filter(key => config.metadata?.[key]?.secret !== true);
        const reply = fetch("api/config", {
            cache: "no-store",
            method: "POST",
            headers: {"X-HA-Spark-Request": "config", "Content-Type": "application/json"},
            body: JSON.stringify({changes, expected_revision: config.revision}),
            signal: AbortSignal.timeout(15000),
        });
        changes = null; // Do not retain submitted credentials while handling the reply.
        const response = await reply;
        if (response.status === 409) {
            return {kind: "conflict", draft, message: CONFLICT, config: await readConfig().catch(() => null)};
        }
        if (response.status === 400) {
            const {error} = await response.json();
            if (typeof error !== "string" || !error) throw new Error();
            if (error === RESTART_REQUIRED) restartRequired = true;
            return {kind: "refused", draft, message: error};
        }
        if (!response.ok) throw new Error();
        const result = await response.json();
        if (result.revision !== config.revision + 1 || !Array.isArray(result.changed)
            || !result.changed.every(key => typeof key === "string" && Object.hasOwn(config.metadata, key))
            || !submitted.every(key => result.changed.includes(key))
            || !["live", "pending_restart"].includes(result.status)) throw new Error();
        const latest = await readConfig().catch(() => null);
        if (latest?.revision >= result.revision) return {kind: "saved", config: latest, draft: {}, result};
        if (result.status === "pending_restart") {
            // The reply confirms the save, and the running values haven't changed.
            return {kind: "saved", config: {...config, status: result.status, revision: result.revision},
                draft: {}, result};
        }
    } catch {
        // A lost or unexpected reply does not tell us whether the change committed.
    }
    return {kind: "unknown", draft, message: UNKNOWN};
}

function SettingField({field, config, draft, setValue, secretInput, pending}) {
    const {key, label, control, unit, help} = field;
    const id = `setting-${key}`;
    const hint = `${id}-help`;
    const saved = config.settings[key];
    const edited = Object.hasOwn(draft, key);
    const value = !edited ? saved : draft[key] === null ? field.default : draft[key];
    const input = event => setValue(event.currentTarget.value);
    if (pending) return html`<div class="setting-field">
        <strong>${label}</strong><span>${displayValue(field, saved)}</span><small>${help}</small>
    </div>`;
    if (control === "secret") return html`<div class="setting-field">
        <label for=${id}>${label}</label>
        <span class="fact-chip">${displayValue(field, saved)}</span>
        <input id=${id} type="password" autoComplete="new-password" aria-describedby=${hint}
            disabled=${edited} onInput=${event => secretInput(key, event.currentTarget.value !== "")}/>
        <small id=${hint}>${help} Leave the box empty to keep the saved key.</small>
        ${saved?.set ? html`<button type="button" onClick=${event => {
            if (edited) setValue(undefined);
            else if (window.confirm(`Clear ${label} when you save?`)) {
                event.currentTarget.form.elements.namedItem(id).value = "";
                secretInput(key, false);
                setValue(CLEAR);
            }
        }}>${edited ? "Undo clear" : "Clear…"}</button>` : null}
        ${edited ? html`<small role="status">Will clear when saved.</small>` : null}
    </div>`;
    return html`<div class="setting-field">
        <label for=${id}>${label}${unit ? ` (${unit})` : ""}</label>
        ${control === "select" ? html`<select id=${id} aria-describedby=${hint} value=${String(value)} onChange=${input}>
            ${Object.entries(field.choices).map(([key, text]) => html`<option key=${key} value=${key}>${text}</option>`)}
        </select>` : control === "toggle" ? html`<input id=${id} type="checkbox" checked=${value} aria-describedby=${hint}
            onChange=${event => setValue(event.currentTarget.checked)}/>`
        : control === "list" ? html`<textarea id=${id} rows="2" aria-describedby=${hint}
            value=${value ?? ""} onInput=${input}/>`
        : html`<input id=${id} type=${["number", "time"].includes(control) ? control : "text"}
            aria-describedby=${hint} value=${value ?? ""} onInput=${input} min=${field.min} step=${control === "number" ? field.step ?? "any" : null}
            required=${(control === "number" && field.default !== null) || control === "time"}/>`}
        <small id=${hint}>${help}</small>
        ${field.reset && config.inputs.includes(key) ? html`<button type="button"
            disabled=${edited && draft[key] === null} onClick=${() => setValue(null)}>Use default</button>` : null}
    </div>`;
}

export function SettingsSection({section, onConfig, onBusy, config: initialConfig}) {
    const [config, setConfig] = useState(initialConfig?.status === "pending_restart" ? initialConfig : null);
    const [draft, setDraft] = useState({});
    const [typed, setTyped] = useState({}); // Presence only. Key text lives only in the password input until submit.
    const [reenter, setReenter] = useState([]);
    const [review, setReview] = useState(null);
    const [message, setMessage] = useState(null);
    const [needsReload, setNeedsReload] = useState(true);
    const [busy, setBusy] = useState(true);
    const active = useRef(false);
    const saveInFlight = useRef(false);
    const form = useRef(null);
    const pendingConfig = useRef(config);

    function publish(latest) {
        // A live read already in flight may finish after the poll sees a newer pending revision.
        if (pendingConfig.current && latest.revision < pendingConfig.current.revision) return;
        pendingConfig.current = latest.status === "pending_restart" ? latest : null;
        setConfig(latest);
        onConfig(latest);
    }

    async function reload() {
        setBusy(true);
        try {
            const latest = await readConfig();
            if (!active.current) return;
            publish(latest);
            setNeedsReload(false);
            setMessage(null);
        } catch {
            if (active.current) setMessage({kind: "error", text: "Settings unavailable. Reload to try again."});
        } finally {
            if (active.current) setBusy(false);
        }
    }

    useEffect(() => {
        active.current = true;
        void reload();
        const timer = setInterval(async () => {
            if (pendingConfig.current) return;
            const latest = await readConfig().catch(() => null);
            if (active.current && !pendingConfig.current && latest?.status === "pending_restart") {
                publish(latest);
            }
        }, RESTART_POLL_MS);
        return () => {
            active.current = false;
            clearInterval(timer);
        };
    }, []);

    const pending = config?.status === "pending_restart";
    const blocked = restartRequired || config?.save_failed === true;
    const editable = settingsEditable(config, {busy, needsReload, blocked});
    // Metadata is authoritative for ownership and secrecy; the table only selects controls.
    const fields = config ? section.fields.filter(({key, control}) => config.metadata[key]?.owner === "addon"
        && config.metadata[key].secret === (control === "secret") && Object.hasOwn(config.settings, key)) : [];
    const changed = config ? Object.keys(draftDiff(fields, config, draft)).length : 0;
    const count = changed + Object.values(typed).filter(Boolean).length;
    const invalidChoice = fields.find(field => isNumericSelect(field) && Object.hasOwn(draft, field.key)
        && draft[field.key] !== null && parseFieldValue(field, draft[field.key]) === undefined);
    const rows = config && review && !needsReload ? conflictRows(fields, config, draft, reenter) : [];

    function edit(key, value) {
        setDraft(current => {
            const next = {...current};
            if (value === undefined) delete next[key];
            else next[key] = value;
            return next;
        });
    }

    function takeSecrets(form) {
        const secrets = {};
        for (const {key, control} of fields) {
            if (control !== "secret") continue;
            const box = form.elements.namedItem(`setting-${key}`);
            if (typed[key]) secrets[key] = box.value;
            box.value = "";
        }
        setTyped({});
        return secrets;
    }

    async function save(event) {
        event.preventDefault();
        if (saveInFlight.current || !editable || !count || invalidChoice) return;
        saveInFlight.current = true;
        try {
            const changes = draftDiff(fields, config, draft, takeSecrets(event.currentTarget));
            const keysToReenter = fields.filter(({key, control}) => control === "secret"
                && typeof changes[key] === "string").map(({key}) => key);
            if (!Object.keys(changes).length) return;
            const submitted = Object.fromEntries(Object.entries(draft).filter(([key]) => Object.hasOwn(changes, key)));
            setBusy(true);
            onBusy(true);
            setMessage(null);
            const reply = saveSection(config, submitted, changes);
            for (const key of keysToReenter) delete changes[key];
            const outcome = await reply;
            if (!active.current) return;
            onBusy(false);
            setBusy(false);
            setDraft(outcome.draft);
            if (outcome.config) publish(outcome.config);
            setReenter(outcome.kind === "saved" ? [] : [...new Set([...reenter, ...keysToReenter])]);
            if (outcome.kind === "conflict" || outcome.kind === "unknown") {
                setReview(outcome.kind);
                setNeedsReload(!outcome.config);
            }
            if (outcome.kind === "saved") {
                setReview(null);
                const labels = fields.filter(({key}) => outcome.result.changed.includes(key)).map(f => f.label);
                const displayOnly = outcome.result.changed.every(key => config.metadata[key].display_only);
                setMessage({kind: "status", text: labels.length
                    ? `Saved: ${labels.join(", ")}. ${displayOnly ? "Display only." : "Replan requested (best effort)."}`
                    : "No settings changed."});
            } else if (outcome.message) {
                setMessage({kind: "error", text: outcome.message});
            }
        } finally {
            saveInFlight.current = false;
        }
    }

    return html`<div class="settings-section" aria-busy=${busy ? "true" : null}>
        ${pending ? html`<section class="mode-card settings-warning" role="status">
            <h3>Saved, restart needed</h3><p>These are the running values. Restart the add-on in Home Assistant before editing.</p>
        </section>` : null}
        ${blocked ? html`<section class="mode-card settings-warning" role="alert">
            <h3>${RESTART_REQUIRED}</h3><p>Restart the add-on in Home Assistant, then reload this page.</p>
        </section>` : null}
        ${message && !(blocked && message.text === RESTART_REQUIRED) && (!pending || message.kind === "error")
            ? html`<p class="mode-card" role=${message.kind === "error" ? "alert" : "status"}>${message.text}</p>` : null}
        ${!config && !message && !blocked ? html`<p role="status">Loading settings…</p>` : null}
        ${needsReload && !blocked && !busy ? html`<button type="button" onClick=${() => reload()}>Reload settings</button>` : null}
        ${rows.length && editable ? html`<section class="mode-card settings-warning" role="alert">
            <h3>Review before saving</h3>
            ${review === "unknown" ? html`<p>The previous save could not be confirmed. Compare your draft with the values now saved.</p>` : null}
            <dl>${rows.map(row => html`<dt key=${row.key}>${row.label}</dt><dd>Saved now: <strong>${row.saved}</strong><br/>
                Your edit: <strong>${row.yours}</strong></dd>`)}</dl>
            <div class="settings-save">
                <button class="settings-primary" type="submit" form="settings-form" disabled=${!count || !!invalidChoice}>Save my changes</button>
                <button type="button" onClick=${() => {
                    takeSecrets(form.current);
                    setDraft({}); setReenter([]); setReview(null); setMessage(null);
                }}>Keep the saved values</button>
            </div>
        </section>` : null}
        ${fields.length ? html`<form id="settings-form" ref=${form} class="settings-section" onSubmit=${save}>
            <fieldset class="mode-card settings-fields" disabled=${!editable} aria-label=${section.title}>
                ${fields.map(field => html`<${SettingField} key=${field.key} field=${field} config=${config}
                    draft=${draft} pending=${pending} setValue=${value => edit(field.key, value)}
                    secretInput=${(key, present) => setTyped(current => ({...current, [key]: present}))}/>`)}
            </fieldset>
            ${invalidChoice && editable ? html`<p role="alert">Choose a valid option for ${invalidChoice.label}.</p>` : null}
            ${!review && reenter.length && editable ? html`<p role="status">Enter the replacement key again to include it in another save.</p>` : null}
            <div class="mode-card settings-save">
                <span>${busy ? "Working…" : pending ? "Saved, waiting for restart"
                    : count ? `${count} unsaved change${count === 1 ? "" : "s"}` : "No changes"}</span>
                <button class="settings-primary" type="submit" disabled=${!editable || !count || !!invalidChoice}>${review && !pending ? "Save again" : "Save"}</button>
            </div>
        </form>` : null}
        ${section.integration ? html`<p class="mode-note">${section.integration}: use the ha-spark integration’s options in Home Assistant.</p>` : null}
    </div>`;
}
