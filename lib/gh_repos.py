#!/usr/bin/env python3
"""List the GitHub repositories one pinned account can see, for the web project selector.

    gh_repos.py list --account LOGIN [--budget SECONDS]

Prints one JSON object: {"login": ..., "repos": [{"name": "owner/repo", "private": bool}],
"partial": [<what could not be read>]}. Read-only, and it reuses gh_triage's
pinned, allow-listed gh environment, so the token never reaches an ambient
login, a pager or an error message. An account is required: this never falls
back to whichever login `gh` has active.
"""

from __future__ import annotations

import argparse
import json
import sys

import gh_triage as t

DEFAULT_BUDGET = 120


def listing(account: str, budget: float) -> dict:
    gh, cov = t.Gh(budget), t.Coverage()
    gh.pin(account)
    login, _owners, repos, _status = t.enumerate_repos(gh, cov, account)
    return {"login": login,
            "repos": [{"name": name, "private": repos[name]} for name in sorted(repos)],
            "partial": [t.one_line(item, 300) for item in (*cov.unread, *cov.limited)]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="gh_repos.py", allow_abbrev=False)
    sub = parser.add_subparsers(dest="verb", required=True)
    one = sub.add_parser("list", allow_abbrev=False)
    one.add_argument("--account", required=True)
    one.add_argument("--budget", type=float, default=DEFAULT_BUDGET)
    args = parser.parse_args(argv)
    try:
        result = listing(args.account, args.budget)
    except t.Fatal as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
