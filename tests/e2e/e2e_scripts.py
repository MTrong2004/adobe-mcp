"""Opaque-box E2E tests for scripts/, CLI operations, smoke checks, and docs (F6.1-F6.3, Tiers 1-3)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

from tests.e2e.helpers.bridge_harness import (
    BackupRuntime,
    MockPanelWorker,
    exclusive_port_hold,
    is_port_free,
    start_bridge_subprocess,
)
from tests.e2e.helpers.cli_harness import isolated_cli_env, run_cli, run_script, start_cli_process
from tests.e2e.helpers.mcp_stdio import mcp_session, run_mcp_session

ROOT = Path(__file__).resolve().parents[2]
RUNTIME_DIR = ROOT / ".runtime"


def _stage_synthetic_repo(
    base: Path,
    *,
    include_core: bool = True,
    include_ae_py: bool = True,
    include_ps_py: bool = True,
    include_pr_py: bool = True,
    include_pr_protocol: bool = True,
    include_smoke: bool = True,
    node_apps: tuple[str, ...] = ("aftereffects", "premiere", "photoshop"),
    fail_core_unit: bool = False,
    check_uv_env_in: tuple[str, ...] = (),
) -> Path:
    repo = base / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "run_tests.py", repo / "scripts" / "run_tests.py")

    (repo / "tests" / "test_basic.py").write_text(
        "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(1+1, 2)\n",
        encoding="utf-8",
    )
    # Poison files inside tests/e2e/ (without __init__.py) that MUST NEVER be run by run_tests.py
    (repo / "tests" / "e2e").mkdir()
    (repo / "tests" / "e2e" / "e2e_poison.py").write_text(
        "raise AssertionError('tests/e2e/e2e_poison.py must never execute')\n",
        encoding="utf-8",
    )
    (repo / "tests" / "e2e" / "test_poison.py").write_text(
        "raise AssertionError('tests/e2e/test_poison.py must never execute')\n",
        encoding="utf-8",
    )

    def _write_py_suite(folder: Path, app_tag: str, fail: bool = False) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        lines = [
            "import os, sys, unittest",
            "class SuiteTest(unittest.TestCase):",
        ]
        if fail:
            lines.append("    def test_fail(self): self.fail('intentional failure')")
        else:
            lines.append("    def test_pass(self): self.assertTrue(True)")
        if app_tag in check_uv_env_in:
            lines.extend(
                [
                    "    def test_uv_isolation(self):",
                    "        import importlib.metadata",
                    "        self.assertNotEqual(sys.prefix, sys.base_prefix, 'must run inside uv venv')",
                    "        self.assertEqual(importlib.metadata.version('mcp'), '1.30.0')",
                ]
            )
            if app_tag == "photoshop":
                lines.append("        self.assertEqual(importlib.metadata.version('comtypes'), '1.5.0')")
        (folder / "test_suite.py").write_text("\n".join(lines) + "\n", encoding="utf-8")

    if include_core:
        _write_py_suite(repo / "core", "core", fail=fail_core_unit)
    if include_ae_py:
        _write_py_suite(repo / "aftereffects" / "tests", "aftereffects")
    if include_ps_py:
        _write_py_suite(repo / "photoshop", "photoshop")
    if include_pr_py:
        _write_py_suite(repo / "premiere" / "tests", "premiere")

    if include_pr_protocol:
        (repo / "premiere").mkdir(parents=True, exist_ok=True)
        (repo / "premiere" / "test_server.py").write_text(
            "import sys\nprint('PREMIERE_PROTOCOL_RAN')\n",
            encoding="utf-8",
        )
    if include_smoke:
        (repo / "scripts" / "mcp_smoke.py").write_text(
            "print('MCP_SMOKE_RAN')\n",
            encoding="utf-8",
        )

    for app in node_apps:
        (repo / app).mkdir(parents=True, exist_ok=True)
        ext = "test.cjs" if app == "aftereffects" else "test.js"
        (repo / app / f"sample.{ext}").write_text(
            "const test = require('node:test');\nconst assert = require('node:assert/strict');\ntest('ok', () => assert.equal(1, 1));\n",
            encoding="utf-8",
        )
    return repo


class TestTier1_F6_1_RunTests(unittest.TestCase):
    TIER = 1
    FEATURES = ("F6.1",)

    def test_f6_1_t1_skip_protocol_skips_protocol_and_smoke(self) -> None:
        with isolated_cli_env() as dirs:
            repo = _stage_synthetic_repo(dirs.root)
            res = run_cli([sys.executable, str(repo / "scripts" / "run_tests.py"), "--skip-protocol"], cwd=repo, env_dirs=dirs)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("PASS aggregate", res.stdout)
            self.assertNotIn("PREMIERE_PROTOCOL_RAN", res.stdout)
            self.assertNotIn("MCP_SMOKE_RAN", res.stdout)

    def test_f6_1_t1_full_mode_runs_protocol_and_smoke_via_uv(self) -> None:
        with isolated_cli_env() as dirs:
            repo = _stage_synthetic_repo(dirs.root)
            res = run_cli([sys.executable, str(repo / "scripts" / "run_tests.py")], cwd=repo, env_dirs=dirs, timeout=90.0)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("PREMIERE_PROTOCOL_RAN", res.stdout)
            self.assertIn("MCP_SMOKE_RAN", res.stdout)

    def test_f6_1_t1_tests_e2e_never_executed(self) -> None:
        with isolated_cli_env() as dirs:
            repo = _stage_synthetic_repo(dirs.root)
            res = run_cli([sys.executable, str(repo / "scripts" / "run_tests.py"), "--skip-protocol"], cwd=repo, env_dirs=dirs)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_f6_1_t1_node_discovers_both_js_and_cjs_suites(self) -> None:
        with isolated_cli_env() as dirs:
            repo = _stage_synthetic_repo(dirs.root)
            res = run_cli([sys.executable, str(repo / "scripts" / "run_tests.py"), "--skip-protocol"], cwd=repo, env_dirs=dirs)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("sample.test.cjs", res.stdout)
            self.assertIn("sample.test.js", res.stdout)

    def test_f6_1_t1_python_suites_run_in_isolated_uv_venv(self) -> None:
        base_py = getattr(sys, "_base_executable", sys.executable)
        with isolated_cli_env() as dirs:
            repo = _stage_synthetic_repo(
                dirs.root,
                check_uv_env_in=("core", "aftereffects", "photoshop", "premiere"),
            )
            res = run_cli([base_py, str(repo / "scripts" / "run_tests.py"), "--skip-protocol"], cwd=repo, env_dirs=dirs, timeout=90.0)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_f6_1_t1_premiere_tests_unittest_suite_discovered_and_run(self) -> None:
        with isolated_cli_env() as dirs:
            repo = _stage_synthetic_repo(dirs.root)
            marker = repo / "premiere" / "tests" / "test_marker.py"
            marker.write_text(
                "import unittest\nclass M(unittest.TestCase):\n    def test_m(self): print('PREMIERE_UNIT_RAN', flush=True)\n",
                encoding="utf-8",
            )
            res = run_cli([sys.executable, str(repo / "scripts" / "run_tests.py"), "--skip-protocol"], cwd=repo, env_dirs=dirs, timeout=90.0)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("PREMIERE_UNIT_RAN", res.stdout)


class TestTier2_F6_1_RunTests(unittest.TestCase):
    TIER = 2
    FEATURES = ("F6.1",)

    def test_f6_1_t2_missing_core_suite_fails(self) -> None:
        with isolated_cli_env() as dirs:
            repo = _stage_synthetic_repo(dirs.root, include_core=False)
            res = run_cli([sys.executable, str(repo / "scripts" / "run_tests.py"), "--skip-protocol"], cwd=repo, env_dirs=dirs)
            self.assertEqual(res.returncode, 1)
            self.assertIn("core", res.stderr)

    def test_f6_1_t2_missing_premiere_node_suite_fails(self) -> None:
        with isolated_cli_env() as dirs:
            repo = _stage_synthetic_repo(dirs.root, node_apps=("aftereffects", "photoshop"))
            res = run_cli([sys.executable, str(repo / "scripts" / "run_tests.py"), "--skip-protocol"], cwd=repo, env_dirs=dirs)
            self.assertEqual(res.returncode, 1)
            self.assertIn("premiere", res.stderr)

    def test_f6_1_t2_missing_ae_and_ps_suites_fail(self) -> None:
        with isolated_cli_env() as dirs:
            repo_ae = _stage_synthetic_repo(dirs.root / "a", include_ae_py=False)
            res_ae = run_cli([sys.executable, str(repo_ae / "scripts" / "run_tests.py"), "--skip-protocol"], cwd=repo_ae, env_dirs=dirs)
            self.assertEqual(res_ae.returncode, 1)

            repo_ps = _stage_synthetic_repo(dirs.root / "b", include_ps_py=False)
            res_ps = run_cli([sys.executable, str(repo_ps / "scripts" / "run_tests.py"), "--skip-protocol"], cwd=repo_ps, env_dirs=dirs)
            self.assertEqual(res_ps.returncode, 1)

    def test_f6_1_t2_missing_uv_or_node_on_path_exits_nonzero(self) -> None:
        with isolated_cli_env() as dirs:
            repo = _stage_synthetic_repo(dirs.root)
            py_dir = str(Path(sys.executable).parent)
            res = run_cli(
                [sys.executable, str(repo / "scripts" / "run_tests.py")],
                cwd=repo,
                env_dirs=dirs,
                env={"PATH": py_dir},
            )
            self.assertEqual(res.returncode, 1)

    def test_f6_1_t2_failing_unit_test_exits_1_and_continues_remaining_suites(self) -> None:
        with isolated_cli_env() as dirs:
            repo = _stage_synthetic_repo(dirs.root, fail_core_unit=True)
            res = run_cli([sys.executable, str(repo / "scripts" / "run_tests.py"), "--skip-protocol"], cwd=repo, env_dirs=dirs)
            self.assertEqual(res.returncode, 1)
            self.assertIn("FAIL aggregate", res.stdout)
            self.assertIn("sample.test.js", res.stdout)

    def test_f6_1_t2_missing_premiere_tests_fails_and_unicode_repo_path_works(self) -> None:
        with isolated_cli_env(create_unicode_cwd=True) as dirs:
            repo_ok = _stage_synthetic_repo(dirs.cwd)
            res_ok = run_cli([sys.executable, str(repo_ok / "scripts" / "run_tests.py"), "--skip-protocol"], cwd=repo_ok, env_dirs=dirs, timeout=90.0)
            self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)

            repo_no_pr = _stage_synthetic_repo(dirs.root / "no_pr", include_pr_py=False)
            res_fail = run_cli([sys.executable, str(repo_no_pr / "scripts" / "run_tests.py"), "--skip-protocol"], cwd=repo_no_pr, env_dirs=dirs)
            self.assertEqual(res_fail.returncode, 1)


class TestTier1_F6_2_AdobeCli(unittest.TestCase):
    TIER = 1
    FEATURES = ("F6.2",)

    def test_f6_2_t1_config_runs_from_unicode_cwd_all_apps(self) -> None:
        with isolated_cli_env(create_unicode_cwd=True) as dirs:
            res = run_script("scripts/adobe.py", ["config"], env_dirs=dirs)
            self.assertEqual(res.returncode, 0, res.stderr)
            servers = res.json_stdout()["mcpServers"]
            self.assertEqual(set(servers), {"adobe-aftereffects", "adobe-premiere", "adobe-photoshop"})
            for app in ("aftereffects", "premiere", "photoshop"):
                self.assertEqual(servers[f"adobe-{app}"]["args"][-1], str(ROOT / app / "server.py"))

    def test_f6_2_t1_config_filters_selected_apps(self) -> None:
        with isolated_cli_env() as dirs:
            res = run_script("scripts/adobe.py", ["config", "--app", "photoshop", "--app", "premiere"], env_dirs=dirs)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(set(res.json_stdout()["mcpServers"]), {"adobe-photoshop", "adobe-premiere"})

    def test_f6_2_t1_doctor_json_reports_capabilities_manifests_without_leaking_tokens(self) -> None:
        with BackupRuntime(), isolated_cli_env() as dirs:
            res = run_script("scripts/adobe.py", ["doctor", "--json"], env_dirs=dirs)
            self.assertEqual(res.returncode, 0, res.stderr)
            report = res.json_stdout()
            self.assertIn("capabilities", report)
            self.assertIn("manifests", report)
            self.assertTrue(all(report["manifests"][a]["valid"] for a in ("aftereffects", "premiere", "photoshop")))
            for app in ("aftereffects", "premiere", "photoshop"):
                tok = RUNTIME_DIR / f"{app}-token.txt"
                if tok.is_file():
                    secret = tok.read_text(encoding="utf-8").strip()
                    if secret:
                        self.assertNotIn(secret, res.stdout)

    def test_f6_2_t1_doctor_discovers_host_afterfx_photoshop_premiere(self) -> None:
        with BackupRuntime(), isolated_cli_env() as dirs:
            res = run_script("scripts/adobe.py", ["doctor", "--json"], env_dirs=dirs)
            self.assertEqual(res.returncode, 0, res.stderr)
            adobe_str = json.dumps(res.json_stdout()["adobe"])
            self.assertIn("AfterFX.exe", adobe_str)
            self.assertIn("Photoshop.exe", adobe_str)
            self.assertIn("Adobe Premiere Pro.exe", adobe_str)

    def test_f6_2_t1_doctor_and_bridge_support_photoshop_8766(self) -> None:
        self.assertTrue(is_port_free(8766), "Expected port 8766 to be free before test")
        with BackupRuntime("photoshop"), isolated_cli_env() as dirs:
            res1 = run_script("scripts/adobe.py", ["doctor", "--json"], env_dirs=dirs)
            self.assertEqual(res1.returncode, 0, res1.stderr)
            ps_bridge = res1.json_stdout()["bridges"].get("photoshop")
            self.assertIsNotNone(ps_bridge, "doctor --json must include bridges.photoshop")
            self.assertEqual(ps_bridge["port"], 8766)
            self.assertFalse(ps_bridge["reachable"])

            with start_cli_process("scripts/adobe.py", ["bridge", "--app", "photoshop"], env_dirs=dirs, port_to_wait=8766):
                res2 = run_script("scripts/adobe.py", ["doctor", "--json"], env_dirs=dirs)
                self.assertEqual(res2.returncode, 0, res2.stderr)
                self.assertTrue(res2.json_stdout()["bridges"]["photoshop"]["reachable"])

    def test_f6_2_t1_install_ae_panel_copies_files_and_prints_correct_menu(self) -> None:
        with isolated_cli_env() as dirs:
            res = run_script("scripts/adobe.py", ["install-ae-panel"], env_dirs=dirs)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("After Effects MCP", res.stdout)
            self.assertNotIn("Extensions > Adobe MCP", res.stdout)
            target = dirs.appdata / "Adobe" / "CEP" / "extensions" / "com.adobemcp.aftereffects"
            self.assertTrue((target / "CSXS" / "manifest.xml").is_file())

    def test_f6_2_t1_doctor_reports_ae_cep_sync_and_csxs_player_debug_mode(self) -> None:
        with BackupRuntime(), isolated_cli_env() as dirs:
            r_uninstalled = run_script("scripts/adobe.py", ["doctor", "--json"], env_dirs=dirs)
            self.assertEqual(r_uninstalled.returncode, 0, r_uninstalled.stderr)
            s1 = json.dumps(r_uninstalled.json_stdout())

            inst = run_script("scripts/adobe.py", ["install-ae-panel", "--enable-debug"], env_dirs=dirs)
            self.assertEqual(inst.returncode, 0, inst.stderr)
            r_synced = run_script("scripts/adobe.py", ["doctor", "--json"], env_dirs=dirs)
            self.assertEqual(r_synced.returncode, 0, r_synced.stderr)
            s2 = json.dumps(r_synced.json_stdout())
            self.assertNotEqual(s1, s2)
            self.assertRegex(s2, r"(?i)CSXS\.12|PlayerDebugMode")


class TestTier2_F6_2_AdobeCli(unittest.TestCase):
    TIER = 2
    FEATURES = ("F6.2",)

    def test_f6_2_t2_install_ae_refuses_overwrite_then_backs_up_with_force(self) -> None:
        with isolated_cli_env() as dirs:
            r1 = run_script("scripts/adobe.py", ["install-ae-panel"], env_dirs=dirs)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            r_dup = run_script("scripts/adobe.py", ["install-ae-panel"], env_dirs=dirs)
            self.assertEqual(r_dup.returncode, 2)
            r_force = run_script("scripts/adobe.py", ["install-ae-panel", "--force"], env_dirs=dirs)
            self.assertEqual(r_force.returncode, 0, r_force.stderr)
            ext_parent = dirs.appdata / "Adobe" / "CEP" / "extensions"
            self.assertEqual(len(list(ext_parent.glob("com.adobemcp.aftereffects.backup-*"))), 1)

    def test_f6_2_t2_install_ae_rejects_missing_appdata_and_ntfs_junction(self) -> None:
        with isolated_cli_env(include_appdata=False) as dirs_no:
            r_no = run_script("scripts/adobe.py", ["install-ae-panel"], env_dirs=dirs_no)
            self.assertEqual(r_no.returncode, 2)

        with isolated_cli_env() as dirs:
            ext_parent = dirs.appdata / "Adobe" / "CEP" / "extensions"
            ext_parent.mkdir(parents=True, exist_ok=True)
            real_target = dirs.root / "outside_target"
            real_target.mkdir()
            junc = ext_parent / "com.adobemcp.aftereffects"
            mk = subprocess.run(["cmd", "/c", "mklink", "/J", str(junc), str(real_target)], capture_output=True)
            self.assertEqual(mk.returncode, 0, mk.stderr)
            r_junc = run_script("scripts/adobe.py", ["install-ae-panel", "--force"], env_dirs=dirs)
            self.assertEqual(r_junc.returncode, 2)

    def test_f6_2_t2_install_ae_without_enable_debug_performs_zero_registry_writes(self) -> None:
        with isolated_cli_env() as dirs:
            res = run_script("scripts/adobe.py", ["install-ae-panel"], env_dirs=dirs)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(dirs.read_winreg()["writes"], [])

    def test_f6_2_t2_windows_case_altered_appdata_handled_cleanly(self) -> None:
        with isolated_cli_env() as dirs:
            altered = str(dirs.appdata).upper()
            r1 = run_script("scripts/adobe.py", ["install-ae-panel"], env_dirs=dirs, env={"APPDATA": altered})
            self.assertEqual(r1.returncode, 0, r1.stderr)
            r2 = run_script("scripts/adobe.py", ["doctor", "--json"], env_dirs=dirs, env={"APPDATA": altered})
            self.assertEqual(r2.returncode, 0, r2.stderr)

    def test_f6_2_t2_doctor_discovers_from_sandboxed_registry_install_location(self) -> None:
        with BackupRuntime(), isolated_cli_env() as dirs:
            fake_ae = dirs.root / "CustomAdobe" / "After Effects 2028" / "Support Files"
            fake_ps = dirs.root / "CustomAdobe" / "Photoshop 2028"
            fake_pr = dirs.root / "CustomAdobe" / "Adobe Premiere Pro 2028"
            fake_ae.mkdir(parents=True)
            fake_ps.mkdir(parents=True)
            fake_pr.mkdir(parents=True)
            (fake_ae / "AfterFX.exe").write_bytes(b"MZ")
            (fake_ps / "Photoshop.exe").write_bytes(b"MZ")
            (fake_pr / "Adobe Premiere Pro.exe").write_bytes(b"MZ")

            reg = {
                "HKLM": {
                    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\FakeAE": {
                        "DisplayName": "Adobe After Effects 2028",
                        "DisplayVersion": "28.0",
                        "InstallLocation": str(fake_ae.parent).upper(),
                    },
                    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\FakePS": {
                        "DisplayName": "Adobe Photoshop 2028",
                        "DisplayVersion": "29.0",
                        "InstallLocation": str(fake_ps).lower(),
                    },
                    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\FakePR": {
                        "DisplayName": "Adobe Premiere Pro 2028",
                        "DisplayVersion": "28.0",
                        "InstallLocation": str(fake_pr),
                    },
                },
                "HKCU": {},
            }
            with isolated_cli_env(registry_state=reg) as reg_dirs:
                res = run_script("scripts/adobe.py", ["doctor", "--json"], env_dirs=reg_dirs)
                self.assertEqual(res.returncode, 0, res.stderr)
                txt = res.stdout.replace("\\\\", "\\").lower()
                self.assertIn(str(fake_ae / "AfterFX.exe").lower(), txt)
                self.assertIn(str(fake_ps / "Photoshop.exe").lower(), txt)
                self.assertIn(str(fake_pr / "Adobe Premiere Pro.exe").lower(), txt)

    def test_f6_2_t2_doctor_corrupt_token_and_bad_cli_args(self) -> None:
        with BackupRuntime("aftereffects"), isolated_cli_env() as dirs:
            RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            (RUNTIME_DIR / "aftereffects-token.txt").write_text("SECRET_SHORT", encoding="utf-8")
            res = run_script("scripts/adobe.py", ["doctor", "--json"], env_dirs=dirs)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertNotIn("SECRET_SHORT", res.stdout)
            self.assertEqual(res.json_stdout()["bridges"]["aftereffects"]["error_code"], "disconnected")

        bad_cmd = run_script("scripts/adobe.py", ["bridge", "--app", "illustrator"])
        self.assertEqual(bad_cmd.returncode, 2)

    def test_f6_2_t2_bridge_exits_nonzero_when_port_already_bound(self) -> None:
        self.assertTrue(is_port_free(8767), "Expected port 8767 to be free before test")
        with BackupRuntime("aftereffects"), exclusive_port_hold(8767):
            res = run_script("scripts/adobe.py", ["bridge", "--app", "aftereffects"])
            self.assertNotEqual(res.returncode, 0)


class TestTier1_F6_3_SmokeAndDocs(unittest.TestCase):
    TIER = 1
    FEATURES = ("F6.3",)

    def test_f6_3_t1_mcp_smoke_photoshop_lists_tools_without_com(self) -> None:
        res = run_script("scripts/mcp_smoke.py", ["--app", "photoshop"], use_uv=True, timeout=90.0)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PASS photoshop", res.stdout)

    def test_f6_3_t1_mcp_smoke_ae_and_premiere_assert_disconnected(self) -> None:
        self.assertTrue(is_port_free(8767))
        self.assertTrue(is_port_free(8768))
        res = run_script("scripts/mcp_smoke.py", ["--app", "aftereffects", "--app", "premiere"], use_uv=True, timeout=90.0)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PASS aftereffects", res.stdout)
        self.assertIn("PASS premiere", res.stdout)

    def test_f6_3_t1_mcp_smoke_ae_live_connected_passes_without_secret_leak(self) -> None:
        self.assertTrue(is_port_free(8767))
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=8767):
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            with MockPanelWorker(8767, token, handler=lambda j: {"success": True, "project": "SECRET_PROJ_NO_LEAK"}):
                res = run_script("scripts/mcp_smoke.py", ["--app", "aftereffects", "--live"], use_uv=True, timeout=90.0)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("PASS aftereffects", res.stdout)
                self.assertNotIn("SECRET_PROJ_NO_LEAK", res.stdout + res.stderr)
                self.assertNotIn(token, res.stdout + res.stderr)

    def test_f6_3_t1_plugin_manifests_valid_and_match_ports(self) -> None:
        ae_xml = ET.parse(ROOT / "aftereffects" / "cep" / "CSXS" / "manifest.xml").getroot()
        self.assertEqual(ae_xml.attrib.get("ExtensionBundleId"), "com.adobemcp.aftereffects")
        self.assertEqual(ae_xml.attrib.get("ExtensionBundleName"), "After Effects MCP")
        pr_json = json.loads((ROOT / "premiere" / "uxp-plugin" / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn("http://127.0.0.1:8768", pr_json["requiredPermissions"]["network"]["domains"])
        ps_json = json.loads((ROOT / "photoshop" / "uxp-plugin" / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn("http://127.0.0.1:8766", ps_json["requiredPermissions"]["network"]["domains"])

    def test_f6_3_t1_docs_aligned_with_current_ports_menu_and_discovery(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        deploy = (ROOT / "docs" / "DEPLOYMENT.md").read_text(encoding="utf-8")
        testing = (ROOT / "docs" / "TESTING.md").read_text(encoding="utf-8")
        self.assertIn("8766", readme)
        self.assertNotIn("After Effects` (AE chưa được `doctor`", readme)
        self.assertIn("After Effects MCP", deploy)
        self.assertNotIn("panel Adobe MCP", deploy)
        self.assertIn("premiere/tests", testing)


class TestTier2_F6_3_SmokeAndDocs(unittest.TestCase):
    TIER = 2
    FEATURES = ("F6.3",)

    def test_f6_3_t2_mcp_smoke_live_without_app_fails_argparse(self) -> None:
        res = run_script("scripts/mcp_smoke.py", ["--live"], use_uv=True)
        self.assertEqual(res.returncode, 2)

    def test_f6_3_t2_mcp_smoke_premiere_live_when_disconnected_fails_safely(self) -> None:
        self.assertTrue(is_port_free(8768))
        res = run_script("scripts/mcp_smoke.py", ["--app", "premiere", "--live"], use_uv=True, timeout=90.0)
        self.assertEqual(res.returncode, 1)
        self.assertIn("LIVE FAIL premiere", res.stderr)

    def test_f6_3_t2_mcp_smoke_sanitizes_host_error_messages(self) -> None:
        self.assertTrue(is_port_free(8767))
        with BackupRuntime("aftereffects"), start_bridge_subprocess("aftereffects", port=8767):
            token = (RUNTIME_DIR / "aftereffects-token.txt").read_text(encoding="utf-8").strip()
            with MockPanelWorker(
                8767,
                token,
                handler=lambda j: {"success": False, "error": {"code": "host_error", "message": "SENSITIVE_INTERNAL_TRACE"}},
            ):
                res = run_script("scripts/mcp_smoke.py", ["--app", "aftereffects", "--live"], use_uv=True, timeout=90.0)
                self.assertEqual(res.returncode, 1)
                self.assertNotIn("SENSITIVE_INTERNAL_TRACE", res.stdout + res.stderr)

    def test_f6_3_t2_mcp_smoke_rejects_unknown_app(self) -> None:
        res = run_script("scripts/mcp_smoke.py", ["--app", "illustrator"], use_uv=True)
        self.assertEqual(res.returncode, 2)

    def test_f6_3_t2_mcp_smoke_non_live_fails_when_bridge_connected(self) -> None:
        self.assertTrue(is_port_free(8768))
        with BackupRuntime("premiere"), start_bridge_subprocess("premiere", port=8768):
            token = (RUNTIME_DIR / "premiere-token.txt").read_text(encoding="utf-8").strip()
            with MockPanelWorker(8768, token):
                res = run_script("scripts/mcp_smoke.py", ["--app", "premiere"], use_uv=True, timeout=90.0)
                self.assertEqual(res.returncode, 1)
                self.assertIn("FAIL:", res.stderr)
                self.assertNotIn(token, res.stdout + res.stderr)


class TestTier3_F6_Pairwise(unittest.TestCase):
    TIER = 3
    FEATURES = ("F6.1", "F6.2", "F6.3")

    def test_f6_t3_pair_config_output_launches_real_mcp_stdio(self) -> None:
        res = run_script("scripts/adobe.py", ["config", "--app", "aftereffects"])
        self.assertEqual(res.returncode, 0, res.stderr)
        cfg = res.json_stdout()["mcpServers"]["adobe-aftereffects"]

        async def _probe():
            async with mcp_session(ROOT / "aftereffects" / "server.py", command=cfg["command"], args=cfg["args"]) as h:
                tools = await h.list_tools()
                return set(tools)

        tool_names = run_mcp_session(_probe)
        self.assertIn("aftereffects_session_info", tool_names)

    def test_f6_t3_pair_adobe_test_delegates_to_run_tests(self) -> None:
        with isolated_cli_env() as dirs:
            repo = _stage_synthetic_repo(dirs.root)
            shutil.copy2(ROOT / "scripts" / "adobe.py", repo / "scripts" / "adobe.py")
            res = run_cli([sys.executable, str(repo / "scripts" / "adobe.py"), "test", "--skip-protocol"], cwd=repo, env_dirs=dirs, timeout=60.0)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("aggregate", res.stdout)

    def test_f6_t3_pair_install_ae_doctor_sync_and_ps_bridge_8766(self) -> None:
        self.assertTrue(is_port_free(8766))
        with BackupRuntime("photoshop"), isolated_cli_env() as dirs:
            inst = run_script("scripts/adobe.py", ["install-ae-panel", "--enable-debug"], env_dirs=dirs)
            self.assertEqual(inst.returncode, 0, inst.stderr)
            try:
                proc = start_cli_process("scripts/adobe.py", ["bridge", "--app", "photoshop"], env_dirs=dirs, port_to_wait=8766)
                with proc:
                    doc = run_script("scripts/adobe.py", ["doctor", "--json"], env_dirs=dirs)
                    self.assertEqual(doc.returncode, 0, doc.stderr)
                    report = doc.json_stdout()
                    self.assertTrue(report["bridges"]["photoshop"]["reachable"])
                    self.assertRegex(json.dumps(report), r"(?i)CSXS\.12|PlayerDebugMode")
            except (RuntimeError, TimeoutError) as exc:
                self.fail(f"adobe.py bridge --app photoshop failed: {exc}")

    def test_f6_t3_pair_run_tests_full_mode_with_real_smoke(self) -> None:
        with isolated_cli_env() as dirs:
            repo = _stage_synthetic_repo(dirs.root, include_smoke=False)
            shutil.copy2(ROOT / "scripts" / "mcp_smoke.py", repo / "scripts" / "mcp_smoke.py")
            for app_dir in ("aftereffects", "premiere", "photoshop"):
                (repo / app_dir).mkdir(parents=True, exist_ok=True)
                for src in (ROOT / app_dir).glob("*.py"):
                    if not src.name.startswith("test_"):
                        shutil.copy2(src, repo / app_dir / src.name)
            shutil.copy2(ROOT / "photoshop" / "lib.jsx", repo / "photoshop" / "lib.jsx")
            shutil.copytree(ROOT / "core", repo / "core", dirs_exist_ok=True)
            res = run_cli([sys.executable, str(repo / "scripts" / "run_tests.py")], cwd=repo, env_dirs=dirs, timeout=120.0)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("PASS photoshop", res.stdout)
