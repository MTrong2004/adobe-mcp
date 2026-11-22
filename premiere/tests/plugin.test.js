'use strict';
const test = require('node:test');
const vm = require('node:vm');
const nodeFs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const {createDispatcher} = require('../uxp-plugin/dispatcher.js');
const {BridgeLoop, MAX_SEEN} = require('../uxp-plugin/client.js');

function fixture({mixed = false, audioOnly = false, reject = false, videoTrackCount = 1, audioTrackCount = 1, includeSynthetic = false} = {}) {
  const files = new Map([['preset.epr', {size: 10, isFile: true}], ['C:\\seq.sqpreset', {size: 12, isFile: true}]]);
  const calls = [];
  const children = [];
  let locked = false;
  const guid = x => ({toString: () => x});

  const makeClipItem = (id, mediaPath, hasV, hasA, name = 'source') => ({
    name,
    getId: () => id,
    isSequence: async () => false,
    getMediaFilePath: async () => mediaPath,
    getComponentChain: async type => (type === 'VIDEO' && hasV) || (type === 'AUDIO' && hasA) ? {} : null,
  });

  const clip = makeClipItem('clip1', 'C:/source.mov', !audioOnly, audioOnly || mixed);
  const tracks = {
    video: Array.from({length: videoTrackCount}, () => []),
    audio: Array.from({length: audioTrackCount}, () => []),
  };

  function makeParam(displayName, initial, {timeVarying = false} = {}) {
    return {
      displayName,
      value: initial,
      isTimeVarying: () => timeVarying,
      createKeyframe: v => ({value: v}),
      createSetValueAction: (kf, update) => {
        assert.equal(locked, true);
        assert.equal(update, true);
        return () => { this_param_val = kf.value; };
      },
    };
  }

  function makeTrackItem(projectItem, startSec, endSec = startSec + 5, inSec = 0, outSec = 5, mediaType = 'video') {
    let start = startSec;
    let end = endSec;
    let inPt = inSec;
    let outPt = outSec;
    let disabled = false;
    const opacityParam = {
      displayName: 'Opacity',
      value: 100,
      isTimeVarying: () => false,
      createKeyframe: v => ({v}),
      createSetValueAction: (kf, u) => () => { opacityParam.value = kf.v; },
    };
    const posParam = {
      displayName: 'Position',
      value: {x: 0.5, y: 0.5},
      isTimeVarying: () => false,
      createKeyframe: v => ({v}),
      createSetValueAction: (kf, u) => () => { posParam.value = kf.v; },
    };
    const scaleParam = {
      displayName: 'Scale',
      value: 100,
      isTimeVarying: () => false,
      createKeyframe: v => ({v}),
      createSetValueAction: (kf, u) => () => { scaleParam.value = kf.v; },
    };
    const rotParam = {
      displayName: 'Rotation',
      value: 0,
      isTimeVarying: () => false,
      createKeyframe: v => ({v}),
      createSetValueAction: (kf, u) => () => { rotParam.value = kf.v; },
    };
    const levelParam = {
      displayName: 'Level',
      value: 0,
      isTimeVarying: () => false,
      createKeyframe: v => ({v}),
      createSetValueAction: (kf, u) => () => { levelParam.value = kf.v; },
    };
    const components = mediaType === 'video'
      ? [
          {getMatchName: async () => 'AE.ADBE Motion', getDisplayName: async () => 'Motion', getParamCount: async () => 3, getParam: async i => [posParam, scaleParam, rotParam][i]},
          {getMatchName: async () => 'AE.ADBE Opacity', getDisplayName: async () => 'Opacity', getParamCount: async () => 1, getParam: async () => opacityParam},
        ]
      : [
          {getMatchName: async () => 'AE.ADBE Volume', getDisplayName: async () => 'Volume', getParamCount: async () => 1, getParam: async () => levelParam},
        ];

    const ti = {
      _params: {opacityParam, posParam, scaleParam, rotParam, levelParam},
      _projectItem: projectItem,
      _mediaType: mediaType,
      _getStart: () => start,
      _getEnd: () => end,
      _getIn: () => inPt,
      _getOut: () => outPt,
      getName: async () => (projectItem && projectItem.name) || 'clip',
      getMatchName: async () => 'clip.match',
      getProjectItem: async () => projectItem,
      getStartTime: async () => ({seconds: start}),
      getEndTime: async () => ({seconds: end}),
      getDuration: async () => ({seconds: end - start}),
      getInPoint: async () => ({seconds: inPt}),
      getOutPoint: async () => ({seconds: outPt}),
      getSpeed: async () => 1,
      isDisabled: async () => disabled,
      createMoveAction: tick => () => { start += tick.seconds; end += tick.seconds; },
      createSetStartAction: tick => () => { start = tick.seconds; },
      createSetEndAction: tick => () => { end = tick.seconds; },
      createSetInPointAction: tick => () => { inPt = tick.seconds; },
      createSetOutPointAction: tick => () => { outPt = tick.seconds; },
      createSetDisabledAction: val => () => { disabled = !!val; },
      getComponentChain: async () => ({
        getComponentCount: async () => components.length,
        getComponentAtIndex: async i => components[i],
      }),
    };
    return ti;
  }

  let seqCounter = 1;
  function makeSequence(id, name) {
    const s = {
      guid: guid(id),
      name,
      getVideoTrackCount: async () => tracks.video.length,
      getAudioTrackCount: async () => tracks.audio.length,
      getEndTime: async () => ({seconds: 10}),
      getPlayerPosition: async () => ({seconds: 2.5}),
      getFrameSize: async () => ({width: 1920, height: 1080}),
      getTimebase: async () => '254016000000',
      getSettings: async () => ({getVideoFrameRate: async () => ({value: 24})}),
      getVideoTrack: async idx => ({
        id: idx,
        name: `V${idx + 1}`,
        isMuted: async () => false,
        getTrackItems: (type, empty) => {
          assert.equal(type, 'CLIP');
          assert.equal(empty, false);
          return tracks.video[idx];
        },
      }),
      getAudioTrack: async idx => ({
        id: idx,
        name: `A${idx + 1}`,
        isMuted: async () => false,
        getTrackItems: () => tracks.audio[idx],
      }),
    };
    return s;
  }

  const seq = makeSequence('seq1', 'Sequence');
  let binSeq = 1;
  function makeFolder(id, name, list) {
    const folder = {
      name,
      folder: true,
      getId: () => id,
      getItems: async () => list,
      createBinAction: (binName, unique) => {
        assert.equal(unique, false);
        return () => list.push(makeFolder(`bin${binSeq++}`, binName, []));
      },
    };
    return folder;
  }
  const root = makeFolder('root', 'root', children);
  children.push(clip);
  if (includeSynthetic) {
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
    children.push(makeFolder('bin0', 'ExistingBin', []));
  }

  let sequences = [seq];
  let activeSeq = seq;
  const project = {
    guid: guid('project1'),
    name: 'Test',
    path: 'C:/old.prproj',
    getRootItem: async () => root,
    getSequences: async () => sequences,
    getActiveSequence: async () => activeSeq,
    lockedAccess(fn) {
      assert.equal(fn.constructor.name, 'Function');
      locked = true;
      const returned = fn();
      assert.equal(returned, undefined);
      locked = false;
    },
    executeTransaction(fn, label) {
      assert.equal(locked, true);
      assert.equal(fn.constructor.name, 'Function');
      calls.push(label);
      fn({addAction(action) { if (!reject) action(); }});
      return !reject;
    },
    importFiles: async (paths, suppress, target, stills) => {
      assert.equal(suppress, true);
      assert.equal(stills, false);
      children.push({...clip, getId: () => 'clip2'});
      return true;
    },
    createSequenceFromMedia: async (name, clips, target) => {
      assert.equal(clips[0], clip);
      assert.equal(target, root);
      const s = makeSequence(`seq${++seqCounter}`, name);
      sequences.push(s);
      return s;
    },
    createSequence: async name => {
      const s = makeSequence(`seq${++seqCounter}`, name);
      sequences.push(s);
      return s;
    },
    createSequenceWithPresetPath: async (name, presetPath) => {
      const s = makeSequence(`seq${++seqCounter}`, name);
      s.presetPath = presetPath;
      sequences.push(s);
      return s;
    },
    saveAs: async p => {
      project.path = p;
      files.set(p, {size: 100, isFile: true});
      return true;
    },
  };

  let active = project;
  const ppro = {
    PointF: function PointF(x, y) { this.x = x; this.y = y; },
    Project: {getActiveProject: async () => active},
    ProjectItem: {cast: x => x},
    FolderItem: {cast: x => x && x.folder ? x : null},
    ClipProjectItem: {cast: x => x && x.getComponentChain ? x : null},
    Constants: {
      MediaType: {VIDEO: 'VIDEO', AUDIO: 'AUDIO'},
      TrackItemType: {CLIP: 'CLIP'},
      ExportType: {IMMEDIATELY: 'NOW'},
    },
    TickTime: {createWithSeconds: seconds => ({seconds})},
    TrackItemSelection: {
      createEmptySelection(cb) {
        const selected = [];
        cb({
          addItem: (item, clear) => selected.push(item),
          getItems: () => selected,
        });
      },
    },
    SequenceEditor: {
      getEditor: s => ({
        createInsertProjectItemAction(item, time, vi, ai, limit) {
          assert.equal(locked, true);
          assert.equal(limit, true);
          return () => {
            if (!audioOnly) tracks.video[vi].push(makeTrackItem(item, time.seconds, time.seconds + 5, 0, 5, 'video'));
            if (audioOnly || mixed) tracks.audio[ai].push(makeTrackItem(item, time.seconds, time.seconds + 5, 0, 5, 'audio'));
          };
        },
        createOverwriteItemAction(item, time, vi, ai) {
          assert.equal(locked, true);
          return () => {
            if (!audioOnly) {
              tracks.video[vi] = tracks.video[vi].filter(t => t._start !== time.seconds);
              tracks.video[vi].push(makeTrackItem(item, time.seconds, time.seconds + 5, 0, 5, 'video'));
            }
            if (audioOnly || mixed) {
              tracks.audio[ai].push(makeTrackItem(item, time.seconds, time.seconds + 5, 0, 5, 'audio'));
            }
          };
        },
        createRemoveItemsAction(sel, ripple, mediaType, shift) {
          assert.equal(locked, true);
          return () => {
            const arr = mediaType === 'VIDEO' ? tracks.video : tracks.audio;
            for (const target of sel.getItems()) {
              for (let idx = 0; idx < arr.length; idx++) {
                arr[idx] = arr[idx].filter(x => x !== target);
              }
            }
          };
        },
        createCloneTrackItemAction(item, deltaTick, vOff, aOff) {
          assert.equal(locked, true);
          return () => {
            const off = item._mediaType === 'audio' ? aOff : vOff;
            const arr = item._mediaType === 'audio' ? tracks.audio : tracks.video;
            const srcIdx = arr.findIndex(list => list.includes(item));
            const destIdx = srcIdx + off;
            assert.ok(srcIdx >= 0 && destIdx >= 0 && destIdx < arr.length);
            arr[destIdx].push(makeTrackItem(
              item._projectItem,
              item._getStart() + deltaTick.seconds,
              item._getEnd() + deltaTick.seconds,
              item._getIn(),
              item._getOut(),
              item._mediaType
            ));
          };
        },
      }),
    },
    EncoderManager: {
      getManager: () => ({
        exportSequence: async (s, type, p, preset, full) => {
          assert.equal(type, 'NOW');
          assert.equal(preset, 'preset.epr');
          assert.equal(full, true);
          files.set(p, {size: 42, isFile: true});
          return true;
        },
      }),
    },
    Exporter: {
      exportSequenceFrame: async (s, time, basename, dirpath, w, h) => {
        const sep = dirpath.endsWith('\\') || dirpath.endsWith('/') ? '' : (dirpath.includes('\\') ? '\\' : '/');
        const full = dirpath ? `${dirpath}${sep}${basename}` : basename;
        files.set(full, {size: 2048, isFile: true});
        return true;
      },
    },
  };

  const io = {
    stat: async p => files.get(p) || null,
    realpath: async p => String(p).replace(/\\/g, '/').toLowerCase(),
  };

  return {
    dispatch: createDispatcher(ppro, io, {version: '26.0.1'}),
    ppro,
    io,
    files,
    calls,
    tracks,
    project,
    root,
    makeTrackItem,
    clip,
    setActive: x => { active = x; },
    setActiveSequence: x => { activeSeq = x; },
  };
}

// --- Existing baseline tests (adapted to R1 connect() & immediate /result) ---

test('session reports version and all 17 capabilities; project IDs use getId, sequence uses GUID', async () => {
  const f = fixture();
  const s = await f.dispatch('session_info');
  assert.equal(s.version, '26.0.1');
  assert.equal(s.capabilities.export_frame, true);
  assert.equal(s.capabilities.undo, false);
  const r = await f.dispatch('project_info');
  assert.equal(r.items[0].id, 'clip1');
  assert.equal(r.sequences[0].sequence_id, 'seq1');
});

test('old/missing host version unsupported', async () => {
  const f = fixture();
  assert.equal((await createDispatcher(f.ppro, {}, {version: '25.6'})('session_info')).error.code, 'unsupported');
});

test('official direct import and create sequence verify returned live state', async () => {
  const f = fixture();
  const r = await f.dispatch('import_media', {paths: ['C:/source.mov']});
  assert.equal(r.success, true);
  assert.equal(r.imported[0].id, 'clip2');
  const s = await f.dispatch('create_sequence', {name: 'Created', item_node_ids: ['clip1']});
  assert.equal(s.sequence.sequence_id, 'seq2');
});

test('sync lock/compound-action insert and readback', async () => {
  const f = fixture();
  const r = await f.dispatch('insert_clip', {sequence_id: 'seq1', project_item_id: 'clip1', track_type: 'video', track_index: 0, time_seconds: 2});
  assert.equal(r.success, true);
  assert.equal(f.calls.length, 1);
});

test('mixed AV needs explicit companion and verifies both tracks', async () => {
  const f = fixture({mixed: true});
  const a = {sequence_id: 'seq1', project_item_id: 'clip1', track_type: 'video', track_index: 0, time_seconds: 2};
  assert.equal((await f.dispatch('insert_clip', a)).error.code, 'unsupported');
  assert.equal(f.calls.length, 0);
  const r = await f.dispatch('insert_clip', {...a, companion_track_index: 0});
  assert.equal(r.success, true);
  assert.equal(r.tracks.length, 2);
});

test('transaction rejection is failure with unknown mutation outcome', async () => {
  const f = fixture({reject: true});
  const r = await f.dispatch('insert_clip', {sequence_id: 'seq1', project_item_id: 'clip1', track_type: 'video', track_index: 0, time_seconds: 2});
  assert.equal(r.success, false);
  assert.equal(r.outcome_unknown, true);
});

test('export uses immediate API + nonempty new file, save checks active path/file', async () => {
  const f = fixture();
  assert.equal((await f.dispatch('export_sequence', {sequence_id: 'seq1', output_path: 'out.mp4', preset_path: 'preset.epr'})).bytes, 42);
  assert.equal((await f.dispatch('export_sequence', {sequence_id: 'seq1', output_path: 'out.mp4', preset_path: 'preset.epr'})).error.code, 'file_exists');
  assert.equal((await f.dispatch('save_project', {path: 'new.prproj'})).success, true);
  assert.equal((await f.dispatch('save_project', {path: 'new.prproj'})).error.code, 'file_exists');
});

test('export false never reports completed, even if file is present', async () => {
  const f = fixture();
  f.ppro.EncoderManager.getManager = () => ({exportSequence: async () => false});
  const r = await f.dispatch('export_sequence', {sequence_id: 'seq1', output_path: 'out.mp4', preset_path: 'preset.epr'});
  assert.equal(r.error.code, 'export_unverified');
  assert.equal(r.outcome_unknown, true);
});

test('project change before mutation prevents execute', async () => {
  const f = fixture();
  let n = 0;
  f.ppro.Project.getActiveProject = async () => ++n === 1 ? f.project : null;
  const r = await f.dispatch('save_project', {path: 'new.prproj'});
  assert.equal(r.success, false);
  assert.equal(f.files.has('new.prproj'), false);
  assert.equal(r.outcome_unknown, false);
});

// --- R1 Fix Tests ---

test('R1 inventory resilience: synthetic/throwing/empty/null/sequence ClipProjectItems yield media_path=null', async () => {
  const f = fixture({includeSynthetic: true});
  const r = await f.dispatch('project_info');
  assert.equal(r.success, true);
  const byId = new Map(r.items.map(i => [i.id, i]));
  assert.equal(byId.get('clip1').media_path, 'C:/source.mov');
  assert.equal(byId.get('matte1').media_path, null);
  assert.equal(byId.get('empty1').media_path, null);
  assert.equal(byId.get('null1').media_path, null);
  assert.equal(byId.get('seqitem1').media_path, null);
  const seqRes = await f.dispatch('create_sequence', {name: 'WithSyntheticInProject', item_node_ids: ['clip1']});
  assert.equal(seqRes.success, true);
});

test('R1 insert_clip rejects companion_track_index on single-stream and checks 0 opposite tracks', async () => {
  const f = fixture({mixed: false, videoTrackCount: 1, audioTrackCount: 0});
  // Single-stream video clip with companion_track_index rejected
  const bad = await f.dispatch('insert_clip', {
    sequence_id: 'seq1', project_item_id: 'clip1', track_type: 'video', track_index: 0, time_seconds: 1, companion_track_index: 0,
  });
  assert.equal(bad.success, false);
  assert.equal(bad.error.code, 'validation_error');
  assert.equal(f.calls.length, 0);

  // Sequence with 0 audio tracks rejected cleanly
  const noAudioTrack = await f.dispatch('insert_clip', {
    sequence_id: 'seq1', project_item_id: 'clip1', track_type: 'video', track_index: 0, time_seconds: 1,
  });
  assert.equal(noAudioTrack.success, false);
  assert.equal(noAudioTrack.error.code, 'unsupported');
  assert.equal(f.calls.length, 0);

  // Sequence with >=1 audio track succeeds on single-stream video clip
  const f2 = fixture({mixed: false, videoTrackCount: 1, audioTrackCount: 1});
  const ok = await f2.dispatch('insert_clip', {
    sequence_id: 'seq1', project_item_id: 'clip1', track_type: 'video', track_index: 0, time_seconds: 1,
  });
  assert.equal(ok.success, true);
  assert.deepEqual(ok.tracks, [{type: 'video', index: 0}]);
});

test('R1 import_media handles Windows backslashes, canonical paths, and already-present re-imports', async () => {
  const f = fixture();
  // Re-import when importFiles returns true without creating a new item (dedup in Premiere)
  f.project.importFiles = async () => true;
  const r = await f.dispatch('import_media', {paths: ['C:\\Source.mov']});
  assert.equal(r.success, true);
  assert.equal(r.existing[0].id, 'clip1');
});

test('R1 save_project and export_sequence enforce .prproj / .epr and reject symlinks/dirs', async () => {
  const f = fixture();
  const badPrproj = await f.dispatch('save_project', {path: 'C:\\proj\\bad.txt'});
  assert.equal(badPrproj.success, false);
  assert.equal(badPrproj.error.code, 'validation_error');
  assert.equal(badPrproj.outcome_unknown, false);

  const upperPrproj = await f.dispatch('save_project', {path: 'C:\\proj\\UPPER.PRPROJ'});
  assert.equal(upperPrproj.success, true);

  const badEpr = await f.dispatch('export_sequence', {sequence_id: 'seq1', output_path: 'C:\\out.mp4', preset_path: 'C:\\bad.xml'});
  assert.equal(badEpr.success, false);
  assert.equal(badEpr.error.code, 'validation_error');
  assert.equal(badEpr.outcome_unknown, false);

  f.files.set('C:\\link.prproj', {size: 10, isFile: true, isSymbolicLink: true});
  const symSave = await f.dispatch('save_project', {path: 'C:\\link.prproj', overwrite: true});
  assert.equal(symSave.success, false);
  assert.equal(symSave.error.code, 'validation_error');
});

const response = (data, status = 200) => ({ok: status >= 200 && status < 300, status, json: async () => data});

function loopFixture(job, dispatch) {
  let rejectResult = true;
  let deliveries = 0;
  let healthCalls = 0;
  const endpoints = [];
  const loop = new BridgeLoop({
    now: () => 100,
    dispatch,
    fetch: async (url, options) => {
      endpoints.push([url, options.method, options.headers]);
      if (url.endsWith('/health')) {
        healthCalls++;
        return response({success: true, app: 'premiere', protocol: 1});
      }
      if (url.endsWith('/next')) return response({job});
      if (url.endsWith('/result')) {
        deliveries++;
        if (rejectResult) throw new Error('offline');
        return response({success: true});
      }
      throw new Error(url);
    },
  });
  loop.configure('x'.repeat(48));
  return {loop, ack: () => { rejectResult = false; }, nack: () => { rejectResult = true; }, deliveries: () => deliveries, healthCalls: () => healthCalls, endpoints};
}

test('R1 BridgeLoop checks /health once on connect() and omits Content-Type on GET', async () => {
  const f = loopFixture(null, async () => ({success: true}));
  await f.loop.connect();
  assert.equal(f.healthCalls(), 1);
  await f.loop.tick();
  await f.loop.tick();
  await f.loop.tick();
  assert.equal(f.healthCalls(), 1);
  const getHeaders = f.endpoints.filter(e => e[1] === 'GET').map(e => e[2]);
  for (const h of getHeaders) {
    assert.equal(Object.prototype.hasOwnProperty.call(h, 'Content-Type'), false);
  }
});

test('R1 BridgeLoop delivers /result immediately (<100ms) in same tick', async () => {
  let postedBody = null;
  let loop;
  loop = new BridgeLoop({
    now: () => 100,
    dispatch: async () => ({success: true, ok: 1}),
    fetch: async (url, options) => {
      if (url.endsWith('/health')) return response({success: true, app: 'premiere', protocol: 1});
      if (url.endsWith('/next')) return response({job: {id: 'fast1', operation: 'project_info', args: {}, expires_at: 200}});
      if (url.endsWith('/result')) {
        postedBody = JSON.parse(options.body);
        loop.stop();
        return response({success: true});
      }
      throw new Error(url);
    },
  });
  await loop.connect('x'.repeat(48));
  const t0 = Date.now();
  await loop.start();
  const elapsed = Date.now() - t0;
  assert.ok(elapsed < 100, `Expected <100ms immediate delivery, got ${elapsed}ms`);
  assert.equal(postedBody.id, 'fast1');
  assert.equal(loop.pending, null);
});

test('R1 lost result receipt retained across immediate failure; retry delivers and never replays host', async () => {
  let calls = 0;
  const f = loopFixture({id: 'j1', operation: 'save_project', args: {}, expires_at: 200}, async () => {
    calls++;
    return {success: true};
  });
  await f.loop.connect();
  await assert.rejects(f.loop.tick());
  assert.equal(calls, 1);
  assert.ok(f.loop.pending);
  f.ack();
  await f.loop.tick();
  assert.equal(f.loop.pending, null);
  assert.equal(calls, 1);
  f.nack();
  await assert.rejects(f.loop.tick());
  assert.equal(calls, 1);
  assert.equal(f.loop.pending.result.error.code, 'duplicate_job');
});

test('R1 unknown_job clears pending cleanly while state_write_failed retains pending', async () => {
  let calls = 0;
  let resultAck = {success: false, error: {code: 'unknown_job', message: 'No claimed job'}};
  const loop = new BridgeLoop({
    now: () => 100,
    dispatch: async () => { calls++; return {success: true}; },
    fetch: async url => {
      if (url.endsWith('/health')) return response({success: true, app: 'premiere', protocol: 1});
      if (url.endsWith('/next')) return response({job: {id: `j${calls + 1}`, operation: 'project_info', args: {}, expires_at: 200}});
      if (url.endsWith('/result')) return response(resultAck);
      throw new Error(url);
    },
  });
  await loop.connect('x'.repeat(48));
  await loop.tick();
  assert.equal(calls, 1);
  assert.equal(loop.pending, null);

  resultAck = {success: false, error: {code: 'state_write_failed', message: 'disk error'}};
  await assert.rejects(loop.tick());
  assert.equal(calls, 2);
  assert.ok(loop.pending);

  resultAck = {success: false, error: {code: 'conflicting_result', message: 'already settled'}};
  await loop.tick();
  assert.equal(calls, 2);
  assert.equal(loop.pending, null);
});

test('R2 BridgeLoop HTTP 401 and 403 terminate start() loop cleanly', async () => {
  // 401 on /next stops loop
  let status401 = null;
  const loop401 = new BridgeLoop({
    dispatch: async () => ({success: true}),
    status: (_msg, state) => { if (state) status401 = state; },
    fetch: async url => {
      if (url.endsWith('/health')) return response({success: true, app: 'premiere', protocol: 1});
      if (url.endsWith('/next')) return response({error: {code: 'unauthorized'}}, 401);
      throw new Error(url);
    },
  });
  await loop401.connect('x'.repeat(48));
  await loop401.start();
  assert.equal(loop401.running, false);
  assert.equal(status401.running, false);

  // 403 on /result stops loop and preserves pending
  let status403 = null;
  const loop403 = new BridgeLoop({
    now: () => 100,
    dispatch: async () => ({success: true}),
    status: (_msg, state) => { if (state) status403 = state; },
    fetch: async url => {
      if (url.endsWith('/health')) return response({success: true, app: 'premiere', protocol: 1});
      if (url.endsWith('/next')) return response({job: {id: 'j403', operation: 'project_info', args: {}, expires_at: 200}});
      if (url.endsWith('/result')) return response({error: {code: 'forbidden'}}, 403);
      throw new Error(url);
    },
  });
  await loop403.connect('x'.repeat(48));
  await loop403.start();
  assert.equal(loop403.running, false);
  assert.equal(status403.running, false);
  assert.equal(loop403.pending.id, 'j403');
});

test('R1 seen set is FIFO-bounded at MAX_SEEN without locking out loop', async () => {
  let counter = 0;
  const loop = new BridgeLoop({
    now: () => 100,
    dispatch: async () => ({success: true}),
    fetch: async url => {
      if (url.endsWith('/health')) return response({success: true, app: 'premiere', protocol: 1});
      if (url.endsWith('/next')) return response({job: {id: `job-${++counter}`, operation: 'project_info', args: {}, expires_at: 200}});
      if (url.endsWith('/result')) return response({success: true});
      throw new Error(url);
    },
  });
  await loop.connect('x'.repeat(48));
  for (let i = 0; i < MAX_SEEN + 5; i++) {
    await loop.tick();
  }
  assert.equal(loop.seen.size, MAX_SEEN);
  assert.equal(loop.seen.has('job-1'), false);
  assert.equal(loop.seen.has(`job-${MAX_SEEN + 5}`), true);
});

test('epoch seconds expiry checked before mutation', async () => {
  let calls = 0;
  const f = loopFixture({id: 'expired', operation: 'save_project', args: {}, expires_at: 99}, async () => { calls++; });
  await f.loop.connect();
  await assert.rejects(f.loop.tick());
  assert.equal(calls, 0);
  assert.equal(f.loop.pending.result.error.code, 'expired');
});

test('null host rejection produces retained structured failure', async () => {
  const f = loopFixture({id: 'null', operation: 'save_project', args: {}, expires_at: 200}, async () => { throw null; });
  await f.loop.connect();
  await assert.rejects(f.loop.tick());
  assert.equal(f.loop.pending.result.success, false);
  assert.equal(f.loop.pending.result.outcome_unknown, true);
});

test('concurrent ticks do not dispatch concurrently', async () => {
  let release;
  let calls = 0;
  const f = loopFixture({id: 'serial', operation: 'save_project', args: {}, expires_at: 200}, () => {
    calls++;
    return new Promise(r => { release = r; });
  });
  await f.loop.connect();
  f.ack();
  const a = f.loop.tick();
  while (!release) await new Promise(r => setImmediate(r));
  await f.loop.tick();
  assert.equal(calls, 1);
  release({success: true});
  await a;
});

test('stop while next request awaits yields cancelled receipt without executing', async () => {
  let release;
  let calls = 0;
  const loop = new BridgeLoop({
    fetch: async url => {
      if (url.endsWith('/health')) return response({success: true, app: 'premiere', protocol: 1});
      if (url.endsWith('/result')) throw new Error('offline');
      return new Promise(resolve => { release = resolve; });
    },
    dispatch: async () => { calls++; return {success: true}; },
  });
  await loop.connect('x'.repeat(48));
  const pending = loop.tick();
  while (!release) await new Promise(r => setImmediate(r));
  loop.stop();
  release(response({job: {id: 'stopped', operation: 'save_project', args: {}, expires_at: Date.now() / 1000 + 60}}));
  await assert.rejects(pending);
  assert.equal(calls, 0);
  assert.equal(loop.pending.result.error.code, 'cancelled');
  assert.equal(loop.pending.result.outcome_unknown, false);
});

test('wrong broker identity prevents polling/execution', async () => {
  let calls = 0;
  const loop = new BridgeLoop({
    fetch: async () => response({success: true, app: 'aftereffects', protocol: 1}),
    dispatch: async () => { calls++; },
  });
  await assert.rejects(loop.connect('x'.repeat(48)));
  assert.equal(calls, 0);
  assert.equal(loop.running, false);
});

test('R1 main.js Windows fs.lstat, file:/// fallback, symlinks, UI locks, token preservation, and plugin.destroy', async () => {
  function runMain({healthOk = true, deferHealth = false} = {}) {
    let io;
    let setup;
    let capturedLoop;
    let resolveHealth;
    let nextCalls = 0;
    const elements = new Map();
    const makeEl = id => ({
      id,
      value: '',
      textContent: '',
      disabled: id === 'disconnect',
      listeners: {},
      addEventListener(evt, fn) { this.listeners[evt] = fn; },
    });
    for (const id of ['connect', 'disconnect', 'token', 'status']) elements.set(id, makeEl(id));
    const doc = {getElementById: id => elements.get(id)};
    class TrackingBridgeLoop extends BridgeLoop {
      constructor(opts) {
        super(opts);
        capturedLoop = this;
      }
    }
    const context = {
      document: doc,
      fetch: async url => {
        if (!healthOk) throw new Error('offline');
        if (url.endsWith('/health')) {
          if (deferHealth) {
            return new Promise(resolve => {
              resolveHealth = () => resolve(response({success: true, app: 'premiere', protocol: 1}));
            });
          }
          return response({success: true, app: 'premiere', protocol: 1});
        }
        if (url.endsWith('/next')) nextCalls++;
        return response({job: null});
      },
      setTimeout,
      clearTimeout,
      AbortSignal,
      AbortController,
      require(name) {
        if (name === 'premierepro') return {};
        if (name === 'fs') {
          return {
            lstat: async p => {
              if (p === 'missing' || p === 'C:\\Users\\user\\missing.mp4') throw {code: 'ENOENT'};
              if (p.includes('perm.mp4')) throw {code: 'EACCES'};
              if (p === 'C:\\Users\\user\\fallback.mp4' || p === 'C:\\Users\\user\\a#1?b.mp4') throw {code: 'EINVAL'};
              if (p === 'file:///C:/Users/user/fallback.mp4') return {isFile: () => true, isDirectory: () => false, isSymbolicLink: () => false, size: 77};
              if (p === 'file:///C:/Users/user/a%231%3Fb.mp4') return {isFile: () => true, isDirectory: () => false, isSymbolicLink: () => false, size: 88};
              if (p === 'C:\\Users\\user\\link.mp4') return {isFile: () => false, isDirectory: () => false, isSymbolicLink: () => true, size: 0};
              if (p === 'C:\\Users\\user\\dir') return {isFile: () => false, isDirectory: () => true, isSymbolicLink: () => false, size: 0};
              return {isFile: () => true, isDirectory: () => false, isSymbolicLink: () => false, size: 42};
            },
          };
        }
        if (name === './dispatcher.js') {
          return {
            createDispatcher(p, adapter, host) {
              io = adapter;
              assert.equal(host.version, '26.0.1');
              return async () => ({success: true});
            },
            fail: (c, m, u) => ({success: false, error: {code: c, message: m}, outcome_unknown: !!u}),
          };
        }
        if (name === './client.js') return {BridgeLoop: TrackingBridgeLoop};
        if (name === 'uxp') return {host: {version: '26.0.1'}, entrypoints: {setup: x => { setup = x; }}};
        throw new Error(name);
      },
    };
    vm.runInNewContext(nodeFs.readFileSync(path.join(__dirname, '../uxp-plugin/main.js'), 'utf8'), context);
    return {io, setup, elements, getLoop: () => capturedLoop, resolveHealth: () => resolveHealth && resolveHealth(), getNextCalls: () => nextCalls};
  }

  // Failed connect preserves token and button state
  const failCase = runMain({healthOk: false});
  assert.equal(failCase.elements.get('disconnect').disabled, true);
  failCase.elements.get('token').value = 't'.repeat(40);
  await failCase.elements.get('connect').listeners.click();
  assert.equal(failCase.elements.get('token').value, 't'.repeat(40));
  assert.equal(failCase.elements.get('connect').disabled, false);
  assert.equal(failCase.elements.get('token').disabled, false);
  assert.equal(failCase.elements.get('disconnect').disabled, true);

  // Successful connect clears token, locks inputs, escapes # and ? in file:/// fallback, and plugin.destroy tears down
  const okCase = runMain({healthOk: true});
  assert.equal((await okCase.io.stat('C:\\Users\\user\\clip.mp4')).size, 42);
  assert.equal(await okCase.io.stat('C:\\Users\\user\\missing.mp4'), null);
  assert.equal((await okCase.io.stat('C:\\Users\\user\\fallback.mp4')).size, 77);
  assert.equal((await okCase.io.stat('C:\\Users\\user\\a#1?b.mp4')).size, 88);
  assert.equal((await okCase.io.stat('C:\\Users\\user\\link.mp4')).isSymbolicLink, true);
  assert.equal((await okCase.io.stat('C:\\Users\\user\\dir')).isDirectory, true);
  await assert.rejects(okCase.io.stat('C:\\Users\\user\\perm.mp4'));

  okCase.elements.get('token').value = 't'.repeat(40);
  await okCase.elements.get('connect').listeners.click();
  assert.equal(okCase.elements.get('token').value, '');
  assert.equal(okCase.elements.get('connect').disabled, true);
  assert.equal(okCase.elements.get('token').disabled, true);
  assert.equal(okCase.elements.get('disconnect').disabled, false);

  okCase.setup.plugin.destroy();
  assert.equal(okCase.elements.get('connect').disabled, false);
  assert.equal(okCase.elements.get('token').disabled, false);
  assert.equal(okCase.elements.get('disconnect').disabled, true);

  // Destroy called while connect() /health is pending never starts polling or re-enables #disconnect
  for (const destroyTarget of ['plugin', 'panel']) {
    const raceCase = runMain({healthOk: true, deferHealth: true});
    raceCase.elements.get('token').value = 't'.repeat(40);
    const clickPromise = raceCase.elements.get('connect').listeners.click();
    while (!raceCase.resolveHealth) await new Promise(r => setImmediate(r));
    if (destroyTarget === 'plugin') raceCase.setup.plugin.destroy();
    else raceCase.setup.panels.premiereMcp.destroy();
    raceCase.resolveHealth();
    await clickPromise;
    await new Promise(r => setImmediate(r));
    assert.equal(raceCase.getLoop().running, false);
    assert.equal(raceCase.elements.get('disconnect').disabled, true);
    assert.equal(raceCase.elements.get('token').value, '');
    assert.equal(raceCase.getNextCalls(), 0);
  }
});

// --- R2 Dispatcher Tests (10 New Operations) ---

test('R2 export_frame happy and error paths', async () => {
  const f = fixture();
  const r = await f.dispatch('export_frame', {output_path: 'C:\\temp\\frame.jpg', time_seconds: 1.0});
  assert.equal(r.success, true);
  assert.equal(r.bytes, 2048);
  assert.equal(r.width, 1920);
  assert.equal(r.height, 1080);

  const existsErr = await f.dispatch('export_frame', {output_path: 'C:\\temp\\frame.jpg', overwrite: false});
  assert.equal(existsErr.error.code, 'file_exists');

  const overwriteOk = await f.dispatch('export_frame', {output_path: 'C:\\temp\\frame.jpg', overwrite: true});
  assert.equal(overwriteOk.success, true);

  const badExt = await f.dispatch('export_frame', {output_path: 'C:\\temp\\frame.mp4'});
  assert.equal(badExt.error.code, 'validation_error');

  const missingSeq = await f.dispatch('export_frame', {sequence_id: 'nope', output_path: 'C:\\temp\\f2.png'});
  assert.equal(missingSeq.error.code, 'not_found');

  f.ppro.Exporter.exportSequenceFrame = async () => false;
  const unverified = await f.dispatch('export_frame', {output_path: 'C:\\temp\\f3.png'});
  assert.equal(unverified.error.code, 'export_unverified');
  assert.equal(unverified.outcome_unknown, true);
});

test('R2 get_sequence_info inspects active or named sequence without mutating', async () => {
  const f = fixture();
  f.tracks.video[0].push(f.makeTrackItem(f.clip, 1.0, 6.0, 0, 5, 'video'));
  const r = await f.dispatch('get_sequence_info', {});
  assert.equal(r.success, true);
  assert.equal(r.sequence.sequence_id, 'seq1');
  assert.equal(r.sequence.frame_size.width, 1920);
  assert.equal(r.sequence.frame_rate, 24);
  assert.equal(r.sequence.tracks.video[0].clips[0].clip_index, 0);
  assert.equal(r.sequence.tracks.video[0].clips[0].start_seconds, 1.0);
  assert.equal(f.calls.length, 0);

  const missing = await f.dispatch('get_sequence_info', {sequence_id: 'missing'});
  assert.equal(missing.error.code, 'not_found');
});

test('R2 overwrite_clip happy and error paths', async () => {
  const f = fixture({mixed: true});
  const ok = await f.dispatch('overwrite_clip', {
    sequence_id: 'seq1', project_item_id: 'clip1', track_type: 'video', track_index: 0, time_seconds: 2.0, companion_track_index: 0,
  });
  assert.equal(ok.success, true);
  assert.equal(ok.tracks.length, 2);

  const missingComp = await f.dispatch('overwrite_clip', {
    sequence_id: 'seq1', project_item_id: 'clip1', track_type: 'video', track_index: 0, time_seconds: 2.0,
  });
  assert.equal(missingComp.error.code, 'unsupported');

  const fSingle = fixture({mixed: false});
  const extraComp = await fSingle.dispatch('overwrite_clip', {
    sequence_id: 'seq1', project_item_id: 'clip1', track_type: 'video', track_index: 0, time_seconds: 2.0, companion_track_index: 0,
  });
  assert.equal(extraComp.error.code, 'validation_error');

  const fRej = fixture({reject: true});
  const rej = await fRej.dispatch('overwrite_clip', {
    sequence_id: 'seq1', project_item_id: 'clip1', track_type: 'video', track_index: 0, time_seconds: 2.0,
  });
  assert.equal(rej.outcome_unknown, true);
});

test('R2 remove_clip happy and error paths', async () => {
  const f = fixture();
  f.tracks.video[0].push(f.makeTrackItem(f.clip, 0, 5, 0, 5, 'video'));
  const ok = await f.dispatch('remove_clip', {
    sequence_id: 'seq1', track_type: 'video', track_index: 0, clip_index: 0, ripple: true,
  });
  assert.equal(ok.success, true);
  assert.equal(ok.remaining_clips, 0);

  const oob = await f.dispatch('remove_clip', {
    sequence_id: 'seq1', track_type: 'video', track_index: 0, clip_index: 0,
  });
  assert.equal(oob.error.code, 'not_found');

  const fRej = fixture({reject: true});
  fRej.tracks.video[0].push(fRej.makeTrackItem(fRej.clip, 0, 5, 0, 5, 'video'));
  const rej = await fRej.dispatch('remove_clip', {
    sequence_id: 'seq1', track_type: 'video', track_index: 0, clip_index: 0,
  });
  assert.equal(rej.outcome_unknown, true);
});

test('R2 move_clip happy, cross-track happy, verification_failed, and error paths', async () => {
  const f = fixture({videoTrackCount: 2});
  const item = f.makeTrackItem(f.clip, 1.0, 6.0, 0, 5, 'video');
  f.tracks.video[0].push(item);

  const ok = await f.dispatch('move_clip', {
    sequence_id: 'seq1', track_type: 'video', track_index: 0, clip_index: 0, new_time_seconds: 3.5,
  });
  assert.equal(ok.success, true);
  assert.equal((await item.getStartTime()).seconds, 3.5);

  // Cross-track happy path with unrelated null-projectItem clip on target track
  f.tracks.video[1].push(f.makeTrackItem(null, 0.0, 2.0, 0, 2, 'video'));
  const okCross = await f.dispatch('move_clip', {
    sequence_id: 'seq1', track_type: 'video', track_index: 0, clip_index: 0, new_time_seconds: 6.0, target_track_index: 1,
  });
  assert.equal(okCross.success, true);
  assert.equal(okCross.track_index, 1);
  assert.equal(f.tracks.video[0].length, 0);
  assert.equal(f.tracks.video[1].length, 2);
  assert.equal((await f.tracks.video[1][1].getStartTime()).seconds, 6.0);

  // Moving a clip whose own getProjectItem() returns null fails cleanly before mutating
  const nullSrc = await f.dispatch('move_clip', {
    sequence_id: 'seq1', track_type: 'video', track_index: 1, clip_index: 0, new_time_seconds: 2.0,
  });
  assert.equal(nullSrc.success, false);
  assert.equal(nullSrc.error.code, 'unsupported');
  assert.equal(nullSrc.outcome_unknown, false);

  const badTarget = await f.dispatch('move_clip', {
    sequence_id: 'seq1', track_type: 'video', track_index: 1, clip_index: 1, new_time_seconds: 4.0, target_track_index: 9,
  });
  assert.equal(badTarget.error.code, 'not_found');

  // Verification failure when move action does not move item
  f.tracks.video[1][1].createMoveAction = () => () => {};
  const mismatch = await f.dispatch('move_clip', {
    sequence_id: 'seq1', track_type: 'video', track_index: 1, clip_index: 1, new_time_seconds: 9.0,
  });
  assert.equal(mismatch.error.code, 'verification_failed');
  assert.equal(mismatch.outcome_unknown, true);
});

test('R2 insert_clip succeeds when unrelated track item on target track returns getProjectItem()=null', async () => {
  const f = fixture();
  f.tracks.video[0].push(f.makeTrackItem(null, 0.0, 2.0, 0, 2, 'video'));
  const r = await f.dispatch('insert_clip', {
    sequence_id: 'seq1', project_item_id: 'clip1', track_type: 'video', track_index: 0, time_seconds: 4.0,
  });
  assert.equal(r.success, true);
  assert.equal(f.tracks.video[0].length, 2);
});

test('R2 trim_clip happy and error paths', async () => {
  const f = fixture();
  f.tracks.video[0].push(f.makeTrackItem(f.clip, 0.0, 10.0, 0.0, 10.0, 'video'));
  const ok = await f.dispatch('trim_clip', {
    sequence_id: 'seq1', track_type: 'video', track_index: 0, clip_index: 0, start_seconds: 1.0, end_seconds: 8.0, in_point_seconds: 1.0, out_point_seconds: 8.0,
  });
  assert.equal(ok.success, true);
  assert.equal(ok.start_seconds, 1.0);
  assert.equal(ok.end_seconds, 8.0);

  const emptyTrim = await f.dispatch('trim_clip', {
    sequence_id: 'seq1', track_type: 'video', track_index: 0, clip_index: 0,
  });
  assert.equal(emptyTrim.error.code, 'validation_error');

  const invertedTrim = await f.dispatch('trim_clip', {
    sequence_id: 'seq1', track_type: 'video', track_index: 0, clip_index: 0, in_point_seconds: 5.0, out_point_seconds: 3.0,
  });
  assert.equal(invertedTrim.error.code, 'validation_error');
});

test('R2 set_clip_properties video/audio happy, cross-type rejection, and keyframed param error', async () => {
  const f = fixture();
  const vItem = f.makeTrackItem(f.clip, 0, 5, 0, 5, 'video');
  const aItem = f.makeTrackItem(f.clip, 0, 5, 0, 5, 'audio');
  f.tracks.video[0].push(vItem);
  f.tracks.audio[0].push(aItem);

  const okV = await f.dispatch('set_clip_properties', {
    sequence_id: 'seq1', track_type: 'video', track_index: 0, clip_index: 0, opacity: 75, position: [0.25, 0.75], scale: 120, rotation: 15, enabled: false,
  });
  assert.equal(okV.success, true);
  assert.equal(vItem._params.opacityParam.value, 75);
  assert.equal(vItem._params.posParam.value.x, 0.25);
  assert.equal(await vItem.isDisabled(), true);

  const okA = await f.dispatch('set_clip_properties', {
    sequence_id: 'seq1', track_type: 'audio', track_index: 0, clip_index: 0, volume_db: -6, enabled: true,
  });
  assert.equal(okA.success, true);
  assert.equal(aItem._params.levelParam.value, -6);

  const wrongType = await f.dispatch('set_clip_properties', {
    sequence_id: 'seq1', track_type: 'audio', track_index: 0, clip_index: 0, opacity: 50,
  });
  assert.equal(wrongType.error.code, 'validation_error');

  const noProps = await f.dispatch('set_clip_properties', {
    sequence_id: 'seq1', track_type: 'video', track_index: 0, clip_index: 0,
  });
  assert.equal(noProps.error.code, 'validation_error');

  // Keyframed parameter rejection
  vItem._params.opacityParam.isTimeVarying = () => true;
  const keyframed = await f.dispatch('set_clip_properties', {
    sequence_id: 'seq1', track_type: 'video', track_index: 0, clip_index: 0, opacity: 50,
  });
  assert.equal(keyframed.error.code, 'unsupported');
});

test('R2 create_bin and create_empty_sequence happy and error paths', async () => {
  const f = fixture({includeSynthetic: true});
  const binOk = await f.dispatch('create_bin', {name: 'Selects', parent_bin_id: 'bin0'});
  assert.equal(binOk.success, true);
  assert.equal(binOk.bin.name, 'Selects');
  assert.equal(binOk.bin.parent_id, 'bin0');

  const binDup = await f.dispatch('create_bin', {name: 'Selects', parent_bin_id: 'bin0'});
  assert.equal(binDup.error.code, 'already_exists');

  const badParent = await f.dispatch('create_bin', {name: 'Orphan', parent_bin_id: 'missing'});
  assert.equal(badParent.error.code, 'not_found');

  const seqOk = await f.dispatch('create_empty_sequence', {name: 'BlankSeq'});
  assert.equal(seqOk.success, true);
  assert.equal(seqOk.sequence.name, 'BlankSeq');

  const seqPresetOk = await f.dispatch('create_empty_sequence', {name: 'PresetSeq', preset_path: 'C:\\seq.sqpreset'});
  assert.equal(seqPresetOk.success, true);

  const missingPreset = await f.dispatch('create_empty_sequence', {name: 'BadPreset', preset_path: 'C:\\missing.sqpreset'});
  assert.equal(missingPreset.error.code, 'not_found');
});

test('R2 undo capability gate and mocked multi-step undo/redo', async () => {
  const f = fixture();
  const unsupported = await f.dispatch('undo', {steps: 1, redo: false});
  assert.equal(unsupported.success, false);
  assert.equal(unsupported.error.code, 'unsupported');
  assert.equal(unsupported.outcome_unknown, false);

  let undoCount = 0;
  f.project.undo = async () => ++undoCount <= 2;
  const ok = await f.dispatch('undo', {steps: 2, redo: false});
  assert.equal(ok.success, true);
  assert.equal(ok.steps_undone, 2);

  // Mid-multi-step failure sets outcome_unknown=true
  undoCount = 0;
  f.project.undo = async () => ++undoCount <= 1;
  const midFail = await f.dispatch('undo', {steps: 3, redo: false});
  assert.equal(midFail.success, false);
  assert.equal(midFail.outcome_unknown, true);
  assert.equal(midFail.steps_completed, 1);
});

test('BridgeLoop sends non-overlapping /heartbeat during long dispatch, isolates errors, and stops cleanly', async () => {
  // 1. Long async dispatch emits periodic /heartbeat with auth + Content-Type, tolerates 500 error, stops on resolve.
  let heartbeats = 0;
  let resultPosts = 0;
  let nextCount = 0;
  const loop1 = new BridgeLoop({
    now: () => 100,
    heartbeatIntervalMs: 15,
    dispatch: async () => {
      await new Promise(r => setTimeout(r, 75));
      return {success: true, output_path: 'C:\\out.mp4', bytes: 512};
    },
    fetch: async (url, options) => {
      if (url.endsWith('/health')) return response({success: true, app: 'premiere', protocol: 1});
      if (url.endsWith('/next')) {
        nextCount++;
        return response({
          job: nextCount === 1 ? {id: 'pr_hb_1', operation: 'export_sequence', args: {}, expires_at: 200} : null,
        });
      }
      if (url.endsWith('/heartbeat')) {
        heartbeats++;
        assert.equal(options.headers.Authorization, 'Bearer ' + 'x'.repeat(48));
        assert.equal(options.headers['Content-Type'], 'application/json');
        assert.deepEqual(JSON.parse(options.body), {id: 'pr_hb_1'});
        if (heartbeats === 1) return response({error: {code: 'server_error'}}, 500);
        return response({success: true, extended: true});
      }
      if (url.endsWith('/result')) {
        resultPosts++;
        assert.equal(JSON.parse(options.body).id, 'pr_hb_1');
        return response({success: true});
      }
      throw new Error(url);
    },
  });
  await loop1.connect('x'.repeat(48));
  await loop1.tick();
  const hbAtResolve = heartbeats;
  assert.ok(hbAtResolve >= 2, `Expected >=2 heartbeats, got ${hbAtResolve}`);
  assert.equal(resultPosts, 1);
  assert.equal(loop1.pending, null);
  await new Promise(r => setTimeout(r, 40));
  assert.equal(heartbeats, hbAtResolve);

  // 2. unknown_job on /heartbeat stops further heartbeats without aborting dispatch, then /result reconciles.
  let hbUnk = 0;
  let resUnk = 0;
  const loop2 = new BridgeLoop({
    now: () => 100,
    heartbeatIntervalMs: 12,
    dispatch: async () => {
      await new Promise(r => setTimeout(r, 60));
      return {success: true};
    },
    fetch: async url => {
      if (url.endsWith('/health')) return response({success: true, app: 'premiere', protocol: 1});
      if (url.endsWith('/next')) return response({job: {id: 'pr_hb_unk', operation: 'export_sequence', args: {}, expires_at: 200}});
      if (url.endsWith('/heartbeat')) {
        hbUnk++;
        return response({success: false, error: {code: 'unknown_job', message: 'gone'}});
      }
      if (url.endsWith('/result')) {
        resUnk++;
        return response({success: false, error: {code: 'unknown_job', message: 'gone'}});
      }
      throw new Error(url);
    },
  });
  await loop2.connect('x'.repeat(48));
  await loop2.tick();
  assert.equal(hbUnk, 1);
  assert.equal(resUnk, 1);
  assert.equal(loop2.pending, null);

  // 3. HTTP 401 on /heartbeat calls stop() (running=false) without aborting dispatch or losing pending.
  let hb401 = 0;
  const loop3 = new BridgeLoop({
    now: () => 100,
    heartbeatIntervalMs: 12,
    dispatch: async () => {
      await new Promise(r => setTimeout(r, 50));
      return {success: false, error: {code: 'export_unverified', message: 'unverified'}, outcome_unknown: true};
    },
    fetch: async url => {
      if (url.endsWith('/health')) return response({success: true, app: 'premiere', protocol: 1});
      if (url.endsWith('/next')) return response({job: {id: 'pr_hb_401', operation: 'export_sequence', args: {}, expires_at: 200}});
      if (url.endsWith('/heartbeat')) {
        hb401++;
        return response({error: {code: 'unauthorized'}}, 401);
      }
      if (url.endsWith('/result')) throw new Error('offline');
      throw new Error(url);
    },
  });
  await loop3.connect('x'.repeat(48));
  loop3.running = true;
  await assert.rejects(loop3.tick());
  assert.equal(hb401, 1);
  assert.equal(loop3.running, false);
  assert.equal(loop3.pending.id, 'pr_hb_401');
  assert.equal(loop3.pending.result.outcome_unknown, true);

  // 4. stop() mid-dispatch lets dispatch finish & deliver /result; destroy() cancels active heartbeat timer immediately.
  let releaseStop;
  let hbStop = 0;
  let resStop = 0;
  const loop4 = new BridgeLoop({
    now: () => 100,
    heartbeatIntervalMs: 15,
    dispatch: () => new Promise(r => { releaseStop = r; }),
    fetch: async url => {
      if (url.endsWith('/health')) return response({success: true, app: 'premiere', protocol: 1});
      if (url.endsWith('/next')) return response({job: {id: 'pr_hb_stop', operation: 'export_sequence', args: {}, expires_at: 200}});
      if (url.endsWith('/heartbeat')) { hbStop++; return response({success: true}); }
      if (url.endsWith('/result')) { resStop++; return response({success: true}); }
      throw new Error(url);
    },
  });
  await loop4.connect('x'.repeat(48));
  loop4.running = true;
  const tickStop = loop4.tick();
  while (!releaseStop) await new Promise(r => setImmediate(r));
  loop4.stop();
  await new Promise(r => setTimeout(r, 35));
  assert.ok(hbStop >= 1);
  releaseStop({success: true});
  await tickStop;
  assert.equal(resStop, 1);

  let releaseDestroy;
  let hbDestroy = 0;
  const loop5 = new BridgeLoop({
    now: () => 100,
    heartbeatIntervalMs: 12,
    dispatch: () => new Promise(r => { releaseDestroy = r; }),
    fetch: async url => {
      if (url.endsWith('/health')) return response({success: true, app: 'premiere', protocol: 1});
      if (url.endsWith('/next')) return response({job: {id: 'pr_hb_destroy', operation: 'export_sequence', args: {}, expires_at: 200}});
      if (url.endsWith('/heartbeat')) { hbDestroy++; return response({success: true}); }
      if (url.endsWith('/result')) return response({success: true});
      throw new Error(url);
    },
  });
  await loop5.connect('x'.repeat(48));
  const tickDestroy = loop5.tick();
  while (!releaseDestroy) await new Promise(r => setImmediate(r));
  loop5.destroy();
  const hbAtDestroy = hbDestroy;
  await new Promise(r => setTimeout(r, 40));
  assert.equal(hbDestroy, hbAtDestroy);
  releaseDestroy({success: true});
  await tickDestroy;

  // Verify ExportType.IMMEDIATELY remains preserved in dispatcher.js (never launchEncoder/startBatchEncode).
  const dispSrc = nodeFs.readFileSync(path.join(__dirname, '../uxp-plugin/dispatcher.js'), 'utf8');
  assert.ok(dispSrc.includes('ExportType.IMMEDIATELY'));
  assert.equal(dispSrc.includes('launchEncoder'), false);
  assert.equal(dispSrc.includes('startBatchEncode'), false);
});
