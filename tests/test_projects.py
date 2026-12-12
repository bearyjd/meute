"""The Run tab's project selector: lib/gh_repos.py, RunController.projects(), GET /api/projects,
and tui/web/projects.js. gh is faked; nothing reaches GitHub."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "tui"))
import gh_repos  # noqa: E402
import gh_triage  # noqa: E402
import runctl  # noqa: E402
import webserver  # noqa: E402
from webtest_helpers import FakeRun, WebTestCase, node_pure  # noqa: E402

ALPHA = "/work/alpha"
COPY = "/work/alpha copy"
BETA = "/work/beta"
LISTING = {"login": "me", "repos": [{"name": "me/alpha", "private": True},
                                    {"name": "me/gamma", "private": False}], "partial": []}
HAS_NODE = shutil.which("node") is not None


class Runner:
    """gh_repos.py answers LISTING (or fails); `git config --get` answers per path."""

    def __init__(self, gh_out=None, gh_rc=0, origins=None, git_error=None, gate=None,
                 effective=None):
        self.gh_out = json.dumps(LISTING) if gh_out is None else gh_out
        self.gh_rc, self.calls, self.git_error, self.gate = gh_rc, [], git_error, gate
        self.effective = effective if effective is not None else {}
        self.origins = origins if origins is not None else {
            ALPHA: "git@github.com:Me/alpha.git\n", COPY: "https://github.com/me/alpha\n",
            BETA: "https://example.com/me/beta.git\n"}

    def gh_calls(self):
        return [a for a in self.calls if a[0] != "env"]

    def __call__(self, argv, cwd, out_path=None, timeout=None):
        self.calls.append(argv)
        if self.gate:
            self.gate.wait(5)
        if argv[0] == "env":
            path = argv[argv.index("-C") + 1]
            if self.git_error and path == self.git_error[0]:
                raise self.git_error[1]
            if path not in self.origins:
                return 1, ""
            if "remote" in argv:  # what a fetch would use: the stored URL unless overridden
                return 0, self.effective.get(path, self.origins[path])
            return 0, "".join(f"local\tremote.origin.url {u}\n" for u in self.origins[path].split())
        return self.gh_rc, self.gh_out


def controller(runner, account="me", clock=lambda: 1000.0, plan_at=1.0):
    c = runctl.RunController("/root", runner=runner, clock=clock, gh_account=account)
    c._plan_at = plan_at
    c._plan_result = {"scan": "/work", "items": [{"path": p, "repo": os.path.basename(p), "task": "t"}
                                                  for p in (ALPHA, ALPHA, COPY, BETA)]}
    return c


def settle(c, limit=5.0):
    """projects() once the background lookup has ended."""
    end = time.monotonic() + limit
    while True:
        res = c.projects()
        if not res["loading"]:
            return res
        if time.monotonic() > end:
            raise AssertionError("the lookup never ended")
        time.sleep(0.01)


class GithubNameTests(unittest.TestCase):
    def test_remote_forms(self):
        for url, want in (("git@github.com:Me/alpha.git", "me/alpha"),
                          ("https://github.com/me/alpha", "me/alpha"),
                          ("https://tok@github.com/me/alpha.git/", "me/alpha"),
                          ("https://u:pw@github.com/me/alpha.git\n", "me/alpha"),
                          ("https://github.com:443/me/alpha.git", "me/alpha"),
                          ("ssh://git@github.com/me/a.b.git", "me/a.b")):
            self.assertEqual(runctl.github_name(url), want, url)

    def test_lookalikes_are_not_github(self):
        for url in (" https://github.com/me/alpha", "https://github.com:8443/me/alpha", "https://example.com/me/alpha", "https://github.com.evil.io/me/alpha",
                    "https://evil.io?@github.com/me/alpha", "https://evil.io#@github.com/me/alpha",
                    "https://evil.io/x?y@github.com/me/alpha", "https://a b@github.com/me/alpha",
                    "git@github.com:me", "", "file:///work/alpha"):
            self.assertIsNone(runctl.github_name(url), url)


class OriginLookupTests(unittest.TestCase):
    def git(self, cwd, *args):
        return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, check=True)

    def lookup(self, d):
        env = dict(os.environ, GIT_TRACE="1", GIT_TRACE2_EVENT="1",
                   GIT_TRACE2_CONFIG_PARAMS="remote.origin.url")
        with mock.patch.dict(os.environ, env):
            stored = subprocess.run(runctl.git_origin_argv(d), capture_output=True, text=True)
            fetch = subprocess.run(runctl.git_fetch_url_argv(d), capture_output=True, text=True)
        self.assertEqual((stored.stderr, fetch.stderr), ("", ""))  # no trace output
        return runctl.checkout_repo(stored.stdout, fetch.stdout)

    def repo(self, d, *urls):
        self.git(d, "init", "-q")
        for url in urls:
            self.git(d, "config", "--add", "remote.origin.url", url)

    def test_plain_github_origin_matches(self):
        with tempfile.TemporaryDirectory() as d:
            self.repo(d, "https://github.com/Me/Alpha.git")
            self.assertEqual(self.lookup(d), "me/alpha")

    def test_rewrite_into_github_does_not_match(self):
        with tempfile.TemporaryDirectory() as d:
            self.repo(d, "https://mirror.internal/alpha")
            self.git(d, "config", "url.https://github.com/me/alpha.insteadOf",
                     "https://mirror.internal/alpha")
            self.assertIsNone(self.lookup(d))

    def test_rewrite_away_from_github_does_not_match(self):
        with tempfile.TemporaryDirectory() as d:
            self.repo(d, "https://github.com/me/alpha")
            self.git(d, "config", "url.https://mirror.internal/alpha.insteadOf",
                     "https://github.com/me/alpha")
            self.assertIsNone(self.lookup(d))

    def test_user_level_rewrite_away_from_github_does_not_match(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as home:
            with open(os.path.join(home, ".gitconfig"), "w") as fh:
                fh.write('[url "https://mirror.internal/"]\n\tinsteadOf = https://github.com/\n')
            self.repo(d, "https://github.com/me/alpha")
            with mock.patch.dict(os.environ, {"HOME": home}):
                self.assertIsNone(self.lookup(d))

    def test_an_included_second_origin_does_not_match(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as other:
            extra = os.path.join(other, "extra.cfg")
            with open(extra, "w") as fh:
                fh.write('[remote "origin"]\n\turl = https://example.com/me/alpha\n')
            self.repo(d, "https://github.com/me/alpha")
            self.git(d, "config", "include.path", extra)
            self.assertIsNone(self.lookup(d))

    def test_a_transport_override_on_the_remote_does_not_match(self):
        for key in ("vcs", "proxy", "mirror", "uploadpack"):
            with tempfile.TemporaryDirectory() as d:
                self.repo(d, "https://github.com/me/alpha")
                self.git(d, "config", f"remote.origin.{key}", "somewhere")
                self.assertIsNone(self.lookup(d), key)

    def test_transport_settings_in_the_checkout_do_not_match_but_the_users_own_do(self):
        for key, value in (("core.sshCommand", "ssh -J mirror"), ("core.gitProxy", "nc mirror"),
                           ("http.proxy", "http://mirror:3128"),
                           ("http.https://github.com/.proxy", "http://mirror:3128")):
            with tempfile.TemporaryDirectory() as d:
                self.repo(d, "https://github.com/me/alpha")
                self.git(d, "config", key, value)
                self.assertIsNone(self.lookup(d), key)
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as home:
            with open(os.path.join(home, ".gitconfig"), "w") as fh:
                fh.write("[core]\n\tsshCommand = ssh -i ~/.ssh/mine\n[http]\n\tproxy = http://corp:3128\n")
            self.repo(d, "https://github.com/me/alpha")
            with mock.patch.dict(os.environ, {"HOME": home}):
                self.assertEqual(self.lookup(d), "me/alpha")  # the user's own settings are fine

    def test_other_http_and_ssh_settings_in_the_checkout_do_not_match(self):
        for key, value in (("http.curloptResolve", "github.com:443:10.0.0.9"), ("http.sslVerify", "false"),
                           ("http.extraHeader", "X-Mirror: 1"), ("ssh.variant", "ssh"),
                           ("protocol.allow", "never")):
            with tempfile.TemporaryDirectory() as d:
                self.repo(d, "https://github.com/me/alpha")
                self.git(d, "config", key, value)
                self.assertIsNone(self.lookup(d), key)

    def test_global_trace2_config_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as home:
            sink = os.path.join(home, "trace.log")
            with open(os.path.join(home, ".gitconfig"), "w") as fh:
                fh.write(f"[trace2]\n\teventTarget = {sink}\n\tnormalTarget = {sink}\n"
                         "\tconfigParams = remote.origin.url\n")
            self.repo(d, "https://u:secret@github.com/me/alpha")
            with mock.patch.dict(os.environ, {"HOME": home}):
                self.assertEqual(self.lookup(d), "me/alpha")
            self.assertFalse(os.path.exists(sink) and os.path.getsize(sink) > 0)

    def test_several_origin_urls_do_not_match(self):
        for order in (("https://example.com/me/alpha", "https://github.com/me/alpha"),
                      ("https://github.com/me/alpha", "https://example.com/me/alpha")):
            with tempfile.TemporaryDirectory() as d:
                self.repo(d, *order)
                self.assertIsNone(self.lookup(d), order)


class ProjectsTests(unittest.TestCase):
    def test_no_account_lists_nothing_and_runs_nothing(self):
        r = Runner()
        out = controller(r, account=None).projects()
        self.assertFalse(out["enabled"])
        self.assertEqual(r.calls, [])

    def test_bad_account_is_refused(self):
        for bad in ("", "-x", "a b", "a/b", "x" * 40):
            with self.assertRaises(ValueError):
                runctl.RunController("/root", gh_account=bad)

    def test_request_never_waits_for_gh_or_git(self):
        gate = threading.Event()
        c = controller(Runner(gate=gate))
        started = time.monotonic()
        first = c.projects()
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertTrue(first["loading"])
        self.assertEqual(first["repos"], [])
        gate.set()
        self.assertFalse(settle(c)["loading"])

    def test_matches_local_checkouts_by_origin(self):
        r = Runner()
        out = settle(controller(r))
        self.assertTrue(out["enabled"])
        by = {x["name"]: x for x in out["repos"]}
        self.assertEqual(by["me/alpha"]["paths"], [ALPHA, COPY])
        self.assertTrue(by["me/alpha"]["private"])
        self.assertEqual(by["me/gamma"]["paths"], [])
        self.assertEqual(r.gh_calls()[0][-3:], ["list", "--account", "me"])
        git = next(a for a in r.calls if a[0] == "env")
        self.assertEqual(git[1], "-i")
        self.assertEqual(git[-5:], ["config", "--includes", "--show-scope", "--get-regexp", runctl.ORIGIN_QUERY])
        self.assertIn("2>/dev/null", " ".join(git))

    def test_concurrent_requests_share_one_lookup(self):
        gate = threading.Event()
        r = Runner(gate=gate)
        c = controller(r)
        results = []
        threads = [threading.Thread(target=lambda: results.append(c.projects())) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        gate.set()
        settle(c)
        self.assertEqual(sum(1 for a in r.gh_calls() if a[0] != "env"), 1)
        self.assertTrue(all(x["loading"] for x in results))

    def test_cached_then_refreshed_when_old_or_when_the_plan_changes(self):
        now = [1000.0]
        r = Runner()
        c = controller(r, clock=lambda: now[0])
        settle(c)
        settle(c)
        self.assertEqual(len(r.gh_calls()), 1)
        c._plan_at = 2.0  # a new plan scan: checkouts may have changed
        settle(c)
        self.assertEqual(len(r.gh_calls()), 2)
        now[0] += runctl.GH_REPOS_TTL + 1
        settle(c)
        self.assertEqual(len(r.gh_calls()), 3)

    def test_old_list_is_kept_while_refreshing_and_when_refresh_fails(self):
        now = [1000.0]
        r = Runner()
        c = controller(r, clock=lambda: now[0])
        settle(c)
        now[0] += runctl.GH_REPOS_TTL + 1
        r.gh_rc, r.gh_out = 1, "token ghp_SECRET"
        res = settle(c)
        self.assertEqual(len(r.gh_calls()), 2)
        self.assertEqual(len(res["repos"]), 2)
        self.assertIn("could not list", res["error"])
        self.assertNotIn("SECRET", json.dumps(res))

    def test_a_failed_lookup_is_not_retried_at_once(self):
        now = [1000.0]
        r = Runner(gh_rc=1, gh_out="boom")
        c = controller(r, clock=lambda: now[0])
        settle(c)
        for _ in range(5):
            c.projects()
        self.assertEqual(len(r.gh_calls()), 1)
        now[0] += runctl.GH_RETRY_AFTER + 1
        settle(c)
        self.assertEqual(len(r.gh_calls()), 2)

    def test_failures_become_an_error_without_gh_text(self):
        for out, rc in (("token ghp_SECRET", 1), ("not json", 0), ("[]", 0)):
            res = settle(controller(Runner(gh_out=out, gh_rc=rc)))
            self.assertEqual(res["repos"], [])
            self.assertIn("could not list", res["error"])
            self.assertNotIn("SECRET", json.dumps(res))

    def test_one_git_timeout_leaves_the_rest_matched(self):
        err = (ALPHA, subprocess.TimeoutExpired("git", 5))
        res = settle(controller(Runner(git_error=err)))
        by = {x["name"]: x for x in res["repos"]}
        self.assertEqual(by["me/alpha"]["paths"], [COPY])
        self.assertIsNone(res["error"])

    def test_git_budget_ends_the_loop(self):
        with mock.patch.object(runctl, "GIT_ORIGIN_BUDGET", 0):
            res = settle(controller(Runner()))
        self.assertTrue(all(x["paths"] == [] for x in res["repos"]))
        self.assertIn("not matched", res["error"])

    def test_a_checkout_fetching_elsewhere_is_not_matched(self):
        r = Runner(effective={ALPHA: "https://mirror.internal/alpha"})
        by = {x["name"]: x for x in settle(controller(r))["repos"]}
        self.assertEqual(by["me/alpha"]["paths"], [COPY])
        r = Runner(origins={ALPHA: "https://github.com/me/alpha\nhttps://example.com/x\n"})
        by = {x["name"]: x for x in settle(controller(r))["repos"]}
        self.assertEqual(by["me/alpha"]["paths"], [])

    def test_old_mappings_are_not_offered_after_a_new_plan_scan(self):
        r = Runner()
        c = controller(r)
        settle(c)
        c._plan_at = 2.0
        gate = threading.Event()
        r.gate = gate
        during = c.projects()  # refreshing: the old list is shown, without checkouts
        self.assertTrue(during["loading"])
        self.assertEqual([x["name"] for x in during["repos"]], ["me/alpha", "me/gamma"])
        self.assertTrue(all(x["paths"] == [] for x in during["repos"]))
        gate.set()
        r.gh_rc, r.gh_out = 1, "boom"
        c._gh_failed = None
        failed = settle(c)
        self.assertTrue(all(x["paths"] == [] for x in failed["repos"]))
        self.assertIn("could not list", failed["error"])

    def test_a_odd_helper_answer_does_not_wedge_the_worker(self):
        for out in ('{"repos": [], "partial": null}', '{"repos": [1, {"name": 5}], "partial": 3}',
                    '{"repos": [{"name": "me/a"}], "partial": ["x"]}'):
            res = settle(controller(Runner(gh_out=out)))
            self.assertFalse(res["loading"], out)

    def test_a_newer_scan_does_not_wait_for_an_older_lookup(self):
        gate = threading.Event()
        r = Runner(gate=gate)
        c = controller(r)
        self.assertTrue(c.projects()["loading"])  # the lookup for scan 1.0 is stuck on the gate
        c._plan_at = 2.0
        self.assertTrue(c.projects()["loading"])
        self.assertEqual(c._gh_seq, 2)  # a second lookup started at once, for the new scan
        gate.set()
        settle(c)
        self.assertEqual(c._gh_cache[1], 2.0)
        self.assertEqual(len(r.gh_calls()), 2)

    def test_lookups_are_capped_and_a_failed_thread_start_is_not_stuck(self):
        gate = threading.Event()
        r = Runner(gate=gate)
        c = controller(r)
        for scan in (1.0, 2.0, 3.0, 4.0):
            c._plan_at = scan
            self.assertTrue(c.projects()["loading"])
        self.assertLessEqual(c._gh_running, runctl.GH_MAX_JOBS)
        gate.set()
        res = settle(c)  # the waiting scan gets its slot as the older ones end
        self.assertEqual(c._gh_cache[1], 4.0)
        self.assertFalse(res["loading"])
        c2 = controller(Runner())
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("no threads")):
            res = c2.projects()
        self.assertFalse(res["loading"])
        self.assertIn("could not start", res["error"])
        c2._gh_failed = None  # backoff over: it starts normally again
        self.assertFalse(settle(c2)["loading"])
        self.assertEqual(len(c2.projects()["repos"]), 2)

    def test_an_older_lookup_leaves_no_trace(self):
        c = controller(Runner(gh_rc=1, gh_out="boom"))
        c._gh_seq, c._gh_active = 5, True
        c._gh_job(1.0, [], seq=4)  # superseded: its failure is not recorded, its flag not cleared
        self.assertIsNone(c._gh_failed)
        self.assertIsNone(c._gh_error)
        self.assertTrue(c._gh_active)

    def test_enqueue_stages_the_verified_real_path_and_refuses_odd_ones(self):
        with tempfile.TemporaryDirectory() as d:
            real = os.path.realpath(d)
            a, link = os.path.join(real, "alpha"), os.path.join(real, "link")
            sibling = os.path.join(real, "alpha\n")  # a different checkout, name ends in a newline
            for path, url in ((a, "https://github.com/me/alpha"),
                              (sibling, "https://github.com/me/other")):
                os.mkdir(path)
                subprocess.run(["git", "-C", path, "init", "-q"], check=True)
                subprocess.run(["git", "-C", path, "remote", "add", "origin", url], check=True)
            os.symlink(a, link)
            c = runctl.RunController(real, gh_account="me")  # real git
            self.assertEqual(c._verified([link, "/x"], {link: "me/alpha"}), [a, "/x"])
            self.assertEqual(c._verified([a, link], {link: "me/alpha"}), [a])
            wrong = os.path.join(real, "wrong")
            os.symlink(sibling, wrong)  # resolves to a path holding a newline: refused outright
            with self.assertRaises(ValueError):
                c._verified([wrong], {wrong: "me/other"})
            with self.assertRaises(ValueError):
                c._verified([link], {link: "me/other"})

    def test_path_cleaning_is_linear_and_keeps_order(self):
        paths = [f"/p/{i % 40000}" for i in range(80000)]
        started = time.monotonic()
        clean = runctl._clean_paths(paths)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(clean[:3], ["/p/0", "/p/1", "/p/2"])
        self.assertEqual(len(clean), 40000)

    def test_enqueue_verification_is_bounded_and_waits_for_nothing_when_busy(self):
        r = Runner()
        c = controller(r)
        c._state = "running"
        with self.assertRaises(runctl.RunConflict):
            c.enqueue([ALPHA], {ALPHA: "me/alpha"})
        self.assertEqual(r.calls, [])  # refused before any git work
        c._state = "idle"
        many = {f"/w/{i}": "me/a" for i in range(250)}  # Select all on a big fleet
        r.origins.update({p: "https://github.com/me/a" for p in many})
        self.assertEqual(len(c._verified(list(many), many)), 250)
        r.calls.clear()
        gate = threading.Event()
        r.gate = gate
        held = [threading.Thread(target=lambda: c._verified([ALPHA], {ALPHA: "me/alpha"})) for _ in range(2)]
        for t in held:
            t.start()
        time.sleep(0.1)
        with self.assertRaises(runctl.RunConflict):  # only two verifications at a time
            c._verified([ALPHA], {ALPHA: "me/alpha"})
        gate.set()
        for t in held:
            t.join()
        with mock.patch.object(runctl, "VERIFY_BUDGET", 0), self.assertRaises(ValueError) as ctx:
            c._verified([ALPHA], {ALPHA: "me/alpha"})
        self.assertIn("took too long", str(ctx.exception))

    def test_enqueue_rechecks_a_github_ticked_checkout(self):
        r = Runner()
        c = controller(r)
        staged = []
        c._enqueue = lambda wanted: staged.append(wanted) or {"ok": True}
        c.enqueue([ALPHA], {ALPHA: "me/alpha"})
        c.enqueue([ALPHA, BETA], {ALPHA: "Me/Alpha"})
        self.assertEqual(staged, [[ALPHA], [ALPHA, BETA]])
        for paths, github in (([BETA], {BETA: "me/beta"}),        # not on github
                              ([ALPHA], {ALPHA: "me/gamma"}),     # another repo now
                              ([COPY], {ALPHA: "me/alpha"}),      # path was not requested
                              ([ALPHA], {ALPHA: 5})):
            with self.assertRaises(ValueError, msg=(paths, github)):
                c.enqueue(paths, github)
        self.assertEqual(len(staged), 2)
        r.origins[ALPHA] = "https://github.com/me/other"  # repointed since the list was built
        with self.assertRaises(ValueError):
            c.enqueue([ALPHA], {ALPHA: "me/alpha"})

    def test_git_failure_just_means_no_checkout(self):
        res = settle(controller(Runner(origins={})))
        self.assertTrue(all(x["paths"] == [] for x in res["repos"]))


class GhReposTests(unittest.TestCase):
    def test_listing_uses_the_pinned_enumeration(self):
        def fake(gh, cov, account):
            cov.unread.append("repo list org (boom)")
            return "me", ["me"], {"me/b": True, "me/a": False}, "ok"
        with mock.patch.object(gh_triage.Gh, "pin"), \
                mock.patch.object(gh_triage, "enumerate_repos", fake):
            out = gh_repos.listing("me", 5)
        self.assertEqual(out["repos"], [{"name": "me/a", "private": False},
                                        {"name": "me/b", "private": True}])
        self.assertEqual(out["partial"], ["repo list org (boom)"])

    def test_account_is_required_and_failure_exits_1(self):
        with self.assertRaises(SystemExit):
            gh_repos.main(["list"])
        with mock.patch.object(gh_repos, "listing", side_effect=gh_triage.Fatal("nope")):
            self.assertEqual(gh_repos.main(["list", "--account", "me"]), 1)


def runctl_body_limit():
    import webserver
    return webserver.ENQUEUE_BODY


class ProjectsEndpointTests(WebTestCase):
    run_factory = FakeRun

    def test_requires_the_token_and_the_host(self):
        resp, _ = self.request("GET", "/api/projects", token=False)
        self.assertEqual(resp.status, 403)
        resp, _ = self.request("GET", "/api/projects", host="evil.example:80")
        self.assertEqual(resp.status, 403)
        for site in ("cross-site", "same-site"):
            resp, _ = self.request("GET", "/api/projects", headers={"Sec-Fetch-Site": site})
            self.assertEqual(resp.status, 403, site)
        self.assertEqual(self.run.calls, [])

    def test_enqueue_passes_the_github_names_and_rejects_a_bad_list(self):
        body = {"paths": ["/a", "/b"], "github": ["me/alpha", None]}
        resp, _ = self.request("POST", "/api/enqueue", body)
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.run.calls, [("enqueue", ["/a", "/b"], {"/a": "me/alpha"})])
        for bad in ({"/a": "me/a"}, ["me/a"], ["me/a", 5], ["not a repo", None], ["../x/y", None], "me/a"):
            resp, _ = self.request("POST", "/api/enqueue", {"paths": ["/a", "/b"], "github": bad})
            self.assertEqual(resp.status, 400, bad)
        self.assertEqual(len(self.run.calls), 1)

    def test_select_all_on_a_big_fleet_fits_the_request_limit(self):
        paths = [f"/home/operator/workspace/company/platform/team-checkouts/service-{i:04d}" for i in range(400)]
        body = {"paths": paths, "github": [f"company/service-{i:04d}" for i in range(400)]}
        resp, _ = self.request("POST", "/api/enqueue", body)
        self.assertEqual(resp.status, 200)
        long = {"paths": [f"/p/{'x' * 130}-{i:04d}" for i in range(400)],
                "github": [f"company/service-{i:04d}" for i in range(400)]}
        self.assertGreater(len(json.dumps(long)), webserver.MAX_BODY)
        resp, _ = self.request("POST", "/api/enqueue", long)
        self.assertEqual(resp.status, 200)
        resp, _ = self.request("POST", "/api/enqueue", {"paths": ["/a"], "pad": "x" * runctl_body_limit()})
        self.assertEqual(resp.status, 400)  # still bounded

    def test_served(self):
        resp, raw = self.request("GET", "/api/projects")
        self.assertEqual(resp.status, 200)
        self.assertFalse(json.loads(raw)["enabled"])
        self.assertEqual(self.run.calls, [("projects",)])


class PageScriptTests(unittest.TestCase):
    def test_scripts_parse_and_are_served(self):
        if not HAS_NODE:
            self.skipTest("node is not installed")
        for name in ("run.js", "projects.js"):
            subprocess.run(["node", "--check", os.path.join(ROOT, "tui", "web", name)], check=True)
        import webserver
        self.assertIn("projects.js", webserver.STATIC_TYPES)
        with open(os.path.join(ROOT, "tui", "web", "index.html")) as fh:
            self.assertIn("/static/projects.js", fh.read())

    @unittest.skipUnless(HAS_NODE, "node is not installed")
    def test_merge_entries(self):
        r = node_pure("""process.stdout.write(JSON.stringify(mergeEntries(
  [{path:'/a',repo:'a',checked:false},{path:'/b',repo:'b',checked:true}],
  [{path:'/a',repo:'me/a',checked:true},{path:'/c',repo:'c',checked:false}])));""")
        self.assertEqual(r, [{"path": "/a", "repo": "a", "checked": True},
                             {"path": "/b", "repo": "b", "checked": True},
                             {"path": "/c", "repo": "c", "checked": False}])

    @unittest.skipUnless(HAS_NODE, "node is not installed")
    def test_payload_names_the_github_repo_only_for_github_ticks(self):
        r = node_pure("""process.stdout.write(JSON.stringify([
  enqueuePayload(mergeEntries([{path:'/a',repo:'a',checked:true}],
                              [{path:'/a',repo:'me/a',checked:false},
                               {path:'/b',repo:'me/b',gh:'me/b',checked:true}])),
  enqueuePayload([{path:'/a',repo:'a',checked:true}])]));""")
        self.assertEqual(r[0], {"paths": ["/a", "/b"], "github": [None, "me/b"]})  # /a is not ticked on GitHub
        self.assertEqual(r[1], {"paths": ["/a"]})

    @unittest.skipUnless(HAS_NODE, "node is not installed")
    def test_github_tick_alone_is_staged_and_select_all_applies_after_loading(self):
        with open(os.path.join(ROOT, "tui", "web", "projects.js")) as fh:
            src = fh.read()
        with open(os.path.join(ROOT, "tui", "web", "run.js")) as fh:
            js = fh.read()
        pure = js[js.index("// PURE-BEGIN"):js.index("// PURE-END")]
        script = pure + src + """
const boxes = [];
const mk = () => { const o = { type: "", checked: false, disabled: false,
  addEventListener() {}, setAttribute() {}, append() {}, appendChild(c) { return c; },
  replaceChildren() {} }; boxes.push(o); return o; };
var el = (tag) => (tag === "input" ? mk() : { append() {}, appendChild(c) { return c; },
  setAttribute() {}, replaceChildren() {} });
var $ = () => ({ replaceChildren() {}, appendChild(c) { return c; },
  querySelectorAll: () => [] });
var runUi = { allOn: false }, syncButtons = () => {}, runCall = async () => ({});
var document = { querySelectorAll: () => boxes };
renderProjects({ enabled: true, account: "me", loading: false, partial: [], repos: [
  { name: "me/a", private: true, paths: ["/a"] }, { name: "me/b", private: false, paths: [] }] });
boxes[0].checked = true;
const ticked = mergeEntries(
  [{ path: "/a", repo: "a", checked: false }, { path: "/x", repo: "x", checked: false }],
  githubEntries());
runUi.allOn = true;
boxes.length = 0;
renderProjects({ enabled: true, account: "me", loading: false, partial: [], repos: [
  { name: "me/a", private: true, paths: ["/a"] }, { name: "me/b", private: false, paths: [] }] });
const afterAll = boxes.map((b) => [b.checked, b.disabled]);
boxes[0].checked = false;  // untick by hand, then a poll rebuilds the rows
const rows = boxes.slice();
var $ = () => ({ replaceChildren() {}, appendChild(c) { return c; },
  querySelectorAll: () => rows });
boxes.length = 0;
renderProjects({ enabled: true, account: "me", loading: false, partial: [], repos: [
  { name: "me/a", private: true, paths: ["/a"] }, { name: "me/b", private: false, paths: [] }] });
const afterPoll = boxes.map((b) => b.checked);
boxes[0].checked = true;
runUi.allOn = false;
const rows2 = boxes.slice();
var $ = () => ({ replaceChildren() {}, appendChild(c) { return c; }, querySelectorAll: () => rows2 });
boxes.length = 0;
renderProjects({ enabled: true, account: "me", loading: false, partial: [], repos: [
  { name: "me/a", private: true, paths: ["/elsewhere"] }, { name: "me/b", private: false, paths: [] }] });
const moved = boxes.slice(0, 1).map((b) => b.checked);
// a row that was disabled (no checkout) while Select all was clicked, then got one
const rows3 = boxes.slice();
var $ = () => ({ replaceChildren() {}, appendChild(c) { return c; }, querySelectorAll: () => rows3 });
runUi.allOn = true;
boxes.length = 0;
renderProjects({ enabled: true, account: "me", loading: false, partial: [], repos: [
  { name: "me/a", private: true, paths: ["/elsewhere"] }, { name: "me/b", private: false, paths: ["/b"] }] });
const lateRow = [boxes[1].checked];
const live = ghUi.repos.length;
resetProjects();
process.stdout.write(JSON.stringify({ ticked, afterAll, afterPoll, moved, lateRow,
  reset: [ghUi.repos.length, live - 2] }));
"""
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
        data = json.loads(out)
        self.assertEqual(data["ticked"], [{"path": "/a", "repo": "a", "checked": True, "gh": "me/a"},
                                          {"path": "/x", "repo": "x", "checked": False}])
        self.assertEqual(data["afterAll"], [[True, False], [False, True]])
        self.assertEqual(data["afterPoll"], [False, False])  # the hand untick survives a poll
        self.assertEqual(data["moved"], [False])       # new paths: the old choice is not carried
        self.assertEqual(data["lateRow"], [True])      # a disabled row carried no choice; Select all applies
        self.assertEqual(data["reset"], [0, 0])        # a new plan clears the rows and the old list


if __name__ == "__main__":
    unittest.main()
