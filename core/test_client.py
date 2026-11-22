"""Run with: python -m unittest core.test_client -v"""
import http.client
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError, URLError
from unittest.mock import patch

from core.bridge import BridgeServer, MAX_BODY, MAX_RESPONSE, ValidationError
from core.client import BridgeClient


class _FakeResponse:
    def __init__(self, body: bytes):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit=-1):
        return self._body[:limit] if limit and limit > 0 else self._body


class ClientTests(unittest.TestCase):
    def test_init_validation(self):
        with self.assertRaises(ValidationError):
            BridgeClient("unknown")
        for bad_port in (0, 65536, True, 1.5, "8767"):
            with self.assertRaises(ValidationError):
                BridgeClient("aftereffects", bad_port)

    def test_missing_token_and_local_validation(self):
        with patch("core.client.load_token", side_effect=FileNotFoundError):
            client = BridgeClient("premiere")
            self.assertEqual(client.health()["error"]["code"], "disconnected")
            self.assertFalse(client.health()["outcome_unknown"])
            self.assertEqual(client.call("session_info", {})["error"]["code"], "disconnected")
            self.assertFalse(client.call("session_info", {})["outcome_unknown"])

        with patch("core.client.load_token", side_effect=ValidationError("bad token")):
            client = BridgeClient("premiere")
            self.assertEqual(client.health()["error"]["code"], "disconnected")
            self.assertFalse(client.call("session_info", {})["outcome_unknown"])

        with patch.object(BridgeClient, "_request") as request:
            result = BridgeClient("premiere").call("insert_clip", {})
            self.assertEqual(result["error"]["code"], "validation_error")
            self.assertFalse(result["outcome_unknown"])
            for bad_timeout in (0, 301, True, float("nan")):
                res = BridgeClient("premiere").call("session_info", {}, timeout=bad_timeout)
                self.assertEqual(res["error"]["code"], "validation_error")
                self.assertFalse(res["outcome_unknown"])
            bad_clear = BridgeClient("premiere").clear_unknown("bad\x00id")
            self.assertEqual(bad_clear["error"]["code"], "validation_error")
            self.assertFalse(bad_clear["outcome_unknown"])
            request.assert_not_called()

    def test_request_body_limit_and_get_omits_content_type(self):
        client = BridgeClient("aftereffects")
        with patch("core.client.load_token", return_value="t" * 48):
            with patch.object(client.opener, "open") as mock_open:
                oversized = client._request("/call", {"operation": "session_info", "args": {"blob": "x" * MAX_BODY}})
                self.assertEqual(oversized["error"]["code"], "validation_error")
                self.assertFalse(oversized["outcome_unknown"])
                mock_open.assert_not_called()

                seen_requests = []

                def fake_open(req, timeout=5):
                    seen_requests.append(req)
                    return _FakeResponse(b'{"success":true}')

                mock_open.side_effect = fake_open
                self.assertTrue(client.health()["success"])
                self.assertNotIn("Content-type", seen_requests[0].headers)
                self.assertIsNone(seen_requests[0].data)

                self.assertTrue(client.call("session_info", {})["success"])
                self.assertEqual(seen_requests[1].headers["Content-type"], "application/json")
                self.assertIn(b'"args":{}', seen_requests[1].data)

                # Compact UTF-8 serialization (ensure_ascii=False).
                res = client._request("/call", {"operation": "session_info", "args": {"text": "Tiếng Việt"}})
                self.assertTrue(res["success"])
                self.assertIn("Tiếng Việt".encode("utf-8"), seen_requests[2].data)

    def test_token_paths_and_env_var_hooks(self):
        with tempfile.TemporaryDirectory() as directory:
            tok_file = Path(directory) / "ps.txt"
            tok_file.write_text("p" * 48, encoding="utf-8")
            client = BridgeClient("photoshop", token_paths=[tok_file], env_var="PS_UXP_TOKEN")
            seen = []

            def fake_open(req, timeout=5):
                seen.append(req.headers["Authorization"])
                return _FakeResponse(b'{"success":true}')

            with patch.object(client.opener, "open", side_effect=fake_open):
                self.assertTrue(client.health()["success"])
                with patch.dict(os.environ, {"PS_UXP_TOKEN": "e" * 48}):
                    self.assertTrue(client.health()["success"])
            self.assertEqual(seen, ["Bearer " + ("p" * 48), "Bearer " + ("e" * 48)])

    def test_socket_timeout_unknown_and_no_proxy(self):
        client = BridgeClient("aftereffects")
        self.assertFalse(any(getattr(handler, "proxies", None) for handler in client.opener.handlers))
        with patch("core.client.load_token", return_value="t" * 48), patch.object(client.opener, "open", side_effect=TimeoutError):
            self.assertTrue(client.call("session_info", {})["outcome_unknown"])
            self.assertFalse(client.health()["outcome_unknown"])

    def test_connection_refused_vs_reset_and_http_exceptions(self):
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            closed_port = unused.getsockname()[1]

        client = BridgeClient("aftereffects", port=closed_port)
        with patch("core.client.load_token", return_value="t" * 48):
            refused = client.call("session_info", {}, timeout=5)
            self.assertEqual(refused["error"]["code"], "disconnected")
            self.assertFalse(refused["outcome_unknown"])

            for exc in (ConnectionRefusedError(), URLError(ConnectionRefusedError())):
                with patch.object(client.opener, "open", side_effect=exc):
                    res = client.call("session_info", {})
                self.assertEqual(res["error"]["code"], "disconnected")
                self.assertFalse(res["outcome_unknown"])

            for exc in (ConnectionResetError(), URLError(ConnectionResetError()), http.client.RemoteDisconnected("bye")):
                with patch.object(client.opener, "open", side_effect=exc):
                    post_res = client.call("session_info", {})
                    get_res = client.health()
                self.assertEqual(post_res["error"]["code"], "disconnected")
                self.assertTrue(post_res["outcome_unknown"])
                self.assertFalse(get_res["outcome_unknown"])

            for exc in (http.client.IncompleteRead(b"partial"), http.client.BadStatusLine("BAD")):
                with patch.object(client.opener, "open", side_effect=exc):
                    post_res = client.call("session_info", {})
                    get_res = client.health()
                self.assertEqual(post_res["error"]["code"], "invalid_response")
                self.assertTrue(post_res["outcome_unknown"])
                self.assertEqual(get_res["error"]["code"], "invalid_response")
                self.assertFalse(get_res["outcome_unknown"])

    def test_http_error_and_invalid_responses(self):
        client = BridgeClient("aftereffects")
        with patch("core.client.load_token", return_value="t" * 48):
            # HTTPError with valid JSON envelope returns envelope directly.
            err_json = HTTPError(client.base_url + "/health", 401, "Unauthorized", {}, io.BytesIO(b'{"success":false,"error":{"code":"unauthorized","message":"nope"}}'))
            with patch.object(client.opener, "open", side_effect=err_json):
                self.assertEqual(client.health()["error"]["code"], "unauthorized")

            # HTTPError with HTML / 1e999 / oversized body returns http_error.
            for raw_err in (b"<html>502</html>", b'{"v":1e999}', b"x" * (MAX_BODY + 5)):
                err = HTTPError(client.base_url + "/call", 502, "Bad Gateway", {}, io.BytesIO(raw_err))
                with patch.object(client.opener, "open", side_effect=err):
                    res = client.call("session_info", {})
                self.assertEqual(res["error"]["code"], "http_error")
                self.assertTrue(res["outcome_unknown"])

            # HTTPError whose read() raises IncompleteRead is caught cleanly.
            err_broken = HTTPError(client.base_url + "/call", 500, "Err", {}, io.BytesIO(b""))
            with patch.object(err_broken, "read", side_effect=http.client.IncompleteRead(b"")), patch.object(client.opener, "open", side_effect=err_broken):
                res = client.call("session_info", {})
                self.assertEqual(res["error"]["code"], "http_error")
                self.assertTrue(res["outcome_unknown"])

            # Oversized / malformed / non-dict / non-finite / bad UTF-8 200 responses.
            for bad_body in (b"{" + b"a" * MAX_RESPONSE, b"{bad", b"[]", b'{"x":NaN}', b'{"x":1e999}', b"\xff\xfe"):
                with patch.object(client.opener, "open", return_value=_FakeResponse(bad_body)):
                    post_res = client.call("session_info", {})
                    get_res = client.health()
                self.assertEqual(post_res["error"]["code"], "invalid_response")
                self.assertTrue(post_res["outcome_unknown"])
                self.assertEqual(get_res["error"]["code"], "invalid_response")
                self.assertFalse(get_res["outcome_unknown"])

    def test_submit_status_and_call_long_success(self):
        token = "t" * 48
        with tempfile.TemporaryDirectory() as directory:
            tok_file = Path(directory) / "ae-token.txt"
            tok_file.write_text(token, encoding="utf-8")
            srv = BridgeServer("aftereffects", 0, token, state_path=Path(directory) / "state.json")
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                client = BridgeClient("aftereffects", srv.server_port, token_paths=[tok_file])
                stop_evt = threading.Event()
                polled = threading.Event()

                def worker():
                    while not stop_evt.is_set():
                        nxt = srv.broker.next()
                        polled.set()
                        job = nxt.get("job")
                        if job:
                            for _ in range(3):
                                time.sleep(0.05)
                                hb = client.heartbeat(job["id"])
                                self.assertTrue(hb["success"])
                            srv.broker.result(job["id"], {"success": True, "data": {"long": True}})
                            return
                        time.sleep(0.01)

                t = threading.Thread(target=worker, daemon=True)
                t.start()
                self.assertTrue(polled.wait(timeout=2))
                res = client.call_long(
                    "session_info",
                    {},
                    lease_seconds=0.10,
                    max_lease=2.0,
                    claim_timeout=1.0,
                    poll_interval=0.02,
                    max_wait_seconds=2.0,
                )
                stop_evt.set()
                t.join(timeout=2)
                self.assertEqual(res, {"success": True, "data": {"long": True}})
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join()

    def test_call_long_validation_and_transient_status_retry_without_resubmit(self):
        client = BridgeClient("premiere")
        with patch.object(BridgeClient, "_request") as req:
            bad_args = client.call_long("insert_clip", {})
            self.assertEqual(bad_args["error"]["code"], "validation_error")
            self.assertFalse(bad_args["outcome_unknown"])
            for kwargs in (
                {"lease_seconds": 301},
                {"lease_seconds": 10, "max_lease": 5},
                {"max_lease": 14401},
                {"claim_timeout": 301},
                {"poll_interval": 0.001},
                {"max_wait_seconds": 14401},
            ):
                bad = client.call_long("session_info", {}, **kwargs)
                self.assertEqual(bad["error"]["code"], "validation_error")
                self.assertFalse(bad["outcome_unknown"])
            req.assert_not_called()

        # Transient GET /status TimeoutError (<=3) retries without re-submitting.
        submit_calls = 0
        status_calls = 0

        def fake_request(endpoint, payload=None, timeout=5):
            nonlocal submit_calls, status_calls
            if endpoint == "/submit":
                submit_calls += 1
                return {"success": True, "job_id": "a" * 32, "status": "queued"}
            if endpoint.startswith("/status"):
                status_calls += 1
                if status_calls <= 3:
                    return {"success": False, "error": {"code": "timeout", "message": "transient"}, "outcome_unknown": False}
                return {"success": True, "job_id": "a" * 32, "status": "completed", "done": True, "outcome_unknown": False, "result": {"success": True, "ok": 1}}
            raise AssertionError(f"Unexpected endpoint {endpoint}")

        with patch.object(client, "_request", side_effect=fake_request):
            res = client.call_long("session_info", {}, lease_seconds=0.5, max_lease=5.0, poll_interval=0.01, max_wait_seconds=2.0)
        self.assertEqual(submit_calls, 1)
        self.assertEqual(status_calls, 4)
        self.assertEqual(res, {"success": True, "ok": 1})

        # Persistent transient failures (>3) fail closed with outcome_unknown=True & job_id without re-submitting.
        submit_calls = 0
        status_calls = 0

        def always_fail_status(endpoint, payload=None, timeout=5):
            nonlocal submit_calls, status_calls
            if endpoint == "/submit":
                submit_calls += 1
                return {"success": True, "job_id": "b" * 32, "status": "queued"}
            status_calls += 1
            return {"success": False, "error": {"code": "disconnected", "message": "down"}, "outcome_unknown": False}

        with patch.object(client, "_request", side_effect=always_fail_status):
            fail_res = client.call_long("session_info", {}, lease_seconds=0.5, max_lease=5.0, poll_interval=0.01, max_wait_seconds=2.0)
        self.assertEqual(submit_calls, 1)
        self.assertEqual(status_calls, 4)
        self.assertFalse(fail_res["success"])
        self.assertEqual(fail_res["error"]["code"], "timeout")
        self.assertTrue(fail_res["outcome_unknown"])
        self.assertEqual(fail_res["job_id"], "b" * 32)

        # max_wait_seconds expiry fails closed with outcome_unknown=True & job_id.
        with patch.object(
            client,
            "_request",
            side_effect=lambda ep, payload=None, timeout=5: (
                {"success": True, "job_id": "c" * 32, "status": "queued"}
                if ep == "/submit"
                else {"success": True, "job_id": "c" * 32, "status": "running", "done": False, "outcome_unknown": False}
            ),
        ):
            exp_res = client.call_long("session_info", {}, lease_seconds=1.0, max_lease=5.0, poll_interval=0.02, max_wait_seconds=0.06)
        self.assertFalse(exp_res["success"])
        self.assertEqual(exp_res["error"]["code"], "timeout")
        self.assertTrue(exp_res["outcome_unknown"])
        self.assertEqual(exp_res["job_id"], "c" * 32)

    def test_call_long_unclaimed_timeout_and_lease_expired_unknown(self):
        client = BridgeClient("aftereffects")
        with patch.object(
            client,
            "_request",
            side_effect=[
                {"success": True, "job_id": "d" * 32, "status": "queued"},
                {
                    "success": True,
                    "job_id": "d" * 32,
                    "status": "unclaimed_timeout",
                    "done": True,
                    "outcome_unknown": False,
                    "result": {"success": False, "error": {"code": "timeout", "message": "not claimed"}, "outcome_unknown": False, "job_id": "d" * 32},
                },
            ],
        ):
            unclaimed = client.call_long("session_info", {}, poll_interval=0.01)
        self.assertFalse(unclaimed["success"])
        self.assertFalse(unclaimed["outcome_unknown"])

        with patch.object(
            client,
            "_request",
            side_effect=[
                {"success": True, "job_id": "e" * 32, "status": "queued"},
                {
                    "success": True,
                    "job_id": "e" * 32,
                    "status": "outcome_unknown",
                    "done": True,
                    "outcome_unknown": True,
                    "result": {"success": False, "error": {"code": "timeout", "message": "lease expired"}, "outcome_unknown": True, "job_id": "e" * 32},
                },
            ],
        ):
            unknown = client.call_long("session_info", {}, poll_interval=0.01)
        self.assertFalse(unknown["success"])
        self.assertTrue(unknown["outcome_unknown"])
        self.assertEqual(unknown["job_id"], "e" * 32)


if __name__ == "__main__":
    unittest.main()
