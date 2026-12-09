import {html, render} from "../../vendor/htm-3.1.1-preact-standalone.module.js";
import {settings} from "./settings.js";
import {manual} from "./manual.js";
import {access} from "./access.js";
const screens = {settings, manual, access};
const q = new URLSearchParams(location.search);
const name = Object.hasOwn(screens, q.get("screen")) ? q.get("screen") : "settings";
const S = screens[name];
const v = S.variants[q.get("variant")] ? q.get("variant") : "A";
const state = S.states[q.get("state")] ? q.get("state") : "normal";
const Screen = S.variants[v][0];
const here = name === "manual" ? "Mode" : "Settings";
const go = e => { const f = new FormData(e.currentTarget); location.search = new URLSearchParams(f); };
render(html`<div class="shell"><nav aria-label="Main navigation"><strong>ha-spark</strong>${["Home", "Plan", "Activity", "Mode", "Statistics", "Settings"].map(n =>
    html`<a key=${n} href="#" aria-current=${n === here ? "page" : null}>${n}</a>`)}</nav>
  <div class="workspace"><header><p class="header-bar">Operating mode: <strong>Optimise</strong>${name === "manual" && state === "active" ? " · Manual control until 07:00 tomorrow" : " · Fallback off"}</p></header>
  <main><${Screen} state=${state}/></main></div></div>
  ${q.has("shot") ? null : html`<form class="p-switch" onChange=${go}>${[["screen", Object.keys(screens), name], ["variant", Object.keys(S.variants), v], ["state", Object.keys(S.states), state]].map(([n, o, c]) =>
    html`<select key=${n} name=${n} aria-label=${n}>${o.map(x => html`<option value=${x} selected=${x === c}>${x}</option>`)}</select>`)}</form>`}`, document.getElementById("app"));
