"""Stdlib web server for the triage inbox.

    python3 tui/webserver.py --host 127.0.0.1 --port 8642

Promote goes through inbox.act (-> bin/meute); resolve and dismiss go through
decisions.run_decide, the durable transaction `meute resolve|dismiss
--request-key` runs, under the operator label WEB_OPERATOR. So the page cannot
drift from the CLI. Every request needs an exact Host match and is refused
when the browser marks it cross-site or same-site (Sec-Fetch-Site): another
site's <img> or no-cors fetch sends the right Host, and POST /api/plan/start
runs a full scan. The Host header is client-chosen, so it is not
authentication: every GET except / and /static/ also needs the per-process
token in the X-Meute-Token header, and POSTs need it too plus, when sent, an
exact Origin match. The token is printed as a startup link (/?t=...); only
GET / with that exact token gets the page with the token embedded, and the
page keeps it in sessionStorage so a reload works. No cookie is set or
accepted: cookies are not isolated by port, so every other service on this
hostname would receive one (#90 D). Report text is untrusted: this module
only ever serves it as text/plain or inside JSON.

The separate --fleet-finding mode serves a read-only Fleet page on loopback
for use behind an authenticated gateway. It creates no legacy token.
"""

from __future__ import annotations

import hashlib
import argparse
import errno
import fcntl
import hmac
import json
import os
import re
import secrets
import socket
import socketserver
import stat
import struct
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("MEUTE_ROOT") or os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "lib"))
import decisions  # noqa: E402
import inbox  # noqa: E402
import receipt_keys  # noqa: E402
from report import ReportError  # noqa: E402

sys.path.insert(0, HERE)
import managed_web  # noqa: E402
import repoctl  # noqa: E402
import results  # noqa: E402
import runctl  # noqa: E402

WEB_DIR = os.path.join(HERE, "web")
STATIC_TYPES = {
    "app.js": "text/javascript; charset=utf-8",
    "run.js": "text/javascript; charset=utf-8",
    "projects.js": "text/javascript; charset=utf-8",
    "repos.js": "text/javascript; charset=utf-8",
    "budget.js": "text/javascript; charset=utf-8",
    "managed.js": "text/javascript; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
}
PLACEHOLDER = (
    '<!doctype html><html><head><meta charset="utf-8">'
    '<meta name="meute-token" content="__TOKEN__"><title>meute</title></head>'
    "<body><p>meute web UI is not installed yet.</p></body></html>"
)
ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
VERBS = ("promote", "dismiss", "resolve")
REVISION_RE = re.compile(r"r1:(?:absent|[0-9a-f]{64})")
# The operator label every browser decision is recorded under. The server picks
# it, never the request body: it scopes the receipt (receipt_keys.scope_hash).
WEB_OPERATOR = "web"
MAX_BODY = 64 * 1024
ENQUEUE_BODY = 512 * 1024  # a selection of hundreds of checkouts with long paths
# R22: an idle connection frees its thread after Handler.timeout seconds, and
# connections beyond MAX_THREADS are closed instead of spawning more threads.
MAX_THREADS = 32
# Sec-Fetch-Site values a browser sends for requests another site started.
# same-origin (this page), none (address bar, bookmark) and absent (curl,
# older browsers) pass.
FOREIGN_FETCH_SITES = ("cross-site", "same-site")
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
}
LEGACY_COOKIE = re.compile(r"(?:^|[;,])\s*meute_t_[0-9]+\s*=")


class BadRequest(Exception):
    """Client error: the message is safe to return."""


# ------------------------------------------------------------ validation ---

def valid_id(rid: object) -> bool:
    return isinstance(rid, str) and bool(ID_RE.match(rid)) and ".." not in rid


def valid_n(n: object) -> bool:
    return isinstance(n, int) and not isinstance(n, bool) and n > 0


def _text(payload: dict, key: str) -> str:
    val = payload.get(key, "")
    if not isinstance(val, str):
        raise BadRequest(f"{key} must be a string")
    return val.strip()


def _request_fields(payload: dict) -> tuple[str, str]:
    key, rev = payload.get("request_key"), payload.get("expected_revision")
    if not isinstance(key, str) or not receipt_keys.KEY_RE.fullmatch(key):
        raise BadRequest("request_key must match [A-Za-z0-9._:-]{8,128}")
    if not isinstance(rev, str) or not REVISION_RE.fullmatch(rev):
        raise BadRequest("expected_revision must be a finding revision from /api/inbox")
    return key, rev


def parse_act(payload: object, reasons: list[str]) -> tuple:
    """Validate an /api/act body.

    promote: act() positional args, as before. resolve/dismiss: (verb, rid, n,
    reason, message, request_key, expected_revision) for decisions.run_decide.
    """
    if not isinstance(payload, dict):
        raise BadRequest("body must be a JSON object")
    verb, rid, n = payload.get("verb"), payload.get("id"), payload.get("n")
    if verb not in VERBS:
        raise BadRequest("unknown verb")
    if verb == "promote":
        if not valid_id(rid):
            raise BadRequest("bad id")
        if not valid_n(n):
            raise BadRequest("n must be a positive integer")
        return (verb, rid, n)
    # Decisions name a report as inbox lists it: <repo>/<name>.
    if not isinstance(rid, str) or not receipt_keys.valid_report_id(rid):
        raise BadRequest("bad id")
    if not valid_n(n):
        raise BadRequest("n must be a positive integer")
    key, rev = _request_fields(payload)
    message = _text(payload, "message")
    if verb == "dismiss":
        reason = _text(payload, "reason")
        if reason not in reasons:
            raise BadRequest("reason must be one of the dismiss reasons")
        return (verb, rid, n, reason, message, key, rev)
    if not message:
        raise BadRequest("message is required")
    return (verb, rid, n, "", message, key, rev)


# -------------------------------------------------------------- handlers ---

def token_ok(h: "Handler", value: str) -> bool:
    return hmac.compare_digest(value.encode(), h.server.token.encode())


def get_index(h: "Handler", query: dict) -> None:
    """R17 / #90 D: only the startup link (/?t=<token>) gets the page with the
    token embedded. Any other GET / (a reload, a wrong t) gets the same page
    with an empty token: app.js then uses the copy it kept in sessionStorage,
    which, unlike a cookie, is scoped to this port, or says to open the link.
    No-store and no-referrer: the address holds ?t= until app.js replaces it."""
    t = (query.get("t") or [""])[0]
    token = h.server.token if t and token_ok(h, t) else ""
    path = os.path.join(WEB_DIR, "index.html")
    try:
        with open(path, encoding="utf-8") as f:
            page = f.read()
    except FileNotFoundError:
        page = PLACEHOLDER
    page = page.replace("__TOKEN__", token).replace(
        "__MANAGED_ENABLED__", "yes" if h.server.managed_credentials else "no")
    h.send_bytes(200, page.encode(),
                 "text/html; charset=utf-8", {"Referrer-Policy": "no-referrer"})


def get_inbox(h: "Handler", query: dict) -> None:
    h.send_json(200, h.server.inbox_mod.dump())


def get_finding(h: "Handler", query: dict) -> None:
    rid = (query.get("id") or [""])[0]
    raw_n = (query.get("n") or [""])[0]
    # A finding's report id is <repo>/<name>, as /api/inbox lists it.
    ok_id = valid_id(rid) or receipt_keys.valid_report_id(rid)
    if not ok_id or not raw_n.isdigit() or int(raw_n) < 1:
        raise BadRequest("bad id or n")
    body = h.server.inbox_mod.finding_body(rid, int(raw_n))
    h.send_bytes(200, body.encode(), "text/plain; charset=utf-8")


def post_act(h: "Handler", query: dict) -> None:
    mod = h.server.inbox_mod
    args = parse_act(h.read_json(), list(mod.DISMISS_REASONS))
    if args[0] == "promote":
        return h.send_json(200, mod.act(*args))
    verb, rid, n, reason, message, key, rev = args
    code, body = decisions.run_decide(h.server.meute_root, verb, h.server.operator, key, rid,
                                      str(n), message, "", reason, rev)
    status, extra = decision_status(code, body)
    h.send_json(status, {**body, **extra})


DECISION_MESSAGES = {
    "stale_revision": "the finding changed since you loaded it: review it again and decide anew",
    "key_conflict": "this request key was already used for a different decision: "
                    "inspect the finding's current state",
    "indeterminate": "an earlier attempt with this key may or may not have applied and the "
                     "finding has since changed: inspect its current state before deciding again",
    "busy": "the state lock is busy: retry the same request",
    "receipt_unreadable": "the stored receipt for this request is unreadable; it was left "
                          "untouched for the owner to inspect",
}


def decision_status(code: int, body: dict) -> tuple[int, dict]:
    """decisions.run_decide exit code -> (HTTP status, extra JSON fields)."""
    if code == 0:
        rec = body["receipt"]
        what = "resolved" if rec["operation"] == "finding.resolve" else "dismissed"
        tail = " (replayed)" if body.get("replayed") else ""
        return 200, {"ok": True, "message": f"{what} finding {rec['n']} of {rec['report_id']}{tail}"}
    error = body.get("error", "")
    message = DECISION_MESSAGES.get(error) or body.get("detail") or error or "decision failed"
    status = {2: 400, 3: 409, 4: 409, 5: 409, 75: 503}.get(code, 500)
    return status, {"ok": False, "message": message}


def call_run(h: "Handler", method: str, *args) -> None:
    """Call run_mod.<method>; map its refusals to 409 / 400 / 502."""
    try:
        result = getattr(h.server.run_mod, method)(*args)
    except runctl.RunConflict as e:
        return h.send_error_json(409, str(e))
    except ValueError as e:
        return h.send_error_json(400, str(e))
    except runctl.RunnerFailed as e:
        return h.send_error_json(502, str(e))
    h.send_json(200, result if result is not None else {"ok": True})


def get_plan(h: "Handler", query: dict) -> None:
    call_run(h, "plan_state")


def get_projects(h: "Handler", query: dict) -> None:
    call_run(h, "projects")


def post_plan_start(h: "Handler", query: dict) -> None:
    call_run(h, "plan_start")


def post_enqueue(h: "Handler", query: dict) -> None:
    payload = h.read_json(ENQUEUE_BODY)
    paths = payload.get("paths") if isinstance(payload, dict) else None
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        raise BadRequest("paths must be a list of strings")
    github = payload.get("github")
    if github is not None:
        # One repo name (or null) per path, in order: a path-keyed map would repeat
        # every path and a big selection would not fit the request limit.
        if not (isinstance(github, list) and len(github) == len(paths) and all(
                g is None or (isinstance(g, str) and runctl.REPO_NAME_RE.fullmatch(g)) for g in github)):
            raise BadRequest("github must list an owner/repo name or null for each path")
        github = {p: g for p, g in zip(paths, github) if g}
    call_run(h, "enqueue", paths, *([github] if github else []))


def post_run_start(h: "Handler", query: dict) -> None:
    payload = h.read_json()
    source = payload.get("source", "plan") if isinstance(payload, dict) else "plan"
    if not isinstance(source, str):
        raise BadRequest("source must be a string")
    if source not in runctl.SOURCES:
        raise BadRequest(f"source must be one of: {', '.join(runctl.SOURCES)}")
    try:
        h.server.managed_controller.check_admission()
    except managed_web.CommandError as exc:
        return h.send_json(exc.status, {"ok": False, "error": exc.code, "message": str(exc)})
    call_run(h, "start", source)


def post_run_stop(h: "Handler", query: dict) -> None:
    call_run(h, "stop")


def get_run_status(h: "Handler", query: dict) -> None:
    call_run(h, "status")


# The Run tab's budget line: read-only, behind the same token as every other GET, and
# the figures are only ever sent to the page, never logged. The page polls, the read
# starts a process, so one answer is reused for a few seconds.
BUDGET_CACHE_SECONDS = 10
BUDGET_LINE_FIELDS = ("codex", "effective", "override", "week", "week_reset", "resets_at", "spent", "remaining")


def get_budget(h: "Handler", query: dict) -> None:
    server = h.server
    with server.budget_lock:
        cached_at, line = server.budget_cache
        if line is None or time.monotonic() - cached_at >= BUDGET_CACHE_SECONDS:
            try:
                shown = server.managed_controller.budget("show-budget")
            except managed_web.CommandError as exc:
                return h.send_json(exc.status, {"ok": False, "error": exc.code, "message": str(exc)})
            line = {key: shown[key] for key in BUDGET_LINE_FIELDS if key in shown}
            server.budget_cache = (time.monotonic(), line)
    h.send_json(200, line)


def call_repos(h: "Handler", method: str, *args) -> None:
    try:
        h.send_json(200, getattr(h.server.repos, method)(*args))
    except managed_web.CommandError as exc:
        h.send_json(exc.status, {"ok": False, "error": exc.code, "message": str(exc)})


def get_repos(h: "Handler", query: dict) -> None:
    call_repos(h, "view")


def post_repos(h: "Handler", query: dict) -> None:
    call_repos(h, "apply", h.read_json(ENQUEUE_BODY), WEB_OPERATOR)


def post_review(h: "Handler", query: dict) -> None:
    call_repos(h, "review", h.read_json(), WEB_OPERATOR)


MANAGED_PATH = "/api/v1/managed/"


def list_limit(h: "Handler", default: int = managed_web.LIST_DEFAULT, maximum: int = managed_web.LIST_MAX) -> int:
    # Blank values count: "limit=" is invalid, not the default.
    values = parse_qs(urlsplit(h.path).query, keep_blank_values=True).get("limit")
    if values is None:
        return default
    if (len(values) != 1 or not re.fullmatch(r"[0-9]{1,4}", values[0])
            or not 1 <= int(values[0]) <= maximum):
        raise BadRequest(f"limit must be an integer from 1 to {maximum}")
    return int(values[0])

MANAGED_ROUTES = {
    ("GET", "session"): None,
    ("GET", "runs"): "read",
    ("GET", "run"): "read",
    ("GET", "inbox"): "read",
    ("GET", "finding"): "read",
    ("GET", "results"): "read",
    ("POST", "start"): "start",
    ("POST", "stop"): "stop",
    ("POST", "reconcile"): "reconcile",
    ("GET", "budget"): "read",
    ("POST", "budget"): "budget",
    ("GET", "repos"): "read",
    ("POST", "repos"): "repos",
    ("POST", "review"): "start",
}

BUDGET_FIELDS = {"kind", "amount", "expect", "reason"}
BUDGET_EXPECT = re.compile(r"none|cost:[0-9]+\.[0-9]{2}|runs:[0-9]+")
BUDGET_COST = re.compile(r"[0-9]{1,5}(\.[0-9]{1,2})?")
BUDGET_RUNS = re.compile(r"[0-9]{1,4}")


def budget_actor(operator: str) -> str:
    actor = f"paseo:{operator}"
    if len(actor) <= 64:
        return actor
    return actor[:55] + "~" + hashlib.sha256(operator.encode()).hexdigest()[:8]


def managed_budget(h: "Handler", method: str, operator: str) -> None:
    controller = h.server.managed_controller
    if method == "GET":
        return h.send_json(200, controller.budget("show-budget"))
    payload = h.read_json()
    if (not isinstance(payload, dict) or not {"kind", "amount"} <= set(payload)
            or not set(payload) <= BUDGET_FIELDS):
        raise BadRequest("expected kind, amount and optionally expect, reason")
    kind, amount = payload["kind"], payload["amount"]
    expect, reason = payload.get("expect", ""), payload.get("reason", "")
    if kind not in ("cost", "runs") or isinstance(amount, bool) or not isinstance(amount, (str, int)):
        raise BadRequest("kind is cost or runs; amount is a string or whole number")
    if not (BUDGET_COST if kind == "cost" else BUDGET_RUNS).fullmatch(str(amount)):
        raise BadRequest("amount is not a valid number for this kind")
    if "expect" in payload and (not isinstance(expect, str) or not BUDGET_EXPECT.fullmatch(expect)):
        raise BadRequest("expect is none, cost:N.NN or runs:N")
    if not isinstance(reason, str) or len(reason) > 200:
        raise BadRequest("reason is text of at most 200 characters")
    # Who changed it is the authenticated operator, never a field of the body.
    h.send_json(200, controller.budget("set-budget", kind, str(amount), budget_actor(operator),
                                       reason, expect))


def managed_request(h: "Handler", method: str, name: str, query: dict) -> None:
    if not h.server.managed_credentials or (method, name) not in MANAGED_ROUTES:
        return h.send_error_json(404, "not found")
    identity = managed_web.authenticate(h.server.managed_credentials,
                                        h.headers.get("Authorization", ""))
    if identity is None:
        return h.send_error_json(401, "managed operator credential required", "unauthorized")
    operator, scopes = identity
    scope = MANAGED_ROUTES[method, name]
    if scope and scope not in scopes:
        return h.send_error_json(403, "operator permission required", "permission-denied")
    controller = h.server.managed_controller
    try:
        if name == "session":
            return h.send_json(200, {"operator": operator, "scopes": sorted(scopes),
                                     "api_version": managed_web.API_VERSION,
                                     "capabilities": list(managed_web.CAPABILITIES)})
        if name == "budget":
            return managed_budget(h, method, operator)
        if name == "repos":
            if method == "POST":
                return h.send_json(200, h.server.repos.apply(h.read_json(ENQUEUE_BODY), budget_actor(operator)))
            view = h.server.repos.view()
            # Ids are all a remote client needs: no path of this host leaves it.
            return h.send_json(200, {**view, "repos": [
                {key: value for key, value in row.items() if key != "path"} for row in view["repos"]]})
        if name == "review":
            return h.send_json(202, h.server.repos.review(h.read_json(), operator))
        if name == "inbox":
            return get_inbox(h, query)
        if name == "finding":
            return get_finding(h, query)
        if name == "results":
            return h.send_json(200, results.collect(str(h.server.meute_root), list_limit(h, results.LIMIT_DEFAULT, results.LIMIT_MAX)))
        if name == "runs":
            return h.send_json(200, controller.call("list", "--limit", str(list_limit(h))))
        if name == "run":
            values = query.get("id", [])
            if len(values) != 1 or not managed_web.RUN_ID.fullmatch(values[0]):
                raise BadRequest("a managed run id is required")
            return h.send_json(200, controller.call("status", values[0]))
        payload = h.read_json()
        id_field = "selection_id" if name == "start" else "run_id"
        if not isinstance(payload, dict) or set(payload) != {id_field, "request_key"}:
            raise BadRequest(f"expected {id_field} and request_key")
        target, key = payload[id_field], payload["request_key"]
        if not isinstance(target, str) or not managed_web.RUN_ID.fullmatch(target):
            raise BadRequest(f"invalid {id_field}")
        if not isinstance(key, str) or not receipt_keys.KEY_RE.fullmatch(key):
            raise BadRequest("invalid request key")
        run = controller.call(name, target, "--operator", operator, "--key", key)
        pending = run["phase"] in {"launching", "stopping"}
        h.send_json(202 if pending else 200, run)
    except managed_web.CommandError as exc:
        h.send_json(exc.status, {"ok": False, "error": exc.code, "message": str(exc)})


CLIENT_PAGES = ("inbox", "run")
MAX_CLIENT_MSG = 300
MAX_CLIENT_EVENTS = 1000  # beacons kept in memory; oldest dropped first


def record_client(h: "Handler", kind: str, detail: str) -> None:
    detail = detail[:MAX_CLIENT_MSG]
    events = h.server.client_events
    events.append((kind, detail))
    del events[:-MAX_CLIENT_EVENTS]
    sys.stderr.write(f"webserver: client-{kind}\n")
    h.send_json(200, {"ok": True})


def get_client_ready(h: "Handler", query: dict) -> None:
    page = (query.get("page") or [""])[0]
    if page not in CLIENT_PAGES:
        raise BadRequest("bad page")
    record_client(h, "ready", page)


def get_client_error(h: "Handler", query: dict) -> None:
    record_client(h, "error", (query.get("msg") or [""])[0])


ROUTES = {
    ("GET", "/api/client-ready"): get_client_ready,
    ("GET", "/api/client-error"): get_client_error,
    ("GET", "/"): get_index,
    ("GET", "/api/inbox"): get_inbox,
    ("GET", "/api/finding"): get_finding,
    ("POST", "/api/act"): post_act,
    ("GET", "/api/plan"): get_plan,
    ("GET", "/api/projects"): get_projects,
    ("POST", "/api/plan/start"): post_plan_start,
    ("POST", "/api/enqueue"): post_enqueue,
    ("POST", "/api/run/start"): post_run_start,
    ("POST", "/api/run/stop"): post_run_stop,
    ("GET", "/api/run/status"): get_run_status,
    ("GET", "/api/budget"): get_budget,
    ("GET", "/api/repos"): get_repos,
    ("POST", "/api/repos"): post_repos,
    ("POST", "/api/repos/review"): post_review,
}


def route(method: str, path: str):
    """Dispatch: handler for (method, path), or None."""
    if method == "GET" and path.startswith("/static/"):
        name = path[len("/static/"):]
        return get_static(name) if name in STATIC_TYPES else None
    return ROUTES.get((method, path))


def get_static(name: str):
    return web_file(name, STATIC_TYPES[name])


def web_file(name: str, content_type: str):
    def handler(h: "Handler", query: dict | None = None) -> None:
        try:
            with open(os.path.join(WEB_DIR, name), "rb") as f:
                data = f.read()
        except FileNotFoundError:
            h.send_error_json(404, "not found")
            return
        h.send_bytes(200, data, content_type)
    return handler


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # no keep-alive: rejected POSTs leave bodies unread
    timeout = 30  # R22: socket timeout so an idle client cannot pin a thread
    security_headers = SECURITY_HEADERS

    # -- plumbing --
    def log_message(self, fmt, *args):
        sys.stderr.write("webserver: %s - %s\n" % (self.address_string(), fmt % args))

    def log_request(self, code="-", size="-"):
        # Request lines can carry bootstrap credentials. Only log known routes.
        if isinstance(code, HTTPStatus):
            code = code.value
        method = self.command if self.command in ("GET", "POST") else "-"
        try:
            path = urlsplit(getattr(self, "path", "")).path
        except ValueError:
            path = ""
        self.log_message("%s %s %s", method, path if route(method, path) else "-", code)

    def log_error(self, fmt, *args):
        # The stdlib's parser errors can quote an entire malformed request.
        self.log_message("request protocol or I/O error")

    def send_bytes(self, status: int, data: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in {**self.security_headers, **(extra or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, status: int, obj: object) -> None:
        self.send_bytes(status, json.dumps(obj).encode(), "application/json")

    managed_context = False  # managed API replies always carry a stable "error" code

    def send_error_json(self, status: int, message: str, code: str | None = None) -> None:
        if self.managed_context:
            code = code or managed_web.STATUS_CODES.get(status, "unavailable")
            return self.send_json(status, {"ok": False, "error": code, "message": message})
        self.send_json(status, {"ok": False, "message": message})

    def read_json(self, limit: int = MAX_BODY) -> object:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise BadRequest("Content-Length required") from None
        if length < 0 or length > limit:
            raise BadRequest("body too large")
        try:
            return json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError):
            raise BadRequest("body is not valid JSON") from None

    # -- guard --
    def _guard(self, method: str, *, managed: bool = False) -> bool:
        expect = f"{self.server.bound_host}:{self.server.server_port}"
        if self.headers.get("Host") != expect:
            return False
        if (self.headers.get("Sec-Fetch-Site") or "").strip().lower() in FOREIGN_FETCH_SITES:
            return False
        if method != "POST":
            return True
        origin = self.headers.get("Origin")
        if origin is not None and origin != f"http://{expect}":
            return False
        if managed:
            return True  # Managed requests use their own Authorization header.
        token = self.headers.get("X-Meute-Token", "")
        return hmac.compare_digest(token.encode(), self.server.token.encode())

    def _read_ok(self, path: str) -> bool:
        """GET / (it embeds the token only for the startup link) and /static/
        (no data) are open; every other GET, known route or not, needs the
        token header, so a forged Host alone reads nothing. A cookie is never
        a credential: other services on this hostname receive cookies too."""
        if path == "/" or path.startswith("/static/"):
            return True
        return token_ok(self, self.headers.get("X-Meute-Token", ""))

    def _dispatch(self, method: str) -> None:
        try:
            url = urlsplit(self.path)
            managed = self.managed_context = url.path.startswith(MANAGED_PATH)
            if not self._guard(method, managed=managed):
                return self.send_error_json(403, "forbidden")
            if managed:
                return managed_request(self, method, url.path[len(MANAGED_PATH):], parse_qs(url.query))
            if method == "GET" and not self._read_ok(url.path):
                return self.send_error_json(403, "forbidden")
            fn = route(method, url.path)
            if fn is None:
                return self.send_error_json(404, "not found")
            fn(self, parse_qs(url.query))
        except BadRequest as e:
            self.send_error_json(400, str(e))
        except Exception as e:  # never leak internals to the client
            self.log_message("request failed (%s)", type(e).__name__)
            self.send_error_json(500, "internal error")

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")


def get_fleet_status(h: "FleetHandler") -> None:
    status = h.server.run_mod.status()
    h.send_json(200, {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "controller": {key: status[key] for key in ("state", "total", "done", "remaining")},
        "finding": {"id": h.server.fleet_finding, "url": h.server.fleet_finding_path},
    })


def get_fleet_finding(h: "FleetHandler") -> None:
    rid, _, n = h.server.fleet_finding.partition("#")
    try:
        body = h.server.inbox_mod.finding_body(rid, int(n), bounded=True)
    except ReportError:
        body = ""
    if not body:
        return h.send_error_json(404, "finding unavailable")
    h.send_bytes(200, body.encode(), "text/plain; charset=utf-8")


FLEET_ROUTES = {
    "/": web_file("fleet.html", "text/html; charset=utf-8"),
    "/static/fleet.js": web_file("fleet.js", "text/javascript; charset=utf-8"),
    "/api/fleet/status": get_fleet_status,
}


class FleetHandler(Handler):
    security_headers = {**SECURITY_HEADERS, "Referrer-Policy": "no-referrer"}

    def log_request(self, code="-", size="-"):
        path = getattr(self, "path", "").partition("?")[0]
        if path == self.server.fleet_finding_path:
            path = "/fleet/finding"
        elif path not in FLEET_ROUTES:
            path = "-"
        self.log_message("fleet %s %s", path, code)

    def send_error(self, code, message=None, explain=None):
        # Parser and unsupported-method errors can contain raw request text.
        self.close_connection = True
        if self.command == "HEAD":
            self.send_bytes(code, b"", "application/json")
        else:
            self.send_error_json(code, "request refused")

    def _dispatch(self, method: str) -> None:
        if (method != "GET" or not self._guard("GET")
                or len(self.headers.get_all("Host", [])) != 1
                or len(self.headers.get_all("Sec-Fetch-Site", [])) > 1
                or "?" in self.path
                or "X-Meute-Token" in self.headers
                or any(LEGACY_COOKIE.search(value)
                       for value in self.headers.get_all("Cookie", []))):
            return self.send_error_json(403, "forbidden")
        fn = (get_fleet_finding if self.path == self.server.fleet_finding_path
              else FLEET_ROUTES.get(self.path))
        if fn is None:
            return self.send_error_json(404, "not found")
        try:
            fn(self)
        except Exception as e:  # No report data or request content in logs.
            self.log_message("request failed (%s)", type(e).__name__)
            self.send_error_json(500, "internal error")


class Server(ThreadingHTTPServer):
    """ThreadingHTTPServer with at most MAX_THREADS handler threads (R22)."""

    def handle_error(self, request, client_address):
        # The default traceback can print request-derived exception messages.
        address = client_address[0] if isinstance(client_address, tuple) else "local socket"
        sys.stderr.write(f"webserver: {address} - request handler failed\n")

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            address = client_address[0] if isinstance(client_address, tuple) else "local socket"
            sys.stderr.write(f"webserver: {MAX_THREADS} connections busy, dropped {address}\n")
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class PaseoHandler(Handler):
    managed_context = True

    def address_string(self):
        return "local socket"

    def _dispatch(self, method: str) -> None:
        try:
            if (self.headers.get("Host") != "localhost" or self.headers.get("Origin") is not None
                    or self.headers.get("Sec-Fetch-Site") is not None):
                return self.send_error_json(403, "forbidden")
            url = urlsplit(self.path)
            if not url.path.startswith(MANAGED_PATH):
                return self.send_error_json(404, "not found")
            managed_request(self, method, url.path[len(MANAGED_PATH):], parse_qs(url.query))
        except BadRequest as exc:
            self.send_error_json(400, str(exc))
        except Exception as exc:
            self.log_message("request failed (%s)", type(exc).__name__)
            self.send_error_json(500, "internal error")


class PaseoServer(Server):
    address_family = socket.AF_UNIX

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", 0

    def verify_request(self, request, client_address):
        try:
            peer = request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            _, uid, _ = struct.unpack("3i", peer)
            return uid == os.geteuid()
        except OSError:
            return False


def owned_directory(path: Path, forbidden_bits: int) -> None:
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & forbidden_bits:
        raise ValueError("Paseo socket directories must be real, owner-owned and protected")


@contextmanager
def make_paseo_server(root, credentials, *, inbox_mod=inbox, managed_controller=None, gh_account=None):
    if not hasattr(socket, "SO_PEERCRED"):
        raise ValueError("Paseo's private socket requires Linux peer credentials")
    state = Path(root).resolve() / "state"
    directory = state / "managed-api"
    owned_directory(state, 0o022)
    owned_directory(directory, 0o077)
    address = directory / "meute.sock"
    fd = os.open(directory / "listener.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+b") as lock:
        info = os.fstat(lock.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise ValueError("Paseo socket lock must be a private, owner-owned file")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Paseo managed socket is already running") from None
        try:
            existing = address.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.geteuid():
                raise ValueError("refusing to replace a non-owned socket path")
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(str(address))
                except ConnectionRefusedError:
                    address.unlink()
                else:
                    raise ValueError("Paseo managed socket is already accepting connections")
        with PaseoServer(str(address), PaseoHandler) as server:
            created = address.lstat()
            try:
                address.chmod(0o600)
                server.slots = threading.BoundedSemaphore(MAX_THREADS)
                server.inbox_mod = inbox_mod
                server.meute_root = str(Path(root).resolve())
                server.managed_credentials = credentials
                server.managed_controller = managed_controller or managed_web.Controller(root)
                server.repos = repoctl.RepoController(server.meute_root, server.managed_controller, gh_account)
                yield server
            finally:
                try:
                    current = address.lstat()
                    if (current.st_dev, current.st_ino) == (created.st_dev, created.st_ino):
                        address.unlink()
                except FileNotFoundError:
                    pass


def validate_fleet_finding(value: str) -> None:
    rid, _, n = value.partition("#")
    parts = rid.split("/")
    if (len(parts) != 2
            or any(not ID_RE.fullmatch(part) or part == "." or ".." in part for part in parts)
            or not re.fullmatch(r"[1-9][0-9]{0,9}", n)):
        raise ValueError("expected a finding identity of the form repo/report#number")


def make_server(host: str, port: int, inbox_mod=inbox, run_mod=None, *, finding=None, root=None,
                managed_credentials=None, managed_controller=None, gh_account=None):
    """Build (server, token). port=0 picks a free port: read server.server_port.

    run_mod defaults to a RunController for ROOT; constructing one runs nothing.
    root is the MEUTE_ROOT resolve/dismiss decisions write under (default ROOT).
    """
    if finding is not None:
        validate_fleet_finding(finding)
        if host != "127.0.0.1":
            raise ValueError("managed Fleet requires the 127.0.0.1 loopback bind")
    if managed_credentials and (host != "127.0.0.1" or finding is not None):
        raise ValueError("managed operator controls require their own 127.0.0.1 web server")
    server = Server((host, port), FleetHandler if finding is not None else Handler)
    server.daemon_threads = True
    server.slots = threading.BoundedSemaphore(MAX_THREADS)
    server.token = secrets.token_urlsafe(32) if finding is None else None
    server.fleet_finding = finding
    server.fleet_finding_path = "/fleet/finding/" + finding.replace("#", "/") if finding else None
    server.bound_host = host
    server.client_events = []  # (kind, detail) beacons from the page; see record_client
    server.inbox_mod = inbox_mod
    server.meute_root = root if root is not None else ROOT
    server.operator = WEB_OPERATOR
    server.managed_credentials = managed_credentials
    server.managed_controller = managed_controller or managed_web.Controller(server.meute_root)
    server.run_mod = run_mod if run_mod is not None else runctl.RunController(server.meute_root, gh_account=gh_account)
    server.repos = repoctl.RepoController(server.meute_root, server.managed_controller, gh_account)
    server.budget_lock = threading.Lock()
    server.budget_cache = (0.0, None)  # (monotonic time, the line the page shows)
    return server, server.token


def main() -> None:
    ap = argparse.ArgumentParser(description="meute web inbox")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--fleet-finding", metavar="REPO/REPORT#N",
                    help="serve the managed read-only Fleet page for this finding")
    ap.add_argument("--gh-account", metavar="LOGIN",
                    help="list this GitHub login's repositories in the Repos tab and the Run "
                         "tab's project selector (never the active gh login); without it the "
                         "Repos tab uses the account the manifest names")
    ap.add_argument("--managed-credentials", metavar="FILE",
                    help="enable managed-run operator controls on 127.0.0.1")
    ap.add_argument("--paseo-managed-credentials", metavar="FILE",
                    help="serve only the managed API on the private Paseo Unix socket")
    ap.add_argument("--distinct-from", metavar="FILE",
                    help="refuse to start if this credentials file shares a token digest "
                         "with the other listener's credentials file")
    args = ap.parse_args()
    # Owner-only files on a shared host (P2.4): the run log and every run the
    # server starts inherit this, also when it is launched without bin/meute.
    os.umask(0o077)
    # No git run from this server (the scans, the staging CLI) may write Trace2
    # events: with trace2.configParams they carry remote URLs, credentials included.
    os.environ.update(GIT_TRACE2="0", GIT_TRACE2_EVENT="0", GIT_TRACE2_PERF="0")
    if args.paseo_managed_credentials:
        if (args.managed_credentials or args.fleet_finding or args.port is not None
                or args.host != "127.0.0.1"):
            ap.error("the private Paseo listener runs separately from the browser")
        try:
            credentials = managed_web.load_credentials(args.paseo_managed_credentials)
            if args.distinct_from:
                managed_web.require_distinct(credentials, args.distinct_from)
            with make_paseo_server(ROOT, credentials, gh_account=args.gh_account) as server:
                print(f"meute Paseo managed API on {server.server_address}", flush=True)
                recovery = managed_web.RecoveryLoop(server.managed_controller).start()
                try:
                    server.serve_forever()
                finally:
                    recovery.stop()
        except (OSError, ValueError) as exc:
            ap.error(str(exc))
        except KeyboardInterrupt:
            pass
        return
    port = 8642 if args.port is None else args.port
    try:
        credentials = (managed_web.load_credentials(args.managed_credentials)
                       if args.managed_credentials else None)
        if credentials and args.distinct_from:
            managed_web.require_distinct(credentials, args.distinct_from)
        server, token = make_server(args.host, port, finding=args.fleet_finding,
                                    managed_credentials=credentials, gh_account=args.gh_account)
    except ValueError as e:
        ap.error(str(e))
    except OSError as e:
        if e.errno != errno.EADDRINUSE:
            raise
        sys.stderr.write(f"meute web: port {port} is already in use\n")
        sys.exit(1)
    url = f"http://{server.bound_host}:{server.server_port}/"
    if token is None:
        print(f"meute managed Fleet on {url}", flush=True)
    else:
        print(f"meute web inbox on {url}?t={token}", flush=True)
    recovery = managed_web.RecoveryLoop(server.managed_controller).start() if credentials else None
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if recovery:
            recovery.stop()
        server.server_close()


if __name__ == "__main__":
    main()
