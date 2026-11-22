"""Live Adobe Photoshop 2027 (28.0.0.20) COM scratch-doc E2E suite (F2.1-F2.13).

Executed ONLY when `--live-ps` is passed to `tests/e2e/run_e2e.py`.
Follows strict scratch-document isolation: snapshots pre-existing documents,
creates uniquely named temporary scratch documents, writes files strictly inside
`tempfile.TemporaryDirectory()`, closes ONLY scratch documents with `save=False`
in `finally`, and restores the previously active document.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import struct
import tempfile
from typing import Any
import unittest
import uuid
import zlib

from tests.e2e.helpers.mcp_stdio import McpSessionHandle, mcp_session

ROOT = Path(__file__).resolve().parents[2]
PS_SERVER = ROOT / "photoshop" / "server.py"


def _make_png_bytes(width: int, height: int, *, circle_rgb: tuple[int, int, int] = (230, 40, 40)) -> bytes:
    """Create a valid RGBA PNG (transparent border + contrasting center circle)."""
    cx = width / 2.0
    cy = height / 2.0
    r2 = (min(width, height) * 0.35) ** 2
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter type None
        for x in range(width):
            dx = x - cx
            dy = y - cy
            if dx * dx + dy * dy <= r2:
                raw.extend((circle_rgb[0], circle_rgb[1], circle_rgb[2], 255))
            else:
                raw.extend((25, 45, 95, 255))

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _live_env() -> dict[str, str]:
    env: dict[str, str] = {"PS_UXP_ENABLED": "0"}
    if os.environ.get("PS_PROGID"):
        env["PS_PROGID"] = os.environ["PS_PROGID"]
    if os.environ.get("PS_MCP_TIMEOUT"):
        env["PS_MCP_TIMEOUT"] = os.environ["PS_MCP_TIMEOUT"]
    return env


class _LiveScratchGuard:
    """Strict scratch-document and temporary-directory guard for live Photoshop COM tests."""

    def __init__(self, test_case: unittest.TestCase) -> None:
        self.test_case = test_case
        self.tag = f"__mcp_e2e_live_{uuid.uuid4().hex[:8]}"
        self.pre_docs: set[str] = set()
        self.pre_active: str | None = None
        self.scratch_docs: list[str] = []
        self._tmpdir_obj: tempfile.TemporaryDirectory[str] | None = None
        self.tmpdir: Path = Path(".")
        self._session_cm: Any = None
        self.handle: McpSessionHandle | None = None

    async def __aenter__(self) -> "_LiveScratchGuard":
        self._tmpdir_obj = tempfile.TemporaryDirectory(prefix="ps_e2e_live_")
        self.tmpdir = Path(self._tmpdir_obj.name)
        self._session_cm = mcp_session(PS_SERVER, use_uv=False, env=_live_env(), timeout=180.0)
        self.handle = await self._session_cm.__aenter__()

        info = await self.handle.call_tool_json("photoshop_get_session_info")
        self.test_case.assertTrue(info.get("success"), f"Session info failed: {info}")
        self.test_case.assertTrue(info.get("is_running"))
        self.test_case.assertIn("28.", str(info.get("version", "")))
        self.pre_docs = {d["name"] for d in info.get("documents", [])}
        active = info.get("active_document")
        self.pre_active = active.get("name") if isinstance(active, dict) else None
        return self

    async def create_scratch_doc(
        self,
        suffix: str,
        *,
        width: int = 320,
        height: int = 240,
        mode: str = "rgb",
        resolution: float = 72.0,
        fill: str = "white",
    ) -> dict[str, Any]:
        assert self.handle is not None
        doc_name = f"{self.tag}_{suffix}"
        res = await self.handle.call_tool_json(
            "photoshop_create_document",
            {
                "width": width,
                "height": height,
                "name": doc_name,
                "mode": mode,
                "resolution": resolution,
                "fill": fill,
            },
        )
        self.test_case.assertTrue(res.get("success"), f"create_document failed: {res}")
        actual_name = res["document"]["name"]
        if actual_name not in self.pre_docs and actual_name not in self.scratch_docs:
            self.scratch_docs.append(actual_name)
        return res["document"]

    async def __aexit__(self, exc_type, exc, tb) -> None:
        cleanup_err: Exception | None = None
        try:
            if self.handle is not None:
                info = await self.handle.call_tool_json("photoshop_get_session_info")
                open_names = {d["name"] for d in info.get("documents", [])}
                extra_docs = list(dict.fromkeys(
                    d["name"] for d in reversed(info.get("documents", [])) if d["name"] not in self.pre_docs
                ))
                for doc_name in extra_docs:
                    await self.handle.call_tool_json("photoshop_activate_document", {"name": doc_name})
                    await self.handle.call_tool_json("photoshop_close_document", {"save": False})
                if self.pre_active and self.pre_active in open_names:
                    await self.handle.call_tool_json("photoshop_activate_document", {"name": self.pre_active})
                final_info = await self.handle.call_tool_json("photoshop_get_session_info")
                final_names = {d["name"] for d in final_info.get("documents", [])}
                self.test_case.assertEqual(final_names, self.pre_docs)
        except Exception as err:  # noqa: BLE001
            cleanup_err = err
        finally:
            if self._session_cm is not None:
                await self._session_cm.__aexit__(exc_type, exc, tb)
            if self._tmpdir_obj is not None:
                self._tmpdir_obj.cleanup()
        if cleanup_err is not None and exc is None:
            raise cleanup_err


class TestTier3_PsLiveSessionAndR1Fixes(unittest.TestCase):
    TIER = 3
    FEATURES = ("F2.1", "F2.2", "F2.3", "F2.4", "F2.5", "F2.6", "F2.13")

    def test_live_f2_1_version_session_and_serial_calls(self) -> None:
        async def _run() -> None:
            async with _LiveScratchGuard(self) as g:
                assert g.handle is not None
                info = await g.handle.call_tool_json("photoshop_get_session_info")
                self.assertTrue(str(info["version"]).startswith("28."))
                before_ru = info["ruler_units"]

                r1 = await g.handle.call_tool_json("photoshop_execute_jsx", {"script": "app.version;"})
                self.assertTrue(r1["success"])
                r_bad = await g.handle.call_tool_json(
                    "photoshop_execute_jsx", {"script": "1;", "timeout_seconds": -1}
                )
                self.assertFalse(r_bad["success"])

                info_after = await g.handle.call_tool_json("photoshop_get_session_info")
                self.assertTrue(info_after["success"])
                self.assertEqual(info_after["ruler_units"], before_ru)

        asyncio.run(_run())

    test_live_f2_1_version_session_and_serial_calls.FEATURES = ("F2.1", "F2.13")  # type: ignore[attr-defined]

    def test_live_f2_2_update_layer_color_blend_and_groups(self) -> None:
        async def _run() -> None:
            async with _LiveScratchGuard(self) as g:
                assert g.handle is not None
                await g.create_scratch_doc("f2_2")
                solid = await g.handle.call_tool_json(
                    "photoshop_create_solid_color_layer",
                    {"color_r": 20, "color_g": 120, "color_b": 220, "name": "ColorLayer"},
                )
                self.assertTrue(solid["success"])
                lid = str(solid["layer"]["id"])

                upd = await g.handle.call_tool_json(
                    "photoshop_update_layer",
                    {"layer": lid, "blend_mode": "color", "opacity": 75, "fill_opacity": 50},
                )
                self.assertTrue(upd["success"])
                doc_info = await g.handle.call_tool_json("photoshop_get_active_document_info")
                found = next(l for l in doc_info["layers"] if str(l["id"]) == lid)
                self.assertIn(found["blend_mode"], ("color", "colorblend"))
                self.assertAlmostEqual(found["opacity"], 75.0, delta=1.0)

                grp = await g.handle.call_tool_json(
                    "photoshop_create_group", {"name": "Grp", "layers": [lid]}
                )
                self.assertTrue(grp["success"])
                gid = str(grp["group"]["id"])
                bad_clip = await g.handle.call_tool_json(
                    "photoshop_update_layer", {"layer": gid, "clipped": True}
                )
                self.assertFalse(bad_clip["success"])
                bad_fill = await g.handle.call_tool_json(
                    "photoshop_update_layer", {"layer": gid, "fill_opacity": 50}
                )
                self.assertFalse(bad_fill["success"])

        asyncio.run(_run())

    test_live_f2_2_update_layer_color_blend_and_groups.FEATURES = ("F2.2", "F2.13")  # type: ignore[attr-defined]

    def test_live_f2_3_subject_masks_and_cleanup(self) -> None:
        async def _run() -> None:
            async with _LiveScratchGuard(self) as g:
                assert g.handle is not None
                await g.create_scratch_doc("f2_3", width=240, height=180, fill="white")
                img_path = g.tmpdir / "subject.png"
                img_path.write_bytes(_make_png_bytes(160, 120))
                plc = await g.handle.call_tool_json(
                    "photoshop_place_image",
                    {"file_path": str(img_path), "name": "Obj", "x": 40, "y": 30, "width": 160, "height": 120},
                )
                self.assertTrue(plc["success"])

                parsed = await g.handle.call_tool(
                    "photoshop_subject_masks",
                    {"boxes": [{"name": "Obj", "rect": [40, 30, 200, 150]}], "group_name": "Masks", "preview": True},
                )
                self.assertIsNotNone(parsed.payload)
                if parsed.payload.get("success"):
                    self.assertGreaterEqual(len(parsed.images), 1)

                chk = await g.handle.call_tool_json(
                    "photoshop_execute_jsx",
                    {
                        "script": (
                            "var d = app.activeDocument, names = [], i;"
                            "for (i = 0; i < d.channels.length; i++) names.push(d.channels[i].name);"
                            "return { channels: names, docs: app.documents.length };"
                        )
                    },
                )
                self.assertTrue(chk["success"])
                self.assertNotIn("tB", chk["channels"])

        asyncio.run(_run())

    test_live_f2_3_subject_masks_and_cleanup.FEATURES = ("F2.3", "F2.13")  # type: ignore[attr-defined]

    def test_live_f2_4_save_and_export_formats_and_modes(self) -> None:
        async def _run() -> None:
            async with _LiveScratchGuard(self) as g:
                assert g.handle is not None
                await g.create_scratch_doc("f2_4", width=160, height=120, fill="transparent")
                unsaved = await g.handle.call_tool_json("photoshop_save_document", {"file_path": ""})
                self.assertFalse(unsaved["success"])

                shp = await g.handle.call_tool_json(
                    "photoshop_create_shape_layer",
                    {"shape_type": "rectangle", "bounds": [30, 20, 130, 100], "fill_color": [200, 30, 30], "name": "Box"},
                )
                self.assertTrue(shp["success"])

                for fmt, fname, extra in (
                    ("psd", "out.psd", {}),
                    ("jpg", "out.jpg", {"quality": 9}),
                    ("png", "out.png", {}),
                    ("webp", "out_lossless.webp", {"lossless": True}),
                    ("webp", "out_lossy.webp", {"quality": 80, "lossless": False}),
                ):
                    target = g.tmpdir / fname
                    res = await g.handle.call_tool_json(
                        "photoshop_save_document", {"file_path": str(target), "format": fmt, **extra}
                    )
                    self.assertTrue(res["success"], res)
                    self.assertTrue(res["verified"])
                    self.assertGreater(res["file_size_bytes"], 0)
                    self.assertTrue(target.is_file())

                exp_jpg = g.tmpdir / "exp_white.jpg"
                r_jpg = await g.handle.call_tool_json(
                    "photoshop_export_image", {"file_path": str(exp_jpg), "format": "jpg"}
                )
                self.assertTrue(r_jpg["verified"])

                exp_reg = g.tmpdir / "exp_region.png"
                r_reg = await g.handle.call_tool_json(
                    "photoshop_export_image",
                    {"file_path": str(exp_reg), "format": "png", "region": [20, 10, 140, 110], "trim_transparent": True},
                )
                self.assertTrue(r_reg["verified"])

                # BITMAP mode export (BITMAP -> GRAYSCALE -> RGB)
                bmp = await g.handle.call_tool_json(
                    "photoshop_execute_jsx",
                    {
                        "script": (
                            "var d = app.activeDocument;"
                            "d.flatten();"
                            "d.changeMode(ChangeMode.GRAYSCALE);"
                            "var opt = new BitmapConversionOptions();"
                            "opt.method = BitmapConversionType.HALFTHRESHOLD;"
                            "d.changeMode(ChangeMode.BITMAP, opt);"
                            "return true;"
                        )
                    },
                )
                self.assertTrue(bmp["success"])
                exp_bmp = g.tmpdir / "exp_bmp.jpg"
                r_bmp = await g.handle.call_tool_json(
                    "photoshop_export_image", {"file_path": str(exp_bmp), "format": "jpg"}
                )
                self.assertTrue(r_bmp["verified"])

        asyncio.run(_run())

    test_live_f2_4_save_and_export_formats_and_modes.FEATURES = ("F2.4", "F2.13")  # type: ignore[attr-defined]

    def test_live_f2_5_composite_object_and_non_rgb(self) -> None:
        async def _run() -> None:
            async with _LiveScratchGuard(self) as g:
                assert g.handle is not None
                src_png = g.tmpdir / "comp_obj.png"
                src_png.write_bytes(_make_png_bytes(64, 64))

                await g.create_scratch_doc("f2_5_rgb", width=240, height=200, mode="rgb", fill="white")
                plc = await g.handle.call_tool_json(
                    "photoshop_place_image",
                    {"file_path": str(src_png), "name": "Prop", "x": 40, "y": 40, "width": 64, "height": 64},
                )
                self.assertTrue(plc["success"])
                comp = await g.handle.call_tool(
                    "photoshop_composite_object",
                    {"layer": "Prop", "x": 60, "y": 50, "width": 80, "cast_length": 15, "preview": True},
                )
                self.assertTrue(comp.payload["success"], comp.payload)
                self.assertGreaterEqual(len(comp.images), 1)

                bad_bg = await g.handle.call_tool_json(
                    "photoshop_composite_object", {"layer": "Background", "x": 20, "y": 20, "width": 40}
                )
                self.assertFalse(bad_bg["success"])

                # Non-RGB grayscale document
                await g.create_scratch_doc("f2_5_gray", width=200, height=180, mode="grayscale", fill="white")
                plc2 = await g.handle.call_tool_json(
                    "photoshop_place_image",
                    {"file_path": str(src_png), "name": "PropGray", "x": 30, "y": 30, "width": 64, "height": 64},
                )
                self.assertTrue(plc2["success"])
                comp_gray = await g.handle.call_tool_json(
                    "photoshop_composite_object", {"layer": "PropGray", "x": 40, "y": 40, "width": 60, "preview": False}
                )
                self.assertTrue(comp_gray["success"], comp_gray)

        asyncio.run(_run())

    test_live_f2_5_composite_object_and_non_rgb.FEATURES = ("F2.5", "F2.13")  # type: ignore[attr-defined]

    def test_live_f2_6_r1_jsx_selection_layers_and_cross_doc(self) -> None:
        async def _run() -> None:
            async with _LiveScratchGuard(self) as g:
                assert g.handle is not None
                d1 = await g.create_scratch_doc("f2_6_d1", width=200, height=200, fill="white")
                d2 = await g.create_scratch_doc("f2_6_d2", width=200, height=200, fill="white")
                await g.handle.call_tool_json("photoshop_activate_document", {"name": d1["name"]})

                jsx_res = await g.handle.call_tool_json(
                    "photoshop_execute_jsx",
                    {"script": '// return 1;\nvar s = "return 2;";\nreturn 42;'},
                )
                self.assertTrue(jsx_res["success"])
                self.assertEqual(jsx_res["result"], 42)

                sel0 = await g.handle.call_tool_json("photoshop_get_selection_info")
                self.assertFalse(sel0["has_selection"])

                self.assertTrue(
                    (await g.handle.call_tool_json(
                        "photoshop_select", {"mode": "rect", "x": 10, "y": 10, "width": 60, "height": 60}
                    ))["has_selection"]
                )
                self.assertTrue(
                    (await g.handle.call_tool_json("photoshop_select", {"mode": "invert"}))["has_selection"]
                )
                self.assertFalse(
                    (await g.handle.call_tool_json("photoshop_select", {"mode": "none"}))["has_selection"]
                )
                bad_inv = await g.handle.call_tool_json("photoshop_select", {"mode": "invert"})
                self.assertFalse(bad_inv["success"])

                bad_del = await g.handle.call_tool_json("photoshop_delete_layer", {"layer": ""})
                self.assertFalse(bad_del["success"])

                shp = await g.handle.call_tool_json(
                    "photoshop_create_shape_layer",
                    {"shape_type": "rectangle", "bounds": [20, 20, 100, 100], "fill_color": [10, 180, 90], "name": "Movable"},
                )
                self.assertTrue(shp["success"])

                bad_arr = await g.handle.call_tool_json(
                    "photoshop_arrange_layer", {"layer": "Movable", "placement": "below", "target": "Background"}
                )
                self.assertFalse(bad_arr["success"])

                dup = await g.handle.call_tool_json(
                    "photoshop_duplicate_layer",
                    {"layer": "Movable", "new_name": "CrossCopy", "to_document": d2["name"]},
                )
                self.assertTrue(dup["success"], dup)

        asyncio.run(_run())

    test_live_f2_6_r1_jsx_selection_layers_and_cross_doc.FEATURES = ("F2.6", "F2.13")  # type: ignore[attr-defined]


class TestTier3_PsLiveR2DailyTools(unittest.TestCase):
    TIER = 3
    FEATURES = ("F2.7", "F2.8", "F2.9", "F2.10", "F2.11", "F2.12", "F2.13")

    def test_live_f2_7_adjustment_layers(self) -> None:
        async def _run() -> None:
            async with _LiveScratchGuard(self) as g:
                assert g.handle is not None
                await g.create_scratch_doc("f2_7", width=200, height=200, fill="white")
                shp = await g.handle.call_tool_json(
                    "photoshop_create_shape_layer",
                    {"shape_type": "rectangle", "bounds": [20, 20, 180, 180], "fill_color": [120, 80, 40], "name": "BaseRect"},
                )
                self.assertTrue(shp["success"])

                for idx, adj_type in enumerate(
                    (
                        "curves",
                        "levels",
                        "hue_saturation",
                        "color_balance",
                        "brightness_contrast",
                        "vibrance",
                        "black_and_white",
                        "exposure",
                        "gradient_map",
                        "photo_filter",
                    )
                ):
                    res = await g.handle.call_tool_json(
                        "photoshop_create_adjustment_layer",
                        {
                            "adjustment_type": adj_type,
                            "name": f"Adj_{adj_type}",
                            "clipped": idx == 0,
                            "layer": "BaseRect",
                            "opacity": 90,
                        },
                    )
                    self.assertTrue(res["success"], f"{adj_type} failed: {res}")

                bad_clip = await g.handle.call_tool_json(
                    "photoshop_create_adjustment_layer",
                    {"adjustment_type": "levels", "clipped": True, "layer": "Background"},
                )
                self.assertFalse(bad_clip["success"])

        asyncio.run(_run())

    test_live_f2_7_adjustment_layers.FEATURES = ("F2.7", "F2.13")  # type: ignore[attr-defined]

    def test_live_f2_8_canvas_and_image_geometry(self) -> None:
        async def _run() -> None:
            async with _LiveScratchGuard(self) as g:
                assert g.handle is not None
                await g.create_scratch_doc("f2_8", width=200, height=160, fill="transparent")
                shp = await g.handle.call_tool_json(
                    "photoshop_create_shape_layer",
                    {"shape_type": "rectangle", "bounds": [20, 20, 140, 100], "fill_color": [0, 150, 255], "name": "Geo"},
                )
                self.assertTrue(shp["success"])

                r_img = await g.handle.call_tool_json("photoshop_resize_image", {"width": 400})
                self.assertTrue(r_img["success"])
                self.assertEqual(r_img["document"]["width"], 400)
                self.assertEqual(r_img["document"]["height"], 320)

                r_cnv = await g.handle.call_tool_json(
                    "photoshop_resize_canvas", {"width": 40, "height": 40, "relative": True, "anchor": "middle_center"}
                )
                self.assertTrue(r_cnv["success"])
                self.assertEqual(r_cnv["document"]["width"], 440)

                r_crop1 = await g.handle.call_tool_json(
                    "photoshop_crop_document", {"left": 20, "top": 20, "right": 420, "bottom": 340, "delete_cropped_pixels": False}
                )
                self.assertTrue(r_crop1["success"])
                self.assertEqual(r_crop1["document"]["width"], 400)

                r_trim = await g.handle.call_tool_json("photoshop_trim_document", {"based_on": "transparent"})
                self.assertTrue(r_trim["success"])

                r_flip = await g.handle.call_tool_json(
                    "photoshop_flip_rotate", {"target": "canvas", "direction": "horizontal"}
                )
                self.assertTrue(r_flip["success"])
                r_rot = await g.handle.call_tool_json(
                    "photoshop_flip_rotate", {"target": "layer", "layer": "Geo", "angle": 90}
                )
                self.assertTrue(r_rot["success"])

        asyncio.run(_run())

    test_live_f2_8_canvas_and_image_geometry.FEATURES = ("F2.8", "F2.13")  # type: ignore[attr-defined]

    def test_live_f2_9_fonts_and_text_formatting(self) -> None:
        async def _run() -> None:
            async with _LiveScratchGuard(self) as g:
                assert g.handle is not None
                await g.create_scratch_doc("f2_9", width=320, height=200, fill="white")
                fonts = await g.handle.call_tool_json("photoshop_list_fonts", {"limit": 10})
                self.assertTrue(fonts["success"])
                self.assertGreater(len(fonts["fonts"]), 0)
                psn = fonts["fonts"][0]["postScriptName"]

                txt = await g.handle.call_tool_json(
                    "photoshop_create_text_layer", {"text": "Initial", "x": 20, "y": 80, "size": 24, "name": "Title"}
                )
                self.assertTrue(txt["success"])

                upd = await g.handle.call_tool_json(
                    "photoshop_update_text_layer",
                    {
                        "layer": "Title",
                        "text": "Hello PS28",
                        "font": psn,
                        "size": 32,
                        "color_r": 200,
                        "color_g": 40,
                        "color_b": 40,
                        "justification": "center",
                        "leading": 38,
                        "tracking": 20,
                        "faux_bold": True,
                        "anti_alias": "sharp",
                    },
                )
                self.assertTrue(upd["success"], upd)
                self.assertEqual(upd["text_info"]["contents"], "Hello PS28")

        asyncio.run(_run())

    test_live_f2_9_fonts_and_text_formatting.FEATURES = ("F2.9", "F2.13")  # type: ignore[attr-defined]

    def test_live_f2_10_smart_objects_merge_and_filters(self) -> None:
        async def _run() -> None:
            async with _LiveScratchGuard(self) as g:
                assert g.handle is not None
                await g.create_scratch_doc("f2_10", width=240, height=180, fill="white")
                img1 = g.tmpdir / "so1.png"
                img2 = g.tmpdir / "so2.png"
                img1.write_bytes(_make_png_bytes(64, 64, circle_rgb=(220, 40, 40)))
                img2.write_bytes(_make_png_bytes(64, 64, circle_rgb=(40, 220, 40)))

                plc = await g.handle.call_tool_json(
                    "photoshop_place_image", {"file_path": str(img1), "name": "SO", "x": 30, "y": 30, "width": 80, "height": 80}
                )
                self.assertTrue(plc["success"])
                flt = await g.handle.call_tool_json(
                    "photoshop_apply_filter", {"layer": "SO", "filter_type": "gaussian_blur", "params": {"radius": 2.0}}
                )
                self.assertTrue(flt["success"])
                self.assertTrue(flt["is_smart_filter"])

                rep = await g.handle.call_tool_json(
                    "photoshop_replace_smart_object", {"layer": "SO", "file_path": str(img2)}
                )
                self.assertTrue(rep["success"])

                rast = await g.handle.call_tool_json("photoshop_rasterize_layer", {"layer": "SO", "target": "entire"})
                self.assertTrue(rast["success"])

                shp = await g.handle.call_tool_json(
                    "photoshop_create_shape_layer",
                    {"shape_type": "rectangle", "bounds": [10, 10, 60, 60], "fill_color": [10, 10, 200], "name": "TopShape"},
                )
                self.assertTrue(shp["success"])
                conv = await g.handle.call_tool_json("photoshop_convert_to_smart_object", {"layer": "TopShape"})
                self.assertTrue(conv["success"])

                m_down = await g.handle.call_tool_json("photoshop_merge_layers", {"mode": "merge_down", "layer": "TopShape"})
                self.assertTrue(m_down["success"])
                m_flat = await g.handle.call_tool_json("photoshop_merge_layers", {"mode": "flatten_image"})
                self.assertTrue(m_flat["success"])
                self.assertEqual(m_flat["layer_count"], 1)

        asyncio.run(_run())

    test_live_f2_10_smart_objects_merge_and_filters.FEATURES = ("F2.10", "F2.13")  # type: ignore[attr-defined]

    def test_live_f2_11_sample_histogram_history_layer_details(self) -> None:
        async def _run() -> None:
            async with _LiveScratchGuard(self) as g:
                assert g.handle is not None
                await g.create_scratch_doc("f2_11", width=160, height=160, fill="white")
                await g.handle.call_tool_json(
                    "photoshop_create_shape_layer",
                    {"shape_type": "rectangle", "bounds": [0, 0, 80, 80], "fill_color": [200, 100, 50], "name": "SampleBox"},
                )

                pt = await g.handle.call_tool_json("photoshop_sample_color", {"x": 10, "y": 10})
                self.assertTrue(pt["success"])
                self.assertFalse(pt["transparent"])
                reg = await g.handle.call_tool_json("photoshop_sample_color", {"region": [0, 0, 20, 20]})
                self.assertTrue(reg["success"])

                hist = await g.handle.call_tool_json(
                    "photoshop_get_histogram", {"channel": "composite", "include_bins": True, "bins_count": 64}
                )
                self.assertTrue(hist["success"])
                self.assertEqual(len(hist["bins"]), 64)

                hist_states = await g.handle.call_tool_json("photoshop_get_history", {"limit": 20})
                self.assertTrue(hist_states["success"])
                self.assertGreaterEqual(hist_states["total"], 1)

                det = await g.handle.call_tool_json("photoshop_get_layer_details", {"layer": "SampleBox"})
                self.assertTrue(det["success"])
                self.assertEqual(det["layer"]["name"], "SampleBox")

        asyncio.run(_run())

    test_live_f2_11_sample_histogram_history_layer_details.FEATURES = ("F2.11", "F2.13")  # type: ignore[attr-defined]

    def test_live_f2_12_selection_fill_styles_shapes_align_guides_export_layer(self) -> None:
        async def _run() -> None:
            async with _LiveScratchGuard(self) as g:
                assert g.handle is not None
                await g.create_scratch_doc("f2_12", width=320, height=240, fill="transparent")

                for stype, bnds in (
                    ("rectangle", [10, 10, 60, 60]),
                    ("rounded_rectangle", [70, 10, 120, 60]),
                    ("ellipse", [130, 10, 180, 60]),
                    ("polygon", [190, 10, 240, 60]),
                ):
                    r = await g.handle.call_tool_json(
                        "photoshop_create_shape_layer",
                        {"shape_type": stype, "bounds": bnds, "fill_color": [40, 130, 220], "name": f"Shp_{stype}"},
                    )
                    self.assertTrue(r["success"], r)

                self.assertTrue(
                    (await g.handle.call_tool_json(
                        "photoshop_set_layer_style", {"layer": "Shp_rectangle", "style_type": "drop_shadow"}
                    ))["has_layer_style"]
                )
                self.assertTrue(
                    (await g.handle.call_tool_json(
                        "photoshop_set_layer_style", {"layer": "Shp_rectangle", "style_type": "stroke"}
                    ))["has_layer_style"]
                )
                self.assertFalse(
                    (await g.handle.call_tool_json(
                        "photoshop_set_layer_style", {"layer": "Shp_rectangle", "style_type": "clear_styles"}
                    ))["has_layer_style"]
                )

                self.assertTrue(
                    (await g.handle.call_tool_json(
                        "photoshop_select", {"mode": "rect", "x": 20, "y": 100, "width": 60, "height": 60}
                    ))["has_selection"]
                )
                self.assertTrue(
                    (await g.handle.call_tool_json(
                        "photoshop_modify_selection", {"operation": "expand", "radius": 4}
                    ))["has_selection"]
                )
                await g.handle.call_tool_json(
                    "photoshop_execute_jsx", {"script": 'app.activeDocument.artLayers.add().name = "Paint";'}
                )
                fill_res = await g.handle.call_tool_json(
                    "photoshop_fill_selection", {"mode": "color", "color_r": 10, "color_g": 120, "color_b": 240}
                )
                self.assertTrue(fill_res["filled"])

                al_res = await g.handle.call_tool_json(
                    "photoshop_align_layers",
                    {"layers": ["Shp_rectangle", "Shp_ellipse", "Shp_polygon"], "align": "center_h", "distribute": "horizontal"},
                )
                self.assertTrue(al_res["success"])

                self.assertEqual(
                    (await g.handle.call_tool_json("photoshop_manage_guides", {"action": "add", "orientation": "vertical", "position": 100}))["count"],
                    1,
                )
                self.assertEqual((await g.handle.call_tool_json("photoshop_manage_guides", {"action": "list"}))["count"], 1)
                self.assertEqual((await g.handle.call_tool_json("photoshop_manage_guides", {"action": "remove", "index": 0}))["count"], 0)
                self.assertEqual((await g.handle.call_tool_json("photoshop_manage_guides", {"action": "clear_all"}))["count"], 0)

                for fmt, fname in (("png", "layer_out.png"), ("webp", "layer_out.webp")):
                    out = g.tmpdir / fname
                    exp = await g.handle.call_tool_json(
                        "photoshop_export_layer", {"file_path": str(out), "layer": "Shp_ellipse", "format": fmt}
                    )
                    self.assertTrue(exp["verified"], exp)
                    self.assertGreater(exp["file_size_bytes"], 0)

        asyncio.run(_run())

    test_live_f2_12_selection_fill_styles_shapes_align_guides_export_layer.FEATURES = ("F2.12", "F2.13")  # type: ignore[attr-defined]


class TestTier4_PsLiveEndToEndWorkflow(unittest.TestCase):
    TIER = 4
    FEATURES = (
        "F2.1", "F2.2", "F2.3", "F2.4", "F2.5", "F2.6",
        "F2.7", "F2.8", "F2.9", "F2.10", "F2.11", "F2.12", "F2.13",
    )

    def test_live_f2_13_full_live_workflow_and_undo(self) -> None:
        async def _run() -> None:
            async with _LiveScratchGuard(self) as g:
                assert g.handle is not None
                await g.create_scratch_doc("t4_poster", width=400, height=300, fill="white")
                img = g.tmpdir / "poster_asset.png"
                img.write_bytes(_make_png_bytes(100, 100))

                self.assertTrue(
                    (await g.handle.call_tool_json(
                        "photoshop_create_shape_layer",
                        {"shape_type": "rectangle", "bounds": [0, 0, 400, 300], "fill_color": [24, 34, 58], "name": "BGShape"},
                    ))["success"]
                )
                self.assertTrue(
                    (await g.handle.call_tool_json(
                        "photoshop_place_image",
                        {"file_path": str(img), "name": "Hero", "x": 40, "y": 60, "width": 140, "height": 140},
                    ))["success"]
                )
                self.assertTrue(
                    (await g.handle.call_tool_json(
                        "photoshop_create_text_layer",
                        {"text": "LIVE POSTER", "x": 200, "y": 140, "size": 28, "color_r": 255, "color_g": 255, "color_b": 255, "name": "Headline"},
                    ))["success"]
                )
                self.assertTrue(
                    (await g.handle.call_tool_json(
                        "photoshop_create_adjustment_layer",
                        {"adjustment_type": "vibrance", "name": "Pop", "params": {"vibrance": 15, "saturation": 5}},
                    ))["success"]
                )
                self.assertTrue(
                    (await g.handle.call_tool_json(
                        "photoshop_set_layer_style", {"layer": "Headline", "style_type": "drop_shadow"}
                    ))["has_layer_style"]
                )

                for fmt, fname in (("jpg", "poster.jpg"), ("png", "poster.png")):
                    out = g.tmpdir / fname
                    exp = await g.handle.call_tool_json(
                        "photoshop_export_image", {"file_path": str(out), "format": fmt}
                    )
                    self.assertTrue(exp["verified"])
                    self.assertGreater(exp["file_size_bytes"], 0)

                und = await g.handle.call_tool_json("photoshop_undo", {"steps": 1})
                self.assertTrue(und["success"])
                hist = await g.handle.call_tool_json("photoshop_get_history", {"limit": 10})
                self.assertTrue(hist["success"])

        asyncio.run(_run())

    def test_live_f2_13_360_shadow_lift_preview_safety(self) -> None:
        async def _run() -> None:
            async with _LiveScratchGuard(self) as g:
                assert g.handle is not None
                pano_psd = g.tmpdir / "pano_2to1.psd"
                out_dir = g.tmpdir / "previews"
                out_dir.mkdir(parents=True, exist_ok=True)

                doc = await g.create_scratch_doc("pano", width=200, height=100, fill="white")
                self.assertTrue(
                    (await g.handle.call_tool_json(
                        "photoshop_create_adjustment_layer", {"adjustment_type": "curves", "name": "ShadowLift", "opacity": 80}
                    ))["success"]
                )
                self.assertTrue(
                    (await g.handle.call_tool_json(
                        "photoshop_save_document", {"file_path": str(pano_psd), "format": "psd"}
                    ))["verified"]
                )
                await g.handle.call_tool_json("photoshop_activate_document", {"name": pano_psd.name})
                await g.handle.call_tool_json("photoshop_close_document", {"save": False})

                res = await g.handle.call_tool_json(
                    "photoshop_360_shadow_lift_preview",
                    {
                        "file_paths": [str(pano_psd)],
                        "output_dir": str(out_dir),
                        "lift_opacity": 40,
                        "max_size": 640,
                        "curve_layer_name": "ShadowLift",
                    },
                )
                if len(g.pre_docs) > 0:
                    self.assertFalse(res["success"])
                else:
                    self.assertTrue(res["success"], res)
                    self.assertEqual(res["processed"], 1)
                    self.assertTrue((out_dir / "pano_2to1_shadow_lift_preview.jpg").is_file())

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
