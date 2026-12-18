/* onair web UI — no build step, no dependencies. */
"use strict";

const S = {
  session: null, status: null, statusAt: 0, tab: "onair",
  listSig: "", drag: null,
  logDay: null, lib: { q: "", category: "", offset: 0, sel: new Set() },
  sch: null, clock: null, paint: null, settings: null,
  rep: { from: null, to: null, q: "" },
};
const $ = (s, r = document) => r.querySelector(s);
function h(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (k === "class") e.className = v;
    else if (k === "style") e.style.cssText = v;
    else if (k === "dataset") Object.assign(e.dataset, v);
    else if (k in e && k !== "list") e[k] = v;
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const k of kids.flat(9)) if (k != null && k !== false) e.append(k instanceof Node ? k : document.createTextNode(k));
  return e;
}
const pad = (n) => String(n).padStart(2, "0");
function fmtLen(sec) { if (sec == null || sec === "" || isNaN(sec)) return ""; sec = Math.max(0, Math.round(+sec)); return `${Math.floor(sec / 60)}:${pad(sec % 60)}`; }
function fmtSecs1(sec) { return sec == null ? "" : (+sec).toFixed(1); }
function tz() { return S.status?.timezone || undefined; }
function fmtClock(epoch, secs = true) {
  if (!epoch) return "";
  return new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", second: secs ? "2-digit" : undefined, hour12: false, timeZone: tz() }).format(new Date(epoch * 1000));
}
function fmtSched(sec) { if (sec == null) return ""; sec = Math.round(sec); return `${pad(Math.floor(sec / 3600))}:${pad(Math.floor(sec / 60) % 60)}:${pad(sec % 60)}`; }
function parseHMS(v) {
  const p = String(v || "").trim().split(":").map(Number);
  if (!v || p.some(isNaN) || p.length < 2 || p.length > 3) return null;
  return p[0] * 3600 + p[1] * 60 + (p[2] || 0);
}
function fmtDay(day) {
  const d = new Date(day + "T12:00:00Z");
  return new Intl.DateTimeFormat(undefined, { weekday: "short", month: "short", day: "numeric", timeZone: "UTC" }).format(d);
}
function addDays(day, n) { const d = new Date(day + "T12:00:00Z"); d.setUTCDate(d.getUTCDate() + n); return d.toISOString().slice(0, 10); }
function toast(msg, ms = 3500) {
  const t = $("#toast"); t.textContent = msg; t.classList.remove("hidden");
  clearTimeout(t._t); t._t = setTimeout(() => t.classList.add("hidden"), ms);
}
function modal(title, body, buttons, wide = false) {
  return new Promise((resolve) => {
    const box = $("#modalbox"); box.classList.toggle("wide", wide);
    const m = $("#modal");
    const close = (v) => { m.classList.add("hidden"); m.onclick = null; document.removeEventListener("keydown", esc); resolve(v); };
    const esc = (e) => { if (e.key === "Escape") close(0); };
    document.addEventListener("keydown", esc);
    box.replaceChildren(h("h3", {}, title), typeof body === "string" ? h("div", {}, body) : body,
      h("div", { class: "btns" }, buttons.map((b) => h("button", { class: b.cls || "", onclick: async () => {
        if (b.check && !(await b.check())) return; close(b.value);
      } }, b.label))));
    m.classList.remove("hidden");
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
function field(label, control, help) { return h("label", { class: "f" }, label, control, help ? h("span", { class: "help" }, help) : null); }
const RANK = { viewer: 0, operator: 1, editor: 2, admin: 3 };
const can = (role) => !!S.session?.user && RANK[S.session.user.role] >= RANK[role];
const XRW = { "X-Requested-With": "onair" };

async function api(path, opts = {}) {
  const headers = { "Content-Type": "application/json", ...XRW, ...(opts.headers || {}) };
  const raw = opts.raw !== undefined;
  let r;
  try {
    r = await fetch(path, { method: opts.method || (opts.body || raw ? "POST" : "GET"), headers,
      body: raw ? opts.raw : opts.body ? JSON.stringify(opts.body) : undefined });
  } catch {
    return { ok: false, status: 0, data: { error: "can't reach onair" } };
  }
  if (r.status === 401 && !opts.noLogin) { await signIn(); return api(path, opts); }
  let data = null; try { data = await r.json(); } catch { /* not json */ }
  return { ok: r.ok, status: r.status, data };
}
async function post(path, body, okMsg) {
  const r = await api(path, { body });
  if (!r.ok) { toast(r.data?.error || `failed (${r.status})`, 6000); return null; }
  if (okMsg) toast(okMsg);
  return r.data || {};
}

// ------------------------------------------------------------------ accounts
function gate(form) { const g = $("#gate"); g.replaceChildren(form); g.classList.remove("hidden"); form.querySelector("input")?.focus(); }
function signIn() {
  if (S.signing) return S.signing;
  S.session = { ...(S.session || {}), user: null };
  S.signing = new Promise((resolve) => {
    const user = h("input", { autocomplete: "username", placeholder: "Username", required: true });
    const pass = h("input", { type: "password", autocomplete: "current-password", placeholder: "Password", required: true });
    const err = h("p", { class: "err" });
    const btn = h("button", { class: "primary", type: "submit" }, "Sign in");
    gate(h("form", { onsubmit: async (e) => {
      e.preventDefault(); btn.disabled = true; err.textContent = "";
      const r = await api("/api/login", { body: { username: user.value.trim(), password: pass.value }, noLogin: true });
      btn.disabled = false;
      if (!r.ok) { err.textContent = r.data?.error || `sign-in failed (${r.status})`; pass.select(); return; }
      pass.value = ""; $("#gate").classList.add("hidden"); S.signing = null;
      S.session.user = r.data.user; afterSignIn(); resolve();
    } }, h("h1", {}, S.session.station || "onair"), h("p", { class: "sub", style: "margin:0" }, "Sign in to continue."), user, pass, err, btn));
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
      const r = await api("/api/setup", { noLogin: true, body: { code: code.value.trim(), username: user.value.trim(), password: pass.value } });
      if (!r.ok) { err.textContent = r.data?.error || `failed (${r.status})`; return; }
      $("#gate").classList.add("hidden"); S.session.user = r.data.user; S.session.setup_required = false; resolve();
    } }, h("h1", {}, "Welcome to onair"),
      h("p", { class: "sub", style: "margin:0" }, "Create the first admin account. The setup code is printed in the container's log (Portainer → Containers → onair → Logs)."),
      code, user, pass, pass2, err, h("button", { class: "primary", type: "submit" }, "Create admin account")));
  });
}
function applyRole() {
  for (const a of document.querySelectorAll("#tabs a")) a.classList.toggle("hidden", !can(a.dataset.role || "viewer"));
  const me = $("#me"); const u = S.session?.user;
  me.classList.toggle("hidden", !u);
  if (u) me.textContent = `${u.username} · ${u.role}`;
}
async function afterSignIn() { applyRole(); await refreshStatus(); render(); }
async function meMenu() {
  const u = S.session.user;
  const v = await modal(u.username, h("p", { class: "sub" }, `Signed in as ${u.role}.`),
    [{ label: "Close", value: 0, cls: "ghost" }, { label: "Change password", value: "pw" }, { label: "Sign out everywhere", value: "all" }, { label: "Sign out", value: "out", cls: "primary" }]);
  if (v === "pw") {
    const cur = h("input", { type: "password", autocomplete: "current-password" });
    const nw = h("input", { type: "password", autocomplete: "new-password" });
    const nw2 = h("input", { type: "password", autocomplete: "new-password" });
    const ok = await modal("Change password", h("div", {}, field("Current password", cur), field("New password (8+ characters)", nw), field("New password again", nw2)),
      [{ label: "Cancel", value: 0, cls: "ghost" }, { label: "Change", value: 1, cls: "primary" }]);
    if (!ok) return;
    if (nw.value !== nw2.value) return toast("New passwords don't match.");
    const r = await api("/api/password", { body: { current: cur.value, new: nw.value } });
    toast(r.ok ? "Password changed." : `Not changed: ${r.data?.error || r.status}`, 5000);
  }
  if (v === "out" || v === "all") {
    await api("/api/logout", { body: { everywhere: v === "all" }, noLogin: true });
    signIn();
  }
}

// ------------------------------------------------------------------ status polling
async function refreshStatus() {
  if (!S.session?.user) return;
  const r = await api("/api/status", { noLogin: true });
  if (r.status === 401) return signIn();
  if (!r.ok) { setHealth(false, "Can't reach onair"); return; }
  S.status = r.data; S.statusAt = performance.now() / 1000;
  $("#brand").replaceChildren("onair", S.status.station && S.status.station !== "On Air" ? h("small", {}, S.status.station) : null);
  const st = S.status;
  const out = st.output || {};
  const sm = st.stream || {};
  const problems = [out.error, st.idle === "log" ? "nothing to play" : null, sm.on && !sm.connected && sm.error ? `Stream: ${sm.error}` : null].filter(Boolean);
  setHealth(st.running && !problems.length, !st.running ? (st.stopped_reason || "Stopped") : problems[0] ||
    (st.waiting ? "Waiting for Play" : st.hole && !st.on_air ? `News break · music at ${fmtClock(st.hole.resumes)}` : out.livewire ? `On air · Livewire ${out.channel ? "ch " + out.channel : out.destination}` : "On air (Livewire off)"));
  if (S.tab === "onair") updateOnAir();
}
function setHealth(ok, text) {
  $("#health .dot").className = "dot " + (ok ? "ok" : "bad");
  $("#health .txt").textContent = text; $("#health").title = text;
}

// ------------------------------------------------------------------ routing
const VIEWS = {};
function render() {
  S.tab = (location.hash || "#onair").slice(1).split("?")[0];
  if (!VIEWS[S.tab] || !can(document.querySelector(`#tabs a[href="#${S.tab}"]`)?.dataset.role || "viewer")) S.tab = "onair";
  for (const a of document.querySelectorAll("#tabs a")) a.classList.toggle("on", a.getAttribute("href") === "#" + S.tab);
  S.listSig = "";
  $("#view").replaceChildren(VIEWS[S.tab]());
  if (S.tab === "onair") updateOnAir();
}
window.addEventListener("hashchange", () => { window.scrollTo(0, 0); render(); });

// ================================================================== ON AIR
VIEWS.onair = () => {
  const op = can("operator");
  const search = h("input", { placeholder: "Search title, artist, album or ID", style: "width:100%", oninput: debounce(() => findSongs(search.value), 250) });
  const catSel = h("select", {}, h("option", { value: "" }, "Pick from a category…"));
  api("/api/categories").then((r) => r.ok && catSel.append(...r.data.categories.filter((c) => c.songs).map((c) => h("option", { value: c.name }, `${c.name} (${c.songs})`))));
  return h("div", { class: "onair" },
    h("div", {},
      h("div", { class: "np", id: "np" }),
      h("div", { class: "panel" },
        h("div", { class: "row", style: "justify-content:space-between;align-items:baseline" },
          h("h2", {}, "Coming up"),
          h("span", { class: "muted small", id: "upsum" })),
        h("table", { class: "log" }, LOG_HEAD("Starts"), h("tbody", { id: "up" })))),
    h("div", { class: "side" },
      op ? h("div", { class: "panel" }, h("h2", {}, "Add to the log"),
        search, h("div", { class: "results", id: "found" }, h("div", { class: "muted small" }, "Type to search the library. Drag a song into the log, or use Next.")),
        h("div", { class: "row", style: "margin-top:10px" }, catSel,
          h("button", { class: "small", onclick: async () => {
            if (!catSel.value) return toast("Pick a category first.");
            if (await post("/api/log/insert", { after_id: "now", item: { type: "category", category: catSel.value } })) { toast(`Added a ${catSel.value} song next.`); refreshStatus(); }
          } }, "Add next")),
        h("div", { class: "row", style: "margin-top:8px" },
          h("button", { class: "small", onclick: async () => {
            const t = await askText("Add a note", "Shown in the log for the operator; nothing plays.");
            if (t && await post("/api/log/insert", { after_id: "now", item: { type: "note", title: t } })) refreshStatus();
          } }, "+ Note next"),
          h("button", { class: "small", onclick: async () => {
            if (await post("/api/log/insert", { after_id: "now", item: { type: "stop", title: "Stop" } })) { toast("Automation will stop after the current song."); refreshStatus(); }
          } }, "+ Stop next"))) : null,
      h("div", { class: "panel" }, h("h2", {}, "Just played"), h("div", { id: "recent", class: "events" })),
      h("div", { class: "panel" }, h("h2", {}, "Events"), h("div", { id: "events", class: "events" }))));
};

async function findSongs(q) {
  const box = $("#found"); if (!box) return;
  if (!q.trim()) { box.replaceChildren(h("div", { class: "muted small" }, "Type to search the library.")); return; }
  const r = await api(`/api/library?limit=40&q=${encodeURIComponent(q)}`);
  if (!r.ok) return;
  box.replaceChildren(...(r.data.songs.length ? r.data.songs.map((s) => h("div", { class: "res", draggable: !!s.enabled,
    ondragstart: (e) => { e.dataTransfer.setData("text/onair-song", String(s.id)); e.dataTransfer.effectAllowed = "copy"; } },
    h("div", { class: "n", title: s.path }, h("strong", {}, s.title || "?"), " — ", s.artist || "", h("span", { class: "muted small" }, ` ${fmtLen(s.duration)} · ${s.category || ""}`)),
    s.enabled ? h("button", { class: "small", title: "Play after the current song", onclick: async () => {
      if (await post("/api/log/insert", { after_id: "now", item: { type: "song", song_id: s.id } })) { toast(`${s.title} plays next.`); refreshStatus(); }
    } }, "Next") : h("span", { class: "muted small" }, "off"))) : [h("div", { class: "muted small" }, "No matches.")]));
}
function debounce(fn, ms) { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; }

function updateOnAir() {
  const st = S.status; if (!st || !$("#np")) return;
  drawNowPlaying();
  const sig = JSON.stringify([st.log_version, st.pointer, st.running, st.upcoming.map((i) => i.id)]);
  if (sig !== S.listSig && !S.drag) { S.listSig = sig; drawUpcoming(); }
  else for (const it of st.upcoming) { const c = document.querySelector(`#up tr[data-id="${it.id}"] td.eta`); if (c) c.replaceChildren(...etaCell(it)); }
  $("#upsum").textContent = st.day ? `${st.today} log: ${st.day.source === "gselector" ? "GSelector" : st.day.source === "auto" ? "scheduled from categories" : st.day.source}` : "";
  $("#recent").replaceChildren(...st.recent.map((p) => h("div", {}, h("span", { class: "muted" }, fmtClock(p.started, false) + " "), `${p.title} — ${p.artist || ""}`,
    p.ended_by && !["complete", "segue"].includes(p.ended_by) ? h("span", { class: "muted small" }, ` (${p.ended_by})`) : null)));
  $("#events").replaceChildren(...(st.events.length ? st.events.map((e) => h("div", { class: e.level === "warn" ? "w" : "" }, h("span", { class: "muted" }, fmtClock(e.t) + " "), e.text)) : [h("div", { class: "muted" }, "Nothing yet.")]));
}

function drawNowPlaying() {
  const st = S.status, np = $("#np"), m = st.on_air, op = can("operator");
  const state = !st.running ? h("span", { class: "state stop" }, "STOPPED") : st.waiting ? h("span", { class: "state wait" }, "WAITING FOR PLAY")
    : st.hole && !m ? h("span", { class: "state news" }, "NEWS BREAK") : h("span", { class: "state run" }, "ON AIR");
  const out = st.output || {};
  const outTxt = out.livewire ? (out.error ? h("span", { class: "bad" }, out.error) : `Livewire ${out.channel ? "ch " + out.channel : ""} ${out.destination} · ${out.packet_ms} ms · L${out.bits}`
    + (out.follow ? ` · clock ${out.follow.locked ? `locked ${out.follow.ppm > 0 ? "+" : ""}${out.follow.ppm} ppm` : "not locked"}` : "")) : "Livewire off";
  const sm = st.stream || {};
  const streamTxt = !sm.on ? null : sm.connected
    ? h("span", { title: `${sm.url} · ${sm.format?.toUpperCase()} ${sm.bitrate} kbps${sm.title ? " · " + sm.title : ""}` }, `Stream live${sm.listeners != null ? ` · ${sm.listeners} listening` : ""}`)
    : h("span", { class: "bad", title: sm.url }, sm.error ? `Stream: ${sm.error}` : "Stream connecting…");
  const pm = st.processing, db = (v) => `${v > 0 ? "+" : ""}${(+v).toFixed(1)} dB`;
  const procTxt = pm ? h("span", { title: `AGC ${db(pm.agc_db)} · compressor ${db(pm.comp_db)} · limiter ${db(pm.limit_db)} · output ${(+pm.out_db).toFixed(1)} dBFS` },
    `Processing ${db(pm.agc_db + pm.comp_db + pm.limit_db)}`) : null;
  const kids = [h("div", { class: "head" }, state, h("span", {}, st.mode === "manual" ? "Manual" : "Auto"),
    h("span", { class: "right" }, outTxt, streamTxt ? " · " : null, streamTxt, procTxt ? " · " : null, procTxt))];
  if (m) {
    kids.push(h("div", { class: "body" },
        h("div", {}, h("div", { class: "t" }, m.title || "?"), h("div", { class: "a" }, m.artist || ""),
          h("div", { class: "meta" }, [m.category, m.album, m.year, m.rate && m.rate !== 1 ? `time-scaled ${ratePct(m.rate)}` : null].filter(Boolean).join(" · "))),
        h("div", { class: "clocks" },
          h("div", { class: "intro" }, h("div", { class: "k" }, "Intro"), h("div", { class: "v", id: "npintro" })),
          h("div", {}, h("div", { class: "k" }, "Segue in"), h("div", { class: "v", id: "npseg" })),
          h("div", {}, h("div", { class: "k" }, "Ends in"), h("div", { class: "v", id: "npend" })))),
      h("div", { class: "bar", id: "npbar" }, h("div", { class: "fill" }),
        m.intro_at ? h("div", { class: "mk intro", style: `left:${pct(m.intro_at, m.length)}%`, title: "Intro ends" }) : null,
        h("div", { class: "mk segue", style: `left:${pct(m.segue_at, m.length)}%`, title: "Segue point" })),
      h("div", { class: "times" }, h("span", { id: "npel" }), h("span", { id: "nprem" })));
  } else if (st.running && st.hole) {
    const nx = (st.upcoming || []).find((i) => i.type === "song" && i.song_id);
    kids.push(h("div", { class: "body" },
        h("div", {}, h("div", { class: "t" }, "News break"),
          h("div", { class: "a" }, `Music resumes at ${fmtClock(st.hole.resumes)}`),
          h("div", { class: "meta" }, nx ? `First up: ${nx.artist ? nx.artist + " – " : ""}${nx.title}` : "Silent until the start mark")),
        h("div", { class: "clocks" }, h("div", {}, h("div", { class: "k" }, "Music in"), h("div", { class: "v countdown", id: "npcount" })))),
      h("div", { class: "bar hole", id: "npbar" }, h("div", { class: "fill" })),
      h("div", { class: "times" }, h("span", { id: "npel" }), h("span", { id: "nprem" })));
  } else {
    kids.push(h("div", { class: "body" }, h("div", {}, h("div", { class: "t muted" }, st.running ? (st.idle === "log" ? "Nothing to play" : "Starting…") : "Silence"),
      h("div", { class: "a" }, !st.running ? (st.stopped_reason || "") : st.idle === "log" ? "The log is empty: load a GSelector log, schedule the day from categories, or add songs." : ""))));
  }
  if (op) kids.push(h("div", { class: "controls" },
    h("button", { class: "primary", title: "Start the next item now; what's playing fades", onclick: () => control("next") }, "Next"),
    h("button", { onclick: () => control("play"), disabled: st.running && !st.waiting && !!m }, "Play"),
    h("button", { class: st.stop_after ? "on" : "", title: "Let this song finish, then stop", onclick: () => control("stop_after", { on: !st.stop_after }) }, st.stop_after ? "Stopping after this…" : "Stop after this"),
    h("button", { class: "danger", onclick: async () => { if (await ask("Stop playout?", "What's playing fades out and the station goes silent until someone presses Play.", "Stop", true)) control("stop"); } }, "Stop"),
    h("span", { class: "seg right", title: "Auto plays continuously. Manual: each song plays out, then waits for Play." },
      ...["auto", "manual"].map((md) => h("button", { class: st.mode === md ? "on" : "", onclick: () => control("mode", { mode: md }) }, md === "auto" ? "Auto" : "Manual")))));
  np.replaceChildren(...kids);
  tickNowPlaying();
}
function pct(a, b) { return b ? Math.max(0, Math.min(100, 100 * a / b)) : 0; }
function tickNowPlaying() {
  const st = S.status; const m = st?.on_air;
  if (!m && st?.hole && $("#npcount")) {                 // news hole: count down to the start mark
    const dt = performance.now() / 1000 - S.statusAt;
    const left = Math.max(0, st.hole.left - dt), len = st.hole.resumes - st.hole.began;
    $("#npcount").textContent = fmtLen(Math.ceil(left));
    $("#npbar .fill").style.width = pct(len - left, len) + "%";
    $("#npel").textContent = "Silent " + fmtLen(len - left);
    $("#nprem").textContent = "−" + fmtLen(Math.ceil(left)) + "  of " + fmtLen(len);
    return;
  }
  if (!m || !$("#npbar")) return;
  const dt = st.running ? performance.now() / 1000 - S.statusAt : 0;
  const el = Math.min(m.length, m.elapsed + dt);
  $("#npbar .fill").style.width = pct(el, m.length) + "%";
  $("#npel").textContent = fmtLen(el);
  $("#nprem").textContent = "−" + fmtLen(m.length - el) + "  of " + fmtLen(m.length);
  const intro = Math.max(0, m.intro_left - dt);
  $("#npintro").textContent = intro > 0 ? Math.ceil(intro) : "—";
  $("#npseg").textContent = fmtLen(Math.max(0, m.segue_in - dt));
  $("#npend").textContent = fmtLen(Math.max(0, m.remaining - dt));
}
setInterval(() => { if (S.tab === "onair") tickNowPlaying(); }, 250);

async function control(action, extra = {}) {
  const r = await post("/api/control", { action, ...extra });
  if (r) setTimeout(refreshStatus, 250);
}

function ratePct(r) { const p = (r - 1) * 100; return `${p > 0 ? "+" : "−"}${Math.abs(p).toFixed(1)}%`; }
function etaCell(it) {
  const off = it.offset != null && it.timing ? Math.round(it.offset) : null;
  const scaled = it.type === "song" && it.rate && Math.abs(it.rate - 1) >= 0.0005;
  return [fmtClock(it.eta), off ? h("span", { class: "small " + (off > 0 ? "late" : "early"), title: off > 0 ? "late for its time" : "early for its time" }, ` ${off > 0 ? "+" : "−"}${fmtLen(Math.abs(off))}`) : null,
    scaled ? h("span", { class: "small muted", title: it.rate > 1 ? "played this much faster (same pitch) so the hour ends on its mark" : "played this much slower (same pitch) so the hour ends on its mark" }, ` ${ratePct(it.rate)}`) : null].filter((x) => x != null);
}
const LOG_HEAD = (timeLabel) => h("thead", {}, h("tr", {}, [timeLabel, "Timing", "Title", "Artist", "Category", "Length", ""].map((x, i) => h("th", { class: i === 5 ? "num" : "" }, x))));
function timingCell(it) {
  return h("td", { class: "c-tm" + (it.timing === "hard" ? " hard" : ""), title: it.timing === "hard" ? "Hard: cuts in at this time" : it.timing === "soft" ? "Soft: starts at the first segue after this time" : "" },
    it.timing ? `${it.timing} ${fmtSched(it.sched).slice(0, 5)}` : "");
}
function itemCells(it) {
  if (it.type === "song") return [h("td", { class: "tt" }, it.title || it.ext_id || "?", !it.song_id ? h("span", { class: "miss" }, "not in library") : null), h("td", {}, it.artist || "")];
  const text = it.type === "stop" ? "Automation stops here" : it.type === "cue" ? `${it.title || "Cue"}${it.data?.action ? ` (${it.data.action})` : ""}` : it.title || "";
  return [h("td", { class: "tt", colspan: 2 }, h("span", { class: "kind" }, it.type.toUpperCase()), text)];
}
function drawUpcoming() {
  const tb = $("#up"); if (!tb) return;
  const st = S.status; const op = can("operator");
  const rows = [];
  let hour = null;
  st.upcoming.forEach((it, i) => {
    const hr = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", hour12: false, timeZone: tz() }).format(new Date(it.eta * 1000));
    if (hr !== hour) { hour = hr; rows.push(h("tr", { class: "hourrow" }, h("td", { colspan: 7 }, `${hr}:00` + (it.day !== st.today ? ` · ${fmtDay(it.day)}` : "")))); }
    rows.push(logRow(it, { op, list: st.upcoming, i, live: true }));
  });
  if (!rows.length) rows.push(h("tr", {}, h("td", { class: "muted" }, "Nothing waiting in the log.")));
  tb.replaceChildren(...rows);
}

function logRow(it, { op, list, i, live }) {
  const pending = it.state === "pending";
  const unmatched = it.type === "song" && !it.song_id;
  const tr = h("tr", { class: `it ${it.state} ${it.type}${unmatched ? " warnrow" : ""}`, dataset: { id: it.id }, draggable: op && pending });
  const prevId = () => { for (let k = i - 1; k >= 0; k--) if (list[k]) return list[k].id; return live ? "now" : null; };
  if (op && pending) {
    tr.addEventListener("dragstart", (e) => { S.drag = it.id; tr.classList.add("dragging"); e.dataTransfer.setData("text/onair-item", String(it.id)); e.dataTransfer.effectAllowed = "move"; });
    tr.addEventListener("dragend", () => { S.drag = null; tr.classList.remove("dragging"); });
  }
  if (op && (pending || live)) {
    tr.addEventListener("dragover", (e) => {
      if (!e.dataTransfer.types.some((t) => t.startsWith("text/onair-"))) return;
      e.preventDefault(); const before = e.offsetY < tr.offsetHeight / 2 && pending;
      tr.classList.toggle("dropb", before); tr.classList.toggle("dropa", !before);
    });
    tr.addEventListener("dragleave", () => tr.classList.remove("dropb", "dropa"));
    tr.addEventListener("drop", async (e) => {
      e.preventDefault(); const before = tr.classList.contains("dropb"); tr.classList.remove("dropb", "dropa");
      const after = before ? prevId() : it.id;
      const song = e.dataTransfer.getData("text/onair-song"), moved = e.dataTransfer.getData("text/onair-item");
      const day = after ? undefined : it.day;
      if (song) await post("/api/log/insert", { after_id: after, day, item: { type: "song", song_id: +song } });
      else if (moved && +moved !== it.id) await post("/api/log/move", { id: +moved, after_id: after, day });
      S.drag = null; reloadAfterEdit();
    });
  }
  const len = it.type === "song" ? fmtLen(it.play_s || it.length) : it.length ? fmtLen(it.length) : "";
  tr.append(
    h("td", { class: "c-time eta" }, ...(live ? etaCell(it) : [it.aired ? fmtClock(it.aired) : fmtSched(it.sched)])),
    timingCell(it), ...itemCells(it),
    h("td", { class: "c-cat" }, it.category || ""),
    h("td", { class: "c-len" }, len),
    h("td", { class: "act" }, op && pending ? h("span", { class: "acts" },
      it.type === "song" && it.song_id ? h("button", { title: "Play this now (what's playing fades)", onclick: async () => {
        if (await ask("Play now?", `${it.title} starts now; what's playing fades out.`, "Play now")) { await post("/api/log/play_now", { id: it.id }); reloadAfterEdit(); }
      } }, "Play now") : null,
      h("button", { title: "Move up", disabled: i === 0 && live, onclick: async () => {
        const after = i >= 2 ? list[i - 2].id : (live ? "now" : null);
        await post("/api/log/move", { id: it.id, after_id: after, day: after ? undefined : it.day }); reloadAfterEdit();
      } }, "Up"),
      h("button", { title: "Move down", disabled: i >= list.length - 1, onclick: async () => {
        if (list[i + 1]) { await post("/api/log/move", { id: it.id, after_id: list[i + 1].id }); reloadAfterEdit(); }
      } }, "Down"),
      h("button", { title: "Set a soft or hard time", onclick: () => editTiming(it) }, "Timing"),
      h("button", { class: "danger", title: "Remove from the log", onclick: async () => { await post("/api/log/delete", { id: it.id }); reloadAfterEdit(); } }, "Remove"),
    ) : null));
  return tr;
}
function reloadAfterEdit() { if (S.tab === "onair") refreshStatus(); else render(); }
async function editTiming(it) {
  const tsel = h("select", {}, [["", "None: plays in order"], ["soft", "Soft: honoured at the next segue once the time passes"], ["hard", "Hard: cuts in at the time, with a fade"]].map(([v, l]) => h("option", { value: v, selected: (it.timing || "") === v }, l)));
  const tin = h("input", { class: "time", value: fmtSched(it.sched), placeholder: "HH:MM:SS" });
  const ok = await modal(`Timing: ${it.title || it.type}`, h("div", { class: "row" }, field("Timing", tsel), field("Time (station time)", tin)), [{ label: "Cancel", value: 0, cls: "ghost" }, { label: "Save", value: 1, cls: "primary" }]);
  if (!ok) return;
  const sched = tin.value.trim() ? parseHMS(tin.value) : null;
  if (tin.value.trim() && sched == null) return toast("Time must be HH:MM or HH:MM:SS.");
  if (await post("/api/log/update", { id: it.id, changes: { timing: tsel.value, sched } })) reloadAfterEdit();
}

// ================================================================== LOG
VIEWS.log = () => {
  const wrap = h("div", {}, h("h1", {}, "Log"), h("p", { class: "sub" }, "Each day's playlist. GSelector logs load automatically from the drop folder; a day with no log is scheduled from your categories. Waiting items can be edited here or on On Air."));
  const strip = h("div", { class: "days" }), body = h("div", {});
  wrap.append(h("div", { class: "panel" }, strip), body);
  (async () => {
    const today = S.status?.today;
    S.logDay = S.logDay || today;
    const r = await api(`/api/days?start=${addDays(S.logDay || today, -3)}&n=10`);
    if (!r.ok) return;
    strip.replaceChildren(...r.data.days.map((d) => h("button", { class: `day${d.day === S.logDay ? " on" : ""}${d.day === r.data.today ? " today" : ""}`, onclick: () => { S.logDay = d.day; render(); } },
      h("div", { class: "d" }, fmtDay(d.day)),
      h("div", { class: "s" }, d.source ? `${d.source === "gselector" ? "GSelector" : d.source} · ${d.songs} songs` : "no log yet"))));
    drawDay(body, S.logDay);
  })();
  return wrap;
};
async function drawDay(body, day) {
  const r = await api(`/api/log?day=${day}`);
  if (!r.ok) return;
  const { items, info } = r.data;
  const ed = can("editor"), op = can("operator");
  const file = h("input", { type: "file", accept: ".txt,.csv,.log,.xml,.tsv,.lst,*/*", class: "hidden", onchange: () => importLog(day, file.files[0]) });
  const pend = items.filter((i) => i.state === "pending");
  const songs = items.filter((i) => i.type === "song");
  const unmatched = songs.filter((i) => !i.song_id && i.state === "pending").length;
  const tb = h("tbody");
  let hour = null;
  items.forEach((it) => {
    const hr = it.sched != null ? Math.floor(it.sched / 3600) : null;
    if (hr != null && hr !== hour) { hour = hr; tb.append(h("tr", { class: "hourrow" }, h("td", { colspan: 7 }, `${pad(hr)}:00`))); }
    tb.append(logRow(it, { op, list: pend, i: pend.indexOf(it), live: false }));
  });
  body.replaceChildren(
    h("div", { class: "panel" },
      h("div", { class: "row", style: "justify-content:space-between" },
        h("div", {}, h("h2", { style: "margin:0" }, fmtDay(day), " ", h("span", { class: "muted small" }, day)),
          h("div", { class: "small muted" }, info ? `${info.source === "gselector" ? "GSelector log" : info.source === "auto" ? "Scheduled from categories" : "Built by hand"}` +
            `${info.source_file ? " · " + info.source_file.split(/[\\/]/).pop() : ""} · loaded ${info.created ? new Date(info.created * 1000).toLocaleString() : ""}${info.created_by ? " by " + info.created_by : ""}` : "No log for this day yet."),
          r.data.import?.error ? h("div", { class: "note" }, `The drop-folder log ${r.data.import.file} couldn't be loaded: ${r.data.import.error}`) : null),
        ed ? h("div", { class: "row" }, file,
          h("button", { onclick: () => file.click() }, "Import GSelector log…"),
          h("button", { onclick: async () => {
            if (items.some((i) => i.state === "pending") && !(await ask(`Schedule ${fmtDay(day)} from categories?`, "This replaces the waiting items in this day's log with a new schedule from your clocks and categories.", "Schedule", true))) return;
            const x = await post("/api/log/generate", { day }); if (x) { toast(`Scheduled ${x.songs} songs.`); render(); }
          } }, "Schedule from categories"),
          h("button", { class: "danger", onclick: async () => {
            if (await ask(`Empty ${fmtDay(day)}?`, "Removes every waiting item from this day's log. What already aired stays in the reports.", "Empty", true)) { if (await post("/api/log/clear", { day })) render(); }
          } }, "Empty")) : null),
      h("div", { class: "row small muted", style: "margin-top:8px;gap:18px" },
        h("span", {}, `${songs.length} songs`), h("span", {}, `${items.filter((i) => i.state === "played").length} aired`), h("span", {}, `${pend.length} waiting`),
        unmatched ? h("span", { class: "bad" }, `${unmatched} not in the library (will be skipped)`) : null)),
    h("div", { class: "panel flush" }, h("table", { class: "log" }, LOG_HEAD("Time"), tb)));
}
async function importLog(day, f) {
  if (!f) return;
  const buf = await f.arrayBuffer();
  const url = (dry) => `/api/log/import?day=${day}&name=${encodeURIComponent(f.name)}${dry ? "&dry_run=1" : ""}`;
  const r = await api(url(true), { raw: buf, headers: { "Content-Type": "text/plain" } });
  if (!r.ok) return toast(r.data?.error || `couldn't read it (${r.status})`, 8000);
  const p = r.data;
  const body = h("div", {},
    h("div", { class: "kv" }, h("span", { class: "k" }, "File"), f.name, h("span", { class: "k" }, "Lines read"), String(p.entries),
      h("span", { class: "k" }, "Songs"), `${p.songs} (${p.matched} found in the library)`, h("span", { class: "k" }, "Breaks / cues"), String(p.breaks)),
    p.unmatched_count ? h("div", { class: "note" }, `${p.unmatched_count} songs aren't in the library and will be skipped. Check that the files are in the music folder and that their IDs (in the file name or a tag) match GSelector's.`) : null,
    p.unmatched_count ? h("details", {}, h("summary", {}, "Not in the library"), h("table", {}, h("tbody", {}, p.unmatched.slice(0, 50).map((u) => h("tr", {}, h("td", {}, u.time || ""), h("td", { class: "mono" }, u.id || ""), h("td", {}, u.title || ""), h("td", {}, u.artist || "")))))) : null,
    h("h3", { style: "margin-top:12px" }, "First items"),
    h("table", { class: "log" }, LOG_HEAD("Time"), h("tbody", {}, p.preview.slice(0, 15).map((it) => h("tr", { class: `${it.type}${it.type === "song" && !it.song_id ? " warnrow" : ""}` },
      h("td", { class: "c-time" }, fmtSched(it.sched)), timingCell(it), ...itemCells(it), h("td", { class: "c-cat" }, it.category || ""), h("td", { class: "c-len" }, fmtLen(it.length)), h("td", {}))))));
  const ok = await modal(`Load this log into ${fmtDay(day)}?`, body, [{ label: "Cancel", value: 0, cls: "ghost" }, { label: "Load log", value: 1, cls: "primary" }], true);
  if (!ok) return;
  const r2 = await api(url(false), { raw: buf, headers: { "Content-Type": "text/plain" } });
  if (!r2.ok) return toast(r2.data?.error || `failed (${r2.status})`, 8000);
  toast(`Loaded ${r2.data.songs} songs${r2.data.dropped ? `; ${r2.data.dropped} items earlier than now were left out` : ""}.`, 6000);
  render();
}

// ================================================================== LIBRARY
VIEWS.library = () => {
  const L = S.lib; const ed = can("editor");
  const q = h("input", { value: L.q, placeholder: "Search title, artist, album, ID or file", style: "min-width:320px", oninput: debounce(() => { L.q = q.value; L.offset = 0; load(); }, 250) });
  const cat = h("select", { onchange: () => { L.category = cat.value; L.offset = 0; load(); } }, h("option", { value: "" }, "All categories"));
  const stats = h("div", { class: "small muted" });
  const tb = h("tbody"), pager = h("div", { class: "row", style: "margin-top:8px" });
  const bulk = h("div", { class: "row" });
  let cats = [];
  api("/api/categories").then((r) => { if (!r.ok) return; cats = r.data.categories; cat.append(...cats.map((c) => h("option", { value: c.name, selected: c.name === L.category }, `${c.name} (${c.songs})`))); drawBulk(); });
  function drawBulk() {
    if (!ed) return;
    const sel = h("select", {}, h("option", { value: "" }, "Move selected to…"), cats.map((c) => h("option", { value: c.name }, c.name)), h("option", { value: "__new" }, "New category…"));
    bulk.replaceChildren(h("span", { class: "small muted" }, `${L.sel.size} selected`), sel,
      h("button", { class: "small", onclick: async () => {
        let c = sel.value; if (!L.sel.size) return toast("Tick some songs first."); if (!c) return;
        if (c === "__new") { c = await askText("New category", "Name"); if (!c) return; }
        if (await post("/api/library/bulk", { ids: [...L.sel], category: c }, `Moved ${L.sel.size} songs to ${c}.`)) { L.sel.clear(); render(); }
      } }, "Move"),
      h("button", { class: "small", onclick: async () => { if (L.sel.size && await post("/api/library/bulk", { ids: [...L.sel], enabled: false }, "Turned off: they won't be scheduled or played.")) { L.sel.clear(); load(); } } }, "Turn off"),
      h("button", { class: "small", onclick: async () => { if (L.sel.size && await post("/api/library/bulk", { ids: [...L.sel], enabled: true }, "Turned on.")) { L.sel.clear(); load(); } } }, "Turn on"));
  }
  async function load() {
    const r = await api(`/api/library?limit=100&offset=${L.offset}&q=${encodeURIComponent(L.q)}&category=${encodeURIComponent(L.category)}`);
    if (!r.ok) return;
    const s = r.data.stats;
    stats.replaceChildren(`${s.songs} songs · ${s.playable} playable · ${Math.round((s.seconds || 0) / 3600)} hours` +
      (s.missing ? ` · ${s.missing} missing from disk` : "") + (s.errors ? ` · ${s.errors} unreadable` : "") +
      (s.scanning ? ` · scanning ${s.done}/${s.found}…` : s.last_scan ? ` · last scan ${new Date(s.last_scan * 1000).toLocaleTimeString()}` : ""));
    tb.replaceChildren(...r.data.songs.map((x) => h("tr", { class: x.enabled ? "" : "muted", style: "cursor:pointer", onclick: (e) => { if (e.target.type !== "checkbox") songEditor(x.id); } },
      ed ? h("td", { style: "width:1%" }, h("input", { type: "checkbox", checked: L.sel.has(x.id), onchange: (e) => { e.target.checked ? L.sel.add(x.id) : L.sel.delete(x.id); drawBulk(); } })) : null,
      h("td", {}, x.title || "?", x.error ? h("span", { class: "bad small" }, " — unreadable: " + x.error.slice(0, 60)) : null, !x.enabled ? h("span", { class: "small muted" }, " (off)") : null),
      h("td", {}, x.artist || ""), h("td", { class: "muted" }, x.category || ""),
      h("td", { class: "mono" }, x.ext_id || ""), h("td", { class: "num" }, fmtLen(x.duration)),
      h("td", { class: "num small muted" }, x.intro ? fmtSecs1(x.intro) : ""), h("td", { class: "num small muted" }, x.segue != null ? fmtLen(x.segue) : ""))));
    pager.replaceChildren(h("span", { class: "small muted" }, `${r.data.total ? L.offset + 1 : 0}–${Math.min(L.offset + 100, r.data.total)} of ${r.data.total}`),
      h("button", { class: "small", disabled: L.offset === 0, onclick: () => { L.offset = Math.max(0, L.offset - 100); load(); } }, "‹ Prev"),
      h("button", { class: "small", disabled: L.offset + 100 >= r.data.total, onclick: () => { L.offset += 100; load(); } }, "Next ›"));
  }
  load();
  return h("div", {}, h("h1", {}, "Library"),
    h("p", { class: "sub" }, "Songs found in the music folder. The top-level folder a file is in becomes its category (you can move songs between categories here). Segue markers are found automatically; click a song to check or adjust them."),
    h("div", { class: "panel" }, h("div", { class: "row" }, q, cat,
      ed ? h("button", { class: "right", onclick: async () => { if (await post("/api/library/rescan", {}, "Rescanning the music folder…")) setTimeout(load, 1500); } }, "Rescan folder") : null,
      ed ? h("button", { class: "primary", onclick: uploadDialog }, "Upload…") : null),
      h("div", { style: "margin-top:8px" }, stats), ed ? h("div", { style: "margin-top:8px" }, bulk) : null),
    h("div", { class: "panel flush" }, h("table", {}, h("thead", {}, h("tr", {}, [ed ? "" : null, "Title", "Artist", "Category", "ID", "Length", "Intro", "Segue"].filter((x) => x !== null).map((x) => h("th", { class: ["Length", "Intro", "Segue"].includes(x) ? "num" : "" }, x)))), tb), h("div", { style: "padding:8px 14px" }, pager)));
};

// ------------------------------------------------------------------ upload
function fmtBytes(n) { return n >= 1e9 ? (n / 1e9).toFixed(1) + " GB" : n >= 1e6 ? (n / 1e6).toFixed(1) + " MB" : Math.max(1, Math.round(n / 1e3)) + " KB"; }
async function uploadDialog() {
  const [ir, cr] = await Promise.all([api("/api/library/upload_info"), api("/api/categories")]);
  const info = ir.data || {}; const cats = cr.ok ? cr.data.categories : [];
  const exts = new Set(info.extensions || []);
  const isAudio = (n) => exts.has(n.slice(n.lastIndexOf(".")).toLowerCase());
  const files = []; let skipped = 0, running = false, closed = false;
  // where each file goes: a dropped folder's name, or (if it only holds folders) its subfolders' names
  const catSel = h("select", { onchange: () => { newCat.classList.toggle("hidden", catSel.value !== "__new"); refresh(); } },
    cats.map((c) => h("option", { value: c.name, selected: c.name === S.lib.category }, c.name)), h("option", { value: "__new" }, "New category…"));
  const newCat = h("input", { class: "hidden", placeholder: "Category name", oninput: () => refresh() });
  if (!cats.length) { catSel.value = "__new"; newCat.classList.remove("hidden"); }
  const useFolders = h("input", { type: "checkbox", checked: true, onchange: () => refresh() });
  const replace = h("input", { type: "checkbox", onchange: () => refresh() });
  const chosen = () => (catSel.value === "__new" ? newCat.value.trim() : catSel.value);
  const catFor = (f) => (useFolders.checked && f.folderCat) || chosen();
  const list = h("div", { class: "uplist" });
  const summary = h("div", { class: "small muted" });
  const go = h("button", { class: "primary", disabled: true, onclick: () => start() }, "Upload");
  function folderCats() {
    const tops = {};
    for (const f of files) if (f.parts.length) (tops[f.parts[0]] ||= []).push(f);
    for (const group of Object.values(tops)) {
      const direct = group.some((f) => f.parts.length === 1);
      for (const f of group) f.folderCat = direct ? f.parts[0] : (f.parts[1] || f.parts[0]);
    }
  }
  function addFile(file, parts) {
    if (!isAudio(file.name)) { skipped++; return; }
    const f = { file, parts, state: "waiting" };
    f.bar = h("div", { class: "upbar" }, h("i"));
    f.status = h("span", { class: "s muted" }, fmtBytes(file.size));
    f.cat = h("span", { class: "c" });
    f.row = h("div", { class: "uprow" }, h("span", { class: "n", title: [...parts, file.name].join("/") }, file.name), f.cat, f.status, f.bar);
    files.push(f);
  }
  function refresh() {
    folderCats();
    for (const f of files) f.cat.textContent = catFor(f) || "— pick a category";
    list.replaceChildren(...files.map((f) => f.row));
    list.classList.toggle("hidden", !files.length);
    const total = files.reduce((a, f) => a + f.file.size, 0);
    summary.textContent = (files.length ? `${files.length} file${files.length === 1 ? "" : "s"} · ${fmtBytes(total)}` : "") +
      (skipped ? `${files.length ? " · " : ""}${skipped} skipped (not audio)` : "");
    go.disabled = running || !files.some((f) => f.state === "waiting" || f.state === "failed" || (replace.checked && f.state === "exists")) || files.some((f) => !catFor(f)) || !info.writable;
    go.textContent = running ? "Uploading…" : files.some((f) => f.state === "failed") && !files.some((f) => f.state === "waiting") ? "Retry failed" : "Upload";
  }
  async function walk(entry, parts) {
    if (entry.isFile) { try { addFile(await new Promise((res, rej) => entry.file(res, rej)), parts); } catch { skipped++; } return; }
    if (!entry.isDirectory) return;
    const reader = entry.createReader(); let batch;
    do { batch = await new Promise((res, rej) => reader.readEntries(res, rej)); for (const e of batch) await walk(e, [...parts, entry.name]); } while (batch.length);
  }
  const pick = h("input", { type: "file", multiple: true, class: "hidden", onchange: () => { for (const f of pick.files) addFile(f, []); pick.value = ""; refresh(); } });
  const pickDir = h("input", { type: "file", multiple: true, webkitdirectory: true, class: "hidden",
    onchange: () => { for (const f of pickDir.files) addFile(f, f.webkitRelativePath.split("/").slice(0, -1)); pickDir.value = ""; refresh(); } });
  const drop = h("div", { class: "drop",
    ondragover: (e) => { e.preventDefault(); drop.classList.add("over"); }, ondragleave: () => drop.classList.remove("over"),
    ondrop: async (e) => {
      e.preventDefault(); drop.classList.remove("over");
      const entries = [...e.dataTransfer.items].map((i) => i.webkitGetAsEntry && i.webkitGetAsEntry()).filter(Boolean);
      if (entries.length) for (const en of entries) await walk(en, []);
      else for (const f of e.dataTransfer.files) addFile(f, []);
      refresh();
    } },
    h("div", { class: "big" }, "Drop songs or folders here"),
    h("div", { class: "small muted" }, "MP3, WAV, FLAC, AAC/M4A, OGG and more · up to ", Math.round((info.max_bytes || 2 ** 31) / 2 ** 30), " GB each"),
    h("div", { class: "row", style: "justify-content:center;margin-top:10px" },
      h("button", { onclick: () => pick.click() }, "Choose files…"), h("button", { onclick: () => pickDir.click() }, "Choose a folder…")), pick, pickDir);
  async function send(f) {
    const cat = catFor(f);
    f.state = "sending"; f.row.className = "uprow sending"; f.status.textContent = "uploading"; f.bar.firstChild.style.width = "0%";
    const r = await new Promise((resolve) => {
      const x = new XMLHttpRequest(); f.xhr = x;
      x.open("POST", `/api/library/upload?category=${encodeURIComponent(cat)}&name=${encodeURIComponent(f.file.name)}${replace.checked ? "&replace=1" : ""}`);
      x.setRequestHeader("X-Requested-With", "onair"); x.setRequestHeader("Content-Type", "application/octet-stream");
      x.upload.onprogress = (e) => { if (e.lengthComputable) { f.bar.firstChild.style.width = (100 * e.loaded / e.total).toFixed(1) + "%"; if (e.loaded >= e.total) f.status.textContent = "analysing"; } };
      x.onload = () => { let d = {}; try { d = JSON.parse(x.responseText); } catch { /* not json */ } resolve({ status: x.status, data: d }); };
      x.onerror = () => resolve({ status: 0, data: { error: "connection lost" } });
      x.onabort = () => resolve({ status: -1, data: { error: "cancelled" } });
      x.send(f.file);
    });
    if (r.status === 401) { await signIn(); return send(f); }
    const ok = r.status === 200;
    f.state = ok ? "done" : r.status === 409 ? "exists" : "failed";
    f.row.className = "uprow " + f.state;
    f.status.textContent = ok ? `${r.data.replaced ? "replaced" : "added"} · ${fmtLen(r.data.duration)}` : r.status === 409 ? "already in the library" : (r.data.error || `failed (${r.status})`);
    f.status.title = f.status.textContent;
  }
  async function start() {
    running = true; refresh();
    const queue = files.filter((f) => f.state === "waiting" || f.state === "failed" || (replace.checked && f.state === "exists"));
    const worker = async () => { while (queue.length && !closed) await send(queue.shift()); };
    await Promise.all([worker(), worker()]);
    running = false; refresh();
    if (closed) return;
    const n = (s) => files.filter((f) => f.state === s).length;
    toast(`${n("done")} uploaded` + (n("exists") ? ` · ${n("exists")} already there (tick Replace to overwrite)` : "") + (n("failed") ? ` · ${n("failed")} failed` : ""), 7000);
  }
  refresh();
  const body = h("div", {},
    info.writable ? null : h("div", { class: "note" }, info.error || "onair can't write to the music folder."),
    h("div", { class: "row", style: "margin-bottom:12px" }, field("Category", h("div", { class: "row", style: "gap:6px;align-items:center" }, catSel, newCat)),
      h("label", { class: "chk", title: "A dropped folder named Power goes into Power. A folder that only holds folders uses those folders' names." }, useFolders, "Dropped folders set the category"),
      h("label", { class: "chk" }, replace, "Replace files that are already there")),
    drop, h("div", { class: "row", style: "margin:12px 0 8px;align-items:center;justify-content:space-between" }, summary, go), list);
  await modal("Upload to the library", body, [{ label: "Close", value: 0, cls: "ghost" }], true);
  closed = true;
  for (const f of files) if (f.state === "sending") f.xhr?.abort();
  if (files.some((f) => f.state === "done") && S.tab === "library") render();
}

const MK = [["cue_in", "Cue in", "#34c759"], ["intro", "Intro (vocal starts)", "#007aff"], ["segue", "Segue (next starts)", "#ff9500"], ["cue_out", "Cue out", "#ff3b30"]];
async function songEditor(id) {
  const r = await api(`/api/song?id=${id}`);
  if (!r.ok) return toast(r.data?.error || "not found");
  const s = r.data; const ed = can("editor");
  const m = { cue_in: s.cue_in || 0, intro: s.intro || 0, segue: s.segue ?? s.duration, cue_out: s.cue_out ?? s.duration };
  const dur = s.duration || 1;
  const audio = h("audio", { src: `/api/song/audio?id=${id}`, preload: "auto", controls: true, style: "width:100%;margin-top:8px" });
  const cv = h("canvas", { width: 1800, height: 300 });
  const wave = h("div", { class: "wave" }, cv);
  const nums = {};
  const draw = () => {
    const c = cv.getContext("2d"), W = cv.width, H = cv.height;
    c.clearRect(0, 0, W, H);
    const env = s.envelope || [], n = env.length;
    const ink = getComputedStyle(document.body).getPropertyValue("--faint");
    c.fillStyle = ink;
    for (let x = 0; x < W; x++) {
      const k = Math.floor(x / W * n); const db = (env[k] ?? 0) - 90;
      const a = Math.max(0, (db + 60) / 60) * (H / 2 - 4);
      c.fillRect(x, H / 2 - a, 1, a * 2);
    }
    c.fillStyle = "rgba(128,128,128,.22)";
    c.fillRect(0, 0, m.cue_in / dur * W, H); c.fillRect(m.cue_out / dur * W, 0, W, H);
    for (const [k, , col] of MK) { const x = m[k] / dur * W; c.fillStyle = col; c.fillRect(x - 2, 0, 4, H); }
    const px = audio.currentTime / dur * W; c.fillStyle = getComputedStyle(document.body).getPropertyValue("--ink"); c.fillRect(px - 1, 0, 2, H);
    for (const k in nums) nums[k].value = fmtSecs1(m[k]);
  };
  let dragging = null;
  const tAt = (e) => { const b = wave.getBoundingClientRect(); return Math.max(0, Math.min(dur, (e.clientX - b.left) / b.width * dur)); };
  wave.addEventListener("pointerdown", (e) => {
    const t = tAt(e); const tol = dur * 0.012;
    const near = ed ? MK.map(([k]) => k).sort((a, b) => Math.abs(m[a] - t) - Math.abs(m[b] - t))[0] : null;
    if (near && Math.abs(m[near] - t) < tol) { dragging = near; wave.setPointerCapture(e.pointerId); }
    else { audio.currentTime = t; draw(); }
  });
  wave.addEventListener("pointermove", (e) => { if (dragging) { m[dragging] = Math.round(tAt(e) * 10) / 10; draw(); } });
  wave.addEventListener("pointerup", () => { dragging = null; });
  let raf; const loop = () => { draw(); raf = requestAnimationFrame(loop); };
  audio.addEventListener("play", () => { cancelAnimationFrame(raf); loop(); });
  audio.addEventListener("pause", () => { cancelAnimationFrame(raf); draw(); });
  const play = (t) => { audio.currentTime = Math.max(0, t); audio.play(); };
  const F = {}; const inp = (k, label, help) => { F[k] = h("input", { value: s[k] ?? "", disabled: !ed }); return field(label, F[k], help); };
  const catSel = h("select", { disabled: !ed });
  api("/api/categories").then((x) => x.ok && catSel.append(...x.data.categories.map((c) => h("option", { value: c.name, selected: c.name === s.category }, c.name))));
  const enabled = h("input", { type: "checkbox", checked: !!s.enabled, disabled: !ed });
  const markerRow = h("div", { class: "row", style: "margin-top:8px" }, MK.map(([k, label, col]) => {
    nums[k] = h("input", { class: "num", disabled: !ed, onchange: () => { const v = parseFloat(nums[k].value); if (!isNaN(v)) { m[k] = Math.max(0, Math.min(dur, v)); draw(); } } });
    return h("label", { class: "f", style: "min-width:150px" }, h("span", { class: "mkl", style: `--c:${col}` }, label),
      h("div", { class: "row", style: "gap:4px" }, nums[k], ed ? h("button", { class: "small", title: "Set to the playhead", onclick: () => { m[k] = Math.round(audio.currentTime * 10) / 10; draw(); } }, "Set to playhead") : null));
  }));
  const body = h("div", {},
    h("div", { class: "small muted mono", style: "margin-bottom:8px" }, s.path),
    wave,
    h("div", { class: "mkleg" }, MK.map(([, l, c]) => h("span", { style: `--c:${c}` }, l)), h("span", { class: "muted" }, ed ? "Drag a marker, or click to move the playhead." : "Click to move the playhead.")),
    h("div", { class: "row" },
      h("span", { class: "small muted" }, "Preview:"),
      h("button", { class: "small", onclick: () => play(m.cue_in) }, "From cue in"),
      h("button", { class: "small", onclick: () => play(m.intro - 3) }, "Around the intro"),
      h("button", { class: "small", onclick: () => play(m.segue - 6) }, "Into the segue"),
      h("button", { class: "small", onclick: () => play(m.cue_out - 5) }, "The end"),
      h("button", { class: "small", onclick: () => audio.pause() }, "Pause")),
    audio, markerRow,
    h("div", { class: "songform", style: "margin-top:14px" },
      inp("title", "Title"), inp("artist", "Artist"), inp("album", "Album"), inp("year", "Year"),
      inp("label", "Label"), inp("isrc", "ISRC"), inp("composer", "Composer"),
      inp("ext_id", "Song ID", "GSelector's ID for this song"), field("Category", catSel),
      inp("gain_db", "Level adjust (dB)", `measured loudness ${s.loudness_db ?? "?"} dB`),
      h("label", { class: "chk", style: "align-self:end" }, enabled, "On (can be scheduled and played)")),
    h("div", { class: "small muted", style: "margin-top:10px" }, `Length ${fmtLen(s.duration)} · added ${s.added ? new Date(s.added * 1000).toLocaleDateString() : "?"}` +
      (s.plays?.length ? ` · last aired ${new Date(s.plays[0].started * 1000).toLocaleString()} · ${s.plays.length}${s.plays.length >= 20 ? "+" : ""} recent plays` : " · not aired yet")));
  setTimeout(draw, 0);
  const buttons = [{ label: ed ? "Cancel" : "Close", value: 0, cls: "ghost" }];
  if (ed) buttons.push({ label: "Re-analyze", value: "re" }, { label: "Save", value: 1, cls: "primary" });
  const v = await modal(`${s.title || "?"} — ${s.artist || ""}`, body, buttons, true);
  audio.pause(); cancelAnimationFrame(raf);
  if (v === "re") { if (await post("/api/song/reanalyze", { id }, "Markers measured again.")) { songEditor(id); } return; }
  if (v !== 1) return;
  const changes = { category: catSel.value, enabled: enabled.checked };
  for (const k of ["title", "artist", "album", "year", "label", "isrc", "composer", "ext_id"]) changes[k] = F[k].value.trim() || null;
  changes.gain_db = F.gain_db.value.trim() === "" ? 0 : parseFloat(F.gain_db.value);
  for (const [k] of MK) if (Math.abs((m[k] ?? 0) - (s[k] ?? (k === "cue_in" || k === "intro" ? 0 : s.duration))) > 0.04) changes[k] = m[k];
  if (await post("/api/song/update", { id, changes }, "Saved.")) { if (S.tab === "library") render(); }
}

// ================================================================== SCHEDULER
const PALETTE = ["#007aff", "#34c759", "#ff9500", "#af52de", "#5ac8fa", "#ff2d55", "#5856d6", "#a2845e", "#30b0c7", "#ffcc00"];
VIEWS.scheduler = () => {
  const wrap = h("div", {}, h("h1", {}, "Scheduler"),
    h("p", { class: "sub" }, "Used for any day without a GSelector log, and for \"Schedule from categories\" on the Log tab. Categories hold songs and their separation rules; a clock is an hour's running order; the week grid says which clock plays when."));
  const body = h("div", {}); wrap.append(body);
  (async () => {
    const [c, k] = await Promise.all([api("/api/categories"), api("/api/clocks")]);
    if (!c.ok || !k.ok) return;
    S.sch = { categories: c.data.categories, clocks: k.data.clocks, grid: k.data.grid, builtin: k.data.builtin };
    drawScheduler(body);
  })();
  return wrap;
};
function clockColor(name) { const i = S.sch.clocks.findIndex((c) => c.name === name); return i < 0 ? "transparent" : PALETTE[i % PALETTE.length]; }
function drawScheduler(body) {
  const sch = S.sch;
  const after = (d) => { if (d) { Object.assign(sch, { categories: d.categories, clocks: d.clocks, grid: d.grid }); drawScheduler(body); } };
  // categories
  const ctb = h("tbody", {}, sch.categories.map((c) => {
    const kind = h("select", {}, ["music", "imaging"].map((x) => h("option", { value: x, selected: x === c.kind }, x)));
    const asep = h("input", { class: "num", type: "number", min: 0, value: c.artist_sep_min ?? 0 });
    const tsep = h("input", { class: "num", type: "number", min: 0, value: c.title_sep_min ?? 0 });
    return h("tr", {}, h("td", {}, h("strong", {}, c.name)), h("td", {}, kind), h("td", { class: "num" }, String(c.songs)),
      h("td", {}, asep), h("td", {}, tsep),
      h("td", { class: "act", style: "white-space:nowrap;text-align:right" }, h("button", { class: "small", onclick: async () => after(await post("/api/categories/save", { category: { ...c, kind: kind.value, artist_sep_min: +asep.value, title_sep_min: +tsep.value }, old_name: c.name }, "Saved.")) }, "Save"),
        h("button", { class: "small", onclick: async () => { const n = await askText("Rename category", "New name", c.name); if (n && n !== c.name) after(await post("/api/categories/save", { category: { ...c, name: n }, old_name: c.name }, `Renamed to ${n}; its songs and clock slots moved with it.`)); } }, "Rename"),
        h("button", { class: "small danger", onclick: async () => { if (await ask(`Delete ${c.name}?`, "Only an empty category can be deleted.", "Delete", true)) after(await post("/api/categories/delete", { name: c.name })); } }, "Delete")));
  }));
  // clocks
  if (!S.clock || !sch.clocks.find((c) => c.name === S.clock)) S.clock = sch.clocks[0]?.name || null;
  const cur = sch.clocks.find((c) => c.name === S.clock);
  const slotsBox = h("div", { class: "slots" });
  const slots = cur ? JSON.parse(JSON.stringify(cur.slots)) : [];
  const catOpts = (sel) => sch.categories.map((c) => h("option", { value: c.name, selected: c.name === sel }, `${c.name}${c.kind === "imaging" ? " (imaging)" : ""}`));
  const drawSlots = () => slotsBox.replaceChildren(...slots.map((s, i) => {
    const type = h("select", { onchange: () => { s.type = type.value; if (s.type === "category" && !s.category) s.category = sch.categories[0]?.name; drawSlots(); } },
      [["category", "Song from category"], ["note", "Note"], ["cue", "Cue (break)"], ["stop", "Stop"]].map(([v, l]) => h("option", { value: v, selected: v === s.type }, l)));
    const what = s.type === "category" ? h("select", { onchange: (e) => { s.category = e.target.value; } }, catOpts(s.category))
      : s.type === "song" ? h("span", { class: "small" }, `song #${s.song_id}`)
      : h("input", { value: s.title || "", placeholder: s.type === "cue" ? "Break" : "Text", oninput: (e) => { s.title = e.target.value; } });
    const at = h("input", { class: "time", value: s.at || "", placeholder: "mm:ss", title: "Optional: when in the hour this slot should start", oninput: (e) => { s.at = e.target.value.trim(); } });
    const timing = h("select", { onchange: (e) => { s.timing = e.target.value; } }, [["soft", "soft"], ["hard", "hard"]].map(([v, l]) => h("option", { value: v, selected: (s.timing || "soft") === v }, l)));
    if (s.type === "cue" && !s.action) s.action = "break";
    return h("div", { class: "slot" }, h("span", { class: "i" }, i + 1), type, what, at, timing,
      h("button", { class: "small", disabled: i === 0, onclick: () => { [slots[i - 1], slots[i]] = [slots[i], slots[i - 1]]; drawSlots(); } }, "↑"),
      h("button", { class: "small", disabled: i === slots.length - 1, onclick: () => { [slots[i + 1], slots[i]] = [slots[i], slots[i + 1]]; drawSlots(); } }, "↓"),
      h("button", { class: "small danger", onclick: () => { slots.splice(i, 1); drawSlots(); } }, "Remove"));
  }));
  drawSlots();
  // grid
  const DN = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
  const g = sch.grid.map((r) => r.slice());
  if (S.paint === undefined || (S.paint && !sch.clocks.find((c) => c.name === S.paint))) S.paint = sch.clocks[0]?.name || null;
  const grid = h("div", { class: "grid" });
  const drawGrid = () => {
    const cells = [h("div", { class: "h" })];
    for (let hr = 0; hr < 24; hr++) cells.push(h("div", { class: "h" }, pad(hr)));
    for (let d = 0; d < 7; d++) {
      cells.push(h("div", { class: "d" }, DN[d]));
      for (let hr = 0; hr < 24; hr++) cells.push(h("div", { class: "cell", title: `${DN[d]} ${pad(hr)}:00 — ${g[d][hr] || "Default"}`, style: `background:${g[d][hr] ? clockColor(g[d][hr]) : "var(--line2)"}`,
        onmousedown: () => { g[d][hr] = S.paint; drawGrid(); }, onmouseenter: (e) => { if (e.buttons === 1) { g[d][hr] = S.paint; drawGrid(); } } }));
    }
    grid.replaceChildren(...cells);
  };
  drawGrid();
  body.replaceChildren(
    h("div", { class: "panel" }, h("h2", {}, "Categories"),
      h("p", { class: "sub small" }, "Separation: the same artist won't play within the artist minutes, and the same song won't repeat within the title minutes. Imaging categories hold IDs, liners and sweepers. New folders in the music folder become categories when scanned."),
      h("table", {}, h("thead", {}, h("tr", {}, ["Category", "Kind", "Songs", "Artist sep (min)", "Title sep (min)", ""].map((x) => h("th", {}, x)))), ctb),
      h("button", { class: "small", style: "margin-top:8px", onclick: async () => { const n = await askText("New category", "Name"); if (n) after(await post("/api/categories/save", { category: { name: n, kind: "music", artist_sep_min: 60, title_sep_min: 180 } }, `Added ${n}. Move songs into it on the Library tab.`)); } }, "+ Category")),
    h("div", { class: "panel" }, h("h2", {}, "Clocks"),
      h("div", { class: "cols" },
        h("div", { class: "list" }, sch.clocks.map((c) => h("button", { class: `item${c.name === S.clock ? " on" : ""}`, onclick: () => { S.clock = c.name; drawScheduler(body); } },
          h("span", {}, h("span", { class: "swatch", style: `background:${clockColor(c.name)}` }), c.name), h("span", { class: "muted small" }, c.slots.length))),
          h("button", { class: "small", onclick: async () => { const n = await askText("New clock", "Name (a clock called Default plays wherever the grid is empty)", sch.clocks.length ? "" : "Default"); if (n) { S.clock = n; after(await post("/api/clocks/save", { name: n, slots: sch.builtin.length ? sch.builtin : [] }, `Created ${n}.`)); } } }, "+ Clock")),
        cur ? h("div", {},
          h("p", { class: "sub small" }, "Slots play in order. The first slot of each hour starts the hour (soft). Give a slot a time (mm:ss) to pin it there; an hour that runs short is topped up from its last music category."),
          slotsBox,
          h("div", { class: "row", style: "margin-top:8px" },
            h("button", { class: "small", onclick: () => { slots.push({ type: "category", category: sch.categories.find((c) => c.kind === "music")?.name || sch.categories[0]?.name }); drawSlots(); } }, "+ Slot"),
            h("button", { class: "primary", onclick: async () => after(await post("/api/clocks/save", { name: cur.name, slots: slots.map((s) => ({ ...s, at: s.at || undefined })) }, `Saved ${cur.name}.`)) }, "Save clock"),
            h("button", { class: "small", onclick: async () => { const n = await askText("Rename clock", "New name", cur.name); if (n && n !== cur.name) { S.clock = n; after(await post("/api/clocks/save", { name: n, slots: cur.slots, old_name: cur.name })); } } }, "Rename"),
            h("button", { class: "small danger", onclick: async () => { if (await ask(`Delete ${cur.name}?`, "Hours that use it fall back to Default.", "Delete", true)) after(await post("/api/clocks/delete", { name: cur.name })); } }, "Delete")))
          : h("div", { class: "muted" }, "No clocks yet. Until there are, every hour plays an ID (from an imaging category with \"ID\" in its name) and then songs from each music category in turn."))),
    h("div", { class: "panel" }, h("h2", {}, "Week"),
      h("p", { class: "sub small" }, "Pick a clock, then click or drag across hours to paint it. Empty hours use the clock named Default."),
      h("div", { class: "paint" }, sch.clocks.map((c) => h("button", { class: `small${S.paint === c.name ? " on" : ""}`, style: `border-left:10px solid ${clockColor(c.name)}`, onclick: () => { S.paint = c.name; drawScheduler(body); } }, c.name)),
        h("button", { class: `small${S.paint === null ? " on" : ""}`, onclick: () => { S.paint = null; drawScheduler(body); } }, "Eraser")),
      grid,
      h("div", { class: "row", style: "margin-top:10px" }, h("button", { class: "primary", onclick: async () => after(await post("/api/grid/save", { grid: g }, "Week saved. Days already scheduled keep their logs; use Schedule from categories on the Log tab to redo one.")) }, "Save week"))));
}

// ================================================================== REPORTS
VIEWS.reports = () => {
  const R = S.rep; const today = S.status?.today || new Date().toISOString().slice(0, 10);
  R.from = R.from || today; R.to = R.to || today;
  const from = h("input", { type: "date", value: R.from }), to = h("input", { type: "date", value: R.to });
  const q = h("input", { value: R.q, placeholder: "Title, artist or album" });
  const sum = h("div", { class: "panel summary" }), tops = h("div", { class: "cols", style: "grid-template-columns:1fr 1fr" }), tb = h("tbody");
  const qs = () => `from=${R.from}&to=${R.to}&q=${encodeURIComponent(R.q)}`;
  async function load() {
    R.from = from.value || today; R.to = to.value || R.from; R.q = q.value.trim();
    const [p, s] = await Promise.all([api(`/api/plays?${qs()}`), api(`/api/report?${qs()}`)]);
    if (!p.ok || !s.ok) return toast((p.data || s.data)?.error || "failed");
    sum.replaceChildren(card("Songs aired", s.data.plays, "30 s or more"), card("Hours of music", s.data.hours), card("Different songs", s.data.songs.length), card("Artists", s.data.artists.length));
    tops.replaceChildren(
      h("div", { class: "panel" }, h("h2", {}, "Most played songs"), h("table", {}, h("tbody", {}, s.data.songs.slice(0, 15).map((x) => h("tr", {}, h("td", {}, x.title, h("span", { class: "muted" }, " — " + (x.artist || ""))), h("td", { class: "num" }, x.plays)))))),
      h("div", { class: "panel" }, h("h2", {}, "By category"), h("table", {}, h("tbody", {}, s.data.categories.map((x) => h("tr", {}, h("td", {}, x.category), h("td", { class: "num" }, x.plays)))))));
    tb.replaceChildren(...p.data.plays.slice(-1000).reverse().map((x) => h("tr", {},
      h("td", { class: "mono" }, x.local_day), h("td", { class: "mono" }, x.local_time), h("td", {}, x.title), h("td", {}, x.artist || ""),
      h("td", { class: "small" }, x.album || ""), h("td", { class: "mono small" }, x.isrc || ""), h("td", { class: "muted" }, x.category || ""),
      h("td", { class: "num" }, fmtLen(x.seconds)), h("td", { class: "small muted" }, x.ended_by || ""), h("td", { class: "small muted" }, x.source || ""))));
  }
  function card(k, v, d) { return h("div", {}, h("b", {}, String(v)), h("span", {}, k + (d ? ` (${d})` : ""))); }
  setTimeout(load, 0);
  return h("div", {}, h("h1", {}, "Reports"),
    h("p", { class: "sub" }, "Everything that aired, with the details music licensing reports ask for. Times are station time."),
    h("div", { class: "panel" }, h("div", { class: "row" }, field("From", from), field("To", to), field("Search", q),
      h("button", { class: "primary", onclick: load }, "Show"),
      h("a", { class: "right", href: "#", onclick: (e) => { e.preventDefault(); load().then(() => { location.href = `/api/plays?${qs()}&format=csv`; }); } }, h("button", {}, "Download CSV")),
      h("a", { href: "#", onclick: (e) => { e.preventDefault(); load().then(() => { location.href = `/api/plays?${qs()}&format=csv&style=soundexchange&min_s=30`; }); } }, h("button", { title: "Featured artist, title, ISRC, album, label, date and time: one row per performance of 30 s or more" }, "SoundExchange-style CSV")))),
    sum, tops,
    h("div", { class: "panel flush" }, h("h2", {}, "As played"), h("table", {}, h("thead", {}, h("tr", {}, ["Date", "Time", "Title", "Artist", "Album", "ISRC", "Category", "Aired", "Ended", "Source"].map((x) => h("th", { class: x === "Aired" ? "num" : "" }, x)))), tb)));
};

// ================================================================== SETTINGS
VIEWS.settings = () => {
  const wrap = h("div", {}, h("h1", {}, "Settings"));
  (async () => {
    const r = await api("/api/settings"); if (!r.ok) return;
    const s = r.data.settings; const o = s.output, g = s.gselector, ic = s.icecast || {}, pr = s.processing || {};
    const I = (v, attrs = {}) => h("input", { value: v ?? "", ...attrs });
    const C = (v) => h("input", { type: "checkbox", checked: !!v });
    const Sel = (v, opts) => h("select", {}, opts.map(([k, l]) => h("option", { value: k, selected: String(v) === String(k) }, l)));
    const f = {
      station_name: I(s.station_name), timezone: I(s.timezone), mode: Sel(s.mode, [["auto", "Auto"], ["manual", "Manual"]]),
      fill: Sel(s.fill, [["auto", "Schedule it from categories"], ["silence", "Nothing (silence)"]]), autostart: C(s.autostart),
      level_songs: C(s.level_songs), target_db: I(s.target_db, { class: "num" }), max_overlap_s: I(s.max_overlap_s, { class: "num" }),
      overlap_fade_s: I(s.overlap_fade_s, { class: "num" }), hard_fade_s: I(s.hard_fade_s, { class: "num" }),
      default_artist_sep_min: I(s.default_artist_sep_min, { class: "num" }), default_title_sep_min: I(s.default_title_sep_min, { class: "num" }),
      hr_on: C(s.hours?.on), hr_start: I(s.hours?.start, { class: "num", placeholder: "06:00" }), hr_end: I(s.hours?.end, { class: "num", placeholder: "59:50" }),
      hr_stretch: I(s.hours?.max_stretch_pct, { class: "num" }), hr_fade: I(s.hours?.fade_s, { class: "num" }), hr_fill: C(s.hours?.fill ?? true),
      id_from_filename: I(s.id_from_filename, { style: "min-width:260px" }),
      lw: C(o.livewire), channel: I(o.channel, { class: "num" }), address: I(o.address, { placeholder: "optional, e.g. 239.192.15.161" }), port: I(o.port, { class: "num" }),
      interface: I(o.interface), packet_ms: Sel(o.packet_ms, [[1, "1 ms (AES67)"], [5, "5 ms (standard stream)"], [0.25, "0.25 ms (Livestream)"], [2, "2 ms"], [4, "4 ms"]]),
      bits: Sel(o.bits, [[24, "24-bit (L24)"], [16, "16-bit (L16)"]]), ttl: I(o.ttl, { class: "num" }), dscp: I(o.dscp, { class: "num" }), level_db: I(o.level_db, { class: "num" }),
      clock: Sel(o.clock, [["system", "This server's clock"], ["follow", "Follow a Livewire channel (plant clock)"]]), follow_channel: I(o.follow_channel || "", { class: "num" }), follow_address: I(o.follow_address),
      sap: C(o.sap),
      g_folder: I(g.folder), g_pattern: I(g.pattern), g_auto: C(g.auto_import), g_format: Sel(g.format, [["auto", "Work it out"], ["delimited", "Delimited (CSV, tab, |)"], ["fixed", "Fixed-width columns"], ["xml", "XML"]]),
      g_fixed: I(g.fixed_columns, { style: "min-width:520px" }), g_delim: I(g.delimited_columns, { style: "min-width:360px" }),
      g_match: Sel(g.match, [["id_then_title", "Song ID, then artist + title"], ["id", "Song ID only"], ["title", "Artist + title only"]]),
      g_unmatched: Sel(g.unmatched, [["skip", "Skip it"], ["fill", "Play another song from its category"]]), g_soft: C(g.soft_hours),
      ic_on: C(ic.on), ic_host: I(ic.host, { placeholder: "e.g. stream.example.com" }), ic_port: I(ic.port, { class: "num" }), ic_mount: I(ic.mount, { placeholder: "/wtic" }),
      ic_user: I(ic.user), ic_pw: I(ic.password, { type: "password", autocomplete: "new-password" }), ic_tls: C(ic.tls),
      ic_format: Sel(ic.format, [["mp3", "MP3"], ["aac", "AAC (ADTS)"], ["opus", "Opus (Ogg)"]]),
      ic_bitrate: Sel(ic.bitrate, [32, 48, 64, 96, 128, 160, 192, 256, 320].map((b) => [b, `${b} kbps`])),
      ic_name: I(ic.name, { placeholder: s.station_name || "station name" }), ic_desc: I(ic.description), ic_genre: I(ic.genre, { placeholder: "e.g. Christmas" }), ic_url: I(ic.url, { placeholder: "https://" }),
      ic_public: C(ic.public), ic_meta: C(ic.metadata ?? true),
      pr_on: C(pr.on), pr_apply: Sel(pr.apply_to, [["stream", "The Icecast stream only"], ["all", "Everything: Livewire, listen-in and stream"]]),
      pr_preset: Sel(pr.preset, [["light", "Light"], ["medium", "Medium"], ["heavy", "Heavy"]]), pr_agc: C(pr.agc ?? true),
      pr_target: I(pr.target_db, { class: "num" }), pr_ceiling: I(pr.ceiling_db, { class: "num" }), pr_bass: I(pr.bass_db, { class: "num" }), pr_hp: I(pr.highpass_hz, { class: "num" }),
    };
    const cues = JSON.parse(JSON.stringify(s.cues || []));
    const cueBox = h("div", {});
    const drawCues = () => cueBox.replaceChildren(h("table", {}, h("thead", {}, h("tr", {}, ["When a cue's action is", "Send", "To", "Message", "Bearer token", ""].map((x) => h("th", {}, x)))),
      h("tbody", {}, cues.map((c, i) => h("tr", {},
        h("td", {}, h("input", { value: c.action || "", placeholder: "break or *", oninput: (e) => { c.action = e.target.value.trim(); } })),
        h("td", {}, h("select", { onchange: (e) => { c.kind = e.target.value; } }, [["http", "HTTP POST"], ["udp", "UDP"]].map(([v, l]) => h("option", { value: v, selected: (c.kind || "http") === v }, l)))),
        h("td", {}, h("input", { value: c.target || "", placeholder: "http://marketcast:8080/api/cue  or  host:port", style: "min-width:260px", oninput: (e) => { c.target = e.target.value.trim(); } })),
        h("td", {}, h("input", { value: c.message || "", placeholder: '{"action":"break_start"}', oninput: (e) => { c.message = e.target.value; } })),
        h("td", {}, h("input", { value: c.token || "", type: "password", oninput: (e) => { c.token = e.target.value; } })),
        h("td", {}, h("button", { class: "small danger", onclick: () => { cues.splice(i, 1); drawCues(); } }, "Remove")))))),
      h("button", { class: "small", style: "margin-top:6px", onclick: () => { cues.push({ action: "break", kind: "http", target: "", message: "" }); drawCues(); } }, "+ Cue action"));
    drawCues();
    const num = (x) => x.value.trim() === "" ? null : +x.value;
    wrap.append(
      h("p", { class: "sub" }, "Changes apply as soon as they're saved; output changes restart the Livewire stream (a moment of silence)."),
      h("fieldset", {}, h("legend", {}, "Station"), h("div", { class: "row" },
        field("Name", f.station_name), field("Time zone", f.timezone, "e.g. America/New_York: logs, hours and reports use it"),
        field("Mode", f.mode), field("A day with no log", f.fill),
        h("label", { class: "chk" }, f.autostart, "Start playing when the server starts"))),
      h("fieldset", {}, h("legend", {}, "Segues and levels"), h("div", { class: "row" },
        h("label", { class: "chk" }, f.level_songs, "Even out song loudness"), field("Loudness target (dB)", f.target_db),
        field("Longest overlap (s)", f.max_overlap_s, "an outgoing song's tail under the next"), field("Overlap fade (s)", f.overlap_fade_s),
        field("Hard-time fade (s)", f.hard_fade_s), field("Default artist sep (min)", f.default_artist_sep_min), field("Default title sep (min)", f.default_title_sep_min))),
      h("fieldset", {}, h("legend", {}, "Hour format"),
        h("p", { class: "small muted", style: "margin-top:0" }, "Music only between two marks each hour, timed to land exactly: the first song starts on the start mark, and songs play slightly faster or slower (same pitch) so the last one ends on the end mark. The rest of the hour is silent, for news and the legal ID."),
        h("div", { class: "row" }, h("label", { class: "chk" }, f.hr_on, "Use the hour format"), field("Music starts (mm:ss)", f.hr_start), field("Music ends (mm:ss)", f.hr_end),
          field("Most time scaling (%)", f.hr_stretch, "4% is hard to hear; up to 10"), field("Fade at the end mark (s)", f.hr_fade)),
        h("div", { class: "row", style: "margin-top:10px" }, h("label", { class: "chk" }, f.hr_fill, "Fill a short hour with songs not played today"),
          h("span", { class: "small muted" }, "When an hour's log comes up short (missing songs, skips), songs from the same category that haven't aired today and aren't coming up later are added until it lands on the end mark."))),
      h("fieldset", {}, h("legend", {}, "Livewire output"),
        h("div", { class: "row" }, h("label", { class: "chk" }, f.lw, "Send to Livewire"), field("Channel", f.channel, "1–32767"), field("Or address", f.address), field("Port", f.port),
          field("This server's Livewire IP", f.interface, "0.0.0.0 = the default interface")),
        h("div", { class: "row", style: "margin-top:10px" }, field("Packet time", f.packet_ms, "must suit the receiving devices"), field("Format", f.bits), field("TTL", f.ttl), field("DSCP", f.dscp), field("Level (dB)", f.level_db)),
        h("div", { class: "row", style: "margin-top:10px" }, field("Clock", f.clock), field("Follow channel", f.follow_channel, "any always-on Livewire source"), field("Or follow address", f.follow_address),
          h("label", { class: "chk" }, f.sap, "Announce on SAP (AES67 discovery)")),
        h("p", { class: "small muted" }, "Livewire is multicast on the plant network, so this container needs host networking (see the README).")),
      h("fieldset", {}, h("legend", {}, "Icecast stream"),
        h("p", { class: "small muted", style: "margin-top:0" }, "Sends the program to an Icecast server as a source, alongside Livewire. If the server drops, onair keeps trying; playout never waits for it. MP3 and AAC streams show the song playing as the stream title."),
        h("div", { class: "row" }, h("label", { class: "chk" }, f.ic_on, "Stream to Icecast"), field("Server", f.ic_host, "name or address, no http://"), field("Port", f.ic_port),
          field("Mount point", f.ic_mount), h("label", { class: "chk" }, f.ic_tls, "Use TLS (https)")),
        h("div", { class: "row", style: "margin-top:10px" }, field("Source user", f.ic_user, "usually source"), field("Source password", f.ic_pw), field("Format", f.ic_format), field("Bitrate", f.ic_bitrate)),
        h("div", { class: "row", style: "margin-top:10px" }, field("Stream name", f.ic_name), field("Description", f.ic_desc), field("Genre", f.ic_genre), field("Web site", f.ic_url),
          h("label", { class: "chk" }, f.ic_meta, "Send song titles"), h("label", { class: "chk" }, f.ic_public, "List in the public directory"))),
      h("fieldset", {}, h("legend", {}, "Audio processing"),
        h("p", { class: "small muted", style: "margin-top:0" }, "Basic processing: a rumble filter, bass, slow level riding (AGC), a compressor and a peak limiter that never goes over the ceiling. Leave it on the stream only if Livewire already feeds an air processor. Adds 15 ms of delay where it's used."),
        h("div", { class: "row" }, h("label", { class: "chk" }, f.pr_on, "Process the audio"), field("Process", f.pr_apply), field("Preset", f.pr_preset, "how much it evens out levels"),
          h("label", { class: "chk" }, f.pr_agc, "Ride levels (AGC)")),
        h("div", { class: "row", style: "margin-top:10px" }, field("AGC target (dBFS)", f.pr_target, "-30 to -8"), field("Limiter ceiling (dBFS)", f.pr_ceiling, "-6 to 0; -1 suits MP3 and AAC"),
          field("Bass (dB)", f.pr_bass, "at 120 Hz, -6 to +9"), field("Rumble filter (Hz)", f.pr_hp, "0 = off"))),
      h("fieldset", {}, h("legend", {}, "GSelector import"),
        h("div", { class: "row" }, field("Drop folder", f.g_folder), field("File name for a day", f.g_pattern, "{YYYY} {YY} {MM} {DD}; * matches anything"), h("label", { class: "chk" }, f.g_auto, "Load new logs automatically")),
        h("div", { class: "row", style: "margin-top:10px" }, field("Layout", f.g_format), field("Fixed-width columns", f.g_fixed, "name:start-end, counted from 0"), field("Columns when there's no header", f.g_delim)),
        h("div", { class: "row", style: "margin-top:10px" }, field("Match songs by", f.g_match), field("A song not in the library", f.g_unmatched),
          h("label", { class: "chk" }, f.g_soft, "First song of each hour is a soft-timed start"), field("Song ID from file names (regex)", f.id_from_filename))),
      h("fieldset", {}, h("legend", {}, "Cue actions"), h("p", { class: "small muted", style: "margin-top:0" }, "What happens when a cue in the log comes up (a GSelector stopset line, or a cue slot in a clock). {action} and {title} are filled in in the message."), cueBox),
      h("div", { class: "row" }, h("button", { class: "primary", onclick: async () => {
        const settings = {
          station_name: f.station_name.value.trim(), timezone: f.timezone.value.trim(), mode: f.mode.value, fill: f.fill.value, autostart: f.autostart.checked,
          level_songs: f.level_songs.checked, target_db: num(f.target_db), max_overlap_s: num(f.max_overlap_s), overlap_fade_s: num(f.overlap_fade_s), hard_fade_s: num(f.hard_fade_s),
          default_artist_sep_min: num(f.default_artist_sep_min), default_title_sep_min: num(f.default_title_sep_min), id_from_filename: f.id_from_filename.value,
          hours: { on: f.hr_on.checked, start: f.hr_start.value.trim() || "06:00", end: f.hr_end.value.trim() || "59:50", max_stretch_pct: num(f.hr_stretch) ?? 4, fade_s: num(f.hr_fade) ?? 0.5, fill: f.hr_fill.checked },
          output: { livewire: f.lw.checked, channel: num(f.channel) || 0, address: f.address.value.trim(), port: num(f.port) || 5004, interface: f.interface.value.trim() || "0.0.0.0",
            packet_ms: +f.packet_ms.value, bits: +f.bits.value, ttl: num(f.ttl) || 15, dscp: num(f.dscp) ?? 34, level_db: num(f.level_db) || 0,
            clock: f.clock.value, follow_channel: num(f.follow_channel) || 0, follow_address: f.follow_address.value.trim(), sap: f.sap.checked },
          gselector: { folder: f.g_folder.value.trim(), pattern: f.g_pattern.value.trim(), auto_import: f.g_auto.checked, format: f.g_format.value, fixed_columns: f.g_fixed.value,
            delimited_columns: f.g_delim.value, match: f.g_match.value, unmatched: f.g_unmatched.value, soft_hours: f.g_soft.checked },
          cues,
          icecast: { on: f.ic_on.checked, host: f.ic_host.value.trim(), port: num(f.ic_port) || 8000, mount: f.ic_mount.value.trim() || "/onair", user: f.ic_user.value.trim() || "source",
            password: f.ic_pw.value, tls: f.ic_tls.checked, format: f.ic_format.value, bitrate: +f.ic_bitrate.value, name: f.ic_name.value.trim(), description: f.ic_desc.value.trim(),
            genre: f.ic_genre.value.trim(), url: f.ic_url.value.trim(), public: f.ic_public.checked, metadata: f.ic_meta.checked },
          processing: { on: f.pr_on.checked, apply_to: f.pr_apply.value, preset: f.pr_preset.value, agc: f.pr_agc.checked, target_db: num(f.pr_target) ?? -18,
            ceiling_db: num(f.pr_ceiling) ?? -1, bass_db: num(f.pr_bass) ?? 0, highpass_hz: num(f.pr_hp) ?? 40 },
        };
        const x = await post("/api/settings", { settings });
        if (x) { toast(x.applied?.length ? `Saved; restarted ${x.applied.join(" and ")}.` : "Saved."); refreshStatus(); }
      } }, "Save settings")));
  })();
  return wrap;
};

// ================================================================== USERS
VIEWS.users = () => {
  const tbody = h("tbody");
  const me = S.session.user.username.toLowerCase();
  const act = async (body, msg) => {
    const r = await api("/api/users", { body });
    if (!r.ok) { toast(r.data?.error || `failed (${r.status})`, 5000); return false; }
    if (msg) toast(msg); draw(r.data.users); return true;
  };
  const draw = (list) => tbody.replaceChildren(...list.map((u) => h("tr", {},
    h("td", {}, u.username, u.username.toLowerCase() === me ? h("span", { class: "muted small" }, " (you)") : null),
    h("td", {}, h("select", { onchange: (e) => act({ action: "update", username: u.username, role: e.target.value }, `${u.username} is now ${e.target.value}.`) },
      S.session.roles.map((r) => h("option", { value: r, selected: r === u.role }, r)))),
    h("td", { class: "small muted" }, u.last_login ? new Date(u.last_login * 1000).toLocaleString() : "never"),
    h("td", {}, h("div", { class: "row", style: "gap:4px" },
      h("button", { class: "small", onclick: async () => { const pw = await askText(`New password for ${u.username}`, "At least 8 characters."); if (pw) act({ action: "update", username: u.username, password: pw }, "Password set; their sessions were signed out."); } }, "Set password"),
      h("button", { class: "small", onclick: () => act({ action: "revoke", username: u.username }, `${u.username} signed out everywhere.`) }, "Sign out"),
      u.username.toLowerCase() !== me ? h("button", { class: "small danger", onclick: async () => { if (await ask(`Delete ${u.username}?`, "They can no longer sign in.", "Delete", true)) act({ action: "remove", username: u.username }, `Deleted ${u.username}.`); } }, "Delete") : null)))));
  api("/api/users").then((r) => r.ok && draw(r.data.users));
  const nu = { username: h("input", { autocomplete: "off" }), password: h("input", { type: "password", autocomplete: "new-password" }),
    role: h("select", {}, S.session.roles.map((r) => h("option", { value: r, selected: r === "operator" }, r))) };
  return h("div", {}, h("h1", {}, "Users"),
    h("p", { class: "sub" }, "Viewer: sees everything and can listen. Operator: also runs playout and edits the log live. Editor: also manages the library, logs, scheduler and settings. Admin: also manages users."),
    h("div", { class: "panel" }, h("table", {}, h("thead", {}, h("tr", {}, ["User", "Role", "Last sign-in", ""].map((x) => h("th", {}, x)))), tbody)),
    h("div", { class: "panel" }, h("h2", {}, "Add a user"),
      h("div", { class: "row" }, field("Username", nu.username), field("Password (8+)", nu.password), field("Role", nu.role),
        h("button", { class: "primary", onclick: async () => {
          if (await act({ action: "add", username: nu.username.value.trim(), password: nu.password.value, role: nu.role.value }, `Added ${nu.username.value.trim()}.`)) { nu.username.value = ""; nu.password.value = ""; }
        } }, "Add"))));
};

// ------------------------------------------------------------------ header buttons
$("#me").onclick = meMenu;
$("#listen").onclick = () => {
  const a = $("#monitor"), b = $("#listen");
  if (a.paused) { a.src = "/listen.mp3?t=" + Date.now(); a.play().catch(() => toast("The browser blocked playback; click Listen again.")); b.textContent = "Stop listening"; b.classList.add("on"); }
  else { a.pause(); a.removeAttribute("src"); a.load(); b.textContent = "Listen"; b.classList.remove("on"); }
};
const THEMES = [["auto", "Theme: auto", "Follows this computer. Click for Light."], ["light", "Theme: light", "Click for Dark."], ["dark", "Theme: dark", "Click for Auto."]];
function currentTheme() { const t = localStorage.getItem("onair.theme"); return t === "light" || t === "dark" ? t : "auto"; }
function drawTheme() { const [, icon, tip] = THEMES.find((x) => x[0] === currentTheme()); const b = $("#theme"); b.textContent = icon; b.title = tip; }
$("#theme").onclick = () => {
  const next = THEMES[(THEMES.findIndex((x) => x[0] === currentTheme()) + 1) % THEMES.length][0];
  if (next === "auto") { localStorage.removeItem("onair.theme"); document.documentElement.removeAttribute("data-theme"); }
  else { localStorage.setItem("onair.theme", next); document.documentElement.setAttribute("data-theme", next); }
  drawTheme();
};
drawTheme();

(async function init() {
  try { S.session = await (await fetch("/api/session", { cache: "no-store" })).json(); } catch { S.session = {}; }
  if (S.session.setup_required) { await setupScreen(); await afterSignIn(); }
  else if (!S.session.user) await signIn();
  else await afterSignIn();
  setInterval(refreshStatus, 1000);
})();
