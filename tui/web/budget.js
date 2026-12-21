"use strict";
// Run tab budget line: read-only. One GET, and no write route behind it. Loads after
// run.js (runCall, runUi, $, el) and adds its own #run-budget line to the Run tab. All
// text goes in via textContent. Failure leaves the line empty.
const BUDGET_REFRESH_MS = 30000;
const budgetUi = { data: null, at: 0, code: null, timer: null };

// PURE-BEGIN
// The weekday of a "YYYY-MM-DDTHH:MM..." stamp, in the stamp's own calendar (the host's
// local time as the server wrote it): English names, so the line reads the same everywhere.
const WEEKDAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
function resetDay(stamp) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(typeof stamp === "string" ? stamp : "");
  if (!m) return "";
  return WEEKDAYS[new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3]))).getUTCDay()];
}

// The read-only budget line of the Run tab. `b` is /api/budget (null when unavailable);
// `stoppedCode` is the run's stopped_code. A run that stopped on the weekly ceiling says
// so, whatever the figures are; figures are the host's own estimate, never an invoice.
function budgetLine(b, stoppedCode) {
  const day = b ? resetDay(b.resets_at) : "";
  if (stoppedCode === "weekly-budget") {
    return "weekly budget spent" + (day ? ", resets " + day : "");
  }
  if (!b || !b.effective) return "";
  const e = b.effective;
  const spent = "$" + b.spent + " spent";
  let text;
  if (e.kind === "cost") {
    text = "weekly ceiling $" + e.value + ", " + spent
      + (b.remaining != null ? ", $" + b.remaining + " left" : "");
  } else if (e.kind === "runs") {
    text = "weekly ceiling " + e.value + " runs, " + spent;
  } else {
    text = "no weekly ceiling set, " + spent;
  }
  if (day) text += ", resets " + day;
  if (Array.isArray(b.override) && b.override.length) text += " (an override is in force)";
  if (b.codex) text += " · Codex launches " + (b.codex.used ?? "unavailable") + "/" + b.codex.limit;
  return text + " - own estimate, not an invoice";
}
// PURE-END

function renderBudget() {
  const line = $("run-budget");
  if (line) line.textContent = budgetLine(budgetUi.data, budgetUi.code);
}

// Read-only: one GET, no write route behind this line. Failure leaves the line empty.
async function refreshBudget() {
  budgetUi.at = Date.now();
  try {
    budgetUi.data = await runCall("GET", "/api/budget");
  } catch (e) {
    budgetUi.data = null;
  }
  renderBudget();
}

// Follows the run status run.js already polls (runUi.status): refetch when the stop code
// changes, else every 30 s; the line is redrawn on every tick.
function budgetTick() {
  const st = runUi.status || {};
  const code = st.stopped_code || null;
  if (code !== budgetUi.code) { budgetUi.code = code; refreshBudget(); }
  else if (Date.now() - budgetUi.at >= BUDGET_REFRESH_MS) refreshBudget();
  else renderBudget();
}

function ensureBudgetLine() {
  if ($("run-budget")) return;
  const line = el("p", "", "muted");
  line.id = "run-budget";
  $("run").insertBefore(line, $("run-notice"));
}

ensureBudgetLine();
document.addEventListener("meute:tab", (e) => {
  if (e.detail === "run") {
    budgetTick();
    if (budgetUi.timer === null) budgetUi.timer = setInterval(budgetTick, 2000);
  } else if (budgetUi.timer !== null) {
    clearInterval(budgetUi.timer);
    budgetUi.timer = null;
  }
});
