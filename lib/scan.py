#!/usr/bin/env python3
"""`meute scan`: every open issue and pull request in scope, without a model.

Scope is every repository the account owns, reaches through an organisation or
collaborates on, narrowed by the manifest's `scan:` patterns. GitHub is only
ever read, through the same gh wrapper and account pin as lib/gh_triage.py.
Every command line is built from constants, integers, names matched against a
strict pattern and gh's own cursors; third-party text reaches neither a command
line nor, unfiltered, the state or the terminal.

What is new since last time is kept in state/scan.json. An item is called closed
only when its repository was read completely and a lookup by its number says it
is gone, and an item number is never forgotten, so a read that failed, was rate
limited or stopped short cannot lose an item or mark it new twice.

Usage:
    scan.py run --state-dir DIR --config JSON --out DIR [--new] [--json] [--notify]
    scan.py clear --state-dir DIR --acks FILE
    scan.py pending|delivered --state-dir DIR --config JSON
    scan.py drop --state-dir DIR --config JSON --owner FILE [--started-with LOGIN]
    scan.py health --state-dir DIR

`--config` is what `manifest.py scan` prints. `run` writes <out>/text (what
lib/scan.sh prints) and <out>/ack.json (the marks to clear once that text has
reached a terminal). Exit 0 scanned, 1 failed, 3 failed with a state that must
not be touched. The caller holds state/scan.lock around every command.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import secrets
import sys
import tempfile
import time
from collections import deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from fnmatch import fnmatchcase
from pathlib import Path

from gh_triage import OWNER_RE, REPO_RE, Fatal, Gh, GhError, one_line

STATE_NAME = "scan.json"
COOLDOWN_NAME = "scan-cooldown"   # epoch before which GitHub is not asked again
COOLDOWN_DEFAULT, COOLDOWN_MAX = 300, 7200
VERSION = 1
BUDGET = 600

SOURCE_PAGES = 50                   # of 100 repositories, per listing source
COUNTS_BATCH = 50
ISSUE_PAGE, PR_PAGE, MIN_PAGE = 100, 50, 10
ISSUE_CAP, PR_CAP = 2000, 1000      # open items read per repository
# One items query: a pull request node costs GitHub about four issue nodes, and
# two repositories at 100 pull requests each answered 504.
WEIGHT_LIMIT, UNIT_LIMIT, PR_WEIGHT = 200, 20, 4
RESERVE = 1000                      # GraphQL points left for everything else
# Items no longer returned, looked up by number before they are called closed.
CONFIRM_CAP, CONFIRM_BATCH = 200, 50   # per scan; per query
FAILURES_IN_A_ROW, FAILURES_IN_ALL = 3, 30

CUTOFF_MARGIN = 300                 # absorbs ordering jitter at a cutoff
CLOSED_KEPT = 14 * 86400
UNREAD_LIMIT = 86400                # health: unread for longer than this

# Logins as GitHub writes them; anything else prints as "?".
AUTHOR_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}(\[bot\])?")
CURSOR_RE = re.compile(r"[A-Za-z0-9+/_-]+={0,2}")
# Matched only against GitHub's and gh's own messages, never against data.
RATE_TEXT = re.compile(r"api rate limit|secondary rate limit|abuse detection", re.I)
RATE_TYPES = ("RATE_LIMITED", "RATE_LIMIT")
GAVE_UP = "something went wrong while executing your query"
TOO_LARGE = "RESOURCE_LIMITS_EXCEEDED"
HTTP_RE = re.compile(r"\bHTTP (\d{3})\b")

STATE_NODE = ("{... on Issue{state repository{databaseId}} "
              "... on PullRequest{state repository{databaseId}}}")
ISSUE_NODE = "number title createdAt updatedAt author{__typename login}"
PR_NODE = (ISSUE_NODE + " isDraft reviewDecision "
           "reviewRequests(first:10){pageInfo{hasNextPage} nodes{requestedReviewer{__typename ... on User{login}}}} "
           "latestOpinionatedReviews(first:10){pageInfo{hasNextPage} nodes{state}} "
           "commits(last:1){nodes{commit{statusCheckRollup{state}}}}")
# A failure under one of these loses that field alone, not the item.
SUBFIELDS = ("commits", "reviewRequests", "latestOpinionatedReviews")
CHECKS = {"SUCCESS": "passing", "FAILURE": "failing", "ERROR": "failing", "PENDING": "pending",
          "EXPECTED": "pending"}
DECISIONS = ("APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED")

# Left out because the manifest or GitHub says so, not because a read failed.
BY_CHOICE = ("archived", "disabled", "excluded", "not-included")
SECTIONS = (("new", "New"), ("activity", "Activity"), ("closed", "No longer open"),
            ("open", "Open, unchanged"))
WHO = {"other": 0, "bot": 1, "us": 2}
FIXED = (
    "Only repositories this token can see are covered.",
    "An organisation that restricts this token (OAuth app policy, SAML SSO, fine-grained "
    "token) may not appear at all.",
    "Issues and PRs you opened in other people's repositories are not covered.",
)
REPO_KEYS = frozenset({"name", "private", "fork", "cutoff", "baselined", "read_at", "tried_at",
                       "unread_since", "problem", "out_of_scope", "items", "done"})
ITEM_KEYS = frozenset({"kind", "title", "author", "who", "created", "updated", "draft", "review",
                       "requested", "checks", "found", "seen_at", "rev", "new", "changes",
                       "closed_at"})
# A queued notification: only what a count and its filters need.
QUEUED_KEYS = frozenset({"repo", "number", "kind", "author"})


class Refused(Exception):
    """A state that must neither be used nor overwritten."""


def now_epoch() -> int:
    return int(os.environ.get("MEUTE_NOW") or time.time())


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch_of(text) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when.timestamp() if when.tzinfo else None


def is_count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


def nodes_of(connection) -> list | None:
    nodes = mapping(connection).get("nodes")
    return nodes if isinstance(nodes, list) else None


def url_of(name: str, kind: str, number: int) -> str:
    """Built here from checked parts, never taken from a response."""
    return f"https://github.com/{name}/{'pull' if kind == 'pr' else 'issues'}/{int(number)}"


def plural(count: int, word: str, many: str = "") -> str:
    return f"{count} {word if count == 1 else many or word + 's'}"


# ------------------------------------------------------------------ state ---

def unreadable(why: str) -> Refused:
    return Refused(f"state/{STATE_NAME} cannot be read ({why}); it is left as it is: "
                   f"move state/{STATE_NAME} aside to start a new baseline")


def well_formed(state) -> bool:
    if not isinstance(state, dict) or state.get("version") != VERSION:
        return False
    shapes = (("account", str), ("baseline_at", str), ("sources", dict), ("repos", dict),
              ("queued", list), ("seq", int))
    if not all(isinstance(state.get(key), kind) for key, kind in shapes):
        return False
    # Item revisions are counts and are taken from seq: a negative one would be
    # saved into an item, and the next scan would refuse its own ledger.
    if not is_count(state["seq"]):
        return False
    # Times a new repository's cutoff is copied from: one bad value would be
    # saved into a cutoff, and the next scan would refuse its own ledger.
    if epoch_of(state["baseline_at"]) is None or not all(
            isinstance(source, str) and epoch_of(when) is not None
            for source, when in state["sources"].items()):
        return False
    if "limited" in state and not limited_well_formed(state["limited"], state["baseline_at"]):
        return False
    excluded = state.get("excluded_at", {})
    if not isinstance(excluded, dict) or not all(
            repo_key_well_formed(key) and epoch_of(when) is not None
            and epoch_of(when) >= epoch_of(state["baseline_at"])
            for key, when in excluded.items()):
        return False
    for repo in state["repos"].values():
        if not (isinstance(repo, dict) and REPO_KEYS <= set(repo)
                and isinstance(repo["name"], str) and isinstance(repo["items"], dict)
                and isinstance(repo["done"], list)
                and all(is_number(number) for number in repo["done"])
                and all(isinstance(repo[key], bool) for key in ("private", "fork", "baselined"))
                and all(repo[key] is None or isinstance(repo[key], str)
                        for key in ("read_at", "tried_at", "unread_since", "problem",
                                    "out_of_scope"))):
            return False
        if not (str(repo["cutoff"]).strip() and epoch_of(repo["cutoff"]) is not None):
            return False
        for number, item in repo["items"].items():
            # The key as str(int) writes it: "007" would be a second #7.
            if not (isinstance(number, str) and number.isdecimal() and number.isascii()
                    and number == str(int(number)) and is_number(int(number))
                    and isinstance(item, dict) and ITEM_KEYS <= set(item)
                    and item_well_formed(item)):
                return False
            # Revisions come from seq: with seq below an item's revision, a later
            # change to that same item could be given a revision a print of it
            # already carries, and clearing that old print would clear the mark
            # the later change set. (clear matches repository and number too, so
            # another item's revision is no risk.)
            if item["rev"] > state["seq"]:
                return False
    return all(isinstance(row, dict) and QUEUED_KEYS <= set(row) and row_well_formed(row)
               for row in state["queued"])


MAX_REPO_ID = 2 ** 53


def repo_key_well_formed(key) -> bool:
    """A REST repository id as list_repositories keys it: canonical decimal text."""
    return (isinstance(key, str) and key.isascii() and key.isdecimal() and key[0] != "0"
            and int(key) < MAX_REPO_ID)


def limited_well_formed(limited, baseline_at) -> bool:
    """The record of a token that lists only what it was granted (note_limited):
    counting from no earlier than the baseline, and a sorted set of canonical ids."""
    if not (isinstance(limited, dict) and set(limited) == {"since", "listed"}):
        return False
    since, listed = epoch_of(limited["since"]), limited["listed"]
    return (since is not None and since >= epoch_of(baseline_at)
            and isinstance(listed, list) and all(repo_key_well_formed(key) for key in listed)
            and listed == sorted(set(listed), key=int))


def item_well_formed(item: dict) -> bool:
    """What every later read of an item takes for granted: a bad ledger is
    refused when it is loaded, not found out half way through a save."""
    if not all(isinstance(item[key], str) for key in ("kind", "title", "author", "who")):
        return False
    if item["kind"] not in ("issue", "pr") or item["who"] not in WHO:
        return False
    if epoch_of(item["created"]) is None or epoch_of(item["updated"]) is None:
        return False
    closed = item["closed_at"]
    if closed is not None and epoch_of(closed) is None:
        return False
    if epoch_of(item["found"]) is None or epoch_of(item["seen_at"]) is None:
        return False
    if not (isinstance(item["draft"], bool) and isinstance(item["new"], bool)
            and isinstance(item["review"], str) and isinstance(item["checks"], str)
            and item["requested"] in (True, False, None)):
        return False
    if "looked" in item and not isinstance(item["looked"], str):
        return False
    changes = item["changes"]
    return (isinstance(changes, list) and all(isinstance(change, str) for change in changes)
            and is_count(item["rev"]))


def is_number(value) -> bool:
    """An issue or pull request number: GitHub's start at 1."""
    return is_count(value) and value > 0


def row_well_formed(row: dict) -> bool:
    return (isinstance(row["repo"], str) and is_number(row["number"])
            and row["kind"] in ("issue", "pr") and isinstance(row["author"], str))


def upgraded(state):
    """A ledger from before notifications became counts only. Its `outbox` may
    hold items queued to be named one by one: it is dropped unsent, with the
    settings it was bound to, and nothing else changes."""
    if isinstance(state, dict) and "queued" not in state and isinstance(state.get("outbox"), list):
        state = {key: value for key, value in state.items() if key not in ("outbox", "bound")}
        state["queued"] = []
    return state


def load(state_dir: Path) -> dict | None:
    try:
        raw = (state_dir / STATE_NAME).read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise unreadable(str(exc.strerror)) from exc
    try:
        state = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise unreadable("it is not JSON") from exc
    state = upgraded(state)
    if not well_formed(state):
        raise unreadable("it is not a state file of this version")
    return state


def save(state_dir: Path, state: dict) -> None:
    """Replace the state whole: an interrupted write leaves the old file."""
    handle, temporary = tempfile.mkstemp(dir=state_dir, prefix=f".{STATE_NAME}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(state, out, separators=(",", ":"))
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, state_dir / STATE_NAME)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    directory = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def cooling_until(state_dir: Path) -> float:
    try:
        return float((state_dir / COOLDOWN_NAME).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0.0


def remember_cooldown(state_dir: Path, until: float) -> None:
    """Best effort: a missing cooldown only costs one more refused request."""
    with contextlib.suppress(OSError):
        if until > now_epoch():
            (state_dir / COOLDOWN_NAME).write_text(f"{int(until)}\n", encoding="utf-8")
        else:
            (state_dir / COOLDOWN_NAME).unlink(missing_ok=True)


def clear_temporaries(state_dir: Path) -> None:
    """What a killed writer left. Safe under the lock: no writer is live."""
    for path in state_dir.glob(f".{STATE_NAME}.*"):
        with contextlib.suppress(OSError):
            path.unlink()


# ------------------------------------------------------------ GitHub calls ---

def decoded(raw: str):
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return None


def first_line(text: str) -> str:
    lines = text.strip().splitlines()
    return one_line(lines[0]) if lines else ""


def parse_response(raw: str) -> tuple[int, dict, str]:
    """(status, {lower-cased header: value}, body) of `gh api -i` output."""
    head, _, body = raw.replace("\r\n", "\n").partition("\n\n")
    lines = head.split("\n")
    status = re.match(r"HTTP/\S+ (\d{3})", lines[0])
    if not status:
        return 0, {}, ""
    headers = {}
    for line in lines[1:]:
        name, colon, value = line.partition(":")
        if colon:
            headers[name.strip().lower()] = value.strip()
    return int(status.group(1)), headers, body


def throttled(status: int, headers: dict) -> bool:
    """Whether GitHub refused for rate, whatever its message says."""
    return status == 429 or (status == 403 and (
        "retry-after" in headers or headers.get("x-ratelimit-remaining") == "0"))


def http_said(diagnostics: str) -> int:
    found = HTTP_RE.search(diagnostics)
    return int(found.group(1)) if found else 0


def alias_of(error: dict) -> str:
    path = error.get("path")
    return path[0] if isinstance(path, list) and path and isinstance(path[0], str) else ""


def is_too_large(error: dict) -> bool:
    return (TOO_LARGE in (error.get("type"), mapping(error.get("extensions")).get("code"))
            or GAVE_UP in str(error.get("message") or "").lower())


class Reply:
    """One GraphQL call's answer. `failed` says why the call as a whole did not."""

    def __init__(self, data=None, errors=(), failed="", split=False):
        self.data = data or {}
        self.errors = list(errors)
        self.failed = failed
        self.split = split          # worth asking again in smaller pieces
        self.remaining = None
        self.sent = False           # gh was started for it, whatever it answered

    def outside(self, size: int) -> list:
        """Errors that no alias of a `size`-alias call owns."""
        aliases = {f"r{index}" for index in range(size)}
        return [error for error in self.errors if alias_of(error) not in aliases]

    def under(self, alias: str) -> list:
        return [error for error in self.errors if alias_of(error) == alias]

    def call_problem(self, size: int) -> str:
        """Why no alias of this call can be trusted as complete, or ""."""
        if self.failed:
            return self.failed
        outside = self.outside(size)
        if outside:
            return one_line(outside[0].get("message")) or "GitHub returned an error"
        return ""

    def too_large(self, size: int) -> set:
        """The positions to ask again in smaller pieces."""
        if not self.split:
            return set()
        named = {index for index in range(size)
                 if any(is_too_large(error) for error in self.under(f"r{index}"))}
        if not named or any(is_too_large(error) for error in self.outside(size)):
            return set(range(size))
        return named


class Api:
    """Every GitHub call of one scan, and the limits that end them."""

    def __init__(self, gh: Gh, budget: float):
        self.gh = gh
        self.budget = budget
        self.stopped = ""           # why no further call is made
        self.failures = 0
        self.streak = 0
        self.reset = ""             # when GitHub says the GraphQL points return
        self.cooldown = 0.0         # epoch before which a later scan must not ask
        self.withheld: set = set()  # organisations a single sign-on header named

    @property
    def dispatched(self) -> int:
        """gh processes started, whatever they answered. Counted by Gh.call, the
        last to check the deadline before it starts one."""
        return self.gh.started

    def stop(self, why: str) -> None:
        self.stopped = self.stopped or why

    def throttle(self, headers: dict) -> None:
        """Stop for a rate limit, and remember until when GitHub said to wait."""
        now = now_epoch()
        until = None
        after = headers.get("retry-after", "")
        if after.isdigit():
            until = now + int(after)
        elif after:
            with contextlib.suppress(TypeError, ValueError):
                until = parsedate_to_datetime(after).timestamp()
        if until is None and headers.get("x-ratelimit-reset", "").isdigit():
            until = int(headers["x-ratelimit-reset"])
        if until is None:
            until = epoch_of(self.reset)
        if until is None or until <= now:
            until = now + COOLDOWN_DEFAULT
        self.cooldown = max(self.cooldown, min(until, now + COOLDOWN_MAX))
        self.stop(self.rate_limit())

    def rate_limit(self) -> str:
        return "rate limit" + (f" (resets at {self.reset})" if self.reset else "")

    def call(self, *args: str) -> tuple[int, str, str]:
        spent = f"time budget ({self.budget:g} s) spent"
        if not self.stopped and time.monotonic() >= self.gh.deadline:
            self.stop(spent)
        if self.stopped:
            raise GhError(self.stopped)
        try:
            return self.gh.call("api", *args)
        except GhError:
            if time.monotonic() < self.gh.deadline:
                raise
            self.stop(spent)
            raise GhError(spent) from None

    def identify(self, account: str | None) -> str:
        """The login the held token authenticates as. The first request, read
        like every other REST call: its status and headers decide a rate limit
        and how long to wait. Another login than the pinned one is Refused, so
        nothing queued is sent under a credential that has changed hands."""
        try:
            _, body = self.get("user", [])
        except GhError as exc:
            raise Fatal(f"gh could not identify the authenticated user: {exc}") from exc
        login = mapping(body).get("login")
        if not isinstance(login, str) or not OWNER_RE.fullmatch(login):
            raise Fatal("gh returned no usable login")
        if account is not None and login.casefold() != account.casefold():
            raise Refused(f"account {account} is pinned, but its token authenticates as {login}; "
                          "nothing was read or sent")
        return login

    def note_withheld(self, headers: dict) -> None:
        said = headers.get("x-github-sso", "")
        if said.startswith("partial-results"):
            self.withheld |= set(re.findall(r"\d+", said)) or {""}

    def rest(self, path: str, fields: list) -> tuple[dict, list]:
        """(headers, rows) of one GET; GhError with the reason otherwise."""
        headers, body = self.get(path, fields)
        if isinstance(body, list) and all(isinstance(row, dict) for row in body):
            return headers, body
        raise GhError("gh returned an unexpected shape")

    def get(self, path: str, fields: list) -> tuple[dict, object]:
        """(headers, decoded body) of one GET that answered 200. Otherwise a
        rate limit, by status, headers or message, starts the cooldown GitHub
        asked for, and GhError says why."""
        args = ["-i", "-X", "GET", path, "--hostname", "github.com"]
        for field in fields:
            args += ["-f", field]
        code, out, err = self.call(*args)
        status, headers, raw = parse_response(out)
        self.note_withheld(headers)
        body = self.gh.scrub(decoded(raw))
        if code == 0 and status == 200:
            return headers, body
        said = mapping(body).get("message")
        said = said if isinstance(said, str) else ""
        diagnostics = err if code else ""
        if (RATE_TEXT.search(said) or RATE_TEXT.search(diagnostics)
                or throttled(status or http_said(diagnostics), headers)):
            self.throttle(headers)
        elif status == 401 or "(HTTP 401)" in diagnostics:
            self.stop("authentication failed (HTTP 401)")
        raise GhError(self.stopped or first_line(diagnostics) or one_line(said)
                      or f"HTTP {status}")

    def graphql(self, query: str, variables: dict) -> Reply:
        # -f only: -F would read a value beginning "@" from a file.
        # -i for the status and headers that say a call was throttled.
        args = ["graphql", "-i", "--hostname", "github.com", "-f", f"query={query}"]
        for name, value in variables.items():
            args += ["-f", f"{name}={value}"]
        before = self.dispatched
        try:
            code, out, err = self.call(*args)
        except GhError as exc:
            reply = Reply(failed=str(exc), split=str(exc) == "timed out")
            reply.sent = self.dispatched > before
            return reply
        status, headers, raw = parse_response(out)
        body = mapping(self.gh.scrub(decoded(raw if status else out)))
        listed = body.get("errors")
        errors = [e for e in listed if isinstance(e, dict)] if isinstance(listed, list) else []
        reply = Reply(mapping(body.get("data")), errors)
        reply.sent = True
        # gh exits 1 on any GraphQL error and still prints the data it got.
        diagnostics = err if code else ""
        said = [str(text) for text in
                [*(e.get("message") for e in errors), body.get("message")] if text]
        if not reply.data or (code and not errors):
            reply.failed = (first_line(diagnostics) or (one_line(said[0]) if said else "")
                            or "gh returned no data")
        limit = mapping(reply.data.get("rateLimit"))
        if limit:
            self.reset = one_line(limit.get("resetAt"), 30)
            if is_count(limit.get("remaining")):
                reply.remaining = limit["remaining"]
        status = status if status >= 400 else http_said(diagnostics) or status
        if (any(e.get("type") in RATE_TYPES for e in errors)
                or any(RATE_TEXT.search(text) for text in [*said, diagnostics])
                or throttled(status, headers)):
            self.throttle(headers)
        elif status == 401:
            self.stop("authentication failed (HTTP 401)")
        else:
            reply.split = (status in (502, 503, 504) or any(is_too_large(e) for e in errors)
                           or any(GAVE_UP in text.lower() for text in [*said, diagnostics]))
        return reply

    def tally(self, reply: Reply, size: int) -> None:
        """Count failed calls and keep the reserve, after one GraphQL answer."""
        problem = reply.call_problem(size)
        if reply.split:
            self.failures += 1
        elif problem:
            self.failures += 1
            self.streak += 1
        else:
            self.streak = 0
        if self.streak >= FAILURES_IN_A_ROW:
            self.stop(f"{self.streak} calls failed in a row, the last with: {problem}")
        elif self.failures >= FAILURES_IN_ALL:
            self.stop(f"{self.failures} failed calls in one scan")
        elif reply.remaining is not None and reply.remaining < RESERVE:
            self.stop(f"GraphQL rate reserve reached: {reply.remaining} points left, "
                      f"resets at {self.reset or 'an unknown time'}")


# ----------------------------------------------------------------- listing ---

class Listing:
    """Which repositories exist, and every way that answer may be short."""

    def __init__(self):
        self.repos: dict = {}           # REST id as text -> what the listing said
        self.ended: set = set()         # sources listed to their end
        self.failed: set = set()        # sources asked for that did not end
        self.incomplete: list = []
        self.organisations: list = []
        self.unusable: list = []
        self.token: list = []
        self.short = False              # the token itself hides repositories
        self.limited = False            # it may, and GitHub does not say (no scopes)
        self.answered = False           # the first page of user/repos came back
        self.server_time = None

    @property
    def whole(self) -> bool:
        """Whether a repository that is not here can be taken to be gone."""
        return not self.incomplete and not self.short

    def missing(self, source: str, why: str) -> None:
        self.incomplete.append(
            f"listing incomplete ({source}, {why}): repositories may be missing")

    def add(self, source: str, rows: list, why: str) -> None:
        if why:
            self.missing(source, why)
            self.failed.add(source)
        else:
            self.ended.add(source)
        for row in rows:
            number, name = row.get("id"), row.get("full_name")
            if not is_count(number):
                self.unusable.append("a listed repository had no usable id")
                continue
            held = self.repos.get(str(number))
            if held:
                held["sources"].add(source)
                continue
            usable = isinstance(name, str) and bool(REPO_RE.fullmatch(name))
            self.repos[str(number)] = {
                "name": name if usable else one_line(name, 100) or "?", "usable": usable,
                "sources": {source},
                **{flag: bool(row.get(flag))
                   for flag in ("private", "fork", "archived", "disabled")}}


def read_source(api: Api, path: str, fields: list) -> tuple[list, dict, str]:
    """(rows, the first page's headers, why the source was not listed to its end)."""
    rows, first = [], {}
    for page in range(1, SOURCE_PAGES + 1):
        try:
            headers, part = api.rest(path, [*fields, "per_page=100", f"page={page}"])
        except GhError as exc:
            return rows, first, f"after page {page - 1}: {exc}"
        rows += part
        first = first or headers
        # A filtered page can be short with more to come: only Link says.
        if 'rel="next"' not in headers.get("link", ""):
            return rows, first, ""
    return rows, first, f"after page {SOURCE_PAGES}: more pages than the scan follows"


def list_repositories(api: Api) -> Listing:
    """The union of user/repos and every organisation's own listing: GitHub
    documents the first as repositories with explicit permission only."""
    found = Listing()
    ordered = ["sort=created", "direction=asc"]
    rows, _, why = read_source(api, "user/orgs", [])
    if why:
        found.missing("organisations", why)
        found.organisations.append(f"organisation check failed ({why})")
    else:
        found.ended.add("organisations")    # its time says who was known then
    organisations = []
    for row in rows:
        login = row.get("login")
        if isinstance(login, str) and OWNER_RE.fullmatch(login):
            organisations.append(login)
        else:
            found.missing("organisations", "an unusable organisation name")
            found.organisations.append("an organisation with an unusable name was not listed")
    rows, headers, why = read_source(
        api, "user/repos", ["affiliation=owner,collaborator,organization_member", *ordered])
    found.answered = bool(headers)
    found.add("user", rows, why)
    if not found.answered:
        return found
    try:
        found.server_time = parsedate_to_datetime(headers["date"]).timestamp()
    except (KeyError, TypeError, ValueError, IndexError):
        pass
    if "x-oauth-scopes" not in headers:
        found.limited = True
        found.token.append("fine-grained or app token: only repositories granted to it are "
                           "listed, and organisations may not be")
        # GitHub answers user/orgs for such a token with 200 and an empty list:
        # an organisation missing from it cannot be told from one that is gone.
        # So the check never ended, and nothing found through one is unlisted.
        if "organisations" in found.ended:
            found.ended.discard("organisations")
            found.missing("organisations", "this token cannot list them")
            found.organisations.append(
                "organisation check not possible: a fine-grained or app token cannot list "
                "your organisations")
    elif "repo" not in {scope.strip() for scope in headers["x-oauth-scopes"].split(",")}:
        found.token.append("token lacks the repo scope: private repositories are not listed")
        found.short = True
    for login in dict.fromkeys(organisations):
        rows, _, why = read_source(api, f"orgs/{login}/repos", ["type=all", *ordered])
        found.add(f"org:{login}", rows, why)
        if why:
            found.organisations.append(f"{login}: listing failed ({why})")
        elif not rows:
            found.organisations.append(f"{login}: the listing returned no repositories")
    if api.withheld:
        found.short = True
        found.organisations.append(
            f"results of {len(api.withheld)} organisation(s) were withheld: single sign-on is "
            "not authorised for this token")
    return found


# ----------------------------------------------------------------- reading ---

class Target:
    """One in-scope repository and what this scan read of it."""

    def __init__(self, key: str, name: str, tried: str | None):
        self.key, self.name, self.tried = key, name, tried
        self.attempted = False      # asked for, successfully or not
        self.counted = False
        self.problem = ""
        self.units: list = []
        self.gone: set = set()      # known numbers a lookup says are no longer open
        self.unconfirmed = 0        # known numbers not returned and not looked up
        self.stopped = ""           # why they could not all be

    @property
    def complete(self) -> bool:
        """Every page was read."""
        return self.counted and all(unit.done and not unit.problem for unit in self.units)

    @property
    def settled(self) -> bool:
        """Complete, and every known item that was not returned is accounted for."""
        return self.complete and not self.unconfirmed

    @property
    def items(self) -> dict:
        return {number: item for unit in self.units for number, item in unit.items.items()}

    @property
    def why(self) -> str:
        unsure = (f"{plural(self.unconfirmed, 'item')} no longer listed could not be confirmed "
                  f"closed{': ' if self.stopped else ''}{self.stopped}"
                  if self.unconfirmed else "")
        return self.problem or next((u.problem for u in self.units if u.problem), "") or unsure


class Unit:
    """One connection (issues or pull requests) of one repository."""

    def __init__(self, target: Target, field: str, count: int):
        self.target, self.field, self.count = target, field, count
        self.kind = "issue" if field == "issues" else "pr"
        self.page = ISSUE_PAGE if self.kind == "issue" else PR_PAGE
        self.cursor = ""
        self.items: dict = {}       # every intact node read, by number
        self.seen: set = set()      # the numbers of the pages that were accepted
        self.damaged = False
        self.done = False
        self.problem = ""

    @property
    def cap(self) -> int:
        return ISSUE_CAP if self.kind == "issue" else PR_CAP

    @property
    def label(self) -> str:
        return "issues" if self.kind == "issue" else "PRs"

    @property
    def size(self) -> int:
        """`first:` of the next page."""
        wanted = self.cap - len(self.seen) if self.cursor else self.count
        return max(1, min(self.page, wanted))

    @property
    def weight(self) -> int:
        return self.size * (1 if self.kind == "issue" else PR_WEIGHT)

    def shrink(self) -> bool:
        size = self.size
        if size <= MIN_PAGE:
            return False
        self.page = max(MIN_PAGE, size // 2)
        return True


def query_of(batch: list, selections: list, cursors: dict) -> tuple[str, dict]:
    """(query, variables) naming each repository through variables only."""
    variables, parts = {}, []
    for index, (target, selection) in enumerate(zip(batch, selections)):
        variables[f"o{index}"], variables[f"n{index}"] = target.name.split("/", 1)
        parts.append(f"r{index}:repository(owner:$o{index},name:$n{index})"
                     f"{{databaseId nameWithOwner {selection}}}")
    variables.update(cursors)
    declared = ",".join(f"${name}:String!" for name in variables)
    return (f"query({declared}){{{' '.join(parts)} rateLimit{{cost remaining resetAt}}}}",
            variables)


def counts_query(batch: list) -> tuple[str, dict]:
    selection = "issues(states:OPEN){totalCount} pullRequests(states:OPEN){totalCount}"
    return query_of(batch, [selection] * len(batch), {})


def items_query(batch: list) -> tuple[str, dict]:
    selections, cursors = [], {}
    for index, unit in enumerate(batch):
        after = ""
        if unit.cursor:
            cursors[f"c{index}"], after = unit.cursor, f",after:$c{index}"
        node = ISSUE_NODE if unit.kind == "issue" else PR_NODE
        selections.append(
            f"{unit.field}(states:OPEN,first:{unit.size}{after},"
            "orderBy:{field:CREATED_AT,direction:DESC})"
            f"{{totalCount pageInfo{{hasNextPage endCursor}} nodes{{{node}}}}}")
    return query_of([unit.target for unit in batch], selections, cursors)


def repository_in(reply: Reply, alias: str, target: Target) -> tuple[dict, str]:
    """The repository the alias answered with, if it is the one that was listed:
    GraphQL follows renames, and a reused name resolves to another repository."""
    node = reply.data.get(alias)
    if not isinstance(node, dict):
        return {}, "no data returned for it"
    if (node.get("databaseId") != int(target.key)
            or str(node.get("nameWithOwner")).casefold() != target.name.casefold()):
        return {}, "GitHub answered for another repository (renamed or replaced)"
    return node, ""


def message_of(errors: list) -> str:
    return (one_line(errors[0].get("message")) or "GitHub returned an error") if errors else ""


def accept_counts(api: Api, reply: Reply, size: int, index: int, target: Target,
                  retrying: bool) -> bool:
    if retrying:
        return False
    node, identity = repository_in(reply, f"r{index}", target)
    why = reply.call_problem(size) or message_of(reply.under(f"r{index}")) or identity
    counts = [mapping(node.get(field)).get("totalCount")
              for field in ("issues", "pullRequests")]
    if not why and not all(is_count(count) for count in counts):
        why = "the counts did not answer"
    if why:
        # Had its turn only if a call naming it went out: one refused at the
        # deadline keeps its place at the front of the next line.
        target.attempted = target.attempted or reply.sent
        target.problem = api.stopped or why
        return False
    target.counted = True
    target.units = [Unit(target, field, count)
                    for field, count in zip(("issues", "pullRequests"), counts) if count]
    # Nothing to fetch: this repository has had its turn.
    target.attempted = not target.units
    return False


def review_of(node: dict, lost: set) -> str:
    decision = node.get("reviewDecision")
    if decision:
        return decision.lower() if decision in DECISIONS else "unknown"
    opinions = nodes_of(node.get("latestOpinionatedReviews"))
    if "latestOpinionatedReviews" in lost or opinions is None:
        return "unknown"
    states = {mapping(opinion).get("state") for opinion in opinions}
    if "CHANGES_REQUESTED" in states:
        return "changes_requested"
    # Only the first ten opinions come back: a change requested on a later
    # page would outrank every approval shown, so a cut list says nothing.
    more = mapping(mapping(node.get("latestOpinionatedReviews")).get("pageInfo")).get("hasNextPage")
    if more is True:
        return "unknown"
    return "approved" if "APPROVED" in states else "none"


def requested_of(node: dict, lost: set, me: str) -> bool | None:
    asked = nodes_of(node.get("reviewRequests"))
    if "reviewRequests" in lost or asked is None:
        return None
    reviewers = [mapping(mapping(row).get("requestedReviewer")) for row in asked]
    named = any(r.get("__typename") == "User"
                and str(r.get("login")).casefold() == me.casefold() for r in reviewers)
    # Only the first ten requests come back: absence from a longer list says
    # nothing, so it must not read as a request withdrawn.
    more = mapping(mapping(node.get("reviewRequests")).get("pageInfo")).get("hasNextPage")
    return True if named else (None if more is True else False)


def checks_of(node: dict, lost: set) -> str:
    commits = nodes_of(node.get("commits"))
    if "commits" in lost or commits is None:
        return "unknown"
    if not commits:
        return "none"
    commit = mapping(mapping(commits[-1]).get("commit"))
    if "statusCheckRollup" not in commit:
        return "unknown"
    rollup = commit["statusCheckRollup"]
    if rollup is None:
        return "none"
    return CHECKS.get(str(mapping(rollup).get("state")), "unknown")


def parse_item(kind: str, node, lost: set, me: str) -> dict | None:
    """One node as the state keeps it, or None for a damaged one."""
    if not isinstance(node, dict):
        return None
    number, title = node.get("number"), node.get("title")
    created, updated = epoch_of(node.get("createdAt")), epoch_of(node.get("updatedAt"))
    if not (is_count(number) and number and isinstance(title, str)
            and created is not None and updated is not None):
        return None
    author = node.get("author")
    if author is None:
        login, who = "ghost", "other"
    elif isinstance(author, dict) and isinstance(author.get("login"), str):
        said = author["login"]
        login = said if AUTHOR_RE.fullmatch(said) else "?"
        if said.casefold() == me.casefold():
            who = "us"
        elif author.get("__typename") == "Bot" or said.endswith("[bot]"):
            who = "bot"
        else:
            who = "other"
    else:
        return None
    item = {"number": number, "kind": kind, "title": one_line(title), "author": login,
            "who": who, "created": iso(created), "updated": iso(updated), "draft": False,
            "review": "", "requested": False, "checks": ""}
    if kind == "pr":
        if not isinstance(node.get("isDraft"), bool):
            return None
        item.update(draft=node["isDraft"], review=review_of(node, lost),
                    requested=requested_of(node, lost, me), checks=checks_of(node, lost))
    return item


def read_nodes(unit: Unit, nodes: list, errors: list, me: str) -> tuple[set, bool]:
    """Keep every intact node. (their numbers, whether any node was damaged)."""
    numbers, damaged = set(), False
    for position, node in enumerate(nodes):
        lost, spoiled = set(), False
        for error in errors:
            path = error.get("path")
            if path[1:4] != [unit.field, "nodes", position]:
                continue
            if len(path) > 4 and path[4] in SUBFIELDS and not is_too_large(error):
                lost.add(path[4])
            else:
                spoiled = True
        item = None if spoiled else parse_item(unit.kind, node, lost, me)
        if item is None:
            damaged = True
        else:
            number = item.pop("number")
            unit.items[number] = item
            numbers.add(number)
    return numbers, damaged


def in_a_node(error: dict, field: str) -> bool:
    path = error.get("path")
    return len(path) > 3 and path[1:3] == [field, "nodes"]


def accept_page(api: Api, me: str, reply: Reply, size: int, index: int, unit: Unit,
                retrying: bool) -> bool:
    """Take one page in. True when the unit has another page to ask for."""
    if not retrying:
        # Asked for once the call went out, not when it was built.
        unit.target.attempted = unit.target.attempted or reply.sent
    alias = f"r{index}"
    repo, identity = repository_in(reply, alias, unit.target)
    connection = mapping(repo.get(unit.field))
    nodes = nodes_of(connection)
    errors = reply.under(alias)
    numbers, damaged = read_nodes(unit, nodes or [], errors, me)
    if retrying:
        return False
    why = (reply.call_problem(size)
           or message_of([e for e in errors if not in_a_node(e, unit.field)]) or identity)
    total = connection.get("totalCount")
    info = mapping(connection.get("pageInfo"))
    more = info.get("hasNextPage")
    if not why and (nodes is None or not is_count(total) or not isinstance(more, bool)):
        why = "GitHub returned an unexpected shape"
    if why:
        unit.problem = api.stopped or why
        return False
    unit.damaged = unit.damaged or damaged
    advanced = bool(numbers - unit.seen)
    unit.seen |= numbers
    if more:
        cursor = info.get("endCursor")
        if len(unit.seen) >= unit.cap:
            unit.problem = (f"more than {unit.cap} open {unit.label}: only the newest "
                            f"{unit.cap} were read")
        elif not (advanced and isinstance(cursor, str) and CURSOR_RE.fullmatch(cursor)
                  and cursor != unit.cursor):
            unit.problem = f"paging through its {unit.label} did not advance"
        else:
            unit.cursor = cursor
            return True
        return False
    unit.done = True
    if unit.damaged:
        unit.problem = f"some of its {unit.label} could not be read"
    elif len(unit.seen) < total:
        # A short list closes nothing: an item opened mid-paging shifts the count.
        unit.problem = f"only {len(unit.seen)} of {total} open {unit.label} were read"
    return False


def ask(api: Api, batches: list, build, accept, shrink) -> None:
    """Send each batch, splitting a call that was too large until it fits or fails.
    Further pages queue behind every first page, so a big repository waits."""
    waiting = deque(batches)
    # Entries a call went out for. One that timed out and is to be asked again
    # in halves has had its turn if the deadline refuses the halves, or the
    # same slow batch would stay first and starve the rest; but only then: a
    # batch that recovers through its halves marks just those they read.
    sent: set = set()
    while waiting and not api.stopped:
        batch = waiting.popleft()
        reply = api.graphql(*build(batch))
        timed_out = {id(entry) for entry in batch if id(entry) in sent}
        if reply.sent:
            sent.update(id(entry) for entry in batch)
        large = reply.too_large(len(batch))
        again = []
        for index, entry in enumerate(batch):
            more = accept(reply, len(batch), index, entry, index in large)
            if id(entry) in timed_out and entry.problem and index not in large:
                # The call that named it went out and timed out; its halves
                # failed, or were refused at the deadline.
                owner = getattr(entry, "target", entry)
                owner.attempted = True
            if index in large:
                again.append(entry)
            elif more:
                waiting.append([entry])
        if len(again) > 1:
            middle = len(again) // 2
            waiting.extendleft([again[middle:], again[:middle]])
        elif again:
            # Out of a shared query it first goes alone, at the size it had.
            if len(batch) > 1 or shrink(again[0]):
                waiting.appendleft(again)
            else:
                again[0].problem = (reply.failed or message_of(reply.errors)
                                    or "GitHub could not answer even a small query")
                owner = getattr(again[0], "target", again[0])
                owner.attempted = owner.attempted or reply.sent
        api.tally(reply, len(batch))
    for batch in waiting:
        for entry in batch:
            if id(entry) in sent:
                owner = getattr(entry, "target", entry)
                owner.attempted = True
            begun = bool(getattr(entry, "seen", None))
            entry.problem = entry.problem or (
                f"{'stopped partway' if begun else 'not reached'}: {api.stopped}")


def packed(units: list) -> list:
    """Batches in the given order, each within the weight and unit limits."""
    batches, batch, weight = [], [], 0
    for unit in units:
        if batch and (weight + unit.weight > WEIGHT_LIMIT or len(batch) >= UNIT_LIMIT):
            batches.append(batch)
            batch, weight = [], 0
        batch.append(unit)
        weight += unit.weight
    return [*batches, batch] if batch else batches


def read_repositories(api: Api, targets: list, me: str) -> None:
    # Least recently tried first, never-tried before all, so one not reached goes
    # ahead of one that was, however often that one fails. A preference, not a
    # guarantee: listing and counts come first, and a spent budget ends them all.
    ordered = sorted(targets, key=lambda t: (t.tried is not None, t.tried or "",
                                             t.name.casefold()))
    ask(api, [ordered[i:i + COUNTS_BATCH] for i in range(0, len(ordered), COUNTS_BATCH)],
        counts_query, lambda *answer: accept_counts(api, *answer), lambda target: False)
    ask(api, packed([unit for target in ordered for unit in target.units]),
        items_query, lambda *answer: accept_page(api, me, *answer), Unit.shrink)


def confirm_query(batch: list) -> tuple[str, dict]:
    """Each repository's missing items, asked for by number."""
    selections = [" ".join(f"i{int(n)}:issueOrPullRequest(number:{int(n)}){STATE_NODE}"
                           for n in numbers) for _, numbers in batch]
    return query_of([target for target, _ in batch], selections, {})


def accept_confirmed(reply: Reply, size: int, index: int, target: Target, numbers: list) -> None:
    """Take the lookups that answered. Anything unclear leaves the item as it was."""
    alias = f"r{index}"
    node, identity = repository_in(reply, alias, target)
    errors = reply.under(alias)
    if reply.call_problem(size) or identity or any(len(e["path"]) < 2 for e in errors):
        return
    for number in numbers:
        field = f"i{number}"
        refused = [e.get("type") for e in errors if e["path"][1] == field]
        found = mapping(node.get(field))
        home = mapping(found.get("repository")).get("databaseId")
        if refused:
            # Deleted, or moved away: GitHub finds nothing under the number.
            if node.get(field) is not None or set(refused) != {"NOT_FOUND"}:
                continue
            target.gone.add(number)
        elif is_count(home) and (home != int(target.key)
                                 or found.get("state") in ("CLOSED", "MERGED")):
            target.gone.add(number)
        elif not (is_count(home) and found.get("state") == "OPEN"):
            continue
        target.unconfirmed -= 1


def confirm_closures(api: Api, state: dict, targets: list) -> None:
    """Items closing and reopening between two pages can leave a total matching
    while an open item was never returned: ask for each by number first."""
    wanted = []
    for target in sorted(targets, key=lambda t: (t.tried is not None, t.tried or "",
                                                 t.name.casefold())):
        if not target.complete:
            continue
        returned = target.items
        missing = sorted(int(number) for number, item in
                         state["repos"][target.key]["items"].items()
                         if not item["closed_at"] and int(number) not in returned)
        target.unconfirmed = len(missing)
        wanted += [(target, number) for number in missing]
    # The cap must not pin the same items first every scan: whichever were asked
    # least recently go first, so an item that never answers cannot starve the
    # ones behind it.
    def looked(entry) -> str:
        target, number = entry
        item = state["repos"][target.key]["items"][str(number)]
        return item.get("looked") if isinstance(item.get("looked"), str) else ""
    wanted = sorted(wanted, key=looked)[:CONFIRM_CAP]
    stamp = iso(now_epoch())
    for start in range(0, len(wanted), CONFIRM_BATCH):
        if api.stopped:
            break
        grouped: dict = {}
        for target, number in wanted[start:start + CONFIRM_BATCH]:
            grouped.setdefault(target, []).append(number)
        batch = list(grouped.items())
        before = api.dispatched
        reply = api.graphql(*confirm_query(batch))
        # Stamped only once really asked for: what a stop or a spent time
        # budget leaves unasked keeps its place at the front of the next line.
        if api.dispatched > before:
            for target, numbers in batch:
                for number in numbers:
                    state["repos"][target.key]["items"][str(number)]["looked"] = stamp
        for index, (target, numbers) in enumerate(batch):
            accept_confirmed(reply, len(batch), index, target, numbers)
        api.tally(reply, len(batch))
    for target in targets:
        target.stopped = api.stopped


# ----------------------------------------------------------------- merging ---

def own_login(config: dict, author: str) -> bool:
    return author.casefold() in {login.casefold() for login in config["own_logins"]}


def who_of(config: dict, item: dict) -> str:
    """Applied when read and never stored, so a changed list reaches every item."""
    return "us" if own_login(config, item["author"]) else item["who"]


def matches(pattern: str, name: str) -> bool:
    """An owner/name glob, case aside, each half on its own: * never crosses /."""
    owner, _, repo = pattern.casefold().partition("/")
    have_owner, _, have_repo = name.casefold().partition("/")
    return fnmatchcase(have_owner, owner) and fnmatchcase(have_repo, repo)


def by_pattern(config: dict, name: str) -> tuple[str, str]:
    """(why the patterns leave this name out, or "", the excluding pattern)."""
    for pattern in config["exclude"]:
        if matches(pattern, name):
            return "excluded", pattern
    if not any(matches(pattern, name) for pattern in config["include"]):
        return "not-included", ""
    return "", ""


def left_out(config: dict, listed: dict) -> tuple[str, str]:
    for flag in ("archived", "disabled"):
        if listed[flag]:
            return flag, ""
    return by_pattern(config, listed["name"])


def leave_scope(state: dict, key: str, entry: dict, reason: str) -> None:
    entry.update(out_of_scope=reason, problem=None, unread_since=None)
    state["queued"] = [row for row in state["queued"] if row["repo"] != key]


def counted_from(state: dict, previous: dict, source: str) -> str:
    """The time a source counts from. One with none of its own: an organisation
    was not heard of at the last full organisation check; else the baseline."""
    if source in previous:
        return previous[source]
    organisation = source.startswith("org:") and previous.get("organisations")
    return organisation or state["baseline_at"]


def unanswered(listing: Listing, previous: dict, name: str, login: str) -> set:
    """The sources that did not answer to their end and might have shown this
    repository: your own listing, its owner's organisation and, while the
    organisation check fails, any owner but you, who may be one."""
    owner = name.split("/")[0].casefold()
    organisation = f"org:{owner}"
    might = {source for source in listing.failed if source.casefold() == organisation}
    if "organisations" not in listing.ended and owner != login.casefold():
        might |= {s for s in previous if s.casefold() == organisation} or {organisation}
    return might | ({"user"} - listing.ended)


def cutoff_of(state: dict, previous: dict, sources: set, server: str, first: bool) -> str:
    """Items older than this, found in a repository just come into scope, are
    backlog: the earliest time any of these sources counts from."""
    if first:
        return server
    return min(counted_from(state, previous, source) for source in sources)


def note_listing(state: dict, listing: Listing, server: str, now: str) -> None:
    """Move the source times on, and keep how long the list has been short."""
    previous = dict(state["sources"])
    # An organisation whose listing fails before it ever ended keeps where it
    # counted from, so what is filed while it fails is still new when it answers.
    for source in listing.failed:
        if source.startswith("org:"):
            state["sources"].setdefault(source, counted_from(state, previous, source))
    # Results withheld, or no repo scope: an ended source may still have hidden
    # a repository, so no time moves until nothing is known to be hidden.
    if not listing.short:
        state["sources"].update(dict.fromkeys(listing.ended, server))
    note_limited(state, listing, previous)
    if listing.whole:
        state.pop("short", None)
    else:
        since = mapping(state.get("short")).get("since") or now
        state["short"] = {"since": since, "latest": now}


def note_limited(state: dict, listing: Listing, previous: dict) -> None:
    """A token without scopes (fine-grained or app) lists only what it was
    granted, and GitHub does not say what else exists. Its listing moves the
    source times on as usual, so a repository the ledger already holds that comes
    back brings no backlog, but one it never listed may have been there all
    along. So `limited` keeps where your own listing counted from before the
    first such scan, and the ids every listing since has shown: a repository
    first seen later and not among them counts from that time (hidden_cutoff).
    It ends only with a listing by a token with scopes that is whole and has no
    row it cannot use, as any such row may be one that was hidden. A ledger
    written before this existed starts the record at its next limited scan."""
    limited = state.get("limited")
    if listing.limited and limited is None:
        since = max(counted_from(state, previous, "user"), state["baseline_at"], key=epoch_of)
        limited = state["limited"] = {"since": since, "listed": []}
    if limited is None:
        return
    if (not listing.limited and listing.whole and not listing.unusable
            and all(row["usable"] for row in listing.repos.values())):
        del state["limited"]
        return
    shown = {key for key, row in listing.repos.items()
             if row["usable"] and repo_key_well_formed(key)}
    limited["listed"] = sorted(set(limited["listed"]) | shown, key=int)


def hidden_cutoff(state: dict, key: str, cutoff: str) -> str:
    """The cutoff of a repository new to the ledger: no later than the start of a
    limited stretch it was not listed in, nor earlier than the baseline."""
    limited = state.get("limited")
    if limited is None or key in limited["listed"]:
        return cutoff
    return min(cutoff, limited["since"], key=epoch_of)


def lasting_shortfall(state: dict) -> bool:
    """Whether scans more than a day apart, and every one between, listed short."""
    short = mapping(state.get("short"))
    since, latest = epoch_of(short.get("since")), epoch_of(short.get("latest"))
    return since is not None and latest is not None and latest - since > UNREAD_LIMIT


def new_entry(listed: dict, cutoff: str) -> dict:
    return {"name": listed["name"], "private": listed["private"], "fork": listed["fork"],
            "cutoff": cutoff, "baselined": False, "read_at": None, "tried_at": None,
            "unread_since": None, "problem": None, "out_of_scope": None, "items": {},
            "done": []}


def update_scope(state: dict, listing: Listing, config: dict, server: str, first: bool,
                 now: str) -> list:
    """Bring the ledger up to this listing; the repositories to read."""
    previous = dict(state["sources"])
    targets = []
    # A partial listing cannot establish that an excluded repository is gone.
    if (not listing.limited and listing.whole and not listing.unusable
            and all(row["usable"] for row in listing.repos.values())):
        excluded = state.get("excluded_at", {})
        for key in excluded.keys() - listing.repos.keys():
            del excluded[key]
    for key, listed in listing.repos.items():
        entry = state["repos"].get(key)
        if not listed["usable"]:
            if entry:
                entry.update(problem="unusable repository name",
                             unread_since=entry["unread_since"] or now)
            continue
        if entry:
            entry.update(name=listed["name"], private=listed["private"], fork=listed["fork"])
        reason, _ = left_out(config, listed)
        if reason:
            # A stale organisation listing may predate a deliberate exclusion.
            # Remember when we actually saw this id excluded, even if it has
            # never been in scope. Missing rows give no such evidence.
            if repo_key_well_formed(key) and epoch_of(server) >= epoch_of(state["baseline_at"]):
                state.setdefault("excluded_at", {})[key] = server
            if entry:
                leave_scope(state, key, entry, reason)
            continue
        sources = listed["sources"] | unanswered(listing, previous, listed["name"],
                                                 state["account"])
        cutoff = cutoff_of(state, previous, sources, server, first)
        if entry is None and not first:
            cutoff = hidden_cutoff(state, key, cutoff)
        excluded_at = state.get("excluded_at", {}).pop(key, None)
        if excluded_at:
            cutoff = max(cutoff, excluded_at, key=epoch_of)
        if entry is None:
            entry = state["repos"][key] = new_entry(listed, cutoff)
        elif entry["out_of_scope"] in BY_CHOICE:
            entry.update(cutoff=cutoff, baselined=False)
        entry["out_of_scope"] = None
        targets.append(Target(key, listed["name"], entry["tried_at"]))
    for key, entry in state["repos"].items():
        if key in listing.repos:
            continue
        reason, _ = by_pattern(config, entry["name"])
        if reason:
            leave_scope(state, key, entry, reason)
        elif entry["out_of_scope"] is None:
            if listing.whole:
                # Kept for good, with its cutoff: it may only be out of reach.
                entry.update(out_of_scope="unlisted", problem=None, unread_since=None)
            else:
                entry.update(problem="not listed this time (the listing was incomplete)",
                             unread_since=entry["unread_since"] or now)
    return targets


def bump(state: dict, item: dict) -> None:
    """A revision no earlier print can have seen, for clear's compare."""
    state["seq"] += 1
    item["rev"] = state["seq"]


def differences(old: dict, fresh: dict) -> list:
    """What happened to a known item. An unknown value is never news."""
    found = []
    if fresh["updated"] > old["updated"]:
        found.append("updated")
    for field in ("checks", "review"):
        if "unknown" not in (old[field], fresh[field]) and old[field] != fresh[field]:
            found.append(f"{field}: {fresh[field]}")
    if None not in (old["requested"], fresh["requested"]) and old["requested"] != fresh["requested"]:
        found.append("review requested" if fresh["requested"] else "review request removed")
    if old["draft"] != fresh["draft"]:
        found.append("marked draft" if fresh["draft"] else "ready for review")
    return found


def subject(change: str) -> str:
    for prefix in ("checks:", "review:", "review request"):
        if change.startswith(prefix):
            return prefix
    return "draft" if change in ("marked draft", "ready for review") else change


def accumulated(old: list, new: list) -> list:
    """Changes not yet seen, the latest word on each subject."""
    replaced = {subject(change) for change in new}
    return [change for change in old if subject(change) not in replaced] + new


def record(state: dict, entry: dict, number: int, fresh: dict, now: str, first: bool) -> bool:
    """Take one item read now into the ledger. True when it is new."""
    known = entry["items"].get(str(number))
    if known is not None:
        changes = ["reopened"] if known["closed_at"] else differences(known, fresh)
        for field, unknown in (("checks", "unknown"), ("review", "unknown"), ("requested", None)):
            if fresh[field] == unknown:
                fresh = {**fresh, field: known[field]}
        known.update(fresh, seen_at=now, closed_at=None)
        if changes:
            known["changes"] = accumulated(known["changes"], changes)
            bump(state, known)
        return False
    item = {**fresh, "found": now, "seen_at": now, "rev": 0, "new": False, "changes": [],
            "closed_at": None}
    entry["items"][str(number)] = item
    if number in entry["done"]:
        entry["done"].remove(number)
        item["changes"] = ["reopened"]
    elif not first and epoch_of(item["created"]) >= epoch_of(entry["cutoff"]) - CUTOFF_MARGIN:
        item["new"] = True
    elif entry["baselined"]:
        item["changes"] = ["reopened or moved here"]
    else:
        return False
    bump(state, item)
    return item["new"]


def merge(state: dict, target: Target, config: dict, now: str, first: bool) -> set:
    """Apply one repository's read. The {(id, number)} that became new."""
    entry = state["repos"][target.key]
    if target.attempted:
        entry["tried_at"] = now
    became_new = set()
    for number, fresh in target.items.items():
        if not record(state, entry, number, fresh, now, first):
            continue
        became_new.add((target.key, number))
        queued = any((row["repo"], row["number"]) == (target.key, number)
                     for row in state["queued"])
        if config["notify"] and who_of(config, fresh) == "other" and not queued:
            state["queued"].append({"repo": target.key, "number": number, "kind": fresh["kind"],
                                    "author": fresh["author"]})
    if not target.complete:
        entry.update(problem=target.why or "not read completely",
                     unread_since=entry["unread_since"] or now)
        return became_new
    # Only now may an item that was not returned be called closed.
    for number, item in entry["items"].items():
        if not item["closed_at"] and int(number) in target.gone:
            item["closed_at"] = now
            bump(state, item)
    entry["baselined"] = True
    if target.unconfirmed:
        entry.update(problem=target.why, unread_since=entry["unread_since"] or now)
    else:
        entry.update(read_at=now, unread_since=None, problem=None)
    return became_new


def forget(entry: dict, number: str) -> None:
    """Drop a closed item from view; its number is kept for good."""
    del entry["items"][number]
    entry["done"] = sorted({*entry["done"], int(number)})


def prune(state: dict, now: int) -> None:
    for entry in state["repos"].values():
        for number, item in list(entry["items"].items()):
            closed = epoch_of(item["closed_at"])
            # One nobody has been shown yet is kept until somebody is.
            if closed is not None and not item["new"] and now - closed > CLOSED_KEPT:
                forget(entry, number)


def verdict_of(listing: Listing, targets: list) -> str:
    if not listing.answered:
        return "failed"
    if targets and not any(target.complete or target.items for target in targets):
        return "failed"
    if listing.whole and not listing.unusable and all(t.settled for t in targets) \
            and all(repo["usable"] for repo in listing.repos.values()):
        return "complete"
    return "partial"


# --------------------------------------------------------------- reporting ---

def coverage_of(state: dict | None, listing: Listing, targets: list, config: dict) -> dict:
    repos = state["repos"] if state else {}
    cover = {"listed": len(listing.repos), "in_scope": len(targets),
             "read_completely": sum(t.settled for t in targets),
             "private": sum(listing.repos[t.key]["private"] for t in targets),
             "archived": [], "disabled": [], "excluded": [], "not_included": [], "unread": [],
             "listing_incomplete": listing.incomplete, "no_longer_listed": [],
             "organisations": listing.organisations,
             "token": [*listing.token, *listing.unusable], "fixed": list(FIXED)}

    def unread(key: str, name: str, why: str) -> None:
        cover["unread"].append({"repo": name, "reason": why,
                                "as_of": mapping(repos.get(key)).get("read_at")})

    for key, listed in sorted(listing.repos.items(), key=lambda r: r[1]["name"].casefold()):
        if not listed["usable"]:
            unread(key, listed["name"], "unusable repository name")
            continue
        reason, pattern = left_out(config, listed)
        if reason == "excluded":
            cover["excluded"].append({"repo": listed["name"], "pattern": pattern})
        elif reason:
            cover[reason.replace("-", "_")].append(listed["name"])
    for target in sorted(targets, key=lambda t: t.name.casefold()):
        if not target.settled:
            unread(target.key, target.name, target.why or "not read completely")
    for key, entry in sorted(repos.items(), key=lambda r: r[1]["name"].casefold()):
        if entry["out_of_scope"] == "unlisted":
            held = sum(not item["closed_at"] for item in entry["items"].values())
            cover["no_longer_listed"].append({"repo": one_line(entry["name"]), "items": held})
        elif key not in listing.repos and not entry["out_of_scope"] and listing.answered:
            unread(key, one_line(entry["name"]), entry["problem"] or "not listed this time")
    return cover


def rows_of(state: dict | None, config: dict, seen: set, became_new: set, now: int) -> list:
    """Every item a person may be shown, in the order they are shown."""
    rows = []
    for key, entry in (state["repos"] if state else {}).items():
        name = one_line(entry["name"])
        if entry["out_of_scope"] or by_pattern(config, name)[0]:
            continue
        for number_text, item in entry["items"].items():
            number, kind = int(number_text), item["kind"]
            # New comes first: closed before anyone looked is still news.
            section = ("new" if item["new"] else "closed" if item["closed_at"]
                       else "activity" if item["changes"] else "open")
            pr = kind == "pr"
            public = {
                "repo": name, "private": entry["private"], "fork": entry["fork"],
                "number": number, "kind": kind, "url": url_of(name, kind, number),
                "title": one_line(item["title"]), "author": one_line(item["author"], 60),
                "who": who_of(config, item), "created": item["created"], "updated": item["updated"],
                "age_days": max(0, int((now - epoch_of(item["created"])) // 86400)),
                "draft": item["draft"], "review": item["review"] if pr else None,
                "review_requested": item["requested"],
                "checks": item["checks"] if pr else None, "new": item["new"],
                "found_this_scan": (key, number) in became_new, "changes": item["changes"],
                "closed_at": item["closed_at"],
                "as_of": None if item["closed_at"] or (key, number) in seen
                else item["seen_at"]}
            rows.append({"section": section, "key": key, "rev": item["rev"],
                         "generation": state["generation"], "public": public})
    order = [section for section, _ in SECTIONS]
    rows.sort(key=lambda r: (order.index(r["section"]), WHO.get(r["public"]["who"], 0),
                             -epoch_of(r["public"]["created"]), r["public"]["repo"].casefold(),
                             r["public"]["number"]))
    return rows


def item_lines(item: dict, now: int) -> list:
    idle = max(0, int((now - epoch_of(item["updated"])) // 86400))
    said = [f"{item['repo']}#{item['number']}", "PR" if item["kind"] == "pr" else "issue",
            f"by {item['author']} ({item['who']})", f"age {item['age_days']}d", f"idle {idle}d"]
    if item["kind"] == "pr":
        said += ["draft"] if item["draft"] else []
        said.append(f"review: {item['review']}")
        if item["review_requested"]:
            said.append("your review requested")
        said.append(f"checks: {item['checks']}")
    if item["changes"]:
        said.append(f"changed: {'; '.join(item['changes'])}")
    if item["closed_at"]:
        said.append(f"NO LONGER OPEN since {item['closed_at']} (new, not shown before)"
                    if item["new"] else f"gone since {item['closed_at']}")
    if item["as_of"]:
        said.append(f"(as of {item['as_of']})")
    return [f"  {'  '.join(said)}", f"      {item['title']}", f"      {item['url']}"]


def failure_lines(cover: dict) -> list:
    lines = []
    for row in cover["unread"]:
        held = f"showing data as of {row['as_of']}" if row["as_of"] else "never read completely"
        lines.append(f"{row['repo']}: {row['reason']} ({held})")
    return [*lines, *cover["listing_incomplete"]]


def named(label: str, values: list) -> str:
    return f"    {label} ({len(values)}): {', '.join(values) if values else 'none'}"


def coverage_lines(account: str, cover: dict) -> list:
    excluded = [f"{row['repo']} (pattern {row['pattern']})" for row in cover["excluded"]]
    gone = [f"{row['repo']} ({plural(row['items'], 'item')} held)"
            for row in cover["no_longer_listed"]]
    return [
        "Coverage",
        f"  Account: {account}",
        f"  Repositories: {cover['listed']} listed, {cover['in_scope']} in scope "
        f"({cover['private']} private), {cover['read_completely']} read completely",
        "  Not covered by choice:",
        named("archived", cover["archived"]),
        named("disabled by GitHub", cover["disabled"]),
        named("excluded", excluded),
        named("not matched by include", cover["not_included"]),
        "  Not covered by failure:",
        *(f"    {line}" for line in failure_lines(cover) or ["none"]),
        f"  Previously seen, no longer listed: {', '.join(gone) if gone else 'none'}",
        "  Organisations:",
        *(f"    {line}" for line in cover["organisations"] or ["nothing to report"]),
        *(f"  {line}" for line in [*cover["token"], *cover["fixed"]]),
    ]


def text_of(doc: dict, new_only: bool, now: int) -> str:
    lines = [f"meute scan: {doc['account']}, {doc['started']}, {doc['verdict']}"]
    if doc["verdict"] == "failed":
        lines.append("The scan failed: nothing was marked as seen.")
    for section, title in SECTIONS[:1] if new_only else SECTIONS:
        items = doc["sections"][section]
        lines += ["", f"{title} ({len(items)})"]
        for item in items:
            lines += item_lines(item, now)
        lines += [] if items else ["  none"]
    return "\n".join([*lines, "", *coverage_lines(doc["account"], doc["coverage"])]) + "\n"


def summary_of(doc: dict) -> str:
    """The timer's journal entry: counts, and what was not covered."""
    sections, cover = doc["sections"], doc["coverage"]
    unseen_gone = sum(bool(item["closed_at"]) for item in sections["new"])
    new = len(sections["new"]) - unseen_gone
    still_open = new + len(sections["activity"]) + len(sections["open"])
    counts = [f"{new} new", f"{len(sections['activity'])} with activity",
              f"{len(sections['closed'])} no longer open"]
    counts += [f"{unseen_gone} new but no longer open"] if unseen_gone else []
    lines = [f"meute scan: {doc['verdict']}: {plural(still_open, 'open item')} "
             f"({', '.join(counts)}); {cover['read_completely']} of "
             f"{plural(cover['in_scope'], 'repository', 'repositories')} read completely"]
    troubles = [*failure_lines(cover), *cover["organisations"], *cover["token"]]
    return "\n".join([*lines, *(f"  {line}" for line in troubles)]) + "\n"


def report(args, account: str, started: int, verdict: str, rows: list, cover: dict) -> None:
    """Write what the shell prints, and which marks printing it would clear."""
    if args.new:
        rows = [row for row in rows if row["section"] == "new"]
    doc = {"version": VERSION, "account": account, "started": iso(started), "verdict": verdict,
           "sections": {section: [r["public"] for r in rows if r["section"] == section]
                        for section, _ in SECTIONS},
           "coverage": cover}
    acks = []
    if args.json:
        items = [row["public"] for row in rows]
        text = json.dumps({**{k: doc[k] for k in ("version", "account", "started", "verdict")},
                           "items": items, "coverage": cover}, indent=1) + "\n"
    elif args.notify:
        text = summary_of(doc)
    else:
        text = text_of(doc, args.new, started)
        marks = {"new": ["new"] if args.new else ["new", "activity"], "activity": ["activity"],
                 "closed": ["closed"]}
        for row in rows:
            if row["section"] not in marks:
                continue
            # The full view has now listed a new item as closed too.
            gone = row["section"] == "new" and row["public"]["closed_at"] and not args.new
            acks.append({"generation": row["generation"], "repo": row["key"],
                         "number": row["public"]["number"], "rev": row["rev"],
                         "marks": marks[row["section"]] + (["closed"] if gone else [])})
    out = Path(args.out)
    (out / "ack.json").write_text(json.dumps(acks), encoding="utf-8")
    (out / "text").write_text(text, encoding="utf-8", errors="replace")


# ---------------------------------------------------------------- commands ---

def config_of(args) -> dict:
    """The --config JSON. Notifications are counts or nothing: no message ever
    names a repository, so a config asking for anything else is refused."""
    config = json.loads(args.config)
    if config.get("notify") not in (None, "counts"):
        raise Fatal("scan.notify must be counts or left out")
    return config


def run(args) -> int:
    config = config_of(args)
    state_dir = Path(args.state_dir)
    clear_temporaries(state_dir)
    state = load(state_dir)
    started = now_epoch()
    waiting = cooling_until(state_dir)
    if waiting > started:
        sys.stderr.write(f"scan: GitHub asked for a wait; no request was made before "
                         f"{iso(waiting)}\n")
        return 1
    now = iso(started)
    gh = Gh(args.budget)
    # One token for every request, pinned or not: the login verified below is
    # the one each later call reads as, whatever `gh auth switch` does meanwhile.
    gh.pin(config["account"])
    api = Api(gh, args.budget)
    try:
        login = api.identify(config["account"])
        if state and state["account"].casefold() != login.casefold():
            raise Refused(f"state/{STATE_NAME} belongs to the account "
                          f"{one_line(state['account'])}, not {login}; it is left as it is: "
                          f"pin `scan.account`, or move state/{STATE_NAME} aside to start a "
                          "new baseline")
        # Said once the token is known to be the ledger's account's (or there is no
        # ledger): `drop` acts on no other scan.
        Path(args.out, "owner").write_text(login)
        return scan_with(api, args, config, state_dir, state, login, started, now)
    finally:
        # Written when throttled, and dropped after a scan that was not.
        remember_cooldown(state_dir, api.cooldown)


def scan_with(api, args, config, state_dir, state, login, started, now) -> int:
    listing = list_repositories(api)
    first = state is None
    targets, became_new, seen = [], set(), set()
    if listing.answered:
        server = iso(listing.server_time or started)
        if first:
            state = {"version": VERSION, "account": login, "baseline_at": server, "sources": {},
                     "last_ok": None, "last_scan": {}, "repos": {}, "queued": [], "seq": 0}
        targets = update_scope(state, listing, config, server, first, now)
        read_repositories(api, targets, login)
        confirm_closures(api, state, targets)
        for target in targets:
            became_new |= merge(state, target, config, now, first)
            seen |= {(target.key, number) for number in target.items}
        note_listing(state, listing, server, now)
        prune(state, started)
    # Queued only while asked for, so turning it on later sends no backlog;
    # dropped also when the listing fails, as nothing else is needed to drop it.
    if state is not None and not config["notify"]:
        state["queued"] = []
    verdict = verdict_of(listing, targets)
    cover = coverage_of(state, listing, targets, config)
    if state is not None:
        state.setdefault("generation", secrets.token_hex(16))
        state["last_scan"] = {"started": now, "finished": iso(now_epoch()), "verdict": verdict,
                              "problems": failure_lines(cover)}
        if verdict != "failed":
            state["last_ok"] = now
        # A first scan that read nothing is no baseline: the next one is.
        if not (first and verdict == "failed"):
            try:
                save(state_dir, state)
            except OSError as exc:
                raise Fatal(f"could not write state/{STATE_NAME}: {exc.strerror}") from exc
    report(args, login, started, verdict, rows_of(state, config, seen, became_new, started),
           cover)
    if verdict == "failed":
        why = failure_lines(cover)
        sys.stderr.write(f"scan: failed{': ' + why[-1] if why else ''}\n")
        return 1
    return 0


def clear(args) -> int:
    """Clear the marks a person was shown, unless something changed them since."""
    state_dir = Path(args.state_dir)
    state = load(state_dir)
    if state is None:
        return 0
    for ack in json.loads(Path(args.acks).read_text(encoding="utf-8")):
        entry = state["repos"].get(ack["repo"])
        number = str(ack["number"])
        item = entry["items"].get(number) if entry else None
        # Revisions restart with a new ledger: a print from another one says nothing.
        if item is None or ack["generation"] != state.get("generation") or item["rev"] != ack["rev"]:
            continue
        if "new" in ack["marks"]:
            item["new"] = False
        if "activity" in ack["marks"]:
            item["changes"] = []
        if "closed" in ack["marks"] and item["closed_at"]:
            forget(entry, number)
    save(state_dir, state)
    return 0


def next_batch(state: dict, config: dict) -> list:
    """The queued items the next message counts. pending and delivered both call
    this under one lock, so they agree. The patterns and own logins are applied
    again, as a failed scan drops nothing. Nothing is counted for a pin that is
    not the ledger's account: those items are someone else's."""
    if config["notify"] != "counts":
        return []
    pin = config["account"]
    if pin is not None and pin.casefold() != state["account"].casefold():
        return []
    repos = state["repos"]
    # A repository no longer listed (access revoked, or gone) is held, not
    # counted: nothing about it goes out until a scan lists it again.
    return [row for row in state["queued"] if row["repo"] in repos
            and not repos[row["repo"]]["out_of_scope"]
            and not by_pattern(config, repos[row["repo"]]["name"])[0]
            and not own_login(config, row["author"])]


def message_for(state: dict, batch: list) -> str:
    """Counts only: no repository, author, title, number or link (D4)."""
    issues = sum(row["kind"] == "issue" for row in batch)
    kinds = [plural(count, word) for count, word in ((issues, "issue"),
                                                     (len(batch) - issues, "PR")) if count]
    repos = len({row["repo"] for row in batch})
    counted = (f"meute scan: {plural(len(batch), 'new item')} from other people "
               f"({', '.join(kinds)}) in {plural(repos, 'repository', 'repositories')}. "
               "See: meute scan")
    # Said with a message that goes anyway; health reports it on its own.
    short = (["The repository list has been incomplete for over 24h, so items may be missing."]
             if lasting_shortfall(state) else [])
    return "\n".join([counted, *short])


def pending(args) -> int:
    config = config_of(args)
    state = load(Path(args.state_dir))
    batch = next_batch(state, config) if state else []
    if batch:
        print(message_for(state, batch))
    return 0


def delivered(args) -> int:
    config = config_of(args)
    state_dir = Path(args.state_dir)
    state = load(state_dir)
    if state is None:
        return 0
    sent = {(row["repo"], row["number"]) for row in next_batch(state, config)}
    if not sent:
        return 0
    state["queued"] = [row for row in state["queued"] if row["repo"] in state["repos"]
                       and (row["repo"], row["number"]) not in sent]
    save(state_dir, state)
    return 0


def drop(args) -> int:
    """Empty the queue after a scan that began with notify on and found it off
    when it ended (lib/scan.sh read the manifest, and read it again to be sure).
    Only for the account that scan verified as its own, and the ledger's: a scan
    that did not get that far has not checked whose queue this is, and one
    pinned to somebody else, at the start or now, is not this ledger's to drop."""
    config = config_of(args)
    if config.get("configured") is not True or config["notify"]:
        return 0
    try:
        owner = Path(args.owner).read_text().strip()
    except OSError:
        return 0
    state_dir = Path(args.state_dir)
    state = load(state_dir)
    if state is None or not state["queued"] or owner.casefold() != state["account"].casefold():
        return 0
    for pin in (config.get("account"), args.started_with or None):
        if pin is not None and pin.casefold() != owner.casefold():
            return 0
    state["queued"] = []
    save(state_dir, state)
    return 0


def health(args) -> int:
    """Tab-separated: the last good scan (epoch or -), the repositories unread
    for over a day, and 1 where the repository list has been short that long."""
    state = load(Path(args.state_dir))
    last, stale = None, 0
    if state:
        last = epoch_of(state.get("last_ok"))
        for entry in state["repos"].values():
            since = epoch_of(entry["unread_since"])
            if not entry["out_of_scope"] and since is not None \
                    and now_epoch() - since > UNREAD_LIMIT:
                stale += 1
    short = int(bool(state) and lasting_shortfall(state))
    print(f"{'-' if last is None else int(last)}\t{stale}\t{short}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="scan.py", allow_abbrev=False)
    sub = parser.add_subparsers(dest="verb", required=True)
    for verb, handler, needs in (("run", run, ("--config", "--out")),
                                 ("clear", clear, ("--acks",)),
                                 ("pending", pending, ("--config",)),
                                 ("delivered", delivered, ("--config",)),
                                 ("drop", drop, ("--config", "--owner")),
                                 ("health", health, ())):
        one = sub.add_parser(verb, allow_abbrev=False)
        one.set_defaults(handler=handler)
        for option in ("--state-dir", *needs):
            one.add_argument(option, required=True)
        if verb == "drop":
            one.add_argument("--started-with", default=None)
        if verb == "run":
            for flag in ("--new", "--json", "--notify"):
                one.add_argument(flag, action="store_true")
            one.add_argument("--budget", type=float, default=BUDGET)
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except Refused as exc:
        sys.stderr.write(f"scan: {exc}\n")
        return 3
    except Fatal as exc:
        sys.stderr.write(f"scan: {exc}\n")
        return 1
    except OSError as exc:
        sys.stderr.write(f"scan: could not read or write {exc.filename}: {exc.strerror}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
