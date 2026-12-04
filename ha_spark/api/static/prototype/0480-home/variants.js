import {html} from "../../vendor/htm-3.1.1-preact-standalone.module.js";
import {
    actionWord, ageWords, axleLine, axleShort, count, coverageShort, coverageText,
    freeLine, linkInfo, longDate, money, nextText, nowText, percent, readOnlyText,
    savingsRanges, socInfo,
} from "./format.js";

function ActionChip({plan}) {
    const word = actionWord(plan);
    if (word == null) return null;
    const tone = plan?.status?.action ?? "idle";
    return html`<span class=${`home-action home-action-${tone}`}>${word}</span>`;
}

export function UpdateRow({age, refresh, compact = false}) {
    return html`<div class=${compact ? "proto-update proto-update-compact" : "proto-update"}>
        <p role="status">Updated ${age <= 0 ? "just now" : `${ageWords(age)} ago`}
            · refreshes every 60 s</p>
        <button type="button" onClick=${refresh}>Refresh</button>
    </div>`;
}

function ledgerNote(savings) {
    return `“Since the ledger began” starts on ${longDate(savings.ledger.started_at)}, `
        + "when the energy ledger began — not install day.";
}

// A: one dominant Now sentence, a vitals strip, then three equal savings figures.
export function VariantA({fixture, age, refresh}) {
    const {health, status, savings, now} = fixture;
    const plan = status.plan;
    const soc = socInfo(status.measurement);
    const link = linkInfo(health.integration_link);
    const devices = readOnlyText(health.integration_link);
    const next = nextText(plan, now);
    const ranges = savingsRanges(savings);
    return html`<section class="home home-a" aria-label="Home">
        <h1>Home</h1>
        <section class="a-hero" aria-label="Now and next">
            <p class="a-eyebrow">Now</p>
            <p class="a-now">${nowText(plan)}</p>
            <p class="a-next">
                <span class="a-next-label">Next${next.when == null ? "" : ` · ${next.when}`}</span>
                ${next.text}
            </p>
        </section>
        <div class="a-vitals">
            <section class="a-vital" aria-label="Battery">
                <h2>Battery</h2>
                <p class=${soc.trusted ? "a-vital-value" : "a-vital-value a-warn"}>
                    ${soc.heading}</p>
                <p class="a-vital-meta">${soc.detail}</p>
            </section>
            <section class="a-vital" aria-label="Integration link">
                <h2>Integration link</h2>
                <p class="a-vital-value">${link.word}</p>
                <p class="a-vital-meta">${link.detail}</p>
                ${link.nativeSoc == null ? null
                    : html`<p class="a-vital-meta">${link.nativeSoc}</p>`}
                <p class="a-vital-meta">${link.owner}</p>
            </section>
            <section class="a-vital" aria-label="Read-only devices">
                <h2>Read-only devices</h2>
                <p class="a-vital-meta">${devices}</p>
            </section>
        </div>
        <section class="a-savings" aria-labelledby="a-savings-title">
            <div class="a-section-head">
                <h2 id="a-savings-title">Battery savings</h2>
                <p class="a-section-note">Credit the battery and ha-spark together.</p>
            </div>
            <div class="a-amounts">
                ${ranges.map(range => html`<article class="a-amount" key=${range.key}>
                    <h3>${range.label}</h3>
                    <p class="a-money">${money(range.battery_savings_gbp)}</p>
                    <p class="a-coverage">${coverageText(range)}</p>
                    <p class="a-including">${axleLine(range)}</p>
                    <p class="a-free">${freeLine(range)}</p>
                </article>`)}
            </div>
            <p class="a-ledger">${ledgerNote(savings)}</p>
            <${UpdateRow} age=${age} refresh=${refresh}/>
        </section>
    </section>`;
}

// B: no hero. A dense sheet of rows and a column table, read like a report.
export function VariantB({fixture, age, refresh}) {
    const {health, status, savings, now} = fixture;
    const plan = status.plan;
    const soc = socInfo(status.measurement);
    const link = linkInfo(health.integration_link);
    const devices = readOnlyText(health.integration_link);
    const next = nextText(plan, now);
    const ranges = savingsRanges(savings);
    return html`<section class="home home-b" aria-label="Home">
        <h1>Home</h1>
        <div class="b-sheet">
            <section class="b-now" aria-label="Now and next">
                <div class="b-now-row">
                    <p class="b-key">Now</p>
                    <p class="b-now-text">${nowText(plan)}</p>
                    <${ActionChip} plan=${plan}/>
                </div>
                <div class="b-now-row">
                    <p class="b-key">Next</p>
                    <p class="b-next-time">${next.when ?? "—"}</p>
                    <p class="b-next-text">${next.text}</p>
                </div>
            </section>
            <section class="b-block" aria-labelledby="b-site-title">
                <h2 id="b-site-title">This site</h2>
                <dl class="b-list">
                    <div>
                        <dt>Battery</dt>
                        <dd><strong>${soc.heading}</strong> — ${soc.detail}</dd>
                    </div>
                    <div>
                        <dt>Integration link</dt>
                        <dd><strong>${link.word}</strong> — ${link.detail}
                            ${link.nativeSoc == null ? null : html`<br/>${link.nativeSoc}`}
                            <br/><span class="b-muted">${link.owner}</span></dd>
                    </div>
                    <div>
                        <dt>Read-only devices</dt>
                        <dd>${devices}</dd>
                    </div>
                </dl>
            </section>
            <section class="b-block" aria-labelledby="b-savings-title">
                <h2 id="b-savings-title">Battery savings</h2>
                <p class="b-muted b-savings-note">Credit the battery and ha-spark together.</p>
                <table class="b-table">
                    <thead>
                        <tr>
                            <th scope="col">Period</th>
                            <th scope="col">Battery savings</th>
                            <th scope="col">Coverage</th>
                            <th scope="col">Including</th>
                        </tr>
                    </thead>
                    ${ranges.map(range => html`<tbody key=${range.key}>
                        <tr>
                            <th scope="row">${range.label}</th>
                            <td data-label="Battery savings" class="b-money">
                                ${money(range.battery_savings_gbp)}</td>
                            <td data-label="Coverage">${coverageShort(range)}</td>
                            <td data-label="Including">${axleShort(range)}</td>
                        </tr>
                        <tr class="b-free-row">
                            <td></td>
                            <td colspan="3">${freeLine(range)}</td>
                        </tr>
                    </tbody>`)}
                </table>
                <p class="b-ledger">${ledgerNote(savings)}</p>
            </section>
            <div class="b-footer">
                <${UpdateRow} age=${age} refresh=${refresh}/>
            </div>
        </div>
    </section>`;
}

// C: a vertical timeline of events, then coverage-bar savings cards. Two columns
// on a wide screen, one rail on a phone.
export function VariantC({fixture, age, refresh}) {
    const {health, status, savings, now} = fixture;
    const plan = status.plan;
    const soc = socInfo(status.measurement);
    const link = linkInfo(health.integration_link);
    const devices = readOnlyText(health.integration_link);
    const next = nextText(plan, now);
    const ranges = savingsRanges(savings);
    return html`<section class="home home-c" aria-label="Home">
        <div class="c-head">
            <h1>Home</h1>
            <${UpdateRow} age=${age} refresh=${refresh} compact=${true}/>
        </div>
        <ol class="c-rail" aria-label="Now, next and the site">
            <li class="c-node c-now">
                <span class="c-marker" aria-hidden="true"></span>
                <article class="c-card">
                    <div class="c-kicker-row">
                        <p class="c-kicker">Now</p>
                        <${ActionChip} plan=${plan}/>
                    </div>
                    <p class="c-sentence">${nowText(plan)}</p>
                </article>
            </li>
            <li class="c-node">
                <span class="c-marker" aria-hidden="true"></span>
                <article class="c-card">
                    <p class="c-kicker">Next${next.when == null ? "" : ` · ${next.when}`}</p>
                    <p class="c-sentence c-sentence-next">${next.text}</p>
                </article>
            </li>
            <li class="c-node">
                <span class=${soc.trusted ? "c-marker" : "c-marker c-marker-warn"}
                    aria-hidden="true"></span>
                <article class="c-card">
                    <p class="c-kicker">Battery</p>
                    <p class="c-fact"><strong>${soc.heading}</strong> ${soc.detail}</p>
                </article>
            </li>
            <li class="c-node">
                <span class="c-marker" aria-hidden="true"></span>
                <article class="c-card">
                    <p class="c-kicker">Integration link</p>
                    <p class="c-fact"><strong>${link.word}</strong> ${link.detail}</p>
                    ${link.nativeSoc == null ? null
                        : html`<p class="c-muted">${link.nativeSoc}</p>`}
                    <p class="c-muted">${link.owner}</p>
                </article>
            </li>
            <li class="c-node">
                <span class="c-marker c-marker-muted" aria-hidden="true"></span>
                <article class="c-card">
                    <p class="c-kicker">Read-only devices</p>
                    <p class="c-fact">${devices}</p>
                </article>
            </li>
        </ol>
        <section class="c-savings" aria-labelledby="c-savings-title">
            <h2 id="c-savings-title">Battery savings</h2>
            <p class="c-savings-note">Credit the battery and ha-spark together.</p>
            <div class="c-cards">
                ${ranges.map(range => html`<article class="c-savings-card" key=${range.key}>
                    <h3>${range.label}</h3>
                    <p class="c-amount">${money(range.battery_savings_gbp)}</p>
                    <div class="c-coverage">
                        <progress max="100" value=${Math.round(range.cost_coverage * 1000) / 10}
                            aria-label=${`Coverage ${percent(range.cost_coverage)}`}></progress>
                        <span>${percent(range.cost_coverage)} covered</span>
                    </div>
                    <p class="c-muted">${count(range.priced_slots)} of
                        ${count(range.total_slots)} half-hours priced</p>
                    <p class="c-including">${axleLine(range)}</p>
                    <p class="c-free">${freeLine(range)}</p>
                </article>`)}
            </div>
            <p class="c-muted c-ledger">${ledgerNote(savings)}</p>
        </section>
    </section>`;
}
