"""Tests for tui/webserver.py: inbox endpoints, guards and the inbox page.

Run-endpoint and Run-tab tests live in test_webserver_run.py.
"""
import http.client
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from webtest_helpers import ROOT, WebTestCase, web_file, webserver  # noqa: E402

class ReadTests(WebTestCase):
    def test_get_inbox_returns_dump(self):
        resp, raw = self.request("GET", "/api/inbox")
        self.assertEqual(resp.status, 200)
        self.assertEqual(json.loads(raw), self.inbox.dump())
        self.assertEqual(resp.getheader("Cache-Control"), "no-store")
        self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")
        self.assertIn("default-src 'self'", resp.getheader("Content-Security-Policy"))

    def test_clickjacking_headers_on_every_response(self):
        for path in ("/", "/api/inbox", "/nope", "/static/app.js"):
            resp, _ = self.request("GET", path)
            self.assertIn("frame-ancestors 'none'",
                          resp.getheader("Content-Security-Policy"), path)
            self.assertEqual(resp.getheader("X-Frame-Options"), "DENY", path)

    def test_finding_returns_body_text(self):
        resp, raw = self.request("GET", "/api/finding?id=r1&n=2")
        self.assertEqual(resp.status, 200)
        self.assertEqual(raw.decode(), "body of r1#2")
        self.assertTrue(resp.getheader("Content-Type").startswith("text/plain"))
        resp, raw = self.request("GET", "/api/finding?id=alpha%2Faudit-a&n=1")
        self.assertEqual((resp.status, raw.decode()), (200, "body of alpha/audit-a#1"))

    def test_finding_bad_args_is_400(self):
        for q in ("id=../x&n=1", "id=r1&n=0", "id=r1&n=x", "n=1", "id=a/../b&n=1",
                  "id=a/b/c&n=1", "id=/b&n=1", "id=./b&n=1"):
            resp, _ = self.request("GET", "/api/finding?" + q)
            self.assertEqual(resp.status, 400, q)

    def test_index_embeds_token(self):
        resp, raw = self.request("GET", f"/?t={self.token}")
        self.assertEqual(resp.status, 200)
        text = raw.decode()
        self.assertIn(f'<meta name="meute-token" content="{self.token}">', text)
        self.assertNotIn("__TOKEN__", text)

    def test_static_rejects_other_paths(self):
        for p in ("/static/../x", "/static/secret.txt", "/static/%2e%2e/x"):
            resp, _ = self.request("GET", p)
            self.assertEqual(resp.status, 404, p)

    def test_static_allowed_missing_is_404(self):
        resp, _ = self.request("GET", "/static/run.js")
        self.assertIn(resp.status, (200, 404))

    def test_unknown_route_is_404(self):
        resp, _ = self.request("GET", "/nope")
        self.assertEqual(resp.status, 404)

    def test_foreign_host_get_is_403(self):
        resp, _ = self.request("GET", "/", host="evil.example:80")
        self.assertEqual(resp.status, 403)


class GuardTests(WebTestCase):
    GOOD = {"verb": "promote", "id": "r1", "n": 1}

    def test_post_without_token_is_403(self):
        resp, _ = self.post_act(self.GOOD, token=False)
        self.assertEqual(resp.status, 403)
        self.assertEqual(self.inbox.calls, [])

    def test_post_wrong_token_is_403(self):
        resp, _ = self.post_act(self.GOOD, headers={"X-Meute-Token": "nope"})
        self.assertEqual(resp.status, 403)

    def test_post_foreign_host_is_403_and_act_not_called(self):
        resp, _ = self.post_act(self.GOOD, host="evil.example:80")
        self.assertEqual(resp.status, 403)
        self.assertEqual(self.inbox.calls, [])

    def test_post_foreign_origin_is_403(self):
        resp, _ = self.post_act(self.GOOD, headers={"Origin": "http://evil.example"})
        self.assertEqual(resp.status, 403)
        self.assertEqual(self.inbox.calls, [])

    def test_post_matching_origin_ok(self):
        resp, _ = self.post_act(self.GOOD, headers={"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(resp.status, 200)


RX = {"request_key": "key-00001", "expected_revision": "r1:absent"}


class ActTests(WebTestCase):
    """parse_act and the promote path. Resolve/dismiss against real receipt
    storage: test_webserver_decisions.py."""

    def assert400(self, payload):
        resp, _ = self.post_act(payload)
        self.assertEqual(resp.status, 400, payload)
        self.assertEqual(self.inbox.calls, [])

    def test_dismiss_empty_reason_is_400(self):
        self.assert400({"verb": "dismiss", "id": "a/r1", "n": 1, "reason": "", **RX})
        self.assert400({"verb": "dismiss", "id": "a/r1", "n": 1, **RX})

    def test_dismiss_reason_not_in_dismiss_reasons_is_400(self):
        self.assert400({"verb": "dismiss", "id": "a/r1", "n": 1, "reason": "because", **RX})

    def test_resolve_empty_message_is_400(self):
        self.assert400({"verb": "resolve", "id": "a/r1", "n": 1, "message": "  ", **RX})
        self.assert400({"verb": "resolve", "id": "a/r1", "n": 1, **RX})

    def test_parse_act_decision_tuple(self):
        reasons = ["wont-fix"]
        self.assertEqual(
            webserver.parse_act({"verb": "resolve", "id": "a/r1", "n": 2, "message": " fixed ", **RX}, reasons),
            ("resolve", "a/r1", 2, "", "fixed", "key-00001", "r1:absent"))
        self.assertEqual(
            webserver.parse_act({"verb": "dismiss", "id": "a/r1", "n": 2, "reason": "wont-fix", **RX}, reasons),
            ("dismiss", "a/r1", 2, "wont-fix", "", "key-00001", "r1:absent"))

    def test_decisions_require_request_key_and_expected_revision(self):
        base = {"verb": "resolve", "id": "a/r1", "n": 1, "message": "fixed"}
        rev = "r1:" + "a" * 64
        for extra in ({}, {"request_key": "key-00001"}, {"expected_revision": rev},
                      {"request_key": "short", "expected_revision": rev},
                      {"request_key": "key 00001", "expected_revision": rev},
                      {"request_key": "key-00001\n", "expected_revision": rev},
                      {"request_key": 12345678, "expected_revision": rev},
                      {"request_key": "k" * 129, "expected_revision": rev},
                      {"request_key": "key-00001", "expected_revision": "r1:" + "A" * 64},
                      {"request_key": "key-00001", "expected_revision": "r1:abc"},
                      {"request_key": "key-00001", "expected_revision": "absent"},
                      {"request_key": "key-00001", "expected_revision": None},
                      {"request_key": "key-00001", "expected_revision": rev + "\n"}):
            self.assert400({**base, **extra})
            self.assert400({**base, "verb": "dismiss", "reason": "wont-fix", **extra})

    def test_decision_ids_are_report_ids(self):
        for rid in ("r1", "../etc", "a/../b", "a/b/c", "./b", "a b/c", "", 5, None):
            self.assert400({"verb": "resolve", "id": rid, "n": 1, "message": "m", **RX})

    def test_bad_n_is_400(self):
        for n in (0, -1, "x", True, 1.5, None):
            self.assert400({"verb": "promote", "id": "r1", "n": n})

    def test_id_with_path_chars_is_400(self):
        for rid in ("../etc", "a/b", "a b", "", "..", "a..b", 5, None):
            self.assert400({"verb": "promote", "id": rid, "n": 1})

    def test_unknown_verb_is_400(self):
        self.assert400({"verb": "delete", "id": "r1", "n": 1})

    def test_malformed_body_is_400(self):
        resp, _ = self.post_act(b"{not json")
        self.assertEqual(resp.status, 400)
        resp, _ = self.post_act([1, 2])
        self.assertEqual(resp.status, 400)

    def test_unknown_post_route_is_404(self):
        resp, _ = self.request("POST", "/api/nope", {})
        self.assertEqual(resp.status, 404)

    def test_valid_promote_calls_act_with_cli_args(self):
        resp, raw = self.post_act({"verb": "promote", "id": "r1", "n": 3})
        self.assertEqual(resp.status, 200)
        self.assertEqual(json.loads(raw), {"ok": True, "message": "done"})
        self.assertEqual(self.inbox.calls, [("promote", "r1", 3)])

    def test_resolve_and_dismiss_never_call_inbox_act(self):
        # They go through decisions.run_decide; an unknown report is exit 2 -> 400.
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        self.server.meute_root = empty.name
        for payload in ({"verb": "resolve", "id": "a/r1", "n": 2, "message": "fixed", **RX},
                        {"verb": "dismiss", "id": "a/r1", "n": 2, "reason": "wont-fix", **RX}):
            resp, raw = self.post_act(payload)
            self.assertEqual(resp.status, 400)
            self.assertEqual(json.loads(raw)["message"], "no such report: a/r1")
        self.assertEqual(self.inbox.calls, [])
        self.assertEqual(self.inbox.dump_calls, 0)
        self.assertEqual(os.listdir(empty.name), [])

    def test_act_failure_passes_through_200(self):
        self.inbox.result = {"ok": False, "message": "nope"}
        resp, raw = self.post_act({"verb": "promote", "id": "r1", "n": 1})
        self.assertEqual(resp.status, 200)
        self.assertEqual(json.loads(raw), {"ok": False, "message": "nope"})


class PageTests(WebTestCase):
    def web(self, name):
        return web_file(name)

    def test_index_has_token_meta_and_no_inline_script(self):
        resp, raw = self.request("GET", f"/?t={self.token}")
        page = raw.decode()
        self.assertIn(f'<meta name="meute-token" content="{self.token}">', page)
        self.assertIn('<section id="run"', page)
        self.assertIn('<script src="/static/run.js" defer>', page)
        import re
        for m in re.finditer(r"<script\b([^>]*)>", page):
            self.assertIn("src=", m.group(1))
        self.assertNotRegex(page, r"\son[a-z]+\s*=")
        self.assertNotIn("style=", page)

    def test_page_fetches_all_go_through_one_token_sending_helper(self):
        # #90 D: no cookie, so every request the page makes (reads, beacons,
        # POSTs) must carry X-Meute-Token. app.js has the one fetch() call.
        app, run = self.web("app.js"), self.web("run.js")
        self.assertEqual(app.count("fetch("), 1, "app.js: only api() may call fetch")
        self.assertEqual(run.count("fetch("), 0, "run.js: use api() from app.js")
        self.assertIn('"X-Meute-Token"', app[app.index("function withToken"):])
        for js in (app, run, self.web("fleet.js")):
            self.assertNotIn("document.cookie", js)
            self.assertNotIn("localStorage", js)

    def test_page_says_what_to_do_when_app_js_does_not_run(self):
        # Without app.js, ?t= stays in the address bar: the static page says so
        # (no inline script or style, so the CSP still applies), and app.js
        # replaces that text as soon as it runs.
        resp, raw = self.request("GET", f"/?t={self.token}")
        page = raw.decode()
        boot = page[page.index('<div id="notice"'):page.index("</div>", page.index('<div id="notice"'))]
        self.assertIn("did not run", boot)
        self.assertIn("access token", boot)
        self.assertIn("<noscript>", page)
        js = self.web("app.js")
        replace = js.index('history.replaceState(null, "", "/")')
        self.assertIn('$("notice").textContent = "";', js[replace:js.index("window.onerror")])

    def test_page_drops_the_startup_link_from_the_address(self):
        self.assertIn('history.replaceState(null, "", "/")', self.web("app.js"))

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_token_bootstrap_under_node(self):
        js = self.web("app.js")
        block = js[js.index("// TOKEN-BEGIN"):js.index("// TOKEN-END")]
        script = block + """
const mem = () => { const m = {}; return { m,
  getItem: (k) => (k in m ? m[k] : null), setItem: (k, v) => { m[k] = String(v); } }; };
const broken = { getItem() { throw new Error("denied"); }, setItem() { throw new Error("denied"); } };
const out = [];
let s = mem(); out.push(pageToken("abc", s), s.m[TOKEN_KEY]);   // startup link: stored
out.push(pageToken("", s));                                       // reload: from storage
out.push(pageToken("new", s), s.m[TOKEN_KEY]);                    // a new link wins
out.push(pageToken("", mem()));                                   // never opened: none
out.push(pageToken("abc", broken), pageToken("", broken));        // storage refused
out.push(pageToken("abc", null), pageToken("", null));            // no storage at all
const o = withToken({ method: "POST", headers: { "Content-Type": "x" } }, "abc");
out.push(o.headers["X-Meute-Token"], o.headers["Content-Type"], o.method);
out.push(withToken(undefined, "t").headers["X-Meute-Token"]);
out.push(withToken({ keepalive: true }, "t").keepalive);
process.stdout.write(JSON.stringify(out));
"""
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True,
                             check=True).stdout
        self.assertEqual(json.loads(out), [
            "abc", "abc", "abc", "new", "new", "", "abc", "", "abc", "", "abc", "x", "POST",
            "t", True])

    def test_app_js_never_uses_innerhtml(self):
        js = self.web("app.js")
        for banned in ("innerHTML", "insertAdjacentHTML", "outerHTML", "document.write"):
            self.assertNotIn(banned, js)

    def test_app_js_sends_token_header(self):
        self.assertIn("X-Meute-Token", self.web("app.js"))

    def test_key_handler_ignores_buttons(self):
        # A focused button must keep Enter for itself: the global handler
        # re-selecting the row would wipe the dismiss/resolve fields.
        js = self.web("app.js")
        self.assertIn('closest("button")', js)
        self.assertIn('t.tagName === "TEXTAREA"', js)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_key_handler_behaviour_under_node(self):
        js = self.web("app.js")
        start = js.index("function typing(")
        end = js.index("}\n", js.index("closest", start)) + 2
        script = js[start:end] + """
const mk = (tag, inBtn) => ({tagName: tag, closest: (s) => (s === "button" && inBtn ? {} : null)});
const r = [typing({target: mk("BUTTON", true)}), typing({target: mk("SPAN", true)}),
  typing({target: mk("INPUT", false)}), typing({target: mk("BODY", false)}),
  typing({target: mk("TR", false)})];
process.stdout.write(JSON.stringify(r));"""
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out), [True, True, True, False, False])


class FetchSiteTests(WebTestCase):
    """Sec-Fetch-Site: a page on another site can send the exact bound Host
    (an <img> or no-cors fetch), so cross-site and same-site requests are
    refused before any handler runs; curl and the address bar send none/absent."""

    GOOD = {"verb": "promote", "id": "r1", "n": 1}

    def test_cross_and_same_site_get_is_403_and_handler_not_called(self):
        for site in ("cross-site", "same-site"):
            for path in ("/api/inbox", "/api/finding?id=r1&n=1", "/"):
                resp, _ = self.request("GET", path, headers={"Sec-Fetch-Site": site})
                self.assertEqual(resp.status, 403, (site, path))
        self.assertEqual(self.inbox.dump_calls, 0)

    def test_cross_and_same_site_post_is_403_and_act_not_called(self):
        for site in ("cross-site", "same-site"):
            resp, _ = self.post_act(self.GOOD, headers={"Sec-Fetch-Site": site})
            self.assertEqual(resp.status, 403, site)
        self.assertEqual(self.inbox.calls, [])

    def test_same_origin_none_and_absent_are_allowed(self):
        for hdrs in ({"Sec-Fetch-Site": "same-origin"}, {"Sec-Fetch-Site": "none"}, {}):
            resp, _ = self.request("GET", "/api/inbox", headers=hdrs)
            self.assertEqual(resp.status, 200, hdrs)
        resp, _ = self.post_act(self.GOOD, headers={"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(self.inbox.calls), 1)


class TokenTests(WebTestCase):
    """R17 / #90 D: the token reaches only a browser that opened the startup
    link, and never in a cookie. Cookies are not isolated by port, so any other
    service on this hostname would receive one; the page keeps the token in
    sessionStorage, which is scoped to scheme, host AND port."""

    def legacy_cookie(self, value=None):
        return {"Cookie": f"meute_t_{self.port}={value or self.token}"}

    def assert_no_token(self, raw, label=None):
        text = raw.decode(errors="replace")
        self.assertNotIn(self.token, text, label)
        self.assertIn('<meta name="meute-token" content="">', text, label)

    def test_startup_link_serves_the_page_with_the_token_and_no_cookie(self):
        resp, raw = self.request("GET", f"/?t={self.token}", token=False)
        self.assertEqual(resp.status, 200)
        self.assertIn(f'<meta name="meute-token" content="{self.token}">', raw.decode())
        self.assertIsNone(resp.getheader("Set-Cookie"))
        # The address still holds ?t= until app.js replaces it: no Referer.
        self.assertEqual(resp.getheader("Referrer-Policy"), "no-referrer")
        self.assertEqual(resp.getheader("Cache-Control"), "no-store")
        self.assertEqual(resp.getheader("X-Frame-Options"), "DENY")

    def test_index_without_the_link_is_the_page_without_the_token(self):
        # A reload: the page loads and app.js takes the token from sessionStorage.
        resp, raw = self.request("GET", "/", token=False)
        self.assertEqual(resp.status, 200)
        self.assert_no_token(raw)
        self.assertIn('<script src="/static/app.js" defer>', raw.decode())
        self.assertIsNone(resp.getheader("Set-Cookie"))

    def test_wrong_t_gets_the_page_without_the_token(self):
        for q in ("t=nope", "t=%C3%A9", "t=", f"t={self.token}x", f"t={self.token[:-1]}"):
            resp, raw = self.request("GET", "/?" + q, token=False)
            self.assertEqual(resp.status, 200, q)
            self.assertIsNone(resp.getheader("Set-Cookie"), q)
            self.assert_no_token(raw, q)

    def test_a_cookie_never_reveals_the_token(self):
        # The old meute_t_<port> cookie, or anything a neighbour sets, is ignored.
        for hdrs in (self.legacy_cookie(), self.legacy_cookie("nope"), {"Cookie": 'a="b'}):
            resp, raw = self.request("GET", "/", headers=hdrs, token=False)
            self.assertEqual(resp.status, 200, hdrs)
            self.assert_no_token(raw, hdrs)

    def test_no_response_sets_a_cookie(self):
        paths = ("/", f"/?t={self.token}", "/?t=nope", "/api/inbox", "/static/app.js", "/nope")
        for path in paths:
            for token in (True, False):
                resp, _ = self.request("GET", path, token=token)
                self.assertIsNone(resp.getheader("Set-Cookie"), (path, token))
        resp, _ = self.post_act({"verb": "promote", "id": "r1", "n": 1})
        self.assertIsNone(resp.getheader("Set-Cookie"))

    def test_cookie_does_not_replace_post_token(self):
        resp, _ = self.post_act({"verb": "promote", "id": "r1", "n": 1},
                                token=False, headers=self.legacy_cookie())
        self.assertEqual(resp.status, 403)
        self.assertEqual(self.inbox.calls, [])


class ReadAuthTests(WebTestCase):
    """GET routes that return report data, run state or record beacons need
    the token header: a forged Host alone, from another local user or a
    reachable peer, must not read the inbox. A cookie is not a credential
    (#90 D): another service on this hostname could hold one."""

    from webtest_helpers import FakeRun as run_factory  # noqa: E731

    PROTECTED = ("/api/inbox", "/api/finding?id=r1&n=1", "/api/plan", "/api/run/status",
                 "/api/client-ready?page=inbox", "/api/client-error?msg=x")

    def cookie(self, port=None, value=None):
        return {"Cookie": f"meute_t_{port or self.port}={value or self.token}"}

    def test_reads_without_credentials_are_403_and_nothing_runs(self):
        for path in self.PROTECTED + ("/nope",):
            resp, raw = self.request("GET", path, token=False)
            self.assertEqual(resp.status, 403, path)
            self.assertNotIn(b"body of", raw, path)
        self.assertEqual(self.inbox.dump_calls, 0)
        self.assertEqual(self.run.calls, [])
        self.assertEqual(self.server.client_events, [])

    def test_reads_with_wrong_credentials_are_403(self):
        bad = ({"X-Meute-Token": "nope"}, {"X-Meute-Token": ""}, {"X-Meute-Token": "\u00e9"},
               self.cookie(value="nope"), self.cookie(port=1), {"Cookie": 'a="b'})
        for hdrs in bad:
            for path in self.PROTECTED:
                resp, _ = self.request("GET", path, headers=hdrs, token=False)
                self.assertEqual(resp.status, 403, (hdrs, path))
        # The bootstrap ?t= is for GET / only; it does not open the API.
        resp, _ = self.request("GET", f"/api/inbox?t={self.token}", token=False)
        self.assertEqual(resp.status, 403)
        self.assertEqual(self.inbox.dump_calls, 0)

    def test_a_cookie_holding_the_token_does_not_authorise_reads(self):
        for path in self.PROTECTED:
            resp, _ = self.request("GET", path, headers=self.cookie(), token=False)
            self.assertEqual(resp.status, 403, path)
        self.assertEqual(self.inbox.dump_calls, 0)
        self.assertEqual(self.server.client_events, [])

    def test_reads_with_the_token_header_succeed(self):
        for path in self.PROTECTED:
            resp, _ = self.request("GET", path, headers={"X-Meute-Token": self.token}, token=False)
            self.assertEqual(resp.status, 200, path)
        resp, raw = self.request("GET", "/api/finding?id=r1&n=2", token=False,
                                 headers={"X-Meute-Token": self.token})
        self.assertEqual(raw.decode(), "body of r1#2")

    def test_page_and_static_assets_stay_open(self):
        resp, raw = self.request("GET", "/", token=False)
        self.assertEqual(resp.status, 200)
        self.assertNotIn(self.token, raw.decode())
        resp, _ = self.request("GET", f"/?t={self.token}", token=False)
        self.assertEqual(resp.status, 200)
        for name in webserver.STATIC_TYPES:
            resp, _ = self.request("GET", "/static/" + name, token=False)
            self.assertIn(resp.status, (200, 404), name)
            self.assertNotEqual(resp.status, 403, name)


class RequestLogTests(WebTestCase):
    def test_request_logs_omit_bootstrap_token(self):
        target = f"/?t={self.token}"
        with redirect_stderr(io.StringIO()) as logs:
            resp, _ = self.request("GET", target)
            self.assertEqual(resp.status, 200)
            resp, _ = self.request("GET", target, host="foreign.example:80")
            self.assertEqual(resp.status, 403)
            resp, _ = self.request("HEAD", target)
            self.assertEqual(resp.status, 501)
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as conn:
                conn.sendall(f"GET {target} extra HTTP/1.0\r\n\r\n".encode())
                with conn.makefile("rb") as response:
                    self.assertTrue(response.readline().startswith(b"HTTP/1.0 400 "))
                    response.read()

        output = logs.getvalue()
        self.assertFalse(self.token in output, "bootstrap token reached stderr")
        self.assertIn("GET / 200", output)
        self.assertIn("GET / 403", output)
        self.assertIn(" 501", output)
        self.assertIn(" 400", output)

    def test_request_errors_omit_credential_details(self):
        target = f"/?t={self.token}"

        def failing_dump():
            raise ValueError(target)

        self.inbox.dump = failing_dump
        with redirect_stderr(io.StringIO()) as logs:
            resp, _ = self.request("GET", f"/api/inbox?t={self.token}")
            self.assertEqual(resp.status, 500)
            resp, _ = self.request("GET", f"/api/client-error?msg={target}")
            self.assertEqual(resp.status, 200)
            resp, _ = self.request("GET", f"/{self.token}")
            self.assertEqual(resp.status, 404)

        output = logs.getvalue()
        self.assertFalse(self.token in output, "bootstrap token reached stderr")
        self.assertIn("GET /api/inbox 500", output)
        self.assertIn("webserver: client-error\n", output)
        self.assertIn("GET /api/client-error 200", output)

    def test_handler_tracebacks_omit_credential_details(self):
        target = f"/?t={self.token}"
        with redirect_stderr(io.StringIO()) as logs:
            with patch.object(webserver.Handler, "send_error_json", side_effect=ValueError(target)):
                with self.assertRaises(http.client.RemoteDisconnected):
                    self.request("GET", target, host="foreign.example:80")

        output = logs.getvalue()
        self.assertFalse(self.token in output, "bootstrap token reached stderr")
        self.assertIn("request handler failed", output)


class SocketLimitTests(unittest.TestCase):
    """R22: an idle client cannot hold a thread forever, and threads are capped."""

    def test_handler_timeout_is_30(self):
        self.assertEqual(webserver.Handler.timeout, 30)

    def test_connections_over_the_cap_are_refused(self):
        import time
        old_max, old_timeout = getattr(webserver, "MAX_THREADS", None), webserver.Handler.timeout
        webserver.MAX_THREADS, webserver.Handler.timeout = 2, 3
        self.addCleanup(setattr, webserver.Handler, "timeout", old_timeout)
        self.addCleanup(setattr, webserver, "MAX_THREADS", old_max)
        t = WebTestCase("setUp")
        t.setUp()
        self.addCleanup(t.doCleanups)
        idle = [socket.create_connection(("127.0.0.1", t.port), timeout=5) for _ in range(2)]
        for s in idle:
            self.addCleanup(s.close)
        time.sleep(0.3)
        extra = socket.create_connection(("127.0.0.1", t.port), timeout=5)
        self.addCleanup(extra.close)
        extra.sendall(f"GET /api/inbox HTTP/1.0\r\nHost: 127.0.0.1:{t.port}\r\n\r\n".encode())
        try:
            data = extra.recv(4096)
        except ConnectionResetError:
            data = b""
        self.assertEqual(data, b"")
        for s in idle:
            s.close()
        time.sleep(0.3)
        resp, _ = t.request("GET", "/api/inbox")
        self.assertEqual(resp.status, 200)


class PortInUseTests(unittest.TestCase):
    def test_busy_port_prints_one_line_and_exits_1(self):
        busy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(busy.close)
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        port = busy.getsockname()[1]
        proc = subprocess.run([sys.executable, os.path.join(ROOT, "tui", "webserver.py"),
                               "--host", "127.0.0.1", "--port", str(port)],
                              capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stderr.strip(), f"meute web: port {port} is already in use")
        self.assertNotIn("Traceback", proc.stderr)


class UmaskTests(unittest.TestCase):
    """P2.4 (R21): the server and the runs it starts create owner-only files."""

    def test_main_sets_owner_only_umask(self):
        code = (
            "import errno, os, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import webserver\n"
            "def busy(*a, **k): raise OSError(errno.EADDRINUSE, 'busy')\n"
            "webserver.make_server = busy\n"
            "sys.argv = ['webserver.py']\n"
            "os.umask(0o022)\n"
            "try:\n    webserver.main()\nexcept SystemExit:\n    pass\n"
            "print(oct(os.umask(0)))\n"
        )
        proc = subprocess.run([sys.executable, "-c", code, os.path.join(ROOT, "tui")],
                              capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.stdout.strip(), "0o77", proc.stderr)


if __name__ == "__main__":
    unittest.main()
