import {html, useState, d, Sheet, Field, FactForm, Outcome, Restart} from "./ui.js";
import {SECTIONS, FACTS, NEWFACT, MINE} from "./fixtures.js";
const factsFor = s => s === "facts" ? [...FACTS, NEWFACT] : FACTS;
const planning = SECTIONS[0];
const Pending = () => html`<p class="p-warnline">Saved as 25 %. Still running on 20 %.</p>`;

function useDraft(state) {
  const [draft, setDraft] = useState(state === "conflict" ? {min_soc: MINE.mine} : {});
  return [draft, (f, v) => { const n = {...draft}; if (v === f.value) delete n[f.key]; else n[f.key] = v; setDraft(n); }];
}
function useList(state) {
  const [list, setList] = useState(factsFor(state));
  return [list, id => setList(list.filter(x => x.id !== id)), fresh => fresh && setList([...FACTS, NEWFACT])];
}

/* A: one page of fold-out sections */
function A({state}) {
  const [draft, edit] = useDraft(state);
  const [list, undo, added] = useList(state);
  const [adding, setAdding] = useState(state === "add");
  const [pick, setPick] = useState(null);
  return html`<section class="p-page"><h1>Settings</h1>${state === "restart" ? html`<${Restart}/>` : null}
    <section class="mode-card"><div class="p-line"><h2>Household facts</h2>${adding ? null : html`<button type="button" onClick=${() => setAdding(true)}>Add a fact</button>`}</div>
      ${state === "facts" ? html`<${Outcome}/>` : null}
      ${adding ? html`<${FactForm} done=${ok => { setAdding(false); added(ok); }}/>` : null}
      <ul class="p-rows">${list.map(f => html`<li key=${f.id} class=${f.fresh ? "is-fresh" : null}><div><strong>${f.title}</strong> <span class="p-muted">${f.when}</span><br/>
        ${d(f.from)} to ${d(f.to)}<br/><span class="p-muted">${f.effect}</span></div><button type="button" onClick=${() => undo(f.id)}>Undo</button></li>`)}</ul></section>
    ${SECTIONS.map(s => html`<details key=${s.id} class="mode-card p-fold" open=${(s === planning && (state === "conflict" || state === "restart"))}>
      <summary><span><strong>${s.title}</strong><small>${s.gist}</small></span></summary>
      ${s === planning && state === "conflict" ? html`<div class="header-notice" role="alert"><p><strong>Not saved.</strong> These settings were changed somewhere else. Your edit is kept below. Choose a value, then save.</p></div>` : null}
      ${s.fields.map(f => { const clash = state === "conflict" && f.key === MINE.key;
        return html`<${Field} key=${f.key} f=${f} value=${draft[f.key] ?? (state === "restart" && f.key === "min_soc" ? "25" : f.value)} set=${v => edit(f, v)} extra=${clash ? html`<div class="p-clash">
          <span>Now saved: <strong>30 %</strong>. Yours: <strong>25 %</strong>.</span><div class="p-seg"><button type="button" aria-pressed=${pick === "m"} onClick=${() => { setPick("m"); edit(f, "25"); }}>Keep mine</button>
          <button type="button" aria-pressed=${pick === "t"} onClick=${() => { setPick("t"); edit(f, "30"); }}>Use 30 %</button></div></div>`
          : state === "restart" && f.key === "min_soc" ? html`<${Pending}/>` : null}/>`; })}
      <div class="p-actions"><button type="button" class="p-primary" disabled=${s !== planning || !Object.keys(draft).length || (state === "conflict" && !pick)}>Save ${s.title.toLowerCase()}</button></div>
    </details>`)}
    <p class="p-muted">Inverter, battery and car settings are in the ha-spark integration in Home Assistant.</p></section>`;
}

/* B: menu, then one full page per section */
function B({state}) {
  const [page, setPage] = useState({normal: null, add: "facts", facts: "facts", conflict: "planning", restart: "data"}[state]);
  const [draft, edit] = useDraft(state);
  const [list, undo, added] = useList(state);
  const [adding, setAdding] = useState(state === "add");
  const s = SECTIONS.find(x => x.id === page);
  const n = Object.keys(draft).length;
  const detail = page === "facts" ? html`<h2>Household facts</h2>
      ${state === "facts" ? html`<${Outcome}/>` : null}
      ${adding ? html`<section class="mode-card"><h3>New fact</h3><${FactForm} done=${ok => { setAdding(false); added(ok); }}/></section>` : html`<p>Tell the plan when your use will be different.</p>`}
      ${list.map(f => html`<article key=${f.id} class="mode-card p-fact"><div class="p-line"><h3>${f.title}</h3><span class="p-chip">${f.fresh ? "Just added" : f.when}</span></div>
        <p>${d(f.from)} to ${d(f.to)}</p><p class="p-muted">${f.effect}${f.note ? `. ${f.note}` : ""}</p><button type="button" onClick=${() => undo(f.id)}>Undo this fact</button></article>`)}
      ${adding ? null : html`<button type="button" class="p-primary p-wide" onClick=${() => setAdding(true)}>Add a fact</button>`}`
    : s ? html`<h2>${s.title}</h2>${state === "restart" ? html`<${Restart}/>` : null}
      ${state === "conflict" && s === planning ? html`<section class="mode-card p-review" role="alert"><h3>Review before saving</h3><p>Your save was stopped because settings changed somewhere else. Nothing of yours was saved.</p>
        <table><thead><tr><th scope="col">Lowest battery level</th><th scope="col"></th></tr></thead><tbody>
        <tr><td>When you opened this</td><td>20 %</td></tr><tr><td>Saved now</td><td><strong>30 %</strong></td></tr><tr><td>Your edit</td><td><strong>25 %</strong></td></tr></tbody></table>
        <button type="button" class="p-primary p-wide">Save my 25 %</button><button type="button" class="p-wide">Keep the saved 30 %</button></section>`
      : html`<div class="mode-card">${s.fields.map(f => html`<${Field} key=${f.key} f=${f} value=${draft[f.key] ?? f.value} set=${v => edit(f, v)}/>`)}</div>
        <div class="p-savebar"><span>${n ? `${n} unsaved change${n > 1 ? "s" : ""}` : state === "restart" ? "Saved, waiting for restart" : "No changes"}</span><button type="button" class="p-primary" disabled=${!n}>Save</button></div>`}` : null;
  return html`<section class="p-page"><h1>Settings</h1><div class=${page ? "p-split has-page" : "p-split"}>
    <div class="p-menu">
      <button type="button" aria-current=${page === "facts" ? "true" : null} onClick=${() => setPage("facts")}><span><strong>Household facts</strong><small>Low usage now, guests from 18‑12‑2026</small></span></button>
      <p class="p-cap">Settings</p>${SECTIONS.map(x => html`<button key=${x.id} type="button" aria-current=${page === x.id ? "true" : null} onClick=${() => setPage(x.id)}><span><strong>${x.title}</strong><small>${x.gist}</small></span></button>`)}
      <p class="p-cap">Inverter, battery and car settings are in the ha-spark integration.</p></div>
    <div class="p-detail">${page ? html`<button type="button" class="p-back" onClick=${() => setPage(null)}>‹ All settings</button>${detail}` : html`<p class="p-muted p-hint">Choose a section.</p>`}</div></div></section>`;
}

/* C: calendar plus a searchable list, one value changed at a time */
const DAYS = [...Array(28)].map((_, i) => new Date(Date.UTC(2026, 11, 7 + i)).toISOString().slice(0, 10));
function C({state}) {
  const [list, undo, added] = useList(state);
  const [q, setQ] = useState("");
  const [sheet, setSheet] = useState(state === "add" ? "add" : state === "conflict" ? planning.fields[0] : null);
  const [picked, setPicked] = useState(state === "facts" ? 7 : 4);
  const at = day => list.find(f => day >= f.from && day <= f.to);
  const sel = list.find(f => f.id === picked);
  const [val, setVal] = useState("25");
  const rows = SECTIONS.map(s => ({...s, fields: s.fields.filter(f => (f.label + s.title).toLowerCase().includes(q.toLowerCase()))})).filter(s => s.fields.length);
  return html`<section class="p-page"><h1>Settings</h1>${state === "restart" ? html`<${Restart}/>` : null}<div class="p-cols">
    <section class="mode-card"><div class="p-line"><h2>Household calendar</h2><button type="button" onClick=${() => setSheet("add")}>Add a fact</button></div>
      <div class="p-cal" role="group" aria-label="Next four weeks">${["M", "T", "W", "T", "F", "S", "S"].map((x, i) => html`<b key=${i}>${x}</b>`)}
      ${DAYS.map(x => { const f = at(x); return html`<button key=${x} type="button" disabled=${x < "2026-12-09"} class=${f ? `is-${f.kind}` : null} aria-label=${`${d(x)}${f ? `, ${f.title}` : ""}`}
        aria-pressed=${Boolean(f && f.id === picked)} onClick=${() => f ? setPicked(f.id) : setSheet("add")}>${+x.slice(8)}<small>${f?.from === x ? f.title.split(" ")[0] : x.slice(8) === "01" ? "Jan" : ""}</small></button>`; })}</div>
      ${state === "facts" ? html`<${Outcome}/>` : null}
      ${sel ? html`<div class="p-line p-sel"><div><strong>${sel.title}</strong>, ${d(sel.from)} to ${d(sel.to)}<br/><span class="p-muted">${sel.effect}</span></div><button type="button" onClick=${() => undo(sel.id)}>Undo</button></div>` : html`<p class="p-muted">Tap a coloured day for details.</p>`}</section>
    <section class="mode-card"><h2>Everything you can change</h2><input class="p-search" type="search" placeholder="Find a setting" aria-label="Find a setting" value=${q} onInput=${e => setQ(e.currentTarget.value)}/>
      ${rows.map(s => html`<div key=${s.id}><h3 class="p-cap">${s.title}</h3>${s.fields.map(f => html`<button type="button" key=${f.key} class="p-val" onClick=${() => { setVal(f.value ?? ""); setSheet(f); }}><span>${f.label}${state === "restart" && f.key === "min_soc" ? html`<small class="p-warn">Saved as 25 %, restart needed</small>` : null}</span>
        <span class="p-v">${f.secret ? (f.set ? "Set" : "Not set") : f.value ? `${f.value}${f.unit ? ` ${f.unit}` : ""}` : "Off"}</span></button>`)}</div>`)}</section></div>
    ${sheet === "add" ? html`<${Sheet} title="Add a household fact" close=${() => setSheet(null)}><${FactForm} done=${ok => { setSheet(null); added(ok); }}/><//>`
    : sheet ? html`<${Sheet} title=${sheet.label} close=${() => setSheet(null)}>
      ${state === "conflict" && sheet.key === MINE.key ? html`<p role="alert"><strong>Not saved.</strong> This was changed somewhere else after you opened it. Which one do you want?</p>
        <button type="button" class="p-choice"><b>25 %</b><span>Your edit. Saves over the other change.</span></button><button type="button" class="p-choice" onClick=${() => setSheet(null)}><b>30 %</b><span>Saved now. Discards your edit.</span></button>`
      : sheet.secret ? html`<${Field} f=${sheet}/><button type="button" onClick=${() => setSheet(null)}>Close</button>`
      : html`<${Field} f=${sheet} value=${val} set=${setVal}/><div class="p-actions"><button type="button" class="p-primary" disabled=${val === sheet.value}>Save</button><button type="button" onClick=${() => setSheet(null)}>Cancel</button></div>`}<//>` : null}</section>`;
}
export const settings = {variants: {A: [A, "Fold-out sections on one page"], B: [B, "Menu, then a page per section"], C: [C, "Calendar and one-value edits"]},
  states: {normal: "Normal", add: "Adding a fact", facts: "Fact added, with Undo", conflict: "Changed elsewhere (409)", restart: "Saved, restart needed"}};
