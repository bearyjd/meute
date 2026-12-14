#!/usr/bin/env python3
"""Report reader for meute.

bin/meute shells out to this to turn a report on disk into something a list view
can show. The runner writes reports (bin/run.sh:write_report); nothing here ever
modifies one -- a report is immutable once written, and its triage state lives
separately in state/reports.

Subcommands
    meta     <path>   -- front-matter as a JSON object
    summary  <path>   -- one-line digest for a list view
    findings <path>   -- JSON list of findings, for `meute promote` to index into
    verdict  <path>   -- the review stage's verdict block as JSON; nonzero if absent,
                         malformed or duplicated (PRP-004 4.3)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from contextlib import ExitStack

SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
ABBREV = {"CRITICAL": "CRIT", "HIGH": "HIGH", "MEDIUM": "MED", "LOW": "LOW"}

FINDING_RE = re.compile(r"^###\s+\[(CRITICAL|HIGH|MEDIUM|LOW)\]\s*(.*)$", re.M)
TEST_RE = re.compile(r"^###\s+\d+\.\s*(.*)$", re.M)
LOCATION_RE = re.compile(r"^-\s+\*\*Location:\*\*\s*(.*)$", re.M)
# A GitHub issue or PR as gh-triage names it: owner/repo#N.
ITEM_RE = re.compile(r"(?<![\w./-])[A-Za-z0-9][\w-]*/[\w.-]+#\d+")
FAILED_MARKER = "# Run produced no report"
MAX_REPORT_BYTES = 4 * 1024 * 1024


class ReportError(Exception):
    """Raised for a report this tool cannot make sense of."""


def read(path: str) -> tuple[dict, str]:
    """Split a report into (front-matter, body)."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError as error:
        raise ReportError(f"{path}: {error.strerror}") from error
    except UnicodeDecodeError as error:
        raise ReportError(f"{path}: not valid UTF-8") from error
    return split_report(text)


def read_bounded(reports: str, repo: str, name: str) -> tuple[dict, str]:
    """Read a single native report for the managed surface without following links."""
    if any(part in ("", ".", "..") or os.path.basename(part) != part for part in (repo, name)):
        raise ReportError("invalid report identity")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        with ExitStack() as closing:
            reports_fd = os.open(reports, directory_flags)
            closing.callback(os.close, reports_fd)
            repo_fd = os.open(repo, directory_flags, dir_fd=reports_fd)
            closing.callback(os.close, repo_fd)
            fd = os.open(name + ".md", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=repo_fd)
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_REPORT_BYTES:
                    raise ReportError("expected a bounded regular report")
                data = handle.read(MAX_REPORT_BYTES + 1)
        if len(data) > MAX_REPORT_BYTES:
            raise ReportError("report exceeds the size limit")
        text = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (OSError, UnicodeDecodeError) as error:
        raise ReportError("report unavailable") from error
    return split_report(text)


def split_report(text: str) -> tuple[dict, str]:
    meta: dict = {}
    body = text
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            for line in text[4:end].splitlines():
                if ":" in line:
                    key, value = line.split(":", 1)
                    meta[key.strip()] = value.strip()
            body = text[end + 5:]
    return meta, body


def section(body: str, heading: str) -> str:
    """Return the text under a `## heading`, up to the next `##`."""
    match = re.search(rf"^##\s+{re.escape(heading)}\s*$", body, re.M)
    if not match:
        return ""
    rest = body[match.end():]
    nxt = re.search(r"^##\s+", rest, re.M)
    return rest[:nxt.start()] if nxt else rest


def parse_findings(body: str) -> list:
    """Findings from an audit report, numbered from 1 in document order."""
    out = []
    matches = list(FINDING_RE.finditer(body))
    for index, match in enumerate(matches, 1):
        end = matches[index].start() if index < len(matches) else len(body)
        block = body[match.end():end]
        location = LOCATION_RE.search(block)
        out.append({
            "n": index,
            "severity": match.group(1),
            "title": match.group(2).strip(),
            "location": location.group(1).strip().strip("`") if location else "",
            "block": block.strip(),
        })
    return out


def _norm_path(location: str) -> str:
    """The file a location names: first token, no backticks, no line suffix."""
    tokens = re.split(r"[\s,;]+", location.replace("`", "").strip(), maxsplit=1)
    path = re.sub(r"(:\d.*|#L\d.*)$", "", tokens[0])
    while path.startswith("./"):
        path = path[2:]
    return path


def is_triage(meta: dict) -> bool:
    """An account-wide GitHub triage report: its findings name items, not files.
    The task name covers reports written before the runner recorded `collect:`."""
    return meta.get("collect") == "github" or meta.get("task") == "gh-triage"


def fingerprint(repo: str, location: str, title: str, triage: bool = False) -> str:
    """A finding's identity across reports (P1.7): the same defect raised by a
    later audit, with its line moved or its title re-punctuated, hashes the same.

    A triage finding is its owner/repo#N alone: the title is the model's to
    reword from one run to the next, and a dismissal must outlive that."""
    item = ITEM_RE.search(location) if triage else None
    if item:
        return hashlib.sha1(f"{repo}|item|{item.group(0).lower()}".encode("utf-8")).hexdigest()
    title_words = " ".join(re.findall(r"[a-z0-9]+", title.lower()))
    key = f"{repo}|{_norm_path(location)}|{title_words}"
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


def report_repo(meta: dict, path: str) -> str:
    """The repo a report belongs to: its front-matter, else its directory."""
    return meta.get("repo") or os.path.basename(os.path.dirname(os.path.abspath(path)))


def has_findings_section(body: str) -> bool:
    return re.search(r"^## Findings\s*$", body, re.M) is not None


def summarise(meta: dict, body: str) -> str:
    """One line for a list view. Never raises -- an odd report still gets a row."""
    if FAILED_MARKER in body or meta.get("status") not in (None, "ok"):
        detail = meta.get("status", "error")
        return f"run failed ({detail})"

    task = meta.get("task", "")
    # Any report written to the findings contract gets counted, not just the
    # security audit: architecture-review, market-comparison and
    # suggest-features share the `### [SEVERITY] title` shape and were showing
    # up as a truncated first line instead.
    if has_findings_section(body):
        findings = parse_findings(body)
        if not findings:
            return "no findings"
        counts = {}
        for finding in findings:
            counts[finding["severity"]] = counts.get(finding["severity"], 0) + 1
        return " ".join(f"{ABBREV[s]}×{counts[s]}" for s in SEVERITIES if s in counts)

    if task == "gen-tests":
        tests = TEST_RE.findall(section(body, "Tests added"))
        if not tests:
            return "no tests added"
        env = section(body, "Environment").lower()
        state = "green" if "green" in env else ("failing" if "fail" in env else "unverified")
        return f"+{len(tests)} tests, {state}"

    summary = section(body, "Summary").strip()
    first = next((ln.strip() for ln in summary.splitlines() if ln.strip()), "")
    return (first[:57] + "...") if len(first) > 60 else (first or "-")


def cmd_meta(args: list) -> int:
    meta, _ = read(args[0])
    print(json.dumps(meta))
    return 0


def cmd_summary(args: list) -> int:
    meta, body = read(args[0])
    print(summarise(meta, body))
    return 0


def cmd_findings(args: list) -> int:
    meta, body = read(args[0])
    if not has_findings_section(body):
        raise ReportError("findings: this report has no Findings section")
    repo = report_repo(meta, args[0])
    triage = is_triage(meta)
    print(json.dumps([{**f, "fingerprint": fingerprint(repo, f["location"], f["title"], triage)}
                      for f in parse_findings(body)]))
    return 0


FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
VERDICTS = ("approve", "changes", "reject")
VERDICT_LINE_RE = re.compile(r"^verdict:[ \t]*(.*?)[ \t]*$")
FINDINGS_LINE_RE = re.compile(r"^findings:[ \t]*$")
FINDING_ITEM_RE = re.compile(r"^\s*-\s+(\S.*?)\s*$")


HTML_RAW_RE = re.compile(r"^ {0,3}<(pre|script|style|textarea)(?:[ \t>]|$)", re.IGNORECASE)


def _comment_state(line: str, inside: bool) -> bool:
    """Whether an HTML comment is still open after line, given the state before it."""
    pos = 0
    while True:
        token = "-->" if inside else "<!--"
        found = line.find(token, pos)
        if found == -1:
            return inside
        inside = not inside
        pos = found + len(token)


def fenced_blocks(text: str) -> tuple:
    """Every fenced block in text, in order, plus the index of the last line.

    Returns (blocks, lines) where each block is (body lines, index of its
    closing fence line) and lines is text split into lines.

    CommonMark rules: a fence is three or more backticks or tildes, and it is
    closed only by the same character at least as long, so a quoted diff that
    itself contains a shorter fence does not end the block early. A line that
    opens a raw HTML block (<pre>, <script>, <style>, <textarea>) hides
    everything up to its closing tag, as a renderer would show it as quoted
    text; an unclosed one hides the rest of the message. An HTML comment
    (<!-- ... -->) outside a fence hides what it spans the same way.
    """
    # CommonMark breaks lines only on \n, \r and \r\n, not on U+2028 and friends.
    lines = re.split(r"\r\n|\r|\n", text)
    blocks: list = []
    fence = None
    body: list = []
    raw_close = None
    in_comment = False
    for index, line in enumerate(lines):
        if raw_close is not None:
            if raw_close in line.lower():
                raw_close = None
            continue
        if fence is None and in_comment:
            in_comment = _comment_state(line, True)
            continue
        if fence is None:
            raw = HTML_RAW_RE.match(line)
            if raw:
                closer = f"</{raw.group(1).lower()}>"
                if closer not in line.lower():
                    raw_close = closer
                continue
            match = FENCE_RE.match(line)
            # A backtick fence's info string may not contain a backtick.
            if match and not (match.group(1)[0] == "`" and "`" in match.group(2)):
                fence, body = match.group(1), []
            else:
                in_comment = _comment_state(line, False)
            continue
        close = FENCE_RE.match(line)
        if (close and close.group(1)[0] == fence[0] and len(close.group(1)) >= len(fence)
                and not close.group(2).strip()):
            blocks.append((body, index))
            fence = None
        else:
            body.append(line)
    if fence is not None:
        raise ReportError("verdict: unterminated code fence")
    return blocks, lines


def parse_verdict(text: str) -> dict:
    """The review verdict from a final message, or ReportError saying why not.

    The verdict block is a fenced block whose first non-blank line is
    `verdict: <word>`. It must be the LAST fenced block, so a verdict quoted
    inside a diff or an example earlier in the message is never taken, and
    nothing but blank lines may follow its closing fence. Two such blocks is an
    error, not a choice.
    """
    blocks, all_lines = fenced_blocks(text)
    candidates = [b for b in blocks
                  if next((ln for ln in b[0] if ln.strip()), "").startswith("verdict:")]
    if not candidates:
        raise ReportError("verdict: no verdict block")
    if len(candidates) > 1:
        raise ReportError("verdict: more than one verdict block")
    block, end = candidates[0]
    if blocks[-1][0] is not block:
        raise ReportError("verdict: the verdict block is not the last fenced block")
    if any(ln.strip() for ln in all_lines[end + 1:]):
        raise ReportError("verdict: text after the verdict block")
    lines = [ln for ln in block if ln.strip()]
    match = VERDICT_LINE_RE.match(lines[0])
    word = match.group(1) if match else ""
    if word not in VERDICTS:
        raise ReportError(f"verdict: unknown verdict {word[:40]!r}, want one of {'|'.join(VERDICTS)}")
    rest = lines[1:]
    if not rest or not FINDINGS_LINE_RE.match(rest[0]):
        raise ReportError("verdict: findings: is missing")
    findings = []
    for line in rest[1:]:
        item = FINDING_ITEM_RE.match(line)
        if not item:
            raise ReportError(f"verdict: malformed findings line {line.strip()[:40]!r}")
        findings.append(item.group(1))
    if word != "approve" and not findings:
        raise ReportError(f"verdict: {word} with no findings")
    return {"verdict": word, "findings": findings}


def cmd_verdict(args: list) -> int:
    meta, body = read(args[0])
    if meta.get("status") not in (None, "ok") or body.lstrip().startswith(FAILED_MARKER):
        raise ReportError("verdict: the run did not produce a report")
    print(json.dumps(parse_verdict(body)))
    return 0


COMMANDS = {"meta": cmd_meta, "summary": cmd_summary, "findings": cmd_findings,
            "verdict": cmd_verdict}


def fail(message: str) -> int:
    sys.stderr.write(f"meute/report: {message}\n")
    return 2


def main(argv: list) -> int:
    if len(argv) < 3 or argv[1] not in COMMANDS:
        sys.stderr.write(__doc__ or "")
        return 2
    try:
        return COMMANDS[argv[1]](argv[2:])
    except ReportError as error:
        return fail(str(error))


if __name__ == "__main__":
    sys.exit(main(sys.argv))
