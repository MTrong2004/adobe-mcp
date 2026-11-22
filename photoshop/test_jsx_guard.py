"""Unit tests for PS_DISABLE_RAW_JSX guard, core.schemas numeric types, and cross-CWD import."""

from __future__ import annotations

import importlib.util
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from photoshop.test_server_runtime import load_server
except ImportError:
    from test_server_runtime import load_server


class JsxGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_disable_raw_jsx_blocks_com_and_validation(self):
        server = load_server()
        for raw_val in ("1", " 1 "):
            with (
                patch.dict(os.environ, {"PS_DISABLE_RAW_JSX": raw_val}),
                patch.object(server, "jsx", side_effect=AssertionError("jsx must not be called")),
                patch.object(server.ps, "run", side_effect=AssertionError("ps.run must not be called")),
                patch.object(server.ps, "_get_app", side_effect=AssertionError("_get_app must not be called")),
                patch.object(server.ps, "_connect", side_effect=AssertionError("_connect must not be called")),
            ):
                res = await server.photoshop_execute_jsx("return 1;")
                self.assertFalse(res["success"])
                self.assertEqual(res.get("code"), "raw_jsx_disabled")
                self.assertIn("PS_DISABLE_RAW_JSX=1", res["error"])

                # Guard runs before argument validation or COM dispatch.
                bad_args_res = await server.photoshop_execute_jsx(123, timeout_seconds=-5)  # type: ignore[arg-type]
                self.assertFalse(bad_args_res["success"])
                self.assertEqual(bad_args_res.get("code"), "raw_jsx_disabled")
                self.assertIn("PS_DISABLE_RAW_JSX=1", bad_args_res["error"])

    async def test_unset_or_zero_preserves_execute_jsx_behavior(self):
        server = load_server()
        for env_update in ({}, {"PS_DISABLE_RAW_JSX": "0"}, {"PS_DISABLE_RAW_JSX": "false"}):
            with patch.dict(os.environ, env_update):
                if not env_update:
                    os.environ.pop("PS_DISABLE_RAW_JSX", None)
                mock_jsx = AsyncMock(return_value={"success": True, "result": 42})
                with patch.object(server, "jsx", mock_jsx):
                    res = await server.photoshop_execute_jsx("return 42;")
                self.assertEqual(res, {"success": True, "result": 42})
                mock_jsx.assert_awaited_once()
                call_args = mock_jsx.await_args
                self.assertEqual(call_args.args[0], "script")
                self.assertEqual(call_args.args[2], {"code": "return 42;", "wrap": True})

    async def test_mcp_call_tool_respects_disable_raw_jsx(self):
        if importlib.util.find_spec("mcp.server.fastmcp") is None:
            self.skipTest("mcp not installed")

        com = types.ModuleType("comtypes")
        client = types.ModuleType("comtypes.client")
        com.COMError = type("COMError", (Exception,), {})
        com.CoInitialize = Mock()
        com.client = client
        client.GetActiveObject = Mock()
        client.CreateObject = Mock()

        spec = importlib.util.spec_from_file_location("photoshop_mcp_guard_test", ROOT / "photoshop" / "server.py")
        real_server = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"comtypes": com, "comtypes.client": client}), patch.dict(
            os.environ, {"PS_UXP_ENABLED": "0", "PS_DISABLE_RAW_JSX": "1"}
        ):
            spec.loader.exec_module(real_server)
            with (
                patch.object(real_server, "jsx", side_effect=AssertionError("jsx must not be called")),
                patch.object(real_server.ps, "run", side_effect=AssertionError("COM must not be called")),
            ):
                res = await real_server.mcp.call_tool(
                    "photoshop_execute_jsx",
                    {"script": "return 1;", "timeout_seconds": 0},
                )
        if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], dict):
            payload = res[1]
        elif isinstance(res, tuple):
            payload = json.loads(res[0][0].text)
        else:
            payload = json.loads(res[0].text)
        self.assertFalse(payload["success"])
        self.assertEqual(payload.get("code"), "raw_jsx_disabled")
        self.assertIn("PS_DISABLE_RAW_JSX=1", payload["error"])


class CoreSchemasNumericTests(unittest.TestCase):
    def test_core_schemas_numeric_types_reject_bool_and_preserve_float_nan_inf(self):
        if importlib.util.find_spec("pydantic") is None:
            self.skipTest("pydantic not installed")

        from pydantic import TypeAdapter, ValidationError
        from core.schemas import NumFloat, NumInt, NumIntOrFloat, reject_bool_num

        with self.assertRaises(ValueError):
            reject_bool_num(True)
        with self.assertRaises(ValueError):
            reject_bool_num(False)
        self.assertEqual(reject_bool_num(0), 0)
        self.assertEqual(reject_bool_num(1.5), 1.5)

        int_adapter = TypeAdapter(NumInt)
        for bad in (True, False, 1.5):
            with self.assertRaises(ValidationError):
                int_adapter.validate_python(bad)
        self.assertEqual(int_adapter.validate_python(-1), -1)

        float_adapter = TypeAdapter(NumFloat)
        for bad in (True, False):
            with self.assertRaises(ValidationError):
                float_adapter.validate_python(bad)
        self.assertEqual(float_adapter.validate_python(1.5), 1.5)
        self.assertTrue(math.isnan(float_adapter.validate_python(float("nan"))))
        self.assertTrue(math.isinf(float_adapter.validate_python(float("inf"))))

        num_adapter = TypeAdapter(NumIntOrFloat)
        for bad in (True, False):
            with self.assertRaises(ValidationError):
                num_adapter.validate_python(bad)
        int_val = num_adapter.validate_python(4)
        float_val = num_adapter.validate_python(4.5)
        self.assertIs(type(int_val), int)
        self.assertIs(type(float_val), float)

    def test_bare_python_fallback_when_pydantic_absent(self):
        com = types.ModuleType("comtypes")
        client = types.ModuleType("comtypes.client")
        com.COMError = type("COMError", (Exception,), {})
        com.CoInitialize = Mock()
        com.client = client
        client.GetActiveObject = Mock()
        client.CreateObject = Mock()
        fastmcp = types.ModuleType("mcp.server.fastmcp")

        class FastMCP:
            def __init__(self, *args, **kwargs):
                pass

            def tool(self):
                return lambda fn: fn

        fastmcp.FastMCP = FastMCP
        fastmcp.Image = Mock()

        stubs = {
            "pydantic": None,
            "comtypes": com,
            "comtypes.client": client,
            "mcp": types.ModuleType("mcp"),
            "mcp.server": types.ModuleType("mcp.server"),
            "mcp.server.fastmcp": fastmcp,
        }
        spec = importlib.util.spec_from_file_location("photoshop_bare_fallback_test", ROOT / "photoshop" / "server.py")
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, stubs), patch.dict(os.environ, {"PS_UXP_ENABLED": "0"}):
            sys.modules.pop("core.schemas", None)
            spec.loader.exec_module(module)

        self.assertIs(module._NumInt, int)
        self.assertIs(module._NumFloat, float)
        self.assertIs(module._NumIntOrFloat, float)

    def test_missing_core_package_is_not_silently_swallowed(self):
        real_import = __import__

        def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name in ("core", "core.schemas"):
                raise ModuleNotFoundError("No module named 'core'", name=name)
            return real_import(name, globals, locals, fromlist, level)

        com = types.ModuleType("comtypes")
        client = types.ModuleType("comtypes.client")
        com.COMError = type("COMError", (Exception,), {})
        com.CoInitialize = Mock()
        com.client = client
        fastmcp = types.ModuleType("mcp.server.fastmcp")
        fastmcp.FastMCP = lambda *a, **kw: types.SimpleNamespace(tool=lambda: (lambda fn: fn))
        fastmcp.Image = Mock()

        spec = importlib.util.spec_from_file_location("photoshop_missing_core_test", ROOT / "photoshop" / "server.py")
        module = importlib.util.module_from_spec(spec)
        with (
            patch.dict(
                sys.modules,
                {
                    "core.schemas": None,
                    "comtypes": com,
                    "comtypes.client": client,
                    "mcp": types.ModuleType("mcp"),
                    "mcp.server": types.ModuleType("mcp.server"),
                    "mcp.server.fastmcp": fastmcp,
                },
            ),
            patch("builtins.__import__", side_effect=fake_import),
        ):
            with self.assertRaises(ModuleNotFoundError):
                spec.loader.exec_module(module)

    def test_cross_cwd_server_import_adds_root_and_loads_core_schemas(self):
        server_path = ROOT / "photoshop" / "server.py"
        probe = f"""
import importlib.util, json, os, sys, types
from unittest.mock import Mock

com = types.ModuleType("comtypes")
client = types.ModuleType("comtypes.client")
com.COMError = type("COMError", (Exception,), {{}})
com.CoInitialize = Mock()
com.client = client
client.GetActiveObject = Mock()
client.CreateObject = Mock()
fastmcp = types.ModuleType("mcp.server.fastmcp")
class FastMCP:
    def __init__(self, *a, **kw): pass
    def tool(self): return lambda fn: fn
fastmcp.FastMCP = FastMCP
fastmcp.Image = Mock()
sys.modules.update({{
    "comtypes": com,
    "comtypes.client": client,
    "mcp": types.ModuleType("mcp"),
    "mcp.server": types.ModuleType("mcp.server"),
    "mcp.server.fastmcp": fastmcp,
}})
os.environ["PS_UXP_ENABLED"] = "0"
spec = importlib.util.spec_from_file_location("ps_cross_cwd", {str(server_path)!r})
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
has_pydantic = importlib.util.find_spec("pydantic") is not None
same_schemas = False
if has_pydantic:
    import core.schemas as cs
    same_schemas = (
        mod._NumInt is cs.NumInt
        and mod._NumFloat is cs.NumFloat
        and mod._NumIntOrFloat is cs.NumIntOrFloat
    )
print(json.dumps({{
    "root_in_sys_path": str(mod.ROOT) in sys.path,
    "has_pydantic": has_pydantic,
    "same_schemas": same_schemas,
}}))
"""
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe],
            cwd=tempfile.gettempdir(),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stdout={proc.stdout}\nstderr={proc.stderr}")
        info = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(info["root_in_sys_path"])
        if info["has_pydantic"]:
            self.assertTrue(info["same_schemas"])


if __name__ == "__main__":
    unittest.main()
