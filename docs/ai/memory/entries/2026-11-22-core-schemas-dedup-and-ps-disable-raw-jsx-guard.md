---
type: decision
date: 2026-11-22
title: "Core schemas dedup and PS_DISABLE_RAW_JSX guard"
files: ["core/schemas.py", "photoshop/server.py", "photoshop/test_jsx_guard.py", "photoshop/SECURITY.md"]
tags: [decision, memory]
---

# Core schemas dedup and PS_DISABLE_RAW_JSX guard

## Tóm tắt
Deduplicated bool-rejecting Pydantic numeric validators (reject_bool_num, NumInt, NumFloat, NumIntOrFloat) into core/schemas.py with ROOT sys.path insertion and ImportError fallback in photoshop/server.py, and added opt-in PS_DISABLE_RAW_JSX=1 guard to photoshop_execute_jsx with tests in photoshop/test_jsx_guard.py and documentation in photoshop/SECURITY.md.

## File liên quan
- `core/schemas.py`
- `photoshop/server.py`
- `photoshop/test_jsx_guard.py`
- `photoshop/SECURITY.md`

## Quyết định
- Centralize shared numeric validators in core/schemas.py while preserving standalone photoshop/server.py execution from any CWD; enforce PS_DISABLE_RAW_JSX=1 before argument validation or COM dispatch returning structured code=raw_jsx_disabled.
