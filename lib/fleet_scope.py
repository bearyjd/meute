"""What meute works on, what it could work on, and how much of it the host can carry.

`show-scope MANIFEST` prints one JSON object, the only source of the repo picker in
the CLI (`meute repos`), the web page (tui/repoctl.py) and the managed API:

    revision   hash of the manifest's bytes; scope_write.py refuses a stale one
    repos      every configured repo (state on|off) and every local checkout next to
               one that is not configured (state new), best candidates first in `rank`
    capacity   runs a week the timers fire and the weekly ceiling can pay for, what a
               run has cost here, this week's spend, load, disk and any hold

One queue item runs per timer fire, so adding a repo does not raise the weekly spend:
it makes every repo wait longer for its turn. That wait is what the picker shows.

Read-only: it opens the manifest, state/log and the timer units, and asks git about
local checkouts. No model, no network. A dollar figure is the run log's own cost=
estimate, never an invoice. Imported by manifest.py for its COMMANDS table; import
manifest first.
"""

from __future__ import annotations

import concurrent.futures
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import time

from budget import budget_view
from gh_origin import checkout_repo, git_fetch_url_argv, git_origin_argv
from manifest import (
    VALID_SLOTS,
    build_queue,
    checked_projects,
    checked_tasks,
    checked_tiers,
    expand,
    in_scope,
    load,
    merged_policy,
    repo_root,
)
from plan_queue import plan_task_class

COST_DAYS = 90           # how far back a run counts towards the average cost
GIT_BUDGET = 8.0         # seconds for every git question of one listing
MAX_NEW = 500            # unconfigured checkouts listed
WEEK = 7 * 86400


def revision(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:16]


def manifest_revision(path: str) -> str:
    with open(path, "rb") as handle:
        return revision(handle.read())


# --------------------------------------------------------------- run log ---

def read_runs(log_path: str, now: float) -> dict:
    """{repo: {"costs": [...], "last": iso, "last_task": str}} of finished runs."""
    out: dict = {}
    try:
        handle = open(log_path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return out
    with handle:
        for line in handle:
            parts = line.rstrip("\n").split("\t")
            fields = dict(part.split("=", 1) for part in parts[1:] if "=" in part)
            if fields.get("status") != "ok" or not fields.get("repo"):
                continue
            try:
                at = datetime.datetime.fromisoformat(parts[0].replace("Z", "+00:00")).timestamp()
            except (ValueError, OverflowError):
                continue
            row = out.setdefault(fields["repo"], {"costs": [], "last": "", "last_task": ""})
            row["last"], row["last_task"] = parts[0], fields.get("task", "")
            try:
                cost = float(fields.get("cost", ""))
            except ValueError:
                continue
            if 0 < cost < 1e6 and now - at <= COST_DAYS * 86400:
                row["costs"].append(cost)
    return out


def mean(values: list):
    return round(sum(values) / len(values), 2) if values else None


# -------------------------------------------------------------- capacity ---

def fires_per_week(calendar: str):
    """How often a systemd OnCalendar spec fires in a week, or None if unknown."""
    env = {**os.environ, "TZ": "UTC", "LC_ALL": "C", "SYSTEMD_COLORS": "0"}
    try:
        done = subprocess.run(["systemd-analyze", "calendar", "--iterations=700", "--", calendar],
                              capture_output=True, text=True, timeout=5, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    stamps = []
    for found in re.findall(r"(?:Next elapse|Iteration #\d+|Iter\. #\d+): \w+ "
                            r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) UTC", done.stdout):
        stamps.append(datetime.datetime.strptime(found, "%Y-%m-%d %H:%M:%S").timestamp())
    if not stamps:
        return None
    # Averaged over what was listed, so a monthly timer is not read as one a week.
    if len(stamps) > 1 and stamps[-1] - stamps[0] >= WEEK:
        return round((len(stamps) - 1) * WEEK / (stamps[-1] - stamps[0]), 2)
    return float(len(stamps))


def installed_calendar(root: str, slot: str):
    """The OnCalendar of this checkout's installed timer, or None. The unit is what
    fires; the manifest's calendar only matters at the next install-timers."""
    base = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                        "systemd", "user", f"meute-{slot}")
    try:
        with open(base + ".service", encoding="utf-8") as handle:
            if os.path.join(os.path.realpath(root), "") not in handle.read():
                return None
        with open(base + ".timer", encoding="utf-8") as handle:
            found = re.search(r"^OnCalendar=(.+)$", handle.read(), re.M)
    except OSError:
        return None
    return found.group(1).strip() if found else None


def host_state(root: str, policy: dict) -> dict:
    """The two host gates of lib/hostcheck.sh, read the same way."""
    load_per_cpu = free_mb = None
    try:
        load_per_cpu = round(os.getloadavg()[0] / (len(os.sched_getaffinity(0)) or 1), 2)
    except OSError:
        pass
    try:
        free_mb = shutil.disk_usage(os.path.join(root, "state")).free // (1024 * 1024)
    except OSError:
        pass
    max_load, min_free = float(policy["max_load_per_cpu"] or 0), int(policy["min_free_mb"] or 0)
    busy = bool(max_load and load_per_cpu is not None and load_per_cpu > max_load)
    full = bool(min_free and free_mb is not None and free_mb < min_free)
    return {"load_per_cpu": load_per_cpu, "max_load_per_cpu": max_load, "free_mb": free_mb,
            "min_free_mb": min_free, "ok": not busy and not full}


def held_until(root: str, now: float):
    try:
        with open(os.path.join(root, "state", "hold"), encoding="utf-8") as handle:
            found = re.search(r"\d{9,12}", handle.read(4096))
    except OSError:
        return None
    if not found or int(found.group()) <= now:
        return None
    return datetime.datetime.fromtimestamp(int(found.group()), datetime.timezone.utc).isoformat()


def capacity(manifest: str, root: str, policy: dict, costs: list, now: float) -> dict:
    budget = budget_view(manifest)
    timers = {}
    for slot in VALID_SLOTS:
        unit = installed_calendar(root, slot)
        timers[slot] = {"installed": unit is not None,
                        "per_week": fires_per_week(unit) if unit else 0.0}
    fires = [timers[slot]["per_week"] for slot in VALID_SLOTS]
    fired = None if None in fires else round(sum(fires), 2)
    average, ceiling = mean(costs), budget["effective"]
    affordable = None
    if ceiling["kind"] == "runs":
        affordable = float(ceiling["value"])
    elif ceiling["kind"] == "cost" and average:
        affordable = round(float(ceiling["value"]) / average, 2)
    known = [value for value in (fired, affordable) if value is not None]
    runs = min(known) if fired is not None else None
    limit = ("unknown" if runs is None else "no-timers" if fired == 0
             else "budget" if affordable is not None and affordable < fired else "timers")
    return {"runs_per_week": runs, "limited_by": limit, "timers": timers,
            "affordable_per_week": affordable, "avg_cost": average, "priced_runs": len(costs),
            "ceiling": ceiling, "spent": budget["spent"], "remaining": budget.get("remaining"),
            "resets_at": budget["resets_at"], "host": host_state(root, policy),
            "held_until": held_until(root, now)}


# ----------------------------------------------------------------- repos ---

class Git:
    """Every git question of one listing, side by side and under one deadline."""

    def __init__(self, seconds: float = GIT_BUDGET):
        self.deadline = time.monotonic() + seconds
        self.late = False

    def ask(self, argv: list) -> str:
        left = self.deadline - time.monotonic()
        if left <= 0:
            self.late = True
            return ""
        try:
            done = subprocess.run(argv, capture_output=True, text=True, errors="replace",
                                  stdin=subprocess.DEVNULL, timeout=min(4, left))
        except subprocess.TimeoutExpired:
            self.late = True
            return ""
        except OSError:
            return ""
        return done.stdout if done.returncode == 0 else ""

    def facts(self, path: str) -> dict:
        """{"github": owner/name or None, "activity": ISO date of the newest commit or ""}"""
        # git_origin_argv ends in the query; the same clean environment asks for the date.
        origin = git_origin_argv(path)
        log = origin[:origin.index(path) + 1] + [
            "log", "-1", "--format=%cI", "--branches", "--remotes=origin"]
        return {"github": checkout_repo(self.ask(origin), self.ask(git_fetch_url_argv(path))),
                "activity": self.ask(log).strip()[:40]}

    def all_facts(self, paths: list) -> dict:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            return dict(zip(paths, pool.map(self.facts, paths)))


def candidates(root: str, configured: list) -> list:
    """Local checkouts beside a configured repo, or beside this meute checkout.

    One level, like `meute discover`; a linked worktree (a .git file) is not a
    repository of its own. scope_write.py accepts a path from a remote caller only
    if it is in this list."""
    taken = {os.path.realpath(path) for path in (root, *configured)}
    clones = os.path.join(os.path.abspath(root), "state")
    parents = dict.fromkeys(os.path.dirname(os.path.abspath(path)) for path in (root, *configured)
                            if not os.path.abspath(path).startswith(clones + os.sep))
    found = {}
    for parent in parents:
        try:
            names = sorted(entry.path for entry in os.scandir(parent)
                           if not entry.name.startswith(".") and entry.is_dir())
        except OSError:
            continue
        for path in names:
            real = os.path.realpath(path)
            if real not in taken and os.path.isdir(os.path.join(path, ".git")):
                found.setdefault(real, path)
    return list(found.values())[:MAX_NEW]


def pinned_account(data: dict):
    """The GitHub login the manifest already names, for listing GitHub repositories."""
    scan = data.get("scan") if isinstance(data.get("scan"), dict) else {}
    triage = [entry for entry in data.get("triage") or [] if isinstance(entry, dict)]
    clones = [entry["clone"] for entry in data.get("repos") or []
              if isinstance(entry, dict) and isinstance(entry.get("clone"), dict)]
    return next((str(source["account"]) for source in (scan, *triage, *clones)
                 if source.get("account")), None)


def local_tasks(tasks: dict, tiers: dict) -> list:
    """Read-only report tasks that never leave the checkout: all a repo added by the
    picker gets, and all `review` may start. Not the roadmap's: those run only on request."""
    return [name for name, task in tasks.items()
            if not task.get("on_request") and plan_task_class(task, tiers[task["tier"]]) == "local"]


def scope_view(manifest: str, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    root = repo_root(manifest)
    data = load(manifest)
    tiers = checked_tiers(data)
    tasks = checked_tasks(data, tiers, root)
    policy = merged_policy(data)
    log = read_runs(os.path.join(root, "state", "log"), now)
    reviewable = local_tasks(tasks, tiers)
    items: dict = {}
    for slot in VALID_SLOTS:
        for entry in build_queue(data, slot, root):
            row = items.setdefault(entry["repo"], dict.fromkeys(VALID_SLOTS, 0))
            # The timers never run these, so they are not part of the pace.
            row[slot] += not (entry.get("roadmap") or entry.get("on_request"))

    projects = [(section, project) for section in ("repos", "community")
                for project in checked_projects(data, section, tasks, root)]
    paths = [expand(str(project["path"])) for _section, project in projects]
    fresh = candidates(root, paths)
    git = Git()
    facts = git.all_facts([path for path in (*paths, *fresh) if os.path.isdir(path)])
    nothing = {"github": None, "activity": ""}

    rows = []
    for (section, project), path in zip(projects, paths):
        name, fact = project["name"], facts.get(path, nothing)
        ran = log.get(name, {"costs": [], "last": "", "last_task": ""})
        rows.append({
            "id": f"repo:{name}", "name": name, "state": "on" if in_scope(project) else "off",
            "section": section, "path": path,
            "github": project.get("repo") or fact["github"],
            "source": "clone" if "clone" in project else "local",
            "ready": "clone" in project or os.path.exists(os.path.join(path, ".git")),
            "spec": str(project["spec"]), "tasks": list(project.get("tasks") or []),
            "reviews": [task for task in project.get("tasks") or [] if task in reviewable],
            "items": items.get(name, dict.fromkeys(VALID_SLOTS, 0)),
            "avg_cost": mean(ran["costs"]), "last_run": ran["last"], "last_task": ran["last_task"],
            "activity": fact["activity"]})
    known = {str(row["github"]).lower() for row in rows if row["github"]}
    copies = 0
    for path in fresh:
        fact = facts.get(path, nothing)
        if fact["github"] and fact["github"] in known:
            copies += 1      # another checkout of a repo already listed
            continue
        if fact["github"]:
            known.add(fact["github"])
        rows.append({
            "id": "new:" + hashlib.sha256(path.encode()).hexdigest()[:16], "name": os.path.basename(path), "state": "new", "section": "repos",
            "path": path, "github": fact["github"], "source": "local", "ready": True, "spec": "",
            "tasks": reviewable, "reviews": reviewable,
            "items": {slot: sum(slot in (tasks[task].get("slots") or VALID_SLOTS)
                                for task in reviewable) for slot in VALID_SLOTS},
            "avg_cost": None, "last_run": "", "last_task": "", "activity": fact["activity"]})

    # Most recent work first: where a review is most likely to say something new.
    def recency(row: dict) -> float:
        try:
            return -datetime.datetime.fromisoformat(row["activity"]).timestamp()
        except (ValueError, OverflowError):
            return 0.0
    ranked = sorted((row for row in rows if row["state"] != "new"),
                    key=lambda row: (not row["ready"], recency(row), row["name"].lower()))
    for number, row in enumerate(ranked, 1):
        row["rank"] = number
    costs = [cost for row in log.values() for cost in row["costs"]]
    return {"revision": manifest_revision(manifest),
            "writable": os.path.basename(os.path.realpath(manifest)) != "repos.yaml",
            "account": pinned_account(data), "review_tasks": reviewable,
            "task_slots": {task: list(tasks[task].get("slots") or VALID_SLOTS) for task in reviewable},
            "capacity": capacity(manifest, root, policy, costs, now),
            "repos": rows, "copies_hidden": copies, "incomplete": git.late}


def cmd_show_scope(args: list) -> int:
    print(json.dumps(scope_view(args[0])))
    return 0
