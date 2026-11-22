# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "mcp==1.30.0",
#     "comtypes==1.5.0",
# ]
# [tool.uv]
# exclude-newer = "2026-11-15T00:00:00Z"
# ///
"""Live isolated COM & MCP verification suite against Adobe Photoshop 2027.

Safety invariants:
- Snapshots pre-existing open documents and Photoshop preferences at startup.
- Never modifies or closes pre-existing user documents.
- Creates/opens/modifies ONLY isolated scratch documents inside a TemporaryDirectory.
- Closes every scratch document in `try/finally` with SaveOptions.DONOTSAVECHANGES.
- Asserts pre-existing docs/prefs are untouched and 0 scratch docs remain at teardown.

Run: uv run --script photoshop/live_smoke_ps.py
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
import struct
import sys
import tempfile
import time
from typing import Any, Callable, Coroutine
import zlib

os.environ["PS_UXP_ENABLED"] = "0"

PS_DIR = Path(__file__).resolve().parent
if str(PS_DIR) not in sys.path:
    sys.path.insert(0, str(PS_DIR))

import server  # noqa: E402


EXPECTED_51_TOOLS = {
    "photoshop_get_session_info",
    "photoshop_get_active_document_info",
    "photoshop_get_selection_info",
    "photoshop_create_document",
    "photoshop_open_document",
    "photoshop_save_document",
    "photoshop_360_shadow_lift_preview",
    "photoshop_export_image",
    "photoshop_activate_document",
    "photoshop_close_document",
    "photoshop_create_text_layer",
    "photoshop_create_solid_color_layer",
    "photoshop_place_image",
    "photoshop_create_group",
    "photoshop_update_layer",
    "photoshop_transform_layer",
    "photoshop_distort_layer",
    "photoshop_composite_object",
    "photoshop_subject_masks",
    "photoshop_duplicate_layer",
    "photoshop_delete_layer",
    "photoshop_arrange_layer",
    "photoshop_select",
    "photoshop_layer_mask",
    "photoshop_undo",
    "photoshop_execute_jsx",
    "photoshop_create_adjustment_layer",
    "photoshop_resize_image",
    "photoshop_resize_canvas",
    "photoshop_crop_document",
    "photoshop_trim_document",
    "photoshop_flip_rotate",
    "photoshop_list_fonts",
    "photoshop_update_text_layer",
    "photoshop_convert_to_smart_object",
    "photoshop_replace_smart_object",
    "photoshop_rasterize_layer",
    "photoshop_merge_layers",
    "photoshop_apply_filter",
    "photoshop_sample_color",
    "photoshop_get_histogram",
    "photoshop_get_history",
    "photoshop_get_layer_details",
    "photoshop_modify_selection",
    "photoshop_select_subject",
    "photoshop_fill_selection",
    "photoshop_set_layer_style",
    "photoshop_create_shape_layer",
    "photoshop_align_layers",
    "photoshop_manage_guides",
    "photoshop_export_layer",
}


def _write_solid_png(path: Path, width: int, height: int, rgba: tuple[int, int, int, int]) -> None:
    raw_row = b"\x00" + bytes(rgba) * width
    raw = raw_row * height

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(raw, level=6)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b""))


def _assert_webp_magic(path: Path) -> None:
    data = path.read_bytes()
    assert len(data) >= 16, f"WebP file too small: {path}"
    assert data[:4] == b"RIFF" and data[8:12] == b"WEBP", f"Invalid WebP magic bytes in {path}: {data[:12]!r}"


def _assert_ok(res: Any, label: str = "") -> dict[str, Any]:
    if isinstance(res, list):
        assert len(res) == 2 and isinstance(res[0], dict), f"{label}: unexpected list payload {res!r}"
        d = res[0]
    else:
        assert isinstance(res, dict), f"{label}: unexpected response {res!r}"
        d = res
    assert d.get("success") is True, f"{label}: expected success=True, got {d!r}"
    return d


def _assert_fail(res: Any, label: str = "") -> dict[str, Any]:
    assert isinstance(res, dict), f"{label}: expected error dict, got {res!r}"
    assert res.get("success") is False, f"{label}: expected success=False, got {res!r}"
    return res


@dataclass
class ScratchTracker:
    run_id: str
    tmp_root: Path
    pre_ids: set[int] = field(default_factory=set)
    pre_names: set[str] = field(default_factory=set)
    scratch_ids: set[int] = field(default_factory=set)
    scratch_names: set[str] = field(default_factory=set)

    def doc_name(self, tag: str) -> str:
        name = f"mcp_live_smoke_{self.run_id}_{tag}"
        self.scratch_names.add(name)
        return name

    def track_doc_id(self, doc_id: int | None, name: str | None = None) -> None:
        if doc_id is not None and doc_id not in self.pre_ids:
            self.scratch_ids.add(int(doc_id))
        if name:
            self.scratch_names.add(name)


async def _raw_jsx(body: str, args: dict[str, Any] | None = None, timeout: float = 60.0) -> Any:
    code = (
        server.LIB
        + "\n__mcpRun("
        + json.dumps("live_smoke_probe")
        + ","
        + json.dumps(args or {})
        + ",function(ARGS){\n"
        + body
        + "\n},false);"
    )
    raw = await server.ps.run(code, timeout)
    parsed = json.loads(raw)
    if not parsed.get("success"):
        raise RuntimeError(f"Probe JSX failed: {parsed}")
    return parsed.get("result")


async def _snapshot_state() -> dict[str, Any]:
    return await _raw_jsx(r"""
var docs = [], i;
for (i = 0; i < app.documents.length; i++) {
  var doc = app.documents[i];
  var id = null, p = null;
  try { id = doc.id; } catch (_) {}
  try { p = doc.fullName.fsName; } catch (_) {}
  docs.push({ id: id, name: String(doc.name), path: p, saved: !!doc.saved });
}
var active = null;
if (app.documents.length) {
  var aid = null;
  try { aid = app.activeDocument.id; } catch (_) {}
  active = { id: aid, name: String(app.activeDocument.name) };
}
var bg = [0, 0, 0];
try {
  bg = [
    Math.round(app.backgroundColor.rgb.red * 100) / 100,
    Math.round(app.backgroundColor.rgb.green * 100) / 100,
    Math.round(app.backgroundColor.rgb.blue * 100) / 100
  ];
} catch (_) {}
return {
  docs: docs,
  active: active,
  prefs: {
    ruler_units: String(app.preferences.rulerUnits),
    type_units: String(app.preferences.typeUnits),
    display_dialogs: String(app.displayDialogs),
    bg_rgb: bg
  }
};
""")


async def _cleanup_scratch_docs(tracker: ScratchTracker, pre_snapshot: dict[str, Any]) -> None:
    if server.ps._unknown and server.ps._pending is not None:
        try:
            await asyncio.wrap_future(server.ps._pending)
        except Exception:
            pass
        server.ps._unknown = False
    pre_active = pre_snapshot.get("active")
    await _raw_jsx(r"""
var prefix = "mcp_live_smoke_" + ARGS.run_id + "_";
var tmpLower = String(ARGS.tmp_root).toLowerCase();
var preIds = {}, preNames = {}, scratchIds = {}, scratchNames = {}, i;
for (i = 0; i < ARGS.pre_ids.length; i++) preIds[ARGS.pre_ids[i]] = 1;
for (i = 0; i < ARGS.pre_names.length; i++) preNames[ARGS.pre_names[i]] = 1;
for (i = 0; i < ARGS.scratch_ids.length; i++) scratchIds[ARGS.scratch_ids[i]] = 1;
for (i = 0; i < ARGS.scratch_names.length; i++) scratchNames[ARGS.scratch_names[i]] = 1;
for (i = app.documents.length - 1; i >= 0; i--) {
  var d = app.documents[i];
  var id = null, p = null, nm = String(d.name);
  try { id = d.id; } catch (_) {}
  try { p = d.fullName.fsName; } catch (_) {}
  if (id !== null && preIds[id]) continue;
  if (id === null && preNames[nm]) continue;
  var isScratch = false;
  if (id !== null && scratchIds[id]) isScratch = true;
  else if (scratchNames[nm]) isScratch = true;
  else if (nm.indexOf(prefix) === 0) isScratch = true;
  else if (p && String(p).toLowerCase().indexOf(tmpLower) === 0) isScratch = true;
  if (isScratch) {
    try { d.close(SaveOptions.DONOTSAVECHANGES); } catch (_) {}
  }
}
if (ARGS.pre_active && app.documents.length) {
  var target = null;
  for (i = 0; i < app.documents.length; i++) {
    var cd = app.documents[i], cid = null;
    try { cid = cd.id; } catch (_) {}
    if (ARGS.pre_active.id !== null && cid === ARGS.pre_active.id) { target = cd; break; }
    if (!target && String(cd.name) === ARGS.pre_active.name) target = cd;
  }
  if (target) {
    try { app.activeDocument = target; } catch (_) {}
  }
}
""", {
        "run_id": tracker.run_id,
        "tmp_root": str(tracker.tmp_root),
        "pre_ids": sorted(tracker.pre_ids),
        "pre_names": sorted(tracker.pre_names),
        "scratch_ids": sorted(tracker.scratch_ids),
        "scratch_names": sorted(tracker.scratch_names),
        "pre_active": pre_active,
    })


async def _create_scratch_doc(
    tracker: ScratchTracker,
    tag: str,
    width: int = 400,
    height: int = 400,
    mode: str = "rgb",
    resolution: float = 72,
    fill: str = "white",
) -> str:
    name = tracker.doc_name(tag)
    res = _assert_ok(
        await server.photoshop_create_document(width=width, height=height, name=name, mode=mode, resolution=resolution, fill=fill),
        f"create {name}",
    )
    info = await _raw_jsx(r"var d = __doc(); var id = null; try { id = d.id; } catch (_) {} return { id: id, name: d.name };")
    tracker.track_doc_id(info.get("id"), info.get("name"))
    return res["document"]["name"]


async def _paint_rect_layer(name: str, left: int, top: int, right: int, bottom: int, r: int, g: int, b: int) -> None:
    await _raw_jsx(r"""
var d = __doc();
var l = d.artLayers.add();
l.name = ARGS.name;
d.selection.select([[ARGS.l, ARGS.t], [ARGS.r, ARGS.t], [ARGS.r, ARGS.b], [ARGS.l, ARGS.b]], SelectionType.REPLACE, 0, false);
d.selection.fill(__rgb(ARGS.cr, ARGS.cg, ARGS.cb));
d.selection.deselect();
""", {"name": name, "l": left, "t": top, "r": right, "b": bottom, "cr": r, "cg": g, "cb": b})


async def scenario_g0(tracker: ScratchTracker, tmp_root: Path, log_fn: Callable[[str], None]) -> None:
    sess = _assert_ok(await server.photoshop_get_session_info(), "G0 session")
    assert sess["is_running"] is True
    assert str(sess["version"]).startswith("28."), f"Expected PS 28.x, got {sess['version']}"
    log_fn(f"PS version={sess['version']} build={sess.get('build')}")

    r1 = _assert_ok(await server.photoshop_execute_jsx("// return 1;\n2 + 3"), "G0 expr")
    assert r1["result"] == 5, r1
    r2 = _assert_ok(await server.photoshop_execute_jsx("return 6 * 7;"), "G0 top return")
    assert r2["result"] == 42, r2


async def scenario_g1(tracker: ScratchTracker, tmp_root: Path, log_fn: Callable[[str], None]) -> None:
    doc_a = await _create_scratch_doc(tracker, "g1_a", 400, 400, "rgb", 72, "white")
    doc_b = await _create_scratch_doc(tracker, "g1_b", 400, 400, "rgb", 72, "white")
    _assert_ok(await server.photoshop_activate_document(doc_a), "activate doc_a")
    await _paint_rect_layer("BoxA", 50, 50, 150, 150, 220, 40, 40)
    await _paint_rect_layer("BoxB", 180, 180, 280, 280, 40, 120, 220)
    _assert_ok(await server.photoshop_create_group("Grp1", ["BoxB"]), "create Grp1")

    sel_empty = _assert_ok(await server.photoshop_get_selection_info(), "empty selection info")
    assert sel_empty["has_selection"] is False, sel_empty
    _assert_fail(await server.photoshop_select("invert"), "invert empty selection")

    _assert_ok(await server.photoshop_select("rect", 10, 10, 30, 30), "rect sel")
    sel_comb = _assert_ok(
        await server.photoshop_select("layer_pixels", layer="BoxA", combine="add", feather=2),
        "layer_pixels add+feather",
    )
    assert sel_comb["has_selection"] is True
    assert sel_comb["bounds"]["left"] <= 10 and sel_comb["bounds"]["right"] >= 150, sel_comb
    ch_count = await _raw_jsx("return __doc().channels.length;")
    assert ch_count == 3, f"Temp alpha channel leaked: channels={ch_count}"
    _assert_ok(await server.photoshop_select("none"), "deselect")

    upd = _assert_ok(await server.photoshop_update_layer("BoxA", blend_mode="color"), "blend color")
    assert upd["layer"]["blend_mode"] == "colorblend", upd
    _assert_fail(await server.photoshop_update_layer("Grp1", clipped=True), "group clipped rejected")
    _assert_fail(await server.photoshop_update_layer("Grp1", fill_opacity=50), "group fill_opacity rejected")
    grp_pt = _assert_ok(await server.photoshop_update_layer("Grp1", blend_mode="pass_through"), "group pass_through")
    assert grp_pt["layer"]["blend_mode"] == "passthrough", grp_pt

    _assert_fail(await server.photoshop_arrange_layer("BoxA", "below", "Background"), "below Background rejected")
    _assert_ok(await server.photoshop_arrange_layer("BoxA", "bottom"), "arrange bottom")
    _assert_ok(await server.photoshop_duplicate_layer("BoxA", new_name="BoxA_Copy", to_document=doc_b), "dup cross doc")
    _assert_fail(await server.photoshop_delete_layer(""), "delete empty rejected")
    log_fn("G1 M2a layer/selection/arrange checks OK")


async def scenario_g2(tracker: ScratchTracker, tmp_root: Path, log_fn: Callable[[str], None]) -> None:
    await _create_scratch_doc(tracker, "g2_rgb", 200, 200, "rgb", 72, "transparent")
    await _paint_rect_layer("Patch", 50, 50, 120, 120, 200, 20, 20)

    _assert_fail(await server.photoshop_save_document("", format="psd"), "unsaved save rejected")
    psd_out = tmp_root / "sub" / "copy.PNG"
    saved = _assert_ok(await server.photoshop_save_document(str(psd_out), format="psd"), "save psd")
    assert saved["verified"] is True and saved["file_path"].endswith(".psd"), saved
    saved_inplace = _assert_ok(await server.photoshop_save_document("", format="psd"), "save inplace")
    assert saved_inplace["verified"] is True

    # Verify JPG export flattens onto white even if app.backgroundColor is non-white, and restores it
    prev_bg = await _raw_jsx("var c=app.backgroundColor.rgb; return [c.red, c.green, c.blue];")
    await _raw_jsx("app.backgroundColor = __rgb(10, 240, 20);")
    try:
        jpg_out = tmp_root / "nested" / "out.PNG"
        exp = _assert_ok(await server.photoshop_export_image(str(jpg_out), format="jpg"), "export jpg")
        assert exp["verified"] is True and exp["file_path"].endswith(".jpg") and exp["file_size_bytes"] > 0
        bg_after = await _raw_jsx("var c=app.backgroundColor.rgb; return [Math.round(c.red),Math.round(c.green),Math.round(c.blue)];")
        assert bg_after == [10, 240, 20], f"app.backgroundColor mutated: {bg_after}"
        opened = _assert_ok(await server.photoshop_open_document(exp["file_path"]), "open exported jpg")
        tracker.track_doc_id(None, opened["document"]["name"])
        corner = _assert_ok(await server.photoshop_sample_color(x=5, y=5), "sample jpg corner")
        assert corner["rgb"]["red"] >= 252 and corner["rgb"]["green"] >= 252 and corner["rgb"]["blue"] >= 252, corner
        _assert_ok(await server.photoshop_close_document(save=False), "close opened jpg")
    finally:
        await _raw_jsx("app.backgroundColor = __rgb(ARGS.r, ARGS.g, ARGS.b);", {"r": prev_bg[0], "g": prev_bg[1], "b": prev_bg[2]})

    # BITMAP and CMYK export
    bmp_name = tracker.doc_name("g2_bmp")
    await _raw_jsx(r"""
var d = app.documents.add(UnitValue(100, "px"), UnitValue(100, "px"), 72, ARGS.name, NewDocumentMode.BITMAP, DocumentFill.WHITE);
""", {"name": bmp_name})
    bmp_info = await _raw_jsx("return { id: __doc().id, name: __doc().name };")
    tracker.track_doc_id(bmp_info["id"], bmp_info["name"])
    _assert_ok(await server.photoshop_export_image(str(tmp_root / "bmp.jpg"), format="jpg"), "export bitmap jpg")
    _assert_ok(await server.photoshop_export_image(str(tmp_root / "bmp.png"), format="png"), "export bitmap png")

    await _create_scratch_doc(tracker, "g2_cmyk", 100, 100, "cmyk", 72, "white")
    await _paint_rect_layer("CyanBox", 10, 10, 60, 60, 0, 180, 220)
    _assert_ok(await server.photoshop_export_image(str(tmp_root / "cmyk.jpg"), format="jpg"), "export cmyk jpg")
    _assert_ok(await server.photoshop_export_image(str(tmp_root / "cmyk.png"), format="png"), "export cmyk png")
    log_fn("G2 save/export/color-mode checks OK")


async def scenario_g3(tracker: ScratchTracker, tmp_root: Path, log_fn: Callable[[str], None]) -> None:
    await _create_scratch_doc(tracker, "g3_rgb", 600, 400, "rgb", 72, "transparent")
    # Paint dark high-contrast shapes on transparent canvas so EmptyBox [450,250,580,380] has truly 0 pixels
    await _paint_rect_layer("Backdrop", 0, 0, 420, 400, 245, 245, 245)
    await _paint_rect_layer("SubjA", 40, 40, 240, 260, 15, 25, 45)
    await _paint_rect_layer("SubjB", 180, 120, 380, 340, 180, 30, 30)
    res = await server.photoshop_subject_masks(
        [
            {"name": "ObjA", "rect": [20, 20, 260, 280], "z": 1},
            {"name": "ObjB", "rect": [160, 100, 400, 360], "z": 2},
            {"name": "OutBox", "rect": [700, 250, 800, 380], "z": 3},
        ],
        preview=True,
    )
    assert isinstance(res, list) and len(res) == 2, f"Expected preview Image list, got {res!r}"
    meta = _assert_ok(res, "subject_masks rgb")
    assert len(meta["masks"]) >= 1, meta
    assert len(meta["errors"]) >= 1, f"Expected EmptyBox error in errors: {meta}"
    ch_count = await _raw_jsx("return __doc().channels.length;")
    assert ch_count == 3, f"Temp channel leaked after subject_masks: {ch_count}"

    comp_rgb = await server.photoshop_composite_object("SubjA", x=300, y=200, width=100, preview=True)
    assert isinstance(comp_rgb, list), comp_rgb
    _assert_ok(comp_rgb, "composite_object rgb")
    _assert_fail(await server.photoshop_composite_object("SubjA", x=5000, y=200, preview=False), "off-canvas composite rejected")

    await _create_scratch_doc(tracker, "g3_cmyk", 300, 300, "cmyk", 72, "white")
    await _paint_rect_layer("CmykObj", 40, 40, 200, 220, 20, 20, 20)
    sm_cmyk = _assert_ok(
        await server.photoshop_subject_masks([{"name": "CmykMask", "rect": [20, 20, 240, 250]}], preview=False),
        "subject_masks cmyk",
    )
    assert len(sm_cmyk["masks"]) == 1, sm_cmyk
    comp_cmyk = _assert_ok(await server.photoshop_composite_object("CmykObj", x=150, y=150, preview=False), "composite cmyk")
    assert len(comp_cmyk.get("ground_rgb", [])) == 3
    log_fn("G3 subject_masks & composite_object (RGB + CMYK) OK")


async def scenario_g4(tracker: ScratchTracker, tmp_root: Path, log_fn: Callable[[str], None]) -> None:
    await _create_scratch_doc(tracker, "g4_adj", 300, 300, "rgb", 72, "white")
    await _paint_rect_layer("Base", 20, 20, 260, 260, 100, 140, 180)
    cases = [
        ("curves", {"points": [[0, 0], [128, 165], [255, 255]]}),
        ("levels", {"input_black": 10, "input_white": 240, "gamma": 1.1}),
        ("hue_saturation", {"colorize": False, "hue": 15, "saturation": 20, "ranges": {"reds": {"hue": 10}}}),
        ("color_balance", {"shadows": [5, 0, -5], "midtones": [10, 0, 0], "highlights": [0, 5, 0]}),
        ("brightness_contrast", {"brightness": 15, "contrast": 20}),
        ("vibrance", {"vibrance": 25, "saturation": 10}),
        ("black_and_white", {"red": 40, "green": 50, "use_tint": True, "tint_color": [210, 180, 140]}),
        ("exposure", {"exposure": 0.5, "offset": 0.01, "gamma": 1.1}),
        ("gradient_map", {"stops": [{"color": [0, 0, 0], "location": 0}, {"color": [128, 64, 32], "location": 50}, {"color": [255, 255, 255], "location": 100}]}),
        ("photo_filter", {"preset": "warming_85", "density": 30}),
        ("photo_filter", {"color": [40, 120, 220], "density": 40}),
    ]
    for idx, (adj_t, params) in enumerate(cases):
        res = _assert_ok(
            await server.photoshop_create_adjustment_layer(adj_t, name=f"Adj_{idx}", params=params),
            f"adj {adj_t}",
        )
        assert res["adjustment_type"] == adj_t

    clipped_res = _assert_ok(
        await server.photoshop_create_adjustment_layer("curves", layer="Base", clipped=True),
        "clip to Base",
    )
    assert clipped_res["layer"]["clipped"] is True, clipped_res
    _assert_fail(
        await server.photoshop_create_adjustment_layer("curves", layer="Background", clipped=True),
        "clip to Background rejected",
    )
    log_fn("G4 all 10 adjustment layer types + clipping OK")


async def scenario_g5(tracker: ScratchTracker, tmp_root: Path, log_fn: Callable[[str], None]) -> None:
    await _create_scratch_doc(tracker, "g5_geom", 400, 300, "rgb", 72, "white")
    await _paint_rect_layer("PixelLayer", 50, 50, 150, 150, 200, 50, 50)

    r1 = _assert_ok(await server.photoshop_resize_image(width=200, resample="bicubic_sharper"), "resize width")
    assert r1["document"]["width"] == 200 and r1["document"]["height"] == 150, r1

    r2 = _assert_ok(await server.photoshop_resize_image(resolution=300, resample="none"), "resize res")
    assert r2["document"]["resolution"] == 300 and r2["document"]["width"] == 200, r2

    bg_before = await _raw_jsx("var c=app.backgroundColor.rgb; return [Math.round(c.red),Math.round(c.green),Math.round(c.blue)];")
    r3 = _assert_ok(
        await server.photoshop_resize_canvas(width=50, relative=True, anchor="top_left", fill_color=[255, 0, 0]),
        "resize canvas",
    )
    assert r3["document"]["width"] == 250 and r3["document"]["height"] == 150, r3
    bg_check = await _raw_jsx("var c=app.backgroundColor.rgb; return [Math.round(c.red),Math.round(c.green),Math.round(c.blue)];")
    assert bg_check == bg_before, f"resize_canvas mutated backgroundColor: {bg_check} != {bg_before}"

    # Watchpoint: crop_document(..., delete_cropped_pixels=False) on doc with Background layer
    crop_res = _assert_ok(
        await server.photoshop_crop_document(10, 10, 180, 140, delete_cropped_pixels=False),
        "crop delete_cropped_pixels=False on Background doc",
    )
    assert crop_res["document"]["width"] == 170 and crop_res["document"]["height"] == 130, crop_res
    log_fn(f"Watchpoint crop_document(delete=False) on Background doc -> {crop_res['document']['width']}x{crop_res['document']['height']}")

    _assert_ok(await server.photoshop_flip_rotate(target="canvas", direction="horizontal"), "flip canvas H")
    _assert_ok(await server.photoshop_flip_rotate(target="canvas", angle=90), "rotate canvas 90")
    _assert_ok(await server.photoshop_flip_rotate(target="layer", layer="PixelLayer", direction="vertical"), "flip layer V")
    _assert_ok(await server.photoshop_flip_rotate(target="layer", layer="PixelLayer", angle=45), "rotate layer 45")
    await _raw_jsx('__find(__doc(), "PixelLayer").allLocked = true;')
    _assert_fail(await server.photoshop_flip_rotate(target="layer", layer="PixelLayer", direction="horizontal"), "locked layer flip rejected")

    await _create_scratch_doc(tracker, "g5_trim", 200, 200, "rgb", 72, "transparent")
    await _paint_rect_layer("Centered", 60, 70, 140, 130, 0, 180, 80)
    tr = _assert_ok(await server.photoshop_trim_document(based_on="transparent"), "trim transparent")
    assert tr["trimmed"] is True and tr["document"]["width"] == 80 and tr["document"]["height"] == 60, tr
    log_fn("G5 geometry & crop watchpoint OK")


async def scenario_g6(tracker: ScratchTracker, tmp_root: Path, log_fn: Callable[[str], None]) -> None:
    await _create_scratch_doc(tracker, "g6_text", 500, 300, "rgb", 300, "white")
    fonts = _assert_ok(await server.photoshop_list_fonts(limit=25), "list_fonts")
    assert fonts["returned"] >= 1, fonts
    ps_font = fonts["fonts"][0]["postScriptName"]

    _assert_ok(await server.photoshop_create_text_layer("Init", x=50, y=100, size=24, name="Title"), "create_text")
    upd = _assert_ok(
        await server.photoshop_update_text_layer(
            "Title",
            text="Line1\nLine2",
            font=ps_font,
            size=60,
            color_r=10,
            color_g=20,
            color_b=30,
            justification="center",
            leading=72,
            tracking=40,
            faux_bold=True,
            anti_alias="sharp",
        ),
        "update_text_layer",
    )
    ti = upd["text_info"]
    assert abs(ti["size_px"] - 60) < 0.5, ti
    assert abs(ti["size_pt"] - 14.4) < 0.2, ti
    assert abs(ti["leading_px"] - 72) < 0.5, ti
    assert ti["color"] == [10, 20, 30], ti
    _assert_fail(
        await server.photoshop_update_text_layer("Title", justification="left_justified"),
        "left_justified on point text rejected",
    )
    log_fn("G6 text formatting & fonts OK")


async def scenario_g7(tracker: ScratchTracker, tmp_root: Path, log_fn: Callable[[str], None]) -> None:
    await _create_scratch_doc(tracker, "g7_so", 400, 400, "rgb", 72, "white")
    await _paint_rect_layer("LayerA", 20, 20, 120, 120, 200, 40, 40)
    await _paint_rect_layer("LayerB", 80, 80, 180, 180, 40, 40, 200)
    await _paint_rect_layer("StyledLayer", 200, 50, 300, 150, 40, 200, 80)
    _assert_ok(await server.photoshop_set_layer_style("StyledLayer", "drop_shadow"), "style for rasterize")
    _assert_ok(await server.photoshop_create_text_layer("Hello", x=50, y=300, size=36, name="Text1"), "text for rasterize")

    so = _assert_ok(await server.photoshop_convert_to_smart_object(layers=["LayerA", "LayerB"]), "convert SO")
    assert so["layer"]["kind"] == "smartobject", so
    so_id = str(so["layer"]["id"])

    png_rep = tmp_root / "replace_so.png"
    _write_solid_png(png_rep, 120, 120, (0, 200, 255, 255))
    rep = _assert_ok(await server.photoshop_replace_smart_object(str(png_rep), layer=so_id), "replace SO")
    assert rep["file_path"] == str(png_rep.resolve()), rep

    # Watchpoints on Smart Object filters
    for ftype, params in [
        ("gaussian_blur", {"radius": 0.5}),
        ("gaussian_blur", {"radius": 300}),
        ("motion_blur", {"angle": 30, "distance": 1200}),
        ("smart_sharpen", {"amount": 100, "radius": 1.2}),
        ("unsharp_mask", {"amount": 80, "radius": 1.0, "threshold": 2}),
        ("high_pass", {"radius": 10}),
        ("high_pass", {"radius": 300}),
        ("add_noise", {"amount": 5, "distribution": "gaussian", "monochromatic": True}),
    ]:
        f_res = _assert_ok(
            await server.photoshop_apply_filter(so_id, filter_type=ftype, params=params),
            f"filter {ftype} {params}",
        )
        assert f_res["is_smart_filter"] is True, f_res
    log_fn("Watchpoints gaussian_blur(0.5/300), motion_blur(1200), high_pass(10/300), smart_sharpen OK")

    # Rasterize text and layer_style
    rt = _assert_ok(await server.photoshop_rasterize_layer("Text1", target="text"), "rasterize text")
    assert rt["layer"]["kind"] == "normal", rt
    _assert_ok(await server.photoshop_rasterize_layer("StyledLayer", target="layer_style"), "rasterize layer_style")

    # Watchpoint: rasterize_layer(..., target="linked_layers")
    _assert_ok(await server.photoshop_create_text_layer("LA", x=10, y=230, size=20, name="LinkTextA"), "link text A")
    _assert_ok(await server.photoshop_create_text_layer("LB", x=70, y=230, size=20, name="LinkTextB"), "link text B")
    await _raw_jsx('var d=__doc(); __find(d,"LinkTextA").link(__find(d,"LinkTextB"));')
    rl_text = _assert_ok(await server.photoshop_rasterize_layer("LinkTextA", target="linked_layers"), "rasterize linked text layers")
    assert rl_text["layer"]["kind"] == "normal" and rl_text["already_rasterized"] is False, rl_text
    rl_noop = _assert_ok(await server.photoshop_rasterize_layer("LinkTextA", target="linked_layers"), "rasterize already-normal linked layers")
    assert rl_noop["already_rasterized"] is True, rl_noop
    log_fn("Watchpoint rasterize_layer(linked_layers) OK")

    # Merge operations
    await _paint_rect_layer("M1", 10, 10, 40, 40, 10, 10, 10)
    await _paint_rect_layer("M2", 20, 20, 50, 50, 20, 20, 20)
    _assert_ok(await server.photoshop_merge_layers("merge_selected", layers=["M1", "M2"]), "merge_selected")
    await _paint_rect_layer("M3", 30, 30, 60, 60, 30, 30, 30)
    _assert_ok(await server.photoshop_merge_layers("merge_down", layer="M3"), "merge_down")
    _assert_ok(await server.photoshop_merge_layers("merge_visible"), "merge_visible")
    _assert_ok(await server.photoshop_merge_layers("flatten_image"), "flatten_image")
    log_fn("G7 Smart Objects, filters, rasterize & merge OK")


async def scenario_g8(tracker: ScratchTracker, tmp_root: Path, log_fn: Callable[[str], None]) -> None:
    await _create_scratch_doc(tracker, "g8_read", 200, 200, "rgb", 72, "white")
    await _paint_rect_layer("SolidFill", 0, 0, 200, 200, 40, 120, 200)
    _assert_ok(await server.photoshop_create_text_layer("Hello", x=20, y=100, size=24, name="Txt"), "text")
    _assert_ok(await server.photoshop_set_layer_style("SolidFill", "drop_shadow", {"distance": 6}), "style")
    _assert_ok(await server.photoshop_select("rect", 10, 10, 50, 50), "sel for mask")
    _assert_ok(await server.photoshop_layer_mask("SolidFill", "from_selection"), "mask")
    _assert_ok(await server.photoshop_select("none"), "desel")

    # Sample inside [10,10,60,60] where SolidFill is opaque [40,120,200]
    pt = _assert_ok(await server.photoshop_sample_color(x=30, y=30), "sample point")
    assert abs(pt["rgb"]["red"] - 40) <= 2 and abs(pt["rgb"]["green"] - 120) <= 2 and abs(pt["rgb"]["blue"] - 200) <= 2, pt
    samplers_len = await _raw_jsx("return __doc().colorSamplers.length;")
    assert samplers_len == 0, f"colorSamplers leaked: {samplers_len}"

    reg = _assert_ok(await server.photoshop_sample_color(region=[15, 15, 45, 45]), "sample region")
    assert abs(reg["rgb"]["red"] - 40) <= 2 and abs(reg["rgb"]["blue"] - 200) <= 2, reg

    # Histogram on clean 200x200 doc (40000 px)
    await _create_scratch_doc(tracker, "g8_hist", 200, 200, "rgb", 72, "white")
    hist = _assert_ok(await server.photoshop_get_histogram(include_bins=True, bins_count=32), "histogram rgb")
    assert hist["pixel_count"] == 40000 and len(hist["bins"]) == 32 and sum(hist["bins"]) == 40000, hist

    # Grayscale & LAB histogram check (omv.xml Channel.histogram fallback)
    await _create_scratch_doc(tracker, "g8_gray", 100, 100, "grayscale", 72, "white")
    h_gray = _assert_ok(await server.photoshop_get_histogram(), "histogram grayscale")
    assert h_gray["pixel_count"] == 10000, h_gray

    await _create_scratch_doc(tracker, "g8_lab", 100, 100, "lab", 72, "white")
    h_lab = _assert_ok(await server.photoshop_get_histogram(), "histogram lab")
    assert h_lab["pixel_count"] == 10000, h_lab

    # Switch back to g8_read to inspect history and layer details
    _assert_ok(await server.photoshop_activate_document(f"mcp_live_smoke_{tracker.run_id}_g8_read"), "activate g8_read")
    h_states = _assert_ok(await server.photoshop_get_history(limit=20), "get_history")
    assert h_states["total"] >= 2 and h_states["active_index"] >= 0, h_states

    det_txt = _assert_ok(await server.photoshop_get_layer_details("Txt"), "details text")
    assert det_txt["layer"]["text_info"]["contents"] == "Hello", det_txt
    det_sf = _assert_ok(await server.photoshop_get_layer_details("SolidFill"), "details styled+masked")
    assert det_sf["layer"]["masks"]["has_user_mask"] is True, det_sf
    assert det_sf["layer"]["layer_styles"]["has_styles"] is True, det_sf

    # Convert Txt to SO + filter and inspect SO details
    _assert_ok(await server.photoshop_convert_to_smart_object("Txt"), "txt to SO")
    _assert_ok(await server.photoshop_apply_filter("", "gaussian_blur", {"radius": 2}), "SO blur")
    det_so = _assert_ok(await server.photoshop_get_layer_details(""), "details SO")
    assert det_so["layer"]["kind"] == "smartobject" and len(det_so["layer"]["smart_object"]["smart_filters"]) >= 1, det_so
    log_fn("G8 F2.11 sample_color, histogram (RGB/Gray/LAB), history & layer_details OK")


async def scenario_g9(tracker: ScratchTracker, tmp_root: Path, log_fn: Callable[[str], None]) -> None:
    await _create_scratch_doc(tracker, "g9_wf", 400, 400, "rgb", 72, "white")
    await _paint_rect_layer("Subject", 100, 80, 300, 320, 20, 30, 80)

    # modify_selection
    _assert_ok(await server.photoshop_select("rect", 100, 100, 50, 50), "base rect sel")
    m_exp = _assert_ok(await server.photoshop_modify_selection("expand", 10), "expand 10")
    assert m_exp["bounds"]["width"] == 70 and m_exp["bounds"]["height"] == 70, m_exp
    _assert_ok(await server.photoshop_modify_selection("contract", 5), "contract 5")
    _assert_ok(await server.photoshop_modify_selection("feather", 2), "feather 2")
    _assert_ok(await server.photoshop_modify_selection("smooth", 2), "smooth 2")
    _assert_ok(await server.photoshop_modify_selection("border", 2), "border 2")
    _assert_ok(await server.photoshop_select("none"), "desel")

    # select_subject
    ss = _assert_ok(await server.photoshop_select_subject(sample_all_layers=True), "select_subject")
    assert ss["has_selection"] is True, ss
    _assert_ok(await server.photoshop_select("none"), "desel after select_subject")

    # fill_selection + sample_color verification
    await _paint_rect_layer("Box1", 20, 20, 70, 70, 50, 50, 50)
    await _paint_rect_layer("Box2", 200, 200, 260, 260, 80, 80, 80)
    _assert_ok(await server.photoshop_select("rect", 25, 25, 30, 30), "sel for fill")
    _assert_ok(await server.photoshop_fill_selection(mode="color", color_r=10, color_g=220, color_b=30), "fill_selection")
    _assert_ok(await server.photoshop_select("none"), "desel after fill")
    fc = _assert_ok(await server.photoshop_sample_color(x=40, y=40), "verify filled color")
    assert abs(fc["rgb"]["red"] - 10) <= 2 and abs(fc["rgb"]["green"] - 220) <= 2 and abs(fc["rgb"]["blue"] - 30) <= 2, fc

    # create_shape_layer (all 5 shapes)
    _assert_ok(
        await server.photoshop_create_shape_layer("rectangle", [10, 300, 90, 360], fill_color=[255, 0, 0], name="RectShape"),
        "shape rect",
    )
    _assert_ok(
        await server.photoshop_create_shape_layer("rounded_rectangle", [100, 300, 180, 360], corner_radius=12, fill_color=[0, 200, 0], name="RoundShape"),
        "shape round rect",
    )
    _assert_ok(
        await server.photoshop_create_shape_layer("ellipse", [190, 300, 260, 360], fill_color=[0, 0, 255], stroke_color=[0, 0, 0], stroke_width=2, name="EllipseShape"),
        "shape ellipse",
    )
    _assert_ok(
        await server.photoshop_create_shape_layer("line", [270, 300, 350, 360], stroke_color=[20, 20, 20], stroke_width=4, name="LineShape"),
        "shape line",
    )
    _assert_ok(
        await server.photoshop_create_shape_layer("polygon", [300, 20, 380, 100], sides=6, fill_color=[220, 150, 0], name="PolyShape"),
        "shape polygon",
    )

    # set_layer_style (drop_shadow + stroke preserving drop_shadow + clear_styles)
    _assert_ok(await server.photoshop_set_layer_style("Box1", "drop_shadow", {"distance": 8}), "style drop_shadow")
    _assert_ok(await server.photoshop_set_layer_style("Box1", "stroke", {"size": 3, "color": [255, 0, 0]}, replace=False), "style stroke")
    det_styled = _assert_ok(await server.photoshop_get_layer_details("Box1"), "get_layer_details styled")
    eff_types = {e["type"] for e in det_styled["layer"]["layer_styles"]["effects"]}
    assert len(eff_types) >= 2, det_styled
    _assert_ok(await server.photoshop_set_layer_style("Box1", "clear_styles"), "clear_styles")

    # align_layers
    aligned = _assert_ok(
        await server.photoshop_align_layers(["Box1", "Box2"], align="left", align_to="selection"),
        "align left",
    )
    assert aligned["layers"][0]["bounds"]["left"] == aligned["layers"][1]["bounds"]["left"], aligned
    _assert_ok(await server.photoshop_align_layers(["Box1"], align="center_h", align_to="canvas"), "align canvas")

    # manage_guides
    _assert_ok(await server.photoshop_manage_guides("add", orientation="horizontal", position=100), "add H guide")
    _assert_ok(await server.photoshop_manage_guides("add", orientation="vertical", position=200), "add V guide")
    glist = _assert_ok(await server.photoshop_manage_guides("list"), "list guides")
    assert glist["count"] == 2, glist
    _assert_ok(await server.photoshop_manage_guides("remove", orientation="horizontal", position=100), "remove H guide")
    _assert_ok(await server.photoshop_manage_guides("clear_all"), "clear guides")
    glist2 = _assert_ok(await server.photoshop_manage_guides("list"), "list after clear")
    assert glist2["count"] == 0, glist2

    # export_layer (png, jpg, webp) + group + WebP magic bytes across all 3 tools
    _assert_ok(await server.photoshop_create_group("ExportGrp", ["Box1", "Box2"]), "create ExportGrp")
    el_png = _assert_ok(await server.photoshop_export_layer(str(tmp_root / "box1.png"), layer="Box1", format="png"), "export_layer png")
    el_jpg = _assert_ok(await server.photoshop_export_layer(str(tmp_root / "grp.jpg"), layer="ExportGrp", format="jpg"), "export_layer jpg")
    el_webp = _assert_ok(await server.photoshop_export_layer(str(tmp_root / "box1.webp"), layer="Box1", format="webp", quality=85), "export_layer webp")
    ei_webp = _assert_ok(await server.photoshop_export_image(str(tmp_root / "img_lossy.webp"), format="webp", quality=80), "export_image webp")
    sd_webp = _assert_ok(await server.photoshop_save_document(str(tmp_root / "save_lossless.webp"), format="webp", lossless=True), "save_document webp")

    for item in (el_png, el_jpg, el_webp, ei_webp, sd_webp):
        assert item["verified"] is True and item["file_size_bytes"] > 0, item
    for wp in (el_webp["file_path"], ei_webp["file_path"], sd_webp["file_path"]):
        _assert_webp_magic(Path(wp))

    log_fn("G9 F2.12 workflow tools & WebP (RIFF....WEBP) OK")


async def scenario_g10_mcp_stdio(log_fn: Callable[[str], None]) -> None:
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    uv = shutil.which("uv")
    assert uv, "uv must be on PATH for MCP stdio check"
    env = dict(os.environ)
    env["PS_UXP_ENABLED"] = "0"
    params = StdioServerParameters(command=uv, args=["run", "--script", str(PS_DIR / "server.py")], env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await asyncio.wait_for(session.initialize(), timeout=30)
            listed = await asyncio.wait_for(session.list_tools(), timeout=30)
            names = {t.name for t in listed.tools}
            missing = EXPECTED_51_TOOLS - names
            assert not missing, f"Missing tools in MCP stdio list_tools: {sorted(missing)}"
            uxp = [n for n in names if n.startswith("photoshop_uxp_")]
            assert not uxp, f"Unexpected UXP tools when PS_UXP_ENABLED=0: {uxp}"
            res = await asyncio.wait_for(session.call_tool("photoshop_get_session_info", {}), timeout=60)
            payload = res.structuredContent
            if payload is None and res.content:
                payload = json.loads(res.content[0].text)
            assert payload["success"] is True and payload["is_running"] is True, payload
            assert str(payload["version"]).startswith("28."), payload
    log_fn("G10 MCP stdio ClientSession (51 tools, session_info) OK")


async def run_all(args: argparse.Namespace) -> int:
    run_id = f"{os.getpid()}_{int(time.time())}"
    tmp_root_ctx = tempfile.TemporaryDirectory(prefix=f"ps_live_smoke_{run_id}_")
    tmp_root = Path(tmp_root_ctx.name)
    results: list[dict[str, Any]] = []
    try:
        pre_snapshot = await _snapshot_state()
        tracker = ScratchTracker(
            run_id=run_id,
            tmp_root=tmp_root,
            pre_ids={d["id"] for d in pre_snapshot["docs"] if d["id"] is not None},
            pre_names={d["name"] for d in pre_snapshot["docs"]},
        )

        scenarios: list[tuple[str, Callable[[], Coroutine[Any, Any, None]]]] = [
            ("G0_session_and_execute_jsx", lambda: scenario_g0(tracker, tmp_root, lambda m: _log(m, args.verbose))),
            ("G1_m2a_layer_selection_arrange", lambda: scenario_g1(tracker, tmp_root, lambda m: _log(m, args.verbose))),
            ("G2_m2a_save_export_colormodes", lambda: scenario_g2(tracker, tmp_root, lambda m: _log(m, args.verbose))),
            ("G3_m2a_subject_masks_composite", lambda: scenario_g3(tracker, tmp_root, lambda m: _log(m, args.verbose))),
            ("G4_m2b_adjustment_layers", lambda: scenario_g4(tracker, tmp_root, lambda m: _log(m, args.verbose))),
            ("G5_m2b_geometry_crop_watchpoint", lambda: scenario_g5(tracker, tmp_root, lambda m: _log(m, args.verbose))),
            ("G6_m2b_text_and_fonts", lambda: scenario_g6(tracker, tmp_root, lambda m: _log(m, args.verbose))),
            ("G7_m2b_smart_objects_filters_rasterize", lambda: scenario_g7(tracker, tmp_root, lambda m: _log(m, args.verbose))),
            ("G8_m2c_f211_read_tools", lambda: scenario_g8(tracker, tmp_root, lambda m: _log(m, args.verbose))),
            ("G9_m2c_f212_workflow_and_webp", lambda: scenario_g9(tracker, tmp_root, lambda m: _log(m, args.verbose))),
        ]
        if not args.skip_mcp_stdio:
            scenarios.append(("G10_mcp_stdio_sanity", lambda: scenario_g10_mcp_stdio(lambda m: _log(m, args.verbose))))

        for name, coro_fn in scenarios:
            if args.filter and args.filter.lower() not in name.lower():
                results.append({"name": name, "status": "SKIP", "elapsed": 0.0})
                print(f"[SKIP] {name}")
                continue
            t0 = time.monotonic()
            try:
                await coro_fn()
                dt = round(time.monotonic() - t0, 2)
                results.append({"name": name, "status": "PASS", "elapsed": dt})
                print(f"[PASS] {name} ({dt:.2f}s)")
            except Exception as exc:
                dt = round(time.monotonic() - t0, 2)
                results.append({"name": name, "status": "FAIL", "elapsed": dt, "error": f"{type(exc).__name__}: {exc}"})
                print(f"[FAIL] {name} ({dt:.2f}s): {type(exc).__name__}: {exc}")
                if args.verbose:
                    import traceback
                    traceback.print_exc()
            finally:
                await _cleanup_scratch_docs(tracker, pre_snapshot)

        # Final teardown assertions: pre-existing docs & prefs intact, 0 scratch docs left
        post_snapshot = await _snapshot_state()
        assert post_snapshot["docs"] == pre_snapshot["docs"], (
            f"Pre-existing documents changed!\nBEFORE={pre_snapshot['docs']}\nAFTER={post_snapshot['docs']}"
        )
        assert post_snapshot["active"] == pre_snapshot["active"], (
            f"Active document changed!\nBEFORE={pre_snapshot['active']}\nAFTER={post_snapshot['active']}"
        )
        assert post_snapshot["prefs"] == pre_snapshot["prefs"], (
            f"Photoshop prefs changed!\nBEFORE={pre_snapshot['prefs']}\nAFTER={post_snapshot['prefs']}"
        )
        print("[PASS] Teardown safety verified: pre-existing docs/prefs intact, 0 scratch docs open")
    finally:
        tmp_root_ctx.cleanup()
    assert not tmp_root.exists(), f"Temp root was not deleted: {tmp_root}"

    failed = [r for r in results if r["status"] == "FAIL"]
    passed = [r for r in results if r["status"] == "PASS"]
    skipped = [r for r in results if r["status"] == "SKIP"]
    summary = {"passed": len(passed), "failed": len(failed), "skipped": len(skipped), "results": results}
    if args.json_report:
        Path(args.json_report).write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"\nSUMMARY: {len(passed)} passed, {len(failed)} failed, {len(skipped)} skipped")
    return 1 if failed else 0


def _log(msg: str, verbose: bool) -> None:
    if verbose:
        print(f"  detail: {msg}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Live isolated COM verification for Photoshop MCP")
    parser.add_argument("--filter", default="", help="Run only scenarios matching substring")
    parser.add_argument("--skip-mcp-stdio", action="store_true", help="Skip final MCP stdio ClientSession check")
    parser.add_argument("--verbose", action="store_true", help="Print detailed per-scenario logs")
    parser.add_argument("--json-report", default="", help="Optional path to write JSON summary report")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run_all(args)))


if __name__ == "__main__":
    main()
