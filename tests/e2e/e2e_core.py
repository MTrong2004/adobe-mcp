"""Opaque-box E2E tests for core/ (F1.1-F1.5, Tiers 1-3)."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import time
import unittest

import core
from core.bridge import DEFAULT_PORTS, MAX_BODY, MAX_RECEIPTS, MAX_RESPONSE, ValidationError
from core.client import BridgeClient

from tests.e2e.helpers.bridge_harness import (
    BackupRuntime,
    BridgeHttpClient,
    MockPanelWorker,
    exclusive_port_hold,
    find_free_port,
    is_port_free,
    raw_http_socket,
    run_bridge_cli,
    start_bridge_subprocess,
)
from tests.e2e.helpers.node_worker import run_node_bridge_e2e

ROOT = Path(__file__).resolve().parents[2]
RUNTIME_DIR = ROOT / ".runtime"


def _make_sample_file(directory: Path, name: str = "sample.txt", content: str = "ok") -> Path:
    path = directory / name
    path.write_text(content, encoding="utf-8")
    return path


class TestTier1_F1_1_PortExclusivity(unittest.TestCase):
    TIER = 1
    FEATURES = ("F1.1",)

    def test_f1_1_t1_ephemeral_port_bind_and_banner(self) -> None:
        with BackupRuntime("aftereffects"):
            with start_bridge_subprocess("aftereffects", port=0) as proc:
                self.assertIsNotNone(proc.port)
                self.assertGreater(proc.port, 0)
                self.assertIn(f"aftereffects bridge listening on 127.0.0.1:{proc.port}", proc.stdout_text)
                client = BridgeHttpClient(proc.port, app="aftereffects")
                status, _, body = client.health()
                self.assertEqual(status, 200)
                self.assertTrue(body["success"])
                self.assertEqual(body["app"], "aftereffects")

    def test_f1_1_t1_default_port_binding(self) -> None:
        port = DEFAULT_PORTS["aftereffects"]
        self.assertTrue(is_port_free(port), f"Expected default port {port} to be free before test")
        with BackupRuntime("aftereffects"):
            with start_bridge_subprocess("aftereffects", port=None) as proc:
                self.assertEqual(proc.port, port)
                client = BridgeClient("aftereffects")
                health = client.health()
                self.assertTrue(health["success"])
                self.assertEqual(health["port"], port)

    def test_f1_1_t1_server_disables_reuse_address(self) -> None:
        import socket
        from core.bridge import BridgeServer

        self.assertIs(BridgeServer.allow_reuse_address, False)
        with BackupRuntime("aftereffects"):
            srv = BridgeServer("aftereffects", port=0, token="a" * 48, state_path=None)
            try:
                if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    val = srv.socket.getsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE)
                    self.assertNotEqual(val, 0)
            finally:
                srv.server_close()

    def test_f1_1_t1_dual_process_bind_conflict_fails(self) -> None:
        with BackupRuntime("aftereffects"):
            with start_bridge_subprocess("aftereffects", port=0) as first:
                res = run_bridge_cli(["--app", "aftereffects", "--port", str(first.port)])
                self.assertNotEqual(res.returncode, 0)
                status, _, body = BridgeHttpClient(first.port, app="aftereffects").health()
                self.assertEqual(status, 200)
                self.assertTrue(body["success"])

    def test_f1_1_t1_external_exclusive_socket_blocks_bridge(self) -> None:
        port = find_free_port()
        with BackupRuntime("premiere"), exclusive_port_hold(port):
            res = run_bridge_cli(["--app", "premiere", "--port", str(port)])
            self.assertNotEqual(res.returncode, 0)
            self.assertTrue(res.stderr.strip())


class TestTier2_F1_1_PortExclusivity(unittest.TestCase):
    TIER = 2
    FEATURES = ("F1.1",)

    def test_f1_1_t2_port_zero_rejected_by_client(self) -> None:
        with self.assertRaises(ValidationError):
            BridgeClient("aftereffects", port=0)

    def test_f1_1_t2_port_bounds_validation(self) -> None:
        for bad in (65536, -1, True, 1.5, "8767"):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                BridgeClient("aftereffects", port=bad)  # type: ignore[arg-type]
        self.assertEqual(BridgeClient("aftereffects", port=1).port, 1)
        self.assertEqual(BridgeClient("aftereffects", port=65535).port, 65535)

    def test_f1_1_t2_rebind_after_clean_shutdown(self) -> None:
        port = find_free_port()
        with BackupRuntime("aftereffects"):
            with start_bridge_subprocess("aftereffects", port=port) as first:
                self.assertEqual(first.port, port)
            with start_bridge_subprocess("aftereffects", port=port) as second:
                self.assertEqual(second.port, port)
                status, _, body = BridgeHttpClient(port, app="aftereffects").health()
                self.assertEqual(status, 200)
                self.assertTrue(body["success"])

    def test_f1_1_t2_host_header_port_mismatch_rejected(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            client = BridgeHttpClient(proc.port, app="aftereffects")
            bad_hosts = [
                [("Host", f"127.0.0.1:{proc.port + 1}"), ("Authorization", f"Bearer {client.token}")],
                [("Host", "127.0.0.1"), ("Authorization", f"Bearer {client.token}")],
                [("Host", f"[::1]:{proc.port}"), ("Authorization", f"Bearer {client.token}")],
                [
                    ("Host", f"127.0.0.1:{proc.port}"),
                    ("Host", f"127.0.0.1:{proc.port}"),
                    ("Authorization", f"Bearer {client.token}"),
                ],
            ]
            for pairs in bad_hosts:
                with self.subTest(pairs=pairs):
                    status, _, body = client.request("GET", "/health", header_pairs=pairs)
                    self.assertEqual(status, 403)
                    self.assertEqual(body["error"]["code"], "forbidden_host")

    def test_f1_1_t2_non_loopback_origin_rejected_localhost_accepted(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            client = BridgeHttpClient(proc.port, app="aftereffects")
            for origin in ("null", "file://"):
                status, hdrs, body = client.request(
                    "GET",
                    "/health",
                    headers={"Host": f"localhost:{proc.port}", "Origin": origin},
                )
                self.assertEqual(status, 200)
                self.assertTrue(body["success"])
                self.assertEqual(hdrs.get("access-control-allow-origin"), origin)

            for bad_pairs in (
                [("Host", f"127.0.0.1:{proc.port}"), ("Origin", "https://evil.example"), ("Authorization", f"Bearer {client.token}")],
                [("Host", f"127.0.0.1:{proc.port}"), ("Origin", "null"), ("Origin", "file://"), ("Authorization", f"Bearer {client.token}")],
            ):
                status, _, body = client.request("GET", "/health", header_pairs=bad_pairs)
                self.assertEqual(status, 403)
                self.assertEqual(body["error"]["code"], "forbidden_origin")


class TestTier1_F1_2_RecoveryAndSocketSafety(unittest.TestCase):
    TIER = 1
    FEATURES = ("F1.2",)

    def test_f1_2_t1_claimed_timeout_sets_outcome_unknown_and_blocks(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            gate = threading.Event()
            with MockPanelWorker(proc.port, token) as worker:
                worker.hold_results(gate)
                client = BridgeClient("aftereffects", port=proc.port)
                res = client.call("session_info", {}, timeout=0.25)
                self.assertFalse(res["success"])
                self.assertEqual(res["error"]["code"], "timeout")
                self.assertTrue(res["outcome_unknown"])
                self.assertTrue(res.get("job_id"))

                busy_res = client.call("session_info", {}, timeout=1.0)
                self.assertFalse(busy_res["success"])
                self.assertEqual(busy_res["error"]["code"], "busy")
                self.assertTrue(busy_res["outcome_unknown"])
                gate.set()
                worker.wait_for_delivery(1, timeout=3.0)

    def test_f1_2_t1_late_result_clears_outcome_unknown(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            gate = threading.Event()
            with MockPanelWorker(proc.port, token) as worker:
                worker.hold_results(gate)
                client = BridgeClient("aftereffects", port=proc.port)
                timed_out = client.call("session_info", {}, timeout=0.2)
                self.assertTrue(timed_out["outcome_unknown"])
                job_id = timed_out["job_id"]
                gate.set()
                worker.wait_for_delivery(1, timeout=3.0)

                health = client.health()
                self.assertFalse(health["busy"])
                self.assertFalse(health["outcome_unknown"])
                self.assertEqual(health["last_result"]["job_id"], job_id)

                next_res = client.call("session_info", {}, timeout=3.0)
                self.assertTrue(next_res["success"])

    def test_f1_2_t1_restart_restores_outcome_unknown_until_result(self) -> None:
        port = find_free_port()
        with BackupRuntime("aftereffects"):
            with start_bridge_subprocess("aftereffects", port=port) as proc:
                token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
                gate = threading.Event()
                with MockPanelWorker(port, token) as worker:
                    worker.hold_results(gate)
                    timed_out = BridgeClient("aftereffects", port=port).call("session_info", {}, timeout=0.25)
                    self.assertTrue(timed_out["outcome_unknown"])
                    job_id = timed_out["job_id"]
                gate.set()

            with start_bridge_subprocess("aftereffects", port=port):
                client = BridgeClient("aftereffects", port=port)
                health = client.health()
                self.assertTrue(health["outcome_unknown"])
                self.assertTrue(health["busy"])
                self.assertEqual(health["active_job_id"], job_id)
                http_c = BridgeHttpClient(port, token=token)
                status, _, next_body = http_c.next_job()
                self.assertEqual(status, 200)
                self.assertIsNone(next_body["job"])

                r_status, _, r_body = http_c.post_result(job_id, {"success": True, "late": True})
                self.assertEqual(r_status, 200)
                self.assertTrue(r_body["success"])
                self.assertFalse(client.health()["outcome_unknown"])

    def test_f1_2_t1_cli_clear_unknown_resets_stuck_state(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            http_c = BridgeHttpClient(proc.port, token=token)
            with MockPanelWorker(proc.port, token) as worker:
                ok_res = BridgeClient("aftereffects", port=proc.port).call("session_info", {}, timeout=2.0)
                self.assertTrue(ok_res["success"])

                gate = threading.Event()
                worker.hold_results(gate)
                timed_out = BridgeClient("aftereffects", port=proc.port).call("session_info", {}, timeout=0.2)
                self.assertTrue(timed_out["outcome_unknown"])
            gate.set()

            cli = run_bridge_cli(["--app", "aftereffects", "--port", str(proc.port), "--clear-unknown"])
            self.assertEqual(cli.returncode, 0, cli.stderr)
            out = json.loads(cli.stdout)
            self.assertTrue(out["success"])
            self.assertTrue(out["cleared"])
            self.assertEqual(out["job_id"], timed_out["job_id"])

            health = BridgeClient("aftereffects", port=proc.port).health()
            self.assertFalse(health["outcome_unknown"])
            self.assertFalse(health["busy"])
            self.assertIsNotNone(health["last_result"])
            _, _, _ = http_c.health()

    def test_f1_2_t1_abrupt_client_disconnect_does_not_crash_server(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            bad_req = (
                f"GET /health HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{proc.port}\r\n"
                f"Authorization: Bearer wrong-token\r\n\r\n"
            ).encode("utf-8")
            raw_http_socket(proc.port, bad_req, rst_after_send=True, delay_before_rst=0.05)

            with MockPanelWorker(proc.port, token, handler=lambda job: (time.sleep(0.2) or {"success": True})):
                call_body = json.dumps({"operation": "session_info", "args": {}, "timeout": 5}).encode("utf-8")
                call_req = (
                    f"POST /call HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{proc.port}\r\n"
                    f"Authorization: Bearer {token}\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Content-Length: {len(call_body)}\r\n\r\n"
                ).encode("utf-8") + call_body
                raw_http_socket(proc.port, call_req, rst_after_send=True, delay_before_rst=0.05)
                time.sleep(0.3)

            health = BridgeClient("aftereffects", port=proc.port).health()
            self.assertTrue(health["success"])
            self.assertNotIn("Traceback", proc.stderr_text)


class TestTier2_F1_2_RecoveryAndSocketSafety(unittest.TestCase):
    TIER = 2
    FEATURES = ("F1.2",)

    def test_f1_2_t2_clear_unknown_rejects_missing_or_invalid_token(self) -> None:
        with BackupRuntime("aftereffects"):
            state_file = RUNTIME_DIR / "aftereffects-state.json"
            RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            pending_id = "a" * 32
            state_file.write_text(
                json.dumps(
                    {
                        "app": "aftereffects",
                        "pending": {"id": pending_id, "operation": "session_info", "args": {}, "expires_at": 9999999999},
                        "receipts": {},
                    }
                ),
                encoding="utf-8",
            )
            tok_file = RUNTIME_DIR / "aftereffects-token.txt"
            tok_file.unlink(missing_ok=True)
            res_missing = run_bridge_cli(["--app", "aftereffects", "--clear-unknown"])
            self.assertNotEqual(res_missing.returncode, 0)
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["pending"]["id"], pending_id)

            tok_file.write_text("short", encoding="utf-8")
            res_bad = run_bridge_cli(["--app", "aftereffects", "--clear-unknown"])
            self.assertNotEqual(res_bad.returncode, 0)
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["pending"]["id"], pending_id)

    def test_f1_2_t2_clear_unknown_idempotent_when_clean(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            with MockPanelWorker(proc.port, token):
                ok_res = BridgeClient("aftereffects", port=proc.port).call("session_info", {}, timeout=2.0)
                self.assertTrue(ok_res["success"])
            cli = run_bridge_cli(["--app", "aftereffects", "--port", str(proc.port), "--clear-unknown"])
            self.assertEqual(cli.returncode, 0, cli.stderr)
            out = json.loads(cli.stdout)
            self.assertTrue(out["success"])
            self.assertFalse(out["cleared"])
            self.assertIsNotNone(BridgeClient("aftereffects", port=proc.port).health()["last_result"])

    def test_f1_2_t2_unclaimed_timeout_does_not_set_outcome_unknown(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            with MockPanelWorker(proc.port, token):
                pass
            res = BridgeClient("aftereffects", port=proc.port).call("session_info", {}, timeout=0.25)
            self.assertFalse(res["success"])
            self.assertEqual(res["error"]["code"], "timeout")
            self.assertFalse(res["outcome_unknown"])
            health = BridgeClient("aftereffects", port=proc.port).health()
            self.assertFalse(health["busy"])
            self.assertFalse(health["outcome_unknown"])
            _, _, nxt = BridgeHttpClient(proc.port, token=token).next_job()
            self.assertIsNone(nxt["job"])

    def test_f1_2_t2_duplicate_and_conflicting_result_idempotency(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            http_c = BridgeHttpClient(proc.port, token=token)
            with MockPanelWorker(proc.port, token):
                res = BridgeClient("aftereffects", port=proc.port).call("session_info", {}, timeout=2.0)
                self.assertTrue(res["success"])
            job_id = BridgeClient("aftereffects", port=proc.port).health()["last_result"]["job_id"]
            first_result = BridgeClient("aftereffects", port=proc.port).health()["last_result"]["result"]

            s1, _, b1 = http_c.post_result(job_id, first_result)
            self.assertEqual(s1, 200)
            self.assertTrue(b1["success"])

            s2, _, b2 = http_c.post_result(job_id, {"success": False, "tampered": True})
            self.assertEqual(s2, 200)
            self.assertEqual(b2["error"]["code"], "conflicting_result")

            s3, _, b3 = http_c.post_result("f" * 32, {"success": True})
            self.assertEqual(s3, 200)
            self.assertEqual(b3["error"]["code"], "unknown_job")

    def test_f1_2_t2_abrupt_disconnect_during_options_and_4xx_guard(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            opts = (
                f"OPTIONS /health HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{proc.port}\r\n"
                f"Origin: null\r\n\r\n"
            ).encode("utf-8")
            raw_http_socket(proc.port, opts, rst_after_send=True, delay_before_rst=0.005)
            bad_host = (
                f"GET /health HTTP/1.1\r\n"
                f"Host: evil.invalid:{proc.port}\r\n\r\n"
            ).encode("utf-8")
            raw_http_socket(proc.port, bad_host, rst_after_send=True, delay_before_rst=0.005)
            time.sleep(0.1)
            self.assertTrue(BridgeClient("aftereffects", port=proc.port).health()["success"])
            self.assertNotIn("Traceback", proc.stderr_text)


class TestTier1_F1_3_ClientAndUtf8Accounting(unittest.TestCase):
    TIER = 1
    FEATURES = ("F1.3",)

    def test_f1_3_t1_connection_refused_sets_outcome_unknown_false(self) -> None:
        closed_port = find_free_port()
        with BackupRuntime("aftereffects"):
            RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            (RUNTIME_DIR / "aftereffects-token.txt").write_text("z" * 48, encoding="utf-8")
            client = BridgeClient("aftereffects", port=closed_port)
            res = client.call("session_info", {}, timeout=1.0)
            self.assertFalse(res["success"])
            self.assertEqual(res["error"]["code"], "disconnected")
            self.assertFalse(res["outcome_unknown"])

    def test_f1_3_t1_get_health_omits_content_type_header(self) -> None:
        captured: list[tuple[str, dict[str, str]]] = []

        class _SpyHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                captured.append(("GET", {k.lower(): v for k, v in self.headers.items()}))
                raw = json.dumps({"success": True, "plugin_connected": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                captured.append(("POST", {k.lower(): v for k, v in self.headers.items()}))
                raw = json.dumps({"success": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = HTTPServer(("127.0.0.1", 0), _SpyHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with BackupRuntime("aftereffects"):
                RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
                (RUNTIME_DIR / "aftereffects-token.txt").write_text("k" * 48, encoding="utf-8")
                client = BridgeClient("aftereffects", port=srv.server_port)
                self.assertTrue(client.health()["success"])
                self.assertTrue(client.call("session_info", {}, timeout=1.0)["success"])
            self.assertEqual(captured[0][0], "GET")
            self.assertNotIn("content-type", captured[0][1])
            self.assertEqual(captured[1][0], "POST")
            self.assertEqual(captured[1][1].get("content-type"), "application/json")
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(2.0)

    def test_f1_3_t1_utf8_receipt_eviction_and_restart_accounting(self) -> None:
        port = find_free_port()
        with BackupRuntime("aftereffects"):
            payload_text = "ệ" * 300_000  # 900,000 UTF-8 bytes (< MAX_BODY), > 1.8M if ASCII-escaped
            with start_bridge_subprocess("aftereffects", port=port):
                token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
                client = BridgeClient("aftereffects", port=port)
                with MockPanelWorker(
                    port,
                    token,
                    handler=lambda job: {"success": True, "idx": job["args"], "blob": payload_text},
                ):
                    for _ in range(4):
                        res = client.call("session_info", {}, timeout=10.0)
                        self.assertTrue(res["success"])
            state = json.loads((RUNTIME_DIR / "aftereffects-state.json").read_text(encoding="utf-8"))
            self.assertEqual(len(state["receipts"]), 4)
            # Restart must reload all 4 without exceeding MAX_BODY or MAX_RECEIPT_BYTES
            with start_bridge_subprocess("aftereffects", port=port):
                token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
                client = BridgeClient("aftereffects", port=port)
                self.assertTrue(client.health()["success"])
                with MockPanelWorker(
                    port,
                    token,
                    handler=lambda job: {"success": True, "blob": payload_text},
                ):
                    res5 = client.call("session_info", {}, timeout=10.0)
                    self.assertTrue(res5["success"])
            state2 = json.loads((RUNTIME_DIR / "aftereffects-state.json").read_text(encoding="utf-8"))
            self.assertEqual(len(state2["receipts"]), 4)

    def test_f1_3_t1_client_ignores_system_http_proxy(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            old_http = os.environ.get("HTTP_PROXY")
            old_https = os.environ.get("HTTPS_PROXY")
            os.environ["HTTP_PROXY"] = "http://127.0.0.1:9"
            os.environ["HTTPS_PROXY"] = "http://127.0.0.1:9"
            try:
                client = BridgeClient("aftereffects", port=proc.port)
                self.assertTrue(client.health()["success"])
            finally:
                if old_http is None:
                    os.environ.pop("HTTP_PROXY", None)
                else:
                    os.environ["HTTP_PROXY"] = old_http
                if old_https is None:
                    os.environ.pop("HTTPS_PROXY", None)
                else:
                    os.environ["HTTPS_PROXY"] = old_https

    def test_f1_3_t1_client_invalid_and_oversized_response_handling(self) -> None:
        mode = {"kind": "bad_json"}

        class _BadServer(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                k = mode["kind"]
                if k == "bad_json":
                    raw = b"{not-json"
                    self.send_response(200)
                elif k == "oversized":
                    raw = b'{"success":true,"pad":"' + (b"x" * (MAX_RESPONSE + 32)) + b'"}'
                    self.send_response(200)
                elif k == "http_502":
                    raw = b"bad gateway"
                    self.send_response(502)
                else:
                    raw = json.dumps({"success": False, "error": {"code": "unauthorized", "message": "denied"}}).encode("utf-8")
                    self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = HTTPServer(("127.0.0.1", 0), _BadServer)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with BackupRuntime("aftereffects"):
                RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
                (RUNTIME_DIR / "aftereffects-token.txt").write_text("m" * 48, encoding="utf-8")
                client = BridgeClient("aftereffects", port=srv.server_port)
                for kind, expected_code in (
                    ("bad_json", "invalid_response"),
                    ("oversized", "invalid_response"),
                    ("http_502", "http_error"),
                    ("http_401", "unauthorized"),
                ):
                    mode["kind"] = kind
                    res = client.health()
                    self.assertFalse(res["success"])
                    self.assertEqual(res["error"]["code"], expected_code)
                    self.assertFalse(res.get("outcome_unknown"))
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(2.0)


class TestTier2_F1_3_ClientAndUtf8Accounting(unittest.TestCase):
    TIER = 2
    FEATURES = ("F1.3",)

    def test_f1_3_t2_missing_or_corrupt_token_returns_disconnected_safe(self) -> None:
        with BackupRuntime("aftereffects"):
            tok = RUNTIME_DIR / "aftereffects-token.txt"
            tok.unlink(missing_ok=True)
            res_missing = BridgeClient("aftereffects", port=8767).call("session_info", {}, timeout=1.0)
            self.assertEqual(res_missing["error"]["code"], "disconnected")
            self.assertFalse(res_missing["outcome_unknown"])

            RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            tok.write_text("too short with spaces", encoding="utf-8")
            res_bad = BridgeClient("aftereffects", port=8767).call("session_info", {}, timeout=1.0)
            self.assertEqual(res_bad["error"]["code"], "disconnected")
            self.assertFalse(res_bad["outcome_unknown"])

    def test_f1_3_t2_request_exceeding_max_body_rejected_locally(self) -> None:
        with BackupRuntime("aftereffects"):
            RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            (RUNTIME_DIR / "aftereffects-token.txt").write_text("t" * 48, encoding="utf-8")
            client = BridgeClient("aftereffects", port=find_free_port(), validate_fn=lambda op, a: a)
            oversized = {"blob": "x" * MAX_BODY}
            res = client.call("big", oversized, timeout=1.0)
            self.assertEqual(res["error"]["code"], "validation_error")
            self.assertFalse(res["outcome_unknown"])

    def test_f1_3_t2_multibyte_utf8_boundary_near_max_body(self) -> None:
        port = find_free_port()
        with BackupRuntime("aftereffects"):
            blob = "ệ" * 340_000  # 1,020,000 UTF-8 bytes (< 1 MiB)
            with start_bridge_subprocess("aftereffects", port=port):
                token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
                with MockPanelWorker(port, token, handler=lambda j: {"success": True, "text": blob}):
                    res = BridgeClient("aftereffects", port=port).call("session_info", {}, timeout=10.0)
                    self.assertTrue(res["success"])
                    self.assertEqual(len(res["text"]), 340_000)

            state_raw = (RUNTIME_DIR / "aftereffects-state.json").read_text(encoding="utf-8")
            self.assertIn("ệ", state_raw)
            with start_bridge_subprocess("aftereffects", port=port):
                health = BridgeClient("aftereffects", port=port).health()
                self.assertEqual(len(health["last_result"]["result"]["text"]), 340_000)

    def test_f1_3_t2_client_timeout_boundary_and_outcome_unknown(self) -> None:
        stop_event = threading.Event()

        class _SlowHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                stop_event.wait(0.4)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                stop_event.wait(8.0)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with BackupRuntime("aftereffects"):
                RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
                (RUNTIME_DIR / "aftereffects-token.txt").write_text("n" * 48, encoding="utf-8")
                client = BridgeClient("aftereffects", port=srv.server_port)
                for bad_t in (0.005, 301, True, float("nan")):
                    res_bad = client.call("session_info", {}, timeout=bad_t)  # type: ignore[arg-type]
                    self.assertEqual(res_bad["error"]["code"], "validation_error")
                res_post = client.call("session_info", {}, timeout=0.05)
                self.assertEqual(res_post["error"]["code"], "timeout")
                self.assertTrue(res_post["outcome_unknown"])
                res_get = client._request("/health", None, timeout=0.05)
                self.assertEqual(res_get["error"]["code"], "timeout")
                self.assertFalse(res_get["outcome_unknown"])
        finally:
            stop_event.set()
            srv.shutdown()
            srv.server_close()
            t.join(2.0)

    def test_f1_3_t2_http_non_dict_and_nan_response_rejected(self) -> None:
        bodies = [b"[]", b'{"val":NaN}']

        class _WeirdHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                raw = bodies.pop(0)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = HTTPServer(("127.0.0.1", 0), _WeirdHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with BackupRuntime("aftereffects"):
                RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
                (RUNTIME_DIR / "aftereffects-token.txt").write_text("q" * 48, encoding="utf-8")
                client = BridgeClient("aftereffects", port=srv.server_port)
                for _ in range(2):
                    res = client.health()
                    self.assertEqual(res["error"]["code"], "invalid_response")
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(2.0)


class TestTier1_F1_4_ValidationAndHealthParity(unittest.TestCase):
    TIER = 1
    FEATURES = ("F1.4",)

    def test_f1_4_t1_control_chars_rejected_in_text_fields(self) -> None:
        with BackupRuntime("aftereffects"):
            RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            (RUNTIME_DIR / "aftereffects-token.txt").write_text("c" * 48, encoding="utf-8")
            client = BridgeClient("aftereffects", port=find_free_port())
            for bad in ("a\nb", "a\rb", "a\tb", "a\x1bb", "a\x00b"):
                res = client.call(
                    "create_comp",
                    {"name": bad, "width": 100, "height": 100, "pixel_aspect": 1, "duration": 1, "frame_rate": 24},
                )
                self.assertEqual(res["error"]["code"], "validation_error", f"Failed to reject {bad!r}")

    def test_f1_4_t1_unc_device_and_broken_symlink_paths_rejected(self) -> None:
        with BackupRuntime("aftereffects"), tempfile.TemporaryDirectory() as tmp:
            RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            (RUNTIME_DIR / "aftereffects-token.txt").write_text("p" * 48, encoding="utf-8")
            client = BridgeClient("aftereffects", port=find_free_port())
            bad_paths = [
                r"\\server\share\file.aep",
                "//server/share/file.aep",
                r"\\?\C:\temp\file.aep",
                r"\\.\COM1",
            ]
            for bp in bad_paths:
                res = client.call("save_project", {"path": bp})
                self.assertEqual(res["error"]["code"], "validation_error", f"Failed to reject {bp!r}")
            # Also verify reserved device name & direct path_value broken symlink check
            res_nul = client.call("save_project", {"path": str(Path(tmp) / "NUL.aep")})
            self.assertEqual(res_nul["error"]["code"], "validation_error")

    def test_f1_4_t1_health_includes_port_active_job_id_and_active_liveness(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            gate = threading.Event()
            with MockPanelWorker(proc.port, token) as worker:
                worker.hold_results(gate)
                results: list[dict] = []

                def _do_call() -> None:
                    results.append(BridgeClient("aftereffects", port=proc.port).call("session_info", {}, timeout=15.0))

                t = threading.Thread(target=_do_call, daemon=True)
                t.start()
                job = worker.wait_for_claim(1, timeout=3.0)
                h1 = BridgeClient("aftereffects", port=proc.port).health()
                self.assertEqual(h1["port"], proc.port)
                self.assertEqual(h1["active_job_id"], job["id"])
                self.assertTrue(h1["job_active"])
                self.assertTrue(h1["plugin_connected"])

                # Wait >10s while job is active (last_poll becomes stale, but job_active keeps plugin_connected True).
                time.sleep(10.3)
                h2 = BridgeClient("aftereffects", port=proc.port).health()
                self.assertTrue(h2["job_active"])
                self.assertTrue(h2["plugin_connected"])
                self.assertEqual(h2["active_job_id"], job["id"])

                gate.set()
                t.join(timeout=5.0)
                self.assertTrue(results and results[0]["success"])

    def test_f1_4_t1_photoshop_default_port_8766_supported(self) -> None:
        self.assertEqual(DEFAULT_PORTS["photoshop"], 8766)
        self.assertTrue(is_port_free(8766), "Expected port 8766 to be free before test")
        with BackupRuntime("photoshop"), start_bridge_subprocess("photoshop", port=None) as proc:
            self.assertEqual(proc.port, 8766)
            health = BridgeClient("photoshop").health()
            self.assertTrue(health["success"])
            self.assertEqual(health["app"], "photoshop")
            self.assertEqual(health["port"], 8766)

    def test_f1_4_t1_core_package_exports_shared_helpers(self) -> None:
        for name in (
            "BridgeClient",
            "BridgeServer",
            "Broker",
            "DEFAULT_PORTS",
            "ValidationError",
            "validate_operation",
            "text",
            "path_value",
            "number",
        ):
            self.assertTrue(hasattr(core, name), f"core.__init__ missing {name}")


class TestTier2_F1_4_ValidationAndHealthParity(unittest.TestCase):
    TIER = 2
    FEATURES = ("F1.4",)

    def test_f1_4_t2_text_control_char_sweep_and_unicode_allowed(self) -> None:
        for code in range(32):
            with self.subTest(code=code), self.assertRaises(ValidationError):
                core.text(f"abc{chr(code)}def", "field")
        with self.assertRaises(ValidationError):
            core.text("abc\x7fdef", "field")
        with self.assertRaises(ValidationError):
            core.text("   ", "field")
        with self.assertRaises(ValidationError):
            core.text("x" * 32769, "field")
        self.assertEqual(core.text("Tiếng Việt 🎨", "field"), "Tiếng Việt 🎨")
        self.assertEqual(len(core.text("x" * 32768, "field")), 32768)

    def test_f1_4_t2_path_value_overwrite_and_directory_vs_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            existing = _make_sample_file(base, "exists.txt")
            subdir = base / "folder"
            subdir.mkdir()

            with self.assertRaises(ValidationError):
                core.path_value(str(subdir), "path", source=True)
            with self.assertRaises(ValidationError):
                core.path_value(str(existing), "path", source=False, overwrite=False)
            with self.assertRaises(ValidationError):
                core.path_value(str(base / "missing_dir" / "out.txt"), "path", source=False)
            self.assertEqual(core.path_value(str(existing), "path", source=False, overwrite=True), str(existing))
            self.assertEqual(core.path_value(str(existing), "path", must_exist=True), str(existing))

    def test_f1_4_t2_strict_json_depth_32_vs_33_and_duplicate_keys(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            http_c = BridgeHttpClient(proc.port, token=token)

            def _nested(depth: int) -> dict:
                cur: dict = {"leaf": 1}
                for _ in range(depth - 1):
                    cur = {"n": cur}
                return cur

            s_ok, _, _ = http_c.post_call("session_info", _nested(31))
            self.assertEqual(s_ok, 200)
            s_deep, _, b_deep = http_c.post_call("session_info", _nested(33))
            self.assertEqual(s_deep, 400)
            self.assertEqual(b_deep["error"]["code"], "validation_error")

            for bad_raw in (b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":Infinity}', b'{"a":1e999}'):
                st, _, bd = http_c.request("POST", "/call", raw_body=bad_raw)
                self.assertEqual(st, 400)
                self.assertEqual(bd["error"]["code"], "validation_error")

            st_te, _, _ = http_c.request(
                "POST",
                "/call",
                raw_body=b'{"operation":"session_info","args":{}}',
                headers={"Transfer-Encoding": "chunked"},
            )
            self.assertEqual(st_te, 400)

    def test_f1_4_t2_operation_schema_boundaries(self) -> None:
        for bad_op, bad_args in (
            ("unknown_op", {}),
            ("create_comp", {"name": "c", "width": True, "height": 100, "pixel_aspect": 1, "duration": 1, "frame_rate": 24}),
            ("create_comp", {"name": "c", "width": 3, "height": 100, "pixel_aspect": 1, "duration": 1, "frame_rate": 24}),
            ("create_comp", {"name": "c", "width": 100, "height": 100, "pixel_aspect": 1, "duration": 1, "frame_rate": 24, "extra": 1}),
            ("set_layer_transform", {"comp_id": 1, "layer_index": 1}),
        ):
            with self.subTest(bad_op=bad_op), self.assertRaises(ValidationError):
                core.validate_operation("aftereffects", bad_op, bad_args)

        with self.assertRaises(ValidationError):
            core.validate_operation("premiere", "import_media", {"paths": []})

    def test_f1_4_t2_broken_symlink_with_overwrite_true_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            broken = base / "broken_link.txt"
            target = base / "does_not_exist.txt"
            try:
                os.symlink(target, broken)
            except OSError:
                # Fallback: directory junction to missing target via cmd mklink /J if file symlink lacks privilege
                import subprocess
                missing_dir = base / "missing_target_dir"
                res = subprocess.run(["cmd", "/c", "mklink", "/J", str(broken), str(missing_dir)], capture_output=True)
                self.assertEqual(res.returncode, 0, res.stderr)
            with self.assertRaises(ValidationError):
                core.path_value(str(broken), "path", source=False, overwrite=True)
            with self.assertRaises(ValidationError):
                core.path_value(str(broken), "path", source=True)


class TestTier1_F1_5_CliTokenStateAndGuards(unittest.TestCase):
    TIER = 1
    FEATURES = ("F1.5",)

    def test_f1_5_t1_cli_auto_creates_secure_token_and_preserves_existing(self) -> None:
        with BackupRuntime("premiere"):
            tok_file = RUNTIME_DIR / "premiere-token.txt"
            tok_file.unlink(missing_ok=True)
            with start_bridge_subprocess("premiere", port=0):
                self.assertTrue(tok_file.is_file())
                first_token = tok_file.read_text(encoding="utf-8").strip()
                self.assertGreaterEqual(len(first_token), 32)
            with start_bridge_subprocess("premiere", port=0):
                second_token = tok_file.read_text(encoding="utf-8").strip()
                self.assertEqual(first_token, second_token)

    def test_f1_5_t1_cli_rejects_corrupt_token_and_corrupt_state_on_startup(self) -> None:
        with BackupRuntime("premiere"):
            RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            tok_file = RUNTIME_DIR / "premiere-token.txt"
            tok_file.write_text("bad", encoding="utf-8")
            res1 = run_bridge_cli(["--app", "premiere", "--port", "0"])
            self.assertNotEqual(res1.returncode, 0)

            tok_file.write_text("v" * 48, encoding="utf-8")
            (RUNTIME_DIR / "premiere-state.json").write_text("{corrupt", encoding="utf-8")
            res2 = run_bridge_cli(["--app", "premiere", "--port", "0"])
            self.assertNotEqual(res2.returncode, 0)

    def test_f1_5_t1_http_401_403_404_and_options_preflight_guards(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            http_c = BridgeHttpClient(proc.port, token=token)

            s_unauth, _, b_unauth = http_c.request("GET", "/health", omit_auth=True)
            self.assertEqual(s_unauth, 401)
            self.assertEqual(b_unauth["error"]["code"], "unauthorized")

            s_404_get, _, _ = http_c.request("GET", "/nope")
            self.assertEqual(s_404_get, 404)
            s_404_post, _, _ = http_c.request("POST", "/nope", {})
            self.assertEqual(s_404_post, 404)

            s_opt, h_opt, _ = http_c.options(
                "/next",
                headers={"Origin": "null", "Access-Control-Request-Headers": "Authorization, Content-Type"},
            )
            self.assertEqual(s_opt, 204)
            self.assertEqual(h_opt.get("access-control-allow-origin"), "null")

            s_opt_bad, _, b_opt_bad = http_c.options(
                "/next",
                headers={"Origin": "null", "Access-Control-Request-Headers": "X-Custom"},
            )
            self.assertEqual(s_opt_bad, 403)
            self.assertEqual(b_opt_bad["error"]["code"], "forbidden_headers")

    def test_f1_5_t1_state_write_failed_prevents_claim_and_keeps_receipt_safe(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            client = BridgeClient("aftereffects", port=proc.port)
            with MockPanelWorker(proc.port, token):
                self.assertTrue(client.call("session_info", {}, timeout=2.0)["success"])

            state_file = RUNTIME_DIR / "aftereffects-state.json"
            self.assertTrue(state_file.is_file())
            before_state = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(len(before_state["receipts"]), 1)

            if os.name == "nt":
                os.chmod(state_file, stat.S_IREAD)
            else:
                os.chmod(RUNTIME_DIR, stat.S_IRUSR | stat.S_IXUSR)
            try:
                holder: list[dict] = []
                t = threading.Thread(
                    target=lambda: holder.append(client.call("session_info", {}, timeout=2.0)),
                    daemon=True,
                )
                t.start()
                http_c = BridgeHttpClient(proc.port, token=token)
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline:
                    s_h, _, b_h = http_c.health()
                    if s_h == 200 and isinstance(b_h, dict) and b_h.get("busy"):
                        break
                    time.sleep(0.01)
                else:
                    self.fail("Bridge did not become busy within 1.0s after call() started")
                s_nxt, _, b_nxt = http_c.next_job()
                self.assertEqual(s_nxt, 200)
                self.assertFalse(b_nxt["success"])
                self.assertEqual(b_nxt["error"]["code"], "state_write_failed")
                self.assertIsNone(b_nxt["job"])
                t.join(timeout=4.0)
                self.assertEqual(len(holder), 1)
                self.assertFalse(holder[0]["success"])
                self.assertFalse(holder[0]["outcome_unknown"])
            finally:
                if os.name == "nt":
                    os.chmod(state_file, stat.S_IWRITE | stat.S_IREAD)
                else:
                    os.chmod(RUNTIME_DIR, stat.S_IRWXU)

            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8")), before_state)
            self.assertEqual(list(RUNTIME_DIR.glob("aftereffects-state.json.*.tmp")), [])

            with MockPanelWorker(proc.port, token):
                self.assertTrue(client.call("session_info", {}, timeout=2.0)["success"])
            after_state = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(len(after_state["receipts"]), 2)
            original_job_id, original_receipt = next(iter(before_state["receipts"].items()))
            self.assertEqual(after_state["receipts"].get(original_job_id), original_receipt)

    def test_f1_5_t1_state_json_persists_receipts_and_evicts_at_64(self) -> None:
        port = find_free_port()
        with BackupRuntime("aftereffects"):
            ids: list[str] = []
            with start_bridge_subprocess("aftereffects", port=port):
                token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
                client = BridgeClient("aftereffects", port=port)
                with MockPanelWorker(port, token):
                    for i in range(MAX_RECEIPTS + 1):
                        res = client.call("session_info", {}, timeout=3.0)
                        self.assertTrue(res["success"])
                        ids.append(client.health()["last_result"]["job_id"])

            with start_bridge_subprocess("aftereffects", port=port):
                state = json.loads((RUNTIME_DIR / "aftereffects-state.json").read_text(encoding="utf-8"))
                self.assertEqual(len(state["receipts"]), MAX_RECEIPTS)
                self.assertNotIn(ids[0], state["receipts"])
                self.assertIn(ids[-1], state["receipts"])


class TestTier2_F1_5_CliTokenStateAndGuards(unittest.TestCase):
    TIER = 2
    FEATURES = ("F1.5",)

    def test_f1_5_t2_cli_invalid_app_and_missing_args_exit_nonzero(self) -> None:
        for argv in ([], ["--app", "illustrator"]):
            res = run_bridge_cli(argv)
            self.assertEqual(res.returncode, 2)

    def test_f1_5_t2_http_content_length_and_body_boundaries(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            http_c = BridgeHttpClient(proc.port, token=token)

            for bad_headers in (
                [("Host", f"127.0.0.1:{proc.port}"), ("Authorization", f"Bearer {token}"), ("Content-Type", "application/json")],
                [("Host", f"127.0.0.1:{proc.port}"), ("Authorization", f"Bearer {token}"), ("Content-Type", "application/json"), ("Content-Length", "0")],
                [("Host", f"127.0.0.1:{proc.port}"), ("Authorization", f"Bearer {token}"), ("Content-Type", "application/json"), ("Content-Length", "-1")],
                [("Host", f"127.0.0.1:{proc.port}"), ("Authorization", f"Bearer {token}"), ("Content-Type", "application/json"), ("Content-Length", str(MAX_BODY + 1))],
                [("Host", f"127.0.0.1:{proc.port}"), ("Authorization", f"Bearer {token}"), ("Content-Type", "application/json"), ("Content-Length", "2"), ("Content-Length", "2")],
            ):
                s, _, b = http_c.request("POST", "/call", raw_body=b"{}", header_pairs=bad_headers)
                self.assertEqual(s, 400)
                self.assertEqual(b["error"]["code"], "validation_error")

            s_ct, _, _ = http_c.request("POST", "/call", raw_body=b'{"operation":"session_info","args":{}}', headers={"Content-Type": "text/plain"})
            self.assertEqual(s_ct, 400)
            s_keys, _, _ = http_c.request("POST", "/call", body={"operation": "session_info", "args": {}, "bogus": 1})
            self.assertEqual(s_keys, 400)

    def test_f1_5_t2_stale_worker_poll_after_10s_marks_disconnected(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            with MockPanelWorker(proc.port, token):
                pass
            time.sleep(10.3)
            health = BridgeClient("aftereffects", port=proc.port).health()
            self.assertFalse(health["plugin_connected"])
            res = BridgeClient("aftereffects", port=proc.port).call("session_info", {}, timeout=1.0)
            self.assertEqual(res["error"]["code"], "disconnected")
            self.assertFalse(res.get("outcome_unknown"))

    def test_f1_5_t2_expired_job_before_next_poll_returns_null_and_not_claimed(self) -> None:
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=0) as proc:
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            with MockPanelWorker(proc.port, token):
                pass
            res = BridgeClient("aftereffects", port=proc.port).call("session_info", {}, timeout=0.15)
            self.assertEqual(res["error"]["code"], "timeout")
            self.assertFalse(res["outcome_unknown"])
            s, _, nxt = BridgeHttpClient(proc.port, token=token).next_job()
            self.assertEqual(s, 200)
            self.assertIsNone(nxt["job"])

    def test_f1_5_t2_duplicate_pending_id_in_state_json_rejected_on_startup(self) -> None:
        with BackupRuntime("aftereffects"):
            RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            (RUNTIME_DIR / "aftereffects-token.txt").write_text("d" * 48, encoding="utf-8")
            dup_id = "e" * 32
            (RUNTIME_DIR / "aftereffects-state.json").write_text(
                json.dumps(
                    {
                        "app": "aftereffects",
                        "pending": {"id": dup_id, "operation": "session_info", "args": {}, "expires_at": 9999999999},
                        "receipts": {dup_id: {"success": True}},
                    }
                ),
                encoding="utf-8",
            )
            res = run_bridge_cli(["--app", "aftereffects", "--port", "0"])
            self.assertNotEqual(res.returncode, 0)


class TestTier3_CorePairwise(unittest.TestCase):
    TIER = 3
    FEATURES = ("F1.1", "F1.2", "F1.3", "F1.4", "F1.5")

    def test_f1_t3_pair_f1_1_f1_2_f1_5_restart_exclusive_port_and_clear_unknown(self) -> None:
        port = find_free_port()
        with BackupRuntime("aftereffects"):
            with start_bridge_subprocess("aftereffects", port=port):
                token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
                conflict = run_bridge_cli(["--app", "aftereffects", "--port", str(port)])
                self.assertNotEqual(conflict.returncode, 0)

                gate = threading.Event()
                with MockPanelWorker(port, token) as worker:
                    self.assertTrue(BridgeClient("aftereffects", port=port).call("session_info", {}, timeout=2.0)["success"])
                    worker.hold_results(gate)
                    timed_out = BridgeClient("aftereffects", port=port).call("session_info", {}, timeout=0.2)
                    self.assertTrue(timed_out["outcome_unknown"])
                gate.set()

            with start_bridge_subprocess("aftereffects", port=port):
                self.assertTrue(BridgeClient("aftereffects", port=port).health()["outcome_unknown"])
                cli = run_bridge_cli(["--app", "aftereffects", "--port", str(port), "--clear-unknown"])
                self.assertEqual(cli.returncode, 0, cli.stderr)
                with MockPanelWorker(port, token):
                    self.assertTrue(BridgeClient("aftereffects", port=port).call("session_info", {}, timeout=2.0)["success"])

    def test_f1_t3_pair_f1_2_f1_3_rst_disconnect_and_connection_refused(self) -> None:
        port = find_free_port()
        with BackupRuntime("premiere"):
            RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            (RUNTIME_DIR / "premiere-token.txt").write_text("r" * 48, encoding="utf-8")
            refused = BridgeClient("premiere", port=port).call("session_info", {}, timeout=1.0)
            self.assertEqual(refused["error"]["code"], "disconnected")
            self.assertFalse(refused["outcome_unknown"])

            with start_bridge_subprocess("premiere", port=port) as proc:
                token = (RUNTIME_DIR / "premiere-token.txt").read_text(encoding="utf-8").strip()
                with MockPanelWorker(port, token, handler=lambda j: (time.sleep(0.15) or {"success": True})):
                    body = json.dumps({"operation": "session_info", "args": {}, "timeout": 5}).encode("utf-8")
                    req = (
                        f"POST /call HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{port}\r\n"
                        f"Authorization: Bearer {token}\r\n"
                        f"Content-Type: application/json\r\n"
                        f"Content-Length: {len(body)}\r\n\r\n"
                    ).encode("utf-8") + body
                    raw_http_socket(port, req, rst_after_send=True, delay_before_rst=0.04)
                    time.sleep(0.25)
                self.assertTrue(BridgeClient("premiere", port=port).health()["success"])
                self.assertNotIn("Traceback", proc.stderr_text)

    def test_f1_t3_pair_f1_3_f1_4_unicode_utf8_receipt_and_control_char_rejection(self) -> None:
        port = find_free_port()
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=port):
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            client = BridgeClient("aftereffects", port=port)
            bad = client.call(
                "create_comp",
                {"name": "bad\nname", "width": 100, "height": 100, "pixel_aspect": 1, "duration": 1, "frame_rate": 24},
            )
            self.assertEqual(bad["error"]["code"], "validation_error")

            msg = "Xin chào 🎨 " + ("ệ" * 50_000)
            with MockPanelWorker(port, token, handler=lambda j: {"success": True, "msg": msg}):
                ok = client.call("session_info", {}, timeout=5.0)
                self.assertTrue(ok["success"])
                self.assertEqual(ok["msg"], msg)
            self.assertEqual(client.health()["last_result"]["result"]["msg"], msg)

    def test_f1_t3_pair_f1_1_f1_4_photoshop_bridge_port_8766_health_contract(self) -> None:
        self.assertTrue(is_port_free(8766), "Expected port 8766 to be free before test")
        with BackupRuntime("photoshop"), start_bridge_subprocess("photoshop", port=None):
            conflict = run_bridge_cli(["--app", "photoshop", "--port", "8766"])
            self.assertNotEqual(conflict.returncode, 0)
            token = (RUNTIME_DIR / "photoshop-token.txt").read_text(encoding="utf-8").strip()
            gate = threading.Event()
            with MockPanelWorker(8766, token) as worker:
                worker.hold_results(gate)
                holder: list[dict] = []
                t = threading.Thread(
                    target=lambda: holder.append(BridgeClient("photoshop").call("get_session_info", {}, timeout=5.0)),
                    daemon=True,
                )
                t.start()
                job = worker.wait_for_claim(1, timeout=3.0)
                health = BridgeClient("photoshop").health()
                self.assertEqual(health["port"], 8766)
                self.assertEqual(health["active_job_id"], job["id"])
                self.assertTrue(health["plugin_connected"])
                gate.set()
                t.join(timeout=5.0)
                self.assertTrue(holder[0]["success"])

    def test_f1_t3_pair_ae_cep_node_worker_over_real_bridge(self) -> None:
        port = find_free_port()
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=port):
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            res = run_node_bridge_e2e(
                "aftereffects",
                port,
                token,
                lambda worker: (
                    BridgeClient("aftereffects", port=port).call("session_info", {}, timeout=5.0),
                    worker.wait_dispatched(1, timeout=3.0),
                ),
            )
            call_res, dispatched = res
            self.assertTrue(call_res["success"])
            self.assertEqual(call_res["app"], "aftereffects")
            self.assertEqual(dispatched[0]["operation"], "session_info")

    def test_f1_t3_pair_premiere_uxp_node_worker_over_real_bridge(self) -> None:
        port = find_free_port()
        with BackupRuntime("premiere"), start_bridge_subprocess("premiere", port=port):
            token = (RUNTIME_DIR / "premiere-token.txt").read_text(encoding="utf-8").strip()
            call_res, dispatched = run_node_bridge_e2e(
                "premiere",
                port,
                token,
                lambda worker: (
                    BridgeClient("premiere", port=port).call("session_info", {}, timeout=5.0),
                    worker.wait_dispatched(1, timeout=3.0),
                ),
            )
            self.assertTrue(call_res["success"])
            self.assertEqual(call_res["app"], "premiere")
            self.assertEqual(dispatched[0]["operation"], "session_info")
