// Thư viện ExtendScript dùng chung cho server MCP Photoshop (server.py ghép file này vào trước mỗi lệnh).
// Quy ước: mọi toạ độ / kích thước tính bằng pixel; mỗi lệnh sửa file gộp thành 1 bước Undo.

function cTID(s) { return charIDToTypeID(s); }
function sTID(s) { return stringIDToTypeID(s); }

function __S(s) {
  return '"' + String(s).replace(/[\\"\u0000-\u001f\u2028\u2029]/g, function (c) {
    var m = { '"': '\\"', '\\': '\\\\', '\n': '\\n', '\r': '\\r', '\t': '\\t' };
    return m[c] || ('\\u' + ('0000' + c.charCodeAt(0).toString(16)).slice(-4));
  }) + '"';
}
function __J(v) {
  var t = typeof v, a, i, k;
  if (v === null || v === undefined) return "null";
  if (t == "number") return isFinite(v) ? String(v) : "null";
  if (t == "boolean") return String(v);
  if (t == "string") return __S(v);
  if (v instanceof UnitValue) return String(v.as("px"));
  if (v instanceof Array) { a = []; for (i = 0; i < v.length; i++) a.push(__J(v[i])); return "[" + a.join(",") + "]"; }
  if (t == "object") {
    if (v.typename) return __S(v.typename);
    a = [];
    for (k in v) { if (!v.hasOwnProperty(k)) continue; var x = v[k]; if (typeof x == "function" || x === undefined) continue; a.push(__S(k) + ":" + __J(x)); }
    return "{" + a.join(",") + "}";
  }
  return __S(String(v));
}
if (typeof JSON == "undefined") { JSON = { stringify: __J, parse: function (s) { return eval("(" + s + ")"); } }; }

function __enum(v, prefix) { return String(v).replace(prefix, "").toLowerCase(); }
var __BITS = { ONE: 1, EIGHT: 8, SIXTEEN: 16, THIRTYTWO: 32 };
function __px(u) { return Math.round(u.as("px") * 100) / 100; }
function __num(v, d) { return (v === null || v === undefined || v === "") ? d : Number(v); }
function __has(v) { return v !== null && v !== undefined && v !== ""; }

function __doc() {
  if (!app.documents.length) throw new Error("No open document");
  return app.activeDocument;
}
function __docInfo(d) {
  return {
    name: d.name, width: __px(d.width), height: __px(d.height), resolution: d.resolution,
    mode: __enum(d.mode, "DocumentMode."), bit_depth: __BITS[String(d.bitsPerChannel).replace("BitsPerChannelType.", "")] || null,
    path: (function () { try { return d.fullName.fsName; } catch (e) { return null; } })(),
    saved: d.saved, is_active: d === app.activeDocument
  };
}

// ---- layer helpers ----
function __all(c, out, prefix) {
  for (var i = 0; i < c.layers.length; i++) {
    var l = c.layers[i], p = (prefix ? prefix + "/" : "") + l.name;
    out.push({ l: l, path: p });
    if (l.typename == "LayerSet") __all(l, out, p);
  }
  return out;
}
function __find(d, ref) {
  if (!__has(ref)) return d.activeLayer;
  var s = String(ref), all = __all(d, [], ""), i;
  if (/^\d+$/.test(s)) for (i = 0; i < all.length; i++) if (all[i].l.id == Number(s)) return all[i].l;
  for (i = 0; i < all.length; i++) if (all[i].path == s) return all[i].l;
  for (i = 0; i < all.length; i++) if (all[i].l.name == s) return all[i].l;
  throw new Error("Layer not found: " + s + " (use id, exact name, or Group/Layer path)");
}
function __getBool(id, key) {
  try {
    var r = new ActionReference(); r.putProperty(cTID("Prpr"), sTID(key)); r.putIdentifier(sTID("layer"), id);
    var d = executeActionGet(r); return d.hasKey(sTID(key)) ? d.getBoolean(sTID(key)) : false;
  } catch (e) { return false; }
}
function __layerInfo(l, path, depth, maxDepth) {
  var b = l.bounds, o = {
    id: l.id, name: l.name, path: path, visible: l.visible, opacity: Math.round(l.opacity * 10) / 10,
    blend_mode: __enum(l.blendMode, "BlendMode."),
    bounds: { left: __px(b[0]), top: __px(b[1]), right: __px(b[2]), bottom: __px(b[3]), width: __px(b[2]) - __px(b[0]), height: __px(b[3]) - __px(b[1]) }
  };
  if (l.typename == "LayerSet") {
    o.kind = "group";
    if (maxDepth < 0 || depth < maxDepth) { o.children = []; for (var i = 0; i < l.layers.length; i++) o.children.push(__layerInfo(l.layers[i], path + "/" + l.layers[i].name, depth + 1, maxDepth)); }
    else o.child_count = l.layers.length;
  } else {
    o.kind = __enum(l.kind, "LayerKind.");
    o.is_background = l.isBackgroundLayer;
    o.fill_opacity = Math.round(l.fillOpacity * 10) / 10;
    o.clipped = l.grouped;
    if (o.kind == "text") { try { o.text = String(l.textItem.contents).substr(0, 200); } catch (e) {} }
  }
  o.has_mask = __getBool(l.id, "hasUserMask");
  o.has_vector_mask = __getBool(l.id, "hasVectorMask");
  return o;
}
function __layerTree(d, maxDepth) {
  var out = []; for (var i = 0; i < d.layers.length; i++) out.push(__layerInfo(d.layers[i], d.layers[i].name, 0, maxDepth)); return out;
}
function __brief(l) { var b = l.bounds; return { id: l.id, name: l.name, bounds: { left: __px(b[0]), top: __px(b[1]), right: __px(b[2]), bottom: __px(b[3]) } }; }
function __rgb(r, g, b) { var c = new SolidColor(); c.rgb.red = r; c.rgb.green = g; c.rgb.blue = b; return c; }
function __selectLayer(d, l) { d.activeLayer = l; }

function __transform(l, A) {
  if (l.isBackgroundLayer) throw new Error("Cannot transform Background layer (rename or unlock it first)");
  var b = l.bounds, w = __px(b[2]) - __px(b[0]), h = __px(b[3]) - __px(b[1]), sx = null, sy = null;
  var hasScale = __has(A.scale), hasW = __has(A.width), hasH = __has(A.height);
  if (hasScale && (hasW || hasH)) throw new Error("Specify either width/height or scale_percent, not both");
  if (hasScale) {
    var sc = Number(A.scale);
    if (!isFinite(sc) || sc <= 0) throw new Error("scale_percent must be > 0");
    sx = sy = sc;
  }
  if (hasW || hasH) {
    var nw = hasW ? Number(A.width) : null, nh = hasH ? Number(A.height) : null;
    if (nw !== null && (!isFinite(nw) || nw <= 0)) throw new Error("width must be > 0");
    if (nh !== null && (!isFinite(nh) || nh <= 0)) throw new Error("height must be > 0");
    if (w <= 0 || h <= 0) throw new Error("Layer is empty, cannot resize");
    sx = nw !== null ? nw / w * 100 : null; sy = nh !== null ? nh / h * 100 : null;
    if (sx === null) sx = sy; if (sy === null) sy = sx;
  }
  if (sx !== null && (sx != 100 || sy != 100)) {
    if (w <= 0 || h <= 0) throw new Error("Layer is empty, cannot resize");
    l.resize(sx, sy, AnchorPosition.MIDDLECENTER);
  }
  if (__has(A.rotate)) {
    var rot = Number(A.rotate);
    if (!isFinite(rot)) throw new Error("rotate must be a finite number");
    if (rot != 0) l.rotate(rot, AnchorPosition.MIDDLECENTER);
  }
  b = l.bounds; var mx = 0, my = 0;
  if (__has(A.x)) {
    var ax = Number(A.x);
    if (!isFinite(ax)) throw new Error("x must be a finite number");
    mx = ax - __px(b[0]);
  }
  if (__has(A.y)) {
    var ay = Number(A.y);
    if (!isFinite(ay)) throw new Error("y must be a finite number");
    my = ay - __px(b[1]);
  }
  var dx = __num(A.dx, 0), dy = __num(A.dy, 0);
  if (!isFinite(dx) || !isFinite(dy)) throw new Error("dx/dy must be finite numbers");
  mx += dx; my += dy;
  if (mx || my) l.translate(UnitValue(mx, "px"), UnitValue(my, "px"));
}

// ---- runner ----
function __suspend(doc, title, fn) {
  var prevFn = $.global.__mcpFn, prevRes = $.global.__mcpRes;
  try {
    $.global.__mcpFn = function () { $.global.__mcpRes = fn(); };
    $.global.__mcpRes = undefined;
    doc.suspendHistory(title, "$.global.__mcpFn()");
    return $.global.__mcpRes;
  } finally {
    $.global.__mcpFn = prevFn;
    $.global.__mcpRes = prevRes;
  }
}
function __mcpRun(title, args, fn, hist) {
  var ru = null, dd = null, res;
  try {
    dd = app.displayDialogs; app.displayDialogs = DialogModes.NO;
    ru = app.preferences.rulerUnits; $.global.__mcpRU = ru;
    if (ru != Units.PIXELS) app.preferences.rulerUnits = Units.PIXELS; else ru = null;
    if (hist && app.documents.length) {
      $.global.__mcpFn = function () { $.global.__mcpRes = fn(args); };
      $.global.__mcpRes = undefined;
      app.activeDocument.suspendHistory(title, "$.global.__mcpFn()");
      res = $.global.__mcpRes;
    } else res = fn(args);
    return __J({ success: true, result: res === undefined ? null : res });
  } catch (e) {
    return __J({ success: false, error: String(e && e.message ? e.message : e), line: e && e.line ? e.line : null });
  } finally {
    try { if (ru !== null && ru != Units.PIXELS) app.preferences.rulerUnits = ru; app.displayDialogs = (dd === null || dd === DialogModes.NO) ? DialogModes.ALL : dd; } catch (_) {}
  }
}

// ---- ghép vật (composite) ----
function __distort(l, C) {
  // Định dạng Adobe dùng trong StackSupport.jsx: rectangle (khung cũ L,T,R,B) -> quadrilateral (TL,TR,BR,BL).
  app.activeDocument.activeLayer = l;
  var b = l.bounds, desc = new ActionDescriptor(), ref = new ActionReference();
  ref.putEnumerated(cTID("Lyr "), cTID("Ordn"), cTID("Trgt")); desc.putReference(cTID("null"), ref);
  var rect = new ActionList(), quad = new ActionList(), i;
  for (i = 0; i < 4; i++) rect.putUnitDouble(cTID("#Pxl"), __px(b[i]));
  for (i = 0; i < 4; i++) { quad.putUnitDouble(cTID("#Pxl"), C[i][0]); quad.putUnitDouble(cTID("#Pxl"), C[i][1]); }
  desc.putList(sTID("rectangle"), rect); desc.putList(sTID("quadrilateral"), quad);
  executeAction(cTID("Trnf"), desc, DialogModes.NO);
}
function __selectAlpha(l) {
  var d = app.activeDocument;
  d.activeLayer = l;
  if (l.isBackgroundLayer) {
    d.selection.selectAll();
    return true;
  }
  try {
    var desc = new ActionDescriptor(), ref = new ActionReference(), r2 = new ActionReference();
    ref.putProperty(cTID("Chnl"), cTID("fsel")); desc.putReference(cTID("null"), ref);
    r2.putEnumerated(cTID("Chnl"), cTID("Chnl"), cTID("Trsp")); desc.putReference(cTID("T   "), r2);
    executeAction(cTID("setd"), desc, DialogModes.NO);
    d.selection.bounds;
    return true;
  } catch (e) {
    try { d.selection.deselect(); } catch (e2) {}
    return false;
  }
}
function __chanMean(ch) {
  var h = ch.histogram, n = 0, s = 0, i;
  for (i = 0; i < h.length; i++) { n += h[i]; s += i * h[i]; }
  return n ? s / n : 0;
}
function __selMean(d) {
  var chans = (d.componentChannels && d.componentChannels.length) ? d.componentChannels : d.channels;
  var raw = [], c, sc;
  for (c = 0; c < chans.length; c++) raw.push(__chanMean(chans[c]));
  if (d.mode == DocumentMode.RGB && raw.length >= 3) return [raw[0], raw[1], raw[2]];
  if (d.mode == DocumentMode.GRAYSCALE || raw.length == 1) {
    var g = raw.length ? raw[0] : 0;
    return [g, g, g];
  }
  if (d.mode == DocumentMode.CMYK && raw.length >= 4) {
    sc = new SolidColor();
    sc.cmyk.cyan = Math.max(0, Math.min(100, (255 - raw[0]) * 100 / 255));
    sc.cmyk.magenta = Math.max(0, Math.min(100, (255 - raw[1]) * 100 / 255));
    sc.cmyk.yellow = Math.max(0, Math.min(100, (255 - raw[2]) * 100 / 255));
    sc.cmyk.black = Math.max(0, Math.min(100, (255 - raw[3]) * 100 / 255));
    return [sc.rgb.red, sc.rgb.green, sc.rgb.blue];
  }
  if (d.mode == DocumentMode.LAB && raw.length >= 3) {
    sc = new SolidColor();
    sc.lab.l = Math.max(0, Math.min(100, raw[0] * 100 / 255));
    sc.lab.a = Math.max(-128, Math.min(127, raw[1] - 128));
    sc.lab.b = Math.max(-128, Math.min(127, raw[2] - 128));
    return [sc.rgb.red, sc.rgb.green, sc.rgb.blue];
  }
  if (raw.length >= 3) return [raw[0], raw[1], raw[2]];
  if (raw.length == 2) return [raw[0], raw[1], raw[1]];
  return [0, 0, 0];
}
function __lum(c) { return 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]; }

// ---- geometry, text, adjustment & selection helpers (R2) ----
function __anchor(name) {
  var map = {
    top_left: AnchorPosition.TOPLEFT,
    top_center: AnchorPosition.TOPCENTER,
    top_right: AnchorPosition.TOPRIGHT,
    middle_left: AnchorPosition.MIDDLELEFT,
    middle_center: AnchorPosition.MIDDLECENTER,
    middle_right: AnchorPosition.MIDDLERIGHT,
    bottom_left: AnchorPosition.BOTTOMLEFT,
    bottom_center: AnchorPosition.BOTTOMCENTER,
    bottom_right: AnchorPosition.BOTTOMRIGHT
  };
  var anc = map[String(name || "")];
  if (!anc) throw new Error("Unknown anchor: " + name);
  return anc;
}
function __selectIds(ids) {
  if (!ids || !ids.length) throw new Error("No layer IDs to select");
  for (var i = 0; i < ids.length; i++) {
    var desc = new ActionDescriptor(), ref = new ActionReference();
    ref.putIdentifier(cTID("Lyr "), ids[i]);
    desc.putReference(cTID("null"), ref);
    if (i > 0) {
      desc.putEnumerated(sTID("selectionModifier"), sTID("selectionModifierType"), sTID("addToSelection"));
    }
    desc.putBoolean(cTID("MkVs"), false);
    executeAction(cTID("slct"), desc, DialogModes.NO);
  }
}
function __hasLayerStyle(id) {
  try {
    var r = new ActionReference();
    r.putProperty(cTID("Prpr"), cTID("Lefx"));
    r.putIdentifier(cTID("Lyr "), id);
    var d = executeActionGet(r);
    return d.hasKey(cTID("Lefx"));
  } catch (e) {
    return false;
  }
}
function __rgbc(r, g, b) {
  var c = new ActionDescriptor();
  c.putDouble(cTID("Rd  "), r);
  c.putDouble(cTID("Grn "), g);
  c.putDouble(cTID("Bl  "), b);
  return c;
}
function __adjChannel(name, mode) {
  var ch = String(name || "composite").toLowerCase();
  if (mode == DocumentMode.RGB) {
    if (ch == "composite" || ch == "master") return cTID("Cmps");
    if (ch == "red") return cTID("Rd  ");
    if (ch == "green") return cTID("Grn ");
    if (ch == "blue") return cTID("Bl  ");
  } else if (mode == DocumentMode.CMYK) {
    if (ch == "composite" || ch == "master") return cTID("Cmps");
    if (ch == "cyan") return cTID("Cyn ");
    if (ch == "magenta") return cTID("Mgnt");
    if (ch == "yellow") return cTID("Yllw");
    if (ch == "black") return cTID("Blck");
  } else if (mode == DocumentMode.LAB) {
    if (ch == "lightness" || ch == "composite" || ch == "master") return cTID("Lght");
    if (ch == "a") return cTID("A   ");
    if (ch == "b") return cTID("B   ");
  } else if (mode == DocumentMode.GRAYSCALE || mode == DocumentMode.DUOTONE) {
    if (ch == "black" || ch == "gray" || ch == "composite" || ch == "master") return cTID("Blck");
  }
  throw new Error("Channel '" + name + "' is not supported in " + __enum(mode, "DocumentMode.") + " mode");
}
function __resolveFont(q) {
  var s = String(q), low = s.toLowerCase(), fonts = app.fonts, n = fonts.length, i;
  var ciPs = null, byName = null, byFamStyle = null, famRegular = null, famFirst = null;
  for (i = 0; i < n; i++) {
    try {
      var f = fonts[i];
      var psn = String(f.postScriptName || "");
      if (!psn) continue;
      var nm = String(f.name || "");
      var fam = String(f.family || "");
      var sty = String(f.style || "");
      if (psn === s) return psn;
      if (!ciPs && psn.toLowerCase() === low) ciPs = psn;
      if (!byName && nm.toLowerCase() === low) byName = psn;
      if (!byFamStyle && (fam + " " + sty).toLowerCase() === low) byFamStyle = psn;
      if (fam.toLowerCase() === low) {
        if (!famFirst) famFirst = psn;
        if (!famRegular && /^regular$/i.test(sty)) famRegular = psn;
      }
    } catch (_) {}
  }
  var resolved = ciPs || byName || byFamStyle || famRegular || famFirst;
  if (!resolved) throw new Error("Font not found: '" + s + "'. Use photoshop_list_fonts to find installed postScriptName values.");
  return resolved;
}
function __textInfo(l, d) {
  var t = l.textItem;
  function safe(fn, fb) { try { return fn(); } catch (_) { return fb; } }
  var res = d && d.resolution ? d.resolution : 72;
  var sizePt = safe(function () { return Math.round(t.size.as("pt") * 100) / 100; }, null);
  var sizePx = sizePt !== null ? Math.round(sizePt * res / 72 * 100) / 100 : null;
  var autoLead = safe(function () { return !!t.useAutoLeading; }, null);
  var leadPt = (autoLead === false) ? safe(function () { return Math.round(t.leading.as("pt") * 100) / 100; }, null) : null;
  var leadPx = leadPt !== null ? Math.round(leadPt * res / 72 * 100) / 100 : null;
  var col = safe(function () {
    var c = t.color.rgb;
    return [Math.round(c.red), Math.round(c.green), Math.round(c.blue)];
  }, null);
  var pos = safe(function () { return [__px(t.position[0]), __px(t.position[1])]; }, null);
  return {
    contents: safe(function () { return String(t.contents); }, ""),
    font: safe(function () { return String(t.font); }, null),
    size_px: sizePx,
    size_pt: sizePt,
    color: col,
    justification: safe(function () { return __enum(t.justification, "Justification."); }, null),
    auto_leading: autoLead,
    leading_px: leadPx,
    leading_pt: leadPt,
    tracking: safe(function () { return Number(t.tracking); }, null),
    faux_bold: safe(function () { return !!t.fauxBold; }, null),
    faux_italic: safe(function () { return !!t.fauxItalic; }, null),
    anti_alias: safe(function () { return __enum(t.antiAliasMethod, "AntiAlias."); }, null),
    text_kind: safe(function () { return __enum(t.kind, "TextType."); }, null),
    position: pos
  };
}

// ---- M2c helpers: color, WebP, AM blend, selection, layer details ----
function __round2(n) {
  return Math.round(Number(n) * 100) / 100;
}
function __solidColorObj(sc) {
  function safe(fn, fb) { try { return fn(); } catch (_) { return fb; } }
  var hex = safe(function () { return "#" + String(sc.rgb.hexValue).toLowerCase(); }, null);
  var rgb = safe(function () {
    return { red: __round2(sc.rgb.red), green: __round2(sc.rgb.green), blue: __round2(sc.rgb.blue) };
  }, null);
  var hsb = safe(function () {
    return { hue: __round2(sc.hsb.hue), saturation: __round2(sc.hsb.saturation), brightness: __round2(sc.hsb.brightness) };
  }, null);
  var cmyk = safe(function () {
    return {
      cyan: __round2(sc.cmyk.cyan),
      magenta: __round2(sc.cmyk.magenta),
      yellow: __round2(sc.cmyk.yellow),
      black: __round2(sc.cmyk.black)
    };
  }, null);
  var lab = safe(function () {
    var lb = sc.lab;
    var lv = (lb.l !== undefined) ? lb.l : lb.L;
    var av = (lb.a !== undefined) ? lb.a : lb.A;
    var bv = (lb.b !== undefined) ? lb.b : lb.B;
    return { l: __round2(lv), a: __round2(av), b: __round2(bv) };
  }, null);
  var gray = safe(function () { return __round2(sc.gray.gray); }, null);
  return {
    model: safe(function () { return __enum(sc.model, "ColorModel."); }, null),
    hex: hex,
    rgb: rgb,
    hsb: hsb,
    cmyk: cmyk,
    lab: lab,
    gray: gray
  };
}
function __amBlendMode(name, allowFillOnly) {
  var k = String(name || "normal").replace(/[^a-zA-Z]/g, "").toLowerCase();
  if (k == "add") k = "lineardodge";
  if (k == "lineardodgeadd") k = "lineardodge";
  if (k == "colorblend") k = "color";
  if (!allowFillOnly && (k == "behind" || k == "clear")) {
    throw new Error("Blend mode '" + name + "' is only valid for fill/stroke operations");
  }
  var cMap = {
    normal: "Nrml",
    dissolve: "Dslv",
    behind: "Bhnd",
    clear: "Clr ",
    darken: "Drkn",
    multiply: "Mltp",
    colorburn: "CBrn",
    lighten: "Lghn",
    screen: "Scrn",
    colordodge: "CDdg",
    overlay: "Ovrl",
    softlight: "SftL",
    hardlight: "HrdL",
    difference: "Dfrn",
    exclusion: "Xclu",
    hue: "H   ",
    saturation: "Strt",
    color: "Clr ",
    luminosity: "Lmns"
  };
  var sMap = {
    linearburn: "linearBurn",
    darkercolor: "darkerColor",
    lineardodge: "linearDodge",
    lightercolor: "lighterColor",
    vividlight: "vividLight",
    linearlight: "linearLight",
    pinlight: "pinLight",
    hardmix: "hardMix",
    subtract: "blendSubtraction",
    divide: "blendDivide"
  };
  if (cMap.hasOwnProperty(k)) return cTID(cMap[k]);
  if (sMap.hasOwnProperty(k)) return sTID(sMap[k]);
  throw new Error("Unknown blend_mode: " + name);
}
function __saveWebP(fileObj, quality, lossless) {
  var doc = app.activeDocument;
  if (__px(doc.width) > 16383 || __px(doc.height) > 16383) {
    throw new Error("WebP format supports maximum 16383x16383 px");
  }
  var wf = new ActionDescriptor();
  wf.putEnumerated(sTID("compression"), sTID("WebPCompression"), sTID(lossless ? "compressionLossless" : "compressionLossy"));
  if (!lossless) wf.putInteger(sTID("quality"), Math.round(Number(quality)));
  wf.putBoolean(sTID("includeXMPData"), false);
  wf.putBoolean(sTID("includeEXIFData"), false);
  wf.putBoolean(sTID("includePsExtras"), false);
  var desc = new ActionDescriptor();
  desc.putObject(cTID("As  "), sTID("WebPFormat"), wf);
  desc.putPath(cTID("In  "), fileObj);
  desc.putBoolean(cTID("Cpy "), true);
  executeAction(cTID("save"), desc, DialogModes.NO);
}
function __targetLayerIds(d) {
  var ids = [], i;
  try {
    var r = new ActionReference();
    r.putProperty(cTID("Prpr"), sTID("targetLayersIDs"));
    r.putEnumerated(cTID("Dcmn"), cTID("Ordn"), cTID("Trgt"));
    var desc = executeActionGet(r);
    if (desc.hasKey(sTID("targetLayersIDs"))) {
      var list = desc.getList(sTID("targetLayersIDs"));
      for (i = 0; i < list.count; i++) {
        ids.push(list.getReference(i).getIdentifier(cTID("Lyr ")));
      }
    }
  } catch (_) {}
  if (!ids.length) {
    try { if (d.activeLayer) ids.push(d.activeLayer.id); } catch (_) {}
  }
  return ids;
}
function __layerPath(l, d) {
  var parts = [l.name], cur = l.parent;
  while (cur && cur != d) {
    parts.unshift(cur.name);
    cur = cur.parent;
  }
  return parts.join("/");
}
function __getLayerDescProp(id, propTID) {
  try {
    var r = new ActionReference();
    r.putProperty(cTID("Prpr"), propTID);
    r.putIdentifier(cTID("Lyr "), id);
    var d = executeActionGet(r);
    return d.hasKey(propTID) ? d : null;
  } catch (_) {
    return null;
  }
}
function __layerDetails(l, d) {
  function safe(fn, fb) { try { return fn(); } catch (_) { return fb; } }
  var b = l.bounds;
  var isGroup = (l.typename == "LayerSet");
  var kind = isGroup ? "group" : __enum(l.kind, "LayerKind.");
  var out = {
    id: l.id,
    name: l.name,
    path: __layerPath(l, d),
    layer_class: String(l.typename),
    kind: kind,
    is_active: safe(function () { return d.activeLayer.id === l.id; }, false),
    visible: !!l.visible,
    opacity: Math.round(l.opacity * 10) / 10,
    blend_mode: __enum(l.blendMode, "BlendMode."),
    bounds: {
      left: __px(b[0]), top: __px(b[1]), right: __px(b[2]), bottom: __px(b[3]),
      width: __px(b[2]) - __px(b[0]), height: __px(b[3]) - __px(b[1])
    },
    bounds_no_effects: safe(function () {
      var bne = l.boundsNoEffects;
      return {
        left: __px(bne[0]), top: __px(bne[1]), right: __px(bne[2]), bottom: __px(bne[3]),
        width: __px(bne[2]) - __px(bne[0]), height: __px(bne[3]) - __px(bne[1])
      };
    }, null)
  };
  if (isGroup) {
    out.child_count = l.layers.length;
    out.locks = { all: !!l.allLocked, pixels: null, position: null, transparent_pixels: null };
  } else {
    out.is_background = !!l.isBackgroundLayer;
    out.fill_opacity = Math.round(l.fillOpacity * 10) / 10;
    out.clipped = !!l.grouped;
    out.locks = {
      all: !!l.allLocked,
      pixels: safe(function () { return !!l.pixelsLocked; }, false),
      position: safe(function () { return !!l.positionLocked; }, false),
      transparent_pixels: safe(function () { return !!l.transparentPixelsLocked; }, false)
    };
  }
  out.linked_layers = safe(function () {
    var ll = l.linkedLayers, arr = [], i;
    if (ll && ll.length) {
      for (i = 0; i < ll.length; i++) arr.push({ id: ll[i].id, name: ll[i].name });
    }
    return arr;
  }, []);
  var hasUM = __getBool(l.id, "hasUserMask");
  var hasVM = __getBool(l.id, "hasVectorMask");
  out.masks = {
    has_user_mask: hasUM,
    user_mask_enabled: hasUM ? __getBool(l.id, "userMaskEnabled") : null,
    user_mask_linked: hasUM ? __getBool(l.id, "userMaskLinked") : null,
    has_vector_mask: hasVM,
    vector_mask_enabled: hasVM ? __getBool(l.id, "vectorMaskEnabled") : null,
    vector_mask_linked: hasVM ? __getBool(l.id, "vectorMaskLinked") : null
  };
  if (!isGroup && l.kind == LayerKind.TEXT) {
    out.text_info = __textInfo(l, d);
  }
  if (!isGroup && l.kind == LayerKind.SMARTOBJECT) {
    out.smart_object = safe(function () {
      var soWrap = __getLayerDescProp(l.id, sTID("smartObject"));
      var moreWrap = __getLayerDescProp(l.id, sTID("smartObjectMore"));
      var so = soWrap ? soWrap.getObjectValue(sTID("smartObject")) : null;
      var more = moreWrap ? moreWrap.getObjectValue(sTID("smartObjectMore")) : null;
      var info = {
        file_reference: null,
        linked: false,
        link_path: null,
        placed: null,
        original_size: null,
        resolution: null,
        smart_filters: []
      };
      if (so) {
        if (so.hasKey(sTID("fileReference"))) info.file_reference = safe(function () { return so.getString(sTID("fileReference")); }, null);
        if (so.hasKey(sTID("linked"))) info.linked = safe(function () { return so.getBoolean(sTID("linked")); }, false);
        if (so.hasKey(sTID("link"))) info.link_path = safe(function () { return so.getPath(sTID("link")).fsName; }, null);
        if (so.hasKey(sTID("placed"))) info.placed = safe(function () { return app.typeIDToStringID(so.getEnumerationValue(sTID("placed"))); }, null);
      }
      if (more) {
        if (more.hasKey(sTID("size"))) {
          info.original_size = safe(function () {
            var sz = more.getObjectValue(sTID("size"));
            return {
              width: __round2(sz.getDouble(cTID("Wdth"))),
              height: __round2(sz.getDouble(cTID("Hght")))
            };
          }, null);
        }
        if (more.hasKey(sTID("resolution"))) {
          info.resolution = safe(function () {
            var rt = more.getType(sTID("resolution"));
            if (rt == DescValueType.UNITDOUBLE) return __round2(more.getUnitDoubleValue(sTID("resolution")));
            return __round2(more.getDouble(sTID("resolution")));
          }, null);
        }
      }
      var fxKey = sTID("filterFX"), fxList = null;
      if (so && so.hasKey(fxKey) && so.getType(fxKey) == DescValueType.LISTTYPE) {
        fxList = so.getList(fxKey);
      } else if (more && more.hasKey(fxKey) && more.getType(fxKey) == DescValueType.LISTTYPE) {
        fxList = more.getList(fxKey);
      } else {
        var fxWrap = __getLayerDescProp(l.id, fxKey);
        if (fxWrap && fxWrap.getType(fxKey) == DescValueType.LISTTYPE) {
          fxList = fxWrap.getList(fxKey);
        } else {
          safe(function () {
            var lr = new ActionReference();
            lr.putIdentifier(cTID("Lyr "), l.id);
            var ld = executeActionGet(lr);
            if (ld.hasKey(fxKey) && ld.getType(fxKey) == DescValueType.LISTTYPE) fxList = ld.getList(fxKey);
            else if (ld.hasKey(sTID("smartObject"))) {
              var lso = ld.getObjectValue(sTID("smartObject"));
              if (lso.hasKey(fxKey) && lso.getType(fxKey) == DescValueType.LISTTYPE) fxList = lso.getList(fxKey);
            }
          }, null);
        }
      }
      if (fxList) {
        var fi;
        for (fi = 0; fi < fxList.count; fi++) {
          var fxItem = fxList.getObjectValue(fi);
          var fxName = "Filter";
          if (fxItem.hasKey(cTID("Nm  "))) fxName = safe(function () { return fxItem.getString(cTID("Nm  ")); }, "Filter");
          else if (fxItem.hasKey(sTID("name"))) fxName = safe(function () { return fxItem.getString(sTID("name")); }, "Filter");
          var fxEn = true;
          if (fxItem.hasKey(cTID("enab"))) fxEn = safe(function () { return fxItem.getBoolean(cTID("enab")); }, true);
          else if (fxItem.hasKey(sTID("enabled"))) fxEn = safe(function () { return fxItem.getBoolean(sTID("enabled")); }, true);
          info.smart_filters.push({ name: fxName, enabled: fxEn });
        }
      }
      return info;
    }, null);
  }
  out.layer_styles = safe(function () {
    var lefxWrap = __getLayerDescProp(l.id, cTID("Lefx"));
    if (!lefxWrap) return { has_styles: false, master_enabled: false, effects: [] };
    var lefx = lefxWrap.getObjectValue(cTID("Lefx"));
    var master = lefx.hasKey(sTID("masterFXSwitch")) ? lefx.getBoolean(sTID("masterFXSwitch")) : __getBool(l.id, "layerFXVisible");
    var scl = lefx.hasKey(cTID("Scl ")) ? safe(function () { return __round2(lefx.getUnitDoubleValue(cTID("Scl "))); }, null) : null;
    var effects = [], idx, j;
    for (idx = 0; idx < lefx.count; idx++) {
      var key = lefx.getKey(idx);
      var kName = "";
      try { kName = app.typeIDToStringID(key); } catch (_) {}
      if (!kName) { try { kName = app.typeIDToCharID(key); } catch (_) { kName = String(key); } }
      if (kName == "masterFXSwitch" || kName == "scale" || kName == "Scl ") continue;
      var vt = lefx.getType(key);
      if (vt == DescValueType.OBJECTTYPE) {
        var sub = lefx.getObjectValue(key);
        var en = sub.hasKey(cTID("enab")) ? safe(function () { return sub.getBoolean(cTID("enab")); }, true) : true;
        effects.push({ type: kName, enabled: en });
      } else if (vt == DescValueType.LISTTYPE) {
        var lst = lefx.getList(key);
        for (j = 0; j < lst.count; j++) {
          var subItem = lst.getObjectValue(j);
          var enItem = subItem.hasKey(cTID("enab")) ? safe(function () { return subItem.getBoolean(cTID("enab")); }, true) : true;
          effects.push({ type: kName, enabled: enItem });
        }
      }
    }
    var res = { has_styles: true, master_enabled: !!master, effects: effects };
    if (scl !== null) res.scale = scl;
    return res;
  }, { has_styles: false, master_enabled: false, effects: [] });
  if (!isGroup) {
    var adjKinds = {
      levels: 1, curves: 1, colorbalance: 1, brightnesscontrast: 1, huesaturation: 1,
      selectivecolor: 1, channelmixer: 1, gradientmap: 1, inversion: 1, threshold: 1,
      posterize: 1, photofilter: 1, exposure: 1, blackandwhite: 1, vibrance: 1, colorlookup: 1
    };
    if (adjKinds.hasOwnProperty(kind)) {
      out.adjustment = { adjustment_kind: kind };
    } else if (kind == "solidfill" || kind == "gradientfill" || kind == "patternfill") {
      var fillObj = { fill_kind: kind };
      if (kind == "solidfill") {
        fillObj.color = safe(function () {
          var adjWrap = __getLayerDescProp(l.id, sTID("adjustment"));
          if (!adjWrap) return null;
          var lst = adjWrap.getList(sTID("adjustment"));
          if (!lst.count) return null;
          var item = lst.getObjectValue(0);
          if (!item.hasKey(cTID("Clr "))) return null;
          var c = item.getObjectValue(cTID("Clr "));
          return [
            Math.round(c.getDouble(cTID("Rd  "))),
            Math.round(c.getDouble(cTID("Grn "))),
            Math.round(c.getDouble(cTID("Bl  ")))
          ];
        }, null);
      }
      out.fill_layer = fillObj;
    }
  }
  return out;
}
