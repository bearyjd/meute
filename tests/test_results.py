"""meute results and GET /api/v1/managed/results: contract over fixtures.

Read-only: nothing here calls gh, git or an engine, and no test writes under a
real state/. The fixture inputs (tests/fixtures/results/input) are copies of the
three files the runner writes; expected.json is the documented output.
"""
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import http.client
import unittest
import unittest.mock
from pathlib import Path

MEUTE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MEUTE / "lib"))
sys.path.insert(0, str(MEUTE / "tests"))
import results  # noqa: E402
from webtest_helpers import webserver  # noqa: E402

FIXTURE = MEUTE / "tests" / "fixtures" / "results"
EXPECTED = json.loads((FIXTURE / "expected.json").read_text())
FIELDS = {"key", "repo", "ticket", "phase", "stage", "outcome", "verdict", "reviewed_head",
          "branch", "pr_url", "checks", "updated"}


class Root(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "state").mkdir(mode=0o700)
        (self.root / "state").chmod(0o700)
        os.symlink(MEUTE / "bin", self.root / "bin")
        os.symlink(MEUTE / "lib", self.root / "lib")
        for name in ("stages", "prs", "log"):
            shutil.copy(FIXTURE / "input" / name, self.root / "state" / name)


class CollectTests(Root):
    def test_matches_the_documented_fixture(self):
        self.assertEqual(results.collect(str(self.root)), EXPECTED)

    def test_every_result_has_exactly_the_documented_fields(self):
        for item in EXPECTED["results"]:
            self.assertEqual(set(item), FIELDS)
            self.assertIn(item["checks"], ("none", "pending", "pass", "fail"))
            self.assertIn(item["phase"], ("in-flight", "published", "done"))

    def test_empty_state_is_an_empty_document(self):
        for name in ("stages", "prs", "log"):
            (self.root / "state" / name).unlink()
        self.assertEqual(results.collect(str(self.root)),
                         {"schema": 1, "results": [], "truncated": False})

    def test_limit_bounds_and_truncates(self):
        doc = results.collect(str(self.root), 2)
        self.assertEqual(len(doc["results"]), 2)
        self.assertTrue(doc["truncated"])
        self.assertEqual(doc["results"], EXPECTED["results"][:2])
        self.assertEqual(len(results.collect(str(self.root), 10 ** 6)["results"]), 7)

    def test_text_is_untrusted_and_sanitized(self):
        odd = next(r for r in EXPECTED["results"] if r["ticket"] == "t-odd")
        self.assertNotIn("\x1b", odd["branch"])
        secret = "ghp_" + "A" * 36
        (self.root / "state" / "stages").write_text(
            f"r/t\tdone\tmeute/{secret}\tb\tx\tclaude\t{'a' * 40}\n")
        out = json.dumps(results.collect(str(self.root)))
        self.assertNotIn(secret, out)
        long = "x" * 5000
        (self.root / "state" / "stages").write_text(f"r/t\tdone\tmeute/{long}\tb\tx\tclaude\t{'a' * 40}\n")
        self.assertLessEqual(len(results.collect(str(self.root))["results"][0]["branch"]), 200)

    def test_pr_must_be_a_github_pull_url_at_the_reviewed_head(self):
        by = {r["ticket"]: r for r in EXPECTED["results"]}
        self.assertIsNone(by["t-odd"]["pr_url"])     # not a github.com url
        self.assertEqual(by["t-odd"]["checks"], "none")  # unknown value is never green
        self.assertIsNone(by["t-moved"]["pr_url"])   # PR head is not the reviewed head
        self.assertEqual(by["t-published"]["checks"], "pass")

    def test_symlinked_and_oversized_sources_are_ignored(self):
        os.unlink(self.root / "state" / "prs")
        os.symlink(FIXTURE / "input" / "prs", self.root / "state" / "prs")
        self.assertIsNone(next(r for r in results.collect(str(self.root))["results"]
                               if r["ticket"] == "t-published")["pr_url"])
        (self.root / "state" / "stages").write_text("a" * (results.STAGES_MAX_BYTES + 1))
        self.assertEqual(results.collect(str(self.root))["results"], [])

    def test_only_a_runner_verdict_line_counts(self):
        # model-shaped text in a detail that does not START with verdict= is no verdict
        with open(self.root / "state" / "log", "a") as fh:
            fh.write("2026-12-15T01:00:00+00:00\tweek=x\tstatus=ok\trepo=beta\tbranch=meute/t-blocked"
                     "\tstage=review\tdetail=blocked: x verdict=approve\n")
        item = next(r for r in results.collect(str(self.root))["results"] if r["ticket"] == "t-blocked")
        self.assertIsNone(item["verdict"])
        self.assertEqual(item["outcome"], "blocked")

    def test_verdict_is_not_reported_for_a_head_not_yet_reviewed(self):
        h1, h2 = "1" * 40, "2" * 40
        (self.root / "state" / "prs").write_text("")
        (self.root / "state" / "log").write_text(
            "2026-12-15T01:00:00+00:00\tweek=x\tstatus=ok\trepo=r\tbranch=meute/t"
            "\tstage=review\tdetail=verdict=approve; ticket moves to publish\n")
        for stage in ("review", "review-2"):
            (self.root / "state" / "stages").write_text(f"r/t\t{stage}\tmeute/t\tb\tx\tclaude\t{h2}\n")
            item = results.collect(str(self.root))["results"][0]
            self.assertIsNone(item["verdict"], stage)
            self.assertEqual(item["reviewed_head"], h2)
        (self.root / "state" / "stages").write_text(f"r/t\tpublish\tmeute/t\tb\tx\tclaude\t{h1}\n")
        self.assertEqual(results.collect(str(self.root))["results"][0]["verdict"], "approve")

    def test_a_second_round_keeps_the_known_stage_names_and_says_the_round(self):
        h = "7" * 40
        (self.root / "state" / "prs").write_text("")
        (self.root / "state" / "log").write_text(
            "2026-12-15T01:00:00+00:00\tweek=x\tstatus=ok\trepo=r\tbranch=meute/t"
            "\tstage=review\tdetail=verdict=changes; ticket moves to resolve-2\n")
        for stage, shown, verdict in (("resolve-2", "resolve", "changes"), ("review-3", "review-2", None)):
            (self.root / "state" / "stages").write_text(f"r/t\t{stage}\tmeute/t\tb\tx\tclaude\t{h}\n")
            item = results.collect(str(self.root))["results"][0]
            self.assertEqual((item["stage"], item["round"], item["verdict"], item["phase"]),
                             (shown, 2, verdict, "in-flight"), stage)
        (self.root / "state" / "stages").write_text(f"r/t\tresolve\tmeute/t\tb\tx\tclaude\t{h}\n")
        self.assertNotIn("round", results.collect(str(self.root))["results"][0])

    def test_two_prs_at_the_reviewed_head_are_no_pr(self):
        h = "7" * 40
        (self.root / "state" / "stages").write_text(f"r/t\tdone\tmeute/t\tb\tx\tclaude\t{h}\n")
        row = lambda n: f"r:meute/t\thttps://github.com/o/r/pull/{n}\tpass\t{h}\n"
        (self.root / "state" / "prs").write_text(row(1))
        self.assertEqual(results.collect(str(self.root))["results"][0]["pr_url"], "https://github.com/o/r/pull/1")
        (self.root / "state" / "prs").write_text(row(1) + row(2))
        item = results.collect(str(self.root))["results"][0]
        self.assertIsNone(item["pr_url"])
        self.assertEqual(item["checks"], "none")

    def test_unrecognised_checks_values_never_reach_the_output(self):
        h = "7" * 40
        (self.root / "state" / "stages").write_text(f"r/t\tdone\tmeute/t\tb\tx\tclaude\t{h}\n")
        for bad in ("PASS", "<script>", "passed", "pass ", ""):
            (self.root / "state" / "prs").write_text(f"r:meute/t\thttps://github.com/o/r/pull/1\t{bad}\t{h}\n")
            item = results.collect(str(self.root))["results"][0]
            self.assertEqual(item["checks"], "none", repr(bad))
            self.assertEqual(item["pr_url"], "https://github.com/o/r/pull/1")

    def test_it_writes_nothing(self):
        before = {p.name: p.read_bytes() for p in (self.root / "state").iterdir()}
        results.collect(str(self.root))
        self.assertEqual(before, {p.name: p.read_bytes() for p in (self.root / "state").iterdir()})
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["bin", "lib", "state"])


class CliTests(Root):
    def run_cli(self, *args):
        env = {k: v for k, v in os.environ.items() if k != "MEUTE_ROOT"}
        return subprocess.run([str(self.root / "bin" / "meute"), "results", *args],
                              capture_output=True, text=True, env=env, timeout=60)

    def test_json_is_the_fixture_document(self):
        proc = self.run_cli("--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout), EXPECTED)

    def test_limit_and_bad_limit(self):
        self.assertEqual(len(json.loads(self.run_cli("--json", "--limit", "1").stdout)["results"]), 1)
        self.assertNotEqual(self.run_cli("--json", "--limit", "0").returncode, 0)
        self.assertNotEqual(self.run_cli("--json", "--limit", "201").returncode, 0)

    def test_text_distinguishes_outcomes_and_shows_active_stages(self):
        proc = self.run_cli()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = {line.split()[0]: line.split()[1:] for line in proc.stdout.splitlines()
                if line.strip() and "/" in line.split()[0]}
        for item in EXPECTED["results"]:
            row = rows[item["key"]]
            self.assertEqual(row[0], item["outcome"] or item["stage"])
            self.assertIn("head=" + (item["reviewed_head"] or "-")[:12], row)
            self.assertIn(item["branch"], " ".join(row))
        self.assertIn("checks=pass (snapshot)  https://github.com/alpha/repo/pull/12", proc.stdout)
        self.assertEqual(proc.stdout.count("meute prs --refresh"), 1)

    def test_no_refresh_hint_without_recorded_pr(self):
        (self.root / "state" / "prs").unlink()
        proc = self.run_cli()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("checks=", proc.stdout)
        self.assertNotIn("--refresh", proc.stdout)


class ManagedRouteTests(Root):
    TOKENS = {"viewer": "v" * 43, "nobody": "n" * 43}

    def serve(self):
        creds = {hashlib.sha256(self.TOKENS["viewer"].encode()).hexdigest(): ("viewer", frozenset({"read"})),
                 hashlib.sha256(self.TOKENS["nobody"].encode()).hexdigest(): ("nobody", frozenset({"start"}))}
        return webserver.make_paseo_server(self.root, creds, managed_controller=unittest.mock.Mock())

    def get(self, address, path, who="viewer"):
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(4)
            client.connect(str(address))
            client.sendall((f"GET {path} HTTP/1.0\r\nHost: localhost\r\n"
                            f"Authorization: Bearer {self.TOKENS[who]}\r\n\r\n").encode())
            with http.client.HTTPResponse(client) as response:
                response.begin()
                return response.status, json.loads(response.read())

    def test_route_session_capability_scope_and_limits_over_the_owner_only_socket(self):
        address = self.root / "state" / "managed-api" / "meute.sock"
        with self.serve() as server:
            self.assertEqual(address.stat().st_mode & 0o777, 0o600)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            thread.start()
            try:
                status, session = self.get(address, "/api/v1/managed/session")
                self.assertEqual((status, session["api_version"], session["capabilities"]),
                                 (200, 1, ["results", "repos"]))
                self.assertEqual(self.get(address, "/api/v1/managed/results"), (200, EXPECTED))
                self.assertEqual(len(self.get(address, "/api/v1/managed/results?limit=1")[1]["results"]), 1)
                for bad in ("limit=0", "limit=201", "limit=x", "limit=1&limit=2", "limit="):
                    status, body = self.get(address, "/api/v1/managed/results?" + bad)
                    self.assertEqual((status, body["error"]), (400, "bad-request"), bad)
                status, body = self.get(address, "/api/v1/managed/results", who="nobody")
                self.assertEqual((status, body["error"]), (403, "permission-denied"))
            finally:
                server.shutdown()
                thread.join(5)


if __name__ == "__main__":
    unittest.main()
