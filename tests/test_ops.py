"""Operational contracts independent of an installed Adobe app."""
import ast
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("adobe_ops", ROOT / "scripts" / "adobe.py")
ops = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ops)
smoke_spec = importlib.util.spec_from_file_location("mcp_smoke_ops", ROOT / "scripts" / "mcp_smoke.py")
smoke = importlib.util.module_from_spec(smoke_spec)
smoke_spec.loader.exec_module(smoke)


class OperationalTests(unittest.TestCase):
    def test_premiere_discovery_selects_highest_installed_version(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            older = root / "Adobe Premiere Pro 2026"
            newer = root / "Adobe Premiere Pro 2027"
            unrelated = root / "Adobe Premiere Pro Beta"
            for folder in (older, newer, unrelated):
                folder.mkdir()
                (folder / "Adobe Premiere Pro.exe").touch()
            self.assertEqual(ops.find_premiere_executable([str(older), str(newer), str(unrelated)]), newer / "Adobe Premiere Pro.exe")

    def test_premiere_discovery_returns_none_without_an_installed_executable(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / "Adobe Premiere Pro 2027"
            missing.mkdir()
            self.assertIsNone(ops.find_premiere_executable([str(missing)]))

    def test_photoshop_live_requires_actual_session_contract_and_safe_version(self):
        valid = {"success": True, "is_running": True, "version": "28.0.0", "documents": [{"name": "DO_NOT_PRINT"}]}
        self.assertEqual(smoke.photoshop_live_version(valid), "28.0.0")
        for bad in ({}, {**valid, "success": False}, {**valid, "is_running": False}, {**valid, "version": "28.0 DO_NOT_PRINT"}, {**valid, "version": None}):
            with self.subTest(bad=bad), self.assertRaises(smoke.LiveSmokeFailure) as caught:
                smoke.photoshop_live_version(bad)
            self.assertNotIn("DO_NOT_PRINT", str(caught.exception))
        with self.assertRaises(smoke.LiveSmokeFailure):
            smoke.photoshop_live_version(valid, is_error=True)

    def test_only_owned_live_failures_unwrap_from_sdk_exception_groups(self):
        safe = smoke.LiveSmokeFailure("LIVE FAIL photoshop: invalid app version in session response")
        group = ExceptionGroup("DO_NOT_PRINT", [ValueError("DO_NOT_PRINT"), ExceptionGroup("private", [safe])])
        self.assertEqual(smoke.own_live_failure(group), str(safe))
        self.assertIsNone(smoke.own_live_failure(ExceptionGroup("private", [ValueError("LIVE FAIL photoshop: DO_NOT_PRINT")])))

    def test_config_runs_from_an_unrelated_directory_with_space(self):
        with tempfile.TemporaryDirectory(prefix="adobe cwd ") as unrelated:
            result = subprocess.run([sys.executable, str(ROOT / "scripts" / "adobe.py"), "config", "--app", "premiere"], cwd=unrelated, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(result.stdout)["mcpServers"]["adobe-premiere"]
        self.assertEqual(config["args"], ["run", "--script", str(ROOT / "premiere" / "server.py")])
        self.assertTrue(Path(config["args"][-1]).is_absolute())

    def test_installer_refuses_overwrite_then_backs_up(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source = base / "repo" / "aftereffects" / "cep"
            (source / "CSXS").mkdir(parents=True)
            (source / "CSXS" / "manifest.xml").write_text('<ExtensionManifest ExtensionBundleId="com.adobemcp.aftereffects"/>')
            (source / "panel.js").write_text("new")
            target = base / "appdata" / "Adobe" / "CEP" / "extensions" / "com.adobemcp.aftereffects"
            target.mkdir(parents=True)
            (target / "panel.js").write_text("old")
            with patch.object(ops, "ROOT", base / "repo"), patch.dict(os.environ, {"APPDATA": str(base / "appdata")}), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(ValueError, "already exists"):
                    ops.install_ae()
                ops.install_ae(force=True)
            self.assertEqual((target / "panel.js").read_text(), "new")
            backups = list(target.parent.glob("*.backup-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual((backups[0] / "panel.js").read_text(), "old")

    def test_installer_rejects_manifest_traversal(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "aftereffects" / "cep" / "CSXS"
            source.mkdir(parents=True)
            (source / "manifest.xml").write_text('<ExtensionManifest ExtensionBundleId="../outside"/>')
            with patch.object(ops, "ROOT", Path(temporary)):
                with self.assertRaisesRegex(ValueError, "unsafe"):
                    ops.install_ae()

    def test_health_output_whitelists_secrets(self):
        fake = {"success": True, "plugin_connected": False, "token": "DO_NOT_PRINT", "error": {"code": "DO_NOT_PRINT"}}
        with patch("core.client.BridgeClient.health", return_value=fake), patch.object(ops, "adobe_installs", return_value={}), patch.object(ops, "capability", return_value={"available": True}):
            report = ops.doctor_report()
        self.assertNotIn("DO_NOT_PRINT", json.dumps(report))
        self.assertFalse(report["bridges"]["premiere"]["plugin_connected"])
        fake["success"] = False
        with patch("core.client.BridgeClient.health", return_value=fake), patch.object(ops, "adobe_installs", return_value={}), patch.object(ops, "capability", return_value={}):
            report = ops.doctor_report()
        self.assertNotIn("DO_NOT_PRINT", json.dumps(report))
        self.assertEqual(report["bridges"]["premiere"]["error_code"], "unavailable")

    def test_doctor_real_authenticated_bridge(self):
        import threading
        from core.bridge import BridgeServer
        from core.client import BridgeClient
        server = BridgeServer("aftereffects", port=0, token="x" * 48)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        real_client = BridgeClient
        def local_client(app):
            return real_client(app, port=server.server_port)
        try:
            with patch("core.client.BridgeClient", side_effect=local_client), patch("core.client.load_token", return_value="x" * 48), patch.object(ops, "adobe_installs", return_value={}), patch.object(ops, "capability", return_value={}):
                report = ops.doctor_report()
            self.assertTrue(report["bridges"]["aftereffects"]["reachable"])
            self.assertFalse(report["bridges"]["aftereffects"]["plugin_connected"])
        finally:
            server.shutdown()
            server.server_close()
            worker.join(2)

    def test_debug_not_written_by_default(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "repo" / "aftereffects" / "cep" / "CSXS"
            source.mkdir(parents=True)
            (source / "manifest.xml").write_text('<ExtensionManifest ExtensionBundleId="com.adobemcp.aftereffects"/>')
            with patch.object(ops, "ROOT", Path(temporary) / "repo"), patch.dict(os.environ, {"APPDATA": str(Path(temporary) / "appdata")}), patch.dict(sys.modules, {"winreg": None}), contextlib.redirect_stdout(io.StringIO()):
                ops.install_ae()

    def test_photoshop_and_aftereffects_executable_discovery(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ps26 = root / "Adobe Photoshop 2026"
            ps27 = root / "Photoshop 2027"
            ae26 = root / "Adobe After Effects 2026" / "Support Files"
            ae28 = root / "After Effects 2028" / "Support Files"
            for folder, exe in ((ps26, "Photoshop.exe"), (ps27, "Photoshop.exe"), (ae26, "AfterFX.exe"), (ae28, "AfterFX.exe")):
                folder.mkdir(parents=True)
                (folder / exe).write_bytes(b"MZ")
            self.assertEqual(ops.find_photoshop_executable([str(ps26), str(ps27)]), ps27 / "Photoshop.exe")
            self.assertEqual(
                ops.find_aftereffects_executable([str(ae26.parent), str(ae28.parent)]),
                ae28 / "AfterFX.exe",
            )

    def test_doctor_reports_photoshop_bridge_8766_and_ae_cep_sync(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            repo = base / "repo"
            cep = repo / "aftereffects" / "cep"
            (cep / "CSXS").mkdir(parents=True)
            (cep / "CSXS" / "manifest.xml").write_text(
                '<ExtensionManifest ExtensionBundleId="com.adobemcp.aftereffects">'
                '<ExecutionEnvironment><RequiredRuntimeList><RequiredRuntime Name="CSXS" Version="12.0"/></RequiredRuntimeList></ExecutionEnvironment>'
                '</ExtensionManifest>',
                encoding="utf-8",
            )
            (cep / "main.js").write_text("console.log('ok');", encoding="utf-8")
            appdata = str(base / "appdata").upper()
            with patch.object(ops, "ROOT", repo), patch.dict(os.environ, {"APPDATA": appdata}), patch("core.client.BridgeClient.health", return_value={"success": False, "error": {"code": "disconnected"}}), patch.object(ops, "adobe_installs", return_value={}), patch.object(ops, "capability", return_value={"available": True}):
                before = ops.doctor_report()
                self.assertIn("photoshop", before["bridges"])
                self.assertEqual(before["bridges"]["photoshop"]["port"], 8766)
                self.assertFalse(before["ae_cep"]["installed"])
                self.assertFalse(before["ae_cep"]["in_sync"])
                buf = io.StringIO()
                with patch.dict(sys.modules, {"winreg": None}), contextlib.redirect_stdout(buf):
                    ops.install_ae()
                self.assertIn("Window > Extensions > After Effects MCP", buf.getvalue())
                after = ops.doctor_report()
                self.assertTrue(after["ae_cep"]["installed"])
                self.assertTrue(after["ae_cep"]["in_sync"])
                self.assertEqual(after["ae_cep"]["csxs_key"], "CSXS.12")

    def test_run_tests_missing_suite_fails_and_skips_e2e(self):
        run_tests_spec = importlib.util.spec_from_file_location("run_tests_ops", ROOT / "scripts" / "run_tests.py")
        run_tests_mod = importlib.util.module_from_spec(run_tests_spec)
        run_tests_spec.loader.exec_module(run_tests_mod)
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            (repo / "tests" / "e2e").mkdir(parents=True)
            (repo / "tests" / "e2e" / "test_poison.py").write_text("raise AssertionError('must not run')", encoding="utf-8")
            with patch.object(run_tests_mod, "ROOT", repo), patch.object(sys, "argv", ["run_tests.py", "--skip-protocol"]), patch("subprocess.run") as mock_run, contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                rc = run_tests_mod.main()
            self.assertEqual(rc, 1)
            mock_run.assert_not_called()


class CliHardeningAndBridgeTests(unittest.TestCase):
    @staticmethod
    def _unused_loopback_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    @staticmethod
    def _start_mock_plugin(server, token: str, responder):
        stop = threading.Event()
        ready = threading.Event()
        opener = build_opener(ProxyHandler({}))
        base = f"http://127.0.0.1:{server.server_port}"
        headers = {"Authorization": f"Bearer {token}"}

        def loop():
            while not stop.is_set():
                try:
                    req = Request(f"{base}/next", headers=headers)
                    with opener.open(req, timeout=1) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    ready.set()
                    job = data.get("job")
                    if job:
                        payload = json.dumps({"id": job["id"], "result": responder(job)}).encode("utf-8")
                        post = Request(
                            f"{base}/result",
                            data=payload,
                            headers={**headers, "Content-Type": "application/json"},
                        )
                        with opener.open(post, timeout=2) as _:
                            pass
                    else:
                        stop.wait(0.02)
                except OSError:
                    if stop.is_set():
                        break
                    stop.wait(0.02)

        thread = threading.Thread(target=loop, daemon=True)
        thread.start()
        return stop, thread, ready

    def test_ensure_utf8_stdio_reconfigures_and_ignores_non_reconfigurable(self):
        out_raw = io.BytesIO()
        err_raw = io.BytesIO()
        out_wrap = io.TextIOWrapper(out_raw, encoding="cp1252", errors="strict")
        err_wrap = io.TextIOWrapper(err_raw, encoding="cp1252", errors="strict")
        with patch.object(sys, "stdout", out_wrap), patch.object(sys, "stderr", err_wrap):
            ops._ensure_utf8_stdio()
            self.assertEqual(out_wrap.encoding.lower(), "utf-8")
            self.assertEqual(out_wrap.errors, "replace")
            self.assertEqual(err_wrap.encoding.lower(), "utf-8")
            self.assertEqual(err_wrap.errors, "replace")
            out_wrap.write("Tiếng Việt ✓\ud800")
            out_wrap.flush()
        self.assertIn("Tiếng Việt ✓".encode("utf-8"), out_raw.getvalue())

        class _ClosedStream:
            closed = True

            def reconfigure(self, **_kwargs):
                raise AssertionError("closed stream must not be reconfigured")

        class _FailingStream:
            closed = False

            def reconfigure(self, **_kwargs):
                raise ValueError("unsupported")

        with patch.object(sys, "stdout", io.StringIO()), patch.object(sys, "stderr", None):
            ops._ensure_utf8_stdio()
        with patch.object(sys, "stdout", _ClosedStream()), patch.object(sys, "stderr", _FailingStream()):
            ops._ensure_utf8_stdio()
        with patch.object(ops, "_ensure_utf8_stdio") as mock_utf8, contextlib.redirect_stdout(io.StringIO()):
            rc = ops.main(["config", "--app", "premiere", "--json"])
        self.assertEqual(rc, 0)
        mock_utf8.assert_called_once_with()

    def test_install_ae_panel_json_emits_single_json_without_raw_stdout(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source = base / "repo" / "aftereffects" / "cep"
            (source / "CSXS").mkdir(parents=True)
            (source / "CSXS" / "manifest.xml").write_text('<ExtensionManifest ExtensionBundleId="com.adobemcp.aftereffects"/>', encoding="utf-8")
            (source / "panel.js").write_text("v1", encoding="utf-8")
            appdata = base / "appdata"
            with patch.object(ops, "ROOT", base / "repo"), patch.dict(os.environ, {"APPDATA": str(appdata)}), patch.dict(sys.modules, {"winreg": None}):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = ops.main(["install-ae-panel", "--json"])
                self.assertEqual(rc, 0)
                raw = out.getvalue().strip()
                self.assertTrue(raw.startswith("{"), raw)
                payload = json.loads(raw)
                self.assertTrue(payload["success"])
                self.assertIsNone(payload["backup"])
                self.assertFalse(payload["player_debug_mode_enabled"])
                self.assertNotIn("Copied AE panel:", raw.splitlines()[0])

                # Conflict without --force returns exit 2 and valid JSON error.
                out_conflict = io.StringIO()
                with contextlib.redirect_stdout(out_conflict):
                    rc_conflict = ops.main(["install-ae-panel", "--json"])
                self.assertEqual(rc_conflict, 2)
                raw_conflict = out_conflict.getvalue().strip()
                self.assertTrue(raw_conflict.startswith("{"), raw_conflict)
                err_payload = json.loads(raw_conflict)
                self.assertFalse(err_payload["success"])
                self.assertEqual(err_payload["error"]["code"], "validation_error")

                # Replace with --force emits backup path in JSON only.
                (source / "panel.js").write_text("v2", encoding="utf-8")
                out_force = io.StringIO()
                with contextlib.redirect_stdout(out_force):
                    rc_force = ops.main(["install-ae-panel", "--force", "--json"])
                self.assertEqual(rc_force, 0)
                force_payload = json.loads(out_force.getvalue().strip())
                self.assertTrue(force_payload["success"])
                self.assertIsNotNone(force_payload["backup"])
                self.assertTrue(Path(force_payload["backup"]).is_dir())

    def test_test_subcommand_json_and_skip_protocol(self):
        ok_proc = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="RUN uv run suite1\nPASS aggregate (offline only; MCP protocol skipped)\n",
            stderr="",
        )
        with patch("subprocess.run", return_value=ok_proc) as mock_run:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = ops.main(["test", "--skip-protocol", "--json"])
        self.assertEqual(rc, 0)
        called_cmd = mock_run.call_args.args[0]
        self.assertIn("--skip-protocol", called_cmd)
        self.assertTrue(mock_run.call_args.kwargs["capture_output"])
        raw = out.getvalue().strip()
        self.assertTrue(raw.startswith("{"), raw)
        payload = json.loads(raw)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["returncode"], 0)
        self.assertTrue(payload["skip_protocol"])
        self.assertEqual(payload["commands"], ["uv run suite1"])
        self.assertEqual(payload["missing"], [])
        self.assertEqual(payload["summary"], "PASS aggregate (offline only; MCP protocol skipped)")

        fail_proc = subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout="RUN uv run suite1\nFAIL aggregate\n",
            stderr="FAIL tests: required Python unit suite missing\n",
        )
        with patch("subprocess.run", return_value=fail_proc):
            out_fail = io.StringIO()
            with contextlib.redirect_stdout(out_fail):
                rc_fail = ops.main(["test", "--json"])
        self.assertEqual(rc_fail, 1)
        fail_payload = json.loads(out_fail.getvalue().strip())
        self.assertFalse(fail_payload["success"])
        self.assertEqual(fail_payload["returncode"], 1)
        self.assertEqual(fail_payload["missing"], ["tests: required Python unit suite missing"])
        self.assertEqual(fail_payload["summary"], "FAIL aggregate")

    def test_call_validates_per_app_and_never_imports_photoshop_com(self):
        import core.bridge as core_bridge
        from aftereffects.validation import validate_ae_operation
        from photoshop.uxp_bridge import TOKEN_ENV, validate as uxp_validate

        token = "t" * 48
        cases = (
            ("aftereffects", "aftereffects", validate_ae_operation, "list_output_templates", "{}", "unknown_ae_op"),
            ("premiere", "premiere", None, "session_info", "{}", "execute_js"),
            ("photoshop-uxp", "photoshop", uxp_validate, "selection_info", "{}", "delete_layer"),
        )
        for cli_app, bridge_app, vfn, good_op, good_args, bad_op in cases:
            with self.subTest(app=cli_app), tempfile.TemporaryDirectory() as temporary:
                tmp = Path(temporary)
                (tmp / ".runtime").mkdir(parents=True)
                (tmp / ".runtime" / f"{bridge_app}-token.txt").write_text(token, encoding="utf-8")
                server = core_bridge.BridgeServer(bridge_app, port=0, token=token, state_path=None, validate_fn=vfn)
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                mode = {"fail": False}

                def responder(job):
                    if mode["fail"]:
                        return {"success": False, "error": {"code": "host_error", "message": "boom"}}
                    return {"success": True, "echo_op": job["operation"], "echo_args": job["args"]}

                stop, plugin_thread, ready = self._start_mock_plugin(server, token, responder)
                try:
                    self.assertTrue(ready.wait(5), "Mock plugin did not complete its first poll")
                    env_patch = {TOKEN_ENV: token} if cli_app == "photoshop-uxp" else {}
                    with patch.object(ops, "ROOT", tmp), patch.object(core_bridge, "ROOT", tmp), patch.dict(os.environ, env_patch):
                        out_ok = io.StringIO()
                        with contextlib.redirect_stdout(out_ok):
                            rc_ok = ops.main(["call", cli_app, good_op, "--args-json", good_args, "--timeout", "5", "--port", str(server.server_port), "--json"])
                        self.assertEqual(rc_ok, 0, out_ok.getvalue())
                        ok_payload = json.loads(out_ok.getvalue().strip())
                        self.assertTrue(ok_payload["success"])
                        self.assertEqual(ok_payload["echo_op"], good_op)

                        # App-specific validation rejects invalid op/missing required args locally (exit 1).
                        out_bad = io.StringIO()
                        with contextlib.redirect_stdout(out_bad):
                            rc_bad = ops.main(["call", cli_app, bad_op, "--args-json", "{}", "--port", str(server.server_port), "--json"])
                        self.assertEqual(rc_bad, 1)
                        bad_payload = json.loads(out_bad.getvalue().strip())
                        self.assertFalse(bad_payload["success"])
                        self.assertEqual(bad_payload["error"]["code"], "validation_error")
                        self.assertFalse(bad_payload["outcome_unknown"])

                        # Bridge host failure returns exit 1 with clean JSON.
                        mode["fail"] = True
                        out_host = io.StringIO()
                        with contextlib.redirect_stdout(out_host):
                            rc_host = ops.main(["call", cli_app, good_op, "--timeout", "5", "--port", str(server.server_port), "--json"])
                        self.assertEqual(rc_host, 1)
                        host_payload = json.loads(out_host.getvalue().strip())
                        self.assertFalse(host_payload["success"])
                        self.assertEqual(host_payload["error"]["code"], "host_error")
                finally:
                    stop.set()
                    plugin_thread.join(2)
                    server.shutdown()
                    server.server_close()
                    worker.join(2)

        self.assertNotIn("photoshop.server", sys.modules)
        self.assertNotIn("comtypes", sys.modules)

    def test_call_args_json_error_handling_and_timeout_bounds(self):
        bad_args_cases = ("{bad", "[]", "123", "null", '{"a": NaN}', '{"a": 1, "a": 2}')
        with patch("core.client.BridgeClient.call") as mock_call:
            for bad_args in bad_args_cases:
                with self.subTest(args_json=bad_args):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        rc = ops.main(["call", "premiere", "session_info", "--args-json", bad_args, "--json"])
                    self.assertEqual(rc, 2)
                    raw = out.getvalue().strip()
                    self.assertTrue(raw.startswith("{"), raw)
                    payload = json.loads(raw)
                    self.assertFalse(payload["success"])
                    self.assertEqual(payload["error"]["code"], "validation_error")
            for bad_timeout in ("0", "-1", "301", "nan", "inf"):
                with self.subTest(timeout=bad_timeout):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        rc = ops.main(["call", "premiere", "session_info", "--timeout", bad_timeout, "--json"])
                    self.assertEqual(rc, 2)
                    payload = json.loads(out.getvalue().strip())
                    self.assertFalse(payload["success"])
                    self.assertEqual(payload["error"]["code"], "validation_error")
            out_port = io.StringIO()
            with contextlib.redirect_stdout(out_port):
                rc_port = ops.main(["call", "premiere", "session_info", "--port", "0", "--json"])
            self.assertEqual(rc_port, 2)
            self.assertFalse(json.loads(out_port.getvalue().strip())["success"])
        mock_call.assert_not_called()

    def test_clear_unknown_online_offline_and_fail_closed(self):
        import core.bridge as core_bridge
        import photoshop.uxp_bridge as uxp_bridge

        token = "c" * 48
        # 1) Online BridgeServer clear-unknown + job_mismatch
        with tempfile.TemporaryDirectory() as temporary:
            tmp = Path(temporary)
            (tmp / ".runtime").mkdir(parents=True)
            (tmp / ".runtime" / "aftereffects-token.txt").write_text(token, encoding="utf-8")
            server = core_bridge.BridgeServer("aftereffects", port=0, token=token, state_path=None)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                server.broker.active = {
                    "id": "job-online-1",
                    "operation": "session_info",
                    "args": {},
                    "claimed": True,
                    "unknown": True,
                }
                with patch.object(ops, "ROOT", tmp), patch.object(core_bridge, "ROOT", tmp):
                    out_mismatch = io.StringIO()
                    with contextlib.redirect_stdout(out_mismatch):
                        rc_mismatch = ops.main(["clear-unknown", "--app", "aftereffects", "--job-id", "wrong-id", "--port", str(server.server_port), "--json"])
                    self.assertEqual(rc_mismatch, 1)
                    self.assertEqual(json.loads(out_mismatch.getvalue())["error"]["code"], "job_mismatch")

                    out_ok = io.StringIO()
                    with contextlib.redirect_stdout(out_ok):
                        rc_ok = ops.main(["clear-unknown", "--app", "aftereffects", "--job-id", "job-online-1", "--port", str(server.server_port), "--json"])
                    self.assertEqual(rc_ok, 0)
                    payload = json.loads(out_ok.getvalue())
                    self.assertTrue(payload["success"])
                    self.assertTrue(payload["cleared"])
                    self.assertFalse(server.broker.health()["busy"])
            finally:
                server.shutdown()
                server.server_close()
                worker.join(2)

        # 2) Offline Broker fallback across all 3 apps (photoshop-uxp uses photoshop-state.json)
        closed_port = self._unused_loopback_port()
        pending_id = "a" * 32
        receipt_id = "b" * 32
        for cli_app, bridge_app, op_name in (
            ("aftereffects", "aftereffects", "session_info"),
            ("premiere", "premiere", "session_info"),
            ("photoshop-uxp", "photoshop", "selection_info"),
        ):
            with self.subTest(app=cli_app), tempfile.TemporaryDirectory() as temporary:
                tmp = Path(temporary)
                runtime_dir = tmp / ".runtime"
                runtime_dir.mkdir(parents=True)
                (runtime_dir / f"{bridge_app}-token.txt").write_text(token, encoding="utf-8")
                state_file = runtime_dir / f"{bridge_app}-state.json"
                state_file.write_text(
                    json.dumps({
                        "app": bridge_app,
                        "pending": {"id": pending_id, "operation": op_name, "args": {}, "expires_at": 1},
                        "receipts": {receipt_id: {"success": True}},
                    }),
                    encoding="utf-8",
                )
                env_patch = {uxp_bridge.TOKEN_ENV: token} if cli_app == "photoshop-uxp" else {}
                with patch.object(ops, "ROOT", tmp), patch.object(core_bridge, "ROOT", tmp), patch.dict(os.environ, env_patch):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        rc = ops.main(["clear-unknown", "--app", cli_app, "--job-id", pending_id, "--port", str(closed_port), "--json"])
                self.assertEqual(rc, 0, out.getvalue())
                payload = json.loads(out.getvalue())
                self.assertTrue(payload["success"])
                self.assertTrue(payload["cleared"])
                updated = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertIsNone(updated["pending"])
                self.assertEqual(len(updated["receipts"]), 1)
                self.assertFalse((runtime_dir / "photoshop-uxp-state.json").exists())

        # 3) Fail-closed on unauthorized (must NOT fall back to Broker or clear state) & missing token -> exit 2
        with tempfile.TemporaryDirectory() as temporary:
            tmp = Path(temporary)
            runtime_dir = tmp / ".runtime"
            runtime_dir.mkdir(parents=True)
            (runtime_dir / "premiere-token.txt").write_text(token, encoding="utf-8")
            state_file = runtime_dir / "premiere-state.json"
            state_file.write_text(
                json.dumps({"app": "premiere", "pending": {"id": pending_id, "operation": "session_info", "args": {}, "expires_at": 1}, "receipts": {}}),
                encoding="utf-8",
            )
            unauth = {"success": False, "error": {"code": "unauthorized", "message": "bad token"}, "outcome_unknown": False}
            with patch.object(ops, "ROOT", tmp), patch.object(core_bridge, "ROOT", tmp), patch("core.client.BridgeClient.clear_unknown", return_value=unauth):
                out_unauth = io.StringIO()
                with contextlib.redirect_stdout(out_unauth):
                    rc_unauth = ops.main(["clear-unknown", "--app", "premiere", "--json"])
            self.assertEqual(rc_unauth, 1)
            self.assertEqual(json.loads(out_unauth.getvalue())["error"]["code"], "unauthorized")
            self.assertIsNotNone(json.loads(state_file.read_text(encoding="utf-8"))["pending"])

            # Missing token exits 2 with clean JSON
            (runtime_dir / "premiere-token.txt").unlink()
            with patch.object(ops, "ROOT", tmp), patch.object(core_bridge, "ROOT", tmp):
                out_missing = io.StringIO()
                with contextlib.redirect_stdout(out_missing):
                    rc_missing = ops.main(["clear-unknown", "--app", "premiere", "--json"])
            self.assertEqual(rc_missing, 2)
            self.assertFalse(json.loads(out_missing.getvalue())["success"])

    def test_adobe_cli_stdlib_only_and_cwd_independence_with_space(self):
        tree = ast.parse((ROOT / "scripts" / "adobe.py").read_text(encoding="utf-8"))
        allowed_roots = set(sys.stdlib_module_names) | {"core", "aftereffects", "photoshop"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual(alias.name, "comtypes")
                    self.assertNotEqual(alias.name, "photoshop.server")
                    self.assertIn(alias.name.split(".")[0], allowed_roots)
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotEqual(node.module, "comtypes")
                self.assertNotEqual(node.module, "photoshop.server")
                self.assertIn(node.module.split(".")[0], allowed_roots)

        with tempfile.TemporaryDirectory(prefix="adobe cwd ") as unrelated:
            for args, expected_rc in (
                (["config", "--app", "premiere", "--json"], 0),
                (["call", "aftereffects", "unknown_op", "--args-json", "{}", "--json"], 1),
                (["call", "photoshop-uxp", "unknown_op", "--args-json", "{}", "--json"], 1),
                (["clear-unknown", "--app", "premiere", "--job-id", "   ", "--json"], 2),
            ):
                with self.subTest(args=args):
                    proc = subprocess.run(
                        [sys.executable, "-I", str(ROOT / "scripts" / "adobe.py"), *args],
                        cwd=unrelated,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                    )
                    self.assertEqual(proc.returncode, expected_rc, proc.stderr)
                    raw = proc.stdout.strip()
                    self.assertTrue(raw.startswith("{"), raw)
                    json.loads(raw)


if __name__ == "__main__":
    unittest.main()
