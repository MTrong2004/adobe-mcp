"""Opaque-box E2E tests for aftereffects/ (Features F4.1, F4.2, F4.3; Tiers 1, 2, 3)."""
from __future__ import annotations

from contextlib import contextmanager
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.e2e.helpers.bridge_harness import (  # noqa: E402
    BackupRuntime,
    BridgeHttpClient,
    BridgeProcess,
    MockPanelWorker,
    find_free_port,
    is_port_free,
    start_bridge_subprocess,
)
from tests.e2e.helpers.mcp_stdio import mcp_session, run_mcp_session  # noqa: E402
from tests.e2e.helpers.node_worker import run_node_bridge_e2e  # noqa: E402

AE_SERVER = ROOT / "aftereffects" / "server.py"
AE_PORT = 8767


def _read_ae_token() -> str:
    return (ROOT / ".runtime" / "aftereffects-token.txt").read_text(encoding="utf-8").strip()


@contextmanager
def _ae_bridge_ctx(*, kind: str = "aftereffects", port: int | None = AE_PORT):
    """Start real bridge (core.bridge or aftereffects.bridge) inside BackupRuntime."""
    if port is not None:
        assert is_port_free(port), f"Port {port} is already in use before test start"
    with BackupRuntime("aftereffects"):
        if kind == "core":
            proc = start_bridge_subprocess("aftereffects", port=port)
        elif kind == "aftereffects":
            cmd = [sys.executable, "-u", "-m", "aftereffects.bridge"]
            if port is not None:
                cmd.extend(["--port", str(port)])
            proc = BridgeProcess(cmd, cwd=ROOT)
        else:
            raise ValueError(f"Unknown bridge kind: {kind!r}")
        with proc:
            yield proc, _read_ae_token()


def _run_node_inline(script_js: str, cfg: dict | None = None, *, timeout: float = 30.0) -> dict:
    """Execute a short-lived opaque-box Node script using temp .cjs file and return parsed JSON."""
    node_exe = shutil.which("node")
    if not node_exe:
        raise FileNotFoundError("node executable not found on PATH")
    with tempfile.TemporaryDirectory(prefix="ae_e2e_node_") as tmp:
        js_path = Path(tmp) / "runner.cjs"
        js_path.write_text(script_js, encoding="utf-8")
        args = [node_exe, str(js_path)]
        if cfg is not None:
            args.append(json.dumps(cfg))
        proc = subprocess.run(
            args,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"Node inline script failed (rc={proc.returncode})\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        if not lines:
            raise AssertionError(f"Node inline script produced no stdout; stderr:\n{proc.stderr}")
        return json.loads(lines[-1])


# ---------------------------------------------------------------------------
# In-file Node CEP + node:vm JSX worker (_AeCepVmWorker)
# ---------------------------------------------------------------------------

_AE_CEP_VM_WORKER_JS = r"""
'use strict';
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const vm = require('node:vm');
const { pathToFileURL } = require('node:url');
const readline = require('node:readline');

const cfg = JSON.parse(process.argv[2]);
const ROOT = cfg.root;
const PORT = cfg.port;
const TOKEN = cfg.token;
const POLL_MS = cfg.pollMs || 35;
const OPTS = cfg.options || {};

const { createClient, createHost } = require(path.join(ROOT, 'aftereffects', 'cep', 'client.js'));

function httpTransport(route, token, body) {
  return new Promise((resolve, reject) => {
    const payload = body === undefined ? null : Buffer.from(JSON.stringify(body), 'utf8');
    const headers = {
      Authorization: 'Bearer ' + token,
      Host: '127.0.0.1:' + PORT,
      Origin: 'file://',
    };
    if (payload !== null) {
      headers['Content-Type'] = 'application/json';
      headers['Content-Length'] = String(payload.length);
    }
    const req = http.request(
      {
        hostname: '127.0.0.1',
        port: PORT,
        path: route,
        method: payload === null ? 'GET' : 'POST',
        headers,
        timeout: 5000,
      },
      (res) => {
        const chunks = [];
        res.on('data', (c) => chunks.push(c));
        res.on('end', () => {
          const text = Buffer.concat(chunks).toString('utf8');
          if (res.statusCode < 200 || res.statusCode >= 300) {
            const err = new Error('Bridge HTTP error ' + res.statusCode);
            err.status = res.statusCode;
            reject(err);
            return;
          }
          try {
            resolve(JSON.parse(text));
          } catch (e) {
            reject(new Error('Invalid bridge JSON'));
          }
        });
      }
    );
    req.on('error', () => reject(new Error('Bridge unavailable')));
    req.on('timeout', () => { req.destroy(); reject(new Error('Bridge unavailable')); });
    if (payload !== null) req.write(payload);
    req.end();
  });
}

function buildAeVmHost(options) {
  const winMode = options.winMode !== false;
  const events = [];
  const commands = [];
  const old = {
    render: true,
    numOutputModules: 1,
    templates: ['Best Settings', 'DV Settings'],
    outputModule: () => ({ templates: ['Lossless', 'H.264', 'Sequence'] }),
  };
  const old2 = { render: false };

  function formatFsName(p) {
    if (options.windowsFsName) return String(p).replace(/\//g, '\\');
    return String(p);
  }

  function File(rawName) {
    const raw = String(rawName);
    this.fsName = formatFsName(raw);
    const segments = raw.split(/[\\/]/);
    this.name = segments[segments.length - 1];
    const parentRaw = segments.slice(0, -1).join(path.sep) || '/';
    this.parent = {
      get exists() {
        try { return fs.existsSync(parentRaw) && fs.statSync(parentRaw).isDirectory(); }
        catch (_) { return false; }
      },
    };
    this.remove = () => {
      try {
        if (fs.existsSync(raw)) { fs.unlinkSync(raw); return true; }
        return false;
      } catch (_) {
        return false;
      }
    };
    Object.defineProperty(this, 'exists', {
      get: () => {
        try { return fs.existsSync(raw); } catch (_) { return false; }
      },
    });
    Object.defineProperty(this, 'length', {
      get: () => {
        try { return fs.existsSync(raw) ? fs.statSync(raw).size : 0; } catch (_) { return 0; }
      },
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
  const BlendingMode = {
    NORMAL: 5212, DISSOLVE: 5213, DARKEN: 5214, MULTIPLY: 5216, COLOR_BURN: 5217,
    CLASSIC_COLOR_BURN: 5218, LINEAR_BURN: 5219, DARKER_COLOR: 5247, ADD: 5220,
    LIGHTEN: 5221, SCREEN: 5223, COLOR_DODGE: 5224, CLASSIC_COLOR_DODGE: 5225,
    LINEAR_DODGE: 5226, LIGHTER_COLOR: 5248, OVERLAY: 5227, SOFT_LIGHT: 5228,
    HARD_LIGHT: 5229, LINEAR_LIGHT: 5230, VIVID_LIGHT: 5231, PIN_LIGHT: 5232,
    HARD_MIX: 5233, DIFFERENCE: 5234, CLASSIC_DIFFERENCE: 5235, EXCLUSION: 5236,
    SUBTRACT: 5249, DIVIDE: 5250, HUE: 5237, SATURATION: 5238, COLOR: 5239,
    LUMINOSITY: 5240, STENCIL_ALPHA: 5241, STENCIL_LUMA: 5242, SILHOUETTE_ALPHA: 5243,
    SILHOUETTE_LUMA: 5244, ALPHA_ADD: 5245, LUMINESCENT_PREMUL: 5246,
  };

  function makeProp(name, initialValue, pvt, extra = {}) {
    let exprVal = '';
    const prop = {
      name,
      propertyType: PropertyType.PROPERTY,
      propertyValueType: pvt,
      value: initialValue,
      numKeys: 0,
      keys: [],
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
    Object.defineProperty(prop, 'expression', {
      get() { return exprVal; },
      set(v) {
        exprVal = String(v);
        if (options.rejectBadExpression && exprVal.includes('SYNTAX_ERR')) {
          prop.expressionError = 'Syntax error at line 1';
        } else {
          prop.expressionError = '';
        }
      },
    });
    return prop;
  }

  function makeLayer(layerList, reindex, index, name, ctor = AVLayer, opts = {}) {
    const layer = new ctor();
    const posVal = opts.pos3 ? [100, 200, 0] : [100, 200];
    const scaleVal = opts.pos3 ? [100, 100, 100] : [100, 100];
    const props = {
      'ADBE Anchor Point': makeProp('Anchor Point', [0, 0], PropertyValueType.TwoD_SPATIAL),
      'ADBE Position': makeProp('Position', posVal, opts.pos3 ? PropertyValueType.ThreeD_SPATIAL : PropertyValueType.TwoD_SPATIAL, opts.posExtra || {}),
      'ADBE Scale': makeProp('Scale', scaleVal, opts.pos3 ? PropertyValueType.ThreeD : PropertyValueType.TwoD),
      'ADBE Rotate Z': makeProp('Rotation', 0, PropertyValueType.OneD, opts.rotExtra || {}),
      'ADBE Opacity': makeProp('Opacity', 100, PropertyValueType.OneD, opts.opacityExtra || {}),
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
    let textDocProp = null;
    if (ctor === TextLayer) {
      const docObj = {
        text: opts.text || '',
        font: 'ArialMT',
        fontSize: 48,
        applyFill: opts.applyFill !== false,
        justification: ParagraphJustification.LEFT_JUSTIFY,
      };
      if (opts.throwOnFillColorGetter) {
        Object.defineProperty(docObj, 'fillColor', {
          get() { throw new Error('fillColor unavailable when applyFill is false'); },
          set() {},
        });
      } else {
        docObj.fillColor = [1, 1, 1];
      }
      textDocProp = {
        propertyType: PropertyType.PROPERTY,
        value: docObj,
        setValue(d) { this.value = d; },
      };
    }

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
      outPoint: opts.outPoint || 5,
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
        reindex();
      },
      moveAfter(target) {
        const fromIdx = layerList.indexOf(layer);
        layerList.splice(fromIdx, 1);
        const toIdx = layerList.indexOf(target);
        layerList.splice(toIdx + 1, 0, layer);
        reindex();
      },
      remove() {
        const idx = layerList.indexOf(layer);
        if (idx !== -1) layerList.splice(idx, 1);
        reindex();
      },
    });
    return layer;
  }

  function makeComp(id, name, w = 1920, h = 1080, pa = 1, dur = 5, fps = 25) {
    const layerList = [];
    function reindex() {
      for (let i = 0; i < layerList.length; i++) layerList[i].index = i + 1;
    }
    const c = new CompItem();
    Object.assign(c, {
      id,
      name,
      width: w,
      height: h,
      pixelAspect: pa,
      duration: dur,
      frameRate: fps,
      workAreaStart: 0,
      workAreaDuration: dur,
      bgColor: [0, 0, 0],
      layer: (idx) => layerList[idx - 1],
      _layerList: layerList,
      _reindex: reindex,
      layers: {
        add(source) {
          const l = makeLayer(layerList, reindex, layerList.length + 1, source.name || 'Layer', AVLayer, { source, outPoint: dur });
          layerList.push(l);
          return l;
        },
        addText(content) {
          const l = makeLayer(layerList, reindex, layerList.length + 1, content.slice(0, 20) || 'Text', TextLayer, { text: content, pos3: true, outPoint: dur });
          layerList.push(l);
          return l;
        },
        addBoxText(size, content) {
          const l = makeLayer(layerList, reindex, layerList.length + 1, content.slice(0, 20) || 'BoxText', TextLayer, { text: content, pos3: true, outPoint: dur });
          l._boxSize = size;
          layerList.push(l);
          return l;
        },
        addSolid(color, sname, sw, sh, spa, sdur) {
          const src = { id: 500 + layerList.length + extraItems.length, name: sname };
          const l = makeLayer(layerList, reindex, layerList.length + 1, sname, AVLayer, { source: src, outPoint: sdur || dur });
          l._solid = { color, w: sw, h: sh, pa: spa, dur: sdur };
          layerList.push(l);
          return l;
        },
      },
    });
    if (!options.missingSaveFrameToPng) {
      c.saveFrameToPng = (time, file) => {
        events.push(['saveFrameToPng', time, file.fsName]);
        if (options.writeEmptyPng) {
          fs.writeFileSync(file.fsName, Buffer.alloc(0));
        } else if (!options.failExportPng) {
          fs.writeFileSync(file.fsName, Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), Buffer.from('E2EPNGDATA')]));
        }
      };
    }
    Object.defineProperty(c, 'numLayers', { get: () => layerList.length });
    return c;
  }

  const extraItems = [];
  const comp = makeComp(7, 'MainComp', 1920, 1080, 1, 5, 25);
  const baseOpts = options.baseLayerOpts || {};
  const baseLayer = makeLayer(comp._layerList, comp._reindex, 1, 'BaseLayer', AVLayer, { source: { id: 9 }, outPoint: 5, ...baseOpts });
  comp._layerList.push(baseLayer);
  if (options.includeStrokeOnlyText) {
    const stLayer = makeLayer(comp._layerList, comp._reindex, 2, 'StrokeOnlyText', TextLayer, {
      text: 'Outline',
      pos3: true,
      applyFill: false,
      throwOnFillColorGetter: true,
    });
    comp._layerList.push(stLayer);
  }
  if (options.includeCameraLayer) {
    const camLayer = makeLayer(comp._layerList, comp._reindex, comp._layerList.length + 1, 'Cam1', CameraLayer, {});
    comp._layerList.push(camLayer);
  }
  if (options.extraLayerCount) {
    for (let k = 0; k < options.extraLayerCount; k++) {
      comp._layerList.push(makeLayer(comp._layerList, comp._reindex, comp._layerList.length + 1, 'L' + k, AVLayer, {}));
    }
  }
  if (!options.emptyProject) {
    extraItems.push(comp);
  }

  let nextItemId = 100;
  const queue = {
    numItems: options.emptyQueue ? 0 : 2,
    rendering: !!options.queueRendering,
    item: (i) => [old, old2][i - 1],
    items: {
      add() {
        const om = {
          templates: ['Lossless', 'H.264', 'Sequence', 'Audio'],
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
            if (options.omitFormatSetting) return { Quality: 'Best' };
            return { [this.formatKey]: this.format };
          },
        };
        if (options.omRewriteName) {
          let storedFile;
          Object.defineProperty(om, 'file', {
            get: () => storedFile,
            set: (f) => { storedFile = new File(String(f.fsName).replace(/\.mov$/i, '_[####].mov')); },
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
      events.push('render');
      if (options.throwRender) throw new Error('render failed');
      const f = queue.current.outputModule().file;
      if (!options.missingRenderOutput) {
        fs.writeFileSync(f.fsName, Buffer.from('MOV_RENDER_BYTES_E2E'));
      }
      queue.current.status = options.renderStatus || 2;
    },
  };

  let projectFile = null;
  const app = {
    version: '25.0',
    beginUndoGroup() { events.push('begin'); },
    endUndoGroup() {
      events.push('end');
      if (options.throwEndUndoGroup) throw new Error('endUndoGroup failure');
    },
    findMenuCommandId(name) {
      if (options.zeroMenuCommandId) return 0;
      return name === 'Redo' ? 2035 : 16;
    },
    executeCommand(id) {
      commands.push(id);
      if (options.throwUndo) throw new Error('undo failed');
    },
    project: {
      get numItems() { return options.overrideNumItems !== undefined ? options.overrideNumItems : extraItems.length; },
      item: (i) => options.overrideNumItems !== undefined ? comp : extraItems[i - 1],
      renderQueue: queue,
      get file() { return projectFile; },
      save(f) {
        fs.writeFileSync(f.fsName, Buffer.from('AEP_PROJECT_BYTES'));
        projectFile = new File(f.fsName);
      },
      importFile(impOpts) {
        const fi = new FootageItem();
        fi.id = nextItemId++;
        fi.name = path.basename(impOpts.file.fsName);
        fi.file = impOpts.file;
        extraItems.push(fi);
        return fi;
      },
      items: {
        addComp(name, w, h, pa, d, fps) {
          const nc = makeComp(nextItemId++, name, w, h, pa, d, fps);
          extraItems.push(nc);
          return nc;
        },
      },
    },
  };

  const vmCtx = vm.createContext({
    app,
    $: {
      os: winMode ? 'Windows 10/64' : 'Macintosh OS X',
      evalFile(fileObj) {
        const code = fs.readFileSync(fileObj.fsName, 'utf8');
        vm.runInContext(code, vmCtx, { filename: fileObj.fsName });
      },
      sleep() {},
    },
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

  if (options.throwPostTouchOnCreateComp) {
    const origAddComp = app.project.items.addComp;
    app.project.items.addComp = function () { throw new Error('Simulated crash after touch'); };
  }

  return { vmCtx, events, commands, app, comp, queue, old, old2 };
}

(async function main() {
  const vmHost = buildAeVmHost(OPTS);
  const cepExtUrl = pathToFileURL(path.join(ROOT, 'aftereffects', 'cep')).href;
  const cep = {
    getSystemPath() { return cepExtUrl; },
    evalScript(script, cb) {
      try {
        const res = vm.runInContext(script, vmHost.vmCtx);
        cb(String(res));
      } catch (err) {
        cb('EvalScript error.');
      }
    },
  };
  const host = createHost(cep);
  await host.load();

  let stopping = false;
  const client = createClient({
    transport: httpTransport,
    schedule: (fn, delay) => setTimeout(fn, Math.min(delay, POLL_MS)),
    cancel: clearTimeout,
    dispatch: async (job) => {
      const res = await host.dispatch(job);
      process.stdout.write(JSON.stringify({
        event: 'dispatched',
        id: job.id,
        operation: job.operation,
        success: !!res.success,
        events: vmHost.events.slice(),
        commands: vmHost.commands.slice(),
      }) + '\n');
      return res;
    },
  });

  const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
  rl.on('line', (line) => {
    try {
      const msg = JSON.parse(line);
      if (msg.cmd === 'stop') {
        stopping = true;
        client.disconnect();
        rl.close();
        process.exit(0);
      } else if (msg.cmd === 'snapshot') {
        process.stdout.write(JSON.stringify({
          event: 'snapshot',
          events: vmHost.events,
          commands: vmHost.commands,
          oldRender: vmHost.old.render,
          old2Render: vmHost.old2.render,
        }) + '\n');
      }
    } catch (_) {}
  });

  const ok = await client.connect(TOKEN);
  if (!ok) {
    process.stderr.write('Failed to connect client\n');
    process.exit(2);
  }
  process.stdout.write(JSON.stringify({ event: 'ready' }) + '\n');
})().catch((err) => {
  process.stderr.write(String(err && err.stack ? err.stack : err) + '\n');
  process.exit(1);
});
"""


class _AeCepVmWorker:
    """In-file opaque-box Node worker running real client.js + node:vm JSX host over real HTTP."""

    def __init__(self, port: int, token: str, *, poll_ms: int = 35, options: dict | None = None, startup_timeout: float = 10.0) -> None:
        self.port = port
        self.token = token
        self.poll_ms = poll_ms
        self.options = dict(options or {})
        self.startup_timeout = startup_timeout
        self._tmpdir: tempfile.TemporaryDirectory | None = None
        self.proc: subprocess.Popen[str] | None = None
        self.events: list[dict] = []
        self._stderr_lines: list[str] = []
        self._cond = threading.Condition()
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
                    self.events.append(ev)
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
                    self._cond.notify_all()
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    @property
    def stderr_text(self) -> str:
        with self._cond:
            return "".join(self._stderr_lines)

    def start(self) -> "_AeCepVmWorker":
        node_exe = shutil.which("node")
        if not node_exe:
            raise FileNotFoundError("node executable not found on PATH")
        self._tmpdir = tempfile.TemporaryDirectory(prefix="ae_cep_vm_")
        worker_js = Path(self._tmpdir.name) / "ae_vm_worker.cjs"
        worker_js.write_text(_AE_CEP_VM_WORKER_JS, encoding="utf-8")
        cfg = {
            "root": str(ROOT),
            "port": self.port,
            "token": self.token,
            "pollMs": self.poll_ms,
            "options": self.options,
        }
        self.proc = subprocess.Popen(
            [node_exe, str(worker_js), json.dumps(cfg)],
            cwd=str(ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        t_out = threading.Thread(target=self._read_stdout, args=(self.proc.stdout,), daemon=True)
        t_err = threading.Thread(target=self._read_stderr, args=(self.proc.stderr,), daemon=True)
        self._threads = [t_out, t_err]
        t_out.start()
        t_err.start()

        try:
            deadline = time.monotonic() + self.startup_timeout
            with self._cond:
                while not any(e.get("event") == "ready" for e in self.events):
                    if self.proc.poll() is not None:
                        raise RuntimeError(
                            f"_AeCepVmWorker exited early (rc={self.proc.returncode}): events={self.events}, stderr={self.stderr_text}"
                        )
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise TimeoutError(f"_AeCepVmWorker timed out: events={self.events}, stderr={self.stderr_text}")
                    self._cond.wait(rem)
            client = BridgeHttpClient(self.port, token=self.token, timeout=2.0)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                st, _, body = client.health()
                if st == 200 and isinstance(body, dict) and body.get("plugin_connected"):
                    return self
                time.sleep(0.03)
            raise TimeoutError("_AeCepVmWorker failed to establish plugin_connected=True")
        except BaseException:
            self.stop()
            raise

    def dispatched(self) -> list[dict]:
        with self._cond:
            return [e for e in self.events if e.get("event") == "dispatched"]

    def snapshot(self, timeout: float = 3.0) -> dict:
        if self.proc is None or self.proc.stdin is None:
            raise RuntimeError("Worker not running")
        with self._cond:
            before = sum(1 for e in self.events if e.get("event") == "snapshot")
        self.proc.stdin.write('{"cmd":"snapshot"}\n')
        self.proc.stdin.flush()
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                snaps = [e for e in self.events if e.get("event") == "snapshot"]
                if len(snaps) > before:
                    return snaps[-1]
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("Timed out waiting for snapshot")
                self._cond.wait(rem)

    def stop(self) -> None:
        try:
            if self.proc is not None and self.proc.poll() is None:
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
        finally:
            if self._tmpdir is not None:
                self._tmpdir.cleanup()
                self._tmpdir = None

    def __enter__(self) -> "_AeCepVmWorker":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


# ===========================================================================
# F4.1 — AE R1 Bug Fixes & Core R1 Operations (6 Tier 1 + 6 Tier 2)
# ===========================================================================


class TestTier1_F4_1_AeR1Fixes(unittest.TestCase):
    TIER = 1
    FEATURES = ("F4.1",)

    def test_f4_1_t1_r1_session_and_project_info_end_to_end(self) -> None:
        """Verify uv run --script aftereffects/server.py + core.bridge + CEP VM for session/project_info."""
        with _ae_bridge_ctx(kind="core", port=AE_PORT) as (proc, token):
            with _AeCepVmWorker(proc.port, token):
                async def _run(h):
                    health = await h.call_tool_json("aftereffects_health")
                    self.assertTrue(health["success"])
                    self.assertTrue(health["plugin_connected"])
                    sess = await h.call_tool_json("aftereffects_session_info")
                    self.assertTrue(sess["success"])
                    self.assertEqual(sess["data"]["application"], "After Effects")
                    self.assertTrue(sess["data"]["project_open"])
                    proj = await h.call_tool_json("aftereffects_project_info")
                    self.assertTrue(proj["success"])
                    self.assertEqual(proj["data"]["num_items"], 1)
                    self.assertEqual(proj["data"]["items"][0]["id"], 7)
                    return proj

                proj = run_mcp_session(AE_SERVER, _run, use_uv=True, timeout=90.0)
                self.assertTrue(proj["success"])

    def test_f4_1_t1_r1_comp_media_layer_transform_and_save(self) -> None:
        """Verify create_comp, import_media, add_layer, set_layer_transform, and save_project end-to-end."""
        with tempfile.TemporaryDirectory(prefix="ae_r1_proj_") as tmp:
            media = Path(tmp) / "clip.mov"
            media.write_bytes(b"FAKE_MOV_MEDIA")
            aep_path = Path(tmp) / "project.aep"
            with _ae_bridge_ctx(kind="core", port=AE_PORT) as (proc, token):
                with _AeCepVmWorker(proc.port, token) as worker:
                    async def _run(h):
                        comp = await h.call_tool_json(
                            "aftereffects_create_comp",
                            {"name": "Intro", "width": 1920, "height": 1080, "pixel_aspect": 1.0, "duration": 4.0, "frame_rate": 24.0},
                        )
                        self.assertTrue(comp["success"])
                        comp_id = comp["data"]["id"]

                        imp = await h.call_tool_json("aftereffects_import_media", {"path": str(media)})
                        self.assertTrue(imp["success"])
                        item_id = imp["data"]["id"]

                        add = await h.call_tool_json("aftereffects_add_layer", {"comp_id": comp_id, "item_id": item_id})
                        self.assertTrue(add["success"])
                        layer_idx = add["data"]["layer_index"]

                        tr = await h.call_tool_json(
                            "aftereffects_set_layer_transform",
                            {"comp_id": comp_id, "layer_index": layer_idx, "position": [640.0, 360.0], "scale": [80.0, 80.0], "rotation": 15.0, "opacity": 75.0},
                        )
                        self.assertTrue(tr["success"])
                        self.assertEqual(tr["data"]["opacity"], 75.0)

                        saved = await h.call_tool_json("aftereffects_save_project", {"path": str(aep_path)})
                        self.assertTrue(saved["success"])
                        self.assertTrue(saved["data"]["saved"])

                    run_mcp_session(AE_SERVER, _run, use_uv=False)
                    snap = worker.snapshot()
                    self.assertIn("begin", snap["events"])
                    self.assertIn("end", snap["events"])
            self.assertTrue(aep_path.is_file())
            self.assertGreater(aep_path.stat().st_size, 0)

    def test_f4_1_t1_render_comp_windows_fsname_and_localized_format(self) -> None:
        """Verify render_comp normalizes Windows fsName, validates localized Formato, and restores RQ flags."""
        with tempfile.TemporaryDirectory(prefix="ae_render_") as tmp:
            out_mp4 = (Path(tmp) / "Out.mp4").as_posix()
            with _ae_bridge_ctx(kind="core", port=AE_PORT) as (proc, token):
                with _AeCepVmWorker(
                    proc.port,
                    token,
                    options={"windowsFsName": True, "formatKey": "Formato", "defaultFormat": "H.264"},
                ) as worker:
                    async def _run(h):
                        return await h.call_tool_json(
                            "aftereffects_render_comp",
                            {"comp_id": 7, "output_path": out_mp4},
                        )

                    res = run_mcp_session(AE_SERVER, _run, use_uv=False)
                    self.assertTrue(res["success"], res)
                    self.assertTrue(res["data"]["rendered"])
                    self.assertGreater(res["data"]["bytes"], 0)
                    snap = worker.snapshot()
                    self.assertEqual(snap["oldRender"], True)
                    self.assertEqual(snap["old2Render"], False)
                    self.assertNotIn("begin", snap["events"])
                    self.assertIn("remove", snap["events"])
            self.assertTrue(Path(out_mp4).is_file())

    def test_f4_1_t1_panel_2000_plus_receipts_no_reconnect_deadlock(self) -> None:
        """Verify client.js evicts >64 receipts cleanly and handles 2050 ticks + reconnect without deadlock."""
        res = _run_node_inline(
            r"""
            'use strict';
            const assert = require('node:assert/strict');
            const path = require('node:path');
            const { createClient } = require(path.join(process.cwd(), 'aftereffects', 'cep', 'client.js'));
            (async () => {
              let idx = 0;
              let disconnects = 0;
              const client = createClient({
                dispatch: async (job) => ({ success: true, data: { id: job.id } }),
                schedule: () => 1,
                cancel: () => {},
                status: (msg, running) => { if (!running && msg && msg.includes('ngắt')) disconnects++; },
                transport: async (route) => {
                  if (route === '/health') return { success: true, protocol: 1, app: 'aftereffects' };
                  if (route === '/next') return { job: { id: 'j_' + (++idx), expires_at: Date.now() / 1000 + 60 } };
                  return { success: true };
                },
              });
              assert.equal(await client.connect('a'.repeat(40)), true);
              for (let i = 0; i < 2050; i++) await client.tick();
              const disconnectsBefore = disconnects;
              client.disconnect();
              const reconnected = await client.connect('a'.repeat(40));
              client.disconnect();
              console.log(JSON.stringify({ idx, disconnects: disconnectsBefore, reconnected }));
            })();
            """
        )
        self.assertEqual(res["idx"], 2050)
        self.assertEqual(res["disconnects"], 0)
        self.assertTrue(res["reconnected"])

    def test_f4_1_t1_main_js_token_preserved_on_fail_cleared_on_success(self) -> None:
        """Verify main.js preserves token.value when bridge connect fails and clears it when connect succeeds."""
        with _ae_bridge_ctx(kind="core", port=0) as (proc, token):
            res = _run_node_inline(
                r"""
                'use strict';
                const assert = require('node:assert/strict');
                const fs = require('node:fs');
                const http = require('node:http');
                const path = require('node:path');
                const vm = require('node:vm');
                const cfg = JSON.parse(process.argv[2]);
                const { createClient, createHost, literal, request } = require(path.join(cfg.root, 'aftereffects', 'cep', 'client.js'));
                function makeMainHarness(port) {
                  const elems = {
                    status: { textContent: '' },
                    token: { value: '', disabled: false },
                    connect: { disabled: true, listeners: {}, addEventListener(e, fn) { this.listeners[e] = fn; } },
                    disconnect: { disabled: true, listeners: {}, addEventListener(e, fn) { this.listeners[e] = fn; } },
                    connection: { listeners: {}, addEventListener(e, fn) { this.listeners[e] = fn; } },
                  };
                  let lastClient = null;
                  const transport = (route, tok, body) => new Promise((resolve, reject) => {
                    const payload = body === undefined ? null : Buffer.from(JSON.stringify(body), 'utf8');
                    const headers = { Authorization: 'Bearer ' + tok, Host: '127.0.0.1:' + port, Origin: 'file://' };
                    if (payload !== null) { headers['Content-Type'] = 'application/json'; headers['Content-Length'] = String(payload.length); }
                    const req = http.request({ hostname: '127.0.0.1', port, path: route, method: payload ? 'POST' : 'GET', headers, timeout: 2000 }, (res) => {
                      const chunks = [];
                      res.on('data', (c) => chunks.push(c));
                      res.on('end', () => {
                        if (res.statusCode < 200 || res.statusCode >= 300) { const e = new Error('HTTP ' + res.statusCode); e.status = res.statusCode; reject(e); return; }
                        resolve(JSON.parse(Buffer.concat(chunks).toString('utf8')));
                      });
                    });
                    req.on('error', reject);
                    if (payload) req.write(payload);
                    req.end();
                  });
                  const wrappedPanel = {
                    createHost,
                    literal,
                    request,
                    createClient(opts) {
                      lastClient = createClient({ ...opts, transport, schedule: () => 1, cancel: () => {} });
                      return lastClient;
                    },
                  };
                  const ctx = vm.createContext({
                    document: { getElementById: (id) => elems[id] },
                    AEMCPPanel: wrappedPanel,
                    window: {
                      __adobe_cep__: {
                        getSystemPath: () => 'file:///C:/panel',
                        evalScript: (_s, cb) => cb('ready'),
                      },
                    },
                  });
                  vm.runInContext(fs.readFileSync(path.join(cfg.root, 'aftereffects', 'cep', 'main.js'), 'utf8'), ctx);
                  return { elems, getClient: () => lastClient };
                }
                (async () => {
                  const h = makeMainHarness(cfg.port);
                  async function waitFor(pred, label) {
                    const deadline = Date.now() + 2000;
                    while (!pred()) {
                      if (Date.now() > deadline) {
                        throw new Error('Timed out waiting for ' + label + ' (status=' + h.elems.status.textContent + ')');
                      }
                      await new Promise((r) => setTimeout(r, 5));
                    }
                  }
                  await waitFor(() => !h.elems.connect.disabled, 'host.load ready');
                  const badTok = 'bad_token_012345678901234567890123456789';
                  h.elems.token.value = badTok;
                  await h.elems.connection.listeners.submit({ preventDefault() {} });
                  await waitFor(
                    () => !h.elems.connect.disabled && h.elems.status.textContent.includes('Không kết nối được'),
                    'failed connect status'
                  );
                  const preservedOnFail = h.elems.token.value;
                  const connectDisabledOnFail = h.elems.connect.disabled;

                  h.elems.token.value = cfg.token;
                  await h.elems.connection.listeners.submit({ preventDefault() {} });
                  await waitFor(
                    () => !h.elems.disconnect.disabled && h.elems.token.value === '',
                    'successful connect token clear'
                  );
                  const clearedOnSuccess = h.elems.token.value;
                  const disconnectDisabledOnSuccess = h.elems.disconnect.disabled;
                  h.getClient().disconnect();
                  console.log(JSON.stringify({ preservedOnFail, badTok, connectDisabledOnFail, clearedOnSuccess, disconnectDisabledOnSuccess }));
                })();
                """,
                {"root": str(ROOT), "port": proc.port, "token": token},
            )
            self.assertEqual(res["preservedOnFail"], res["badTok"])
            self.assertFalse(res["connectDisabledOnFail"])
            self.assertEqual(res["clearedOnSuccess"], "")
            self.assertFalse(res["disconnectDisabledOnSuccess"])

    def test_f4_1_t1_evalscript_injection_escaping_and_es3_json(self) -> None:
        """Verify hostile quote/line-separator/Vietnamese comp names round-trip safely via literal() + AEMCPJSON."""
        hostile_name = '");app.quit();//\u2028\u2029"\\tieng Viet'
        lit_res = _run_node_inline(
            r"""
            'use strict';
            const path = require('node:path');
            const cfg = JSON.parse(process.argv[2]);
            const { literal } = require(path.join(cfg.root, 'aftereffects', 'cep', 'client.js'));
            console.log(JSON.stringify({ escaped: literal(cfg.name) }));
            """,
            {"root": str(ROOT), "name": hostile_name},
        )
        self.assertNotIn("\u2028", lit_res["escaped"])
        self.assertNotIn("\u2029", lit_res["escaped"])
        self.assertIn(r"\u2028", lit_res["escaped"])
        self.assertIn(r"\u2029", lit_res["escaped"])

        with _ae_bridge_ctx(kind="core", port=AE_PORT) as (proc, token):
            with _AeCepVmWorker(proc.port, token):
                async def _run(h):
                    c = await h.call_tool_json(
                        "aftereffects_create_comp",
                        {"name": hostile_name, "width": 1280, "height": 720, "pixel_aspect": 1.0, "duration": 2.0, "frame_rate": 30.0},
                    )
                    self.assertTrue(c["success"], c)
                    self.assertEqual(c["data"]["name"], hostile_name)
                    p = await h.call_tool_json("aftereffects_project_info")
                    self.assertTrue(p["success"])
                    names = [item["name"] for item in p["data"]["items"]]
                    self.assertIn(hostile_name, names)

                run_mcp_session(AE_SERVER, _run, use_uv=False)


class TestTier2_F4_1_AeR1EdgeCases(unittest.TestCase):
    TIER = 2
    FEATURES = ("F4.1",)

    def test_f4_1_t2_render_comp_rejects_sequence_audio_rewrite_and_existing(self) -> None:
        """Verify render_comp rejects existing file, .png, Sequence/WAV templates, [####] rewrite, missing Format."""
        with tempfile.TemporaryDirectory(prefix="ae_render_neg_") as tmp:
            existing_mov = Path(tmp) / "exists.mov"
            existing_mov.write_bytes(b"EXISTS")
            bad_png = Path(tmp) / "bad.png"
            seq_mov = Path(tmp) / "seq.mov"
            aud_mov = Path(tmp) / "aud.mov"

            with _ae_bridge_ctx(kind="core", port=AE_PORT) as (proc, token):
                with _AeCepVmWorker(proc.port, token, options={"windowsFsName": True}) as worker:
                    async def _run(h):
                        r_exist = await h.call_tool_json("aftereffects_render_comp", {"comp_id": 7, "output_path": str(existing_mov)})
                        self.assertFalse(r_exist["success"])
                        self.assertFalse(r_exist.get("outcome_unknown", False))

                        r_png = await h.call_tool_json("aftereffects_render_comp", {"comp_id": 7, "output_path": str(bad_png)})
                        self.assertFalse(r_png["success"])

                        r_seq = await h.call_tool_json("aftereffects_render_comp", {"comp_id": 7, "output_path": str(seq_mov), "output_module_template": "Sequence"})
                        self.assertFalse(r_seq["success"])

                        r_aud = await h.call_tool_json("aftereffects_render_comp", {"comp_id": 7, "output_path": str(aud_mov), "output_module_template": "Audio"})
                        self.assertFalse(r_aud["success"])

                    run_mcp_session(AE_SERVER, _run, use_uv=False)
                    snap = worker.snapshot()
                    self.assertTrue(snap["oldRender"])
                    self.assertFalse(snap["old2Render"])

                # Test [####] rewrite and missing Format setting
                rewrite_mov = Path(tmp) / "Clip.mov"
                with _AeCepVmWorker(proc.port, token, options={"windowsFsName": True, "omRewriteName": True}) as worker2:
                    async def _run_rewrite(h):
                        return await h.call_tool_json("aftereffects_render_comp", {"comp_id": 7, "output_path": str(rewrite_mov)})

                    r_rw = run_mcp_session(AE_SERVER, _run_rewrite, use_uv=False)
                    self.assertFalse(r_rw["success"])
                    self.assertIn("remove", worker2.snapshot()["events"])

                no_fmt_mov = Path(tmp) / "NoFmt.mov"
                with _AeCepVmWorker(proc.port, token, options={"omitFormatSetting": True}):
                    async def _run_nofmt(h):
                        return await h.call_tool_json("aftereffects_render_comp", {"comp_id": 7, "output_path": str(no_fmt_mov)})

                    r_nf = run_mcp_session(AE_SERVER, _run_nofmt, use_uv=False)
                    self.assertFalse(r_nf["success"])

    def test_f4_1_t2_save_project_overwrite_and_extension_guards(self) -> None:
        """Verify save_project rejects non-.aep, missing parent dir, existing file without overwrite=True."""
        with tempfile.TemporaryDirectory(prefix="ae_save_neg_") as tmp:
            bad_ext = Path(tmp) / "not_aep.txt"
            missing_dir = Path(tmp) / "missing_sub" / "proj.aep"
            target_aep = Path(tmp) / "existing.aep"
            target_aep.write_bytes(b"OLD_AEP")

            with _ae_bridge_ctx(kind="core", port=AE_PORT) as (proc, token):
                with _AeCepVmWorker(proc.port, token):
                    async def _run(h):
                        r_ext = await h.call_tool_json("aftereffects_save_project", {"path": str(bad_ext)})
                        self.assertFalse(r_ext["success"])
                        self.assertFalse(r_ext.get("outcome_unknown", False))

                        r_dir = await h.call_tool_json("aftereffects_save_project", {"path": str(missing_dir)})
                        self.assertFalse(r_dir["success"])

                        r_no_ov = await h.call_tool_json("aftereffects_save_project", {"path": str(target_aep), "overwrite": False})
                        self.assertFalse(r_no_ov["success"])
                        self.assertFalse(r_no_ov.get("outcome_unknown", False))
                        self.assertEqual(target_aep.read_bytes(), b"OLD_AEP")

                        r_ov = await h.call_tool_json("aftereffects_save_project", {"path": str(target_aep), "overwrite": True})
                        self.assertTrue(r_ov["success"], r_ov)
                        self.assertTrue(r_ov["data"]["saved"])

                    run_mcp_session(AE_SERVER, _run, use_uv=False)

    def test_f4_1_t2_project_info_1000_item_3000_layer_and_150k_limits(self) -> None:
        """Verify project_info rejects numItems=1001, totalLayers>3000, and >150000 serialized chars with outcome_unknown=False."""
        with _ae_bridge_ctx(kind="core", port=0) as (proc, token):
            http_cli = BridgeHttpClient(proc.port, token=token)
            for opts, expected_substr in (
                ({"overrideNumItems": 1001}, "1000 items"),
                ({"extraLayerCount": 3005}, "3000 layers"),
                ({"overrideNumItems": 600, "extraLayerCount": 3}, "exceeds limit"),
            ):
                with _AeCepVmWorker(proc.port, token, options=opts):
                    st, _, body = http_cli.post_call("project_info", {})
                    self.assertEqual(st, 200)
                    self.assertFalse(body["success"], f"Expected project_info rejection for {opts}")
                    self.assertFalse(body.get("outcome_unknown", False))
                    self.assertIn(expected_substr, body["error"]["message"], f"Unexpected error for {opts}: {body}")

    def test_f4_1_t2_set_layer_transform_pre_touch_rejections(self) -> None:
        """Verify set_layer_transform rejects invalid bounds, locked, keyframed, expression, separated, and dim mismatch pre-touch."""
        with _ae_bridge_ctx(kind="core", port=AE_PORT) as (proc, token):
            async def _bad_schema(h):
                res = await h.call_tool("aftereffects_set_layer_transform", {"comp_id": 7, "layer_index": 1, "opacity": 101.0})
                self.assertTrue(res.is_error)

            run_mcp_session(AE_SERVER, _bad_schema, use_uv=False)

            for opts, kwargs in (
                ({"baseLayerOpts": {"locked": True}}, {"opacity": 50.0}),
                ({"baseLayerOpts": {"posExtra": {"dimensionsSeparated": True}}}, {"position": [10.0, 20.0]}),
                ({}, {"position": [10.0, 20.0, 30.0]}),  # 3D vector on 2D layer
            ):
                with _AeCepVmWorker(proc.port, token, options=opts):
                    async def _run(h):
                        r = await h.call_tool_json("aftereffects_set_layer_transform", {"comp_id": 7, "layer_index": 1, **kwargs})
                        self.assertFalse(r["success"])
                        self.assertFalse(r.get("outcome_unknown", False))

                    run_mcp_session(AE_SERVER, _run, use_uv=False)

            # Empty transform args
            with _AeCepVmWorker(proc.port, token):
                async def _run_empty(h):
                    r = await h.call_tool_json("aftereffects_set_layer_transform", {"comp_id": 7, "layer_index": 1})
                    self.assertFalse(r["success"])
                    self.assertFalse(r.get("outcome_unknown", False))

                run_mcp_session(AE_SERVER, _run_empty, use_uv=False)

        # Keyframed & expression-enabled pre-touch rejection using aftereffects.bridge (to set keyframe/expr then test R1 tool)
        with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
            with _AeCepVmWorker(proc.port, token):
                async def _run_kf_expr(h):
                    kf = await h.call_tool_json(
                        "aftereffects_set_keyframe",
                        {"comp_id": 7, "layer_index": 1, "property_path": ["ADBE Transform Group", "ADBE Opacity"], "time_seconds": 0.5, "value": 40},
                    )
                    self.assertTrue(kf["success"])
                    r1 = await h.call_tool_json("aftereffects_set_layer_transform", {"comp_id": 7, "layer_index": 1, "opacity": 80.0})
                    self.assertFalse(r1["success"])
                    self.assertFalse(r1.get("outcome_unknown", False))

                    ex = await h.call_tool_json(
                        "aftereffects_set_expression",
                        {"comp_id": 7, "layer_index": 1, "property_path": ["ADBE Transform Group", "ADBE Rotate Z"], "expression": "time * 10"},
                    )
                    self.assertTrue(ex["success"])
                    r2 = await h.call_tool_json("aftereffects_set_layer_transform", {"comp_id": 7, "layer_index": 1, "rotation": 45.0})
                    self.assertFalse(r2["success"])
                    self.assertFalse(r2.get("outcome_unknown", False))

                run_mcp_session(AE_SERVER, _run_kf_expr, use_uv=False)

    def test_f4_1_t2_r1_path_and_control_char_validation_parity(self) -> None:
        """Verify MCP server rejects relative, UNC, device, ADS, reserved names, and control chars before bridge."""
        async def _run(h):
            for bad_path in (
                "relative.aep",
                r"\\server\share\proj.aep",
                "//server/share/proj.aep",
                r"\\?\C:\proj.aep",
                r"\\.\NUL",
                "C:/dir/out.aep:stream",
                "C:/CON/out.aep",
                "C:/dir/NUL.aep",
                "C:/dir/COM1.aep",
            ):
                with self.subTest(bad_path=bad_path):
                    r = await h.call_tool("aftereffects_save_project", {"path": bad_path})
                    self.assertTrue(
                        r.is_error or (isinstance(r.payload, dict) and not r.payload.get("success") and r.payload.get("error", {}).get("code") == "validation_error"),
                        f"Expected validation rejection for {bad_path}: {r}",
                    )

            for bad_name in ("bad\x00name", "bad\nname", "bad\x7fname", "   "):
                with self.subTest(bad_name=repr(bad_name)):
                    r = await h.call_tool(
                        "aftereffects_create_comp",
                        {"name": bad_name, "width": 100, "height": 100, "pixel_aspect": 1.0, "duration": 1.0, "frame_rate": 25.0},
                    )
                    self.assertTrue(
                        r.is_error or (isinstance(r.payload, dict) and not r.payload.get("success") and r.payload.get("error", {}).get("code") == "validation_error"),
                        f"Expected validation rejection for {bad_name!r}: {r}",
                    )

        run_mcp_session(AE_SERVER, _run, use_uv=False)

    def test_f4_1_t2_pending_receipt_token_guard_and_lost_ack_dedup(self) -> None:
        """Verify client.js rejects different token while pending is awaiting ACK, and same token resends without re-dispatch."""
        res = _run_node_inline(
            r"""
            'use strict';
            const assert = require('node:assert/strict');
            const path = require('node:path');
            const { createClient } = require(path.join(process.cwd(), 'aftereffects', 'cep', 'client.js'));
            (async () => {
              let calls = 0;
              let posts = 0;
              let failAck = true;
              const tok1 = '1'.repeat(40);
              const tok2 = '2'.repeat(40);
              const job = { id: 'j_dedup', operation: 'create_comp', args: {}, expires_at: Date.now() / 1000 + 60 };
              const client = createClient({
                dispatch: async () => { calls++; return { success: true, data: { id: 9 } }; },
                schedule: () => 1,
                cancel: () => {},
                transport: async (route, _tok, body) => {
                  if (route === '/health') return { success: true, protocol: 1, app: 'aftereffects' };
                  if (route === '/next') return { job };
                  posts++;
                  if (failAck) { failAck = false; throw new Error('network drop'); }
                  return { success: true };
                },
              });
              assert.equal(await client.connect(tok1), true);
              await client.tick();
              client.disconnect();
              let rejectedOtherToken = false;
              try {
                await client.connect(tok2);
              } catch (e) {
                rejectedOtherToken = true;
              }
              assert.equal(await client.connect(tok1), true);
              await client.tick();
              await client.tick();
              client.disconnect();
              console.log(JSON.stringify({ rejectedOtherToken, calls, posts }));
            })();
            """
        )
        self.assertTrue(res["rejectedOtherToken"])
        self.assertEqual(res["calls"], 1)
        self.assertEqual(res["posts"], 3)


# ===========================================================================
# F4.2 — AE R2 Daily Workflow Tools (6 Tier 1 + 6 Tier 2)
# ===========================================================================


class TestTier1_F4_2_AeR2Tools(unittest.TestCase):
    TIER = 1
    FEATURES = ("F4.2",)

    def test_f4_2_t1_allowlist_20_tools_and_r2_schema_defaults(self) -> None:
        """Verify exact 20-tool allowlist and R2 parameter defaults via real MCP list_tools()."""
        expected_tools = {
            "aftereffects_health",
            "aftereffects_session_info",
            "aftereffects_project_info",
            "aftereffects_create_comp",
            "aftereffects_import_media",
            "aftereffects_add_layer",
            "aftereffects_set_layer_transform",
            "aftereffects_save_project",
            "aftereffects_render_comp",
            "aftereffects_export_frame",
            "aftereffects_get_comp_info",
            "aftereffects_add_text_layer",
            "aftereffects_add_solid_layer",
            "aftereffects_update_layer",
            "aftereffects_delete_layer",
            "aftereffects_set_keyframe",
            "aftereffects_set_expression",
            "aftereffects_add_effect",
            "aftereffects_list_output_templates",
            "aftereffects_undo",
        }
        tools = run_mcp_session(AE_SERVER, use_uv=False)
        self.assertEqual(set(tools.keys()), expected_tools)
        self.assertEqual(len(tools), 20)

        props = {name: tool.inputSchema.get("properties", {}) for name, tool in tools.items()}
        self.assertEqual(props["aftereffects_export_frame"]["time_seconds"].get("default"), 0.0)
        self.assertEqual(props["aftereffects_export_frame"]["overwrite"].get("default"), False)
        self.assertEqual(props["aftereffects_get_comp_info"]["include_effects"].get("default"), True)
        self.assertEqual(props["aftereffects_get_comp_info"]["include_keyframes"].get("default"), False)
        self.assertEqual(props["aftereffects_delete_layer"]["force"].get("default"), False)
        self.assertEqual(props["aftereffects_set_expression"]["enabled"].get("default"), True)
        self.assertEqual(props["aftereffects_undo"]["action"].get("default"), "undo")
        self.assertEqual(props["aftereffects_undo"]["steps"].get("default"), 1)

    def test_f4_2_t1_export_frame_and_get_comp_info(self) -> None:
        """Verify export_frame writes nonempty PNG and get_comp_info inspects layers without undo group."""
        with tempfile.TemporaryDirectory(prefix="ae_r2_frame_") as tmp:
            png_path = Path(tmp) / "shot.png"
            with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
                with _AeCepVmWorker(proc.port, token, options={"windowsFsName": True}) as worker:
                    async def _run(h):
                        exp = await h.call_tool_json(
                            "aftereffects_export_frame",
                            {"comp_id": 7, "output_path": str(png_path), "time_seconds": 1.25},
                        )
                        self.assertTrue(exp["success"], exp)
                        self.assertEqual(exp["data"]["format"], "png")
                        self.assertTrue(exp["data"]["verified"])
                        self.assertGreater(exp["data"]["bytes"], 0)

                        info = await h.call_tool_json(
                            "aftereffects_get_comp_info",
                            {"comp_id": 7, "include_effects": True, "include_keyframes": True},
                        )
                        self.assertTrue(info["success"], info)
                        self.assertEqual(info["data"]["id"], 7)
                        self.assertEqual(info["data"]["num_layers"], 1)
                        self.assertEqual(info["data"]["layers"][0]["layer_type"], "av")

                    run_mcp_session(AE_SERVER, _run, use_uv=False)
                    snap = worker.snapshot()
                    self.assertNotIn("begin", snap["events"])
            self.assertTrue(png_path.is_file())
            self.assertTrue(png_path.read_bytes().startswith(b"\x89PNG"))

    def test_f4_2_t1_add_text_layer_and_add_solid_layer(self) -> None:
        """Verify add_text_layer (point & box) and add_solid_layer (default & explicit dims)."""
        with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
            with _AeCepVmWorker(proc.port, token):
                async def _run(h):
                    pt = await h.call_tool_json(
                        "aftereffects_add_text_layer",
                        {
                            "comp_id": 7,
                            "text": "Line 1\nLine 2",
                            "name": "Headline",
                            "font": "ArialMT",
                            "font_size": 72.0,
                            "color": [0.9, 0.4, 0.1],
                            "justification": "center",
                            "start_time": 0.5,
                            "duration": 3.0,
                            "position": [960.0, 540.0],
                        },
                    )
                    self.assertTrue(pt["success"], pt)
                    self.assertEqual(pt["data"]["layer_type"], "text")

                    bx = await h.call_tool_json(
                        "aftereffects_add_text_layer",
                        {"comp_id": 7, "text": "Boxed copy", "box_size": [500.0, 200.0]},
                    )
                    self.assertTrue(bx["success"], bx)

                    s_def = await h.call_tool_json(
                        "aftereffects_add_solid_layer",
                        {"comp_id": 7, "name": "BG", "color": [0.1, 0.2, 0.3]},
                    )
                    self.assertTrue(s_def["success"], s_def)
                    self.assertEqual(s_def["data"]["width"], 1920)
                    self.assertEqual(s_def["data"]["height"], 1080)

                    s_exp = await h.call_tool_json(
                        "aftereffects_add_solid_layer",
                        {"comp_id": 7, "name": "Chip", "color": [1.0, 0.0, 0.0], "width": 200, "height": 100, "pixel_aspect": 1.0, "duration": 2.0},
                    )
                    self.assertTrue(s_exp["success"], s_exp)
                    self.assertEqual(s_exp["data"]["width"], 200)

                    info = await h.call_tool_json("aftereffects_get_comp_info", {"comp_id": 7})
                    self.assertEqual(info["data"]["num_layers"], 5)
                    txt_layer = next(l for l in info["data"]["layers"] if l["name"] == "Headline")
                    self.assertEqual(txt_layer["text"]["text"], "Line 1\rLine 2")

                run_mcp_session(AE_SERVER, _run, use_uv=False)

    def test_f4_2_t1_update_layer_and_delete_layer(self) -> None:
        """Verify update_layer flags/timing/parenting/blending_mode/move/text/lock-unlock and delete_layer(force=True)."""
        with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
            with _AeCepVmWorker(proc.port, token):
                async def _run(h):
                    await h.call_tool_json("aftereffects_add_text_layer", {"comp_id": 7, "text": "Title", "name": "T1"})
                    await h.call_tool_json("aftereffects_add_solid_layer", {"comp_id": 7, "name": "S1", "color": [0.2, 0.3, 0.4]})

                    up1 = await h.call_tool_json(
                        "aftereffects_update_layer",
                        {
                            "comp_id": 7,
                            "layer_index": 2,
                            "name": "T1_Renamed",
                            "enabled": False,
                            "shy": True,
                            "solo": True,
                            "three_d": False,
                            "in_point": 0.5,
                            "out_point": 4.0,
                            "parent_index": 3,
                            "blending_mode": "multiply",
                            "text": "Updated Title",
                            "font_size": 54.0,
                            "fill_color": [0.0, 1.0, 0.5],
                            "locked": True,
                        },
                    )
                    self.assertTrue(up1["success"], up1)
                    self.assertTrue(up1["data"]["locked"])

                    # Unlock and move_before 1
                    up2 = await h.call_tool_json(
                        "aftereffects_update_layer",
                        {"comp_id": 7, "layer_index": 2, "locked": False, "move_before": 1, "parent_index": 0},
                    )
                    self.assertTrue(up2["success"], up2)
                    self.assertEqual(up2["data"]["layer_index"], 1)

                    # move_after 2 + lock, then delete_layer(force=True)
                    up3 = await h.call_tool_json(
                        "aftereffects_update_layer",
                        {"comp_id": 7, "layer_index": 1, "move_after": 2, "locked": True},
                    )
                    self.assertTrue(up3["success"], up3)
                    del_res = await h.call_tool_json(
                        "aftereffects_delete_layer",
                        {"comp_id": 7, "layer_index": 2, "force": True},
                    )
                    self.assertTrue(del_res["success"], del_res)
                    self.assertEqual(del_res["data"]["deleted_name"], "T1_Renamed")
                    self.assertEqual(del_res["data"]["remaining_layers"], 2)

                run_mcp_session(AE_SERVER, _run, use_uv=False)

    def test_f4_2_t1_set_keyframe_set_expression_and_add_effect(self) -> None:
        """Verify set_keyframe, set_expression (set + clear), and add_effect reflected in get_comp_info."""
        with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
            with _AeCepVmWorker(proc.port, token):
                async def _run(h):
                    kf1 = await h.call_tool_json(
                        "aftereffects_set_keyframe",
                        {"comp_id": 7, "layer_index": 1, "property_path": ["ADBE Transform Group", "ADBE Opacity"], "time_seconds": 0.0, "value": 0.0, "interpolation": "linear"},
                    )
                    self.assertTrue(kf1["success"], kf1)
                    kf2 = await h.call_tool_json(
                        "aftereffects_set_keyframe",
                        {"comp_id": 7, "layer_index": 1, "property_path": ["ADBE Transform Group", "ADBE Opacity"], "time_seconds": 1.5, "value": 100.0, "interpolation": "bezier"},
                    )
                    self.assertTrue(kf2["success"], kf2)
                    self.assertEqual(kf2["data"]["num_keys"], 2)

                    ex_on = await h.call_tool_json(
                        "aftereffects_set_expression",
                        {"comp_id": 7, "layer_index": 1, "property_path": ["ADBE Transform Group", "ADBE Rotate Z"], "expression": "time * 30"},
                    )
                    self.assertTrue(ex_on["success"], ex_on)
                    self.assertTrue(ex_on["data"]["expression_enabled"])

                    eff = await h.call_tool_json(
                        "aftereffects_add_effect",
                        {"comp_id": 7, "layer_index": 1, "effect_name": "Gaussian Blur", "parameters": {"Blurriness": 12.5, "Repeat Edge Pixels": True}},
                    )
                    self.assertTrue(eff["success"], eff)
                    self.assertEqual(eff["data"]["effect_index"], 1)

                    info = await h.call_tool_json("aftereffects_get_comp_info", {"comp_id": 7, "include_effects": True, "include_keyframes": True})
                    layer1 = info["data"]["layers"][0]
                    self.assertEqual(len(layer1["transform"]["opacity"]["keyframes"]), 2)
                    self.assertTrue(layer1["transform"]["rotation"]["expression_enabled"])
                    self.assertEqual(layer1["effects"][0]["name"], "Gaussian Blur")

                    ex_off = await h.call_tool_json(
                        "aftereffects_set_expression",
                        {"comp_id": 7, "layer_index": 1, "property_path": ["ADBE Transform Group", "ADBE Rotate Z"], "expression": ""},
                    )
                    self.assertTrue(ex_off["success"], ex_off)
                    self.assertFalse(ex_off["data"]["expression_enabled"])

                run_mcp_session(AE_SERVER, _run, use_uv=False)

    def test_f4_2_t1_list_output_templates_and_undo(self) -> None:
        """Verify list_output_templates (non-empty & empty queue with temp cleanup) and undo/redo."""
        with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
            # Non-empty queue
            with _AeCepVmWorker(proc.port, token) as w1:
                async def _run_nonempty(h):
                    tpl = await h.call_tool_json("aftereffects_list_output_templates")
                    self.assertTrue(tpl["success"], tpl)
                    self.assertIn("H.264", tpl["data"]["output_module_templates"])
                    self.assertIn("Best Settings", tpl["data"]["render_settings_templates"])

                    u = await h.call_tool_json("aftereffects_undo", {"action": "undo", "steps": 2})
                    self.assertTrue(u["success"], u)
                    self.assertEqual(u["data"]["steps_executed"], 2)
                    self.assertEqual(u["data"]["command_id"], 16)

                    r = await h.call_tool_json("aftereffects_undo", {"action": "redo", "steps": 1})
                    self.assertTrue(r["success"], r)
                    self.assertEqual(r["data"]["command_id"], 2035)

                run_mcp_session(AE_SERVER, _run_nonempty, use_uv=False)
                snap1 = w1.snapshot()
                self.assertEqual(snap1["commands"], [16, 16, 2035])
                self.assertNotIn("begin", snap1["events"])

            # Empty queue -> creates and removes temp RQ item
            with _AeCepVmWorker(proc.port, token, options={"emptyQueue": True}) as w2:
                async def _run_empty(h):
                    return await h.call_tool_json("aftereffects_list_output_templates")

                tpl2 = run_mcp_session(AE_SERVER, _run_empty, use_uv=False)
                self.assertTrue(tpl2["success"], tpl2)
                self.assertIn("Lossless", tpl2["data"]["output_module_templates"])
                self.assertIn("remove", w2.snapshot()["events"])


class TestTier2_F4_2_AeR2EdgeCases(unittest.TestCase):
    TIER = 2
    FEATURES = ("F4.2",)

    def test_f4_2_t2_export_frame_negative_and_pre_touch_guards(self) -> None:
        """Verify export_frame rejects .jpg, missing parent, existing file (overwrite=False), t>duration, missing saveFrameToPng, empty output."""
        with tempfile.TemporaryDirectory(prefix="ae_frame_neg_") as tmp:
            bad_jpg = Path(tmp) / "frame.jpg"
            missing_dir = Path(tmp) / "nope" / "frame.png"
            existing_png = Path(tmp) / "existing.png"
            existing_png.write_bytes(b"KEEP_ME")

            with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
                with _AeCepVmWorker(proc.port, token, options={"windowsFsName": True}):
                    async def _run(h):
                        r_jpg = await h.call_tool("aftereffects_export_frame", {"comp_id": 7, "output_path": str(bad_jpg)})
                        self.assertTrue(r_jpg.is_error)

                        r_dir = await h.call_tool_json("aftereffects_export_frame", {"comp_id": 7, "output_path": str(missing_dir)})
                        self.assertFalse(r_dir["success"])
                        self.assertFalse(r_dir.get("outcome_unknown", False))

                        r_exist = await h.call_tool_json("aftereffects_export_frame", {"comp_id": 7, "output_path": str(existing_png), "overwrite": False})
                        self.assertFalse(r_exist["success"])
                        self.assertFalse(r_exist.get("outcome_unknown", False))
                        self.assertEqual(existing_png.read_bytes(), b"KEEP_ME")

                        r_dur = await h.call_tool_json("aftereffects_export_frame", {"comp_id": 7, "output_path": str(existing_png), "time_seconds": 99.0, "overwrite": True})
                        self.assertFalse(r_dur["success"])
                        self.assertFalse(r_dur.get("outcome_unknown", False))
                        self.assertEqual(existing_png.read_bytes(), b"KEEP_ME")

                    run_mcp_session(AE_SERVER, _run, use_uv=False)

                # Missing saveFrameToPng preserves existing file even with overwrite=True!
                with _AeCepVmWorker(proc.port, token, options={"missingSaveFrameToPng": True}):
                    async def _run_no_api(h):
                        return await h.call_tool_json("aftereffects_export_frame", {"comp_id": 7, "output_path": str(existing_png), "overwrite": True})

                    r_api = run_mcp_session(AE_SERVER, _run_no_api, use_uv=False)
                    self.assertFalse(r_api["success"])
                    self.assertFalse(r_api.get("outcome_unknown", False))
                    self.assertEqual(existing_png.read_bytes(), b"KEEP_ME")

                # Empty output produced by host fails
                empty_png = Path(tmp) / "empty.png"
                with _AeCepVmWorker(proc.port, token, options={"writeEmptyPng": True}):
                    async def _run_empty(h):
                        return await h.call_tool_json("aftereffects_export_frame", {"comp_id": 7, "output_path": str(empty_png)})

                    r_emp = run_mcp_session(AE_SERVER, _run_empty, use_uv=False)
                    self.assertFalse(r_emp["success"])

    def test_f4_2_t2_add_text_and_solid_boundary_validation(self) -> None:
        """Verify Pydantic and bridge boundary validation on add_text_layer and add_solid_layer."""
        async def _check_invalid(h):
            invalid_text_cases = [
                {"comp_id": 7, "text": "Hi", "color": [1.1, 0.0, 0.0]},
                {"comp_id": 7, "text": "Hi", "color": [-0.1, 0.0, 0.0]},
                {"comp_id": 7, "text": "Hi", "color": [True, 0.0, 0.0]},
                {"comp_id": 7, "text": "Hi", "justification": "diagonal"},
                {"comp_id": 7, "text": "Hi", "font_size": 0.05},
                {"comp_id": 7, "text": "Hi", "font_size": 1297.0},
                {"comp_id": 7, "text": "Hi", "box_size": [0.5, 10.0]},
                {"comp_id": 7, "text": "   "},
                {"comp_id": 7, "text": "bad\x00text"},
            ]
            for args in invalid_text_cases:
                with self.subTest(args=args):
                    r = await h.call_tool("aftereffects_add_text_layer", args)
                    self.assertTrue(
                        r.is_error or (isinstance(r.payload, dict) and not r.payload.get("success") and r.payload.get("error", {}).get("code") == "validation_error"),
                        f"Expected validation rejection for {args}: {r}",
                    )

            for bad_dim in (3, 30001):
                with self.subTest(bad_dim=bad_dim):
                    r = await h.call_tool("aftereffects_add_solid_layer", {"comp_id": 7, "name": "S", "color": [0.0, 0.0, 0.0], "width": bad_dim})
                    self.assertTrue(
                        r.is_error or (isinstance(r.payload, dict) and not r.payload.get("success") and r.payload.get("error", {}).get("code") == "validation_error"),
                        f"Expected validation rejection for width={bad_dim}: {r}",
                    )

        run_mcp_session(AE_SERVER, _check_invalid, use_uv=False)

        # Accepted boundary values
        with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
            with _AeCepVmWorker(proc.port, token):
                async def _check_valid(h):
                    t_ok = await h.call_tool_json(
                        "aftereffects_add_text_layer",
                        {"comp_id": 7, "text": "MinMax", "font_size": 0.1, "color": [0.0, 1.0, 0.0], "box_size": [1.0, 30000.0]},
                    )
                    self.assertTrue(t_ok["success"], t_ok)
                    s_ok = await h.call_tool_json(
                        "aftereffects_add_solid_layer",
                        {"comp_id": 7, "name": "MaxSolid", "color": [1.0, 1.0, 1.0], "width": 4, "height": 30000, "pixel_aspect": 0.01, "duration": 0.001},
                    )
                    self.assertTrue(s_ok["success"], s_ok)

                run_mcp_session(AE_SERVER, _check_valid, use_uv=False)

    def test_f4_2_t2_update_layer_invariants_and_lock_guards(self) -> None:
        """Verify update_layer invariants, cycle guard, lock guard, layer-type guards, and locked delete_layer."""
        with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
            with _AeCepVmWorker(proc.port, token, options={"includeCameraLayer": True}):
                async def _run(h):
                    # Layer 1 = BaseLayer (AV), Layer 2 = Cam1 (CameraLayer)
                    await h.call_tool_json("aftereffects_add_solid_layer", {"comp_id": 7, "name": "S2", "color": [0.5, 0.5, 0.5]})

                    # Empty update
                    r_empty = await h.call_tool_json("aftereffects_update_layer", {"comp_id": 7, "layer_index": 1})
                    self.assertFalse(r_empty["success"])
                    self.assertFalse(r_empty.get("outcome_unknown", False))

                    # in_point >= out_point & shifted start_time producing newOut <= newIn
                    r_io = await h.call_tool_json("aftereffects_update_layer", {"comp_id": 7, "layer_index": 1, "in_point": 2.0, "out_point": 2.0})
                    self.assertFalse(r_io["success"])
                    r_shift = await h.call_tool_json("aftereffects_update_layer", {"comp_id": 7, "layer_index": 1, "start_time": 10.0, "out_point": 1.0})
                    self.assertFalse(r_shift["success"])

                    # move_before + move_after, self-move, self-parent
                    for args in (
                        {"move_before": 2, "move_after": 3},
                        {"move_before": 1},
                        {"parent_index": 1},
                    ):
                        r_bad = await h.call_tool_json("aftereffects_update_layer", {"comp_id": 7, "layer_index": 1, **args})
                        self.assertFalse(r_bad["success"])
                        self.assertFalse(r_bad.get("outcome_unknown", False))

                    # Circular parent: 1 -> parent 3, then 3 -> parent 1
                    self.assertTrue((await h.call_tool_json("aftereffects_update_layer", {"comp_id": 7, "layer_index": 1, "parent_index": 3}))["success"])
                    r_cyc = await h.call_tool_json("aftereffects_update_layer", {"comp_id": 7, "layer_index": 3, "parent_index": 1})
                    self.assertFalse(r_cyc["success"])

                    # Text props on AV layer & blending_mode on CameraLayer
                    r_txt_av = await h.call_tool_json("aftereffects_update_layer", {"comp_id": 7, "layer_index": 1, "text": "Nope"})
                    self.assertFalse(r_txt_av["success"])
                    r_blend_cam = await h.call_tool_json("aftereffects_update_layer", {"comp_id": 7, "layer_index": 2, "blending_mode": "multiply"})
                    self.assertFalse(r_blend_cam["success"])

                    # Lock layer 1 -> update & delete without force rejected
                    self.assertTrue((await h.call_tool_json("aftereffects_update_layer", {"comp_id": 7, "layer_index": 1, "locked": True}))["success"])
                    self.assertFalse((await h.call_tool_json("aftereffects_update_layer", {"comp_id": 7, "layer_index": 1, "name": "Blocked"}))["success"])
                    self.assertFalse((await h.call_tool_json("aftereffects_delete_layer", {"comp_id": 7, "layer_index": 1}))["success"])

                run_mcp_session(AE_SERVER, _run, use_uv=False)

    def test_f4_2_t2_set_keyframe_and_expression_error_reversion(self) -> None:
        """Verify set_keyframe & set_expression error paths, and expressionError reverting prior expression."""
        with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
            # PropertyGroup, separated dims, canVaryOverTime=false, canSetExpression=false
            with _AeCepVmWorker(
                proc.port,
                token,
                options={
                    "baseLayerOpts": {
                        "posExtra": {"dimensionsSeparated": True},
                        "rotExtra": {"canVaryOverTime": False, "canSetExpression": False},
                    },
                    "rejectBadExpression": True,
                },
            ):
                async def _run(h):
                    # PropertyGroup target
                    r_pg = await h.call_tool_json(
                        "aftereffects_set_keyframe",
                        {"comp_id": 7, "layer_index": 1, "property_path": ["ADBE Transform Group"], "time_seconds": 0.0, "value": 10},
                    )
                    self.assertFalse(r_pg["success"])
                    self.assertFalse(r_pg.get("outcome_unknown", False))

                    # Separated dimensions
                    r_sep = await h.call_tool_json(
                        "aftereffects_set_keyframe",
                        {"comp_id": 7, "layer_index": 1, "property_path": ["ADBE Transform Group", "ADBE Position"], "time_seconds": 0.0, "value": [10, 20]},
                    )
                    self.assertFalse(r_sep["success"])

                    # canVaryOverTime=false
                    r_novary = await h.call_tool_json(
                        "aftereffects_set_keyframe",
                        {"comp_id": 7, "layer_index": 1, "property_path": ["ADBE Transform Group", "ADBE Rotate Z"], "time_seconds": 0.0, "value": 5},
                    )
                    self.assertFalse(r_novary["success"])

                    # canSetExpression=false
                    r_noexpr = await h.call_tool_json(
                        "aftereffects_set_expression",
                        {"comp_id": 7, "layer_index": 1, "property_path": ["ADBE Transform Group", "ADBE Rotate Z"], "expression": "time"},
                    )
                    self.assertFalse(r_noexpr["success"])

                    # \x00 in expression rejected pre-bridge
                    r_ctrl = await h.call_tool("aftereffects_set_expression", {"comp_id": 7, "layer_index": 1, "property_path": ["ADBE Transform Group", "ADBE Opacity"], "expression": "time\x00"})
                    self.assertTrue(r_ctrl.is_error)

                    # Valid expression then broken expression -> expressionError reverts & sets outcome_unknown=True
                    ok_ex = await h.call_tool_json(
                        "aftereffects_set_expression",
                        {"comp_id": 7, "layer_index": 1, "property_path": ["ADBE Transform Group", "ADBE Opacity"], "expression": "time * 20"},
                    )
                    self.assertTrue(ok_ex["success"])
                    bad_ex = await h.call_tool_json(
                        "aftereffects_set_expression",
                        {"comp_id": 7, "layer_index": 1, "property_path": ["ADBE Transform Group", "ADBE Opacity"], "expression": "SYNTAX_ERR((("},
                    )
                    self.assertFalse(bad_ex["success"])
                    self.assertTrue(bad_ex["outcome_unknown"])

                    info = await h.call_tool_json("aftereffects_get_comp_info", {"comp_id": 7})
                    self.assertTrue(info["data"]["layers"][0]["transform"]["opacity"]["expression_enabled"])

                run_mcp_session(AE_SERVER, _run, use_uv=False)

    def test_f4_2_t2_add_effect_templates_and_undo_negative_cases(self) -> None:
        """Verify add_effect/list_output_templates/undo negative cases and fallback command IDs 16/2035."""
        with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
            with _AeCepVmWorker(proc.port, token, options={"includeCameraLayer": True}):
                async def _run_eff(h):
                    # CameraLayer effect rejected
                    self.assertFalse((await h.call_tool_json("aftereffects_add_effect", {"comp_id": 7, "layer_index": 2, "effect_name": "Gaussian Blur"}))["success"])
                    # Unknown Effect rejected
                    self.assertFalse((await h.call_tool_json("aftereffects_add_effect", {"comp_id": 7, "layer_index": 1, "effect_name": "Unknown Effect"}))["success"])
                    # Missing param rejected (after touch -> outcome_unknown=True)
                    r_mp = await h.call_tool_json("aftereffects_add_effect", {"comp_id": 7, "layer_index": 1, "effect_name": "Gaussian Blur", "parameters": {"MissingParam": 1}})
                    self.assertFalse(r_mp["success"])
                    self.assertTrue(r_mp["outcome_unknown"])
                    # >64 parameters rejected pre-bridge
                    too_many = {f"P{i}": i for i in range(65)}
                    r_65 = await h.call_tool("aftereffects_add_effect", {"comp_id": 7, "layer_index": 1, "effect_name": "Gaussian Blur", "parameters": too_many})
                    self.assertTrue(
                        r_65.is_error or (isinstance(r_65.payload, dict) and not r_65.payload.get("success") and r_65.payload.get("error", {}).get("code") == "validation_error"),
                        f"Expected validation rejection for >64 params: {r_65}",
                    )
                    # Undo steps 0 and 51 rejected
                    self.assertTrue((await h.call_tool("aftereffects_undo", {"action": "undo", "steps": 0})).is_error)
                    self.assertTrue((await h.call_tool("aftereffects_undo", {"action": "undo", "steps": 51})).is_error)

                run_mcp_session(AE_SERVER, _run_eff, use_uv=False)

            # Empty queue + no comps -> note
            with _AeCepVmWorker(proc.port, token, options={"emptyQueue": True, "emptyProject": True}):
                async def _run_nocomp(h):
                    res = await h.call_tool_json("aftereffects_list_output_templates")
                    self.assertTrue(res["success"], res)
                    self.assertEqual(res["data"]["output_module_templates"], [])
                    self.assertIn("note", res["data"])

                run_mcp_session(AE_SERVER, _run_nocomp, use_uv=False)

            # Busy render queue rejects templates and undo; fallback 16/2035 when findMenuCommandId returns 0
            with _AeCepVmWorker(proc.port, token, options={"emptyQueue": True, "queueRendering": True}):
                async def _run_busy(h):
                    self.assertFalse((await h.call_tool_json("aftereffects_list_output_templates"))["success"])
                    self.assertFalse((await h.call_tool_json("aftereffects_undo", {"action": "undo", "steps": 1}))["success"])

                run_mcp_session(AE_SERVER, _run_busy, use_uv=False)

            with _AeCepVmWorker(proc.port, token, options={"zeroMenuCommandId": True}):
                async def _run_fallback(h):
                    u = await h.call_tool_json("aftereffects_undo", {"action": "undo", "steps": 1})
                    r = await h.call_tool_json("aftereffects_undo", {"action": "redo", "steps": 1})
                    self.assertEqual(u["data"]["command_id"], 16)
                    self.assertEqual(r["data"]["command_id"], 2035)

                run_mcp_session(AE_SERVER, _run_fallback, use_uv=False)

    def test_f4_2_t2_get_comp_info_stroke_only_text_and_layer_limit(self) -> None:
        """Verify stroke-only text (applyFill=false, throwing fillColor getter) yields fill_color=None, and >1000 layers rejected."""
        with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
            with _AeCepVmWorker(proc.port, token, options={"includeStrokeOnlyText": True}):
                async def _run_stroke(h):
                    info = await h.call_tool_json("aftereffects_get_comp_info", {"comp_id": 7})
                    self.assertTrue(info["success"], info)
                    self.assertEqual(info["data"]["layers"][1]["layer_type"], "text")
                    self.assertIsNone(info["data"]["layers"][1]["text"]["fill_color"])

                run_mcp_session(AE_SERVER, _run_stroke, use_uv=False)

            with _AeCepVmWorker(proc.port, token, options={"extraLayerCount": 1001}):
                async def _run_limit(h):
                    res = await h.call_tool_json("aftereffects_get_comp_info", {"comp_id": 7})
                    self.assertFalse(res["success"])
                    self.assertFalse(res.get("outcome_unknown", False))

                run_mcp_session(AE_SERVER, _run_limit, use_uv=False)


# ===========================================================================
# F4.3 — AE MCP + CEP Bridge Integration & Validation Parity (6 Tier 1 + 6 Tier 2)
# ===========================================================================


class TestTier1_F4_3_AeBridgeIntegration(unittest.TestCase):
    TIER = 1
    FEATURES = ("F4.3",)

    def test_f4_3_t1_node_worker_mcp_stdio_round_trip(self) -> None:
        """Verify shared helpers.node_worker.NodeWorker connects to core.bridge:8767 and round-trips MCP stdio calls."""
        with _ae_bridge_ctx(kind="core", port=AE_PORT) as (proc, token):
            rules = {
                "session_info": {"result": {"success": True, "data": {"application": "After Effects", "version": "25.0", "project_open": True}}},
                "create_comp": {"result": {"success": True, "data": {"id": 42, "name": "NodeComp", "type": "composition"}}},
            }

            def _with_worker(worker):
                async def _run(h):
                    s = await h.call_tool_json("aftereffects_session_info")
                    self.assertTrue(s["success"])
                    self.assertEqual(s["data"]["application"], "After Effects")
                    c = await h.call_tool_json(
                        "aftereffects_create_comp",
                        {"name": "NodeComp", "width": 1920, "height": 1080, "pixel_aspect": 1.0, "duration": 2.0, "frame_rate": 24.0},
                    )
                    self.assertTrue(c["success"])
                    self.assertEqual(c["data"]["id"], 42)

                run_mcp_session(AE_SERVER, _run, use_uv=False)
                dispatched = worker.wait_dispatched(count=2)
                self.assertEqual([d["operation"] for d in dispatched[:2]], ["session_info", "create_comp"])

            run_node_bridge_e2e("aftereffects", proc.port, token, _with_worker, rules=rules)

    def test_f4_3_t1_aftereffects_bridge_cli_port_and_clear_unknown(self) -> None:
        """Verify aftereffects.bridge R2 timeout sets outcome_unknown=True and --clear-unknown --job-id clears & resumes."""
        with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
            http_cli = BridgeHttpClient(proc.port, token=token)
            gate = threading.Event()
            with MockPanelWorker(proc.port, token) as worker:
                worker.hold_results(gate)
                st, _, call_res = http_cli.post_call("get_comp_info", {"comp_id": 7}, timeout=0.4)
                self.assertEqual(st, 200)
                self.assertFalse(call_res["success"])
                self.assertTrue(call_res["outcome_unknown"])
                job = worker.wait_for_claim(count=1, timeout=2.0)
                job_id = job["id"]

                # Release worker cleanly while bridge still holds outcome_unknown
                worker.set_handler(lambda j: {"success": True, "data": {"id": 7, "late": True}})
                gate.set()
                worker.wait_for_delivery(count=1, timeout=2.0)

            # Clear via python -m aftereffects.bridge --clear-unknown --job-id <id>
            # First simulate an actual wedged outcome_unknown (before result delivered)
            gate2 = threading.Event()
            with MockPanelWorker(proc.port, token) as worker2:
                worker2.hold_results(gate2)
                _, _, wedged = http_cli.post_call("get_comp_info", {"comp_id": 7}, timeout=0.4)
                self.assertTrue(wedged["outcome_unknown"])
                job2 = worker2.wait_for_claim(count=1, timeout=2.0)
                worker2.stop()
                gate2.set()

                clr = subprocess.run(
                    [sys.executable, "-m", "aftereffects.bridge", "--port", str(AE_PORT), "--clear-unknown", "--job-id", job2["id"]],
                    cwd=str(ROOT),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=10.0,
                )
                self.assertEqual(clr.returncode, 0, clr.stderr)
                clr_json = json.loads(clr.stdout)
                self.assertTrue(clr_json["success"])
                self.assertTrue(clr_json["cleared"])

            # Now MCP R2 tool resumes cleanly
            with _AeCepVmWorker(proc.port, token):
                async def _run(h):
                    return await h.call_tool_json("aftereffects_get_comp_info", {"comp_id": 7})

                resumed = run_mcp_session(AE_SERVER, _run, use_uv=False)
                self.assertTrue(resumed["success"], resumed)

    def test_f4_3_t1_client_js_rejects_expired_job_without_dispatch(self) -> None:
        """Verify client.js rejects an already-expired job with error.code='expired', outcome_unknown=False, zero dispatch."""
        res = _run_node_inline(
            r"""
            'use strict';
            const assert = require('node:assert/strict');
            const http = require('node:http');
            const path = require('node:path');
            const cfg = JSON.parse(process.argv[2]);
            const { createClient } = require(path.join(cfg.root, 'aftereffects', 'cep', 'client.js'));
            let dispatchCalls = 0;
            const posted = [];
            const srv = http.createServer((req, res) => {
              const chunks = [];
              req.on('data', (c) => chunks.push(c));
              req.on('end', () => {
                res.setHeader('Content-Type', 'application/json');
                if (req.url === '/health') return res.end(JSON.stringify({ success: true, protocol: 1, app: 'aftereffects' }));
                if (req.url === '/next') return res.end(JSON.stringify({ job: { id: 'exp_1', operation: 'create_comp', args: {}, expires_at: Date.now() / 1000 - 10 } }));
                if (req.url === '/result') {
                  posted.push(JSON.parse(Buffer.concat(chunks).toString('utf8')));
                  return res.end(JSON.stringify({ success: true }));
                }
                res.statusCode = 404; res.end('{}');
              });
            });
            srv.listen(0, '127.0.0.1', async () => {
              const p = srv.address().port;
              const transport = (route, tok, body) => new Promise((resolve, reject) => {
                const payload = body === undefined ? null : Buffer.from(JSON.stringify(body), 'utf8');
                const req = http.request({ hostname: '127.0.0.1', port: p, path: route, method: payload ? 'POST' : 'GET', headers: payload ? { 'Content-Type': 'application/json' } : {} }, (r) => {
                  const c = []; r.on('data', (d) => c.push(d)); r.on('end', () => resolve(JSON.parse(Buffer.concat(c).toString('utf8'))));
                });
                req.on('error', reject); if (payload) req.write(payload); req.end();
              });
              const client = createClient({
                transport,
                schedule: () => 1,
                cancel: () => {},
                dispatch: async () => { dispatchCalls++; return { success: true }; },
              });
              await client.connect('a'.repeat(40));
              await client.tick();
              client.disconnect();
              srv.close();
              console.log(JSON.stringify({ dispatchCalls, posted }));
            });
            """,
            {"root": str(ROOT)},
        )
        self.assertEqual(res["dispatchCalls"], 0)
        self.assertEqual(len(res["posted"]), 1)
        self.assertEqual(res["posted"][0]["result"]["error"]["code"], "expired")
        self.assertFalse(res["posted"][0]["result"]["outcome_unknown"])

    def test_f4_3_t1_client_js_ack_errors_and_state_write_failed_retry(self) -> None:
        """Verify unknown_job/conflicting_result drop stale pending and state_write_failed retries /result without re-dispatch."""
        res = _run_node_inline(
            r"""
            'use strict';
            const assert = require('node:assert/strict');
            const http = require('node:http');
            const path = require('node:path');
            const { createClient } = require(path.join(process.cwd(), 'aftereffects', 'cep', 'client.js'));
            let step = 0;
            let dispatchCount = 0;
            let resultPosts = 0;
            const srv = http.createServer((req, res) => {
              const chunks = [];
              req.on('data', (c) => chunks.push(c));
              req.on('end', () => {
                res.setHeader('Content-Type', 'application/json');
                if (req.url === '/health') return res.end(JSON.stringify({ success: true, protocol: 1, app: 'aftereffects' }));
                if (req.url === '/next') {
                  step++;
                  return res.end(JSON.stringify({ job: { id: 'job_' + step, operation: 'session_info', args: {}, expires_at: Date.now() / 1000 + 60 } }));
                }
                if (req.url === '/result') {
                  resultPosts++;
                  if (resultPosts === 1) return res.end(JSON.stringify({ success: false, error: { code: 'unknown_job' } }));
                  if (resultPosts === 2) return res.end(JSON.stringify({ success: false, error: { code: 'conflicting_result' } }));
                  if (resultPosts === 3) return res.end(JSON.stringify({ success: false, error: { code: 'state_write_failed' } }));
                  return res.end(JSON.stringify({ success: true }));
                }
              });
            });
            srv.listen(0, '127.0.0.1', async () => {
              const p = srv.address().port;
              const transport = (route, _tok, body) => new Promise((resolve, reject) => {
                const payload = body === undefined ? null : Buffer.from(JSON.stringify(body), 'utf8');
                const req = http.request({ hostname: '127.0.0.1', port: p, path: route, method: payload ? 'POST' : 'GET' }, (r) => {
                  const c = []; r.on('data', (d) => c.push(d)); r.on('end', () => resolve(JSON.parse(Buffer.concat(c).toString('utf8'))));
                });
                req.on('error', reject); if (payload) req.write(payload); req.end();
              });
              const client = createClient({
                transport,
                schedule: () => 1,
                cancel: () => {},
                dispatch: async () => { dispatchCount++; return { success: true }; },
              });
              await client.connect('b'.repeat(40));
              await client.tick(); // job_1 -> unknown_job -> drops pending
              await client.tick(); // job_2 -> conflicting_result -> drops pending
              await client.tick(); // job_3 -> state_write_failed -> retains pending
              await client.tick(); // retries job_3 /result without /next or dispatch -> success
              client.disconnect();
              srv.close();
              console.log(JSON.stringify({ step, dispatchCount, resultPosts }));
            });
            """
        )
        self.assertEqual(res["step"], 3)
        self.assertEqual(res["dispatchCount"], 3)
        self.assertEqual(res["resultPosts"], 4)

    def test_f4_3_t1_manifest_csp_and_es3_compatibility_contract(self) -> None:
        """Verify CEP manifest.xml, index.html CSP, and ES3 compatibility in json.jsx/dispatcher.jsx."""
        manifest_path = ROOT / "aftereffects" / "cep" / "CSXS" / "manifest.xml"
        tree = ET.parse(manifest_path)
        root_el = tree.getroot()
        self.assertEqual(root_el.attrib.get("ExtensionBundleId"), "com.adobemcp.aftereffects")
        self.assertEqual(root_el.attrib.get("ExtensionBundleName"), "After Effects MCP")
        host_el = root_el.find(".//Host")
        self.assertIsNotNone(host_el)
        self.assertEqual(host_el.attrib.get("Name"), "AEFT")
        rt_el = root_el.find(".//RequiredRuntime")
        self.assertIsNotNone(rt_el)
        self.assertEqual(rt_el.attrib.get("Name"), "CSXS")
        self.assertEqual(rt_el.attrib.get("Version"), "12.0")
        menu_el = root_el.find(".//Menu")
        self.assertIsNotNone(menu_el)
        self.assertEqual(menu_el.text, "After Effects MCP")

        html_text = (ROOT / "aftereffects" / "cep" / "index.html").read_text(encoding="utf-8")
        self.assertIn("connect-src http://127.0.0.1:8767", html_text)
        self.assertIn("object-src 'none'", html_text)

        # ES3 syntax check in Node (strip strings/comments and verify zero ES5+ constructs)
        es3_res = _run_node_inline(
            r"""
            'use strict';
            const fs = require('node:fs');
            const path = require('node:path');
            function strip(src) {
              let out = '', i = 0;
              while (i < src.length) {
                const c = src[i], n = src[i + 1];
                if (c === '/' && n === '/') { while (i < src.length && src[i] !== '\n') i++; out += ' '; continue; }
                if (c === '/' && n === '*') { i += 2; while (i < src.length && !(src[i] === '*' && src[i + 1] === '/')) i++; i += 2; out += ' '; continue; }
                if (c === '"' || c === "'") {
                  const q = c; i++;
                  while (i < src.length) { if (src[i] === '\\') { i += 2; continue; } if (src[i] === q) { i++; break; } i++; }
                  out += '""'; continue;
                }
                if (c === '/' && !/[)\w$\]]/.test((out.trimEnd().slice(-1)) || '')) {
                  i++; let cls = false;
                  while (i < src.length) { if (src[i] === '\\') { i += 2; continue; } if (src[i] === '[') cls = true; else if (src[i] === ']') cls = false; else if (src[i] === '/' && !cls) { i++; break; } i++; }
                  while (i < src.length && /[gimsuy]/.test(src[i])) i++;
                  out += '//'; continue;
                }
                out += c; i++;
              }
              return out;
            }
            const violations = [];
            for (const f of ['json.jsx', 'dispatcher.jsx']) {
              const code = strip(fs.readFileSync(path.join(process.cwd(), 'aftereffects', 'cep', 'jsx', f), 'utf8'));
              for (const [re, label] of [
                [/\b(?:let|const|class)\b/, 'let/const/class'],
                [/=>/, 'arrow'],
                [/`/, 'template'],
                [/\.\.\./, 'spread'],
                [/,\s*[}\]]/, 'trailing_comma'],
                [/\bObject\.(?:keys|create|assign|entries|values)\b/, 'Object_ES5'],
                [/\bArray\.isArray\b/, 'Array.isArray'],
                [/\bJSON\s*\./, 'JSON'],
              ]) {
                if (re.test(code)) violations.push(f + ':' + label);
              }
            }
            console.log(JSON.stringify({ violations }));
            """
        )
        self.assertEqual(es3_res["violations"], [])

    def test_f4_3_t1_mcp_server_disconnected_and_pre_bridge_rejections(self) -> None:
        """Verify health and session_info report disconnected (outcome_unknown=False) when bridge is down."""
        self.assertTrue(is_port_free(AE_PORT))
        with BackupRuntime("aftereffects"):
            async def _run(h):
                health = await h.call_tool_json("aftereffects_health")
                self.assertFalse(health["success"])
                self.assertEqual(health["error"]["code"], "disconnected")
                self.assertFalse(health["outcome_unknown"])

                sess = await h.call_tool_json("aftereffects_session_info")
                self.assertFalse(sess["success"])
                self.assertEqual(sess["error"]["code"], "disconnected")
                self.assertFalse(sess["outcome_unknown"])

            run_mcp_session(AE_SERVER, _run, use_uv=False)


class TestTier2_F4_3_AeBridgeEdgeCases(unittest.TestCase):
    TIER = 2
    FEATURES = ("F4.3",)

    def test_f4_3_t2_unhashable_enum_inputs_mcp_and_bridge_http(self) -> None:
        """Verify list/dict for justification/blending_mode/interpolation return structured validation_error cleanly."""
        with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
            http_cli = BridgeHttpClient(proc.port, token=token)
            for op, args in (
                ("add_text_layer", {"comp_id": 7, "text": "Hi", "justification": ["left"]}),
                ("update_layer", {"comp_id": 7, "layer_index": 1, "blending_mode": {"bad": 1}}),
                ("set_keyframe", {"comp_id": 7, "layer_index": 1, "property_path": ["ADBE Transform Group", "ADBE Opacity"], "time_seconds": 0.0, "value": 50, "interpolation": ["linear"]}),
            ):
                with self.subTest(op=op):
                    st, _, body = http_cli.post_call(op, args)
                    self.assertEqual(st, 200)
                    self.assertFalse(body["success"])
                    self.assertEqual(body["error"]["code"], "validation_error")

            async def _mcp_unhashable(h):
                r1 = await h.call_tool("aftereffects_add_text_layer", {"comp_id": 7, "text": "Hi", "justification": ["left"]})
                self.assertTrue(r1.is_error)
                r2 = await h.call_tool("aftereffects_update_layer", {"comp_id": 7, "layer_index": 1, "blending_mode": {"bad": 1}})
                self.assertTrue(r2.is_error)

            run_mcp_session(AE_SERVER, _mcp_unhashable, use_uv=False)

    def test_f4_3_t2_core_bridge_vs_aftereffects_bridge_r2_boundary(self) -> None:
        """Verify core.bridge rejects R2 ops, aftereffects.bridge accepts R2 ops, and execute_jsx is rejected everywhere."""
        # core.bridge rejects R2 ops
        with _ae_bridge_ctx(kind="core", port=AE_PORT) as (proc, token):
            with _AeCepVmWorker(proc.port, token):
                async def _run_core(h):
                    r2 = await h.call_tool_json("aftereffects_get_comp_info", {"comp_id": 7})
                    self.assertFalse(r2["success"])
                    self.assertEqual(r2["error"]["code"], "validation_error")
                    self.assertIn("Unsupported aftereffects operation", r2["error"]["message"])

                run_mcp_session(AE_SERVER, _run_core, use_uv=False)

        # aftereffects.bridge accepts R2 ops, while execute_jsx is rejected at server, bridge, and dispatcher
        with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
            http_cli = BridgeHttpClient(proc.port, token=token)
            st, _, bad_op = http_cli.post_call("execute_jsx", {"code": "app.quit()"})
            self.assertEqual(st, 200)
            self.assertFalse(bad_op["success"])
            self.assertEqual(bad_op["error"]["code"], "validation_error")

            with _AeCepVmWorker(proc.port, token):
                async def _run_ae(h):
                    tools = await h.list_tools()
                    self.assertNotIn("aftereffects_execute_jsx", tools)
                    r2 = await h.call_tool_json("aftereffects_get_comp_info", {"comp_id": 7})
                    self.assertTrue(r2["success"], r2)

                run_mcp_session(AE_SERVER, _run_ae, use_uv=False)

    def test_f4_3_t2_dispatcher_rejects_expired_job_and_bad_payloads(self) -> None:
        """Verify AEMCP.dispatch rejects expired jobs, non-object args, unknown args, execute_jsx, and malformed ES3 JSON."""
        res = _run_node_inline(
            r"""
            'use strict';
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const path = require('node:path');
            const vm = require('node:vm');
            const ctx = vm.createContext({
              app: { version: '25.0', beginUndoGroup() {}, endUndoGroup() {}, project: { numItems: 0, renderQueue: { numItems: 0, rendering: false } } },
              $: { os: 'Windows 10' },
              File: function (p) { this.fsName = p; this.name = p; this.parent = { exists: false }; },
              CompItem: function () {},
              FootageItem: function () {},
              AVItem: function () {},
              JSON: undefined,
            });
            for (const f of ['json.jsx', 'dispatcher.jsx']) {
              vm.runInContext(fs.readFileSync(path.join(process.cwd(), 'aftereffects', 'cep', 'jsx', f), 'utf8'), ctx);
            }
            const future = Date.now() / 1000 + 60;
            const rExpired = JSON.parse(ctx.AEMCP.dispatch(JSON.stringify({ operation: 'session_info', args: {}, expires_at: 1 })));
            const rNonObj = JSON.parse(ctx.AEMCP.dispatch(JSON.stringify({ operation: 'session_info', args: [1], expires_at: future })));
            const rUnknownArg = JSON.parse(ctx.AEMCP.dispatch(JSON.stringify({ operation: 'session_info', args: { extra: 1 }, expires_at: future })));
            const rExec = JSON.parse(ctx.AEMCP.dispatch(JSON.stringify({ operation: 'execute_jsx', args: { code: '1' }, expires_at: future })));
            const badJsonResults = [];
            for (const raw of ['{"__proto__":{}}', '{"a":1,"a":2}', '1e999', '{"operation":"session_info","args":{},"expires_at":01}']) {
              badJsonResults.push(JSON.parse(ctx.AEMCP.dispatch(raw)).success);
            }
            console.log(JSON.stringify({
              expired: rExpired.success,
              nonObj: rNonObj.success,
              unknownArg: rUnknownArg.success,
              exec: rExec.success,
              badJsonResults,
            }));
            """
        )
        self.assertFalse(res["expired"])
        self.assertFalse(res["nonObj"])
        self.assertFalse(res["unknownArg"])
        self.assertFalse(res["exec"])
        self.assertEqual(res["badJsonResults"], [False, False, False, False])

    def test_f4_3_t2_aftereffects_bridge_cli_invalid_args_exit_2(self) -> None:
        """Verify python -m aftereffects.bridge exits with rc=2 on invalid CLI flags."""
        with BackupRuntime("aftereffects"):
            for cli_args in (
                ["--job-id", "abc"],
                ["--port", "99999"],
                ["--port", "0", "--clear-unknown"],
                ["--clear-unknown", "--job-id", "   "],
            ):
                with self.subTest(cli_args=cli_args):
                    cp = subprocess.run(
                        [sys.executable, "-m", "aftereffects.bridge", *cli_args],
                        cwd=str(ROOT),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        timeout=10.0,
                    )
                    self.assertEqual(cp.returncode, 2, f"Expected rc=2 for {cli_args}, got {cp.returncode}: {cp.stderr}")

    def test_f4_3_t2_host_evalscript_error_serial_polling_and_cancel(self) -> None:
        """Verify 'EvalScript error.' -> host_error/outcome_unknown=True, concurrent tick() serialized, disconnect mid-/next -> cancelled."""
        res = _run_node_inline(
            r"""
            'use strict';
            const assert = require('node:assert/strict');
            const path = require('node:path');
            const { createClient, createHost } = require(path.join(process.cwd(), 'aftereffects', 'cep', 'client.js'));
            (async () => {
              // 1. EvalScript error. -> host_error + outcome_unknown=true
              const host = createHost({
                getSystemPath: () => 'file:///C:/panel',
                evalScript: (s, cb) => cb(s.includes('evalFile') ? 'ready' : 'EvalScript error.'),
              });
              await host.load();
              let posted1 = null;
              let tick1Step = 0;
              const c1 = createClient({
                dispatch: host.dispatch,
                schedule: () => 1,
                cancel: () => {},
                transport: async (route, _tok, body) => {
                  if (route === '/health') return { success: true, protocol: 1, app: 'aftereffects' };
                  if (route === '/next') return tick1Step++ === 0 ? { job: { id: 'j_eval', operation: 'create_comp', args: {}, expires_at: Date.now() / 1000 + 60 } } : { job: null };
                  posted1 = body;
                  return { success: true };
                },
              });
              await c1.connect('c'.repeat(40));
              await c1.tick();
              c1.disconnect();

              // 2. Concurrent tick() serialized (only 1 dispatch) & disconnect() mid-/next -> cancelled
              let releaseNext;
              let dispatchCount = 0;
              let posted2 = null;
              let reconnected = false;
              const c2 = createClient({
                dispatch: async () => { dispatchCount++; return { success: true }; },
                schedule: () => 1,
                cancel: () => {},
                transport: async (route, _tok, body) => {
                  if (route === '/health') return { success: true, protocol: 1, app: 'aftereffects' };
                  if (route === '/next') return new Promise((r) => { releaseNext = r; });
                  posted2 = body;
                  if (!reconnected) throw new Error('offline');
                  return { success: true };
                },
              });
              await c2.connect('d'.repeat(40));
              const tA = c2.tick();
              const tB = c2.tick(); // busy=true, must return immediately
              while (!releaseNext) await new Promise((r) => setImmediate(r));
              c2.disconnect();
              releaseNext({ job: { id: 'j_cancel', operation: 'create_comp', args: {}, expires_at: Date.now() / 1000 + 60 } });
              await tA;
              await tB;

              // Reconnect same token delivers cancelled result without dispatching
              reconnected = true;
              await c2.connect('d'.repeat(40));
              await c2.tick();
              c2.disconnect();

              console.log(JSON.stringify({
                evalErrCode: posted1.result.error.code,
                evalErrUnknown: posted1.result.outcome_unknown,
                dispatchCount,
                cancelCode: posted2 ? posted2.result.error.code : null,
                cancelUnknown: posted2 ? posted2.result.outcome_unknown : null,
              }));
            })();
            """
        )
        self.assertEqual(res["evalErrCode"], "host_error")
        self.assertTrue(res["evalErrUnknown"])
        self.assertEqual(res["dispatchCount"], 0)
        self.assertEqual(res["cancelCode"], "cancelled")
        self.assertFalse(res["cancelUnknown"])

    def test_f4_3_t2_partial_mutation_and_undo_cleanup_unknown_outcome(self) -> None:
        """Verify post-touch exception and endUndoGroup() throw return outcome_unknown=True and bridge recovers cleanly."""
        with _ae_bridge_ctx(kind="aftereffects", port=0) as (proc, token):
            http_cli = BridgeHttpClient(proc.port, token=token)

            for opts in ({"throwPostTouchOnCreateComp": True}, {"throwEndUndoGroup": True}):
                with _AeCepVmWorker(proc.port, token, options=opts):
                    st, _, body = http_cli.post_call(
                        "create_comp",
                        {"name": "CrashComp", "width": 100, "height": 100, "pixel_aspect": 1.0, "duration": 1.0, "frame_rate": 24.0},
                    )
                    self.assertEqual(st, 200)
                    self.assertFalse(body["success"])
                    self.assertTrue(body["outcome_unknown"])

            # Subsequent healthy worker succeeds immediately (bridge not wedged!)
            with _AeCepVmWorker(proc.port, token):
                st, _, ok_body = http_cli.post_call("session_info", {})
                self.assertEqual(st, 200)
                self.assertTrue(ok_body["success"])


# ===========================================================================
# Tier 3 — Cross-Feature Pairwise Tests (4 Tests)
# ===========================================================================


class TestTier3_AePairwise(unittest.TestCase):
    TIER = 3

    def test_f4_t3_pair_f4_1_f4_2_comp_text_keyframe_export_and_render(self) -> None:
        """F4.1 + F4.2: Full motion-graphics build from create_comp through export_frame, render_comp, and save_project."""
        with tempfile.TemporaryDirectory(prefix="ae_t3_build_") as tmp:
            png_path = Path(tmp) / "preview.png"
            mov_path = (Path(tmp) / "final.mp4").as_posix()
            aep_path = Path(tmp) / "final.aep"
            with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
                with _AeCepVmWorker(
                    proc.port,
                    token,
                    options={"windowsFsName": True, "formatKey": "Formato", "defaultFormat": "H.264"},
                ):
                    async def _run(h):
                        comp = await h.call_tool_json(
                            "aftereffects_create_comp",
                            {"name": "LowerThird", "width": 1920, "height": 1080, "pixel_aspect": 1.0, "duration": 3.0, "frame_rate": 30.0},
                        )
                        cid = comp["data"]["id"]
                        await h.call_tool_json("aftereffects_add_solid_layer", {"comp_id": cid, "name": "BG", "color": [0.05, 0.05, 0.1]})
                        txt = await h.call_tool_json("aftereffects_add_text_layer", {"comp_id": cid, "text": "Hello AE", "name": "Title"})
                        t_idx = txt["data"]["layer_index"]
                        await h.call_tool_json("aftereffects_set_layer_transform", {"comp_id": cid, "layer_index": t_idx, "opacity": 90.0})
                        await h.call_tool_json("aftereffects_set_keyframe", {"comp_id": cid, "layer_index": t_idx, "property_path": ["ADBE Transform Group", "ADBE Opacity"], "time_seconds": 0.5, "value": 100.0})
                        await h.call_tool_json("aftereffects_add_effect", {"comp_id": cid, "layer_index": t_idx, "effect_name": "Gaussian Blur", "parameters": {"Blurriness": 4.0}})
                        exp = await h.call_tool_json("aftereffects_export_frame", {"comp_id": cid, "output_path": str(png_path), "time_seconds": 0.5})
                        self.assertTrue(exp["success"], exp)
                        ren = await h.call_tool_json("aftereffects_render_comp", {"comp_id": cid, "output_path": mov_path})
                        self.assertTrue(ren["success"], ren)
                        sav = await h.call_tool_json("aftereffects_save_project", {"path": str(aep_path)})
                        self.assertTrue(sav["success"], sav)

                    run_mcp_session(AE_SERVER, _run, use_uv=True, timeout=90.0)
            self.assertTrue(png_path.is_file() and png_path.stat().st_size > 0)
            self.assertTrue(Path(mov_path).is_file() and Path(mov_path).stat().st_size > 0)
            self.assertTrue(aep_path.is_file() and aep_path.stat().st_size > 0)

    test_f4_t3_pair_f4_1_f4_2_comp_text_keyframe_export_and_render.FEATURES = ("F4.1", "F4.2")

    def test_f4_t3_pair_f4_2_f4_3_inspect_undo_redo_templates_and_health(self) -> None:
        """F4.2 + F4.3: Mutate comp, inspect via get_comp_info, undo/redo, list_output_templates, verify health last_result."""
        with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
            with _AeCepVmWorker(proc.port, token):
                async def _run(h):
                    await h.call_tool_json("aftereffects_add_solid_layer", {"comp_id": 7, "name": "Accent", "color": [0.8, 0.2, 0.1]})
                    info = await h.call_tool_json("aftereffects_get_comp_info", {"comp_id": 7})
                    self.assertEqual(info["data"]["num_layers"], 2)
                    u = await h.call_tool_json("aftereffects_undo", {"action": "undo", "steps": 1})
                    self.assertTrue(u["success"])
                    r = await h.call_tool_json("aftereffects_undo", {"action": "redo", "steps": 1})
                    self.assertTrue(r["success"])
                    tpl = await h.call_tool_json("aftereffects_list_output_templates")
                    self.assertTrue(tpl["success"])
                    health = await h.call_tool_json("aftereffects_health")
                    self.assertTrue(health["success"])
                    self.assertIsNotNone(health["last_result"])
                    self.assertTrue(health["last_result"]["result"]["success"])

                run_mcp_session(AE_SERVER, _run, use_uv=False)

    test_f4_t3_pair_f4_2_f4_3_inspect_undo_redo_templates_and_health.FEATURES = ("F4.2", "F4.3")

    def test_f4_t3_pair_f4_1_f4_3_timeout_clear_unknown_and_reconnect(self) -> None:
        """F4.1 + F4.3: Timeout on create_comp -> busy+outcome_unknown -> --clear-unknown -> same-token reconnect -> late result stale -> project_info succeeds."""
        with _ae_bridge_ctx(kind="core", port=AE_PORT) as (proc, token):
            http_cli = BridgeHttpClient(proc.port, token=token)
            gate = threading.Event()
            with MockPanelWorker(proc.port, token) as worker:
                worker.hold_results(gate)
                st, _, call_res = http_cli.post_call(
                    "create_comp",
                    {"name": "Slow", "width": 100, "height": 100, "pixel_aspect": 1.0, "duration": 1.0, "frame_rate": 24.0},
                    timeout=0.4,
                )
                self.assertEqual(st, 200)
                self.assertFalse(call_res["success"])
                self.assertTrue(call_res["outcome_unknown"])
                job = worker.wait_for_claim(count=1, timeout=2.0)

                # While wedged, another call returns busy + outcome_unknown=True
                st2, _, busy_res = http_cli.post_call("project_info", {}, timeout=1.0)
                self.assertEqual(st2, 200)
                self.assertEqual(busy_res["error"]["code"], "busy")
                self.assertTrue(busy_res["outcome_unknown"])

                worker.stop()
                gate.set()
                clr = subprocess.run(
                    [sys.executable, "-m", "core.bridge", "--app", "aftereffects", "--port", str(AE_PORT), "--clear-unknown"],
                    cwd=str(ROOT),
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                )
                self.assertEqual(clr.returncode, 0, clr.stderr)

                # Late result for cleared job yields stale=True
                st_late, _, late_ack = http_cli.post_result(job["id"], {"success": True, "data": {"id": 99}})
                self.assertEqual(st_late, 200)
                self.assertTrue(late_ack["success"])
                self.assertTrue(late_ack["stale"])

            # Reconnect real CEP VM worker & run project_info via MCP stdio
            with _AeCepVmWorker(proc.port, token):
                async def _run(h):
                    return await h.call_tool_json("aftereffects_project_info")

                proj = run_mcp_session(AE_SERVER, _run, use_uv=False)
                self.assertTrue(proj["success"], proj)

    test_f4_t3_pair_f4_1_f4_3_timeout_clear_unknown_and_reconnect.FEATURES = ("F4.1", "F4.3")

    def test_f4_t3_pair_f4_1_f4_2_f4_3_unicode_paths_and_hostile_names(self) -> None:
        """F4.1 + F4.2 + F4.3: Vietnamese Unicode & hostile quote/U+2028 strings across comp/text/update/export_frame/render_comp."""
        with tempfile.TemporaryDirectory(prefix="ae_tiếng_Việt_") as tmp:
            png_path = Path(tmp) / "khung_hình.png"
            mov_path = (Path(tmp) / "xuất_phim.mov").as_posix()
            hostile_text = 'Xin chào "AE"\nDòng 2\u2028\\ok'
            with _ae_bridge_ctx(kind="aftereffects", port=AE_PORT) as (proc, token):
                with _AeCepVmWorker(proc.port, token, options={"windowsFsName": True, "defaultFormat": "QuickTime"}):
                    async def _run(h):
                        comp = await h.call_tool_json(
                            "aftereffects_create_comp",
                            {"name": "Cảnh quay 01", "width": 1280, "height": 720, "pixel_aspect": 1.0, "duration": 2.0, "frame_rate": 25.0},
                        )
                        self.assertTrue(comp["success"], comp)
                        cid = comp["data"]["id"]
                        txt = await h.call_tool_json("aftereffects_add_text_layer", {"comp_id": cid, "text": hostile_text, "name": 'Nhãn "1"'})
                        self.assertTrue(txt["success"], txt)
                        up = await h.call_tool_json("aftereffects_update_layer", {"comp_id": cid, "layer_index": 1, "name": "Nhãn mới"})
                        self.assertTrue(up["success"], up)
                        exp = await h.call_tool_json("aftereffects_export_frame", {"comp_id": cid, "output_path": str(png_path)})
                        self.assertTrue(exp["success"], exp)
                        ren = await h.call_tool_json("aftereffects_render_comp", {"comp_id": cid, "output_path": mov_path})
                        self.assertTrue(ren["success"], ren)

                    run_mcp_session(AE_SERVER, _run, use_uv=False)
            self.assertTrue(png_path.is_file() and png_path.stat().st_size > 0)
            self.assertTrue(Path(mov_path).is_file() and Path(mov_path).stat().st_size > 0)

    test_f4_t3_pair_f4_1_f4_2_f4_3_unicode_paths_and_hostile_names.FEATURES = ("F4.1", "F4.2", "F4.3")


if __name__ == "__main__":
    unittest.main()
