/* marketcast web UI — no build step, no dependencies. */
"use strict";

// ------------------------------------------------------------------ state
const S = {
  session: null,
  doc: null,        // /api/config response (server copy)
  cfg: null,        // working copy of the user config
  dirty: false,
  status: null,
  tab: "status",
  clock: null,      // selected clock name
  timer: null,
  marketFilter: "",
  net: localStorage.getItem("mc.net") || null,   // network being edited (multi-network configs)
  insp: { only: false, paused: false, data: null, draft: [] },   // Icecast inspector
};
// Settings every network shares; everything else belongs to a network.
const SHARED_KEYS = ["media_root", "data_dir", "output_dir", "http", "hls", "cache"];
// Tabs that edit one network: they show the network picker.
const NET_TABS = ["clocks", "schedule", "markets", "audio", "defaults", "inputs", "output"];
const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
const DAY_ALIASES = { weekdays: DAYS.slice(0, 5), weekends: DAYS.slice(5), daily: DAYS, all: DAYS };
const ACTION_LABEL = { break_start: "Break start", break_end: "Rejoin (break end)", break_toggle: "Break start/end (toggle)",
  legal_id: "Legal ID", liner: "Liner" };

// ------------------------------------------------------------------ utils
const $ = (s, r = document) => r.querySelector(s);
function h(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (k === "class") e.className = v;
    else if (k === "style") e.style.cssText = v;
    else if (k in e && k !== "list") e[k] = v;
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const k of kids.flat(9)) if (k != null && k !== false) e.append(k instanceof Node ? k : document.createTextNode(k));
  return e;
}
const clone = (o) => JSON.parse(JSON.stringify(o ?? null));
function prune(o) {               // drop empty {} / [] / null so "visited a tab" never counts as a change
  if (Array.isArray(o)) return o.map(prune);
  if (o && typeof o === "object") {
    const out = {};
    for (const [k, v] of Object.entries(o)) {
      const p = prune(v);
      if (p == null || (typeof p === "object" && !Array.isArray(p) && !Object.keys(p).length) || (Array.isArray(p) && !p.length)) continue;
      out[k] = p;
    }
    return out;
  }
  return o;
}
const same = (a, b) => JSON.stringify(prune(a)) === JSON.stringify(prune(b));
const pad = (n) => String(n).padStart(2, "0");
function fmtMMSS(sec) { if (sec == null || sec === "") return ""; sec = Math.round(+sec); return `${pad(Math.floor(sec / 60))}:${pad(sec % 60)}`; }
function fmtLen(sec) { if (sec == null || sec === "") return ""; sec = Math.round(+sec); return `${Math.floor(sec / 60)}:${pad(sec % 60)}`; }
function parseTime(v) {           // "15:00" | "15" | 15 -> seconds into hour
  if (v == null || v === "") return null;
  if (typeof v === "number") return v >= 60 ? Math.round(v) : Math.round(v * 60);  // >= 60: YAML base-60 "45:00"
  const p = String(v).trim().split(":");
  if (p.some((x) => x === "" || isNaN(+x))) return NaN;
  return p.length === 1 ? +p[0] * 60 : +p[0] * 60 + +p[1];
}
function parseLen(v) {            // "2:00" | "120" -> seconds
  if (v == null || String(v).trim() === "") return null;
  const s = String(v).trim();
  if (s.includes(":")) { const [m, x] = s.split(":"); if (isNaN(+m) || isNaN(+x)) return NaN; return +m * 60 + +x; }
  return isNaN(+s) ? NaN : +s;
}
function getPath(o, path) { return path.reduce((a, k) => (a == null ? undefined : a[k]), o); }
function setPath(o, path, v) {
  let cur = o;
  for (const k of path.slice(0, -1)) { if (cur[k] == null || typeof cur[k] !== "object") cur[k] = {}; cur = cur[k]; }
  const last = path[path.length - 1];
  if (v === undefined || v === "" || v === null) delete cur[last]; else cur[last] = v;
}
function isObj(x) { return !!x && typeof x === "object" && !Array.isArray(x); }
function deepMerge(a, b) {
  if (b === undefined) return a;
  if (!isObj(a) || !isObj(b)) return b;
  const o = { ...a };
  for (const [k, v] of Object.entries(b)) o[k] = deepMerge(a[k], v);
  return o;
}
function multi() { return Array.isArray(S.cfg?.networks); }
function NC() {                      // the config object the network tabs edit
  if (!multi()) return S.cfg;
  const n = S.cfg.networks;
  return n.find((x) => x.id === S.net) || n[0] || {};
}
function netLabel(n) { return n?.name || n?.id || "network"; }
function dflt(path) {                // what applies when the network leaves a setting blank
  const d = getPath(S.doc?.defaults || {}, path);
  if (!multi() || SHARED_KEYS.includes(path[0])) return d;
  return deepMerge(d, getPath(S.cfg, path));  // top-level keys are defaults every network inherits
}
function toast(msg, ms = 3500) {
  const t = $("#toast"); t.textContent = msg; t.classList.remove("hidden");
  clearTimeout(t._t); t._t = setTimeout(() => t.classList.add("hidden"), ms);
}
function modal(title, body, buttons, wide = false) {
  return new Promise((resolve) => {
    const box = $("#modalbox"); box.classList.toggle("wide", wide); box.replaceChildren(
      h("h3", {}, title), typeof body === "string" ? h("div", {}, body) : body,
      h("div", { class: "btns" }, buttons.map((b) => h("button", { class: b.cls || "", onclick: () => { close(); resolve(b.value); } }, b.label))));
    const m = $("#modal"); m.classList.remove("hidden");
    function close() { m.classList.add("hidden"); }
  });
}

async function ask(title, text, okLabel = "OK", danger = false) {
  return !!(await modal(title, text, [{ label: "Cancel", value: 0, cls: "ghost" }, { label: okLabel, value: 1, cls: danger ? "danger" : "primary" }]));
}
async function askText(title, label, value = "") {
  const i = h("input", { value, style: "width:100%", onkeydown: (e) => { if (e.key === "Enter") i.closest(".modal").querySelector("button.primary").click(); } });
  setTimeout(() => { i.focus(); i.select(); }, 0);
  const ok = await modal(title, h("label", { class: "f wide" }, label, i), [{ label: "Cancel", value: 0, cls: "ghost" }, { label: "OK", value: 1, cls: "primary" }]);
  return ok ? i.value.trim() : null;
}
const RANK = { viewer: 0, operator: 1, editor: 2, admin: 3 };
const can = (role) => !!S.session?.user && RANK[S.session.user.role] >= RANK[role];
const XRW = { "X-Requested-With": "marketcast" };   // the server refuses cookie POSTs without it (CSRF)

async function api(path, opts = {}) {
  const headers = { "Content-Type": "application/json", ...XRW };
  const r = await fetch(path, { ...opts, headers, body: opts.body ? JSON.stringify(opts.body) : undefined });
  if (r.status === 401 && !opts.noLogin) { await signIn(); return api(path, opts); }
  let data = null; try { data = await r.json(); } catch { /* not json */ }
  return { ok: r.ok, status: r.status, data };
}

// ------------------------------------------------------------------ accounts
function gate(form) { const g = $("#gate"); g.replaceChildren(form); g.classList.remove("hidden"); form.querySelector("input")?.focus(); }
function signIn() {
  if (S.signing) return S.signing;                  // one sign-in screen, however many requests hit 401
  S.session = { ...(S.session || {}), user: null };
  S.signing = new Promise((resolve) => {
    const user = h("input", { autocomplete: "username", placeholder: "Username", required: true });
    const pass = h("input", { type: "password", autocomplete: "current-password", placeholder: "Password", required: true });
    const err = h("p", { class: "err" });
    const btn = h("button", { class: "primary", type: "submit" }, "Sign in");
    gate(h("form", { onsubmit: async (e) => {
      e.preventDefault(); btn.disabled = true; err.textContent = "";
      const r = await api("/api/login", { method: "POST", body: { username: user.value.trim(), password: pass.value }, noLogin: true });
      btn.disabled = false;
      if (!r.ok) { err.textContent = r.data?.error || `sign-in failed (${r.status})`; pass.select(); return; }
      pass.value = ""; $("#gate").classList.add("hidden"); S.signing = null;
      S.session.user = r.data.user; afterSignIn(); resolve();
    } }, h("h1", {}, "marketcast"), h("p", { class: "sub", style: "margin:0" }, "Sign in to continue."), user, pass, err, btn));
  });
  return S.signing;
}
function setupScreen() {
  return new Promise((resolve) => {
    const code = h("input", { placeholder: "Setup code from the server log", inputMode: "numeric", autocomplete: "one-time-code", required: true });
    const user = h("input", { autocomplete: "username", placeholder: "Admin username", required: true });
    const pass = h("input", { type: "password", autocomplete: "new-password", placeholder: "Password (8+ characters)", required: true });
    const pass2 = h("input", { type: "password", autocomplete: "new-password", placeholder: "Password again", required: true });
    const err = h("p", { class: "err" });
    gate(h("form", { onsubmit: async (e) => {
      e.preventDefault(); err.textContent = "";
      if (pass.value !== pass2.value) { err.textContent = "Passwords don't match."; return; }
      const r = await api("/api/setup", { method: "POST", noLogin: true, body: { code: code.value.trim(), username: user.value.trim(), password: pass.value } });
      if (!r.ok) { err.textContent = r.data?.error || `failed (${r.status})`; return; }
      $("#gate").classList.add("hidden"); S.session.user = r.data.user; S.session.setup_required = false; resolve();
    } }, h("h1", {}, "Welcome to marketcast"),
      h("p", { class: "sub", style: "margin:0" }, "Create the first admin account. The setup code is printed in the server log (docker compose logs marketcast)."),
      code, user, pass, pass2, err, h("button", { class: "primary", type: "submit" }, "Create admin account")));
  });
}
function applyRole() {
  for (const a of document.querySelectorAll("#tabs a")) a.classList.toggle("hidden", !can(a.dataset.role || "viewer"));
  const me = $("#me"); const u = S.session?.user;
  me.classList.toggle("hidden", !u);
  if (u) me.textContent = `${u.username} · ${u.role}`;
}
async function afterSignIn() {
  applyRole();
  if (can("editor")) await loadConfig(); else S.doc = null;
  render(); refreshStatus();
}
async function meMenu() {
  const u = S.session.user;
  const v = await modal(u.username, h("p", { class: "sub" }, `Signed in as ${u.role}.`),
    [{ label: "Close", value: 0, cls: "ghost" }, { label: "Change password", value: "pw" }, { label: "Sign out everywhere", value: "all" }, { label: "Sign out", value: "out", cls: "primary" }]);
  if (v === "pw") return changePassword();
  if (v === "out" || v === "all") {
    if (S.dirty && !(await ask("Discard unsaved changes?", "You have changes that aren't saved.", "Sign out", true))) return;
    await api("/api/logout", { method: "POST", body: { everywhere: v === "all" }, noLogin: true });
    S.dirty = false; S.doc = null; $("#savebar").classList.add("hidden"); signIn();
  }
}
async function changePassword() {
  const cur = h("input", { type: "password", autocomplete: "current-password" });
  const nw = h("input", { type: "password", autocomplete: "new-password" });
  const nw2 = h("input", { type: "password", autocomplete: "new-password" });
  const ok = await modal("Change password", h("div", {}, field("Current password", cur), field("New password (8+ characters)", nw), field("New password again", nw2),
    h("p", { class: "sub" }, "Your other signed-in browsers will be signed out.")), [{ label: "Cancel", value: 0, cls: "ghost" }, { label: "Change", value: 1, cls: "primary" }]);
  if (!ok) return;
  if (nw.value !== nw2.value) return toast("New passwords don't match.");
  const r = await api("/api/password", { method: "POST", body: { current: cur.value, new: nw.value } });
  toast(r.ok ? "Password changed." : `Not changed: ${r.data?.error || r.status}`, 5000);
}

// ------------------------------------------------------------------ dirty / save
function markDirty() {
  S.dirty = !same(S.cfg, S.doc.config);
  $("#savebar").classList.toggle("hidden", !S.dirty);
  $("#issues").replaceChildren();
  if (S.dirty) {
    let ch = Object.keys({ ...S.cfg, ...S.doc.config }).filter((k) => !same(S.cfg[k], S.doc.config[k]));
    if (multi() && !S.doc.config.networks) {
      ch = ["now several networks", ...S.cfg.networks.slice(1).map((n) => `${netLabel(n)}: new network`)];
    } else if (multi() && ch.includes("networks")) {
      ch = ch.filter((k) => k !== "networks");
      const old = S.doc.config.networks || [];
      for (const n of S.cfg.networks) {
        const o = old.find((x) => x.id === n.id);
        if (!o) { ch.push(`${netLabel(n)}: new network`); continue; }
        const ks = Object.keys({ ...n, ...o }).filter((k) => !same(prune({ v: n[k] }).v ?? null, prune({ v: o[k] }).v ?? null));
        if (ks.length) ch.push(`${netLabel(n)}: ${ks.join(", ")}`);
      }
      for (const o of old) if (!S.cfg.networks.find((n) => n.id === o.id)) ch.push(`${netLabel(o)}: removed`);
    }
    $("#changed").textContent = ch.length ? `(${ch.join(", ")})` : "";
  }
}
function showIssues(res) {
  const items = [...(res.errors || []).map((e) => h("li", { class: "e" }, e)), ...(res.warnings || []).map((w) => h("li", { class: "w" }, w))];
  if (res.ok && res.restart_needed?.length) items.push(h("li", { class: "w" }, `Needs a restart to take effect: ${res.restart_needed.join(", ")}`));
  if (res.ok && !items.length) items.push(h("li", { class: "ok" }, "Looks good."));
  $("#issues").replaceChildren(h("ul", {}, items));
}
async function validate() {
  const r = await api("/api/config/validate", { method: "POST", body: { config: prune(S.cfg) } });
  showIssues(r.data || { errors: ["validation request failed"] });
  return r.data;
}
async function save(body = { config: prune(S.cfg) }) {
  const check = await api("/api/config/validate", { method: "POST", body });
  const res = check.data || {};
  showIssues(res);
  if (!res.ok) { toast("Not saved: fix the errors first."); return false; }
  let restart = false;
  if (res.restart_needed?.length) {
    const v = await modal("Restart needed",
      h("div", {}, h("p", {}, `These changes only take effect after the engine restarts: ${res.restart_needed.join(", ")}.`),
        h("p", { class: "warn" }, `Restarting drops all ${S.status?.markets ?? ""} streams for a few seconds.`)),
      [{ label: "Cancel", value: "cancel", cls: "ghost" }, { label: "Save only (apply later)", value: "save" },
       { label: "Save & restart now", value: "restart", cls: "primary" }]);
    if (v === "cancel") return false;
    restart = v === "restart";
  }
  const r = await api("/api/config", { method: "POST", body: { ...body, restart } });
  if (!r.ok) { showIssues(r.data || { errors: [`save failed (${r.status})`] }); return false; }
  toast(r.data.applied === "live" ? "Saved and applied live — no interruption." :
        r.data.applied === "restarting" ? "Saved. Restarting engine…" : `Saved (${r.data.applied}).`);
  if (restart) { await waitForRestart(); }
  await loadConfig();
  render();
  return true;
}
async function waitForRestart() {
  const t0 = Date.now();
  await new Promise((r) => setTimeout(r, 1500));
  while (Date.now() - t0 < 60000) {
    try { const r = await fetch("/health", { cache: "no-store" }); if (r.status === 200 || r.status === 503) { toast("Engine is back."); return; } } catch { /* down */ }
    await new Promise((r) => setTimeout(r, 1000));
  }
  toast("Engine did not come back within 60 s — check the container logs.", 8000);
}
async function loadConfig() {
  const r = await api("/api/config");
  if (!r.ok) { S.doc = null; return; }
  S.doc = r.data; S.cfg = clone(r.data.config); S.dirty = false;
  $("#savebar").classList.add("hidden");
  normalize();
  S.doc.config = clone(S.cfg);  // compare against the normalized form
}
function normalize() {
  for (const c of multi() ? [S.cfg, ...S.cfg.networks] : [S.cfg]) normalizeNet(c);
  if (multi() && !S.cfg.networks.find((n) => n.id === S.net)) S.net = S.cfg.networks[0]?.id || null;
}
function normalizeNet(c) {
  c.markets = (c.markets || []).map((m) => (typeof m === "object" ? m : { id: String(m) }));
  for (const clk of Object.values(c.clocks || {})) {
    clk.breaks = (clk.breaks || []).map((b) => {
      const o = { ...b };
      if (o.at != null && typeof o.at !== "string") o.at = fmtMMSS(parseTime(o.at));
      if (o.max_duration_s != null && o.duration_s == null) { o.duration_s = o.max_duration_s; delete o.max_duration_s; }
      if (o.legal_id === true) o.legal_id = "start";
      o.items = (o.items || []).map((it) => (typeof it === "string" ? { category: it, count: 1 } : it));
      return o;
    });
  }
}

// ------------------------------------------------------------------ field helpers
function inp(obj, path, o = {}) {   // text/number input bound to obj at path
  const cur = getPath(obj, path);
  const e = h("input", {
    class: o.cls || (o.type === "number" ? "num" : ""), type: o.type === "number" ? "text" : (o.type || "text"),
    inputMode: o.type === "number" ? "decimal" : undefined,
    value: o.fmt ? o.fmt(cur) : (cur ?? ""), placeholder: o.ph ?? "", title: o.title || "",
    oninput: (ev) => {
      const raw = ev.target.value;
      let v = raw.trim() === "" ? undefined : raw;
      if (v !== undefined && o.parse) v = o.parse(raw);
      else if (v !== undefined && o.type === "number") v = isNaN(+raw) ? NaN : +raw;
      const bad = typeof v === "number" && isNaN(v);
      e.classList.toggle("bad", bad);
      if (bad) return;
      setPath(obj, path, o.store ? o.store(v) : v);
      markDirty(); o.after?.();
    },
  });
  return e;
}
function field(label, control, help) { return h("label", { class: "f" }, label, control, help ? h("span", { class: "help" }, help) : null); }
function sel(obj, path, options, o = {}) {
  const cur = getPath(obj, path);
  return h("select", { onchange: (ev) => { setPath(obj, path, ev.target.value === "" ? undefined : coerce(ev.target.value)); markDirty(); o.after?.(); } },
    options.map(([v, l]) => h("option", { value: v, selected: String(cur ?? "") === String(v) }, l)));
}
function coerce(v) { return v === "true" ? true : v === "false" ? false : v; }
function chk(obj, path, label, def) {
  const cur = getPath(obj, path);
  return h("label", { class: "chk" }, h("input", { type: "checkbox", checked: cur ?? def ?? false,
    onchange: (ev) => { setPath(obj, path, ev.target.checked); markDirty(); } }), label);
}
const dfltPh = (path, suffix = "") => { const v = dflt(path); return v == null ? "" : `default ${v}${suffix}`; };

// ------------------------------------------------------------------ views
const VIEWS = {};

// ---- Status
VIEWS.status = () => {
  const root = h("div", {}, h("h1", {}, "Status"), h("p", { class: "sub" }, "Live view of the network feed and every market. Refreshes every 2 seconds."),
    h("div", { id: "stcards" }), h("div", { id: "feederr" }), h("div", { class: "panel" }, h("div", { class: "row" },
      h("strong", {}, S.status?.multi ? "Every network:" : "All markets:"), can("operator") ? cueButtons(null) : h("span", { class: "muted small" }, "(manual cues need the operator role)"),
      can("editor") ? h("button", { class: "small danger right", onclick: restartEngine }, "Restart engine") : null), ), h("div", { class: "panel", id: "sttable" }, "Loading…"));
  refreshStatus();
  return root;
};
function cueButtons(mid, net = null, netName = "") {
  const send = async (action, extra = {}) => {
    const label = ACTION_LABEL[action] || action;
    const who = mid || (net ? `all ${netName} markets` : "ALL markets");
    if (action.startsWith("break") && !mid) {
      const v = await modal(`${label} — ${who}?`, `This sends "${label}" to ${net ? `every ${netName} market` : "every market"} right now.`,
        [{ label: "Cancel", value: 0, cls: "ghost" }, { label: "Send", value: 1, cls: "primary" }]);
      if (!v) return;
    }
    const r = await api("/api/cue", { method: "POST", body: { action, markets: mid ? [mid] : undefined, network: !mid && net ? net : undefined, ...extra } });
    toast(r.ok ? `${label} → ${who}` : `Failed: ${r.data?.error || r.status}`);
    setTimeout(refreshStatus, 300);
  };
  return h("div", { class: "cues" },
    h("button", { class: "small", onclick: () => send("liner") }, "Liner"),
    h("button", { class: "small", onclick: () => send("legal_id") }, "Legal ID"),
    h("button", { class: "small", onclick: () => send("break_start") }, "Start break"),
    h("button", { class: "small", onclick: () => send("break_end") }, "Rejoin"));
}
async function restartEngine() {
  const v = await modal("Restart engine?", `All ${S.status?.markets ?? ""} streams drop for a few seconds while marketcast restarts.`,
    [{ label: "Cancel", value: 0, cls: "ghost" }, { label: "Restart", value: 1, cls: "primary" }]);
  if (!v) return;
  const r = await api("/api/restart", { method: "POST", body: {} });
  if (!r.ok) return toast(`Restart failed: ${r.data?.error || r.status}`);
  toast("Restarting…"); await waitForRestart(); await loadConfig(); render();
}
async function refreshStatus() {
  let st;
  if (!S.session?.user) return;
  try { const r = await api("/status"); if (!r.ok) return; st = r.data; } catch { return; }
  S.status = st;
  updateHealth();
  const ur = $("#udprecent");
  if (ur) ur.replaceChildren(...udpRecentRows(netStatus()?.udp));
  if (S.tab === "inputs") refreshInspector();
  if (S.tab !== "status") return;
  const card = (k, v, d, cls = "") => h("div", { class: "card" }, h("div", { class: "k" }, k), h("div", { class: "v " + cls }, v), d ? h("div", { class: "d" }, d) : null);
  const nets = st.networks || [st];
  const engineCard = card("Engine", `${st.markets} markets` + (st.multi ? ` · ${nets.length} networks` : ""), `mix load ${st.mix_load_pct}% · up ${fmtUp(st.uptime_s)}`);
  if (st.multi) {
    $("#stcards")?.replaceChildren(...nets.map((n) => h("div", { class: "netsec" },
      h("h2", {}, n.network_name, h("span", { class: "muted small" }, `  ${n.markets} market${n.markets === 1 ? "" : "s"}`)),
      h("div", { class: "cards" }, ...netCards(n, card)))), h("div", { class: "cards" }, engineCard));
  } else {
    $("#stcards")?.replaceChildren(h("div", { class: "cards" }, ...netCards(nets[0], card), engineCard));
  }
  const fe = $("#feederr");
  if (fe) fe.replaceChildren(...nets.filter((n) => !n.source.connected && n.source.last_error).map((n) =>
    h("div", { class: "note" }, h("strong", {}, st.multi ? `${n.network_name} feed: ` : "Network feed: "), n.source.last_error,
      can("editor") && (n.source.type || "icecast") === "icecast" ? h("button", { class: "small", style: "margin-left:10px",
        onclick: () => { S.autoDiag = true; if (multi()) { S.net = n.network; localStorage.setItem("mc.net", n.network); } location.hash = "#inputs"; } }, "Diagnose") : null)));
  const rowFor = (m) => { try { return statusRow(m); } catch (e) {
    console.error("status row", m.id, e);
    return h("tr", {}, h("td", {}, h("strong", {}, m.name || m.id)), h("td", { colspan: 6, class: "bad small" }, `Couldn't show this market's status: ${e.message}`));
  } };
  let rows;
  if (st.multi) {
    rows = [];
    for (const n of nets) {
      const ms = st.market_status.filter((m) => m.network === n.network);
      rows.push(h("tr", { class: "grp" }, h("td", { colspan: 6 }, h("strong", {}, n.network_name),
        h("span", { class: "muted small" }, ms.length ? "" : "  no markets yet")),
        h("td", {}, can("operator") && ms.length ? cueButtons(null, n.network, n.network_name) : "")));
      rows.push(...ms.map(rowFor));
    }
  } else rows = st.market_status.map(rowFor);
  $("#sttable")?.replaceChildren(h("table", {}, h("thead", {}, h("tr", {}, ["Market", "Local", "Mode", "Now", "Next break", "Outputs", "Manual cue"].map((x) => h("th", {}, x)))),
    h("tbody", {}, rows)));
}
function netStatus() {               // status of the network being edited
  const st = S.status;
  if (!st) return null;
  if (!multi()) return st.networks?.[0] || st;
  return (st.networks || []).find((n) => n.network === NC().id) || null;
}
function netCards(st, card) {
  const src = st.source, buf = src.buffer;
  const cards = [
    card("Network feed", src.connected ? "Connected" : "Down", `${src.type} · ${src.url || ""}`, src.connected ? "ok" : "bad"),
    card("Buffer", buf.running ? `${buf.buffered_s.toFixed(2)} s` : "Priming", `underruns ${buf.underruns} · drift fixes ${buf.drift_corrections ?? 0}`),
  ];
  if (src.packets != null) cards.push(card("Livewire packets", src.packets.toLocaleString(),
    `lost ${src.lost_packets} · late ${src.late_packets}` + (src.other_stream_packets ? ` · ${src.other_stream_packets.toLocaleString()} from another stream ignored` : "") + (src.sender ? ` · from ${src.sender.split(" ")[0]}` : ""),
    src.other_stream_packets ? "warn" : ""));
  if (src.last_metadata?.StreamTitle) cards.push(card("Network metadata", src.last_metadata.StreamTitle));
  if (st.gpio) cards.push(card("GPIO node", st.gpio.connected ? "Connected" : "Down", `${st.gpio.host} · ${st.gpio.events} relay events`, st.gpio.connected ? "ok" : "bad"));
  if (st.udp) cards.push(card("UDP cues", st.udp.listening ? "Listening" : "Down", st.udp.listening ? `port ${st.udp.listen.split(":").pop()} · ${st.udp.received} messages · ${st.udp.events} cues` : st.udp.error || "", st.udp.listening ? "ok" : "bad"));
  cards.push(card("Last cue", src.last_cue ? src.last_cue.action : "—", src.last_cue ? `${src.last_cue.raw} · ${new Date(src.last_cue.at * 1000).toLocaleTimeString()}` : ""));
  return cards;
}
function statusRow(m) {
  {
    const mode = m.overlay ? "overlay" : m.mode;
    const nb = m.next_breaks?.[0];
    const enc = m.encoder;
    return h("tr", {},
      h("td", {}, h("strong", {}, m.name), m.name !== m.id ? h("div", { class: "muted small" }, m.id) : null),
      h("td", { class: "mono" }, m.local_time.slice(11, 19)),
      h("td", {}, h("span", { class: `badge ${mode}` }, mode === "overlay" ? (m.overlay.includes("id") ? "ID" : "liner") : mode),
        breaksSwitch(m)),
      h("td", { class: "small" }, m.break ? `${m.break.slot || "unscheduled"} · ${fmtLen(m.break.elapsed_s)}${m.break.duration_s ? " / " + fmtLen(m.break.duration_s) : ""} · ${m.break_playing || ""}`
        : m.skipped_break ? h("span", { class: "skipnote" }, `Skipped break ${m.skipped_break.slot || m.skipped_break.break_id || ""} · on the network ${fmtLen(m.skipped_break.elapsed_s)}`)
        : (m.overlay || "")),
      h("td", { class: "small" }, nb ? `${nb.at.slice(0, 5)} (in ${fmtLen(nb.in_s)}) · ${nb.slot} · ${nb.length_s ? fmtLen(nb.length_s) : h("span", { class: "warn" }, "no length")}` : h("span", { class: "muted" }, "—")),
      h("td", { class: "small" }, outputCell(m.id, enc)),
      h("td", {}, can("operator") ? cueButtons(m.id) : ""));
  }
}
// Take the network's local breaks, or skip them and stay on the network (saved per market).
function breaksSwitch(m) {
  const take = m.take_breaks !== false;
  if (!can("operator")) return take ? null : h("div", { class: "skipnote small" }, "skipping breaks");
  const flip = async () => {
    if (take && m.break) {
      const v = await modal(`Skip breaks on ${m.name || m.id}?`, "A break is playing now: it ends and the network comes back on the air.",
        [{ label: "Cancel", value: 0, cls: "ghost" }, { label: "Skip breaks", value: 1, cls: "primary" }]);
      if (!v) return;
    }
    const r = await api("/api/breaks", { method: "POST", body: { take: !take, markets: [m.id] } });
    toast(r.ok ? `${m.name || m.id}: ${take ? "skipping breaks, staying on the network" : "taking breaks"}` : `Failed: ${r.data?.error || r.status}`);
    setTimeout(refreshStatus, 300);
  };
  return h("div", { class: "brkswitch", title: take ? "Breaks play here. Click to skip them and stay on the network."
      : "Breaks are skipped: the network stays on the air. Click to take breaks again." },
    h("button", { class: `small ${take ? "on" : ""}`, onclick: take ? null : flip }, "Take breaks"),
    h("button", { class: `small ${take ? "" : "on skip"}`, onclick: take ? flip : null }, "Skip"));
}
function mountPath(url) {
  try { return new URL(url).pathname; } catch { return String(url || "").replace(/^[a-z]+:\/\/[^/]*/i, "") || String(url); }
}
function outputCell(mid, enc) {
  const lines = [];
  if (enc.hls !== false) {
    const up = !!enc.hls_alive;
    lines.push(h("div", {}, h("span", { class: up ? "ok" : "bad" }, "● "),
      h("a", { href: `/hls/${mid}/index.m3u8`, target: "_blank" }, "HLS"),
      enc.media_sequence != null ? h("span", { class: "muted" }, ` seq ${enc.media_sequence}`) : ""));
  }
  const ice = enc.icecast;
  if (ice) {
    lines.push(h("div", { title: ice.error || ice.metadata_error || "" },
      h("span", { class: ice.connected ? "ok" : "bad" }, "● "),
      h("a", { href: ice.mount, target: "_blank" }, `Icecast ${mountPath(ice.mount)}`),
      ice.connected ? h("span", { class: "muted" }, ` ${ice.format} ${ice.bitrate} · ${fmtUp(ice.connected_s)}`)
        : h("span", { class: "bad" }, ` ${ice.error || "connecting…"}`)));
  }
  return lines.length ? lines : h("span", { class: "bad" }, "no outputs");
}
function fmtUp(s) { const d = Math.floor(s / 86400), hh = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60); return d ? `${d}d ${hh}h` : hh ? `${hh}h ${m}m` : `${m}m`; }
async function updateHealth() {
  try {
    const r = await fetch("/health", { cache: "no-store" }); const d = await r.json();
    $("#health .dot").className = "dot " + (d.ok ? "ok" : "bad");
    $("#health .txt").textContent = d.ok ? "On air" : d.problems.join("; ");
    $("#health").title = d.ok ? "Engine health: all good" : d.problems.join("\n");
  } catch { $("#health .dot").className = "dot bad"; $("#health .txt").textContent = "Engine unreachable"; }
}

// ---- Clocks
VIEWS.clocks = () => {
  const c = NC(); c.clocks = c.clocks || {};
  const names = Object.keys(c.clocks);
  if (!S.clock || !c.clocks[S.clock]) S.clock = names[0] || null;
  const sends = rejoinGuess();
  const list = h("div", { class: "list" },
    names.map((n) => h("button", { class: "item" + (n === S.clock ? " on" : ""), onclick: () => { S.clock = n; render(); } },
      n, h("span", { class: "muted small" }, `${c.clocks[n].breaks?.length || 0} break${c.clocks[n].breaks?.length === 1 ? "" : "s"}`))),
    h("button", { class: "small", onclick: addClock }, "+ New clock"));
  const right = S.clock ? clockEditor(S.clock) : h("p", { class: "muted" }, "No clocks yet.");
  return h("div", {}, h("h1", {}, "Program clocks"),
    h("p", { class: "sub" }, "Where the network's breaks fall in the hour and how long each one is. When a break cue arrives, each market matches it to the nearest break here (in its own time zone) and plays that break's content."),
    !sends ? h("div", { class: "note" }, "This feed sends no rejoin, so each break's ", h("strong", {}, "length"), " is what ends it. Breaks without a length are hatched in orange.") : null,
    h("div", { class: "cols" }, h("div", {}, list), right));
};
function rejoinGuess() {
  const c = NC(); const ends = ["break_end", "break_toggle"];
  if (c.engine?.expect_rejoin != null) return !!c.engine.expect_rejoin;
  if (c.gpio?.host || c.udp?.port) return [...(c.gpio?.host ? c.gpio.map || [] : []), ...(c.udp?.port ? c.udp.map || [] : [])].some((r) => ends.includes(r.action));
  if ((c.source?.type || "icecast") === "icecast") return (c.triggers || dflt(["triggers"]) || []).some((r) => ends.includes(r.action));
  return false;
}
async function addClock() {
  const name = await askText("New clock", "Name (e.g. weekday, weekend, overnight)");
  if (!name) return;
  if (NC().clocks[name]) return toast("A clock with that name already exists.");
  NC().clocks[name] = { breaks: [] }; S.clock = name; markDirty(); render();
}
function clockEditor(name) {
  const clk = NC().clocks[name]; clk.breaks = clk.breaks || [];
  const cats = Object.keys({ ...(dflt(["market_defaults", "categories"]) || {}), ...(NC().market_defaults?.categories || {}) });
  const usedBy = scheduleUse(name);
  const tl = h("div", { class: "timeline" });
  const drawTL = () => {
    tl.replaceChildren(...[0, 10, 20, 30, 40, 50].map((m) => h("div", { class: "tick", style: `left:${m / 60 * 100}%` }, `:${pad(m)}`)),
      ...clk.breaks.map((b) => {
        const t = parseTime(b.at); if (t == null || isNaN(t)) return null;
        const len = b.duration_s;
        return h("div", { class: "blk" + (len ? "" : " nolen"), title: `${b.name} at :${b.at} · ${len ? fmtLen(len) : "no length"}`,
          style: `left:${t / 3600 * 100}%; width:${Math.max((len || 30) / 3600 * 100, 0.6)}%` }, b.name);
      }));
  };
  drawTL();
  const tbody = h("tbody");
  const drawRows = () => tbody.replaceChildren(...clk.breaks.map((b, i) => breakRow(clk, b, i, cats, () => { drawTL(); }, () => { drawRows(); drawTL(); })));
  drawRows();
  return h("div", { class: "panel" },
    h("div", { class: "row" }, h("h2", { style: "margin:0" }, name),
      h("span", { class: "muted small" }, usedBy.length ? `used by: ${usedBy.join(", ")}` : "not used by the schedule"),
      h("span", { class: "right" }),
      h("button", { class: "small", onclick: async () => { const n = await askText("Rename clock", "New name", name); if (!n || n === name) return; renameClock(name, n); } }, "Rename"),
      h("button", { class: "small", onclick: async () => { const n = await askText("Duplicate clock", "Name for the copy", name + "_copy"); if (!n) return; NC().clocks[n] = clone(clk); S.clock = n; markDirty(); render(); } }, "Duplicate"),
      h("button", { class: "small danger", onclick: async () => { if (usedBy.length) return toast("Remove it from the schedule first."); if (!(await ask(`Delete clock ${name}?`, "Its breaks are removed from the config when you save.", "Delete", true))) return; delete NC().clocks[name]; S.clock = null; markDirty(); render(); } }, "Delete")),
    tl,
    h("table", {}, h("thead", {}, h("tr", {}, ["Name", "At (mm:ss)", "Length (m:ss)", "Break ID", "Match ±s", "Legal ID", "Local content", ""].map((x) => h("th", {}, x)))), tbody),
    h("div", { class: "row", style: "margin-top:10px" },
      h("button", { class: "small", onclick: () => { clk.breaks.push({ name: nextBreakName(clk), at: "00:00", duration_s: 120, items: [{ category: "spots", count: 2 }] }); markDirty(); drawRows(); drawTL(); } }, "+ Add break"),
      h("button", { class: "small ghost", onclick: () => { clk.breaks.sort((a, b) => parseTime(a.at) - parseTime(b.at)); markDirty(); drawRows(); } }, "Sort by time")));
}
function nextBreakName(clk) { const used = new Set(clk.breaks.map((b) => b.name)); for (const c of "ABCDEFGHIJKLMNOPQRSTUVWXYZ") if (!used.has(c)) return c; return "X" + clk.breaks.length; }
function breakRow(clk, b, i, cats, redraw, redrawAll) {
  const items = h("div", { class: "chips" });
  const drawItems = () => items.replaceChildren(...(b.items || []).map((it, j) => h("span", { class: "chip" },
    h("select", { onchange: (e) => { it.category = e.target.value; markDirty(); } }, [...new Set([...cats, it.category])].map((cname) => h("option", { selected: cname === it.category }, cname))),
    "×", h("input", { value: it.count ?? 1, oninput: (e) => { const n = parseInt(e.target.value, 10); e.target.classList.toggle("bad", !(n > 0)); if (n > 0) { it.count = n; markDirty(); } } }),
    h("button", { class: "icon small ghost", title: "remove", onclick: () => { b.items.splice(j, 1); markDirty(); drawItems(); } }, "✕"))),
    h("button", { class: "small ghost", onclick: () => { b.items = b.items || []; b.items.push({ category: cats.includes("spots") ? "spots" : cats[0], count: 1 }); markDirty(); drawItems(); } }, "+"));
  drawItems();
  return h("tr", {},
    h("td", {}, inp(b, ["name"], { cls: "num" })),
    h("td", {}, inp(b, ["at"], { cls: "time", ph: "mm:ss", parse: (v) => { const t = parseTime(v); return isNaN(t) || t < 0 || t >= 3600 ? NaN : t; }, store: (t) => fmtMMSS(t), after: redraw })),
    h("td", {}, inp(b, ["duration_s"], { cls: "time", ph: "none", fmt: fmtLen, parse: (v) => { const t = parseLen(v); return t === null ? undefined : (isNaN(t) || t <= 0 ? NaN : t); }, after: redraw })),
    h("td", {}, inp(b, ["id"], { cls: "num", ph: "—" })),
    h("td", {}, inp(b, ["window_s"], { type: "number", ph: "300" })),
    h("td", {}, sel(b, ["legal_id"], [["", "—"], ["start", "at start"], ["end", "at end"]])),
    h("td", {}, items),
    h("td", {}, h("button", { class: "icon small danger", title: "delete break", onclick: () => { clk.breaks.splice(i, 1); markDirty(); redrawAll(); } }, "✕")));
}
function scheduleUse(name) {
  const s = NC().schedule || {}; const out = [];
  if (s.default === name) out.push("default");
  (s.rules || []).forEach((r, i) => { if (r.clock === name) out.push(`rule ${i + 1}`); });
  return out;
}
function renameClock(old, nw) {
  if (NC().clocks[nw]) return toast("That name is taken.");
  const c = {}; for (const [k, v] of Object.entries(NC().clocks)) c[k === old ? nw : k] = v; NC().clocks = c;
  const s = NC().schedule || {}; if (s.default === old) s.default = nw;
  for (const r of s.rules || []) if (r.clock === old) r.clock = nw;
  S.clock = nw; markDirty(); render();
}

// ---- Schedule
function parseDays(spec) {
  if (spec == null) return new Set(DAYS);
  const out = new Set();
  for (const it of (Array.isArray(spec) ? spec : [spec])) { const k = String(it).toLowerCase(); (DAY_ALIASES[k] || [k.slice(0, 3)]).forEach((d) => out.add(d)); }
  return out;
}
function parseHours(spec) {
  if (spec == null || spec === "") return new Set([...Array(24).keys()]);
  const out = new Set();
  for (const part of String(Array.isArray(spec) ? spec.join(",") : spec).split(",")) {
    const s = part.trim(); if (!s) continue;
    if (s.includes("-")) { const [a, b] = s.split("-").map(Number); for (let x = a; x <= b; x++) out.add(x); } else out.add(+s);
  }
  return out;
}
VIEWS.schedule = () => {
  const c = NC(); c.schedule = c.schedule || {}; const s = c.schedule; s.rules = s.rules || [];
  const clocks = Object.keys(c.clocks || {});
  const colors = Object.fromEntries(clocks.map((n, i) => [n, `var(--c${i % 6})`]));
  const grid = h("div", { class: "grid" });
  const drawGrid = () => {
    const cells = [h("div", { class: "h" }), ...[...Array(24).keys()].map((x) => h("div", { class: "h" }, x))];
    DAYS.forEach((d, di) => {
      cells.push(h("div", { class: "d" }, d));
      for (let hr = 0; hr < 24; hr++) {
        const rule = s.rules.find((r) => parseDays(r.days).has(d) && parseHours(r.hours).has(hr));
        const name = rule ? rule.clock : s.default;
        cells.push(h("div", { title: `${d} ${pad(hr)}:00 → ${name || "no clock"}`, style: `background:${colors[name] || "transparent"};${name ? "" : "border:1px dashed var(--line)"}` }));
      }
    });
    grid.replaceChildren(...cells);
  };
  drawGrid();
  const tbody = h("tbody");
  const drawRules = () => tbody.replaceChildren(...s.rules.map((r, i) => {
    const days = parseDays(r.days);
    return h("tr", {},
      h("td", { class: "muted" }, i + 1),
      h("td", {}, h("div", { class: "chips" }, DAYS.map((d) => h("span", { class: "daychip" + (days.has(d) ? " on" : ""), onclick: () => {
        days.has(d) ? days.delete(d) : days.add(d); r.days = DAYS.filter((x) => days.has(x)); markDirty(); drawRules(); drawGrid(); } }, d)))),
      h("td", {}, inp(r, ["hours"], { ph: "0-23", title: "e.g. 0-4, 22-23", after: drawGrid })),
      h("td", {}, sel(r, ["clock"], clocks.map((n) => [n, n]), { after: drawGrid })),
      h("td", {}, h("button", { class: "icon small", disabled: i === 0, onclick: () => { [s.rules[i - 1], s.rules[i]] = [s.rules[i], s.rules[i - 1]]; markDirty(); drawRules(); drawGrid(); } }, "↑"),
        h("button", { class: "icon small danger", onclick: () => { s.rules.splice(i, 1); markDirty(); drawRules(); drawGrid(); } }, "✕")));
  }));
  drawRules();
  return h("div", {}, h("h1", {}, "Schedule"),
    h("p", { class: "sub" }, "Which clock runs in each hour, in each market's local time. Rules are checked top to bottom; the first match wins, otherwise the default clock runs."),
    h("div", { class: "panel" }, h("div", { class: "row" }, field("Default clock", sel(s, ["default"], [["", "— none —"], ...clocks.map((n) => [n, n])], { after: drawGrid })))),
    h("div", { class: "panel" }, h("table", {}, h("thead", {}, h("tr", {}, ["#", "Days", "Hours", "Clock", ""].map((x) => h("th", {}, x)))), tbody),
      h("button", { class: "small", style: "margin-top:10px", onclick: () => { s.rules.push({ days: DAYS.slice(5), hours: "0-23", clock: clocks[0] }); markDirty(); drawRules(); drawGrid(); } }, "+ Add rule")),
    h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "Week at a glance"), grid,
      h("div", { class: "legend" }, clocks.map((n) => h("span", { style: `--c:${colors[n]}` }, n)))));
};

// ---- Markets
VIEWS.markets = () => {
  const c = NC(); c.markets = c.markets || [];
  const byNet = S.doc.running_by_network;      // a market only counts as running on the network that runs it
  const running = new Set(byNet && multi() ? byNet[NC().id] || [] : S.doc.running_markets || []);
  const tzl = h("datalist", { id: "tzlist" }, (S.doc.timezones || []).map((z) => h("option", { value: z })));
  const tbody = h("tbody");
  const draw = () => tbody.replaceChildren(...c.markets.map((m, i) => ({ m, i }))
    .filter(({ m }) => !S.marketFilter || JSON.stringify(m).toLowerCase().includes(S.marketFilter))
    .map(({ m, i }) => {
      const extra = Object.fromEntries(Object.entries(m).filter(([k]) => !["id", "name", "timezone", "outputs", "icecast"].includes(k)));
      const own = m.categories?.legal_ids?.path;
      const idCell = h("td", { class: "small" },
        own ? h("span", {}, `${[].concat(own).length} picked`) : h("span", { class: "muted" }, "whole folder"), " ",
        h("button", { class: "small", onclick: async () => { if (await pickAudio(m, "legal_ids")) draw(); } }, "Pick…"));
      const ov = h("textarea", { rows: 4, class: "hidden", value: Object.keys(extra).length ? JSON.stringify(extra, null, 1) : "",
        placeholder: '{"mix": {"duck_db": -9, "break_end_policy": "finish"}}',
        oninput: (e) => { try { const o = e.target.value.trim() ? JSON.parse(e.target.value) : {}; e.target.classList.remove("bad");
          for (const k of Object.keys(m)) if (!["id", "name", "timezone", "outputs", "icecast"].includes(k)) delete m[k]; Object.assign(m, o); markDirty(); } catch { e.target.classList.add("bad"); } } });
      return h("tr", {},
        h("td", {}, inp(m, ["id"], { cls: "num", ph: "id" })),
        h("td", {}, inp(m, ["name"], { ph: m.id })),
        h("td", {}, h("input", { list: "tzlist", value: m.timezone || "", placeholder: NC().market_defaults?.timezone || dflt(["market_defaults", "timezone"]),
          oninput: (e) => { setPath(m, ["timezone"], e.target.value.trim() || undefined); markDirty(); } })),
        h("td", { class: "small" }, outputsPicker(m, draw)),
        idCell,
        h("td", { class: "small" }, Object.keys(extra).length ? h("span", { class: "mono" }, Object.keys(extra).join(", ")) : h("span", { class: "muted" }, "defaults"),
          " ", h("button", { class: "small ghost", onclick: () => ov.classList.toggle("hidden") }, "edit"), ov),
        h("td", { class: "small" }, running.has(String(m.id)) ? h("span", { class: "ok" }, "running") : h("span", { class: "warn" }, "new — restart")),
        h("td", {}, h("button", { class: "icon small danger", onclick: async () => { if (!(await ask(`Remove market ${m.id}?`, "Its stream stops after you save and restart.", "Remove", true))) return; c.markets.splice(i, 1); markDirty(); draw(); } }, "✕")));
    }));
  draw();
  const bulk = h("textarea", { rows: 5, placeholder: "kabc, KABC Los Angeles, America/Los_Angeles\nwxyz, WXYZ Detroit, America/Detroit" });
  return h("div", {}, tzl, h("h1", {}, "Markets"),
    h("p", { class: "sub" }, `${c.markets.length} markets. Each gets its own stream at /hls/<id>/index.m3u8. Name and time zone changes apply live; adding or removing a market needs a restart. Per-market overrides (mix, categories, clocks…) are JSON on top of the market defaults.`),
    h("div", { class: "panel" }, h("div", { class: "row", style: "margin-bottom:8px" },
      h("input", { placeholder: "Filter…", value: S.marketFilter, oninput: (e) => { S.marketFilter = e.target.value.toLowerCase(); draw(); } })),
      h("table", {}, h("thead", {}, h("tr", {}, ["ID", "Name", "Time zone", "Outputs", "Legal IDs", "Other overrides", "", ""].map((x) => h("th", {}, x)))), tbody),
      h("button", { class: "small", style: "margin-top:10px", onclick: () => { c.markets.push({ id: "new" + (c.markets.length + 1) }); markDirty(); draw(); } }, "+ Add market")),
    h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "Add many"), h("p", { class: "sub" }, "One market per line: id, name, time zone."), bulk,
      h("button", { class: "small", style: "margin-top:8px", onclick: () => {
        const have = new Set(c.markets.map((m) => String(m.id))); let n = 0, skip = 0;
        for (const line of bulk.value.split("\n")) {
          const [id, name, tz] = line.split(",").map((x) => x?.trim());
          if (!id) continue; if (have.has(id)) { skip++; continue; }
          const m = { id }; if (name) m.name = name; if (tz) m.timezone = tz; c.markets.push(m); have.add(id); n++;
        }
        bulk.value = ""; markDirty(); draw(); toast(`Added ${n} market(s)${skip ? `, skipped ${skip} existing` : ""}.`);
      } }, "Add")));
};

function defaultOutputs() {
  return [].concat(NC().market_defaults?.outputs ?? dflt(["market_defaults", "outputs"]) ?? ["hls"]);
}
function outputsPicker(m, redraw) {
  const cur = [].concat(m.outputs ?? defaultOutputs());
  const toggle = (k, on) => {
    let next = ["hls", "icecast"].filter((x) => (x === k ? on : cur.includes(x)));
    if (!next.length) { toast("A market needs at least one output."); redraw(); return; }
    if (JSON.stringify(next) === JSON.stringify(defaultOutputs())) delete m.outputs; else m.outputs = next;
    markDirty(); redraw();
  };
  return h("span", { class: "chips", title: m.outputs ? "set for this market" : "from Market defaults / Output tab" },
    ["hls", "icecast"].map((k) => h("label", { class: "chk" }, h("input", { type: "checkbox", checked: cur.includes(k), onchange: (e) => toggle(k, e.target.checked) }),
      k === "hls" ? "HLS" : "Icecast")),
    cur.includes("icecast") ? h("button", { class: "small ghost", title: "Icecast settings for this market", onclick: () => icecastForMarket(m, redraw) }, "⚙") : null);
}
async function icecastForMarket(m, redraw) {
  const d = { ...(dflt(["market_defaults", "icecast"]) || {}), ...(NC().market_defaults?.icecast || {}) };
  const o = clone(m.icecast || {});
  const f = (k, label, ph) => field(label, inp(o, [k], { ph: ph ?? (d[k] != null && d[k] !== "" ? String(d[k]).replace("{market}", m.id).replace("{name}", m.name || m.id) : "") }));
  const ok = await modal(`Icecast for ${m.name || m.id}`, h("div", {},
    h("p", { class: "sub" }, "Blank fields use the defaults from the Output tab (shown in grey)."),
    h("div", { class: "row" }, f("mount", "Mount"), f("host", "Server"), f("port", "Port"), f("password", "Source password", d.password ? "(default)" : "")),
    h("div", { class: "row" }, field("Format", sel(o, ["format"], [["", `default (${d.format || "mp3"})`], ["mp3", "MP3"], ["aac", "AAC"], ["opus", "Opus (Ogg)"], ["ogg", "Vorbis (Ogg)"]])),
      f("bitrate", "Bitrate"), f("name", "Stream name"), f("genre", "Genre"))),
    [{ label: "Cancel", value: 0, cls: "ghost" }, { label: "Use", value: 1, cls: "primary" }], true);
  if (!ok) return;
  if (Object.keys(o).length) m.icecast = o; else delete m.icecast;
  markDirty(); redraw();
}

// ---- Audio: upload and manage the files for every category, per market or shared
function marketList() { return (NC().markets || []).map((m) => (typeof m === "string" ? { id: m } : m)); }
function allCategories(m) {
  return Object.keys({ ...(dflt(["market_defaults", "categories"]) || {}), ...(NC().market_defaults?.categories || {}), ...(m?.categories || {}) });
}
function catEntries(m, cat) {         // what this market plays for a category: its own pick, else the defaults
  const own = [].concat(m.categories?.[cat]?.path || []);
  const fill = (x) => String(x).replace(/\{(\w+)\}/g, (all, k) => (k === "market" ? m.id : (typeof m[k] === "string" ? m[k] : all)));
  return own.length ? own.map(fill) : catSpec(m, cat);
}
function catTemplate(cat) {           // the default folder pattern, e.g. "{market}/liners"
  const p = getPath(NC(), ["market_defaults", "categories", cat, "path"]) ?? dflt(["market_defaults", "categories", cat, "path"]);
  return [].concat(p || []).map(String);
}
VIEWS.audio = () => {
  const mk = marketList();
  if (!S.audioMarket || (S.audioMarket !== "_shared" && !mk.some((m) => m.id === S.audioMarket))) S.audioMarket = mk[0]?.id || "_shared";
  const grid = h("div", { class: "audiogrid" });
  const m = mk.find((x) => x.id === S.audioMarket);
  const cards = [];
  if (m) {
    for (const cat of allCategories(m)) {
      const entries = catEntries(m, cat);
      const folders = entries.filter((p) => !AUDIO_RX.test(p));
      const picked = entries.length - folders.length;
      const own = folders.find((f) => catTemplate(cat).some((t) => t.includes("{market}") && t.replace("{market}", m.id) === f)) || folders[0];
      const tmpl = catTemplate(cat).find((t) => t.includes("{market}") && t.replace("{market}", m.id) === own);
      const sharedFolder = !!own && !tmpl && !m.categories?.[cat]?.path && !own.split("/").includes(m.id);
      cards.push(audioCard({ title: cat, folder: own, shared: sharedFolder, also: folders.filter((f) => f !== own), picked: m.categories?.[cat]?.path ? picked : 0,
        everyMarket: tmpl ? () => [...new Set(marketList().map((x) => { const f = catEntries(x, cat).filter((p) => !AUDIO_RX.test(p)); return f.find((p) => p === tmpl.replace("{market}", x.id)) || f[0]; }).filter(Boolean))] : null }));
    }
  } else {
    const shared = new Set();
    for (const x of mk.length ? mk : [{ id: "" }]) for (const cat of allCategories(x)) for (const t of catTemplate(cat)) if (!t.includes("{") && !AUDIO_RX.test(t)) shared.add(`${cat}|${t}`);
    for (const k of [...shared].sort()) { const [cat, folder] = k.split("|"); cards.push(audioCard({ title: cat, folder, shared: true })); }
    if (!cards.length) cards.push(h("p", { class: "muted" }, "No shared folders are set up. Shared folders are category folders without {market} in them (Market defaults)."));
  }
  grid.replaceChildren(...cards);
  return h("div", {}, h("h1", {}, "Audio"),
    h("p", { class: "sub" }, "Drop audio files on a category to add them. New files go on air at the next rotation: no save or restart needed. Removed files go to a .trash folder in the media folder, not deleted."),
    h("div", { class: "panel" }, h("div", { class: "row" },
      field("Show", h("select", { onchange: (e) => { S.audioMarket = e.target.value; render(); } },
        ...mk.map((x) => h("option", { value: x.id, selected: x.id === S.audioMarket }, x.name ? `${x.name} (${x.id})` : x.id)),
        h("option", { value: "_shared", selected: S.audioMarket === "_shared" }, "Shared folders (all markets)"))))),
    grid);
};
function audioCard(o) {
  const list = h("div", { class: "files" }, h("p", { class: "muted small" }, "Loading…"));
  const status = h("div", { class: "small muted" });
  const count = h("span", { class: "muted small" });
  const every = o.everyMarket ? h("input", { type: "checkbox" }) : null;
  const inp = h("input", { type: "file", multiple: true, class: "hidden", accept: "audio/*,.wav,.mp3,.mp2,.flac,.m4a,.aac,.ogg,.opus,.aif,.aiff", onchange: () => { send([...inp.files]); inp.value = ""; } });
  const drop = h("div", { class: "drop", onclick: () => inp.click() }, "Drop audio files here, or click to choose");
  drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("over"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("over"));
  drop.addEventListener("drop", (e) => { e.preventDefault(); drop.classList.remove("over"); send([...e.dataTransfer.files]); });
  const playBtn = (p) => h("button", { class: "icon small ghost", title: "play / stop", onclick: () => {
    if (player.dataset.p === p && !player.paused) { player.pause(); return; }
    player.src = mediaUrl(p); player.dataset.p = p; player.play().catch((err) => toast(`Cannot play: ${err.message}`));
  } }, "▶");
  async function load() {
    if (!o.folder) { list.replaceChildren(h("p", { class: "warn small" }, "No folder is set for this category, so files can't be uploaded here. Set one under Market defaults.")); return; }
    const r = await api(`/api/media?path=${encodeURIComponent(o.folder)}`);
    const files = r.data?.files || [];
    count.textContent = `${files.length} file${files.length === 1 ? "" : "s"}`;
    list.replaceChildren(...(files.length ? files.map((f) => h("div", { class: "fi" }, playBtn(f.path),
      h("span", { class: "n", title: f.path }, f.name),
      h("span", { class: "meta" }, `${fmtSize(f.size)} · ${new Date(f.mtime * 1000).toLocaleDateString()}`),
      h("button", { class: "icon small ghost danger", title: "remove", onclick: async () => {
        if (!await ask(`Remove ${f.name}?`, `It stops playing and moves to the .trash folder in the media folder (${f.path}).`, "Remove", true)) return;
        const d = await api("/api/media/delete", { method: "POST", body: { path: f.path } });
        if (d.ok) { toast(`Removed ${f.name}`); load(); } else toast(`Remove failed: ${d.data?.error || d.status}`, 6000);
      } }, "✕")))
      : [h("p", { class: "muted small" }, r.data?.exists === false ? "No files yet (the folder is created on the first upload)." : "No audio files in this folder yet.")]));
  }
  async function send(files) {
    files = files.filter((f) => AUDIO_RX.test(f.name));
    if (!files.length) return toast("Those aren't audio files (wav, mp3, flac, m4a, aac, ogg, opus, aiff).", 6000);
    const targets = every?.checked ? o.everyMarket() : [o.folder];
    let replace = null, done = 0, failed = 0, skipped = 0;
    const total = files.length * targets.length;
    for (const folder of targets) for (const file of files) {
      status.textContent = `Uploading ${done + failed + skipped + 1} of ${total}: ${file.name}${targets.length > 1 ? " → " + folder : ""}…`;
      const q = `path=${encodeURIComponent(folder)}&name=${encodeURIComponent(file.name)}`;
      let r = await fetch(`/api/media/upload?${q}`, { method: "POST", body: file, headers: XRW });
      if (r.status === 409) {
        if (replace === null) replace = await ask("Replace existing files?", `${file.name} (and maybe others) is already there. Replace files that have the same name?`, "Replace", true);
        if (!replace) { skipped++; continue; }
        r = await fetch(`/api/media/upload?${q}&overwrite=1`, { method: "POST", body: file, headers: XRW });
      }
      if (r.ok) done++;
      else { failed++; const d = await r.json().catch(() => ({})); toast(`${file.name}: ${d.error || r.status}`, 8000); }
    }
    status.textContent = `${done} uploaded` + (targets.length > 1 ? ` to ${targets.length} markets` : "") + (skipped ? `, ${skipped} kept as they were` : "") + (failed ? `, ${failed} failed` : "") + ".";
    load();
  }
  load();
  return h("div", { class: "audiocard" },
    h("h3", {}, o.title, count, o.shared ? h("span", { class: "muted small", title: "every market that uses this folder plays these files" }, "shared by all markets") : null),
    h("div", { class: "folder" }, o.folder ? `media/${o.folder}` : "no folder"),
    o.also?.length ? h("div", { class: "small muted" }, `Also plays from: ${o.also.join(", ")}`) : null,
    o.picked ? h("div", { class: "note small" }, `This market plays only ${o.picked} picked file(s) for ${o.title}. Uploads land in the folder; pick them on the Markets tab (Pick…) to play them.`) : null,
    drop, inp,
    every ? h("label", { class: "chk small" }, every, "Upload to every market's folder") : null,
    status, list);
}

// ---- Audio picker (browse the media root, preview, upload, pick files per market+category)
const AUDIO_RX = /\.(wav|mp3|mp2|flac|aac|m4a|ogg|opus|aiff?)$/i;
const player = new Audio();
function mediaUrl(p) { return "/media/" + p.split("/").map(encodeURIComponent).join("/"); }
function fmtSize(b) { return b > 1048576 ? `${(b / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(b / 1024))} KB`; }
function catSpec(m, cat) {          // the folder(s) a category falls back to for this market, {market} filled in
  const p = getPath(NC(), ["market_defaults", "categories", cat, "path"]) ?? dflt(["market_defaults", "categories", cat, "path"]);
  const fill = (x) => String(x).replace(/\{(\w+)\}/g, (all, k) => (k === "market" ? m.id : (typeof m[k] === "string" ? m[k] : all)));
  return [].concat(p || []).map(fill);
}
async function pickAudio(m, cat) {
  const cats = Object.keys({ ...(dflt(["market_defaults", "categories"]) || {}), ...(NC().market_defaults?.categories || {}), ...(m.categories || {}) });
  let sel = [].concat(m.categories?.[cat]?.path || []);
  const fallback = catSpec(m, cat);
  let cwd = fallback.find((p) => !AUDIO_RX.test(p)) || "";
  let listing = null;
  const head = h("div");
  const left = h("div", { class: "pane" });
  const right = h("div", { class: "pane" });
  const upl = h("input", { type: "file", multiple: true, accept: "audio/*,.wav,.mp3,.flac,.m4a,.aac,.ogg", class: "hidden", onchange: () => upload(upl.files) });
  const playBtn = (p) => h("button", { class: "icon small ghost", title: "play / stop", onclick: (e) => {
    e.stopPropagation();
    if (player.dataset.p === p && !player.paused) { player.pause(); return; }
    player.src = mediaUrl(p); player.dataset.p = p; player.play().catch((err) => toast(`Cannot play: ${err.message}`));
  } }, "▶");
  const drawHead = () => head.replaceChildren(
    h("div", { class: "row" },
      field("Category", h("select", { onchange: async (e) => { await apply(); cat = e.target.value; sel = [].concat(m.categories?.[cat]?.path || []); await go(catSpec(m, cat).find((p) => !AUDIO_RX.test(p)) || ""); drawHead(); } },
        cats.map((c) => h("option", { selected: c === cat }, c)))),
      h("p", { class: "sub", style: "flex:1;margin:0" }, sel.length
        ? `${m.name || m.id} plays only the ${sel.length} item(s) on the right, in ${(m.categories?.[cat]?.mode || getPath(NC(), ["market_defaults", "categories", cat, "mode"]) || dflt(["market_defaults", "categories", cat, "mode"]) || "sequential")} order.`
        : `Nothing picked: ${m.name || m.id} plays every audio file in ${fallback.join(", ") || "(no folder set)"}.`)));
  const drawRight = () => right.replaceChildren(
    h("div", { class: "row", style: "margin-bottom:6px" }, h("strong", {}, `Picked (${sel.length})`), h("span", { class: "right" }),
      sel.length ? h("button", { class: "small ghost", onclick: () => { sel = []; redraw(); } }, "Clear") : null),
    ...(sel.length ? sel.map((p, i) => h("div", { class: "fi" },
      AUDIO_RX.test(p) ? playBtn(p) : h("span", { title: "whole folder" }, "📁"),
      h("span", { class: "n", title: p }, p),
      h("button", { class: "icon small ghost", disabled: i === 0, title: "move up", onclick: () => { [sel[i - 1], sel[i]] = [sel[i], sel[i - 1]]; redraw(); } }, "↑"),
      h("button", { class: "icon small ghost", title: "remove", onclick: () => { sel.splice(i, 1); redraw(); } }, "✕")))
      : [h("p", { class: "muted small" }, "Click files on the left to add them. Pick a folder with “+ whole folder” to include everything in it.")]));
  const drawLeft = () => {
    const parts = cwd ? cwd.split("/") : [];
    const crumbs = h("div", { class: "crumbs" }, h("a", { onclick: () => go("") }, "media"),
      parts.map((p, i) => ["/", h("a", { onclick: () => go(parts.slice(0, i + 1).join("/")) }, p)]));
    if (!listing) return left.replaceChildren(crumbs, h("p", { class: "muted" }, "Loading…"));
    const rows = [];
    if (cwd) rows.push(h("div", { class: "fi dir" }, h("span", {}, "↰"), h("span", { class: "n", onclick: () => go(parts.slice(0, -1).join("/")) }, "..")));
    for (const d of listing.dirs) rows.push(h("div", { class: "fi dir" }, h("span", {}, "📁"), h("span", { class: "n", onclick: () => go(d.path) }, d.name)));
    for (const f of listing.files) {
      const on = sel.includes(f.path);
      rows.push(h("div", { class: "fi" + (on ? " on" : "") }, playBtn(f.path),
        h("label", { class: "n", style: "cursor:pointer" }, h("input", { type: "checkbox", checked: on, onchange: () => { on ? sel.splice(sel.indexOf(f.path), 1) : sel.push(f.path); redraw(); } }), " ", f.name),
        h("span", { class: "meta" }, `${fmtSize(f.size)} · ${new Date(f.mtime * 1000).toLocaleDateString()}`)));
    }
    if (!listing.exists) rows.push(h("p", { class: "warn small" }, "This folder does not exist yet. Upload a file to create it."));
    else if (!listing.dirs.length && !listing.files.length) rows.push(h("p", { class: "muted small" }, "Empty folder."));
    left.replaceChildren(crumbs,
      h("div", { class: "row", style: "margin-bottom:6px" },
        h("button", { class: "small", onclick: () => upl.click() }, "Upload here…"), upl,
        cwd && !sel.includes(cwd) ? h("button", { class: "small ghost", onclick: () => { sel.push(cwd); redraw(); } }, "+ whole folder") : null,
        listing.files.length ? h("button", { class: "small ghost", onclick: () => { for (const f of listing.files) if (!sel.includes(f.path)) sel.push(f.path); redraw(); } }, "Select all files") : null),
      ...rows);
  };
  const redraw = () => { drawHead(); drawLeft(); drawRight(); };
  async function go(path) {
    cwd = path; listing = null; drawLeft();
    const r = await api(`/api/media?path=${encodeURIComponent(path)}`);
    listing = r.data && r.data.dirs ? r.data : { exists: false, dirs: [], files: [] };
    drawLeft();
  }
  async function upload(files) {
    for (const file of files) {
      const q = `path=${encodeURIComponent(cwd)}&name=${encodeURIComponent(file.name)}`;
      let r = await fetch(`/api/media/upload?${q}`, { method: "POST", body: file, headers: XRW });
      if (r.status === 409 && await ask(`Replace ${file.name}?`, "A file with that name is already in this folder.", "Replace", true))
        r = await fetch(`/api/media/upload?${q}&overwrite=1`, { method: "POST", body: file, headers: XRW });
      const d = await r.json().catch(() => ({}));
      if (r.ok) { if (!sel.includes(d.path)) sel.push(d.path); toast(`Uploaded ${file.name}`); } else if (r.status !== 409) toast(`Upload failed: ${d.error || r.status}`, 6000);
    }
    upl.value = ""; await go(cwd); redraw();
  }
  async function apply() {           // write the selection for the current category into the market
    const cur = [].concat(m.categories?.[cat]?.path || []);
    if (JSON.stringify(cur) === JSON.stringify(sel)) return false;
    m.categories = m.categories || {};
    if (sel.length) m.categories[cat] = { ...(m.categories[cat] || {}), path: sel.length === 1 ? sel[0] : [...sel] };
    else if (m.categories[cat]) { delete m.categories[cat].path; if (!Object.keys(m.categories[cat]).length) delete m.categories[cat]; }
    if (!Object.keys(m.categories).length) delete m.categories;
    markDirty(); return true;
  }
  redraw(); go(cwd);
  const v = await modal(`Audio for ${m.name || m.id}`, h("div", {}, head, h("div", { class: "picker" }, left, right)),
    [{ label: "Cancel", value: 0, cls: "ghost" }, { label: "Use selection", value: 1, cls: "primary" }], true);
  player.pause();
  if (!v) return false;
  await apply();
  return true;
}

// ---- Market defaults
VIEWS.defaults = () => {
  const c = NC(); c.market_defaults = c.market_defaults || {}; const md = c.market_defaults;
  const P = (...p) => ["market_defaults", ...p];
  const num = (path, label, help, suffix = "") => field(label, inp(md, path, { type: "number", ph: dfltPh(P(...path), suffix) }), help);
  const cats = md.categories || clone(dflt(P("categories"))) || {};
  const own = () => { md.categories = cats; };
  const ctb = h("tbody");
  const drawCats = () => ctb.replaceChildren(...Object.entries(cats).map(([name, cat]) => h("tr", {},
    h("td", { class: "mono" }, name),
    h("td", {}, h("input", { style: "width:100%", value: [].concat(cat.path || []).join(", "),
      oninput: (e) => { const p = e.target.value.split(",").map((x) => x.trim()).filter(Boolean); cat.path = p.length === 1 ? p[0] : p; own(); markDirty(); } })),
    h("td", {}, sel(cat, ["mode"], [["", "sequential"], ["shuffle", "shuffle"]], { after: () => { own(); markDirty(); } })),
    h("td", {}, h("button", { class: "icon small danger", onclick: () => { delete cats[name]; own(); markDirty(); drawCats(); } }, "✕")))));
  drawCats();
  return h("div", {}, h("h1", {}, "Market defaults"),
    h("p", { class: "sub" }, "Settings every market inherits unless it overrides them. Blank fields use the built-in default shown in grey. All of these apply live."),
    h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "Breaks"),
      h("div", { class: "row" },
        field("When a rejoin arrives mid-spot", sel(md, ["mix", "break_end_policy"], [["", "cut to network (default)"], ["finish", "finish the current spot"]])),
        field("Default break length", inp(md, ["mix", "default_break_s"], { cls: "time", ph: "none", fmt: fmtLen, parse: (v) => { const t = parseLen(v); return t === null ? undefined : (isNaN(t) || t <= 0 ? NaN : t); } }), "if neither cue nor clock gives one"),
        num(["mix", "max_break_s"], "Safety cap (s)", "break never runs longer"),
        num(["mix", "toggle_holdoff_s"], "Toggle holdoff (s)", "break_toggle only"),
        h("div", {}, chk(md, ["mix", "rejoin_after_spots"], "Rejoin as soon as local spots finish (no fill)"))),
      h("div", { class: "row" },
        field("Rejoin cuts (Audio tab → rejoin)", sel(md, ["mix", "rejoin_mix"], [["", "over the network's rejoin audio (network ducks)"], ["clear", "in the clear, then the network returns"]], { after: render }),
          "only if the market has rejoin audio; otherwise breaks go straight back to the network"),
        md.mix?.rejoin_mix === "clear" ? null
          : num(["mix", "rejoin_duck_db"], "Network under rejoin cuts (dB)", "default: same as under liners"))),
    h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "Mix"),
      h("div", { class: "row" },
        num(["mix", "duck_db"], "Network under liners/IDs (dB)"), num(["mix", "duck_ms"], "Duck ramp (ms)"), num(["mix", "duck_lead_ms"], "Duck lead (ms)"),
        num(["mix", "fade_ms"], "Break crossfade (ms)"), num(["mix", "liner_db"], "Liner (dB)"), num(["mix", "legal_id_db"], "Legal ID (dB)"),
        num(["mix", "spot_db"], "Spots (dB)"), num(["mix", "fill_db"], "Fill (dB)"), num(["mix", "rejoin_db"], "Rejoin cuts (dB)"))),
    h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "Legal ID & failsafes"),
      h("div", { class: "row" },
        field("How legal IDs mix", sel(md, ["mix", "legal_id_mix"], [["", "over the network (network ducks)"], ["under", "under the network (network stays at full level)"]], { after: render }),
          "a market can override this: Markets → Other overrides, {\"mix\": {\"legal_id_mix\": \"under\"}}"),
        md.mix?.legal_id_mix === "under"
          ? num(["mix", "legal_id_under_db"], "ID level under the network (dB)", "default −12; raise toward 0 if it's too quiet")
          : null),
      h("div", { class: "row" },
        h("div", {}, chk(md, ["legal_id_failsafe", "enabled"], "Force a legal ID if none aired near the top of the hour", true)),
        field("Deadline (mm:ss)", inp(md, ["legal_id_failsafe", "deadline"], { cls: "time", ph: "02:00" })),
        field("Counts if aired after", inp(md, ["legal_id_failsafe", "window_before"], { cls: "time", ph: "05:00" }), "mm:ss before the hour"),
        num(["fallback", "after_s"], "Fallback after network loss (s)"))),
    h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "Media & time"),
      h("div", { class: "row" },
        field("Default time zone", h("input", { list: "tzlist2", value: md.timezone || "", placeholder: dflt(P("timezone")), oninput: (e) => { setPath(md, ["timezone"], e.target.value.trim() || undefined); markDirty(); } })),
        h("datalist", { id: "tzlist2" }, (S.doc.timezones || []).map((z) => h("option", { value: z }))),
        h("label", { class: "f wide" }, "Traffic log folder", inp(md, ["traffic_dir"], { ph: dflt(P("traffic_dir")) }), h("span", { class: "help" }, "{market} = market id; daily YYYY-MM-DD.csv"))),
      h("h2", {}, "Categories (folders under the media root)"),
      h("table", {}, h("thead", {}, h("tr", {}, ["Name", "Folders ({market} = market id, comma-separated)", "Rotation", ""].map((x) => h("th", {}, x)))), ctb),
      h("button", { class: "small", style: "margin-top:10px", onclick: async () => { const n = await askText("New category", "Name (e.g. promos, liners_weather)"); if (!n) return; cats[n] = { path: `{market}/${n}` }; own(); markDirty(); drawCats(); } }, "+ Add category")));
};

// ---- Input & cues
VIEWS.inputs = () => {
  const c = NC(); c.source = c.source || {}; const src = c.source;
  const type = src.type || "icecast";
  const lines = (path, label, help) => h("label", { class: "f wide" }, label,
    h("textarea", { rows: 3, value: [].concat(getPath(src, path) || []).join("\n"), oninput: (e) => { const v = e.target.value.split("\n").map((x) => x.trim()).filter(Boolean); setPath(src, path, v.length ? v : undefined); markDirty(); } }),
    help ? h("span", { class: "help" }, help) : null);
  const typeFields = {
    icecast: [lines(["urls"], "Stream URLs", "First is primary; the rest are backups, tried in order."),
      field("Username", inp(src, ["username"], { ph: "if the stream needs one" }), "Listener sign-in, sent to every URL above."),
      field("Password", inp(src, ["password"], { type: "password", ph: src.username ? "required" : "" }), "Any characters are fine here."),
      urlCredNote(src),
      h("div", {}, chk(src, ["fire_initial_cue"], "Act on a cue already in the metadata when connecting")),
      h("div", { class: "diagbar" },
        h("button", { id: "diagbtn", onclick: () => runDiagnose(src) }, "Diagnose stream"),
        h("span", { class: "help" }, "Checks each URL step by step from this server: address, route, connection, sign-in, audio and decoding. Uses what's typed here, saved or not.")),
      h("div", { id: "diag-out", class: "diag-out" })],
    livewire: [field("Livewire channel", inp(src, ["channel"], { type: "number" }), lwAddr(src.channel)),
      field("…or stream address", inp(src, ["address"], { ph: "239.192.4.210" })),
      field("Backup channels", inp(src, ["backup_channels"], { ph: "1235, 1236", fmt: (v) => [].concat(v || []).join(", "), parse: (v) => v.split(",").map((x) => +x.trim()).filter((x) => x > 0) })),
      field("Host NIC IP (Livewire VLAN)", inp(src, ["interface"], { ph: "10.10.1.20" })),
      field("Encoding", sel(src, ["encoding"], [["", "L24"], ["L16", "L16"]])),
      field("No-audio timeout (s)", inp(src, ["timeout_s"], { type: "number", ph: "3" }))],
    ffmpeg: [lines(["urls"], "Input URLs", "Anything ffmpeg can open (HLS, SRT, RTP…). Cues come from GPIO or the API.")],
  };
  c.engine = c.engine || {};
  const g = c.gpio || {};
  const gpioOn = c.gpio != null;
  const map = (g.map = g.map || []);
  const mtb = h("tbody");
  const drawMap = () => mtb.replaceChildren(...map.map((r, i) => h("tr", {},
    h("td", {}, inp(r, ["port"], { type: "number", cls: "num" })), h("td", {}, inp(r, ["pin"], { type: "number", cls: "num" })),
    h("td", {}, sel(r, ["when"], [["closed", "closes (pulse)"], ["open", "opens"]])),
    h("td", {}, sel(r, ["action"], Object.entries(ACTION_LABEL), { after: () => render() })),
    h("td", {}, ["break_start", "break_toggle"].includes(r.action) ? inp(r, ["duration"], { cls: "time", ph: "from clock", fmt: fmtLen, parse: (v) => { const t = parseLen(v); return t === null ? undefined : (isNaN(t) || t <= 0 ? NaN : t); } }) : ""),
    h("td", {}, ["break_start", "break_toggle"].includes(r.action) ? inp(r, ["break_id"], { cls: "num", ph: "—" }) : ""),
    h("td", {}, r.action === "liner" ? inp(r, ["category"], { cls: "num", ph: "liners" }) : ""),
    h("td", {}, h("button", { class: "icon small danger", onclick: () => { map.splice(i, 1); markDirty(); drawMap(); } }, "✕")))));
  drawMap();
  const udpOn = c.udp != null;
  const u = c.udp || {};
  const umap = (u.map = u.map || []);
  const utb = h("tbody");
  const isHex = (r) => r.hex != null;
  const lenCell = (r) => ["break_start", "break_toggle"].includes(r.action) ? inp(r, ["duration"], { cls: "time", ph: "from clock", fmt: fmtLen, parse: (v) => { const t = parseLen(v); return t === null ? undefined : (isNaN(t) || t <= 0 ? NaN : t); } }) : "";
  const drawUdp = () => utb.replaceChildren(...umap.map((r, i) => h("tr", {},
    h("td", {}, h("select", { onchange: (ev) => { const v = isHex(r) ? r.hex : r.match; delete r.hex; delete r.match;
        if (ev.target.value === "hex") r.hex = v ?? ""; else r.match = v ?? ""; markDirty(); drawUdp(); } },
      h("option", { value: "text", selected: !isHex(r) }, "Text"), h("option", { value: "hex", selected: isHex(r) }, "Hex bytes"))),
    h("td", {}, inp(r, [isHex(r) ? "hex" : "match"], { cls: "mono", ph: isHex(r) ? "FF 01 02" : "^BREAK" })),
    h("td", {}, sel(r, ["action"], Object.entries(ACTION_LABEL), { after: () => drawUdp() })),
    h("td", {}, lenCell(r)),
    h("td", {}, ["break_start", "break_toggle"].includes(r.action) ? inp(r, ["break_id"], { cls: "num", ph: "—" }) : ""),
    h("td", {}, r.action === "liner" ? inp(r, ["category"], { cls: "num", ph: "liners" }) : ""),
    h("td", {}, h("button", { class: "icon small danger", onclick: () => { umap.splice(i, 1); markDirty(); drawUdp(); } }, "✕")))));
  drawUdp();
  S.udpAddRule = udpOn ? (m) => {
    umap.push(m.startsWith("hex ") ? { hex: m.slice(4), action: "break_start" }
      : { match: "^" + m.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "$", action: "break_start" });
    markDirty(); drawUdp(); toast("Rule added: pick its action, then Save.");
  } : null;
  const allowStr = Array.isArray(u.allow) ? u.allow.join(", ") : (u.allow || "");
  const usingDefaultTriggers = !c.triggers;
  const trig = c.triggers || clone(dflt(["triggers"])) || [];
  const ttb = h("tbody");
  const drawTrig = () => ttb.replaceChildren(...trig.map((r, i) => h("tr", {},
    h("td", {}, usingDefaultTriggers && !c.triggers ? h("span", { class: "mono" }, r.match) : inp(r, ["match"], { cls: "mono" })),
    h("td", {}, usingDefaultTriggers && !c.triggers ? ACTION_LABEL[r.action] : sel(r, ["action"], Object.entries(ACTION_LABEL))),
    h("td", {}, c.triggers ? h("button", { class: "icon small danger", onclick: () => { trig.splice(i, 1); markDirty(); drawTrig(); } }, "✕") : ""))));
  drawTrig();
  const sends = rejoinGuess();
  return h("div", {}, h("h1", {}, "Input & cues"),
    h("p", { class: "sub" }, "Where the network audio comes from, and what tells marketcast to play breaks, liners and IDs. Changes here need an engine restart (streams drop for a few seconds), except metadata patterns and UDP rules, which apply live."),
    h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "Network audio"),
      h("div", { class: "row" }, field("Source", sel(src, ["type"], [["icecast", "Icecast / Shoutcast"], ["livewire", "Livewire / AES67 (satellite receiver)"], ["ffmpeg", "Other (ffmpeg)"]], { after: render })), ...typeFields[type]),
      h("div", { class: "row", style: "margin-top:12px" },
        field("Jitter buffer (s)", inp(c.engine, ["prebuffer_s"], { type: "number", ph: type === "livewire" ? "0.5 recommended" : "default 2" })),
        field("Cue offset (ms)", inp(c.engine, ["cue_offset_ms"], { type: "number", ph: "0" }), "+ later, − earlier"))),
    h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "Satellite receiver relays (GPIO)"),
      h("div", { class: "row" },
        h("div", {}, h("label", { class: "chk" }, h("input", { type: "checkbox", checked: gpioOn, onchange: (e) => {
          if (e.target.checked) c.gpio = { host: "", map: map.length ? map : [{ port: 1, pin: 1, when: "closed", action: "break_start" }], ...(c.gpio || {}) };
          else delete c.gpio;
          markDirty(); render(); } }), "Use relay closures from an Axia GPIO node")),
        gpioOn ? [field("GPIO node IP", inp(c.gpio, ["host"], { ph: "10.10.1.50" })), field("LWRP port", inp(c.gpio, ["port"], { type: "number", ph: "93" })),
          field("Password", inp(c.gpio, ["password"], { type: "password", ph: "none" })), field("Debounce (ms)", inp(c.gpio, ["debounce_ms"], { type: "number", ph: "250" }))] : null),
      gpioOn ? [h("table", { style: "margin-top:12px" }, h("thead", {}, h("tr", {}, ["Port", "Pin", "Fires when relay…", "Action", "Break length", "Break ID", "Liner category", ""].map((x) => h("th", {}, x)))), mtb),
        h("button", { class: "small", style: "margin-top:10px", onclick: () => { map.push({ port: 1, pin: map.length + 1, when: "closed", action: "liner" }); markDirty(); drawMap(); } }, "+ Add relay")] : null),
    h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "UDP messages"),
      h("p", { class: "sub" }, "For devices that send a UDP message on a relay or event, such as an Audiocaster: point the device at this server's IP and the port below. Rules apply live; turning this on or changing the port needs a restart."),
      h("div", { class: "row" },
        h("div", {}, h("label", { class: "chk" }, h("input", { type: "checkbox", checked: udpOn, onchange: (e) => {
          if (e.target.checked) c.udp = { port: 5005, map: umap.length ? umap : [{ match: "^BREAK", action: "break_start" }], ...(c.udp || {}) };
          else delete c.udp;
          markDirty(); render(); } }), "Listen for UDP cue messages")),
        udpOn ? [field("UDP port", inp(c.udp, ["port"], { type: "number", ph: "5005" }), "Docker bridge: keep 5005 (the host port is MARKETCAST_UDP_PORT). Host networking: the server's own port"),
          field("Only accept from", h("input", { value: allowStr, placeholder: "any sender", oninput: (ev) => {
            const v = ev.target.value.split(/[\s,]+/).filter(Boolean); if (v.length) c.udp.allow = v; else delete c.udp.allow; markDirty(); } }), "IPs or networks, comma-separated"),
          field("Debounce (ms)", inp(c.udp, ["debounce_ms"], { type: "number", ph: "250" }))] : null),
      udpOn ? [h("table", { style: "margin-top:12px" }, h("thead", {}, h("tr", {}, ["Match", "Pattern", "Action", "Break length", "Break ID", "Liner category", ""].map((x) => h("th", {}, x)))), utb),
        h("button", { class: "small", style: "margin-top:10px", onclick: () => { umap.push({ match: "", action: "liner" }); markDirty(); drawUdp(); } }, "+ Add message"),
        h("p", { class: "help", style: "margin-top:8px" }, "Text patterns are regular expressions (case-insensitive), matched against each line of the message; first match wins. Tokens like id=B dur=120 cat=weather in the message are read automatically."),
        h("h3", {}, "Last messages received"),
        h("table", {}, h("thead", {}, h("tr", {}, ["Time", "From", "Message", "Result", ""].map((x) => h("th", {}, x)))),
          h("tbody", { id: "udprecent" }, ...udpRecentRows(netStatus()?.udp)))] : null),
    h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "Break end"),
      h("div", { class: "row" }, field("Does this feed send a rejoin?", sel(c.engine, ["expect_rejoin"], [["", `auto (looks like ${sends ? "yes" : "no"})`], ["true", "yes"], ["false", "no — use break lengths"]], { after: render }))),
      !sends ? h("div", { class: "note" }, "No rejoin: each break ends after its length — from the relay rule above, else the clock's break length (Clocks tab), else the default break length (Market defaults).") : null),
    type === "icecast" ? h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "Metadata cues (Icecast StreamTitle)"),
      h("p", { class: "sub" }, "Regular expressions matched against the stream title; first match wins. Tokens like id=B dur=120 cat=weather are read automatically."),
      h("table", {}, h("thead", {}, h("tr", {}, ["Pattern", "Action", ""].map((x) => h("th", {}, x)))), ttb),
      usingDefaultTriggers ? h("button", { class: "small", style: "margin-top:10px", onclick: () => { c.triggers = trig; markDirty(); render(); } }, "Customize these")
        : h("button", { class: "small", style: "margin-top:10px", onclick: () => { trig.push({ match: "^LINER", action: "liner" }); markDirty(); drawTrig(); } }, "+ Add pattern")) : null,
    type === "icecast" ? inspectorPanel() : null);
};

// A password typed into a stream URL breaks if it has @ # / ? or :, and shows in places.
// Offer to move it into the Username / Password fields.
// Same rule as the server: the last @ followed by a host name; userinfo with / ? # needs its colon first.
const URL_CRED_RX = /^([a-z][a-z0-9+.-]*:\/\/)((?:[^/?#:@]*:.*|[^/?#]*))@((?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::\d+)?(?:[/?#][^@]*)?)$/i;
function urlCredNote(src) {
  const urls = [].concat(src.urls || []);
  const withCred = urls.filter((u) => URL_CRED_RX.test(u));
  if (!withCred.length) return null;
  const move = () => {
    let user = null, pw = null;
    src.urls = urls.map((u) => {
      const m = u.match(URL_CRED_RX);
      if (!m) return u;
      const i = m[2].indexOf(":");
      const dec = (s) => { try { return decodeURIComponent(s); } catch { return s; } };
      user = user ?? dec(i < 0 ? m[2] : m[2].slice(0, i));
      pw = pw ?? dec(i < 0 ? "" : m[2].slice(i + 1));
      return m[1] + m[3];
    });
    if (user != null) { src.username = user; src.password = pw; }
    markDirty(); render(); toast("Moved the sign-in into Username and Password. Save to use it.");
  };
  return h("div", { class: "note" }, "A stream URL has a username and password in it. That works, but the password then shows in this box and in the YAML. ",
    h("button", { class: "small", onclick: move }, "Move them to the fields"));
}

// ---- Stream diagnosis: where exactly does the connection stop?
const DIAG_ICON = { ok: "✓", warn: "!", fail: "✕", info: "i" };
async function runDiagnose(src) {
  const out = $("#diag-out"), btn = $("#diagbtn");
  if (!out) return;
  const urls = [].concat(src.urls || []).filter(Boolean);
  if (!urls.length) return out.replaceChildren(h("div", { class: "note" }, "Enter a stream URL first."));
  btn.disabled = true; btn.textContent = "Checking… (up to 30 s)";
  out.replaceChildren(h("div", { class: "muted small" }, `Checking ${urls.length} URL${urls.length > 1 ? "s" : ""} from the marketcast server…`));
  const r = await api("/api/diagnose", { method: "POST", body: { network: multi() ? NC().id : undefined, urls,
    username: src.username ?? "", password: src.password ?? "" } });
  btn.disabled = false; btn.textContent = "Diagnose stream";
  if (!r.ok) return out.replaceChildren(h("div", { class: "note" }, `Couldn't run the check: ${r.data?.error || r.status}`));
  out.replaceChildren(...r.data.reports.map((rep, i) => h("div", { class: `diag diag-${rep.result}` },
    h("div", { class: "diag-head" }, h("span", { class: `diag-badge ${rep.result}` }, rep.result === "ok" ? "Works" : rep.result === "warn" ? "Works, with warnings" : "Not working"),
      h("span", { class: "mono small" }, (urls.length > 1 ? (i ? `Backup ${i}: ` : "Primary: ") : "") + rep.url)),
    h("div", { class: "diag-sum" }, rep.summary),
    h("ol", { class: "diag-steps" }, ...rep.steps.map((s) => h("li", { class: "st-" + s.status },
      h("span", { class: "di" }, DIAG_ICON[s.status] || "·"),
      h("div", {}, h("strong", {}, s.step), " ", s.detail, s.hint ? h("div", { class: "hint" }, s.hint) : null)))))));
}

// ---- Icecast inspector: what the feed's metadata says, and what each change cued
function draftTriggers() { const c = NC(); return c.triggers || dflt(["triggers"]) || []; }
function cueLabel(cue, rules) {
  if (!cue) return h("span", { class: "muted" }, "no cue");
  const r = rules?.[cue.rule];
  const extra = [cue.break_id && `id=${cue.break_id}`, cue.duration && `dur=${cue.duration}`, cue.category && `cat=${cue.category}`].filter(Boolean).join(" ");
  return h("span", { title: r ? `pattern ${cue.rule + 1}: ${r.match}` : "" },
    h("span", { class: `badge cue-${cue.action}` }, ACTION_LABEL[cue.action] || cue.action),
    h("span", { class: "muted small" }, ` pattern ${cue.rule + 1}${extra ? " · " + extra : ""}`));
}
function inspectorPanel() {
  const I = S.insp;
  const tryIn = h("input", { placeholder: "Type a title to see what it would cue, e.g. LEGAL_ID", class: "mono", style: "flex:1; min-width:260px",
    oninput: async (e) => {
      const v = e.target.value; const out = $("#insp-try");
      if (!v) return out.replaceChildren();
      const r = await api("/api/triggers/test", { method: "POST", body: { rules: draftTriggers(), samples: [{ StreamTitle: v }] } });
      out.replaceChildren(r.data?.error ? h("span", { class: "bad" }, r.data.error) : cueLabel(r.data?.results?.[0], draftTriggers()));
    } });
  const panel = h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "Icecast inspector"),
    h("p", { class: "sub" }, "Every metadata change the feed sends, newest first, and what it cued. Use it to see exactly what the network sends around a legal ID or a break, then make a pattern from it. "
      + "\"Your patterns\" shows what the patterns above would do, including unsaved edits."),
    h("div", { id: "insp-info", class: "small" }, "Loading…"),
    h("div", { class: "row", style: "margin:10px 0" },
      h("label", { class: "chk" }, h("input", { type: "checkbox", checked: I.only, onchange: (e) => { I.only = e.target.checked; drawInspector(); } }), "Only changes that cue something"),
      h("label", { class: "chk" }, h("input", { type: "checkbox", checked: I.paused, onchange: (e) => { I.paused = e.target.checked; if (!I.paused) refreshInspector(); } }), "Pause"),
      h("button", { class: "small", onclick: copyInspector }, "Copy as text")),
    h("div", { class: "row", style: "margin-bottom:10px" }, tryIn, h("span", { id: "insp-try" })),
    h("table", { class: "insp" }, h("thead", {}, h("tr", {}, ["Time", "Metadata", "What happened", "Your patterns", ""].map((x) => h("th", {}, x)))),
      h("tbody", { id: "insp-body" }, h("tr", {}, h("td", { colspan: 5, class: "muted" }, "Loading…")))));
  setTimeout(refreshInspector, 0);
  return panel;
}
async function refreshInspector() {
  const I = S.insp;
  if (!$("#insp-body")) return;
  const net = multi() ? NC().id : "main";
  if (!I.paused || !I.data || I.net !== net) {   // paused: keep the titles, but still re-check them against edited patterns
    const r = await api("/api/inspector" + (multi() ? `?network=${encodeURIComponent(net)}` : ""));
    if (!r.ok) { $("#insp-info")?.replaceChildren(h("span", { class: "bad" }, `Couldn't load: ${r.data?.error || r.status}`)); return; }
    I.data = r.data; I.net = net;
  }
  const r = { data: I.data };
  const samples = r.data.entries.filter((e) => e.event === "metadata").map((e) => e.fields);
  const t = samples.length ? await api("/api/triggers/test", { method: "POST", body: { rules: draftTriggers(), samples } }) : null;
  I.draftError = t?.data?.error || null;
  I.draft = t?.data?.results || [];
  drawInspector();
}
function drawInspector() {
  const I = S.insp, d = I.data, info = $("#insp-info"), body = $("#insp-body");
  if (!d || !info || !body) return;
  const si = d.stream_info || {};
  const bits = [];
  if (multi()) bits.push(h("strong", {}, d.network_name), " · ");
  bits.push(h("span", { class: d.connected ? "ok" : "bad" }, d.connected ? "● connected" : "● not connected"), " ");
  if (d.url) bits.push(h("span", { class: "mono" }, d.url), " ");
  const meta = [si.name && `name "${si.name}"`, si.content_type, si.br && `${si.br} kbps`, si.genre && `genre "${si.genre}"`,
    si.metaint ? `metadata every ${si.metaint} bytes` : null, `${d.metadata_blocks} metadata blocks received`].filter(Boolean);
  bits.push(h("div", { class: "muted" }, meta.join(" · ")));
  if (d.connected && !si.metaint) bits.push(h("div", { class: "note" }, "This stream sends no metadata (the server gave no icy-metaint), so metadata cues can't work on it. Use relays or UDP messages for cues."));
  if (!d.connected && d.last_error) bits.push(h("div", { class: "note" }, d.last_error));
  if (I.draftError) bits.push(h("div", { class: "note" }, h("strong", {}, "Your patterns have an error: "), I.draftError));
  info.replaceChildren(...bits);
  const rules = d.rules, draft = draftTriggers();
  let k = 0;   // index into the draft results (one per metadata entry, same order)
  const rows = [];
  for (const e of d.entries) {
    if (e.event !== "metadata") {
      if (!I.only) rows.push(h("tr", { class: "insp-ev" }, h("td", { class: "small mono" }, new Date(e.at * 1000).toLocaleTimeString()),
        h("td", { colspan: 4, class: "muted small" }, e.event === "connected" ? `— ${e.text} —` : `Unreadable metadata: ${e.text}`)));
      continue;
    }
    const dr = I.draft[k++] ?? null;
    if (I.only && !e.cue && !dr) continue;
    const others = Object.entries(e.fields).filter(([f]) => f !== "StreamTitle");
    const happened = e.cue ? [cueLabel(e.cue, rules), e.fired ? h("span", { class: "ok small" }, " fired") : h("div", { class: "warn small" }, e.note || "not fired")] : [cueLabel(null)];
    if (e.repeats) happened.push(h("div", { class: "muted small", title: "The same metadata was sent again. It doesn't cue again until the metadata changes." },
      `sent again ×${e.repeats}, last ${new Date(e.last_at * 1000).toLocaleTimeString()} (doesn't cue again)`));
    const differs = JSON.stringify(dr) !== JSON.stringify(e.cue);
    rows.push(h("tr", { class: e.cue ? "insp-cue" : "" },
      h("td", { class: "small mono" }, new Date(e.at * 1000).toLocaleTimeString()),
      h("td", { title: e.text }, h("div", { class: "mono" }, e.fields.StreamTitle ?? h("span", { class: "muted" }, "(no StreamTitle)")),
        ...others.map(([f, v]) => h("div", { class: "mono small muted" }, `${f}: ${v}`))),
      h("td", {}, ...happened),
      h("td", { class: differs ? "insp-diff" : "" }, differs ? cueLabel(dr, draft) : h("span", { class: "muted small" }, "same")),
      h("td", {}, can("editor") && e.fields.StreamTitle ? h("button", { class: "small", onclick: () => makeRuleFrom(e.fields.StreamTitle) }, "Make a pattern…") : "")));
  }
  body.replaceChildren(...(rows.length ? rows : [h("tr", {}, h("td", { colspan: 5, class: "muted" },
    I.only ? "Nothing has cued yet." : d.connected ? "No metadata yet. Titles appear here as the network changes them." : "Waiting for the feed to connect."))]));
}
async function makeRuleFrom(title) {
  const esc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const pat = h("input", { value: "^" + esc(title) + "$", class: "mono", style: "width:100%" });
  const act = h("select", {}, ...Object.entries(ACTION_LABEL).map(([k, v]) => h("option", { value: k, selected: k === "legal_id" }, v)));
  const res = h("div", { class: "small", style: "margin-top:6px" });
  const test = async () => {
    const r = await api("/api/triggers/test", { method: "POST", body: { rules: [{ match: pat.value, action: act.value }], samples: [{ StreamTitle: title }] } });
    res.replaceChildren(r.data?.error ? h("span", { class: "bad" }, r.data.error) : r.data?.results?.[0] ? h("span", { class: "ok" }, "Matches this title.") : h("span", { class: "bad" }, "Doesn't match this title."));
  };
  pat.oninput = test; test();
  const ok = await modal("Make a pattern from this title", h("div", {},
    h("p", { class: "mono small" }, title),
    h("label", { class: "f wide" }, "Pattern (regular expression; ^ start, $ end, \\d+ any number, .* anything)", pat), res,
    h("label", { class: "f" }, "Action", act),
    h("p", { class: "help" }, "It's added to the end of the patterns, and the first matching pattern wins. Check \"Your patterns\" in the inspector, then Save.")),
    [{ label: "Cancel", value: 0, cls: "ghost" }, { label: "Add pattern", value: 1, cls: "primary" }]);
  if (!ok) return;
  const c = NC();
  if (!c.triggers) c.triggers = clone(dflt(["triggers"]) || []);
  c.triggers.push({ match: pat.value, action: act.value });
  markDirty(); render();
  toast("Pattern added. Save to use it on air.");
}
function copyInspector() {
  const d = S.insp.data; if (!d) return;
  const lines = d.entries.map((e) => `${new Date(e.at * 1000).toLocaleTimeString()}\t${e.event === "metadata" ? e.text : "-- " + e.text}\t${e.cue ? e.cue.action + (e.fired ? "" : " (not fired)") : ""}${e.repeats ? `\tx${e.repeats + 1}` : ""}`);
  navigator.clipboard.writeText(lines.join("\n")).then(() => toast("Copied."), () => toast("Couldn't copy: the browser refused."));
}
function udpRecentRows(u) {
  if (!u) return [h("tr", {}, h("td", { colspan: 5, class: "muted" }, "Not listening yet: save and restart to start listening."))];
  if (u.error) return [h("tr", {}, h("td", { colspan: 5, class: "bad" }, u.error))];
  if (!u.recent?.length) return [h("tr", {}, h("td", { colspan: 5, class: "muted" }, `Listening on UDP ${u.listen}. Nothing received yet: send a test message from the device.`))];
  return u.recent.map((m) => h("tr", {},
    h("td", { class: "small" }, new Date(m.at * 1000).toLocaleTimeString()), h("td", { class: "mono small" }, m.from),
    h("td", { class: "mono small" }, m.message || "(empty)"),
    h("td", { class: "small" }, m.ignored ? h("span", { class: "muted" }, `ignored: ${m.ignored}`) : m.actions.length ? m.actions.map((a) => ACTION_LABEL[a] || a).join(", ") : h("span", { class: "muted" }, "no rule matched")),
    h("td", {}, !m.ignored && !m.actions.length && S.udpAddRule ? h("button", { class: "small", onclick: () => S.udpAddRule(m.message) }, "Make rule") : "")));
}
function lwAddr(ch) { ch = +ch; return ch >= 1 && ch <= 32767 ? `→ 239.192.${ch >> 8}.${ch & 255}:5004` : "1–32767"; }

// ---- Output
VIEWS.output = () => {
  const c = S.cfg; c.hls = c.hls || {}; c.http = c.http || {}; c.cache = c.cache || {};
  const num = (o, root, k, label, help) => field(label, inp(o, [k], { type: "number", ph: dfltPh([root, k]) }), help);
  const nc = NC();
  nc.market_defaults = nc.market_defaults || {};
  const md = nc.market_defaults;
  const ice = md.icecast || (md.icecast = {});
  const iph = (k) => { const v = dflt(["market_defaults", "icecast", k]); return v == null || v === "" ? "" : `default ${v}`; };
  const outs = defaultOutputs();
  const setOut = (k, on) => {
    const next = ["hls", "icecast"].filter((x) => (x === k ? on : outs.includes(x)));
    if (!next.length) return toast("Markets need at least one output.");
    md.outputs = next; markDirty(); render();
  };
  return h("div", {}, h("h1", {}, "Output"),
    h("p", { class: "sub" }, "Where each market's audio goes: HLS served by this box (for the Optimod 5950s) and/or pushed to an Icecast server. The choices and Icecast settings here are defaults; any market can override them on the Markets tab. Output and Icecast changes apply live; HLS, web server and cache settings need a restart."),
    h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "Outputs for every market"),
      h("div", { class: "row" },
        h("label", { class: "chk" }, h("input", { type: "checkbox", checked: outs.includes("hls"), onchange: (e) => setOut("hls", e.target.checked) }), "HLS (served at /hls/<market>/index.m3u8)"),
        h("label", { class: "chk" }, h("input", { type: "checkbox", checked: outs.includes("icecast"), onchange: (e) => setOut("icecast", e.target.checked) }), "Push to Icecast"))),
    h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "Icecast server"),
      h("p", { class: "sub" }, "marketcast connects to the server as a source (like an encoder would), one mount per market, and reconnects on its own. Icecast 2.4 or newer; tick \"older server\" for 2.3. Use {market} and {name} in the mount and stream name."),
      h("div", { class: "row" },
        field("Server", inp(ice, ["host"], { ph: "icecast.example.com" })),
        field("Port", inp(ice, ["port"], { type: "number", ph: iph("port") })),
        field("Source user", inp(ice, ["user"], { ph: iph("user") })),
        field("Source password", inp(ice, ["password"], { type: "password", ph: "required" })),
        field("Mount", inp(ice, ["mount"], { ph: iph("mount") })),
        h("div", {}, chk(ice, ["tls"], "TLS (https)"), chk(ice, ["legacy"], "Older server (SOURCE)"))),
      h("div", { class: "row", style: "margin-top:10px" },
        field("Format", sel(ice, ["format"], [["", "MP3 (default)"], ["aac", "AAC"], ["opus", "Opus (Ogg)"], ["ogg", "Vorbis (Ogg)"]])),
        field("Bitrate", inp(ice, ["bitrate"], { ph: iph("bitrate") })),
        field("Sample rate", inp(ice, ["sample_rate"], { type: "number", ph: "44100 (Opus 48000)" })),
        field("Channels", inp(ice, ["channels"], { type: "number", ph: iph("channels") }))),
      h("div", { class: "row", style: "margin-top:10px" },
        field("Stream name", inp(ice, ["name"], { ph: iph("name") })),
        field("Description", inp(ice, ["description"], {})),
        field("Genre", inp(ice, ["genre"], {})),
        field("Website", inp(ice, ["url"], {})),
        h("div", {}, chk(ice, ["public"], "List in directories"), chk(ice, ["metadata"], "Send now playing (MP3/AAC)", true))),
      h("div", { class: "row", style: "margin-top:10px" },
        field("Admin user for metadata", inp(ice, ["admin_user"], { ph: "same as source" })),
        field("Admin password", inp(ice, ["admin_password"], { type: "password", ph: "same as source" })))),
    h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "HLS (restart to apply)"),
      h("div", { class: "row" },
        field("Packaging", sel(c.hls, ["mode"], [["", "packed AAC .aac segments (default)"], ["ffmpeg", "ffmpeg HLS muxer (TS/fMP4)"]])),
        field("Bitrate", inp(c.hls, ["bitrate"], { ph: dfltPh(["hls", "bitrate"]) })),
        num(c.hls, "hls", "sample_rate", "Sample rate"), num(c.hls, "hls", "channels", "Channels"),
        num(c.hls, "hls", "segment_s", "Segment (s)"), num(c.hls, "hls", "list_size", "Playlist segments"),
        num(c.hls, "hls", "keep_extra", "Extra kept on disk"), num(c.hls, "hls", "start_offset", "EXT-X-START offset"),
        h("div", {}, chk(c.hls, ["metadata"], "Now-playing JSON in #EXTINF", true)))),
    h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "Web server & automation"),
      h("div", { class: "row" }, S.doc.http_port_locked
        ? field("Port inside the container", h("input", { class: "num", value: S.doc.http_port_locked, disabled: true }),
            "Fixed by the container. To change the port people browse to, set MARKETCAST_PORT on the stack in Portainer (or .env) and redeploy.")
        : num(c.http, "http", "port", "Port", "changing it needs a restart; if this runs in Docker, change the published port instead"),
        field("Automation key", inp(c.http, ["token"], { type: "password", ph: "none" }), "optional: lets scripts call the API with Authorization: Bearer <key>"),
        field("Key acts as", sel(c.http, ["token_role"], [["", "operator (fire cues)"], ["viewer", "viewer"], ["editor", "editor"], ["admin", "admin"]])))),
    h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "Audio cache"),
      h("div", { class: "row" }, num(c.cache, "cache", "budget_mb", "RAM budget (MB)"), num(c.cache, "cache", "workers", "Decoder threads"),
        field("Loudness-normalize to (LUFS)", inp(c.cache, ["normalize_lufs"], { type: "number", ph: "off" })))));
};

// ---- Users (admin)
VIEWS.users = () => {
  const tbody = h("tbody");
  const me = S.session.user.username.toLowerCase();
  const act = async (body, msg) => {
    const r = await api("/api/users", { method: "POST", body });
    if (!r.ok) { toast(r.data?.error || `failed (${r.status})`, 5000); return false; }
    if (msg) toast(msg); draw(r.data.users); return true;
  };
  const draw = (list) => tbody.replaceChildren(...list.map((u) => h("tr", {},
    h("td", {}, h("strong", {}, u.username), u.username.toLowerCase() === me ? h("span", { class: "muted small" }, " (you)") : null),
    h("td", {}, h("select", { onchange: (e) => act({ action: "update", username: u.username, role: e.target.value }, `${u.username} is now ${e.target.value}; they need to sign in again.`) },
      S.session.roles.map((r) => h("option", { value: r, selected: r === u.role }, r)))),
    h("td", { class: "small muted" }, u.last_login ? new Date(u.last_login * 1000).toLocaleString() : "never"),
    h("td", {}, h("div", { class: "cues" },
      h("button", { class: "small", onclick: async () => {
        const pw = await askText(`New password for ${u.username}`, "At least 8 characters; give it to them and have them change it.");
        if (pw) act({ action: "update", username: u.username, password: pw }, "Password set; their sessions were signed out.");
      } }, "Set password"),
      h("button", { class: "small", onclick: () => act({ action: "revoke", username: u.username }, `${u.username} signed out everywhere.`) }, "Sign out"),
      u.username.toLowerCase() !== me ? h("button", { class: "small danger", onclick: async () => {
        if (await ask(`Delete ${u.username}?`, "They can no longer sign in.", "Delete", true)) act({ action: "remove", username: u.username }, `Deleted ${u.username}.`);
      } }, "Delete") : null)))));
  api("/api/users").then((r) => r.ok && draw(r.data.users));
  const nu = { username: h("input", { autocomplete: "off" }), password: h("input", { type: "password", autocomplete: "new-password" }),
    role: h("select", {}, S.session.roles.map((r) => h("option", { value: r, selected: r === "operator" }, r))) };
  return h("div", {}, h("h1", {}, "Users"),
    h("p", { class: "sub" }, "Who can sign in, and what they can do. Viewer: status only. Operator: also fires manual cues. Editor: also changes settings, uploads audio and restarts the engine. Admin: also manages users."),
    h("div", { class: "panel" }, h("table", {}, h("thead", {}, h("tr", {}, ["User", "Role", "Last sign-in", ""].map((x) => h("th", {}, x)))), tbody)),
    h("div", { class: "panel" }, h("h2", { style: "margin-top:0" }, "Add a user"),
      h("div", { class: "row" }, field("Username", nu.username), field("Password (8+)", nu.password), field("Role", nu.role),
        h("button", { class: "primary", onclick: async () => {
          if (await act({ action: "add", username: nu.username.value.trim(), password: nu.password.value, role: nu.role.value }, `Added ${nu.username.value.trim()}.`)) { nu.username.value = ""; nu.password.value = ""; }
        } }, "Add"))));
};

// ---- YAML
VIEWS.yaml = () => {
  const ta = h("textarea", { rows: 36, value: S.doc.yaml, spellcheck: false });
  const out = h("div", { class: "issues" });
  return h("div", {}, h("h1", {}, "YAML"),
    h("p", { class: "sub" }, `The config file itself (${S.doc.path}). Everything the other tabs edit lives here; comments are kept when you save from the other tabs. Backups of every save are kept in .backups/ next to it.`),
    S.dirty ? h("div", { class: "note" }, "You have unsaved changes in the other tabs. Save or discard them before editing the YAML directly.") : null,
    h("div", { class: "panel" }, ta,
      h("div", { class: "row", style: "margin-top:10px" },
        h("button", { onclick: async () => { const r = await api("/api/config/validate", { method: "POST", body: { yaml: ta.value } }); out.replaceChildren(); showIssuesInto(out, r.data); } }, "Check"),
        h("button", { class: "primary", disabled: S.dirty, onclick: async () => { if (await save({ yaml: ta.value })) render(); } }, "Save YAML"),
        out)));
};
function showIssuesInto(el, res) {
  const items = [...(res?.errors || []).map((e) => h("li", { class: "e" }, e)), ...(res?.warnings || []).map((w) => h("li", { class: "w" }, w))];
  if (res?.ok && res.restart_needed?.length) items.push(h("li", { class: "w" }, `Needs restart: ${res.restart_needed.join(", ")}`));
  if (res?.ok && !items.length) items.push(h("li", {}, "Looks good."));
  el.replaceChildren(h("ul", {}, items));
}

// ---- Networks
function drawNetPick() {
  const p = $("#netpick");
  const show = multi() && NET_TABS.includes(S.tab);
  p.classList.toggle("hidden", !show);
  if (!show) return;
  const cur = NC().id;
  p.replaceChildren(...S.cfg.networks.map((n) => h("option", { value: n.id, selected: n.id === cur }, netLabel(n))));
}
$("#netpick").onchange = (e) => { S.net = e.target.value; localStorage.setItem("mc.net", S.net); S.clock = null; render(); };

function netSlug(name, taken) {
  let base = String(name).toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40) || "network";
  let id = base, i = 2;
  while (taken.includes(id)) id = `${base}-${i++}`;
  return id;
}
function feedSummary(n) {
  const s = n.source || {};
  if ((s.type || "icecast") === "livewire") return `Livewire${s.channel ? " ch " + s.channel : ""}${s.multicast ? " " + s.multicast : ""}`;
  const u = [].concat(s.urls || s.url || []);
  return u.length ? `Icecast ${mountPath(u[0])}${u.length > 1 ? ` +${u.length - 1} backup` : ""}` : h("span", { class: "warn" }, "no feed set");
}
VIEWS.networks = () => {
  const root = h("div", {}, h("h1", {}, "Networks"),
    h("p", { class: "sub" }, "Each network has its own feed, cue inputs, clocks, schedule, market defaults and markets. "
      + "The web UI, users, HLS, the media folder and the cache are shared. Market ids must be unique across networks, because they name the streams. "
      + "Adding or removing a network takes effect after a restart; everything else applies as usual."));
  if (!multi()) {
    root.append(h("div", { class: "panel" },
      h("p", {}, "This installation runs one network: ", h("strong", {}, feedSummary(S.cfg)), `, ${(S.cfg.markets || []).length} markets.`),
      h("button", { class: "primary", onclick: addNetwork }, "Add a second network")));
    return root;
  }
  const rows = S.cfg.networks.map((n) => h("tr", {},
    h("td", {}, inp(n, ["name"], { ph: n.id })),
    h("td", { class: "mono" }, n.id),
    h("td", { class: "small" }, feedSummary(n)),
    h("td", { class: "small" }, (n.markets || []).map((m) => (typeof m === "string" ? m : m.id)).join(", ") || h("span", { class: "muted" }, "none yet")),
    h("td", {}, h("div", { class: "row" },
      h("button", { class: "small", onclick: () => { S.net = n.id; localStorage.setItem("mc.net", n.id); location.hash = "#inputs"; } }, "Edit"),
      h("button", { class: "small danger", onclick: () => removeNetwork(n) }, "Remove")))));
  root.append(h("div", { class: "panel" },
    h("table", {}, h("thead", {}, h("tr", {}, ["Name", "ID", "Feed", "Markets", ""].map((x) => h("th", {}, x)))), h("tbody", {}, rows)),
    h("div", { class: "row", style: "margin-top:12px" }, h("button", { class: "primary", onclick: addNetwork }, "Add network")),
    h("p", { class: "help" }, "Pick the network to edit from the menu at the top of the Clocks, Schedule, Markets, Audio, Market defaults, Input & cues and Output tabs.")));
  return root;
};
async function addNetwork() {
  const first = !multi();
  const curName = first ? "" : netLabel(NC());
  const nowName = h("input", { value: S.cfg.name || "Network 1", style: "width:100%" });
  const newName = h("input", { value: "", placeholder: "e.g. Talk network", style: "width:100%" });
  const copy = h("input", { type: "checkbox", checked: true });
  const ok = await modal(first ? "Add a second network" : "Add network", h("div", {},
    first ? h("label", { class: "f wide" }, "Name for the network you have now", nowName,
      h("span", { class: "help" }, "Its feed, cues, clocks and markets stay exactly as they are.")) : null,
    h("label", { class: "f wide" }, "New network's name", newName),
    h("label", { class: "chk" }, copy, `Start from a copy of ${first ? "the current network" : curName}'s clocks, schedule, market defaults and cue rules`),
    h("p", { class: "help" }, "Then set its feed on Input & cues and add its markets on Markets. It starts after you save and restart.")),
    [{ label: "Cancel", value: 0, cls: "ghost" }, { label: "Add", value: 1, cls: "primary" }]);
  if (!ok) return;
  const name = newName.value.trim();
  if (!name) return toast("Give the new network a name.");
  if (first) {                       // move everything network-specific into networks[0]
    const c = S.cfg;
    const net = { id: netSlug(nowName.value.trim() || "main", []), name: nowName.value.trim() || "Network 1" };
    for (const k of Object.keys(c)) {
      if (SHARED_KEYS.includes(k)) continue;
      if (k !== "name") net[k] = c[k];
      delete c[k];
    }
    c.networks = [net];
    S.net = net.id;
  }
  const src = NC();
  const n = { id: netSlug(name, S.cfg.networks.map((x) => x.id)), name, source: { type: "icecast", urls: [] }, markets: [] };
  if (copy.checked) for (const k of ["clocks", "schedule", "market_defaults", "triggers"]) if (src[k] !== undefined) n[k] = clone(src[k]);
  S.cfg.networks.push(n);
  S.net = n.id; localStorage.setItem("mc.net", n.id);
  markDirty();
  toast(`Added ${name}. Set its feed here, add markets on Markets, then save.`, 6000);
  location.hash = "#inputs"; render();
}
async function removeNetwork(n) {
  if (S.cfg.networks.length < 2) return toast("This is the only network: there must be at least one.");
  const ms = (n.markets || []).length;
  if (!(await ask(`Remove ${netLabel(n)}?`, `Its feed, clocks and ${ms} market${ms === 1 ? "" : "s"} are removed from the config when you save, and their streams stop after the restart. Audio files are kept.`, "Remove", true))) return;
  S.cfg.networks = S.cfg.networks.filter((x) => x !== n);
  if (S.net === n.id) S.net = S.cfg.networks[0].id;
  markDirty(); render();
}

// ------------------------------------------------------------------ shell
function render() {
  const tab = (location.hash || "#status").slice(1);
  const link = document.querySelector(`#tabs a[href="#${tab}"]`);
  S.tab = VIEWS[tab] && link && can(link.dataset.role || "viewer") ? tab : "status";
  for (const a of document.querySelectorAll("#tabs a")) a.classList.toggle("on", a.getAttribute("href") === "#" + S.tab);
  if (!S.session?.user) return;
  if (!["status", "users"].includes(S.tab) && !S.doc) {
    $("#view").replaceChildren(h("div", { class: "panel" }, S.session?.config_editable === false
      ? "The config file is read-only. Mount the config folder read-write to edit settings here."
      : "Could not load the configuration."));
    return;
  }
  drawNetPick();
  const y = window.scrollY;
  $("#view").replaceChildren(VIEWS[S.tab]());
  if (S.autoDiag && S.tab === "inputs") {        // from Status' Diagnose button
    S.autoDiag = false;
    setTimeout(() => { $("#diagbtn")?.scrollIntoView({ block: "center" }); runDiagnose(NC().source || {}); }, 0);
  }
  window.scrollTo(0, y);
}
window.addEventListener("hashchange", () => { window.scrollTo(0, 0); render(); });
window.addEventListener("beforeunload", (e) => { if (S.dirty) { e.preventDefault(); e.returnValue = ""; } });
$("#discard").onclick = () => { S.cfg = clone(S.doc.config); markDirty(); render(); };
$("#validate").onclick = validate;
$("#save").onclick = () => save();

$("#me").onclick = meMenu;

// ---- Theme: Auto (follow the computer) → Light → Dark, remembered in this browser
const THEMES = [["auto", "◐", "Theme: Auto (follows this computer). Click for Light."],
  ["light", "☀", "Theme: Light. Click for Dark."], ["dark", "☾", "Theme: Dark. Click for Auto."]];
function currentTheme() { const t = localStorage.getItem("mc.theme"); return t === "light" || t === "dark" ? t : "auto"; }
function drawTheme() {
  const [, icon, tip] = THEMES.find((x) => x[0] === currentTheme());
  const b = $("#theme"); b.textContent = icon; b.title = tip; b.setAttribute("aria-label", tip);
}
$("#theme").onclick = () => {
  const next = THEMES[(THEMES.findIndex((x) => x[0] === currentTheme()) + 1) % THEMES.length][0];
  if (next === "auto") { localStorage.removeItem("mc.theme"); document.documentElement.removeAttribute("data-theme"); }
  else { localStorage.setItem("mc.theme", next); document.documentElement.setAttribute("data-theme", next); }
  drawTheme(); toast(`Theme: ${next === "auto" ? "Auto (follows this computer)" : next[0].toUpperCase() + next.slice(1)}`, 1500);
};
drawTheme();

(async function init() {
  try { S.session = await (await fetch("/api/session", { cache: "no-store" })).json(); } catch { S.session = {}; }
  updateHealth();
  if (S.session.setup_required) { await setupScreen(); await afterSignIn(); }
  else if (!S.session.user) await signIn();        // calls afterSignIn itself
  else await afterSignIn();
  S.timer = setInterval(refreshStatus, 2000);
})();
