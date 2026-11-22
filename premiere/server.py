# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==1.30.0"]
# ///
"""Allowlisted Premiere Pro UXP FastMCP stdio tools. Run with uv run --script premiere/server.py after starting the root broker."""
from __future__ import annotations

from pathlib import Path
import sys
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP, Image
from pydantic import AfterValidator, Field, StrictInt

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core.bridge import validate_operation
from core.client import BridgeClient
from core.media_verify import load_preview_image, verify_media_file
from core.schemas import (
    AbsolutePathText,
    DimensionInt,
    FiniteFloat,
    NonEmptyText,
    NonNegativeInt,
    PositiveInt32,
    ShortName,
    StrictBool,
)


def _require_extension(*extensions: str):
    allowed = tuple(ext.lower() for ext in extensions)

    def _check(value: str) -> str:
        if value.endswith(("/", "\\")) or Path(value).suffix.lower() not in allowed:
            raise ValueError(f"Path must end with one of: {', '.join(allowed)}.")
        return value

    return _check


PrprojPathText = Annotated[AbsolutePathText, AfterValidator(_require_extension(".prproj"))]
EprPathText = Annotated[AbsolutePathText, AfterValidator(_require_extension(".epr"))]
SqpresetPathText = Annotated[AbsolutePathText, AfterValidator(_require_extension(".sqpreset"))]
FrameImagePathText = Annotated[AbsolutePathText, AfterValidator(_require_extension(".jpg", ".jpeg", ".png"))]
TrackIndex = Annotated[NonNegativeInt, Field(le=10000)]
TimeSeconds = Annotated[FiniteFloat, Field(ge=0, le=10800000)]
Vector2 = Annotated[
    list[Annotated[FiniteFloat, Field(ge=-1000000, le=1000000)]],
    Field(min_length=2, max_length=2),
]

def validate_premiere_operation(operation: str, args: dict) -> dict:
    return validate_operation("premiere", operation, args)


mcp = FastMCP("Premiere Pro UXP")
client = BridgeClient("premiere", validate_fn=validate_premiere_operation)


@mcp.tool()
def premiere_health() -> dict:
    """Read authenticated broker health and last receipt; does not open Premiere."""
    return client.health()


@mcp.tool()
def premiere_session_info() -> dict:
    """Read UXP session availability and supported capabilities."""
    return client.call("session_info", {})


@mcp.tool()
def premiere_project_info() -> dict:
    """Read active project, live item IDs (getId), media paths, and sequence GUIDs."""
    return client.call("project_info", {})


@mcp.tool()
def premiere_import_media(
    paths: Annotated[list[AbsolutePathText], Field(min_length=1, max_length=1000)],
    bin_name: ShortName | None = None,
) -> dict:
    """Import existing absolute media paths into root or a named root bin; verify new or already-present items."""
    args: dict = {"paths": paths}
    if bin_name is not None:
        args["bin_name"] = bin_name
    return client.call("import_media", args, timeout=120)


@mcp.tool()
def premiere_create_sequence(
    name: ShortName,
    item_node_ids: Annotated[list[NonEmptyText], Field(min_length=1, max_length=1000)],
) -> dict:
    """Create sequence from live clip item IDs returned by project_info/import_media."""
    return client.call("create_sequence", {"name": name, "item_node_ids": item_node_ids}, timeout=120)


@mcp.tool()
def premiere_insert_clip(
    sequence_id: NonEmptyText,
    project_item_id: NonEmptyText,
    track_type: Literal["video", "audio"],
    track_index: TrackIndex,
    time_seconds: TimeSeconds,
    companion_track_index: TrackIndex | None = None,
) -> dict:
    """Insert into existing zero-based track. Mixed AV requires explicit opposite companion track; single-stream forbids companion_track_index."""
    args: dict = {
        "sequence_id": sequence_id,
        "project_item_id": project_item_id,
        "track_type": track_type,
        "track_index": track_index,
        "time_seconds": time_seconds,
    }
    if companion_track_index is not None:
        args["companion_track_index"] = companion_track_index
    return client.call("insert_clip", args, timeout=120)


@mcp.tool()
def premiere_export_sequence(
    sequence_id: NonEmptyText,
    output_path: AbsolutePathText,
    preset_path: EprPathText,
    verify_media: StrictBool = True,
    max_wait_seconds: Annotated[StrictInt, Field(ge=1, le=14400)] = 300,
) -> dict:
    """Immediate export with existing .epr preset to new absolute path; verify nonempty output. max_wait_seconds > 300 uses broker lease/heartbeat/status polling up to 14400s. Timeout may leave export running; never blindly retry."""
    args = {"sequence_id": sequence_id, "output_path": output_path, "preset_path": preset_path}
    if max_wait_seconds <= 300:
        res = client.call("export_sequence", args, timeout=max_wait_seconds)
    else:
        res = client.call_long("export_sequence", args, max_lease=max_wait_seconds, max_wait_seconds=max_wait_seconds)
    if verify_media and isinstance(res, dict) and res.get("success") is True:
        res = dict(res)
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        target_path = data.get("output_path") if isinstance(data.get("output_path"), str) else output_path
        res["media_verification"] = verify_media_file(target_path)
    return res


@mcp.tool()
def premiere_save_project(path: PrprojPathText, overwrite: StrictBool = False) -> dict:
    """Save As to absolute .prproj path; saved copy becomes active. Verify project path and nonempty file."""
    return client.call("save_project", {"path": path, "overwrite": overwrite}, timeout=120)


@mcp.tool()
def premiere_export_frame(
    output_path: FrameImagePathText,
    sequence_id: NonEmptyText | None = None,
    time_seconds: TimeSeconds | None = None,
    width: DimensionInt | None = None,
    height: DimensionInt | None = None,
    overwrite: StrictBool = False,
    return_image: StrictBool = False,
) -> Any:
    """Export a single frame to .jpg/.jpeg (recommended default for quick visual checks) or .png; sequence_id=None targets active sequence, time_seconds=None exports at playhead, and return_image=true attaches FastMCP.Image."""
    args: dict = {"output_path": output_path, "overwrite": overwrite}
    if sequence_id is not None:
        args["sequence_id"] = sequence_id
    if time_seconds is not None:
        args["time_seconds"] = time_seconds
    if width is not None:
        args["width"] = width
    if height is not None:
        args["height"] = height
    res = client.call("export_frame", args, timeout=120)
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
def premiere_get_sequence_info(sequence_id: NonEmptyText | None = None) -> dict:
    """Inspect sequence metadata, video/audio tracks, and ordered clips (clip_index); sequence_id=None inspects the active sequence."""
    args: dict = {}
    if sequence_id is not None:
        args["sequence_id"] = sequence_id
    return client.call("get_sequence_info", args)


@mcp.tool()
def premiere_overwrite_clip(
    sequence_id: NonEmptyText,
    project_item_id: NonEmptyText,
    track_type: Literal["video", "audio"],
    track_index: TrackIndex,
    time_seconds: TimeSeconds,
    companion_track_index: TrackIndex | None = None,
) -> dict:
    """Overwrite clip onto existing zero-based track(s) at time_seconds without rippling; mixed AV requires explicit companion_track_index."""
    args: dict = {
        "sequence_id": sequence_id,
        "project_item_id": project_item_id,
        "track_type": track_type,
        "track_index": track_index,
        "time_seconds": time_seconds,
    }
    if companion_track_index is not None:
        args["companion_track_index"] = companion_track_index
    return client.call("overwrite_clip", args, timeout=120)


@mcp.tool()
def premiere_remove_clip(
    sequence_id: NonEmptyText,
    track_type: Literal["video", "audio"],
    track_index: TrackIndex,
    clip_index: NonNegativeInt,
    ripple: StrictBool = False,
) -> dict:
    """Remove the timeline clip at (track_type, track_index, clip_index), optionally rippling subsequent clips."""
    return client.call(
        "remove_clip",
        {
            "sequence_id": sequence_id,
            "track_type": track_type,
            "track_index": track_index,
            "clip_index": clip_index,
            "ripple": ripple,
        },
        timeout=120,
    )


@mcp.tool()
def premiere_move_clip(
    sequence_id: NonEmptyText,
    track_type: Literal["video", "audio"],
    track_index: TrackIndex,
    clip_index: NonNegativeInt,
    new_time_seconds: TimeSeconds,
    target_track_index: TrackIndex | None = None,
) -> dict:
    """Move timeline clip at (track_type, track_index, clip_index) to new_time_seconds, optionally onto target_track_index."""
    args: dict = {
        "sequence_id": sequence_id,
        "track_type": track_type,
        "track_index": track_index,
        "clip_index": clip_index,
        "new_time_seconds": new_time_seconds,
    }
    if target_track_index is not None:
        args["target_track_index"] = target_track_index
    return client.call("move_clip", args, timeout=120)


@mcp.tool()
def premiere_trim_clip(
    sequence_id: NonEmptyText,
    track_type: Literal["video", "audio"],
    track_index: TrackIndex,
    clip_index: NonNegativeInt,
    start_seconds: TimeSeconds | None = None,
    end_seconds: TimeSeconds | None = None,
    in_point_seconds: TimeSeconds | None = None,
    out_point_seconds: TimeSeconds | None = None,
) -> dict:
    """Trim timeline clip start/end or source in/out points in seconds (at least one bound required)."""
    args: dict = {
        "sequence_id": sequence_id,
        "track_type": track_type,
        "track_index": track_index,
        "clip_index": clip_index,
    }
    if start_seconds is not None:
        args["start_seconds"] = start_seconds
    if end_seconds is not None:
        args["end_seconds"] = end_seconds
    if in_point_seconds is not None:
        args["in_point_seconds"] = in_point_seconds
    if out_point_seconds is not None:
        args["out_point_seconds"] = out_point_seconds
    return client.call("trim_clip", args, timeout=120)


@mcp.tool()
def premiere_set_clip_properties(
    sequence_id: NonEmptyText,
    track_type: Literal["video", "audio"],
    track_index: TrackIndex,
    clip_index: NonNegativeInt,
    opacity: Annotated[FiniteFloat, Field(ge=0, le=100)] | None = None,
    position: Vector2 | None = None,
    scale: Annotated[FiniteFloat, Field(ge=0, le=10000)] | None = None,
    rotation: Annotated[FiniteFloat, Field(ge=-1000000, le=1000000)] | None = None,
    volume_db: Annotated[FiniteFloat, Field(ge=-96, le=24)] | None = None,
    enabled: StrictBool | None = None,
) -> dict:
    """Set static clip properties. Video tracks accept opacity/position/scale/rotation/enabled (position is normalized [0.0..1.0] PointF); audio tracks accept volume_db/enabled."""
    args: dict = {
        "sequence_id": sequence_id,
        "track_type": track_type,
        "track_index": track_index,
        "clip_index": clip_index,
    }
    if opacity is not None:
        args["opacity"] = opacity
    if position is not None:
        args["position"] = position
    if scale is not None:
        args["scale"] = scale
    if rotation is not None:
        args["rotation"] = rotation
    if volume_db is not None:
        args["volume_db"] = volume_db
    if enabled is not None:
        args["enabled"] = enabled
    return client.call("set_clip_properties", args, timeout=120)


@mcp.tool()
def premiere_create_bin(name: ShortName, parent_bin_id: NonEmptyText | None = None) -> dict:
    """Create a new project bin at root or inside parent_bin_id."""
    args: dict = {"name": name}
    if parent_bin_id is not None:
        args["parent_bin_id"] = parent_bin_id
    return client.call("create_bin", args, timeout=120)


@mcp.tool()
def premiere_create_empty_sequence(name: ShortName, preset_path: SqpresetPathText | None = None) -> dict:
    """Create a new empty sequence by name, optionally from an existing .sqpreset file."""
    args: dict = {"name": name}
    if preset_path is not None:
        args["preset_path"] = preset_path
    return client.call("create_empty_sequence", args, timeout=120)


@mcp.tool()
def premiere_undo(
    steps: Annotated[PositiveInt32, Field(le=100)] = 1,
    redo: StrictBool = False,
) -> dict:
    """Undo or redo host actions (capability-gated; Premiere Pro 26 UXP may report unsupported if no programmatic undo API exists)."""
    return client.call("undo", {"steps": steps, "redo": redo}, timeout=120)


if __name__ == "__main__":
    mcp.run(transport="stdio")
