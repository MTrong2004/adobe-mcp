"""Opaque-box E2E tests for Photoshop UXP bridge, tools & plugin (F3.1-F3.2, Tiers 1-3)."""
from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Mapping
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from core.bridge import DEFAULT_PORTS, MAX_BODY, ValidationError
from core.client import BridgeClient
from photoshop import uxp_bridge, uxp_tools

from tests.e2e.helpers.bridge_harness import (
    BackupRuntime,
    BridgeHttpClient,
    MockPanelWorker,
    find_free_port,
    is_port_free,
    raw_http_socket,
    start_bridge_subprocess,
)
from tests.e2e.helpers.mcp_stdio import mcp_session
from tests.e2e.helpers.node_worker import NodeWorker
from tests.e2e.helpers.ps_com_harness import MINIMAL_JPG_BYTES, ps_com_mcp_session

ROOT = Path(__file__).resolve().parents[2]
RUNTIME_DIR = ROOT / ".runtime"
PS_SERVER = ROOT / "photoshop" / "server.py"
PS_UXP_BRIDGE = ROOT / "photoshop" / "uxp_bridge.py"
PS_LEGACY_TOKEN = ROOT / "photoshop" / "bridge-token.txt"
PS_RUNTIME_TOKEN = RUNTIME_DIR / "photoshop-token.txt"
PS_STATE_FILE = RUNTIME_DIR / "photoshop-state.json"
UXP_PORT = DEFAULT_PORTS["photoshop"]  # 8766

EXPECTED_UXP_TOOLS = frozenset({
    "photoshop_uxp_status",
    "photoshop_uxp_get_session_info",
    "photoshop_uxp_get_document_info",
    "photoshop_uxp_get_selection_info",
    "photoshop_uxp_create_document",
    "photoshop_uxp_open_document",
    "photoshop_uxp_save_document",
    "photoshop_uxp_export_image",
    "photoshop_uxp_activate_document",
    "photoshop_uxp_close_document",
    "photoshop_uxp_create_text_layer",
    "photoshop_uxp_create_solid_color_layer",
    "photoshop_uxp_create_group",
    "photoshop_uxp_update_layer",
    "photoshop_uxp_transform_layer",
    "photoshop_uxp_duplicate_layer",
    "photoshop_uxp_delete_layer",
    "photoshop_uxp_arrange_layer",
    "photoshop_uxp_select",
    "photoshop_uxp_layer_mask",
    "photoshop_uxp_undo",
})


def _make_uxp_client(port: int) -> BridgeClient:
    return BridgeClient(
        "photoshop",
        port=port,
        token_paths=(PS_RUNTIME_TOKEN, PS_LEGACY_TOKEN),
        env_var="PS_UXP_TOKEN",
        validate_fn=uxp_bridge.validate,
    )


def _run_uxp_bridge_cli(
    args: list[str],
    *,
    env: Mapping[str, str | None] | None = None,
    cwd: Path = ROOT,
    timeout: float = 10.0,
) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    merged["PYTHONUTF8"] = "1"
    merged["PYTHONIOENCODING"] = "utf-8"
    if env:
        for k, v in env.items():
            if v is None:
                merged.pop(k, None)
            else:
                merged[k] = v
    return subprocess.run(
        [sys.executable, str(PS_UXP_BRIDGE), *args],
        cwd=str(cwd),
        env=merged,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


_NODE_UXP_HOST_JS = r"""
'use strict';

const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const readline = require('node:readline');
const { fileURLToPath } = require('node:url');

const config = JSON.parse(process.argv[1]);
const ROOT = config.root;
let PORT = config.port;
const POLL_MS = config.pollMs || 35;

const { createDispatcher } = require(path.join(ROOT, 'photoshop/uxp-plugin/dispatcher.js'));
const { createClient } = require(path.join(ROOT, 'photoshop/uxp-plugin/client.js'));
const { initPanel } = require(path.join(ROOT, 'photoshop/uxp-plugin/main.js'));

function emit(obj) {
  process.stdout.write(JSON.stringify(obj) + '\n');
}

const VALID_PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg==',
  'base64'
);
const VALID_JPG = Buffer.from(
  '/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AVN//2Q==',
  'base64'
);

function urlToFsPath(rawUrl) {
  if (/^file:\/\//i.test(rawUrl)) {
    return fileURLToPath(rawUrl);
  }
  return rawUrl;
}

const state = {
  isModal: false,
  batchErrorMode: null,
  raceOnSessionBuild: false,
  raceOnActiveDocRead: false,
  emptyLayerPixels: false,
  failOpacitySetter: false,
  nowOffsetSec: 0,
  batchCalls: [],
  batchDescriptors: [],
  opsLog: [],
  historyEvents: [],
  maskSet: new Set(),
  vectorMaskSet: new Set(),
};

let nextLayerId = 200;
let nextDocId = 100;

function makeLayer(opts = {}) {
  const layer = {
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
      state.opsLog.push(['scale', layer.id, sx, sy, anchor]);
      const w = layer.bounds.right - layer.bounds.left;
      const h = layer.bounds.bottom - layer.bounds.top;
      layer.bounds = {
        left: layer.bounds.left,
        top: layer.bounds.top,
        right: layer.bounds.left + w * (sx / 100),
        bottom: layer.bounds.top + h * (sy / 100),
      };
    },
    async rotate(deg, anchor) {
      state.opsLog.push(['rotate', layer.id, deg, anchor]);
    },
    async translate(dx, dy) {
      state.opsLog.push(['translate', layer.id, dx, dy]);
      layer.bounds = {
        left: layer.bounds.left + dx,
        top: layer.bounds.top + dy,
        right: layer.bounds.right + dx,
        bottom: layer.bounds.bottom + dy,
      };
    },
    async move(target, placement) {
      state.opsLog.push(['move', layer.id, target.id, placement]);
      const docOwner = findOwnerDoc(layer) || findOwnerDoc(target) || ps.app.activeDocument;
      const removeFrom = (container) => {
        const idx = container.layers.indexOf(layer);
        if (idx >= 0) container.layers.splice(idx, 1);
        for (const item of container.layers) {
          if (item.layers && item.layers.length) removeFrom(item);
        }
      };
      if (docOwner) removeFrom(docOwner);
      if (placement === 'inside') {
        target.layers.unshift(layer);
        layer.parent = target;
      } else {
        const host = target.parent && target.parent.layers ? target.parent : docOwner;
        const idx = host.layers.indexOf(target);
        const ins = placement === 'placeBefore' ? Math.max(0, idx) : idx + 1;
        host.layers.splice(ins, 0, layer);
        layer.parent = target.parent && target.parent.layers ? target.parent : null;
      }
    },
    async duplicate(targetDoc, placement) {
      const ownerDoc = findOwnerDoc(layer) || ps.app.activeDocument;
      const dest = targetDoc || ownerDoc;
      state.opsLog.push(['duplicate', layer.id, dest ? dest.id : null, placement]);
      const copy = makeLayer({
        name: layer.name + ' copy',
        kind: layer.kind,
        visible: layer.visible,
        bounds: { ...layer.bounds },
        parent: null,
        textItem: layer.textItem ? { ...layer.textItem } : null,
      });
      dest.layers.unshift(copy);
      return copy;
    },
    async delete() {
      state.opsLog.push(['delete', layer.id]);
      const ownerDoc = findOwnerDoc(layer) || ps.app.activeDocument;
      const host = layer.parent && layer.parent.layers ? layer.parent : ownerDoc;
      const idx = host.layers.indexOf(layer);
      if (idx >= 0) host.layers.splice(idx, 1);
    },
  };
  let opacity = opts.opacity ?? 100;
  Object.defineProperty(layer, 'opacity', {
    get: () => opacity,
    set: (v) => {
      if (state.failOpacitySetter) throw new Error('locked layer');
      opacity = v;
    },
  });
  return layer;
}

function findOwnerDoc(targetLayer) {
  for (const d of ps.app.documents) {
    const stack = [...d.layers];
    while (stack.length) {
      const cur = stack.pop();
      if (cur === targetLayer || cur.id === targetLayer.id) return d;
      if (cur.layers) stack.push(...cur.layers);
    }
  }
  return null;
}

function makeDoc(opts = {}) {
  const doc = {
    id: opts.id ?? ++nextDocId,
    name: opts.name ?? 'MainDoc.psd',
    width: opts.width ?? 1200,
    height: opts.height ?? 800,
    resolution: opts.resolution ?? 72,
    mode: opts.mode ?? 'RGBColorMode',
    bitsPerChannel: opts.bitsPerChannel ?? 'eight',
    path: opts.path ?? '',
    saved: opts.saved ?? false,
    cloudDocument: false,
    layers: [],
    activeLayers: [],
    channels: [],
    historyStates: [
      { id: 1, name: 'Open' },
      { id: 2, name: 'Edit' },
      { id: 3, name: 'Latest' },
    ],
    activeHistoryState: null,
    selection: {
      bounds: opts.selectionBounds ?? null,
      async selectAll() {
        doc.selection.bounds = { left: 0, top: 0, right: doc.width, bottom: doc.height };
      },
      async deselect() {
        doc.selection.bounds = null;
      },
      async invert() {
        state.opsLog.push(['invert', doc.id]);
      },
      async selectRectangle(rect, type, feather) {
        state.opsLog.push(['selectRectangle', rect, type, feather]);
        doc.selection.bounds = { ...rect };
      },
      async selectEllipse(rect, type, feather) {
        state.opsLog.push(['selectEllipse', rect, type, feather]);
        doc.selection.bounds = { ...rect };
      },
      async feather(amount) {
        state.opsLog.push(['feather', amount]);
      },
    },
    async close(opt) {
      state.opsLog.push(['close', doc.id, opt]);
      const idx = ps.app.documents.indexOf(doc);
      if (idx >= 0) ps.app.documents.splice(idx, 1);
      if (ps.app.activeDocument === doc) {
        ps.app.activeDocument = ps.app.documents[0] || null;
      }
    },
    async save() {
      state.opsLog.push(['save', doc.id]);
      doc.saved = true;
    },
    async duplicate(name, merge) {
      state.opsLog.push(['docDuplicate', doc.id, name, merge]);
      const copy = {
        ...doc,
        id: 9000 + doc.id,
        name,
        selection: { ...doc.selection },
        async crop(rect) {
          copy.width = rect.right - rect.left;
          copy.height = rect.bottom - rect.top;
        },
        async resizeImage(w, h) {
          copy.width = w;
          copy.height = h;
        },
        async changeMode(mode) {
          copy.mode = mode;
        },
        async trim() {},
        async flatten() {},
        saveAs: {
          async jpg(entry) {
            fs.mkdirSync(path.dirname(entry.nativePath), { recursive: true });
            fs.writeFileSync(entry.nativePath, VALID_JPG);
          },
          async png(entry) {
            fs.mkdirSync(path.dirname(entry.nativePath), { recursive: true });
            fs.writeFileSync(entry.nativePath, VALID_PNG);
          },
          async psd(entry) {
            fs.mkdirSync(path.dirname(entry.nativePath), { recursive: true });
            fs.writeFileSync(entry.nativePath, Buffer.from('8BPS\x00\x01mockpsd'));
          },
        },
        async close() {
          state.opsLog.push(['closeCopy', copy.id]);
        },
      };
      return copy;
    },
    saveAs: {
      async psd(entry) {
        fs.mkdirSync(path.dirname(entry.nativePath), { recursive: true });
        fs.writeFileSync(entry.nativePath, Buffer.from('8BPS\x00\x01mockpsd'));
        doc.path = entry.nativePath;
        doc.saved = true;
      },
    },
    async createTextLayer(options) {
      state.opsLog.push(['createTextLayer', options]);
      const l = makeLayer({
        name: options.name || options.contents,
        kind: 'text',
        textItem: { contents: options.contents },
        bounds: {
          left: options.position ? options.position.x : 10,
          top: options.position ? options.position.y : 20,
          right: (options.position ? options.position.x : 10) + 120,
          bottom: (options.position ? options.position.y : 20) + 40,
        },
        parent: null,
      });
      doc.layers.unshift(l);
      doc.activeLayers = [l];
      return l;
    },
    async createLayerGroup(options) {
      state.opsLog.push(['createLayerGroup', options]);
      const g = makeLayer({
        name: options.name || 'Group',
        kind: 'group',
        parent: null,
        layers: [],
      });
      doc.layers.unshift(g);
      return g;
    },
  };
  doc.activeHistoryState = doc.historyStates[doc.historyStates.length - 1];
  return doc;
}

class SolidColor {
  constructor() {
    this.rgb = { red: 0, green: 0, blue: 0 };
  }
}

const constants = {
  LayerKind: { GROUP: 'group', TEXT: 'text', SMARTOBJECT: 'smartObject', NORMAL: 'pixel' },
  BlendMode: {
    NORMAL: 'normal',
    COLOR: 'color',
    LINEARDODGE: 'linearDodge',
    PASSTHROUGH: 'passThrough',
    MULTIPLY: 'multiply',
    SOFTLIGHT: 'softLight',
  },
  DocumentMode: {
    RGB: 'RGBColorMode',
    CMYK: 'CMYKColorMode',
    GRAYSCALE: 'grayscaleMode',
    LAB: 'labMode',
    BITMAP: 'bitmapMode',
  },
  ChangeMode: { RGB: 'RGBColorMode', GRAYSCALE: 'grayscaleMode' },
  BitsPerChannelType: { EIGHT: 'eight', SIXTEEN: 'sixteen' },
  DocumentFill: { WHITE: 'white', TRANSPARENT: 'transparent', BACKGROUNDCOLOR: 'backgroundColor' },
  RulerUnits: { CENTIMETERS: 'cmUnits', PIXELS: 'pxUnits' },
  SaveOptions: { SAVECHANGES: 'saveChanges', DONOTSAVECHANGES: 'doNotSaveChanges' },
  ElementPlacement: {
    PLACEBEFORE: 'placeBefore',
    PLACEAFTER: 'placeAfter',
    INSIDE: 'inside',
    PLACEATBEGINNING: 'placeAtBeginning',
  },
  AnchorPosition: { MIDDLECENTER: 'middleCenter' },
  SelectionType: { REPLACE: 'replace', EXTEND: 'extend', DIMINISH: 'diminish', INTERSECT: 'intersect' },
  ResampleMethod: { BICUBIC: 'bicubic' },
  TrimType: { TRANSPARENT: 'transparent' },
};

const initDoc = makeDoc({ id: 1, name: 'MainDoc.psd', path: 'C:/synthetic/MainDoc.psd', saved: true });
const bgLayer = makeLayer({ id: 10, name: 'Background', isBackgroundLayer: true, kind: 'pixel', parent: null });
const artLayer = makeLayer({ id: 11, name: 'Artwork', kind: 'pixel', blendMode: 'color', parent: null });
initDoc.layers = [artLayer, bgLayer];
initDoc.activeLayers = [artLayer];
initDoc.selection.bounds = { left: 5, top: 10, right: 55, bottom: 60 };
state.maskSet.add(11);

const ps = {
  app: {
    documents: [initDoc],
    activeDocument: initDoc,
    version: '28.0.0',
    SolidColor,
    backgroundColor: new SolidColor(),
    preferences: { unitsAndRulers: { rulerUnits: 'cmUnits' } },
    async createDocument(opts) {
      const created = makeDoc({
        name: opts.name || 'Untitled',
        width: opts.width || 1000,
        height: opts.height || 1000,
        resolution: opts.resolution || 72,
        mode: opts.mode || 'RGBColorMode',
      });
      const base = makeLayer({ name: 'Layer 1', kind: 'pixel', parent: null });
      created.layers = [base];
      created.activeLayers = [base];
      ps.app.documents.push(created);
      ps.app.activeDocument = created;
      return created;
    },
    async open(entry) {
      const opened = makeDoc({ name: path.basename(entry.nativePath), path: entry.nativePath, saved: true });
      const base = makeLayer({ name: 'Layer 1', kind: 'pixel', parent: null });
      opened.layers = [base];
      opened.activeLayers = [base];
      ps.app.documents.push(opened);
      ps.app.activeDocument = opened;
      return opened;
    },
  },
  constants,
  core: {
    get isModal() {
      return state.isModal;
    },
    getActiveTool: async () => ({ isModal: state.isModal }),
    async executeAsModal(fn) {
      let snapshots = [];
      const context = {
        isCancelled: false,
        hostControl: {
          async suspendHistory(options) {
            state.historyEvents.push(['suspend', options.documentID, options.name]);
            const d = ps.app.documents.find((x) => x.id === options.documentID) || ps.app.activeDocument;
            snapshots = [];
            if (d && d.layers) {
              const stack = [...d.layers];
              while (stack.length) {
                const l = stack.pop();
                snapshots.push({ layer: l, name: l.name, visible: l.visible, opacity: l.opacity });
                if (l.layers) stack.push(...l.layers);
              }
            }
            return 7;
          },
          async resumeHistory(suspension, commit) {
            state.historyEvents.push(['resume', suspension, commit]);
            if (!commit && snapshots.length) {
              const prevFail = state.failOpacitySetter;
              state.failOpacitySetter = false;
              for (const snap of snapshots) {
                snap.layer.name = snap.name;
                snap.layer.visible = snap.visible;
                snap.layer.opacity = snap.opacity;
              }
              state.failOpacitySetter = prevFail;
            }
          },
        },
      };
      return await fn(context);
    },
  },
  action: {
    async batchPlay(descriptors) {
      state.batchCalls.push(descriptors);
      state.batchDescriptors.push(...descriptors);
      return descriptors.map((cmd) => {
        const prop = cmd._target && cmd._target[0] && cmd._target[0]._property;
        if (cmd._obj === 'get' && prop === 'buildNumber') {
          if (state.batchErrorMode === 'busy') {
            return { _obj: 'error', result: 9, message: 'modal' };
          }
          if (state.raceOnSessionBuild) {
            ps.app.documents.push(makeDoc({ name: 'RaceDoc.psd' }));
          }
          return { buildNumber: '28.0.0.20' };
        }
        if (cmd._obj === 'get' && prop === 'layerID') {
          if (state.raceOnActiveDocRead) {
            ps.app.activeDocument = makeDoc({ id: 9999, name: 'Switched.psd' });
          }
          const d = ps.app.activeDocument;
          const al = d && d.activeLayers && d.activeLayers[0];
          return al ? { layerID: al.id } : { _obj: 'error', result: -25922, message: 'No layer' };
        }
        if (cmd._obj === 'get' && prop === 'hasUserMask') {
          const lr = cmd._target.find((t) => t._ref === 'layer');
          return { hasUserMask: state.maskSet.has(lr._id) };
        }
        if (cmd._obj === 'get' && prop === 'hasVectorMask') {
          const lr = cmd._target.find((t) => t._ref === 'layer');
          return { hasVectorMask: state.vectorMaskSet.has(lr._id) };
        }
        if (cmd._obj === 'make' && cmd._target && cmd._target[0] && cmd._target[0]._ref === 'contentLayer') {
          const d = ps.app.activeDocument;
          const solid = makeLayer({ name: cmd.using.name, kind: 'solidColor', parent: null });
          d.layers.unshift(solid);
          d.activeLayers = [solid];
          return { ID: solid.id };
        }
        if (cmd._obj === 'make' && cmd.at && cmd.at._value === 'mask') {
          const d = ps.app.activeDocument;
          const active = (d && d.activeLayers && d.activeLayers[0]) || (d && d.layers && d.layers[0]);
          if (active) state.maskSet.add(active.id);
          return {};
        }
        if (cmd._obj === 'delete' && cmd._target && cmd._target[0] && cmd._target[0]._value === 'mask') {
          const lr = cmd._target.find((t) => t._ref === 'layer');
          if (lr) state.maskSet.delete(lr._id);
          return {};
        }
        if (cmd._obj === 'select' && cmd._target && cmd._target[0] && cmd._target[0]._ref === 'layer') {
          const lr = cmd._target.find((t) => t._ref === 'layer');
          const dr = cmd._target.find((t) => t._ref === 'document');
          const d = ps.app.documents.find((x) => x.id === (dr ? dr._id : -1)) || ps.app.activeDocument;
          if (d && lr) {
            const stack = [...d.layers];
            while (stack.length) {
              const cur = stack.pop();
              if (cur.id === lr._id) {
                d.activeLayers = [cur];
                break;
              }
              if (cur.layers) stack.push(...cur.layers);
            }
          }
          return {};
        }
        if (cmd._obj === 'set' && prop === 'selection') {
          const d = ps.app.activeDocument;
          if (state.emptyLayerPixels) {
            d.selection.bounds = null;
          } else {
            d.selection.bounds = { left: 10, top: 10, right: 60, bottom: 60 };
          }
          return {};
        }
        if (cmd._obj === 'duplicate' && prop === 'selection') {
          const d = ps.app.activeDocument;
          d.channels.push({
            name: cmd.name,
            async delete() {
              state.opsLog.push(['deleteTempChannel', cmd.name]);
              d.channels = d.channels.filter((c) => c.name !== cmd.name);
            },
          });
          return {};
        }
        return {};
      });
    },
  },
};

const storage = {
  async getEntryWithUrl(url) {
    const fsPath = urlToFsPath(url);
    return {
      url,
      isFile: fs.existsSync(fsPath) && fs.statSync(fsPath).isFile(),
      nativePath: fsPath,
      async createFile(name) {
        fs.mkdirSync(fsPath, { recursive: true });
        return { nativePath: path.join(fsPath, name) };
      },
    };
  },
  createSessionToken(entry) {
    return 'tok:' + entry.nativePath;
  },
};

const timers = new Set();
function scheduleFast(fn, ms) {
  const tid = setTimeout(() => {
    timers.delete(tid);
    fn();
  }, Math.min(ms, POLL_MS));
  timers.add(tid);
  return tid;
}
function cancelFast(tid) {
  timers.delete(tid);
  clearTimeout(tid);
}

function makeTransport() {
  return function transport(route, tok, body) {
    return new Promise((resolve, reject) => {
      const payload = body === undefined ? null : JSON.stringify(body);
      const headers = {
        Authorization: 'Bearer ' + tok,
        Host: '127.0.0.1:' + PORT,
        Origin: 'file://',
      };
      if (payload !== null) {
        headers['Content-Type'] = 'application/json';
        headers['Content-Length'] = Buffer.byteLength(payload, 'utf8');
      }
      const req = http.request(
        {
          hostname: '127.0.0.1',
          port: PORT,
          path: route,
          method: body === undefined ? 'GET' : 'POST',
          headers,
          timeout: 5000,
        },
        (res) => {
          const chunks = [];
          res.on('data', (c) => chunks.push(c));
          res.on('end', () => {
            const raw = Buffer.concat(chunks).toString('utf8');
            if (res.statusCode < 200 || res.statusCode >= 300) {
              const err = new Error('HTTP ' + res.statusCode);
              err.status = res.statusCode;
              reject(err);
              return;
            }
            try {
              resolve(JSON.parse(raw));
            } catch (_) {
              reject(new Error('Invalid bridge JSON'));
            }
          });
        }
      );
      req.on('error', () => reject(new Error('Bridge unavailable')));
      req.on('timeout', () => {
        req.destroy();
        reject(new Error('Bridge timeout'));
      });
      if (payload !== null) req.write(payload);
      req.end();
    });
  };
}

function makeElement(initial = {}) {
  const listeners = {};
  const attrs = {};
  return {
    value: initial.value ?? '',
    disabled: initial.disabled ?? false,
    textContent: initial.textContent ?? '',
    focused: false,
    addEventListener(type, fn) {
      (listeners[type] = listeners[type] || []).push(fn);
    },
    async trigger(type) {
      for (const fn of listeners[type] || []) {
        await fn();
      }
    },
    setAttribute(k, v) {
      attrs[k] = v;
    },
    removeAttribute(k) {
      delete attrs[k];
    },
    getAttribute(k) {
      return attrs[k];
    },
    focus() {
      this.focused = true;
    },
  };
}

const elements = {
  token: makeElement({ value: '' }),
  connect: makeElement(),
  disconnect: makeElement({ disabled: true }),
  status: makeElement(),
};
const docMock = { getElementById: (id) => elements[id] };
let setupConfig = null;
const entrypoints = {
  setup(cfg) {
    setupConfig = cfg;
  },
};

const rawDispatcher = createDispatcher(ps, () => Date.now() / 1000 + state.nowOffsetSec, storage);
let activeClient = null;

const panel = initPanel({
  entrypoints,
  document: docMock,
  dispatch: async (job) => {
    emit({ event: 'dispatched', id: job.id, operation: job.operation });
    return await rawDispatcher(job);
  },
  clientFactory: (opts) => {
    activeClient = createClient({
      ...opts,
      transport: makeTransport(),
      schedule: scheduleFast,
      cancel: cancelFast,
      status: (msg, running, busy) => {
        opts.status(msg, running, busy);
        emit({
          event: 'status',
          message: msg,
          running,
          busy,
          tokenValue: elements.token.value,
          connectDisabled: elements.connect.disabled,
          disconnectDisabled: elements.disconnect.disabled,
          tokenDisabled: elements.token.disabled,
        });
      },
    });
    return activeClient;
  },
});

function snapshotUi() {
  return {
    tokenValue: elements.token.value,
    connectDisabled: elements.connect.disabled,
    disconnectDisabled: elements.disconnect.disabled,
    tokenDisabled: elements.token.disabled,
    statusText: elements.status.textContent,
    ariaInvalid: elements.token.getAttribute('aria-invalid') || null,
  };
}

function resetScene(opts = {}) {
  state.isModal = Boolean(opts.isModal);
  state.batchErrorMode = opts.batchErrorMode || null;
  state.raceOnSessionBuild = Boolean(opts.raceOnSessionBuild);
  state.raceOnActiveDocRead = Boolean(opts.raceOnActiveDocRead);
  state.emptyLayerPixels = Boolean(opts.emptyLayerPixels);
  state.failOpacitySetter = Boolean(opts.failOpacitySetter);
  state.nowOffsetSec = opts.nowOffsetSec || 0;
  state.batchCalls.length = 0;
  state.batchDescriptors.length = 0;
  state.opsLog.length = 0;
  state.historyEvents.length = 0;
  state.maskSet.clear();
  state.vectorMaskSet.clear();

  if (opts.scene === 'many_layers_empty_active') {
    const d = makeDoc({ id: 1, name: 'Many.psd' });
    const grp = makeLayer({ id: 50, name: 'Grp', kind: 'group', layers: [] });
    const children = [];
    for (let i = 0; i < 6; i++) {
      const ch = makeLayer({ id: 60 + i, name: 'L' + i, kind: 'pixel', parent: grp });
      children.push(ch);
      if (i % 2 === 0) state.maskSet.add(ch.id);
    }
    grp.layers = children;
    d.layers = [grp];
    d.activeLayers = [];
    ps.app.documents = [d];
    ps.app.activeDocument = d;
  } else if (opts.scene === 'guard_scene') {
    const d = makeDoc({ id: 1, name: 'Guards.psd' });
    const child = makeLayer({ id: 2, name: 'Before', visible: true, opacity: 100, kind: 'pixel' });
    const grp = makeLayer({ id: 3, name: 'SoleGroup', kind: 'group', parent: null, layers: [child] });
    child.parent = grp;
    d.layers = [grp];
    d.activeLayers = [child];
    ps.app.documents = [d];
    ps.app.activeDocument = d;
  }
}

async function handleCmd(msg) {
  if (msg.cmd === 'click_connect') {
    elements.token.value = msg.token ?? '';
    await elements.connect.trigger('click');
    emit({ event: 'cmd_done', cmd: msg.cmd, ui: snapshotUi() });
  } else if (msg.cmd === 'click_disconnect') {
    await elements.disconnect.trigger('click');
    emit({ event: 'cmd_done', cmd: msg.cmd, ui: snapshotUi() });
  } else if (msg.cmd === 'panel_hide') {
    setupConfig.panels.bridgePanel.hide();
    emit({ event: 'cmd_done', cmd: msg.cmd, ui: snapshotUi() });
  } else if (msg.cmd === 'panel_destroy') {
    setupConfig.panels.bridgePanel.destroy();
    emit({ event: 'cmd_done', cmd: msg.cmd, ui: snapshotUi() });
  } else if (msg.cmd === 'plugin_destroy') {
    setupConfig.plugin.destroy();
    emit({ event: 'cmd_done', cmd: msg.cmd, ui: snapshotUi() });
  } else if (msg.cmd === 'set_port') {
    PORT = msg.port;
    emit({ event: 'cmd_done', cmd: msg.cmd, port: PORT });
  } else if (msg.cmd === 'get_metrics') {
    const d = ps.app.activeDocument;
    emit({
      event: 'cmd_done',
      cmd: msg.cmd,
      batchCallCount: state.batchCalls.length,
      historyEvents: state.historyEvents,
      opsLog: state.opsLog,
      activeLayerNames: d ? d.layers.map((l) => l.name) : [],
      layer2State: (() => {
        if (!d) return null;
        const s = [...d.layers];
        while (s.length) {
          const c = s.pop();
          if (c.id === 2) return { id: c.id, name: c.name, visible: c.visible, opacity: c.opacity };
          if (c.layers) s.push(...c.layers);
        }
        return null;
      })(),
      ui: snapshotUi(),
    });
  } else if (msg.cmd === 'reset_metrics') {
    state.batchCalls.length = 0;
    state.batchDescriptors.length = 0;
    state.opsLog.length = 0;
    state.historyEvents.length = 0;
    emit({ event: 'cmd_done', cmd: msg.cmd });
  } else if (msg.cmd === 'set_state') {
    resetScene(msg.opts || {});
    if (msg.activeLayersNonEmpty && ps.app.activeDocument && ps.app.activeDocument.layers[0]) {
      const grp = ps.app.activeDocument.layers[0];
      ps.app.activeDocument.activeLayers = grp.layers.slice(0, 2);
    }
    emit({ event: 'cmd_done', cmd: msg.cmd });
  } else if (msg.cmd === 'add_background') {
    const d = ps.app.activeDocument;
    const bg = makeLayer({ id: 9, name: 'Background', isBackgroundLayer: true, kind: 'pixel', parent: null });
    d.layers.push(bg);
    emit({ event: 'cmd_done', cmd: msg.cmd, bgId: bg.id });
  } else if (msg.cmd === 'stop') {
    panel.disconnect();
    for (const t of timers) clearTimeout(t);
    timers.clear();
    emit({ event: 'stopped' });
    process.exit(0);
  }
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on('line', (line) => {
  try {
    const msg = JSON.parse(line);
    handleCmd(msg).catch((err) => {
      emit({ event: 'cmd_error', message: String(err && err.message ? err.message : err) });
    });
  } catch (_) {}
});
rl.on('close', () => {
  panel.disconnect();
  for (const t of timers) clearTimeout(t);
  process.exit(0);
});

emit({ event: 'ready' });
"""


class _NodeUxpHostHarness:
    """Module-local runner executing real photoshop/uxp-plugin/{main,client,dispatcher,read-info}.js."""

    def __init__(self, port: int, *, poll_ms: int = 35) -> None:
        self.port = port
        self.poll_ms = poll_ms
        self.proc: subprocess.Popen[str] | None = None
        self._events: list[dict[str, Any]] = []
        self._cmd_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._cond = threading.Condition()
        self._stderr_lines: list[str] = []
        self._threads: list[threading.Thread] = []

    def _read_stdout(self, pipe) -> None:
        try:
            for line in iter(pipe.readline, ""):
                s = line.strip()
                if not s:
                    continue
                try:
                    ev = json.loads(s)
                except ValueError:
                    ev = {"event": "raw", "line": s}
                with self._cond:
                    self._events.append(ev)
                    if ev.get("event") in ("cmd_done", "cmd_error"):
                        self._cmd_queue.put(ev)
                    self._cond.notify_all()
        finally:
            try:
                pipe.close()
            except OSError:
                pass
            with self._cond:
                self._cond.notify_all()

    def _read_stderr(self, pipe) -> None:
        try:
            for line in iter(pipe.readline, ""):
                with self._cond:
                    self._stderr_lines.append(line)
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    @property
    def stderr_text(self) -> str:
        with self._cond:
            return "".join(self._stderr_lines)

    def start(self) -> "_NodeUxpHostHarness":
        node_exe = shutil.which("node")
        if not node_exe:
            raise FileNotFoundError("node executable not found on PATH")
        cfg = json.dumps({"root": str(ROOT), "port": self.port, "pollMs": self.poll_ms})
        self.proc = subprocess.Popen(
            [node_exe, "-e", _NODE_UXP_HOST_JS, cfg],
            cwd=str(ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        t1 = threading.Thread(target=self._read_stdout, args=(self.proc.stdout,), daemon=True)
        t2 = threading.Thread(target=self._read_stderr, args=(self.proc.stderr,), daemon=True)
        self._threads = [t1, t2]
        t1.start()
        t2.start()
        deadline = time.monotonic() + 8.0
        with self._cond:
            while not any(e.get("event") == "ready" for e in self._events):
                if self.proc.poll() is not None:
                    raise RuntimeError(f"Node host exited early: stderr={self.stderr_text}")
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"Node host timed out waiting for ready: stderr={self.stderr_text}")
                self._cond.wait(rem)
        return self

    def send(self, payload: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
        assert self.proc is not None and self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()
        ev = self._cmd_queue.get(timeout=timeout)
        if ev.get("event") == "cmd_error":
            raise RuntimeError(f"Node host command error: {ev.get('message')}")
        return ev

    def connect(self, token: str) -> dict[str, Any]:
        return self.send({"cmd": "click_connect", "token": token})

    def wait_bridge_connected(self, token: str, port: int | None = None, timeout: float = 5.0) -> None:
        client = BridgeHttpClient(port or self.port, token=token, timeout=2.0)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st, _, body = client.health()
            if st == 200 and isinstance(body, dict) and body.get("plugin_connected"):
                return
            time.sleep(0.04)
        raise TimeoutError("Node UXP host did not establish plugin_connected=True")

    def wait_ui_disconnected(self, timeout: float = 5.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                statuses = [e for e in self._events if e.get("event") == "status"]
                if statuses and statuses[-1].get("running") is False and statuses[-1].get("connectDisabled") is False:
                    return statuses[-1]
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"Timed out waiting for UI disconnect; statuses={statuses[-5:]}")
                self._cond.wait(rem)

    def stop(self) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            try:
                if self.proc.stdin is not None:
                    self.proc.stdin.write('{"cmd":"stop"}\n')
                    self.proc.stdin.flush()
                    self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=2.0)
        for t in self._threads:
            t.join(timeout=2.0)

    def __enter__(self) -> "_NodeUxpHostHarness":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


class TestTier1_F3_1_UxpBridgeHardening(unittest.TestCase):
    TIER = 1
    FEATURES = ("F3.1",)

    def test_f3_1_t1_subprocess_startup_banner_health_and_port_8766(self) -> None:
        self.assertTrue(is_port_free(UXP_PORT), f"Port {UXP_PORT} must be free before test")
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", str(UXP_PORT)]) as proc:
                self.assertEqual(proc.port, UXP_PORT)
                self.assertIn(f"127.0.0.1:{UXP_PORT}", proc.stdout_text)
                self.assertTrue(PS_RUNTIME_TOKEN.is_file())
                self.assertFalse(PS_LEGACY_TOKEN.exists())
                token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                self.assertGreaterEqual(len(token), 32)
                self.assertFalse(any(ch.isspace() for ch in token))

                status, _, body = BridgeHttpClient(UXP_PORT, token=token).health()
                self.assertEqual(status, 200)
                self.assertTrue(body["success"])
                self.assertTrue(body["ok"])
                self.assertEqual(body["app"], "photoshop")
                self.assertEqual(body["port"], UXP_PORT)
                self.assertEqual(body["protocol"], 1)

    def test_f3_1_t1_token_precedence_env_runtime_legacy(self) -> None:
        legacy_tok = "legacy_" + ("L" * 33)
        runtime_tok = "runtime_" + ("R" * 33)
        env_tok = "envtok_" + ("E" * 33)

        with BackupRuntime("photoshop"):
            # (a) legacy bridge-token.txt only -> accepted, does not create .runtime token
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.write_text(legacy_tok, encoding="utf-8")
            with start_bridge_subprocess(
                "photoshop",
                kind="photoshop_uxp",
                extra_args=["--port", "0"],
                env={"PS_UXP_TOKEN": None},
            ) as proc:
                assert proc.port is not None
                self.assertFalse(PS_RUNTIME_TOKEN.exists())
                st, _, body = BridgeHttpClient(proc.port, token=legacy_tok).health()
                self.assertEqual(st, 200)
                self.assertTrue(body["success"])

            # (b) runtime token overrides legacy token
            RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            PS_RUNTIME_TOKEN.write_text(runtime_tok, encoding="utf-8")
            with start_bridge_subprocess(
                "photoshop",
                kind="photoshop_uxp",
                extra_args=["--port", "0"],
                env={"PS_UXP_TOKEN": None},
            ) as proc:
                assert proc.port is not None
                st_rt, _, _ = BridgeHttpClient(proc.port, token=runtime_tok).health()
                st_leg, _, err_leg = BridgeHttpClient(proc.port, token=legacy_tok).health()
                self.assertEqual(st_rt, 200)
                self.assertEqual(st_leg, 401)
                self.assertEqual(err_leg["error"]["code"], "unauthorized")

            # (c) PS_UXP_TOKEN env overrides both files
            with start_bridge_subprocess(
                "photoshop",
                kind="photoshop_uxp",
                extra_args=["--port", "0"],
                env={"PS_UXP_TOKEN": env_tok},
            ) as proc:
                assert proc.port is not None
                st_env, _, _ = BridgeHttpClient(proc.port, token=env_tok).health()
                st_rt, _, _ = BridgeHttpClient(proc.port, token=runtime_tok).health()
                self.assertEqual(st_env, 200)
                self.assertEqual(st_rt, 401)

    def test_f3_1_t1_core_error_schema_and_outcome_unknown_timeout(self) -> None:
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", "0"]) as proc:
                assert proc.port is not None
                token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                client = _make_uxp_client(proc.port)

                # (a) validation error via HTTP /call
                st_val, _, body_val = BridgeHttpClient(proc.port, token=token).post_call("unknown_op", {})
                self.assertIn(st_val, (200, 400))
                self.assertFalse(body_val["success"])
                self.assertEqual(body_val["error"]["code"], "validation_error")

                # (b) disconnected when no worker attached
                disc = client.call("session_info", {}, timeout=1.0)
                self.assertFalse(disc["success"])
                self.assertEqual(disc["error"]["code"], "disconnected")
                self.assertFalse(disc.get("outcome_unknown", False))

                # (c) held/claimed job timeout -> outcome_unknown=True + (d) busy + (e) late result clears
                gate = threading.Event()
                with MockPanelWorker(proc.port, token) as worker:
                    worker.hold_results(gate)
                    timed_out = client.call("session_info", {}, timeout=0.2)
                    self.assertFalse(timed_out["success"])
                    self.assertEqual(timed_out["error"]["code"], "timeout")
                    self.assertIs(timed_out["outcome_unknown"], True)
                    job_id = timed_out.get("job_id")
                    self.assertTrue(job_id)

                    busy = client.call("session_info", {}, timeout=0.5)
                    self.assertFalse(busy["success"])
                    self.assertEqual(busy["error"]["code"], "busy")
                    self.assertIs(busy["outcome_unknown"], True)

                    gate.set()
                    worker.wait_for_delivery(1, timeout=3.0)

                    _, _, health = BridgeHttpClient(proc.port, token=token).health()
                    self.assertFalse(health["busy"])
                    self.assertFalse(health["outcome_unknown"])
                    self.assertEqual(health["last_result"]["job_id"], job_id)
                    ok = client.call("session_info", {}, timeout=2.0)
                    self.assertTrue(ok["success"])

    def test_f3_1_t1_active_job_health_liveness_and_seconds_expiry(self) -> None:
        self.assertTrue(is_port_free(UXP_PORT), f"Port {UXP_PORT} must be free before test")
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", str(UXP_PORT)]) as proc:
                token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                gate = threading.Event()
                with MockPanelWorker(UXP_PORT, token) as worker:
                    worker.hold_results(gate)
                    t0 = time.monotonic()
                    res = asyncio.run(uxp_tools.call("session_info", {}, timeout=0.15))
                    elapsed = time.monotonic() - t0
                    self.assertLess(elapsed, 1.5)
                    self.assertFalse(res["success"])
                    self.assertEqual(res["error"]["code"], "timeout")
                    self.assertIs(res["outcome_unknown"], True)

                    claimed = worker.wait_for_claim(1, timeout=2.0)
                    now_sec = time.time()
                    self.assertIsInstance(claimed["expires_at"], float)
                    self.assertGreater(claimed["expires_at"], now_sec - 5.0)
                    self.assertLess(claimed["expires_at"], now_sec + 60.0)

                    gate.set()
                    worker.wait_for_delivery(1, timeout=3.0)

                    # Verify health() during active (non-timed-out) job
                    gate2 = threading.Event()
                    worker.hold_results(gate2)
                    holder = {}

                    def _bg_call() -> None:
                        holder["res"] = asyncio.run(uxp_tools.call("session_info", {}, timeout=3.0))

                    th = threading.Thread(target=_bg_call, daemon=True)
                    th.start()
                    claimed2 = worker.wait_for_claim(2, timeout=2.0)
                    _, _, health = BridgeHttpClient(UXP_PORT, token=token).health()
                    self.assertTrue(health["job_active"])
                    self.assertTrue(health["plugin_connected"])
                    self.assertEqual(health["active_job_id"], claimed2["id"])
                    self.assertIs(health["outcome_unknown"], False)
                    gate2.set()
                    th.join(timeout=3.0)
                    self.assertTrue(holder["res"]["success"])

    def test_f3_1_t1_state_journal_restart_and_online_clear_unknown(self) -> None:
        port = find_free_port()
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            PS_STATE_FILE.unlink(missing_ok=True)
            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", str(port)]) as proc:
                token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                gate = threading.Event()
                with MockPanelWorker(port, token) as worker:
                    worker.hold_results(gate)
                    client = _make_uxp_client(port)
                    timed_out = client.call("session_info", {}, timeout=0.15)
                    self.assertTrue(timed_out["outcome_unknown"])
                    job_id = timed_out["job_id"]
                    worker.stop()
                    gate.set()

            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", str(port)]) as restarted:
                http_cli = BridgeHttpClient(port, token=token)
                _, _, health = http_cli.health()
                self.assertTrue(health["busy"])
                self.assertTrue(health["outcome_unknown"])
                self.assertEqual(health["active_job_id"], job_id)
                _, _, nxt = http_cli.next_job()
                self.assertEqual(nxt, {"job": None})

                cleared = _run_uxp_bridge_cli(
                    ["--clear-unknown", "--port", str(port), "--job-id", job_id],
                    env={"PS_UXP_TOKEN": None},
                )
                self.assertEqual(cleared.returncode, 0, cleared.stderr)
                parsed = json.loads(cleared.stdout)
                self.assertTrue(parsed["success"])
                self.assertTrue(parsed["cleared"])

                st_stale, _, body_stale = http_cli.post_result(job_id, {"success": True})
                self.assertEqual(st_stale, 200)
                self.assertTrue(body_stale["success"])
                self.assertTrue(body_stale.get("stale"))

                with MockPanelWorker(port, token):
                    ok = _make_uxp_client(port).call("session_info", {}, timeout=2.0)
                    self.assertTrue(ok["success"])

    def test_f3_1_t1_offline_clear_unknown_cli_fallback(self) -> None:
        port = find_free_port()
        unused_port = find_free_port()
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            PS_STATE_FILE.unlink(missing_ok=True)
            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", str(port)]):
                token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                gate = threading.Event()
                with MockPanelWorker(port, token) as worker:
                    worker.hold_results(gate)
                    timed_out = _make_uxp_client(port).call("session_info", {}, timeout=0.15)
                    job_id = timed_out["job_id"]
                    worker.stop()
                    gate.set()

            offline = _run_uxp_bridge_cli(
                ["--clear-unknown", "--port", str(unused_port), "--job-id", job_id],
                env={"PS_UXP_TOKEN": None},
            )
            self.assertEqual(offline.returncode, 0, offline.stderr)
            parsed = json.loads(offline.stdout)
            self.assertTrue(parsed["success"])
            self.assertTrue(parsed["cleared"])

            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", str(port)]):
                _, _, health = BridgeHttpClient(port, token=token).health()
                self.assertFalse(health["busy"])
                self.assertFalse(health["outcome_unknown"])


class TestTier2_F3_1_UxpBridgeBoundaries(unittest.TestCase):
    TIER = 2
    FEATURES = ("F3.1",)

    def test_f3_1_t2_host_origin_auth_and_options_cors_guards(self) -> None:
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", "0"]) as proc:
                assert proc.port is not None
                token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                cli = BridgeHttpClient(proc.port, token=token)

                # Auth failures
                st, _, body = cli.request("GET", "/health", omit_auth=True)
                self.assertEqual(st, 401)
                self.assertEqual(body["error"]["code"], "unauthorized")
                st, _, body = cli.request("GET", "/health", headers={"Authorization": "Bearer wrong"})
                self.assertEqual(st, 401)
                self.assertEqual(body["error"]["code"], "unauthorized")

                # Host failures
                for host_hdrs in (
                    [("Host", f"127.0.0.1:{proc.port + 1}"), ("Authorization", f"Bearer {token}")],
                    [("Host", "127.0.0.1"), ("Authorization", f"Bearer {token}")],
                    [("Host", f"[::1]:{proc.port}"), ("Authorization", f"Bearer {token}")],
                    [
                        ("Host", f"127.0.0.1:{proc.port}"),
                        ("Host", f"127.0.0.1:{proc.port}"),
                        ("Authorization", f"Bearer {token}"),
                    ],
                ):
                    st, _, body = cli.request("GET", "/health", header_pairs=host_hdrs)
                    self.assertEqual(st, 403)
                    self.assertEqual(body["error"]["code"], "forbidden_host")

                # Origin failures
                for orig_hdrs in (
                    [("Host", f"127.0.0.1:{proc.port}"), ("Origin", "https://evil.example"), ("Authorization", f"Bearer {token}")],
                    [
                        ("Host", f"127.0.0.1:{proc.port}"),
                        ("Origin", "null"),
                        ("Origin", "file://"),
                        ("Authorization", f"Bearer {token}"),
                    ],
                ):
                    st, _, body = cli.request("GET", "/health", header_pairs=orig_hdrs)
                    self.assertEqual(st, 403)
                    self.assertEqual(body["error"]["code"], "forbidden_origin")

                # OPTIONS CORS
                for origin in ("file://", "null"):
                    st, hdrs, _ = cli.options("/health", headers={"Origin": origin})
                    self.assertEqual(st, 204)
                    self.assertEqual(hdrs.get("access-control-allow-origin"), origin)
                st, _, _ = cli.options("/clear-unknown", headers={"Origin": "file://"})
                self.assertEqual(st, 404)
                st, _, body = cli.options(
                    "/health",
                    headers={"Origin": "file://", "Access-Control-Request-Headers": "X-Evil"},
                )
                self.assertEqual(st, 403)
                self.assertEqual(body["error"]["code"], "forbidden_headers")

    def test_f3_1_t2_strict_loads_and_malformed_http_payloads(self) -> None:
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", "0"]) as proc:
                assert proc.port is not None
                token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                cli = BridgeHttpClient(proc.port, token=token)

                st, _, body = cli.request(
                    "POST",
                    "/call",
                    raw_body=b'{"operation":"session_info","args":{}}',
                    headers={"Content-Type": "text/plain"},
                )
                self.assertEqual(st, 400)
                self.assertEqual(body["error"]["code"], "validation_error")

                for bad_bytes in (
                    b"[]",
                    b'{"operation":"session_info","operation":"session_info","args":{}}',
                    b'{"operation":"session_info","args":{},"timeout":NaN}',
                    b'{"operation":"session_info","args":{},"timeout":1e999}',
                ):
                    st, _, body = cli.request("POST", "/call", raw_body=bad_bytes)
                    self.assertEqual(st, 400)
                    self.assertEqual(body["error"]["code"], "validation_error")

                # Missing / zero / oversized Content-Length and Transfer-Encoding: chunked
                raw_cases = [
                    (
                        f"POST /call HTTP/1.1\r\nHost: 127.0.0.1:{proc.port}\r\n"
                        f"Authorization: Bearer {token}\r\nContent-Type: application/json\r\n"
                        f"Connection: close\r\n\r\n"
                    ).encode("ascii"),
                    (
                        f"POST /call HTTP/1.1\r\nHost: 127.0.0.1:{proc.port}\r\n"
                        f"Authorization: Bearer {token}\r\nContent-Type: application/json\r\n"
                        f"Content-Length: 0\r\nConnection: close\r\n\r\n"
                    ).encode("ascii"),
                    (
                        f"POST /call HTTP/1.1\r\nHost: 127.0.0.1:{proc.port}\r\n"
                        f"Authorization: Bearer {token}\r\nContent-Type: application/json\r\n"
                        f"Content-Length: {MAX_BODY + 1}\r\nConnection: close\r\n\r\n"
                    ).encode("ascii"),
                    (
                        f"POST /call HTTP/1.1\r\nHost: 127.0.0.1:{proc.port}\r\n"
                        f"Authorization: Bearer {token}\r\nContent-Type: application/json\r\n"
                        f"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n0\r\n\r\n"
                    ).encode("ascii"),
                ]
                for raw in raw_cases:
                    resp = raw_http_socket(proc.port, raw).decode("utf-8", errors="replace")
                    self.assertIn("400", resp.splitlines()[0])
                    self.assertIn("validation_error", resp)

    def test_f3_1_t2_windows_port_exclusivity_and_no_token_leak(self) -> None:
        secret = "uxp_secret_must_never_leak_" + ("Z" * 20)
        port = find_free_port()
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            with start_bridge_subprocess(
                "photoshop",
                kind="photoshop_uxp",
                extra_args=["--port", str(port)],
                env={"PS_UXP_TOKEN": secret},
            ):
                dup = _run_uxp_bridge_cli(["--port", str(port)], env={"PS_UXP_TOKEN": secret})
                self.assertEqual(dup.returncode, 2)
                self.assertTrue(dup.stderr.strip())
                self.assertNotIn(secret, dup.stdout)
                self.assertNotIn(secret, dup.stderr)

            for bad_tok in ("short", "bad token with spaces " + ("a" * 20)):
                res = _run_uxp_bridge_cli(["--port", "0"], env={"PS_UXP_TOKEN": bad_tok})
                self.assertEqual(res.returncode, 2)
                self.assertNotIn(bad_tok, res.stderr)

    def test_f3_1_t2_clear_unknown_cli_guards_and_mismatch(self) -> None:
        no_flag = _run_uxp_bridge_cli(["--job-id", "abc"])
        self.assertEqual(no_flag.returncode, 2)

        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", "0"]) as proc:
                assert proc.port is not None
                token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                gate = threading.Event()
                with MockPanelWorker(proc.port, token) as worker:
                    worker.hold_results(gate)
                    holder: dict[str, Any] = {}

                    def _bg() -> None:
                        holder["res"] = _make_uxp_client(proc.port).call("session_info", {}, timeout=5.0)

                    th = threading.Thread(target=_bg, daemon=True)
                    th.start()
                    worker.wait_for_claim(1, timeout=2.0)

                    # While job is active (not yet outcome_unknown), --clear-unknown returns job_active
                    active_res = _run_uxp_bridge_cli(
                        ["--clear-unknown", "--port", str(proc.port)],
                        env={"PS_UXP_TOKEN": None},
                    )
                    self.assertEqual(active_res.returncode, 1)
                    self.assertEqual(json.loads(active_res.stdout)["error"]["code"], "job_active")

                    gate.set()
                    th.join(timeout=5.0)
                    self.assertTrue(holder["res"]["success"])

                    # Now wedge job and test wrong job-id mismatch
                    gate2 = threading.Event()
                    worker.hold_results(gate2)
                    timed_out = _make_uxp_client(proc.port).call("session_info", {}, timeout=0.15)
                    real_id = timed_out["job_id"]
                    wrong_id = "0" * 32 if real_id != ("0" * 32) else "1" * 32
                    mismatch = _run_uxp_bridge_cli(
                        ["--clear-unknown", "--port", str(proc.port), "--job-id", wrong_id],
                        env={"PS_UXP_TOKEN": None},
                    )
                    self.assertEqual(mismatch.returncode, 1)
                    self.assertEqual(json.loads(mismatch.stdout)["error"]["code"], "job_mismatch")

                    _, _, health = BridgeHttpClient(proc.port, token=token).health()
                    self.assertTrue(health["outcome_unknown"])
                    self.assertEqual(health["active_job_id"], real_id)
                    gate2.set()
                    worker.wait_for_delivery(2, timeout=3.0)

    def test_f3_1_t2_validation_boundaries_across_uxp_operations(self) -> None:
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", "0"]) as proc:
                assert proc.port is not None
                token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                http_cli = BridgeHttpClient(proc.port, token=token)
                with MockPanelWorker(proc.port, token):
                    st, _, ok_legacy = http_cli.post_call("get_active_document_info", {"max_depth": -50})
                    self.assertEqual(st, 200)
                    self.assertTrue(ok_legacy["success"])

                    st, _, ok_color = http_cli.post_call(
                        "update_layer", {"document_id": 1, "layer_id": 2, "blend_mode": "color"}
                    )
                    self.assertEqual(st, 200)
                    self.assertTrue(ok_color["success"])

                    invalid_calls = [
                        ("document_info", {"max_depth": -2}),
                        ("document_info", {"max_depth": 101}),
                        ("update_layer", {"document_id": 1, "layer_id": 2, "blend_mode": "unknown"}),
                        ("update_layer", {"document_id": 1, "layer_id": 2, "opacity": True}),
                        ("update_layer", {"document_id": 1, "layer_id": 2, "name": "a\x00b"}),
                        ("export_image", {"file_path": r"\\server\share\a.jpg"}),
                        ("export_image", {"file_path": r"\\?\C:\a.jpg"}),
                        ("export_image", {"file_path": r"C:\tmp\CON.jpg"}),
                        ("export_image", {"file_path": r"C:\tmp\a.jpg:ads"}),
                        ("export_image", {"file_path": r"C:\tmp\ok.jpg", "region": [10, 10, 10, 20]}),
                        ("create_group", {"layer_ids": [1, 1]}),
                        ("arrange_layer", {"layer_id": 2, "placement": "top", "target_layer_id": 3}),
                        ("arrange_layer", {"layer_id": 2, "placement": "above"}),
                        ("select", {"mode": "rect", "width": 0, "height": 10}),
                    ]
                    for op, args in invalid_calls:
                        with self.subTest(op=op, args=args):
                            st, _, body = http_cli.post_call(op, args)
                            self.assertIn(st, (200, 400))
                            self.assertFalse(body["success"])
                            self.assertEqual(body["error"]["code"], "validation_error")

    def test_f3_1_t2_package_import_and_rst_socket_safety(self) -> None:
        r_root = subprocess.run(
            [sys.executable, "-c", "import photoshop.uxp_tools, photoshop.uxp_bridge"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(r_root.returncode, 0, r_root.stderr)
        r_pkg = subprocess.run(
            [sys.executable, "-c", "import uxp_tools, uxp_bridge"],
            cwd=str(ROOT / "photoshop"),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(r_pkg.returncode, 0, r_pkg.stderr)

        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", "0"]) as proc:
                assert proc.port is not None
                token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                gate = threading.Event()
                with MockPanelWorker(proc.port, token) as worker:
                    worker.hold_results(gate)
                    payload = b'{"operation":"session_info","args":{},"timeout":2}'
                    raw_req = (
                        f"POST /call HTTP/1.1\r\nHost: 127.0.0.1:{proc.port}\r\n"
                        f"Authorization: Bearer {token}\r\nContent-Type: application/json\r\n"
                        f"Content-Length: {len(payload)}\r\n\r\n"
                    ).encode("ascii") + payload
                    raw_http_socket(proc.port, raw_req, rst_after_send=True, delay_before_rst=0.05)
                    worker.wait_for_claim(1, timeout=2.0)
                    gate.set()
                    worker.wait_for_delivery(1, timeout=3.0)

                    _, _, health = BridgeHttpClient(proc.port, token=token).health()
                    self.assertTrue(health["success"])
                    self.assertNotIn("Traceback", proc.stderr_text)


class TestTier1_F3_2_UxpRoutingAndPlugin(unittest.TestCase):
    TIER = 1
    FEATURES = ("F3.2",)

    def test_f3_2_t1_mcp_stdio_tool_gating_com_vs_uxp(self) -> None:
        async def _check() -> tuple[set[str], set[str], set[str]]:
            async with mcp_session(PS_SERVER, env={"PS_UXP_ENABLED": None}, use_uv=True, timeout=60.0) as h_unset:
                tools_unset = set(await h_unset.list_tools())
            async with mcp_session(PS_SERVER, env={"PS_UXP_ENABLED": "0"}, use_uv=True, timeout=60.0) as h_zero:
                tools_zero = set(await h_zero.list_tools())
            async with mcp_session(PS_SERVER, env={"PS_UXP_ENABLED": "1"}, use_uv=True, timeout=60.0) as h_one:
                tools_one = set(await h_one.list_tools())
            return tools_unset, tools_zero, tools_one

        tools_unset, tools_zero, tools_one = asyncio.run(_check())
        self.assertEqual({t for t in tools_unset if t.startswith("photoshop_uxp_")}, set())
        self.assertEqual({t for t in tools_zero if t.startswith("photoshop_uxp_")}, set())
        self.assertEqual(len(EXPECTED_UXP_TOOLS), 21)
        self.assertLess(tools_zero, tools_one)
        self.assertEqual(tools_one - tools_zero, EXPECTED_UXP_TOOLS)

    def test_f3_2_t1_read_routing_over_real_mcp_stdio_and_bridge(self) -> None:
        self.assertTrue(is_port_free(UXP_PORT), f"Port {UXP_PORT} must be free before test")
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", str(UXP_PORT)]):
                token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                with _NodeUxpHostHarness(UXP_PORT) as host:
                    host.connect(token)
                    host.wait_bridge_connected(token)

                    async def _run() -> dict[str, Any]:
                        async with mcp_session(
                            PS_SERVER,
                            env={"PS_UXP_ENABLED": "1", "PS_UXP_TOKEN": None},
                            use_uv=True,
                            timeout=60.0,
                        ) as handle:
                            return {
                                "status": await handle.call_tool_json("photoshop_uxp_status"),
                                "session": await handle.call_tool_json("photoshop_get_session_info"),
                                "doc": await handle.call_tool_json("photoshop_get_active_document_info"),
                                "sel": await handle.call_tool_json("photoshop_get_selection_info"),
                            }

                    out = asyncio.run(_run())
                    self.assertTrue(out["status"]["plugin_connected"])
                    self.assertTrue(out["session"]["is_running"])
                    self.assertEqual(out["session"]["build"], "28.0.0.20")
                    self.assertEqual(out["session"]["ruler_units"], "cm")
                    self.assertEqual(out["doc"]["active_layer"]["name"], "Artwork")
                    art = next(l for l in out["doc"]["layers"] if l["id"] == 11)
                    self.assertTrue(art["has_mask"])
                    self.assertFalse(art["has_vector_mask"])
                    self.assertEqual(art["blend_mode"], "colorblend")
                    self.assertTrue(out["sel"]["has_selection"])

    def test_f3_2_t1_node_client_receipt_delivery_and_no_replay_over_http(self) -> None:
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", "0"]) as proc:
                assert proc.port is not None
                token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                bridge_port = proc.port

                # Proxy that fails the 1st POST /result to prove client.js retries /result without re-dispatching
                state_proxy = {"result_posts": 0, "lock": threading.Lock()}

                class _ProxyHandler(BaseHTTPRequestHandler):
                    def log_message(self, format, *args):
                        pass

                    def _forward(self, method: str) -> None:
                        length = int(self.headers.get("Content-Length", "0"))
                        raw_body = self.rfile.read(length) if length > 0 else b""
                        if self.path == "/result" and method == "POST":
                            with state_proxy["lock"]:
                                state_proxy["result_posts"] += 1
                                post_num = state_proxy["result_posts"]
                            if post_num == 1:
                                self.send_response(502)
                                self.send_header("Content-Length", "0")
                                self.end_headers()
                                return
                        fwd_headers = {
                            k: v
                            for k, v in self.headers.items()
                            if k.lower() not in ("host", "content-length", "connection")
                        }
                        fwd_headers["Host"] = f"127.0.0.1:{bridge_port}"
                        req = Request(
                            f"http://127.0.0.1:{bridge_port}{self.path}",
                            data=raw_body if method == "POST" else None,
                            headers=fwd_headers,
                            method=method,
                        )
                        try:
                            with urlopen(req, timeout=5) as resp:
                                resp_bytes = resp.read()
                                status_code = resp.status
                        except HTTPError as err:
                            resp_bytes = err.read()
                            status_code = err.code
                        self.send_response(status_code)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(resp_bytes)))
                        self.end_headers()
                        self.wfile.write(resp_bytes)

                    def do_GET(self) -> None:
                        self._forward("GET")

                    def do_POST(self) -> None:
                        self._forward("POST")

                proxy = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler)
                proxy_thread = threading.Thread(target=proxy.serve_forever, daemon=True)
                proxy_thread.start()
                try:
                    rules = {
                        "create_group": {"delayMs": 100},
                        "delete_layer": {"throwMessage": "host boom"},
                    }
                    with NodeWorker("photoshop", proxy.server_port, token, poll_ms=30, rules=rules) as nw:
                        nw.wait_connected()
                        client = _make_uxp_client(bridge_port)
                        res1 = client.call("create_group", {"name": "G1"}, timeout=3.0)
                        self.assertTrue(res1["success"])
                        self.assertGreaterEqual(state_proxy["result_posts"], 2)
                        dispatched_g1 = [
                            e for e in nw.events if e.get("event") == "dispatched" and e.get("operation") == "create_group"
                        ]
                        self.assertEqual(len(dispatched_g1), 1)

                        res2 = client.call("delete_layer", {"layer_id": 5}, timeout=3.0)
                        self.assertFalse(res2["success"])
                        self.assertEqual(res2["error"]["code"], "host_error")
                        self.assertIn("host boom", res2["error"]["message"])
                finally:
                    proxy.shutdown()
                    proxy.server_close()
                    proxy_thread.join(timeout=2.0)

    def test_f3_2_t1_node_read_info_empty_active_layer_and_n_plus_1_batch_fix(self) -> None:
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", "0"]) as proc:
                assert proc.port is not None
                token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                client = _make_uxp_client(proc.port)
                with _NodeUxpHostHarness(proc.port) as host:
                    host.connect(token)
                    host.wait_bridge_connected(token)

                    host.send({"cmd": "set_state", "opts": {"scene": "many_layers_empty_active"}})
                    res_empty = client.call("get_active_document_info", {}, timeout=3.0)
                    self.assertTrue(res_empty["success"])
                    self.assertIsNone(res_empty["active_layer"])
                    self.assertEqual(len(res_empty["layers"][0]["children"]), 6)
                    m_empty = host.send({"cmd": "get_metrics"})
                    self.assertEqual(m_empty["batchCallCount"], 1)  # 1 batched mask query, 0 layerID

                    host.send({"cmd": "set_state", "opts": {"scene": "many_layers_empty_active"}, "activeLayersNonEmpty": True})
                    res_non_empty = client.call("get_active_document_info", {}, timeout=3.0)
                    self.assertTrue(res_non_empty["success"])
                    self.assertIsNotNone(res_non_empty["active_layer"])
                    m_non_empty = host.send({"cmd": "get_metrics"})
                    self.assertEqual(m_non_empty["batchCallCount"], 2)  # layerID + 1 batched mask query (not 1 + 2*N)

    def test_f3_2_t1_node_expanded_doc_and_layer_ops_over_http(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e2e_uxp_ops_") as tmpdir:
            export_path = str(Path(tmpdir) / "out_preview.jpg")
            save_path = str(Path(tmpdir) / "saved_doc.psd")
            with BackupRuntime("photoshop"):
                PS_RUNTIME_TOKEN.unlink(missing_ok=True)
                PS_LEGACY_TOKEN.unlink(missing_ok=True)
                with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", "0"]) as proc:
                    assert proc.port is not None
                    token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                    client = _make_uxp_client(proc.port)
                    with _NodeUxpHostHarness(proc.port) as host:
                        host.connect(token)
                        host.wait_bridge_connected(token)

                        created = client.call("create_document", {"width": 640, "height": 480, "name": "NewUXP"})
                        self.assertTrue(created["success"])
                        doc2_id = created["document"]["id"]

                        host.send({"cmd": "reset_metrics"})
                        txt = client.call("create_text_layer", {"document_id": doc2_id, "text": "Hello UXP", "size": 28})
                        self.assertTrue(txt["success"])
                        txt_id = txt["layer"]["id"]

                        solid = client.call("create_solid_color_layer", {"document_id": doc2_id, "color_r": 10, "color_g": 200, "color_b": 30})
                        self.assertTrue(solid["success"])
                        solid_id = solid["layer"]["id"]

                        grp = client.call("create_group", {"document_id": doc2_id, "name": "Pack", "layer_ids": [txt_id]})
                        self.assertTrue(grp["success"])

                        upd = client.call(
                            "update_layer",
                            {
                                "document_id": doc2_id,
                                "layer_id": txt_id,
                                "blend_mode": "color",
                                "fill_opacity": 60,
                                "clipped": True,
                                "select": True,
                            },
                        )
                        self.assertTrue(upd["success"])
                        self.assertEqual(upd["layer"]["fill_opacity"], 60)

                        tr = client.call("transform_layer", {"document_id": doc2_id, "layer_id": txt_id, "width": 240, "rotate": 15})
                        self.assertTrue(tr["success"])

                        dup = client.call("duplicate_layer", {"document_id": doc2_id, "layer_id": txt_id, "new_name": "TextCopy"})
                        self.assertTrue(dup["success"])

                        arr = client.call("arrange_layer", {"document_id": doc2_id, "layer_id": solid_id, "placement": "top"})
                        self.assertTrue(arr["success"])

                        sel1 = client.call("select", {"document_id": doc2_id, "mode": "rect", "x": 10, "y": 10, "width": 100, "height": 80})
                        self.assertTrue(sel1["has_selection"])
                        sel2 = client.call(
                            "select",
                            {"document_id": doc2_id, "mode": "layer_pixels", "layer_id": txt_id, "combine": "add", "feather": 3},
                        )
                        self.assertTrue(sel2["success"])

                        # Activate doc 1 so doc2 is inactive, then run layer_mask on inactive doc2
                        self.assertTrue(client.call("activate_document", {"document_id": 1})["success"])
                        msk = client.call("layer_mask", {"document_id": doc2_id, "layer_id": solid_id, "action": "from_selection"})
                        self.assertTrue(msk["success"])
                        self.assertTrue(msk["has_mask"])

                        # Verify 1 suspended history per mutation (10 mutations) and 0 on undo
                        metrics_pre_undo = host.send({"cmd": "get_metrics"})
                        suspends = [h for h in metrics_pre_undo["historyEvents"] if h[0] == "suspend"]
                        resumes = [h for h in metrics_pre_undo["historyEvents"] if h[0] == "resume" and h[2] is True]
                        self.assertEqual(len(suspends), 10)
                        self.assertEqual(len(resumes), 10)

                        host.send({"cmd": "reset_metrics"})
                        und = client.call("undo", {"document_id": doc2_id, "steps": 1})
                        self.assertTrue(und["success"])
                        self.assertEqual(host.send({"cmd": "get_metrics"})["historyEvents"], [])

                        exp = client.call("export_image", {"document_id": doc2_id, "file_path": export_path, "format": "jpg"})
                        self.assertTrue(exp["success"])
                        self.assertTrue(Path(export_path).is_file())
                        self.assertGreater(Path(export_path).stat().st_size, 0)

                        sav = client.call("save_document", {"document_id": doc2_id, "file_path": save_path, "format": "psd"})
                        self.assertTrue(sav["success"])
                        self.assertTrue(Path(save_path).is_file())

                        cls = client.call("close_document", {"document_id": doc2_id, "save": False})
                        self.assertTrue(cls["closed"])

    def test_f3_2_t1_node_main_panel_ui_locks_and_lifecycle_over_http(self) -> None:
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", "0"]) as proc:
                assert proc.port is not None
                token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                bad_tok = "wrong_token_" + ("X" * 24)
                with _NodeUxpHostHarness(proc.port) as host:
                    # (a) failed connect preserves tokenInput.value and unlocks controls
                    ev_fail = host.connect(bad_tok)
                    ui_fail = ev_fail["ui"]
                    self.assertEqual(ui_fail["tokenValue"], bad_tok)
                    self.assertFalse(ui_fail["connectDisabled"])
                    self.assertFalse(ui_fail["tokenDisabled"])
                    self.assertTrue(ui_fail["disconnectDisabled"])

                    # (b) valid connect clears tokenInput.value, locks inputs, enables disconnect
                    ev_ok = host.connect(token)
                    ui_ok = ev_ok["ui"]
                    self.assertEqual(ui_ok["tokenValue"], "")
                    self.assertTrue(ui_ok["connectDisabled"])
                    self.assertTrue(ui_ok["tokenDisabled"])
                    self.assertFalse(ui_ok["disconnectDisabled"])
                    host.wait_bridge_connected(token)

                    # (c) panel hide keeps polling alive
                    host.send({"cmd": "panel_hide"})
                    ok = _make_uxp_client(proc.port).call("session_info", {}, timeout=2.0)
                    self.assertTrue(ok["success"])

                    # (d) panel destroy disconnects cleanly
                    ev_dest = host.send({"cmd": "panel_destroy"})
                    self.assertEqual(ev_dest["ui"]["tokenValue"], "")
                    self.assertFalse(ev_dest["ui"]["connectDisabled"])
                    self.assertTrue(ev_dest["ui"]["disconnectDisabled"])


class TestTier2_F3_2_UxpEdgeAndNoFallback(unittest.TestCase):
    TIER = 2
    FEATURES = ("F3.2",)

    def test_f3_2_t2_zero_com_fallback_when_uxp_bridge_disconnected(self) -> None:
        self.assertTrue(is_port_free(UXP_PORT), f"Port {UXP_PORT} must be free before test")
        async def _run() -> None:
            async with ps_com_mcp_session(
                env={"PS_UXP_ENABLED": "1", "PS_UXP_TOKEN": "t" * 32},
                timeout=30.0,
            ) as (handle, controller):
                for tool_name in (
                    "photoshop_get_session_info",
                    "photoshop_get_active_document_info",
                    "photoshop_get_selection_info",
                    "photoshop_uxp_status",
                ):
                    res = await handle.call_tool_json(tool_name)
                    self.assertFalse(res["success"])
                    self.assertEqual(res["error"]["code"], "disconnected")
                    self.assertIs(res["outcome_unknown"], False)
                self.assertEqual(controller.state.connect_events, [])
                self.assertEqual(controller.state.calls, [])

        asyncio.run(_run())

    def test_f3_2_t2_zero_com_fallback_when_uxp_host_fails_or_times_out(self) -> None:
        self.assertTrue(is_port_free(UXP_PORT), f"Port {UXP_PORT} must be free before test")
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", str(UXP_PORT)]):
                token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()

                def _handler(job: dict[str, Any]) -> dict[str, Any]:
                    op = job.get("operation")
                    if op == "get_session_info":
                        return {"success": False, "error": {"code": "host_error", "message": "uxp session fail"}, "outcome_unknown": False}
                    if op == "get_active_document_info":
                        return {"success": False, "error": {"code": "host_error", "message": "uxp doc fail"}, "outcome_unknown": False}
                    return {"success": False, "error": {"code": "host_error", "message": "Photoshop đang bận"}, "outcome_unknown": False}

                with MockPanelWorker(UXP_PORT, token, handler=_handler):
                    async def _run() -> None:
                        async with ps_com_mcp_session(
                            env={"PS_UXP_ENABLED": "1", "PS_UXP_TOKEN": token},
                            timeout=30.0,
                        ) as (handle, controller):
                            r1 = await handle.call_tool_json("photoshop_get_session_info")
                            r2 = await handle.call_tool_json("photoshop_get_active_document_info")
                            r3 = await handle.call_tool_json("photoshop_get_selection_info")
                            self.assertFalse(r1["success"])
                            self.assertIn("uxp session fail", r1["error"]["message"])
                            self.assertFalse(r2["success"])
                            self.assertIn("uxp doc fail", r2["error"]["message"])
                            self.assertFalse(r3["success"])
                            self.assertIn("Photoshop đang bận", r3["error"]["message"])
                            self.assertEqual(controller.state.connect_events, [])
                            self.assertEqual(controller.state.calls, [])

                    asyncio.run(_run())

    def test_f3_2_t2_uxp_export_and_save_output_verification_rejects_fakes_over_stdio(self) -> None:
        self.assertTrue(is_port_free(UXP_PORT), f"Port {UXP_PORT} must be free before test")
        with tempfile.TemporaryDirectory(prefix="e2e_uxp_verify_") as tmpdir:
            tmp = Path(tmpdir)
            missing_out = str(tmp / "missing.jpg")
            empty_out = str(tmp / "empty.jpg")
            stale_out = tmp / "stale.jpg"
            stale_out.write_bytes(MINIMAL_JPG_BYTES)
            norm_input = str(tmp / "shot.png")
            norm_expected = tmp / "shot.jpg"

            def _handler(job: dict[str, Any]) -> dict[str, Any]:
                fp = job.get("args", {}).get("file_path", "")
                if fp == empty_out:
                    Path(fp).write_bytes(b"")
                elif fp == str(norm_expected):
                    Path(fp).write_bytes(MINIMAL_JPG_BYTES)
                return {"success": True, "file_path": fp, "format": job.get("args", {}).get("format", "jpg")}

            with BackupRuntime("photoshop"):
                PS_RUNTIME_TOKEN.unlink(missing_ok=True)
                PS_LEGACY_TOKEN.unlink(missing_ok=True)
                with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", str(UXP_PORT)]):
                    token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                    with MockPanelWorker(UXP_PORT, token, handler=_handler) as worker:
                        async def _run() -> None:
                            async with ps_com_mcp_session(
                                env={"PS_UXP_ENABLED": "1", "PS_UXP_TOKEN": token},
                                timeout=30.0,
                            ) as (handle, controller):
                                for bad in ("relative.jpg", r"\\server\share\x.jpg", str(tmp / "CON.jpg")):
                                    r_bad = await handle.call_tool_json(
                                        "photoshop_uxp_export_image", {"file_path": bad, "format": "jpg"}
                                    )
                                    self.assertFalse(r_bad["success"])
                                    self.assertEqual(r_bad["error"]["code"], "validation_error")
                                self.assertEqual(worker.claimed_jobs, [])

                                r_missing = await handle.call_tool_json(
                                    "photoshop_uxp_export_image", {"file_path": missing_out, "format": "jpg"}
                                )
                                self.assertFalse(r_missing["success"])
                                self.assertEqual(r_missing["error"]["code"], "verification_failed")

                                r_empty = await handle.call_tool_json(
                                    "photoshop_uxp_export_image", {"file_path": empty_out, "format": "jpg"}
                                )
                                self.assertFalse(r_empty["success"])
                                self.assertEqual(r_empty["error"]["code"], "verification_failed")

                                r_stale = await handle.call_tool_json(
                                    "photoshop_uxp_save_document", {"file_path": str(stale_out), "format": "jpg"}
                                )
                                self.assertFalse(r_stale["success"])
                                self.assertEqual(r_stale["error"]["code"], "verification_failed")

                                r_ok = await handle.call_tool_json(
                                    "photoshop_uxp_export_image", {"file_path": norm_input, "format": "jpg"}
                                )
                                self.assertTrue(r_ok["success"])
                                self.assertTrue(r_ok["verified"])
                                self.assertEqual(r_ok["file_path"], str(norm_expected))
                                self.assertEqual(r_ok["file_size_bytes"], len(MINIMAL_JPG_BYTES))
                                self.assertEqual(controller.state.calls, [])

                        asyncio.run(_run())

    def test_f3_2_t2_node_read_info_busy_and_race_conditions(self) -> None:
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", "0"]) as proc:
                assert proc.port is not None
                token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                client = _make_uxp_client(proc.port)
                with _NodeUxpHostHarness(proc.port) as host:
                    host.connect(token)
                    host.wait_bridge_connected(token)

                    # 1. isModal === true
                    host.send({"cmd": "set_state", "opts": {"isModal": True}})
                    r_modal = client.call("get_selection_info", {}, timeout=3.0)
                    self.assertFalse(r_modal["success"])
                    self.assertEqual(r_modal["error"]["code"], "host_error")
                    self.assertIn("Photoshop đang bận", r_modal["error"]["message"])
                    self.assertEqual(host.send({"cmd": "get_metrics"})["batchCallCount"], 0)

                    # 2. batchPlay result 9 (modal busy) without retry
                    host.send({"cmd": "set_state", "opts": {"batchErrorMode": "busy"}})
                    r_bp9 = client.call("get_session_info", {}, timeout=3.0)
                    self.assertFalse(r_bp9["success"])
                    self.assertIn("Photoshop đang bận", r_bp9["error"]["message"])
                    self.assertEqual(host.send({"cmd": "get_metrics"})["batchCallCount"], 1)

                    # 3. Document list race mid-get_session_info
                    host.send({"cmd": "set_state", "opts": {"raceOnSessionBuild": True}})
                    r_race1 = client.call("get_session_info", {}, timeout=3.0)
                    self.assertFalse(r_race1["success"])
                    self.assertIn("Danh sách tài liệu đã thay đổi", r_race1["error"]["message"])

                    # 4. Active document switch race mid-get_active_document_info
                    host.send({"cmd": "set_state", "opts": {"raceOnActiveDocRead": True}})
                    r_race2 = client.call("get_active_document_info", {}, timeout=3.0)
                    self.assertFalse(r_race2["success"])
                    self.assertIn("đã thay đổi", r_race2["error"]["message"])

    def test_f3_2_t2_node_dispatcher_guards_rollback_and_expiry(self) -> None:
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", "0"]) as proc:
                assert proc.port is not None
                token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                client = _make_uxp_client(proc.port)
                with _NodeUxpHostHarness(proc.port) as host:
                    host.connect(token)
                    host.wait_bridge_connected(token)

                    # (a) partial update_layer failure rolls back earlier writes
                    host.send({"cmd": "set_state", "opts": {"scene": "guard_scene", "failOpacitySetter": True}})
                    r_fail = client.call(
                        "update_layer",
                        {"document_id": 1, "layer_id": 2, "name": "Changed", "visible": False, "opacity": 20},
                        timeout=3.0,
                    )
                    self.assertFalse(r_fail["success"])
                    metrics = host.send({"cmd": "get_metrics"})
                    self.assertEqual(metrics["layer2State"]["name"], "Before")
                    self.assertTrue(metrics["layer2State"]["visible"])
                    self.assertIn(["resume", 7, False], metrics["historyEvents"])

                    # (b) expired job rejected with code='expired', outcome_unknown=False
                    host.send({"cmd": "set_state", "opts": {"scene": "guard_scene", "nowOffsetSec": 500}})
                    r_exp = client.call("update_layer", {"document_id": 1, "layer_id": 2, "name": "Exp"}, timeout=3.0)
                    self.assertFalse(r_exp["success"])
                    self.assertEqual(r_exp["error"]["code"], "expired")
                    self.assertIs(r_exp["outcome_unknown"], False)
                    self.assertEqual(host.send({"cmd": "get_metrics"})["historyEvents"], [])

                    # (c) delete_layer guards (sole top-level + Background), child deletion allowed
                    host.send({"cmd": "set_state", "opts": {"scene": "guard_scene"}})
                    r_sole = client.call("delete_layer", {"document_id": 1, "layer_id": 3}, timeout=3.0)
                    self.assertFalse(r_sole["success"])
                    self.assertIn("only top-level layer", r_sole["error"]["message"])

                    bg_id = host.send({"cmd": "add_background"})["bgId"]
                    r_bg_del = client.call("delete_layer", {"document_id": 1, "layer_id": bg_id}, timeout=3.0)
                    self.assertFalse(r_bg_del["success"])
                    self.assertIn("Background", r_bg_del["error"]["message"])

                    # (d) update_layer guards (pass_through on pixel, clipped on group, visible=False on Background)
                    self.assertIn("pass_through", client.call("update_layer", {"document_id": 1, "layer_id": 2, "blend_mode": "pass_through"})["error"]["message"])
                    self.assertIn("group", client.call("update_layer", {"document_id": 1, "layer_id": 3, "clipped": True})["error"]["message"])
                    self.assertIn("Background", client.call("update_layer", {"document_id": 1, "layer_id": bg_id, "visible": False})["error"]["message"])

                    # (e) select(mode='layer_pixels', feather=5) skips feather when selection is empty
                    host.send({"cmd": "set_state", "opts": {"scene": "guard_scene", "emptyLayerPixels": True}})
                    r_sel = client.call("select", {"document_id": 1, "mode": "layer_pixels", "layer_id": 2, "feather": 5})
                    self.assertTrue(r_sel["success"])
                    self.assertFalse(r_sel["has_selection"])
                    ops = host.send({"cmd": "get_metrics"})["opsLog"]
                    self.assertFalse(any(op[0] == "feather" for op in ops))

                    # child deletion inside sole group succeeds
                    r_child_del = client.call("delete_layer", {"document_id": 1, "layer_id": 2}, timeout=3.0)
                    self.assertTrue(r_child_del["success"])
                    self.assertEqual(r_child_del["deleted"]["id"], 2)

    def test_f3_2_t2_com_default_unchanged_when_ps_uxp_enabled_not_one(self) -> None:
        async def _run() -> None:
            for val in ("0", "true", ""):
                async with ps_com_mcp_session(env={"PS_UXP_ENABLED": val}, timeout=30.0) as (handle, controller):
                    tools = set(await handle.list_tools())
                    self.assertEqual({t for t in tools if t.startswith("photoshop_uxp_")}, set())
                    res = await handle.call_tool_json("photoshop_get_session_info")
                    self.assertTrue(res["success"])
                    self.assertGreaterEqual(len(controller.state.calls), 1)

        asyncio.run(_run())


class TestTier3_F3_UxpPairwise(unittest.TestCase):
    TIER = 3
    FEATURES = ("F3.1", "F3.2")

    def test_f3_t3_pair_full_mcp_stdio_bridge_8766_node_uxp_dom_workflow(self) -> None:
        self.assertTrue(is_port_free(UXP_PORT), f"Port {UXP_PORT} must be free before test")
        with tempfile.TemporaryDirectory(prefix="e2e_uxp_pair_") as tmpdir:
            export_path = str(Path(tmpdir) / "workflow_out.jpg")
            with BackupRuntime("photoshop"):
                PS_RUNTIME_TOKEN.unlink(missing_ok=True)
                PS_LEGACY_TOKEN.unlink(missing_ok=True)
                with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", str(UXP_PORT)]):
                    token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
                    with _NodeUxpHostHarness(UXP_PORT) as host:
                        host.connect(token)
                        host.wait_bridge_connected(token)

                        async def _run() -> None:
                            async with mcp_session(
                                PS_SERVER,
                                env={"PS_UXP_ENABLED": "1", "PS_UXP_TOKEN": None},
                                use_uv=True,
                                timeout=60.0,
                            ) as handle:
                                st = await handle.call_tool_json("photoshop_uxp_status")
                                self.assertTrue(st["plugin_connected"])

                                sess = await handle.call_tool_json("photoshop_get_session_info")
                                self.assertTrue(sess["is_running"])

                                created = await handle.call_tool_json(
                                    "photoshop_uxp_create_document",
                                    {"width": 800, "height": 600, "name": "PairDoc"},
                                )
                                doc_id = created["document"]["id"]

                                txt = await handle.call_tool_json(
                                    "photoshop_uxp_create_text_layer",
                                    {"document_id": doc_id, "text": "Pairwise", "size": 30},
                                )
                                txt_id = txt["layer"]["id"]

                                upd = await handle.call_tool_json(
                                    "photoshop_uxp_update_layer",
                                    {"document_id": doc_id, "layer_id": txt_id, "blend_mode": "color", "opacity": 80},
                                )
                                self.assertTrue(upd["success"])

                                doc_info = await handle.call_tool_json("photoshop_get_active_document_info")
                                tlayer = next(l for l in doc_info["layers"] if l["id"] == txt_id)
                                self.assertEqual(tlayer["blend_mode"], "colorblend")
                                self.assertEqual(tlayer["text"], "Pairwise")
                                self.assertIn("has_mask", tlayer)

                                sel = await handle.call_tool_json(
                                    "photoshop_uxp_select",
                                    {"document_id": doc_id, "mode": "rect", "x": 10, "y": 10, "width": 50, "height": 40},
                                )
                                self.assertTrue(sel["has_selection"])
                                sel_info = await handle.call_tool_json("photoshop_get_selection_info")
                                self.assertTrue(sel_info["has_selection"])

                                exp = await handle.call_tool_json(
                                    "photoshop_uxp_export_image",
                                    {"document_id": doc_id, "file_path": export_path, "format": "jpg"},
                                )
                                self.assertTrue(exp["verified"])
                                self.assertGreater(exp["file_size_bytes"], 0)
                                self.assertTrue(Path(export_path).is_file())

                                und = await handle.call_tool_json("photoshop_uxp_undo", {"document_id": doc_id, "steps": 1})
                                self.assertTrue(und["success"])

                                cls = await handle.call_tool_json(
                                    "photoshop_uxp_close_document", {"document_id": doc_id, "save": False}
                                )
                                self.assertTrue(cls["closed"])

                        asyncio.run(_run())

    def test_f3_t3_pair_bridge_restart_pending_receipt_and_clear_unknown_with_node_client(self) -> None:
        port = find_free_port()
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            PS_STATE_FILE.unlink(missing_ok=True)
            proc1 = start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", str(port)])
            proc1.start()
            token = PS_RUNTIME_TOKEN.read_text(encoding="utf-8").strip()
            nw = NodeWorker("photoshop", port, token, poll_ms=40, rules={"create_text_layer": {"delayMs": 350}})
            nw.start()
            try:
                nw.wait_connected()
                client = _make_uxp_client(port)
                timed_out = client.call("create_text_layer", {"text": "NoReplay"}, timeout=0.1)
                self.assertFalse(timed_out["success"])
                self.assertEqual(timed_out["error"]["code"], "timeout")
                self.assertIs(timed_out["outcome_unknown"], True)
                job_id = timed_out["job_id"]

                # Stop bridge before Node finishes delayMs=350; verify state journal recorded pending job
                proc1.stop()
                journal = json.loads(PS_STATE_FILE.read_text(encoding="utf-8"))
                self.assertEqual(journal["app"], "photoshop")
                self.assertIsNotNone(journal["pending"])
                self.assertEqual(journal["pending"]["id"], job_id)

                # Restart bridge; Node client delivers retained receipt automatically without replaying create_text_layer
                with start_bridge_subprocess("photoshop", kind="photoshop_uxp", extra_args=["--port", str(port)]):
                    deadline = time.monotonic() + 5.0
                    cleared_by_receipt = False
                    while time.monotonic() < deadline:
                        _, _, health = BridgeHttpClient(port, token=token).health()
                        if health.get("outcome_unknown") is False and health.get("last_result", {}).get("job_id") == job_id:
                            cleared_by_receipt = True
                            break
                        time.sleep(0.05)
                    self.assertTrue(cleared_by_receipt, "Retained receipt from Node client should clear wedged journal")

                    # Subsequent call succeeds and create_text_layer was dispatched strictly once
                    ok = client.call("session_info", {}, timeout=2.0)
                    self.assertTrue(ok["success"])
                    text_dispatches = [
                        e for e in nw.events if e.get("event") == "dispatched" and e.get("operation") == "create_text_layer"
                    ]
                    self.assertEqual(len(text_dispatches), 1)
            finally:
                nw.stop()
                proc1.stop()

    def test_f3_t3_pair_401_token_rotation_stops_node_client_and_recovers_on_reconnect(self) -> None:
        port = find_free_port()
        tok_a = "tokenA_" + ("A" * 33)
        tok_b = "tokenB_" + ("B" * 33)
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.unlink(missing_ok=True)
            proc_a = start_bridge_subprocess(
                "photoshop",
                kind="photoshop_uxp",
                extra_args=["--port", str(port)],
                env={"PS_UXP_TOKEN": tok_a},
            )
            proc_a.start()
            with _NodeUxpHostHarness(port) as host:
                try:
                    host.connect(tok_a)
                    host.wait_bridge_connected(tok_a)
                finally:
                    proc_a.stop()

                with start_bridge_subprocess(
                    "photoshop",
                    kind="photoshop_uxp",
                    extra_args=["--port", str(port)],
                    env={"PS_UXP_TOKEN": tok_b},
                ):
                    ui_disc = host.wait_ui_disconnected(timeout=5.0)
                    self.assertFalse(ui_disc["running"])
                    self.assertFalse(ui_disc["connectDisabled"])
                    self.assertFalse(ui_disc["tokenDisabled"])

                    host.connect(tok_b)
                    host.wait_bridge_connected(tok_b)
                    st, _, ok = BridgeHttpClient(port, token=tok_b).post_call("session_info", {}, timeout=2.0)
                    self.assertEqual(st, 200)
                    self.assertTrue(ok["success"])

    def test_f3_t3_pair_legacy_bridge_token_file_stdio_plus_node_worker(self) -> None:
        self.assertTrue(is_port_free(UXP_PORT), f"Port {UXP_PORT} must be free before test")
        legacy_secret = "legacy_stdio_secret_" + ("S" * 24)
        with BackupRuntime("photoshop"):
            PS_RUNTIME_TOKEN.unlink(missing_ok=True)
            PS_LEGACY_TOKEN.write_text(legacy_secret, encoding="utf-8")
            with start_bridge_subprocess(
                "photoshop",
                kind="photoshop_uxp",
                extra_args=["--port", str(UXP_PORT)],
                env={"PS_UXP_TOKEN": None},
            ):
                with NodeWorker("photoshop", UXP_PORT, legacy_secret, poll_ms=35) as nw:
                    nw.wait_connected()

                    async def _run() -> tuple[dict[str, Any], dict[str, Any]]:
                        async with mcp_session(
                            PS_SERVER,
                            env={"PS_UXP_ENABLED": "1", "PS_UXP_TOKEN": None},
                            use_uv=True,
                            timeout=60.0,
                        ) as handle:
                            st = await handle.call_tool_json("photoshop_uxp_status")
                            sess = await handle.call_tool_json("photoshop_get_session_info")
                            return st, sess

                    st, sess = asyncio.run(_run())
                    self.assertTrue(
                        st.get("plugin_connected"),
                        f"Unexpected status: {st} (runtime_exists={PS_RUNTIME_TOKEN.exists()}, legacy_exists={PS_LEGACY_TOKEN.exists()})",
                    )
                    self.assertTrue(sess.get("success"), f"Unexpected session: {sess}")
                    self.assertFalse(PS_RUNTIME_TOKEN.exists())


if __name__ == "__main__":
    unittest.main()
