"""POST /api/act resolve/dismiss: durable decisions over HTTP (roadmap 3.1b).

Real receipt storage: the server runs the real decisions.run_decide over a
disposable MEUTE_ROOT (decisions_helpers.Fixture); nothing here mocks it.
"""
import fcntl
import http.client
import json
import os
import shutil
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from decisions_helpers import REPORT_A, REPORT_B  # noqa: E402
from webtest_helpers import DecisionWebTestCase, web_file, webserver  # noqa: E402

import receipt_keys as rk  # noqa: E402

ABSENT = "r1:absent"
K1, K2 = "web-key-0001", "web-key-0002"


class DecisionBase(DecisionWebTestCase):
    def state_entries(self):
        return sorted(os.listdir(self.fx.state))

    def receipt_path(self, op, key, operator=webserver.WEB_OPERATOR):
        return self.fx.receipts / (rk.scope_hash(operator, op, key) + ".json")

    def resolve(self, key=K1, rev=ABSENT, rid=REPORT_A, n=1, message="fixed in web", **extra):
        return self.decide("resolve", rid, n, key, rev, message=message, **extra)


class SuccessTests(DecisionBase):
    def test_resolve_returns_a_receipt_and_the_inbox_shows_the_new_revision(self):
        self.assertEqual(self.finding(REPORT_A, 1)["revision"], ABSENT)
        status, body = self.resolve()
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertFalse(body["replayed"])
        rec = body["receipt"]
        self.assertEqual((rec["operation"], rec["operator"], rec["request_key"], rec["phase"]),
                         ("finding.resolve", "web", K1, "complete"))
        self.assertEqual((rec["finding_key"], rec["disposition"]), (f"{REPORT_A}#1", "actioned"))
        self.assertNotIn("row_note", rec)
        self.assertEqual(body["message"], f"resolved finding 1 of {REPORT_A}")
        row, = self.fx.rows_for(f"{REPORT_A}#1")
        self.assertTrue(row.endswith(b"\tresolved: fixed in web"), row)
        self.assertEqual(json.loads(self.fx.receipt_files()[0].read_text())["receipt_id"],
                         rec["receipt_id"])
        after = self.finding(REPORT_A, 1)
        self.assertEqual((after["state"], after["revision"]), ("actioned", rec["after_revision"]))

    def test_dismiss_with_reason_and_note(self):
        status, body = self.decide("dismiss", REPORT_B, 1, K1, ABSENT, reason="wont-fix",
                                   message="later")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["receipt"]["operation"], "finding.dismiss")
        self.assertEqual(body["message"], f"dismissed finding 1 of {REPORT_B}")
        row, = self.fx.rows_for(f"{REPORT_B}#1")
        self.assertTrue(row.endswith(b"\tdismissed\t" + row.split(b"\t")[2] + b"\twont-fix: later"))
        # The only finding of REPORT_B is decided: the report row is derived too.
        self.assertTrue(self.fx.rows_for(REPORT_B)[0].startswith(REPORT_B.encode() + b"\tactioned\t"))

    def test_operator_is_chosen_by_the_server_never_the_body(self):
        status, body = self.resolve(operator="mallory")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["receipt"]["operator"], "web")
        self.assertTrue(self.receipt_path("finding.resolve", K1).exists())

    def test_web_and_cli_keys_are_separate_scopes(self):
        cli = self.fx.resolve(REPORT_A, 1, K1, ABSENT, message="fixed in web")
        self.assertEqual(cli.returncode, 0, cli.stderr)
        status, body = self.resolve(rev=self.fx.revision(REPORT_A, 1))
        self.assertEqual(status, 200, body)
        self.assertFalse(body["replayed"])
        self.assertEqual(len(self.fx.receipt_files()), 2)


class RetryTests(DecisionBase):
    def test_retry_after_a_lost_reply_returns_the_original_receipt_and_applies_once(self):
        self.drop_replies = 1
        with self.assertRaises((http.client.RemoteDisconnected, ConnectionError)):
            self.resolve()
        (status, lost, dropped), = self.replies
        self.assertEqual((status, dropped), (200, True))
        rows = self.fx.rows()
        status, body = self.resolve()
        self.assertEqual(status, 200, body)
        self.assertTrue(body["replayed"])
        self.assertEqual(body["receipt"]["receipt_id"], lost["receipt"]["receipt_id"])
        self.assertEqual(body["message"], f"resolved finding 1 of {REPORT_A} (replayed)")
        self.assertEqual(self.fx.rows(), rows)
        self.assertEqual(len(self.fx.rows_for(f"{REPORT_A}#1")), 1)
        self.assertEqual(len(self.fx.receipt_files()), 1)

    def test_same_key_retry_ignores_the_revision_after_the_finding_moved(self):
        first = self.resolve()[1]
        self.fx.meute("dismiss", REPORT_A, "-f", "1", "-r", "other")
        status, body = self.resolve()
        self.assertEqual(status, 200, body)
        self.assertEqual(body["receipt"]["receipt_id"], first["receipt"]["receipt_id"])

    def test_concurrent_same_key_requests_apply_once(self):
        out = []
        threads = [threading.Thread(target=lambda: out.append(self.resolve())) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual([s for s, _ in out], [200] * 4, out)
        self.assertEqual(len({b["receipt"]["receipt_id"] for _, b in out}), 1)
        self.assertEqual(sorted(b["replayed"] for _, b in out), [False, True, True, True])
        self.assertEqual(len(self.fx.rows_for(f"{REPORT_A}#1")), 1)


class RefusalTests(DecisionBase):
    def test_stale_revision_is_409_with_the_current_revision_and_writes_nothing(self):
        proc = self.fx.meute("dismiss", REPORT_A, "-f", "1", "-r", "other")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = self.fx.rows()
        status, body = self.resolve()
        self.assertEqual(status, 409, body)
        current = self.fx.revision(REPORT_A, 1)
        self.assertEqual((body["error"], body["current_revision"]), ("stale_revision", current))
        self.assertFalse(body["ok"])
        self.assertIn("review", body["message"])
        self.assertEqual(self.fx.rows(), rows)
        self.assertEqual(self.fx.receipt_files(), [])
        self.assertEqual(self.finding(REPORT_A, 1)["revision"], current)
        status, body = self.resolve(key=K2, rev=current)
        self.assertEqual(status, 200, body)

    def test_reused_key_with_a_different_payload_is_409_key_conflict(self):
        self.assertEqual(self.resolve()[0], 200)
        rows, receipt = self.fx.rows(), self.fx.receipt_files()[0].read_bytes()
        status, body = self.resolve(message="something else")
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"], "key_conflict")
        self.assertIn("inspect", body["message"])
        self.assertEqual((self.fx.rows(), self.fx.receipt_files()[0].read_bytes()), (rows, receipt))

    def test_indeterminate_is_409_asking_to_inspect_state(self):
        # A web-scoped receipt left pending by a crash, then the row changed under it.
        crash = self.fx.decisions("decide", "resolve", f"--id={REPORT_A}", "--finding=1",
                                  "--message=fixed in web", f"--request-key={K1}",
                                  f"--expected-revision={ABSENT}", "--operator=web",
                                  MEUTE_TEST="1", MEUTE_DECISIONS_FAIL_AFTER="5")
        self.assertEqual(crash.returncode, 70, crash.stderr)
        path = self.receipt_path("finding.resolve", K1)
        before = path.read_bytes()
        self.assertEqual(self.fx.meute("dismiss", REPORT_A, "-f", "1", "-r", "other").returncode, 0)
        rows = self.fx.rows()
        status, body = self.resolve()
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"], "indeterminate")
        self.assertEqual(body["current_revision"], self.fx.revision(REPORT_A, 1))
        self.assertEqual(body["receipt"]["phase"], "pending")
        self.assertIn("inspect", body["message"])
        self.assertEqual((path.read_bytes(), self.fx.rows()), (before, rows))

    def test_missing_or_malformed_fields_are_400_and_write_no_state(self):
        good = {"verb": "resolve", "id": REPORT_A, "n": 1, "message": "m",
                "request_key": K1, "expected_revision": ABSENT}
        before = self.state_entries()
        for change in ({"request_key": None}, {"expected_revision": None}, {"request_key": "short"},
                       {"request_key": "bad key!"}, {"expected_revision": "r1:nothex"},
                       {"expected_revision": 7}, {"message": ""}, {"n": 0}, {"id": "../x/y"},
                       {"verb": "dismiss", "reason": "nope"}):
            payload = {k: v for k, v in {**good, **change}.items() if v is not None}
            resp, raw = self.post_act(payload)
            self.assertEqual(resp.status, 400, (change, raw))
        # A request run_decide refuses (exit 2) is 400 too, still with nothing written.
        status, body = self.resolve(n=9)
        self.assertEqual((status, body["error"]), (400, "invalid"))
        self.assertEqual(body["message"], f"no finding 9 in {REPORT_A}")
        self.assertEqual(self.state_entries(), before)
        self.assertEqual(self.fx.receipt_files(), [])

    def test_busy_lock_is_503_and_the_same_key_retry_succeeds(self):
        fh = open(self.fx.state / "reports.lock", "ab")
        self.addCleanup(fh.close)
        fcntl.flock(fh, fcntl.LOCK_EX)
        with patch.dict(os.environ, {"MEUTE_TEST": "1", "MEUTE_DECISIONS_LOCK_WAIT": "0.2"}):
            status, body = self.resolve()
        self.assertEqual(status, 503, body)
        self.assertEqual(body["error"], "busy")
        self.assertIn("retry", body["message"])
        self.assertEqual((self.fx.rows(), self.fx.receipt_files()), (b"", []))
        fcntl.flock(fh, fcntl.LOCK_UN)
        status, body = self.resolve()
        self.assertEqual(status, 200, body)
        self.assertFalse(body["replayed"])

    def test_unreadable_receipt_is_a_clear_500_and_is_preserved(self):
        path = self.receipt_path("finding.resolve", K1)
        path.parent.mkdir(parents=True)
        path.write_bytes(b"{not a receipt")
        for _ in range(2):
            status, body = self.resolve()
            self.assertEqual(status, 500, body)
            self.assertEqual(body["error"], "receipt_unreadable")
            self.assertIn("unreadable", body["message"])
            self.assertEqual(path.read_bytes(), b"{not a receipt")
            self.assertEqual(self.fx.rows(), b"")

    def test_promote_still_goes_through_inbox_act(self):
        calls = []
        self.inbox.act = lambda *a: calls.append(a) or {"ok": True, "message": "promoted"}
        resp, raw = self.post_act({"verb": "promote", "id": "r1", "n": 1})
        self.assertEqual((resp.status, json.loads(raw)), (200, {"ok": True, "message": "promoted"}))
        self.assertEqual(calls, [("promote", "r1", 1)])
        self.assertEqual(self.fx.receipt_files(), [])


def node_decision(body):
    """app.js's DECISION-BEGIN..DECISION-END block plus `body` under node."""
    js = web_file("app.js")
    script = js[js.index("// DECISION-BEGIN"):js.index("// DECISION-END")] + body
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


@unittest.skipUnless(shutil.which("node"), "node not installed")
class PageDecisionLogicTests(unittest.TestCase):
    def test_outcome_for_each_reply(self):
        cases = [
            [200, {"ok": True, "receipt": {}}, "done"],
            [200, None, "retry"],  # reply body lost: resend the same request
            [0, None, "retry"],  # no reply at all
            [503, {"error": "busy"}, "retry"],
            [500, {"ok": False, "message": "internal error"}, "retry"],
            [502, None, "retry"],
            [409, {"error": "stale_revision", "current_revision": "r1:absent"}, "stale"],
            [409, {"error": "key_conflict"}, "inspect"],
            [409, {"error": "indeterminate"}, "inspect"],
            [500, {"error": "receipt_unreadable"}, "unreadable"],
            [400, {"error": "invalid"}, "rejected"],
            [400, {"ok": False, "message": "bad id"}, "rejected"],
            [403, {"ok": False, "message": "forbidden"}, "rejected"],
        ]
        got = node_decision("process.stdout.write(JSON.stringify(%s.map((c) => decisionOutcome(c[0], c[1]))));"
                            % json.dumps(cases))
        self.assertEqual(got, [c[2] for c in cases])

    def test_request_keys_match_the_server_grammar(self):
        key = node_decision('process.stdout.write(JSON.stringify(newRequestKey(new Uint8Array(16).fill(171))));')
        self.assertEqual(key, "web-" + "ab" * 16)
        self.assertTrue(rk.KEY_RE.fullmatch(key))

    def test_app_js_never_resubmits_on_load(self):
        # The page's only POSTs come from clicks: refresh() and load only read.
        js = web_file("app.js")
        load = js[js.index("async function refresh()"):js.index("// ---- wiring")]
        self.assertNotIn("submitDecision", load)
        # Nothing about a decision is stored for a reload to resend: the only
        # browser storage is the access token, in sessionStorage (#90 D).
        self.assertNotIn("localStorage", js)
        self.assertEqual(js.count("sessionStorage"), 2)  # a comment and sessionStore()
        self.assertEqual(js.count("setItem("), 1)
        self.assertIn("store.setItem(TOKEN_KEY, meta)", js)


if __name__ == "__main__":
    unittest.main()
