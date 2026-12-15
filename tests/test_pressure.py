"""meute pressure: the PRP-002 section 0 reader. Read-only, thresholds explicit."""

import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

MEUTE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MEUTE / "lib"))
import pressure  # noqa: E402

REPORT = ("---\nrepo: {repo}\ntask: {task}\nstatus: ok\nstarted: {date}T10:00:00+00:00\n---\n# R\n\n## Findings\n\n"
          "{items}")
ITEM = "### [{sev}] {title}\n- **Location:** `{loc}`\n\n"
ALL = {"undecided_max": 2, "decline_share": 0.5, "min_steady_weeks": 2, "partial_min_runs": 2}


def log_row(day, week, status="ok", code="ok", reason=None):
    fields = [f"{day}T01:00:00+00:00", f"week={week}", "slot=daily", f"status={status}"]
    if reason:
        fields.append(f"reason={reason}")
    fields += [f"code={code}", "dur=1s"]
    return "\t".join(fields) + "\n"


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "state").mkdir()
        (self.root / "reports").mkdir()
        os.symlink(MEUTE / "bin", self.root / "bin")
        os.symlink(MEUTE / "lib", self.root / "lib")

    def report(self, repo, task, date, titles):
        d = self.root / "reports" / repo
        d.mkdir(parents=True, exist_ok=True)
        items = "".join(ITEM.format(sev="LOW", title=t, loc=f"{t}.py:1") for t in titles)
        (d / f"{task}-{date}.md").write_text(REPORT.format(repo=repo, task=task, date=date, items=items))
        return f"{repo}/{task}-{date}"

    def decide(self, key, state, when):
        with open(self.root / "state" / "reports", "a") as fh:
            fh.write(f"{key}\t{state}\t{when}\t\n")

    def log(self, *rows):
        with open(self.root / "state" / "log", "a") as fh:
            fh.writelines(rows)

    def build(self, thresholds=None, now="2026-12-15"):
        return pressure.build(str(self.root), dt.date.fromisoformat(now), thresholds or {})

    def cli(self, *args, now="2026-12-15"):
        env = {k: v for k, v in os.environ.items() if k != "MEUTE_ROOT"}
        return subprocess.run([str(self.root / "bin" / "meute"), "pressure", "--now", now, *args],
                              capture_output=True, text=True, env=env, timeout=60)


class Counting(Fixture):
    def test_all_tasks_one_population_and_weeks(self):
        a = self.report("alpha", "audit-security", "2026-11-23", ["a", "b"])   # 2026-48
        self.report("alpha", "gen-tests", "2026-11-24", ["c"])                 # other task, same week
        self.report("beta", "audit-lens", "2026-12-01", ["d"])                 # 2026-49
        self.decide(f"{a}#1", "dismissed", "2026-11-25T09:00:00+00:00")
        r = self.build()
        w = {x["week"]: x for x in r["weeks"]}
        self.assertEqual((w["2026-48"]["raised"], w["2026-48"]["undecided"], w["2026-48"]["backlog_end"]), (3, 2, 2))
        self.assertEqual((w["2026-49"]["raised"], w["2026-49"]["backlog_end"]), (1, 3))

    def test_backlog_end_uses_decision_week(self):
        a = self.report("alpha", "audit-security", "2026-11-23", ["a"])
        self.report("alpha", "audit-security", "2026-11-30", ["b"])
        self.decide(f"{a}#1", "resolved", "2026-12-08T09:00:00+00:00")  # week 50
        w = {x["week"]: x for x in self.build()["weeks"]}
        self.assertEqual([w[k]["backlog_end"] for k in ("2026-48", "2026-49", "2026-50")], [1, 2, 1])

    def test_skips_split_by_reason(self):
        self.log(log_row("2026-12-01", "2026-49"),
                 log_row("2026-12-02", "2026-49", "skipped", "quota-floor", "claude quota 10% below floor"),
                 log_row("2026-12-03", "2026-49", "skipped", "quota-unknown", "probe failed"),
                 log_row("2026-12-04", "2026-49", "skipped", "budget", "ceiling"),
                 log_row("2026-12-05", "2026-49", "skipped", "load", "busy"),
                 log_row("2026-12-05", "2026-49", "skipped", "hold", "paused"))
        row = self.build()["weeks"][0]
        self.assertEqual([row[k] for k in ("fires", "ran", "skipped", "quota_floor", "quota_unknown", "budget", "host", "other")],
                         [6, 1, 5, 1, 1, 1, 1, 1])

    def test_old_lines_without_code_use_the_reason(self):
        self.log(f"2026-12-02T01:00:00+00:00\tweek=2026-49\tstatus=skipped\treason=claude quota 10% below floor 30%\n",
                 f"2026-12-02T02:00:00+00:00\tweek=2026-49\tstatus=skipped\treason=meute's own weekly ceiling is spent\n")
        row = self.build()["weeks"][0]
        self.assertEqual((row["quota_floor"], row["budget"]), (1, 1))

    def test_malformed_rows_missing_dirs_empty_log(self):
        self.log("garbage\n", "\n", "2026-12-02T01:00:00+00:00\tno fields\n",
                 "2026-12-02T01:00:00+00:00\tweek=bogus\tstatus=ok\n")  # week falls back to the timestamp
        r = self.build()
        self.assertEqual(r["malformed_log_rows"], 2)
        self.assertEqual(r["weeks"][0]["fires"], 1)
        (self.root / "state" / "log").unlink()
        (self.root / "state" / "log").mkdir()  # a directory, not a log
        self.assertEqual(self.build()["weeks"], [])
        import shutil
        shutil.rmtree(self.root / "state"); shutil.rmtree(self.root / "reports")  # both dirs missing
        self.assertEqual(self.build()["weeks"], [])

    def test_unreadable_report_is_counted_not_fatal(self):
        d = self.root / "reports" / "alpha"
        d.mkdir()
        (d / "bad.md").write_bytes(b"\xff\xfe not a report")
        r = self.build()
        self.assertEqual(r["weeks"], [])
        self.assertEqual(r["unreadable_reports"], 1)

    def test_partial_weeks(self):
        self.log(log_row("2026-12-01", "2026-49"), log_row("2026-12-09", "2026-50"), log_row("2026-12-10", "2026-50"),
                 log_row("2026-12-15", "2026-51"), log_row("2026-12-15", "2026-51"))
        w = {x["week"]: x["partial"] for x in self.build({"partial_min_runs": 2})["weeks"]}
        self.assertEqual(w, {"2026-49": True, "2026-50": False, "2026-51": True})  # 51 is the current week


class Verdicts(Fixture):
    def steady(self, weeks, quota_skips=0):
        for i, wk in enumerate(weeks):
            day = dt.date.fromisocalendar(2026, int(wk.split("-")[1]), 2).isoformat()
            self.log(log_row(day, wk, "skipped", "quota-floor", "quota below floor") if i < quota_skips else log_row(day, wk),
                     log_row(day, wk, "skipped", "quota-floor", "quota below floor") if i < quota_skips else log_row(day, wk))

    def test_unset_prints_counts_only(self):
        self.steady(["2026-48", "2026-49"])
        v = self.build({"undecided_max": 1})["verdict"]
        self.assertEqual(v["status"], "unset")
        self.assertIn("decline_share", v["rule"])

    def test_insufficient_weeks(self):
        self.steady(["2026-49"])
        v = self.build(ALL)["verdict"]
        self.assertEqual((v["status"], v["result"]), ("insufficient", None))

    def test_build_when_quiet_and_declining(self):
        self.steady(["2026-48", "2026-49", "2026-50"], quota_skips=3)
        v = self.build(ALL)["verdict"]
        self.assertEqual(v["result"], "build")
        self.assertIn("rule", v)

    def test_missing_reports_store_is_no_verdict_not_build(self):
        self.steady(["2026-47", "2026-48", "2026-49"], quota_skips=3)
        (self.root / "reports").rmdir()
        v = self.build({**ALL, "min_steady_weeks": 3})["verdict"]
        self.assertEqual((v["status"], v["result"]), ("insufficient", None))
        self.assertIn("no findings store read", v["detail"])

    def test_wait_when_quiet_and_not_declining(self):
        self.steady(["2026-49", "2026-50"])
        self.assertEqual(self.build(ALL)["verdict"]["result"], "wait")

    def test_kill_when_backlog_rises(self):
        self.steady(["2026-48", "2026-49", "2026-50"])
        for date in ("2026-11-24", "2026-12-01", "2026-12-08"):
            n = {"2026-11-24": 3, "2026-12-01": 5, "2026-12-08": 7}[date]
            self.report("alpha", "audit-security", date, [f"t{i}" for i in range(n)])  # cumulative: none superseded
        self.assertEqual(self.build(ALL)["verdict"]["result"], "kill-or-defer")

    def test_high_flat_backlog_is_no_verdict(self):
        self.steady(["2026-49", "2026-50"])
        self.report("alpha", "audit-security", "2026-11-23", [f"t{i}" for i in range(5)])
        self.assertEqual(self.build(ALL)["verdict"]["result"], "no-verdict")

    def test_threshold_validation(self):
        with self.assertRaises(ValueError):
            pressure.coerce("min_steady_weeks", "1")
        with self.assertRaises(ValueError):
            pressure.coerce("decline_share", "1.5")


class Cli(Fixture):
    def test_table_and_json_without_thresholds(self):
        self.report("alpha", "audit-security", "2026-12-01", ["a"])
        self.log(log_row("2026-12-02", "2026-49", "skipped", "quota-floor", "x"))
        out = self.cli()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("thresholds unset", out.stdout)
        self.assertNotIn("verdict: build", out.stdout)
        data = json.loads(self.cli("--json").stdout)
        self.assertEqual(data["verdict"]["status"], "unset")
        self.assertEqual(data["weeks"][0]["quota_floor"], 1)

    def test_flags_and_config_set_thresholds_and_print_rule(self):
        for wk, day in (("2026-49", "2026-12-01"), ("2026-50", "2026-12-08")):
            self.log(log_row(day, wk, "skipped", "quota-unknown", "stale"), log_row(day, wk, "skipped", "quota-floor", "x"))
        (self.root / "pressure.conf").write_text("undecided_max=0\ndecline_share=0.5\n# c\nmin_steady_weeks=\n")
        out = self.cli("--min-steady-weeks", "2", "--partial-min-runs", "2")
        self.assertIn("verdict: build", out.stdout)
        self.assertIn("rule:", out.stdout)

    def test_bad_flag_value_exits_2(self):
        out = self.cli("--decline-share", "7")
        self.assertEqual(out.returncode, 2)
        self.assertIn("decline_share", out.stderr)

    def test_read_only(self):
        self.report("alpha", "audit-security", "2026-12-01", ["a"])
        self.log(log_row("2026-12-02", "2026-49"))
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(self.cli("--json").returncode, 0)
        after = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_empty_root(self):
        out = self.cli()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("no weeks", out.stdout)

    def flags(self):
        return ["--json", "--undecided-max", "2", "--decline-share", "0.5",
                "--min-steady-weeks", "2", "--partial-min-runs", "2"]

    def steady(self, weeks, skip=None):
        for wk in weeks:
            day = dt.date.fromisocalendar(2026, int(wk.split("-")[1]), 2).isoformat()
            for _ in range(2):
                self.log(log_row(day, wk, "skipped", skip, "x") if skip else log_row(day, wk))

    def test_cli_skip_split_and_partial_marking(self):
        self.log(log_row("2026-12-01", "2026-49"),
                 log_row("2026-12-02", "2026-49", "skipped", "quota-floor", "x"),
                 log_row("2026-12-03", "2026-49", "skipped", "quota-unknown", "x"),
                 log_row("2026-12-04", "2026-49", "skipped", "budget", "x"),
                 log_row("2026-12-05", "2026-49", "skipped", "disk", "x"),
                 log_row("2026-12-05", "2026-49", "skipped", "hold", "x"),
                 log_row("2026-12-09", "2026-50"),
                 log_row("2026-12-15", "2026-51"), log_row("2026-12-15", "2026-51"))
        data = json.loads(self.cli("--json", "--partial-min-runs", "2").stdout)
        w = {r["week"]: r for r in data["weeks"]}
        self.assertEqual([w["2026-49"][k] for k in ("fires", "ran", "quota_floor", "quota_unknown", "budget", "host", "other")],
                         [6, 1, 1, 1, 1, 1, 1])
        self.assertEqual({k: v["partial"] for k, v in w.items()},
                         {"2026-49": False, "2026-50": True, "2026-51": True})
        self.assertIn("partial", self.cli("--partial-min-runs", "2").stdout)

    def test_cli_wait_verdict(self):
        self.steady(["2026-49", "2026-50"])
        self.assertEqual(json.loads(self.cli(*self.flags()).stdout)["verdict"]["result"], "wait")

    def test_cli_kill_verdict(self):
        self.steady(["2026-48", "2026-49", "2026-50"])
        for date, n in (("2026-11-24", 3), ("2026-12-01", 5), ("2026-12-08", 7)):
            self.report("alpha", "audit-security", date, [f"t{i}" for i in range(n)])  # cumulative: none superseded
        v = json.loads(self.cli(*self.flags()).stdout)["verdict"]
        self.assertEqual(v["result"], "kill-or-defer")

    def test_cli_superseded_findings_never_read_as_kill(self):
        # each week's audit raises three different findings, so the older
        # ones are superseded by the newest audit: nothing waits on review
        # beyond the latest three, so backlog must not rise
        self.steady(["2026-48", "2026-49", "2026-50"])
        for date in ("2026-11-23", "2026-11-30", "2026-12-07"):
            self.report("alpha", "audit-security", date, [f"{date}-{c}" for c in "abc"])
        data = json.loads(self.cli(*self.flags()).stdout)
        self.assertNotEqual(data["verdict"]["result"], "kill-or-defer")
        self.assertEqual(data["verdict"]["result"], "no-verdict")  # undated closures: backlog is a range
        self.assertEqual(max(r["backlog_end"] for r in data["weeks"]), 3)
        self.assertGreater(max(r["backlog_max"] for r in data["weeks"]), 3)
        self.assertGreater(data["findings"]["closed_undated"], 0)
        self.assertIn("ceiling", data["verdict"]["detail"])

    def test_cli_out_of_range_dates_are_malformed_not_fatal(self):
        self.steady(["2026-49", "2026-50"])
        self.log(log_row("9999-12-31", "9999-52"), log_row("0001-01-02", "0001-01"),
                 log_row("2062-03-03", "2062-10"))
        d = self.root / "reports" / "alpha"
        d.mkdir()
        (d / "audit-security-9999-12-31.md").write_text(REPORT.format(
            repo="alpha", task="audit-security", date="9999-12-31", items=ITEM.format(sev="LOW", title="z", loc="z.py:1")))
        out = self.cli(*self.flags())
        self.assertEqual(out.returncode, 0, out.stderr)
        data = json.loads(out.stdout)
        self.assertEqual(data["malformed_log_rows"], 3)
        self.assertEqual(data["findings"]["findings_undated"], 1)
        self.assertEqual(data["weeks"][0]["week"], "2026-49")
        self.assertLess(len(data["weeks"]), 10)
        self.assertEqual(data["verdict"]["result"], "wait")

    def test_cli_stale_log_gives_no_verdict(self):
        self.steady(["2026-46", "2026-47", "2026-48"])
        data = json.loads(self.cli(*self.flags()).stdout)
        self.assertEqual(data["weeks"][-1]["week"], "2026-51")
        self.assertEqual(data["verdict"]["status"], "insufficient")
        self.assertIn("stale", data["verdict"]["detail"])


if __name__ == "__main__":
    unittest.main()
