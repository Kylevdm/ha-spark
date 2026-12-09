import {html, useState, Sheet} from "./ui.js";
import {CLIENTS, TOKEN} from "./fixtures.js";
const Copy = () => { const [c, set] = useState(false); return html`<button type="button" class="p-primary" onClick=${() => set(true)}>${c ? "Copied" : "Copy token"}</button>`; };
const FAILED = "Octopus did not answer. Stored readings are unchanged.";

function A({state}) {
  const [tok, setTok] = useState(state === "token");
  const [gone, setGone] = useState(null);
  const run = state === "running", bad = state === "failed";
  const list = tok ? [...CLIENTS, {name: "study-assistant", created: "09-12-2026", used: "never"}] : CLIENTS;
  return html`<section class="p-page"><h1>Settings</h1><div class="p-cols"><section class="mode-card"><h2>API clients</h2><p class="p-muted">Other programs that may read ha-spark. They can't change anything.</p>
    ${tok ? html`<div class="p-token" role="status"><strong>Token for study-assistant</strong><p>Copy it now. You can't see it again.</p><code>${TOKEN}</code><div class="p-actions"><${Copy}/><button type="button" onClick=${() => setTok(false)}>Done, hide it</button></div></div>` : null}
    <ul class="p-rows">${list.map(c => html`<li key=${c.name}><div><strong>${c.name}</strong><br/><span class="p-muted">Added ${c.created}<br/>Last used ${c.used}</span></div>
      ${gone === c.name ? html`<span><button type="button" class="p-danger">Yes, revoke</button><button type="button" onClick=${() => setGone(null)}>Keep</button></span>` : html`<button type="button" onClick=${() => setGone(c.name)}>Revoke</button>`}</li>`)}</ul>
    ${tok ? null : html`<form class="p-form" onSubmit=${e => { e.preventDefault(); setTok(true); }}><label>New client name<input placeholder="study-assistant" value=${bad ? "weekly-report" : ""}/></label>
      ${bad ? html`<p class="p-err" role="alert">That name is already used.</p>` : html`<small>Small letters, numbers, - and _. Up to 32.</small>`}<button class="p-primary">Create client</button></form>`}</section>
   <section class="mode-card"><h2>Meter history</h2><p class="p-big">14‑10‑2026 to 08‑12‑2026</p>
    ${run ? html`<progress aria-label="Pulling"></progress><p role="status">Pulling from Octopus. You can leave this page.</p>` : bad ? html`<p class="p-err" role="status"><strong>Last pull failed</strong> today at 22:38. ${FAILED}</p>` : html`<p>Last pull worked, today at 06:12.</p>`}
    <button type="button" class="p-primary" disabled=${run}>${run ? "Pulling…" : "Pull now"}</button>
    <p class="p-muted">ha-spark also pulls by itself when new readings are due.</p></section></div></section>`;
}
function B({state}) {
  const [dlg, setDlg] = useState(state === "token" ? "token" : null);
  const [ok, setOk] = useState(false);
  const [tab, setTab] = useState(state === "running" || state === "failed" ? "Data" : "API clients");
  const run = state === "running", bad = state === "failed";
  const job = (name, when, pill, cls, btn, off, note) => html`<article class="p-job"><div class="p-line"><h2>${name}</h2><span class=${`p-chip ${cls}`}>${pill}</span></div><p>${when}</p>${note ? html`<p class="p-muted">${note}</p>` : null}<button type="button" class="p-wide" disabled=${off}>${btn}</button></article>`;
  return html`<section class="p-page"><h1>Settings</h1><div class="p-seg p-tabs">${["API clients", "Data"].map(t => html`<button key=${t} type="button" aria-pressed=${t === tab} onClick=${() => setTab(t)}>${t}</button>`)}</div>
    ${tab === "Data" ? html`<section class="mode-card">
      ${job("Meter history", run ? "Started today at 22:40. You can leave this page." : bad ? `Today at 22:38: ${FAILED}` : "Last pull worked, today at 06:12.", run ? "Running" : bad ? "Failed" : "Up to date", run ? "is-run" : bad ? "is-bad" : "is-good", run ? "Pulling…" : "Pull now", run, "Stored: 14‑10‑2026 to 08‑12‑2026")}
      ${job("Statistics repair", "Checked 56 days, fixed 3 slots, 01‑12‑2026 at 09:15.", "Done", "is-good", "Repair data", false, "Re-checks stored energy history. Never touches devices.")}</section>`
    : html`<section class="mode-card"><table class="p-table"><thead><tr><th scope="col">Client</th><th scope="col">Last used</th><th></th></tr></thead><tbody>${CLIENTS.map(c => html`<tr key=${c.name}><th scope="row">${c.name}</th><td>${c.used}</td><td><button type="button">Revoke</button></td></tr>`)}</tbody></table>
      <p class="p-muted">Clients can read ha-spark. They can't change anything.</p><button type="button" class="p-primary p-wide" onClick=${() => setDlg("new")}>New client</button></section>`}
    ${dlg === "new" ? html`<${Sheet} title="New API client" close=${() => setDlg(null)}><form class="p-form" onSubmit=${e => { e.preventDefault(); setDlg("token"); }}><label>Name<input placeholder="study-assistant"/></label><button class="p-primary p-wide">Create and show token</button></form><//>`
    : dlg ? html`<${Sheet} title="Save this token now" close=${() => {}}><p>For <strong>study-assistant</strong>. It is shown once. If you lose it, revoke the client and make another.</p><code class="p-code">${TOKEN}</code><${Copy}/>
      <label class="p-check"><input type="checkbox" checked=${ok} onChange=${() => setOk(!ok)}/> I have saved the token</label><button type="button" class="p-wide" disabled=${!ok} onClick=${() => setDlg(null)}>Close</button><//>` : null}</section>`;
}
export const access = {variants: {A: [A, "Everything on the page"], B: [B, "Tabs, with the token in a pop-up"]},
  states: {normal: "Normal", token: "Token just shown", running: "Pull running", failed: "Pull failed"}};
