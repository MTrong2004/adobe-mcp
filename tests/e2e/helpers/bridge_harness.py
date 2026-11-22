"""Subprocess bridge launcher, .runtime backup/restore, HTTP client, and MockPanelWorker."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import http.client
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[3]
RUNTIME_DIR = ROOT / ".runtime"
PS_LEGACY_TOKEN = ROOT / "photoshop" / "bridge-token.txt"
CORE_APPS = ("aftereffects", "premiere", "photoshop")


_FILE_ATTRIBUTE_READONLY = 0x1
_INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
_IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def _is_junction(path: Path) -> bool:
    if hasattr(os.path, "isjunction"):
        try:
            return bool(os.path.isjunction(path))
        except OSError:
            return False
    if sys.platform != "win32":
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return getattr(st, "st_reparse_tag", 0) == _IO_REPARSE_TAG_MOUNT_POINT


def _clear_readonly(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass


def _clear_readonly_no_follow(path: Path) -> None:
    if sys.platform != "win32":
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_attrs = kernel32.GetFileAttributesW
        get_attrs.argtypes = [ctypes.c_wchar_p]
        get_attrs.restype = ctypes.c_uint32
        set_attrs = kernel32.SetFileAttributesW
        set_attrs.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
        set_attrs.restype = ctypes.c_int
        attrs = get_attrs(str(path))
        if attrs != _INVALID_FILE_ATTRIBUTES and (attrs & _FILE_ATTRIBUTE_READONLY):
            set_attrs(str(path), attrs & ~_FILE_ATTRIBUTE_READONLY)
    except OSError:
        pass


def _remove_link_or_junction(path: Path) -> None:
    try:
        os.rmdir(path)
        return
    except FileNotFoundError:
        return
    except PermissionError:
        _clear_readonly_no_follow(path)
        try:
            os.rmdir(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            pass
    except OSError:
        pass
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        _clear_readonly_no_follow(path)
        path.unlink(missing_ok=True)


def _remove_path(path: Path) -> None:
    if not os.path.lexists(path):
        return
    if path.is_symlink() or _is_junction(path):
        _remove_link_or_junction(path)
        return
    if not path.is_dir():
        _clear_readonly(path)
        path.unlink(missing_ok=True)
        return
    _clear_readonly(path)
    try:
        with os.scandir(path) as it:
            entries = list(it)
    except FileNotFoundError:
        return
    for entry in entries:
        child = Path(entry.path)
        if entry.is_symlink() or _is_junction(child):
            _remove_link_or_junction(child)
        elif entry.is_dir(follow_symlinks=False):
            _remove_path(child)
        else:
            _clear_readonly(child)
            child.unlink(missing_ok=True)
    _clear_readonly(path)
    try:
        os.rmdir(path)
    except FileNotFoundError:
        pass
    except PermissionError:
        _clear_readonly_no_follow(path)
        os.rmdir(path)


class BackupRuntime:
    """Snapshot and restore ROOT/.runtime/<app>-* and photoshop/bridge-token.txt."""

    def __init__(
        self,
        *apps: str,
        root: Path = ROOT,
        include_ps_legacy_token: bool = True,
        include_all_runtime: bool = False,
    ) -> None:
        self.apps = apps or CORE_APPS
        self.root = Path(root)
        self.runtime_dir = self.root / ".runtime"
        self.ps_legacy_token = self.root / "photoshop" / "bridge-token.txt"
        self.include_ps_legacy_token = include_ps_legacy_token
        self.include_all_runtime = include_all_runtime
        self._runtime_existed = False
        self._snapshots: dict[Path, bytes] = {}
        self._ps_legacy_bytes: bytes | None = None

    def _matches(self, name: str) -> bool:
        if self.include_all_runtime:
            return True
        return any(name.startswith(f"{app}-") for app in self.apps)

    def __enter__(self) -> "BackupRuntime":
        self._runtime_existed = self.runtime_dir.exists()
        self._snapshots = {}
        if self._runtime_existed:
            for item in self.runtime_dir.iterdir():
                if self._matches(item.name) and item.is_file() and not item.is_symlink() and not _is_junction(item):
                    self._snapshots[item] = item.read_bytes()
        if (
            self.include_ps_legacy_token
            and self.ps_legacy_token.is_file()
            and not self.ps_legacy_token.is_symlink()
            and not _is_junction(self.ps_legacy_token)
        ):
            self._ps_legacy_bytes = self.ps_legacy_token.read_bytes()
        else:
            self._ps_legacy_bytes = None
        return self

    def restore(self) -> None:
        if self.runtime_dir.exists():
            for item in list(self.runtime_dir.iterdir()):
                if self._matches(item.name) and item not in self._snapshots:
                    _remove_path(item)
        for path, data in self._snapshots.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            if os.path.lexists(path) and (path.is_dir() or path.is_symlink() or _is_junction(path)):
                _remove_path(path)
            _clear_readonly(path)
            path.write_bytes(data)
        if self.include_ps_legacy_token:
            if self._ps_legacy_bytes is None:
                _remove_path(self.ps_legacy_token)
            else:
                self.ps_legacy_token.parent.mkdir(parents=True, exist_ok=True)
                if os.path.lexists(self.ps_legacy_token) and (
                    self.ps_legacy_token.is_dir()
                    or self.ps_legacy_token.is_symlink()
                    or _is_junction(self.ps_legacy_token)
                ):
                    _remove_path(self.ps_legacy_token)
                _clear_readonly(self.ps_legacy_token)
                self.ps_legacy_token.write_bytes(self._ps_legacy_bytes)
        if not self._runtime_existed and self.runtime_dir.exists():
            try:
                if not any(self.runtime_dir.iterdir()):
                    self.runtime_dir.rmdir()
            except OSError:
                pass

    def __exit__(self, exc_type, exc, tb) -> None:
        self.restore()


def is_port_free(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.25)
        if probe.connect_ex((host, port)) == 0:
            return False
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def find_free_port(host: str = "127.0.0.1") -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((host, 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


@contextmanager
def exclusive_port_hold(port: int, host: str = "127.0.0.1") -> Iterator[socket.socket]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((host, port))
        sock.listen(1)
        yield sock
    finally:
        sock.close()


class BridgeStartupError(RuntimeError):
    def __init__(self, returncode: int | None, stdout_text: str, stderr_text: str, message: str = "") -> None:
        self.returncode = returncode
        self.stdout_text = stdout_text
        self.stderr_text = stderr_text
        detail = message or f"Bridge failed to start (rc={returncode})"
        super().__init__(f"{detail}\nstdout: {stdout_text}\nstderr: {stderr_text}")


class BridgeProcess:
    def __init__(
        self,
        cmd: Sequence[str],
        *,
        cwd: Path = ROOT,
        env: Mapping[str, str | None] | None = None,
        startup_timeout: float = 10.0,
    ) -> None:
        self.cmd = list(cmd)
        self.cwd = Path(cwd)
        self.startup_timeout = startup_timeout
        self.proc: subprocess.Popen[str] | None = None
        self.port: int | None = None
        self._cond = threading.Condition()
        self._stdout_lines: list[str] = []
        self._stderr_lines: list[str] = []
        self._threads: list[threading.Thread] = []
        merged_env = os.environ.copy()
        merged_env["PYTHONUTF8"] = "1"
        merged_env["PYTHONIOENCODING"] = "utf-8"
        if env:
            for k, v in env.items():
                if v is None:
                    merged_env.pop(k, None)
                else:
                    merged_env[k] = v
        self._env = merged_env

    @property
    def stdout_text(self) -> str:
        with self._cond:
            return "".join(self._stdout_lines)

    @property
    def stderr_text(self) -> str:
        with self._cond:
            return "".join(self._stderr_lines)

    def _drain(self, pipe, target: list[str], parse_port: bool) -> None:
        try:
            for line in iter(pipe.readline, ""):
                with self._cond:
                    target.append(line)
                    if parse_port and self.port is None:
                        m = re.search(r"127\.0\.0\.1:(\d+)", line)
                        if m:
                            self.port = int(m.group(1))
                    self._cond.notify_all()
        finally:
            try:
                pipe.close()
            except OSError:
                pass
            with self._cond:
                self._cond.notify_all()

    def start(self) -> "BridgeProcess":
        self.proc = subprocess.Popen(
            self.cmd,
            cwd=str(self.cwd),
            env=self._env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        t_out = threading.Thread(target=self._drain, args=(self.proc.stdout, self._stdout_lines, True), daemon=True)
        t_err = threading.Thread(target=self._drain, args=(self.proc.stderr, self._stderr_lines, False), daemon=True)
        self._threads = [t_out, t_err]
        t_out.start()
        t_err.start()

        deadline = time.monotonic() + self.startup_timeout
        with self._cond:
            while self.port is None:
                rc = self.proc.poll()
                if rc is not None:
                    break
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cond.wait(rem)

        if self.port is None:
            rc = self.proc.poll()
            self.stop()
            raise BridgeStartupError(rc, self.stdout_text, self.stderr_text)
        return self

    def stop(self) -> int | None:
        if self.proc is None:
            return None
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5.0)
        for t in self._threads:
            t.join(timeout=2.0)
        return self.proc.returncode

    def __enter__(self) -> "BridgeProcess":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


def start_bridge_subprocess(
    app: str,
    port: int | None = 0,
    *,
    kind: str = "core",
    extra_args: Sequence[str] = (),
    env: Mapping[str, str | None] | None = None,
    startup_timeout: float = 10.0,
) -> BridgeProcess:
    if kind == "core":
        cmd = [sys.executable, "-u", "-m", "core.bridge", "--app", app]
        if port is not None:
            cmd.extend(["--port", str(port)])
        cmd.extend(extra_args)
    elif kind == "photoshop_uxp":
        cmd = [sys.executable, "-u", str(ROOT / "photoshop" / "uxp_bridge.py"), *extra_args]
    else:
        raise ValueError(f"Unknown bridge kind: {kind!r}")
    return BridgeProcess(cmd, cwd=ROOT, env=env, startup_timeout=startup_timeout)


def run_bridge_cli(
    args: Sequence[str],
    *,
    env: Mapping[str, str | None] | None = None,
    timeout: float = 10.0,
) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    merged["PYTHONUTF8"] = "1"
    merged["PYTHONIOENCODING"] = "utf-8"
    if env:
        for k, v in env.items():
            if v is None:
                merged.pop(k, None)
            else:
                merged[k] = v
    return subprocess.run(
        [sys.executable, "-m", "core.bridge", *args],
        cwd=str(ROOT),
        env=merged,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


class BridgeHttpClient:
    def __init__(
        self,
        port: int,
        token: str | None = None,
        app: str | None = None,
        timeout: float = 5.0,
    ) -> None:
        self.port = port
        if token is None and app is not None:
            tok_file = ROOT / ".runtime" / f"{app}-token.txt"
            if tok_file.is_file():
                token = tok_file.read_text(encoding="utf-8").strip()
        self.token = token
        self.timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        raw_body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        omit_auth: bool = False,
        omit_content_type: bool = False,
        header_pairs: Sequence[tuple[str, str]] | None = None,
        timeout: float | None = None,
    ) -> tuple[int, dict[str, str], Any]:
        eff_timeout = self.timeout if timeout is None else timeout
        if raw_body is not None:
            payload_bytes: bytes | None = raw_body
        elif body is not None:
            payload_bytes = json.dumps(body, allow_nan=False, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        else:
            payload_bytes = None

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=eff_timeout)
        try:
            if header_pairs is not None:
                conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
                for hk, hv in header_pairs:
                    conn.putheader(hk, hv)
                conn.endheaders(payload_bytes)
            else:
                req_headers: dict[str, str] = {}
                if not omit_auth and self.token is not None:
                    req_headers["Authorization"] = f"Bearer {self.token}"
                if payload_bytes is not None and not omit_content_type:
                    req_headers["Content-Type"] = "application/json"
                if headers:
                    req_headers.update(headers)
                conn.request(method, path, body=payload_bytes, headers=req_headers)
            resp = conn.getresponse()
            raw_resp = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            text_resp = raw_resp.decode("utf-8", errors="replace")
            try:
                parsed = json.loads(text_resp) if text_resp else None
            except ValueError:
                parsed = text_resp
            return resp.status, resp_headers, parsed
        finally:
            conn.close()

    def health(self) -> tuple[int, dict[str, str], Any]:
        return self.request("GET", "/health")

    def next_job(self) -> tuple[int, dict[str, str], Any]:
        return self.request("GET", "/next")

    def post_call(self, operation: str, args: dict[str, Any], timeout: float = 30.0) -> tuple[int, dict[str, str], Any]:
        return self.request("POST", "/call", {"operation": operation, "args": args, "timeout": timeout}, timeout=timeout + 5.0)

    def post_result(self, job_id: str, result: dict[str, Any]) -> tuple[int, dict[str, str], Any]:
        return self.request("POST", "/result", {"id": job_id, "result": result})

    def clear_unknown(self, job_id: str | None = None) -> tuple[int, dict[str, str], Any]:
        body = {"job_id": job_id} if job_id is not None else {}
        return self.request("POST", "/clear-unknown", body)

    def options(self, path: str, headers: Mapping[str, str] | None = None) -> tuple[int, dict[str, str], Any]:
        return self.request("OPTIONS", path, omit_auth=True, headers=headers)


def raw_http_socket(
    port: int,
    raw_bytes: bytes,
    *,
    rst_after_send: bool = False,
    delay_before_rst: float = 0.0,
    read_timeout: float = 2.0,
) -> bytes:
    sock = socket.create_connection(("127.0.0.1", port), timeout=read_timeout)
    try:
        sock.sendall(raw_bytes)
        if rst_after_send:
            if delay_before_rst > 0:
                time.sleep(delay_before_rst)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            return b""
        sock.shutdown(socket.SHUT_WR)
        chunks: list[bytes] = []
        while True:
            try:
                data = sock.recv(65536)
            except (TimeoutError, OSError):
                break
            if not data:
                break
            chunks.append(data)
        return b"".join(chunks)
    finally:
        sock.close()


class MockPanelWorker:
    """Opaque-box HTTP polling worker for /next and /result."""

    def __init__(
        self,
        port: int,
        token: str,
        *,
        poll_interval: float = 0.03,
        handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.client = BridgeHttpClient(port, token=token, timeout=3.0)
        self.poll_interval = poll_interval
        self._handler = handler or (lambda job: {"success": True, "echo": job.get("operation"), "args": job.get("args")})
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._hold_event: threading.Event | None = None
        self._cond = threading.Condition()
        self.claimed_jobs: list[dict[str, Any]] = []
        self.delivered_results: list[tuple[str, dict[str, Any], Any]] = []
        self.errors: list[str] = []
        self._thread: threading.Thread | None = None

    def set_handler(self, fn: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        self._handler = fn

    def hold_results(self, gate_event: threading.Event) -> None:
        self._hold_event = gate_event

    def release_results(self) -> None:
        if self._hold_event is not None:
            self._hold_event.set()
            self._hold_event = None

    def pause(self) -> None:
        self._paused.set()

    def resume(self) -> None:
        self._paused.clear()
        with self._cond:
            self._cond.notify_all()

    def _run(self) -> None:
        while not self._stop.is_set():
            if self._paused.is_set():
                self._stop.wait(self.poll_interval)
                continue
            try:
                status, _, data = self.client.next_job()
                if status == 200 and isinstance(data, dict) and data.get("job"):
                    job = data["job"]
                    with self._cond:
                        self.claimed_jobs.append(job)
                        self._cond.notify_all()
                    hold = self._hold_event
                    if hold is not None:
                        while not hold.is_set() and not self._stop.is_set():
                            hold.wait(0.05)
                        if self._stop.is_set():
                            break
                    res = self._handler(job)
                    if res is not None:
                        r_status, _, r_data = self.client.post_result(job["id"], res)
                        with self._cond:
                            self.delivered_results.append((job["id"], res, (r_status, r_data)))
                            self._cond.notify_all()
            except Exception as exc:  # noqa: BLE001
                with self._cond:
                    self.errors.append(repr(exc))
            self._stop.wait(self.poll_interval)

    def start(self) -> "MockPanelWorker":
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="mock-panel-worker", daemon=True)
        self._thread.start()
        return self

    def connect(self, timeout: float = 2.0) -> "MockPanelWorker":
        if self._thread is None:
            self.start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status, _, data = self.client.health()
            if status == 200 and isinstance(data, dict) and data.get("plugin_connected"):
                return self
            time.sleep(0.02)
        raise TimeoutError("MockPanelWorker failed to establish plugin_connected=True")

    def wait_for_claim(self, count: int = 1, timeout: float = 3.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while len(self.claimed_jobs) < count:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"Timed out waiting for {count} claimed job(s)")
                self._cond.wait(rem)
            return self.claimed_jobs[count - 1]

    def wait_for_delivery(self, count: int = 1, timeout: float = 3.0) -> tuple[str, dict[str, Any], Any]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while len(self.delivered_results) < count:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"Timed out waiting for {count} delivered result(s)")
                self._cond.wait(rem)
            return self.delivered_results[count - 1]

    def deliver_result(self, job_id: str, result: dict[str, Any]) -> tuple[int, dict[str, str], Any]:
        return self.client.post_result(job_id, result)

    def stop(self) -> None:
        self._stop.set()
        if self._hold_event is not None:
            self._hold_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def __enter__(self) -> "MockPanelWorker":
        return self.connect()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


MockWorker = MockPanelWorker
