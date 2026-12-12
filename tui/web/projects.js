"use strict";
// Run tab: the pinned GitHub account's repos, each ticking its local checkout(s).
// Loads after run.js and uses its el(), $, runCall, runUi and syncButtons.
const ghUi = { repos: [], seq: 0 };
const GH_POLL_MS = 1000;
const GH_POLL_MAX = 600;  // ten minutes: a newer scan can wait for a lookup slot

// One entry per local checkout of each ticked GitHub repo (a repo cloned twice
// gives two paths); a repo with no checkout has nothing to stage.
function githubEntries() {
  const ticked = Array.from(document.querySelectorAll("#run-gh-list input[type=checkbox]"))
    .map((b) => b.checked);
  const out = [];
  ghUi.repos.forEach((r, i) => {
    r.paths.forEach((path) => out.push({ path: path, repo: r.name, gh: ticked[i] ? r.name : undefined, checked: !!ticked[i] }));
  });
  return out;
}

const rowKey = (r) => r.name + "\n" + r.paths.join("\n");

// A new plan scan: nothing shown for the old one may stay ticked, and an
// in-flight list response for the old scan is dropped.
function resetProjects() {
  ghUi.seq += 1;
  ghUi.repos = [];
  const box = $("run-gh-list");
  if (box) box.replaceChildren();
}

function renderProjects(proj) {
  const box = $("run-gh-list");
  // A poll rebuilds the rows; what was ticked by hand stays as it was.
  const was = new Map();
  Array.from(box.querySelectorAll("input[type=checkbox]")).forEach((b, i) => {
    const r = ghUi.repos[i];  // only a row that could be ticked carries a choice, per its paths
    if (r && !b.disabled) was.set(rowKey(r), b.checked);
  });
  box.replaceChildren();
  ghUi.repos = [];
  if (!proj || !proj.enabled) {
    box.appendChild(el("p", "GitHub repos are not listed: start the server with --gh-account <login> "
      + "(meute web --gh-account <login>).", "muted"));
    return;
  }
  if (proj.error) box.appendChild(el("p", proj.error, "err"));
  ghUi.repos = proj.repos || [];
  const note = proj.loading ? "loading..." : ghUi.repos.length + " repos";
  const head = el("h3", "GitHub: " + (proj.account || "?") + " (" + note + ")");
  head.setAttribute("title", "The account's own and organisation repos, without forks or archived "
    + "ones. A repo is stageable only when the last plan scan found a checkout of it.");
  box.appendChild(head);
  if ((proj.partial || []).length) {
    const p = el("p", "list incomplete: " + proj.partial.length + " source(s) could not be read", "muted");
    p.setAttribute("title", proj.partial.join("\n"));
    box.appendChild(p);
  }
  ghUi.repos.forEach((r) => {
    const cb = el("input");
    cb.type = "checkbox";
    cb.disabled = !r.paths.length;
    cb.checked = !cb.disabled && (was.has(rowKey(r)) ? was.get(rowKey(r)) : runUi.allOn);
    cb.addEventListener("change", syncButtons);
    const lab = el("label", null, "plan-repo");
    lab.append(cb, el("strong", r.name), el("span", " " + (r.private ? "private" : "public")
      + (r.paths.length ? "" : " - no checkout in the last plan scan"), "muted"));
    box.appendChild(el("div", null, "plan-group")).appendChild(lab);
  });
  syncButtons();
}

// Polls while the server builds the list; a newer call supersedes an older one.
async function loadProjects() {
  const mine = ++ghUi.seq;
  for (let n = 0; n < GH_POLL_MAX; n++) {
    let proj;
    try { proj = await runCall("GET", "/api/projects"); }
    catch (e) { proj = { enabled: true, error: "GitHub list failed: " + e.message }; }
    if (mine !== ghUi.seq) return;
    renderProjects(proj);
    if (!proj.loading) return;
    await new Promise((resolve) => setTimeout(resolve, GH_POLL_MS));
  }
  if (mine === ghUi.seq) {
    renderProjects({ enabled: true, error: "the GitHub list is still loading: run Plan again to retry" });
  }
}
