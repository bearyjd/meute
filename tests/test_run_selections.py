"""lib/run_selections.py and `meute select`: immutable run selections (roadmap 3.2).

T2.1-T2.10 and T2.12 of the 3.2 brief. A selection is staged intent only:
nothing here may start, queue or consume a run.
"""

import ast
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import yaml

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE / "lib"))
import receipt_keys as rk  # noqa: E402
import run_selections as rs  # noqa: E402

NOW = 1_700_000_000  # in the past, so a live clock sees it expired
HEX64 = re.compile(r"[0-9a-f]{64}")
HEX32 = re.compile(r"[0-9a-f]{32}")
FLAG = {"m2_ack": True, "selftest": {"ok": True}}


def manifest_doc(repo_path):
    return {
        "version": 1,
        "tiers": {
            "tier2": {"tools": "Read,Grep,Glob", "permission_mode": "dontAsk",
                      "writes_code": False, "network": "none"},
            "tier2-web": {"tools": "Read,WebFetch", "permission_mode": "dontAsk",
                          "writes_code": False, "runtime": "host"},
            "tier2-shell": {"tools": "Read,Bash", "permission_mode": "dontAsk",
                            "writes_code": False, "network": "none"},
            "tier3": {"tools": "Read,Edit,Bash", "permission_mode": "acceptEdits",
                      "writes_code": True, "network": "none"},
        },
        "tasks": {
            "review": {"tier": "tier2", "template": "tmpl/review.md", "slots": ["daily"]},
            "weekly-review": {"tier": "tier2", "template": "tmpl/review.md", "slots": ["weekly"]},
            "web-review": {"tier": "tier2-web", "template": "tmpl/review.md"},
            "shell-review": {"tier": "tier2-shell", "template": "tmpl/review.md"},
            "write-fix": {"tier": "tier3", "template": "tmpl/review.md"},
            "enroll-only": {"tier": "tier2", "template": "tmpl/review.md", "portfolio": False},
            "ticketed": {"tier": "tier2", "template": "tmpl/review.md",
                         "requires_candidate_ticket": True},
            "unused": {"tier": "tier2", "template": "tmpl/review.md"},
        },
        "repos": [{"name": "alpha", "path": str(repo_path), "spec": "fixture",
                   "tasks": ["review", "weekly-review", "web-review", "shell-review",
                             "write-fix", "enroll-only", "ticketed"]}],
    }


def snapshot(directory, skip=("run-selections",)):
    """{relative path: (mode, bytes or None)} for everything under directory."""
    out = {}
    for base, dirs, files in os.walk(directory):
        dirs[:] = sorted(d for d in dirs if d not in skip)
        for name in dirs + files:
            path = os.path.join(base, name)
            st = os.lstat(path)
            body = Path(path).read_bytes() if stat.S_ISREG(st.st_mode) else None
            out[os.path.relpath(path, directory)] = (st.st_mode, body, st.st_mtime_ns)
    return out


class Fixture:
    def __init__(self, tc, repo_path=None):
        temp = tempfile.TemporaryDirectory()
        tc.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "meute"
        self.state = self.root / "state"
        self.state.mkdir(parents=True, mode=0o700)
        for d in ("bin", "lib"):
            (self.root / d).symlink_to(SOURCE / d, target_is_directory=True)
        (self.root / "tmpl").mkdir()
        (self.root / "tmpl" / "review.md").write_text("Review {{REPO_NAME}}\n")
        self.repo_path = repo_path or (self.root / "alpha")
        self.manifest = self.root / "repos.local.yaml"
        self.write_manifest(manifest_doc(self.repo_path))
        self.enable()
        self.sels = self.state / "run-selections"

    def write_manifest(self, doc):
        self.manifest.write_text(yaml.safe_dump(doc, sort_keys=False))

    def enable(self, body=FLAG):
        (self.state / "fleet-writes.enabled").write_text(json.dumps(body))

    def stage(self, now=NOW, **kw):
        args = dict(repo="alpha", task="review", slot="daily", operator="alice",
                    key="key-00000001")
        args.update(kw)
        return rs.stage(str(self.state), str(self.manifest), now=now, **args)

    def meute(self, *args, env=None, cwd=None):
        base = {k: v for k, v in os.environ.items() if not k.startswith("MEUTE_")}
        base.update(PYTHONDONTWRITEBYTECODE="1", MEUTE_SCOPE="off", MEUTE_TEST="1",
                    MEUTE_NOW=str(NOW))
        base.update(env or {})
        return subprocess.run([str(self.root / "bin" / "meute"), *args], cwd=cwd or self.root,
                              env=base, capture_output=True, text=True, timeout=60)


class StageRecordTest(unittest.TestCase):
    """T2.1: the record's fields, the default ttl, the domain and the hashes."""

    def setUp(self):
        self.fx = Fixture(self)

    def test_record_fields(self):
        code, body = self.fx.stage()
        self.assertEqual(code, 0, body)
        self.assertTrue(body["created"])
        self.assertEqual(body["status"], "staged")
        rec = body["selection"]
        self.assertEqual(set(rec), {
            "version", "selection_id", "operator", "request_key", "payload_sha256", "domain",
            "repo", "task", "slot", "product_task", "engine", "config_rev", "entry_digest",
            "created_at", "created_at_epoch", "expires_at", "expires_at_epoch", "ttl_s"})
        self.assertEqual(rec["version"], 1)
        self.assertEqual(rec["selection_id"],
                         rk.scope_hash("alice", "run.select", "key-00000001")[:32])
        self.assertTrue(HEX32.fullmatch(rec["selection_id"]))
        for field in ("payload_sha256", "config_rev", "entry_digest"):
            self.assertTrue(HEX64.fullmatch(rec[field]), field)
        self.assertEqual(rec["payload_sha256"], rk.payload_hash(
            {"op": "run.select", "repo": "alpha", "task": "review", "slot": "daily",
             "ttl_s": 900, "product_task": ""}))
        self.assertEqual(rec["domain"], os.path.realpath(self.fx.state))
        self.assertEqual((rec["operator"], rec["request_key"]), ("alice", "key-00000001"))
        self.assertEqual((rec["repo"], rec["task"], rec["slot"]), ("alpha", "review", "daily"))
        self.assertIsNone(rec["product_task"])
        self.assertEqual(rec["engine"], "claude")
        self.assertEqual(rec["ttl_s"], 900)
        self.assertEqual(rec["created_at_epoch"], NOW)
        self.assertEqual(rec["expires_at_epoch"], NOW + 900)
        self.assertEqual(rec["created_at"], "2023-11-14T22:13:20+00:00")
        self.assertEqual(body["run_id"],
                         hashlib.sha256(b"run\0" + rec["selection_id"].encode()).hexdigest()[:32])
        path = self.fx.sels / f"{rec['selection_id']}.json"
        self.assertEqual(json.loads(path.read_text()), rec)
        self.assertEqual(stat.S_IMODE(self.fx.sels.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(sorted(os.listdir(self.fx.sels)), [path.name])  # no temp left

    def test_product_task_and_ttl(self):
        code, body = self.fx.stage(product_task="web-app/42", ttl_s="15m")
        self.assertEqual(code, 0, body)
        self.assertEqual(body["selection"]["product_task"], "web-app/42")
        self.assertEqual(body["selection"]["ttl_s"], 900)
        for ttl, secs in (("1", 1), ("90s", 90), ("1h", 3600), (60, 60)):
            code, body = self.fx.stage(key=f"ttl-key-{secs:05d}", ttl_s=ttl)
            self.assertEqual((code, body["selection"]["ttl_s"]), (0, secs), ttl)

    def test_domain_is_the_real_state_dir(self):
        link = self.fx.root / "state-link"
        link.symlink_to(self.fx.state, target_is_directory=True)
        code, body = rs.stage(str(link), str(self.fx.manifest), repo="alpha", task="review",
                              slot="daily", operator="alice", key="key-00000001", now=NOW)
        self.assertEqual(code, 0, body)
        self.assertEqual(body["selection"]["domain"], os.path.realpath(self.fx.state))

    def test_symlinked_state_validates_against_meute_root(self):
        # MEUTE_ROOT/state is a symlink to another disk: domain is the real
        # state dir, but templates/stages resolve under MEUTE_ROOT, as run.sh does.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        elsewhere = Path(temp.name)
        real_state = elsewhere / "state-disk"
        os.rename(self.fx.state, real_state)
        self.fx.state.symlink_to(real_state, target_is_directory=True)
        # a decoy template beside the symlink target must not be hashed
        (elsewhere / "tmpl").mkdir()
        (elsewhere / "tmpl" / "review.md").write_text("decoy\n")
        code, body = self.fx.stage()
        self.assertEqual(code, 0, body)
        self.assertEqual(body["selection"]["domain"], os.path.realpath(real_state))
        _, ref = Fixture(self, repo_path=self.fx.repo_path).stage()
        self.assertEqual(body["selection"]["entry_digest"], ref["selection"]["entry_digest"])
        (elsewhere / "tmpl" / "review.md").unlink()
        (elsewhere / "tmpl").rmdir()
        out = self.fx.meute("select", "stage", "--repo", "alpha", "--task", "review",
                            "--slot", "daily", "--operator", "alice", "--key", "key-00000002")
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        self.assertTrue(json.loads(out.stdout)["created"])

    def test_cli_stage_and_show(self):
        out = self.fx.meute("select", "stage", "--repo", "alpha", "--task", "review",
                            "--slot", "daily", "--operator", "alice", "--key", "key-00000001",
                            "--ttl", "15m", "--product-task", "web-app/7")
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        body = json.loads(out.stdout)
        sel = body["selection"]
        self.assertEqual((sel["ttl_s"], sel["product_task"]), (900, "web-app/7"))
        self.assertEqual(sel["created_at_epoch"], NOW)
        shown = self.fx.meute("select", "show", sel["selection_id"], "--json")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertEqual(len(shown.stdout.splitlines()), 1)
        self.assertEqual(json.loads(shown.stdout)["selection"], sel)
        pretty = self.fx.meute("select", "show", sel["selection_id"])
        self.assertEqual(json.loads(pretty.stdout)["status"], "staged")
        # MEUTE_NOW is honoured only under MEUTE_TEST=1
        live = self.fx.meute("select", "show", sel["selection_id"], env={"MEUTE_TEST": "0"})
        self.assertEqual(json.loads(live.stdout)["status"], "expired")

    def test_cli_usage_is_exit_2(self):
        for argv in (("select",), ("select", "bogus"), ("select", "stage", "--repo", "alpha"),
                     ("select", "show"), ("select", "cancel", "0" * 32),
                     ("select", "stage", "--repo", "alpha", "--task", "review", "--slot",
                      "daily", "--operator", "alice", "--key", "key-00000001", "--extra")):
            out = self.fx.meute(*argv)
            self.assertEqual(out.returncode, 2, (argv, out.stdout, out.stderr))
            self.assertEqual(json.loads(out.stdout)["error"], "usage")
        self.assertFalse(self.fx.sels.exists())

    def test_cli_internal_error_is_not_exit_1(self):
        self.fx.state.chmod(0o500)  # run-selections/ cannot be created
        self.addCleanup(self.fx.state.chmod, 0o700)
        if os.access(self.fx.state, os.W_OK):
            self.skipTest("running as a user that ignores directory modes")
        out = self.fx.meute("select", "stage", "--repo", "alpha", "--task", "review",
                            "--slot", "daily", "--operator", "alice", "--key", "key-00000001")
        self.assertEqual((out.returncode, json.loads(out.stdout)["error"]), (70, "internal"))

    def test_help_lists_select(self):
        out = self.fx.meute("help")
        self.assertIn("select stage --repo R --task T --slot daily|weekly", out.stdout)
        self.assertIn("STARTS NOTHING", out.stdout)


class ImmutabilityTest(unittest.TestCase):
    """T2.2: written once; never rewritten, renamed or appended."""

    def setUp(self):
        self.fx = Fixture(self)

    def test_record_is_never_touched_again(self):
        code, body = self.fx.stage()
        sel_id = body["selection"]["selection_id"]
        path = self.fx.sels / f"{sel_id}.json"
        path.chmod(0o400)
        before = path.stat()
        data = path.read_bytes()
        real_open = os.open

        def no_write_open(p, flags, *a, **kw):
            if os.path.abspath(p) == str(path) and flags & (os.O_WRONLY | os.O_RDWR | os.O_APPEND):
                raise AssertionError("record opened for writing")
            return real_open(p, flags, *a, **kw)
        with mock.patch("os.open", no_write_open), \
                mock.patch("os.rename", side_effect=AssertionError("rename")), \
                mock.patch("os.replace", side_effect=AssertionError("replace")):
            self.assertEqual(self.fx.stage()[0], 0)
            self.assertEqual(self.fx.stage(now=NOW + 5000)[0], 0)
            self.assertEqual(rs.show(str(self.fx.state), sel_id, NOW)[0], 0)
            self.assertEqual(rs.cancel(str(self.fx.state), sel_id, "alice", NOW + 1)[0], 0)
            self.assertEqual(rs.cancel(str(self.fx.state), sel_id, "alice", NOW + 2)[0], 0)
        after = path.stat()
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual((after.st_ino, after.st_mtime_ns, after.st_size, stat.S_IMODE(after.st_mode)),
                         (before.st_ino, before.st_mtime_ns, before.st_size, 0o400))
        self.assertEqual(sorted(os.listdir(self.fx.sels)), [f"{sel_id}.cancelled", f"{sel_id}.json"])

    def test_cancel_marker_is_written_once(self):
        _, body = self.fx.stage()
        sel_id = body["selection"]["selection_id"]
        rs.cancel(str(self.fx.state), sel_id, "alice", NOW + 1)
        marker = self.fx.sels / f"{sel_id}.cancelled"
        marker.chmod(0o400)
        first = marker.read_bytes()
        code, again = rs.cancel(str(self.fx.state), sel_id, "alice", NOW + 99)
        self.assertEqual(code, 0)
        self.assertFalse(again["cancelled"])
        self.assertEqual(marker.read_bytes(), first)
        self.assertEqual(again["cancel"]["cancelled_at_epoch"], NOW + 1)

    def test_writer_uses_link_not_rename(self):
        calls = []
        real_link = os.link

        def spy(src, dst, *a, **kw):
            calls.append(os.path.basename(dst))
            return real_link(src, dst, *a, **kw)
        with mock.patch("os.link", spy), \
                mock.patch("os.rename", side_effect=AssertionError("rename")), \
                mock.patch("os.replace", side_effect=AssertionError("replace")):
            _, body = self.fx.stage()
        self.assertEqual(calls, [f"{body['selection']['selection_id']}.json"])


class IdempotencyTest(unittest.TestCase):
    """T2.3: same key + payload replays; anything else conflicts."""

    def setUp(self):
        self.fx = Fixture(self)

    def test_replay_conflict_and_retry_after_expiry_and_manifest_edit(self):
        code, first = self.fx.stage()
        self.assertEqual((code, first["created"]), (0, True))
        code, again = self.fx.stage(now=NOW + 10)
        self.assertEqual((code, again["created"]), (0, False))
        self.assertEqual(again["selection"], first["selection"])
        # expired AND the manifest changed: still the same record, created false
        doc = manifest_doc(self.fx.repo_path)
        doc["defaults"] = {"model": "opus"}
        del doc["tasks"]["unused"]
        self.fx.write_manifest(doc)
        code, late = self.fx.stage(now=NOW + 10_000)
        self.assertEqual((code, late["created"], late["status"]), (0, False, "expired"))
        self.assertEqual(late["selection"], first["selection"])
        # even when the task is no longer allowed at all
        doc["repos"][0]["tasks"] = ["weekly-review"]
        self.fx.write_manifest(doc)
        self.assertEqual(self.fx.stage(now=NOW + 20_000)[1]["created"], False)
        listing = sorted(os.listdir(self.fx.sels))
        for change in ({"task": "weekly-review", "slot": "weekly"}, {"slot": "weekly"},
                       {"ttl_s": 901}, {"product_task": "x/1"}):
            code, body = self.fx.stage(**change)
            self.assertEqual((code, body["error"]), (1, "key-conflict"), change)
        self.assertEqual(sorted(os.listdir(self.fx.sels)), listing)

    def test_other_operator_same_key_is_another_selection(self):
        _, a = self.fx.stage()
        _, b = self.fx.stage(operator="bob")
        self.assertTrue(b["created"])
        self.assertNotEqual(a["selection"]["selection_id"], b["selection"]["selection_id"])

    def test_lost_race_on_link_replays_or_conflicts(self):
        sel_id = rs.selection_id("alice", "key-00000001")
        real_link = os.link

        def racing_link(src, dst, *a, **kw):
            real_link(src, dst)  # the concurrent writer's identical record lands first
            raise FileExistsError(dst)
        with mock.patch("os.link", racing_link):
            code, body = self.fx.stage()
        self.assertEqual((code, body["created"]), (0, False))
        self.assertEqual(body["selection"]["selection_id"], sel_id)
        self.assertEqual(sorted(os.listdir(self.fx.sels)), [f"{sel_id}.json"])

    def test_damaged_record_is_a_conflict_and_left_alone(self):
        sel_id = rs.selection_id("alice", "key-00000001")
        self.fx.sels.mkdir(mode=0o700)
        damaged = self.fx.sels / f"{sel_id}.json"
        damaged.write_bytes(b"{not json")
        self.assertEqual(self.fx.stage()[1]["error"], "key-conflict")
        self.assertEqual(rs.show(str(self.fx.state), sel_id, NOW)[1]["error"], "unreadable")
        self.assertEqual(rs.cancel(str(self.fx.state), sel_id, "alice", NOW)[1]["error"],
                         "unreadable")
        self.assertEqual(damaged.read_bytes(), b"{not json")
        self.assertEqual(os.listdir(self.fx.sels), [damaged.name])


class SchedulerIsolationTest(unittest.TestCase):
    """T2.4: staging leaves the scheduler's state alone and takes no lock."""

    def setUp(self):
        self.fx = Fixture(self)
        st = self.fx.state
        (st / "cursor").write_text("daily\t3\n")
        (st / "log").write_text("2026-01-01\tstatus=ok\n")
        (st / "hold").write_text("x\n")
        (st / "plan-queue.json").write_text('{"version": 1, "entries": []}\n')
        (st / "stages").write_text("")
        (st / "reports").write_text("a/b#1\tnew\t\t\n")
        (st / "policy-override").write_text("quota_floor_percent\t1\t9999999999\twhy\n")

    def test_scheduled_state_unchanged_and_no_lock_waited_on(self):
        before = snapshot(self.fx.state)
        with open(self.fx.state / ".lock", "w") as lock, \
                open(self.fx.state / ".plan-lock", "w") as plan_lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            fcntl.flock(plan_lock, fcntl.LOCK_EX)
            started = time.monotonic()
            out = self.fx.meute("select", "stage", "--repo", "alpha", "--task", "review",
                                "--slot", "daily", "--operator", "alice", "--key", "key-00000001")
            elapsed = time.monotonic() - started
            self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
            started = time.monotonic()
            code, _ = self.fx.stage(key="key-00000002")
            self.assertEqual(code, 0)
            self.assertLess(time.monotonic() - started, 2.0)
        self.assertLess(elapsed, 2.0)
        after = snapshot(self.fx.state)
        before.pop(".lock", None), before.pop(".plan-lock", None)
        after.pop(".lock", None), after.pop(".plan-lock", None)
        self.assertEqual(after, before)
        self.assertEqual(set(os.listdir(self.fx.state)) - set(before) - {".lock", ".plan-lock"},
                         {"run-selections"})

    def test_module_calls_nothing_in_the_runner(self):
        tree = ast.parse((SOURCE / "lib" / "run_selections.py").read_text())
        for node in ast.walk(tree):  # code only: the docstrings may name the runner
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)) and node.body \
                    and isinstance(node.body[0], ast.Expr) \
                    and isinstance(node.body[0].value, ast.Constant):
                node.body = node.body[1:] or [ast.Pass()]
        text = ast.unparse(tree)
        for word in ("subprocess", "run.sh", "quota", "sweep", "hold_", "kv_set", "flock",
                     "fcntl", "os.environ["):
            self.assertNotIn(word, text, word)
        for script in [SOURCE / "bin" / "run.sh", *sorted((SOURCE / "lib").glob("*.sh"))]:
            self.assertNotIn("run-selections", script.read_text(), script)
            self.assertNotIn("run_selections", script.read_text(), script)


class RunnerDoesNotConsumeTest(unittest.TestCase):
    """T2.5: the runner's dry run and the real timer argv neither run nor consume it."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        repo = Path(temp.name) / "alpha"
        repo.mkdir()
        subprocess.run(["git", "init", "-qb", "main", repo], check=True)
        subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-qm", "initial", "--allow-empty"], check=True)
        self.fx = Fixture(self, repo_path=repo)
        stub = Path(temp.name) / "stub"
        stub.mkdir()
        self.engine_log = Path(temp.name) / "engine.log"
        (stub / "claude").write_text(f"""#!/usr/bin/env bash
if [[ "$*" == "auth status --json" ]]; then
  echo '{{"loggedIn":true,"authMethod":"claude.ai","subscriptionType":"max"}}'
else
  echo "$*" >> {self.engine_log}
  echo '{{"result":"## Summary\\nFixture report."}}'
fi
""")
        (stub / "claude").chmod(0o700)
        load = Path(temp.name) / "loadavg"
        load.write_text("0.10 0.10 0.10 1/100 1\n")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("MEUTE_")}
        self.env.update(PATH=f"{stub}{os.pathsep}{os.environ['PATH']}",
                        MEUTE_CLAUDE_QUOTA_CMD="echo 100", MEUTE_SCOPE="off",
                        MEUTE_LOADAVG=str(load), MEUTE_NCPU="4")

    def run_sh(self, *args):
        return subprocess.run([str(self.fx.root / "bin" / "run.sh"), *args], cwd=self.fx.root,
                              env=self.env, capture_output=True, text=True, timeout=60)

    def test_dry_run_and_timer_argv(self):
        code, body = self.fx.stage(now=int(time.time()))
        self.assertEqual(code, 0, body)
        sel_id = body["selection"]["selection_id"]
        record = (self.fx.sels / f"{sel_id}.json").read_bytes()
        dry = self.run_sh("daily", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        timer = self.run_sh("daily")  # lib/timers.sh: ExecStart=${MEUTE_ROOT}/bin/run.sh daily
        self.assertEqual(timer.returncode, 0, timer.stderr)
        self.assertTrue(self.engine_log.exists(), "the scheduled run itself should still happen")
        self.assertFalse((self.fx.state / "runs").exists())
        self.assertEqual(sorted(os.listdir(self.fx.sels)), [f"{sel_id}.json"])
        self.assertEqual((self.fx.sels / f"{sel_id}.json").read_bytes(), record)
        self.assertEqual(rs.status(str(self.fx.state), json.loads(record), int(time.time())),
                         "staged")
        for out in (dry, timer):
            self.assertNotIn(sel_id, out.stdout + out.stderr)
        log = (self.fx.state / "log").read_text()
        self.assertNotIn(sel_id, log)
        queue = self.fx.state / "plan-queue.json"
        self.assertFalse(queue.exists() and sel_id in queue.read_text())  # T2.10


class RejectionTest(unittest.TestCase):
    """T2.6: every rejection writes nothing."""

    def setUp(self):
        self.fx = Fixture(self)

    def assert_rejected(self, code, **kw):
        before = snapshot(self.fx.root, skip=())
        got, body = self.fx.stage(**kw)
        self.assertEqual((got, body.get("error")), (1, code), (kw, body))
        self.assertEqual(snapshot(self.fx.root, skip=()), before, kw)
        self.assertFalse(self.fx.sels.exists(), kw)

    def test_each_rejection(self):
        self.assert_rejected("not-enrolled", repo="beta")
        self.assert_rejected("task-not-allowed", task="unused")
        self.assert_rejected("task-not-allowed", task="no-such-task")
        self.assert_rejected("task-not-allowed", task="write-fix")
        self.assert_rejected("task-not-allowed", task="web-review")
        self.assert_rejected("task-not-allowed", task="shell-review")
        self.assert_rejected("task-not-allowed", task="enroll-only")
        self.assert_rejected("task-not-allowed", task="ticketed")
        self.assert_rejected("slot-not-allowed", task="review", slot="weekly")
        self.assert_rejected("slot-not-allowed", task="weekly-review", slot="daily")
        for bad in (dict(slot="monthly"), dict(operator="a b"), dict(operator="alice\n"),
                    dict(operator=""), dict(key="short"), dict(key="key-00000001\n"),
                    dict(key="k" * 129), dict(repo="../x"), dict(task="re view"),
                    dict(ttl_s=0), dict(ttl_s=3601), dict(ttl_s="2h"), dict(ttl_s="15x"),
                    dict(ttl_s=True), dict(ttl_s="-5"), dict(product_task="Web/1"),
                    dict(product_task="web"), dict(product_task="web/1\n"),
                    dict(product_task=""), dict(product_task="a" * 150 + "/" + "1" * 10),
                    dict(product_task="a/" + "1" * 160)):
            self.assert_rejected("bad-input", **bad)

    def test_manifest_that_does_not_load_writes_nothing(self):
        self.fx.manifest.write_text("version: 2\n")
        self.assert_rejected("not-enrolled")
        self.fx.manifest.write_text("version: 1\ntasks: [unclosed\n")
        self.assert_rejected("not-enrolled")
        self.fx.manifest.write_bytes(b"version: 1\n\xff\xfe\n")
        self.assert_rejected("not-enrolled")
        self.fx.manifest.unlink()
        self.assert_rejected("not-enrolled")

    def test_key_conflict_writes_nothing(self):
        self.fx.stage()
        before = snapshot(self.fx.root, skip=())
        code, body = self.fx.stage(slot="weekly", task="weekly-review")
        self.assertEqual((code, body["error"]), (1, "key-conflict"))
        self.assertEqual(snapshot(self.fx.root, skip=()), before)

    def test_cli_rejection_is_exit_1(self):
        out = self.fx.meute("select", "stage", "--repo", "beta", "--task", "review", "--slot",
                            "daily", "--operator", "alice", "--key", "key-00000001")
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertEqual(json.loads(out.stdout)["error"], "not-enrolled")
        out = self.fx.meute("select", "stage", "--repo", "alpha", "--task", "review", "--slot",
                            "daily", "--operator", "alice", "--key", "key-00000001",
                            "--ttl", "2h")
        self.assertEqual((out.returncode, json.loads(out.stdout)["error"]), (1, "bad-input"))
        self.assertFalse(self.fx.sels.exists())


class ExpiryTest(unittest.TestCase):
    """T2.7: ttl 60 is staged at +59 and expired at +61, and reading writes nothing."""

    def test_ttl_60(self):
        fx = Fixture(self)
        _, body = fx.stage(ttl_s=60)
        sel_id = body["selection"]["selection_id"]
        before = snapshot(fx.root, skip=())
        record = rs.load(str(fx.state), sel_id)
        self.assertEqual(rs.status(str(fx.state), record, NOW + 59), "staged")
        self.assertEqual(rs.status(str(fx.state), record, NOW + 61), "expired")
        self.assertEqual(rs.show(str(fx.state), sel_id, NOW + 59)[1]["status"], "staged")
        self.assertEqual(rs.show(str(fx.state), sel_id, NOW + 61)[1]["status"], "expired")
        for now, want in ((NOW + 59, "staged"), (NOW + 61, "expired")):
            out = fx.meute("select", "show", sel_id, "--json", env={"MEUTE_NOW": str(now)})
            self.assertEqual(json.loads(out.stdout)["status"], want)
        self.assertEqual(snapshot(fx.root, skip=()), before)

    def test_expiry_compares_epochs_not_strings(self):
        fx = Fixture(self)
        _, body = fx.stage(ttl_s=60)
        record = dict(body["selection"], expires_at="1970-01-01T00:00:00+00:00")
        self.assertEqual(rs.status(str(fx.state), record, NOW + 59), "staged")


class FingerprintTest(unittest.TestCase):
    """T2.8: config_rev and entry_digest change with what matters, and only that."""

    def setUp(self):
        self.fx = Fixture(self)
        self.n = 0

    def staged(self, **kw):
        self.n += 1
        code, body = self.fx.stage(key=f"fingerprint-{self.n:04d}", **kw)
        self.assertEqual(code, 0, body)
        return body["selection"]

    def test_sensitivity(self):
        base = self.staged()
        # unrelated manifest edit: config_rev moves, entry_digest does not
        doc = manifest_doc(self.fx.repo_path)
        del doc["tasks"]["unused"]
        self.fx.write_manifest(doc)
        unrelated = self.staged()
        self.assertNotEqual(unrelated["config_rev"], base["config_rev"])
        self.assertEqual(unrelated["entry_digest"], base["entry_digest"])
        # the policy override's bytes
        (self.fx.state / "policy-override").write_text("quota_floor_percent\t1\t9\tx\n")
        policy = self.staged()
        self.assertNotEqual(policy["config_rev"], unrelated["config_rev"])
        self.assertEqual(policy["entry_digest"], base["entry_digest"])
        # where the policy override is looked for
        code, body = self.fx.stage(key="fingerprint-path",
                                   policy_path=str(self.fx.root / "elsewhere"))
        self.assertNotEqual(body["selection"]["config_rev"], policy["config_rev"])
        # the template's bytes
        (self.fx.root / "tmpl" / "review.md").write_text("Review harder {{REPO_NAME}}\n")
        template = self.staged()
        self.assertNotEqual(template["entry_digest"], base["entry_digest"])
        self.assertEqual(template["config_rev"], policy["config_rev"])
        # the entry itself
        doc["defaults"] = {"model": "opus"}
        self.fx.write_manifest(doc)
        model = self.staged()
        self.assertNotEqual(model["entry_digest"], template["entry_digest"])
        doc["repos"][0]["path"] = "~/elsewhere"
        self.fx.write_manifest(doc)
        self.assertNotEqual(self.staged()["entry_digest"], model["entry_digest"])

    def test_config_rev_formula(self):
        rec = self.staged()
        policy_path = os.path.join(os.path.realpath(self.fx.state), "policy-override")
        want = hashlib.sha256(b"manifest\0" + self.fx.manifest.read_bytes() + b"\0policy\0"
                              + b"" + b"\0" + policy_path.encode()).hexdigest()
        self.assertEqual(rec["config_rev"], want)

    def test_independent_of_home_cwd_and_meute_root(self):
        doc = manifest_doc("~/src/$PROJ/alpha")
        self.fx.write_manifest(doc)
        env_before = dict(os.environ)
        cwd_before = os.getcwd()
        first = self.staged()
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        with mock.patch.dict(os.environ, {"HOME": other.name, "MEUTE_ROOT": other.name,
                                          "PROJ": "zzz", "MEUTE_MANIFEST": "/nope"}):
            os.chdir(other.name)
            try:
                second = self.staged()
            finally:
                os.chdir(cwd_before)
        self.assertEqual(dict(os.environ), env_before)
        for field in ("config_rev", "entry_digest", "domain", "engine"):
            self.assertEqual(first[field], second[field], field)
        # and through the CLI, from another cwd with another HOME and MEUTE_ROOT
        out = self.fx.meute("select", "stage", "--repo", "alpha", "--task", "review",
                            "--slot", "daily", "--operator", "alice", "--key", "fingerprint-cli",
                            env={"HOME": other.name, "MEUTE_ROOT": other.name, "PROJ": "q"},
                            cwd=other.name)
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        cli = json.loads(out.stdout)["selection"]
        for field in ("config_rev", "entry_digest", "domain"):
            self.assertEqual(cli[field], first[field], field)

    def test_environ_unchanged_by_every_call(self):
        before = dict(os.environ)
        _, body = self.fx.stage()
        sel_id = body["selection"]["selection_id"]
        rs.show(str(self.fx.state), sel_id, NOW)
        rs.cancel(str(self.fx.state), sel_id, "alice", NOW)
        self.fx.stage(repo="beta")
        self.assertEqual(dict(os.environ), before)


class CancelTest(unittest.TestCase):
    """T2.9: owner-only, idempotent, refused once consumed."""

    def setUp(self):
        self.fx = Fixture(self)
        _, body = self.fx.stage()
        self.id = body["selection"]["selection_id"]
        self.run_dir = self.fx.state / "runs" / body["run_id"]

    def cancel(self, operator="alice", now=NOW + 5):
        return rs.cancel(str(self.fx.state), self.id, operator, now)

    def test_owner_cancels_once(self):
        code, body = self.cancel()
        self.assertEqual((code, body["cancelled"], body["status"]), (0, True, "cancelled"))
        marker = self.fx.sels / f"{self.id}.cancelled"
        self.assertEqual(json.loads(marker.read_text()),
                         {"cancelled_at": "2023-11-14T22:13:25+00:00",
                          "cancelled_at_epoch": NOW + 5, "operator": "alice"})
        self.assertEqual(stat.S_IMODE(marker.stat().st_mode), 0o600)
        code, body = self.cancel(now=NOW + 50)
        self.assertEqual((code, body["cancelled"], body["status"]), (0, False, "cancelled"))
        self.assertEqual(rs.status(str(self.fx.state), rs.load(str(self.fx.state), self.id),
                                   NOW + 10_000), "cancelled")

    def test_other_operator_is_refused(self):
        code, body = self.cancel(operator="bob")
        self.assertEqual((code, body["error"]), (1, "operator-mismatch"))
        self.assertEqual(os.listdir(self.fx.sels), [f"{self.id}.json"])

    def test_consumed_is_refused(self):
        self.run_dir.mkdir(parents=True)
        code, body = self.cancel()
        self.assertEqual((code, body["error"]), (1, "consumed"))
        self.assertEqual(os.listdir(self.fx.sels), [f"{self.id}.json"])
        self.assertEqual(rs.show(str(self.fx.state), self.id, NOW)[1]["status"], "consumed")

    def test_run_claimed_during_cancel_wins(self):
        real_link = os.link

        def claim_then_link(src, dst, *a, **kw):
            self.run_dir.mkdir(parents=True)
            return real_link(src, dst, *a, **kw)
        with mock.patch("os.link", claim_then_link):
            code, body = self.cancel()
        self.assertEqual((code, body["error"]), (1, "consumed"))
        self.assertEqual(rs.show(str(self.fx.state), self.id, NOW)[1]["status"], "consumed")

    def test_unknown_and_malformed_ids(self):
        self.assertEqual(rs.cancel(str(self.fx.state), "0" * 32, "alice", NOW)[1]["error"],
                         "not-found")
        for bad in ("0" * 31, "G" * 32, "../" + "0" * 29, self.id.upper()):
            self.assertEqual(rs.cancel(str(self.fx.state), bad, "alice", NOW)[1]["error"],
                             "bad-input")
            self.assertEqual(rs.show(str(self.fx.state), bad, NOW)[1]["error"], "bad-input")
        self.assertEqual(rs.cancel(str(self.fx.state), self.id, "a b", NOW)[1]["error"],
                         "bad-input")

    def test_cancel_expired_selection(self):
        code, body = self.cancel(now=NOW + 10_000)
        self.assertEqual((code, body["status"]), (0, "cancelled"))

    def test_cli_cancel(self):
        out = self.fx.meute("select", "cancel", self.id, "--operator", "bob")
        self.assertEqual((out.returncode, json.loads(out.stdout)["error"]), (1, "operator-mismatch"))
        out = self.fx.meute("select", "cancel", self.id, "--operator", "alice")
        self.assertEqual(out.returncode, 0, out.stderr + out.stdout)
        self.assertEqual(json.loads(out.stdout)["status"], "cancelled")


class StagedSourceUntouchedTest(unittest.TestCase):
    """T2.10: tests/test_staged_source.py is unmodified by this slice."""

    def test_staged_source_unmodified(self):
        diff = subprocess.run(["git", "-C", str(SOURCE), "diff", "--quiet", "origin/main", "--",
                               "tests/test_staged_source.py"], capture_output=True)
        if diff.returncode == 128:
            self.skipTest("no origin/main to compare against")
        self.assertEqual(diff.returncode, 0, "test_staged_source.py was modified")


class WritesGateTest(unittest.TestCase):
    """T2.12: stage needs the owner's fleet-writes flag; show and cancel do not."""

    def setUp(self):
        self.fx = Fixture(self)

    def test_gate(self):
        _, body = self.fx.stage()
        sel_id = body["selection"]["selection_id"]
        flag = self.fx.state / "fleet-writes.enabled"
        for content in (None, "", "{", json.dumps({"m2_ack": True}),
                        json.dumps({"m2_ack": True, "selftest": {"ok": False}})):
            if content is None:
                flag.unlink()
            else:
                flag.write_text(content)
            before = snapshot(self.fx.root, skip=())
            # step 0: even a replay or a bad input answers writes-disabled
            for kw in ({}, {"key": "another-key-1"}, {"repo": "beta"}, {"slot": "monthly"}):
                code, out = self.fx.stage(**kw)
                self.assertEqual((code, out["error"]), (1, "writes-disabled"), kw)
            self.assertEqual(snapshot(self.fx.root, skip=()), before)
            self.assertEqual(rs.show(str(self.fx.state), sel_id, NOW)[0], 0)
        cli = self.fx.meute("select", "stage", "--repo", "alpha", "--task", "review",
                            "--slot", "daily", "--operator", "alice", "--key", "gate-key-01")
        self.assertEqual((cli.returncode, json.loads(cli.stdout)["error"]), (1, "writes-disabled"))
        code, out = rs.cancel(str(self.fx.state), sel_id, "alice", NOW)
        self.assertEqual((code, out["status"]), (0, "cancelled"))
        self.fx.enable()
        code, out = self.fx.stage(key="gate-key-01")
        self.assertEqual((code, out["created"]), (0, True))


if __name__ == "__main__":
    unittest.main()
