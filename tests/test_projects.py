"""The Run tab's project selector: lib/gh_repos.py, RunController.projects(), GET /api/projects.
gh and git are faked; nothing reaches GitHub."""
import json
import os
import shutil
import sys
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
from webtest_helpers import FakeRun, WebTestCase, node_pure  # noqa: E402

ALPHA = "/work/alpha"
COPY = "/work/alpha copy"
BETA = "/work/beta"
LISTING = {"login": "me", "repos": [{"name": "me/alpha", "private": True},
                                    {"name": "me/gamma", "private": False}], "partial": []}


class Runner:
    def __init__(self, gh_out=None, gh_rc=0, origins=None):
        self.gh_out = json.dumps(LISTING) if gh_out is None else gh_out
        self.gh_rc, self.calls = gh_rc, []
        self.origins = origins if origins is not None else {
            ALPHA: "git@github.com:Me/alpha.git\n", COPY: "https://github.com/me/alpha\n",
            BETA: "https://example.com/me/beta.git\n"}

    def __call__(self, argv, cwd, out_path=None, timeout=None):
        self.calls.append(argv)
        if argv[0] == "git":
            path = argv[2]
            return (0, self.origins[path]) if path in self.origins else (128, "")
        return self.gh_rc, self.gh_out


def controller(runner, account="me", clock=lambda: 1000.0):
    c = runctl.RunController("/root", runner=runner, clock=clock, gh_account=account)
    c._plan_result = {"scan": "/work", "items": [{"path": p, "repo": os.path.basename(p), "task": "t"}
                                                  for p in (ALPHA, ALPHA, COPY, BETA)]}
    return c


class GithubNameTests(unittest.TestCase):
    def test_remote_forms(self):
        for url, want in (("git@github.com:Me/alpha.git", "me/alpha"),
                          ("https://github.com/me/alpha", "me/alpha"),
                          ("https://tok@github.com/me/alpha.git/", "me/alpha"),
                          ("ssh://git@github.com/me/a.b.git", "me/a.b")):
            self.assertEqual(runctl.github_name(url), want, url)
        for url in ("https://example.com/me/alpha", "https://github.com.evil.io/me/alpha",
                    "git@github.com:me", "", "file:///work/alpha"):
            self.assertIsNone(runctl.github_name(url), url)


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

    def test_matches_local_checkouts_by_origin(self):
        r = Runner()
        out = controller(r).projects()
        self.assertTrue(out["enabled"])
        by = {x["name"]: x for x in out["repos"]}
        self.assertEqual(by["me/alpha"]["paths"], [ALPHA, COPY])
        self.assertTrue(by["me/alpha"]["private"])
        self.assertEqual(by["me/gamma"]["paths"], [])
        gh_call = next(a for a in r.calls if a[0] != "git")
        self.assertEqual(gh_call[-3:], ["list", "--account", "me"])

    def test_list_is_cached_then_refreshed(self):
        now = [1000.0]
        r = Runner()
        c = controller(r, clock=lambda: now[0])
        c.projects()
        c.projects()
        self.assertEqual(sum(a[0] != "git" for a in r.calls), 1)
        now[0] += runctl.GH_REPOS_TTL + 1
        c.projects()
        self.assertEqual(sum(a[0] != "git" for a in r.calls), 2)

    def test_failures_become_an_error_without_gh_text(self):
        for out, rc in (("token ghp_SECRET", 1), ("not json", 0), ("[]", 0)):
            res = controller(Runner(gh_out=out, gh_rc=rc)).projects()
            self.assertEqual(res["repos"], [])
            self.assertIn("could not list", res["error"])
            self.assertNotIn("SECRET", json.dumps(res))

    def test_git_failure_just_means_not_cloned(self):
        res = controller(Runner(origins={})).projects()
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


class ProjectsEndpointTests(WebTestCase):
    run_factory = FakeRun

    def test_requires_the_token_and_the_host(self):
        resp, _ = self.request("GET", "/api/projects", token=False)
        self.assertEqual(resp.status, 403)
        resp, _ = self.request("GET", "/api/projects", host="evil.example:80")
        self.assertEqual(resp.status, 403)
        self.assertEqual(self.run.calls, [])

    def test_served(self):
        resp, raw = self.request("GET", "/api/projects")
        self.assertEqual(resp.status, 200)
        self.assertFalse(json.loads(raw)["enabled"])
        self.assertEqual(self.run.calls, [("projects",)])


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class GithubEntriesTests(unittest.TestCase):
    def test_page_scripts_parse_and_are_served(self):
        import subprocess
        for name in ("run.js", "projects.js"):
            path = os.path.join(ROOT, "tui", "web", name)
            subprocess.run(["node", "--check", path], check=True)
        import webserver
        self.assertIn("projects.js", webserver.STATIC_TYPES)
        self.assertIn("/static/projects.js", open(os.path.join(ROOT, "tui", "web", "index.html")).read())

    def test_one_entry_per_checkout_and_none_for_uncloned(self):
        r = node_pure("""const repos=[{name:'a',paths:['/x','/y']},{name:'b',paths:[]},{name:'c',paths:['/z']}];
process.stdout.write(JSON.stringify([githubEntries(repos,[true,true,false]), githubEntries(null,[]) ]));""")
        self.assertEqual(r[0], [{"path": "/x", "repo": "a", "checked": True},
                                {"path": "/y", "repo": "a", "checked": True},
                                {"path": "/z", "repo": "c", "checked": False}])
        self.assertEqual(r[1], [])


if __name__ == "__main__":
    unittest.main()
