"""Run: uv run --with mcp==1.30.0 python -m unittest discover -s premiere/tests -p "test_*.py" -v"""
from __future__ import annotations

import importlib.util
import io
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from core.bridge import BridgeServer
from core.client import BridgeClient

SPEC = importlib.util.spec_from_file_location("premiere_server", Path(__file__).parents[1] / "server.py")
server = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(server)

EXPECTED_TOOLS = {
    "premiere_health",
    "premiere_session_info",
    "premiere_project_info",
    "premiere_import_media",
    "premiere_create_sequence",
    "premiere_insert_clip",
    "premiere_export_sequence",
    "premiere_save_project",
    "premiere_export_frame",
    "premiere_get_sequence_info",
    "premiere_overwrite_clip",
    "premiere_remove_clip",
    "premiere_move_clip",
    "premiere_trim_clip",
    "premiere_set_clip_properties",
    "premiere_create_bin",
    "premiere_create_empty_sequence",
    "premiere_undo",
}


class PremiereSchemaAndDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_exact_allowlist_and_schemas(self):
        tools = {tool.name: tool for tool in await server.mcp.list_tools()}
        self.assertEqual(set(tools), EXPECTED_TOOLS)

        import_props = tools["premiere_import_media"].inputSchema["properties"]
        self.assertEqual(import_props["paths"]["type"], "array")
        self.assertEqual(import_props["paths"]["minItems"], 1)
        self.assertEqual(import_props["paths"]["maxItems"], 1000)

        seq_props = tools["premiere_create_sequence"].inputSchema["properties"]
        self.assertEqual(seq_props["item_node_ids"]["type"], "array")
        self.assertEqual(seq_props["item_node_ids"]["minItems"], 1)
        self.assertEqual(seq_props["item_node_ids"]["maxItems"], 1000)

        for name in ("premiere_insert_clip", "premiere_overwrite_clip"):
            props = tools[name].inputSchema["properties"]
            self.assertEqual(props["track_type"]["enum"], ["video", "audio"])
            self.assertEqual(props["track_index"]["type"], "integer")
            self.assertEqual(props["track_index"]["minimum"], 0)
            self.assertEqual(props["time_seconds"].get("minimum", props["time_seconds"].get("ge")), 0)

        self.assertIs(tools["premiere_save_project"].inputSchema["properties"]["overwrite"]["default"], False)
        self.assertIs(tools["premiere_remove_clip"].inputSchema["properties"]["ripple"]["default"], False)
        self.assertIs(tools["premiere_export_frame"].inputSchema["properties"]["overwrite"]["default"], False)
        self.assertIs(tools["premiere_export_frame"].inputSchema["properties"]["return_image"]["default"], False)
        self.assertIs(tools["premiere_export_sequence"].inputSchema["properties"]["verify_media"]["default"], True)
        es_props = tools["premiere_export_sequence"].inputSchema["properties"]
        self.assertEqual(es_props["max_wait_seconds"]["type"], "integer")
        self.assertEqual(es_props["max_wait_seconds"]["minimum"], 1)
        self.assertEqual(es_props["max_wait_seconds"]["maximum"], 14400)
        self.assertEqual(es_props["max_wait_seconds"]["default"], 300)

        clip_props = tools["premiere_set_clip_properties"].inputSchema["properties"]
        self.assertIn("opacity", clip_props)
        self.assertIn("position", clip_props)
        self.assertIn("scale", clip_props)
        self.assertIn("rotation", clip_props)
        self.assertIn("volume_db", clip_props)
        self.assertIn("enabled", clip_props)

        undo_props = tools["premiere_undo"].inputSchema["properties"]
        self.assertEqual(undo_props["steps"]["type"], "integer")
        self.assertEqual(undo_props["steps"]["exclusiveMinimum"], 0)
        self.assertEqual(undo_props["steps"]["maximum"], 100)
        self.assertEqual(undo_props["steps"]["default"], 1)
        self.assertIs(undo_props["redo"]["default"], False)

    async def test_pydantic_rejects_invalid_inputs_before_bridge(self):
        with patch.object(server, "client") as client:
            # StrictInt rejections
            for bad_int in (True, False, "0", "1", 1.5, 0.0, -1, 2147483648):
                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "premiere_insert_clip",
                        {
                            "sequence_id": "seq1",
                            "project_item_id": "clip1",
                            "track_type": "video",
                            "track_index": bad_int,
                            "time_seconds": 0,
                        },
                    )
                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "premiere_remove_clip",
                        {
                            "sequence_id": "seq1",
                            "track_type": "video",
                            "track_index": 0,
                            "clip_index": bad_int,
                        },
                    )
            for bad_steps in (0, -1, True, "1", 1.5, 101):
                with self.assertRaises(Exception):
                    await server.mcp.call_tool("premiere_undo", {"steps": bad_steps})

            # StrictBool rejections
            for bad_bool in (0, 1, "true", "false", "1"):
                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "premiere_save_project",
                        {"path": "C:/proj/a.prproj", "overwrite": bad_bool},
                    )
                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "premiere_export_frame",
                        {"output_path": "C:/out/frame.jpg", "overwrite": bad_bool},
                    )
                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "premiere_export_frame",
                        {"output_path": "C:/out/frame.jpg", "return_image": bad_bool},
                    )
                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "premiere_export_sequence",
                        {"sequence_id": "seq1", "output_path": "C:/out/out.mp4", "preset_path": "C:/out/p.epr", "verify_media": bad_bool},
                    )
                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "premiere_remove_clip",
                        {
                            "sequence_id": "seq1",
                            "track_type": "video",
                            "track_index": 0,
                            "clip_index": 0,
                            "ripple": bad_bool,
                        },
                    )
                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "premiere_set_clip_properties",
                        {
                            "sequence_id": "seq1",
                            "track_type": "video",
                            "track_index": 0,
                            "clip_index": 0,
                            "enabled": bad_bool,
                        },
                    )

            # FiniteFloat rejections
            for bad_time in (math.nan, math.inf, -math.inf, True, False, -0.01, "not-a-number"):
                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "premiere_overwrite_clip",
                        {
                            "sequence_id": "seq1",
                            "project_item_id": "clip1",
                            "track_type": "video",
                            "track_index": 0,
                            "time_seconds": bad_time,
                        },
                    )
                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "premiere_move_clip",
                        {
                            "sequence_id": "seq1",
                            "track_type": "video",
                            "track_index": 0,
                            "clip_index": 0,
                            "new_time_seconds": bad_time,
                        },
                    )
            for bad_pos in ([math.nan, 0], [1], [1, 2, 3], [True, 0]):
                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "premiere_set_clip_properties",
                        {
                            "sequence_id": "seq1",
                            "track_type": "video",
                            "track_index": 0,
                            "clip_index": 0,
                            "position": bad_pos,
                        },
                    )
            for bad_opacity in (-0.1, 100.1, math.nan, True):
                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "premiere_set_clip_properties",
                        {
                            "sequence_id": "seq1",
                            "track_type": "video",
                            "track_index": 0,
                            "clip_index": 0,
                            "opacity": bad_opacity,
                        },
                    )

            # AbsolutePathText & extension checks
            bad_paths = [
                "clip.mp4",
                "./out.prproj",
                "\\\\server\\share\\clip.mp4",
                "//server/share/clip.mp4",
                "\\\\?\\C:\\clip.mp4",
                "\\\\.\\C:\\clip.mp4",
                "",
                "   ",
                "C:\\a\nb.mp4",
                "C:\\a\x00b.mp4",
            ]
            if os.name == "nt":
                bad_paths.extend(
                    [
                        "C:\\dir\\clip.mp4:ads",
                        "C:\\dir\\CON.mp4",
                        "C:\\dir\\NUL .mp4",
                        "C:\\COM1\\clip.mp4",
                    ]
                )
            for bad_path in bad_paths:
                with self.assertRaises(Exception):
                    await server.mcp.call_tool("premiere_import_media", {"paths": [bad_path]})

            # Extension-restricted path tools
            with self.assertRaises(Exception):
                await server.mcp.call_tool("premiere_save_project", {"path": "C:/dir/project.txt"})
            with self.assertRaises(Exception):
                await server.mcp.call_tool(
                    "premiere_export_sequence",
                    {"sequence_id": "seq1", "output_path": "C:/dir/out.mp4", "preset_path": "C:/dir/preset.xml"},
                )
            with self.assertRaises(Exception):
                await server.mcp.call_tool("premiere_export_frame", {"output_path": "C:/dir/frame.mp4"})
            with self.assertRaises(Exception):
                await server.mcp.call_tool(
                    "premiere_create_empty_sequence",
                    {"name": "Seq", "preset_path": "C:/dir/preset.epr"},
                )
            for suffix in ("/", "\\"):
                with self.assertRaises(Exception):
                    await server.mcp.call_tool("premiere_save_project", {"path": f"C:/dir/a.prproj{suffix}"})
                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "premiere_export_sequence",
                        {"sequence_id": "seq1", "output_path": "C:/dir/out.mp4", "preset_path": f"C:/dir/p.epr{suffix}"},
                    )
                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "premiere_create_empty_sequence",
                        {"name": "Seq", "preset_path": f"C:/dir/p.sqpreset{suffix}"},
                    )
                with self.assertRaises(Exception):
                    await server.mcp.call_tool("premiere_export_frame", {"output_path": f"C:/dir/frame.jpg{suffix}"})

            # NonEmptyText / ShortName / Literal / list bounds
            for bad_name in ("", "   ", "a\nb", "a\x00b", "x" * 256):
                with self.assertRaises(Exception):
                    await server.mcp.call_tool("premiere_create_bin", {"name": bad_name})
            with self.assertRaises(Exception):
                await server.mcp.call_tool(
                    "premiere_get_sequence_info",
                    {"sequence_id": "x" * 32769},
                )
            for bad_track_type in ("subtitle", "VIDEO", "", 123):
                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "premiere_remove_clip",
                        {"sequence_id": "seq1", "track_type": bad_track_type, "track_index": 0, "clip_index": 0},
                    )
            with self.assertRaises(Exception):
                await server.mcp.call_tool("premiere_import_media", {"paths": []})
            with self.assertRaises(Exception):
                await server.mcp.call_tool("premiere_import_media", {"paths": ["C:/a.mov"] * 1001})

            for bad_wait in (0, -1, 14401, True, False, 1.5, "600"):
                with self.assertRaises(Exception):
                    await server.mcp.call_tool(
                        "premiere_export_sequence",
                        {"sequence_id": "seq1", "output_path": "C:/out/out.mp4", "preset_path": "C:/out/p.epr", "max_wait_seconds": bad_wait},
                    )

            client.call.assert_not_called()
            client.call_long.assert_not_called()
            client.health.assert_not_called()

    def test_dispatch_args_and_timeouts_for_all_18_tools(self):
        mock_client = Mock()
        mock_client.health.return_value = {"success": True, "ok": True}
        mock_client.call.return_value = {"success": True}
        with patch.object(server, "client", mock_client):
            server.premiere_health()
            mock_client.health.assert_called_once_with()

            server.premiere_session_info()
            mock_client.call.assert_called_with("session_info", {})

            server.premiere_project_info()
            mock_client.call.assert_called_with("project_info", {})

            server.premiere_import_media(["C:/a.mov"], bin_name="Footage")
            mock_client.call.assert_called_with("import_media", {"paths": ["C:/a.mov"], "bin_name": "Footage"}, timeout=120)

            server.premiere_create_sequence("Main", ["clip1"])
            mock_client.call.assert_called_with("create_sequence", {"name": "Main", "item_node_ids": ["clip1"]}, timeout=120)

            server.premiere_insert_clip("seq1", "clip1", "video", 0, 1.5, companion_track_index=1)
            mock_client.call.assert_called_with(
                "insert_clip",
                {"sequence_id": "seq1", "project_item_id": "clip1", "track_type": "video", "track_index": 0, "time_seconds": 1.5, "companion_track_index": 1},
                timeout=120,
            )

            server.premiere_export_sequence("seq1", "C:/out.mp4", "C:/preset.epr")
            mock_client.call.assert_called_with(
                "export_sequence",
                {"sequence_id": "seq1", "output_path": "C:/out.mp4", "preset_path": "C:/preset.epr"},
                timeout=300,
            )

            server.premiere_save_project("C:/proj.prproj", overwrite=True)
            mock_client.call.assert_called_with("save_project", {"path": "C:/proj.prproj", "overwrite": True}, timeout=120)

            server.premiere_export_frame("C:/frame.jpg", sequence_id="seq1", time_seconds=2.5, width=1280, height=720, overwrite=True)
            mock_client.call.assert_called_with(
                "export_frame",
                {"output_path": "C:/frame.jpg", "overwrite": True, "sequence_id": "seq1", "time_seconds": 2.5, "width": 1280, "height": 720},
                timeout=120,
            )

            server.premiere_get_sequence_info()
            mock_client.call.assert_called_with("get_sequence_info", {})
            server.premiere_get_sequence_info("seq1")
            mock_client.call.assert_called_with("get_sequence_info", {"sequence_id": "seq1"})

            server.premiere_overwrite_clip("seq1", "clip1", "audio", 0, 3.0)
            mock_client.call.assert_called_with(
                "overwrite_clip",
                {"sequence_id": "seq1", "project_item_id": "clip1", "track_type": "audio", "track_index": 0, "time_seconds": 3.0},
                timeout=120,
            )

            server.premiere_remove_clip("seq1", "video", 0, 1, ripple=True)
            mock_client.call.assert_called_with(
                "remove_clip",
                {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 1, "ripple": True},
                timeout=120,
            )

            server.premiere_move_clip("seq1", "video", 0, 0, 5.0, target_track_index=1)
            mock_client.call.assert_called_with(
                "move_clip",
                {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "new_time_seconds": 5.0, "target_track_index": 1},
                timeout=120,
            )

            server.premiere_trim_clip("seq1", "video", 0, 0, start_seconds=1.0, end_seconds=4.0)
            mock_client.call.assert_called_with(
                "trim_clip",
                {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "start_seconds": 1.0, "end_seconds": 4.0},
                timeout=120,
            )

            server.premiere_set_clip_properties("seq1", "video", 0, 0, opacity=80.0, position=[0.5, 0.5], enabled=True)
            mock_client.call.assert_called_with(
                "set_clip_properties",
                {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "opacity": 80.0, "position": [0.5, 0.5], "enabled": True},
                timeout=120,
            )

            server.premiere_create_bin("B-Roll", parent_bin_id="bin0")
            mock_client.call.assert_called_with("create_bin", {"name": "B-Roll", "parent_bin_id": "bin0"}, timeout=120)

            server.premiere_create_empty_sequence("RoughCut", preset_path="C:/seq.sqpreset")
            mock_client.call.assert_called_with("create_empty_sequence", {"name": "RoughCut", "preset_path": "C:/seq.sqpreset"}, timeout=120)

            server.premiere_undo(steps=2, redo=True)
            mock_client.call.assert_called_with("undo", {"steps": 2, "redo": True}, timeout=120)

    async def test_export_sequence_media_verification_and_export_frame_return_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_mp4 = root / "missing.mp4"
            preset = root / "preset.epr"
            preset.write_bytes(b"epr")
            jpg_path = root / "frame.jpg"
            jpg_bytes = b"\xff\xd8\xff\xe0" + b"jpeg-payload"
            jpg_path.write_bytes(jpg_bytes)
            png_path = root / "frame.png"
            png_bytes = b"\x89PNG\r\n\x1a\n" + b"png-payload"
            png_path.write_bytes(png_bytes)

            mock_client = Mock()
            with patch.object(server, "client", mock_client):
                # 1. Missing output file attaches failed media_verification but preserves success=True
                mock_client.call.return_value = {"success": True, "data": {"output_path": str(missing_mp4), "bytes": 123}}
                res_missing = server.premiere_export_sequence("seq1", str(missing_mp4), str(preset))
                self.assertTrue(res_missing["success"])
                self.assertIs(res_missing["media_verification"]["ok"], False)
                self.assertEqual(res_missing["media_verification"]["status"], "missing_file")
                mock_client.call.assert_called_with(
                    "export_sequence",
                    {"sequence_id": "seq1", "output_path": str(missing_mp4), "preset_path": str(preset)},
                    timeout=300,
                )

                # 2. verify_media=False omits media_verification
                res_skip = server.premiere_export_sequence("seq1", str(missing_mp4), str(preset), verify_media=False)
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
                    mock_client.call.return_value = {"success": True, "data": {"output_path": str(valid_mp4), "bytes": valid_mp4.stat().st_size}}
                    res_valid = server.premiere_export_sequence("seq1", str(valid_mp4), str(preset))
                    self.assertTrue(res_valid["success"])
                    self.assertIs(res_valid["media_verification"]["ok"], True)
                    self.assertEqual(res_valid["media_verification"]["status"], "verified")

                # 4. export_frame return_image=False returns TextContent only
                mock_client.call.return_value = {"success": True, "data": {"output_path": str(jpg_path), "bytes": len(jpg_bytes)}}
                blocks_default = await server.mcp.call_tool("premiere_export_frame", {"output_path": str(jpg_path)})
                self.assertEqual(len(blocks_default), 1)
                payload_default = json.loads(blocks_default[0].text)
                self.assertTrue(payload_default["success"])
                self.assertNotIn("preview_included", payload_default)

                # 5. export_frame return_image=True for JPEG and PNG returns [TextContent, ImageContent]
                blocks_jpg = await server.mcp.call_tool("premiere_export_frame", {"output_path": str(jpg_path), "return_image": True})
                self.assertEqual(len(blocks_jpg), 2)
                payload_jpg = json.loads(blocks_jpg[0].text)
                self.assertTrue(payload_jpg["success"])
                self.assertIs(payload_jpg["preview_included"], True)
                self.assertEqual(payload_jpg["preview_bytes"], len(jpg_bytes))
                self.assertEqual(payload_jpg["preview_format"], "jpeg")
                self.assertEqual(blocks_jpg[1].type, "image")
                self.assertEqual(blocks_jpg[1].mimeType, "image/jpeg")

                mock_client.call.return_value = {"success": True, "data": {"output_path": str(png_path), "bytes": len(png_bytes)}}
                blocks_png = await server.mcp.call_tool("premiere_export_frame", {"output_path": str(png_path), "return_image": True})
                self.assertEqual(len(blocks_png), 2)
                payload_png = json.loads(blocks_png[0].text)
                self.assertEqual(payload_png["preview_format"], "png")
                self.assertEqual(blocks_png[1].mimeType, "image/png")

                # 6. export_frame return_image=True degrades cleanly when image is corrupt or missing
                corrupt_jpg = root / "corrupt.jpg"
                corrupt_jpg.write_bytes(b"bad-jpeg")
                mock_client.call.return_value = {"success": True, "data": {"output_path": str(corrupt_jpg), "bytes": 8}}
                blocks_err = await server.mcp.call_tool("premiere_export_frame", {"output_path": str(corrupt_jpg), "return_image": True})
                self.assertEqual(len(blocks_err), 1)
                payload_err = json.loads(blocks_err[0].text)
                self.assertTrue(payload_err["success"])
                self.assertIn("preview_error", payload_err)

    async def test_export_sequence_long_render_dispatch_and_real_bridge_heartbeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            preset = root / "preset.epr"
            preset.write_bytes(b"epr")
            out_mp4 = root / "long_export.mp4"

            mock_client = Mock()
            mock_client.call.return_value = {"success": True, "data": {"output_path": str(out_mp4), "bytes": 100}}
            mock_client.call_long.return_value = {"success": True, "data": {"output_path": str(out_mp4), "bytes": 200}}
            with patch.object(server, "client", mock_client):
                await server.mcp.call_tool(
                    "premiere_export_sequence",
                    {"sequence_id": "seq1", "output_path": str(out_mp4), "preset_path": str(preset), "max_wait_seconds": 120},
                )
                mock_client.call.assert_called_with(
                    "export_sequence",
                    {"sequence_id": "seq1", "output_path": str(out_mp4), "preset_path": str(preset)},
                    timeout=120,
                )

                res_long = server.premiere_export_sequence("seq1", str(out_mp4), str(preset), max_wait_seconds=900)
                mock_client.call_long.assert_called_with(
                    "export_sequence",
                    {"sequence_id": "seq1", "output_path": str(out_mp4), "preset_path": str(preset)},
                    max_lease=900,
                    max_wait_seconds=900,
                )
                self.assertTrue(res_long["success"])
                self.assertEqual(res_long["media_verification"]["status"], "missing_file")

                res_skip = server.premiere_export_sequence("seq1", str(out_mp4), str(preset), verify_media=False, max_wait_seconds=900)
                self.assertTrue(res_skip["success"])
                self.assertNotIn("media_verification", res_skip)

                mock_client.call_long.return_value = {
                    "success": False,
                    "error": {"code": "timeout", "message": "expired"},
                    "outcome_unknown": True,
                }
                res_timeout = server.premiere_export_sequence("seq1", str(out_mp4), str(preset), max_wait_seconds=900)
                self.assertFalse(res_timeout["success"])
                self.assertTrue(res_timeout["outcome_unknown"])
                self.assertNotIn("media_verification", res_timeout)

            # Real BridgeServer + UXP heartbeat simulation across > initial lease.
            token = "p" * 48
            tok_file = root / "pr-token.txt"
            tok_file.write_text(token, encoding="utf-8")
            srv = BridgeServer("premiere", port=0, token=token, state_path=root / "state.json")
            srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
            srv_thread.start()
            try:
                real_client = BridgeClient("premiere", port=srv.server_port, token_paths=[tok_file])
                srv.broker.next()

                def uxp_worker(stalled=False):
                    while True:
                        nxt = srv.broker.next()
                        job = nxt.get("job")
                        if job:
                            if stalled:
                                return
                            for _ in range(7):
                                time.sleep(0.05)
                                real_client.heartbeat(job["id"])
                            srv.broker.result(job["id"], {"success": True, "output_path": str(out_mp4), "bytes": 42})
                            return
                        time.sleep(0.01)

                w1 = threading.Thread(target=uxp_worker, args=(False,), daemon=True)
                w1.start()
                ok_res = real_client.call_long(
                    "export_sequence",
                    {"sequence_id": "seq1", "output_path": str(out_mp4), "preset_path": str(preset)},
                    lease_seconds=0.15,
                    max_lease=2.0,
                    poll_interval=0.02,
                    max_wait_seconds=2.0,
                )
                w1.join(timeout=2)
                self.assertTrue(ok_res["success"])

                w2 = threading.Thread(target=uxp_worker, args=(True,), daemon=True)
                w2.start()
                stalled_res = real_client.call_long(
                    "export_sequence",
                    {"sequence_id": "seq1", "output_path": str(out_mp4), "preset_path": str(preset)},
                    lease_seconds=0.08,
                    max_lease=0.5,
                    poll_interval=0.02,
                    max_wait_seconds=0.5,
                )
                w2.join(timeout=2)
                self.assertFalse(stalled_res["success"])
                self.assertTrue(stalled_res["outcome_unknown"])
            finally:
                srv.shutdown()
                srv.server_close()
                srv_thread.join()


class PremiereValidateAndEnvelopeTests(unittest.TestCase):
    def test_validate_fn_all_17_call_ops_and_rejections(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "media.mov"
            media.write_bytes(b"mov")
            preset = root / "preset.epr"
            preset.write_bytes(b"epr")
            sqpreset = root / "seq.sqpreset"
            sqpreset.write_bytes(b"sqp")
            existing_prproj = root / "existing.prproj"
            existing_prproj.write_bytes(b"proj")
            existing_frame = root / "existing.jpg"
            existing_frame.write_bytes(b"jpg")
            subdir = root / "adir"
            subdir.mkdir()

            new_prproj = root / "new.prproj"
            upper_prproj = root / "UPPER.PRPROJ"
            new_out = root / "out.mp4"
            new_frame = root / "frame.png"

            with patch.object(server.client, "_request", return_value={"success": True}) as req:
                with patch("core.client.load_token", return_value="x" * 32):
                    valid_calls = [
                        ("session_info", {}),
                        ("project_info", {}),
                        ("import_media", {"paths": [str(media)]}),
                        ("create_sequence", {"name": "Seq1", "item_node_ids": ["clip1"]}),
                        ("insert_clip", {"sequence_id": "seq1", "project_item_id": "clip1", "track_type": "video", "track_index": 0, "time_seconds": 1.0}),
                        ("export_sequence", {"sequence_id": "seq1", "output_path": str(new_out), "preset_path": str(preset)}),
                        ("save_project", {"path": str(new_prproj), "overwrite": False}),
                        ("save_project", {"path": str(upper_prproj), "overwrite": False}),
                        ("save_project", {"path": str(existing_prproj), "overwrite": True}),
                        ("export_frame", {"output_path": str(new_frame), "overwrite": False}),
                        ("export_frame", {"output_path": str(existing_frame), "overwrite": True, "sequence_id": "seq1", "time_seconds": 0.5, "width": 640, "height": 360}),
                        ("get_sequence_info", {}),
                        ("get_sequence_info", {"sequence_id": "seq1"}),
                        ("overwrite_clip", {"sequence_id": "seq1", "project_item_id": "clip1", "track_type": "audio", "track_index": 0, "time_seconds": 2.0}),
                        ("remove_clip", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "ripple": False}),
                        ("move_clip", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "new_time_seconds": 4.0, "target_track_index": 1}),
                        ("trim_clip", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "start_seconds": 1.0, "end_seconds": 3.0}),
                        ("set_clip_properties", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "opacity": 50, "position": [0.5, 0.5]}),
                        ("set_clip_properties", {"sequence_id": "seq1", "track_type": "audio", "track_index": 0, "clip_index": 0, "volume_db": -6.0, "enabled": True}),
                        ("create_bin", {"name": "Clips"}),
                        ("create_empty_sequence", {"name": "Empty", "preset_path": str(sqpreset)}),
                        ("undo", {"steps": 1, "redo": False}),
                    ]
                    for op, args in valid_calls:
                        res = server.client.call(op, args)
                        self.assertTrue(res["success"], (op, args, res))
                    self.assertEqual(req.call_count, len(valid_calls))

                req.reset_mock()
                invalid_calls = [
                    ("execute_jsx", {}),
                    ("save_project", {"path": str(root / "bad.aep"), "overwrite": False}),
                    ("save_project", {"path": str(existing_prproj), "overwrite": False}),
                    ("save_project", {"path": str(subdir / "missing" / "a.prproj"), "overwrite": False}),
                    ("export_sequence", {"sequence_id": "seq1", "output_path": str(new_out), "preset_path": str(media)}),
                    ("export_sequence", {"sequence_id": "seq1", "output_path": str(new_out), "preset_path": str(root / "missing.epr")}),
                    ("import_media", {"paths": [str(root / "missing.mov")]}),
                    ("import_media", {"paths": [str(subdir)]}),
                    ("export_frame", {"output_path": str(root / "frame.mp4"), "overwrite": False}),
                    ("export_frame", {"output_path": str(existing_frame), "overwrite": False}),
                    ("trim_clip", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0}),
                    ("trim_clip", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "start_seconds": 3.0, "end_seconds": 3.0}),
                    ("trim_clip", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "in_point_seconds": 4.0, "out_point_seconds": 2.0}),
                    ("set_clip_properties", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0}),
                    ("set_clip_properties", {"sequence_id": "seq1", "track_type": "audio", "track_index": 0, "clip_index": 0, "opacity": 50}),
                    ("set_clip_properties", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "volume_db": -3}),
                    ("undo", {"steps": 0}),
                    ("undo", {"steps": 101}),
                    ("create_empty_sequence", {"name": "Seq", "preset_path": str(preset)}),
                ]
                for op, args in invalid_calls:
                    res = server.client.call(op, args)
                    self.assertFalse(res["success"], (op, args))
                    self.assertEqual(res["error"]["code"], "validation_error", (op, args, res))
                    self.assertIs(res["outcome_unknown"], False)

                # Symlink refusal on output paths
                with patch.object(Path, "is_symlink", return_value=True):
                    res = server.client.call("save_project", {"path": str(new_prproj), "overwrite": False})
                    self.assertFalse(res["success"])
                    self.assertEqual(res["error"]["code"], "validation_error")
                    self.assertIs(res["outcome_unknown"], False)

                req.assert_not_called()

    def test_error_envelopes_timeout_disconnected_and_busy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            preset = root / "preset.epr"
            preset.write_bytes(b"epr")
            out_path = root / "out.mp4"

            with patch("core.client.load_token", return_value="x" * 32):
                with patch.object(server.client.opener, "open", side_effect=TimeoutError("timed out")):
                    res = server.premiere_export_sequence("seq1", str(out_path), str(preset))
                    self.assertFalse(res["success"])
                    self.assertEqual(res["error"]["code"], "timeout")
                    self.assertIs(res["outcome_unknown"], True)

                with patch.object(server.client.opener, "open", side_effect=ConnectionRefusedError("refused")):
                    res = server.premiere_session_info()
                    self.assertFalse(res["success"])
                    self.assertEqual(res["error"]["code"], "disconnected")
                    self.assertIs(res["outcome_unknown"], False)

                body = json.dumps({"success": False, "error": {"code": "busy", "message": "Busy"}, "outcome_unknown": True}).encode("utf-8")
                http_err = HTTPError("http://127.0.0.1:8768/call", 409, "Conflict", {}, io.BytesIO(body))
                try:
                    with patch.object(server.client.opener, "open", side_effect=http_err):
                        res = server.premiere_session_info()
                        self.assertFalse(res["success"])
                        self.assertEqual(res["error"]["code"], "busy")
                        self.assertIs(res["outcome_unknown"], True)
                finally:
                    http_err.close()


if __name__ == "__main__":
    unittest.main()
