"""`set-scope`: the one machine writer of which repos are in scope.

    set-scope MANIFEST PAYLOAD ACTOR REASON

PAYLOAD is one JSON object; every part but `expect` is optional:

    {"expect": "<revision from show-scope>",
     "enable": ["name"], "disable": ["name"],
     "add": [{"path": "/abs/checkout" | "github": "owner/name", "account": "login",
              "name": "...", "spec": "one line", "tasks": [...], "enabled": true}],
     "any_path": true}                       (the CLI only: a path show-scope did not list)

Like lib/budget.py it edits lines of the text and never re-dumps the document, so a
hand-commented repos.local.yaml keeps its comments. YAML's own parser says where each
entry sits; after the edit the text is parsed again and must equal exactly the intended
document, or nothing is written. The old file is kept as .bak and every change is
appended to state/scope-changes.log. A repo is never deleted: `disable` writes
`enabled: false`, which keeps its tasks, spec and reports for the day it comes back.

A repo added here gets read-only report tasks that stay in its checkout, nothing else.
Tasks that write code or reach the web are for the owner to add by hand.
"""

from __future__ import annotations

import copy
import datetime
import fcntl
import json
import os
import re
import stat

import yaml

from budget import ACTOR
from fleet_scope import candidates, local_tasks, revision
from manifest import (
    LOGIN,
    SAFE_NAME,
    UPSTREAM,
    ManifestError,
    checked_tasks,
    checked_tiers,
    expand,
    parse_manifest,
    repo_root,
)
from manifest_write import refuse_tracked_manifest, replace_atomically, validate_merged

LOG_NAME = "scope-changes.log"
KEYS = {"expect", "enable", "disable", "add", "any_path"}
ADD_KEYS = {"path", "github", "account", "name", "spec", "tasks", "enabled"}
MAX_CHANGES = 500
MAX_SPEC = 200
STALE = "set-scope: the repo list changed meanwhile; read it again"
BY_HAND = "set-scope: this manifest cannot be edited safely; edit it by hand"


def one_line(text: str, limit: int) -> str:
    return " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())[:limit]


# ------------------------------------------------------------- the edits ---

def child(node, key: str):
    """(key node, value node) of a mapping's key, or (None, None)."""
    if isinstance(node, yaml.MappingNode):
        for name, value in node.value:
            if isinstance(name, yaml.ScalarNode) and name.value == key:
                return name, value
    return None, None


def last_line(node) -> int:
    """The line after a node's last own line. A block collection's end mark is the
    next token, past any comments, so its last scalar decides instead."""
    if isinstance(node, yaml.CollectionNode) and not node.flow_style and node.value:
        tail = node.value[-1]
        return last_line(tail[1] if isinstance(tail, tuple) else tail)
    mark = node.end_mark
    return mark.line + (1 if mark.column else 0)


def set_enabled(text: str, name: str, value: bool) -> str:
    """The text with `enabled: <value>` on that entry; other lines stay as they are."""
    lines = text.splitlines(keepends=True)
    tree = yaml.compose(text, Loader=yaml.SafeLoader)
    for section in ("repos", "community"):
        for entry in getattr(child(tree, section)[1], "value", None) or []:
            key, found = child(entry, "name")
            if key is None or found.value != name:
                continue
            word = "true" if value else "false"
            _key, old = child(entry, "enabled")
            if old is not None:
                line, first, last = old.start_mark.line, old.start_mark.column, old.end_mark.column
                lines[line] = lines[line][:first] + word + lines[line][last:]
            elif entry.flow_style or not isinstance(found, yaml.ScalarNode):
                raise ManifestError(BY_HAND)
            else:
                at = last_line(found)
                if not lines[at - 1].endswith("\n"):
                    lines[at - 1] += "\n"
                lines.insert(at, f"{' ' * key.start_mark.column}enabled: {word}\n")
            return "".join(lines)
    raise ManifestError(f"set-scope: unknown repo {name!r}")


def append_repos(text: str, entries: list) -> str:
    """The text with these entries at the end of `repos:`."""
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    key, node = child(yaml.compose(text, Loader=yaml.SafeLoader), "repos")
    indent = 0
    if key is None:
        lines.append("\nrepos:\n")
        at = len(lines)
    elif isinstance(node, yaml.SequenceNode) and node.value and not node.flow_style:
        indent, at = node.start_mark.column, last_line(node)
    elif not node.value or node.tag == "tag:yaml.org,2002:null":   # `repos: []`, `repos:`, `repos: null`
        line = node.start_mark.line
        rest = lines[line][node.end_mark.column:] if node.end_mark.line == line else "\n"
        if line != key.start_mark.line or rest.split("#", 1)[0].strip():
            raise ManifestError(BY_HAND)
        lines[line] = "repos:" + (" " + rest.strip() if rest.strip() else "") + "\n"
        at = line + 1
    else:
        raise ManifestError(BY_HAND)
    block = yaml.safe_dump(entries, sort_keys=False, default_flow_style=False, width=10**6,
                           allow_unicode=True)
    lines[at:at] = [" " * indent + line for line in block.splitlines(keepends=True)]
    return "".join(lines)


# ----------------------------------------------------------- the request ---

def names(payload: dict, key: str) -> list:
    value = payload.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ManifestError(f"set-scope: {key} must be a list of repo names")
    return list(dict.fromkeys(value))


def free_name(wanted: str, fallback: str, taken: set) -> str:
    """A manifest name for a repo called `wanted`, not one already in use."""
    for text in (wanted, fallback):
        name = re.sub(r"[^A-Za-z0-9._-]+", "-", text).lstrip("._-")[:80]
        if name and SAFE_NAME.match(name) and name not in taken:
            return name
    raise ManifestError(f"set-scope: a repo named {wanted!r} is already configured; give this one a name")


def new_entry(item: dict, data: dict, root: str, taken: set, reviewable: list, listed) -> dict:
    if not isinstance(item, dict) or not set(item) <= ADD_KEYS or ("path" in item) == ("github" in item):
        raise ManifestError("set-scope: each added repo needs a path or a github name")
    if not all(isinstance(item.get(key, ""), str) for key in ("path", "github", "account", "name", "spec")) \
            or not isinstance(item.get("enabled", True), bool):
        raise ManifestError("set-scope: an added repo has a field of the wrong type")
    spec = one_line(item.get("spec", ""), MAX_SPEC)
    if not spec:
        raise ManifestError("set-scope: an added repo needs a spec: one line on what it is")
    tasks = item.get("tasks", reviewable)
    if not isinstance(tasks, list) or not tasks or not all(task in reviewable for task in tasks):
        raise ManifestError("set-scope: tasks must be read-only local reports: " + ", ".join(reviewable))
    configured = [project for section in ("repos", "community") for project in data.get(section) or []]
    if "github" in item:
        repo, account = item["github"], item.get("account", "")
        if not UPSTREAM.fullmatch(repo) or not LOGIN.fullmatch(account):
            raise ManifestError("set-scope: a GitHub repo needs owner/name and the account to read it with")
        if any(str(project.get("repo") or "").lower() == repo.lower() for project in configured):
            raise ManifestError(f"set-scope: {repo} is already configured")
        place = {"repo": repo, "path": os.path.join(os.path.abspath(root), "state", "checkouts", repo),
                 "clone": {"account": account}, "default_branch": "origin/HEAD"}
        base, fallback = repo.split("/")[1], repo.replace("/", "-")
    else:
        path = os.path.abspath(expand(item["path"]))
        if listed is not None and path not in listed():
            raise ManifestError("set-scope: that path is not a checkout this picker listed")
        if not os.path.exists(os.path.join(path, ".git")):
            raise ManifestError("set-scope: that path is not a git checkout")
        if any(os.path.realpath(expand(str(project["path"]))) == os.path.realpath(path)
               for project in configured):
            raise ManifestError("set-scope: that checkout is already configured")
        place = {"path": path}
        base, fallback = os.path.basename(path), "-".join(path.split(os.sep)[-2:])
    if item.get("name"):
        name = item["name"]
        if not SAFE_NAME.fullmatch(name) or name in taken:
            raise ManifestError(f"set-scope: the name {name!r} is taken or not usable")
    else:
        name = free_name(base, fallback, taken)
    taken.add(name)
    entry = {"name": name, "spec": spec, **place, "tasks": list(tasks)}
    if "path" in item:
        branch = default_branch(entry["path"])
        if branch:
            entry["default_branch"] = branch
    if not item.get("enabled", True):
        entry["enabled"] = False
    return entry


def default_branch(path: str) -> str:
    """As lib/discover.sh's repo_default_branch: origin's default, else main or master."""
    import subprocess
    from gh_origin import _git_argv

    def ask(*args: str) -> str:
        try:
            done = subprocess.run(_git_argv(path, *args), capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return ""
        return done.stdout.strip() if done.returncode == 0 else ""
    found = ask("symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if found:
        return found.removeprefix("origin/")
    return next((name for name in ("main", "master")
                 if ask("rev-parse", "--verify", "-q", f"refs/heads/{name}")), "")


def open_log(root: str) -> int:
    """Opened before anything changes, so a broken log stops the change."""
    fd = os.open(os.path.join(root, "state", LOG_NAME),
                 os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ManifestError(f"set-scope: {LOG_NAME} is not a regular file")
    return fd


def change(manifest: str, payload: dict, actor: str, reason: str) -> dict:
    refuse_tracked_manifest("set-scope", manifest)
    if not ACTOR.fullmatch(actor):
        raise ManifestError("set-scope: the actor name must be 1-64 of letters, digits and _.:@-")
    if not isinstance(payload, dict) or not set(payload) <= KEYS or not isinstance(payload.get("expect"), str):
        raise ManifestError("set-scope: the payload needs expect, and enable, disable or add")
    enable, disable, add = names(payload, "enable"), names(payload, "disable"), payload.get("add", [])
    if not isinstance(add, list) or len(enable) + len(disable) + len(add) > MAX_CHANGES:
        raise ManifestError(f"set-scope: at most {MAX_CHANGES} changes at a time")
    if set(enable) & set(disable):
        raise ManifestError("set-scope: a repo is both switched on and off")
    root = repo_root(manifest)
    target = os.path.realpath(manifest)
    os.makedirs(os.path.join(root, "state"), mode=0o700, exist_ok=True)
    # The lock `budget set` holds: both rewrite this file from what they read.
    with open(os.path.join(root, "state", ".budget.lock"), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with open(target, "rb") as handle:
            raw = handle.read()
        if payload["expect"] != revision(raw):
            raise ManifestError(STALE)
        text = raw.decode("utf-8")
        if "\r" in text:
            raise ManifestError("set-scope: this manifest has CRLF line ends; edit it by hand")
        data = parse_manifest(text, target)
        validate_merged(data, root)
        wanted = copy.deepcopy(data)
        entries = {project["name"]: project for section in ("repos", "community")
                   for project in wanted.get(section) or []}
        done = {"enabled": [], "disabled": [], "added": []}
        for name, value in [(name, True) for name in enable] + [(name, False) for name in disable]:
            if name not in entries:
                raise ManifestError(f"set-scope: unknown repo {name!r}")
            if (entries[name].get("enabled") is not False) == value:
                continue
            text = set_enabled(text, name, value)
            entries[name]["enabled"] = value
            done["enabled" if value else "disabled"].append(name)
        if add:
            tiers = checked_tiers(data)
            reviewable = local_tasks(checked_tasks(data, tiers, root), tiers)
            taken = {str(project.get("name")) for section in ("triage", "repos", "community")
                     for project in data.get(section) or []}
            paths = [expand(str(project["path"])) for project in entries.values()]
            seen = None if payload.get("any_path") is True else \
                (lambda: {os.path.abspath(path) for path in candidates(root, paths)})
            fresh = []
            for item in add:
                fresh.append(new_entry(item, wanted, root, taken, reviewable, seen))
                wanted["repos"] = [*(wanted.get("repos") or []), fresh[-1]]
            text = append_repos(text, fresh)
            done["added"] = [entry["name"] for entry in fresh]
        result = {"ok": True, "changed": any(done.values()), **done}
        if not result["changed"]:
            return {**result, "revision": revision(raw)}
        try:
            after = parse_manifest(text, target)
        except yaml.YAMLError:
            raise ManifestError(BY_HAND) from None
        if after != wanted:
            raise ManifestError(BY_HAND)
        validate_merged(after, root)
        log = open_log(root)
        try:
            replace_atomically(f"{target}.bak", lambda handle: handle.write(raw.decode("utf-8")),
                               mode_from=target)
            replace_atomically(target, lambda handle: handle.write(text))
            what = " ".join(f"{verb}={','.join(done[verb])}" for verb in done if done[verb])
            row = (datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                   actor, what, one_line(reason, 200))
            os.write(log, ("\t".join(row) + "\n").encode("utf-8"))
        finally:
            os.close(log)
        return {**result, "revision": revision(text.encode("utf-8"))}


def cmd_set_scope(args: list) -> int:
    manifest, payload, actor, reason = args[:4]
    try:
        request = json.loads(payload)
    except ValueError:
        raise ManifestError("set-scope: the payload is not valid JSON") from None
    try:
        print(json.dumps(change(manifest, request, actor, reason)))
    except (yaml.YAMLError, UnicodeDecodeError):
        raise ManifestError("set-scope: the manifest cannot be read") from None
    return 0
