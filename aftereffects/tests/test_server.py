"""Run: uv run --with mcp==1.30.0 python -m unittest discover -s aftereffects/tests."""
import importlib.util
import json
import math
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pydantic import ValidationError

spec = importlib.util.spec_from_file_location("ae_server", Path(__file__).parents[1] / "server.py")
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

from aftereffects import bridge as ae_bridge
from aftereffects.validation import validate_ae_operation
from core.bridge import BridgeServer, ValidationError as BridgeValidationError
from core.client import BridgeClient

EXPECTED_TOOLS = {
    "aftereffects_health",
    "aftereffects_session_info",
    "aftereffects_project_info",
    "aftereffects_create_comp",
    "aftereffects_import_media",
    "aftereffects_add_layer",
    "aftereffects_set_layer_transform",
    "aftereffects_save_project",
    "aftereffects_render_comp",
    "aftereffects_export_frame",
    "aftereffects_get_comp_info",
    "aftereffects_add_text_layer",
    "aftereffects_add_solid_layer",
    "aftereffects_update_layer",
    "aftereffects_delete_layer",
    "aftereffects_set_keyframe",
    "aftereffects_set_expression",
    "aftereffects_add_effect",
    "aftereffects_list_output_templates",
    "aftereffects_undo",
}


class ServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_exact_allowlist_and_schemas(self):
        tools = {tool.name: tool for tool in await server.mcp.list_tools()}
        self.assertEqual(set(tools), EXPECTED_TOOLS)
        self.assertEqual(len(tools), 20)

        props = tools["aftereffects_add_layer"].inputSchema["properties"]
        self.assertEqual(props["comp_id"]["type"], "integer")
        self.assertEqual(props["comp_id"]["exclusiveMinimum"], 0)
        self.assertFalse(tools["aftereffects_save_project"].inputSchema["properties"]["overwrite"]["default"])

        ef_props = tools["aftereffects_export_frame"].inputSchema["properties"]
        self.assertEqual(ef_props["time_seconds"]["default"], 0.0)
        self.assertEqual(ef_props["overwrite"]["default"], False)
        self.assertIs(ef_props["return_image"]["default"], False)

        rc_props = tools["aftereffects_render_comp"].inputSchema["properties"]
        self.assertIs(rc_props["verify_media"]["default"], True)
        self.assertEqual(rc_props["max_wait_seconds"]["type"], "integer")
        self.assertEqual(rc_props["max_wait_seconds"]["default"], 300)
        self.assertEqual(rc_props["max_wait_seconds"]["minimum"], 1)
        self.assertEqual(rc_props["max_wait_seconds"]["maximum"], 14400)

        gci_props = tools["aftereffects_get_comp_info"].inputSchema["properties"]
        self.assertEqual(gci_props["include_effects"]["default"], True)
        self.assertEqual(gci_props["include_keyframes"]["default"], False)

        dl_props = tools["aftereffects_delete_layer"].inputSchema["properties"]
        self.assertEqual(dl_props["force"]["default"], False)

        se_props = tools["aftereffects_set_expression"].inputSchema["properties"]
        self.assertEqual(se_props["enabled"]["default"], True)

        undo_props = tools["aftereffects_undo"].inputSchema["properties"]
        self.assertEqual(undo_props["action"]["default"], "undo")
        self.assertEqual(undo_props["steps"]["default"], 1)
        self.assertEqual(undo_props["steps"]["minimum"], 1)
        self.assertEqual(undo_props["steps"]["maximum"], 50)

    async def test_bad_inputs_and_core_schemas_rejected_before_bridge(self):
        with tempfile.TemporaryDirectory() as tmp:
            png_path = str(Path(tmp) / "frame.png")
            jpg_path = str(Path(tmp) / "frame.jpg")
            with patch.object(server, "bridge") as bridge:
                for bad in [0, -1, True, "7", 1.5]:
                    with self.assertRaises(Exception):
                        await server.mcp.call_tool("aftereffects_add_layer", {"comp_id": bad, "item_id": 2})

                for bad in [math.nan, math.inf, -math.inf, True, False, 101]:
                    with self.assertRaises(Exception):
                        await server.mcp.call_tool("aftereffects_set_layer_transform", {"comp_id": 7, "layer_index": 1, "opacity": bad})

                for bad_text in ["", "   ", "bad\x00text", "bad\ntext", "bad\x7ftext"]:
                    with self.assertRaises(Exception):
                        await server.mcp.call_tool(
                            "aftereffects_create_comp",
                            {"name": bad_text, "width": 100, "height": 100, "pixel_aspect": 1.0, "duration": 1.0, "frame_rate": 25.0},
                        )

                for bad_path in [
                    "relative/path.png",
                    r"\\server\share\frame.png",
                    "//server/share/frame.png",
                    r"\\?\C:\frame.png",
                    r"\\.\NUL",
                    r"C:\frame.png:ads",
                    r"C:\CON\frame.png",
                    r"C:\tmp\NUL.png",
                    r"C:\tmp\COM1 .png",
                    jpg_path,
                ]:
                    with self.assertRaises(Exception):
                        await server.mcp.call_tool("aftereffects_export_frame", {"comp_id": 1, "output_path": bad_path})

                for bad_color in [[1.1, 0.0, 0.0], [-0.1, 0.0, 0.0], [1.0, 0.0], [True, 0.0, 0.0]]:
                    with self.assertRaises(Exception):
                        await server.mcp.call_tool(
                            "aftereffects_add_solid_layer",
                            {"comp_id": 1, "name": "Solid", "color": bad_color},
                        )

                for bad_steps in [0, -1, 51, True, 1.5]:
                    with self.assertRaises(Exception):
                        await server.mcp.call_tool("aftereffects_undo", {"action": "undo", "steps": bad_steps})

                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "aftereffects_export_frame",
                        {"comp_id": 1, "output_path": png_path, "time_seconds": True},
                    )
                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "aftereffects_set_expression",
                        {"comp_id": 1, "layer_index": 1, "property_path": ["ADBE Transform Group", "ADBE Opacity"], "expression": "100\x00"},
                    )
                for bad_bool in (0, 1, "true", "false"):
                    with self.assertRaises(Exception):
                        await server.mcp.call_tool(
                            "aftereffects_render_comp",
                            {"comp_id": 1, "output_path": str(Path(tmp) / "out.mp4"), "verify_media": bad_bool},
                        )
                    with self.assertRaises(Exception):
                        await server.mcp.call_tool(
                            "aftereffects_export_frame",
                            {"comp_id": 1, "output_path": png_path, "return_image": bad_bool},
                        )
                for bad_wait in (0, -1, 14401, True, False, 1.5, "600"):
                    with self.assertRaises(Exception):
                        await server.mcp.call_tool(
                            "aftereffects_render_comp",
                            {"comp_id": 1, "output_path": str(Path(tmp) / "out.mp4"), "max_wait_seconds": bad_wait},
                        )
                bridge.call.assert_not_called()
                bridge.call_long.assert_not_called()

    def test_validate_ae_operation_and_bridge_client_local_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            png_path = str(Path(tmp) / "out.png")
            jpg_path = str(Path(tmp) / "out.jpg")

            # Valid R1 and R2 payloads
            self.assertEqual(validate_ae_operation("session_info", {}), {})
            validated = validate_ae_operation("export_frame", {"comp_id": 7, "output_path": png_path, "time_seconds": 1.5, "overwrite": False})
            self.assertEqual(validated["output_path"], str(Path(png_path)))

            # Missing / unknown keys
            with self.assertRaises(BridgeValidationError):
                validate_ae_operation("export_frame", {"comp_id": 7})
            with self.assertRaises(BridgeValidationError):
                validate_ae_operation("export_frame", {"comp_id": 7, "output_path": png_path, "extra": 1})
            with self.assertRaises(BridgeValidationError):
                validate_ae_operation("unknown_op", {})

            # Extension, bool, update_layer invariants
            with self.assertRaises(BridgeValidationError):
                validate_ae_operation("export_frame", {"comp_id": 7, "output_path": jpg_path})
            with self.assertRaises(BridgeValidationError):
                validate_ae_operation("update_layer", {"comp_id": 7, "layer_index": 1})
            with self.assertRaises(BridgeValidationError):
                validate_ae_operation("update_layer", {"comp_id": 7, "layer_index": 1, "in_point": 5.0, "out_point": 5.0})
            with self.assertRaises(BridgeValidationError):
                validate_ae_operation("update_layer", {"comp_id": 7, "layer_index": 1, "move_before": 2, "move_after": 3})
            with self.assertRaises(BridgeValidationError):
                validate_ae_operation("update_layer", {"comp_id": 7, "layer_index": 2, "parent_index": 2})

            # BridgeClient returns structured validation_error with outcome_unknown=False locally
            client = BridgeClient("aftereffects", port=8767, validate_fn=validate_ae_operation)
            res = client.call("update_layer", {"comp_id": 7, "layer_index": 1})
            self.assertEqual(res["success"], False)
            self.assertEqual(res["error"]["code"], "validation_error")
            self.assertEqual(res["outcome_unknown"], False)

    async def test_all_20_tools_dispatch_expected_operations(self):
        bridge = Mock()
        bridge.health.return_value = {"success": True, "ok": True, "app": "aftereffects"}
        bridge.call.return_value = {"success": True, "data": {"id": 7}}
        with patch.object(server, "bridge", bridge):
            self.assertEqual(server.aftereffects_health()["app"], "aftereffects")
            bridge.health.assert_called_once_with()

            await server.mcp.call_tool("aftereffects_session_info", {})
            bridge.call.assert_called_with("session_info", {})

            await server.mcp.call_tool("aftereffects_project_info", {})
            bridge.call.assert_called_with("project_info", {})

            await server.mcp.call_tool(
                "aftereffects_create_comp",
                {"name": "Main", "width": 1920, "height": 1080, "pixel_aspect": 1.0, "duration": 5.0, "frame_rate": 30.0},
            )
            bridge.call.assert_called_with(
                "create_comp",
                {"name": "Main", "width": 1920, "height": 1080, "pixel_aspect": 1.0, "duration": 5.0, "frame_rate": 30.0},
            )

            await server.mcp.call_tool("aftereffects_import_media", {"path": "C:/media/clip.mp4"})
            bridge.call.assert_called_with("import_media", {"path": "C:/media/clip.mp4"})

            await server.mcp.call_tool("aftereffects_add_layer", {"comp_id": 7, "item_id": 2})
            bridge.call.assert_called_with("add_layer", {"comp_id": 7, "item_id": 2})

            await server.mcp.call_tool("aftereffects_set_layer_transform", {"comp_id": 7, "layer_index": 1, "position": [10, 20], "opacity": 50})
            bridge.call.assert_called_with("set_layer_transform", {"comp_id": 7, "layer_index": 1, "position": [10, 20], "opacity": 50})

            await server.mcp.call_tool("aftereffects_save_project", {"path": "C:/new.aep"})
            bridge.call.assert_called_with("save_project", {"path": "C:/new.aep", "overwrite": False})

            await server.mcp.call_tool("aftereffects_render_comp", {"comp_id": 7, "output_path": "C:/new.mov"})
            bridge.call.assert_called_with("render_comp", {"comp_id": 7, "output_path": "C:/new.mov"}, timeout=300)

            await server.mcp.call_tool("aftereffects_export_frame", {"comp_id": 7, "output_path": "C:/frame.png", "time_seconds": 1.25, "overwrite": True})
            bridge.call.assert_called_with(
                "export_frame",
                {"comp_id": 7, "output_path": "C:/frame.png", "time_seconds": 1.25, "overwrite": True},
                timeout=300,
            )

            await server.mcp.call_tool("aftereffects_get_comp_info", {"comp_id": 7})
            bridge.call.assert_called_with("get_comp_info", {"comp_id": 7, "include_effects": True, "include_keyframes": False})

            await server.mcp.call_tool(
                "aftereffects_add_text_layer",
                {"comp_id": 7, "text": "Line 1\nLine 2", "color": [1.0, 0.5, 0.0], "justification": "center"},
            )
            bridge.call.assert_called_with(
                "add_text_layer",
                {"comp_id": 7, "text": "Line 1\nLine 2", "color": [1.0, 0.5, 0.0], "justification": "center"},
            )

            await server.mcp.call_tool("aftereffects_add_solid_layer", {"comp_id": 7, "name": "BG", "color": [0.0, 0.0, 0.0]})
            bridge.call.assert_called_with("add_solid_layer", {"comp_id": 7, "name": "BG", "color": [0.0, 0.0, 0.0]})

            await server.mcp.call_tool("aftereffects_update_layer", {"comp_id": 7, "layer_index": 1, "name": "Title", "blending_mode": "screen"})
            bridge.call.assert_called_with("update_layer", {"comp_id": 7, "layer_index": 1, "name": "Title", "blending_mode": "screen"})

            await server.mcp.call_tool("aftereffects_delete_layer", {"comp_id": 7, "layer_index": 1, "force": True})
            bridge.call.assert_called_with("delete_layer", {"comp_id": 7, "layer_index": 1, "force": True})

            await server.mcp.call_tool(
                "aftereffects_set_keyframe",
                {
                    "comp_id": 7,
                    "layer_index": 1,
                    "property_path": ["ADBE Transform Group", "ADBE Opacity"],
                    "time_seconds": 0.5,
                    "value": 80,
                    "interpolation": "bezier",
                },
            )
            bridge.call.assert_called_with(
                "set_keyframe",
                {
                    "comp_id": 7,
                    "layer_index": 1,
                    "property_path": ["ADBE Transform Group", "ADBE Opacity"],
                    "time_seconds": 0.5,
                    "value": 80.0,
                    "interpolation": "bezier",
                },
            )

            await server.mcp.call_tool(
                "aftereffects_set_expression",
                {
                    "comp_id": 7,
                    "layer_index": 1,
                    "property_path": ["ADBE Transform Group", "ADBE Position"],
                    "expression": "wiggle(2, 10)",
                },
            )
            bridge.call.assert_called_with(
                "set_expression",
                {
                    "comp_id": 7,
                    "layer_index": 1,
                    "property_path": ["ADBE Transform Group", "ADBE Position"],
                    "expression": "wiggle(2, 10)",
                    "enabled": True,
                },
            )

            await server.mcp.call_tool(
                "aftereffects_add_effect",
                {"comp_id": 7, "layer_index": 1, "effect_name": "Gaussian Blur", "parameters": {"Blurriness": 12.5}},
            )
            bridge.call.assert_called_with(
                "add_effect",
                {"comp_id": 7, "layer_index": 1, "effect_name": "Gaussian Blur", "parameters": {"Blurriness": 12.5}},
            )

            await server.mcp.call_tool("aftereffects_list_output_templates", {})
            bridge.call.assert_called_with("list_output_templates", {})

            await server.mcp.call_tool("aftereffects_undo", {"action": "redo", "steps": 3})
            bridge.call.assert_called_with("undo", {"action": "redo", "steps": 3})

    def test_real_bridge_server_http_round_trip_for_r2_operation(self):
        token = "a" * 48
        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / "ae-token.txt"
            token_file.write_text(token, encoding="utf-8")
            srv = BridgeServer("aftereffects", port=0, token=token, state_path=None, validate_fn=validate_ae_operation)
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                client = BridgeClient(
                    "aftereffects",
                    port=srv.server_port,
                    token_paths=[token_file],
                    validate_fn=validate_ae_operation,
                )

                # Invalid R2 call fails locally without touching bridge HTTP
                bad = client.call("delete_layer", {"comp_id": 0, "layer_index": 1}, timeout=2)
                self.assertEqual(bad["success"], False)
                self.assertEqual(bad["error"]["code"], "validation_error")
                self.assertEqual(bad["outcome_unknown"], False)

                # Simulate CEP panel polling /next and posting /result for an R2 op
                polled = threading.Event()
                stop_panel = threading.Event()

                def panel_worker():
                    import time
                    import urllib.request

                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
                    while not stop_panel.is_set():
                        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/next", headers={"Authorization": f"Bearer {token}"})
                        with opener.open(req, timeout=2) as resp:
                            nxt = json.loads(resp.read().decode("utf-8"))
                        polled.set()
                        if nxt.get("job"):
                            job = nxt["job"]
                            result_payload = json.dumps(
                                {"id": job["id"], "result": {"success": True, "data": {"id": job["args"]["comp_id"], "num_layers": 1}}}
                            ).encode("utf-8")
                            post = urllib.request.Request(
                                f"http://127.0.0.1:{srv.server_port}/result",
                                data=result_payload,
                                headers=headers,
                            )
                            with opener.open(post, timeout=2) as resp2:
                                json.loads(resp2.read().decode("utf-8"))
                            return
                        time.sleep(0.02)

                panel = threading.Thread(target=panel_worker, daemon=True)
                panel.start()
                self.assertTrue(polled.wait(timeout=2))
                try:
                    out = client.call("get_comp_info", {"comp_id": 7, "include_effects": True, "include_keyframes": False}, timeout=5)
                finally:
                    stop_panel.set()
                    panel.join(timeout=3)
                self.assertEqual(out, {"success": True, "data": {"id": 7, "num_layers": 1}})
            finally:
                srv.shutdown()
                srv.server_close()

    def test_unhashable_enum_inputs_return_validation_error(self):
        cases = [
            ("add_text_layer", {"comp_id": 1, "text": "hi", "justification": ["left"]}),
            ("add_text_layer", {"comp_id": 1, "text": "hi", "justification": {"a": 1}}),
            ("update_layer", {"comp_id": 1, "layer_index": 1, "blending_mode": ["normal"]}),
            ("update_layer", {"comp_id": 1, "layer_index": 1, "blending_mode": {"a": 1}}),
            (
                "set_keyframe",
                {
                    "comp_id": 1,
                    "layer_index": 1,
                    "property_path": ["ADBE Transform Group", "ADBE Opacity"],
                    "time_seconds": 0.0,
                    "value": 50,
                    "interpolation": ["linear"],
                },
            ),
            (
                "set_keyframe",
                {
                    "comp_id": 1,
                    "layer_index": 1,
                    "property_path": ["ADBE Transform Group", "ADBE Opacity"],
                    "time_seconds": 0.0,
                    "value": 50,
                    "interpolation": {"a": 1},
                },
            ),
        ]

        # 1. Direct validate_ae_operation raises ValidationError (never TypeError)
        for op, args in cases:
            with self.subTest(layer="validate_ae_operation", op=op, args=args):
                with self.assertRaises(BridgeValidationError):
                    validate_ae_operation(op, args)

        # 2. BridgeClient returns structured validation_error locally
        client = BridgeClient("aftereffects", port=8767, validate_fn=validate_ae_operation)
        for op, args in cases:
            with self.subTest(layer="BridgeClient", op=op, args=args):
                res = client.call(op, args)
                self.assertEqual(res["success"], False)
                self.assertEqual(res["error"]["code"], "validation_error")
                self.assertEqual(res["outcome_unknown"], False)

        # 3. Real BridgeServer POST /call returns HTTP 200 validation_error (never RemoteDisconnected)
        import urllib.request

        token = "b" * 48
        srv = BridgeServer("aftereffects", port=0, token=token, state_path=None, validate_fn=validate_ae_operation)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                token_file = Path(tmp) / "ae-token.txt"
                token_file.write_text(token, encoding="utf-8")
                remote_client = BridgeClient("aftereffects", port=srv.server_port, token_paths=[token_file], validate_fn=None)
                for op, args in cases:
                    with self.subTest(layer="POST /call", op=op, args=args):
                        req = urllib.request.Request(
                            f"http://127.0.0.1:{srv.server_port}/call",
                            data=json.dumps({"operation": op, "args": args, "timeout": 1}).encode("utf-8"),
                            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                        )
                        with opener.open(req, timeout=2) as resp:
                            self.assertEqual(resp.status, 200)
                            body = json.loads(resp.read().decode("utf-8"))
                        self.assertEqual(body["success"], False)
                        self.assertEqual(body["error"]["code"], "validation_error")
                        self.assertEqual(body.get("outcome_unknown", False), False)

                        remote_res = remote_client.call(op, args, timeout=1)
                        self.assertEqual(remote_res["success"], False)
                        self.assertEqual(remote_res["error"]["code"], "validation_error")
                        self.assertEqual(remote_res.get("outcome_unknown", False), False)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_aftereffects_bridge_cli_main(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout

        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                ae_bridge.main(["--job-id", "abc"])
            self.assertEqual(cm.exception.code, 2)

            self.assertEqual(ae_bridge.main(["--port", "99999"]), 2)

        with tempfile.TemporaryDirectory() as tmp:
            runtime_dir = Path(tmp) / ".runtime"
            runtime_dir.mkdir(parents=True, exist_ok=True)
            with patch.object(ae_bridge, "ROOT", Path(tmp)), patch.object(ae_bridge, "load_token", return_value="c" * 48):
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(ae_bridge.main(["--port", "0", "--clear-unknown"]), 2)
                    self.assertEqual(ae_bridge.main(["--clear-unknown", "--job-id", "   "]), 2)

                fake_client = Mock()
                fake_client.clear_unknown.return_value = {
                    "success": False,
                    "error": {"code": "disconnected", "message": "bridge offline"},
                    "outcome_unknown": False,
                }
                stdout_buf = io.StringIO()
                with patch.object(ae_bridge, "BridgeClient", return_value=fake_client), redirect_stdout(stdout_buf):
                    rc = ae_bridge.main(["--clear-unknown"])
                self.assertEqual(rc, 0)
                payload = json.loads(stdout_buf.getvalue().strip())
                self.assertEqual(payload["success"], True)
                self.assertEqual(payload["cleared"], False)

    async def test_render_comp_media_verification_and_export_frame_return_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_mp4 = root / "missing.mp4"
            png_path = root / "frame.png"
            png_bytes = b"\x89PNG\r\n\x1a\n" + b"frame-payload"
            png_path.write_bytes(png_bytes)

            mock_bridge = Mock()
            with patch.object(server, "bridge", mock_bridge):
                # 1. Missing output file attaches failed media_verification but preserves success=True
                mock_bridge.call.return_value = {"success": True, "data": {"rendered": True, "output_path": str(missing_mp4), "bytes": 123}}
                res_missing = server.aftereffects_render_comp(7, str(missing_mp4))
                self.assertTrue(res_missing["success"])
                self.assertIs(res_missing["media_verification"]["ok"], False)
                self.assertEqual(res_missing["media_verification"]["status"], "missing_file")
                mock_bridge.call.assert_called_with("render_comp", {"comp_id": 7, "output_path": str(missing_mp4)}, timeout=300)

                # 2. verify_media=False omits media_verification
                res_skip = server.aftereffects_render_comp(7, str(missing_mp4), verify_media=False)
                self.assertTrue(res_skip["success"])
                self.assertNotIn("media_verification", res_skip)

                # 3. Valid synthetic MP4 (when ffmpeg/ffprobe are available) passes media_verification
                if shutil.which("ffmpeg") and shutil.which("ffprobe"):
                    valid_mp4 = root / "valid.mp4"
                    subprocess.run(
                        [
                            "ffmpeg",
                            "-y",
                            "-v",
                            "error",
                            "-f",
                            "lavfi",
                            "-i",
                            "testsrc=size=128x72:rate=25:duration=1",
                            "-f",
                            "lavfi",
                            "-i",
                            "sine=frequency=440:duration=1",
                            "-t",
                            "1",
                            "-c:v",
                            "libx264",
                            "-pix_fmt",
                            "yuv420p",
                            "-c:a",
                            "aac",
                            str(valid_mp4),
                        ],
                        check=True,
                    )
                    mock_bridge.call.return_value = {"success": True, "data": {"rendered": True, "output_path": str(valid_mp4), "bytes": valid_mp4.stat().st_size}}
                    res_valid = server.aftereffects_render_comp(7, str(valid_mp4))
                    self.assertTrue(res_valid["success"])
                    self.assertIs(res_valid["media_verification"]["ok"], True)
                    self.assertEqual(res_valid["media_verification"]["status"], "verified")

                # 4. export_frame return_image=False returns TextContent only
                mock_bridge.call.return_value = {"success": True, "data": {"output_path": str(png_path), "bytes": len(png_bytes)}}
                blocks_default = await server.mcp.call_tool("aftereffects_export_frame", {"comp_id": 7, "output_path": str(png_path)})
                self.assertEqual(len(blocks_default), 1)
                payload_default = json.loads(blocks_default[0].text)
                self.assertTrue(payload_default["success"])
                self.assertNotIn("preview_included", payload_default)

                # 5. export_frame return_image=True returns [TextContent, ImageContent]
                blocks_img = await server.mcp.call_tool("aftereffects_export_frame", {"comp_id": 7, "output_path": str(png_path), "return_image": True})
                self.assertEqual(len(blocks_img), 2)
                payload_img = json.loads(blocks_img[0].text)
                self.assertTrue(payload_img["success"])
                self.assertIs(payload_img["preview_included"], True)
                self.assertEqual(payload_img["preview_bytes"], len(png_bytes))
                self.assertEqual(payload_img["preview_format"], "png")
                self.assertEqual(blocks_img[1].type, "image")
                self.assertEqual(blocks_img[1].mimeType, "image/png")
                mock_bridge.call.assert_called_with(
                    "export_frame",
                    {"comp_id": 7, "output_path": str(png_path), "time_seconds": 0.0, "overwrite": False},
                    timeout=300,
                )

                # 6. export_frame return_image=True degrades cleanly when image is corrupt or missing
                corrupt_png = root / "corrupt.png"
                corrupt_png.write_bytes(b"bad-png")
                mock_bridge.call.return_value = {"success": True, "data": {"output_path": str(corrupt_png), "bytes": 7}}
                blocks_err = await server.mcp.call_tool("aftereffects_export_frame", {"comp_id": 7, "output_path": str(corrupt_png), "return_image": True})
                self.assertEqual(len(blocks_err), 1)
                payload_err = json.loads(blocks_err[0].text)
                self.assertTrue(payload_err["success"])
                self.assertIn("preview_error", payload_err)

    async def test_render_comp_long_render_dispatch_and_real_bridge_heartbeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_mp4 = root / "long.mp4"

            mock_bridge = Mock()
            mock_bridge.call.return_value = {"success": True, "data": {"rendered": True, "output_path": str(out_mp4), "bytes": 100}}
            mock_bridge.call_long.return_value = {"success": True, "data": {"rendered": True, "output_path": str(out_mp4), "bytes": 200}}
            with patch.object(server, "bridge", mock_bridge):
                await server.mcp.call_tool(
                    "aftereffects_render_comp",
                    {"comp_id": 7, "output_path": str(out_mp4), "max_wait_seconds": 120},
                )
                mock_bridge.call.assert_called_with(
                    "render_comp",
                    {"comp_id": 7, "output_path": str(out_mp4)},
                    timeout=120,
                )

                res_long = server.aftereffects_render_comp(7, str(out_mp4), max_wait_seconds=900)
                mock_bridge.call_long.assert_called_with(
                    "render_comp",
                    {"comp_id": 7, "output_path": str(out_mp4)},
                    max_lease=900,
                    max_wait_seconds=900,
                )
                self.assertTrue(res_long["success"])
                self.assertEqual(res_long["media_verification"]["status"], "missing_file")

                mock_bridge.call_long.return_value = {
                    "success": False,
                    "error": {"code": "timeout", "message": "expired"},
                    "outcome_unknown": True,
                }
                res_timeout = server.aftereffects_render_comp(7, str(out_mp4), max_wait_seconds=900)
                self.assertFalse(res_timeout["success"])
                self.assertTrue(res_timeout["outcome_unknown"])
                self.assertNotIn("media_verification", res_timeout)

            # Real BridgeServer + simulated CEP heartbeat worker across > initial lease (0.15s).
            token = "h" * 48
            tok_file = root / "ae-token.txt"
            tok_file.write_text(token, encoding="utf-8")
            srv = BridgeServer("aftereffects", port=0, token=token, state_path=root / "state.json", validate_fn=validate_ae_operation)
            srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
            srv_thread.start()
            try:
                real_client = BridgeClient("aftereffects", port=srv.server_port, token_paths=[tok_file], validate_fn=validate_ae_operation)
                srv.broker.next()
                import time

                def cep_worker(stalled=False):
                    while True:
                        nxt = srv.broker.next()
                        job = nxt.get("job")
                        if job:
                            if stalled:
                                return
                            for _ in range(7):
                                time.sleep(0.05)
                                real_client.heartbeat(job["id"])
                            srv.broker.result(job["id"], {"success": True, "data": {"rendered": True, "output_path": str(out_mp4), "bytes": 50}})
                            return
                        time.sleep(0.01)

                w1 = threading.Thread(target=cep_worker, args=(False,), daemon=True)
                w1.start()
                out_ok = real_client.call_long("render_comp", {"comp_id": 7, "output_path": str(out_mp4)}, lease_seconds=0.15, max_lease=2.0, poll_interval=0.02, max_wait_seconds=2.0)
                w1.join(timeout=2)
                self.assertTrue(out_ok["success"])

                # Stalled worker (no heartbeats) -> fails closed with outcome_unknown=True.
                w2 = threading.Thread(target=cep_worker, args=(True,), daemon=True)
                w2.start()
                out_stalled = real_client.call_long("render_comp", {"comp_id": 7, "output_path": str(out_mp4)}, lease_seconds=0.08, max_lease=0.5, poll_interval=0.02, max_wait_seconds=0.5)
                w2.join(timeout=2)
                self.assertFalse(out_stalled["success"])
                self.assertTrue(out_stalled["outcome_unknown"])
            finally:
                srv.shutdown()
                srv.server_close()
                srv_thread.join()


if __name__ == "__main__":
    unittest.main()
