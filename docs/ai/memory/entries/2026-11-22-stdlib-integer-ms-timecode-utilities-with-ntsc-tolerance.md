---
type: decision
date: 2026-11-22
title: "Stdlib integer-ms timecode utilities with NTSC tolerance"
files: ["core/timecode.py", "core/test_timecode.py"]
tags: [decision, memory]
---

# Stdlib integer-ms timecode utilities with NTSC tolerance

## Tóm tắt
Added stdlib-only core/timecode.py using fractions.Fraction exact rational arithmetic for frames, milliseconds, seconds, and SMPTE timecodes (NDF/DF) with 22 unit tests in core/test_timecode.py.

## File liên quan
- `core/timecode.py`
- `core/test_timecode.py`

## Quyết định
- Compute integer milliseconds via round(frames * fps_den * 1000 / fps_num) and evaluate +-1 frame tolerance (frame_tolerance_ms) for 23.976, 29.97, and 59.94 NTSC rates without third-party dependencies.
