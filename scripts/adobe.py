#!/usr/bin/env python3
"""Local Adobe MCP operations. Uses only Python's standard library."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
APPS = ("aftereffects", "premiere", "photoshop")
BRIDGE_CALL_APPS = ("aftereffects", "premiere", "photoshop-uxp")
PORTS = {"aftereffects": 8767, "premiere": 8768, "photoshop": 8766}


def capability(name):
    executable = shutil.which(name)
    if not executable:
        return {"available": False}
    try:
        result = subprocess.run([executable, "-version" if name in ("ffmpeg", "ffprobe") else "--version"], capture_output=True, text=True, timeout=10)
        line = (result.stdout or result.stderr).splitlines()[0]
        # Emit a version only, never arbitrary tool output or environment values.
        match = re.search(r"\d+(?:\.\d+){1,3}", line)
        return {"available": result.returncode == 0, "path": executable, "version": match.group() if match else "unknown"}
    except (OSError, subprocess.TimeoutExpired, IndexError):
        return {"available": False, "path": executable}


def _version_sort_key(executable: Path) -> tuple[int, ...]:
    version_dir = executable.parent.parent if executable.parent.name.lower() == "support files" else executable.parent
    return tuple(int(part) for part in re.findall(r"\d+", version_dir.name))


def find_premiere_executable(directories):
    candidates = [
        Path(directory) / "Adobe Premiere Pro.exe"
        for directory in directories
        if Path(directory).name.lower().startswith("adobe premiere pro")
        and (Path(directory) / "Adobe Premiere Pro.exe").is_file()
    ]
    candidates.sort(key=_version_sort_key, reverse=True)
    return candidates[0] if candidates else None


def find_photoshop_executable(directories):
    candidates = [
        Path(directory) / "Photoshop.exe"
        for directory in directories
        if "photoshop" in Path(directory).name.lower()
        and (Path(directory) / "Photoshop.exe").is_file()
    ]
    candidates.sort(key=_version_sort_key, reverse=True)
    return candidates[0] if candidates else None


def find_aftereffects_executable(directories):
    candidates = []
    for directory in directories:
        base = Path(directory)
        lower_name = base.name.lower()
        if "after effects" not in lower_name and lower_name != "support files":
            continue
        for rel in (Path("Support Files") / "AfterFX.exe", Path("AfterFX.exe")):
            candidate = base / rel
            if candidate.is_file():
                candidates.append(candidate)
    candidates.sort(key=_version_sort_key, reverse=True)
    return candidates[0] if candidates else None


def _add_unique_dir(paths: list[str], seen: set[str], candidate: Path) -> None:
    norm = os.path.normcase(str(candidate))
    if norm not in seen:
        seen.add(norm)
        paths.append(str(candidate))


def adobe_installs():
    """Only Adobe uninstall records and the two explicitly approved roots."""
    found = []
    if sys.platform == "win32":
        import winreg
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for branch in (r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"):
                try:
                    with winreg.OpenKey(hive, branch) as parent:
                        for index in range(winreg.QueryInfoKey(parent)[0]):
                            try:
                                with winreg.OpenKey(parent, winreg.EnumKey(parent, index)) as item:
                                    name = winreg.QueryValueEx(item, "DisplayName")[0]
                                    if "adobe" not in name.lower() and "uxp developer" not in name.lower():
                                        continue
                                    record = {"name": name}
                                    for key, label in (("DisplayVersion", "version"), ("InstallLocation", "location")):
                                        try:
                                            record[label] = winreg.QueryValueEx(item, key)[0]
                                        except OSError:
                                            pass
                                    found.append(record)
                            except OSError:
                                continue
                except OSError:
                    pass
    paths: list[str] = []
    seen: set[str] = set()
    for base in (Path("C:/Program Files/Adobe"), Path("D:/Default_app")):
        if not base.is_dir():
            continue
        # Two levels only: no recursive disk/home search.
        for directory in base.iterdir():
            if directory.is_dir() and "adobe" in directory.name.lower():
                _add_unique_dir(paths, seen, directory)
                for child in directory.iterdir():
                    if child.is_dir() and "adobe" in child.name.lower():
                        _add_unique_dir(paths, seen, child)
    for item in found:
        loc = item.get("location")
        if not isinstance(loc, str) or not loc.strip():
            continue
        loc_path = Path(loc.strip())
        if not loc_path.is_dir():
            continue
        _add_unique_dir(paths, seen, loc_path)
        try:
            for child in loc_path.iterdir():
                if child.is_dir():
                    low = child.name.lower()
                    if any(tag in low for tag in ("adobe", "after effects", "photoshop", "premiere", "support files")):
                        _add_unique_dir(paths, seen, child)
        except OSError:
            pass
    premiere = find_premiere_executable(paths)
    photoshop = find_photoshop_executable(paths)
    aftereffects = find_aftereffects_executable(paths)
    udt_candidates = [Path("C:/Program Files/Adobe/Adobe UXP Developer Tool/Adobe UXP Developer Tool.exe"), Path("C:/Program Files/Adobe/UXP Developer Tool/UXP Developer Tool.exe"), Path("D:/Default_app/Adobe UXP Developer Tool/Adobe UXP Developer Tool.exe")]
    udt_detected = any("uxp developer" in item["name"].lower() for item in found) or any(path.is_file() for path in udt_candidates)
    return {
        "uninstall_records": found,
        "directories": paths,
        "premiere_executable": {"path": str(premiere) if premiere else None, "exists": premiere is not None},
        "photoshop_executable": {"path": str(photoshop) if photoshop else None, "exists": photoshop is not None},
        "aftereffects_executable": {"path": str(aftereffects) if aftereffects else None, "exists": aftereffects is not None},
        "uxp_developer_tool": {"detected": udt_detected, "checked_executables": [str(path) for path in udt_candidates], "next_step": "In Premiere enable developer mode and restart; UDT Add manifest, Load & Watch, then open Window > UXP Plugins."},
    }


def _ae_cep_status():
    source = ROOT / "aftereffects" / "cep"
    manifest = source / "CSXS" / "manifest.xml"
    status = {
        "extension_id": None,
        "installed": False,
        "in_sync": False,
        "csxs_key": None,
        "player_debug_mode": None,
        "player_debug_mode_enabled": False,
    }
    if not manifest.is_file():
        return status
    try:
        xml = ET.parse(manifest).getroot()
    except (OSError, ET.ParseError):
        return status
    extension_id = xml.attrib.get("ExtensionBundleId", "")
    runtime = xml.find(".//RequiredRuntime[@Name='CSXS']")
    version = runtime.attrib.get("Version", "11.0") if runtime is not None else "11.0"
    major = version.split(".")[0]
    csxs_key = f"CSXS.{major}" if major.isdigit() else None
    status["extension_id"] = extension_id or None
    status["csxs_key"] = csxs_key

    appdata = os.environ.get("APPDATA")
    if appdata and extension_id:
        target = Path(appdata).resolve() / "Adobe" / "CEP" / "extensions" / extension_id
        if target.is_dir():
            status["installed"] = True
            try:
                src_files = {
                    p.relative_to(source): p.read_bytes()
                    for p in source.rglob("*")
                    if p.is_file()
                }
                dst_files = {
                    p.relative_to(target): p.read_bytes()
                    for p in target.rglob("*")
                    if p.is_file()
                }
                status["in_sync"] = src_files == dst_files
            except OSError:
                status["in_sync"] = False

    if sys.platform == "win32" and csxs_key:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"Software\Adobe\{csxs_key}") as key:
                val = winreg.QueryValueEx(key, "PlayerDebugMode")[0]
            status["player_debug_mode"] = str(val)
            status["player_debug_mode_enabled"] = str(val) == "1"
        except OSError:
            pass
    return status


def doctor_report():
    bridges = {}
    for app in PORTS:
        try:
            from core.client import BridgeClient
            result = BridgeClient(app).health()
            token_present = (ROOT / ".runtime" / f"{app}-token.txt").is_file() or (
                app == "photoshop" and (ROOT / "photoshop" / "bridge-token.txt").is_file()
            )
            # Whitelist fields: bridge payloads or bearer tokens never enter output.
            bridges[app] = {"port": PORTS[app], "token_present": token_present, "reachable": result.get("success") is True, "plugin_connected": result.get("plugin_connected") is True}
            if not result.get("success"):
                err = result.get("error", {})
                code = err.get("code") if isinstance(err, dict) else None
                bridges[app]["error_code"] = code if code in {"disconnected", "unauthorized", "http_error", "timeout", "invalid_response", "validation_error"} else "unavailable"
        except (ImportError, OSError, ValueError):
            bridges[app] = {"reachable": False, "plugin_connected": False, "error_code": "bridge_not_ready"}
    manifests = {}
    for app, relative in (("aftereffects", "aftereffects/cep/CSXS/manifest.xml"), ("premiere", "premiere/uxp-plugin/manifest.json"), ("photoshop", "photoshop/uxp-plugin/manifest.json")):
        path = ROOT / relative
        valid = False
        if path.is_file():
            try:
                ET.parse(path) if path.suffix == ".xml" else json.loads(path.read_text(encoding="utf-8"))
                valid = True
            except (ValueError, ET.ParseError):
                pass
        manifests[app] = {"path": str(path), "valid": valid}
    return {"root": str(ROOT), "capabilities": {name: capability(name) for name in ("uv", "python", "node", "ffmpeg", "ffprobe")}, "adobe": adobe_installs(), "bridges": bridges, "manifests": manifests, "ae_cep": _ae_cep_status(), "uxp_installation": "Manual UXP Developer Tool Add/Load required; manifest presence does not prove installed or connected."}


def mcp_config(apps):
    uv = shutil.which("uv") or "uv"
    return {"mcpServers": {f"adobe-{app}": {"command": uv, "args": ["run", "--script", str(ROOT / app / "server.py")]} for app in apps}}


def install_ae(force=False, enable_debug=False, *, quiet=False):
    source = ROOT / "aftereffects" / "cep"
    manifest = source / "CSXS" / "manifest.xml"
    if not manifest.is_file():
        raise ValueError("AE CEP panel source is unavailable; finish the panel build first.")
    xml = ET.parse(manifest).getroot()
    extension_id = xml.attrib.get("ExtensionBundleId", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", extension_id) or extension_id in (".", ".."):
        raise ValueError("Panel manifest has an unsafe ExtensionBundleId.")
    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise ValueError("APPDATA is unavailable; run this installer on Windows.")
    parent = Path(appdata).resolve() / "Adobe" / "CEP" / "extensions"
    target = parent / extension_id
    # Existing symlinks/junctions could redirect writes outside the known extension target.
    if os.path.normcase(str(parent.resolve())) != os.path.normcase(str(parent.absolute())):
        raise ValueError("Refusing a redirected CEP extensions parent.")
    if target.is_symlink() or (os.path.lexists(target) and os.path.normcase(str(target.resolve())) != os.path.normcase(str(target.absolute()))):
        raise ValueError("Refusing a redirected extension target.")
    backup = None
    if target.exists():
        if not force:
            raise ValueError(f"Extension already exists at {target}; use --force to preserve it as a backup and replace it.")
        backup = target.with_name(target.name + ".backup-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"))
        target.rename(backup)
        if not quiet:
            print(f"Backup: {backup}")
    parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, target)
    if not quiet:
        print(f"Copied AE panel: {target}")
    csxs_key = None
    if enable_debug:
        if sys.platform != "win32":
            raise ValueError("PlayerDebugMode requires Windows.")
        import winreg
        # Set only the manifest's declared CSXS runtime; explicit opt-in only.
        runtime = xml.find(".//RequiredRuntime[@Name='CSXS']")
        version = runtime.attrib.get("Version", "11.0") if runtime is not None else "11.0"
        major = version.split(".")[0]
        if not major.isdigit():
            raise ValueError("Invalid CSXS runtime version.")
        csxs_key = f"CSXS.{major}"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Adobe\{csxs_key}") as key:
            winreg.SetValueEx(key, "PlayerDebugMode", 0, winreg.REG_SZ, "1")
        if not quiet:
            print(f"Enabled PlayerDebugMode for {csxs_key} by explicit request.")
    next_step = "Restart After Effects, open Window > Extensions > After Effects MCP. Copy the local token into the panel privately; do not paste it into logs or chat."
    if not quiet:
        print(next_step)
    return {
        "success": True,
        "extension_id": extension_id,
        "source": str(source),
        "target": str(target),
        "backup": str(backup) if backup is not None else None,
        "player_debug_mode_enabled": bool(enable_debug),
        "csxs_key": csxs_key,
        "next_step": next_step,
    }


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is None or getattr(stream, "closed", False):
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def _bridge_target(app: str, port: int | None = None):
    if app == "aftereffects":
        from aftereffects.validation import validate_ae_operation
        return ("aftereffects", port, None, None, validate_ae_operation)
    if app == "premiere":
        return ("premiere", port, None, None, None)
    if app == "photoshop-uxp":
        from photoshop.uxp_bridge import APP, PORT, RUNTIME_TOKEN_FILE, TOKEN_ENV, TOKEN_FILE, validate
        return (APP, PORT if port is None else port, (RUNTIME_TOKEN_FILE, TOKEN_FILE), TOKEN_ENV, validate)
    raise ValueError(f"Unsupported bridge app: {app}")


def call_bridge(app: str, op: str, args_json: str = "{}", timeout: float = 30.0, port: int | None = None) -> dict:
    from core.bridge import MAX_TIMEOUT, ValidationError, number, strict_loads
    from core.client import BridgeClient

    if port is not None:
        number(port, "port", 1, 65535, integer=True)
    number(timeout, "timeout", 0.01, MAX_TIMEOUT)
    parsed_args = strict_loads(args_json)
    if not isinstance(parsed_args, dict):
        raise ValidationError("--args-json must decode to a JSON object.")
    bridge_app, resolved_port, token_paths, env_var, validate_fn = _bridge_target(app, port=port)
    client = BridgeClient(
        bridge_app,
        port=resolved_port,
        token_paths=token_paths,
        env_var=env_var,
        validate_fn=validate_fn,
    )
    return client.call(op, parsed_args, timeout=timeout)


def clear_unknown_bridge(app: str, job_id: str | None = None, port: int | None = None) -> dict:
    from core.bridge import Broker, load_token, number, text
    from core.client import BridgeClient

    if port is not None:
        number(port, "port", 1, 65535, integer=True)
    if job_id is not None:
        job_id = text(job_id, "job_id")
    bridge_app, resolved_port, token_paths, env_var, validate_fn = _bridge_target(app, port=port)
    if token_paths is None and env_var is None:
        load_token(bridge_app)
    else:
        load_token(bridge_app, token_paths=token_paths, env_var=env_var)
    client = BridgeClient(
        bridge_app,
        port=resolved_port,
        token_paths=token_paths,
        env_var=env_var,
        validate_fn=validate_fn,
    )
    result = client.clear_unknown(job_id)
    if (
        not result.get("success")
        and isinstance(result.get("error"), dict)
        and result["error"].get("code") == "disconnected"
        and result.get("outcome_unknown") is False
    ):
        state_path = ROOT / ".runtime" / f"{bridge_app}-state.json"
        result = Broker(bridge_app, state_path, validate_fn=validate_fn).clear_unknown(job_id)
    return result


def main(argv=None):
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    doc = sub.add_parser("doctor", help="Read-only capability, install and authenticated bridge checks")
    doc.add_argument("--json", action="store_true")
    bridge = sub.add_parser("bridge", help="Run the app's local bridge")
    bridge.add_argument("--app", required=True, choices=tuple(PORTS))
    config = sub.add_parser("config", help="Print cwd-independent MCP client JSON")
    config.add_argument("--app", choices=APPS, action="append")
    config.add_argument("--json", action="store_true")
    install = sub.add_parser("install-ae-panel")
    install.add_argument("--force", action="store_true")
    install.add_argument("--enable-debug", action="store_true")
    install.add_argument("--json", action="store_true")
    tests = sub.add_parser("test", help="Run Python, Node and real MCP SDK protocol tests")
    tests.add_argument("--skip-protocol", action="store_true", help="Offline unit tests only; does not prove MCP readiness")
    tests.add_argument("--json", action="store_true")
    call_cmd = sub.add_parser("call", help="Execute one validated operation against a running local app bridge")
    call_cmd.add_argument("app", choices=BRIDGE_CALL_APPS)
    call_cmd.add_argument("op")
    call_cmd.add_argument("--args-json", default="{}", help="JSON object of operation arguments")
    call_cmd.add_argument("--timeout", type=float, default=30.0, help="Job timeout in seconds (0.01..300)")
    call_cmd.add_argument("--port", type=int, default=None, help="Optional loopback bridge port override")
    call_cmd.add_argument("--json", action="store_true")
    clear_cmd = sub.add_parser("clear-unknown", help="Clear a wedged outcome_unknown job after inspecting the app")
    clear_cmd.add_argument("--app", required=True, choices=BRIDGE_CALL_APPS)
    clear_cmd.add_argument("--job-id", default=None)
    clear_cmd.add_argument("--port", type=int, default=None)
    clear_cmd.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "doctor":
            report = doctor_report()
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return 0
        if args.command == "config":
            print(json.dumps(mcp_config(args.app or APPS), indent=2))
            return 0
        if args.command == "bridge":
            if args.app == "photoshop":
                return subprocess.call([sys.executable, str(ROOT / "photoshop" / "uxp_bridge.py")], cwd=ROOT)
            if args.app == "aftereffects":
                return subprocess.call([sys.executable, str(ROOT / "aftereffects" / "bridge.py")], cwd=ROOT)
            return subprocess.call([sys.executable, "-m", "core.bridge", "--app", args.app], cwd=ROOT)
        if args.command == "install-ae-panel":
            result = install_ae(args.force, args.enable_debug, quiet=args.json)
            if args.json:
                print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if args.command == "test":
            cmd = [sys.executable, str(ROOT / "scripts" / "run_tests.py"), *(["--skip-protocol"] if args.skip_protocol else [])]
            if not args.json:
                return subprocess.run(cmd, cwd=ROOT).returncode
            env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
            result = subprocess.run(
                cmd,
                cwd=ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            stdout_text = result.stdout or ""
            stderr_text = result.stderr or ""
            stdout_lines = stdout_text.splitlines()
            stderr_lines = stderr_text.splitlines()
            commands = [line[4:] for line in stdout_lines if line.startswith("RUN ")]
            missing = [line[5:] for line in stderr_lines if line.startswith("FAIL ")]
            summary = next(
                (line for line in reversed(stdout_lines) if line.startswith(("PASS aggregate", "FAIL aggregate"))),
                "",
            )
            payload = {
                "success": result.returncode == 0,
                "returncode": result.returncode,
                "skip_protocol": bool(args.skip_protocol),
                "commands": commands,
                "missing": missing,
                "summary": summary,
                "stdout": stdout_text,
                "stderr": stderr_text,
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return result.returncode
        if args.command == "call":
            result = call_bridge(args.app, args.op, args_json=args.args_json, timeout=args.timeout, port=args.port)
            if args.json or result.get("success") is True:
                print(json.dumps(result, indent=2, ensure_ascii=False))
            else:
                err = result.get("error") if isinstance(result.get("error"), dict) else {}
                extra = " Outcome is unknown; inspect the Adobe app before retrying." if result.get("outcome_unknown") else ""
                print(f"Error [{err.get('code', 'unknown_error')}]: {err.get('message', 'Bridge call failed.')}{extra}", file=sys.stderr)
            return 0 if result.get("success") is True else 1
        if args.command == "clear-unknown":
            result = clear_unknown_bridge(args.app, job_id=args.job_id, port=args.port)
            if args.json:
                print(json.dumps(result, indent=2, ensure_ascii=False))
            elif result.get("success") is True:
                if result.get("cleared"):
                    print(f"Cleared unknown job {result.get('job_id')} ({result.get('operation')}).")
                else:
                    print("No outcome_unknown job to clear.")
            else:
                err = result.get("error") if isinstance(result.get("error"), dict) else {}
                extra = " Outcome is unknown; inspect the Adobe app before retrying." if result.get("outcome_unknown") else ""
                print(f"Error [{err.get('code', 'unknown_error')}]: {err.get('message', 'Failed to clear unknown job.')}{extra}", file=sys.stderr)
            return 0 if result.get("success") is True else 1
    except (OSError, ValueError, OverflowError, ET.ParseError) as exc:
        if getattr(args, "json", False):
            code = "disconnected" if (args.command == "clear-unknown" and isinstance(exc, OSError)) else ("os_error" if isinstance(exc, OSError) else "validation_error")
            payload = {"success": False, "error": {"code": code, "message": str(exc)}}
            if args.command in ("call", "clear-unknown"):
                payload["outcome_unknown"] = False
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
