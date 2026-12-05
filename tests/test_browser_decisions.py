"""Real-browser coverage of durable Resolve/Dismiss (roadmap 3.1b).

The real page (index.html + app.js) runs in a headless firefox/chromium against
a real server over a fixture MEUTE_ROOT with real receipt storage. A small
driver script, added to a copy of the page for the test only, clicks through
one scenario and reports each step to a test-only route. Skipped (visibly)
when no headless browser is installed, as test_browser_smoke.py is.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from decisions_helpers import REPORT_A  # noqa: E402
from test_browser_smoke import browser_cmd, find_browser  # noqa: E402
from webtest_helpers import DecisionWebTestCase, webserver  # noqa: E402

import decisions  # noqa: E402

WAIT = 90

DRIVER_COMMON = r"""
"use strict";
(() => {
// api() is app.js's fetch, which adds X-Meute-Token: every route but / and
// /static/ refuses a request without it (#90 D: there is no cookie).
const log = (m) => api("/api/test-log?msg=" + encodeURIComponent(m));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const q = (id) => document.getElementById(id);
async function until(fn, what) {
  for (let i = 0; i < 600; i++) {
    const v = fn();
    if (v) return v;
    await sleep(50);
  }
  throw new Error("timed out waiting for " + what);
}
const rowOf = (title) => Array.from(document.querySelectorAll("#findings-table tbody tr"))
  .find((tr) => tr.children[2] && tr.children[2].textContent === title);
async function open(title) {
  // The fixture's older report is superseded by its newer one: list every row.
  await until(() => document.querySelectorAll("#findings-table tbody tr").length, "the inbox");
  q("show-decided").checked = true;
  q("show-decided").dispatchEvent(new Event("change"));
  (await until(() => rowOf(title), "row " + title)).click();
  await until(() => !q("panel").hidden && q("panel-body").textContent.startsWith("evidence of"),
    "evidence of " + title);
}
async function scenario() {
__SCENARIO__
}
scenario().then(() => log("done"), (e) => log("fail:" + e.message + " | notice=" + q("notice").textContent
  + " | rows=" + document.querySelectorAll("#findings-table tbody tr").length));
})();
"""

LOST_REPLY = r"""
  await open("One");
  q("resolve-message").value = "fixed in the browser";
  q("act-resolve").click();
  await until(() => !q("act-retry").hidden, "the Retry offer");
  await log("retry-offered:" + q("decision-text").textContent);
  // A second Resolve click must not mint a new key while one is unconfirmed.
  q("act-resolve").click();
  await sleep(300);
  q("act-retry").click();
  await until(() => q("decision-text").textContent.startsWith("receipt "), "the receipt");
  await log("receipt:" + q("decision-text").textContent);
"""

STALE = r"""
  await open("One");
  const r = await api("/api/test-bump");  // someone else decides the finding meanwhile
  if (!r.ok) throw new Error("bump failed");
  q("resolve-message").value = "fixed in the browser";
  q("act-resolve").click();
  await until(() => !q("act-reviewed").hidden, "the review prompt");
  await log("stale:" + q("decision-text").textContent);
  // Until the operator confirms the review, no new decision is sent.
  q("resolve-message").value = "fixed in the browser";
  q("act-resolve").click();
  await sleep(300);
  await log("blocked:" + q("notice").textContent);
  q("act-reviewed").click();
  q("resolve-message").value = "fixed after review";
  q("act-resolve").click();
  await until(() => q("decision-text").textContent.startsWith("receipt "), "the receipt");
  await log("receipt:" + q("decision-text").textContent);
"""

# #90 D: the token reaches the page once, from the startup link. After a reload
# (GET / without ?t=, so the served page holds no token) the page must still
# read the inbox and a finding with the copy app.js kept in sessionStorage.
RELOAD = r"""
  const meta = () => document.querySelector('meta[name="meute-token"]').content.length;
  await open("One");
  if (!sessionStorage.getItem("meute-test-reloaded")) {
    await log("first:search=" + location.search + " meta=" + (meta() > 0) + " token=" + (TOKEN.length > 0));
    sessionStorage.setItem("meute-test-reloaded", "1");
    location.reload();
    await new Promise(() => {});  // this page is going away
  }
  await log("reloaded:search=" + location.search + " meta=" + meta() + " token=" + (TOKEN.length > 0)
    + " notice=" + q("notice").textContent);
"""


class DriverScripts(unittest.TestCase):
    """Runs without a browser: the page sends its token only through api()."""

    def test_driver_requests_carry_the_token(self):
        for name, js in (("common", DRIVER_COMMON), ("lost reply", LOST_REPLY), ("stale", STALE),
                         ("reload", RELOAD)):
            self.assertNotIn("fetch(", js, name)
        self.assertIn('api("/api/test-log', DRIVER_COMMON)
        self.assertIn('api("/api/test-bump")', STALE)


class BrowserDecisions(DecisionWebTestCase):
    def setUp(self):
        self.browser = find_browser()
        if not self.browser[1]:
            self.skipTest("SKIPPED: no firefox/chromium on PATH; real-browser decision tests not run")
        self.log = []
        web = tempfile.mkdtemp(prefix="meute-web-")
        self.addCleanup(shutil.rmtree, web, True)
        self.web = os.path.join(web, "web")
        shutil.copytree(webserver.WEB_DIR, self.web)
        index = os.path.join(self.web, "index.html")
        with open(index, encoding="utf-8") as f:
            page = f.read()
        with open(index, "w", encoding="utf-8") as f:
            f.write(page.replace("</body>", '<script src="/static/driver.js" defer></script>\n</body>'))
        for p in (patch.object(webserver, "WEB_DIR", self.web),
                  patch.dict(webserver.STATIC_TYPES, {"driver.js": "text/javascript; charset=utf-8"}),
                  patch.dict(webserver.ROUTES, {("GET", "/api/test-log"): self._test_log,
                                                ("GET", "/api/test-bump"): self._test_bump})):
            p.start()
            self.addCleanup(p.stop)
        super().setUp()

    def _test_log(self, h, query):
        self.log.append(query.get("msg", [""])[0])
        h.send_json(200, {"ok": True})

    def _test_bump(self, h, query):
        code, body = decisions.run_decide(self.meute_root, "dismiss", "someone-else", "bump-key-1",
                                          REPORT_A, "1", "", "", "other",
                                          self.fx.revision(REPORT_A, 1))
        self.bumped = body["receipt"]["after_revision"] if code == 0 else None
        h.send_json(200 if code == 0 else 500, body)

    def drive(self, scenario):
        with open(os.path.join(self.web, "driver.js"), "w", encoding="utf-8") as f:
            f.write(DRIVER_COMMON.replace("__SCENARIO__", scenario))
        name, path = self.browser
        profile = tempfile.mkdtemp(prefix="meute-browser-")
        self.addCleanup(shutil.rmtree, profile, True)
        proc = subprocess.Popen(
            browser_cmd(name, path, profile, f"http://127.0.0.1:{self.port}/?t={self.token}"),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(self._kill, proc)
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            if any(m == "done" or m.startswith("fail:") for m in self.log):
                break
            time.sleep(0.2)
        errors = [d for k, d in self.server.client_events if k == "error"]
        self.assertEqual(errors, [])
        self.assertIn("done", self.log, f"browser={name}, driver log={self.log}")
        return self.log

    @staticmethod
    def _kill(proc):
        try:
            os.killpg(proc.pid, 9)
        except ProcessLookupError:
            pass
        proc.wait(10)

    def test_lost_reply_retry_resends_the_same_request_and_applies_once(self):
        self.drop_replies = 1
        log = self.drive(LOST_REPLY)
        self.assertTrue(any(m.startswith("retry-offered:not confirmed") for m in log), log)
        first, retry = self.posts  # the extra Resolve click sent nothing
        self.assertEqual(first, retry)
        self.assertRegex(first["request_key"], r"^web-[0-9a-f]{32}$")
        self.assertEqual((first["verb"], first["expected_revision"]), ("resolve", "r1:absent"))
        (s1, b1, dropped1), (s2, b2, dropped2) = self.replies
        self.assertEqual((s1, dropped1, s2, dropped2), (200, True, 200, False))
        self.assertEqual(b2["receipt"]["receipt_id"], b1["receipt"]["receipt_id"])
        self.assertTrue(b2["replayed"])
        self.assertIn(f"receipt:receipt {b1['receipt']['receipt_id']}", "\n".join(log))
        self.assertEqual(len(self.fx.rows_for(f"{REPORT_A}#1")), 1)
        self.assertEqual(len(self.fx.receipt_files()), 1)
        self.assertGreaterEqual(self.inbox.dump_calls, 2)  # load, then refresh after the receipt

    def test_reload_keeps_working_without_the_startup_link(self):
        log = self.drive(RELOAD)
        self.assertIn("first:search= meta=true token=true", log)  # ?t= already gone
        self.assertIn("reloaded:search= meta=0 token=true notice=", log)
        self.assertGreaterEqual(self.inbox.dump_calls, 2)  # the inbox, read before and after

    def test_stale_revision_requires_review_then_a_new_key(self):
        log = self.drive(STALE)
        stale, fresh = self.posts  # the blocked click sent nothing
        self.assertEqual([s for s, _, _ in self.replies], [409, 200])
        self.assertEqual(self.replies[0][1]["error"], "stale_revision")
        self.assertEqual(stale["expected_revision"], "r1:absent")
        self.assertNotEqual(fresh["request_key"], stale["request_key"])
        self.assertEqual(fresh["expected_revision"], self.bumped)
        self.assertEqual(fresh["message"], "fixed after review")
        self.assertTrue(any(m.startswith("stale:the finding changed") and self.bumped in m for m in log), log)
        self.assertTrue(any(m.startswith("blocked:this finding changed") for m in log), log)
        row, = self.fx.rows_for(f"{REPORT_A}#1")
        self.assertTrue(row.endswith(b"\tresolved: fixed after review"), row)
        operators = sorted(json.loads(p.read_text())["operator"] for p in self.fx.receipt_files())
        self.assertEqual(operators, ["someone-else", "web"])  # the bump, then one web decision


if __name__ == "__main__":
    unittest.main()
