"""meute roadmap: deliver a list of items, in order, through the whole pipeline.

One roadmap per fleet, in state/roadmap.json. Each item names a repo and says what
to build; it may wait for other items. An item goes

    proposed -> ready -> building -> review -> (resolve -> review-2) -> publish -> merge -> delivered

On a repo with `resolve_rounds: 2` the bracket may be walked twice; the item then shows
the same states again, with "second resolve round" as its reason.

A human approves an item before anything is built from it. The runner's own tier-3
pipeline (lib/stages.py, lib/stage_run.sh) does every step from building to publish:
this module writes the ticket, fires `bin/run.sh` for that one ticket until its row is
done, and reads the outcome from the files the runner writes. Every gate the timers
obey (hold, budget, quota floor, load, the tier-3 cap) applies, because the fires are
not forced. Meute never merges: an item waits at `merge` until GitHub says a human
merged its draft PR (or `deliver` names the merged PR that has its work instead), and items that wait for it start only once the merge is in the
local base branch.

Two halves that never call each other:
  control  `start`, `pause`, `stop`, `approve`, ... edit the file and return at once.
           Safe to run from a client with no credentials, such as the Paseo plugin.
  driver   `run` does the work. meute-roadmap.service runs it (`meute roadmap install`),
           in the user's own systemd environment; a terminal works too.

Exit status of a control command: 0 done, 2 invalid, 3 changed since you read it,
4 not possible in the item's present state.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import manifest  # noqa: E402
import results  # noqa: E402
from gh_origin import github_name  # noqa: E402

SCHEMA = 1
UNIT = "meute-roadmap.service"
BUILD_TASK = "roadmap-build"
# The two read-only runs that propose items: from the repo's own roadmap, or new features from research.
PLANS = {"plan": "roadmap-plan", "discover": "roadmap-features"}
LIVE = ("building", "review", "resolve", "review-2", "publish")
STATES = ("proposed", "ready", *LIVE, "merge", "delivered", "blocked", "skipped")
MAX_ITEMS, MAX_PLANNED = 200, 40
TITLE_MAX, SPEC_MAX = 120, 6000
EVENTS_KEPT = 60
# Failed fires in one state before the item is blocked for a human.
TRIES = {"building": 2, "publish": 3}
LOCK_WAIT = "900"
# run.sh --strict-exit statuses that mean "not now", for the whole fleet or one engine.
FLEET_WAITS = {10: "paused", 11: "another run holds the lock", 12: "the weekly ceiling is spent",
               15: "the host is busy or low on disk", 18: "a managed run holds the fleet"}
ITEM_WAITS = {13: "no engine quota", 14: "not eligible now"}
ID_RE = re.compile(r"R-[1-9][0-9]{0,5}")
PR_RE = re.compile(r"https://github\.com/([^/]+/[^/]+)/pull/([1-9][0-9]*)")


class Refused(Exception):
    def __init__(self, code: str, message: str, status: int = 4):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


class Stopped(Exception):
    """The driver was told to stop now."""


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def text_of(value, limit: int, what: str, multiline: bool = False) -> str:
    keep = "\n\t" if multiline else ""
    text = "".join(c if c in keep or (c.isprintable()) else " " for c in str(value or "")).strip()
    if not text or len(text) > limit:
        raise Refused("invalid", f"{what} must be 1 to {limit} characters", 2)
    return text


# ----------------------------------------------------------------- store ---
class Store:
    def __init__(self, root: str):
        self.root = root
        self.state = os.path.join(root, "state")
        self.path = os.path.join(self.state, "roadmap.json")

    def read(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as handle:
                doc = json.load(handle)
        except FileNotFoundError:
            return {"schema": SCHEMA, "desired": "stopped", "sync": False, "next": 1,
                    "items": [], "plan": None, "wait": None, "events": []}
        except (OSError, ValueError) as error:
            raise Refused("unreadable", f"state/roadmap.json cannot be read: {error}", 2) from error
        if doc.get("schema") != SCHEMA or any(i.get("state") not in STATES for i in doc["items"]):
            raise Refused("unreadable", "state/roadmap.json is from another version of meute", 2)
        return doc

    @contextlib.contextmanager
    def edit(self):
        """Read, change, write back whole; one writer at a time. Nothing is written on an error."""
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, ".roadmap-lock"), "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            doc = self.read()
            before = json.dumps(doc, sort_keys=True)
            yield doc
            if json.dumps(doc, sort_keys=True) != before:
                write_atomic(self.path, doc)


def write_atomic(path: str, doc) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".roadmap.", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def event(doc: dict, text: str, item: str | None = None) -> None:
    doc["events"] = [*doc["events"], {"at": now(), "item": item, "text": text[:300]}][-EVENTS_KEPT:]


def find(doc: dict, item_id: str) -> dict:
    for item in doc["items"]:
        if item["id"] == item_id:
            return item
    raise Refused("unknown-item", f"no roadmap item {item_id}", 2)


def move(doc: dict, item: dict, state: str, reason: str | None = None) -> None:
    if item["state"] != state:
        item["tries"] = 0
        item.pop("delivery", None)      # asked about the state it was in
        event(doc, state + (f": {reason}" if reason else ""), item["id"])
    item.update(state=state, reason=reason, updated=now())


def item_rev(item: dict) -> str:
    """What an approval covers: change any of it and the approval is for something else."""
    body = json.dumps([item["id"], item["repo"], item["title"], item["spec"], item["after"]])
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def proposed_rev(doc: dict) -> str:
    body = "".join(item_rev(i) for i in doc["items"] if i["state"] == "proposed")
    return hashlib.sha256(body.encode()).hexdigest()[:16]


# -------------------------------------------------------------- manifest ---
class Fleet:
    """What the manifest says about the repos, read once per command or driver step."""

    def __init__(self, root: str, path: str):
        self.root, self.path = root, path
        self.data = manifest.load(path)
        self.repos = {p["name"]: p for p in self.data.get("repos") or [] if isinstance(p, dict) and p.get("name")}
        self.tasks = self.data.get("tasks") or {}

    def repo(self, name: str) -> dict:
        if name not in self.repos:
            raise Refused("unknown-repo", f"{name} is not a repos: entry in the manifest", 2)
        return self.repos[name]

    def git(self, name: str, *args: str, timeout: int = 60):
        path = os.path.expanduser(str(self.repo(name).get("path", "")))
        return subprocess.run(["git", "-C", path, "-c", "core.hooksPath=/dev/null", *args],
                              capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})

    def base(self, name: str) -> str:
        return str(self.repo(name).get("default_branch") or "HEAD")

    def problems(self, name: str, plan: str | None = None) -> list:
        """What stops this repo's items, each as the change that fixes it."""
        project = self.repos.get(name)
        if project is None:
            return [f"{name} is not a repos: entry in the manifest"]
        listed, out = project.get("tasks") or [], []
        if not manifest.in_scope(project):
            out.append(f"switch {name} on again: `meute repos on {name}`")
        for task, wanted in ((PLANS.get(plan), bool(plan)), (BUILD_TASK, True)):
            if wanted and task not in self.tasks:
                out.append(f"copy the {task} task from repos.yaml into the manifest's tasks: section")
            if wanted and task not in listed:
                out.append(f"add {task} to the tasks of {name}")
        if not project.get("review"):
            out.append(f"set review: true on {name}: a roadmap item is never delivered unreviewed")
        if not project.get("default_branch"):
            out.append(f"set default_branch on {name}")
        runtime = project.get("runtime") or (self.data.get("defaults") or {}).get("runtime") or "host"
        if runtime != "host":
            out.append(f"{name} runs in a container; the review stages run on the host only")
        return out

    def slot_of(self, repo: str, ticket: str):
        for slot in manifest.VALID_SLOTS:
            for entry in manifest.build_queue(self.data, slot, self.root):
                if entry["repo"] == repo and entry["ticket_id"] == ticket:
                    return slot
        return None


# --------------------------------------------------------------- reading ---
def satisfied(doc: dict, item_id: str) -> bool:
    dep = next((i for i in doc["items"] if i["id"] == item_id), None)
    return dep is None or dep["state"] == "skipped" or (dep["state"] == "delivered" and dep["in_base"])


def waits_for(doc: dict, item: dict) -> list:
    return [dep for dep in item["after"] if not satisfied(doc, dep)]


ACTIONS = {"proposed": ["approve", "skip"], "ready": ["skip"], "blocked": ["retry", "skip", "deliver"],
           "merge": ["skip", "deliver"], "skipped": ["restore", "deliver"]}


def driver_info(store: Store) -> dict | None:
    """The live driver's record, or None. A pid alone proves nothing: its start time must match."""
    try:
        with open(os.path.join(store.state, "roadmap-driver.json"), encoding="utf-8") as handle:
            info = json.load(handle)
        return info if start_time(int(info["pid"])) == info["start"] else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def start_time(pid: int) -> str:
    with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as handle:
        return handle.read().rpartition(")")[2].split()[19]


def view(store: Store, fleet: Fleet) -> dict:
    doc = store.read()
    driver = driver_info(store)
    items = []
    for item in doc["items"]:
        items.append({**{k: item[k] for k in ("id", "repo", "title", "spec", "after", "state", "reason",
                                               "branch", "pr_url", "checks", "report", "updated")},
                      "waits_for": waits_for(doc, item) if item["state"] in ("proposed", "ready") else [],
                      "needs_pull": item["state"] == "delivered" and not item["in_base"],
                      "delivery": item.get("delivery"),
                      "rev": item_rev(item), "actions": ACTIONS.get(item["state"], [])})
    names = sorted({i["repo"] for i in doc["items"] if i["state"] not in ("delivered", "skipped")}
                   | ({doc["plan"]["repo"]} if doc["plan"] else set()))
    plan = doc["plan"] or {}
    setup = [{"repo": n, "problems": fleet.problems(n, plan.get("kind") if n == plan.get("repo") else None)}
             for n in names]
    counts = {state: sum(i["state"] == state for i in doc["items"]) for state in STATES}
    left = sum(counts[s] for s in STATES if s not in ("delivered", "skipped"))
    return {"schema": SCHEMA, "desired": doc["desired"], "sync": doc["sync"],
            "installed": os.path.exists(os.path.join(store.state, "roadmap-installed")),
            "working_on": driver["step"] if driver else None, "driver_running": driver is not None,
            "finished": bool(doc["items"]) and left == 0, "wait": doc["wait"], "plan": doc["plan"],
            "counts": counts, "proposed_rev": proposed_rev(doc), "items": items,
            "setup": [s for s in setup if s["problems"]], "repos": sorted(fleet.repos),
            "events": doc["events"][-20:]}


# --------------------------------------------------------------- control ---
def new_item(doc: dict, repo: str, title: str, spec: str, after: list, state: str) -> dict:
    if len(doc["items"]) >= MAX_ITEMS:
        raise Refused("full", f"a roadmap holds at most {MAX_ITEMS} items")
    item = {"id": f"R-{doc['next']}", "repo": repo, "title": text_of(title, TITLE_MAX, "the title"),
            "spec": text_of(spec, SPEC_MAX, "the spec", multiline=True), "after": after, "state": state,
            "ticket": None, "attempt": 0, "tries": 0, "reason": None, "branch": None, "head": None,
            "pr_url": None, "checks": None, "report": None, "merged": None, "in_base": False, "updated": now()}
    doc["next"] += 1
    doc["items"].append(item)
    return item


def parse_after(doc: dict, raw) -> list:
    ids = [part for part in re.split(r"[,\s]+", raw or "") if part]
    for item_id in ids:
        find(doc, item_id)
    return list(dict.fromkeys(ids))


def cycle(doc: dict, item: dict) -> bool:
    todo, seen = list(item["after"]), set()
    while todo:
        at = todo.pop()
        if at == item["id"]:
            return True
        if at not in seen:
            seen.add(at)
            todo += find(doc, at)["after"]
    return False


def read_checklist(path: str) -> list:
    """`- [ ] title` lines; the indented lines under one are its spec. Ticked ones are done."""
    with open(path, encoding="utf-8") as handle:
        lines = handle.read(1 << 20).splitlines()
    out, current = [], None
    for line in lines:
        box = re.match(r"^(\s*)[-*] \[([ xX])\] (.+)$", line)
        if box and not (current and len(box[1]) > current["indent"]):
            current = {"indent": len(box[1]), "title": box[3].strip(), "spec": []}
            if box[2] == " ":
                out.append(current)
        elif current and (not line.strip() or len(line) - len(line.lstrip()) > current["indent"]):
            current["spec"].append(line.strip())
        else:
            current = None
    return [{"title": c["title"][:TITLE_MAX], "spec": ("\n".join(c["spec"]).strip() or c["title"])[:SPEC_MAX]}
            for c in out]


def wake() -> bool:
    """Ask systemd for a driver pass now. No is fine: the timer brings one."""
    try:
        return subprocess.run([os.environ.get("MEUTE_SYSTEMCTL", "systemctl"), "--user", "start", "--no-block", UNIT],
                              capture_output=True, timeout=5, stdin=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def woken(store: Store) -> str:
    if driver_info(store):
        return "The driver is running."
    if wake():
        return "The driver was started."
    if os.path.exists(os.path.join(store.state, "roadmap-installed")):
        return "The driver picks it up within 10 minutes."
    return "No driver is installed: run `meute roadmap install` on the host, or `meute roadmap run` in a terminal."


def control(store: Store, fleet: Fleet, args) -> dict:
    verb = args.verb
    if verb == "start":
        with store.edit() as doc:
            if not any(i["state"] not in ("delivered", "skipped") for i in doc["items"]) and not doc["plan"]:
                raise Refused("nothing-to-do", "the roadmap has no open item: add, import or plan some first")
            if args.sync is not None:
                doc["sync"] = args.sync == "on"
            if doc["desired"] != "running":
                event(doc, "started")
            doc.update(desired="running", wait=None)
        return {"message": "Roadmap started. " + woken(store)}
    if verb in ("pause", "stop"):
        with store.edit() as doc:
            if doc["desired"] != {"pause": "paused", "stop": "stopped"}[verb]:
                event(doc, {"pause": "paused", "stop": "stopped"}[verb])
            doc.update(desired={"pause": "paused", "stop": "stopped"}[verb], wait=None)
            if verb == "stop" and doc["plan"] and doc["plan"]["state"] == "requested":
                doc["plan"] = None
        driver = driver_info(store)
        if verb == "pause" or not driver:
            return {"message": "The roadmap finishes the step it is on, then waits." if driver else "No step is running."}
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(driver["pid"]), signal.SIGTERM)
        return {"message": "Stopping the step that is running. It is run again after the next start."}
    if verb in PLANS:
        fleet.repo(args.repo)
        problems = [p for p in fleet.problems(args.repo, verb) if PLANS[verb] in p]
        if problems:
            raise Refused("setup", "; ".join(problems))
        with store.edit() as doc:
            if doc["plan"] and doc["plan"]["state"] == "requested":
                raise Refused("busy", f"a run for {doc['plan']['repo']} is already on its way")
            doc["plan"] = {"kind": verb, "repo": args.repo, "state": "requested", "message": None, "at": now()}
            event(doc, f"{verb} asked for {args.repo}")
        return {"message": (f"Meute will read {args.repo}'s roadmap" if verb == "plan" else
                            f"Meute will research new features for {args.repo}")
                + " and propose items for you to approve. " + woken(store)}
    if verb == "add":
        fleet.repo(args.repo)
        spec = sys.stdin.read(SPEC_MAX + 1) if args.spec == "-" else args.spec
        with store.edit() as doc:
            item = new_item(doc, args.repo, args.title, spec, parse_after(doc, args.after),
                            "ready" if args.approve else "proposed")
            event(doc, f"added: {item['title']}", item["id"])
        return {"message": f"{item['id']} added" + ("" if args.approve else "; approve it before it is built"), "ids": [item["id"]]}
    if verb == "import":
        fleet.repo(args.repo)
        found = read_checklist(args.file)
        if not found:
            raise Refused("invalid", "no open `- [ ]` item in that file (use `meute roadmap plan` for prose)", 2)
        with store.edit() as doc:
            ids = merge_items(doc, args.repo, found, chain=args.chain)
        return {"message": f"{len(ids)} item(s) added, {len(found) - len(ids)} already there; approve them before they are built", "ids": ids}
    if verb == "approve":
        with store.edit() as doc:
            if args.all:
                if args.expect and args.expect != proposed_rev(doc):
                    raise Refused("stale", "the proposed items changed since you read them; look again", 3)
                chosen = [i for i in doc["items"] if i["state"] == "proposed"]
            else:
                chosen = [find(doc, i) for i in args.ids]
                if args.expect and (len(chosen) != 1 or args.expect != item_rev(chosen[0])):
                    raise Refused("stale", "the item changed since you read it; look again", 3)
            if not chosen or any(i["state"] != "proposed" for i in chosen):
                raise Refused("state", "only a proposed item can be approved")
            for item in chosen:
                move(doc, item, "ready")
            running = doc["desired"] == "running"
        return {"message": f"{len(chosen)} item(s) approved. " + (woken(store) if running else "Start the roadmap to build them.")}
    if verb == "edit":
        with store.edit() as doc:
            item = find(doc, args.id)
            if item["state"] not in ("proposed", "ready"):
                raise Refused("state", "only an item that has not started can be edited")
            if args.title is not None:
                item["title"] = text_of(args.title, TITLE_MAX, "the title")
            if args.spec is not None:
                item["spec"] = text_of(sys.stdin.read(SPEC_MAX + 1) if args.spec == "-" else args.spec,
                                       SPEC_MAX, "the spec", multiline=True)
            if args.after is not None:
                item["after"] = parse_after(doc, args.after)
                if cycle(doc, item):
                    raise Refused("invalid", "that would make the items wait for each other", 2)
            move(doc, item, "proposed")
        return {"message": f"{args.id} changed; it needs approval again"}
    if verb == "deliver":
        return (request_delivery if args.later else deliver)(store, fleet, args.id, args.pr)
    with store.edit() as doc:   # retry, skip, restore
        item = find(doc, args.id)
        if verb not in ACTIONS.get(item["state"], []):
            raise Refused("state", f"{item['id']} is {item['state']}: it cannot be {verb.rstrip('e')}ed")
        if verb == "skip":
            move(doc, item, "skipped")
            message = f"{item['id']} skipped; items that waited for it may go on"
        elif verb == "restore":
            retire(item)
            move(doc, item, "proposed")
            message = f"{item['id']} is proposed again"
        else:
            row = results.read_stages(store.root).get(f"{item['repo']}/{item['ticket']}")
            if item["ticket"] and row and row["stage"] == "publish":
                move(doc, item, "publish")        # reviewed already: only the publish is tried again
            elif item["ticket"] and row is None:
                move(doc, item, "building")       # never built: the same ticket
            else:
                why = item["reason"]
                retire(item)
                item["last_failure"] = why
                move(doc, item, "ready")
            message = f"{item['id']} will be tried again"
        running = doc["desired"] == "running"
    return {"message": message + ". " + (woken(store) if running else "The roadmap is not running.")}


def ask_pr(repo: str, number: str, fields: str) -> dict:
    """What GitHub says about a pull request (read-only), or {} when it could not be asked."""
    try:
        done = subprocess.run(["gh", "pr", "view", "-R", repo, number, "--json", fields],
                              capture_output=True, text=True, timeout=40, stdin=subprocess.DEVNULL,
                              env={**os.environ, "GH_HOST": "github.com", "GH_PROMPT_DISABLED": "1"})
        said = json.loads(done.stdout) if done.returncode == 0 else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    return said if isinstance(said, dict) else {}


def deliverable(doc: dict, item_id: str) -> dict:
    item = find(doc, item_id)
    if "deliver" not in ACTIONS.get(item["state"], []):
        raise Refused("state", f"{item_id} is {item['state']}: it cannot be marked delivered")
    return item


def named_pr(fleet: Fleet, name: str, pr: str):
    """(owner/name, base branch, number) of the pull request a repo's --pr names. Asks nobody."""
    repo = fleet.repo(name).get("repo") or github_name(fleet.git(name, "remote", "get-url", "origin").stdout)
    if not repo:
        raise Refused("setup", f"no GitHub repository is known for {name}: set repo: owner/name on it")
    base = fleet.base(name).removeprefix("origin/")
    if base == "HEAD":
        raise Refused("setup", f"set default_branch on {name}")
    match = PR_RE.fullmatch(pr)
    if not match and not re.fullmatch(r"#?[1-9][0-9]{0,9}", pr):
        raise Refused("invalid", "--pr takes a pull request number or its https://github.com/... address", 2)
    if match and match[1].casefold() != repo.casefold():
        raise Refused("invalid", f"that pull request is not in {repo}", 2)
    return repo, base, match[2] if match else pr.lstrip("#")


def request_delivery(store: Store, fleet: Fleet, item_id: str, pr: str) -> dict:
    """`deliver --later`: only note the request, for a caller with no GitHub login. The driver checks it."""
    with store.edit() as doc:
        item = deliverable(doc, item_id)
        repo, _, number = named_pr(fleet, item["repo"], pr)
        item["delivery"] = {"pr": f"https://github.com/{repo}/pull/{number}", "state": "waiting",
                            "message": None, "at": now()}
        event(doc, f"asked to mark it delivered by {repo}#{number}", item_id)
    return {"message": f"Meute will ask GitHub about {repo}#{number} and mark {item_id} delivered if it is merged. "
                       + woken(store)}


def deliver(store: Store, fleet: Fleet, item_id: str, pr: str) -> dict:
    """Record that a merged pull request, which Meute cannot match to the item itself, has its work."""
    was = dict(deliverable(store.read(), item_id))
    name = was["repo"]
    repo, base, number = named_pr(fleet, name, pr)
    said = ask_pr(repo, number, "state,mergeCommit,baseRefName,title")
    if not said:
        raise Refused("github", f"GitHub gave no answer about {repo}#{number}; nothing was changed")
    if said.get("state") != "MERGED":
        raise Refused("not-merged", f"{repo}#{number} is not merged")
    if said.get("baseRefName") != base:
        raise Refused("not-merged", f"{repo}#{number} was not merged into {base}")
    merged = str((said.get("mergeCommit") or {}).get("oid") or "")
    if not re.fullmatch(r"[0-9a-f]{40}", merged):
        raise Refused("github", f"GitHub names no merge commit for {repo}#{number}; nothing was changed")
    url = f"https://github.com/{repo}/pull/{number}"
    with store.edit() as doc:
        item = deliverable(doc, item_id)
        if any(item.get(k) != was.get(k) for k in ("state", "ticket", "branch", "head", "delivery")):
            raise Refused("stale", f"{item_id} changed meanwhile; look again", 3)
        item.update(pr_url=url, merged=merged, checks=None, in_base=False)
        item["in_base"] = has_merge(fleet, item)
        move(doc, item, "delivered")
        event(doc, f"marked delivered by {url}", item_id)
        running = doc["desired"] == "running"
    message = f"{item_id} is delivered by {repo}#{number} ({results.clean(said.get('title'), 120) or 'no title'})"
    if was["branch"]:
        tip = drop_branch(fleet, was)
        if tip:
            message += f". Its local branch {was['branch']} was deleted (it was at {tip})"
        elif fleet.git(name, "rev-parse", "--verify", "-q", f"refs/heads/{was['branch']}").returncode == 0:
            message += f". Its local branch {was['branch']} was kept, as it could not be deleted safely: it still counts as a draft"
    return {"message": message + ". " + (woken(store) if running else "The roadmap is not running.")}


def drop_branch(fleet: Fleet, item: dict) -> str | None:
    """Delete a delivered item's local branch, only at the very commit that was reviewed, and
    return that commit. The tier-3 cap counts every local draft: three would jam the roadmap."""
    ref = f"refs/heads/{item['branch']}"
    tip = fleet.git(item["repo"], "rev-parse", "--verify", "-q", ref).stdout.strip()
    if tip and tip == item["head"] and fleet.git(item["repo"], "branch", "-D", "--", item["branch"]).returncode == 0:
        return tip
    return None


def has_merge(fleet: Fleet, item: dict) -> bool:
    return fleet.git(item["repo"], "merge-base", "--is-ancestor", item["merged"], fleet.base(item["repo"])).returncode == 0


def retire(item: dict) -> None:
    """Forget the last attempt: the next one gets a ticket, a branch and a review of its own."""
    item.update(ticket=None, branch=None, head=None, pr_url=None, checks=None, merged=None, in_base=False)


def merge_items(doc: dict, repo: str, found: list, chain: bool = False) -> list:
    """Add items not already there by title. `after` holds positions in `found`."""
    have = {i["title"].casefold(): i["id"] for i in doc["items"] if i["repo"] == repo}
    ids, added = [], []
    for at, entry in enumerate(found):
        title = text_of(entry["title"], TITLE_MAX, "a title")
        if title.casefold() in have:
            ids.append(have[title.casefold()])
            continue
        after = [ids[n] for n in entry.get("after", []) if isinstance(n, int) and 0 <= n < at]
        if chain and ids:
            after = [ids[-1]]
        item = new_item(doc, repo, title, entry["spec"], list(dict.fromkeys(after)), "proposed")
        have[title.casefold()] = item["id"]
        ids.append(item["id"])
        added.append(item["id"])
    if added:
        event(doc, f"{len(added)} item(s) proposed for {repo}")
    return added


# ---------------------------------------------------------------- driver ---
class Driver:
    def __init__(self, store: Store, fleet_path: str):
        self.store, self.root, self.manifest = store, store.root, fleet_path
        self.fleet = Fleet(self.root, fleet_path)
        self.log = os.path.join(store.state, "log")

    # -- what happened, from the runner's own files --
    def observe(self, item: dict) -> dict | None:
        """The state an item is in now, as {state, reason, ...}, or None for no change."""
        if item["state"] in LIVE:
            return self.observe_ticket(item)
        if item["state"] == "merge":
            return self.observe_pr(item) if item["pr_url"] else self.observe_branch(item)
        if item["state"] == "delivered" and not item["in_base"] and self.in_base(item):
            return {"state": "delivered", "in_base": True}
        return None

    def observe_ticket(self, item: dict) -> dict | None:
        key = f"{item['repo']}/{item['ticket']}"
        row = results.read_stages(self.root).get(key)
        if row is None:
            tickets = manifest.load_machine_tickets(self.root).get(item["repo"]) or []
            ticket = next((t for t in tickets if str(t.get("id")) == item["ticket"]), None)
            if ticket is None:
                return {"state": "blocked", "reason": "its ticket is gone from state/tickets.yaml"}
            if not ticket.get("specced"):
                return {"state": "blocked", "branch": ticket.get("delivered_branch"),
                        "reason": "it was built without a review: review: is off for this repo"}
            return None
        found = {"branch": row["branch"], "head": row["head"]}
        if row["stage"] != "done":
            changed = row["stage"] != item["state"]
            if "round" in row:          # the same stage names again: the reason alone may be news
                found["reason"] = "second resolve round"
                changed = changed or item["reason"] != found["reason"]
            return {**found, "state": row["stage"]} if changed else None
        said = self.last_line(item["repo"], row["branch"])
        prs = [p for p in results.read_prs(self.root).get(row["branch"], []) if row["head"] and p[2] == row["head"]]
        if len(prs) == 1:
            return {**found, "state": "merge", "pr_url": prs[0][0], "checks": prs[0][1],
                    "reason": "reviewed; its draft PR waits for you to merge it"}
        if said.get("detail", "").startswith("verdict=approve"):
            return {**found, "state": "merge", "reason": "reviewed; push is off for this repo, so merge its branch yourself"}
        return {**found, "state": "blocked", "reason": self.detail(said) or "the pipeline ended without an approval"}

    def last_line(self, repo: str, branch: str | None, since: int | None = None) -> dict:
        """The newest state/log line of a repo (and branch), or of any since an offset, as its fields."""
        try:
            with open(self.log, "rb") as handle:
                size = os.fstat(handle.fileno()).st_size
                handle.seek(max(since or 0, size - (2 << 20)))
                lines = handle.read().decode("utf-8", "replace").splitlines()
        except OSError:
            return {}
        for line in reversed(lines):
            fields = dict(part.split("=", 1) for part in line.split("\t")[1:] if "=" in part)
            if (since is not None or fields.get("repo") == repo) and (branch is None or fields.get("branch") == branch):
                return fields
        return {}

    @staticmethod
    def detail(fields: dict) -> str | None:
        return results.clean(fields.get("detail") or fields.get("reason") or "", 300)

    def observe_pr(self, item: dict) -> dict | None:
        match = PR_RE.fullmatch(item["pr_url"])
        if not match:
            return None
        said = ask_pr(match[1], match[2], "state,mergeCommit,statusCheckRollup")
        if said.get("state") == "MERGED":
            merged = (said.get("mergeCommit") or {}).get("oid")
            return self.delivered(item, merged)
        if said.get("state") == "CLOSED":
            return {"state": "blocked", "reason": "its pull request was closed without merging"}
        if said.get("state") != "OPEN":
            return None      # GitHub could not be asked: nothing is assumed
        checks = checks_of(said.get("statusCheckRollup") or [])
        return {"state": "merge", "checks": checks, "reason": item["reason"]} if checks != item["checks"] else None

    def observe_branch(self, item: dict) -> dict | None:
        """push off: merged once merging the branch into the base would change nothing."""
        base, branch = self.fleet.base(item["repo"]), f"refs/heads/{item['branch']}"
        merged = self.fleet.git(item["repo"], "merge-tree", "--write-tree", base, branch)
        tree = self.fleet.git(item["repo"], "rev-parse", f"{base}^{{tree}}")
        if merged.returncode or tree.returncode or merged.stdout.split()[:1] != tree.stdout.split():
            return None
        tip = self.fleet.git(item["repo"], "rev-parse", f"{base}^{{commit}}").stdout.strip()
        return self.delivered(item, tip)

    def delivered(self, item: dict, merged: str | None) -> dict:
        drop_branch(self.fleet, item)
        item = {**item, "merged": merged}
        return {"state": "delivered", "merged": merged, "in_base": self.in_base(item), "reason": None}

    def in_base(self, item: dict) -> bool:
        if not item["merged"]:
            return False
        return has_merge(self.fleet, item) or (
            self.store.read()["sync"] and self.pull(item["repo"]) and has_merge(self.fleet, item))

    def pull(self, repo: str) -> bool:
        """Opt-in (`start --sync on`): fast-forward the local base branch, or leave it alone."""
        base, git = self.fleet.base(repo), self.fleet.git
        if base == "HEAD" or base.startswith("-"):
            return False
        try:
            if base.startswith("origin/"):
                return git(repo, "fetch", "-q", "origin", timeout=180).returncode == 0
            if git(repo, "symbolic-ref", "-q", "--short", "HEAD").stdout.strip() != base:
                return git(repo, "fetch", "-q", "origin", f"refs/heads/{base}:refs/heads/{base}", timeout=180).returncode == 0
            if git(repo, "status", "--porcelain").stdout.strip():
                return False
            return (git(repo, "fetch", "-q", "origin", f"refs/heads/{base}", timeout=180).returncode == 0
                    and git(repo, "merge", "-q", "--ff-only", "FETCH_HEAD").returncode == 0)
        except subprocess.TimeoutExpired:
            return False

    def check_delivery(self, item: dict) -> None:
        """A `deliver --later` request. No answer from GitHub is tried again; anything else is final."""
        asked = item["delivery"]
        try:
            said = deliver(self.store, self.fleet, item["id"], asked["pr"])["message"]
        except Refused as error:
            if error.code == "stale":
                return
            with self.store.edit() as doc:
                mine = find(doc, item["id"])
                if mine.get("delivery") != asked:
                    return
                state = "waiting" if error.code == "github" else "refused"
                if (state, error.message) != (asked["state"], asked["message"]):
                    mine["delivery"] = {**asked, "state": state, "message": error.message}
                    event(doc, f"not marked delivered: {error.message}", item["id"])
            return
        with self.store.edit() as doc:
            event(doc, said, item["id"])

    def refresh(self) -> None:
        for item in self.store.read()["items"]:
            try:
                if (item.get("delivery") or {}).get("state") == "waiting":
                    self.check_delivery(item)
                    item = find(self.store.read(), item["id"])
                seen = self.observe(item)
            except (Refused, manifest.ManifestError, subprocess.TimeoutExpired, OSError):
                continue          # one repo that cannot be read must not stop the others
            if seen:
                self.settle(item, seen)

    def settle(self, was: dict, seen: dict) -> None:
        with self.store.edit() as doc:
            item = find(doc, was["id"])
            if item["state"] != was["state"] or item["ticket"] != was["ticket"]:
                return            # someone skipped or retried it meanwhile: theirs wins
            state, reason = seen["state"], seen.get("reason")
            item.update({k: v for k, v in seen.items() if k not in ("state", "reason")})
            move(doc, item, state, reason)

    # -- what to do next --
    def choose(self, doc: dict, passed: set):
        if doc["plan"] and doc["plan"]["state"] == "requested":
            return "plan", None
        if doc["desired"] != "running":
            return None, None
        order = [i for i in doc["items"] if i["state"] in LIVE] + \
                [i for i in doc["items"] if i["state"] == "ready" and not waits_for(doc, i)]
        for item in order:            # finish what is started before starting more
            if item["id"] not in passed and not self.fleet.problems(item["repo"]):
                return "item", item
        return None, None

    def why_idle(self, doc: dict, waits: list) -> str | None:
        if doc["desired"] != "running":
            return None
        if waits:
            return waits[0]
        states = {i["state"] for i in doc["items"]}
        if states <= {"delivered", "skipped"}:
            return None
        if any(i["state"] in ("ready", *LIVE) and self.fleet.problems(i["repo"]) for i in doc["items"]):
            return "a repo needs setting up first: see setup"
        for state, text in (("merge", "waiting for you to merge"), ("blocked", "waiting for you: an item is blocked"),
                            ("proposed", "waiting for you to approve items")):
            if state in states:
                return text
        return "the merged work is not in the local base branch yet: pull it, or use start --sync on"

    def ticket(self, item: dict) -> dict:
        """Write the item's ticket. The build tier acts on it, so only an approved item gets here."""
        attempt = item["attempt"] + 1
        ticket = f"RM-{item['id'][2:]}" + (f"-{attempt}" if attempt > 1 else "")
        notes = item["spec"]
        if item.get("last_failure"):
            notes += f"\n\nAn earlier attempt ended: {item['last_failure']}"
        payload = json.dumps({"id": ticket, "title": item["title"], "notes": notes, "specced": True,
                              "roadmap": item["id"], "source": f"roadmap {item['id']}", "created": now()})
        with open(os.path.join(self.store.state, ".lock"), "a", encoding="utf-8") as lock:
            deadline = time.monotonic() + 60       # as `meute promote`: never under a run
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > deadline:
                        raise Refused("lock", FLEET_WAITS[11]) from None
                    time.sleep(1)
            known = [str(t.get("id")) for t in manifest.load_machine_tickets(self.root).get(item["repo"]) or []]
            if ticket not in known:
                done = subprocess.run([sys.executable, "-B", os.path.join(HERE, "manifest.py"), "add-ticket",
                                       self.manifest, item["repo"], payload], capture_output=True, text=True)
                if done.returncode:
                    raise Refused("ticket", results.clean(done.stderr, 300) or "the ticket was refused")
        with self.store.edit() as doc:
            mine = find(doc, item["id"])
            if mine["state"] == "ready":
                mine.update(ticket=ticket, attempt=attempt)
                move(doc, mine, "building")
            return dict(mine)

    def fire(self, step: dict, argv: list, env: dict | None = None):
        """One bin/run.sh. Returns (exit status, its log line, its last note)."""
        since = os.path.getsize(self.log) if os.path.exists(self.log) else 0
        write_atomic(os.path.join(self.store.state, "roadmap-driver.json"),
                     {"pid": os.getpid(), "start": start_time(os.getpid()), "step": {**step, "since": now()}})
        note = ""
        child = subprocess.Popen([os.path.join(self.root, "bin", "run.sh"), *argv, "--strict-exit",
                                  "--wait-lock", LOCK_WAIT, "--source", "manifest"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 errors="replace", start_new_session=True, env={**os.environ, **(env or {})})
        try:
            for line in child.stdout:
                print(line, end="", flush=True)
                if line.startswith("meute: skipping "):
                    note = line.partition(": skipping ")[2].partition(": ")[2].strip()
            status = child.wait()
        except BaseException:
            end_tree(child)
            raise
        finally:
            self.idle()
        return status, self.last_line("", None, since) if self.grew(since) else {}, results.clean(note, 200)

    def grew(self, since: int) -> bool:
        return os.path.exists(self.log) and os.path.getsize(self.log) > since

    def idle(self) -> None:
        write_atomic(os.path.join(self.store.state, "roadmap-driver.json"),
                     {"pid": os.getpid(), "start": start_time(os.getpid()), "step": None})

    def holding(self) -> bool:
        try:
            with open(os.path.join(self.store.state, "hold"), encoding="utf-8") as handle:
                return int(handle.readline().split("\t")[1]) > time.time()
        except (OSError, ValueError, IndexError):
            return False

    def run_item(self, item: dict):
        """One fire for one item. Returns (fleet wait, item wait), each None or its text."""
        if item["state"] == "ready":
            item = self.ticket(item)
            if item["state"] != "building":
                return None, None
        slot = self.fleet.slot_of(item["repo"], item["ticket"])
        if slot is None:
            self.settle(item, self.observe(item) or
                        {"state": "blocked", "reason": f"no task of {item['repo']} takes its ticket"})
            return None, None
        status, line, note = self.fire({"item": item["id"], "state": item["state"]}, [slot],
                                       {"MEUTE_ONLY_TICKET": f"{item['repo']}/{item['ticket']}"})
        if status in FLEET_WAITS:
            return note or self.detail(line) or FLEET_WAITS[status], None
        if status in ITEM_WAITS:
            return None, note or self.detail(line) or ITEM_WAITS[status]
        if status not in (0, 1):
            return "the runner failed: " + (self.detail(line) or f"exit {status}") + "; see its journal", None
        report = re.fullmatch(r"reports/(.+)\.md", line.get("report", ""))
        with self.store.edit() as doc:
            find(doc, item["id"])["report"] = report[1] if report else item["report"]
        seen = self.observe(item)
        if seen:
            self.settle(item, seen)
        elif not self.holding():       # a spent pool is not the item's failure
            self.failed(item, status, line)
        return None, None

    def failed(self, item: dict, status: int, line: dict) -> None:
        if status == 0 and item["state"] == "building":
            return self.settle(item, {"state": "blocked", "reason": "the build changed nothing: its report says why"})
        why = self.detail(line) or "the run failed"
        with self.store.edit() as doc:
            mine = find(doc, item["id"])
            if mine["state"] != item["state"]:
                return None
            mine["tries"] += 1
            if mine["tries"] >= TRIES.get(item["state"], 2):
                move(doc, mine, "blocked", f"{item['state']} failed {mine['tries']} times: {why}")
            else:
                event(doc, f"{item['state']} failed, trying again: {why}", item["id"])
        return None

    def run_plan(self, plan: dict) -> str | None:
        status, line, note = self.fire({"item": None, "state": "planning" if plan["kind"] == "plan" else "researching"},
                                       ["weekly", "--repo", plan["repo"], "--task", PLANS[plan["kind"]]])
        if status in FLEET_WAITS or status in ITEM_WAITS:
            return note or self.detail(line) or {**FLEET_WAITS, **ITEM_WAITS}[status]
        try:
            if status:
                raise Refused("plan", self.detail(line) or "the planning run failed")
            found = read_plan(os.path.join(self.root, line.get("report", "")))
            with self.store.edit() as doc:
                added = merge_items(doc, plan["repo"], found)
                doc["plan"] = {**plan, "state": "done", "at": now(),
                               "message": f"{len(added)} item(s) proposed; approve the ones you want"}
        except (Refused, OSError) as error:
            with self.store.edit() as doc:
                doc["plan"] = {**plan, "state": "failed", "at": now(),
                               "message": getattr(error, "message", "the planning report could not be read")}
        return None

    def run(self) -> int:
        """Work until there is nothing this driver can do without a human or more quota."""
        passed, waits = set(), []
        while True:
            self.fleet = Fleet(self.root, self.manifest)
            self.refresh()
            doc = self.store.read()
            kind, item = self.choose(doc, passed)
            stop = None
            if kind == "plan":
                stop = self.run_plan(doc["plan"])
            elif kind == "item":
                try:
                    stop, wait = self.run_item(item)
                except Refused as error:
                    stop, wait = None, error.message
                if wait:
                    passed.add(item["id"])
                    waits.append(f"{item['id']}: {wait}")
            if kind is None or stop:
                with self.store.edit() as doc:
                    doc["wait"] = stop or self.why_idle(doc, waits)
                    print("meute: roadmap: " + (doc["wait"] or doc["desired"]))
                return 0


def checks_of(rollup: list) -> str:
    said = {str(c.get("conclusion") or c.get("state") or "").upper() if c.get("status", "COMPLETED") == "COMPLETED"
            else "PENDING" for c in rollup if isinstance(c, dict)}
    if not said:
        return "none"
    if said & {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}:
        return "fail"
    return "pass" if said <= {"SUCCESS", "NEUTRAL", "SKIPPED"} else "pending"


def read_plan(path: str) -> list:
    """The items in a roadmap-plan report's last json block. A model wrote it: checked, never trusted."""
    with open(path, encoding="utf-8") as handle:
        blocks = re.findall(r"^```json\n(.*?)^```", handle.read(1 << 20), re.S | re.M)
    try:
        raw = json.loads(blocks[-1])["items"]
        found = [{"title": str(i["title"])[:TITLE_MAX], "spec": str(i["spec"])[:SPEC_MAX],
                  "after": [n for n in i.get("after", []) if isinstance(n, int)]} for i in raw]
    except (IndexError, ValueError, KeyError, TypeError, AttributeError):
        raise Refused("plan", "the planning report has no readable item list") from None
    if len(found) > MAX_PLANNED:
        raise Refused("plan", f"the planning report lists more than {MAX_PLANNED} items")
    return found


def end_tree(child) -> None:
    """End a run and all it started. `timeout` puts the engine in a group of its own, so a
    group signal would miss it: the descendants are walked."""
    pids = [child.pid, *descendants(child.pid)]
    for sig, wait in ((signal.SIGTERM, 20), (signal.SIGKILL, 5)):
        for pid in pids:
            with contextlib.suppress(OSError):
                os.kill(pid, sig)
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(wait)
            pids = [p for p in pids if p != child.pid and alive(p)]
            if not pids:
                return


def alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as handle:
            return handle.read().rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return False


def descendants(pid: int) -> list:
    parents = {}
    for name in os.listdir("/proc"):
        if name.isdigit():
            with contextlib.suppress(OSError, IndexError):
                with open(f"/proc/{name}/stat", encoding="utf-8", errors="replace") as handle:
                    parents.setdefault(int(handle.read().rpartition(")")[2].split()[1]), []).append(int(name))
    out, todo = [], [pid]
    while todo:
        found = parents.get(todo.pop(), [])
        out += found
        todo += found
    return out


def drive(store: Store, path: str) -> int:
    os.makedirs(store.state, exist_ok=True)
    with open(os.path.join(store.state, ".roadmap-driver"), "a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("meute: roadmap: a driver is already running")
            return 0

        def stop(_signum, _frame):
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, signal.SIG_IGN)
            raise Stopped
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, stop)
        driver = Driver(store, path)
        driver.idle()
        try:
            return driver.run()
        except Stopped:
            print("meute: roadmap: stopped")
            return 0
        finally:
            with contextlib.suppress(OSError):
                os.unlink(os.path.join(store.state, "roadmap-driver.json"))


# ------------------------------------------------------------------- cli ---
def show(doc: dict) -> None:
    c = doc["counts"]
    print(f"roadmap {doc['desired']}: {c['delivered']} of {len(doc['items'])} delivered"
          + (f", {c['skipped']} skipped" if c["skipped"] else ""))
    if doc["working_on"]:
        print(f"  working on  {doc['working_on']['item'] or 'the plan'} ({doc['working_on']['state']})")
    if doc["wait"]:
        print(f"  waiting     {doc['wait']}")
    if doc["plan"]:
        print(f"  plan        {doc['plan']['repo']}: {doc['plan']['message'] or doc['plan']['state']}")
    for entry in doc["setup"]:
        for problem in entry["problems"]:
            print(f"  setup       {problem}")
    if not doc["installed"]:
        print("  driver      not installed (meute roadmap install), or run it here: meute roadmap run")
    for item in doc["items"]:
        extra = f"  waits for {', '.join(item['waits_for'])}" if item["waits_for"] else ""
        print(f"  {item['id']:<6} {item['state']:<10} {item['repo']:<20} {item['title']}{extra}")
        if item["reason"]:
            print(f"         {item['reason']}")
        if item["delivery"]:
            asked = item["delivery"]
            print(f"         delivery by {asked['pr']}: {asked['message'] or 'not checked yet'}")
        if item["pr_url"] and item["state"] == "merge":
            print(f"         {item['pr_url']} checks={item['checks']}")


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="meute roadmap", description=__doc__.split("\n")[0])
    top.add_argument("--manifest", required=True, help=argparse.SUPPRESS)
    top.add_argument("--root", required=True, help=argparse.SUPPRESS)
    top.add_argument("--json", action="store_true", help="print one JSON object")
    verbs = top.add_subparsers(dest="verb")

    def verb(name, text):
        sub = verbs.add_parser(name, help=text, description=text)
        sub.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        return sub
    verb("status", "where every item stands (the default)")
    verb("start", "work through the approved items").add_argument(
        "--sync", choices=("on", "off"), help="fast-forward a clean local base branch after a merge (default off)")
    verb("pause", "finish the running step, then wait")
    verb("stop", "end the running step now")
    verb("run", "be the driver: work until something needs a human or more quota")
    verb("plan", "have an engine read the repo's roadmap and propose items").add_argument("repo")
    verb("discover", "have an engine research comparable products and propose new features").add_argument("repo")
    add = verb("add", "add one item")
    add.add_argument("repo")
    add.add_argument("--title", required=True)
    add.add_argument("--spec", required=True, help="what to build and how to tell it is done; - reads stdin")
    add.add_argument("--after", help="items it waits for: R-1,R-2")
    add.add_argument("--approve", action="store_true")
    load = verb("import", "add the open `- [ ]` items of a markdown file")
    load.add_argument("repo")
    load.add_argument("file")
    load.add_argument("--chain", action="store_true", help="each item waits for the one before it")
    approve = verb("approve", "let proposed items be built")
    approve.add_argument("ids", nargs="*")
    approve.add_argument("--all", action="store_true")
    approve.add_argument("--expect", help="refuse unless this is still the revision you read")
    edit = verb("edit", "change an item that has not started")
    edit.add_argument("id")
    for flag in ("--title", "--spec", "--after"):
        edit.add_argument(flag)
    for name, text in (("retry", "try a blocked item again"), ("skip", "leave an item out"),
                       ("restore", "propose a skipped item again")):
        verb(name, text).add_argument("id")
    given = verb("deliver", "mark an item delivered by a merged pull request, and delete its local draft branch")
    given.add_argument("id")
    given.add_argument("--pr", required=True, help="the merged pull request: its number or address")
    given.add_argument("--later", action="store_true",
                       help="only note the request; the driver asks GitHub (for a caller with no login)")
    return top


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    args.verb = args.verb or "status"
    store = Store(args.root)
    try:
        if args.verb == "run":
            return drive(store, args.manifest)
        fleet = Fleet(args.root, args.manifest)
        if args.verb == "status":
            doc = view(store, fleet)
            print(json.dumps(doc)) if args.json else show(doc)
            return 0
        if args.verb == "approve" and bool(args.ids) == args.all:
            raise Refused("invalid", "name the items to approve, or use --all", 2)
        for item_id in [*getattr(args, "ids", []), *([args.id] if hasattr(args, "id") else [])]:
            if not ID_RE.fullmatch(item_id):
                raise Refused("invalid", f"not an item id: {item_id[:20]!r}", 2)
        done = {"ok": True, **control(store, fleet, args)}
        print(json.dumps(done) if args.json else f"meute: roadmap: {done['message']}")
        return 0
    except (Refused, manifest.ManifestError, OSError) as error:
        refused = error if isinstance(error, Refused) else Refused("unreadable", str(error), 2)
        if args.json:
            print(json.dumps({"ok": False, "error": refused.code, "message": refused.message}))
        else:
            print(f"meute: roadmap: {refused.message}", file=sys.stderr)
        return refused.status


if __name__ == "__main__":
    sys.exit(main())
