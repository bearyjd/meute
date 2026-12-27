"""meute results: where every tier-3 ticket stands, read-only.

One object per ticket the stage machine has taken on (state/stages, which has
a row from the first committed build on): its stage, the review verdict, the
commit that was reviewed, the branch, the draft PR and the last checks
snapshot. `bin/meute results --json` prints it and the managed API serves it
at GET /api/v1/managed/results; both call collect() here, so they agree.

Read-only and free: no model, no gh, no git, no network. It reads three files
the runner already writes and never writes one:

  state/stages  the ticket's row (stage, branch, reviewed head)
  state/prs     the draft PR publish opened: url, checks snapshot, head
  state/log     the latest review / publish line of the ticket, for the
                verdict (detail=verdict=approve|changes|reject)

What it reports is what those files said when it read them. The checks value
is the snapshot publish took when it opened the PR (refresh it with
`meute prs --refresh`); it is not a live read of CI.

Everything is untrusted on the way out: branch names and ticket ids can come
from a repo or a model, so each text is stripped of control characters,
passed through lib/redact.py and cut; the PR url must be a github.com pull
request url or it is null; a checks value outside the four known ones is
`none` (never green). Output is bounded: at most LIMIT_MAX tickets, and the
inputs are read through a size cap (the log from its tail).

Fails closed on the inputs: a missing file is an empty source, an unreadable
or symlinked one is an empty source too, a malformed row is skipped.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import redact as _redact  # noqa: E402

SCHEMA = 1
LIMIT_DEFAULT = 50
LIMIT_MAX = 200
TEXT_MAX = 200
STAGES_MAX_BYTES = 1 << 20
PRS_MAX_BYTES = 1 << 20
LOG_TAIL_BYTES = 2 << 20
ROW_STAGES = ("review", "resolve", "review-2", "resolve-2", "review-3", "publish", "done")
# A second resolve round (repos: `resolve_rounds: 2`) is shown under the first
# round's stage names, with `round: 2`: clients validate the stage against a
# fixed list, and one they do not know would cost them the whole document.
SECOND_ROUND = {"resolve-2": "resolve", "review-3": "review-2"}
VERDICTS = ("approve", "changes", "reject")
CHECKS = ("none", "pending", "pass", "fail")
HEAD_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
PR_RE = re.compile(r"^https://github\.com/[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*/pull/[1-9][0-9]{0,9}$")
VERDICT_DETAIL_RE = re.compile(r"^verdict=(approve|changes|reject)(?:[ ;]|$)")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def clean(value, limit: int = TEXT_MAX):
    """Untrusted text made safe to show: no control characters, redacted, cut."""
    if not isinstance(value, str):
        return None
    text = CONTROL_RE.sub(" ", value).strip()
    text = _redact.redact(text.encode("utf-8", "replace")).decode("utf-8", "replace")
    return text[:limit] or None


def read_capped(path: str, cap: int, tail: bool = False):
    """The file's text (its last `cap` bytes with tail), or None if it is not a
    plain readable file of ours. Never follows a symlink."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        if tail and info.st_size > cap:
            os.lseek(fd, info.st_size - cap, os.SEEK_SET)
        data = os.read(fd, cap + 1)
        if not tail and len(data) > cap:
            return None  # a source this large is not one of ours
    except OSError:
        return None
    finally:
        os.close(fd)
    text = data.decode("utf-8", "replace")
    if tail and info.st_size > cap:
        text = text.partition("\n")[2]  # drop the line the cut went through
    return text


def read_stages(root: str) -> dict:
    """key `<repo>/<ticket>` -> {stage, branch, head}. Rows of five or six columns."""
    text = read_capped(os.path.join(root, "state", "stages"), STAGES_MAX_BYTES)
    rows = {}
    for line in (text or "").split("\n"):
        cols = line.split("\t")
        if len(cols) not in (6, 7) or cols[1] not in ROW_STAGES:
            continue
        key, stage, branch = cols[0], cols[1], cols[2]
        second = stage in SECOND_ROUND
        stage = SECOND_ROUND.get(stage, stage)
        repo, _, ticket = key.partition("/")
        if not repo or not ticket:
            continue
        head = cols[6] if len(cols) == 7 else ""
        rows[key] = {"repo": repo, "ticket": ticket, "stage": stage, "branch": branch,
                     "head": head if HEAD_RE.match(head) else None,
                     **({"round": 2} if second else {})}
    return rows


def read_prs(root: str) -> dict:
    """branch -> [(url, checks, head)], from state/prs rows `slug:branch url snap sha`."""
    text = read_capped(os.path.join(root, "state", "prs"), PRS_MAX_BYTES)
    prs = {}
    for line in (text or "").split("\n"):
        cols = line.split("\t")
        if len(cols) != 4 or ":" not in cols[0]:
            continue
        branch = cols[0].partition(":")[2]
        url, snap, head = cols[1], cols[2], cols[3]
        if not PR_RE.match(url):
            continue
        prs.setdefault(branch, []).append((url, snap if snap in CHECKS else "none",
                                           head if HEAD_RE.match(head) else None))
    return prs


def read_log(root: str) -> dict:
    """(repo, branch) -> {"verdict", "blocked", "updated"} from the newest lines."""
    text = read_capped(os.path.join(root, "state", "log"), LOG_TAIL_BYTES, tail=True)
    seen = {}
    for line in (text or "").split("\n"):
        fields = line.split("\t")
        if len(fields) < 3:
            continue
        kv = {}
        for field in fields[1:]:
            name, eq, value = field.partition("=")
            if eq:
                kv[name] = value
        if kv.get("stage") not in ("review", "resolve", "publish"):
            continue
        key = (kv.get("repo"), kv.get("branch"))
        entry = seen.setdefault(key, {"verdict": None, "blocked": False, "updated": None})
        detail = kv.get("detail", "")
        entry["updated"] = fields[0]
        entry["blocked"] = detail.startswith("blocked:")
        if kv["stage"] == "review":
            m = VERDICT_DETAIL_RE.match(detail)
            entry["verdict"] = m.group(1) if m else None
    return seen


def phase_of(stage: str, pr_url, verdict, blocked: bool):
    """(phase, outcome). Outcome is null until the ticket is done."""
    if stage != "done":
        return "in-flight", None
    if pr_url:
        return "published", "published"
    if blocked or verdict != "approve":
        return "done", "blocked"
    return "done", "approved"


def collect(root: str, limit: int = LIMIT_DEFAULT) -> dict:
    limit = max(1, min(int(limit), LIMIT_MAX))
    stages, prs, log = read_stages(root), read_prs(root), read_log(root)
    results = []
    for key, row in stages.items():
        said = log.get((row["repo"], row["branch"]), {})
        pr_url, checks = None, "none"
        # The PR must be this ticket's at its reviewed head; more than one
        # candidate, or none at that head, is no PR rather than a guess.
        found = [p for p in prs.get(row["branch"], []) if row["head"] and p[2] == row["head"]]
        if len(found) == 1:
            pr_url, checks = found[0][0], found[0][1]
        # A row at review or review-2 is waiting for the review of its head;
        # the log's newest review line is of an earlier head (before a resolve,
        # or a rebuild on the same branch name), so it is not this head's verdict.
        verdict = None if row["stage"] in ("review", "review-2") else said.get("verdict")
        phase, outcome = phase_of(row["stage"], pr_url, verdict, bool(said.get("blocked")))
        results.append({
            "key": clean(key),
            "repo": clean(row["repo"]),
            "ticket": clean(row["ticket"]),
            "phase": phase,
            "stage": row["stage"],
            **({"round": row["round"]} if "round" in row else {}),
            "outcome": outcome,
            "verdict": verdict,
            "reviewed_head": row["head"],
            "branch": clean(row["branch"]),
            "pr_url": pr_url,
            "checks": checks,
            "updated": clean(said.get("updated"), 40),
        })
    results.sort(key=lambda r: (r["updated"] or "", r["key"] or ""), reverse=True)
    return {"schema": SCHEMA, "results": results[:limit], "truncated": len(results) > limit}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="meute results", description=__doc__.split("\n")[0])
    parser.add_argument("--json", action="store_true", help="the stable JSON document")
    parser.add_argument("--limit", type=int, default=LIMIT_DEFAULT, help=f"1 to {LIMIT_MAX}")
    parser.add_argument("--root", default=os.environ.get("MEUTE_ROOT") or os.path.dirname(HERE))
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= LIMIT_MAX:
        parser.error(f"--limit must be 1 to {LIMIT_MAX}")
    doc = collect(args.root, args.limit)
    if args.json:
        print(json.dumps(doc, sort_keys=True))
        return 0
    if not doc["results"]:
        print("no tier-3 tickets in flight or finished")
    for r in doc["results"]:
        status = r["outcome"] or r["stage"]
        head = (r["reviewed_head"] or "-")[:12]
        print(f"  {r['key'] or '-':<40} {status:<9} verdict={r['verdict'] or '-':<8} "
              f"head={head:<12} {r['branch'] or '-'}" + (f"  round={r['round']}" if "round" in r else ""))
        if r["pr_url"]:
            print(f"    checks={r['checks']} (snapshot)  {r['pr_url']}")
    if any(r["pr_url"] for r in doc["results"]):
        print("  Run meute prs --refresh to query GitHub for open PRs at the recorded head.")
    if doc["truncated"]:
        print(f"  (more than {args.limit}; showing the newest)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
