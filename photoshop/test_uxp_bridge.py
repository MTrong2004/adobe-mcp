"""Tests for Photoshop UXP bridge (core/bridge.py integration, security, persistence, CLI, and uxp_tools client)."""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
PS_DIR = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(PS_DIR) not in sys.path:
    sys.path.insert(0, str(PS_DIR))

from core.client import BridgeClient
import photoshop.uxp_bridge as pkg_bridge
import photoshop.uxp_tools as pkg_tools
import uxp_bridge
from uxp_bridge import BridgeServer, Broker, Server, ValidationError, get_token, main, validate


def _post_raw(url: str, body: bytes, headers: dict[str, str], method: str = "POST"):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    return opener.open(req, timeout=5)


class BrokerTests(unittest.TestCase):
    def test_validation_existing_and_parity_operations(self):
        with tempfile.TemporaryDirectory() as tmp:
            existing_file = Path(tmp) / "input.psd"
            existing_file.write_bytes(b"psd")
            out_file = Path(tmp) / "out.jpg"
            missing_dir_file = Path(tmp) / "missing_dir" / "out.jpg"

            bad_cases = [
                ("execute", {}),
                ("update_layer", {"document_id": 1}),
                ("update_layer", {"document_id": 1, "layer_id": 2}),
                ("update_layer", {"document_id": 1, "layer_id": 2, "name": "   "}),
                ("update_layer", {"document_id": 1, "layer_id": 2, "name": "abc\x00def"}),
                ("update_layer", {"document_id": 1, "layer_id": 2, "opacity": float("nan")}),
                ("update_layer", {"document_id": 1, "layer_id": 2, "opacity": True}),
                ("update_layer", {"document_id": 1, "layer_id": 2, "blend_mode": "unknown_blend"}),
                ("document_info", {"document_id": True}),
                ("document_info", {"max_depth": 101}),
                ("session_info", {"x": 1}),
                ("activate_document", {}),
                ("open_document", {"file_path": str(Path(tmp) / "does_not_exist.psd")}),
                ("open_document", {"file_path": r"\\server\share\doc.psd"}),
                ("open_document", {"file_path": r"\\?\C:\temp\doc.psd"}),
                ("export_image", {"file_path": str(missing_dir_file)}),
                ("export_image", {"file_path": str(out_file), "region": [10, 10, 10, 20]}),
                ("export_image", {"file_path": str(Path(tmp) / "CON.jpg")}),
                ("export_image", {"file_path": f"{out_file}:ads"}),
                ("transform_layer", {"layer_id": 1, "scale_percent": 50, "width": 100}),
                ("transform_layer", {"layer_id": 1, "width": 0}),
                ("arrange_layer", {"layer_id": 1, "placement": "above"}),
                ("arrange_layer", {"layer_id": 1, "placement": "top", "target_layer_id": 2}),
                ("select", {"mode": "rect", "width": 0, "height": 10}),
                ("create_group", {"layer_ids": [1, 1]}),
                ("save_document", {"format": "jpg", "file_path": ""}),
            ]
            for op, args in bad_cases:
                with self.subTest(op=op, args=args), self.assertRaises(ValidationError):
                    validate(op, args)

            # Valid cases
            self.assertEqual(
                validate("update_layer", {"document_id": 1, "layer_id": 2, "visible": False, "opacity": 0, "blend_mode": "color"})["blend_mode"],
                "color",
            )
            self.assertEqual(validate("open_document", {"file_path": str(existing_file)})["file_path"], str(existing_file))
            out_file.write_bytes(b"existing")
            # Overwrite allowed on pre-prepared local output paths
            self.assertEqual(validate("export_image", {"file_path": str(out_file), "format": "jpg", "region": [0, 0, 10, 10]})["file_path"], str(out_file))
            validate("save_document", {"format": "psd", "file_path": ""})
            validate("create_text_layer", {"text": "Line 1\nLine 2", "size": 24})
            validate("arrange_layer", {"layer_id": 2, "placement": "below", "target_layer_id": 3})
            validate("select", {"mode": "ellipse", "x": 1, "y": 2, "width": 10, "height": 20, "feather": 2, "combine": "add"})
            validate("layer_mask", {"layer_id": 2, "action": "reveal_all"})
            validate("undo", {"steps": 2, "redo": True})

    def test_disconnected(self):
        res = Broker().call("session_info", {})
        self.assertFalse(res["success"])
        self.assertEqual(res["error"]["code"], "disconnected")

    def test_roundtrip_and_no_redelivery(self):
        b = Broker()
        b.next()
        before = time.time()
        with concurrent.futures.ThreadPoolExecutor() as pool:
            future = pool.submit(b.call, "session_info", {}, 2)
            deadline = time.monotonic() + 1
            job = None
            while job is None and time.monotonic() < deadline:
                job = b.next()["job"]
                if job is None:
                    threading.Event().wait(0.001)
            self.assertIsNotNone(job)
            # expires_at is Unix epoch seconds (float)
            self.assertIsInstance(job["expires_at"], float)
            self.assertGreater(job["expires_at"], before)
            self.assertLess(job["expires_at"], before + 10)
            self.assertIsNone(b.next()["job"])
            busy_res = b.call("session_info", {})
            self.assertFalse(busy_res["success"])
            self.assertEqual(busy_res["error"]["code"], "busy")
            payload = {"success": True, "version": "28"}
            ack = b.result(job["id"], payload)
            self.assertTrue(ack["success"])
            self.assertEqual(future.result()["version"], "28")
            # Idempotent identical retry
            self.assertTrue(b.result(job["id"], payload)["success"])
            # Conflicting result rejected
            conflict = b.result(job["id"], {"success": True, "version": "29"})
            self.assertFalse(conflict["success"])
            self.assertEqual(conflict["error"]["code"], "conflicting_result")
        self.assertFalse(b.health()["busy"])

    def test_undelivered_timeout_drops_job(self):
        b = Broker()
        b.next()
        res = b.call("session_info", {}, 0.01)
        self.assertFalse(res["success"])
        self.assertEqual(res["error"]["code"], "timeout")
        self.assertFalse(res["outcome_unknown"])
        self.assertIsNone(b.next()["job"])

    def test_delivered_timeout_blocks_until_late_result_and_active_liveness(self):
        b = Broker()
        b.next()
        with concurrent.futures.ThreadPoolExecutor() as pool:
            f = pool.submit(b.call, "session_info", {}, 0.05)
            job = None
            while job is None:
                job = b.next()["job"]
                if not job:
                    threading.Event().wait(0.001)
            # While job is active and not yet unknown, even stale last_poll keeps plugin_connected True
            with b.condition:
                b.last_poll = time.monotonic() - 20
            health_during = b.health()
            self.assertTrue(health_during["job_active"])
            self.assertTrue(health_during["plugin_connected"])
            res = f.result()
            self.assertTrue(res["outcome_unknown"])
            self.assertEqual(res["error"]["code"], "timeout")
        h = b.health()
        self.assertTrue(h["busy"])
        self.assertTrue(h["outcome_unknown"])
        self.assertEqual(h["active_job_id"], job["id"])
        self.assertIsNone(b.next()["job"])
        b.finish({"id": job["id"], "error": "Expired"})
        self.assertFalse(b.health()["busy"])

    def test_state_journal_restart_and_clear_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "photoshop-state.json"
            b1 = Broker(state_file)
            b1.next()
            with concurrent.futures.ThreadPoolExecutor() as pool:
                f = pool.submit(b1.call, "session_info", {}, 0.05)
                job = None
                while job is None:
                    job = b1.next()["job"]
                    if not job:
                        threading.Event().wait(0.001)
                self.assertTrue(f.result()["outcome_unknown"])

            # Restart from disk journal retains uncertain job
            b2 = Broker(state_file)
            h2 = b2.health()
            self.assertTrue(h2["busy"])
            self.assertTrue(h2["outcome_unknown"])
            self.assertEqual(h2["active_job_id"], job["id"])
            self.assertIsNone(b2.next()["job"])

            # Mismatched job_id refused
            mismatch = b2.clear_unknown("0" * 32)
            self.assertFalse(mismatch["success"])
            self.assertEqual(mismatch["error"]["code"], "job_mismatch")

            cleared = b2.clear_unknown(job["id"])
            self.assertTrue(cleared["success"])
            self.assertTrue(cleared["cleared"])
            self.assertFalse(b2.health()["busy"])

            # Late result for cleared job returns stale=True
            late = b2.result(job["id"], {"success": True, "version": "28"})
            self.assertTrue(late["success"])
            self.assertTrue(late["stale"])

    def test_token_precedence_and_creation(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runtime_tok = base / ".runtime" / "photoshop-token.txt"
            legacy_tok = base / "bridge-token.txt"
            env_secret = "e" * 40
            runtime_secret = "r" * 40
            legacy_secret = "l" * 40

            with patch.object(uxp_bridge, "RUNTIME_TOKEN_FILE", runtime_tok), patch.object(uxp_bridge, "TOKEN_FILE", legacy_tok):
                # 1. Missing both and create=False -> FileNotFoundError
                with patch.dict(os.environ, {}, clear=True):
                    with self.assertRaises(FileNotFoundError):
                        get_token(create=False)

                    # 2. Legacy bridge-token.txt exists -> preserved without creating .runtime token
                    legacy_tok.write_text(legacy_secret, encoding="utf-8")
                    self.assertEqual(get_token(create=True), legacy_secret)
                    self.assertFalse(runtime_tok.exists())

                    # 3. Runtime token takes precedence over legacy token
                    runtime_tok.parent.mkdir(parents=True, exist_ok=True)
                    runtime_tok.write_text(runtime_secret, encoding="utf-8")
                    self.assertEqual(get_token(create=False), runtime_secret)

                # 4. Env var overrides both
                with patch.dict(os.environ, {"PS_UXP_TOKEN": env_secret}, clear=True):
                    self.assertEqual(get_token(create=False), env_secret)

                # 5. Fresh create=True writes .runtime/photoshop-token.txt
                runtime_tok.unlink()
                legacy_tok.unlink()
                with patch.dict(os.environ, {}, clear=True):
                    created = get_token(create=True)
                    self.assertGreaterEqual(len(created), 32)
                    self.assertTrue(runtime_tok.exists())
                    self.assertFalse(legacy_tok.exists())

                    # Invalid short/whitespace token rejected
                    runtime_tok.write_text("short token\n", encoding="utf-8")
                    with self.assertRaises(ValidationError):
                        get_token(create=False)

    def test_http_auth_security_guards_and_strict_loads(self):
        token = "x" * 32
        server = Server(("127.0.0.1", 0), token)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            # 401 unauthorized
            with self.assertRaises(urllib.error.HTTPError) as e:
                opener.open(base + "/health")
            try:
                self.assertEqual(e.exception.code, 401)
                self.assertEqual(json.loads(e.exception.read())["error"]["code"], "unauthorized")
            finally:
                e.exception.close()

            # 403 forbidden_host
            with self.assertRaises(urllib.error.HTTPError) as e:
                _post_raw(base + "/health", None, {"Host": "evil.example:8766", "Authorization": f"Bearer {token}"}, method="GET")
            try:
                self.assertEqual(e.exception.code, 403)
                self.assertEqual(json.loads(e.exception.read())["error"]["code"], "forbidden_host")
            finally:
                e.exception.close()

            # 403 forbidden_origin
            with self.assertRaises(urllib.error.HTTPError) as e:
                _post_raw(base + "/health", None, {"Origin": "https://evil.example", "Authorization": f"Bearer {token}"}, method="GET")
            try:
                self.assertEqual(e.exception.code, 403)
                self.assertEqual(json.loads(e.exception.read())["error"]["code"], "forbidden_origin")
            finally:
                e.exception.close()

            # OPTIONS preflight: 204 for file:// on /health, 404 on /clear-unknown, 403 on disallowed header
            with _post_raw(base + "/health", None, {"Origin": "file://"}, method="OPTIONS") as resp:
                self.assertEqual(resp.status, 204)
            with self.assertRaises(urllib.error.HTTPError) as e:
                _post_raw(base + "/clear-unknown", None, {"Origin": "null"}, method="OPTIONS")
            try:
                self.assertEqual(e.exception.code, 404)
            finally:
                e.exception.close()
            with self.assertRaises(urllib.error.HTTPError) as e:
                _post_raw(base + "/health", None, {"Origin": "null", "Access-Control-Request-Headers": "X-Custom"}, method="OPTIONS")
            try:
                self.assertEqual(e.exception.code, 403)
            finally:
                e.exception.close()

            # Valid GET /health
            req = urllib.request.Request(base + "/health", headers={"Authorization": f"Bearer {token}"})
            with opener.open(req) as r:
                h = json.load(r)
                self.assertEqual(h["protocol"], 1)
                self.assertEqual(h["app"], "photoshop")

            # Bad JSON / strict_loads checks (missing Content-Type, array body, duplicate keys, NaN, 1e999)
            for body, ctype in [
                (b"{}", "text/plain"),
                (b"[]", "application/json"),
                (b'{"a":1,"a":2}', "application/json"),
                (b'{"operation":"session_info","args":{"x":NaN}}', "application/json"),
                (b'{"operation":"session_info","args":{"x":1e999}}', "application/json"),
            ]:
                with self.assertRaises(urllib.error.HTTPError) as e:
                    _post_raw(base + "/call", body, {"Authorization": f"Bearer {token}", "Content-Type": ctype})
                try:
                    self.assertEqual(e.exception.code, 400)
                    self.assertEqual(json.loads(e.exception.read())["error"]["code"], "validation_error")
                finally:
                    e.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_windows_port_exclusivity_and_cli_errors(self):
        self.assertFalse(BridgeServer.allow_reuse_address)
        token = "x" * 32
        s1 = BridgeServer(port=0, token=token)
        try:
            with self.assertRaises(OSError):
                BridgeServer(port=s1.server_port, token=token)
            with patch.dict(os.environ, {"PS_UXP_TOKEN": token}), contextlib.redirect_stderr(io.StringIO()) as err:
                code = main(["--port", str(s1.server_port)])
            self.assertEqual(code, 2)
            self.assertNotIn(token, err.getvalue())
        finally:
            s1.server_close()

    def test_cli_clear_unknown_online_and_offline(self):
        token = "y" * 32
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "photoshop-state.json"
            # Offline clear via CLI fallback when bridge is not listening
            b = Broker(state_file)
            b.next()
            with concurrent.futures.ThreadPoolExecutor() as pool:
                f = pool.submit(b.call, "session_info", {}, 0.05)
                job = None
                while job is None:
                    job = b.next()["job"]
                self.assertTrue(f.result()["outcome_unknown"])

            # Find unused loopback port
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                free_port = sock.getsockname()[1]

            with (
                patch.dict(os.environ, {"PS_UXP_TOKEN": token}),
                patch.object(uxp_bridge, "STATE_FILE", state_file),
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                rc = main(["--clear-unknown", "--port", str(free_port), "--job-id", job["id"]])
            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertTrue(payload["cleared"])
            self.assertEqual(payload["job_id"], job["id"])

            # Online clear via authenticated POST /clear-unknown
            srv = BridgeServer(port=0, token=token, state_path=None)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                srv.broker.next()
                with concurrent.futures.ThreadPoolExecutor() as pool:
                    f = pool.submit(srv.broker.call, "session_info", {}, 0.05)
                    j2 = None
                    while j2 is None:
                        j2 = srv.broker.next()["job"]
                    self.assertTrue(f.result()["outcome_unknown"])
                with patch.dict(os.environ, {"PS_UXP_TOKEN": token}), contextlib.redirect_stdout(io.StringIO()) as out:
                    rc2 = main(["--clear-unknown", "--port", str(srv.server_port), "--job-id", j2["id"]])
                self.assertEqual(rc2, 0)
                self.assertTrue(json.loads(out.getvalue())["cleared"])
            finally:
                srv.shutdown()
                srv.server_close()
                t.join()

    def test_uxp_tools_bridge_client_integration(self):
        self.assertEqual(pkg_bridge.DEFAULT_PORT, 8766)
        self.assertEqual(pkg_tools.APP, "photoshop")

        token = "z" * 32
        srv = BridgeServer(port=0, token=token, state_path=None)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with patch.dict(os.environ, {"PS_UXP_TOKEN": token}):
                test_client = BridgeClient(
                    "photoshop",
                    port=srv.server_port,
                    token_paths=(uxp_bridge.RUNTIME_TOKEN_FILE, uxp_bridge.TOKEN_FILE),
                    env_var="PS_UXP_TOKEN",
                    validate_fn=validate,
                )
                with patch.object(pkg_tools, "client", test_client):
                    # Validation error -> structured outcome_unknown=False
                    bad = asyncio.run(pkg_tools.call("update_layer", {"document_id": 1}))
                    self.assertFalse(bad["success"])
                    self.assertEqual(bad["error"]["code"], "validation_error")
                    self.assertFalse(bad["outcome_unknown"])

                    # Poll and claim job, let timeout happen with custom short timeout -> outcome_unknown=True
                    srv.broker.next()
                    def responder():
                        deadline = time.monotonic() + 1
                        job = None
                        while job is None and time.monotonic() < deadline:
                            job = srv.broker.next()["job"]
                            time.sleep(0.005)
                        if job:
                            time.sleep(0.15)
                            srv.broker.result(job["id"], {"success": True, "version": "28"})

                    worker = threading.Thread(target=responder, daemon=True)
                    worker.start()
                    timed_out = asyncio.run(pkg_tools.call("session_info", {}, timeout=0.05))
                    worker.join()
                    self.assertFalse(timed_out["success"])
                    self.assertEqual(timed_out["error"]["code"], "timeout")
                    self.assertTrue(timed_out["outcome_unknown"])
        finally:
            srv.shutdown()
            srv.server_close()
            t.join()

        # ConnectionRefusedError -> outcome_unknown=False
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            closed_port = sock.getsockname()[1]
        with patch.dict(os.environ, {"PS_UXP_TOKEN": token}):
            closed_client = BridgeClient("photoshop", port=closed_port, env_var="PS_UXP_TOKEN", validate_fn=validate)
            with patch.object(pkg_tools, "client", closed_client):
                res = asyncio.run(pkg_tools.call("session_info", {}))
        self.assertFalse(res["success"])
        self.assertEqual(res["error"]["code"], "disconnected")
        self.assertFalse(res["outcome_unknown"])


if __name__ == "__main__":
    unittest.main()
