"use strict";
// DarkCrawl web explorer frontend. Self-contained, no external resources.
// All crawled strings are escaped before insertion (they are untrusted).

const $ = (s) => document.querySelector(s);
const view = $("#view");
const STATE_NAMES = { 0: "pending", 1: "done", 2: "failed", 3: "skipped", 4: "running", 5: "captcha" };

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[c]));
}
// Markup helpers. html`...` escapes every interpolated value unless it is markup
// from raw() or from another html`...` call (arrays are joined). Use it for new
// views; the existing templates escape with esc() by hand.
function raw(markup) {
  const s = String(markup == null ? "" : markup);
  return { isRaw: true, toString: () => s };
}
function escValue(v) {
  if (v == null || v === false) return "";
  if (Array.isArray(v)) return v.map(escValue).join("");
  if (typeof v === "object" && v.isRaw) return v.toString();
  return esc(v);
}
function html(strings, ...values) {
  let out = strings[0];
  values.forEach((v, i) => { out += escValue(v) + strings[i + 1]; });
  return raw(out);
}
function fmtNum(n) { return (n == null ? 0 : n).toLocaleString(); }
function fmtTime(t) { return t ? new Date(t * 1000).toLocaleString() : "—"; }
function debounce(fn, ms) { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; }
async function api(path) {
  const r = await fetch(path, { cache: "no-store" });
  if (!r.ok) {
    let msg = "HTTP " + r.status;
    try { msg = (await r.json()).error || msg; } catch (e) {}
    throw new Error(msg);
  }
  return r.json();
}
// Writes go only to analyst.sqlite; the custom header blocks cross-site requests.
async function post(path, body) {
  const r = await fetch(path, { method: "POST", cache: "no-store",
    headers: { "Content-Type": "application/json", "X-DarkCrawl": "1" }, body: JSON.stringify(body) });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || "HTTP " + r.status);
  return d;
}
// Category labels/colours (static per server run; counts come from the views).
let CATS = null;
async function categoryMeta() {
  if (!CATS) {
    const d = await api("/api/categories");
    CATS = Object.fromEntries(d.rows.map((r) => [r.key, r]));
  }
  return CATS;
}
function catLabel(key) { return CATS && CATS[key] ? CATS[key].label : key || "unknown"; }
function catBadge(key) {
  const c = CATS && CATS[key];
  return `<span class="badge cat" data-color="${esc(c ? c.color : "#9e9e9e")}">${esc(catLabel(key))}</span>`;
}
// The CSP forbids inline style attributes: colours are applied through the CSSOM.
function paintColors(root) {
  root.querySelectorAll("[data-color]").forEach((el) => el.style.setProperty("--c", el.dataset.color));
}
function stateBadge(s) {
  const name = STATE_NAMES[s] || "?";
  const cls = s === 1 ? "ok" : s === 2 ? "bad" : s === 5 ? "warn" : "";
  return `<span class="badge ${cls}">${name}</span>`;
}

// ---------------------------------------------------------------- routing
let current = { view: "overview", arg: null };
let hostsState = { q: "", lang: "", clone: "", state: "", category: "", sort: "pages", dir: "desc", page: 1 };
let lastStatsSig = null;
// Bumped on every navigation: async work started for an older view checks it
// before writing to the page, so a slow response never overwrites a newer view.
let renderSeq = 0;
const stale = (seq) => seq !== renderSeq;

// Older addresses (bookmarks) still work.
const VIEW_ALIASES = { dashboard: "overview", hosts: "sites", latency: "health", clones: "copies", langs: "categories" };
// Pages reached from another one light up their parent in the menu.
const NAV_PARENT = { host: "sites", run: "activity" };
function parseHash() {
  const h = location.hash.replace(/^#\/?/, "");
  const [v, arg] = h.split("/");
  let decoded = null;
  try { decoded = arg ? decodeURIComponent(arg) : null; } catch (e) { decoded = null; }
  const name = VIEW_ALIASES[v] || v;
  return { view: VIEWS[name] ? name : "overview", arg: decoded };
}
function highlightNav() {
  const active = NAV_PARENT[current.view] || current.view;
  document.querySelectorAll("#sidebar nav a").forEach((a) =>
    a.classList.toggle("active", a.dataset.view === active));
}
// Site icon from /api/icon (stored image, or a generated identicon). The domain is
// validated by the server, and encodeURIComponent keeps it inside the query string.
function iconTag(domain, large) {
  return `<img class="icon${large ? " large" : ""}" alt="" loading="lazy" ` +
    `src="/api/icon?domain=${encodeURIComponent(domain)}">`;
}
function pageHead(title, desc) {
  return `<div class="pagehead"><h1>${title}</h1>${desc ? `<p>${desc}</p>` : ""}</div>`;
}
async function render() {
  renderSeq++;
  destroyGraph();
  view.innerHTML = '<div class="loading">Loading…</div>';
  view.scrollTop = 0;
  try {
    await VIEWS[current.view].render(current.arg);
  } catch (e) {
    view.innerHTML = '<div class="error">Error: ' + esc(e.message) + "</div>";
  }
}
function route() {
  current = parseHash();
  if (current.view !== "search") $("#globalq").value = "";
  highlightNav();
  render();
}
window.addEventListener("hashchange", route);
$("#gsearch").addEventListener("submit", (e) => {
  e.preventDefault();
  const q = $("#globalq").value.trim();
  if (q) location.hash = "#/search/" + encodeURIComponent(q);
});

// ---------------------------------------------------------------- live poll
function setOnline(on) {
  $("#live-dot").className = on ? "on" : "off";
  $("#live-text").textContent = on
    ? "live · " + new Date().toLocaleTimeString()
    : "offline / DB busy";
}
let statsBarBuilt = false;
function updateStatsBar(s) {
  const items = [["sites", s.sites], ["pages", s.pages], ["links", s.links],
    ["pending", s.pending], ["done", s.done], ["failed", s.failed], ["captcha", s.captcha]];
  const bar = $("#statsbar");
  if (!statsBarBuilt) {
    bar.innerHTML = items.map(([k]) => `<span>${k}</span><b data-k="${k}">0</b>`).join("");
    statsBarBuilt = true;
  }
  for (const [k, v] of items) {
    const el = bar.querySelector(`b[data-k="${k}"]`);
    const t = fmtNum(v);
    if (el && el.textContent !== t) el.textContent = t;  // touch only changed values
  }
}
// Discrete in-place refresh: no "Loading…" clear and no full-view rebuild flash.
let refreshing = false;
async function refresh(s) {
  if (refreshing) return;  // never stack refreshes behind a slow one
  refreshing = true;
  const scroll = view.scrollTop;
  try {
    // Views without a live refresh (graph, search, evaluate, forms) keep their
    // content: re-rendering them would lose the layout, input or position.
    const live = VIEWS[current.view].refresh;
    if (live) await live(current.arg);
  } catch (e) { /* keep current content on transient errors */ }
  finally { refreshing = false; }
  view.scrollTop = scroll;  // don't jump to top when a view re-renders
}
let polling = false;
async function poll() {
  if (polling) return;
  polling = true;
  try {
    const s = await api("/api/stats");
    setOnline(true);
    updateStatsBar(s);
    api("/api/alerts/count").then((a) => {
      const el = $("#alert-count");
      if (el) { el.textContent = a.open ? String(a.open) : ""; el.classList.toggle("on", a.open > 0); }
    }).catch(() => {});
    const sig = JSON.stringify(s);
    if (lastStatsSig !== null && sig !== lastStatsSig) {
      const ae = document.activeElement;
      const interacting = ae && /^(INPUT|SELECT|TEXTAREA)$/.test(ae.tagName);
      if (!interacting) refresh(s);
    }
    lastStatsSig = sig;
  } catch (e) {
    setOnline(false);
  } finally {
    polling = false;
  }
}

// ---------------------------------------------------------------- overview
// What needs attention first, then what the collection holds, then the crawler.
function changesHtml(ch) {
  if (!ch.enough) {
    return '<div class="panel" id="changes"><h2>Changes since the previous triage</h2>' +
      '<p class="meta">Available after two triage runs (<span class="mono">--triage</span>, or ' +
      '<span class="mono">--triage-every</span> while crawling).</p></div>';
  }
  const c = ch.counts;
  const list = (rows, fmt) => rows.length ? '<div class="chips">' + rows.slice(0, 60).map((r) =>
    `<a class="chip" href="#/host/${encodeURIComponent(r.domain)}">${fmt(r)}</a>`).join("") + "</div>"
    : '<div class="meta">None.</div>';
  return `<div class="panel" id="changes"><h2>Changes since the previous triage</h2>` +
    `<p class="meta">${fmtTime(ch.from.at)} → ${fmtTime(ch.to.at)}</p>` +
    `<h3>New suspected phishing (${c.new_phishing})</h3>` + list(ch.new_phishing, (r) => `${esc(r.title || r.domain)} → copies ${esc(r.of)}`) +
    `<h3>Went offline (${c.offline})</h3>` + list(ch.offline, (r) => esc(r.title || r.domain)) +
    `<h3>Back online (${c.online})</h3>` + list(ch.online, (r) => esc(r.title || r.domain)) +
    `<h3>Category changes (${c.category_changes})</h3>` + list(ch.category_changes, (r) => `${esc(r.title || r.domain)}: ${esc(catLabel(r.from))} → ${esc(catLabel(r.to))}`) +
    `<h3>New sites (${c.new_hosts})</h3>` + list(ch.new_hosts, (r) => esc(r.title || r.domain)) + "</div>";
}
function linkCard(href, label, value, cls = "") {
  return `<a class="card ${cls}" href="${href}"><div class="card-num">${value}</div><div class="card-label">${label}</div></a>`;
}
async function renderOverview() {
  const seq = renderSeq;
  const [s, alerts, ch, cats, ids, ops, health, latency] = await Promise.all([
    api("/api/stats"), api("/api/alerts/count"), api("/api/changes"), api("/api/categories"),
    api("/api/identifiers?size=1"), api("/api/operators"), api("/api/health"), api("/api/latency")]);
  await categoryMeta();
  if (stale(seq)) return;
  const c = ch.enough ? ch.counts : {};
  const n = (v) => (v == null ? "—" : fmtNum(v));
  let html = pageHead("Overview", ch.enough
    ? `Latest triage ${esc(fmtTime(ch.to.at))}. Click a number to see the sites behind it.`
    : "Click a number to see the sites behind it.");
  html += '<div class="attention">' +
    linkCard("#/watch", "open alerts", n(alerts.open), alerts.open ? "hot" : "") +
    linkCard("#/copies", "new suspected phishing", n(c.new_phishing), c.new_phishing ? "hot" : "") +
    linkCard("#changes", "went offline", n(c.offline), c.offline ? "warmish" : "") +
    linkCard("#changes", "back online", n(c.online)) +
    linkCard("#changes", "new sites", n(c.new_hosts)) + "</div>";
  const categorised = cats.rows.filter((r) => r.key !== "unknown").reduce((a, r) => a + r.hosts, 0);
  const idTotal = (ids.kinds || []).reduce((a, k) => a + k.count, 0);
  html += '<h2 class="section">The collection</h2><div class="cards">' +
    linkCard("#/sites", "sites", fmtNum(s.sites)) +
    linkCard("#/sites", "pages", fmtNum(s.pages)) +
    linkCard("#/graph", "links", fmtNum(s.links)) +
    linkCard("#/categories", "sites categorised", fmtNum(categorised)) +
    linkCard("#/identifiers", "accounts & wallets", fmtNum(idTotal)) +
    linkCard("#/operators", "operator clusters", fmtNum(ops.cluster_count)) + "</div>";
  const shown = cats.rows.filter((r) => r.hosts > 0 && r.key !== "unknown").slice(0, 10);
  const max = Math.max(1, ...shown.map((r) => r.hosts));
  html += '<div class="cols"><div class="panel"><h2>What the sites are</h2>' + (shown.length
    ? '<table class="tbl"><tbody>' + shown.map((r) =>
      `<tr class="catrow" data-cat="${esc(r.key)}"><td><span class="swatch" data-color="${esc(r.color)}"></span> ${esc(r.label)}</td>` +
      `<td>${fmtNum(r.hosts)}</td><td><div class="bar"><div class="bar-fill" data-color="${esc(r.color)}" data-w="${(r.hosts / max * 100).toFixed(1)}"></div></div></td></tr>`).join("") +
      '</tbody></table><p class="meta"><a href="#/categories">All categories and languages →</a></p>'
    : '<p class="meta">No categories yet: run <span class="mono">python -m darkcrawl --triage</span>.</p>') + "</div>";
  html += '<div class="panel"><h2>Crawler</h2>' +
    `<p>${fmtNum(s.pending)} pages waiting · ${fmtNum(s.done)} fetched · ${fmtNum(s.failed)} failed · ${fmtNum(s.captcha)} behind a CAPTCHA</p>` +
    '<div class="meta">Success rate</div><div id="ov-success"></div>' +
    '<div class="meta">Average fetch time</div><div id="ov-latency"></div>' +
    '<p class="meta"><a href="#/health">Fetch health →</a> · <a href="#/activity">Activity &amp; runs →</a></p></div></div>';
  html += changesHtml(ch);
  view.innerHTML = html;
  paintColors(view);
  view.querySelectorAll(".bar-fill").forEach((el) => { el.style.width = el.dataset.w + "%"; });
  wireCategoryRows();
  drawLineChart($("#ov-success"), (health.success_trend || []).map((p) => ({ t: p.t, v: p.rate })), "#2ecc71",
    { w: 430, h: 90, maxY: 100, yFmt: (v) => Math.round(v) + "%", tip: (p) => p.v + "%" });
  drawLineChart($("#ov-latency"), (latency.over_time || []).map((p) => ({ t: p.t, v: p.avg })), "#f39c12",
    { w: 430, h: 90, yFmt: (v) => v.toFixed(1) + "s", tip: (p) => "avg " + p.v + "s" });
  // "#changes" cards scroll within the page instead of changing the route.
  view.querySelectorAll('a[href="#changes"]').forEach((el) => el.addEventListener("click", (e) => {
    e.preventDefault(); $("#changes").scrollIntoView({ behavior: "smooth" });
  }));
}
const refreshOverview = renderOverview;
function wireCategoryRows() {
  view.querySelectorAll(".catrow").forEach((tr) => tr.addEventListener("click", () => {
    hostsState.category = tr.dataset.cat; hostsState.page = 1; location.hash = "#/sites";
  }));
}

// ---------------------------------------------------------------- hosts
async function renderHosts() {
  const seq = renderSeq;
  const [langs, cats] = await Promise.all([api("/api/langs"), api("/api/categories")]);
  if (stale(seq)) return;
  await categoryMeta();
  const catOpts = cats.rows.filter((r) => r.hosts > 0).map((r) =>
    `<option value="${esc(r.key)}"${r.key === hostsState.category ? " selected" : ""}>${esc(r.label)} (${fmtNum(r.hosts)})</option>`
  ).join("");
  const langOpts = langs.rows.filter((r) => r.lang !== "(unknown)").map((r) =>
    `<option value="${esc(r.lang)}"${r.lang === hostsState.lang ? " selected" : ""}>${esc(r.lang)} (${r.hosts})</option>`
  ).join("");
  const sortOpts = [["pages", "most pages"], ["done", "most fetched"], ["failed", "most failed"],
    ["captcha", "most CAPTCHAs"], ["last_seen", "last seen"], ["domain", "address"], ["lang", "language"],
    ["category", "category"]]
    .map(([k, t]) => `<option value="${k}"${k === hostsState.sort ? " selected" : ""}>sort: ${t}</option>`).join("");
  const stateOpts = [["", "Any status"], ["reachable", "Reachable"], ["unreachable", "Unreachable"],
    ["captcha", "Behind a CAPTCHA"]]
    .map(([k, t]) => `<option value="${k}"${k === hostsState.state ? " selected" : ""}>${t}</option>`).join("");
  view.innerHTML = pageHead("Sites", "Every onion site discovered. Filter by address or title, category, language " +
      "or status; click a row for the site's page. For text inside pages, accounts or wallets, use the search box at the top.") +
    '<div class="controls">' +
    `<input id="hq" type="search" placeholder="Filter by address or title…" value="${esc(hostsState.q)}">` +
    `<select id="hcat"><option value="">All categories</option>${catOpts}</select>` +
    `<select id="hlang"><option value="">All languages</option>${langOpts}</select>` +
    `<select id="hstate">${stateOpts}</select>` +
    `<label class="chk"><input id="hclone" type="checkbox"${hostsState.clone === "1" ? " checked" : ""}> clones only</label>` +
    `<select id="hsort">${sortOpts}</select>` +
    `<select id="hdir"><option value="desc"${hostsState.dir === "desc" ? " selected" : ""}>desc</option>` +
    `<option value="asc"${hostsState.dir === "asc" ? " selected" : ""}>asc</option></select>` +
    '</div><div id="hoststable"></div>';
  $("#hq").addEventListener("input", debounce((e) => {
    hostsState.q = e.target.value; hostsState.page = 1; loadHostsTable();
  }, 300));
  $("#hlang").addEventListener("change", (e) => { hostsState.lang = e.target.value; hostsState.page = 1; loadHostsTable(); });
  $("#hcat").addEventListener("change", (e) => { hostsState.category = e.target.value; hostsState.page = 1; loadHostsTable(); });
  $("#hstate").addEventListener("change", (e) => { hostsState.state = e.target.value; hostsState.page = 1; loadHostsTable(); });
  $("#hclone").addEventListener("change", (e) => { hostsState.clone = e.target.checked ? "1" : ""; hostsState.page = 1; loadHostsTable(); });
  $("#hsort").addEventListener("change", (e) => { hostsState.sort = e.target.value; hostsState.page = 1; loadHostsTable(); });
  $("#hdir").addEventListener("change", (e) => { hostsState.dir = e.target.value; hostsState.page = 1; loadHostsTable(); });
  await loadHostsTable();
}
async function loadHostsTable() {
  const seq = renderSeq;
  const p = new URLSearchParams({
    q: hostsState.q, lang: hostsState.lang, clone: hostsState.clone, state: hostsState.state,
    category: hostsState.category,
    sort: hostsState.sort, dir: hostsState.dir, page: hostsState.page, size: 50 });
  const data = await api("/api/hosts?" + p);
  if (stale(seq) || !$("#hoststable")) return;
  let html = `<div class="meta">${fmtNum(data.total)} sites · page ${data.page}</div>`;
  html += '<table class="tbl"><thead><tr><th>Address</th><th>Title</th><th>Pages</th>' +
    "<th>Done</th><th>Failed</th><th>Category</th><th>Lang</th><th>Clone</th></tr></thead><tbody>";
  for (const r of data.rows) {
    html += `<tr class="hostrow" data-domain="${esc(r.domain)}">` +
      `<td class="mono">${iconTag(r.domain)}${esc(r.domain)}</td><td>${esc(r.title)}</td>` +
      `<td>${r.pages}</td><td>${r.done}</td><td>${r.failed}</td>` +
      `<td>${catBadge(r.category)}</td><td>${esc(r.lang || "—")}</td>` +
      `<td>${r.clone_group >= 0 ? `<span class="badge clone">g${r.clone_group} ×${r.clone_size}</span>` : "—"}</td></tr>`;
  }
  html += "</tbody></table>";
  html += `<div class="pager"><button id="prev"${data.page <= 1 ? " disabled" : ""}>← Prev</button>` +
    `<span class="meta">page ${data.page}</span>` +
    `<button id="next"${data.page * data.size >= data.total ? " disabled" : ""}>Next →</button></div>`;
  $("#hoststable").innerHTML = html;
  paintColors($("#hoststable"));
  $("#prev").addEventListener("click", () => { hostsState.page--; loadHostsTable(); });
  $("#next").addEventListener("click", () => { hostsState.page++; loadHostsTable(); });
  view.querySelectorAll(".hostrow").forEach((tr) =>
    tr.addEventListener("click", () => {
      location.hash = "#/host/" + encodeURIComponent(tr.dataset.domain);
    }));
}

// ---------------------------------------------------------------- host detail
function pagesTable(pages) {
  if (!pages.length) return '<div class="meta">No pages recorded.</div>';
  let h = '<table class="tbl"><thead><tr><th>Path</th><th>State</th><th>Status</th>' +
    "<th>Source</th><th>Bytes</th><th>Lang</th><th>Last fetch</th></tr></thead><tbody>";
  for (const p of pages) {
    h += `<tr><td class="mono">${esc(p.path)}</td>` +
      `<td>${stateBadge(p.state)}</td><td>${p.status == null ? "—" : p.status}</td>` +
      `<td>${esc(p.source || "—")}</td><td>${fmtNum(p.bytes)}</td>` +
      `<td>${esc(p.lang || "—")}</td><td>${fmtTime(p.fetched_at)}</td></tr>`;
  }
  return h + "</tbody></table>";
}
function neighborList(links) {
  if (!links.length) return '<div class="meta">None.</div>';
  return '<div class="chips">' + links.map((l) =>
    `<a class="chip" href="#/host/${encodeURIComponent(l.domain)}">${esc(l.domain)} <b>×${l.weight}</b></a>`
  ).join("") + "</div>";
}
function attemptsTable(rows) {
  if (!rows.length) return '<div class="meta">No attempts recorded.</div>';
  let h = '<table class="tbl"><thead><tr><th>When</th><th>Tier</th><th>Status</th>' +
    "<th>Error</th><th>Duration</th></tr></thead><tbody>";
  for (const a of rows) {
    h += `<tr><td>${fmtTime(a.at)}</td><td>${esc(a.source)}</td>` +
      `<td>${a.status == null ? "—" : a.status}</td><td>${esc(a.error)}</td>` +
      `<td>${a.duration == null ? "—" : a.duration.toFixed(1) + "s"}</td></tr>`;
  }
  return h + "</tbody></table>";
}
function captchasTable(rows) {
  let h = '<table class="tbl"><thead><tr><th>When</th><th>Kind</th><th>Tier</th><th>Signals</th></tr></thead><tbody>';
  for (const c of rows) {
    h += `<tr><td>${fmtTime(c.at)}</td><td>${esc(c.kind)}</td><td>${esc(c.tier)}</td><td>${esc(c.signals)}</td></tr>`;
  }
  return h + "</tbody></table>";
}
const hostTab = { domain: null, tab: "summary" };
async function renderHost(domain) {
  const seq = renderSeq;
  if (!domain) { view.innerHTML = '<div class="error">No host specified.</div>'; return; }
  const d = await api("/api/host?domain=" + encodeURIComponent(domain));
  await categoryMeta();
  if (stale(seq)) return;
  if (hostTab.domain !== domain) Object.assign(hostTab, { domain, tab: "summary" });
  const csam = d.category && d.category.key === "csam_suspected";
  const alive = d.pages.some((p) => p.state === 1);
  let head = '<div class="hosthead">' +
    `<div class="meta"><a href="#/sites">← Sites</a></div>` +
    `<h1 class="mono">${iconTag(d.domain, true)}${esc(d.domain)}</h1>` +
    `<div class="sub">${esc(d.title || "(no title)")}</div>` +
    '<div class="badges">' +
    (d.category ? catBadge(d.category.key) : "") +
    (d.tag ? `<span class="badge tagged">tagged: ${esc(catLabel(d.tag))}${d.tag === "skip" ? " (skip)" : ""}</span>` : "") +
    (alive ? '<span class="badge ok">reachable</span>'
      : d.pages.some((p) => p.state === 2) ? '<span class="badge bad">unreachable</span>' : '<span class="badge">not fetched yet</span>') +
    (d.lang ? `<span class="badge">language: ${esc(d.lang)}</span>` : "") +
    (d.operator ? `<span class="badge">operator cluster ${esc(d.operator.id)}</span>` : "") +
    (d.clone ? `<span class="badge clone">clone group ${d.clone.group} ×${d.clone.copies}</span>` : "") +
    "</div>" +
    `<div class="meta">first seen ${fmtTime(d.first_seen)} · last seen ${fmtTime(d.last_seen)}</div>` +
    '<div class="controls"><button class="watchbtn" data-kind="host" data-value="' + esc(d.domain) + '">Watch this site</button>' +
    (d.operator ? '<button class="watchbtn" data-kind="operator" data-value="' + esc(d.domain) + '">Watch its operator</button>' : "") +
    `<a class="button" href="/report?host=${encodeURIComponent(d.domain)}">Download case report</a>` +
    (d.operator ? `<a class="button" href="/report?host=${encodeURIComponent(d.domain)}&scope=operator">Operator report</a>` : "") +
    `<label class="chk">manual tag <select id="tagSel">` +
    Object.entries(CATS).map(([k, c]) =>
      `<option value="${esc(k)}"${d.tag === k ? " selected" : ""}>${esc(c.label)}</option>`).join("") +
    `<option value="skip"${!d.tag || d.tag === "skip" ? " selected" : ""}>— none / cannot tell —</option>` +
    `</select></label> <button id="tagBtn" class="button" data-domain="${esc(d.domain)}">Save tag</button>` +
    "</div></div>";
  // Warnings stay above the tabs, whatever tab is open.
  if (csam) {
    head += '<div class="panel warning"><h2>Suspected child sexual abuse material</h2>' +
      "<p>Text about this site matches CSAM wording. <b>Do not visit it.</b> It is flagged so it can be " +
      "excluded from analysis and reported to the competent authority via your national " +
      "hotline (inhope.org lists them).</p></div>";
  }
  const flagLink = (f) => f.related ? `<a class="mono" href="#/host/${encodeURIComponent(f.related)}">${esc(f.related)}</a>` : "";
  for (const f of (d.flags || []).filter((x) => x.flag === "phishing_suspected")) {
    head += `<div class="panel warning"><h2>Suspected phishing copy</h2><p>Looks like a copy of ${flagLink(f)}: ` +
      `${esc(f.detail)} (score ${Math.round(f.score * 100)}%).</p></div>`;
  }

  // ---- Summary: what the site is and who runs it
  let summary = "";
  if (d.category) {
    const c = d.category;
    const how = { rules: "keywords in its own text and in how other sites link to it",
      clone: "identical clone of sites in this category", neighbours: "majority of its link neighbours",
      redirect: "its homepage redirects to another site and has no content of its own",
      none: "no usable text yet" }[c.method] || c.method;
    summary += '<div class="panel"><h2>Category</h2>' +
      `<p>${catBadge(c.key)} confidence ${Math.round(c.score * 100)}% · decided by ${esc(how)}` +
      (c.secondary ? (c.key === "redirect" ? ` · points to ${catBadge(c.secondary)}` : ` · also looks like ${catBadge(c.secondary)}`) : "") + "</p>" +
      (c.terms.length ? '<div class="chips">' + c.terms.map((t) => `<span class="chip">${esc(t)}</span>`).join("") + "</div>" : "") +
      "</div>";
  }
  if (d.excerpt && !csam) {
    summary += `<div class="panel"><h2>Page excerpt ${d.excerpt.from_root ? "(homepage)" : "(first page fetched)"}</h2>` +
      `<p class="excerpt">${esc(d.excerpt.text)}</p>` +
      `<div class="meta">fetched ${fmtTime(d.excerpt.fetched_at)}</div></div>`;
  }
  if ((d.identifiers || []).length) {
    summary += '<div class="panel"><h2>Accounts, keys &amp; wallets published</h2><table class="tbl"><thead><tr>' +
      "<th>Kind</th><th>Value</th><th>Pages</th><th>Last seen</th><th></th></tr></thead><tbody>" +
      d.identifiers.map((i) => `<tr><td>${esc(i.label)}</td><td class="mono"><a href="${idLink(i.kind, i.value)}">${esc(i.value)}</a>` +
        (i.wallet ? `<div class="meta">${esc(i.wallet)}</div>` : "") + "</td>" +
        `<td>${fmtNum(i.pages)}</td><td>${fmtTime(i.last_seen)}</td>` +
        `<td><button class="watchbtn" data-kind="identifier" data-value="${esc(i.value)}">watch</button></td></tr>`).join("") +
      "</tbody></table></div>";
  }
  if (d.operator) {
    summary += `<div class="panel"><h2>Same operator (cluster ${d.operator.id}, ${fmtNum(d.operator.size)} sites)</h2>` +
      "<p>These sites publish the same " + d.operator.shared.map((x) =>
        `${esc(x.label)} <span class="mono">${esc(x.value.length > 24 ? x.value.slice(0, 23) + "…" : x.value)}</span>`).join(", ") +
      ".</p>" + '<div class="chips">' + d.operator.members.map((m) =>
        `<a class="chip" href="#/host/${encodeURIComponent(m.domain)}">${esc(m.title || m.domain)}</a>`).join("") + "</div></div>";
  }
  // Copies, mirrors, clones: one panel instead of four.
  let copies = "";
  for (const f of d.flags || []) {
    if (f.flag === "phishing_suspected") continue;  // shown as a warning above
    copies += f.flag === "mirror_budget"
      ? `<p class="meta">Crawl budget: this site is a mirror; its deep pages are crawled through ${flagLink(f)}.</p>`
      : f.flag === "copy_of"
        ? `<p><b>Copy of a well-linked site (unverified):</b> ${flagLink(f)} — ${esc(f.detail)}. It could be a phishing ` +
          "copy or the same operator's own shop; wallets / PGP keys will tell once collected.</p>"
        : `<p><b>Mirror of a known site:</b> ${flagLink(f)} — ${esc(f.detail)}.</p>`;
  }
  if ((d.copies || []).length) {
    copies += '<h3>Copies of this site</h3><table class="tbl"><tbody>' + d.copies.map((c) =>
      `<tr class="hostrow" data-domain="${esc(c.domain)}"><td class="mono">${esc(c.domain)}</td>` +
      `<td>${c.flag === "phishing_suspected" ? '<span class="badge bad">suspected phishing</span>'
        : c.flag === "copy_of" ? '<span class="badge warn">unverified copy</span>' : '<span class="badge">mirror</span>'}</td>` +
      `<td>${esc(c.detail)}</td></tr>`).join("") + "</tbody></table>";
  }
  if (d.mirror_family) {
    copies += `<h3>Mirror family (${fmtNum(d.mirror_family.size)} identical or near-identical sites)</h3>` +
      '<div class="chips">' + d.mirror_family.members.slice(0, 60).map((m) =>
        `<a class="chip mono" href="#/host/${encodeURIComponent(m.domain)}">${esc(m.domain)}</a>`).join("") + "</div>";
  }
  if (d.clone_siblings.length) {
    copies += '<h3>Byte-identical clones</h3><div class="chips">' + d.clone_siblings.map((x) =>
      `<a class="chip" href="#/host/${encodeURIComponent(x.domain)}">${esc(x.title || x.domain)}</a>`).join("") + "</div>";
  }
  if (copies) summary += `<div class="panel"><h2>Copies &amp; mirrors</h2>${copies}</div>`;
  if (!summary) summary = '<div class="panel"><p class="meta">Nothing known about this site yet beyond its address.</p></div>';

  // ---- Links: how it sits in the network
  const hostChips = (list) => '<div class="chips">' + list.map((h) =>
    `<a class="chip mono" href="#/host/${encodeURIComponent(h)}">${esc(h)}</a>`).join("") + "</div>";
  let links = `<p class="meta"><a href="#/graph" id="hgraph">Open in the graph →</a></p>`;
  if (d.redirects_to.length) links += `<div class="panel"><h2>Redirects to</h2>${hostChips(d.redirects_to)}</div>`;
  if (d.redirected_from.length) links += `<div class="panel"><h2>Redirected to from</h2>${hostChips(d.redirected_from)}</div>`;
  links += '<div class="cols">' +
    `<div class="panel"><h2>Links out (${d.out_links.length})</h2>${neighborList(d.out_links)}</div>` +
    `<div class="panel"><h2>Links in (${d.in_links.length})</h2>${neighborList(d.in_links)}</div></div>`;

  // ---- Crawl: what the crawler did
  let crawl = '<div class="badges">' +
    `<span class="badge${d.failures ? " bad" : ""}">consecutive failures: ${d.failures}</span></div>` +
    `<div class="panel"><h2>Pages (${d.pages.length})</h2>${pagesTable(d.pages)}</div>` +
    `<div class="panel"><h2>Recent fetch attempts</h2>${attemptsTable(d.attempts)}</div>`;
  if (d.captchas.length) crawl += `<div class="panel"><h2>CAPTCHA detections</h2>${captchasTable(d.captchas)}</div>`;

  // ---- History: triage runs over time
  const history = (d.history || []).length > 1
    ? '<div class="panel"><h2>Triage runs</h2><table class="tbl"><thead><tr><th>When</th><th>Category</th><th>Status</th><th></th></tr></thead><tbody>' +
      d.history.slice(-30).reverse().map((h) =>
        `<tr><td>${fmtTime(h.at)}</td><td>${catBadge(h.category)}</td>` +
        `<td>${h.alive === 1 ? '<span class="badge ok">up</span>' : h.alive === 0 ? '<span class="badge bad">down</span>' : "—"}</td>` +
        `<td>${h.phishing ? '<span class="badge bad">suspected phishing</span>' : ""}</td></tr>`).join("") + "</tbody></table></div>"
    : '<div class="panel"><p class="meta">History builds up with each triage run (at least two are needed).</p></div>';

  const tabs = [["summary", "Summary", summary],
    ["links", `Links (${d.out_links.length + d.in_links.length})`, links],
    ["crawl", `Crawl (${d.pages.length} pages)`, crawl],
    ["history", "History", history]];
  view.innerHTML = head + '<div class="tabs">' + tabs.map(([k, label]) =>
    `<button data-tab="${k}"${k === hostTab.tab ? ' class="active"' : ""}>${label}</button>`).join("") + "</div>" +
    tabs.map(([k, , body]) => `<div class="tabbody" data-tab="${k}"${k === hostTab.tab ? "" : " hidden"}>${body}</div>`).join("");
  view.querySelectorAll(".tabs button").forEach((b) => b.addEventListener("click", () => {
    hostTab.tab = b.dataset.tab;
    view.querySelectorAll(".tabs button").forEach((x) => x.classList.toggle("active", x === b));
    view.querySelectorAll(".tabbody").forEach((x) => { x.hidden = x.dataset.tab !== hostTab.tab; });
  }));
  const g = $("#hgraph");
  if (g) g.addEventListener("click", (e) => {
    e.preventDefault();
    graphState.stack = [{ level: "overview", label: "Communities" }, { level: "host", id: d.domain, label: d.title || d.domain }];
    location.hash = "#/graph";
  });
  paintColors(view);
  wireHostRows();
  wireWatchButtons();
}
function wireWatchButtons() {
  view.querySelectorAll(".watchbtn").forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true;
    try { await post("/api/watch/add", { kind: b.dataset.kind, value: b.dataset.value }); b.textContent = "watching ✔"; }
    catch (e) { b.textContent = "error: " + e.message; }
  }));
  const tagBtn = $("#tagBtn");
  if (tagBtn) tagBtn.addEventListener("click", async () => {
    tagBtn.disabled = true;
    try {
      const sel = $("#tagSel");
      const cat = sel.value === "skip" ? null : sel.value;
      await post("/api/tag", { domain: tagBtn.dataset.domain, category: cat || "skip" });
      tagBtn.textContent = "saved ✔";
      setTimeout(() => location.reload(), 400);
    } catch (e) { tagBtn.textContent = "error: " + e.message; tagBtn.disabled = false; }
  });
}

// ---------------------------------------------------------------- categories & languages
async function renderCategories() {
  const seq = renderSeq;
  const [d, langs] = await Promise.all([api("/api/categories"), api("/api/langs")]);
  if (stale(seq)) return;
  await categoryMeta();
  let html = pageHead("Categories & languages", "What the sites are about, decided from titles, homepage excerpts, " +
    "how other sites link to them and URL paths; clones and link neighbours fill the gaps. " +
    'Click a row to list its sites. <a href="#/evaluate">Evaluate</a> measures how often the categories are right.');
  if (!d.categorised) {
    html += '<div class="panel"><h2>No categories yet</h2><p>Run ' +
      '<span class="mono">python -m darkcrawl --triage</span> (safe while crawling), then reload.</p></div>';
  } else {
    const total = d.rows.reduce((a, r) => a + r.hosts, 0);
    const max = Math.max(1, ...d.rows.map((r) => r.hosts));
    html += `<div class="panel"><h2>Categories</h2><p class="meta">${fmtNum(total)} sites · triage of ${fmtTime(d.updated_at)} · ` +
      "the last four columns tell how each site was categorised.</p>" +
      '<table class="tbl"><thead><tr><th>Category</th><th>Sites</th><th></th>' +
      "<th>Keywords</th><th>Redirect</th><th>Clones</th><th>Neighbours</th></tr></thead><tbody>";
    for (const r of d.rows) {
      if (!r.hosts) continue;
      const m = r.methods || {};
      html += `<tr class="catrow" data-cat="${esc(r.key)}"><td><span class="swatch" data-color="${esc(r.color)}"></span> ${esc(r.label)}</td>` +
        `<td>${fmtNum(r.hosts)}</td>` +
        `<td><div class="bar"><div class="bar-fill" data-color="${esc(r.color)}" data-w="${(r.hosts / max * 100).toFixed(1)}"></div></div></td>` +
        `<td>${fmtNum(m.rules || 0)}</td><td>${fmtNum(m.redirect || 0)}</td><td>${fmtNum(m.clone || 0)}</td><td>${fmtNum(m.neighbours || 0)}</td></tr>`;
    }
    html += "</tbody></table></div>";
  }
  const lmax = Math.max(1, ...langs.rows.map((r) => r.hosts));
  html += `<div class="panel"><h2>Languages</h2><p class="meta">${fmtNum(langs.with_lang)} of ${fmtNum(langs.total_hosts)} ` +
    "sites have a detected language. Click a row to list its sites.</p>" +
    '<table class="tbl"><tbody>' + langs.rows.map((r) =>
      `<tr class="langrow" data-lang="${esc(r.lang)}"><td>${esc(r.lang)}</td><td>${fmtNum(r.hosts)}</td>` +
      `<td><div class="bar"><div class="bar-fill" data-w="${(r.hosts / lmax * 100).toFixed(1)}"></div></div></td></tr>`).join("") +
    "</tbody></table></div>";
  view.innerHTML = html;
  paintColors(view);
  view.querySelectorAll(".bar-fill").forEach((el) => { el.style.width = el.dataset.w + "%"; });
  wireCategoryRows();
  view.querySelectorAll(".langrow").forEach((tr) => tr.addEventListener("click", () => {
    if (tr.dataset.lang === "(unknown)") return;
    hostsState.lang = tr.dataset.lang; hostsState.page = 1; location.hash = "#/sites";
  }));
}

// ---------------------------------------------------------------- identifiers
const idState = { q: "", kind: "", sort: "hosts", page: 1 };
const idLink = (kind, value) => "#/identifiers/" + encodeURIComponent(kind + ":" + value);
async function renderIdentifiers(arg) {
  const seq = renderSeq;
  await categoryMeta();
  if (stale(seq)) return;
  const sorts = [["hosts", "most linked sites"], ["recent", "last seen"], ["first", "first seen"], ["value", "value"]];
  view.innerHTML = pageHead("Accounts &amp; wallets", "Every identifier found on a page — e-mail, XMPP/Jabber, " +
    "Telegram, Session, PGP key, Bitcoin, Monero, Ethereum, Tron — and the sites publishing it. Search ignores case, " +
    "spaces and a leading @; partial values work (e.g. the last 16 characters of a PGP fingerprint).") +
    '<div class="panel"><div class="controls">' +
    `<input id="iq" type="search" placeholder="Search an account, key or wallet…" value="${esc(idState.q)}">` +
    '<select id="ikind"></select>' +
    '<select id="isort">' + sorts.map(([k, t]) => `<option value="${k}"${k === idState.sort ? " selected" : ""}>${t}</option>`).join("") +
    '</select></div></div><div id="iddetail"></div><div id="idsucc"></div><div id="idtable"></div>';
  $("#iq").addEventListener("input", debounce((e) => { idState.q = e.target.value; idState.page = 1; loadIdentifiers(); }, 300));
  $("#ikind").addEventListener("change", (e) => { idState.kind = e.target.value; idState.page = 1; loadIdentifiers(); });
  $("#isort").addEventListener("change", (e) => { idState.sort = e.target.value; idState.page = 1; loadIdentifiers(); });
  if (arg && arg.includes(":")) {
    const i = arg.indexOf(":");
    await loadIdentifierDetail(arg.slice(0, i), arg.slice(i + 1));
  }
  await Promise.all([loadIdentifiers(), loadSuccessors()]);
}
async function loadIdentifiers() {
  const seq = renderSeq;
  const p = new URLSearchParams({ q: idState.q, kind: idState.kind, sort: idState.sort, page: idState.page, size: 50 });
  const d = await api("/api/identifiers?" + p);
  if (stale(seq) || !$("#idtable")) return;
  const sel = $("#ikind");
  if (sel && !sel.dataset.filled) {
    sel.innerHTML = '<option value="">All kinds</option>' + d.kinds.map((k) =>
      `<option value="${esc(k.kind)}"${k.kind === idState.kind ? " selected" : ""}>${esc(k.label)} (${fmtNum(k.count)})</option>`).join("");
    sel.dataset.filled = "1";
  }
  let html = `<div class="meta">${fmtNum(d.total)} identifier(s) · page ${d.page}</div>`;
  if (!d.rows.length) {
    html += '<div class="panel"><p class="meta">Nothing found. Identifiers are extracted from pages as they are crawled ' +
      "(run <span class=\"mono\">--refresh-roots</span> to re-fetch homepages crawled before extraction existed).</p></div>";
  } else {
    html += '<table class="tbl"><thead><tr><th>Kind</th><th>Value</th><th>Sites</th><th>Pages</th>' +
      "<th>First seen</th><th>Last seen</th></tr></thead><tbody>" + d.rows.map((r) =>
        `<tr class="idrow" data-kind="${esc(r.kind)}" data-value="${esc(r.value)}"><td>${esc(r.label)}</td>` +
        `<td class="mono">${esc(r.value)}${r.wallet ? `<div class="meta">${esc(r.wallet)}</div>` : ""}</td>` +
        `<td>${r.hosts > 1 ? `<b>${fmtNum(r.hosts)}</b>` : fmtNum(r.hosts)}</td><td>${fmtNum(r.pages)}</td>` +
        `<td>${fmtTime(r.first_seen)}</td><td>${fmtTime(r.last_seen)}</td></tr>`).join("") + "</tbody></table>";
    html += `<div class="pager"><button id="iprev"${d.page <= 1 ? " disabled" : ""}>← Prev</button>` +
      `<span class="meta">page ${d.page}</span><button id="inext"${d.page * d.size >= d.total ? " disabled" : ""}>Next →</button></div>`;
  }
  $("#idtable").innerHTML = html;
  const prev = $("#iprev"), next = $("#inext");
  if (prev) prev.addEventListener("click", () => { idState.page--; loadIdentifiers(); });
  if (next) next.addEventListener("click", () => { idState.page++; loadIdentifiers(); });
  view.querySelectorAll(".idrow").forEach((tr) => tr.addEventListener("click", () => {
    history.replaceState(null, "", idLink(tr.dataset.kind, tr.dataset.value));
    loadIdentifierDetail(tr.dataset.kind, tr.dataset.value);
  }));
}
// When each site published the identifier, on a shared time axis. Bar geometry
// is set through the CSSOM (data-l/data-w in %), as the CSP forbids inline styles.
function timelineHtml(hosts) {
  const lo = Math.min(...hosts.map((h) => h.first_seen)), hi = Math.max(...hosts.map((h) => h.last_seen));
  const span = Math.max(hi - lo, 1);
  const rows = hosts.slice().sort((a, b) => a.first_seen - b.first_seen).map((h) => {
    const l = (100 * (h.first_seen - lo)) / span, w = Math.max(0.8, (100 * (h.last_seen - h.first_seen)) / span);
    return `<div class="tlrow"><span class="tllabel mono" title="${esc(h.domain)}">${esc(h.domain.slice(0, 22))}…</span>` +
      `<span class="tltrack"><span class="tlbar" data-l="${Math.min(l, 99.2).toFixed(2)}" data-w="${w.toFixed(2)}" ` +
      `title="${esc(fmtTime(h.first_seen))} → ${esc(fmtTime(h.last_seen))}"></span></span></div>`;
  }).join("");
  return `<h3>Timeline</h3><div class="timeline">${rows}<div class="tlaxis"><span>${esc(fmtTime(lo))}</span>` +
    `<span>${esc(fmtTime(hi))}</span></div></div>`;
}
function placeTimeline(root) {
  root.querySelectorAll(".tlbar").forEach((b) => { b.style.left = b.dataset.l + "%"; b.style.width = b.dataset.w + "%"; });
}
async function loadSuccessors() {
  const seq = renderSeq;
  let d;
  try { d = await api("/api/successors"); } catch (e) { return; }
  if (stale(seq) || !$("#idsucc") || !d.rows.length) return;
  $("#idsucc").innerHTML = `<div class="panel"><h3>Moved to a new site (${fmtNum(d.total)})</h3>` +
    `<p class="meta">Identifiers that stopped appearing on one site and showed up on another at least ${esc(d.gap_days)} ` +
    "day(s) later — a relaunch on a new domain after an exit scam, seizure or ban. Link lists and mirrors are ignored.</p>" +
    '<table class="tbl"><thead><tr><th>Identifier</th><th>Old site</th><th>New site</th><th>Gap</th></tr></thead><tbody>' +
    d.rows.slice(0, 20).map((r) => `<tr><td>${esc(r.label)}<br><a class="mono" href="${idLink(r.kind, r.value)}">${esc(r.value)}</a></td>` +
      `<td><a class="mono" href="#/host/${encodeURIComponent(r.old)}">${esc(r.old)}</a><br><span class="meta">last ${esc(fmtTime(r.old_last_seen))}</span></td>` +
      `<td><a class="mono" href="#/host/${encodeURIComponent(r.new)}">${esc(r.new)}</a><br><span class="meta">first ${esc(fmtTime(r.new_first_seen))}</span></td>` +
      `<td>${esc(r.gap_days)} d</td></tr>`).join("") + "</tbody></table></div>";
}
async function loadIdentifierDetail(kind, value) {
  const seq = renderSeq;
  const box = $("#iddetail");
  let d;
  try { d = await api("/api/identifier?" + new URLSearchParams({ kind, value })); }
  catch (e) { if (box) box.innerHTML = `<div class="panel error">${esc(e.message)}</div>`; return; }
  if (stale(seq) || !$("#iddetail")) return;
  $("#iddetail").innerHTML = `<div class="panel"><h2>${esc(d.label)} <span class="mono">${esc(d.value)}</span></h2>` +
    (d.wallet ? `<p>${esc(d.wallet)}</p>` : "") +
    `<p>${esc(d.linking)}</p>` +
    (d.successions.length ? '<div class="panel warnbox"><b>Moved to a new site</b><ul>' + d.successions.map((x) =>
      `<li><a href="#/host/${encodeURIComponent(x.old)}" class="mono">${esc(x.old)}</a> (last seen ${esc(fmtTime(x.old_last_seen))}) → ` +
      `<a href="#/host/${encodeURIComponent(x.new)}" class="mono">${esc(x.new)}</a> (first seen ${esc(fmtTime(x.new_first_seen))}, ` +
      `${esc(x.gap_days)} days later)</li>`).join("") + "</ul></div>" : "") +
    `<div class="controls"><button class="watchbtn" data-kind="identifier" data-value="${esc(d.value)}">Watch this identifier</button></div>` +
    timelineHtml(d.hosts) +
    '<table class="tbl"><thead><tr><th>Site</th><th>Category</th><th>Operator</th><th>Mirror family</th>' +
    "<th>Pages</th><th>First seen</th><th>Last seen</th></tr></thead><tbody>" + d.hosts.map((h) =>
      `<tr class="hostrow" data-domain="${esc(h.domain)}"><td><span class="mono">${esc(h.domain)}</span><br>${esc(h.title)}</td>` +
      `<td>${catBadge(h.category)}</td><td>${h.operator != null ? "cluster " + esc(h.operator) : "—"}</td>` +
      `<td>${h.mirror_family != null ? "family " + esc(h.mirror_family) : "—"}</td><td>${fmtNum(h.pages)}</td>` +
      `<td>${fmtTime(h.first_seen)}</td><td>${fmtTime(h.last_seen)}</td></tr>`).join("") + "</tbody></table></div>";
  paintColors($("#iddetail"));
  placeTimeline($("#iddetail"));
  wireHostRows();
  wireWatchButtons();
  $("#iddetail").scrollIntoView({ block: "start" });
}

// ---------------------------------------------------------------- global search
const searchState = { category: "", page: 1 };
async function renderSearch(q) {
  const seq = renderSeq;
  await categoryMeta();
  if (stale(seq)) return;
  $("#globalq").value = q;
  const cats = Object.values(CATS);
  view.innerHTML = pageHead(`Search: <span class="mono">${esc(q)}</span>`, "Every word must match (the last one " +
    "as a prefix), in a site's address, title, page excerpt, the anchor text other sites use to link to it, or its " +
    "identifiers. Case and accents are ignored.") +
    '<div class="controls"><select id="scat"><option value="">All categories</option>' +
    cats.map((c) => `<option value="${esc(c.key)}"${c.key === searchState.category ? " selected" : ""}>${esc(c.label)}</option>`).join("") +
    '</select></div><div id="sids"></div><div id="sresults"><div class="loading">Searching…</div></div>';
  $("#scat").addEventListener("change", (e) => { searchState.category = e.target.value; searchState.page = 1; loadSearch(q); });
  await Promise.all([loadSearch(q), loadSearchIdentifiers(q)]);
}
async function loadSearchIdentifiers(q) {
  const seq = renderSeq;
  let d;
  try { d = await api("/api/identifiers?" + new URLSearchParams({ q, size: 8 })); } catch (e) { return; }
  if (stale(seq) || !$("#sids") || !d.rows.length) return;
  $("#sids").innerHTML = `<div class="panel"><h3>Accounts, keys & wallets (${fmtNum(d.total)})</h3>` +
    '<table class="tbl"><tbody>' + d.rows.map((r) =>
      `<tr><td>${esc(r.label)}</td><td class="mono"><a href="${idLink(r.kind, r.value)}">${esc(r.value)}</a></td>` +
      `<td>${fmtNum(r.hosts)} site(s)</td></tr>`).join("") + "</tbody></table>" +
    (d.total > d.rows.length ? `<p><a href="#/identifiers">All matching identifiers →</a></p>` : "") + "</div>";
}
async function loadSearch(q) {
  const seq = renderSeq;
  const d = await api("/api/search?" + new URLSearchParams({ q, category: searchState.category, page: searchState.page }));
  if (stale(seq) || !$("#sresults")) return;
  const st = d.status || {};
  if (!st.ready) {
    $("#sresults").innerHTML = '<div class="panel"><p class="meta">The search index is being built for the first time ' +
      "(about 10–30 s). Retry in a moment.</p></div>";
    return;
  }
  let html = `<div class="meta">${fmtNum(d.total)} site(s) · page ${d.page}` +
    (st.built_at ? ` · index built ${fmtTime(st.built_at)}${st.building ? " (refreshing…)" : ""}` : "") + "</div>";
  if (!d.rows.length) {
    html += '<div class="panel"><p class="meta">No site matches every word.</p></div>';
  } else {
    html += '<table class="tbl"><thead><tr><th>Site</th><th>Category</th><th>Matched in</th><th>Context</th></tr></thead><tbody>' +
      d.rows.map((r) => `<tr class="hostrow" data-domain="${esc(r.domain)}"><td><span class="mono">${esc(r.domain)}</span><br>${esc(r.title)}</td>` +
        `<td>${catBadge(r.category)}</td><td>${r.matched.map((m) => `<span class="badge">${esc(m)}</span>`).join(" ")}</td>` +
        `<td class="snippet">${r.hidden ? '<span class="meta">text hidden (suspected CSAM)</span>' : esc(r.snippet)}</td></tr>`).join("") +
      "</tbody></table>" +
      `<div class="pager"><button id="sprev"${d.page <= 1 ? " disabled" : ""}>← Prev</button><span class="meta">page ${d.page}</span>` +
      `<button id="snext"${d.page * 50 >= d.total ? " disabled" : ""}>Next →</button></div>`;
  }
  $("#sresults").innerHTML = html;
  paintColors($("#sresults"));
  wireHostRows();
  const prev = $("#sprev"), next = $("#snext");
  if (prev) prev.addEventListener("click", () => { searchState.page--; loadSearch(q); });
  if (next) next.addEventListener("click", () => { searchState.page++; loadSearch(q); });
}

// ---------------------------------------------------------------- watch
let showAcked = false;
async function renderWatch() {
  const seq = renderSeq;
  const w = await api("/api/watchlist" + (showAcked ? "?all=1" : ""));
  if (stale(seq)) return;
  await categoryMeta();
  const kinds = [["host", "host (onion address)"], ["identifier", "identifier (wallet, PGP fingerprint, contact)"],
    ["keyword", "keyword (title or excerpt)"], ["operator", "operator of a host (onion address)"]];
  let html = pageHead("Watchlist & alerts", "Sites, operators, identifiers or keywords you follow. Watched sites are " +
    "re-fetched every few hours while crawling, and each triage run raises an alert when something about them changes " +
    '(new site with the identifier, category change, offline…). Changes across all sites are on the <a href="#/overview">Overview</a>.') +
    '<div class="panel"><h2>Watchlist</h2><div class="controls">' +
    '<select id="wkind">' + kinds.map(([k, t]) => `<option value="${k}">${t}</option>`).join("") + "</select>" +
    '<input id="wvalue" type="search" placeholder="value"><input id="wnote" type="search" placeholder="note (optional)">' +
    '<button id="wadd">Add</button></div>';
  html += w.watches.length ? '<table class="tbl"><thead><tr><th>Kind</th><th>Value</th><th>Note</th><th></th></tr></thead><tbody>' +
    w.watches.map((x) => `<tr><td>${esc(x.kind)}</td><td class="mono">${x.kind === "host" || x.kind === "operator"
      ? `<a href="#/host/${encodeURIComponent(x.value)}">${esc(x.value)}</a>` : esc(x.value)}</td>` +
      `<td>${esc(x.note)}</td><td><button class="wdel" data-id="${x.id}">remove</button></td></tr>`).join("") + "</tbody></table>"
    : '<div class="meta">Nothing watched yet. Watched hosts are re-fetched every few hours while crawling; ' +
      "alerts are generated by each --triage run.</div>";
  html += "</div>";
  html += `<div class="panel"><h2>Alerts (${fmtNum(w.open_alerts)} open)</h2><div class="controls">` +
    '<button id="ackall">Acknowledge all</button>' +
    `<label class="chk"><input type="checkbox" id="showacked"${showAcked ? " checked" : ""}> show acknowledged</label></div>`;
  html += w.alerts.length ? '<table class="tbl"><thead><tr><th>When</th><th>Watch</th><th>Host</th><th>What</th><th></th></tr></thead><tbody>' +
    w.alerts.map((a) => `<tr><td>${fmtTime(a.created_at)}</td><td>${esc(a.watch.kind)} <span class="mono">${esc(a.watch.value)}</span></td>` +
      `<td class="mono"><a href="#/host/${encodeURIComponent(a.domain)}">${esc(a.domain)}</a></td><td>${esc(a.detail)}</td>` +
      `<td>${a.acknowledged_at ? "✔" : `<button class="ack" data-id="${a.id}">ack</button>`}</td></tr>`).join("") + "</tbody></table>"
    : '<div class="meta">No alerts.</div>';
  html += "</div>";
  view.innerHTML = html;
  paintColors(view);
  $("#wadd").addEventListener("click", async () => {
    try { await post("/api/watch/add", { kind: $("#wkind").value, value: $("#wvalue").value, note: $("#wnote").value }); renderWatch(); }
    catch (e) { alert(e.message); }
  });
  view.querySelectorAll(".wdel").forEach((b) => b.addEventListener("click", async () => {
    await post("/api/watch/remove", { id: Number(b.dataset.id) }); renderWatch(); }));
  view.querySelectorAll(".ack").forEach((b) => b.addEventListener("click", async () => {
    await post("/api/alerts/ack", { ids: [Number(b.dataset.id)] }); renderWatch(); }));
  $("#ackall").addEventListener("click", async () => { await post("/api/alerts/ack", {}); renderWatch(); });
  $("#showacked").addEventListener("change", (e) => { showAcked = e.target.checked; renderWatch(); });
}

// ---------------------------------------------------------------- evaluate
const pct = (x) => (x == null ? "—" : Math.round(x * 100) + "%");
const ci = (c) => (c ? ` <span class="meta">[${Math.round(c[0] * 100)}–${Math.round(c[1] * 100)}%]</span>` : "");
async function renderEvaluate() {
  const seq = renderSeq;
  const [next, m] = await Promise.all([api("/api/eval/next"), api("/api/eval/metrics")]);
  if (stale(seq)) return;
  await categoryMeta();
  let html = pageHead("Evaluate", "Label random sites by hand to measure how often the categories are right.") +
    '<div class="panel"><h2>What is this site?</h2><p class="meta">' +
    "Read the evidence and pick what the site really is. The prediction stays hidden until you answer, " +
    "so it cannot bias you. Hosts flagged as suspected CSAM are never shown here. " +
    "Labels are stored in analyst.sqlite.</p>";
  if (next.done) {
    html += "<p>Every host has been labelled.</p>";
  } else {
    html += `<h2 class="mono">${esc(next.domain)}</h2><div class="sub">${esc(next.title || "(no title)")}</div>` +
      (next.excerpt ? `<p class="excerpt">${esc(next.excerpt)}</p>` : '<p class="meta">No page excerpt stored yet.</p>') +
      (next.anchors.length ? '<div class="meta">How other sites link to it:</div><div class="chips">' +
        next.anchors.map((a) => `<span class="chip">${esc(a)}</span>`).join("") + "</div>" : "") +
      (next.paths.length ? '<div class="meta">Some of its URL paths:</div><div class="chips">' +
        next.paths.map((p) => `<span class="chip mono">${esc(p)}</span>`).join("") + "</div>" : "") +
      '<div class="meta">Its real category:</div><div class="chips" id="evbtns">' +
      Object.values(CATS).filter((c) => c.key !== "unknown").map((c) =>
        `<button class="evbtn" data-cat="${esc(c.key)}" data-color="${esc(c.color)}">${esc(c.label)}</button>`).join("") +
      '<button class="evbtn" data-cat="skip">Can\'t tell</button></div><div id="evresult"></div>';
  }
  html += "</div>";
  if (m.usable) {
    html += '<div class="cards">' + statCard("Labelled", fmtNum(m.labelled)) +
      statCard("Accuracy", pct(m.accuracy) + ci(m.accuracy_ci)) +
      statCard("Coverage", pct(m.coverage)) + statCard("Can't tell", fmtNum(m.skipped)) + "</div>";
    html += '<div class="panel"><h2>Per category</h2><p class="meta">Precision: of the hosts the triage puts in a category, ' +
      "how many really belong there. Recall: of the hosts that really belong to a category, how many it finds. " +
      "Brackets: 95% confidence interval (wide until you have labelled a few dozen per category).</p>" +
      '<table class="tbl"><thead><tr><th>Category</th><th>Predicted</th><th>Precision</th><th>Actual</th><th>Recall</th></tr></thead><tbody>' +
      m.per_category.map((r) => `<tr><td>${catBadge(r.category)}</td><td>${esc(r.predicted)}</td><td>${pct(r.precision)}${ci(r.precision_ci)}</td>` +
        `<td>${esc(r.actual)}</td><td>${pct(r.recall)}${ci(r.recall_ci)}</td></tr>`).join("") + "</tbody></table></div>";
    if (m.confusions.length) {
      html += '<div class="panel"><h2>Most common mistakes</h2><table class="tbl"><tbody>' +
        m.confusions.map((c) => `<tr><td>really ${catBadge(c.actual)}</td><td>predicted ${catBadge(c.predicted)}</td><td>${c.count}</td></tr>`).join("") +
        "</tbody></table></div>";
    }
  }
  view.innerHTML = html;
  paintColors(view);
  view.querySelectorAll(".evbtn").forEach((b) => b.addEventListener("click", async () => {
    view.querySelectorAll(".evbtn").forEach((x) => { x.disabled = true; });
    await post("/api/eval/label", { domain: next.domain, category: b.dataset.cat, predicted: next.predicted.category });
    const p = next.predicted;
    const right = b.dataset.cat === p.category;
    $("#evresult").innerHTML = `<p>${b.dataset.cat === "skip" ? "Skipped." : right ? "✔ The triage agreed." : "✘ The triage said otherwise."} ` +
      `Prediction: ${catBadge(p.category)} (${esc(p.method)}, ${pct(p.score)})</p>`;
    paintColors($("#evresult"));
    setTimeout(() => { if (!stale(seq)) renderEvaluate(); }, 1200);
  }));
}

// ---------------------------------------------------------------- operators
async function renderOperators() {
  const seq = renderSeq;
  const d = await api("/api/operators");
  if (stale(seq)) return;
  await categoryMeta();
  let html = pageHead("Operators", `${fmtNum(d.cluster_count)} cluster(s) of sites publishing the same wallet, PGP key ` +
    "or contact, so probably run by the same people. Link lists, forums, search engines, news and file archives " +
    "quote others' identifiers and are left out. Each identifier is detailed in " +
    '<a href="#/identifiers">Accounts &amp; wallets</a>.');
  if (!d.clusters.length) {
    html += '<div class="panel"><p class="meta">No clusters yet. Identifiers are extracted as pages are crawled; ' +
      'clusters are built by <span class="mono">python -m darkcrawl --triage</span>.</p></div>';
  }
  for (const c of d.clusters) {
    html += `<div class="panel compact"><h2>Cluster ${c.id} · ${esc(c.name)} · ${fmtNum(c.size)} sites ` +
      `<a class="meta" href="/report?host=${encodeURIComponent(c.hosts[0].domain)}&scope=operator">operator report</a></h2>` +
      '<div class="chips">' + c.shared.map((x) =>
        `<a class="chip" href="${idLink(x.kind || "", x.value)}">${esc(x.label)} <span class="mono">${esc(x.value.length > 28 ? x.value.slice(0, 27) + "…" : x.value)}</span> ×${x.hosts}</a>`).join("") + "</div>" +
      '<div class="chips">' + c.hosts.map((h) =>
        `<a class="chip" href="#/host/${encodeURIComponent(h.domain)}">${catBadge(h.category)} ${esc(h.title || h.domain)}</a>`).join("") + "</div></div>";
  }
  view.innerHTML = html;
  paintColors(view);
}

// ---------------------------------------------------------------- copies & phishing
async function renderCopies() {
  const seq = renderSeq;
  const [d, clusters] = await Promise.all([api("/api/operators"), api("/api/clones")]);
  if (stale(seq)) return;
  await categoryMeta();
  const counts = d.flag_counts || {};
  const by = (flag) => d.flags.filter((f) => f.flag === flag);
  const flagTable = (rows) => '<table class="tbl"><thead><tr><th>Site</th><th>Copies</th><th>Why</th><th>Score</th></tr></thead><tbody>' +
    rows.map((f) => `<tr class="hostrow" data-domain="${esc(f.domain)}"><td><span class="mono">${esc(f.domain)}</span><br>${esc(f.title)}</td>` +
      `<td><a class="mono" href="#/host/${encodeURIComponent(f.related || "")}">${esc(f.related || "")}</a><br>${esc(f.related_title)}</td>` +
      `<td>${esc(f.detail)}</td><td>${Math.round(f.score * 100)}%</td></tr>`).join("") + "</tbody></table>";
  const section = (flag, title, desc, empty) => {
    const rows = by(flag);
    return `<div class="panel"><h2>${title} (${fmtNum(counts[flag] || rows.length)})</h2><p class="meta">${desc}</p>` +
      (rows.length ? flagTable(rows) : `<div class="meta">${empty}</div>`) + "</div>";
  };
  let html = pageHead("Copies & phishing", "Sites imitating or duplicating others: suspected phishing first, then " +
    "copies whose intent is unclear, mirrors run by the same people, and byte-identical clones.");
  html += section("phishing_suspected", "Suspected phishing copies", "Same title as a well-linked site but a different " +
    "wallet / PGP key, or near-identical content with very few inbound links.", "None detected.");
  html += section("copy_of", "Unverified copies", "Same title as a well-linked site and few inbound links, but no " +
    "wallet / PGP evidence yet: phishing, or the same operator running several shops.", "None.");
  html += section("mirror_of", "Mirrors of known sites", "Identical or near-identical to a well-linked site and sharing " +
    "its identifiers: the same operator's mirror.", "None detected.");
  html += `<div class="panel"><h2>Byte-identical clones (${fmtNum(clusters.length)} groups)</h2>` +
    '<p class="meta">Sites serving exactly the same non-trivial page (content hash).</p>' +
    (clusters.length ? clusters.slice(0, 200).map((c) =>
      '<div class="clone-head">' +
      `<span class="badge clone">group ${c.group}</span> <b>${c.copies} copies</b> · ${fmtNum(c.bytes)} bytes</div>` +
      '<div class="chips">' + c.members.map((m) =>
        `<a class="chip" href="#/host/${encodeURIComponent(m.domain)}">${esc(m.title || m.domain)}</a>`).join("") + "</div>").join("")
      : '<div class="meta">None yet.</div>') + "</div>";
  view.innerHTML = html;
  paintColors(view);
  wireHostRows();
}

// ---------------------------------------------------------------- activity
function fmtDur(s) {
  if (s == null) return "—";
  s = Math.round(s);
  if (s < 60) return s + "s";
  const m = Math.floor(s / 60), h = Math.floor(m / 60);
  return h > 0 ? h + "h " + (m % 60) + "m" : m + "m " + (s % 60) + "s";
}
function shortTime(t) {
  const d = new Date(t * 1000);
  return (d.getMonth() + 1) + "/" + d.getDate() + " " +
    String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
}
function bucketLabel(b) {
  return b < 3600 ? (b / 60) + " min" : b < 86400 ? (b / 3600) + " h" : (b / 86400) + " day";
}
function statCard(k, v) {
  return `<div class="card"><div class="card-num">${v}</div><div class="card-label">${k}</div></div>`;
}
function runsTable(runs) {
  let h = '<table class="tbl"><thead><tr><th>Run</th><th>Started</th><th>Duration</th>' +
    "<th>Attempts</th><th>Light</th><th>Browser</th><th>OK</th><th>Fail</th><th></th></tr></thead><tbody>";
  for (const r of runs) {
    h += `<tr class="runrow" data-run="${r.id}"><td>#${r.id}</td><td>${fmtTime(r.started)}</td>` +
      `<td>${r.duration != null ? fmtDur(r.duration) : "…"}</td>` +
      `<td>${r.attempts}</td><td>${r.light}</td><td>${r.browser}</td>` +
      `<td>${r.ok}</td><td>${r.attempts - r.ok}</td>` +
      `<td>${r.running ? '<span class="badge warn">running</span>' : '<span class="badge ok">done</span>'}</td></tr>`;
  }
  return h + "</tbody></table>";
}
function errorBars(errors) {
  if (!errors.length) return '<div class="meta">No errors recorded.</div>';
  const max = Math.max(...errors.map((e) => e.n));
  let h = '<table class="tbl"><tbody>';
  for (const e of errors) {
    h += `<tr><td>${esc(e.error)}</td><td>${fmtNum(e.n)}</td>` +
      `<td><div class="bar"><div class="bar-fill" data-w="${(e.n / max * 100).toFixed(1)}"></div></div></td></tr>`;
  }
  return h + "</tbody></table>";
}
async function renderActivity() {
  const seq = renderSeq;
  const [runs, act, growth, errors] = await Promise.all([
    api("/api/runs"), api("/api/activity"), api("/api/growth"), api("/api/errors")]);
  if (stale(seq)) return;
  const s = act.summary || {};
  const rate = s.attempts ? Math.round(100 * s.ok / s.attempts) : 0;
  let html = pageHead("Activity & runs", "What the crawler has been doing: fetches over time, discovery of new sites, " +
    "each crawl run and the most common errors.") + '<div class="cards">' +
    statCard("Runs", runs.length) +
    statCard("Attempts", fmtNum(s.attempts)) +
    statCard("Success rate", rate + "%") +
    statCard("Light / browser", fmtNum(s.light) + " / " + fmtNum(s.browser)) +
    statCard("Avg fetch", s.avg_dur != null ? s.avg_dur + "s" : "—") + "</div>";
  html += '<div class="panel"><h2>Fetch activity over time</h2><div id="act-chart"></div>' +
    `<div class="meta">stacked: light (blue) + browser (amber) · shaded bands = runs · ${bucketLabel(act.bucket)} buckets</div></div>`;
  html += '<div class="panel"><h2>Discovery velocity (new hosts per bucket)</h2><div id="velocity"></div>' +
    `<div class="meta">${bucketLabel(act.bucket)} buckets</div></div>`;
  html += '<div class="cols">' +
    '<div class="panel"><h2>Hosts discovered (cumulative)</h2><div id="growth-hosts"></div></div>' +
    '<div class="panel"><h2>Links discovered (cumulative)</h2><div id="growth-links"></div></div></div>';
  html += `<div class="panel"><h2>Runs (${runs.length}) — click a row for detail</h2>${runsTable(runs)}</div>`;
  html += '<div class="panel"><h2>Top errors</h2>' + errorBars(errors) + "</div>";
  view.innerHTML = html;
  drawActivityChart($("#act-chart"), act.rows, runs);
  drawTimeBars($("#velocity"), growth.hosts.map((p) => ({ t: p.t, hosts: p.n })),
    [{ key: "hosts", color: "#2ecc71", label: "new hosts" }]);
  drawGrowth($("#growth-hosts"), growth.hosts, "#4f8cff");
  drawGrowth($("#growth-links"), growth.links, "#2ecc71");
  view.querySelectorAll(".bar-fill").forEach((el) => { el.style.width = el.dataset.w + "%"; });
  view.querySelectorAll(".runrow").forEach((tr) =>
    tr.addEventListener("click", () => { location.hash = "#/run/" + tr.dataset.run; }));
}

// ---------------------------------------------------------------- run detail
function runPagesTable(pages) {
  if (!pages.length) return '<div class="meta">No pages.</div>';
  let h = '<table class="tbl"><thead><tr><th>Host</th><th>Path</th><th>Attempts</th><th>OK</th></tr></thead><tbody>';
  for (const p of pages) {
    h += `<tr class="hostrow" data-domain="${esc(p.domain)}"><td class="mono">${esc(p.domain)}</td><td class="mono">${esc(p.path)}</td><td>${p.attempts}</td><td>${p.ok}</td></tr>`;
  }
  return h + "</tbody></table>";
}
function runAttemptsTable(rows) {
  if (!rows.length) return '<div class="meta">No attempts.</div>';
  let h = '<table class="tbl"><thead><tr><th>When</th><th>Host</th><th>Tier</th><th>Status</th><th>Error</th><th>Dur</th></tr></thead><tbody>';
  for (const a of rows) {
    h += `<tr><td>${fmtTime(a.at)}</td><td class="mono">${esc(a.domain)}</td><td>${esc(a.source)}</td><td>${a.status == null ? "—" : a.status}</td><td>${esc(a.error)}</td><td>${a.duration != null ? a.duration.toFixed(1) + "s" : "—"}</td></tr>`;
  }
  return h + "</tbody></table>";
}
async function renderRun(id) {
  const seq = renderSeq;
  const d = await api("/api/run?id=" + encodeURIComponent(id));
  if (stale(seq)) return;
  const s = d.summary, r = d.run;
  let html = '<div class="hosthead"><h1>Run #' + r.id + "</h1>" +
    `<div class="sub">${fmtTime(r.started)} → ${r.finished ? fmtTime(r.finished) : "running"} · ${fmtDur(r.duration)}</div>` +
    '<div class="badges">' +
    `<span class="badge">${s.attempts} attempts</span><span class="badge ok">${s.ok} ok</span>` +
    `<span class="badge bad">${s.fail} fail</span>` +
    `<span class="badge">light ${s.light} / browser ${s.browser}</span>` +
    `<span class="badge">avg ${s.avg_dur != null ? s.avg_dur + "s" : "—"}</span>` +
    `<span class="badge">max ${s.max_dur != null ? s.max_dur + "s" : "—"}</span></div></div>`;
  html += '<div class="cols"><div class="panel"><h2>Errors</h2>' + errorBars(d.errors) + "</div>" +
    '<div class="panel"><h2>Top pages touched</h2>' + runPagesTable(d.pages) + "</div></div>";
  html += '<div class="panel"><h2>Recent attempts</h2>' + runAttemptsTable(d.attempts) + "</div>";
  html += '<div class="meta"><a href="#/activity">← Back to Activity</a></div>';
  view.innerHTML = html;
  view.querySelectorAll(".bar-fill").forEach((el) => { el.style.width = el.dataset.w + "%"; });
  wireHostRows();
}

// ---------------------------------------------------------------- fetch health helpers
function distBars(dist) {
  const max = Math.max(1, ...dist.map((b) => b.n));
  let h = '<table class="tbl"><tbody>';
  for (const b of dist) h += `<tr><td>${esc(b.label)}</td><td>${fmtNum(b.n)}</td><td><div class="bar"><div class="bar-fill" data-w="${(b.n / max * 100).toFixed(1)}"></div></div></td></tr>`;
  return h + "</tbody></table>";
}
function slowHostsTable(rows) {
  if (!rows.length) return '<div class="meta">No data.</div>';
  let h = '<table class="tbl"><thead><tr><th>Host</th><th>Avg</th><th>Fetches</th></tr></thead><tbody>';
  for (const r of rows) h += `<tr class="hostrow" data-domain="${esc(r.domain)}"><td class="mono">${esc(r.domain)}</td><td>${r.avg}s</td><td>${r.n}</td></tr>`;
  return h + "</tbody></table>";
}
// ---------------------------------------------------------------- health
function failingTable(rows) {
  if (!rows.length) return '<div class="meta">No failing hosts.</div>';
  let h = '<table class="tbl"><thead><tr><th>Host</th><th>Failures</th><th>Retry at</th><th>Last seen</th></tr></thead><tbody>';
  for (const r of rows) h += `<tr class="hostrow" data-domain="${esc(r.domain)}"><td class="mono">${esc(r.domain)}</td><td>${r.failures}</td><td>${fmtTime(r.next_retry_at)}</td><td>${fmtTime(r.last_seen)}</td></tr>`;
  return h + "</tbody></table>";
}
function backoffTable(rows, now) {
  if (!rows.length) return '<div class="meta">No active backoffs.</div>';
  let h = '<table class="tbl"><thead><tr><th>Host</th><th>Failures</th><th>Retry in</th></tr></thead><tbody>';
  for (const r of rows) h += `<tr class="hostrow" data-domain="${esc(r.domain)}"><td class="mono">${esc(r.domain)}</td><td>${r.failures}</td><td>${fmtDur(Math.max(0, r.next_retry_at - now))}</td></tr>`;
  return h + "</tbody></table>";
}
function torTable(tor) {
  const live = tor.live && tor.live.instances ? tor.live.instances : [];
  const rows = tor.instances || [];
  if (!live.length && !rows.length) return '<div class="meta">No managed Tor instances recorded.</div>';
  let h = "";
  if (live.length) {
    h += '<table class="tbl"><thead><tr><th>Instance</th><th>Transport</th><th>Health</th><th>SOCKS</th></tr></thead><tbody>';
    for (const i of live) h += `<tr><td class="mono">${esc(i.label)}</td><td>${esc(i.transport || "direct")}</td><td>${i.healthy ? "ok" : "down"}</td><td class="mono">${i.socks_port}</td></tr>`;
    h += "</tbody></table>";
  }
  if (rows.length) {
    h += '<table class="tbl"><thead><tr><th>Instance (24h)</th><th>Attempts</th><th>Success</th><th>Avg</th><th>≥30s</th></tr></thead><tbody>';
    for (const r of rows) h += `<tr><td class="mono">${esc(r.instance)} <span class="meta">${esc(r.transport || "")}</span></td><td>${fmtNum(r.attempts)}</td><td>${r.success}%</td><td>${r.avg_duration != null ? r.avg_duration + "s" : "—"}</td><td>${fmtNum(r.slow)}</td></tr>`;
    h += "</tbody></table>";
  }
  return h;
}
async function renderHealth() {
  const seq = renderSeq;
  const [d, lat, tor] = await Promise.all([api("/api/health"), api("/api/latency"), api("/api/tor")]);
  if (stale(seq)) return;
  const st = d.states || {}, t = lat.tiers || {};
  let html = pageHead("Fetch health", "Is fetching working, and how fast? Success and speed over time, then the " +
    "sites that keep failing or are slow. Network failures are retried several times before a site counts as unreachable.");
  html += '<div class="cards">' +
    statCard("Sites with failures", fmtNum(d.failing_count)) +
    statCard("Sites in backoff", fmtNum(d.backoff_count)) +
    statCard("Failed pages", fmtNum(st.failed)) +
    statCard("Light fetch avg", t.light && t.light.avg != null ? t.light.avg + "s" : "—") +
    statCard("Browser fetch avg", t.browser && t.browser.avg != null ? t.browser.avg + "s" : "—") + "</div>";
  html += '<div class="cols"><div class="panel"><h2>Success rate over time</h2><div id="health-rate"></div>' +
    `<div class="meta">% of attempts with no error · ${bucketLabel(d.bucket)} buckets</div></div>` +
    '<div class="panel"><h2>Average fetch duration over time</h2><div id="lat-time"></div>' +
    `<div class="meta">seconds · ${bucketLabel(lat.bucket)} buckets</div></div></div>`;
  html += '<div class="cols"><div class="panel"><h2>Failing sites</h2>' + failingTable(d.failing) + "</div>" +
    '<div class="panel"><h2>Active backoffs</h2>' + backoffTable(d.backoffs, d.now) + "</div></div>";
  html += '<div class="cols"><div class="panel"><h2>Duration distribution</h2>' + distBars(lat.distribution) + "</div>" +
    '<div class="panel"><h2>Slowest sites (avg, ≥2 fetches)</h2>' + slowHostsTable(lat.slow_hosts) + "</div></div>";
  html += '<div class="panel"><h2>Tor instances</h2>' + torTable(tor) +
    '<div class="meta">Live pool from tor_status.json; 24 h figures from fetch_attempts with a known instance.</div></div>';
  view.innerHTML = html;
  drawLineChart($("#health-rate"), d.success_trend.map((p) => ({ t: p.t, v: p.rate })), "#2ecc71",
    { w: 430, h: 160, maxY: 100, yFmt: (v) => Math.round(v) + "%", tip: (p) => p.v + "% success" });
  drawLineChart($("#lat-time"), lat.over_time.map((p) => ({ t: p.t, v: p.avg })), "#f39c12",
    { w: 430, h: 160, yFmt: (v) => v.toFixed(1) + "s", tip: (p) => "avg " + p.v + "s" });
  view.querySelectorAll(".bar-fill").forEach((el) => { el.style.width = el.dataset.w + "%"; });
  wireHostRows();
}

// ---------------------------------------------------------------- captchas
function kindBars(kinds) {
  if (!kinds.length) return '<div class="meta">No CAPTCHAs detected.</div>';
  const max = Math.max(...kinds.map((k) => k.n));
  let h = '<table class="tbl"><tbody>';
  for (const k of kinds) h += `<tr><td>${esc(k.kind)}</td><td>${fmtNum(k.n)}</td><td><div class="bar"><div class="bar-fill" data-w="${(k.n / max * 100).toFixed(1)}"></div></div></td></tr>`;
  return h + "</tbody></table>";
}
function capHostsTable(rows) {
  if (!rows.length) return '<div class="meta">None.</div>';
  let h = '<table class="tbl"><thead><tr><th>Host</th><th>Detections</th></tr></thead><tbody>';
  for (const r of rows) h += `<tr class="hostrow" data-domain="${esc(r.domain)}"><td class="mono">${esc(r.domain)}</td><td>${r.n}</td></tr>`;
  return h + "</tbody></table>";
}
async function renderCaptchas() {
  const seq = renderSeq;
  const d = await api("/api/captchas");
  if (stale(seq)) return;
  const kinds = d.kinds || [];
  const colors = ["#f39c12", "#e74c3c", "#9b59b6", "#4f8cff", "#2ecc71", "#e67e22", "#1abc9c", "#95a5a6"];
  const series = kinds.map((k, i) => ({ key: k.kind, color: colors[i % colors.length], label: k.kind }));
  const rows = d.trend.map((r) => { const o = { t: r.t }; kinds.forEach((k) => { o[k.kind] = r.counts[k.kind] || 0; }); return o; });
  let html = pageHead("CAPTCHAs", "Pages that answered with a challenge instead of content. Proof-of-work challenges " +
    "(Anubis, Cloudflare) are solved by the browser; image and text CAPTCHAs are only recorded, never solved.") +
    '<div class="cards">' +
    statCard("Detections", fmtNum(d.total)) +
    statCard("Kinds", kinds.length) +
    statCard("Light / browser", (d.tiers.light || 0) + " / " + (d.tiers.browser || 0)) + "</div>";
  html += '<div class="panel"><h2>CAPTCHA detections over time</h2><div id="cap-trend"></div>' +
    `<div class="meta">stacked by kind · ${bucketLabel(d.bucket)} buckets</div></div>`;
  html += '<div class="cols"><div class="panel"><h2>By kind</h2>' + kindBars(kinds) + "</div>" +
    '<div class="panel"><h2>Most affected hosts</h2>' + capHostsTable(d.hosts) + "</div></div>";
  view.innerHTML = html;
  drawTimeBars($("#cap-trend"), rows, series, {});
  view.querySelectorAll(".bar-fill").forEach((el) => { el.style.width = el.dataset.w + "%"; });
  wireHostRows();
}
function wireHostRows() {
  view.querySelectorAll(".hostrow").forEach((tr) =>
    tr.addEventListener("click", () => { location.hash = "#/host/" + encodeURIComponent(tr.dataset.domain); }));
}

// ---- tiny self-contained SVG charts (no library, CSP-safe) ----
const SVGNS = "http://www.w3.org/2000/svg";
function svgEl(tag, attrs, parent) {
  const e = document.createElementNS(SVGNS, tag);
  for (const k in attrs) e.setAttribute(k, attrs[k]);
  if (parent) parent.appendChild(e);
  return e;
}
let chartTip = null;
function moveChartTip(e) {
  if (!chartTip) { chartTip = document.createElement("div"); chartTip.id = "charttip"; document.body.appendChild(chartTip); }
  chartTip.style.left = (e.clientX + 14) + "px";
  chartTip.style.top = (e.clientY + 14) + "px";
}
function showChartTip(e, text) { moveChartTip(e); chartTip.textContent = text; chartTip.style.display = "block"; }
function hideChartTip() { if (chartTip) chartTip.style.display = "none"; }

// Stacked time-bar chart; series=[{key,color,label}], opts.runs draws run bands.
function drawTimeBars(el, rows, series, opts = {}) {
  if (!rows.length) { el.innerHTML = '<div class="meta">No data.</div>'; return; }
  const W = 900, H = 240, m = { l: 46, r: 12, t: 14, b: 30 };
  const pw = W - m.l - m.r, ph = H - m.t - m.b;
  const totals = rows.map((r) => series.reduce((a, s) => a + (r[s.key] || 0), 0));
  const max = Math.max(1, ...totals);
  const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, width: "100%" });
  // Buckets with no data are absent from rows: position by time, not by index.
  let step = Infinity;
  for (let i = 1; i < rows.length; i++) step = Math.min(step, rows[i].t - rows[i - 1].t);
  if (!isFinite(step) || step <= 0) step = 1;
  const t0 = rows[0].t, t1 = rows[rows.length - 1].t + step, span = t1 - t0;
  const X = (t) => m.l + pw * (t - t0) / span;
  if (opts.runs) opts.runs.forEach((r, i) => {
    const a = X(Math.max(r.started, t0)), b = X(Math.min(r.finished || t1, t1));
    if (b > a) svgEl("rect", { x: a, y: m.t, width: b - a, height: ph, fill: "#4f8cff", opacity: i % 2 ? 0.05 : 0.10 }, svg);
  });
  for (let i = 0; i <= 4; i++) {
    const y = m.t + ph - ph * i / 4;
    svgEl("line", { x1: m.l, y1: y, x2: W - m.r, y2: y, stroke: "#263041" }, svg);
    svgEl("text", { x: m.l - 6, y: y + 4, "text-anchor": "end", fill: "#8b98a9", "font-size": 10 }, svg)
      .textContent = fmtNum(Math.round(max * i / 4));
  }
  const bw = pw * step / span;
  rows.forEach((r, i) => {
    const x = X(r.t) + bw * 0.15, w = bw * 0.7;
    let y = m.t + ph;
    series.forEach((s) => {
      const h = ph * (r[s.key] || 0) / max; y -= h;
      if (h > 0) svgEl("rect", { x, y, width: w, height: h, fill: s.color }, svg);
    });
    const hit = svgEl("rect", { x: X(r.t), y: m.t, width: bw, height: ph, fill: "transparent" }, svg);
    const tip = shortTime(r.t) + "\n" + series.map((s) => s.label + "=" + (r[s.key] || 0)).join("  ") + "\ntotal=" + totals[i];
    hit.addEventListener("pointerenter", (e) => showChartTip(e, tip));
    hit.addEventListener("pointermove", moveChartTip);
    hit.addEventListener("pointerleave", hideChartTip);
  });
  const every = Math.ceil(rows.length / 6);
  rows.forEach((r, i) => {
    if (i % every === 0) svgEl("text", { x: X(r.t) + bw / 2, y: H - 8, "text-anchor": "middle", fill: "#8b98a9", "font-size": 10 }, svg)
      .textContent = shortTime(r.t);
  });
  el.appendChild(svg);
}
function drawActivityChart(el, rows, runs) {
  drawTimeBars(el, rows, [
    { key: "light", color: "#4f8cff", label: "light" },
    { key: "browser", color: "#f39c12", label: "browser" }], { runs });
}
// Single-series line chart; pts=[{t,v}], opts {w,h,maxY,yFmt,tip}.
function drawLineChart(el, pts, color, opts = {}) {
  if (!pts.length) { el.innerHTML = '<div class="meta">No data.</div>'; return; }
  const W = opts.w || 900, H = opts.h || 220, m = { l: 52, r: 12, t: 16, b: 26 };
  const pw = W - m.l - m.r, ph = H - m.t - m.b;
  const max = opts.maxY || Math.max(1, ...pts.map((p) => p.v));
  const t0 = pts[0].t, t1 = pts[pts.length - 1].t, span = Math.max(1, t1 - t0);
  const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, width: "100%" });
  const yFmt = opts.yFmt || ((v) => fmtNum(Math.round(v)));
  for (let i = 0; i <= 3; i++) {
    const y = m.t + ph - ph * i / 3;
    svgEl("line", { x1: m.l, y1: y, x2: W - m.r, y2: y, stroke: "#263041" }, svg);
    svgEl("text", { x: m.l - 6, y: y + 4, "text-anchor": "end", fill: "#8b98a9", "font-size": 10 }, svg)
      .textContent = yFmt(max * i / 3);
  }
  const X = (t) => m.l + pw * (t - t0) / span, Y = (v) => m.t + ph - ph * v / max;
  let d = "M" + X(pts[0].t) + " " + Y(pts[0].v);
  for (let i = 1; i < pts.length; i++) d += " L" + X(pts[i].t) + " " + Y(pts[i].v);
  svgEl("path", { d: d + ` L${X(t1)} ${m.t + ph} L${X(t0)} ${m.t + ph} Z`, fill: color, opacity: 0.15 }, svg);
  svgEl("path", { d, fill: "none", stroke: color, "stroke-width": 2 }, svg);
  pts.forEach((p) => {
    const c = svgEl("circle", { cx: X(p.t), cy: Y(p.v), r: 3, fill: color }, svg);
    c.addEventListener("pointerenter", (e) => showChartTip(e, shortTime(p.t) + "\n" + (opts.tip ? opts.tip(p) : yFmt(p.v))));
    c.addEventListener("pointermove", moveChartTip);
    c.addEventListener("pointerleave", hideChartTip);
  });
  svgEl("text", { x: W - m.r, y: m.t + 2, "text-anchor": "end", fill: color, "font-size": 12, "font-weight": "bold" }, svg)
    .textContent = yFmt(pts[pts.length - 1].v);
  svgEl("text", { x: m.l, y: H - 6, fill: "#8b98a9", "font-size": 10 }, svg).textContent = shortTime(t0);
  svgEl("text", { x: W - m.r, y: H - 6, "text-anchor": "end", fill: "#8b98a9", "font-size": 10 }, svg).textContent = shortTime(t1);
  el.appendChild(svg);
}
function drawGrowth(el, points, color, opts = {}) {
  let cum = 0;
  drawLineChart(el, points.map((p) => ({ t: p.t, v: (cum += p.n) })), color, { w: 430, h: 200, ...opts });
}

// ---------------------------------------------------------------- graph
// Community drill-down over a server-side snapshot of the host graph:
// communities -> hosts of one community -> one host and its neighbours.
// Rendered with force-graph (canvas); payloads are capped server-side.
// The ~1.5 MB of graph libraries are lazy-loaded on first use of this view.
// three.min.js must load before force-graph-3d: app.js uses THREE directly
// (CanvasTexture/Sprite) and force-graph-3d expects it as a peer global.
const GRAPH_LIBS = ["/static/force-graph.min.js", "/static/three.min.js",
  "/static/force-graph-3d.min.js"];
let graphLibsPromise = null;
function loadGraphLibs() {
  if (window.ForceGraph && window.ForceGraph3D && window.THREE) return Promise.resolve();
  if (!graphLibsPromise) {
    graphLibsPromise = (async () => {
      for (const src of GRAPH_LIBS) {
        await new Promise((res, rej) => {
          const s = document.createElement("script");
          s.src = src;
          s.onload = res;
          s.onerror = () => rej(new Error("cannot load " + src));
          document.head.appendChild(s);
        });
      }
    })();
  }
  return graphLibsPromise;
}
const PALETTE = ["#4f8cff", "#2ecc71", "#e74c3c", "#f39c12", "#9b59b6", "#1abc9c", "#e67e22",
  "#e91e63", "#00bcd4", "#8bc34a", "#ff5722", "#3f51b5", "#cddc39", "#009688",
  "#ffc107", "#795548", "#673ab7", "#03a9f4", "#ff9800", "#607d8b"];
const communityColor = (c) => (c >= 0 ? PALETTE[c % PALETTE.length] : "#9e9e9e");
const graphState = {
  stack: [{ level: "overview", label: "Communities" }],
  top: 300, minw: 2, links: 4000, color: "health", cat: "", mode: "2d",
};
// Old -> new hosts (first seen): indigo -> teal -> yellow, as hex so fadeColor works.
function ageColor(t) {
  const stops = [[63, 81, 181], [0, 150, 136], [255, 235, 59]];
  const x = Math.max(0, Math.min(1, t)) * (stops.length - 1), i = Math.min(stops.length - 2, Math.floor(x)), f = x - i;
  const c = stops[i].map((v, k) => Math.round(v + (stops[i + 1][k] - v) * f));
  return "#" + c.map((v) => v.toString(16).padStart(2, "0")).join("");
}
let activeGraph = null, activeGraphResize = null, graphCentre = null;

// ---- 3D "space" view: each host is a planet ---------------------------------
// Sprites with a canvas-painted texture (glow + shaded sphere + markings), so no
// external images are needed and img-src stays 'self' data:. Textures are cached
// per quantised colour + ring set, so the "first seen" gradient cannot explode it.
function shade(hex, amt) {
  const m = /^#?([0-9a-f]{6})$/i.exec(String(hex || ""));
  if (!m) return "#9e9e9e";
  const v = parseInt(m[1], 16);
  const ch = (x) => Math.max(0, Math.min(255, x + amt)).toString(16).padStart(2, "0");
  return "#" + ch((v >> 16) & 255) + ch((v >> 8) & 255) + ch(v & 255);
}
function qColor(hex) {  // quantise to 16-step channels: bounds the texture cache
  const m = /^#?([0-9a-f]{6})$/i.exec(String(hex || ""));
  if (!m) return "#9e9e9e";
  const v = parseInt(m[1], 16);
  return "#" + [16, 8, 0].map((s) => (Math.round(((v >> s) & 255) / 17) * 17).toString(16).padStart(2, "0")).join("");
}
const planetTexCache = new Map();
function planetTexture(fill, ring) {
  const key = qColor(fill) + "|" + (ring || "");
  let tex = planetTexCache.get(key);
  if (tex) return tex;
  const s = 96, cv = document.createElement("canvas");
  cv.width = cv.height = s;
  const c = cv.getContext("2d");
  let g = c.createRadialGradient(s / 2, s / 2, s * 0.1, s / 2, s / 2, s / 2);  // glow
  g.addColorStop(0, fadeColor(fill, 0.45));
  g.addColorStop(1, "rgba(0,0,0,0)");
  c.fillStyle = g;
  c.fillRect(0, 0, s, s);
  g = c.createRadialGradient(s * 0.40, s * 0.38, s * 0.05, s / 2, s / 2, s * 0.40);  // body
  g.addColorStop(0, shade(fill, 70));
  g.addColorStop(0.6, fill);
  g.addColorStop(1, shade(fill, -95));
  c.beginPath();
  c.arc(s / 2, s / 2, s * 0.40, 0, 2 * Math.PI);
  c.fillStyle = g;
  c.fill();
  c.fillStyle = "rgba(0,0,0,0.18)";  // a couple of maria, so planets are not plain balls
  c.beginPath(); c.arc(s * 0.42, s * 0.55, s * 0.09, 0, 2 * Math.PI); c.fill();
  c.beginPath(); c.arc(s * 0.60, s * 0.40, s * 0.06, 0, 2 * Math.PI); c.fill();
  if (ring.includes("p")) {  // suspected phishing copy: red ring
    c.beginPath(); c.arc(s / 2, s / 2, s * 0.47, 0, 2 * Math.PI);
    c.strokeStyle = "#ff1744"; c.lineWidth = 3; c.stroke();
  }
  if (ring.includes("c")) {  // centre host: white ring
    c.beginPath(); c.arc(s / 2, s / 2, s * 0.47, 0, 2 * Math.PI);
    c.strokeStyle = "#ffffff"; c.lineWidth = 2.5; c.stroke();
  }
  const op = /o(\d+)/.exec(ring);
  if (op) {  // operator cluster: dashed ring in the cluster colour
    c.beginPath(); c.arc(s / 2, s / 2, s * 0.47, 0, 2 * Math.PI);
    c.setLineDash([5, 3]);
    c.strokeStyle = communityColor(Number(op[1])); c.lineWidth = 2; c.stroke();
  }
  tex = new THREE.CanvasTexture(cv);
  planetTexCache.set(key, tex);
  return tex;
}
function planetSprite(n, lit) {
  const ring = (n.id === graphCentre ? "c" : "") + (n.phishing_of ? "p" : "") +
    (n.operator >= 0 ? "o" + n.operator : "");
  if (!n.__sprite || n.__ring !== ring) {
    n.__ring = ring;
    const sp = new THREE.Sprite(new THREE.SpriteMaterial({
      map: planetTexture(n.fill, ring), transparent: true, depthWrite: false,
    }));
    const s = Math.max(3, (n.cr || n.r || 3) * 2.4);
    sp.scale.set(s, s, 1);
    n.__sprite = sp;
  }
  n.__sprite.material.opacity = lit ? 1 : 0.15;
  return n.__sprite;
}

function destroyGraph() {
  if (activeGraphResize) { activeGraphResize.disconnect(); activeGraphResize = null; }
  if (activeGraph) {
    try { activeGraph.pauseAnimation(); activeGraph._destructor(); } catch (e) { /* already gone */ }
    activeGraph = null;
  }
  // free the GPU-side planet textures of the destroyed view
  for (const tex of planetTexCache.values()) { try { tex.dispose(); } catch (e) { /* noop */ } }
  planetTexCache.clear();
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// Collision force: keeps bubbles (radius n.r) from overlapping. The vendored
// force-graph bundle does not expose d3.forceCollide, so this is a small
// grid-hashed equivalent: each node only checks the 3x3 neighbouring cells.
function collideForce(padding) {
  let nodes = [];
  function force() {
    let maxR = 1;
    for (const n of nodes) if (n.cr > maxR) maxR = n.cr;
    const cell = 2 * maxR + padding;
    const grid = new Map();
    for (const n of nodes) {
      const key = Math.floor(n.x / cell) * 73856093 ^ Math.floor(n.y / cell);
      let bucket = grid.get(key);
      if (!bucket) grid.set(key, (bucket = []));
      bucket.push(n);
    }
    for (const a of nodes) {
      const cx = Math.floor(a.x / cell), cy = Math.floor(a.y / cell);
      for (let dx = -1; dx <= 1; dx++) for (let dy = -1; dy <= 1; dy++) {
        const bucket = grid.get((cx + dx) * 73856093 ^ (cy + dy));
        if (!bucket) continue;
        for (const b of bucket) {
          if (b.index <= a.index) continue;  // each pair once
          let x = (b.x + b.vx) - (a.x + a.vx), y = (b.y + b.vy) - (a.y + a.vy);
          const min = a.cr + b.cr + padding;
          let d2 = x * x + y * y;
          if (d2 >= min * min) continue;
          if (d2 === 0) { x = Math.random() - 0.5; y = Math.random() - 0.5; d2 = x * x + y * y; }
          const d = Math.sqrt(d2), push = (min - d) / d * 0.7;
          x *= push; y *= push;
          const wa = (b.cr * b.cr) / (a.cr * a.cr + b.cr * b.cr);  // the bigger bubble moves less
          a.vx -= x * wa; a.vy -= y * wa;
          b.vx += x * (1 - wa); b.vy += y * (1 - wa);
        }
      }
    }
  }
  force.initialize = (ns) => { nodes = ns; };
  return force;
}

// Same colour at low opacity, for bubbles outside the hovered neighbourhood.
function fadeColor(hex, alpha) {
  const m = /^#?([0-9a-f]{6})$/i.exec(String(hex || ""));
  if (!m) return `rgba(158,158,158,${alpha})`;
  const v = parseInt(m[1], 16);
  return `rgba(${(v >> 16) & 255},${(v >> 8) & 255},${v & 255},${alpha})`;
}

// Gentle pull towards the centre so hosts with no visible links stay near the
// clusters instead of drifting to a distant ring.
function gravityForce(k) {
  let nodes = [];
  function force(alpha) {
    for (const n of nodes) { n.vx -= n.x * k * alpha; n.vy -= n.y * k * alpha; }
  }
  force.initialize = (ns) => { nodes = ns; };
  return force;
}

// GET a graph endpoint, waiting (with feedback) while the snapshot is built.
async function graphApi(path, seq, onWait) {
  for (;;) {
    const r = await fetch(path, { cache: "no-store" });
    if (r.status === 503) {
      onWait();
      await sleep(3000);
      if (stale(seq)) return null;
      continue;
    }
    if (!r.ok) {
      let msg = "HTTP " + r.status;
      try { msg = (await r.json()).error || msg; } catch (e) {}
      throw new Error(msg);
    }
    return r.json();
  }
}

function graphSelect(id, label, value, options) {
  return `<label class="chk">${label} <select id="${id}">` + options.map(([v, t]) =>
    `<option value="${v}"${String(v) === String(value) ? " selected" : ""}>${t}</option>`).join("") +
    "</select></label>";
}

async function renderGraph() {
  const seq = renderSeq;
  await loadGraphLibs();
  destroyGraph();
  await categoryMeta();
  if (stale(seq)) return;
  const st = graphState;
  const lvl = st.stack[st.stack.length - 1];
  const crumbs = st.stack.map((l, i) => i === st.stack.length - 1
    ? `<span class="crumb current">${esc(l.label)}</span>`
    : `<a class="crumb" href="#/graph" data-idx="${i}">${esc(l.label)}</a>`).join('<span class="crumb-sep">›</span>');
  const counts = [100, 300, 1000, 3000, 5000, 10000, 20000].map((n) => [n, fmtNum(n)]);
  view.innerHTML =
    `<div class="crumbs">${crumbs}</div>` +
    '<div class="controls">' +
    '<input id="gq" type="search" placeholder="Find a host in this view…">' +
    (lvl.level === "overview" ? "" : graphSelect("gtop", "hosts", st.top, counts)) +
    (lvl.level === "community" || lvl.level === "sub" ? graphSelect("gminw", "min links", st.minw,
      [1, 2, 3, 5, 10, 25].map((n) => [n, "≥ " + n])) : "") +
    (lvl.level === "overview" ? "" : graphSelect("glinks", "edges", st.links,
      [1000, 4000, 10000, 20000, 50000, 100000].map((n) => [n, "≤ " + fmtNum(n)]))) +
    (lvl.level === "overview" ? "" : graphSelect("gcolor", "colour", st.color,
      [["health", "health"], ["community", "community"], ["category", "category"], ["age", "first seen"]])) +
    (lvl.level === "overview" ? "" : graphSelect("gcat", "show", st.cat,
      [["", "all categories"], ...Object.values(CATS).map((c) => [c.key, c.label])])) +
    '<button id="gfit">Fit</button>' +
    `<button id="gmode" title="Toggle the 3D space view (same data, planet sprites)">${st.mode === "3d" ? "2D view" : "3D view"}</button>` +
    '<span class="meta" id="gmeta"></span></div>' +
    '<div id="graphwrap"><div class="loading" id="gload">Loading…</div></div>' +
    '<p class="meta" id="gdesc"></p>';

  view.querySelectorAll(".crumb[data-idx]").forEach((a) => a.addEventListener("click", (e) => {
    e.preventDefault();
    st.stack = st.stack.slice(0, Number(a.dataset.idx) + 1);
    renderGraph();
  }));
  const onSel = (id, key) => { const el = $("#" + id); if (el) el.addEventListener("change", () => {
    st[key] = key === "color" || key === "cat" ? el.value : Number(el.value); renderGraph(); }); };
  onSel("gtop", "top"); onSel("gminw", "minw"); onSel("glinks", "links"); onSel("gcolor", "color");
  onSel("gcat", "cat");

  let path;
  if (lvl.level === "overview") path = "/api/graph/overview?minw=1";
  else if (lvl.level === "community")
    path = `/api/graph/community?id=${lvl.id}&top=${st.top}&minw=${st.minw}&links=${st.links}` +
      (lvl.flat ? "&flat=1" : "");
  else if (lvl.level === "sub")
    path = `/api/graph/community?id=${lvl.id}&sub=${lvl.sub}&top=${st.top}&minw=${st.minw}&links=${st.links}`;
  else path = `/api/graph/host?domain=${encodeURIComponent(lvl.id)}&top=${st.top}&links=${st.links}`;

  const data = await graphApi(path, seq, () => {
    const l = $("#gload");
    if (l) l.textContent = "Building the graph snapshot (first start takes ~30 s on a large database)…";
  });
  if (!data || stale(seq)) return;
  const m = data.meta || {};
  // Super-node views: all communities, or the sub-communities of a big one.
  const overview = data.level === "overview" || data.level === "subs";
  const subs = data.level === "subs";
  $("#gmeta").textContent = data.level === "overview"
    ? `${fmtNum(m.communities)} communities · ${fmtNum(m.total_hosts)} hosts · snapshot ${shortTime(m.built_at)}`
    : subs ? `${fmtNum(m.subcommunities)} sub-communities · ${fmtNum(m.members)} hosts`
    : data.level === "community"
      ? `${fmtNum(m.shown)} of ${fmtNum(m.members)} hosts · ${fmtNum(data.links.length)} edges`
      : `${fmtNum(m.shown)} of ${fmtNum(m.neighbours)} neighbours · ${fmtNum(data.links.length)} edges`;
  $("#gdesc").innerHTML = data.level === "overview"
    ? "Each circle is a community of densely interlinked hosts (Louvain), named after its main categories. Click one to open it."
    : subs ? "This community is large, so it is split into sub-communities (second Louvain pass on its internal links). " +
             'Click one to open it, or <a href="#/graph" id="gflat">show its largest hosts directly</a>.'
    : data.level === "community"
      ? "Largest hosts of this group. Click a host to see its neighbourhood; right-click opens its detail page."
      : "This host (ringed) and its most strongly linked neighbours. Click a neighbour to move there; right-click opens a detail page.";
  if (!overview) $("#gdesc").innerHTML += " Red rings: suspected phishing copies. Dashed rings: operator clusters " +
    "(same colour = hosts sharing a wallet, PGP key or contact). Orange dashed arrows: redirects." +
    (st.color === "age" ? " Colour: first seen, oldest indigo → newest yellow." : "");
  const flat = $("#gflat");
  if (flat) flat.addEventListener("click", (e) => {
    e.preventDefault();
    st.stack[st.stack.length - 1] = { ...lvl, flat: true };
    renderGraph();
  });

  // Category filter (host views): keep matching hosts, plus the centre host.
  if (!overview && st.cat) {
    const keep = new Set(data.nodes.filter((n) => n.category === st.cat || n.id === lvl.id).map((n) => n.id));
    const total = data.nodes.length;
    data.nodes = data.nodes.filter((n) => keep.has(n.id));
    data.links = data.links.filter((l) => keep.has(l.source) && keep.has(l.target));
    $("#gmeta").textContent += ` · ${fmtNum(data.nodes.length)} of ${fmtNum(total)} shown are ${catLabel(st.cat)}`;
  }
  // First-seen rank within this view (a percentile, so a few very old hosts do not flatten the scale).
  const ageRank = new Map();
  if (!overview && st.color === "age") {
    const seen = data.nodes.filter((n) => n.first_seen).sort((a, b) => a.first_seen - b.first_seen);
    seen.forEach((n, i) => ageRank.set(n.id, seen.length > 1 ? i / (seen.length - 1) : 1));
  }
  const nodes = data.nodes.map((n) => {
    const r = overview ? Math.min(60, 6 + 4 * Math.sqrt(Math.sqrt(n.members))) : Math.max(3, n.size / 2);
    // Super-node labels are short ("C3 · markets & fraud"); details are in the tooltip.
    const short = !overview ? null
      : subs ? (n.subcommunity >= 0 ? `${n.community}.${n.subcommunity}` : "unclustered") + " · " + n.name
      : (n.community >= 0 ? "C" + n.community : "Unclustered") + " · " + n.name;
    // Collision radius: the bubble, widened in the overview so labels never collide.
    const cr = overview ? Math.max(r, short.length * 3.4 + 4) : r;
    const fill = subs ? communityColor(n.subcommunity)
      : overview || st.color === "community" ? communityColor(n.community)
      : st.color === "category" ? n.category_color
      : st.color === "age" ? (ageRank.has(n.id) ? ageColor(ageRank.get(n.id)) : "#9e9e9e") : n.color;
    return { ...n, r, cr, short, val: r * r, fill, dim: fadeColor(fill, 0.12) };
  });
  const links = data.links.map((l) => ({ ...l }));
  // Per-link style is computed once per hover state, NOT per frame: force-graph
  // calls the link accessors for every edge on every frame, which at 5k hosts /
  // 20k edges dominated rendering. The accessors below just read l.__*.
  const paintLinks = (mode3d) => {
    for (const l of links) {
      if (l.redirect) {
        l.__col = hover && !hiLinks.has(l)
          ? (mode3d ? "rgba(255,167,38,0.12)" : "rgba(255,167,38,0.1)")
          : (mode3d ? "rgba(255,167,38,0.85)" : "rgba(255,167,38,0.9)");
        l.__w = mode3d ? 1.2 : 1.5;
        l.__dash = mode3d ? null : [4, 2];
        l.__arrow = mode3d ? 5 : 6;
      } else if (hover) {
        const hi = hiLinks.has(l);
        l.__col = hi ? (mode3d ? "rgba(143,208,255,0.8)" : "rgba(143,208,255,0.85)")
                     : (mode3d ? "rgba(111,141,187,0.04)" : "rgba(111,141,187,0.03)");
        const base = overview ? Math.min(8, 0.5 + Math.log10(1 + l.weight)) : 0;
        l.__w = mode3d ? 0 : (hi ? Math.max(1.5, base) : base);
        l.__dash = null; l.__arrow = 0;
      } else {
        l.__col = mode3d ? "rgba(111,141,187,0.16)"
                         : (overview ? "rgba(111,141,187,0.45)" : "rgba(111,141,187,0.18)");
        l.__w = mode3d ? 0 : (overview ? Math.min(8, 0.5 + Math.log10(1 + l.weight)) : 0);
        l.__dash = null; l.__arrow = 0;
      }
    }
  };
  // Adjacency for the hover highlight (ids, so it survives d3 resolving links).
  const neighbours = new Map(nodes.map((n) => [n.id, new Set()]));
  const incident = new Map(nodes.map((n) => [n.id, []]));
  const degree = new Map(nodes.map((n) => [n.id, 0]));
  for (const l of links) {
    neighbours.get(l.source)?.add(l.target); neighbours.get(l.target)?.add(l.source);
    incident.get(l.source)?.push(l); incident.get(l.target)?.push(l);
    degree.set(l.source, degree.get(l.source) + 1); degree.set(l.target, degree.get(l.target) + 1);
  }
  let hover = null;                      // hovered node, or null
  const hiNodes = new Set(), hiLinks = new Set();
  const wrap = $("#graphwrap");
  wrap.innerHTML = "";
  if (!nodes.length) { wrap.innerHTML = '<div class="loading">Nothing to show.</div>'; return; }
  // Layout cost scales down with node count: at 5k-20k hosts the fixed 400-500
  // ticks made the d3 simulation hog the main thread for tens of seconds.
  const cooldownTicks = overview ? 500
    : Math.max(60, Math.min(400, Math.round(240000 / nodes.length)));
  const alphaDecay = nodes.length > 5000 ? 0.08 : nodes.length > 1500 ? 0.06 : 0.02;

  const centre = lvl.level === "host" ? lvl.id : null;
  // Label priority: the centre host, then the biggest bubbles.
  const byRadius = nodes.slice().sort((a, b) => (b.id === centre) - (a.id === centre) || b.r - a.r);
  const tip = (n) => overview
    ? `<b>${esc(n.label)}</b><br>${esc(n.name)}<br>largest: ${esc(n.hub)}<br>${fmtNum(n.pages)} pages` +
      (n.categories && n.categories.length ? "<br>" + n.categories.map(([c, share]) =>
        `${esc(catLabel(c))} ${Math.round(share * 100)}%`).join(" · ") : "")
    : `<b>${esc(n.label)}</b><br><span class="mono">${esc(n.id)}</span><br>` +
      `pages ${fmtNum(n.pages)}${n.lang ? " · lang " + esc(n.lang) : ""}` +
      `${n.clone_group >= 0 ? " · clone g" + esc(n.clone_group) : ""} · community ${esc(n.community)}` +
      `<br>${esc(catLabel(n.category))}` +
      (n.operator >= 0 ? ` · operator cluster ${esc(n.operator)}` : "") +
      (n.first_seen ? `<br>first seen ${esc(fmtTime(n.first_seen))}` : "") +
      (n.phishing_of ? `<br><b>suspected phishing copy</b>` : "");

  graphCentre = centre;
  const gmode = $("#gmode");
  if (gmode) gmode.addEventListener("click", () => {
    st.mode = st.mode === "3d" ? "2d" : "3d";
    renderGraph();
  });
  if (st.mode === "3d") {
    // Same data, rendered in 3D space with vendored three.js + 3d-force-graph.
    // Orbit with drag, zoom with the wheel; click drills down as in 2D.
    paintLinks(true);
    const g3 = ForceGraph3D()(wrap)
      .width(wrap.clientWidth).height(wrap.clientHeight)
      .backgroundColor("#04060c")
      .graphData({ nodes, links })
      // nodes are locked: dragging one reheats the whole simulation (the lag source)
      .enableNodeDrag(false)
      .nodeId("id")
      .nodeLabel(tip)
      .nodeThreeObject((n) => planetSprite(n, !hover || hiNodes.has(n.id)))
      .linkColor((l) => l.__col)
      .linkWidth((l) => l.__w)
      // no linkLineDash in 3D: redirects are orange arrows instead
      .linkDirectionalArrowLength((l) => l.__arrow)
      .linkDirectionalArrowRelPos(1)
      .onNodeHover((n) => {
        hover = n || null;
        hiNodes.clear(); hiLinks.clear();
        if (hover) {
          hiNodes.add(hover.id);
          for (const id of neighbours.get(hover.id) || []) hiNodes.add(id);
          for (const l of incident.get(hover.id) || []) hiLinks.add(l);
        }
        for (const nd of nodes) if (nd.__sprite) nd.__sprite.material.opacity = (!hover || hiNodes.has(nd.id)) ? 1 : 0.15;
        wrap.style.cursor = hover ? "pointer" : "";
        paintLinks(true);
        g3.resumeAnimation();
        g3.linkColor(g3.linkColor());  // redraw while the layout is idle
      })
      .cooldownTicks(cooldownTicks)
      .d3AlphaDecay(alphaDecay)
      .onEngineStop(() => {
        if (!g3.__fitted) { g3.__fitted = true; g3.zoomToFit(400, 60); }
        // idle: stop the RAF loop once cooled down (saves GPU/CPU at 5k+ nodes);
        // any pointer interaction resumes it (hover needs frames to raycast)
        setTimeout(() => g3.pauseAnimation(), 1500);
      })
      .onNodeClick((n) => {
        if (subs) {
          st.stack.push({ level: "sub", id: n.community, sub: n.subcommunity, label: n.short });
        } else if (overview) {
          st.stack.push({ level: "community", id: n.community, label: n.short });
        } else if (n.id === centre) {
          location.hash = "#/host/" + encodeURIComponent(n.id);
          return;
        } else {
          if (st.stack.length > 10) st.stack.splice(2, 1);
          st.stack.push({ level: "host", id: n.id, label: n.label });
        }
        renderGraph();
      })
      .onNodeRightClick((n) => { if (!overview) location.hash = "#/host/" + encodeURIComponent(n.id); });
    g3.d3Force("charge").strength((n) => -(overview ? 60 : 45) * (n.cr || 3)).distanceMax(overview ? Infinity : 1200);
    g3.d3Force("link")
      .distance((l) => (l.source.cr || 3) + (l.target.cr || 3) + (overview ? 90 : 80))
      .strength(overview ? 0.02 : 0.08);
    activeGraph = g3;
    activeGraphResize = new ResizeObserver(() => g3.width(wrap.clientWidth).height(wrap.clientHeight));
    activeGraphResize.observe(wrap);
    for (const ev of ["pointerdown", "wheel", "pointermove"])
      wrap.addEventListener(ev, () => g3.resumeAnimation(), { passive: true });
    $("#gfit").addEventListener("click", () => g3.zoomToFit(400, 60));
    $("#gq").addEventListener("input", debounce((e) => {
      const q = e.target.value.trim().toLowerCase();
      if (!q) return;
      const hit = nodes.find((n) => String(n.id).toLowerCase().includes(q) ||
        String(n.label).toLowerCase().includes(q));
      if (hit && hit.x != null && g3.cameraPosition) {
        g3.cameraPosition({ x: hit.x, y: hit.y, z: (hit.z || 0) + 150 },
          { x: hit.x, y: hit.y, z: hit.z || 0 }, 600);
      }
    }, 250));
    return;
  }

  paintLinks(false);
  const graph = ForceGraph()(wrap)
    .width(wrap.clientWidth).height(wrap.clientHeight)
    .backgroundColor("#161b23")
    .graphData({ nodes, links })
    // nodes are locked: dragging one reheats the whole simulation (the lag source)
    .enableNodeDrag(false)
    .nodeId("id").nodeRelSize(1).nodeVal("val")
    .nodeColor((n) => (!hover || hiNodes.has(n.id) ? n.fill : n.dim))
    .nodeLabel(tip)
    .nodeCanvasObjectMode(() => "after")
    .nodeCanvasObject((n, ctx, scale) => {
      if (n.id === centre) {
        ctx.beginPath(); ctx.arc(n.x, n.y, n.r + 3 / scale, 0, 2 * Math.PI);
        ctx.strokeStyle = "#ffffff"; ctx.lineWidth = 2 / scale; ctx.stroke();
      }
      if (n.phishing_of && (!hover || hiNodes.has(n.id))) {  // suspected phishing copy
        ctx.beginPath(); ctx.arc(n.x, n.y, n.r + 2 / scale, 0, 2 * Math.PI);
        ctx.strokeStyle = "#ff1744"; ctx.lineWidth = 2 / scale; ctx.stroke();
      }
      if (n.operator >= 0 && (!hover || hiNodes.has(n.id))) {  // operator cluster
        ctx.beginPath(); ctx.arc(n.x, n.y, n.r + 5 / scale, 0, 2 * Math.PI);
        ctx.setLineDash([3 / scale, 2 / scale]);
        ctx.strokeStyle = communityColor(n.operator); ctx.lineWidth = 1.5 / scale; ctx.stroke();
        ctx.setLineDash([]);
      }
    })
    // Labels are placed once per frame, biggest hosts first, skipping any label
    // that would overlap one already drawn: zooming in frees room for more.
    .onRenderFramePost((ctx, scale) => {
      const size = 11 / scale, gap = 2 / scale;
      ctx.font = `${size}px system-ui, sans-serif`;
      ctx.textAlign = "center"; ctx.textBaseline = "top";
      ctx.fillStyle = "rgba(230,237,243,0.92)";
      const placed = [];
      // While hovering, only the hovered bubble and its neighbours are labelled.
      const order = hover ? [hover, ...byRadius.filter((n) => n !== hover && hiNodes.has(n.id))] : byRadius;
      for (const n of order) {
        if (n.x == null) continue;
        if (!hover && !overview && n.id !== centre && n.r * scale < 4) break;  // sorted: the rest are smaller
        if (n.__text === undefined) {
          const label = n.short || String(n.label);
          n.__text = label.length > 40 ? label.slice(0, 39) + "…" : label;
          n.__w = ctx.measureText(n.__text).width * scale;  // width in screen pixels
        }
        const w = n.__w / scale, x0 = n.x - w / 2, y0 = n.y + n.r + gap;
        const x1 = x0 + w, y1 = y0 + size;
        if (placed.some((b) => x0 < b[2] && x1 > b[0] && y0 < b[3] && y1 > b[1])) continue;
        placed.push([x0, y0, x1, y1]);
        ctx.fillText(n.__text, n.x, y0);
        if (placed.length >= 250) break;
      }
    })
    .linkColor((l) => l.__col)
    .linkWidth((l) => l.__w)
    .linkLineDash((l) => l.__dash)
    .linkDirectionalArrowLength((l) => l.__arrow)
    .linkDirectionalArrowRelPos(1)
    .onNodeHover((n) => {
      hover = n || null;
      hiNodes.clear(); hiLinks.clear();
      if (hover) {
        hiNodes.add(hover.id);
        for (const id of neighbours.get(hover.id) || []) hiNodes.add(id);
        for (const l of incident.get(hover.id) || []) hiLinks.add(l);
      }
      wrap.style.cursor = hover ? "pointer" : "";
      paintLinks(false);
      graph.resumeAnimation();
      // Re-setting the accessors makes force-graph redraw while the layout is idle.
      graph.nodeColor(graph.nodeColor()).linkColor(graph.linkColor()).linkWidth(graph.linkWidth());
    })
    .cooldownTicks(cooldownTicks)
    .d3AlphaDecay(alphaDecay)
    .onEngineStop(() => {
      if (!graph.__fitted) { graph.__fitted = true; graph.zoomToFit(400, 40); }
      // idle: stop the RAF loop once cooled down; pointer interaction resumes it
      setTimeout(() => graph.pauseAnimation(), 1500);
    })
    .onNodeClick((n) => {
      if (subs) {
        st.stack.push({ level: "sub", id: n.community, sub: n.subcommunity, label: n.short });
      } else if (overview) {
        st.stack.push({ level: "community", id: n.community, label: n.short });
      } else if (n.id === centre) {
        location.hash = "#/host/" + encodeURIComponent(n.id);
        return;
      } else {
        if (st.stack.length > 10) st.stack.splice(2, 1);
        st.stack.push({ level: "host", id: n.id, label: n.label });
      }
      renderGraph();
    })
    .onNodeRightClick((n) => { if (!overview) location.hash = "#/host/" + encodeURIComponent(n.id); });
  // Spacing scales with bubble size: big hubs push harder and sit further from
  // their neighbours, and the collision force forbids any overlap.
  // Linked bubbles keep a real gap: links are long and soft (d3's default
  // strength, 1/min degree, is scaled down), repulsion grows with size.
  graph.d3Force("charge").strength((n) => -(overview ? 40 : 30) * n.cr).distanceMax(overview ? Infinity : 900);
  graph.d3Force("link")
    .distance((l) => l.source.cr + l.target.cr + (overview ? 70 : 60))
    .strength(overview ? 0.01 : (l) => 0.3 / Math.max(1, Math.min(degree.get(l.source.id), degree.get(l.target.id))));
  graph.d3Force("collide", collideForce(overview ? 16 : 14));
  graph.d3Force("gravity", gravityForce(overview ? 0.02 : 0.03));
  activeGraph = graph;
  activeGraphResize = new ResizeObserver(() => graph.width(wrap.clientWidth).height(wrap.clientHeight));
  activeGraphResize.observe(wrap);
  for (const ev of ["pointerdown", "wheel", "pointermove"])
    wrap.addEventListener(ev, () => graph.resumeAnimation(), { passive: true });

  $("#gfit").addEventListener("click", () => graph.zoomToFit(400, 40));
  $("#gq").addEventListener("input", debounce((e) => {
    const q = e.target.value.trim().toLowerCase();
    if (!q) return;
    const hit = nodes.find((n) => String(n.id).toLowerCase().includes(q) ||
      String(n.label).toLowerCase().includes(q));
    if (hit && hit.x != null) { graph.centerAt(hit.x, hit.y, 600); graph.zoom(4, 600); }
  }, 250));
}

// ---------------------------------------------------------------- boot
const VIEWS = {
  overview: { render: renderOverview, refresh: refreshOverview },
  sites: { render: renderHosts, refresh: loadHostsTable },
  host: { render: renderHost, refresh: renderHost },
  graph: { render: (arg) => { if (arg === "3d" || arg === "2d") graphState.mode = arg; renderGraph(); } },
  identifiers: { render: renderIdentifiers },
  operators: { render: renderOperators, refresh: renderOperators },
  copies: { render: renderCopies, refresh: renderCopies },
  watch: { render: renderWatch, refresh: renderWatch },
  categories: { render: renderCategories, refresh: renderCategories },
  evaluate: { render: renderEvaluate },
  activity: { render: renderActivity, refresh: renderActivity },
  run: { render: renderRun, refresh: renderRun },
  health: { render: renderHealth, refresh: renderHealth },
  captchas: { render: renderCaptchas, refresh: renderCaptchas },
  search: { render: (arg) => renderSearch(arg || "") },
};
route();
poll();
setInterval(poll, 5000);  // discrete live updates (in place, no flash)
