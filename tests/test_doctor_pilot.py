"""`meute doctor --pilot`: a read-only checklist; every probe is a stub here."""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tui"))
import doctor_pilot as pilot  # noqa: E402
import managed_web  # noqa: E402

SECRET_MARK = "tok-should-never-print"


def make_runner(properties=None, python_rc=0, ledger=None, ledger_rc=0):
    """A stand-in for subprocess: answers `systemctl --user show UNIT -p PROP` from a table."""
    properties = properties or {}
    calls = []

    def runner(argv, timeout=8):
        calls.append(list(argv))
        if argv[:3] == ["systemctl", "--user", "show"]:
            return 0, properties.get((argv[3], argv[5]), "") + "\n"
        if argv[0] == "/usr/bin/python3" and argv[1] == "-c":
            return python_rc, ""
        if argv[0] == "/usr/bin/python3" and argv[-3:-1] == ["list", "--limit"]:
            return ledger_rc, json.dumps({"runs": ledger or [], "truncated": False})
        return None, ""

    runner.calls = calls
    return runner


GOOD_UNITS = {
    ("meute-managed-recover.timer", "LoadState"): "loaded",
    ("meute-managed-recover.timer", "ActiveState"): "active",
    ("meute-daily.service", "ExecStart"): "{ path=/x/bin/meute ; argv[]=/x/bin/meute managed-run scheduled daily }",
    ("meute-weekly.service", "ExecStart"): "{ path=/x/bin/meute ; argv[]=/x/bin/meute scheduled weekly }",
}


class CheckTests(unittest.TestCase):
    def test_modules_fail_when_the_managed_interpreter_cannot_import(self):
        self.assertEqual(pilot.check_modules(ROOT, make_runner(python_rc=1))[0], pilot.FAIL)
        self.assertEqual(pilot.check_modules(ROOT, make_runner())[0], pilot.OK)

    def test_recovery_timer_states(self):
        absent = {("meute-managed-recover.timer", "LoadState"): "not-found"}
        inactive = {("meute-managed-recover.timer", "LoadState"): "loaded",
                    ("meute-managed-recover.timer", "ActiveState"): "inactive"}
        self.assertEqual(pilot.check_recovery_timer(ROOT, make_runner(absent))[0], pilot.FAIL)
        self.assertEqual(pilot.check_recovery_timer(ROOT, make_runner(inactive))[0], pilot.FAIL)
        self.assertEqual(pilot.check_recovery_timer(ROOT, make_runner(GOOD_UNITS))[0], pilot.OK)

    def test_recovery_timer_unreadable_manager_warns_and_never_crashes(self):
        self.assertEqual(pilot.check_recovery_timer(ROOT, lambda *a, **k: (None, ""))[0], pilot.WARN)

    def test_slots_need_exactly_one_managed_slot(self):
        both = dict(GOOD_UNITS)
        both[("meute-weekly.service", "ExecStart")] = "argv[]=/x/bin/meute managed-run scheduled weekly"
        none = dict(GOOD_UNITS)
        none[("meute-daily.service", "ExecStart")] = "argv[]=/x/bin/meute run daily"
        level, _, detail = pilot.check_slots(ROOT, make_runner(GOOD_UNITS))
        self.assertEqual((level, "daily" in detail), (pilot.OK, True))
        self.assertEqual(pilot.check_slots(ROOT, make_runner(both))[0], pilot.WARN)
        self.assertEqual(pilot.check_slots(ROOT, make_runner(none))[0], pilot.FAIL)

    def test_a_slot_named_for_the_other_slot_does_not_count(self):
        swapped = dict(GOOD_UNITS)
        swapped[("meute-daily.service", "ExecStart")] = "managed-run scheduled weekly"
        self.assertEqual(pilot.check_slots(ROOT, make_runner(swapped))[0], pilot.FAIL)

    def test_ledger_reports_live_and_held_runs(self):
        self.assertEqual(pilot.check_ledger(ROOT, make_runner())[0], pilot.OK)
        done = [{"phase": "finished"}]
        self.assertEqual(pilot.check_ledger(ROOT, make_runner(ledger=done))[0], pilot.OK)
        reconciled = [{"phase": "unconfirmed", "fleet_hold": False}]
        self.assertEqual(pilot.check_ledger(ROOT, make_runner(ledger=reconciled))[0], pilot.OK)
        live = [{"phase": "running"}, {"phase": "unconfirmed", "fleet_hold": True}]
        level, _, detail = pilot.check_ledger(ROOT, make_runner(ledger=live))
        self.assertEqual((level, "2 run" in detail), (pilot.WARN, True))
        pending = [{"phase": "finished", "scratch_cleanup_pending": True}]
        self.assertEqual(pilot.check_ledger(ROOT, make_runner(ledger=pending))[0], pilot.WARN)
        self.assertEqual(pilot.check_ledger(ROOT, make_runner(ledger_rc=1))[0], pilot.WARN)

    def test_writes_flag_is_read_from_the_checkout_state_dir(self):
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, "state"))
            self.assertEqual(pilot.check_writes(root)[0], pilot.WARN)
            Path(root, "state", "fleet-writes.enabled").write_text("")  # a bare touch is not enough
            self.assertEqual(pilot.check_writes(root)[0], pilot.WARN)
            Path(root, "state", "fleet-writes.enabled").write_text(
                json.dumps({"m2_ack": True, "selftest": {"ok": True}}))
            self.assertEqual(pilot.check_writes(root)[0], pilot.OK)


class CredentialTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.browser = os.path.join(self.dir.name, "browser.json")
        self.paseo = os.path.join(self.dir.name, "paseo.json")
        os.umask(0o077)

    def make(self, path, operator, scopes):
        return managed_web.create_credential(path, operator, scopes)

    def test_not_checked_without_both_files(self):
        self.assertEqual(pilot.check_credentials(ROOT)[0], pilot.WARN)
        self.assertEqual(pilot.check_credentials(ROOT, self.browser)[0], pilot.WARN)

    def test_distinct_private_files_with_plugin_scopes_pass(self):
        self.make(self.browser, "alice", ["read", "start"])
        self.make(self.paseo, "plugin", ["read", "start", "stop"])
        level, _, detail = pilot.check_credentials(ROOT, self.browser, self.paseo)
        self.assertEqual(level, pilot.OK)
        self.assertNotIn("sha256", detail)

    def test_extra_plugin_scopes_warn_by_name(self):
        self.make(self.browser, "alice", ["read"])
        self.make(self.paseo, "plugin", ["read", "reconcile", "budget"])
        level, _, detail = pilot.check_credentials(ROOT, self.browser, self.paseo)
        self.assertEqual(level, pilot.WARN)
        self.assertIn("budget,reconcile", detail)

    def test_shared_token_fails(self):
        token = self.make(self.browser, "alice", ["read"])
        record = json.loads(Path(self.browser).read_text())
        Path(self.paseo).write_text(json.dumps([{**record[0], "operator": "plugin"}]))
        os.chmod(self.paseo, 0o600)
        self.assertEqual(pilot.check_credentials(ROOT, self.browser, self.paseo)[0], pilot.FAIL)
        self.assertTrue(token)

    def test_group_readable_file_fails_without_echoing_contents(self):
        self.make(self.browser, "alice", ["read"])
        self.make(self.paseo, "plugin", ["read"])
        os.chmod(self.paseo, 0o640)
        level, _, detail = pilot.check_credentials(ROOT, self.browser, self.paseo)
        self.assertEqual(level, pilot.FAIL)
        self.assertNotIn("plugin", detail)

    def test_missing_file_fails(self):
        self.make(self.browser, "alice", ["read"])
        level, _, _ = pilot.check_credentials(ROOT, self.browser, os.path.join(self.dir.name, "nope.json"))
        self.assertEqual(level, pilot.FAIL)


class ReportTests(unittest.TestCase):
    def results(self, *levels):
        names = ["modules", "systemd", "writes", "credentials", "recovery", "slots", "ledger"]
        return [(lvl, names[i], f"detail {i}") for i, lvl in enumerate(levels)]

    def test_first_failing_step_is_the_last_line(self):
        text, code = pilot.report(self.results(pilot.OK, pilot.OK, pilot.WARN, pilot.FAIL, pilot.FAIL))
        self.assertEqual(code, 1)
        self.assertEqual(text.splitlines()[-1], "  first failing step: credentials")

    def test_nothing_failed_prints_the_pre_window_checklist(self):
        text, code = pilot.report(self.results(pilot.OK, pilot.WARN, pilot.OK))
        self.assertEqual(code, 0)
        last = text.splitlines()[-1]
        self.assertIn("back up, drain, inspect", last)
        self.assertIn("prepare-a-maintenance-window", last)

    def test_install_command_only_with_maintenance_ack(self):
        plain, _ = pilot.report(self.results(pilot.OK))
        acked, _ = pilot.report(self.results(pilot.OK), maintenance_ack=True)
        self.assertNotIn("install-timers", plain)
        self.assertIn("install-timers --managed-slot daily", acked)

    def test_ack_never_prints_install_when_a_step_failed(self):
        text, _ = pilot.report(self.results(pilot.FAIL), maintenance_ack=True)
        self.assertNotIn("install-timers", text)

    def test_no_rollback_line_and_provider_login_is_labelled_unprobed(self):
        text, _ = pilot.report(self.results(pilot.OK), maintenance_ack=True)
        self.assertNotIn("rollback", text.lower())
        self.assertIn("provider login: not probed here", text)
        self.assertIn("owner-triggered stop", text)

    def test_a_crashing_probe_becomes_a_warning_not_a_traceback(self):
        def boom(*a, **k):
            raise RuntimeError("boom")
        original = pilot.check_modules
        pilot.check_modules = boom
        try:
            results = pilot.run_checks(ROOT, runner=make_runner(GOOD_UNITS))
        finally:
            pilot.check_modules = original
        self.assertEqual(results[0][0], pilot.WARN)
        self.assertEqual(len(results), 7)

    def test_run_checks_runs_only_read_commands(self):
        runner = make_runner(GOOD_UNITS)
        pilot.run_checks(ROOT, runner=runner)
        for argv in runner.calls:
            self.assertIn(argv[0], {"systemctl", "/usr/bin/python3"})
            if argv[0] == "systemctl":
                self.assertEqual(argv[1:3], ["--user", "show"])
            else:
                self.assertTrue(argv[1] == "-c" or argv[-3:-1] == ["list", "--limit"], argv)


class DispatchTests(unittest.TestCase):
    def test_meute_doctor_pilot_dispatches_and_exits_0_or_1(self):
        import subprocess
        done = subprocess.run([str(ROOT / "bin" / "meute"), "doctor", "--pilot", "--paseo", "/nonexistent"],
                              capture_output=True, text=True, timeout=60)
        self.assertIn(done.returncode, (0, 1))
        self.assertIn("managed pilot (read-only)", done.stdout)
        self.assertIn("provider login: not probed here", done.stdout)


if __name__ == "__main__":
    unittest.main()
