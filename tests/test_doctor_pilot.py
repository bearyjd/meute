"""`meute doctor --pilot`: a read-only checklist; every probe is a stub here."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tui"))
import doctor_pilot as pilot  # noqa: E402
import managed_web  # noqa: E402


def make_runner(properties=None, python_rc=0, ledger=None, ledger_rc=0):
    """A stand-in for subprocess: answers `systemctl --user show UNIT -p PROP` from a table."""
    properties = properties or {}
    calls = []

    def runner(argv, timeout=8):
        calls.append(list(argv))
        if argv[:3] == ["systemctl", "--user", "show"]:
            value = properties.get((argv[3], argv[5]))
            return (None, "") if value is None else (0, value + "\n")
        if argv[:3] == ["/usr/bin/python3", "-B", "-c"]:
            return python_rc, ""
        if argv[0] == "/usr/bin/python3" and argv[-3:-1] == ["list", "--limit"]:
            return ledger_rc, json.dumps({"runs": ledger or [], "truncated": False})
        return None, ""

    runner.calls = calls
    return runner


def units(root=ROOT, daily=True, weekly=False, recover=True, timers_active=True):
    exe = f"{{ path={root}/bin/meute ; argv[]={root}/bin/meute"
    table = {
        ("meute-daily.service", "ExecStart"):
            f"{exe} managed-run scheduled daily }}" if daily else f"{exe} run daily }}",
        ("meute-weekly.service", "ExecStart"):
            f"{exe} managed-run scheduled weekly }}" if weekly else f"{exe} run weekly }}",
        ("meute-daily.timer", "ActiveState"): "active" if timers_active else "inactive",
        ("meute-weekly.timer", "ActiveState"): "active" if timers_active else "inactive",
    }
    if recover:
        table.update({
            ("meute-managed-recover.timer", "LoadState"): "loaded",
            ("meute-managed-recover.timer", "ActiveState"): "active",
            ("meute-managed-recover.service", "ExecStart"): f"{exe} managed-run recover }}",
        })
    else:
        table[("meute-managed-recover.timer", "LoadState")] = "not-found"
    return table


def tree(store=True, marker=False):
    base = tempfile.TemporaryDirectory()
    state = Path(base.name, "state")
    (state / "managed-runs").mkdir(parents=True)
    if store:
        (state / "managed-runs" / "runs.sqlite3").write_text("")
    if marker:
        (state / ".managed-runs-initialized").write_text("")
    return base


class CheckTests(unittest.TestCase):
    def test_modules(self):
        self.assertEqual(pilot.check_modules(ROOT, make_runner(python_rc=1))[0], pilot.FAIL)
        self.assertEqual(pilot.check_modules(ROOT, make_runner())[0], pilot.OK)

    def test_recovery_timer_states(self):
        self.assertEqual(pilot.check_recovery_timer(ROOT, make_runner(units(recover=False)))[0], pilot.TODO)
        inactive = units()
        inactive[("meute-managed-recover.timer", "ActiveState")] = "inactive"
        self.assertEqual(pilot.check_recovery_timer(ROOT, make_runner(inactive))[0], pilot.FAIL)
        self.assertEqual(pilot.check_recovery_timer(ROOT, make_runner(units()))[0], pilot.OK)

    def test_recovery_timer_must_run_recover_from_this_checkout(self):
        wrong_cmd = units()
        wrong_cmd[("meute-managed-recover.service", "ExecStart")] = f"{{ path={ROOT}/bin/meute ; argv[]=x run }}"
        self.assertEqual(pilot.check_recovery_timer(ROOT, make_runner(wrong_cmd))[0], pilot.FAIL)
        level, _, detail = pilot.check_recovery_timer(ROOT, make_runner(units(root="/elsewhere/checkout")))
        self.assertEqual(level, pilot.FAIL)
        self.assertIn("/elsewhere/checkout", detail)

    def test_unreadable_manager_is_a_failure_not_a_pass(self):
        nothing = lambda *a, **k: (None, "")
        self.assertEqual(pilot.check_recovery_timer(ROOT, nothing)[0], pilot.FAIL)
        self.assertEqual(pilot.check_slots(ROOT, nothing)[0], pilot.FAIL)

    def test_slots(self):
        level, _, detail = pilot.check_slots(ROOT, make_runner(units()))
        self.assertEqual((level, "daily" in detail), (pilot.OK, True))
        self.assertEqual(pilot.check_slots(ROOT, make_runner(units(daily=True, weekly=True)))[0], pilot.WARN)
        self.assertEqual(pilot.check_slots(ROOT, make_runner(units(daily=False)))[0], pilot.TODO)

    def test_a_managed_slot_with_an_inactive_timer_fails(self):
        self.assertEqual(pilot.check_slots(ROOT, make_runner(units(timers_active=False)))[0], pilot.FAIL)

    def test_units_from_another_checkout_fail_and_name_it(self):
        level, _, detail = pilot.check_slots(ROOT, make_runner(units(root="/elsewhere/checkout")))
        self.assertEqual(level, pilot.FAIL)
        self.assertIn("/elsewhere/checkout", detail)

    def test_a_slot_named_for_the_other_slot_does_not_count(self):
        swapped = units()
        swapped[("meute-daily.service", "ExecStart")] = (
            f"{{ path={ROOT}/bin/meute ; argv[]=x managed-run scheduled weekly }}")
        self.assertEqual(pilot.check_slots(ROOT, make_runner(swapped))[0], pilot.TODO)

    def test_ledger_with_no_store_and_no_marker_is_a_distinct_ok(self):
        base = tempfile.TemporaryDirectory()
        self.addCleanup(base.cleanup)
        level, _, detail = pilot.check_ledger(base.name, make_runner())
        self.assertEqual(level, pilot.OK)
        self.assertIn("no ledger yet", detail)
        self.assertIn("this checkout's state/", detail)

    def test_ledger_with_a_marker_but_unreadable_store_fails(self):
        base = tree(store=False, marker=True)
        self.addCleanup(base.cleanup)
        self.assertEqual(pilot.check_ledger(base.name, make_runner(ledger_rc=1))[0], pilot.FAIL)

    def test_ledger_busy_held_and_pending_cleanup_fail(self):
        base = tree()
        self.addCleanup(base.cleanup)
        self.assertEqual(pilot.check_ledger(base.name, make_runner())[0], pilot.OK)
        done = [{"phase": "finished"}]
        self.assertEqual(pilot.check_ledger(base.name, make_runner(ledger=done))[0], pilot.OK)
        reconciled = [{"phase": "unconfirmed", "fleet_hold": False}]
        self.assertEqual(pilot.check_ledger(base.name, make_runner(ledger=reconciled))[0], pilot.OK)
        live = [{"phase": "running"}, {"phase": "unconfirmed", "fleet_hold": True}]
        level, _, detail = pilot.check_ledger(base.name, make_runner(ledger=live))
        self.assertEqual((level, "2 run" in detail), (pilot.FAIL, True))
        pending = [{"phase": "finished", "scratch_cleanup_pending": True}]
        self.assertEqual(pilot.check_ledger(base.name, make_runner(ledger=pending))[0], pilot.FAIL)

    def test_ledger_garbage_output_fails(self):
        base = tree()
        self.addCleanup(base.cleanup)
        self.assertEqual(pilot.check_ledger(base.name, lambda argv, timeout=8: (0, "not json"))[0], pilot.FAIL)

    def test_an_unreadable_execstart_is_a_failure_never_the_same_checkout(self):
        for odd in (f"{{ path=/usr/bin/env ; argv[]=/usr/bin/env {ROOT}/bin/meute managed-run scheduled daily }}",
                    "{ path=/tmp/my dir/bin/meute ; argv[]=x managed-run scheduled daily }",
                    "{ path=bin/meute ; argv[]=bin/meute managed-run scheduled daily }"):
            table = units()
            table[("meute-daily.service", "ExecStart")] = odd
            level, _, detail = pilot.check_slots(ROOT, make_runner(table))
            if "/tmp/my dir" in odd:   # spaces are readable; it is simply another checkout
                self.assertEqual(level, pilot.FAIL, odd)
            else:
                self.assertEqual(level, pilot.FAIL, odd)
                self.assertIn("cannot tell which checkout", detail)
        table = units()
        table[("meute-managed-recover.service", "ExecStart")] = f"{{ path=/usr/bin/env ; argv[]=env {ROOT}/bin/meute managed-run recover }}"
        level, _, detail = pilot.check_recovery_timer(ROOT, make_runner(table))
        self.assertEqual(level, pilot.FAIL)
        self.assertIn("cannot tell which checkout", detail)

    def test_a_second_execstart_entry_is_a_failure(self):
        two = units()
        two[("meute-daily.service", "ExecStart")] = (
            f"{{ path={ROOT}/bin/meute ; argv[]=a managed-run scheduled daily ; }}\n"
            "{ path=/other/bin/meute ; argv[]=x ; }")
        level, _, detail = pilot.check_slots(ROOT, make_runner(two))
        self.assertEqual(level, pilot.FAIL)
        self.assertIn("cannot tell which checkout", detail)
        mirror = units()
        mirror[("meute-managed-recover.service", "ExecStart")] = (
            f"{{ path={ROOT}/bin/meute ; argv[]=a run ; }}\n"
            "{ path=/other/bin/meute ; argv[]=x managed-run recover ; }")
        self.assertEqual(pilot.check_recovery_timer(ROOT, make_runner(mirror))[0], pilot.FAIL)

    def test_a_semicolon_in_a_path_never_leaks_unit_text_into_the_message(self):
        odd = units()
        odd[("meute-daily.service", "ExecStart")] = (
            f"{{ path=/a b ; argv[]=x {ROOT}/bin/meute managed-run scheduled daily }}")
        level, _, detail = pilot.check_slots(ROOT, make_runner(odd))
        self.assertEqual(level, pilot.FAIL)
        self.assertNotIn("argv[]", detail)

    def test_the_binary_name_and_subcommand_must_match_whole_words(self):
        evil = units()
        evil[("meute-daily.service", "ExecStart")] = f"{{ path={ROOT}/bin/meute-evil ; argv[]=x managed-run scheduled daily }}"
        self.assertEqual(pilot.check_slots(ROOT, make_runner(evil))[0], pilot.FAIL)
        longer = units()
        longer[("meute-managed-recover.service", "ExecStart")] = f"{{ path={ROOT}/bin/meute ; argv[]=x managed-run recover-x }}"
        self.assertEqual(pilot.check_recovery_timer(ROOT, make_runner(longer))[0], pilot.FAIL)
        daily_x = units()
        daily_x[("meute-daily.service", "ExecStart")] = f"{{ path={ROOT}/bin/meute ; argv[]=x managed-run scheduled daily-x }}"
        self.assertEqual(pilot.check_slots(ROOT, make_runner(daily_x))[0], pilot.TODO)

    def test_the_ledger_is_listed_with_the_widest_limit(self):
        base = tree()
        self.addCleanup(base.cleanup)
        runner = make_runner()
        pilot.check_ledger(base.name, runner)
        listing = [c for c in runner.calls if "list" in c][0]
        self.assertEqual(listing[-2:], ["--limit", "200"])

    def test_writes_flag_is_read_from_the_given_checkout(self):
        base = tree()
        self.addCleanup(base.cleanup)
        self.assertEqual(pilot.check_writes(base.name)[0], pilot.TODO)
        Path(base.name, "state", "fleet-writes.enabled").write_text("")  # a bare touch is not enough
        self.assertEqual(pilot.check_writes(base.name)[0], pilot.TODO)
        Path(base.name, "state", "fleet-writes.enabled").write_text(
            json.dumps({"m2_ack": True, "selftest": {"ok": True}}))
        self.assertEqual(pilot.check_writes(base.name)[0], pilot.OK)


class CredentialTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.browser = os.path.join(self.dir.name, "browser.json")
        self.paseo = os.path.join(self.dir.name, "paseo.json")
        os.umask(0o077)

    def make(self, path, operator, scopes):
        return managed_web.create_credential(path, operator, scopes)

    def test_not_passing_both_files_is_a_failure_not_a_skip(self):
        self.assertEqual(pilot.check_credentials(ROOT)[0], pilot.FAIL)
        self.assertEqual(pilot.check_credentials(ROOT, self.browser)[0], pilot.FAIL)

    def test_distinct_private_files_with_plugin_scopes_pass(self):
        self.make(self.browser, "alice", ["read", "start"])
        self.make(self.paseo, "plugin", ["read", "start", "stop"])
        level, _, detail = pilot.check_credentials(ROOT, self.browser, self.paseo)
        self.assertEqual(level, pilot.OK)
        self.assertNotIn("sha256", detail)
        self.assertNotIn("alice", detail)

    def test_permissions_are_never_pooled(self):
        self.make(self.browser, "alice", ["read"])
        secret = self.make(self.paseo, "viewer", ["read", "stop"])
        self.make(self.paseo, "launcher", ["read", "start"])
        level, _, detail = pilot.check_credentials(ROOT, self.browser, self.paseo)
        self.assertEqual(level, pilot.WARN)
        self.assertIn("browser scope sets [read]", detail)
        self.assertIn("paseo scope sets [read,start | read,stop]", detail)
        self.assertIn("no single Paseo credential", detail)
        self.assertIn("GET session", detail)
        for private in (secret, "alice", "viewer", "launcher", str(self.paseo)):
            self.assertNotIn(private, detail)

    def test_extra_plugin_scopes_warn_by_name(self):
        self.make(self.browser, "alice", ["read"])
        self.make(self.paseo, "plugin", ["read", "reconcile", "budget"])
        level, _, detail = pilot.check_credentials(ROOT, self.browser, self.paseo)
        self.assertEqual(level, pilot.WARN)
        self.assertIn("budget,reconcile", detail)

    def test_shared_token_fails(self):
        self.make(self.browser, "alice", ["read"])
        record = json.loads(Path(self.browser).read_text())
        Path(self.paseo).write_text(json.dumps([{**record[0], "operator": "plugin"}]))
        os.chmod(self.paseo, 0o600)
        self.assertEqual(pilot.check_credentials(ROOT, self.browser, self.paseo)[0], pilot.FAIL)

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
    NAMES = ["modules", "systemd", "writes flag", "credentials", "recovery timer", "managed slot", "ledger"]

    def results(self, *levels):
        return [(lvl, self.NAMES[i], f"detail {i}") for i, lvl in enumerate(levels)]

    def test_first_failing_step_is_the_last_line_and_exit_is_1(self):
        text, code = pilot.report(self.results(pilot.OK, pilot.OK, pilot.TODO, pilot.FAIL, pilot.FAIL))
        self.assertEqual(code, 1)
        self.assertEqual(text.splitlines()[-1], "  first failing step: credentials")

    def test_only_todo_steps_is_not_ready_exit_1_and_not_nothing_failed(self):
        text, code = pilot.report(self.results(pilot.OK, pilot.OK, pilot.TODO, pilot.OK, pilot.TODO))
        self.assertEqual(code, 1)
        self.assertNotIn("nothing failed", text)
        self.assertIn("still to do before live controls: writes flag, recovery timer", text)
        self.assertIn("back up, drain, inspect", text)

    def test_install_command_only_with_ack_and_only_when_nothing_failed(self):
        todo = self.results(pilot.OK, pilot.OK, pilot.OK, pilot.OK, pilot.TODO)   # recovery timer missing
        self.assertNotIn("install-timers", pilot.report(todo)[0])
        self.assertIn("install-timers --managed-slot daily", pilot.report(todo, maintenance_ack=True)[0])
        failed = self.results(pilot.FAIL, pilot.OK, pilot.OK, pilot.OK, pilot.TODO)
        self.assertNotIn("install-timers", pilot.report(failed, maintenance_ack=True)[0])

    def test_a_writes_flag_todo_alone_never_prints_the_install_command(self):
        only_flag = self.results(pilot.OK, pilot.OK, pilot.TODO, pilot.OK, pilot.OK, pilot.OK, pilot.OK)
        text, code = pilot.report(only_flag, maintenance_ack=True)
        self.assertEqual(code, 1)
        self.assertNotIn("install-timers", text)
        self.assertIn("the owner's to set", text)

    def test_install_command_when_the_timer_or_slot_is_the_todo(self):
        for idx in (4, 5):
            levels = [pilot.OK] * 7
            levels[idx] = pilot.TODO
            names = self.NAMES
            text, _ = pilot.report([(lvl, names[i], "d") for i, lvl in enumerate(levels)], maintenance_ack=True)
            self.assertIn("install-timers --managed-slot daily", text)

    def test_all_ok_exits_0_and_never_prints_the_install_command(self):
        text, code = pilot.report(self.results(*[pilot.OK] * 7), maintenance_ack=True)
        self.assertEqual(code, 0)
        self.assertIn("nothing failed and nothing is left to install", text)
        self.assertNotIn("install-timers", text)

    def test_warnings_do_not_block_but_are_listed_on_the_last_line(self):
        text, code = pilot.report(self.results(pilot.OK, pilot.OK, pilot.OK, pilot.WARN, pilot.OK, pilot.WARN))
        self.assertEqual(code, 0)
        self.assertIn("2 warning(s): credentials, managed slot", text.splitlines()[-1])

    def test_no_rollback_line_and_provider_login_is_labelled_unprobed(self):
        for results in (self.results(pilot.OK), self.results(pilot.TODO), self.results(pilot.FAIL)):
            text, _ = pilot.report(results, maintenance_ack=True)
            self.assertNotIn("rollback", text.lower())
            self.assertIn("provider login: not probed here", text)
            self.assertIn("owner-triggered stop", text)

    def test_a_crashing_probe_is_a_failure_never_a_pass_or_a_traceback(self):
        def boom(*a, **k):
            raise RuntimeError("boom")
        original = pilot.check_modules
        pilot.check_modules = boom
        try:
            results = pilot.run_checks(ROOT, runner=make_runner(units()))
        finally:
            pilot.check_modules = original
        self.assertEqual(results[0][0], pilot.FAIL)
        self.assertIn("RuntimeError", results[0][2])
        self.assertEqual(len(results), 7)

    def test_run_checks_runs_only_read_commands(self):
        runner = make_runner(units())
        pilot.run_checks(ROOT, runner=runner)
        for argv in runner.calls:
            self.assertIn(argv[0], {"systemctl", "/usr/bin/python3"})
            if argv[0] == "systemctl":
                self.assertEqual(argv[1:3], ["--user", "show"])
            else:
                self.assertEqual(argv[1], "-B", argv)  # no bytecode written by a read-only tool
                self.assertTrue(argv[2] == "-c" or argv[-3:-1] == ["list", "--limit"], argv)


class DispatchTests(unittest.TestCase):
    def run_meute(self, *args):
        return subprocess.run([str(ROOT / "bin" / "meute"), "doctor", *args],
                              capture_output=True, text=True, timeout=60)

    def test_doctor_help_describes_both_modes_without_running_checks(self):
        for args in (["--help"], ["--pilot", "-h"]):
            done = self.run_meute(*args)
            self.assertEqual(done.returncode, 0, args)
            help_text = " ".join(done.stdout.split())
            self.assertIn("meute doctor --pilot [--browser FILE] [--paseo FILE]", help_text)
            self.assertIn("fleet deployability", help_text)
            self.assertIn("checkout the timers use", help_text)
            self.assertIn("both credential files", help_text)
            self.assertNotIn("managed pilot (read-only)", help_text)
            self.assertNotIn("binaries", help_text)

    def test_missing_pilot_is_a_usage_error_not_a_deployability_check(self):
        for args in (["--browser", "browser.json"], ["--paseo=paseo.json"],
                     ["--maintenance-ack"], ["--pi"], ["--unknown"]):
            done = self.run_meute(*args)
            self.assertEqual(done.returncode, 2, args)
            self.assertIn("--pilot", done.stderr)
            self.assertNotIn("binaries", done.stdout)

    def test_pilot_is_recognised_in_any_position(self):
        for args in (["--pilot", "--paseo", "/nonexistent"],
                     ["--paseo", "/nonexistent", "--pilot"],
                     ["--maintenance-ack", "--pilot"]):
            done = self.run_meute(*args)
            self.assertIn(done.returncode, (0, 1), args)
            self.assertIn("managed pilot (read-only)", done.stdout, args)
            self.assertIn("provider login: not probed here", done.stdout, args)

    def test_credentials_not_passed_is_never_a_green_run(self):
        done = self.run_meute("--pilot")
        self.assertEqual(done.returncode, 1)
        self.assertIn("FAIL credentials: not checked", done.stdout)

    def test_pilot_with_a_value_or_prefix_is_not_the_legacy_doctor(self):
        for arg in ("--pilot=1", "--pilots"):
            done = self.run_meute(arg)
            self.assertEqual(done.returncode, 2, arg)
            self.assertNotIn("binaries", done.stdout, arg)

    def test_a_mistyped_pilot_flag_is_a_usage_error_not_the_legacy_doctor(self):
        for arg in ("--pilo", "--pil"):
            done = self.run_meute(arg)
            self.assertEqual(done.returncode, 2, arg)
            self.assertNotIn("binaries", done.stdout, arg)

    def test_no_bytecode_is_written(self):
        before = set(Path(ROOT, "lib").glob("__pycache__/*"))
        self.run_meute("--pilot", "--paseo", "/nonexistent")
        self.assertEqual(set(Path(ROOT, "lib").glob("__pycache__/*")) - before, set())

    def test_unknown_flag_is_a_usage_error(self):
        self.assertEqual(self.run_meute("--pilot", "--bogus").returncode, 2)


if __name__ == "__main__":
    unittest.main()
