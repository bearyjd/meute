"""meute roadmap: the store and its commands, and the driver over the real runner.

The driver tests run the real bin/run.sh with the stub engines, git remote and gh of
tests/test_review_dispatch.sh and tests/test_publish_stage.sh: no network, no model.
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

MEUTE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MEUTE / "lib"))
import roadmap  # noqa: E402

TOKEN = "tok_TESTSECRETabcdefghij12345"
GH_WRAP = """#!/usr/bin/env bash
if [[ "$1 $2 $3" == "pr view -R" && "$*" == *mergeCommit* ]]; then
  [[ -f "$STUB_LOG/pr-state" ]] || { echo '{"state":"OPEN","statusCheckRollup":[]}'; exit 0; }
  cat "$STUB_LOG/pr-state"; exit 0
fi
exec "$(dirname "$0")/gh.real" "$@"
"""


class Base(unittest.TestCase):
    push = False

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="roadmap-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        subprocess.run(["bash", "-c", f"""
            REPO={str(MEUTE)!r}; FIXTURE="$1"
            source "$REPO/tests/test_review_dispatch.sh"; source "$REPO/tests/test_publish_stage.sh"
            review_fixture "$1" {str(self.push).lower()} claude; pubstage_stubs "$1"
            review_msg approve good > "$1/stub/msg"; echo f.txt > "$1/stub/edit"
        """, "-", str(self.root)], check=True, capture_output=True)
        (self.root / "stub" / "gh").rename(self.root / "stub" / "gh.real")
        (self.root / "stub" / "gh").write_text(GH_WRAP)
        (self.root / "stub" / "systemctl").write_text("#!/bin/sh\nexit 1\n")
        for name in ("gh", "systemctl"):
            (self.root / "stub" / name).chmod(0o755)
        for name in ("roadmap-build", "roadmap-plan", "roadmap-features"):
            os.symlink(MEUTE / "tasks" / f"{name}.md", self.root / "tasks" / f"{name}.md")
        self.manifest = self.root / "repos.yaml"
        self.change(lambda d: (
            d["tiers"].update(tier2={"tools": "Read,Grep,Glob", "permission_mode": "dontAsk", "writes_code": False,
                                      "network": "none"},
                               **{"tier2-web": {"tools": "Read,Grep,Glob,WebSearch,WebFetch", "permission_mode": "dontAsk",
                                                "allowed_tools": "WebSearch WebFetch(domain:*)", "writes_code": False,
                                                "runtime": "host"}}),
            d["tasks"].update({
                "roadmap-build": {"tier": "tier3", "template": "tasks/roadmap-build.md", "slots": ["weekly"],
                                  "requires_specced_ticket": True},
                "roadmap-plan": {"tier": "tier2", "template": "tasks/roadmap-plan.md", "slots": ["weekly"],
                                 "on_request": True},
                "roadmap-features": {"tier": "tier2-web", "template": "tasks/roadmap-features.md", "slots": ["weekly"],
                                     "on_request": True, "engine": "codex"}}),
            d["repos"][0].update(tasks=["t", "roadmap-build", "roadmap-plan", "roadmap-features"], default_branch="main", tickets=[])))
        (self.root / "loadavg").write_text("0.10 0.10 0.10 1/100 1\n")
        self.env = {"PATH": f"{self.root}/stub:{os.environ['PATH']}", "HOME": str(self.root),
                    "MEUTE_QUOTA_STUB": "100", "MEUTE_CODEX_QUOTA_CMD": "echo 100", "MEUTE_LOADAVG": f"{self.root}/loadavg",
                    "STUB_LOG": f"{self.root}/stublog", "STUB_REMOTES": f"{self.root}/remotes",
                    "STUB_REAL_GIT": shutil.which("git"), "STUB_TOKEN": TOKEN,
                    "MEUTE_PUBLISH_TOKEN_FILE": f"{self.root}/token"}
        if "PYTHONPATH" in os.environ:
            self.env["PYTHONPATH"] = os.environ["PYTHONPATH"]

    def change(self, how):
        data = yaml.safe_load(self.manifest.read_text())
        how(data)
        self.manifest.write_text(yaml.safe_dump(data, sort_keys=False))

    def meute(self, *args, status=0, stdin=None):
        done = subprocess.run([str(self.root / "bin" / "meute"), "roadmap", *args, "--json"], env=self.env,
                              capture_output=True, text=True, timeout=300, input=stdin)
        self.assertEqual(done.returncode, status, done.stdout + done.stderr)
        return json.loads(done.stdout) if args[0] != "run" else done.stdout + done.stderr

    def add(self, title="Add the thing", *more, repo="r"):
        return self.meute("add", repo, "--title", title, "--spec", "Build it. Done when: it is there.", *more)["ids"][0]

    def item(self, item_id="R-1"):
        return next(i for i in self.meute("status")["items"] if i["id"] == item_id)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root / "git-r"), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def engine_runs(self):
        path = self.root / "stub" / "nclaude"
        return int(path.read_text()) if path.exists() else 0


class Commands(Base):
    def test_an_empty_roadmap_reads_and_does_not_start(self):
        doc = self.meute("status")
        self.assertEqual((doc["desired"], doc["items"], doc["installed"], doc["finished"]), ("stopped", [], False, False))
        self.assertFalse((self.root / "state" / "roadmap.json").exists())
        self.assertEqual(self.meute("start", status=4)["error"], "nothing-to-do")

    def test_approval_is_of_what_was_read(self):
        self.add()
        rev = self.item()["rev"]
        self.meute("edit", "R-1", "--spec", "Something else")
        self.assertEqual(self.meute("approve", "R-1", "--expect", rev, status=3)["error"], "stale")
        self.assertEqual(self.item()["state"], "proposed")
        self.meute("approve", "R-1", "--expect", self.item()["rev"])
        self.assertEqual(self.item()["state"], "ready")
        self.meute("edit", "R-1", "--title", "Changed again")
        self.assertEqual(self.item()["state"], "proposed", "a changed item needs approval again")

    def test_approve_all_is_of_the_list_that_was_read(self):
        self.add("one")
        rev = self.meute("status")["proposed_rev"]
        self.add("two")
        self.assertEqual(self.meute("approve", "--all", "--expect", rev, status=3)["error"], "stale")
        self.meute("approve", "--all", "--expect", self.meute("status")["proposed_rev"])
        self.assertEqual({i["state"] for i in self.meute("status")["items"]}, {"ready"})

    def test_bad_input_changes_nothing(self):
        self.add()
        before = (self.root / "state" / "roadmap.json").read_text()
        for args, status in ((("add", "nope", "--title", "x", "--spec", "y"), 2), (("skip", "R-9"), 2),
                             (("retry", "R-1"), 4), (("approve", "../x"), 2), (("approve",), 2),
                             (("edit", "R-1", "--after", "R-1"), 2),
                             (("add", "r", "--title", "x" * 121, "--spec", "y"), 2),
                             (("add", "r", "--title", "x", "--spec", "y", "--after", "R-7"), 2)):
            self.assertFalse(self.meute(*args, status=status)["ok"], args)
        self.assertEqual((self.root / "state" / "roadmap.json").read_text(), before)

    def test_import_takes_open_boxes_once(self):
        listing = self.root / "plan.md"
        listing.write_text("# Plan\n- [x] done already\n- [ ] first\n  how to do it\n  - [ ] a detail\n- [ ] second\nprose\n")
        self.meute("import", "r", str(listing), "--chain")
        items = self.meute("status")["items"]
        self.assertEqual([i["title"] for i in items], ["first", "second"])
        self.assertIn("a detail", items[0]["spec"])
        self.assertEqual(items[1]["after"], ["R-1"])
        self.assertEqual(self.meute("import", "r", str(listing))["ids"], [])

    def test_setup_names_each_missing_setting(self):
        self.change(lambda d: (d["repos"][0].update(tasks=["t"], review=False), d["repos"][0].pop("default_branch")))
        self.add("x", "--approve")
        self.meute("start")
        problems = " ".join(self.meute("status")["setup"][0]["problems"])
        for word in ("roadmap-build", "review: true", "default_branch"):
            self.assertIn(word, problems)
        self.meute("run")
        self.assertEqual((self.item()["state"], self.engine_runs()), ("ready", 0))
        self.assertIn("setting up", self.meute("status")["wait"])

    def test_install_writes_the_driver_and_says_when_it_is_not_armed(self):
        def install(*verb):
            return subprocess.run([str(self.root / "bin" / "meute"), "roadmap", *verb], env=self.env,
                                  capture_output=True, text=True, timeout=60)
        self.assertEqual(install("install").returncode, 1, "no systemd: not armed")
        self.assertFalse(self.meute("status")["installed"])
        (self.root / "stub" / "systemctl").write_text(
            '#!/bin/sh\necho "$*" >> "$STUB_LOG/systemctl"\n[ "$2" != show ] || printf \'LoadState=loaded\\n'
            'UnitFileState=enabled\\nActiveState=active\\nSubState=waiting\\n'
            'NextElapseUSecRealtime=Wed 2026-12-23 10:00:00 UTC\\n\'\n')
        done = install("install")
        self.assertEqual(done.returncode, 0, done.stderr)
        units = self.root / ".config" / "systemd" / "user"
        self.assertIn(f"ExecStart={self.root}/bin/meute roadmap run\n", (units / "meute-roadmap.service").read_text())
        self.assertTrue(self.meute("status")["installed"])
        if shutil.which("systemd-analyze"):
            when = next(line for line in (units / "meute-roadmap.timer").read_text().splitlines() if "OnCalendar" in line)
            subprocess.run(["systemd-analyze", "calendar", when.partition("=")[2]], check=True, capture_output=True)
        self.add("x", "--approve")
        self.assertIn("started", self.meute("start")["message"])
        self.assertIn("--user start --no-block meute-roadmap.service", (self.root / "stublog" / "systemctl").read_text())
        self.assertEqual(install("uninstall").returncode, 0)
        self.assertEqual(list(units.iterdir()), [])
        self.assertEqual(len(self.meute("status")["items"]), 1, "the roadmap itself is kept")

    def test_the_timers_never_run_a_roadmap_ticket_or_a_plan(self):
        self.add("x", "--approve")
        store = roadmap.Store(str(self.root))
        roadmap.Driver(store, str(self.manifest)).ticket(store.read()["items"][0])
        def queue(*scope):
            out = subprocess.run([sys.executable, str(MEUTE / "lib" / "manifest.py"), "queue", str(self.manifest),
                                  "weekly", *scope], capture_output=True, text=True, check=True).stdout
            return [json.loads(line)["task"] for line in out.splitlines()]
        self.assertEqual(sorted(queue()), ["roadmap-build", "roadmap-features", "roadmap-plan"])
        self.assertEqual(queue("--no-roadmap"), [])
        self.assertEqual(queue("--ticket", "r/RM-1"), ["roadmap-build"])
        self.change(lambda d: d["repos"][0].update(enabled=False))
        self.assertEqual(queue("--ticket", "r/RM-1"), [], "a repo switched off rests its roadmap too")
        self.assertEqual(queue("--ticket", "r/RM-1", "--off"), ["roadmap-build"])
        self.assertEqual(queue("--no-roadmap", "--off"), [])
        self.assertIn("meute repos on r", str(self.meute("status")["setup"]))
        self.change(lambda d: d["repos"][0].pop("enabled"))
        subprocess.run([str(self.root / "bin" / "run.sh"), "weekly"], env=self.env, capture_output=True, timeout=120)
        self.assertEqual(self.engine_runs(), 0)


class Local(Base):
    """push off: the human merges the branch by hand."""

    def test_the_whole_cycle_and_what_waits_for_it(self):
        self.add("first")
        self.add("second", "--after", "R-1")
        self.meute("start")
        self.meute("run")
        self.assertEqual(self.engine_runs(), 0, "nothing is built before it is approved")
        self.meute("approve", "--all")
        self.meute("run")
        first = self.item()
        self.assertEqual((first["state"], self.item("R-2")["state"]), ("merge", "ready"), first)
        self.assertEqual(self.item("R-2")["waits_for"], ["R-1"])
        self.assertEqual((self.engine_runs(), (self.root / "stub" / "ncodex").read_text().strip()), (1, "1"))
        self.assertIn("Done when: it is there.", (self.root / "stub" / "claude-prompt.1").read_text())
        self.assertIn("merge", self.meute("status")["wait"])
        self.git("merge", "-q", "--squash", first["branch"])
        self.git("commit", "-qm", "merged by a human")
        self.meute("run")
        self.assertEqual((self.item()["state"], self.item("R-2")["state"]), ("delivered", "merge"))
        self.assertNotIn(first["branch"], self.git("branch", "--list"), "the merged draft frees its slot")
        self.assertIn(self.item("R-2")["branch"], self.git("branch", "--list"))

    def test_paused_and_stopped_run_nothing(self):
        self.add("x", "--approve")
        for verb in ("pause", "stop"):
            self.meute("start")
            self.meute(verb)
            self.meute("run")
            self.assertEqual((self.item()["state"], self.engine_runs()), ("ready", 0))

    def test_the_gates_hold(self):
        self.add("x", "--approve")
        self.meute("start")
        self.env["MEUTE_QUOTA_STUB"] = "5"
        self.meute("run")
        self.assertEqual((self.item()["state"], self.engine_runs()), ("building", 0))
        self.assertIn("quota", self.meute("status")["wait"])
        self.env["MEUTE_QUOTA_STUB"] = "100"
        (self.root / "state" / "hold").write_text(f"hold\t{int(time.time()) + 999}\ta reason\n")
        self.meute("run")
        self.assertEqual(self.engine_runs(), 0)
        self.assertIn("paused", self.meute("status")["wait"])
        (self.root / "state" / "hold").unlink()
        self.meute("run")
        self.assertEqual(self.item()["state"], "merge")

    def test_a_build_that_changes_nothing_blocks_and_retry_starts_over(self):
        (self.root / "stub" / "edit").write_text("")
        self.add("x", "--approve")
        self.meute("start")
        self.meute("run")
        item = self.item()
        self.assertEqual((item["state"], self.engine_runs()), ("blocked", 1), item)
        self.assertTrue(item["report"])
        (self.root / "stub" / "edit").write_text("f.txt")
        self.meute("retry", "R-1")
        self.meute("run")
        self.assertEqual(self.item()["state"], "merge")

    def test_a_rejected_review_blocks_and_retry_tells_the_next_builder(self):
        good = (self.root / "stub" / "msg").read_text()
        (self.root / "stub" / "msg").write_text(good.replace("verdict: approve", "verdict: reject"))
        self.add("x", "--approve")
        self.meute("start")
        self.meute("run")
        item = self.item()
        self.assertEqual(item["state"], "blocked", item)
        (self.root / "stub" / "msg").write_text(good)
        self.meute("retry", "R-1")
        self.meute("run")
        self.assertEqual(self.item()["state"], "merge", self.item())
        self.assertNotEqual(self.item()["branch"], item["branch"], "the rejected branch is kept, not reused")
        self.assertIn("An earlier attempt ended", (self.root / "stub" / "claude-prompt.2").read_text())

    def test_a_second_resolve_round_is_walked_to_the_merge(self):
        self.change(lambda d: d["repos"][0].update(resolve_rounds=2))
        good = (self.root / "stub" / "msg").read_text()
        changes = good.replace("verdict: approve\nfindings:", "verdict: changes\nfindings:\n  - f.txt:1 fix it")
        for name in ("msg.1", "msg.2"):
            (self.root / "stub" / name).write_text(changes)
        self.add("x", "--approve")
        self.meute("start")
        self.meute("run")
        self.assertEqual((self.item()["state"], self.engine_runs()), ("merge", 3), self.item())
        said = [e["text"] for e in self.meute("status")["events"]]
        self.assertIn("resolve: second resolve round", said)
        self.assertIn("review-2: second resolve round", said)

    def test_the_second_round_is_marked_when_the_stage_name_is_unchanged(self):
        # Timer fires can advance a ticket two stages while the roadmap is paused.
        self.add("x", "--approve")
        store = roadmap.Store(str(self.root))
        driver = roadmap.Driver(store, str(self.manifest))
        for stored, row in (("resolve", "resolve-2"), ("review-2", "review-3")):
            with store.edit() as doc:
                item = roadmap.find(doc, "R-1")
                item["ticket"] = "t"
                roadmap.move(doc, item, stored)
            (self.root / "state" / "stages").write_text(f"r/t\t{row}\tmeute/t\tb\tx\tclaude\t{'7' * 40}\n")
            driver.refresh()
            self.assertEqual((self.item()["state"], self.item()["reason"]), (stored, "second resolve round"), row)
            self.assertIsNone(driver.observe(roadmap.find(store.read(), "R-1")), "seen once, it is no longer news")

    def test_stop_ends_the_engine_and_start_runs_the_step_again(self):
        stub = self.root / "stub" / "claude"
        body = stub.read_text()
        stub.write_text(body.replace('n=$((', 'if [[ -f "$here/slow" ]]; then echo $$ > "$here/pid"; exec sleep 300; fi\nn=$((', 1))
        (self.root / "stub" / "slow").touch()
        self.add("x", "--approve")
        self.meute("start")
        driver = subprocess.Popen([str(self.root / "bin" / "meute"), "roadmap", "run"], env=self.env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(driver.kill)
        pid_file, deadline = self.root / "stub" / "pid", time.time() + 90
        while not (pid_file.exists() and pid_file.read_text().strip()) and time.time() < deadline:
            time.sleep(0.2)
        pid = int(pid_file.read_text())
        doc = self.meute("status")
        self.assertEqual((doc["working_on"]["item"], doc["driver_running"]), ("R-1", True))
        self.meute("stop")
        driver.wait(60)
        self.assertFalse(roadmap.alive(pid), "the engine outlived the stop")
        doc = self.meute("status")
        self.assertEqual((doc["driver_running"], doc["desired"], doc["items"][0]["state"]), (False, "stopped", "building"))
        (self.root / "stub" / "slow").unlink()
        self.meute("start")
        self.meute("run")
        self.assertEqual(self.item()["state"], "merge")

    def test_a_plan_proposes_and_never_approves(self):
        report = "## Summary\nplanned\n\n## Items\n\n```json\n" + json.dumps({"items": [
            {"title": "One", "spec": "Do one", "after": []}, {"title": "Two", "spec": "Do two", "after": [0, 7]}]}) + "\n```\n"
        (self.root / "stub" / "plan.txt").write_text(report)
        stub = self.root / "stub" / "claude"
        stub.write_text(stub.read_text().replace(
            "jq -n '{is_error:false", "[[ ! -f \"$here/plan.txt\" ]] || { jq -n --rawfile r \"$here/plan.txt\" "
            "'{is_error:false,result:$r,total_cost_usd:0,num_turns:1}'; exit 0; }\njq -n '{is_error:false", 1))
        (self.root / "stub" / "edit").write_text("")
        self.meute("plan", "r")
        self.meute("run")
        doc = self.meute("status")
        self.assertEqual(doc["plan"]["state"], "done", doc["plan"])
        self.assertEqual([(i["title"], i["state"], i["after"]) for i in doc["items"]],
                         [("One", "proposed", []), ("Two", "proposed", ["R-1"])])
        (self.root / "stub" / "plan.txt").write_text("## Summary\nno list\n")
        self.meute("plan", "r")
        self.meute("run")
        self.assertEqual(self.meute("status")["plan"]["state"], "failed")

    def test_new_features_are_researched_proposed_approved_and_built(self):
        good = (self.root / "stub" / "msg").read_text()
        (self.root / "stub" / "msg").write_text("## Summary\nx\n\n```json\n" + json.dumps({"items": [
            {"title": "Export as CSV", "spec": "Why: https://example.invalid/csv", "after": []}]}) + "\n```\n")
        skipped = self.add("An idea nobody wanted")
        self.meute("skip", skipped)
        self.assertIn("research new features", self.meute("discover", "r")["message"])
        self.meute("run")
        doc = self.meute("status")
        self.assertEqual((doc["plan"]["state"], doc["plan"]["kind"]), ("done", "discover"), doc["plan"])
        self.assertEqual([(i["title"], i["state"]) for i in doc["items"]][1:], [("Export as CSV", "proposed")])
        self.assertIn("web_search=live", (self.root / "stub" / "codex-argv.1").read_text())
        self.assertIn("An idea nobody wanted (skipped)", (self.root / "stub" / "codex-prompt.1").read_text())
        self.assertEqual(self.engine_runs(), 0, "a proposal is not an approval")
        (self.root / "stub" / "msg").write_text(good)
        self.meute("approve", "--all")
        self.meute("start")
        self.meute("run")
        self.assertEqual(self.item("R-2")["state"], "merge", self.item("R-2"))
        self.assertNotIn("web_search", (self.root / "stub" / "codex-argv.2").read_text(), "a review gets no web")


class Deliver(Base):
    """A merged PR has an item's work, but not from the branch Meute built."""

    def built(self):
        self.change(lambda d: d["repos"][0].update(repo="owner/name"))
        self.add("x", "--approve")
        self.add("next", "--after", "R-1")
        self.meute("start")
        self.meute("run")
        item = self.item()
        self.assertEqual(item["state"], "merge", item)
        return item

    def github(self, **said):
        (self.root / "stublog").mkdir(exist_ok=True)
        (self.root / "stublog" / "pr-state").write_text(json.dumps(
            {"state": "MERGED", "baseRefName": "main", "title": "Reworked", "mergeCommit": {"oid": self.git("rev-parse", "main")},
             **said}))

    def test_a_reworked_item_is_delivered_and_frees_its_place(self):
        item = self.built()
        head = self.git("rev-parse", item["branch"])
        self.assertIn("deliver", item["actions"])
        self.github()
        said = self.meute("deliver", "R-1", "--pr", "42")["message"]
        for part in ("owner/name#42", "Reworked", item["branch"], head):
            self.assertIn(part, said)
        now = self.item()
        self.assertEqual((now["state"], now["needs_pull"], now["pr_url"], now["actions"]),
                         ("delivered", False, "https://github.com/owner/name/pull/42", []))
        self.assertEqual(self.item("R-2")["waits_for"], [])
        self.assertNotIn(item["branch"], self.git("branch", "--list"))
        self.assertEqual(self.meute("deliver", "R-1", "--pr", "42", status=4)["error"], "state")

    def test_what_waits_for_it_waits_for_the_pull(self):
        self.built()
        self.github(mergeCommit={"oid": "f" * 40})
        self.meute("deliver", "R-1", "--pr", "https://github.com/Owner/name/pull/42")
        self.assertEqual((self.item()["needs_pull"], self.item("R-2")["waits_for"]), (True, ["R-1"]))

    def test_a_skipped_item_can_be_corrected_and_the_remote_names_the_repo(self):
        self.built()
        self.meute("skip", "R-1")
        self.github()
        self.change(lambda d: d["repos"][0].pop("repo"))
        self.assertEqual(self.meute("deliver", "R-1", "--pr", "42", status=4)["error"], "setup")
        self.git("remote", "add", "origin", "git@github.com:owner/name.git")
        self.meute("deliver", "R-1", "--pr", "#42")
        self.assertEqual(self.item()["state"], "delivered")

    def test_a_branch_that_moved_is_kept(self):
        item = self.built()
        self.git("branch", "-f", item["branch"], "main")
        self.github()
        self.assertIn("was kept", self.meute("deliver", "R-1", "--pr", "42")["message"])
        self.assertIn(item["branch"], self.git("branch", "--list"))

    def test_without_proof_of_the_merge_nothing_changes(self):
        item = self.built()
        path = self.root / "state" / "roadmap.json"
        before = path.read_text()
        for said, error in (({"state": "OPEN"}, "not-merged"), ({"state": "CLOSED"}, "not-merged"),
                            ({"baseRefName": "other"}, "not-merged"), ({"mergeCommit": None}, "github")):
            self.github(**said)
            self.assertEqual(self.meute("deliver", "R-1", "--pr", "42", status=4)["error"], error, said)
        (self.root / "stublog" / "pr-state").write_text("not json")
        self.assertEqual(self.meute("deliver", "R-1", "--pr", "42", status=4)["error"], "github")
        self.github()
        for pr in ("0", "-R", "42x", "https://github.com/other/name/pull/42", "https://example.com/owner/name/pull/42"):
            self.assertEqual(self.meute("deliver", "R-1", f"--pr={pr}", status=2)["error"], "invalid", pr)
        self.assertEqual(self.meute("deliver", "R-2", "--pr", "42", status=4)["error"], "state", "never built")
        self.assertEqual(path.read_text(), before)
        self.assertIn(item["branch"], self.git("branch", "--list"))

    def test_later_only_notes_it_and_the_driver_checks(self):
        item = self.built()
        self.meute("pause")
        (self.root / "stublog").mkdir(exist_ok=True)
        (self.root / "stublog" / "pr-state").write_text("not json")
        self.meute("deliver", "R-1", "--pr", "42", "--later")
        self.assertEqual((self.item()["state"], self.item()["delivery"]["state"]), ("merge", "waiting"))
        self.meute("run")
        self.assertEqual(self.item()["delivery"]["state"], "waiting", "no answer is tried again")
        self.assertIn("no answer", self.item()["delivery"]["message"])
        self.github()
        self.meute("run")
        now = self.item()
        self.assertEqual((now["state"], now["delivery"]), ("delivered", None))
        self.assertNotIn(item["branch"], self.git("branch", "--list"))

    def test_later_says_why_it_was_refused_and_asks_no_more(self):
        self.built()
        self.github(state="OPEN")
        self.meute("deliver", "R-1", "--pr", "42", "--later")
        self.meute("run")
        self.assertEqual(self.item()["delivery"]["state"], "refused")
        self.assertIn("not merged", self.item()["delivery"]["message"])
        self.github()
        self.meute("run")
        self.assertEqual(self.item()["state"], "merge")

    def test_later_is_dropped_when_the_item_moves_and_checks_what_it_can(self):
        self.built()
        self.github()
        self.assertEqual(self.meute("deliver", "R-1", "--pr", "x", "--later", status=2)["error"], "invalid")
        self.assertEqual(self.meute("deliver", "R-2", "--pr", "42", "--later", status=4)["error"], "state")
        self.meute("deliver", "R-1", "--pr", "42", "--later")
        self.meute("skip", "R-1")
        self.assertIsNone(self.item()["delivery"])
        self.meute("run")
        self.assertEqual(self.item()["state"], "skipped")

    def test_a_retry_meanwhile_wins(self):
        self.built()
        store = roadmap.Store(str(self.root))
        fleet = roadmap.Fleet(str(self.root), str(self.manifest))
        said = {"state": "MERGED", "baseRefName": "main", "title": "t", "mergeCommit": {"oid": "f" * 40}}

        def answer(*_args):
            with store.edit() as doc:
                roadmap.move(doc, roadmap.find(doc, "R-1"), "blocked", "changed meanwhile")
            return said
        with mock.patch.object(roadmap, "ask_pr", answer), self.assertRaises(roadmap.Refused) as caught:
            roadmap.deliver(store, fleet, "R-1", "42")
        self.assertEqual((caught.exception.code, self.item()["state"]), ("stale", "blocked"))


class Published(Base):
    push = True

    def test_to_a_draft_pr_and_on_when_a_human_merges(self):
        self.add("x", "--approve")
        self.meute("start")
        self.meute("run")
        item = self.item()
        self.assertEqual((item["state"], item["pr_url"]), ("merge", "https://github.com/owner/name/pull/7"), item)
        calls = (self.root / "stublog" / "gh-calls").read_text()
        self.assertIn("--draft", calls)
        self.assertNotIn("merge", calls)
        self.meute("run")
        self.assertEqual(self.item()["state"], "merge", "an open PR is not a delivery")
        state = self.root / "stublog" / "pr-state"
        state.write_text(json.dumps({"state": "MERGED", "mergeCommit": {"oid": "f" * 40}}))
        self.meute("run")
        self.assertEqual((self.item()["state"], self.item()["needs_pull"]), ("delivered", True))

    def test_a_closed_pr_blocks(self):
        self.add("x", "--approve")
        self.meute("start")
        self.meute("run")
        (self.root / "stublog" / "pr-state").write_text('{"state": "CLOSED"}')
        self.meute("run")
        self.assertEqual(self.item()["state"], "blocked")
        self.assertIn("closed", self.item()["reason"])


del Base

if __name__ == "__main__":
    unittest.main()
