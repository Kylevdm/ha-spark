import {html, useState, Sheet} from "./ui.js";
import {PRESETS} from "./fixtures.js";
const NEWEND = {...PRESETS[1], until: "until tomorrow, 10‑12‑2026 at 06:30", end: "06:30 tomorrow"};
const Deck = ({manual, children, extra}) => html`<section class="mode-screen"><h1>Site operating mode</h1>
  <p class="mode-note">Home Assistant administrators only. Settings and agents cannot change authority.</p>
  <div class="mode-layout"><div class="mode-deck"><section class="mode-card mode-current"><h2>Operating mode: Optimise</h2>
    <p>${manual ? "Paused while you have manual control." : "No change in progress."}</p><p>Fallback off</p>${extra}</section>
    ${children}
    <section class="mode-card"><h2>Battery holds</h2><p>No active holds.</p></section></div>
  <section class="mode-card"><h2>Change operating mode</h2>${["Observe", "Protect", "Optimise"].map(m => html`<div class="mode-check" key=${m}><h3>${m}</h3>${manual && m === "Optimise" ? html`<p>Returns here when manual control ends.</p>` : html`<button type="button">${!manual ? `Request ${m}` : m === "Observe" ? "Stop and go to Observe" : `Return to ${m} instead`}</button>`}</div>`)}</section></div></section>`;
const Protect = () => html`<label class="p-check"><input type="checkbox" checked/> Keep the house battery from charging the car</label>`;
const Active = ({resume, big}) => html`<section class="mode-card p-active"><h2>You have manual control</h2>
  <p class="p-big">Until 07:00 tomorrow</p><p>Thursday 10‑12‑2026. Then ha-spark checks conditions and returns to <strong>Optimise</strong>.</p>
  <p>Car protection stays on.</p><button type="button" class=${big ? "p-primary p-wide" : "p-primary"} onClick=${resume}>Resume automatic control now</button></section>`;
const Changed = () => html`<div class="header-notice" role="alert"><p><strong>The end time changed. Manual control has not started.</strong></p>
  <p>You were shown <s>07:00 tomorrow</s>. It is now <strong>06:30 tomorrow, 10‑12‑2026</strong>.</p></div>`;

function A({state}) {
  const [on, setOn] = useState(state === "active");
  const [sel, setSel] = useState(1);
  const [ask, setAsk] = useState(state === "confirm" || state === "changed");
  const list = state === "changed" ? [PRESETS[0], NEWEND, PRESETS[2]] : PRESETS;
  const p = list[sel];
  return html`<${Deck} manual=${on}>${on ? html`<${Active} resume=${() => setOn(false)}/>` : html`<section class="mode-card"><h2>Temporary manual control</h2>
    <p>ha-spark stops charging and exporting to its plan. You set the inverter yourself.</p>
    <div class="p-radios" role="radiogroup" aria-label="How long">${list.map((x, i) => html`<label key=${x.id}><input type="radio" name="len" checked=${i === sel} onChange=${() => setSel(i)}/><span><strong>${x.label}</strong><br/>${x.end}${i === 1 ? `, ${x.day}` : ""}</span></label>`)}</div>
    <${Protect}/><button type="button" class="p-primary p-wide" onClick=${() => setAsk(true)}>Take manual control…</button></section>`}<//>
    ${ask ? html`<${Sheet} center title="Take manual control?" close=${() => setAsk(false)}>${state === "changed" ? html`<${Changed}/>` : null}
      <p>You control the site <strong>${p.until}</strong>.</p><p>After that ha-spark returns to Optimise.</p><p>Car protection stays on.</p>
      <div class="p-actions"><button type="button" class="p-primary" onClick=${() => { setAsk(false); setOn(true); }}>${state === "changed" ? "Confirm new time" : "Confirm"}</button><button type="button" autofocus onClick=${() => setAsk(false)}>Cancel</button></div><//>` : null}`;
}
function B({state}) {
  const [on, setOn] = useState(state === "active");
  const [sel, setSel] = useState(1);
  const [open, setOpen] = useState(state === "confirm" || state === "changed");
  const list = state === "changed" ? [PRESETS[0], NEWEND, PRESETS[2]] : PRESETS;
  const p = list[sel];
  return html`<${Deck} manual=${on} extra=${on ? null : html`<button type="button" class="p-wide" onClick=${() => setOpen(true)}>Take manual control…</button>`}>${on ? html`<section class="mode-card p-active"><h2>You have manual control</h2>
      <ol class="p-time"><li class="is-done"><b>22:40 today</b><span>You took control</span></li><li class="is-now"><b>Now</b><span>The inverter is yours. Car protection stays on.</span></li><li><b>07:00 tomorrow, 10‑12‑2026</b><span>Returns to Optimise</span></li></ol>
      <button type="button" class="p-primary p-wide" onClick=${() => setOn(false)}>Resume automatic control now</button></section>` : null}<//>
    ${open ? html`<${Sheet} title="Take manual control" close=${() => setOpen(false)}>${state === "changed" ? html`<${Changed}/>` : null}
      <div class="p-seg">${list.map((x, i) => html`<button key=${x.id} type="button" aria-pressed=${i === sel} onClick=${() => setSel(i)}>${x.label}</button>`)}</div>
      <ol class="p-time"><li class="is-now"><b>Now</b><span>The plan stops. You set the inverter yourself.</span></li><li><b class="p-big">${p.end}</b><span>${p.day}</span></li><li><b>Then</b><span>ha-spark checks conditions and returns to Optimise.</span></li></ol>
      <${Protect}/><button type="button" class="p-primary p-wide" onClick=${() => { setOpen(false); setOn(true); }}>${state === "changed" ? "Confirm new end: " : "Take control until "}${p.end.replace("When you press Resume", "I resume").replace("About", "about")}</button>
      <button type="button" class="p-wide" onClick=${() => setOpen(false)}>Cancel</button><//>` : null}`;
}
export const manual = {variants: {A: [A, "Choices on the Mode screen"], B: [B, "One button, then a timeline sheet"]},
  states: {normal: "Normal", confirm: "Before confirming", changed: "End time changed", active: "Manual control on"}};
