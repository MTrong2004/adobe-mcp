"""Opaque-box MCP stdio client wrapper and payload parser for mcp==1.30.0."""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass
import inspect
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any, AsyncIterator, Callable, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class ImagePayload:
    mime_type: str
    data_base64: str
    data_bytes: bytes


@dataclass(frozen=True)
class ParsedToolResult:
    is_error: bool
    payload: dict[str, Any] | list[Any] | str | int | float | bool | None
    text_blocks: tuple[str, ...]
    images: tuple[ImagePayload, ...]
    raw: Any


def resolve_server_command(
    server_path: str | Path,
    *,
    use_uv: bool = True,
    uv_args: Sequence[str] = (),
    python_executable: str | None = None,
) -> tuple[str, list[str]]:
    resolved = str(Path(server_path).resolve())
    if use_uv:
        uv = shutil.which("uv")
        if not uv:
            raise FileNotFoundError("uv executable not found on PATH")
        return uv, ["run", *uv_args, "--script", resolved]
    return (python_executable or sys.executable), [resolved]


def build_stdio_env(extra_env: Mapping[str, str | None] | None = None) -> dict[str, str]:
    from mcp.client.stdio import get_default_environment

    env = dict(get_default_environment())
    for key in (
        "TMP",
        "COMSPEC",
        "WINDIR",
        "UV_CACHE_DIR",
        "UV_PYTHON_INSTALL_DIR",
        "UV_NO_SYNC",
        "UV_OFFLINE",
        "VIRTUAL_ENV",
        "PS_MCP_TIMEOUT",
        "PS_UXP_ENABLED",
        "PS_UXP_TOKEN",
    ):
        if key in os.environ and os.environ[key]:
            env[key] = os.environ[key]
    if "UV_CACHE_DIR" not in env and os.environ.get("LOCALAPPDATA"):
        candidate = Path(os.environ["LOCALAPPDATA"]) / "uv" / "cache"
        if candidate.exists():
            env["UV_CACHE_DIR"] = str(candidate)
    if "UV_PYTHON_INSTALL_DIR" not in env and os.environ.get("APPDATA"):
        candidate = Path(os.environ["APPDATA"]) / "uv" / "python"
        if candidate.exists():
            env["UV_PYTHON_INSTALL_DIR"] = str(candidate)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if extra_env:
        for key, value in extra_env.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    return env


def parse_tool_result(result: Any) -> ParsedToolResult:
    is_error = bool(getattr(result, "isError", False))
    text_blocks: list[str] = []
    images: list[ImagePayload] = []
    for block in getattr(result, "content", ()) or ():
        btype = getattr(block, "type", None)
        if btype == "text":
            text_blocks.append(getattr(block, "text", ""))
        elif btype == "image":
            b64 = getattr(block, "data", "")
            mime = getattr(block, "mimeType", "application/octet-stream")
            images.append(
                ImagePayload(
                    mime_type=mime,
                    data_base64=b64,
                    data_bytes=base64.b64decode(b64) if b64 else b"",
                )
            )

    payload: Any = None
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        if set(structured.keys()) == {"result"}:
            payload = structured["result"]
        else:
            payload = structured
    elif structured is not None:
        payload = structured
    else:
        for txt in text_blocks:
            try:
                payload = json.loads(txt)
                break
            except ValueError:
                continue

    return ParsedToolResult(
        is_error=is_error,
        payload=payload,
        text_blocks=tuple(text_blocks),
        images=tuple(images),
        raw=result,
    )


def result_payload(result: Any) -> Any:
    parsed = parse_tool_result(result)
    if parsed.payload is None:
        raise ValueError(f"MCP tool returned no JSON payload (is_error={parsed.is_error}, text={parsed.text_blocks})")
    return parsed.payload


class McpSessionHandle:
    def __init__(
        self,
        session: Any,
        initialize_result: Any,
        stderr_path: Path | None,
        default_timeout: float = 60.0,
    ) -> None:
        self.session = session
        self.initialize_result = initialize_result
        self.stderr_path = stderr_path
        self.default_timeout = default_timeout

    def read_stderr(self) -> str:
        if self.stderr_path is None or not self.stderr_path.exists():
            return ""
        return self.stderr_path.read_text(encoding="utf-8", errors="replace")

    async def list_tools(self, *, timeout: float | None = None) -> dict[str, Any]:
        eff = self.default_timeout if timeout is None else timeout
        listed = await asyncio.wait_for(self.session.list_tools(), timeout=eff)
        return {tool.name: tool for tool in listed.tools}

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> ParsedToolResult:
        eff = self.default_timeout if timeout is None else timeout
        raw = await asyncio.wait_for(self.session.call_tool(name, arguments or {}), timeout=eff)
        return parse_tool_result(raw)

    async def call_tool_json(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        parsed = await self.call_tool(name, arguments, timeout=timeout)
        if parsed.payload is None:
            raise ValueError(
                f"Tool {name!r} returned no JSON payload (is_error={parsed.is_error}, text={parsed.text_blocks})"
            )
        return parsed.payload


async def call_tool_json(
    session_or_handle: Any,
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    timeout: float = 60.0,
) -> Any:
    if isinstance(session_or_handle, McpSessionHandle):
        return await session_or_handle.call_tool_json(name, arguments, timeout=timeout)
    raw = await asyncio.wait_for(session_or_handle.call_tool(name, arguments or {}), timeout=timeout)
    return result_payload(raw)


@asynccontextmanager
async def mcp_session(
    server_path: str | Path,
    *,
    command: str | None = None,
    args: Sequence[str] | None = None,
    env: Mapping[str, str | None] | None = None,
    cwd: str | Path | None = None,
    use_uv: bool = True,
    uv_args: Sequence[str] = (),
    timeout: float = 60.0,
    capture_stderr: bool = True,
) -> AsyncIterator[McpSessionHandle]:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    if command is None:
        resolved_cmd, resolved_args = resolve_server_command(server_path, use_uv=use_uv, uv_args=uv_args)
    else:
        resolved_cmd = command
        resolved_args = list(args or ())

    params = StdioServerParameters(
        command=resolved_cmd,
        args=resolved_args,
        env=build_stdio_env(env),
        cwd=str(cwd or ROOT),
    )

    errlog_file = None
    stderr_path: Path | None = None
    try:
        if capture_stderr:
            errlog_file = tempfile.NamedTemporaryFile(
                mode="w+",
                encoding="utf-8",
                errors="replace",
                prefix="adobe_e2e_mcp_stderr_",
                suffix=".log",
                delete=False,
            )
            stderr_path = Path(errlog_file.name)
            errlog_arg = errlog_file
        else:
            errlog_arg = sys.__stderr__ if sys.__stderr__ is not None else sys.stderr

        async with stdio_client(params, errlog=errlog_arg) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                init_res = await asyncio.wait_for(session.initialize(), timeout=timeout)
                yield McpSessionHandle(
                    session=session,
                    initialize_result=init_res,
                    stderr_path=stderr_path,
                    default_timeout=timeout,
                )
    finally:
        if errlog_file is not None:
            try:
                errlog_file.close()
            except OSError:
                pass
        if stderr_path is not None:
            try:
                stderr_path.unlink(missing_ok=True)
            except OSError:
                pass


def run_mcp_session(
    target: Any,
    fn: Callable[[McpSessionHandle], Any] | None = None,
    *,
    env: Mapping[str, str | None] | None = None,
    use_uv: bool = True,
    timeout: float = 90.0,
) -> Any:
    """Run either an async coroutine/factory or a server path + callback synchronously."""
    if isinstance(target, (str, Path)):
        async def _runner() -> Any:
            async with mcp_session(target, env=env, use_uv=use_uv, timeout=timeout) as handle:
                if fn is None:
                    return await handle.list_tools()
                res = fn(handle)
                return await res if inspect.isawaitable(res) else res

        return asyncio.run(asyncio.wait_for(_runner(), timeout=timeout))

    coro = target() if callable(target) else target
    return asyncio.run(asyncio.wait_for(coro, timeout=timeout))
