"""Stdio worker that patches comtypes.client to talk to FakeComBridge and runs photoshop/server.py unmodified."""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import sys
import threading
import urllib.request

ROOT = Path(__file__).resolve().parents[3]
BRIDGE_URL = os.environ["PS_COM_BRIDGE_URL"].rstrip("/")
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _rpc(path: str, payload: dict, timeout: float = 3600.0) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        BRIDGE_URL + path,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with _OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


import comtypes  # noqa: E402
import comtypes.client  # noqa: E402
from comtypes import COMError  # noqa: E402


class _FakePhotoshopApplication:
    @property
    def Name(self) -> str:
        res = _rpc("/com/probe", {"thread_id": threading.get_ident()}, timeout=30.0)
        action = res.get("action", "return")
        if action == "com_error":
            raise COMError(int(res["hresult"]), res.get("message", "COM probe error"), None)
        if action == "os_error":
            raise OSError(res.get("message", "OS probe error"))
        return str(res.get("name", "Adobe Photoshop 2027"))

    def DoJavaScript(self, code: str) -> str:
        res = _rpc("/com/do_javascript", {"code": code, "thread_id": threading.get_ident()}, timeout=3600.0)
        action = res.get("action", "return")
        if action == "com_error":
            raise COMError(int(res["hresult"]), res.get("message", "COM DoJavaScript error"), None)
        if action == "os_error":
            raise OSError(res.get("message", "OS DoJavaScript error"))
        if action == "raise":
            raise RuntimeError(res.get("message", "Fake COM runtime error"))
        return str(res.get("text", ""))


def _fake_connect(method: str, progid: str, *args, **kwargs):
    res = _rpc(
        "/com/connect",
        {
            "method": method,
            "progid": progid,
            "dynamic": bool(kwargs.get("dynamic", False)),
            "thread_id": threading.get_ident(),
        },
        timeout=30.0,
    )
    action = res.get("action", "return")
    if action == "com_error":
        raise COMError(int(res["hresult"]), res.get("message", "COM connect error"), None)
    if action == "os_error":
        raise OSError(res.get("message", "OS connect error"))
    return _FakePhotoshopApplication()


def _install_patches() -> None:
    comtypes.CoInitialize = lambda *a, **kw: None
    comtypes.CoUninitialize = lambda *a, **kw: None
    comtypes.client.GetActiveObject = lambda progid, *a, **kw: _fake_connect("get_active", progid, *a, **kw)
    comtypes.client.CreateObject = lambda progid, *a, **kw: _fake_connect("create", progid, *a, **kw)


def main() -> None:
    _install_patches()
    ps_dir = str(ROOT / "photoshop")
    if ps_dir not in sys.path:
        sys.path.insert(0, ps_dir)
    if str(ROOT) not in sys.path:
        sys.path.insert(1, str(ROOT))
    runpy.run_path(str(ROOT / "photoshop" / "server.py"), run_name="__main__")


if __name__ == "__main__":
    main()
