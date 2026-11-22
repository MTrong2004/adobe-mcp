"""Stdlib-only media verification (ffprobe/ffmpeg) and preview image loader for Adobe MCP."""
from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .bridge import ValidationError, validate_local_absolute_path

DEFAULT_FFPROBE_TIMEOUT = 15.0
DEFAULT_FFMPEG_TIMEOUT = 20.0
DEFAULT_MAX_PREVIEW_BYTES = 4 * 1024 * 1024
# Limited-range (TV) YUV encodes RGB (0,0,0) black at Y=16, so 18.0 catches both full-range and TV-range black exports.
BLACK_LUMA_THRESHOLD = 18.0
SILENT_AUDIO_DB_THRESHOLD = -60.0

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"

_SIGNALSTATS_RE = {
    "yavg": re.compile(r"lavfi\.signalstats\.YAVG=([^\s]+)"),
    "ymin": re.compile(r"lavfi\.signalstats\.YMIN=([^\s]+)"),
    "ymax": re.compile(r"lavfi\.signalstats\.YMAX=([^\s]+)"),
}
_MEAN_VOL_RE = re.compile(r"mean_volume:\s*([^\s]+)\s*dB")
_MAX_VOL_RE = re.compile(r"max_volume:\s*([^\s]+)\s*dB")


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _finite_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value.is_integer() else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            return None
    return None


def _validate_existing_file(path: str, name: str = "path") -> tuple[Path | None, int | None, dict[str, Any] | None]:
    try:
        raw = validate_local_absolute_path(path, name)
    except ValidationError as exc:
        return None, None, {"ok": False, "status": "invalid_path", "error": str(exc)}

    p = Path(raw)
    if p.is_symlink():
        return None, None, {"ok": False, "status": "invalid_path", "error": f"{name} must not be a symlink."}
    if not p.is_file():
        return None, None, {"ok": False, "status": "missing_file", "error": f"{name} does not exist or is not a regular file."}
    try:
        size = p.stat().st_size
    except OSError as exc:
        return None, None, {"ok": False, "status": "probe_error", "error": str(exc)}
    if size <= 0:
        return p, 0, {"ok": False, "status": "empty_file", "file_size_bytes": 0}
    return p, size, None


def _resolve_binary(explicit: str | None, default_name: str) -> str | None:
    if explicit is not None:
        cleaned = explicit.strip()
        return cleaned if cleaned else None
    return shutil.which(default_name)


def _truncate_text(value: str | None, limit: int = 400) -> str:
    if not value:
        return ""
    stripped = value.strip()
    if len(stripped) <= limit:
        return stripped
    return stripped[:limit] + "..."


def _parse_db_token(token: str) -> tuple[float | None, bool]:
    cleaned = token.strip().lower()
    if cleaned in ("-inf", "-inf.", "-infinity"):
        return None, True
    try:
        num = float(cleaned)
    except ValueError:
        return None, False
    if math.isinf(num) and num < 0:
        return None, True
    if math.isfinite(num):
        return num, False
    return None, False


def probe_media(
    path: str,
    *,
    ffprobe_bin: str | None = None,
    timeout: float = DEFAULT_FFPROBE_TIMEOUT,
) -> dict[str, Any]:
    """Inspect a local media file using ffprobe without modifying host success semantics."""
    p, size, err = _validate_existing_file(path, "path")
    if err is not None:
        return err
    assert p is not None and size is not None

    bin_path = _resolve_binary(ffprobe_bin, "ffprobe")
    if not bin_path:
        return {
            "ok": None,
            "status": "skipped_binary_missing",
            "file_size_bytes": size,
            "missing_binary": "ffprobe",
        }

    cmd = [
        bin_path,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(p),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "status": "probe_timeout",
            "file_size_bytes": size,
            "error": f"ffprobe timed out after {timeout}s.",
        }
    except OSError as exc:
        return {
            "ok": False,
            "status": "probe_error",
            "file_size_bytes": size,
            "error": str(exc),
        }

    if proc.returncode != 0:
        detail = _truncate_text(proc.stderr) or f"ffprobe exited with code {proc.returncode}"
        return {
            "ok": False,
            "status": "invalid_media",
            "file_size_bytes": size,
            "error": detail,
        }

    try:
        payload = json.loads(proc.stdout or "")
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "status": "invalid_media",
            "file_size_bytes": size,
            "error": f"Invalid ffprobe JSON output: {exc}",
        }

    if not isinstance(payload, dict):
        return {
            "ok": False,
            "status": "invalid_media",
            "file_size_bytes": size,
            "error": "ffprobe output was not a JSON object.",
        }

    fmt = payload.get("format") if isinstance(payload.get("format"), dict) else {}
    fmt_summary = {
        "format_name": fmt.get("format_name") if isinstance(fmt.get("format_name"), str) else None,
        "duration_seconds": _finite_float(fmt.get("duration")),
        "bit_rate": _finite_int(fmt.get("bit_rate")),
        "nb_streams": _finite_int(fmt.get("nb_streams")),
    }

    video_streams: list[dict[str, Any]] = []
    audio_streams: list[dict[str, Any]] = []
    raw_streams = payload.get("streams") if isinstance(payload.get("streams"), list) else []
    for stream in raw_streams:
        if not isinstance(stream, dict):
            continue
        codec_type = stream.get("codec_type")
        if codec_type == "video":
            video_streams.append(
                {
                    "index": _finite_int(stream.get("index")),
                    "codec_name": stream.get("codec_name") if isinstance(stream.get("codec_name"), str) else None,
                    "width": _finite_int(stream.get("width")),
                    "height": _finite_int(stream.get("height")),
                    "pix_fmt": stream.get("pix_fmt") if isinstance(stream.get("pix_fmt"), str) else None,
                    "avg_frame_rate": stream.get("avg_frame_rate") if isinstance(stream.get("avg_frame_rate"), str) else None,
                    "r_frame_rate": stream.get("r_frame_rate") if isinstance(stream.get("r_frame_rate"), str) else None,
                    "duration_seconds": _finite_float(stream.get("duration")),
                    "nb_frames": _finite_int(stream.get("nb_frames")),
                }
            )
        elif codec_type == "audio":
            audio_streams.append(
                {
                    "index": _finite_int(stream.get("index")),
                    "codec_name": stream.get("codec_name") if isinstance(stream.get("codec_name"), str) else None,
                    "sample_rate": _finite_int(stream.get("sample_rate")),
                    "channels": _finite_int(stream.get("channels")),
                    "channel_layout": stream.get("channel_layout") if isinstance(stream.get("channel_layout"), str) else None,
                    "duration_seconds": _finite_float(stream.get("duration")),
                }
            )

    if not video_streams and not audio_streams:
        return {
            "ok": False,
            "status": "no_streams",
            "file_size_bytes": size,
            "format": fmt_summary,
            "video_streams": [],
            "audio_streams": [],
            "has_video": False,
            "has_audio": False,
        }

    return {
        "ok": True,
        "status": "verified",
        "file_size_bytes": size,
        "format": fmt_summary,
        "video_streams": video_streams,
        "audio_streams": audio_streams,
        "has_video": bool(video_streams),
        "has_audio": bool(audio_streams),
    }


def _sample_timestamps(duration_seconds: float | None) -> list[float]:
    dur = _finite_float(duration_seconds)
    if dur is None or dur <= 0.2:
        return [0.0]
    raw = [0.0, round(dur * 0.5, 3), round(max(0.0, dur - 0.1), 3)]
    deduped: list[float] = []
    for ts in raw:
        if ts not in deduped:
            deduped.append(ts)
    return deduped


def analyze_video_luma(
    path: str,
    duration_seconds: float | None = None,
    *,
    ffmpeg_bin: str | None = None,
    timeout: float = DEFAULT_FFMPEG_TIMEOUT,
) -> dict[str, Any]:
    """Sample up to 3 frames via ffmpeg signalstats to detect near-black video output."""
    p, _size, err = _validate_existing_file(path, "path")
    if err is not None:
        return {"status": err["status"], "error": err.get("error")}
    assert p is not None

    bin_path = _resolve_binary(ffmpeg_bin, "ffmpeg")
    if not bin_path:
        return {"status": "skipped_binary_missing", "missing_binary": "ffmpeg"}

    samples: list[dict[str, Any]] = []
    errors: list[str] = []

    for ts in _sample_timestamps(duration_seconds):
        cmd = [
            bin_path,
            "-v",
            "error",
            "-ss",
            f"{ts:.3f}",
            "-i",
            str(p),
            "-frames:v",
            "1",
            "-vf",
            "signalstats,metadata=print:file=-",
            "-f",
            "null",
            "-",
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                shell=False,
            )
        except subprocess.TimeoutExpired:
            errors.append(f"ffmpeg signalstats timed out at {ts:.3f}s")
            continue
        except OSError as exc:
            return {"status": "error", "samples": [], "likely_black_frames": False, "error": str(exc)}

        if proc.returncode != 0:
            errors.append(_truncate_text(proc.stderr) or f"ffmpeg exited with code {proc.returncode}")
            continue

        output = proc.stdout or proc.stderr or ""
        yavg_match = _SIGNALSTATS_RE["yavg"].search(output)
        yavg = _finite_float(yavg_match.group(1)) if yavg_match else None
        if yavg is None:
            continue
        ymin_match = _SIGNALSTATS_RE["ymin"].search(output)
        ymax_match = _SIGNALSTATS_RE["ymax"].search(output)
        samples.append(
            {
                "timestamp_seconds": ts,
                "yavg": yavg,
                "ymin": _finite_float(ymin_match.group(1)) if ymin_match else None,
                "ymax": _finite_float(ymax_match.group(1)) if ymax_match else None,
            }
        )

    if not samples:
        out: dict[str, Any] = {
            "status": "error" if errors else "no_frames",
            "samples": [],
            "min_yavg": None,
            "max_yavg": None,
            "likely_black_frames": False,
        }
        if errors:
            out["error"] = errors[0]
        return out

    yavgs = [sample["yavg"] for sample in samples]
    min_yavg = min(yavgs)
    max_yavg = max(yavgs)
    return {
        "status": "ok",
        "samples": samples,
        "min_yavg": min_yavg,
        "max_yavg": max_yavg,
        "likely_black_frames": max_yavg <= BLACK_LUMA_THRESHOLD,
    }


def analyze_audio_levels(
    path: str,
    duration_seconds: float | None = None,
    *,
    ffmpeg_bin: str | None = None,
    timeout: float = DEFAULT_FFMPEG_TIMEOUT,
) -> dict[str, Any]:
    """Measure audio mean/max dB levels (first 30s) via ffmpeg volumedetect."""
    p, _size, err = _validate_existing_file(path, "path")
    if err is not None:
        return {"status": err["status"], "error": err.get("error")}
    assert p is not None

    bin_path = _resolve_binary(ffmpeg_bin, "ffmpeg")
    if not bin_path:
        return {"status": "skipped_binary_missing", "missing_binary": "ffmpeg"}

    dur = _finite_float(duration_seconds)
    cap_seconds = 30.0 if dur is None or dur <= 0 else min(30.0, max(1.0, dur))
    cmd = [
        bin_path,
        "-v",
        "info",
        "-t",
        f"{cap_seconds:.3f}",
        "-i",
        str(p),
        "-vn",
        "-af",
        "volumedetect",
        "-f",
        "null",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return {"status": "error", "error": f"ffmpeg volumedetect timed out after {timeout}s."}
    except OSError as exc:
        return {"status": "error", "error": str(exc)}

    combined = (proc.stderr or "") + "\n" + (proc.stdout or "")
    mean_matches = _MEAN_VOL_RE.findall(combined)
    max_matches = _MAX_VOL_RE.findall(combined)

    if not mean_matches and not max_matches:
        if proc.returncode != 0:
            return {
                "status": "error",
                "error": _truncate_text(proc.stderr) or f"ffmpeg exited with code {proc.returncode}",
            }
        return {
            "status": "no_audio_stats",
            "mean_volume_db": None,
            "max_volume_db": None,
            "mean_volume_is_neg_inf": False,
            "max_volume_is_neg_inf": False,
            "likely_silent": False,
        }

    mean_db, mean_neg_inf = _parse_db_token(mean_matches[-1]) if mean_matches else (None, False)
    max_db, max_neg_inf = _parse_db_token(max_matches[-1]) if max_matches else (None, False)

    likely_silent = bool(
        max_neg_inf
        or (max_db is not None and max_db <= SILENT_AUDIO_DB_THRESHOLD)
        or (mean_db is not None and mean_db <= SILENT_AUDIO_DB_THRESHOLD)
    )
    return {
        "status": "ok",
        "mean_volume_db": mean_db,
        "max_volume_db": max_db,
        "mean_volume_is_neg_inf": mean_neg_inf,
        "max_volume_is_neg_inf": max_neg_inf,
        "likely_silent": likely_silent,
    }


def verify_media_file(
    path: str,
    *,
    analyze_signal: bool = True,
    ffprobe_bin: str | None = None,
    ffmpeg_bin: str | None = None,
    probe_timeout: float = DEFAULT_FFPROBE_TIMEOUT,
    signal_timeout: float = DEFAULT_FFMPEG_TIMEOUT,
) -> dict[str, Any]:
    """Run ffprobe container/stream checks plus optional ffmpeg luma/audio signal diagnostics."""
    result = dict(probe_media(path, ffprobe_bin=ffprobe_bin, timeout=probe_timeout))
    warnings: list[str] = []

    if result.get("ok") is True and analyze_signal:
        duration = (result.get("format") or {}).get("duration_seconds")
        if result.get("has_video"):
            vsig = analyze_video_luma(
                path,
                duration_seconds=duration,
                ffmpeg_bin=ffmpeg_bin,
                timeout=signal_timeout,
            )
            result["video_signal"] = vsig
            if vsig.get("likely_black_frames"):
                warnings.append("all_sampled_frames_near_black")
        if result.get("has_audio"):
            asig = analyze_audio_levels(
                path,
                duration_seconds=duration,
                ffmpeg_bin=ffmpeg_bin,
                timeout=signal_timeout,
            )
            result["audio_signal"] = asig
            if asig.get("likely_silent"):
                warnings.append("audio_near_silent")

    result["warnings"] = warnings
    return result


def load_preview_image(
    path: str,
    *,
    max_bytes: int = DEFAULT_MAX_PREVIEW_BYTES,
) -> tuple[bytes, str]:
    """Validate and load a PNG/JPEG preview frame from disk for FastMCP.Image embedding."""
    try:
        raw_path = validate_local_absolute_path(path, "output_path")
    except ValidationError as exc:
        raise ValueError(str(exc)) from exc

    p = Path(raw_path)
    if p.is_symlink():
        raise ValueError("output_path must not be a symlink.")
    if not p.is_file():
        raise ValueError("Preview image file does not exist.")

    size = p.stat().st_size
    if size <= 0:
        raise ValueError("Preview image file is empty.")
    if size > max_bytes:
        raise ValueError(f"Preview image exceeds {max_bytes} byte limit ({size} bytes).")

    ext = p.suffix.lower()
    raw = p.read_bytes()
    if ext == ".png":
        if not raw.startswith(_PNG_MAGIC):
            raise ValueError("File extension is .png but PNG header magic is invalid.")
        return raw, "png"
    if ext in (".jpg", ".jpeg"):
        if not raw.startswith(_JPEG_MAGIC):
            raise ValueError(f"File extension is {ext} but JPEG header magic is invalid.")
        return raw, "jpeg"
    raise ValueError(f"Unsupported preview image extension: {ext or '<none>'}.")
