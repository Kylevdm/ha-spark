import {html} from "./vendor/htm-3.1.1-preact-standalone.module.js";

// Icons drawn for this app, on a 24 x 24 grid.
const links = [
    ["home", "Home", ["M3 11.5 12 4l9 7.5", "M5.5 10.5V19h13v-8.5", "M9.5 19v-5h5v5"]],
    ["plan", "Plan", ["M4 6h16v14H4z", "M8 3v5M16 3v5M4 10.5h16", "m9 15 2 2 4-4"]],
    ["activity", "Activity", ["M3 12h4l2.5-6 4 12 2.5-6h5"]],
    ["mode", "Mode", ["M12 3 5 6v5c0 4.3 2.8 7.6 7 10 4.2-2.4 7-5.7 7-10V6z", "m9 12 2 2 4-4"]],
    ["statistics", "Statistics", ["M2 20h20M5 20v-9M12 20V4M19 20v-6"]],
    ["settings", "Settings", ["M4 7h9M17 7h3M4 17h3M11 17h9",
        "M13 7a2 2 0 1 0 4 0a2 2 0 1 0-4 0", "M7 17a2 2 0 1 0 4 0a2 2 0 1 0-4 0"]],
];

export const screens = links.map(([id]) => id);

function Icon({paths}) {
    return html`<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor"
        stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        ${paths.map(d => html`<path key=${d} d=${d}/>`)}
    </svg>`;
}

export function Navigation({screen}) {
    return html`<p class="rail-brand"><${Icon} paths=${["M13 2 5 13h6l-1 9 9-12h-6z"]}/>ha-spark</p>
        <nav aria-label="Main navigation">
            ${links.map(([id, name, paths]) => html`<a key=${id} href=${`#/${id}`}
                aria-current=${screen === id ? "page" : null}><${Icon} paths=${paths}/>${name}</a>`)}
        </nav>`;
}
