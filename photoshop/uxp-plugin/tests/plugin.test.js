'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createDispatcher } = require('../dispatcher.js');
const { createClient, MAX_RECEIPTS } = require('../client.js');
const { initPanel } = require('../main.js');

function fixture() {
  let time = 1000;
  let fail = false;
  let nextLayerId = 100;
  const batchCalls = [];
  const batchActiveDocs = [];
  const opsLog = [];
  const maskSet = new Set();

  const makeLayer = (opts = {}) => {
    const l = {
      id: opts.id ?? ++nextLayerId,
      name: opts.name ?? 'Layer',
      visible: opts.visible ?? true,
      kind: opts.kind ?? 'pixel',
      isBackgroundLayer: opts.isBackgroundLayer ?? false,
      fillOpacity: opts.fillOpacity ?? 100,
      isClippingMask: opts.isClippingMask ?? false,
      blendMode: opts.blendMode ?? 'normal',
      bounds: opts.bounds ?? { left: 10, top: 20, right: 110, bottom: 120 },
      parent: opts.parent ?? null,
      layers: opts.layers ?? [],
      textItem: opts.textItem ?? null,
      async scale(sx, sy, anchor) {
        opsLog.push(['scale', l.id, sx, sy, anchor]);
        const w = l.bounds.right - l.bounds.left;
        const h = l.bounds.bottom - l.bounds.top;
        l.bounds = { left: l.bounds.left, top: l.bounds.top, right: l.bounds.left + w * (sx / 100), bottom: l.bounds.top + h * (sy / 100) };
      },
      async rotate(deg, anchor) { opsLog.push(['rotate', l.id, deg, anchor]); },
      async translate(dx, dy) {
        opsLog.push(['translate', l.id, dx, dy]);
        l.bounds = { left: l.bounds.left + dx, top: l.bounds.top + dy, right: l.bounds.right + dx, bottom: l.bounds.bottom + dy };
      },
      async move(target, placement) {
        opsLog.push(['move', l.id, target.id, placement]);
        const removeFrom = container => {
          const idx = container.layers.indexOf(l);
          if (idx >= 0) container.layers.splice(idx, 1);
          for (const item of container.layers) if (item.layers) removeFrom(item);
        };
        removeFrom(doc);
        if (placement === 'inside') {
          target.layers.unshift(l);
          l.parent = target;
        } else {
          const host = target.parent || doc;
          const idx = host.layers.indexOf(target);
          host.layers.splice(placement === 'placeBefore' ? idx : idx + 1, 0, l);
          l.parent = host;
        }
      },
      async duplicate(targetDoc, placement) {
        opsLog.push(['duplicate', l.id, targetDoc ? targetDoc.id : doc.id, placement]);
        const dest = targetDoc || doc;
        const copy = makeLayer({
          name: l.name + ' copy',
          kind: l.kind,
          visible: l.visible,
          bounds: { ...l.bounds },
          parent: dest
        });
        dest.layers.unshift(copy);
        return copy;
      },
      async delete() {
        opsLog.push(['delete', l.id]);
        const host = l.parent || doc;
        const idx = host.layers.indexOf(l);
        if (idx >= 0) host.layers.splice(idx, 1);
      }
    };
    let opacity = opts.opacity ?? 100;
    Object.defineProperty(l, 'opacity', {
      get: () => opacity,
      set: value => {
        if (fail) throw new Error('locked');
        opacity = value;
      }
    });
    return l;
  };

  const doc = {
    id: 1,
    name: 'Test',
    width: 1200,
    height: 800,
    resolution: 300,
    mode: 'RGBColorMode',
    bitsPerChannel: 'sixteen',
    path: 'C:/tmp/test.psd',
    saved: true,
    cloudDocument: false,
    layers: [],
    activeLayers: [],
    channels: [],
    historyStates: [{ id: 1, name: 'Open' }, { id: 2, name: 'Brush' }, { id: 3, name: 'Text' }],
    activeHistoryState: null,
    selection: {
      bounds: null,
      async selectAll() { doc.selection.bounds = { left: 0, top: 0, right: doc.width, bottom: doc.height }; },
      async deselect() { doc.selection.bounds = null; },
      async invert() { opsLog.push(['invert']); },
      async selectRectangle(rect, type, feather) {
        opsLog.push(['selectRectangle', rect, type, feather]);
        doc.selection.bounds = { ...rect };
      },
      async selectEllipse(rect, type, feather) {
        opsLog.push(['selectEllipse', rect, type, feather]);
        doc.selection.bounds = { ...rect };
      },
      async feather(amount) { opsLog.push(['feather', amount]); }
    },
    async close(opt) {
      opsLog.push(['close', doc.id, opt]);
      const idx = ps.app.documents.indexOf(doc);
      if (idx >= 0) ps.app.documents.splice(idx, 1);
      if (ps.app.activeDocument === doc) ps.app.activeDocument = ps.app.documents[0] || null;
    },
    async save() { opsLog.push(['save', doc.id]); doc.saved = true; },
    async duplicate(name, merge) {
      opsLog.push(['docDuplicate', doc.id, name, merge]);
      const copy = {
        ...doc,
        id: 999,
        name,
        backgroundColorHistory: [],
        selection: { ...doc.selection },
        async crop(rect) { opsLog.push(['crop', rect]); copy.width = rect.right - rect.left; copy.height = rect.bottom - rect.top; },
        async resizeImage(w, h, res, method) { opsLog.push(['resizeImage', w, h, method]); copy.width = w; copy.height = h; },
        async changeMode(mode) { opsLog.push(['changeMode', mode]); copy.mode = mode; },
        async trim(t) { opsLog.push(['trim', t]); copy.width = 400; copy.height = 300; },
        async flatten() { opsLog.push(['flatten', ps.app.backgroundColor.rgb.red, ps.app.backgroundColor.rgb.green, ps.app.backgroundColor.rgb.blue]); },
        saveAs: {
          async jpg(entry, opts, asCopy) { opsLog.push(['saveAs.jpg', entry.nativePath, opts.quality, asCopy]); },
          async png(entry, opts, asCopy) { opsLog.push(['saveAs.png', entry.nativePath, asCopy]); },
          async psd(entry, opts, asCopy) { opsLog.push(['saveAs.psd', entry.nativePath, asCopy]); }
        },
        async close(opt) {
          opsLog.push(['closeCopy', copy.id, opt]);
        }
      };
      return copy;
    },
    saveAs: {
      async psd(entry, opts, asCopy) { opsLog.push(['saveAs.psd', entry.nativePath, asCopy]); }
    },
    async createTextLayer(options) {
      opsLog.push(['createTextLayer', options]);
      const t = makeLayer({
        id: 20,
        name: options.name || options.contents,
        kind: 'text',
        textItem: { contents: options.contents },
        parent: doc
      });
      doc.layers.unshift(t);
      doc.activeLayers = [t];
      return t;
    },
    async createLayerGroup(options) {
      opsLog.push(['createLayerGroup', options]);
      const g = makeLayer({ id: 30, name: options.name, kind: 'group', parent: doc, layers: [] });
      doc.layers.unshift(g);
      return g;
    }
  };
  doc.activeHistoryState = doc.historyStates[2];

  const layer = makeLayer({ id: 2, name: 'Before', visible: true, kind: 'pixel', opacity: 100 });
  const group = makeLayer({ id: 3, name: 'Group', kind: 'group', opacity: 100, parent: doc, layers: [layer] });
  layer.parent = group;
  doc.layers = [group];
  doc.activeLayers = [layer];

  const history = [];
  let snapshot;
  const context = {
    isCancelled: false,
    hostControl: {
      async suspendHistory(options) {
        history.push(['suspend', options.documentID]);
        snapshot = { name: layer.name, visible: layer.visible, opacity: layer.opacity };
        return 7;
      },
      async resumeHistory(suspension, commit) {
        history.push(['resume', suspension, commit]);
        if (!commit) {
          layer.name = snapshot.name;
          layer.visible = snapshot.visible;
          // Restore underlying property directly so mock setter fail() does not abort rollback.
          const desc = Object.getOwnPropertyDescriptor(layer, 'opacity');
          if (desc && desc.get) {
            fail = false;
            layer.opacity = snapshot.opacity;
            fail = true;
          } else {
            layer.opacity = snapshot.opacity;
          }
        }
      }
    }
  };

  class SolidColor {
    constructor() { this.rgb = { red: 0, green: 0, blue: 0 }; }
  }
  const initialBg = new SolidColor();
  initialBg.rgb = { red: 10, green: 20, blue: 30 };

  const constants = {
    LayerKind: { GROUP: 'group', TEXT: 'text', NORMAL: 'pixel' },
    BlendMode: { NORMAL: 'normal', COLOR: 'color', LINEARDODGE: 'linearDodge', PASSTHROUGH: 'passThrough', MULTIPLY: 'multiply' },
    DocumentMode: { RGB: 'RGBColorMode', CMYK: 'CMYKColorMode', GRAYSCALE: 'grayscaleMode', LAB: 'labMode', BITMAP: 'bitmapMode' },
    ChangeMode: { RGB: 'RGBColorMode', GRAYSCALE: 'grayscaleMode' },
    BitsPerChannelType: { EIGHT: 'eight', SIXTEEN: 'sixteen' },
    DocumentFill: { WHITE: 'white', TRANSPARENT: 'transparent', BACKGROUNDCOLOR: 'backgroundColor' },
    SaveOptions: { SAVECHANGES: 'saveChanges', DONOTSAVECHANGES: 'doNotSaveChanges' },
    ElementPlacement: { PLACEBEFORE: 'placeBefore', PLACEAFTER: 'placeAfter', INSIDE: 'inside', PLACEATBEGINNING: 'placeAtBeginning' },
    AnchorPosition: { MIDDLECENTER: 'middleCenter' },
    SelectionType: { REPLACE: 'replace', EXTEND: 'extend', DIMINISH: 'diminish', INTERSECT: 'intersect' },
    ResampleMethod: { BICUBIC: 'bicubic' },
    TrimType: { TRANSPARENT: 'transparent' }
  };

  const storageCalls = [];
  const storage = {
    async getEntryWithUrl(url) {
      storageCalls.push(['getEntryWithUrl', url]);
      return {
        url,
        isFile: true,
        nativePath: url,
        async createFile(name, opts) {
          storageCalls.push(['createFile', url, name, opts]);
          return { nativePath: url + '/' + name };
        }
      };
    },
    createSessionToken(entry) { return 'tok:' + entry.nativePath; }
  };

  const ps = {
    app: {
      documents: [doc],
      activeDocument: doc,
      version: '27.0',
      SolidColor,
      backgroundColor: initialBg,
      async createDocument(opts) {
        opsLog.push(['createDocument', opts]);
        const created = { ...doc, id: 50, name: opts.name, width: opts.width, height: opts.height, resolution: opts.resolution, mode: opts.mode, path: '', saved: false };
        ps.app.documents.push(created);
        ps.app.activeDocument = created;
        return created;
      },
      async open(entry) {
        opsLog.push(['open', entry.url]);
        const opened = { ...doc, id: 51, name: 'Opened.psd', path: 'C:/tmp/opened.psd' };
        ps.app.documents.push(opened);
        ps.app.activeDocument = opened;
        return opened;
      }
    },
    constants,
    core: {
      isModal: false,
      getActiveTool: async () => ({ isModal: false }),
      async executeAsModal(fn) { return fn(context); }
    },
    action: {
      async batchPlay(descriptors) {
        batchCalls.push(...descriptors);
        return descriptors.map(cmd => {
          batchActiveDocs.push({ obj: cmd._obj, activeDocId: ps.app.activeDocument ? ps.app.activeDocument.id : null });
          if (cmd._obj === 'get' && cmd._target[0]._property === 'hasUserMask') {
            const targetLayer = cmd._target.find(t => t._ref === 'layer');
            return { hasUserMask: maskSet.has(targetLayer._id) };
          }
          if (cmd._obj === 'make' && cmd._target?.[0]?._ref === 'contentLayer') {
            const solid = makeLayer({ id: 25, name: cmd.using.name, kind: 'solidColor', parent: doc });
            doc.layers.unshift(solid);
            doc.activeLayers = [solid];
            return { ID: 25 };
          }
          if (cmd._obj === 'make' && cmd.at?._value === 'mask') {
            const active = (ps.app.activeDocument && ps.app.activeDocument.activeLayers[0]) || layer;
            maskSet.add(active.id);
            return {};
          }
          if (cmd._obj === 'delete' && cmd._target?.[0]?._value === 'mask') {
            const targetLayer = cmd._target.find(t => t._ref === 'layer');
            maskSet.delete(targetLayer._id);
            return {};
          }
          if (cmd._obj === 'set' && cmd._target?.[0]?._property === 'selection') {
            doc.selection.bounds = { left: 5, top: 5, right: 50, bottom: 50 };
            return {};
          }
          if (cmd._obj === 'duplicate' && cmd._target?.[0]?._property === 'selection') {
            doc.channels.push({ name: cmd.name, async delete() { opsLog.push(['deleteTempChannel', cmd.name]); doc.channels = []; } });
            return {};
          }
          return {};
        });
      }
    }
  };

  return {
    ps, doc, layer, group, history, context, batchCalls, batchActiveDocs, opsLog, storageCalls, maskSet, makeLayer,
    dispatch: createDispatcher(ps, () => time, storage),
    setTime: n => { time = n; },
    fail: () => { fail = true; }
  };
}

const job = (operation, args = {}) => ({ id: 'j1', operation, args, expires_at: 2000 });

test('DOM dimensions remain pixels and tree respects max depth', async () => {
  const f = fixture();
  const full = await f.dispatch(job('document_info'));
  assert.equal(full.document.width, 1200);
  assert.equal(full.document.layers[0].children[0].id, 2);
  const limited = await f.dispatch(job('document_info', { max_depth: 0 }));
  assert.equal(limited.document.layers[0].children_truncated, true);
  assert.deepEqual(limited.document.layers[0].children, []);
  assert.equal((await f.dispatch(job('document_info', { include_layers: false }))).document.layers, undefined);
});

test('validation rejects unsafe operations, IDs, types, expiry and unknown fields', async () => {
  const f = fixture();
  for (const request of [
    job('eval', {}),
    job('update_layer', { layer_id: 2, name: 'X' }),
    job('update_layer', { document_id: 1, layer_id: 2, opacity: NaN }),
    job('update_layer', { document_id: 1, layer_id: 2, visible: 'false' }),
    job('update_layer', { document_id: 1, layer_id: 2, name: 'X', save: true }),
    job('document_info', { max_depth: -2 }),
    job('document_info', { document_id: 99 }),
    { ...job('session_info'), expires_at: 1000 }
  ]) await assert.rejects(f.dispatch(request));
  assert.deepEqual(f.history, []);
});

test('default now uses seconds and accepts float expires_at from core/bridge', async () => {
  const f = fixture();
  const dispatchDefaultNow = createDispatcher(f.ps);
  const nowSec = Date.now() / 1000;
  const ok = await dispatchDefaultNow({ id: 'sec-1', operation: 'session_info', args: {}, expires_at: nowSec + 10.5 });
  assert.equal(ok.success, true);

  await assert.rejects(
    dispatchDefaultNow({ id: 'sec-2', operation: 'session_info', args: {}, expires_at: nowSec - 1 }),
    err => err.code === 'expired' && err.outcome_unknown === false
  );
  await assert.rejects(
    dispatchDefaultNow({ id: 'sec-3', operation: 'session_info', args: {}, expires_at: Infinity }),
    err => err.code === 'expired' && err.outcome_unknown === false
  );
});

test('update uses one history state and returns actual layer properties', async () => {
  const f = fixture();
  const result = await f.dispatch(job('update_layer', { document_id: 1, layer_id: 2, name: 'After', visible: false, opacity: 40 }));
  assert.equal(result.layer.name, 'After');
  assert.equal(result.layer.opacity, 40);
  assert.deepEqual(f.history, [['suspend', 1], ['resume', 7, true]]);
});

test('update_layer supports expanded fields and rejects Background/Group invalid mutations', async () => {
  const f = fixture();
  f.layer.kind = 'text';
  f.layer.textItem = { contents: 'Old' };
  const res = await f.dispatch(job('update_layer', {
    document_id: 1,
    layer_id: 2,
    fill_opacity: 55,
    blend_mode: 'color',
    clipped: true,
    text: 'New',
    select: true
  }));
  assert.equal(res.layer.fill_opacity, 55);
  assert.equal(res.layer.blend_mode, 'color');
  assert.equal(res.layer.clipped, true);
  assert.equal(f.layer.textItem.contents, 'New');
  assert.ok(f.batchCalls.some(c => c._obj === 'select' && c._target[0]._id === 2));

  // pass_through rejected on non-group
  await assert.rejects(f.dispatch(job('update_layer', { document_id: 1, layer_id: 2, blend_mode: 'pass_through' })), /pass_through/);
  // fill_opacity/clipped/text rejected on group
  await assert.rejects(f.dispatch(job('update_layer', { document_id: 1, layer_id: 3, clipped: true })), /group/);
  // Background guards
  const bg = f.makeLayer({ id: 9, name: 'Background', isBackgroundLayer: true, parent: f.doc });
  f.doc.layers.push(bg);
  await assert.rejects(f.dispatch(job('update_layer', { document_id: 1, layer_id: 9, visible: false })), /Background/);
  await assert.rejects(f.dispatch(job('update_layer', { document_id: 1, layer_id: 9, opacity: 50 })), /Background/);
});

test('partial update error rolls back earlier successful writes', async () => {
  const f = fixture(); f.fail();
  await assert.rejects(f.dispatch(job('update_layer', { document_id: 1, layer_id: 2, name: 'Changed', visible: false, opacity: 20 })), /locked/);
  assert.equal(f.layer.name, 'Before'); assert.equal(f.layer.visible, true);
  assert.deepEqual(f.history, [['suspend', 1], ['resume', 7, false]]);
});

test('document and expiry rechecked inside modal before mutation', async () => {
  for (const expire of [true, false]) {
    const f = fixture();
    f.ps.core.executeAsModal = async fn => { if (expire) f.setTime(2000); else f.ps.app.documents = []; return fn(f.context); };
    await assert.rejects(f.dispatch(job('update_layer', { document_id: 1, layer_id: 2, name: 'Changed' })));
    assert.deepEqual(f.history, []);
  }
});

test('expiry during history suspension rolls back without setters', async () => {
  const f = fixture();
  const suspend = f.context.hostControl.suspendHistory;
  f.context.hostControl.suspendHistory = async options => { const value = await suspend(options); f.setTime(2000); return value; };
  await assert.rejects(f.dispatch(job('update_layer', { document_id: 1, layer_id: 2, name: 'Changed' })), /expired/);
  assert.equal(f.layer.name, 'Before');
  assert.deepEqual(f.history, [['suspend', 1], ['resume', 7, false]]);
});

test('document lifecycle ops: selection_info, create, open, activate, close, save, export_image', async () => {
  const f = fixture();
  assert.deepEqual(await f.dispatch(job('selection_info', { document_id: 1 })), { success: true, document_id: 1, has_selection: false });

  const created = await f.dispatch(job('create_document', { width: 800, height: 600, name: 'NewDoc', mode: 'rgb', fill: 'transparent' }));
  assert.equal(created.document.id, 50);
  assert.deepEqual(f.history, []);

  // Re-opening already open path sets activeDocument without fs.getEntryWithUrl
  const already = await f.dispatch(job('open_document', { file_path: 'C:\\tmp\\test.psd' }));
  assert.equal(already.already_open, true);
  assert.equal(f.storageCalls.length, 0);

  const opened = await f.dispatch(job('open_document', { file_path: 'C:\\tmp\\opened.psd' }));
  assert.equal(opened.document.id, 51);
  assert.equal(f.storageCalls[0][0], 'getEntryWithUrl');

  const act = await f.dispatch(job('activate_document', { name: 'Test' }));
  assert.equal(act.document.id, 1);

  // save_document psd uses asCopy=false (DOM and batchPlay fallback)
  const savedPsd = await f.dispatch(job('save_document', { document_id: 1, file_path: 'C:\\out\\shot.psd', format: 'psd' }));
  assert.equal(savedPsd.success, true);
  assert.ok(f.opsLog.some(e => e[0] === 'saveAs.psd' && e[2] === false));
  const origSaveAsPsd = f.doc.saveAs.psd;
  f.doc.saveAs = {};
  const savedPsdBatch = await f.dispatch(job('save_document', { document_id: 1, file_path: 'C:\\out\\shot2.psd', format: 'psd' }));
  assert.equal(savedPsdBatch.success, true);
  assert.ok(f.batchCalls.some(c => c._obj === 'save' && c.copy === false));
  f.doc.saveAs = { psd: origSaveAsPsd };

  // save_document jpg uses temp copy, flattens on white, restores backgroundColor and activeDocument
  const savedJpg = await f.dispatch(job('save_document', { document_id: 1, file_path: 'C:\\out\\shot.jpg', format: 'jpg', quality: 9 }));
  assert.equal(savedJpg.success, true);
  assert.ok(f.opsLog.some(e => e[0] === 'flatten' && e[1] === 255 && e[2] === 255 && e[3] === 255));
  assert.equal(f.ps.app.backgroundColor.rgb.red, 10);
  assert.ok(f.opsLog.some(e => e[0] === 'closeCopy'));
  assert.equal(f.ps.app.activeDocument.id, 1);

  // export_image converts BITMAP->GRAYSCALE->RGB, crops region, resizes max_size, cleans temp copy in finally
  f.doc.mode = 'bitmapMode';
  const exported = await f.dispatch(job('export_image', {
    document_id: 1,
    file_path: 'C:\\out\\preview.jpg',
    format: 'jpg',
    region: [10, 20, 410, 220],
    max_size: 200
  }));
  assert.equal(exported.success, true);
  assert.equal(exported.width, 200);
  assert.equal(exported.height, 100);
  assert.ok(f.opsLog.some(e => e[0] === 'changeMode' && e[1] === 'grayscaleMode'));
  assert.ok(f.opsLog.some(e => e[0] === 'changeMode' && e[1] === 'RGBColorMode'));

  // close_document save=true on unsaved doc rejects
  await assert.rejects(f.dispatch(job('close_document', { document_id: 50, save: true })), /never been saved/);
  const closed = await f.dispatch(job('close_document', { document_id: 50, save: false }));
  assert.deepEqual(closed, { success: true, document_id: 50, closed: true, saved: false });
  assert.deepEqual(f.history, []);
});

test('layer creation, grouping, transform, duplicate, delete, arrange ops & guards', async () => {
  const f = fixture();
  const txt = await f.dispatch(job('create_text_layer', { document_id: 1, text: 'Hello', x: 10, y: 20, size: 32, color_r: 12, color_g: 34, color_b: 56 }));
  assert.equal(txt.layer.id, 20);
  const textCall = f.opsLog.find(e => e[0] === 'createTextLayer')[1];
  assert.deepEqual(textCall.position, { x: 10, y: 20 });
  assert.equal(textCall.fontSize, 32);

  const solid = await f.dispatch(job('create_solid_color_layer', { document_id: 1, color_r: 1, color_g: 2, color_b: 3, name: 'Fill' }));
  assert.equal(solid.layer.id, 25);
  const makeSolid = f.batchCalls.find(c => c._obj === 'make' && c._target?.[0]?._ref === 'contentLayer');
  assert.equal(makeSolid.using.type.color.grain, 2);

  // create_group rejects parent+descendant and duplicates
  await assert.rejects(f.dispatch(job('create_group', { document_id: 1, layer_ids: [3, 2] })), /descendant/);
  await assert.rejects(f.dispatch(job('create_group', { document_id: 1, layer_ids: [2, 2] })), /duplicates/);
  const grp = await f.dispatch(job('create_group', { document_id: 1, name: 'NewGroup', layer_ids: [2] }));
  assert.equal(grp.group.id, 30);

  // transform_layer
  const tr = await f.dispatch(job('transform_layer', { document_id: 1, layer_id: 2, width: 200, rotate: 45, dx: 5 }));
  assert.equal(tr.success, true);
  assert.ok(f.opsLog.some(e => e[0] === 'scale' && e[1] === 2 && e[2] === 200));
  assert.ok(f.opsLog.some(e => e[0] === 'rotate' && e[1] === 2 && e[2] === 45));

  // duplicate_layer cross-doc suspends target doc history
  const doc2 = { ...f.doc, id: 2, name: 'Target', layers: [] };
  f.ps.app.documents.push(doc2);
  f.history.length = 0;
  const dup = await f.dispatch(job('duplicate_layer', { document_id: 1, layer_id: 2, to_document_id: 2, new_name: 'Copied' }));
  assert.equal(dup.document_id, 2);
  assert.equal(dup.layer.name, 'Copied');
  assert.deepEqual(f.history[0], ['suspend', 2]);

  // arrange_layer guards
  const bg = f.makeLayer({ id: 9, name: 'Background', isBackgroundLayer: true, parent: f.doc });
  f.doc.layers.push(bg);
  await assert.rejects(f.dispatch(job('arrange_layer', { document_id: 1, layer_id: 2, placement: 'below', target_layer_id: 9 })), /Background/);
  await assert.rejects(f.dispatch(job('arrange_layer', { document_id: 1, layer_id: 30, placement: 'inside', target_layer_id: 2 })), /group/);
  const subGroup = f.makeLayer({ id: 31, name: 'Sub', kind: 'group', parent: f.group, layers: [] });
  f.group.layers.push(subGroup);
  await assert.rejects(f.dispatch(job('arrange_layer', { document_id: 1, layer_id: 3, placement: 'inside', target_layer_id: 31 })), /descendant/);
  await assert.rejects(f.dispatch(job('arrange_layer', { document_id: 1, layer_id: 3, placement: 'above', target_layer_id: 31 })), /descendant/);
  await assert.rejects(f.dispatch(job('arrange_layer', { document_id: 1, layer_id: 3, placement: 'below', target_layer_id: 31 })), /descendant/);

  // delete_layer guards and happy path
  await assert.rejects(f.dispatch(job('delete_layer', { document_id: 1, layer_id: 9 })), /Background/);
  const del = await f.dispatch(job('delete_layer', { document_id: 1, layer_id: 20 }));
  assert.equal(del.deleted.id, 20);
});

test('delete_layer sole top-level layer guard works when UXP Layer.parent is null', async () => {
  const f = fixture();
  // UXP API v2 sets parent=null on top-level layers
  f.group.parent = null;
  await assert.rejects(
    f.dispatch(job('delete_layer', { document_id: 1, layer_id: f.group.id })),
    /only top-level layer/
  );
  // Deleting a child layer inside the sole top-level group is allowed
  const delChild = await f.dispatch(job('delete_layer', { document_id: 1, layer_id: f.layer.id }));
  assert.equal(delChild.deleted.id, f.layer.id);

  // Adding a second top-level layer (also parent=null) allows deleting one of them
  const secondTop = f.makeLayer({ id: 40, name: 'Top2', parent: null });
  f.doc.layers.push(secondTop);
  const delTop = await f.dispatch(job('delete_layer', { document_id: 1, layer_id: f.group.id }));
  assert.equal(delTop.deleted.id, f.group.id);
});

test('select layer_pixels skips feather when resulting selection is empty', async () => {
  const f = fixture();
  const origBatchPlay = f.ps.action.batchPlay;
  f.ps.action.batchPlay = async descriptors => {
    const res = await origBatchPlay(descriptors);
    for (const cmd of descriptors) {
      if (cmd._obj === 'set' && cmd._target?.[0]?._property === 'selection') {
        f.doc.selection.bounds = null;
      }
    }
    return res;
  };
  const res = await f.dispatch(job('select', { document_id: 1, mode: 'layer_pixels', layer_id: 2, feather: 5 }));
  assert.deepEqual(res, { success: true, document_id: 1, has_selection: false });
  assert.equal(f.opsLog.some(e => e[0] === 'feather'), false);
});

test('layer_mask switches activeDocument to liveDoc before batchPlay on inactive document_id', async () => {
  const f = fixture();
  const layer2 = f.makeLayer({ id: 201, name: 'Doc2Layer', parent: null });
  const doc2 = {
    ...f.doc,
    id: 2,
    name: 'InactiveDoc',
    layers: [layer2],
    activeLayers: [],
    selection: { bounds: { left: 0, top: 0, right: 20, bottom: 20 } }
  };
  f.ps.app.documents.push(doc2);
  f.ps.app.activeDocument = f.doc;
  const origBatchPlay = f.ps.action.batchPlay;
  f.ps.action.batchPlay = async descriptors => {
    for (const cmd of descriptors) {
      if (cmd._obj === 'select' && cmd._target?.[0]?._ref === 'layer') {
        doc2.activeLayers = [layer2];
      }
    }
    return await origBatchPlay(descriptors);
  };

  const res = await f.dispatch(job('layer_mask', { document_id: 2, layer_id: 201, action: 'from_selection' }));
  assert.equal(res.success, true);
  assert.equal(res.document_id, 2);
  assert.equal(res.has_mask, true);
  assert.equal(f.ps.app.activeDocument.id, 2);
  const makeEntry = f.batchActiveDocs.find(e => e.obj === 'make');
  assert.ok(makeEntry);
  assert.equal(makeEntry.activeDocId, 2);
  assert.ok(f.maskSet.has(201));
});

test('select, layer_mask, and undo (no suspendHistory) invariants', async () => {
  const f = fixture();
  await assert.rejects(f.dispatch(job('select', { document_id: 1, mode: 'invert' })), /No active selection/);
  const rectSel = await f.dispatch(job('select', { document_id: 1, mode: 'rect', x: 10, y: 10, width: 50, height: 50 }));
  assert.equal(rectSel.has_selection, true);
  // layer_pixels + add + feather uses temp channel and cleans it up in finally
  await f.dispatch(job('select', { document_id: 1, mode: 'layer_pixels', layer_id: 2, combine: 'add', feather: 5 }));
  assert.ok(f.opsLog.some(e => e[0] === 'deleteTempChannel'));

  // layer_mask
  await assert.rejects(f.dispatch(job('layer_mask', { document_id: 1, layer_id: 2, action: 'delete' })), /no user mask/);
  const mk1 = await f.dispatch(job('layer_mask', { document_id: 1, layer_id: 2, action: 'from_selection' }));
  assert.equal(mk1.has_mask, true);
  assert.equal(mk1.replaced_existing_mask, false);
  const mk2 = await f.dispatch(job('layer_mask', { document_id: 1, layer_id: 2, action: 'reveal_all' }));
  assert.equal(mk2.replaced_existing_mask, true);
  const mkDel = await f.dispatch(job('layer_mask', { document_id: 1, layer_id: 2, action: 'delete' }));
  assert.equal(mkDel.has_mask, false);

  // undo runs inside executeAsModal WITHOUT suspendHistory
  f.history.length = 0;
  const u1 = await f.dispatch(job('undo', { document_id: 1, steps: 2 }));
  assert.deepEqual(u1, { success: true, document_id: 1, history_state: 'Open', index: 0, total: 3 });
  assert.deepEqual(f.history, []);
  const r1 = await f.dispatch(job('undo', { document_id: 1, steps: 1, redo: true }));
  assert.equal(r1.index, 1);
  assert.equal(r1.history_state, 'Brush');
});

function clientFixture(transport, dispatch) {
  const messages = [];
  const client = createClient({ transport, dispatch, status: (...args) => messages.push(args), schedule: () => 1, cancel: () => {} });
  return { client, messages };
}

test('failed result delivery retries only result; repeated ID never reruns', async () => {
  let executed = 0; let posts = 0;
  const calls = [];
  const { client } = clientFixture(async (path, token, body) => {
    calls.push(path); assert.equal(token, 'secret');
    if (path === '/health') return { success: true, protocol: 1, app: 'photoshop' };
    if (path === '/next') return { job: job('session_info') };
    posts++; if (posts === 1) throw new Error('network');
    assert.equal(body.result.success, true); return { success: true };
  }, async () => { executed++; return { success: true }; });
  assert.equal(await client.connect('secret'), true);
  await client.tick(); await client.tick(); await client.tick();
  assert.equal(executed, 1);
  assert.deepEqual(calls, ['/health', '/next', '/result', '/result', '/next', '/result']);
});

test('non-Error dispatch failures and invalid return values wrap into core/bridge result envelope', async () => {
  for (const failure of [null, undefined, 'host rejected']) {
    let executed = 0;
    const results = [];
    const { client } = clientFixture(async (path, token, body) => {
      if (path === '/health') return { success: true, protocol: 1, app: 'photoshop' };
      if (path === '/next') return { job: job('session_info') };
      results.push(body);
      return { success: true };
    }, async () => { executed++; throw failure; });
    await client.connect('secret'); await client.tick(); await client.tick();
    assert.equal(executed, 1);
    assert.deepEqual(results, [
      { id: 'j1', result: { success: false, error: { code: 'host_error', message: typeof failure === 'string' ? failure : 'Operation failed' }, outcome_unknown: true } },
      { id: 'j1', result: { success: false, error: { code: 'host_error', message: typeof failure === 'string' ? failure : 'Operation failed' }, outcome_unknown: true } }
    ]);
  }

  for (const badReturn of [null, 'oops', ['bad']]) {
    const results = [];
    const { client } = clientFixture(async (path, token, body) => {
      if (path === '/health') return { success: true, protocol: 1 };
      if (path === '/next') return { job: job('session_info') };
      results.push(body);
      return { success: true };
    }, async () => badReturn);
    await client.connect('secret'); await client.tick();
    assert.equal(results[0].result.success, false);
    assert.equal(results[0].result.error.code, 'invalid_result');
    assert.equal(results[0].result.outcome_unknown, true);
  }
});

test('result handling: stale and unknown_job clear pending; state_write_failed retries', async () => {
  for (const ack of [
    { success: true, stale: true },
    { success: false, error: { code: 'unknown_job', message: 'gone' } },
    { success: false, error: { code: 'conflicting_result', message: 'conflict' } }
  ]) {
    let nextCalls = 0;
    const { client } = clientFixture(async path => {
      if (path === '/health') return { success: true, protocol: 1, app: 'photoshop' };
      if (path === '/next') {
        nextCalls++;
        return { job: nextCalls === 1 ? job('session_info') : null };
      }
      return ack;
    }, async () => ({ success: true }));
    await client.connect('secret');
    await client.tick();
    await client.tick();
    assert.equal(nextCalls, 2);
  }

  let resultCalls = 0;
  let nextCalls = 0;
  const { client } = clientFixture(async path => {
    if (path === '/health') return { success: true, protocol: 1 };
    if (path === '/next') { nextCalls++; return { job: nextCalls === 1 ? job('session_info') : null }; }
    resultCalls++;
    return resultCalls === 1
      ? { success: false, error: { code: 'state_write_failed', message: 'disk full' } }
      : { success: true };
  }, async () => ({ success: true }));
  await client.connect('secret');
  await client.tick();
  await client.tick();
  await client.tick();
  assert.equal(resultCalls, 2);
  assert.equal(nextCalls, 2);
});

test('receipts Map is bounded FIFO without deadlock over >256 jobs', async () => {
  let seq = 0;
  let executed = 0;
  const { client } = clientFixture(async path => {
    if (path === '/health') return { success: true, protocol: 1, app: 'photoshop' };
    if (path === '/next') return { job: { id: 'job-' + (++seq), operation: 'session_info', args: {}, expires_at: 9e12 } };
    return { success: true };
  }, async () => { executed++; return { success: true }; });
  await client.connect('secret');
  for (let i = 0; i < MAX_RECEIPTS + 20; i++) await client.tick();
  assert.equal(executed, MAX_RECEIPTS + 20);
});

test('null transport rejection retries the retained result without replay', async () => {
  let executed = 0; let posts = 0;
  const { client } = clientFixture(async path => {
    if (path === '/health') return { success: true, protocol: 1 };
    if (path === '/next') return { job: job('session_info') };
    if (++posts === 1) throw null;
    return { success: true };
  }, async () => { executed++; return { success: true }; });
  await client.connect('secret'); await client.tick(); await client.tick();
  assert.equal(executed, 1);
  assert.equal(posts, 2);
});

test('polling is sequential and disconnect prevents newly received job execution', async () => {
  let resolveNext; let count = 0;
  const { client } = clientFixture(async path => {
    if (path === '/health') return { success: true, protocol: 1 };
    count++; return new Promise(resolve => { resolveNext = resolve; });
  }, async () => { throw new Error('Must not execute'); });
  await client.connect('secret');
  const first = client.tick(); await client.tick();
  assert.equal(count, 1); client.disconnect();
  resolveNext({ job: job('session_info') }); await first;
  assert.equal(count, 1);
});

test('HTTP 400 result rejection stops polling after broker restart', async () => {
  let requests = 0;
  const { client, messages } = clientFixture(async path => {
    requests++;
    if (path === '/health') return { success: true, protocol: 1 };
    if (path === '/next') return { job: job('session_info') };
    throw Object.assign(new Error('stale'), { status: 400 });
  }, async () => ({ success: true }));
  await client.connect('secret'); await client.tick(); await client.tick();
  assert.equal(requests, 3);
  assert.equal(messages.at(-1)[1], false);
});

test('invalid health protocol or mismatched app never polls', async () => {
  for (const badHealth of [{ success: true, protocol: 2 }, { success: true, protocol: 1, app: 'premiere' }]) {
    let calls = 0;
    const { client } = clientFixture(async () => { calls++; return badHealth; }, async () => ({}));
    assert.equal(await client.connect('secret'), false);
    await client.tick();
    assert.equal(calls, 1);
  }
});

test('main.js UI preserves token on failed connect, clears on success, and keeps connection on panel hide', async () => {
  function makeElement(initial = {}) {
    const listeners = {};
    const attrs = {};
    return {
      value: initial.value ?? '',
      disabled: initial.disabled ?? false,
      textContent: initial.textContent ?? '',
      focused: false,
      addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
      async trigger(type) { for (const fn of listeners[type] || []) await fn(); },
      setAttribute(k, v) { attrs[k] = v; },
      removeAttribute(k) { delete attrs[k]; },
      getAttribute(k) { return attrs[k]; },
      focus() { this.focused = true; }
    };
  }
  const elements = {
    token: makeElement({ value: 'my-valid-secret-token-32-chars-ok' }),
    connect: makeElement(),
    disconnect: makeElement({ disabled: true }),
    status: makeElement()
  };
  const docMock = { getElementById: id => elements[id] };
  let setupConfig;
  const entrypoints = { setup(cfg) { setupConfig = cfg; } };
  let shouldSucceed = false;
  let disconnects = 0;
  const clientFactory = ({ status }) => ({
    async connect() {
      status('checking', true, true);
      if (!shouldSucceed) {
        status('failed', false, false);
        return false;
      }
      status('connected', true, false);
      return true;
    },
    disconnect() {
      disconnects++;
      status('disconnected', false, false);
    }
  });

  initPanel({ entrypoints, document: docMock, dispatch: async () => ({}), clientFactory });

  // Failed connect preserves tokenInput.value and unlocks controls
  await elements.connect.trigger('click');
  assert.equal(elements.token.value, 'my-valid-secret-token-32-chars-ok');
  assert.equal(elements.connect.disabled, false);
  assert.equal(elements.token.disabled, false);

  // Successful connect clears tokenInput.value and locks controls
  shouldSucceed = true;
  await elements.connect.trigger('click');
  assert.equal(elements.token.value, '');
  assert.equal(elements.connect.disabled, true);
  assert.equal(elements.token.disabled, true);
  assert.equal(elements.disconnect.disabled, false);

  // Panel hide does NOT disconnect
  setupConfig.panels.bridgePanel.hide();
  assert.equal(disconnects, 0);

  // Panel destroy and plugin destroy DO disconnect
  setupConfig.panels.bridgePanel.destroy();
  setupConfig.plugin.destroy();
  assert.equal(disconnects, 2);
});

test('export_image and save_document do not truncate target file via createFile when pre-save steps fail', async () => {
  const f = fixture();
  await assert.rejects(
    f.dispatch(job('export_image', {
      document_id: 1,
      file_path: 'C:\\out\\existing.jpg',
      format: 'jpg',
      region: [5000, 5000, 6000, 6000]
    })),
    err => /Crop region does not intersect/.test(err.message) && err.outcome_unknown === false
  );
  assert.equal(f.storageCalls.some(c => c[0] === 'createFile'), false);

  const origDup = f.doc.duplicate;
  f.doc.duplicate = async (name, merge) => {
    const copy = await origDup(name, merge);
    copy.trim = async () => { copy.width = 0; copy.height = 0; };
    return copy;
  };
  await assert.rejects(
    f.dispatch(job('export_image', {
      document_id: 1,
      file_path: 'C:\\out\\existing.png',
      format: 'png',
      trim_transparent: true
    })),
    err => /zero size/.test(err.message) && err.outcome_unknown === false
  );
  assert.equal(f.storageCalls.some(c => c[0] === 'createFile'), false);

  f.doc.duplicate = async () => { throw new Error('duplicate failed'); };
  await assert.rejects(
    f.dispatch(job('save_document', {
      document_id: 1,
      file_path: 'C:\\out\\existing.jpg',
      format: 'jpg'
    })),
    err => /duplicate failed/.test(err.message) && err.outcome_unknown === false
  );
  assert.equal(f.storageCalls.some(c => c[0] === 'createFile'), false);
});

test('outcome_unknown is false for reads, modal lock timeouts, and pre-mutation guards; true after partial mutation', async () => {
  const f = fixture();
  f.ps.core.isModal = true;
  await assert.rejects(
    f.dispatch(job('selection_info', { document_id: 1 })),
    err => err.outcome_unknown === false
  );
  f.ps.core.isModal = false;

  await assert.rejects(
    f.dispatch(job('document_info', { document_id: 999 })),
    err => err.outcome_unknown === false
  );
  await assert.rejects(
    f.dispatch(job('update_layer', { document_id: 1, layer_id: 3, clipped: true })),
    err => err.outcome_unknown === false
  );
  await assert.rejects(
    f.dispatch(job('select', { document_id: 1, mode: 'invert' })),
    err => err.outcome_unknown === false
  );
  await assert.rejects(
    f.dispatch(job('layer_mask', { document_id: 1, layer_id: 2, action: 'delete' })),
    err => err.outcome_unknown === false
  );

  // Modal acquisition failure before callback entry -> outcome_unknown === false
  const origModal = f.ps.core.executeAsModal;
  f.ps.core.executeAsModal = async () => { throw new Error('Modal state timeout'); };
  await assert.rejects(
    f.dispatch(job('create_text_layer', { document_id: 1, text: 'Hi' })),
    err => /Modal state timeout/.test(err.message) && err.outcome_unknown === false
  );
  f.ps.core.executeAsModal = origModal;

  // Partial mutation failure -> outcome_unknown === true
  f.fail();
  await assert.rejects(
    f.dispatch(job('update_layer', { document_id: 1, layer_id: 2, name: 'Mutated', opacity: 30 })),
    err => /locked/.test(err.message) && err.outcome_unknown === true
  );
});
