---
type: bugfix
date: 2026-11-23
title: "Photoshop UXP safe file overwrite, outcome_unknown tracking, and COM input path hardening"
files: ["photoshop/server.py"]
tags: [bugfix, memory]
---

# Photoshop UXP safe file overwrite, outcome_unknown tracking, and COM input path hardening

## Tóm tắt
2026-11-23: Fixed premature 0-byte truncation in UXP save_document/export_image, false outcome_unknown=true on UXP read/pre-mutation errors, and missing UNC/device/symlink/reserved-name guards on Photoshop COM file tools.

## File liên quan
- `photoshop/server.py`

## Bài học
- In Photoshop UXP localFileSystem, folder.createFile(name, { overwrite: true }) truncates existing files immediately; call it only right before saveAs after all duplicate/crop/trim steps succeed, and track mutated=false until host/disk state changes. In photoshop/server.py, validate all input/output paths (_check_safe_win_path_str + symlink checks) before COM dispatch.
