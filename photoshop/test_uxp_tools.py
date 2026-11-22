"""Tests for photoshop/uxp_tools.py MCP registration, gating, output verification, and parity tool calls."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parent.parent
PS_DIR = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(PS_DIR) not in sys.path:
    sys.path.insert(0, str(PS_DIR))

import photoshop.uxp_tools as uxp_tools


class _MockMCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn
        return decorator


EXPECTED_UXP_TOOLS = {
    "photoshop_uxp_status",
    "photoshop_uxp_get_session_info",
    "photoshop_uxp_get_document_info",
    "photoshop_uxp_get_selection_info",
    "photoshop_uxp_create_document",
    "photoshop_uxp_open_document",
    "photoshop_uxp_save_document",
    "photoshop_uxp_export_image",
    "photoshop_uxp_activate_document",
    "photoshop_uxp_close_document",
    "photoshop_uxp_create_text_layer",
    "photoshop_uxp_create_solid_color_layer",
    "photoshop_uxp_create_group",
    "photoshop_uxp_update_layer",
    "photoshop_uxp_transform_layer",
    "photoshop_uxp_duplicate_layer",
    "photoshop_uxp_delete_layer",
    "photoshop_uxp_arrange_layer",
    "photoshop_uxp_select",
    "photoshop_uxp_layer_mask",
    "photoshop_uxp_undo",
}


class UxpToolsTests(unittest.IsolatedAsyncioTestCase):
    def test_register_uxp_tools_exposes_all_parity_tools(self):
        mock_mcp = _MockMCP()
        uxp_tools.register_uxp_tools(mock_mcp)
        self.assertEqual(set(mock_mcp.tools), EXPECTED_UXP_TOOLS)

    def test_real_fastmcp_registration_when_installed(self):
        try:
            from mcp.server.fastmcp import FastMCP
        except ImportError:
            self.skipTest("mcp package not installed in bare interpreter")
        mcp = FastMCP("photoshop-uxp-test")
        uxp_tools.register_uxp_tools(mcp)
        registered = set(mcp._tool_manager._tools.keys())
        self.assertEqual(registered, EXPECTED_UXP_TOOLS)

    def test_server_gates_uxp_tools_behind_env_flag(self):
        # Verify server.py only invokes register_uxp_tools inside PS_UXP_ENABLED == "1" guard
        server_src = (PS_DIR / "server.py").read_text(encoding="utf-8")
        self.assertIn('if os.environ.get("PS_UXP_ENABLED") == "1":', server_src)
        self.assertIn("register_uxp_tools(mcp)", server_src)

    async def test_export_image_and_save_document_output_verification(self):
        mock_mcp = _MockMCP()
        uxp_tools.register_uxp_tools(mock_mcp)

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "sub"
            target = out_dir / "preview.jpg"

            # 1. Host claims success but did not write file -> verification_failed
            with patch.object(uxp_tools, "call", new_callable=AsyncMock, return_value={"success": True, "file_path": str(target), "format": "jpg"}) as mocked_call:
                res_missing = await mock_mcp.tools["photoshop_uxp_export_image"](str(target), format="jpg")
            self.assertFalse(res_missing["success"])
            self.assertEqual(res_missing["error"]["code"], "verification_failed")
            self.assertEqual(mocked_call.await_args.kwargs.get("timeout"), 120)

            # 2. Host creates empty 0-byte file -> verification_failed
            async def write_empty(op, args, timeout=30):
                Path(args["file_path"]).write_bytes(b"")
                return {"success": True, "file_path": args["file_path"], "format": "jpg"}

            with patch.object(uxp_tools, "call", side_effect=write_empty):
                res_empty = await mock_mcp.tools["photoshop_uxp_export_image"](str(target), format="jpg")
            self.assertFalse(res_empty["success"])
            self.assertEqual(res_empty["error"]["code"], "verification_failed")

            # 3. Host writes real non-empty file -> verified=True + file_size_bytes
            async def write_real(op, args, timeout=30):
                Path(args["file_path"]).write_bytes(b"\xff\xd8\xff\xe0jpeg-bytes")
                return {"success": True, "file_path": args["file_path"], "format": "jpg", "width": 100, "height": 50}

            with patch.object(uxp_tools, "call", side_effect=write_real):
                res_ok = await mock_mcp.tools["photoshop_uxp_export_image"](str(target), format="jpg")
            self.assertTrue(res_ok["success"])
            self.assertTrue(res_ok["verified"])
            self.assertEqual(res_ok["file_size_bytes"], 14)

            # 4. Pre-existing file left unchanged by host -> verification_failed
            with patch.object(uxp_tools, "call", new_callable=AsyncMock, return_value={"success": True, "file_path": str(target), "format": "jpg"}):
                res_unchanged = await mock_mcp.tools["photoshop_uxp_export_image"](str(target), format="jpg")
            self.assertFalse(res_unchanged["success"])
            self.assertEqual(res_unchanged["error"]["code"], "verification_failed")

            # 5. Unsafe output paths rejected before host call
            for unsafe in ("relative.jpg", r"\\server\share\x.jpg", r"\\?\C:\x.jpg", str(out_dir / "CON.jpg")):
                with patch.object(uxp_tools, "call", new_callable=AsyncMock) as no_call:
                    bad = await mock_mcp.tools["photoshop_uxp_export_image"](unsafe, format="jpg")
                self.assertFalse(bad["success"])
                self.assertEqual(bad["error"]["code"], "validation_error")
                no_call.assert_not_called()

            # 6. save_document normalizes extension and verifies output
            psd_target = out_dir / "doc.png"
            async def write_psd(op, args, timeout=30):
                self.assertTrue(args["file_path"].endswith(".psd"))
                Path(args["file_path"]).write_bytes(b"8BPSdata")
                return {"success": True, "file_path": args["file_path"], "format": "psd"}

            with patch.object(uxp_tools, "call", side_effect=write_psd):
                saved = await mock_mcp.tools["photoshop_uxp_save_document"](str(psd_target), format="psd")
            self.assertTrue(saved["success"])
            self.assertTrue(saved["verified"])

    async def test_parity_tools_forward_correct_operations_and_args(self):
        mock_mcp = _MockMCP()
        uxp_tools.register_uxp_tools(mock_mcp)
        ok = {"success": True}
        with patch.object(uxp_tools, "call", new_callable=AsyncMock, return_value=ok) as mocked_call:
            await mock_mcp.tools["photoshop_uxp_get_selection_info"](document_id=2)
            mocked_call.assert_awaited_with("selection_info", {"document_id": 2})

            await mock_mcp.tools["photoshop_uxp_create_document"](800, 600, "Banner", "rgb", 72, "white")
            mocked_call.assert_awaited_with(
                "create_document",
                {"width": 800, "height": 600, "name": "Banner", "mode": "rgb", "resolution": 72, "fill": "white"},
            )

            await mock_mcp.tools["photoshop_uxp_update_layer"](1, 2, blend_mode="color", fill_opacity=50, clipped=True, select=True)
            mocked_call.assert_awaited_with(
                "update_layer",
                {"document_id": 1, "layer_id": 2, "fill_opacity": 50, "blend_mode": "color", "clipped": True, "select": True},
            )

            await mock_mcp.tools["photoshop_uxp_arrange_layer"](2, "above", target_layer_id=3, document_id=1)
            mocked_call.assert_awaited_with(
                "arrange_layer",
                {"layer_id": 2, "placement": "above", "target_layer_id": 3, "document_id": 1},
            )

            await mock_mcp.tools["photoshop_uxp_undo"](steps=2, redo=False, document_id=1)
            mocked_call.assert_awaited_with("undo", {"steps": 2, "redo": False, "document_id": 1})


if __name__ == "__main__":
    unittest.main()
