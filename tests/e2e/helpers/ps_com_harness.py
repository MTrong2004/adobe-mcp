"""Opaque-box stdio launcher for photoshop/server.py with a deterministic Photoshop COM double."""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
from pathlib import Path
import sys
import threading
import time
from typing import Any, AsyncIterator, Callable, Literal, Mapping, Sequence

from .mcp_stdio import McpSessionHandle, mcp_session

ROOT = Path(__file__).resolve().parents[3]
WORKER_SCRIPT = Path(__file__).with_name("_ps_com_worker.py")
LIB_TEXT = (ROOT / "photoshop" / "lib.jsx").read_text(encoding="utf-8")

# Valid minimal 1x1 PNG and JPEG bytes for _verify_output_file and ImageContent checks.
MINIMAL_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
)
MINIMAL_JPG_BYTES = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    b"\xff\xdb\x00C\x00\x08\x06\x06\x07\x06\x05\x08\x07\x07\x07\t\t\x08\n"
    b"\x0c\x14\r\x0c\x0b\x0b\x0c\x19\x12\x13\x0f\x14\x1d\x1a\x1f\x1e\x1d\x1a"
    b"\x1c\x1c $.' \",#\x1c\x1c(7),01444\x1f'9=82<.342\xff\xc0\x00\x0b\x08"
    b"\x00\x01\x00\x01\x01\x01\x11\x00\xff\xc4\x00\x14\x00\x01\x00\x00\x00"
    b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x09\xff\xda\x00\x08"
    b"\x01\x01\x00\x00?\x00\xd2\xcf \xff\xd9"
)


@dataclass(frozen=True)
class RecordedJsxCall:
    call_index: int
    connect_count: int
    thread_id: int
    has_lib: bool
    title: str | None
    args: dict[str, Any] | None
    body: str
    history: bool | None
    raw_code: str


@dataclass(frozen=True)
class ComStepResult:
    action: Literal["return", "com_error", "os_error", "raise"] = "return"
    payload: dict[str, Any] | None = None
    raw_json: dict[str, Any] | None = None
    raw_text: str | None = None
    hresult: int | None = None
    message: str = ""
    delay: float = 0.0
    write_files: dict[str, bytes] | None = None


@dataclass
class ComDoubleState:
    calls: list[RecordedJsxCall] = field(default_factory=list)
    connect_events: list[dict[str, Any]] = field(default_factory=list)
    probe_count: int = 0


def parse_jsx_invocation(raw_code: str, *, call_index: int, connect_count: int, thread_id: int) -> RecordedJsxCall:
    has_lib = raw_code.startswith(LIB_TEXT + "\n__mcpRun(")
    if not has_lib:
        return RecordedJsxCall(
            call_index=call_index,
            connect_count=connect_count,
            thread_id=thread_id,
            has_lib=False,
            title=None,
            args=None,
            body=raw_code,
            history=None,
            raw_code=raw_code,
        )
    prefix_len = len(LIB_TEXT) + len("\n__mcpRun(")
    decoder = json.JSONDecoder()
    try:
        title, idx = decoder.raw_decode(raw_code, prefix_len)
        if raw_code[idx : idx + 1] != ",":
            raise ValueError("missing comma after title")
        args, idx = decoder.raw_decode(raw_code, idx + 1)
        fn_hdr = ",function(ARGS){\n"
        if not raw_code.startswith(fn_hdr, idx):
            raise ValueError("missing function(ARGS) header")
        body_start = idx + len(fn_hdr)
        if raw_code.endswith("\n},true);"):
            history = True
            body = raw_code[body_start : -len("\n},true);")]
        elif raw_code.endswith("\n},false);"):
            history = False
            body = raw_code[body_start : -len("\n},false);")]
        else:
            raise ValueError("missing trailing history flag")
        return RecordedJsxCall(
            call_index=call_index,
            connect_count=connect_count,
            thread_id=thread_id,
            has_lib=True,
            title=title if isinstance(title, str) else None,
            args=args if isinstance(args, dict) else None,
            body=body,
            history=history,
            raw_code=raw_code,
        )
    except Exception:
        return RecordedJsxCall(
            call_index=call_index,
            connect_count=connect_count,
            thread_id=thread_id,
            has_lib=True,
            title=None,
            args=None,
            body=raw_code,
            history=None,
            raw_code=raw_code,
        )


class FakeComController:
    def __init__(self) -> None:
        self.state = ComDoubleState()
        self._cond = threading.Condition()
        self._aborted = threading.Event()
        self._handler: Callable[[RecordedJsxCall], ComStepResult | dict[str, Any] | str] | None = None
        self._steps: deque[ComStepResult] = deque()
        self._get_active_hresult: int | None = None
        self._create_hresult: int | None = None
        self._probe_hresult: int | None = None
        self._probe_seq: deque[int | None] = deque()

    def set_handler(self, fn: Callable[[RecordedJsxCall], ComStepResult | dict[str, Any] | str] | None) -> None:
        with self._cond:
            self._handler = fn

    def set_connect_behavior(
        self,
        *,
        get_active_hresult: int | None = None,
        create_hresult: int | None = None,
        probe_hresult: int | None = None,
        probe_sequence: Sequence[int | None] = (),
    ) -> None:
        with self._cond:
            self._get_active_hresult = get_active_hresult
            self._create_hresult = create_hresult
            self._probe_hresult = probe_hresult
            self._probe_seq = deque(probe_sequence)

    def push_responses(self, *steps: ComStepResult) -> None:
        with self._cond:
            self._steps.extend(steps)

    def reset_calls(self) -> None:
        with self._cond:
            self.state.calls.clear()
            self.state.connect_events.clear()
            self.state.probe_count = 0

    def wait_for_calls(self, count: int = 1, timeout: float = 5.0) -> list[RecordedJsxCall]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while len(self.state.calls) < count:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"Timed out waiting for {count} JSX calls; got {len(self.state.calls)}")
                self._cond.wait(rem)
            return list(self.state.calls)

    def abort(self) -> None:
        self._aborted.set()
        with self._cond:
            self._cond.notify_all()

    def _handle_connect(self, req: dict[str, Any]) -> dict[str, Any]:
        with self._cond:
            method = req.get("method")
            hr = self._get_active_hresult if method == "get_active" else self._create_hresult
            ok = hr is None
            self.state.connect_events.append(
                {
                    "method": method,
                    "progid": req.get("progid"),
                    "dynamic": bool(req.get("dynamic")),
                    "ok": ok,
                }
            )
            self._cond.notify_all()
            if hr is not None:
                return {"action": "com_error", "hresult": hr, "message": f"Fake {method} COMError {hr}"}
            return {"action": "return"}

    def _handle_probe(self) -> dict[str, Any]:
        with self._cond:
            self.state.probe_count += 1
            hr = self._probe_seq.popleft() if self._probe_seq else self._probe_hresult
            self._cond.notify_all()
            if hr is not None:
                return {"action": "com_error", "hresult": hr, "message": f"Fake probe COMError {hr}"}
            return {"action": "return", "name": "Adobe Photoshop 2027"}

    def _handle_do_javascript(self, req: dict[str, Any]) -> dict[str, Any]:
        with self._cond:
            call_index = len(self.state.calls) + 1
            connect_count = sum(1 for ev in self.state.connect_events if ev.get("ok"))
            call = parse_jsx_invocation(
                str(req.get("code", "")),
                call_index=call_index,
                connect_count=connect_count,
                thread_id=int(req.get("thread_id", 0)),
            )
            self.state.calls.append(call)
            step = self._steps.popleft() if self._steps else None
            handler = self._handler
            self._cond.notify_all()

        if step is None and handler is not None:
            out = handler(call)
            if isinstance(out, ComStepResult):
                step = out
            elif isinstance(out, dict):
                step = ComStepResult(payload=out)
            elif isinstance(out, str):
                step = ComStepResult(raw_text=out)
            else:
                raise TypeError(f"Unsupported fake COM handler return type: {type(out).__name__}")
        if step is None:
            step = ComStepResult(payload={"ok": True, "title": call.title})

        if step.delay > 0:
            self._aborted.wait(step.delay)

        if step.write_files:
            for file_path, content in step.write_files.items():
                p = Path(file_path)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(content)

        if step.action == "com_error":
            return {"action": "com_error", "hresult": int(step.hresult or -2147418111), "message": step.message}
        if step.action == "os_error":
            return {"action": "os_error", "message": step.message}
        if step.action == "raise":
            return {"action": "raise", "message": step.message}

        if step.raw_text is not None:
            text_out = step.raw_text
        elif step.raw_json is not None:
            text_out = json.dumps(step.raw_json)
        elif step.payload is not None:
            text_out = json.dumps({"success": True, "result": step.payload})
        else:
            text_out = json.dumps({"success": True, "result": {}})
        return {"action": "return", "text": text_out}


class _FakeComBridgeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, controller: FakeComController) -> None:
        self.controller = controller
        super().__init__(("127.0.0.1", 0), _FakeComBridgeHandler)


class _FakeComBridgeHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        ctrl: FakeComController = self.server.controller  # type: ignore[attr-defined]
        if self.path == "/com/connect":
            resp = ctrl._handle_connect(body)
        elif self.path == "/com/probe":
            resp = ctrl._handle_probe()
        elif self.path == "/com/do_javascript":
            resp = ctrl._handle_do_javascript(body)
        else:
            self.send_response(404)
            self.end_headers()
            return
        raw = json.dumps(resp).encode("utf-8")
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


@asynccontextmanager
async def ps_com_mcp_session(
    *,
    handler: Callable[[RecordedJsxCall], ComStepResult | dict[str, Any] | str] | None = None,
    steps: Sequence[ComStepResult] | None = None,
    env: Mapping[str, str | None] | None = None,
    timeout: float = 30.0,
    use_uv: bool = False,
) -> AsyncIterator[tuple[McpSessionHandle, FakeComController]]:
    controller = FakeComController()
    if handler is not None:
        controller.set_handler(handler)
    if steps:
        controller.push_responses(*steps)

    bridge = _FakeComBridgeServer(controller)
    thread = threading.Thread(target=bridge.serve_forever, name="fake-com-bridge", daemon=True)
    thread.start()

    merged_env: dict[str, str | None] = dict(env or {})
    merged_env["PS_COM_BRIDGE_URL"] = f"http://127.0.0.1:{bridge.server_port}"
    if use_uv:
        command = None
        args = None
        uv_args = ("--with", "mcp==1.30.0", "--with", "comtypes==1.5.0")
    else:
        command = sys.executable
        args = [str(WORKER_SCRIPT)]
        uv_args = ()

    try:
        async with mcp_session(
            WORKER_SCRIPT,
            command=command,
            args=args,
            env=merged_env,
            cwd=ROOT,
            use_uv=use_uv,
            uv_args=uv_args,
            timeout=timeout,
        ) as handle:
            yield handle, controller
    finally:
        controller.abort()
        bridge.shutdown()
        bridge.server_close()
        thread.join(timeout=3.0)


def run_ps_mcp_with_fake_com(
    fn: Callable[[McpSessionHandle, FakeComController], Any],
    *,
    handler: Callable[[RecordedJsxCall], ComStepResult | dict[str, Any] | str] | None = None,
    steps: Sequence[ComStepResult] | None = None,
    env: Mapping[str, str | None] | None = None,
    timeout: float = 30.0,
    use_uv: bool = False,
) -> Any:
    async def _runner() -> Any:
        async with ps_com_mcp_session(
            handler=handler,
            steps=steps,
            env=env,
            timeout=timeout,
            use_uv=use_uv,
        ) as (handle, controller):
            res = fn(handle, controller)
            return await res if inspect.isawaitable(res) else res

    return asyncio.run(asyncio.wait_for(_runner(), timeout=timeout + 10.0))
