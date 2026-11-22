'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { createClient, createHost, literal } = require('../cep/client.js');

function stripStringsAndComments(source) {
  let out = '';
  let i = 0;
  while (i < source.length) {
    const ch = source[i];
    const next = source[i + 1];
    if (ch === '/' && next === '/') {
      while (i < source.length && source[i] !== '\n') i++;
      out += ' ';
      continue;
    }
    if (ch === '/' && next === '*') {
      i += 2;
      while (i < source.length && !(source[i] === '*' && source[i + 1] === '/')) i++;
      i += 2;
      out += ' ';
      continue;
    }
    if (ch === '"' || ch === "'") {
      const q = ch;
      i++;
      while (i < source.length) {
        if (source[i] === '\\') { i += 2; continue; }
        if (source[i] === q) { i++; break; }
        i++;
      }
      out += '""';
      continue;
    }
    if (ch === '/' && !/[)\w$\]]/.test((out.trimEnd().slice(-1)) || '')) {
      // Regex literal heuristic
      i++;
      let inClass = false;
      while (i < source.length) {
        if (source[i] === '\\') { i += 2; continue; }
        if (source[i] === '[') inClass = true;
        else if (source[i] === ']') inClass = false;
        else if (source[i] === '/' && !inClass) { i++; break; }
        i++;
      }
      while (i < source.length && /[gimsuy]/.test(source[i])) i++;
      out += '//';
      continue;
    }
    out += ch;
    i++;
  }
  return out;
}

function host(options = {}) {
  const winMode = options.winMode !== false;
  const files = Object.create(null);
  const missingParents = new Set(options.missingParents || []);
  const events = [];
  const commands = [];
  const old = { render: true, numOutputModules: 1, templates: ['Best Settings'], outputModule: () => ({ templates: ['Lossless', 'H.264', 'Sequence'] }) };
  const old2 = { render: false };

  function normKey(p) {
    const s = String(p).replace(/\\/g, '/');
    return winMode ? s.toLowerCase() : s;
  }

  function formatFsName(p) {
    if (options.windowsFsName) {
      return String(p).replace(/\//g, '\\');
    }
    return String(p);
  }

  function File(rawName) {
    const raw = String(rawName);
    this.fsName = formatFsName(raw);
    const segments = raw.split(/[\\/]/);
    this.name = segments[segments.length - 1];
    const parentRaw = segments.slice(0, -1).join('/');
    this.parent = {
      exists: !missingParents.has(normKey(parentRaw)),
    };
    this.remove = () => {
      const key = normKey(raw);
      if (files[key]) {
        delete files[key];
        return true;
      }
      return false;
    };
    Object.defineProperty(this, 'exists', {
      get: () => !!files[normKey(raw)],
    });
    Object.defineProperty(this, 'length', {
      get: () => files[normKey(raw)] || 0,
    });
  }

  function AVItem() {}
  function CompItem() {}
  CompItem.prototype = Object.create(AVItem.prototype);
  function FootageItem() {}
  FootageItem.prototype = Object.create(AVItem.prototype);
  function AVLayer() {}
  function TextLayer() {}
  TextLayer.prototype = Object.create(AVLayer.prototype);
  function ShapeLayer() {}
  ShapeLayer.prototype = Object.create(AVLayer.prototype);
  function CameraLayer() {}
  function LightLayer() {}

  const PropertyType = { PROPERTY: 6212, INDEXED_GROUP: 6213, NAMED_GROUP: 6214 };
  const PropertyValueType = { OneD: 6417, TwoD: 6415, TwoD_SPATIAL: 6416, ThreeD: 6413, ThreeD_SPATIAL: 6414, COLOR: 6418, NO_VALUE: 6412 };
  const KeyframeInterpolationType = { LINEAR: 6612, BEZIER: 6613, HOLD: 6614 };
  const ParagraphJustification = {
    LEFT_JUSTIFY: 7413,
    CENTER_JUSTIFY: 7414,
    RIGHT_JUSTIFY: 7415,
    FULL_JUSTIFY_LASTLINE_LEFT: 7416,
    FULL_JUSTIFY_LASTLINE_CENTER: 7417,
    FULL_JUSTIFY_LASTLINE_RIGHT: 7418,
    FULL_JUSTIFY_LASTLINE_FULL: 7419,
  };
  const BlendingMode = { NORMAL: 5212, MULTIPLY: 5216, SCREEN: 5223, ADD: 5220, OVERLAY: 5227 };

  function makeProp(name, initialValue, pvt, extra = {}) {
    const prop = {
      name,
      propertyType: PropertyType.PROPERTY,
      propertyValueType: pvt,
      value: initialValue,
      numKeys: 0,
      keys: [],
      expression: '',
      expressionEnabled: false,
      expressionError: '',
      canVaryOverTime: extra.canVaryOverTime !== false,
      canSetExpression: extra.canSetExpression !== false,
      dimensionsSeparated: !!extra.dimensionsSeparated,
      setValue(v) { this.value = v; },
      setValueAtTime(t, v) {
        this.value = v;
        this.keys.push({ time: t, value: v, interpolation: KeyframeInterpolationType.LINEAR });
        this.numKeys = this.keys.length;
      },
      nearestKeyIndex(t) {
        if (!this.keys.length) return 0;
        let best = 1;
        let bestDist = Math.abs(this.keys[0].time - t);
        for (let i = 1; i < this.keys.length; i++) {
          const d = Math.abs(this.keys[i].time - t);
          if (d < bestDist) { best = i + 1; bestDist = d; }
        }
        return best;
      },
      keyTime(idx) { return this.keys[idx - 1].time; },
      keyValue(idx) { return this.keys[idx - 1].value; },
      setInterpolationTypeAtKey(idx, type) { this.keys[idx - 1].interpolation = type; },
    };
    return prop;
  }

  function makeLayer(index, name, ctor = AVLayer, opts = {}) {
    const layer = new ctor();
    const posVal = opts.pos3 ? [1, 2, 0] : [1, 2];
    const scaleVal = opts.pos3 ? [100, 100, 100] : [100, 100];
    const props = {
      'ADBE Anchor Point': makeProp('Anchor Point', [0, 0], PropertyValueType.TwoD_SPATIAL),
      'ADBE Position': makeProp('Position', posVal, opts.pos3 ? PropertyValueType.ThreeD_SPATIAL : PropertyValueType.TwoD_SPATIAL),
      'ADBE Scale': makeProp('Scale', scaleVal, opts.pos3 ? PropertyValueType.ThreeD : PropertyValueType.TwoD),
      'ADBE Rotate Z': makeProp('Rotation', 0, PropertyValueType.OneD),
      'ADBE Opacity': makeProp('Opacity', 100, PropertyValueType.OneD),
    };
    const effects = [];
    const effectParade = (ctor === CameraLayer || ctor === LightLayer) ? null : {
      propertyType: PropertyType.INDEXED_GROUP,
      get numProperties() { return effects.length; },
      canAddProperty(effName) { return effName !== 'Unknown Effect'; },
      addProperty(effName) {
        const params = {
          Blurriness: makeProp('Blurriness', 0, PropertyValueType.OneD),
          'Repeat Edge Pixels': makeProp('Repeat Edge Pixels', false, PropertyValueType.OneD),
        };
        const eff = {
          name: effName,
          matchName: 'ADBE ' + effName,
          enabled: true,
          propertyIndex: effects.length + 1,
          numProperties: Object.keys(params).length,
          property: (k) => params[k] || null,
          params,
        };
        effects.push(eff);
        return eff;
      },
      property: (idx) => effects[idx - 1] || null,
    };
    const textDocProp = ctor === TextLayer ? {
      propertyType: PropertyType.PROPERTY,
      value: {
        text: opts.text || '',
        font: 'ArialMT',
        fontSize: 48,
        fillColor: [1, 1, 1],
        justification: ParagraphJustification.LEFT_JUSTIFY,
      },
      setValue(d) { this.value = d; },
    } : null;

    Object.assign(layer, {
      index,
      name,
      enabled: true,
      solo: false,
      shy: false,
      locked: !!opts.locked,
      threeDLayer: !!opts.threeD,
      startTime: 0,
      inPoint: 0,
      outPoint: 2,
      parent: null,
      source: opts.source || null,
      blendingMode: (ctor === CameraLayer || ctor === LightLayer) ? undefined : BlendingMode.NORMAL,
      _props: props,
      _effects: effects,
      property(key) {
        if (key === 'ADBE Transform Group') return { propertyType: PropertyType.NAMED_GROUP, property: (k) => props[k] || null };
        if (key === 'ADBE Effect Parade') return effectParade;
        if (key === 'ADBE Text Properties' && textDocProp) return { propertyType: PropertyType.NAMED_GROUP, property: (k) => (k === 'ADBE Text Document' ? textDocProp : null) };
        return null;
      },
      moveBefore(target) {
        const fromIdx = layerList.indexOf(layer);
        layerList.splice(fromIdx, 1);
        const toIdx = layerList.indexOf(target);
        layerList.splice(toIdx, 0, layer);
        reindexLayers();
      },
      moveAfter(target) {
        const fromIdx = layerList.indexOf(layer);
        layerList.splice(fromIdx, 1);
        const toIdx = layerList.indexOf(target);
        layerList.splice(toIdx + 1, 0, layer);
        reindexLayers();
      },
      remove() {
        const idx = layerList.indexOf(layer);
        if (idx !== -1) layerList.splice(idx, 1);
        reindexLayers();
      },
    });
    return layer;
  }

  const layerList = [];
  function reindexLayers() {
    for (let i = 0; i < layerList.length; i++) layerList[i].index = i + 1;
  }

  const comp = new CompItem();
  const baseLayer = makeLayer(1, 'Layer', AVLayer, { source: { id: 9 } });
  layerList.push(baseLayer);

  Object.assign(comp, {
    id: 7,
    name: 'Comp',
    width: 1920,
    height: 1080,
    pixelAspect: 1,
    duration: 2,
    frameRate: 25,
    workAreaStart: 0,
    workAreaDuration: 2,
    bgColor: [0, 0, 0],
    layer: (idx) => layerList[idx - 1],
    saveFrameToPng(time, file) {
      events.push(['saveFrameToPng', time, file.fsName]);
      if (!options.failExportPng) {
        files[normKey(file.fsName)] = 512;
      }
    },
    layers: {
      add(source) {
        const l = makeLayer(layerList.length + 1, source.name || 'New Layer', AVLayer, { source });
        layerList.push(l);
        return l;
      },
      addText(content) {
        const l = makeLayer(layerList.length + 1, content.slice(0, 20), TextLayer, { text: content, pos3: true });
        layerList.push(l);
        return l;
      },
      addBoxText(size, content) {
        const l = makeLayer(layerList.length + 1, content.slice(0, 20), TextLayer, { text: content, pos3: true });
        l._boxSize = size;
        layerList.push(l);
        return l;
      },
      addSolid(color, name, w, h, pa, dur) {
        const src = { id: 50 + layerList.length, name };
        const l = makeLayer(layerList.length + 1, name, AVLayer, { source: src });
        l._solid = { color, w, h, pa, dur };
        layerList.push(l);
        return l;
      },
    },
  });
  Object.defineProperty(comp, 'numLayers', {
    get: () => layerList.length,
  });

  const extraItems = [comp];
  const queue = {
    numItems: 2,
    rendering: false,
    item: (i) => [old, old2][i - 1],
    items: {
      add() {
        const om = {
          templates: ['Lossless', 'H.264', 'Sequence'],
          format: options.defaultFormat || 'QuickTime',
          formatKey: options.formatKey || 'Format',
          applyTemplate(name) {
            if (name === 'Sequence') this.format = 'PNG Sequence';
            else if (name === 'AVI') this.format = 'AVI';
            else if (name === 'H.264') this.format = 'H.264';
            else if (name === 'MXF') this.format = 'MXF OP1a';
            else if (name === 'Audio') this.format = 'WAV';
            else this.format = 'QuickTime';
          },
          getSettings() {
            return { [this.formatKey]: this.format };
          },
        };
        if (options.omRewriteName) {
          let storedFile;
          Object.defineProperty(om, 'file', {
            get: () => storedFile,
            set: (f) => {
              storedFile = new File(String(f.fsName).replace(/\.mov$/i, '_[####].mov'));
            },
          });
        }
        const rq = {
          status: 1,
          render: true,
          numOutputModules: 1,
          templates: ['Best Settings', 'Draft Settings'],
          outputModule: () => om,
          remove() { events.push('remove'); },
        };
        queue.current = rq;
        return rq;
      },
    },
    render() {
      assert.equal(old.render, false);
      assert.equal(old2.render, false);
      events.push('render');
      if (queue.throwRender) throw new Error('render failed');
      const f = queue.current.outputModule().file;
      files[normKey(f.fsName)] = 128;
      queue.current.status = 2;
    },
  };

  const app = {
    version: '25.0',
    beginUndoGroup() { events.push('begin'); },
    endUndoGroup() { events.push('end'); },
    findMenuCommandId(name) {
      if (options.zeroMenuCommandId) return 0;
      return name === 'Redo' ? 2035 : 16;
    },
    executeCommand(id) {
      commands.push(id);
      if (options.throwUndo) throw new Error('undo failed');
    },
    project: {
      get numItems() { return extraItems.length; },
      item: (i) => extraItems[i - 1],
      renderQueue: queue,
      file: null,
      save(f) { files[normKey(f.fsName)] = 100; },
      items: {
        addComp(name, w, h, pa, d, fps) {
          const nc = Object.assign(new CompItem(), { id: 8 + extraItems.length, name, width: w, height: h, pixelAspect: pa, duration: d, frameRate: fps });
          extraItems.push(nc);
          return nc;
        },
      },
    },
  };

  const ctx = vm.createContext({
    app,
    $: { os: winMode ? 'Windows 10/64' : 'Macintosh OS X' },
    File,
    CompItem,
    FootageItem,
    AVItem,
    AVLayer,
    TextLayer,
    ShapeLayer,
    CameraLayer,
    LightLayer,
    PropertyType,
    PropertyValueType,
    KeyframeInterpolationType,
    ParagraphJustification,
    BlendingMode,
    ImportOptions: function (f) { this.file = f; },
    RQItemStatus: { DONE: 2 },
    GetSettingsFormat: { STRING: 1 },
    JSON: undefined,
  });

  for (const f of ['json.jsx', 'dispatcher.jsx']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../cep/jsx', f), 'utf8'), ctx);
  }
  const call = (operation, args = {}, expires_at = Date.now() / 1000 + 60) =>
    JSON.parse(ctx.AEMCP.dispatch(JSON.stringify({ operation, args, expires_at })));

  return {
    ctx,
    call,
    files,
    normKey,
    events,
    commands,
    queue,
    old,
    old2,
    comp,
    layerList,
    makeLayer,
    properties: baseLayer._props,
    app,
    extraItems,
    CameraLayer,
  };
}

test('ES3 static compatibility checker rejects modern JS in jsx files', () => {
  for (const file of ['json.jsx', 'dispatcher.jsx']) {
    const src = fs.readFileSync(path.join(__dirname, '../cep/jsx', file), 'utf8');
    const code = stripStringsAndComments(src);
    for (const [pattern, label] of [
      [/\b(?:let|const|class)\b/, 'let/const/class'],
      [/=>/, 'arrow function'],
      [/`/, 'template literal'],
      [/\.\.\./, 'spread/rest'],
      [/,\s*[}\]]/, 'trailing comma'],
      [/\bObject\.(?:keys|create|assign|entries|values)\b/, 'ES5+ Object static method'],
      [/\bArray\.isArray\b/, 'Array.isArray'],
      [/\.(?:map|forEach|filter|reduce|indexOf|includes|find|some|every|startsWith|endsWith|trim|at)\s*\(/, 'ES5+ prototype method'],
      [/\bJSON\s*\./, 'native JSON'],
    ]) {
      assert.equal(pattern.test(code), false, `${file} contains forbidden ES5+ construct: ${label}`);
    }
  }
});

test('ES3 codec round trips unicode/escapes without native JSON and rejects executable JSON', () => {
  const { ctx } = host();
  const input = 'quote" slash\\ newline\n tiếng Việt \u2028';
  assert.equal(ctx.AEMCPJSON.parse(ctx.AEMCPJSON.stringify(input)), input);
  for (const raw of ['{"x":1,"x":2}', '{"__proto__":{}}', '(function(){return 1})()', '[1,]', '1e999', '{"a":01}', '"a\n"']) {
    assert.throws(() => ctx.AEMCPJSON.parse(raw));
  }
});

test('read-only calls use explicit IDs, validate bounds/paths, and mutations balance undo', () => {
  const h = host();
  assert.equal(h.call('session_info').data.version, '25.0');
  assert.equal(h.call('project_info').data.items[0].id, 7);
  assert.deepEqual(h.events, []);
  assert.equal(h.call('create_comp', { name: 'A', width: 1920, height: 1080, pixel_aspect: 1, duration: 3, frame_rate: 25 }).data.id, 9);
  assert.deepEqual(h.events, ['begin', 'end']);
  assert.equal(h.call('execute_jsx', { code: 'evil' }).success, false);
  assert.equal(h.call('save_project', { path: 'relative.aep' }).success, false);
  assert.equal(h.call('create_comp', { name: '   ', width: 100, height: 100, pixel_aspect: 1, duration: 1, frame_rate: 25 }).success, false);
  assert.equal(h.call('create_comp', { name: 'a\x7f', width: 100, height: 100, pixel_aspect: 1, duration: 1, frame_rate: 25 }).success, false);
  assert.equal(h.call('save_project', { path: 'C:/dir/out.aep:ads' }).success, false);
  assert.equal(h.call('save_project', { path: 'C:/CON/out.aep' }).success, false);
  assert.equal(h.call('save_project', { path: 'C:/dir/NUL.aep' }).success, false);
  assert.equal(h.call('add_layer', { comp_id: 0, item_id: 7 }).success, false);
  assert.equal(h.call('session_info', {}, 1).success, false);

  // project_info limits
  h.app.project = {
    numItems: 1001,
    item: () => h.comp,
    renderQueue: h.queue,
  };
  assert.equal(h.call('project_info').success, false);
});

test('transform validates all properties before writing and rejects keyframed/locked values', () => {
  const h = host();
  assert.equal(h.call('set_layer_transform', { comp_id: 7, layer_index: 1, position: [9, 8], opacity: 101 }).success, false);
  assert.deepEqual(h.properties['ADBE Position'].value, [1, 2]);
  assert.equal(h.call('set_layer_transform', { comp_id: 7, layer_index: 1, position: [9, 8], opacity: 50 }).data.opacity, 50);
  h.properties['ADBE Position'].numKeys = 1;
  assert.equal(h.call('set_layer_transform', { comp_id: 7, layer_index: 1, position: [9, 8] }).success, false);
});

test('save refuses overwrite by default and requires explicit true', () => {
  const h = host();
  h.files[h.normKey('C:/old.aep')] = 10;
  assert.equal(h.call('save_project', { path: 'C:/old.aep' }).success, false);
  assert.equal(h.call('save_project', { path: 'C:/old.aep', overwrite: true }).data.saved, true);
});

test('render normalizes Windows fsName, validates formats across locales, and skips beginUndoGroup', () => {
  const h = host({ windowsFsName: true, formatKey: 'Formato', defaultFormat: 'H.264' });
  const result = h.call('render_comp', { comp_id: 7, output_path: 'c:/Out/New.mp4' });
  assert.equal(result.success, true);
  assert.equal(result.data.bytes, 128);
  assert.equal(h.old.render, true);
  assert.equal(h.old2.render, false);
  // Excluded from beginUndoGroup / endUndoGroup
  assert.deepEqual(h.events, ['render', 'remove']);

  assert.equal(h.call('render_comp', { comp_id: 7, output_path: 'C:/Out/New.mp4' }).success, false);
  assert.equal(h.call('render_comp', { comp_id: 7, output_path: 'C:/Out/New.png' }).success, false);
  assert.equal(h.call('render_comp', { comp_id: 7, output_path: 'C:/Out/Seq.mov', output_module_template: 'Sequence' }).success, false);

  // Genuine output filename rewrite (e.g. template injects [####]) is still rejected
  const rewritten = host({ omRewriteName: true, windowsFsName: true });
  assert.equal(rewritten.call('render_comp', { comp_id: 7, output_path: 'C:/Out/Clip.mov' }).success, false);

  // Audio-only format rejected
  const audio = host({ defaultFormat: 'WAV' });
  assert.equal(audio.call('render_comp', { comp_id: 7, output_path: 'C:/Out/Clip.mov' }).success, false);
});

test('render restores queue after thrown render, missing file, or non-DONE status', () => {
  for (const mode of ['throw', 'missing', 'cancel']) {
    const h = host();
    if (mode === 'throw') h.queue.throwRender = true;
    else h.queue.render = () => { h.queue.current.status = mode === 'cancel' ? 1 : 2; };
    assert.equal(h.call('render_comp', { comp_id: 7, output_path: 'C:/new.mov' }).success, false);
    assert.equal(h.old.render, true);
    assert.equal(h.old2.render, false);
    assert.ok(h.events.includes('remove'));
  }
});

test('F4.2 R2 tools: export_frame and get_comp_info', () => {
  const h = host({ windowsFsName: true });
  const exp = h.call('export_frame', { comp_id: 7, output_path: 'C:/frames/shot.png', time_seconds: 1.0 });
  assert.equal(exp.success, true);
  assert.equal(exp.data.format, 'png');
  assert.equal(exp.data.bytes, 512);
  assert.equal(exp.data.verified, true);
  assert.equal(h.events.includes('begin'), false);

  // Existing file without overwrite fails; overwrite=true succeeds
  assert.equal(h.call('export_frame', { comp_id: 7, output_path: 'C:/frames/shot.png' }).success, false);
  assert.equal(h.call('export_frame', { comp_id: 7, output_path: 'C:/frames/shot.png', overwrite: true }).success, true);
  assert.equal(h.call('export_frame', { comp_id: 7, output_path: 'C:/frames/shot.jpg' }).success, false);
  assert.equal(h.call('export_frame', { comp_id: 7, output_path: 'C:/frames/shot.png', time_seconds: 5.0, overwrite: true }).success, false);

  // Failure when saveFrameToPng produces no file
  const hFail = host({ failExportPng: true });
  assert.equal(hFail.call('export_frame', { comp_id: 7, output_path: 'C:/frames/fail.png' }).success, false);

  // get_comp_info is read-only
  h.events.length = 0;
  const info = h.call('get_comp_info', { comp_id: 7, include_effects: true, include_keyframes: false });
  assert.equal(info.success, true);
  assert.equal(info.data.num_layers, 1);
  assert.equal(info.data.layers[0].layer_type, 'av');
  assert.deepEqual(h.events, []);
});

test('F4.2 R2 tools: add_text_layer, add_solid_layer, update_layer, delete_layer', () => {
  const h = host();
  const txt = h.call('add_text_layer', {
    comp_id: 7,
    text: 'Line 1\nLine 2',
    name: 'Title',
    font: 'ArialMT',
    font_size: 64,
    color: [1, 0.5, 0],
    justification: 'center',
    position: [960, 540],
  });
  assert.equal(txt.success, true);
  assert.equal(txt.data.layer_type, 'text');
  assert.equal(h.layerList[txt.data.layer_index - 1].property('ADBE Text Properties').property('ADBE Text Document').value.text, 'Line 1\rLine 2');

  const boxTxt = h.call('add_text_layer', { comp_id: 7, text: 'Box', box_size: [400, 200] });
  assert.equal(boxTxt.success, true);
  assert.deepEqual(Array.from(h.layerList[boxTxt.data.layer_index - 1]._boxSize), [400, 200]);

  const solid = h.call('add_solid_layer', { comp_id: 7, name: 'Backdrop', color: [0.1, 0.2, 0.3] });
  assert.equal(solid.success, true);
  assert.equal(solid.data.width, 1920);
  assert.equal(solid.data.height, 1080);

  // update_layer: parenting, cycle guard, timing, lock/unlock, blending_mode, move
  assert.equal(h.call('update_layer', { comp_id: 7, layer_index: 1 }).success, false);
  assert.equal(h.call('update_layer', { comp_id: 7, layer_index: 1, parent_index: 1 }).success, false);
  assert.equal(h.call('update_layer', { comp_id: 7, layer_index: 1, parent_index: 2 }).success, true);
  assert.equal(h.call('update_layer', { comp_id: 7, layer_index: 2, parent_index: 1 }).success, false); // circular!
  assert.equal(h.call('update_layer', { comp_id: 7, layer_index: 1, parent_index: 0 }).success, true);
  assert.equal(h.layerList[0].parent, null);

  assert.equal(h.call('update_layer', { comp_id: 7, layer_index: 1, in_point: 1.5, out_point: 1.5 }).success, false);
  assert.equal(h.call('update_layer', { comp_id: 7, layer_index: 1, move_before: 2, move_after: 3 }).success, false);
  assert.equal(h.call('update_layer', { comp_id: 7, layer_index: 1, blending_mode: 'multiply', locked: true }).success, true);
  assert.equal(h.layerList[0].locked, true);
  // Locked layer rejects further updates unless locked=false
  assert.equal(h.call('update_layer', { comp_id: 7, layer_index: 1, name: 'Blocked' }).success, false);
  assert.equal(h.call('update_layer', { comp_id: 7, layer_index: 1, locked: false, name: 'Unlocked' }).success, true);
  assert.equal(h.layerList[0].name, 'Unlocked');

  // delete_layer locked vs force
  assert.equal(h.call('update_layer', { comp_id: 7, layer_index: 1, locked: true }).success, true);
  assert.equal(h.call('delete_layer', { comp_id: 7, layer_index: 1 }).success, false);
  const del = h.call('delete_layer', { comp_id: 7, layer_index: 1, force: true });
  assert.equal(del.success, true);
  assert.equal(del.data.deleted_name, 'Unlocked');
});

test('F4.2 R2 tools: set_keyframe, set_expression, add_effect, list_output_templates, undo', () => {
  const h = host();
  const kf = h.call('set_keyframe', {
    comp_id: 7,
    layer_index: 1,
    property_path: ['ADBE Transform Group', 'ADBE Opacity'],
    time_seconds: 0.5,
    value: 75,
    interpolation: 'bezier',
  });
  assert.equal(kf.success, true);
  assert.equal(kf.data.num_keys, 1);
  assert.equal(kf.data.key_index, 1);

  // Property group target rejected
  assert.equal(h.call('set_keyframe', { comp_id: 7, layer_index: 1, property_path: ['ADBE Transform Group'], time_seconds: 0, value: 1 }).success, false);

  // set_expression happy + clear + expressionError revert
  const se = h.call('set_expression', {
    comp_id: 7,
    layer_index: 1,
    property_path: ['ADBE Transform Group', 'ADBE Opacity'],
    expression: 'time * 50',
  });
  assert.equal(se.success, true);
  assert.equal(se.data.expression_enabled, true);

  // Simulate AE populating expressionError on bad syntax
  const opProp = h.properties['ADBE Opacity'];
  Object.defineProperty(opProp, 'expression', {
    get() { return this._expr || 'time * 50'; },
    set(v) {
      this._expr = v;
      this.expressionError = v.includes('(((') ? 'Syntax error at line 1' : '';
    },
  });
  const badExpr = h.call('set_expression', {
    comp_id: 7,
    layer_index: 1,
    property_path: ['ADBE Transform Group', 'ADBE Opacity'],
    expression: 'broken (((',
  });
  assert.equal(badExpr.success, false);
  assert.equal(badExpr.outcome_unknown, true);
  assert.equal(opProp._expr, 'time * 50');

  // add_effect happy + unknown effect + camera layer rejection
  const eff = h.call('add_effect', {
    comp_id: 7,
    layer_index: 1,
    effect_name: 'Gaussian Blur',
    parameters: { Blurriness: 15, 'Repeat Edge Pixels': true },
  });
  assert.equal(eff.success, true);
  assert.equal(eff.data.effect_index, 1);
  assert.equal(h.call('add_effect', { comp_id: 7, layer_index: 1, effect_name: 'Unknown Effect' }).success, false);
  h.layerList.push(h.makeLayer(2, 'Cam', h.CameraLayer));
  assert.equal(h.call('add_effect', { comp_id: 7, layer_index: 2, effect_name: 'Gaussian Blur' }).success, false);

  // list_output_templates: existing queue item & empty queue with temp cleanup, no undo group
  h.events.length = 0;
  const tpl = h.call('list_output_templates');
  assert.equal(tpl.success, true);
  assert.deepEqual(tpl.data.output_module_templates, ['Lossless', 'H.264', 'Sequence']);
  assert.deepEqual(h.events, []);

  h.queue.numItems = 0;
  const tplEmpty = h.call('list_output_templates');
  assert.equal(tplEmpty.success, true);
  assert.deepEqual(h.events, ['remove']);

  // undo: no beginUndoGroup, uses findMenuCommandId & fallback 16/2035
  h.events.length = 0;
  const u = h.call('undo', { action: 'undo', steps: 2 });
  assert.equal(u.success, true);
  assert.deepEqual(h.commands, [16, 16]);
  assert.deepEqual(h.events, []);

  const hFallback = host({ zeroMenuCommandId: true });
  const r = hFallback.call('undo', { action: 'redo', steps: 1 });
  assert.equal(r.success, true);
  assert.equal(r.data.command_id, 2035);

  const hUndoFail = host({ throwUndo: true });
  const uf = hUndoFail.call('undo', { action: 'undo', steps: 1 });
  assert.equal(uf.success, false);
  assert.equal(uf.outcome_unknown, true);
});

test('host evalScript serializes hostile data as literals and loads only packaged files', async () => {
  const scripts = [];
  const evil = '");app.quit();//\u2028';
  const cep = {
    getSystemPath: () => 'file:///C:/panel',
    evalScript: (script, cb) => {
      scripts.push(script);
      cb(scripts.length === 1 ? 'ready' : '{"success":true}');
    },
  };
  const h = createHost(cep);
  await h.load();
  await h.dispatch({ operation: 'create_comp', args: { name: evil } });
  assert.ok(scripts[0].includes('C:/panel/jsx/json.jsx'));
  let captured;
  vm.runInNewContext(scripts[1], { AEMCP: { dispatch: (x) => { captured = x; } } });
  assert.equal(JSON.parse(captured).args.name, evil);
  assert.ok(literal('\u2028').includes('\\u2028'));
});

test('panel retains receipt through lost ACK and reconnect, never redispatches duplicate', async () => {
  let calls = 0;
  let posts = 0;
  let fail = true;
  const job = { id: 'j1', operation: 'create_comp', args: {}, expires_at: Date.now() / 1000 + 60 };
  const client = createClient({
    dispatch: async () => { calls++; return { success: true, data: { id: 8 } }; },
    schedule: () => 1,
    cancel: () => {},
    transport: async (route, token, body) => {
      if (route === '/health') return { success: true, protocol: 1, app: 'aftereffects' };
      if (route === '/next') return { job };
      posts++;
      assert.equal(body.id, 'j1');
      assert.equal(body.result.success, true);
      if (fail) { fail = false; throw null; }
      return { success: true };
    },
  });
  assert.equal(await client.connect('01234567890123456789012345678901'), true);
  await client.tick();
  client.disconnect();
  assert.equal(await client.connect('01234567890123456789012345678901'), true);
  await client.tick();
  await client.tick();
  assert.equal(calls, 1);
  assert.equal(posts, 3);
  client.disconnect();
});

test('panel handles 2000+ receipts without permanent disconnect deadlock', async () => {
  let idx = 0;
  let disconnects = 0;
  const statuses = [];
  const client = createClient({
    dispatch: async (job) => ({ success: true, data: { id: job.id } }),
    schedule: () => 1,
    cancel: () => {},
    status: (msg, running) => { if (msg) statuses.push({ msg, running }); if (!running && msg && msg.includes('ngắt')) disconnects++; },
    transport: async (route) => {
      if (route === '/health') return { success: true, protocol: 1, app: 'aftereffects' };
      if (route === '/next') { idx++; return { job: { id: 'job_' + idx, expires_at: Date.now() / 1000 + 60 } }; }
      return { success: true };
    },
  });
  assert.equal(await client.connect('01234567890123456789012345678901'), true);
  for (let i = 0; i < 2050; i++) {
    await client.tick();
  }
  assert.equal(idx, 2050);
  assert.equal(disconnects, 0);
  client.disconnect();
  // Reconnecting after 2000+ jobs still succeeds cleanly
  assert.equal(await client.connect('01234567890123456789012345678901'), true);
  client.disconnect();
});

test('panel drops stale pending on unknown_job/conflicting_result and retries state_write_failed', async () => {
  for (const code of ['unknown_job', 'conflicting_result']) {
    let calls = 0;
    let resultPosts = 0;
    let nextCalls = 0;
    const client = createClient({
      dispatch: async () => { calls++; return { success: true, data: { ok: 1 } }; },
      schedule: () => 1,
      cancel: () => {},
      transport: async (route) => {
        if (route === '/health') return { success: true, protocol: 1, app: 'aftereffects' };
        if (route === '/next') {
          nextCalls++;
          return nextCalls === 1 ? { job: { id: 'j_stale', expires_at: Date.now() / 1000 + 60 } } : { job: null };
        }
        resultPosts++;
        return { success: false, error: { code, message: 'rejected' } };
      },
    });
    await client.connect('01234567890123456789012345678901');
    await client.tick();
    await client.tick();
    assert.equal(calls, 1);
    assert.equal(resultPosts, 1);
    assert.equal(nextCalls, 2);
    client.disconnect();
  }

  // state_write_failed MUST retain pending and retry without re-dispatching
  let calls = 0;
  let posts = 0;
  const client = createClient({
    dispatch: async () => { calls++; return { success: true, data: { ok: 1 } }; },
    schedule: () => 1,
    cancel: () => {},
    transport: async (route) => {
      if (route === '/health') return { success: true, protocol: 1, app: 'aftereffects' };
      if (route === '/next') return { job: { id: 'j_retry', expires_at: Date.now() / 1000 + 60 } };
      posts++;
      return posts === 1 ? { success: false, error: { code: 'state_write_failed', message: 'disk full' } } : { success: true };
    },
  });
  await client.connect('01234567890123456789012345678901');
  await client.tick();
  await client.tick();
  assert.equal(calls, 1);
  assert.equal(posts, 2);
  client.disconnect();
});

test('panel expiration and rejection receipts include outcome_unknown and polling stays serial', async () => {
  for (const expired of [true, false]) {
    let calls = 0;
    let body;
    const client = createClient({
      dispatch: () => { calls++; return Promise.reject(undefined); },
      schedule: () => 1,
      cancel: () => {},
      transport: async (route, token, value) =>
        route === '/health'
          ? { success: true, protocol: 1, app: 'aftereffects' }
          : route === '/next'
          ? { job: { id: 'x', expires_at: expired ? 1 : Date.now() / 1000 + 60 } }
          : ((body = value), { success: true }),
    });
    await client.connect('01234567890123456789012345678901');
    await Promise.all([client.tick(), client.tick()]);
    assert.equal(calls, expired ? 0 : 1);
    assert.equal(body.result.success, false);
    assert.equal(body.result.error.code, expired ? 'expired' : 'host_error');
    assert.equal(body.result.outcome_unknown, !expired);
    client.disconnect();
  }
});

test('disconnect during claimed next retains cancellation and requires original token', async () => {
  let release;
  let calls = 0;
  let posted;
  const secret = '01234567890123456789012345678901';
  const waiting = new Promise((resolve) => { release = resolve; });
  const client = createClient({
    dispatch: () => { calls++; return { success: true }; },
    schedule: () => 1,
    cancel: () => {},
    transport: async (route, token, body) =>
      route === '/health'
        ? { success: true, protocol: 1, app: 'aftereffects' }
        : route === '/next'
        ? waiting
        : ((posted = body), { success: true }),
  });
  await client.connect(secret);
  const tick = client.tick();
  await Promise.resolve();
  client.disconnect();
  release({ job: { id: 'claimed', expires_at: Date.now() / 1000 + 60 } });
  await tick;
  await assert.rejects(client.connect('abcdefghijklmnopqrstuvwxyz123456'));
  await client.connect(secret);
  await client.tick();
  assert.equal(calls, 0);
  assert.equal(posted.result.error.code, 'cancelled');
  assert.equal(posted.result.outcome_unknown, false);
  client.disconnect();
});

test('main.js preserves token.value on failed connect and clears only on success', async () => {
  function runMain({ connectResult, connectReject, loadReject }) {
    const els = {
      status: { textContent: '' },
      token: { value: '01234567890123456789012345678901', disabled: true },
      connect: { disabled: true, listeners: {} },
      disconnect: { disabled: true, listeners: {} },
      connection: { listeners: {} },
    };
    for (const id of ['connect', 'disconnect', 'connection']) {
      els[id].addEventListener = (ev, fn) => { els[id].listeners[ev] = fn; };
    }
    const sandbox = {
      document: { getElementById: (id) => els[id] },
      window: { __adobe_cep__: {} },
      AEMCPPanel: {
        createHost: () => ({
          load: () => (loadReject ? Promise.reject(new Error('load fail')) : Promise.resolve()),
          dispatch: () => Promise.resolve({ success: true }),
        }),
        createClient: () => ({
          connect: () => (connectReject ? Promise.reject(connectReject) : Promise.resolve(connectResult)),
          disconnect: () => {},
        }),
      },
    };
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../cep/main.js'), 'utf8'), sandbox);
    return els;
  }

  // Failed /health connect resolves false -> preserves token.value
  const failed = runMain({ connectResult: false });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(failed.connect.disabled, false);
  await failed.connection.listeners.submit({ preventDefault() {} });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(failed.token.value, '01234567890123456789012345678901');

  // Rejected connect surfaces err.message and preserves token.value
  const rejected = runMain({ connectReject: new Error('Kết quả đang chờ xác nhận; hãy dùng token cũ.') });
  await new Promise((r) => setTimeout(r, 10));
  await rejected.connection.listeners.submit({ preventDefault() {} });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(rejected.token.value, '01234567890123456789012345678901');
  assert.equal(rejected.status.textContent, 'Kết quả đang chờ xác nhận; hãy dùng token cũ.');

  // Successful connect resolves true -> clears token.value
  const ok = runMain({ connectResult: true });
  await new Promise((r) => setTimeout(r, 10));
  await ok.connection.listeners.submit({ preventDefault() {} });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(ok.token.value, '');

  // host.load() failure keeps connect.disabled = true
  const loadFail = runMain({ connectResult: true, loadReject: true });
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(loadFail.connect.disabled, true);
});

test('partial mutation and undo cleanup errors preserve unknown outcome', () => {
  const h = host();
  h.app.project.items.addComp = () => { throw new Error('partial failure'); };
  assert.equal(h.call('create_comp', { name: 'a', width: 100, height: 100, pixel_aspect: 1, duration: 1, frame_rate: 25 }).outcome_unknown, true);
  assert.equal(h.call('add_layer', { comp_id: 0, item_id: 7 }).outcome_unknown, false);
  h.app.endUndoGroup = () => { throw new Error('cleanup'); };
  assert.equal(h.call('save_project', { path: 'C:/new.aep' }).error.code, 'undo_error');
});

test('hardening: get_comp_info applyFill===false, export_frame pre-touch saveFrameToPng, update_layer start_time shift', () => {
  // 1. get_comp_info handles stroke-only text layers where applyFill === false and fillColor getter throws
  const hText = host();
  const created = hText.call('add_text_layer', { comp_id: 7, text: 'Stroke Only' });
  assert.equal(created.success, true);
  const textLayer = hText.layerList[created.data.layer_index - 1];
  const doc = textLayer.property('ADBE Text Properties').property('ADBE Text Document').value;
  doc.applyFill = false;
  Object.defineProperty(doc, 'fillColor', {
    get() { throw new Error("Can't get fillColor"); },
  });
  const compInfo = hText.call('get_comp_info', { comp_id: 7 });
  assert.equal(compInfo.success, true);
  const rec = compInfo.data.layers.find((l) => l.layer_type === 'text');
  assert.equal(rec.text.fill_color, null);

  // 2. export_frame checks saveFrameToPng availability BEFORE touch() and f.remove()
  const hNoPng = host();
  delete hNoPng.comp.saveFrameToPng;
  hNoPng.files[hNoPng.normKey('C:/frames/keep.png')] = 256;
  const noPngRes = hNoPng.call('export_frame', { comp_id: 7, output_path: 'C:/frames/keep.png', overwrite: true });
  assert.equal(noPngRes.success, false);
  assert.equal(noPngRes.outcome_unknown, false);
  assert.equal(hNoPng.files[hNoPng.normKey('C:/frames/keep.png')], 256);

  // 3. update_layer validates shifted inPoint/outPoint when start_time is combined with partial in_point/out_point
  const hTime = host();
  const layer = hTime.layerList[0];
  let _start = 0;
  let _in = 0;
  let _out = 10;
  Object.defineProperty(layer, 'startTime', {
    get() { return _start; },
    set(v) {
      const delta = v - _start;
      _start = v;
      _in += delta;
      _out += delta;
    },
  });
  Object.defineProperty(layer, 'inPoint', {
    get() { return _in; },
    set(v) { _in = v; },
  });
  Object.defineProperty(layer, 'outPoint', {
    get() { return _out; },
    set(v) { _out = v; },
  });

  // Positive start_time + in_point > old outPoint (but < shifted outPoint=30) succeeds
  const okShift = hTime.call('update_layer', { comp_id: 7, layer_index: 1, start_time: 20, in_point: 22 });
  assert.equal(okShift.success, true);
  assert.equal(layer.startTime, 20);
  assert.equal(layer.inPoint, 22);
  assert.equal(layer.outPoint, 30);

  // Negative start_time shifting outPoint below in_point fails pre-touch() without mutating layer
  const badShiftIn = hTime.call('update_layer', { comp_id: 7, layer_index: 1, start_time: -20, in_point: 20 });
  assert.equal(badShiftIn.success, false);
  assert.equal(badShiftIn.outcome_unknown, false);
  assert.equal(layer.startTime, 20);
  assert.equal(layer.inPoint, 22);
  assert.equal(layer.outPoint, 30);

  // start_time shifting inPoint above explicit out_point fails pre-touch(); valid partial out_point succeeds
  const badShiftOut = hTime.call('update_layer', { comp_id: 7, layer_index: 1, start_time: 30, out_point: 25 });
  assert.equal(badShiftOut.success, false);
  assert.equal(badShiftOut.outcome_unknown, false);

  const okShiftOut = hTime.call('update_layer', { comp_id: 7, layer_index: 1, start_time: 10, out_point: 18 });
  assert.equal(okShiftOut.success, true);
  assert.equal(layer.startTime, 10);
  assert.equal(layer.inPoint, 12);
  assert.equal(layer.outPoint, 18);
});

test('client.js sends serialized /heartbeat during slow dispatch, handles failures, and cancels on settle/disconnect/fast dispatch', async () => {
  // 1. Slow dispatch sends multiple heartbeats, tolerates transient error, stops on settle, and delivers /result once.
  let heartbeats = 0;
  let resultPosts = 0;
  let nextCount = 0;
  const client1 = createClient({
    heartbeatIntervalMs: 15,
    dispatch: async () => {
      await new Promise((r) => setTimeout(r, 75));
      return { success: true, data: { rendered: true } };
    },
    transport: async (route, token, body) => {
      if (route === '/health') return { success: true, protocol: 1, app: 'aftereffects' };
      if (route === '/next') {
        nextCount++;
        return nextCount === 1 ? { job: { id: 'hb_slow', operation: 'render_comp', args: {}, expires_at: Date.now() / 1000 + 60 } } : { job: null };
      }
      if (route === '/heartbeat') {
        heartbeats++;
        assert.equal(body.id, 'hb_slow');
        if (heartbeats === 1) throw new Error('transient network blip');
        return { success: true, extended: true };
      }
      if (route === '/result') {
        resultPosts++;
        assert.equal(body.id, 'hb_slow');
        return { success: true };
      }
      throw new Error('Unexpected route ' + route);
    },
  });
  assert.equal(await client1.connect('01234567890123456789012345678901'), true);
  await client1.tick();
  const countAtSettle = heartbeats;
  assert.ok(countAtSettle >= 2, `Expected >=2 heartbeats, got ${countAtSettle}`);
  assert.equal(resultPosts, 1);
  await new Promise((r) => setTimeout(r, 40));
  assert.equal(heartbeats, countAtSettle);
  client1.disconnect();

  // 2. disconnect() during slow dispatch cancels further heartbeats immediately.
  let releaseSlow;
  let hb2 = 0;
  let next2 = 0;
  const client2 = createClient({
    heartbeatIntervalMs: 12,
    dispatch: () => new Promise((r) => { releaseSlow = r; }),
    transport: async (route) => {
      if (route === '/health') return { success: true, protocol: 1, app: 'aftereffects' };
      if (route === '/next') {
        next2++;
        return next2 === 1 ? { job: { id: 'hb_disc', operation: 'render_comp', args: {}, expires_at: Date.now() / 1000 + 60 } } : { job: null };
      }
      if (route === '/heartbeat') {
        hb2++;
        return { success: true };
      }
      return { success: true };
    },
  });
  await client2.connect('01234567890123456789012345678901');
  const tick2 = client2.tick();
  await new Promise((r) => setTimeout(r, 35));
  assert.ok(hb2 >= 1);
  client2.disconnect();
  const hbAtDisconnect = hb2;
  await new Promise((r) => setTimeout(r, 40));
  assert.equal(hb2, hbAtDisconnect);
  releaseSlow({ success: true });
  await tick2;

  // 3. Fast dispatch sends 0 heartbeats and unknown_job stops heartbeats without aborting dispatch.
  let hb3 = 0;
  let res3 = 0;
  const client3 = createClient({
    heartbeatIntervalMs: 50,
    dispatch: async () => ({ success: true }),
    transport: async (route) => {
      if (route === '/health') return { success: true, protocol: 1, app: 'aftereffects' };
      if (route === '/next') return { job: { id: 'hb_fast', expires_at: Date.now() / 1000 + 60 } };
      if (route === '/heartbeat') { hb3++; return { success: true }; }
      if (route === '/result') { res3++; return { success: true }; }
      throw new Error(route);
    },
  });
  await client3.connect('01234567890123456789012345678901');
  await client3.tick();
  client3.disconnect();
  assert.equal(hb3, 0);
  assert.equal(res3, 1);

  let hbUnknown = 0;
  let resUnknown = 0;
  const client4 = createClient({
    heartbeatIntervalMs: 12,
    dispatch: async () => {
      await new Promise((r) => setTimeout(r, 60));
      return { success: true };
    },
    transport: async (route) => {
      if (route === '/health') return { success: true, protocol: 1, app: 'aftereffects' };
      if (route === '/next') return { job: { id: 'hb_unk', expires_at: Date.now() / 1000 + 60 } };
      if (route === '/heartbeat') {
        hbUnknown++;
        return { success: false, error: { code: 'unknown_job', message: 'gone' } };
      }
      if (route === '/result') { resUnknown++; return { success: true }; }
      throw new Error(route);
    },
  });
  await client4.connect('01234567890123456789012345678901');
  await client4.tick();
  client4.disconnect();
  assert.equal(hbUnknown, 1);
  assert.equal(resUnknown, 1);
});
