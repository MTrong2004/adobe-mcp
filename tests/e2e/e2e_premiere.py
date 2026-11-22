"""Opaque-box E2E tests for premiere/ (Features F5.1, F5.2, F5.3; Tiers 1, 2, 3)."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.e2e.helpers.bridge_harness import (  # noqa: E402
    BackupRuntime,
    BridgeHttpClient,
    MockPanelWorker,
    is_port_free,
    run_bridge_cli,
    start_bridge_subprocess,
)
from tests.e2e.helpers.mcp_stdio import run_mcp_session as _raw_run_mcp_session  # noqa: E402
from tests.e2e.helpers.node_worker import run_node_bridge_e2e  # noqa: E402


def _unwrap_assertion(exc: BaseException) -> AssertionError | None:
    if isinstance(exc, AssertionError):
        return exc
    if isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
        return _unwrap_assertion(exc.exceptions[0])
    return None


def run_mcp_session(target, fn=None, *, env=None, use_uv: bool = True, timeout: float = 90.0):
    try:
        return _raw_run_mcp_session(target, fn, env=env, use_uv=use_uv, timeout=timeout)
    except BaseExceptionGroup as eg:
        inner = _unwrap_assertion(eg)
        if inner is not None:
            raise inner from None
        raise

PR_SERVER = ROOT / "premiere" / "server.py"
PR_PORT = 8768


def _read_pr_token() -> str:
    return (ROOT / ".runtime" / "premiere-token.txt").read_text(encoding="utf-8").strip()


@contextmanager
def _pr_bridge_ctx(*, port: int | None = PR_PORT):
    """Start real core.bridge --app premiere inside BackupRuntime."""
    if port is not None:
        assert is_port_free(port), f"Port {port} is already in use before test start"
    with BackupRuntime("premiere"):
        with start_bridge_subprocess("premiere", port=port) as proc:
            yield proc, _read_pr_token()


def _run_node_inline(script_js: str, cfg: dict | None = None, *, timeout: float = 30.0) -> dict:
    """Execute a short-lived opaque-box Node script using temp .cjs file and return parsed JSON."""
    node_exe = shutil.which("node")
    if not node_exe:
        raise FileNotFoundError("node executable not found on PATH")
    with tempfile.TemporaryDirectory(prefix="pr_e2e_node_") as tmp:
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
# In-file Node UXP BridgeLoop + createDispatcher worker (_PremiereUxpWorker)
# ---------------------------------------------------------------------------

_PREMIERE_UXP_WORKER_JS = r"""
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const fsp = require('node:fs/promises');
const path = require('node:path');
const readline = require('node:readline');

const cfg = JSON.parse(process.argv[2]);
const ROOT = cfg.root;
const PORT = cfg.port;
const TOKEN = cfg.token;
const POLL_MS = cfg.pollMs || 35;
const OPTS = cfg.options || {};

const { createDispatcher } = require(path.join(ROOT, 'premiere', 'uxp-plugin', 'dispatcher.js'));
const { BridgeLoop } = require(path.join(ROOT, 'premiere', 'uxp-plugin', 'client.js'));

function buildPremiereDom(options) {
  const children = [];
  const calls = [];
  let locked = false;
  const guid = (x) => ({ toString: () => x });

  const makeClipItem = (id, mediaPath, hasV, hasA, name = 'source.mov') => ({
    name,
    getId: () => id,
    isSequence: async () => false,
    getMediaFilePath: async () => mediaPath,
    getComponentChain: async (type) => ((type === 'VIDEO' && hasV) || (type === 'AUDIO' && hasA) ? {} : null),
  });

  const primaryMedia = options.primaryMediaPath || 'C:/source.mov';
  const clip = makeClipItem('clip1', primaryMedia, !options.audioOnly, !!options.audioOnly || !!options.mixed, path.basename(primaryMedia));
  children.push(clip);

  if (options.includeSynthetic) {
    children.push({
      name: 'Color Matte',
      getId: () => 'matte1',
      isSequence: async () => false,
      getMediaFilePath: async () => { throw new Error('No media path for Color Matte'); },
      getComponentChain: async () => ({}),
    });
    children.push({
      name: 'EmptyPath',
      getId: () => 'empty1',
      isSequence: async () => false,
      getMediaFilePath: async () => '',
      getComponentChain: async () => ({}),
    });
    children.push({
      name: 'NullPath',
      getId: () => 'null1',
      isSequence: async () => false,
      getMediaFilePath: async () => undefined,
      getComponentChain: async () => ({}),
    });
    children.push({
      name: 'NestedSeqItem',
      getId: () => 'seqitem1',
      isSequence: async () => true,
      getMediaFilePath: async () => { throw new Error('Sequence has no media path'); },
      getComponentChain: async () => ({}),
    });
    children.push({ name: 'ExistingBin', folder: true, getId: () => 'bin0', getItems: async () => [], createBinAction: () => () => {} });
  }
  if (options.largeInventoryCount) {
    for (let i = 0; i < options.largeInventoryCount; i++) {
      children.push(makeClipItem('bulk_' + i, 'C:/bulk/clip_' + i + '.mov', true, false, 'Bulk ' + i));
    }
  }

  const videoTrackCount = options.videoTrackCount !== undefined ? options.videoTrackCount : 2;
  const audioTrackCount = options.audioTrackCount !== undefined ? options.audioTrackCount : 2;
  const tracks = {
    video: Array.from({ length: videoTrackCount }, () => []),
    audio: Array.from({ length: audioTrackCount }, () => []),
  };

  function makeTrackItem(projectItem, startSec, endSec = startSec + 5, inSec = 0, outSec = 5, mediaType = 'video') {
    let start = startSec;
    let end = endSec;
    let inPt = inSec;
    let outPt = outSec;
    let disabled = false;
    const opacityParam = {
      displayName: 'Opacity', value: 100, isTimeVarying: () => !!options.keyframedOpacity,
      createKeyframe: (v) => ({ v }), createSetValueAction: (kf) => () => { opacityParam.value = kf.v; },
    };
    const posParam = {
      displayName: 'Position', value: { x: 0.5, y: 0.5 }, isTimeVarying: () => false,
      createKeyframe: (v) => ({ v }), createSetValueAction: (kf) => () => { posParam.value = kf.v; },
    };
    const scaleParam = {
      displayName: 'Scale', value: 100, isTimeVarying: () => false,
      createKeyframe: (v) => ({ v }), createSetValueAction: (kf) => () => { scaleParam.value = kf.v; },
    };
    const rotParam = {
      displayName: 'Rotation', value: 0, isTimeVarying: () => false,
      createKeyframe: (v) => ({ v }), createSetValueAction: (kf) => () => { rotParam.value = kf.v; },
    };
    const levelParam = {
      displayName: 'Level', value: 0, isTimeVarying: () => false,
      createKeyframe: (v) => ({ v }), createSetValueAction: (kf) => () => { levelParam.value = kf.v; },
    };
    const components = mediaType === 'video'
      ? [
          { getMatchName: async () => 'AE.ADBE Motion', getDisplayName: async () => 'Motion', getParamCount: async () => 3, getParam: async (i) => [posParam, scaleParam, rotParam][i] },
          { getMatchName: async () => 'AE.ADBE Opacity', getDisplayName: async () => 'Opacity', getParamCount: async () => 1, getParam: async () => opacityParam },
        ]
      : [
          { getMatchName: async () => 'AE.ADBE Volume', getDisplayName: async () => 'Volume', getParamCount: async () => 1, getParam: async () => levelParam },
        ];
    return {
      _params: { opacityParam, posParam, scaleParam, rotParam, levelParam },
      _projectItem: projectItem,
      _mediaType: mediaType,
      _getStart: () => start,
      _getEnd: () => end,
      _getIn: () => inPt,
      _getOut: () => outPt,
      getName: async () => (projectItem && projectItem.name) || 'clip',
      getMatchName: async () => 'clip.match',
      getProjectItem: async () => projectItem,
      getStartTime: async () => ({ seconds: start }),
      getEndTime: async () => ({ seconds: end }),
      getDuration: async () => ({ seconds: end - start }),
      getInPoint: async () => ({ seconds: inPt }),
      getOutPoint: async () => ({ seconds: outPt }),
      getSpeed: async () => 1,
      isDisabled: async () => disabled,
      createMoveAction: (tick) => () => { start += tick.seconds; end += tick.seconds; },
      createSetStartAction: (tick) => () => { start = tick.seconds; },
      createSetEndAction: (tick) => () => { end = tick.seconds; },
      createSetInPointAction: (tick) => () => { inPt = tick.seconds; },
      createSetOutPointAction: (tick) => () => { outPt = tick.seconds; },
      createSetDisabledAction: (val) => () => { disabled = !!val; },
      getComponentChain: async () => ({
        getComponentCount: async () => components.length,
        getComponentAtIndex: async (i) => components[i],
      }),
    };
  }

  let seqCounter = 1;
  function makeSequence(id, name) {
    return {
      guid: guid(id),
      name,
      getVideoTrackCount: async () => tracks.video.length,
      getAudioTrackCount: async () => tracks.audio.length,
      getEndTime: async () => ({ seconds: 10 }),
      getPlayerPosition: async () => ({ seconds: 2.5 }),
      getFrameSize: async () => ({ width: 1920, height: 1080 }),
      getTimebase: async () => '254016000000',
      getSettings: async () => ({ getVideoFrameRate: async () => ({ value: 24 }) }),
      getVideoTrack: async (idx) => ({
        id: idx, name: 'V' + (idx + 1), isMuted: async () => false,
        getTrackItems: () => tracks.video[idx],
      }),
      getAudioTrack: async (idx) => ({
        id: idx, name: 'A' + (idx + 1), isMuted: async () => false,
        getTrackItems: () => tracks.audio[idx],
      }),
    };
  }

  const seq = makeSequence('seq1', 'MainSeq');
  if (options.preloadTrackClips) {
    tracks.video[0].push(makeTrackItem(clip, 1.0, 6.0, 0.0, 5.0, 'video'));
    if (audioTrackCount > 0) tracks.audio[0].push(makeTrackItem(clip, 1.0, 6.0, 0.0, 5.0, 'audio'));
  }
  if (options.preloadNullProjectItemClip) {
    tracks.video[0].push(makeTrackItem(null, 0.0, 2.0, 0.0, 2.0, 'video'));
  }

  let binSeq = 1;
  function makeFolder(id, name, list) {
    return {
      name,
      folder: true,
      getId: () => id,
      getItems: async () => list,
      createBinAction: (binName) => () => list.push(makeFolder('bin' + binSeq++, binName, [])),
    };
  }
  const root = makeFolder('root', 'root', children);
  const sequences = [seq];
  let clipCounter = 2;
  let undoCount = 0;

  const project = {
    guid: guid('project1'),
    name: options.projectName || 'TestProject',
    path: 'C:/old.prproj',
    getRootItem: async () => root,
    getSequences: async () => sequences,
    getActiveSequence: async () => seq,
    lockedAccess(fn) { locked = true; fn(); locked = false; },
    executeTransaction(fn, label) {
      calls.push(label);
      fn({ addAction(action) { if (!options.rejectTransaction) action(); } });
      return !options.rejectTransaction;
    },
    importFiles: async (paths, _suppress, target) => {
      const existingNorms = new Set(children.filter(c => c._normPath).map(c => c._normPath));
      const targetList = target && target !== root ? (await target.getItems()) : children;
      for (const p of paths) {
        const np = String(p).replace(/\\/g, '/').toLowerCase();
        const already = children.some(c => c.getMediaFilePath && np === String(primaryMedia).replace(/\\/g, '/').toLowerCase());
        if (options.dedupReimport && already) continue;
        targetList.push(makeClipItem('clip' + (clipCounter++), p, true, !!options.mixed, path.basename(p)));
      }
      return true;
    },
    createSequenceFromMedia: async (name) => {
      const s = makeSequence('seq' + (++seqCounter), name);
      sequences.push(s);
      return s;
    },
    createSequence: async (name) => {
      const s = makeSequence('seq' + (++seqCounter), name);
      sequences.push(s);
      return s;
    },
    createSequenceWithPresetPath: async (name, presetPath) => {
      const s = makeSequence('seq' + (++seqCounter), name);
      s.presetPath = presetPath;
      sequences.push(s);
      return s;
    },
    saveAs: async (p) => {
      fs.writeFileSync(p, Buffer.from('PRPROJ_E2E_BYTES'));
      project.path = p;
      return true;
    },
  };
  if (options.supportUndo) {
    const maxUndo = options.maxUndoSteps !== undefined ? options.maxUndoSteps : 10;
    project.undo = async () => (++undoCount <= maxUndo);
    project.redo = async () => true;
  }

  let getProjectCalls = 0;
  const ppro = {
    PointF: function PointF(x, y) { this.x = x; this.y = y; },
    Project: {
      getActiveProject: async () => {
        getProjectCalls++;
        if (options.noProject) return null;
        if (options.switchActiveProjectOnSecondCall && getProjectCalls >= 2) return null;
        return project;
      },
    },
    ProjectItem: { cast: (x) => x },
    FolderItem: { cast: (x) => (x && x.folder ? x : null) },
    ClipProjectItem: { cast: (x) => (x && x.getComponentChain ? x : null) },
    Constants: {
      MediaType: { VIDEO: 'VIDEO', AUDIO: 'AUDIO' },
      TrackItemType: { CLIP: 'CLIP' },
      ExportType: { IMMEDIATELY: 'NOW' },
    },
    TickTime: { createWithSeconds: (seconds) => ({ seconds }) },
    TrackItemSelection: {
      createEmptySelection(cb) {
        const selected = [];
        cb({ addItem: (item) => selected.push(item), getItems: () => selected });
      },
    },
    SequenceEditor: {
      getEditor: () => ({
        createInsertProjectItemAction(item, time, vi, ai) {
          return () => {
            if (!options.audioOnly) tracks.video[vi].push(makeTrackItem(item, time.seconds, time.seconds + 5, 0, 5, 'video'));
            if (options.audioOnly || options.mixed) tracks.audio[ai].push(makeTrackItem(item, time.seconds, time.seconds + 5, 0, 5, 'audio'));
          };
        },
        createOverwriteItemAction(item, time, vi, ai) {
          return () => {
            if (!options.audioOnly) {
              tracks.video[vi] = tracks.video[vi].filter((t) => t._getStart() !== time.seconds);
              tracks.video[vi].push(makeTrackItem(item, time.seconds, time.seconds + 5, 0, 5, 'video'));
            }
            if (options.audioOnly || options.mixed) {
              tracks.audio[ai] = tracks.audio[ai].filter((t) => t._getStart() !== time.seconds);
              tracks.audio[ai].push(makeTrackItem(item, time.seconds, time.seconds + 5, 0, 5, 'audio'));
            }
          };
        },
        createRemoveItemsAction(sel, _ripple, mediaType) {
          return () => {
            const arr = mediaType === 'VIDEO' ? tracks.video : tracks.audio;
            for (const target of sel.getItems()) {
              for (let idx = 0; idx < arr.length; idx++) arr[idx] = arr[idx].filter((x) => x !== target);
            }
          };
        },
        createCloneTrackItemAction(item, deltaTick, vOff, aOff) {
          return () => {
            const off = item._mediaType === 'audio' ? aOff : vOff;
            const arr = item._mediaType === 'audio' ? tracks.audio : tracks.video;
            const srcIdx = arr.findIndex((list) => list.includes(item));
            const destIdx = srcIdx + off;
            arr[destIdx].push(makeTrackItem(item._projectItem, item._getStart() + deltaTick.seconds, item._getEnd() + deltaTick.seconds, item._getIn(), item._getOut(), item._mediaType));
          };
        },
      }),
    },
    EncoderManager: {
      getManager: () => ({
        exportSequence: async (_s, _type, p) => {
          if (options.failExportSequence) return false;
          fs.writeFileSync(p, Buffer.from('MP4_SEQ_E2E_BYTES'));
          return true;
        },
      }),
    },
    Exporter: {
      exportSequenceFrame: async (_s, _time, basename, dirpath) => {
        if (options.failExportFrame) return false;
        const sep = dirpath.endsWith('\\') || dirpath.endsWith('/') ? '' : (dirpath.includes('\\') ? '\\' : '/');
        const full = dirpath ? `${dirpath}${sep}${basename}` : basename;
        fs.writeFileSync(full, Buffer.from('FRAME_IMG_E2E_BYTES'));
        return true;
      },
    },
  };

  const io = {
    async stat(p) {
      try {
        const st = await fsp.lstat(p);
        return { size: st.isFile() ? st.size : 0, isFile: st.isFile(), isDirectory: st.isDirectory(), isSymbolicLink: st.isSymbolicLink() };
      } catch (_) {
        return null;
      }
    },
    async realpath(p) {
      try { return await fsp.realpath(p); }
      catch (_) { return p; }
    },
  };

  const hostVersion = options.hostVersion === null ? undefined : (options.hostVersion || '26.0.1');
  const dispatch = createDispatcher(ppro, io, { version: hostVersion });
  return { dispatch, calls };
}

(async function main() {
  const dom = buildPremiereDom(OPTS);
  const httpLog = [];
  const baseFetch = globalThis.fetch;
  const wrappedFetch = async (url, options) => {
    const start = Date.now();
    const res = await baseFetch(url, options);
    httpLog.push({
      url: String(url),
      method: (options && options.method) || 'GET',
      hasContentType: !!(options && options.headers && Object.prototype.hasOwnProperty.call(options.headers, 'Content-Type')),
      ts: start,
    });
    return res;
  };

  const loop = new BridgeLoop({
    fetch: wrappedFetch,
    dispatch: async (operation, args) => {
      const res = await dom.dispatch(operation, args);
      process.stdout.write(JSON.stringify({ event: 'dispatched', operation, success: !!res.success }) + '\n');
      return res;
    },
  });
  loop.base = 'http://127.0.0.1:' + PORT;
  await loop.connect(TOKEN);

  let running = true;
  const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
  rl.on('line', (line) => {
    try {
      const msg = JSON.parse(line);
      if (msg.cmd === 'stop') {
        running = false;
        loop.stop();
        rl.close();
        process.exit(0);
      } else if (msg.cmd === 'snapshot') {
        process.stdout.write(JSON.stringify({ event: 'snapshot', httpLog, calls: dom.calls }) + '\n');
      }
    } catch (_) {}
  });

  // Custom tight polling loop using BridgeLoop.tick() honoring POLL_MS while keeping single verifyHealth()
  loop.running = true;
  loop.loopActive = true;
  process.stdout.write(JSON.stringify({ event: 'ready' }) + '\n');
  while (running && loop.running) {
    try {
      await loop.tick();
    } catch (err) {
      if (err && (err.status === 401 || err.status === 403)) {
        loop.stop();
        break;
      }
    }
    if (running && loop.running) {
      await new Promise((r) => setTimeout(r, POLL_MS));
    }
  }
})().catch((err) => {
  process.stderr.write(String(err && err.stack ? err.stack : err) + '\n');
  process.exit(1);
});
"""


class _PremiereUxpWorker:
    """In-file opaque-box Node worker running real BridgeLoop + createDispatcher over real HTTP."""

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

    def start(self) -> "_PremiereUxpWorker":
        node_exe = shutil.which("node")
        if not node_exe:
            raise FileNotFoundError("node executable not found on PATH")
        self._tmpdir = tempfile.TemporaryDirectory(prefix="pr_uxp_worker_")
        worker_js = Path(self._tmpdir.name) / "pr_uxp_worker.cjs"
        worker_js.write_text(_PREMIERE_UXP_WORKER_JS, encoding="utf-8")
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
                            f"_PremiereUxpWorker exited early (rc={self.proc.returncode}): events={self.events}, stderr={self.stderr_text}"
                        )
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise TimeoutError(f"_PremiereUxpWorker timed out: events={self.events}, stderr={self.stderr_text}")
                    self._cond.wait(rem)
            client = BridgeHttpClient(self.port, token=self.token, timeout=2.0)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                st, _, body = client.health()
                if st == 200 and isinstance(body, dict) and body.get("plugin_connected"):
                    return self
                time.sleep(0.03)
            raise TimeoutError("_PremiereUxpWorker failed to establish plugin_connected=True")
        except BaseException:
            self.stop()
            raise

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

    def __enter__(self) -> "_PremiereUxpWorker":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


# ===========================================================================
# F5.1 — Premiere R1 Bug Fixes (6 Tier 1 + 6 Tier 2)
# ===========================================================================


class TestTier1_F5_1_PremiereR1Fixes(unittest.TestCase):
    TIER = 1
    FEATURES = ("F5.1",)

    def test_f5_1_t1_inventory_synthetic_non_file_clips_via_mcp(self) -> None:
        """Verify uv run --script premiere/server.py + core.bridge + dispatcher handles synthetic/non-file clips."""
        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            with _PremiereUxpWorker(proc.port, token, options={"includeSynthetic": True}):
                async def _run(h):
                    proj = await h.call_tool_json("premiere_project_info")
                    self.assertTrue(proj["success"], proj)
                    by_id = {item["id"]: item for item in proj["items"]}
                    self.assertEqual(by_id["clip1"]["media_path"], "C:/source.mov")
                    self.assertIsNone(by_id["matte1"]["media_path"])
                    self.assertIsNone(by_id["empty1"]["media_path"])
                    self.assertIsNone(by_id["null1"]["media_path"])
                    self.assertIsNone(by_id["seqitem1"]["media_path"])

                run_mcp_session(PR_SERVER, _run, use_uv=True, timeout=90.0)

    def test_f5_1_t1_import_media_windows_reimport_canonical_dedup(self) -> None:
        """Verify Windows backslash/case paths and already-present re-import dedup populate existing."""
        with tempfile.TemporaryDirectory(prefix="pr_imp_") as tmp:
            media_a = Path(tmp) / "Source.mov"
            media_a.write_bytes(b"MOV_A")
            media_b = Path(tmp) / "Extra.mov"
            media_b.write_bytes(b"MOV_B")
            win_reimport_path = str(media_a).replace("/", "\\").upper()

            with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
                with _PremiereUxpWorker(
                    proc.port,
                    token,
                    options={"primaryMediaPath": media_a.as_posix(), "dedupReimport": True},
                ):
                    async def _run(h):
                        r_reimp = await h.call_tool_json("premiere_import_media", {"paths": [win_reimport_path], "bin_name": "Footage"})
                        self.assertTrue(r_reimp["success"], r_reimp)
                        self.assertEqual(r_reimp["existing"][0]["id"], "clip1")

                        r_new = await h.call_tool_json("premiere_import_media", {"paths": [str(media_b)], "bin_name": "Footage"})
                        self.assertTrue(r_new["success"], r_new)
                        self.assertEqual(len(r_new["imported"]), 1)

                    run_mcp_session(PR_SERVER, _run, use_uv=False)

    def test_f5_1_t1_insert_clip_single_vs_mixed_av_companion_track(self) -> None:
        """Verify single-stream clip inserts without companion_track_index, and mixed AV inserts with companion_track_index."""
        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            with _PremiereUxpWorker(proc.port, token, options={"mixed": False}):
                async def _run_single(h):
                    r = await h.call_tool_json(
                        "premiere_insert_clip",
                        {"sequence_id": "seq1", "project_item_id": "clip1", "track_type": "video", "track_index": 0, "time_seconds": 1.0},
                    )
                    self.assertTrue(r["success"], r)
                    self.assertEqual(r["tracks"], [{"type": "video", "index": 0}])

                run_mcp_session(PR_SERVER, _run_single, use_uv=False)

            with _PremiereUxpWorker(proc.port, token, options={"mixed": True}):
                async def _run_mixed(h):
                    r = await h.call_tool_json(
                        "premiere_insert_clip",
                        {"sequence_id": "seq1", "project_item_id": "clip1", "track_type": "video", "track_index": 0, "time_seconds": 2.0, "companion_track_index": 0},
                    )
                    self.assertTrue(r["success"], r)
                    self.assertEqual(len(r["tracks"]), 2)

                run_mcp_session(PR_SERVER, _run_mixed, use_uv=False)

    def test_f5_1_t1_save_project_and_export_sequence_valid_extensions(self) -> None:
        """Verify save_project (.prproj & uppercase .PRPROJ with overwrite=True) and export_sequence (.epr)."""
        with tempfile.TemporaryDirectory(prefix="pr_save_exp_") as tmp:
            p_lower = Path(tmp) / "edit.prproj"
            p_upper = Path(tmp) / "UPPER.PRPROJ"
            p_upper.write_bytes(b"OLD")
            epr_path = Path(tmp) / "preset.epr"
            epr_path.write_bytes(b"EPR")
            out_mp4 = Path(tmp) / "out.mp4"

            with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
                with _PremiereUxpWorker(proc.port, token):
                    async def _run(h):
                        s1 = await h.call_tool_json("premiere_save_project", {"path": str(p_lower)})
                        self.assertTrue(s1["success"], s1)
                        self.assertGreater(s1["data"] if "data" in s1 else s1["bytes"], 0)

                        s2 = await h.call_tool_json("premiere_save_project", {"path": str(p_upper), "overwrite": True})
                        self.assertTrue(s2["success"], s2)

                        ex = await h.call_tool_json(
                            "premiere_export_sequence",
                            {"sequence_id": "seq1", "output_path": str(out_mp4), "preset_path": str(epr_path)},
                        )
                        self.assertTrue(ex["success"], ex)
                        self.assertGreater(ex["bytes"], 0)

                    run_mcp_session(PR_SERVER, _run, use_uv=False)
            self.assertTrue(p_lower.is_file() and out_mp4.is_file())

    def test_f5_1_t1_bridge_loop_single_health_and_immediate_result(self) -> None:
        """Verify BridgeLoop calls /health once on connect, omits Content-Type on GET, and delivers /result immediately."""
        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            with _PremiereUxpWorker(proc.port, token, poll_ms=40) as worker:
                async def _run(h):
                    t0 = time.monotonic()
                    res = await h.call_tool_json("premiere_session_info")
                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    self.assertTrue(res["success"], res)
                    return elapsed_ms

                elapsed_ms = run_mcp_session(PR_SERVER, _run, use_uv=False)
                self.assertLess(elapsed_ms, 5000.0)
                snap = worker.snapshot()
                health_reqs = [e for e in snap["httpLog"] if e["url"].endswith("/health")]
                self.assertEqual(len(health_reqs), 1)
                get_reqs = [e for e in snap["httpLog"] if e["method"] == "GET"]
                self.assertTrue(all(not e["hasContentType"] for e in get_reqs))
                result_reqs = [e for e in snap["httpLog"] if e["url"].endswith("/result")]
                self.assertEqual(len(result_reqs), 1)

    def test_f5_1_t1_main_js_ui_locks_token_clear_and_destroy_lifecycle(self) -> None:
        """Verify main.js preserves token on failed connect, locks UI & clears token on success, and tears down on destroy."""
        with _pr_bridge_ctx(port=0) as (proc, token):
            res = _run_node_inline(
                r"""
                'use strict';
                const assert = require('node:assert/strict');
                const fs = require('node:fs');
                const path = require('node:path');
                const vm = require('node:vm');
                const cfg = JSON.parse(process.argv[2]);
                const { BridgeLoop } = require(path.join(cfg.root, 'premiere', 'uxp-plugin', 'client.js'));

                const elements = new Map();
                for (const id of ['connect', 'disconnect', 'token', 'status']) {
                  elements.set(id, { id, value: '', textContent: '', disabled: id === 'disconnect', listeners: {}, addEventListener(e, fn) { this.listeners[e] = fn; } });
                }
                let setupObj;
                let capturedLoop;
                class PortBridgeLoop extends BridgeLoop {
                  constructor(opts) { super(opts); this.base = 'http://127.0.0.1:' + cfg.port; capturedLoop = this; }
                }
                const ctx = {
                  document: { getElementById: (id) => elements.get(id) },
                  fetch: globalThis.fetch,
                  setTimeout, clearTimeout, AbortSignal, AbortController,
                  require(name) {
                    if (name === 'premierepro') return {};
                    if (name === 'fs') return { lstat: async () => null };
                    if (name === './dispatcher.js') return { createDispatcher: () => async () => ({ success: true }) };
                    if (name === './client.js') return { BridgeLoop: PortBridgeLoop };
                    if (name === 'uxp') return { host: { version: '26.0.1' }, entrypoints: { setup: (s) => { setupObj = s; } } };
                    throw new Error(name);
                  },
                };
                vm.runInNewContext(fs.readFileSync(path.join(cfg.root, 'premiere', 'uxp-plugin', 'main.js'), 'utf8'), ctx);

                (async () => {
                  const badTok = 'bad_' + '0'.repeat(36);
                  elements.get('token').value = badTok;
                  await elements.get('connect').listeners.click();
                  const tokenAfterFail = elements.get('token').value;
                  const connectDisabledAfterFail = elements.get('connect').disabled;

                  elements.get('token').value = cfg.token;
                  await elements.get('connect').listeners.click();
                  const tokenAfterOk = elements.get('token').value;
                  const connectDisabledAfterOk = elements.get('connect').disabled;
                  const tokenDisabledAfterOk = elements.get('token').disabled;
                  const disconnectDisabledAfterOk = elements.get('disconnect').disabled;

                  setupObj.plugin.destroy();
                  const runningAfterDestroy = capturedLoop.running;
                  const connectDisabledAfterDestroy = elements.get('connect').disabled;
                  const disconnectDisabledAfterDestroy = elements.get('disconnect').disabled;
                  console.log(JSON.stringify({
                    tokenAfterFail, badTok, connectDisabledAfterFail,
                    tokenAfterOk, connectDisabledAfterOk, tokenDisabledAfterOk, disconnectDisabledAfterOk,
                    runningAfterDestroy, connectDisabledAfterDestroy, disconnectDisabledAfterDestroy,
                  }));
                })();
                """,
                {"root": str(ROOT), "port": proc.port, "token": token},
            )
            self.assertEqual(res["tokenAfterFail"], res["badTok"])
            self.assertFalse(res["connectDisabledAfterFail"])
            self.assertEqual(res["tokenAfterOk"], "")
            self.assertTrue(res["connectDisabledAfterOk"])
            self.assertTrue(res["tokenDisabledAfterOk"])
            self.assertFalse(res["disconnectDisabledAfterOk"])
            self.assertFalse(res["runningAfterDestroy"])
            self.assertFalse(res["connectDisabledAfterDestroy"])
            self.assertTrue(res["disconnectDisabledAfterDestroy"])


class TestTier2_F5_1_PremiereR1EdgeCases(unittest.TestCase):
    TIER = 2
    FEATURES = ("F5.1",)

    def test_f5_1_t2_pydantic_rejects_bad_types_bounds_before_bridge(self) -> None:
        """Verify strict Pydantic schemas reject invalid types/bounds before any job reaches bridge."""
        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            with MockPanelWorker(proc.port, token) as worker:
                async def _run(h):
                    for bad_ti in (-1, True, "0", 1.5, 10001):
                        r = await h.call_tool("premiere_insert_clip", {"sequence_id": "seq1", "project_item_id": "clip1", "track_type": "video", "track_index": bad_ti, "time_seconds": 0.0})
                        self.assertTrue(r.is_error, f"track_index={bad_ti}")
                    for bad_ts in (-0.01, True):
                        r = await h.call_tool("premiere_insert_clip", {"sequence_id": "seq1", "project_item_id": "clip1", "track_type": "video", "track_index": 0, "time_seconds": bad_ts})
                        self.assertTrue(r.is_error, f"time_seconds={bad_ts}")
                    for bad_ov in (0, 1, "true"):
                        r = await h.call_tool("premiere_save_project", {"path": "C:/tmp/ok.prproj", "overwrite": bad_ov})
                        self.assertTrue(r.is_error, f"overwrite={bad_ov}")
                    self.assertTrue((await h.call_tool("premiere_import_media", {"paths": []})).is_error)
                    self.assertTrue((await h.call_tool("premiere_import_media", {"paths": ["C:/a.mov"] * 1001})).is_error)
                    for bad_name in ("x" * 256, "bad\nname", "bad\x00name"):
                        r = await h.call_tool("premiere_create_sequence", {"name": bad_name, "item_node_ids": ["clip1"]})
                        self.assertTrue(r.is_error)

                run_mcp_session(PR_SERVER, _run, use_uv=False)
                self.assertEqual(len(worker.claimed_jobs), 0)

    def test_f5_1_t2_extension_and_trailing_slash_and_symlink_rejections(self) -> None:
        """Verify .prproj/.epr extension, trailing slash, existing without overwrite, and symlink/junction rejections."""
        with tempfile.TemporaryDirectory(prefix="pr_ext_neg_") as tmp:
            existing_prproj = Path(tmp) / "exists.prproj"
            existing_prproj.write_bytes(b"OLD")
            epr_ok = Path(tmp) / "preset.epr"
            epr_ok.write_bytes(b"EPR")
            existing_mp4 = Path(tmp) / "exists.mp4"
            existing_mp4.write_bytes(b"MP4")
            junction_target = Path(tmp) / "junction_target_dir"
            junction_target.mkdir()
            junction_prproj = Path(tmp) / "linked.prproj"
            if os.name == "nt":
                mk = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(junction_prproj), str(junction_target)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(mk.returncode, 0, mk.stderr or mk.stdout)
            else:
                junction_prproj.symlink_to(junction_target)

            try:
                with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
                    with MockPanelWorker(proc.port, token) as worker:
                        async def _run(h):
                            for bad in (str(Path(tmp) / "bad.txt"), str(Path(tmp) / "a.prproj") + "/", str(Path(tmp) / "a.prproj") + "\\"):
                                r = await h.call_tool("premiere_save_project", {"path": bad})
                                self.assertTrue(r.is_error, bad)
                            r_exist = await h.call_tool_json("premiere_save_project", {"path": str(existing_prproj), "overwrite": False})
                            self.assertFalse(r_exist["success"])
                            self.assertEqual(r_exist["error"]["code"], "validation_error")

                            r_junc = await h.call_tool_json("premiere_save_project", {"path": str(junction_prproj)})
                            self.assertFalse(r_junc["success"], r_junc)
                            self.assertEqual(r_junc["error"]["code"], "validation_error", r_junc)

                            for bad_epr in (str(Path(tmp) / "bad.xml"), str(Path(tmp) / "a.epr") + "/"):
                                r = await h.call_tool("premiere_export_sequence", {"sequence_id": "seq1", "output_path": str(Path(tmp) / "n.mp4"), "preset_path": bad_epr})
                                self.assertTrue(r.is_error, bad_epr)
                            r_missing_epr = await h.call_tool_json("premiere_export_sequence", {"sequence_id": "seq1", "output_path": str(Path(tmp) / "n.mp4"), "preset_path": str(Path(tmp) / "missing.epr")})
                            self.assertFalse(r_missing_epr["success"])
                            r_exist_mp4 = await h.call_tool_json("premiere_export_sequence", {"sequence_id": "seq1", "output_path": str(existing_mp4), "preset_path": str(epr_ok)})
                            self.assertFalse(r_exist_mp4["success"])

                        run_mcp_session(PR_SERVER, _run, use_uv=False)
                        self.assertEqual(len(worker.claimed_jobs), 0)
            finally:
                if os.path.lexists(junction_prproj):
                    if os.name == "nt":
                        junction_prproj.rmdir()
                    else:
                        junction_prproj.unlink()

    def test_f5_1_t2_insert_clip_rejects_companion_on_single_stream_and_zero_tracks(self) -> None:
        """Verify companion_track_index rules on single-stream, mixed AV, and 0-track sequences."""
        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            with _PremiereUxpWorker(proc.port, token, options={"mixed": False, "videoTrackCount": 1, "audioTrackCount": 0}):
                async def _run_single(h):
                    bad_comp = await h.call_tool_json(
                        "premiere_insert_clip",
                        {"sequence_id": "seq1", "project_item_id": "clip1", "track_type": "video", "track_index": 0, "time_seconds": 1.0, "companion_track_index": 0},
                    )
                    self.assertFalse(bad_comp["success"])
                    self.assertEqual(bad_comp["error"]["code"], "validation_error")
                    self.assertFalse(bad_comp["outcome_unknown"])

                    zero_a = await h.call_tool_json(
                        "premiere_insert_clip",
                        {"sequence_id": "seq1", "project_item_id": "clip1", "track_type": "video", "track_index": 0, "time_seconds": 1.0},
                    )
                    self.assertFalse(zero_a["success"])
                    self.assertEqual(zero_a["error"]["code"], "unsupported")

                run_mcp_session(PR_SERVER, _run_single, use_uv=False)

            with _PremiereUxpWorker(proc.port, token, options={"mixed": True}):
                async def _run_mixed(h):
                    no_comp = await h.call_tool_json(
                        "premiere_insert_clip",
                        {"sequence_id": "seq1", "project_item_id": "clip1", "track_type": "video", "track_index": 0, "time_seconds": 1.0},
                    )
                    self.assertFalse(no_comp["success"])
                    self.assertEqual(no_comp["error"]["code"], "unsupported")

                run_mcp_session(PR_SERVER, _run_mixed, use_uv=False)

    def test_f5_1_t2_import_media_missing_dir_unc_device_ads_reserved_names(self) -> None:
        """Verify import_media rejects relative, UNC, device, ADS, missing file, directory, and reserved Windows names."""
        with tempfile.TemporaryDirectory(prefix="pr_imp_neg_") as tmp:
            with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
                with MockPanelWorker(proc.port, token) as worker:
                    async def _run(h):
                        for bad_path in (
                            "relative.mov",
                            r"\\server\share\a.mov",
                            r"\\?\C:\a.mov",
                            str(Path(tmp) / "clip.mov:stream"),
                            str(Path(tmp) / "does_not_exist.mov"),
                            tmp,
                            str(Path(tmp) / "CON.mov"),
                        ):
                            with self.subTest(bad_path=bad_path):
                                r = await h.call_tool("premiere_import_media", {"paths": [bad_path]})
                                self.assertTrue(r.is_error or (isinstance(r.payload, dict) and not r.payload.get("success")))

                    run_mcp_session(PR_SERVER, _run, use_uv=False)
                    self.assertEqual(len(worker.claimed_jobs), 0)

    def test_f5_1_t2_main_js_destroy_during_pending_connect_and_lstat_fallback(self) -> None:
        """Verify destroy() mid-/health prevents polling and lstatWithFallback handles file:/// with #/? and ENOENT vs EACCES."""
        res = _run_node_inline(
            r"""
            'use strict';
            const assert = require('node:assert/strict');
            const fs = require('node:fs');
            const path = require('node:path');
            const vm = require('node:vm');
            const { BridgeLoop } = require(path.join(process.cwd(), 'premiere', 'uxp-plugin', 'client.js'));

            function runMain({ deferHealth = false } = {}) {
              let io, setup, capturedLoop, resolveHealth, nextCalls = 0;
              const elements = new Map();
              for (const id of ['connect', 'disconnect', 'token', 'status']) {
                elements.set(id, { id, value: '', textContent: '', disabled: id === 'disconnect', listeners: {}, addEventListener(e, fn) { this.listeners[e] = fn; } });
              }
              const context = {
                document: { getElementById: (id) => elements.get(id) },
                fetch: async (url) => {
                  if (url.endsWith('/health')) {
                    if (deferHealth) return new Promise((r) => { resolveHealth = () => r({ ok: true, status: 200, json: async () => ({ success: true, app: 'premiere', protocol: 1 }) }); });
                    return { ok: true, status: 200, json: async () => ({ success: true, app: 'premiere', protocol: 1 }) };
                  }
                  if (url.endsWith('/next')) nextCalls++;
                  return { ok: true, status: 200, json: async () => ({ job: null }) };
                },
                setTimeout, clearTimeout, AbortSignal, AbortController,
                require(name) {
                  if (name === 'premierepro') return {};
                  if (name === 'fs') {
                    return {
                      lstat: async (p) => {
                        if (p === 'C:\\missing.mp4') throw { code: 'ENOENT' };
                        if (p === 'C:\\perm.mp4') throw { code: 'EACCES' };
                        if (p === 'C:\\a#1?b.mp4') throw { code: 'EINVAL' };
                        if (p === 'file:///C:/a%231%3Fb.mp4') return { isFile: () => true, isDirectory: () => false, isSymbolicLink: () => false, size: 88 };
                        return { isFile: () => true, isDirectory: () => false, isSymbolicLink: () => false, size: 42 };
                      },
                    };
                  }
                  if (name === './dispatcher.js') {
                    return { createDispatcher: (_p, adapter) => { io = adapter; return async () => ({ success: true }); } };
                  }
                  if (name === './client.js') {
                    return { BridgeLoop: class extends BridgeLoop { constructor(o) { super(o); capturedLoop = this; } } };
                  }
                  if (name === 'uxp') return { host: { version: '26.0.1' }, entrypoints: { setup: (x) => { setup = x; } } };
                  throw new Error(name);
                },
              };
              vm.runInNewContext(fs.readFileSync(path.join(process.cwd(), 'premiere', 'uxp-plugin', 'main.js'), 'utf8'), context);
              return { io, setup, elements, getLoop: () => capturedLoop, resolveHealth: () => resolveHealth && resolveHealth(), getNextCalls: () => nextCalls };
            }

            (async () => {
              const r = runMain({ deferHealth: true });
              const missingStat = await r.io.stat('C:\\missing.mp4');
              const hashFallbackSize = (await r.io.stat('C:\\a#1?b.mp4')).size;
              let permThrew = false;
              try { await r.io.stat('C:\\perm.mp4'); } catch (_) { permThrew = true; }

              r.elements.get('token').value = 't'.repeat(40);
              const clickP = r.elements.get('connect').listeners.click();
              await new Promise((res) => setImmediate(res));
              r.setup.panels.premiereMcp.destroy();
              r.resolveHealth();
              await clickP;
              await new Promise((res) => setImmediate(res));
              console.log(JSON.stringify({
                missingStat,
                hashFallbackSize,
                permThrew,
                running: r.getLoop().running,
                disconnectDisabled: r.elements.get('disconnect').disabled,
                nextCalls: r.getNextCalls(),
              }));
            })();
            """
        )
        self.assertIsNone(res["missingStat"])
        self.assertEqual(res["hashFallbackSize"], 88)
        self.assertTrue(res["permThrew"])
        self.assertFalse(res["running"])
        self.assertTrue(res["disconnectDisabled"])
        self.assertEqual(res["nextCalls"], 0)

    def test_f5_1_t2_dispatcher_rejects_unsupported_host_version_and_no_project(self) -> None:
        """Verify Premiere version 25.6/missing returns unsupported, and no active project returns no_project."""
        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            for bad_ver in ("25.6", None):
                with _PremiereUxpWorker(proc.port, token, options={"hostVersion": bad_ver}):
                    async def _run_ver(h):
                        return await h.call_tool_json("premiere_session_info")

                    res = run_mcp_session(PR_SERVER, _run_ver, use_uv=False)
                    self.assertFalse(res["success"])
                    self.assertEqual(res["error"]["code"], "unsupported")

            with _PremiereUxpWorker(proc.port, token, options={"noProject": True}):
                async def _run_noproj(h):
                    sess = await h.call_tool_json("premiere_session_info")
                    self.assertTrue(sess["success"])
                    self.assertFalse(sess["project_open"])
                    proj = await h.call_tool_json("premiere_project_info")
                    self.assertFalse(proj["success"])
                    self.assertEqual(proj["error"]["code"], "no_project")

                run_mcp_session(PR_SERVER, _run_noproj, use_uv=False)


# ===========================================================================
# F5.2 — Premiere R2 Daily Workflow Tools (6 Tier 1 + 6 Tier 2)
# ===========================================================================


class TestTier1_F5_2_PremiereR2Tools(unittest.TestCase):
    TIER = 1
    FEATURES = ("F5.2",)

    def test_f5_2_t1_list_tools_exposes_all_18_tools_and_r2_schemas(self) -> None:
        """Verify exact 18-tool allowlist and R2 parameter schemas/defaults via MCP list_tools()."""
        expected_tools = {
            "premiere_health",
            "premiere_session_info",
            "premiere_project_info",
            "premiere_import_media",
            "premiere_create_sequence",
            "premiere_insert_clip",
            "premiere_export_sequence",
            "premiere_save_project",
            "premiere_export_frame",
            "premiere_get_sequence_info",
            "premiere_overwrite_clip",
            "premiere_remove_clip",
            "premiere_move_clip",
            "premiere_trim_clip",
            "premiere_set_clip_properties",
            "premiere_create_bin",
            "premiere_create_empty_sequence",
            "premiere_undo",
        }
        tools = run_mcp_session(PR_SERVER, use_uv=False)
        self.assertEqual(set(tools.keys()), expected_tools)
        self.assertEqual(len(tools), 18)
        props = {name: t.inputSchema.get("properties", {}) for name, t in tools.items()}
        self.assertEqual(props["premiere_export_frame"]["overwrite"].get("default"), False)
        self.assertEqual(props["premiere_remove_clip"]["ripple"].get("default"), False)
        self.assertEqual(props["premiere_undo"]["steps"].get("default"), 1)
        self.assertEqual(props["premiere_undo"]["redo"].get("default"), False)
        self.assertEqual(set(props["premiere_overwrite_clip"]["track_type"].get("enum", [])), {"video", "audio"})

    def test_f5_2_t1_export_frame_and_get_sequence_info_mcp_e2e(self) -> None:
        """Verify premiere_get_sequence_info and premiere_export_frame (.jpg/.png) end-to-end through core.bridge."""
        with tempfile.TemporaryDirectory(prefix="pr_r2_frame_") as tmp:
            jpg_path = Path(tmp) / "playhead.jpg"
            png_path = Path(tmp) / "explicit.png"
            with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
                with _PremiereUxpWorker(proc.port, token, options={"preloadTrackClips": True}) as worker:
                    async def _run(h):
                        info = await h.call_tool_json("premiere_get_sequence_info")
                        self.assertTrue(info["success"], info)
                        self.assertEqual(info["sequence"]["sequence_id"], "seq1")
                        self.assertEqual(info["sequence"]["frame_size"]["width"], 1920)
                        self.assertEqual(len(info["sequence"]["tracks"]["video"][0]["clips"]), 1)

                        exp_jpg = await h.call_tool_json("premiere_export_frame", {"output_path": str(jpg_path)})
                        self.assertTrue(exp_jpg["success"], exp_jpg)
                        self.assertGreater(exp_jpg["bytes"], 0)

                        exp_png = await h.call_tool_json(
                            "premiere_export_frame",
                            {"sequence_id": "seq1", "output_path": str(png_path), "time_seconds": 1.5, "width": 1280, "height": 720},
                        )
                        self.assertTrue(exp_png["success"], exp_png)
                        self.assertEqual(exp_png["width"], 1280)

                    run_mcp_session(PR_SERVER, _run, use_uv=False)
                    self.assertEqual(worker.snapshot()["calls"], [])

    def test_f5_2_t1_overwrite_and_remove_clip_mcp_e2e(self) -> None:
        """Verify premiere_overwrite_clip and premiere_remove_clip end-to-end through core.bridge."""
        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            with _PremiereUxpWorker(proc.port, token, options={"mixed": True}):
                async def _run(h):
                    ov = await h.call_tool_json(
                        "premiere_overwrite_clip",
                        {"sequence_id": "seq1", "project_item_id": "clip1", "track_type": "video", "track_index": 0, "time_seconds": 2.0, "companion_track_index": 0},
                    )
                    self.assertTrue(ov["success"], ov)
                    self.assertEqual(len(ov["tracks"]), 2)

                    rm = await h.call_tool_json(
                        "premiere_remove_clip",
                        {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "ripple": True},
                    )
                    self.assertTrue(rm["success"], rm)
                    self.assertEqual(rm["remaining_clips"], 0)

                run_mcp_session(PR_SERVER, _run, use_uv=False)

    def test_f5_2_t1_move_and_trim_clip_mcp_e2e(self) -> None:
        """Verify premiere_move_clip (same & cross-track) and premiere_trim_clip end-to-end through core.bridge."""
        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            with _PremiereUxpWorker(proc.port, token, options={"preloadTrackClips": True, "videoTrackCount": 2}):
                async def _run(h):
                    mv1 = await h.call_tool_json(
                        "premiere_move_clip",
                        {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "new_time_seconds": 3.5},
                    )
                    self.assertTrue(mv1["success"], mv1)
                    self.assertEqual(mv1["time_seconds"], 3.5)

                    mv2 = await h.call_tool_json(
                        "premiere_move_clip",
                        {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "new_time_seconds": 6.0, "target_track_index": 1},
                    )
                    self.assertTrue(mv2["success"], mv2)
                    self.assertEqual(mv2["track_index"], 1)

                    tr = await h.call_tool_json(
                        "premiere_trim_clip",
                        {"sequence_id": "seq1", "track_type": "video", "track_index": 1, "clip_index": 0, "start_seconds": 6.5, "end_seconds": 10.0, "in_point_seconds": 0.5, "out_point_seconds": 4.0},
                    )
                    self.assertTrue(tr["success"], tr)
                    self.assertEqual(tr["start_seconds"], 6.5)
                    self.assertEqual(tr["end_seconds"], 10.0)

                run_mcp_session(PR_SERVER, _run, use_uv=False)

    def test_f5_2_t1_set_clip_properties_video_and_audio_mcp_e2e(self) -> None:
        """Verify premiere_set_clip_properties on video and audio tracks end-to-end through core.bridge."""
        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            with _PremiereUxpWorker(proc.port, token, options={"preloadTrackClips": True}):
                async def _run(h):
                    v_res = await h.call_tool_json(
                        "premiere_set_clip_properties",
                        {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "opacity": 75.0, "position": [0.25, 0.75], "scale": 120.0, "rotation": 15.0, "enabled": False},
                    )
                    self.assertTrue(v_res["success"], v_res)
                    self.assertEqual(v_res["updated"]["opacity"], 75.0)

                    a_res = await h.call_tool_json(
                        "premiere_set_clip_properties",
                        {"sequence_id": "seq1", "track_type": "audio", "track_index": 0, "clip_index": 0, "volume_db": -6.0, "enabled": True},
                    )
                    self.assertTrue(a_res["success"], a_res)
                    self.assertEqual(a_res["updated"]["volume_db"], -6.0)

                run_mcp_session(PR_SERVER, _run, use_uv=False)

    def test_f5_2_t1_create_bin_create_empty_sequence_and_undo_mcp_e2e(self) -> None:
        """Verify premiere_create_bin, premiere_create_empty_sequence, and premiere_undo end-to-end through core.bridge."""
        with tempfile.TemporaryDirectory(prefix="pr_r2_seq_") as tmp:
            sqpreset = Path(tmp) / "custom.sqpreset"
            sqpreset.write_bytes(b"SQPRESET")
            with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
                with _PremiereUxpWorker(proc.port, token, options={"supportUndo": True}):
                    async def _run(h):
                        b1 = await h.call_tool_json("premiere_create_bin", {"name": "Selects"})
                        self.assertTrue(b1["success"], b1)
                        b2 = await h.call_tool_json("premiere_create_bin", {"name": "Nested", "parent_bin_id": b1["bin"]["id"]})
                        self.assertTrue(b2["success"], b2)

                        s1 = await h.call_tool_json("premiere_create_empty_sequence", {"name": "BlankSeq"})
                        self.assertTrue(s1["success"], s1)
                        s2 = await h.call_tool_json("premiere_create_empty_sequence", {"name": "PresetSeq", "preset_path": str(sqpreset)})
                        self.assertTrue(s2["success"], s2)

                        u = await h.call_tool_json("premiere_undo", {"steps": 2, "redo": False})
                        self.assertTrue(u["success"], u)
                        self.assertEqual(u["steps_undone"], 2)

                    run_mcp_session(PR_SERVER, _run, use_uv=False)


class TestTier2_F5_2_PremiereR2EdgeCases(unittest.TestCase):
    TIER = 2
    FEATURES = ("F5.2",)

    def test_f5_2_t2_r2_pydantic_and_validation_rejects_bad_args_before_bridge(self) -> None:
        """Verify Pydantic & validate_premiere_operation reject invalid R2 args before bridge dispatch."""
        with tempfile.TemporaryDirectory(prefix="pr_r2_neg_") as tmp:
            with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
                with MockPanelWorker(proc.port, token) as worker:
                    async def _run(h):
                        self.assertTrue((await h.call_tool("premiere_export_frame", {"output_path": str(Path(tmp) / "bad.mp4")})).is_error)
                        self.assertTrue((await h.call_tool("premiere_create_empty_sequence", {"name": "S", "preset_path": str(Path(tmp) / "bad.epr")})).is_error)
                        self.assertTrue((await h.call_tool("premiere_export_frame", {"output_path": str(Path(tmp) / "a.jpg") + "/"})).is_error)
                        self.assertTrue((await h.call_tool("premiere_export_frame", {"output_path": str(Path(tmp) / "a.jpg"), "width": 3})).is_error)
                        self.assertTrue((await h.call_tool("premiere_export_frame", {"output_path": str(Path(tmp) / "a.jpg"), "height": 30001})).is_error)
                        self.assertTrue((await h.call_tool("premiere_remove_clip", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": -1})).is_error)
                        self.assertTrue((await h.call_tool("premiere_remove_clip", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": True})).is_error)
                        self.assertTrue((await h.call_tool("premiere_remove_clip", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "ripple": 1})).is_error)
                        self.assertTrue((await h.call_tool("premiere_undo", {"steps": 0})).is_error)
                        self.assertTrue((await h.call_tool("premiere_undo", {"steps": 101})).is_error)
                        self.assertTrue((await h.call_tool("premiere_set_clip_properties", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "opacity": -0.1})).is_error)
                        self.assertTrue((await h.call_tool("premiere_set_clip_properties", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "opacity": 100.1})).is_error)
                        self.assertTrue((await h.call_tool("premiere_set_clip_properties", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "scale": 10001})).is_error)
                        self.assertTrue((await h.call_tool("premiere_set_clip_properties", {"sequence_id": "seq1", "track_type": "audio", "track_index": 0, "clip_index": 0, "volume_db": -96.1})).is_error)
                        self.assertTrue((await h.call_tool("premiere_set_clip_properties", {"sequence_id": "seq1", "track_type": "audio", "track_index": 0, "clip_index": 0, "volume_db": 24.1})).is_error)
                        self.assertTrue((await h.call_tool("premiere_set_clip_properties", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "position": [0.5]})).is_error)
                        self.assertTrue((await h.call_tool("premiere_set_clip_properties", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "enabled": "true"})).is_error)

                    run_mcp_session(PR_SERVER, _run, use_uv=False)
                    self.assertEqual(len(worker.claimed_jobs), 0)

    def test_f5_2_t2_trim_clip_empty_and_inverted_bounds_rejected(self) -> None:
        """Verify trim_clip rejects empty bounds and start>=end / in>=out before bridge dispatch."""
        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            with MockPanelWorker(proc.port, token) as worker:
                async def _run(h):
                    for bad_args in (
                        {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0},
                        {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "start_seconds": 5.0, "end_seconds": 5.0},
                        {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "start_seconds": 6.0, "end_seconds": 4.0},
                        {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "in_point_seconds": 3.0, "out_point_seconds": 2.0},
                    ):
                        r = await h.call_tool_json("premiere_trim_clip", bad_args)
                        self.assertFalse(r["success"])
                        self.assertEqual(r["error"]["code"], "validation_error")
                        self.assertFalse(r["outcome_unknown"])

                run_mcp_session(PR_SERVER, _run, use_uv=False)
                self.assertEqual(len(worker.claimed_jobs), 0)

    def test_f5_2_t2_set_clip_properties_empty_cross_type_and_keyframed_rejected(self) -> None:
        """Verify set_clip_properties rejects empty props, cross-track props pre-bridge, and keyframed params via dispatcher."""
        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            with _PremiereUxpWorker(proc.port, token, options={"preloadTrackClips": True, "keyframedOpacity": True}):
                async def _run(h):
                    r_empty = await h.call_tool_json("premiere_set_clip_properties", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0})
                    self.assertFalse(r_empty["success"])
                    self.assertEqual(r_empty["error"]["code"], "validation_error")

                    r_aud = await h.call_tool_json("premiere_set_clip_properties", {"sequence_id": "seq1", "track_type": "audio", "track_index": 0, "clip_index": 0, "opacity": 50.0})
                    self.assertFalse(r_aud["success"])
                    self.assertEqual(r_aud["error"]["code"], "validation_error")

                    r_vid = await h.call_tool_json("premiere_set_clip_properties", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "volume_db": -3.0})
                    self.assertFalse(r_vid["success"])
                    self.assertEqual(r_vid["error"]["code"], "validation_error")

                    # Keyframed opacity reaches dispatcher and returns unsupported
                    r_kf = await h.call_tool_json("premiere_set_clip_properties", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "opacity": 50.0})
                    self.assertFalse(r_kf["success"])
                    self.assertEqual(r_kf["error"]["code"], "unsupported")

                run_mcp_session(PR_SERVER, _run, use_uv=False)

    def test_f5_2_t2_export_frame_overwrite_false_and_unverified_export(self) -> None:
        """Verify export_frame overwrite=False/True and exportSequenceFrame returning false -> export_unverified + outcome_unknown=True."""
        with tempfile.TemporaryDirectory(prefix="pr_frame_neg_") as tmp:
            existing_jpg = Path(tmp) / "shot.jpg"
            existing_jpg.write_bytes(b"KEEP")
            fail_png = Path(tmp) / "unverified.png"

            with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
                with _PremiereUxpWorker(proc.port, token, options={"failExportFrame": True}):
                    async def _run(h):
                        r_no_ov = await h.call_tool_json("premiere_export_frame", {"output_path": str(existing_jpg), "overwrite": False})
                        self.assertFalse(r_no_ov["success"])
                        self.assertEqual(r_no_ov["error"]["code"], "validation_error")
                        self.assertFalse(r_no_ov["outcome_unknown"])

                        r_unv = await h.call_tool_json("premiere_export_frame", {"output_path": str(fail_png)})
                        self.assertFalse(r_unv["success"])
                        self.assertEqual(r_unv["error"]["code"], "export_unverified")
                        self.assertTrue(r_unv["outcome_unknown"])

                    run_mcp_session(PR_SERVER, _run, use_uv=False)

                with _PremiereUxpWorker(proc.port, token):
                    async def _run_ov(h):
                        r_ov = await h.call_tool_json("premiere_export_frame", {"output_path": str(existing_jpg), "overwrite": True})
                        self.assertTrue(r_ov["success"], r_ov)

                    run_mcp_session(PR_SERVER, _run_ov, use_uv=False)

    def test_f5_2_t2_move_remove_bin_empty_seq_not_found_and_duplicate_errors(self) -> None:
        """Verify not_found, unsupported (null projectItem), and already_exists errors across R2 tools."""
        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            with _PremiereUxpWorker(proc.port, token, options={"includeSynthetic": True, "preloadNullProjectItemClip": True}):
                async def _run(h):
                    r_rm = await h.call_tool_json("premiere_remove_clip", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 99})
                    self.assertEqual(r_rm["error"]["code"], "not_found")

                    r_mv_null = await h.call_tool_json("premiere_move_clip", {"sequence_id": "seq1", "track_type": "video", "track_index": 0, "clip_index": 0, "new_time_seconds": 2.0})
                    self.assertEqual(r_mv_null["error"]["code"], "unsupported")
                    self.assertFalse(r_mv_null["outcome_unknown"])

                    r_bin_dup = await h.call_tool_json("premiere_create_bin", {"name": "ExistingBin"})
                    self.assertEqual(r_bin_dup["error"]["code"], "already_exists")

                    r_bin_parent = await h.call_tool_json("premiere_create_bin", {"name": "Orphan", "parent_bin_id": "missing"})
                    self.assertEqual(r_bin_parent["error"]["code"], "not_found")

                    r_seq_missing = await h.call_tool_json("premiere_get_sequence_info", {"sequence_id": "missing_seq"})
                    self.assertEqual(r_seq_missing["error"]["code"], "not_found")

                run_mcp_session(PR_SERVER, _run, use_uv=False)

    def test_f5_2_t2_undo_unsupported_and_mid_sequence_failure_outcome_unknown(self) -> None:
        """Verify undo unsupported (no project.undo) vs mid-sequence failure setting outcome_unknown=True."""
        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            with _PremiereUxpWorker(proc.port, token, options={"supportUndo": False}):
                async def _run_unsup(h):
                    r = await h.call_tool_json("premiere_undo", {"steps": 1, "redo": False})
                    self.assertFalse(r["success"])
                    self.assertEqual(r["error"]["code"], "unsupported")
                    self.assertFalse(r["outcome_unknown"])

                run_mcp_session(PR_SERVER, _run_unsup, use_uv=False)

            with _PremiereUxpWorker(proc.port, token, options={"supportUndo": True, "maxUndoSteps": 1}):
                async def _run_mid(h):
                    r = await h.call_tool_json("premiere_undo", {"steps": 3, "redo": False})
                    self.assertFalse(r["success"])
                    self.assertEqual(r["error"]["code"], "host_error")
                    self.assertTrue(r["outcome_unknown"])
                    self.assertEqual(r["steps_completed"], 1)

                run_mcp_session(PR_SERVER, _run_mid, use_uv=False)


# ===========================================================================
# F5.3 — Premiere MCP + UXP Bridge Integration & Validation Parity (5 T1 + 5 T2)
# ===========================================================================


class TestTier1_F5_3_PremiereBridgeIntegration(unittest.TestCase):
    TIER = 1
    FEATURES = ("F5.3",)

    def test_f5_3_t1_node_worker_premiere_bridge_roundtrip_via_mcp_stdio(self) -> None:
        """Verify shared helpers.node_worker.NodeWorker connects to core.bridge:8768 and round-trips MCP stdio calls."""
        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            rules = {
                "session_info": {"result": {"success": True, "app": "premiere", "version": "26.0.1", "project_open": True}},
                "project_info": {"result": {"success": True, "project": {"name": "Demo", "path": "C:/Demo.prproj", "id": "p1"}, "items": [], "sequences": []}},
            }

            def _with_worker(worker):
                async def _run(h):
                    health = await h.call_tool_json("premiere_health")
                    self.assertTrue(health["plugin_connected"])
                    sess = await h.call_tool_json("premiere_session_info")
                    self.assertTrue(sess["success"])
                    proj = await h.call_tool_json("premiere_project_info")
                    self.assertTrue(proj["success"])
                    health2 = await h.call_tool_json("premiere_health")
                    self.assertIsNotNone(health2["last_result"])

                run_mcp_session(PR_SERVER, _run, use_uv=False)
                dispatched = worker.wait_dispatched(count=2)
                self.assertEqual([d["operation"] for d in dispatched[:2]], ["session_info", "project_info"])

            run_node_bridge_e2e("premiere", proc.port, token, _with_worker, rules=rules)

    def test_f5_3_t1_health_reflects_disconnected_connected_and_active_job(self) -> None:
        """Verify premiere_health reflects disconnected, bridge-only (plugin_connected=False), connected, and active job."""
        self.assertTrue(is_port_free(PR_PORT))
        with BackupRuntime("premiere"):
            async def _run_down(h):
                res = await h.call_tool_json("premiere_health")
                self.assertFalse(res["success"])
                self.assertEqual(res["error"]["code"], "disconnected")

            run_mcp_session(PR_SERVER, _run_down, use_uv=False)

        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            async def _run_no_worker(h):
                res = await h.call_tool_json("premiere_health")
                self.assertTrue(res["success"])
                self.assertFalse(res["plugin_connected"])

            run_mcp_session(PR_SERVER, _run_no_worker, use_uv=False)

            gate = threading.Event()
            with MockPanelWorker(proc.port, token) as worker:
                worker.hold_results(gate)
                http_cli = BridgeHttpClient(proc.port, token=token)
                result_box: list[dict] = []

                def _bg_call():
                    _, _, body = http_cli.post_call("session_info", {}, timeout=5.0)
                    result_box.append(body)

                t = threading.Thread(target=_bg_call, daemon=True)
                t.start()
                job = worker.wait_for_claim(count=1, timeout=2.0)

                async def _run_active(h):
                    res = await h.call_tool_json("premiere_health")
                    self.assertTrue(res["plugin_connected"])
                    self.assertTrue(res["job_active"])
                    self.assertEqual(res["active_job_id"], job["id"])

                run_mcp_session(PR_SERVER, _run_active, use_uv=False)
                gate.set()
                t.join(timeout=3.0)
                self.assertTrue(result_box and result_box[0]["success"])

                async def _run_idle(h):
                    res = await h.call_tool_json("premiere_health")
                    self.assertFalse(res["busy"])

                run_mcp_session(PR_SERVER, _run_idle, use_uv=False)

    def test_f5_3_t1_lost_result_retry_and_duplicate_job_id_never_replays(self) -> None:
        """Verify BridgeLoop retains pending on failed /result, retries without re-dispatching, and never replays duplicate ID."""
        res = _run_node_inline(
            r"""
            'use strict';
            const assert = require('node:assert/strict');
            const http = require('node:http');
            const path = require('node:path');
            const { BridgeLoop } = require(path.join(process.cwd(), 'premiere', 'uxp-plugin', 'client.js'));

            let failResult = true;
            let dispatchCalls = 0;
            let resultPosts = 0;
            const job = { id: 'dup_1', operation: 'save_project', args: {}, expires_at: Date.now() / 1000 + 60 };
            const srv = http.createServer((req, res) => {
              const chunks = [];
              req.on('data', (c) => chunks.push(c));
              req.on('end', () => {
                if (req.url === '/health') { res.setHeader('Content-Type', 'application/json'); return res.end(JSON.stringify({ success: true, app: 'premiere', protocol: 1 })); }
                if (req.url === '/next') { res.setHeader('Content-Type', 'application/json'); return res.end(JSON.stringify({ job })); }
                if (req.url === '/result') {
                  resultPosts++;
                  if (failResult) { req.destroy(); return; }
                  res.setHeader('Content-Type', 'application/json');
                  return res.end(JSON.stringify({ success: true }));
                }
              });
            });
            srv.listen(0, '127.0.0.1', async () => {
              const p = srv.address().port;
              const loop = new BridgeLoop({
                fetch: globalThis.fetch,
                dispatch: async () => { dispatchCalls++; return { success: true }; },
              });
              loop.base = 'http://127.0.0.1:' + p;
              await loop.connect('x'.repeat(40));
              let failedFirst = false;
              try { await loop.tick(); } catch (_) { failedFirst = true; }
              const hasPending = !!loop.pending;
              failResult = false;
              await loop.tick(); // retries /result without dispatch
              const clearedAfterRetry = loop.pending === null;
              failResult = true;
              let dupPosted = null;
              try { await loop.tick(); } catch (_) {}
              dupPosted = loop.pending && loop.pending.result && loop.pending.result.error && loop.pending.result.error.code;
              srv.close();
              console.log(JSON.stringify({ failedFirst, hasPending, clearedAfterRetry, dispatchCalls, resultPosts, dupPosted }));
            });
            """
        )
        self.assertTrue(res["failedFirst"])
        self.assertTrue(res["hasPending"])
        self.assertTrue(res["clearedAfterRetry"])
        self.assertEqual(res["dispatchCalls"], 1)
        self.assertEqual(res["dupPosted"], "duplicate_job")

    def test_f5_3_t1_node_dispatcher_full_uxp_roundtrip_through_core_bridge(self) -> None:
        """Verify full baseline UXP round-trip (session -> import -> create_seq -> insert -> save -> export) through core.bridge."""
        with tempfile.TemporaryDirectory(prefix="pr_full_r1_") as tmp:
            media = Path(tmp) / "clip.mov"
            media.write_bytes(b"MOV")
            epr = Path(tmp) / "preset.epr"
            epr.write_bytes(b"EPR")
            prproj = Path(tmp) / "out.prproj"
            out_mp4 = Path(tmp) / "out.mp4"

            with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
                with _PremiereUxpWorker(proc.port, token):
                    async def _run(h):
                        self.assertTrue((await h.call_tool_json("premiere_session_info"))["success"])
                        imp = await h.call_tool_json("premiere_import_media", {"paths": [str(media)]})
                        self.assertTrue(imp["success"], imp)
                        cid = imp["imported"][0]["id"]
                        seq = await h.call_tool_json("premiere_create_sequence", {"name": "Edit1", "item_node_ids": [cid]})
                        self.assertTrue(seq["success"], seq)
                        sid = seq["sequence"]["sequence_id"]
                        ins = await h.call_tool_json("premiere_insert_clip", {"sequence_id": sid, "project_item_id": cid, "track_type": "video", "track_index": 0, "time_seconds": 0.0})
                        self.assertTrue(ins["success"], ins)
                        sav = await h.call_tool_json("premiere_save_project", {"path": str(prproj)})
                        self.assertTrue(sav["success"], sav)
                        exp = await h.call_tool_json("premiere_export_sequence", {"sequence_id": sid, "output_path": str(out_mp4), "preset_path": str(epr)})
                        self.assertTrue(exp["success"], exp)

                    run_mcp_session(PR_SERVER, _run, use_uv=False)
            self.assertTrue(prproj.is_file() and out_mp4.is_file())

    def test_f5_3_t1_unicode_utf8_payloads_and_large_inventory_roundtrip(self) -> None:
        """Verify multi-byte Vietnamese/emoji names and large inventory round-trip cleanly through core.bridge."""
        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            with _PremiereUxpWorker(proc.port, token, options={"largeInventoryCount": 120, "projectName": "Dự án 🎬"}):
                async def _run(h):
                    proj = await h.call_tool_json("premiere_project_info")
                    self.assertTrue(proj["success"], proj)
                    self.assertEqual(proj["project"]["name"], "Dự án 🎬")
                    self.assertGreaterEqual(len(proj["items"]), 121)
                    seq = await h.call_tool_json("premiere_create_sequence", {"name": "Cảnh quay 🎬", "item_node_ids": ["clip1"]})
                    self.assertTrue(seq["success"], seq)
                    self.assertEqual(seq["sequence"]["name"], "Cảnh quay 🎬")

                run_mcp_session(PR_SERVER, _run, use_uv=False)


class TestTier2_F5_3_PremiereBridgeEdgeCases(unittest.TestCase):
    TIER = 2
    FEATURES = ("F5.3",)

    def test_f5_3_t2_bridge_down_and_timeout_and_busy_envelopes_via_mcp(self) -> None:
        """Verify bridge down -> disconnected (outcome_unknown=False); held timeout -> outcome_unknown=True + busy; --clear-unknown unblocks."""
        self.assertTrue(is_port_free(PR_PORT))
        with BackupRuntime("premiere"):
            async def _run_down(h):
                res = await h.call_tool_json("premiere_session_info")
                self.assertFalse(res["success"])
                self.assertEqual(res["error"]["code"], "disconnected")
                self.assertFalse(res["outcome_unknown"])

            run_mcp_session(PR_SERVER, _run_down, use_uv=False)

        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            http_cli = BridgeHttpClient(proc.port, token=token)
            gate = threading.Event()
            with MockPanelWorker(proc.port, token) as worker:
                worker.hold_results(gate)
                st, _, timeout_res = http_cli.post_call("session_info", {}, timeout=0.4)
                self.assertEqual(st, 200)
                self.assertFalse(timeout_res["success"])
                self.assertTrue(timeout_res["outcome_unknown"])
                worker.wait_for_claim(count=1, timeout=2.0)

                async def _run_busy(h):
                    b = await h.call_tool_json("premiere_session_info")
                    self.assertFalse(b["success"])
                    self.assertEqual(b["error"]["code"], "busy")
                    self.assertTrue(b["outcome_unknown"])

                run_mcp_session(PR_SERVER, _run_busy, use_uv=False)
                worker.stop()
                gate.set()

                clr = run_bridge_cli(["--app", "premiere", "--port", str(PR_PORT), "--clear-unknown"])
                self.assertEqual(clr.returncode, 0, clr.stderr)
                self.assertTrue(json.loads(clr.stdout)["cleared"])

            with _PremiereUxpWorker(proc.port, token):
                async def _run_ok(h):
                    ok = await h.call_tool_json("premiere_session_info")
                    self.assertTrue(ok["success"], ok)

                run_mcp_session(PR_SERVER, _run_ok, use_uv=False)

    def test_f5_3_t2_bridge_loop_401_403_terminates_and_preserves_pending(self) -> None:
        """Verify HTTP 401 on /next and HTTP 403 on /result terminate BridgeLoop.start() while preserving pending."""
        res = _run_node_inline(
            r"""
            'use strict';
            const http = require('node:http');
            const path = require('node:path');
            const { BridgeLoop } = require(path.join(process.cwd(), 'premiere', 'uxp-plugin', 'client.js'));

            function runCase(mode) {
              return new Promise((resolve) => {
                const srv = http.createServer((req, res) => {
                  res.setHeader('Content-Type', 'application/json');
                  if (req.url === '/health') return res.end(JSON.stringify({ success: true, app: 'premiere', protocol: 1 }));
                  if (req.url === '/next') {
                    if (mode === 401) { res.statusCode = 401; return res.end(JSON.stringify({ error: { code: 'unauthorized' } })); }
                    return res.end(JSON.stringify({ job: { id: 'j403', operation: 'project_info', args: {}, expires_at: Date.now() / 1000 + 60 } }));
                  }
                  if (req.url === '/result') { res.statusCode = 403; return res.end(JSON.stringify({ error: { code: 'forbidden' } })); }
                });
                srv.listen(0, '127.0.0.1', async () => {
                  const loop = new BridgeLoop({ fetch: globalThis.fetch, dispatch: async () => ({ success: true }) });
                  loop.base = 'http://127.0.0.1:' + srv.address().port;
                  await loop.connect('z'.repeat(40));
                  await loop.start();
                  srv.close();
                  resolve({ running: loop.running, pendingId: loop.pending ? loop.pending.id : null });
                });
              });
            }
            (async () => {
              const r401 = await runCase(401);
              const r403 = await runCase(403);
              console.log(JSON.stringify({ r401, r403 }));
            })();
            """
        )
        self.assertFalse(res["r401"]["running"])
        self.assertFalse(res["r403"]["running"])
        self.assertEqual(res["r403"]["pendingId"], "j403")

    def test_f5_3_t2_bridge_loop_unknown_job_conflicting_result_and_state_write_failed(self) -> None:
        """Verify unknown_job & conflicting_result clear pending while state_write_failed retains pending for retry."""
        res = _run_node_inline(
            r"""
            'use strict';
            const http = require('node:http');
            const path = require('node:path');
            const { BridgeLoop } = require(path.join(process.cwd(), 'premiere', 'uxp-plugin', 'client.js'));

            let calls = 0;
            let posts = 0;
            const srv = http.createServer((req, res) => {
              res.setHeader('Content-Type', 'application/json');
              if (req.url === '/health') return res.end(JSON.stringify({ success: true, app: 'premiere', protocol: 1 }));
              if (req.url === '/next') return res.end(JSON.stringify({ job: { id: 'j_' + (calls + 1), operation: 'project_info', args: {}, expires_at: Date.now() / 1000 + 60 } }));
              if (req.url === '/result') {
                posts++;
                if (posts === 1) return res.end(JSON.stringify({ success: false, error: { code: 'unknown_job' } }));
                if (posts === 2) return res.end(JSON.stringify({ success: false, error: { code: 'conflicting_result' } }));
                if (posts === 3) return res.end(JSON.stringify({ success: false, error: { code: 'state_write_failed' } }));
                return res.end(JSON.stringify({ success: true }));
              }
            });
            srv.listen(0, '127.0.0.1', async () => {
              const loop = new BridgeLoop({ fetch: globalThis.fetch, dispatch: async () => { calls++; return { success: true }; } });
              loop.base = 'http://127.0.0.1:' + srv.address().port;
              await loop.connect('y'.repeat(40));
              await loop.tick(); // unknown_job -> cleared
              const p1 = loop.pending;
              await loop.tick(); // conflicting_result -> cleared
              const p2 = loop.pending;
              let threwSwf = false;
              try { await loop.tick(); } catch (_) { threwSwf = true; } // state_write_failed -> retained
              const p3 = loop.pending ? loop.pending.id : null;
              await loop.tick(); // retry succeeds without re-dispatch
              const p4 = loop.pending;
              srv.close();
              console.log(JSON.stringify({ p1, p2, threwSwf, p3, p4, calls, posts }));
            });
            """
        )
        self.assertIsNone(res["p1"])
        self.assertIsNone(res["p2"])
        self.assertTrue(res["threwSwf"])
        self.assertEqual(res["p3"], "j_3")
        self.assertIsNone(res["p4"])
        self.assertEqual(res["calls"], 3)
        self.assertEqual(res["posts"], 4)

    def test_f5_3_t2_bridge_loop_expired_job_cancelled_and_max_seen_2000(self) -> None:
        """Verify expired job (0 dispatch), stop() mid-poll -> cancelled, and MAX_SEEN=2000 FIFO eviction."""
        res = _run_node_inline(
            r"""
            'use strict';
            const path = require('node:path');
            const { BridgeLoop, MAX_SEEN } = require(path.join(process.cwd(), 'premiere', 'uxp-plugin', 'client.js'));
            const resp = (data) => ({ ok: true, status: 200, json: async () => data });
            (async () => {
              let expCalls = 0;
              const lExp = new BridgeLoop({
                now: () => 100,
                dispatch: async () => { expCalls++; return { success: true }; },
                fetch: async (u) => {
                  if (u.endsWith('/health')) return resp({ success: true, app: 'premiere', protocol: 1 });
                  if (u.endsWith('/next')) return resp({ job: { id: 'exp', operation: 'save_project', args: {}, expires_at: 99 } });
                  throw new Error('offline');
                },
              });
              await lExp.connect('a'.repeat(40));
              try { await lExp.tick(); } catch (_) {}

              let releaseNext;
              let cancelCalls = 0;
              const lCancel = new BridgeLoop({
                dispatch: async () => { cancelCalls++; return { success: true }; },
                fetch: async (u) => {
                  if (u.endsWith('/health')) return resp({ success: true, app: 'premiere', protocol: 1 });
                  if (u.endsWith('/result')) throw new Error('offline');
                  return new Promise((r) => { releaseNext = r; });
                },
              });
              await lCancel.connect('b'.repeat(40));
              const pTick = lCancel.tick();
              while (!releaseNext) await new Promise((r) => setImmediate(r));
              lCancel.stop();
              releaseNext(resp({ job: { id: 'can1', operation: 'save_project', args: {}, expires_at: Date.now() / 1000 + 60 } }));
              try { await pTick; } catch (_) {}

              let n = 0;
              const lSeen = new BridgeLoop({
                now: () => 100,
                dispatch: async () => ({ success: true }),
                fetch: async (u) => {
                  if (u.endsWith('/health')) return resp({ success: true, app: 'premiere', protocol: 1 });
                  if (u.endsWith('/next')) return resp({ job: { id: 's_' + (++n), operation: 'project_info', args: {}, expires_at: 200 } });
                  return resp({ success: true });
                },
              });
              await lSeen.connect('c'.repeat(40));
              for (let i = 0; i < MAX_SEEN + 5; i++) await lSeen.tick();
              console.log(JSON.stringify({
                expCalls,
                expCode: lExp.pending.result.error.code,
                cancelCalls,
                cancelCode: lCancel.pending.result.error.code,
                cancelUnknown: lCancel.pending.result.outcome_unknown,
                seenSize: lSeen.seen.size,
                hasOldest: lSeen.seen.has('s_1'),
                hasNewest: lSeen.seen.has('s_' + (MAX_SEEN + 5)),
              }));
            })();
            """
        )
        self.assertEqual(res["expCalls"], 0)
        self.assertEqual(res["expCode"], "expired")
        self.assertEqual(res["cancelCalls"], 0)
        self.assertEqual(res["cancelCode"], "cancelled")
        self.assertFalse(res["cancelUnknown"])
        self.assertEqual(res["seenSize"], 2000)
        self.assertFalse(res["hasOldest"])
        self.assertTrue(res["hasNewest"])

    def test_f5_3_t2_active_project_switch_before_mutation_aborts_safely(self) -> None:
        """Verify switching active project before mutation aborts with host_error, outcome_unknown=False, and 0 writes."""
        with tempfile.TemporaryDirectory(prefix="pr_switch_") as tmp:
            out_prproj = Path(tmp) / "should_not_exist.prproj"
            with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
                with _PremiereUxpWorker(proc.port, token, options={"switchActiveProjectOnSecondCall": True}):
                    async def _run(h):
                        res = await h.call_tool_json("premiere_save_project", {"path": str(out_prproj)})
                        self.assertFalse(res["success"])
                        self.assertEqual(res["error"]["code"], "host_error")
                        self.assertFalse(res["outcome_unknown"])

                    run_mcp_session(PR_SERVER, _run, use_uv=False)
            self.assertFalse(out_prproj.exists())


# ===========================================================================
# Tier 3 — Cross-Feature Pairwise Integration (4 Tests)
# ===========================================================================


class TestTier3_PremierePairwise(unittest.TestCase):
    TIER = 3

    def test_f5_t3_pair_f5_1_f5_2_synthetic_project_to_r2_timeline_edit(self) -> None:
        """F5.1 + F5.2: Synthetic Color Matte project -> Windows reimport -> create_empty_sequence -> overwrite/move/trim/set_props -> export_frame."""
        with tempfile.TemporaryDirectory(prefix="pr_t3_edit_") as tmp:
            media = Path(tmp) / "Source.mov"
            media.write_bytes(b"MOV")
            frame_jpg = Path(tmp) / "check.jpg"
            with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
                with _PremiereUxpWorker(
                    proc.port,
                    token,
                    options={"includeSynthetic": True, "primaryMediaPath": media.as_posix(), "dedupReimport": True, "mixed": True},
                ):
                    async def _run(h):
                        proj = await h.call_tool_json("premiere_project_info")
                        self.assertTrue(proj["success"], proj)
                        self.assertIsNone(next(i for i in proj["items"] if i["id"] == "matte1")["media_path"])
                        reimp = await h.call_tool_json("premiere_import_media", {"paths": [str(media).replace("/", "\\").upper()]})
                        self.assertTrue(reimp["success"], reimp)
                        seq = await h.call_tool_json("premiere_create_empty_sequence", {"name": "R2Cut"})
                        self.assertTrue(seq["success"], seq)
                        sid = seq["sequence"]["sequence_id"]
                        ov = await h.call_tool_json("premiere_overwrite_clip", {"sequence_id": sid, "project_item_id": "clip1", "track_type": "video", "track_index": 0, "time_seconds": 0.0, "companion_track_index": 0})
                        self.assertTrue(ov["success"], ov)
                        mv = await h.call_tool_json("premiere_move_clip", {"sequence_id": sid, "track_type": "video", "track_index": 0, "clip_index": 0, "new_time_seconds": 2.0})
                        self.assertTrue(mv["success"], mv)
                        tr = await h.call_tool_json("premiere_trim_clip", {"sequence_id": sid, "track_type": "video", "track_index": 0, "clip_index": 0, "end_seconds": 6.0})
                        self.assertTrue(tr["success"], tr)
                        sp = await h.call_tool_json("premiere_set_clip_properties", {"sequence_id": sid, "track_type": "video", "track_index": 0, "clip_index": 0, "opacity": 80.0})
                        self.assertTrue(sp["success"], sp)
                        exp = await h.call_tool_json("premiere_export_frame", {"sequence_id": sid, "output_path": str(frame_jpg)})
                        self.assertTrue(exp["success"], exp)

                    run_mcp_session(PR_SERVER, _run, use_uv=False)

    test_f5_t3_pair_f5_1_f5_2_synthetic_project_to_r2_timeline_edit.FEATURES = ("F5.1", "F5.2")

    def test_f5_t3_pair_f5_2_f5_3_r2_timeout_outcome_unknown_clear_and_resume(self) -> None:
        """F5.2 + F5.3: Held R2 call times out -> health outcome_unknown=True -> busy -> --clear-unknown -> R2 resumes."""
        with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
            gate = threading.Event()
            with MockPanelWorker(proc.port, token) as worker:
                worker.hold_results(gate)
                # Direct HTTP timeout simulation -> bridge wedges in outcome_unknown=True
                http_cli = BridgeHttpClient(proc.port, token=token)
                st, _, r2_res = http_cli.post_call("get_sequence_info", {}, timeout=0.4)
                self.assertEqual(st, 200)
                self.assertTrue(r2_res.get("outcome_unknown"), f"Expected timeout outcome_unknown=True, got: {r2_res}")
                worker.wait_for_claim(count=1, timeout=2.0)
                worker.stop()
                gate.set()

                async def _run_wedged(h):
                    hl = await h.call_tool_json("premiere_health")
                    self.assertTrue(hl["success"], hl)
                    self.assertTrue(hl["outcome_unknown"], hl)
                    busy_res = await h.call_tool_json("premiere_get_sequence_info")
                    self.assertFalse(busy_res["success"], busy_res)
                    self.assertEqual(busy_res["error"]["code"], "busy", busy_res)
                    self.assertTrue(busy_res["outcome_unknown"], busy_res)

                run_mcp_session(PR_SERVER, _run_wedged, use_uv=False)

                clr = run_bridge_cli(["--app", "premiere", "--port", str(PR_PORT), "--clear-unknown"])
                self.assertEqual(clr.returncode, 0, clr.stderr)

            with _PremiereUxpWorker(proc.port, token):
                async def _run_resume(h):
                    seq_info = await h.call_tool_json("premiere_get_sequence_info")
                    self.assertTrue(seq_info["success"], seq_info)

                run_mcp_session(PR_SERVER, _run_resume, use_uv=False)

    test_f5_t3_pair_f5_2_f5_3_r2_timeout_outcome_unknown_clear_and_resume.FEATURES = ("F5.2", "F5.3")

    def test_f5_t3_pair_f5_1_f5_3_main_js_lifecycle_with_real_core_bridge_reconnect(self) -> None:
        """F5.1 + F5.3: Connect via main.js with token -> import_media & save_project through core.bridge -> destroy() cleans up."""
        with tempfile.TemporaryDirectory(prefix="pr_t3_main_") as tmp:
            media = Path(tmp) / "clip.mov"
            media.write_bytes(b"MOV")
            prproj = Path(tmp) / "main_lifecycle.prproj"
            with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
                with _PremiereUxpWorker(proc.port, token):
                    async def _run(h):
                        imp = await h.call_tool_json("premiere_import_media", {"paths": [str(media)]})
                        self.assertTrue(imp["success"], imp)
                        sav = await h.call_tool_json("premiere_save_project", {"path": str(prproj)})
                        self.assertTrue(sav["success"], sav)

                    run_mcp_session(PR_SERVER, _run, use_uv=False)

                # Verify main.js connect + teardown against the same real core.bridge port
                main_res = _run_node_inline(
                    r"""
                    'use strict';
                    const fs = require('node:fs');
                    const path = require('node:path');
                    const vm = require('node:vm');
                    const cfg = JSON.parse(process.argv[2]);
                    const { BridgeLoop } = require(path.join(cfg.root, 'premiere', 'uxp-plugin', 'client.js'));
                    const elements = new Map();
                    for (const id of ['connect', 'disconnect', 'token', 'status']) {
                      elements.set(id, { id, value: '', textContent: '', disabled: id === 'disconnect', listeners: {}, addEventListener(e, fn) { this.listeners[e] = fn; } });
                    }
                    let setupObj, loopInst;
                    vm.runInNewContext(fs.readFileSync(path.join(cfg.root, 'premiere', 'uxp-plugin', 'main.js'), 'utf8'), {
                      document: { getElementById: (id) => elements.get(id) },
                      fetch: globalThis.fetch,
                      setTimeout, clearTimeout, AbortSignal, AbortController,
                      require(name) {
                        if (name === 'premierepro') return {};
                        if (name === 'fs') return { lstat: async () => null };
                        if (name === './dispatcher.js') return { createDispatcher: () => async () => ({ success: true }) };
                        if (name === './client.js') return { BridgeLoop: class extends BridgeLoop { constructor(o) { super(o); this.base = 'http://127.0.0.1:' + cfg.port; loopInst = this; } } };
                        if (name === 'uxp') return { host: { version: '26.0.1' }, entrypoints: { setup: (s) => { setupObj = s; } } };
                        throw new Error(name);
                      },
                    });
                    (async () => {
                      elements.get('token').value = cfg.token;
                      await elements.get('connect').listeners.click();
                      const tokCleared = elements.get('token').value === '';
                      const running = loopInst.running;
                      setupObj.plugin.destroy();
                      console.log(JSON.stringify({ tokCleared, running, stopped: !loopInst.running }));
                    })();
                    """,
                    {"root": str(ROOT), "port": proc.port, "token": token},
                )
                self.assertTrue(main_res["tokCleared"])
                self.assertTrue(main_res["running"])
                self.assertTrue(main_res["stopped"])
            self.assertTrue(prproj.is_file())

    test_f5_t3_pair_f5_1_f5_3_main_js_lifecycle_with_real_core_bridge_reconnect.FEATURES = ("F5.1", "F5.3")

    def test_f5_t3_pair_f5_1_f5_2_f5_3_full_rough_cut_assembly_and_visual_export(self) -> None:
        """F5.1 + F5.2 + F5.3: Full rough-cut pipeline via uv run --script premiere/server.py through core.bridge."""
        with tempfile.TemporaryDirectory(prefix="pr_t3_roughcut_") as tmp:
            media = Path(tmp) / "A_Roll.mov"
            media.write_bytes(b"MOV_AROLL")
            epr = Path(tmp) / "hd.epr"
            epr.write_bytes(b"EPR_HD")
            frame_jpg = Path(tmp) / "frame.jpg"
            out_mp4 = Path(tmp) / "roughcut.mp4"
            prproj = Path(tmp) / "roughcut.prproj"

            with _pr_bridge_ctx(port=PR_PORT) as (proc, token):
                with _PremiereUxpWorker(proc.port, token, options={"mixed": True}):
                    async def _run(h):
                        self.assertTrue((await h.call_tool_json("premiere_session_info"))["success"])
                        b = await h.call_tool_json("premiere_create_bin", {"name": "Selects"})
                        self.assertTrue(b["success"], b)
                        imp = await h.call_tool_json("premiere_import_media", {"paths": [str(media)], "bin_name": "Selects"})
                        self.assertTrue(imp["success"], imp)
                        cid = imp["imported"][0]["id"]
                        seq = await h.call_tool_json("premiere_create_sequence", {"name": "RoughCut", "item_node_ids": [cid]})
                        self.assertTrue(seq["success"], seq)
                        sid = seq["sequence"]["sequence_id"]
                        ins = await h.call_tool_json("premiere_insert_clip", {"sequence_id": sid, "project_item_id": cid, "track_type": "video", "track_index": 0, "time_seconds": 0.0, "companion_track_index": 0})
                        self.assertTrue(ins["success"], ins)
                        tr = await h.call_tool_json("premiere_trim_clip", {"sequence_id": sid, "track_type": "video", "track_index": 0, "clip_index": 0, "end_seconds": 4.0})
                        self.assertTrue(tr["success"], tr)
                        sp = await h.call_tool_json("premiere_set_clip_properties", {"sequence_id": sid, "track_type": "video", "track_index": 0, "clip_index": 0, "opacity": 90.0})
                        self.assertTrue(sp["success"], sp)
                        fr = await h.call_tool_json("premiere_export_frame", {"sequence_id": sid, "output_path": str(frame_jpg)})
                        self.assertTrue(fr["success"], fr)
                        ex = await h.call_tool_json("premiere_export_sequence", {"sequence_id": sid, "output_path": str(out_mp4), "preset_path": str(epr)})
                        self.assertTrue(ex["success"], ex)
                        sv = await h.call_tool_json("premiere_save_project", {"path": str(prproj)})
                        self.assertTrue(sv["success"], sv)
                        hl = await h.call_tool_json("premiere_health")
                        self.assertTrue(hl["success"], hl)

                    run_mcp_session(PR_SERVER, _run, use_uv=True, timeout=90.0)

    test_f5_t3_pair_f5_1_f5_2_f5_3_full_rough_cut_assembly_and_visual_export.FEATURES = ("F5.1", "F5.2", "F5.3")


if __name__ == "__main__":
    unittest.main()
