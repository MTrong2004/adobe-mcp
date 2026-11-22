# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==1.30.0"]
# ///
"""Allowlisted After Effects tools. Run with uv run aftereffects/server.py."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP, Image
from pydantic import AfterValidator, BeforeValidator, Field, StrictInt

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from aftereffects.validation import validate_ae_operation
from core.client import BridgeClient
from core.media_verify import load_preview_image, verify_media_file
from core.schemas import (
    AbsolutePathText,
    DimensionInt,
    FiniteFloat,
    MultilineText,
    NonEmptyText,
    NonNegativeInt,
    PositiveInt32,
    ShortName,
    StrictBool,
    Vector2Or3,
)

mcp = FastMCP("After Effects MCP")
bridge = BridgeClient("aftereffects", validate_fn=validate_ae_operation)


def _reject_bool_float(value):
    if isinstance(value, bool):
        raise ValueError("Boolean is not a valid finite float.")
    return value


def _bounded_float(ge: float, le: float):
    return Annotated[float, BeforeValidator(_reject_bool_float), Field(ge=ge, le=le, allow_inf_nan=False)]


def _validate_png_path(value: str) -> str:
    if Path(value).suffix.lower() != ".png":
        raise ValueError("output_path must end with .png.")
    return value


def _validate_expression_text(value: str) -> str:
    if any(ord(ch) < 32 and ch not in ("\r", "\n", "\t") or ord(ch) == 127 for ch in value):
        raise ValueError("expression contains forbidden control characters.")
    return value


PngPathText = Annotated[AbsolutePathText, AfterValidator(_validate_png_path)]
PixelAspect = _bounded_float(0.01, 100.0)
DurationSeconds = _bounded_float(0.001, 10800.0)
FrameRate = _bounded_float(1.0, 99.0)
TransformScalar = _bounded_float(-1000000.0, 1000000.0)
OpacityValue = _bounded_float(0.0, 100.0)
TimeSeconds = _bounded_float(0.0, 10800.0)
SignedTimeSeconds = _bounded_float(-10800.0, 10800.0)
FontSize = _bounded_float(0.1, 1296.0)
ColorChannel = _bounded_float(0.0, 1.0)
ColorRGB = Annotated[list[ColorChannel], Field(min_length=3, max_length=3)]
BoxDimension = _bounded_float(1.0, 30000.0)
BoxSize = Annotated[list[BoxDimension], Field(min_length=2, max_length=2)]
PropertyPath = Annotated[list[ShortName], Field(min_length=1, max_length=16)]
PropertyVector = Annotated[list[TransformScalar], Field(min_length=1, max_length=4)]
PropertyValue = StrictBool | TransformScalar | PropertyVector
ExpressionText = Annotated[str, Field(max_length=32768), AfterValidator(_validate_expression_text)]
UndoSteps = Annotated[StrictInt, Field(ge=1, le=50)]
Justification = Literal["left", "center", "right", "full_left", "full_center", "full_right", "full"]
Interpolation = Literal["linear", "bezier", "hold"]
BlendingModeName = Literal[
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
]


@mcp.tool()
def aftereffects_health() -> dict:
    """Read bridge health and last_result to reconcile uncertain operations without queuing a job."""
    return bridge.health()


@mcp.tool()
def aftereffects_session_info() -> dict:
    """Read AE version and whether a project is open; requires the CEP panel."""
    return bridge.call("session_info", {})


@mcp.tool()
def aftereffects_project_info() -> dict:
    """Read project items, integer item IDs and composition layer indexes."""
    return bridge.call("project_info", {})


@mcp.tool()
def aftereffects_create_comp(
    name: NonEmptyText,
    width: DimensionInt,
    height: DimensionInt,
    pixel_aspect: PixelAspect,
    duration: DurationSeconds,
    frame_rate: FrameRate,
) -> dict:
    """Create a composition in the current project; return its item ID."""
    return bridge.call(
        "create_comp",
        dict(name=name, width=width, height=height, pixel_aspect=pixel_aspect, duration=duration, frame_rate=frame_rate),
    )


@mcp.tool()
def aftereffects_import_media(path: AbsolutePathText) -> dict:
    """Import an existing absolute local media file; image sequences are disabled."""
    return bridge.call("import_media", {"path": path})


@mcp.tool()
def aftereffects_add_layer(comp_id: PositiveInt32, item_id: PositiveInt32) -> dict:
    """Add footage or a composition by project item IDs, without changing selection."""
    return bridge.call("add_layer", {"comp_id": comp_id, "item_id": item_id})


@mcp.tool()
def aftereffects_set_layer_transform(
    comp_id: PositiveInt32,
    layer_index: PositiveInt32,
    position: Vector2Or3 | None = None,
    scale: Vector2Or3 | None = None,
    rotation: TransformScalar | None = None,
    opacity: OpacityValue | None = None,
) -> dict:
    """Set static layer transforms. Vector dimensions must match 2D/3D layer. Animated, expression, separated and locked properties are rejected."""
    args: dict = {"comp_id": comp_id, "layer_index": layer_index}
    args.update({key: value for key, value in dict(position=position, scale=scale, rotation=rotation, opacity=opacity).items() if value is not None})
    return bridge.call("set_layer_transform", args)


@mcp.tool()
def aftereffects_save_project(path: AbsolutePathText, overwrite: StrictBool = False) -> dict:
    """Save to an absolute local .aep path. Existing files require overwrite=true."""
    return bridge.call("save_project", {"path": path, "overwrite": overwrite})


@mcp.tool()
def aftereffects_render_comp(
    comp_id: PositiveInt32,
    output_path: AbsolutePathText,
    output_module_template: NonEmptyText | None = None,
    verify_media: StrictBool = True,
    max_wait_seconds: Annotated[StrictInt, Field(ge=1, le=14400)] = 300,
) -> dict:
    """Render one comp to a new single movie file; never overwrites. Existing queue flags are restored. max_wait_seconds > 300 uses broker lease/heartbeat/status polling up to 14400s. Timeout may leave render running: inspect AE/output before retrying."""
    args: dict = {"comp_id": comp_id, "output_path": output_path}
    if output_module_template is not None:
        args["output_module_template"] = output_module_template
    if max_wait_seconds <= 300:
        res = bridge.call("render_comp", args, timeout=max_wait_seconds)
    else:
        res = bridge.call_long("render_comp", args, max_lease=max_wait_seconds, max_wait_seconds=max_wait_seconds)
    if verify_media and isinstance(res, dict) and res.get("success") is True:
        res = dict(res)
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        target_path = data.get("output_path") if isinstance(data.get("output_path"), str) else output_path
        res["media_verification"] = verify_media_file(target_path)
    return res


@mcp.tool()
def aftereffects_export_frame(
    comp_id: PositiveInt32,
    output_path: PngPathText,
    time_seconds: TimeSeconds = 0.0,
    overwrite: StrictBool = False,
    return_image: StrictBool = False,
) -> Any:
    """Export one composition frame to an absolute local .png path via saveFrameToPng; set return_image=true to attach FastMCP.Image."""
    res = bridge.call(
        "export_frame",
        {"comp_id": comp_id, "output_path": output_path, "time_seconds": time_seconds, "overwrite": overwrite},
        timeout=300,
    )
    if not return_image or not isinstance(res, dict) or res.get("success") is not True:
        return res
    res = dict(res)
    data = res.get("data") if isinstance(res.get("data"), dict) else {}
    target_path = data.get("output_path") if isinstance(data.get("output_path"), str) else output_path
    try:
        raw, fmt = load_preview_image(target_path)
    except Exception as exc:
        res["preview_error"] = str(exc)
        return res
    res["preview_included"] = True
    res["preview_bytes"] = len(raw)
    res["preview_format"] = fmt
    return [res, Image(data=raw, format=fmt)]


@mcp.tool()
def aftereffects_get_comp_info(
    comp_id: PositiveInt32,
    include_effects: StrictBool = True,
    include_keyframes: StrictBool = False,
) -> dict:
    """Inspect detailed metadata, layers, transforms, text, effects, and optional keyframes for one composition."""
    return bridge.call(
        "get_comp_info",
        {"comp_id": comp_id, "include_effects": include_effects, "include_keyframes": include_keyframes},
    )


@mcp.tool()
def aftereffects_add_text_layer(
    comp_id: PositiveInt32,
    text: MultilineText,
    name: ShortName | None = None,
    font: ShortName | None = None,
    font_size: FontSize | None = None,
    color: ColorRGB | None = None,
    justification: Justification | None = None,
    box_size: BoxSize | None = None,
    start_time: SignedTimeSeconds | None = None,
    duration: DurationSeconds | None = None,
    position: Vector2Or3 | None = None,
) -> dict:
    """Create a point or box text layer with RGB color floats in [0.0, 1.0]."""
    args: dict = {"comp_id": comp_id, "text": text}
    optional = dict(
        name=name,
        font=font,
        font_size=font_size,
        color=color,
        justification=justification,
        box_size=box_size,
        start_time=start_time,
        duration=duration,
        position=position,
    )
    args.update({k: v for k, v in optional.items() if v is not None})
    return bridge.call("add_text_layer", args)


@mcp.tool()
def aftereffects_add_solid_layer(
    comp_id: PositiveInt32,
    name: ShortName,
    color: ColorRGB,
    width: DimensionInt | None = None,
    height: DimensionInt | None = None,
    pixel_aspect: PixelAspect | None = None,
    duration: DurationSeconds | None = None,
) -> dict:
    """Create a solid layer using RGB color floats in [0.0, 1.0]; dimensions default to composition settings."""
    args: dict = {"comp_id": comp_id, "name": name, "color": color}
    optional = dict(width=width, height=height, pixel_aspect=pixel_aspect, duration=duration)
    args.update({k: v for k, v in optional.items() if v is not None})
    return bridge.call("add_solid_layer", args)


@mcp.tool()
def aftereffects_update_layer(
    comp_id: PositiveInt32,
    layer_index: PositiveInt32,
    name: ShortName | None = None,
    enabled: StrictBool | None = None,
    locked: StrictBool | None = None,
    shy: StrictBool | None = None,
    solo: StrictBool | None = None,
    three_d: StrictBool | None = None,
    start_time: SignedTimeSeconds | None = None,
    in_point: SignedTimeSeconds | None = None,
    out_point: SignedTimeSeconds | None = None,
    parent_index: NonNegativeInt | None = None,
    move_before: PositiveInt32 | None = None,
    move_after: PositiveInt32 | None = None,
    blending_mode: BlendingModeName | None = None,
    position: Vector2Or3 | None = None,
    scale: Vector2Or3 | None = None,
    rotation: TransformScalar | None = None,
    opacity: OpacityValue | None = None,
    text: MultilineText | None = None,
    font_size: FontSize | None = None,
    fill_color: ColorRGB | None = None,
) -> dict:
    """Update layer flags, timing, parenting, stacking order, blending mode, transforms, or text properties."""
    args: dict = {"comp_id": comp_id, "layer_index": layer_index}
    optional = dict(
        name=name,
        enabled=enabled,
        locked=locked,
        shy=shy,
        solo=solo,
        three_d=three_d,
        start_time=start_time,
        in_point=in_point,
        out_point=out_point,
        parent_index=parent_index,
        move_before=move_before,
        move_after=move_after,
        blending_mode=blending_mode,
        position=position,
        scale=scale,
        rotation=rotation,
        opacity=opacity,
        text=text,
        font_size=font_size,
        fill_color=fill_color,
    )
    args.update({k: v for k, v in optional.items() if v is not None})
    return bridge.call("update_layer", args)


@mcp.tool()
def aftereffects_delete_layer(
    comp_id: PositiveInt32,
    layer_index: PositiveInt32,
    force: StrictBool = False,
) -> dict:
    """Delete a layer by 1-based index; locked layers require force=true."""
    return bridge.call("delete_layer", {"comp_id": comp_id, "layer_index": layer_index, "force": force})


@mcp.tool()
def aftereffects_set_keyframe(
    comp_id: PositiveInt32,
    layer_index: PositiveInt32,
    property_path: PropertyPath,
    time_seconds: TimeSeconds,
    value: PropertyValue,
    interpolation: Interpolation | None = None,
) -> dict:
    """Set a keyframe at time_seconds on a layer property resolved by property_path."""
    args: dict = {
        "comp_id": comp_id,
        "layer_index": layer_index,
        "property_path": property_path,
        "time_seconds": time_seconds,
        "value": value,
    }
    if interpolation is not None:
        args["interpolation"] = interpolation
    return bridge.call("set_keyframe", args)


@mcp.tool()
def aftereffects_set_expression(
    comp_id: PositiveInt32,
    layer_index: PositiveInt32,
    property_path: PropertyPath,
    expression: ExpressionText,
    enabled: StrictBool = True,
) -> dict:
    """Set or clear (empty string) an expression on a layer property; reverts and fails if AE reports expressionError."""
    return bridge.call(
        "set_expression",
        {
            "comp_id": comp_id,
            "layer_index": layer_index,
            "property_path": property_path,
            "expression": expression,
            "enabled": enabled,
        },
    )


@mcp.tool()
def aftereffects_add_effect(
    comp_id: PositiveInt32,
    layer_index: PositiveInt32,
    effect_name: ShortName,
    parameters: Annotated[dict[ShortName, PropertyValue], Field(max_length=64)] | None = None,
) -> dict:
    """Add an effect by display or match name to an AV/Text/Shape layer and optionally set initial parameters."""
    args: dict = {"comp_id": comp_id, "layer_index": layer_index, "effect_name": effect_name}
    if parameters is not None:
        args["parameters"] = parameters
    return bridge.call("add_effect", args)


@mcp.tool()
def aftereffects_list_output_templates() -> dict:
    """List available Render Settings and Output Module templates from the active project."""
    return bridge.call("list_output_templates", {})


@mcp.tool()
def aftereffects_undo(
    action: Literal["undo", "redo"] = "undo",
    steps: UndoSteps = 1,
) -> dict:
    """Undo or redo recent After Effects history steps via menu command execution."""
    return bridge.call("undo", {"action": action, "steps": steps})


if __name__ == "__main__":
    mcp.run(transport="stdio")
