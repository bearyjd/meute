"""Shared fixtures for the tui/webserver.py tests (not a test module itself).

The inbox and run modules are faked; real act(), meute plan and run.sh never run.
DecisionWebTestCase instead serves a real inbox reader over a disposable
MEUTE_ROOT (decisions_helpers.Fixture), so resolve/dismiss run the real
decisions.run_decide against real receipt storage.
"""
import http.client
import json
import os
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tui"))
import webserver  # noqa: E402
import inbox  # noqa: E402  (lib/ is on sys.path via webserver)

REASONS = ["false-positive", "wont-fix"]


class FakeInbox:
    DISMISS_REASONS = tuple(REASONS)

    def __init__(self):
        self.calls = []
        self.dump_calls = 0
        self.result = {"ok": True, "message": "done"}

    def dump(self):
        self.dump_calls += 1
        return {"findings": [{"id": "r1"}], "dismiss_reasons": REASONS}

    def finding_body(self, rid, n):
        return f"body of {rid}#{n}"

    def act(self, verb, rid, n, *rest):
        self.calls.append((verb, rid, n, *rest))
        return self.result


class FakeRun:
    def __init__(self):
        self.calls = []
        self.start_error = None

    def plan_start(self):
        self.calls.append(("plan_start",))
        return {"scanning": True, "age": None, "error": None, "plan": None}

    def plan_state(self):
        self.calls.append(("plan",))
        return {"scanning": False, "age": 1, "error": None, "plan": {"scan": "/s", "items": []}}

    def projects(self):
        self.calls.append(("projects",))
        return {"enabled": False, "account": None, "loading": False, "repos": [], "partial": [], "error": None}

    def enqueue(self, paths, github=None):
        self.calls.append(("enqueue", paths) if github is None else ("enqueue", paths, github))
        if not paths:
            raise ValueError("select at least one repository")
        return {"ok": True, "message": "staged", "staged": len(paths)}

    def start(self, source="plan"):
        self.calls.append(("start", source))
        if self.start_error:
            raise self.start_error
        return {"state": "running"}

    def stop(self):
        self.calls.append(("stop",))

    def status(self):
        self.calls.append(("status",))
        return {"state": "idle", "total": 0}


class WebTestCase(unittest.TestCase):
    run_factory = None  # set to FakeRun to serve a fake run module

    def make_inbox(self):
        return FakeInbox()

    def setUp(self):
        self.inbox = self.make_inbox()
        self.run = self.run_factory() if self.run_factory else None
        self.server, self.token = webserver.make_server("127.0.0.1", 0, self.inbox, self.run,
                                                        root=getattr(self, "meute_root", None))
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def request(self, method, path, body=None, headers=None, host="default", token=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        hdrs = dict(headers or {})
        # An authenticated client by default: every route but GET / and
        # /static/ needs the token header; the page sends it on every fetch.
        if token and method in ("GET", "POST"):
            hdrs.setdefault("X-Meute-Token", self.token)
        conn.putrequest(method, path, skip_host=True)
        conn.putheader("Host", f"127.0.0.1:{self.port}" if host == "default" else host)
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
            hdrs["Content-Length"] = str(len(data))
        for k, v in hdrs.items():
            conn.putheader(k, v)
        try:
            conn.endheaders(data)
        except (BrokenPipeError, ConnectionResetError):
            # A server that refuses an over-limit body answers from the headers and closes without
            # reading it; a large send then races that close. The refusal is still waiting to be read.
            pass
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp, raw

    def post_act(self, payload, **kw):
        return self.request("POST", "/api/act", payload, **kw)


class RealInbox:
    """lib/inbox.py's real finding reader over a fixture root, minus the
    bin/meute subprocesses dump() adds (status, branches)."""

    DISMISS_REASONS = inbox.DISMISS_REASONS

    def __init__(self, root):
        self.root = str(root)
        self.dump_calls = 0

    def dump(self):
        self.dump_calls += 1
        reports, findings = inbox.load_reports(self.root)
        return {"unreadable": [], "status": {}, "reports": reports, "findings": findings,
                "branches": [], "dismiss_reasons": list(inbox.DISMISS_REASONS)}

    def finding_body(self, rid, n):
        return f"evidence of {rid}#{n}"

    def act(self, verb, *rest):
        raise AssertionError(f"{verb} must not go through inbox.act here")


class DecisionWebTestCase(WebTestCase):
    """A real web server over a fixture MEUTE_ROOT with real receipt storage.

    Every POST /api/act is recorded: self.posts (parsed bodies) and
    self.replies ((status, body, dropped)). Set self.drop_replies = N to run the
    next N requests fully but send no reply: the client sees the connection
    close, as on a lost reply."""

    def make_inbox(self):
        return RealInbox(self.fx.root)

    def setUp(self):
        from decisions_helpers import Fixture
        self.fx = Fixture(self)
        self.meute_root = str(self.fx.root)
        self.posts, self.replies, self.drop_replies = [], [], 0
        routes = patch.dict(webserver.ROUTES, {("POST", "/api/act"): self._recording_act})
        routes.start()
        self.addCleanup(routes.stop)
        super().setUp()

    def _recording_act(self, h, query):
        read, send = h.read_json, h.send_json
        drop = self.drop_replies > 0
        if drop:
            self.drop_replies -= 1

        def recorded_read():
            body = read()
            self.posts.append(body)
            return body

        def recorded_send(status, obj):
            self.replies.append((status, obj, drop))
            if not drop:
                send(status, obj)
        h.read_json, h.send_json = recorded_read, recorded_send
        webserver.post_act(h, query)

    def finding(self, rid, n):
        resp, raw = self.request("GET", "/api/inbox")
        self.assertEqual(resp.status, 200)
        found = [f for f in json.loads(raw)["findings"] if (f["report"], f["n"]) == (rid, n)]
        self.assertEqual(len(found), 1, (rid, n))
        return found[0]

    def decide(self, verb, rid, n, key, rev, **fields):
        payload = {"verb": verb, "id": rid, "n": n, "request_key": key, "expected_revision": rev,
                   **fields}
        resp, raw = self.post_act(payload)
        return resp.status, json.loads(raw)


def web_file(name):
    with open(os.path.join(ROOT, "tui", "web", name), encoding="utf-8") as f:
        return f.read()


def node_pure(body, name="run.js"):
    """Run a page script's PURE-BEGIN..PURE-END block (run.js unless `name`) plus `body` under node; parse stdout."""
    js = web_file(name)
    script = js[js.index("// PURE-BEGIN"):js.index("// PURE-END")] + body
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
    return json.loads(out)
