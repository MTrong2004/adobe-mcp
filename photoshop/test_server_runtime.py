"""Runtime contract tests; no Photoshop, COM installation, or MCP dependency required.

Run: python -B -m unittest discover -s photoshop -p test_server_runtime.py -v
"""

import asyncio
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import Mock, patch


def load_server():
    com = types.ModuleType("comtypes")
    client = types.ModuleType("comtypes.client")

    class COMError(Exception):
        def __init__(self, hresult):
            self.hresult = hresult
            super().__init__(str(hresult))

    com.COMError = COMError
    com.CoInitialize = Mock()
    com.client = client
    client.GetActiveObject = Mock()
    client.CreateObject = Mock()
    fastmcp = types.ModuleType("mcp.server.fastmcp")

    class FastMCP:
        def __init__(self, *args, **kwargs):
            pass

        def tool(self):
            return lambda function: function

    fastmcp.FastMCP = FastMCP
    fastmcp.Image = Mock()
    modules = {"comtypes": com, "comtypes.client": client,
               "mcp": types.ModuleType("mcp"), "mcp.server": types.ModuleType("mcp.server"),
               "mcp.server.fastmcp": fastmcp}
    spec = importlib.util.spec_from_file_location("photoshop_runtime_under_test", Path(__file__).with_name("server.py"))
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules), patch.dict(os.environ, {"PS_UXP_ENABLED": "0"}):
        spec.loader.exec_module(module)
    return module


server = load_server()


class PanoramaPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_rejects_invalid_inputs_before_photoshop_dispatch(self):
        for kwargs in [
            {"file_paths": [], "output_dir": "out"},
            {"file_paths": ["missing.jpg"], "output_dir": "out"},
            {"file_paths": ["missing.psd"], "output_dir": "out", "lift_opacity": 0},
            {"file_paths": ["missing.psd"], "output_dir": "out", "lift_opacity": 76},
            {"file_paths": ["missing.psd"], "output_dir": "out", "max_size": 500},
            {"file_paths": ["missing.psd"], "output_dir": " "},
        ]:
            with patch.object(server, "jsx", new=Mock(side_effect=AssertionError("Photoshop must not be called"))):
                result = await server.photoshop_360_shadow_lift_preview(**kwargs)
            self.assertFalse(result["success"])

    def test_preview_refuses_existing_output_without_calling_photoshop(self):
        with tempfile.TemporaryDirectory() as root:
            src = Path(root) / "scene.psd"
            src.touch()
            destination = Path(root) / "preview"
            destination.mkdir()
            output = destination / "scene_shadow_lift_preview.jpg"
            output.write_bytes(b"keep unchanged")
            before = output.read_bytes()
            with patch.object(server, "jsx", new=Mock(side_effect=AssertionError("Photoshop must not be called"))):
                result = asyncio.run(server.photoshop_360_shadow_lift_preview([str(src)], str(destination)))
            self.assertFalse(result["success"])
            self.assertEqual(output.read_bytes(), before)

    def test_preview_jsx_is_nondestructive_and_can_resize(self):
        with tempfile.TemporaryDirectory() as root:
            src = Path(root) / "scene.psd"
            src.touch()
            captured = {}
            async def fake_jsx(title, body, args, timeout):
                captured.update(title=title, body=body, args=args, timeout=timeout)
                out = Path(args["output"]); out.write_bytes(b"preview")
                return {"success": True, "file_path": str(out), "format": "jpg"}
            with patch.object(server, "jsx", side_effect=fake_jsx):
                result = asyncio.run(server.photoshop_360_shadow_lift_preview([str(src)], str(Path(root)/"out"), max_size=1600))
            self.assertTrue(result["success"])
            self.assertEqual(captured["args"]["max_size"], 1600)
            self.assertIn('src.duplicate("mcp_360_shadow_preview", false)', captured["body"])
            self.assertEqual(captured["args"]["curve_layer_name"], "Curves - Toi dien anh low-key")
            self.assertIn("layer.kind === LayerKind.CURVES", captured["body"])
            self.assertIn("matches.length !== 1", captured["body"])
            self.assertIn("curve.opacity = ARGS.lift_opacity", captured["body"])
            self.assertIn("preview.resizeImage", captured["body"])
            self.assertNotIn("BlendMode.SCREEN", captured["body"])
            self.assertIn("src.close(SaveOptions.DONOTSAVECHANGES)", captured["body"])
            self.assertIn("preview.close(SaveOptions.DONOTSAVECHANGES)", captured["body"])
            self.assertIn("app.documents.length != 0", captured["body"])
            self.assertTrue(result["results"][0]["verified"])


    def test_preview_batch_keeps_completed_outputs_when_later_scene_fails(self):
        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            first = root_path / "first.psd"
            second = root_path / "second.psd"
            first.touch()
            second.touch()
            captured = []

            async def fake_jsx(title, body, args, timeout):
                captured.append(args["source"])
                if len(captured) == 1:
                    output = Path(args["output"])
                    output.write_bytes(b"first-preview")
                    return {"success": True, "file_path": str(output), "format": "jpg"}
                return {"success": False, "error": "Cần đúng một layer Curves"}

            with patch.object(server, "jsx", side_effect=fake_jsx):
                result = asyncio.run(server.photoshop_360_shadow_lift_preview(
                    [str(first), str(second)], str(root_path / "out")
                ))
            self.assertFalse(result["success"])
            self.assertEqual(result["processed"], 2)
            self.assertEqual(len(captured), 2)
            self.assertTrue((root_path / "out" / "first_shadow_lift_preview.jpg").is_file())
            self.assertEqual(result["results"][0]["verified"], True)
            self.assertEqual(result["results"][1]["error"], "Cần đúng một layer Curves")

class OutputVerificationTests(unittest.TestCase):
    def test_successful_output_is_verified_and_reports_size(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "preview.jpg"
            output.write_bytes(b"jpeg-data")
            before = server._output_file_snapshot(str(output))
            output.write_bytes(b"updated-jpeg")
            result = server._verify_output_file({"success": True, "file_path": str(output), "format": "jpg"}, before)
        self.assertTrue(result["verified"])
        self.assertEqual(result["file_size_bytes"], 12)
        self.assertEqual(result["format"], "jpg")

    def test_failed_operation_is_not_reclassified_or_stat_checked(self):
        result = {"success": False, "error": "Photoshop failed", "outcome_unknown": True}
        self.assertIs(server._verify_output_file(result), result)

    def test_missing_empty_unchanged_and_pathless_outputs_are_not_reported_as_verified(self):
        with tempfile.TemporaryDirectory() as directory:
            empty = Path(directory) / "empty.psd"
            empty.touch()
            unchanged = Path(directory) / "unchanged.jpg"
            unchanged.write_bytes(b"old")
            unchanged_before = server._output_file_snapshot(str(unchanged))
            results = [
                server._verify_output_file({"success": True, "file_path": str(Path(directory) / "missing.psd")}),
                server._verify_output_file({"success": True, "file_path": str(empty)}),
                server._verify_output_file({"success": True, "file_path": str(unchanged)}, unchanged_before),
                server._verify_output_file({"success": True}),
            ]
        self.assertTrue(all(result["success"] is False for result in results))
        self.assertTrue(all("verified" not in result for result in results))

    def test_preview_export_defaults_to_jpeg(self):
        self.assertEqual(server.photoshop_export_image.__defaults__[0], "jpg")

    def test_export_webp_and_jpg_default_preserved(self):
        self.assertEqual(server.photoshop_export_image.__defaults__[0], "jpg")
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "preview.webp"
            output.write_bytes(b"RIFF\x04\x00\x00\x00WEBP")
            before = server._output_file_snapshot(str(output))
            output.write_bytes(b"RIFF\x08\x00\x00\x00WEBPVP8 ")
            result = server._verify_output_file({"success": True, "file_path": str(output), "format": "webp"}, before)
        self.assertTrue(result["verified"])
        self.assertEqual(result["file_size_bytes"], 16)
        self.assertEqual(result["format"], "webp")

    def test_server_registers_all_expected_com_tools_when_mcp_available(self):
        try:
            import mcp.server.fastmcp  # noqa: F401
        except ImportError:
            self.skipTest("mcp package not installed in bare Python")
        com = types.ModuleType("comtypes")
        client = types.ModuleType("comtypes.client")

        class COMError(Exception):
            def __init__(self, hresult):
                self.hresult = hresult
                super().__init__(str(hresult))

        com.COMError = COMError
        com.CoInitialize = Mock()
        com.client = client
        client.GetActiveObject = Mock()
        client.CreateObject = Mock()
        spec = importlib.util.spec_from_file_location("photoshop_real_mcp_test", Path(__file__).with_name("server.py"))
        mod = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"comtypes": com, "comtypes.client": client}), patch.dict(
            os.environ, {"PS_UXP_ENABLED": "0"}
        ):
            spec.loader.exec_module(mod)
        tools = asyncio.run(mod.mcp.list_tools())
        names = {t.name for t in tools}
        expected = {
            "photoshop_get_session_info", "photoshop_get_active_document_info", "photoshop_get_selection_info",
            "photoshop_create_document", "photoshop_open_document", "photoshop_save_document",
            "photoshop_360_shadow_lift_preview", "photoshop_export_image", "photoshop_activate_document",
            "photoshop_close_document", "photoshop_create_text_layer", "photoshop_create_solid_color_layer",
            "photoshop_place_image", "photoshop_create_group", "photoshop_update_layer",
            "photoshop_transform_layer", "photoshop_distort_layer", "photoshop_composite_object",
            "photoshop_subject_masks", "photoshop_duplicate_layer", "photoshop_delete_layer",
            "photoshop_arrange_layer", "photoshop_select", "photoshop_layer_mask", "photoshop_undo",
            "photoshop_execute_jsx", "photoshop_create_adjustment_layer", "photoshop_resize_image",
            "photoshop_resize_canvas", "photoshop_crop_document", "photoshop_trim_document",
            "photoshop_flip_rotate", "photoshop_list_fonts", "photoshop_update_text_layer",
            "photoshop_convert_to_smart_object", "photoshop_replace_smart_object",
            "photoshop_rasterize_layer", "photoshop_merge_layers", "photoshop_apply_filter",
            "photoshop_sample_color", "photoshop_get_histogram", "photoshop_get_history",
            "photoshop_get_layer_details", "photoshop_modify_selection", "photoshop_select_subject",
            "photoshop_fill_selection", "photoshop_set_layer_style", "photoshop_create_shape_layer",
            "photoshop_align_layers", "photoshop_manage_guides", "photoshop_export_layer",
        }
        self.assertEqual(len(expected), 51)
        self.assertTrue(expected.issubset(names), f"Missing tools: {sorted(expected - names)}")
        self.assertEqual([n for n in names if n.startswith("photoshop_uxp_")], [])


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ps = server.PS()
        self.app = Mock()
        self.app.Name = "Photoshop"
        self.app.DoJavaScript.side_effect = lambda code: code
        self.connect = patch.object(self.ps, "_connect", return_value=self.app)
        self.connect.start()
        self.addCleanup(self.connect.stop)
        self.addCleanup(self.ps._pool.shutdown, wait=True, cancel_futures=True)

    async def wait_started(self, event):
        self.assertTrue(await asyncio.to_thread(event.wait, 1), "worker did not start")

    async def settle(self):
        # Join the actual worker before asserting late-result recovery.
        if self.ps._pending is not None:
            try:
                await asyncio.wrap_future(self.ps._pending)
            except Exception:
                pass

    def blocking_script(self, fail=False):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def run(code):
            started.set()
            if not release.wait(2):
                raise AssertionError("test did not release worker")
            if fail:
                raise ValueError("late failure")
            return code

        self.app.DoJavaScript.side_effect = run
        return started, release

    async def test_concurrent_calls_serialize_and_preserve_com_thread(self):
        started, release = self.blocking_script()
        threads = []
        original = self.app.DoJavaScript.side_effect

        def run(code):
            threads.append(threading.get_ident())
            return original(code)

        self.app.DoJavaScript.side_effect = run
        self.ps._connect.side_effect = lambda: (threads.append(threading.get_ident()), self.app)[1]
        first = asyncio.create_task(self.ps.run("first", 1))
        await self.wait_started(started)
        second = asyncio.create_task(self.ps.run("second", 1))
        await asyncio.sleep(0)
        self.assertEqual(self.app.DoJavaScript.call_count, 1)
        release.set()
        self.assertEqual(await asyncio.gather(first, second), ["first", "second"])
        self.assertEqual(len(set(threads)), 1)
        self.assertNotEqual(threads[0], threading.get_ident())

    async def test_timeout_blocks_new_and_already_queued_calls_until_late_success(self):
        started, release = self.blocking_script()
        pool = self.ps._pool
        first = asyncio.create_task(self.ps.run("mutation", .05))
        await self.wait_started(started)
        queued = asyncio.create_task(self.ps.run("queued mutation", 1))
        with self.assertRaises(server.OutcomeUnknownError):
            await first
        with self.assertRaises(server.OutcomeUnknownError):
            await queued
        with self.assertRaises(server.OutcomeUnknownError):
            await self.ps.run("new mutation")
        self.assertEqual(self.app.DoJavaScript.call_count, 1)
        self.assertIs(self.ps._pool, pool)
        release.set()
        await self.settle()
        self.assertEqual(await self.ps.run("inspect"), "inspect")
        self.assertEqual([c.args[0] for c in self.app.DoJavaScript.call_args_list], ["mutation", "inspect"])
        self.assertEqual(self.ps._connect.call_count, 1)

    async def test_late_failure_is_consumed_and_allows_recovery(self):
        started, release = self.blocking_script(fail=True)
        errors = []
        loop = asyncio.get_running_loop()
        old_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda loop, context: errors.append(context))
        try:
            with self.assertRaises(server.OutcomeUnknownError):
                await self.ps.run("mutation", .02)
            release.set()
            await self.settle()
            self.app.DoJavaScript.side_effect = lambda code: code
            self.assertEqual(await self.ps.run("inspect"), "inspect")
            await asyncio.sleep(0)
            self.assertEqual(errors, [])
        finally:
            loop.set_exception_handler(old_handler)

    async def test_cancellation_does_not_release_running_com_call(self):
        started, release = self.blocking_script()
        task = asyncio.create_task(self.ps.run("mutation", 1))
        await self.wait_started(started)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        with self.assertRaises(server.OutcomeUnknownError):
            await self.ps.run("duplicate")
        release.set()
        await self.settle()
        self.assertEqual(await self.ps.run("inspect"), "inspect")
        self.assertEqual(self.app.DoJavaScript.call_count, 2)

    async def test_queue_bound_and_queue_timeout_never_dispatch(self):
        self.ps.MAX_WAITERS = 1
        started, release = self.blocking_script()
        first = asyncio.create_task(self.ps.run("active", 1))
        await self.wait_started(started)
        queued = asyncio.create_task(self.ps.run("expired", .02))
        await asyncio.sleep(0)
        with self.assertRaisesRegex(RuntimeError, "đã đầy"):
            await self.ps.run("overflow")
        with self.assertRaisesRegex(RuntimeError, "chưa được gửi"):
            await queued
        self.assertEqual(self.app.DoJavaScript.call_count, 1)
        release.set()
        self.assertEqual(await first, "active")
        self.assertEqual(await self.ps.run("after"), "after")
        self.assertEqual(self.ps._waiters, 0)

    async def test_cancelled_waiter_never_dispatches(self):
        started, release = self.blocking_script()
        first = asyncio.create_task(self.ps.run("active", 1))
        await self.wait_started(started)
        queued = asyncio.create_task(self.ps.run("cancelled", 1))
        await asyncio.sleep(0)
        queued.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await queued
        release.set()
        await first
        self.assertEqual(self.app.DoJavaScript.call_count, 1)
        self.assertEqual(self.ps._waiters, 0)

    async def test_cancellation_at_gate_handoff_never_dispatches(self):
        await self.ps._gate.acquire()
        task = asyncio.create_task(self.ps.run("mutation", 1))
        # Queue acquire even when admission uses a separate task (Python 3.11 wait_for).
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertEqual(self.ps._waiters, 1)
        self.ps._gate.release()
        asyncio.get_running_loop().call_soon(task.cancel)
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(task.cancelled())
        self.app.DoJavaScript.assert_not_called()
        self.assertIsNone(self.ps._pending)
        self.assertFalse(self.ps._gate.locked())
        self.assertEqual(self.ps._waiters, 0)
        self.assertEqual(await self.ps.run("inspect", 1), "inspect")
        self.app.DoJavaScript.assert_called_once_with("inspect")

    async def test_disconnect_after_mutation_never_replays_and_next_call_reconnects(self):
        replacement = Mock(Name="Photoshop")
        replacement.DoJavaScript.return_value = "inspected"
        self.ps._connect.side_effect = [self.app, replacement]
        self.app.DoJavaScript.side_effect = server.COMError(next(iter(server.DISCONNECTED)))
        with self.assertRaises(server.OutcomeUnknownError):
            await self.ps.run("mutation")
        self.app.DoJavaScript.assert_called_once_with("mutation")
        self.assertEqual(self.ps._connect.call_count, 1)
        self.assertEqual(await self.ps.run("inspect"), "inspected")
        replacement.DoJavaScript.assert_called_once_with("inspect")

    async def test_stale_connection_probe_reconnects_before_dispatch(self):
        class StaleApp:
            @property
            def Name(self):
                raise server.COMError(next(iter(server.DISCONNECTED)))

        self.ps._app = StaleApp()
        self.assertEqual(await self.ps.run("mutation"), "mutation")
        self.app.DoJavaScript.assert_called_once_with("mutation")

    async def test_busy_rejection_can_retry_but_other_script_error_cannot(self):
        self.app.DoJavaScript.side_effect = [server.COMError(next(iter(server.BUSY))), "ok"]
        with patch.object(server.time, "sleep"):
            self.assertEqual(await self.ps.run("mutation"), "ok")
        self.assertEqual(self.app.DoJavaScript.call_count, 2)
        self.app.DoJavaScript.reset_mock()
        self.app.DoJavaScript.side_effect = ValueError("script failed after partial mutation")
        with self.assertRaises(ValueError):
            await self.ps.run("partial")
        self.app.DoJavaScript.assert_called_once_with("partial")

    async def test_jsx_preserves_success_contract_and_marks_unknown_outcome(self):
        with patch.object(server, "ps", self.ps):
            self.app.DoJavaScript.side_effect = None
            self.app.DoJavaScript.return_value = '{"success":true,"result":{"version":"28"}}'
            self.assertEqual(await server.jsx("info", "return {};"), {"success": True, "version": "28"})
            self.app.DoJavaScript.side_effect = server.COMError(next(iter(server.DISCONNECTED)))
            result = await server.jsx("mutation", "return {};")
            self.assertFalse(result["success"])
            self.assertTrue(result["outcome_unknown"])

    async def test_invalid_timeout_never_dispatches(self):
        for timeout in [0, -1, float("nan"), float("inf")]:
            with self.assertRaises(ValueError):
                await self.ps.run("mutation", timeout)
        self.app.DoJavaScript.assert_not_called()

    async def test_busy_retry_deadline_aligns_with_short_timeout(self):
        self.app.DoJavaScript.side_effect = server.COMError(next(iter(server.BUSY)))
        t0 = asyncio.get_running_loop().time()
        with self.assertRaisesRegex(RuntimeError, "đang bận"):
            await self.ps.run("mutation", timeout=0.15)
        elapsed = asyncio.get_running_loop().time() - t0
        self.assertLess(elapsed, 1.0)
        self.assertFalse(self.ps._unknown)
        self.app.DoJavaScript.side_effect = lambda code: code
        self.assertEqual(await self.ps.run("inspect", timeout=1), "inspect")

    async def test_busy_retry_abort_on_cancellation_never_dispatches_late(self):
        sleeping, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.app.DoJavaScript.side_effect = [server.COMError(next(iter(server.BUSY))), "late"]

        def controlled_sleep(_seconds):
            sleeping.set()
            if not release.wait(2):
                raise AssertionError("test did not release sleep")

        with patch.object(server.time, "sleep", side_effect=controlled_sleep):
            task = asyncio.create_task(self.ps.run("mutation", timeout=5))
            await self.wait_started(sleeping)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            release.set()
            await self.settle()
        self.assertEqual(self.app.DoJavaScript.call_count, 1)

    async def test_busy_retry_does_not_dispatch_after_deadline(self):
        def slow_busy(_code):
            server.time.sleep(0.02)
            raise server.COMError(next(iter(server.BUSY)))

        self.app.DoJavaScript.side_effect = slow_busy
        with self.assertRaisesRegex(RuntimeError, "đang bận"):
            self.ps._run_sync("mutation", busy_deadline=server.time.monotonic() + 0.03)
        self.assertEqual(self.app.DoJavaScript.call_count, 1)

        def quick_busy(_code):
            server.time.sleep(0.01)
            raise server.COMError(next(iter(server.BUSY)))

        self.app.DoJavaScript.reset_mock()
        self.app.DoJavaScript.side_effect = quick_busy
        with self.assertRaisesRegex(RuntimeError, "đang bận"):
            await self.ps.run("mutation", timeout=0.08)
        self.assertFalse(self.ps._unknown)
        self.assertLessEqual(self.app.DoJavaScript.call_count, 2)

    def test_abort_after_get_app_blocks_dispatch(self):
        abort = threading.Event()

        def late_abort_connect():
            abort.set()
            return self.app

        self.ps._connect.side_effect = late_abort_connect
        with self.assertRaisesRegex(RuntimeError, "huỷ/quá hạn"):
            self.ps._run_sync("mutation", abort=abort)
        self.app.DoJavaScript.assert_not_called()

    def test_connect_falls_back_to_versioned_active_object_when_progid_unset(self):
        ps = server.PS()
        self.addCleanup(ps._pool.shutdown, wait=True, cancel_futures=True)
        running_app = Mock(Name="Photoshop 2027")
        entries = [
            {"progid": "Photoshop.Application", "clsid": "{AAA}", "exe": "C:/PS2026/Photoshop.exe", "exe_exists": True},
            {"progid": "Photoshop.Application.210", "clsid": "{BBB}", "exe": "D:/PS2027/Photoshop.exe", "exe_exists": True},
        ]

        def fake_get_active(progid, dynamic=True):
            if progid == "Photoshop.Application.210":
                return running_app
            raise server.COMError(-2147221021)

        with (
            patch.dict(os.environ, {"PS_PROGID": ""}),
            patch.object(server, "PROGID", "Photoshop.Application"),
            patch.object(server, "_discover_photoshop_progids", return_value=entries),
            patch.object(server.comtypes.client, "GetActiveObject", side_effect=fake_get_active),
            patch.object(server.comtypes.client, "CreateObject") as create_obj,
        ):
            self.assertIs(ps._connect(), running_app)
            create_obj.assert_not_called()

    def test_connect_failure_raises_diagnostic_runtime_error(self):
        ps = server.PS()
        self.addCleanup(ps._pool.shutdown, wait=True, cancel_futures=True)
        entries = [
            {"progid": "Photoshop.Application.210", "clsid": "{BBB}", "exe": "D:/PS2027/Photoshop.exe", "exe_exists": False},
        ]
        with (
            patch.dict(os.environ, {"PS_PROGID": "Photoshop.Application.210"}),
            patch.object(server, "_discover_photoshop_progids", return_value=entries),
            patch.object(server.comtypes.client, "GetActiveObject", side_effect=server.COMError(-2147221021)),
            patch.object(server.comtypes.client, "CreateObject", side_effect=server.COMError(-2147221164)),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                ps._connect()
        msg = str(ctx.exception)
        self.assertIn("Photoshop.Application.210", msg)
        self.assertIn("PS_PROGID", msg)
        self.assertIn("0x80040154", msg)
        self.assertIn("D:/PS2027/Photoshop.exe", msg)


if __name__ == "__main__":
    unittest.main()
