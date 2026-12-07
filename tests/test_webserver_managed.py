"""Managed API permission and request contract over a real loopback listener."""
import hashlib
import http.client
import socket
import threading
import unittest
import json
from pathlib import Path
import tempfile
from unittest.mock import Mock

from webtest_helpers import WebTestCase, webserver


PREFIX = "/api/v1/managed/"
RUN_ID = "b" * 32
CLIENT_TOKENS = {"alice": "a" * 43, "viewer": "v" * 43}
STOP = {"run_id": RUN_ID, "request_key": "stop-example"}


def headers(operator):
    return {"Authorization": "Bearer " + CLIENT_TOKENS[operator]}


class ManagedWebTests(WebTestCase):
    def setUp(self):
        super().setUp()
        self.controller = self.server.managed_controller = Mock()
        self.server.managed_credentials = {
            hashlib.sha256(token.encode()).hexdigest(): (operator, frozenset(scopes))
            for (operator, token), scopes in zip(CLIENT_TOKENS.items(), [("read", "stop"), ("read",)])
        }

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


class PaseoSocketTests(unittest.TestCase):
    def test_private_listener_serves_only_managed_api_and_keeps_first_listener(self):
        controller = Mock()
        controller.call.return_value = []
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
                    self.assertEqual(request(PREFIX + "runs", auth), (200, {"runs": []}))
                    controller.call.assert_called_once_with("list")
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
