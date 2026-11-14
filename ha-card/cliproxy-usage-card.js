/* CLIProxy usage card for Home Assistant (read-only).
 *
 * Draws the account cards of the proxy's Usage routing page from the MQTT
 * sensors published by usage_controller/home_assistant.py: each account's
 * `sensor.cliproxy_<account>_status` carries every field as attributes.
 * Limits and order are edited on the Usage routing page; the header links there.
 * With your own order each card shows its place in the 5-hour and weekly lists,
 * otherwise its priority in the automatic order (none when it is the provider's only account).
 *
 *   type: custom:cliproxy-usage-card
 *   title: AI usage                      # optional
 *   providers: [claude, codex]           # optional; default all, in this order
 *   link: https://...                    # optional; default the status_url the controller publishes
 *   reset_watch: false                   # optional; hide the reset watch line (sensor.cliproxy_<provider>_reset_watch)
 */
const VERSION = "1.4.4";
const ORDER = ["claude", "codex"];
const PACE = {
  exhausted: ["Limit reached: no allowance left until this window resets", '<circle cx="12" cy="12" r="9"/><path d="M12 7v6m0 4h.01"/>'],
  ahead: ["Over pace", '<path d="m3 17 6-6 4 4 8-10M15 5h6v6"/>'],
  under: ["Under pace", '<path d="m3 7 6 6 4-4 8 10M15 19h6v-6"/>'],
  on: ["On pace", '<path d="M4.9 19a9 9 0 1 1 14.2 0M12 13l4-5"/><circle cx="12" cy="13" r="1"/>'],
  unknown: ["Pace unavailable", '<path d="M7 12h10"/>'],
};

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const num = (v) => (v === null || v === undefined || v === "" || Number.isNaN(Number(v)) ? null : Number(v));
const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);

function clock(iso, now, withDay = true) {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return "";
  const time = at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
  const sameDay = at.toDateString() === now.toDateString();
  return sameDay || !withDay ? time : `${at.toLocaleDateString([], { weekday: "short" })} ${time}`;
}

/* "18:21" today, "Sat 18:21" within six days, else "4 Sep"; the viewer's zone. */
function moment(iso, now) {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return "";
  if (Math.abs(now - at) >= 6 * 864e5) return `${at.getDate()} ${at.toLocaleDateString("en-US", { month: "short" })}`;
  return clock(iso, now);
}

/* The reset watch line, only for what is still to come: an announced reset, or every source down. */
function watchLine(w, now) {
  if (!w || !w.label) return "";
  const head = `${esc(w.label)}${w.at ? ` ${esc(moment(w.at, now))}` : ""}${w.text ? `: “${esc(w.text)}”` : ""}`;
  const detail = [w.effect ? `${esc(w.effect)}${w.expected ? `, expected by ${esc(moment(w.expected, now))} (<b>${esc(left(w.expected, now))}</b>)` : ""}.` : "",
    w.warning ? esc(w.warning) : ""].filter(Boolean).join(" ");
  const link = (url, body) => (/^https:\/\//.test(url || "") ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${body}</a>` : body);
  const dots = (w.sources || []).map((src) => `<span class="src ${esc(src.state)}" title="${esc(src.name)}: ${esc(src.state)}"><i></i>${esc(src.name)}</span>`).join("");
  return `<div class="watch ${esc(w.state)}"><svg class="bell" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12a9 9 0 1 0 3-6.7"/><path d="M3 4v5h5"/></svg><div class="wtext"><span class="wh">${link(w.url, head)}</span>${
    detail ? ` <span class="wd">${detail}</span>` : ""}</div>${dots ? `<div class="wsrc">${dots}</div>` : ""}</div>`;
}

/* Time left: "in 9 h 12 min", "in 12 min", "in 2 d 3 h". */
function left(iso, now) {
  let m = Math.floor((new Date(iso) - now) / 6e4);
  if (Number.isNaN(m)) return "";
  if (m <= 0) return "due now";
  const d = Math.floor(m / 1440), h = Math.floor(m / 60) % 24;
  m %= 60;
  return `in ${d ? `${d} d${h ? ` ${h} h` : ""}` : h ? `${h} h${m ? ` ${m} min` : ""}` : `${m} min`}`;
}

function until(iso, now) {
  const delta = (new Date(iso) - now) / 1000;
  if (Number.isNaN(delta)) return "";
  if (delta <= 0) return "passed";
  return delta >= 3600 ? `in ${(delta / 3600).toFixed(1)}h` : `in ${Math.round(delta / 60)}m`;
}

/* Stripes only between usage left (w) and even pace (t), as on the proxy page. */
function gap(w, even) {
  if (w === null || even === null) return "";
  const t = Math.round(Math.min(100, Math.max(0, even)));
  if (Math.abs(w - t) < 2) return "";
  const over = w < t;
  const from = over ? w : t;
  const title = over ? `Over pace: ${t - w} points more used than even pace. ${w}% left, even pace would leave ${t}%`
                     : `Under pace: ${w - t} points to spare. ${w}% left, even pace would leave ${t}%`;
  return `<div class="gap${over ? " over" : ""}" style="left:${from}%;width:${Math.abs(w - t)}%" title="${esc(title)}"></div>`;
}

function meter(label, left, reset, state, even, limit, now) {
  const w = left === null ? null : Math.round(Math.min(100, Math.max(0, left)));
  const pace = PACE[w === 0 ? "exhausted" : state] || PACE.unknown;
  const mark = limit === null ? "" : `<div class="mark" style="left:${limit}%" title="Stops below ${limit}% left"></div>`;
  const when = reset ? `resets ${esc(clock(reset, now))} · ${esc(until(reset, now))}` : "reset time unknown";
  return `<div class="meter"><div class="row"><span>${label}</span><span class="balance"><span class="val">${
    w === null ? "<small>No data</small>" : `${w}% <small>left</small>`}</span><span class="pace${
    w === 0 ? " exhausted" : ""}" title="${esc(pace[0])}"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">${pace[1]}</svg></span></span></div>
<div class="track"><div class="fills"><div class="bar" style="width:${w ?? 0}%"></div>${
    limit !== null && w ? `<div class="reserve" style="width:${Math.min(w, limit)}%" title="Reserve: switched off below ${limit}% left"></div>` : ""}${gap(w, even)}</div>${mark}</div>
<div class="when">${when}</div></div>`;
}

function account(a, now, alone = false) {
  const status = a.state;
  const foot = status === "paused" ? `<span>Paused at limit</span><span class="why">${esc(String(a.reason || "").replace(/^limit: /, ""))}</span>${a.back_at ? `<span class="why">back ${esc(clock(a.back_at, now))}</span>` : ""}`
    : status === "used_up" ? `<span>Used up</span>${a.back_at ? `<span class="why">back ${esc(clock(a.back_at, now))}</span>` : ""}`
    : status === "off" ? `<span>${a.access === "signed_out" ? "Signed out" : a.access === "access_ended" ? "No access" : "Disabled"}</span>`
    : status === "cooling" ? `<span>Cooling down</span><span class="why">${esc(a.reason)}</span>` : "";
  const routing = a.routing === true;
  return `<section class="acct${routing ? " pref" : ""}${status === "off" || status === "paused" ? " disabled" : ""}">
<div class="head"><div class="name"${routing ? ' title="Selected for new conversations"' : ""}>${esc(a.account)}</div><span class="rank">${
    a.five_place && a.week_place
      ? `<span title="Place in your 5-hour order">5h <b>${esc(a.five_place)}</b></span><span title="Place in your weekly order (breaks 5-hour ties)">Week <b>${esc(a.week_place)}</b></span>`
      : a.position && !alone ? `Priority <b>${esc(a.position)}</b>` : ""}</span></div>
${meter("5-hour window", num(a.five_left), a.five_reset, a.five_pace_state, num(a.five_even), num(a.five_limit), now)}
${meter("Weekly", num(a.week_left), a.week_reset, a.week_pace_state, num(a.week_even), num(a.week_limit), now)}
${foot ? `<div class="foot">${foot}</div>` : ""}</section>`;
}

const STYLE = `
:host{--ink:var(--primary-text-color);--muted:var(--secondary-text-color);--line:var(--divider-color,rgba(127,127,127,.2));
 --fill:var(--cp-blue);--critical:#d03b3b;display:block}
ha-card{padding:16px 16px 18px;font-size:14px;line-height:1.45}
.top{display:flex;align-items:baseline;gap:10px;margin-bottom:4px}
.top h1{font-size:20px;font-weight:500;margin:0;color:var(--ink)}
.top .sub{color:var(--muted);font-size:12.5px;flex:1}
.top a{color:var(--muted);display:inline-flex}
.top a:hover{color:var(--ink)}
.top svg{width:18px;height:18px}
.warn{border:1px solid var(--line);border-left:3px solid var(--critical);border-radius:8px;padding:6px 10px;margin:10px 0 0;font-size:13px}
.prov{margin-top:14px}
.prov[data-provider=claude]{--fill:#d97757}
.ph{display:flex;align-items:baseline;gap:8px;margin:0 0 8px;flex-wrap:wrap}
.ph b{font-size:15px;font-weight:600;color:var(--ink)}
.ph span{font-size:12.5px;color:var(--muted)}
.ph span.bad{color:var(--critical)}
.watch{display:flex;flex-wrap:wrap;align-items:center;gap:4px 12px;border:1px solid var(--line);border-radius:10px;background:var(--cp-card);padding:7px 10px;margin:0 0 10px;font-size:12.5px;color:var(--muted)}
.watch .bell{width:15px;height:15px;flex:none}
.watch.announced{border-color:var(--cp-blue);background:var(--cp-wash)}.watch.announced .bell{color:var(--cp-blue)}.watch.announced .wh{color:var(--ink);font-weight:600}
.watch.down{border-left:3px solid var(--critical)}
.watch .wtext{flex:1 1 240px;min-width:0}.watch .wh{color:var(--ink)}
.watch a{color:inherit;text-decoration:underline;text-decoration-color:var(--line);text-underline-offset:2px}
.wsrc{display:flex;gap:2px 10px;flex-wrap:wrap;font-size:11.5px}
.src i{display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:4px;background:#898781;vertical-align:1px}
.src.ok i{background:#0ca30c}.src.failing i{background:#fab219}.src.down i{background:var(--critical)}
.accts{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,260px),1fr));gap:10px}
.acct{border:1px solid var(--line);background:var(--cp-card);border-radius:12px;padding:12px 14px}
.acct.pref{border-color:var(--cp-blue);box-shadow:inset 0 0 0 1px var(--cp-blue);background:var(--cp-wash)}
.acct.disabled .meter{opacity:.6}
.head{display:flex;align-items:center;justify-content:space-between;gap:10px}
.name{font-weight:650;font-size:15px;color:var(--ink)}
.rank{color:var(--muted);font-size:12px;white-space:nowrap}
.rank b{font-size:13px;font-weight:650}
.rank span+span{margin-left:10px}
.meter{margin:12px 0 0}
.row{display:flex;justify-content:space-between;align-items:baseline;font-size:12.5px;color:var(--muted)}
.balance{display:inline-flex;align-items:center;gap:8px}
.val{font-size:20px;line-height:1.2;font-weight:650;letter-spacing:-.04em;color:var(--ink);font-variant-numeric:tabular-nums}
.val small{font-size:12px;font-weight:400;letter-spacing:0;color:var(--muted)}
.pace{display:inline-flex;width:20px;height:22px;align-items:center;justify-content:center;color:var(--muted)}
.pace svg{width:16px;height:16px}
.pace.exhausted{color:var(--critical)}
.track{position:relative;height:10px;border-radius:3px;background:var(--cp-track);margin:9px 0 7px}
.fills{position:absolute;inset:0;border-radius:inherit;overflow:hidden}
.bar{height:100%;border-radius:3px;background:var(--fill)}
.reserve{position:absolute;left:0;top:0;bottom:0;background:color-mix(in srgb,var(--cp-track) 62%,transparent)}
.gap{position:absolute;top:0;bottom:0;border-radius:3px;background:repeating-linear-gradient(135deg,var(--cp-track) 0 3px,var(--fill) 3px 6px)}
.gap.over{background:repeating-linear-gradient(135deg,var(--cp-behind) 0 3px,var(--cp-track) 3px 6px)}
.mark{position:absolute;top:-5px;bottom:-5px;width:2px;background:var(--critical);transform:translateX(-1px)}
.when{font-size:12px;color:var(--muted)}
.foot{display:flex;flex-wrap:wrap;gap:4px 12px;border-top:1px solid var(--line);margin-top:12px;padding-top:8px;font-size:12.5px;color:var(--ink)}
.foot .why{color:var(--muted)}
.empty{color:var(--muted);margin:10px 0 0}
`;

class CliproxyUsageCard extends HTMLElement {
  setConfig(config) {
    this.config = { title: "AI usage", ...config };
    this.signature = null;
  }

  set hass(hass) {
    this._hass = hass;
    const sig = JSON.stringify([hass.themes?.darkMode, this.accounts().map((a) => [a.state, a.attributes]), this.providerStates()]);
    if (sig !== this.signature) {
      this.signature = sig;
      this.render();
    }
  }

  accounts() {
    const states = this._hass?.states || {};
    return Object.values(states).filter((s) => /^sensor\.cliproxy_.+_status$/.test(s.entity_id) && s.attributes.provider);
  }

  providerStates() {
    const states = this._hass?.states || {};
    return Object.keys(states).filter((id) => /^sensor\.cliproxy_[a-z0-9]+_(routing_to|next_account_back|usage_checked|reset_watch)$/.test(id))
      .map((id) => [id, states[id].state, id.endsWith("_reset_watch") ? states[id].attributes : null]);
  }

  connectedCallback() {
    this.timer = setInterval(() => this.render(), 60000); // keeps "in 4.2h" current
  }

  disconnectedCallback() {
    clearInterval(this.timer);
  }

  render() {
    if (!this._hass) return;
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    const hass = this._hass;
    const now = new Date();
    const dark = hass.themes?.darkMode;
    const groups = {};
    for (const s of this.accounts()) {
      (groups[s.attributes.provider] ||= []).push({ ...s.attributes, state: s.state });
    }
    const wanted = this.config.providers || [...ORDER.filter((p) => groups[p]), ...Object.keys(groups).filter((p) => !ORDER.includes(p)).sort()];
    const checked = hass.states["sensor.cliproxy_claude_usage_checked"] || Object.values(hass.states).find((s) => /^sensor\.cliproxy_[a-z0-9]+_usage_checked$/.test(s.entity_id));
    const checkedAt = checked && !["unknown", "unavailable"].includes(checked.state) ? new Date(checked.state) : null;
    const stale = !checkedAt || now - checkedAt > 15 * 60000;
    const sections = wanted.filter((p) => groups[p]).map((p) => {
      const rows = groups[p].sort((a, b) => (a.position ?? 99) - (b.position ?? 99));
      const routing = hass.states[`sensor.cliproxy_${p}_routing_to`]?.state;
      const back = hass.states[`sensor.cliproxy_${p}_next_account_back`];
      const down = rows.every((a) => ["paused", "used_up", "off"].includes(a.state)) && rows.some((a) => a.state !== "off");
      const note = down
        ? `<span class="bad">No account available${back && !["unknown", "unavailable"].includes(back.state) ? ` · back ${esc(clock(back.state, now))}` : ""}</span>`
        : routing && routing !== "none" ? `<span>New conversations start on ${esc(routing)}</span>` : "";
      const watch = hass.states[`sensor.cliproxy_${p}_reset_watch`];
      const line = watch && ["announced", "down"].includes(watch.state) && this.config.reset_watch !== false
        ? watchLine({ ...watch.attributes, state: watch.state }, now) : "";
      return `<div class="prov" data-provider="${esc(p)}"><div class="ph"><b>${esc(cap(p))}</b>${note}</div>
${line}<div class="accts">${rows.map((a) => account(a, now, rows.length === 1)).join("")}</div></div>`;
    }).join("");
    const link = this.config.link || this.accounts().map((a) => a.attributes.status_url).find(Boolean);
    this.shadowRoot.innerHTML = `<style>${STYLE}
:host{--cp-behind:${dark ? "#d94343" : "#cf3a3a"};--cp-blue:${dark ? "#3987e5" : "#2a78d6"};--cp-track:${dark ? "#2c2c2a" : "#e1e0d9"};--cp-card:${dark ? "rgba(255,255,255,.03)" : "rgba(0,0,0,.015)"};--cp-wash:${dark ? "rgba(57,135,229,.10)" : "rgba(42,120,214,.08)"}}</style>
<ha-card><div class="top"><h1>${esc(this.config.title)}</h1><span class="sub">${checkedAt ? `checked ${esc(clock(checked.state, now))}` : ""}</span>
${link ? `<a href="${esc(link)}" target="_blank" rel="noopener" title="Open Usage routing"><svg viewBox="0 0 24 24" fill="currentColor"><path d="M14 3v2h3.59l-9.83 9.83 1.41 1.41L19 6.41V10h2V3m-2 16H5V5h7V3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7h-2z"/></svg></a>` : ""}</div>
${stale ? '<p class="warn">Usage data is more than 15 minutes old; the proxy controller may be stopped.</p>' : ""}
${sections || '<p class="empty">No CLIProxy sensors yet.</p>'}</ha-card>`;
  }

  getCardSize() {
    return 2 + 4 * this.accounts().length;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6 };
  }

  static getStubConfig() {
    return {};
  }
}

customElements.define("cliproxy-usage-card", CliproxyUsageCard);
window.customCards = window.customCards || [];
window.customCards.push({ type: "cliproxy-usage-card", name: "CLIProxy usage", description: "Account usage, resets and pace from CLIProxyAPI" });
console.info(`cliproxy-usage-card ${VERSION}`);
