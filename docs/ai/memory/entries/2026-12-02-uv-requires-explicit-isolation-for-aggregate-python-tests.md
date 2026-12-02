---
type: bugfix
date: 2026-12-02
title: "uv requires explicit isolation for aggregate Python tests"
files: ["scripts/run_tests.py", "tests/e2e/e2e_scripts.py"]
tags: [bugfix, memory]
---

# uv requires explicit isolation for aggregate Python tests

## Tóm tắt
The E2E fixture found that uv 0.12 could reuse a base interpreter with pinned packages installed. The aggregate runner now passes --isolated alongside --no-project.

## File liên quan
- `scripts/run_tests.py`
- `tests/e2e/e2e_scripts.py`

## Bài học
- When a test promises an isolated Python environment, pass uv run --isolated. --with pins packages and --no-project skips discovery, but neither guarantees a separate sys.prefix.
