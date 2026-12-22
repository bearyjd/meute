#!/usr/bin/env python3
"""List the GitHub repositories one pinned account can see, for the web project selector
and the repo picker.

    gh_repos.py list --account LOGIN [--budget SECONDS] [--detail]
    gh_repos.py show --account LOGIN --repo OWNER/NAME [--budget SECONDS]

`list` prints one JSON object: {"login": ..., "repos": [{"name": "owner/repo", "private": bool}],
"partial": [<what could not be read>]}; --detail adds "description" and "pushed_at" to each
repo. `show` prints one such detailed row, for a repository the listing does not hold (a
fork, or somebody else's). Read-only, and it reuses gh_triage's pinned, allow-listed gh
environment, so the token never reaches an ambient login, a pager or an error message. An
account is required: this never falls back to whichever login `gh` has active.
"""

from __future__ import annotations

import argparse
import json
import sys

import gh_triage as t

DEFAULT_BUDGET = 120
DETAIL = "description,pushedAt"


def detailed(name: str, row: dict) -> dict:
    return {"name": name, "private": bool(row.get("isPrivate")),
            "description": t.one_line(str(row.get("description") or ""), 200),
            "pushed_at": t.one_line(str(row.get("pushedAt") or ""), 40)}


def listing(account: str, budget: float, detail: bool = False) -> dict:
    gh, cov = t.Gh(budget), t.Coverage()
    gh.pin(account)
    extra = (DETAIL, {}) if detail else ()
    login, _owners, repos, _status = t.enumerate_repos(gh, cov, account, *extra)
    return {"login": login,
            "repos": [detailed(name, extra[1][name]) if detail
                      else {"name": name, "private": repos[name]} for name in sorted(repos)],
            "partial": [t.one_line(item, 300) for item in (*cov.unread, *cov.limited)]}


def show(account: str, repo: str, budget: float) -> dict:
    if not t.REPO_RE.fullmatch(repo):
        raise t.Fatal("--repo is not owner/name")
    gh = t.Gh(budget)
    gh.pin(account)
    try:
        row = gh.scrub(gh.parse_object(
            gh.run("repo", "view", repo, "--json", f"nameWithOwner,isPrivate,{DETAIL}")))
    except t.GhError as exc:
        raise t.Fatal(f"{account} cannot read {repo} on GitHub ({exc})") from exc
    name = str(row.get("nameWithOwner", ""))
    if not t.REPO_RE.fullmatch(name):
        raise t.Fatal("gh returned an unusable repository name")
    return detailed(name, row)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="gh_repos.py", allow_abbrev=False)
    sub = parser.add_subparsers(dest="verb", required=True)
    many = sub.add_parser("list", allow_abbrev=False)
    many.add_argument("--detail", action="store_true")
    one = sub.add_parser("show", allow_abbrev=False)
    one.add_argument("--repo", required=True)
    for verb in (many, one):
        verb.add_argument("--account", required=True)
        verb.add_argument("--budget", type=float, default=DEFAULT_BUDGET)
    args = parser.parse_args(argv)
    try:
        result = (listing(args.account, args.budget, args.detail) if args.verb == "list"
                  else show(args.account, args.repo, args.budget))
    except t.Fatal as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
