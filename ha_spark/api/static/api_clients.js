import {html, useEffect, useRef, useState} from "./vendor/htm-3.1.1-preact-standalone.module.js";
import {formatDateTime, utcToHousehold} from "./dates.js";

const PATH = "api/api-clients";
const TIMEOUT_MS = 15000;
// Keep in step with CLIENT_NAME_PATTERN. HTML pattern uses the v flag, so escape the hyphen.
const NAME_PATTERN = String.raw`[a-z0-9_\-]{1,32}`;
const CLIENT_NAME = new RegExp(`^${NAME_PATTERN}$`);
const TOKEN_PATTERN = /^[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}$/;

// Update synchronously so the hashchange handler never depends on a render.
export let apiClientNavigationLocked = false;

export function apiClientsGist(data, loading) {
    if (!data) return loading ? "Loading…" : "Unavailable";
    const revoked = data.clients.filter(client => client.revoked_at !== null).length;
    const active = data.clients.length - revoked;
    const count = active === 0 ? "No clients" : `${active} ${active === 1 ? "client" : "clients"}`;
    return revoked ? `${count}, ${revoked} revoked` : count;
}

export function clientRowText(client, {format, now, timeZone} = {}) {
    const at = instant => formatDateTime(utcToHousehold(instant, timeZone), format, now) || "unknown time";
    return {
        created: `Created ${at(client.created_at)}`,
        lastUsed: `Last used ${client.last_authenticated_at === null ? "never" : at(client.last_authenticated_at)}`,
        revoked: client.revoked_at === null ? "" : `Revoked ${at(client.revoked_at)}`,
    };
}

export function clientReply(revoking, name, status, reply, timedOut = false) {
    if (status === 200) {
        if (revoking && reply?.revoked === name) return {kind: "success", text: `${name} revoked.`};
        if (!revoking && reply?.name === name && typeof reply.token === "string" &&
            TOKEN_PATTERN.test(reply.token)) return {kind: "success"};
    }
    if (status === 400 && reply?.error === "invalid client name") {
        return {kind: revoking ? "error" : "field", text: "Check the client name."};
    }
    if (!revoking && status === 409) {
        return {kind: "field", text: "That name is already used."};
    }
    if (revoking && status === 404 && reply?.error === "unknown API client") {
        return {kind: "error", text: "That client is already gone."};
    }
    if (status === 503 && reply?.error === "API clients unavailable") {
        return {kind: "error", text: "API clients are unavailable."};
    }
    if ([403, 415].includes(status) || (status === 503 && reply?.error === "configuration_repair")) {
        return {kind: "error", text: "API client change refused."};
    }
    const timeout = timedOut || status === 408 || status === 504 ? "The request timed out. " : "";
    const next = revoking ? "Check the list to see whether the client was revoked."
        : `If ${name} now appears in the list, revoke it and create a client with a new name.`;
    return {kind: "error", text: `${timeout}Outcome unknown. ${next}`};
}

function validList(reply) {
    const validDate = value => typeof value === "string" && Number.isFinite(Date.parse(value));
    return ["on", "off"].includes(reply?.agent_surface) && typeof reply.agent_expose_port === "boolean" &&
        Array.isArray(reply.clients) && reply.clients.every(client =>
            typeof client?.name === "string" && CLIENT_NAME.test(client.name) &&
            validDate(client.created_at) &&
            [client.last_authenticated_at, client.revoked_at].every(at => at === null || validDate(at)));
}

export function useApiClients() {
    const [data, setData] = useState(null);
    const [loading, setLoading] = useState(true);
    async function load() {
        setLoading(true);
        try {
            const response = await fetch(PATH, {
                cache: "no-store", redirect: "error", signal: AbortSignal.timeout(TIMEOUT_MS),
            });
            if (!response.ok) throw new Error();
            const reply = await response.json();
            if (!validList(reply)) throw new Error();
            setData(reply);
        } catch {
            setData(null);
        } finally {
            setLoading(false);
        }
    }
    useEffect(() => { void load(); }, []);
    return {data, loading, load};
}

export function ApiClientsPage({list, dates, onBusy}) {
    const {data, loading, load} = list;
    const [phase, setPhase] = useState(null);
    const [name, setName] = useState("");
    const [token, setToken] = useState(null);
    const [saved, setSaved] = useState(false);
    const [copyStatus, setCopyStatus] = useState("");
    const [fieldError, setFieldError] = useState("");
    const [result, setResult] = useState(null);
    const [busy, setBusy] = useState(false);
    const dialog = useRef(null);
    const title = useRef(null);
    const open = phase !== null;
    const locked = busy || (phase === "token" && !saved);

    useEffect(() => () => { apiClientNavigationLocked = false; }, []);
    useEffect(() => {
        if (!open) return;
        const modal = dialog.current;
        modal.showModal();
        return () => modal.close();
    }, [open]);
    useEffect(() => {
        if (phase === "token") title.current.focus();
    }, [phase]);

    function begin(next, clientName = "") {
        setName(clientName);
        setFieldError("");
        setResult(null);
        setSaved(false);
        setCopyStatus("");
        setPhase(next);
    }

    async function dismiss() {
        if (locked || !phase) return;
        apiClientNavigationLocked = false;
        setToken(null);
        setPhase(null);
        if (phase === "token") {
            onBusy(true);
            try { await load(); } finally { onBusy(false); }
        }
    }

    async function change(event) {
        event.preventDefault();
        if (busy || loading) return;
        const revoking = phase === "revoke";
        if (!revoking) apiClientNavigationLocked = true;
        setBusy(true);
        onBusy(true);
        setFieldError("");
        let unsaved = false;
        try {
            let status = 0, reply, timedOut = false;
            try {
                const response = await fetch(revoking ? `${PATH}/revoke` : PATH, {
                    method: "POST", cache: "no-store", redirect: "error",
                    signal: AbortSignal.timeout(TIMEOUT_MS),
                    headers: {"Content-Type": "application/json", "X-HA-Spark-Request": "api_clients"},
                    body: JSON.stringify({name}),
                });
                status = response.status;
                reply = await response.json();
            } catch (error) {
                timedOut = error?.name === "TimeoutError";
            }
            const outcome = clientReply(revoking, name, status, reply, timedOut);
            if (!revoking && outcome.kind !== "success") apiClientNavigationLocked = false;
            if (outcome.kind === "field") {
                setFieldError(outcome.text);
            } else if (!revoking && outcome.kind === "success") {
                // The token shows once: keep the section list and Back locked until it is
                // acknowledged (#1086), so leaving can neither drop nor resend it.
                unsaved = true;
                setToken(reply.token);
                setPhase("token");
            } else {
                setResult(outcome);
                setPhase(null);
                await load();
            }
        } finally {
            setBusy(false);
            onBusy(unsaved);
        }
    }

    async function copy() {
        try {
            await navigator.clipboard.writeText(token);
            setCopyStatus("Copied.");
        } catch {
            setCopyStatus("Copy failed. Select the token and copy it.");
        }
    }

    const heading = phase === "token" ? "Save this token now"
        : phase === "revoke" ? `Revoke ${name}?` : "New API client";
    return html`<section class="mode-card api-clients">
        ${data?.clients.length ? html`<ul class="api-client-list">
            ${data.clients.map(client => {
                const row = clientRowText(client, dates);
                return html`<li key=${client.name}>
                    <div><strong>${client.name}</strong><small>${row.created}<br/>${row.lastUsed}</small></div>
                    ${row.revoked ? html`<small>${row.revoked}</small>` : html`<button type="button"
                        disabled=${busy || loading} onClick=${() => begin("revoke", client.name)}>Revoke</button>`}
                </li>`;
            })}
        </ul>` : data && !loading ? html`<p>No clients.</p>` : null}
        ${loading ? html`<p role="status">Loading clients…</p>` : null}
        ${!data && !loading ? html`<p role="alert">API clients are unavailable.</p>` : null}
        ${result ? html`<p role=${result.kind === "success" ? "status" : "alert"}>${result.text}</p>` : null}
        <p class="mode-note">Clients can read ha-spark. They can't change anything.</p>
        ${data && (data.agent_surface !== "on" || !data.agent_expose_port) ? html`<p class="mode-note">
            A token won't work until the published API is on. Run <code>ha-spark config set agent_surface=on agent_expose_port=true</code>,
            map port 8098 in the add-on's Network settings, and restart the add-on.</p>` : null}
        <button type="button" class="settings-primary api-client-new" disabled=${!data || busy || loading}
            onClick=${() => begin("new")}>New client</button>
        ${open ? html`<dialog class="mode-dialog api-client-dialog" ref=${dialog}
            aria-labelledby="api-client-title"
            onCancel=${event => { event.preventDefault(); void dismiss(); }}
            onClose=${event => {
                const modal = event.currentTarget;
                if (!modal.isConnected || modal.open) return;
                // Some browsers still close on repeated Escape despite onCancel.
                if (locked) modal.showModal();
                else void dismiss();
            }}>
            <h2 id="api-client-title" tabIndex="-1" ref=${title}>${heading}</h2>
            ${phase === "token" ? html`
                <p>For <strong>${name}</strong>. It is shown once. If you lose it, revoke the client and make another.</p>
                <code class="api-client-token">${token}</code>
                <button type="button" class="settings-primary" onClick=${copy}>Copy token</button>
                ${copyStatus ? html`<p role="status">${copyStatus}</p>` : null}
                <label><input type="checkbox" checked=${saved} onChange=${event => {
                    const checked = event.currentTarget.checked;
                    apiClientNavigationLocked = !checked;
                    onBusy(!checked);
                    setSaved(checked);
                }}/>
                    I have saved the token</label>
                <button type="button" disabled=${locked} onClick=${dismiss}>Close</button>` : html`
                <form onSubmit=${change}>
                    ${phase === "revoke" ? html`<p>Programs using its token stop working at once. This can't be undone.</p>` : html`
                        <label for="api-client-name">Name</label>
                        <input id="api-client-name" class="api-client-name" type="text" required autoFocus
                            autoComplete="off" spellcheck="false" pattern=${NAME_PATTERN} maxLength="32"
                            aria-describedby=${fieldError ? "api-client-hint api-client-error" : "api-client-hint"}
                            aria-invalid=${fieldError ? "true" : null} disabled=${busy} value=${name}
                            onInput=${event => { setName(event.currentTarget.value); setFieldError(""); }}/>
                        <small id="api-client-hint">Small letters, numbers, - and _. Up to 32.</small>
                        ${fieldError ? html`<p id="api-client-error" role="alert">${fieldError}</p>` : null}`}
                    <div class="api-client-actions">
                        <button class="settings-primary" type="submit" disabled=${busy}>
                            ${phase === "revoke" ? "Confirm revoke" : "Create and show token"}</button>
                        <button type="button" disabled=${busy} autoFocus=${phase === "revoke"} onClick=${dismiss}>Cancel</button>
                    </div>
                    ${busy ? html`<p role="status">${phase === "revoke" ? "Revoking…" : "Creating…"}</p>` : null}
                </form>`}
        </dialog>` : null}
    </section>`;
}
