---
type: decision
date: 2026-11-22
title: "Core bridge locking, sanitized audit log, and long-render lease"
files: ["core/bridge.py", "core/client.py", "core/test_bridge.py", "core/test_client.py", "aftereffects/server.py", "aftereffects/cep/client.js", "premiere/server.py", "premiere/uxp-plugin/client.js", "tests/e2e/e2e_core.py"]
tags: [decision, memory]
---

# Core bridge locking, sanitized audit log, and long-render lease

## Tóm tắt
Hardened core/bridge.py with Windows 2-offset msvcrt.locking on .runtime/<app>-state.lock (offset 0 state I/O, offset 1 exclusive BridgeServer/Broker.clear_unknown owner lock) using deadline = time.monotonic() + timeout, unique NamedTemporaryFile + os.fsync + _replace_with_retry (aligned in tests/e2e/e2e_core.py), bounded rotating .runtime/<app>-audit.jsonl (7 whitelisted keys, MAX_AUDIT_BYTES=1048576, MAX_AUDIT_BACKUPS=2, omitting Authorization headers, bearer tokens, and raw args/result payloads), and >300s long-render /submit, /heartbeat, and /status lease polling (MAX_LONG_LEASE=14400.0) across core, AE, and Premiere.

## File liên quan
- `core/bridge.py`
- `core/client.py`
- `core/test_bridge.py`
- `core/test_client.py`
- `aftereffects/server.py`
- `aftereffects/cep/client.js`
- `premiere/server.py`
- `premiere/uxp-plugin/client.js`
- `tests/e2e/e2e_core.py`

## Quyết định
- Preserve MAX_TIMEOUT=300 for sync /call and default timeout=300 tool parity; route >300s renders via BridgeClient.call_long with bounded heartbeat/status polling; keep AE blocking q.render() and Premiere ExportType.IMMEDIATELY for 26.0.x; maintain fail-closed outcome_unknown on lease expiration or disconnect.
