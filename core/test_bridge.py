"""Run with: python -m unittest core.test_bridge -v"""
import ast
import contextlib
from datetime import datetime
import http.client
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
import time
import unittest
from unittest.mock import patch

import core.bridge as bridge_mod
from core.bridge import (
    AUDIT_KEYS,
    Broker,
    BridgeHandler,
    BridgeServer,
    DEFAULT_PORTS,
    MAX_BODY,
    MAX_RECEIPTS,
    MAX_RECEIPT_BYTES,
    MAX_STATE,
    ValidationError,
    decode_state,
    json_byte_size,
    load_token,
    main as bridge_main,
    number,
    path_value,
    strict_loads,
    text,
    token_path,
    validate_operation,
)
from core.client import BridgeClient


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.broker = Broker("aftereffects")
        self.broker.next()

    def start_call(self, timeout=1):
        result = []
        worker = threading.Thread(target=lambda: result.append(self.broker.call("session_info", {}, timeout)))
        worker.start()
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            with self.broker.condition:
                if self.broker.active:
                    break
            threading.Event().wait(0.001)
        return worker, result

    def test_single_claim_serialization_and_result(self):
        worker, result = self.start_call()
        job = self.broker.next()["job"]
        self.assertIsNotNone(job)
        self.assertIsNone(self.broker.next()["job"])
        self.assertEqual(self.broker.call("session_info", {})["error"]["code"], "busy")
        self.assertFalse(self.broker.result("wrong", {})["success"])
        self.assertTrue(self.broker.result(job["id"], {"success": True, "value": 42})["success"])
        worker.join(1)
        self.assertEqual(result, [{"success": True, "value": 42}])
        self.assertFalse(self.broker.health()["busy"])
        self.assertTrue(self.broker.result(job["id"], {"success": True, "value": 42})["success"])
        self.assertFalse(self.broker.result(job["id"], {})["success"])
        second_worker, second_result = self.start_call()
        second_job = self.broker.next()["job"]
        self.assertTrue(self.broker.result(job["id"], {"success": True, "value": 42})["success"])
        self.assertTrue(self.broker.health()["busy"])
        self.broker.result(second_job["id"], {"success": True})
        second_worker.join(1)
        self.assertEqual(second_result, [{"success": True}])

    def test_restart_preserves_claim_and_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            self.broker = Broker("aftereffects", state_path)
            self.broker.next()
            worker, _ = self.start_call(0.03)
            job = self.broker.next()["job"]
            worker.join(1)
            restored = Broker("aftereffects", state_path)
            self.assertTrue(restored.health()["outcome_unknown"])
            self.assertFalse(restored.health()["job_active"])
            self.assertFalse(restored.health()["plugin_connected"])
            self.assertEqual(restored.health()["active_job_id"], job["id"])
            self.assertIsNone(restored.next()["job"])
            self.assertEqual(restored.call("session_info", {})["error"]["code"], "busy")
            restored.result(job["id"], {"success": True})
            completed = Broker("aftereffects", state_path)
            self.assertFalse(completed.health()["busy"])
            self.assertEqual(completed.health()["last_result"]["job_id"], job["id"])
            self.assertTrue(completed.result(job["id"], {"success": True})["success"])

    def test_restart_aggregates_large_receipts_and_pending(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            self.broker = Broker("aftereffects", state_path)
            self.broker.next()
            identifiers = []
            payload = {"success": True, "values": list(range(12000))}
            for _ in range(2):
                worker, response = self.start_call()
                job = self.broker.next()["job"]
                identifiers.append(job["id"])
                self.assertTrue(self.broker.result(job["id"], payload)["success"])
                worker.join(1)
                self.assertEqual(response, [payload])
            worker, _ = self.start_call(0.03)
            pending = self.broker.next()["job"]
            worker.join(1)
            restored = Broker("aftereffects", state_path)
            self.assertTrue(restored.health()["outcome_unknown"])
            self.assertEqual(restored.active["id"], pending["id"])
            for identifier in identifiers:
                self.assertTrue(restored.result(identifier, payload)["success"])
            self.assertTrue(restored.health()["busy"])
            self.assertTrue(restored.result(pending["id"], {"success": True})["success"])
            self.assertFalse(Broker("aftereffects", state_path).health()["busy"])
            malformed = json.loads(state_path.read_text(encoding="utf-8"))
            malformed["extra"] = True
            state_path.write_text(json.dumps(malformed), encoding="utf-8")
            with self.assertRaises(ValidationError):
                Broker("aftereffects", state_path)

    def test_claimed_timeout_blocks_until_late_result(self):
        worker, result = self.start_call(0.05)
        job = self.broker.next()["job"]
        worker.join(1)
        self.assertTrue(result[0]["outcome_unknown"])
        self.assertTrue(self.broker.health()["outcome_unknown"])
        self.assertIsNone(self.broker.next()["job"])
        self.assertEqual(self.broker.call("session_info", {})["error"]["code"], "busy")
        self.broker.result(job["id"], {"success": True})
        self.assertFalse(self.broker.health()["busy"])

    def test_unclaimed_timeout_is_not_dispatched(self):
        response = self.broker.call("session_info", {}, 0.02)
        self.assertFalse(response["outcome_unknown"])
        self.assertFalse(self.broker.health()["busy"])
        self.assertIsNone(self.broker.next()["job"])

    def test_disconnected_and_bad_timeout(self):
        self.assertEqual(Broker("premiere").call("session_info", {})["error"]["code"], "disconnected")
        for timeout in (True, float("nan"), float("inf"), 0, 301, "2"):
            self.assertEqual(self.broker.call("session_info", {}, timeout)["error"]["code"], "validation_error")

    def test_state_write_failed_in_next_and_result_keeps_consistent_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            self.broker = Broker("aftereffects", state_path)
            self.broker.next()
            worker, response = self.start_call(1)
            with patch.object(self.broker, "persist", side_effect=OSError("disk full")):
                failed_next = self.broker.next()
            self.assertEqual(failed_next["error"]["code"], "state_write_failed")
            self.assertIsNone(failed_next["job"])
            self.assertFalse(self.broker.active["claimed"])
            job = self.broker.next()["job"]
            self.assertIsNotNone(job)
            with patch.object(self.broker, "persist", side_effect=OSError("disk full")):
                failed_result = self.broker.result(job["id"], {"success": True})
            self.assertEqual(failed_result["error"]["code"], "state_write_failed")
            self.assertEqual(self.broker.receipts, {})
            self.assertIsNotNone(self.broker.active)
            self.assertTrue(self.broker.result(job["id"], {"success": True})["success"])
            worker.join(1)
            self.assertEqual(response, [{"success": True}])

    def test_next_skips_expired_unclaimed_job(self):
        with self.broker.condition:
            self.broker.active = {
                "id": "a" * 32,
                "operation": "session_info",
                "args": {},
                "expires_at": time.time() - 1,
                "deadline": time.monotonic() - 0.1,
                "claimed": False,
                "unknown": False,
                "result": None,
            }
        self.assertIsNone(self.broker.next()["job"])

    def test_result_eviction_and_utf8_byte_accounting(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            self.broker = Broker("aftereffects", state_path)
            self.broker.next()
            # 65 small receipts evict oldest to MAX_RECEIPTS (64).
            ids = []
            for idx in range(MAX_RECEIPTS + 1):
                worker, _ = self.start_call(1)
                job = self.broker.next()["job"]
                ids.append(job["id"])
                self.assertTrue(self.broker.result(job["id"], {"success": True, "n": idx})["success"])
                worker.join(1)
            self.assertEqual(len(self.broker.receipts), MAX_RECEIPTS)
            self.assertNotIn(ids[0], self.broker.receipts)

            # Multi-byte Vietnamese UTF-8 receipts near MAX_BODY round-trip cleanly.
            self.broker.receipts.clear()
            text_unit = "Chào thế giới Adobe! "
            unit_bytes = len(text_unit.encode("utf-8"))
            big_text = text_unit * ((MAX_BODY - 4096) // unit_bytes)
            big_payload = {"success": True, "note": big_text}
            self.assertLess(json_byte_size({"id": "a" * 32, "result": big_payload}), MAX_BODY)
            for _ in range(5):
                worker, _ = self.start_call(1)
                job = self.broker.next()["job"]
                self.assertTrue(self.broker.result(job["id"], big_payload)["success"])
                worker.join(1)
            self.assertLessEqual(sum(json_byte_size(v) for v in self.broker.receipts.values()), MAX_RECEIPT_BYTES)
            restored = Broker("aftereffects", state_path)
            self.assertEqual(len(restored.receipts), len(self.broker.receipts))

            # Legacy ensure_ascii=True state.json remains readable.
            legacy_raw = json.dumps({"app": "aftereffects", "pending": None, "receipts": {"b" * 32: {"success": True, "label": "Tiếng Việt"}}}, ensure_ascii=True)
            self.assertEqual(decode_state(legacy_raw, "aftereffects")["receipts"]["b" * 32]["label"], "Tiếng Việt")

    def test_health_active_job_liveness_and_result_poll_refresh(self):
        worker, result = self.start_call(2)
        job = self.broker.next()["job"]
        with self.broker.condition:
            # Simulate a long-running claimed job (>10s since last /next poll).
            self.broker.last_poll = time.monotonic() - 25
        health = self.broker.health()
        self.assertTrue(health["ok"])
        self.assertTrue(health["plugin_connected"])
        self.assertTrue(health["job_active"])
        self.assertEqual(health["active_job_id"], job["id"])
        self.assertEqual(health["port"], DEFAULT_PORTS["aftereffects"])
        # Repeated health() must NOT refresh last_poll or hide an idle disconnect.
        self.assertTrue(self.broker.result(job["id"], {"success": True})["success"])
        worker.join(1)
        self.assertEqual(result, [{"success": True}])
        after = self.broker.health()
        self.assertFalse(after["job_active"])
        self.assertIsNone(after["active_job_id"])
        self.assertTrue(after["plugin_connected"])  # Refreshed by result()!
        with self.broker.condition:
            self.broker.last_poll = time.monotonic() - 20
        self.assertFalse(self.broker.health()["plugin_connected"])

    def test_clear_unknown_and_late_stale_result(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            self.broker = Broker("aftereffects", state_path)
            self.broker.next()

            # Idle clear returns cleared=False.
            idle = self.broker.clear_unknown()
            self.assertTrue(idle["success"])
            self.assertFalse(idle["cleared"])

            # Live non-unknown active job refuses clear.
            worker, _ = self.start_call(1)
            job = self.broker.next()["job"]
            active_err = self.broker.clear_unknown()
            self.assertFalse(active_err["success"])
            self.assertEqual(active_err["error"]["code"], "job_active")
            self.assertFalse(active_err["outcome_unknown"])
            self.broker.result(job["id"], {"success": True})
            worker.join(1)

            # Timeout into outcome_unknown.
            worker2, res2 = self.start_call(0.03)
            wedged_job = self.broker.next()["job"]
            worker2.join(1)
            self.assertTrue(res2[0]["outcome_unknown"])

            # Mismatched job_id refuses clear.
            mismatch = self.broker.clear_unknown("0" * 32)
            self.assertFalse(mismatch["success"])
            self.assertEqual(mismatch["error"]["code"], "job_mismatch")

            # Persist OSError rolls back cleanly and keeps active job.
            with patch.object(self.broker, "persist", side_effect=OSError("readonly")):
                fail_clear = self.broker.clear_unknown()
            self.assertEqual(fail_clear["error"]["code"], "state_write_failed")
            self.assertIsNotNone(self.broker.active)

            # Successful clear persists pending=None and preserves receipts.
            cleared = self.broker.clear_unknown(wedged_job["id"])
            self.assertTrue(cleared["success"])
            self.assertTrue(cleared["cleared"])
            self.assertEqual(cleared["job_id"], wedged_job["id"])
            disk = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIsNone(disk["pending"])
            self.assertIn(job["id"], disk["receipts"])

            # Start a newer job, then deliver late /result for cleared job -> stale ack without disturbing newer job.
            self.broker.next()
            worker3, res3 = self.start_call(1)
            newer_job = self.broker.next()["job"]
            stale_ack = self.broker.result(wedged_job["id"], {"success": True, "late": True})
            self.assertEqual(stale_ack, {"success": True, "stale": True})
            self.assertEqual(self.broker.active["id"], newer_job["id"])
            self.assertIn(wedged_job["id"], self.broker.receipts)
            # Duplicate retry of late result hits receipt idempotency.
            self.assertTrue(self.broker.result(wedged_job["id"], {"success": True, "late": True})["success"])
            # Truly unknown ID returns unknown_job.
            self.assertEqual(self.broker.result("f" * 32, {"success": True})["error"]["code"], "unknown_job")

            self.broker.result(newer_job["id"], {"success": True})
            worker3.join(1)


class TokenAndStateTests(unittest.TestCase):
    def test_token_path_and_load_token(self):
        with self.assertRaises(ValidationError):
            token_path("invalid")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(bridge_mod, "ROOT", root):
                with self.assertRaises(FileNotFoundError):
                    load_token("aftereffects", create=False)
                with patch("os.chmod", side_effect=OSError("win")):
                    created = load_token("aftereffects", create=True)
                self.assertGreaterEqual(len(created), 32)
                self.assertFalse(any(c.isspace() for c in created))
                self.assertEqual(load_token("aftereffects", create=True), created)

                for bad in ("", "short", "a" * 31, ("a" * 20) + " " + ("b" * 20), ("a" * 20) + "\n" + ("b" * 20)):
                    token_path("aftereffects").write_text(bad, encoding="utf-8")
                    with self.assertRaises(ValidationError):
                        load_token("aftereffects")

            # Custom token_paths fallback + env_var override.
            primary = root / "primary.txt"
            fallback = root / "fallback.txt"
            fallback.write_text("f" * 40, encoding="utf-8")
            self.assertEqual(load_token("photoshop", create=True, token_paths=[primary, fallback]), "f" * 40)
            self.assertFalse(primary.exists())
            with patch.dict(os.environ, {"PS_UXP_TOKEN": "e" * 40}):
                self.assertEqual(load_token("photoshop", token_paths=[primary, fallback], env_var="PS_UXP_TOKEN"), "e" * 40)

    def test_decode_state_and_broker_init_validation(self):
        with self.assertRaises(ValidationError):
            Broker("invalid")
        with self.assertRaises(ValidationError):
            Broker("aftereffects", port=True)
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            state_path.write_bytes(b"\xff\xfe")
            with self.assertRaises(UnicodeDecodeError):
                Broker("aftereffects", state_path)
            state_path.write_bytes(b"{" + b" " * MAX_STATE)
            with self.assertRaises(ValidationError):
                Broker("aftereffects", state_path)

        with self.assertRaises(ValidationError):
            decode_state(" " * (MAX_STATE + 1), "aftereffects")
        bad_states = [
            json.dumps({"app": "premiere", "pending": None, "receipts": {}}),
            json.dumps({"app": "aftereffects", "pending": None}),
            json.dumps({"app": "aftereffects", "pending": None, "receipts": []}),
            json.dumps({"app": "aftereffects", "pending": None, "receipts": {f"{i:032x}": {} for i in range(MAX_RECEIPTS + 1)}}),
            json.dumps({"app": "aftereffects", "pending": None, "receipts": {"BAD": {}}}),
            json.dumps({"app": "aftereffects", "pending": None, "receipts": {"a" * 32: []}}),
            json.dumps({"app": "aftereffects", "pending": None, "receipts": {"a" * 32: {"v": "x" * MAX_BODY}}}),
            json.dumps({"app": "aftereffects", "pending": {"id": "a" * 32}, "receipts": {}}),
            json.dumps({"app": "aftereffects", "pending": {"id": "a" * 32, "operation": "session_info", "args": {}, "expires_at": 1}, "receipts": {"a" * 32: {}}}),
            json.dumps({"app": "aftereffects", "pending": {"id": "b" * 32, "operation": "session_info", "args": {}, "expires_at": -1}, "receipts": {}}),
        ]
        for raw in bad_states:
            with self.assertRaises(ValidationError):
                decode_state(raw, "aftereffects")

        # Aggregate receipt budget uses UTF-8 byte length (ensure_ascii=False).
        chunk = "á" * (MAX_BODY // 2 - 200)  # 2 UTF-8 bytes per char -> fits MAX_BODY (~1MB)
        receipts = {f"{i:032x}": {"s": chunk} for i in range(5)}
        with self.assertRaises(ValidationError):
            decode_state(json.dumps({"app": "aftereffects", "pending": None, "receipts": receipts}, ensure_ascii=False), "aftereffects")


class ValidationTests(unittest.TestCase):
    def test_strict_json(self):
        for raw in ('{"a":NaN}', '{"a":Infinity}', '{"a":-Infinity}', '{"a":1e999}', '{"a":-1e999}', '{"a":1,"a":2}'):
            with self.assertRaises(ValueError):
                strict_loads(raw)
        with self.assertRaises(ValidationError):
            strict_loads('{"a":1,"b":2,"c":3}', max_values=3)

    def test_json_depth_and_companion_track(self):
        with self.assertRaises(ValidationError):
            strict_loads("[" * 34 + "0" + "]" * 34)
        args = {"sequence_id": "s", "project_item_id": "p", "track_type": "video", "track_index": 0, "time_seconds": 0, "companion_track_index": 2}
        self.assertEqual(validate_operation("premiere", "insert_clip", args), args)
        args["companion_track_index"] = True
        with self.assertRaises(ValidationError):
            validate_operation("premiere", "insert_clip", args)

    def test_number_and_text_controls(self):
        self.assertEqual(number(0, "n", 0, 10, integer=True), 0)
        self.assertEqual(number(10, "n", 0, 10, integer=True), 10)
        with self.assertRaises(ValidationError):
            number(1.5, "n", 0, 10, integer=True)
        for bad in ("", "   ", "a" * 32769, "a\x00b", "a\x01b", "a\nb", "a\rb", "a\tb", "a\x1fb", "a\x7fb"):
            with self.assertRaises(ValidationError):
                text(bad, "t")
        self.assertEqual(text("line1\n\tline2\r\n", "t", allow_multiline=True), "line1\n\tline2\r\n")
        for bad_multi in ("a\x00b", "a\x07b", "a\x0bb", "a\x7fb"):
            with self.assertRaises(ValidationError):
                text(bad_multi, "t", allow_multiline=True)

    def test_default_ports_and_photoshop_schema(self):
        self.assertEqual(DEFAULT_PORTS, {"photoshop": 8766, "aftereffects": 8767, "premiere": 8768})
        with self.assertRaises(ValidationError):
            validate_operation("photoshop", "import_media", {"paths": ["C:/a.png"]})
        self.assertEqual(
            validate_operation("photoshop", "update_layer", {"document_id": 1, "layer_id": 2, "visible": False}),
            {"document_id": 1, "layer_id": 2, "visible": False},
        )
        with self.assertRaises(ValidationError):
            validate_operation("photoshop", "update_layer", {"document_id": 1, "layer_id": 2})

    def test_app_schemas_and_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.mov"
            source.write_bytes(b"test")
            self.assertEqual(validate_operation("premiere", "import_media", {"paths": [str(source)]})["paths"], [str(source)])
            validate_operation("aftereffects", "save_project", {"path": str(source), "overwrite": True})
            self.assertEqual(path_value(str(source), "p", must_exist=True, extensions=[".mov"]), str(source))
            with self.assertRaises(ValidationError):
                path_value(str(source), "p", must_exist=True, extensions=[".aep"])
            for operation, args in (
                ("save_project", {"path": str(source)}),
                ("import_media", {"path": "relative.mov"}),
                ("import_media", {"path": str(source) + "missing"}),
                ("import_media", {"path": str(root)}),
                ("save_project", {"path": str(root / "missing_dir" / "out.aep")}),
                ("save_project", {"path": str(root), "overwrite": True}),
                ("save_project", {"path": str(source), "overwrite": 1}),
            ):
                with self.assertRaises(ValidationError):
                    validate_operation("aftereffects", operation, args)

            # Premiere R1 + R2 schema parity and BridgeServer round-trip
            prproj = root / "edit.prproj"
            epr = root / "preset.epr"
            epr.write_bytes(b"epr")
            sqpreset = root / "seq.sqpreset"
            sqpreset.write_bytes(b"sq")
            frame_jpg = root / "frame.jpg"
            self.assertEqual(
                validate_operation("premiere", "save_project", {"path": str(prproj), "overwrite": False})["path"],
                str(prproj),
            )
            self.assertEqual(
                validate_operation("premiere", "export_frame", {"output_path": str(frame_jpg), "width": 1280, "height": 720, "overwrite": False})["output_path"],
                str(frame_jpg),
            )
            self.assertEqual(
                validate_operation("premiere", "set_clip_properties", {"sequence_id": "s1", "track_type": "video", "track_index": 0, "clip_index": 0, "position": [0.5, 0.5], "scale": 100}),
                {"sequence_id": "s1", "track_type": "video", "track_index": 0, "clip_index": 0, "position": [0.5, 0.5], "scale": 100},
            )
            self.assertEqual(
                validate_operation("premiere", "create_empty_sequence", {"name": "Seq", "preset_path": str(sqpreset)})["preset_path"],
                str(sqpreset),
            )
            for bad_pr_op, bad_pr_args in (
                ("save_project", {"path": str(root / "bad.aep"), "overwrite": False}),
                ("export_sequence", {"sequence_id": "s1", "output_path": str(root / "out.mp4"), "preset_path": str(source)}),
                ("export_frame", {"output_path": str(root / "frame.bmp")}),
                ("trim_clip", {"sequence_id": "s1", "track_type": "video", "track_index": 0, "clip_index": 0, "start_seconds": 3, "end_seconds": 2}),
                ("set_clip_properties", {"sequence_id": "s1", "track_type": "audio", "track_index": 0, "clip_index": 0, "opacity": 50}),
                ("set_clip_properties", {"sequence_id": "s1", "track_type": "video", "track_index": 0, "clip_index": 0, "volume_db": -3}),
                ("set_clip_properties", {"sequence_id": "s1", "track_type": "video", "track_index": 0, "clip_index": 0, "position": [0.1, 0.2, 0.3]}),
                ("undo", {"steps": 0}),
            ):
                with self.assertRaises(ValidationError, msg=(bad_pr_op, bad_pr_args)):
                    validate_operation("premiere", bad_pr_op, bad_pr_args)

            # Reject UNC, Windows device paths, and broken symlinks.
            for dangerous in (r"\\server\share\file.aep", "//server/share/file.aep", r"\\?\C:\tmp\a.aep", r"\\.\CON"):
                with self.assertRaises(ValidationError):
                    path_value(dangerous, "p", source=False)
            if os.name == "nt":
                for reserved in (
                    str(root / "CON"),
                    str(root / "CON "),
                    str(root / "PRN "),
                    str(root / "AUX "),
                    str(root / "COM1 "),
                    str(root / "LPT1 "),
                    str(root / "NUL .txt"),
                    str(root / "CON..."),
                    str(root / "nul.txt"),
                    str(root / "COM1.aep"),
                    str(root / "CON" / "file.txt"),
                    str(root / "NUL " / "file.txt"),
                ):
                    with self.assertRaises(ValidationError):
                        path_value(reserved, "p", source=False)
                    with self.assertRaises(ValidationError):
                        path_value(reserved, "p", source=False, overwrite=True)

                ads_base = root / "sample.psd"
                ads_base.write_bytes(b"psd")
                ads_path = str(ads_base) + ":hidden.psd"
                try:
                    with open(ads_path, "wb") as stream:
                        stream.write(b"ads")
                except OSError:
                    pass
                with self.assertRaises(ValidationError):
                    path_value(ads_path, "p", source=True, extensions=[".psd"])
                with self.assertRaises(ValidationError):
                    path_value(ads_path, "p", source=False, overwrite=True, extensions=[".psd"])
                with self.assertRaises(ValidationError):
                    path_value(str(root / "dir:stream" / "file.psd"), "p", source=False)
            broken = root / "broken.aep"
            with patch.object(Path, "is_symlink", return_value=True):
                with self.assertRaises(ValidationError):
                    path_value(str(broken), "p", must_exist=False, overwrite=False)
                with self.assertRaises(ValidationError):
                    path_value(str(broken), "p", must_exist=True)

        for app, operation, args in (
            ("invalid", "session_info", {}),
            ("aftereffects", 123, {}),
            ("aftereffects", "session_info", []),
            ("aftereffects", "add_layer", {"comp_id": True, "item_id": 2}),
            ("aftereffects", "set_layer_transform", {"comp_id": 1, "layer_index": 1}),
            ("aftereffects", "set_layer_transform", {"comp_id": 1, "layer_index": 1, "position": [1]}),
            ("aftereffects", "set_layer_transform", {"comp_id": 1, "layer_index": 1, "position": [1, float("inf")]}),
            ("aftereffects", "create_comp", {"name": "c", "width": 2, "height": 100, "pixel_aspect": 1, "duration": 1, "frame_rate": 24}),
            ("premiere", "import_media", {"paths": []}),
            ("premiere", "create_sequence", {"name": "x", "item_node_ids": [1]}),
            ("premiere", "create_sequence", {"name": "x", "item_node_ids": []}),
            ("premiere", "insert_clip", {"sequence_id": "s", "project_item_id": "p", "track_type": "bad", "track_index": 0, "time_seconds": 0}),
            ("aftereffects", "session_info", {"extra": 1}),
            ("premiere", "execute_js", {}),
        ):
            with self.assertRaises(ValidationError):
                validate_operation(app, operation, args)

    def test_optional_pydantic_schemas(self):
        if importlib.util.find_spec("pydantic") is None:
            self.skipTest("pydantic not installed in stdlib environment")
        from pydantic import TypeAdapter, ValidationError as PydanticError
        from core.schemas import AbsolutePathText, FiniteFloat, MultilineText, NonEmptyText, Vector2Or3

        self.assertEqual(TypeAdapter(NonEmptyText).validate_python("Layer 1"), "Layer 1")
        with self.assertRaises(PydanticError):
            TypeAdapter(NonEmptyText).validate_python("a\nb")
        self.assertEqual(TypeAdapter(MultilineText).validate_python("a\nb"), "a\nb")
        with self.assertRaises(PydanticError):
            TypeAdapter(FiniteFloat).validate_python(True)
        with self.assertRaises(PydanticError):
            TypeAdapter(Vector2Or3).validate_python([True, 1.0])
        with self.assertRaises(PydanticError):
            TypeAdapter(AbsolutePathText).validate_python(r"\\server\share\x.png")
        if os.name == "nt":
            path_adapter = TypeAdapter(AbsolutePathText)
            self.assertEqual(path_adapter.validate_python(r"C:\tmp\sample.psd"), r"C:\tmp\sample.psd")
            for bad_path in (
                r"C:\tmp\CON ",
                r"C:\tmp\PRN ",
                r"C:\tmp\AUX ",
                r"C:\tmp\COM1 ",
                r"C:\tmp\LPT1 ",
                r"C:\tmp\NUL .txt",
                r"C:\tmp\CON...",
                r"C:\tmp\CON\file.txt",
                r"C:\tmp\NUL \file.txt",
                r"C:\tmp\sample.psd:hidden.psd",
                r"C:\tmp\dir:stream\file.psd",
            ):
                with self.assertRaises(PydanticError):
                    path_adapter.validate_python(bad_path)


class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.token = "t" * 48
        cls.server = BridgeServer("aftereffects", 0, cls.token)
        cls.port = cls.server.server_port
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def request(self, method, endpoint, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
        defaults = {"Authorization": "Bearer " + self.token, "Content-Type": "application/json"}
        defaults.update(headers or {})
        connection.request(method, endpoint, body=body, headers=defaults)
        response = connection.getresponse()
        status, response_headers, raw = response.status, dict(response.getheaders()), response.read()
        connection.close()
        return status, response_headers, json.loads(raw) if raw else None

    def test_auth_host_origin_and_preflight(self):
        self.assertEqual(self.request("GET", "/health", headers={"Authorization": "Bearer wrong"})[0], 401)
        self.assertEqual(self.request("GET", "/health", headers={"Host": "attacker.example"})[0], 403)
        self.assertEqual(self.request("GET", "/health", headers={"Host": f"127.0.0.1:{self.port + 1}"})[0], 403)
        self.assertEqual(self.request("GET", "/health", headers={"Host": f"localhost:{self.port}"})[0], 200)
        self.assertEqual(self.request("GET", "/health", headers={"Origin": "https://attacker.example"})[0], 403)
        for origin in ("null", "file://"):
            status, headers, result = self.request("GET", "/health", headers={"Origin": origin})
            self.assertEqual(status, 200)
            self.assertEqual(headers["Access-Control-Allow-Origin"], origin)
            self.assertEqual(result["protocol"], 1)
            self.assertEqual(result["port"], self.port)
        status, headers, _ = self.request("OPTIONS", "/call", headers={"Origin": "null", "Authorization": "", "Access-Control-Request-Headers": "authorization,content-type"})
        self.assertEqual(status, 204)
        self.assertNotIn("*", headers.values())
        self.assertEqual(self.request("OPTIONS", "/clear-unknown", headers={"Origin": "null", "Authorization": ""})[0], 404)
        self.assertEqual(self.request("OPTIONS", "/call", headers={"Origin": "null", "Authorization": "", "Access-Control-Request-Headers": "X-Evil"})[0], 403)
        self.assertEqual(self.request("GET", "/unknown")[0], 404)
        self.assertEqual(self.request("POST", "/unknown", "{}")[0], 404)

    def test_bounded_strict_body_and_header_guards(self):
        for body in ('{"operation":"session_info","args":{},"timeout":NaN}', '{"operation":"session_info","args":{"nested":1e999}}', "[]", "{", b"\xff"):
            self.assertEqual(self.request("POST", "/call", body)[0], 400)
        self.assertEqual(self.request("POST", "/call", "{}", {"Content-Length": str(MAX_BODY + 1)})[0], 400)
        self.assertEqual(self.request("POST", "/call", "{}", {"Content-Length": "0"})[0], 400)
        self.assertEqual(self.request("POST", "/call", "{}", {"Content-Length": "abc"})[0], 400)
        self.assertEqual(self.request("POST", "/call", "{}", {"Transfer-Encoding": "chunked"})[0], 400)
        self.assertEqual(self.request("POST", "/call", "{}", {"Content-Type": "text/plain"})[0], 400)
        self.assertEqual(self.request("POST", "/call", json.dumps({"operation": "session_info"}))[0], 400)
        self.assertEqual(self.request("POST", "/result", json.dumps({"id": "a" * 32, "result": []}))[0], 400)
        self.assertEqual(self.request("POST", "/clear-unknown", json.dumps({"extra": 1}))[0], 400)

        # Duplicate Host/Origin/Authorization headers via raw socket.
        with socket.create_connection(("127.0.0.1", self.port), timeout=2) as sock:
            sock.sendall(f"GET /health HTTP/1.0\r\nHost: 127.0.0.1:{self.port}\r\nHost: 127.0.0.1:{self.port}\r\nAuthorization: Bearer {self.token}\r\n\r\n".encode())
            self.assertIn(b"403", sock.recv(1024))
        with socket.create_connection(("127.0.0.1", self.port), timeout=2) as sock:
            sock.sendall(f"GET /health HTTP/1.0\r\nHost: 127.0.0.1:{self.port}\r\nOrigin: null\r\nOrigin: file://\r\nAuthorization: Bearer {self.token}\r\n\r\n".encode())
            self.assertIn(b"403", sock.recv(1024))
        with socket.create_connection(("127.0.0.1", self.port), timeout=2) as sock:
            sock.sendall(f"GET /health HTTP/1.0\r\nHost: 127.0.0.1:{self.port}\r\nAuthorization: Bearer {self.token}\r\nAuthorization: Bearer {self.token}\r\n\r\n".encode())
            self.assertIn(b"401", sock.recv(1024))
        # Truncated request body keeps server healthy.
        with socket.create_connection(("127.0.0.1", self.port), timeout=2) as sock:
            sock.sendall(f"POST /call HTTP/1.0\r\nHost: 127.0.0.1:{self.port}\r\nAuthorization: Bearer {self.token}\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{{\"a\":1".encode())
            sock.shutdown(socket.SHUT_WR)
            sock.recv(1024)
        self.assertEqual(self.request("GET", "/health")[0], 200)

    def test_port_exclusivity(self):
        self.assertFalse(BridgeServer.allow_reuse_address)
        with self.assertRaises(OSError):
            BridgeServer("aftereffects", self.port, self.token)

    def test_health_preserves_near_limit_receipt(self):
        identifier = "a" * 32
        payload = {"success": True, "value": "x" * (MAX_BODY - 100)}
        envelope = json.dumps({"id": identifier, "result": payload}, separators=(",", ":")).encode()
        self.assertLess(len(envelope), MAX_BODY)
        with self.server.broker.condition:
            old = self.server.broker.receipts
            self.server.broker.receipts = {identifier: payload}
        try:
            with patch("core.client.load_token", return_value=self.token):
                result = BridgeClient("aftereffects", self.port).health()
            self.assertTrue(result["success"])
            self.assertEqual(result["last_result"]["result"], payload)
            self.assertGreater(len(json.dumps(result).encode()), MAX_BODY)
        finally:
            with self.server.broker.condition:
                self.server.broker.receipts = old

    def test_full_http_call_and_client(self):
        self.request("GET", "/next")
        result = []
        with patch("core.client.load_token", return_value=self.token):
            client = BridgeClient("aftereffects", self.port)
            self.assertTrue(client.health()["success"])
            thread = threading.Thread(target=lambda: result.append(client.call("session_info", {}, 1)))
            thread.start()
            deadline = time.monotonic() + 1
            job = None
            while not job and time.monotonic() < deadline:
                job = self.request("GET", "/next")[2]["job"]
            self.assertIsNotNone(job)
            ack = self.request("POST", "/result", json.dumps({"id": job["id"], "result": {"success": True, "app": "aftereffects"}}))[2]
            self.assertTrue(ack["success"])
            thread.join(2)
            self.assertEqual(result, [{"success": True, "app": "aftereffects"}])

    def test_http_clear_unknown_and_disk_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(bridge_mod, "ROOT", root):
                srv1 = BridgeServer("aftereffects", 0)
                t1 = threading.Thread(target=srv1.serve_forever, daemon=True)
                t1.start()
                try:
                    c1 = BridgeClient("aftereffects", srv1.server_port)
                    srv1.broker.next()
                    w = threading.Thread(target=lambda: c1.call("session_info", {}, 0.03))
                    w.start()
                    job = None
                    deadline = time.monotonic() + 1
                    while not job and time.monotonic() < deadline:
                        job = srv1.broker.next()["job"]
                    self.assertIsNotNone(job)
                    w.join(1)
                    self.assertTrue(c1.health()["outcome_unknown"])
                finally:
                    srv1.shutdown()
                    srv1.server_close()
                    t1.join()

                srv2 = BridgeServer("aftereffects", 0)
                t2 = threading.Thread(target=srv2.serve_forever, daemon=True)
                t2.start()
                try:
                    c2 = BridgeClient("aftereffects", srv2.server_port)
                    self.assertTrue(c2.health()["outcome_unknown"])
                    self.assertEqual(c2.call("session_info", {})["error"]["code"], "busy")
                    cleared = c2.clear_unknown(job["id"])
                    self.assertTrue(cleared["success"])
                    self.assertTrue(cleared["cleared"])
                    self.assertFalse(c2.health()["busy"])
                    # Late result returns stale=True.
                    self.assertEqual(srv2.broker.result(job["id"], {"success": True}), {"success": True, "stale": True})
                finally:
                    srv2.shutdown()
                    srv2.server_close()
                    t2.join()

    def test_broken_pipe_in_reply_and_options_does_not_crash(self):
        with patch.object(BridgeHandler, "end_headers", side_effect=BrokenPipeError("gone")):
            # Raw HTTP calls won't receive headers; server handler must exit cleanly without crashing.
            for req in (
                f"GET /health HTTP/1.0\r\nHost: 127.0.0.1:{self.port}\r\nAuthorization: Bearer {self.token}\r\n\r\n",
                f"OPTIONS /call HTTP/1.0\r\nHost: 127.0.0.1:{self.port}\r\nOrigin: null\r\n\r\n",
                f"GET /health HTTP/1.0\r\nHost: 127.0.0.1:{self.port}\r\n\r\n",
            ):
                with socket.create_connection(("127.0.0.1", self.port), timeout=2) as sock:
                    sock.sendall(req.encode())
                    sock.recv(1024)
        self.assertEqual(self.request("GET", "/health")[0], 200)


class CLITests(unittest.TestCase):
    def test_cli_arg_errors_and_bind_failure(self):
        with self.assertRaises(SystemExit) as bad_app:
            bridge_main(["--app", "unknown"])
        self.assertEqual(bad_app.exception.code, 2)
        with self.assertRaises(SystemExit) as bad_job_id:
            bridge_main(["--app", "aftereffects", "--job-id", "a" * 32])
        self.assertEqual(bad_job_id.exception.code, 2)

        token = "t" * 48
        srv = BridgeServer("aftereffects", 0, token)
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                with patch.object(bridge_mod, "ROOT", root):
                    load_token("aftereffects", create=True)
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr):
                        rc = bridge_main(["--app", "aftereffects", "--port", str(srv.server_port)])
                    self.assertEqual(rc, 2)
                    self.assertNotIn(token, stderr.getvalue())
        finally:
            srv.server_close()

    def test_cli_start_and_keyboard_interrupt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stdout = io.StringIO()
            with patch.object(bridge_mod, "ROOT", root), patch.object(BridgeServer, "serve_forever", side_effect=KeyboardInterrupt), contextlib.redirect_stdout(stdout):
                rc = bridge_main(["--app", "aftereffects", "--port", "0"])
            self.assertEqual(rc, 0)
            tok = (root / ".runtime" / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            self.assertIn("aftereffects bridge listening on 127.0.0.1:", stdout.getvalue())
            self.assertNotIn(tok, stdout.getvalue())

    def test_cli_clear_unknown_online_and_offline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(bridge_mod, "ROOT", root):
                # Missing token -> exit 2.
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(bridge_main(["--app", "aftereffects", "--clear-unknown"]), 2)

                load_token("aftereffects", create=True)
                state_path = root / ".runtime" / "aftereffects-state.json"
                job_id = "c" * 32
                state_path.write_text(
                    json.dumps({
                        "app": "aftereffects",
                        "pending": {"id": job_id, "operation": "session_info", "args": {}, "expires_at": 10},
                        "receipts": {"d" * 32: {"success": True}},
                    }),
                    encoding="utf-8",
                )

                # Non-ConnectionRefusedError (e.g. unauthorized) must NOT clear offline state.
                with patch("core.client.BridgeClient.clear_unknown", return_value={"success": False, "error": {"code": "unauthorized", "message": "no"}}), contextlib.redirect_stdout(io.StringIO()):
                    rc = bridge_main(["--app", "aftereffects", "--clear-unknown"])
                self.assertEqual(rc, 1)
                self.assertIsNotNone(json.loads(state_path.read_text(encoding="utf-8"))["pending"])

                # Offline recovery when bridge port refuses connections.
                with socket.socket() as unused:
                    unused.bind(("127.0.0.1", 0))
                    closed_port = unused.getsockname()[1]
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    rc = bridge_main(["--app", "aftereffects", "--port", str(closed_port), "--clear-unknown", "--job-id", job_id])
                self.assertEqual(rc, 0)
                out = json.loads(stdout.getvalue())
                self.assertTrue(out["cleared"])
                disk = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertIsNone(disk["pending"])
                self.assertIn("d" * 32, disk["receipts"])

                # Online recovery via authenticated /clear-unknown.
                state_path.write_text(
                    json.dumps({
                        "app": "aftereffects",
                        "pending": {"id": job_id, "operation": "session_info", "args": {}, "expires_at": 10},
                        "receipts": {},
                    }),
                    encoding="utf-8",
                )
                srv = BridgeServer("aftereffects", 0)
                thread = threading.Thread(target=srv.serve_forever, daemon=True)
                thread.start()
                try:
                    stdout2 = io.StringIO()
                    with contextlib.redirect_stdout(stdout2):
                        rc2 = bridge_main(["--app", "aftereffects", "--port", str(srv.server_port), "--clear-unknown"])
                    self.assertEqual(rc2, 0)
                    self.assertTrue(json.loads(stdout2.getvalue())["cleared"])
                    self.assertFalse(srv.broker.health()["busy"])
                finally:
                    srv.shutdown()
                    srv.server_close()
                    thread.join()


class HardeningTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows msvcrt.locking cross-process test")
    def test_cross_process_lock_wait_and_deadline_timeout(self):
        import msvcrt

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / ".runtime"
            runtime.mkdir(parents=True, exist_ok=True)
            state_path = runtime / "aftereffects-state.json"
            lock_path = runtime / "aftereffects-state.lock"
            job_id = "a" * 32
            state_path.write_text(
                json.dumps({"app": "aftereffects", "pending": {"id": job_id, "operation": "session_info", "args": {}, "expires_at": 10}, "receipts": {}}),
                encoding="utf-8",
            )

            # 1. Wait-and-succeed: child holds offset 0 for ~0.35s then releases.
            hold_and_release = (
                "import msvcrt, os, sys, time; "
                "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR); "
                "os.lseek(fd, 0, os.SEEK_SET); "
                "msvcrt.locking(fd, msvcrt.LK_NBLCK, 1); "
                "print('LOCKED', flush=True); "
                "time.sleep(0.35); "
                "os.lseek(fd, 0, os.SEEK_SET); "
                "msvcrt.locking(fd, msvcrt.LK_UNLCK, 1); "
                "os.close(fd)"
            )
            with subprocess.Popen(
                [sys.executable, "-c", hold_and_release, str(lock_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as proc:
                try:
                    self.assertEqual(proc.stdout.readline().strip(), "LOCKED")
                    t0 = time.monotonic()
                    broker = Broker("aftereffects", state_path, lock_timeout=2.0)
                    elapsed = time.monotonic() - t0
                    self.assertGreaterEqual(elapsed, 0.25)
                    self.assertEqual(broker.active["id"], job_id)
                    proc.wait(timeout=5)
                    self.assertEqual(proc.returncode, 0)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)

            # 2. Bounded deadline timeout: child holds lock indefinitely -> must fail fast without infinite loop.
            hold_forever = (
                "import msvcrt, os, sys, time; "
                "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR); "
                "os.lseek(fd, 0, os.SEEK_SET); "
                "msvcrt.locking(fd, msvcrt.LK_NBLCK, 1); "
                "print('LOCKED', flush=True); "
                "time.sleep(10)"
            )
            with subprocess.Popen(
                [sys.executable, "-c", hold_forever, str(lock_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as proc2:
                try:
                    self.assertEqual(proc2.stdout.readline().strip(), "LOCKED")
                    t0 = time.monotonic()
                    with self.assertRaises(TimeoutError):
                        Broker("aftereffects", state_path, lock_timeout=0.2)
                    elapsed = time.monotonic() - t0
                    self.assertGreaterEqual(elapsed, 0.15)
                    self.assertLess(elapsed, 1.5)
                finally:
                    if proc2.poll() is None:
                        proc2.kill()
                        proc2.wait(timeout=5)
            # Ensure lock is genuinely released after child termination.
            recovered = Broker("aftereffects", state_path, lock_timeout=1.0)
            self.assertEqual(recovered.active["id"], job_id)

    def test_multi_port_bridge_server_exclusivity_and_rollback(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(bridge_mod, "ROOT", root):
                state_path = root / ".runtime" / "aftereffects-state.json"
                srv1 = BridgeServer("aftereffects", 0, lock_timeout=0.15)
                try:
                    # Second BridgeServer on a different ephemeral port for the same app/state must fail fast.
                    t0 = time.monotonic()
                    with self.assertRaises(TimeoutError):
                        BridgeServer("aftereffects", 0, lock_timeout=0.15)
                    self.assertLess(time.monotonic() - t0, 1.5)

                    # Standalone offline clear_unknown must fail closed while BridgeServer holds offset 1.
                    srv1.broker.persist({"id": "b" * 32, "operation": "session_info", "args": {}, "expires_at": 10})
                    blocked = Broker("aftereffects", state_path, lock_timeout=0.15).clear_unknown()
                    self.assertFalse(blocked["success"])
                    self.assertEqual(blocked["error"]["code"], "state_write_failed")
                    self.assertTrue(blocked["outcome_unknown"])
                    self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["pending"]["id"], "b" * 32)
                finally:
                    srv1.server_close()

                # Rollback on socket bind failure must release offset 1 lock.
                occupier = BridgeServer("aftereffects", 0, "z" * 48)
                try:
                    with self.assertRaises(OSError):
                        BridgeServer("aftereffects", occupier.server_port, lock_timeout=0.15)
                finally:
                    occupier.server_close()

                # Once released, a new BridgeServer starts cleanly and restores disk state.
                srv2 = BridgeServer("aftereffects", 0, lock_timeout=0.5)
                try:
                    self.assertTrue(srv2.broker.health()["outcome_unknown"])
                    self.assertEqual(srv2.broker.active["id"], "b" * 32)
                finally:
                    srv2.server_close()

    def test_concurrent_offline_clear_unknown_subprocesses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / ".runtime"
            runtime.mkdir(parents=True, exist_ok=True)
            with patch.object(bridge_mod, "ROOT", root):
                load_token("aftereffects", create=True)
            state_path = runtime / "aftereffects-state.json"
            job_id = "c" * 32
            receipt_id = "d" * 32
            state_path.write_text(
                json.dumps(
                    {
                        "app": "aftereffects",
                        "pending": {"id": job_id, "operation": "session_info", "args": {}, "expires_at": 10},
                        "receipts": {receipt_id: {"success": True}},
                    }
                ),
                encoding="utf-8",
            )
            with socket.socket() as unused1, socket.socket() as unused2:
                unused1.bind(("127.0.0.1", 0))
                unused2.bind(("127.0.0.1", 0))
                closed_port1 = unused1.getsockname()[1]
                closed_port2 = unused2.getsockname()[1]

            worker_code = (
                "from pathlib import Path; import sys; "
                "import core.bridge as b; "
                "b.ROOT = Path(sys.argv[1]); "
                "raise SystemExit(b.main(['--app', 'aftereffects', '--port', sys.argv[2], '--clear-unknown']))"
            )
            p1 = subprocess.Popen(
                [sys.executable, "-c", worker_code, str(root), str(closed_port1)],
                cwd=str(Path(__file__).resolve().parent.parent),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            p2 = subprocess.Popen(
                [sys.executable, "-c", worker_code, str(root), str(closed_port2)],
                cwd=str(Path(__file__).resolve().parent.parent),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            out1, err1 = p1.communicate(timeout=10)
            out2, err2 = p2.communicate(timeout=10)
            self.assertEqual(p1.returncode, 0, msg=err1)
            self.assertEqual(p2.returncode, 0, msg=err2)
            res1 = json.loads(out1)
            res2 = json.loads(out2)
            self.assertTrue(res1["success"])
            self.assertTrue(res2["success"])
            self.assertEqual(sorted([res1["cleared"], res2["cleared"]]), [False, True])
            decoded = decode_state(state_path.read_text(encoding="utf-8"), "aftereffects")
            self.assertIsNone(decoded["pending"])
            self.assertEqual(decoded["receipts"], {receipt_id: {"success": True}})

    def test_atomic_unique_temp_persist_retry_and_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            broker = Broker("aftereffects", state_path)
            initial = {"id": "a" * 32, "operation": "session_info", "args": {}, "expires_at": 10}
            broker.persist(initial)
            original_text = state_path.read_text(encoding="utf-8")

            # 1. Unique temp filename (not fixed .tmp) + PermissionError retry succeeds.
            seen_sources = []
            real_replace = os.replace
            attempts = {"count": 0}

            def flaky_replace(src, dst):
                if Path(dst) == state_path:
                    seen_sources.append(Path(src).name)
                    attempts["count"] += 1
                    if attempts["count"] <= 2:
                        raise PermissionError(13, "transient AV lock")
                return real_replace(src, dst)

            updated = {"id": "b" * 32, "operation": "session_info", "args": {}, "expires_at": 20}
            with patch("core.bridge.os.replace", side_effect=flaky_replace):
                broker.persist(updated)

            self.assertEqual(len(seen_sources), 3)
            self.assertTrue(all(name != "state.tmp" and name.startswith("state.json.") and name.endswith(".tmp") for name in seen_sources))
            self.assertEqual(decode_state(state_path.read_text(encoding="utf-8"), "aftereffects")["pending"]["id"], "b" * 32)
            self.assertEqual(list(Path(directory).glob("*.tmp")), [])

            # 2. Retry exhaustion cleans up unique temp file and preserves original state.json.
            broker.persist(initial)
            with patch("core.bridge._REPLACE_RETRY_TIMEOUT", 0.05), patch("core.bridge.os.replace", side_effect=PermissionError(13, "locked")):
                with self.assertRaises(PermissionError):
                    broker.persist(updated)
            self.assertEqual(state_path.read_text(encoding="utf-8"), original_text)
            self.assertEqual(list(Path(directory).glob("*.tmp")), [])

            # 3. fsync OSError cleans up unique temp file and preserves original state.json.
            with patch("core.bridge.os.fsync", side_effect=OSError("fsync fail")):
                with self.assertRaises(OSError):
                    broker.persist(updated)
            self.assertEqual(state_path.read_text(encoding="utf-8"), original_text)
            self.assertEqual(list(Path(directory).glob("*.tmp")), [])

    def test_audit_log_schema_sanitization_rotation_and_non_fatal_errors(self):
        token_sentinel = "SECRET_BEARER_TOKEN_SENTINEL_" + ("x" * 24)
        arg_sentinel = "SECRET_ARG_SENTINEL_COMP"
        result_sentinel = "SECRET_RESULT_SENTINEL_OUT"

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / ".runtime"
            runtime.mkdir(parents=True, exist_ok=True)
            state_path = runtime / "aftereffects-state.json"
            stale_id = "e" * 32
            state_path.write_text(
                json.dumps(
                    {
                        "app": "aftereffects",
                        "pending": {"id": stale_id, "operation": "session_info", "args": {"secret": arg_sentinel}, "expires_at": 10},
                        "receipts": {},
                    }
                ),
                encoding="utf-8",
            )

            with patch.object(bridge_mod, "ROOT", root):
                srv = BridgeServer(
                    "aftereffects",
                    0,
                    token_sentinel,
                    state_path=state_path,
                    validate_fn=lambda op, args: args,
                )
                thread = threading.Thread(target=srv.serve_forever, daemon=True)
                thread.start()
                try:
                    def http_req(method, path, body=None, auth=token_sentinel):
                        conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=2)
                        headers = {"Authorization": f"Bearer {auth}", "Content-Type": "application/json"}
                        conn.request(method, path, body=body, headers=headers)
                        resp = conn.getresponse()
                        data = json.loads(resp.read())
                        conn.close()
                        return resp.status, data

                    # startup_recovery + clear_unknown (cleared) + /health & empty /next (must NOT be audited).
                    self.assertEqual(http_req("GET", "/health")[0], 200)
                    self.assertEqual(http_req("GET", "/next")[1], {"job": None})
                    self.assertTrue(http_req("POST", "/clear-unknown", json.dumps({"job_id": stale_id}))[1]["cleared"])
                    self.assertFalse(http_req("POST", "/clear-unknown", "{}")[1]["cleared"])
                    http_req("POST", "/clear-unknown", json.dumps({"job_id": "BAD\nINJECTED_SECRET"}))

                    # Validation error (invalid timeout) + normal call -> job_claimed -> job_result -> call_completed.
                    http_req("POST", "/call", json.dumps({"operation": "session_info", "args": {"secret": arg_sentinel}, "timeout": 301}))
                    http_req("GET", "/next")
                    res_holder = []
                    t = threading.Thread(
                        target=lambda: res_holder.append(
                            http_req("POST", "/call", json.dumps({"operation": "create_comp", "args": {"secret_arg": arg_sentinel}, "timeout": 2}))
                        )
                    )
                    t.start()
                    job = None
                    deadline = time.monotonic() + 2
                    while not job and time.monotonic() < deadline:
                        job = http_req("GET", "/next")[1]["job"]
                    self.assertIsNotNone(job)
                    # Duplicate busy call rejection.
                    busy_resp = http_req("POST", "/call", json.dumps({"operation": "session_info", "args": {}, "timeout": 1}))[1]
                    self.assertEqual(busy_resp["error"]["code"], "busy")
                    http_req("POST", "/result", json.dumps({"id": job["id"], "result": {"success": True, "secret_output": result_sentinel}}))
                    t.join(2)
                    self.assertEqual(res_holder[0][1]["secret_output"], result_sentinel)

                    # Conflicting result + unknown_job + stale result.
                    http_req("POST", "/result", json.dumps({"id": job["id"], "result": {"success": False}}))
                    http_req("POST", "/result", json.dumps({"id": "f" * 32, "result": {"success": True}}))
                    http_req("POST", "/result", json.dumps({"id": stale_id, "result": {"success": True, "secret_output": result_sentinel}}))

                    # Claimed timeout -> outcome_unknown.
                    t2 = threading.Thread(
                        target=lambda: http_req("POST", "/call", json.dumps({"operation": "session_info", "args": {"k": arg_sentinel}, "timeout": 0.03}))
                    )
                    t2.start()
                    job2 = None
                    deadline2 = time.monotonic() + 2
                    while not job2 and time.monotonic() < deadline2:
                        job2 = http_req("GET", "/next")[1]["job"]
                    t2.join(2)
                    self.assertIsNotNone(job2)
                    srv.broker.clear_unknown(job2["id"])

                    # state_write_failed in next().
                    srv.broker.next()
                    t3 = threading.Thread(target=lambda: srv.broker.call("session_info", {}, 0.05))
                    t3.start()
                    deadline3 = time.monotonic() + 1
                    while time.monotonic() < deadline3:
                        with srv.broker.condition:
                            if srv.broker.active:
                                break
                        time.sleep(0.002)
                    with patch.object(srv.broker, "persist", side_effect=OSError("disk full")):
                        self.assertEqual(srv.broker.next()["error"]["code"], "state_write_failed")
                    t3.join(2)
                finally:
                    srv.shutdown()
                    srv.server_close()
                    thread.join()

            audit_path = runtime / "aftereffects-audit.jsonl"
            self.assertTrue(audit_path.exists())
            raw_audit = audit_path.read_text(encoding="utf-8")
            for forbidden in ("Authorization", "Bearer", token_sentinel, arg_sentinel, result_sentinel, "INJECTED_SECRET"):
                self.assertNotIn(forbidden, raw_audit)

            lines = [json.loads(line) for line in raw_audit.splitlines() if line.strip()]
            expected_keys = {"ts", "event", "job_id", "operation", "status", "duration_ms", "outcome_unknown"}
            events = set()
            for entry in lines:
                self.assertEqual(set(entry.keys()), expected_keys)
                datetime.fromisoformat(entry["ts"].replace("Z", "+00:00"))
                self.assertIsInstance(entry["outcome_unknown"], bool)
                if entry["duration_ms"] is not None:
                    self.assertIsInstance(entry["duration_ms"], int)
                    self.assertGreaterEqual(entry["duration_ms"], 0)
                events.add(entry["event"])
            self.assertTrue(
                {
                    "startup_recovery",
                    "clear_unknown",
                    "call_rejected",
                    "call_enqueued",
                    "job_claimed",
                    "job_result",
                    "call_completed",
                    "job_result_rejected",
                    "job_stale_result",
                    "call_timeout",
                    "state_write_failed",
                }
                <= events
            )
            self.assertNotIn("health", events)
            self.assertNotIn("next_poll", events)

            # Bounded rotation test with small max_audit_bytes.
            rot_dir = root / "rot"
            rot_dir.mkdir(parents=True, exist_ok=True)
            rot_state = rot_dir / "aftereffects-state.json"
            rot_broker = Broker("aftereffects", rot_state, max_audit_bytes=450)
            for _ in range(30):
                rot_broker.call("session_info", {}, timeout=301)
            rot_audit = rot_dir / "aftereffects-audit.jsonl"
            rot_1 = rot_dir / "aftereffects-audit.jsonl.1"
            rot_2 = rot_dir / "aftereffects-audit.jsonl.2"
            rot_3 = rot_dir / "aftereffects-audit.jsonl.3"
            self.assertTrue(rot_audit.exists())
            self.assertLessEqual(rot_audit.stat().st_size, 450)
            self.assertTrue(rot_1.exists())
            self.assertTrue(rot_2.exists())
            self.assertFalse(rot_3.exists())
            for f in (rot_audit, rot_1, rot_2):
                for line in f.read_text(encoding="utf-8").splitlines():
                    self.assertEqual(set(json.loads(line).keys()), expected_keys)

            # Non-fatal audit OSError must not fail broker operations.
            with patch.object(Path, "open", side_effect=PermissionError(13, "audit blocked")):
                rot_broker._audit("call_rejected", status="validation_error")
            rot_broker.next()
            with patch.object(bridge_mod, "_state_lock", side_effect=OSError("audit lock blocked")):
                self.assertEqual(rot_broker.call("session_info", {}, timeout=301)["error"]["code"], "validation_error")

    def test_core_modules_are_pure_stdlib(self):
        core_dir = Path(__file__).resolve().parent
        targets = [
            core_dir / "bridge.py",
            core_dir / "client.py",
            core_dir / "media_verify.py",
            core_dir / "__init__.py",
            core_dir / "test_bridge.py",
        ]
        for path in targets:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertNotEqual(top, "fcntl", msg=f"Forbidden fcntl import in {path}")
                        if top != "core":
                            self.assertIn(top, sys.stdlib_module_names, msg=f"Non-stdlib import {top} in {path}")
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        continue
                    top = (node.module or "").split(".", 1)[0]
                    self.assertNotEqual(top, "fcntl", msg=f"Forbidden fcntl import in {path}")
                    # Allow function-local optional pydantic check inside test_optional_pydantic_schemas.
                    if top == "pydantic" and path.name == "test_bridge.py":
                        continue
                    if top and top != "core":
                        self.assertIn(top, sys.stdlib_module_names, msg=f"Non-stdlib import {top} in {path}")


class LongRenderLeaseTests(unittest.TestCase):
    def test_long_render_submit_heartbeat_status_and_result(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "aftereffects-state.json"
            broker = Broker("aftereffects", state_path)
            broker.next()

            sub = broker.submit("session_info", {}, lease_seconds=0.12, max_lease=2.0, claim_timeout=1.0)
            self.assertTrue(sub["success"])
            job_id = sub["job_id"]
            self.assertEqual(sub["status"], "queued")

            # While queued, heartbeat returns not_claimed without breaking state, and /status reports queued.
            pre_hb = broker.heartbeat(job_id)
            self.assertFalse(pre_hb["success"])
            self.assertEqual(pre_hb["error"]["code"], "not_claimed")
            self.assertFalse(pre_hb["outcome_unknown"])
            st_q = broker.status(job_id)
            self.assertEqual(st_q["status"], "queued")
            self.assertFalse(st_q["done"])

            # Claim via /next -> state.json pending remains strictly 4 keys, returned job includes lease_seconds.
            nxt = broker.next()
            job = nxt["job"]
            self.assertIsNotNone(job)
            self.assertEqual(job["id"], job_id)
            self.assertEqual(job["lease_seconds"], 0.12)
            disk = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(set(disk["pending"].keys()), {"id", "operation", "args", "expires_at"})

            # Renew lease past initial 0.12s window and simulate >10s since last /next poll.
            with broker.condition:
                broker.last_poll = time.monotonic() - 15
            for _ in range(4):
                time.sleep(0.06)
                hb = broker.heartbeat(job_id)
                self.assertTrue(hb["success"])
                self.assertTrue(hb["extended"])
                self.assertGreater(hb["deadline_remaining"], 0.0)
            st_r = broker.status(job_id)
            self.assertEqual(st_r["status"], "running")
            self.assertFalse(st_r["done"])
            self.assertEqual(st_r["heartbeat_count"], 4)
            h = broker.health()
            self.assertTrue(h["plugin_connected"])
            self.assertEqual(h["active_operation"], "session_info")
            self.assertEqual(h["heartbeat_count"], 4)
            self.assertIsNotNone(h["deadline_remaining"])
            self.assertIsNotNone(h["max_remaining"])
            st_summary = broker.status()
            self.assertEqual(st_summary["status"], "running")
            self.assertEqual(st_summary["active_job_id"], job_id)

            # Deliver result -> /status returns completed + exact result, /health becomes idle.
            final_res = {"success": True, "data": {"rendered": True}}
            self.assertEqual(broker.result(job_id, final_res), {"success": True})
            st_done = broker.status(job_id)
            self.assertEqual(st_done["status"], "completed")
            self.assertTrue(st_done["done"])
            self.assertFalse(st_done["outcome_unknown"])
            self.assertEqual(st_done["result"], final_res)
            # Late heartbeat after completion returns already_completed.
            post_hb = broker.heartbeat(job_id)
            self.assertEqual(post_hb["error"]["code"], "already_completed")
            self.assertFalse(post_hb["outcome_unknown"])
            h_idle = broker.health()
            self.assertFalse(h_idle["busy"])
            self.assertIsNone(h_idle["active_operation"])
            self.assertIsNone(h_idle["heartbeat_count"])

    def test_heartbeat_lease_expiry_fails_closed_and_late_result_reconciles(self):
        broker = Broker("aftereffects")
        broker.next()
        sub = broker.submit("session_info", {}, lease_seconds=0.06, max_lease=2.0, claim_timeout=1.0)
        job_id = sub["job_id"]
        self.assertIsNotNone(broker.next()["job"])

        time.sleep(0.10)
        # Expiry reaped on /health and /status -> fail closed outcome_unknown=True.
        h = broker.health()
        self.assertTrue(h["outcome_unknown"])
        self.assertFalse(h["job_active"])
        st = broker.status(job_id)
        self.assertEqual(st["status"], "outcome_unknown")
        self.assertTrue(st["done"])
        self.assertTrue(st["outcome_unknown"])

        # Late heartbeat MUST fail closed and never clear unknown.
        late_hb = broker.heartbeat(job_id)
        self.assertFalse(late_hb["success"])
        self.assertEqual(late_hb["error"]["code"], "timeout")
        self.assertTrue(late_hb["outcome_unknown"])
        self.assertTrue(broker.health()["outcome_unknown"])

        # Late /result resolves outcome_unknown cleanly.
        self.assertEqual(broker.result(job_id, {"success": True, "late": 1}), {"success": True})
        self.assertFalse(broker.health()["busy"])
        self.assertEqual(broker.status(job_id)["status"], "completed")

        # Also verify clear_unknown -> status='cleared' -> stale /result reconciliation.
        broker.next()
        sub2 = broker.submit("session_info", {}, lease_seconds=0.05, max_lease=2.0, claim_timeout=1.0)
        job_id2 = sub2["job_id"]
        self.assertIsNotNone(broker.next()["job"])
        time.sleep(0.08)
        cleared = broker.clear_unknown(job_id2)
        self.assertTrue(cleared["cleared"])
        st_cleared = broker.status(job_id2)
        self.assertEqual(st_cleared["status"], "cleared")
        self.assertTrue(st_cleared["done"])
        self.assertTrue(st_cleared["outcome_unknown"])
        self.assertEqual(broker.result(job_id2, {"success": True, "late": 2}), {"success": True, "stale": True})
        self.assertEqual(broker.status(job_id2)["status"], "completed")

    def test_heartbeat_capped_by_max_lease(self):
        broker = Broker("premiere")
        broker.next()
        sub = broker.submit("session_info", {}, lease_seconds=0.15, max_lease=0.22, claim_timeout=1.0)
        job_id = sub["job_id"]
        self.assertIsNotNone(broker.next()["job"])

        time.sleep(0.11)
        hb1 = broker.heartbeat(job_id)
        self.assertTrue(hb1["success"])
        self.assertTrue(hb1["extended"])
        self.assertLessEqual(hb1["max_remaining"], 0.22)
        self.assertAlmostEqual(hb1["deadline_remaining"], hb1["max_remaining"], delta=0.01)

        # Already pinned to max_deadline -> subsequent heartbeat reports extended=False.
        hb2 = broker.heartbeat(job_id)
        self.assertTrue(hb2["success"])
        self.assertFalse(hb2["extended"])

        # Once max_lease elapses without /result, broker fails closed into outcome_unknown=True.
        time.sleep(0.15)
        st = broker.status(job_id)
        self.assertEqual(st["status"], "outcome_unknown")
        self.assertTrue(st["outcome_unknown"])

    def test_submit_unclaimed_expiry_not_dispatched(self):
        broker = Broker("aftereffects")
        broker.next()
        sub = broker.submit("session_info", {}, lease_seconds=0.5, max_lease=2.0, claim_timeout=0.05)
        job_id = sub["job_id"]
        time.sleep(0.08)

        # /next must reap and return job=None.
        self.assertIsNone(broker.next()["job"])
        self.assertFalse(broker.health()["busy"])
        st = broker.status(job_id)
        self.assertEqual(st["status"], "unclaimed_timeout")
        self.assertTrue(st["done"])
        self.assertFalse(st["outcome_unknown"])
        self.assertEqual(st["result"]["error"]["code"], "timeout")

    def test_submit_heartbeat_validation_cors_and_audit_sanitization(self):
        token_sentinel = "SECRET_LONG_RENDER_TOKEN_" + ("x" * 24)
        arg_sentinel = "C:/secret/comp_name.mov"
        result_sentinel = "SECRET_RENDER_OUTPUT_BYTES"

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runtime = root / ".runtime"
            runtime.mkdir(parents=True, exist_ok=True)
            with patch.object(bridge_mod, "ROOT", root):
                srv = BridgeServer(
                    "aftereffects",
                    0,
                    token_sentinel,
                    state_path=runtime / "aftereffects-state.json",
                    validate_fn=lambda op, args: args,
                )
                thread = threading.Thread(target=srv.serve_forever, daemon=True)
                thread.start()
                try:
                    def http_req(method, path, body=None, headers=None):
                        conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=2)
                        hdrs = {"Authorization": f"Bearer {token_sentinel}", "Content-Type": "application/json"}
                        hdrs.update(headers or {})
                        conn.request(method, path, body=body, headers=hdrs)
                        resp = conn.getresponse()
                        raw = resp.read()
                        conn.close()
                        return resp.status, dict(resp.getheaders()), json.loads(raw) if raw else None

                    # Sync /call timeout=301 MUST stay rejected.
                    self.assertEqual(
                        http_req("POST", "/call", json.dumps({"operation": "session_info", "args": {}, "timeout": 301}))[2]["error"]["code"],
                        "validation_error",
                    )

                    # CORS preflight: allow /submit, /heartbeat, /status; keep /clear-unknown 404.
                    for ep in ("/submit", "/heartbeat", "/status", "/status?job_id=" + ("a" * 32)):
                        st_opt, hdrs_opt, _ = http_req(
                            "OPTIONS",
                            ep,
                            headers={"Origin": "null", "Authorization": "", "Access-Control-Request-Headers": "authorization,content-type"},
                        )
                        self.assertEqual(st_opt, 204, ep)
                        self.assertEqual(hdrs_opt.get("Access-Control-Allow-Origin"), "null")
                    self.assertEqual(
                        http_req("OPTIONS", "/clear-unknown", headers={"Origin": "null", "Authorization": ""})[0],
                        404,
                    )

                    # HTTP 400 validation errors on bad /submit, /heartbeat, /status query params.
                    self.assertEqual(http_req("POST", "/submit", json.dumps({"operation": "session_info", "args": {}, "unknown": 1}))[0], 400)
                    self.assertEqual(http_req("POST", "/heartbeat", json.dumps({"id": "a" * 32, "extra": 1}))[0], 400)
                    self.assertEqual(http_req("GET", "/status?unknown=1")[0], 400)
                    self.assertEqual(http_req("GET", "/status?job_id=")[0], 400)
                    self.assertEqual(http_req("GET", "/status?job_id=a&job_id=b")[0], 400)

                    # Broker-level validation bounds on /submit and /heartbeat.
                    self.assertEqual(http_req("GET", "/next")[0], 200)
                    self.assertEqual(
                        http_req("POST", "/submit", json.dumps({"operation": "session_info", "args": {}, "lease_seconds": 301}))[2]["error"]["code"],
                        "validation_error",
                    )
                    self.assertEqual(
                        http_req("POST", "/submit", json.dumps({"operation": "session_info", "args": {}, "lease_seconds": 10, "max_lease": 5}))[2]["error"]["code"],
                        "validation_error",
                    )
                    self.assertEqual(
                        http_req("POST", "/submit", json.dumps({"operation": "session_info", "args": {}, "max_lease": 14401}))[2]["error"]["code"],
                        "validation_error",
                    )
                    self.assertEqual(
                        http_req("POST", "/heartbeat", json.dumps({"id": "a" * 32, "extend_seconds": 301}))[2]["error"]["code"],
                        "validation_error",
                    )

                    # Full lifecycle via HTTP + sanitized audit verification.
                    sub_status, _, sub_body = http_req(
                        "POST",
                        "/submit",
                        json.dumps({
                            "operation": "render_comp",
                            "args": {"secret_path": arg_sentinel},
                            "lease_seconds": 0.2,
                            "max_lease": 5.0,
                            "claim_timeout": 2.0,
                        }),
                    )
                    self.assertEqual(sub_status, 200)
                    job_id = sub_body["job_id"]
                    nxt_job = http_req("GET", "/next")[2]["job"]
                    self.assertEqual(nxt_job["id"], job_id)
                    hb_status, _, hb_body = http_req("POST", "/heartbeat", json.dumps({"id": job_id}))
                    self.assertEqual(hb_status, 200)
                    self.assertTrue(hb_body["success"])
                    st_status, _, st_body = http_req("GET", f"/status?job_id={job_id}")
                    self.assertEqual(st_status, 200)
                    self.assertEqual(st_body["status"], "running")
                    res_status, _, res_body = http_req(
                        "POST",
                        "/result",
                        json.dumps({"id": job_id, "result": {"success": True, "secret_res": result_sentinel}}),
                    )
                    self.assertEqual(res_status, 200)
                    self.assertTrue(res_body["success"])
                finally:
                    srv.shutdown()
                    srv.server_close()
                    thread.join()

            audit_path = runtime / "aftereffects-audit.jsonl"
            raw_audit = audit_path.read_text(encoding="utf-8")
            for forbidden in ("Authorization", "Bearer", token_sentinel, arg_sentinel, result_sentinel):
                self.assertNotIn(forbidden, raw_audit)
            entries = [json.loads(line) for line in raw_audit.splitlines() if line.strip()]
            events = set()
            for entry in entries:
                self.assertEqual(set(entry.keys()), set(AUDIT_KEYS))
                events.add(entry["event"])
            self.assertTrue({"job_submitted", "job_claimed", "job_heartbeat", "job_result"} <= events)
            self.assertNotIn("status", events)

    def test_submit_broker_restart_recovers_as_outcome_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "aftereffects-state.json"
            b1 = Broker("aftereffects", state_path)
            b1.next()
            sub = b1.submit("session_info", {}, lease_seconds=5.0, max_lease=60.0)
            job_id = sub["job_id"]
            self.assertIsNotNone(b1.next()["job"])

            b2 = Broker("aftereffects", state_path)
            self.assertTrue(b2.health()["outcome_unknown"])
            self.assertEqual(b2.status(job_id)["status"], "outcome_unknown")
            self.assertEqual(b2.heartbeat(job_id)["error"]["code"], "timeout")
            self.assertTrue(b2.heartbeat(job_id)["outcome_unknown"])


if __name__ == "__main__":
    unittest.main()
