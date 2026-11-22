"""Stdlib-only integer-millisecond timecode utilities and SMPTE conversion helpers."""
from __future__ import annotations

from dataclasses import InitVar, dataclass
from fractions import Fraction
import math
import re
from typing import Literal


class TimecodeError(ValueError):
    """Raised when a timecode, frame rate, or numeric argument is invalid."""


FPS_23_976 = Fraction(24000, 1001)
FPS_24 = Fraction(24, 1)
FPS_25 = Fraction(25, 1)
FPS_29_97 = Fraction(30000, 1001)
FPS_30 = Fraction(30, 1)
FPS_50 = Fraction(50, 1)
FPS_59_94 = Fraction(60000, 1001)
FPS_60 = Fraction(60, 1)

FPS_PRESETS: dict[str, Fraction] = {
    "23.976": FPS_23_976,
    "24": FPS_24,
    "25": FPS_25,
    "29.97": FPS_29_97,
    "30": FPS_30,
    "50": FPS_50,
    "59.94": FPS_59_94,
    "60": FPS_60,
}

DROP_FRAME_SPECS: dict[Fraction, tuple[int, int]] = {
    FPS_29_97: (30, 2),
    FPS_59_94: (60, 4),
}

_NTSC_RATES: tuple[Fraction, ...] = (FPS_23_976, FPS_29_97, FPS_59_94)
_NTSC_NOMINAL: dict[Fraction, int] = {
    FPS_23_976: 24,
    FPS_29_97: 30,
    FPS_59_94: 60,
}
_NTSC_SNAP_TOLERANCE = 1e-4

_FPS_RATIONAL_RE = re.compile(r"([0-9]+)/([0-9]+)", re.ASCII)
_FPS_DECIMAL_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?", re.ASCII)
_TC_RE = re.compile(r"(-?)([0-9]{2,}):([0-9]{2}):([0-9]{2})([:;])([0-9]{2})", re.ASCII)

RoundingMode = Literal["nearest", "floor", "ceil"]
FpsInput = int | float | str | Fraction | tuple[int, int]
SecondsInput = int | float | Fraction


def _validate_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise TimecodeError(f"{name} must be a bool.")
    return value


def _validate_optional_bool(value: object, name: str) -> bool | None:
    if value is not None and type(value) is not bool:
        raise TimecodeError(f"{name} must be a bool or None.")
    return value


def _validate_int(
    value: object,
    name: str,
    *,
    allow_negative: bool = False,
    min_value: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TimecodeError(f"{name} must be an integer.")
    if not allow_negative and value < 0:
        raise TimecodeError(f"{name} must be non-negative.")
    if min_value is not None and value < min_value:
        raise TimecodeError(f"{name} must be >= {min_value}.")
    return value


def _validate_rounding(rounding: object) -> RoundingMode:
    if rounding not in ("nearest", "floor", "ceil"):
        raise TimecodeError(f"rounding must be 'nearest', 'floor', or 'ceil', got {rounding!r}.")
    return rounding  # type: ignore[return-value]


def _to_exact_fraction(value: object, name: str, *, allow_negative: bool = False) -> Fraction:
    if isinstance(value, bool):
        raise TimecodeError(f"{name} must not be a bool.")
    if isinstance(value, Fraction):
        frac = value
    elif isinstance(value, int):
        frac = Fraction(value, 1)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise TimecodeError(f"{name} must be finite.")
        frac = Fraction(0, 1) if value == 0.0 else Fraction(str(value))
    else:
        raise TimecodeError(f"{name} must be an int, float, or Fraction.")
    if not allow_negative and frac < 0:
        raise TimecodeError(f"{name} must be non-negative.")
    return frac


def _apply_rounding(value: Fraction, rounding: RoundingMode) -> int:
    if rounding == "nearest":
        return round(value)
    if rounding == "floor":
        return math.floor(value)
    return math.ceil(value)


def _snap_ntsc_float(value: float) -> Fraction | None:
    for ntsc in _NTSC_RATES:
        if abs(value - float(ntsc)) <= _NTSC_SNAP_TOLERANCE:
            return ntsc
    return None


def parse_fps(fps: FpsInput) -> Fraction:
    """Parse and normalize a frame rate into a positive exact Fraction."""
    if isinstance(fps, bool):
        raise TimecodeError("fps must not be a bool.")
    if isinstance(fps, Fraction):
        if fps <= 0:
            raise TimecodeError("fps must be positive.")
        return fps
    if isinstance(fps, int):
        if fps <= 0:
            raise TimecodeError("fps must be positive.")
        return Fraction(fps, 1)
    if isinstance(fps, float):
        if not math.isfinite(fps) or fps <= 0:
            raise TimecodeError("fps must be a finite positive number.")
        snapped = _snap_ntsc_float(fps)
        return snapped if snapped is not None else Fraction(str(fps))
    if isinstance(fps, tuple):
        if len(fps) != 2:
            raise TimecodeError("fps tuple must have exactly two elements (num, den).")
        num = _validate_int(fps[0], "fps_num", min_value=1)
        den = _validate_int(fps[1], "fps_den", min_value=1)
        return Fraction(num, den)
    if isinstance(fps, str):
        if not fps or not fps.isascii():
            raise TimecodeError("fps string must be non-empty ASCII.")
        if fps in FPS_PRESETS:
            return FPS_PRESETS[fps]
        rational_match = _FPS_RATIONAL_RE.fullmatch(fps)
        if rational_match is not None:
            num = int(rational_match.group(1))
            den = int(rational_match.group(2))
            if num <= 0 or den <= 0:
                raise TimecodeError("fps rational numerator and denominator must be positive.")
            return Fraction(num, den)
        decimal_match = _FPS_DECIMAL_RE.fullmatch(fps)
        if decimal_match is not None:
            float_val = float(fps)
            if not math.isfinite(float_val) or float_val <= 0:
                raise TimecodeError("fps must be a finite positive number.")
            snapped = _snap_ntsc_float(float_val)
            return snapped if snapped is not None else Fraction(fps)
        raise TimecodeError(f"Invalid fps string: {fps!r}.")
    raise TimecodeError(f"Unsupported fps type: {type(fps).__name__}.")


def fps_rational(fps: FpsInput) -> tuple[int, int]:
    """Return the normalized (numerator, denominator) tuple for a frame rate."""
    rate = parse_fps(fps)
    return (rate.numerator, rate.denominator)


def is_drop_frame_supported(fps: FpsInput) -> bool:
    """Return True iff SMPTE drop-frame timecode is defined for fps."""
    return parse_fps(fps) in DROP_FRAME_SPECS


def _smpte_spec(rate: Fraction, drop_frame: bool) -> tuple[int, int]:
    if drop_frame:
        if rate not in DROP_FRAME_SPECS:
            raise TimecodeError(
                f"Drop-frame timecode is only supported for 29.97 (30000/1001) and 59.94 (60000/1001), got {rate}."
            )
        return DROP_FRAME_SPECS[rate]
    if rate.denominator == 1:
        nominal_fps = rate.numerator
    elif rate in _NTSC_NOMINAL:
        nominal_fps = _NTSC_NOMINAL[rate]
    else:
        raise TimecodeError(f"SMPTE timecode is not supported for fractional rate {rate}.")
    if nominal_fps < 1 or nominal_fps > 100:
        raise TimecodeError(f"SMPTE timecode requires nominal fps in 1..100, got {nominal_fps}.")
    return (nominal_fps, 0)


def frames_to_ms(frames: int, fps: FpsInput, *, allow_negative: bool = False) -> int:
    """Convert an integer frame count to exact rounded integer milliseconds."""
    _validate_bool(allow_negative, "allow_negative")
    frame_count = _validate_int(frames, "frames", allow_negative=allow_negative)
    rate = parse_fps(fps)
    return round(Fraction(frame_count * rate.denominator * 1000, rate.numerator))


def ms_to_frames(
    ms: int,
    fps: FpsInput,
    *,
    rounding: RoundingMode = "nearest",
    allow_negative: bool = False,
) -> int:
    """Convert integer milliseconds to an integer frame count using exact rational math."""
    _validate_bool(allow_negative, "allow_negative")
    mode = _validate_rounding(rounding)
    ms_int = _validate_int(ms, "ms", allow_negative=allow_negative)
    rate = parse_fps(fps)
    return _apply_rounding(Fraction(ms_int * rate.numerator, rate.denominator * 1000), mode)


def seconds_to_ms(
    seconds: SecondsInput,
    *,
    rounding: RoundingMode = "nearest",
    allow_negative: bool = False,
) -> int:
    """Convert seconds (int, float, or Fraction) to integer milliseconds."""
    _validate_bool(allow_negative, "allow_negative")
    mode = _validate_rounding(rounding)
    sec_frac = _to_exact_fraction(seconds, "seconds", allow_negative=allow_negative)
    return _apply_rounding(sec_frac * 1000, mode)


def ms_to_seconds(ms: int, *, allow_negative: bool = False) -> float:
    """Convert integer milliseconds to float seconds."""
    _validate_bool(allow_negative, "allow_negative")
    ms_int = _validate_int(ms, "ms", allow_negative=allow_negative)
    if ms_int == 0:
        return 0.0
    return float(Fraction(ms_int, 1000))


def seconds_to_frames(
    seconds: SecondsInput,
    fps: FpsInput,
    *,
    rounding: RoundingMode = "nearest",
    allow_negative: bool = False,
) -> int:
    """Convert seconds (int, float, or Fraction) to an integer frame count."""
    _validate_bool(allow_negative, "allow_negative")
    mode = _validate_rounding(rounding)
    sec_frac = _to_exact_fraction(seconds, "seconds", allow_negative=allow_negative)
    rate = parse_fps(fps)
    return _apply_rounding(sec_frac * rate, mode)


def frames_to_seconds(frames: int, fps: FpsInput, *, allow_negative: bool = False) -> float:
    """Convert an integer frame count to float seconds."""
    _validate_bool(allow_negative, "allow_negative")
    frame_count = _validate_int(frames, "frames", allow_negative=allow_negative)
    rate = parse_fps(fps)
    if frame_count == 0:
        return 0.0
    return float(Fraction(frame_count * rate.denominator, rate.numerator))


def frames_to_timecode(
    frames: int,
    fps: FpsInput,
    *,
    drop_frame: bool = False,
    allow_negative: bool = False,
) -> str:
    """Format an integer frame count as SMPTE NDF (HH:MM:SS:FF) or DF (HH:MM:SS;FF).

    Hours are unbounded non-negative (>= 0, minimum 2 digits) to preserve exact bijection.
    """
    is_df = _validate_bool(drop_frame, "drop_frame")
    _validate_bool(allow_negative, "allow_negative")
    frame_count = _validate_int(frames, "frames", allow_negative=allow_negative)
    rate = parse_fps(fps)
    nominal_fps, drop = _smpte_spec(rate, is_df)

    sign = "-" if frame_count < 0 else ""
    abs_frames = abs(frame_count)

    if drop > 0:
        frames_per_min_ndf = nominal_fps * 60
        frames_per_min_df = frames_per_min_ndf - drop
        frames_per_10min_df = frames_per_min_ndf * 10 - 9 * drop
        d, m = divmod(abs_frames, frames_per_10min_df)
        if m < frames_per_min_ndf:
            added = 9 * drop * d
        else:
            extra_mins = 1 + (m - frames_per_min_ndf) // frames_per_min_df
            added = drop * (9 * d + extra_mins)
        label_index = abs_frames + added
        sep = ";"
    else:
        label_index = abs_frames
        sep = ":"

    ff = label_index % nominal_fps
    total_sec = label_index // nominal_fps
    ss = total_sec % 60
    total_min = total_sec // 60
    mm = total_min % 60
    hh = total_min // 60
    return f"{sign}{hh:02d}:{mm:02d}:{ss:02d}{sep}{ff:02d}"


def _parse_timecode_parts(
    timecode: str,
    fps: FpsInput,
    *,
    drop_frame: bool | None = None,
    allow_negative: bool = False,
) -> tuple[int, bool]:
    expected_df = _validate_optional_bool(drop_frame, "drop_frame")
    _validate_bool(allow_negative, "allow_negative")
    if not isinstance(timecode, str):
        raise TimecodeError("timecode must be a str.")
    match = _TC_RE.fullmatch(timecode)
    if match is None:
        raise TimecodeError(f"Invalid SMPTE timecode format: {timecode!r}.")

    sign_str, hh_s, mm_s, ss_s, sep, ff_s = match.groups()
    if sign_str == "-" and not allow_negative:
        raise TimecodeError("Negative timecode is not allowed when allow_negative=False.")

    is_df_sep = sep == ";"
    if expected_df is not None and expected_df != is_df_sep:
        raise TimecodeError(
            f"Timecode separator {sep!r} conflicts with drop_frame={expected_df}."
        )

    rate = parse_fps(fps)
    nominal_fps, drop = _smpte_spec(rate, is_df_sep)

    hh = int(hh_s)
    mm = int(mm_s)
    ss = int(ss_s)
    ff = int(ff_s)

    if mm >= 60:
        raise TimecodeError(f"Minutes must be < 60, got {mm:02d}.")
    if ss >= 60:
        raise TimecodeError(f"Seconds must be < 60, got {ss:02d}.")
    if ff >= nominal_fps:
        raise TimecodeError(f"Frames must be < {nominal_fps}, got {ff:02d}.")

    if is_df_sep:
        if ss == 0 and (mm % 10) != 0 and ff < drop:
            raise TimecodeError(
                f"Invalid drop-frame label {timecode!r}: frame {ff:02d} is dropped at minute {mm:02d}."
            )
        total_minutes = hh * 60 + mm
        dropped = drop * (total_minutes - total_minutes // 10)
        abs_frames = ((hh * 3600 + mm * 60 + ss) * nominal_fps + ff) - dropped
    else:
        abs_frames = (hh * 3600 + mm * 60 + ss) * nominal_fps + ff

    signed_frames = -abs_frames if sign_str == "-" and abs_frames != 0 else abs_frames
    return (signed_frames, is_df_sep)


def timecode_to_frames(
    timecode: str,
    fps: FpsInput,
    *,
    drop_frame: bool | None = None,
    allow_negative: bool = False,
) -> int:
    """Parse an SMPTE NDF (HH:MM:SS:FF) or DF (HH:MM:SS;FF) string into an integer frame count."""
    frames, _ = _parse_timecode_parts(
        timecode,
        fps,
        drop_frame=drop_frame,
        allow_negative=allow_negative,
    )
    return frames


def ms_to_timecode(
    ms: int,
    fps: FpsInput,
    *,
    drop_frame: bool = False,
    allow_negative: bool = False,
) -> str:
    """Convert integer milliseconds to an SMPTE NDF or DF timecode string."""
    frames = ms_to_frames(ms, fps, allow_negative=allow_negative)
    return frames_to_timecode(
        frames,
        fps,
        drop_frame=drop_frame,
        allow_negative=allow_negative,
    )


def timecode_to_ms(
    timecode: str,
    fps: FpsInput,
    *,
    drop_frame: bool | None = None,
    allow_negative: bool = False,
) -> int:
    """Convert an SMPTE NDF or DF timecode string to exact rounded integer milliseconds."""
    frames = timecode_to_frames(
        timecode,
        fps,
        drop_frame=drop_frame,
        allow_negative=allow_negative,
    )
    return frames_to_ms(frames, fps, allow_negative=allow_negative)


def frame_tolerance_ms(fps: FpsInput, tolerance_frames: int = 1) -> int:
    """Return the integer-ms tolerance window ceil(tolerance_frames * fps_den * 1000 / fps_num)."""
    tol = _validate_int(tolerance_frames, "tolerance_frames", allow_negative=False)
    rate = parse_fps(fps)
    return math.ceil(Fraction(tol * rate.denominator * 1000, rate.numerator))


def frames_within_tolerance(
    a_frames: int,
    b_frames: int,
    tolerance_frames: int = 1,
    *,
    allow_negative: bool = False,
) -> bool:
    """Return True if two integer frame counts differ by at most tolerance_frames."""
    _validate_bool(allow_negative, "allow_negative")
    a_val = _validate_int(a_frames, "a_frames", allow_negative=allow_negative)
    b_val = _validate_int(b_frames, "b_frames", allow_negative=allow_negative)
    tol = _validate_int(tolerance_frames, "tolerance_frames", allow_negative=False)
    return abs(a_val - b_val) <= tol


def ms_within_tolerance(
    a_ms: int,
    b_ms: int,
    fps: FpsInput,
    tolerance_frames: int = 1,
    *,
    allow_negative: bool = False,
) -> bool:
    """Return True if two integer-ms timestamps are within ±tolerance_frames at fps."""
    _validate_bool(allow_negative, "allow_negative")
    a_val = _validate_int(a_ms, "a_ms", allow_negative=allow_negative)
    b_val = _validate_int(b_ms, "b_ms", allow_negative=allow_negative)
    tol_ms = frame_tolerance_ms(fps, tolerance_frames)
    return abs(a_val - b_val) <= tol_ms


def seconds_within_tolerance(
    a_seconds: SecondsInput,
    b_seconds: SecondsInput,
    fps: FpsInput,
    tolerance_frames: int = 1,
    *,
    allow_negative: bool = False,
) -> bool:
    """Return True if two second timestamps are within ±tolerance_frames (in ms) at fps."""
    _validate_bool(allow_negative, "allow_negative")
    a_ms = seconds_to_ms(a_seconds, allow_negative=allow_negative)
    b_ms = seconds_to_ms(b_seconds, allow_negative=allow_negative)
    tol_ms = frame_tolerance_ms(fps, tolerance_frames)
    return abs(a_ms - b_ms) <= tol_ms


def timecodes_within_tolerance(
    a_tc: str,
    b_tc: str,
    fps: FpsInput,
    tolerance_frames: int = 1,
    *,
    drop_frame: bool | None = None,
    allow_negative: bool = False,
) -> bool:
    """Return True if two SMPTE timecode strings differ by at most tolerance_frames."""
    _validate_bool(allow_negative, "allow_negative")
    tol = _validate_int(tolerance_frames, "tolerance_frames", allow_negative=False)
    a_frames = timecode_to_frames(
        a_tc,
        fps,
        drop_frame=drop_frame,
        allow_negative=allow_negative,
    )
    b_frames = timecode_to_frames(
        b_tc,
        fps,
        drop_frame=drop_frame,
        allow_negative=allow_negative,
    )
    return abs(a_frames - b_frames) <= tol


@dataclass(frozen=True, slots=True)
class Timecode:
    """Immutable value object wrapping an integer frame count, normalized Fraction fps, and DF flag."""

    frames: int
    fps: Fraction
    drop_frame: bool = False
    allow_negative: InitVar[bool] = False

    def __post_init__(self, allow_negative: bool) -> None:
        is_neg_allowed = _validate_bool(allow_negative, "allow_negative")
        frame_count = _validate_int(self.frames, "frames", allow_negative=is_neg_allowed)
        rate = parse_fps(self.fps)
        is_df = _validate_bool(self.drop_frame, "drop_frame")
        if is_df and rate not in DROP_FRAME_SPECS:
            raise TimecodeError(
                f"Drop-frame timecode is only supported for 29.97 (30000/1001) and 59.94 (60000/1001), got {rate}."
            )
        object.__setattr__(self, "frames", frame_count)
        object.__setattr__(self, "fps", rate)
        object.__setattr__(self, "drop_frame", is_df)

    @classmethod
    def from_ms(
        cls,
        ms: int,
        fps: FpsInput,
        *,
        drop_frame: bool = False,
        rounding: RoundingMode = "nearest",
        allow_negative: bool = False,
    ) -> Timecode:
        """Construct a Timecode from integer milliseconds."""
        _validate_bool(allow_negative, "allow_negative")
        frames = ms_to_frames(ms, fps, rounding=rounding, allow_negative=allow_negative)
        return cls(frames, parse_fps(fps), drop_frame=drop_frame, allow_negative=allow_negative)

    @classmethod
    def from_seconds(
        cls,
        seconds: SecondsInput,
        fps: FpsInput,
        *,
        drop_frame: bool = False,
        rounding: RoundingMode = "nearest",
        allow_negative: bool = False,
    ) -> Timecode:
        """Construct a Timecode from seconds (int, float, or Fraction)."""
        _validate_bool(allow_negative, "allow_negative")
        frames = seconds_to_frames(seconds, fps, rounding=rounding, allow_negative=allow_negative)
        return cls(frames, parse_fps(fps), drop_frame=drop_frame, allow_negative=allow_negative)

    @classmethod
    def parse(
        cls,
        timecode: str,
        fps: FpsInput,
        *,
        drop_frame: bool | None = None,
        allow_negative: bool = False,
    ) -> Timecode:
        """Parse an SMPTE NDF/DF string into a Timecode instance."""
        _validate_bool(allow_negative, "allow_negative")
        frames, is_df = _parse_timecode_parts(
            timecode,
            fps,
            drop_frame=drop_frame,
            allow_negative=allow_negative,
        )
        return cls(frames, parse_fps(fps), drop_frame=is_df, allow_negative=allow_negative)

    def to_ms(self) -> int:
        """Return exact rounded integer milliseconds."""
        return frames_to_ms(self.frames, self.fps, allow_negative=(self.frames < 0))

    def to_seconds(self) -> float:
        """Return exact duration in float seconds."""
        return frames_to_seconds(self.frames, self.fps, allow_negative=(self.frames < 0))

    def to_string(self) -> str:
        """Format as SMPTE NDF (HH:MM:SS:FF) or DF (HH:MM:SS;FF)."""
        return frames_to_timecode(
            self.frames,
            self.fps,
            drop_frame=self.drop_frame,
            allow_negative=(self.frames < 0),
        )

    def within_tolerance(self, other: Timecode | str, tolerance_frames: int = 1) -> bool:
        """Return True if other is within ±tolerance_frames of self."""
        tol = _validate_int(tolerance_frames, "tolerance_frames", allow_negative=False)
        if isinstance(other, str):
            other_frames = timecode_to_frames(
                other,
                self.fps,
                allow_negative=True,
            )
            return abs(self.frames - other_frames) <= tol
        if isinstance(other, Timecode):
            if self.fps == other.fps:
                return abs(self.frames - other.frames) <= tol
            return abs(self.to_ms() - other.to_ms()) <= frame_tolerance_ms(self.fps, tol)
        raise TimecodeError(f"other must be a Timecode or str, got {type(other).__name__}.")

    def __str__(self) -> str:
        return self.to_string()


__all__ = [
    "DROP_FRAME_SPECS",
    "FPS_23_976",
    "FPS_24",
    "FPS_25",
    "FPS_29_97",
    "FPS_30",
    "FPS_50",
    "FPS_59_94",
    "FPS_60",
    "FPS_PRESETS",
    "FpsInput",
    "RoundingMode",
    "SecondsInput",
    "Timecode",
    "TimecodeError",
    "fps_rational",
    "frame_tolerance_ms",
    "frames_to_ms",
    "frames_to_seconds",
    "frames_to_timecode",
    "frames_within_tolerance",
    "is_drop_frame_supported",
    "ms_to_frames",
    "ms_to_seconds",
    "ms_to_timecode",
    "ms_within_tolerance",
    "parse_fps",
    "seconds_to_frames",
    "seconds_to_ms",
    "seconds_within_tolerance",
    "timecode_to_frames",
    "timecode_to_ms",
    "timecodes_within_tolerance",
]
