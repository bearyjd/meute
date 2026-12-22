"""The repo picker behind the web page and the managed API.

    view()    lib/fleet_scope.py's listing, plus the pinned account's GitHub repositories
    apply()   lib/scope_write.py's compare-and-set edit of the manifest
    review()  one run, now: an immutable run selection, started as a managed run

Nothing is decided here. A client names repos by the ids view() gave out; paths and the
GitHub account are looked up on this side, so a client cannot point meute at a directory
or a login of its choosing. The GitHub listing takes seconds, so it is fetched in the
background and `github.loading` is true until it is there.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time

import managed_web
from gh_origin import REPO_NAME_RE

GH_TTL = 300        # seconds a GitHub listing is reused
GH_RETRY = 30       # seconds before a failed one is asked again
GH_TIMEOUT = 150
SHOW_TIMEOUT = 20   # one repository, looked up while the client waits
MAX_GITHUB = 1000
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
REVISION = re.compile(r"[0-9a-f]{16}")
ITEM_KEYS = {"id", "github", "spec", "enabled"}

SELECT_ERRORS = {
    "writes-disabled": (403, "writes-disabled", "Starting runs is disabled on this meute "
                        "(state/fleet-writes.enabled); see docs/managed-api.md"),
    "not-enrolled": (404, "repo-not-found", "That repo is not configured; reload the list"),
    "task-not-allowed": (400, "task-refused", "That task cannot be started from here: only "
                         "read-only reports that stay in the checkout can"),
    "key-conflict": (409, "key-conflict", "Request key was used for different input"),
}


class Refused(managed_web.CommandError):
    pass


def running_key(root: str):
    """`repo/task` of the forced run in progress, "" for a timer's, None for none."""
    try:
        with open(os.path.join(root, "state", "lock-info"), encoding="utf-8") as handle:
            fields = dict(part.split("=", 1) for part in handle.read(4096).split() if "=" in part)
        os.kill(int(fields["pid"]), 0)
    except (OSError, ValueError, KeyError):
        return None
    return "" if fields.get("key", "-") == "-" else fields["key"]


class RepoController:
    def __init__(self, root, controller, gh_account=None, clock=time.monotonic):
        self.root = str(root)
        self.controller = controller
        self.gh_account = gh_account
        self.clock = clock
        self._lock = threading.Lock()
        self._github = {}   # account -> {"at", "repos", "partial", "error", "loading"}

    # ------------------------------------------------------- commands ---
    def _python(self, script, *args, timeout=25):
        # The interpreter managed_web.Controller uses for the same commands.
        try:
            done = subprocess.run(["/usr/bin/python3", "-B", os.path.join(self.root, "lib", script), *args],
                                  cwd=self.root, capture_output=True, text=True, timeout=timeout,
                                  stdin=subprocess.DEVNULL, env={**os.environ, "MEUTE_ROOT": self.root})
        except (OSError, subprocess.TimeoutExpired):
            raise Refused(503, "unavailable", "The repo list is unavailable; try again") from None
        return done

    def _scope(self) -> dict:
        done = self._python("manifest.py", "show-scope", self.controller.manifest())
        try:
            if done.returncode == 0:
                return json.loads(done.stdout)
        except ValueError:
            pass
        raise Refused(503, "scope-unreadable",
                      "meute could not read its manifest; run `meute repos` on the host")

    # --------------------------------------------------------- github ---
    def _fetch(self, account: str) -> None:
        error, repos, partial = None, None, 0
        try:
            done = self._python("gh_repos.py", "list", "--detail", "--account", account,
                                timeout=GH_TIMEOUT)
            if done.returncode == 0:
                data = json.loads(done.stdout)
                repos, partial = data["repos"][:MAX_GITHUB], len(data["partial"])
        except (managed_web.CommandError, ValueError, KeyError, TypeError):
            repos = None
        if repos is None:
            error = f"could not list GitHub repositories: check `gh auth status` lists {account}"
        with self._lock:
            old = self._github.get(account, {})
            self._github[account] = {"at": self.clock(), "error": error, "loading": False,
                                     "repos": old.get("repos", []) if repos is None else repos,
                                     "partial": partial}

    def _github_state(self, account) -> dict:
        if not account:
            return {"account": None, "loading": False, "error": None, "partial": 0, "repos": []}
        with self._lock:
            held = self._github.get(account)
            age = None if held is None or held["loading"] else self.clock() - held["at"]
            stale = held is None or (age is not None and age > (GH_RETRY if held["error"] else GH_TTL))
            if stale:
                held = self._github[account] = {**(held or {"at": 0.0, "repos": [], "partial": 0}),
                                                "error": None, "loading": True}
        if stale:
            try:
                threading.Thread(target=self._fetch, args=(account,), daemon=True).start()
            except RuntimeError:
                with self._lock:
                    held = self._github[account] = {**held, "at": self.clock(), "loading": False,
                                                    "error": "could not start the GitHub lookup"}
        return {"account": account, **{key: held[key] for key in ("loading", "error", "partial", "repos")}}

    # ----------------------------------------------------------- view ---
    def view(self) -> dict:
        scope = self._scope()
        github = self._github_state(self.gh_account or scope.pop("account", None))
        scope.pop("account", None)
        listed = {row["name"].lower(): row for row in github["repos"]}
        here = set()
        for row in scope["repos"]:
            remote = listed.get(str(row["github"] or "").lower())
            here.add(str(row["github"] or "").lower())
            row["private"] = remote["private"] if remote else None
            row["description"] = remote["description"] if remote else ""
        reviews = scope["review_tasks"]
        slots = scope["task_slots"]
        for key, remote in listed.items():
            if key in here:
                continue
            scope["repos"].append({
                "id": f"gh:{remote['name']}", "name": remote["name"].split("/")[1], "state": "new",
                "section": "repos", "path": None, "github": remote["name"], "source": "github",
                "ready": True, "spec": "", "tasks": reviews, "reviews": reviews,
                "items": {slot: sum(slot in slots[task] for task in reviews)
                          for slot in ("daily", "weekly")},
                "avg_cost": None, "last_run": "", "last_task": "", "activity": remote["pushed_at"],
                "private": remote["private"], "description": remote["description"]})
        scope["github"] = {key: github[key] for key in ("account", "loading", "error", "partial")}
        scope["running"] = running_key(self.root)
        return scope

    # ---------------------------------------------------------- apply ---
    def _resolve(self, item, rows: dict, account) -> dict:
        """One client `add` as scope_write wants it: a path or a GitHub name meute vouches for."""
        if (not isinstance(item, dict) or not set(item) <= ITEM_KEYS or ("id" in item) == ("github" in item)
                or not isinstance(item.get("spec"), str) or not isinstance(item.get("enabled", True), bool)):
            raise Refused(400, "bad-request", "each added repo needs an id or a github name, and a spec")
        common = {"spec": item["spec"], "enabled": item.get("enabled", True)}
        if "id" in item:
            row = rows.get(item["id"]) if isinstance(item["id"], str) else None
            if row is None or row["state"] != "new":
                raise Refused(409, "scope-changed", "The repo list changed; reload it")
            if row["source"] == "local":
                return {**common, "path": row["path"]}
            return {**common, "github": row["github"], "account": account}
        wanted = item["github"]
        if not isinstance(wanted, str) or not REPO_NAME_RE.fullmatch(wanted):
            raise Refused(400, "bad-request", "a GitHub repo is written owner/name")
        if not account:
            raise Refused(409, "github-off", "No GitHub account is set for this meute")
        done = self._python("gh_repos.py", "show", "--account", account, "--repo", wanted,
                            "--budget", str(SHOW_TIMEOUT - 2), timeout=SHOW_TIMEOUT)
        if done.returncode != 0:
            raise Refused(404, "repo-not-found", f"{account} cannot read that repository on GitHub")
        return {**common, "github": json.loads(done.stdout)["name"], "account": account}

    def apply(self, payload, actor: str) -> dict:
        if not isinstance(payload, dict) or not set(payload) <= {"expect", "enable", "disable", "add", "reason"}:
            raise Refused(400, "bad-request", "expected expect, and enable, disable or add")
        expect, reason, add = payload.get("expect"), payload.get("reason", ""), payload.get("add", [])
        if not isinstance(expect, str) or not REVISION.fullmatch(expect):
            raise Refused(400, "bad-request", "expect is the revision the list was read at")
        if not isinstance(reason, str) or len(reason) > 200 or not isinstance(add, list) or len(add) > 100:
            raise Refused(400, "bad-request", "reason is short text; add is a list of at most 100")
        request = {"expect": expect}
        for key in ("enable", "disable"):
            value = payload.get(key, [])
            if not isinstance(value, list) or not all(isinstance(n, str) and NAME.fullmatch(n) for n in value):
                raise Refused(400, "bad-request", f"{key} is a list of repo names")
            request[key] = value
        if add:
            view = self.view()
            rows = {row["id"]: row for row in view["repos"]}
            request["add"] = [self._resolve(item, rows, view["github"]["account"]) for item in add]
        done = self._python("manifest.py", "set-scope", self.controller.manifest(),
                            json.dumps(request), actor, reason)
        if done.returncode == 0:
            return json.loads(done.stdout)
        message = (done.stderr.strip().splitlines() or [""])[-1]
        if "changed meanwhile" in message:
            raise Refused(409, "scope-changed", "The repo list changed since it was read; reload it")
        if "repos.yaml" in message and "refusing" in message:
            raise Refused(409, "scope-unwritable",
                          "No repos.local.yaml: create it before repos can be changed")
        # set-scope's own refusals name only what the client sent; any other text may quote the manifest.
        _, found, own = message.partition("set-scope: ")
        raise Refused(400, "scope-refused", own[:300] if found else
                      "The change was refused; run `meute repos` on the host to see why")

    # --------------------------------------------------------- review ---
    def review(self, payload, operator: str) -> dict:
        if not isinstance(payload, dict) or set(payload) != {"name", "task", "request_key"} \
                or not all(isinstance(value, str) for value in payload.values()):
            raise Refused(400, "bad-request", "expected name, task and request_key")
        name, task, key = payload["name"], payload["task"], payload["request_key"]
        if not NAME.fullmatch(name) or not NAME.fullmatch(task) \
                or not managed_web.receipt_keys.KEY_RE.fullmatch(key):
            raise Refused(400, "bad-request", "invalid name, task or request key")
        slots = self._scope()["task_slots"].get(task)
        if slots is None:
            raise Refused(*SELECT_ERRORS["task-not-allowed"])
        state = os.path.join(self.root, "state")
        done = self._python(
            "run_selections.py", "--state-dir", state, "--manifest", self.controller.manifest(),
            "--policy-file", os.environ.get("POLICY_OVERRIDE_FILE") or os.path.join(state, "policy-override"),
            "stage", "--repo", name, "--task", task, "--slot", slots[-1], "--operator", operator, "--key", key)
        try:
            body = json.loads(done.stdout)
        except ValueError:
            body = {}
        if done.returncode != 0:
            raise Refused(*SELECT_ERRORS.get(body.get("error"), managed_web.UNAVAILABLE))
        run = self.controller.call("start", body["selection"]["selection_id"],
                                   "--operator", operator, "--key", key)
        return {**run, "repo": name, "task": task}
