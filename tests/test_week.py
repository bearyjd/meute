"""The budget week (lib/week.py): window math, manifest validation, and the
bin/meute surfaces that read it. Hermetic: a throwaway checkout stands in for the
repo, and MEUTE_NOW pins the clock."""
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import manifest  # noqa: E402
import week  # noqa: E402
from test_budget import BASE  # noqa: E402

NY = ZoneInfo("America/New_York")
RULE = week.parse_rule("mon 15:00 America/New_York")


def epoch(*args, tz=NY):
    return datetime.datetime(*args, tzinfo=tz).timestamp()


class ParseTests(unittest.TestCase):
    def test_accepts_names_and_normalises(self):
        self.assertEqual(week.parse_rule("Monday 15:00 America/New_York").text(), "mon 15:00 America/New_York")
        self.assertEqual(week.parse_rule("sun 00:00 UTC").text(), "sun 00:00 UTC")

    def test_rejects_garbage(self):
        for bad in ("", "mon", "mon 15:00", "funday 15:00 UTC", "mon 25:00 UTC", "mon 9:00 UTC",
                    "mon 15:60 UTC", "mon 3pm UTC", "mon 15:00 Mars/Olympus", "mon 15:00 /etc/passwd",
                    "mon 15:00 ../UTC", "mon 15:00 UTC extra", 5, ["mon"], "mon 15:00\nUTC"):
            with self.assertRaises(week.WeekRuleError, msg=repr(bad)):
                week.parse_rule(bad)


class WindowTests(unittest.TestCase):
    def test_just_before_and_after_reset(self):
        # Monday 2026-12-14 15:00 EST (ISO week 51) is the reset.
        before = week.window(epoch(2026, 12, 14, 14, 59, 59), RULE)
        after = week.window(epoch(2026, 12, 14, 15, 0, 0), RULE)
        self.assertEqual(before.label, "2026-50")
        self.assertEqual(after.label, "2026-51")
        self.assertEqual(before.end, after.start)
        self.assertEqual(after.start.isoformat(), "2026-12-14T15:00:00-05:00")
        self.assertEqual(after.end.isoformat(), "2026-12-21T15:00:00-05:00")

    def test_same_label_all_window_long(self):
        for moment in [(2026, 12, 14, 15, 0), (2026, 12, 17, 3, 0), (2026, 12, 21, 14, 59)]:
            self.assertEqual(week.window(epoch(*moment), RULE).label, "2026-51")

    def test_zone_not_host_decides_the_weekday(self):
        # 2026-12-14 19:30 UTC is Monday 14:30 in New York: still last window.
        utc = datetime.timezone.utc
        self.assertEqual(week.window(epoch(2026, 12, 14, 19, 30, tz=utc), RULE).label, "2026-50")
        self.assertEqual(week.window(epoch(2026, 12, 14, 20, 0, tz=utc), RULE).label, "2026-51")

    def test_spring_forward_window_is_167_hours_and_reset_holds(self):
        # US DST began Sunday 2026-03-08; the window starting Mon 03-02 crosses it.
        win = week.window(epoch(2026, 3, 4, 12, 0), RULE)
        self.assertEqual(win.start.isoformat(), "2026-03-02T15:00:00-05:00")
        self.assertEqual(win.end.isoformat(), "2026-03-09T15:00:00-04:00")
        self.assertEqual(win.end.timestamp() - win.start.timestamp(), 167 * 3600)

    def test_fall_back_window_is_169_hours(self):
        # US DST ended Sunday 2026-11-01.
        win = week.window(epoch(2026, 10, 28, 12, 0), RULE)
        self.assertEqual(win.end.isoformat(), "2026-11-02T15:00:00-05:00")
        self.assertEqual(win.end.timestamp() - win.start.timestamp(), 169 * 3600)

    def test_reset_inside_a_spring_gap_lands_after_the_gap(self):
        gap = week.parse_rule("sun 02:30 America/New_York")
        win = week.window(epoch(2026, 3, 8, 12, 0), gap)
        self.assertEqual(win.start.astimezone(NY).isoformat(), "2026-03-08T03:30:00-04:00")
        self.assertEqual(week.window(win.start.timestamp() - 1, gap).label, "2026-09")
        self.assertEqual(week.window(win.start.timestamp(), gap).label, "2026-10")

    def test_reset_in_a_fall_overlap_uses_the_first_occurrence(self):
        rule = week.parse_rule("sun 01:30 America/New_York")
        win = week.window(epoch(2026, 11, 1, 12, 0), rule)
        self.assertEqual(win.start.utcoffset().total_seconds(), -4 * 3600)

    def test_year_boundary_uses_the_iso_year_of_the_start(self):
        rule = week.parse_rule("thu 09:00 UTC")
        utc = datetime.timezone.utc
        # Thu 2026-12-31 09:00 starts ISO week 2026-53; the window runs into 2027.
        self.assertEqual(week.window(epoch(2026, 12, 31, 9, 0, tz=utc), rule).label, "2026-53")
        self.assertEqual(week.window(epoch(2027, 1, 6, 8, 0, tz=utc), rule).label, "2026-53")
        self.assertEqual(week.window(epoch(2027, 1, 7, 9, 0, tz=utc), rule).label, "2027-01")
        # ISO 2020 had 53 weeks; 2021-01-01 (Fri) belongs to 2020-53.
        self.assertEqual(week.window(epoch(2021, 1, 1, 0, 0, tz=utc), rule).label, "2020-53")

    def test_same_weekday_before_reset_goes_back_a_week(self):
        win = week.window(epoch(2026, 12, 14, 0, 0), RULE)
        self.assertEqual(win.start.isoformat(), "2026-12-07T15:00:00-05:00")

    def test_default_is_the_host_iso_week(self):
        for moment in (1765000000, 1767225599, 1767225600, 1798761600):
            want = datetime.datetime.fromtimestamp(moment).strftime("%G-%V")
            win = week.window(moment, None)
            self.assertEqual(win.label, want)
            self.assertEqual(win.start.weekday(), 0)
            self.assertEqual((win.start.hour, win.start.minute), (0, 0))
            self.assertLessEqual(win.start.timestamp(), moment)
            self.assertGreater(win.end.timestamp(), moment)

    def test_monday_midnight_rule_in_host_zone_matches_default(self):
        host = datetime.datetime.now().astimezone().tzinfo
        name = os.environ.get("TZ") or "UTC"
        if name != "UTC":
            self.skipTest("only meaningful with TZ unset or UTC")
        rule = week.parse_rule("mon 00:00 UTC")
        for moment in (1765000000, 1767225599, 1798761600):
            self.assertEqual(week.window(moment, rule).label, week.window(moment, None).label)
        del host


class ManifestTests(unittest.TestCase):
    def policy(self, extra):
        data = manifest.parse_manifest(BASE.replace("  branch_prefix: meute", f"  branch_prefix: meute\n{extra}"), "m")
        return manifest.merged_policy(data)

    def test_default_is_none(self):
        self.assertIsNone(manifest.merged_policy(manifest.parse_manifest(BASE, "m"))["week_reset"])

    def test_valid_rule_is_accepted(self):
        self.assertEqual(self.policy('  week_reset: "mon 15:00 America/New_York"')["week_reset"],
                         "mon 15:00 America/New_York")

    def test_garbage_is_a_clear_manifest_error(self):
        for bad in ('"mon 15:00 Nowhere/Land"', '"someday 15:00 UTC"', '"mon 3pm UTC"', "5", '"mon"'):
            with self.assertRaisesRegex(manifest.ManifestError, r"policy\.week_reset"):
                self.policy(f"  week_reset: {bad}")


def checkout(extra=""):
    """A throwaway copy of the runner with its own manifest and state/."""
    root = tempfile.mkdtemp()
    for part in ("bin", "lib", "tasks", "etiquette", "contrib"):
        shutil.copytree(os.path.join(ROOT, part), os.path.join(root, part))
    os.makedirs(os.path.join(root, "state"))
    with open(os.path.join(root, "repos.local.yaml"), "w") as fh:
        fh.write(BASE.replace("  branch_prefix: meute", f"  branch_prefix: meute\n{extra}"))
    return root


def with_ceiling(root, runs):
    path = os.path.join(root, "repos.local.yaml")
    with open(path) as fh:
        text = fh.read().replace("weekly_cost_usd: 5.00", f"weekly_runs: {runs}")
    with open(path, "w") as fh:
        fh.write(text)


def meute(root, now, *args, extra_env=None):
    env = {"PATH": os.environ["PATH"], "HOME": root, "USER": "tester", "MEUTE_NOW": str(int(now)), "TZ": "UTC"}
    env.update(extra_env or {})
    return subprocess.run([os.path.join(root, "bin", "meute"), *args], capture_output=True, text=True, env=env)


class BinMeuteTests(unittest.TestCase):
    def setUp(self):
        self.root = checkout('  week_reset: "mon 15:00 America/New_York"')
        self.addCleanup(shutil.rmtree, self.root, True)

    def log(self, *rows):
        with open(os.path.join(self.root, "state", "log"), "w") as fh:
            for label, cost in rows:
                fh.write(f"t\tweek={label}\tstatus=ok\tcost={cost}\n")

    def test_budget_show_json_has_the_window_and_counts_by_label(self):
        self.log(("2026-51", "1.25"), ("2026-50", "9"), ("2026-51", "0.75"))
        done = meute(self.root, epoch(2026, 12, 16, 12, 0), "budget", "show", "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        out = json.loads(done.stdout)
        self.assertEqual(out["week"], "2026-51")
        self.assertEqual(out["week_reset"], "mon 15:00 America/New_York")
        self.assertEqual(out["window_start"], "2026-12-14T15:00-05:00")
        self.assertEqual(out["resets_at"], "2026-12-21T15:00-05:00")
        self.assertEqual(out["spent_usd"], 2.0)

    def test_boundary_zeroes_the_new_window_only(self):
        self.log(("2026-50", "4"))
        before = json.loads(meute(self.root, epoch(2026, 12, 14, 14, 59), "budget", "show", "--json").stdout)
        after = json.loads(meute(self.root, epoch(2026, 12, 14, 15, 0), "budget", "show", "--json").stdout)
        self.assertEqual((before["week"], before["spent_usd"]), ("2026-50", 4.0))
        self.assertEqual((after["week"], after["spent_usd"]), ("2026-51", 0.0))

    def test_budget_show_prints_start_and_reset(self):
        done = meute(self.root, epoch(2026, 12, 16, 12, 0), "budget", "show")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("window started   2026-12-14T15:00-05:00", done.stdout)
        self.assertIn("resets           2026-12-21T15:00-05:00", done.stdout)
        self.assertIn("policy.week_reset: mon 15:00 America/New_York", done.stdout)

    def test_status_counts_the_rules_week(self):
        self.log(("2026-51", "1.25"), ("2026-50", "9"))
        done = meute(self.root, epoch(2026, 12, 16, 12, 0), "status")
        self.assertIn("week 2026-51", done.stdout)
        self.assertIn("1 runs", done.stdout)

    def test_budget_set_still_works_and_keeps_the_rule(self):
        done = meute(self.root, epoch(2026, 12, 16, 12, 0), "budget", "set", "--weekly-cost", "20", "-r", "test")
        self.assertEqual(done.returncode, 0, done.stderr)
        with open(os.path.join(self.root, "repos.local.yaml")) as fh:
            text = fh.read()
        self.assertIn("weekly_cost_usd: 20.00", text)
        self.assertIn('week_reset: "mon 15:00 America/New_York"', text)

    def test_changeover_mid_week_continues_the_count(self):
        # Rows written under the ISO rule earlier this week keep their label and
        # are in the same window once the reset is configured on a Wednesday.
        self.log(("2026-51", "3"))
        out = json.loads(meute(self.root, epoch(2026, 12, 16, 12, 0), "budget", "show", "--json").stdout)
        self.assertEqual(out["spent_usd"], 3.0)
        # Rows stamped under another rule are never re-bucketed: a row labelled
        # 2026-50 is not pulled into 2026-51, and none is counted twice.
        self.log(("2026-50", "3"), ("2026-51", "3"))
        out = json.loads(meute(self.root, epoch(2026, 12, 16, 12, 0), "budget", "show", "--json").stdout)
        self.assertEqual(out["spent_usd"], 3.0)

    def test_invalid_rule_is_refused_with_a_clear_error(self):
        root = checkout('  week_reset: "mon 15:00 Nowhere/Land"')
        self.addCleanup(shutil.rmtree, root, True)
        done = meute(root, epoch(2026, 12, 16, 12, 0), "budget", "show")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("policy.week_reset", done.stderr)

    def test_default_manifest_is_unchanged(self):
        root = checkout()
        self.addCleanup(shutil.rmtree, root, True)
        done = meute(root, 1765000000, "budget", "show", "--json")
        out = json.loads(done.stdout)
        self.assertEqual(out["week"], datetime.datetime.fromtimestamp(1765000000, datetime.timezone.utc).strftime("%G-%V"))
        self.assertIsNone(out["week_reset"])
        self.assertTrue(out["window_start"].startswith("20"))
        text = meute(root, 1765000000, "budget", "show").stdout
        self.assertIn("(ISO week, host-local)", text)

    def test_self_budget_adapter_counts_the_rules_week(self):
        self.log(("2026-51", "0.2"), ("2026-51", "0.2"), ("2026-50", "0.2"))
        env = {"PATH": os.environ["PATH"], "HOME": self.root, "MEUTE_ROOT": self.root,
               "MEUTE_NOW": str(int(epoch(2026, 12, 16, 12, 0))), "MEUTE_WEEKLY_RUNS": "4"}
        done = subprocess.run([os.path.join(ROOT, "contrib", "quota-self-budget.sh")], capture_output=True, text=True, env=env)
        self.assertEqual(done.stdout.strip(), "50", done.stderr)

    def test_shared_label_matches_bash_helper(self):
        out = subprocess.run(["bash", "-c", f'MEUTE_ROOT="{self.root}"; source "{self.root}/lib/week.sh"; MEUTE_NOW={int(epoch(2026,12,14,15,0))} week_label "{self.root}/repos.local.yaml"'],
                             capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "2026-51")


class RuleRemovedTests(unittest.TestCase):
    """Dropping week_reset mid-week must not hide spend stamped under the rule."""
    def rows(self, *rows):
        root = checkout()
        self.addCleanup(shutil.rmtree, root, True)
        log = os.path.join(root, "state", "log")
        with open(log, "w") as fh:
            for stamp, label in rows:
                fh.write(f"{stamp}\tweek={label}\tstatus=ok\tcost=1\n")
        out = subprocess.run(["bash", "-c", f'source "{root}/lib/week.sh"; week_rows "{root}/repos.local.yaml" "{log}"'],
                             capture_output=True, text=True, env={"PATH": os.environ["PATH"], "HOME": root, "USER": "tester"})
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.splitlines()

    def test_rows_stamped_under_a_removed_rule_stay_visible_this_week(self):
        now = datetime.datetime.now().astimezone()
        monday = now - datetime.timedelta(days=now.weekday())
        this = now.strftime("%G-%V")
        old = (now - datetime.timedelta(days=9)).strftime("%G-%V")
        hit = monday.replace(hour=12, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
        stale = (now - datetime.timedelta(days=9)).isoformat(timespec="seconds")
        got = self.rows((hit, old), (stale, old), (now.isoformat(timespec="seconds"), this), ("garbage", old))
        self.assertEqual(len(got), 2)
        self.assertTrue(got[0].startswith(hit) and got[1].startswith(now.isoformat(timespec="seconds")))

    def test_default_only_log_is_counted_by_label_as_before(self):
        now = datetime.datetime.now().astimezone()
        this = now.strftime("%G-%V")
        got = self.rows((now.isoformat(timespec="seconds"), this), ("not-a-time", this))
        self.assertEqual(len(got), 2)


class RowWindowTests(unittest.TestCase):
    """Rows are counted by timestamp under a rule, so a switch never hides or re-counts spend."""
    def setUp(self):
        self.root = checkout('  week_reset: "fri 12:00 America/New_York"')
        self.addCleanup(shutil.rmtree, self.root, True)

    def log(self, *rows):
        with open(os.path.join(self.root, "state", "log"), "w") as fh:
            for stamp, label, cost in rows:
                fh.write(f"{stamp}\tweek={label}\tstatus=ok\tcost={cost}\n")

    def spent(self, now):
        return json.loads(meute(self.root, now, "budget", "show", "--json").stdout)["spent_usd"]

    def test_switch_on_a_wednesday_keeps_default_rows_visible_then_does_not_recount_them(self):
        # Mon-Wed rows were stamped 2026-50 under the ISO default. Under "fri 12:00" the
        # window holding Wednesday began the previous Friday, so they count at once ...
        self.log(("2026-12-07T10:00:00-05:00", "2026-50", "2"), ("2026-12-09T10:00:00-05:00", "2026-50", "3"))
        self.assertEqual(self.spent(epoch(2026, 12, 9, 12, 0)), 5.0)
        # ... and after Friday 12:00 (new window, label 2026-50 again) they are not re-counted.
        self.assertEqual(self.spent(epoch(2026, 12, 11, 12, 0)), 0.0)

    def test_monday_before_the_reset_still_sees_this_weeks_default_rows(self):
        rule_root = checkout('  week_reset: "mon 15:00 America/New_York"')
        self.addCleanup(shutil.rmtree, rule_root, True)
        with open(os.path.join(rule_root, "state", "log"), "w") as fh:
            fh.write("2026-12-14T09:00:00-05:00\tweek=2026-51\tstatus=ok\tcost=4\n")
        out = json.loads(meute(rule_root, epoch(2026, 12, 14, 10, 0), "budget", "show", "--json").stdout)
        self.assertEqual((out["week"], out["spent_usd"]), ("2026-50", 4.0))

    def test_run_stamps_the_rule_label_and_the_gate_counts_by_window(self):
        with_ceiling(self.root, 1)
        # A row in this window under a stale label spends the ceiling ...
        self.log(("2026-12-10T12:00:00-05:00", "2026-49", "1"))
        done = subprocess.run([os.path.join(self.root, "bin", "run.sh"), "daily"], capture_output=True, text=True, cwd=self.root,
                              env={"PATH": os.environ["PATH"], "HOME": self.root, "USER": "tester", "TZ": "UTC",
                                   "MEUTE_NOW": str(int(epoch(2026, 12, 9, 12, 0)))})
        self.assertEqual(done.returncode, 0, done.stderr)
        with open(os.path.join(self.root, "state", "log")) as fh:
            last = fh.read().splitlines()[-1]
        self.assertIn("week=2026-49", last)  # the window began Fri 2026-12-04: ISO week 2026-49
        self.assertIn("code=budget", last)
        # ... and a row from before the window start does not, even with the same label.
        self.log(("2026-12-03T12:00:00-05:00", "2026-49", "1"))
        done = subprocess.run([os.path.join(self.root, "bin", "run.sh"), "daily"], capture_output=True, text=True, cwd=self.root,
                              env={"PATH": os.environ["PATH"], "HOME": self.root, "USER": "tester", "TZ": "UTC",
                                   "MEUTE_NOW": str(int(epoch(2026, 12, 9, 12, 0)))})
        with open(os.path.join(self.root, "state", "log")) as fh:
            last = fh.read().splitlines()[-1]
        self.assertNotIn("code=budget", last)

    def test_status_counts_the_window(self):
        self.log(("2026-12-07T10:00:00-05:00", "2026-50", "2"), ("2026-12-03T10:00:00-05:00", "2026-49", "7"))
        done = meute(self.root, epoch(2026, 12, 9, 12, 0), "status")
        self.assertIn("1 runs", done.stdout)
        self.assertIn("$2.00", done.stdout)


class ManifestStyleTests(unittest.TestCase):
    """The rule is found by the YAML parser, never by matching text."""
    def label(self, root):
        return subprocess.run(["bash", "-c", f'source "{root}/lib/week.sh"; MEUTE_NOW={int(epoch(2026, 12, 14, 15, 0))} week_label "{root}/repos.local.yaml"'],
                              capture_output=True, text=True)

    def test_flow_style_and_quoted_key_apply(self):
        for text in ('policy: {week_reset: "mon 15:00 America/New_York"}', '"week_reset": "mon 15:00 America/New_York"'):
            root = checkout()
            self.addCleanup(shutil.rmtree, root, True)
            path = os.path.join(root, "repos.local.yaml")
            with open(path) as fh:
                body = fh.read()
            if text.startswith("policy"):
                body = body.replace("policy:\n", "", 1).replace("  quota_floor_percent: 30   # keep a third back\n", "")
                import re
                body = re.sub(r"(?m)^  (weekly|alert|branch)[^\n]*\n", "", body)
                body = body.replace("tiers:", text + "\n\ntiers:", 1)
            else:
                body = body.replace("  branch_prefix: meute", f"  {text}\n  branch_prefix: meute")
            with open(path, "w") as fh:
                fh.write(body)
            done = self.label(root)
            self.assertEqual(done.stdout.strip(), "2026-51", (text, done.stderr))

    def test_bad_rule_fails_loudly_in_the_bash_helper_and_the_adapter(self):
        root = checkout('  week_reset: "garbage"')
        self.addCleanup(shutil.rmtree, root, True)
        done = self.label(root)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("policy.week_reset", done.stderr)
        env = {"PATH": os.environ["PATH"], "HOME": root, "MEUTE_ROOT": root, "MEUTE_MANIFEST": os.path.join(root, "repos.local.yaml"),
               "MEUTE_WEEKLY_COST_USD": "3"}
        done = subprocess.run([os.path.join(ROOT, "contrib", "quota-self-budget.sh")], capture_output=True, text=True, env=env)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("policy.week_reset", done.stderr)
        self.assertEqual(done.stdout.strip(), "")


class PressureTests(unittest.TestCase):
    def test_pressure_buckets_by_the_budget_window(self):
        import pressure
        auckland = week.parse_rule("mon 08:00 Pacific/Auckland")
        # Mon 2026-12-14 10:00 Auckland = Sun 21:00 UTC: window began that morning, label 2026-51.
        now = datetime.datetime(2026, 12, 13, 21, 0, tzinfo=datetime.timezone.utc).timestamp()
        self.assertEqual(week.window(now, auckland).label, "2026-51")
        self.assertEqual(pressure.iso_week(datetime.date(2026, 12, 13)), "2026-50")
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, "state"))
        os.makedirs(os.path.join(root, "reports"))
        with open(os.path.join(root, "state", "log"), "w") as fh:
            fh.write("2026-12-13T20:00:00+00:00\tweek=2026-51\tslot=daily\tstatus=ok\tcode=ok\n")
            fh.write("2026-12-13T10:00:00+00:00\tslot=daily\tstatus=ok\tcode=ok\n")  # no stamp: window by timestamp
        built = pressure.build(root, datetime.date(2026, 12, 13), {}, auckland, now)
        self.assertEqual(built["now_week"], "2026-51")
        self.assertEqual(built["malformed_log_rows"], 0)
        by_week = {row["week"]: row for row in built["weeks"]}
        self.assertEqual(by_week["2026-51"]["fires"], 1)
        self.assertTrue(by_week["2026-51"]["partial"])
        self.assertEqual(by_week["2026-50"]["fires"], 1)

    def test_cli_reads_the_manifests_rule_and_refuses_a_bad_one(self):
        root = checkout('  week_reset: "mon 08:00 Pacific/Auckland"')
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, "reports"))
        done = meute(root, epoch(2026, 12, 14, 10, 0, tz=ZoneInfo("Pacific/Auckland")), "pressure", "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["now_week"], "2026-51")
        bad = checkout('  week_reset: "garbage"')
        self.addCleanup(shutil.rmtree, bad, True)
        done = meute(bad, 1765000000, "pressure", "--json")
        self.assertEqual(done.returncode, 2)
        self.assertIn("policy.week_reset", done.stderr)


def clock_shim(now):
    """A dir holding a `date` that reads MEUTE_NOW, so bash and python share one clock."""
    shim = tempfile.mkdtemp()
    path = os.path.join(shim, "date")
    with open(path, "w") as fh:
        fh.write('#!/bin/sh\nexec /bin/date -d "@${MEUTE_NOW}" "$@"\n')
    os.chmod(path, 0o755)
    return shim


class DefaultWeekAgreementTests(unittest.TestCase):
    """No week_reset rule: show, status and the gate all use one window, at any clock."""
    def setUp(self):
        self.root = checkout()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.shim = clock_shim(0)
        self.addCleanup(shutil.rmtree, self.shim, True)

    def run_meute(self, now, *args):
        env = {"PATH": self.shim + os.pathsep + os.environ["PATH"], "HOME": self.root, "USER": "tester",
               "MEUTE_NOW": str(int(now)), "TZ": "UTC"}
        return subprocess.run([os.path.join(self.root, "bin", "meute"), *args], capture_output=True, text=True, env=env)

    def log(self, *rows):
        with open(os.path.join(self.root, "state", "log"), "w") as fh:
            for stamp, label, cost in rows:
                fh.write(f"{stamp}\tweek={label}\tstatus=ok\tcost={cost}\n")

    def both(self, now):
        shown = json.loads(self.run_meute(now, "budget", "show", "--json").stdout)["spent_usd"]
        status = self.run_meute(now, "status")
        self.assertEqual(status.returncode, 0, status.stderr)
        line = [l for l in status.stdout.splitlines() if l.startswith("  week ")][0]
        return shown, float(line.rsplit("$", 1)[1].split()[0]) if " of $" not in line else float(line.split("· $")[1].split()[0])

    def test_status_works_at_octal_looking_clock_times(self):
        for hh, mm, ss in ((8, 9, 9), (9, 8, 8), (0, 8, 9), (10, 9, 8), (23, 59, 59), (8, 0, 0), (12, 8, 9)):
            with self.subTest(clock=f"{hh:02d}:{mm:02d}:{ss:02d}"):
                now = epoch(2026, 12, 16, hh, mm, ss, tz=datetime.timezone.utc)
                stamp = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat(timespec="seconds")
                self.log((stamp, "2026-51", "1.50"), ("2026-12-01T10:00:00+00:00", "2026-49", "7"))
                done = self.run_meute(now, "status")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertNotIn("too great", done.stderr)
                self.assertIn("1 runs", done.stdout)
                self.assertEqual(self.both(now), (1.5, 1.5))

    def test_rule_removed_mid_week_show_and_status_agree(self):
        now = epoch(2026, 12, 16, 8, 9, 9, tz=datetime.timezone.utc)
        stamp = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).isoformat(timespec="seconds")
        self.log((stamp, "2026-48", "3"))  # label from a window the rule started, 9 days back
        self.assertEqual(self.both(now), (3.0, 3.0))
        gate = self.run_meute(now, "status").stdout
        self.assertIn("1 runs", gate)

    def test_rule_added_mid_week_show_and_status_agree(self):
        path = os.path.join(self.root, "repos.local.yaml")
        with open(path) as fh:
            text = fh.read()
        with open(path, "w") as fh:
            fh.write(text.replace("  branch_prefix: meute", '  branch_prefix: meute\n  week_reset: "mon 15:00 UTC"'))
        now = epoch(2026, 12, 16, 8, 9, 9, tz=datetime.timezone.utc)
        # Written Monday 09:00 under the ISO default (label 2026-51) -- before the
        # window started at 15:00 -- and one after it, stamped with a stale label.
        self.log(("2026-12-14T09:00:00+00:00", "2026-51", "4"), ("2026-12-15T10:00:00+00:00", "2026-40", "2"))
        shown, status = self.both(now)
        self.assertEqual((shown, status), (2.0, 2.0))

    def test_week_rows_octal_clock_direct(self):
        for stamp in ("08:09:08", "09:08:09", "00:08:09"):
            log = os.path.join(self.root, "state", "log")
            with open(log, "w") as fh:
                fh.write("2026-12-16T01:00:00+00:00\tweek=2026-51\tstatus=ok\n")
            hh, mm, ss = (int(x) for x in stamp.split(":"))
            now = int(epoch(2026, 12, 16, hh, mm, ss, tz=datetime.timezone.utc))
            out = subprocess.run(["bash", "-c", f'source "{self.root}/lib/week.sh"; week_rows "{self.root}/repos.local.yaml" "{log}"'],
                                 capture_output=True, text=True, env={"PATH": self.shim + os.pathsep + os.environ["PATH"],
                                 "HOME": self.root, "USER": "tester", "MEUTE_NOW": str(now), "TZ": "UTC"})
            self.assertEqual((out.returncode, len(out.stdout.splitlines())), (0, 1), (stamp, out.stderr))


if __name__ == "__main__":
    unittest.main()
