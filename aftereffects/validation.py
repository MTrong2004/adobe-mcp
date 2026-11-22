"""Validation schema for all After Effects R1 and R2 bridge operations."""
from __future__ import annotations

from core.bridge import ValidationError, number, path_value, text, validate_operation

_R1_OPS = frozenset(
    {
        "session_info",
        "project_info",
        "save_project",
        "create_comp",
        "import_media",
        "add_layer",
        "set_layer_transform",
        "render_comp",
    }
)

_R2_SCHEMAS = {
    "export_frame": (("comp_id", "output_path"), ("time_seconds", "overwrite")),
    "get_comp_info": (("comp_id",), ("include_effects", "include_keyframes")),
    "add_text_layer": (
        ("comp_id", "text"),
        ("name", "font", "font_size", "color", "justification", "box_size", "start_time", "duration", "position"),
    ),
    "add_solid_layer": (("comp_id", "name", "color"), ("width", "height", "pixel_aspect", "duration")),
    "update_layer": (
        ("comp_id", "layer_index"),
        (
            "name",
            "enabled",
            "locked",
            "shy",
            "solo",
            "three_d",
            "start_time",
            "in_point",
            "out_point",
            "parent_index",
            "move_before",
            "move_after",
            "blending_mode",
            "position",
            "scale",
            "rotation",
            "opacity",
            "text",
            "font_size",
            "fill_color",
        ),
    ),
    "delete_layer": (("comp_id", "layer_index"), ("force",)),
    "set_keyframe": (("comp_id", "layer_index", "property_path", "time_seconds", "value"), ("interpolation",)),
    "set_expression": (("comp_id", "layer_index", "property_path", "expression"), ("enabled",)),
    "add_effect": (("comp_id", "layer_index", "effect_name"), ("parameters",)),
    "list_output_templates": ((), ()),
    "undo": ((), ("action", "steps")),
}

_JUSTIFICATIONS = frozenset({"left", "center", "right", "full_left", "full_center", "full_right", "full"})
_INTERPOLATIONS = frozenset({"linear", "bezier", "hold"})
_BLENDING_MODES = frozenset(
    {
        "normal",
        "dissolve",
        "darken",
        "multiply",
        "color_burn",
        "classic_color_burn",
        "linear_burn",
        "darker_color",
        "add",
        "lighten",
        "screen",
        "color_dodge",
        "classic_color_dodge",
        "linear_dodge",
        "lighter_color",
        "overlay",
        "soft_light",
        "hard_light",
        "linear_light",
        "vivid_light",
        "pin_light",
        "hard_mix",
        "difference",
        "classic_difference",
        "exclusion",
        "subtract",
        "divide",
        "hue",
        "saturation",
        "color",
        "luminosity",
        "stencil_alpha",
        "stencil_luma",
        "silhouette_alpha",
        "silhouette_luma",
        "alpha_add",
        "luminescent_premul",
    }
)


def _require_bool(value, name: str) -> bool:
    if type(value) is not bool:
        raise ValidationError(f"{name} must be a boolean.")
    return value


def _validate_color(value, name: str) -> None:
    if not isinstance(value, list) or len(value) != 3:
        raise ValidationError(f"{name} must be a 3-element RGB list in [0.0, 1.0].")
    for channel in value:
        number(channel, name, 0.0, 1.0)


def _validate_vector(value, name: str, *, min_len: int = 2, max_len: int = 3, low: float = -1000000.0, high: float = 1000000.0) -> None:
    if not isinstance(value, list) or not min_len <= len(value) <= max_len:
        raise ValidationError(f"{name} must have {min_len} to {max_len} finite numeric components.")
    for component in value:
        number(component, name, low, high)


def _validate_property_path(value) -> None:
    if not isinstance(value, list) or not 1 <= len(value) <= 16:
        raise ValidationError("property_path must be a list of 1 to 16 property names.")
    for segment in value:
        text(segment, "property_path entry", max_length=255)


def _validate_property_value(value, name: str) -> None:
    if type(value) is bool:
        return
    if isinstance(value, (int, float)):
        number(value, name, -1000000.0, 1000000.0)
        return
    if isinstance(value, list) and 1 <= len(value) <= 4:
        for component in value:
            number(component, name, -1000000.0, 1000000.0)
        return
    raise ValidationError(f"{name} must be a boolean, finite number, or list of 1 to 4 finite numbers.")


def _validate_expression(value) -> None:
    if not isinstance(value, str) or len(value) > 32768:
        raise ValidationError("expression must be a string up to 32768 characters.")
    if value:
        # Allow empty string to clear an expression; validate non-empty via multiline text rules
        # while still permitting whitespace-only lines if harmless — reject forbidden control chars.
        if any(ord(ch) < 32 and ch not in ("\r", "\n", "\t") or ord(ch) == 127 for ch in value):
            raise ValidationError("expression contains forbidden control characters.")


def validate_ae_operation(operation, args):
    if not isinstance(operation, str) or not isinstance(args, dict):
        raise ValidationError("operation must be a string and args must be an object.")
    if operation in _R1_OPS:
        return validate_operation("aftereffects", operation, args)
    if operation not in _R2_SCHEMAS:
        raise ValidationError(f"Unsupported aftereffects operation: {operation}.")

    required, optional = _R2_SCHEMAS[operation]
    missing = set(required) - args.keys()
    unknown = args.keys() - set(required + optional)
    if missing or unknown:
        raise ValidationError(f"Invalid arguments; missing={sorted(missing)}, unsupported={sorted(unknown)}.")

    result = dict(args)
    if "overwrite" in args:
        _require_bool(args["overwrite"], "overwrite")

    for key, value in args.items():
        if key in ("comp_id", "layer_index", "move_before", "move_after"):
            number(value, key, 1, 2147483647, integer=True)
        elif key == "parent_index":
            number(value, key, 0, 2147483647, integer=True)
        elif key == "output_path":
            result[key] = path_value(
                value,
                key,
                source=False,
                overwrite=bool(args.get("overwrite", False)),
                extensions=[".png"],
            )
        elif key == "time_seconds":
            number(value, key, 0.0, 10800.0)
        elif key in ("include_effects", "include_keyframes", "enabled", "locked", "shy", "solo", "three_d", "force"):
            _require_bool(value, key)
        elif key in ("name", "font", "effect_name"):
            text(value, key, max_length=255)
        elif key == "text":
            text(value, key, max_length=32768, allow_multiline=True)
        elif key == "font_size":
            number(value, key, 0.1, 1296.0)
        elif key in ("color", "fill_color"):
            _validate_color(value, key)
        elif key == "justification":
            if not isinstance(value, str) or value not in _JUSTIFICATIONS:
                raise ValidationError(f"justification must be one of: {', '.join(sorted(_JUSTIFICATIONS))}.")
        elif key == "box_size":
            _validate_vector(value, key, min_len=2, max_len=2, low=1.0, high=30000.0)
        elif key in ("start_time", "in_point", "out_point"):
            number(value, key, -10800.0, 10800.0)
        elif key == "duration":
            number(value, key, 0.001, 10800.0)
        elif key in ("width", "height"):
            number(value, key, 4, 30000, integer=True)
        elif key == "pixel_aspect":
            number(value, key, 0.01, 100.0)
        elif key in ("position", "scale"):
            _validate_vector(value, key, min_len=2, max_len=3)
        elif key == "rotation":
            number(value, key, -1000000.0, 1000000.0)
        elif key == "opacity":
            number(value, key, 0.0, 100.0)
        elif key == "blending_mode":
            if not isinstance(value, str) or value not in _BLENDING_MODES:
                raise ValidationError(f"Unsupported blending_mode: {value}.")
        elif key == "property_path":
            _validate_property_path(value)
        elif key == "value":
            _validate_property_value(value, "value")
        elif key == "interpolation":
            if not isinstance(value, str) or value not in _INTERPOLATIONS:
                raise ValidationError("interpolation must be linear, bezier, or hold.")
        elif key == "expression":
            _validate_expression(value)
        elif key == "parameters":
            if not isinstance(value, dict) or len(value) > 64:
                raise ValidationError("parameters must be an object with at most 64 entries.")
            for param_key, param_val in value.items():
                text(param_key, "parameter name", max_length=255)
                _validate_property_value(param_val, f"parameter {param_key}")
        elif key == "action":
            if not isinstance(value, str) or value not in ("undo", "redo"):
                raise ValidationError("action must be undo or redo.")
        elif key == "steps":
            number(value, key, 1, 50, integer=True)

    if operation == "update_layer":
        if not (set(args) - {"comp_id", "layer_index"}):
            raise ValidationError("Specify at least one layer property to update.")
        if "in_point" in args and "out_point" in args and args["out_point"] <= args["in_point"]:
            raise ValidationError("out_point must be greater than in_point.")
        if "move_before" in args and "move_after" in args:
            raise ValidationError("move_before and move_after are mutually exclusive.")
        if args.get("parent_index") == args["layer_index"]:
            raise ValidationError("parent_index cannot reference the layer itself.")
        if args.get("move_before") == args["layer_index"] or args.get("move_after") == args["layer_index"]:
            raise ValidationError("Cannot move a layer relative to itself.")

    return result
