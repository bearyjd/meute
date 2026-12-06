"use strict";

if (document.body.dataset.managedEnabled === "yes") {
  const root = el("section");
  root.className = "run-progress";
  root.setAttribute("aria-label", "Managed runs");
  const heading = el("h2", "Managed runs");
  const signIn = el("form", null, "toolbar");
  const label = el("label", "Operator token ");
  const secret = el("input");
  secret.type = "password";
  secret.required = true;
  secret.autocomplete = "off";
  label.append(secret);
  const connect = el("button", "Connect");
  connect.type = "submit";
  signIn.append(label, connect);

  const controls = el("div");
  controls.hidden = true;
  const account = el("span");
  const disconnect = el("button", "Disconnect");
  disconnect.type = "button";
  const accountBar = el("div", null, "toolbar");
  accountBar.append(account, disconnect);
  const startForm = el("form", null, "toolbar");
  const selectionLabel = el("label", "Staged selection ID ");
  const selection = el("input");
  selection.required = true;
  selection.pattern = "[0-9a-f]{32}";
  selectionLabel.append(selection);
  const start = el("button", "Start managed run");
  start.type = "submit";
  startForm.append(selectionLabel, start);
  const runs = el("ul");
  controls.append(accountBar, startForm, runs);

  const notice = el("p");
  notice.setAttribute("role", "status");
  root.append(heading, signIn, controls, notice);
  $("run").prepend(root);

  let session = null;
  let busy = false;
  let reading = false;
  let last = null;
  let timer = null;
  const phases = {
    launching: "Starting", running: "Running", stopping: "Stop requested",
    stopped: "Stopped", finished: "Finished", unconfirmed: "Unconfirmed",
  };

  async function call(token, path, body) {
    const headers = { Authorization: "Bearer " + token };
    const options = { headers, credentials: "omit", cache: "no-store" };
    if (body) {
      headers["Content-Type"] = "application/json";
      options.method = "POST";
      options.body = JSON.stringify(body);
    }
    const response = await fetch("/api/v1/managed/" + path, options);
    const data = await response.json();
    if (!response.ok) throw new Error(data.message || "HTTP " + response.status);
    return data;
  }

  function render(rows, identity) {
    const next = JSON.stringify(rows);
    if (next === last) return;
    last = next;
    runs.replaceChildren();
    const held = rows.some((run) => run.fleet_hold);
    start.disabled = held;
    if (held) runs.append(el("li", "The fleet is held while a managed run is stopping or awaits reconciliation."));
    if (!rows.length) runs.append(el("li", "No managed runs yet."));
    for (const run of rows) {
      const item = el("li");
      const type = (run.origin === "scheduled" ? "Scheduled " : "Manual ") + run.slot;
      const state = run.reconciliation ? "Unconfirmed · reconciled" : (phases[run.phase] || run.phase);
      const outcome = run.phase === "finished" && run.exit_code ? " (exit " + run.exit_code + ")" : "";
      item.append(el("span", type + " · " + state + outcome + " "), el("code", run.id));
      if (run.reason) item.append(el("div", run.reason, "muted"));
      if (run.scratch_cleanup_pending) item.append(el("div", "Scratch cleanup pending", "muted"));
      if (run.can_stop && identity.scopes.includes("stop")) {
        const button = el("button", "Stop run");
        button.type = "button";
        button.setAttribute("aria-label", "Stop " + type + " run " + run.id);
        button.addEventListener("click", () => {
          if (busy || session !== identity) return;
          if (window.confirm("Stop " + type.toLowerCase() + " run " + run.id + "?")) {
            void submit("stop", "run_id", run.id);
          }
        });
        item.append(" ", button);
      }
      if (run.phase === "unconfirmed" && !run.reconciliation && identity.scopes.includes("reconcile")) {
        const button = el("button", "Reconcile run");
        button.type = "button";
        button.setAttribute("aria-label", "Reconcile " + type + " run " + run.id);
        button.addEventListener("click", () => {
          if (busy || session !== identity) return;
          if (window.confirm("Verify that run " + run.id + " has drained and release its hold?")) {
            void submit("reconcile", "run_id", run.id);
          }
        });
        item.append(" ", button);
      }
      runs.append(item);
    }
  }

  async function refresh() {
    if (!session || reading || busy) return;
    const identity = session;
    reading = true;
    try {
      const result = await call(identity.token, "runs");
      if (session === identity && !busy) render(result.runs, identity);
    } catch (err) {
      if (session === identity) notice.textContent = "Could not refresh managed runs. " + err.message;
    } finally {
      reading = false;
    }
  }

  async function submit(action, field, id) {
    const identity = session;
    if (!identity || busy) return;
    busy = true;
    try {
      const store = sessionStore();
      if (!store) throw new Error("Session storage is required to retry requests safely.");
      const entry = "meute-managed-key:" + JSON.stringify([identity.operator, action, id]);
      const key = store.getItem(entry) || crypto.randomUUID();
      store.setItem(entry, key);
      const result = await call(identity.token, action, { [field]: id, request_key: key });
      if (session === identity) {
        const state = result.reconciliation ? "Reconciled" : (phases[result.phase] || result.phase);
        notice.textContent = state + " · " + result.id;
      }
    } catch (err) {
      if (session === identity) notice.textContent = err.message + " You can retry the same action.";
    } finally {
      busy = false;
      void refresh();
    }
  }

  signIn.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (connect.disabled) return;
    connect.disabled = true;
    try {
      const token = secret.value.trim();
      const identity = await call(token, "session");
      if (!identity.scopes.includes("read")) throw new Error("Read permission is required for this view.");
      session = { ...identity, token };
      secret.value = "";
      account.textContent = identity.operator;
      notice.textContent = "";
      signIn.hidden = true;
      controls.hidden = false;
      startForm.hidden = !identity.scopes.includes("start");
      await refresh();
    } catch (err) {
      notice.textContent = err.message;
    } finally {
      connect.disabled = false;
    }
  });

  disconnect.addEventListener("click", () => {
    session = null;
    last = null;
    runs.replaceChildren();
    notice.textContent = "";
    controls.hidden = true;
    signIn.hidden = false;
  });

  startForm.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!busy && !start.disabled && window.confirm("Start this staged host run?")) {
      void submit("start", "selection_id", selection.value.trim());
    }
  });

  document.addEventListener("meute:tab", (event) => {
    if (event.detail === "run") {
      void refresh();
      if (timer === null) timer = setInterval(refresh, 2000);
    } else if (timer !== null) {
      clearInterval(timer);
      timer = null;
    }
  });
}
