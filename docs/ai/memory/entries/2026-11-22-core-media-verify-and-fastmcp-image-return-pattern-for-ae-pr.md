---
type: decision
date: 2026-11-22
title: "Core media_verify and FastMCP Image return pattern for AE/Premiere"
files: ["photoshop/server.py"]
tags: [decision, memory]
---

# Core media_verify and FastMCP Image return pattern for AE/Premiere

## Tóm tắt
Added core/media_verify.py (ffprobe + ffmpeg signalstats/volumedetect + preview loader) and wired verify_media/return_image into AE and Premiere MCP servers.

## File liên quan
- `photoshop/server.py`

## Quyết định
- Keep verify_media diagnostic-only (never flip host success=True to False) so mock/E2E tests and offline binaries do not regress; annotate tools returning optional FastMCP.Image as -> Any on mcp==1.30.0 to avoid PydanticSerializationError; use BLACK_LUMA_THRESHOLD=18.0 to catch limited-range yuv420p black (Y=16).
