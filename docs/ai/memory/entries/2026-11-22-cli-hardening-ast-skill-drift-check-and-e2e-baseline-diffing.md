---
type: decision
date: 2026-11-22
title: "CLI hardening, AST skill drift check, and E2E baseline diffing"
files: ["scripts/adobe.py", "scripts/generate_skills.py", "scripts/run_tests.py", "tests/test_ops.py", "tests/test_generate_skills.py", "tests/e2e/run_e2e.py", "tests/test_e2e_baseline.py"]
tags: [decision, memory]
---

# CLI hardening, AST skill drift check, and E2E baseline diffing

## Tóm tắt
Hardened stdlib-only scripts/adobe.py with _ensure_utf8_stdio(), clean JSON output on install-ae-panel and test, and BridgeClient-based call/clear-unknown commands without spawning Photoshop COM; added pure-stdlib ast.walk skill generator scripts/generate_skills.py (110 tools: 51 PS COM + 21 PS UXP + 20 AE + 18 PR) mirrored across .agents/skills/ and .claude/skills/ with check mode hooked into scripts/run_tests.py; added per-test/tier metrics and baseline save/compare regression diffing in tests/e2e/run_e2e.py.

## File liên quan
- `scripts/adobe.py`
- `scripts/generate_skills.py`
- `scripts/run_tests.py`
- `tests/test_ops.py`
- `tests/test_generate_skills.py`
- `tests/e2e/run_e2e.py`
- `tests/test_e2e_baseline.py`

## Quyết định
- Keep scripts/adobe.py and scripts/generate_skills.py pure stdlib (no comtypes/mcp import in AST scanner), preserve manual blocks in generated SKILL.md files and run skill drift checks in scripts/run_tests.py, and fail E2E comparison runs when regressions are detected.
