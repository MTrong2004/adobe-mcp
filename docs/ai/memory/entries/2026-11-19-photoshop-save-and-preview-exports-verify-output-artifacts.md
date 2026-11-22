---
type: decision
date: 2026-11-19
title: "Photoshop save and preview exports verify output artifacts"
files: ["photoshop/server.py", "photoshop/test_server_runtime.py", "photoshop/README.md"]
tags: [decision, memory]
---

# Photoshop save and preview exports verify output artifacts

## Tóm tắt
Photoshop save_document and export_image no longer blindly return success when the requested local output is missing or empty; successful calls return verified and file_size_bytes. Existing output files must also change across the operation. JPEG is the default preview format. COM remains the default backend because this machine has no UXP Developer Tool for live host verification.

## File liên quan
- `photoshop/server.py`
- `photoshop/test_server_runtime.py`
- `photoshop/README.md`

## Quyết định
- Keep COM default until UXP runs the real Photoshop acceptance suite; improve delivery confidence in the current path by post-validating exported files and default previews to JPEG, reserving PNG for explicit transparency needs.

## Bài học
- Host-reported completion is not proof that a deliverable exists: validate the local artifact after the host returns, and compare pre-existing output metadata captured before dispatch; never replay an uncertain host mutation. Keep unverified UXP behind explicit opt-in.
