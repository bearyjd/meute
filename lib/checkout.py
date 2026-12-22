#!/usr/bin/env python3
"""Clone or refresh the checkout meute keeps of a GitHub repository.

    checkout.py --root MEUTE_ROOT --account LOGIN --repo OWNER/NAME --path DIR

For a `repos:` entry with `clone:`. bin/run.sh calls it, under the run lock,
before it cuts the run's worktree. DIR is always <root>/state/checkouts/OWNER/NAME,
so this can never fetch into, or replace, a checkout of the owner's.

The clone has no working tree of its own (every run gets a worktree), no tags and
no submodules, and takes nothing from the user's git configuration: no hooks,
helpers, URL rewrites or filters. Only https://github.com is contacted. The token
is the pinned account's, as in gh_triage; it reaches git through the environment,
so it is in no argument list, no file and no remote URL.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import gh_triage as t

BUDGET = 60
CLONE_TIMEOUT, FETCH_TIMEOUT = 900, 300
HELPER = ('!f() { test "$1" = get || exit 0; echo username=x-access-token; '
          'echo "password=$MEUTE_CLONE_TOKEN"; }; f')
FIXED = ("-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
         "-c", f"credential.helper={HELPER}", "-c", "submodule.recurse=false",
         "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
         "-c", "gc.auto=0", "-c", "maintenance.auto=false")


class CheckoutError(Exception):
    """The message is safe to print."""


def git_env(token: str) -> dict:
    return {**t.kept(t.PINNED_KEEPS), "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1",
            "GIT_TRACE2": "0", "GIT_TRACE2_EVENT": "0", "GIT_TRACE2_PERF": "0",
            "MEUTE_CLONE_TOKEN": token}


def git(env: dict, timeout: float, what: str, *args: str) -> str:
    token = env["MEUTE_CLONE_TOKEN"]
    try:
        done = subprocess.run(["git", *FIXED, *args], env=env, capture_output=True, text=True,
                              errors="replace", stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise CheckoutError(f"{what} took longer than {timeout:.0f} s") from None
    except OSError as exc:
        raise CheckoutError(f"could not run git: {exc.strerror}") from None
    if done.returncode != 0:
        lines = (done.stderr.replace(token, "[REDACTED]") if token else done.stderr).strip().splitlines()
        raise CheckoutError(f"{what} failed: {t.one_line(lines[-1] if lines else 'no message', 200)}")
    return done.stdout


def home(root: str, repo: str) -> Path:
    """Where this repository's checkout belongs, whatever the caller was told."""
    if not t.REPO_RE.fullmatch(repo):
        raise CheckoutError("the repository is not owner/name")
    return Path(os.path.abspath(root)) / "state" / "checkouts" / repo


def refuse_links(root: str, target: Path) -> None:
    state = Path(os.path.abspath(root)) / "state"
    for part in (state / "checkouts", target.parent, target):
        if part.is_symlink():
            raise CheckoutError(f"{part} is a symbolic link; refusing to use it")


def ensure(root: str, repo: str, path: str, token: str, url: str | None = None) -> str:
    """"cloned" or "refreshed"; CheckoutError otherwise. `url` is a test seam."""
    target = home(root, repo)
    if os.path.abspath(path) != str(target):
        raise CheckoutError(f"the manifest path for {repo} is not {target}; add the repo again")
    refuse_links(root, target)
    url = url or f"https://github.com/{repo}.git"
    env = git_env(token)
    if target.exists():
        stored = git(env, 30, "reading the checkout", "-C", str(target), "config", "--local",
                     "--get-all", "remote.origin.url").split("\n")[0]
        if stored.lower() != url.lower():
            raise CheckoutError(f"{target} is a checkout of something else; look at it by hand")
        git(env, FETCH_TIMEOUT, f"fetching {repo}", "-C", str(target), "fetch", "-q", "--prune",
            "--no-tags", "--no-recurse-submodules", "origin", "+refs/heads/*:refs/remotes/origin/*")
        git(env, 60, "reading the default branch", "-C", str(target),
            "remote", "set-head", "origin", "--auto")
        return "refreshed"
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Cloned beside its place, then renamed: a clone cut short is never mistaken for a checkout.
    scratch = tempfile.mkdtemp(prefix=".clone-", dir=target.parent)
    try:
        work = os.path.join(scratch, "repo")
        git(env, CLONE_TIMEOUT, f"cloning {repo}", "clone", "-q", "--no-checkout", "--no-tags",
            "--no-recurse-submodules", "--template=", "--", url, work)
        os.rename(work, target)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return "cloned"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="checkout.py", allow_abbrev=False)
    for flag in ("--root", "--account", "--repo", "--path"):
        parser.add_argument(flag, required=True)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        gh = t.Gh(BUDGET)
        gh.pin(args.account)
        done = ensure(args.root, args.repo, args.path, gh.token)
    except (CheckoutError, t.Fatal) as exc:
        sys.stderr.write(f"meute: checkout: {exc}\n")
        return 1
    except OSError as exc:
        sys.stderr.write(f"meute: checkout: {exc.strerror}\n")
        return 1
    sys.stderr.write(f"meute: {done} {args.repo}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
