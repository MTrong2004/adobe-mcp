"""Optional additive MCP tools; existing COM tools remain unchanged."""
from __future__ import annotations

import asyncio
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.bridge import ValidationError, error, validate_local_absolute_path
from core.client import BridgeClient

try:
    from photoshop.uxp_bridge import APP, PORT, RUNTIME_TOKEN_FILE, TOKEN_ENV, TOKEN_FILE, validate
except ImportError:
    from uxp_bridge import APP, PORT, RUNTIME_TOKEN_FILE, TOKEN_ENV, TOKEN_FILE, validate

client = BridgeClient(
    APP,
    port=PORT,
    token_paths=(RUNTIME_TOKEN_FILE, TOKEN_FILE),
    env_var=TOKEN_ENV,
    validate_fn=validate,
)
BASE_URL = client.base_url

_KNOWN_OUTPUT_EXTS = {".psd", ".psb", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp", ".bmp", ".gif"}
_FMT_EXT_MAP = {"psd": ".psd", "jpg": ".jpg", "jpeg": ".jpg", "png": ".png"}


def _output_file_snapshot(file_path: str) -> tuple[int, int] | None:
    """Capture size and high-resolution modification time before Photoshop writes."""
    if not isinstance(file_path, str) or not file_path.strip():
        return None
    try:
        output = Path(file_path)
        stat = output.stat()
        return (stat.st_size, stat.st_mtime_ns) if output.is_file() else None
    except (OSError, ValueError):
        return None


def _verify_output_file(result: dict[str, Any], before: tuple[int, int] | None = None) -> dict[str, Any]:
    """Verify a successful Photoshop save/export produced a non-empty, fresh local file."""
    if not result.get("success"):
        return result
    file_path = result.get("file_path")
    if not isinstance(file_path, str) or not file_path.strip():
        return error("verification_failed", "Photoshop reported success without an output file path.", outcome_unknown=False)
    try:
        output = Path(file_path)
        stat = output.stat()
        if not output.is_file() or stat.st_size <= 0:
            raise OSError("output is missing, not a regular file, or empty")
        if before is not None and (stat.st_size, stat.st_mtime_ns) == before:
            raise OSError("output file was not changed by this save/export")
    except (OSError, ValueError) as exc:
        return {
            "success": False,
            "file_path": file_path,
            "error": {"code": "verification_failed", "message": f"Photoshop reported success but the output file could not be verified: {exc}"},
            "outcome_unknown": False,
        }
    return {**result, "verified": True, "file_size_bytes": stat.st_size}


def _prepare_output_path(file_path: str, fmt: str) -> Path:
    if not isinstance(fmt, str) or fmt.lower() not in _FMT_EXT_MAP:
        raise ValidationError(f"Unknown format: {fmt}")
    target_ext = _FMT_EXT_MAP[fmt.lower()]
    raw = validate_local_absolute_path(file_path, "file_path")
    p = Path(raw)
    if p.suffix.lower() in _KNOWN_OUTPUT_EXTS:
        target = p.with_suffix(target_ext)
    else:
        target = Path(f"{p}{target_ext}")
    validate_local_absolute_path(str(target), "file_path")
    if target.exists() and target.is_dir():
        raise ValidationError(f"Output path is a directory: {target}")
    if target.is_symlink():
        raise ValidationError("file_path must not be a symlink.")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


async def call(operation: str, args: dict[str, Any] | None = None, timeout: float = 30) -> dict[str, Any]:
    if args is None:
        args = {}
    return await asyncio.to_thread(client.call, operation, args, timeout)


def register_uxp_tools(mcp) -> None:
    @mcp.tool()
    async def photoshop_uxp_status() -> dict:
        """Trạng thái cầu nối UXP tùy chọn (không khởi động Photoshop, không sửa tài liệu)."""
        return await asyncio.to_thread(client.health)

    @mcp.tool()
    async def photoshop_uxp_get_session_info() -> dict:
        """Đọc danh sách tài liệu bằng API UXP chính thức. Cần mở panel MCP UXP Bridge và kết nối."""
        return await call("session_info", {})

    @mcp.tool()
    async def photoshop_uxp_get_document_info(
        document_id: int | None = None,
        include_layers: bool = True,
        max_depth: int = -1,
    ) -> dict:
        """Đọc tài liệu/cây layer qua UXP, kích thước pixel. Lấy ID từ công cụ UXP, không giả định ID COM tương đương."""
        args: dict[str, Any] = {"include_layers": include_layers, "max_depth": max_depth}
        if document_id is not None:
            args["document_id"] = document_id
        return await call("document_info", args)

    @mcp.tool()
    async def photoshop_uxp_get_selection_info(document_id: int | None = None) -> dict:
        """Đọc trạng thái vùng chọn hiện tại (hoặc theo document_id) qua UXP."""
        args: dict[str, Any] = {}
        if document_id is not None:
            args["document_id"] = document_id
        return await call("selection_info", args)

    @mcp.tool()
    async def photoshop_uxp_create_document(
        width: int = 1000,
        height: int = 1000,
        name: str = "Untitled",
        mode: str = "rgb",
        resolution: float = 72,
        fill: str = "white",
    ) -> dict:
        """Tạo tài liệu Photoshop mới qua UXP với kích thước pixel."""
        return await call(
            "create_document",
            {
                "width": width,
                "height": height,
                "name": name,
                "mode": mode,
                "resolution": resolution,
                "fill": fill,
            },
        )

    @mcp.tool()
    async def photoshop_uxp_open_document(file_path: str) -> dict:
        """Mở tài liệu Photoshop từ đường dẫn tuyệt đối trên máy qua UXP."""
        return await call("open_document", {"file_path": file_path}, timeout=120)

    @mcp.tool()
    async def photoshop_uxp_save_document(
        file_path: str = "",
        format: str = "psd",
        quality: int = 10,
        document_id: int | None = None,
    ) -> dict:
        """Lưu tài liệu hiện tại (hoặc theo document_id) qua UXP với định dạng psd/jpg/png và kiểm chứng file đầu ra."""
        args: dict[str, Any] = {"format": format, "quality": quality}
        if document_id is not None:
            args["document_id"] = document_id
        before = None
        if file_path != "":
            try:
                target = _prepare_output_path(file_path, format)
            except (OSError, ValueError) as exc:
                return error("validation_error", str(exc), outcome_unknown=False)
            args["file_path"] = str(target)
            before = _output_file_snapshot(str(target))
        else:
            args["file_path"] = ""
        result = await call("save_document", args, timeout=120)
        if args["file_path"] or (result.get("success") and result.get("file_path")):
            return _verify_output_file(result, before)
        return result

    @mcp.tool()
    async def photoshop_uxp_export_image(
        file_path: str,
        format: str = "jpg",
        quality: int = 10,
        max_size: int = 0,
        trim_transparent: bool = False,
        region: list[float] | None = None,
        document_id: int | None = None,
    ) -> dict:
        """Xuất ảnh JPG/PNG nhanh từ bản sao tài liệu (mặc định JPG) qua UXP và kiểm chứng file đầu ra."""
        try:
            target = _prepare_output_path(file_path, format)
        except (OSError, ValueError) as exc:
            return error("validation_error", str(exc), outcome_unknown=False)
        args: dict[str, Any] = {
            "file_path": str(target),
            "format": format,
            "quality": quality,
            "max_size": max_size,
            "trim_transparent": trim_transparent,
        }
        if region is not None:
            args["region"] = region
        if document_id is not None:
            args["document_id"] = document_id
        before = _output_file_snapshot(str(target))
        result = await call("export_image", args, timeout=120)
        return _verify_output_file(result, before)

    @mcp.tool()
    async def photoshop_uxp_activate_document(
        name: str | None = None,
        document_id: int | None = None,
    ) -> dict:
        """Chuyển tài liệu đang hoạt động theo document_id hoặc tên qua UXP."""
        args: dict[str, Any] = {}
        if document_id is not None:
            args["document_id"] = document_id
        if name is not None:
            args["name"] = name
        return await call("activate_document", args)

    @mcp.tool()
    async def photoshop_uxp_close_document(
        save: bool = False,
        document_id: int | None = None,
    ) -> dict:
        """Đóng tài liệu đang mở (tùy chọn lưu trước) qua UXP."""
        args: dict[str, Any] = {"save": save}
        if document_id is not None:
            args["document_id"] = document_id
        return await call("close_document", args)

    @mcp.tool()
    async def photoshop_uxp_create_text_layer(
        text: str,
        x: float = 100,
        y: float = 100,
        size: float = 24,
        color_r: float = 0,
        color_g: float = 0,
        color_b: float = 0,
        font: str = "",
        name: str = "",
        document_id: int | None = None,
    ) -> dict:
        """Tạo layer chữ mới (toạ độ và cỡ pixel) qua UXP trong một bước Undo."""
        args: dict[str, Any] = {
            "text": text,
            "x": x,
            "y": y,
            "size": size,
            "color_r": color_r,
            "color_g": color_g,
            "color_b": color_b,
        }
        if font:
            args["font"] = font
        if name:
            args["name"] = name
        if document_id is not None:
            args["document_id"] = document_id
        return await call("create_text_layer", args)

    @mcp.tool()
    async def photoshop_uxp_create_solid_color_layer(
        color_r: float = 255,
        color_g: float = 0,
        color_b: float = 0,
        name: str = "Color Fill",
        document_id: int | None = None,
    ) -> dict:
        """Tạo layer tô màu đơn sắc (Solid Color Fill) qua UXP trong một bước Undo."""
        args: dict[str, Any] = {
            "color_r": color_r,
            "color_g": color_g,
            "color_b": color_b,
            "name": name,
        }
        if document_id is not None:
            args["document_id"] = document_id
        return await call("create_solid_color_layer", args)

    @mcp.tool()
    async def photoshop_uxp_create_group(
        name: str = "Group",
        layer_ids: list[int] | None = None,
        document_id: int | None = None,
    ) -> dict:
        """Tạo group mới (tùy chọn gom danh sách layer_ids vào trong) qua UXP."""
        args: dict[str, Any] = {"name": name}
        if layer_ids is not None:
            args["layer_ids"] = layer_ids
        if document_id is not None:
            args["document_id"] = document_id
        return await call("create_group", args)

    @mcp.tool()
    async def photoshop_uxp_update_layer(
        document_id: int,
        layer_id: int,
        name: str | None = None,
        visible: bool | None = None,
        opacity: float | None = None,
        fill_opacity: float | None = None,
        blend_mode: str | None = None,
        clipped: bool | None = None,
        text: str | None = None,
        select: bool | None = None,
    ) -> dict:
        """Cập nhật tên/hiển thị/opacity/fill_opacity/blend_mode/clipped/text/select của layer qua UXP, một bước Undo.
        Cần ID tài liệu và layer đọc từ UXP. Khi timeout không tự gọi lại hoặc chuyển sang COM:
        kiểm tra tài liệu trước vì lệnh có thể đã chạy. Lỗi trong modal được rollback bằng History API.
        """
        args: dict[str, Any] = {"document_id": document_id, "layer_id": layer_id}
        for key, value in (
            ("name", name),
            ("visible", visible),
            ("opacity", opacity),
            ("fill_opacity", fill_opacity),
            ("blend_mode", blend_mode),
            ("clipped", clipped),
            ("text", text),
            ("select", select),
        ):
            if value is not None:
                args[key] = value
        return await call("update_layer", args)

    @mcp.tool()
    async def photoshop_uxp_transform_layer(
        layer_id: int,
        x: float | None = None,
        y: float | None = None,
        dx: float = 0,
        dy: float = 0,
        width: float | None = None,
        height: float | None = None,
        scale_percent: float | None = None,
        rotate: float = 0,
        document_id: int | None = None,
    ) -> dict:
        """Di chuyển/co giãn/xoay layer qua UXP trong một bước Undo."""
        args: dict[str, Any] = {"layer_id": layer_id, "dx": dx, "dy": dy, "rotate": rotate}
        for key, value in (
            ("x", x),
            ("y", y),
            ("width", width),
            ("height", height),
            ("scale_percent", scale_percent),
            ("document_id", document_id),
        ):
            if value is not None:
                args[key] = value
        return await call("transform_layer", args)

    @mcp.tool()
    async def photoshop_uxp_duplicate_layer(
        layer_id: int | None = None,
        new_name: str = "",
        to_document_id: int | None = None,
        document_id: int | None = None,
    ) -> dict:
        """Nhân bản layer (trong cùng tài liệu hoặc sang tài liệu đích) qua UXP."""
        args: dict[str, Any] = {}
        if layer_id is not None:
            args["layer_id"] = layer_id
        if new_name:
            args["new_name"] = new_name
        if to_document_id is not None:
            args["to_document_id"] = to_document_id
        if document_id is not None:
            args["document_id"] = document_id
        return await call("duplicate_layer", args)

    @mcp.tool()
    async def photoshop_uxp_delete_layer(
        layer_id: int,
        document_id: int | None = None,
    ) -> dict:
        """Xoá layer theo ID qua UXP (chặn xoá Background hoặc layer cuối cùng)."""
        args: dict[str, Any] = {"layer_id": layer_id}
        if document_id is not None:
            args["document_id"] = document_id
        return await call("delete_layer", args)

    @mcp.tool()
    async def photoshop_uxp_arrange_layer(
        layer_id: int,
        placement: str,
        target_layer_id: int | None = None,
        document_id: int | None = None,
    ) -> dict:
        """Sắp xếp thứ tự layer (above/below/inside/top/bottom) qua UXP."""
        args: dict[str, Any] = {"layer_id": layer_id, "placement": placement}
        if target_layer_id is not None:
            args["target_layer_id"] = target_layer_id
        if document_id is not None:
            args["document_id"] = document_id
        return await call("arrange_layer", args)

    @mcp.tool()
    async def photoshop_uxp_select(
        mode: str,
        x: float = 0,
        y: float = 0,
        width: float = 0,
        height: float = 0,
        layer_id: int | None = None,
        feather: float = 0,
        combine: str = "replace",
        document_id: int | None = None,
    ) -> dict:
        """Tạo/thay đổi vùng chọn (rect/ellipse/all/none/invert/layer_pixels) qua UXP."""
        args: dict[str, Any] = {
            "mode": mode,
            "x": x,
            "y": y,
            "width": width,
            "height": height,
            "feather": feather,
            "combine": combine,
        }
        if layer_id is not None:
            args["layer_id"] = layer_id
        if document_id is not None:
            args["document_id"] = document_id
        return await call("select", args)

    @mcp.tool()
    async def photoshop_uxp_layer_mask(
        layer_id: int | None = None,
        action: str = "from_selection",
        document_id: int | None = None,
    ) -> dict:
        """Thao tác mặt nạ layer (reveal_all/hide_all/from_selection/delete/apply/to_selection/enable/disable) qua UXP."""
        args: dict[str, Any] = {"action": action}
        if layer_id is not None:
            args["layer_id"] = layer_id
        if document_id is not None:
            args["document_id"] = document_id
        return await call("layer_mask", args)

    @mcp.tool()
    async def photoshop_uxp_undo(
        steps: int = 1,
        redo: bool = False,
        document_id: int | None = None,
    ) -> dict:
        """Hoàn tác (undo) hoặc làm lại (redo) theo số bước lịch sử qua UXP."""
        args: dict[str, Any] = {"steps": steps, "redo": redo}
        if document_id is not None:
            args["document_id"] = document_id
        return await call("undo", args)
