"""Unit and CLI tests for E2E per-test/tier metrics and baseline diffing."""
from __future__ import annotations

import ast
from collections import Counter
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
RUN_E2E_PATH = ROOT / "tests" / "e2e" / "run_e2e.py"


def _load_run_e2e():
    spec = importlib.util.spec_from_file_location("run_e2e_baseline_mod", RUN_E2E_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


run_e2e = _load_run_e2e()

LEGACY_RUN_JSON_KEYS = frozenset(
    {
        "ok",
        "mode",
        "tests_run",
        "failures",
        "errors",
        "skipped",
        "elapsed_seconds",
        "tiers",
        "features",
        "failed_ids",
        "error_ids",
        "skipped_ids",
    }
)


def _stage_synthetic_repo(base: Path, modules: dict[str, str]) -> Path:
    """Create an isolated <base>/tests/e2e/ tree with a copy of run_e2e.py."""
    e2e_dir = base / "tests" / "e2e"
    e2e_dir.mkdir(parents=True, exist_ok=True)
    runner = e2e_dir / "run_e2e.py"
    shutil.copy2(RUN_E2E_PATH, runner)
    for stem, source in modules.items():
        (e2e_dir / f"{stem}.py").write_text(source, encoding="utf-8")
    return runner


class TestE2ERunnerContractsAndMetrics(unittest.TestCase):
    def test_stdlib_only_imports_and_e2e_discovery_isolation(self):
        for target in (RUN_E2E_PATH, Path(__file__).resolve()):
            with self.subTest(file=target.name):
                tree = ast.parse(target.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            self.assertIn(alias.name.split(".")[0], sys.stdlib_module_names)
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        self.assertIn(node.module.split(".")[0], sys.stdlib_module_names)

        self.assertFalse((ROOT / "tests" / "e2e" / "__init__.py").exists())
        e2e_files = {p.name for p in (ROOT / "tests" / "e2e").glob("e2e_*.py")}
        self.assertNotIn("test_e2e_baseline.py", e2e_files)

    def test_result_collector_handles_all_unittest_outcomes_and_tier_metrics(self):
        class SyntheticOutcomes(unittest.TestCase):
            TIER = 1
            FEATURES = ("F1",)

            def test_pass(self):
                self.assertEqual(1, 1)

            def test_fail(self):
                self.fail("boom")

            def test_error(self):
                raise RuntimeError("kaboom")

            @unittest.skip("skip decorator")
            def test_skip_decorator(self):
                pass

            def test_skip_runtime(self):
                self.skipTest("runtime skip")

            @unittest.expectedFailure
            def test_expected_failure(self):
                self.fail("expected")

            @unittest.expectedFailure
            def test_unexpected_success(self):
                pass

            def test_subtest_failure(self):
                for val in (1, 2):
                    with self.subTest(val=val):
                        if val == 2:
                            self.fail("subtest 2 failed")

            def test_subtest_mixed_error_wins_over_fail(self):
                with self.subTest(step="fail"):
                    self.fail("first fail")
                with self.subTest(step="error"):
                    raise ValueError("then error")

        class Tier2Pass(unittest.TestCase):
            TIER = 2
            FEATURES = ("F2",)

            def test_tier2_ok(self):
                self.assertTrue(True)

        tests: list[unittest.TestCase] = []
        for cls in (SyntheticOutcomes, Tier2Pass):
            for name in unittest.TestLoader().getTestCaseNames(cls):
                tests.append(cls(name))

        discovered = [
            run_e2e.DiscoveredTest(
                test=t,
                test_id=t.id(),
                module_stem="e2e_synth",
                tier=t.TIER,
                features=t.FEATURES,
            )
            for t in tests
        ]
        suite = unittest.TestSuite(tests)
        runner = unittest.TextTestRunner(
            stream=io.StringIO(),
            verbosity=1,
            resultclass=run_e2e._E2ETestResult,
        )
        result = runner.run(suite)
        tier_counts = Counter(item.tier for item in discovered)
        feature_counts = Counter(feat for item in discovered for feat in item.features)
        summary = run_e2e.build_run_summary(discovered, result, 0.123, tier_counts, feature_counts)

        self.assertFalse(summary["ok"])
        self.assertTrue(LEGACY_RUN_JSON_KEYS.issubset(summary.keys()))

        by_method = {entry["id"].rsplit(".", 1)[-1]: entry for entry in summary["tests"]}
        self.assertEqual(by_method["test_pass"]["status"], "pass")
        self.assertEqual(by_method["test_fail"]["status"], "fail")
        self.assertEqual(by_method["test_error"]["status"], "error")
        self.assertEqual(by_method["test_skip_decorator"]["status"], "skip")
        self.assertEqual(by_method["test_skip_runtime"]["status"], "skip")
        self.assertEqual(by_method["test_expected_failure"]["status"], "pass")
        self.assertEqual(by_method["test_unexpected_success"]["status"], "fail")
        self.assertEqual(by_method["test_subtest_failure"]["status"], "fail")
        self.assertEqual(by_method["test_subtest_mixed_error_wins_over_fail"]["status"], "error")
        self.assertEqual(by_method["test_tier2_ok"]["status"], "pass")

        for entry in summary["tests"]:
            self.assertGreaterEqual(entry["elapsed_seconds"], 0.0)
            self.assertIsInstance(entry["elapsed_seconds"], float)

        self.assertEqual(len(summary["unexpected_success_ids"]), 1)
        self.assertTrue(summary["unexpected_success_ids"][0].endswith("test_unexpected_success"))
        self.assertEqual(summary["fixture_errors"], [])

        t1 = summary["tier_metrics"]["1"]
        self.assertEqual(t1["total"], 9)
        self.assertEqual(t1["passed"], 2)  # test_pass + test_expected_failure
        self.assertEqual(t1["failed"], 3)  # test_fail + test_unexpected_success + test_subtest_failure
        self.assertEqual(t1["errors"], 2)  # test_error + test_subtest_mixed_error_wins_over_fail
        self.assertEqual(t1["skipped"], 2)  # decorator + runtime
        self.assertEqual(
            t1["elapsed_seconds"],
            round(sum(e["elapsed_seconds"] for e in summary["tests"] if e["tier"] == 1), 6),
        )

        t2 = summary["tier_metrics"]["2"]
        self.assertEqual(t2["total"], 1)
        self.assertEqual(t2["passed"], 1)
        self.assertEqual(summary["tier_metrics"]["3"]["total"], 0)
        self.assertEqual(summary["tier_metrics"]["4"]["total"], 0)

    def test_setupclass_and_teardownclass_fixture_errors_and_setupclass_skip(self):
        class BadSetupClass(unittest.TestCase):
            TIER = 1
            FEATURES = ("F1",)

            @classmethod
            def setUpClass(cls):
                raise RuntimeError("setUpClass boom")

            def test_never_runs(self):
                pass

        class BadTeardownClass(unittest.TestCase):
            TIER = 2
            FEATURES = ("F2",)

            @classmethod
            def tearDownClass(cls):
                raise RuntimeError("tearDownClass boom")

            def test_runs_ok(self):
                self.assertTrue(True)

        class SkippedSetupClass(unittest.TestCase):
            TIER = 3
            FEATURES = ("F3",)

            @classmethod
            def setUpClass(cls):
                raise unittest.SkipTest("skip whole class")

            def test_skipped_by_class(self):
                pass

        # 1) setUpClass + tearDownClass error case
        err_suite = unittest.TestSuite(
            [BadSetupClass("test_never_runs"), BadTeardownClass("test_runs_ok")]
        )
        discovered_err = [
            run_e2e.DiscoveredTest(
                test=t,
                test_id=t.id(),
                module_stem="e2e_fix",
                tier=t.TIER,
                features=t.FEATURES,
            )
            for t in run_e2e._iter_tests(err_suite)
        ]
        res_err = unittest.TextTestRunner(
            stream=io.StringIO(), resultclass=run_e2e._E2ETestResult
        ).run(err_suite)
        sum_err = run_e2e.build_run_summary(
            discovered_err, res_err, 0.05, Counter({1: 1, 2: 1}), Counter({"F1": 1, "F2": 1})
        )
        self.assertFalse(sum_err["ok"])
        self.assertEqual(len(sum_err["fixture_errors"]), 2)
        self.assertEqual([t["status"] for t in sum_err["tests"]], ["error", "pass"])
        self.assertEqual(sum_err["tests"][0]["elapsed_seconds"], 0.0)

        # 2) setUpClass SkipTest only -> unexecuted test falls back to "skip"
        skip_suite = unittest.TestSuite([SkippedSetupClass("test_skipped_by_class")])
        discovered_skip = [
            run_e2e.DiscoveredTest(
                test=t,
                test_id=t.id(),
                module_stem="e2e_fix_skip",
                tier=t.TIER,
                features=t.FEATURES,
            )
            for t in run_e2e._iter_tests(skip_suite)
        ]
        res_skip = unittest.TextTestRunner(
            stream=io.StringIO(), resultclass=run_e2e._E2ETestResult
        ).run(skip_suite)
        sum_skip = run_e2e.build_run_summary(
            discovered_skip, res_skip, 0.02, Counter({3: 1}), Counter({"F3": 1})
        )
        self.assertFalse(sum_skip["ok"])
        self.assertEqual(len(sum_skip["fixture_errors"]), 1)
        self.assertEqual(sum_skip["fixture_errors"][0]["status"], "skip")
        self.assertEqual(sum_skip["tests"][0]["status"], "skip")
        self.assertEqual(sum_skip["tests"][0]["elapsed_seconds"], 0.0)

    def test_json_output_preserves_legacy_keys_and_adds_metrics_via_cli(self):
        synth = '''
import os
import unittest

class TestTier1_Alpha(unittest.TestCase):
    TIER = 1
    FEATURES = ("F_CORE",)
    def test_ok(self):
        self.assertEqual(2 + 2, 4)

class TestTier2_Beta(unittest.TestCase):
    TIER = 2
    FEATURES = ("F_EXTRA",)
    def test_second(self):
        self.assertTrue(True)
'''
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runner = _stage_synthetic_repo(base, {"e2e_alpha": synth})
            proc = subprocess.run(
                [sys.executable, str(runner), "--json"],
                cwd=base,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(LEGACY_RUN_JSON_KEYS.issubset(payload.keys()))
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["mode"], "run")
            self.assertEqual(payload["tests_run"], 2)
            self.assertEqual(payload["tiers"], {"1": 1, "2": 1, "3": 0, "4": 0})
            self.assertEqual(payload["tier_metrics"]["1"]["passed"], 1)
            self.assertEqual(payload["tier_metrics"]["2"]["passed"], 1)
            self.assertEqual(len(payload["tests"]), 2)
            self.assertEqual(payload["fixture_errors"], [])
            self.assertEqual(payload["unexpected_success_ids"], [])


class TestSaveBaseline(unittest.TestCase):
    def test_save_baseline_nested_parent_and_atomic_write_no_tmp_leftover(self):
        synth = '''
import unittest

class TestTier1_Sample(unittest.TestCase):
    TIER = 1
    FEATURES = ("F1",)
    def test_one(self):
        self.assertEqual(1, 1)
'''
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runner = _stage_synthetic_repo(base, {"e2e_sample": synth})
            baseline_path = base / "nested" / "dir" / "baseline.json"

            # Verify subprocess JSON mode creates parent dirs and leaves no .tmp files
            proc = subprocess.run(
                [sys.executable, str(runner), "--json", "--save-baseline", str(baseline_path)],
                cwd=base,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            stdout_data = json.loads(proc.stdout)
            self.assertTrue(stdout_data["ok"])
            self.assertTrue(baseline_path.is_file())
            self.assertEqual(list(baseline_path.parent.glob("*.tmp")), [])
            saved = json.loads(baseline_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["tests_run"], 1)
            self.assertEqual(len(saved["tests"]), 1)

            # Verify non-JSON mode also saves & overwrites cleanly
            proc_text = subprocess.run(
                [sys.executable, str(runner), "--save-baseline", str(baseline_path)],
                cwd=base,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc_text.returncode, 0, proc_text.stderr)
            self.assertIn("Saved baseline:", proc_text.stdout)

    def test_atomic_write_calls_fsync_replace_and_cleans_temp_on_permission_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sub" / "base.json"
            payload = {"ok": True, "tests": []}

            with patch("os.fsync", wraps=os.fsync) as mock_fsync, patch(
                "os.replace", wraps=os.replace
            ) as mock_replace:
                run_e2e._atomic_write_json(target, payload)
            self.assertEqual(mock_fsync.call_count, 1)
            self.assertEqual(mock_replace.call_count, 1)
            self.assertTrue(target.is_file())
            self.assertEqual(list(target.parent.glob("*.tmp")), [])

            target2 = Path(tmp) / "sub" / "fail.json"
            with patch("os.replace", side_effect=PermissionError("locked")):
                with self.assertRaises(PermissionError):
                    run_e2e._atomic_write_json(target2, payload)
            self.assertFalse(target2.exists())
            self.assertEqual(list(target2.parent.glob("*.tmp")), [])

    def test_save_baseline_error_paths_fail_cleanly_without_traceback(self):
        synth = '''
import unittest

class TestTier1_Sample(unittest.TestCase):
    TIER = 1
    FEATURES = ("F1",)
    def test_one(self):
        self.assertEqual(1, 1)
'''
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runner = _stage_synthetic_repo(base, {"e2e_sample": synth})
            existing_dir = base / "a_dir"
            existing_dir.mkdir()
            regular_file = base / "a_file.txt"
            regular_file.write_text("hi", encoding="utf-8")

            bad_targets = [
                "",
                "   ",
                str(existing_dir),
                str(regular_file / "child.json"),
            ]
            for bad in bad_targets:
                with self.subTest(target=bad):
                    proc = subprocess.run(
                        [sys.executable, str(runner), "--json", "--save-baseline", bad],
                        cwd=base,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                    )
                    self.assertEqual(proc.returncode, 1)
                    self.assertNotIn("Traceback", proc.stderr)
                    data = json.loads(proc.stdout)
                    self.assertFalse(data["ok"])
                    self.assertIn("baseline_error", data)

                    proc_txt = subprocess.run(
                        [sys.executable, str(runner), "--save-baseline", bad],
                        cwd=base,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                    )
                    self.assertEqual(proc_txt.returncode, 1)
                    self.assertIn("ERROR:", proc_txt.stderr)
                    self.assertNotIn("Traceback", proc_txt.stderr)

    def test_save_baseline_write_time_permission_error_sets_ok_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "out.json"
            out_buf = io.StringIO()
            err_buf = io.StringIO()

            class _FakeResult:
                testsRun = 1
                failures: list = []
                errors: list = []
                skipped: list = []
                test_outcomes = {"tests.e2e.e2e_x.TestTier1_X.test_a": "pass"}
                test_durations = {"tests.e2e.e2e_x.TestTier1_X.test_a": 0.001}
                fixture_errors: list = []
                unexpected_success_ids: list = []

                def wasSuccessful(self):
                    return True

            fake_tc = unittest.FunctionTestCase(lambda: None)
            fake_disc = run_e2e.DiscoveredTest(
                test=fake_tc,
                test_id="tests.e2e.e2e_x.TestTier1_X.test_a",
                module_stem="e2e_x",
                tier=1,
                features=("F1",),
            )
            fake_mod = type("M", (), {})()
            with patch.object(run_e2e, "E2E_DIR", base), patch.object(
                Path, "glob", return_value=[base / "e2e_x.py"]
            ), patch.object(run_e2e.importlib, "import_module", return_value=fake_mod), patch.object(
                run_e2e.unittest.TestLoader,
                "loadTestsFromModule",
                return_value=unittest.TestSuite([fake_tc]),
            ), patch.object(
                run_e2e, "_extract_metadata", return_value=(1, ("F1",))
            ), patch.object(
                run_e2e, "_iter_tests", return_value=[fake_tc]
            ), patch.object(
                fake_tc, "id", return_value=fake_disc.test_id
            ), patch.object(
                run_e2e.unittest.TextTestRunner, "run", return_value=_FakeResult()
            ), patch.object(
                run_e2e, "_atomic_write_json", side_effect=PermissionError("denied")
            ), contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                rc = run_e2e.main(["--json", "--save-baseline", str(target)])

            self.assertEqual(rc, 1)
            payload = json.loads(out_buf.getvalue())
            self.assertFalse(payload["ok"])
            self.assertIn("denied", payload["baseline_error"])
            self.assertTrue(LEGACY_RUN_JSON_KEYS.issubset(payload.keys()))


class TestCompareBaseline(unittest.TestCase):
    def test_load_baseline_rejects_all_malformed_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            missing = base / "missing.json"
            directory = base / "dir"
            directory.mkdir()

            with self.assertRaises(run_e2e.BaselineError):
                run_e2e.load_baseline("   ")
            with self.assertRaises(run_e2e.BaselineError):
                run_e2e.load_baseline(missing)
            with self.assertRaises(run_e2e.BaselineError):
                run_e2e.load_baseline(directory)

            bad_payloads = [
                "{not json",
                '{"tests": [], "elapsed_seconds": NaN}',
                '{"tests": [], "elapsed_seconds": Infinity}',
                "[]",
                '"string_root"',
                "{}",
                '{"tests": "not-a-list"}',
                '{"tests": ["not-a-dict"]}',
                '{"tests": [{"status": "pass"}]}',
                '{"tests": [{"id": "  ", "status": "pass"}]}',
                '{"tests": [{"id": "a", "status": "pass"}, {"id": "a", "status": "pass"}]}',
                '{"tests": [{"id": "a", "status": "unknown"}]}',
                '{"tests": [{"id": "a", "status": "pass", "elapsed_seconds": -0.1}]}',
                '{"tests": [{"id": "a", "status": "pass", "elapsed_seconds": true}]}',
                '{"tests": [{"id": "a", "status": "pass", "elapsed_seconds": "1.0"}]}',
                '{"tests": [{"id": "a", "status": "pass", "elapsed_seconds": null}]}',
                '{"tests": [], "tier_metrics": []}',
                '{"tests": [], "tier_metrics": null}',
                '{"tests": [], "tier_metrics": {"1": "bad"}}',
                '{"tests": [], "tier_metrics": {"1": {"elapsed_seconds": -1}}}',
                '{"tests": [], "tier_metrics": {"1": {"total": true}}}',
            ]
            for idx, raw in enumerate(bad_payloads):
                p = base / f"bad_{idx}.json"
                p.write_text(raw, encoding="utf-8")
                with self.subTest(idx=idx, raw=raw):
                    with self.assertRaises(run_e2e.BaselineError):
                        run_e2e.load_baseline(p)

    def test_compare_baseline_regressions_fixed_unchanged_added_removed_and_deltas(self):
        baseline = {
            "elapsed_seconds": 1.5,
            "tests": [
                {"id": "t.reg_fail", "tier": 1, "status": "pass", "elapsed_seconds": 0.4},
                {"id": "t.reg_err", "tier": 1, "status": "pass", "elapsed_seconds": 0.2},
                {"id": "t.reg_skip", "tier": 2, "status": "pass", "elapsed_seconds": 0.3},
                {"id": "t.fixed_fail", "tier": 1, "status": "fail", "elapsed_seconds": 0.1},
                {"id": "t.fixed_skip", "tier": 2, "status": "skip", "elapsed_seconds": 0.1},
                {"id": "t.still_fail", "tier": 3, "status": "fail", "elapsed_seconds": 0.2},
                {"id": "t.removed", "tier": 3, "status": "pass", "elapsed_seconds": 0.2},
            ],
            "tier_metrics": {
                "1": {"total": 3, "passed": 2, "failed": 1, "errors": 0, "skipped": 0, "elapsed_seconds": 0.7},
                "2": {"total": 2, "passed": 1, "failed": 0, "errors": 0, "skipped": 1, "elapsed_seconds": 0.4},
                "3": {"total": 2, "passed": 1, "failed": 1, "errors": 0, "skipped": 0, "elapsed_seconds": 0.4},
                "4": {"total": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0, "elapsed_seconds": 0.0},
            },
        }
        current = {
            "elapsed_seconds": 2.0,
            "tests": [
                {"id": "t.reg_fail", "tier": 1, "status": "fail", "elapsed_seconds": 0.5},
                {"id": "t.reg_err", "tier": 1, "status": "error", "elapsed_seconds": 0.3},
                {"id": "t.reg_skip", "tier": 2, "status": "skip", "elapsed_seconds": 0.3},
                {"id": "t.fixed_fail", "tier": 1, "status": "pass", "elapsed_seconds": 0.1},
                {"id": "t.fixed_skip", "tier": 2, "status": "pass", "elapsed_seconds": 0.2},
                {"id": "t.still_fail", "tier": 3, "status": "fail", "elapsed_seconds": 0.3},
                {"id": "t.added", "tier": 4, "status": "pass", "elapsed_seconds": 0.3},
            ],
            "tier_metrics": {
                "1": {"total": 3, "passed": 1, "failed": 1, "errors": 1, "skipped": 0, "elapsed_seconds": 0.9},
                "2": {"total": 2, "passed": 1, "failed": 0, "errors": 0, "skipped": 1, "elapsed_seconds": 0.5},
                "3": {"total": 1, "passed": 0, "failed": 1, "errors": 0, "skipped": 0, "elapsed_seconds": 0.3},
                "4": {"total": 1, "passed": 1, "failed": 0, "errors": 0, "skipped": 0, "elapsed_seconds": 0.3},
            },
        }
        diff = run_e2e.compute_baseline_diff(baseline, current)
        self.assertTrue(diff["has_regressions"])
        self.assertEqual(
            diff["regressions"],
            [
                {"id": "t.reg_err", "baseline_status": "pass", "current_status": "error"},
                {"id": "t.reg_fail", "baseline_status": "pass", "current_status": "fail"},
                {"id": "t.reg_skip", "baseline_status": "pass", "current_status": "skip"},
            ],
        )
        self.assertEqual(
            diff["fixed"],
            [
                {"id": "t.fixed_fail", "baseline_status": "fail", "current_status": "pass"},
                {"id": "t.fixed_skip", "baseline_status": "skip", "current_status": "pass"},
            ],
        )
        self.assertEqual(diff["added"], ["t.added"])
        self.assertEqual(diff["removed"], ["t.removed"])
        self.assertEqual(diff["elapsed_delta_seconds"], 0.5)
        self.assertEqual(diff["tier_deltas"]["1"]["delta_seconds"], 0.2)
        self.assertEqual(diff["tier_deltas"]["3"]["delta_seconds"], -0.1)
        self.assertEqual(diff["tier_deltas"]["3"]["baseline_total"], 2)
        self.assertEqual(diff["tier_deltas"]["3"]["current_total"], 1)
        self.assertEqual(diff["tier_deltas"]["4"]["delta_seconds"], 0.3)

        # Deriving tier_deltas from baseline["tests"] when tier_metrics is omitted
        baseline_no_tm = {
            "tests": [
                {"id": "t.a", "tier": 1, "status": "pass", "elapsed_seconds": 0.15},
            ]
        }
        current_minimal = {
            "elapsed_seconds": 0.35,
            "tests": [{"id": "t.a", "tier": 1, "status": "pass", "elapsed_seconds": 0.25}],
            "tier_metrics": {
                "1": {"total": 1, "passed": 1, "failed": 0, "errors": 0, "skipped": 0, "elapsed_seconds": 0.25},
                "2": {"total": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0, "elapsed_seconds": 0.0},
                "3": {"total": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0, "elapsed_seconds": 0.0},
                "4": {"total": 0, "passed": 0, "failed": 0, "errors": 0, "skipped": 0, "elapsed_seconds": 0.0},
            },
        }
        diff_no_tm = run_e2e.compute_baseline_diff(baseline_no_tm, current_minimal)
        self.assertIsNone(diff_no_tm["elapsed_delta_seconds"])
        self.assertEqual(diff_no_tm["tier_deltas"]["1"]["baseline_total"], 1)
        self.assertEqual(diff_no_tm["tier_deltas"]["1"]["delta_seconds"], 0.1)

    def test_cli_compare_regression_fix_unchanged_fail_and_non_json_summary(self):
        synth = '''
import os
import unittest

MODE = os.environ.get("SYNTH_MODE", "pass")

class TestTier1_Dynamic(unittest.TestCase):
    TIER = 1
    FEATURES = ("F1",)

    def test_one(self):
        if MODE in ("regress_fail", "unchanged_fail"):
            self.fail("test_one failed")
        elif MODE == "regress_error":
            raise RuntimeError("test_one errored")
        elif MODE == "regress_skip":
            self.skipTest("test_one skipped")

    def test_two(self):
        if MODE == "unchanged_fail":
            self.fail("test_two failed")
'''
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runner = _stage_synthetic_repo(base, {"e2e_dyn": synth})
            baseline_file = base / "baseline.json"

            # 1) Save passing baseline
            env = dict(os.environ, SYNTH_MODE="pass")
            p_save = subprocess.run(
                [sys.executable, str(runner), "--json", "--save-baseline", str(baseline_file)],
                cwd=base,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(p_save.returncode, 0, p_save.stderr)

            # 2) Compare against identical pass -> ok True, exit 0
            p_ok = subprocess.run(
                [sys.executable, str(runner), "--json", "--compare-baseline", str(baseline_file)],
                cwd=base,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(p_ok.returncode, 0, p_ok.stderr)
            d_ok = json.loads(p_ok.stdout)
            self.assertTrue(d_ok["ok"])
            self.assertFalse(d_ok["baseline_diff"]["has_regressions"])

            # 3) Regressions (pass -> fail/error/skip) -> ok False, exit 1
            for mode, expected_cur in (
                ("regress_fail", "fail"),
                ("regress_error", "error"),
                ("regress_skip", "skip"),
            ):
                with self.subTest(mode=mode):
                    p_reg = subprocess.run(
                        [sys.executable, str(runner), "--json", "--compare-baseline", str(baseline_file)],
                        cwd=base,
                        env=dict(os.environ, SYNTH_MODE=mode),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                    )
                    self.assertEqual(p_reg.returncode, 1)
                    d_reg = json.loads(p_reg.stdout)
                    self.assertFalse(d_reg["ok"])
                    self.assertTrue(d_reg["baseline_diff"]["has_regressions"])
                    self.assertEqual(d_reg["baseline_diff"]["regressions"][0]["current_status"], expected_cur)

            # 4) Non-JSON concise diff summary on stdout
            p_txt = subprocess.run(
                [sys.executable, str(runner), "--compare-baseline", str(baseline_file)],
                cwd=base,
                env=dict(os.environ, SYNTH_MODE="regress_fail"),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(p_txt.returncode, 1)
            self.assertIn("Baseline diff:", p_txt.stdout)
            self.assertIn("regressions=1", p_txt.stdout)

            # 5) Unchanged failure (fail -> fail) -> ok False, not in regressions/fixed
            fail_baseline = base / "fail_baseline.json"
            subprocess.run(
                [sys.executable, str(runner), "--json", "--save-baseline", str(fail_baseline)],
                cwd=base,
                env=dict(os.environ, SYNTH_MODE="unchanged_fail"),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            p_unchanged = subprocess.run(
                [sys.executable, str(runner), "--json", "--compare-baseline", str(fail_baseline)],
                cwd=base,
                env=dict(os.environ, SYNTH_MODE="unchanged_fail"),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(p_unchanged.returncode, 1)
            d_unchanged = json.loads(p_unchanged.stdout)
            self.assertFalse(d_unchanged["ok"])
            self.assertFalse(d_unchanged["baseline_diff"]["has_regressions"])
            self.assertEqual(d_unchanged["baseline_diff"]["regressions"], [])
            self.assertEqual(d_unchanged["baseline_diff"]["fixed"], [])

            # 6) Fix (fail -> pass) -> ok True, exit 0, listed in fixed
            p_fix = subprocess.run(
                [sys.executable, str(runner), "--json", "--compare-baseline", str(fail_baseline)],
                cwd=base,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(p_fix.returncode, 0, p_fix.stderr)
            d_fix = json.loads(p_fix.stdout)
            self.assertTrue(d_fix["ok"])
            self.assertEqual(len(d_fix["baseline_diff"]["fixed"]), 2)

            # 7) Missing/bad compare baseline fails pre-flight cleanly
            p_missing = subprocess.run(
                [sys.executable, str(runner), "--json", "--compare-baseline", str(base / "nope.json")],
                cwd=base,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(p_missing.returncode, 1)
            d_missing = json.loads(p_missing.stdout)
            self.assertFalse(d_missing["ok"])
            self.assertIn("baseline_error", d_missing)


class TestBaselineFlagCombinations(unittest.TestCase):
    def test_compare_and_save_same_path_and_invalid_compare_prevents_save(self):
        synth = '''
import os
import unittest

class TestTier1_Combo(unittest.TestCase):
    TIER = 1
    FEATURES = ("F1",)
    def test_a(self):
        if os.environ.get("FAIL_A") == "1":
            self.fail("a failed")
'''
        with tempfile.TemporaryDirectory(prefix="e2e space ") as tmp:
            base = Path(tmp)
            runner = _stage_synthetic_repo(base, {"e2e_combo": synth})
            same_path = base / "shared baseline.json"

            # Save initial failing baseline from CWD with spaces
            p1 = subprocess.run(
                [sys.executable, str(runner), "--json", "--save-baseline", str(same_path)],
                cwd=base,
                env=dict(os.environ, FAIL_A="1"),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(p1.returncode, 1)
            self.assertEqual(json.loads(p1.stdout)["tests"][0]["status"], "fail")

            # Same-path compare + save after fix: diff reports fixed=1, saved file has clean snapshot (no baseline_diff)
            p2 = subprocess.run(
                [
                    sys.executable,
                    str(runner),
                    "--json",
                    "--compare-baseline",
                    str(same_path),
                    "--save-baseline",
                    str(same_path),
                ],
                cwd=base,
                env=dict(os.environ, FAIL_A="0"),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            d2 = json.loads(p2.stdout)
            self.assertTrue(d2["ok"])
            self.assertEqual(len(d2["baseline_diff"]["fixed"]), 1)

            reloaded = json.loads(same_path.read_text(encoding="utf-8"))
            self.assertNotIn("baseline_diff", reloaded)
            self.assertEqual(reloaded["tests"][0]["status"], "pass")

            # Invalid --compare-baseline aborts BEFORE writing --save-baseline
            never_written = base / "should_not_exist.json"
            p_bad = subprocess.run(
                [
                    sys.executable,
                    str(runner),
                    "--json",
                    "--compare-baseline",
                    str(base / "missing.json"),
                    "--save-baseline",
                    str(never_written),
                ],
                cwd=base,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(p_bad.returncode, 1)
            self.assertFalse(never_written.exists())
            self.assertIn("baseline_error", json.loads(p_bad.stdout))

    def test_list_combined_with_baseline_flags_rejected_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runner = _stage_synthetic_repo(
                base,
                {
                    "e2e_ok": (
                        "import unittest\n"
                        "class TestTier1_Ok(unittest.TestCase):\n"
                        "    TIER = 1\n"
                        "    FEATURES = ('F1',)\n"
                        "    def test_ok(self): pass\n"
                    )
                },
            )
            for flag in ("--save-baseline", "--compare-baseline"):
                with self.subTest(flag=flag):
                    p_json = subprocess.run(
                        [sys.executable, str(runner), "--list", "--json", flag, str(base / "b.json")],
                        cwd=base,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                    )
                    self.assertEqual(p_json.returncode, 1)
                    data = json.loads(p_json.stdout)
                    self.assertEqual(data["mode"], "list")
                    self.assertFalse(data["ok"])
                    self.assertIn("baseline_error", data)

                    p_txt = subprocess.run(
                        [sys.executable, str(runner), "--list", flag, str(base / "b.json")],
                        cwd=base,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                    )
                    self.assertEqual(p_txt.returncode, 1)
                    self.assertIn("ERROR:", p_txt.stderr)

    def test_mixed_fixture_skip_and_errors_per_module_and_per_class(self):
        # 1) Multi-module: e2e_a skips via setUpModule, e2e_b raises RuntimeError in test body
        mod_a = '''
import unittest

def setUpModule():
    raise unittest.SkipTest("skip module A")

class TestTier1_ModA(unittest.TestCase):
    TIER = 1
    FEATURES = ("F1",)
    def test_a(self):
        pass
'''
        mod_b = '''
import unittest

class TestTier2_ModB(unittest.TestCase):
    TIER = 2
    FEATURES = ("F2",)
    def test_b(self):
        raise RuntimeError("module B body boom")
'''
        mod_c_err_setup = '''
import unittest

def setUpModule():
    raise RuntimeError("module C setUpModule boom")

class TestTier3_ModC(unittest.TestCase):
    TIER = 3
    FEATURES = ("F3",)
    def test_c(self):
        pass
'''
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runner = _stage_synthetic_repo(
                base,
                {"e2e_a": mod_a, "e2e_b": mod_b, "e2e_c": mod_c_err_setup},
            )
            proc = subprocess.run(
                [sys.executable, str(runner), "--json"],
                cwd=base,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            by_short = {entry["id"].rsplit(".", 1)[-1]: entry for entry in payload["tests"]}
            self.assertEqual(by_short["test_a"]["status"], "skip")
            self.assertEqual(by_short["test_b"]["status"], "error")
            self.assertEqual(by_short["test_c"]["status"], "error")
            self.assertEqual(payload["tier_metrics"]["1"]["skipped"], 1)
            self.assertEqual(payload["tier_metrics"]["1"]["errors"], 0)
            self.assertEqual(payload["tier_metrics"]["2"]["errors"], 1)
            self.assertEqual(payload["tier_metrics"]["3"]["errors"], 1)

        # 2) Same-module: setUpClass SkipTest in one class + setUpClass RuntimeError in another class
        mix_mod = '''
import unittest

class TestTier1_SkipClass(unittest.TestCase):
    TIER = 1
    FEATURES = ("F1",)
    @classmethod
    def setUpClass(cls):
        raise unittest.SkipTest("skip class 1")
    def test_cls_skip(self):
        pass

class TestTier2_ErrClass(unittest.TestCase):
    TIER = 2
    FEATURES = ("F2",)
    @classmethod
    def setUpClass(cls):
        raise RuntimeError("err class 2")
    def test_cls_err(self):
        pass

class TestTier3_PassClass(unittest.TestCase):
    TIER = 3
    FEATURES = ("F3",)
    def test_cls_pass(self):
        self.assertTrue(True)
'''
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runner = _stage_synthetic_repo(base, {"e2e_mix": mix_mod})
            proc = subprocess.run(
                [sys.executable, str(runner), "--json"],
                cwd=base,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            by_short = {entry["id"].rsplit(".", 1)[-1]: entry for entry in payload["tests"]}
            self.assertEqual(by_short["test_cls_skip"]["status"], "skip")
            self.assertEqual(by_short["test_cls_err"]["status"], "error")
            self.assertEqual(by_short["test_cls_pass"]["status"], "pass")
            self.assertEqual(payload["tier_metrics"]["1"]["skipped"], 1)
            self.assertEqual(payload["tier_metrics"]["1"]["errors"], 0)
            self.assertEqual(payload["tier_metrics"]["2"]["errors"], 1)
            self.assertEqual(payload["tier_metrics"]["2"]["skipped"], 0)
            self.assertEqual(payload["tier_metrics"]["3"]["passed"], 1)

    def test_nul_byte_baseline_paths_rejected_with_baseline_error(self):
        bad_nul = "bad\x00path.json"
        with self.assertRaises(run_e2e.BaselineError):
            run_e2e._validate_save_baseline_path(bad_nul)
        with self.assertRaises(run_e2e.BaselineError):
            run_e2e.load_baseline(bad_nul)

        for flag in ("--save-baseline", "--compare-baseline"):
            with self.subTest(flag=flag):
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                    rc = run_e2e.main(["--json", flag, bad_nul])
                self.assertEqual(rc, 1)
                self.assertEqual(err_buf.getvalue(), "")
                payload = json.loads(out_buf.getvalue())
                self.assertFalse(payload["ok"])
                self.assertIn("baseline_error", payload)

    def test_non_json_cp1252_console_handles_unicode_baseline_path(self):
        synth = '''
import unittest

class TestTier1_Ok(unittest.TestCase):
    TIER = 1
    FEATURES = ("F1",)
    def test_ok(self):
        self.assertEqual(1, 1)
'''
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runner = _stage_synthetic_repo(base, {"e2e_ok": synth})
            unicode_path = base / "báo_cáo_mới.json"
            missing_unicode_path = base / "thiếu_báo_cáo.json"
            env = dict(os.environ)
            env.pop("PYTHONUTF8", None)
            env["PYTHONIOENCODING"] = "cp1252"

            p_save = subprocess.run(
                [sys.executable, str(runner), "--save-baseline", str(unicode_path)],
                cwd=base,
                env=env,
                capture_output=True,
                text=True,
                encoding="cp1252",
                errors="replace",
            )
            self.assertEqual(p_save.returncode, 0, p_save.stderr)
            self.assertNotIn("UnicodeEncodeError", p_save.stderr)
            self.assertTrue(unicode_path.is_file())

            p_cmp_missing = subprocess.run(
                [sys.executable, str(runner), "--compare-baseline", str(missing_unicode_path)],
                cwd=base,
                env=env,
                capture_output=True,
                text=True,
                encoding="cp1252",
                errors="replace",
            )
            self.assertEqual(p_cmp_missing.returncode, 1)
            self.assertIn("ERROR:", p_cmp_missing.stderr)
            self.assertNotIn("UnicodeEncodeError", p_cmp_missing.stderr)


if __name__ == "__main__":
    unittest.main()
