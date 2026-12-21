"""The Run tab's read-only budget line: GET /api/budget, its cache, its auth, and the
guarantee that the browser has no way to write a budget (tui/webserver.py, tui/web/budget.js).
The controller is faked except in the last class, which runs the real read over a
throwaway checkout and proves nothing on disk changes."""
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from webtest_helpers import FakeRun, WebTestCase, node_pure, web_file, webserver  # noqa: E402

HAS_NODE = shutil.which("node") is not None
CommandError = webserver.managed_web.CommandError

# What lib/budget.py show-budget prints: invented figures only.
SHOWN = {"manifest": {"kind": "cost", "value": "7.00"}, "effective": {"kind": "cost", "value": "7.00"},
         "override": [], "week": "2026-51", "week_reset": None,
         "window_start": "2026-12-14T00:00", "resets_at": "2026-12-21T00:00",
         "spent_usd": 2.5, "spent": "2.50", "remaining_usd": 4.5, "remaining": "4.50"}


class BudgetEndpointTests(WebTestCase):
    run_factory = FakeRun

    def setUp(self):
        super().setUp()
        self.controller = MagicMock()
        self.controller.budget.return_value = dict(SHOWN)
        self.server.managed_controller = self.controller

    def get(self, **kw):
        resp, raw = self.request("GET", "/api/budget", **kw)
        return resp.status, json.loads(raw)

    def test_codex_usage_is_visible_when_configured(self):
        self.controller.budget.return_value = {**SHOWN, "codex": {"limit": 3, "used": 1}}
        self.assertEqual(self.get()[1]["codex"], {"limit": 3, "used": 1})

    def test_returns_only_the_figures_the_line_shows(self):
        status, body = self.get()
        self.assertEqual(status, 200)
        self.assertEqual(body["effective"], {"kind": "cost", "value": "7.00"})
        self.assertEqual((body["spent"], body["remaining"], body["resets_at"]), ("2.50", "4.50", "2026-12-21T00:00"))
        self.assertNotIn("manifest", body)
        self.assertNotIn("window_start", body)
        self.controller.budget.assert_called_once_with("show-budget")

    def test_needs_the_token_and_the_host(self):
        self.assertEqual(self.get(token=False)[0], 403)
        self.assertEqual(self.get(headers={"X-Meute-Token": "nope"})[0], 403)
        self.assertEqual(self.get(host="evil.example:80")[0], 403)
        self.assertEqual(self.get(headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.controller.budget.assert_not_called()

    def test_an_answer_is_reused_briefly_then_read_again(self):
        clock = [100.0]
        with patch.object(webserver.time, "monotonic", lambda: clock[0]):
            self.get()
            clock[0] += webserver.BUDGET_CACHE_SECONDS - 1
            self.get()
            self.assertEqual(self.controller.budget.call_count, 1)
            clock[0] += 2
            self.controller.budget.return_value = {**SHOWN, "spent": "3.00"}
            self.assertEqual(self.get()[1]["spent"], "3.00")
        self.assertEqual(self.controller.budget.call_count, 2)

    def test_a_failed_read_is_a_fixed_message_and_is_not_cached(self):
        self.controller.budget.side_effect = CommandError(503, "unavailable", "Managed run service unavailable")
        status, body = self.get()
        self.assertEqual((status, body["ok"], body["error"]), (503, False, "unavailable"))
        self.controller.budget.side_effect = None
        self.assertEqual(self.get()[0], 200)
        self.assertEqual(self.controller.budget.call_count, 2)

    def test_the_figures_are_never_logged(self):
        log = io.StringIO()
        with redirect_stderr(log):
            self.get()
            self.get()
        text = log.getvalue()
        for figure in ("7.00", "2.50", "4.50", "2026-12-21"):
            self.assertNotIn(figure, text)

    def test_there_is_no_write_route(self):
        self.assertNotIn(("POST", "/api/budget"), webserver.ROUTES)
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            resp, _ = self.request(method, "/api/budget", {"kind": "cost", "amount": "99"})
            self.assertIn(resp.status, (404, 501), method)
        self.controller.budget.assert_not_called()

    def test_the_page_loads_budget_js_and_serves_it(self):
        resp, raw = self.request("GET", f"/?t={self.token}")
        self.assertIn('<script src="/static/budget.js" defer>', raw.decode())
        resp, raw = self.request("GET", "/static/budget.js", token=False)
        self.assertEqual((resp.status, resp.getheader("Content-Type")), (200, "text/javascript; charset=utf-8"))

    def test_the_page_calls_nothing_that_writes_a_budget(self):
        js = web_file("budget.js")
        self.assertIn('runCall("GET", "/api/budget")', js)
        self.assertNotRegex(js, r'"(POST|PUT|PATCH|DELETE)",\s*"/api/budget')
        self.assertNotRegex(js, r"/api/budget[^;]*method")
        for name in ("app.js", "run.js", "managed.js", "projects.js"):
            self.assertNotIn("/budget", web_file(name))


class BudgetReadWritesNothingTests(unittest.TestCase):
    """The real read, over a throwaway checkout, through the real route."""

    def setUp(self):
        from test_budget import BASE
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        shutil.copytree(Path(__file__).resolve().parent.parent / "lib", self.root / "lib")
        (self.root / "tasks").mkdir()
        (self.root / "tasks" / "audit-security.md").write_text("audit\n")
        (self.root / "repos.local.yaml").write_text(BASE)
        (self.root / "state").mkdir()
        patcher = patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("MEUTE_MANIFEST", None)

    def snapshot(self):
        return {str(p.relative_to(self.root)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(self.root.rglob("*")) if p.is_file() and "__pycache__" not in p.parts}

    @unittest.skipUnless(subprocess.run(["/usr/bin/python3", "-c", "import yaml"],
                                        capture_output=True).returncode == 0, "no system PyYAML")
    def test_reading_and_every_attempt_to_write_leave_the_disk_alone(self):
        server, token = webserver.make_server("127.0.0.1", 0, root=str(self.root), run_mod=FakeRun())
        self.addCleanup(server.server_close)
        import threading
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)

        import http.client

        def call(method, body=None):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            data = json.dumps(body).encode() if body is not None else None
            headers = {"Host": f"127.0.0.1:{server.server_port}", "X-Meute-Token": token}
            if data is not None:
                headers.update({"Content-Type": "application/json", "Content-Length": str(len(data))})
            conn.request(method, "/api/budget", body=data, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            conn.close()
            return resp.status, raw

        before = self.snapshot()
        status, raw = call("GET")
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["effective"], {"kind": "cost", "value": "5.00"})
        self.assertEqual(call("POST", {"kind": "cost", "amount": "99"})[0], 404)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.root / "repos.local.yaml.bak").exists())
        self.assertFalse((self.root / "state" / "budget-changes.log").exists())


class BudgetLineJsTests(unittest.TestCase):
    def line(self, budget, code="null"):
        return node_pure(f"process.stdout.write(JSON.stringify(budgetLine({json.dumps(budget)}, {code})));",
                         "budget.js")

    @unittest.skipUnless(HAS_NODE, "node not installed")
    def test_the_line_for_each_ceiling(self):
        cost = {k: SHOWN[k] for k in ("effective", "override", "resets_at", "spent", "remaining")}
        self.assertIn("Codex launches 0/3", self.line({**cost, "codex": {"limit": 3, "used": 0}}))
        self.assertIn("Codex launches unavailable/3",
                      self.line({**cost, "codex": {"limit": 3, "used": None}}))
        self.assertEqual(self.line(cost), "weekly ceiling $7.00, $2.50 spent, $4.50 left, resets Monday"
                                          " - own estimate, not an invoice")
        self.assertEqual(self.line({**cost, "override": ["weekly_cost_usd"]}),
                         "weekly ceiling $7.00, $2.50 spent, $4.50 left, resets Monday (an override is in force)"
                         " - own estimate, not an invoice")
        runs = {"effective": {"kind": "runs", "value": "9"}, "override": [], "resets_at": "2026-12-24T09:30",
                "spent": "1.25"}
        self.assertEqual(self.line(runs), "weekly ceiling 9 runs, $1.25 spent, resets Thursday"
                                          " - own estimate, not an invoice")
        none = {"effective": {"kind": None, "value": None}, "override": [], "resets_at": "2026-12-21T00:00",
                "spent": "0.00"}
        self.assertEqual(self.line(none), "no weekly ceiling set, $0.00 spent, resets Monday"
                                          " - own estimate, not an invoice")

    @unittest.skipUnless(HAS_NODE, "node not installed")
    def test_a_weekly_budget_stop_reads_spent_and_the_reset_day(self):
        self.assertEqual(self.line(SHOWN, '"weekly-budget"'), "weekly budget spent, resets Monday")
        self.assertEqual(self.line(None, '"weekly-budget"'), "weekly budget spent")
        self.assertEqual(self.line({"effective": SHOWN["effective"], "spent": "1", "resets_at": "junk"},
                                   '"weekly-budget"'), "weekly budget spent")

    @unittest.skipUnless(HAS_NODE, "node not installed")
    def test_other_stops_and_missing_data_show_the_normal_line_or_nothing(self):
        self.assertEqual(self.line(None), "")
        self.assertEqual(self.line({}), "")
        line = self.line(SHOWN, '"something-else"')
        self.assertTrue(line.startswith("weekly ceiling $7.00"))
        self.assertTrue(line.endswith("own estimate, not an invoice"))

    @unittest.skipUnless(HAS_NODE, "node not installed")
    def test_the_reset_day_is_the_date_in_the_stamp(self):
        days = node_pure("""process.stdout.write(JSON.stringify(["2026-12-20T23:59", "2026-12-21T00:00",
  "2026-12-26T12:00-05:00", "", null, "x"].map(resetDay)));""", "budget.js")
        self.assertEqual(days, ["Sunday", "Monday", "Saturday", "", "", ""])


if __name__ == "__main__":
    unittest.main()
