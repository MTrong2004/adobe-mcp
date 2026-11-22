'use strict';
// API provenance/version decisions: ../API-NOTES.md. Dependencies injected for unit tests.
const fail = (code, message, unknown = false) => ({success: false, error: {code, message}, outcome_unknown: unknown});
const norm = p => String(p).replace(/\\/g, '/').toLowerCase();
const isFileStat = s => !!s && s.isFile !== false && !s.isSymbolicLink && !s.isDirectory;
const hasUnsafeStat = s => !!s && (s.isSymbolicLink === true || s.isDirectory === true || s.isFile === false);

function splitOutputPath(p) {
  const str = String(p);
  const lastSlash = Math.max(str.lastIndexOf('/'), str.lastIndexOf('\\'));
  if (lastSlash < 0) return {basename: str, dirpath: ''};
  const basename = str.slice(lastSlash + 1);
  let dirpath = str.slice(0, lastSlash);
  if (/^[A-Za-z]:$/.test(dirpath)) dirpath += str[lastSlash];
  else if (dirpath === '' && str.startsWith('/')) dirpath = '/';
  return {basename, dirpath};
}

function createDispatcher(ppro, io, host = {}) {
  async function ensureProject(project) {
    const active = await ppro.Project.getActiveProject();
    if (!active || active.guid.toString() !== project.guid.toString()) {
      throw new Error('Active project changed; inspect Premiere before submitting again');
    }
  }
  function transaction(project, label, makeAction) {
    let ok = false;
    project.lockedAccess(() => {
      ok = project.executeTransaction(compound => { compound.addAction(makeAction()); }, label);
    });
    if (!ok) throw new Error('Premiere rejected transaction');
  }
  function transactionAll(project, label, makeActions) {
    let ok = false;
    project.lockedAccess(() => {
      ok = project.executeTransaction(compound => {
        for (const action of makeActions()) compound.addAction(action);
      }, label);
    });
    if (!ok) throw new Error('Premiere rejected transaction');
  }
  async function inventory(project) {
    const result = [];
    const queue = [{folder: await project.getRootItem(), parent: null}];
    while (queue.length) {
      const {folder, parent} = queue.shift();
      for (const item of await folder.getItems()) {
        if (result.length >= 10000) throw new Error('Project inventory exceeds 10000 items');
        const id = item.getId();
        const bin = ppro.FolderItem.cast(item);
        const clip = bin ? null : ppro.ClipProjectItem.cast(item);
        let mediaPath = null;
        if (clip) {
          let isSeq = false;
          try { isSeq = !!(await clip.isSequence()); } catch (_) { isSeq = false; }
          if (!isSeq) {
            try {
              const raw = await clip.getMediaFilePath();
              mediaPath = typeof raw === 'string' && raw.length > 0 ? raw : null;
            } catch (_) {
              mediaPath = null;
            }
          }
        }
        const name = typeof item.name === 'string' ? item.name : String(item.name ?? '');
        result.push({item, id, name, parent_id: parent, kind: bin ? 'bin' : clip ? 'clip' : 'other', clip, media_path: mediaPath});
        if (bin) queue.push({folder: bin, parent: id});
      }
    }
    return result;
  }
  const publicItem = ({item, clip, ...rest}) => rest;
  async function sequenceInfo(s) {
    return {
      sequence_id: s.guid.toString(),
      name: s.name,
      video_tracks: await s.getVideoTrackCount(),
      audio_tracks: await s.getAudioTrackCount(),
      duration_seconds: (await s.getEndTime()).seconds,
    };
  }
  async function sequenceDetailedInfo(s) {
    const base = await sequenceInfo(s);
    if (typeof s.getFrameSize === 'function') {
      try {
        const fs = await s.getFrameSize();
        if (fs) base.frame_size = {width: fs.width, height: fs.height};
      } catch (_) {}
    }
    if (typeof s.getTimebase === 'function') {
      try { base.timebase = await s.getTimebase(); } catch (_) {}
    }
    if (typeof s.getPlayerPosition === 'function') {
      try { base.player_position_seconds = (await s.getPlayerPosition()).seconds; } catch (_) {}
    }
    if (typeof s.getInPoint === 'function') {
      try { const t = await s.getInPoint(); if (t) base.in_point_seconds = t.seconds; } catch (_) {}
    }
    if (typeof s.getOutPoint === 'function') {
      try { const t = await s.getOutPoint(); if (t) base.out_point_seconds = t.seconds; } catch (_) {}
    }
    if (typeof s.getSettings === 'function') {
      try {
        const settings = await s.getSettings();
        if (settings && typeof settings.getVideoFrameRate === 'function') {
          const fr = await settings.getVideoFrameRate();
          if (fr && fr.value !== undefined) base.frame_rate = fr.value;
        }
      } catch (_) {}
    }
    const readTracks = async (kind, count) => {
      const list = [];
      for (let ti = 0; ti < count; ti++) {
        const track = await (kind === 'video' ? s.getVideoTrack(ti) : s.getAudioTrack(ti));
        const rawItems = track.getTrackItems(ppro.Constants.TrackItemType.CLIP, false) || [];
        const clips = [];
        for (let ci = 0; ci < rawItems.length; ci++) {
          const item = rawItems[ci];
          const pItem = typeof item.getProjectItem === 'function' ? await item.getProjectItem() : null;
          const start = typeof item.getStartTime === 'function' ? (await item.getStartTime()).seconds : null;
          const end = typeof item.getEndTime === 'function' ? (await item.getEndTime()).seconds : null;
          const dur = typeof item.getDuration === 'function' ? (await item.getDuration()).seconds : (start !== null && end !== null ? end - start : null);
          const inPt = typeof item.getInPoint === 'function' ? (await item.getInPoint()).seconds : null;
          const outPt = typeof item.getOutPoint === 'function' ? (await item.getOutPoint()).seconds : null;
          const disabled = typeof item.isDisabled === 'function' ? !!(await item.isDisabled()) : false;
          const speed = typeof item.getSpeed === 'function' ? await item.getSpeed() : 1;
          const name = typeof item.getName === 'function' ? await item.getName() : (pItem ? pItem.name : '');
          const matchName = typeof item.getMatchName === 'function' ? await item.getMatchName() : null;
          clips.push({
            clip_id: `${kind}:${ti}:${ci}`,
            clip_index: ci,
            name,
            match_name: matchName,
            project_item_id: pItem ? pItem.getId() : null,
            media_type: kind,
            start_seconds: start,
            end_seconds: end,
            duration_seconds: dur,
            in_point_seconds: inPt,
            out_point_seconds: outPt,
            speed,
            disabled,
            enabled: !disabled,
          });
        }
        list.push({
          index: ti,
          id: track.id ?? null,
          name: track.name ?? `${kind === 'video' ? 'V' : 'A'}${ti + 1}`,
          muted: typeof track.isMuted === 'function' ? !!(await track.isMuted()) : false,
          clips,
        });
      }
      return list;
    };
    base.tracks = {
      video: await readTracks('video', base.video_tracks),
      audio: await readTracks('audio', base.audio_tracks),
    };
    return base;
  }
  async function findSequence(project, id) {
    return (await project.getSequences()).find(s => s.guid.toString() === id);
  }
  async function resolveTrackAndClip(s, trackType, trackIndex, clipIndex) {
    if (trackType !== 'video' && trackType !== 'audio') return {error: fail('validation_error', 'track_type must be video or audio')};
    if (!Number.isInteger(trackIndex) || trackIndex < 0) return {error: fail('validation_error', 'track_index must be a non-negative integer')};
    const count = await (trackType === 'video' ? s.getVideoTrackCount() : s.getAudioTrackCount());
    if (trackIndex >= count) return {error: fail('not_found', 'Track index out of bounds')};
    const track = await (trackType === 'video' ? s.getVideoTrack(trackIndex) : s.getAudioTrack(trackIndex));
    const items = track.getTrackItems(ppro.Constants.TrackItemType.CLIP, false) || [];
    if (clipIndex !== undefined) {
      if (!Number.isInteger(clipIndex) || clipIndex < 0 || clipIndex >= items.length) {
        return {error: fail('not_found', 'Clip not found at track_index/clip_index')};
      }
      return {track, items, item: items[clipIndex], count};
    }
    return {track, items, count};
  }
  async function trackItems(s, kind, index) {
    const count = await (kind === 'video' ? s.getVideoTrackCount() : s.getAudioTrackCount());
    if (index < 0 || index >= count) return [];
    const track = await (kind === 'video' ? s.getVideoTrack(index) : s.getAudioTrack(index));
    return track.getTrackItems(ppro.Constants.TrackItemType.CLIP, false) || [];
  }
  async function matching(s, kind, index, id, time) {
    let n = 0;
    for (const item of await trackItems(s, kind, index)) {
      const pItem = typeof item.getProjectItem === 'function' ? await item.getProjectItem() : null;
      if (pItem && pItem.getId() === id && Math.abs((await item.getStartTime()).seconds - time) < 0.05) n++;
    }
    return n;
  }
  async function canonicalPath(p) {
    if (!p) return null;
    try {
      const resolved = io && typeof io.realpath === 'function' ? await io.realpath(p) : p;
      return norm(resolved || p);
    } catch (_) {
      return norm(p);
    }
  }
  async function findComponentParam(item, compMatch, compDisplayFallback, paramNames) {
    const chain = await item.getComponentChain();
    if (!chain || typeof chain.getComponentCount !== 'function') return null;
    const count = await chain.getComponentCount();
    const targetNames = paramNames.map(n => n.toLowerCase());
    for (let i = 0; i < count; i++) {
      const comp = await chain.getComponentAtIndex(i);
      const matchName = typeof comp.getMatchName === 'function' ? String(await comp.getMatchName() || '') : '';
      const dispName = typeof comp.getDisplayName === 'function' ? String(await comp.getDisplayName() || '') : '';
      if (matchName !== compMatch && dispName.toLowerCase() !== compDisplayFallback.toLowerCase()) continue;
      const pCount = typeof comp.getParamCount === 'function' ? await comp.getParamCount() : 0;
      for (let j = 0; j < pCount; j++) {
        const param = await comp.getParam(j);
        const pName = String(param && (param.displayName ?? (typeof param.getDisplayName === 'function' ? await param.getDisplayName() : '')) || '').toLowerCase();
        if (targetNames.includes(pName)) return param;
      }
    }
    return null;
  }

  return async function dispatch(operation, args = {}) {
    let mutated = false;
    try {
      const supported = [
        'session_info', 'project_info', 'import_media', 'create_sequence',
        'insert_clip', 'export_sequence', 'save_project',
        'export_frame', 'get_sequence_info', 'overwrite_clip', 'remove_clip',
        'move_clip', 'trim_clip', 'set_clip_properties', 'create_bin',
        'create_empty_sequence', 'undo',
      ];
      if (!supported.includes(operation)) return fail('unsupported', 'Unknown Premiere operation');
      if (!host.version || !/^\d+\.\d+/.test(String(host.version)) || Number(String(host.version).split('.')[0]) < 26) {
        return fail('unsupported', 'Premiere version 26 or newer is required');
      }
      const project = await ppro.Project.getActiveProject();
      if (operation === 'session_info') {
        const editorOk = !!ppro.SequenceEditor && typeof ppro.SequenceEditor.getEditor === 'function';
        return {
          success: true,
          app: 'premiere',
          protocol: 1,
          runtime: 'UXP',
          version: host.version,
          project_open: !!project,
          capabilities: {
            project_info: !!ppro.Project && typeof ppro.Project.getActiveProject === 'function',
            import_media: !!project && typeof project.importFiles === 'function',
            create_sequence: !!project && typeof project.createSequenceFromMedia === 'function',
            insert_clip: editorOk,
            export_sequence: !!ppro.EncoderManager && typeof ppro.EncoderManager.getManager === 'function',
            save_project: !!project && typeof project.saveAs === 'function',
            export_frame: !!ppro.Exporter && typeof ppro.Exporter.exportSequenceFrame === 'function',
            get_sequence_info: !!project && typeof project.getSequences === 'function',
            overwrite_clip: editorOk,
            remove_clip: editorOk && !!ppro.TrackItemSelection,
            move_clip: editorOk,
            trim_clip: !!project,
            set_clip_properties: !!project,
            create_bin: !!project && !!ppro.FolderItem,
            create_empty_sequence: !!project && (typeof project.createSequenceWithPresetPath === 'function' || typeof project.createSequence === 'function'),
            undo: !!(project && typeof project.undo === 'function'),
          },
          constraints: {
            insert_clip: 'mixed AV requires companion_track_index; existing tracks only',
            overwrite_clip: 'mixed AV requires companion_track_index; existing tracks only',
            export_sequence: 'IMMEDIATELY; output verified',
            set_clip_properties: 'position is normalized [0..1] PointF; static (non-keyframed) params only',
            undo: 'capability-gated; Premiere 26 UXP may not expose project.undo()',
          },
        };
      }
      if (!project) return fail('no_project', 'Open a Premiere project first');

      if (operation === 'project_info') {
        return {
          success: true,
          project: {name: project.name, path: project.path, id: project.guid.toString()},
          items: (await inventory(project)).map(publicItem),
          sequences: await Promise.all((await project.getSequences()).map(sequenceInfo)),
        };
      }

      if (operation === 'import_media') {
        const before = await inventory(project);
        let target = await project.getRootItem();
        if (args.bin_name) {
          const bins = before.filter(i => i.kind === 'bin' && i.name === args.bin_name && i.parent_id === null);
          if (bins.length > 1) return fail('ambiguous_bin', 'Multiple root bins have that name');
          if (bins.length) target = ppro.FolderItem.cast(bins[0].item);
          else {
            await ensureProject(project);
            mutated = true;
            transaction(project, 'MCP: create import bin', () => target.createBinAction(args.bin_name, false));
            const found = (await target.getItems()).filter(i => i.name === args.bin_name && ppro.FolderItem.cast(i));
            if (found.length !== 1) return fail('verification_failed', 'Bin creation could not be verified', true);
            target = ppro.FolderItem.cast(found[0]);
          }
        }
        await ensureProject(project);
        mutated = true;
        const accepted = await project.importFiles(args.paths, true, ppro.ProjectItem.cast(target), false);
        const after = await inventory(project);
        const oldIds = new Set(before.map(i => i.id));
        const added = after.filter(i => i.kind === 'clip' && !oldIds.has(i.id));
        const addedEntries = await Promise.all(added.map(async entry => ({entry, canon: await canonicalPath(entry.media_path)})));
        const afterClips = after.filter(i => i.kind === 'clip');
        const afterEntries = await Promise.all(afterClips.map(async entry => ({entry, canon: await canonicalPath(entry.media_path)})));
        const matchedExisting = [];
        const matchedExistingIds = new Set();
        const missing = [];
        for (const reqPath of args.paths) {
          const reqNorm = norm(reqPath);
          const reqCanon = await canonicalPath(reqPath);
          const inAdded = addedEntries.some(({entry, canon}) => entry.media_path && (norm(entry.media_path) === reqNorm || (reqCanon && canon === reqCanon)));
          if (inAdded) continue;
          const existingMatch = accepted
            ? afterEntries.find(({entry, canon}) => entry.media_path && (norm(entry.media_path) === reqNorm || (reqCanon && canon === reqCanon)))
            : null;
          if (existingMatch) {
            if (!matchedExistingIds.has(existingMatch.entry.id)) {
              matchedExistingIds.add(existingMatch.entry.id);
              matchedExisting.push(existingMatch.entry);
            }
          } else {
            missing.push(reqPath);
          }
        }
        if (!accepted || missing.length) {
          return {
            ...fail('verification_failed', 'Import incomplete or new items could not all be verified; inspect project before retrying', true),
            imported: added.map(publicItem),
            unverified_paths: missing,
          };
        }
        const out = {success: true, imported: added.map(publicItem)};
        if (matchedExisting.length) out.existing = matchedExisting.map(publicItem);
        return out;
      }

      if (operation === 'create_sequence') {
        const items = await inventory(project);
        const clips = args.item_node_ids.map(id => items.find(i => i.id === id));
        if (clips.some(i => !i || !i.clip)) return fail('not_found', 'Every item_node_ids entry must identify a live clip project item');
        const before = new Set((await project.getSequences()).map(s => s.guid.toString()));
        const root = ppro.ProjectItem.cast(await project.getRootItem());
        await ensureProject(project);
        mutated = true;
        const s = await project.createSequenceFromMedia(args.name, clips.map(i => i.clip), root);
        const found = s && await findSequence(project, s.guid.toString());
        if (!found || before.has(s.guid.toString()) || found.name !== args.name) {
          return fail('verification_failed', 'Sequence creation could not be verified', true);
        }
        return {success: true, sequence: await sequenceInfo(found)};
      }

      if (operation === 'insert_clip' || operation === 'overwrite_clip') {
        const isOverwrite = operation === 'overwrite_clip';
        const s = await findSequence(project, args.sequence_id);
        const entry = (await inventory(project)).find(i => i.id === args.project_item_id);
        if (!s || !entry || !entry.clip) return fail('not_found', 'Sequence or clip project item not found');
        const video = !!await entry.clip.getComponentChain(ppro.Constants.MediaType.VIDEO);
        const audio = !!await entry.clip.getComponentChain(ppro.Constants.MediaType.AUDIO);
        if (!(args.track_type === 'video' ? video : audio)) {
          return fail('unsupported', 'Source has no stream of the requested media type');
        }
        if (!(video && audio) && args.companion_track_index !== undefined) {
          return fail('validation_error', 'companion_track_index is only valid when source clip has both video and audio streams');
        }
        if (video && audio && args.companion_track_index === undefined) {
          return fail('unsupported', 'Mixed AV placement requires explicit companion_track_index for the opposite media type');
        }
        if (!Number.isInteger(args.track_index) || args.track_index < 0 ||
            (args.companion_track_index !== undefined && (!Number.isInteger(args.companion_track_index) || args.companion_track_index < 0))) {
          return fail('validation_error', 'Track indices must be non-negative integers');
        }
        const vi = args.track_type === 'video' ? args.track_index : (args.companion_track_index === undefined ? 0 : args.companion_track_index);
        const ai = args.track_type === 'audio' ? args.track_index : (args.companion_track_index === undefined ? 0 : args.companion_track_index);
        const vCount = await s.getVideoTrackCount();
        const aCount = await s.getAudioTrackCount();
        if ((video && vi >= vCount) || (audio && ai >= aCount)) {
          return fail('unsupported', 'Create the requested destination tracks in Premiere first');
        }
        if ((video && !audio && aCount === 0) || (audio && !video && vCount === 0)) {
          return fail('unsupported', 'Target sequence must have at least one existing video and audio track');
        }
        const checks = [];
        if (video) checks.push({kind: 'video', index: vi});
        if (audio) checks.push({kind: 'audio', index: ai});
        for (const c of checks) c.before = await matching(s, c.kind, c.index, entry.id, args.time_seconds);
        const editor = ppro.SequenceEditor.getEditor(s);
        if (isOverwrite && typeof editor.createOverwriteItemAction !== 'function') {
          return fail('unsupported', 'Overwrite item API unavailable');
        }
        await ensureProject(project);
        mutated = true;
        const tick = ppro.TickTime.createWithSeconds(args.time_seconds);
        transaction(
          project,
          isOverwrite ? 'MCP: overwrite clip' : 'MCP: insert clip',
          () => isOverwrite
            ? editor.createOverwriteItemAction(entry.item, tick, vi, ai)
            : editor.createInsertProjectItemAction(entry.item, tick, vi, ai, true)
        );
        for (const c of checks) {
          const afterCount = await matching(s, c.kind, c.index, entry.id, args.time_seconds);
          const verified = isOverwrite ? afterCount >= 1 : afterCount > c.before;
          if (!verified) {
            return fail('verification_failed', `${isOverwrite ? 'Overwritten' : 'Inserted'} clip could not be verified on each destination track`, true);
          }
        }
        return {
          success: true,
          sequence_id: args.sequence_id,
          project_item_id: entry.id,
          tracks: checks.map(({kind, index}) => ({type: kind, index})),
          time_seconds: args.time_seconds,
        };
      }

      if (operation === 'export_sequence') {
        if (!/\.epr$/i.test(String(args.preset_path || ''))) {
          return fail('validation_error', 'preset_path must end with .epr');
        }
        const s = await findSequence(project, args.sequence_id);
        if (!s) return fail('not_found', 'Sequence not found');
        const preExisting = await io.stat(args.output_path);
        if (hasUnsafeStat(preExisting)) return fail('validation_error', 'output_path must not be a symlink or directory');
        if (preExisting) return fail('file_exists', 'Choose a new output path');
        const presetStat = await io.stat(args.preset_path);
        if (!isFileStat(presetStat)) return fail('not_found', 'Export preset does not exist');
        const manager = ppro.EncoderManager.getManager();
        if (!manager || typeof manager.exportSequence !== 'function' || ppro.Constants.ExportType.IMMEDIATELY === undefined) {
          return fail('unsupported', 'Immediate export API unavailable');
        }
        await ensureProject(project);
        if (await io.stat(args.output_path)) return fail('file_exists', 'Output path now exists; choose a new path');
        mutated = true;
        const accepted = await manager.exportSequence(s, ppro.Constants.ExportType.IMMEDIATELY, args.output_path, args.preset_path, true);
        const output = await io.stat(args.output_path);
        if (!accepted || !isFileStat(output) || output.size <= 0) {
          return {...fail('export_unverified', 'Export has not produced a nonempty file; inspect Premiere before retrying', true), output_path: args.output_path};
        }
        return {success: true, output_path: args.output_path, bytes: output.size, verification: 'API returned and nonempty output exists; media integrity not decoded'};
      }

      if (operation === 'save_project') {
        if (!/\.prproj$/i.test(String(args.path || ''))) {
          return fail('validation_error', 'path must end with .prproj');
        }
        const existing = await io.stat(args.path);
        if (hasUnsafeStat(existing)) return fail('validation_error', 'path must not be a symlink or directory');
        if (existing && !args.overwrite) return fail('file_exists', 'Use a new path or explicitly set overwrite');
        await ensureProject(project);
        if (!args.overwrite && await io.stat(args.path)) return fail('file_exists', 'Save path now exists; choose a new path');
        mutated = true;
        const accepted = await project.saveAs(args.path);
        const active = await ppro.Project.getActiveProject();
        const file = await io.stat(args.path);
        if (!accepted || !active || norm(active.path) !== norm(args.path) || !isFileStat(file) || file.size <= 0) {
          return fail('verification_failed', 'Saved project path/file could not be verified', true);
        }
        return {success: true, path: active.path, bytes: file.size};
      }

      if (operation === 'export_frame') {
        if (!/\.(jpe?g|png)$/i.test(String(args.output_path || ''))) {
          return fail('validation_error', 'output_path must end with .jpg, .jpeg, or .png');
        }
        const s = args.sequence_id !== undefined ? await findSequence(project, args.sequence_id) : await project.getActiveSequence();
        if (!s) return fail('not_found', 'Sequence not found');
        const existing = await io.stat(args.output_path);
        if (hasUnsafeStat(existing)) return fail('validation_error', 'output_path must not be a symlink or directory');
        if (existing && !args.overwrite) return fail('file_exists', 'Choose a new output path or set overwrite=true');
        if (!ppro.Exporter || typeof ppro.Exporter.exportSequenceFrame !== 'function') {
          return fail('unsupported', 'Frame export API unavailable');
        }
        const time = args.time_seconds !== undefined ? ppro.TickTime.createWithSeconds(args.time_seconds) : await s.getPlayerPosition();
        let w = args.width;
        let h = args.height;
        if (w === undefined || h === undefined) {
          const fs = typeof s.getFrameSize === 'function' ? await s.getFrameSize() : null;
          if (fs) {
            if (w === undefined) w = fs.width;
            if (h === undefined) h = fs.height;
          } else if (typeof s.getSettings === 'function') {
            const settings = await s.getSettings();
            const rect = settings && typeof settings.getVideoFrameRect === 'function' ? await settings.getVideoFrameRect() : null;
            if (rect) {
              if (w === undefined) w = rect.width;
              if (h === undefined) h = rect.height;
            }
          }
        }
        if (!w || !h) return fail('unsupported', 'Could not determine sequence frame dimensions');
        const {basename, dirpath} = splitOutputPath(args.output_path);
        await ensureProject(project);
        if (!args.overwrite && await io.stat(args.output_path)) return fail('file_exists', 'Output path now exists; choose a new path');
        mutated = true;
        const accepted = await ppro.Exporter.exportSequenceFrame(s, time, basename, dirpath, w, h);
        const output = await io.stat(args.output_path);
        if (!accepted || !isFileStat(output) || output.size <= 0) {
          return {...fail('export_unverified', 'Frame export has not produced a nonempty file; inspect Premiere before retrying', true), output_path: args.output_path};
        }
        return {
          success: true,
          sequence_id: s.guid.toString(),
          output_path: args.output_path,
          time_seconds: time.seconds,
          width: w,
          height: h,
          bytes: output.size,
        };
      }

      if (operation === 'get_sequence_info') {
        const s = args.sequence_id !== undefined ? await findSequence(project, args.sequence_id) : await project.getActiveSequence();
        if (!s) return fail('not_found', 'Sequence not found');
        return {success: true, sequence: await sequenceDetailedInfo(s)};
      }

      if (operation === 'remove_clip') {
        const s = await findSequence(project, args.sequence_id);
        if (!s) return fail('not_found', 'Sequence not found');
        const resolved = await resolveTrackAndClip(s, args.track_type, args.track_index, args.clip_index);
        if (resolved.error) return resolved.error;
        const editor = ppro.SequenceEditor && ppro.SequenceEditor.getEditor(s);
        if (!editor || typeof editor.createRemoveItemsAction !== 'function' || !ppro.TrackItemSelection || typeof ppro.TrackItemSelection.createEmptySelection !== 'function') {
          return fail('unsupported', 'Remove clip API unavailable');
        }
        const beforeCount = resolved.items.length;
        const mediaType = args.track_type === 'video' ? ppro.Constants.MediaType.VIDEO : ppro.Constants.MediaType.AUDIO;
        await ensureProject(project);
        mutated = true;
        ppro.TrackItemSelection.createEmptySelection(sel => {
          sel.addItem(resolved.item, false);
          transaction(project, 'MCP: remove clip', () => editor.createRemoveItemsAction(sel, !!args.ripple, mediaType, false));
        });
        const afterItems = await trackItems(s, args.track_type, args.track_index);
        if (afterItems.length >= beforeCount) {
          return fail('verification_failed', 'Clip removal could not be verified on destination track', true);
        }
        return {
          success: true,
          sequence_id: args.sequence_id,
          track_type: args.track_type,
          track_index: args.track_index,
          clip_index: args.clip_index,
          ripple: !!args.ripple,
          remaining_clips: afterItems.length,
        };
      }

      if (operation === 'move_clip') {
        const targetTime = args.new_time_seconds !== undefined ? args.new_time_seconds : args.time_seconds;
        if (typeof targetTime !== 'number' || !Number.isFinite(targetTime) || targetTime < 0) {
          return fail('validation_error', 'new_time_seconds must be a non-negative finite number');
        }
        const s = await findSequence(project, args.sequence_id);
        if (!s) return fail('not_found', 'Sequence not found');
        const resolved = await resolveTrackAndClip(s, args.track_type, args.track_index, args.clip_index);
        if (resolved.error) return resolved.error;
        const destTrackIndex = args.target_track_index !== undefined ? args.target_track_index : args.track_index;
        if (!Number.isInteger(destTrackIndex) || destTrackIndex < 0 || destTrackIndex >= resolved.count) {
          return fail('not_found', 'Target track index out of bounds');
        }
        const projectItem = typeof resolved.item.getProjectItem === 'function' ? await resolved.item.getProjectItem() : null;
        if (!projectItem || typeof projectItem.getId !== 'function') {
          return fail('unsupported', 'Clip has no backing project item');
        }
        const itemId = projectItem.getId();
        const curStart = (await resolved.item.getStartTime()).seconds;
        const delta = targetTime - curStart;
        const deltaTick = ppro.TickTime.createWithSeconds(delta);
        await ensureProject(project);
        mutated = true;
        if (destTrackIndex === args.track_index) {
          if (typeof resolved.item.createMoveAction !== 'function') return fail('unsupported', 'Move clip API unavailable');
          transaction(project, 'MCP: move clip', () => resolved.item.createMoveAction(deltaTick));
        } else {
          const editor = ppro.SequenceEditor && ppro.SequenceEditor.getEditor(s);
          if (!editor || typeof editor.createCloneTrackItemAction !== 'function' || typeof editor.createRemoveItemsAction !== 'function' || !ppro.TrackItemSelection || typeof ppro.TrackItemSelection.createEmptySelection !== 'function') {
            return fail('unsupported', 'Cross-track move API unavailable');
          }
          const vOff = args.track_type === 'video' ? (destTrackIndex - args.track_index) : 0;
          const aOff = args.track_type === 'audio' ? (destTrackIndex - args.track_index) : 0;
          const mediaType = args.track_type === 'video' ? ppro.Constants.MediaType.VIDEO : ppro.Constants.MediaType.AUDIO;
          ppro.TrackItemSelection.createEmptySelection(sel => {
            sel.addItem(resolved.item, false);
            transactionAll(project, 'MCP: move clip across tracks', () => [
              editor.createCloneTrackItemAction(resolved.item, deltaTick, vOff, aOff, true, false),
              editor.createRemoveItemsAction(sel, false, mediaType, false),
            ]);
          });
        }
        if ((await matching(s, args.track_type, destTrackIndex, itemId, targetTime)) < 1) {
          return fail('verification_failed', 'Moved clip could not be verified at target time/track', true);
        }
        return {
          success: true,
          sequence_id: args.sequence_id,
          track_type: args.track_type,
          track_index: destTrackIndex,
          project_item_id: itemId,
          time_seconds: targetTime,
        };
      }

      if (operation === 'trim_clip') {
        const hasAny = ['start_seconds', 'end_seconds', 'in_point_seconds', 'out_point_seconds'].some(k => args[k] !== undefined);
        if (!hasAny) return fail('validation_error', 'Specify at least one trim bound');
        const s = await findSequence(project, args.sequence_id);
        if (!s) return fail('not_found', 'Sequence not found');
        const resolved = await resolveTrackAndClip(s, args.track_type, args.track_index, args.clip_index);
        if (resolved.error) return resolved.error;
        const item = resolved.item;
        const curStart = (await item.getStartTime()).seconds;
        const curEnd = (await item.getEndTime()).seconds;
        const curIn = (await item.getInPoint()).seconds;
        const curOut = (await item.getOutPoint()).seconds;
        const effStart = args.start_seconds !== undefined ? args.start_seconds : curStart;
        const effEnd = args.end_seconds !== undefined ? args.end_seconds : curEnd;
        const effIn = args.in_point_seconds !== undefined ? args.in_point_seconds : curIn;
        const effOut = args.out_point_seconds !== undefined ? args.out_point_seconds : curOut;
        if (effEnd <= effStart || effOut <= effIn) {
          return fail('validation_error', 'End/out point must be strictly greater than start/in point');
        }
        if (args.start_seconds !== undefined && typeof item.createSetStartAction !== 'function') {
          return fail('unsupported', 'Set start time API unavailable');
        }
        if (args.end_seconds !== undefined && typeof item.createSetEndAction !== 'function') {
          return fail('unsupported', 'Set end time API unavailable');
        }
        if (args.in_point_seconds !== undefined && typeof item.createSetInPointAction !== 'function') {
          return fail('unsupported', 'Set in point API unavailable');
        }
        if (args.out_point_seconds !== undefined && typeof item.createSetOutPointAction !== 'function') {
          return fail('unsupported', 'Set out point API unavailable');
        }
        await ensureProject(project);
        mutated = true;
        transactionAll(project, 'MCP: trim clip', () => {
          const actions = [];
          if (args.start_seconds !== undefined) actions.push(item.createSetStartAction(ppro.TickTime.createWithSeconds(args.start_seconds)));
          if (args.end_seconds !== undefined) actions.push(item.createSetEndAction(ppro.TickTime.createWithSeconds(args.end_seconds)));
          if (args.in_point_seconds !== undefined) actions.push(item.createSetInPointAction(ppro.TickTime.createWithSeconds(args.in_point_seconds)));
          if (args.out_point_seconds !== undefined) actions.push(item.createSetOutPointAction(ppro.TickTime.createWithSeconds(args.out_point_seconds)));
          return actions;
        });
        return {
          success: true,
          sequence_id: args.sequence_id,
          track_type: args.track_type,
          track_index: args.track_index,
          clip_index: args.clip_index,
          start_seconds: (await item.getStartTime()).seconds,
          end_seconds: (await item.getEndTime()).seconds,
          in_point_seconds: (await item.getInPoint()).seconds,
          out_point_seconds: (await item.getOutPoint()).seconds,
        };
      }

      if (operation === 'set_clip_properties') {
        if (args.speed !== undefined) return fail('unsupported', 'Premiere Pro 26 UXP does not expose a programmatic clip speed setter');
        const videoOnly = ['opacity', 'position', 'scale', 'rotation'];
        const audioOnly = ['volume_db'];
        const propKeys = [...videoOnly, ...audioOnly, 'enabled'];
        if (!propKeys.some(k => args[k] !== undefined)) {
          return fail('validation_error', 'Specify at least one clip property to update');
        }
        if (args.track_type === 'audio' && videoOnly.some(k => args[k] !== undefined)) {
          return fail('validation_error', 'Video properties (opacity, position, scale, rotation) are not valid on audio tracks');
        }
        if (args.track_type === 'video' && audioOnly.some(k => args[k] !== undefined)) {
          return fail('validation_error', 'Audio property (volume_db) is not valid on video tracks');
        }
        const s = await findSequence(project, args.sequence_id);
        if (!s) return fail('not_found', 'Sequence not found');
        const resolved = await resolveTrackAndClip(s, args.track_type, args.track_index, args.clip_index);
        if (resolved.error) return resolved.error;
        const item = resolved.item;
        const pendingValues = [];
        const updated = {};
        const queueParam = async (compMatch, compDisplay, paramNames, value, outKey) => {
          const param = await findComponentParam(item, compMatch, compDisplay, paramNames);
          if (!param) return fail('unsupported', `Component parameter for ${outKey} not found on clip`);
          if (typeof param.isTimeVarying === 'function' && await param.isTimeVarying()) {
            return fail('unsupported', `Cannot set static value on keyframed parameter: ${outKey}`);
          }
          pendingValues.push({param, value});
          updated[outKey] = value;
          return null;
        };
        if (args.opacity !== undefined) {
          const err = await queueParam('AE.ADBE Opacity', 'Opacity', ['Opacity'], args.opacity, 'opacity');
          if (err) return err;
        }
        if (args.scale !== undefined) {
          const err = await queueParam('AE.ADBE Motion', 'Motion', ['Scale'], args.scale, 'scale');
          if (err) return err;
        }
        if (args.rotation !== undefined) {
          const err = await queueParam('AE.ADBE Motion', 'Motion', ['Rotation'], args.rotation, 'rotation');
          if (err) return err;
        }
        if (args.position !== undefined) {
          const pt = typeof ppro.PointF === 'function' ? new ppro.PointF(args.position[0], args.position[1]) : {x: args.position[0], y: args.position[1]};
          const err = await queueParam('AE.ADBE Motion', 'Motion', ['Position'], pt, 'position');
          if (err) return err;
          updated.position = args.position;
        }
        if (args.volume_db !== undefined) {
          const err = await queueParam('AE.ADBE Volume', 'Volume', ['Level', 'Volume'], args.volume_db, 'volume_db');
          if (err) return err;
        }
        if (args.enabled !== undefined) {
          if (typeof item.createSetDisabledAction !== 'function') return fail('unsupported', 'Set clip enabled/disabled API unavailable');
          updated.enabled = args.enabled;
        }
        await ensureProject(project);
        mutated = true;
        transactionAll(project, 'MCP: set clip properties', () => {
          const actions = [];
          for (const {param, value} of pendingValues) {
            actions.push(param.createSetValueAction(param.createKeyframe(value), true));
          }
          if (args.enabled !== undefined) {
            actions.push(item.createSetDisabledAction(!args.enabled));
          }
          return actions;
        });
        return {
          success: true,
          sequence_id: args.sequence_id,
          track_type: args.track_type,
          track_index: args.track_index,
          clip_index: args.clip_index,
          updated,
        };
      }

      if (operation === 'create_bin') {
        let parentFolder = await project.getRootItem();
        if (args.parent_bin_id !== undefined) {
          const items = await inventory(project);
          const entry = items.find(i => i.id === args.parent_bin_id && i.kind === 'bin');
          if (!entry) return fail('not_found', 'Parent bin not found');
          parentFolder = ppro.FolderItem.cast(entry.item);
        }
        const existing = (await parentFolder.getItems()).filter(i => i.name === args.name && ppro.FolderItem.cast(i));
        if (existing.length > 0) return fail('already_exists', 'A bin with that name already exists in the target folder');
        await ensureProject(project);
        mutated = true;
        transaction(project, 'MCP: create bin', () => parentFolder.createBinAction(args.name, false));
        const found = (await parentFolder.getItems()).filter(i => i.name === args.name && ppro.FolderItem.cast(i));
        if (found.length !== 1) return fail('verification_failed', 'Bin creation could not be verified', true);
        return {
          success: true,
          bin: {
            id: found[0].getId(),
            name: found[0].name,
            parent_id: args.parent_bin_id ?? null,
          },
        };
      }

      if (operation === 'create_empty_sequence') {
        if (args.preset_path !== undefined) {
          if (!/\.sqpreset$/i.test(String(args.preset_path))) {
            return fail('validation_error', 'preset_path must end with .sqpreset');
          }
          const preset = await io.stat(args.preset_path);
          if (!isFileStat(preset)) return fail('not_found', 'Sequence preset file does not exist');
        }
        const before = new Set((await project.getSequences()).map(s => s.guid.toString()));
        await ensureProject(project);
        mutated = true;
        let created;
        if (args.preset_path !== undefined) {
          if (typeof project.createSequenceWithPresetPath === 'function') {
            created = await project.createSequenceWithPresetPath(args.name, args.preset_path);
          } else if (typeof project.createSequence === 'function') {
            created = await project.createSequence(args.name, args.preset_path);
          } else {
            return fail('unsupported', 'createSequenceWithPresetPath API unavailable');
          }
        } else {
          if (typeof project.createSequence !== 'function') return fail('unsupported', 'createSequence API unavailable');
          created = await project.createSequence(args.name);
        }
        const found = created && await findSequence(project, created.guid.toString());
        if (!found || before.has(found.guid.toString()) || found.name !== args.name) {
          return fail('verification_failed', 'Empty sequence creation could not be verified', true);
        }
        return {success: true, sequence: await sequenceInfo(found)};
      }

      if (operation === 'undo') {
        const steps = args.steps === undefined ? 1 : args.steps;
        const redo = !!args.redo;
        if (!Number.isInteger(steps) || steps < 1 || steps > 100) {
          return fail('validation_error', 'steps must be an integer between 1 and 100');
        }
        if (!redo && typeof project.undo !== 'function') {
          return fail('unsupported', 'Premiere Pro 26 UXP does not expose a programmatic undo API; use Edit > Undo (Ctrl+Z) in Premiere Pro', false);
        }
        if (redo && typeof project.redo !== 'function') {
          return fail('unsupported', 'Premiere Pro 26 UXP does not expose a programmatic redo API; use Edit > Redo in Premiere Pro', false);
        }
        for (let i = 0; i < steps; i++) {
          await ensureProject(project);
          mutated = true;
          const ok = redo ? await project.redo() : await project.undo();
          if (!ok) {
            if (i === 0) return fail('unsupported', `Nothing to ${redo ? 'redo' : 'undo'}`, false);
            return {...fail('host_error', `${redo ? 'Redo' : 'Undo'} stopped mid-sequence`, true), steps_completed: i, steps_undone: redo ? 0 : i};
          }
        }
        return {success: true, redo, steps_completed: steps, steps_undone: redo ? 0 : steps};
      }
    } catch (err) {
      return fail('host_error', err && err.message ? err.message : 'Premiere operation failed', mutated);
    }
  };
}

module.exports = {createDispatcher, fail};
