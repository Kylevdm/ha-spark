import {html, useEffect, useState} from "./vendor/htm-3.1.1-preact-standalone.module.js";
import {formatDate} from "./dates.js";
import {describeReply, OutcomeCard} from "./plan/controls.js";

const TITLES = {away: "Away", guests: "Guests", high_usage: "High usage", low_usage: "Low usage"};
const USAGE_DEFAULTS = {high_usage: "1.3", low_usage: "0.6"};

function factTitle(kind) {
    return Object.hasOwn(TITLES, kind) ? TITLES[kind] : "Household fact";
}

// A row the screen cannot place is a failed read, never an empty list.
export function validFact(fact) {
    return ["past", "current", "upcoming"].includes(fact?.when) &&
        Boolean(formatDate(fact.start_date)) && Boolean(formatDate(fact.end_date));
}

export function groupFacts(facts) {
    const current = facts.filter(fact => fact.when === "current");
    const upcoming = facts.filter(fact => fact.when === "upcoming");
    const past = facts.filter(fact => fact.when === "past");
    return {current, upcoming, past};
}

export function factsGist(data, format) {
    if (!data) return "Tell the plan when your use will be different.";
    const {current, upcoming} = groupFacts(data.facts);
    const now = current[0] ? `${factTitle(current[0].kind)} now` : "";
    const next = upcoming[0];
    if (!next) return now || "No current or upcoming facts.";
    const title = factTitle(next.kind);
    const date = formatDate(next.start_date, format, data.today);
    return `${now ? `${now}, ${title.toLowerCase()}` : title} from ${date}`;
}

export function factTiming(fact, today, addedId) {
    if (fact.id === addedId) return "Just added";
    if (fact.when === "current") return "Now";
    if (fact.when === "past") return "";
    // Date-only strings are UTC midnights: count calendar days, not 24-hour spans on the household clock.
    const days = (Date.parse(fact.start_date) - Date.parse(today)) / 86400000;
    return `In ${days} ${days === 1 ? "day" : "days"}`;
}

export function factEffect(factor) {
    if (!Number.isFinite(factor)) return "Effect unavailable";
    const percent = Math.round((factor - 1) * 100);
    if (percent === 0) return "Same as normal";
    return `${Math.abs(percent)} % ${percent < 0 ? "less" : "more"} than normal`;
}

export function useFacts() {
    const [data, setData] = useState(null);
    const [loading, setLoading] = useState(true);
    const [failed, setFailed] = useState(false);
    const [busy, setBusy] = useState(false);
    const [blocked, setBlocked] = useState(false);
    const [result, setResult] = useState(null);
    const [error, setError] = useState("");
    const [addedId, setAddedId] = useState(null);

    async function load(signal) {
        setLoading(true);
        setFailed(false);
        try {
            const response = await fetch("api/facts", {cache: "no-store", signal});
            if (!response.ok) throw new Error();
            const reply = await response.json();
            if (!Array.isArray(reply?.facts) || !formatDate(reply.today) ||
                !reply.facts.every(validFact)) throw new Error();
            if (!signal?.aborted) setData(reply);
        } catch {
            if (!signal?.aborted) {
                setData(null);
                setFailed(true);
            }
        } finally {
            if (!signal?.aborted) setLoading(false);
        }
    }

    useEffect(() => {
        const controller = new AbortController();
        void load(controller.signal);
        return () => controller.abort();
    }, []);

    async function change(body, removing = false) {
        if (busy || loading || blocked) return false;
        setBusy(true);
        setError("");
        setResult(null);
        try {
            const response = await fetch(removing ? "api/facts/remove" : "api/facts", {
                method: "POST", cache: "no-store", redirect: "error",
                headers: {"Content-Type": "application/json", "X-HA-Spark-Request": "facts"},
                body: JSON.stringify(body),
            });
            const reply = await response.json();
            if (response.status === 400) {
                setError(removing ? "Invalid fact id. Nothing was removed."
                    : "Fact not added. Check the dates, factor and note, then try again.");
            } else if (response.status === 404 && reply?.error === "no such fact") {
                setError("That fact is already gone. Reload the page to see the current list.");
            } else if (response.status === 503 && reply?.error === "facts unavailable") {
                setError("Facts are unavailable. The change could not be saved.");
            } else if ([403, 415].includes(response.status) ||
                (response.status === 503 && reply?.error === "configuration_repair")) {
                setError("Fact change refused. Nothing was saved.");
            } else {
                const id = removing ? reply?.removed : reply?.id;
                if (response.status !== 200 || !Number.isSafeInteger(id) || id < 1 ||
                    (removing && id !== body.id) || typeof reply.replan !== "object" ||
                    reply.replan === null || Array.isArray(reply.replan)) throw new Error();
                setResult({text: removing ? "Fact removed." : "Fact added.",
                    outcome: describeReply(response.status, reply.replan)});
                if (!removing) setAddedId(id);
                await load();
                return true;
            }
        } catch {
            setError("Fact change outcome unknown. Reload the page before trying again.");
            setBlocked(true);
        } finally {
            setBusy(false);
        }
        return false;
    }

    return {data, loading, failed, busy, blocked, result, error, addedId, load, change};
}

function FactForm({data, disabled, add, cancel}) {
    const [kind, setKind] = useState("away");
    const [start, setStart] = useState(data.today);
    const [end, setEnd] = useState(data.today);
    const [factors, setFactors] = useState(USAGE_DEFAULTS);
    const [note, setNote] = useState("");
    const usage = Object.hasOwn(USAGE_DEFAULTS, kind);
    const factor = usage ? (factors[kind].trim() ? Number(factors[kind]) : NaN)
        : kind === "away" ? data.away_factor : data.guests_factor;

    async function submit(event) {
        event.preventDefault();
        if (disabled) return;
        const body = {kind, start_date: start, end_date: end, note};
        // Do not serialise NaN to null: null would select the server default.
        if (usage) body.factor = Number.isFinite(factor) ? factor : factors[kind];
        if (await add(body)) cancel();
    }

    return html`<section class="mode-card"><h3>New fact</h3>
        <form class="fact-form" onSubmit=${submit}>
            <div class="fact-pair" role="group" aria-label="What is happening">
                ${Object.entries(TITLES).map(([key, title]) => html`<button key=${key}
                    type="button" aria-pressed=${kind === key} disabled=${disabled}
                    onClick=${() => setKind(key)}>${title}</button>`)}
            </div>
            <div class="fact-pair">
                <label>First day<input type="date" value=${start} disabled=${disabled}
                    onInput=${event => setStart(event.currentTarget.value)}/></label>
                <label>Last day<input type="date" value=${end} disabled=${disabled}
                    onInput=${event => setEnd(event.currentTarget.value)}/></label>
            </div>
            <small>Both days count. Up to 90 days per fact, within 366 days of today.</small>
            ${usage ? html`<label>Use compared with normal
                <input inputmode="decimal" value=${factors[kind]} disabled=${disabled}
                    onInput=${event => setFactors({...factors, [kind]: event.currentTarget.value})}/>
                <small>${kind === "high_usage" ? "1 to 3" : "0.1 to 1"} × normal</small>
            </label>` : null}
            <label>Note (optional)<input value=${note} disabled=${disabled}
                onInput=${event => setNote(event.currentTarget.value)}/></label>
            <small>Up to 200 characters. API clients can read notes, and notes appear in the plan
                and the log.</small>
            <p class="fact-effect" role="status">Expected use: ${factEffect(factor)}.</p>
            <button class="settings-primary" type="submit" disabled=${disabled}>Add and replan</button>
            <button type="button" disabled=${disabled} onClick=${cancel}>Cancel</button>
        </form>
    </section>`;
}

function FactCard({fact, today, format, addedId, disabled, remove}) {
    const chip = factTiming(fact, today, addedId);
    const start = formatDate(fact.start_date, format, today);
    const end = formatDate(fact.end_date, format, today);
    const safeId = Number.isSafeInteger(fact.id) && fact.id > 0;
    return html`<article class="mode-card fact-card">
        <div class="fact-title"><h3>${factTitle(fact.kind)}</h3>
            ${chip ? html`<span class="fact-chip">${chip}</span>` : null}</div>
        <p>${start === end ? start : `${start} to ${end}`}</p>
        <p class="mode-note">${factEffect(fact.factor)}${fact.note ? `. ${fact.note}` : ""}</p>
        <button type="button" disabled=${disabled || !safeId}
            onClick=${() => remove({id: fact.id}, true)}>${fact.when === "past" ? "Remove" : "Undo this fact"}</button>
        ${!safeId ? html`<small>Use the owner CLI to remove this fact.</small>` : null}
    </article>`;
}

export function FactsPage({facts, format}) {
    const [adding, setAdding] = useState(false);
    const {data, loading, failed, busy, blocked, result, error, addedId, load, change} = facts;
    const disabled = busy || loading || blocked;
    const {current, upcoming, past} = groupFacts(data?.facts ?? []);
    const card = fact => html`<${FactCard} key=${fact.id} fact=${fact} today=${data.today}
        format=${format} addedId=${addedId} disabled=${disabled} remove=${change}/>`;
    return html`
        <p>Tell the plan when your use will be different.</p>
        ${error ? html`<p role="alert">${error}</p>` : null}
        ${result ? html`<p role="status"><strong>${result.text}</strong></p>
            <h3>Replan outcome</h3><${OutcomeCard} outcome=${result.outcome}/>` : null}
        ${busy ? html`<p role="status">Changing household facts…</p>` : null}
        ${loading && !busy ? html`<p role="status">Loading household facts…</p>` : null}
        ${failed ? html`<p role="alert">Could not load household facts.</p>
            <button type="button" disabled=${disabled} onClick=${() => load()}>Reload facts</button>` : null}
        ${data && adding ? html`<${FactForm} data=${data} disabled=${disabled} add=${change}
            cancel=${() => setAdding(false)}/>` : null}
        ${data && !current.length && !upcoming.length ? html`<p>No current or upcoming facts.</p>` : null}
        ${current.map(card)}${upcoming.map(card)}
        ${data && !adding ? html`<button class="settings-primary" type="button" disabled=${disabled}
            onClick=${() => setAdding(true)}>Add a fact</button>` : null}
        ${past.length ? html`<h3>Past facts</h3>${past.map(card)}` : null}`;
}
