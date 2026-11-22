'use strict';

const { OPERATIONS: READ_OPERATIONS, createReadInfo } = require('./read-info.js');

const own = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key);
const BUSY = 'Photoshop đang bận. Hãy kết thúc hộp thoại hoặc thao tác hiện tại rồi gọi lại.';
const DOC_MODES = ['rgb', 'cmyk', 'grayscale', 'lab'];
const DOC_FILLS = ['white', 'transparent', 'background'];
const SAVE_FORMATS = ['psd', 'jpg', 'jpeg', 'png'];
const EXPORT_FORMATS = ['jpg', 'jpeg', 'png'];
const PLACEMENTS = ['above', 'below', 'inside', 'top', 'bottom'];
const SELECT_MODES = ['rect', 'ellipse', 'all', 'none', 'invert', 'layer_pixels'];
const SELECT_COMBINES = ['replace', 'add', 'subtract', 'intersect'];
const MASK_ACTIONS = ['reveal_all', 'hide_all', 'from_selection', 'delete', 'apply', 'to_selection', 'enable', 'disable'];
const BLEND_MODE_ALIASES = {
  normal: ['NORMAL'],
  dissolve: ['DISSOLVE'],
  darken: ['DARKEN'],
  multiply: ['MULTIPLY'],
  colorburn: ['COLORBURN'],
  linearburn: ['LINEARBURN'],
  darkercolor: ['DARKERCOLOR'],
  lighten: ['LIGHTEN'],
  screen: ['SCREEN'],
  colordodge: ['COLORDODGE'],
  lineardodge: ['LINEARDODGE'],
  add: ['LINEARDODGE', 'ADD'],
  lightercolor: ['LIGHTERCOLOR'],
  overlay: ['OVERLAY'],
  softlight: ['SOFTLIGHT'],
  hardlight: ['HARDLIGHT'],
  vividlight: ['VIVIDLIGHT'],
  linearlight: ['LINEARLIGHT'],
  pinlight: ['PINLIGHT'],
  hardmix: ['HARDMIX'],
  difference: ['DIFFERENCE'],
  exclusion: ['EXCLUSION'],
  subtract: ['SUBTRACT'],
  divide: ['DIVIDE'],
  hue: ['HUE'],
  saturation: ['SATURATION'],
  color: ['COLORBLEND', 'COLOR'],
  colorblend: ['COLORBLEND', 'COLOR'],
  luminosity: ['LUMINOSITY'],
  passthrough: ['PASSTHROUGH']
};

function validationError(message, code = 'validation_error') {
  const err = new Error(message);
  err.code = code;
  err.outcome_unknown = false;
  return err;
}

function object(value, label) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw validationError(`${label} must be an object`);
}

function keys(value, allowed) {
  for (const key of Object.keys(value)) {
    if (!allowed.includes(key)) throw validationError(`Unknown argument: ${key}`);
  }
}

function id(value, label) {
  if (!Number.isSafeInteger(value) || value <= 0) throw validationError(`${label} must be a positive integer`);
}

function finiteNumber(value, label, low = null, high = null, integer = false) {
  if (typeof value !== 'number' || !Number.isFinite(value)) throw validationError(`${label} must be a finite number`);
  if (integer && !Number.isSafeInteger(value)) throw validationError(`${label} must be an integer`);
  if (low !== null && value < low) throw validationError(`${label} must be >= ${low}`);
  if (high !== null && value > high) throw validationError(`${label} must be <= ${high}`);
}

function shortText(value, label, maxLength = 255, allowEmpty = false) {
  if (typeof value !== 'string') throw validationError(`${label} must be a string`);
  if (allowEmpty && value === '') return;
  if (!value.trim() || value.length > maxLength || /[\x00-\x1f\x7f]/.test(value)) {
    throw validationError(`${label} must be 1–${maxLength} characters without control characters`);
  }
}

function bodyText(value, label) {
  if (typeof value !== 'string' || !value.trim() || value.length > 32768 || /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(value)) {
    throw validationError(`${label} must be a nonempty string without forbidden control characters`);
  }
}

function assertBoolean(value, label) {
  if (typeof value !== 'boolean') throw validationError(`${label} must be boolean`);
}

function assertFresh(job, now) {
  if (typeof job.expires_at !== 'number' || !Number.isFinite(job.expires_at) || job.expires_at <= now()) {
    throw validationError('Job expired or invalid expires_at', 'expired');
  }
}

function validate(job, now) {
  object(job, 'job');
  if (typeof job.id !== 'string' || !job.id || job.id.length > 256) throw validationError('Invalid job id');
  assertFresh(job, now);
  const args = job.args;
  object(args, 'args');
  switch (job.operation) {
    case 'get_session_info':
    case 'get_selection_info':
    case 'session_info':
      keys(args, []);
      break;
    case 'get_active_document_info':
      keys(args, ['include_layers', 'max_depth']);
      if (own(args, 'include_layers')) assertBoolean(args.include_layers, 'include_layers');
      if (own(args, 'max_depth') && !Number.isSafeInteger(args.max_depth)) throw validationError('max_depth must be an integer');
      break;
    case 'document_info':
      keys(args, ['document_id', 'include_layers', 'max_depth']);
      if (own(args, 'document_id')) id(args.document_id, 'document_id');
      if (own(args, 'include_layers')) assertBoolean(args.include_layers, 'include_layers');
      if (own(args, 'max_depth') && (!Number.isSafeInteger(args.max_depth) || args.max_depth < -1)) {
        throw validationError('max_depth must be -1 or a nonnegative integer');
      }
      break;
    case 'selection_info':
      keys(args, ['document_id']);
      if (own(args, 'document_id')) id(args.document_id, 'document_id');
      break;
    case 'activate_document':
      keys(args, ['document_id', 'name']);
      if (!own(args, 'document_id') && !own(args, 'name')) throw validationError('Specify document_id or name');
      if (own(args, 'document_id')) id(args.document_id, 'document_id');
      if (own(args, 'name')) shortText(args.name, 'name');
      break;
    case 'close_document':
      keys(args, ['document_id', 'save']);
      if (own(args, 'document_id')) id(args.document_id, 'document_id');
      if (own(args, 'save')) assertBoolean(args.save, 'save');
      break;
    case 'create_document':
      keys(args, ['width', 'height', 'name', 'mode', 'resolution', 'fill']);
      if (own(args, 'width')) finiteNumber(args.width, 'width', 1, 300000, true);
      if (own(args, 'height')) finiteNumber(args.height, 'height', 1, 300000, true);
      if (own(args, 'name')) shortText(args.name, 'name');
      if (own(args, 'mode') && (typeof args.mode !== 'string' || !DOC_MODES.includes(args.mode.toLowerCase()))) {
        throw validationError(`mode must be one of: ${DOC_MODES.join(', ')}`);
      }
      if (own(args, 'resolution')) {
        finiteNumber(args.resolution, 'resolution', null, 24000);
        if (args.resolution <= 0) throw validationError('resolution must be > 0');
      }
      if (own(args, 'fill') && (typeof args.fill !== 'string' || !DOC_FILLS.includes(args.fill.toLowerCase()))) {
        throw validationError(`fill must be one of: ${DOC_FILLS.join(', ')}`);
      }
      break;
    case 'open_document':
      keys(args, ['file_path']);
      if (!own(args, 'file_path')) throw validationError('file_path is required');
      shortText(args.file_path, 'file_path', 32768);
      break;
    case 'save_document': {
      keys(args, ['document_id', 'file_path', 'format', 'quality']);
      if (own(args, 'document_id')) id(args.document_id, 'document_id');
      if (own(args, 'file_path')) shortText(args.file_path, 'file_path', 32768, true);
      if (own(args, 'format') && (typeof args.format !== 'string' || !SAVE_FORMATS.includes(args.format.toLowerCase()))) {
        throw validationError(`format must be one of: ${SAVE_FORMATS.join(', ')}`);
      }
      if (own(args, 'quality')) finiteNumber(args.quality, 'quality', 0, 12, true);
      const fmt = own(args, 'format') ? args.format.toLowerCase() : 'psd';
      if ((!own(args, 'file_path') || !args.file_path) && fmt !== 'psd') {
        throw validationError('file_path is required when saving as jpg or png');
      }
      break;
    }
    case 'export_image':
      keys(args, ['document_id', 'file_path', 'format', 'quality', 'max_size', 'trim_transparent', 'region']);
      if (!own(args, 'file_path')) throw validationError('file_path is required');
      shortText(args.file_path, 'file_path', 32768);
      if (own(args, 'document_id')) id(args.document_id, 'document_id');
      if (own(args, 'format') && (typeof args.format !== 'string' || !EXPORT_FORMATS.includes(args.format.toLowerCase()))) {
        throw validationError(`format must be one of: ${EXPORT_FORMATS.join(', ')}`);
      }
      if (own(args, 'quality')) finiteNumber(args.quality, 'quality', 0, 12, true);
      if (own(args, 'max_size')) finiteNumber(args.max_size, 'max_size', 0, 300000, true);
      if (own(args, 'trim_transparent')) assertBoolean(args.trim_transparent, 'trim_transparent');
      if (own(args, 'region')) {
        if (!Array.isArray(args.region) || args.region.length !== 4) throw validationError('region must be [left, top, right, bottom]');
        for (const coord of args.region) finiteNumber(coord, 'region coordinate', -1000000, 1000000);
        if (args.region[2] <= args.region[0] || args.region[3] <= args.region[1]) {
          throw validationError('region requires right > left and bottom > top');
        }
      }
      break;
    case 'create_text_layer':
      keys(args, ['document_id', 'text', 'x', 'y', 'size', 'color_r', 'color_g', 'color_b', 'font', 'name']);
      if (!own(args, 'text')) throw validationError('text is required');
      bodyText(args.text, 'text');
      if (own(args, 'document_id')) id(args.document_id, 'document_id');
      if (own(args, 'x')) finiteNumber(args.x, 'x', -1000000, 1000000);
      if (own(args, 'y')) finiteNumber(args.y, 'y', -1000000, 1000000);
      if (own(args, 'size')) {
        finiteNumber(args.size, 'size', null, 10000);
        if (args.size <= 0) throw validationError('size must be > 0');
      }
      for (const ch of ['color_r', 'color_g', 'color_b']) {
        if (own(args, ch)) finiteNumber(args[ch], ch, 0, 255);
      }
      if (own(args, 'font')) shortText(args.font, 'font', 255, true);
      if (own(args, 'name')) shortText(args.name, 'name', 255, true);
      break;
    case 'create_solid_color_layer':
      keys(args, ['document_id', 'color_r', 'color_g', 'color_b', 'name']);
      if (own(args, 'document_id')) id(args.document_id, 'document_id');
      for (const ch of ['color_r', 'color_g', 'color_b']) {
        if (own(args, ch)) finiteNumber(args[ch], ch, 0, 255);
      }
      if (own(args, 'name')) shortText(args.name, 'name');
      break;
    case 'create_group':
      keys(args, ['document_id', 'name', 'layer_ids']);
      if (own(args, 'document_id')) id(args.document_id, 'document_id');
      if (own(args, 'name')) shortText(args.name, 'name');
      if (own(args, 'layer_ids')) {
        if (!Array.isArray(args.layer_ids) || args.layer_ids.length > 1000) {
          throw validationError('layer_ids must be an array of at most 1000 positive integers');
        }
        const seen = new Set();
        for (const layerId of args.layer_ids) {
          id(layerId, 'layer_ids entry');
          if (seen.has(layerId)) throw validationError('layer_ids must not contain duplicates');
          seen.add(layerId);
        }
      }
      break;
    case 'update_layer':
      keys(args, ['document_id', 'layer_id', 'name', 'visible', 'opacity', 'fill_opacity', 'blend_mode', 'clipped', 'text', 'select']);
      id(args.document_id, 'document_id');
      id(args.layer_id, 'layer_id');
      if (!['name', 'visible', 'opacity', 'fill_opacity', 'blend_mode', 'clipped', 'text', 'select'].some(key => own(args, key))) {
        throw validationError('At least one layer property is required');
      }
      if (own(args, 'name')) shortText(args.name, 'name');
      if (own(args, 'visible')) assertBoolean(args.visible, 'visible');
      if (own(args, 'opacity')) finiteNumber(args.opacity, 'opacity', 0, 100);
      if (own(args, 'fill_opacity')) finiteNumber(args.fill_opacity, 'fill_opacity', 0, 100);
      if (own(args, 'blend_mode')) {
        shortText(args.blend_mode, 'blend_mode', 64);
        const norm = args.blend_mode.trim().toLowerCase().replace(/[_\s]/g, '');
        if (!own(BLEND_MODE_ALIASES, norm)) throw validationError(`Unsupported blend_mode: ${args.blend_mode}`);
      }
      if (own(args, 'clipped')) assertBoolean(args.clipped, 'clipped');
      if (own(args, 'text')) bodyText(args.text, 'text');
      if (own(args, 'select')) assertBoolean(args.select, 'select');
      break;
    case 'transform_layer':
      keys(args, ['document_id', 'layer_id', 'x', 'y', 'dx', 'dy', 'width', 'height', 'scale_percent', 'rotate']);
      if (own(args, 'document_id')) id(args.document_id, 'document_id');
      id(args.layer_id, 'layer_id');
      for (const key of ['x', 'y', 'dx', 'dy', 'rotate']) {
        if (own(args, key)) finiteNumber(args[key], key, -1000000, 1000000);
      }
      for (const key of ['width', 'height', 'scale_percent']) {
        if (own(args, key)) {
          finiteNumber(args[key], key, null, 1000000);
          if (args[key] <= 0) throw validationError(`${key} must be > 0`);
        }
      }
      if (own(args, 'scale_percent') && (own(args, 'width') || own(args, 'height'))) {
        throw validationError('Do not combine scale_percent with width or height');
      }
      break;
    case 'duplicate_layer':
      keys(args, ['document_id', 'layer_id', 'new_name', 'to_document_id']);
      if (own(args, 'document_id')) id(args.document_id, 'document_id');
      if (own(args, 'layer_id')) id(args.layer_id, 'layer_id');
      if (own(args, 'to_document_id')) id(args.to_document_id, 'to_document_id');
      if (own(args, 'new_name')) shortText(args.new_name, 'new_name', 255, true);
      break;
    case 'delete_layer':
      keys(args, ['document_id', 'layer_id']);
      if (own(args, 'document_id')) id(args.document_id, 'document_id');
      id(args.layer_id, 'layer_id');
      break;
    case 'arrange_layer':
      keys(args, ['document_id', 'layer_id', 'placement', 'target_layer_id']);
      if (own(args, 'document_id')) id(args.document_id, 'document_id');
      id(args.layer_id, 'layer_id');
      if (!own(args, 'placement') || typeof args.placement !== 'string' || !PLACEMENTS.includes(args.placement)) {
        throw validationError(`placement must be one of: ${PLACEMENTS.join(', ')}`);
      }
      if (['above', 'below', 'inside'].includes(args.placement)) {
        if (!own(args, 'target_layer_id')) throw validationError(`target_layer_id is required for placement ${args.placement}`);
        id(args.target_layer_id, 'target_layer_id');
      } else if (own(args, 'target_layer_id')) {
        throw validationError(`target_layer_id is not supported for placement ${args.placement}`);
      }
      break;
    case 'select':
      keys(args, ['document_id', 'mode', 'x', 'y', 'width', 'height', 'layer_id', 'feather', 'combine']);
      if (own(args, 'document_id')) id(args.document_id, 'document_id');
      if (!own(args, 'mode') || typeof args.mode !== 'string' || !SELECT_MODES.includes(args.mode)) {
        throw validationError(`mode must be one of: ${SELECT_MODES.join(', ')}`);
      }
      for (const key of ['x', 'y', 'width', 'height']) {
        if (own(args, key)) finiteNumber(args[key], key, -1000000, 1000000);
      }
      if (own(args, 'layer_id')) id(args.layer_id, 'layer_id');
      if (own(args, 'feather')) finiteNumber(args.feather, 'feather', 0, 10000);
      if (own(args, 'combine') && (typeof args.combine !== 'string' || !SELECT_COMBINES.includes(args.combine))) {
        throw validationError(`combine must be one of: ${SELECT_COMBINES.join(', ')}`);
      }
      if ((args.mode === 'rect' || args.mode === 'ellipse') && (!(args.width > 0) || !(args.height > 0))) {
        throw validationError(`mode ${args.mode} requires width > 0 and height > 0`);
      }
      break;
    case 'layer_mask':
      keys(args, ['document_id', 'layer_id', 'action']);
      if (own(args, 'document_id')) id(args.document_id, 'document_id');
      if (own(args, 'layer_id')) id(args.layer_id, 'layer_id');
      if (own(args, 'action') && (typeof args.action !== 'string' || !MASK_ACTIONS.includes(args.action))) {
        throw validationError(`action must be one of: ${MASK_ACTIONS.join(', ')}`);
      }
      break;
    case 'undo':
      keys(args, ['document_id', 'steps', 'redo']);
      if (own(args, 'document_id')) id(args.document_id, 'document_id');
      if (own(args, 'steps')) finiteNumber(args.steps, 'steps', 1, 1000, true);
      if (own(args, 'redo')) assertBoolean(args.redo, 'redo');
      break;
    default:
      throw validationError('Unsupported operation');
  }
  return args;
}

function findDocument(app, documentId) {
  const docs = Array.from(app.documents);
  const target = documentId === undefined ? app.activeDocument : docs.find(doc => doc.id === documentId);
  if (!target || !docs.some(doc => doc.id === target.id)) throw new Error('Document is no longer open');
  return target;
}

function children(layer, constants) {
  return layer.kind === constants.LayerKind?.GROUP ? Array.from(layer.layers || []) : [];
}

function findLayer(doc, layerId, constants) {
  const stack = Array.from(doc.layers);
  while (stack.length) {
    const layer = stack.pop();
    if (layer.id === layerId) return layer;
    stack.push(...children(layer, constants));
  }
  throw new Error('Layer is no longer present in the specified document');
}

function isDescendant(ancestor, candidate, constants) {
  const stack = [...children(ancestor, constants)];
  while (stack.length) {
    const item = stack.pop();
    if (item.id === candidate.id) return true;
    stack.push(...children(item, constants));
  }
  return false;
}

function layerInfo(layer) {
  const info = { id: layer.id, name: layer.name, visible: layer.visible, opacity: layer.opacity, kind: layer.kind };
  if (layer.fillOpacity !== undefined) info.fill_opacity = layer.fillOpacity;
  if (layer.isClippingMask !== undefined) info.clipped = layer.isClippingMask;
  if (layer.blendMode !== undefined) info.blend_mode = layer.blendMode;
  return info;
}

function layerTree(layers, maxDepth, constants, depth = 0) {
  return Array.from(layers, layer => {
    const result = layerInfo(layer);
    if (layer.kind === constants.LayerKind?.GROUP) {
      const nested = children(layer, constants);
      result.children = maxDepth === -1 || depth < maxDepth ? layerTree(nested, maxDepth, constants, depth + 1) : [];
      result.children_truncated = maxDepth !== -1 && depth >= maxDepth && nested.length > 0;
    }
    return result;
  });
}

function docSummary(doc, activeId) {
  return {
    id: doc.id,
    name: doc.name,
    width: doc.width,
    height: doc.height,
    resolution: doc.resolution,
    mode: doc.mode,
    path: doc.cloudDocument ? null : doc.path || null,
    saved: Boolean(doc.saved),
    is_active: doc.id === activeId
  };
}

function roundPx(value) {
  return Math.round(value * 100) / 100;
}

function rectObj(rect) {
  const left = roundPx(rect.left);
  const top = roundPx(rect.top);
  const right = roundPx(rect.right);
  const bottom = roundPx(rect.bottom);
  return { left, top, right, bottom, width: roundPx(right - left), height: roundPx(bottom - top) };
}

function splitPath(filePath) {
  const normalized = filePath.replace(/\\/g, '/');
  const idx = normalized.lastIndexOf('/');
  if (idx < 0) throw validationError('file_path must be an absolute path');
  const dir = idx === 2 && normalized[1] === ':' ? normalized.slice(0, 3) : normalized.slice(0, idx) || '/';
  const base = normalized.slice(idx + 1);
  if (!base) throw validationError('file_path must include a file name');
  return { dir, base };
}

function toFileUrl(filePath) {
  const normalized = filePath.replace(/\\/g, '/');
  const encoded = encodeURI(normalized).replace(/#/g, '%23').replace(/\?/g, '%3F');
  if (/^[A-Za-z]:\//.test(normalized)) return 'file:///' + encoded;
  if (normalized.startsWith('/')) return 'file://' + encoded;
  return encoded;
}

function normalizePathCompare(filePath) {
  return String(filePath || '').replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase();
}

function resolveStorage(injected) {
  if (injected) return injected;
  return require('uxp').storage.localFileSystem;
}

function resolveBlendMode(raw, constants) {
  const norm = raw.trim().toLowerCase().replace(/[_\s]/g, '');
  const keysList = BLEND_MODE_ALIASES[norm];
  if (!keysList) throw validationError(`Unsupported blend_mode: ${raw}`);
  const table = constants.BlendMode || {};
  for (const enumKey of keysList) {
    if (own(table, enumKey)) return { enumValue: table[enumKey], isPassThrough: enumKey === 'PASSTHROUGH' };
  }
  throw new Error(`BlendMode.${keysList[0]} is unavailable in host constants`);
}

function resolveEnum(table, key, fallback = null) {
  if (table && own(table, key)) return table[key];
  if (fallback && table && own(table, fallback)) return table[fallback];
  return undefined;
}

function makeRgbColor(app, r, g, b) {
  const color = new app.SolidColor();
  color.rgb.red = r;
  color.rgb.green = g;
  color.rgb.blue = b;
  return color;
}

async function prepareBitmapAndDepth(doc, constants) {
  const docModes = constants.DocumentMode || {};
  const changeModes = constants.ChangeMode || docModes;
  if (docModes.BITMAP !== undefined && doc.mode === docModes.BITMAP) {
    await doc.changeMode(changeModes.GRAYSCALE ?? docModes.GRAYSCALE);
  }
  if (docModes.RGB !== undefined && doc.mode !== docModes.RGB) {
    await doc.changeMode(changeModes.RGB ?? docModes.RGB);
  }
  const eight = constants.BitsPerChannelType?.EIGHT;
  if (eight !== undefined && doc.bitsPerChannel !== eight) {
    doc.bitsPerChannel = eight;
  }
}

async function flattenOnWhite(app, doc) {
  const prevBg = app.backgroundColor;
  try {
    app.backgroundColor = makeRgbColor(app, 255, 255, 255);
    await doc.flatten();
  } finally {
    try { app.backgroundColor = prevBg; } catch (_) {}
  }
}

function checkBatchResult(values, fallbackMessage) {
  if (!Array.isArray(values)) return;
  for (const item of values) {
    if (item && String(item._obj).toLowerCase() === 'error') {
      throw new Error(item.message || fallbackMessage);
    }
  }
}

const MODAL_TIMEOUT_SECONDS = 5;

function markKnownIfUnset(error, mutated) {
  if (error && typeof error === 'object' && typeof error.outcome_unknown !== 'boolean') {
    error.outcome_unknown = Boolean(mutated);
  }
  return error;
}

function createDispatcher(photoshop, now = () => Date.now() / 1000, storage = null) {
  const { app, core, constants, action } = photoshop;
  const readInfo = createReadInfo(photoshop);

  async function runModal(commandName, fn, state) {
    try {
      return await core.executeAsModal(fn, { commandName, timeOut: MODAL_TIMEOUT_SECONDS });
    } catch (error) {
      throw markKnownIfUnset(error instanceof Error ? error : new Error(String(error || 'Modal operation failed')), state.mutated);
    }
  }

  async function withHistory(docId, commandName, job, state, fn) {
    return await runModal(commandName, async context => {
      assertFresh(job, now);
      if (context.isCancelled) throw new Error('Operation cancelled');
      const suspension = await context.hostControl.suspendHistory({ documentID: docId, name: commandName });
      try {
        assertFresh(job, now);
        if (context.isCancelled) throw new Error('Operation cancelled');
        const result = await fn(context);
        if (context.isCancelled) throw new Error('Operation cancelled');
        await context.hostControl.resumeHistory(suspension, true);
        return result;
      } catch (error) {
        try { await context.hostControl.resumeHistory(suspension, false); }
        catch (_) {
          state.mutated = true;
          throw new Error('Operation failed; explicit rollback failed. Photoshop will cancel suspended history when this modal throws.');
        }
        throw error;
      }
    }, state);
  }

  async function selectLayerInDoc(docId, layerId) {
    const res = await action.batchPlay([{
      _obj: 'select',
      _target: [{ _ref: 'layer', _id: layerId }, { _ref: 'document', _id: docId }],
      makeVisible: false
    }], {});
    checkBatchResult(res, 'Failed to select layer');
  }

  async function queryHasUserMask(docId, layerId) {
    const res = await action.batchPlay([{
      _obj: 'get',
      _target: [{ _property: 'hasUserMask' }, { _ref: 'layer', _id: layerId }, { _ref: 'document', _id: docId }],
      _options: { dialogOptions: 'silent' }
    }], {});
    const item = res && res[0];
    if (!item) return false;
    if (String(item._obj).toLowerCase() === 'error') {
      if (item.result === -25922) return false;
      throw new Error(item.message || 'Failed to read mask status');
    }
    return item.hasUserMask === true;
  }

  return async job => {
    const args = validate(job, now);
    const state = { mutated: false };
    try {
      if (READ_OPERATIONS.includes(job.operation)) return await readInfo(job.operation, args);

      if (job.operation === 'session_info') {
        const documents = Array.from(app.documents, doc => ({ id: doc.id, name: doc.name }));
        return {
          success: true,
          version: app.version,
          active_document_id: documents.length ? app.activeDocument.id : null,
          documents
        };
      }

      if (job.operation === 'selection_info') {
        if (args.document_id === undefined) return await readInfo('get_selection_info', {});
        if (core.isModal || (await core.getActiveTool()).isModal) throw new Error(BUSY);
        const doc = findDocument(app, args.document_id);
        const rect = doc.selection.bounds;
        return {
          success: true,
          document_id: doc.id,
          ...(rect ? { has_selection: true, bounds: rectObj(rect) } : { has_selection: false })
        };
      }

      if (job.operation === 'document_info') {
        const doc = findDocument(app, args.document_id);
        const document = {
          id: doc.id,
          name: doc.name,
          width: doc.width,
          height: doc.height,
          resolution: doc.resolution,
          mode: doc.mode
        };
        if (args.include_layers !== false) {
          document.layers = layerTree(doc.layers, args.max_depth === undefined ? -1 : args.max_depth, constants);
        }
        return { success: true, document };
      }

      if (job.operation === 'activate_document') {
        return await runModal('AI Kit: kích hoạt tài liệu', async context => {
          assertFresh(job, now);
          if (context.isCancelled) throw new Error('Operation cancelled');
          const docs = Array.from(app.documents);
          let target;
          if (own(args, 'document_id')) {
            target = docs.find(doc => doc.id === args.document_id);
            if (!target) throw new Error('Document is no longer open');
            if (own(args, 'name') && target.name !== args.name) {
              throw new Error(`Document ${args.document_id} name does not match '${args.name}'`);
            }
          } else {
            const matches = docs.filter(doc => doc.name === args.name);
            if (matches.length === 0) throw new Error(`Document not found: ${args.name}`);
            if (matches.length > 1) throw new Error(`Multiple open documents match name: ${args.name}`);
            target = matches[0];
          }
          state.mutated = true;
          app.activeDocument = target;
          return { success: true, document: docSummary(target, target.id) };
        }, state);
      }

      if (job.operation === 'close_document') {
        return await runModal('AI Kit: đóng tài liệu', async context => {
          assertFresh(job, now);
          if (context.isCancelled) throw new Error('Operation cancelled');
          const liveDoc = findDocument(app, args.document_id);
          const docId = liveDoc.id;
          const save = Boolean(args.save);
          if (save && !liveDoc.cloudDocument && !liveDoc.path) {
            throw new Error('Document has never been saved. Save with file_path first.');
          }
          const saveOption = save ? constants.SaveOptions.SAVECHANGES : constants.SaveOptions.DONOTSAVECHANGES;
          state.mutated = true;
          await liveDoc.close(saveOption);
          return { success: true, document_id: docId, closed: true, saved: save };
        }, state);
      }

      if (job.operation === 'create_document') {
        return await runModal('AI Kit: tạo tài liệu', async context => {
          assertFresh(job, now);
          if (context.isCancelled) throw new Error('Operation cancelled');
          const modeKey = (args.mode || 'rgb').toLowerCase();
          const modeTable = constants.NewDocumentMode || constants.DocumentMode || {};
          const modeEnum = resolveEnum(modeTable, modeKey.toUpperCase());
          const fillKey = (args.fill || 'white').toLowerCase();
          const fillEnumKey = fillKey === 'background' ? 'BACKGROUNDCOLOR' : fillKey.toUpperCase();
          const fillEnum = resolveEnum(constants.DocumentFill || {}, fillEnumKey, fillKey.toUpperCase());
          state.mutated = true;
          const created = await app.createDocument({
            width: args.width ?? 1000,
            height: args.height ?? 1000,
            resolution: args.resolution ?? 72,
            name: args.name ?? 'Untitled',
            mode: modeEnum,
            fill: fillEnum
          });
          const doc = created || app.activeDocument;
          return { success: true, document: docSummary(doc, app.activeDocument ? app.activeDocument.id : doc.id) };
        }, state);
      }

      if (job.operation === 'open_document') {
        return await runModal('AI Kit: mở tài liệu', async context => {
          assertFresh(job, now);
          if (context.isCancelled) throw new Error('Operation cancelled');
          const wanted = normalizePathCompare(args.file_path);
          const existing = Array.from(app.documents).find(doc => !doc.cloudDocument && doc.path && normalizePathCompare(doc.path) === wanted);
          if (existing) {
            state.mutated = true;
            app.activeDocument = existing;
            return { success: true, document: docSummary(existing, existing.id), already_open: true };
          }
          const fs = resolveStorage(storage);
          const entry = await fs.getEntryWithUrl(toFileUrl(args.file_path));
          if (!entry || entry.isFile === false) throw new Error(`File not found: ${args.file_path}`);
          state.mutated = true;
          const doc = (await app.open(entry)) || app.activeDocument;
          return { success: true, document: docSummary(doc, app.activeDocument ? app.activeDocument.id : doc.id) };
        }, state);
      }

      if (job.operation === 'save_document') {
        return await runModal('AI Kit: lưu tài liệu', async context => {
          assertFresh(job, now);
          if (context.isCancelled) throw new Error('Operation cancelled');
          const liveDoc = findDocument(app, args.document_id);
          const rawFmt = (args.format || 'psd').toLowerCase();
          const fmt = rawFmt === 'jpeg' ? 'jpg' : rawFmt;
          const quality = args.quality ?? 10;
          if (!args.file_path) {
            if (!liveDoc.path && !liveDoc.cloudDocument) {
              throw new Error('Document has never been saved; provide file_path.');
            }
            state.mutated = true;
            await liveDoc.save();
            return {
              success: true,
              document_id: liveDoc.id,
              file_path: liveDoc.cloudDocument ? null : liveDoc.path || null,
              format: 'psd'
            };
          }
          const fs = resolveStorage(storage);
          const { dir, base } = splitPath(args.file_path);
          const folder = await fs.getEntryWithUrl(toFileUrl(dir));
          if (fmt === 'psd') {
            state.mutated = true;
            const fileEntry = await folder.createFile(base, { overwrite: true });
            if (liveDoc.saveAs && typeof liveDoc.saveAs.psd === 'function') {
              await liveDoc.saveAs.psd(fileEntry, {}, false);
            } else {
              const token = fs.createSessionToken(fileEntry);
              const res = await action.batchPlay([{
                _obj: 'save',
                as: { _obj: 'photoshop35Format' },
                in: { _path: token, _kind: 'local' },
                documentID: liveDoc.id,
                copy: false
              }], {});
              checkBatchResult(res, 'Failed to save PSD');
            }
          } else {
            const prevActive = app.activeDocument;
            const copy = await liveDoc.duplicate('mcp_save_tmp', true);
            try {
              app.activeDocument = copy;
              await prepareBitmapAndDepth(copy, constants);
              if (fmt === 'jpg') {
                await flattenOnWhite(app, copy);
                state.mutated = true;
                const fileEntry = await folder.createFile(base, { overwrite: true });
                await copy.saveAs.jpg(fileEntry, { quality }, true);
              } else {
                state.mutated = true;
                const fileEntry = await folder.createFile(base, { overwrite: true });
                await copy.saveAs.png(fileEntry, {}, true);
              }
            } finally {
              try { await copy.close(constants.SaveOptions.DONOTSAVECHANGES); } catch (_) {}
              if (prevActive) { try { app.activeDocument = prevActive; } catch (_) {} }
            }
          }
          return { success: true, document_id: liveDoc.id, file_path: args.file_path, format: fmt };
        }, state);
      }

      if (job.operation === 'export_image') {
        return await runModal('AI Kit: xuất ảnh', async context => {
          assertFresh(job, now);
          if (context.isCancelled) throw new Error('Operation cancelled');
          const liveDoc = findDocument(app, args.document_id);
          const rawFmt = (args.format || 'jpg').toLowerCase();
          const fmt = rawFmt === 'jpeg' ? 'jpg' : rawFmt;
          const quality = args.quality ?? 10;
          const maxSize = args.max_size ?? 0;
          const fs = resolveStorage(storage);
          const { dir, base } = splitPath(args.file_path);
          const folder = await fs.getEntryWithUrl(toFileUrl(dir));
          const prevActive = app.activeDocument;
          const copy = await liveDoc.duplicate('mcp_export_tmp', true);
          let width;
          let height;
          try {
            app.activeDocument = copy;
            if (args.region) {
              const cl = Math.max(0, args.region[0]);
              const ct = Math.max(0, args.region[1]);
              const cr = Math.min(copy.width, args.region[2]);
              const cb = Math.min(copy.height, args.region[3]);
              if (cl >= cr || ct >= cb) throw new Error('Crop region does not intersect document bounds');
              await copy.crop({ left: cl, top: ct, right: cr, bottom: cb });
            }
            if (maxSize > 0 && (copy.width > maxSize || copy.height > maxSize)) {
              const scale = maxSize / Math.max(copy.width, copy.height);
              const nw = Math.max(1, Math.round(copy.width * scale));
              const nh = Math.max(1, Math.round(copy.height * scale));
              await copy.resizeImage(nw, nh, undefined, constants.ResampleMethod?.BICUBIC);
            }
            await prepareBitmapAndDepth(copy, constants);
            if (fmt === 'png' && args.trim_transparent) {
              await copy.trim(constants.TrimType?.TRANSPARENT);
              if (copy.width <= 0 || copy.height <= 0) throw new Error('Trimmed image has zero size');
            }
            if (fmt === 'jpg') {
              await flattenOnWhite(app, copy);
              state.mutated = true;
              const fileEntry = await folder.createFile(base, { overwrite: true });
              await copy.saveAs.jpg(fileEntry, { quality }, true);
            } else {
              state.mutated = true;
              const fileEntry = await folder.createFile(base, { overwrite: true });
              await copy.saveAs.png(fileEntry, {}, true);
            }
            width = Math.round(copy.width);
            height = Math.round(copy.height);
          } finally {
            try { await copy.close(constants.SaveOptions.DONOTSAVECHANGES); } catch (_) {}
            if (prevActive) { try { app.activeDocument = prevActive; } catch (_) {} }
          }
          return { success: true, document_id: liveDoc.id, file_path: args.file_path, format: fmt, width, height };
        }, state);
      }

      if (job.operation === 'create_text_layer') {
        const doc = findDocument(app, args.document_id);
        return await withHistory(doc.id, 'AI Kit: tạo layer chữ', job, state, async () => {
          const liveDoc = findDocument(app, args.document_id);
          const color = makeRgbColor(app, args.color_r ?? 0, args.color_g ?? 0, args.color_b ?? 0);
          const options = {
            contents: args.text,
            fontSize: args.size ?? 24,
            position: { x: args.x ?? 100, y: args.y ?? 100 },
            textColor: color
          };
          if (args.font) options.fontName = args.font;
          if (args.name) options.name = args.name;
          state.mutated = true;
          const created = await liveDoc.createTextLayer(options);
          const layer = created || (liveDoc.activeLayers && liveDoc.activeLayers[0]);
          return { success: true, document_id: liveDoc.id, layer: layerInfo(layer) };
        });
      }

      if (job.operation === 'create_solid_color_layer') {
        const doc = findDocument(app, args.document_id);
        return await withHistory(doc.id, 'AI Kit: tạo layer màu', job, state, async () => {
          const liveDoc = findDocument(app, args.document_id);
          state.mutated = true;
          app.activeDocument = liveDoc;
          const layerName = args.name || 'Color Fill';
          const res = await action.batchPlay([{
            _obj: 'make',
            _target: [{ _ref: 'contentLayer' }],
            using: {
              _obj: 'contentLayer',
              name: layerName,
              type: {
                _obj: 'solidColorLayer',
                color: {
                  _obj: 'RGBColor',
                  red: args.color_r ?? 255,
                  grain: args.color_g ?? 0,
                  blue: args.color_b ?? 0
                }
              }
            }
          }], {});
          checkBatchResult(res, 'Failed to create solid color layer');
          const layer = liveDoc.activeLayers && liveDoc.activeLayers[0];
          return { success: true, document_id: liveDoc.id, layer: layerInfo(layer) };
        });
      }

      if (job.operation === 'create_group') {
        const doc = findDocument(app, args.document_id);
        return await withHistory(doc.id, 'AI Kit: tạo nhóm layer', job, state, async () => {
          const liveDoc = findDocument(app, args.document_id);
          const targets = [];
          for (const layerId of args.layer_ids || []) {
            const item = findLayer(liveDoc, layerId, constants);
            if (item.isBackgroundLayer) throw new Error('Cannot place Background layer inside a group');
            targets.push(item);
          }
          for (let i = 0; i < targets.length; i++) {
            for (let j = 0; j < targets.length; j++) {
              if (i !== j && isDescendant(targets[i], targets[j], constants)) {
                throw new Error('Cannot group both a parent group and its descendant layer together');
              }
            }
          }
          state.mutated = true;
          const group = await liveDoc.createLayerGroup({ name: args.name || 'Group' });
          if (targets.length > 0) {
            await group.move(targets[0], constants.ElementPlacement.PLACEBEFORE);
            for (let i = targets.length - 1; i >= 0; i--) {
              await targets[i].move(group, constants.ElementPlacement.INSIDE);
            }
          }
          return { success: true, document_id: liveDoc.id, group: layerInfo(group) };
        });
      }

      if (job.operation === 'update_layer') {
        const doc = findDocument(app, args.document_id);
        findLayer(doc, args.layer_id, constants);
        return await runModal('AI Kit: cập nhật lớp', async context => {
          assertFresh(job, now);
          if (context.isCancelled) throw new Error('Operation cancelled');
          // Re-resolve IDs after waiting for the modal lock; never fall back to active document.
          const liveDoc = findDocument(app, args.document_id);
          const layer = findLayer(liveDoc, args.layer_id, constants);
          const suspension = await context.hostControl.suspendHistory({ documentID: liveDoc.id, name: 'AI Kit: cập nhật lớp' });
          try {
            assertFresh(job, now);
            if (context.isCancelled) throw new Error('Operation cancelled');
            const isBg = Boolean(layer.isBackgroundLayer);
            const isGroup = layer.kind === constants.LayerKind?.GROUP;
            if (isBg) {
              if (own(args, 'visible') && args.visible === false) throw new Error('Cannot hide Background layer');
              if (own(args, 'opacity') || own(args, 'fill_opacity') || own(args, 'blend_mode') || own(args, 'clipped')) {
                throw new Error('Cannot change opacity, fill_opacity, blend_mode, or clipped on Background layer');
              }
            }
            if (isGroup && (own(args, 'fill_opacity') || own(args, 'clipped') || own(args, 'text'))) {
              throw new Error('Cannot set fill_opacity, clipped, or text on a layer group');
            }
            if (own(args, 'text') && (layer.kind !== constants.LayerKind?.TEXT || !layer.textItem)) {
              throw new Error('Target layer is not a text layer');
            }
            let resolvedBlend = null;
            if (own(args, 'blend_mode')) {
              resolvedBlend = resolveBlendMode(args.blend_mode, constants);
              if (resolvedBlend.isPassThrough && !isGroup) {
                throw new Error('pass_through blend mode is only valid for layer groups');
              }
            }
            state.mutated = true;
            if (own(args, 'name')) layer.name = args.name;
            if (own(args, 'visible')) layer.visible = args.visible;
            if (own(args, 'opacity')) layer.opacity = args.opacity;
            if (own(args, 'fill_opacity')) layer.fillOpacity = args.fill_opacity;
            if (resolvedBlend) layer.blendMode = resolvedBlend.enumValue;
            if (own(args, 'clipped')) layer.isClippingMask = args.clipped;
            if (own(args, 'text')) {
              layer.textItem.contents = args.text;
            }
            if (own(args, 'select') && args.select) {
              await selectLayerInDoc(liveDoc.id, layer.id);
            }
            if (context.isCancelled) throw new Error('Operation cancelled');
            const result = { success: true, document_id: liveDoc.id, layer: layerInfo(layer) };
            await context.hostControl.resumeHistory(suspension, true);
            return result;
          } catch (error) {
            try { await context.hostControl.resumeHistory(suspension, false); }
            catch (_) {
              state.mutated = true;
              throw new Error('Update failed; explicit rollback failed. Photoshop will cancel suspended history when this modal throws.');
            }
            throw error;
          }
        }, state);
      }

      if (job.operation === 'transform_layer') {
        const doc = findDocument(app, args.document_id);
        findLayer(doc, args.layer_id, constants);
        return await withHistory(doc.id, 'AI Kit: biến đổi lớp', job, state, async () => {
          const liveDoc = findDocument(app, args.document_id);
          const layer = findLayer(liveDoc, args.layer_id, constants);
          if (layer.isBackgroundLayer) throw new Error('Cannot transform Background layer');
          const bounds = layer.bounds;
          const curW = bounds ? bounds.right - bounds.left : 0;
          const curH = bounds ? bounds.bottom - bounds.top : 0;
          const needsScale = own(args, 'scale_percent') || own(args, 'width') || own(args, 'height');
          if (needsScale && (curW <= 0 || curH <= 0)) {
            throw new Error('Cannot scale or resize a layer with empty bounds');
          }
          state.mutated = true;
          if (needsScale) {
            let sx = 100;
            let sy = 100;
            if (own(args, 'scale_percent')) {
              sx = args.scale_percent;
              sy = args.scale_percent;
            } else {
              sx = own(args, 'width') ? (args.width / curW) * 100 : (args.height / curH) * 100;
              sy = own(args, 'height') ? (args.height / curH) * 100 : sx;
            }
            await layer.scale(sx, sy, constants.AnchorPosition?.MIDDLECENTER);
          }
          if (own(args, 'rotate') && args.rotate !== 0) {
            await layer.rotate(args.rotate, constants.AnchorPosition?.MIDDLECENTER);
          }
          const afterBounds = layer.bounds || bounds;
          const mx = (own(args, 'x') ? args.x - afterBounds.left : 0) + (args.dx ?? 0);
          const my = (own(args, 'y') ? args.y - afterBounds.top : 0) + (args.dy ?? 0);
          if (mx !== 0 || my !== 0) {
            await layer.translate(mx, my);
          }
          return { success: true, document_id: liveDoc.id, layer: layerInfo(layer) };
        });
      }

      if (job.operation === 'duplicate_layer') {
        const srcDoc = findDocument(app, args.document_id);
        const targetDocPre = own(args, 'to_document_id') ? findDocument(app, args.to_document_id) : srcDoc;
        return await withHistory(targetDocPre.id, 'AI Kit: nhân bản lớp', job, state, async () => {
          const liveSrcDoc = findDocument(app, args.document_id);
          const liveTargetDoc = own(args, 'to_document_id') ? findDocument(app, args.to_document_id) : liveSrcDoc;
          const srcLayer = own(args, 'layer_id')
            ? findLayer(liveSrcDoc, args.layer_id, constants)
            : (liveSrcDoc.activeLayers && liveSrcDoc.activeLayers[0]);
          if (!srcLayer) throw new Error('No source layer selected or specified');
          state.mutated = true;
          const dup = own(args, 'to_document_id')
            ? await srcLayer.duplicate(liveTargetDoc, constants.ElementPlacement?.PLACEATBEGINNING)
            : await srcLayer.duplicate();
          if (args.new_name) dup.name = args.new_name;
          return { success: true, document_id: liveTargetDoc.id, layer: layerInfo(dup) };
        });
      }

      if (job.operation === 'delete_layer') {
        const doc = findDocument(app, args.document_id);
        findLayer(doc, args.layer_id, constants);
        return await withHistory(doc.id, 'AI Kit: xoá lớp', job, state, async () => {
          const liveDoc = findDocument(app, args.document_id);
          const layer = findLayer(liveDoc, args.layer_id, constants);
          if (layer.isBackgroundLayer) throw new Error('Cannot delete Background layer');
          const topLayers = Array.from(liveDoc.layers);
          const isTopLevel = topLayers.some(top => top.id === layer.id);
          if (isTopLevel && topLayers.length <= 1) {
            throw new Error('Cannot delete the only top-level layer in the document');
          }
          const deleted = layerInfo(layer);
          state.mutated = true;
          await layer.delete();
          return { success: true, document_id: liveDoc.id, deleted };
        });
      }

      if (job.operation === 'arrange_layer') {
        const doc = findDocument(app, args.document_id);
        findLayer(doc, args.layer_id, constants);
        return await withHistory(doc.id, 'AI Kit: sắp xếp lớp', job, state, async () => {
          const liveDoc = findDocument(app, args.document_id);
          const layer = findLayer(liveDoc, args.layer_id, constants);
          if (layer.isBackgroundLayer) throw new Error('Cannot rearrange Background layer');
          const placement = args.placement;
          const topLayers = Array.from(liveDoc.layers);
          if (placement === 'top') {
            const first = topLayers[0];
            state.mutated = true;
            if (first && first.id !== layer.id) await layer.move(first, constants.ElementPlacement.PLACEBEFORE);
          } else if (placement === 'bottom') {
            const last = topLayers[topLayers.length - 1];
            state.mutated = true;
            if (last) {
              if (last.isBackgroundLayer) {
                if (last.id !== layer.id) await layer.move(last, constants.ElementPlacement.PLACEBEFORE);
              } else if (last.id !== layer.id) {
                await layer.move(last, constants.ElementPlacement.PLACEAFTER);
              }
            }
          } else {
            const target = findLayer(liveDoc, args.target_layer_id, constants);
            if (target.id === layer.id) throw new Error('Cannot arrange a layer relative to itself');
            if (isDescendant(layer, target, constants)) throw new Error('Cannot move a group into or relative to one of its own descendants');
            if (placement === 'below' && target.isBackgroundLayer) {
              throw new Error('Cannot move a layer below the Background layer');
            }
            if (placement === 'inside' && target.kind !== constants.LayerKind?.GROUP) {
              throw new Error('Target layer must be a group for inside placement');
            }
            state.mutated = true;
            if (placement === 'above') {
              await layer.move(target, constants.ElementPlacement.PLACEBEFORE);
            } else if (placement === 'below') {
              await layer.move(target, constants.ElementPlacement.PLACEAFTER);
            } else if (placement === 'inside') {
              await layer.move(target, constants.ElementPlacement.INSIDE);
            }
          }
          return { success: true, document_id: liveDoc.id, layer: layerInfo(layer) };
        });
      }

      if (job.operation === 'select') {
        const doc = findDocument(app, args.document_id);
        return await withHistory(doc.id, 'AI Kit: vùng chọn', job, state, async () => {
          const liveDoc = findDocument(app, args.document_id);
          const mode = args.mode;
          const combine = args.combine || 'replace';
          const feather = args.feather ?? 0;
          if (mode === 'invert' && !liveDoc.selection.bounds) {
            throw new Error('No active selection to invert');
          }
          const targetLayer = mode === 'layer_pixels'
            ? (own(args, 'layer_id') ? findLayer(liveDoc, args.layer_id, constants) : (liveDoc.activeLayers && liveDoc.activeLayers[0]))
            : null;
          if (mode === 'layer_pixels' && !targetLayer) {
            throw new Error('No target layer specified or selected');
          }
          const selTypeMap = {
            replace: constants.SelectionType?.REPLACE,
            add: constants.SelectionType?.EXTEND,
            subtract: constants.SelectionType?.DIMINISH,
            intersect: constants.SelectionType?.INTERSECT
          };
          const selType = selTypeMap[combine];
          state.mutated = true;
          app.activeDocument = liveDoc;

          if (mode === 'all') {
            await liveDoc.selection.selectAll();
          } else if (mode === 'none') {
            await liveDoc.selection.deselect();
          } else if (mode === 'invert') {
            await liveDoc.selection.invert();
          } else if (mode === 'rect') {
            const l = args.x ?? 0;
            const t = args.y ?? 0;
            await liveDoc.selection.selectRectangle({ left: l, top: t, right: l + args.width, bottom: t + args.height }, selType, feather);
          } else if (mode === 'ellipse') {
            const l = args.x ?? 0;
            const t = args.y ?? 0;
            const rect = { left: l, top: t, right: l + args.width, bottom: t + args.height };
            if (typeof liveDoc.selection.selectEllipse === 'function') {
              await liveDoc.selection.selectEllipse(rect, selType, feather);
            } else {
              const opMap = { replace: 'set', add: 'addTo', subtract: 'subtractFrom', intersect: 'interfaceWhite' };
              const res = await action.batchPlay([{
                _obj: opMap[combine],
                _target: [{ _ref: 'channel', _property: 'selection' }],
                to: {
                  _obj: 'ellipse',
                  top: { _unit: 'pixelsUnit', _value: rect.top },
                  left: { _unit: 'pixelsUnit', _value: rect.left },
                  bottom: { _unit: 'pixelsUnit', _value: rect.bottom },
                  right: { _unit: 'pixelsUnit', _value: rect.right }
                },
                feather: { _unit: 'pixelsUnit', _value: feather },
                antialias: true
              }], {});
              checkBatchResult(res, 'Failed to create ellipse selection');
            }
          } else if (mode === 'layer_pixels') {
            const layerSourceRef = [
              { _ref: 'channel', _enum: 'channel', _value: 'transparencyEnum' },
              { _ref: 'layer', _id: targetLayer.id },
              { _ref: 'document', _id: liveDoc.id }
            ];
            const hadSelection = Boolean(liveDoc.selection.bounds);
            if (combine !== 'replace' && feather > 0 && hadSelection) {
              const tempName = '__mcp_tmp_sel__';
              let tempChannel = null;
              try {
                const dupRes = await action.batchPlay([{
                  _obj: 'duplicate',
                  _target: [{ _ref: 'channel', _property: 'selection' }],
                  name: tempName
                }], {});
                checkBatchResult(dupRes, 'Failed to preserve current selection');
                tempChannel = (Array.from(liveDoc.channels || []).find(ch => ch.name === tempName)) || { name: tempName };
                const setRes = await action.batchPlay([{
                  _obj: 'set',
                  _target: [{ _ref: 'channel', _property: 'selection' }],
                  to: layerSourceRef
                }], {});
                checkBatchResult(setRes, 'Failed to load layer pixels');
                if (feather > 0 && liveDoc.selection && liveDoc.selection.bounds && typeof liveDoc.selection.feather === 'function') {
                  await liveDoc.selection.feather(feather);
                }
                const combineOp = combine === 'add' ? 'addTo' : combine === 'subtract' ? 'subtractFrom' : 'interfaceWhite';
                const combineRes = await action.batchPlay([{
                  _obj: combineOp,
                  _target: [{ _ref: 'channel', _name: tempName }, { _ref: 'document', _id: liveDoc.id }],
                  to: [{ _ref: 'channel', _property: 'selection' }]
                }], {});
                checkBatchResult(combineRes, 'Failed to combine feathered selection');
                const loadRes = await action.batchPlay([{
                  _obj: 'set',
                  _target: [{ _ref: 'channel', _property: 'selection' }],
                  to: [{ _ref: 'channel', _name: tempName }, { _ref: 'document', _id: liveDoc.id }]
                }], {});
                checkBatchResult(loadRes, 'Failed to load combined selection');
              } finally {
                if (tempChannel && typeof tempChannel.delete === 'function') {
                  try { await tempChannel.delete(); } catch (_) {}
                } else {
                  try {
                    await action.batchPlay([{
                      _obj: 'delete',
                      _target: [{ _ref: 'channel', _name: tempName }, { _ref: 'document', _id: liveDoc.id }]
                    }], {});
                  } catch (_) {}
                }
              }
            } else {
              const opMap = { replace: 'set', add: 'addTo', subtract: 'subtractFrom', intersect: 'interfaceWhite' };
              const res = await action.batchPlay([{
                _obj: opMap[combine],
                _target: [{ _ref: 'channel', _property: 'selection' }],
                to: layerSourceRef
              }], {});
              checkBatchResult(res, 'Failed to select layer pixels');
              if (feather > 0 && liveDoc.selection && liveDoc.selection.bounds && typeof liveDoc.selection.feather === 'function') {
                await liveDoc.selection.feather(feather);
              }
            }
          }
          const rect = liveDoc.selection.bounds;
          return {
            success: true,
            document_id: liveDoc.id,
            ...(rect ? { has_selection: true, bounds: rectObj(rect) } : { has_selection: false })
          };
        });
      }

      if (job.operation === 'layer_mask') {
        const doc = findDocument(app, args.document_id);
        return await withHistory(doc.id, 'AI Kit: mặt nạ lớp', job, state, async () => {
          const liveDoc = findDocument(app, args.document_id);
          const layer = own(args, 'layer_id')
            ? findLayer(liveDoc, args.layer_id, constants)
            : (liveDoc.activeLayers && liveDoc.activeLayers[0]);
          if (!layer) throw new Error('No target layer specified or selected');
          if (layer.isBackgroundLayer) throw new Error('Cannot apply mask operations to Background layer');
          const maskAction = args.action || 'from_selection';
          if (maskAction === 'from_selection' && !liveDoc.selection.bounds) {
            throw new Error('Active selection is required for from_selection mask');
          }
          const hadMask = await queryHasUserMask(liveDoc.id, layer.id);
          const isCreateMask = maskAction === 'from_selection' || maskAction === 'reveal_all' || maskAction === 'hide_all';
          if (!isCreateMask && !hadMask) {
            throw new Error(`Layer '${layer.name}' has no user mask for action '${maskAction}'`);
          }
          state.mutated = true;
          app.activeDocument = liveDoc;
          await selectLayerInDoc(liveDoc.id, layer.id);
          let replacedExisting = false;
          let hasMaskAfter = hadMask;

          if (isCreateMask) {
            if (hadMask) {
              const delRes = await action.batchPlay([{
                _obj: 'delete',
                _target: [{ _ref: 'channel', _enum: 'channel', _value: 'mask' }, { _ref: 'layer', _id: layer.id }]
              }], {});
              checkBatchResult(delRes, 'Failed to replace existing layer mask');
              replacedExisting = true;
            }
            const usingVal = maskAction === 'reveal_all' ? 'revealAll' : maskAction === 'hide_all' ? 'hideAll' : 'revealSelection';
            const mkRes = await action.batchPlay([{
              _obj: 'make',
              new: { _class: 'channel' },
              at: { _ref: 'channel', _enum: 'channel', _value: 'mask' },
              using: { _enum: 'userMaskEnabled', _value: usingVal }
            }], {});
            checkBatchResult(mkRes, 'Failed to create layer mask');
            hasMaskAfter = true;
          } else if (maskAction === 'delete' || maskAction === 'apply') {
            const res = await action.batchPlay([{
              _obj: 'delete',
              _target: [{ _ref: 'channel', _enum: 'channel', _value: 'mask' }, { _ref: 'layer', _id: layer.id }],
              ...(maskAction === 'apply' ? { apply: true } : {})
            }], {});
            checkBatchResult(res, `Failed to ${maskAction} layer mask`);
            hasMaskAfter = false;
          } else if (maskAction === 'to_selection') {
            const res = await action.batchPlay([{
              _obj: 'set',
              _target: [{ _ref: 'channel', _property: 'selection' }],
              to: [{ _ref: 'channel', _enum: 'channel', _value: 'mask' }, { _ref: 'layer', _id: layer.id }]
            }], {});
            checkBatchResult(res, 'Failed to load mask into selection');
          } else if (maskAction === 'enable' || maskAction === 'disable') {
            const res = await action.batchPlay([{
              _obj: 'set',
              _target: [{ _ref: 'layer', _id: layer.id }],
              to: { _obj: 'layer', userMaskEnabled: maskAction === 'enable' }
            }], {});
            checkBatchResult(res, `Failed to ${maskAction} layer mask`);
          }
          return {
            success: true,
            document_id: liveDoc.id,
            layer: layerInfo(layer),
            has_mask: hasMaskAfter,
            replaced_existing_mask: replacedExisting
          };
        });
      }

      if (job.operation === 'undo') {
        return await runModal('AI Kit: hoàn tác', async context => {
          assertFresh(job, now);
          if (context.isCancelled) throw new Error('Operation cancelled');
          const liveDoc = findDocument(app, args.document_id);
          const states = Array.from(liveDoc.historyStates || []);
          if (!states.length) throw new Error('No history states available');
          const cur = liveDoc.activeHistoryState;
          let idx = states.findIndex(state => state === cur || (cur && state.id !== undefined && state.id === cur.id));
          if (idx < 0) idx = states.length - 1;
          const steps = args.steps ?? 1;
          const redo = Boolean(args.redo);
          const to = Math.max(0, Math.min(states.length - 1, redo ? idx + steps : idx - steps));
          state.mutated = true;
          liveDoc.activeHistoryState = states[to];
          return {
            success: true,
            document_id: liveDoc.id,
            history_state: states[to].name,
            index: to,
            total: states.length
          };
        }, state);
      }

      throw validationError('Unsupported operation');
    } catch (error) {
      throw markKnownIfUnset(error instanceof Error ? error : new Error(String(error || 'Operation failed')), state.mutated);
    }
  };
}

module.exports = { createDispatcher, validate };
