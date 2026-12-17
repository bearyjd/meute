"""The web page's Run tab: plan, enqueue, execute, track.

Everything goes through meute's own commands, so the page cannot drift from
the CLI or slip past a gate:

  plan()     bin/meute plan --json                       (writes only state/plan-cache)
  enqueue()  bin/meute plan --enqueue --append --skip-invalid --only <p>... [-- <scan>]
  start()    one background `bin/meute drain daily|weekly --source staged|manifest`

`meute drain` (lib/drain.sh) is the loop: it calls run.sh unforced, so the
hold, the lock, the cursor, the community share, the tier-3 cap, the
self-budget and the quota floor all still apply, and it ends on a stop-class
exit status. This module starts it (daily, then weekly) and reads its exit
status, never the log text. The web source "plan" selects staged work only.
Source "manifest" runs configured repos (D1: exit statuses are the opt-in
--strict-exit ones).

Subprocesses start in their own session. The drain has no timeout. Stop sends SIGTERM to the drain
process only, never to its run.sh child, so the in-flight item finishes; a
server exit signals nothing. The scans (meute plan) do time out; a hung
scan's process group is killed and the call fails with a clear message.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import re
import threading
import time
import uuid

import runprogress as rp

DEFAULT_PLAN_TIMEOUT = 900  # seconds for `meute plan --json` and `--enqueue`; MEUTE_PLAN_TIMEOUT overrides
SOURCES = ("plan", "manifest")
# `meute drain` exit status -> why the run ended (run.sh's --strict-exit codes).
DRAIN_STOPS = {
    1: "stopped after repeated failed runs",
    2: "the drain was refused (bad arguments)",
    10: "skipped: the fleet is on hold",
    11: "skipped: the run or staged queue lock is busy",
    12: "skipped: the self-budget is spent",
    13: "skipped: the quota floor was reached",
    15: "skipped: the host is too loaded or low on disk",
    17: "the staged plan failed validation",
    18: "a managed run is holding the fleet",
}
# Stable names for the stop classes the page acts on; the wording above is for people.
DRAIN_STOP_CODES = {12: "weekly-budget"}
NEXT_SLOT_STATUSES = (0, 14)  # finished, or nothing eligible: go on to the weekly slot
RUN_OUTPUT = ".plan-web-run.log"  # under state/; matches the .gitignore'd state/.plan-*


def plan_timeout() -> float:
    """MEUTE_PLAN_TIMEOUT if it is a positive number, else the default."""
    try:
        value = float(os.environ.get("MEUTE_PLAN_TIMEOUT", ""))
    except ValueError:
        return DEFAULT_PLAN_TIMEOUT
    return value if value > 0 else DEFAULT_PLAN_TIMEOUT


class RunConflict(Exception):
    """The request conflicts with the fleet's state (paused, already running)."""


class RunnerFailed(Exception):
    """A meute command failed; the message is safe to show."""


def scope_prefix() -> list[str]:
    """The systemd-run prefix that puts a run.sh in a transient user scope, or
    [] when unavailable (lib/scope.sh). The caller names and stops the scope."""
    binary = os.environ.get("MEUTE_SYSTEMD_RUN", "systemd-run")
    if os.environ.get("MEUTE_SCOPE", "on") == "off" or shutil.which(binary) is None:
        return []
    prefix = [binary, "--user", "--scope", "--collect", "--quiet"]
    try:
        probe = subprocess.run(prefix + ["true"], stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return prefix if probe.returncode == 0 else []


def subprocess_runner(argv: list[str], cwd: str, out_path: str | None = None,
                      timeout: float | None = None, on_start=None) -> tuple[int, str]:
    """Run argv to completion. Returns (returncode, stdout).

    With timeout, a child still running after `timeout` seconds has its whole
    process group killed (find/jq grandchildren would hold the pipe open) and
    subprocess.TimeoutExpired is raised. With out_path, stdout and stderr go to
    that file and "" is returned: the child never writes into a pipe this
    process could close under it. out_path calls (the drain) never time out;
    on_start(pid) is called once such a child is running.
    """
    if out_path is None:
        proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, text=True, start_new_session=True)
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # start_new_session: pgid == pid
            except ProcessLookupError:
                pass
            proc.communicate()
            raise
        return proc.returncode, out
    prefix = scope_prefix()
    unit = f"meute-web-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    if prefix:
        prefix = prefix + [f"--unit={unit}"]
    with open(out_path, "ab") as out:
        child = subprocess.Popen(prefix + argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out,
                                 stderr=out, start_new_session=True)
    if on_start is not None:
        on_start(child.pid)
    rc = child.wait()
    if prefix:
        stop_scope(unit)
    return rc, ""


def stop_scope(unit: str) -> None:
    """Stop the scope a run.sh item ran in: a scope outlives its main process,
    so this is what kills the stragglers it left (P2.7). Errors are ignored:
    an empty scope is already gone."""
    try:
        subprocess.run([os.environ.get("MEUTE_SYSTEMCTL", "systemctl"), "--user", "stop",
                        f"{unit}.scope"], stdin=subprocess.DEVNULL, capture_output=True,
                       timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        pass


GH_REPOS_TTL = 300  # seconds a GitHub repo list is reused before gh is asked again
GH_REPOS_TIMEOUT = 150
VERIFY_BUDGET = 30  # seconds for all the origin checks of one enqueue; it bounds the count too
GH_MAX_JOBS = 2  # lookups running at once; a newer scan's waits for a slot
GH_RETRY_AFTER = 30  # seconds before a failed lookup is tried again
GIT_ORIGIN_BUDGET = 30  # seconds for all the origin lookups of one listing
REPO_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*/[A-Za-z0-9._-]+")
LOGIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}")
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


def _clean_paths(paths: object) -> list[str]:
    if not isinstance(paths, list) or not paths:
        raise ValueError("select at least one repository")
    clean: list[str] = []
    seen: set[str] = set()
    for path in paths:
        if not isinstance(path, str) or not os.path.isabs(path) \
                or any(c in path for c in "\n\r\0"):
            raise ValueError("paths must be absolute paths")
        if path not in seen:
            seen.add(path)
            clean.append(path)
    return clean


def _rejected(out: str, wanted: list[str]) -> list[dict]:
    """The CLI's `rejected<TAB>path<TAB>message` lines, matched to what was sent."""
    found = []
    for line in out.splitlines():
        if not line.startswith("rejected\t"):
            continue
        rest = line[len("rejected\t"):]
        for path in wanted:
            if rest.startswith(path + "\t"):
                found.append({"path": path, "reason": rest[len(path) + 1:]})
                break
    return found


class RunController:
    def __init__(self, root: str, runner=subprocess_runner, scan_dir: str | None = None,
                 clock=time.time, gh_account: str | None = None):
        if gh_account is not None and not LOGIN_RE.fullmatch(gh_account):
            raise ValueError("the GitHub account is not a GitHub login")
        self.gh_account = gh_account
        self._gh_cache: tuple | None = None  # (at, plan_at, repos, partial)
        self._gh_seq = 0  # the newest lookup; an older one finishes unseen
        self._gh_active = False  # whether the newest lookup is still running
        self._gh_for: object = None  # the plan scan that lookup is for
        self._gh_running = 0  # lookup threads alive, superseded ones included
        self._gh_error: tuple[str, object] | None = None  # (message, plan_at it is about)
        self._gh_failed: tuple[float, object] | None = None  # (when, plan_at)
        self._verify_slots = threading.BoundedSemaphore(2)
        self.root = root
        self.runner = runner
        self.scan_dir = scan_dir
        self.clock = clock
        self.state_dir = os.path.join(root, "state")
        self.log_path = os.path.join(self.state_dir, "log")
        self.queue_path = os.path.join(self.state_dir, "plan-queue.json")
        self.meute = os.path.join(root, "bin", "meute")
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self._state = "idle"
        self._enqueuing = False
        self._planning = False
        self._plan_result: dict | None = None
        self._plan_at: float | None = None
        self._plan_error: str | None = None
        self._drain_pid: int | None = None
        self._current: dict | None = None
        self._stopped_reason: str | None = None
        self._stopped_code: str | None = None
        self._enqueued_at: int | None = None

    # ------------------------------------------------------------ plan ---
    def _call(self, argv: list[str], timeout: float, what: str) -> tuple[int, str]:
        """Run a scan with a timeout; a hang becomes a RunnerFailed (-> 502)."""
        try:
            return self.runner(argv, self.root, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RunnerFailed(f"{what} timed out after {timeout}s") from None

    def plan_start(self) -> dict:
        """Start a scan in a thread and return at once; one at a time (a
        second start while one runs is a no-op)."""
        with self._lock:
            if not self._planning:
                self._planning = True
                threading.Thread(target=self._plan_job, daemon=True).start()
        return self.plan_state()

    def plan_state(self) -> dict:
        """The last scan's result (memory only) with its age, and whether a
        scan is running now. A failed scan keeps the last good result."""
        with self._lock:
            at = self._plan_at
            return {"scanning": self._planning,
                    "age": None if at is None else max(int(self.clock() - at), 0),
                    "error": self._plan_error, "plan": self._plan_result}

    def _plan_job(self) -> None:
        try:
            result, error = self._plan(), None
        except RunnerFailed as e:
            result, error = None, str(e)
        except Exception as e:  # a thread must never die without clearing the flag
            result, error = None, f"plan scan crashed: {e}"
        with self._lock:
            if result is not None:
                self._plan_result, self._plan_at = result, self.clock()
            self._plan_error = error
            self._planning = False

    def _plan(self) -> dict:
        argv = [self.meute, "plan", "--json"] + (["--", self.scan_dir] if self.scan_dir else [])
        rc, out = self._call(argv, plan_timeout(), "meute plan --json")
        if rc != 0:
            raise RunnerFailed(f"meute plan --json failed (exit {rc})")
        try:
            data = json.loads(out)
        except ValueError:
            raise RunnerFailed("meute plan --json printed invalid JSON") from None
        if not isinstance(data, dict) or not isinstance(data.get("items"), list) \
                or not isinstance(data.get("scan"), str):
            raise RunnerFailed("meute plan --json printed an unexpected shape")
        return data

    # -------------------------------------------------------- projects ---
    def projects(self) -> dict:
        """GitHub repositories of the pinned account, each with the local
        checkouts (from the last plan scan) whose origin is that repository.
        Read-only, and it never waits: a stale or missing list starts one
        background lookup and `loading` is true until it ends. Without a pinned
        account nothing is listed: the login `gh` has active is never used,
        because it changes under a running server."""
        if self.gh_account is None:
            return {"enabled": False, "account": None, "loading": False, "repos": [],
                    "partial": [], "error": None}
        with self._lock:
            cache, plan_at = self._gh_cache, self._plan_at
            fresh = cache is not None and cache[1] == plan_at \
                and self.clock() - cache[0] <= GH_REPOS_TTL
            failed = self._gh_failed  # a failure belongs to the scan it ran for
            backoff = failed is not None and failed[1] == plan_at \
                and self.clock() - failed[0] < GH_RETRY_AFTER
            # A lookup for an older scan does not hold the slot: the newest one wins.
            need = not fresh and not backoff and not (self._gh_active and self._gh_for == plan_at)
            if need and self._gh_running < GH_MAX_JOBS:
                self._gh_seq += 1
                seq = self._gh_seq
                try:
                    threading.Thread(target=self._gh_job, args=(plan_at, self._plan_paths(), seq),
                                     daemon=True).start()
                except RuntimeError:  # no thread to be had: say so, and try again later
                    self._gh_error = ("could not start the GitHub lookup", plan_at)
                    self._gh_failed = (self.clock(), plan_at)
                    self._gh_active, need = False, False
                else:
                    self._gh_running += 1
                    self._gh_active, self._gh_for, need = True, plan_at, False
            loading = self._gh_active or need  # `need` left over: waiting for a free slot
            error = self._gh_error[0] if self._gh_error and self._gh_error[1] == plan_at else None
        repos, partial = [], []
        if cache is not None:
            _, cached_plan, repos, partial = cache
            if cached_plan != plan_at:  # checkouts may have changed since this was built
                repos = [{**r, "paths": []} for r in repos]
        return {"enabled": True, "account": self.gh_account, "loading": loading, "repos": repos,
                "partial": partial, "error": None if loading else error}

    def _verified(self, wanted: list[str], github: dict) -> list[str]:
        """`wanted` with every GitHub-ticked path replaced by its real path, after
        checking that checkout still fetches from the repository its row named.
        The list shown may be stale, and the real path is the one staged, so a
        symlink moved after this check cannot redirect it."""
        if not self._verify_slots.acquire(blocking=False):
            raise RunConflict("another selection is being verified; try again in a moment")
        try:
            deadline = time.monotonic() + VERIFY_BUDGET
            real = {}
            for path, name in github.items():
                canon = os.path.realpath(path) if path in wanted else ""
                left = deadline - time.monotonic()
                if left <= 0:
                    raise ValueError(f"verifying {len(github)} selections took too long; "
                                     "select fewer, or try again")
                if (not canon or not os.path.isabs(canon) or any(c in canon for c in "\n\r\0")
                        or not isinstance(name, str)
                        or self._origin_repo(canon, min(5, left)) != name.lower()):
                    raise ValueError(f"{path} is not a checkout of {name} (any more); "
                                     "reload the list")
                real[path] = canon
            return list(dict.fromkeys(real.get(p, p) for p in wanted))
        finally:
            self._verify_slots.release()

    def _origin_repo(self, path: str, timeout: float = 5) -> str | None:
        """owner/repo the checkout at path fetches from right now, or None."""
        try:
            rc1, stored = self.runner(git_origin_argv(path), self.root, timeout=timeout)
            rc2, effective = self.runner(git_fetch_url_argv(path), self.root, timeout=timeout)
        except Exception:
            return None
        return checkout_repo(stored, effective) if rc1 == 0 and rc2 == 0 else None

    def _plan_paths(self) -> list[str]:
        items = (self._plan_result or {}).get("items", [])
        paths = [i.get("path") for i in items if isinstance(i, dict)]
        return list(dict.fromkeys(p for p in paths if isinstance(p, str)))

    def _gh_job(self, plan_at, paths: list[str], seq: int | None = None) -> None:
        seq = self._gh_seq if seq is None else seq
        data, repos, partial, error = None, [], [], None
        try:
            argv = [sys.executable, os.path.join(self.root, "lib", "gh_repos.py"), "list",
                    "--account", self.gh_account]
            rc, out = self._call(argv, GH_REPOS_TIMEOUT, "listing GitHub repositories")
            data = json.loads(out) if rc == 0 else None
            rows = data.get("repos") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                data = None
                error = ("could not list GitHub repositories: check `gh auth status` lists "
                         f"{self.gh_account}")
            else:
                origins: dict[str, list[str]] = {}
                deadline = time.monotonic() + GIT_ORIGIN_BUDGET
                for path in paths:
                    if time.monotonic() >= deadline:
                        error = "some local checkouts were not matched (git was too slow)"
                        break
                    if self._plan_at != plan_at:  # a newer scan: this lookup is already stale
                        break
                    name = self._origin_repo(path, min(5, max(deadline - time.monotonic(), 0.1)))
                    if name:
                        origins.setdefault(name, []).append(path)
                repos = [{"name": r["name"], "private": bool(r.get("private")),
                          "paths": origins.get(r["name"].lower(), [])}
                         for r in rows if isinstance(r, dict) and isinstance(r.get("name"), str)]
                extra = data.get("partial")
                partial = [str(x) for x in extra][:20] if isinstance(extra, list) else []
        except Exception:  # whatever went wrong, the flag below must clear
            data, error = None, ("could not list GitHub repositories: check `gh auth status` "
                                 f"lists {self.gh_account}")
        with self._lock:
            self._gh_running -= 1
            if seq != self._gh_seq:  # a newer lookup started meanwhile: this one is discarded
                return
            if data is not None:
                self._gh_cache = (self.clock(), plan_at, repos, partial)
            self._gh_error = (error, plan_at) if error else None
            self._gh_failed = (self.clock(), plan_at) if data is None else None
            self._gh_active = False

    def enqueue(self, paths: list[str], github: dict | None = None) -> dict:
        wanted = _clean_paths(paths)
        with self._lock:  # refuse before any git work if staging cannot happen now
            if self._state != "idle" or self._enqueuing:
                raise RunConflict("a run is in progress; stop it before staging again")
        if github:
            wanted = self._verified(wanted, github)
        with self._lock:
            if self._state != "idle" or self._enqueuing:
                raise RunConflict("a run is in progress; stop it before staging again")
            self._enqueuing = True
        try:
            return self._enqueue(wanted)
        finally:
            with self._lock:
                self._enqueuing = False

    def _enqueue(self, wanted: list[str]) -> dict:
        # The CLI checks each named path itself, without walking the tree, so
        # there is no plan --json scan first. --append (decision D3) adds to a
        # queue a CLI run staged rather than throwing its unattempted work
        # away; --skip-invalid stages the good paths and names the rest.
        argv = [self.meute, "plan", "--enqueue", "--append", "--skip-invalid"]
        for path in wanted:
            argv += ["--only", path]
        if self.scan_dir:
            argv += ["--", self.scan_dir]
        entries, archived, _ = rp.load_queue(self.state_dir)
        before = 0 if archived else len(entries)
        started = int(self.clock())
        rc, out = self._call(argv, plan_timeout(), "meute plan --enqueue")
        rejected = _rejected(out, wanted)
        if rc not in (0, 3):
            if rejected and len(rejected) == len(wanted):
                raise ValueError(rejected[0]["reason"])
            return {"ok": False, "message": f"meute plan --enqueue failed (exit {rc})",
                    "staged": 0, "rejected": rejected}
        staged = max(len(rp.load_queue(self.state_dir)[0]) - before, 0)
        with self._lock:
            self._enqueued_at = started
            self._stopped_reason = self._stopped_code = None
        good = len(wanted) - len(rejected)
        message = (f"staged {staged} item(s) across {good} repositor"
                   f"{'y' if good == 1 else 'ies'}")
        if rejected:
            message += f"; skipped {len(rejected)}: " + "; ".join(r["reason"] for r in rejected)
        return {"ok": True, "staged": staged, "message": message, "rejected": rejected}

    # ------------------------------------------------------------- run ---
    def start(self, source: str = "plan") -> dict:
        if source not in SOURCES:
            raise ValueError(f"source must be one of: {', '.join(SOURCES)}")
        with self._lock:
            if self._state != "idle" or self._enqueuing:
                raise RunConflict("a run is already in progress")
            paused = rp.hold_reason(self.state_dir, self.clock())
            if paused:
                raise RunConflict(paused)
            if source == "plan" and not os.path.isfile(self.queue_path):
                raise ValueError("nothing is staged: enqueue repositories first")
            self._state, self._current, self._stopped_reason = "running", None, None
            self._stopped_code = None
            self._stopping.clear()
            self._thread = threading.Thread(target=self._loop, args=(source,),
                                            name="meute-run", daemon=True)
            self._thread.start()
        return self.status()

    def stop(self) -> None:
        with self._lock:
            if self._state == "running":
                self._state = "stopping"
                self._stopping.set()
                if self._drain_pid is not None:
                    self._signal_drain(self._drain_pid)

    @staticmethod
    def _signal_drain(pid: int) -> None:
        """SIGTERM the drain only: its run.sh child is left to finish the item."""
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass  # gone already, or the pid now belongs to another user's process

    def join(self, timeout: float | None = None) -> None:
        """Wait for the loop to end (tests, and a clean shutdown if wanted)."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _loop(self, source: str) -> None:
        try:
            reason = self._drive(source)
        except RunnerFailed as e:
            reason = str(e)
        except Exception as e:  # keep the controller usable; details go to the log
            sys.stderr.write(f"runctl: run loop failed: {e!r}\n")
            reason = "the run loop failed; see the server log"
        with self._lock:
            self._state, self._current, self._drain_pid = "idle", None, None
            self._stopped_reason = reason

    def _drive(self, source: str) -> str:
        """Start `meute drain` for each slot; the exit status says why it ended."""
        for slot in ("daily", "weekly"):
            with self._lock:
                if self._stopping.is_set():
                    return "stopped"
                self._current = {"repo": source, "task": "drain", "slot": slot}
            rc = self._run_drain(slot, source)
            if self._stopping.is_set():
                return "stopped"
            if rc not in NEXT_SLOT_STATUSES:
                with self._lock:
                    self._stopped_code = DRAIN_STOP_CODES.get(rc)
                return DRAIN_STOPS.get(rc, f"stopped: drain exited {rc}")
        return "drain finished"

    def _run_drain(self, slot: str, source: str) -> int:
        out = os.path.join(self.state_dir, RUN_OUTPUT)
        if slot == "daily" and os.path.exists(out):
            open(out, "wb").close()  # P1.3: one drain's output per run, not forever
        argv = [self.meute, "drain", slot, "--source", "staged" if source == "plan" else source]
        try:
            rc, _ = self.runner(argv, self.root, out_path=out, on_start=self._drain_started)
        finally:
            with self._lock:  # the pid is dead: never signal it (or a reuse of it) again
                self._drain_pid = None
        return rc

    def _drain_started(self, pid: int) -> None:
        with self._lock:
            self._drain_pid = pid
            if self._stopping.is_set():  # Stop landed before the pid was known
                self._signal_drain(pid)

    # ---------------------------------------------------------- status ---
    def status(self) -> dict:
        with self._lock:
            state, current = self._state, self._current
            reason, enqueued_at = self._stopped_reason, self._enqueued_at
            code = self._stopped_code
        entries, archived, mtime = rp.load_queue(self.state_dir)
        if archived and enqueued_at is None:
            # An old finished plan from before this page was opened: not progress
            # worth showing (it would read "0 / N" with nothing done by us).
            entries, archived = [], False
        since = enqueued_at if enqueued_at is not None else (int(mtime) if mtime else None)
        done, recent = rp.progress(entries, rp.read_log(self.log_path), since)
        total = len(entries)
        done = min(done, total)
        return {"state": state, "current": dict(current) if current else None,
                "total": total, "done": done,
                "remaining": 0 if archived else total - done,
                "stopped_reason": reason, "stopped_code": code, "recent": recent}
