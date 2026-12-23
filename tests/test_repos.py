"""The repo picker: lib/fleet_scope.py, lib/scope_write.py, lib/checkout.py, `meute repos`,
tui/repoctl.py, its routes, and tui/web/repos.js. gh is stubbed; nothing reaches GitHub."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "lib"), str(ROOT / "tui")]
import manifest  # noqa: E402
import checkout  # noqa: E402
import fleet_scope  # noqa: E402
import managed_web  # noqa: E402
import repoctl  # noqa: E402
import repos_cli  # noqa: E402
import scope_write  # noqa: E402
import webserver  # noqa: E402
from webtest_helpers import FakeRun, WebTestCase, node_pure  # noqa: E402

GIT = ("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false")


def make_repo(path, origin=None):
    path.mkdir(parents=True)
    subprocess.run([*GIT, "init", "-q", "-b", "main", str(path)], check=True)
    (path / "README.md").write_text("x\n")
    subprocess.run([*GIT, "-C", str(path), "add", "."], check=True)
    subprocess.run([*GIT, "-C", str(path), "commit", "-qm", "init"], check=True)
    if origin:
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", origin], check=True)


class Fleet(unittest.TestCase):
    """ws/{meute,one,two,three}: one and two configured, two off, three only on disk."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ws = Path(temp.name).resolve()
        self.root = self.ws / "meute"
        (self.root / "state").mkdir(parents=True)
        for name in ("lib", "bin", "tasks", "contrib"):
            (self.root / name).symlink_to(ROOT / name)
        shutil.copy(ROOT / "repos.yaml", self.root)
        for name in ("one", "two", "three"):
            make_repo(self.ws / name, f"https://github.com/octo/{name}.git")
        text = (ROOT / "repos.yaml").read_text().replace("\nrepos: []\n", f"""
repos:  # mine
  # the first
  - name: one   # keep me
    path: {self.ws}/one
    spec: "First"
    tasks: [audit-security]
  - name: two
    enabled: false  # resting
    path: {self.ws}/two
    spec: "Second"
    tasks: [audit-security, gen-tests]
""")
        self.path = self.root / "repos.local.yaml"
        self.path.write_text(text)
        env = mock.patch.dict(os.environ, {"MEUTE_ROOT": str(self.root), "HOME": str(self.ws),
                                           "XDG_CONFIG_HOME": str(self.ws / "cfg")})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MEUTE_MANIFEST", None)

    def rev(self):
        return fleet_scope.manifest_revision(str(self.path))

    def change(self, **payload):
        return scope_write.change(str(self.path), {"expect": self.rev(), **payload}, "test", "why")

    def refused(self, text, **payload):
        before = self.path.read_bytes()
        with self.assertRaisesRegex(manifest.ManifestError, text):
            self.change(**payload)
        self.assertEqual(self.path.read_bytes(), before)

    def queue(self, *flags):
        out = subprocess.run([sys.executable, str(ROOT / "lib/manifest.py"), "queue", str(self.path),
                              "daily", *flags], capture_output=True, text=True, check=True).stdout
        return [json.loads(line)["repo"] for line in out.splitlines()]


class ManifestTests(Fleet):
    def test_an_off_repo_leaves_the_queue_but_can_be_asked_for(self):
        self.assertEqual(self.queue(), ["one"])
        self.assertEqual(self.queue("--off"), ["one", "two"])

    def test_enabled_must_be_a_boolean(self):
        self.path.write_text(self.path.read_text().replace("enabled: false", "enabled: 'no'"))
        with self.assertRaisesRegex(manifest.ManifestError, "two.enabled"):
            manifest.validate_manifest(manifest.load(str(self.path)), str(self.root))

    def test_a_clone_entry_may_only_use_its_own_directory(self):
        good = {"name": "x", "repo": "octo/x", "clone": {"account": "octo"},
                "path": f"{self.root}/state/checkouts/octo/x"}
        manifest.checked_scope_fields("repos", "x", good)
        for bad in ({"path": str(self.ws / "one")}, {"repo": "../x"}, {"clone": {"account": "a b"}},
                    {"clone": True}, {"clone": {"account": "octo", "token": "t"}}):
            with self.assertRaises(manifest.ManifestError, msg=bad):
                manifest.checked_scope_fields("repos", "x", {**good, **bad})
        with self.assertRaises(manifest.ManifestError):
            manifest.checked_scope_fields("community", "x", good)


class WriteTests(Fleet):
    def test_toggles_change_only_their_own_lines(self):
        before = self.path.read_text()
        done = self.change(enable=["two"], disable=["one"])
        self.assertEqual((done["enabled"], done["disabled"]), (["two"], ["one"]))
        self.assertEqual(self.path.read_text(), before.replace(
            "- name: one   # keep me\n", "- name: one   # keep me\n    enabled: false\n").replace(
            "enabled: false  # resting", "enabled: true  # resting"))
        self.assertEqual(Path(f"{self.path}.bak").read_text(), before)
        self.assertIn("\ttest\tenabled=two disabled=one\twhy", (self.root / "state/scope-changes.log").read_text())
        self.assertEqual(done["revision"], self.rev())

    def test_no_change_writes_nothing(self):
        self.assertFalse(self.change(enable=["one"])["changed"])
        self.assertFalse(Path(f"{self.path}.bak").exists())

    def test_a_stale_reader_is_refused(self):
        self.refused("changed meanwhile", expect="0" * 16, disable=["one"])

    def test_refusals(self):
        self.refused("unknown repo", disable=["nope"])
        self.refused("both", enable=["one"], disable=["one"])
        self.refused("needs a spec", add=[{"path": f"{self.ws}/three", "spec": " \n "}])
        self.refused("read-only", add=[{"path": f"{self.ws}/three", "spec": "s", "tasks": ["gen-tests"]}])
        self.refused("already configured", add=[{"path": f"{self.ws}/one", "spec": "s"}], any_path=True)
        self.refused("not a checkout this picker listed", add=[{"path": "/etc", "spec": "s"}])
        self.refused("not a git checkout", add=[{"path": "/etc", "spec": "s"}], any_path=True)
        self.refused("owner/name", add=[{"github": "../../x", "account": "octo", "spec": "s"}])
        with self.assertRaisesRegex(manifest.ManifestError, "refusing"):
            scope_write.change(str(self.root / "repos.yaml"), {"expect": "x"}, "t", "")

    def test_added_repos_go_last_and_keep_the_rest(self):
        before = self.path.read_text()
        done = self.change(add=[{"path": f"{self.ws}/three", "spec": "Third:\n # not a comment"},
                                {"github": "octo/one", "account": "octo", "spec": "Same name", "enabled": False}])
        self.assertEqual(done["added"], ["three", "octo-one"])
        after = self.path.read_text()
        for line in before.splitlines():
            self.assertIn(line, after)
        three, clone = manifest.load(str(self.path))["repos"][2:]
        self.assertEqual((three["spec"], three["default_branch"]), ("Third: # not a comment", "main"))
        self.assertEqual(clone["path"], f"{self.root}/state/checkouts/octo/one")
        self.assertEqual((clone["enabled"], clone["clone"]), (False, {"account": "octo"}))
        self.assertEqual(self.queue(), ["one", "three"])

    def test_adding_to_every_form_of_an_empty_list(self):
        full = self.path.read_text()
        start, end = full.index("repos:  # mine"), full.index("# ---", full.index("repos:  # mine"))
        for form in ("repos: []\n", "repos:\n", "repos: []  # none yet\n", "", "repos: null\n"):
            with self.subTest(form=form):
                self.path.write_text(full[:start] + form + full[end:])
                self.assertEqual(self.change(add=[{"path": f"{self.ws}/three", "spec": "s"}], any_path=True)["added"],
                                 ["three"])

    def test_a_layout_it_cannot_edit_is_refused_not_mangled(self):
        text = self.path.read_text()
        start, end = text.index("repos:  # mine"), text.index("# ---", text.index("repos:  # mine"))
        self.path.write_text(text[:start] + f"repos: [{{name: one, path: {self.ws}/one, spec: s, tasks: []}}]\n"
                             + text[end:])
        self.refused("by hand", disable=["one"])
        self.refused("by hand", add=[{"path": f"{self.ws}/three", "spec": "s"}])


class ViewTests(Fleet):
    def view(self):
        return fleet_scope.scope_view(str(self.path))

    def test_states_and_facts(self):
        (self.root / "state/log").write_text("".join(
            f"{stamp}\tstatus={status}\trepo=one\ttask=audit-security\tcost={cost}\n" for stamp, status, cost in (
                (time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()), "ok", "1.0"),
                (time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()), "ok", "2.0"),
                ("2001-01-01T00:00:00+00:00", "ok", "90"), ("bad", "ok", "90"),
                ("2026-12-01T00:00:00+00:00", "error", "90"))))
        view = self.view()
        rows = {row["name"]: row for row in view["repos"]}
        self.assertEqual({name: row["state"] for name, row in rows.items()},
                         {"one": "on", "two": "off", "three": "new"})
        self.assertEqual(rows["one"]["github"], "octo/one")
        self.assertEqual((rows["one"]["avg_cost"], view["capacity"]["priced_runs"]), (1.5, 2))
        self.assertEqual(rows["two"]["reviews"], ["audit-security"])   # gen-tests writes code
        self.assertNotIn("rank", rows["three"])

    def test_the_roadmaps_tasks_are_no_review_and_no_part_of_the_pace(self):
        before = next(r for r in self.view()["repos"] if r["name"] == "one")["items"]
        self.path.write_text(self.path.read_text().replace(
            "tasks: [audit-security]\n", "tasks: [audit-security, roadmap-plan, roadmap-features]\n"))
        view = self.view()
        one = next(r for r in view["repos"] if r["name"] == "one")
        self.assertIn("roadmap-plan", one["tasks"])
        self.assertEqual((one["reviews"], one["items"]), (["audit-security"], before))
        self.assertFalse([t for t in view["review_tasks"] if t.startswith("roadmap")])

    def test_a_second_checkout_of_a_listed_repo_is_hidden(self):
        make_repo(self.ws / "one-copy", "git@github.com:octo/one.git")
        view = self.view()
        self.assertEqual(view["copies_hidden"], 1)
        self.assertNotIn("one-copy", [row["name"] for row in view["repos"]])

    def capacity(self, ceiling, average, fires=(7.0, 1.0), units=True):
        budget = {"effective": ceiling, "spent": "0.00", "resets_at": "x"}
        with mock.patch.object(fleet_scope, "budget_view", return_value=budget), \
                mock.patch.object(fleet_scope, "installed_calendar", return_value="c" if units else None), \
                mock.patch.object(fleet_scope, "fires_per_week", side_effect=list(fires)):
            return fleet_scope.capacity("m", str(self.root), manifest.POLICY_DEFAULTS,
                                        [average] if average else [], 0)

    def test_the_tighter_of_timers_and_ceiling_is_the_limit(self):
        cost = {"kind": "cost", "value": "4.00"}
        for args, runs, limit in (((cost, 1.0), 4.0, "budget"), ((cost, 0.1), 8.0, "timers"),
                                  ((cost, None), 8.0, "timers"),
                                  (({"kind": "runs", "value": "3"}, 9.0), 3.0, "budget")):
            got = self.capacity(*args)
            self.assertEqual((got["runs_per_week"], got["limited_by"]), (runs, limit), args)
        self.assertEqual(self.capacity(cost, 1.0, units=False)["limited_by"], "no-timers")
        self.assertEqual(self.capacity(cost, 1.0, fires=(None, 1.0))["runs_per_week"], None)

    def test_only_this_checkouts_timers_count(self):
        units = self.ws / "cfg/systemd/user"
        units.mkdir(parents=True)
        (units / "meute-daily.timer").write_text("[Timer]\nOnCalendar=*-*-* 03:17:00\n")
        (units / "meute-daily.service").write_text(f"ExecStart={self.root}/bin/run.sh daily\n")
        self.assertEqual(fleet_scope.installed_calendar(str(self.root), "daily"), "*-*-* 03:17:00")
        (units / "meute-daily.service").write_text("ExecStart=/elsewhere/bin/run.sh daily\n")
        self.assertIsNone(fleet_scope.installed_calendar(str(self.root), "daily"))

    @unittest.skipUnless(shutil.which("systemd-analyze"), "needs systemd-analyze")
    def test_fires_per_week(self):
        for spec, want in (("*-*-* 03:17:00", 7), ("Sat *-*-* 04:41:00", 1), ("*-*-* 00/4:17:00", 42)):
            self.assertAlmostEqual(fleet_scope.fires_per_week(spec), want, delta=0.05, msg=spec)
        self.assertLess(fleet_scope.fires_per_week("*-*-01 00:00:00"), 0.3)
        self.assertIsNone(fleet_scope.fires_per_week("nonsense"))


class CheckoutTests(Fleet):
    def setUp(self):
        super().setUp()
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(checkout, "FIXED", (*checkout.FIXED, "-c", "protocol.file.allow=always")).start()
        self.source = self.ws / "three"
        self.target = self.root / "state/checkouts/octo/three"

    def ensure(self, path=None, url=None):
        return checkout.ensure(str(self.root), "octo/three", str(path or self.target), "",
                               url or f"file://{self.source}")

    def head(self, repo, ref):
        return subprocess.run(["git", "-C", str(repo), "rev-parse", ref], capture_output=True, text=True).stdout

    def test_clone_then_refresh(self):
        self.assertEqual(self.ensure(), "cloned")
        self.assertEqual([p.name for p in self.target.iterdir()], [".git"])
        subprocess.run([*GIT, "-C", str(self.source), "commit", "-q", "--allow-empty", "-m", "2"], check=True)
        self.assertEqual(self.ensure(), "refreshed")
        self.assertEqual(self.head(self.target, "origin/HEAD"), self.head(self.source, "HEAD"))

    def test_it_never_touches_another_directory(self):
        with self.assertRaisesRegex(checkout.CheckoutError, "add the repo again"):
            self.ensure(path=self.ws / "one")
        self.ensure()
        with self.assertRaisesRegex(checkout.CheckoutError, "something else"):
            self.ensure(url=f"file://{self.ws}/one")

    def test_a_link_in_its_place_is_refused(self):
        self.target.parent.mkdir(parents=True)
        self.target.symlink_to(self.ws / "one")
        with self.assertRaisesRegex(checkout.CheckoutError, "symbolic link"):
            self.ensure()

    def test_a_failed_clone_leaves_nothing(self):
        with self.assertRaisesRegex(checkout.CheckoutError, "cloning octo/three failed"):
            self.ensure(url=f"file://{self.ws}/missing")
        self.assertEqual(list(self.target.parent.iterdir()), [])

    def test_the_token_is_in_no_argument_and_no_message(self):
        seen = []

        def run(argv, **kw):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", "fatal: sekret refused")
        with mock.patch.object(checkout.subprocess, "run", run), \
                self.assertRaises(checkout.CheckoutError) as caught:
            checkout.ensure(str(self.root), "octo/three", str(self.target), "sekret")
        self.assertNotIn("sekret", str(caught.exception))
        self.assertNotIn("sekret", json.dumps(seen))


class CliTests(Fleet):
    def cli(self, *args):
        return subprocess.run([str(ROOT / "bin/meute"), "repos", *args], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL,
                              env={**os.environ, "MEUTE_MANIFEST": str(self.path)})

    def test_fit_keeps_the_best_ranked(self):
        rows = [{"name": n, "state": s, "rank": r, "ready": ok} for n, s, r, ok in (
            ("a", "on", 1, True), ("b", "off", 2, True), ("c", "on", 3, True), ("d", "off", 4, True))]
        self.assertEqual(repos_cli.fit(rows, 1.0, 2), (["b"], ["c"], 2))
        rows[1]["ready"] = False
        self.assertEqual(repos_cli.fit(rows, 1.0, 2), ([], ["c"], 2))


class ControllerTests(Fleet):
    GITHUB = [{"name": "octo/One", "private": True, "description": "d1", "pushed_at": "2026-12-01T00:00:00Z"},
              {"name": "octo/far", "private": False, "description": "Far", "pushed_at": "2026-12-01T00:00:00Z"}]

    def setUp(self):
        super().setUp()
        self.control = managed_web.Controller(self.root)
        self.repos = repoctl.RepoController(self.root, self.control, "octo")
        self.repos._github["octo"] = {"at": time.monotonic(), "repos": self.GITHUB, "partial": 0,
                                      "error": None, "loading": False}

    def test_view_joins_github(self):
        rows = {row["id"]: row for row in self.repos.view()["repos"]}
        self.assertEqual((rows["repo:one"]["private"], rows["repo:two"]["private"]), (True, None))
        self.assertEqual(rows["gh:octo/far"]["state"], "new")
        self.assertNotIn("gh:octo/One", rows)

    def test_apply_resolves_ids_here(self):
        view = self.repos.view()
        three = next(row["id"] for row in view["repos"] if row["name"] == "three")
        done = self.repos.apply({"expect": view["revision"], "disable": ["one"], "add": [
            {"id": three, "spec": "s"}, {"id": "gh:octo/far", "spec": "f", "enabled": False}]}, "web")
        self.assertEqual((done["disabled"], done["added"]), (["one"], ["three", "far"]))
        with self.assertRaises(repoctl.Refused) as caught:
            self.repos.apply({"expect": view["revision"], "enable": ["one"]}, "web")
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "scope-changed"))

    def test_a_client_cannot_name_a_path_or_an_account(self):
        for item in ({"path": "/etc", "spec": "s"}, {"id": "gh:octo/far", "spec": "s", "account": "x"},
                     {"id": "gh:octo/far", "github": "octo/far", "spec": "s"}, {"id": "gh:octo/far"}):
            with self.assertRaises(repoctl.Refused, msg=item) as caught:
                self.repos.apply({"expect": self.rev(), "add": [item]}, "web")
            self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(repoctl.Refused) as caught:
            self.repos.apply({"expect": self.rev(), "any_path": True}, "web")
        self.assertEqual(caught.exception.status, 400)

    def test_review_stages_then_starts_even_an_off_repo(self):
        (self.root / "state/fleet-writes.enabled").write_text("x")
        request = {"name": "two", "task": "audit-security", "request_key": "web-" + "a" * 32}
        with mock.patch.object(self.control, "call", return_value={"id": "r"}) as call:
            with self.assertRaises(repoctl.Refused) as caught:   # not a passing record
                self.repos.review(request, "web")
            self.assertEqual(caught.exception.code, "writes-disabled")
            call.assert_not_called()
            with mock.patch.object(self.repos, "_python", wraps=self.repos._python) as run:
                body = json.dumps({"selection": {"selection_id": "b" * 32}})
                scope = subprocess.CompletedProcess([], 0, json.dumps({"task_slots": {"audit-security": ["daily"]}}), "")
                run.side_effect = [scope, subprocess.CompletedProcess([], 0, body, "")]
                self.assertEqual(self.repos.review(request, "web")["repo"], "two")
            call.assert_called_once_with("start", "b" * 32, "--operator", "web", "--key", request["request_key"])

    def test_only_read_only_reports_can_be_started(self):
        with self.assertRaises(repoctl.Refused) as caught:
            self.repos.review({"name": "two", "task": "gen-tests", "request_key": "web-" + "a" * 32}, "web")
        self.assertEqual(caught.exception.code, "task-refused")


class RouteTests(WebTestCase):
    run_factory = FakeRun

    def setUp(self):
        super().setUp()
        self.server.repos = mock.Mock()
        self.server.repos.view.return_value = {"revision": "r", "repos": [{"id": "a", "path": "/secret"}]}

    def test_browser_routes(self):
        self.server.repos.apply.return_value = {"ok": True}
        self.assertEqual(self.request("GET", "/api/repos")[0].status, 200)
        self.assertEqual(self.request("GET", "/api/repos", token=False)[0].status, 403)
        self.assertEqual(self.request("POST", "/api/repos", {"expect": "x"}, token=False)[0].status, 403)
        self.assertEqual(self.request("POST", "/api/repos", {"expect": "x"})[0].status, 200)
        self.server.repos.apply.assert_called_once_with({"expect": "x"}, "web")
        self.server.repos.review.side_effect = repoctl.Refused(409, "run-active", "busy")
        resp, raw = self.request("POST", "/api/repos/review", {})
        self.assertEqual((resp.status, json.loads(raw)["error"]), (409, "run-active"))

    def test_managed_scopes_and_no_paths(self):
        def call(method, name, scopes, body=None):
            with mock.patch.object(self.server, "managed_credentials", {"x": 1}), \
                    mock.patch.object(webserver.managed_web, "authenticate", return_value=("op", frozenset(scopes))):
                resp, raw = self.request(method, "/api/v1/managed/" + name, body)
            return resp.status, json.loads(raw)
        self.server.repos.apply.return_value = self.server.repos.review.return_value = {"ok": True}
        status, body = call("GET", "repos", ["read"])
        self.assertEqual((status, body["repos"]), (200, [{"id": "a"}]))
        self.assertEqual(call("POST", "repos", ["read", "start", "budget"], {})[0], 403)
        self.assertEqual(call("POST", "repos", ["repos"], {})[0], 200)
        self.server.repos.apply.assert_called_once_with({}, "paseo:op")
        self.assertEqual(call("POST", "review", ["repos"], {})[0], 403)
        self.assertEqual(call("POST", "review", ["start"], {})[0], 202)


@unittest.skipUnless(shutil.which("node"), "needs node")
class PageTests(unittest.TestCase):
    ROWS = """const rows = [
      {id:"repo:a",name:"a",state:"on",rank:1,ready:true},{id:"repo:b",name:"b",state:"off",rank:2,ready:true},
      {id:"repo:c",name:"c",state:"on",rank:3,ready:true,github:"octo/sea"},{id:"gh:x/d",name:"d",state:"new",ready:true,description:""}];
      const cap = {runs_per_week:1, avg_cost:2, affordable_per_week:5};"""

    def run_js(self, body):
        return node_pure(self.ROWS + f"console.log(JSON.stringify({body}));", "repos.js")

    def test_fit_agrees_with_the_cli(self):
        self.assertEqual(self.run_js("Array.from(fitScope(rows, cap, 2))"), [["repo:b", True], ["repo:c", False]])
        self.assertEqual(self.run_js("Array.from(fitScope(rows, {runs_per_week:null}, 2))"), [])

    def test_wording_agrees_with_the_cli(self):
        for weeks in (0.1, 0.5, 1, 2, 2.5, 6.5, 8.96, 9, 30):
            self.assertEqual(self.run_js(f"everyText({weeks})"), repos_cli.every(weeks), weeks)

    def test_more_repos_wait_longer_and_cost_the_same(self):
        self.assertEqual(self.run_js("[projectScope(cap,2), projectScope(cap,4)]"),
                         [{"on": 2, "weeks": 2, "cost": 2}, {"on": 4, "weeks": 4, "cost": 2}])
        self.assertEqual(self.run_js("runsNeeded(cap, 4, 1)"), {"runs": 4, "cost": 8, "affordable": True})

    def test_request_needs_a_description_for_a_new_repo(self):
        got = self.run_js("""(() => { const d={revision:"r",repos:rows};
          const p=new Map([["repo:a",false],["repo:b",true],["repo:c",true],["gh:x/d",true]]);
          return [scopeRequest(d,p,new Map()), scopeRequest(d,p,new Map([["gh:x/d"," hi "]]))]; })()""")
        self.assertEqual(got[0]["missing"]["name"], "d")
        self.assertEqual(got[1], {"count": 3, "missing": None, "body": {
            "expect": "r", "enable": ["b"], "disable": ["a"], "add": [{"id": "gh:x/d", "spec": "hi"}]}})

    def test_search_and_github_names(self):
        self.assertEqual(self.run_js('filterRepos(rows,"all","octo SEA").map(r=>r.name)'), ["c"])
        self.assertEqual(self.run_js('["https://github.com/a/b.git","a/b"," a/b/ ","a","https://evil.io/a/b"].map(githubName)'),
                         ["a/b", "a/b", "a/b", None, None])


if __name__ == "__main__":
    unittest.main()
