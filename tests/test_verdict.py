"""lib/report.py verdict: the review stage's fenced verdict block (PRP-004 4.3)."""

import json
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


def block(*lines, fence=FENCE):
    return "\n".join([fence, *lines, fence]) + "\n"


def message(tail, head="## Summary\n\nLooks fine.\n\n## Review\n\nChecked.\n\n"):
    return head + tail


class ParseVerdict(unittest.TestCase):
    def test_approve(self):
        got = report.parse_verdict(message(block("verdict: approve", "findings:", "  - 1. a.py:3 nit")))
        self.assertEqual(got, {"verdict": "approve", "findings": ["1. a.py:3 nit"]})

    def test_approve_with_no_findings(self):
        got = report.parse_verdict(message(block("verdict: approve", "findings:")))
        self.assertEqual(got, {"verdict": "approve", "findings": []})

    def test_changes_and_reject(self):
        for word in ("changes", "reject"):
            got = report.parse_verdict(message(block(f"verdict: {word}", "findings:", "  - 1. x.py:1 bad")))
            self.assertEqual(got["verdict"], word)
            self.assertEqual(got["findings"], ["1. x.py:1 bad"])

    def test_info_string_and_tilde_fence(self):
        text = message("~~~text\nverdict: reject\nfindings:\n  - a\n~~~\n")
        self.assertEqual(report.parse_verdict(text)["verdict"], "reject")

    def test_no_block(self):
        with self.assertRaisesRegex(report.ReportError, "no verdict block"):
            report.parse_verdict("## Summary\n\nverdict: approve\n")

    def test_other_fences_only(self):
        with self.assertRaisesRegex(report.ReportError, "no verdict block"):
            report.parse_verdict(message(block("just code")))

    def test_two_blocks(self):
        one = block("verdict: approve", "findings:")
        with self.assertRaisesRegex(report.ReportError, "more than one"):
            report.parse_verdict(message(one + "\n" + one))

    def test_two_blocks_disagreeing(self):
        text = message(block("verdict: approve", "findings:") + "\n"
                       + block("verdict: reject", "findings:", "  - a"))
        with self.assertRaisesRegex(report.ReportError, "more than one"):
            report.parse_verdict(text)

    def test_unknown_verdict(self):
        for line in ("verdict: lgtm", "verdict: approve | changes | reject", "verdict:"):
            with self.assertRaisesRegex(report.ReportError, "unknown verdict"):
                report.parse_verdict(message(block(line, "findings:")))

    def test_case_is_strict(self):
        with self.assertRaisesRegex(report.ReportError, "unknown verdict"):
            report.parse_verdict(message(block("verdict: Approve", "findings:")))

    def test_findings_missing(self):
        with self.assertRaisesRegex(report.ReportError, "findings: is missing"):
            report.parse_verdict(message(block("verdict: approve")))

    def test_findings_not_second(self):
        with self.assertRaisesRegex(report.ReportError, "findings: is missing"):
            report.parse_verdict(message(block("verdict: approve", "notes: x", "findings:")))

    def test_malformed_finding_line(self):
        with self.assertRaisesRegex(report.ReportError, "malformed findings"):
            report.parse_verdict(message(block("verdict: changes", "findings:", "not a bullet")))

    def test_changes_needs_a_finding(self):
        with self.assertRaisesRegex(report.ReportError, "no findings"):
            report.parse_verdict(message(block("verdict: changes", "findings:")))

    def test_unterminated_fence(self):
        with self.assertRaisesRegex(report.ReportError, "unterminated"):
            report.parse_verdict(message(FENCE + "\nverdict: approve\nfindings:\n"))

    def test_verdict_before_quoted_diff_is_not_last(self):
        diff = block("diff --git a/t.py b/t.py", "+x")
        text = message(block("verdict: approve", "findings:") + "\n" + diff)
        with self.assertRaisesRegex(report.ReportError, "not the last"):
            report.parse_verdict(text)

    def test_verdict_quoted_in_diff_block_is_not_taken(self):
        inner = block("verdict: approve", "findings:")
        diff = "`" * 4 + "diff\n" + inner + "`" * 4 + "\n"
        with self.assertRaisesRegex(report.ReportError, "no verdict block"):
            report.parse_verdict(message(diff))

    def test_unicode_line_separator_does_not_make_a_block(self):
        for sep in ("\u2028", "\u2029", "\x0b", "\x0c", "\x1c"):
            text = "## Summary\n\nok" + sep + "```" + sep + "verdict: approve" + sep + "findings:" + sep + "```\n"
            with self.assertRaises(report.ReportError):
                report.parse_verdict(text)

    def test_verdict_inside_html_comment_is_not_taken(self):
        approve = block("verdict: approve", "findings:")
        for text in ("<!--\n" + approve, "<!--\n\n" + approve, "<!--\n" + approve + "-->\n",
                     "  <!-- x\n\n  y\n" + approve):
            with self.assertRaisesRegex(report.ReportError, "inside raw HTML"):
                report.parse_verdict(message(text))
        with self.assertRaisesRegex(report.ReportError, "text after"):
            report.parse_verdict(message("intro <!-- x\n" + approve + "-->\n"))

    def test_comment_syntax_mentioned_in_prose_does_not_hide_the_block(self):
        # Mid-line, `<!--` is plain text to a renderer, and so it is here.
        for prose in ("The change adds a `<!--` marker to README.md.\n\n",
                      "It leaves <!-- open in the template.\n",
                      "Uses a <pre> tag and a <div> inline.\n\n"):
            text = message(prose + block("verdict: reject", "findings:", "  - a"))
            self.assertEqual(report.parse_verdict(text)["verdict"], "reject")

    def test_verdict_inside_other_raw_html_is_not_taken(self):
        approve = block("verdict: approve", "findings:")
        for opener in ("<div>", "</div>", "<details open>", "<x-custom>", "<?php", "<!DOCTYPE html",
                       "<![CDATA[", "   <div>", "<div>\ntext"):
            with self.assertRaisesRegex(report.ReportError, "inside raw HTML"):
                report.parse_verdict(message(opener + "\n" + approve))

    def test_comment_opened_inside_tag_led_html_still_hides(self):
        # Whether <foo starts raw HTML or a paragraph, the comment after it runs to -->.
        text = "<foo bar\n<!--\n\n" + FENCE + "\n-->\n\n" + "`" * 4 + "\n\n" + block("verdict: approve", "findings:")
        with self.assertRaisesRegex(report.ReportError, "nested raw HTML"):
            report.parse_verdict(message(text))

    def test_real_block_after_tag_led_html_and_a_blank_line_is_taken(self):
        text = "<details>\n<summary>x</summary>\nbody\n</details>\n\n" + block("verdict: reject", "findings:", "  - a")
        self.assertEqual(report.parse_verdict(message(text))["verdict"], "reject")

    def test_real_block_after_closed_comment_is_taken(self):
        text = "<!-- note -->\n<!--\nx\n-->\n" + block("verdict: reject", "findings:", "  - a")
        self.assertEqual(report.parse_verdict(message(text))["verdict"], "reject")

    def test_failed_run_report_is_refused(self):
        body = "# Run produced no report\n\n```\n" + "verdict: approve\nfindings:\n" + "```\n"
        for text in (body, "---\nstatus: error\n---\n" + message(block("verdict: approve", "findings:"))):
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "r.md")
                with open(path, "w") as handle:
                    handle.write(text)
                done = subprocess.run([sys.executable, os.path.join(REPO, "lib", "report.py"), "verdict", path],
                                      capture_output=True, text=True)
            self.assertEqual(done.returncode, 2)
            self.assertEqual(done.stdout, "")

    def test_text_after_block_is_an_error(self):
        for tail in ("verdict: reject\n", "Correction: reject this change.\n"):
            text = message(block("verdict: approve", "findings:")) + "\n" + tail
            with self.assertRaisesRegex(report.ReportError, "text after"):
                report.parse_verdict(text)

    def test_trailing_blank_lines_are_fine(self):
        text = message(block("verdict: approve", "findings:")) + "\n\n  \n"
        self.assertEqual(report.parse_verdict(text)["verdict"], "approve")

    def test_verdict_inside_html_pre_is_not_taken(self):
        quoted = "<pre>\n" + block("verdict: approve", "findings:") + "</pre>\n"
        with self.assertRaisesRegex(report.ReportError, "inside raw HTML"):
            report.parse_verdict(message(quoted))
        for opener in ("<PRE class=x>", "<script>", "<textarea>", "<style>\n\nx\n"):
            text = message(opener + "\n" + block("verdict: approve", "findings:"))
            with self.assertRaisesRegex(report.ReportError, "inside raw HTML"):
                report.parse_verdict(text)

    def test_real_block_after_pre_quoted_block_is_refused(self):
        # A fence inside raw HTML is refused outright, even with a real block after it.
        quoted = "<pre>\n" + block("verdict: approve", "findings:") + "</pre>\n\n"
        real = block("verdict: reject", "findings:", "  - a")
        with self.assertRaises(report.ReportError):
            report.parse_verdict(message(quoted + real))

    def test_real_block_after_closed_pre_is_taken(self):
        quoted = "<pre>\nsome output\n\nmore\n</pre>\n"
        real = block("verdict: reject", "findings:", "  - a")
        self.assertEqual(report.parse_verdict(message(quoted + real))["verdict"], "reject")

    def test_non_utf8_file_is_one_line_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bad.md")
            with open(path, "wb") as handle:
                handle.write(b"\xff\xfe")
            done = subprocess.run([sys.executable, os.path.join(REPO, "lib", "report.py"), "verdict", path],
                                  capture_output=True, text=True)
        self.assertEqual(done.returncode, 2)
        self.assertEqual(len(done.stderr.strip().splitlines()), 1)
        self.assertNotIn("Traceback", done.stderr)

    def test_quoted_example_before_real_block_is_a_duplicate(self):
        quoted = block("verdict: approve", "findings:")
        real = block("verdict: reject", "findings:", "  - a")
        with self.assertRaisesRegex(report.ReportError, "more than one"):
            report.parse_verdict(message(quoted + "\n" + real))

    def test_verdict_inside_longer_outer_fence_is_not_taken(self):
        outer = "`" * 4
        quoted = outer + "\n" + block("verdict: approve", "findings:") + outer + "\n"
        real = block("verdict: reject", "findings:", "  - a")
        # Alone, the quoted block is not a verdict: the last fenced block is the outer one.
        with self.assertRaisesRegex(report.ReportError, "no verdict block"):
            report.parse_verdict(message(quoted))
        # An outer fence left open does not let the inner block through either.
        with self.assertRaisesRegex(report.ReportError, "unterminated"):
            report.parse_verdict(message(outer + "\n" + block("verdict: approve", "findings:")))
        # With a real block after it there are two lines starting with verdict:,
        # and the parser refuses to choose, however the first one is fenced.
        with self.assertRaisesRegex(report.ReportError, "more than one"):
            report.parse_verdict(message(quoted + "\n" + real))

    def test_closing_fence_must_be_at_least_as_long_and_the_same_character(self):
        inner = "verdict: approve\nfindings:\n"
        # A shorter closing fence does not close a longer opener.
        with self.assertRaisesRegex(report.ReportError, "unterminated"):
            report.parse_verdict("`" * 4 + "\n" + inner + "`" * 3 + "\n")
        with self.assertRaisesRegex(report.ReportError, "unterminated"):
            report.parse_verdict("~" * 4 + "\n" + inner + "~" * 3 + "\n")
        # Another fence character does not close it either.
        with self.assertRaisesRegex(report.ReportError, "unterminated"):
            report.parse_verdict("`" * 3 + "\n" + inner + "~" * 3 + "\n")
        # An equal or longer closing fence does.
        self.assertEqual(report.parse_verdict("`" * 4 + "\n" + inner + "`" * 4 + "\n")["verdict"], "approve")
        self.assertEqual(report.parse_verdict("`" * 3 + "\n" + inner + "`" * 5 + "\n")["verdict"], "approve")

    def test_second_verdict_cannot_hide_in_indentation_or_a_quote(self):
        real = block("verdict: approve", "findings:")
        hidden = (
            " ```\n verdict: reject\n findings:\n   - a\n ```\n\n",
            "   ```\n   verdict: reject\n   findings:\n     - a\n   ```\n\n",
            "- item\n\n  ```\n  verdict: reject\n  findings:\n    - a\n  ```\n\n",
            "> ```\n> verdict: reject\n> findings:\n>   - a\n> ```\n\n",
            "> - ```\n>   verdict: reject\n>   ```\n\n",
            "\tverdict: reject\n\n",
            "verdict: reject\n\n",
        )
        for first in hidden:
            with self.assertRaisesRegex(report.ReportError, "more than one"):
                report.parse_verdict(message(first + real))

    def test_diff_prefixed_and_prose_mentions_are_not_verdict_lines(self):
        real = block("verdict: reject", "findings:", "  - a")
        for head in (block("diff --git a/t b/t", "+verdict: approve", "+findings:", "-verdict: reject"),
                     "My verdict: approve was tempting, but no.\n\n",
                     "**Verdict: changes** at first glance.\n\n",
                     "The `verdict:` line is parsed by lib/report.py.\n\n"):
            self.assertEqual(report.parse_verdict(message(head + "\n" + real))["verdict"], "reject")

    def test_indented_verdict_block_is_refused(self):
        for pad in (" ", "   "):
            text = message("".join(pad + ln + "\n" for ln in (FENCE, "verdict: approve", "findings:", FENCE)))
            with self.assertRaises(report.ReportError):
                report.parse_verdict(text)
        text = message(" " + FENCE + "\nverdict: approve\nfindings:\n" + FENCE + "\n")
        with self.assertRaises(report.ReportError):
            report.parse_verdict(text)

    def test_list_item_fence_cannot_swallow_an_outer_fence(self):
        # A renderer ends the list item's fence at the first unindented line, so
        # the four-backtick line opens a block that holds the verdict. Refuse.
        approve = block("verdict: approve", "findings:")
        for head in ("- a\n  " + FENCE + "\n  x\n\n" + "`" * 4 + "\n\n",
                     "- a\n  " + FENCE + "\n" + "`" * 4 + "\n\n",
                     "- <!--\n  " + FENCE + "\n  -->\n\n" + "`" * 4 + "\n\n"):
            with self.assertRaisesRegex(report.ReportError, "indented less"):
                report.parse_verdict(message(head + approve))

    def test_list_item_html_cannot_swallow_an_outer_html_block(self):
        # The list item's <pre> ends with the item, and the unindented CDATA line
        # then opens raw HTML that runs to the end. Refuse.
        text = "- <div>\n   <pre>\n<![CDATA[\n</textarea>\n\n" + block("verdict: approve", "findings:")
        with self.assertRaisesRegex(report.ReportError, "indented less"):
            report.parse_verdict(message(text))

    def test_tag_that_only_starts_like_pre_ends_at_a_blank_line_not_a_closing_tag(self):
        text = "<pre-x>\n</pre>\n" + block("verdict: approve", "findings:")
        with self.assertRaisesRegex(report.ReportError, "inside raw HTML"):
            report.parse_verdict(message(text))

    def test_code_block_inside_a_list_item_is_fine(self):
        head = "1. See:\n\n   " + FENCE + "py\n   x = 1\n\n     y = 2\n   " + FENCE + "\n\n"
        text = message(head + block("verdict: changes", "findings:", "  - a"))
        self.assertEqual(report.parse_verdict(text)["verdict"], "changes")

    def test_closing_fence_followed_by_other_whitespace_does_not_close(self):
        # Only spaces and tabs may follow a closing fence; a renderer keeps the block open.
        text = message("`" * 4 + "\nquoted\n" + "`" * 4 + "\u00a0\n" + block("verdict: approve", "findings:"))
        with self.assertRaises(report.ReportError):
            report.parse_verdict(text)

    def test_errors_never_repeat_report_text(self):
        secret = "s3cr3t-token-value"
        cases = (message(block("verdict: " + secret, "findings:")),
                 message(block("verdict: changes", "findings:", "  - ok", secret)),
                 message(block("verdict: approve", secret)),
                 message(block("verdict: approve", "findings:")) + secret + "\n")
        for text in cases:
            with self.assertRaises(report.ReportError) as caught:
                report.parse_verdict(text)
            self.assertNotIn(secret, str(caught.exception))

    def test_verdict_must_be_last_fenced_block(self):
        text = message(block("verdict: approve", "findings:") + "\n" + block("echo hi"))
        with self.assertRaisesRegex(report.ReportError, "not the last"):
            report.parse_verdict(text)

    def test_front_matter_is_ignored(self):
        text = "---\ntask: review\n---\n" + message(block("verdict: approve", "findings:"))
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "r.md")
            with open(path, "w") as handle:
                handle.write(text)
            _, body = report.read(path)
        self.assertEqual(report.parse_verdict(body)["verdict"], "approve")


class VerdictCommand(unittest.TestCase):
    def run_cli(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "r.md")
            with open(path, "w") as handle:
                handle.write(text)
            return subprocess.run([sys.executable, os.path.join(REPO, "lib", "report.py"), "verdict", path],
                                  capture_output=True, text=True)

    def test_ok_prints_json(self):
        done = self.run_cli(message(block("verdict: changes", "findings:", "  - a.py:1 x")))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {"verdict": "changes", "findings": ["a.py:1 x"]})

    def test_failure_is_nonzero_with_one_line_reason(self):
        done = self.run_cli("## Summary\n\nnothing\n")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(done.stdout, "")
        self.assertEqual(len(done.stderr.strip().splitlines()), 1)
        self.assertIn("no verdict block", done.stderr)

    def test_unclosed_front_matter_is_refused(self):
        done = self.run_cli("---\nstatus: failed\n\nx\n\n" + block("verdict: approve", "findings:"))
        self.assertEqual(done.returncode, 2)
        self.assertEqual(done.stdout, "")

    def test_a_rule_after_closed_front_matter_is_fine(self):
        done = self.run_cli("---\nstatus: ok\n---\n---\n" + message(block("verdict: approve", "findings:")))
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_numbered_list_lookalikes_are_no_verdict(self):
        for lead in ("1. verdict: changes", "1) verdict: reject", "> 12. verdict: reject"):
            done = self.run_cli(message(lead + "\n\n" + block("verdict: approve", "findings:")))
            self.assertNotEqual(done.returncode, 0, lead)
            self.assertEqual(done.stdout, "", lead)

    def test_a_fifo_or_directory_is_refused_without_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            fifo = os.path.join(tmp, "f")
            os.mkfifo(fifo)
            for path in (fifo, tmp):
                done = subprocess.run([sys.executable, os.path.join(REPO, "lib", "report.py"), "verdict", path],
                                      capture_output=True, text=True, timeout=10)
                self.assertEqual(done.returncode, 2)
                self.assertEqual(done.stdout, "")

    def test_missing_file_is_nonzero(self):
        done = subprocess.run([sys.executable, os.path.join(REPO, "lib", "report.py"), "verdict", "/nonexistent/x.md"],
                              capture_output=True, text=True)
        self.assertNotEqual(done.returncode, 0)


class Template(unittest.TestCase):
    def template(self):
        with open(os.path.join(REPO, "tasks", "review.md")) as handle:
            return handle.read()

    def test_whole_template_has_no_verdict_block(self):
        # The example sits inside a four-backtick display fence, so it is quoted text.
        with self.assertRaisesRegex(report.ReportError, "no verdict block"):
            report.parse_verdict(self.template())

    def test_displayed_example_block_is_not_a_valid_verdict(self):
        # A model that copies the displayed block verbatim must fail, not approve.
        lines = self.template().splitlines()
        start = lines.index("`" * 4)
        end = lines.index("`" * 4, start + 1)
        inner = "\n".join(lines[start + 1:end]) + "\n"
        with self.assertRaisesRegex(report.ReportError, "unknown verdict"):
            report.parse_verdict(inner)


if __name__ == "__main__":
    unittest.main()
