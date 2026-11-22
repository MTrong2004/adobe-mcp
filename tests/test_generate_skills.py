"""Pure-stdlib unit tests for scripts/generate_skills.py."""
from __future__ import annotations

import ast
from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
GENERATOR_PATH = ROOT / "scripts" / "generate_skills.py"
TEST_PATH = Path(__file__).resolve()

FORBIDDEN_MODULES = {
    "comtypes",
    "mcp",
    "pydantic",
    "core",
    "photoshop",
    "aftereffects",
    "premiere",
}

SOURCE_RELPATHS = (
    "photoshop/server.py",
    "photoshop/uxp_tools.py",
    "aftereffects/server.py",
    "premiere/server.py",
)


def _load_generator():
    spec = importlib.util.spec_from_file_location("generate_skills_mod", GENERATOR_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _stage_minimal_repo(tmp_root: Path) -> None:
    files = {
        "photoshop/server.py": '''
@mcp.tool()
async def photoshop_ping(label: str = 'Người thật') -> dict:
    """Ping Photoshop COM server."""
    return {"ok": True}
''',
        "photoshop/uxp_tools.py": '''
def register_uxp_tools(mcp) -> None:
    @mcp.tool()
    async def photoshop_uxp_ping(doc_id: int | None = None) -> dict:
        """Ping Photoshop UXP bridge."""
        return {"ok": True}
''',
        "aftereffects/server.py": '''
@mcp.tool()
def aftereffects_ping(steps: int = 1) -> dict:
    """Ping After Effects CEP bridge."""
    return {"ok": True}
''',
        "premiere/server.py": '''
@mcp.tool()
def premiere_ping(redo: bool = False) -> dict:
    """Ping Premiere Pro UXP bridge."""
    return {"ok": True}
''',
    }
    for rel, content in files.items():
        path = tmp_root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content.lstrip("\n"), encoding="utf-8", newline="\n")


class GenerateSkillsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.gen = _load_generator()

    def _run_main(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = self.gen.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_stdlib_only_imports_and_no_forbidden_modules(self) -> None:
        stdlib_names = set(sys.stdlib_module_names) | {"__future__"}
        for py_path in (GENERATOR_PATH, TEST_PATH):
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imported.add(alias.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".")[0])
            self.assertFalse(
                imported & FORBIDDEN_MODULES,
                f"{py_path.name} imported forbidden modules: {imported & FORBIDDEN_MODULES}",
            )
            non_stdlib = imported - stdlib_names
            self.assertEqual(
                non_stdlib,
                set(),
                f"{py_path.name} has non-stdlib imports: {non_stdlib}",
            )

    def test_repo_tool_discovery_counts_and_nested_uxp_tools(self) -> None:
        ps_com = self.gen.scan_tools(ROOT / "photoshop" / "server.py")
        ps_uxp = self.gen.scan_tools(ROOT / "photoshop" / "uxp_tools.py")
        ae_tools = self.gen.scan_tools(ROOT / "aftereffects" / "server.py")
        pr_tools = self.gen.scan_tools(ROOT / "premiere" / "server.py")

        self.assertEqual(len(ps_com), 51)
        self.assertEqual(len(ps_uxp), 21)
        self.assertEqual(len(ae_tools), 20)
        self.assertEqual(len(pr_tools), 18)
        self.assertEqual(len(ps_com) + len(ps_uxp) + len(ae_tools) + len(pr_tools), 110)

        uxp_names = {t.name for t in ps_uxp}
        self.assertIn("photoshop_uxp_status", uxp_names)
        self.assertIn("photoshop_uxp_get_document_info", uxp_names)
        self.assertIn("photoshop_uxp_undo", uxp_names)

        ae_by_name = {t.name: t for t in ae_tools}
        self.assertIn("max_wait_seconds: StrictInt = 300", ae_by_name["aftereffects_render_comp"].signature)

        pr_by_name = {t.name: t for t in pr_tools}
        self.assertIn("max_wait_seconds: StrictInt = 300", pr_by_name["premiere_export_sequence"].signature)

        com_by_name = {t.name: t for t in ps_com}
        self.assertIn("photoshop_execute_jsx", com_by_name)
        self.assertIn("group_name: str = 'Người thật'", com_by_name["photoshop_subject_masks"].signature)

    def test_complex_annotations_defaults_and_docstrings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            _stage_minimal_repo(tmp_root)
            (tmp_root / "aftereffects" / "server.py").write_text(
                '''
@mcp.tool()
def ae_complex(
    pos_only: _NumInt,
    /,
    wait: Annotated[StrictInt, Field(ge=1, le=14400)] = 300,
    meta: Annotated[dict[ShortName, PropertyValue], Field(max_length=64)] | None = None,
    mode: Optional[Literal['a', 'b']] = None,
    ratio: _NumFloat = -1.0,
    num: _NumIntOrFloat = 0,
    *extra: str,
    flag: bool = True,
    **kwargs: Any,
) -> dict:
    """First sentence wraps across
    two lines with extra   spaces before ending... and stays clear.

    Second paragraph should be ignored.
    """
    return {}
'''.lstrip("\n"),
                encoding="utf-8",
                newline="\n",
            )
            (tmp_root / "premiere" / "server.py").write_text(
                '''
@mcp.tool
def pr_long_doc(track: Literal['video', 'audio'], items: list[int] | None = None) -> dict:
    """This intentionally verbose first sentence exceeds one hundred and fifty characters by describing many timeline operations, track options, ripple behaviors, and edge cases in great detail.
    """
    return {}
'''.lstrip("\n"),
                encoding="utf-8",
                newline="\n",
            )

            rc, _, err = self._run_main(["--root", str(tmp_root), "--quiet"])
            self.assertEqual(rc, 0, err)

            ae_md = (tmp_root / ".agents" / "skills" / "adobe-aftereffects" / "SKILL.md").read_text(
                encoding="utf-8"
            )
            self.assertIn(
                "ae_complex(pos_only: int, /, wait: StrictInt = 300, "
                "meta: dict[ShortName, PropertyValue] | None = None, "
                "mode: Literal['a', 'b'] | None = None, ratio: float = -1.0, "
                "num: int | float = 0, *extra: str, flag: bool = True, **kwargs: Any)",
                ae_md,
            )
            self.assertIn(
                "— First sentence wraps across two lines with extra spaces before ending... and stays clear.",
                ae_md,
            )
            self.assertNotIn("Second paragraph", ae_md)
            self.assertNotIn("Annotated[", ae_md)
            self.assertNotIn("Optional[", ae_md)

            pr_md = (tmp_root / ".claude" / "skills" / "adobe-premiere" / "SKILL.md").read_text(
                encoding="utf-8"
            )
            self.assertIn(
                "pr_long_doc(track: Literal['video', 'audio'], items: list[int] | None = None)",
                pr_md,
            )
            tool_line = [ln for ln in pr_md.splitlines() if ln.startswith("- `pr_long_doc")][0]
            summary = tool_line.split(" — ", 1)[1]
            self.assertLessEqual(len(summary), 150)
            self.assertTrue(summary.endswith("..."))

            rc_check, _, err_check = self._run_main(["--root", str(tmp_root), "--check"])
            self.assertEqual(rc_check, 0, err_check)

    def test_manual_block_initial_generation_and_preservation_across_regeneration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            _stage_minimal_repo(tmp_root)

            rc, _, err = self._run_main(["--root", str(tmp_root)])
            self.assertEqual(rc, 0, err)

            custom_manual = (
                "<!-- manual:start -->\n"
                "- Lưu ý Tiếng Việt ✓: giữ nguyên phần hướng dẫn thủ công.\n"
                "- Always call health() first.\n"
                "<!-- manual:end -->"
            )
            for root_dir in self.gen.SKILL_ROOTS:
                skill_path = tmp_root / root_dir / "adobe-premiere" / "SKILL.md"
                text = skill_path.read_text(encoding="utf-8")
                self.assertIn(self.gen.DEFAULT_MANUAL_BLOCK, text)
                skill_path.write_text(
                    text.replace(self.gen.DEFAULT_MANUAL_BLOCK, custom_manual),
                    encoding="utf-8",
                    newline="\n",
                )

            (tmp_root / "premiere" / "server.py").write_text(
                '''
@mcp.tool()
def premiere_ping(redo: bool = True) -> dict:
    """Ping Premiere Pro UXP bridge."""
    return {"ok": True}

@mcp.tool()
def premiere_added(name: str) -> dict:
    """Newly added tool."""
    return {"ok": True}
'''.lstrip("\n"),
                encoding="utf-8",
                newline="\n",
            )

            rc_drift, _, err_drift = self._run_main(["--root", str(tmp_root), "--check"])
            self.assertEqual(rc_drift, 1)
            self.assertIn("DRIFT:", err_drift)

            rc_regen, _, err_regen = self._run_main(["--root", str(tmp_root)])
            self.assertEqual(rc_regen, 0, err_regen)

            for root_dir in self.gen.SKILL_ROOTS:
                skill_path = tmp_root / root_dir / "adobe-premiere" / "SKILL.md"
                updated = skill_path.read_text(encoding="utf-8")
                self.assertIn(custom_manual, updated)
                self.assertIn("premiere_ping(redo: bool = True)", updated)
                self.assertIn("premiere_added(name: str)", updated)

            rc_ok, _, err_ok = self._run_main(["--root", str(tmp_root), "--check"])
            self.assertEqual(rc_ok, 0, err_ok)

    def test_check_and_write_fail_closed_on_missing_drift_divergence_and_bad_markers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            _stage_minimal_repo(tmp_root)
            rc, _, err = self._run_main(["--root", str(tmp_root)])
            self.assertEqual(rc, 0, err)

            # 1. Missing mirror
            pr_claude = tmp_root / ".claude" / "skills" / "adobe-premiere" / "SKILL.md"
            pr_claude.unlink()
            rc_missing, out_missing, err_missing = self._run_main(["--root", str(tmp_root), "--check"])
            self.assertEqual(rc_missing, 1)
            self.assertIn("MISSING:", err_missing)
            self.assertFalse(any(line.startswith("FAIL ") for line in err_missing.splitlines()))
            self.assertNotIn("RUN ", out_missing)
            self.assertNotIn("aggregate", out_missing)

            # Re-sync from surviving .agents mirror
            rc_resync, _, _ = self._run_main(["--root", str(tmp_root)])
            self.assertEqual(rc_resync, 0)
            self.assertTrue(pr_claude.is_file())

            # 2. Drift in generated section of one mirror
            ae_agents = tmp_root / ".agents" / "skills" / "adobe-aftereffects" / "SKILL.md"
            ae_agents.write_text(
                ae_agents.read_text(encoding="utf-8").replace("aftereffects_ping", "aftereffects_tampered"),
                encoding="utf-8",
                newline="\n",
            )
            rc_gen_drift, _, err_gen_drift = self._run_main(["--root", str(tmp_root), "--check"])
            self.assertEqual(rc_gen_drift, 1)
            self.assertIn("DRIFT:", err_gen_drift)

            # Re-sync before testing manual divergence
            self.assertEqual(self._run_main(["--root", str(tmp_root)])[0], 0)

            # 3. Divergent manual blocks -> both --check and write fail without clobbering
            ps_agents = tmp_root / ".agents" / "skills" / "adobe-photoshop" / "SKILL.md"
            ps_claude = tmp_root / ".claude" / "skills" / "adobe-photoshop" / "SKILL.md"
            agents_diverged = ps_agents.read_text(encoding="utf-8").replace(
                "Add app-specific", "Agents-only edit"
            )
            claude_before = ps_claude.read_text(encoding="utf-8")
            ps_agents.write_text(agents_diverged, encoding="utf-8", newline="\n")

            rc_div_check, _, err_div_check = self._run_main(["--root", str(tmp_root), "--check"])
            self.assertEqual(rc_div_check, 1)
            self.assertIn("MIRROR_DIVERGENCE:", err_div_check)

            rc_div_write, _, err_div_write = self._run_main(["--root", str(tmp_root)])
            self.assertEqual(rc_div_write, 1)
            self.assertIn("MIRROR_DIVERGENCE:", err_div_write)
            self.assertEqual(ps_agents.read_text(encoding="utf-8"), agents_diverged)
            self.assertEqual(ps_claude.read_text(encoding="utf-8"), claude_before)

            # 4. Malformed / missing / duplicate markers fail closed without clobbering
            ps_agents.write_text(claude_before, encoding="utf-8", newline="\n")
            corrupted = claude_before.replace("<!-- manual:end -->", "")
            ps_claude.write_text(corrupted, encoding="utf-8", newline="\n")

            rc_bad_check, _, err_bad_check = self._run_main(["--root", str(tmp_root), "--check"])
            self.assertEqual(rc_bad_check, 1)
            self.assertIn("INVALID_MARKERS:", err_bad_check)

            rc_bad_write, _, err_bad_write = self._run_main(["--root", str(tmp_root)])
            self.assertEqual(rc_bad_write, 1)
            self.assertIn("INVALID_MARKERS:", err_bad_write)
            self.assertEqual(ps_claude.read_text(encoding="utf-8"), corrupted)

    def test_crlf_normalization_on_write_and_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            _stage_minimal_repo(tmp_root)
            rc, _, err = self._run_main(["--root", str(tmp_root)])
            self.assertEqual(rc, 0, err)

            target = tmp_root / ".agents" / "skills" / "adobe-aftereffects" / "SKILL.md"
            raw_bytes = target.read_bytes()
            self.assertNotIn(b"\r\n", raw_bytes)

            target.write_bytes(raw_bytes.replace(b"\n", b"\r\n"))
            self.assertIn(b"\r\n", target.read_bytes())

            rc_check, _, err_check = self._run_main(["--root", str(tmp_root), "--check"])
            self.assertEqual(rc_check, 0, err_check)

            rc_rewrite, _, err_rewrite = self._run_main(["--root", str(tmp_root)])
            self.assertEqual(rc_rewrite, 0, err_rewrite)
            self.assertNotIn(b"\r\n", target.read_bytes())

    def test_repo_check_and_mirror_parity(self) -> None:
        with patch.object(self.gen, "ROOT", ROOT):
            rc, out, err = self._run_main(["--check"])
        self.assertEqual(rc, 0, err)
        self.assertIn("OK adobe-photoshop (72 tools)", out)
        self.assertIn("OK adobe-aftereffects (20 tools)", out)
        self.assertIn("OK adobe-premiere (18 tools)", out)

        for spec in self.gen.APP_SPECS:
            agents_path = ROOT / ".agents" / "skills" / spec.name / "SKILL.md"
            claude_path = ROOT / ".claude" / "skills" / spec.name / "SKILL.md"
            self.assertTrue(agents_path.is_file(), f"Missing {agents_path}")
            self.assertTrue(claude_path.is_file(), f"Missing {claude_path}")
            agents_bytes = agents_path.read_bytes()
            claude_bytes = claude_path.read_bytes()
            self.assertEqual(agents_bytes, claude_bytes, f"Mirror mismatch for {spec.name}")
            self.assertNotIn(b"\r\n", agents_bytes)
            text = agents_bytes.decode("utf-8")
            self.assertIn(f"name: {spec.name}\n", text)
            self.assertIn(self.gen.MANUAL_START, text)
            self.assertIn(self.gen.MANUAL_END, text)

    def test_isolated_python_minus_i_and_space_cwd(self) -> None:
        with tempfile.TemporaryDirectory(prefix="adobe cwd ") as cwd_tmp, tempfile.TemporaryDirectory() as repo_tmp:
            repo_root = Path(repo_tmp)
            _stage_minimal_repo(repo_root)

            gen_res = subprocess.run(
                [sys.executable, "-I", str(GENERATOR_PATH), "--root", str(repo_root)],
                cwd=cwd_tmp,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(gen_res.returncode, 0, gen_res.stderr)

            chk_tmp = subprocess.run(
                [sys.executable, "-I", str(GENERATOR_PATH), "--root", str(repo_root), "--check"],
                cwd=cwd_tmp,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(chk_tmp.returncode, 0, chk_tmp.stderr)

            chk_real = subprocess.run(
                [sys.executable, "-I", str(GENERATOR_PATH), "--check"],
                cwd=cwd_tmp,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(chk_real.returncode, 0, chk_real.stderr)


if __name__ == "__main__":
    unittest.main()
