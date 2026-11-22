"""Drive real AE CEP / Premiere UXP / Photoshop UXP JS clients in Node against a loopback bridge."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Mapping

from .bridge_harness import BridgeHttpClient

ROOT = Path(__file__).resolve().parents[3]
RUNNER_JS = Path(__file__).with_name("_node_worker_runner.js")


class NodeWorker:
    def __init__(
        self,
        app: str,
        port: int,
        token: str,
        *,
        poll_ms: int = 40,
        host_mode: str = "echo",
        rules: Mapping[str, Any] | None = None,
        startup_timeout: float = 8.0,
    ) -> None:
        self.app = app
        self.port = port
        self.token = token
        self.poll_ms = poll_ms
        self.host_mode = host_mode
        self.rules = dict(rules or {})
        self.startup_timeout = startup_timeout
        self.proc: subprocess.Popen[str] | None = None
        self.events: list[dict[str, Any]] = []
        self._stderr_lines: list[str] = []
        self._cond = threading.Condition()
        self._threads: list[threading.Thread] = []

    @property
    def stderr_text(self) -> str:
        with self._cond:
            return "".join(self._stderr_lines)

    def _read_stdout(self, pipe) -> None:
        try:
            for line in iter(pipe.readline, ""):
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    ev = {"event": "raw", "line": line}
                with self._cond:
                    self.events.append(ev)
                    self._cond.notify_all()
        finally:
            try:
                pipe.close()
            except OSError:
                pass
            with self._cond:
                self._cond.notify_all()

    def _read_stderr(self, pipe) -> None:
        try:
            for line in iter(pipe.readline, ""):
                with self._cond:
                    self._stderr_lines.append(line)
                    self._cond.notify_all()
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    def start(self) -> "NodeWorker":
        node_exe = shutil.which("node")
        if not node_exe:
            raise FileNotFoundError("node executable not found on PATH")
        cfg = {
            "root": str(ROOT),
            "app": self.app,
            "port": self.port,
            "token": self.token,
            "pollMs": self.poll_ms,
            "hostMode": self.host_mode,
            "rules": self.rules,
        }
        self.proc = subprocess.Popen(
            [node_exe, str(RUNNER_JS), json.dumps(cfg)],
            cwd=str(ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        t_out = threading.Thread(target=self._read_stdout, args=(self.proc.stdout,), daemon=True)
        t_err = threading.Thread(target=self._read_stderr, args=(self.proc.stderr,), daemon=True)
        self._threads = [t_out, t_err]
        t_out.start()
        t_err.start()

        try:
            deadline = time.monotonic() + self.startup_timeout
            with self._cond:
                while not any(e.get("event") == "ready" for e in self.events):
                    if self.proc.poll() is not None:
                        raise RuntimeError(
                            f"NodeWorker exited early (rc={self.proc.returncode}): events={self.events}, stderr={self.stderr_text}"
                        )
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise TimeoutError(f"NodeWorker timed out waiting for ready: events={self.events}, stderr={self.stderr_text}")
                    self._cond.wait(rem)
        except BaseException:
            self.stop()
            raise
        return self

    def wait_connected(self, timeout: float = 5.0) -> None:
        client = BridgeHttpClient(self.port, token=self.token, timeout=2.0)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status, _, body = client.health()
            if status == 200 and isinstance(body, dict) and body.get("plugin_connected"):
                return
            time.sleep(0.05)
        raise TimeoutError(f"NodeWorker did not connect on port {self.port}; events={self.events}, stderr={self.stderr_text}")

    def wait_dispatched(self, count: int = 1, timeout: float = 5.0) -> list[dict[str, Any]]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                dispatched = [e for e in self.events if e.get("event") == "dispatched"]
                if len(dispatched) >= count:
                    return dispatched
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"Timed out waiting for {count} dispatched events; got {dispatched}")
                self._cond.wait(rem)

    def stop(self) -> int | None:
        if self.proc is None:
            return None
        if self.proc.poll() is None:
            try:
                if self.proc.stdin is not None:
                    self.proc.stdin.write('{"cmd":"stop"}\n')
                    self.proc.stdin.flush()
                    self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=2.0)
        for t in self._threads:
            t.join(timeout=2.0)
        return self.proc.returncode

    def __enter__(self) -> "NodeWorker":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


def start_node_worker(
    app: str,
    port: int,
    token: str,
    *,
    poll_ms: int = 40,
    host_mode: str = "echo",
    rules: Mapping[str, Any] | None = None,
    startup_timeout: float = 8.0,
) -> NodeWorker:
    return NodeWorker(
        app,
        port,
        token,
        poll_ms=poll_ms,
        host_mode=host_mode,
        rules=rules,
        startup_timeout=startup_timeout,
    )


def run_node_bridge_e2e(
    app: str,
    port: int,
    token: str,
    fn: Callable[[NodeWorker], Any],
    *,
    poll_ms: int = 40,
    host_mode: str = "echo",
    rules: Mapping[str, Any] | None = None,
    connect_timeout: float = 5.0,
) -> Any:
    with start_node_worker(app, port, token, poll_ms=poll_ms, host_mode=host_mode, rules=rules) as worker:
        worker.wait_connected(timeout=connect_timeout)
        return fn(worker)
