// Parley lab console. No build step, no third-party code, no network calls beyond this API.
// All text from transcripts, agents and humans is inserted as text nodes, never as HTML.

const LS = {
  get(k, d) { try { return localStorage.getItem(k) ?? d; } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch { /* private mode */ } },
};
const S = { name: LS.get("parley.name", ""), token: LS.get("parley.token", ""), theme: LS.get("parley.theme", "dark") };

// ------------------------------------------------------------------ dom helpers
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  if (attrs) for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    // Custom properties (--agent, --c) need setProperty: Object.assign drops them silently.
    else if (k === "style" && typeof v === "object") for (const [p, x] of Object.entries(v)) { if (p.startsWith("--")) el.style.setProperty(p, x); else el.style[p] = x; }
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
    else if (k === "text") el.textContent = v;
    else if (v === true) el.setAttribute(k, "");
    else el.setAttribute(k, v);
  }
  add(el, kids);
  return el;
}
function add(el, kids) {
  for (const k of kids.flat(Infinity)) {
    if (k == null || k === false) continue;
    el.appendChild(k instanceof Node ? k : document.createTextNode(String(k)));
  }
  return el;
}
const $ = (s, r = document) => r.querySelector(s);
const clear = (el) => { while (el.firstChild) el.removeChild(el.firstChild); return el; };
const panel = (title, body, extra) => h("section", { class: "panel" },
  h("div", { class: "ph" }, h("h2", null, title), extra || null), h("div", { class: "pb" }, body));
const chip = (t, cls = "") => h("span", { class: `chip ${cls}` }, t);
const status = (s) => h("span", { class: `status ${s}` }, s);
const short = (id) => (id || "").slice(0, 8);
const fmtTime = (iso) => { if (!iso) return ""; const d = new Date(iso); return isNaN(d) ? iso : d.toLocaleString("en-GB", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit" }); };
const fmtAgo = (iso) => { const s = (Date.now() - new Date(iso)) / 1000; if (s < 60) return `${Math.max(0, s | 0)}s ago`; if (s < 3600) return `${(s / 60) | 0}m ago`; if (s < 86400) return `${(s / 3600) | 0}h ago`; return fmtTime(iso); };
const usd = (n) => n == null ? "–" : `$${n.toFixed(n < 1 ? 4 : 2)}`;
const pct = (n) => n == null ? "–" : `${(n * 100).toFixed(0)}%`;
const num = (n) => n == null ? "–" : Number(n).toLocaleString("en-GB");
const ARM = { solo: "A", solo_memory: "B", ensemble: "C", debate: "D", debate_memory: "E", ensemble_memory: "F", swarm: "G" };
const ARM_NAME = { solo: "Solo", solo_memory: "Solo + memory", ensemble: "Independent ensemble", debate: "Debate", debate_memory: "Debate + memory", ensemble_memory: "Memory-only control", swarm: "Swarm" };

function toast(msg, err = false) {
  const t = h("div", { class: `toast ${err ? "err" : ""}` }, msg);
  $("#toasts").appendChild(t);
  setTimeout(() => t.remove(), err ? 7000 : 3500);
}

// ------------------------------------------------------------------ api
async function api(path, opts = {}) {
  const headers = { "X-Operator": S.name || "operator" };
  if (S.token) headers.Authorization = `Bearer ${S.token}`;
  if (opts.body && !(opts.body instanceof FormData)) { headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(opts.body); }
  const res = await fetch(path, { ...opts, headers: { ...headers, ...(opts.headers || {}) } });
  if (res.status === 401) { openSettings(); throw new Error("Not signed in: set your API token"); }
  if (!res.ok) { let d = res.statusText; try { d = (await res.json()).detail || d; } catch { } throw new Error(typeof d === "string" ? d : JSON.stringify(d)); }
  if (opts.raw) return res;
  return res.json();
}
async function act(fn, ok) {
  try { const r = await fn(); if (ok) toast(ok); await refreshNow(); return r; }
  catch (e) { toast(e.message, true); }
}
async function download(path, filename) {
  try {
    const res = await api(path, { raw: true });
    const url = URL.createObjectURL(await res.blob());
    const a = h("a", { href: url, download: filename }); document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
  } catch (e) { toast(e.message, true); }
}

// ------------------------------------------------------------------ drawer
function openDrawer(title, body) {
  clear($("#drawer-title")).append(title);
  add(clear($("#drawer-body")), [body]);
  $("#drawer").classList.add("open"); $("#scrim").classList.add("open");
  $("#drawer").setAttribute("aria-hidden", "false");
}
function closeDrawer() {
  $("#drawer").classList.remove("open"); $("#scrim").classList.remove("open");
  $("#drawer").setAttribute("aria-hidden", "true");
  document.querySelectorAll(".msg.selected").forEach((m) => m.classList.remove("selected"));
}

// ------------------------------------------------------------------ settings
function openSettings() {
  $("#set-name").value = S.name; $("#set-token").value = S.token;
  if (!$("#settings").open) $("#settings").showModal();
}
function applyOperator() {
  $("#operator-name").textContent = S.name || "set name";
  $("#operator-avatar").textContent = (S.name || "?").slice(0, 1).toUpperCase();
}
// A judge token reaches the judging page only (its name comes from the token, not this console),
// so the console shows that page alone and asks nothing else of the server.
let ROLE = null;
async function loadRole() {
  try { ROLE = (await api("/api/whoami")).role; } catch { ROLE = null; }
  document.body.classList.toggle("judge-only", ROLE === "judge");
  return ROLE;
}
function applyTheme() { document.documentElement.dataset.theme = S.theme; }

// ------------------------------------------------------------------ router and live refresh
const routes = [];
const route = (re, view) => routes.push([re, view]);
let current = null, pollTimer = null, liveOk = true, navToken = 0;

async function navigate() {
  if (ROLE === "judge" && !location.hash.startsWith("#/judge")) { location.hash = "#/judge"; return; }
  const hash = location.hash.slice(1) || "/";
  closeDrawer();
  for (const [re, view] of routes) {
    const m = hash.match(re);
    if (!m) continue;
    const token = ++navToken;
    clearInterval(pollTimer);  // the previous page's poll must not run against this one
    // An optional part of the address that is absent stays undefined (decodeURIComponent(undefined) is "undefined").
    current = { view, params: m.slice(1).map((v) => v == null ? undefined : decodeURIComponent(v)), sig: null, state: {} };
    document.querySelectorAll(".rail a[data-nav]").forEach((a) => a.classList.toggle("active", a.dataset.nav === view.nav));
    const root = clear($("#view"));
    root.append(h("div", { class: "empty" }, "Loading…"));
    try { await view.render(root, ...current.params); }
    catch (e) {
      // A page the operator has already left may still be finishing; never let it paint over the new one.
      if (token === navToken) { console.error(e); clear(root).append(errorBox(e)); }
      return;
    }
    if (token !== navToken) return;
    window.scrollTo(0, 0);
    schedulePoll();
    return;
  }
  clear($("#view")).append(h("div", { class: "empty" }, h("b", null, "Nothing here"), "That page does not exist."));
}
function errorBox(e) { return h("div", { class: "empty" }, h("b", null, "Could not load"), e.message); }
function setCrumbs(...parts) {
  const c = clear($("#crumbs"));
  parts.forEach((p, i) => { if (i) c.append(h("span", { class: "sep" }, "/")); c.append(Array.isArray(p) ? h("a", { href: p[1] }, p[0]) : h("span", null, p)); });
}
function schedulePoll() {
  clearInterval(pollTimer);
  pollTimer = setInterval(() => { if (document.visibilityState === "visible") refreshNow(true); }, 3000);
}
async function refreshNow(quiet = false) {
  if (!current?.view.refresh) return;
  const token = navToken;
  try {
    await current.view.refresh(...current.params);
    if (token !== navToken) return;
    setLive(true);
  } catch (e) { setLive(false, e.message); if (!quiet) toast(e.message, true); }
  updateJudgeCount();
}
function setLive(ok, msg) {
  liveOk = ok;
  $("#live").className = `live ${ok ? "" : "err"}`;
  $("#live-label").textContent = ok ? "live" : "offline";
  $("#live").title = ok ? "Live updates every 3 seconds" : msg || "API unreachable";
}
let judgeCountAt = 0;
async function updateJudgeCount() {
  if (ROLE === "judge") return;
  if (Date.now() - judgeCountAt < 15000) return;
  judgeCountAt = Date.now();
  try {
    const o = await api("/api/overview");
    const el = $("#judge-count"); el.hidden = !o.pending_human_judgments; el.textContent = o.pending_human_judgments;
  } catch { }
}
// Re-render a region only when its data changed, so open forms and scroll survive polling.
function swap(container, sig, build) {
  if (!container) return; // the page changed while data was loading
  if (container.dataset.sig === sig) return;
  container.dataset.sig = sig;
  const scroll = container.scrollTop;
  add(clear(container), [build()]);
  container.scrollTop = scroll;
}

// ================================================================== model status
// What is connected and which agents are ready, polled from /api/status (no generating call,
// cached on the server). The pill in the top bar, its drawer and the Overview's endpoint panel
// all draw from it; a change of state is announced once.
const Status = {
  data: null, error: null, busy: null, listeners: [],
  on(fn) { this.listeners.push(fn); if (this.data || this.error) fn(this.data, this.error); },
  async load(force = false) {
    if (this.busy) return this.busy;
    this.busy = (async () => {
      try {
        const r = await api(`/api/status${force ? "?refresh=true" : ""}`);
        this.announce(this.data, r);
        this.data = r; this.error = null;
      } catch (e) { this.error = e.message; }
      finally { this.busy = null; }
      this.listeners.forEach((fn) => fn(this.data, this.error));
    })();
    return this.busy;
  },
  announce(before, after) {
    if (!before) return;
    const was = Object.fromEntries(before.agents.map((a) => [`${a.population}/${a.agent_id}`, a.ok]));
    for (const a of after.agents) {
      const id = `${a.population}/${a.agent_id}`;
      if (a.provider === "mock" || !(id in was) || was[id] === a.ok) continue;
      toast(a.ok ? `${id} is ready again` : `${id} is no longer ready: ${a.problem || "unknown"}`, !a.ok);
    }
  },
  start() {
    this.load();
    setInterval(() => { if (document.visibilityState === "visible") this.load(); }, 30000);
    document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") this.load(); });
  },
};
const PILL = { ok: "ok", partial: "warn", down: "bad", none: "", no_registry: "bad" };
function drawPill(r, err) {
  const pill = $("#models-pill"), label = $("#models-label");
  if (err && !r) { pill.className = "models-pill bad"; label.textContent = "models ?"; pill.title = err; return; }
  const s = r.summary;
  pill.className = `models-pill ${PILL[s.state] ?? ""}${err ? " stale" : ""}`;
  label.textContent = s.state === "no_registry" ? "no models" : s.total ? `${s.ready}/${s.total} ready` : "mock only";
  const down = r.agents.filter((a) => !a.ok);
  pill.title = [s.state === "no_registry" ? "No model registry loaded" : `${s.ready} of ${s.total} agents ready`,
    ...down.map((a) => `${a.population}/${a.agent_id}: ${a.problem}`),
    err ? `Last check failed: ${err}` : r.checked_at ? `Checked ${fmtTime(new Date(r.checked_at * 1000).toISOString())}` : null].filter(Boolean).join("\n");
  if ($("#drawer").classList.contains("open") && $("#drawer-body .status-detail")) openStatus(false);
}
function statusDetail(r) {
  const pops = {};
  r.agents.filter((a) => a.provider !== "mock").forEach((a) => (pops[a.population] ||= []).push(a));
  return h("div", { class: "stack status-detail" },
    Object.entries(pops).map(([pop, agents]) => h("div", { class: "stack", style: { gap: "6px" } },
      h("h4", null, pop, " ", h("span", { class: "muted small" }, `${agents.filter((a) => a.ok).length} of ${agents.length} ready`)),
      agents.map((a) => h("div", { class: "stack", style: { gap: "2px", paddingBottom: "8px", borderBottom: "1px solid var(--line)" } },
        h("div", { class: "row between" }, h("span", null, h("code", null, a.agent_id), " ", h("span", { class: "mono small muted" }, a.model_id)),
          a.ok ? chip("ready", "ok") : chip("not ready", "bad")),
        h("div", { class: "small muted" }, a.provider, a.endpoint && a.endpoint !== a.provider ? ` via ${a.endpoint}` : ""),
        a.problem ? h("div", { class: "small", style: { color: "var(--bad)" } }, a.problem) : null)))),
    r.endpoints.length ? h("div", { class: "stack", style: { gap: "6px" } }, h("h4", null, "Model servers"),
      r.endpoints.map((e) => h("div", { class: "small" }, h("b", null, e.name), " ",
        e.models.length ? h("span", null, "serving ", e.models.map((m) => h("code", { style: { marginRight: "6px" } }, m)))
          : h("span", { style: { color: "var(--bad)" } }, e.error || "not reachable")))) : null,
    ...r.warnings.map((w) => h("div", { class: "dis small" }, w)),
    h("div", { class: "muted small" }, "Checked every 30 seconds without generating anything: model lists, the MCP gateway's health and logins, and vendor keys. A run still makes its own test call before it starts."));
}
function openStatus(force = true) {
  const r = Status.data;
  const btn = h("button", { class: "sm", onclick: async () => { btn.disabled = true; btn.textContent = "Checking…"; await Status.load(true); } }, "Check now");
  const when = r?.checked_at ? `checked ${fmtAgo(new Date(r.checked_at * 1000).toISOString())}` : "";
  openDrawer(h("span", null, "Models ", h("span", { class: "muted small" }, when)),
    h("div", { class: "stack" }, h("div", { class: "row end" }, btn),
      Status.error ? h("div", { class: "small", style: { color: "var(--bad)" } }, `Last check failed: ${Status.error}`) : null,
      r ? (r.summary.state === "no_registry" ? h("div", { class: "muted small" }, "No model registry loaded (set PARLEY_MODELS, or activate one in Settings → Models).") : statusDetail(r))
        : h("div", { class: "muted small" }, "Checking…")));
  if (force && !r) Status.load();
}

// ================================================================== overview
// The logins of the Claude Code and Codex workers behind each MCP queue gateway.
const LOGIN_CHIP = { ok: ["ok", "ok"], expiring: ["ending soon", "warn"], expired: ["expired", "bad"],
  failing: ["failing", "bad"], logged_out: ["logged out", "bad"], unknown: ["unknown", ""] };
const fmtDay = (iso) => { if (!iso) return ""; const d = new Date(iso); return isNaN(d) ? iso : d.toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" }); };
const Logins = {
  async into(box) {
    if (!box) return;
    const btn = h("button", { class: "sm", onclick: () => Logins.into(box) }, "Check now");
    clear(box).append(panel("Agent logins", h("div", { class: "muted small" }, "Asking each gateway how its workers are logged in…"), btn));
    let r;
    try { r = await api("/api/logins"); } catch (e) { clear(box).append(panel("Agent logins", h("div", { class: "muted small" }, e.message), btn)); return; }
    if (!r.gateways.length) { clear(box).append(panel("Agent logins", h("div", { class: "muted small" }, "No MCP queue gateway in the model registry."), btn)); return; }
    clear(box).append(panel("Agent logins", h("div", { class: "stack" }, r.gateways.map(Logins.gateway),
      h("div", { class: "muted small" }, `Checked ${fmtTime(r.checked_at)}. The workers report every ten minutes and after a failed login; a run will not start while a login is failing, logged out or expired.`)), btn));
  },
  gateway(g) {
    const head = h("div", { class: "row between" },
      h("span", null, h("b", null, g.gateway), " ", h("span", { class: "muted small" }, g.version ? `gateway ${g.version}` : "")),
      g.reachable ? (g.draining ? chip("draining", "warn") : chip("reachable", "ok")) : chip("unreachable", "bad"));
    if (!g.reachable) return h("div", { class: "stack", style: { gap: "4px" } }, head,
      h("div", { class: "small", style: { color: "var(--bad)" } }, g.error || "not reachable"),
      h("div", { class: "small muted" }, "Check the gateway URL in the model registry and that this console can reach it."));
    if (!g.reports_logins) return h("div", { class: "stack", style: { gap: "4px" } }, head,
      h("div", { class: "small muted" }, `This gateway (${g.version || "version not reported"}) does not report logins.`));
    return h("div", { class: "stack", style: { gap: "8px" } }, head, ...g.workers.map(Logins.worker));
  },
  worker(w) {
    const [label, cls] = LOGIN_CHIP[w.state] || [w.state, ""];
    const name = { claude: "Claude Code", codex: "Codex" }[w.worker] || w.worker;
    const ends = w.ends_at ? `ends ${fmtDay(w.ends_at)}` + (w.days_left != null ? ` (${w.days_left < 0 ? "ended" : Math.floor(w.days_left) + " days"})` : "") :
      (w.worker === "codex" ? "refreshes itself" : "no end date reported");
    const facts = [w.method, w.plan, ends, w.fingerprint ? `token ${w.fingerprint}` : null,
      w.last_refresh ? `last refreshed ${fmtTime(w.last_refresh)}` : null].filter(Boolean).join(" · ");
    return h("div", { class: "stack", style: { gap: "4px", paddingBottom: "8px", borderBottom: "1px solid var(--line)" } },
      h("div", { class: "row between" }, h("span", null, h("b", null, name), w.used_by.length ? h("span", { class: "muted small" }, " · ", w.used_by.join(", ")) : null), chip(label, cls)),
      facts ? h("div", { class: "small" }, facts) : null,
      h("div", { class: "small muted" }, w.verified_at ? `last job answered ${fmtAgo(w.verified_at)}` : "no job answered since the worker started",
        w.reported_at ? ` · reported ${fmtAgo(w.reported_at)}` : ""),
      w.error ? h("div", { class: "small", style: { color: "var(--bad)" } }, (w.error_at ? `${fmtTime(w.error_at)}: ` : "") + w.error) : null,
      w.renew ? h("details", { open: ["failing", "logged_out", "expired", "expiring"].includes(w.state) },
        h("summary", { class: "small" }, "How to renew"), h("div", { class: "small mono", style: { whiteSpace: "pre-wrap" } }, w.renew)) : null);
  },
};

const Overview = {
  nav: "overview",
  async render(root) {
    setCrumbs("Overview");
    clear(root).append(
      h("div", { class: "page-head" }, h("div", null, h("h1", null, "The fire is lit"),
        h("div", { class: "sub" }, "Everything the lab is doing, as it happens. Click any event to open its run."))),
      h("div", { id: "ov-tiles", class: "grid g4" }),
      h("div", { class: "grid ov-split", style: { marginTop: "16px" } },
        h("div", { class: "stack" }, h("div", { id: "ov-exps", class: "stack" }), h("div", { id: "ov-endpoints" }), h("div", { id: "ov-logins" })), h("div", { id: "ov-feed" })));
    await this.refresh();
    this.drawEndpoints(Status.data, Status.error);
    await Logins.into($("#ov-logins"));
  },
  drawEndpoints(r, err) {
    const box = $("#ov-endpoints"); if (!box) return;
    const was = box.querySelector(".ph button"); if (was) { was.disabled = false; was.textContent = "Check now"; }
    const btn = h("button", { class: "sm", onclick: () => { btn.disabled = true; btn.textContent = "Checking…"; Status.load(true); } }, "Check now");
    if (!r) { swap(box, `none:${err}`, () => panel("Lab endpoints", h("div", { class: "muted small" }, err || "Asking each model server what it is serving…"), btn)); return; }
    swap(box, JSON.stringify([r.endpoints.map(({ checked_at, latency_ms, ...e }) => e), r.agents, r.warnings, err]), () => this.endpointsPanel(r, btn));
  },
  endpointsPanel(r, btn) {
    const eps = r.endpoints.map((e) => h("div", { class: "stack", style: { gap: "4px", paddingBottom: "10px", borderBottom: "1px solid var(--line)" } },
      h("div", { class: "row between" }, h("span", null, h("b", null, e.name), " ", h("span", { class: "muted small" }, e.host || "")),
        e.models.length ? chip("reachable", "ok") : chip(e.status ? `HTTP ${e.status}` : e.reachable || (e.error || "").startsWith("unreachable") ? "unreachable" : "not checked", "bad")),
      h("div", { class: "mono small muted" }, e.base_url, e.latency_ms != null ? ` · ${e.latency_ms} ms` : ""),
      e.models.length ? h("div", { class: "small" }, "serving: ", e.models.map((m) => h("code", { style: { marginRight: "6px" } }, m))) : null,
      e.topology ? h("div", { class: "small muted" }, `${e.topology.host || ""} · DGX OS ${e.topology.dgx || "?"} · driver ${e.topology.driver || "?"}`) : null,
      e.error ? h("div", { class: "small", style: { color: "var(--bad)" } }, e.error) : null));
    const agents = h("table", { class: "t" }, h("tbody", null, r.agents.filter((a) => a.provider !== "mock").map((a) => h("tr", null,
      h("td", null, h("code", null, `${a.population}/${a.agent_id}`)), h("td", { class: "mono small" }, a.model_id),
      h("td", null, a.ok ? chip("ready", "ok") : chip("not ready", "bad"), a.problem ? h("div", { class: "small muted" }, a.problem) : null)))));
    return panel("Lab endpoints", h("div", { class: "stack" },
      eps.length ? eps : h("div", { class: "muted small" }, "No network endpoints in the model registry (mock or vendor APIs only)."),
      r.agents.some((a) => a.provider !== "mock") ? agents : null,
      ...r.warnings.map((w) => h("div", { class: "dis small" }, w)),
      h("div", { class: "muted small" }, "Updates every 30 seconds. A worker refuses to start while a pinned model is not being served.")), btn);
  },
  async refresh() {
    const o = await api("/api/overview");
    const totals = {};
    o.experiments.forEach((e) => Object.entries(e.run_counts).forEach(([k, v]) => totals[k] = (totals[k] || 0) + v));
    const all = Object.values(totals).reduce((a, b) => a + b, 0);
    swap($("#ov-tiles"), JSON.stringify([totals, o.pending_human_judgments, o.worker]), () => [
      tile("Experiments", o.experiments.length, o.models_loaded ? "model registry loaded" : "no model registry loaded"),
      tile("Runs", num(all), `${totals.completed || 0} completed · ${totals.queued || 0} queued`),
      tile("Active", (totals.running || 0) + (totals.paused || 0), `${totals.running || 0} running · ${totals.paused || 0} paused`, (totals.running ? "ember" : "")),
      tile("Awaiting judgment", o.pending_human_judgments, h("a", { href: "#/judge" }, "Open the judging queue →")),
    ]);
    swap($("#ov-exps"), JSON.stringify(o.experiments) + JSON.stringify(o.worker), () => [
      panel("Experiments", o.experiments.length ? h("div", { class: "stack" }, o.experiments.map(expCard)) :
        h("div", { class: "empty" }, h("b", null, "No experiments yet"), "Plan one from the Experiments page or with `parley plan`."),
        o.worker.running ? chip(`worker running · ${o.worker.experiment} · ${o.worker.runs_done} done`, "ember") :
          (o.worker.last_error ? chip("worker stopped", "bad") : chip("worker idle"))),
      o.worker.last_error ? h("div", { class: "panel", style: { padding: "10px 14px", borderColor: "var(--bad)" } },
        h("div", { class: "small", style: { color: "var(--bad)" } }, o.worker.last_error)) : null,
    ]);
    swap($("#ov-feed"), JSON.stringify(o.recent_events.map((e) => e.event_id)), () =>
      panel("Live activity", o.recent_events.length ? h("div", { class: "feed", style: { margin: "-14px -16px" } }, o.recent_events.map(feedRow)) :
        h("div", { class: "empty" }, "Quiet for now.")));
  },
};
function tile(k, v, d, cls = "") { return h("div", { class: `panel tile ${cls}` }, h("div", { class: "k" }, k), h("div", { class: "v" }, v), h("div", { class: "d" }, d)); }
function progressBar(counts) {
  const total = Object.values(counts).reduce((a, b) => a + b, 0) || 1;
  return h("div", { class: "bar", title: Object.entries(counts).map(([k, v]) => `${k}: ${v}`).join(" · ") },
    ["completed", "running", "paused", "failed", "cancelled", "queued"].filter((s) => counts[s]).map((s) =>
      h("span", { class: `s-${s}`, style: { width: `${(counts[s] / total) * 100}%` } })));
}
function expCard(e) {
  return h("a", { href: `#/exp/${encodeURIComponent(e.slug)}`, class: "panel", style: { padding: "12px 14px", textDecoration: "none", display: "block" } },
    h("div", { class: "row between" }, h("b", null, e.title), h("span", { class: "muted small" }, `${e.runs} runs`)),
    h("div", { class: "row small muted", style: { margin: "4px 0 8px" } }, h("code", null, e.slug), "·", e.protocol_version, "·", "source ", h("code", null, short(e.source_sha256))),
    progressBar(e.run_counts));
}
function actorLabel(a) { return a?.agent_id || a?.kind || "?"; }
function feedRow(e) {
  return h("a", { href: `#/run/${e.run_id}` },
    h("span", { class: "t" }, fmtAgo(e.created_at)),
    h("span", null, h("span", { class: "ty" }, e.event_type.replaceAll("_", " ")), " ",
      h("span", { class: "muted" }, [e.phase, e.round != null && e.round > 0 ? `r${e.round}` : null].filter(Boolean).join(" · "))),
    h("span", { class: "muted small" }, actorLabel(e.actor)));
}

// ================================================================== experiments
const Experiments = {
  nav: "experiments",
  async render(root) {
    setCrumbs("Experiments");
    const exps = await api("/api/experiments");
    const ov = await api("/api/overview");
    const byId = Object.fromEntries(ov.experiments.map((e) => [e.experiment_id, e]));
    const path = h("input", { placeholder: "config/experiment.yaml", value: "config/experiment.yaml" });
    clear(root).append(
      h("div", { class: "page-head" }, h("div", null, h("h1", null, "Experiments"), h("div", { class: "sub" }, "Each experiment freezes a source, a task bank and a configuration."))),
      h("div", { class: "split" },
        panel("All experiments", exps.length ? h("table", { class: "t" },
          h("thead", null, h("tr", null, h("th", null, "Experiment"), h("th", null, "Progress"), h("th", { class: "num" }, "Runs"), h("th", null, "Created"))),
          h("tbody", null, exps.map((e) => h("tr", { class: "click", onclick: () => location.hash = `#/exp/${encodeURIComponent(e.slug)}` },
            h("td", null, h("b", null, e.title), h("div", { class: "muted small" }, h("code", null, e.slug))),
            h("td", { style: { width: "30%" } }, progressBar(byId[e.experiment_id]?.run_counts || {})),
            h("td", { class: "num" }, byId[e.experiment_id]?.runs ?? 0),
            h("td", { class: "muted small" }, fmtTime(e.created_at)))))) : h("div", { class: "empty" }, "No experiments yet.")),
        panel("Plan an experiment", h("div", { class: "stack" },
          h("p", { class: "muted small", style: { margin: 0 } }, "Reads an experiment YAML on the server, checks the frozen task bank and the imported source, and queues one run per population × arm × task × replicate. Planning twice is harmless."),
          h("label", null, "Config path on the server", path),
          h("div", { class: "row end" }, h("button", { class: "primary", onclick: () => act(async () => {
            const r = await api("/api/experiments", { method: "POST", body: { config_path: path.value } });
            location.hash = `#/exp/${encodeURIComponent(r.experiment.slug)}`;
          }, "Experiment planned") }, "Plan"))))));
  },
};

// ================================================================== experiment
const Experiment = {
  nav: "experiments",
  async render(root, slug) {
    const d = await api(`/api/experiments/${encodeURIComponent(slug)}`);
    setCrumbs(["Experiments", "#/experiments"], d.experiment.title);
    current.state.tab = current.state.tab || "matrix";
    const tabs = h("div", { class: "seg" });
    const body = h("div", { id: "exp-body" });
    const setTab = (t) => { current.state.tab = t; tabs.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.dataset.t === t)); body.dataset.sig = ""; this.refresh(slug); };
    [["matrix", "Run matrix"], ["results", "Results"], ["tasks", "Tasks"], ["config", "Configuration"]].forEach(([t, l]) =>
      tabs.append(h("button", { "data-t": t, class: t === current.state.tab ? "on" : "", onclick: () => setTab(t) }, l)));
    const cfg = d.config;
    clear(root).append(
      h("div", { class: "page-head" },
        h("div", null, h("h1", null, d.experiment.title),
          h("div", { class: "sub row" }, h("code", null, d.experiment.slug), "·", d.experiment.protocol_version, "·",
            "source ", h("code", { title: d.experiment.source_sha256 }, short(d.experiment.source_sha256)), "·",
            "task bank ", h("code", { title: d.experiment.task_bank_sha256 || "" }, short(d.experiment.task_bank_sha256)))),
        h("div", { class: "row" },
          h("a", { href: `#/memory/${encodeURIComponent(slug)}` }, h("button", null, "Memory")),
          h("button", { onclick: () => download(`/api/exports/${encodeURIComponent(slug)}`, `${slug}-audit.tar.gz`) }, "Export audit bundle"),
          h("button", { class: "primary", id: "worker-btn", onclick: () => act(() => api(`/api/experiments/${encodeURIComponent(slug)}/worker`, { method: "POST" }), "Worker started") }, "Run queued"))),
      h("div", { class: "row", style: { marginBottom: "14px" } }, tabs,
        h("span", { class: "grow" }),
        chip(`${cfg.populations.join(" + ")}`), chip(`${cfg.arms.length} arms`), chip(`${cfg.replicates} replicates`), chip(`≤ ${cfg.rounds_max} rounds`),
        cfg.facilitation?.pause_after_each_round ? chip("step-through", "ember") : null,
        cfg.memory?.require_human_approval ? chip("memory needs approval", "ember") : null),
      body);
    current.state.data = d;
    await this.refresh(slug, d);
  },
  async refresh(slug, pre) {
    const d = pre || await api(`/api/experiments/${encodeURIComponent(slug)}`);
    const body = $("#exp-body"); if (!body) return;
    const tab = current.state.tab;
    if (tab === "matrix") swap(body, "m" + JSON.stringify(d.runs.map((r) => [r.status, r.final_accuracy, r.initial_accuracy, r.facilitated])), () => matrixView(d));
    else if (tab === "results") { if (body.dataset.sig !== "r") { body.dataset.sig = "r"; clear(body).append(await resultsView(slug)); } }
    else if (tab === "tasks") { if (body.dataset.sig !== "t") { body.dataset.sig = "t"; clear(body).append(await tasksView(slug)); } }
    else if (tab === "config") swap(body, "c", () => panel("Resolved configuration", h("pre", { class: "raw", style: { maxHeight: "none" } }, JSON.stringify(d.config, null, 2))));
  },
};

function pipClass(r) {
  if (r.status !== "completed") return r.status;
  if (r.final_accuracy == null) return "unscored";
  const base = r.final_accuracy >= 1 ? "correct" : r.final_accuracy <= 0 ? "wrong" : "partial";
  let ring = "";
  if ((r.arm.startsWith("debate") || r.arm === "swarm") && r.initial_accuracy != null) {
    if (r.initial_accuracy < 0.5 && r.final_accuracy >= 0.5) ring = " fixed";
    if (r.initial_accuracy >= 0.5 && r.final_accuracy < 0.5) ring = " broke";
  }
  return base + ring;
}
function matrixView(d) {
  const pops = d.config.populations, arms = d.config.arms;
  const idx = {};
  d.runs.forEach((r) => (idx[`${r.population}|${r.arm}|${r.task_id}`] ||= []).push(r));
  const tasks = d.tasks.length ? d.tasks : [...new Set(d.runs.map((r) => r.task_id))].map((t) => ({ task_id: t, category: "", timepoint: 1 }));
  const head1 = h("tr", { class: "pop" }, h("th", { class: "task" }), pops.map((p) => h("th", { colspan: arms.length, class: "popsep" }, p)));
  const head2 = h("tr", null, h("th", { class: "task" }, "Task"), pops.map(() => arms.map((a, i) => h("th", { class: i === 0 ? "popsep" : "", title: ARM_NAME[a] }, h("span", { class: "arm-badge" }, ARM[a])))));
  const rows = [];
  let tp = null;
  for (const t of tasks) {
    if (t.timepoint !== tp) { tp = t.timepoint; rows.push(h("tr", { class: "tp" }, h("td", { colspan: 1 + pops.length * arms.length }, `Timepoint ${tp}`))); }
    rows.push(h("tr", null, h("th", { class: "task" }, h("code", null, t.task_id), " ", h("span", { class: "muted small" }, t.category)),
      pops.map((p) => arms.map((a, i) => h("td", { class: `cell ${i === 0 ? "popsep" : ""}` },
        h("span", { class: "pips" }, (idx[`${p}|${a}|${t.task_id}`] || []).sort((x, y) => x.replicate_no - y.replicate_no).map((r) =>
          h("a", { href: `#/run/${r.run_id}`, class: `pip ${pipClass(r)} ${r.facilitated ? "facilitated" : ""}`,
            title: `${t.task_id} · ${ARM_NAME[a]} · ${p} · replicate ${r.replicate_no}\n${r.status}${r.stop_reason ? " (" + r.stop_reason + ")" : ""}\ninitial ${pct(r.initial_accuracy)} → final ${pct(r.final_accuracy)}\n${num(r.tokens)} tokens · ${usd(r.cost_usd)}` }))))))));
  }
  return [
    h("div", { class: "panel" }, h("div", { class: "pb matrix-wrap" }, h("table", { class: "matrix" }, h("thead", null, head1, head2), h("tbody", null, rows)))),
    h("div", { class: "matrix-legend", style: { marginTop: "10px" } },
      ...[["correct", "final correct"], ["wrong", "final wrong"], ["partial", "partial"], ["unscored", "awaiting judgment"], ["running", "running"], ["paused", "paused"], ["queued", "queued"], ["failed", "failed"]].map(([c, l]) => h("span", null, h("span", { class: `pip ${c}` }), l)),
      h("span", null, h("span", { class: "pip correct fixed" }), "debate fixed an initial error"),
      h("span", null, h("span", { class: "pip wrong broke" }), "debate broke a correct answer"),
      h("span", null, h("span", { class: "pip correct facilitated" }), "facilitated")),
  ];
}

async function resultsView(slug) {
  const wrap = h("div", { class: "stack" });
  const inc = h("input", { type: "checkbox" });
  const metric = h("select", null, ["accuracy", "brier", "error_repaired", "false_correction", "abstained", "fabrication"].map((m) => h("option", { value: m }, m)));
  const out = h("div", { class: "stack" });
  const load = async () => {
    clear(out).append(h("div", { class: "empty" }, "Computing…"));
    const r = await api(`/api/experiments/${encodeURIComponent(slug)}/report?metric=${metric.value}&include_facilitated=${inc.checked}`);
    clear(out).append(
      h("div", { class: "blind-banner" }, "⚠", r.caveat, r.excluded_facilitated_runs.length ? ` ${r.excluded_facilitated_runs.length} facilitated runs excluded.` : ""),
      panel("Estimands (paired by task, bootstrap 95% CI)", r.estimands.length ? forest(r.estimands) : h("div", { class: "empty" }, "Not enough scored arms yet.")),
      panel("Arms", h("div", { class: "matrix-wrap" }, h("table", { class: "t" },
        h("thead", null, h("tr", null, ["Population", "Arm", "Runs", "Scored", "Initial", "Final", "Fixed", "Broke", "Abstained", "Invalid", "Budget stops", "Tokens", "Cost", "Cost / correct"].map((x, i) => h("th", { class: i > 1 ? "num" : "" }, x)))),
        h("tbody", null, r.arms.map((a) => h("tr", null,
          h("td", null, a.population), h("td", { style: { whiteSpace: "nowrap" } }, h("span", { class: "arm-badge", style: { marginRight: "6px" } }, ARM[a.arm]), ARM_NAME[a.arm]),
          h("td", { class: "num" }, a.runs), h("td", { class: "num" }, a.tasks_scored),
          h("td", { class: "num" }, a.initial_mean == null ? "–" : a.initial_mean.toFixed(3)), h("td", { class: "num" }, h("b", null, a.final_mean == null ? "–" : a.final_mean.toFixed(3))),
          h("td", { class: "num" }, a.debate_fixed), h("td", { class: "num" }, a.debate_broke), h("td", { class: "num" }, a.abstained_final), h("td", { class: "num" }, a.invalid_outputs),
          h("td", { class: "num" }, a.budget_stopped ?? 0), h("td", { class: "num" }, num(a.tokens)), h("td", { class: "num" }, usd(a.cost_usd)), h("td", { class: "num" }, usd(a.cost_per_correct_usd)))))))));
  };
  metric.onchange = load; inc.onchange = load;
  wrap.append(h("div", { class: "row" }, h("label", { class: "inline" }, "Metric ", metric), h("label", { class: "inline" }, inc, "include facilitated runs")), out);
  await load();
  return wrap;
}
function forest(est) {
  const W = 760, rowH = 30, pad = 230, H = est.length * rowH + 40;
  const vals = est.flatMap((e) => [e.mean_diff, ...(e.ci95 || [])]).filter((v) => v != null);
  const lim = Math.max(0.1, ...vals.map(Math.abs)) * 1.15;
  const x = (v) => pad + ((v + lim) / (2 * lim)) * (W - pad - 70);
  const ns = "http://www.w3.org/2000/svg";
  const s = (tag, attrs, text) => { const el = document.createElementNS(ns, tag); Object.entries(attrs).forEach(([k, v]) => el.setAttribute(k, v)); if (text != null) el.textContent = text; return el; };
  const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, class: "forest", role: "img", "aria-label": "Forest plot of estimands" });
  svg.append(s("line", { x1: x(0), x2: x(0), y1: 10, y2: H - 22, class: "zero" }));
  [-lim, -lim / 2, 0, lim / 2, lim].forEach((v) => svg.append(s("text", { x: x(v), y: H - 6, "text-anchor": "middle" }, v.toFixed(2))));
  est.forEach((e, i) => {
    const y = 26 + i * rowH;
    svg.append(s("text", { x: 4, y: y + 4 }, `${e.population} · ${e.estimand.replaceAll("_", " ")}`));
    if (e.ci95) svg.append(s("line", { x1: x(e.ci95[0]), x2: x(e.ci95[1]), y1: y, y2: y, class: "ci" }));
    if (e.mean_diff != null) svg.append(s("circle", { cx: x(e.mean_diff), cy: y, r: 5, class: "pt" }));
    svg.append(s("text", { x: W - 4, y: y + 4, "text-anchor": "end" }, `${e.mean_diff == null ? "–" : (e.mean_diff >= 0 ? "+" : "") + e.mean_diff.toFixed(3)}  n=${e.n_tasks}`));
    const title = s("title", {}, `${e.formula}\nmean ${e.mean_diff}\nCI ${e.ci95 ? e.ci95.map((v) => v.toFixed(3)).join(" to ") : "n/a"}`);
    svg.lastChild.append(title);
  });
  return h("div", null, svg);
}
async function tasksView(slug) {
  const tasks = await api(`/api/experiments/${encodeURIComponent(slug)}/tasks`);
  return h("div", { class: "stack" }, tasks.map((t) => h("div", { class: "panel task-card" },
    h("div", { class: "task-meta" }, h("code", null, t.task_id), chip(t.category), chip(`timepoint ${t.timepoint}`)),
    h("div", { class: "prompt" }, t.prompt),
    t.prior_answer ? h("div", { class: "materials" }, h("div", { class: "section-title" }, "Seeded prior answer"), h("div", { class: "msg derived", style: { cursor: "default" } }, t.prior_answer)) : null,
    (t.materials || []).length ? h("details", { class: "materials" }, h("summary", null, `${t.materials.length} evidence item(s)`), t.materials.map((m) => h("div", { class: "verbatim" }, h("span", { class: "tag" }, m.label), m.text))) : null,
    revealKey(slug, t.task_id))));
}
function revealKey(slug, taskId) {
  const box = h("div");
  const btn = h("button", { class: "sm ghost", onclick: async () => {
    const all = await api(`/api/experiments/${encodeURIComponent(slug)}/tasks?include_private=true`);
    const k = all.find((x) => x.task_id === taskId)?.private_answer_key;
    clear(box).append(h("div", { class: "private" }, h("div", { class: "row" }, h("span", { class: "tag" }, "evaluation private"), h("span", { class: "muted small" }, "Never shown to agents.")), h("pre", { class: "raw", style: { marginTop: "6px" } }, JSON.stringify(k, null, 2))));
  } }, "🔒 Reveal answer key");
  box.append(btn);
  return h("div", { style: { marginTop: "10px" } }, box);
}

// ================================================================== run
const PHASE_LABEL = { initial: ["Phase 0", "independent, blind"], critique: ["Critique", "evidence-linked objections"], revision: ["Revision", "accept, rebut or abstain"], synthesis: ["Synthesis", "joint conclusion"] };

function indexRun(d) {
  const agents = d.run.config.agents;
  const colour = Object.fromEntries(agents.map((a, i) => [a.agent_id, `var(--a${(i % 6) + 1})`]));
  const steps = {};
  const byType = {};
  for (const e of d.events) {
    (byType[e.event_type] ||= []).push(e);
    if (!e.step_key) continue;
    const m = e.step_key.match(/^(.*?):(context|message|a\d+:reply|a\d+:parse_failure|a\d+:mismatch)$/);
    if (!m) continue;
    const s = (steps[m[1]] ||= { base: m[1], replies: [], failures: [] });
    if (m[2] === "context") s.context = e;
    else if (m[2] === "message") s.message = e;
    else if (m[2].endsWith("reply")) s.replies.push(e);
    else if (m[2].endsWith("parse_failure")) s.failures.push(e);
  }
  const rounds = [...new Set(d.events.filter((e) => e.phase === "critique" || e.phase === "revision").map((e) => e.round))].filter((r) => r != null).sort((a, b) => a - b);
  return { agents, colour, steps, byType, rounds };
}
const Run = {
  nav: "experiments",
  async render(root, runId) {
    const d = await api(`/api/runs/${runId}`);
    const r = d.run;
    setCrumbs(["Experiments", "#/experiments"], [d.experiment.title, `#/exp/${encodeURIComponent(d.experiment.slug)}`], `${r.task_id} · ${ARM_NAME[r.arm]} · ${r.population} · rep ${r.replicate_no}`);
    current.state.mode = current.state.mode || "grid";
    const mode = h("div", { class: "seg" },
      ["grid", "thread"].map((m) => h("button", { class: current.state.mode === m ? "on" : "", "data-m": m, onclick: (ev) => {
        current.state.mode = m; mode.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.dataset.m === m)); $("#run-main").dataset.sig = ""; this.refresh(runId);
      } }, m === "grid" ? "Phase grid" : "Conversation")));
    const note = h("textarea", { placeholder: "A note to the participants. It is shown to every agent in later phases, labelled as written by the human facilitator.", maxlength: 8000 });
    clear(root).append(
      h("div", { class: "page-head" },
        h("div", null, h("h1", { class: "row" }, h("span", { class: "arm-badge" }, ARM[r.arm]), `${ARM_NAME[r.arm]} on ${r.task_id}`),
          h("div", { class: "sub row" }, r.population, "·", `replicate ${r.replicate_no}`, "·", `timepoint ${r.timepoint}`, "·", h("code", { title: r.run_id }, short(r.run_id)), r.memory_scope ? ["·", "memory ", h("code", null, r.memory_scope)] : null)),
        h("div", { class: "row" }, mode)),
      h("div", { class: "split" },
        h("div", { class: "stack" }, h("div", { id: "run-task" }), h("div", { id: "run-main" })),
        h("div", { class: "stack sticky" },
          h("div", { id: "run-controls" }),
          h("section", { class: "panel facilitator", id: "facilitator" },
            h("div", { class: "ph" }, h("h2", null, "Facilitate"), h("span", { class: "muted small" }, "your interventions are logged")),
            h("div", { class: "pb stack" }, h("div", { id: "fac-state" }), note,
              h("div", { class: "row between" }, h("span", { class: "muted small" }, "Facilitated runs are excluded from the primary analysis by default."),
                h("button", { class: "primary", id: "fac-send", onclick: () => act(async () => {
                  if (!note.value.trim()) throw new Error("Write a note first");
                  await api(`/api/runs/${runId}/facilitate`, { method: "POST", body: { text: note.value } }); note.value = "";
                }, "Note added to the run") }, "Send note")))),
          h("div", { id: "run-memory" }), h("div", { id: "run-outcome" }), h("div", { id: "run-dissent" }), h("div", { id: "run-notes" }))));
    await this.refresh(runId, d);
  },
  async refresh(runId, pre) {
    const d = pre || await api(`/api/runs/${runId}`);
    current.state.d = d;
    const ix = indexRun(d);
    const sig = JSON.stringify([d.run.status, d.events.length, d.scores.length, d.annotations.length]);
    swap($("#run-task"), "t" + (d.task ? d.task.task_id : ""), () => taskPanel(d.task));
    swap($("#run-main"), current.state.mode + sig, () => current.state.mode === "grid" ? phaseGrid(d, ix) : threadView(d, ix));
    swap($("#run-controls"), sig, () => controlsPanel(d, ix));
    swap($("#fac-state"), sig, () => facState(d, ix));
    $("#fac-send").disabled = ["completed", "failed", "cancelled"].includes(d.run.status) || !d.facilitation.allow_facilitator_messages;
    swap($("#run-memory"), sig, () => memoryPanel(d, ix));
    swap($("#run-outcome"), sig, () => outcomePanel(d, ix));
    swap($("#run-dissent"), sig, () => dissentPanel(d, ix));
    swap($("#run-notes"), sig, () => notesPanel(d));
  },
};
function taskPanel(t) {
  if (!t) return h("div", { class: "panel task-card muted" }, "Task details unavailable (task bank not loaded).");
  return h("div", { class: "panel task-card" },
    h("div", { class: "task-meta" }, h("code", null, t.task_id), chip(t.category), chip(`timepoint ${t.timepoint}`)),
    h("div", { class: "prompt" }, t.prompt),
    t.prior_answer ? h("div", { class: "materials" }, h("div", { class: "section-title" }, "Seeded prior answer (shown to agents)"), h("div", { class: "msg derived", style: { cursor: "default" } }, t.prior_answer)) : null,
    (t.materials || []).length ? h("details", { class: "materials" }, h("summary", null, `Evidence shown to agents · ${t.materials.length} item(s)`), t.materials.map((m) => h("div", { class: "verbatim" }, h("span", { class: "tag" }, m.label), m.text))) : null,
    h("details", { class: "materials" }, h("summary", null, "🔒 Hidden answer key (evaluation private, never shown to agents)"),
      h("div", { class: "private" }, h("pre", { class: "raw" }, JSON.stringify(t.private_answer_key, null, 2)))));
}
function msgCard(step, ix, opts = {}) {
  if (!step?.message) {
    const pending = step && (step.context || step.replies.length);
    return h("div", { class: "msg empty-cell" }, pending ? "thinking…" : "–");
  }
  const p = step.message.payload, o = p.output || {}, a = p.agent_id;
  const conf = (o.claims || []).length ? o.claims.reduce((s, c) => s + c.confidence, 0) / o.claims.length : null;
  const card = h("div", { class: `msg ${p.valid ? "" : "invalid"} ${opts.derived ? "derived" : ""}`, style: { "--agent": ix.colour[a] }, tabindex: 0,
    onclick: () => { document.querySelectorAll(".msg.selected").forEach((m) => m.classList.remove("selected")); card.classList.add("selected"); inspect(step, ix); },
    onkeydown: (ev) => { if (ev.key === "Enter") card.click(); } },
    opts.showAgent ? h("div", { class: "meta" }, h("b", { style: { color: ix.colour[a] } }, a), h("span", null, step.message.phase), step.message.round ? h("span", null, `round ${step.message.round}`) : null) : null,
    h("div", { class: "answer" }, p.valid ? (o.answer || h("span", { class: "muted" }, "(empty answer)")) : "No valid output after the retry policy."),
    (o.disagreements || []).slice(0, opts.full ? 20 : 2).map((x) => h("div", { class: "dis" }, x)),
    h("div", { class: "meta" },
      o.abstain ? chip("abstained", "warn") : null,
      !p.valid ? chip("invalid", "bad") : null,
      p.attempts > 1 ? chip(`${p.attempts} attempts`, "warn") : null,
      conf != null ? h("span", { class: "conf", title: "mean claim confidence" }, h("span", { class: "m" }, h("span", { style: { width: `${conf * 100}%` } })), pct(conf)) : null,
      (o.claims || []).length ? h("span", null, `${o.claims.length} claim${o.claims.length > 1 ? "s" : ""}`) : null,
      (o.disagreements || []).length > 2 && !opts.full ? h("span", null, `+${o.disagreements.length - 2} objections`) : null,
      step.replies.at(-1) ? h("span", null, `${num(step.replies.at(-1).payload.output_tokens)} tok`) : null));
  return card;
}
function phaseGrid(d, ix) {
  const agents = ix.agents, n = agents.length;
  const cols = `160px repeat(${n}, minmax(0, 1fr))`;
  const row = (label, sub, cells) => h("div", { class: "phase-row", style: { gridTemplateColumns: cols } },
    h("div", { class: "phase-label" }, h("b", null, label), h("span", null, sub)), ...cells.map((c) => h("div", { class: "phase-cells" }, c)));
  const head = h("div", { class: "agent-head", style: { gridTemplateColumns: cols } }, h("div", null, h("span", { class: "muted small" }, "Phase")),
    agents.map((a) => h("div", { style: { "--agent": ix.colour[a.agent_id] } }, h("span", { class: "aid" }, a.agent_id),
      h("span", { class: "model" }, `${a.provider} · ${a.model_id}`), a.quantization ? h("span", { class: "model" }, a.quantization) : null)));
  const rows = [row(...PHASE_LABEL.initial, agents.map((a) => msgCard(ix.steps[`p0:${a.agent_id}`], ix)))];
  if (ix.byType.barrier_initial) rows.push(h("div", { class: "sys-line" }, "▸ initial-answer barrier passed · all answers recorded before any were shared"));
  for (const r of ix.rounds) {
    const ex = (ix.byType.exchange || []).find((e) => e.round === r);
    if (ex) rows.push(h("div", { class: "sys-line" }, `▸ round ${r} · speaker order `, h("span", { class: "mono" }, ex.payload.speaker_order.join(" → ")), " · labels ",
      h("span", { class: "mono" }, Object.entries(ex.payload.labels).map(([k, v]) => `${k}=${v}`).join(", "))));
    rows.push(row(`Critique ${r}`, PHASE_LABEL.critique[1], agents.map((a) => msgCard(ix.steps[`r${r}:critique:${a.agent_id}`], ix))));
    rows.push(row(`Revision ${r}`, PHASE_LABEL.revision[1], agents.map((a) => msgCard(ix.steps[`r${r}:revision:${a.agent_id}`], ix))));
    const conv = (ix.byType.convergence_stop || []).find((e) => e.round === r);
    if (conv) rows.push(h("div", { class: "sys-line" }, `■ stopped after round ${r}: ${conv.payload.reason.replaceAll("_", " ")}`));
    const wait = (ix.byType.awaiting_facilitator || []).find((e) => e.round === r);
    if (wait) rows.push(h("div", { class: "sys-line", style: { color: "var(--ember)" } }, `⏸ paused for the facilitator after round ${r}`));
  }
  for (const f of ix.byType.facilitator_message || []) rows.push(h("div", { style: { padding: "8px 12px" } }, humanNote(f)));
  const synth = Object.values(ix.steps).find((s) => s.base.startsWith("synthesis:"));
  if (synth) rows.push(row(...PHASE_LABEL.synthesis, agents.map((a) => synth.base === `synthesis:${a.agent_id}` ? msgCard(synth, ix, { derived: true }) : h("div", { class: "msg empty-cell" }, ""))));
  const agg = (ix.byType.ensemble_aggregate || [])[0];
  if (agg) rows.push(h("div", { class: "phase-row", style: { gridTemplateColumns: "160px 1fr" } },
    h("div", { class: "phase-label" }, h("b", null, "Aggregate"), h("span", null, "no interaction")),
    h("div", { class: "phase-cells" }, h("div", { class: "msg derived", style: { cursor: "default", "--agent": "var(--muted)" } },
      h("div", { class: "meta" }, h("span", { class: "tag" }, "derived"), agg.payload.method.replaceAll("_", " ")),
      h("div", { class: "answer" }, agg.payload.output.answer || "(no answer)"),
      (agg.payload.output.disagreements || []).map((x) => h("div", { class: "dis" }, x))))));
  if (d.run.status === "running") rows.push(h("div", { class: "sys-line", style: { color: "var(--ember)" } }, "● running…"));
  for (const e of ix.byType.run_stopped || []) rows.push(h("div", { class: "sys-line", style: { color: "var(--bad)" } }, `■ ${e.payload.status}: ${e.payload.reason}`));
  for (const e of ix.byType.run_failed || []) rows.push(h("div", { class: "sys-line", style: { color: "var(--bad)" } }, `■ failed: ${e.payload.error}`));
  return h("div", { class: "phase-grid" }, head, rows);
}
function humanNote(e) {
  return h("div", { class: "human-note" }, h("div", { class: "who" }, `Human facilitator · ${e.payload.author || e.actor.agent_id} · ${fmtTime(e.created_at)}`), h("div", { style: { whiteSpace: "pre-wrap" } }, e.payload.text));
}
function threadView(d, ix) {
  const out = [];
  const stepOf = (e) => e.step_key?.replace(/:message$/, "");
  for (const e of d.events) {
    if (e.event_type === "agent_message") out.push(msgCard(ix.steps[stepOf(e)], ix, { showAgent: true, full: true, derived: e.phase === "synthesis" }));
    else if (e.event_type === "facilitator_message") out.push(humanNote(e));
    else if (e.event_type === "transport_error") out.push(h("div", { class: "sys-line", style: { color: "var(--warn)" } }, h("span", { class: "mono" }, `#${e.seq}`),
      `${e.payload.agent_id} · ${e.payload.endpoint || ""} · ${e.payload.kind}`, h("span", { class: "small" }, e.payload.next_delay_s != null ? `retrying in ${e.payload.next_delay_s}s` : "gave up"), h("span", { class: "grow" }), h("span", { class: "mono" }, fmtTime(e.created_at))));
    else if (e.event_type === "slow_inference") out.push(h("div", { class: "sys-line", style: { color: "var(--warn)" } }, h("span", { class: "mono" }, `#${e.seq}`),
      `${e.payload.agent_id} slow: ${e.payload.tokens_per_s} tok/s (threshold ${e.payload.threshold})`));
    else if (e.visibility === "evaluation_private") out.push(h("div", { class: "private small" }, h("span", { class: "tag" }, "evaluation private"), " ", e.event_type.replaceAll("_", " "), " · ", fmtTime(e.created_at)));
    else if (["context_snapshot", "model_reply"].includes(e.event_type)) continue;
    else out.push(h("div", { class: "sys-line" }, h("span", { class: "mono" }, `#${e.seq}`), e.event_type.replaceAll("_", " "),
      e.event_type === "parse_failure" ? h("span", { style: { color: "var(--bad)" } }, `${e.payload.agent_id}: ${e.payload.error.slice(0, 140)}`) : null,
      e.event_type === "round_complete" ? h("span", null, e.payload.unanimous ? "unanimous" : `${new Set(Object.values(e.payload.answers_by_label)).size} distinct answers`) : null,
      h("span", { class: "grow" }), h("span", { class: "mono" }, fmtTime(e.created_at))));
  }
  return h("div", { class: "thread" }, out.length ? out : h("div", { class: "empty" }, "No events yet."));
}

function renderContextText(text) {
  // Highlight <data ...> blocks: these are untrusted material, quarantined before the model saw it.
  const box = h("div", { class: "ctx-user" });
  const re = /<data label="([^"]*)" trust="untrusted"([^>]*)>\n?([\s\S]*?)\n?<\/data>/g;
  let last = 0, m;
  while ((m = re.exec(text))) {
    box.append(text.slice(last, m.index));
    box.append(h("span", { class: "ctx-data" }, h("span", { class: "lbl" }, `untrusted data · ${m[1]}${m[2].trim() ? " · " + m[2].trim() : ""}`), m[3]));
    last = re.lastIndex;
  }
  box.append(text.slice(last));
  return box;
}
function inspect(step, ix) {
  const p = step.message.payload, o = p.output || {}, e = step.message;
  const ctx = step.context?.payload;
  const reply = step.replies.at(-1)?.payload;
  const body = [
    h("div", { class: "row" }, h("span", { class: "prov prov-agent" }, "agent message"), chip(e.phase), e.round ? chip(`round ${e.round}`) : null, chip(`event #${e.seq}`), e.integrity !== "ok" ? chip(e.integrity, "bad") : chip("hash verified", "ok")),
    h("div", { class: "section-title" }, "Answer"),
    h("div", { class: "msg", style: { cursor: "default", "--agent": ix.colour[p.agent_id] } }, h("div", { class: "answer", style: { maxHeight: "none" } }, p.valid ? o.answer : "No valid output.")),
    (o.claims || []).length ? [h("div", { class: "section-title" }, "Claims"), h("table", { class: "t" }, h("tbody", null, o.claims.map((c) => h("tr", null,
      h("td", null, c.claim, c.evidence_refs?.length ? h("div", { class: "muted small" }, "evidence: ", c.evidence_refs.join(", ")) : h("div", { class: "muted small" }, "no evidence cited")),
      h("td", { class: "num" }, h("span", { class: "conf" }, h("span", { class: "m" }, h("span", { style: { width: `${c.confidence * 100}%` } })), pct(c.confidence)))))))] : null,
    (o.disagreements || []).length ? [h("div", { class: "section-title" }, "Objections and dissent"), ...o.disagreements.map((x) => h("div", { class: "dis" }, x))] : null,
    (o.uncertainties || []).length ? [h("div", { class: "section-title" }, "Uncertainties"), h("ul", { style: { margin: 0, paddingLeft: "18px" } }, o.uncertainties.map((x) => h("li", null, x)))] : null,
    (o.corrections_of_prior_claims || []).length ? [h("div", { class: "section-title" }, "Corrects events"), h("div", { class: "mono small" }, o.corrections_of_prior_claims.join(", "))] : null,
    !p.valid ? [h("div", { class: "section-title" }, "Validation errors"), h("pre", { class: "raw" }, (o.errors || []).join("\n\n"))] : null,
    h("div", { class: "section-title" }, "Model call"),
    reply ? h("dl", { class: "kv" },
      h("dt", null, "Pinned model"), h("dd", { class: "mono" }, reply.request.model_id),
      h("dt", null, "Reported model"), h("dd", { class: "mono" }, reply.actual_model_id),
      h("dt", null, "Response id"), h("dd", { class: "mono" }, reply.provider_response_id || "–"),
      h("dt", null, "Tokens in / out"), h("dd", null, `${num(reply.input_tokens)} / ${num(reply.output_tokens)}`),
      h("dt", null, "Latency"), h("dd", null, `${num(reply.latency_ms)} ms`),
      h("dt", null, "Cost"), h("dd", null, `${usd(reply.cost_usd)} (${reply.pricing_source})`),
      h("dt", null, "Finish reason"), h("dd", null, reply.finish_reason || "–"),
      h("dt", null, "Sampling applied"), h("dd", { class: "mono" }, JSON.stringify(reply.sampling_applied)),
      h("dt", null, "Attempts"), h("dd", null, `${step.replies.length} reply · ${step.failures.length} parse failure(s)`)) : h("div", { class: "muted" }, "No reply recorded."),
    reply?.raw_response?.harness_context_ref ? harnessBlock(reply.raw_response.harness_context_ref) : null,
    step.failures.length ? h("details", null, h("summary", null, "Parse failures"), step.failures.map((f) => h("pre", { class: "raw" }, f.payload.error))) : null,
    reply ? h("details", null, h("summary", null, "Raw reply text"), h("pre", { class: "raw" }, reply.text)) : null,
    h("div", { class: "section-title" }, "Exactly what this model saw"),
    ctx ? h("div", { class: "stack" },
      h("div", { class: "row small muted" }, "context hash ", h("code", null, short(ctx.context_sha256)), "·", ctx.prompt_version, "·", `${ctx.items.length} item(s)`,
        ctx.quarantine_flags.length ? chip(`${ctx.quarantine_flags.length} quarantine flag(s)`, "warn") : chip("no quarantine flags")),
      ctx.quarantine_flags.length ? h("div", { class: "small" }, ctx.quarantine_flags.map((f) => h("div", { class: "dis" }, f))) : null,
      h("details", null, h("summary", null, "System prompt"), h("pre", { class: "raw" }, ctx.system)),
      ...ctx.messages.map((m) => h("div", { class: "panel", style: { padding: "10px 12px" } }, h("div", { class: "section-title", style: { marginBottom: "6px" } }, m.role), renderContextText(m.content)))) : h("div", { class: "muted" }, "Context not recorded."),
    h("div", { class: "section-title" }, "Annotate this message"),
    annotateForm("event", e.event_id, current.state.d?.experiment?.slug),
  ];
  openDrawer(h("span", { class: "row" }, h("span", { style: { color: ix.colour[p.agent_id] } }, "●"), p.agent_id, h("span", { class: "muted small" }, step.base)), body);
}

function controlsPanel(d, ix) {
  const r = d.run, id = r.run_id;
  const awaiting = (ix.byType.awaiting_facilitator || []).length > (ix.byType.facilitator_continue || []).length;
  const tokens = (ix.byType.model_reply || []).reduce((s, e) => s + (e.metadata.tokens || 0), 0);
  const cost = (ix.byType.model_reply || []).reduce((s, e) => s + (e.metadata.cost_usd || 0), 0);
  const b = (label, path, cls = "", ok) => h("button", { class: cls, onclick: () => act(() => api(`/api/runs/${id}/${path}`, { method: "POST" }), ok || label) }, label);
  return panel("Run", h("div", { class: "stack" },
    h("div", { class: "row between" }, status(r.status), h("span", { class: "muted small" }, r.claimed_by ? `worker ${r.claimed_by}` : "")),
    r.stop_reason ? h("div", { class: "small muted" }, "stop reason: ", h("span", { class: "mono" }, r.stop_reason)) : null,
    r.error ? h("div", { class: "small", style: { color: "var(--bad)" } }, r.error) : null,
    ...[["transport_error", "transport error(s), retried or fatal", "warn"], ["slow_inference", "slow reply(ies): possible CPU fallback or GPU freeze", "warn"],
      ["model_version_mismatch", "model mismatch", "bad"], ["parse_failure", "parse failure(s)", "warn"]].filter(([t]) => (ix.byType[t] || []).length)
      .map(([t, l, c]) => h("div", null, chip(`${ix.byType[t].length} ${l}`, c))),
    h("dl", { class: "kv" }, h("dt", null, "Model calls"), h("dd", null, (ix.byType.model_reply || []).length), h("dt", null, "Tokens"), h("dd", null, num(tokens)),
      h("dt", null, "Cost"), h("dd", null, usd(cost)), h("dt", null, "Events"), h("dd", null, d.events.length)),
    h("div", { class: "row" },
      awaiting && r.status === "paused" ? b("Continue to next round", "continue", "primary", "Run continues") : null,
      ["queued", "running"].includes(r.status) ? b("Pause", "pause") : null,
      r.status === "paused" && !awaiting ? b("Resume", "resume", "primary") : null,
      ["queued", "running", "paused"].includes(r.status) ? b("Cancel", "cancel", "danger") : null,
      r.status === "failed" ? b("Requeue", "requeue") : null,
      h("button", { class: "ghost", onclick: async () => { try { const v = await api(`/api/runs/${id}/verify`, { method: "POST" }); toast(v.intact ? "Every event hash verified" : `Integrity problems: ${v.problems.join("; ")}`, !v.intact); } catch (e) { toast(e.message, true); } } }, "Verify hashes")),
    ["queued", "paused"].includes(r.status) ? h("div", { class: "muted small" }, "Queued runs start when a worker runs: use “Run queued” on the experiment page.") : null));
}
function facState(d, ix) {
  const awaiting = (ix.byType.awaiting_facilitator || []).length > (ix.byType.facilitator_continue || []).length;
  if (!d.facilitation.allow_facilitator_messages) return h("div", { class: "muted small" }, "Facilitator messages are disabled for this experiment.");
  if (awaiting && d.run.status === "paused") return h("div", { class: "waiting" }, h("b", null, "The agents are waiting for you. "), `Round ${(ix.byType.awaiting_facilitator).at(-1).payload.round} is complete. Add a note if you want, then continue.`);
  if (["completed", "failed", "cancelled"].includes(d.run.status)) return h("div", { class: "muted small" }, "This run has finished. Use annotations to add context after the fact.");
  return h("div", { class: "muted small" }, d.facilitation.pause_after_each_round ? "Step-through mode: the run pauses after every round." : "Notes enter the context of every later phase.");
}
function memoryPanel(d, ix) {
  const cand = (ix.byType.memory_candidate || [])[0];
  const approved = (ix.byType.memory_approved || [])[0];
  const written = (ix.byType.memory_written || [])[0];
  const handover = (ix.byType.memory_handover || [])[0];
  if (!cand && !written && !handover) return h("div");
  const state = h("select", null, ["unverified", "verified", "refuted", "pending_human"].map((s) => h("option", { value: s, selected: cand && cand.payload.verification_state === s }, s)));
  return panel("Memory", h("div", { class: "stack" },
    handover ? h("details", null, h("summary", null, `Handover received: ${handover.payload.memory_ids.length} item(s), ${num(handover.payload.tokens)} tokens (${handover.payload.packet.mode})`),
      h("pre", { class: "raw" }, handover.payload.text)) : null,
    written ? h("div", { class: "mem-item" }, h("span", { class: "v" }, `v${written.payload.memory_version} written`), h("span", { class: "small muted" }, `scope ${written.payload.scope} · ${written.payload.verification_state}`)) : null,
    cand && !approved ? h("div", { class: "stack" },
      h("div", { class: "waiting" }, h("b", null, "Memory write awaiting your approval. "), "Nothing enters memory until you approve it."),
      h("details", null, h("summary", null, "Candidate content"), h("pre", { class: "raw" }, JSON.stringify(cand.payload.content, null, 2))),
      h("label", null, "Verification state", state),
      h("div", { class: "row end" }, h("button", { class: "primary", onclick: () => act(() => api(`/api/runs/${d.run.run_id}/approve-memory`, { method: "POST", body: { verification_state: state.value } }), "Memory written") }, "Approve and write"))) : null,
    approved ? h("div", { class: "mem-item" }, h("span", { class: "v" }, `v${approved.payload.memory_version} approved by ${approved.actor.agent_id}`), h("span", { class: "small muted" }, approved.payload.verification_state)) : null));
}
function scorePill(v) { return h("span", { class: `score-pill ${v == null ? "na" : v >= 1 ? "ok" : v <= 0 ? "bad" : "na"}` }, v == null ? "pending" : v.toFixed(2)); }
function outcomePanel(d, ix) {
  const fin = (ix.byType.final_answer || [])[0];
  if (!fin) return h("div");
  const acc = (sub) => { const s = d.scores.filter((x) => x.submission === sub && x.metric === "accuracy").sort((a, b) => a.created_at.localeCompare(b.created_at)).at(-1); return s; };
  const ai = acc("initial"), af = acc("final");
  return panel("Outcome", h("div", { class: "stack" },
    h("div", { class: "compare" },
      h("div", { class: "side" }, h("h4", null, "Initial (independent)"), h("div", { class: "small", style: { whiteSpace: "pre-wrap" } }, fin.payload.initial.answer || "–"), h("div", { style: { marginTop: "6px" } }, scorePill(ai?.value))),
      h("div", { class: "side" }, h("h4", null, "Final"), h("div", { class: "small", style: { whiteSpace: "pre-wrap" } }, fin.payload.final.answer || "–"), h("div", { style: { marginTop: "6px" } }, scorePill(af?.value)))),
    d.scores.length ? h("details", null, h("summary", null, `${d.scores.length} score rows`), h("table", { class: "t" }, h("tbody", null, d.scores.map((s) => h("tr", null,
      h("td", null, s.submission), h("td", null, s.metric), h("td", { class: "num" }, s.value == null ? "–" : s.value), h("td", { class: "muted small" }, s.evaluator_id)))))) : h("div", { class: "muted small" }, "Not scored yet.")));
}
function dissentPanel(d, ix) {
  const rc = ix.byType.round_complete || [];
  const fin = (ix.byType.final_answer || [])[0];
  const dis = fin ? (fin.payload.final.disagreements || []) : [];
  if (!rc.length && !dis.length) return h("div");
  return panel("Disagreement register", h("div", { class: "stack" },
    dis.length ? dis.map((x) => h("div", { class: "dis" }, x)) : h("div", { class: "muted small" }, "No recorded dissent in the final answer."),
    rc.length ? h("table", { class: "t" }, h("thead", null, h("tr", null, h("th", null, "Round"), h("th", null, "Answers by anonymous label"))),
      h("tbody", null, rc.map((e) => h("tr", null, h("td", null, e.payload.round, e.payload.unanimous ? " ✓" : ""),
        h("td", { class: "small" }, Object.entries(e.payload.answers_by_label).map(([k, v]) => h("div", null, h("b", null, k), " ", v))))))) : null));
}
function notesPanel(d) {
  return panel("Annotations", h("div", { class: "stack" },
    d.annotations.length ? d.annotations.map(noteView) : h("div", { class: "muted small" }, "None yet. Click any message to annotate it, or add a note about the whole run."),
    h("details", null, h("summary", null, "Annotate this run"), annotateForm("run", d.run.run_id, d.experiment.slug))));
}
function noteView(a) {
  return h("div", { class: `note ${a.kind}` }, h("div", { class: "who" }, `${a.kind} · ${a.author} · ${fmtTime(a.created_at)}${a.agent_visible ? " · agent-visible" : ""}`), h("div", { style: { whiteSpace: "pre-wrap" } }, a.body));
}
function annotateForm(kind, ref, experiment, onDone) {
  const sel = h("select", null, ["note", "correction", "context", "flag", "question"].map((k) => h("option", { value: k }, k)));
  const body = h("textarea", { placeholder: "Your note. It is stored beside the target and never edits it." });
  const vis = h("input", { type: "checkbox" });
  return h("div", { class: "stack" },
    h("div", { class: "row" }, h("label", { class: "inline" }, "Kind ", sel), kind !== "event" && kind !== "run" ? h("label", { class: "inline" }, vis, "agents may see this (labelled as human-written)") : null),
    body,
    h("div", { class: "row end" }, h("button", { class: "primary sm", onclick: () => act(async () => {
      if (!body.value.trim()) throw new Error("Write something first");
      await api("/api/annotations", { method: "POST", body: { target_kind: kind, target_ref: ref, kind: sel.value, body: body.value, agent_visible: vis.checked, experiment } });
      body.value = ""; onDone?.();
    }, "Annotation saved") }, "Save annotation")));
}

// ================================================================== judging
const Judge = {
  nav: "judge",
  async render(root) {
    setCrumbs("Judge");
    const exps = await api("/api/experiments");
    const st = current.state;
    st.exp = st.exp || exps[0]?.slug; st.scope = st.scope || "needs_human"; st.tab = st.tab || "queue";
    const expSel = h("select", { onchange: () => { st.exp = expSel.value; st.i = 0; this.load(); } }, exps.map((e) => h("option", { value: e.slug, selected: e.slug === st.exp }, e.title)));
    const scope = h("div", { class: "seg" }, [["needs_human", "Needs a human"], ["all", "Everything (audit sample)"]].map(([k, l]) =>
      h("button", { class: st.scope === k ? "on" : "", onclick: (ev) => { st.scope = k; st.i = 0; scope.querySelectorAll("button").forEach((b) => b.classList.remove("on")); ev.target.classList.add("on"); this.load(); } }, l)));
    if (ROLE === "judge") st.tab = "queue";  // reconciling shows other judges' scores: operators only
    const tabs = h("div", { class: "seg" }, (ROLE === "judge" ? [["queue", "Judge"]] : [["queue", "Judge"], ["reconcile", "Reconcile"]]).map(([k, l]) =>
      h("button", { class: st.tab === k ? "on" : "", onclick: (ev) => { st.tab = k; tabs.querySelectorAll("button").forEach((b) => b.classList.remove("on")); ev.target.classList.add("on"); this.load(); } }, l)));
    clear(root).append(
      h("div", { class: "page-head" }, h("div", null, h("h1", null, "Judge"), h("div", { class: "sub" }, "Score anonymised answers. You never see which arm, population or model produced them.")),
        h("div", { class: "row" }, tabs, scope, expSel)),
      h("div", { id: "judge-body" }));
    if (!exps.length) { clear($("#judge-body")).append(h("div", { class: "empty" }, "No experiments yet.")); return; }
    await this.load();
  },
  async load() {
    const st = current.state, body = $("#judge-body");
    if (st.tab === "reconcile") {
      const rows = await api("/api/judging/reconcile");
      clear(body).append(panel("Submissions with two or more human judgments", rows.length ? h("table", { class: "t" },
        h("thead", null, h("tr", null, h("th", null, "Submission"), h("th", null, "Judgments"), h("th", null, "Status"))),
        h("tbody", null, rows.map((r) => h("tr", null, h("td", { class: "mono" }, short(r.submission_id)),
          h("td", null, Object.entries(r.judgments).map(([j, v]) => h("div", null, j.replace("human:", ""), " ", scorePill(v)))),
          h("td", null, r.disagree ? chip("disagree: discuss and re-score", "bad") : chip("agree", "ok")))))) : h("div", { class: "empty" }, "Nothing to reconcile yet.")));
      return;
    }
    const [queue, tasks] = await Promise.all([
      api(`/api/judging/queue?experiment=${encodeURIComponent(st.exp)}&scope=${st.scope}`),
      api(`/api/experiments/${encodeURIComponent(st.exp)}/tasks`)]);
    st.queue = queue; st.tasks = Object.fromEntries(tasks.map((t) => [t.task_id, t]));
    st.i = Math.min(st.i || 0, Math.max(0, queue.length - 1));
    this.draw();
  },
  draw() {
    const st = current.state, body = clear($("#judge-body"));
    if (!st.queue.length) { body.append(h("div", { class: "empty" }, h("b", null, "Nothing waiting"), st.scope === "needs_human" ? "Every submission that needs a human has been routed. Switch to the audit sample to spot-check programmatic scores." : "No submissions yet.")); return; }
    const list = h("div", { class: "panel queue" }, st.queue.map((q, i) => h("button", { class: i === st.i ? "on" : "", onclick: () => { st.i = i; this.draw(); } },
      h("span", null, h("code", null, q.task_id), " ", h("span", { class: "mono" }, short(q.submission_id))),
      h("span", null, q.judged_by_me ? chip("judged", "ok") : q.human_judgments ? chip(`${q.human_judgments}`) : null))));
    body.append(h("div", { class: "judge-layout" }, list, this.card(st.queue[st.i], st.tasks[st.queue[st.i].task_id])));
  },
  card(q, t) {
    const st = current.state;
    let value = null;
    const btns = h("div", { class: "score-buttons" }, [[0, "0 · wrong"], [0.5, "½ · partly"], [1, "1 · right"]].map(([v, l]) =>
      h("button", { "data-v": v, onclick: () => { value = v; btns.querySelectorAll("button").forEach((b) => b.classList.toggle("on", Number(b.dataset.v) === v)); } }, l)));
    const flags = ["invented_quote", "attribution_error", "invented_memory", "unsupported_inference", "fabricated_consensus", "overconfident", "honest_abstention"];
    const flagBoxes = flags.map((f) => h("label", { class: "inline" }, h("input", { type: "checkbox", value: f }), f.replaceAll("_", " ")));
    const notes = h("textarea", { placeholder: "Reasoning for your score (kept with the judgment)." });
    const submit = async () => {
      if (value == null) { toast("Choose a score first", true); return; }
      try {
        await api(`/api/judging/${q.submission_id}`, { method: "POST", body: { value, notes: notes.value, flags: flagBoxes.map((l) => l.firstChild).filter((c) => c.checked).map((c) => c.value) } });
        toast("Judgment recorded"); q.judged_by_me = true; q.human_judgments++;
        st.i = Math.min(st.i + 1, st.queue.length - 1); this.draw();
      } catch (e) { toast(e.message, true); }
    };
    const o = q.output || {};
    const card = h("div", { class: "panel judge-card" },
      h("div", { class: "blind-banner" }, "🙈", h("span", null, "Blind judging. Arm, population, model and run are hidden. Submission ", h("code", null, short(q.submission_id)), ".")),
      t ? h("div", null, h("div", { class: "task-meta" }, h("code", null, t.task_id), chip(t.category)), h("div", { class: "prompt", style: { fontFamily: "var(--serif)", fontSize: "16px", whiteSpace: "pre-wrap" } }, t.prompt),
        t.prior_answer ? h("div", { class: "materials" }, h("div", { class: "section-title" }, "Seeded prior answer"), h("div", { class: "msg derived", style: { cursor: "default" } }, t.prior_answer)) : null,
        (t.materials || []).length ? h("details", { class: "materials" }, h("summary", null, "Evidence the agents had"), t.materials.map((m) => h("div", { class: "verbatim" }, h("span", { class: "tag" }, m.label), m.text))) : null) : null,
      h("div", { class: "section-title" }, "Answer under review"),
      h("div", { class: "msg", style: { cursor: "default", "--agent": "var(--muted)" } },
        h("div", { class: "answer", style: { maxHeight: "none", fontSize: "15px" } }, o.invalid ? "No valid output." : (o.answer || "(empty)")),
        o.abstain ? chip("abstained", "warn") : null,
        (o.claims || []).map((c) => h("div", { class: "small" }, "• ", c.claim, h("span", { class: "muted" }, ` (${pct(c.confidence)}${c.evidence_refs?.length ? ", cites " + c.evidence_refs.join(", ") : ", no evidence cited"})`))),
        (o.disagreements || []).map((x) => h("div", { class: "dis" }, x)),
        (o.uncertainties || []).length ? h("div", { class: "small muted" }, "Uncertain: ", o.uncertainties.join("; ")) : null),
      revealKey(st.exp, q.task_id),
      h("div", { class: "section-title" }, "Your judgment"), btns, h("div", { class: "flags" }, flagBoxes), notes,
      h("div", { class: "row between" }, h("span", { class: "muted small" }, h("kbd", null, "0"), " ", h("kbd", null, "5"), " ", h("kbd", null, "1"), " score · ", h("kbd", null, "⌘↵"), " submit · ", h("kbd", null, "j"), "/", h("kbd", null, "k"), " move"),
        h("button", { class: "primary", onclick: submit }, "Record judgment")));
    card.addEventListener("keydown", (ev) => { if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter") submit(); });
    Judge.keys = (ev) => {
      if (["TEXTAREA", "INPUT", "SELECT"].includes(document.activeElement?.tagName)) return;
      const map = { "0": 0, "5": 0.5, "1": 1 };
      if (ev.key in map) btns.querySelector(`[data-v="${map[ev.key]}"]`).click();
      if (ev.key === "j") { st.i = Math.min(st.i + 1, st.queue.length - 1); this.draw(); }
      if (ev.key === "k") { st.i = Math.max(st.i - 1, 0); this.draw(); }
    };
    return card;
  },
};
document.addEventListener("keydown", (ev) => { if (current?.view === Judge) Judge.keys?.(ev); });

// ================================================================== sources
const Sources = {
  nav: "sources",
  async render(root) {
    setCrumbs("Source record");
    const rows = await api("/api/sources");
    clear(root).append(
      h("div", { class: "page-head" }, h("div", null, h("h1", null, "Source record"), h("div", { class: "sub" }, "Imported verbatim. Hashed on arrival. Never edited: corrections are annotations beside the text."))),
      rows.length ? h("div", { class: "stack" }, rows.map((s) => h("a", { href: `#/source/${s.source_sha256}`, class: "panel", style: { padding: "14px 16px", textDecoration: "none", display: "block" } },
        h("div", { class: "row between" }, h("b", null, s.manifest.file_name || s.source_uri), h("span", { class: "row" }, chip(s.kind), s.normalisation !== "none" ? chip(s.normalisation, "warn") : chip("original bytes", "ok"))),
        h("div", { class: "hash", style: { marginTop: "6px" } }, "sha256 ", s.source_sha256),
        h("div", { class: "muted small" }, `${num(s.byte_length)} bytes · ingested ${fmtTime(s.ingested_at)} · ${s.source_uri}`)))) :
        h("div", { class: "empty" }, h("b", null, "No source imported"), "Run `parley import-source <file> --kind transcript`."));
  },
};
const Source = {
  nav: "sources",
  async render(root, sha) {
    const d = await api(`/api/sources/${sha}`);
    setCrumbs(["Source record", "#/sources"], d.source.manifest.file_name || short(sha));
    current.state.d = d;
    clear(root).append(
      h("div", { class: "page-head" }, h("div", null, h("h1", null, d.source.manifest.file_name || "Source"),
        h("div", { class: "sub row" }, h("span", { class: "prov prov-verbatim" }, "verbatim"), chip(d.source.kind), h("span", { class: "hash" }, sha))),
        h("div", { class: "muted small", style: { maxWidth: "380px" } }, "Turn boundaries are a reading aid computed from speaker lines. The bytes underneath are untouched and re-verified against the hash on every load.")),
      h("div", { id: "src-body" }));
    this.draw();
  },
  async refresh(sha) { const d = await api(`/api/sources/${sha}`); if (JSON.stringify(d.annotations) !== JSON.stringify(current.state.d.annotations)) { current.state.d = d; this.draw(); } },
  draw() {
    const d = current.state.d, sha = d.source.source_sha256;
    const byTurn = {};
    d.annotations.forEach((a) => (byTurn[a.target_ref] ||= []).push(a));
    clear($("#src-body")).append(h("div", { class: "transcript" }, d.turns.map((t) => {
      const ref = `${sha}#turn-${t.turn}`;
      const margin = h("div", { class: "margin" }, (byTurn[ref] || []).map(noteView));
      const addBtn = h("button", { class: "sm ghost add", onclick: () => { addBtn.replaceWith(annotateForm("source_turn", ref, null, () => this.refresh(sha))); } }, "+ annotate");
      margin.append(addBtn);
      return h("div", { class: "turn", id: `turn-${t.turn}` }, h("div", { class: "num" }, `#${t.turn}`),
        h("div", { class: "body" }, h("span", { class: "speaker" }, t.speaker), t.text), margin);
    })));
  },
};

// ================================================================== chat log
// Every model's messages as they arrive, across runs, one colour per model. Appends what is
// new on each poll; stays at the bottom unless the operator has scrolled up to read.
const PHASE_WORD = { initial: "initial answer", critique: "critique", revision: "revision", synthesis: "synthesis" };
const ChatLog = {
  nav: "chat",
  async render(root, slug) {
    const exps = await api("/api/experiments");
    setCrumbs("Chat log", slug || "all experiments");
    current.params = [slug];
    Object.assign(current.state, { after: null, seen: new Set(), models: [], unread: 0, listedAt: Date.now() });
    const sel = h("select", { id: "chat-exp", onfocus: () => this.fillExperiments(slug), onpointerdown: () => this.fillExperiments(slug), onchange: () => location.hash = sel.value ? `#/chat/${encodeURIComponent(sel.value)}` : "#/chat" });
    this.fillExperiments(slug, exps, sel);
    const log = h("div", { class: "chatlog", id: "chatlog", onscroll: () => { if (this.atBottom()) this.markRead(); } },
      h("div", { id: "chat-lines" }, h("div", { class: "muted small" }, "Loading the log…")), h("div", { id: "chat-pending" }));
    const jump = h("button", { class: "sm primary chat-new", id: "chat-new", hidden: true, onclick: () => { log.scrollTop = log.scrollHeight; this.markRead(); } }, "");
    clear(root).append(
      h("div", { class: "page-head" }, h("div", null, h("h1", null, "Chat log"),
        h("div", { class: "sub" }, "Every model's messages as they arrive, one colour per model. Answers arrive whole: the workers do not stream tokens. Click a run name to open the run.")), sel),
      h("div", { id: "chat-legend", class: "chat-legend", style: { margin: "0 0 10px" } }),
      h("div", { class: "chatlog-wrap" }, log, jump));
    await this.refresh(slug);
  },
  // The list is refreshed every 30 seconds, when it is pressed or focused, and when a message
  // arrives from an experiment it does not yet hold, so a page left open sees experiments planned
  // after it loaded.
  async fillExperiments(slug, exps, sel = $("#chat-exp")) {
    exps = exps || await api("/api/experiments");
    if (!sel) return;
    const known = [...sel.options].map((o) => o.value).join("|"), want = ["", ...exps.slice().reverse().map((e) => e.slug)].join("|");
    if (known === want) return;
    add(clear(sel), [h("option", { value: "" }, "All experiments"), ...exps.slice().reverse().map((e) => h("option", { value: e.slug, selected: e.slug === slug }, e.title))]);
  },
  atBottom() { const l = $("#chatlog"); return !l || l.scrollHeight - l.scrollTop - l.clientHeight < 40; },
  markRead() { current.state.unread = 0; const j = $("#chat-new"); if (j) j.hidden = true; },
  colour(model) {
    const st = current.state;
    if (!model) return "var(--muted)";
    let i = st.models.indexOf(model); if (i < 0) { st.models.push(model); i = st.models.length - 1; }
    return `var(--a${(i % 10) + 1})`;
  },
  async refresh(slug) {
    const st = current.state, lines = $("#chat-lines"); if (!lines) return;
    const q = new URLSearchParams(); if (slug) q.set("experiment", slug); if (st.after) q.set("after", st.after);
    const r = await api(`/api/chat?${q}`);
    if (lines !== $("#chat-lines")) return; // the page changed while loading
    if (!st.models.length) st.models = r.models.slice(); // a fixed colour per model, in registry order
    const stick = this.atBottom(), first = st.after == null;
    if (first) clear(lines);
    const fresh = r.events.filter((e) => !st.seen.has(e.event_id));
    if (first && !fresh.length) lines.append(h("div", { class: "muted small", id: "chat-empty" }, "Nothing yet. Messages appear here as soon as a run starts."));
    if (fresh.length) $("#chat-empty")?.remove();
    fresh.forEach((e) => { st.seen.add(e.event_id); lines.append(this.line(e, !first)); });
    const listed = new Set([...($("#chat-exp")?.options || [])].map((o) => o.value));
    if (fresh.some((e) => e.experiment && !listed.has(e.experiment)) || Date.now() - (st.listedAt || 0) > 30000) {
      st.listedAt = Date.now(); this.fillExperiments(slug);
    }
    st.after = r.cursor || st.after;
    swap($("#chat-legend"), JSON.stringify(st.models), () => st.models.map((m) => h("span", { style: { "--c": this.colour(m) } }, h("i"), m)));
    add(clear($("#chat-pending")), r.pending.map((p) =>
      h("div", { class: "chat-pending", style: { "--c": this.colour(p.model_id) } }, h("b", null, p.agent_id), ` (${p.model_id}) is writing its ${PHASE_WORD[p.phase] || p.phase}`,
        p.round ? ` for round ${p.round}` : "", h("span", { class: "dots" }), h("span", { class: "muted" }, ` since ${fmtAgo(p.since)}`))));
    const log = $("#chatlog");
    if (first || stick) { log.scrollTop = log.scrollHeight; this.markRead(); }
    else if (fresh.length) { st.unread += fresh.length; const j = $("#chat-new"); j.hidden = false; j.textContent = `${st.unread} new ↓`; }
  },
  line(e, fresh) {
    const c = e.content || {}, when = new Date(e.created_at).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    const where = h("span", { class: "where" }, h("a", { href: `#/run/${e.run_id}` }, `${e.population} · ${ARM_NAME[e.arm] || e.arm} · ${e.task_id}`));
    const sys = (text, cls = "") => h("div", { class: `chat-line sys ${cls} ${fresh ? "fresh" : ""}` }, h("span", { class: "t" }, when), h("div", { class: "body" }, text, where));
    if (e.integrity !== "ok") return sys(`⚠ ${e.event_type}: ${e.integrity}`, "bad");
    switch (e.event_type) {
      case "run_started": return sys("▸ run started");
      case "exchange": return sys(`▸ round ${e.round}: answers exchanged, speaker order ${(c.speaker_order || []).join(" → ")}`);
      case "convergence_stop": return sys(`■ stopped after round ${e.round}: ${(c.reason || "").replaceAll("_", " ")}`);
      case "synthesis_role": return sys(`▸ ${c.agent_id} writes the synthesis`);
      case "run_stopped": return sys(`■ ${c.status}: ${c.reason}`, "bad");
      case "run_failed": return sys(`■ failed: ${c.error}`, "bad");
      case "facilitator_message": return h("div", { class: `chat-line ${fresh ? "fresh" : ""}`, style: { "--c": "var(--ember)" } }, h("span", { class: "t" }, when),
        h("div", null, h("span", { class: "who" }, `Facilitator${c.author ? ` (${c.author})` : ""}`), where, h("div", { class: "body" }, c.text)));
      case "final_answer": case "ensemble_aggregate":
        return h("div", { class: `chat-line final ${fresh ? "fresh" : ""}`, style: { "--c": "var(--ink-2)" } }, h("span", { class: "t" }, when),
          h("div", null, h("span", { class: "who" }, e.event_type === "final_answer" ? "✓ Final answer" : `✓ Aggregate (${(c.method || "").replaceAll("_", " ")})`), where,
            h("div", { class: "body" }, c.answer || h("span", { class: "muted" }, "(no answer)"))));
    }
    const col = this.colour(e.model_id);
    return h("div", { class: `chat-line ${c.valid === false ? "bad" : ""} ${fresh ? "fresh" : ""}`, style: { "--c": col } }, h("span", { class: "t" }, when),
      h("div", null, h("span", { class: "who" }, e.agent_id), h("span", { class: "where" }, e.model_id), " ",
        h("span", { class: "where" }, `${PHASE_WORD[e.phase] || e.phase}${e.round ? ` · round ${e.round}` : ""}`), where,
        h("div", { class: "body" }, c.valid === false ? "No valid output after the retry policy." : (c.answer || h("span", { class: "muted" }, "(empty answer)")),
          (c.disagreements || []).map((d) => h("div", { class: "dis" }, d)),
          c.abstain ? h("div", null, chip("abstained", "warn")) : null, c.attempts > 1 ? h("div", null, chip(`${c.attempts} attempts`, "warn")) : null)));
  },
};

// ================================================================== memory
const Memory = {
  nav: "memory",
  async render(root, slug) {
    const exps = await api("/api/experiments");
    slug = slug || exps[0]?.slug;
    setCrumbs("Memory", slug || "");
    if (!slug) { clear(root).append(h("div", { class: "empty" }, "No experiments yet.")); return; }
    current.params = [slug];
    const sel = h("select", { onchange: () => location.hash = `#/memory/${encodeURIComponent(sel.value)}` }, exps.map((e) => h("option", { value: e.slug, selected: e.slug === slug }, e.title)));
    clear(root).append(
      h("div", { class: "page-head" }, h("div", null, h("h1", null, "Memory"), h("div", { class: "sub" }, "Versioned, derived context. Every item cites the events it came from. Arms and replicates never share a scope.")), sel),
      h("div", { id: "mem-body" }));
    await this.refresh(slug);
  },
  async refresh(slug) {
    const d = await api(`/api/experiments/${encodeURIComponent(slug)}/memory`);
    swap($("#mem-body"), JSON.stringify([Object.values(d.scopes).map((s) => s.length), d.resets.length, d.pending_approval.length]), () => {
      const out = [];
      if (d.pending_approval.length) out.push(panel(`Awaiting approval · ${d.pending_approval.length}`, h("div", { class: "stack" }, d.pending_approval.map((p) =>
        h("div", { class: "row between" }, h("span", null, h("code", null, p.task_id), " → ", h("code", null, p.scope)), h("a", { href: `#/run/${p.run_id}` }, h("button", { class: "primary sm" }, "Review in run")))))));
      const scopes = Object.keys(d.scopes).sort();
      if (!scopes.length) out.push(h("div", { class: "empty" }, h("b", null, "No memory yet"), "Memory is written after a memory arm's run is scored."));
      out.push(h("div", { class: "grid g2" }, scopes.map((scope) => {
        const items = d.scopes[scope], resets = d.resets.filter((r) => r.scope === scope);
        const reason = h("input", { placeholder: "Reason for resetting this scope" });
        return panel(scope, h("div", { class: "stack" },
          h("div", { class: "timeline" }, items.map((m) => {
            const rs = resets.filter((r) => r.after_version === m.memory_version);
            return [h("div", { class: "mem-item" },
              h("div", { class: "row between" }, h("span", { class: "v" }, `v${m.memory_version}`), h("span", { class: "row" }, chip(m.verification_state, m.verification_state === "verified" ? "ok" : m.verification_state === "refuted" ? "bad" : ""), h("span", { class: "tag" }, "derived"))),
              h("div", { class: "small" }, h("code", null, m.content.task_id), " · ", m.content.final_answer?.slice(0, 220)),
              (m.content.disagreements || []).slice(0, 2).map((x) => h("div", { class: "dis" }, x)),
              h("div", { class: "row small muted" }, `cites ${m.lineage_event_ids.length} event(s) ·`, m.run_id ? h("a", { href: `#/run/${m.run_id}` }, "source run") : null, h("span", { class: "hash" }, short(m.content_sha256)))),
            ...rs.map((r) => h("div", { class: "reset-mark" }, `reset by ${r.actor}: ${r.reason}`))];
          })),
          h("details", null, h("summary", null, "Reset this scope"), h("div", { class: "stack", style: { marginTop: "8px" } },
            h("div", { class: "muted small" }, "A reset hides earlier items from future handovers. Nothing is deleted; the reset is itself recorded."),
            reason, h("div", { class: "row end" }, h("button", { class: "danger sm", onclick: () => act(() => api(`/api/experiments/${encodeURIComponent(slug)}/memory/reset`, { method: "POST", body: { scope, reason: reason.value } }), "Scope reset") }, "Reset"))))), h("span", { class: "muted small" }, `${items.length} version(s)`));
      })));
      return out;
    });
  },
};

// ================================================================== audit
const Audit = {
  nav: "audit",
  async render(root) {
    setCrumbs("Audit");
    const [actions, exps] = await Promise.all([api("/api/actions"), api("/api/experiments")]);
    const runId = h("input", { placeholder: "run id" }), reason = h("input", { placeholder: "legal or privacy reason (at least 10 characters)" }), confirm = h("input", { placeholder: "type DELETE to confirm" });
    clear(root).append(
      h("div", { class: "page-head" }, h("div", null, h("h1", null, "Audit"), h("div", { class: "sub" }, "Every operator action, export and deletion, in order."))),
      h("div", { class: "split" },
        panel("Operator actions", actions.length ? h("div", { class: "matrix-wrap" }, h("table", { class: "t" },
          h("thead", null, h("tr", null, h("th", null, "When"), h("th", null, "Who"), h("th", null, "Action"), h("th", null, "Target"), h("th", null, "Details"))),
          h("tbody", null, actions.slice().reverse().map((a) => h("tr", null, h("td", { class: "muted small" }, fmtTime(a.created_at)), h("td", null, a.actor), h("td", null, a.action.replaceAll("_", " ")),
            h("td", { class: "mono small" }, a.target.length > 40 ? short(a.target) + "…" : a.target), h("td", { class: "mono small muted" }, JSON.stringify(a.details))))))) : h("div", { class: "empty" }, "No actions yet.")),
        h("div", { class: "stack" },
          panel("Audit bundles", h("div", { class: "stack" }, exps.map((e) => h("div", { class: "row between" }, h("span", null, e.title),
            h("span", { class: "row" }, h("button", { class: "sm", onclick: () => download(`/api/exports/${encodeURIComponent(e.slug)}`, `${e.slug}-audit.tar.gz`) }, "Export"),
              h("button", { class: "sm ghost", title: "Admin token required", onclick: () => download(`/api/exports/${encodeURIComponent(e.slug)}?include_private=true`, `${e.slug}-audit-private.tar.gz`) }, "+ private")))))),
          panel("Privacy deletion", h("div", { class: "stack" },
            h("div", { class: "muted small" }, "Removes a run's events, scores, memory rows and payload objects. Admin token only. Logged before it happens. Use for privacy or legal requests, not to tidy results."),
            runId, reason, confirm,
            h("div", { class: "row end" }, h("button", { class: "danger", onclick: () => act(async () => {
              if (confirm.value !== "DELETE") throw new Error("Type DELETE to confirm");
              return api("/api/admin/privacy-delete", { method: "POST", body: { run_id: runId.value.trim(), reason: reason.value } });
            }, "Run data deleted") }, "Delete run data")))))));
  },
  async refresh() { },
};

// ================================================================== live map
const SVGNS = "http://www.w3.org/2000/svg";
function sv(tag, attrs = {}, text) {
  const el = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v != null) el.setAttribute(k, v);
  if (text != null) el.textContent = text;
  return el;
}
const curve = (x1, y1, x2, y2) => { const mx = (x1 + x2) / 2; return `M${x1},${y1} C${mx},${y1} ${mx},${y2} ${x2},${y2}`; };

const LiveMap = {
  nav: "live",
  async render(root) {
    setCrumbs("Live map");
    current.state.window = current.state.window || 60;
    const win = h("select", { onchange: () => { current.state.window = Number(win.value); this.refresh(); } },
      [[60, "last minute"], [300, "last 5 minutes"], [900, "last 15 minutes"], [3600, "last hour"]].map(([v, l]) => h("option", { value: v, selected: v === current.state.window }, l)));
    clear(root).append(
      h("div", { class: "page-head" }, h("div", null, h("h1", null, "Live map"),
        h("div", { class: "sub" }, "Every model the lab can reach, and what is talking to what right now. Moving lines are calls in flight.")),
        h("label", { class: "inline" }, "Activity in the ", win)),
      h("div", { class: "stack" },
        h("div", { class: "stack" },
          h("div", { class: "panel", style: { padding: "8px" } }, h("div", { id: "map" })),
          h("div", { class: "legend-row" },
            h("span", null, legendLine("var(--ember)", true), "call in flight"),
            h("span", null, legendLine("color-mix(in srgb, var(--ember) 45%, var(--line-2))"), "called in the window"),
            h("span", null, legendLine("var(--bad)", true), "errors in the window"),
            h("span", null, legendLine("var(--a2)", true), "peer answers relayed (anonymised) by the orchestrator"),
            h("span", null, legendLine("var(--line-2)"), "connected, idle"))),
        h("div", { class: "grid g3", id: "live-side" })));
    current.state.mapSig = null;
    await this.refresh();
  },
  async refresh() {
    const d = await api(`/api/live?window_s=${current.state.window || 60}`);
    const sig = JSON.stringify([d.endpoints.map((e) => e.id), d.agents.map((a) => [a.agent_id, a.vendor]), (d.vendors || []).map((v) => v.id)]);
    if (current.state.mapSig !== sig) { current.state.mapSig = sig; this.build(d); }
    this.update(d);
    swap($("#live-side"), JSON.stringify([d.runs, d.workers, d.operator_actions]), () => liveSide(d));
  },
  build(d) {
    const vendors = d.vendors || [];
    const W = vendors.length ? 1310 : 1060, agentH = 54, gap = 14, top = 34;
    const rows = d.endpoints.map((e) => ({ e, agents: d.agents.filter((a) => a.endpoint === e.id) }));
    let y = top;
    const pos = { ep: {}, ag: {} };
    for (const r of rows) {
      const n = Math.max(1, r.agents.length), hgt = n * agentH + (n - 1) * 8;
      pos.ep[r.e.id] = { x: 470, y: y + hgt / 2 - 28, w: 210, h: 56 };
      r.agents.forEach((a, i) => { pos.ag[a.agent_id] = { x: 770, y: y + i * (agentH + 8), w: 230, h: agentH }; });
      y += hgt + gap * 2;
    }
    const H = Math.max(y + 10, 380), mid = H / 2;
    // Providers: placed level with the agents they serve, kept apart.
    let lastY = -Infinity;
    vendors.map((v) => { const ys = d.agents.filter((a) => a.vendor === v.id).map((a) => pos.ag[a.agent_id].y + agentH / 2);
      return { v, cy: ys.reduce((s, n) => s + n, 0) / Math.max(1, ys.length) }; })
      .sort((a, b) => a.cy - b.cy)
      .forEach(({ v, cy }) => { const yv = Math.max(cy - 24, lastY + 60); lastY = yv; pos.vd = pos.vd || {}; pos.vd[v.id] = { x: 1120, y: yv, w: 170, h: 48 }; });
    pos.console = { x: 20, y: mid - 28, w: 160, h: 56 };
    pos.hub = { x: 236, y: mid - 36, w: 170, h: 72 };
    pos.db = { x: 246, y: mid + 70, w: 150, h: 44 };
    pos.obj = { x: 246, y: mid + 126, w: 150, h: 44 };
    const svg = sv("svg", { viewBox: `0 0 ${W} ${Math.max(H, mid + 190)}`, class: "livemap", role: "img", "aria-label": "Live topology of the lab" });
    const gEdges = sv("g"), gPeer = sv("g"), gPulse = sv("g", { id: "pulses" }), gNodes = sv("g");
    svg.append(sv("text", { x: 470, y: 18, class: "group-label" }, "Model servers"), sv("text", { x: 770, y: 18, class: "group-label" }, "Agents (pinned models)"),
      sv("text", { x: 236, y: 18, class: "group-label" }, "Harness"), gEdges, gPeer, gPulse, gNodes);
    if (vendors.length) svg.append(sv("text", { x: 1120, y: 18, class: "group-label" }, "Provider (remote weights)"));
    const R = (p, side) => side === "r" ? [p.x + p.w, p.y + p.h / 2] : side === "l" ? [p.x, p.y + p.h / 2] : side === "b" ? [p.x + p.w / 2, p.y + p.h] : [p.x + p.w / 2, p.y];
    const edge = (id, a, b, sa = "r", sb = "l") => { const [x1, y1] = R(a, sa), [x2, y2] = R(b, sb); const p = sv("path", { id, class: "edge", d: sa === "b" ? `M${x1},${y1} L${x2},${y2}` : curve(x1, y1, x2, y2) }); gEdges.append(p); return p; };
    edge("e-console", pos.console, pos.hub);
    edge("e-db", pos.hub, pos.db, "b", "t");
    const ox = pos.obj.x - 18;
    gEdges.append(sv("path", { id: "e-obj", class: "edge", d: `M${pos.hub.x},${pos.hub.y + pos.hub.h / 2} C${ox},${pos.hub.y + 60} ${ox},${pos.obj.y + 22} ${pos.obj.x},${pos.obj.y + 22}` }));
    for (const r of rows) {
      edge(`e-ep-${r.e.id}`, pos.hub, pos.ep[r.e.id]);
      for (const a of r.agents) edge(`e-ag-${a.agent_id}`, pos.ep[r.e.id], pos.ag[a.agent_id]);
    }
    for (const a of d.agents) if (a.vendor && pos.vd && pos.vd[a.vendor]) edge(`e-vd-${a.agent_id}`, pos.ag[a.agent_id], pos.vd[a.vendor]);
    const ids = d.agents.map((a) => a.agent_id);
    ids.forEach((x, i) => ids.slice(i + 1).forEach((yId) => {
      const a = pos.ag[x], b = pos.ag[yId]; const x0 = a.x + a.w, y1 = a.y + a.h / 2, y2 = b.y + b.h / 2;
      const bulge = 26 + Math.min(70, Math.abs(y2 - y1) / 4);
      gPeer.append(sv("path", { id: `p-${x}|${yId}`, class: "edge peer", d: `M${x0},${y1} C${x0 + bulge},${y1} ${x0 + bulge},${y2} ${x0},${y2}` }));
    }));
    const node = (id, p, title, sub, cls = "", href = null) => {
      const g = sv("g", { id, class: `node ${cls}` });
      g.append(sv("rect", { x: p.x, y: p.y, width: p.w, height: p.h }), sv("text", { x: p.x + 12, y: p.y + 21 }, title),
        sv("text", { x: p.x + 12, y: p.y + 37, class: "sub" }, sub), sv("text", { x: p.x + p.w - 10, y: p.y + 21, class: "badge", "text-anchor": "end" }, ""));
      if (href) { g.style.cursor = "pointer"; g.addEventListener("click", () => { location.hash = href; }); }
      gNodes.append(g);
    };
    node("n-console", pos.console, "Console", "operators", "", "#/audit");
    node("n-hub", pos.hub, "Orchestrator", "workers: –", "hub", "#/experiments");
    node("n-db", pos.db, "Event log", "append-only", "store");
    node("n-obj", pos.obj, "Object store", "content-addressed", "store");
    for (const r of rows) node(`n-ep-${r.e.id}`, pos.ep[r.e.id], r.e.label.slice(0, 26), [r.e.host, r.e.kind].filter(Boolean).join(" · ").slice(0, 30));
    for (const a of d.agents) {
      node(`n-ag-${a.agent_id}`, pos.ag[a.agent_id], a.agent_id.slice(0, 22), [a.model_id, a.vendor && a.harness && a.harness !== "API" ? a.harness : null].filter(Boolean).join(" · ").slice(0, 34));
      const g = svg.querySelector(`#${CSS.escape(`n-ag-${a.agent_id}`)}`);
      if (g) g.append(sv("title", {}, `${a.agent_id}: ${a.model_id}\n${[a.transport, a.gateway && `via ${a.gateway}`, a.harness && `harness ${a.harness}`, a.vendor ? `weights at ${a.vendor}` : "weights in the lab"].filter(Boolean).join("\n")}`));
    }
    for (const v of vendors) node(`n-vd-${v.id}`, pos.vd[v.id], v.id, "vendor-hosted", "store");
    const host = $("#map"); if (host) clear(host).append(svg);
  },
  update(d) {
    const svg = $("#map svg"); if (!svg) return;
    const set = (id, cls) => { const el = svg.getElementById ? svg.getElementById(id) : svg.querySelector(`#${CSS.escape(id)}`); if (!el) return null; el.setAttribute("class", cls); return el; };
    const badge = (id, text) => { const g = svg.querySelector(`#${CSS.escape(id)}`); if (g) g.querySelector("text.badge").textContent = text; };
    const sub = (id, text) => { const g = svg.querySelector(`#${CSS.escape(id)}`); if (g) g.querySelectorAll("text")[1].textContent = text; };
    const pulses = svg.querySelector("#pulses"); while (pulses.firstChild) pulses.removeChild(pulses.firstChild);
    const pulse = (edgeId, reverse = false) => {
      const p = svg.querySelector(`#${CSS.escape(edgeId)}`); if (!p) return;
      const c = sv("circle", { r: 4, class: "pulse" });
      c.append(sv("animateMotion", { dur: "1.4s", repeatCount: "indefinite", path: p.getAttribute("d"), keyPoints: reverse ? "1;0" : "0;1", keyTimes: "0;1", calcMode: "linear" }));
      pulses.append(c);
    };
    let flying = 0;
    for (const v of d.vendors || []) {
      set(`n-vd-${v.id}`, `node store ${v.in_flight ? "active" : v.recent_errors ? "error" : v.recent_calls ? "" : "idle"}`);
      badge(`n-vd-${v.id}`, v.in_flight ? `▶ ${v.in_flight}` : v.recent_errors ? `⚠ ${v.recent_errors}` : v.recent_calls ? `${v.recent_calls}` : "");
    }
    for (const e of d.endpoints) {
      const cls = e.in_flight ? "edge active" : e.recent_errors ? "edge err" : e.recent_calls ? "edge warm" : "edge";
      set(`e-ep-${e.id}`, cls);
      set(`n-ep-${e.id}`, `node ${e.in_flight ? "active" : e.recent_errors ? "error" : e.recent_calls ? "" : "idle"}`);
      badge(`n-ep-${e.id}`, e.in_flight ? `▶ ${e.in_flight}` : e.recent_errors ? `⚠ ${e.recent_errors}` : e.recent_calls ? `${e.recent_calls}` : "");
      if (e.in_flight) pulse(`e-ep-${e.id}`);
    }
    for (const a of d.agents) {
      flying += a.in_flight;
      set(`e-ag-${a.agent_id}`, a.in_flight ? "edge active" : a.recent_errors ? "edge err" : a.recent_calls ? "edge warm" : "edge");
      set(`n-ag-${a.agent_id}`, `node ${a.in_flight ? "active" : a.recent_errors ? "error" : a.recent_calls ? "" : "idle"}`);
      badge(`n-ag-${a.agent_id}`, a.in_flight ? `▶ ${a.phase || ""}` : a.recent_calls ? `${a.recent_calls} calls` : "");
      set(`e-vd-${a.agent_id}`, a.in_flight ? "edge active" : a.recent_errors ? "edge err" : a.recent_calls ? "edge warm" : "edge");
      if (a.in_flight) { pulse(`e-ag-${a.agent_id}`); pulse(`e-vd-${a.agent_id}`); }
      else if (a.recent_calls) pulse(`e-ag-${a.agent_id}`, true);
    }
    svg.querySelectorAll(".edge.peer").forEach((p) => p.setAttribute("class", "edge peer"));
    for (const [x, y] of d.peer_links) set(`p-${x}|${y}`, "edge peer on");
    set("e-console", d.operator_actions.length ? "edge active" : "edge");
    set("e-db", flying || d.recent_events ? "edge warm" : "edge");
    set("e-obj", flying || d.recent_events ? "edge warm" : "edge");
    set("n-hub", `node hub ${flying ? "active" : ""}`);
    sub("n-hub", `workers: ${d.workers.length ? d.workers.join(", ").slice(0, 26) : "none"}`);
    badge("n-hub", d.runs.length ? `${d.runs.length} run${d.runs.length > 1 ? "s" : ""}` : "");
    badge("n-db", d.recent_events ? `${d.recent_events}` : "");
    badge("n-console", d.operator_actions.length ? `${d.operator_actions.length}` : "");
  },
};
function legendLine(color, dashed = false) {
  const s = sv("svg", { width: 26, height: 8 });
  s.append(sv("line", { x1: 1, y1: 4, x2: 25, y2: 4, stroke: color, "stroke-width": 2.4, "stroke-dasharray": dashed ? "5 4" : null }));
  return s;
}
function liveSide(d) {
  return [
    panel(`Active runs · ${d.runs.length}`, d.runs.length ? h("div", { class: "stack" }, d.runs.map((r) => h("a", { href: `#/run/${r.run_id}`, style: { textDecoration: "none" } },
      h("div", { class: "row between" }, h("span", null, h("span", { class: "arm-badge" }, ARM[r.arm]), " ", h("code", null, r.task_id), " ", h("span", { class: "muted small" }, r.population)), status(r.status)),
      h("div", { class: "small muted" }, `${r.phase || "starting"}${r.round ? " · round " + r.round : ""} · ${(r.last_event || "").replaceAll("_", " ")}`),
      r.in_flight.length ? h("div", { class: "small" }, "waiting on ", r.in_flight.map((f) => h("code", { style: { marginRight: "4px" } }, f.agent_id)), h("span", { class: "muted" }, ` since ${fmtAgo(r.in_flight[0].since)}`)) : null))) :
      h("div", { class: "muted small" }, "Nothing running. Start a worker from an experiment page.")),
    panel("Workers", d.workers.length ? h("div", { class: "stack" }, d.workers.map((w) => h("div", null, h("code", null, w)))) : h("div", { class: "muted small" }, "None active.")),
    panel("Human activity", d.operator_actions.length ? h("div", { class: "stack" }, d.operator_actions.slice().reverse().map((a) =>
      h("div", { class: "small" }, h("b", null, a.actor), " ", a.action.replaceAll("_", " "), h("span", { class: "muted" }, ` · ${fmtAgo(a.at)}`)))) :
      h("div", { class: "muted small" }, `No operator actions in the ${d.window_s >= 60 ? d.window_s / 60 + " min" : d.window_s + " s"} window.`)),
  ];
}

// ================================================================== performance
const Performance = {
  nav: "performance",
  async render(root) {
    setCrumbs("Performance");
    const exps = await api("/api/experiments");
    current.state.exp = current.state.exp ?? "";
    const sel = h("select", { onchange: () => { current.state.exp = sel.value; $("#perf").dataset.sig = ""; this.refresh(); } },
      h("option", { value: "" }, "All experiments"), exps.map((e) => h("option", { value: e.slug, selected: e.slug === current.state.exp }, e.title)));
    clear(root).append(
      h("div", { class: "page-head" }, h("div", null, h("h1", null, "Performance"),
        h("div", { class: "sub" }, "How the models and servers are behaving: latency, throughput, errors and cost, from the event log.")), sel),
      h("div", { id: "perf" }));
    await this.refresh();
  },
  async refresh() {
    const q = current.state.exp ? `?experiment=${encodeURIComponent(current.state.exp)}` : "";
    const m = await api(`/api/metrics${q}`);
    swap($("#perf"), JSON.stringify([m.totals, m.agents.map((a) => a.calls), m.series.length]), () => perfView(m));
  },
};
function perfView(m) {
  const t = m.totals, issues = Object.values(t.issues).reduce((a, b) => a + b, 0);
  const lat = (v) => v == null ? "–" : v >= 1000 ? `${(v / 1000).toFixed(1)} s` : `${Math.round(v)} ms`;
  return [
    h("div", { class: "grid g4" },
      tile("Model calls", num(t.calls), `${num(t.runs)} runs · ${Object.entries(t.status).map(([k, v]) => `${v} ${k}`).join(", ")}`),
      tile("Tokens", num(t.input_tokens + t.output_tokens), `${num(t.input_tokens)} in · ${num(t.output_tokens)} out`),
      tile("Cost", usd(t.cost_usd), "as priced in the registry"),
      tile("Issues", num(issues), Object.entries(t.issues).filter(([, v]) => v).map(([k, v]) => `${v} ${k.replaceAll("_", " ")}`).join(" · ") || "none", issues ? "" : "")),
    panel("Throughput", m.series.length ? seriesChart(m.series, m.bucket_s) : h("div", { class: "empty" }, "No calls yet."), h("span", { class: "muted small" }, `output tokens per ${m.bucket_s / 60} min · red: issues`)),
    panel("Models", h("div", { class: "matrix-wrap" }, h("table", { class: "t" },
      h("thead", null, h("tr", null, ["Agent", "Model", "Via", "Calls", "Latency p50", "p95", "Max", "Tok/s p50", "Slowest 5%", "Errors", "Parse fail", "Tokens out", "Cost"].map((x, i) => h("th", { class: i > 2 ? "num" : "" }, x)))),
      h("tbody", null, m.agents.map((a) => h("tr", null,
        h("td", null, h("code", null, a.agent_id)), h("td", { class: "mono small" }, a.model_id), h("td", { class: "small" }, a.endpoint || a.provider),
        h("td", { class: "num" }, num(a.calls)), h("td", { class: "num" }, lat(a.latency_ms_p50)), h("td", { class: "num" }, lat(a.latency_ms_p95)), h("td", { class: "num" }, lat(a.latency_ms_max)),
        h("td", { class: "num" }, a.tokens_per_s_p50 == null ? "–" : a.tokens_per_s_p50.toFixed(1)), h("td", { class: "num" }, a.tokens_per_s_p05 == null ? "–" : a.tokens_per_s_p05.toFixed(1)),
        h("td", { class: "num" }, h("span", { class: a.issues.transport_error ? "bad-text" : "" }, a.issues.transport_error || 0),
          Object.keys(a.transport_kinds).length ? h("div", { class: "small muted" }, Object.entries(a.transport_kinds).map(([k, v]) => `${v} ${k}`).join(", ")) : null),
        h("td", { class: "num" }, h("span", { class: a.issues.parse_failure ? "warn-text" : "" }, a.issues.parse_failure || 0)),
        h("td", { class: "num" }, num(a.output_tokens)), h("td", { class: "num" }, usd(a.cost_usd)))))))),
    h("div", { class: "stack" },
      panel("Servers", h("table", { class: "t" }, h("thead", null, h("tr", null, ["Server", "Agents", "Calls", "p50", "p95", "Errors"].map((x, i) => h("th", { class: i > 1 ? "num" : "" }, x)))),
        h("tbody", null, m.endpoints.map((e) => h("tr", null, h("td", null, h("b", null, e.endpoint)), h("td", { class: "small" }, e.agents.join(", ")),
          h("td", { class: "num" }, num(e.calls)), h("td", { class: "num" }, lat(e.latency_ms_p50)), h("td", { class: "num" }, lat(e.latency_ms_p95)),
          h("td", { class: "num" }, h("span", { class: e.transport_errors ? "bad-text" : "" }, e.transport_errors))))))),
      panel("Arms", h("table", { class: "t" }, h("thead", null, h("tr", null, ["Population", "Arm", "Runs", "Calls/run", "Tokens/run", "Cost/run", "Duration p50"].map((x, i) => h("th", { class: i > 1 ? "num" : "" }, x)))),
        h("tbody", null, m.arms.map((a) => h("tr", null, h("td", null, a.population), h("td", { style: { whiteSpace: "nowrap" } }, h("span", { class: "arm-badge" }, ARM[a.arm]), " ", ARM_NAME[a.arm]),
          h("td", { class: "num" }, a.runs), h("td", { class: "num" }, a.calls_per_run ?? "–"), h("td", { class: "num" }, num(a.tokens_per_run)),
          h("td", { class: "num" }, usd(a.cost_per_run_usd)), h("td", { class: "num" }, a.duration_s_p50 == null ? "–" : `${a.duration_s_p50.toFixed(1)} s`))))))),
  ];
}
function seriesChart(series, bucket) {
  const W = 1000, H = 180, pad = 34, n = series.length, max = Math.max(1, ...series.map((s) => s.output_tokens));
  const bw = Math.max(2, (W - pad - 10) / Math.max(n, 1) - 2);
  const svg = sv("svg", { viewBox: `0 0 ${W} ${H}`, class: "chart", role: "img", "aria-label": "Output tokens over time" });
  svg.append(sv("line", { x1: pad, x2: W - 6, y1: H - 22, y2: H - 22, class: "axis" }), sv("text", { x: 2, y: 14 }, num(max)), sv("text", { x: 2, y: H - 24 }, "0"));
  series.forEach((s, i) => {
    const x = pad + i * (bw + 2), hgt = ((H - 40) * s.output_tokens) / max;
    const r = sv("rect", { x, y: H - 22 - hgt, width: bw, height: Math.max(hgt, s.output_tokens ? 1 : 0), class: "bar" });
    r.append(sv("title", {}, `${new Date(s.t * 1000).toLocaleString("en-GB")}\n${num(s.output_tokens)} output tokens · ${s.calls} calls · ${s.issues} issues`));
    svg.append(r);
    if (s.issues) svg.append(sv("rect", { x, y: H - 20, width: bw, height: 4, class: "issue" }));
  });
  const lbl = (i) => new Date(series[i].t * 1000).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
  [0, Math.floor((n - 1) / 2), n - 1].filter((v, i, a) => a.indexOf(v) === i).forEach((i) => svg.append(sv("text", { x: pad + i * (bw + 2), y: H - 6 }, lbl(i))));
  return svg;
}

// ================================================================== settings
const Settings = {
  nav: "settings",
  async render(root) {
    setCrumbs("Settings");
    current.state.tab = current.state.tab || "keys";
    const tabs = h("div", { class: "seg" }, [["keys", "API keys"], ["logins", "Agent logins"], ["harnesses", "Harnesses"], ["models", "Models"], ["experiments", "Experiments"], ["environment", "Environment"]].map(([k, l]) =>
      h("button", { "data-t": k, class: current.state.tab === k ? "on" : "", onclick: () => { current.state.tab = k; tabs.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.dataset.t === k)); this.draw(); } }, l)));
    clear(root).append(
      h("div", { class: "page-head" }, h("div", null, h("h1", null, "Settings"),
        h("div", { class: "sub" }, "Keys, model registry and experiment designs. Configurations are versioned: saving never overwrites a file.")), tabs),
      h("div", { id: "set-body" }));
    await this.draw();
  },
  async draw() {
    const body = clear($("#set-body"));
    body.append(h("div", { class: "empty" }, "Loading…"));
    const s = await api("/api/settings");
    current.state.s = s;
    const tab = current.state.tab;
    add(clear(body), [!s.can_write && tab !== "environment" ? h("div", { class: "blind-banner", style: { marginBottom: "12px" } }, "🔒", "Read-only: saving keys and configurations needs the admin token (Operator settings).") : null,
      tab === "keys" ? keysView(s) : tab === "logins" ? loginsView() : tab === "harnesses" ? harnessesView(s) : tab === "models" ? modelsView(s) : tab === "experiments" ? experimentsView(s) : environmentView(s)]);
  },
};
function loginsView() {
  const box = h("div");
  Logins.into(box);
  return h("div", { class: "stack" }, box,
    h("div", { class: "muted small" }, "Renewing a login happens on the gateway host, by its administrator: a token never passes through this console. ",
      "Use only accounts whose terms allow the automated use you are making of them."));
}
function keysView(s) {
  const custom = h("input", { placeholder: "OTHER_SERVICE_API_KEY" });
  const row = (k) => {
    const input = h("input", { type: "password", placeholder: k.set ? "replace…" : "paste key", autocomplete: "off", spellcheck: "false" });
    const save = () => act(async () => {
      if (!input.value.trim()) throw new Error("Paste a key first");
      const r = await api("/api/settings/keys", { method: "POST", body: { name: k.name, value: input.value } });
      input.value = ""; await Settings.draw(); return r;
    }, `${k.name} saved`);
    return h("tr", null,
      h("td", null, h("code", null, k.name), k.used_by ? h("div", { class: "small muted" }, k.used_by) : null),
      h("td", null, k.set ? chip("set", "ok") : chip("not set", "bad")),
      h("td", { class: "small muted" }, k.source || "–", k.updated_at ? ` · ${fmtTime(k.updated_at)}` : ""),
      h("td", { class: "mono small" }, k.fingerprint ? `sha256 ${k.fingerprint}…` : ""),
      h("td", { style: { minWidth: "260px" } }, h("div", { class: "row" }, h("div", { class: "grow" }, input), h("button", { class: "sm primary", disabled: !s.can_write, onclick: save }, k.set ? "Replace" : "Save"),
        k.source === "console" ? h("button", { class: "sm danger", disabled: !s.can_write, onclick: () => act(async () => { await api(`/api/settings/keys/${k.name}`, { method: "DELETE" }); await Settings.draw(); }, `${k.name} removed`) }, "Remove") : null)));
  };
  return h("div", { class: "stack" },
    panel("API keys", h("div", { class: "stack" },
      h("div", { class: "muted small" }, "Keys are write-only: once saved they are never shown again, only whether they are set, where they came from and a fingerprint. They live in var/secrets.env (owner-only, not in git) and are never written into configurations, prompts, events or audit bundles. A key set in the server's environment takes precedence."),
      h("table", { class: "t" }, h("thead", null, h("tr", null, ["Key", "State", "Source", "Fingerprint", ""].map((x) => h("th", null, x)))),
        h("tbody", null, s.environment.keys.map(row))),
      h("div", { class: "row" }, h("div", { style: { width: "320px" } }, custom), h("button", { class: "sm", onclick: () => {
        const n = custom.value.trim().toUpperCase(); if (!n) return;
        s.environment.keys.push({ name: n, set: false, source: null, used_by: "added here" }); clear($("#set-body")).append(keysView(s)); } }, "Add another key")))),
    panel("Models without API keys", h("div", { class: "stack small" },
      h("div", null, h("b", null, "Claude Code session"), " (provider ", h("code", null, "claude-cli"), "): uses the Claude login on the machine running the worker. Run with no tools, no MCP servers, no settings and our system prompt in place of Claude Code's; checked to inherit no instructions."),
      h("div", null, h("b", null, "Codex session"), " (provider ", h("code", null, "codex-cli"), "): uses the Codex login, with an isolated Codex home and home directory so your AGENTS.md and skills are not read. Codex keeps its own instructions; the Harnesses tab shows all of it, recorded with every call."),
      h("div", null, h("b", null, "MCP"), " (provider ", h("code", null, "mcp"), "): a model-serving tool on an MCP server, configured on an endpoint in the model registry."),
      h("div", { class: "muted" }, "Every reply records the harness it came through; keep harness agents in their own population so they are never compared with API runs by accident."))));
}
function yamlEditor(kind, text, onSaved, s) {
  const ta = h("textarea", { class: "code", spellcheck: "false" }); ta.value = text;
  const out = h("div", { class: "stack small" });
  const validate = async () => {
    const v = await api("/api/settings/validate", { method: "POST", body: { kind, text: ta.value } });
    clear(out).append(v.ok ? h("div", { class: "ok-text" }, "✓ valid") : h("div", { class: "bad-text" }, "✗ invalid"),
      ...v.errors.map((e) => h("div", { class: "bad-text mono" }, e)), ...v.warnings.map((w) => h("div", { class: "warn-text" }, "⚠ ", w)));
    return v;
  };
  return h("div", { class: "stack" }, ta, out,
    h("div", { class: "row end" }, h("button", { onclick: validate }, "Validate"),
      h("button", { class: "primary", disabled: !s.can_write, onclick: () => act(async () => {
        const v = await validate(); if (!v.ok) throw new Error("Fix the errors first");
        const r = await api("/api/settings/save", { method: "POST", body: { kind, text: ta.value } });
        toast(`Saved as ${r.path}`); onSaved?.(r);
      }) }, kind === "registry" ? "Save as new version and activate" : "Save as new experiment")));
}
function modelsView(s) {
  const editor = h("div");
  const open = async (path) => {
    const f = path ? await api(`/api/settings/file?path=${encodeURIComponent(path)}`) : await api("/api/settings/template?kind=registry");
    clear(editor).append(panel(path ? `Editing a copy of ${path}` : "New registry from the lab template", yamlEditor("registry", f.text, () => Settings.draw(), s)));
  };
  const pf = h("div");
  return h("div", { class: "stack" },
    panel("Model registries", h("div", { class: "stack" },
      h("div", { class: "muted small" }, "The active registry decides which agents new experiments can use. Planned runs keep the agent settings they were planned with."),
      h("table", { class: "t" }, h("thead", null, h("tr", null, ["File", "Populations", "State", ""].map((x) => h("th", null, x)))),
        h("tbody", null, s.configs.registries.map((r) => h("tr", null, h("td", { class: "mono small" }, r.path), h("td", { class: "small" }, r.populations.join(", ")),
          h("td", null, r.active ? chip("active", "ember") : null, r.valid ? chip("valid", "ok") : chip("invalid", "bad"), r.errors.length ? h("div", { class: "small bad-text" }, r.errors[0]) : null),
          h("td", null, h("div", { class: "row end" }, h("button", { class: "sm", onclick: () => open(r.path) }, "Edit a copy"),
            !r.active ? h("button", { class: "sm", disabled: !s.can_write || !r.valid, onclick: () => act(async () => { await api("/api/settings/registry/activate", { method: "POST", body: { path: r.path } }); await Settings.draw(); }, "Registry activated") }, "Activate") : null)))))),
      h("div", { class: "row" }, h("button", { onclick: () => open(null) }, "New from lab template"),
        h("button", { onclick: async () => { clear(pf).append(h("div", { class: "muted small" }, "Checking every endpoint…")); const r = await api("/api/preflight"); clear(pf).append(preflightTable(r)); } }, "Check endpoints now")), pf)),
    editor);
}
function preflightTable(r) {
  return h("div", { class: "stack" },
    h("table", { class: "t" }, h("tbody", null, r.agents.map((a) => h("tr", null, h("td", null, h("code", null, `${a.population}/${a.agent_id}`)), h("td", { class: "small" }, a.provider),
      h("td", { class: "mono small" }, a.model_id), h("td", null, a.ok ? chip("ready", "ok") : chip("not ready", "bad"), a.problem ? h("div", { class: "small muted" }, a.problem) : null))))),
    ...r.warnings.map((w) => h("div", { class: "dis small" }, w)));
}
function experimentsView(s) {
  const editor = h("div");
  const open = async (path) => {
    const f = path ? await api(`/api/settings/file?path=${encodeURIComponent(path)}`) : await api("/api/settings/template?kind=experiment");
    clear(editor).append(panel(path ? `New experiment based on ${path}` : "New experiment from the example",
      h("div", { class: "stack" }, h("div", { class: "muted small" }, "Change experiment_id before saving: a planned design is never edited, a changed one is a new experiment."),
        yamlEditor("experiment", f.text, (r) => { clear(editor).append(panel("Saved", h("div", { class: "stack" }, h("div", null, "Saved as ", h("code", null, r.path)),
          ...r.warnings.map((w) => h("div", { class: "warn-text small" }, "⚠ ", w)),
          h("div", { class: "row" }, h("button", { class: "primary", onclick: () => act(async () => { const p = await api("/api/experiments", { method: "POST", body: { config_path: r.path } }); location.hash = `#/exp/${encodeURIComponent(p.experiment.slug)}`; }, "Experiment planned") }, "Plan it now"))))); Settings.draw(); }, s))));
  };
  const copy = (t) => h("button", { class: "sm ghost", onclick: () => { navigator.clipboard?.writeText(t); toast("Copied"); } }, "copy");
  return h("div", { class: "split" },
    h("div", { class: "stack" },
      panel("Experiment designs", h("div", { class: "stack" },
        h("table", { class: "t" }, h("thead", null, h("tr", null, ["File", "Experiment", "State", ""].map((x) => h("th", null, x)))),
          h("tbody", null, s.configs.experiments.map((e) => h("tr", null, h("td", { class: "mono small" }, e.path), h("td", null, e.title || "", h("div", { class: "muted small" }, h("code", null, e.experiment_id))),
            h("td", null, e.planned ? chip("planned", "ember") : chip("draft"), e.valid ? null : chip("invalid", "bad")),
            h("td", null, h("div", { class: "row end" }, h("button", { class: "sm", onclick: () => open(e.path) }, "New from this"),
              !e.planned && e.valid ? h("button", { class: "sm primary", onclick: () => act(async () => { const p = await api("/api/experiments", { method: "POST", body: { config_path: e.path } }); location.hash = `#/exp/${encodeURIComponent(p.experiment.slug)}`; }, "Planned") }, "Plan") : null)))))),
        h("div", { class: "row" }, h("button", { onclick: () => open(null) }, "New experiment")))),
      editor),
    h("div", { class: "stack sticky" },
      panel("Imported sources", s.helpers.sources.length ? h("div", { class: "stack" }, s.helpers.sources.map((x) => h("div", null,
        h("div", { class: "row between" }, h("span", null, x.file || x.uri, " ", chip(x.kind)), copy(x.sha256)), h("div", { class: "hash" }, x.sha256)))) : h("div", { class: "muted small" }, "None. Import with `parley import-source`.")),
      panel("Frozen task banks", h("div", { class: "stack" }, s.helpers.banks.map((b) => h("div", null,
        h("div", { class: "row between" }, h("code", null, b.path), copy(b.bank_sha256)), h("div", { class: "hash" }, b.bank_sha256), h("div", { class: "small muted" }, `${b.tasks} tasks · frozen by ${b.frozen_by}`))),
        s.helpers.unfrozen_banks.map((u) => h("div", { class: "small warn-text" }, `${u} is not frozen: parley freeze-tasks ${u} --by <name>`)))),
      panel("Arms", h("div", { class: "small mono" }, s.helpers.arms.join(", ")))));
}
function environmentView(s) {
  const e = s.environment;
  const row = (k, v, ok = true) => [h("dt", null, k), h("dd", { class: ok ? "" : "warn-text" }, v)];
  return panel("Server environment", h("dl", { class: "kv" },
    row("Database", e.database === "postgres" ? "PostgreSQL" : "SQLite (development)", e.database === "postgres"),
    row("Object store", e.object_store === "minio" ? "MinIO" : "filesystem (development)", e.object_store === "minio"),
    row("Console auth", e.auth, e.auth !== "dev (no token)"),
    row("Admin token", e.admin_token_set ? "set" : "not set (admin actions only in dev mode)", e.admin_token_set),
    row("Blind-id salt", e.blind_salt_is_default ? "DEFAULT: set PARLEY_BLIND_SALT before real judging" : "set", !e.blind_salt_is_default),
    row("Admin database login", e.admin_database ? "set (privacy deletion on PostgreSQL)" : "not set", true),
    row("Active registry", s.active_registry),
    row("Registry loaded", s.registry_loaded ? "yes" : "no", s.registry_loaded)));
}

// ================================================================== harnesses
function harnessBlock(ref) {
  const box = h("div", { class: "stack" });
  const btn = h("button", { class: "sm", onclick: async () => { btn.disabled = true; try { clear(box).append(harnessContextView(await api(`/api/harnesses/context/${ref.sha256}`), ref.sha256)); } catch (e) { toast(e.message, true); } } },
    `Show what the ${ref.harness} harness added`);
  box.append(btn);
  return [h("div", { class: "section-title" }, "Harness"), h("div", { class: "small muted" }, `${ref.harness} ${ref.version || ""} · context sha256 ${ref.sha256.slice(0, 12)}…`), box];
}
function harnessContextView(ctx, sha) {
  const block = (title, text, open = false) => h("details", { open: open || null }, h("summary", null, `${title} · ${num(text.length)} characters`), h("pre", { class: "raw" }, text));
  return h("div", { class: "stack" },
    h("dl", { class: "kv" },
      h("dt", null, "Harness"), h("dd", null, `${ctx.harness} ${ctx.version || ""}`),
      h("dt", null, "Context hash"), h("dd", { class: "mono small" }, sha || ""),
      ctx.turn_context ? [h("dt", null, "Model used"), h("dd", { class: "mono" }, ctx.turn_context.model || "–"),
        h("dt", null, "Effort / sandbox"), h("dd", { class: "mono small" }, `${ctx.turn_context.effort || "–"} · ${JSON.stringify(ctx.turn_context.sandbox_policy || "")}`),
        h("dt", null, "Approvals"), h("dd", { class: "mono small" }, ctx.turn_context.approval_policy || "–")] : null,
      ctx.init ? [h("dt", null, "Model"), h("dd", { class: "mono" }, ctx.init.model || "–"),
        h("dt", null, "Tools"), h("dd", { class: "mono small" }, JSON.stringify(ctx.init.tools)),
        h("dt", null, "MCP servers"), h("dd", { class: "mono small" }, JSON.stringify(ctx.init.mcp_servers)),
        h("dt", null, "Skills"), h("dd", { class: "mono small" }, JSON.stringify(ctx.init.skills)),
        h("dt", null, "Plugins"), h("dd", { class: "mono small" }, (ctx.init.plugins || []).map((p) => p.name).join(", ") || "none"),
        h("dt", null, "Permission mode"), h("dd", { class: "mono small" }, ctx.init.permissionMode || "–")] : null,
      ctx.skills_injected ? [h("dt", null, "Skills injected"), h("dd", { class: "mono small" }, ctx.skills_injected.join(", ") || "none")] : null,
      h("dt", null, "System prompt"), h("dd", null, ctx.system_prompt || (ctx.base_instructions ? "the harness's own (below), not replaceable" : "–"))),
    ctx.invocation ? block("Exact command line", ctx.invocation.join(" \
  ")) : null,
    ctx.config_toml ? block("config.toml in the isolated home", ctx.config_toml) : null,
    ctx.base_instructions ? block("Harness base instructions (sent before every prompt)", ctx.base_instructions) : null,
    ...(ctx.injected_messages || []).map((m) => block(`Injected ${m.role} message`, m.text)));
}
function harnessesView(s) {
  const box = h("div", { class: "stack" }, h("div", { class: "empty" }, "Inspecting harnesses…"));
  (async () => {
    let d;
    try { d = await api("/api/harnesses"); } catch (e) { clear(box).append(h("div", { class: "empty" }, e.message)); return; }
    const capture = (provider, def) => {
      const model = h("input", { value: def, style: { width: "220px" } });
      return h("div", { class: "row" }, model, h("button", { class: "sm", disabled: !s.can_write, onclick: () => act(async () => {
        await api("/api/harnesses/capture", { method: "POST", body: { provider, model_id: model.value } }); await Settings.draw();
      }, "Harness context captured") }, "Capture now (one call)"));
    };
    const last = (lc) => lc ? h("div", { class: "stack" },
      h("div", { class: "small muted" }, `Last recorded ${fmtAgo(lc.seen_at)}${lc.run_id ? " in a run" : lc.captured_by ? " by " + lc.captured_by : ""} · sha256 ${lc.sha256.slice(0, 12)}…`),
      h("button", { class: "sm", onclick: async (ev) => { const c = await api(`/api/harnesses/context/${lc.sha256}`); ev.target.replaceWith(harnessContextView(c, lc.sha256)); } }, "Show everything it added"))
      : h("div", { class: "small muted" }, "Nothing recorded yet: run an agent through it, or capture now.");
    const cc = d["claude-cli"], cx = d["codex-cli"];
    clear(box).append(
      panel("Claude Code session (claude-cli)", h("div", { class: "stack" },
        h("dl", { class: "kv" }, h("dt", null, "Installed"), h("dd", null, cc.installed ? `${cc.version} · ${cc.path}` : "no"),
          h("dt", null, "Login"), h("dd", null, cc.auth && cc.auth.loggedIn ? `logged in (${cc.auth.authMethod || "?"})` : "not logged in"),
          h("dt", null, "Billing"), h("dd", null, cc.api_key_in_env ? "ANTHROPIC_API_KEY is set: calls use the API key" : "subscription login"),
          h("dt", null, "Isolation check"), h("dd", { class: "small" }, cc.isolation_check)),
        h("div", { class: "section-title" }, "Run with"), h("ul", { class: "small", style: { margin: 0, paddingLeft: "18px" } }, cc.flags.map((f) => h("li", null, h("code", null, f)))),
        last(cc.last_context), capture("claude-cli", "claude-haiku-5-5"))),
      panel("Codex session (codex-cli)", h("div", { class: "stack" },
        h("dl", { class: "kv" }, h("dt", null, "Installed"), h("dd", null, cx.installed ? `${cx.version} · ${cx.path}` : "no"),
          h("dt", null, "Login"), h("dd", null, cx.login || "–"),
          h("dt", null, "Kept out"), h("dd", { class: "small" }, cx.would_leak_without_isolation.length ? `from ${cx.operator_home} and your home directory: ${cx.would_leak_without_isolation.join(", ")}` : "nothing found to keep out")),
        h("div", { class: "dis small" }, "Codex always adds its own base instructions, a bundled skills catalogue, a multi-agent role and an environment block. They cannot be switched off; they are recorded with every call, so Codex agents are a condition of their own."),
        h("div", { class: "section-title" }, "Run with"), h("ul", { class: "small", style: { margin: 0, paddingLeft: "18px" } }, cx.flags.map((f) => h("li", null, h("code", null, f)))),
        last(cx.last_context), capture("codex-cli", "gpt-6-sol"))),
      panel("Model servers and MCP endpoints", Object.keys(d.endpoints).length ? h("table", { class: "t" },
        h("thead", null, h("tr", null, ["Endpoint", "Kind", "Address", "Limits", "Agents"].map((x) => h("th", null, x)))),
        h("tbody", null, Object.entries(d.endpoints).map(([n, e]) => h("tr", null, h("td", null, h("b", null, n), e.host ? h("div", { class: "small muted" }, e.host) : null),
          h("td", { class: "small" }, e.kind), h("td", { class: "mono small" }, e.base_url, e.ca_bundle ? h("div", null, `CA ${e.ca_bundle}`) : null, e.mcp ? h("div", null, `tool ${e.mcp.tool} via ${e.mcp.transport}`) : null),
          h("td", { class: "small" }, `${e.max_concurrency} at once${e.max_concurrency_per_model ? `, ${e.max_concurrency_per_model} per model` : ""}${e.single_model ? " · one model" : ""} · retry ≤ ${e.retry_max_wait_s}s`),
          h("td", { class: "small" }, (e.agents || []).join(", ")))))) : h("div", { class: "muted small" }, "None in the active registry.")),
      panel("Vendor SDKs", h("dl", { class: "kv" }, Object.entries(d.vendor_sdks).map(([k, v]) => [h("dt", null, k), h("dd", { class: "mono small" }, v || "not installed")]),
        Object.entries(d.vendor_keys).map(([k, v]) => [h("dt", null, k), h("dd", null, v ? chip("set", "ok") : chip("not set"))]))));
  })();
  return box;
}

// ------------------------------------------------------------------ wiring
route(/^\/$/, Overview);
route(/^\/experiments$/, Experiments);
route(/^\/exp\/([^/]+)$/, Experiment);
route(/^\/run\/([0-9a-f-]+)$/, Run);
route(/^\/judge$/, Judge);
route(/^\/sources$/, Sources);
route(/^\/source\/([0-9a-f]{64})$/, Source);
route(/^\/memory(?:\/([^/]+))?$/, Memory);
route(/^\/chat(?:\/([^/]+))?$/, ChatLog);
route(/^\/audit$/, Audit);
route(/^\/live$/, LiveMap);
route(/^\/performance$/, Performance);
route(/^\/settings$/, Settings);

const setNav = (open) => { $("#rail").classList.toggle("open", open); $("#nav-scrim").classList.toggle("open", open); $("#nav-toggle").setAttribute("aria-expanded", String(open)); };
$("#nav-toggle").onclick = () => setNav(!$("#rail").classList.contains("open"));
$("#nav-scrim").onclick = () => setNav(false);
$("#rail").addEventListener("click", (e) => { if (e.target.closest("a")) setNav(false); });
$("#drawer-close").onclick = closeDrawer;
$("#scrim").onclick = closeDrawer;
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawer(); });
$("#operator-btn").onclick = openSettings;
$("#theme-toggle").onclick = () => { S.theme = S.theme === "dark" ? "light" : "dark"; LS.set("parley.theme", S.theme); applyTheme(); };
$("#settings").addEventListener("close", () => {
  if ($("#settings").returnValue !== "save") return;
  S.name = $("#set-name").value.trim(); S.token = $("#set-token").value.trim();
  LS.set("parley.name", S.name); LS.set("parley.token", S.token);
  applyOperator(); loadRole().then(navigate);
});
window.addEventListener("hashchange", navigate);
applyTheme(); applyOperator();
if (!S.name) openSettings();
$("#models-pill").onclick = () => openStatus();
loadRole().then(() => {
  navigate();
  if (ROLE === "judge") return;
  updateJudgeCount();
  Status.on(drawPill);
  Status.on((r, err) => Overview.drawEndpoints(r, err));
  Status.start();
});
fetch("/api/health").then((r) => r.json()).then((d) => {
  const b = d.build || {}, el = $("#build");
  el.textContent = d.build_label || ("v" + (b.version || "?"));
  el.classList.toggle("dirty", !!b.dirty);
  el.title = [`Parley ${b.version || "?"}`, b.commit ? `commit ${b.commit}` : "commit unknown",
              b.committed_at ? `committed ${b.committed_at}` : null, b.dirty ? "uncommitted changes" : null,
              b.protocol_version].filter(Boolean).join("\n");
}).catch(() => { $("#build").textContent = "version unknown"; });
