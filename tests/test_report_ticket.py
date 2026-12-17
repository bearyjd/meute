"""What `meute promote` copies of a finding into a ticket's notes (lib/report.py)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "lib"))
import report  # noqa: E402

REPORT = """---
repo: alpha
task: audit-security
---

## Findings

### [HIGH] {title}
- **Location:** `src/a.py:3`

{body}

## Run notes
private trailing section
"""


def finding(body, title="Title"):
    text = REPORT.format(title=title, body=body)
    return report.parse_findings(report.split_report(text)[1])[0]


def notes_for(body):
    return report.ticket_fields(finding(body), "alpha/audit-2026-01-01")["notes"]


class TicketNotesTest(unittest.TestCase):
    def test_body_is_copied_with_header_and_closing_line(self):
        notes = notes_for("The exploit path is X.")
        self.assertTrue(notes.startswith("[HIGH] at src/a.py:3. Promoted from alpha/audit-2026-01-01."))
        self.assertIn("The exploit path is X.", notes)
        self.assertIn("**Location:** `src/a.py:3`", notes)
        self.assertTrue(notes.endswith("[end of quoted finding]"))

    def test_following_section_is_not_copied(self):
        self.assertNotIn("private trailing section", notes_for("body"))

    def test_short_body_has_no_truncation_marker(self):
        self.assertNotIn("[truncated", notes_for("x" * (report.NOTES_BODY_CAP - 100)))

    def test_long_body_is_capped_and_marked(self):
        notes = notes_for("y" * (report.NOTES_BODY_CAP * 3))
        self.assertIn("[truncated: first %d of " % report.NOTES_BODY_CAP, notes)
        self.assertLess(notes.count("y"), report.NOTES_BODY_CAP + 1)
        self.assertTrue(notes.endswith("[end of quoted finding]"))

    def test_control_characters_are_removed(self):
        notes = notes_for("a\x00b\x07c\x1b[31md\re\x7ff\x85g‮h i\tj")
        for bad in ("\x00", "\x07", "\x1b", "\r", "\x7f", "\x85", "‮", " ", "\t"):
            self.assertNotIn(bad, notes)
        self.assertIn("abc[31mdefg", notes.replace("\n", ""))

    def test_newlines_survive(self):
        self.assertIn("one\ntwo", notes_for("one\r\ntwo"))

    def test_credentials_are_redacted_even_when_split_by_a_control_character(self):
        token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0"
        notes = notes_for(f"key {token} and gh\x00p_{'Z9y8X7w6V5u4T3s2R1q0'}")
        self.assertNotIn(token, notes)
        self.assertNotIn("Z9y8X7w6V5u4T3s2R1q0", notes)
        self.assertIn("[REDACTED]", notes)

    def test_template_variables_cannot_survive(self):
        notes = notes_for("see {{TICKET_ID}} and {{ISSUE_CONTENT}}")
        self.assertNotIn("{{", notes)
        self.assertNotIn("}}", notes)

    def test_title_is_cleaned(self):
        fields = report.ticket_fields(finding("b", title="bad\x1btitle"), "s")
        self.assertEqual(fields["title"], "badtitle")

    def test_notes_round_trip_through_yaml(self):
        import yaml
        notes = notes_for("q: 'x' # not a comment\n- item\n: colon\n")
        self.assertEqual(yaml.safe_load(yaml.safe_dump({"notes": notes}))["notes"], notes)


class TicketCommandTest(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, os.path.join(ROOT, "lib", "report.py"), *args],
                              capture_output=True, text=True)

    def test_cli_prints_title_and_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "r.md")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(REPORT.format(title="T", body="the body"))
            done = self.run_cli("ticket", path, "1", "alpha/r")
            self.assertEqual(done.returncode, 0, done.stderr)
            fields = json.loads(done.stdout)
            self.assertEqual(fields["title"], "T")
            self.assertIn("the body", fields["notes"])
            missing = self.run_cli("ticket", path, "9", "alpha/r")
            self.assertEqual(missing.returncode, 2)


if __name__ == "__main__":
    unittest.main()
