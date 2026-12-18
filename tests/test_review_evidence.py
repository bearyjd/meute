"""lib/report.py evidence: a review verdict needs a cited test run (PRP-004 4.3, stricter bar)."""

import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "lib"))

import report  # noqa: E402

FENCE = "`" * 3
ALLOWED = "Bash(pytest:*) Bash(npm test:*) Bash(ls:*)"


def msg(evidence, verdict="approve"):
    findings = "" if verdict == "approve" else "  - a.py:1 bad\n"
    body = "## Summary\n\nok\n\n## Review\n\nchecked\n\n"
    if evidence is not None:
        body += "## Test evidence\n\n" + evidence + "\n\n"
    return body + f"## Verdict\n\n{FENCE}\nverdict: {verdict}\nfindings:\n{findings}{FENCE}\n"


GOOD = "Command: pytest tests -q\nExit status: 0\n> 3 passed in 0.1s"


class Evidence(unittest.TestCase):
    def test_good_citation(self):
        got = report.parse_evidence(msg(GOOD), "approve", ALLOWED)
        self.assertEqual(got, {"commands": ["pytest tests -q"], "exits": [0]})

    def test_missing_section(self):
        with self.assertRaisesRegex(report.ReportError, "no Test evidence section"):
            report.parse_evidence(msg(None), "approve", ALLOWED)

    def test_prose_is_not_evidence(self):
        with self.assertRaisesRegex(report.ReportError, "no Command"):
            report.parse_evidence(msg("I ran the tests and they passed."), "approve", ALLOWED)

    def test_each_part_is_required(self):
        with self.assertRaisesRegex(report.ReportError, "no Exit status"):
            report.parse_evidence(msg("Command: pytest\n> ok"), "approve", ALLOWED)
        with self.assertRaisesRegex(report.ReportError, "no quoted output"):
            report.parse_evidence(msg("Command: pytest\nExit status: 0"), "approve", ALLOWED)
        with self.assertRaisesRegex(report.ReportError, "no quoted output"):
            report.parse_evidence(msg("Command: pytest\nExit status: 0\n>   "), "approve", ALLOWED)

    def test_a_read_only_command_is_not_a_test_run(self):
        for command in ("ls", "cat f.txt", "git log", "echo ok", "which pytest", "command -v pytest"):
            with self.assertRaisesRegex(report.ReportError, "not a test run", msg=command):
                report.parse_evidence(msg(f"Command: {command}\nExit status: 0\n> x"), "approve", ALLOWED)

    def test_command_must_be_on_the_allowlist(self):
        with self.assertRaisesRegex(report.ReportError, "not one this stage may run"):
            report.parse_evidence(msg("Command: make install\nExit status: 0\n> x"), "approve", ALLOWED)
        # a prefix match is on a word boundary: `pytestx` is not `pytest`
        with self.assertRaisesRegex(report.ReportError, "not one this stage may run"):
            report.parse_evidence(msg("Command: pytestx\nExit status: 0\n> x"), "approve", ALLOWED)
        # no allow-list given: only the shape is checked
        report.parse_evidence(msg("Command: make install\nExit status: 0\n> x"), "approve", "")

    def test_approve_needs_a_passing_run(self):
        failing = "Command: pytest\nExit status: 1\n> 1 failed"
        with self.assertRaisesRegex(report.ReportError, "no passing test run"):
            report.parse_evidence(msg(failing), "approve", ALLOWED)
        # a failing run is fine evidence for a verdict that is not an approve
        report.parse_evidence(msg(failing, "changes"), "changes", ALLOWED)
        both = failing + "\n\nCommand: pytest -k fixed\nExit status: 0\n> 1 passed"
        report.parse_evidence(msg(both), "approve", ALLOWED)

    def test_exit_status_is_paired_with_its_own_command(self):
        # A failing test run beside a passing command that is not a test run.
        for other in ("ls", "python3 -c print(1)"):
            mixed = ("Command: pytest tests\nExit status: 1\n> FAILED\n"
                     f"Command: {other}\nExit status: 0\n> a.txt")
            with self.assertRaisesRegex(report.ReportError, "no passing test run"):
                report.parse_evidence(msg(mixed), "approve", ALLOWED)
        # the passing run must itself be on the allow-list
        off = ("Command: pytest\nExit status: 1\n> FAILED\n"
               "Command: make install\nExit status: 0\n> done")
        with self.assertRaisesRegex(report.ReportError, "no passing test run"):
            report.parse_evidence(msg(off), "approve", "Bash(pytest:*)")
        # a passing run with no output of its own does not count
        bare = "Command: pytest\nExit status: 0\nCommand: pytest -x\nExit status: 1\n> FAILED"
        with self.assertRaises(report.ReportError):
            report.parse_evidence(msg(bare), "approve", ALLOWED)

    def test_section_ends_at_the_next_heading(self):
        text = msg("nothing here") + "\n"
        text = text.replace("## Verdict\n", "## Verdict\n\nCommand: pytest\nExit status: 0\n> late\n")
        with self.assertRaisesRegex(report.ReportError, "no Command"):
            report.parse_evidence(text, "approve", ALLOWED)

    def test_error_does_not_repeat_report_text(self):
        try:
            report.parse_evidence(msg("Command: SECRET-TOKEN-123\nExit status: 0\n> x"), "approve", ALLOWED)
        except report.ReportError as error:
            self.assertNotIn("SECRET-TOKEN-123", str(error))


class Cli(unittest.TestCase):
    def run_cli(self, text, allowed=ALLOWED):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "r.md")
            with open(path, "w") as handle:
                handle.write("---\nstatus: ok\n---\n\n" + text)
            return subprocess.run([sys.executable, os.path.join(REPO, "lib", "report.py"), "evidence", path, allowed],
                                  capture_output=True, text=True)

    def test_exit_codes(self):
        done = self.run_cli(msg(GOOD))
        self.assertEqual(done.returncode, 0, done.stderr)
        done = self.run_cli(msg(None))
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(done.stdout, "")
        self.assertEqual(len(done.stderr.strip().splitlines()), 1)

    def test_a_missing_verdict_is_a_failure_too(self):
        done = self.run_cli("## Summary\n\nx\n\n## Test evidence\n\n" + GOOD + "\n")
        self.assertNotEqual(done.returncode, 0)


if __name__ == "__main__":
    unittest.main()
