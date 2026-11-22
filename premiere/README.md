# Premiere MCP — UXP, Premiere 26+

Python FastMCP stdio server using `core.client.BridgeClient('premiere', validate_fn=validate_premiere_operation)`, authenticated broker default `127.0.0.1:8768`, and official `require('premierepro')` UXP APIs. Installed Premiere 26.0.1 is the target. No CEP dependency.

## Setup (manual plugin load required)

1. From repo root start broker: `python -m core.bridge --app premiere`. Keep it running. Its per-app token is `.runtime/premiere-token.txt`; copy it locally without putting it in chat/logs. Follow root setup scripts if available. Broker token file access is local; panel never stores token on disk.
2. Install **UXP Developer Tool 2.2+** through Creative Cloud Desktop if missing. This implementation does **not** claim to have installed/loaded the plugin programmatically.
3. Premiere → Settings → Plugins → Enable developer mode, restart Premiere.
4. UXP Developer Tool → **Add Plugin** → choose `premiere/uxp-plugin/manifest.json` → **Load**. Panel: Window → UXP Plugins → Premiere MCP. Manifest changes require Unload/Load.
5. Enter broker token in password field, click **Kết nối**. Keep panel/session open until pending results are acknowledged. Token remains only in panel memory; reload requires reentry. Never reload to retry an operation whose outcome is unknown.
6. MCP client command: `uv run "C:/Users/trong/VS Code/adobe-mcp/premiere/server.py"` (PEP723 installs pinned `mcp==1.30.0`). Use absolute path; stdio only. Broker is separate.

Plugin requests only loopback 8768 and full filesystem access for file readback. It does not depend on browser CORS; UXP network permission controls fetch. Do not replace it with a browser web page. Full filesystem permission is required for native import/export/save paths and verification. UI uses plain text rendering and CSS color tokens.

## Tools (18 total)

### Session, Inspection & Project Organization
- `premiere_health`: broker health, plugin connection, busy/unknown state and last receipt.
- `premiere_session_info`: read-only UXP capabilities and active-project presence.
- `premiere_project_info`: project, recursive items (max 10000), actual `getId()` strings, media paths (`null` for synthetic/non-file/sequence clips), sequence GUIDs/tracks/duration.
- `premiere_get_sequence_info(sequence_id?)`: inspect active or specified sequence metadata, tracks, and ordered clips (`clip_index`, timings, `project_item_id`, `enabled`).
- `premiere_import_media(paths, bin_name?)`: absolute existing sources; named root bin reused or created transactionally; new or already-present canonicalized items verified.
- `premiere_create_bin(name, parent_bin_id?)`: create a new project bin at root or under `parent_bin_id`.
- `premiere_create_sequence(name, item_node_ids)`: nonempty media clip IDs from inventory/import; official `createSequenceFromMedia`.
- `premiere_create_empty_sequence(name, preset_path?)`: create an empty sequence by name, optionally from an existing `.sqpreset` file.
- `premiere_save_project(path, overwrite=False)`: Save As to `.prproj` path; saved copy becomes active. Explicit overwrite opt-in for existing file.

### Timeline Editing & Clip Properties
- `premiere_insert_clip(sequence_id, project_item_id, track_type, track_index, time_seconds, companion_track_index?)`: zero-based **existing** destination tracks, ripple insert (`limitShift=true`). Mixed AV requires explicit `companion_track_index`; single-stream clips forbid `companion_track_index`.
- `premiere_overwrite_clip(sequence_id, project_item_id, track_type, track_index, time_seconds, companion_track_index?)`: non-rippling overwrite onto existing zero-based track(s); same stream/track rules as `insert_clip`.
- `premiere_remove_clip(sequence_id, track_type, track_index, clip_index, ripple=False)`: remove clip at `(track_type, track_index, clip_index)` with optional ripple.
- `premiere_move_clip(sequence_id, track_type, track_index, clip_index, new_time_seconds, target_track_index?)`: move clip in time and optionally across tracks on the same media type.
- `premiere_trim_clip(sequence_id, track_type, track_index, clip_index, start_seconds?, end_seconds?, in_point_seconds?, out_point_seconds?)`: adjust timeline start/end and/or source in/out points (requires at least one bound, `end > start`, `out_point > in_point`).
- `premiere_set_clip_properties(sequence_id, track_type, track_index, clip_index, opacity?, position?, scale?, rotation?, volume_db?, enabled?)`: set static (non-keyframed) properties; `position` is normalized `[0.0..1.0]` `PointF`. Video props reject `"audio"` tracks; `volume_db` rejects `"video"` tracks.
- `premiere_undo(steps=1, redo=False)`: capability-gated undo/redo (Premiere Pro 26 UXP returns `unsupported` when no programmatic `project.undo()` API is exposed).

### Export & Visual Feedback
- `premiere_export_frame(output_path, sequence_id?, time_seconds?, width?, height?, overwrite=False)`: export a single frame to `.jpg`/`.jpeg` (recommended default for quick visual checks) or `.png`; `sequence_id=None` targets active sequence and `time_seconds=None` exports at playhead.
- `premiere_export_sequence(sequence_id, output_path, preset_path, verify_media=True, max_wait_seconds=300)`: existing `.epr` preset, new absolute output. Uses `ExportType.IMMEDIATELY` (25.6/26.0.x API) and verifies nonempty output (`verify_media=True` attaches `media_verification`). Default `max_wait_seconds=300` uses synchronous `/call`; values `301..14400` use `/submit` + UXP `/heartbeat` lease extension + `/status` polling (failing closed with `outcome_unknown: true` if lease/wait expires).

All errors use `{success:false,error:{code,message},outcome_unknown?:boolean}`. Requests serialize; expiry uses Unix epoch **seconds**. Received job IDs are never executed twice in a panel session (bounded FIFO cache of 2000 IDs). A result is delivered immediately after execution and retained in memory on failure until authenticated POST acknowledgment (or `unknown_job`/`conflicting_result` reconciliation).

## Verification

- `uv run --script premiere/test_server.py`
- `uv run --with mcp==1.30.0 python -m unittest discover -s premiere/tests -p "test_*.py" -v`
- `node --test premiere/tests/plugin.test.js`
- `uv run --script scripts/mcp_smoke.py --app premiere`

Mocks follow the real official API shapes, and are **not live verification**. Loading through UDT and exercising real Premiere Pro 26.0.1 is a separate manual acceptance step. Read [API notes](API-NOTES.md) for sources, version gates, and limitations.
