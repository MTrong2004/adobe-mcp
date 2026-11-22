---
type: bugfix
date: 2026-11-22
title: "Photoshop 2027 live COM, Pydantic bool coercion & bridge validation parity"
files: ["core/bridge.py", "aftereffects/bridge.py", "aftereffects/validation.py", "photoshop/live_smoke_ps.py"]
tags: [bugfix, memory]
---

# Photoshop 2027 live COM, Pydantic bool coercion & bridge validation parity

## Tóm tắt
Sua FastMCP/Pydantic v2 ep bool sang int/float bang _NumInt/_NumFloat/_NumIntOrFloat (giu int cho smooth), sua Photoshop 2027 COM contentLayer bo qua Nm va BlendMode.COLORBLEND loi o GRAYSCALE/BITMAP, them validate Premiere R2 + fallback token photoshop/bridge-token.txt vao core/bridge.py (giu AE R1-only).

## File liên quan
- `core/bridge.py`
- `aftereffects/bridge.py`
- `aftereffects/validation.py`
- `photoshop/live_smoke_ps.py`

## Bài học
- Pydantic StrictInt|StrictFloat chan bool khi goi MCP stdio ma khong vo schema voi Literal/int; Photoshop AM contentLayer can dat d.activeLayer.name sau executeAction; khoi chay Photoshop.exe binh thuong vi /Automation -Embedding de treo COM 0x80080005; e2e_ps_live va live_smoke_ps nen chay tren phien PS doc lap.
