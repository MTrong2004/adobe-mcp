"""Opaque-box E2E tests for Photoshop COM R2 tools (F2.7-F2.12, Tiers 1-3)."""
from __future__ import annotations

import math
import os
from pathlib import Path
import tempfile
import unittest
from typing import Any

from tests.e2e.helpers.ps_com_harness import (
    LIB_TEXT,
    MINIMAL_JPG_BYTES,
    MINIMAL_PNG_BYTES,
    ComStepResult,
    FakeComController,
    RecordedJsxCall,
    run_ps_mcp_with_fake_com,
)

MINIMAL_WEBP_BYTES = b"RIFF\x08\x00\x00\x00WEBPVP8 "

F2_7_TOOLS = ("photoshop_create_adjustment_layer",)
F2_8_TOOLS = (
    "photoshop_resize_image",
    "photoshop_resize_canvas",
    "photoshop_crop_document",
    "photoshop_trim_document",
    "photoshop_flip_rotate",
)
F2_9_TOOLS = ("photoshop_list_fonts", "photoshop_update_text_layer")
F2_10_TOOLS = (
    "photoshop_convert_to_smart_object",
    "photoshop_replace_smart_object",
    "photoshop_rasterize_layer",
    "photoshop_merge_layers",
    "photoshop_apply_filter",
)
F2_11_TOOLS = (
    "photoshop_sample_color",
    "photoshop_get_histogram",
    "photoshop_get_history",
    "photoshop_get_layer_details",
)
F2_12_TOOLS = (
    "photoshop_modify_selection",
    "photoshop_select_subject",
    "photoshop_fill_selection",
    "photoshop_set_layer_style",
    "photoshop_create_shape_layer",
    "photoshop_align_layers",
    "photoshop_manage_guides",
    "photoshop_export_layer",
)


def _assert_error(case: unittest.TestCase, res: Any, *substrings: str) -> None:
    case.assertIsInstance(res, dict)
    case.assertIs(res.get("success"), False, f"Expected failure response, got: {res!r}")
    err = str(res.get("error", ""))
    case.assertTrue(err.strip(), f"Expected non-empty error message, got: {res!r}")
    low = err.lower()
    for sub in substrings:
        case.assertIn(sub.lower(), low, f"Expected {sub!r} in error {err!r}")


async def _assert_rejected(
    case: unittest.TestCase,
    handle: Any,
    ctrl: FakeComController,
    tool_name: str,
    args: dict[str, Any],
    *substrings: str,
    allow_mcp_schema_error: bool = False,
) -> None:
    before = len(ctrl.state.calls)
    parsed = await handle.call_tool(tool_name, args)
    case.assertEqual(
        len(ctrl.state.calls),
        before,
        f"{tool_name} unexpectedly dispatched to COM for invalid args {args!r}",
    )
    if parsed.is_error:
        case.assertTrue(
            allow_mcp_schema_error,
            f"Unexpected MCP protocol error for {tool_name}({args!r}): {parsed.text_blocks!r}",
        )
        text = "\n".join(parsed.text_blocks).lower()
        case.assertTrue(text.strip(), f"Expected error text on MCP error for {tool_name}")
        for sub in substrings:
            case.assertIn(sub.lower(), text, f"Expected {sub!r} in MCP error {text!r}")
        return
    _assert_error(case, parsed.payload, *substrings)


def _schema_props(tool: Any) -> dict[str, Any]:
    return dict((tool.inputSchema or {}).get("properties") or {})


def _schema_enum_values(prop: dict[str, Any]) -> set[str]:
    vals: set[str] = set()
    if "enum" in prop and isinstance(prop["enum"], list):
        vals.update(str(v) for v in prop["enum"])
    for key in ("anyOf", "oneOf"):
        for sub in prop.get(key) or []:
            if isinstance(sub, dict) and "enum" in sub:
                vals.update(str(v) for v in sub["enum"])
    return vals


# =====================================================================
# F2.7 — Adjustment Layers
# =====================================================================


class TestTier1_F2_7_AdjustmentLayers(unittest.TestCase):
    TIER = 1
    FEATURES = ("F2.7",)

    def test_f2_7_t1_schema_and_all_10_adjustment_types_dispatch(self) -> None:
        all_types = (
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

        async def _scenario(handle, ctrl: FakeComController) -> None:
            tools = await handle.list_tools()
            self.assertIn("photoshop_create_adjustment_layer", tools)
            props = _schema_props(tools["photoshop_create_adjustment_layer"])
            self.assertEqual(_schema_enum_values(props["adjustment_type"]), set(all_types))

            for adj_type in all_types:
                res = await handle.call_tool_json(
                    "photoshop_create_adjustment_layer",
                    {"adjustment_type": adj_type},
                )
                self.assertIs(res["success"], True, f"{adj_type} failed: {res!r}")

            self.assertEqual(len(ctrl.state.calls), 10)
            for idx, adj_type in enumerate(all_types):
                call = ctrl.state.calls[idx]
                self.assertTrue(call.has_lib)
                self.assertIs(call.history, True)
                self.assertEqual(call.args["adjustment_type"], adj_type)
                self.assertIn('cTID("AdjL")', call.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_7_t1_curves_per_channel_and_levels_per_channel_params(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            r1 = await handle.call_tool_json(
                "photoshop_create_adjustment_layer",
                {
                    "adjustment_type": "curves",
                    "params": {"channels": {"red": [[0, 0], [128, 160], [255, 255]]}},
                },
            )
            self.assertIs(r1["success"], True)

            r2 = await handle.call_tool_json(
                "photoshop_create_adjustment_layer",
                {
                    "adjustment_type": "levels",
                    "params": {
                        "channels": {
                            "blue": {"input": [10, 240], "gamma": 1.2, "output": [5, 250]}
                        }
                    },
                },
            )
            self.assertIs(r2["success"], True)

            self.assertEqual(len(ctrl.state.calls), 2)
            c1, c2 = ctrl.state.calls
            self.assertEqual(
                c1.args["params"]["entries"],
                [{"channel": "red", "points": [[0.0, 0.0], [128.0, 160.0], [255.0, 255.0]]}],
            )
            self.assertIn("__adjChannel(ce.channel, m)", c1.body)
            self.assertIn('cTID("Crvs")', c1.body)

            self.assertEqual(
                c2.args["params"]["entries"],
                [
                    {
                        "channel": "blue",
                        "input_black": 10,
                        "input_white": 240,
                        "gamma": 1.2,
                        "output_black": 5,
                        "output_white": 250,
                    }
                ],
            )
            self.assertIn("__adjChannel(le.channel, m)", c2.body)
            self.assertIn('cTID("Lvls")', c2.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_7_t1_clipped_opacity_layer_targeting(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            res = await handle.call_tool_json(
                "photoshop_create_adjustment_layer",
                {
                    "adjustment_type": "vibrance",
                    "name": "V1",
                    "clipped": True,
                    "opacity": 65,
                    "params": {"vibrance": 20, "saturation": -10},
                    "layer": "Hero",
                },
            )
            self.assertIs(res["success"], True)
            call = ctrl.state.calls[0]
            self.assertIs(call.history, True)
            self.assertIs(call.args["clipped"], True)
            self.assertEqual(call.args["opacity"], 65.0)
            self.assertEqual(call.args["layer"], "Hero")
            self.assertEqual(call.args["name"], "V1")
            self.assertEqual(call.args["params"], {"vibrance": 20, "saturation": -10})
            self.assertIn("anchor.isBackgroundLayer", call.body)
            self.assertIn("l.grouped = true", call.body)
            self.assertIn("if (!l.grouped) throw", call.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_7_t1_hue_sat_colorize_and_ranges_and_bw_tint(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            r1 = await handle.call_tool_json(
                "photoshop_create_adjustment_layer",
                {
                    "adjustment_type": "hue_saturation",
                    "params": {
                        "colorize": False,
                        "ranges": {"reds": {"hue": 10, "saturation": -15, "lightness": 5}},
                    },
                },
            )
            r2 = await handle.call_tool_json(
                "photoshop_create_adjustment_layer",
                {
                    "adjustment_type": "hue_saturation",
                    "params": {"colorize": True, "hue": 210, "saturation": 40},
                },
            )
            r3 = await handle.call_tool_json(
                "photoshop_create_adjustment_layer",
                {
                    "adjustment_type": "black_and_white",
                    "params": {"tint_color": [200, 150, 100]},
                },
            )
            self.assertIs(r1["success"], True)
            self.assertIs(r2["success"], True)
            self.assertIs(r3["success"], True)

            c1, c2, c3 = ctrl.state.calls
            self.assertEqual(len(c1.args["params"]["ranges"]), 1)
            rg = c1.args["params"]["ranges"][0]
            self.assertEqual(
                rg,
                {
                    "local_range": 1,
                    "begin_ramp": 315,
                    "begin_sustain": 345,
                    "end_sustain": 15,
                    "end_ramp": 45,
                    "hue": 10,
                    "saturation": -15,
                    "lightness": 5,
                },
            )
            self.assertIs(c2.args["params"]["colorize"], True)
            self.assertIn('td.putBoolean(cTID("Clrz"), !!P.colorize)', c2.body)
            self.assertIs(c3.args["params"]["use_tint"], True)
            self.assertEqual(c3.args["params"]["tint_color"], [200.0, 150.0, 100.0])

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_7_t1_gradient_map_stops_sorted_and_photo_filter_preset(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            r1 = await handle.call_tool_json(
                "photoshop_create_adjustment_layer",
                {
                    "adjustment_type": "gradient_map",
                    "params": {
                        "stops": [
                            {"color": [255, 255, 255], "location": 100},
                            {"color": [0, 0, 0], "location": 0},
                        ]
                    },
                },
            )
            r2 = await handle.call_tool_json(
                "photoshop_create_adjustment_layer",
                {
                    "adjustment_type": "photo_filter",
                    "params": {"preset": "warming_85"},
                },
            )
            self.assertIs(r1["success"], True)
            self.assertIs(r2["success"], True)

            c1, c2 = ctrl.state.calls
            stops = c1.args["params"]["stops"]
            self.assertEqual([s["location"] for s in stops], [0.0, 100.0])
            self.assertEqual(stops[0]["color"], [0.0, 0.0, 0.0])
            self.assertEqual(c2.args["params"]["color"], [236.0, 138.0, 0.0])
            self.assertEqual(c2.args["params"]["density"], 25)

        run_ps_mcp_with_fake_com(_scenario)


class TestTier2_F2_7_AdjustmentLayers(unittest.TestCase):
    TIER = 2
    FEATURES = ("F2.7",)

    def test_f2_7_t2_invalid_adjustment_type_and_unknown_params_rejected(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_adjustment_layer",
                {"adjustment_type": "sepia"},
                allow_mcp_schema_error=True,
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_adjustment_layer",
                {"adjustment_type": "curves", "params": {"unknown": 1}},
                "unknown curves params",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_adjustment_layer",
                {
                    "adjustment_type": "curves",
                    "params": {"points": [[0, 0], [255, 255]], "channels": {"red": [[0, 0], [255, 255]]}},
                },
                "not both",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_adjustment_layer",
                {
                    "adjustment_type": "levels",
                    "params": {"channels": {"red": {"gamma": 1.1}}, "gamma": 1.0},
                },
                "cannot combine",
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_7_t2_curves_non_increasing_x_and_out_of_range_rejected(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_adjustment_layer",
                {"adjustment_type": "curves", "params": {"points": [[0, 0], [128, 128], [128, 200]]}},
                "strictly increasing",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_adjustment_layer",
                {"adjustment_type": "curves", "params": {"points": [[0, 0]]}},
                "2–16",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_adjustment_layer",
                {"adjustment_type": "curves", "params": {"points": [[0, 0], [256, 255]]}},
                "between 0 and 255",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_adjustment_layer",
                {"adjustment_type": "curves", "params": {"channels": {"invalid": [[0, 0], [255, 255]]}}},
                "unknown curves channel",
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_7_t2_levels_bounds_and_gamma_rejected(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            bad_cases = [
                ({"input_black": 255}, "input_black"),
                ({"input_white": 0}, "input_white"),
                ({"input_black": 100, "input_white": 100}, "input_black must be < input_white"),
                ({"gamma": 0.09}, "gamma"),
                ({"gamma": 10.0}, "gamma"),
                ({"output_black": True}, "output_black"),
            ]
            for params, sub in bad_cases:
                await _assert_rejected(
                    self,
                    handle,
                    ctrl,
                    "photoshop_create_adjustment_layer",
                    {"adjustment_type": "levels", "params": params},
                    sub,
                )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_7_t2_hue_sat_colorize_ranges_and_bc_legacy_bounds(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_adjustment_layer",
                {"adjustment_type": "hue_saturation", "params": {"colorize": True, "hue": -10}},
                "0 and 360",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_adjustment_layer",
                {
                    "adjustment_type": "hue_saturation",
                    "params": {"colorize": True, "ranges": {"reds": {"hue": 5}}},
                },
                "ranges cannot be used",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_adjustment_layer",
                {"adjustment_type": "brightness_contrast", "params": {"use_legacy": False, "contrast": -51}},
                "-50 and 100",
            )
            ok = await handle.call_tool_json(
                "photoshop_create_adjustment_layer",
                {"adjustment_type": "brightness_contrast", "params": {"use_legacy": True, "contrast": -100}},
            )
            self.assertIs(ok["success"], True)
            self.assertEqual(len(ctrl.state.calls), 1)
            self.assertIs(ctrl.state.calls[0].args["params"]["use_legacy"], True)
            self.assertEqual(ctrl.state.calls[0].args["params"]["contrast"], -100)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_7_t2_exposure_gradient_photo_filter_bounds_and_mode_guards(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_adjustment_layer",
                {"adjustment_type": "exposure", "params": {"gamma": 1.0, "gamma_correction": 1.1}},
                "not both",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_adjustment_layer",
                {"adjustment_type": "exposure", "params": {"offset": 0.6}},
                "offset",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_adjustment_layer",
                {
                    "adjustment_type": "gradient_map",
                    "params": {"stops": [{"color": [0, 0, 0], "location": 0}]},
                },
                "2–32",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_adjustment_layer",
                {
                    "adjustment_type": "photo_filter",
                    "params": {"preset": "warming_85", "color": [255, 0, 0]},
                },
                "not both",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_adjustment_layer",
                {"adjustment_type": "photo_filter", "params": {"density": 0}},
                "density",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_adjustment_layer",
                {"adjustment_type": "photo_filter", "params": {"density": 101}},
                "density",
            )

            ok = await handle.call_tool_json(
                "photoshop_create_adjustment_layer",
                {"adjustment_type": "exposure", "params": {"exposure": 0.5, "offset": -0.05, "gamma_correction": 1.1}},
            )
            self.assertIs(ok["success"], True)
            body = ctrl.state.calls[0].body
            for mode_name in ("DocumentMode.BITMAP", "DocumentMode.INDEXEDCOLOR", "DocumentMode.MULTICHANNEL"):
                self.assertIn(mode_name, body)
            self.assertIn("BitsPerChannelType.THIRTYTWO", body)

        run_ps_mcp_with_fake_com(_scenario)


# =====================================================================
# F2.8 — Canvas & Image Geometry
# =====================================================================


class TestTier1_F2_8_CanvasAndImageGeometry(unittest.TestCase):
    TIER = 1
    FEATURES = ("F2.8",)

    def test_f2_8_t1_geometry_schemas_and_resize_image_proportional(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            tools = await handle.list_tools()
            for name in F2_8_TOOLS:
                self.assertIn(name, tools)

            res = await handle.call_tool_json(
                "photoshop_resize_image",
                {"width": 800, "resample": "bicubic_sharper"},
            )
            self.assertIs(res["success"], True)
            call = ctrl.state.calls[0]
            self.assertIs(call.history, True)
            self.assertEqual(call.args["width"], 800)
            self.assertIsNone(call.args["height"])
            self.assertEqual(call.args["resample"], "bicubic_sharper")
            self.assertIn("ResampleMethod.BICUBICSHARPER", call.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_8_t1_resize_canvas_anchor_relative_and_fill_color(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            res = await handle.call_tool_json(
                "photoshop_resize_canvas",
                {
                    "width": 200,
                    "height": -50,
                    "anchor": "top_left",
                    "relative": True,
                    "fill_color": [255, 255, 255],
                },
            )
            self.assertIs(res["success"], True)
            call = ctrl.state.calls[0]
            self.assertIs(call.history, True)
            self.assertIs(call.args["relative"], True)
            self.assertEqual(call.args["anchor"], "top_left")
            self.assertEqual(call.args["fill_color"], [255.0, 255.0, 255.0])
            self.assertIn("__anchor(ARGS.anchor)", call.body)
            self.assertIn("prevBg = app.backgroundColor", call.body)
            self.assertIn("finally", call.body)
            self.assertIn("app.backgroundColor = prevBg", call.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_8_t1_crop_document_destructive_and_nondestructive(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            r1 = await handle.call_tool_json(
                "photoshop_crop_document",
                {
                    "left": 10,
                    "top": 20,
                    "right": 310,
                    "bottom": 220,
                    "delete_cropped_pixels": True,
                    "angle": 5.0,
                },
            )
            r2 = await handle.call_tool_json(
                "photoshop_crop_document",
                {
                    "left": 10,
                    "top": 20,
                    "right": 310,
                    "bottom": 220,
                    "delete_cropped_pixels": False,
                    "angle": 0.0,
                },
            )
            self.assertIs(r1["success"], True)
            self.assertIs(r2["success"], True)

            c1, c2 = ctrl.state.calls
            self.assertIs(c1.history, True)
            self.assertIs(c2.history, True)
            self.assertIn("d.crop(bounds, ARGS.angle)", c1.body)
            self.assertIn('executeAction(cTID("Crop"), desc, DialogModes.NO)', c2.body)
            self.assertIn('desc.putBoolean(cTID("Dlt "), false)', c2.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_8_t1_trim_document_modes_and_background_guard(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            r1 = await handle.call_tool_json(
                "photoshop_trim_document",
                {"based_on": "transparent", "top": True, "bottom": False, "left": True, "right": True},
            )
            r2 = await handle.call_tool_json(
                "photoshop_trim_document",
                {"based_on": "top_left"},
            )
            self.assertIs(r1["success"], True)
            self.assertIs(r2["success"], True)

            c1, c2 = ctrl.state.calls
            self.assertIs(c1.history, True)
            self.assertIs(c2.history, True)
            self.assertIn("TrimType.TRANSPARENT", c1.body)
            self.assertIn("TrimType.TOPLEFT", c2.body)
            self.assertIn("d.layers[0].isBackgroundLayer", c1.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_8_t1_flip_rotate_canvas_and_layer(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            r1 = await handle.call_tool_json(
                "photoshop_flip_rotate",
                {"target": "canvas", "direction": "horizontal"},
            )
            r2 = await handle.call_tool_json(
                "photoshop_flip_rotate",
                {"target": "layer", "layer": "L1", "angle": 45},
            )
            self.assertIs(r1["success"], True)
            self.assertIs(r2["success"], True)

            c1, c2 = ctrl.state.calls
            self.assertIs(c1.history, True)
            self.assertIs(c2.history, True)
            self.assertIn("d.flipCanvas", c1.body)
            self.assertIn("Direction.HORIZONTAL", c1.body)
            self.assertIn("l.isBackgroundLayer", c2.body)
            self.assertIn("l.allLocked", c2.body)
            self.assertIn("l.rotate(ARGS.angle, AnchorPosition.MIDDLECENTER)", c2.body)

        run_ps_mcp_with_fake_com(_scenario)


class TestTier2_F2_8_CanvasAndImageGeometry(unittest.TestCase):
    TIER = 2
    FEATURES = ("F2.8",)

    def test_f2_8_t2_resize_image_mutual_exclusion_and_resample_none(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(self, handle, ctrl, "photoshop_resize_image", {}, "at least one")
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_resize_image",
                {"width": 100, "height": 100, "constrain_proportions": True},
                "not both",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_resize_image",
                {"width": 100, "resample": "none"},
                "resample='none'",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_resize_image",
                {"width": 0},
                "width",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_resize_image",
                {"resolution": 24001},
                "resolution",
            )

            ok = await handle.call_tool_json(
                "photoshop_resize_image",
                {"resample": "none", "resolution": 300},
            )
            self.assertIs(ok["success"], True)
            self.assertEqual(len(ctrl.state.calls), 1)
            self.assertEqual(ctrl.state.calls[0].args["resample"], "none")
            self.assertEqual(ctrl.state.calls[0].args["resolution"], 300)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_8_t2_resize_canvas_bounds_and_invalid_anchor_fill(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(self, handle, ctrl, "photoshop_resize_canvas", {}, "at least one")
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_resize_canvas",
                {"width": 0, "relative": False},
                "between 1 and 300000",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_resize_canvas",
                {"width": 100, "anchor": "center"},
                allow_mcp_schema_error=True,
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_resize_canvas",
                {"width": 100, "fill_color": [256, 0, 0]},
                "between 0 and 255",
            )

            ok = await handle.call_tool_json(
                "photoshop_resize_canvas",
                {"width": -100, "relative": True},
            )
            self.assertIs(ok["success"], True)
            self.assertEqual(len(ctrl.state.calls), 1)
            self.assertIn("if (newW < 1 || newH < 1) throw", ctrl.state.calls[0].body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_8_t2_crop_document_bounds_and_subpixel_size(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_crop_document",
                {"left": 10, "top": 0, "right": 10, "bottom": 20},
                "right > left",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_crop_document",
                {"left": 0, "top": 20, "right": 20, "bottom": 10},
                "bottom > top",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_crop_document",
                {"left": 0, "top": 0, "right": 0.5, "bottom": 10},
                "at least 1x1",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_crop_document",
                {"left": 0, "top": 0, "right": 10, "bottom": 10, "angle": float("nan")},
                allow_mcp_schema_error=True,
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_8_t2_trim_document_all_edges_false_and_bad_based_on(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_trim_document",
                {"top": False, "bottom": False, "left": False, "right": False},
                "at least one edge",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_trim_document",
                {"based_on": "center"},
                allow_mcp_schema_error=True,
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_8_t2_flip_rotate_mutual_exclusion_and_canvas_with_layer(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_flip_rotate",
                {"target": "canvas"},
                "either direction",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_flip_rotate",
                {"target": "canvas", "direction": "horizontal", "angle": 90},
                "not both",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_flip_rotate",
                {"target": "canvas", "layer": "L1", "direction": "horizontal"},
                "do not specify layer",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_flip_rotate",
                {"target": "canvas", "angle": float("inf")},
                allow_mcp_schema_error=True,
            )

        run_ps_mcp_with_fake_com(_scenario)


# =====================================================================
# F2.9 — Text Formatting & Fonts
# =====================================================================


class TestTier1_F2_9_TextFormattingAndFonts(unittest.TestCase):
    TIER = 1
    FEATURES = ("F2.9",)

    def test_f2_9_t1_schemas_for_list_fonts_and_update_text_layer(self) -> None:
        async def _scenario(handle, _ctrl: FakeComController) -> None:
            tools = await handle.list_tools()
            for name in F2_9_TOOLS:
                self.assertIn(name, tools)

            props = _schema_props(tools["photoshop_update_text_layer"])
            self.assertEqual(
                _schema_enum_values(props["justification"]),
                {
                    "left",
                    "center",
                    "right",
                    "left_justified",
                    "center_justified",
                    "right_justified",
                    "fully_justified",
                },
            )
            self.assertEqual(
                _schema_enum_values(props["anti_alias"]),
                {"none", "sharp", "crisp", "strong", "smooth"},
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_9_t1_list_fonts_query_and_limit(self) -> None:
        fake_fonts = {
            "total_fonts": 300,
            "matched": 4,
            "returned": 1,
            "truncated": True,
            "fonts": [{"name": "Arial", "postScriptName": "ArialMT", "family": "Arial", "style": "Regular"}],
        }

        async def _scenario(handle, ctrl: FakeComController) -> None:
            res = await handle.call_tool_json(
                "photoshop_list_fonts",
                {"query": "Arial", "limit": 25},
            )
            self.assertIs(res["success"], True)
            self.assertEqual(res["fonts"][0]["postScriptName"], "ArialMT")
            call = ctrl.state.calls[0]
            self.assertIs(call.history, False)
            self.assertEqual(call.args, {"query": "Arial", "limit": 25})

        run_ps_mcp_with_fake_com(
            _scenario,
            steps=[ComStepResult(payload=fake_fonts)],
        )

    def test_f2_9_t1_update_text_layer_full_formatting_dispatch(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            res = await handle.call_tool_json(
                "photoshop_update_text_layer",
                {
                    "layer": "Title",
                    "text": "Line1\nLine2",
                    "font": "Arial",
                    "size": 48,
                    "color_r": 10,
                    "color_g": 20,
                    "color_b": 30,
                    "justification": "center",
                    "leading": 60,
                    "tracking": 50,
                    "faux_bold": True,
                    "faux_italic": False,
                    "anti_alias": "crisp",
                    "position_x": 100,
                    "position_y": 200,
                },
            )
            self.assertIs(res["success"], True)
            call = ctrl.state.calls[0]
            self.assertIs(call.history, True)
            self.assertIn("__resolveFont(ARGS.font)", call.body)
            self.assertIn("ARGS.size * 72 / d.resolution", call.body)
            self.assertIn("ARGS.leading * 72 / d.resolution", call.body)
            self.assertIn("TypeUnits.POINTS", call.body)
            self.assertIn('replace(/\\r\\n|\\n/g, "\\r")', call.body)
            self.assertIn("__layerInfo(l, l.name, 0, 0)", call.body)
            self.assertIn("__textInfo(l, d)", call.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_9_t1_update_text_layer_auto_leading_and_point_text_guard(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            res = await handle.call_tool_json(
                "photoshop_update_text_layer",
                {"layer": "Title", "leading": "auto", "justification": "left_justified"},
            )
            self.assertIs(res["success"], True)
            call = ctrl.state.calls[0]
            self.assertEqual(call.args["leading"], "auto")
            self.assertEqual(call.args["justification"], "left_justified")
            self.assertIn("t.useAutoLeading = true", call.body)
            self.assertIn("TextType.POINTTEXT && /_justified$/", call.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_9_t1_lib_jsx_text_info_helper_included(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            res = await handle.call_tool_json(
                "photoshop_update_text_layer",
                {"layer": "Title", "text": "Hi"},
            )
            self.assertIs(res["success"], True)
            call = ctrl.state.calls[0]
            self.assertTrue(call.has_lib)
            for field in (
                "size_px",
                "size_pt",
                "color",
                "justification",
                "auto_leading",
                "leading_px",
                "tracking",
                "faux_bold",
                "faux_italic",
                "anti_alias",
                "text_kind",
                "position",
            ):
                self.assertIn(field, LIB_TEXT)

        run_ps_mcp_with_fake_com(_scenario)


class TestTier2_F2_9_TextFormattingAndFonts(unittest.TestCase):
    TIER = 2
    FEATURES = ("F2.9",)

    def test_f2_9_t2_list_fonts_limit_and_control_char_bounds(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(self, handle, ctrl, "photoshop_list_fonts", {"limit": 0}, "between 1 and 1000")
            await _assert_rejected(self, handle, ctrl, "photoshop_list_fonts", {"limit": 1001}, "between 1 and 1000")
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_list_fonts",
                {"limit": True},
                allow_mcp_schema_error=True,
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_list_fonts",
                {"query": "bad\n"},
                "control characters",
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_9_t2_update_text_layer_requires_at_least_one_property(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_update_text_layer",
                {"layer": "Title"},
                "specify at least one",
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_9_t2_update_text_layer_partial_rgb_and_out_of_range_rejected(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_update_text_layer",
                {"layer": "Title", "color_r": 10},
                "color_r, color_g, color_b",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_update_text_layer",
                {"layer": "Title", "color_r": 256, "color_g": 0, "color_b": 0},
                "between 0 and 255",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_update_text_layer",
                {"layer": "Title", "size": 0},
                "size",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_update_text_layer",
                {"layer": "Title", "size": 10001},
                "size",
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_9_t2_update_text_layer_leading_and_tracking_bounds(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_update_text_layer",
                {"layer": "Title", "leading": "manual"},
                "'auto'",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_update_text_layer",
                {"layer": "Title", "leading": 0},
                "leading",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_update_text_layer",
                {"layer": "Title", "leading": 10001},
                "leading",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_update_text_layer",
                {"layer": "Title", "tracking": -1001},
                "tracking",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_update_text_layer",
                {"layer": "Title", "tracking": 10001},
                "tracking",
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_9_t2_update_text_layer_font_empty_and_bad_enum_rejected(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_update_text_layer",
                {"layer": "Title", "font": ""},
                "non-empty",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_update_text_layer",
                {"layer": "Title", "font": "  "},
                "non-empty",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_update_text_layer",
                {"layer": "Title", "justification": "middle"},
                allow_mcp_schema_error=True,
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_update_text_layer",
                {"layer": "Title", "anti_alias": "blurry"},
                allow_mcp_schema_error=True,
            )

        run_ps_mcp_with_fake_com(_scenario)


# =====================================================================
# F2.10 — Smart Objects, Merge & Filters
# =====================================================================


class TestTier1_F2_10_SmartObjectsMergeAndFilters(unittest.TestCase):
    TIER = 1
    FEATURES = ("F2.10",)

    def test_f2_10_t1_schemas_and_convert_to_smart_object(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            tools = await handle.list_tools()
            for name in F2_10_TOOLS:
                self.assertIn(name, tools)

            r1 = await handle.call_tool_json("photoshop_convert_to_smart_object", {"layer": "L1"})
            r2 = await handle.call_tool_json("photoshop_convert_to_smart_object", {"layers": ["L1", "L2"]})
            self.assertIs(r1["success"], True)
            self.assertIs(r2["success"], True)

            for call in ctrl.state.calls:
                self.assertIs(call.history, True)
                self.assertIn("__selectIds(ids)", call.body)
                self.assertIn('sTID("newPlacedLayer")', call.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_10_t1_replace_smart_object_with_real_temp_file(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e2e_so_") as tmpdir:
            img = Path(tmpdir) / "replacement.png"
            img.write_bytes(MINIMAL_PNG_BYTES)

            async def _scenario(handle, ctrl: FakeComController) -> None:
                res = await handle.call_tool_json(
                    "photoshop_replace_smart_object",
                    {"file_path": str(img), "layer": "SO"},
                )
                self.assertIs(res["success"], True)
                call = ctrl.state.calls[0]
                self.assertIs(call.history, True)
                self.assertEqual(call.args["file_path"], str(img.resolve()))
                self.assertIn("LayerKind.SMARTOBJECT", call.body)
                self.assertIn('sTID("placedLayerReplaceContents")', call.body)

            run_ps_mcp_with_fake_com(_scenario)

    def test_f2_10_t1_rasterize_layer_targets(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            r1 = await handle.call_tool_json(
                "photoshop_rasterize_layer",
                {"layer": "T1", "target": "text"},
            )
            r2 = await handle.call_tool_json(
                "photoshop_rasterize_layer",
                {"layer": "S1", "target": "layer_style"},
            )
            self.assertIs(r1["success"], True)
            self.assertIs(r2["success"], True)

            c1, c2 = ctrl.state.calls
            self.assertIs(c1.history, True)
            self.assertIs(c2.history, True)
            self.assertIn("RasterizeType.TEXTCONTENTS", c1.body)
            self.assertIn('sTID("rasterizeLayer")', c2.body)
            self.assertIn('sTID("layerStyle")', c2.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_10_t1_merge_layers_all_four_modes(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            r1 = await handle.call_tool_json("photoshop_merge_layers", {"mode": "merge_down", "layer": "Top"})
            r2 = await handle.call_tool_json("photoshop_merge_layers", {"mode": "merge_visible"})
            r3 = await handle.call_tool_json("photoshop_merge_layers", {"mode": "merge_selected", "layers": ["A", "B"]})
            r4 = await handle.call_tool_json("photoshop_merge_layers", {"mode": "flatten_image"})
            for r in (r1, r2, r3, r4):
                self.assertIs(r["success"], True)

            c1, c2, c3, c4 = ctrl.state.calls
            for c in (c1, c2, c3, c4):
                self.assertIs(c.history, True)
            self.assertIn("l.merge()", c1.body)
            self.assertIn("d.mergeVisibleLayers()", c2.body)
            self.assertIn('cTID("Mrg2")', c3.body)
            self.assertIn("d.flatten()", c4.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_10_t1_apply_filter_all_six_types(self) -> None:
        cases = [
            ("gaussian_blur", {"radius": 4.5}, "applyGaussianBlur"),
            ("motion_blur", {"angle": 30, "distance": 12}, "applyMotionBlur"),
            ("unsharp_mask", {"amount": 120, "radius": 1.5, "threshold": 2}, "applyUnSharpMask"),
            ("smart_sharpen", {"amount": 110, "radius": 2.0, "remove": "lens_blur"}, 'sTID("smartSharpen")'),
            ("high_pass", {"radius": 8.0}, "applyHighPass"),
            ("add_noise", {"amount": 4.0, "distribution": "uniform", "monochromatic": True}, "applyAddNoise"),
        ]

        async def _scenario(handle, ctrl: FakeComController) -> None:
            for ftype, params, _ in cases:
                res = await handle.call_tool_json(
                    "photoshop_apply_filter",
                    {"layer": "L1", "filter_type": ftype, "params": params},
                )
                self.assertIs(res["success"], True)

            self.assertEqual(len(ctrl.state.calls), len(cases))
            for idx, (ftype, _, expected_api) in enumerate(cases):
                call = ctrl.state.calls[idx]
                self.assertIs(call.history, True)
                self.assertEqual(call.args["filter_type"], ftype)
                self.assertIn(expected_api, call.body)
                self.assertIn("is_smart_filter", call.body)
                self.assertIn("l.typename == \"LayerSet\"", call.body)
                self.assertIn("!l.visible", call.body)
                self.assertIn("l.allLocked || l.pixelsLocked", call.body)

        run_ps_mcp_with_fake_com(_scenario)


class TestTier2_F2_10_SmartObjectsMergeAndFilters(unittest.TestCase):
    TIER = 2
    FEATURES = ("F2.10",)

    def test_f2_10_t2_convert_to_smart_object_mutual_exclusion_and_empty_layers(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_convert_to_smart_object",
                {"layer": "A", "layers": ["B"]},
                "not both",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_convert_to_smart_object",
                {"layers": []},
                "non-empty list",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_convert_to_smart_object",
                {"layers": [""]},
                "non-empty strings",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_convert_to_smart_object",
                {"layer": "bad\x00"},
                "control characters",
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_10_t2_replace_smart_object_missing_dir_ads_unc_broken_symlink(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e2e_so_bad_") as tmpdir:
            base = Path(tmpdir)
            missing = base / "nope.png"
            subdir = base / "folder"
            subdir.mkdir()
            broken_link = base / "broken.png"
            try:
                os.symlink(base / "nonexistent_target.png", broken_link)
                has_broken_link = True
            except OSError:
                has_broken_link = False

            async def _scenario(handle, ctrl: FakeComController) -> None:
                await _assert_rejected(
                    self,
                    handle,
                    ctrl,
                    "photoshop_replace_smart_object",
                    {"file_path": str(missing), "layer": "SO"},
                    "file not found",
                )
                await _assert_rejected(
                    self,
                    handle,
                    ctrl,
                    "photoshop_replace_smart_object",
                    {"file_path": str(subdir), "layer": "SO"},
                    "regular file",
                )
                await _assert_rejected(
                    self,
                    handle,
                    ctrl,
                    "photoshop_replace_smart_object",
                    {"file_path": r"C:\tmp\a.png:ads", "layer": "SO"},
                    "alternate data stream",
                )
                await _assert_rejected(
                    self,
                    handle,
                    ctrl,
                    "photoshop_replace_smart_object",
                    {"file_path": r"\\server\share\a.png", "layer": "SO"},
                    "unc",
                )
                if has_broken_link:
                    await _assert_rejected(
                        self,
                        handle,
                        ctrl,
                        "photoshop_replace_smart_object",
                        {"file_path": str(broken_link), "layer": "SO"},
                        "broken symlink",
                    )

            run_ps_mcp_with_fake_com(_scenario)

    def test_f2_10_t2_rasterize_layer_unknown_target_rejected(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_rasterize_layer",
                {"layer": "L1", "target": "smart_filter"},
                allow_mcp_schema_error=True,
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_rasterize_layer",
                {"layer": "bad\n", "target": "entire"},
                "control characters",
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_10_t2_merge_layers_mode_constraints(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_merge_layers",
                {"mode": "merge_selected"},
                "requires layers",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_merge_layers",
                {"mode": "merge_selected", "layer": "A", "layers": ["B", "C"]},
                "do not combine",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_merge_layers",
                {"mode": "merge_down", "layers": ["A", "B"]},
                "at most one",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_merge_layers",
                {"mode": "merge_visible", "layer": "A"},
                "does not take",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_merge_layers",
                {"mode": "flatten_image", "layers": ["A"]},
                "does not take",
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_10_t2_apply_filter_param_bounds_and_unknown_keys(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            bad_cases = [
                ("gaussian_blur", {"radius": 0.05}, "0.1 and 1000"),
                ("gaussian_blur", {"radius": 1001}, "0.1 and 1000"),
                ("gaussian_blur", {"x": 1}, "unknown gaussian_blur"),
                ("motion_blur", {"angle": 361}, "-360 and 360"),
                ("motion_blur", {"distance": 0.5}, "1.0 and 2000"),
                ("unsharp_mask", {"amount": 501}, "1.0 and 500"),
                ("unsharp_mask", {"threshold": 256}, "0 and 255"),
                ("smart_sharpen", {"remove": "bad"}, "unknown smart_sharpen.remove"),
                ("add_noise", {"distribution": "bad"}, "unknown add_noise.distribution"),
            ]
            for ftype, params, sub in bad_cases:
                await _assert_rejected(
                    self,
                    handle,
                    ctrl,
                    "photoshop_apply_filter",
                    {"layer": "L1", "filter_type": ftype, "params": params},
                    sub,
                )

        run_ps_mcp_with_fake_com(_scenario)


# =====================================================================
# F2.11 — Color Sampling, Histogram, History & Layer Details
# =====================================================================


class TestTier1_F2_11_SampleHistogramHistoryLayerDetails(unittest.TestCase):
    TIER = 1
    FEATURES = ("F2.11",)

    def test_f2_11_t1_schemas_for_all_four_inspection_tools(self) -> None:
        async def _scenario(handle, _ctrl: FakeComController) -> None:
            tools = await handle.list_tools()
            for name in F2_11_TOOLS:
                self.assertIn(name, tools)

            hist_props = _schema_props(tools["photoshop_get_histogram"])
            self.assertEqual(hist_props["bins_count"].get("default"), 256)
            self.assertEqual(hist_props["channel"].get("default"), "composite")
            self.assertIs(hist_props["include_bins"].get("default"), False)

            history_props = _schema_props(tools["photoshop_get_history"])
            self.assertEqual(history_props["limit"].get("default"), 100)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_11_t1_sample_color_point_and_region_nondestructive(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            r1 = await handle.call_tool_json("photoshop_sample_color", {"x": 10, "y": 20})
            r2 = await handle.call_tool_json("photoshop_sample_color", {"region": [0, 0, 50, 50]})
            self.assertIs(r1["success"], True)
            self.assertIs(r2["success"], True)

            c1, c2 = ctrl.state.calls
            self.assertIs(c1.history, False)
            self.assertIs(c2.history, False)
            self.assertIn('d.duplicate("mcp_sample_tmp", true)', c1.body)
            self.assertIn("tmpDoc.colorSamplers.removeAll()", c1.body)
            self.assertIn("colorSamplers.add", c1.body)
            self.assertIn("sampler.remove()", c1.body)
            self.assertIn("tmpDoc.close(SaveOptions.DONOTSAVECHANGES)", c1.body)
            self.assertIn("finally", c1.body)
            self.assertIn('d.duplicate("mcp_sample_tmp", true)', c2.body)
            self.assertIn("c.close(SaveOptions.DONOTSAVECHANGES)", c2.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_11_t1_get_histogram_composite_and_bins(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            res = await handle.call_tool_json(
                "photoshop_get_histogram",
                {"channel": "red", "include_bins": True, "bins_count": 16},
            )
            self.assertIs(res["success"], True)
            call = ctrl.state.calls[0]
            self.assertIs(call.history, False)
            self.assertEqual(call.args, {"channel": "red", "include_bins": True, "bins_count": 16})
            self.assertIn("DocumentMode.BITMAP", call.body)
            self.assertIn("BitsPerChannelType.THIRTYTWO", call.body)
            for metric in ("min:", "max:", "mean:", "median:", "std_dev:", "shadow_clip_percent:", "highlight_clip_percent:", "res.bins = outBins"):
                self.assertIn(metric, call.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_11_t1_get_history_and_get_layer_details(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            r1 = await handle.call_tool_json("photoshop_get_history", {"limit": 50})
            r2 = await handle.call_tool_json("photoshop_get_layer_details", {"layer": "Hero"})
            self.assertIs(r1["success"], True)
            self.assertIs(r2["success"], True)

            c1, c2 = ctrl.state.calls
            self.assertIs(c1.history, False)
            self.assertIs(c2.history, False)
            self.assertIn("d.historyStates", c1.body)
            self.assertIn("d.activeHistoryState", c1.body)
            self.assertTrue(c2.has_lib)
            self.assertIn("__layerDetails(l, d)", c2.body)
            for key in ("locks", "masks", "layer_styles", "smart_object", "text_info", "adjustment", "fill_layer"):
                self.assertIn(key, LIB_TEXT)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_11_t1_sample_color_transparent_point_contract(self) -> None:
        transparent_payload = {
            "sample_type": "point",
            "point": {"x": 0, "y": 0},
            "mode": "rgb",
            "bit_depth": 8,
            "transparent": True,
            "model": None,
            "hex": None,
            "rgb": None,
            "hsb": None,
            "cmyk": None,
            "lab": None,
            "gray": None,
        }

        async def _scenario(handle, _ctrl: FakeComController) -> None:
            res = await handle.call_tool_json("photoshop_sample_color", {"x": 0, "y": 0})
            self.assertIs(res["success"], True)
            self.assertIs(res["transparent"], True)
            self.assertEqual(res["sample_type"], "point")
            self.assertIsNone(res["rgb"])

        run_ps_mcp_with_fake_com(_scenario, steps=[ComStepResult(payload=transparent_payload)])


class TestTier2_F2_11_SampleHistogramHistoryLayerDetails(unittest.TestCase):
    TIER = 2
    FEATURES = ("F2.11",)

    def test_f2_11_t2_sample_color_mutual_exclusion_and_bounds(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(self, handle, ctrl, "photoshop_sample_color", {}, "specify either")
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_sample_color",
                {"x": 1, "y": 2, "region": [0, 0, 10, 10]},
                "not both",
            )
            await _assert_rejected(self, handle, ctrl, "photoshop_sample_color", {"x": 5}, "both x and y")
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_sample_color",
                {"x": -1, "y": 0},
                ">= 0",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_sample_color",
                {"region": [0, 0, 0, 10]},
                "right > left",
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_11_t2_get_histogram_bins_count_and_channel_validation(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(self, handle, ctrl, "photoshop_get_histogram", {"bins_count": 0}, "1 and 256")
            await _assert_rejected(self, handle, ctrl, "photoshop_get_histogram", {"bins_count": 257}, "1 and 256")
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_get_histogram",
                {"bins_count": True},
                allow_mcp_schema_error=True,
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_get_histogram",
                {"channel": ""},
                "non-empty",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_get_histogram",
                {"channel": "red\n"},
                "control characters",
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_11_t2_get_history_limit_bounds(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(self, handle, ctrl, "photoshop_get_history", {"limit": 0}, "1 and 1000")
            await _assert_rejected(self, handle, ctrl, "photoshop_get_history", {"limit": 1001}, "1 and 1000")
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_get_history",
                {"limit": False},
                allow_mcp_schema_error=True,
            )

            r_min = await handle.call_tool_json("photoshop_get_history", {"limit": 1})
            r_max = await handle.call_tool_json("photoshop_get_history", {"limit": 1000})
            self.assertIs(r_min["success"], True)
            self.assertIs(r_max["success"], True)
            self.assertEqual(len(ctrl.state.calls), 2)
            self.assertEqual(ctrl.state.calls[0].args["limit"], 1)
            self.assertEqual(ctrl.state.calls[1].args["limit"], 1000)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_11_t2_get_layer_details_control_char_rejected(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_get_layer_details",
                {"layer": "bad\x07"},
                "control characters",
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_11_t2_sample_color_region_non_finite_rejected(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_sample_color",
                {"region": [0, 0, 10, math.nan]},
                allow_mcp_schema_error=True,
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_sample_color",
                {"x": math.inf, "y": 0},
                allow_mcp_schema_error=True,
            )

        run_ps_mcp_with_fake_com(_scenario)


# =====================================================================
# F2.12 — Selection Refine, Fill, Styles, Shapes, Align, Guides & Export Layer
# =====================================================================


class TestTier1_F2_12_SelectionFillStylesShapesAlignGuidesExport(unittest.TestCase):
    TIER = 1
    FEATURES = ("F2.12",)

    def test_f2_12_t1_schemas_for_all_8_r2_tools(self) -> None:
        async def _scenario(handle, _ctrl: FakeComController) -> None:
            tools = await handle.list_tools()
            for name in F2_12_TOOLS:
                self.assertIn(name, tools)

            exp_props = _schema_props(tools["photoshop_export_layer"])
            self.assertEqual(exp_props["format"].get("default"), "png")
            self.assertIs(exp_props["trim_transparent"].get("default"), True)
            self.assertEqual(_schema_enum_values(exp_props["format"]), {"jpg", "png", "webp"})

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_12_t1_modify_selection_all_5_operations(self) -> None:
        ops = [
            ("expand", 5, "d.selection.expand"),
            ("contract", 3, "d.selection.contract"),
            ("feather", 2.5, "d.selection.feather"),
            ("smooth", 4, "d.selection.smooth"),
            ("border", 2, "d.selection.selectBorder"),
        ]

        async def _scenario(handle, ctrl: FakeComController) -> None:
            for op, rad, _ in ops:
                res = await handle.call_tool_json(
                    "photoshop_modify_selection",
                    {"operation": op, "radius": rad},
                )
                self.assertIs(res["success"], True)

            self.assertEqual(len(ctrl.state.calls), len(ops))
            for idx, (op, _, expected_api) in enumerate(ops):
                call = ctrl.state.calls[idx]
                self.assertIs(call.history, True)
                self.assertEqual(call.args["operation"], op)
                self.assertIn("if (!hasSel) throw new Error", call.body)
                self.assertIn(expected_api, call.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_12_t1_select_subject_and_fill_selection_modes(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            r1 = await handle.call_tool_json("photoshop_select_subject", {"sample_all_layers": True})
            r2 = await handle.call_tool_json(
                "photoshop_fill_selection",
                {
                    "mode": "color",
                    "color_r": 10,
                    "color_g": 20,
                    "color_b": 30,
                    "opacity": 80,
                    "blend_mode": "behind",
                    "preserve_transparency": True,
                },
            )
            self.assertIs(r1["success"], True)
            self.assertIs(r2["success"], True)

            c1, c2 = ctrl.state.calls
            self.assertIs(c1.history, True)
            self.assertIn('sTID("autoCutout")', c1.body)
            self.assertIs(c1.args["sample_all_layers"], True)

            self.assertIs(c2.history, True)
            self.assertEqual(c2.args["blend_mode"], "behind")
            self.assertIs(c2.args["preserve_transparency"], True)
            self.assertIn('executeAction(cTID("Fl  "), desc, DialogModes.NO)', c2.body)
            self.assertIn("__amBlendMode(ARGS.blend_mode, true)", c2.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_12_t1_set_layer_style_effects_and_clear_styles(self) -> None:
        effects = [
            ("drop_shadow", {"distance": 8, "size": 10}, 'cTID("DrSh")'),
            ("stroke", {"size": 4, "position": "inside"}, 'cTID("FrFX")'),
            ("outer_glow", {"size": 12, "technique": "precise"}, 'cTID("OrGl")'),
            ("inner_glow", {"choke": 10, "source": "center"}, 'cTID("IrGl")'),
            ("color_overlay", {"color": [12, 34, 56]}, 'cTID("SoFi")'),
            ("gradient_overlay", {"style": "radial", "scale": 120}, 'cTID("GrFl")'),
            ("clear_styles", None, 'sTID("clearStyle")'),
        ]

        async def _scenario(handle, ctrl: FakeComController) -> None:
            for stype, params, _ in effects:
                args: dict[str, Any] = {"layer": "Hero", "style_type": stype}
                if params is not None:
                    args["params"] = params
                res = await handle.call_tool_json("photoshop_set_layer_style", args)
                self.assertIs(res["success"], True)

            self.assertEqual(len(ctrl.state.calls), len(effects))
            for idx, (stype, _, marker) in enumerate(effects):
                call = ctrl.state.calls[idx]
                self.assertIs(call.history, True)
                self.assertEqual(call.args["style_type"], stype)
                self.assertIn(marker, call.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_12_t1_create_shape_layer_all_5_shapes(self) -> None:
        shapes = [
            ("rectangle", {}, 'cTID("Rctn")'),
            ("rounded_rectangle", {"corner_radius": 12}, "topLeft"),
            ("ellipse", {}, 'cTID("Elps")'),
            ("line", {}, 'sTID("lineClass")'),
            ("polygon", {"sides": 6}, 'sTID("polygon")'),
        ]

        async def _scenario(handle, ctrl: FakeComController) -> None:
            for stype, extra, _ in shapes:
                args = {
                    "shape_type": stype,
                    "bounds": [10, 20, 110, 120],
                    "fill_color": [255, 0, 0],
                    "stroke_color": [0, 0, 0],
                    "stroke_width": 2,
                    **extra,
                }
                res = await handle.call_tool_json("photoshop_create_shape_layer", args)
                self.assertIs(res["success"], True)

            self.assertEqual(len(ctrl.state.calls), len(shapes))
            for idx, (stype, _, marker) in enumerate(shapes):
                call = ctrl.state.calls[idx]
                self.assertIs(call.history, True)
                self.assertEqual(call.args["shape_type"], stype)
                self.assertIn('sTID("contentLayer")', call.body)
                self.assertIn(marker, call.body)
                self.assertIn('sTID("strokeStyle")', call.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_12_t1_align_layers_and_distribute(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            res = await handle.call_tool_json(
                "photoshop_align_layers",
                {
                    "layers": ["A", "B", "C"],
                    "align": "center_h",
                    "distribute": "horizontal",
                    "align_to": "canvas",
                },
            )
            self.assertIs(res["success"], True)
            call = ctrl.state.calls[0]
            self.assertIs(call.history, True)
            self.assertIn("__selectIds(ids)", call.body)
            self.assertIn('cTID("Algn")', call.body)
            self.assertIn("ADSCentersH", call.body)
            self.assertIn('cTID("Dstr")', call.body)
            self.assertIn("ADSDistH", call.body)
            self.assertIn("d.selection.store(prevCh", call.body)
            self.assertIn("finally", call.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_12_t1_manage_guides_all_4_actions(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            r_list = await handle.call_tool_json("photoshop_manage_guides", {"action": "list"})
            r_add = await handle.call_tool_json(
                "photoshop_manage_guides",
                {"action": "add", "orientation": "vertical", "position": 150},
            )
            r_rem_idx = await handle.call_tool_json(
                "photoshop_manage_guides",
                {"action": "remove", "index": 0},
            )
            r_rem_pos = await handle.call_tool_json(
                "photoshop_manage_guides",
                {"action": "remove", "orientation": "horizontal", "position": 100},
            )
            r_clear = await handle.call_tool_json("photoshop_manage_guides", {"action": "clear_all"})

            for r in (r_list, r_add, r_rem_idx, r_rem_pos, r_clear):
                self.assertIs(r["success"], True)

            c_list, c_add, c_rem_idx, c_rem_pos, c_clear = ctrl.state.calls
            self.assertIs(c_list.history, False)
            for mut in (c_add, c_rem_idx, c_rem_pos, c_clear):
                self.assertIs(mut.history, True)
            self.assertIn("d.guides.add", c_add.body)
            self.assertIn("d.guides.removeAll", c_clear.body)

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_12_t1_export_layer_and_webp_lossless_export(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e2e_webp_") as tmpdir:
            tmp = Path(tmpdir)
            layer_in = tmp / "hero.WEBP"
            img_in = tmp / "pic.webp"

            def _handler(call: RecordedJsxCall) -> ComStepResult:
                fp = str((call.args or {}).get("file_path", ""))
                return ComStepResult(
                    payload={
                        "file_path": fp,
                        "format": (call.args or {}).get("format", "webp"),
                        "layer": "Hero",
                        "width": 100,
                        "height": 80,
                    },
                    write_files={fp: MINIMAL_WEBP_BYTES},
                )

            async def _scenario(handle, ctrl: FakeComController) -> None:
                r1 = await handle.call_tool_json(
                    "photoshop_export_layer",
                    {
                        "file_path": str(layer_in),
                        "layer": "Hero",
                        "format": "webp",
                        "quality": 90,
                        "lossless": True,
                    },
                )
                r2 = await handle.call_tool_json(
                    "photoshop_export_image",
                    {
                        "file_path": str(img_in),
                        "format": "webp",
                        "lossless": False,
                        "quality": 85,
                    },
                )
                for r, expected_name in ((r1, "hero.webp"), (r2, "pic.webp")):
                    self.assertIs(r["success"], True)
                    self.assertIs(r["verified"], True)
                    self.assertEqual(r["format"], "webp")
                    self.assertEqual(r["file_size_bytes"], len(MINIMAL_WEBP_BYTES))
                    self.assertTrue(r["file_path"].endswith(expected_name))

                c1, c2 = ctrl.state.calls
                self.assertIs(c1.history, False)
                self.assertIs(c2.history, False)
                self.assertTrue(c1.args["file_path"].endswith("hero.webp"))
                self.assertTrue(c2.args["file_path"].endswith("pic.webp"))
                self.assertIn("__saveWebP", c1.body)
                self.assertIn("__saveWebP", c2.body)
                self.assertIn("BitsPerChannelType.EIGHT", c1.body)
                self.assertIn("DocumentMode.RGB", c2.body)

            run_ps_mcp_with_fake_com(_scenario, handler=_handler)


class TestTier2_F2_12_SelectionFillStylesShapesAlignGuidesExport(unittest.TestCase):
    TIER = 2
    FEATURES = ("F2.12",)

    def test_f2_12_t2_modify_selection_radius_bounds_per_operation(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            bad_cases = [
                ("expand", 0, "expand"),
                ("expand", 501, "expand"),
                ("feather", 1001, "feather"),
                ("smooth", 1.5, "integer"),
                ("border", 201, "border"),
            ]
            for op, rad, sub in bad_cases:
                await _assert_rejected(
                    self,
                    handle,
                    ctrl,
                    "photoshop_modify_selection",
                    {"operation": op, "radius": rad},
                    sub,
                )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_12_t2_fill_selection_rgb_pattern_and_blend_guards(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_fill_selection",
                {"mode": "color", "color_r": 10, "color_g": 20},
                "color_r, color_g, and color_b",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_fill_selection",
                {"mode": "foreground", "color_r": 10},
                "only valid when mode='color'",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_fill_selection",
                {"mode": "pattern", "pattern_name": ""},
                "pattern_name is required",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_fill_selection",
                {"mode": "foreground", "opacity": 0},
                "1 and 100",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_fill_selection",
                {"mode": "foreground", "blend_mode": "pass_through"},
                "unknown blend_mode",
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_12_t2_set_layer_style_bounds_and_behind_blend_rejected(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_set_layer_style",
                {"style_type": "clear_styles", "params": {"extra": 1}},
                "does not accept params",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_set_layer_style",
                {"style_type": "drop_shadow", "params": {"blend_mode": "behind"}},
                "only valid for fill",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_set_layer_style",
                {"style_type": "stroke", "params": {"size": 0}},
                "1 and 250",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_set_layer_style",
                {"style_type": "gradient_overlay", "params": {"scale": 9}},
                "10 and 150",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_set_layer_style",
                {"style_type": "gradient_overlay", "params": {"stops": [{"color": [0, 0, 0], "location": 0}]}},
                "2–32",
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_12_t2_create_shape_layer_bounds_sides_and_stroke_guards(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_shape_layer",
                {"shape_type": "rectangle", "bounds": [50, 10, 50, 100]},
                "right > left",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_shape_layer",
                {"shape_type": "line", "bounds": [5, 5, 5, 5]},
                "non-zero length",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_shape_layer",
                {"shape_type": "polygon", "bounds": [0, 0, 50, 50], "sides": 2},
                "3 and 100",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_shape_layer",
                {"shape_type": "polygon", "bounds": [0, 0, 50, 50], "sides": 101},
                "3 and 100",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_create_shape_layer",
                {
                    "shape_type": "rectangle",
                    "bounds": [0, 0, 50, 50],
                    "stroke_color": [0, 0, 0],
                    "stroke_width": 0,
                },
                "stroke_width must be > 0",
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_12_t2_align_layers_duplicates_and_missing_ops_rejected(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_align_layers",
                {"align": None, "distribute": "none"},
                "specify align",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_align_layers",
                {"layers": [], "align": "left"},
                "non-empty list",
            )
            await _assert_rejected(
                self,
                handle,
                ctrl,
                "photoshop_align_layers",
                {"layers": ["A", "A"], "align": "left"},
                "duplicate",
            )

        run_ps_mcp_with_fake_com(_scenario)

    def test_f2_12_t2_manage_guides_and_export_layer_error_paths(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e2e_exp_err_") as tmpdir:
            missing_out = Path(tmpdir) / "ghost.png"

            async def _scenario(handle, ctrl: FakeComController) -> None:
                await _assert_rejected(
                    self,
                    handle,
                    ctrl,
                    "photoshop_manage_guides",
                    {"action": "list", "position": 10},
                    "does not accept",
                )
                await _assert_rejected(
                    self,
                    handle,
                    ctrl,
                    "photoshop_manage_guides",
                    {"action": "add", "orientation": "horizontal"},
                    "requires orientation and position",
                )
                await _assert_rejected(
                    self,
                    handle,
                    ctrl,
                    "photoshop_manage_guides",
                    {"action": "remove", "index": 0, "orientation": "vertical", "position": 10},
                    "not both",
                )
                await _assert_rejected(
                    self,
                    handle,
                    ctrl,
                    "photoshop_export_layer",
                    {"file_path": r"\\server\share\out.png", "layer": "L1"},
                    "unc",
                )

                ctrl.push_responses(
                    ComStepResult(
                        payload={"file_path": str(missing_out), "format": "png", "layer": "L1"}
                    )
                )
                res_missing = await handle.call_tool_json(
                    "photoshop_export_layer",
                    {"file_path": str(missing_out), "layer": "L1", "format": "png"},
                )
                _assert_error(self, res_missing, "could not be verified")
                self.assertNotIn("verified", res_missing)

            run_ps_mcp_with_fake_com(_scenario)


# =====================================================================
# Tier 3 — Cross-Feature Pairwise R2 Integration
# =====================================================================


class TestTier3_PS_COM_R2(unittest.TestCase):
    TIER = 3
    FEATURES = ("F2.7", "F2.8", "F2.9", "F2.10", "F2.11", "F2.12")

    def test_t3_adjustment_layer_then_layer_details_and_histogram(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            r1 = await handle.call_tool_json(
                "photoshop_create_adjustment_layer",
                {"adjustment_type": "curves", "clipped": True, "layer": "Base"},
            )
            r2 = await handle.call_tool_json("photoshop_get_layer_details", {"layer": "Curves 1"})
            r3 = await handle.call_tool_json(
                "photoshop_get_histogram",
                {"channel": "composite", "include_bins": True, "bins_count": 32},
            )
            for r in (r1, r2, r3):
                self.assertIs(r["success"], True)

            self.assertEqual(len(ctrl.state.calls), 3)
            self.assertEqual(len({c.thread_id for c in ctrl.state.calls}), 1)
            c1, c2, c3 = ctrl.state.calls
            self.assertIs(c1.history, True)
            self.assertIs(c2.history, False)
            self.assertIs(c3.history, False)
            self.assertTrue(c2.has_lib)
            self.assertIn("__layerDetails", c2.body)

        run_ps_mcp_with_fake_com(_scenario)

    test_t3_adjustment_layer_then_layer_details_and_histogram.FEATURES = ("F2.7", "F2.11")  # type: ignore[attr-defined]

    def test_t3_resize_canvas_shape_align_guides_and_export_layer_webp(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e2e_t3_webp_") as tmpdir:
            webp_path = Path(tmpdir) / "badge.webp"

            def _handler(call: RecordedJsxCall) -> ComStepResult:
                args = call.args or {}
                if "file_path" in args:
                    fp = str(args["file_path"])
                    return ComStepResult(
                        payload={"file_path": fp, "format": args.get("format", "webp"), "layer": "Shape"},
                        write_files={fp: MINIMAL_WEBP_BYTES},
                    )
                return ComStepResult(payload={"ok": True})

            async def _scenario(handle, ctrl: FakeComController) -> None:
                r1 = await handle.call_tool_json("photoshop_resize_canvas", {"width": 1920, "height": 1080})
                r2 = await handle.call_tool_json(
                    "photoshop_create_shape_layer",
                    {"shape_type": "rounded_rectangle", "bounds": [100, 100, 500, 300], "name": "Shape"},
                )
                r3 = await handle.call_tool_json(
                    "photoshop_manage_guides",
                    {"action": "add", "orientation": "vertical", "position": 960},
                )
                r4 = await handle.call_tool_json(
                    "photoshop_align_layers",
                    {"layers": ["Shape"], "align": "center_h", "align_to": "canvas"},
                )
                r5 = await handle.call_tool_json(
                    "photoshop_export_layer",
                    {"file_path": str(webp_path), "layer": "Shape", "format": "webp"},
                )
                for r in (r1, r2, r3, r4, r5):
                    self.assertIs(r["success"], True)
                self.assertIs(r5["verified"], True)
                self.assertEqual(r5["format"], "webp")
                self.assertEqual(len(ctrl.state.calls), 5)
                self.assertEqual(len({c.thread_id for c in ctrl.state.calls}), 1)

            run_ps_mcp_with_fake_com(_scenario, handler=_handler)

    test_t3_resize_canvas_shape_align_guides_and_export_layer_webp.FEATURES = ("F2.8", "F2.12")  # type: ignore[attr-defined]

    def test_t3_list_fonts_update_text_layer_and_drop_shadow_style(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            r1 = await handle.call_tool_json("photoshop_list_fonts", {"query": "Arial"})
            r2 = await handle.call_tool_json(
                "photoshop_update_text_layer",
                {"layer": "Title", "font": "Arial", "size": 64, "tracking": 20},
            )
            r3 = await handle.call_tool_json(
                "photoshop_set_layer_style",
                {"layer": "Title", "style_type": "drop_shadow"},
            )
            for r in (r1, r2, r3):
                self.assertIs(r["success"], True)

            c1, c2, c3 = ctrl.state.calls
            self.assertIs(c1.history, False)
            self.assertIs(c2.history, True)
            self.assertIs(c3.history, True)

        run_ps_mcp_with_fake_com(_scenario)

    test_t3_list_fonts_update_text_layer_and_drop_shadow_style.FEATURES = ("F2.9", "F2.12")  # type: ignore[attr-defined]

    def test_t3_smart_object_replace_filter_and_history_audit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e2e_t3_so_") as tmpdir:
            temp_png = Path(tmpdir) / "asset.png"
            temp_png.write_bytes(MINIMAL_PNG_BYTES)

            async def _scenario(handle, ctrl: FakeComController) -> None:
                r1 = await handle.call_tool_json("photoshop_convert_to_smart_object", {"layer": "Hero"})
                r2 = await handle.call_tool_json(
                    "photoshop_replace_smart_object",
                    {"file_path": str(temp_png), "layer": "Hero"},
                )
                r3 = await handle.call_tool_json(
                    "photoshop_apply_filter",
                    {"layer": "Hero", "filter_type": "smart_sharpen", "params": {"amount": 120, "radius": 1.5}},
                )
                r4 = await handle.call_tool_json("photoshop_get_history", {"limit": 20})
                for r in (r1, r2, r3, r4):
                    self.assertIs(r["success"], True)

                c1, c2, c3, c4 = ctrl.state.calls
                self.assertIs(c1.history, True)
                self.assertIs(c2.history, True)
                self.assertIs(c3.history, True)
                self.assertIs(c4.history, False)
                self.assertIn("is_smart_filter", c3.body)
                self.assertIn('sTID("smartSharpen")', c3.body)

            run_ps_mcp_with_fake_com(_scenario)

    test_t3_smart_object_replace_filter_and_history_audit.FEATURES = ("F2.10", "F2.11")  # type: ignore[attr-defined]

    def test_t3_select_subject_modify_sample_color_and_fill_selection(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            r1 = await handle.call_tool_json("photoshop_select_subject", {"sample_all_layers": False})
            r2 = await handle.call_tool_json(
                "photoshop_modify_selection",
                {"operation": "expand", "radius": 4},
            )
            r3 = await handle.call_tool_json("photoshop_sample_color", {"x": 50, "y": 50})
            r4 = await handle.call_tool_json(
                "photoshop_fill_selection",
                {"mode": "color", "color_r": 120, "color_g": 130, "color_b": 140},
            )
            for r in (r1, r2, r3, r4):
                self.assertIs(r["success"], True)

            self.assertEqual(len({c.thread_id for c in ctrl.state.calls}), 1)
            c1, c2, c3, c4 = ctrl.state.calls
            self.assertIs(c1.history, True)
            self.assertIs(c2.history, True)
            self.assertIs(c3.history, False)
            self.assertIs(c4.history, True)

        run_ps_mcp_with_fake_com(_scenario)

    test_t3_select_subject_modify_sample_color_and_fill_selection.FEATURES = ("F2.11", "F2.12")  # type: ignore[attr-defined]

    def test_t3_crop_document_rasterize_merge_and_trim(self) -> None:
        async def _scenario(handle, ctrl: FakeComController) -> None:
            r1 = await handle.call_tool_json(
                "photoshop_crop_document",
                {"left": 0, "top": 0, "right": 800, "bottom": 600, "delete_cropped_pixels": False},
            )
            r2 = await handle.call_tool_json("photoshop_rasterize_layer", {"layer": "Shape", "target": "entire"})
            r3 = await handle.call_tool_json("photoshop_merge_layers", {"mode": "merge_visible"})
            r4 = await handle.call_tool_json("photoshop_trim_document", {"based_on": "top_left"})
            for r in (r1, r2, r3, r4):
                self.assertIs(r["success"], True)

            c1, c2, c3, c4 = ctrl.state.calls
            for c in (c1, c2, c3, c4):
                self.assertIs(c.history, True)
            self.assertIn('desc.putBoolean(cTID("Dlt "), false)', c1.body)
            self.assertIn("RasterizeType.ENTIRELAYER", c2.body)
            self.assertIn("d.mergeVisibleLayers()", c3.body)
            self.assertIn("TrimType.TOPLEFT", c4.body)

        run_ps_mcp_with_fake_com(_scenario)

    test_t3_crop_document_rasterize_merge_and_trim.FEATURES = ("F2.8", "F2.10")  # type: ignore[attr-defined]

    def test_t3_adjustment_layer_and_layer_style_then_export_webp_with_busy_retry(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e2e_t3_busy_webp_") as tmpdir:
            webp_path = Path(tmpdir) / "styled.webp"
            export_attempts = {"count": 0}

            def _handler(call: RecordedJsxCall) -> ComStepResult:
                args = call.args or {}
                if "file_path" in args:
                    export_attempts["count"] += 1
                    if export_attempts["count"] == 1:
                        return ComStepResult(action="com_error", hresult=-2147418111, message="Server busy")
                    fp = str(args["file_path"])
                    return ComStepResult(
                        payload={"file_path": fp, "format": "webp", "layer": "Hero"},
                        write_files={fp: MINIMAL_WEBP_BYTES},
                    )
                return ComStepResult(payload={"ok": True})

            async def _scenario(handle, ctrl: FakeComController) -> None:
                r1 = await handle.call_tool_json(
                    "photoshop_create_adjustment_layer",
                    {"adjustment_type": "photo_filter"},
                )
                r2 = await handle.call_tool_json(
                    "photoshop_set_layer_style",
                    {"layer": "Hero", "style_type": "stroke"},
                )
                r3 = await handle.call_tool_json(
                    "photoshop_export_layer",
                    {"file_path": str(webp_path), "layer": "Hero", "format": "webp"},
                )
                self.assertIs(r1["success"], True)
                self.assertIs(r2["success"], True)
                self.assertIs(r3["success"], True)
                self.assertIs(r3["verified"], True)
                self.assertEqual(r3["format"], "webp")
                self.assertEqual(export_attempts["count"], 2)
                self.assertEqual(len(ctrl.state.calls), 4)

            run_ps_mcp_with_fake_com(_scenario, handler=_handler)

    test_t3_adjustment_layer_and_layer_style_then_export_webp_with_busy_retry.FEATURES = ("F2.7", "F2.12")  # type: ignore[attr-defined]


if __name__ == "__main__":
    unittest.main()
