"""lib/scan.py and `meute scan`: the deterministic issue and PR scanner. Every gh
here is a stub; nothing reaches GitHub. All names are invented."""

import base64
import contextlib
import fcntl
import io
import json
import os
import pty
import resource
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import yaml

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE / "lib"))
import gh_triage  # noqa: E402
import manifest  # noqa: E402
import scan  # noqa: E402

NOW = 1_800_000_000
HOUR = 3600
DAY = 86400


def q(path):
    """A path as one shell word: TMPDIR may hold a space."""
    return shlex.quote(str(path))


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# The stub answers the four calls the scanner makes from a world file beside it:
# `auth token`, `api user`, REST pages with -i (status, headers, Link) and
# GraphQL, whose aliases, `first` and `after` it reads out of the query text.
GH_STUB = r'''#!/usr/bin/env python3
import base64, json, os, re, sys, time
from datetime import datetime, timezone
from email.utils import format_datetime

argv = sys.argv[1:]
base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
world = json.load(open(os.path.join(base, "world.json")))
with open(os.path.join(base, "gh.log"), "a") as log:
    log.write(json.dumps(argv) + "\n")
with open(os.path.join(base, "gh.env"), "a") as log:
    log.write(json.dumps(dict(os.environ)) + "\n")
counter = os.path.join(base, "rules.json")
used = json.load(open(counter)) if os.path.exists(counter) else {}


def matching(on, **seen):
    """The rules for this call, each at most `times` times."""
    found = []
    for index, rule in enumerate(world["rules"]):
        if rule["on"] != on:
            continue
        if "path" in rule and rule["path"] != seen.get("path"):
            continue
        if "page" in rule and rule["page"] != seen.get("page"):
            continue
        if "type" in rule and rule["type"] != seen.get("type"):
            continue
        if "repo" in rule and rule["repo"] not in seen.get("repos", []):
            continue
        if "min_aliases" in rule and len(seen.get("repos", [])) < rule["min_aliases"]:
            continue
        if "min_first" in rule and max(seen.get("firsts") or [0]) < rule["min_first"]:
            continue
        if "cursor" in rule and rule["cursor"] != seen.get("cursor"):
            continue
        key = str(index) + ":" + str(world.get("generation", 0))
        if "times" in rule and used.get(key, 0) >= rule["times"]:
            continue
        used[key] = used.get(key, 0) + 1
        found.append(rule)
    json.dump(used, open(counter, "w"))
    return found


def fail(rule):
    if "-i" in argv and "status" in rule:
        sys.stdout.write("HTTP/2.0 %d Error\r\n" % rule["status"])
        for name, value in rule.get("headers", {}).items():
            sys.stdout.write("%s: %s\r\n" % (name, value))
        sys.stdout.write("\r\n")
    sys.stdout.write(rule.get("stdout", ""))
    sys.stderr.write(rule.get("stderr", "gh: failed") + "\n")
    sys.exit(rule.get("exit", 1))


if argv[:2] == ["auth", "token"]:
    token = world.get("tokens", {}).get(argv[-1])
    if "--user" not in argv:
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or token
    if token is None:
        sys.stderr.write("no oauth token found\n")
        sys.exit(1)
    print(token)
    sys.exit(0)

assert argv[0] == "api", argv
if argv[1:5] == ["-i", "-X", "GET", "user"]:
    for rule in matching("user"):
        if "sleep" in rule:
            time.sleep(rule["sleep"])
        fail(rule)
    token = os.environ.get("GH_TOKEN")
    sys.stdout.write("HTTP/2.0 200 OK\r\nContent-Type: application/json; charset=utf-8\r\n\r\n")
    print(json.dumps({"login": world.get("login of " + str(token), world["login"])}))
    sys.exit(0)
if argv[1] == "user":
    # The form an older scan.py identified with; test_every_gh_call_is_a_fixed_read
    # shows this one no longer does.
    for rule in matching("user"):
        fail(rule)
    print(world.get("login of " + str(os.environ.get("GH_TOKEN")), world["login"]))
    sys.exit(0)

fields = {}
for position, word in enumerate(argv):
    if word == "-f":
        name, value = argv[position + 1].split("=", 1)
        fields[name] = value

if argv[1] == "-i":
    path = argv[4]
    page = int(fields.get("page", "1"))
    status, reason, body = 200, "OK", None
    headers = {"Date": format_datetime(datetime.fromtimestamp(world["now"], timezone.utc), usegmt=True),
               "Content-Type": "application/json; charset=utf-8"}
    if world.get("scopes") is not None:
        headers["X-Oauth-Scopes"] = world["scopes"]
    headers.update(world.get("headers", {}).get(path, {}))
    size = world.get("rest_page", 100)
    if path == "user/orgs":
        rows = [{"login": login} for login in world["orgs"]]
    elif path == "user/repos":
        # `gh auth switch` since the scan began: a call without a token of its
        # own now reads the other account's repositories.
        mine = world["user"] if os.environ.get("GH_TOKEN") else world.get("switched", world["user"])
        rows = [world["repos"][key] for key in mine]
    else:
        rows = [world["repos"][key] for key in world["org"].get(path.split("/")[1], [])]
    explicit = world.get("pages", {}).get(path)
    if explicit is not None:
        chunks = [[world["repos"][key] for key in part] for part in explicit]
    else:
        chunks = [rows[i:i + size] for i in range(0, len(rows), size)] or [[]]
    body = chunks[page - 1] if page <= len(chunks) else []
    body = [{k: v for k, v in row.items() if k not in ("issues", "prs", "closed")}
            for row in body]
    if page < len(chunks):
        headers["Link"] = ('<https://api.github.com/%s?page=%d>; rel="next", '
                           '<https://api.github.com/%s?page=%d>; rel="last"'
                           % (path, page + 1, path, len(chunks)))
    code, err = 0, ""
    for rule in matching("rest", path=path, page=page):
        if "sleep" in rule:
            time.sleep(rule["sleep"])
        if "status" in rule:
            status, reason, code = rule["status"], "Error", 1
            body = {"message": rule.get("message", "boom")}
            err = rule.get("stderr", "gh: %s (HTTP %d)" % (body["message"], status))
            headers.update(rule.get("headers", {}))
        elif "stderr" in rule:
            fail(rule)
    sys.stdout.write("HTTP/2.0 %d %s\r\n" % (status, reason))
    for name, value in headers.items():
        sys.stdout.write("%s: %s\r\n" % (name, value))
    sys.stdout.write("\r\n" + json.dumps(body))
    if err:
        sys.stderr.write(err + "\n")
    sys.exit(code)

assert argv[1] == "graphql", argv
query = fields["query"]
found = list(re.finditer(r"(r\d+):repository\(owner:\$(o\d+),name:\$(n\d+)\)\{", query))
asked, lookups = [], {}
for index, match in enumerate(found):
    end = found[index + 1].start() if index + 1 < len(found) else query.index("rateLimit")
    segment = query[match.end():end]
    name = fields[match.group(2)] + "/" + fields[match.group(3)]
    connections = []
    for connection, arguments in re.findall(r"(?<![A-Za-z])(issues|pullRequests)\(states:OPEN([^)]*)\)",
                                            segment):
        first = re.search(r"first:(\d+)", arguments)
        after = re.search(r"after:\$(c\d+)", arguments)
        connections.append((connection, int(first.group(1)) if first else None,
                            fields[after.group(1)] if after else None))
    asked.append((match.group(1), name, connections))
    lookups[match.group(1)] = re.findall(r"(i\d+):issueOrPullRequest\(number:(\d+)\)", segment)
kind = "items" if any(first for _, _, cs in asked for _, first, _ in cs) else "counts"
kind = "confirm" if any(lookups.values()) else kind
rules = matching("graphql", type=kind, repos=[name for _, name, _ in asked],
                 firsts=[first or 0 for _, _, cs in asked for _, first, _ in cs],
                 cursor=any(after for _, _, cs in asked for _, _, after in cs))
for rule in rules:
    if "sleep" in rule:
        time.sleep(rule["sleep"])
    if rule.get("fail"):
        fail(rule)

data, errors = {}, []
by_name = {row["full_name"].lower(): row for row in world["repos"].values()}
for alias, name, connections in asked:
    row = by_name.get(name.lower())
    if row is None or row.get("gone"):
        data[alias] = None
        errors.append({"type": "NOT_FOUND", "path": [alias],
                       "message": "Could not resolve to a Repository with the name '%s'." % name})
        continue
    answer = {"databaseId": row["id"], "nameWithOwner": row["full_name"]}
    for connection, first, after in connections:
        items = sorted(row["issues" if connection == "issues" else "prs"],
                       key=lambda i: (i["createdAt"], i["number"]), reverse=True)
        if first is None:
            answer[connection] = {"totalCount": len(items)}
            continue
        start = int(base64.b64decode(after).decode().split(":")[1]) if after else 0
        part = items[start:start + first]
        nodes = []
        for item in part:
            node = {"number": item["number"], "title": item["title"], "createdAt": item["createdAt"],
                    "updatedAt": item["updatedAt"], "author": item["author"]}
            if connection == "pullRequests":
                node["isDraft"] = item["draft"]
                node["reviewDecision"] = item["decision"]
                node["reviewRequests"] = {"nodes": [
                    {"requestedReviewer": {"__typename": "User", "login": login}}
                    for login in item["requested"]]}
                node["latestOpinionatedReviews"] = {
                    "pageInfo": {"hasNextPage": bool(item.get("more_opinions"))},
                    "nodes": [{"state": s} for s in item["opinions"]]}
                rollup = None if item["checks"] is None else {"state": item["checks"]}
                node["commits"] = {"nodes": [{"commit": {"statusCheckRollup": rollup}}]}
            nodes.append(node)
        end = start + len(part)
        answer[connection] = {
            "totalCount": len(items), "nodes": nodes,
            "pageInfo": {"hasNextPage": end < len(items),
                         "endCursor": base64.b64encode(b"o:%d" % end).decode() if part else None}}
    for field, number in lookups[alias]:
        number = int(number)
        held = {"repository": {"databaseId": row["id"]}}
        if any(item["number"] == number for item in row["issues"] + row["prs"]):
            answer[field] = {**held, "state": "OPEN"}
        elif number in row.get("closed", []):
            answer[field] = {**held, "state": "CLOSED"}
        else:
            answer[field] = None
            errors.append({"type": "NOT_FOUND", "path": [alias, field],
                           "message": "Could not resolve to an issue or pull request with "
                                      "the number of %d." % number})
    data[alias] = answer
remaining = world.get("remaining", 4999)
for rule in rules:
    targets = [(alias, name) for alias, name, _ in asked
               if "repo" not in rule or name == rule["repo"]]
    for alias, name in targets:
        if rule.get("null"):
            data[alias] = None
        if data.get(alias) is None:
            continue
        data[alias].update(rule.get("set", {}))
        for field, changed in rule.get("set_lookup", {}).items():
            if data[alias].get(field):
                data[alias][field].update(changed)
        for connection in ("issues", "pullRequests"):
            held = data[alias].get(connection)
            if held is None:
                continue
            if "omit" in rule and "nodes" in held:
                # Paging missed an open item, and the total agrees with the pages.
                kept = [n for n in held["nodes"] if n["number"] not in rule["omit"]]
                held["totalCount"] -= len(held["nodes"]) - len(kept)
                held["nodes"] = kept
            held.update(rule.get("set_conn", {}))
            for position in rule.get("null_nodes", []):
                if position < len(held.get("nodes", [])):
                    held["nodes"][position] = None
    for template in rule.get("errors", []):
        paths = [None]
        if "path" in template:
            # An error inside a connection belongs only to aliases that asked for it.
            wanted = template["path"][1] if len(template["path"]) > 1 else None
            holding = [alias for alias, _ in targets
                       if wanted not in ("issues", "pullRequests")
                       or any(c[0] == wanted for a, _, cs in asked if a == alias for c in cs)]
            paths = ([[alias if part == "{alias}" else part for part in template["path"]]
                      for alias in holding] if "{alias}" in template["path"] else [template["path"]])
        for path in paths:
            error = {k: v for k, v in template.items() if k != "path"}
            if path is not None:
                error["path"] = path
            errors.append(error)
    remaining = rule.get("remaining", remaining)
data["rateLimit"] = {"cost": 1, "remaining": remaining, "resetAt": "2027-01-15T09:00:00Z"}
body = {"data": data}
if errors:
    body["errors"] = errors
if "-i" in argv:
    sys.stdout.write("HTTP/2.0 200 OK\r\nContent-Type: application/json\r\n\r\n")
print(json.dumps(body))
if errors:
    sys.stderr.write("gh: " + errors[0].get("message", "error") + "\n")
    sys.exit(1)
'''

PINNED = "fixture-pinned-credential-0123456789abcdefghij"
ACTIVE = "fixture-active-credential-0123456789abcdefghij"


class World:
    def __init__(self):
        self.data = {"login": "me", "scopes": "repo, read:org", "orgs": [], "user": [], "org": {},
                     "repos": {}, "headers": {}, "rules": [], "now": NOW,
                     "tokens": {"github.com": ACTIVE}}
        self.ids = 100

    def repo(self, name, user=True, org=None, private=False, fork=False, archived=False,
             disabled=False):
        self.ids += 1
        key = str(self.ids)
        self.data["repos"][key] = {"id": self.ids, "full_name": name, "private": private,
                                   "fork": fork, "archived": archived, "disabled": disabled,
                                   "issues": [], "prs": []}
        if user:
            self.data["user"].append(key)
        if org:
            if org not in self.data["orgs"]:
                self.data["orgs"].append(org)
            self.data["org"].setdefault(org, []).append(key)
        return name

    def key(self, name):
        return next(k for k, row in self.data["repos"].items() if row["full_name"] == name)

    def row(self, name):
        return self.data["repos"][self.key(name)]

    def issue(self, name, number, author="alice", created=NOW - 10 * DAY, updated=None,
              title=None, typename="User"):
        item = {"number": number, "title": title or f"Title {number}",
                "createdAt": iso(created), "updatedAt": iso(updated or created),
                "author": None if author is None else {"__typename": typename, "login": author}}
        self.row(name)["issues"].append(item)
        return item

    def pr(self, name, number, draft=False, decision=None, requested=(), opinions=(),
           checks="SUCCESS", **kw):
        item = self.issue(name, number, **kw)
        self.row(name)["issues"].remove(item)
        item.update(draft=draft, decision=decision, requested=list(requested),
                    opinions=list(opinions), checks=checks)
        self.row(name)["prs"].append(item)
        return item

    def item(self, name, number):
        row = self.row(name)
        return next(i for i in row["issues"] + row["prs"] if i["number"] == number)

    def close(self, name, number):
        row = self.row(name)
        row.setdefault("closed", []).append(number)
        for kind in ("issues", "prs"):
            row[kind] = [i for i in row[kind] if i["number"] != number]

    def rule(self, on="graphql", **rule):
        self.data["rules"].append({"on": on, **rule})

    def heal(self):
        self.data["rules"] = []
        self.data["headers"] = {}
        self.data["generation"] = self.data.get("generation", 0) + 1


class Result:
    def __init__(self, code, text, err, acks):
        self.code, self.text, self.err, self.acks = code, text, err, acks

    @property
    def doc(self):
        return json.loads(self.text)

    @property
    def items(self):
        return {f"{i['repo']}#{i['number']}": i for i in self.doc["items"]}

    @property
    def new(self):
        return sorted(key for key, i in self.items.items() if i["new"])

    @property
    def found(self):
        return sorted(key for key, i in self.items.items() if i["found_this_scan"])

    @property
    def coverage(self):
        return self.doc["coverage"]

    def unread(self):
        return {row["repo"]: row["reason"] for row in self.coverage["unread"]}


class Fixture:
    def __init__(self, test):
        temp = tempfile.TemporaryDirectory()
        test.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.state_dir = self.dir / "state"
        self.state_dir.mkdir()
        self.bin = self.dir / "stub"
        self.bin.mkdir()
        (self.bin / "gh").write_text(GH_STUB)
        (self.bin / "gh").chmod(0o755)
        self.world = World()
        self.now = NOW
        self.config = {"configured": True, "account": None, "include": ["*/*"], "exclude": [],
                       "own_logins": [], "calendar": "hourly", "notify": None}
        self.runs = 0

    def cool_off(self):
        (self.state_dir / "scan-cooldown").unlink(missing_ok=True)

    def later(self, seconds=HOUR):
        self.now += seconds
        return self.now

    def env(self, **extra):
        server = self.world.data.get("server_now", self.now)
        self.world.data["now"] = server
        (self.dir / "world.json").write_text(json.dumps(self.world.data))
        return {"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                "MEUTE_NOW": str(self.now), **extra}

    def call(self, *argv, env=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env(**(env or {}))), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = scan.main(list(argv))
        return code, stdout.getvalue(), stderr.getvalue()

    def run(self, *flags, env=None, budget=None, **config):
        self.runs += 1
        out = self.dir / f"out{self.runs}"
        out.mkdir()
        argv = ["run", "--state-dir", str(self.state_dir), "--config",
                json.dumps({**self.config, **config}), "--out", str(out), *flags]
        if budget is not None:
            argv += ["--budget", str(budget)]
        code, _, err = self.call(*argv, env=env)
        text = (out / "text").read_text() if (out / "text").exists() else ""
        acks = out / "ack.json"
        return Result(code, text, err, json.loads(acks.read_text()) if acks.exists() else [])

    def scan(self, *flags, **kw):
        return self.run("--json", *flags, **kw)

    def clear(self, acks):
        path = self.dir / "acks.json"
        path.write_text(json.dumps(acks))
        return self.call("clear", "--state-dir", str(self.state_dir), "--acks", str(path))

    def view(self, *flags, **config):
        """What a person on a terminal does: look, and have the marks cleared."""
        result = self.run(*flags, **config)
        self.clear(result.acks)
        return result

    def pending(self, **config):
        code, out, _ = self.call("pending", "--state-dir", str(self.state_dir), "--config",
                                 json.dumps({**self.config, **config}))
        assert code == 0
        return out.strip()

    def delivered(self, **config):
        code, _, _ = self.call("delivered", "--state-dir", str(self.state_dir), "--config",
                               json.dumps({**self.config, **config}))
        assert code == 0

    def state(self):
        return json.loads((self.state_dir / "scan.json").read_text())

    def queued(self):
        """The queued notifications as owner/name#number, in queue order."""
        state = self.state()
        return [f"{state['repos'][row['repo']]['name']}#{row['number']}"
                for row in state["queued"]]

    def entry(self, name):
        return next(r for r in self.state()["repos"].values() if r["name"] == name)

    def calls(self):
        log = self.dir / "gh.log"
        return [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []

    def forget_calls(self):
        (self.dir / "gh.log").unlink(missing_ok=True)

    def queries(self, kind=None):
        found = []
        for argv in self.calls():
            if argv[1] != "graphql":
                continue
            query = next(a for a in argv if a.startswith("query="))
            asks = ("confirm" if "issueOrPullRequest" in query
                    else "items" if "orderBy" in query else "counts")
            if kind is None or kind == asks:
                found.append(argv)
        return found


def variables(argv):
    out = {}
    for position, word in enumerate(argv):
        if word == "-f":
            name, value = argv[position + 1].split("=", 1)
            out[name] = value
    return out


def asked(argv):
    """The repositories one GraphQL call names."""
    fields = variables(argv)
    return [f"{fields[f'o{i}']}/{fields[f'n{i}']}" for i in range(len(fields))
            if f"o{i}" in fields]


class Case(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture(self)
        self.world = self.fx.world

    def simple(self):
        self.world.repo("me/app", private=True)
        self.world.issue("me/app", 1)
        self.world.issue("me/app", 2)
        self.world.repo("me/lib")
        self.world.issue("me/lib", 5)

    def file(self, repo, number, **kw):
        """A new item, filed now."""
        kw.setdefault("created", self.fx.now - 60)
        return self.world.issue(repo, number, **kw)


class ScopeTest(Case):
    def test_private_fork_collaborator_and_org_repositories_are_all_scanned(self):
        self.world.repo("me/app", private=True)
        self.world.repo("me/forked", fork=True)
        self.world.repo("friend/shared")
        self.world.repo("acme/lib", org="acme")
        self.world.repo("acme/hidden", user=False, org="acme")
        for number, name in enumerate(["me/app", "me/forked", "friend/shared", "acme/lib",
                                       "acme/hidden"], 1):
            self.world.issue(name, number)
        result = self.fx.scan()
        self.assertEqual((result.code, result.doc["verdict"]), (0, "complete"))
        self.assertEqual(sorted(result.items),
                         ["acme/hidden#5", "acme/lib#4", "friend/shared#3", "me/app#1",
                          "me/forked#2"])
        cover = result.coverage
        self.assertEqual((cover["listed"], cover["in_scope"], cover["read_completely"],
                          cover["private"]), (5, 5, 5, 1))
        self.assertTrue(result.items["me/forked#2"]["fork"])
        self.assertTrue(result.items["me/app#1"]["private"])

    def test_repositories_left_out_are_named_with_the_reason_and_never_queried(self):
        self.world.repo("me/app")
        self.world.repo("me/old", archived=True)
        self.world.repo("me/blocked", disabled=True)
        self.world.repo("acme/legacy-one", org="acme")
        self.world.repo("stranger/tool")
        result = self.fx.scan(include=["me/*", "acme/*"], exclude=["acme/legacy-*"])
        cover = result.coverage
        self.assertEqual(cover["archived"], ["me/old"])
        self.assertEqual(cover["disabled"], ["me/blocked"])
        self.assertEqual(cover["excluded"],
                         [{"repo": "acme/legacy-one", "pattern": "acme/legacy-*"}])
        self.assertEqual(cover["not_included"], ["stranger/tool"])
        self.assertEqual((cover["listed"], cover["in_scope"], result.doc["verdict"]),
                         (5, 1, "complete"))
        self.assertEqual({name for q in self.fx.queries() for name in asked(q)}, {"me/app"})
        text = self.fx.run(include=["me/*", "acme/*"], exclude=["acme/legacy-*"]).text
        for line in ("me/old", "me/blocked", "acme/legacy-one (pattern acme/legacy-*)",
                     "stranger/tool"):
            self.assertIn(line, text)

    def test_patterns_ignore_case_match_each_half_and_exclude_wins(self):
        self.world.repo("Me/App")
        self.world.repo("Me/App-Mirror")
        self.world.repo("meow/app")
        result = self.fx.scan(include=["me/*"], exclude=["*/*-mirror", "ME/nothing"])
        cover = result.coverage
        self.assertEqual(cover["not_included"], ["meow/app"])
        self.assertEqual([r["repo"] for r in cover["excluded"]], ["Me/App-Mirror"])
        self.assertEqual(cover["in_scope"], 1)

    def test_a_star_does_not_cross_the_slash(self):
        self.assertFalse(scan.matches("m*p", "me/app"))
        self.assertTrue(scan.matches("m?/a*", "me/app"))

    def test_pages_are_followed_by_the_link_header_not_by_their_size(self):
        names = [self.world.repo(f"me/r{i}") for i in range(3)]
        self.world.data["pages"] = {"user/repos": [[self.world.key(names[0])],
                                                   [self.world.key(n) for n in names[1:]]]}
        self.assertEqual(self.fx.scan().coverage["listed"], 3)
        pages = [variables(c)["page"] for c in self.fx.calls() if "user/repos" in c]
        self.assertEqual(pages, ["1", "2"])

    def test_a_repository_on_two_pages_and_two_sources_counts_once(self):
        self.world.repo("acme/lib", org="acme")
        key = self.world.key("acme/lib")
        self.world.data["pages"] = {"user/repos": [[key], [key]]}
        self.world.issue("acme/lib", 1)
        result = self.fx.scan()
        self.assertEqual((result.coverage["listed"], len(result.items)), (1, 1))
        self.assertEqual(asked(self.fx.queries("counts")[0]), ["acme/lib"])

    def test_a_source_that_never_ends_stops_at_the_page_cap(self):
        self.world.repo("me/app")
        self.world.data["pages"] = {"user/repos": [[self.world.key("me/app")]] * 60}
        result = self.fx.scan()
        self.assertEqual(result.doc["verdict"], "partial")
        self.assertIn("after page 50", " ".join(result.coverage["listing_incomplete"]))
        self.assertEqual(sum("user/repos" in c for c in self.fx.calls()), 50)
        self.assertNotIn("user", self.fx.state()["sources"])

    def test_results_withheld_for_single_sign_on_are_reported(self):
        self.simple()
        self.world.data["headers"] = {"user/repos": {
            "X-Github-Sso": "partial-results; organizations=111,222"}}
        result = self.fx.scan()
        self.assertEqual(result.doc["verdict"], "partial")
        said = " ".join(result.coverage["organisations"])
        self.assertIn("2 organisation", said)
        # scan.json holds a random hex generation id that can contain "111" by chance, so match the
        # organisation id as a whole number only.
        whole = re.compile(r"(?<![0-9A-Za-z])111(?![0-9A-Za-z])")
        self.assertIsNone(whole.search(result.text))
        self.assertIsNone(whole.search((self.fx.state_dir / "scan.json").read_text()))

    def test_a_token_without_the_repo_scope_is_partial(self):
        self.simple()
        for scopes in ("read:org, public_repo", ""):
            self.world.data["scopes"] = scopes
            result = self.fx.scan()
            self.assertEqual(result.doc["verdict"], "partial", scopes)
            self.assertIn("lacks the repo scope", " ".join(result.coverage["token"]))

    def test_no_scopes_header_is_never_complete(self):
        # A fine-grained token: GitHub answers user/orgs with 200 and an empty
        # list, so no organisation can be known to be missing.
        self.simple()
        self.world.data["scopes"] = None
        result = self.fx.scan()
        self.assertEqual((result.code, result.doc["verdict"]), (0, "partial"))
        self.assertIn("fine-grained or app token", " ".join(result.coverage["token"]))
        self.assertIn("organisations", " ".join(result.coverage["listing_incomplete"]))

    def test_a_token_that_loses_the_repo_scope_hides_nothing(self):
        self.simple()
        self.fx.scan()
        self.world.data["scopes"] = "public_repo"
        self.world.data["user"] = [self.world.key("me/lib")]
        self.fx.later()
        result = self.fx.scan()
        self.assertIn("me/app#1", result.items)
        self.assertEqual(result.coverage["no_longer_listed"], [])
        self.assertIsNone(self.fx.entry("me/app")["out_of_scope"])

    def test_an_organisation_with_no_repositories_is_named_and_not_partial(self):
        self.simple()
        self.world.data["orgs"] = ["emptyorg"]
        result = self.fx.scan()
        self.assertEqual(result.doc["verdict"], "complete")
        self.assertIn("emptyorg", " ".join(result.coverage["organisations"]))

    def test_unusable_names_never_reach_a_command_line(self):
        self.world.repo("me/app")
        self.world.repo("-evil/x")
        self.world.repo("me/bad name --jq=x")
        self.world.data["orgs"] = ["../../user", "--paginate"]
        result = self.fx.scan()
        self.assertEqual(result.doc["verdict"], "partial")
        words = [w for argv in self.fx.calls() for w in argv]
        for bad in ("evil", "bad name", "../", "--paginate"):
            self.assertFalse([w for w in words if bad in w], bad)
        self.assertIn("unusable", json.dumps(result.coverage))

    def test_a_failed_organisation_check_is_said(self):
        self.simple()
        self.world.rule("rest", path="user/orgs", status=500)
        result = self.fx.scan()
        self.assertEqual(result.doc["verdict"], "partial")
        self.assertIn("organisation check failed", " ".join(result.coverage["organisations"]))

    def test_the_fixed_limits_of_coverage_are_always_said(self):
        self.simple()
        text = self.fx.run().text
        for line in ("Only repositories this token can see are covered",
                     "may not appear at all",
                     "you opened in other people's repositories are not covered"):
            self.assertIn(line, text)


class CommandLineTest(Case):
    def test_every_gh_call_is_a_fixed_read(self):
        self.world.repo("acme/lib", org="acme", private=True)
        for number in range(1, 151):
            self.world.issue("acme/lib", number)
        self.world.pr("acme/lib", 500)
        self.fx.scan()
        calls = self.fx.calls()
        self.assertTrue(calls)
        # The token every later call holds, looked up first.
        self.assertEqual(calls[0], ["auth", "token", "--hostname", "github.com"])
        for argv in calls[1:]:
            self.assertEqual(argv[0], "api", argv)
            self.assertEqual(argv[argv.index("--hostname") + 1], "github.com", argv)
            for word in argv:
                self.assertNotIn(word, ("-F", "--field", "--method", "--input", "--paginate"))
                self.assertNotIn("mutation", word)
            if argv[1] == "-i":
                self.assertEqual(argv[2:4], ["-X", "GET"], argv)
                self.assertRegex(argv[4], r"^(user|user/repos|user/orgs|orgs/acme/repos)$")
            else:
                self.assertEqual(argv[1], "graphql", argv)
                self.assertTrue(variables(argv)["query"].startswith("query"))
                self.assertNotIn("-X", argv)
        self.assertEqual(len([c for c in calls if "orgs/acme/repos" in c]), 1)

    def test_the_fixed_listing_arguments(self):
        self.world.repo("me/app")
        self.fx.scan()
        listing = next(c for c in self.fx.calls() if "user/repos" in c)
        self.assertEqual(variables(listing), {
            "affiliation": "owner,collaborator,organization_member", "sort": "created",
            "direction": "asc", "per_page": "100", "page": "1"})

    def pin(self, login="me"):
        self.world.data["tokens"] = {"me": PINNED}
        self.world.data[f"login of {PINNED}"] = login
        self.world.data["login"] = "ambient-user"

    def test_a_pinned_scan_runs_as_that_account_alone(self):
        self.simple()
        self.pin()
        ambient = {"GH_TOKEN": "fixture-ambient", "GH_HOST": "ghe.example.invalid",
                   "GH_DEBUG": "api", "HTTPS_PROXY": "http://proxy.invalid:1"}
        result = self.fx.scan(account="me", env=ambient)
        self.assertEqual((result.code, result.doc["account"]), (0, "me"))
        envs = [json.loads(l) for l in (self.fx.dir / "gh.env").read_text().splitlines()]
        for env in envs[1:]:
            self.assertEqual(env["GH_TOKEN"], PINNED)
            self.assertNotIn("GH_DEBUG", env)
            self.assertNotIn("HTTPS_PROXY", env)

    def test_another_login_reads_nothing(self):
        self.simple()
        self.pin(login="somebody-else")
        result = self.fx.scan(account="me")
        # 3, like a state that is someone else's: the shell sends nothing queued.
        self.assertEqual(result.code, 3)
        self.assertIn("authenticates as somebody-else", result.err)
        self.assertEqual([c[:2] for c in self.fx.calls()], [["auth", "token"], ["api", "-i"]])
        self.assertFalse((self.fx.state_dir / "scan.json").exists())

    def test_the_token_reaches_no_file_or_output(self):
        self.simple()
        self.pin()
        self.world.issue("me/app", 3, title=f"leak {PINNED}", author="alice")
        self.world.data["headers"] = {"user/repos": {"X-Echo": PINNED}}
        self.world.rule(type="items", repo="me/lib", fail=True, stderr=f"gh: bad {PINNED}")
        with mock.patch.object(scan, "UNIT_LIMIT", 1):
            result = self.fx.scan(account="me")
        self.assertIn("[REDACTED]", result.unread()["me/lib"])
        kept = (self.fx.state_dir / "scan.json").read_text()
        for text in (result.text, result.err, kept):
            self.assertNotIn(PINNED, text)
        self.assertIn("[REDACTED]", kept)

    def test_debug_and_forced_terminal_variables_are_dropped_unpinned(self):
        self.simple()
        self.fx.scan(env={"GH_DEBUG": "api", "DEBUG": "1", "GH_FORCE_TTY": "1",
                          "CLICOLOR_FORCE": "1"})
        for line in (self.fx.dir / "gh.env").read_text().splitlines():
            self.assertFalse({"GH_DEBUG", "DEBUG", "GH_FORCE_TTY", "CLICOLOR_FORCE"}
                             & set(json.loads(line)))

    def test_an_account_switch_mid_scan_reads_nothing_of_the_other_account(self):
        self.simple()
        self.world.repo("work/internal", user=False, private=True)
        self.world.issue("work/internal", 11)
        # Whatever is active once the login is known is someone else.
        self.world.data["switched"] = [self.world.key("work/internal")]
        result = self.fx.scan()
        self.assertEqual(result.code, 0, result.err)
        self.assertNotIn("work/internal#11", result.items)
        self.assertNotIn("work/internal", (self.fx.state_dir / "scan.json").read_text())
        envs = [json.loads(l) for l in (self.fx.dir / "gh.env").read_text().splitlines()]
        self.assertEqual(self.fx.calls()[0][:2], ["auth", "token"])
        for env in envs[1:]:
            self.assertEqual(env["GH_TOKEN"], ACTIVE)
        for text in (result.text, result.err, (self.fx.state_dir / "scan.json").read_text()):
            self.assertNotIn(ACTIVE, text)
        self.assertFalse(any(ACTIVE in arg for argv in self.fx.calls() for arg in argv))

    def test_an_exported_token_is_the_one_held(self):
        self.simple()
        self.world.data["login of fixture-exported"] = "me"
        self.assertEqual(self.fx.scan(env={"GH_TOKEN": "fixture-exported"}).code, 0)
        envs = [json.loads(l) for l in (self.fx.dir / "gh.env").read_text().splitlines()]
        self.assertEqual({env["GH_TOKEN"] for env in envs[1:]}, {"fixture-exported"})

    def test_no_active_token_reads_nothing(self):
        self.simple()
        self.world.data["tokens"] = {}
        result = self.fx.scan()
        self.assertEqual(result.code, 1)
        self.assertIn("gh auth status", result.err)
        self.assertEqual([c[:2] for c in self.fx.calls()], [["auth", "token"]])

    def test_a_rate_limit_on_identification_starts_the_cooldown(self):
        self.simple()
        self.world.rule("user", stderr="gh: API rate limit exceeded for user (HTTP 403)")
        first = self.fx.scan()
        self.assertEqual(first.code, 1)
        self.assertTrue((self.fx.state_dir / "scan-cooldown").exists())
        self.fx.forget_calls()
        second = self.fx.scan()
        self.assertEqual(second.code, 1)
        self.assertIn("GitHub asked for a wait", second.err)
        self.assertEqual(self.fx.calls(), [])

    def test_an_identification_refused_with_http_429_starts_the_cooldown(self):
        self.simple()
        self.world.rule("user", stderr="gh: Too Many Requests (HTTP 429)")
        self.assertEqual(self.fx.scan().code, 1)
        self.assertTrue((self.fx.state_dir / "scan-cooldown").exists())

    def cooldown(self):
        return int((self.fx.state_dir / "scan-cooldown").read_text())

    def test_identification_honours_retry_after_on_a_429(self):
        self.simple()
        self.world.rule("user", status=429, headers={"Retry-After": "1800"},
                        stderr="gh: Too Many Requests (HTTP 429)")
        self.assertEqual(self.fx.scan().code, 1)
        self.assertEqual(self.cooldown(), NOW + 1800)

    def test_identification_refused_for_rate_by_a_403_waits_as_told(self):
        self.simple()
        for headers, until in (({"Retry-After": "1800"}, NOW + 1800),
                               ({"X-RateLimit-Remaining": "0",
                                 "X-RateLimit-Reset": str(NOW + 2400)}, NOW + 2400)):
            self.fx.cool_off()
            self.world.rule("user", status=403, headers=headers, times=1,
                            stderr="gh: You have exceeded a secondary rate limit (HTTP 403)")
            self.assertEqual(self.fx.scan().code, 1, headers)
            self.assertEqual(self.cooldown(), until, headers)

    def test_identification_refused_by_another_403_starts_no_cooldown(self):
        self.simple()
        self.world.rule("user", status=403, stderr="gh: Resource not accessible (HTTP 403)")
        self.assertEqual(self.fx.scan().code, 1)
        self.assertFalse((self.fx.state_dir / "scan-cooldown").exists())

    def test_another_account_than_the_states_is_refused(self):
        self.simple()
        self.fx.scan()
        before = (self.fx.state_dir / "scan.json").read_bytes()
        self.world.data["login"] = "other-login"
        self.fx.forget_calls()
        result = self.fx.scan()
        self.assertEqual(result.code, 3)
        self.assertIn("state/scan.json", result.err)
        self.assertEqual((self.fx.state_dir / "scan.json").read_bytes(), before)
        self.assertEqual([c[:2] for c in self.fx.calls()], [["auth", "token"], ["api", "-i"]])

    def test_the_same_account_in_another_case_is_the_same(self):
        self.simple()
        self.fx.scan()
        self.world.data["login"] = "Me"
        self.assertEqual(self.fx.scan().code, 0)

    def test_identification_failing_changes_nothing(self):
        self.simple()
        self.fx.scan()
        before = (self.fx.state_dir / "scan.json").read_bytes()
        self.world.rule("user", stderr="gh: boom")
        result = self.fx.scan()
        self.assertEqual(result.code, 1)
        self.assertEqual((self.fx.state_dir / "scan.json").read_bytes(), before)


class ClassificationTest(Case):
    def test_who_opened_it(self):
        self.world.repo("me/app")
        self.world.issue("me/app", 1, author="alice")
        self.world.issue("me/app", 2, author="ME")
        self.world.issue("me/app", 3, author="renovate", typename="Bot")
        self.world.issue("me/app", 4, author="helper[bot]")
        self.world.issue("me/app", 5, author=None)
        self.world.issue("me/app", 6, author="bad login\x1b[31m")
        items = self.fx.scan().items
        who = {n: (items[f"me/app#{n}"]["who"], items[f"me/app#{n}"]["author"])
               for n in range(1, 7)}
        self.assertEqual(who, {1: ("other", "alice"), 2: ("us", "ME"), 3: ("bot", "renovate"),
                               4: ("bot", "helper[bot]"), 5: ("other", "ghost"),
                               6: ("other", "?")})

    def test_review_state_and_requests(self):
        self.world.repo("me/app")
        self.world.pr("me/app", 1, decision="APPROVED")
        self.world.pr("me/app", 2, decision="REVIEW_REQUIRED", requested=["Me"])
        self.world.pr("me/app", 3, opinions=["APPROVED", "CHANGES_REQUESTED"])
        self.world.pr("me/app", 4, opinions=["APPROVED"], requested=["bob"])
        self.world.pr("me/app", 5, draft=True)
        items = self.fx.scan().items
        got = [(items[f"me/app#{n}"]["review"], items[f"me/app#{n}"]["review_requested"],
                items[f"me/app#{n}"]["draft"]) for n in range(1, 6)]
        self.assertEqual(got, [("approved", False, False), ("review_required", True, False),
                               ("changes_requested", False, False), ("approved", False, False),
                               ("none", False, True)])

    def test_reviews_cut_short_keep_the_last_known_state(self):
        self.world.repo("me/app")
        self.world.pr("me/app", 1, opinions=["CHANGES_REQUESTED"])
        self.assertEqual(self.fx.scan().items["me/app#1"]["review"], "changes_requested")
        self.fx.later()
        self.world.item("me/app", 1).update(opinions=["APPROVED"] * 10, more_opinions=True)
        item = self.fx.scan().items["me/app#1"]
        self.assertEqual((item["review"], item["changes"]), ("changes_requested", []))

    def test_check_states(self):
        self.world.repo("me/app")
        states = ["SUCCESS", "FAILURE", "ERROR", "PENDING", "EXPECTED", None, "SOMETHING"]
        for number, state in enumerate(states, 1):
            self.world.pr("me/app", number, checks=state)
        items = self.fx.scan().items
        self.assertEqual([items[f"me/app#{n}"]["checks"] for n in range(1, 8)],
                         ["passing", "failing", "failing", "pending", "pending", "none",
                          "unknown"])

    def test_an_issue_and_a_pull_request(self):
        self.world.repo("me/app")
        self.world.issue("me/app", 1, created=NOW - 3 * DAY - 5, updated=NOW - DAY - 5)
        self.world.pr("me/app", 2)
        items = self.fx.scan().items
        one, two = items["me/app#1"], items["me/app#2"]
        self.assertEqual((one["kind"], one["age_days"], one["review"], one["checks"]),
                         ("issue", 3, None, None))
        self.assertEqual(one["url"], "https://github.com/me/app/issues/1")
        self.assertEqual((two["kind"], two["url"]), ("pr", "https://github.com/me/app/pull/2"))
        text = self.fx.run().text
        self.assertIn("age 3d", text)
        self.assertIn("idle 1d", text)


def weight(argv):
    query = variables(argv)["query"]
    total, units = 0, 0
    for part in query.split(":repository(")[1:]:
        for name, factor in (("issues(states:OPEN,first:", 1),
                             ("pullRequests(states:OPEN,first:", 4)):
            if name in part:
                total += factor * int(part.split(name)[1].split(",")[0])
                units += 1
    return total, units


class PackingTest(Case):
    def fill(self, name, issues=0, prs=0):
        self.world.repo(name)
        for number in range(1, issues + 1):
            self.world.issue(name, number, created=NOW - 20 * DAY + number)
        for number in range(1, prs + 1):
            self.world.pr(name, 10000 + number, created=NOW - 20 * DAY + number)

    def test_no_query_is_over_weight_or_over_twenty_units(self):
        self.fill("me/busy", issues=230, prs=120)
        for index in range(30):
            self.fill(f"me/small{index:02}", issues=1, prs=1)
        result = self.fx.scan()
        self.assertEqual((result.doc["verdict"], len(result.items)), ("complete", 410))
        sizes = [weight(q) for q in self.fx.queries("items")]
        self.assertTrue(all(w <= 200 and 1 <= u <= 20 for w, u in sizes), sizes)

    def test_a_continuation_goes_alone_and_follows_the_cursor(self):
        self.fill("me/busy", issues=250)
        self.assertEqual(len(self.fx.scan().items), 250)
        queries = self.fx.queries("items")
        self.assertEqual(len(queries), 3)
        self.assertEqual([variables(q).get("c0") for q in queries],
                         [None, base64.b64encode(b"o:100").decode(),
                          base64.b64encode(b"o:200").decode()])

    def test_counts_go_fifty_to_a_query(self):
        for index in range(120):
            self.world.repo(f"me/r{index:03}")
        self.fx.scan()
        self.assertEqual([len(asked(q)) for q in self.fx.queries("counts")], [50, 50, 20])
        self.assertEqual(self.fx.queries("items"), [])

    def test_a_repository_over_a_cap_is_read_in_part_and_closes_nothing(self):
        self.fill("me/busy", issues=140)
        self.fx.scan()
        for number in range(141, 161):
            self.file("me/busy", number)
        self.fx.later()
        with mock.patch.object(scan, "ISSUE_CAP", 150):
            result = self.fx.scan()
        self.assertEqual(result.doc["verdict"], "partial")
        self.assertIn("150", result.unread()["me/busy"])
        self.assertEqual(len(result.new), 20)
        self.assertEqual([i for i in result.items.values() if i["closed_at"]], [])
        self.assertEqual(len(result.items), 160)

    def test_a_resource_limit_splits_the_query(self):
        for name in ("me/a", "me/b", "me/c"):
            self.fill(name, issues=3)
        self.world.rule(type="items", min_aliases=2, errors=[{
            "type": "RESOURCE_LIMITS_EXCEEDED", "message": "Resource limits for this query exceeded.",
            "path": ["{alias}", "issues", "nodes", 0, "author"]}])
        result = self.fx.scan()
        self.assertEqual((result.doc["verdict"], len(result.items)), ("complete", 9))
        self.assertEqual([len(asked(q)) for q in self.fx.queries("items")], [3, 1, 2, 1, 1])

    def test_the_one_unit_a_shared_query_could_not_fit_is_asked_alone(self):
        # GitHub's limit is for the whole query: a small connection that came
        # last must be retried by itself, not given up for being small.
        for name in ("me/a", "me/b", "me/c"):
            self.fill(name, issues=3)
        self.world.rule(type="items", repo="me/c", min_aliases=2, errors=[{
            "type": "RESOURCE_LIMITS_EXCEEDED", "message": "Resource limits for this query exceeded.",
            "path": ["{alias}", "issues", "nodes", 2, "author"]}])
        result = self.fx.scan()
        self.assertEqual((result.doc["verdict"], len(result.items)), ("complete", 9))
        self.assertEqual([asked(q) for q in self.fx.queries("items")],
                         [["me/a", "me/b", "me/c"], ["me/c"]])

    def test_a_gateway_error_splits_then_halves_the_page(self):
        self.fill("me/a", issues=80)
        self.fill("me/b", issues=80)
        self.world.rule(type="items", min_first=41, fail=True, stderr="gh: HTTP 504")
        result = self.fx.scan()
        self.assertEqual((result.doc["verdict"], len(result.items)), ("complete", 160))

    def test_github_giving_up_on_a_query_splits_it(self):
        self.fill("me/a", issues=2)
        self.fill("me/b", issues=2)
        self.world.rule(type="items", min_aliases=2, errors=[{
            "message": "Something went wrong while executing your query."}])
        self.assertEqual(self.fx.scan().doc["verdict"], "complete")

    def test_a_timeout_splits(self):
        self.fill("me/a", issues=2)
        self.fill("me/b", issues=2)
        self.world.rule(type="items", min_aliases=2, sleep=3)
        with mock.patch.object(gh_triage, "CALL_TIMEOUT", 1.0):
            self.assertEqual(self.fx.scan().doc["verdict"], "complete")

    def test_a_page_stops_halving_at_ten(self):
        self.fill("me/a", issues=100)
        self.world.rule(type="items", fail=True, stderr="gh: HTTP 502")
        result = self.fx.scan()
        firsts = [weight(q)[0] for q in self.fx.queries("items")]
        self.assertEqual(firsts, [100, 50, 25, 12, 10])
        self.assertEqual(result.doc["verdict"], "failed")
        self.assertEqual(result.code, 1)

    def test_other_errors_are_not_split(self):
        self.fill("me/a", issues=2)
        self.fill("me/b", issues=2)
        self.world.rule(type="items", fail=True, stderr="gh: Server Error (HTTP 500)")
        result = self.fx.scan()
        self.assertEqual(len(self.fx.queries("items")), 1)
        self.assertEqual(set(result.unread()), {"me/a", "me/b"})
        self.assertIn("HTTP 500", result.unread()["me/a"])

    def test_three_failures_in_a_row_end_the_github_phase(self):
        for index in range(6):
            self.fill(f"me/r{index}", issues=1)
        self.world.rule(type="items", fail=True, stderr="gh: Server Error (HTTP 500)")
        with mock.patch.object(scan, "UNIT_LIMIT", 1):
            result = self.fx.scan()
        self.assertEqual(len(self.fx.queries("items")), 3)
        self.assertIn("in a row", result.unread()["me/r5"])

    def test_thirty_failed_calls_end_the_github_phase(self):
        for index in range(40):
            self.fill(f"me/r{index:02}", issues=1)
        self.world.rule(type="items", fail=True, stderr="gh: HTTP 502")
        with mock.patch.object(scan, "UNIT_LIMIT", 1):
            result = self.fx.scan()
        self.assertEqual(len(self.fx.queries("items")), 30)
        self.assertIn("30 failed calls", result.unread()["me/r39"])

    def test_a_401_ends_the_github_phase(self):
        for index in range(3):
            self.fill(f"me/r{index}", issues=1)
        self.world.rule(type="items", fail=True, stderr="gh: Bad credentials (HTTP 401)")
        with mock.patch.object(scan, "UNIT_LIMIT", 1):
            result = self.fx.scan()
        self.assertEqual(len(self.fx.queries("items")), 1)
        self.assertIn("401", result.unread()["me/r2"])

    def test_an_error_without_a_path_fails_every_unit(self):
        self.fill("me/a", issues=1)
        self.fill("me/b", issues=1)
        for extra in ({}, {"path": ["rateLimit"]}):
            self.world.heal()
            self.fx.cool_off()
            self.world.rule(type="items", errors=[{"message": "odd failure", **extra}])
            result = self.fx.scan()
            self.assertEqual(set(result.unread()), {"me/a", "me/b"}, extra)
            self.assertIn("odd failure", result.unread()["me/a"])

    def test_an_error_on_one_alias_fails_that_repository_alone(self):
        self.fill("me/a", issues=1)
        self.fill("me/b", issues=1)
        self.world.rule(type="items", repo="me/a", errors=[{
            "type": "FORBIDDEN", "message": "no access", "path": ["{alias}", "issues"]}])
        result = self.fx.scan()
        self.assertEqual(set(result.unread()), {"me/a"})
        self.assertEqual(result.doc["verdict"], "partial")

    def test_short_of_the_total_closes_nothing(self):
        self.fill("me/a", issues=3)
        self.fx.scan()
        self.world.close("me/a", 1)
        self.world.rule(type="items", set_conn={"totalCount": 3})
        self.fx.later()
        result = self.fx.scan()
        self.assertIsNone(result.items["me/a#1"]["closed_at"])
        self.assertIn("2 of 3", result.unread()["me/a"])

    def test_a_damaged_node_closes_nothing_though_the_total_is_reached(self):
        self.fill("me/a", issues=3)
        self.fx.scan()
        self.world.close("me/a", 1)
        self.world.rule(type="items", null_nodes=[0], set_conn={"totalCount": 1})
        self.fx.later()
        result = self.fx.scan()
        self.assertIsNone(result.items["me/a#1"]["closed_at"])
        self.assertIn("some of its issues could not be read", result.unread()["me/a"])

    def test_a_damaged_node_on_an_earlier_page_closes_nothing(self):
        self.fill("me/a", issues=150)
        self.fx.scan()
        self.world.close("me/a", 1)
        # The first page has the damaged node; the second reaches the total.
        self.world.rule(type="items", times=1, null_nodes=[0])
        self.world.rule(type="items", cursor=True, set_conn={"totalCount": 1})
        self.fx.forget_calls()
        self.fx.later()
        result = self.fx.scan()
        self.assertEqual(len(self.fx.queries("items")), 2)
        self.assertIsNone(result.items["me/a#1"]["closed_at"])
        self.assertIn("some of its issues could not be read", result.unread()["me/a"])

    def test_an_answer_for_another_repository_is_not_applied(self):
        self.fill("me/a", issues=1)
        self.fx.scan()
        self.file("me/a", 2)
        for kind in ("counts", "items"):
            for change in ({"databaseId": 9}, {"nameWithOwner": "me/renamed"}):
                self.world.heal()
                self.world.rule(type=kind, set=change)
                self.fx.later()
                result = self.fx.scan()
                self.assertEqual(sorted(result.items), ["me/a#1"], (kind, change))
                self.assertIn("another repository", result.unread()["me/a"])

    def test_every_rate_limit_shape_stops_all_further_calls(self):
        shapes = [{"errors": [{"type": "RATE_LIMITED", "message": "x"}]},
                  {"errors": [{"type": "RATE_LIMIT", "message": "x"}]},
                  {"errors": [{"message": "API rate limit already exceeded for user ID 1."}]},
                  {"fail": True, "stderr": "gh: You have exceeded a secondary rate limit"},
                  {"fail": True, "stderr": "gh: HTTP 403",
                   "stdout": '{"message": "You have triggered an abuse detection mechanism"}'}]
        for index in range(3):
            self.fill(f"me/r{index}", issues=1)
        for shape in shapes:
            self.world.heal()
            self.fx.cool_off()
            self.world.rule(type="items", **shape)
            self.fx.forget_calls()
            with mock.patch.object(scan, "UNIT_LIMIT", 1):
                result = self.fx.scan()
            self.assertEqual(len(self.fx.queries("items")), 1, shape)
            self.assertIn("rate limit", result.unread()["me/r2"], shape)

    def test_a_rate_limited_listing_makes_no_further_call(self):
        self.simple()
        self.fx.scan()
        self.fx.forget_calls()
        self.world.rule("rest", path="user/orgs", status=403,
                        message="API rate limit exceeded for user ID 1.")
        result = self.fx.scan()
        self.assertEqual(result.code, 1)
        # The token lookup, the login, and the listing that was refused.
        self.assertEqual(len(self.fx.calls()), 3)

    def test_third_party_text_cannot_stop_the_scan(self):
        self.world.repo("me/a")
        self.world.issue("me/a", 1, title="API rate limit: secondary rate limit, abuse detection")
        self.world.issue("me/a", 2, title="Something went wrong while executing your query")
        result = self.fx.scan()
        self.assertEqual((result.doc["verdict"], len(result.items)), ("complete", 2))

    def test_the_rate_reserve_is_kept(self):
        self.fill("me/a", issues=1)
        self.world.data["rules"] = [{"on": "graphql", "type": "counts", "remaining": 999}]
        result = self.fx.scan()
        self.assertEqual(self.fx.queries("items"), [])
        self.assertIn("999", result.unread()["me/a"])
        self.assertIn("2027-01-15T09:00:00Z", result.unread()["me/a"])
        self.assertEqual(result.code, 1)

    def test_a_spent_time_budget_ends_the_scan(self):
        self.fill("me/a", issues=1)
        self.fill("me/b", issues=1)
        self.world.rule(type="items", sleep=30)
        started = time.monotonic()
        with mock.patch.object(scan, "UNIT_LIMIT", 1):
            result = self.fx.scan(budget=4)
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(len(self.fx.queries("items")), 1)
        self.assertIn("time budget", result.unread()["me/b"])

    def test_units_least_recently_tried_go_first_and_a_failing_one_cannot_starve(self):
        for name in ("me/a", "me/b", "me/c"):
            self.fill(name, issues=1)
        self.fx.scan()
        self.fx.later()
        self.world.rule(type="items", remaining=500)
        self.world.rule(type="items", repo="me/a", errors=[{
            "type": "FORBIDDEN", "message": "never", "path": ["{alias}"]}])
        order = []
        with mock.patch.object(scan, "UNIT_LIMIT", 1):
            for _ in range(5):
                self.fx.forget_calls()
                self.fx.scan()
                order += [asked(q)[0] for q in self.fx.queries("items")]
                self.fx.later()
        self.assertEqual(order, ["me/a", "me/b", "me/c", "me/a", "me/b"])

    def test_a_bad_cursor_never_reaches_a_command_line(self):
        self.fill("me/a", issues=3)
        self.world.rule(type="items", set_conn={
            "pageInfo": {"hasNextPage": True, "endCursor": "@/etc/passwd"}})
        result = self.fx.scan()
        self.assertEqual(len(self.fx.queries("items")), 1)
        self.assertIn("me/a", result.unread())

    def test_paging_that_does_not_advance_stops(self):
        self.fill("me/a", issues=3)
        self.world.rule(type="items", set_conn={
            "pageInfo": {"hasNextPage": True, "endCursor": "bzow"}})
        result = self.fx.scan()
        self.assertEqual(len(self.fx.queries("items")), 2)
        self.assertIn("me/a", result.unread())


class NewTest(Case):
    def test_the_first_scan_announces_nothing(self):
        self.simple()
        self.file("me/app", 3)
        result = self.fx.scan(notify="counts")
        self.assertEqual((result.new, result.found), ([], []))
        self.assertEqual(self.fx.pending(notify="counts"), "")
        self.assertTrue(self.fx.entry("me/app")["baselined"])

    def test_a_new_item_stays_new_until_a_person_has_seen_it(self):
        self.simple()
        self.fx.scan()
        self.fx.later()
        self.file("me/app", 3)
        first = self.fx.scan()
        self.assertEqual((first.new, first.found), (["me/app#3"], ["me/app#3"]))
        self.assertEqual(first.acks, [])
        self.fx.later()
        second = self.fx.scan()
        self.assertEqual((second.new, second.found), (["me/app#3"], []))
        shown = self.fx.view()
        self.assertIn("New (1)", shown.text)
        self.assertEqual(self.fx.scan().new, [])

    def test_new_only_view_clears_the_new_marks_alone(self):
        self.simple()
        self.fx.scan()
        self.fx.later()
        self.file("me/app", 3)
        self.world.item("me/app", 1)["updatedAt"] = iso(self.fx.now)
        self.world.close("me/app", 2)
        shown = self.fx.view("--new")
        self.assertIn("me/app#3", shown.text)
        self.assertNotIn("me/app#1", shown.text)
        self.assertNotIn("me/app#2", shown.text)
        self.assertIn("Coverage", shown.text)
        items = self.fx.scan().items
        self.assertEqual(items["me/app#1"]["changes"], ["updated"])
        self.assertIsNotNone(items["me/app#2"]["closed_at"])
        self.assertFalse(items["me/app#3"]["new"])

    def test_new_json_lists_new_items_only(self):
        self.simple()
        self.fx.scan()
        self.fx.later()
        self.file("me/app", 3)
        self.assertEqual(list(self.fx.scan("--new").items), ["me/app#3"])

    def test_the_margin_around_the_cutoff(self):
        self.world.repo("me/app")
        self.fx.scan()
        self.fx.later()
        self.world.issue("me/app", 1, created=NOW - 299)
        self.world.issue("me/app", 2, created=NOW - 301)
        result = self.fx.scan()
        self.assertEqual(result.new, ["me/app#1"])
        self.assertEqual(result.items["me/app#2"]["changes"], ["reopened or moved here"])

    def test_the_server_clock_decides_not_this_machines(self):
        self.world.data["server_now"] = NOW - 30 * DAY
        self.simple()
        self.fx.scan()
        self.fx.later()
        self.world.data["server_now"] = NOW - 30 * DAY + HOUR
        self.world.issue("me/app", 3, created=NOW - 30 * DAY + 60)
        result = self.fx.scan()
        self.assertEqual(result.new, ["me/app#3"])
        self.assertEqual(self.fx.state()["baseline_at"], iso(NOW - 30 * DAY))


class ActivityTest(Case):
    def setUp(self):
        super().setUp()
        self.world.repo("me/app")
        self.world.issue("me/app", 1)
        self.world.pr("me/app", 2, checks="PENDING")
        self.fx.scan()
        self.fx.later()

    def changes(self, key):
        return self.fx.scan().items[key]["changes"]

    def test_unchanged_items_report_nothing(self):
        self.assertEqual([i["changes"] for i in self.fx.scan().items.values()], [[], []])

    def test_a_later_update(self):
        self.world.item("me/app", 1)["updatedAt"] = iso(self.fx.now)
        self.assertEqual(self.changes("me/app#1"), ["updated"])

    def test_pull_request_changes_are_named_and_accumulate(self):
        item = self.world.item("me/app", 2)
        item["checks"] = "FAILURE"
        self.assertEqual(self.changes("me/app#2"), ["checks: failing"])
        item.update(checks="SUCCESS", decision="APPROVED", requested=["me"], draft=True)
        self.fx.later()
        self.assertEqual(self.changes("me/app#2"),
                         ["checks: passing", "review: approved", "review requested",
                          "marked draft"])
        item.update(draft=False, requested=[])
        got = self.changes("me/app#2")
        self.assertIn("ready for review", got)
        self.assertNotIn("marked draft", got)
        self.assertIn("review request removed", got)
        self.fx.view()
        self.assertEqual(self.changes("me/app#2"), [])

    def test_a_closed_item_is_listed_until_seen_then_never_new_again(self):
        item = self.world.item("me/app", 1)
        self.world.close("me/app", 1)
        result = self.fx.scan()
        self.assertEqual(result.items["me/app#1"]["closed_at"], iso(self.fx.now))
        shown = self.fx.view()
        self.assertIn("No longer open (1)", shown.text)
        self.assertNotIn("me/app#1", self.fx.scan().items)
        self.assertEqual(self.fx.entry("me/app")["done"], [1])
        self.fx.later()
        self.world.row("me/app")["issues"].append(item)
        item.update(createdAt=iso(self.fx.now), updatedAt=iso(self.fx.now))
        back = self.fx.scan(notify="counts")
        self.assertEqual((back.new, back.items["me/app#1"]["changes"]), ([], ["reopened"]))
        self.assertEqual(self.fx.pending(notify="counts"), "")
        self.assertEqual(self.fx.entry("me/app")["done"], [])

    def test_reopened_before_it_was_seen_closed(self):
        item = self.world.item("me/app", 1)
        self.world.close("me/app", 1)
        self.fx.scan()
        self.world.row("me/app")["issues"].append(item)
        self.fx.later()
        row = self.fx.scan().items["me/app#1"]
        self.assertEqual((row["closed_at"], row["changes"], row["new"]),
                         (None, ["reopened"], False))

    def test_a_closed_item_is_forgotten_from_view_after_fourteen_days(self):
        self.world.close("me/app", 1)
        self.fx.scan()
        self.fx.later(13 * DAY)
        self.assertIn("me/app#1", self.fx.scan().items)
        self.fx.later(2 * DAY)
        self.assertNotIn("me/app#1", self.fx.scan().items)
        self.assertEqual(self.fx.entry("me/app")["done"], [1])

    def test_an_unreadable_field_keeps_its_value_and_the_read_is_complete(self):
        self.world.item("me/app", 2).update(requested=["me"], opinions=["APPROVED"])
        self.fx.scan()
        self.fx.view()
        self.fx.later()
        self.world.item("me/app", 2).update(checks="FAILURE", requested=[], opinions=[])
        self.world.close("me/app", 1)
        self.world.rule(type="items", errors=[
            {"type": "FORBIDDEN", "message": "no",
             "path": ["{alias}", "pullRequests", "nodes", 0, field]}
            for field in ("commits", "reviewRequests", "latestOpinionatedReviews")])
        result = self.fx.scan()
        row = result.items["me/app#2"]
        self.assertEqual((row["checks"], row["review_requested"], row["review"], row["changes"]),
                         ("pending", True, "approved", []))
        self.assertIsNotNone(result.items["me/app#1"]["closed_at"])
        self.assertEqual(result.doc["verdict"], "complete")

    def test_a_field_unreadable_at_first_sight_is_unknown_then_filled_quietly(self):
        self.world.pr("me/app", 3, requested=["me"], created=self.fx.now)
        self.world.rule(type="items", errors=[
            {"type": "FORBIDDEN", "message": "no",
             "path": ["{alias}", "pullRequests", "nodes", 0, field]}
            for field in ("commits", "reviewRequests", "latestOpinionatedReviews")])
        row = self.fx.scan().items["me/app#3"]
        self.assertEqual((row["checks"], row["review_requested"], row["review"]),
                         ("unknown", None, "unknown"))
        self.world.heal()
        self.fx.later()
        row = self.fx.scan().items["me/app#3"]
        self.assertEqual((row["checks"], row["review_requested"], row["changes"]),
                         ("passing", True, []))


class ClosedUnseenTest(Case):
    """Opened and closed before a person looked: still new to them."""

    def setUp(self):
        super().setUp()
        self.world.repo("me/app")
        self.world.issue("me/app", 1)
        self.fx.scan()
        self.fx.later()
        self.file("me/app", 3)
        self.fx.scan()
        self.world.close("me/app", 3)
        self.fx.later()
        self.gone = iso(self.fx.now)

    def test_new_shows_it_marked_as_no_longer_open(self):
        result = self.fx.run("--new")
        self.assertIn("New (1)", result.text)
        self.assertIn("me/app#3", result.text)
        self.assertIn(f"NO LONGER OPEN since {self.gone} (new, not shown before)", result.text)
        row = self.fx.scan("--new").items["me/app#3"]
        self.assertEqual((row["new"], row["closed_at"]), (True, self.gone))

    def test_the_full_view_lists_it_once_under_new(self):
        text = self.fx.run().text
        self.assertIn("New (1)", text)
        self.assertIn("No longer open (0)", text)
        self.assertEqual(text.count("me/app#3 "), 1)

    def test_it_is_kept_however_long_nobody_looks(self):
        self.fx.scan()
        self.fx.later(40 * DAY)
        self.assertEqual(self.fx.scan().new, ["me/app#3"])
        self.fx.later(40 * DAY)
        self.assertEqual(self.fx.scan().new, ["me/app#3"])

    def test_the_new_view_marks_it_seen(self):
        self.fx.view("--new")
        result = self.fx.scan()
        self.assertEqual(result.new, [])
        # The new mark alone: the full view has not listed it as closed yet.
        self.assertEqual(result.items["me/app#3"]["closed_at"], self.gone)
        self.fx.later(15 * DAY)
        self.assertNotIn("me/app#3", self.fx.scan().items)
        self.assertEqual(self.fx.entry("me/app")["done"], [3])

    def test_the_full_view_marks_it_seen_and_closed(self):
        self.fx.view()
        self.assertNotIn("me/app#3", self.fx.scan().items)
        self.assertEqual(self.fx.entry("me/app")["done"], [3])

    def test_a_print_from_before_it_closed_does_not_mark_it(self):
        self.file("me/app", 4)
        shown = self.fx.run()
        self.world.close("me/app", 4)
        self.fx.later()
        self.fx.scan()
        self.fx.clear(shown.acks)
        self.assertIn("me/app#4", self.fx.scan().new)

    def test_the_timers_summary_does_not_count_it_as_open(self):
        text = self.fx.run("--notify").text
        self.assertIn("1 open item (0 new, 0 with activity, 0 no longer open, "
                      "1 new but no longer open)", text)


class ShortListingTest(Case):
    """A list that stays incomplete is a problem for health; one short scan is not."""

    def setUp(self):
        super().setUp()
        self.simple()
        self.fx.scan()
        self.fx.later()

    def persistent(self):
        code, out, _ = self.fx.call("health", "--state-dir", str(self.fx.state_dir))
        self.assertEqual(code, 0)
        return out.rstrip("\n").split("\t")[2]

    def ways(self):
        def unscoped():
            self.world.data["scopes"] = "public_repo"

        def withheld():
            self.world.data["headers"] = {"user/repos": {
                "X-Github-Sso": "partial-results; organizations=9"}}

        def organisation():
            self.world.rule("rest", path="user/orgs", status=500)
        return unscoped, withheld, organisation

    def test_each_lasting_shortfall_is_reported_after_a_day(self):
        for short in self.ways():
            short()
            self.fx.later()
            self.assertEqual(self.fx.scan().code, 0)
            self.assertEqual(self.persistent(), "0")
            self.fx.later(DAY)
            self.fx.scan()
            self.assertEqual(self.persistent(), "0", "a day exactly is not over a day")
            self.fx.later()
            self.fx.scan()
            self.assertEqual(self.persistent(), "1", short.__name__)
            self.assertEqual(self.fx.state()["last_ok"], iso(self.fx.now))
            self.world.heal()
            self.world.data["scopes"] = "repo"
            self.fx.later()
            self.fx.scan()
            self.assertEqual(self.persistent(), "0")

    def test_one_short_scan_is_never_reported_however_long_ago(self):
        self.world.data["scopes"] = "public_repo"
        self.fx.scan()
        self.fx.later(8 * DAY)
        self.assertEqual(self.persistent(), "0")

    def test_a_whole_listing_between_starts_the_count_again(self):
        for scopes in ("public_repo", "repo", "public_repo"):
            self.world.data["scopes"] = scopes
            self.fx.scan()
            self.fx.later(20 * HOUR)
        self.fx.scan()
        self.assertEqual(self.persistent(), "0")

    def test_a_scan_with_no_listing_leaves_the_count_alone(self):
        self.world.data["scopes"] = "public_repo"
        self.fx.scan()
        self.fx.later(2 * DAY)
        self.world.rule("rest", path="user/repos", status=500)
        self.fx.scan()
        self.assertEqual(self.persistent(), "0")
        self.world.heal()
        self.fx.scan()
        self.assertEqual(self.persistent(), "1")

    def test_a_notification_that_is_sent_says_so(self):
        said = "The repository list has been incomplete for over 24h"
        self.world.data["scopes"] = "repo"
        self.fx.scan(notify="counts")
        self.fx.delivered(notify="counts")
        self.world.data["scopes"] = "public_repo"
        self.fx.later()
        self.file("me/app", 30)
        self.fx.scan(notify="counts")
        self.assertNotIn(said, self.fx.pending(notify="counts"))
        self.fx.later(2 * DAY)
        self.fx.scan(notify="counts")
        self.assertIn(said, self.fx.pending(notify="counts").splitlines()[-1])
        self.fx.delivered(notify="counts")
        # Nothing new: health says it, the scan sends no message of its own.
        self.assertEqual(self.fx.pending(notify="counts"), "")


class ConfirmTest(Case):
    """Nothing is called closed on a missing page entry alone."""

    def setUp(self):
        super().setUp()
        self.world.repo("me/a")
        for number in range(1, 6):
            self.world.issue("me/a", number)
        self.world.pr("me/a", 9)
        self.fx.scan()
        self.fx.later()
        self.fx.forget_calls()

    def closed(self, result):
        return sorted(i["number"] for i in result.items.values() if i["closed_at"])

    def looked_up(self):
        return [re.findall(r"number:(\d+)", variables(q)["query"])
                for q in self.fx.queries("confirm")]

    def test_an_open_item_that_paging_missed_stays_open(self):
        self.world.rule(type="items", omit=[2])
        result = self.fx.scan()
        self.assertEqual((self.closed(result), result.doc["verdict"]), ([], "complete"))
        self.assertEqual(self.looked_up(), [["2"]])
        self.assertEqual(result.items["me/a#2"]["as_of"], iso(NOW))

    def test_a_closed_item_is_looked_up_by_number_before_it_is_called_closed(self):
        self.world.close("me/a", 2)
        self.world.close("me/a", 9)
        result = self.fx.scan()
        self.assertEqual((self.closed(result), result.doc["verdict"]), ([2, 9], "complete"))
        self.assertEqual(self.looked_up(), [["2", "9"]])
        query = variables(self.fx.queries("confirm")[0])
        self.assertTrue(query["query"].startswith("query"))
        self.assertEqual((query["o0"], query["n0"]), ("me", "a"))

    def test_the_cap_gives_every_missing_item_a_turn(self):
        self.world.rule(type="items", omit=[1, 2, 3])
        asked = []
        with mock.patch.object(scan, "CONFIRM_CAP", 2):
            for _ in range(2):
                self.fx.forget_calls()
                self.fx.later()
                self.fx.scan()
                asked.append(sorted(sum(self.looked_up(), [])))
        self.assertEqual(asked[0], ["1", "2"])
        self.assertIn("3", asked[1])

    def test_lookups_cut_short_by_the_reserve_leave_the_rest_first_in_line(self):
        self.world.rule(type="items", omit=[1, 2, 3, 4])
        self.world.rule(type="confirm", remaining=10)
        asked = []
        with mock.patch.object(scan, "CONFIRM_CAP", 4), mock.patch.object(scan, "CONFIRM_BATCH", 2):
            for _ in range(2):
                self.fx.forget_calls()
                self.fx.later()
                self.fx.scan()
                asked.append(sum(self.looked_up(), []))
        self.assertEqual(asked, [["1", "2"], ["3", "4"]])

    def test_lookups_never_sent_for_a_spent_budget_are_not_stamped(self):
        self.world.rule(type="items", omit=[1, 2, 3, 4])
        original = scan.Api.graphql

        def then_out_of_time(api, query, variables):
            reply = original(api, query, variables)
            if "issueOrPullRequest" in query:
                api.gh.deadline = time.monotonic() - 1
            return reply

        with mock.patch.object(scan, "CONFIRM_CAP", 4), mock.patch.object(scan, "CONFIRM_BATCH", 2):
            with mock.patch.object(scan.Api, "graphql", then_out_of_time):
                self.fx.scan()
            self.assertEqual(self.looked_up(), [["1", "2"]])
            items = self.fx.entry("me/a")["items"]
            self.assertEqual({n for n in items if "looked" in items[n]}, {"1", "2"})
            # So the two never asked go first next time, however short the budget.
            with mock.patch.object(scan, "CONFIRM_CAP", 2):
                self.fx.forget_calls()
                self.fx.later()
                self.fx.scan()
        self.assertEqual(self.looked_up(), [["3", "4"]])

    def test_nothing_missing_asks_nothing(self):
        self.fx.scan()
        self.assertEqual(self.looked_up(), [])

    def test_a_deleted_item_is_closed(self):
        row = self.world.row("me/a")
        row["issues"] = [i for i in row["issues"] if i["number"] != 2]
        self.assertEqual(self.closed(self.fx.scan()), [2])

    def test_an_item_now_in_another_repository_is_closed(self):
        self.world.rule(type="items", omit=[2])
        self.world.rule(type="confirm", set_lookup={"i2": {"repository": {"databaseId": 7}}})
        self.assertEqual(self.closed(self.fx.scan()), [2])

    def unconfirmed(self, **rule):
        self.world.close("me/a", 2)
        self.world.rule(type="confirm", **rule)
        result = self.fx.scan()
        self.assertEqual((result.code, result.doc["verdict"]), (0, "partial"), rule)
        self.assertEqual(self.closed(result), [], rule)
        self.assertIn("could not be confirmed", result.unread()["me/a"])
        self.assertEqual(result.coverage["read_completely"], 0)
        self.assertEqual(self.fx.entry("me/a")["read_at"], iso(NOW))
        self.world.heal()
        self.fx.later()
        after = self.fx.scan()
        self.assertEqual((self.closed(after), after.doc["verdict"]), ([2], "complete"))

    def test_a_lookup_call_that_fails_keeps_the_item(self):
        self.unconfirmed(fail=True, stderr="gh: Server Error (HTTP 500)")

    def test_a_lookup_for_another_repository_keeps_the_item(self):
        self.unconfirmed(set={"databaseId": 1})

    def test_nothing_found_in_another_repository_closes_nothing(self):
        # A name now used by another repository has nothing under that number.
        self.world.rule(type="items", omit=[2])
        self.world.rule(type="confirm", set={"databaseId": 1, "i2": None}, errors=[
            {"type": "NOT_FOUND", "message": "no", "path": ["{alias}", "i2"]}])
        result = self.fx.scan()
        self.assertEqual((self.closed(result), result.doc["verdict"]), ([], "partial"))

    def test_a_lookup_error_without_a_path_keeps_the_item(self):
        self.unconfirmed(errors=[{"message": "odd"}])

    def test_a_refused_lookup_keeps_that_item_alone(self):
        self.world.close("me/a", 2)
        self.world.close("me/a", 3)
        self.world.rule(type="confirm", set_lookup={"i2": {"state": None}})
        result = self.fx.scan()
        self.assertEqual(self.closed(result), [3])
        self.assertIn("1 item", result.unread()["me/a"])

    def test_a_forbidden_lookup_is_not_a_deleted_item(self):
        self.world.close("me/a", 2)
        self.world.rule(type="confirm", set={"i2": None}, errors=[
            {"type": "FORBIDDEN", "message": "no", "path": ["{alias}", "i2"]}])
        self.assertEqual(self.closed(self.fx.scan()), [])

    def test_lookups_are_bounded_and_the_rest_follow(self):
        for number in range(1, 6):
            self.world.close("me/a", number)
        with mock.patch.object(scan, "CONFIRM_CAP", 2):
            for expected in (2, 4, 5):
                result = self.fx.scan()
                self.assertEqual(len(self.closed(result)), expected)
                self.fx.later()
        self.assertEqual([len(asked) for asked in self.looked_up()], [2, 2, 1])

    def test_lookups_go_fifty_to_a_query(self):
        self.world.repo("me/b")
        for number in range(1, 71):
            self.world.issue("me/b", number)
        self.fx.scan()
        for number in range(1, 71):
            self.world.close("me/b", number)
        for number in range(1, 6):
            self.world.close("me/a", number)
        self.fx.forget_calls()
        result = self.fx.scan()
        self.assertEqual(len(self.closed(result)), 75)
        self.assertEqual([len(asked) for asked in self.looked_up()], [50, 25])

    def test_a_rate_limit_among_the_lookups_ends_them(self):
        for number in range(1, 6):
            self.world.close("me/a", number)
        self.world.rule(type="confirm", errors=[{"type": "RATE_LIMITED", "message": "x"}])
        with mock.patch.object(scan, "CONFIRM_BATCH", 1):
            result = self.fx.scan()
        self.assertEqual(len(self.looked_up()), 1)
        self.assertEqual(self.closed(result), [])
        self.assertIn("rate limit", result.unread()["me/a"])

    def test_a_repository_read_in_part_asks_nothing(self):
        self.world.close("me/a", 2)
        self.world.rule(type="items", set_conn={"totalCount": 99})
        self.fx.scan()
        self.assertEqual(self.looked_up(), [])


class ThrottleTest(Case):
    def setUp(self):
        super().setUp()
        for index in range(3):
            self.world.repo(f"me/r{index}")
            self.world.issue(f"me/r{index}", 1)

    SHAPES = ({"status": 429}, {"status": 403, "headers": {"Retry-After": "60"}},
              {"status": 403, "headers": {"X-Ratelimit-Remaining": "0"}})

    def test_a_throttled_listing_ends_the_github_phase(self):
        for shape in self.SHAPES:
            self.world.heal()
            self.fx.cool_off()
            self.world.rule("rest", path="user/orgs", message="slow down", **shape)
            self.fx.forget_calls()
            result = self.fx.scan()
            self.assertEqual(result.code, 1, shape)
            self.assertEqual(len(self.fx.calls()), 3, shape)
            self.assertIn("rate limit", " ".join(result.coverage["listing_incomplete"]), shape)

    def test_a_throttled_query_ends_the_github_phase(self):
        shapes = [{**shape, "stdout": '{"message": "slow down"}',
                   "stderr": f"gh: slow down (HTTP {shape['status']})"} for shape in self.SHAPES]
        shapes.append({"stderr": "gh: HTTP 429"})
        for shape in shapes:
            self.world.heal()
            self.fx.cool_off()
            self.world.rule(type="items", fail=True, **shape)
            self.fx.forget_calls()
            with mock.patch.object(scan, "UNIT_LIMIT", 1):
                result = self.fx.scan()
            self.assertEqual(len(self.fx.queries("items")), 1, shape)
            self.assertIn("rate limit", result.unread()["me/r2"], shape)

    def test_a_wait_GitHub_asked_for_holds_back_the_next_scan(self):
        self.world.rule("rest", path="user/orgs", status=403, message="slow down",
                        headers={"Retry-After": "600"})
        self.assertEqual(self.fx.scan().code, 1)
        self.fx.later(300)
        self.fx.forget_calls()
        result = self.fx.scan()
        self.assertEqual((result.code, self.fx.calls()), (1, []))
        self.assertIn("no request was made", result.err)
        self.fx.later(400)
        self.world.heal()
        self.assertEqual(self.fx.scan().code, 0)
        self.assertFalse((self.fx.state_dir / "scan-cooldown").exists())

    def test_another_403_ends_nothing(self):
        self.world.data["orgs"] = ["acme"]
        self.world.rule("rest", path="orgs/acme/repos", status=403,
                        headers={"X-Ratelimit-Remaining": "4000"})
        self.world.rule(type="items", times=1, fail=True, status=403,
                        stderr="gh: Forbidden (HTTP 403)")
        with mock.patch.object(scan, "UNIT_LIMIT", 1):
            self.fx.scan()
        self.assertEqual(len(self.fx.queries("items")), 3)


class ReviewRequestsTest(unittest.TestCase):
    def node(self, logins, more):
        rows = [{"requestedReviewer": {"__typename": "User", "login": name}} for name in logins]
        return {"reviewRequests": {"pageInfo": {"hasNextPage": more}, "nodes": rows}}

    def test_a_list_cut_short_does_not_say_a_request_was_withdrawn(self):
        names = [f"u{i}" for i in range(10)]
        self.assertIsNone(scan.requested_of(self.node(names, True), set(), "me"))
        self.assertTrue(scan.requested_of(self.node([*names[:9], "Me"], True), set(), "me"))
        self.assertFalse(scan.requested_of(self.node(names, False), set(), "me"))


class ReviewStateTest(unittest.TestCase):
    def node(self, states, more):
        return {"reviewDecision": None, "latestOpinionatedReviews": {
            "pageInfo": {"hasNextPage": more}, "nodes": [{"state": s} for s in states]}}

    def test_a_list_cut_short_says_no_approval(self):
        approvals = ["APPROVED"] * 10
        self.assertEqual(scan.review_of(self.node(approvals, True), set()), "unknown")
        self.assertEqual(scan.review_of(self.node([], True), set()), "unknown")
        self.assertEqual(scan.review_of(self.node(approvals, False), set()), "approved")
        # What is shown already outranks anything on a later page.
        self.assertEqual(scan.review_of(self.node([*approvals[:9], "CHANGES_REQUESTED"], True),
                                        set()), "changes_requested")

    def test_the_query_asks_whether_the_list_was_cut_short(self):
        self.assertRegex(scan.PR_NODE,
                         r"latestOpinionatedReviews\(first:10\)\{pageInfo\{hasNextPage\}")


class OwnLoginsTest(Case):
    """The owner's other logins are "us", never another person."""

    def setUp(self):
        super().setUp()
        self.world.repo("me/app")
        self.fx.scan(notify="counts")
        self.fx.later()
        self.file("me/app", 1, author="Second-Me", created=self.fx.now - 10)
        self.file("me/app", 2, author="alice", created=self.fx.now - 500)
        self.file("me/app", 3, author="x[bot]", created=self.fx.now - 100)

    def who(self, **config):
        items = self.fx.scan(**config).doc["items"]
        return [(i["number"], i["who"]) for i in items]

    def test_they_rank_and_report_as_us_and_do_not_alert(self):
        config = {"notify": "counts", "own_logins": ["second-me"]}
        self.assertEqual(self.who(**config), [(2, "other"), (3, "bot"), (1, "us")])
        self.assertIn("by Second-Me (us)", self.fx.run(**config).text)
        self.assertEqual([row["author"] for row in self.fx.state()["queued"]], ["alice"])
        self.assertIn("1 new item from other people", self.fx.pending(**config))

    def test_a_change_of_the_list_applies_to_stored_items(self):
        self.assertEqual(self.who()[0], (1, "other"))
        self.assertEqual(self.who(own_logins=["SECOND-ME", "alice"]),
                         [(3, "bot"), (1, "us"), (2, "us")])
        self.assertEqual(self.who(), [(1, "other"), (2, "other"), (3, "bot")])

    def test_one_not_read_again_is_reclassified_too(self):
        self.fx.scan()
        self.world.rule(type="counts", fail=True, stderr="gh: Server Error (HTTP 500)")
        self.assertIn((1, "us"), self.who(own_logins=["second-me"]))

    def test_a_queued_notification_is_filtered_again_before_it_is_sent(self):
        self.fx.scan(notify="counts")
        config = {"notify": "counts", "own_logins": ["second-me"]}
        self.assertIn("2 new items from other people", self.fx.pending(notify="counts"))
        # No scan since the list changed: delivery filters by itself.
        self.assertIn("1 new item from other people", self.fx.pending(**config))
        self.fx.delivered(**config)
        self.assertEqual(self.fx.pending(**config), "")
        # Held back, not dropped: removing the login sends it after all.
        self.assertEqual(self.fx.queued(), ["me/app#1"])
        self.assertIn("1 new item from other people", self.fx.pending(notify="counts"))

    def test_the_counts_message_leaves_them_out(self):
        self.fx.scan(notify="counts")
        self.assertIn("1 new item from other people",
                      self.fx.pending(notify="counts", own_logins=["second-me"]))

    def test_it_changes_neither_who_scans_nor_the_states_account(self):
        self.fx.forget_calls()
        self.fx.scan(own_logins=["second-me"])
        self.assertEqual([c for c in self.fx.calls() if "--user" in c], [])
        self.assertEqual(self.fx.state()["account"], "me")
        self.world.data["login"] = "second-me"
        self.assertEqual(self.fx.scan(own_logins=["me", "second-me"]).code, 3)


class PartialFailureTest(Case):
    """Each row of the partial-failure table, each followed by a good scan."""

    def base(self, org=False):
        self.world.repo("me/app")
        self.world.issue("me/app", 1)
        self.world.issue("me/app", 2)
        if org:
            self.world.repo("acme/lib", user=False, org="acme")
        else:
            self.world.repo("me/lib")
        self.lib = "acme/lib" if org else "me/lib"
        self.world.issue(self.lib, 5)
        self.world.issue(self.lib, 6)
        self.assertEqual(self.fx.scan().code, 0)
        self.fx.later()

    def during(self, repo):
        """What happens on GitHub while the read is failing."""
        victim = min(i["number"] for i in self.world.row(repo)["issues"])
        self.file(repo, 50)
        self.world.close(repo, victim)
        return victim

    def recover(self, repo, victim, outage, closed_nothing=True):
        held = self.fx.entry(repo)["items"]
        self.assertIn(str(victim), held, "an item was lost")
        if closed_nothing:
            self.assertIsNone(held[str(victim)]["closed_at"], "falsely closed")
        self.world.heal()
        self.fx.later()
        after = self.fx.scan()
        self.assertEqual((after.code, after.doc["verdict"]), (0, "complete"))
        announced = outage.found + after.found if outage is not None else after.found
        self.assertEqual(announced, [f"{repo}#50"], "announced once, nothing old")
        self.assertEqual(after.new, [f"{repo}#50"])
        self.assertIsNotNone(after.items[f"{repo}#{victim}"]["closed_at"])
        return after

    def test_first_listing_page_fails(self):
        self.base()
        victim = self.during("me/app")
        before = self.fx.state()
        self.world.rule("rest", path="user/repos", status=500)
        result = self.fx.scan()
        self.assertEqual((result.code, result.doc["verdict"]), (1, "failed"))
        after = self.fx.state()
        self.assertEqual({k: v for k, v in after.items() if k != "last_scan"},
                         {k: v for k, v in before.items() if k != "last_scan"})
        self.assertEqual(after["last_scan"]["verdict"], "failed")
        self.assertEqual(result.items["me/app#1"]["as_of"], iso(NOW))
        self.recover("me/app", victim, result)

    def test_a_later_listing_page_fails(self):
        self.base()
        victim = self.during("me/lib")
        self.world.data["pages"] = {"user/repos": [[self.world.key("me/app")],
                                                   [self.world.key("me/lib")]]}
        self.world.rule("rest", path="user/repos", page=2, status=502)
        result = self.fx.scan()
        self.assertEqual((result.code, result.doc["verdict"]), (0, "partial"))
        self.assertIn("after page 1", " ".join(result.coverage["listing_incomplete"]))
        self.assertIn("me/lib", result.unread())
        self.assertEqual(result.items["me/lib#5"]["as_of"], iso(NOW))
        self.assertEqual(self.fx.state()["sources"]["user"], iso(NOW))
        self.assertIsNone(self.fx.entry("me/lib")["out_of_scope"])
        self.assertIsNotNone(self.fx.entry("me/lib")["unread_since"])
        self.recover("me/lib", victim, result)
        self.assertIsNone(self.fx.entry("me/lib")["unread_since"])

    def test_the_organisation_check_fails(self):
        self.base(org=True)
        victim = self.during("acme/lib")
        self.world.rule("rest", path="user/orgs", status=500)
        result = self.fx.scan()
        self.assertEqual(result.doc["verdict"], "partial")
        self.assertIn("acme/lib", result.unread())
        self.assertEqual(self.fx.state()["sources"]["org:acme"], iso(NOW))
        self.recover("acme/lib", victim, result)

    def test_a_fine_grained_token_unlists_no_organisation_repository(self):
        self.base(org=True)
        self.fx.scan(notify="counts")
        self.fx.later()
        self.file(self.lib, 60)
        self.assertEqual(self.fx.scan(notify="counts").code, 0)
        self.assertEqual(len(self.fx.state()["queued"]), 1)
        # The same account, now through a fine-grained token: no scopes header,
        # and user/orgs answers 200 with an empty list.
        self.world.data["scopes"] = None
        self.world.data["orgs"] = []
        self.fx.later()
        result = self.fx.scan(notify="counts")
        self.assertEqual((result.code, result.doc["verdict"]), (0, "partial"))
        self.assertIsNone(self.fx.entry(self.lib)["out_of_scope"])
        self.assertEqual(result.coverage["no_longer_listed"], [])
        self.assertIn(self.lib, result.unread())
        self.assertIn(f"{self.lib}#5", result.items)
        self.assertEqual(len(self.fx.state()["queued"]), 1)
        self.assertIn("1 new item", self.fx.pending(notify="counts"))
        # Persistent: a day of it is reported like any other short listing.
        self.fx.later(DAY + HOUR)
        self.fx.scan(notify="counts")
        self.assertTrue(scan.lasting_shortfall(self.fx.state()))

    def test_an_organisation_listing_fails(self):
        self.base(org=True)
        victim = self.during("acme/lib")
        self.world.rule("rest", path="orgs/acme/repos", status=403)
        result = self.fx.scan()
        self.assertEqual(result.doc["verdict"], "partial")
        self.assertIn("acme", " ".join(result.coverage["organisations"]))
        self.assertEqual(self.fx.state()["sources"]["org:acme"], iso(NOW))
        self.recover("acme/lib", victim, result)

    def test_single_sign_on_leaves_repositories_out(self):
        self.base()
        victim = self.during("me/lib")
        full = list(self.world.data["user"])
        self.world.data["user"] = [self.world.key("me/app")]
        self.world.data["headers"] = {"user/repos": {
            "X-Github-Sso": "partial-results; organizations=9"}}
        result = self.fx.scan()
        self.assertEqual(result.coverage["no_longer_listed"], [])
        self.assertIn("me/lib#5", result.items)
        self.world.data["user"] = full
        self.recover("me/lib", victim, result)

    def row_failure(self, **rule):
        self.base()
        victim = self.during("me/app")
        self.world.rule(repo="me/app", **rule)
        result = self.fx.scan()
        self.assertEqual((result.code, result.doc["verdict"]), (0, "partial"))
        self.assertIn("me/app", result.unread())
        self.assertIn("me/app#1", result.items)
        entry = self.fx.entry("me/app")
        self.assertTrue(entry["problem"])
        self.assertEqual(entry["read_at"], iso(NOW))
        return victim, result

    def test_the_counts_query_fails_for_a_repository(self):
        victim, result = self.row_failure(type="counts", errors=[
            {"message": "odd", "path": ["{alias}", "issues"]}])
        self.assertEqual(result.items["me/app#1"]["as_of"], iso(NOW))
        self.recover("me/app", victim, result)

    def test_the_whole_counts_query_fails(self):
        self.base()
        victim = self.during("me/app")
        self.world.rule(type="counts", fail=True, stderr="gh: Server Error (HTTP 500)")
        result = self.fx.scan()
        self.assertEqual((result.code, result.doc["verdict"]), (1, "failed"))
        self.assertEqual(self.fx.state()["last_ok"], iso(NOW))
        self.recover("me/app", victim, result)

    def test_not_found(self):
        victim, result = self.row_failure(type="counts", null=True, errors=[
            {"type": "NOT_FOUND", "message": "Could not resolve", "path": ["{alias}"]}])
        self.recover("me/app", victim, result)

    def test_forbidden_on_the_items(self):
        victim, result = self.row_failure(type="items", null=True, errors=[
            {"type": "FORBIDDEN", "message": "SAML enforcement", "path": ["{alias}"]}])
        self.recover("me/app", victim, result)

    def test_a_null_repository_without_an_error(self):
        victim, result = self.row_failure(type="items", null=True)
        self.recover("me/app", victim, result)

    def test_an_id_mismatch(self):
        victim, result = self.row_failure(type="items", set={"databaseId": 1})
        self.recover("me/app", victim, result)

    def test_a_damaged_node(self):
        self.base()
        victim = self.during("me/app")
        self.file("me/app", 49, created=self.fx.now - 120)
        self.world.rule(type="items", repo="me/app", null_nodes=[1])
        result = self.fx.scan()
        # The intact newer item is applied; the damaged one waits.
        self.assertEqual(result.found, ["me/app#50"])
        self.assertIsNone(self.fx.entry("me/app")["items"][str(victim)]["closed_at"])
        self.world.heal()
        self.fx.later()
        after = self.fx.scan()
        self.assertEqual(after.found, ["me/app#49"])
        self.assertEqual(after.new, ["me/app#49", "me/app#50"])
        self.assertIsNotNone(after.items[f"me/app#{victim}"]["closed_at"])

    def test_an_error_inside_a_node_damages_it(self):
        self.base()
        victim = self.during("me/app")
        self.world.rule(type="items", repo="me/app", errors=[
            {"message": "no", "path": ["{alias}", "issues", "nodes", 0, "author"]}])
        result = self.fx.scan()
        self.assertNotIn("me/app#50", result.items)
        self.recover("me/app", victim, result)

    def test_short_of_the_total(self):
        victim, result = self.row_failure(type="items", set_conn={"totalCount": 9})
        self.assertEqual(result.found, ["me/app#50"])
        self.recover("me/app", victim, result)

    def test_a_later_item_page_fails(self):
        self.world.repo("me/app")
        for number in range(101, 251):
            self.world.issue("me/app", number, created=NOW - 20 * DAY + number)
        self.assertEqual(self.fx.scan().code, 0)
        self.fx.later()
        victim = self.during("me/app")
        self.world.item("me/app", 240)["updatedAt"] = iso(self.fx.now)
        self.world.rule(type="items", cursor=True, fail=True,
                        stderr="gh: Server Error (HTTP 500)")
        result = self.fx.scan()
        # The newest page was read: its news is applied, the rest is stale.
        self.assertEqual(result.found, ["me/app#50"])
        self.assertEqual(result.items["me/app#240"]["changes"], ["updated"])
        self.assertIsNone(result.items["me/app#240"]["as_of"])
        self.assertEqual(result.items["me/app#110"]["as_of"], iso(NOW))
        self.assertEqual(self.fx.entry("me/app")["read_at"], iso(NOW))
        self.assertEqual([i for i in result.items.values() if i["closed_at"]], [])
        self.recover("me/app", victim, result)

    def test_the_rate_limit_strikes_mid_repository(self):
        self.world.repo("me/app")
        for number in range(100, 251):
            self.world.issue("me/app", number, created=NOW - 20 * DAY + number)
        self.fx.scan()
        self.fx.later()
        self.file("me/app", 500)
        self.world.close("me/app", 100)
        self.world.rule(type="items", cursor=True,
                        errors=[{"type": "RATE_LIMITED", "message": "limited"}])
        result = self.fx.scan()
        self.assertEqual(result.found, ["me/app#500"])
        self.assertIsNone(result.items["me/app#100"]["closed_at"])
        self.assertIn("rate limit", result.unread()["me/app"])
        self.world.heal()
        self.fx.later()
        after = self.fx.scan()
        self.assertEqual((after.found, after.new), ([], ["me/app#500"]))
        self.assertIsNotNone(after.items["me/app#100"]["closed_at"])

    def test_the_rate_reserve_leaves_repositories_untouched(self):
        self.base()
        victim = self.during("me/app")
        before = self.fx.entry("me/app")
        self.world.data["rules"] = [{"on": "graphql", "type": "counts", "remaining": 5}]
        result = self.fx.scan()
        after = self.fx.entry("me/app")
        for key in ("items", "cutoff", "read_at", "tried_at", "baselined", "done"):
            self.assertEqual(after[key], before[key], key)
        self.recover("me/app", victim, result)

    def test_a_failed_state_write_leaves_the_old_state(self):
        self.base()
        victim = self.during("me/app")
        before = (self.fx.state_dir / "scan.json").read_bytes()
        with mock.patch.object(scan.os, "replace", side_effect=OSError(28, "No space left")):
            result = self.fx.scan()
        self.assertEqual(result.code, 1)
        self.assertIn("scan.json", result.err)
        self.assertEqual((self.fx.state_dir / "scan.json").read_bytes(), before)
        self.assertEqual(sorted(os.listdir(self.fx.state_dir)), ["scan.json"])
        self.recover("me/app", victim, None)

    def test_a_first_scan_that_reads_nothing_leaves_no_state(self):
        self.simple()
        self.world.rule(type="counts", fail=True, stderr="gh: Server Error (HTTP 500)")
        result = self.fx.scan()
        self.assertEqual(result.code, 1)
        self.assertFalse((self.fx.state_dir / "scan.json").exists())
        self.world.heal()
        self.fx.later()
        self.file("me/app", 9)
        after = self.fx.scan()
        self.assertEqual((after.new, after.code), ([], 0))
        self.assertEqual(self.fx.state()["baseline_at"], iso(self.fx.now))

    def test_a_partial_first_scan_announces_no_backlog_later(self):
        self.simple()
        self.world.rule(type="counts", repo="me/lib", null=True,
                        errors=[{"message": "no", "path": ["{alias}"]}])
        self.assertEqual(self.fx.scan().doc["verdict"], "partial")
        self.assertFalse(self.fx.entry("me/lib")["baselined"])
        self.assertEqual(self.fx.entry("me/lib")["cutoff"], iso(NOW))
        self.world.heal()
        self.fx.later()
        self.file("me/lib", 9)
        after = self.fx.scan()
        self.assertEqual(after.new, ["me/lib#9"])
        self.assertEqual(after.items["me/lib#5"]["changes"], [])

    def test_a_repository_first_listed_after_a_partial_listing(self):
        self.world.repo("me/app")
        self.world.repo("me/late")
        self.world.issue("me/late", 1)
        pages = {"user/repos": [[self.world.key("me/app")], [self.world.key("me/late")]]}
        self.world.data["pages"] = pages
        self.world.rule("rest", path="user/repos", page=2, status=500)
        self.fx.scan()
        self.fx.later()
        self.file("me/late", 2)
        self.fx.later()
        self.assertEqual(self.fx.scan().doc["verdict"], "partial")
        self.world.heal()
        result = self.fx.scan()
        self.assertEqual(result.new, ["me/late#2"])
        self.assertEqual(self.fx.entry("me/late")["cutoff"], iso(NOW))

    def test_a_new_repository_behind_a_failing_organisation_listing(self):
        self.world.repo("acme/one", user=False, org="acme")
        self.fx.scan()
        self.world.rule("rest", path="orgs/acme/repos", status=500)
        self.fx.later()
        self.world.repo("acme/two", user=False, org="acme")
        self.world.issue("acme/two", 1, created=NOW - DAY)
        self.file("acme/two", 2)
        for _ in range(3):
            self.fx.later()
            self.fx.scan()
        self.world.heal()
        self.fx.later()
        self.assertEqual(self.fx.scan().new, ["acme/two#2"])

    def test_a_new_repository_keeps_its_cutoff_when_nothing_could_be_read(self):
        self.world.repo("me/app")
        self.fx.scan()
        self.fx.later()
        self.world.repo("me/fresh")
        self.file("me/fresh", 1)
        self.world.rule(type="counts", fail=True, stderr="gh: Server Error (HTTP 500)")
        self.assertEqual(self.fx.scan().code, 1)
        self.assertEqual(self.fx.entry("me/fresh")["cutoff"], iso(NOW))
        self.assertEqual(self.fx.state()["sources"]["user"], iso(self.fx.now))
        self.assertEqual(self.fx.state()["last_ok"], iso(NOW))
        self.world.heal()
        self.fx.later()
        self.assertEqual(self.fx.scan().new, ["me/fresh#1"])

    def test_the_backlog_of_a_newly_joined_organisation_is_silent(self):
        self.simple()
        self.fx.scan()
        self.fx.later(DAY)
        self.fx.scan()
        self.world.repo("newco/tool", org="newco")
        self.world.issue("newco/tool", 1, created=NOW - 100 * DAY)
        self.world.issue("newco/tool", 2, created=NOW + DAY - HOUR)
        self.fx.later()
        self.file("newco/tool", 3)
        result = self.fx.scan()
        self.assertEqual(result.new, ["newco/tool#3"])
        self.assertEqual(result.items["newco/tool#1"]["changes"], [])

    def settle(self, scans=3):
        """A few scans, an hour apart, under whatever is wrong at the moment."""
        for _ in range(scans):
            self.fx.later()
            self.fx.scan()

    def lapse(self, name):
        """A repository created, with an issue filed, while the listing is short
        and does not show it; then the lapse ends."""
        self.world.repo(name, user=False, private=True)
        self.file(name, 1)
        self.settle()
        self.world.heal()
        self.world.data["scopes"] = "repo, read:org"
        self.world.data["user"].append(self.world.key(name))
        self.fx.later()
        return self.fx.scan()

    def test_a_repository_created_while_single_sign_on_withheld_results(self):
        self.world.repo("me/app")
        self.fx.scan()
        self.world.data["headers"] = {"user/repos": {
            "X-Github-Sso": "partial-results; organizations=9"}}
        self.fx.later()
        self.assertEqual(self.lapse("me/fresh").new, ["me/fresh#1"])
        self.assertEqual(self.fx.entry("me/fresh")["cutoff"], iso(NOW))

    def test_a_repository_created_while_the_token_lacked_the_repo_scope(self):
        self.world.repo("me/app")
        self.fx.scan()
        self.world.data["scopes"] = "public_repo"
        self.fx.later()
        self.assertEqual(self.lapse("me/fresh").new, ["me/fresh#1"])
        self.assertEqual(self.fx.entry("me/fresh")["cutoff"], iso(NOW))

    def test_results_withheld_from_one_listing_hold_every_source_time(self):
        self.world.repo("acme/lib", org="acme")
        self.fx.scan()
        self.world.data["headers"] = {"orgs/acme/repos": {
            "X-Github-Sso": "partial-results; organizations=9"}}
        self.settle()
        self.assertEqual(set(self.fx.state()["sources"].values()), {iso(NOW)})

    def hidden_since_the_start(self, path):
        self.world.repo("me/app")
        self.world.repo("acme/lib", user=False, org="acme")
        self.world.issue("acme/lib", 1, created=NOW - DAY)
        self.world.rule("rest", path=path, status=500)
        self.assertEqual(self.fx.scan().doc["verdict"], "partial")
        self.fx.later()
        self.file("acme/lib", 2)
        self.settle()
        self.world.heal()
        self.fx.later()
        result = self.fx.scan()
        self.assertEqual(result.new, ["acme/lib#2"])
        self.assertEqual(result.items["acme/lib#1"]["changes"], [])
        self.assertEqual(self.fx.entry("acme/lib")["cutoff"], iso(NOW))

    def test_an_organisation_listing_failing_since_the_first_scan(self):
        self.hidden_since_the_start("orgs/acme/repos")

    def test_the_organisation_check_failing_since_the_first_scan(self):
        self.hidden_since_the_start("user/orgs")

    def test_an_organisation_whose_listing_fails_when_it_is_first_seen(self):
        self.world.repo("me/app")
        self.fx.scan()
        self.settle()
        before = self.fx.now
        self.world.repo("newco/tool", user=False, org="newco")
        self.world.issue("newco/tool", 1, created=before - DAY)
        self.world.rule("rest", path="orgs/newco/repos", status=500)
        self.fx.later()
        self.file("newco/tool", 2)
        self.settle()
        self.world.heal()
        self.fx.later()
        result = self.fx.scan()
        self.assertEqual(result.new, ["newco/tool#2"])
        self.assertEqual(self.fx.entry("newco/tool")["cutoff"], iso(before))

    def test_a_recovered_listing_is_silent_again_about_what_comes_into_view(self):
        self.simple()
        self.fx.scan()
        self.world.data["scopes"] = "public_repo"
        self.settle()
        self.world.data["scopes"] = "repo"
        self.settle()
        recovered = self.fx.now
        self.world.repo("newco/tool", org="newco")
        self.world.issue("newco/tool", 1, created=recovered - HOUR)
        self.fx.later()
        self.assertEqual(self.fx.scan().new, [])
        self.assertEqual(self.fx.entry("newco/tool")["cutoff"], iso(recovered))

    def test_the_cutoff_does_not_depend_on_which_source_comes_first(self):
        previous = {"user": iso(NOW), "org:acme": iso(NOW - DAY)}
        for sources in (["user", "org:acme"], ["org:acme", "user"]):
            got = scan.cutoff_of({"baseline_at": iso(0)}, previous, sources, iso(NOW + HOUR), False)
            self.assertEqual(got, iso(NOW - DAY), sources)

    def test_the_earliest_of_differing_source_times_is_the_cutoff(self):
        self.world.repo("me/app")
        self.world.repo("acme/one", org="acme")
        self.fx.scan()
        self.world.rule("rest", path="orgs/acme/repos", status=500)
        self.settle()
        times = self.fx.state()["sources"]
        self.assertEqual((times["org:acme"], times["user"]), (iso(NOW), iso(self.fx.now)))
        self.world.repo("acme/two", org="acme")
        self.world.issue("acme/two", 1, created=NOW + 60)
        self.world.heal()
        self.fx.later()
        self.assertEqual(self.fx.scan().new, ["acme/two#1"])
        self.assertEqual(self.fx.entry("acme/two")["cutoff"], iso(NOW))

    def gains_access(self, break_with):
        """An issue filed in a repository only a failing source would show; then
        you are given the repository directly, before that source answers."""
        self.world.repo("me/app")
        self.world.repo("acme/lib", user=False, org="acme")
        self.fx.scan()
        self.world.rule("rest", path=break_with, status=500)
        self.fx.later()
        self.world.repo("acme/secret", user=False, org="acme")
        self.file("acme/secret", 1)
        self.settle()
        self.world.data["user"].append(self.world.key("acme/secret"))
        self.fx.later()
        result = self.fx.scan()
        self.assertEqual(result.new, ["acme/secret#1"])
        self.assertEqual(self.fx.entry("acme/secret")["cutoff"], iso(NOW))

    def test_access_gained_while_the_organisation_listing_fails(self):
        self.gains_access("orgs/acme/repos")

    def test_access_gained_while_the_organisation_check_fails(self):
        self.gains_access("user/orgs")

    def test_the_owner_is_matched_whatever_its_case(self):
        self.world.repo("me/app")
        self.world.repo("Acme/lib", user=False, org="acme")
        self.fx.scan()
        self.world.rule("rest", path="orgs/acme/repos", status=500)
        self.settle()
        self.world.repo("Acme/secret")
        self.file("Acme/secret", 1)
        self.fx.later()
        self.fx.scan()
        self.assertEqual(self.fx.entry("Acme/secret")["cutoff"], iso(NOW))

    def test_access_gained_while_an_organisation_check_never_worked(self):
        self.world.repo("me/app")
        self.world.rule("rest", path="user/orgs", status=500)
        self.fx.scan()
        self.fx.later()
        self.world.repo("acme/secret", user=False)
        self.file("acme/secret", 1)
        self.settle()
        self.world.data["user"].append(self.world.key("acme/secret"))
        self.fx.later()
        self.assertEqual(self.fx.scan().new, ["acme/secret#1"])

    def test_an_organisation_listing_gains_it_while_your_own_listing_fails(self):
        self.world.repo("me/app")
        self.world.repo("me/second")
        self.world.repo("acme/lib", user=False, org="acme")
        self.fx.scan()
        self.world.data["pages"] = {"user/repos": [[self.world.key("me/app")],
                                                   [self.world.key("me/second")]]}
        self.world.rule("rest", path="user/repos", page=2, status=500)
        self.fx.later()
        self.world.repo("acme/secret", user=False)
        self.file("acme/secret", 1)
        self.settle()
        self.world.data["org"]["acme"].append(self.world.key("acme/secret"))
        self.fx.later()
        self.assertEqual(self.fx.scan().new, ["acme/secret#1"])

    def test_a_failing_organisation_says_nothing_about_other_owners(self):
        self.world.repo("me/app")
        self.world.repo("acme/lib", user=False, org="acme")
        self.fx.scan()
        self.world.rule("rest", path="orgs/acme/repos", status=500)
        self.settle()
        recent = self.fx.now
        self.world.repo("friend/shared")
        self.world.issue("friend/shared", 1, created=recent - HOUR)
        self.fx.later()
        self.assertEqual(self.fx.scan().new, [])
        self.assertEqual(self.fx.entry("friend/shared")["cutoff"], iso(recent))

    def test_a_rename_keeps_the_history(self):
        self.simple()
        self.fx.scan()
        self.world.row("me/app")["full_name"] = "me/renamed"
        self.fx.later()
        self.file("me/renamed", 3)
        result = self.fx.scan()
        self.assertEqual(result.new, ["me/renamed#3"])
        self.assertEqual(result.items["me/renamed#1"]["changes"], [])
        self.assertEqual(len(self.fx.state()["repos"]), 2)

    def test_a_repository_that_leaves_the_listing_and_returns(self):
        self.base()
        full = list(self.world.data["user"])
        self.world.data["user"] = [self.world.key("me/app")]
        result = self.fx.scan(notify="counts")
        self.assertEqual(result.doc["verdict"], "complete")
        self.assertEqual(result.coverage["no_longer_listed"], [{"repo": "me/lib", "items": 2}])
        self.assertNotIn("me/lib#5", result.items)
        self.file("me/lib", 9)
        self.world.close("me/lib", 5)
        self.fx.later(3 * DAY)
        self.fx.scan()
        self.world.data["user"] = full
        self.fx.later()
        back = self.fx.scan()
        self.assertEqual(back.new, ["me/lib#9"])
        self.assertIsNotNone(back.items["me/lib#5"]["closed_at"])
        self.assertEqual(self.fx.entry("me/lib")["cutoff"], iso(NOW))

    def excluded_and_back(self, **config):
        self.base()
        self.file("me/lib", 7)
        self.fx.scan(notify="counts")
        self.assertIn("me/lib#7", self.fx.queued())
        result = self.fx.scan(notify="counts", **config)
        self.assertNotIn("me/lib#5", result.items)
        self.assertEqual(self.fx.pending(notify="counts"), "")
        self.fx.later(DAY)
        self.world.issue("me/lib", 8, created=self.fx.now - 100)
        self.fx.later(DAY)
        self.fx.scan(**config)
        last = self.fx.now
        self.fx.later()
        self.file("me/lib", 9)

    def test_an_excluded_repository_returns_without_its_backlog(self):
        self.excluded_and_back(exclude=["me/lib"])
        back = self.fx.scan()
        self.assertEqual(back.found, ["me/lib#9"])
        self.assertEqual(back.new, ["me/lib#7", "me/lib#9"])

    def test_an_unarchived_repository_returns_without_its_backlog(self):
        self.base()
        self.world.row("me/lib")["archived"] = True
        self.fx.scan()
        self.fx.later(DAY)
        self.world.issue("me/lib", 8, created=self.fx.now - 100)
        self.fx.later(DAY)
        self.fx.scan()
        self.world.row("me/lib")["archived"] = False
        self.fx.later()
        self.file("me/lib", 9)
        back = self.fx.scan()
        self.assertEqual(back.new, ["me/lib#9"])
        self.assertEqual(back.items["me/lib#8"]["changes"], [])

    def test_an_exclusion_applies_to_a_repository_the_listing_missed(self):
        self.base()
        self.world.data["pages"] = {"user/repos": [[self.world.key("me/app")],
                                                   [self.world.key("me/lib")]]}
        self.world.rule("rest", path="user/repos", page=2, status=500)
        result = self.fx.scan(exclude=["me/lib"])
        self.assertNotIn("me/lib#5", result.items)
        self.assertEqual(self.fx.entry("me/lib")["out_of_scope"], "excluded")


class StateTest(Case):
    def test_the_state_is_owner_only_and_written_whole(self):
        self.simple()
        self.fx.scan()
        path = self.fx.state_dir / "scan.json"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        inode = path.stat().st_ino
        self.fx.scan()
        self.assertNotEqual(path.stat().st_ino, inode)
        self.assertEqual(self.fx.state()["version"], 1)

    def test_a_state_that_cannot_be_read_is_never_overwritten(self):
        self.simple()
        path = self.fx.state_dir / "scan.json"
        for content in (b"{not json", b'{"version": 2}', b"[]", b"", b"\xff\xfe",
                        b'{"version": 1, "account": "me"}'):
            path.write_bytes(content)
            self.fx.forget_calls()
            result = self.fx.scan()
            self.assertEqual(result.code, 3, content)
            self.assertIn("move state/scan.json aside", result.err)
            self.assertEqual(path.read_bytes(), content)
            self.assertEqual(self.fx.calls(), [])

    def test_a_ledger_with_a_damaged_item_is_refused_not_rewritten(self):
        self.simple()
        self.fx.scan()
        path = self.fx.state_dir / "scan.json"
        good = path.read_text()
        for key, value in (("created", None), ("updated", "soon"), ("who", "robot"),
                           ("closed_at", 7), ("kind", "gist"), ("rev", "x"),
                           ("changes", [None]), ("changes", "updated"), ("new", "yes"),
                           ("draft", None), ("review", 3), ("requested", "no"),
                           ("checks", None), ("found", None), ("found", "soon"),
                           ("seen_at", 5), ("title", None), ("looked", 5)):
            # Each case from the good ledger: one damage must not mask the next.
            state = json.loads(good)
            next(iter(next(iter(state["repos"].values()))["items"].values()))[key] = value
            path.write_text(json.dumps(state))
            before = path.read_bytes()
            self.fx.forget_calls()
            result = self.fx.scan()
            self.assertEqual(result.code, 3, key)
            self.assertEqual((path.read_bytes(), self.fx.calls()), (before, []), key)

    def test_a_ledger_with_a_damaged_number_or_queue_is_refused(self):
        self.simple()
        self.fx.scan(notify="counts")
        self.fx.later()
        self.file("me/app", 3)
        self.fx.scan(notify="counts")
        path = self.fx.state_dir / "scan.json"
        good = path.read_text()
        self.assertEqual(len(json.loads(good)["queued"]), 1)

        def queued(state, value):
            state["queued"][0]["number"] = value

        def numbered(state, value):
            items = next(iter(state["repos"].values()))["items"]
            items[value] = items.pop(next(iter(items)))

        def done(state, value):
            next(iter(state["repos"].values()))["done"] = [value]

        def repo_field(field):
            def change(state, value):
                next(iter(state["repos"].values()))[field] = value
            change.__name__ = field
            return change

        def queued_field(field):
            def change(state, value):
                state["queued"][0][field] = value
            return change

        def source(state, value):
            state["sources"]["user"] = value

        def baseline(state, value):
            state["baseline_at"] = value

        def counter(state, value):
            state["seq"] = value

        for change, value in ((queued, 0), (queued, True), (numbered, "0"), (numbered, "007"),
                              (done, 0), (done, "3"), (done, True),
                              (queued_field("kind"), "gist"), (queued_field("author"), None),
                              (source, "not a date"), (source, None), (baseline, "soon"),
                              (repo_field("tried_at"), 5), (repo_field("read_at"), []),
                              (repo_field("unread_since"), 1), (repo_field("problem"), {}),
                              (repo_field("out_of_scope"), True), (repo_field("private"), "no"),
                              (repo_field("baselined"), None),
                              (counter, -1), (counter, -2), (counter, True)):
            state = json.loads(good)
            change(state, value)
            path.write_text(json.dumps(state))
            before = path.read_bytes()
            self.fx.forget_calls()
            result = self.fx.scan()
            self.assertEqual(result.code, 3, (change.__name__, value))
            self.assertEqual((path.read_bytes(), self.fx.calls()), (before, []), value)

    def test_a_damaged_source_time_is_refused_before_it_reaches_a_cutoff(self):
        self.simple()
        self.fx.scan()
        path = self.fx.state_dir / "scan.json"
        state = json.loads(path.read_text())
        state["sources"]["user"] = "not a date"
        path.write_text(json.dumps(state))
        before = path.read_bytes()
        # A repository new to the ledger would take its cutoff from that time.
        self.world.repo("me/empty")
        self.fx.forget_calls()
        result = self.fx.scan()
        self.assertEqual(result.code, 3)
        self.assertIn("state/scan.json cannot be read", result.err)
        self.assertEqual((path.read_bytes(), self.fx.calls()), (before, []))

    def test_a_negative_sequence_counter_is_refused_before_anything_is_saved(self):
        self.simple()
        self.fx.scan()
        path = self.fx.state_dir / "scan.json"
        state = json.loads(path.read_text())
        state["seq"] = -2
        path.write_text(json.dumps(state))
        before = path.read_bytes()
        # An item to discover: once, it was saved at revision -1 and the next
        # scan refused that ledger.
        self.fx.later()
        self.file("me/app", 3)
        self.fx.forget_calls()
        result = self.fx.scan()
        self.assertEqual(result.code, 3)
        self.assertIn("state/scan.json cannot be read", result.err)
        self.assertEqual((path.read_bytes(), self.fx.calls()), (before, []))

    def test_a_sequence_counter_below_an_item_revision_is_refused(self):
        self.simple()
        self.fx.scan()
        self.fx.later()
        self.file("me/app", 3)
        self.fx.scan()
        path = self.fx.state_dir / "scan.json"
        state = json.loads(path.read_text())
        revs = [item["rev"] for repo in state["repos"].values()
                for item in repo["items"].values()]
        self.assertGreater(max(revs), 0)
        # The next bump would hand out a revision an item already has, and a
        # print acknowledged at that revision would clear the wrong one.
        state["seq"] = max(revs) - 1
        path.write_text(json.dumps(state))
        before = path.read_bytes()
        self.fx.forget_calls()
        result = self.fx.scan()
        self.assertEqual(result.code, 3)
        self.assertIn("state/scan.json cannot be read", result.err)
        self.assertEqual((path.read_bytes(), self.fx.calls()), (before, []))
        # The counter at the highest revision is fine.
        state["seq"] = max(revs)
        path.write_text(json.dumps(state))
        self.assertEqual(self.fx.scan().code, 0)

    def test_a_leftover_temporary_is_removed(self):
        self.simple()
        (self.fx.state_dir / ".scan.json.dead").write_text("x")
        (self.fx.state_dir / ".kv.other").write_text("x")
        self.fx.scan()
        self.assertEqual(sorted(os.listdir(self.fx.state_dir)), [".kv.other", "scan.json"])

    def test_clearing_keeps_a_mark_set_since(self):
        self.simple()
        self.fx.scan()
        self.fx.later()
        self.file("me/app", 3)
        self.world.item("me/app", 1)["updatedAt"] = iso(self.fx.now - 10)
        shown = self.fx.run()
        self.world.item("me/app", 1)["updatedAt"] = iso(self.fx.now)
        self.fx.later()
        self.file("me/app", 4)
        self.fx.scan()
        self.fx.clear(shown.acks)
        items = self.fx.scan().items
        self.assertEqual(items["me/app#1"]["changes"], ["updated"])
        self.assertEqual((items["me/app#3"]["new"], items["me/app#4"]["new"]), (False, True))

    def test_a_mark_set_after_a_closed_item_returned_is_kept(self):
        self.simple()
        self.fx.scan()
        item = self.world.item("me/app", 1)
        self.world.close("me/app", 1)
        self.fx.later()
        shown = self.fx.run()
        self.fx.clear(shown.acks)
        self.world.row("me/app")["issues"].append(item)
        self.fx.scan()
        self.fx.clear(shown.acks)
        self.assertEqual(self.fx.scan().items["me/app#1"]["changes"], ["reopened"])

    def test_a_print_from_another_ledger_marks_nothing(self):
        self.simple()
        self.fx.scan()
        self.fx.later()
        self.file("me/app", 3)
        shown = self.fx.run()
        (self.fx.state_dir / "scan.json").unlink()
        item = self.world.item("me/app", 3)
        row = self.world.row("me/app")
        row["issues"].remove(item)
        self.fx.scan()
        row["issues"].append(item)
        self.fx.later()
        item.update(createdAt=iso(self.fx.now), updatedAt=iso(self.fx.now))
        self.assertEqual(self.fx.scan().new, ["me/app#3"])
        self.assertEqual(shown.acks[0]["rev"], self.fx.entry("me/app")["items"]["3"]["rev"])
        self.fx.clear(shown.acks)
        self.assertEqual(self.fx.scan().new, ["me/app#3"])

    def test_an_item_not_seen_again_still_prints(self):
        self.simple()
        self.fx.scan()
        self.fx.later(DAY)
        self.world.rule(type="items", repo="me/app", fail=True, stderr="gh: x (HTTP 500)")
        text = self.fx.run().text
        self.assertIn(f"(as of {iso(NOW)})", text)


class NotifyTest(Case):
    def news(self, notify="counts"):
        self.simple()
        self.fx.scan(notify=notify)
        self.fx.later()
        self.file("me/app", 3, title="secret title")
        self.file("me/lib", 7, author="bob")
        self.world.pr("me/lib", 8, created=self.fx.now - 50, author="carol")
        self.file("me/app", 4, author="me")
        self.file("me/app", 5, author="dependabot", typename="Bot")
        self.fx.scan(notify=notify)

    def test_counts_names_no_repository(self):
        self.news()
        message = self.fx.pending(notify="counts")
        self.assertEqual(message, "meute scan: 3 new items from other people (2 issues, 1 PR) "
                                  "in 2 repositories. See: meute scan")

    def test_no_message_names_a_repository_author_title_number_or_link(self):
        self.news()
        self.world.data["scopes"] = "public_repo"
        self.fx.later(2 * DAY)
        self.fx.scan(notify="counts")
        self.fx.later(2 * DAY)
        self.fx.scan(notify="counts")
        message = self.fx.pending(notify="counts")
        self.assertIn("incomplete for over 24h", message)
        for word in ("me/", "app", "lib", "alice", "bob", "carol", "secret", "#", "http",
                     "github.com"):
            self.assertNotIn(word, message)
        self.assertEqual(re.findall(r"\d+", message), ["3", "2", "1", "2", "24"])

    def test_counts_singular(self):
        self.simple()
        self.fx.scan(notify="counts")
        self.fx.later()
        self.file("me/app", 3)
        self.fx.scan(notify="counts")
        self.assertEqual(self.fx.pending(notify="counts"),
                         "meute scan: 1 new item from other people (1 issue) in 1 repository. "
                         "See: meute scan")

    def test_a_queued_item_keeps_only_what_a_count_needs(self):
        self.news()
        self.assertEqual({frozenset(row) for row in self.fx.state()["queued"]},
                         {frozenset({"repo", "number", "kind", "author"})})

    def test_detail_is_refused_not_downgraded(self):
        self.news()
        for verb in ("pending", "delivered"):
            code, out, err = self.fx.call(verb, "--state-dir", str(self.fx.state_dir),
                                          "--config", json.dumps({**self.fx.config,
                                                                  "notify": "detail"}))
            self.assertEqual((code, out), (1, ""), verb)
            self.assertIn("scan.notify must be counts", err)
        result = self.fx.scan(notify="detail")
        self.assertEqual((result.code, result.text), (1, ""))
        self.assertEqual(len(self.fx.queued()), 3)

    def test_a_repository_that_is_no_longer_listed_is_not_counted(self):
        self.news()
        self.world.data["user"].remove(self.world.key("me/lib"))
        self.fx.later()
        self.fx.scan(notify="counts")
        self.assertEqual(self.fx.state()["repos"][str(self.world.row("me/lib")["id"])]
                         ["out_of_scope"], "unlisted")
        self.assertIn("1 new item from other people (1 issue) in 1 repository",
                      self.fx.pending(notify="counts"))

    def test_it_stays_queued_until_delivered_and_never_repeats(self):
        self.news()
        message = self.fx.pending(notify="counts")
        self.assertEqual(self.fx.pending(notify="counts"), message)
        self.fx.view(notify="counts")
        self.assertEqual(self.fx.scan(notify="counts").new, [])
        self.assertEqual(self.fx.pending(notify="counts"), message,
                         "viewing must not consume a notification")
        self.fx.delivered(notify="counts")
        self.assertEqual(self.fx.pending(notify="counts"), "")
        self.fx.later()
        self.fx.scan(notify="counts")
        self.assertEqual(self.fx.pending(notify="counts"), "")

    def test_every_queued_item_goes_in_one_message(self):
        self.world.repo("me/app")
        self.fx.scan(notify="counts")
        for number in range(1, 121):
            self.fx.later(60)
            self.file("me/app", number)
            if number in (1, 70, 120):
                self.fx.scan(notify="counts")
        self.assertIn("120 new items", self.fx.pending(notify="counts"))
        self.fx.delivered(notify="counts")
        self.assertEqual((self.fx.pending(notify="counts"), self.fx.queued()), ("", []))

    def test_nothing_is_counted_for_another_pinned_account(self):
        self.news()
        for account in ("someone-else", "SOMEONE-ELSE"):
            self.assertEqual(self.fx.pending(notify="counts", account=account), "")
            self.fx.delivered(notify="counts", account=account)
        self.assertEqual(len(self.fx.queued()), 3)
        self.assertIn("3 new items", self.fx.pending(notify="counts", account="ME"))

    def test_without_notify_nothing_is_queued_and_enabling_sends_no_backlog(self):
        self.news(None)
        self.assertEqual(self.fx.state()["queued"], [])
        self.fx.scan(notify="counts")
        self.assertEqual(self.fx.pending(notify="counts"), "")

    def test_disabling_drops_what_was_queued(self):
        self.news()
        self.assertEqual(self.fx.pending(), "")
        self.fx.scan()
        self.assertEqual(self.fx.state()["queued"], [])

    def test_disabling_drops_what_was_queued_even_when_the_listing_fails(self):
        self.news()
        self.assertEqual(len(self.fx.state()["queued"]), 3)
        self.world.rule("rest", path="user/repos", status=503)
        self.fx.later()
        result = self.fx.scan()
        self.assertEqual((result.code, result.doc["verdict"]), (1, "failed"))
        self.assertEqual(self.fx.state()["queued"], [])
        # Turned on again: no backlog from before it was turned off.
        self.assertEqual(self.fx.pending(notify="counts"), "")

    def test_a_repository_excluded_since_is_not_counted_even_if_no_scan_ran(self):
        # A scan that fails never reaches the listing, yet delivery follows it.
        self.news()
        self.assertIn("1 new item from other people (1 issue) in 1 repository",
                      self.fx.pending(notify="counts", exclude=["me/lib"]))
        self.fx.delivered(notify="counts", exclude=["me/lib"])
        self.assertEqual(self.fx.pending(notify="counts", exclude=["me/lib"]), "")
        self.assertEqual(sorted(self.fx.queued()), ["me/lib#7", "me/lib#8"])


class LimitedTokenTest(Case):
    """#90 B: a token that lists only what it was granted hides repositories,
    and what was filed in them meanwhile is not backlog when they appear."""

    def setUp(self):
        super().setUp()
        self.world.repo("me/app")
        self.world.issue("me/app", 1)
        self.world.repo("me/hidden", user=False)
        self.fx.scan()
        self.fx.later()

    def limited(self):
        self.world.data["scopes"] = None

    def reveal(self, name="me/hidden"):
        self.world.data["user"].append(self.world.key(name))

    def test_what_a_hidden_repository_gained_meanwhile_is_new_when_it_appears(self):
        self.limited()
        self.world.issue("me/hidden", 1, created=self.fx.now - 600)
        self.assertEqual(self.fx.scan().code, 0)
        self.fx.later()
        self.reveal()
        result = self.fx.scan()
        self.assertEqual(result.new, ["me/hidden#1"])

    def test_still_so_after_the_listing_that_missed_it_has_moved_the_sources_on(self):
        self.limited()
        for _ in range(3):
            self.fx.later()
            self.fx.scan()
        self.world.issue("me/hidden", 1, created=self.fx.now - 3 * HOUR)
        self.fx.later()
        self.reveal()
        self.assertEqual(self.fx.scan().new, ["me/hidden#1"])

    def test_the_same_with_a_token_that_has_scopes_is_backlog_as_before(self):
        self.world.issue("me/hidden", 1, created=self.fx.now - 600)
        self.fx.scan()
        self.fx.later()
        self.reveal()
        self.assertEqual(self.fx.scan().new, [])

    def test_a_repository_excluded_in_plain_view_is_not_backlog_when_included(self):
        self.reveal("me/hidden")
        self.limited()
        self.world.issue("me/hidden", 1, created=self.fx.now - 600)
        self.fx.scan(exclude=["me/hidden"])
        self.fx.later()
        self.assertEqual(self.fx.scan().new, [])

    def test_excluded_organisation_backlog_stays_quiet_without_hiding_new_work(self):
        self.limited()
        name = self.world.repo("acme/lib")
        self.world.issue(name, 1, created=self.fx.now - 600)
        # With no scopes header, user/repos advances but user/orgs cannot.
        result = self.fx.scan(exclude=[name])
        self.assertIn("organisations", " ".join(result.coverage["listing_incomplete"]))
        sources = self.fx.state()["sources"]
        self.assertLess(sources["organisations"], sources["user"])
        self.fx.later()
        self.world.issue(name, 2, created=self.fx.now - 600)
        hidden = self.world.repo("acme/hidden")
        self.world.issue(hidden, 1, created=self.fx.now - HOUR - 600)
        result = self.fx.scan()
        self.assertIn("acme/lib#1", result.items)
        self.assertCountEqual(result.new, ["acme/lib#2", "acme/hidden#1"])

    def test_previous_entry_uses_the_last_visible_exclusion_across_a_gap(self):
        self.limited()
        name = self.world.repo("acme/lib")
        self.fx.scan()
        self.fx.later()
        self.world.issue(name, 1, created=self.fx.now - 600)
        self.fx.scan(exclude=[name])
        self.fx.later()
        self.world.data["user"].remove(self.world.key(name))
        self.world.issue(name, 2, created=self.fx.now - 600)
        self.fx.scan()
        self.fx.later()
        self.reveal(name)
        self.assertEqual(self.fx.scan().new, ["acme/lib#2"])
        self.assertNotIn(self.world.key(name), self.fx.state().get("excluded_at", {}))

    def test_only_a_complete_listing_forgets_missing_exclusions(self):
        self.limited()
        name = self.world.repo("acme/lib")
        key = self.world.key(name)
        self.fx.scan(exclude=[name])
        self.world.data["user"].remove(key)
        self.fx.scan()
        self.assertIn(key, self.fx.state()["excluded_at"])
        self.world.data["scopes"] = "repo, read:org"
        self.fx.scan()
        self.assertNotIn(key, self.fx.state().get("excluded_at", {}))

    def test_limited_listing_alone_cannot_prune_exclusions(self):
        listing = scan.Listing()
        listing.limited = True
        self.assertTrue(listing.whole)
        now = self.fx.state()["baseline_at"]
        state = {"sources": {}, "repos": {}, "excluded_at": {"101": now}}
        scan.update_scope(state, listing, {}, now, False, now)
        self.assertEqual(state["excluded_at"], {"101": now})

    def test_bad_exclusion_records_are_refused(self):
        state = self.fx.state()
        self.assertTrue(scan.well_formed({**state, "excluded_at": {"101": state["baseline_at"]}}))
        for value in ([], {"0101": state["baseline_at"]}, {"101": "bad"},
                      {"101": "2000-01-01T00:00:00Z"}):
            self.assertFalse(scan.well_formed({**state, "excluded_at": value}), value)

    def test_a_scan_with_scopes_that_is_whole_ends_the_record(self):
        self.limited()
        self.fx.scan()
        self.assertIn("limited", self.fx.state())
        self.world.data["scopes"] = "repo, read:org"
        self.fx.later()
        self.fx.scan()
        self.assertNotIn("limited", self.fx.state())

    def test_a_row_it_cannot_use_keeps_the_record(self):
        self.limited()
        self.fx.scan()
        self.world.data["scopes"] = "repo, read:org"
        self.world.repo("-evil/x")
        self.fx.later()
        self.fx.scan()
        self.assertIn("limited", self.fx.state())
        self.world.issue("me/hidden", 1, created=self.fx.now - 600)
        self.fx.later()
        self.reveal()
        self.assertEqual(self.fx.scan().new, ["me/hidden#1"])

    def test_a_ledger_from_before_the_record_starts_it_at_the_first_limited_scan(self):
        self.assertNotIn("limited", self.fx.state())
        self.limited()
        self.fx.scan()
        record = self.fx.state()["limited"]
        self.assertEqual(record["since"], self.fx.state()["baseline_at"])
        self.assertEqual(record["listed"], [self.world.key("me/app")])

    def test_a_malformed_record_is_refused_before_anything_is_saved(self):
        self.limited()
        self.fx.scan()
        path = self.fx.state_dir / "scan.json"
        good = json.loads(path.read_text())
        listed = [self.world.key("me/app")]
        for record in ({"since": "2000-01-01T00:00:00Z", "listed": listed},
                       {"since": good["limited"]["since"], "listed": ["0101"]},
                       {"since": good["limited"]["since"], "listed": ["+101"]},
                       {"since": good["limited"]["since"], "listed": ["9" * 30]},
                       {"since": good["limited"]["since"], "listed": [101, 102]},
                       {"since": good["limited"]["since"], "listed": ["102", "101"]},
                       {"since": "soon", "listed": listed}, {"listed": listed}, []):
            path.write_text(json.dumps({**good, "limited": record}))
            before = path.read_bytes()
            self.fx.forget_calls()
            result = self.fx.scan()
            self.assertEqual(result.code, 3, record)
            self.assertEqual((path.read_bytes(), self.fx.calls()), (before, []), record)


class DeadlineTest(Case):
    """#90 E: a repository has had its turn only if a call naming it went out."""

    def fill(self, name, issues=1):
        self.world.repo(name)
        for number in range(1, issues + 1):
            self.world.issue(name, number, created=NOW - 20 * DAY + number)

    def tried(self):
        return {r["name"]: r["tried_at"] for r in self.fx.state()["repos"].values()}

    def expiring(self, when):
        """Graphql, with the deadline gone just after the call `when` says."""
        original = scan.Api.graphql
        calls = []

        def graphql(api, query, variables):
            reply = original(api, query, variables)
            calls.append(query)
            if when(query, calls):
                api.gh.deadline = time.monotonic() - 1
            return reply
        return mock.patch.object(scan.Api, "graphql", graphql)

    def test_a_deadline_before_dispatch_marks_nothing_tried(self):
        for name in ("me/a", "me/b"):
            self.fill(name)
        self.fx.scan()
        before = self.tried()
        self.fx.later()
        original = scan.Api.graphql

        def out_of_time(api, query, variables):
            api.gh.deadline = time.monotonic() - 1
            return original(api, query, variables)

        with mock.patch.object(scan.Api, "graphql", out_of_time):
            result = self.fx.scan()
        self.assertEqual(result.code, 1)
        self.assertEqual(self.tried(), before)

    def test_a_page_refused_at_the_deadline_is_not_tried(self):
        for name in ("me/a", "me/b"):
            self.fill(name)
        self.fx.scan()
        before = self.tried()
        self.fx.later()
        self.fx.forget_calls()
        with self.expiring(lambda query, calls: "orderBy" not in query):
            self.fx.scan()
        self.assertEqual(self.tried(), before)
        self.assertEqual(len(self.fx.queries("items")), 0)

    def test_a_timed_out_counts_query_is_recorded_when_its_halves_are_refused(self):
        for name in ("me/a", "me/b", "me/c", "me/d"):
            self.fill(name)
        self.fx.scan()
        first = self.tried()
        self.fx.later()
        self.world.rule(type="counts", min_aliases=2, sleep=3)
        with mock.patch.object(scan, "COUNTS_BATCH", 2), \
                mock.patch.object(gh_triage, "CALL_TIMEOUT", 1.0), \
                self.expiring(lambda query, calls: len(calls) == 1):
            self.fx.scan()
        second = self.tried()
        self.assertGreater(second["me/a"], first["me/a"])
        self.assertGreater(second["me/b"], first["me/b"])
        self.assertEqual((second["me/c"], second["me/d"]), (first["me/c"], first["me/d"]))
        # So the next scan asks the two it never reached first.
        self.world.heal()
        self.fx.forget_calls()
        self.fx.later()
        with mock.patch.object(scan, "COUNTS_BATCH", 2):
            self.fx.scan()
        self.assertEqual(asked(self.fx.queries("counts")[0]), ["me/c", "me/d"])

    def test_a_batch_that_recovers_through_its_halves_does_not_mark_every_repository(self):
        for name in ("me/a", "me/b"):
            self.fill(name)
        self.fill("me/empty", issues=0)
        self.fx.scan()
        first = self.tried()
        self.fx.later()
        self.world.rule(type="counts", min_aliases=2, sleep=3)
        # Counts recover in halves; the deadline then goes before any item page.
        with mock.patch.object(gh_triage, "CALL_TIMEOUT", 1.0), \
                self.expiring(lambda query, calls: len(calls) == 5):
            self.fx.scan()
        second = self.tried()
        self.assertEqual((second["me/a"], second["me/b"]), (first["me/a"], first["me/b"]))
        self.assertGreater(second["me/empty"], first["me/empty"])


class OldLedgerTest(Case):
    """Ledgers written while notifications could name items one by one."""

    def ledger(self, mode, bound=True):
        self.simple()
        self.fx.scan(notify="counts")
        self.fx.later()
        self.file("me/app", 3)
        self.file("me/lib", 7, author="bob")
        self.fx.scan(notify="counts")
        path = self.fx.state_dir / "scan.json"
        state = json.loads(path.read_text())
        rows = state.pop("queued")
        state["outbox"] = [{**row, "found": iso(self.fx.now)} for row in rows]
        if bound:
            state["bound"] = {"account": "me", "pin": "", "notify": mode, "alert": "x" * 64}
        path.write_text(json.dumps(state))
        return path

    def test_it_loads_and_its_queue_is_never_sent(self):
        for mode, bound in (("detail", True), ("counts", True), (None, False)):
            with self.subTest(mode=mode, bound=bound):
                self.setUp()
                path = self.ledger(mode, bound)
                self.assertEqual(self.fx.pending(notify="counts"), "")
                self.fx.delivered(notify="counts")
                self.assertIn("outbox", json.loads(path.read_text()))
                result = self.fx.scan(notify="counts")
                self.assertEqual(result.code, 0, result.err)
                self.assertEqual(self.fx.pending(notify="counts"), "")
                state = self.fx.state()
                self.assertEqual(state["queued"], [])
                self.assertFalse({"outbox", "bound"} & set(state))
                # Only the queue is gone: the items and their marks are kept.
                self.assertEqual(sorted(result.new), ["me/app#3", "me/lib#7"])

    def test_it_still_queues_what_is_new_after_it(self):
        self.ledger("detail")
        self.fx.later()
        self.file("me/app", 9)
        self.fx.scan(notify="counts")
        self.assertEqual(self.fx.queued(), ["me/app#9"])
        self.assertIn("1 new item from other people", self.fx.pending(notify="counts"))


class OutputTest(Case):
    def test_people_first_then_bots_then_us_newest_first(self):
        self.world.repo("me/app")
        self.world.issue("me/app", 1, author="me", created=NOW - DAY)
        self.world.issue("me/app", 2, author="x[bot]", created=NOW - DAY)
        self.world.issue("me/app", 3, author="alice", created=NOW - 3 * DAY)
        self.world.issue("me/app", 4, author="bob", created=NOW - 2 * DAY)
        text = self.fx.run().text
        order = [text.index(f"me/app#{n} ") for n in (4, 3, 2, 1)]
        self.assertEqual(order, sorted(order))
        self.assertEqual([i["number"] for i in self.fx.scan().doc["items"]], [4, 3, 2, 1])

    def test_sections_come_in_order(self):
        self.simple()
        self.fx.scan()
        self.fx.later()
        self.file("me/app", 3)
        self.world.item("me/app", 1)["updatedAt"] = iso(self.fx.now)
        self.world.close("me/app", 2)
        text = self.fx.run().text
        marks = [text.index(s) for s in ("New (1)", "Activity (1)", "No longer open (1)",
                                          "Open, unchanged (1)", "Coverage")]
        self.assertEqual(marks, sorted(marks))
        self.assertIn("changed: updated", text)

    def test_third_party_text_cannot_drive_the_terminal(self):
        self.world.repo("me/app")
        hostile = "a\x1b]0;owned\x07\x1b[2J‮b​c\r\nNew (99)\ud800\x9b31m"
        self.world.issue("me/app", 1, title=hostile, author="e\x1bvil")
        self.world.rule(type="items", repo="me/zz", errors=[])
        self.world.repo("me/zz")
        self.world.issue("me/zz", 1)
        self.world.rule(type="items", repo="me/zz", null=True,
                        errors=[{"message": "bad\x1b[31m‮message", "path": ["{alias}"]}])
        result = self.fx.run()
        kept = (self.fx.state_dir / "scan.json").read_text()
        for text in (result.text, self.fx.scan().text):
            for char in ("\x1b", "\x07", "‮", "​", "\r", "\x9b", "\ud800"):
                self.assertNotIn(char, text)
        self.assertNotIn("\n  New (99)", result.text)
        self.assertNotIn("\\u001b", kept)

    def test_the_summary_for_the_timer(self):
        self.simple()
        self.fx.scan()
        self.fx.later()
        self.file("me/app", 3)
        self.world.rule(type="counts", repo="me/lib", null=True,
                        errors=[{"message": "no access", "path": ["{alias}"]}])
        result = self.fx.run("--notify")
        self.assertEqual(result.acks, [])
        self.assertIn("1 new", result.text)
        self.assertIn("me/lib", result.text)
        self.assertNotIn("Title 3", result.text)

    def test_json_has_the_documented_fields(self):
        self.simple()
        doc = self.fx.scan().doc
        self.assertEqual(set(doc), {"version", "account", "started", "verdict", "items",
                                    "coverage"})
        self.assertEqual(set(doc["items"][0]), {
            "repo", "private", "fork", "number", "kind", "url", "title", "author", "who",
            "created", "updated", "age_days", "draft", "review", "review_requested", "checks",
            "new", "found_this_scan", "changes", "closed_at", "as_of"})


class ManifestTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def write(self, **extra):
        (self.dir / "t.md").write_text("t\n")
        data = {"version": 1,
                "tiers": {"t2": {"tools": "Read", "permission_mode": "dontAsk",
                                 "writes_code": False, "network": "proxied"}},
                "tasks": {"audit": {"tier": "t2", "template": "t.md", "slots": ["daily"]}},
                "repos": [{"name": "a", "path": str(self.dir), "spec": "s", "tasks": ["audit"]}],
                **extra}
        path = self.dir / "repos.yaml"
        path.write_text(yaml.safe_dump(data))
        return str(path)

    def run_manifest(self, *argv):
        return subprocess.run(
            [sys.executable, str(SOURCE / "lib" / "manifest.py"), *argv],
            capture_output=True, text=True, env={**os.environ, "MEUTE_ROOT": str(self.dir)})

    def test_an_absent_section(self):
        path = self.write()
        done = self.run_manifest("scan", path)
        self.assertEqual(json.loads(done.stdout)["configured"], False)
        self.assertEqual(self.run_manifest("validate", path).stderr, "")

    def test_an_empty_mapping_is_configured_with_the_defaults(self):
        got = json.loads(self.run_manifest("scan", self.write(scan={})).stdout)
        self.assertEqual(got, {"configured": True, "account": None, "include": ["*/*"],
                               "exclude": [], "own_logins": [], "calendar": "hourly",
                               "notify": None})

    def test_a_full_section(self):
        section = {"account": "me", "include": ["me/*"], "exclude": ["*/*-mirror"],
                   "own_logins": ["me-at-work"], "calendar": "*:0/30", "notify": "counts"}
        got = json.loads(self.run_manifest(
            "scan", self.write(scan=section, policy={"alert_cmd": "cat"})).stdout)
        self.assertEqual(got, {"configured": True, **section})

    def test_invalid_sections_warn_the_fleet_and_fail_the_scan(self):
        good = self.run_manifest("queue", self.write(), "daily").stdout
        self.assertTrue(good)
        secret = "ghp_" + "a" * 40
        bad = [None, [], "yes", {"acount": "me"}, {"account": ""}, {"account": None},
               {"account": secret}, {"include": "me/*"}, {"include": []}, {"include": ["me"]},
               {"include": ["a/b/c"]}, {"exclude": ["me/[ab]"]}, {"exclude": [3]},
               {"exclude": None}, {"calendar": ""}, {"calendar": "a\nb"}, {"calendar": 5},
               {"notify": "all"}, {"notify": True}, {"notify": None}, {"notify": "detail"},
               {"notify": "Detail"},
               {"own_logins": "me"}, {"own_logins": None}, {"own_logins": [3]},
               {"own_logins": [""]}, {"own_logins": ["two words"]}, {"own_logins": ["x[bot]"]},
               {"own_logins": ["me", secret]}, {"own_logins": secret},
               {"own_logins": {secret: 1}}]
        for section in bad:
            path = self.write(scan=section)
            validate = self.run_manifest("validate", path)
            self.assertEqual(validate.returncode, 0, section)
            self.assertIn("warning: scan", validate.stderr, section)
            self.assertEqual(self.run_manifest("queue", path, "daily").stdout, good)
            done = self.run_manifest("scan", path)
            self.assertEqual((done.returncode, done.stdout), (2, ""), section)
            self.assertNotIn(secret, done.stderr + validate.stderr)

    def test_notify_detail_is_refused_by_name(self):
        path = self.write(scan={"notify": "detail"}, policy={"alert_cmd": "cat"})
        done = self.run_manifest("scan", path)
        self.assertEqual((done.returncode, done.stdout), (2, ""))
        self.assertIn("scan.notify: detail is no longer offered", done.stderr)
        self.assertIn("counts only", done.stderr)

    def test_notify_without_an_alert_command_warns(self):
        done = self.run_manifest("validate", self.write(scan={"notify": "counts"}))
        self.assertEqual(done.returncode, 0)
        self.assertIn("alert_cmd", done.stderr)

    def test_the_tracked_example_is_valid_when_uncommented(self):
        text = (SOURCE / "repos.yaml").read_text()
        start = text.index("# scan:\n")
        block = []
        for line in text[start:].splitlines():
            if not line.startswith("#"):
                break
            block.append(line[2:])
        data = yaml.safe_load("\n".join(block))
        self.assertTrue(manifest.checked_scan(data)["configured"])
        self.assertEqual(manifest.checked_scan(data)["own_logins"], ["your-second-login"])


class CommandTest(unittest.TestCase):
    """`meute scan` end to end: the shell's half."""

    def setUp(self):
        self.fx = Fixture(self)
        self.root = self.fx.dir / "root"
        (self.root / "state").mkdir(parents=True)
        for name in ("bin", "lib"):
            (self.root / name).symlink_to(SOURCE / name)
        self.fx.state_dir = self.root / "state"
        self.world = self.fx.world
        self.world.repo("me/app")
        self.world.issue("me/app", 1)
        self.manifest({})

    def manifest(self, section, alert=""):
        data = {"version": 1, "policy": {"alert_cmd": alert}}
        if section is not None:
            data["scan"] = section
        (self.root / "repos.yaml").write_text(yaml.safe_dump(data))

    def environ(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("MEUTE_")}
        env.update(self.fx.env(**extra))
        env["MEUTE_MANIFEST"] = str(self.root / "repos.yaml")
        return env

    def command(self, *args):
        return [str(self.root / "bin" / "meute"), "scan", *args]

    def meute(self, *args, **extra):
        return subprocess.run(self.command(*args), capture_output=True, text=True,
                              env=self.environ(**extra), timeout=60)

    def on_a_terminal(self, *args, **extra):
        parent, child = pty.openpty()
        done = subprocess.Popen(self.command(*args), stdout=child, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, env=self.environ(**extra))
        os.close(child)
        chunks = []
        while True:
            try:
                chunk = os.read(parent, 65536)
            except OSError:
                break
            if not chunk:
                break
            chunks.append(chunk)
        _, err = done.communicate(timeout=60)
        os.close(parent)
        return done.returncode, b"".join(chunks).decode(), err.decode()

    def news(self):
        self.assertEqual(self.meute().returncode, 0)
        self.fx.later()
        self.world.issue("me/app", 3, created=self.fx.now - 60)
        self.world.item("me/app", 1)["updatedAt"] = iso(self.fx.now)
        self.assertEqual(self.meute("--json").returncode, 0)

    def marks(self):
        items = self.fx.entry("me/app")["items"]
        return items["3"]["new"], items["1"]["changes"]

    def test_piped_json_and_notify_clear_nothing(self):
        self.news()
        plain = self.meute()
        self.assertIn("me/app#3", plain.stdout)
        self.assertIn("not marked as seen: output is not a terminal", plain.stderr)
        self.assertEqual(self.meute("--new").returncode, 0)
        self.assertEqual(json.loads(self.meute("--json").stdout)["verdict"], "complete")
        self.assertEqual(self.on_a_terminal("--json")[0], 0)
        self.assertEqual(self.on_a_terminal("--notify")[0], 0)
        self.assertEqual(self.marks(), (True, ["updated"]))

    def test_a_terminal_clears_what_it_printed(self):
        self.news()
        code, out, err = self.on_a_terminal("--new")
        self.assertEqual(code, 0, err)
        self.assertIn("me/app#3", out)
        self.assertEqual(self.marks(), (False, ["updated"]))
        code, out, _ = self.on_a_terminal()
        self.assertIn("Activity (1)", out)
        self.assertEqual(self.marks(), (False, []))

    def test_a_print_that_fails_clears_nothing(self):
        self.news()
        (self.fx.bin / "cat").write_text("#!/bin/sh\nexit 1\n")
        (self.fx.bin / "cat").chmod(0o755)
        code, _, err = self.on_a_terminal()
        self.assertNotEqual(code, 0, err)
        self.assertEqual(self.marks(), (True, ["updated"]))

    def test_a_broken_pipe_clears_nothing(self):
        self.news()
        done = subprocess.Popen(self.command(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=self.environ())
        done.stdout.close()
        done.stderr.read()
        done.stderr.close()
        self.assertNotEqual(done.wait(timeout=60), 0)
        self.assertEqual(self.marks(), (True, ["updated"]))

    def test_a_failed_scan_clears_nothing_and_exits_one(self):
        self.news()
        self.world.rule(type="counts", fail=True, stderr="gh: Server Error (HTTP 500)")
        code, out, _ = self.on_a_terminal()
        self.assertEqual(code, 1)
        self.assertIn("me/app#3", out)
        self.assertEqual(self.marks(), (True, ["updated"]))

    def test_the_private_directory_is_removed(self):
        scratch = self.fx.dir / "tmp"
        scratch.mkdir()
        self.assertEqual(self.meute(TMPDIR=str(scratch)).returncode, 0)
        self.assertEqual(os.listdir(scratch), [])

    def test_usage(self):
        for args in (["--bogus"], ["--notify", "--json"], ["--notify", "--new"], ["extra"]):
            done = self.meute(*args)
            self.assertEqual(done.returncode, 2, args)
        self.assertEqual(self.fx.calls(), [])

    def test_runs_without_a_section_but_notify_does_nothing(self):
        self.manifest(None)
        done = self.meute("--notify")
        self.assertEqual(done.returncode, 0)
        self.assertIn("no scan: section", done.stderr)
        self.assertEqual(self.fx.calls(), [])
        self.assertEqual(self.meute().returncode, 0)

    def test_an_invalid_section_fails_before_any_call(self):
        self.manifest({"acount": "me"})
        for args in ([], ["--notify"], ["--json"]):
            done = self.meute(*args)
            self.assertEqual(done.returncode, 1, args)
            self.assertIn("scan.acount", done.stderr)
        self.assertEqual(self.fx.calls(), [])

    def test_a_pause_does_not_stop_it(self):
        (self.root / "state" / "hold").write_text(f"hold\t{NOW + DAY}\towner\n")
        self.assertEqual(self.meute().returncode, 0)

    def test_a_held_lock_is_waited_for_then_given_up_on(self):
        with open(self.root / "state" / "scan.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            done = self.meute(MEUTE_SCAN_LOCK_WAIT="1")
        self.assertEqual(done.returncode, 11)
        self.assertIn("waiting for another scan", done.stderr)
        self.assertEqual(self.fx.calls(), [])

    def test_two_scans_run_one_after_the_other(self):
        self.assertEqual(self.meute().returncode, 0)
        self.fx.later()
        self.world.issue("me/app", 3, created=self.fx.now - 60)
        self.world.rule(type="counts", sleep=1)
        self.fx.forget_calls()
        env = self.environ()
        runs = [subprocess.Popen(self.command("--json"), stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, env=env) for _ in range(2)]
        results = [(r.communicate(timeout=60), r.returncode) for r in runs]
        self.assertEqual([code for _, code in results], [0, 0], results)
        self.assertTrue(any("waiting for another scan" in err for (_, err), _ in results))
        order = [argv[1] for argv in self.fx.calls()]
        half = len(order) // 2
        self.assertEqual(order[:half], order[half:])
        found = sum(i["found_this_scan"] for (out, _), _ in results
                    for i in json.loads(out)["items"])
        self.assertEqual(found, 1)

    def test_the_lock_is_free_while_printing(self):
        # A `cat` that waits stands for a person who has left a scan in a pager.
        printing, release = self.fx.dir / "printing", self.fx.dir / "release"
        # Only the first print waits: the second scan prints through it too.
        (self.fx.bin / "cat").write_text(
            f"#!/bin/sh\nif mkdir {q(printing)} 2>/dev/null; then\n"
            f"  while [ ! -e {q(release)} ]; do sleep 0.1; done\nfi\nexec /bin/cat \"$@\"\n")
        (self.fx.bin / "cat").chmod(0o755)
        stuck = subprocess.Popen(self.command(), stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, env=self.environ())
        try:
            deadline = time.monotonic() + 40
            while not printing.exists():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            done = self.meute("--json", MEUTE_SCAN_LOCK_WAIT="20")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertNotIn("waiting for another scan", done.stderr)
            self.assertIsNone(stuck.poll())
        finally:
            release.write_text("")
            stuck.communicate(timeout=60)
        self.assertEqual(stuck.returncode, 0)

    def alerting(self, notify="counts", extra=""):
        sent = self.fx.dir / "sent"
        flag = self.fx.dir / "broken"
        message = q(self.fx.dir / "msg")
        command = (f"{extra}cat > {message}; test ! -e {q(flag)} || exit 7; "
                   f"cat {message} >> {q(sent)}")
        self.manifest({"notify": notify}, alert=command)
        self.assertEqual(self.meute("--notify").returncode, 0)
        self.fx.later()
        self.world.issue("me/app", 3, created=self.fx.now - 60)
        return sent, flag

    def command_line(self):
        return yaml.safe_load((self.root / "repos.yaml").read_text())["policy"]["alert_cmd"]

    def test_a_failed_alert_keeps_the_item_and_a_good_one_sends_it_once(self):
        sent, flag = self.alerting()
        flag.write_text("")
        done = self.meute("--notify")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("scan: policy.alert_cmd failed (exit 7)", done.stderr)
        self.assertFalse(sent.exists())
        self.assertEqual(len(self.fx.state()["queued"]), 1)
        flag.unlink()
        done = self.meute("--notify")
        self.assertEqual(done.returncode, 0, done.stderr)
        # bin/meute declares MANIFEST readonly; nothing in the scan assigns it.
        self.assertNotIn("readonly", done.stderr)
        self.assertEqual(sent.read_text(), "meute scan: 1 new item from other people (1 issue) "
                                           "in 1 repository. See: meute scan\n")
        self.assertEqual(self.fx.state()["queued"], [])
        self.meute("--notify")
        self.assertEqual(sent.read_text().count("new item"), 1)

    def test_a_missing_alert_command_keeps_the_item(self):
        self.manifest({"notify": "counts"})
        self.meute("--notify")
        self.fx.later()
        self.world.issue("me/app", 3, created=self.fx.now - 60)
        done = self.meute("--notify")
        self.assertIn("scan: policy.alert_cmd is not set", done.stderr)
        self.assertEqual(len(self.fx.state()["queued"]), 1)

    def test_a_failed_scan_still_delivers_what_is_queued(self):
        sent, flag = self.alerting()
        self.assertEqual(self.meute("--json").returncode, 0)
        self.world.rule("user", stderr="gh: boom")
        done = self.meute("--notify")
        self.assertEqual(done.returncode, 1)
        self.assertIn("1 new item", sent.read_text())

    def test_notify_detail_is_refused_before_any_call(self):
        sent, flag = self.alerting()
        self.assertEqual(self.meute("--json").returncode, 0)
        self.manifest({"notify": "detail"}, alert=self.command_line())
        self.fx.forget_calls()
        done = self.meute("--notify")
        self.assertEqual(done.returncode, 1)
        self.assertIn("detail is no longer offered", done.stderr)
        self.assertEqual((self.fx.calls(), sent.exists()), ([], False))
        self.assertEqual(len(self.fx.state()["queued"]), 1)

    def test_a_pin_that_is_not_the_ledgers_account_sends_nothing_old(self):
        sent, flag = self.alerting()
        self.assertEqual(self.meute("--json").returncode, 0)
        command = self.command_line()
        # Another account pinned, whose token lookup fails: its scan cannot run,
        # and what is queued is the ledger account's, not its.
        self.manifest({"notify": "counts", "account": "second"}, alert=command)
        self.assertEqual(self.meute("--notify").returncode, 1)
        self.assertFalse(sent.exists())
        # The ledger's own account pinned, but its token now belongs to another
        # login: refused like a state that is someone else's, and nothing sent.
        self.world.data["tokens"]["me"] = PINNED
        self.world.data[f"login of {PINNED}"] = "someone-else"
        self.manifest({"notify": "counts", "account": "me"}, alert=command)
        before = (self.root / "state" / "scan.json").read_bytes()
        done = self.meute("--notify")
        self.assertEqual(done.returncode, 1)
        self.assertIn("authenticates as someone-else", done.stderr)
        self.assertFalse(sent.exists())
        self.assertEqual((self.root / "state" / "scan.json").read_bytes(), before)
        self.world.data[f"login of {PINNED}"] = "me"
        self.assertEqual(self.meute("--notify").returncode, 0)
        self.assertIn("1 new item", sent.read_text())

    def test_settings_changed_while_waiting_for_the_lock_are_read_after_it(self):
        first_to = self.fx.dir / "first-destination"
        later_to = self.fx.dir / "later-destination"
        self.manifest({"notify": "counts"}, alert=f"cat >> {q(first_to)}")
        self.assertEqual(self.meute("--notify").returncode, 0)
        for section, expect in (({"notify": "counts"}, True), ({}, False)):
            self.fx.later()
            self.world.issue("me/app", int(self.fx.now % 1000) + 10, created=self.fx.now - 60)
            later_to.unlink(missing_ok=True)
            with open(self.root / "state" / "scan.lock", "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                waiting = subprocess.Popen(self.command("--notify"), stdout=subprocess.DEVNULL,
                                           stderr=subprocess.PIPE, text=True,
                                           env=self.environ(MEUTE_SCAN_LOCK_WAIT="30"))
                self.assertIn("waiting for another scan", waiting.stderr.readline())
                self.manifest(section, alert=f"cat >> {q(later_to)}")
            _, err = waiting.communicate(timeout=60)
            self.assertEqual(waiting.returncode, 0, err)
            self.assertNotIn("readonly", err)
            self.assertFalse(first_to.exists(), section)
            if expect:
                sent = later_to.read_text()
                self.assertIn("1 new item from other people", sent)
                self.assertNotIn("me/app", sent)
            else:
                # Notifications turned off while it waited: nothing sent, queue dropped.
                self.assertFalse(later_to.exists())
                self.assertEqual(self.fx.state()["queued"], [])

    def edit_during_scan(self, section, alert):
        """A gh in front of the stub that replaces the manifest on its first call."""
        front = self.fx.dir / "front"
        front.mkdir(exist_ok=True)
        data = {"version": 1, "policy": {"alert_cmd": alert}}
        if section is not None:
            data["scan"] = section
        edited = self.fx.dir / "edited.yaml"
        edited.write_text(yaml.safe_dump(data))
        (front / "gh").write_text(
            f"#!/bin/sh\n[ ! -e {q(edited)} ] || mv -f {q(edited)} {q(self.root / 'repos.yaml')}\n"
            f"exec {q(self.fx.bin / 'gh')} \"$@\"\n")
        (front / "gh").chmod(0o755)
        return f"{front}{os.pathsep}{self.fx.env()['PATH']}"

    def test_a_manifest_edited_during_the_scan_is_read_whole_at_delivery(self):
        old_to = self.fx.dir / "old-destination"
        new_to = self.fx.dir / "new-destination"
        self.manifest({"notify": "counts"}, alert=f"cat >> {q(old_to)}")
        self.assertEqual(self.meute("--notify").returncode, 0)
        self.fx.later()
        self.world.issue("me/app", 3, created=self.fx.now - 60)
        self.assertEqual(self.meute("--json").returncode, 0)
        self.assertEqual(len(self.fx.state()["queued"]), 1)
        # Notifications turned off and the destination changed mid-scan: neither
        # manifest asked for counts to go to the new destination.
        path = self.edit_during_scan({}, f"cat >> {q(new_to)}")
        done = self.meute("--notify", PATH=path)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("readonly", done.stderr)
        self.assertFalse(old_to.exists())
        self.assertFalse(new_to.exists())
        self.assertEqual(self.fx.state()["queued"], [], "turned off, the queue goes with it")
        # Still on, with a new destination: it goes there, as the manifest now says.
        self.manifest({"notify": "counts"}, alert=f"cat >> {q(old_to)}")
        path = self.edit_during_scan({"notify": "counts"}, f"cat >> {q(new_to)}")
        self.fx.later()
        self.world.issue("me/app", 4, created=self.fx.now - 60)
        done = self.meute("--notify", PATH=path)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(old_to.exists())
        self.assertIn("1 new item from other people", new_to.read_text())

    def queued_one(self, **section):
        """A ledger holding one queued item, and a manifest that asked for it."""
        self.manifest({"notify": "counts", **section}, alert="cat >> " + q(self.fx.dir / "sent"))
        self.assertEqual(self.meute("--json").returncode, 0)
        self.fx.later()
        self.world.issue("me/app", 3, created=self.fx.now - 60)
        self.assertEqual(self.meute("--json").returncode, 0)
        self.assertEqual(len(self.fx.state()["queued"]), 1)
        self.fx.later()

    def test_notify_turned_off_during_a_scan_drops_the_queue_for_good(self):
        self.queued_one()
        path = self.edit_during_scan({}, "cat >> " + q(self.fx.dir / "sent"))
        self.assertEqual(self.meute("--json", PATH=path).returncode, 0)
        self.assertEqual(self.fx.state()["queued"], [])
        # Turned on again before the next scan: nothing old goes out.
        self.manifest({"notify": "counts"}, alert="cat >> " + q(self.fx.dir / "sent"))
        self.fx.later()
        self.assertEqual(self.meute("--notify").returncode, 0)
        self.assertFalse((self.fx.dir / "sent").exists())

    def test_notify_staying_on_keeps_the_queue(self):
        self.queued_one()
        path = self.edit_during_scan({"notify": "counts", "include": ["*/*"]},
                                     "cat >> " + q(self.fx.dir / "sent"))
        self.assertEqual(self.meute("--json", PATH=path).returncode, 0)
        self.assertEqual(len(self.fx.state()["queued"]), 1)

    def test_a_manifest_that_lost_its_section_is_not_taken_for_notify_off(self):
        # It may be a prefix of one being saved in place.
        self.queued_one()
        path = self.edit_during_scan(None, "cat >> " + q(self.fx.dir / "sent"))
        self.assertEqual(self.meute("--json", PATH=path).returncode, 0)
        self.assertEqual(len(self.fx.state()["queued"]), 1)

    def test_a_manifest_still_being_rewritten_leaves_the_queue(self):
        self.queued_one()
        front = self.fx.dir / "front"
        front.mkdir(exist_ok=True)
        data = {"version": 1, "policy": {"alert_cmd": ""}, "scan": {"include": ["*/*"]}}
        off = self.fx.dir / "off.yaml"
        off.write_text(yaml.safe_dump(data))
        # On the first call, a writer that saves the manifest (notify off) every
        # 0.3 s for a few seconds, past the end of the scan.
        (front / "gh").write_text(
            f"#!/bin/sh\nif [ ! -e {q(front)}/started ]; then touch {q(front)}/started\n"
            f"( for n in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do cp {q(off)} {q(off)}.$n; "
            f"echo \"# $n\" >> {q(off)}.$n; mv -f {q(off)}.$n {q(self.root / 'repos.yaml')}; "
            f"sleep 0.3; done ) > /dev/null 2>&1 &\nfi\n"
            f"exec {q(self.fx.bin / 'gh')} \"$@\"\n")
        (front / "gh").chmod(0o755)
        done = self.meute("--json", PATH=f"{front}{os.pathsep}{self.fx.env()['PATH']}")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("changed while it was read", done.stderr)
        self.assertEqual(len(self.fx.state()["queued"]), 1)

    def test_a_manifest_replaced_by_a_fifo_cannot_hang_a_scan_holding_the_lock(self):
        for flags in (("--json",), ("--notify",)):
            self.queued_one()
            front = self.fx.dir / "front"
            front.mkdir(exist_ok=True)
            fifo = self.fx.dir / "fifo"
            (front / "gh").write_text(
                f"#!/bin/sh\nif [ ! -e {q(fifo)} ]; then mkfifo {q(fifo)}; "
                f"mv -f {q(fifo)} {q(self.root / 'repos.yaml')}; touch {q(fifo)}.done; fi\n"
                f"exec {q(self.fx.bin / 'gh')} \"$@\"\n")
            (front / "gh").chmod(0o755)
            for leftover in self.fx.dir.glob("fifo*"):
                leftover.unlink()
            done = self.meute(*flags, PATH=f"{front}{os.pathsep}{self.fx.env()['PATH']}")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(len(self.fx.state()["queued"]), 1)
            (self.root / "repos.yaml").unlink()
            self.manifest({})
            self.fx.state_dir.joinpath("scan.json").unlink()
            self.world.data["repos"]["101"]["issues"] = [
                i for i in self.world.data["repos"]["101"]["issues"] if i["number"] != 3]

    def test_another_accounts_queue_is_not_dropped_by_a_scan_that_never_verified_its_own(self):
        self.queued_one()
        self.manifest({"account": "second"})
        self.world.rule("user", status=500)
        done = self.meute("--json")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(len(self.fx.state()["queued"]), 1)

    def test_a_pin_the_scan_did_not_start_with_does_not_drop_the_queue(self):
        self.world.data["tokens"]["me"] = PINNED
        self.world.data[f"login of {PINNED}"] = "me"
        self.queued_one(account="me")
        path = self.edit_during_scan({"account": "someone"}, "cat > /dev/null")
        self.assertEqual(self.meute("--json", PATH=path).returncode, 0)
        self.assertEqual(len(self.fx.state()["queued"]), 1)

    def test_nothing_is_left_in_tmpdir(self):
        self.manifest({"notify": "counts"}, alert="cat > /dev/null")
        tmp = self.fx.dir / "tmp"
        tmp.mkdir()
        self.assertEqual(self.meute("--notify", TMPDIR=str(tmp)).returncode, 0)
        self.assertEqual(list(tmp.iterdir()), [])

    def test_core_files_are_off_before_the_first_child(self):
        _, hard = resource.getrlimit(resource.RLIMIT_CORE)
        if hard == 0:
            self.skipTest("core files are off for this whole test run already")
        probe, seen = self.fx.dir / "probe", self.fx.dir / "core-limit"
        probe.mkdir()
        # `date` is the first command bin/meute runs.
        real = subprocess.run(["sh", "-c", "command -v date"], capture_output=True,
                              text=True).stdout.strip()
        (probe / "date").write_text(f"#!/bin/sh\nulimit -S -c >> {q(seen)}\nexec {q(real)} \"$@\"\n")
        (probe / "date").chmod(0o755)

        def soft_unlimited():
            resource.setrlimit(resource.RLIMIT_CORE, (hard, hard))

        env = self.environ()
        env["PATH"] = f"{probe}{os.pathsep}{env['PATH']}"
        for args, off in ((["scan", "--json"], True), (["help"], False)):
            seen.unlink(missing_ok=True)
            subprocess.run([str(self.root / "bin" / "meute"), *args], capture_output=True,
                           env=env, timeout=60, preexec_fn=soft_unlimited)
            # Only the scan turns them off; every other command is left alone.
            self.assertEqual(seen.read_text().split()[0] == "0", off, args)

    def test_the_alert_command_gets_no_github_token(self):
        names = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
        seen = self.fx.dir / "env"
        sent, _ = self.alerting(extra=f"env > {q(seen)}; ")
        done = self.meute("--notify", MEUTE_KEPT="yes",
                          **{name: f"fixture-{name.lower()}" for name in names})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(sent.exists())
        text = seen.read_text()
        for name in names:
            self.assertNotIn(f"{name}=", text)
        self.assertIn("MEUTE_KEPT=yes", text)

    def test_a_refused_state_delivers_nothing(self):
        sent, flag = self.alerting()
        self.assertEqual(self.meute("--json").returncode, 0)
        before = (self.root / "state" / "scan.json").read_bytes()
        self.world.data["login"] = "someone-else"
        done = self.meute("--notify")
        self.assertEqual(done.returncode, 1)
        self.assertFalse(sent.exists())
        self.assertEqual((self.root / "state" / "scan.json").read_bytes(), before)

    def test_the_alert_command_does_not_inherit_the_lock(self):
        fds = self.fx.dir / "fds"
        sent, _ = self.alerting(extra=f"ls -l /proc/self/fd > {q(fds)}; ")
        self.assertEqual(self.meute("--notify").returncode, 0)
        self.assertTrue(sent.exists())
        self.assertNotIn("scan.lock", fds.read_text())

    def test_the_lock_is_held_while_the_alert_runs(self):
        probe = self.fx.dir / "probe"
        lock = self.root / "state" / "scan.lock"
        sent, _ = self.alerting(
            extra=f"flock -n {q(lock)} true && echo free > {q(probe)} || echo held > {q(probe)}; ")
        self.assertEqual(self.meute("--notify").returncode, 0)
        self.assertEqual(probe.read_text().strip(), "held")


if __name__ == "__main__":
    unittest.main()
