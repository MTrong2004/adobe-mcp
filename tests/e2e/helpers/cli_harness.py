"""Subprocess CLI & isolated Windows APPDATA/TEMP/winreg sandbox harness."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Iterator, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[3]

_SITECUSTOMIZE_CODE = r'''
import json
import os
from pathlib import Path
import sys

_winreg_file = os.environ.get("ADOBE_E2E_WINREG_FILE")
if _winreg_file:
    class _FakeKey:
        def __init__(self, hive_name, subkey):
            self.hive_name = hive_name
            self.subkey = subkey

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def Close(self):
            return None

    class _FakeWinreg:
        HKEY_CLASSES_ROOT = 0x80000000
        HKEY_LOCAL_MACHINE = 0x80000002
        HKEY_CURRENT_USER = 0x80000001
        KEY_READ = 0x20019
        KEY_WRITE = 0x20006
        KEY_ALL_ACCESS = 0xF003F
        KEY_WOW64_64KEY = 0x0100
        KEY_WOW64_32KEY = 0x0200
        REG_SZ = 1
        REG_EXPAND_SZ = 2
        REG_DWORD = 4

        _HIVES = {
            HKEY_CLASSES_ROOT: "HKCR",
            HKEY_LOCAL_MACHINE: "HKLM",
            HKEY_CURRENT_USER: "HKCU",
        }

        def _load(self):
            p = Path(_winreg_file)
            if not p.exists():
                return {"HKCR": {}, "HKLM": {}, "HKCU": {}, "reads": [], "writes": []}
            return json.loads(p.read_text(encoding="utf-8"))

        def _save(self, data):
            p = Path(_winreg_file)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            os.replace(tmp, p)

        def _hive_name(self, key_or_hive):
            if isinstance(key_or_hive, _FakeKey):
                return key_or_hive.hive_name, key_or_hive.subkey
            if key_or_hive in self._HIVES:
                return self._HIVES[key_or_hive], ""
            raise OSError(6, "Invalid registry handle")

        def _norm(self, path):
            if path is None:
                return ""
            if not isinstance(path, str):
                raise TypeError(f"Registry sub_key must be str or None, not {type(path).__name__}")
            return "\\".join(part for part in path.replace("/", "\\").split("\\") if part)

        def _full_path(self, base, sub_key):
            b = self._norm(base)
            s = self._norm(sub_key)
            if b and s:
                return f"{b}\\{s}"
            return b or s

        def _find_key_name(self, hive_dict, full_path):
            target = self._norm(full_path).lower()
            for k in hive_dict:
                if self._norm(k).lower() == target:
                    return k
            return None

        def _children(self, hive_dict, full_path):
            norm_full = self._norm(full_path)
            prefix = (norm_full.lower() + "\\") if norm_full else ""
            seen = {}
            for k in hive_dict:
                nk = self._norm(k)
                nkl = nk.lower()
                if prefix:
                    if not nkl.startswith(prefix):
                        continue
                    rest = nk[len(norm_full) + 1:]
                else:
                    rest = nk
                if not rest:
                    continue
                child = rest.split("\\", 1)[0]
                seen.setdefault(child.lower(), child)
            return list(seen.values())

        def OpenKey(self, key, sub_key, reserved=0, access=KEY_READ):
            hive_name, base = self._hive_name(key)
            full = self._full_path(base, sub_key)
            data = self._load()
            hive_dict = data.setdefault(hive_name, {})
            exact = self._find_key_name(hive_dict, full)
            children = self._children(hive_dict, full)
            if full and exact is None and not children:
                raise FileNotFoundError(2, f"Registry key not found: {hive_name}\\{full}")
            data.setdefault("reads", []).append({"op": "OpenKey", "hive": hive_name, "subkey": full})
            self._save(data)
            return _FakeKey(hive_name, self._norm(exact if exact is not None else full))

        OpenKeyEx = OpenKey

        def CreateKey(self, key, sub_key):
            hive_name, base = self._hive_name(key)
            full = self._full_path(base, sub_key)
            data = self._load()
            hive_dict = data.setdefault(hive_name, {})
            exact = self._find_key_name(hive_dict, full)
            if exact is None:
                if full:
                    hive_dict[full] = {}
                exact = full
            data.setdefault("writes", []).append({"op": "CreateKey", "hive": hive_name, "subkey": exact})
            self._save(data)
            return _FakeKey(hive_name, exact)

        def CreateKeyEx(self, key, sub_key, reserved=0, access=KEY_ALL_ACCESS):
            return self.CreateKey(key, sub_key)

        def QueryInfoKey(self, key):
            hive_name, full = self._hive_name(key)
            data = self._load()
            hive_dict = data.get(hive_name, {})
            children = self._children(hive_dict, full)
            exact = self._find_key_name(hive_dict, full)
            values = hive_dict.get(exact, {}) if exact is not None else {}
            return (len(children), len(values), 0)

        def EnumKey(self, key, index):
            hive_name, full = self._hive_name(key)
            data = self._load()
            children = self._children(data.get(hive_name, {}), full)
            if index < 0 or index >= len(children):
                raise OSError(259, "No more data is available")
            return children[index]

        def EnumValue(self, key, index):
            hive_name, full = self._hive_name(key)
            data = self._load()
            hive_dict = data.get(hive_name, {})
            exact = self._find_key_name(hive_dict, full)
            items = list(hive_dict.get(exact, {}).items()) if exact is not None else []
            if index < 0 or index >= len(items):
                raise OSError(259, "No more data is available")
            name, val = items[index]
            vtype = self.REG_DWORD if isinstance(val, int) else self.REG_SZ
            return (name, val, vtype)

        def QueryValueEx(self, key, value_name):
            hive_name, full = self._hive_name(key)
            data = self._load()
            hive_dict = data.get(hive_name, {})
            exact = self._find_key_name(hive_dict, full)
            if exact is None:
                raise FileNotFoundError(2, f"Registry key not found: {hive_name}\\{full}")
            values = hive_dict[exact]
            target_name = "" if value_name is None else value_name
            for k, v in values.items():
                if k.lower() == target_name.lower():
                    data.setdefault("reads", []).append({"op": "QueryValueEx", "hive": hive_name, "subkey": exact, "name": k})
                    self._save(data)
                    vtype = self.REG_DWORD if isinstance(v, int) else self.REG_SZ
                    return (v, vtype)
            raise FileNotFoundError(2, f"Registry value not found: {value_name}")

        def SetValueEx(self, key, value_name, reserved, reg_type, value):
            hive_name, full = self._hive_name(key)
            data = self._load()
            hive_dict = data.setdefault(hive_name, {})
            exact = self._find_key_name(hive_dict, full)
            if exact is None:
                exact = self._norm(full)
            target_name = "" if value_name is None else value_name
            hive_dict.setdefault(exact, {})[target_name] = value
            data.setdefault("writes", []).append(
                {"op": "SetValueEx", "hive": hive_name, "subkey": exact, "name": target_name, "type": reg_type, "value": value}
            )
            self._save(data)

        def CloseKey(self, key):
            return None

    sys.modules["winreg"] = _FakeWinreg()
'''


@dataclass(frozen=True)
class CliResult:
    returncode: int
    stdout: str
    stderr: str
    args: tuple[str, ...]
    cwd: Path
    env_dirs: "IsolatedEnvDirs | None"

    def json_stdout(self) -> Any:
        return json.loads(self.stdout)


@dataclass(frozen=True)
class IsolatedEnvDirs:
    root: Path
    appdata: Path
    localappdata: Path
    temp: Path
    tmp: Path
    cwd: Path
    home: Path
    winreg_file: Path | None = None
    py_shim: Path | None = None
    env: dict[str, str] = field(default_factory=dict, repr=False)

    def read_winreg(self) -> dict[str, Any]:
        if self.winreg_file is None or not self.winreg_file.exists():
            return {"HKCR": {}, "HKLM": {}, "HKCU": {}, "reads": [], "writes": []}
        return json.loads(self.winreg_file.read_text(encoding="utf-8"))


def isolated_env(
    tmp_root: Path,
    extra: Mapping[str, str | None] | None = None,
    *,
    include_appdata: bool = True,
    registry_state: Mapping[str, Any] | None = None,
    sandbox_winreg: bool = True,
) -> tuple[dict[str, str], Path | None]:
    tmp_root = Path(tmp_root)
    env = os.environ.copy()

    # Preserve real uv cache/python directories BEFORE overriding APPDATA/LOCALAPPDATA.
    if "UV_CACHE_DIR" not in env and env.get("LOCALAPPDATA"):
        uv_cache = Path(env["LOCALAPPDATA"]) / "uv" / "cache"
        if uv_cache.exists():
            env["UV_CACHE_DIR"] = str(uv_cache)
    if "UV_PYTHON_INSTALL_DIR" not in env and env.get("APPDATA"):
        uv_python = Path(env["APPDATA"]) / "uv" / "python"
        if uv_python.exists():
            env["UV_PYTHON_INSTALL_DIR"] = str(uv_python)

    appdata_dir = tmp_root / "appdata"
    localappdata_dir = tmp_root / "localappdata"
    temp_dir = tmp_root / "temp"
    home_dir = tmp_root / "home"
    for d in (localappdata_dir, temp_dir, home_dir):
        d.mkdir(parents=True, exist_ok=True)
    if include_appdata:
        appdata_dir.mkdir(parents=True, exist_ok=True)
        env["APPDATA"] = str(appdata_dir)
    else:
        env.pop("APPDATA", None)

    env["LOCALAPPDATA"] = str(localappdata_dir)
    env["TEMP"] = str(temp_dir)
    env["TMP"] = str(temp_dir)
    env["USERPROFILE"] = str(home_dir)
    env["HOME"] = str(home_dir)
    drive, tail = os.path.splitdrive(str(home_dir))
    if drive:
        env["HOMEDRIVE"] = drive
        env["HOMEPATH"] = tail
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    winreg_file: Path | None = None
    if sandbox_winreg or registry_state is not None:
        winreg_file = tmp_root / "winreg.json"
        initial = {
            "HKCR": dict((registry_state or {}).get("HKCR", {})),
            "HKLM": dict((registry_state or {}).get("HKLM", {})),
            "HKCU": dict((registry_state or {}).get("HKCU", {})),
            "reads": [],
            "writes": [],
        }
        winreg_file.write_text(json.dumps(initial, indent=2), encoding="utf-8")
        py_shim = tmp_root / "py_shim"
        py_shim.mkdir(parents=True, exist_ok=True)
        (py_shim / "sitecustomize.py").write_text(_SITECUSTOMIZE_CODE, encoding="utf-8")
        env["ADOBE_E2E_WINREG_FILE"] = str(winreg_file)
        old_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{py_shim}{os.pathsep}{old_pp}" if old_pp else str(py_shim)

    if extra:
        for k, v in extra.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v

    return env, winreg_file


@contextmanager
def isolated_cli_env(
    *,
    prefix: str = "adobe_e2e_cli_",
    create_unicode_cwd: bool = False,
    isolate_localappdata: bool = True,
    include_appdata: bool = True,
    registry_state: Mapping[str, Any] | None = None,
    sandbox_winreg: bool = True,
    extra_env: Mapping[str, str | None] | None = None,
) -> Iterator[IsolatedEnvDirs]:
    with tempfile.TemporaryDirectory(prefix=prefix) as tmp:
        root = Path(tmp)
        cwd_dir = root / ("adobe cwd tiếng Việt" if create_unicode_cwd else "cwd")
        cwd_dir.mkdir(parents=True, exist_ok=True)
        extra = dict(extra_env or {})
        if not isolate_localappdata and "LOCALAPPDATA" in os.environ:
            extra.setdefault("LOCALAPPDATA", os.environ["LOCALAPPDATA"])
        env, winreg_file = isolated_env(
            root,
            extra=extra,
            include_appdata=include_appdata,
            registry_state=registry_state,
            sandbox_winreg=sandbox_winreg,
        )
        dirs = IsolatedEnvDirs(
            root=root,
            appdata=Path(env["APPDATA"]) if "APPDATA" in env else root / "appdata",
            localappdata=Path(env["LOCALAPPDATA"]),
            temp=Path(env["TEMP"]),
            tmp=Path(env["TMP"]),
            cwd=cwd_dir,
            home=Path(env["HOME"]),
            winreg_file=winreg_file,
            py_shim=root / "py_shim" if winreg_file is not None else None,
            env=env,
        )
        yield dirs


def run_cli(
    args: Sequence[str | Path],
    *,
    cwd: str | Path | None = None,
    env: Mapping[str, str | None] | None = None,
    env_dirs: IsolatedEnvDirs | None = None,
    timeout: float = 60.0,
    stdin_text: str | None = None,
) -> CliResult:
    cmd = [str(a) for a in args]
    run_cwd = Path(cwd) if cwd is not None else (env_dirs.cwd if env_dirs is not None else ROOT)
    base_env = dict(env_dirs.env if env_dirs is not None else os.environ)
    base_env.setdefault("PYTHONUTF8", "1")
    base_env.setdefault("PYTHONIOENCODING", "utf-8")
    if env:
        for k, v in env.items():
            if v is None:
                base_env.pop(k, None)
            else:
                base_env[k] = v
    proc = subprocess.Popen(
        cmd,
        cwd=str(run_cwd),
        env=base_env,
        stdin=subprocess.PIPE if stdin_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        out, err = proc.communicate(input=stdin_text, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
                timeout=10,
            )
        else:
            proc.kill()
        try:
            out, err = proc.communicate(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            out = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", errors="replace")
            err = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", errors="replace")
        raise TimeoutError(f"CLI timed out after {timeout}s: {cmd}\nstdout: {out}\nstderr: {err}") from exc
    return CliResult(
        returncode=proc.returncode,
        stdout=out,
        stderr=err,
        args=tuple(cmd),
        cwd=run_cwd,
        env_dirs=env_dirs,
    )


def run_script(
    script_relpath: str | Path,
    script_args: Sequence[str | Path] = (),
    *,
    use_uv: bool = False,
    uv_with: Sequence[str] = (),
    cwd: str | Path | None = None,
    env: Mapping[str, str | None] | None = None,
    env_dirs: IsolatedEnvDirs | None = None,
    timeout: float = 60.0,
    repo_root: Path = ROOT,
) -> CliResult:
    script_path = Path(script_relpath)
    if not script_path.is_absolute():
        script_path = repo_root / script_path
    if use_uv:
        uv = shutil.which("uv")
        if not uv:
            raise FileNotFoundError("uv executable not found on PATH")
        cmd: list[str] = [uv, "run"]
        for pkg in uv_with:
            cmd.extend(["--with", pkg])
        if uv_with:
            cmd.extend(["python", str(script_path), *(str(a) for a in script_args)])
        else:
            cmd.extend(["--script", str(script_path), *(str(a) for a in script_args)])
    else:
        cmd = [sys.executable, str(script_path), *(str(a) for a in script_args)]
    return run_cli(cmd, cwd=cwd, env=env, env_dirs=env_dirs, timeout=timeout)


class CliProcess:
    def __init__(
        self,
        cmd: Sequence[str],
        *,
        cwd: Path = ROOT,
        env: Mapping[str, str | None] | None = None,
        port_to_wait: int | None = None,
        startup_timeout: float = 10.0,
    ) -> None:
        self.cmd = list(cmd)
        self.cwd = Path(cwd)
        self.port_to_wait = port_to_wait
        self.startup_timeout = startup_timeout
        self.proc: subprocess.Popen[str] | None = None
        self.port: int | None = None
        self._cond = threading.Condition()
        self._stdout_lines: list[str] = []
        self._stderr_lines: list[str] = []
        self._threads: list[threading.Thread] = []
        merged = os.environ.copy()
        merged.setdefault("PYTHONUTF8", "1")
        merged.setdefault("PYTHONIOENCODING", "utf-8")
        if env:
            for k, v in env.items():
                if v is None:
                    merged.pop(k, None)
                else:
                    merged[k] = v
        self._env = merged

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

    def start(self) -> "CliProcess":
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

        if self.port_to_wait is not None:
            deadline = time.monotonic() + self.startup_timeout
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    raise RuntimeError(
                        f"CLI process exited early (rc={self.proc.returncode}): stdout={self.stdout_text}, stderr={self.stderr_text}"
                    )
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.settimeout(0.2)
                    if sock.connect_ex(("127.0.0.1", self.port_to_wait)) == 0:
                        self.port = self.port_to_wait
                        return self
                time.sleep(0.05)
            self.stop()
            raise TimeoutError(
                f"Timed out waiting for port {self.port_to_wait}: stdout={self.stdout_text}, stderr={self.stderr_text}"
            )
        return self

    def stop(self) -> int | None:
        if self.proc is None:
            return None
        if self.proc.poll() is None:
            if sys.platform == "win32":
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                        capture_output=True,
                        check=False,
                        timeout=10,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    self.proc.terminate()
                if self.proc.poll() is None:
                    try:
                        self.proc.wait(timeout=4.0)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait(timeout=4.0)
            else:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=4.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=4.0)
        for t in self._threads:
            t.join(timeout=2.0)
        return self.proc.returncode

    def __enter__(self) -> "CliProcess":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


def start_cli_process(
    script_relpath: str | Path,
    script_args: Sequence[str | Path] = (),
    *,
    cwd: Path = ROOT,
    env: Mapping[str, str | None] | None = None,
    env_dirs: IsolatedEnvDirs | None = None,
    port_to_wait: int | None = None,
    startup_timeout: float = 10.0,
) -> CliProcess:
    script_path = Path(script_relpath)
    if not script_path.is_absolute():
        script_path = ROOT / script_path
    cmd = [sys.executable, "-u", str(script_path), *(str(a) for a in script_args)]
    merged = dict(env_dirs.env if env_dirs is not None else os.environ)
    if env:
        for k, v in env.items():
            if v is None:
                merged.pop(k, None)
            else:
                merged[k] = v
    return CliProcess(cmd, cwd=cwd, env=merged, port_to_wait=port_to_wait, startup_timeout=startup_timeout)
