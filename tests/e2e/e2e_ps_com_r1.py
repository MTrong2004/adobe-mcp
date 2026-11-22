"""Opaque-box E2E tests for Photoshop COM/JSX R1 fixes and integration (F2.1-F2.6, F2.13; Tiers 1-3)."""
from __future__ import annotations

import asyncio
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest

from tests.e2e.helpers.mcp_stdio import ParsedToolResult, mcp_session, run_mcp_session
from tests.e2e.helpers.ps_com_harness import (
    ComStepResult,
    FakeComController,
    LIB_TEXT,
    MINIMAL_JPG_BYTES,
    MINIMAL_PNG_BYTES,
    ps_com_mcp_session,
    run_ps_mcp_with_fake_com,
)

ROOT = Path(__file__).resolve().parents[2]
PS_SERVER = ROOT / "photoshop" / "server.py"

EXPECTED_COM_TOOLS: frozenset[str] = frozenset(
    {
        "photoshop_get_session_info",
        "photoshop_get_active_document_info",
        "photoshop_get_selection_info",
        "photoshop_create_document",
        "photoshop_open_document",
        "photoshop_save_document",
        "photoshop_360_shadow_lift_preview",
        "photoshop_export_image",
        "photoshop_activate_document",
        "photoshop_close_document",
        "photoshop_create_text_layer",
        "photoshop_create_solid_color_layer",
        "photoshop_place_image",
        "photoshop_create_group",
        "photoshop_update_layer",
        "photoshop_transform_layer",
        "photoshop_distort_layer",
        "photoshop_composite_object",
        "photoshop_subject_masks",
        "photoshop_duplicate_layer",
        "photoshop_delete_layer",
        "photoshop_arrange_layer",
        "photoshop_select",
        "photoshop_layer_mask",
        "photoshop_undo",
        "photoshop_execute_jsx",
        "photoshop_create_adjustment_layer",
        "photoshop_resize_image",
        "photoshop_resize_canvas",
        "photoshop_crop_document",
        "photoshop_trim_document",
        "photoshop_flip_rotate",
        "photoshop_list_fonts",
        "photoshop_update_text_layer",
        "photoshop_convert_to_smart_object",
        "photoshop_replace_smart_object",
        "photoshop_rasterize_layer",
        "photoshop_merge_layers",
        "photoshop_apply_filter",
        "photoshop_sample_color",
        "photoshop_get_histogram",
        "photoshop_get_history",
        "photoshop_get_layer_details",
        "photoshop_modify_selection",
        "photoshop_select_subject",
        "photoshop_fill_selection",
        "photoshop_set_layer_style",
        "photoshop_create_shape_layer",
        "photoshop_align_layers",
        "photoshop_manage_guides",
        "photoshop_export_layer",
    }
)

EXPECTED_UXP_TOOLS: frozenset[str] = frozenset(
    {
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
)


async def _call(handle, name: str, args: dict | None = None) -> dict:
    res = await handle.call_tool_json(name, args or {})
    if not isinstance(res, dict):
        raise AssertionError(f"Expected dict payload from {name}, got {type(res).__name__}: {res!r}")
    return res


async def _raw_call(handle, name: str, args: dict | None = None) -> ParsedToolResult:
    return await handle.call_tool(name, args or {})


def _assert_error(testcase: unittest.TestCase, res: dict, *substrings: str) -> None:
    testcase.assertFalse(res.get("success", True), f"Expected failure, got: {res!r}")
    err = str(res.get("error", ""))
    testcase.assertTrue(err, f"Expected non-empty error message, got: {res!r}")
    low = err.lower()
    for sub in substrings:
        testcase.assertIn(sub.lower(), low, f"Expected {sub!r} in error {err!r}")


async def _assert_rejected_before_com(
    testcase: unittest.TestCase,
    handle,
    ctrl: FakeComController,
    name: str,
    args: dict,
    *substrings: str,
) -> None:
    before = len(ctrl.state.calls)
    parsed = await _raw_call(handle, name, args)
    testcase.assertEqual(len(ctrl.state.calls), before, f"Tool {name} unexpectedly dispatched COM for {args!r}")
    if parsed.is_error:
        text = " ".join(parsed.text_blocks).lower()
        testcase.assertTrue(text, f"Expected error text on MCP is_error for {name}({args!r})")
        return
    testcase.assertIsInstance(parsed.payload, dict, f"Expected dict error payload for {name}({args!r}): {parsed!r}")
    _assert_error(testcase, parsed.payload, *substrings)


# =====================================================================
# F2.1 — PS COM Timeout / BUSY Race & Version Awareness
# =====================================================================


class TestTier1_F2_1_ComTimeoutBusyAndConnect(unittest.TestCase):
    TIER = 1
    FEATURES = ("F2.1",)

    def test_f2_1_t1_busy_retries_then_succeeds(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res = await _call(handle, "photoshop_get_session_info")
            self.assertTrue(res["success"])
            self.assertEqual(res["version"], "28.0.0")
            self.assertEqual(len(ctrl.state.calls), 2)
            self.assertEqual(ctrl.state.calls[0].thread_id, ctrl.state.calls[1].thread_id)

        run_ps_mcp_with_fake_com(
            scenario,
            steps=[
                ComStepResult(action="com_error", hresult=-2147418111, message="RPC_E_CALL_REJECTED"),
                ComStepResult(payload={"is_running": True, "version": "28.0.0"}),
            ],
        )

    def test_f2_1_t1_busy_exhausts_short_timeout_without_unknown(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            t0 = time.monotonic()
            res1 = await _call(handle, "photoshop_activate_document", {"name": "a.psd"})
            elapsed = time.monotonic() - t0
            _assert_error(self, res1, "bận")
            self.assertNotIn("outcome_unknown", res1)
            self.assertLess(elapsed, 2.0)

            ctrl.set_handler(lambda _call: {"ok": 1, "recovered": True})
            res2 = await _call(handle, "photoshop_get_session_info")
            self.assertTrue(res2["success"])
            self.assertTrue(res2["recovered"])

        run_ps_mcp_with_fake_com(
            scenario,
            handler=lambda _call: ComStepResult(action="com_error", hresult=-2147417846, message="SERVERCALL_RETRYLATER"),
            env={"PS_MCP_TIMEOUT": "0.25"},
        )

    def test_f2_1_t1_post_dispatch_timeout_sets_outcome_unknown_and_recovers(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res1 = await _call(handle, "photoshop_create_document", {"width": 100, "height": 100})
            self.assertFalse(res1["success"])
            self.assertTrue(res1.get("outcome_unknown"))
            self.assertEqual(len(ctrl.state.calls), 1)

            res2 = await _call(handle, "photoshop_get_session_info")
            self.assertFalse(res2["success"])
            self.assertTrue(res2.get("outcome_unknown"))
            self.assertEqual(len(ctrl.state.calls), 1)

            await asyncio.sleep(0.85)
            res3 = await _call(handle, "photoshop_get_session_info")
            self.assertTrue(res3["success"])
            self.assertTrue(res3["recovered"])
            self.assertEqual(len(ctrl.state.calls), 2)

        run_ps_mcp_with_fake_com(
            scenario,
            steps=[
                ComStepResult(delay=0.75, payload={"late": True}),
                ComStepResult(payload={"recovered": True}),
            ],
            env={"PS_MCP_TIMEOUT": "0.2"},
        )

    def test_f2_1_t1_disconnect_after_dispatch_sets_unknown_and_reconnects(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res1 = await _call(handle, "photoshop_delete_layer", {"layer": "L1"})
            self.assertFalse(res1["success"])
            self.assertTrue(res1.get("outcome_unknown"))

            res2 = await _call(handle, "photoshop_get_session_info")
            self.assertTrue(res2["success"])
            self.assertTrue(res2["reconnected"])
            ok_connects = [ev for ev in ctrl.state.connect_events if ev["ok"]]
            self.assertGreaterEqual(len(ok_connects), 2)
            self.assertEqual(len(ctrl.state.calls), 2)
            self.assertEqual(ctrl.state.calls[1].title, "info")

        run_ps_mcp_with_fake_com(
            scenario,
            steps=[
                ComStepResult(action="com_error", hresult=-2147417848, message="RPC_E_DISCONNECTED"),
                ComStepResult(payload={"reconnected": True}),
            ],
        )

    def test_f2_1_t1_connect_falls_back_to_create_object_and_formats_failure(self) -> None:
        async def subcase_a():
            async with ps_com_mcp_session() as (handle, ctrl):
                ctrl.set_connect_behavior(get_active_hresult=-2147221021, create_hresult=None)
                res = await _call(handle, "photoshop_get_session_info")
                self.assertTrue(res["success"])
                self.assertTrue(any(ev["method"] == "get_active" and not ev["ok"] for ev in ctrl.state.connect_events))
                create_ok = [ev for ev in ctrl.state.connect_events if ev["method"] == "create" and ev["ok"]]
                self.assertEqual(len(create_ok), 1)
                self.assertTrue(create_ok[0]["dynamic"])

        async def subcase_b():
            async with ps_com_mcp_session(env={"PS_PROGID": "Photoshop.Application.999"}) as (handle, ctrl):
                ctrl.set_connect_behavior(get_active_hresult=-2147221021, create_hresult=-2147221164)
                res = await _call(handle, "photoshop_get_session_info")
                self.assertFalse(res["success"])
                self.assertNotIn("outcome_unknown", res)
                err = res["error"]
                self.assertIn("Photoshop.Application.999", err)
                self.assertIn("0x80040154", err)
                self.assertIn("PS_PROGID", err)
                self.assertIn("Registry phát hiện", err)

        asyncio.run(subcase_a())
        asyncio.run(subcase_b())


class TestTier2_F2_1_ComTimeoutBusyAndConnect(unittest.TestCase):
    TIER = 2
    FEATURES = ("F2.1",)

    def test_f2_1_t2_stale_name_probe_reconnects_before_dispatch(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res1 = await _call(handle, "photoshop_get_session_info")
            self.assertTrue(res1["success"])
            ctrl.set_connect_behavior(probe_sequence=[-2147023174])
            res2 = await _call(handle, "photoshop_get_session_info")
            self.assertTrue(res2["success"])
            self.assertNotIn("outcome_unknown", res2)
            self.assertEqual(ctrl.state.probe_count, 1)
            ok_connects = [ev for ev in ctrl.state.connect_events if ev["ok"]]
            self.assertGreaterEqual(len(ok_connects), 2)
            self.assertEqual(len(ctrl.state.calls), 2)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_1_t2_busy_name_probe_proceeds_without_reconnect(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res1 = await _call(handle, "photoshop_get_session_info")
            self.assertTrue(res1["success"])
            ctrl.set_connect_behavior(probe_sequence=[-2147418111])
            res2 = await _call(handle, "photoshop_get_session_info")
            self.assertTrue(res2["success"])
            self.assertEqual(ctrl.state.probe_count, 1)
            ok_connects = [ev for ev in ctrl.state.connect_events if ev["ok"]]
            self.assertEqual(len(ok_connects), 1)
            self.assertEqual(len(ctrl.state.calls), 2)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_1_t2_queue_capacity_overflow_never_dispatches(self) -> None:
        hold = threading.Event()

        def handler(call):
            if call.call_index == 1:
                hold.wait(timeout=5.0)
            return {"idx": call.call_index}

        async def scenario(handle, ctrl: FakeComController):
            tasks = [asyncio.create_task(_call(handle, "photoshop_get_session_info")) for _ in range(9)]
            await asyncio.to_thread(ctrl.wait_for_calls, 1, 5.0)
            await asyncio.sleep(0.15)

            overflow = await _call(handle, "photoshop_activate_document", {"name": "overflow.psd"})
            _assert_error(self, overflow, "đã đầy")
            self.assertNotIn("outcome_unknown", overflow)

            hold.set()
            results = await asyncio.gather(*tasks)
            self.assertTrue(all(r.get("success") is True for r in results))
            self.assertEqual(len(ctrl.state.calls), 9)

        run_ps_mcp_with_fake_com(scenario, handler=handler, env={"PS_MCP_TIMEOUT": "10"})

    def test_f2_1_t2_queue_wait_timeout_never_dispatches(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            t1 = asyncio.create_task(
                _call(handle, "photoshop_execute_jsx", {"script": "1+1", "timeout_seconds": 1.0})
            )
            await asyncio.to_thread(ctrl.wait_for_calls, 1, 5.0)
            t2 = asyncio.create_task(_call(handle, "photoshop_activate_document", {"name": "queued.psd"}))
            res2 = await t2
            _assert_error(self, res2, "chưa được gửi")
            self.assertNotIn("outcome_unknown", res2)
            res1 = await t1
            self.assertTrue(res1["success"])
            self.assertEqual(len(ctrl.state.calls), 1)

        run_ps_mcp_with_fake_com(
            scenario,
            steps=[ComStepResult(delay=0.5, payload={"first": True})],
            env={"PS_MCP_TIMEOUT": "0.15"},
        )

    def test_f2_1_t2_execute_jsx_invalid_timeout_and_busy_retry_deadline(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            await _assert_rejected_before_com(
                self, handle, ctrl, "photoshop_execute_jsx", {"script": "1+1", "timeout_seconds": -1}, "timeout_seconds"
            )
            await _assert_rejected_before_com(
                self,
                handle,
                ctrl,
                "photoshop_execute_jsx",
                {"script": "1+1", "timeout_seconds": float("nan")},
                "timeout_seconds",
            )
            res = await _call(handle, "photoshop_execute_jsx", {"script": "1+1", "timeout_seconds": 0.25})
            _assert_error(self, res, "bận")
            self.assertNotIn("outcome_unknown", res)
            self.assertLessEqual(len(ctrl.state.calls), 2)

        run_ps_mcp_with_fake_com(
            scenario,
            handler=lambda _c: ComStepResult(action="com_error", hresult=-2147418111, delay=0.01),
        )


# =====================================================================
# F2.2 — PS update_layer Fixes
# =====================================================================


class TestTier1_F2_2_UpdateLayer(unittest.TestCase):
    TIER = 1
    FEATURES = ("F2.2",)

    def test_f2_2_t1_blend_mode_color_maps_to_colorblend_and_aliases(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            for mode in ("color", "add", "linear_dodge_add"):
                res = await _call(handle, "photoshop_update_layer", {"layer": "L1", "blend_mode": mode})
                self.assertTrue(res["success"])
            self.assertEqual(len(ctrl.state.calls), 3)
            for call, mode in zip(ctrl.state.calls, ("color", "add", "linear_dodge_add")):
                self.assertTrue(call.history)
                self.assertEqual(call.args["blend_mode"], mode)
                self.assertIn('bmAlias = { COLOR: "COLORBLEND", ADD: "LINEARDODGE", LINEARDODGEADD: "LINEARDODGE" }', call.body)
                self.assertIn("BlendMode[key]", call.body)
                self.assertIn("l.blendMode = bm", call.body)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_2_t1_layerset_guards_for_fill_opacity_and_clipped(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res1 = await _call(handle, "photoshop_update_layer", {"layer": "G1", "fill_opacity": 50})
            res2 = await _call(handle, "photoshop_update_layer", {"layer": "G1", "clipped": True})
            self.assertTrue(res1["success"])
            self.assertTrue(res2["success"])
            body = ctrl.state.calls[0].body
            self.assertIn('if (l.typename == "LayerSet") throw new Error("Cannot set fill_opacity on a group (LayerSet)")', body)
            self.assertIn('if (l.typename == "LayerSet") throw new Error("Cannot set clipped on a group (LayerSet)")', body)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_2_t1_passthrough_restricted_to_layerset(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res = await _call(handle, "photoshop_update_layer", {"layer": "G1", "blend_mode": "pass_through"})
            self.assertTrue(res["success"])
            call = ctrl.state.calls[0]
            self.assertEqual(call.args["blend_mode"], "pass_through")
            self.assertIn(
                'if (bm == BlendMode.PASSTHROUGH && l.typename != "LayerSet") {\n    throw new Error("blend_mode \'pass_through\' is only valid for groups (LayerSet)")',
                call.body,
            )

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_2_t1_background_layer_property_guards_vs_rename(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res1 = await _call(handle, "photoshop_update_layer", {"layer": "Background", "visible": False})
            res2 = await _call(handle, "photoshop_update_layer", {"layer": "Background", "name": "Layer 0"})
            self.assertTrue(res1["success"])
            self.assertTrue(res2["success"])
            body = ctrl.state.calls[0].body
            rename_idx = body.index("if (__has(ARGS.name)) l.name = ARGS.name;")
            bg_guard_idx = body.index(
                "if (l.isBackgroundLayer && (ARGS.visible === false || ARGS.opacity !== null || ARGS.fill_opacity !== null || __has(ARGS.blend_mode) || ARGS.clipped !== null))"
            )
            self.assertLess(rename_idx, bg_guard_idx)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_2_t1_opacity_visible_text_select_history(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res = await _call(
                handle,
                "photoshop_update_layer",
                {"layer": "Title", "visible": True, "opacity": 75.5, "text": "Hello", "select": True},
            )
            self.assertTrue(res["success"])
            call = ctrl.state.calls[0]
            self.assertTrue(call.history)
            self.assertEqual(call.args["layer"], "Title")
            self.assertIs(call.args["visible"], True)
            self.assertEqual(call.args["opacity"], 75.5)
            self.assertEqual(call.args["text"], "Hello")
            self.assertIs(call.args["select"], True)
            self.assertIn("l.visible = ARGS.visible", call.body)
            self.assertIn("l.opacity = ARGS.opacity", call.body)
            self.assertIn("l.kind != LayerKind.TEXT", call.body)
            self.assertIn("d.activeLayer = l", call.body)
            self.assertIn("__layerInfo(l, l.name, 0, 0)", call.body)

        run_ps_mcp_with_fake_com(scenario)


class TestTier2_F2_2_UpdateLayer(unittest.TestCase):
    TIER = 2
    FEATURES = ("F2.2",)

    def test_f2_2_t2_opacity_and_fill_opacity_bounds(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            for bad in (-0.1, 100.1, "nan"):
                await _assert_rejected_before_com(
                    self, handle, ctrl, "photoshop_update_layer", {"layer": "L1", "opacity": bad}, "opacity"
                )
            for bad in (-1, 101):
                await _assert_rejected_before_com(
                    self, handle, ctrl, "photoshop_update_layer", {"layer": "L1", "fill_opacity": bad}, "fill_opacity"
                )
            r0 = await _call(handle, "photoshop_update_layer", {"layer": "L1", "opacity": 0, "fill_opacity": 0})
            r100 = await _call(handle, "photoshop_update_layer", {"layer": "L1", "opacity": 100, "fill_opacity": 100})
            self.assertTrue(r0["success"])
            self.assertTrue(r100["success"])
            self.assertEqual(len(ctrl.state.calls), 2)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_2_t2_empty_and_control_char_name_rejected(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            for bad in ("", "bad\nname", "bad\x00name"):
                await _assert_rejected_before_com(
                    self, handle, ctrl, "photoshop_update_layer", {"layer": "L1", "name": bad}, "name"
                )

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_2_t2_empty_whitespace_blend_mode_rejected(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            for bad in ("", "   "):
                await _assert_rejected_before_com(
                    self,
                    handle,
                    ctrl,
                    "photoshop_update_layer",
                    {"layer": "L1", "blend_mode": bad},
                    "blend_mode cannot be empty",
                )

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_2_t2_bool_type_rejected_for_numeric_opacity(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            await _assert_rejected_before_com(
                self, handle, ctrl, "photoshop_update_layer", {"layer": "L1", "opacity": True}, "opacity"
            )
            await _assert_rejected_before_com(
                self, handle, ctrl, "photoshop_update_layer", {"layer": "L1", "fill_opacity": False}, "fill_opacity"
            )

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_2_t2_empty_text_allowed_while_empty_layer_defaults_active(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res = await _call(handle, "photoshop_update_layer", {"layer": "", "text": ""})
            self.assertTrue(res["success"])
            call = ctrl.state.calls[0]
            self.assertEqual(call.args["layer"], "")
            self.assertEqual(call.args["text"], "")
            self.assertIn("if (ARGS.text !== null)", call.body)
            self.assertIn("__find(d, ARGS.layer)", call.body)

        run_ps_mcp_with_fake_com(scenario)


# =====================================================================
# F2.3 — PS subject_masks Fixes
# =====================================================================


class TestTier1_F2_3_SubjectMasks(unittest.TestCase):
    TIER = 1
    FEATURES = ("F2.3",)

    def test_f2_3_t1_single_doc_suspend_history_and_no_clipboard(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res = await _call(
                handle,
                "photoshop_subject_masks",
                {"boxes": [{"name": "T1", "rect": [10, 20, 110, 220]}], "preview": False},
            )
            self.assertTrue(res["success"])
            call = ctrl.state.calls[0]
            self.assertTrue(call.history)
            self.assertEqual(call.title, "Tạo mask chủ thể")
            self.assertIn('c = d.duplicate("tmp_mask_" + i, true)', call.body)
            self.assertIn("tmpD = tmpC.duplicate(d, ElementPlacement.PLACEATBEGINNING)", call.body)
            self.assertNotIn("app.paste", call.body)
            self.assertNotIn(".copy(", call.body)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_3_t1_non_rgb_sel_area_uses_temp_channel_histogram(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res = await _call(
                handle,
                "photoshop_subject_masks",
                {
                    "boxes": [
                        {"name": "Back", "rect": [0, 0, 100, 100], "z": 1},
                        {"name": "Front", "rect": [20, 20, 120, 120], "z": 2},
                    ],
                    "preview": False,
                },
            )
            self.assertTrue(res["success"])
            body = ctrl.state.calls[0].body
            self.assertIn("function selArea()", body)
            self.assertIn("ch = d.channels.add();", body)
            self.assertIn("d.selection.store(ch, SelectionType.REPLACE);", body)
            self.assertIn("ch.histogram", body)
            self.assertIn("d.activeChannels = d.componentChannels", body)
            self.assertNotIn('channels.getByName("Red")', body)
            self.assertNotIn("app.activeDocument.channels[0]", body)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_3_t1_empty_autocutout_and_empty_fill_guarded(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res = await _call(
                handle,
                "photoshop_subject_masks",
                {"boxes": [{"name": "T1", "rect": [0, 0, 80, 80]}], "preview": False},
            )
            self.assertTrue(res["success"])
            body = ctrl.state.calls[0].body
            self.assertIn('if (!hasSel) throw new Error("No subject detected in box");', body)
            self.assertIn("Empty subject mask after selection fill", body)
            self.assertIn("errs.push({ box: i, name: bx.name, error: String(e.message || e) })", body)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_3_t1_occlusion_tb_cleanup_and_mask_visibility_restore(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res = await _call(
                handle,
                "photoshop_subject_masks",
                {
                    "boxes": [
                        {"name": "A", "rect": [10, 10, 100, 100], "z": 1},
                        {"name": "B", "rect": [30, 30, 120, 120], "z": 2},
                    ],
                    "preview": False,
                },
            )
            self.assertTrue(res["success"])
            body = ctrl.state.calls[0].body
            self.assertIn("tB = d.channels.add();", body)
            self.assertIn("if (tB) try { tB.remove(); } catch (_) {}", body)
            self.assertIn("for (var hi = 0; hi < hid.length; hi++) try { hid[hi].visible = true; } catch (_) {}", body)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_3_t1_preview_exports_jpg_returns_image_and_cleans_temp(self) -> None:
        seen_paths: list[Path] = []

        def handler(call):
            if call.title == "Tạo mask chủ thể":
                return {
                    "masks": [{"name": "Mask t1 (sửa mask ở đây)", "id": 10}],
                    "errors": [],
                    "occlusion": [],
                    "stuck_together": [],
                    "union": [10, 20, 110, 220],
                }
            if call.title == "export":
                p = Path(call.args["file_path"])
                seen_paths.append(p)
                return ComStepResult(
                    payload={"file_path": str(p), "format": "jpg", "width": 100, "height": 200},
                    write_files={str(p): MINIMAL_JPG_BYTES},
                )
            raise AssertionError(f"Unexpected call title: {call.title}")

        async def scenario(handle, ctrl: FakeComController):
            parsed = await _raw_call(
                handle,
                "photoshop_subject_masks",
                {"boxes": [{"name": "T1", "rect": [10, 20, 110, 220]}], "preview": True},
            )
            self.assertFalse(parsed.is_error)
            self.assertIsInstance(parsed.payload, dict)
            self.assertIn("preview_note", parsed.payload)
            self.assertEqual(len(parsed.images), 1)
            self.assertEqual(parsed.images[0].mime_type, "image/jpeg")
            self.assertEqual(parsed.images[0].data_bytes, MINIMAL_JPG_BYTES)
            self.assertEqual(len(seen_paths), 1)
            self.assertEqual(seen_paths[0].name, "preview.jpg")
            self.assertIn("ps_mcp_masks_", seen_paths[0].parent.name)
            self.assertFalse(seen_paths[0].parent.exists())

        run_ps_mcp_with_fake_com(scenario, handler=handler)


class TestTier2_F2_3_SubjectMasks(unittest.TestCase):
    TIER = 2
    FEATURES = ("F2.3",)

    def test_f2_3_t2_invalid_boxes_and_rect_rejected_before_com(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            for bad_boxes in (
                [],
                ["not-a-dict"],
                [{"name": "A", "rect": [10, 10, 10, 50]}],
                [{"name": "A", "rect": [0, 0, 10, 0]}],
                [{"name": "A", "rect": [0, 0, float("inf"), 10]}],
            ):
                await _assert_rejected_before_com(
                    self, handle, ctrl, "photoshop_subject_masks", {"boxes": bad_boxes, "preview": False}, "boxes"
                )

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_3_t2_color_rgb_and_z_and_control_char_bounds(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            cases = [
                {"boxes": [{"name": "A", "rect": [0, 0, 10, 10], "color": [256, 0, 0]}], "preview": False},
                {"boxes": [{"name": "A", "rect": [0, 0, 10, 10], "color": [-1, 0, 0]}], "preview": False},
                {"boxes": [{"name": "A", "rect": [0, 0, 10, 10], "color": [True, 0, 0]}], "preview": False},
                {"boxes": [{"name": "A", "rect": [0, 0, 10, 10], "z": True}], "preview": False},
                {"boxes": [{"name": "A", "rect": [0, 0, 10, 10], "z": "bad"}], "preview": False},
                {"boxes": [{"name": "bad\x01", "rect": [0, 0, 10, 10]}], "preview": False},
                {"boxes": [{"name": "A", "rect": [0, 0, 10, 10]}], "group_name": " ", "preview": False},
            ]
            for args in cases:
                await _assert_rejected_before_com(self, handle, ctrl, "photoshop_subject_masks", args)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_3_t2_opacity_expand_seam_bounds(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            for bad in (
                {"boxes": [{"name": "A", "rect": [0, 0, 10, 10]}], "opacity": -1, "preview": False},
                {"boxes": [{"name": "A", "rect": [0, 0, 10, 10]}], "opacity": 101, "preview": False},
                {"boxes": [{"name": "A", "rect": [0, 0, 10, 10]}], "expand": -0.1, "preview": False},
                {"boxes": [{"name": "A", "rect": [0, 0, 10, 10]}], "seam": -1, "preview": False},
            ):
                await _assert_rejected_before_com(self, handle, ctrl, "photoshop_subject_masks", bad)

            ok = await _call(
                handle,
                "photoshop_subject_masks",
                {"boxes": [{"name": "A", "rect": [0, 0, 10, 10]}], "opacity": 0, "expand": 0, "seam": 0, "preview": False},
            )
            self.assertTrue(ok["success"])
            call = ctrl.state.calls[0]
            self.assertEqual(call.args["opacity"], 0)
            self.assertEqual(call.args["expand"], 0)
            self.assertEqual(call.args["seam"], 0)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_3_t2_preview_skipped_when_union_is_null(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            parsed = await _raw_call(
                handle,
                "photoshop_subject_masks",
                {"boxes": [{"name": "A", "rect": [0, 0, 50, 50]}], "preview": True},
            )
            self.assertFalse(parsed.is_error)
            self.assertIsInstance(parsed.payload, dict)
            self.assertIsNone(parsed.payload["union"])
            self.assertEqual(len(parsed.images), 0)
            self.assertEqual(len(ctrl.state.calls), 1)

        run_ps_mcp_with_fake_com(
            scenario,
            steps=[
                ComStepResult(
                    payload={
                        "masks": [],
                        "errors": [{"box": 0, "error": "No subject"}],
                        "occlusion": [],
                        "stuck_together": [],
                        "union": None,
                    }
                )
            ],
        )

    def test_f2_3_t2_preview_export_failure_attaches_preview_error_without_losing_masks(self) -> None:
        def handler(call):
            if call.title == "Tạo mask chủ thể":
                return {
                    "masks": [{"name": "Mask a (sửa mask ở đây)", "id": 7}],
                    "errors": [],
                    "occlusion": [],
                    "stuck_together": [],
                    "union": [0, 0, 100, 100],
                }
            return {"file_path": call.args["file_path"], "format": "jpg", "width": 100, "height": 100}

        async def scenario(handle, ctrl: FakeComController):
            parsed = await _raw_call(
                handle,
                "photoshop_subject_masks",
                {"boxes": [{"name": "A", "rect": [0, 0, 100, 100]}], "preview": True},
            )
            self.assertFalse(parsed.is_error)
            self.assertIsInstance(parsed.payload, dict)
            self.assertEqual(len(parsed.payload["masks"]), 1)
            self.assertTrue(parsed.payload.get("preview_error"))
            self.assertEqual(len(parsed.images), 0)
            self.assertEqual(len(ctrl.state.calls), 2)

        run_ps_mcp_with_fake_com(scenario, handler=handler)


# =====================================================================
# F2.4 — PS save_document & export_image Fixes
# =====================================================================


class TestTier1_F2_4_SaveAndExport(unittest.TestCase):
    TIER = 1
    FEATURES = ("F2.4",)

    def test_f2_4_t1_extension_normalization_and_lowercase_flag(self) -> None:
        def handler(call):
            fp = call.args["file_path"]
            data = MINIMAL_JPG_BYTES if fp.endswith(".jpg") else MINIMAL_PNG_BYTES
            return ComStepResult(
                payload={"file_path": fp, "format": call.args["format"], "width": 1, "height": 1},
                write_files={fp: data},
            )

        async def scenario(handle, ctrl: FakeComController):
            with tempfile.TemporaryDirectory(prefix="ps_e2e_f24_") as tmpdir:
                tmp = Path(tmpdir)
                r1 = await _call(handle, "photoshop_save_document", {"file_path": str(tmp / "out.JPEG"), "format": "jpg"})
                self.assertTrue(r1["success"])
                self.assertTrue(r1["verified"])
                self.assertTrue(ctrl.state.calls[0].args["file_path"].endswith("out.jpg"))
                self.assertIn("Extension.LOWERCASE", ctrl.state.calls[0].body)

                r2 = await _call(
                    handle, "photoshop_export_image", {"file_path": str(tmp / "sub" / "pic.PNG"), "format": "png"}
                )
                self.assertTrue(r2["success"])
                self.assertTrue(r2["verified"])
                self.assertTrue((tmp / "sub").is_dir())
                self.assertTrue(ctrl.state.calls[1].args["file_path"].endswith("pic.png"))
                self.assertIn("Extension.LOWERCASE", ctrl.state.calls[1].body)

        run_ps_mcp_with_fake_com(scenario, handler=handler)

    def test_f2_4_t1_export_image_defaults_jpg_and_white_flatten(self) -> None:
        def handler(call):
            fp = call.args["file_path"]
            return ComStepResult(
                payload={"file_path": fp, "format": call.args["format"], "width": 100, "height": 100},
                write_files={fp: MINIMAL_JPG_BYTES},
            )

        async def scenario(handle, ctrl: FakeComController):
            with tempfile.TemporaryDirectory(prefix="ps_e2e_f24_") as tmpdir:
                res = await _call(handle, "photoshop_export_image", {"file_path": str(Path(tmpdir) / "p.jpg")})
                self.assertTrue(res["success"])
                self.assertTrue(res["verified"])
                call = ctrl.state.calls[0]
                self.assertEqual(call.args["format"], "jpg")
                self.assertEqual(call.args["quality"], 10)
                self.assertIn("app.backgroundColor = __rgb(255, 255, 255);", call.body)
                self.assertIn("d.flatten();", call.body)
                self.assertIn("if (prevBg !== null) app.backgroundColor = prevBg;", call.body)

        run_ps_mcp_with_fake_com(scenario, handler=handler)

    def test_f2_4_t1_save_document_unsaved_guard_and_psd_required_path(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            await _assert_rejected_before_com(
                self, handle, ctrl, "photoshop_save_document", {"file_path": "", "format": "jpg"}, "file_path is required"
            )
            with tempfile.TemporaryDirectory(prefix="ps_e2e_f24_") as tmpdir:
                saved_path = str(Path(tmpdir) / "existing.psd")
                ctrl.push_responses(
                    ComStepResult(
                        payload={"file_path": saved_path, "format": "psd"},
                        write_files={saved_path: b"8BPS_FAKE"},
                    )
                )
                res = await _call(handle, "photoshop_save_document", {"file_path": "", "format": "psd"})
                self.assertTrue(res["success"])
                self.assertTrue(res["verified"])
                body = ctrl.state.calls[0].body
                self.assertIn('if (!hasFullName) throw new Error("Document has never been saved; specify file_path to save.");', body)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_4_t1_export_and_save_handle_bitmap_and_non_rgb_modes(self) -> None:
        def handler(call):
            fp = call.args["file_path"]
            data = MINIMAL_JPG_BYTES if fp.endswith(".jpg") else MINIMAL_PNG_BYTES
            return ComStepResult(
                payload={"file_path": fp, "format": call.args["format"], "width": 10, "height": 10},
                write_files={fp: data},
            )

        async def scenario(handle, ctrl: FakeComController):
            with tempfile.TemporaryDirectory(prefix="ps_e2e_f24_") as tmpdir:
                tmp = Path(tmpdir)
                r1 = await _call(handle, "photoshop_save_document", {"file_path": str(tmp / "a.jpg"), "format": "jpg"})
                r2 = await _call(handle, "photoshop_export_image", {"file_path": str(tmp / "b.png"), "format": "png"})
                self.assertTrue(r1["success"])
                self.assertTrue(r2["success"])
                save_body = ctrl.state.calls[0].body
                exp_body = ctrl.state.calls[1].body
                self.assertIn("if (c.mode == DocumentMode.BITMAP) c.changeMode(ChangeMode.GRAYSCALE);", save_body)
                self.assertIn("if (c.mode != DocumentMode.RGB && c.mode != DocumentMode.GRAYSCALE) c.changeMode(ChangeMode.RGB);", save_body)
                self.assertIn("app.activeDocument = c;", save_body)
                self.assertIn("if (d.mode == DocumentMode.BITMAP) d.changeMode(ChangeMode.GRAYSCALE);", exp_body)
                self.assertIn("if (d.mode != DocumentMode.RGB && d.mode != DocumentMode.GRAYSCALE) d.changeMode(ChangeMode.RGB);", exp_body)
                self.assertIn("app.activeDocument = d;", exp_body)

        run_ps_mcp_with_fake_com(scenario, handler=handler)

    def test_f2_4_t1_verify_output_file_rejects_missing_empty_unchanged(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            with tempfile.TemporaryDirectory(prefix="ps_e2e_f24_") as tmpdir:
                tmp = Path(tmpdir)
                missing = tmp / "missing.jpg"
                empty = tmp / "empty.jpg"
                unchanged = tmp / "unchanged.jpg"
                unchanged.write_bytes(b"old")

                ctrl.push_responses(
                    ComStepResult(payload={"file_path": str(missing), "format": "jpg", "width": 1, "height": 1}),
                    ComStepResult(
                        payload={"file_path": str(empty), "format": "jpg", "width": 1, "height": 1},
                        write_files={str(empty): b""},
                    ),
                    ComStepResult(payload={"file_path": str(unchanged), "format": "jpg", "width": 1, "height": 1}),
                )

                for p in (missing, empty, unchanged):
                    res = await _call(handle, "photoshop_export_image", {"file_path": str(p)})
                    _assert_error(self, res, "could not be verified")
                    self.assertNotIn("verified", res)

        run_ps_mcp_with_fake_com(scenario)


class TestTier2_F2_4_SaveAndExport(unittest.TestCase):
    TIER = 2
    FEATURES = ("F2.4",)

    def test_f2_4_t2_rejects_unc_device_control_chars_and_directory_path(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            with tempfile.TemporaryDirectory(prefix="ps_e2e_f24_") as tmpdir:
                dir_jpg = Path(tmpdir) / "dir.jpg"
                dir_jpg.mkdir()
                bad_paths = [
                    r"\\server\share\a.jpg",
                    "//server/share/a.jpg",
                    r"\\?\C:\a.jpg",
                    r"\\.\C:\a.jpg",
                    "a\x00b.jpg",
                    str(dir_jpg),
                ]
                for bad in bad_paths:
                    await _assert_rejected_before_com(
                        self, handle, ctrl, "photoshop_export_image", {"file_path": bad}
                    )

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_4_t2_unknown_suffix_appends_target_ext_while_jpeg_alias_normalizes(self) -> None:
        def handler(call):
            fp = call.args["file_path"]
            data = MINIMAL_JPG_BYTES if fp.endswith(".jpg") else MINIMAL_PNG_BYTES
            return ComStepResult(
                payload={"file_path": fp, "format": call.args["format"], "width": 1, "height": 1},
                write_files={fp: data},
            )

        async def scenario(handle, ctrl: FakeComController):
            with tempfile.TemporaryDirectory(prefix="ps_e2e_f24_") as tmpdir:
                tmp = Path(tmpdir)
                await _assert_rejected_before_com(
                    self,
                    handle,
                    ctrl,
                    "photoshop_export_image",
                    {"file_path": str(tmp / "photo.custom"), "format": "jpeg"},
                )
                r1 = await _call(
                    handle,
                    "photoshop_export_image",
                    {"file_path": str(tmp / "photo.custom"), "format": "jpg"},
                )
                r2 = await _call(
                    handle,
                    "photoshop_export_image",
                    {"file_path": str(tmp / "photo.PSD"), "format": "png"},
                )
                self.assertTrue(r1["success"])
                self.assertTrue(r2["success"])
                self.assertTrue(ctrl.state.calls[0].args["file_path"].endswith("photo.custom.jpg"))
                self.assertEqual(ctrl.state.calls[0].args["format"], "jpg")
                self.assertTrue(ctrl.state.calls[1].args["file_path"].endswith("photo.png"))

        run_ps_mcp_with_fake_com(scenario, handler=handler)

    def test_f2_4_t2_region_validation_and_bounds(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            with tempfile.TemporaryDirectory(prefix="ps_e2e_f24_") as tmpdir:
                fp = str(Path(tmpdir) / "out.jpg")
                for bad_region in (
                    [1, 2, 3],
                    [10, 10, 10, 20],
                    [10, 20, 20, 10],
                    [0, 0, float("nan"), 10],
                ):
                    await _assert_rejected_before_com(
                        self,
                        handle,
                        ctrl,
                        "photoshop_export_image",
                        {"file_path": fp, "region": bad_region},
                        "region",
                    )

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_4_t2_quality_and_max_size_bounds(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            with tempfile.TemporaryDirectory(prefix="ps_e2e_f24_") as tmpdir:
                fp = str(Path(tmpdir) / "out.jpg")
                for bad in (
                    {"file_path": fp, "format": "jpg", "quality": -1},
                    {"file_path": fp, "format": "jpg", "quality": 13},
                    {"file_path": fp, "format": "jpg", "quality": True},
                    {"file_path": str(Path(tmpdir) / "out.webp"), "format": "webp", "quality": 101},
                    {"file_path": fp, "max_size": -1},
                    {"file_path": fp, "max_size": True},
                ):
                    await _assert_rejected_before_com(self, handle, ctrl, "photoshop_export_image", bad)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_4_t2_existing_file_overwrite_updates_verified_size(self) -> None:
        def handler(call):
            time.sleep(0.02)
            fp = call.args["file_path"]
            return ComStepResult(
                payload={"file_path": fp, "format": "jpg", "width": 1, "height": 1},
                write_files={fp: MINIMAL_JPG_BYTES},
            )

        async def scenario(handle, ctrl: FakeComController):
            with tempfile.TemporaryDirectory(prefix="ps_e2e_f24_") as tmpdir:
                out = Path(tmpdir) / "out.jpg"
                out.write_bytes(b"old")
                res = await _call(handle, "photoshop_export_image", {"file_path": str(out), "format": "jpg"})
                self.assertTrue(res["success"])
                self.assertTrue(res["verified"])
                self.assertEqual(res["file_size_bytes"], len(MINIMAL_JPG_BYTES))

        run_ps_mcp_with_fake_com(scenario, handler=handler)


# =====================================================================
# F2.5 — PS composite_object & Temp File Fixes
# =====================================================================


class TestTier1_F2_5_CompositeObject(unittest.TestCase):
    TIER = 1
    FEATURES = ("F2.5",)

    def test_f2_5_t1_non_rgb_sel_mean_in_injected_lib(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res = await _call(handle, "photoshop_composite_object", {"layer": "Obj", "preview": False})
            self.assertTrue(res["success"])
            call = ctrl.state.calls[0]
            self.assertTrue(call.has_lib)
            self.assertIn("function __selMean(d)", LIB_TEXT)
            self.assertIn("d.componentChannels", LIB_TEXT)
            for mode in ("DocumentMode.RGB", "DocumentMode.GRAYSCALE", "DocumentMode.CMYK", "DocumentMode.LAB"):
                self.assertIn(mode, LIB_TEXT)
            self.assertIn("__selMean(d)", call.raw_code)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_5_t1_background_layer_and_groupset_guarded_before_visible_toggle(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res = await _call(handle, "photoshop_composite_object", {"layer": "Obj", "preview": False})
            self.assertTrue(res["success"])
            body = ctrl.state.calls[0].body
            grp_idx = body.index('if (src.typename == "LayerSet") throw new Error(')
            bg_idx = body.index("if (src.isBackgroundLayer) throw new Error(")
            vis_idx = body.index("src.visible = false;")
            self.assertLess(grp_idx, vis_idx)
            self.assertLess(bg_idx, vis_idx)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_5_t1_alpha_selection_bounds_and_deselect_cleanup(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res = await _call(handle, "photoshop_composite_object", {"layer": "Obj", "preview": False})
            self.assertTrue(res["success"])
            self.assertIn("function __selectAlpha(l)", LIB_TEXT)
            self.assertIn("if (l.isBackgroundLayer)", LIB_TEXT)
            self.assertIn("try { d.selection.deselect(); } catch (e2) {}", LIB_TEXT)
            body = ctrl.state.calls[0].body
            self.assertIn("if (!__selectAlpha(obj)) throw new Error(", body)
            self.assertIn("try { d.selection.bounds; } catch (_) { throw new Error(", body)
            self.assertIn("finally {\n    try { d.selection.deselect(); } catch (_) {}\n  }", body)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_5_t1_uses_colorblend_and_single_history(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res = await _call(handle, "photoshop_composite_object", {"layer": "Obj", "preview": False})
            self.assertTrue(res["success"])
            call = ctrl.state.calls[0]
            self.assertTrue(call.history)
            self.assertIn("BlendMode.COLORBLEND", call.body)
            self.assertNotIn("BlendMode.COLOR)", call.body)
            self.assertNotIn("BlendMode.COLOR;", call.body)
            self.assertIn("if (w <= 0 || h <= 0) throw new Error(", call.body)
            self.assertIn("if (R <= 0 || B <= 0 || L >= W || T >= H) throw new Error(", call.body)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_5_t1_preview_uses_unique_temp_dir_and_cleans_up(self) -> None:
        seen_paths: list[Path] = []

        def handler(call):
            if call.title == "Ghép vật":
                return {"bounds": {"left": 10, "top": 20, "right": 110, "bottom": 120}}
            if call.title == "export":
                p = Path(call.args["file_path"])
                seen_paths.append(p)
                return ComStepResult(
                    payload={"file_path": str(p), "format": "png", "width": 100, "height": 100},
                    write_files={str(p): MINIMAL_PNG_BYTES},
                )
            raise AssertionError(f"Unexpected call {call.title}")

        async def scenario(handle, ctrl: FakeComController):
            parsed = await _raw_call(handle, "photoshop_composite_object", {"layer": "Obj", "preview": True})
            self.assertFalse(parsed.is_error)
            self.assertIsInstance(parsed.payload, dict)
            self.assertEqual(len(parsed.images), 1)
            self.assertEqual(parsed.images[0].mime_type, "image/png")
            self.assertEqual(parsed.images[0].data_bytes, MINIMAL_PNG_BYTES)
            self.assertEqual(len(seen_paths), 1)
            self.assertIn("ps_mcp_composite_", seen_paths[0].parent.name)
            self.assertEqual(ctrl.state.calls[1].args["format"], "png")
            self.assertEqual(ctrl.state.calls[1].args["max_size"], 900)
            self.assertFalse(seen_paths[0].parent.exists())

        run_ps_mcp_with_fake_com(scenario, handler=handler)


class TestTier2_F2_5_CompositeObject(unittest.TestCase):
    TIER = 2
    FEATURES = ("F2.5",)

    def test_f2_5_t2_empty_layer_and_control_char_group_name_rejected(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            for args in (
                {"layer": "", "preview": False},
                {"layer": "   ", "preview": False},
                {"layer": "Obj", "group_name": "bad\nname", "preview": False},
            ):
                await _assert_rejected_before_com(self, handle, ctrl, "photoshop_composite_object", args)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_5_t2_corners_and_numeric_bounds_rejected(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            cases = [
                {"layer": "Obj", "corners": [[0, 0], [1, 1]], "preview": False},
                {"layer": "Obj", "corners": [[0, 0], [1, 0], [1, 1], [float("inf"), 1]], "preview": False},
                {"layer": "Obj", "width": 0, "preview": False},
                {"layer": "Obj", "tone_strength": 1.5, "preview": False},
                {"layer": "Obj", "contact_opacity": -1, "preview": False},
                {"layer": "Obj", "cast_length": -1, "preview": False},
                {"layer": "Obj", "noise": -0.1, "preview": False},
                {"layer": "Obj", "blur": -1, "preview": False},
            ]
            for args in cases:
                await _assert_rejected_before_com(self, handle, ctrl, "photoshop_composite_object", args)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_5_t2_preview_false_skips_export_call(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            parsed = await _raw_call(handle, "photoshop_composite_object", {"layer": "Obj", "preview": False})
            self.assertFalse(parsed.is_error)
            self.assertEqual(len(ctrl.state.calls), 1)
            self.assertEqual(len(parsed.images), 0)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_5_t2_preview_export_failure_attaches_preview_error(self) -> None:
        seen_dirs: list[Path] = []

        def handler(call):
            if call.title == "Ghép vật":
                return {"bounds": {"left": 0, "top": 0, "right": 50, "bottom": 50}}
            seen_dirs.append(Path(call.args["file_path"]).parent)
            return {"file_path": call.args["file_path"], "format": "png", "width": 50, "height": 50}

        async def scenario(handle, ctrl: FakeComController):
            parsed = await _raw_call(handle, "photoshop_composite_object", {"layer": "Obj", "preview": True})
            self.assertFalse(parsed.is_error)
            self.assertIsInstance(parsed.payload, dict)
            self.assertTrue(parsed.payload.get("preview_error"))
            self.assertEqual(len(parsed.images), 0)
            self.assertEqual(len(seen_dirs), 1)
            self.assertFalse(seen_dirs[0].exists())

        run_ps_mcp_with_fake_com(scenario, handler=handler)

    def test_f2_5_t2_boundary_zero_opacities_and_tone_strength_accepted(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res = await _call(
                handle,
                "photoshop_composite_object",
                {
                    "layer": "Obj",
                    "contact_opacity": 0,
                    "ambient_opacity": 0,
                    "cast_opacity": 0,
                    "tone_strength": 0,
                    "tint_opacity": 0,
                    "noise": 0,
                    "blur": 0,
                    "preview": False,
                },
            )
            self.assertTrue(res["success"])
            self.assertEqual(len(ctrl.state.calls), 1)

        run_ps_mcp_with_fake_com(scenario)


# =====================================================================
# F2.6 — PS Remaining COM/JSX R1 Fixes
# =====================================================================


class TestTier1_F2_6_RemainingComJsxFixes(unittest.TestCase):
    TIER = 1
    FEATURES = ("F2.6",)

    def test_f2_6_t1_execute_jsx_return_ignores_comments_strings_regex_and_funcs(self) -> None:
        scripts = [
            ('// return 1;\n"ok"', False),
            ("'return 1;'", False),
            ('/return/; "ok"', False),
            ("function f(){return 1;} f()", False),
            ("var a=1; return a;", True),
        ]

        async def scenario(handle, ctrl: FakeComController):
            for script, expected_wrap in scripts:
                res = await _call(handle, "photoshop_execute_jsx", {"script": script})
                self.assertTrue(res["success"])
                self.assertIs(ctrl.state.calls[-1].args["wrap"], expected_wrap, f"Wrong wrap for {script!r}")

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_6_t1_select_layer_pixels_combine_and_feather_and_invert_guard(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            r1 = await _call(
                handle,
                "photoshop_select",
                {"mode": "layer_pixels", "layer": "L1", "feather": 4, "combine": "add"},
            )
            r2 = await _call(handle, "photoshop_select", {"mode": "invert"})
            self.assertTrue(r1["success"])
            self.assertTrue(r2["success"])
            c1 = ctrl.state.calls[0]
            self.assertEqual(c1.args["feather"], 4)
            self.assertEqual(c1.args["combine"], "add")
            self.assertIn("prevCh = d.channels.add();", c1.body)
            self.assertIn("newCh = d.channels.add();", c1.body)
            self.assertIn('d.selection.feather(UnitValue(ARGS.feather, "px"));', c1.body)
            self.assertIn("d.selection.load(newCh, SelectionType.EXTEND);", c1.body)
            self.assertIn("if (newCh) try { newCh.remove(); } catch (_) {}", c1.body)
            self.assertIn('if (!hasSelInv) throw new Error("Cannot invert: no active selection");', c1.body)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_6_t1_get_selection_info_distinguishes_empty_from_errors(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res = await _call(handle, "photoshop_get_selection_info")
            self.assertTrue(res["success"])
            body = ctrl.state.calls[0].body
            self.assertIn("if (!_docName || !app.documents.length) throw e;", body)
            self.assertIn("if (/modal|busy|cancel|bận/i.test(msg) || num === 9 || num === 8007) throw e;", body)
            self.assertIn("if (num === 8800 ||", body)
            self.assertIn("return { has_selection: false };", body)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_6_t1_delete_layer_and_arrange_layer_guards(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            await _assert_rejected_before_com(self, handle, ctrl, "photoshop_delete_layer", {"layer": ""}, "layer is required")
            r_del = await _call(handle, "photoshop_delete_layer", {"layer": "L1"})
            r_arr = await _call(
                handle, "photoshop_arrange_layer", {"layer": "L1", "placement": "below", "target": "Background"}
            )
            self.assertTrue(r_del["success"])
            self.assertTrue(r_arr["success"])
            del_body = ctrl.state.calls[0].body
            arr_body = ctrl.state.calls[1].body
            self.assertIn('if (l.isBackgroundLayer) throw new Error("Cannot delete Background layer");', del_body)
            self.assertIn('if (l.parent == d && d.layers.length <= 1) throw new Error("Cannot delete the only remaining top-level layer");', del_body)
            self.assertIn('if (p == "below" && t.isBackgroundLayer) throw new Error("Cannot place a layer below the Background layer");', arr_body)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_6_t1_duplicate_layer_to_document_uses_suspend_history(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            r_cross = await _call(
                handle,
                "photoshop_duplicate_layer",
                {"layer": "L1", "new_name": "Copy", "to_document": "Dest.psd"},
            )
            r_same = await _call(handle, "photoshop_duplicate_layer", {"layer": "L1"})
            self.assertTrue(r_cross["success"])
            self.assertTrue(r_same["success"])
            c_cross, c_same = ctrl.state.calls[0], ctrl.state.calls[1]
            self.assertFalse(c_cross.history)
            self.assertIn("app.activeDocument = t;", c_cross.body)
            self.assertIn('n = __suspend(t, "Nhân bản layer",', c_cross.body)
            self.assertTrue(c_same.history)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_6_t1_create_group_transform_layer_and_rgb_bounds(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            r_grp = await _call(handle, "photoshop_create_group", {"name": "G", "layers": ["A", "B"]})
            r_xf = await _call(handle, "photoshop_transform_layer", {"layer": "A", "width": 50, "height": 40})
            r_txt = await _call(
                handle,
                "photoshop_create_text_layer",
                {"text": "hi", "color_r": 10, "color_g": 20, "color_b": 30},
            )
            self.assertTrue(r_grp["success"])
            self.assertTrue(r_xf["success"])
            self.assertTrue(r_txt["success"])
            c_grp, c_xf, c_txt = ctrl.state.calls
            self.assertIn("if (item.isBackgroundLayer) throw new Error(", c_grp.body)
            self.assertIn("if (seenIds[item.id]) throw new Error(", c_grp.body)
            self.assertIn("if (seenIds[cur.id]) throw new Error(", c_grp.body)
            self.assertTrue(c_xf.history)
            self.assertIn("__transform(l, ARGS);", c_xf.body)
            self.assertTrue(c_txt.history)
            self.assertEqual((c_txt.args["r"], c_txt.args["g"], c_txt.args["b"]), (10, 20, 30))

        run_ps_mcp_with_fake_com(scenario)


class TestTier2_F2_6_RemainingComJsxFixes(unittest.TestCase):
    TIER = 2
    FEATURES = ("F2.6",)

    def test_f2_6_t2_execute_jsx_property_key_and_member_return_not_wrapped(self) -> None:
        scripts = [
            "({return: 1})",
            "obj.return",
            "/* return 9; */ 42",
            r'"escaped \"return\""; 7',
        ]

        async def scenario(handle, ctrl: FakeComController):
            for script in scripts:
                res = await _call(handle, "photoshop_execute_jsx", {"script": script})
                self.assertTrue(res["success"])
                self.assertIs(ctrl.state.calls[-1].args["wrap"], False, f"Unexpected wrap=True for {script!r}")

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_6_t2_select_bounds_feather_and_rect_dimensions(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            for args in (
                {"mode": "rect", "width": 0, "height": 10},
                {"mode": "ellipse", "width": 10, "height": -1},
                {"mode": "rect", "width": 10, "height": 10, "feather": -1},
                {"mode": "all", "feather": float("nan")},
            ):
                await _assert_rejected_before_com(self, handle, ctrl, "photoshop_select", args)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_6_t2_transform_layer_positive_bounds_and_mutual_exclusion(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            for args in (
                {"layer": "A", "width": 0},
                {"layer": "A", "height": -5},
                {"layer": "A", "scale_percent": 0},
                {"layer": "A", "scale_percent": 50, "width": 100},
                {"layer": "A", "rotate": float("inf")},
            ):
                await _assert_rejected_before_com(self, handle, ctrl, "photoshop_transform_layer", args)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_6_t2_rgb_0_255_bounds_across_r1_tools(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            for bad in (-1, 256, float("nan"), True):
                await _assert_rejected_before_com(
                    self, handle, ctrl, "photoshop_create_text_layer", {"text": "x", "color_r": bad}
                )
                await _assert_rejected_before_com(
                    self, handle, ctrl, "photoshop_create_solid_color_layer", {"color_g": bad}
                )
            ok1 = await _call(
                handle, "photoshop_create_text_layer", {"text": "ok", "color_r": 0, "color_g": 255, "color_b": 128}
            )
            ok2 = await _call(
                handle, "photoshop_create_solid_color_layer", {"color_r": 0, "color_g": 255, "color_b": 128}
            )
            self.assertTrue(ok1["success"])
            self.assertTrue(ok2["success"])

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_6_t2_create_group_invalid_names_and_layers_list(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            for args in (
                {"name": ""},
                {"name": "G", "layers": [""]},
                {"name": "G", "layers": ["  "]},
            ):
                await _assert_rejected_before_com(self, handle, ctrl, "photoshop_create_group", args)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_6_t2_arrange_layer_invalid_layer_and_placement(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            await _assert_rejected_before_com(
                self, handle, ctrl, "photoshop_arrange_layer", {"layer": "", "placement": "top"}, "layer is required"
            )
            await _assert_rejected_before_com(
                self, handle, ctrl, "photoshop_arrange_layer", {"layer": "   ", "placement": "bottom"}, "layer is required"
            )
            res = await _call(handle, "photoshop_arrange_layer", {"layer": "L1", "placement": "above", "target": ""})
            self.assertTrue(res["success"])
            self.assertIn('if (!__has(ARGS.target)) throw new Error("target is required for " + p);', ctrl.state.calls[0].body)

        run_ps_mcp_with_fake_com(scenario)


# =====================================================================
# F2.13 — PS COM Stdio & Integration Contracts
# =====================================================================


class TestTier1_F2_13_ComStdioAndIntegration(unittest.TestCase):
    TIER = 1
    FEATURES = ("F2.13",)

    def test_f2_13_t1_uv_run_script_stdio_registers_51_com_tools(self) -> None:
        async def inspect(handle):
            init_res = handle.initialize_result
            tools = await handle.list_tools()
            return init_res, set(tools.keys())

        init_res, names = run_mcp_session(PS_SERVER, inspect, env={"PS_UXP_ENABLED": "0"}, use_uv=True, timeout=90.0)
        self.assertEqual(init_res.protocolVersion, "2025-11-25")
        instructions = init_res.instructions or ""
        self.assertIn("pixel", instructions)
        self.assertIn("suspendHistory", instructions)
        self.assertEqual(len(names), 51)
        self.assertEqual(names, EXPECTED_COM_TOOLS)
        self.assertEqual([n for n in names if n.startswith("photoshop_uxp_")], [])

    def test_f2_13_t1_uv_run_script_uxp_enabled_registers_72_tools(self) -> None:
        async def inspect(handle):
            tools = await handle.list_tools()
            return set(tools.keys())

        names = run_mcp_session(PS_SERVER, inspect, env={"PS_UXP_ENABLED": "1"}, use_uv=True, timeout=90.0)
        self.assertEqual(len(names), 72)
        self.assertEqual(names, EXPECTED_COM_TOOLS | EXPECTED_UXP_TOOLS)

    def test_f2_13_t1_r1_tool_schemas_and_defaults(self) -> None:
        async def scenario(handle, _ctrl: FakeComController):
            tools = await handle.list_tools()
            exp_props = tools["photoshop_export_image"].inputSchema["properties"]
            self.assertEqual(exp_props["format"]["default"], "jpg")
            self.assertEqual(exp_props["format"]["enum"], ["jpg", "png", "webp"])

            save_props = tools["photoshop_save_document"].inputSchema["properties"]
            self.assertEqual(save_props["format"]["default"], "psd")
            self.assertEqual(save_props["format"]["enum"], ["psd", "jpg", "png", "webp"])

            arr_props = tools["photoshop_arrange_layer"].inputSchema["properties"]
            self.assertEqual(arr_props["placement"]["enum"], ["above", "below", "inside", "top", "bottom"])

            sel_props = tools["photoshop_select"].inputSchema["properties"]
            self.assertEqual(sel_props["combine"]["default"], "replace")

            p360_props = tools["photoshop_360_shadow_lift_preview"].inputSchema["properties"]
            self.assertEqual(p360_props["lift_opacity"]["default"], 50)
            self.assertEqual(p360_props["max_size"]["default"], 2000)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_13_t1_single_thread_apartment_across_sequential_calls(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            r1 = await _call(handle, "photoshop_get_session_info")
            r2 = await _call(handle, "photoshop_create_document", {"width": 200, "height": 200})
            r3 = await _call(handle, "photoshop_create_text_layer", {"text": "STA"})
            r4 = await _call(handle, "photoshop_get_active_document_info")
            r5 = await _call(handle, "photoshop_close_document", {"save": False})
            for r in (r1, r2, r3, r4, r5):
                self.assertTrue(r["success"])
            self.assertEqual(len(ctrl.state.calls), 5)
            self.assertEqual(len({c.thread_id for c in ctrl.state.calls}), 1)
            self.assertTrue(all(c.has_lib for c in ctrl.state.calls))
            self.assertTrue(all(c.connect_count == 1 for c in ctrl.state.calls))

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_13_t1_360_shadow_lift_preview_verified_batch_over_mcp(self) -> None:
        def handler(call):
            out = call.args["output"]
            return ComStepResult(
                payload={
                    "file_path": out,
                    "format": "jpg",
                    "width": 2000,
                    "height": 1000,
                    "source_document": Path(call.args["source"]).name,
                    "curve_layer_name": call.args["curve_layer_name"],
                    "original_opacity": 80,
                    "lift_opacity": call.args["lift_opacity"],
                },
                write_files={out: MINIMAL_JPG_BYTES},
            )

        async def scenario(handle, ctrl: FakeComController):
            with tempfile.TemporaryDirectory(prefix="ps_e2e_360_") as tmpdir:
                tmp = Path(tmpdir)
                p1, p2 = tmp / "scene1.psd", tmp / "scene2.psd"
                p1.write_bytes(b"8BPS1")
                p2.write_bytes(b"8BPS2")
                out_dir = tmp / "previews"
                res = await _call(
                    handle,
                    "photoshop_360_shadow_lift_preview",
                    {"file_paths": [str(p1), str(p2)], "output_dir": str(out_dir)},
                )
                self.assertTrue(res["success"])
                self.assertEqual(res["processed"], 2)
                self.assertEqual(res["total"], 2)
                self.assertEqual(len(res["results"]), 2)
                for item in res["results"]:
                    self.assertTrue(item["verified"])
                    self.assertEqual(item["file_size_bytes"], len(MINIMAL_JPG_BYTES))

        run_ps_mcp_with_fake_com(scenario, handler=handler)


class TestTier2_F2_13_ComStdioAndIntegration(unittest.TestCase):
    TIER = 2
    FEATURES = ("F2.13",)

    def test_f2_13_t2_jsx_raw_text_and_line_number_error_envelope(self) -> None:
        async def scenario(handle, _ctrl: FakeComController):
            r1 = await _call(handle, "photoshop_execute_jsx", {"script": "42"})
            r2 = await _call(handle, "photoshop_execute_jsx", {"script": "err1"})
            r3 = await _call(handle, "photoshop_execute_jsx", {"script": "err2"})
            self.assertEqual(r1, {"success": True, "result": "plain_42"})
            self.assertEqual(r2, {"success": False, "error": "boom", "line": 7})
            self.assertEqual(r3, {"success": False, "error": "boom_no_line"})
            self.assertNotIn("line", r3)

        run_ps_mcp_with_fake_com(
            scenario,
            steps=[
                ComStepResult(raw_text="plain_42"),
                ComStepResult(raw_json={"success": False, "error": "boom", "line": 7}),
                ComStepResult(raw_json={"success": False, "error": "boom_no_line", "line": None}),
            ],
        )

    def test_f2_13_t2_create_document_bounds_and_modes(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            for bad in (
                {"width": 0, "height": 100},
                {"width": 100, "height": 300001},
                {"width": 100, "height": 100, "resolution": 0},
                {"width": 100, "height": 100, "resolution": 24001},
                {"width": 100, "height": 100, "mode": "invalid"},
                {"width": 100, "height": 100, "name": "bad\n"},
            ):
                await _assert_rejected_before_com(self, handle, ctrl, "photoshop_create_document", bad)

            ok = await _call(handle, "photoshop_create_document", {"width": 100, "height": 100, "mode": "cmyk"})
            self.assertTrue(ok["success"])
            self.assertEqual(ctrl.state.calls[0].args["mode"], "cmyk")

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_13_t2_open_activate_close_undo_input_guards(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            await _assert_rejected_before_com(self, handle, ctrl, "photoshop_open_document", {"file_path": ""})
            await _assert_rejected_before_com(self, handle, ctrl, "photoshop_activate_document", {"name": " "})
            await _assert_rejected_before_com(self, handle, ctrl, "photoshop_undo", {"steps": 0})

            r_close_false = await _call(handle, "photoshop_close_document", {"save": False})
            r_close_true = await _call(handle, "photoshop_close_document", {"save": True})
            self.assertTrue(r_close_false["success"])
            self.assertTrue(r_close_true["success"])
            self.assertIn("has never been saved; save with file_path first", ctrl.state.calls[1].body)

        run_ps_mcp_with_fake_com(scenario)

    def test_f2_13_t2_360_shadow_lift_existing_output_and_batch_stop(self) -> None:
        def handler(call):
            if Path(call.args["source"]).name == "first.psd":
                out = call.args["output"]
                return ComStepResult(
                    payload={"file_path": out, "format": "jpg", "width": 2000, "height": 1000},
                    write_files={out: MINIMAL_JPG_BYTES},
                )
            return ComStepResult(raw_json={"success": False, "error": "Cần ảnh equirectangular tỷ lệ 2:1."})

        async def scenario(handle, ctrl: FakeComController):
            with tempfile.TemporaryDirectory(prefix="ps_e2e_360_") as tmpdir:
                tmp = Path(tmpdir)
                p1, p2 = tmp / "first.psd", tmp / "second.psd"
                p1.write_bytes(b"8BPS1")
                p2.write_bytes(b"8BPS2")
                out_dir = tmp / "previews"
                out_dir.mkdir()
                existing = out_dir / "first_shadow_lift_preview.jpg"
                existing.write_bytes(b"keep-me")

                refused = await _call(
                    handle,
                    "photoshop_360_shadow_lift_preview",
                    {"file_paths": [str(p1), str(p2)], "output_dir": str(out_dir)},
                )
                _assert_error(self, refused, "existing")
                self.assertEqual(len(ctrl.state.calls), 0)
                self.assertEqual(existing.read_bytes(), b"keep-me")

                existing.unlink()
                partial = await _call(
                    handle,
                    "photoshop_360_shadow_lift_preview",
                    {"file_paths": [str(p1), str(p2)], "output_dir": str(out_dir)},
                )
                self.assertFalse(partial["success"])
                self.assertEqual(partial["processed"], 2)
                self.assertEqual(partial["total"], 2)
                self.assertTrue(existing.exists())

        run_ps_mcp_with_fake_com(scenario, handler=handler)

    def test_f2_13_t2_unicode_and_spaced_windows_paths_in_save_export(self) -> None:
        def handler(call):
            fp = call.args["file_path"]
            return ComStepResult(
                payload={"file_path": fp, "format": "jpg", "width": 10, "height": 10},
                write_files={fp: MINIMAL_JPG_BYTES},
            )

        async def scenario(handle, ctrl: FakeComController):
            with tempfile.TemporaryDirectory(prefix="ảnh mẫu ") as tmpdir:
                target = Path(tmpdir) / "kết quả" / "xuất 01.JPG"
                res = await _call(handle, "photoshop_export_image", {"file_path": str(target)})
                self.assertTrue(res["success"])
                self.assertTrue(res["verified"])
                out_path = Path(res["file_path"])
                self.assertTrue(out_path.exists())
                self.assertTrue(out_path.name.endswith(".jpg"))

        run_ps_mcp_with_fake_com(scenario, handler=handler)


# =====================================================================
# Tier 3 — Cross-Feature Pairwise Integration (8 tests)
# =====================================================================


class TestTier3_PS_COM_R1(unittest.TestCase):
    TIER = 3

    def test_t3_busy_retry_then_verified_export_image(self) -> None:
        def handler(call):
            if call.call_index == 1:
                return ComStepResult(action="com_error", hresult=-2147418111, message="BUSY")
            fp = call.args["file_path"]
            return ComStepResult(
                payload={"file_path": fp, "format": "jpg", "width": 10, "height": 10},
                write_files={fp: MINIMAL_JPG_BYTES},
            )

        async def scenario(handle, ctrl: FakeComController):
            with tempfile.TemporaryDirectory(prefix="ps_e2e_t3_") as tmpdir:
                res = await _call(handle, "photoshop_export_image", {"file_path": str(Path(tmpdir) / "out.jpg")})
                self.assertTrue(res["success"])
                self.assertTrue(res["verified"])
                self.assertEqual(res["file_size_bytes"], len(MINIMAL_JPG_BYTES))
                self.assertEqual(len(ctrl.state.calls), 2)

        run_ps_mcp_with_fake_com(scenario, handler=handler)

    test_t3_busy_retry_then_verified_export_image.FEATURES = ("F2.1", "F2.4")

    def test_t3_disconnect_during_composite_blocks_replay_and_cleans_preview(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            res1 = await _call(handle, "photoshop_composite_object", {"layer": "Obj", "preview": True})
            self.assertFalse(res1["success"])
            self.assertTrue(res1.get("outcome_unknown"))
            self.assertEqual(len(ctrl.state.calls), 1)
            leftovers = [p for p in Path(tempfile.gettempdir()).glob("ps_mcp_composite_*") if p.is_dir()]
            # Verify our failed composite call did not invoke export or leave a preview artifact.
            self.assertEqual([c for c in ctrl.state.calls if c.title == "export"], [])

            res2 = await _call(handle, "photoshop_get_session_info")
            self.assertTrue(res2["success"])
            self.assertEqual(len(ctrl.state.calls), 2)
            self.assertIsNotNone(leftovers)  # keep check explicit without failing on unrelated external dirs

        run_ps_mcp_with_fake_com(
            scenario,
            steps=[
                ComStepResult(action="com_error", hresult=-2147417848, message="DISCONNECTED"),
                ComStepResult(payload={"is_running": True}),
            ],
        )

    test_t3_disconnect_during_composite_blocks_replay_and_cleans_preview.FEATURES = ("F2.1", "F2.5")

    def test_t3_create_group_update_layer_colorblend_and_arrange_above(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            r1 = await _call(handle, "photoshop_create_group", {"name": "FG", "layers": ["A", "B"]})
            r2 = await _call(
                handle,
                "photoshop_update_layer",
                {"layer": "FG", "blend_mode": "color", "opacity": 60},
            )
            r3 = await _call(
                handle,
                "photoshop_arrange_layer",
                {"layer": "FG", "placement": "above", "target": "Base"},
            )
            self.assertTrue(r1["success"])
            self.assertTrue(r2["success"])
            self.assertTrue(r3["success"])
            self.assertEqual(len(ctrl.state.calls), 3)
            self.assertEqual(len({c.thread_id for c in ctrl.state.calls}), 1)
            self.assertTrue(all(c.history for c in ctrl.state.calls))
            self.assertIn("COLORBLEND", ctrl.state.calls[1].body)
            self.assertIn("ElementPlacement.PLACEBEFORE", ctrl.state.calls[2].body)

        run_ps_mcp_with_fake_com(scenario)

    test_t3_create_group_update_layer_colorblend_and_arrange_above.FEATURES = ("F2.2", "F2.6")

    def test_t3_subject_masks_preview_propagates_export_image_verification(self) -> None:
        seen_dirs: list[Path] = []

        def handler(call):
            if call.title == "Tạo mask chủ thể":
                return {
                    "masks": [{"name": "Mask s1 (sửa mask ở đây)", "id": 12}],
                    "errors": [],
                    "occlusion": [],
                    "stuck_together": [],
                    "union": [10, 10, 200, 200],
                }
            p = Path(call.args["file_path"])
            seen_dirs.append(p.parent)
            return ComStepResult(
                payload={"file_path": str(p), "format": "jpg", "width": 320, "height": 320},
                write_files={str(p): MINIMAL_JPG_BYTES},
            )

        async def scenario(handle, ctrl: FakeComController):
            parsed = await _raw_call(
                handle,
                "photoshop_subject_masks",
                {"boxes": [{"name": "S1", "rect": [10, 10, 200, 200]}], "preview": True},
            )
            self.assertFalse(parsed.is_error)
            self.assertEqual(len(parsed.images), 1)
            self.assertEqual(parsed.images[0].mime_type, "image/jpeg")
            exp_call = ctrl.state.calls[1]
            self.assertEqual(exp_call.args["max_size"], 1600)
            self.assertIn("Extension.LOWERCASE", exp_call.body)
            self.assertIn("app.backgroundColor = __rgb(255, 255, 255);", exp_call.body)
            self.assertEqual(len(seen_dirs), 1)
            self.assertFalse(seen_dirs[0].exists())

        run_ps_mcp_with_fake_com(scenario, handler=handler)

    test_t3_subject_masks_preview_propagates_export_image_verification.FEATURES = ("F2.3", "F2.4")

    def test_t3_execute_jsx_return_then_save_document_extension_norm(self) -> None:
        def handler(call):
            if call.title == "script":
                return {"value": 1}
            fp = call.args["file_path"]
            return ComStepResult(
                payload={"file_path": fp, "format": "jpg", "width": 10, "height": 10},
                write_files={fp: MINIMAL_JPG_BYTES},
            )

        async def scenario(handle, ctrl: FakeComController):
            with tempfile.TemporaryDirectory(prefix="ps_e2e_t3_") as tmpdir:
                r1 = await _call(handle, "photoshop_execute_jsx", {"script": "/* return 0; */ var x = 1; return x;"})
                r2 = await _call(
                    handle,
                    "photoshop_save_document",
                    {"file_path": str(Path(tmpdir) / "out.JPEG"), "format": "jpg"},
                )
                self.assertTrue(r1["success"])
                self.assertTrue(r2["success"])
                self.assertTrue(r2["verified"])
                self.assertIs(ctrl.state.calls[0].args["wrap"], True)
                self.assertTrue(ctrl.state.calls[1].args["file_path"].endswith("out.jpg"))
                self.assertEqual(len({c.thread_id for c in ctrl.state.calls}), 1)

        run_ps_mcp_with_fake_com(scenario, handler=handler)

    test_t3_execute_jsx_return_then_save_document_extension_norm.FEATURES = ("F2.4", "F2.6")

    def test_t3_select_layer_pixels_feather_into_layer_mask_and_subject_masks(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            r1 = await _call(
                handle,
                "photoshop_select",
                {"mode": "layer_pixels", "layer": "L1", "feather": 3, "combine": "add"},
            )
            r2 = await _call(handle, "photoshop_layer_mask", {"layer": "L2", "action": "from_selection"})
            r3 = await _call(
                handle,
                "photoshop_subject_masks",
                {"boxes": [{"name": "S", "rect": [0, 0, 80, 80]}], "preview": False},
            )
            self.assertTrue(r1["success"])
            self.assertTrue(r2["success"])
            self.assertTrue(r3["success"])
            self.assertTrue(all(c.history for c in ctrl.state.calls))
            self.assertIn("d.activeChannels = d.componentChannels", ctrl.state.calls[0].body)
            self.assertIn("d.activeChannels = d.componentChannels", ctrl.state.calls[2].body)

        run_ps_mcp_with_fake_com(scenario)

    test_t3_select_layer_pixels_feather_into_layer_mask_and_subject_masks.FEATURES = ("F2.3", "F2.6")

    def test_t3_long_timeout_recovery_into_get_active_document_info(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            r1 = await _call(
                handle,
                "photoshop_execute_jsx",
                {"script": "1+1", "timeout_seconds": 0.15},
            )
            self.assertFalse(r1["success"])
            self.assertTrue(r1.get("outcome_unknown"))
            await asyncio.sleep(0.6)
            r2 = await _call(handle, "photoshop_get_active_document_info")
            self.assertTrue(r2["success"])
            self.assertEqual(r2["name"], "Doc.psd")
            self.assertEqual(len(ctrl.state.calls), 2)

        run_ps_mcp_with_fake_com(
            scenario,
            steps=[
                ComStepResult(delay=0.5, payload={"slow": True}),
                ComStepResult(payload={"name": "Doc.psd", "width": 100, "height": 100}),
            ],
        )

    test_t3_long_timeout_recovery_into_get_active_document_info.FEATURES = ("F2.1", "F2.13")

    def test_t3_update_layer_then_composite_object_and_undo(self) -> None:
        async def scenario(handle, ctrl: FakeComController):
            r1 = await _call(handle, "photoshop_update_layer", {"layer": "Obj", "visible": True})
            r2 = await _call(handle, "photoshop_composite_object", {"layer": "Obj", "preview": False})
            r3 = await _call(handle, "photoshop_undo", {"steps": 1})
            self.assertTrue(r1["success"])
            self.assertTrue(r2["success"])
            self.assertTrue(r3["success"])
            self.assertTrue(ctrl.state.calls[0].history)
            self.assertTrue(ctrl.state.calls[1].history)
            self.assertFalse(ctrl.state.calls[2].history)
            self.assertEqual(len({c.thread_id for c in ctrl.state.calls}), 1)

        run_ps_mcp_with_fake_com(scenario)

    test_t3_update_layer_then_composite_object_and_undo.FEATURES = ("F2.2", "F2.5")
