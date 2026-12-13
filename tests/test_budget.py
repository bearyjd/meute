"""`meute budget` (lib/budget.py): one-line edits, refusals, concurrency, the audit log.

Nothing here touches a real manifest or a real state/: every test works in a
temporary directory that stands in for the checkout."""
import json
import os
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
        threads = [threading.Thread(target=one, args=(str(n),)) for n in range(2, 10)]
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
