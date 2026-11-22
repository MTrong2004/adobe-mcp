"""Authenticated loopback job broker for Adobe CEP/UXP panels (stdlib only)."""
from __future__ import annotations

import argparse
from collections import OrderedDict, deque
import contextlib
from datetime import datetime, timezone
import errno
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

try:
    import msvcrt
except ImportError:  # pragma: no cover
    msvcrt = None

DEFAULT_PORTS = {"photoshop": 8766, "aftereffects": 8767, "premiere": 8768}
ROOT = Path(__file__).resolve().parent.parent
MAX_BODY = 1024 * 1024
MAX_TIMEOUT = 300
MIN_LEASE_SECONDS = 0.05
DEFAULT_CLAIM_TIMEOUT = 30.0
DEFAULT_LEASE_SECONDS = 60.0
DEFAULT_MAX_LEASE = 3600.0
MAX_LONG_LEASE = 14400.0
MAX_RESPONSE = MAX_BODY + 4096
MAX_STATE = 12 * MAX_BODY
MAX_RECEIPTS = 64
MAX_RECEIPT_BYTES = 4 * MAX_BODY
DEFAULT_LOCK_TIMEOUT = 5.0
SERVER_LOCK_TIMEOUT = 0.5
_REPLACE_RETRY_TIMEOUT = 0.5
MAX_AUDIT_BYTES = 1024 * 1024
MAX_AUDIT_BACKUPS = 2
AUDIT_KEYS = ("ts", "event", "job_id", "operation", "status", "duration_ms", "outcome_unknown")
_UNSET = object()
_CTRL_SINGLE_RE = re.compile(r"[\x00-\x1f\x7f]")
_CTRL_MULTI_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WIN_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
)

_COMMON_SCHEMAS = {
    "session_info": ((), ()),
    "project_info": ((), ()),
    "save_project": (("path",), ("overwrite",)),
}
_AE_SCHEMAS = {
    "create_comp": (("name", "width", "height", "pixel_aspect", "duration", "frame_rate"), ()),
    "import_media": (("path",), ()),
    "add_layer": (("comp_id", "item_id"), ()),
    "set_layer_transform": (("comp_id", "layer_index"), ("position", "scale", "rotation", "opacity")),
    "render_comp": (("comp_id", "output_path"), ("output_module_template",)),
}
_PREMIERE_SCHEMAS = {
    "import_media": (("paths",), ("bin_name",)),
    "create_sequence": (("name", "item_node_ids"), ()),
    "insert_clip": (("sequence_id", "project_item_id", "track_type", "track_index", "time_seconds"), ("companion_track_index",)),
    "export_sequence": (("sequence_id", "output_path", "preset_path"), ()),
    "export_frame": (("output_path",), ("sequence_id", "time_seconds", "width", "height", "overwrite")),
    "get_sequence_info": ((), ("sequence_id",)),
    "overwrite_clip": (
        ("sequence_id", "project_item_id", "track_type", "track_index", "time_seconds"),
        ("companion_track_index",),
    ),
    "remove_clip": (("sequence_id", "track_type", "track_index", "clip_index"), ("ripple",)),
    "move_clip": (
        ("sequence_id", "track_type", "track_index", "clip_index", "new_time_seconds"),
        ("target_track_index",),
    ),
    "trim_clip": (
        ("sequence_id", "track_type", "track_index", "clip_index"),
        ("start_seconds", "end_seconds", "in_point_seconds", "out_point_seconds"),
    ),
    "set_clip_properties": (
        ("sequence_id", "track_type", "track_index", "clip_index"),
        ("opacity", "position", "scale", "rotation", "volume_db", "enabled"),
    ),
    "create_bin": (("name",), ("parent_bin_id",)),
    "create_empty_sequence": (("name",), ("preset_path",)),
    "undo": ((), ("steps", "redo")),
}
_PHOTOSHOP_SCHEMAS = {
    "get_session_info": ((), ()),
    "get_selection_info": ((), ()),
    "get_active_document_info": ((), ("include_layers", "max_depth")),
    "session_info": ((), ()),
    "document_info": ((), ("document_id", "include_layers", "max_depth")),
    "update_layer": (("document_id", "layer_id"), ("name", "visible", "opacity")),
}
OPERATION_SCHEMAS = {
    "aftereffects": {**_COMMON_SCHEMAS, **_AE_SCHEMAS},
    "premiere": {**_COMMON_SCHEMAS, **_PREMIERE_SCHEMAS},
    "photoshop": _PHOTOSHOP_SCHEMAS,
}


def json_byte_size(value):
    return len(json.dumps(value, separators=(",", ":"), allow_nan=False, ensure_ascii=False).encode("utf-8"))


def error(code, message, **details):
    return {"success": False, "error": {"code": code, "message": message}, **details}


class ValidationError(ValueError):
    pass


def strict_loads(raw, *, max_depth=32, max_values=20000):
    def reject(value):
        raise ValidationError("Non-finite JSON numbers are forbidden.")
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValidationError("Duplicate JSON fields are forbidden.")
            result[key] = value
        return result
    def finite_float(value):
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValidationError("Non-finite JSON numbers are forbidden.")
        return parsed
    value = json.loads(raw, parse_constant=reject, parse_float=finite_float, object_pairs_hook=unique)
    pending = [(value, 0)]
    count = 0
    while pending:
        item, depth = pending.pop()
        count += 1
        if depth > max_depth or count > max_values:
            raise ValidationError(f"JSON exceeds the maximum depth ({max_depth}) or value count ({max_values}).")
        if isinstance(item, dict):
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            pending.extend((child, depth + 1) for child in item)
    return value


def number(value, name, low=None, high=None, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValidationError(f"{name} must be a finite number.")
    if integer and not isinstance(value, int):
        raise ValidationError(f"{name} must be an integer.")
    if (low is not None and value < low) or (high is not None and value > high):
        raise ValidationError(f"{name} must be between {low} and {high}.")
    return value


def text(value, name, *, max_length=32768, allow_multiline=False):
    pattern = _CTRL_MULTI_RE if allow_multiline else _CTRL_SINGLE_RE
    if not isinstance(value, str) or not value.strip() or len(value) > max_length or pattern.search(value):
        raise ValidationError(f"{name} must be a nonempty string without forbidden control characters.")
    return value


def validate_local_absolute_path(value, name="path"):
    raw = text(value, name)
    if len(raw) >= 2 and raw[0] in "/\\" and raw[1] in "/\\":
        raise ValidationError(f"{name} must be a local path; UNC and device namespaces are forbidden.")
    path = Path(raw)
    if not path.is_absolute():
        raise ValidationError(f"{name} must be an absolute path.")
    if os.name == "nt":
        rest = raw[2:] if (len(raw) >= 2 and raw[1] == ":") else raw
        if ":" in rest:
            raise ValidationError(f"{name} must not contain alternate data stream colons.")
        for part in path.parts[1:]:
            stem = part.rstrip(" .").split(".", 1)[0].rstrip(" .").upper()
            if stem in _WIN_RESERVED_NAMES:
                raise ValidationError(f"{name} uses a reserved Windows device name.")
    return raw


def path_value(value, name, source=False, overwrite=False, *, must_exist=None, extensions=None):
    raw = validate_local_absolute_path(value, name)
    if must_exist is not None:
        source = bool(must_exist)
    path = Path(raw)
    if extensions is not None:
        allowed = {ext.lower() if ext.startswith(".") else f".{ext.lower()}" for ext in extensions}
        if path.suffix.lower() not in allowed:
            raise ValidationError(f"{name} must end with one of: {', '.join(sorted(allowed))}.")
    if source:
        if path.is_symlink() and not path.exists():
            raise ValidationError(f"{name} must not be a broken symlink.")
        if not path.is_file():
            raise ValidationError(f"{name} must identify an existing file.")
    else:
        if not path.parent.is_dir():
            raise ValidationError(f"Parent directory for {name} must exist.")
        if path.is_symlink():
            raise ValidationError(f"{name} must not be a symlink.")
        if os.path.lexists(path) and (not overwrite or not path.is_file()):
            raise ValidationError(f"{name} already exists; choose a new file or explicitly allow overwrite when supported.")
    return str(path)


def validate_operation(app, operation, args):
    if app not in DEFAULT_PORTS:
        raise ValidationError(f"app must be one of: {', '.join(DEFAULT_PORTS)}.")
    if not isinstance(operation, str) or not isinstance(args, dict):
        raise ValidationError("operation must be a string and args must be an object.")
    schema = OPERATION_SCHEMAS[app]
    if operation not in schema:
        raise ValidationError(f"Unsupported {app} operation: {operation}.")
    required, optional = schema[operation]
    missing = set(required) - args.keys()
    unknown = args.keys() - set(required + optional)
    if missing or unknown:
        raise ValidationError(f"Invalid arguments; missing={sorted(missing)}, unsupported={sorted(unknown)}.")
    result = dict(args)
    for bool_key in ("overwrite", "include_layers", "visible", "ripple", "enabled", "redo"):
        if bool_key in args and type(args[bool_key]) is not bool:
            raise ValidationError(f"{bool_key} must be a boolean.")
    for key, value in args.items():
        if key == "path":
            save_exts = (".prproj",) if (app == "premiere" and operation == "save_project") else None
            result[key] = path_value(
                value,
                key,
                source=operation == "import_media",
                overwrite=args.get("overwrite", False),
                extensions=save_exts,
            )
        elif key == "output_path":
            out_exts = (".jpg", ".jpeg", ".png") if (app == "premiere" and operation == "export_frame") else None
            result[key] = path_value(
                value,
                key,
                source=False,
                overwrite=args.get("overwrite", False),
                extensions=out_exts,
            )
        elif key == "preset_path":
            preset_exts = None
            if app == "premiere":
                preset_exts = (".epr",) if operation == "export_sequence" else (".sqpreset",)
            result[key] = path_value(value, key, source=True, extensions=preset_exts)
        elif key == "paths":
            if not isinstance(value, list) or not 1 <= len(value) <= 1000:
                raise ValidationError("paths must contain 1 to 1000 existing absolute file paths.")
            result[key] = [path_value(p, "paths entry", source=True) for p in value]
        elif key == "item_node_ids":
            if not isinstance(value, list) or not 1 <= len(value) <= 1000:
                raise ValidationError("item_node_ids must contain 1 to 1000 IDs.")
            for item in value:
                text(item, "item_node_ids entry")
        elif key in ("comp_id", "item_id", "layer_index", "document_id", "layer_id"):
            number(value, key, 1, 2147483647, integer=True)
        elif key == "clip_index":
            number(value, key, 0, 2147483647, integer=True)
        elif key == "max_depth":
            number(value, key, -1, 100, integer=True)
        elif key in ("sequence_id", "project_item_id", "parent_bin_id", "bin_name", "output_module_template"):
            text(value, key)
        elif key == "name":
            text(value, key, max_length=255 if app in ("photoshop", "premiere") else 32768)
        elif key in ("width", "height"):
            number(value, key, 4, 30000, integer=True)
        elif key == "pixel_aspect":
            number(value, key, 0.01, 100)
        elif key == "duration":
            number(value, key, 0.001, 10800)
        elif key == "frame_rate":
            number(value, key, 1, 99)
        elif key == "position":
            expected_lens = (2,) if app == "premiere" else (2, 3)
            if not isinstance(value, list) or len(value) not in expected_lens:
                raise ValidationError(f"{key} must have {'exactly 2' if app == 'premiere' else '2 or 3'} finite numeric components.")
            for component in value:
                number(component, key, -1000000, 1000000)
        elif key == "scale":
            if app == "premiere":
                number(value, key, 0, 10000)
            else:
                if not isinstance(value, list) or len(value) not in (2, 3):
                    raise ValidationError(f"{key} must have 2 or 3 finite numeric components.")
                for component in value:
                    number(component, key, -1000000, 1000000)
        elif key == "rotation":
            number(value, key, -1000000, 1000000)
        elif key == "opacity":
            number(value, key, 0, 100)
        elif key == "volume_db":
            number(value, key, -96, 24)
        elif key == "track_type":
            if value not in ("video", "audio"):
                raise ValidationError("track_type must be video or audio.")
        elif key in ("track_index", "companion_track_index", "target_track_index"):
            number(value, key, 0, 10000, integer=True)
        elif key in ("time_seconds", "new_time_seconds", "start_seconds", "end_seconds", "in_point_seconds", "out_point_seconds"):
            number(value, key, 0, 10800000)
        elif key == "steps":
            number(value, key, 1, 100, integer=True)
    if operation == "set_layer_transform" and not set(args).intersection(("position", "scale", "rotation", "opacity")):
        raise ValidationError("Specify at least one transform property.")
    if app == "photoshop" and operation == "update_layer" and not set(args).intersection(("name", "visible", "opacity")):
        raise ValidationError("Specify at least one layer property to update.")
    if app == "premiere" and operation == "trim_clip":
        if not any(k in args for k in ("start_seconds", "end_seconds", "in_point_seconds", "out_point_seconds")):
            raise ValidationError("Specify at least one trim bound (start_seconds, end_seconds, in_point_seconds, out_point_seconds).")
        if "start_seconds" in args and "end_seconds" in args and args["end_seconds"] <= args["start_seconds"]:
            raise ValidationError("end_seconds must be greater than start_seconds.")
        if "in_point_seconds" in args and "out_point_seconds" in args and args["out_point_seconds"] <= args["in_point_seconds"]:
            raise ValidationError("out_point_seconds must be greater than in_point_seconds.")
    if app == "premiere" and operation == "set_clip_properties":
        if not any(k in args for k in ("opacity", "position", "scale", "rotation", "volume_db", "enabled")):
            raise ValidationError("Specify at least one clip property to update.")
        if args["track_type"] == "audio" and any(k in args for k in ("opacity", "position", "scale", "rotation")):
            raise ValidationError("Video properties (opacity, position, scale, rotation) are not valid on audio tracks.")
        if args["track_type"] == "video" and "volume_db" in args:
            raise ValidationError("Audio property (volume_db) is not valid on video tracks.")
    return result


def token_path(app):
    if app not in DEFAULT_PORTS:
        raise ValidationError(f"app must be one of: {', '.join(DEFAULT_PORTS)}.")
    return ROOT / ".runtime" / f"{app}-token.txt"


def _validate_token_value(token, label):
    token = token.strip()
    if len(token) < 32 or any(c.isspace() for c in token) or _CTRL_SINGLE_RE.search(token):
        raise ValidationError(f"Invalid token file: regenerate {label} with at least 32 random characters.")
    return token


def load_token(app, create=False, *, token_paths=None, env_var=None):
    if env_var:
        env_token = os.environ.get(env_var, "").strip()
        if env_token:
            return _validate_token_value(env_token, env_var)
    if token_paths is not None:
        candidates = [Path(p) for p in token_paths]
    elif app == "photoshop" and not create:
        candidates = [token_path(app), ROOT / "photoshop" / "bridge-token.txt"]
    else:
        candidates = [token_path(app)]
    if create and not any(candidate.exists() for candidate in candidates):
        primary = candidates[0]
        primary.parent.mkdir(parents=True, exist_ok=True)
        try:
            with primary.open("x", encoding="utf-8") as stream:
                stream.write(secrets.token_urlsafe(48))
            try:
                os.chmod(primary, 0o600)
            except OSError:
                pass
        except FileExistsError:
            pass
    for candidate in candidates:
        if candidate.exists():
            return _validate_token_value(candidate.read_text(encoding="utf-8"), candidate.name)
    candidates[0].read_text(encoding="utf-8")


def decode_state(raw, app):
    # The HTTP budget applies to each request, while a journal aggregates up to
    # 64 receipts plus one pending request and adds two container levels.
    if len(raw.encode("utf-8")) > MAX_STATE:
        raise ValidationError("Broker journal exceeds its byte limit; inspect Adobe before recovery.")
    state = strict_loads(raw, max_depth=36, max_values=20000 * (MAX_RECEIPTS + 1) + 100)
    if not isinstance(state, dict) or set(state) != {"app", "pending", "receipts"} or state["app"] != app:
        raise ValidationError("Invalid broker journal schema; inspect Adobe before recovery.")
    receipts = state["receipts"]
    if not isinstance(receipts, dict) or len(receipts) > MAX_RECEIPTS:
        raise ValidationError("Invalid broker receipt cache.")
    total = 0
    def job_id(value):
        if not isinstance(value, str) or len(value) != 32 or any(c not in "0123456789abcdef" for c in value):
            raise ValidationError("Invalid journal job ID.")
    for identifier, result in receipts.items():
        job_id(identifier)
        if not isinstance(result, dict):
            raise ValidationError("Journal receipts must be result objects.")
        # Match the original /result envelope's depth/value/byte budget.
        encoded = json.dumps({"id": identifier, "result": result}, separators=(",", ":"), allow_nan=False, ensure_ascii=False)
        if len(encoded.encode("utf-8")) > MAX_BODY:
            raise ValidationError("Journal receipt exceeds the HTTP request budget.")
        strict_loads(encoded)
        total += json_byte_size(result)
    if total > MAX_RECEIPT_BYTES:
        raise ValidationError("Journal receipt cache exceeds its aggregate byte budget.")
    pending = state["pending"]
    if pending is not None:
        if not isinstance(pending, dict) or set(pending) != {"id", "operation", "args", "expires_at"}:
            raise ValidationError("Invalid pending journal job schema.")
        job_id(pending["id"])
        if pending["id"] in receipts or not isinstance(pending["args"], dict):
            raise ValidationError("Invalid pending journal job arguments or duplicate ID.")
        text(pending["operation"], "journal operation")
        number(pending["expires_at"], "journal expires_at", 0)
        encoded = json.dumps(pending, separators=(",", ":"), allow_nan=False, ensure_ascii=False)
        if len(encoded.encode("utf-8")) > MAX_BODY + 4096:
            raise ValidationError("Pending journal job exceeds the request budget.")
        strict_loads(encoded)
    return state


_FALLBACK_LOCKS_GUARD = threading.Lock()
_FALLBACK_LOCKS: dict[tuple[str, int], threading.Lock] = {}
_AUDIT_LOCKS_GUARD = threading.Lock()
_AUDIT_LOCKS: dict[str, threading.Lock] = {}


def _get_fallback_lock(lock_path: Path, offset: int) -> threading.Lock:
    key = (str(lock_path.resolve()), offset)
    with _FALLBACK_LOCKS_GUARD:
        lock = _FALLBACK_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _FALLBACK_LOCKS[key] = lock
        return lock


def _get_audit_thread_lock(audit_path: Path | None) -> threading.Lock:
    if audit_path is None:
        return threading.Lock()
    key = str(audit_path.resolve())
    with _AUDIT_LOCKS_GUARD:
        lock = _AUDIT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _AUDIT_LOCKS[key] = lock
        return lock


class _FileLock:
    def __init__(self, path: Path, fd: int | None, offset: int, fallback_lock: threading.Lock | None = None):
        self.path = path
        self._fd = fd
        self._offset = offset
        self._fallback_lock = fallback_lock

    def release(self):
        fd = self._fd
        fallback = self._fallback_lock
        self._fd = None
        self._fallback_lock = None
        if fd is not None:
            try:
                if msvcrt is not None:
                    os.lseek(fd, self._offset, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            finally:
                os.close(fd)
        if fallback is not None:
            fallback.release()


def _acquire_file_lock(lock_path: Path, *, offset: int = 0, timeout: float = DEFAULT_LOCK_TIMEOUT) -> _FileLock:
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    delay = 0.005
    if msvcrt is None:  # pragma: no cover
        fallback = _get_fallback_lock(lock_path, offset)
        while not fallback.acquire(blocking=False):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out acquiring lock {lock_path} (offset {offset}) after {timeout}s.")
            time.sleep(min(delay, remaining))
            delay = min(delay * 1.5, 0.05)
        return _FileLock(lock_path, None, offset, fallback_lock=fallback)

    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    while True:
        try:
            os.lseek(fd, offset, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return _FileLock(lock_path, fd, offset)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EDEADLOCK, errno.EAGAIN):
                os.close(fd)
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                os.close(fd)
                raise TimeoutError(f"Timed out acquiring lock {lock_path} (offset {offset}) after {timeout}s.") from exc
            time.sleep(min(delay, remaining))
            delay = min(delay * 1.5, 0.05)


@contextlib.contextmanager
def _state_lock(lock_path: Path, *, offset: int = 0, timeout: float = DEFAULT_LOCK_TIMEOUT):
    lock = _acquire_file_lock(lock_path, offset=offset, timeout=timeout)
    try:
        yield lock
    finally:
        lock.release()


def _replace_with_retry(src: Path, dst: Path, *, timeout: float = _REPLACE_RETRY_TIMEOUT):
    deadline = time.monotonic() + timeout
    delay = 0.01
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(delay, remaining))
            delay = min(delay * 1.5, 0.05)


def _is_valid_job_id(value) -> bool:
    return isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value)


def _is_safe_op_name(value) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 128 and not _CTRL_SINGLE_RE.search(value)


def _elapsed_ms(started_at) -> int | None:
    if started_at is None:
        return None
    return max(0, round((time.monotonic() - started_at) * 1000))


class Broker:
    def __init__(
        self,
        app,
        state_path=None,
        *,
        port=None,
        validate_fn=None,
        audit_path=_UNSET,
        max_audit_bytes=_UNSET,
        lock_timeout=DEFAULT_LOCK_TIMEOUT,
        _owns_server_lock=False,
    ):
        if app not in DEFAULT_PORTS:
            raise ValidationError(f"app must be one of: {', '.join(DEFAULT_PORTS)}.")
        if port is not None:
            number(port, "port", 0, 65535, integer=True)
        number(lock_timeout, "lock_timeout", 0.001)
        self.app = app
        self.port = DEFAULT_PORTS[app] if port is None else port
        self.validate_fn = validate_fn or (lambda operation, args: validate_operation(self.app, operation, args))
        self.condition = threading.Condition()
        self.active = None
        self.last_poll = None
        self.receipts = {}  # Bounded acknowledgments allow safe /result delivery retries.
        self.cleared_ids = deque(maxlen=MAX_RECEIPTS)
        self.unclaimed_expired = OrderedDict()
        self.state_path = Path(state_path) if state_path else None
        self.lock_path = self.state_path.parent / f"{self.app}-state.lock" if self.state_path else None
        self.lock_timeout = float(lock_timeout)
        self._owns_server_lock = bool(_owns_server_lock)
        if audit_path is _UNSET:
            self.audit_path = self.state_path.parent / f"{self.app}-audit.jsonl" if self.state_path is not None else None
        else:
            self.audit_path = Path(audit_path) if audit_path else None
        self.max_audit_bytes = (
            MAX_AUDIT_BYTES if max_audit_bytes is _UNSET else number(max_audit_bytes, "max_audit_bytes", 1, integer=True)
        )
        self.audit_lock_path = (
            self.audit_path.with_name(f"{self.audit_path.name}.lock") if self.audit_path is not None else None
        )
        self._audit_thread_lock = _get_audit_thread_lock(self.audit_path)

        recovered_pending = None
        if self.state_path and self.state_path.parent.exists():
            with _state_lock(self.lock_path, offset=0, timeout=self.lock_timeout):
                state = self._read_state_file()
            if state is not None:
                self.receipts = state["receipts"]
                pending = state["pending"]
                if pending is not None:
                    self.active = {**pending, "claimed": True, "unknown": True, "result": None, "deadline": 0}
                    recovered_pending = pending
        if recovered_pending is not None:
            self._audit(
                "startup_recovery",
                job_id=recovered_pending["id"],
                operation=recovered_pending["operation"],
                status="outcome_unknown",
                duration_ms=None,
                outcome_unknown=True,
            )

    def _read_state_file(self):
        if not self.state_path or not self.state_path.exists():
            return None
        with self.state_path.open("rb") as stream:
            raw = stream.read(MAX_STATE + 1)
        if len(raw) > MAX_STATE:
            raise ValidationError("Broker journal exceeds its byte limit; inspect Adobe before recovery.")
        return decode_state(raw.decode("utf-8"), self.app)

    def _audit(self, event, *, job_id=None, operation=None, status="ok", duration_ms=None, outcome_unknown=False):
        if self.audit_path is None:
            return
        safe_duration = None
        if duration_ms is not None and not isinstance(duration_ms, bool) and isinstance(duration_ms, (int, float)) and math.isfinite(duration_ms):
            safe_duration = max(0, int(duration_ms))
        record = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "event": str(event),
            "job_id": job_id if _is_valid_job_id(job_id) else None,
            "operation": operation if _is_safe_op_name(operation) else None,
            "status": str(status),
            "duration_ms": safe_duration,
            "outcome_unknown": bool(outcome_unknown),
        }
        try:
            encoded = (json.dumps(record, allow_nan=False, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
            with self._audit_thread_lock:
                with _state_lock(self.audit_lock_path, offset=0, timeout=min(self.lock_timeout, 1.0)):
                    self.audit_path.parent.mkdir(parents=True, exist_ok=True)
                    current_size = self.audit_path.stat().st_size if self.audit_path.exists() else 0
                    if current_size > 0 and current_size + len(encoded) > self.max_audit_bytes:
                        for idx in range(MAX_AUDIT_BACKUPS - 1, 0, -1):
                            src = self.audit_path.with_name(f"{self.audit_path.name}.{idx}")
                            dst = self.audit_path.with_name(f"{self.audit_path.name}.{idx + 1}")
                            if src.exists():
                                _replace_with_retry(src, dst, timeout=0.2)
                        if MAX_AUDIT_BACKUPS >= 1 and self.audit_path.exists():
                            _replace_with_retry(
                                self.audit_path,
                                self.audit_path.with_name(f"{self.audit_path.name}.1"),
                                timeout=0.2,
                            )
                        elif self.audit_path.exists():
                            self.audit_path.unlink(missing_ok=True)
                    with self.audit_path.open("ab") as stream:
                        stream.write(encoded)
                        stream.flush()
        except (OSError, TimeoutError, ValueError):
            pass

    def persist(self, pending):
        if self.state_path:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            with _state_lock(self.lock_path, offset=0, timeout=self.lock_timeout):
                tmp_path = None
                try:
                    with tempfile.NamedTemporaryFile(
                        mode="w",
                        encoding="utf-8",
                        dir=self.state_path.parent,
                        prefix=f"{self.state_path.name}.",
                        suffix=".tmp",
                        delete=False,
                    ) as stream:
                        tmp_path = Path(stream.name)
                        json.dump(
                            {"app": self.app, "pending": pending, "receipts": self.receipts},
                            stream,
                            allow_nan=False,
                            separators=(",", ":"),
                            ensure_ascii=False,
                        )
                        stream.flush()
                        os.fsync(stream.fileno())
                    _replace_with_retry(tmp_path, self.state_path, timeout=_REPLACE_RETRY_TIMEOUT)
                    tmp_path = None
                finally:
                    if tmp_path is not None:
                        try:
                            tmp_path.unlink(missing_ok=True)
                        except OSError:
                            pass

    def _reap_expired_locked(self, now=None):
        if now is None:
            now = time.monotonic()
        job = self.active
        if not job or job["unknown"] or now < job["deadline"]:
            return False
        if job["claimed"]:
            job["unknown"] = True
            self._audit(
                "call_timeout",
                job_id=job["id"],
                operation=job["operation"],
                status="outcome_unknown",
                duration_ms=_elapsed_ms(job.get("created_at")),
                outcome_unknown=True,
            )
            self.condition.notify_all()
            return True
        self.active = None
        err = error(
            "timeout",
            "The panel did not claim the job before its deadline. No operation was dispatched.",
            outcome_unknown=False,
            job_id=job["id"],
        )
        self.unclaimed_expired[job["id"]] = {"operation": job["operation"], "result": err}
        while len(self.unclaimed_expired) > MAX_RECEIPTS:
            self.unclaimed_expired.popitem(last=False)
        self._audit(
            "call_timeout",
            job_id=job["id"],
            operation=job["operation"],
            status="unclaimed_timeout",
            duration_ms=_elapsed_ms(job.get("created_at")),
            outcome_unknown=False,
        )
        self.condition.notify_all()
        return True

    def health(self):
        with self.condition:
            now = time.monotonic()
            self._reap_expired_locked(now)
            recent_poll = self.last_poll is not None and (now - self.last_poll) < 10
            job_active = bool(self.active and self.active["claimed"] and not self.active["unknown"])
            active = self.active
            deadline_remaining = (
                max(0.0, active["deadline"] - now)
                if (active and not active["unknown"] and active.get("deadline"))
                else None
            )
            max_remaining = (
                max(0.0, active["max_deadline"] - now)
                if (active and not active["unknown"] and active.get("max_deadline") is not None)
                else None
            )
            return {
                "success": True,
                "ok": True,
                "app": self.app,
                "port": self.port,
                "protocol": 1,
                "plugin_connected": recent_poll or job_active,
                "busy": active is not None,
                "job_active": job_active,
                "active_job_id": active["id"] if active else None,
                "active_operation": active["operation"] if active else None,
                "heartbeat_count": active.get("heartbeat_count", 0) if active else None,
                "deadline_remaining": deadline_remaining,
                "max_remaining": max_remaining,
                "outcome_unknown": bool(active and active["unknown"]),
                "last_result": (
                    {"job_id": next(reversed(self.receipts)), "result": self.receipts[next(reversed(self.receipts))]}
                    if self.receipts else None
                ),
            }

    def status(self, job_id=None):
        if job_id is not None:
            try:
                job_id = text(job_id, "job_id")
            except ValidationError as exc:
                return error("validation_error", str(exc), outcome_unknown=False)
        with self.condition:
            now = time.monotonic()
            self._reap_expired_locked(now)
            if job_id is None:
                recent_poll = self.last_poll is not None and (now - self.last_poll) < 10
                job_active = bool(self.active and self.active["claimed"] and not self.active["unknown"])
                active = self.active
                if active is None:
                    active_status = "idle"
                elif active["unknown"]:
                    active_status = "outcome_unknown"
                elif active["claimed"]:
                    active_status = "running"
                else:
                    active_status = "queued"
                deadline_remaining = (
                    max(0.0, active["deadline"] - now)
                    if (active and not active["unknown"] and active.get("deadline"))
                    else None
                )
                max_remaining = (
                    max(0.0, active["max_deadline"] - now)
                    if (active and not active["unknown"] and active.get("max_deadline") is not None)
                    else None
                )
                return {
                    "success": True,
                    "ok": True,
                    "app": self.app,
                    "port": self.port,
                    "protocol": 1,
                    "plugin_connected": recent_poll or job_active,
                    "busy": active is not None,
                    "job_active": job_active,
                    "active_job_id": active["id"] if active else None,
                    "active_operation": active["operation"] if active else None,
                    "status": active_status,
                    "heartbeat_count": active.get("heartbeat_count", 0) if active else None,
                    "deadline_remaining": deadline_remaining,
                    "max_remaining": max_remaining,
                    "outcome_unknown": bool(active and active["unknown"]),
                    "last_result": (
                        {"job_id": next(reversed(self.receipts)), "result": self.receipts[next(reversed(self.receipts))]}
                        if self.receipts else None
                    ),
                }
            active = self.active
            if active and active["id"] == job_id:
                elapsed_seconds = max(0.0, now - active["created_at"]) if active.get("created_at") is not None else None
                if active["unknown"]:
                    return {
                        "success": True,
                        "job_id": job_id,
                        "operation": active["operation"],
                        "status": "outcome_unknown",
                        "done": True,
                        "outcome_unknown": True,
                        "heartbeat_count": active.get("heartbeat_count", 0),
                        "result": error(
                            "timeout",
                            "Adobe accepted the job but has not returned its result. Outcome is unknown; do not retry. Wait for the late result.",
                            outcome_unknown=True,
                            job_id=job_id,
                        ),
                    }
                if active["claimed"]:
                    deadline_remaining = max(0.0, active["deadline"] - now)
                    max_remaining = (
                        max(0.0, active["max_deadline"] - now)
                        if active.get("max_deadline") is not None
                        else deadline_remaining
                    )
                    return {
                        "success": True,
                        "job_id": job_id,
                        "operation": active["operation"],
                        "status": "running",
                        "done": False,
                        "outcome_unknown": False,
                        "deadline_remaining": deadline_remaining,
                        "max_remaining": max_remaining,
                        "heartbeat_count": active.get("heartbeat_count", 0),
                        "elapsed_seconds": elapsed_seconds,
                    }
                return {
                    "success": True,
                    "job_id": job_id,
                    "operation": active["operation"],
                    "status": "queued",
                    "done": False,
                    "outcome_unknown": False,
                    "deadline_remaining": max(0.0, active["deadline"] - now),
                    "elapsed_seconds": elapsed_seconds,
                }
            if job_id in self.receipts:
                return {
                    "success": True,
                    "job_id": job_id,
                    "status": "completed",
                    "done": True,
                    "outcome_unknown": False,
                    "result": self.receipts[job_id],
                }
            if job_id in self.unclaimed_expired:
                entry = self.unclaimed_expired[job_id]
                return {
                    "success": True,
                    "job_id": job_id,
                    "operation": entry["operation"],
                    "status": "unclaimed_timeout",
                    "done": True,
                    "outcome_unknown": False,
                    "result": entry["result"],
                }
            if job_id in self.cleared_ids:
                return {
                    "success": True,
                    "job_id": job_id,
                    "status": "cleared",
                    "done": True,
                    "outcome_unknown": True,
                    "result": error(
                        "cleared",
                        "Job was cleared while outcome was unknown. Inspect the Adobe app before retrying.",
                        outcome_unknown=True,
                        job_id=job_id,
                    ),
                }
            return error(
                "unknown_job",
                "No job matches this job ID.",
                outcome_unknown=bool(active and active["unknown"]),
                job_id=job_id,
            )

    def submit(
        self,
        operation,
        args,
        *,
        lease_seconds=DEFAULT_LEASE_SECONDS,
        max_lease=DEFAULT_MAX_LEASE,
        claim_timeout=DEFAULT_CLAIM_TIMEOUT,
    ):
        try:
            args = self.validate_fn(operation, args)
            lease_seconds = float(number(lease_seconds, "lease_seconds", MIN_LEASE_SECONDS, MAX_TIMEOUT))
            max_lease = float(number(max_lease, "max_lease", lease_seconds, MAX_LONG_LEASE))
            claim_timeout = float(number(claim_timeout, "claim_timeout", MIN_LEASE_SECONDS, MAX_TIMEOUT))
        except (ValueError, OverflowError) as exc:
            self._audit("call_rejected", status="validation_error", duration_ms=0, outcome_unknown=False)
            return error("validation_error", str(exc), outcome_unknown=False)
        with self.condition:
            now = time.monotonic()
            self._reap_expired_locked(now)
            if self.active is not None:
                active_id = self.active["id"]
                active_unknown = self.active["unknown"]
                self._audit(
                    "call_rejected",
                    job_id=active_id,
                    operation=operation,
                    status="busy",
                    duration_ms=0,
                    outcome_unknown=active_unknown,
                )
                return error(
                    "busy",
                    "Adobe is busy. Wait for the current job or its late result; do not retry a timed-out mutation.",
                    outcome_unknown=active_unknown,
                )
            if self.last_poll is None or now - self.last_poll >= 10:
                self._audit(
                    "call_rejected",
                    operation=operation,
                    status="disconnected",
                    duration_ms=0,
                    outcome_unknown=False,
                )
                return error(
                    "disconnected",
                    "Open the Adobe app and its MCP panel, then wait for the panel to connect.",
                    outcome_unknown=False,
                )
            initial_window = min(claim_timeout, max_lease)
            expires_at = time.time() + initial_window
            job = {
                "id": secrets.token_hex(16),
                "operation": operation,
                "args": args,
                "expires_at": expires_at,
                "deadline": now + initial_window,
                "claim_deadline": now + initial_window,
                "max_deadline": now + max_lease,
                "lease_seconds": lease_seconds,
                "max_lease": max_lease,
                "created_at": now,
                "claimed_at": None,
                "last_heartbeat_at": None,
                "heartbeat_count": 0,
                "async_job": True,
                "claimed": False,
                "unknown": False,
                "result": None,
            }
            self.active = job
            self._audit(
                "job_submitted",
                job_id=job["id"],
                operation=operation,
                status="queued",
                duration_ms=0,
                outcome_unknown=False,
            )
            return {
                "success": True,
                "job_id": job["id"],
                "status": "queued",
                "operation": operation,
                "lease_seconds": job["lease_seconds"],
                "max_lease": job["max_lease"],
                "expires_at": job["expires_at"],
            }

    def heartbeat(self, job_id, *, extend_seconds=None):
        try:
            job_id = text(job_id, "id")
            if extend_seconds is not None:
                extend_seconds = float(number(extend_seconds, "extend_seconds", MIN_LEASE_SECONDS, MAX_TIMEOUT))
        except (ValueError, OverflowError) as exc:
            self._audit(
                "job_heartbeat",
                job_id=job_id if isinstance(job_id, str) else None,
                status="validation_error",
                duration_ms=0,
                outcome_unknown=False,
            )
            return error("validation_error", str(exc), outcome_unknown=False)
        with self.condition:
            now = time.monotonic()
            self._reap_expired_locked(now)
            job = self.active
            if not job or job["id"] != job_id:
                if job_id in self.receipts:
                    return error("already_completed", "Job has already completed.", outcome_unknown=False, job_id=job_id)
                active_unknown = bool(job and job["unknown"])
                return error(
                    "unknown_job",
                    "No active job matches this job ID.",
                    outcome_unknown=active_unknown,
                    job_id=job_id,
                )
            if not job["claimed"]:
                return error("not_claimed", "Job has not been claimed yet.", outcome_unknown=False, job_id=job_id)
            if job["unknown"]:
                return error(
                    "timeout",
                    "Job lease already expired into outcome_unknown; cannot extend.",
                    outcome_unknown=True,
                    job_id=job_id,
                )
            lease_seconds = job.get("lease_seconds")
            if lease_seconds is None:
                remaining = max(0.0, job["deadline"] - now)
                step = min(extend_seconds, remaining) if extend_seconds is not None else remaining
                cap = job.get("max_deadline", job["deadline"])
            else:
                step = min(extend_seconds, lease_seconds) if extend_seconds is not None else lease_seconds
                cap = job.get("max_deadline", job["deadline"])
            new_deadline = min(now + step, cap)
            extended = new_deadline > job["deadline"]
            if extended:
                job["deadline"] = new_deadline
                job["expires_at"] = time.time() + max(0.0, new_deadline - now)
            job["last_heartbeat_at"] = now
            job["heartbeat_count"] = job.get("heartbeat_count", 0) + 1
            self.last_poll = now
            self.condition.notify_all()
            deadline_remaining = max(0.0, job["deadline"] - now)
            max_remaining = max(0.0, cap - now)
            self._audit(
                "job_heartbeat",
                job_id=job_id,
                operation=job["operation"],
                status="ok" if extended else "capped",
                duration_ms=_elapsed_ms(job.get("claimed_at") or job.get("created_at")),
                outcome_unknown=False,
            )
            return {
                "success": True,
                "id": job_id,
                "extended": extended,
                "deadline_remaining": deadline_remaining,
                "max_remaining": max_remaining,
                "expires_at": job["expires_at"],
                "heartbeat_count": job["heartbeat_count"],
            }

    def call(self, operation, args, timeout=30):
        try:
            args = self.validate_fn(operation, args)
            number(timeout, "timeout", 0.01, MAX_TIMEOUT)
        except (ValueError, OverflowError) as exc:
            self._audit("call_rejected", status="validation_error", duration_ms=0, outcome_unknown=False)
            return error("validation_error", str(exc))
        with self.condition:
            self._reap_expired_locked()
            if self.active is not None:
                active_id = self.active["id"]
                active_unknown = self.active["unknown"]
                self._audit("call_rejected", job_id=active_id, operation=operation, status="busy", duration_ms=0, outcome_unknown=active_unknown)
                return error("busy", "Adobe is busy. Wait for the current job or its late result; do not retry a timed-out mutation.", outcome_unknown=active_unknown)
            if self.last_poll is None or time.monotonic() - self.last_poll >= 10:
                self._audit("call_rejected", operation=operation, status="disconnected", duration_ms=0, outcome_unknown=False)
                return error("disconnected", "Open the Adobe app and its MCP panel, then wait for the panel to connect.")
            created_at = time.monotonic()
            job = {"id": secrets.token_hex(16), "operation": operation, "args": args,
                   "expires_at": time.time() + timeout, "deadline": created_at + timeout,
                   "created_at": created_at, "claimed_at": None,
                   "claimed": False, "unknown": False, "result": None}
            self.active = job
            self._audit("call_enqueued", job_id=job["id"], operation=operation, status="queued", duration_ms=0, outcome_unknown=False)
            while job["result"] is None:
                remaining = job["deadline"] - time.monotonic()
                if remaining <= 0:
                    if job["claimed"]:
                        if not job["unknown"]:
                            job["unknown"] = True
                            self._audit(
                                "call_timeout",
                                job_id=job["id"],
                                operation=operation,
                                status="outcome_unknown",
                                duration_ms=_elapsed_ms(job.get("created_at")),
                                outcome_unknown=True,
                            )
                        return error("timeout", "Adobe accepted the job but has not returned its result. Outcome is unknown; do not retry. Wait for the late result.", outcome_unknown=True, job_id=job["id"])
                    if self.active is job:
                        self.active = None
                        self._audit(
                            "call_timeout",
                            job_id=job["id"],
                            operation=operation,
                            status="unclaimed_timeout",
                            duration_ms=_elapsed_ms(job.get("created_at")),
                            outcome_unknown=False,
                        )
                    return error("timeout", "The panel did not claim the job before its deadline. No operation was dispatched.", outcome_unknown=False, job_id=job["id"])
                self.condition.wait(remaining)
            res = job["result"]
            self._audit(
                "call_completed",
                job_id=job["id"],
                operation=operation,
                status="ok" if isinstance(res, dict) and res.get("success") is True else "error",
                duration_ms=_elapsed_ms(job.get("created_at")),
                outcome_unknown=False,
            )
            return res

    def next(self):
        with self.condition:
            now = time.monotonic()
            self._reap_expired_locked(now)
            self.last_poll = now
            job = self.active
            if not job or job["claimed"]:
                return {"job": None}
            if now >= job["deadline"]:
                return {"job": None}
            if job.get("async_job"):
                lease_until = min(now + job["lease_seconds"], job["max_deadline"])
                new_expires_at = time.time() + max(0.0, lease_until - now)
                public_job = {
                    "id": job["id"],
                    "operation": job["operation"],
                    "args": job["args"],
                    "expires_at": new_expires_at,
                }
            else:
                public_job = {key: job[key] for key in ("id", "operation", "args", "expires_at")}
            # Persist before handing execution rights to the panel. Failure to write
            # means no dispatch; restart conservatively retains uncertain work.
            try:
                self.persist(public_job)
            except OSError:
                self._audit(
                    "state_write_failed",
                    job_id=job["id"],
                    operation=job["operation"],
                    status="state_write_failed",
                    duration_ms=_elapsed_ms(job.get("created_at")),
                    outcome_unknown=False,
                )
                return error("state_write_failed", "Cannot journal dispatch safely. Fix runtime directory permissions; no job was delivered.", job=None)
            job["claimed"] = True
            job["claimed_at"] = now
            if job.get("async_job"):
                job["deadline"] = lease_until
                job["expires_at"] = new_expires_at
                returned_job = {**public_job, "lease_seconds": job["lease_seconds"]}
            else:
                returned_job = public_job
            self._audit(
                "job_claimed",
                job_id=job["id"],
                operation=job["operation"],
                status="claimed",
                duration_ms=_elapsed_ms(job.get("created_at")),
                outcome_unknown=False,
            )
            return {"job": returned_job}

    def result(self, job_id, result):
        with self.condition:
            active_unknown = bool(self.active and self.active["unknown"])
            if job_id in self.receipts:
                if self.receipts[job_id] == result:
                    self.last_poll = time.monotonic()
                    return {"success": True}
                self._audit(
                    "job_result_rejected",
                    job_id=job_id,
                    status="conflicting_result",
                    outcome_unknown=active_unknown,
                )
                return error("conflicting_result", "This job already has a different result. Keep the original receipt; never replay the operation.")
            if job_id in self.cleared_ids:
                previous_receipts = dict(self.receipts)
                self.receipts[job_id] = result
                while len(self.receipts) > MAX_RECEIPTS or sum(json_byte_size(item) for item in self.receipts.values()) > MAX_RECEIPT_BYTES:
                    del self.receipts[next(iter(self.receipts))]
                pending_to_persist = (
                    {key: self.active[key] for key in ("id", "operation", "args", "expires_at")}
                    if (self.active and self.active["claimed"])
                    else None
                )
                try:
                    self.persist(pending_to_persist)
                except OSError:
                    self.receipts = previous_receipts
                    self._audit(
                        "job_result_rejected",
                        job_id=job_id,
                        status="state_write_failed",
                        outcome_unknown=active_unknown,
                    )
                    return error("state_write_failed", "Cannot persist the result receipt. Keep and retry this receipt; do not execute the operation again.")
                self.cleared_ids.remove(job_id)
                self.last_poll = time.monotonic()
                self._audit(
                    "job_stale_result",
                    job_id=job_id,
                    status="stale",
                    outcome_unknown=active_unknown,
                )
                return {"success": True, "stale": True}
            job = self.active
            if not job or not job["claimed"] or job["id"] != job_id:
                self._audit(
                    "job_result_rejected",
                    job_id=job_id,
                    status="unknown_job",
                    outcome_unknown=active_unknown,
                )
                return error("unknown_job", "No claimed job matches this result ID; never replay the Adobe operation.")
            previous_receipts = dict(self.receipts)
            self.receipts[job_id] = result
            # Bound both entry count and bytes: result bodies may approach MAX_BODY.
            while len(self.receipts) > MAX_RECEIPTS or sum(json_byte_size(item) for item in self.receipts.values()) > MAX_RECEIPT_BYTES:
                del self.receipts[next(iter(self.receipts))]
            try:
                self.persist(None)
            except OSError:
                self.receipts = previous_receipts
                self._audit(
                    "job_result_rejected",
                    job_id=job_id,
                    operation=job["operation"],
                    status="state_write_failed",
                    outcome_unknown=active_unknown,
                )
                return error("state_write_failed", "Cannot persist the result receipt. Keep and retry this receipt; do not execute the operation again.")
            self.last_poll = time.monotonic()
            job["result"] = result
            self.active = None
            self._audit(
                "job_result",
                job_id=job_id,
                operation=job["operation"],
                status="ok" if isinstance(result, dict) and result.get("success") is True else "error",
                duration_ms=_elapsed_ms(job.get("claimed_at") or job.get("created_at")),
                outcome_unknown=False,
            )
            self.condition.notify_all()
            return {"success": True}

    def clear_unknown(self, job_id=None):
        if job_id is not None:
            try:
                job_id = text(job_id, "job_id")
            except ValidationError as exc:
                self._audit("clear_unknown", status="validation_error", outcome_unknown=False)
                return error("validation_error", str(exc), outcome_unknown=False)
        need_owner_lock = bool(self.state_path and not self._owns_server_lock)
        owner_lock = None
        if need_owner_lock:
            try:
                owner_lock = _acquire_file_lock(self.lock_path, offset=1, timeout=self.lock_timeout)
            except (TimeoutError, OSError):
                outcome_unknown = bool(self.active and self.active["unknown"])
                self._audit(
                    "clear_unknown",
                    job_id=job_id,
                    status="state_lock_failed",
                    outcome_unknown=outcome_unknown,
                )
                return error(
                    "state_write_failed",
                    "Cannot acquire exclusive state lock while bridge server or another recovery command is active.",
                    outcome_unknown=outcome_unknown,
                    job_id=self.active["id"] if self.active else None,
                )
        try:
            with self.condition:
                if need_owner_lock and (self.active is None or self.active["unknown"]) and self.state_path.exists():
                    try:
                        with _state_lock(self.lock_path, offset=0, timeout=self.lock_timeout):
                            state = self._read_state_file()
                    except (TimeoutError, OSError, ValidationError, UnicodeError):
                        outcome_unknown = bool(self.active and self.active["unknown"])
                        self._audit(
                            "clear_unknown",
                            job_id=job_id,
                            status="state_read_failed",
                            outcome_unknown=outcome_unknown,
                        )
                        return error(
                            "state_write_failed",
                            "Cannot safely inspect broker journal for recovery.",
                            outcome_unknown=outcome_unknown,
                            job_id=self.active["id"] if self.active else None,
                        )
                    if state is not None:
                        self.receipts = state["receipts"]
                        pending = state["pending"]
                        if pending is None:
                            self.active = None
                        elif self.active is None or self.active["id"] != pending["id"]:
                            self.active = {**pending, "claimed": True, "unknown": True, "result": None, "deadline": 0}
                self._reap_expired_locked()
                if self.active is None:
                    self._audit("clear_unknown", status="noop", outcome_unknown=False)
                    return {"success": True, "cleared": False, "job_id": None}
                if not self.active["unknown"]:
                    self._audit(
                        "clear_unknown",
                        job_id=self.active["id"],
                        operation=self.active["operation"],
                        status="job_active",
                        outcome_unknown=False,
                    )
                    return error(
                        "job_active",
                        "Active job is still running and has not timed out into outcome_unknown.",
                        outcome_unknown=False,
                        job_id=self.active["id"],
                    )
                if job_id is not None and self.active["id"] != job_id:
                    self._audit(
                        "clear_unknown",
                        job_id=self.active["id"],
                        operation=self.active["operation"],
                        status="job_mismatch",
                        outcome_unknown=True,
                    )
                    return error(
                        "job_mismatch",
                        "Active unknown job ID does not match the specified job_id.",
                        outcome_unknown=True,
                        job_id=self.active["id"],
                    )
                try:
                    self.persist(None)
                except OSError:
                    self._audit(
                        "clear_unknown",
                        job_id=self.active["id"],
                        operation=self.active["operation"],
                        status="state_write_failed",
                        outcome_unknown=True,
                    )
                    return error(
                        "state_write_failed",
                        "Cannot persist cleared state. Fix runtime directory permissions.",
                        outcome_unknown=True,
                        job_id=self.active["id"],
                    )
                cleared_job = self.active
                self.active = None
                if cleared_job["id"] not in self.cleared_ids:
                    self.cleared_ids.append(cleared_job["id"])
                self._audit(
                    "clear_unknown",
                    job_id=cleared_job["id"],
                    operation=cleared_job["operation"],
                    status="cleared",
                    outcome_unknown=False,
                )
                self.condition.notify_all()
                return {
                    "success": True,
                    "cleared": True,
                    "job_id": cleared_job["id"],
                    "operation": cleared_job["operation"],
                }
        finally:
            if owner_lock is not None:
                owner_lock.release()


class BridgeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(
        self,
        app,
        port=None,
        token=None,
        *,
        state_path=_UNSET,
        token_paths=None,
        env_var=None,
        validate_fn=None,
        audit_path=_UNSET,
        max_audit_bytes=_UNSET,
        lock_timeout=_UNSET,
    ):
        if app not in DEFAULT_PORTS:
            raise ValidationError(f"app must be one of: {', '.join(DEFAULT_PORTS)}.")
        if port is not None:
            number(port, "port", 0, 65535, integer=True)
        resolved_state_path = (ROOT / ".runtime" / f"{app}-state.json" if token is None else None) if state_path is _UNSET else state_path
        resolved_state_path = Path(resolved_state_path) if resolved_state_path else None
        owner_timeout = SERVER_LOCK_TIMEOUT if lock_timeout is _UNSET else number(lock_timeout, "lock_timeout", 0.001)
        broker_timeout = DEFAULT_LOCK_TIMEOUT if lock_timeout is _UNSET else owner_timeout
        self._server_lock = None
        if resolved_state_path is not None:
            lock_path = resolved_state_path.parent / f"{app}-state.lock"
            self._server_lock = _acquire_file_lock(lock_path, offset=1, timeout=owner_timeout)
        try:
            self.broker = Broker(
                app,
                resolved_state_path,
                port=port,
                validate_fn=validate_fn,
                audit_path=audit_path,
                max_audit_bytes=max_audit_bytes,
                lock_timeout=broker_timeout,
                _owns_server_lock=True,
            )
            self.token = token if token is not None else load_token(app, create=True, token_paths=token_paths, env_var=env_var)
            super().__init__(("127.0.0.1", self.broker.port), BridgeHandler)
            self.broker.port = self.server_port
        except BaseException:
            lock = self._server_lock
            self._server_lock = None
            if lock is not None:
                lock.release()
            raise

    def server_bind(self):
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def server_close(self):
        try:
            super().server_close()
        finally:
            lock = getattr(self, "_server_lock", None)
            if lock is not None:
                self._server_lock = None
                lock.release()


class BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, format, *args):
        pass  # Never log bearer tokens or payloads.

    def reply(self, status, payload):
        raw = json.dumps(payload, allow_nan=False, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            if getattr(self, "cep_origin", None):
                self.send_header("Access-Control-Allow-Origin", self.cep_origin)
                self.send_header("Vary", "Origin")
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            self.close_connection = True

    def guard(self, preflight=False):
        self.cep_origin = None
        hosts = self.headers.get_all("Host", [])
        port = self.server.server_port
        if len(hosts) != 1 or hosts[0].lower() not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            self.reply(403, error("forbidden_host", "Use the loopback bridge host and exact port."))
            return False
        origins = self.headers.get_all("Origin", [])
        if origins:
            # CEP file panels serialize their opaque origin as null. Some CEP
            # versions send file://; only these exact values are permitted.
            if len(origins) != 1 or origins[0] not in ("null", "file://"):
                self.reply(403, error("forbidden_origin", "Only local CEP file panel origins are allowed."))
                return False
            self.cep_origin = origins[0]
        if not preflight:
            auth = self.headers.get_all("Authorization", [])
            if len(auth) != 1 or not hmac.compare_digest(auth[0].encode("utf-8"), ("Bearer " + self.server.token).encode("utf-8")):
                self.reply(401, error("unauthorized", "Supply the app-specific bridge token as Authorization: Bearer <token>."))
                return False
        return True

    def do_OPTIONS(self):
        if not self.guard(preflight=True):
            return
        parsed = urlsplit(self.path)
        if parsed.path not in ("/health", "/next", "/call", "/result", "/submit", "/heartbeat", "/status"):
            self.reply(404, error("not_found", "Unknown bridge endpoint."))
            return
        requested = self.headers.get("Access-Control-Request-Headers", "")
        if any(h.strip().lower() not in ("authorization", "content-type") for h in requested.split(",") if h.strip()):
            self.reply(403, error("forbidden_headers", "Only Authorization and Content-Type are permitted."))
            return
        try:
            self.send_response(204)
            if self.cep_origin:
                self.send_header("Access-Control-Allow-Origin", self.cep_origin)
                self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Content-Length", "0")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            self.close_connection = True

    def do_GET(self):
        if not self.guard():
            return
        parsed = urlsplit(self.path)
        if parsed.path == "/health" and not parsed.query:
            self.reply(200, self.server.broker.health())
        elif parsed.path == "/next" and not parsed.query:
            self.reply(200, self.server.broker.next())
        elif parsed.path == "/status":
            try:
                params = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=False)
                unknown_params = set(params) - {"job_id"}
                if unknown_params:
                    raise ValidationError(f"Unsupported /status query parameters: {sorted(unknown_params)}.")
                job_id_values = params.get("job_id")
                if job_id_values is not None:
                    if len(job_id_values) != 1:
                        raise ValidationError("/status accepts at most one job_id parameter.")
                    job_id = text(job_id_values[0], "job_id")
                else:
                    job_id = None
            except ValidationError as exc:
                self.reply(400, error("validation_error", str(exc), outcome_unknown=False))
                return
            self.reply(200, self.server.broker.status(job_id))
        else:
            self.reply(404, error("not_found", "Use /health, /next, or /status."))

    def do_POST(self):
        if not self.guard():
            return
        if self.path not in ("/call", "/result", "/clear-unknown", "/submit", "/heartbeat"):
            self.reply(404, error("not_found", "Use /call, /result, /submit, /heartbeat, or /clear-unknown."))
            return
        try:
            if self.headers.get("Transfer-Encoding"):
                raise ValidationError("Transfer-Encoding is unsupported; send Content-Length.")
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or not lengths[0].isdigit() or not 0 < int(lengths[0]) <= MAX_BODY:
                raise ValidationError(f"Content-Length must be between 1 and {MAX_BODY} bytes.")
            if self.headers.get_content_type() != "application/json":
                raise ValidationError("Content-Type must be application/json.")
            raw = self.rfile.read(int(lengths[0]))
            if len(raw) != int(lengths[0]):
                raise ValidationError("Incomplete request body.")
            body = strict_loads(raw.decode("utf-8"))
            if not isinstance(body, dict):
                raise ValidationError("Request body must be a JSON object.")
            if self.path == "/call":
                if not {"operation", "args"} <= body.keys() or body.keys() - {"operation", "args", "timeout"}:
                    raise ValidationError("/call requires operation and args, with optional timeout.")
                result = self.server.broker.call(body["operation"], body["args"], body.get("timeout", 30))
            elif self.path == "/submit":
                if not {"operation", "args"} <= body.keys() or body.keys() - {
                    "operation",
                    "args",
                    "lease_seconds",
                    "max_lease",
                    "claim_timeout",
                }:
                    raise ValidationError(
                        "/submit requires operation and args, with optional lease_seconds, max_lease, and claim_timeout."
                    )
                result = self.server.broker.submit(
                    body["operation"],
                    body["args"],
                    lease_seconds=body.get("lease_seconds", DEFAULT_LEASE_SECONDS),
                    max_lease=body.get("max_lease", DEFAULT_MAX_LEASE),
                    claim_timeout=body.get("claim_timeout", DEFAULT_CLAIM_TIMEOUT),
                )
            elif self.path == "/heartbeat":
                if "id" not in body or body.keys() - {"id", "extend_seconds"}:
                    raise ValidationError("/heartbeat requires id, with optional extend_seconds.")
                result = self.server.broker.heartbeat(body["id"], extend_seconds=body.get("extend_seconds"))
            elif self.path == "/result":
                if set(body) != {"id", "result"} or not isinstance(body["result"], dict):
                    raise ValidationError("/result requires id and a result object.")
                text(body["id"], "id")
                # json.loads accepts numeric overflow such as 1e999; enforce finite recursively.
                json.dumps(body["result"], allow_nan=False)
                result = self.server.broker.result(body["id"], body["result"])
            else:
                if set(body) - {"job_id"}:
                    raise ValidationError("/clear-unknown accepts only optional job_id.")
                job_id = body.get("job_id")
                if job_id is not None:
                    job_id = text(job_id, "job_id")
                result = self.server.broker.clear_unknown(job_id)
            self.reply(200, result)
        except (ValueError, UnicodeError, OverflowError, RecursionError) as exc:
            self.reply(400, error("validation_error", str(exc)))
        except (TimeoutError, OSError):
            self.close_connection = True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", required=True, choices=tuple(DEFAULT_PORTS))
    parser.add_argument("--port", type=int)
    parser.add_argument("--clear-unknown", action="store_true", help="Clear a wedged outcome_unknown job after inspecting the Adobe app.")
    parser.add_argument("--job-id", default=None, help="Optional job ID to verify when clearing outcome_unknown.")
    options = parser.parse_args(argv)
    if options.job_id is not None and not options.clear_unknown:
        parser.error("--job-id requires --clear-unknown.")
    if options.clear_unknown:
        try:
            load_token(options.app)
            port = DEFAULT_PORTS[options.app] if options.port is None else options.port
            number(port, "port", 1, 65535, integer=True)
            if options.job_id is not None:
                text(options.job_id, "job_id")
            from core.client import BridgeClient
            result = BridgeClient(options.app, port).clear_unknown(options.job_id)
            if (
                not result.get("success")
                and result.get("error", {}).get("code") == "disconnected"
                and result.get("outcome_unknown") is False
            ):
                state_path = ROOT / ".runtime" / f"{options.app}-state.json"
                result = Broker(options.app, state_path).clear_unknown(options.job_id)
            print(json.dumps(result, ensure_ascii=False), flush=True)
            return 0 if result.get("success") else 1
        except (OSError, ValidationError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
    try:
        server = BridgeServer(options.app, options.port)
    except (OSError, ValidationError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(f"{options.app} bridge listening on 127.0.0.1:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
