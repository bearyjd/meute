"""`meute budget` (lib/budget.py): one-line edits, refusals, concurrency, the audit log.

Nothing here touches a real manifest or a real state/: every test works in a
temporary directory that stands in for the checkout."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import manifest  # noqa: E402,F401  -- budget requires manifest imported first
import budget  # noqa: E402

MANIFEST_PY = os.path.join(ROOT, "lib", "manifest.py")

# A trimmed copy of the shape that matters: comments, an inline alert command,
# commented-out examples of both ceilings, a blank line inside the block.
BASE = """# my fleet
version: 1

policy:
  quota_floor_percent: 30   # keep a third back
  # weekly_cost_usd: 10.00
  # weekly_runs: 20
  weekly_cost_usd: 5.00   # the cap I chose
  alert_cmd: "curl -fsS --data-binary @- https://example.invalid/topic"

  branch_prefix: meute

tiers:
  tier2:
    description: Reports only.
    tools: "Read,Grep,Glob"
    permission_mode: dontAsk
    writes_code: false
    network: proxied

tasks:
  audit-security:
    tier: tier2
    template: tasks/audit-security.md
    slots: [weekly]

repos: []
"""


def run_cli(manifest_path, root, *args, expect_ok=True):
    env = dict(os.environ, MEUTE_ROOT=root)
    done = subprocess.run([sys.executable, MANIFEST_PY, *args], capture_output=True, text=True, env=env)
    if expect_ok:
        assert done.returncode == 0, done.stderr
    return done


class EditTextTests(unittest.TestCase):
    def test_replaces_the_line_and_keeps_everything_else(self):
        out = budget.edit_text(BASE, "weekly_cost_usd", "20.00")
        self.assertEqual(out, BASE.replace("5.00   #", "20.00 #"))
        self.assertIn("# weekly_cost_usd: 10.00", out)  # commented examples are left alone
        self.assertIn("# my fleet", out)
        self.assertEqual(out.count("\n"), BASE.count("\n"))

    def test_the_other_ceiling_is_dropped(self):
        text = BASE.replace("  weekly_cost_usd: 5.00   # the cap I chose\n", "  weekly_runs: 8\n")
        out = budget.edit_text(text, "weekly_cost_usd", "9.50")
        active = [line for line in out.splitlines() if line.strip().startswith("weekly_")]
        self.assertEqual(active, ["  weekly_cost_usd: 9.50"])

    def test_inserted_when_absent_with_the_blocks_indent(self):
        text = "policy:\n    quota_floor_percent: 30\nrepos: []\n"
        out = budget.edit_text(text, "weekly_runs", "7")
        self.assertEqual(out, "policy:\n    weekly_runs: 7\n    quota_floor_percent: 30\nrepos: []\n")

    def test_a_missing_policy_block_is_added(self):
        for text in ("repos: []\n", "repos: []", ""):
            out = budget.edit_text(text, "weekly_cost_usd", "3.00")
            self.assertTrue(out.endswith("policy:\n  weekly_cost_usd: 3.00\n"), repr(out))

    def test_inline_policy_is_refused(self):
        with self.assertRaises(manifest.ManifestError):
            budget.edit_text("policy: {quota_floor_percent: 30}\n", "weekly_runs", "7")

    def test_duplicates_collapse_to_one_line(self):
        text = "policy:\n  weekly_runs: 3\n  weekly_runs: 4\n"
        out = budget.edit_text(text, "weekly_runs", "9")
        self.assertEqual(out, "policy:\n  weekly_runs: 9\n")


class ParseAmountTests(unittest.TestCase):
    def test_good_values(self):
        self.assertEqual(budget.parse_amount("cost", "20"), "20.00")
        self.assertEqual(budget.parse_amount("cost", " 7.5 "), "7.50")
        self.assertEqual(budget.parse_amount("cost", "10000"), "10000.00")
        self.assertEqual(budget.parse_amount("runs", "012"), "12")

    def test_bad_values(self):
        for kind, text in (("cost", "0"), ("cost", "-1"), ("cost", "abc"), ("cost", "nan"),
                           ("cost", "inf"), ("cost", "1.234"), ("cost", "10000.01"), ("cost", ""),
                           ("runs", "0"), ("runs", "1.5"), ("runs", "-2"), ("runs", "1001"),
                           ("runs", "x"), ("bytes", "5")):
            with self.assertRaises(manifest.ManifestError, msg=(kind, text)):
                budget.parse_amount(kind, text)


class SetBudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.path = os.path.join(self.root, "repos.local.yaml")
        os.makedirs(os.path.join(self.root, "tasks"))
        with open(os.path.join(self.root, "tasks", "audit-security.md"), "w") as fh:
            fh.write("audit\n")
        with open(self.path, "w") as fh:
            fh.write(BASE)
        os.chmod(self.path, 0o640)

    def read(self, path=None):
        with open(path or self.path) as fh:
            return fh.read()

    def set(self, kind, amount, actor="cli", reason="", expected="", ok=True):
        return run_cli(self.path, self.root, "set-budget", self.path, kind, amount, actor, reason,
                       expected, expect_ok=ok)

    def test_set_changes_one_line_keeps_mode_and_writes_backup_and_log(self):
        done = self.set("cost", "20", actor="paseo:plugin", reason="raise\tfor  the week\n")
        out = json.loads(done.stdout)
        self.assertEqual((out["changed"], out["old"]["value"], out["new"]["value"]), (True, "5.00", "20.00"))
        self.assertEqual(self.read(), BASE.replace("5.00   #", "20.00 #"))
        self.assertEqual(self.read(self.path + ".bak"), BASE)
        self.assertEqual(oct(os.stat(self.path).st_mode & 0o777), "0o640")
        log = self.read(os.path.join(self.root, "state", budget.LOG_NAME)).splitlines()
        self.assertEqual(len(log), 1)
        when, actor, old, new, why = log[0].split("\t")
        self.assertEqual((actor, old, new, why), ("paseo:plugin", "cost:5.00", "cost:20.00", "raise for the week"))
        self.assertEqual(oct(os.stat(os.path.join(self.root, "state", budget.LOG_NAME)).st_mode & 0o777), "0o600")

    def test_same_value_writes_nothing(self):
        self.set("cost", "5")
        self.assertFalse(os.path.exists(self.path + ".bak"))
        self.assertFalse(os.path.exists(os.path.join(self.root, "state", budget.LOG_NAME)))
        self.assertFalse(json.loads(self.set("cost", "5.00").stdout)["changed"])

    def test_switching_to_runs_drops_the_cost_line(self):
        self.set("runs", "12")
        active = [l for l in self.read().splitlines() if l.strip().startswith("weekly_")]
        self.assertEqual(active, ["  weekly_runs: 12"])

    def test_expected_guards_against_a_concurrent_change(self):
        self.set("cost", "20", expected="cost:5.00")
        done = self.set("cost", "30", expected="cost:5.00", ok=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("changed meanwhile", done.stderr)
        self.assertIn("20.00", self.read())
        self.set("runs", "3", expected="cost:20.00")
        done = self.set("cost", "9", expected="none", ok=False)
        self.assertNotEqual(done.returncode, 0)

    def test_refusals_leave_the_manifest_alone(self):
        for kind, amount, actor in (("cost", "0", "cli"), ("cost", "1.234", "cli"), ("runs", "x", "cli"),
                                    ("cost", "5", "bad actor"), ("cost", "5", "x" * 65), ("gold", "5", "cli")):
            done = self.set(kind, amount, actor=actor, ok=False)
            self.assertNotEqual(done.returncode, 0, (kind, amount, actor))
        self.assertEqual(self.read(), BASE)
        self.assertFalse(os.path.exists(self.path + ".bak"))

    def test_the_tracked_schema_doc_is_refused(self):
        tracked = os.path.join(self.root, "repos.yaml")
        with open(tracked, "w") as fh:
            fh.write(BASE)
        alias = os.path.join(self.root, "alias.yaml")
        os.symlink(tracked, alias)
        for target in (tracked, alias):
            done = run_cli(target, self.root, "set-budget", target, "cost", "9", "cli", "", "", expect_ok=False)
            self.assertNotEqual(done.returncode, 0, target)
            self.assertIn("repos.yaml", done.stderr)
        self.assertEqual(self.read(tracked), BASE)

    def test_a_manifest_that_would_not_validate_is_refused(self):
        with open(self.path, "w") as fh:
            fh.write(BASE.replace("repos: []", "repos:\n  - name: ''\n"))
        before = self.read()
        done = self.set("cost", "20", ok=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.read(), before)

    def test_policy_forms_the_line_edit_misreads_are_refused_untouched(self):
        cases = {
            "quoted policy key": BASE.replace("policy:", '"policy":', 1),
            "block scalar mentioning the key": BASE.replace(
                '  alert_cmd: "curl -fsS --data-binary @- https://example.invalid/topic"',
                "  alert_cmd: >-\n    echo start\n    weekly_cost_usd: 8"),
            "crlf": BASE.replace("\n", "\r\n"),
        }
        for name, text in cases.items():
            with open(self.path, "w", newline="") as fh:
                fh.write(text)
            done = self.set("cost", "20", ok=False)
            self.assertNotEqual(done.returncode, 0, name)
            with open(self.path, newline="") as fh:
                self.assertEqual(fh.read(), text, name)

    def test_a_cost_with_extra_decimals_is_not_rounded_into_a_no_op(self):
        with open(self.path, "w") as fh:
            fh.write(BASE.replace("5.00   #", "5.004 #"))
        done = self.set("cost", "9", expected="cost:5.00", ok=False)
        self.assertNotEqual(done.returncode, 0)
        out = json.loads(self.set("cost", "5.00").stdout)
        self.assertTrue(out["changed"])
        self.assertEqual(out["old"]["value"], "5.004")

    def test_a_broken_audit_log_stops_the_change(self):
        os.makedirs(os.path.join(self.root, "state", budget.LOG_NAME))
        done = self.set("cost", "20", ok=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.read(), BASE)

    def test_control_characters_in_the_reason_do_not_reach_the_log(self):
        self.set("cost", "20", reason="a\x1b[2Kb")
        row = self.read(os.path.join(self.root, "state", budget.LOG_NAME))
        self.assertNotIn("\x1b", row)

    def test_simultaneous_sets_never_corrupt_the_file(self):
        results = []

        def one(amount):
            results.append(self.set("cost", amount, ok=False).returncode)
        threads = [threading.Thread(target=one, args=(str(n),)) for n in range(6, 14)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count(0), 8)
        text = self.read()
        active = [l for l in text.splitlines() if l.strip().startswith("weekly_cost_usd")]
        self.assertEqual(len(active), 1)
        self.assertIn("# the cap I chose", text)
        rows = self.read(os.path.join(self.root, "state", budget.LOG_NAME)).splitlines()
        self.assertEqual(len(rows), 8)  # one audit row per change, none lost
        self.assertEqual(len([r for r in rows]), 8)


# The tracked schema doc a missing repos.local.yaml starts from: no ceiling of its own.
TRACKED = BASE.replace("  weekly_cost_usd: 5.00   # the cap I chose\n", "")


class CreateLocalManifestTests(unittest.TestCase):
    """`set-budget` on a repos.local.yaml that does not exist yet creates it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.path = os.path.join(self.root, "repos.local.yaml")
        self.tracked = os.path.join(self.root, "repos.yaml")
        os.makedirs(os.path.join(self.root, "tasks"))
        with open(os.path.join(self.root, "tasks", "audit-security.md"), "w") as fh:
            fh.write("audit\n")
        with open(self.tracked, "w") as fh:
            fh.write(TRACKED)

    def read(self, path):
        with open(path) as fh:
            return fh.read()

    def set(self, path=None, kind="cost", amount="12", expected="", ok=True):
        path = path or self.path
        return run_cli(path, self.root, "set-budget", path, kind, amount, "cli", "first", expected, expect_ok=ok)

    def test_creates_it_from_the_tracked_doc_private_with_no_backup(self):
        out = json.loads(self.set().stdout)
        self.assertEqual((out["changed"], out["created"], out["old"]["kind"], out["new"]["value"]),
                         (True, True, None, "12.00"))
        self.assertEqual(self.read(self.path), budget.edit_text(TRACKED, "weekly_cost_usd", "12.00"))
        self.assertEqual(oct(os.stat(self.path).st_mode & 0o777), "0o600")
        self.assertFalse(os.path.exists(self.path + ".bak"))
        self.assertEqual(self.read(self.tracked), TRACKED)  # the tracked doc is never written
        row = self.read(os.path.join(self.root, "state", budget.LOG_NAME)).splitlines()
        self.assertEqual([c for i, c in enumerate(row[0].split("\t")) if i > 0],
                         ["cli", "none", "cost:12.00", "first"])

    def test_a_second_set_is_an_ordinary_change_with_a_backup(self):
        self.set()
        first = self.read(self.path)
        out = json.loads(self.set(amount="30").stdout)
        self.assertEqual((out["changed"], out["created"]), (True, False))
        self.assertEqual(self.read(self.path + ".bak"), first)

    def test_a_refused_set_creates_nothing(self):
        for kind, amount, expected in (("cost", "0", ""), ("cost", "5", "cost:9.00"), ("gold", "5", "")):
            self.assertNotEqual(self.set(kind=kind, amount=amount, expected=expected, ok=False).returncode, 0)
        self.assertFalse(os.path.exists(self.path))
        self.assertFalse(os.path.exists(os.path.join(self.root, "state", budget.LOG_NAME)))

    def test_a_broken_audit_log_creates_nothing(self):
        os.makedirs(os.path.join(self.root, "state", budget.LOG_NAME))
        self.assertNotEqual(self.set(ok=False).returncode, 0)
        self.assertFalse(os.path.exists(self.path))

    def test_a_tracked_doc_that_would_not_validate_creates_nothing(self):
        with open(self.tracked, "w") as fh:
            fh.write(TRACKED.replace("repos: []", "repos:\n  - name: ''\n"))
        self.assertNotEqual(self.set(ok=False).returncode, 0)
        self.assertFalse(os.path.exists(self.path))

    def test_only_a_local_manifest_beside_the_tracked_doc_is_created(self):
        other = os.path.join(self.root, "mine.yaml")
        elsewhere = os.path.join(self.root, "sub", "repos.local.yaml")
        os.makedirs(os.path.dirname(elsewhere))
        for target in (other, elsewhere):
            done = self.set(path=target, ok=False)
            self.assertNotEqual(done.returncode, 0, target)
            self.assertFalse(os.path.exists(target), target)

    def test_a_dangling_link_is_not_replaced(self):
        os.symlink(os.path.join(self.root, "nowhere.yaml"), self.path)
        self.assertNotEqual(self.set(ok=False).returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.root, "nowhere.yaml")))

    def test_without_a_tracked_doc_nothing_is_created(self):
        os.unlink(self.tracked)
        self.assertNotEqual(self.set(ok=False).returncode, 0)
        self.assertFalse(os.path.exists(self.path))

    def test_the_tracked_doc_itself_is_still_refused(self):
        done = self.set(path=self.tracked, ok=False)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.read(self.tracked), TRACKED)


class BinMeuteCreateTests(unittest.TestCase):
    """`meute budget set` on a checkout that has only the tracked repos.yaml."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        for part in ("bin", "lib", "tasks", "etiquette", "contrib"):
            shutil.copytree(os.path.join(ROOT, part), os.path.join(self.root, part))
        shutil.copy(os.path.join(ROOT, "repos.yaml"), os.path.join(self.root, "repos.yaml"))
        os.makedirs(os.path.join(self.root, "state"))
        self.local = os.path.join(self.root, "repos.local.yaml")

    def meute(self, *args, **env):
        env = {"PATH": os.environ["PATH"], "HOME": self.root, "USER": "tester", "TZ": "UTC", **env}
        return subprocess.run([os.path.join(self.root, "bin", "meute"), *args],
                              capture_output=True, text=True, env=env)

    def tracked_text(self):
        with open(os.path.join(self.root, "repos.yaml")) as fh:
            return fh.read()

    def test_edit_codex_and_fleet_independently(self):
        def set_limit(*args):
            done = self.meute("budget", "set", *args, "--json")
            self.assertEqual(done.returncode, 0, done.stderr)
            return json.loads(done.stdout)

        def show():
            return json.loads(self.meute("budget", "show", "--json").stdout)

        self.assertIn("--weekly-codex-runs", self.meute("budget", "--help").stdout)
        self.assertTrue(set_limit("--weekly-codex-runs", "3")["created"])
        set_limit("--weekly-cost", "15")
        self.assertEqual(show()["codex"], {"used": 0, "limit": 3})
        self.assertFalse(set_limit("--weekly-codex-runs", "3")["changed"])
        self.assertIn("0/3 this week", self.meute("budget").stdout)
        for args in (("-1",), ("2.5",), ("2147483648",), ("0", "--expect", "codex:1"),
                     ("4", "--weekly-cost", "8")):
            self.assertNotEqual(self.meute("budget", "set", "--weekly-codex-runs", *args).returncode, 0)
        set_limit("--weekly-codex-runs", "0", "--expect", "codex:3")
        self.assertEqual(show()["effective"], {"kind": "cost", "value": "15.00"})
        set_limit("--weekly-runs", "7")
        self.assertEqual(show()["codex"]["limit"], 0)
        set_limit("--weekly-codex-runs", "unlimited")
        done = self.meute("budget", "set", "--weekly-codex-runs", "unlimited")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Codex weekly limit is already none", done.stderr)
        self.assertNotIn("codex", show())
        self.assertEqual(show()["effective"], {"kind": "runs", "value": "7"})
        with open(os.path.join(self.root, "state", "budget-changes.log")) as log:
            changes = log.read()
            self.assertIn("codex:3\tcodex:0", changes)
            self.assertIn("codex:0\tcodex:unlimited", changes)

    def test_creates_repos_local_yaml_and_says_so(self):
        before = self.tracked_text()
        done = self.meute("budget", "set", "--weekly-cost", "12", "-r", "first")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("created repos.local.yaml from repos.yaml", done.stderr)
        self.assertNotIn(".bak", done.stderr)
        self.assertTrue(os.path.isfile(self.local))
        self.assertEqual(self.tracked_text(), before)
        shown = json.loads(self.meute("budget", "show", "--json").stdout)
        self.assertEqual(shown["manifest"], {"kind": "cost", "value": "12.00"})
        again = self.meute("budget", "set", "--weekly-cost", "30")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("repos.local.yaml.bak", again.stderr)
        self.assertTrue(os.path.isfile(self.local + ".bak"))

    def test_json_says_it_was_created(self):
        out = json.loads(self.meute("budget", "set", "--weekly-runs", "9", "--json").stdout)
        self.assertEqual((out["created"], out["changed"], out["new"]), (True, True, {"kind": "runs", "value": "9"}))

    def test_a_manifest_override_naming_the_tracked_doc_is_still_refused(self):
        before = self.tracked_text()
        done = self.meute("budget", "set", "--weekly-cost", "12",
                          MEUTE_MANIFEST=os.path.join(self.root, "repos.yaml"))
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("refusing to write repos.yaml", done.stderr)
        self.assertFalse(os.path.exists(self.local))
        self.assertEqual(self.tracked_text(), before)

    def test_a_refused_amount_leaves_no_file_behind(self):
        done = self.meute("budget", "set", "--weekly-cost", "0")
        self.assertNotEqual(done.returncode, 0)
        self.assertFalse(os.path.exists(self.local))


class ShowBudgetTests(unittest.TestCase):
    def test_reports_the_ceiling_the_override_and_the_weeks_spend(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "repos.local.yaml")
            with open(path, "w") as fh:
                fh.write(BASE)
            os.makedirs(os.path.join(root, "state"))
            week = __import__("datetime").date.today().strftime("%G-%V")
            with open(os.path.join(root, "state", "log"), "w") as fh:
                fh.write(f"t\tweek={week}\tstatus=ok\tcost=1.25\n")
                fh.write(f"t\tweek={week}\tstatus=ok\tcost=0.75\n")
                fh.write("t\tweek=2000-01\tstatus=ok\tcost=99\n")
                fh.write(f"t\tweek={week}\tstatus=skipped\tcost=-\n")
            out = json.loads(run_cli(path, root, "show-budget", path).stdout)
            self.assertEqual(out["manifest"], {"kind": "cost", "value": "5.00"})
            self.assertEqual((out["spent_usd"], out["remaining_usd"], out["spent"], out["remaining"]),
                             (2.0, 3.0, "2.00", "3.00"))
            self.assertEqual(out["override"], [])
            until = __import__("time").time() + 3600
            with open(os.path.join(root, "state", "policy-override"), "w") as fh:
                fh.write(f"weekly_cost_usd\t50\t{int(until)}\ttemp\n")
            out = json.loads(run_cli(path, root, "show-budget", path).stdout)
            self.assertEqual(out["effective"], {"kind": "cost", "value": "50.00"})
            self.assertEqual(out["manifest"], {"kind": "cost", "value": "5.00"})
            self.assertEqual(out["override"], ["weekly_cost_usd"])


if __name__ == "__main__":
    unittest.main()
