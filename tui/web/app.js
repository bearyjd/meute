"use strict";
// Triage inbox. No decision logic here: every verdict is made by the server.
// All dynamic text goes through textContent.
// TOKEN-BEGIN: pure (no DOM, no fetch); tests run this block under node.
// The server embeds the token only in the page the startup link (/?t=...)
// returns. It is kept in sessionStorage, which is scoped to this scheme, host
// and port and to this tab, so a reload works; there is no cookie, which every
// other service on this hostname would receive (#90 D). Any script running in
// this page could read it either way (it is in the page's meta tag too), so
// report text is only ever rendered as text, and the CSP allows no inline script.
const TOKEN_KEY = "meute-token";
function pageToken(meta, store) {
  try {
    if (meta) { if (store) store.setItem(TOKEN_KEY, meta); return meta; }
    return (store && store.getItem(TOKEN_KEY)) || "";
  } catch (e) {
    return meta || "";
  }
}

// Every request the page makes carries the token header: reads, beacons, POSTs.
function withToken(opts, token) {
  const o = Object.assign({}, opts || {});
  o.headers = Object.assign({}, o.headers || {}, { "X-Meute-Token": token });
  return o;
}
// TOKEN-END

function sessionStore() {
  try { return window.sessionStorage; } catch (e) { return null; }
}
const TOKEN = pageToken(document.querySelector('meta[name="meute-token"]').content, sessionStore());
const NO_TOKEN = "open the link printed in the terminal where meute web started";
const api = (url, opts) => fetch(url, withToken(opts, TOKEN));
const $ = (id) => document.getElementById(id);
// Take the startup link's ?t= out of the address bar and this history entry,
// then clear index.html's "the page script did not run" text.
if (location.search) history.replaceState(null, "", "/");
$("notice").textContent = "";
// Beacons: tell the server the page rendered, or why it did not (tests/test_browser_smoke.py).
const beacon = (url) => { api(url, { keepalive: true }).catch(() => {}); };
window.onerror = (msg, src, line) => {
  beacon("/api/client-error?msg=" + encodeURIComponent(msg + " @" + src + ":" + line));
};
// seen: the selected finding's key and the revision /api/inbox gave for it when
// the operator selected it. pending: a resolve/dismiss with no confirmed reply,
// resent unchanged by Retry. review: a finding key whose decision was refused as
// stale; no new decision on it until the operator clicks Reviewed.
const state = { data: null, rows: [], sel: -1, tab: "findings", busy: false,
  seen: null, pending: null, review: null };

function el(tag, text, cls) {
  const e = document.createElement(tag);
  if (text !== undefined && text !== null) e.textContent = String(text);
  if (cls) e.className = cls;
  return e;
}

function notice(msg, ok) {
  const n = $("notice");
  n.textContent = msg;
  n.className = ok ? "ok" : "err";
}

async function getJSON(url) {
  const r = await api(url);
  if (r.status === 403) throw new Error(NO_TOKEN);
  if (!r.ok) throw new Error(url + " -> HTTP " + r.status);
  return r.json();
}

// DECISION-BEGIN: pure (no DOM, no fetch); tests run this block under node.
function newRequestKey(bytes) {
  return "web-" + Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

// What the page does with one resolve/dismiss reply. status 0 = no reply at all.
//   done: show the receipt, refresh.   retry: offer Retry with the SAME request.
//   stale: refresh, operator review, then a NEW decision (new key).
//   inspect: key conflict / indeterminate: refresh, say to inspect the finding.
//   unreadable: the stored receipt is damaged; retrying cannot help.
//   rejected: refused as invalid or forbidden; nothing was written.
function decisionOutcome(status, body) {
  const error = body && typeof body === "object" ? body.error : undefined;
  if (status === 200) return body && body.ok && body.receipt ? "done" : "retry";
  if (status === 409 && error === "stale_revision") return "stale";
  if (status === 409 && (error === "key_conflict" || error === "indeterminate")) return "inspect";
  if (error === "receipt_unreadable") return "unreadable";
  if (status === 0 || status === 503 || status >= 500) return "retry";
  return "rejected";
}
// DECISION-END

async function postAct(payload) {
  const r = await api("/api/act", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  let body = null;
  try { body = await r.json(); } catch (e) { body = null; }
  if (!r.ok) throw new Error((body && body.message) || "HTTP " + r.status);
  return body;
}

// ---- tabs -----------------------------------------------------------------
function showTab(name) {
  state.tab = name;
  document.querySelectorAll("#tabs button").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === name);
  });
  document.querySelectorAll("section.tab").forEach((s) => { s.hidden = s.id !== name; });
  document.dispatchEvent(new CustomEvent("meute:tab", { detail: name }));
}
window.meuteShowTab = showTab;

// ---- findings -------------------------------------------------------------
const COLS = ["repo", "severity", "title", "location", "lens", "date", "state"];

// gone, superseded and claimed rows are hidden as decided ones are (D7);
// `hidden` comes from lib/finding_status.py, the CLI's own rule.
function isDecided(f) { return f.state !== "new" || Boolean(f.inherited) || Boolean(f.hidden); }

function cell(f, c) {
  if (c !== "state") return f[c];
  const label = f.claimed ? "claimed" : f.state;
  return f.verdict && f.verdict !== "current" && f.verdict !== "unknown" ? label + " / " + f.verdict : label;
}

function visibleRows() {
  const q = $("filter").value.trim().toLowerCase();
  const all = $("show-decided").checked;
  return (state.data ? state.data.findings : []).filter((f) => {
    if (!all && isDecided(f)) return false;
    if (!q) return true;
    return COLS.some((c) => String(f[c] === undefined ? "" : f[c]).toLowerCase().includes(q));
  });
}

function renderFindings() {
  const keep = state.sel >= 0 && state.rows[state.sel]
    ? state.rows[state.sel].report + "#" + state.rows[state.sel].n : null;
  state.rows = visibleRows();
  state.sel = keep ? state.rows.findIndex((f) => f.report + "#" + f.n === keep) : -1;
  const tb = document.querySelector("#findings-table tbody");
  tb.replaceChildren();
  state.rows.forEach((f, i) => {
    const tr = el("tr", null, "finding" + (isDecided(f) ? " decided" : ""));
    COLS.forEach((c) => {
      const td = el("td", cell(f, c));
      if (c === "severity") td.className = "sev-" + String(f.severity).toLowerCase();
      tr.appendChild(td);
    });
    tr.addEventListener("click", () => select(i));
    if (i === state.sel) tr.classList.add("selected");
    tb.appendChild(tr);
  });
  $("count").textContent = state.rows.length + " shown";
  if (state.sel < 0) $("panel").hidden = true;
}

function markSelected() {
  document.querySelectorAll("#findings-table tbody tr").forEach((tr, i) => {
    tr.classList.toggle("selected", i === state.sel);
    if (i === state.sel) tr.scrollIntoView({ block: "nearest" });
  });
}

async function select(i) {
  if (i < 0 || i >= state.rows.length) return;
  state.sel = i;
  markSelected();
  const f = state.rows[i];
  state.seen = { key: findingKey(f), revision: f.revision };
  $("panel").hidden = false;
  $("panel-title").textContent = f.report + " #" + f.n + "  " + f.title;
  $("panel-body").textContent = "loading...";
  $("resolve-message").value = "";
  $("dismiss-message").value = "";
  $("dismiss-reason").selectedIndex = 0;
  try {
    const r = await api("/api/finding?id=" + encodeURIComponent(f.report) + "&n=" + encodeURIComponent(f.n));
    if (!r.ok) throw new Error("HTTP " + r.status);
    const text = await r.text();
    if (state.rows[state.sel] === f) $("panel-body").textContent = text;
  } catch (e) {
    $("panel-body").textContent = "could not load evidence: " + e.message;
  }
}

function move(d) {
  if (!state.rows.length) return;
  const next = Math.min(state.rows.length - 1, Math.max(0, (state.sel < 0 ? (d > 0 ? -1 : 1) : state.sel) + d));
  select(next);
}

function fillReasons() {
  const sel = $("dismiss-reason");
  sel.replaceChildren(el("option", "-- reason --"));
  sel.firstChild.value = "";
  (state.data.dismiss_reasons || []).forEach((r) => {
    const o = el("option", r);
    o.value = r;
    sel.appendChild(o);
  });
}

const findingKey = (f) => f.report + "#" + f.n;

function showDecision(text, mode) {
  $("decision").hidden = !text;
  $("decision-text").textContent = text || "";
  $("act-retry").hidden = mode !== "retry";
  $("act-reviewed").hidden = mode !== "review";
}

async function sendDecision(payload) {
  let r;
  try {
    r = await api("/api/act", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  } catch (e) {
    return { status: 0, body: null };
  }
  let body = null;
  try { body = await r.json(); } catch (e) { body = null; }
  return { status: r.status, body: body };
}

// Show a finding again after a refresh, decided or not, so it can be reviewed.
async function reselect(key) {
  let i = state.rows.findIndex((f) => findingKey(f) === key);
  if (i < 0) {
    $("show-decided").checked = true;
    renderFindings();
    i = state.rows.findIndex((f) => findingKey(f) === key);
  }
  if (i >= 0) await select(i);
}

async function submitDecision(payload) {
  state.busy = true;
  try {
    const { status, body } = await sendDecision(payload);
    const out = decisionOutcome(status, body);
    const msg = (body && body.message) || (status ? "HTTP " + status : "no reply from the server");
    const key = payload.id + "#" + payload.n;
    state.pending = out === "retry" ? payload : null;
    if (out === "done") {
      const rec = body.receipt;
      showDecision("receipt " + rec.receipt_id + ": " + rec.finding_key + " " + rec.disposition
        + (body.replayed ? " (replayed: applied once)" : ""), null);
      notice(body.message, true);
      await refresh();
    } else if (out === "retry") {
      showDecision("not confirmed (" + msg + "). Retry resends the same request; it applies at most "
        + "once. Reloading the page only reads the current state.", "retry");
      notice("decision not confirmed", false);
    } else if (out === "stale") {
      state.review = key;
      await refresh();
      await reselect(key);
      showDecision(msg + " (current revision " + body.current_revision + ")", "review");
      notice("finding changed: review it before deciding", false);
    } else if (out === "inspect") {
      await refresh();
      showDecision(msg, null);
      notice(msg, false);
    } else {
      showDecision(out === "unreadable" ? msg : "", null);
      notice("action failed: " + msg, false);
    }
  } finally {
    state.busy = false;
  }
}

async function act(verb) {
  if (state.busy) return;
  const f = state.rows[state.sel];
  if (!f) { notice("select a finding first", false); return; }
  const payload = { verb: verb, id: f.report, n: f.n };
  if (verb === "promote") {
    if (!window.confirm("Promote " + f.report + " #" + f.n + "?")) return;
  } else {
    if (state.pending) { notice("an unconfirmed decision is waiting: Retry it first", false); return; }
    if (state.review === findingKey(f)) {
      notice("this finding changed: review it, then click Reviewed", false);
      return;
    }
    if (verb === "dismiss") {
      const reason = $("dismiss-reason").value;
      if (!reason) { notice("dismiss needs a reason", false); return; }
      payload.reason = reason;
      const m = $("dismiss-message").value.trim();
      if (m) payload.message = m;
    } else {
      const m = $("resolve-message").value.trim();
      if (!m) { notice("resolve needs a message", false); return; }
      payload.message = m;
    }
    const seen = state.seen && state.seen.key === findingKey(f) ? state.seen.revision : f.revision;
    payload.expected_revision = seen;
    payload.request_key = newRequestKey(crypto.getRandomValues(new Uint8Array(16)));
    await submitDecision(payload);
    return;
  }
  state.busy = true;
  try {
    const res = await postAct(payload);
    notice(res.message || (res.ok ? "done" : "failed"), !!res.ok);
    if (res.ok) await refresh();
  } catch (e) {
    notice("action failed: " + e.message, false);
  } finally {
    state.busy = false;
  }
}

// ---- drafts & reports -----------------------------------------------------
function fillTable(tableId, rows, cols) {
  const tb = document.querySelector("#" + tableId + " tbody");
  tb.replaceChildren();
  rows.forEach((r) => {
    const tr = el("tr");
    cols.forEach((c) => tr.appendChild(el("td", r[c] === undefined ? "" : r[c])));
    tb.appendChild(tr);
  });
}

function renderStatus() {
  const s = state.data.status || {};
  const bits = ["week " + (s.week || "?"), "runs " + s.runs, "cost $" + s.cost];
  if (s.quota !== null && s.quota !== undefined) bits.push("claude quota " + s.quota + "%");
  if (s.codex_quota !== null && s.codex_quota !== undefined) bits.push("codex quota " + s.codex_quota + "%");
  $("status").textContent = bits.join("  |  ");
}

function renderAll() {
  fillReasons();
  renderStatus();
  renderFindings();
  fillTable("drafts-table", state.data.branches || [],
    ["repo", "branch", "date", "subject", "base", "unique_lines", "absorbed"]);
  fillTable("reports-table", state.data.reports || [],
    ["repo", "task", "lens", "date", "state", "findings", "summary"]);
}

async function refresh() {
  try {
    state.data = await getJSON("/api/inbox");
    renderAll();
    beacon("/api/client-ready?page=inbox");
  } catch (e) {
    notice("could not load inbox: " + e.message, false);
  }
}

// ---- wiring ---------------------------------------------------------------
function typing(e) {
  const t = e.target;
  if (!t || !t.tagName) return false;
  return t.tagName === "INPUT" || t.tagName === "SELECT" || t.tagName === "TEXTAREA"
    || !!(t.closest && t.closest("button"));
}

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && typing(e)) { e.target.blur(); return; }
  if (typing(e) || e.ctrlKey || e.metaKey || e.altKey || state.tab !== "findings") return;
  if (e.key === "j") move(1);
  else if (e.key === "k") move(-1);
  else if (e.key === "Enter") { if (state.sel >= 0) select(state.sel); }
  else if (e.key === "/") { e.preventDefault(); $("filter").focus(); }
});

document.querySelectorAll("#tabs button").forEach((b) => {
  b.addEventListener("click", () => showTab(b.dataset.tab));
});
$("filter").addEventListener("input", renderFindings);
$("show-decided").addEventListener("change", renderFindings);
$("act-promote").addEventListener("click", () => act("promote"));
$("act-dismiss").addEventListener("click", () => act("dismiss"));
$("act-resolve").addEventListener("click", () => act("resolve"));
$("act-retry").addEventListener("click", () => {
  if (state.pending && !state.busy) submitDecision(state.pending);
});
$("act-reviewed").addEventListener("click", () => {
  state.review = null;
  showDecision("", null);
  notice("decide again: the new decision gets a new request key", true);
});

refresh();
