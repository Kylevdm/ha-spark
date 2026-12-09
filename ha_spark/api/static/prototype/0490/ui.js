import {html, useEffect, useRef, useState} from "../../vendor/htm-3.1.1-preact-standalone.module.js";
import {formatDate} from "../../dates.js";
export {html, useState};
export const d = iso => formatDate(iso, "dmy_dash").replaceAll("-", "\u2011");
export function Sheet({title, children, close, center}) {
  const ref = useRef(null);
  useEffect(() => { ref.current.showModal(); }, []);
  return html`<dialog ref=${ref} class=${center ? "mode-dialog" : "mode-dialog p-sheet"} onCancel=${e => { e.preventDefault(); close(); }}>
    <h2>${title}</h2>${children}</dialog>`;
}
export function Input({f, value, set}) {
  if (f.options) return html`<select value=${value} onChange=${e => set(e.currentTarget.value)}>${f.options.map(o => html`<option key=${o} value=${o}>${o}</option>`)}</select>`;
  return html`<span class="p-unit"><input type=${f.type ?? "text"} inputmode=${/%|kWh|×/.test(f.unit) ? "decimal" : null}
    value=${value} onInput=${e => set(e.currentTarget.value)}/>${f.unit ? html`<span>${f.unit}</span>` : null}</span>`;
}
export function Secret({f}) {
  const [edit, setEdit] = useState(false);
  return html`<div class="p-field"><strong>${f.label}</strong>
    <div class="p-line"><span class=${f.set ? "p-chip is-good" : "p-chip"}>${f.set ? "Set" : "Not set"}</span>
      <span><button type="button" onClick=${() => setEdit(!edit)}>${f.set ? "Replace" : "Add"}</button>
      ${f.set ? html`<button type="button" class="p-danger">Clear…</button>` : null}</span></div>
    ${edit ? html`<input type="password" aria-label=${"New " + f.label} autocomplete="off" placeholder="Leave empty to keep the saved key"/>` : null}
    <small>${f.help}</small></div>`;
}
export function Field({f, value, set, extra}) {
  if (f.secret) return html`<${Secret} f=${f}/>`;
  return html`<div class="p-field"><label><strong>${f.label}</strong><${Input} f=${f} value=${value} set=${set}/></label>
    <small>${f.help}</small>${extra}</div>`;
}
export function FactForm({done, stacked}) {
  const [kind, setKind] = useState("Away");
  return html`<form class="p-form" onSubmit=${e => { e.preventDefault(); done(true); }}>
    <div class="p-seg" role="group" aria-label="What is happening">${["Away", "Guests", "High usage", "Low usage"].map(k => html`
      <button key=${k} type="button" aria-pressed=${k === kind} onClick=${() => setKind(k)}>${k}</button>`)}</div>
    <div class="p-two"><label>First day<input type="date" value="2026-12-27"/></label><label>Last day<input type="date" value="2026-12-31"/></label></div>
    ${kind.includes("usage") ? html`<label>Use compared with normal<span class="p-unit"><input inputmode="decimal" value=${kind[0] === "H" ? "1.5" : "0.7"}/><span>× normal</span></span></label>` : null}
    <label>Note (optional)<input maxlength="200" placeholder="Up to 200 characters"/></label>
    <p class="p-effect">${kind === "Away" ? "The plan will expect 60 % less use on these 5 days." : kind === "Guests" ? "The plan will expect 30 % more use on these 5 days." : "Both days count. At most 90 days."}</p>
    <div class="p-actions"><button class="p-primary">Add and replan</button><button type="button" onClick=${() => done(false)}>Cancel</button></div></form>`;
}
export const Outcome = () => html`<p class="p-ok" role="status"><strong>Fact added.</strong> New plan applied and read back.</p>`;
export const Restart = () => html`<div class="header-notice" role="status"><p><strong>Saved, restart needed</strong></p>
  <p>Saved changes are waiting. ha-spark runs on the old values until you restart the add-on in Home Assistant.</p></div>`;
