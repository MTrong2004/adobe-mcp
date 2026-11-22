"""Local authenticated broker for the optional Photoshop UXP plugin (stdlib only)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.bridge import (
    BridgeHandler,
    BridgeServer as CoreBridgeServer,
    Broker as CoreBroker,
    DEFAULT_PORTS,
    ValidationError,
    _UNSET,
    load_token,
    number,
    path_value,
    strict_loads,
    text,
    token_path,
)

APP = "photoshop"
DEFAULT_PORT = DEFAULT_PORTS[APP]
PORT = DEFAULT_PORT
TOKEN_ENV = "PS_UXP_TOKEN"
RUNTIME_TOKEN_FILE = token_path(APP)
LEGACY_TOKEN_FILE = Path(__file__).with_name("bridge-token.txt")
TOKEN_FILE = LEGACY_TOKEN_FILE
STATE_FILE = ROOT / ".runtime" / "photoshop-state.json"
Handler = BridgeHandler

_BLEND_MODES = frozenset({
    "normal", "dissolve",
    "darken", "multiply", "colorburn", "linearburn", "darkercolor",
    "lighten", "screen", "colordodge", "lineardodge", "add", "lightercolor",
    "overlay", "softlight", "hardlight", "vividlight", "linearlight", "pinlight", "hardmix",
    "difference", "exclusion", "subtract", "divide",
    "hue", "saturation", "color", "colorblend", "luminosity",
    "passthrough",
})
_DOC_MODES = frozenset({"rgb", "cmyk", "grayscale", "lab"})
_DOC_FILLS = frozenset({"white", "transparent", "background"})
_SAVE_FORMATS = frozenset({"psd", "jpg", "jpeg", "png"})
_EXPORT_FORMATS = frozenset({"jpg", "jpeg", "png"})
_PLACEMENTS = frozenset({"above", "below", "inside", "top", "bottom"})
_SELECT_MODES = frozenset({"rect", "ellipse", "all", "none", "invert", "layer_pixels"})
_SELECT_COMBINES = frozenset({"replace", "add", "subtract", "intersect"})
_MASK_ACTIONS = frozenset({
    "reveal_all", "hide_all", "from_selection", "delete",
    "apply", "to_selection", "enable", "disable",
})

_SCHEMAS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "get_session_info": ((), ()),
    "get_selection_info": ((), ()),
    "get_active_document_info": ((), ("include_layers", "max_depth")),
    "session_info": ((), ()),
    "document_info": ((), ("document_id", "include_layers", "max_depth")),
    "selection_info": ((), ("document_id",)),
    "activate_document": ((), ("document_id", "name")),
    "close_document": ((), ("document_id", "save")),
    "create_document": ((), ("width", "height", "name", "mode", "resolution", "fill")),
    "open_document": (("file_path",), ()),
    "save_document": ((), ("document_id", "file_path", "format", "quality")),
    "export_image": (("file_path",), ("document_id", "format", "quality", "max_size", "trim_transparent", "region")),
    "create_text_layer": (("text",), ("document_id", "x", "y", "size", "color_r", "color_g", "color_b", "font", "name")),
    "create_solid_color_layer": ((), ("document_id", "color_r", "color_g", "color_b", "name")),
    "create_group": ((), ("document_id", "name", "layer_ids")),
    "update_layer": (
        ("document_id", "layer_id"),
        ("name", "visible", "opacity", "fill_opacity", "blend_mode", "clipped", "text", "select"),
    ),
    "transform_layer": (
        ("layer_id",),
        ("document_id", "x", "y", "dx", "dy", "width", "height", "scale_percent", "rotate"),
    ),
    "duplicate_layer": ((), ("document_id", "layer_id", "new_name", "to_document_id")),
    "delete_layer": (("layer_id",), ("document_id",)),
    "arrange_layer": (("layer_id", "placement"), ("document_id", "target_layer_id")),
    "select": (("mode",), ("document_id", "x", "y", "width", "height", "layer_id", "feather", "combine")),
    "layer_mask": ((), ("document_id", "layer_id", "action")),
    "undo": ((), ("document_id", "steps", "redo")),
}
OPERATIONS = frozenset(_SCHEMAS)


def _token_paths() -> tuple[Path, Path]:
    return (RUNTIME_TOKEN_FILE, TOKEN_FILE)


def get_token(create: bool = False) -> str:
    return load_token(APP, create=create, token_paths=_token_paths(), env_var=TOKEN_ENV)


def _require_bool(value, name: str) -> bool:
    if type(value) is not bool:
        raise ValidationError(f"{name} must be a boolean.")
    return value


def _normalize_blend_mode(value) -> str:
    raw = text(value, "blend_mode", max_length=64)
    normalized = raw.strip().lower().replace("_", "").replace(" ", "")
    if normalized not in _BLEND_MODES:
        raise ValidationError(f"Unsupported blend_mode: {raw}.")
    return raw


def validate(operation, args) -> dict:
    if not isinstance(operation, str) or operation not in _SCHEMAS or not isinstance(args, dict):
        raise ValidationError("Unsupported operation or invalid args.")
    required, optional = _SCHEMAS[operation]
    missing = set(required) - args.keys()
    unknown = args.keys() - set(required + optional)
    if missing or unknown:
        raise ValidationError(f"Invalid arguments; missing={sorted(missing)}, unsupported={sorted(unknown)}.")

    result = dict(args)
    for key, value in args.items():
        if key in ("document_id", "layer_id", "target_layer_id", "to_document_id"):
            number(value, key, 1, 2147483647, integer=True)
        elif key == "max_depth":
            if operation == "get_active_document_info":
                number(value, key, -2147483648, 2147483647, integer=True)
            else:
                number(value, key, -1, 100, integer=True)
        elif key in ("include_layers", "visible", "save", "trim_transparent", "clipped", "select", "redo"):
            _require_bool(value, key)
        elif key == "name":
            if operation == "create_text_layer" and value == "":
                pass
            else:
                text(value, "name", max_length=255)
        elif key == "new_name":
            if value != "":
                text(value, "new_name", max_length=255)
        elif key == "font":
            if not isinstance(value, str):
                raise ValidationError("font must be a string.")
            if value != "":
                text(value, "font", max_length=255)
        elif key == "text":
            text(value, "text", allow_multiline=True)
        elif key in ("opacity", "fill_opacity"):
            number(value, key, 0, 100)
        elif key == "blend_mode":
            _normalize_blend_mode(value)
        elif key in ("width", "height"):
            if operation == "create_document":
                number(value, key, 1, 300000, integer=True)
            elif operation == "transform_layer":
                number(value, key, 1e-6, 1000000)
            else:
                number(value, key, -1000000, 1000000)
        elif key == "resolution":
            number(value, "resolution", 0.0001, 24000)
        elif key == "mode":
            if operation == "create_document":
                if not isinstance(value, str) or value.lower() not in _DOC_MODES:
                    raise ValidationError(f"mode must be one of: {', '.join(sorted(_DOC_MODES))}.")
            elif operation == "select":
                if not isinstance(value, str) or value not in _SELECT_MODES:
                    raise ValidationError(f"mode must be one of: {', '.join(sorted(_SELECT_MODES))}.")
        elif key == "fill":
            if not isinstance(value, str) or value.lower() not in _DOC_FILLS:
                raise ValidationError(f"fill must be one of: {', '.join(sorted(_DOC_FILLS))}.")
        elif key == "format":
            allowed = _SAVE_FORMATS if operation == "save_document" else _EXPORT_FORMATS
            if not isinstance(value, str) or value.lower() not in allowed:
                raise ValidationError(f"format must be one of: {', '.join(sorted(allowed))}.")
        elif key == "quality":
            number(value, "quality", 0, 12, integer=True)
        elif key == "max_size":
            number(value, "max_size", 0, 300000, integer=True)
        elif key == "file_path":
            if operation == "open_document":
                result[key] = path_value(value, "file_path", source=True)
            elif operation == "save_document":
                if not isinstance(value, str):
                    raise ValidationError("file_path must be a string.")
                if value != "":
                    result[key] = path_value(value, "file_path", source=False, overwrite=True)
            elif operation == "export_image":
                result[key] = path_value(value, "file_path", source=False, overwrite=True)
        elif key == "region":
            if not isinstance(value, list) or len(value) != 4:
                raise ValidationError("region must be a [left, top, right, bottom] list.")
            l, t, r, b = (number(item, "region coordinate", -1000000, 1000000) for item in value)
            if r <= l or b <= t:
                raise ValidationError("region requires right > left and bottom > top.")
        elif key in ("x", "y", "dx", "dy", "rotate"):
            number(value, key, -1000000, 1000000)
        elif key == "size":
            number(value, "size", 1e-6, 10000)
        elif key == "scale_percent":
            number(value, "scale_percent", 1e-6, 1000000)
        elif key in ("color_r", "color_g", "color_b"):
            number(value, key, 0, 255)
        elif key == "layer_ids":
            if not isinstance(value, list) or len(value) > 1000:
                raise ValidationError("layer_ids must be a list of at most 1000 positive integers.")
            seen_ids = set()
            for item in value:
                number(item, "layer_ids entry", 1, 2147483647, integer=True)
                if item in seen_ids:
                    raise ValidationError("layer_ids must not contain duplicates.")
                seen_ids.add(item)
        elif key == "placement":
            if not isinstance(value, str) or value not in _PLACEMENTS:
                raise ValidationError(f"placement must be one of: {', '.join(sorted(_PLACEMENTS))}.")
        elif key == "feather":
            number(value, "feather", 0, 10000)
        elif key == "combine":
            if not isinstance(value, str) or value not in _SELECT_COMBINES:
                raise ValidationError(f"combine must be one of: {', '.join(sorted(_SELECT_COMBINES))}.")
        elif key == "action":
            if not isinstance(value, str) or value not in _MASK_ACTIONS:
                raise ValidationError(f"action must be one of: {', '.join(sorted(_MASK_ACTIONS))}.")
        elif key == "steps":
            number(value, "steps", 1, 1000, integer=True)

    if operation == "activate_document" and not ("document_id" in args or "name" in args):
        raise ValidationError("Specify document_id or name.")
    if operation == "save_document":
        fmt = str(args.get("format", "psd")).lower()
        if not args.get("file_path") and fmt != "psd":
            raise ValidationError("file_path is required when saving as jpg or png.")
    if operation == "update_layer" and not set(args).intersection(
        ("name", "visible", "opacity", "fill_opacity", "blend_mode", "clipped", "text", "select")
    ):
        raise ValidationError("Specify at least one layer property to update.")
    if operation == "transform_layer" and "scale_percent" in args and ("width" in args or "height" in args):
        raise ValidationError("Do not combine scale_percent with width or height.")
    if operation == "arrange_layer":
        placement = args["placement"]
        if placement in ("above", "below", "inside") and "target_layer_id" not in args:
            raise ValidationError(f"target_layer_id is required for placement '{placement}'.")
        if placement in ("top", "bottom") and "target_layer_id" in args:
            raise ValidationError(f"target_layer_id is not supported for placement '{placement}'.")
    if operation == "select" and args["mode"] in ("rect", "ellipse"):
        w = args.get("width", 0)
        h = args.get("height", 0)
        if not (isinstance(w, (int, float)) and not isinstance(w, bool) and w > 0 and isinstance(h, (int, float)) and not isinstance(h, bool) and h > 0):
            raise ValidationError(f"mode '{args['mode']}' requires width > 0 and height > 0.")

    return result


class Broker(CoreBroker):
    def __init__(self, state_path=None, *, port=None, validate_fn=None):
        super().__init__(APP, state_path, port=port, validate_fn=validate_fn or validate)

    def status(self) -> dict:
        return self.health()

    def finish(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValidationError("Payload must be an object.")
        job_id = payload.get("id")
        if "error" in payload:
            result = {"success": False, "error": {"code": "host_error", "message": str(payload["error"])}}
        else:
            result = payload.get("result")
        if not isinstance(result, dict):
            raise ValidationError("Result must be an object.")
        ack = self.result(job_id, result)
        if not ack.get("success"):
            raise ValidationError(ack.get("error", {}).get("message", "Unknown job"))
        return ack


class BridgeServer(CoreBridgeServer):
    def __init__(
        self,
        port=None,
        token=None,
        *,
        state_path=_UNSET,
        token_paths=None,
        env_var=None,
        validate_fn=None,
    ):
        resolved_token_paths = _token_paths() if token_paths is None else token_paths
        resolved_env_var = TOKEN_ENV if env_var is None else env_var
        resolved_state_path = (STATE_FILE if token is None else None) if state_path is _UNSET else state_path
        super().__init__(
            APP,
            port=port,
            token=token,
            state_path=resolved_state_path,
            token_paths=resolved_token_paths,
            env_var=resolved_env_var,
            validate_fn=validate_fn or validate,
        )


class Server(BridgeServer):
    def __init__(self, address, token, *, state_path=None, token_paths=None, env_var=None, validate_fn=None):
        if isinstance(address, tuple):
            if len(address) != 2 or address[0] not in ("127.0.0.1", "localhost"):
                raise ValidationError("Bridge server must bind to loopback 127.0.0.1.")
            port = address[1]
        else:
            port = address
        super().__init__(
            port=port,
            token=token,
            state_path=state_path,
            token_paths=token_paths,
            env_var=env_var,
            validate_fn=validate_fn,
        )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int)
    parser.add_argument("--clear-unknown", action="store_true", help="Clear a wedged outcome_unknown job after inspecting Photoshop.")
    parser.add_argument("--job-id", default=None, help="Optional job ID to verify when clearing outcome_unknown.")
    options = parser.parse_args(argv)
    if options.job_id is not None and not options.clear_unknown:
        parser.error("--job-id requires --clear-unknown.")
    if options.clear_unknown:
        try:
            get_token()
            port = PORT if options.port is None else options.port
            number(port, "port", 1, 65535, integer=True)
            if options.job_id is not None:
                text(options.job_id, "job_id")
            from core.client import BridgeClient

            result = BridgeClient(
                APP,
                port,
                token_paths=_token_paths(),
                env_var=TOKEN_ENV,
                validate_fn=validate,
            ).clear_unknown(options.job_id)
            if (
                not result.get("success")
                and result.get("error", {}).get("code") == "disconnected"
                and result.get("outcome_unknown") is False
            ):
                result = Broker(STATE_FILE).clear_unknown(options.job_id)
            print(json.dumps(result, ensure_ascii=False), flush=True)
            return 0 if result.get("success") else 1
        except (OSError, ValidationError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    try:
        server = BridgeServer(options.port)
    except (OSError, ValidationError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(f"Photoshop UXP bridge listening on 127.0.0.1:{server.server_port}", flush=True)
    print("Token: PS_UXP_TOKEN environment variable, .runtime/photoshop-token.txt, or photoshop/bridge-token.txt.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
