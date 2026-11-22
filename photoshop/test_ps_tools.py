"""Unit tests for Photoshop COM/ExtendScript R1 fixes (F2.2–F2.6) and lib.jsx helpers.

Run: python -B -m unittest discover -s photoshop -p "test_*.py" -v
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_server_runtime import load_server


server = load_server()
LIB_JSX_PATH = Path(__file__).with_name("lib.jsx")


class HelperAndLexicalScannerTests(unittest.TestCase):
    def test_has_top_level_return_matrix(self):
        should_be_false = [
            "",
            "1 + 1",
            "// return 1\n1 + 1",
            "/* return 1 */\n42",
            "'return 1'; 42",
            '"return"; 42',
            "/return/i.test('x')",
            "var a = 1 / 2; // return\na",
            "obj.return",
            "var x = { return: 1 }; x.return",
            "function f() { return 1; } f();",
            "var g = function(a) { return a * 2; }; g(3);",
            "var h = function named() { if (true) { return 5; } }; h();",
            "(function() { return 7; })();",
            "if (x) /return/.test('return')",
            "while (false) /return/.test('x')",
            "for (var i = 0; i < 1; i++) /return/.test('x')",
            "with (obj) /return/.test('x')",
            "if (a && (b || c())) /return/.test('x')",
            "a() / return_var",
        ]
        for script in should_be_false:
            with self.subTest(script=script):
                self.assertFalse(server._has_top_level_return(script))

        should_be_true = [
            "return 42;",
            "var x = 1; return x;",
            "if (true) { return 42; }",
            "try { return 1; } finally {}",
            "(function(){ return 1; })(); return 2;",
            "var r = /a\\/b/; return r.source;",
            "var x = (a + b) / c; return x;",
            "/* comment */ return /* inline */ 9;",
            "var o = { function: 1 }; if (true) { return 42; }",
            "obj.function; return 1;",
            "if (x) return 42;",
        ]
        for script in should_be_true:
            with self.subTest(script=script):
                self.assertTrue(server._has_top_level_return(script))

    def test_prepare_output_path_normalizes_extensions_and_creates_parents(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            nested_dir = root_path / "nested" / "sub"
            p1 = server._prepare_output_path(str(nested_dir / "shot.JPG"), "jpg")
            self.assertEqual(p1.name, "shot.jpg")
            self.assertTrue(nested_dir.is_dir())

            p2 = server._prepare_output_path(str(nested_dir / "shot.jpeg"), "jpg")
            self.assertEqual(p2.name, "shot.jpg")

            p3 = server._prepare_output_path(str(nested_dir / "shot"), "jpg")
            self.assertEqual(p3.name, "shot.jpg")

            p4 = server._prepare_output_path(str(nested_dir / "shot.png"), "jpg")
            self.assertEqual(p4.name, "shot.jpg")

            p5 = server._prepare_output_path(str(nested_dir / "comp.v1"), "psd")
            self.assertEqual(p5.name, "comp.v1.psd")

            for webp_in in ("shot.jpg", "shot.PNG", "shot.WEBP", "shot"):
                pw = server._prepare_output_path(str(nested_dir / webp_in), "webp")
                self.assertEqual(pw.name, "shot.webp")

            dir_with_ext = root_path / "folder.jpg"
            dir_with_ext.mkdir()
            with self.assertRaises(ValueError):
                server._prepare_output_path(str(dir_with_ext), "jpg")

            existing_dir = root_path / "adir"
            existing_dir.mkdir()
            for bad_dir in [
                str(existing_dir),
                str(existing_dir) + "\\",
                str(existing_dir) + "/",
                str(root_path / "nonexistent_dir") + "\\",
                str(root_path / "nonexistent_dir") + "/",
            ]:
                with self.assertRaises(ValueError, msg=bad_dir):
                    server._prepare_output_path(bad_dir, "webp")

            for bad in [
                "",
                "   ",
                "a\x00b.jpg",
                r"\\?\C:\temp\a.jpg",
                r"\\.\C:\temp\a.jpg",
                "//?/C:/temp/a.jpg",
                "//./C:/temp/a.jpg",
                r"\\server\share\a.jpg",
                "//server/share/a.jpg",
                str(root_path / "ads.webp:secret"),
                "ads.jpg:stream",
                "C:/temp/out.png:zone",
                str(root_path / "CON.jpg"),
                str(root_path / "NUL"),
                str(root_path / "COM1.png"),
            ]:
                with self.assertRaises(ValueError, msg=bad):
                    server._prepare_output_path(bad, "jpg")

            old_cwd = os.getcwd()
            try:
                os.chdir(root_path)
                rel = server._prepare_output_path("rel_dir/shot.PNG", "jpg")
                self.assertTrue(rel.is_absolute())
                self.assertEqual(rel, root_path.resolve() / "rel_dir" / "shot.jpg")
            finally:
                os.chdir(old_cwd)

    def test_validate_input_file_path_rejects_bad_paths_and_accepts_regular_file(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            sample = root_path / "logo.png"
            sample.write_bytes(b"png")
            resolved = server._validate_input_file_path(str(sample))
            self.assertEqual(resolved, sample.resolve())

            for bad in [
                "",
                "   ",
                "a\x00b.png",
                r"\\?\C:\temp\a.png",
                r"\\.\C:\temp\a.png",
                "//?/C:/temp/a.png",
                "//./C:/temp/a.png",
                r"\\server\share\a.png",
                "//server/share/a.png",
                str(sample) + ":ads",
                str(root_path / "missing.png"),
                str(root_path),
            ]:
                with self.assertRaises(ValueError, msg=bad):
                    server._validate_input_file_path(bad)

    def test_m2c_validators_blend_quality_and_layer_styles(self):
        self.assertEqual(server._normalize_blend_mode("Color-Blend"), "colorblend")
        self.assertEqual(server._normalize_blend_mode("Behind", allow_fill_only=True), "behind")
        with self.assertRaises(ValueError):
            server._normalize_blend_mode("behind", allow_fill_only=False)
        with self.assertRaises(ValueError):
            server._normalize_blend_mode("bogus")

        self.assertEqual(server._resolve_output_quality("jpg", None, False), 10)
        self.assertEqual(server._resolve_output_quality("webp", None, False), 80)
        self.assertEqual(server._resolve_output_quality("webp", 95, True), 95)
        for bad_args in [
            ("jpg", 13, False),
            ("jpg", True, False),
            ("webp", 101, False),
            ("webp", -1, False),
            ("webp", 80, "yes"),
        ]:
            with self.assertRaises(ValueError, msg=str(bad_args)):
                server._resolve_output_quality(*bad_args)

        ds = server._validate_layer_style_params("drop_shadow", {"angle": -45, "distance": 12})
        self.assertEqual(ds["angle"], -45.0)
        self.assertEqual(ds["blend_mode"], "multiply")
        with self.assertRaises(ValueError):
            server._validate_layer_style_params("clear_styles", {"size": 1})
        with self.assertRaises(ValueError):
            server._validate_layer_style_params("stroke", {"size": 0})
        with self.assertRaises(ValueError):
            server._validate_layer_style_params("drop_shadow", {"blend_mode": "clear"})


def _strip_js_literals_and_comments(code: str) -> str:
    """Strip comments, string literals, and regex literals for static ES3 token checks."""
    out: list[str] = []
    n = len(code)
    i = 0
    can_regex = True
    prev_kw_set = {"return", "throw", "case", "in", "instanceof", "typeof", "void", "delete", "new", "else", "do"}
    paren_kws = {"if", "while", "for", "with"}
    paren_stack: list[bool] = []
    pending_paren = False
    while i < n:
        ch = code[i]
        if ch in " \t\r\n":
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and code[i + 1] == "/":
            nl = code.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            out.append("\n")
            continue
        if ch == "/" and i + 1 < n and code[i + 1] == "*":
            end = code.find("*/", i + 2)
            i = n if end == -1 else end + 2
            out.append(" ")
            continue
        if ch in ("'", '"'):
            q = ch
            i += 1
            while i < n:
                if code[i] == "\\":
                    i += 2
                    continue
                if code[i] == q:
                    i += 1
                    break
                i += 1
            out.append(" STR ")
            can_regex = False
            pending_paren = False
            continue
        if ch == "/" and can_regex:
            i += 1
            in_cls = False
            while i < n:
                rc = code[i]
                if rc == "\\":
                    i += 2
                    continue
                if rc == "[":
                    in_cls = True
                elif rc == "]" and in_cls:
                    in_cls = False
                elif rc == "/" and not in_cls:
                    i += 1
                    break
                elif rc in "\r\n":
                    break
                i += 1
            while i < n and (code[i].isalnum() or code[i] == "_"):
                i += 1
            out.append(" REGEX ")
            can_regex = False
            pending_paren = False
            continue
        if ch.isalpha() or ch in ("_", "$"):
            start = i
            i += 1
            while i < n and (code[i].isalnum() or code[i] in ("_", "$")):
                i += 1
            ident = code[start:i]
            out.append(ident)
            pending_paren = ident in paren_kws
            can_regex = ident in prev_kw_set
            continue
        if ch == "(":
            paren_stack.append(pending_paren)
            pending_paren = False
            can_regex = True
            out.append(ch)
            i += 1
            continue
        if ch == ")":
            can_regex = paren_stack.pop() if paren_stack else False
            pending_paren = False
            out.append(ch)
            i += 1
            continue
        if ch in ("]", "."):
            can_regex = False
            pending_paren = False
            out.append(ch)
            i += 1
            continue
        out.append(ch)
        can_regex = True
        pending_paren = False
        i += 1
    return "".join(out)


class ToolsValidationAndJsxTests(unittest.IsolatedAsyncioTestCase):
    async def test_update_layer_validation_and_jsx_guards(self):
        for bad_kwargs in [
            {"opacity": -1},
            {"opacity": 100.1},
            {"opacity": float("nan")},
            {"opacity": True},
            {"fill_opacity": -0.1},
            {"fill_opacity": 101},
            {"fill_opacity": False},
            {"name": ""},
            {"name": "bad\nname"},
            {"blend_mode": "   "},
            {"text": 123},
            {"visible": "yes"},
            {"clipped": 1},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_update_layer(**bad_kwargs)
            self.assertFalse(res["success"], bad_kwargs)

        captured = {}

        async def fake_jsx(title, body, args=None, history=False, timeout=120):
            captured.update(title=title, body=body, args=args, history=history)
            return {"success": True, "layer": {}}

        with patch.object(server, "jsx", side_effect=fake_jsx):
            res = await server.photoshop_update_layer(layer="12", blend_mode="color", opacity=50)
        self.assertTrue(res["success"])
        self.assertIn('COLOR: "COLORBLEND"', captured["body"])
        self.assertIn('ADD: "LINEARDODGE"', captured["body"])
        self.assertIn('LINEARDODGEADD: "LINEARDODGE"', captured["body"])
        self.assertIn('BlendMode.PASSTHROUGH && l.typename != "LayerSet"', captured["body"])
        self.assertIn('l.typename == "LayerSet"', captured["body"])
        self.assertIn("l.isBackgroundLayer", captured["body"])
        self.assertLess(captured["body"].index("l.name = ARGS.name"), captured["body"].index("l.isBackgroundLayer"))

    async def test_subject_masks_validation_jsx_and_temp_cleanup(self):
        for bad_kwargs in [
            {"boxes": []},
            {"boxes": ["not_a_dict"]},
            {"boxes": [{"rect": [0, 0, 0, 10]}]},
            {"boxes": [{"rect": [10, 0, 5, 10]}]},
            {"boxes": [{"rect": [0, 10, 20, 10]}]},
            {"boxes": [{"rect": [0, 0, 10]}]},
            {"boxes": [{"rect": [0, 0, float("nan"), 10]}]},
            {"boxes": [{"rect": [0, 0, 10, 10], "color": [256, 0, 0]}]},
            {"boxes": [{"rect": [0, 0, 10, 10], "z": True}]},
            {"boxes": [{"rect": [0, 0, 10, 10], "name": 123}]},
            {"boxes": [{"rect": [0, 0, 10, 10], "desc": ["bad"]}]},
            {"boxes": [{"rect": [0, 0, 10, 10], "group": "bad\nname"}]},
            {"boxes": [{"rect": [0, 0, 10, 10]}], "opacity": 101},
            {"boxes": [{"rect": [0, 0, 10, 10]}], "expand": -1},
            {"boxes": [{"rect": [0, 0, 10, 10]}], "seam": -0.5},
            {"boxes": [{"rect": [0, 0, 10, 10]}], "group_name": " "},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_subject_masks(**bad_kwargs)
            self.assertFalse(res["success"], bad_kwargs)

        captured = {}
        seen_paths: list[Path] = []

        async def fake_jsx(title, body, args=None, history=False, timeout=120):
            captured.update(title=title, body=body, args=args, history=history)
            return {"success": True, "masks": [], "errors": [], "occlusion": [], "stuck_together": [], "union": [0, 0, 100, 100]}

        async def fake_export(file_path, fmt="jpg", max_size=0, trim_transparent=False, region=None):
            p = Path(file_path)
            seen_paths.append(p)
            p.write_bytes(b"fake-jpg-bytes")
            return {"success": True, "file_path": str(p), "verified": True}

        fake_img = Mock(return_value="IMG_OBJ")
        with (
            patch.object(server, "jsx", side_effect=fake_jsx),
            patch.object(server, "photoshop_export_image", side_effect=fake_export),
            patch.object(server, "Image", fake_img),
        ):
            res = await server.photoshop_subject_masks([{"name": "Obj", "rect": [0, 0, 100, 100]}], preview=True)

        self.assertTrue(captured["history"])
        self.assertNotIn("applyFrom", captured["body"])
        self.assertNotIn('cTID("AppI")', captured["body"])
        self.assertNotIn("selection.copy()", captured["body"])
        self.assertNotIn("d.paste(", captured["body"])
        self.assertNotIn("c.selection.invert()", captured["body"])
        self.assertIn("No subject detected in box", captured["body"])
        self.assertIn('cTID("RvlS")', captured["body"])
        self.assertIn("finally", captured["body"])
        self.assertIn("B.rect[2] <= A.rect[0]", captured["body"])
        self.assertIn("B.rect[3] <= A.rect[1]", captured["body"])
        self.assertNotIn("A.rect[2] <= A.rect[0]", captured["body"])
        self.assertNotIn("A.rect[3] <= A.rect[1]", captured["body"])
        self.assertIn("__px(tb[2]) <= __px(tb[0])", captured["body"])
        self.assertIsInstance(res, list)
        self.assertEqual(res[1], "IMG_OBJ")
        fake_img.assert_called_once_with(data=b"fake-jpg-bytes", format="jpeg")
        self.assertEqual(len(seen_paths), 1)
        self.assertFalse(seen_paths[0].parent.exists(), "TemporaryDirectory must be cleaned up")

        # Export failure also cleans up TemporaryDirectory
        seen_paths.clear()

        async def failing_export(file_path, *args, **kwargs):
            seen_paths.append(Path(file_path))
            return {"success": False, "error": "export failed"}

        with (
            patch.object(server, "jsx", side_effect=fake_jsx),
            patch.object(server, "photoshop_export_image", side_effect=failing_export),
        ):
            res_fail = await server.photoshop_subject_masks([{"name": "Obj", "rect": [0, 0, 100, 100]}], preview=True)
        self.assertEqual(res_fail["preview_error"], "export failed")
        self.assertFalse(seen_paths[0].parent.exists())

    async def test_save_document_extension_normalization_and_unsaved_guard(self):
        with tempfile.TemporaryDirectory() as root:
            raw_path = str(Path(root) / "nested" / "Shot.PNG")
            captured = {}

            async def fake_jsx(title, body, args=None, history=False, timeout=120):
                captured.update(body=body, args=args)
                out = Path(args["file_path"])
                out.write_bytes(b"jpeg-bytes")
                return {"success": True, "file_path": str(out), "format": args["format"]}

            with patch.object(server, "jsx", side_effect=fake_jsx):
                res = await server.photoshop_save_document(raw_path, format="jpg", quality=9)

            self.assertTrue(res["success"])
            self.assertTrue(res["verified"])
            self.assertTrue(captured["args"]["file_path"].endswith("Shot.jpg"))
            self.assertTrue(Path(captured["args"]["file_path"]).is_file())
            self.assertIn("d.fullName", captured["body"])
            self.assertIn('d.duplicate("mcp_save_tmp", true)', captured["body"])
            self.assertIn("app.backgroundColor = __rgb(255, 255, 255)", captured["body"])

        with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
            err = await server.photoshop_save_document("", format="jpg")
            self.assertFalse(err["success"])
            for bad_q in (-1, 13, True, 10.5):
                q_err = await server.photoshop_save_document(str(Path(root) / "q.jpg"), format="jpg", quality=bad_q)
                self.assertFalse(q_err["success"], bad_q)

    async def test_export_image_region_validation_and_jsx_guards(self):
        for bad_kwargs in [
            {"file_path": "out.jpg", "region": [0, 0, 10]},
            {"file_path": "out.jpg", "region": [10, 10, 10, 20]},
            {"file_path": "out.jpg", "region": [0, 20, 10, 20]},
            {"file_path": "out.jpg", "region": [True, 0, 10, 10]},
            {"file_path": "out.jpg", "region": [0, 0, float("inf"), 10]},
            {"file_path": "out.jpg", "max_size": -1},
            {"file_path": "out.jpg", "quality": True},
            {"file_path": "out.jpg", "quality": -1},
            {"file_path": "out.jpg", "quality": 13},
            {"file_path": "out.jpg", "quality": 10.5},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_export_image(**bad_kwargs)
            self.assertFalse(res["success"], bad_kwargs)

        with tempfile.TemporaryDirectory() as root:
            captured = {}

            async def fake_jsx(title, body, args=None, history=False, timeout=120):
                captured.update(body=body, args=args)
                out = Path(args["file_path"])
                out.write_bytes(b"jpg-bytes")
                return {"success": True, "file_path": str(out), "format": "jpg", "width": 100, "height": 100}

            # Negative left/top pre-clamp coords (used by subject_masks) MUST be allowed
            with patch.object(server, "jsx", side_effect=fake_jsx):
                res = await server.photoshop_export_image(
                    str(Path(root) / "sub" / "preview.JPEG"),
                    format="jpg",
                    max_size=1600,
                    region=[-60, -60, 200, 200],
                )
            self.assertTrue(res["success"])
            self.assertTrue(res["verified"])
            self.assertTrue(captured["args"]["file_path"].endswith("preview.jpg"))
            self.assertIn("region is outside document bounds", captured["body"])
            self.assertIn("Math.max(1, Math.round", captured["body"])
            self.assertIn("DocumentMode.BITMAP", captured["body"])
            self.assertIn("app.backgroundColor = __rgb(255, 255, 255)", captured["body"])
            self.assertIn("app.backgroundColor = prevBg", captured["body"])
            self.assertLess(captured["body"].index("d.flatten()"), captured["body"].index("o = new JPEGSaveOptions()"))

    async def test_close_document_guards_unsaved_when_save_true(self):
        with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
            res = await server.photoshop_close_document(save="yes")  # type: ignore[arg-type]
        self.assertFalse(res["success"])

        captured = {}

        async def fake_jsx(title, body, args=None, history=False, timeout=120):
            captured.update(body=body, args=args)
            return {"success": True, "closed": "doc.psd"}

        with patch.object(server, "jsx", side_effect=fake_jsx):
            res = await server.photoshop_close_document(save=True)
        self.assertTrue(res["success"])
        self.assertIn("d.fullName", captured["body"])
        self.assertIn("has never been saved", captured["body"])

    async def test_composite_object_validation_jsx_and_temp_cleanup(self):
        for bad_kwargs in [
            {"layer": ""},
            {"layer": "obj", "width": 0},
            {"layer": "obj", "contact_opacity": 101},
            {"layer": "obj", "tone_strength": 1.5},
            {"layer": "obj", "noise": -1},
            {"layer": "obj", "blur": -1},
            {"layer": "obj", "corners": [[0, 0], [1, 0], [1, 1]]},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_composite_object(**bad_kwargs)
            self.assertFalse(res["success"], bad_kwargs)

        captured = {}
        seen_paths: list[Path] = []

        async def fake_jsx(title, body, args=None, history=False, timeout=120):
            captured.update(body=body, args=args)
            return {"success": True, "bounds": {"left": 10, "top": 10, "right": 50, "bottom": 50}}

        async def fake_export(file_path, fmt="jpg", max_size=0, trim_transparent=False, region=None):
            p = Path(file_path)
            seen_paths.append(p)
            p.write_bytes(b"fake-png-bytes")
            return {"success": True, "file_path": str(p), "verified": True}

        fake_img = Mock(return_value="PNG_IMG")
        with (
            patch.object(server, "jsx", side_effect=fake_jsx),
            patch.object(server, "photoshop_export_image", side_effect=fake_export),
            patch.object(server, "Image", fake_img),
        ):
            res = await server.photoshop_composite_object("obj", preview=True)

        self.assertIn("src.isBackgroundLayer", captured["body"])
        self.assertIn("R <= 0 || B <= 0 || L >= W || T >= H", captured["body"])
        self.assertIn("!__selectAlpha(obj)", captured["body"])
        self.assertIn("DocumentMode.GRAYSCALE", captured["body"])
        self.assertIsInstance(res, list)
        self.assertEqual(res[1], "PNG_IMG")
        fake_img.assert_called_once_with(data=b"fake-png-bytes", format="png")
        self.assertFalse(seen_paths[0].parent.exists())

    async def test_get_selection_info_distinguishes_error_vs_empty(self):
        captured = {}

        async def fake_jsx(title, body, args=None, history=False, timeout=120):
            captured.update(body=body)
            return {"success": True, "has_selection": False}

        with patch.object(server, "jsx", side_effect=fake_jsx), patch.dict(os.environ, {"PS_UXP_ENABLED": "0"}):
            res = await server.photoshop_get_selection_info()
        self.assertEqual(res, {"success": True, "has_selection": False})
        self.assertIn("num === 8800", captured["body"])
        self.assertIn("no such element", captured["body"])
        self.assertIn("num === 9 || num === 8007", captured["body"])
        self.assertIn("throw e;", captured["body"])

    async def test_create_document_and_rgb_tools_validation(self):
        for bad_doc in [
            {"width": 0},
            {"width": True},
            {"width": 300001},
            {"height": -5},
            {"resolution": 0},
            {"resolution": float("nan")},
            {"resolution": True},
            {"name": "   "},
            {"name": "bad\x00name"},
            {"mode": "hsb"},
            {"fill": "black"},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_create_document(**bad_doc)
            self.assertFalse(res["success"], bad_doc)

        for bad_text in [
            {"text": "hi", "size": 0},
            {"text": "hi", "size": float("inf")},
            {"text": "hi", "color_r": -1},
            {"text": "hi", "color_g": 256},
            {"text": "hi", "color_b": True},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_create_text_layer(**bad_text)
            self.assertFalse(res["success"], bad_text)

        for bad_solid in [
            {"color_r": 256},
            {"color_g": -1},
            {"color_b": float("nan")},
            {"name": ""},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_create_solid_color_layer(**bad_solid)
            self.assertFalse(res["success"], bad_solid)

    async def test_transform_place_group_duplicate_delete_arrange_select_execute(self):
        # transform_layer & place_image bounds + conflict
        for bad_tf in [
            {"width": 0},
            {"height": -1},
            {"scale_percent": 0},
            {"scale_percent": 50, "width": 100},
            {"scale_percent": 50, "height": 100},
            {"x": float("nan")},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                self.assertFalse((await server.photoshop_transform_layer(**bad_tf))["success"], bad_tf)

        with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
            self.assertFalse((await server.photoshop_place_image("a.png", width=0))["success"])
            self.assertFalse((await server.photoshop_create_group(""))["success"])
            self.assertFalse((await server.photoshop_create_group("G", ["", "a"]))["success"])
            self.assertFalse((await server.photoshop_delete_layer(""))["success"])
            self.assertFalse((await server.photoshop_delete_layer("   "))["success"])
            self.assertFalse((await server.photoshop_select("rect", width=0, height=10))["success"])
            self.assertFalse((await server.photoshop_select("all", feather=-1))["success"])
            self.assertFalse((await server.photoshop_execute_jsx("1+1", timeout_seconds=-1))["success"])
            self.assertFalse((await server.photoshop_execute_jsx("1+1", timeout_seconds=float("nan")))["success"])
            self.assertFalse((await server.photoshop_arrange_layer("", "top"))["success"])
            self.assertFalse((await server.photoshop_arrange_layer("   ", "top"))["success"])
            self.assertFalse((await server.photoshop_arrange_layer("L1", "invalid"))["success"])  # type: ignore[arg-type]
            self.assertFalse((await server.photoshop_arrange_layer("L1", "below", 123))["success"])  # type: ignore[arg-type]

        # Direct JSX guard assertions for arrange_layer, delete_layer, create_group, and select("layer_pixels")
        guard_bodies = {}

        async def fake_guard_jsx(title, body, args=None, history=False, timeout=120):
            guard_bodies[title] = body
            return {"success": True, "layer": {}, "group": {}, "deleted": {}, "has_selection": True, "bounds": {}}

        with patch.object(server, "jsx", side_effect=fake_guard_jsx):
            await server.photoshop_arrange_layer("L1", "below", "Background")
            await server.photoshop_delete_layer("L1")
            await server.photoshop_create_group("G", ["L1"])
            await server.photoshop_select("layer_pixels", layer="L1", feather=2, combine="add")

        arr_body = guard_bodies["Sắp xếp layer"]
        self.assertIn("l.isBackgroundLayer", arr_body)
        self.assertIn('p == "below" && t.isBackgroundLayer', arr_body)
        self.assertIn("!__has(ARGS.target)", arr_body)
        self.assertIn("cur.id == l.id", arr_body)
        self.assertIn('t.typename != "LayerSet"', arr_body)
        self.assertIn("d.layers[d.layers.length - 2].id != l.id", arr_body)

        del_body = guard_bodies["Xoá layer"]
        self.assertIn("l.isBackgroundLayer", del_body)
        self.assertIn("d.layers.length <= 1", del_body)

        grp_body = guard_bodies["Tạo group"]
        self.assertIn("item.isBackgroundLayer", grp_body)
        self.assertIn("seenIds[item.id]", grp_body)
        self.assertIn("seenIds[cur.id]", grp_body)

        sel_body = guard_bodies["Vùng chọn"]
        self.assertIn("__selectAlpha(tgt)", sel_body)
        self.assertIn("d.selection.feather", sel_body)
        self.assertIn("prevCh.remove()", sel_body)
        self.assertIn("newCh.remove()", sel_body)
        self.assertIn("d.activeChannels = d.componentChannels", sel_body)

        # duplicate_layer to_document history=False + __suspend(t, ...)
        dup_calls = []

        async def fake_dup_jsx(title, body, args=None, history=False, timeout=120):
            dup_calls.append((body, args, history))
            return {"success": True, "layer": {}}

        with patch.object(server, "jsx", side_effect=fake_dup_jsx):
            await server.photoshop_duplicate_layer("L1", to_document="Target.psd")
            await server.photoshop_duplicate_layer("L1", to_document="")
        self.assertFalse(dup_calls[0][2])
        self.assertIn("__suspend(t,", dup_calls[0][0])
        self.assertTrue(dup_calls[1][2])

        # execute_jsx wrap flag
        exec_calls = []

        async def fake_exec_jsx(title, body, args=None, history=False, timeout=120):
            exec_calls.append((body, args))
            return {"success": True, "result": 42}

        with patch.object(server, "jsx", side_effect=fake_exec_jsx):
            await server.photoshop_execute_jsx("// return x\n1 + 1")
            await server.photoshop_execute_jsx("return 42;")
        self.assertFalse(exec_calls[0][1]["wrap"])
        self.assertTrue(exec_calls[1][1]["wrap"])

    async def test_f27_create_adjustment_layer_validation_and_jsx_guards(self):
        for bad_kwargs in [
            {"adjustment_type": "unknown_adj"},
            {"adjustment_type": "curves", "opacity": -1},
            {"adjustment_type": "curves", "opacity": 100.5},
            {"adjustment_type": "curves", "opacity": True},
            {"adjustment_type": "curves", "clipped": "yes"},
            {"adjustment_type": "curves", "name": "bad\nname"},
            {"adjustment_type": "curves", "layer": "bad\x00layer"},
            {"adjustment_type": "curves", "params": "not_dict"},
            {"adjustment_type": "curves", "params": {"unknown": 1}},
            {"adjustment_type": "curves", "params": {"points": [[0, 0]]}},
            {"adjustment_type": "curves", "params": {"points": [[0, 0], [0, 128], [255, 255]]}},
            {"adjustment_type": "curves", "params": {"points": [[0, 0], [256, 255]]}},
            {"adjustment_type": "curves", "params": {"points": [[0, 0], [255, 255]], "channels": {"red": [[0, 0], [255, 255]]}}},
            {"adjustment_type": "levels", "params": {"input_black": 200, "input_white": 200}},
            {"adjustment_type": "levels", "params": {"gamma": 0.05}},
            {"adjustment_type": "levels", "params": {"channels": {"red": {"input_black": 0}}, "gamma": 1.0}},
            {"adjustment_type": "hue_saturation", "params": {"hue": 200, "colorize": False}},
            {"adjustment_type": "hue_saturation", "params": {"saturation": -10, "colorize": True}},
            {"adjustment_type": "hue_saturation", "params": {"colorize": True, "ranges": {"reds": {"hue": 10}}}},
            {"adjustment_type": "color_balance", "params": {"shadows": [0, 0]}},
            {"adjustment_type": "color_balance", "params": {"midtones": [101, 0, 0]}},
            {"adjustment_type": "brightness_contrast", "params": {"brightness": 151}},
            {"adjustment_type": "brightness_contrast", "params": {"contrast": -51, "use_legacy": False}},
            {"adjustment_type": "brightness_contrast", "params": {"brightness": 120, "use_legacy": True}},
            {"adjustment_type": "vibrance", "params": {"vibrance": 101}},
            {"adjustment_type": "black_and_white", "params": {"green": 301}},
            {"adjustment_type": "black_and_white", "params": {"use_tint": False, "tint_color": [255, 0, 0]}},
            {"adjustment_type": "black_and_white", "params": {"tint_color": [256, 0, 0]}},
            {"adjustment_type": "exposure", "params": {"offset": 0.6}},
            {"adjustment_type": "exposure", "params": {"gamma": 0.0}},
            {"adjustment_type": "gradient_map", "params": {"stops": [{"color": [0, 0, 0], "location": 0}]}},
            {"adjustment_type": "gradient_map", "params": {"stops": [{"color": [0, 0, 0], "location": -1}, {"color": [255, 255, 255], "location": 100}]}},
            {"adjustment_type": "gradient_map", "params": {"stops": [{"color": [0, 0, 0], "location": 0, "midpoint": 4}, {"color": [255, 255, 255], "location": 100}]}},
            {"adjustment_type": "photo_filter", "params": {"preset": "bad_preset"}},
            {"adjustment_type": "photo_filter", "params": {"preset": "warming_85", "color": [255, 0, 0]}},
            {"adjustment_type": "photo_filter", "params": {"density": 0}},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_create_adjustment_layer(**bad_kwargs)
            self.assertFalse(res["success"], bad_kwargs)

        captured = {}

        async def fake_jsx(title, body, args=None, history=False, timeout=120):
            captured.update(title=title, body=body, args=args, history=history)
            return {"success": True, "adjustment_type": args["adjustment_type"], "layer": {"id": 1}}

        with patch.object(server, "jsx", side_effect=fake_jsx):
            for adj in server._ADJUSTMENT_TYPES:
                res = await server.photoshop_create_adjustment_layer(adj, clipped=True, opacity=80, layer="L1")
                self.assertTrue(res["success"], adj)
                self.assertTrue(captured["history"])
                self.assertIn("anchor.isBackgroundLayer", captured["body"])
                self.assertIn("DocumentMode.BITMAP", captured["body"])
                self.assertIn('cTID("Grn ")', captured["body"])
                self.assertNotIn('sTID("green")', captured["body"])
                self.assertIn('cTID("LbCl")', captured["body"])
                self.assertIn("sc.lab.l", captured["body"])

    async def test_f28_geometry_tools_validation_and_jsx_guards(self):
        # resize_image
        for bad in [
            {},
            {"width": 0},
            {"height": 300001},
            {"resolution": 0},
            {"resample": "lanczos"},
            {"resolution": 300, "width": 100, "resample": "none"},
            {"width": 100, "height": 200, "constrain_proportions": True},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                self.assertFalse((await server.photoshop_resize_image(**bad))["success"], bad)

        # resize_canvas
        for bad in [
            {},
            {"width": 0, "relative": False},
            {"width": 100, "anchor": "center"},
            {"width": 100, "fill_color": [256, 0, 0]},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                self.assertFalse((await server.photoshop_resize_canvas(**bad))["success"], bad)

        # crop_document
        for bad in [
            {"left": 10, "top": 0, "right": 10, "bottom": 50},
            {"left": 0, "top": 20, "right": 50, "bottom": 10},
            {"left": 0, "top": 0, "right": 0.5, "bottom": 10},
            {"left": 0, "top": 0, "right": 10, "bottom": 10, "delete_cropped_pixels": "no"},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                self.assertFalse((await server.photoshop_crop_document(**bad))["success"], bad)

        # trim_document
        for bad in [
            {"based_on": "center"},
            {"top": False, "bottom": False, "left": False, "right": False},
            {"top": "yes"},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                self.assertFalse((await server.photoshop_trim_document(**bad))["success"], bad)

        # flip_rotate
        for bad in [
            {"target": "canvas"},
            {"target": "canvas", "direction": "horizontal", "angle": 90},
            {"target": "canvas", "layer": "L1", "direction": "horizontal"},
            {"target": "layer", "direction": "diagonal"},
            {"target": "layer", "angle": float("nan")},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                self.assertFalse((await server.photoshop_flip_rotate(**bad))["success"], bad)

        bodies = {}

        async def fake_jsx(title, body, args=None, history=False, timeout=120):
            bodies[title] = (body, args, history)
            return {"success": True, "document": {}, "layer": {}}

        with patch.object(server, "jsx", side_effect=fake_jsx):
            await server.photoshop_resize_image(width=800)
            await server.photoshop_resize_canvas(width=1200, anchor="top_left", fill_color=[255, 255, 255])
            await server.photoshop_crop_document(0, 0, 500, 400, delete_cropped_pixels=False)
            await server.photoshop_trim_document(based_on="transparent", top=True, bottom=False, left=True, right=False)
            await server.photoshop_flip_rotate(target="layer", layer="L1", direction="horizontal")

        self.assertTrue(bodies["Đổi kích thước ảnh"][2])
        canvas_body = bodies["Đổi kích thước canvas"][0]
        self.assertIn("__anchor(ARGS.anchor)", canvas_body)
        self.assertIn("prevBg = app.backgroundColor", canvas_body)
        self.assertIn("finally", canvas_body)
        crop_body = bodies["Cắt tài liệu"][0]
        self.assertIn("d.crop(bounds", crop_body)
        self.assertIn('cTID("Crop")', crop_body)
        self.assertIn('cTID("Dlt "), false', crop_body)
        trim_body = bodies["Cắt gọn viền"][0]
        self.assertIn("d.trim(tt, ARGS.top, ARGS.left, ARGS.bottom, ARGS.right)", trim_body)
        self.assertIn("d.layers[0].isBackgroundLayer", trim_body)

    async def test_f29_text_and_fonts_validation_and_jsx_guards(self):
        for bad in [
            {"limit": 0},
            {"limit": 1001},
            {"limit": True},
            {"query": "bad\x00q"},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                self.assertFalse((await server.photoshop_list_fonts(**bad))["success"], bad)

        for bad in [
            {},
            {"layer": "bad\n"},
            {"font": "   "},
            {"size": 0},
            {"color_r": 255, "color_g": 0},
            {"color_r": 256, "color_g": 0, "color_b": 0},
            {"leading": 0},
            {"leading": "manual"},
            {"tracking": -1001},
            {"faux_bold": "true"},
            {"anti_alias": "ultra"},
            {"justification": "top"},
            {"position_x": float("inf")},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                self.assertFalse((await server.photoshop_update_text_layer(**bad))["success"], bad)

        calls = []

        async def fake_jsx(title, body, args=None, history=False, timeout=120):
            calls.append((title, body, args, history))
            return {"success": True, "fonts": [], "layer": {}, "text_info": {}}

        with patch.object(server, "jsx", side_effect=fake_jsx):
            await server.photoshop_list_fonts(query="Arial", limit=50)
            await server.photoshop_update_text_layer("Title", text="Hi", font="ArialMT", size=36, leading="auto")

        self.assertFalse(calls[0][3], "photoshop_list_fonts must use history=False")
        txt_body = calls[1][1]
        self.assertTrue(calls[1][3], "photoshop_update_text_layer must use history=True")
        self.assertIn("__resolveFont(ARGS.font)", txt_body)
        self.assertIn("TypeUnits.POINTS", txt_body)
        self.assertIn("app.preferences.typeUnits = prevTU", txt_body)
        self.assertIn("__textInfo(l, d)", txt_body)
        self.assertIn("TextType.POINTTEXT", txt_body)

    async def test_f210_smart_rasterize_merge_filter_validation_and_jsx_guards(self):
        with tempfile.TemporaryDirectory() as root:
            img_file = Path(root) / "replacement.png"
            img_file.write_bytes(b"fake-png")

            for bad in [
                {"layer": "L1", "layers": ["L2"]},
                {"layers": []},
                {"layers": [""]},
            ]:
                with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                    self.assertFalse((await server.photoshop_convert_to_smart_object(**bad))["success"], bad)

            for bad_path in ["", str(Path(root) / "missing.png"), str(root), r"\\server\share\a.png", r"\\?\C:\a.png"]:
                with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                    self.assertFalse((await server.photoshop_replace_smart_object(bad_path))["success"], bad_path)

            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                self.assertFalse((await server.photoshop_rasterize_layer("L1", "invalid"))["success"])  # type: ignore[arg-type]
                self.assertFalse((await server.photoshop_merge_layers("bad_mode"))["success"])  # type: ignore[arg-type]
                self.assertFalse((await server.photoshop_merge_layers("merge_selected", layers=[]))["success"])
                self.assertFalse((await server.photoshop_merge_layers("merge_visible", layers=["L1"]))["success"])
                self.assertFalse((await server.photoshop_merge_layers("flatten_image", layer="L1"))["success"])

            for bad_filter in [
                {"filter_type": "unknown"},
                {"filter_type": "gaussian_blur", "params": {"radius": 0}},
                {"filter_type": "gaussian_blur", "params": {"unknown": 1}},
                {"filter_type": "motion_blur", "params": {"distance": 0}},
                {"filter_type": "unsharp_mask", "params": {"threshold": 256}},
                {"filter_type": "smart_sharpen", "params": {"radius": 65}},
                {"filter_type": "smart_sharpen", "params": {"remove": "box_blur"}},
                {"filter_type": "high_pass", "params": {"radius": 0.05}},
                {"filter_type": "add_noise", "params": {"distribution": "pink"}},
            ]:
                with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                    self.assertFalse((await server.photoshop_apply_filter(**bad_filter))["success"], bad_filter)

            bodies = {}

            async def fake_jsx(title, body, args=None, history=False, timeout=120):
                bodies[title] = (body, args, history)
                return {"success": True, "layer": {}, "is_smart_filter": False}

            with patch.object(server, "jsx", side_effect=fake_jsx):
                await server.photoshop_convert_to_smart_object(layers=["L1", "L2"])
                await server.photoshop_replace_smart_object(str(img_file), layer="SO")
                await server.photoshop_rasterize_layer("L1", target="layer_style")
                await server.photoshop_merge_layers("merge_selected", layers=["L1", "L2"])
                await server.photoshop_apply_filter("L1", filter_type="smart_sharpen", params={"amount": 120, "radius": 1.5})

            self.assertIn('sTID("newPlacedLayer")', bodies["Chuyển thành Smart Object"][0])
            self.assertIn('sTID("placedLayerReplaceContents")', bodies["Thay nội dung Smart Object"][0])
            rast_body = bodies["Rasterize layer"][0]
            self.assertIn('sTID("rasterizeLayer")', rast_body)
            self.assertIn('sTID("layerStyle")', rast_body)
            self.assertNotIn("RasterizeType.LAYERSTYLE", rast_body)
            self.assertIn("has no linked layers", rast_body)
            self.assertIn("already_rasterized: true", rast_body)
            self.assertIn('cTID("Mrg2")', bodies["Gộp layer"][0])
            flt_body = bodies["Áp dụng filter"][0]
            self.assertIn("l.applyUnSharpMask", flt_body)
            self.assertIn('sTID("smartSharpen")', flt_body)
            self.assertIn("l.applyHighPass", flt_body)
            self.assertIn("l.applyAddNoise", flt_body)
            self.assertIn("is_smart_filter", flt_body)

    async def test_f211_read_tools_validation_and_jsx_guards(self):
        for bad_kwargs in [
            {},
            {"x": 10},
            {"y": 10},
            {"x": 10, "y": 10, "region": [0, 0, 10, 10]},
            {"x": -1, "y": 10},
            {"x": True, "y": 10},
            {"x": 10, "y": float("nan")},
            {"region": [0, 0, 10]},
            {"region": [10, 0, 10, 20]},
            {"region": [0, 20, 10, 20]},
            {"region": [0, 0, True, 20]},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_sample_color(**bad_kwargs)
            self.assertFalse(res["success"], bad_kwargs)

        for bad_hist in [
            {"channel": ""},
            {"channel": "bad\nch"},
            {"include_bins": "yes"},
            {"bins_count": 0},
            {"bins_count": 257},
            {"bins_count": True},
            {"bins_count": 16.5},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_get_histogram(**bad_hist)
            self.assertFalse(res["success"], bad_hist)

        for bad_lim in (0, -1, 1001, True, 10.5):
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_get_history(limit=bad_lim)
            self.assertFalse(res["success"], bad_lim)

        for bad_layer in (123, "bad\x00layer"):
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_get_layer_details(layer=bad_layer)
            self.assertFalse(res["success"], bad_layer)

        captured: list[tuple[str, str, dict, bool]] = []

        async def fake_jsx(title, body, args=None, history=False, timeout=120):
            captured.append((title, body, args or {}, history))
            return {"success": True}

        with patch.object(server, "jsx", side_effect=fake_jsx):
            await server.photoshop_sample_color(x=10, y=20)
            await server.photoshop_sample_color(region=[0, 0, 50, 50])
            await server.photoshop_get_histogram(channel="composite", include_bins=True, bins_count=64)
            await server.photoshop_get_history(limit=50)
            await server.photoshop_get_layer_details("Box")

        self.assertTrue(all(h is False for _, _, _, h in captured))
        self.assertIn("colorSamplers.add", captured[0][1])
        self.assertIn("sampler.remove()", captured[0][1])
        self.assertIn("SaveOptions.DONOTSAVECHANGES", captured[1][1])
        self.assertIn("DocumentMode.BITMAP", captured[2][1])
        self.assertIn("BitsPerChannelType.THIRTYTWO", captured[2][1])
        self.assertIn("componentChannels", captured[2][1])
        self.assertIn("historyStates", captured[3][1])
        self.assertIn("__layerDetails", captured[4][1])

    async def test_f212_workflow_tools_and_webp_validation_and_jsx_guards(self):
        for bad_mod in [
            {"operation": "bogus", "radius": 5},
            {"operation": "expand", "radius": 0},
            {"operation": "expand", "radius": 501},
            {"operation": "feather", "radius": 1001},
            {"operation": "smooth", "radius": 1.5},
            {"operation": "smooth", "radius": True},
            {"operation": "border", "radius": 201},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_modify_selection(**bad_mod)
            self.assertFalse(res["success"], bad_mod)

        with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
            self.assertFalse((await server.photoshop_select_subject(sample_all_layers="yes"))["success"])  # type: ignore[arg-type]

        for bad_fill in [
            {"mode": "bogus"},
            {"mode": "color", "color_r": 10, "color_g": 20},
            {"mode": "color", "color_r": 256, "color_g": 0, "color_b": 0},
            {"mode": "foreground", "color_r": 10},
            {"mode": "pattern", "pattern_name": "   "},
            {"mode": "foreground", "opacity": 0},
            {"mode": "foreground", "opacity": 101},
            {"mode": "foreground", "opacity": True},
            {"mode": "foreground", "blend_mode": "invalid_bm"},
            {"mode": "foreground", "preserve_transparency": 1},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_fill_selection(**bad_fill)
            self.assertFalse(res["success"], bad_fill)

        for bad_style in [
            {"style_type": "bogus"},
            {"style_type": "drop_shadow", "params": ["bad"]},
            {"style_type": "drop_shadow", "replace": "yes"},
            {"style_type": "clear_styles", "params": {"size": 2}},
            {"style_type": "drop_shadow", "params": {"distance": -1}},
            {"style_type": "drop_shadow", "params": {"blend_mode": "behind"}},
            {"style_type": "stroke", "params": {"size": 0}},
            {"style_type": "stroke", "params": {"position": "diagonal"}},
            {"style_type": "outer_glow", "params": {"technique": "magic"}},
            {"style_type": "inner_glow", "params": {"source": "top"}},
            {"style_type": "color_overlay", "params": {"color": [300, 0, 0]}},
            {"style_type": "gradient_overlay", "params": {"stops": [{"color": [0, 0, 0], "location": 0}]}},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_set_layer_style(**bad_style)
            self.assertFalse(res["success"], bad_style)

        for bad_shape in [
            {"shape_type": "star", "bounds": [0, 0, 50, 50]},
            {"shape_type": "rectangle", "bounds": [0, 0, 50]},
            {"shape_type": "rectangle", "bounds": [50, 0, 50, 50]},
            {"shape_type": "ellipse", "bounds": [0, 50, 50, 10]},
            {"shape_type": "line", "bounds": [10, 10, 10, 10]},
            {"shape_type": "rounded_rectangle", "bounds": [0, 0, 50, 50], "corner_radius": -1},
            {"shape_type": "polygon", "bounds": [0, 0, 50, 50], "sides": 2},
            {"shape_type": "polygon", "bounds": [0, 0, 50, 50], "sides": True},
            {"shape_type": "rectangle", "bounds": [0, 0, 50, 50], "stroke_color": [0, 0, 0], "stroke_width": 0},
            {"shape_type": "rectangle", "bounds": [0, 0, 50, 50], "fill_color": [0, 256, 0]},
            {"shape_type": "rectangle", "bounds": [0, 0, 50, 50], "stroke_alignment": "diagonal"},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_create_shape_layer(**bad_shape)
            self.assertFalse(res["success"], bad_shape)

        for bad_align in [
            {},
            {"align": "diagonal"},
            {"distribute": "diagonal"},
            {"align": "left", "align_to": "artboard"},
            {"align": "left", "layers": []},
            {"align": "left", "layers": ["A", "A"]},
            {"align": "left", "layers": [" "]},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_align_layers(**bad_align)
            self.assertFalse(res["success"], bad_align)

        for bad_guide in [
            {"action": "bogus"},
            {"action": "list", "orientation": "horizontal"},
            {"action": "clear_all", "index": 0},
            {"action": "add", "orientation": "horizontal"},
            {"action": "add", "orientation": "horizontal", "position": -5},
            {"action": "add", "orientation": "horizontal", "position": 10, "index": 0},
            {"action": "remove"},
            {"action": "remove", "orientation": "vertical"},
            {"action": "remove", "index": 0, "orientation": "vertical", "position": 10},
            {"action": "remove", "index": True},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_manage_guides(**bad_guide)
            self.assertFalse(res["success"], bad_guide)

        for bad_el in [
            {"file_path": "out.png", "format": "bmp"},
            {"file_path": "out.jpg", "format": "jpg", "quality": 80},
            {"file_path": "out.webp", "format": "webp", "quality": 101},
            {"file_path": "out.webp", "format": "webp", "lossless": "yes"},
            {"file_path": "out.png", "format": "png", "max_size": -1},
            {"file_path": "out.png", "format": "png", "trim_transparent": "no"},
            {"file_path": r"\\server\share\x.png", "format": "png"},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                res = await server.photoshop_export_layer(**bad_el)
            self.assertFalse(res["success"], bad_el)

        # WebP validation on save_document & export_image
        for bad_webp in [
            {"format": "webp", "quality": 101},
            {"format": "webp", "quality": -1},
            {"format": "webp", "lossless": "yes"},
            {"format": "jpg", "quality": 80},
        ]:
            with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                self.assertFalse((await server.photoshop_export_image("out.webp", **bad_webp))["success"], bad_webp)
                self.assertFalse((await server.photoshop_save_document("out.webp", **bad_webp))["success"], bad_webp)

        with tempfile.TemporaryDirectory() as ads_root:
            existing_dir = Path(ads_root) / "adir"
            existing_dir.mkdir()
            for bad_out in [
                str(Path(ads_root) / "ads.webp:secret"),
                str(existing_dir) + "\\",
                str(existing_dir) + "/",
                str(existing_dir),
            ]:
                with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                    self.assertFalse((await server.photoshop_save_document(bad_out, format="webp"))["success"], bad_out)
                    self.assertFalse((await server.photoshop_export_image(bad_out, format="webp"))["success"], bad_out)
                    self.assertFalse((await server.photoshop_export_layer(bad_out, layer="L1", format="webp"))["success"], bad_out)

        with tempfile.TemporaryDirectory() as root:
            bodies: dict[str, tuple[str, dict, bool]] = {}
            guide_calls: list[bool] = []

            async def fake_jsx(title, body, args=None, history=False, timeout=120):
                bodies[title] = (body, args or {}, history)
                if title == "Quản lý Guides":
                    guide_calls.append(history)
                if args and "file_path" in args and args["file_path"]:
                    p = Path(args["file_path"])
                    p.write_bytes(b"RIFF\x04\x00\x00\x00WEBP")
                    return {"success": True, "file_path": str(p), "format": args.get("format", "webp")}
                return {"success": True}

            with patch.object(server, "jsx", side_effect=fake_jsx):
                await server.photoshop_modify_selection("border", 4)
                await server.photoshop_select_subject(sample_all_layers=True)
                await server.photoshop_fill_selection(mode="color", color_r=10, color_g=20, color_b=30)
                await server.photoshop_set_layer_style("Box", style_type="stroke", params={"size": 4, "color": [255, 0, 0]})
                await server.photoshop_create_shape_layer("polygon", [10, 10, 110, 110], sides=6, stroke_width=2)
                await server.photoshop_align_layers(["A", "B"], align="center_h", align_to="canvas")
                await server.photoshop_manage_guides("list")
                await server.photoshop_manage_guides("add", orientation="horizontal", position=100)
                res_el = await server.photoshop_export_layer(str(Path(root) / "layer.JPG"), layer="Box", format="webp", lossless=True)
                res_ei = await server.photoshop_export_image(str(Path(root) / "img.PNG"), format="webp")
                res_sd = await server.photoshop_save_document(str(Path(root) / "doc.JPG"), format="webp", quality=90)

            self.assertTrue(bodies["Tinh chỉnh vùng chọn"][2])
            self.assertIn("selectBorder", bodies["Tinh chỉnh vùng chọn"][0])
            self.assertIn("autoCutout", bodies["Chọn chủ thể"][0])
            self.assertIn('cTID("Fl  ")', bodies["Tô vùng chọn"][0])
            self.assertIn("l.allLocked || l.pixelsLocked", bodies["Tô vùng chọn"][0])
            self.assertIn('cTID("Lefx")', bodies["Đặt Layer Style"][0])
            self.assertIn('sTID("clearStyle")', bodies["Đặt Layer Style"][0])
            self.assertIn("keyOriginPolySides", bodies["Tạo Shape Layer"][0])
            self.assertIn("if (ARGS.name) d.activeLayer.name = ARGS.name;", bodies["Tạo Shape Layer"][0])
            self.assertIn('cTID("Algn")', bodies["Căn chỉnh layer"][0])
            self.assertIn('sTID("alignToCanvas")', bodies["Căn chỉnh layer"][0])
            self.assertEqual(guide_calls, [False, True])
            self.assertTrue(res_el["verified"])
            self.assertTrue(res_el["file_path"].endswith(".webp"))
            self.assertTrue(res_ei["verified"])
            self.assertEqual(bodies["export"][1]["quality"], 80)
            self.assertIn("__saveWebP", bodies["export"][0])
            self.assertTrue(res_sd["verified"])
            self.assertEqual(bodies["save"][1]["quality"], 90)
            self.assertIn("__saveWebP", bodies["save"][0])
            self.assertIn("tmp.trim(TrimType.TRANSPARENT)", bodies["Xuất layer"][0])
            self.assertIn("SaveOptions.DONOTSAVECHANGES", bodies["Xuất layer"][0])


@unittest.skipUnless(shutil.which("node"), "node required for lib.jsx VM syntax & behavior tests")
class NodeLibJsxTests(unittest.IsolatedAsyncioTestCase):
    def _run_node(self, script: str) -> str:
        proc = subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            self.fail(f"Node failed ({proc.returncode}):\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
        return proc.stdout.strip()

    def test_lib_jsx_parses_in_node_vm(self):
        out = self._run_node(
            f"const fs=require('fs'), vm=require('vm'); "
            f"new vm.Script(fs.readFileSync({json.dumps(str(LIB_JSX_PATH))}, 'utf8')); "
            f"console.log('OK');"
        )
        self.assertEqual(out, "OK")

    def test_lib_selmean_rgb_grayscale_cmyk_lab(self):
        js_harness = r"""
const fs = require('fs'), vm = require('vm');
function histOf(val) { const h = new Array(256).fill(0); h[val] = 100; return h; }
const sandbox = {
  DocumentMode: { RGB: 'RGB', GRAYSCALE: 'GRAYSCALE', CMYK: 'CMYK', LAB: 'LAB' },
  SolidColor: class {
    constructor() {
      const self = this;
      this.cmyk = { cyan: 0, magenta: 0, yellow: 0, black: 0 };
      this.lab = { l: 0, a: 0, b: 0 };
      this.rgb = {
        get red() {
          if (self.cmyk.cyan || self.cmyk.magenta || self.cmyk.yellow || self.cmyk.black) {
            return Math.round(255 * (1 - self.cmyk.cyan / 100) * (1 - self.cmyk.black / 100));
          }
          return Math.round(self.lab.l * 2.55);
        },
        get green() {
          if (self.cmyk.cyan || self.cmyk.magenta || self.cmyk.yellow || self.cmyk.black) {
            return Math.round(255 * (1 - self.cmyk.magenta / 100) * (1 - self.cmyk.black / 100));
          }
          return Math.round(self.lab.l * 2.55 + self.lab.a * 0.1);
        },
        get blue() {
          if (self.cmyk.cyan || self.cmyk.magenta || self.cmyk.yellow || self.cmyk.black) {
            return Math.round(255 * (1 - self.cmyk.yellow / 100) * (1 - self.cmyk.black / 100));
          }
          return Math.round(self.lab.l * 2.55 - self.lab.b * 0.1);
        }
      };
    }
  }
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(LIB_PATH, 'utf8'), sandbox);
const rgbDoc = { mode: 'RGB', componentChannels: [{histogram: histOf(10)}, {histogram: histOf(20)}, {histogram: histOf(30)}], channels: [{},{},{},{histogram: histOf(255)}] };
const grayDoc = { mode: 'GRAYSCALE', componentChannels: [{histogram: histOf(128)}], channels: [{histogram: histOf(128)}] };
const cmykDoc = { mode: 'CMYK', componentChannels: [{histogram: histOf(255)}, {histogram: histOf(255)}, {histogram: histOf(255)}, {histogram: histOf(0)}], channels: [] };
const labDoc = { mode: 'LAB', componentChannels: [{histogram: histOf(255)}, {histogram: histOf(128)}, {histogram: histOf(128)}], channels: [] };
console.log(JSON.stringify({
  rgb: sandbox.__selMean(rgbDoc),
  gray: sandbox.__selMean(grayDoc),
  cmyk: sandbox.__selMean(cmykDoc),
  lab: sandbox.__selMean(labDoc)
}));
""".replace("LIB_PATH", json.dumps(str(LIB_JSX_PATH)))
        res = json.loads(self._run_node(js_harness))
        self.assertEqual(res["rgb"], [10, 20, 30])
        self.assertEqual(res["gray"], [128, 128, 128])
        self.assertEqual(res["cmyk"], [0, 0, 0])
        self.assertEqual(res["lab"], [255, 255, 255])

    def test_lib_select_alpha_and_transform(self):
        js_harness = r"""
const fs = require('fs'), vm = require('vm');
let selState = 'none';
const doc = {
  activeLayer: null,
  selection: {
    selectAll() { selState = 'all'; },
    deselect() { selState = 'none'; },
    get bounds() { if (selState === 'none') throw new Error('empty'); return [0, 0, 10, 10]; }
  }
};
const sandbox = {
  app: { activeDocument: doc },
  ActionDescriptor: class { putProperty(){} putReference(){} putEnumerated(){} },
  ActionReference: class { putProperty(){} putEnumerated(){} },
  DialogModes: { NO: 0 },
  AnchorPosition: { MIDDLECENTER: 0 },
  UnitValue: class { constructor(v, u){ this.v=v; this.u=u; } as(){ return this.v; } },
  charIDToTypeID: (s) => s,
  stringIDToTypeID: (s) => s,
  executeAction: () => { if (doc.activeLayer.empty) selState = 'none'; else selState = 'layer'; }
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(LIB_PATH, 'utf8'), sandbox);
const bgOk = sandbox.__selectAlpha({ isBackgroundLayer: true });
const fgOk = sandbox.__selectAlpha({ isBackgroundLayer: false, empty: false });
const emptyOk = sandbox.__selectAlpha({ isBackgroundLayer: false, empty: true });
const errors = [];
for (const [l, a] of [
  [{ isBackgroundLayer: true, bounds: [] }, { dx: 5 }],
  [{ isBackgroundLayer: false, bounds: [new sandbox.UnitValue(0,'px'),new sandbox.UnitValue(0,'px'),new sandbox.UnitValue(10,'px'),new sandbox.UnitValue(10,'px')] }, { scale: 50, width: 20 }],
  [{ isBackgroundLayer: false, bounds: [new sandbox.UnitValue(0,'px'),new sandbox.UnitValue(0,'px'),new sandbox.UnitValue(10,'px'),new sandbox.UnitValue(10,'px')] }, { width: 0 }],
  [{ isBackgroundLayer: false, bounds: [new sandbox.UnitValue(0,'px'),new sandbox.UnitValue(0,'px'),new sandbox.UnitValue(10,'px'),new sandbox.UnitValue(10,'px')] }, { scale: -1 }],
]) {
  try { sandbox.__transform(l, a); errors.push(null); } catch (e) { errors.push(e.message); }
}
console.log(JSON.stringify({ bgOk, fgOk, emptyOk, errors }));
""".replace("LIB_PATH", json.dumps(str(LIB_JSX_PATH)))
        res = json.loads(self._run_node(js_harness))
        self.assertTrue(res["bgOk"])
        self.assertTrue(res["fgOk"])
        self.assertFalse(res["emptyOk"])
        self.assertTrue(all(msg is not None for msg in res["errors"]))

    def test_lib_r2_helpers_anchor_selectids_haslayerstyle_rgbc_adjchannel_font_textinfo(self):
        js_harness = r"""
const fs = require('fs'), vm = require('vm');
const executed = [];
const sandbox = {
  AnchorPosition: {
    TOPLEFT: 'TL', TOPCENTER: 'TC', TOPRIGHT: 'TR',
    MIDDLELEFT: 'ML', MIDDLECENTER: 'MC', MIDDLERIGHT: 'MR',
    BOTTOMLEFT: 'BL', BOTTOMCENTER: 'BC', BOTTOMRIGHT: 'BR'
  },
  DocumentMode: { RGB: 'DocumentMode.RGB', CMYK: 'DocumentMode.CMYK', LAB: 'DocumentMode.LAB', GRAYSCALE: 'DocumentMode.GRAYSCALE', DUOTONE: 'DocumentMode.DUOTONE' },
  Justification: { LEFT: 'Justification.LEFT' },
  AntiAlias: { SHARP: 'AntiAlias.SHARP' },
  TextType: { POINTTEXT: 'TextType.POINTTEXT' },
  DialogModes: { NO: 0 },
  charIDToTypeID: (s) => 'c:' + s,
  stringIDToTypeID: (s) => 's:' + s,
  ActionReference: class {
    constructor() { this.ops = []; }
    putProperty(a, b) { this.ops.push(['prop', a, b]); }
    putIdentifier(a, b) { this.ops.push(['id', a, b]); }
  },
  ActionDescriptor: class {
    constructor() { this.vals = {}; }
    putReference(k, v) { this.vals[k] = v; }
    putEnumerated(k, t, v) { this.vals[k] = [t, v]; }
    putBoolean(k, v) { this.vals[k] = v; }
    putDouble(k, v) { this.vals[k] = v; }
  },
  executeAction: (id, desc) => { executed.push({ id, desc }); },
  executeActionGet: (ref) => {
    const idOp = ref.ops.find(x => x[0] === 'id');
    return { hasKey: (k) => k === 'c:Lefx' && idOp && idOp[2] === 42 };
  },
  UnitValue: class {
    constructor(v, u) { this.v = v; this.u = u; }
    as(target) { if (this.u === 'pt' && target === 'pt') return this.v; return this.v; }
  },
  app: {
    fonts: [
      { postScriptName: 'Roboto-Regular', name: 'Roboto', family: 'Roboto', style: 'Regular' },
      { postScriptName: 'Roboto-Bold', name: 'Roboto Bold', family: 'Roboto', style: 'Bold' },
      { postScriptName: 'ArialMT', name: 'Arial', family: 'Arial', style: 'Regular' }
    ]
  }
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(LIB_PATH, 'utf8'), sandbox);

const anchorOk = sandbox.__anchor('top_left') === 'TL' && sandbox.__anchor('bottom_right') === 'BR';
let anchorErr = null;
try { sandbox.__anchor('nope'); } catch (e) { anchorErr = e.message; }

sandbox.__selectIds([10, 20]);
const hasStyleTrue = sandbox.__hasLayerStyle(42);
const hasStyleFalse = sandbox.__hasLayerStyle(99);
const rgbc = sandbox.__rgbc(12, 34, 56);
const chRgb = sandbox.__adjChannel('green', 'DocumentMode.RGB');
const chLab = sandbox.__adjChannel('master', 'DocumentMode.LAB');
let chErr = null;
try { sandbox.__adjChannel('red', 'DocumentMode.CMYK'); } catch (e) { chErr = e.message; }

const fExact = sandbox.__resolveFont('ArialMT');
const fFam = sandbox.__resolveFont('Roboto');
const fFamStyle = sandbox.__resolveFont('Roboto Bold');
let fErr = null;
try { sandbox.__resolveFont('NoSuchFontXYZ'); } catch (e) { fErr = e.message; }

// 300 PPI doc: 24 pt == 100 px
const doc300 = { resolution: 300 };
const textLayerOk = {
  textItem: {
    contents: 'Hello',
    font: 'ArialMT',
    size: new sandbox.UnitValue(24, 'pt'),
    useAutoLeading: false,
    leading: new sandbox.UnitValue(36, 'pt'),
    color: { rgb: { red: 10, green: 20, blue: 30 } },
    justification: 'Justification.LEFT',
    tracking: 50,
    fauxBold: true,
    fauxItalic: false,
    antiAliasMethod: 'AntiAlias.SHARP',
    kind: 'TextType.POINTTEXT',
    position: [new sandbox.UnitValue(10, 'px'), new sandbox.UnitValue(20, 'px')]
  }
};
const tiOk = sandbox.__textInfo(textLayerOk, doc300);

// Mixed-character textItem where properties throw
const textLayerMixed = {
  textItem: {
    contents: 'Mixed',
    get font() { throw new Error('mixed'); },
    get size() { throw new Error('mixed'); },
    get useAutoLeading() { return true; },
    get leading() { throw new Error('auto leading active'); },
    get color() { throw new Error('mixed'); },
    get justification() { throw new Error('mixed'); },
    get tracking() { throw new Error('mixed'); },
    get fauxBold() { throw new Error('mixed'); },
    get fauxItalic() { throw new Error('mixed'); },
    get antiAliasMethod() { throw new Error('mixed'); },
    get kind() { throw new Error('mixed'); },
    get position() { throw new Error('mixed'); }
  }
};
const tiMixed = sandbox.__textInfo(textLayerMixed, doc300);

console.log(JSON.stringify({
  anchorOk, anchorErr, executedLen: executed.length,
  hasStyleTrue, hasStyleFalse, rgbcVals: rgbc.vals,
  chRgb, chLab, chErr, fExact, fFam, fFamStyle, fErr,
  tiOk, tiMixed
}));
""".replace("LIB_PATH", json.dumps(str(LIB_JSX_PATH)))
        res = json.loads(self._run_node(js_harness))
        self.assertTrue(res["anchorOk"])
        self.assertIsNotNone(res["anchorErr"])
        self.assertEqual(res["executedLen"], 2)
        self.assertTrue(res["hasStyleTrue"])
        self.assertFalse(res["hasStyleFalse"])
        self.assertEqual(res["rgbcVals"]["c:Grn "], 34)
        self.assertEqual(res["chRgb"], "c:Grn ")
        self.assertEqual(res["chLab"], "c:Lght")
        self.assertIsNotNone(res["chErr"])
        self.assertEqual(res["fExact"], "ArialMT")
        self.assertEqual(res["fFam"], "Roboto-Regular")
        self.assertEqual(res["fFamStyle"], "Roboto-Bold")
        self.assertIsNotNone(res["fErr"])
        self.assertEqual(res["tiOk"]["size_pt"], 24)
        self.assertEqual(res["tiOk"]["size_px"], 100)
        self.assertEqual(res["tiOk"]["leading_pt"], 36)
        self.assertEqual(res["tiOk"]["leading_px"], 150)
        self.assertEqual(res["tiOk"]["color"], [10, 20, 30])
        self.assertEqual(res["tiMixed"]["contents"], "Mixed")
        self.assertIsNone(res["tiMixed"]["font"])
        self.assertIsNone(res["tiMixed"]["size_px"])
        self.assertTrue(res["tiMixed"]["auto_leading"])

    async def test_f210_and_flip_rotate_remediation_mock_dom(self):
        captured: list[str] = []
        fake_ps = Mock()

        async def capture_run(code, timeout=120):
            captured.append(code)
            return json.dumps({"success": True, "result": {}})

        fake_ps.run = AsyncMock(side_effect=capture_run)
        with patch.object(server, "ps", fake_ps):
            await server.photoshop_rasterize_layer(layer="TextLayer", target="text")
            await server.photoshop_apply_filter(
                layer="PixelLayer",
                filter_type="motion_blur",
                params={"angle": 30, "distance": 500},
            )
            await server.photoshop_apply_filter(
                layer="PixelLayer",
                filter_type="motion_blur",
                params={"angle": 45, "distance": 1500},
            )
            await server.photoshop_flip_rotate(target="layer", layer="LockedLayer", direction="horizontal")

        self.assertEqual(len(captured), 4)
        with tempfile.TemporaryDirectory() as tmpdir:
            codes_file = Path(tmpdir) / "codes.json"
            codes_file.write_text(json.dumps(captured), encoding="utf-8")
            js_harness = r"""
const fs = require('fs'), vm = require('vm');
const codes = JSON.parse(fs.readFileSync(CODES_PATH, 'utf8'));

function makeBounds(l, t, r, b) {
  return [
    new sandbox.UnitValue(l, 'px'),
    new sandbox.UnitValue(t, 'px'),
    new sandbox.UnitValue(r, 'px'),
    new sandbox.UnitValue(b, 'px')
  ];
}

const rasterizeActiveIds = [];
const domMotionBlurs = [];
const amMotionBlurs = [];
const selectedHistory = [];

let doc;
const sandbox = {
  $: { global: {} },
  UnitValue: class { constructor(v, u) { this.v = v; this.u = u; } as() { return this.v; } },
  Units: { PIXELS: 'Units.PIXELS' },
  DialogModes: { NO: 'DialogModes.NO', ALL: 'DialogModes.ALL' },
  DocumentMode: { RGB: 'DocumentMode.RGB', BITMAP: 'DocumentMode.BITMAP', INDEXEDCOLOR: 'DocumentMode.INDEXEDCOLOR' },
  BitsPerChannelType: { EIGHT: 'BitsPerChannelType.EIGHT' },
  BlendMode: { NORMAL: 'BlendMode.NORMAL' },
  LayerKind: { NORMAL: 'LayerKind.NORMAL', TEXT: 'LayerKind.TEXT' },
  RasterizeType: {
    ENTIRELAYER: 'RasterizeType.ENTIRELAYER',
    TEXTCONTENTS: 'RasterizeType.TEXTCONTENTS',
    SHAPE: 'RasterizeType.SHAPE',
    FILLCONTENT: 'RasterizeType.FILLCONTENT',
    LAYERCLIPPINGPATH: 'RasterizeType.LAYERCLIPPINGPATH',
    LINKEDLAYERS: 'RasterizeType.LINKEDLAYERS'
  },
  AnchorPosition: { MIDDLECENTER: 'AnchorPosition.MIDDLECENTER' },
  charIDToTypeID: (s) => 'c:' + s,
  stringIDToTypeID: (s) => 's:' + s,
  ActionReference: class {
    constructor() { this.ops = []; }
    putEnumerated(a, b, c) { this.ops.push(['enum', a, b, c]); }
    putIdentifier(a, b) { this.ops.push(['id', a, b]); }
    putProperty(a, b) { this.ops.push(['prop', a, b]); }
  },
  ActionDescriptor: class {
    constructor() { this.vals = {}; }
    putReference(k, v) { this.vals[k] = v; }
    putBoolean(k, v) { this.vals[k] = v; }
    putInteger(k, v) { this.vals[k] = v; }
    putUnitDouble(k, u, v) { this.vals[k] = [u, v]; }
    putEnumerated(k, t, v) { this.vals[k] = [t, v]; }
  },
  executeActionGet: () => ({ hasKey: () => false }),
  executeAction: (id, desc) => {
    if (id === 'c:slct') {
      const ref = desc.vals['c:null'];
      const idOp = ref && ref.ops.find((op) => op[0] === 'id');
      if (idOp) {
        const found = doc.layers.find((ly) => ly.id === idOp[2]);
        if (found) {
          doc.activeLayer = found;
          selectedHistory.push(found.id);
        }
      }
    } else if (id === 'c:MtnB') {
      amMotionBlurs.push([desc.vals['c:Angl'], desc.vals['c:Dstn'][1]]);
    }
  },
  app: {
    displayDialogs: 'DialogModes.ALL',
    preferences: { rulerUnits: 'Units.PIXELS' },
    documents: []
  }
};
sandbox.$.global = sandbox;

const lActive = {
  id: 1, name: 'ActiveOther', typename: 'ArtLayer', kind: sandbox.LayerKind.NORMAL,
  isBackgroundLayer: false, allLocked: false, pixelsLocked: false, visible: true,
  opacity: 100, fillOpacity: 100, grouped: false, blendMode: sandbox.BlendMode.NORMAL,
  bounds: makeBounds(0, 0, 100, 100)
};
const lText = {
  id: 2, name: 'TextLayer', typename: 'ArtLayer', kind: sandbox.LayerKind.TEXT,
  isBackgroundLayer: false, allLocked: false, pixelsLocked: false, visible: true,
  opacity: 100, fillOpacity: 100, grouped: false, blendMode: sandbox.BlendMode.NORMAL,
  bounds: makeBounds(10, 10, 110, 60),
  textItem: { contents: 'Hello' },
  rasterize(what) {
    rasterizeActiveIds.push(doc.activeLayer.id);
    if (what === sandbox.RasterizeType.TEXTCONTENTS) this.kind = sandbox.LayerKind.NORMAL;
  }
};
const lPixel = {
  id: 3, name: 'PixelLayer', typename: 'ArtLayer', kind: sandbox.LayerKind.NORMAL,
  isBackgroundLayer: false, allLocked: false, pixelsLocked: false, visible: true,
  opacity: 100, fillOpacity: 100, grouped: false, blendMode: sandbox.BlendMode.NORMAL,
  bounds: makeBounds(0, 0, 200, 200),
  applyMotionBlur(angle, distance) {
    if (distance < 1 || distance > 999) {
      throw new Error('applyMotionBlur radius out of DOM range (1..999): ' + distance);
    }
    domMotionBlurs.push([angle, distance]);
  }
};
const lLocked = {
  id: 4, name: 'LockedLayer', typename: 'ArtLayer', kind: sandbox.LayerKind.NORMAL,
  isBackgroundLayer: false, allLocked: true, pixelsLocked: false, visible: true,
  opacity: 100, fillOpacity: 100, grouped: false, blendMode: sandbox.BlendMode.NORMAL,
  bounds: makeBounds(0, 0, 50, 50),
  resize() { throw new Error('Should not resize locked layer'); }
};

doc = {
  name: 'test.psd',
  mode: sandbox.DocumentMode.RGB,
  bitsPerChannel: sandbox.BitsPerChannelType.EIGHT,
  layers: [lActive, lText, lPixel, lLocked],
  activeLayer: lActive,
  suspendHistory(title, codeStr) {
    vm.runInContext(codeStr, sandbox);
  }
};
sandbox.app.documents.push(doc);
sandbox.app.activeDocument = doc;
vm.createContext(sandbox);

const results = codes.map((c) => JSON.parse(vm.runInContext(c, sandbox)));
console.log(JSON.stringify({ results, rasterizeActiveIds, domMotionBlurs, amMotionBlurs, selectedHistory }));
""".replace("CODES_PATH", json.dumps(str(codes_file)))
            out = json.loads(self._run_node(js_harness))

        # 1. photoshop_rasterize_layer on non-active layer selects TextLayer (id=2) and returns it
        r0 = out["results"][0]
        self.assertTrue(r0["success"], r0)
        self.assertEqual(r0["result"]["layer"]["id"], 2)
        self.assertEqual(r0["result"]["layer"]["name"], "TextLayer")
        self.assertEqual(r0["result"]["layer"]["kind"], "normal")
        self.assertEqual(out["rasterizeActiveIds"], [2])

        # 2 & 3. motion_blur <= 999 uses DOM applyMotionBlur; > 999 uses AM cTID("MtnB")
        self.assertTrue(out["results"][1]["success"], out["results"][1])
        self.assertTrue(out["results"][2]["success"], out["results"][2])
        self.assertEqual(out["domMotionBlurs"], [[30, 500]])
        self.assertEqual(out["amMotionBlurs"], [[45, 1500]])

        # 4. flip_rotate target='layer' rejects allLocked layer
        r3 = out["results"][3]
        self.assertFalse(r3["success"])
        self.assertIn("locked", r3["error"].lower())

    def test_lib_m2c_helpers_mock_dom(self):
        js_harness = r"""
const fs = require('fs'), vm = require('vm');
const actions = [];
function makeUnit(v) { return { as: () => v }; }
const enums = {
  ColorModel: { RGB: 'ColorModel.RGB', NONE: 'ColorModel.NONE' },
  LayerKind: { TEXT: 'LayerKind.TEXT', SMARTOBJECT: 'LayerKind.SMARTOBJECT', SOLIDFILL: 'LayerKind.SOLIDFILL', NORMAL: 'LayerKind.NORMAL' },
  BlendMode: { NORMAL: 'BlendMode.NORMAL' },
  DescValueType: { OBJECTTYPE: 'OBJECTTYPE', LISTTYPE: 'LISTTYPE', UNITDOUBLE: 'UNITDOUBLE', DOUBLETYPE: 'DOUBLETYPE' }
};
class ActionDescriptor {
  constructor(map = {}) { this._m = Object.assign({}, map); this._keys = Object.keys(this._m); }
  get count() { return this._keys.length; }
  getKey(i) { return this._keys[i]; }
  hasKey(k) { return Object.prototype.hasOwnProperty.call(this._m, k); }
  getType(k) {
    const v = this._m[k];
    if (v && v._isList) return enums.DescValueType.LISTTYPE;
    if (v instanceof ActionDescriptor) return enums.DescValueType.OBJECTTYPE;
    return enums.DescValueType.DOUBLETYPE;
  }
  getObjectValue(k) { return this._m[k]; }
  getList(k) { return this._m[k]; }
  getString(k) { return this._m[k]; }
  getBoolean(k) { return this._m[k]; }
  getDouble(k) { return this._m[k]; }
  getUnitDoubleValue(k) { return this._m[k]; }
  getEnumerationValue(k) { return this._m[k]; }
  getPath(k) { return { fsName: this._m[k] }; }
  putEnumerated(k, t, v) { this._m[k] = v; }
  putInteger(k, v) { this._m[k] = v; }
  putBoolean(k, v) { this._m[k] = v; }
  putObject(k, t, v) { this._m[k] = v; }
  putPath(k, v) { this._m[k] = v; }
}
class ActionReference {
  constructor() { this.ops = []; }
  putProperty(a, b) { this.ops.push(['prop', a, b]); }
  putIdentifier(a, b) { this.ops.push(['id', a, b]); }
  putEnumerated(a, b, c) { this.ops.push(['enum', a, b, c]); }
}
const sandbox = Object.assign({}, enums, {
  UnitValue: class { constructor(v) { this.v = v; } as() { return this.v; } },
  ActionDescriptor,
  ActionReference,
  DialogModes: { NO: 'NO' },
  charIDToTypeID: (s) => s,
  stringIDToTypeID: (s) => s,
  executeAction: (ev, desc) => { actions.push({ ev, m: desc._m }); },
  executeActionGet: (ref) => {
    const prop = ref.ops[0][2];
    if (prop === 'targetLayersIDs') {
      return new ActionDescriptor({
        targetLayersIDs: { _isList: true, count: 2, getReference: (i) => ({ getIdentifier: () => (i === 0 ? 11 : 12) }) }
      });
    }
    if (prop === 'Lefx') {
      return new ActionDescriptor({
        Lefx: new ActionDescriptor({
          masterFXSwitch: true,
          'Scl ': 100,
          DrSh: new ActionDescriptor({ enab: true })
        })
      });
    }
    if (prop === 'smartObject') {
      return new ActionDescriptor({
        smartObject: new ActionDescriptor({ fileReference: 'hero.png', linked: false, placed: 'placedEmbedded' })
      });
    }
    if (prop === 'smartObjectMore') {
      return new ActionDescriptor({
        smartObjectMore: new ActionDescriptor({
          size: new ActionDescriptor({ 'Wdth': 400, 'Hght': 300 }),
          resolution: 300,
          filterFX: { _isList: true, count: 1, getObjectValue: () => new ActionDescriptor({ 'Nm  ': 'Gaussian Blur', enab: true }) }
        })
      });
    }
    return new ActionDescriptor({});
  },
  app: {
    typeIDToStringID: (k) => k,
    typeIDToCharID: (k) => k,
    activeDocument: { width: makeUnit(800), height: makeUnit(600), resolution: 72, activeLayer: { id: 11 } }
  }
});
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(LIB_PATH, 'utf8'), sandbox);

const sc = {
  model: 'ColorModel.RGB',
  rgb: { hexValue: '0A141E', red: 10.123, green: 20.456, blue: 30.789 },
  hsb: { hue: 210, saturation: 66.67, brightness: 11.76 },
  cmyk: { cyan: 67, magenta: 33, yellow: 0, black: 88 },
  lab: { L: 6.5, A: -1.2, B: -7.8 },
  gray: { gray: 92.5 }
};
const solidRes = sandbox.__solidColorObj(sc);
const bmColor = sandbox.__amBlendMode('Color-Blend', false);
let bmBehindRejected = false;
try { sandbox.__amBlendMode('behind', false); } catch (e) { bmBehindRejected = true; }
const bmBehindAllowed = sandbox.__amBlendMode('behind', true);
sandbox.__saveWebP({ fsName: 'out.webp' }, 82, false);
let webpTooBig = false;
sandbox.app.activeDocument.width = makeUnit(20000);
try { sandbox.__saveWebP({ fsName: 'big.webp' }, 80, false); } catch (e) { webpTooBig = /16383/.test(e.message); }
const doc = sandbox.app.activeDocument;
const grp = { name: 'Grp' };
const soLayer = {
  id: 11, name: 'Hero', parent: grp, typename: 'ArtLayer', kind: 'LayerKind.SMARTOBJECT',
  visible: true, opacity: 80, blendMode: 'BlendMode.NORMAL',
  bounds: [makeUnit(0), makeUnit(0), makeUnit(100), makeUnit(100)],
  boundsNoEffects: [makeUnit(0), makeUnit(0), makeUnit(100), makeUnit(100)],
  isBackgroundLayer: false, fillOpacity: 100, grouped: false,
  allLocked: false, pixelsLocked: false, positionLocked: false, transparentPixelsLocked: false,
  linkedLayers: [{ id: 12, name: 'Shadow' }]
};
grp.parent = doc;
const details = JSON.parse(sandbox.__J(sandbox.__layerDetails(soLayer, doc)));
const tids = sandbox.__targetLayerIds(doc);
console.log(JSON.stringify({ solidRes, bmColor, bmBehindRejected, bmBehindAllowed, actions, webpTooBig, details, tids }));
""".replace("LIB_PATH", json.dumps(str(LIB_JSX_PATH)))
        out = json.loads(self._run_node(js_harness))
        self.assertEqual(out["solidRes"]["hex"], "#0a141e")
        self.assertEqual(out["solidRes"]["lab"], {"l": 6.5, "a": -1.2, "b": -7.8})
        self.assertEqual(out["bmColor"], "Clr ")
        self.assertTrue(out["bmBehindRejected"])
        self.assertEqual(out["bmBehindAllowed"], "Bhnd")
        self.assertTrue(out["webpTooBig"])
        self.assertEqual(out["actions"][0]["ev"], "save")
        self.assertEqual(out["actions"][0]["m"]["Cpy "], True)
        self.assertEqual(out["details"]["path"], "Grp/Hero")
        self.assertEqual(out["details"]["smart_object"]["file_reference"], "hero.png")
        self.assertEqual(out["details"]["smart_object"]["smart_filters"], [{"name": "Gaussian Blur", "enabled": True}])
        self.assertEqual(out["details"]["layer_styles"]["effects"], [{"type": "DrSh", "enabled": True}])
        self.assertEqual(out["tids"], [11, 12])

    async def test_all_generated_jsx_payloads_parse_in_node(self):
        captured_codes: list[tuple[str, str]] = []
        fake_ps = Mock()

        async def fake_run(code, timeout=120):
            captured_codes.append((f"payload_{len(captured_codes)}", code))
            return json.dumps({
                "success": True,
                "result": {
                    "file_path": "dummy",
                    "bounds": {"left": 0, "top": 0, "right": 100, "bottom": 100},
                    "union": None,
                },
            })

        fake_ps.run = AsyncMock(side_effect=fake_run)
        with tempfile.TemporaryDirectory() as root:
            out_jpg = str(Path(root) / "out.jpg")
            doc_src = Path(root) / "a.psd"
            doc_src.write_bytes(b"8BPS")
            so_src = Path(root) / "replacement.png"
            so_src.write_bytes(b"png")
            with patch.object(server, "ps", fake_ps), patch.dict(os.environ, {"PS_UXP_ENABLED": "0"}):
                await server.photoshop_get_session_info()
                await server.photoshop_get_active_document_info()
                await server.photoshop_get_selection_info()
                await server.photoshop_create_document()
                await server.photoshop_open_document(str(doc_src))
                await server.photoshop_save_document(out_jpg, format="jpg")
                await server.photoshop_export_image(out_jpg, format="jpg")
                await server.photoshop_activate_document("a.psd")
                await server.photoshop_close_document(save=True)
                await server.photoshop_create_text_layer("hi")
                await server.photoshop_create_solid_color_layer()
                await server.photoshop_place_image(str(so_src))
                await server.photoshop_create_group("G", ["L1"])
                await server.photoshop_update_layer("L1", blend_mode="color")
                await server.photoshop_transform_layer("L1", width=100)
                await server.photoshop_distort_layer([[0, 0], [10, 0], [10, 10], [0, 10]], "L1")
                await server.photoshop_composite_object("L1", preview=False)
                await server.photoshop_subject_masks([{"name": "A", "rect": [0, 0, 50, 50]}], preview=False)
                await server.photoshop_duplicate_layer("L1", to_document="B.psd")
                await server.photoshop_delete_layer("L1")
                await server.photoshop_arrange_layer("L1", "below", "L2")
                await server.photoshop_select("layer_pixels", layer="L1", feather=2, combine="add")
                await server.photoshop_layer_mask("L1", "from_selection")
                await server.photoshop_undo(1)
                await server.photoshop_execute_jsx("return 1;")
                # F2.7
                await server.photoshop_create_adjustment_layer("curves", params={"points": [[0, 0], [128, 160], [255, 255]]})
                await server.photoshop_create_adjustment_layer("photo_filter", params={"preset": "warming_85"})
                # F2.8
                await server.photoshop_resize_image(width=800)
                await server.photoshop_resize_canvas(width=1000, height=1000, fill_color=[255, 255, 255])
                await server.photoshop_crop_document(0, 0, 500, 500, delete_cropped_pixels=False)
                await server.photoshop_trim_document()
                await server.photoshop_flip_rotate(target="canvas", direction="horizontal")
                await server.photoshop_flip_rotate(target="layer", layer="L1", direction="horizontal")
                # F2.9
                await server.photoshop_list_fonts(query="Arial", limit=20)
                await server.photoshop_update_text_layer("Title", text="Hello", font="ArialMT", size=32, color_r=255, color_g=0, color_b=0)
                # F2.10
                await server.photoshop_convert_to_smart_object("L1")
                await server.photoshop_replace_smart_object(str(so_src), layer="SO")
                await server.photoshop_rasterize_layer("L1", target="layer_style")
                await server.photoshop_rasterize_layer("L1", target="text")
                await server.photoshop_merge_layers("merge_selected", layers=["L1", "L2"])
                await server.photoshop_apply_filter("L1", filter_type="smart_sharpen", params={"amount": 100, "radius": 1.0})
                await server.photoshop_apply_filter("L1", filter_type="motion_blur", params={"angle": 45, "distance": 1500})
                # F2.11
                await server.photoshop_sample_color(x=10, y=10)
                await server.photoshop_sample_color(region=[0, 0, 50, 50])
                await server.photoshop_get_histogram(include_bins=True, bins_count=32)
                await server.photoshop_get_history(limit=20)
                await server.photoshop_get_layer_details("L1")
                # F2.12 + WebP
                out_webp = str(Path(root) / "out.webp")
                await server.photoshop_save_document(out_webp, format="webp", quality=85)
                await server.photoshop_export_image(out_webp, format="webp", lossless=True)
                await server.photoshop_modify_selection("expand", 5)
                await server.photoshop_select_subject(sample_all_layers=True)
                await server.photoshop_fill_selection(mode="color", color_r=10, color_g=20, color_b=30)
                await server.photoshop_set_layer_style("L1", style_type="gradient_overlay", params={"style": "radial"})
                await server.photoshop_set_layer_style("L1", style_type="clear_styles")
                await server.photoshop_create_shape_layer("rounded_rectangle", [0, 0, 100, 100], corner_radius=8)
                await server.photoshop_create_shape_layer("polygon", [0, 0, 100, 100], sides=6)
                await server.photoshop_align_layers(["L1", "L2"], align="left", distribute="horizontal", align_to="canvas")
                await server.photoshop_manage_guides("add", orientation="horizontal", position=50)
                await server.photoshop_export_layer(out_webp, layer="L1", format="webp")

        self.assertGreaterEqual(len(captured_codes), 54)

        # Static ES3 forbidden-syntax check on lib.jsx and all captured payloads
        import re as _re
        es3_patterns = [
            (_re.compile(r"\b(?:let|const|class)\b"), "ES6 keyword (let/const/class)"),
            (_re.compile(r"=>"), "ES6 arrow function"),
            (_re.compile(r"`"), "ES6 template literal"),
            (_re.compile(r"\bObject\.keys\b"), "ES5 Object.keys"),
            (_re.compile(r"\.trim\s*\(\s*\)"), "ES5 String.prototype.trim()"),
            (_re.compile(r"\.(?:startsWith|endsWith|includes|forEach|map|filter)\s*\("), "ES5+ prototype method"),
            (_re.compile(r",\s*[\}\]]"), "ES5 trailing comma"),
        ]
        lib_stripped = _strip_js_literals_and_comments(LIB_JSX_PATH.read_text(encoding="utf-8"))
        for pat, desc in es3_patterns:
            self.assertIsNone(pat.search(lib_stripped), f"lib.jsx has forbidden {desc}")
        for label, code in captured_codes:
            stripped = _strip_js_literals_and_comments(code)
            for pat, desc in es3_patterns:
                self.assertIsNone(pat.search(stripped), f"{label} has forbidden {desc}")

        with tempfile.TemporaryDirectory() as js_root:
            manifest = []
            for idx, (label, code) in enumerate(captured_codes):
                p = Path(js_root) / f"{idx}_{label}.js"
                p.write_text(code, encoding="utf-8")
                manifest.append(str(p))
            out = self._run_node(
                f"const fs=require('fs'), vm=require('vm'); "
                f"for (const p of {json.dumps(manifest)}) {{ new vm.Script(fs.readFileSync(p, 'utf8')); }} "
                f"console.log('ALL_PARSED_' + {len(manifest)});"
            )
            self.assertEqual(out, f"ALL_PARSED_{len(manifest)}")

    async def test_mcp_tool_boundary_rejects_bool_and_preserves_smooth_int(self):
        import importlib.util
        import sys
        if importlib.util.find_spec("mcp") is None:
            self.skipTest("mcp not installed in stdlib environment")
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        import photoshop.server as real_server

        with patch.object(real_server, "jsx", new=AsyncMock(return_value={"success": True, "operation": "smooth", "radius": 4})):
            res = await real_server.mcp.call_tool("photoshop_modify_selection", {"operation": "smooth", "radius": 4})
        raw = json.loads(res[0][0].text) if isinstance(res, tuple) else json.loads(res[0].text)
        self.assertTrue(raw["success"], raw)

        for name, args in [
            ("photoshop_update_layer", {"layer": "L1", "opacity": True}),
            ("photoshop_export_image", {"file_path": "out.jpg", "quality": True}),
            ("photoshop_create_text_layer", {"text": "x", "color_r": True}),
            ("photoshop_list_fonts", {"limit": True}),
            ("photoshop_get_histogram", {"bins_count": True}),
        ]:
            with patch.object(real_server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
                with self.assertRaises(Exception, msg=f"{name} must reject bool via FastMCP"):
                    await real_server.mcp.call_tool(name, args)

    async def test_open_place_and_preview360_reject_unc_device_and_reserved_paths_before_com(self):
        bad_paths = [
            r"\\server\share\doc.psd",
            "//server/share/doc.psd",
            r"\\.\C:\doc.psd",
            r"\\?\C:\doc.psd",
            "C:/temp/doc.psd:ads",
            "C:/temp/CON.psd",
            "C:/temp/NUL.png",
        ]
        with patch.object(server, "jsx", new=AsyncMock(side_effect=AssertionError("COM must not be called"))):
            for bad in bad_paths:
                self.assertFalse((await server.photoshop_open_document(bad))["success"], bad)
                self.assertFalse((await server.photoshop_place_image(bad))["success"], bad)
                self.assertFalse((await server.photoshop_360_shadow_lift_preview([bad], "C:/temp/out"))["success"], bad)
            with tempfile.TemporaryDirectory() as root:
                valid_psd = Path(root) / "ok.psd"
                valid_psd.write_bytes(b"8BPS")
                for bad_out in (r"\\server\share\out", r"\\.\C:\out", "C:/temp/out:ads", "C:/temp/AUX"):
                    self.assertFalse(
                        (await server.photoshop_360_shadow_lift_preview([str(valid_psd)], bad_out))["success"],
                        bad_out,
                    )


if __name__ == "__main__":
    unittest.main()
