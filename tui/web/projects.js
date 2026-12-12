"use strict";
// Run tab: the pinned GitHub account's repos, each ticking its local checkout(s).
// Loads after run.js and uses its el(), $, runCall, runUi and syncButtons.
// The pinned account's GitHub repos, each ticking its local checkout(s).
function renderProjects(proj) {
  const box = $("run-gh-list");
  box.replaceChildren();
  runUi.ghRepos = [];
  if (!proj || !proj.enabled) {
    box.appendChild(el("p", "GitHub repos are not listed: start the server with --gh-account <login> "
      + "(meute web --gh-account <login>).", "muted"));
    return;
  }
  if (proj.error) { box.appendChild(el("p", proj.error, "err")); return; }
  runUi.ghRepos = proj.repos;
  box.appendChild(el("h3", "GitHub: " + proj.account + " (" + proj.repos.length + " repos)"));
  if (proj.partial.length) {
    const p = el("p", "list incomplete: " + proj.partial.length + " source(s) could not be read", "muted");
    p.setAttribute("title", proj.partial.join("\n"));
    box.appendChild(p);
  }
  proj.repos.forEach((r) => {
    const cb = el("input");
    cb.type = "checkbox";
    cb.disabled = !r.paths.length;
    cb.addEventListener("change", syncButtons);
    const lab = el("label", null, "plan-repo");
    lab.append(cb, el("strong", r.name), el("span", " " + (r.private ? "private" : "public")
      + (r.paths.length ? "" : " - not cloned here, nothing to stage"), "muted"));
    box.appendChild(el("div", null, "plan-group")).appendChild(lab);
  });
  syncButtons();
}

async function loadProjects() {
  try { renderProjects(await runCall("GET", "/api/projects")); }
  catch (e) { renderProjects({ enabled: true, error: "GitHub list failed: " + e.message }); }
}
