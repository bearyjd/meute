"use strict";
// Repos tab: what meute works on, what it could work on, and how thinly it is spread.
// Switches only collect changes; nothing is written until Apply, which sends the revision
// the list was read at. Uses el(), $, runCall from app.js and run.js. All dynamic text goes
// in via textContent.
const REPOS_POLL_MS = 30000;
const REPOS_WAIT_MS = 2000;   // while GitHub is loading or a review runs
const reposUi = { data: null, picks: new Map(), specs: new Map(), filter: "all", query: "", busy: false,
  timer: null, seq: 0, shown: false, reviewing: null };

// PURE-BEGIN
// The rules here are the plugin's too (shared/scope.ts in meute-fleet-plugin), and fitScope is
// `meute repos fit` (lib/repos_cli.py): change them together.
function everyText(weeks) {
  if (weeks === null || weeks === undefined || !Number.isFinite(weeks)) return "never";
  const days = weeks * 7;
  if (days < 1.5) return "every day";
  if (days < 14) return "every " + Math.round(days) + " days";
  if (weeks < 9) return "every " + String(Math.round(weeks * 10) / 10) + " weeks";
  return "every " + Math.round(weeks / 4.345) + " months";
}

// In scope once the picked changes are applied? `picks` maps a row id to true or false.
function wanted(row, picks) { return picks.has(row.id) ? picks.get(row.id) : row.state === "on"; }

// How the fleet looks with `on` repos in scope. A timer fire runs one item, so more repos
// never cost more a week: they wait longer.
function projectScope(cap, on) {
  const runs = cap.runs_per_week;
  return {
    on: on,
    weeks: runs && on ? on / runs : null,
    cost: runs && on && cap.avg_cost !== null ? runs * cap.avg_cost : null,
  };
}

// The best-ranked repos that each get a run within `weeks`, as picks to make. Repos that were
// never added are left alone: adding one takes a sentence from a person.
function fitScope(rows, cap, weeks) {
  const picks = new Map();
  if (!cap.runs_per_week) return picks;
  const room = Math.max(1, Math.floor(cap.runs_per_week * weeks + 1e-9));
  const ranked = rows.filter((r) => r.state !== "new").sort((a, b) => a.rank - b.rank);
  ranked.forEach((r, i) => {
    const keep = i < room && r.ready;
    if (keep !== (r.state === "on")) picks.set(r.id, keep);
  });
  return picks;
}

// What it takes to keep every repo that is on and still reach that pace.
function runsNeeded(cap, on, weeks) {
  const need = Math.ceil(on / weeks);
  if (!cap.runs_per_week || need <= cap.runs_per_week) return null;
  return { runs: need, cost: cap.avg_cost === null ? null : need * cap.avg_cost,
    affordable: cap.affordable_per_week === null || need <= cap.affordable_per_week };
}

const REPO_FILTERS = [["all", "All"], ["on", "In scope"], ["off", "Off"], ["new", "Not added"]];

function filterRepos(rows, filter, query) {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  const order = { on: 0, off: 1, new: 2 };
  return rows.filter((r) => (filter === "all" || r.state === filter)
      && words.every((w) => (r.name + " " + (r.github || "") + " " + (r.description || "")).toLowerCase().includes(w)))
    .sort((a, b) => order[a.state] - order[b.state] || a.name.toLowerCase().localeCompare(b.name.toLowerCase()));
}

// The picks as one request, or the row that still needs its one-line description.
function scopeRequest(data, picks, specs) {
  const body = { expect: data.revision, enable: [], disable: [], add: [] };
  let missing = null;
  data.repos.forEach((r) => {
    if (!picks.has(r.id) || picks.get(r.id) === (r.state === "on")) return;
    if (r.state !== "new") { body[picks.get(r.id) ? "enable" : "disable"].push(r.name); return; }
    const spec = (specs.has(r.id) ? specs.get(r.id) : r.description || "").trim();
    if (!spec && !missing) missing = r;
    body.add.push({ id: r.id, spec: spec });
  });
  return { body: body, missing: missing, count: body.enable.length + body.disable.length + body.add.length };
}

// Which text a person typed that names a GitHub repo nobody listed: owner/name, or its URL.
function githubName(query) {
  const m = /^(?:https:\/\/github\.com\/)?([A-Za-z0-9][A-Za-z0-9_-]*\/[A-Za-z0-9._-]+?)(?:\.git)?\/?$/.exec(query.trim());
  return m ? m[1] : null;
}

function limitText(cap) {
  const could = cap.affordable_per_week;
  if (cap.limited_by === "no-timers") return "No timer is installed on this host, so nothing runs by itself (meute install-timers).";
  if (cap.limited_by === "unknown") return "The timer schedule could not be read, so the pace is unknown.";
  if (cap.limited_by === "budget") return "The weekly ceiling is the limit: the timers fire more often than it can pay for.";
  if (could === null) return "The timers are the limit: one repo per fire.";
  return "The timers are the limit, not the budget: the ceiling would pay for about " + Math.floor(could) + " runs a week.";
}
// PURE-END

function agoText(iso) {
  const at = Date.parse(iso || "");
  if (Number.isNaN(at)) return "never";
  const days = Math.floor((Date.now() - at) / 86400000);
  return days < 1 ? "today" : days === 1 ? "yesterday" : days < 60 ? days + " days ago" : Math.round(days / 30.4) + " months ago";
}

function reposNotice(text, ok) {
  const n = $("repos-notice");
  n.textContent = text;
  n.className = ok ? "ok" : "err";
}

function button(text, cls, onClick) {
  const b = el("button", text, cls);
  b.type = "button";
  b.addEventListener("click", onClick);
  return b;
}

function buildRepos() {
  const root = $("repos");
  if (root.firstChild) return;
  const hero = el("div", null, "cap");
  hero.id = "repos-cap";
  const search = el("input");
  search.type = "search";
  search.id = "repos-search";
  search.placeholder = "find a repo, or paste owner/name from GitHub";
  search.autocomplete = "off";
  search.setAttribute("aria-label", "Find a repo");
  search.addEventListener("input", () => { reposUi.query = search.value; renderRows(); });
  const tabs = el("div", null, "seg");
  tabs.id = "repos-filters";
  tabs.setAttribute("role", "group");
  tabs.setAttribute("aria-label", "Show");
  const bar = el("div", null, "toolbar repos-bar");
  bar.append(search, tabs);
  const note = el("div");
  note.id = "repos-notice";
  note.setAttribute("role", "status");
  const list = el("div", null, "repo-list");
  list.id = "repos-list";
  const tray = el("div", null, "tray");
  tray.id = "repos-tray";
  tray.hidden = true;
  tray.setAttribute("role", "region");
  tray.setAttribute("aria-label", "Changes not applied yet");
  root.append(hero, bar, note, list, tray);
}

function stat(value, label, cls) {
  const box = el("div", null, "stat");
  box.append(el("strong", value, cls), el("span", label, "muted"));
  return box;
}

function plannedOn() { return reposUi.data.repos.filter((r) => wanted(r, reposUi.picks)).length; }

function renderCapacity() {
  const cap = reposUi.data.capacity, box = $("repos-cap");
  const now = projectScope(cap, plannedOn());
  const stats = el("div", null, "stats");
  stats.append(stat(String(now.on), "repos in scope"),
    stat(everyText(now.weeks), "each repo gets a run"),
    stat(cap.runs_per_week === null ? "?" : String(Math.round(cap.runs_per_week * 10) / 10), "runs a week"),
    stat(now.cost === null ? "?" : "$" + now.cost.toFixed(2), cap.ceiling.kind === "cost"
      ? "a week, of $" + cap.ceiling.value : "a week, estimated"));
  box.replaceChildren(stats, el("p", limitText(cap), "muted"));
  if (!cap.host.ok) box.appendChild(el("p", "This host is busy or low on disk right now: a run started now would be skipped.", "warn"));
  if (cap.held_until) box.appendChild(el("p", "The fleet is paused until " + new Date(cap.held_until).toLocaleString() + ".", "warn"));
  if (cap.runs_per_week) {
    const row = el("div", null, "fit");
    row.appendChild(el("span", "Fit the scope so each repo gets a run every"));
    [1, 2, 4, 8].forEach((weeks) => {
      row.appendChild(button(weeks === 1 ? "week" : weeks + " weeks", null, () => {
        const kept = Array.from(reposUi.picks).filter(([id]) => /^(new|gh):/.test(id));
        reposUi.picks = new Map([...fitScope(reposUi.data.repos, cap, weeks), ...kept]);
        const on = reposUi.data.repos.filter((r) => r.state === "on").length;
        const more = runsNeeded(cap, on, weeks);
        reposNotice(more
          ? "Kept the most recently active repos. To keep all " + on + " at that pace instead, "
            + more.runs + " runs a week are needed" + (more.cost === null ? "" : ", about $" + more.cost.toFixed(2))
            + (more.affordable ? ", which the ceiling allows" : ", which is over the ceiling")
            + ": raise policy.daily_calendar and run meute install-timers."
          : "Every configured repo fits at that pace.", true);
        renderRepos();
      }));
    });
    box.appendChild(row);
  }
}

function renderFilters() {
  const rows = reposUi.data.repos;
  $("repos-filters").replaceChildren(...REPO_FILTERS.map(([id, label]) => {
    const n = id === "all" ? rows.length : rows.filter((r) => r.state === id).length;
    const b = button(label + " " + n, reposUi.filter === id ? "active" : null, () => {
      reposUi.filter = id;
      renderFilters();
      renderRows();
    });
    b.setAttribute("aria-pressed", String(reposUi.filter === id));
    return b;
  }));
}

function reviewControl(r) {
  const box = el("div", null, "repo-review");
  const running = reposUi.data.running;
  if (reposUi.reviewing === r.id || (running && r.state !== "new" && running.split("/")[0] === r.name)) {
    box.appendChild(el("span", "Reviewing...", "badge state-running"));
    return box;
  }
  if (!r.reviews.length || !r.ready) return box;
  const pick = el("select");
  pick.setAttribute("aria-label", "Report to run on " + r.name);
  r.reviews.forEach((t) => { const o = el("option", t); o.value = t; pick.appendChild(o); });
  const go = button("Review now", null, () => reviewRepo(r, pick.value));
  go.disabled = reposUi.busy || running !== null || !!reposUi.reviewing;
  go.title = running !== null ? "Another run is in progress"
    : r.state === "new" ? "Runs one report now. The repo is added switched off, so nothing is scheduled." : "Runs one read-only report now";
  box.append(pick, go);
  return box;
}

function repoRow(r) {
  const on = wanted(r, reposUi.picks), changed = on !== (r.state === "on");
  const row = el("div", null, "repo" + (on ? " is-on" : "") + (changed ? " is-changed" : ""));
  const sw = el("input", null, "switch");
  sw.type = "checkbox";
  sw.checked = on;
  sw.dataset.repo = r.id;
  sw.disabled = reposUi.busy || !reposUi.data.writable;
  sw.setAttribute("role", "switch");
  sw.setAttribute("aria-label", r.name + " in scope");
  sw.addEventListener("change", () => {
    if (sw.checked === (r.state === "on")) reposUi.picks.delete(r.id); else reposUi.picks.set(r.id, sw.checked);
    renderRepos();
    const again = Array.from(document.querySelectorAll("#repos-list .switch")).find((n) => n.dataset.repo === r.id);
    if (again) again.focus();
  });
  const main = el("div", null, "repo-main");
  const title = el("div", null, "repo-title");
  title.appendChild(el("strong", r.name));
  if (r.private !== null) title.appendChild(el("span", r.private ? "private" : "public", "tag"));
  if (r.source !== "local") title.appendChild(el("span", "GitHub, no checkout needed", "tag"));
  if (!r.ready) title.appendChild(el("span", "checkout missing", "tag bad"));
  if (r.path) title.title = r.path;
  const facts = r.state === "new" ? [r.github || r.path, r.activity ? "active " + agoText(r.activity) : null]
    : [r.github, "last run " + agoText(r.last_run), r.activity ? "active " + agoText(r.activity) : null,
      r.avg_cost === null ? null : "$" + r.avg_cost.toFixed(2) + " a run"];
  main.append(title, el("div", facts.filter(Boolean).join("  ·  "), "muted"));
  if (r.state === "new" && !on && r.description) main.appendChild(el("div", r.description, "muted"));
  if (r.state === "new" && on) {
    const spec = el("input", null, "spec");
    spec.type = "text";
    spec.maxLength = 200;
    spec.placeholder = "One line on what it is (goes into every prompt)";
    spec.setAttribute("aria-label", "What " + r.name + " is");
    spec.value = reposUi.specs.has(r.id) ? reposUi.specs.get(r.id) : r.description || "";
    spec.addEventListener("input", () => { reposUi.specs.set(r.id, spec.value); renderTray(); });
    main.appendChild(spec);
  }
  row.append(sw, main, reviewControl(r));
  return row;
}

function renderRows() {
  const d = reposUi.data, list = $("repos-list");
  const rows = filterRepos(d.repos, reposUi.filter, reposUi.query);
  list.replaceChildren(...rows.map(repoRow));
  const typed = githubName(reposUi.query);
  if (typed && d.github.account && !d.repos.some((r) => (r.github || "").toLowerCase() === typed.toLowerCase())) {
    const row = el("div", null, "repo");
    const main = el("div", null, "repo-main");
    const spec = el("input", null, "spec");
    spec.type = "text";
    spec.maxLength = 200;
    spec.placeholder = "One line on what it is";
    spec.setAttribute("aria-label", "What " + typed + " is");
    main.append(el("strong", typed), el("div", "on GitHub, not in your list", "muted"), spec);
    const box = el("div", null, "repo-review");
    const go = (enabled) => () => {
      if (!spec.value.trim()) { spec.focus(); reposNotice("Say in one line what " + typed + " is first.", false); return; }
      addTyped(typed, spec.value.trim(), enabled);
    };
    box.append(button("Add to scope", null, go(true)), button("Review once", null, go(false)));
    row.append(main, box);
    list.prepend(row);
  } else if (!rows.length) {
    list.appendChild(el("p", "No repo matches.", "muted"));
  }
  const gh = d.github;
  const text = !gh.account ? "GitHub repos are not listed: start meute web with --gh-account <login>, or set scan.account in the manifest."
    : gh.loading ? "Loading " + gh.account + "'s GitHub repos..."
      : gh.error || (gh.partial ? "The GitHub list is incomplete: some sources could not be read." : "");
  if (text) list.appendChild(el("p", text, gh.error ? "err-text" : "muted"));
}

function renderTray() {
  const tray = $("repos-tray"), d = reposUi.data;
  const req = scopeRequest(d, reposUi.picks, reposUi.specs);
  tray.hidden = req.count === 0;
  document.body.classList.toggle("has-tray", !tray.hidden && reposUi.shown);
  if (!req.count) { tray.replaceChildren(); return; }
  const before = projectScope(d.capacity, d.repos.filter((r) => r.state === "on").length);
  const after = projectScope(d.capacity, plannedOn());
  const parts = [];
  if (req.body.enable.length + req.body.add.length) parts.push("+" + (req.body.enable.length + req.body.add.length));
  if (req.body.disable.length) parts.push("-" + req.body.disable.length);
  const text = el("div", null, "tray-text");
  text.append(el("strong", parts.join("  ") + (req.count === 1 ? " repo" : " repos")),
    el("span", "each repo gets a run " + (everyText(before.weeks) === everyText(after.weeks) ? everyText(after.weeks) + ", as now"
      : everyText(before.weeks) + " \u2192 " + everyText(after.weeks)), "muted"));
  if (req.missing) text.appendChild(el("span", "say what " + req.missing.name + " is to continue", "warn"));
  const apply = button(reposUi.busy ? "Applying..." : "Apply", "primary", applyScope);
  apply.id = "repos-apply";
  apply.disabled = reposUi.busy || !!req.missing;
  const drop = button("Discard", null, () => { reposUi.picks.clear(); reposUi.specs.clear(); reposNotice("", true); renderRepos(); });
  drop.disabled = reposUi.busy;
  tray.replaceChildren(text, drop, apply);
}

function renderRepos() {
  if (!reposUi.data) return;
  renderCapacity();
  renderFilters();
  renderRows();
  renderTray();
}

// Someone is typing or choosing in the list: a poll must not replace the field under them.
function editingRepos() {
  const a = document.activeElement;
  return !!a && $("repos-list").contains(a) && (a.tagName === "SELECT" || a.type === "text");
}

async function loadRepos() {
  clearTimeout(reposUi.timer);
  const mine = ++reposUi.seq;
  let failed = false;
  try {
    const data = await runCall("GET", "/api/repos");
    if (mine !== reposUi.seq) return;
    const known = new Set(data.repos.map((r) => r.id));
    // GitHub rows vanish while that list reloads; their picks wait for it.
    if (!data.github.loading) Array.from(reposUi.picks.keys()).forEach((id) => { if (!known.has(id)) reposUi.picks.delete(id); });
    if (!reposUi.data) reposNotice("", true);
    reposUi.data = data;
    if (editingRepos()) { renderCapacity(); renderFilters(); renderTray(); } else renderRepos();
    if (!data.writable) reposNotice("Read-only: create repos.local.yaml on the host to change the scope.", false);
  } catch (e) {
    if (mine !== reposUi.seq) return;
    failed = true;
    reposNotice(e.message, false);
  }
  if (!reposUi.shown) return;
  const d = reposUi.data;
  const soon = !failed && d && (d.github.loading || d.running);
  reposUi.timer = setTimeout(loadRepos, soon ? REPOS_WAIT_MS : REPOS_POLL_MS);
}

async function changeRepos(work) {
  if (reposUi.busy) return;
  reposUi.busy = true;
  renderRepos();
  let after = null;
  try { after = await work(); } catch (e) { reposNotice(e.message, false); }
  if (document.activeElement) document.activeElement.blur();
  // Shut until the fresh list is in: the old one would contradict what was just saved.
  await loadRepos();
  reposUi.busy = false;
  reposUi.reviewing = null;
  if (after) after();
  renderRepos();
}

function applyScope() {
  const req = scopeRequest(reposUi.data, reposUi.picks, reposUi.specs);
  if (!req.count || req.missing) return;
  changeRepos(async () => {
    const done = await runCall("POST", "/api/repos", req.body);
    return () => {
      reposUi.picks.clear();
      reposUi.specs.clear();
      reposNotice(done.changed ? "Saved: " + (done.enabled.length + done.added.length) + " switched on, "
        + done.disabled.length + " switched off. It counts from the next run." : "Nothing had to change.", true);
    };
  });
}

async function startReview(name, task) {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  await runCall("POST", "/api/repos/review", { name: name, task: task, request_key: newRequestKey(bytes) });
  reposNotice("Started " + task + " on " + name + ". Its findings appear in the Findings tab when it ends.", true);
}

function reviewRepo(r, task) {
  const where = r.source === "local" ? "" : "\nmeute first downloads it from GitHub.";
  if (!confirm("Run " + task + " on " + r.name + " now?\nIts code is sent to the model provider." + where)) return;
  if (r.state === "new" && !(r.description || "").trim()) {
    reposUi.picks.set(r.id, true);
    renderRepos();
    reposNotice("Say in one line what " + r.name + " is, then Apply; after that it can be reviewed.", false);
    return;
  }
  reposUi.reviewing = r.id;
  changeRepos(async () => {
    let name = r.name;
    if (r.state === "new") {
      const done = await runCall("POST", "/api/repos",
        { expect: reposUi.data.revision, add: [{ id: r.id, spec: r.description.trim(), enabled: false }] });
      name = done.added[0];
    }
    await startReview(name, task);
  });
}

function addTyped(github, spec, enabled) {
  if (!enabled && !confirm("Run " + reposUi.data.review_tasks[0] + " on " + github
    + " now?\nmeute first downloads it from GitHub, and its code is sent to the model provider.")) return;
  changeRepos(async () => {
    const done = await runCall("POST", "/api/repos",
      { expect: reposUi.data.revision, add: [{ github: github, spec: spec, enabled: enabled }] });
    $("repos-search").value = reposUi.query = "";
    if (enabled) reposNotice("Added " + done.added[0] + " to the scope.", true);
    else await startReview(done.added[0], reposUi.data.review_tasks[0]);
  });
}

document.addEventListener("meute:tab", (e) => {
  reposUi.shown = e.detail === "repos";
  clearTimeout(reposUi.timer);
  if (reposUi.shown) { buildRepos(); if (!reposUi.data) reposNotice("Reading your repos...", true); loadRepos(); }
  document.body.classList.toggle("has-tray", reposUi.shown && !!$("repos-tray") && !$("repos-tray").hidden);
});
