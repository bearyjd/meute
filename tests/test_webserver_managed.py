"""Managed API permission and request contract over a real loopback listener."""
import hashlib
import http.client
import shutil
import subprocess
import socket
import threading
import unittest
import unittest.mock
import json
from pathlib import Path
import tempfile
from unittest.mock import Mock, patch

from webtest_helpers import FakeRun, WebTestCase, webserver
import managed_runs


PREFIX = "/api/v1/managed/"
RUN_ID = "b" * 32
CLIENT_TOKENS = {"alice": "a" * 43, "viewer": "v" * 43}
STOP = {"run_id": RUN_ID, "request_key": "stop-example"}


def headers(operator):
    return {"Authorization": "Bearer " + CLIENT_TOKENS[operator]}


class ManagedFixture(WebTestCase):
    def setUp(self):
        super().setUp()
        self.controller = self.server.managed_controller = Mock()
        self.server.managed_credentials = {
            hashlib.sha256(token.encode()).hexdigest(): (operator, frozenset(scopes))
            for (operator, token), scopes in zip(CLIENT_TOKENS.items(), [("read", "stop"), ("read",)])
        }


class ManagedWebTests(ManagedFixture):
    def test_startup_token_cannot_read_or_stop_a_managed_run(self):
        self.assertEqual(self.request("GET", PREFIX + "runs")[0].status, 401)
        self.assertEqual(self.request("POST", PREFIX + "stop", STOP)[0].status, 401)
        self.controller.call.assert_not_called()

    def test_permission_is_enforced_before_invoking_stop_or_start(self):
        denial, _ = self.request("POST", PREFIX + "stop", STOP, headers("viewer"), token=False)
        self.assertEqual(denial.status, 403)
        start = {"selection_id": RUN_ID, "request_key": "start-example"}
        denial, _ = self.request("POST", PREFIX + "start", start, headers("alice"), token=False)
        self.assertEqual(denial.status, 403)
        self.controller.call.assert_not_called()

    def test_stop_uses_authenticated_identity_and_exact_id(self):
        self.controller.call.return_value = {"id": RUN_ID, "phase": "stopping"}
        post = lambda body: self.request("POST", PREFIX + "stop", body, headers("alice"), token=False)
        self.assertEqual(post({**STOP, "operator": "viewer"})[0].status, 400)
        self.controller.call.assert_not_called()
        self.assertEqual(post(STOP)[0].status, 202)
        self.controller.call.assert_called_once_with("stop", RUN_ID, "--operator", "alice",
                                                    "--key", "stop-example")

    def test_stop_replay_and_unconfirmed_preserve_backend_result(self):
        result = {"id": RUN_ID, "phase": "unconfirmed", "reason": "proof unavailable"}
        self.controller.call.return_value = result
        for _ in range(2):
            response, raw = self.request("POST", PREFIX + "stop", STOP, headers("alice"), token=False)
            self.assertEqual((response.status, json.loads(raw)), (200, result))
        self.assertEqual(self.controller.call.call_count, 2)

    def test_rejects_cross_origin_and_forged_host_before_backend_access(self):
        auth = headers("alice")
        response, _ = self.request("POST", PREFIX + "stop", STOP,
                                   {**auth, "Origin": "http://127.0.0.1:1"}, token=False)
        self.assertEqual(response.status, 403)
        response, _ = self.request("GET", PREFIX + "runs", headers=auth, host="evil.example", token=False)
        self.assertEqual(response.status, 403)
        self.controller.call.assert_not_called()

    def test_client_can_poll_without_the_browser_startup_token(self):
        self.controller.call.return_value = {"id": RUN_ID, "phase": "stopped"}
        response, raw = self.request("GET", PREFIX + "run?id=" + RUN_ID,
                                     headers=headers("viewer"), token=False)
        self.assertEqual((response.status, json.loads(raw)["phase"]), (200, "stopped"))
        self.controller.call.assert_called_once_with("status", RUN_ID)

    def test_conflicting_key_has_stable_error_and_status(self):
        self.controller.call.side_effect = webserver.managed_web.CommandError(
            409, "key-conflict", "Request key was used for different input")
        response, raw = self.request("POST", PREFIX + "stop", STOP, headers("alice"), token=False)
        self.assertEqual((response.status, json.loads(raw)["error"]), (409, "key-conflict"))

    def test_enabled_page_has_no_embedded_operator_credential(self):
        response, raw = self.request("GET", "/")
        self.assertEqual(response.status, 200)
        self.assertIn(b'data-managed-enabled="yes"', raw)
        for token in CLIENT_TOKENS.values():
            self.assertNotIn(token.encode(), raw)

    def test_disabled_api_is_hidden(self):
        self.server.managed_credentials = None
        self.assertEqual(self.request("GET", PREFIX + "runs", headers=headers("alice"))[0].status, 404)
        self.controller.call.assert_not_called()

    def test_credential_file_permissions_and_host_restriction(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "credentials"
            digest = hashlib.sha256(CLIENT_TOKENS["alice"].encode()).hexdigest()
            path.write_text(json.dumps([{"operator": "alice", "sha256": digest, "scopes": ["stop"]}]))
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                webserver.managed_web.load_credentials(path)
            path.chmod(0o600)
            credentials = webserver.managed_web.load_credentials(path)
            self.assertEqual(credentials[digest], ("alice", {"stop"}))
            with self.assertRaisesRegex(ValueError, "127.0.0.1"):
                webserver.make_server("0.0.0.0", 0, managed_credentials=credentials)

    def test_reconcile_permission_is_separate_from_stop(self):
        denial, _ = self.request("POST", PREFIX + "reconcile", STOP, headers("alice"), token=False)
        self.assertEqual(denial.status, 403)
        self.controller.call.assert_not_called()
        self.server.managed_credentials[hashlib.sha256(CLIENT_TOKENS["alice"].encode()).hexdigest()] = (
            "alice", frozenset({"read", "reconcile"}))
        self.controller.call.return_value = {
            "id": RUN_ID, "phase": "unconfirmed",
            "reconciliation": {"operator": "alice", "evidence": "cgroup-drained"},
        }
        response, raw = self.request("POST", PREFIX + "reconcile", STOP, headers("alice"), token=False)
        self.assertEqual((response.status, json.loads(raw)["phase"]), (200, "unconfirmed"))
        self.controller.call.assert_called_once_with("reconcile", RUN_ID, "--operator", "alice",
                                                    "--key", "stop-example")


class ManagedContractTests(ManagedFixture):
    def get(self, path, who="viewer"):
        response, raw = self.request("GET", PREFIX + path, headers=headers(who), token=False)
        return response.status, json.loads(raw)

    def test_session_reports_api_version_and_scopes(self):
        status, body = self.get("session")
        self.assertEqual((status, body), (200, {"operator": "viewer", "scopes": ["read"],
                                                 "api_version": 1,
                                                 "capabilities": ["results", "repos"]}))

    def test_list_limit_defaults_to_50_and_is_forwarded(self):
        self.controller.call.return_value = {"runs": [], "truncated": False}
        self.assertEqual(self.get("runs")[0], 200)
        self.controller.call.assert_called_with("list", "--limit", "50")
        for query, expected in (("limit=1", "1"), ("limit=200", "200"), ("limit=007", "7")):
            self.assertEqual(self.get("runs?" + query)[0], 200)
            self.controller.call.assert_called_with("list", "--limit", expected)

    def test_invalid_limit_is_a_400_with_the_standard_error_body(self):
        self.controller.call.reset_mock()
        for query in ("limit=0", "limit=201", "limit=-1", "limit=abc", "limit=", "limit=1&limit=2",
                      "limit=1.5", "limit=%20", "limit=99999"):
            status, body = self.get("runs?" + query)
            self.assertEqual((status, body["ok"], body["error"]), (400, False, "bad-request"), query)
            self.assertIsInstance(body["message"], str)
        self.controller.call.assert_not_called()

    def test_runs_passes_through_truncated_and_unknown_fields_are_tolerated_shape(self):
        self.controller.call.return_value = {"runs": [{"id": RUN_ID, "future": 1}], "truncated": True}
        status, body = self.get("runs")
        self.assertEqual((status, body["truncated"], body["runs"][0]["id"]), (200, True, RUN_ID))

    def assert_error(self, response, raw, status, code):
        body = json.loads(raw)
        self.assertEqual(response.status, status)
        self.assertEqual(list(body), ["ok", "error", "message"])
        self.assertEqual((body["ok"], body["error"]), (False, code))
        self.assertIsInstance(body["message"], str)

    def test_every_error_status_uses_the_stable_error_body(self):
        alice, viewer = headers("alice"), headers("viewer")
        call = lambda *a, **k: self.request(*a, token=False, **k)
        self.assert_error(*call("GET", PREFIX + "runs"), 401, "unauthorized")
        self.assert_error(*call("POST", PREFIX + "start", {"selection_id": RUN_ID, "request_key": "start-example"}, viewer),
                          403, "permission-denied")
        self.assert_error(*call("GET", PREFIX + "runs", headers=viewer, host="evil.example"), 403, "forbidden")
        self.assert_error(*call("GET", PREFIX + "nothing", headers=viewer), 404, "not-found")
        self.assert_error(*call("POST", PREFIX + "stop", {"run_id": "bad", "request_key": "stop-example"}, alice),
                          400, "bad-request")
        self.assert_error(*call("GET", PREFIX + "run", headers=viewer), 400, "bad-request")
        self.controller.call.side_effect = RuntimeError("secret detail")
        response, raw = call("GET", PREFIX + "runs", headers=viewer)
        self.assert_error(response, raw, 500, "internal-error")
        self.assertNotIn(b"secret detail", raw)
        self.controller.call.side_effect = webserver.managed_web.CommandError(
            *webserver.managed_web.UNAVAILABLE)
        self.assert_error(*call("GET", PREFIX + "runs", headers=viewer), 503, "unavailable")

    def test_error_codes_cannot_drift_silently(self):
        web = webserver.managed_web
        by_status = {}
        for status, code, _ in list(web.MESSAGES.values()) + [web.UNAVAILABLE]:
            by_status.setdefault(status, set()).add(code)
        for status, code in web.STATUS_CODES.items():
            by_status.setdefault(status, set()).add(code)
        by_status.setdefault(403, set()).add("permission-denied")
        by_status.setdefault(401, set()).add("unauthorized")
        self.assertEqual(by_status, {
            400: {"bad-request"},
            401: {"unauthorized"},
            403: {"forbidden", "permission-denied", "writes-disabled"},
            404: {"not-found", "selection-not-found"},
            409: {"key-conflict", "fleet-held", "run-active", "run-not-unconfirmed",
                  "reconciliation-evidence-unavailable", "selection-consumed",
                  "selection-changed", "selection-inactive", "container-run"},
            500: {"internal-error"},
            503: {"unavailable", "systemd-too-old"},
        })
        docs = (Path(__file__).resolve().parents[1] / "docs" / "managed-api.md").read_text()
        for codes in by_status.values():
            for code in codes:
                self.assertIn(f"`{code}`", docs)

    def test_backend_refusals_map_to_their_documented_codes(self):
        self.server.managed_credentials[hashlib.sha256(CLIENT_TOKENS["alice"].encode()).hexdigest()] = (
            "alice", frozenset({"read", "start", "stop", "reconcile"}))
        start = {"selection_id": RUN_ID, "request_key": "start-example"}
        for message, status, code in [
                ("fleet-held", 409, "fleet-held"), ("run-active", 409, "run-active"), ("writes-disabled", 403, "writes-disabled"),
                ("selection already consumed", 409, "selection-consumed"),
                ("unknown run", 404, "not-found"), ("something new", 503, "unavailable")]:
            self.controller.call.side_effect = webserver.managed_web.CommandError(
                *webserver.managed_web.MESSAGES.get(message, webserver.managed_web.UNAVAILABLE))
            response, raw = self.request("POST", PREFIX + "start", start, headers("alice"), token=False)
            self.assert_error(response, raw, status, code)


class LostRunStoreTests(WebTestCase):
    run_factory = FakeRun

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.meute_root = Path(temp.name) / "meute"
        for folder in ("bin", "lib"):
            shutil.copytree(managed_runs.ROOT / folder, self.meute_root / folder,
                            ignore=shutil.ignore_patterns("__pycache__"))
        super().setUp()

    def test_missing_store_blocks_legacy_entry_points_until_restored(self):
        def start():
            response, raw = self.request("POST", "/api/run/start", {"source": "manifest"})
            return response.status, json.loads(raw)

        self.assertEqual(start()[0], 200)  # A pristine legacy checkout works.
        self.run.calls.clear()
        state = self.meute_root / "state"
        with patch.object(managed_runs, "STATE", state):
            with managed_runs.database() as db:
                with managed_runs.write(db):
                    db.execute("""INSERT INTO runs (id,origin,slot,operator,boot,phase,created,manifest,policy)
                                  VALUES (?, 'scheduled','daily','fixture','fixture','unconfirmed',1,'none','none')""",
                               (RUN_ID,))
        status, body = start()
        self.assertEqual((status, body["error"]), (409, "fleet-held"))
        store = state / "managed-runs"
        backup = self.meute_root.parent / "retained-store"
        store.rename(backup)
        status, body = start()
        self.assertEqual((status, body["error"]), (503, "unavailable"))
        result = subprocess.run([self.meute_root / "bin/run.sh", "daily", "--strict-exit", "--ignore-load"],
                                cwd=self.meute_root, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 70, result.stderr)
        self.assertIn("could not verify the managed fleet hold", result.stderr)
        for action in ("list", "recover"):
            managed_cli = subprocess.run(
                [self.meute_root / "bin/meute", "managed-run", action], cwd=self.meute_root,
                capture_output=True, text=True, timeout=15)
            self.assertEqual(managed_cli.returncode, 1, managed_cli.stderr)
            self.assertIn("initialized managed run store is missing", managed_cli.stderr)
        self.assertFalse(store.exists())
        backup.rename(store)
        self.assertEqual(start()[0], 409)
        self.assertEqual(self.run.calls, [])


class CredentialTests(unittest.TestCase):
    def test_authenticate_compares_digests_and_fails_closed(self):
        web = webserver.managed_web
        token = "t" * 43
        digest = hashlib.sha256(token.encode()).hexdigest()
        table = {digest: ("alice", frozenset({"read"})), "0" * 64: ("bob", frozenset({"read"}))}
        self.assertEqual(web.authenticate(table, "Bearer " + token)[0], "alice")
        self.assertEqual(web.authenticate(table, "bearer " + token)[0], "alice")
        for header in ("", "Bearer", "Bearer " + "u" * 43, "Basic " + token, "Bearer " + token + "x" * 100,
                       "Bearer \u00e9" + "a" * 43, None, 7):
            self.assertIsNone(web.authenticate(table, header), header)
        self.assertIsNone(web.authenticate(None, "Bearer " + token))
        self.assertIsNone(web.authenticate({}, "Bearer " + token))
        with unittest.mock.patch.object(web.hmac, "compare_digest", side_effect=ValueError):
            self.assertIsNone(web.authenticate(table, "Bearer " + token))
        with unittest.mock.patch.object(web.hmac, "compare_digest", wraps=web.hmac.compare_digest) as compare:
            web.authenticate(table, "Bearer " + token)
        self.assertEqual(compare.call_count, 2)  # no early exit on a match

    def test_token_creation_stores_only_the_digest_and_refuses_overwrite(self):
        web = webserver.managed_web
        with tempfile.TemporaryDirectory() as temp:
            path, plain = Path(temp) / "browser.json", Path(temp) / "token.json"
            token = web.create_credential(path, "alice", ["read", "stop"])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(token, path.read_text())
            loaded = web.load_credentials(path)
            self.assertEqual(loaded[hashlib.sha256(token.encode()).hexdigest()],
                             ("alice", frozenset({"read", "stop"})))
            self.assertIsNotNone(web.authenticate(loaded, "Bearer " + token))
            with self.assertRaisesRegex(ValueError, "refusing to overwrite"):
                web.create_credential(path, "alice", ["read"])
            second = web.create_credential(path, "bob", ["read"], plain)
            self.assertEqual(json.loads(plain.read_text()), {"token": second})
            self.assertEqual(plain.stat().st_mode & 0o777, 0o600)
            self.assertEqual(len(web.load_credentials(path)), 2)
            with self.assertRaises(FileExistsError):
                web.create_credential(path, "carol", ["read"], plain)
            self.assertEqual(len(web.load_credentials(path)), 2)  # failed create left no record
            for operator, scopes in (("bad name", ["read"]), ("dave", []), ("dave", ["root"])):
                with self.assertRaises(ValueError):
                    web.create_credential(path, operator, scopes)
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                web.create_credential(path, "erin", ["read"])

    def test_cli_prints_token_once_and_check_rejects_shared_digests(self):
        import contextlib
        import io
        import managed_token
        with tempfile.TemporaryDirectory() as temp:
            browser, paseo = Path(temp) / "b.json", Path(temp) / "p.json"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(managed_token.main(["create", "--operator", "alice", "--scopes", "read",
                                                     "--credentials", str(browser)]), 0)
            token = out.getvalue().strip()
            self.assertRegex(token, webserver.managed_web.TOKEN.pattern)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(managed_token.main(["create", "--operator", "alice", "--scopes", "read",
                                                     "--credentials", str(browser)]), 1)
            with contextlib.redirect_stdout(io.StringIO()):
                managed_token.main(["create", "--operator", "paseo", "--scopes", "read,start",
                                    "--credentials", str(paseo)])
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(managed_token.main(["check", "--browser", str(browser),
                                                     "--paseo", str(paseo)]), 0)
            digest = hashlib.sha256(token.encode()).hexdigest()
            paseo.write_text(json.dumps([{"operator": "paseo", "sha256": digest, "scopes": ["read"]}]))
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(managed_token.main(["check", "--browser", str(browser),
                                                     "--paseo", str(paseo)]), 1)
            credentials = webserver.managed_web.load_credentials(paseo)
            with self.assertRaisesRegex(ValueError, "share a token"):
                webserver.managed_web.require_distinct(credentials, browser)


class RecoveryLoopTests(unittest.TestCase):
    def test_recovers_at_start_then_periodically_and_survives_errors(self):
        controller = Mock()
        ticks = threading.Semaphore(0)
        def recover():
            ticks.release()
            if controller.recover.call_count == 2:
                raise RuntimeError("boom")
        controller.recover.side_effect = recover
        loop = webserver.managed_web.RecoveryLoop(controller, interval=1)
        loop.interval = 0.02
        loop.start()
        try:
            for _ in range(4):
                self.assertTrue(ticks.acquire(timeout=5))
        finally:
            loop.stop()
        calls = controller.recover.call_count
        self.assertGreaterEqual(calls, 4)
        self.assertFalse(loop._thread.is_alive())
        self.assertEqual(controller.recover.call_count, calls)

    def test_interval_is_bounded(self):
        web = webserver.managed_web
        self.assertEqual(web.RecoveryLoop(Mock(), 0).interval, 1.0)
        self.assertEqual(web.RecoveryLoop(Mock(), 10**6).interval, 300.0)

    def test_controller_recover_runs_the_recover_command_and_never_raises(self):
        web = webserver.managed_web
        controller = web.Controller("/srv/meute")
        with unittest.mock.patch.object(web.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stderr = b"x" * 5000 + b"managed-runs: left unit alone\n"
            with unittest.mock.patch.object(web.sys, "stderr", new=__import__("io").StringIO()) as err:
                self.assertTrue(controller.recover())
            self.assertIn("managed-recover: ", err.getvalue())
            self.assertIn("left unit alone", err.getvalue())
            self.assertLess(len(err.getvalue()), 2200)
            run.return_value.stderr = b""
            self.assertEqual(run.call_args.args[0],
                             ["/usr/bin/python3", "/srv/meute/lib/managed_runs.py", "recover"])
            run.side_effect = web.subprocess.TimeoutExpired("x", 1)
            self.assertFalse(controller.recover())
            run.side_effect = OSError
            self.assertFalse(controller.recover())


class PaseoSocketTests(unittest.TestCase):
    def test_private_listener_serves_only_managed_api_and_keeps_first_listener(self):
        controller = Mock()
        controller.call.return_value = {"runs": [], "truncated": False}
        auth = headers("alice")
        digest = hashlib.sha256(CLIENT_TOKENS["alice"].encode()).hexdigest()
        credentials = {digest: ("alice", frozenset({"read"}))}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            address = root / "state" / "managed-api" / "meute.sock"
            with webserver.make_paseo_server(root, credentials, managed_controller=controller) as server:
                self.assertEqual(address.stat().st_mode & 0o777, 0o600)
                with self.assertRaisesRegex(ValueError, "already running"):
                    with webserver.make_paseo_server(root, credentials):
                        self.fail("same socket was started twice")
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
                thread.start()
                try:
                    def request(path, extra_headers):
                        with socket.socket(socket.AF_UNIX) as client:
                            client.settimeout(4)
                            client.connect(str(address))
                            fields = {"Host": "localhost", **extra_headers}
                            raw = "".join(f"{key}: {value}\r\n" for key, value in fields.items())
                            client.sendall(f"GET {path} HTTP/1.0\r\n{raw}\r\n".encode())
                            with http.client.HTTPResponse(client) as response:
                                response.begin()
                                return response.status, json.loads(response.read())
                    self.assertEqual(request(PREFIX + "runs", {})[0], 401)
                    self.assertEqual(request("/api/run/status", auth)[0], 404)
                    self.assertEqual(request(PREFIX + "runs", {**auth, "Origin": "http://localhost"})[0], 403)
                    self.assertEqual(request(PREFIX + "runs", auth),
                                     (200, {"runs": [], "truncated": False}))
                    controller.call.assert_called_once_with("list", "--limit", "50")
                finally:
                    server.shutdown()
                    thread.join(5)
            self.assertFalse(address.exists())

    def test_restart_recovers_stale_socket_and_refuses_a_regular_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with webserver.make_paseo_server(root, {}):
                address = root / "state" / "managed-api" / "meute.sock"
            with socket.socket(socket.AF_UNIX) as abandoned:
                abandoned.bind(str(address))
            with webserver.make_paseo_server(root, {}):
                self.assertTrue(address.is_socket())
            address.write_text("keep")
            with self.assertRaisesRegex(ValueError, "refusing to replace"):
                with webserver.make_paseo_server(root, {}):
                    self.fail("regular file was overwritten")
            self.assertEqual(address.read_text(), "keep")


class ManagedBudgetTests(ManagedFixture):
    def setUp(self):
        super().setUp()
        self.server.managed_credentials[hashlib.sha256(("b" * 43).encode()).hexdigest()] = (
            "keeper", frozenset({"read", "budget"}))
        self.keeper = {"Authorization": "Bearer " + "b" * 43}
        self.controller.budget.return_value = {"ok": True, "changed": True}

    def post(self, body, who=None):
        return self.request("POST", PREFIX + "budget", body, who or self.keeper, token=False)

    def test_budget_passes_through_codex_usage(self):
        usage = {"limit": 7, "used": 3}
        self.controller.budget.return_value = {"codex": usage}
        response, body = self.request("GET", PREFIX + "budget", None, headers("viewer"))
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(body)["codex"], usage)

    def test_reading_needs_read_and_setting_needs_the_budget_scope(self):
        self.assertEqual(self.request("GET", PREFIX + "budget", None, headers("viewer"), token=False)[0].status, 200)
        self.controller.budget.assert_called_once_with("show-budget")
        for who in ("viewer", "alice"):
            self.assertEqual(self.post({"kind": "cost", "amount": "20"}, headers(who))[0].status, 403)
        self.controller.budget.assert_called_once()

    def test_set_passes_the_authenticated_operator_and_exact_fields(self):
        response, _ = self.post({"kind": "cost", "amount": "20", "expect": "cost:5.00", "reason": "raise"})
        self.assertEqual(response.status, 200)
        self.controller.budget.assert_called_with("set-budget", "cost", "20", "paseo:keeper", "raise", "cost:5.00")
        self.post({"kind": "runs", "amount": 12})
        self.controller.budget.assert_called_with("set-budget", "runs", "12", "paseo:keeper", "", "")

    def test_malformed_requests_never_reach_the_manifest(self):
        before = self.controller.budget.call_count
        for body in ({"kind": "cost"}, {"kind": "gold", "amount": "1"}, {"kind": "cost", "amount": True},
                     {"kind": "cost", "amount": "1", "actor": "root"}, {"kind": "cost", "amount": "1", "expect": "x"}, {"kind": "cost", "amount": "1", "expect": ""},
                     {"kind": "cost", "amount": 1.5}, {"kind": "cost", "amount": "1.234"}, {"kind": "runs", "amount": "0x5"},
                     {"kind": "cost", "amount": "1", "expect": "cost:5"},
                     {"kind": "cost", "amount": "1", "reason": "x" * 201}, [], "20"):
            self.assertEqual(self.post(body)[0].status, 400, body)
        self.assertEqual(self.controller.budget.call_count, before)

    def test_a_refused_change_is_a_stable_error_code(self):
        self.controller.budget.side_effect = webserver.managed_web.CommandError(409, "budget-changed", "moved")
        response, body = self.post({"kind": "cost", "amount": "20", "expect": "none"})
        self.assertEqual((response.status, json.loads(body)["error"]), (409, "budget-changed"))


class ControllerBudgetTests(unittest.TestCase):
    """The real adapter against a throwaway checkout: lib/ is the repo's own."""

    def setUp(self):
        import os
        from test_budget import BASE
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        shutil.copytree(Path(__file__).resolve().parent.parent / "lib", root / "lib")
        (root / "tasks").mkdir()
        (root / "tasks" / "audit-security.md").write_text("audit\n")
        (root / "repos.local.yaml").write_text(BASE)
        self.root = root
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("MEUTE_MANIFEST", None)
        self.controller = webserver.managed_web.Controller(root)

    @unittest.skipUnless(subprocess.run(["/usr/bin/python3", "-c", "import yaml"],
                                        capture_output=True).returncode == 0, "no system PyYAML")
    def test_show_set_and_the_refusals(self):
        self.assertEqual(self.controller.budget("show-budget")["manifest"], {"kind": "cost", "value": "5.00"})
        out = self.controller.budget("set-budget", "cost", "20", "paseo:keeper", "why", "cost:5.00")
        self.assertEqual((out["changed"], out["new"]["value"]), (True, "20.00"))
        with self.assertRaises(webserver.managed_web.CommandError) as moved:
            self.controller.budget("set-budget", "cost", "30", "paseo:keeper", "", "cost:5.00")
        self.assertEqual(moved.exception.code, "budget-changed")
        with self.assertRaises(webserver.managed_web.CommandError) as bad:
            self.controller.budget("set-budget", "cost", "0", "paseo:keeper", "", "")
        self.assertEqual((bad.exception.status, bad.exception.code), (400, "budget-refused"))
        self.assertNotIn(str(self.root), str(bad.exception))
        (self.root / "repos.local.yaml").unlink()
        (self.root / "repos.yaml").write_text("version: 1\n")
        with self.assertRaises(webserver.managed_web.CommandError) as tracked:
            self.controller.budget("set-budget", "cost", "9", "paseo:keeper", "", "")
        self.assertEqual(tracked.exception.code, "budget-unwritable")
