"""Which GitHub repository a local checkout really fetches from.

Shared by the web Run tab (tui/runctl.py) and the repo picker (lib/fleet_scope.py).
"""

from __future__ import annotations

import os
import re

REPO_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*/[A-Za-z0-9._-]+")
# github.com's HTTPS, SSH and scp remote forms; anything else is not a GitHub repo.
# HTTPS user-info may not hold / ? # or space, so a query or fragment is never
# read as the host and path.
_REPO = r"([A-Za-z0-9][A-Za-z0-9_-]*/[A-Za-z0-9._-]+?)(?:\.git)?/?$"
REMOTE_RE = re.compile(r"^(?:https://(?:[A-Za-z0-9._~%!$&'()*+,;=:-]+@)?github\.com(?::443)?/"
                       r"|ssh://git@github\.com/|git@github\.com:)" + _REPO)


def github_name(remote: str) -> str | None:
    """owner/repo from a github.com remote URL, lower-cased for matching, else None."""
    m = REMOTE_RE.match(remote.rstrip("\n"))  # only the line end goes: git rejects a leading space
    return m.group(1).lower() if m else None


GIT_KEEPS = ("PATH", "HOME", "XDG_CONFIG_HOME")  # user-level insteadOf rules still apply


def _git_argv(path: str, *args: str) -> list[str]:
    """git in a checkout with only GIT_KEEPS from the server's environment, so
    its GIT_TRACE*, GIT_CONFIG_* and the like cannot change or log what it reads;
    stderr is dropped because git can echo malformed config values there."""
    keep = [f"{k}={os.environ[k]}" for k in GIT_KEEPS if k in os.environ]
    # Trace2 is switched off by environment: the variables beat any trace2.*Target in config.
    off = ["GIT_TRACE2=0", "GIT_TRACE2_EVENT=0", "GIT_TRACE2_PERF=0"]
    return ["env", "-i", *keep, *off, "sh", "-c", 'exec "$@" 2>/dev/null', "sh", "git", "-C", path, *args]


# What the origin probe asks git for: every remote.origin.* setting, and the
# keys that change how a fetch connects (ssh command, git proxy, any http.* or
# ssh.* or protocol.* setting: proxies, curl resolve overrides, TLS checks).
ORIGIN_QUERY = r"^(remote\.origin\.|core\.(sshcommand|gitproxy)$|https?\.|ssh\.|protocol\.)"
# Settings of remote.origin that cannot change where or how a fetch goes.
ORIGIN_KEYS = frozenset({"url", "fetch", "pushurl", "push", "tagopt", "prune", "prunetags"})
# Scopes whose settings belong to this checkout; global and system ones are the
# user's own and apply to every repository.
CHECKOUT_SCOPES = frozenset({"local", "worktree", "command"})


def git_origin_argv(path: str) -> list[str]:
    """The settings above, as `scope<TAB>key value` lines (included files too).
    Unlike `remote get-url` this does not apply url.<base>.insteadOf."""
    return _git_argv(path, "config", "--includes", "--show-scope", "--get-regexp", ORIGIN_QUERY)


def git_fetch_url_argv(path: str) -> list[str]:
    """Every URL a fetch would really use, after insteadOf rewrites."""
    return _git_argv(path, "remote", "get-url", "--all", "origin")


def checkout_repo(stored: str, effective: str) -> str | None:
    """owner/repo only when the checkout has exactly one origin URL, it is on
    github.com, this checkout's own config sets nothing else that could change
    the transport (a vcs helper, a proxy, an ssh command), and fetching really
    goes to that same repository."""
    urls = []
    for line in stored.splitlines():
        scope, _, rest = line.partition("\t")
        key, _, value = rest.partition(" ")
        key = key.lower()
        if key.startswith("remote.origin."):
            if key.removeprefix("remote.origin.") not in ORIGIN_KEYS:
                return None
            if key == "remote.origin.url":
                urls.append(value)
        elif scope in CHECKOUT_SCOPES:
            return None
    two = effective.splitlines()
    if len(urls) != 1 or len(two) != 1:
        return None
    name = github_name(urls[0])
    return name if name is not None and github_name(two[0]) == name else None
